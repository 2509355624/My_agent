# -*- coding: utf-8 -*-
"""「/换装」网页后端（2026-11-11，挂在 5174 主进程里）。

## 它做什么

QQ 私聊/群发 `/换装` → 机器人回一条带令牌的网页链接 → 用户点开、传两张图、
选「换衣服 / 换姿势」→ 本模块把两张图送进 ComfyUI、用 qwen-image-2.1 的
**多图参考**把图 A 的衣服/姿势迁移到图 B → 出图落本机，网页看缩略图，同时
把原图推回发出命令的那个私聊/群。

## 为什么独立成模块，不塞进 comic_api

换装和漫画台/写真台没有共享状态：不进 `comic_quota` 额度、不落 `comics/`
目录、不走 `comic_delivery` 状态机、不按账号归属。它只有「令牌 → 来源」这
一条线，独立一份最干净；将来要下线也是拔一个 Blueprint 的事。

## 双图怎么进 ComfyUI（和单图 i2i 不一样）

`image_jobs` 的 `i2i_src` 延迟上传只支持**一张**源图（一个占位名
`__I2I_SRC__`）。换装要两张，所以不走那条路：入队前用
`comfy_src.upload(wait=True)` 把两张图各自上传、拿到 ComfyUI input 目录里的
真实文件名，直接替换工作流里的 `__OUTFIT_TARGET__` / `__OUTFIT_SOURCE__`。
`wait=True` 正是给「调用方自己要文件名、紧接着拼工作流」用的（见其注释）。

## 图序（2026-11-11 站主与 Qwen 官方约定对齐）

用户直觉：图1 = 衣服/姿势**来源**，图2 = **被穿的人**（"把图1的衣服换到图2"）。
Qwen 约定：`images.image_1` = 被编辑的**主图/要保留的人**，`images.image_2` =
参考图。`latent_image` 也从 image_1 出（尺寸/构图由主图定）。

→ 网页两个框按用户直觉标（左来源、右被穿的人）；后端**对调**再喂节点：
被穿的人（用户图2）→ `__OUTFIT_TARGET__` → node13 → `image_1`（主图）；
来源（用户图1）→ `__OUTFIT_SOURCE__` → node14 → `image_2`（参考）。
代码里只认语义名，不认"图1图2"，避免绕晕。

## 限流 / 防滥用

- 令牌免登录（QQ 可信通道发的链接），但**每令牌在途 ≤ 1**（换装是单张低频，
  连点只占一个位）、**全局在途 ≤ 4**（不跟 QQ/漫画抢整条独木桥）、
  每 IP 提交 ≤ 8/小时。
- 令牌 6 小时过期 + HMAC 签名，篡改/伪造过不了。
- 上传图先经浏览器 Canvas 压到长边 960px（几十 KB）再过隧道，原图不出本机。

## 图存哪

`state/outfit/<令牌hash[:12]>/`：两张原图 `a.png` `b.png` + 成果 `result.png`
+ 状态 `job.json`。成果同时推回 QQ，网页只看服务端磁盘上的缩略图（小图过隧道）。
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid

from flask import Blueprint, jsonify, request, send_file

from app.features.image import comfy_src
from app.gateways import friend_auth
from app.features.qq import api as qq_api
from app.features.image import jobs as image_jobs
from app.config import QQ_AGENT_ID, state_path
from app.core.skills import load_workflow

log = logging.getLogger("outfit_api")

bp = Blueprint("outfit", __name__)

# 双图工作流骨架（_ 前缀 = 内部专用，不出现在普通渠道列表里）
_SKILL_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))),
    "skills", "_qwen_outfit")
_WORKFLOW = os.path.join(_SKILL_DIR, "workflow.json")

# 姿势 LoRA（路线③④作者验证过的那一份，159MB，放在 ComfyUI 的 loras 目录里）
POSE_LORA = "VNCCS_QI2_PoseStudioV1.1.safetensors"
# 换姿势的出图档（2026-12-03 用户第二次调参：降分辨率 + 20 步）：
# resolution 是**面积**不是边长，1024 配 2:3 卡出 ≈832×1248；1248 那档折 25 步
# 要 190~300s，会撞穿队列给 qwen 的 220s 上限，所以两头一起收。
POSE_RES = 1024
POSE_STEPS = 20

# 本地白模姿势卡（2026-12-03）：skills/pose_library/dolls/index.json + images/
_POSE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))),
    "skills", "pose_library", "dolls")
_POSE_INDEX = os.path.join(_POSE_DIR, "index.json")
_POSE_CACHE = {"mtime": 0, "rows": []}

_ROOT = state_path("outfit")
_PER_TOKEN_INFLIGHT = 1          # 每令牌在途 ≤ 1（换装单张低频）
_ALL_INFLIGHT = 4                # 全局在途 ≤ 4（不抢 QQ/漫画的独木桥）
_UPLOAD_MAX = 12 << 20           # 单张上传上限 12MB（前端已压到几十 KB，这是防呆）
_SUBMIT_PER_IP_HOUR = 8          # 每 IP 每小时最多提交 8 张

# 固定提示词（英文，主图 + 参考 + 保留项三段式；零 LLM）。
# 依据：阿里云 Qwen-Image-Edit 官方多图示例的提示词本身。
# 官方原句（三图版）：
#   "The girl from Image 1 is wearing the black dress from Image 2 and
#    sitting in the pose from Image 3."
# 结论一：官方约定 `image_1` = 被保留的那个人，`image_2` = 衣服来源。所以
#         「要穿的人」必须喂给 image_1（`_run` 里对调的就是这件事）。
# 结论二：官方换装提示词**只有一句**，肯定是，只讲关系。
#
# 2026-11-15 三版实测（同一对图、同一份工作流）：
#   ① 原版两句祈使（"first image"/"second image"）→ 输出几乎等于主图
#   ② 点名 Image 1/Image 2，四百余字，六处 must be ignored/must not appear
#      → 用户实测「完全没变，还是图2 原样」
#   ③ 照官方一句式（当前版本）→ 见 `tools/_verify_outfit_prompt.py`
# 教训：禁令堆多了会把注意力锁在被禁对象上；官方句式短、肯定、只讲关系。
# 以后要调这段，先跑 `tools/_verify_outfit_prompt.py` 出一组对照图再说话，
# 不要凭感觉加形容词。
PROMPTS = {
    "outfit": ("The woman from Image 1 is wearing the complete outfit from "
               "Image 2, with her face, hair, pose and background unchanged."),
    # 2026-12-03 换姿势换成「两句式」：照 VNCCS PoseStudio 作者验证过的写法，
    # 只讲关系、不堆禁令。
    # 为什么换：旧版把 face/identity/outfit/background 全锁死，等于先禁止所有
    # 改动再要求改姿势，模型最省事的解法就是「什么都不改」——本站 2026-11-15
    # 与 2026-12-03 两次实测都是原图复刻（见 docs 里那份提示词对照记录）。
    # 背景这次**故意不锁**：白模是纯白底，锁背景会让姿势和构图打架；先让姿势
    # 准，背景掉白可接受（2026-12-03 用户拍板）。
    # 图序注意（2026-12-03 实测修正）：姿势 LoRA 是拿「人偶在 image_1、角色在
    # image_2」训练的，顺序换过来模型就完全不认姿势（网页队列实测：姿势原样复刻、
    # 只换了背景）。所以 pose 模式里 `_build_workflow` 会把两张图对调，提示词
    # 保持作者原样（image_2 的角色 ← image_1 的姿势）。
    "pose": ("replace the pose of <image 2> with the pose of <image 1>. "
             "keep the character of <image 2>: her face, hair and the exact "
             "outfit she is wearing."),
}
MODES = tuple(PROMPTS)           # ("outfit", "pose")

# 进程内任务表：tag -> {token, mode, state, file, error, ts}
_JOBS = {}
_JOBS_LOCK = threading.Lock()
# 全局在途计数（用 _JOBS 现算即可，不必另存）
_IP_SUBMITS = {}                 # ip -> [timestamps]（每小时滑窗）
_IP_LOCK = threading.Lock()


# ─── 小工具 ──────────────────────────────────────────────

def _tdir(k):
    """令牌 → 该批次的落盘目录（令牌只含 hex/点/下划线，取 hash 更稳）。"""
    h = hashlib.sha256(str(k).encode("utf-8")).hexdigest()[:12]
    return os.path.join(_ROOT, h)


def _read_job(tag):
    with _JOBS_LOCK:
        row = _JOBS.get(tag)
        return dict(row) if row else None


def _write_job(tag, **kw):
    with _JOBS_LOCK:
        row = _JOBS.setdefault(tag, {})
        row.update(kw)
        return dict(row)


def _inflight():
    with _JOBS_LOCK:
        return sum(1 for r in _JOBS.values()
                   if r.get("state") in ("queued", "running"))


def _token_inflight(k):
    with _JOBS_LOCK:
        return sum(1 for r in _JOBS.values()
                   if r.get("token") == k
                   and r.get("state") in ("queued", "running"))


def _ip_ok(ip):
    now = time.time()
    with _IP_LOCK:
        hits = [t for t in _IP_SUBMITS.get(ip, []) if now - t < 3600]
        if len(hits) >= _SUBMIT_PER_IP_HOUR:
            _IP_SUBMITS[ip] = hits
            return False
        hits.append(now)
        _IP_SUBMITS[ip] = hits
        if len(_IP_SUBMITS) > 5000:
            for key in [k for k, v in _IP_SUBMITS.items()
                        if not v or now - v[-1] > 3600]:
                _IP_SUBMITS.pop(key, None)
    return True


def _check_token():
    """从请求里取令牌并验签。→ (k, target, target_id) 或 (None, None, resp)。"""
    k = (request.args.get("k") or request.form.get("k")
         or (request.get_json(silent=True) or {}).get("k") or "").strip()
    parsed = friend_auth.parse_outfit_token(k)
    if not parsed:
        return None, None, (jsonify({"ok": False,
                                     "error": "链接无效或已过期，回 QQ 再发一次 /换装"}), 401)
    return k, parsed, None


def _pose_cards():
    """读本地姿势卡索引（按 mtime 缓存，换图不用重启）。→ [{id,name,category,file}]"""
    try:
        mtime = os.path.getmtime(_POSE_INDEX)
    except OSError:
        return []
    if _POSE_CACHE.get("mtime") != mtime:
        try:
            with open(_POSE_INDEX, encoding="utf-8") as f:
                data = json.load(f)
            rows = data.get("poses") if isinstance(data, dict) else None
        except (OSError, ValueError):
            return []
        if not isinstance(rows, list):
            return []
        _POSE_CACHE.update(mtime=mtime, rows=rows)
    return _POSE_CACHE.get("rows") or []


def _pose_card_file(pid):
    """姿势卡 id → 磁盘路径。只认索引里登记过的，再兜一层「必须留在卡目录内」。"""
    if not pid:
        return None
    row = next((r for r in _pose_cards() if r.get("id") == pid), None)
    if not row:
        return None
    rel = str(row.get("file") or "")
    if not rel:
        return None
    path = os.path.normpath(os.path.join(_POSE_DIR, rel))
    root = os.path.realpath(_POSE_DIR)
    if not os.path.realpath(path).startswith(root):
        return None
    return path if os.path.isfile(path) else None


def _save_png(fs, dst):
    """上传图统一转 PNG 落盘 + 正 EXIF（复用漫画台的口径，抄一份避免跨模块耦合）。"""
    from PIL import Image, ImageOps
    import io
    im = Image.open(io.BytesIO(fs.read()))
    try:
        im.load()
        im = ImageOps.exif_transpose(im) or im
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        im.save(dst, "PNG")
    finally:
        im.close()


def _build_workflow(target_name, source_name, mode):
    """读骨架 → 替两张图 + 提示词 + 种子 → 返回可提交的 workflow dict。

    换姿势（2026-12-03）额外两件事，只在 pose 模式生效，换衣服完全不动：
      * 插 `LoraLoaderModelOnly` 挂 VNCCS_PoseStudio 姿势 LoRA @1.0 —— 不挂的话
        模型会把人偶图当普通参考、直接无视姿势（作者文档 + 本站实测）；
      * resolution 按 POSE_RES（现 1024 面积档 ≈832×1248）、步数按 POSE_STEPS
        （现 20）——两个值都为把单张压进队列给 qwen 的 220s 上限，别再随手调回
        1248+25（实测 190~300s，会被超时掐掉）。别写 1536 当 resolution：那是
        边长，节点收的是面积，写 1536 实测打爆 16G 内存、ComfyUI 直接重启；
      * 两张图**对调**：人偶（姿势源）进 image_1、角色进 image_2。姿势 LoRA 是
        按这个顺序训的，顺序反了模型会无视人偶（网页队列实测过）。
        出图尺寸/比例跟随 image_1，所以姿势卡在 upload 阶段就补成 2:3，
        这样 1248 正好落 1024×1536。
    """
    wf = load_workflow(_WORKFLOW)
    if not wf:
        raise RuntimeError("换装工作流读不出来（服务端缺 skills/_qwen_outfit/workflow.json）")
    if mode == "pose":
        target_name, source_name = source_name, target_name
        wf["15"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["10", 0],
                "lora_name": POSE_LORA,
                "strength_model": 1.0,
            },
        }
        wf["30"]["inputs"]["model"] = ["15", 0]
        if "20" in wf and "resolution" in wf["20"].get("inputs", {}):
            wf["20"]["inputs"]["resolution"] = POSE_RES
        # 步数也从 25 降到 20（2026-12-03 用户拍板）：1248 档 25 步实测 190~300s，
        # 撞穿队列给 qwen 定的 220s 上限（17:20 那张就死在超时）。
        # 1024 面积档 + 20 步折算 ≈110s，余量足够；姿势 LoRA 在低步数下仍然认型。
        if "30" in wf and "steps" in wf["30"].get("inputs", {}):
            wf["30"]["inputs"]["steps"] = POSE_STEPS
        # 本次姿势实验：换姿势档重绘强度 0.9（2026-12-26）；换衣服档仍保持
        # 骨架原值 1.0，不动。这条是 qwen 编辑模型、latent 由条件自身初始化，
        # denoise 含义与普通 i2i 不同，这里先按 0.9 测遵循度。
        if "30" in wf and "denoise" in wf["30"].get("inputs", {}):
            wf["30"]["inputs"]["denoise"] = 0.9
    s = json.dumps(wf)
    s = s.replace('"__OUTFIT_TARGET__"', json.dumps(target_name))
    s = s.replace('"__OUTFIT_SOURCE__"', json.dumps(source_name))
    s = s.replace("__MULTI_PROMPTS__",
                  PROMPTS[mode].replace("\\", "\\\\").replace('"', '\\"'))
    # 单一 seed：带引号/裸占位符都替成同一个数（骨架里 load_workflow 已把裸
    # __SEED__ 补成带引号，这里第一次就替掉，第二次是兜底；两者同值不会分叉）。
    seed = str(uuid.uuid4().int % (2 ** 31))
    s = s.replace('"__SEED__"', seed).replace("__SEED__", seed)
    return json.loads(s)


# ─── 路由 ────────────────────────────────────────────────

@bp.route("/api/outfit/poses", methods=["GET"])
def api_poses():
    """换姿势可选的本地白模姿势卡（只认 index.json 里登记过的，别让路径乱跑）。"""
    k, parsed, err = _check_token()
    if err:
        return err
    rows = [{"id": r["id"], "name": r.get("name", ""),
             "category": r.get("category", "")} for r in _pose_cards()]
    return jsonify({"ok": True, "poses": rows})


@bp.route("/api/outfit/poseimg", methods=["GET"])
def api_poseimg():
    """姿势卡缩略图：现场压成 webp，别把 0.3MB 的原图挨个怼过隧道。"""
    k, parsed, err = _check_token()
    if err:
        return err
    pid = (request.args.get("id") or "").strip()
    path = _pose_card_file(pid)
    if not path:
        return "", 404
    import io
    from PIL import Image
    im = Image.open(path)
    im.thumbnail((240, 320))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "WEBP", quality=80)
    buf.seek(0)
    return send_file(buf, mimetype="image/webp")


@bp.route("/api/outfit/check", methods=["GET"])
def api_check():
    """页面打开先探一下令牌（免登录），顺便回固定配置给前端。"""
    k, parsed, err = _check_token()
    if err:
        return err
    target, target_id = parsed
    return jsonify({"ok": True, "target": target,
                    "modes": list(MODES), "max_upload": _UPLOAD_MAX})


@bp.route("/api/outfit/upload", methods=["POST"])
def api_upload():
    """收两张图，落盘到 state/outfit/<hash>/。

    2026-12-03 起换姿势可以不传第一张：带 `pose=<卡 id>` 时直接用本地白模姿势卡。
    手传真人图当姿势源会被模型把参考人拼进来（作者文档 + 本站实测），所以前端
    默认走卡；留着手传是给「卡里没有的姿势」兜底，提示语里会写明别传真人。
    """
    k, parsed, err = _check_token()
    if err:
        return err
    a, b = request.files.get("a"), request.files.get("b")
    pose_id = (request.form.get("pose") or "").strip()
    card = _pose_card_file(pose_id) if pose_id else None
    if pose_id and not card:
        return jsonify({"ok": False, "error": "姿势卡不存在，刷新页面重选一张"}), 400
    if not b or not (a or card):
        return jsonify({"ok": False,
                        "error": "缺图：姿势源（选卡或传白模）+ 要换姿势的人"}), 400
    # 大小防呆：前端已压到几十 KB，这里挡住误传原图/恶意大包把内存顶爆。
    for fs in (a, b):
        if fs is None:
            continue
        try:
            fs.stream.seek(0, os.SEEK_END)
            size = fs.stream.tell()
            fs.stream.seek(0)
        except (OSError, ValueError):
            size = 0
        if size > _UPLOAD_MAX or size == 0:
            return jsonify({"ok": False,
                            "error": "图片太大或为空（单张上限 12MB，传前会压缩）"}), 400
    d = _tdir(k)
    try:
        if card:
            # 卡是 900×1200（3:4）素体白模，直接复制成 a.png。pose 模式下它是
            # image_1（出图尺寸跟着它走），所以在白底上补成 2:3，1248 才正好落
            # 1024×1536；补白不是裁切，素体一根线都不会丢。
            from PIL import Image
            im = Image.open(card)
            im.load()
            im = im.convert("RGB")
            os.makedirs(d, exist_ok=True)
            w, h = im.size
            ratio = 2.0 / 3.0
            if abs(w / h - ratio) > 0.01:
                if w / h > ratio:                       # 太宽 → 补上下留白
                    canvas = (w, int(round(w / ratio)))
                else:                                   # 太窄 → 补左右留白
                    canvas = (int(round(h * ratio)), h)
                padded = Image.new("RGB", canvas, (255, 255, 255))
                padded.paste(im, ((canvas[0] - w) // 2, (canvas[1] - h) // 2))
                im.close()
                im = padded
            im.save(os.path.join(d, "a.png"), "PNG")
            im.close()
        else:
            _save_png(a, os.path.join(d, "a.png"))
        _save_png(b, os.path.join(d, "b.png"))
    except Exception as e:
        log.warning("换装上传解析失败：%s", e)
        return jsonify({"ok": False, "error": "这俩文件不像图片，换张图试试"}), 400
    return jsonify({"ok": True, "uploaded": True})


@bp.route("/api/outfit/gen", methods=["POST"])
def api_gen():
    """把两张图送进 ComfyUI 排队；出完在后台推回 QQ。"""
    k, parsed, err = _check_token()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode") or "outfit").strip().lower()
    if mode not in MODES:
        return jsonify({"ok": False, "error": "只能换衣服或换姿势"}), 400
    ip = (request.headers.get("CF-Connecting-IP")
          or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "?")
    if not _ip_ok(ip):
        return jsonify({"ok": False, "error": "这一小时发太多次了，歇会儿"}), 429
    if _token_inflight(k) >= _PER_TOKEN_INFLIGHT:
        return jsonify({"ok": False, "error": "上一张还在跑，等它出来再换下一张"}), 429
    if _inflight() >= _ALL_INFLIGHT:
        return jsonify({"ok": False, "error": "前面排队的人有点多，稍等再试"}), 429

    d = _tdir(k)
    pa, pb = os.path.join(d, "a.png"), os.path.join(d, "b.png")
    if not (os.path.isfile(pa) and os.path.isfile(pb)):
        return jsonify({"ok": False, "error": "先上传两张图"}), 400
    tag = "OF-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    _write_job(tag, token=k, mode=mode, state="queued", file="", error="",
               ts=time.time())
    threading.Thread(target=_run, args=(tag, k, parsed, mode, pa, pb),
                     daemon=True).start()
    return jsonify({"ok": True, "tag": tag})


@bp.route("/api/outfit/status", methods=["GET"])
def api_status():
    """网页轮询出图状态。"""
    k, parsed, err = _check_token()
    if err:
        return err
    tag = (request.args.get("tag") or "").strip()
    row = _read_job(tag)
    if not row or row.get("token") != k:
        return jsonify({"ok": False, "error": "找不到这次任务"}), 404
    return jsonify({"ok": True, "state": row.get("state"),
                    "file": row.get("file") or "",
                    "delivered": bool(row.get("delivered")),
                    "error": row.get("error") or ""})


@bp.route("/api/outfit/img", methods=["GET"])
def api_img():
    """出图缩略图：网页只看这个（小图过隧道），原图推 QQ 走本机带宽。"""
    k, parsed, err = _check_token()
    if err:
        return err
    tag = (request.args.get("tag") or "").strip()
    row = _read_job(tag)
    if not row or row.get("token") != k or not row.get("file"):
        return "", 404
    path = row["file"]
    if not os.path.isfile(path):
        return "", 404
    # 浏览器端缩略：PIL 现压一张 WEBP 内存里发，原图不出本机、不落额外文件
    import io
    from PIL import Image
    im = Image.open(path)
    im.thumbnail((960, 960))
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=82)
    buf.seek(0)
    return send_file(buf, mimetype="image/webp")


# ─── 后台出图 ────────────────────────────────────────────

def _fetch_result(rel):
    """ComfyUI 的一张图 → 字节。先读盘，读不到走 /view（与群友页 _fetch 同口径）。

    不猜「最新一张」：名字来自 history 的 output_images，取不到就如实失败。
    """
    from app.features.image import comfy_out
    import requests
    p = comfy_out.local_output_file(rel)
    if p:
        try:
            with open(p, "rb") as f:
                return f.read()
        except OSError:
            log.warning("换装读盘取图失败 %s", p, exc_info=True)
    parts = str(rel or "").replace("\\", "/").strip("/").split("/")
    if not parts or not parts[-1]:
        return None
    params = {"filename": parts[-1]}
    if len(parts) > 1:
        params["subfolder"] = "/".join(parts[:-1])
    try:
        from app.config import COMFYUI_URL
        r = requests.get(COMFYUI_URL.rstrip("/") + "/view", params=params,
                         timeout=120)
    except requests.RequestException:
        log.warning("换装 /view 取图失败 %s", rel, exc_info=True)
        return None
    return r.content if (r.status_code == 200 and r.content) else None


def _run(tag, k, parsed, mode, path_a, path_b):
    """上传两张图 → 组工作流 → 入队 → 等结果 → 推 QQ → 落状态。全程带异常兜底。"""
    target, target_id = parsed
    try:
        _write_job(tag, state="running")
        # 两张图各自上传进 ComfyUI input（wait=True：等重启窗口过去再传）
        with open(path_a, "rb") as f:
            src = comfy_src.upload(f.read(), suffix=".png", wait=True)
        with open(path_b, "rb") as f:
            tgt = comfy_src.upload(f.read(), suffix=".png", wait=True)
        # 对调：被穿的人(图B) → image_1 主图；来源(图A) → image_2 参考
        wf = _build_workflow(tgt, src, mode)
        # target/target_id 传真实来源：队列记账与 per_session 限流按会话算。
        # quiet=True 关掉 image_jobs 自己的自动发图——推 QQ 由 _deliver 统一做。
        job, reason = image_jobs.enqueue(
            target, target_id, wf, skill="qwen_image_v1",
            prompt=PROMPTS[mode], seed=0,
            out_dir="换装", quiet=True)
        if job is None:
            raise RuntimeError(reason or "队列拒收")
        entry = job.wait()
        names = image_jobs.output_images(entry, job=job)
        if not names:
            raise RuntimeError("跑完了但没拿到图")
        # 结果取字节：先读盘（最快、不怕 ComfyUI 重启），读不到走 /view。
        # 与群友页 _fetch 同口径；不自己拼 COMFYUI_OUTPUT_DIR（配了空串会错）。
        data = _fetch_result(names[0])
        if not data:
            raise RuntimeError("图取不回来（ComfyUI 没响应）")
        # output 目录会被定期清，复制一份到 state/outfit/<hash>/ 保底。
        d = _tdir(k)
        out = os.path.join(d, "result.png")
        with open(out, "wb") as fw:
            fw.write(data)
        _write_job(tag, state="done", file=out)
        # 外发前过现有审核闸（2026-11-15 用户要求：换装结果要进审核机器人）。
        # 不另造一套，直接调 `image_audit.allow_send`——三层开关、fail-closed、
        # 拦下的图进 state/review/ 人工二审、管理员过审能补发回本会话，全在
        # 那条既有链路里（`card_bot._audit` 是同样的用法）。
        if _audit(out, target, target_id, tag):
            _deliver(target, target_id, out)
            _write_job(tag, delivered=True)
        else:
            log.info("换装 %s 没过审，图留在网页不推 QQ", tag)
            _write_job(tag, delivered=False)
    except Exception as e:
        err = str(e) or e.__class__.__name__
        log.warning("换装任务 %s 失败：%s", tag, err)
        _write_job(tag, state="error", error=err)
        try:
            txt = "换装没跑成：%s\n回 QQ 再发一次 /换装 重试。" % err
            if target == "private":
                qq_api.send_private(int(target_id), txt)
            else:
                qq_api.send_group(int(target_id), txt)
        except Exception:
            log.warning("换装失败通知也没发出去", exc_info=True)


def _audit(path, target, target_id, tag):
    """换装结果发 QQ 前过**现有**图片审核闸，不另立一套口径。

    跟 `card_bot._audit` 同一个用法：`allow_send` 是唯一闸门，按群/私聊三层
    开关判，没开就直接放行（一次 settings 读、不发网络请求）；开了才送识图
    模型。判违规 / 审核没响应都返回 False（fail-closed），`allow_send` 自己
    会回一句提示，并把图存进 `state/review/` 等人工二审。
    这里只负责「不给它图」。
    """
    from app.features.image import audit as image_audit
    try:
        return image_audit.allow_send(
            path, QQ_AGENT_ID, target, target_id,
            meta={"kind": "outfit", "tag": tag, "caption": "换装结果"})
    except Exception as exc:                                 # noqa: BLE001
        log.warning("换装审核异常（按不发处理）：%s", exc)
        return False


def _deliver(target, target_id, path):
    """出图推回原会话。私聊发原图文件，群发图片消息段（群里直接出图）。

    群这条**不用** `send_group(id, image_segment(...))`——send_group 收到单个
    dict 会当文本处理，图发不出来。走 `send_image`（漫画/moss 已在用，内部
    正确组 image 段、带非好友兜底）。私聊发原图文件、群发图片消息段，互斥，
    别两条都发（用户要的是「QQ 收到原图、网页只是压缩预览」）。
    """
    if target == "private":
        qq_api.send_private_file(int(target_id), path, name="换装结果.png")
    else:
        qq_api.send_image("group", target_id, path, caption="换装好了")
