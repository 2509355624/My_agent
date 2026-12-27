"""MOSS 跑图台的接口（页面见 `web/moss_pad.html` / `web/moss_styles.html`）。

只挂在 5174：5175 群友网关是**逐前缀显式反代**的（见 `friend_app.py`），
这里没登记 `/api/mosspad/*`，群友拿不到站主自己的画风库和作品集。
"""

import json
import logging
import os
import re
import shutil
import threading
import time

from flask import Blueprint, jsonify, request, send_file

from app.config import COMFYUI_OUTPUT_DIR
from app.core.skills import load_skill
from app.features.comic import watermark as comic_watermark
from app.features.image import gen_params, gen_steps, lora_slots, moss_hires
from app.features.image import routes as gen_api

log = logging.getLogger("mosspad")
bp = Blueprint("mosspad", __name__)

# `MOSSPAD_ROOT` 只给测试用（冒烟时把根目录指到临时目录，不碰真实数据）。
ROOT = os.getenv("MOSSPAD_ROOT") or os.path.join(
    COMFYUI_OUTPUT_DIR or "", "web", "moss跑图台")
COLS_DIR = os.path.join(ROOT, "作品集")
LIB_DIR = os.path.join(ROOT, "画风库")
COVER_DIR = os.path.join(LIB_DIR, "画风封面")
PAD_DIR = os.path.join(LIB_DIR, "生图页")
STYLES_JSON = os.path.join(LIB_DIR, "styles.json")
PAD_ID = "pad"
# 预设空间（2026-12-20 站主要）：从某张卡片（如 41 号）点进去的「锁死这个预设」
# 专门跑图的小空间，一个来源卡片一个文件夹，落在画风库/预设空间/ps_<来源集>_<卡号>/。
# 跟作品集/生图页共用一套 collection.json + 卡片 + 出图/删卡/对比接口，只是
# `_col_dir` 多认一个 ps_ 前缀；删来源卡片会连整个预设空间文件夹一起删掉。
PS_DIR = os.path.join(LIB_DIR, "预设空间")
PS_PREFIX = "ps_"
# 初始 30 个画风的封面来源（站主 2026-12-17 手动跑的 rs_00030~00059）。
SEED_SRC_DIR = os.path.join(COMFYUI_OUTPUT_DIR or "", "web", "生图页", "moss-rs")
# MOSS 跑图台自己的暂存输出（2026-12-20）：以前任务借道跑图台 `web/生图页`，
# ComfyUI 先在那边落一份、`_finish` 再 copy 到卡片，导致同一张图存两份，
# 删 MOSS 卡片也删不到生图页那份。现在改落这里，收尾复制到卡片后删掉暂存。
STAGE_DIR = os.path.join(ROOT, "_staging")
STAGE_OUT_REL = "web/moss跑图台/_staging"  # 不能以点开头：comfy_out._safe 会把 ".staging" 洗成 "staging"

# 三个基准画风 = 三条现成渠道（底模不同，采样参数各按各的模板）。
BASES = (
    ("moss-qunyou", "MOSS 官方版"),
    ("moss-yume", "YUME"),
    ("moss-rs", "RS-MOSS"),
)
BASE_IDS = {b for b, _ in BASES}

_MAX_PROMPT = 100000
_COL_ID_RE = re.compile(r"^[^\\/:*?\"<>|]{1,80}$")
_STYLE_ID_RE = re.compile(r"^s[0-9a-z]{6,40}$")
_WORK_ID_RE = re.compile(r"^w[0-9a-z]{4,40}$")
_FORBIDDEN = r'\/:*?"<>|'
_WM_DIR = "水印"
_WM_KIND = "watermark"

# 一把锁管所有 JSON 的读改写：卡片可能被好几个 watcher 线程同时收尾。
_LOCK = threading.RLock()


# ─── 落盘 ─────────────────────────────────────────────────

def _ensure_dirs():
    for d in (COLS_DIR, COVER_DIR, PAD_DIR, PS_DIR):
        os.makedirs(d, exist_ok=True)


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _clean_name(raw):
    """作品集名 → 能当文件夹名的字符串。"""
    s = str(raw or "").strip()
    for ch in _FORBIDDEN:
        s = s.replace(ch, "_")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:60]


# ─── 作品集 / 生图页（同一套结构）──────────────────────────

def _is_ps(cid):
    """是不是预设空间 id（`ps_` 前缀）。"""
    return isinstance(cid, str) and cid.startswith(PS_PREFIX)


def _col_dir(cid):
    if cid == PAD_ID:
        return PAD_DIR
    if not cid or cid.startswith(".") or not _COL_ID_RE.match(cid):
        return None
    if _is_ps(cid):                      # 预设空间单独放 画风库/预设空间/<cid>
        return os.path.join(PS_DIR, cid)
    return os.path.join(COLS_DIR, cid)


def _col_json(cid):
    d = _col_dir(cid)
    return os.path.join(d, "collection.json") if d else ""


def _load_col(cid, create=False):
    """读一个集合的 JSON；不存在时只有 `create=True`（生图页）才现建一个空的。

    生图页是内置集合：站主只建了空文件夹，没有 `collection.json`，第一次进页面 /
    第一次生图就得能用，不能 404。
    """
    path = _col_json(cid)
    if not path:
        return None
    col = _read_json(path, {})
    if not col:
        if not create:
            return None
        col = {"name": "生图页" if cid == PAD_ID else cid,
               "created": time.time(), "cards": [], "works": []}
        _save_col(cid, col)
    if not isinstance(col.get("cards"), list):
        col["cards"] = []
    if not isinstance(col.get("works"), list):
        col["works"] = []
    return col


def _save_col(cid, col):
    _write_json(_col_json(cid), col)


def _find_card(col, no):
    for c in col["cards"]:
        try:
            if int(c.get("no") or 0) == int(no):
                return c
        except (TypeError, ValueError):
            continue
    return None


def _find_work(col, wid):
    for w in col.get("works") or []:
        if w.get("id") == wid:
            return w
    return None


def _new_work_id():
    return "w" + format(int(time.time() * 1000), "x") + os.urandom(2).hex()


def _next_no(col):
    return max([int(c.get("no") or 0) for c in col["cards"]] or [0]) + 1


def _is_watermark_work(w):
    return isinstance(w, dict) and w.get("kind") == _WM_KIND


def _unique_work_name(col, base):
    used = {w.get("name") or "" for w in (col.get("works") or [])}
    cand, i = base, 2
    while cand in used:
        cand = "%s_%d" % (base, i)
        i += 1
    return cand


def _wm_dir_unique(cid, col, tag, source_name, exclude=None):
    """水印作品目录：`水印/<水印标记>/<原作品文件夹名>`（撞名补 _2）。"""
    used = {(w.get("dir") or "") for w in (col.get("works") or [])
            if w.get("id") != exclude}
    root = _col_dir(cid) or ""
    tag_dir = _safe_dir(tag, "wm")
    src_dir = _safe_dir(source_name, "作品")
    base = "%s/%s/%s" % (_WM_DIR, tag_dir, src_dir)
    cand, i = base, 2
    while cand in used or (root and os.path.exists(os.path.join(root, *cand.split("/")))):
        cand = "%s/%s/%s_%d" % (_WM_DIR, tag_dir, src_dir, i)
        i += 1
    return cand


def _prune_empty_parents(base, target):
    """删水印作品后，把已经空掉的 `水印/<tag>/` 顺手收掉（不动作品集根）。"""
    if not base or not target:
        return
    root = os.path.abspath(base)
    parent = os.path.dirname(os.path.abspath(target))
    while parent and os.path.abspath(parent) != root:
        if os.path.basename(parent) == _WM_DIR:
            parent = os.path.dirname(parent)
            continue
        try:
            if os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
            else:
                break
        except OSError:
            break
        parent = os.path.dirname(parent)


def _pub_work(cid, col, w):
    """作品的对外形状：封面取该作品最后一张有图的页。"""
    cards = [c for c in col["cards"] if (c.get("work") or "") == w["id"]]
    imgs = [c for c in cards if _has_img(cid, c)]
    cover = ("/api/mosspad/img/%s/%d?v=%s&w=480"
             % (cid, int(imgs[-1]["no"]), imgs[-1].get("rev") or 0)) if imgs else ""
    out = {"id": w["id"], "name": w.get("name") or w["id"],
           "dir": w.get("dir") or "",
           "created": w.get("created") or 0,
           "pages": len(cards), "imgs": len(imgs), "cover": cover}
    if _is_watermark_work(w):
        wm = w.get("watermark") or {}
        out["kind"] = _WM_KIND
        out["watermark"] = {"tag": wm.get("tag") or "",
                            "text": wm.get("text") or "",
                            "source_work": wm.get("source_work") or ""}
    return out


def _card_path(cid, card):
    """这一格的图在哪。

    `card["file"]` 存的是**相对作品集根目录的路径**：
    作品集里是 `<作品文件夹>/<页序号>.png`（页序号按作品从 01 数，2026-12-18 站主
    要求「新作品从 01 重新计数」+ 磁盘上按作品分文件夹）；生图页没有作品概念，
    还是根目录下的 `<编号>.png`。

    老数据（还没迁移的）`file` 是扁平名或者空，按编号回退，读得出来。
    """
    d = _col_dir(cid)
    if not d:
        return ""
    if isinstance(card, dict):
        ref = str(card.get("file") or "")
        if not ref and card.get("no"):
            ref = "%02d.png" % int(card["no"])
        return os.path.join(d, ref) if ref else ""
    if card is None:
        return ""
    return os.path.join(d, "%02d.png" % int(card))


def _legacy_path(cid, no):
    """迁移过渡期：老扁平布局的那张（`<编号>.png` 直接躺在作品集根目录）。"""
    d = _col_dir(cid)
    return os.path.join(d, "%02d.png" % int(no)) if d else ""


def _has_img(cid, card):
    if not card.get("file"):
        return False
    path = _card_path(cid, card)
    if path and os.path.isfile(path):
        return True
    return os.path.isfile(_legacy_path(cid, card.get("no") or 0))


# ─── 作品文件夹（2026-12-18）───────────────────────────────
# 站主要能在资源管理器里直接按作品翻图：一个作品 = 一个文件夹，
# 里面的页从 01 数（不是整个作品集一排全局编号）。
# `no` 仍是**集合内全局唯一**的内部编号（对比引用 card:<no> / p:<cid>/<no> 都靠它），
# 只是不再拿来当文件名；文件用 `idx`。

_DIR_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_dir(name, fallback):
    """作品名 → 能当 Windows 文件夹名的字符串。"""
    s = _DIR_BAD.sub("_", str(name or "")).strip().strip(".")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:48] or fallback


def _work_dir_unique(col, name, fallback, exclude=None):
    """在同一个作品集里挑一个不撞车的文件夹名（名字被占就补 _2、_3）。"""
    used = {(w.get("dir") or "") for w in (col.get("works") or [])
            if w.get("id") != exclude}
    base = _safe_dir(name, fallback)
    cand, i = base, 2
    while cand in used:
        cand = "%s_%d" % (base, i)
        i += 1
    return cand


def _work_dir_path(cid, w):
    """某个作品对应的真实目录（不存在就建好，空作品也先有个文件夹）。"""
    d = _col_dir(cid)
    if not d or not isinstance(w, dict):
        return ""
    sub = w.get("dir") or _safe_dir(w.get("name"), w.get("id") or "作品")
    path = os.path.join(d, sub)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return ""
    return path


def _next_idx(col, wid):
    """这个作品里的下一页序号（新作品从 01 开始）。"""
    return max([int(c.get("idx") or 0) for c in col["cards"]
                if (c.get("work") or "") == wid] or [0]) + 1


def _rel_file(w, idx):
    return "%s/%02d.png" % (w.get("dir") or _safe_dir(w.get("name"), w.get("id") or "作品"),
                            int(idx))


# ─── 画风名（LoRA 组合自动命名）────────────────────────────

def _short(name):
    return re.sub(r"\.safetensors$", "", str(name or ""), flags=re.I)[:18]


def _combo_name(loras):
    """`[{slot,name,strength}]` → 「ningen 0.8 · 90sAnime 0.7」这种自动名。"""
    on = [l for l in (loras or []) if l.get("on", True)]
    if not on:
        return "底模原味"
    return " · ".join("%s %g" % (_short(l.get("name")),
                                 float(l.get("strength") or 1.0)) for l in on)


def _wf(base):
    return (load_skill(base) or {}).get("workflow") or {}


def _norm_enabled(base, raw):
    """前端传来的槽位 → 只留开着的 `[{slot,name,strength}]`；非法返回 None。

    槽号必须是**这条渠道模板里真有的**槽：三个底模的槽位排布互不相同
    （`moss-yume` 的 1/2/3 号槽就不是 `moss-rs` 的那三条），串了会静默挂错
    LoRA，不如直接退。

    存下来的画风 / 卡片只带 `[{slot,name,strength}]`（没有 `on` 字段）——那本来就是
    「开着的这几条」，所以缺 `on` 一律当开着，只有显式 `on: false` 才算关。
    """
    raw = [dict(x, on=x.get("on", True)) if isinstance(x, dict) else x
           for x in (raw or [])]
    slots, errs, _warn = lora_slots.normalize(raw)
    if errs:
        return None
    names = {s["slot"]: s["name"] for s in lora_slots.read_slots(_wf(base))}
    out = []
    for s in slots:
        if not s.get("on"):
            continue
        if s["slot"] not in names:
            return None
        out.append({"slot": s["slot"], "name": names[s["slot"]],
                    "strength": s.get("strength", 1.0)})
    out.sort(key=lambda x: x["slot"])
    return out


def _full_slots(base, enabled):
    """把「开着的几条」摊成渠道全部槽位——没开的也要显式写 off。

    只传开着的几条的话，`apply_slots` 碰不到其余槽，模板里默认开着的那些
    （比如 `moss-qunyou` 的 16/34/35）会偷偷留在图上。
    """
    want = {int(l["slot"]): l for l in (enabled or []) if l.get("slot")}
    out = []
    for s in lora_slots.read_slots(_wf(base)):
        w = want.get(int(s["slot"]))
        out.append({"slot": s["slot"], "name": s["name"],
                    "strength": float(w["strength"]) if w else s["strength"],
                    "on": bool(w)})
    return out


# ─── 出图 ─────────────────────────────────────────────────

def _owner():
    from app.features.chat import routes as chat_routes
    return chat_routes._owner() or "__anonymous__"


def _norm_seed(raw):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return None, "seed 要填整数（留空 = 随机）"
    if not 0 <= v <= 2 ** 31 - 1:
        return None, "seed 超出 0 ~ 2147483647"
    return v, None


def _drop_stage_file(path):
    """删 MOSS 暂存输出里的原件（只认 STAGE_DIR 里的文件，别处一概不碰）。"""
    try:
        root = os.path.abspath(STAGE_DIR)
        p = os.path.abspath(path)
        if p == root or os.path.commonpath([p, root]) != root:
            return
        os.remove(p)
        d = os.path.dirname(p)
        while d and d != root and os.path.commonpath([d, root]) == root:
            try:
                os.rmdir(d)                # 只删空目录
            except OSError:
                break
            d = os.path.dirname(d)
    except (OSError, ValueError):
        log.warning("MOSS 跑图台：清理暂存图失败 %s", path, exc_info=True)


def _finish(cid, card, file_ref, seed, secs):
    """图跑完了：把暂存输出里那张复制成这一格的图（覆盖旧图），再删暂存原件。

    落在 `card["file"]` 指的位置——作品集里是 `<作品文件夹>/<页序号>.png`，
    生图页是根目录 `<编号>.png`。
    """
    src = gen_api._local_file(file_ref)
    if not card.get("file"):
        card["file"] = "%02d.png" % int(card.get("no") or 0)
    dst = _card_path(cid, dict(card))
    if not dst:
        card["state"] = "error"
        card["error"] = "图跑完了，但文件找不到"
        card["job"] = ""
        return
    if not src:
        # 上次已经 copy 成功、删了暂存原件，只差最后存档就崩了：卡片位置有图
        # 就当收尾成功，别把可用的新图标成失败。
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            card.update(state="done", seed=seed,
                        secs=secs, error="", job="", ts=time.time(),
                        rev=(card.get("rev") or 0) + 1)
            return
        card["state"] = "error"
        card["error"] = "图跑完了，但文件找不到"
        card["job"] = ""
        return
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
    except OSError as e:
        card["state"] = "error"
        card["error"] = "存图失败：%s" % e
        card["job"] = ""
        return
    # 复制成功后删掉暂存原件：最终只留 MOSS 自己卡片目录这一份。
    _drop_stage_file(src)
    card.update(state="done", seed=seed,
                secs=secs, error="", job="", ts=time.time(),
                rev=(card.get("rev") or 0) + 1)


def _watch(cid, no, job):
    """盯着这条任务，出结果就把图落到卡片上。进程重启会跟着没，重启后由
    `_ensure_watch` 补挂、或 `_reconcile` 按账本收尾。"""
    deadline = time.time() + 3600
    while time.time() < deadline:
        if job.get("state") in ("done", "error", "cancelled"):
            break
        time.sleep(1.0)
    with _LOCK:
        col = _load_col(cid)
        if not col:
            return
        card = _find_card(col, no)
        # 卡片已被别的新任务接管（或被删过图）就别覆盖：旧任务的结果作废。
        if not card or card.get("job") != job.get("id"):
            return
        if job.get("state") == "done" and job.get("file"):
            _finish(cid, card, job["file"], job.get("seed"), job.get("secs"))
        else:
            card["state"] = "error"
            card["error"] = (job.get("error") or
                             ("等太久了，这一格没跑完"
                              if job.get("state") in ("queued", "running")
                              else "这张没跑完"))
            card["job"] = ""
        _save_col(cid, col)


_WATCHING = set()
_WATCH_LOCK = threading.Lock()


def _ensure_watch(cid, no, job):
    """给进行中的 job 挂一个 _watch；同一 (cid, 卡号, job_id) 只挂一个。

    重启后 restore_jobs 只重建 image/routes 的 _JOBS 与 _run 线程，mosspad 的
    _watch 不会自动回来——不补挂的话任务画完了没人 _finish 落图到卡片。
    """
    jid = str(job.get("id") or "")
    if not jid:
        return
    key = (cid, int(no), jid)
    with _WATCH_LOCK:
        if key in _WATCHING:
            return
        _WATCHING.add(key)

    def _run_watch():
        try:
            _watch(cid, no, job)
        finally:
            with _WATCH_LOCK:
                _WATCHING.discard(key)

    threading.Thread(target=_run_watch, daemon=True).start()


def _reconcile(cid, col):
    """进程重启过：还挂着「排队/在画」的卡片按账本收尾。返回改没改。"""
    # 启动头几秒网页任务还没恢复进 _JOBS，不能凭 _JOBS 查不到就判死清 job。
    if gen_api.web_restore_pending():
        return False
    changed = False
    for card in col["cards"]:
        if card.get("state") not in ("queued", "running"):
            continue
        jid = card.get("job") or ""
        job = gen_api._JOBS.get(jid) if jid else None
        if job is not None and job.get("state") in ("queued", "running"):
            _ensure_watch(cid, int(card.get("no") or 0), job)   # 还在跑，确保 watcher 在
            continue
        row = (gen_api._ledger_find(job=jid, owner=card.get("owner") or "")
               if jid else None)
        if job is not None and job.get("state") == "done" and job.get("file"):
            _finish(cid, card, job["file"], job.get("seed"), job.get("secs"))
        elif row and row.get("state") == "done" and row.get("file"):
            _finish(cid, card, row["file"], row.get("seed"), row.get("secs"))
        else:
            card["state"] = "error"
            card["error"] = ((job or row or {}).get("error")
                             or "服务重启过，这一格没跑完")
            card["job"] = ""
        changed = True
    return changed


def _pub_card(cid, c):
    no = int(c.get("no") or 0)
    idx = int(c.get("idx") or no or 0)
    has = _has_img(cid, c)
    d = {"no": no, "idx": idx, "work": c.get("work") or "",
         "prompt": c.get("prompt") or "", "base": c.get("base") or "",
         "loras": c.get("loras") or [], "style": _combo_name(c.get("loras")),
         "width": c.get("width"), "height": c.get("height"),
         "steps": c.get("steps"), "cfg": c.get("cfg"), "seed": c.get("seed"),
         # 二次采样（2026-12-19）：老卡片没存过 → 默认关。
         "hires": c.get("hires") or moss_hires.defaults(),
         "state": c.get("state") or ("done" if has else "empty"),
         "error": c.get("error") or "", "secs": c.get("secs"),
         "rev": c.get("rev") or 0,
         # 对比图只是「画风库里那张已有封面」的 id，不重跑、不占图位（最多 3 个）
         "cmp": c.get("cmp") or [],
         "img": ("/api/mosspad/img/%s/%d?v=%s"
                 % (cid, no, c.get("rev") or 0)) if has else ""}
    if c.get("origin_no"):                   # 归档进预设空间前的原编号（如 原 42 号）
        d["origin_no"] = int(c["origin_no"])
    return d


# ─── 预设空间（2026-12-20）──────────────────────────────────

def _space_meta(col):
    """预设空间里锁死的预设快照（底模 + LoRA）；老/坏数据给安全缺省。"""
    pr = col.get("preset") if isinstance(col.get("preset"), dict) else {}
    return {"base": pr.get("base") or "", "loras": pr.get("loras") or [],
            "width": pr.get("width"), "height": pr.get("height"),
            "steps": pr.get("steps"), "cfg": pr.get("cfg"),
            "hires": pr.get("hires") or moss_hires.defaults()}


def _space_count(cid, col):
    return sum(1 for c in col.get("cards") or [] if _has_img(cid, c))


def _cover_card(cid, col):
    """集合封面卡：优先用户设的 `cover_no`，否则沿用最后一张有图的。"""
    cn = col.get("cover_no")
    if cn is not None:
        try:
            c = _find_card(col, int(cn))
        except (TypeError, ValueError):
            c = None
        if c and _has_img(cid, c):
            return c
    for c in reversed(col.get("cards") or []):
        if _has_img(cid, c):
            return c
    return None


def _cover_img(cid, col):
    c = _cover_card(cid, col)
    if not c:
        return ""
    return ("/api/mosspad/img/%s/%d?v=%s&w=480"
            % (cid, int(c["no"]), c.get("rev") or 0))


def _source_img(col):
    sc = col.get("source_col") or ""
    try:
        sn = int(col.get("source_no") or 0)
    except (TypeError, ValueError):
        return ""
    return ("/api/mosspad/img/%s/%d?w=480" % (sc, sn)) if sc and sn else ""


def _space_info(space_id):
    """来源卡片上挂的预设空间摘要：{id,name,source_col,source_no,count}；不在返回 None。"""
    if not _is_ps(space_id):
        return None
    col = _load_col(space_id)
    if not col:
        return None
    return {"id": space_id, "name": col.get("name") or space_id,
            "source_col": col.get("source_col") or "",
            "source_no": int(col.get("source_no") or 0),
            "count": _space_count(space_id, col)}


def _ps_id(src_cid, no):
    """预设空间 id 跟来源一一对应：`ps_<来源集>_<卡号>`（如 ps_pad_41）。"""
    return "%s%s_%d" % (PS_PREFIX, _safe_dir(src_cid, "col")[:24], int(no))


def _ensure_preset_space(src_cid, col, card, no):
    """找/建这张卡片的预设空间（调用方持锁）。返回 (sid, space, created)。"""
    sid = card.get("preset_space") or ""
    space = _load_col(sid) if sid and _is_ps(sid) else None
    if space:
        return sid, space, False
    sid = _ps_id(src_cid, no)
    space = _load_col(sid)
    if space:                             # 卡片上没记但文件夹还在（重连）
        card["preset_space"] = sid
        return sid, space, False
    base = card.get("base") or ""
    if base not in BASE_IDS:
        raise ValueError("这张图没记底模，建不了预设空间")
    preset = {"base": base, "loras": card.get("loras") or [],
              "width": card.get("width"), "height": card.get("height"),
              "steps": card.get("steps"), "cfg": card.get("cfg"),
              "hires": card.get("hires") or moss_hires.defaults()}
    _ensure_dirs()
    space = {"name": "%d号预设" % int(no), "kind": "preset",
             "source_col": src_cid, "source_no": int(no),
             "source_name": _combo_name(preset["loras"]),
             "preset": preset, "created": time.time(),
             "cards": [], "works": []}
    os.makedirs(_col_dir(sid), exist_ok=True)
    _save_col(sid, space)
    card["preset_space"] = sid
    return sid, space, True


# ─── 画风库 ───────────────────────────────────────────────

def _load_styles():
    styles = _read_json(STYLES_JSON, {}).get("styles")
    return styles if isinstance(styles, list) else []


def _save_styles(styles):
    _write_json(STYLES_JSON, {"styles": styles})


def _new_style_id():
    return "s" + format(int(time.time() * 1000), "x") + os.urandom(2).hex()


def _pub_style(s):
    d = dict(s)
    d["cover"] = ("/api/mosspad/cover/%s" % s["id"]) if s.get("cover") else ""
    return d


def _loras_from_png(path):
    """从 ComfyUI 写进 PNG 的 `prompt` 里把开着的 LoRA 槽读出来；读不出返回 None。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            raw = im.info.get("prompt")
        if not raw:
            return None
        slots = lora_slots.read_slots(json.loads(raw))
    except Exception:                                   # noqa: BLE001
        log.warning("读不出 %s 的 LoRA 组合", path, exc_info=True)
        return None
    return [{"slot": s["slot"], "name": s["name"], "strength": s["strength"]}
            for s in slots if s["on"]]


def _seed_styles():
    """第一次进来：把 rs_00030~00059 登记成初始 30 个画风（封面复制进画风封面）。"""
    _ensure_dirs()
    styles = []
    for i in range(30, 60):
        fn = "rs_%05d_.png" % i
        src = os.path.join(SEED_SRC_DIR, fn)
        if not os.path.isfile(src):
            continue
        loras = _loras_from_png(src)
        if loras is None:
            continue
        sid = _new_style_id()
        try:
            shutil.copyfile(src, os.path.join(COVER_DIR, sid + ".png"))
        except OSError:
            log.warning("封面复制失败 %s", src, exc_info=True)
            continue
        styles.append({"id": sid, "base": "moss-rs", "loras": loras,
                       "name": _combo_name(loras), "cover": sid + ".png",
                       "src": fn, "created": time.time()})
    _save_styles(styles)
    log.info("MOSS 跑图台：播种 %d 个初始画风", len(styles))
    return styles


# ─── 路由：底模 / 画风 ────────────────────────────────────

@bp.route("/api/mosspad/bases")
def api_bases():
    """三个基准画风（底模）+ 各自的槽位与模板参数。界面只认这一份。"""
    out = []
    for bid, label in BASES:
        wf = _wf(bid)
        if not wf:
            log.warning("MOSS 跑图台：底模渠道 %s 不在，界面少一个", bid)
            continue
        w, h = gen_params.read_size(wf)
        steps = gen_steps.read_steps(wf)
        cfgs = gen_params.read_cfg(wf)
        out.append({"id": bid, "label": label, "width": w, "height": h,
                    "steps": steps[0] if steps else None,
                    "cfg": cfgs[0] if cfgs else None,
                    "slots": lora_slots.read_slots(wf),
                    # 二次采样（2026-12-19）：下拉选项与默认值（默认关 / 15 步 / Realskin）
                    "hires": {"options": moss_hires.options(),
                              "default": moss_hires.defaults()}})
    return jsonify({"ok": True, "bases": out})


@bp.route("/api/mosspad/styles")
def api_styles():
    with _LOCK:
        if not os.path.isfile(STYLES_JSON):
            _seed_styles()
        styles = _load_styles()
    return jsonify({"ok": True, "styles": [_pub_style(s) for s in styles]})


@bp.route("/api/mosspad/styles", methods=["POST"])
def api_style_create():
    """存为画风：拿这一格的图当封面 + 当前 LoRA 组合登记成**新**画风。"""
    data = request.get_json(silent=True) or {}
    cid = str(data.get("col") or PAD_ID).strip()
    try:
        no = int(data.get("no"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "要指定用哪张图当封面"}), 400
    with _LOCK:
        col = _load_col(cid)
        card = _find_card(col, no) if col else None
        if not card or not _has_img(cid, card):
            return jsonify({"ok": False, "error": "这一格还没有图"}), 400
        if _is_ps(cid):
            # 预设空间锁死了底模 + LoRA：存画风也用这份快照，避免前端传错/卡片旧数据
            locked = _space_meta(col)
            base = locked["base"]
            if base not in BASE_IDS:
                return jsonify({"ok": False, "error": "预设空间没记有效的底模"}), 400
            loras = _norm_enabled(base, locked["loras"])
        else:
            base = str(data.get("base") or "").strip()
            if base not in BASE_IDS:
                return jsonify({"ok": False, "error": "先选一个底模"}), 400
            loras = _norm_enabled(base, data.get("loras"))
        if loras is None:
            return jsonify({"ok": False, "error": "LoRA 槽位不对"}), 400
        styles = _load_styles()
        style = None
        action = "created"
        if _is_ps(cid):
            # 一个预设空间只对应一个画风：再次存画风只换封面，不新增渠道
            style = next((x for x in styles if x.get("preset_space") == cid), None)
            if style:
                action = "updated"
        sid = style.get("id") if style else _new_style_id()
        cover_name = (style.get("cover") if style else "") or (sid + ".png")
        _ensure_dirs()
        dst = os.path.join(COVER_DIR, cover_name)
        tmp = dst + ".tmp"
        shutil.copyfile(_card_path(cid, dict(card)), tmp)
        os.replace(tmp, dst)
        if style:
            style["base"] = base
            style["loras"] = loras
        else:
            style = {"id": sid, "base": base, "loras": loras,
                     "name": _combo_name(loras), "cover": cover_name,
                     "fav": False, "created": time.time()}
            if _is_ps(cid):
                style["preset_space"] = cid
            styles.append(style)
        _save_styles(styles)
        sync_warning = ""
        channel = ""
        try:
            from app.features.mosspad import style_sync
            channel = style_sync.hot_sync_style(style)
        except Exception as e:                         # noqa: BLE001
            log.warning("MOSS 画风库：新画风同步 QQ 渠道失败", exc_info=True)
            sync_warning = "画风已保存，但同步 QQ 跑图台渠道失败：%s" % e
    out = _pub_style(style)
    return jsonify({"ok": True, "style": out, "channel": channel,
                    "action": action, "warning": sync_warning})


@bp.route("/api/mosspad/styles/<sid>", methods=["PATCH"])
def api_style_patch(sid):
    """改画风登记：重命名 / 收藏（只改 styles.json，不碰封面和图）。

    收藏是站主自己点出来的，跟着画风条目走（删画风一起没）；老条目没有
    `fav` 字段按未收藏算，不用迁移。
    """
    if not _STYLE_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "画风 id 不对"}), 400
    data = request.get_json(silent=True) or {}
    with _LOCK:
        styles = _load_styles()
        s = next((x for x in styles if x.get("id") == sid), None)
        if not s:
            return jsonify({"ok": False, "error": "没有这个画风"}), 404
        if "name" in data:
            name = re.sub(r"\s+", " ", str(data.get("name") or "")).strip()
            if not name:
                return jsonify({"ok": False, "error": "名字不能是空的"}), 400
            if len(name) > 40:
                return jsonify({"ok": False, "error": "名字太长了（最多 40 字）"}), 400
            s["name"] = name
        if "fav" in data:
            s["fav"] = bool(data.get("fav"))
        _save_styles(styles)
        sync_warning = ""
        channel = ""
        if "name" in data:
            try:
                from app.features.mosspad import style_sync
                channel = style_sync.hot_sync_style(s)
            except Exception as e:                     # noqa: BLE001
                log.warning("MOSS 画风库：改名同步 QQ 渠道失败", exc_info=True)
                sync_warning = "画风已改名，但同步 QQ 跑图台失败：%s" % e
    out = _pub_style(s)
    return jsonify({"ok": True, "style": out, "channel": channel,
                    "warning": sync_warning})


@bp.route("/api/mosspad/styles/<sid>", methods=["DELETE"])
def api_style_del(sid):
    if not _STYLE_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "画风 id 不对"}), 400
    with _LOCK:
        styles = _load_styles()
        keep = [s for s in styles if s.get("id") != sid]
        if len(keep) == len(styles):
            return jsonify({"ok": False, "error": "没有这个画风"}), 404
        _save_styles(keep)
        cover = os.path.join(COVER_DIR, sid + ".png")
        if os.path.isfile(cover):
            os.remove(cover)
        sync_warning = ""
        channel = ""
        try:
            from app.features.mosspad import style_sync
            channel = style_sync.hot_prune_style(sid) or ""
        except Exception as e:                         # noqa: BLE001
            log.warning("MOSS 画风库：删画风同步移除 QQ 渠道失败", exc_info=True)
            sync_warning = "画风已删除，但移除 QQ 跑图台渠道失败：%s" % e
    return jsonify({"ok": True, "channel": channel, "warning": sync_warning})


# ─── 路由：作品集 / 卡片 ──────────────────────────────────

@bp.route("/api/mosspad/cols")
def api_cols():
    _ensure_dirs()
    out = []
    for name in sorted(os.listdir(COLS_DIR)):
        col = _load_col(name)
        if not col:
            continue
        cover = _cover_img(name, col)
        out.append({"id": name, "name": col.get("name") or name,
                    "count": sum(1 for c in col["cards"] if _has_img(name, c)),
                    "cover": cover, "created": col.get("created") or 0})
    out.sort(key=lambda x: x["created"])
    return jsonify({"ok": True, "cols": out})


@bp.route("/api/mosspad/cols", methods=["POST"])
def api_col_create():
    name = _clean_name((request.get_json(silent=True) or {}).get("name"))
    if not name:
        return jsonify({"ok": False, "error": "给作品集起个名字"}), 400
    with _LOCK:
        _ensure_dirs()
        if os.path.exists(os.path.join(COLS_DIR, name)):
            return jsonify({"ok": False, "error": "已经有一个叫这个名字的作品集了"}), 400
        os.makedirs(os.path.join(COLS_DIR, name))
        _save_col(name, {"name": name, "created": time.time(), "cards": [],
                         "works": []})
    return jsonify({"ok": True, "col": {"id": name, "name": name}})


@bp.route("/api/mosspad/col/<cid>/card/<int:no>/preset-space", methods=["POST"])
def api_preset_space_open(cid, no):
    """点卡片上的「预设空间」：有就进，没有就照这张卡的预设建一个空间文件夹。

    预设（底模 + LoRA + 采样参数快照）建空间那一刻写死进空间自己的
    collection.json，以后进空间只能基于它跑图（api_gen 对 ps_ 集强制用这份）。
    """
    with _LOCK:
        col = _load_col(cid)
        card = _find_card(col, no) if col else None
        if not card:
            return jsonify({"ok": False, "error": "没有这一格"}), 404
        try:
            sid, _space, created = _ensure_preset_space(cid, col, card, no)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        _save_col(cid, col)          # 新建 / 重连都可能改了卡上的 preset_space 指针
    return jsonify({"ok": True, "created": created, "space": _space_info(sid)})


@bp.route("/api/mosspad/preset-spaces")
def api_preset_spaces():
    """所有预设空间（给对比图选择器 & 状态用）。"""
    _ensure_dirs()
    out = []
    for name in sorted(os.listdir(PS_DIR)):
        if not _is_ps(name):
            continue
        col = _load_col(name)
        if not col:
            continue
        cover = _cover_img(name, col)
        out.append({"id": name, "name": col.get("name") or name,
                    "source_col": col.get("source_col") or "",
                    "source_no": int(col.get("source_no") or 0),
                    "source_img": _source_img(col),
                    "count": _space_count(name, col),
                    "cover": cover, "created": col.get("created") or 0})
    out.sort(key=lambda x: x["created"])
    return jsonify({"ok": True, "spaces": out})


@bp.route("/api/mosspad/col/<cid>")
def api_col(cid):
    with _LOCK:
        col = _load_col(cid, create=(cid == PAD_ID))
        if not col:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        if _reconcile(cid, col):
            _save_col(cid, col)
        cards = []
        cover_card = _cover_card(cid, col) if _is_ps(cid) else None
        cover_no = int(cover_card["no"]) if cover_card else None
        for c in col["cards"]:
            pub = _pub_card(cid, c)
            sid = c.get("preset_space") or ""
            if sid:                        # 来源卡片带上「预设空间 · N 张」徽标数据
                pub["preset_space"] = _space_info(sid) or {"id": sid, "exists": False, "count": 0}
            if _is_ps(cid):
                pub["is_cover"] = (cover_no is not None and int(c.get("no") or 0) == cover_no)
            cards.append(pub)
        works = [_pub_work(cid, col, w) for w in col["works"]]
        body = {"ok": True, "id": cid, "name": col.get("name") or cid,
                "cards": cards, "works": works}
        if _is_ps(cid):
            pr = _space_meta(col)
            body.update({"kind": "preset",
                         "source_col": col.get("source_col") or "",
                         "source_no": int(col.get("source_no") or 0),
                         "source_name": col.get("source_name") or "",
                         "source_img": _source_img(col),
                         "cover_no": col.get("cover_no"),
                         "cover_img": _cover_img(cid, col),
                         "preset": pr, "preset_style": _combo_name(pr["loras"])})
    return jsonify(body)


@bp.route("/api/mosspad/col/<cid>/works", methods=["POST"])
def api_work_create(cid):
    """在建好的作品集里新建一个「作品」（一档，装着这个小作品的若干页）。"""
    if cid == PAD_ID:
        return jsonify({"ok": False, "error": "生图页不分作品"}), 400
    if _is_ps(cid):
        return jsonify({"ok": False, "error": "预设空间不分作品"}), 400
    body = request.get_json(silent=True) or {}
    name = _clean_name(body.get("name"))
    with _LOCK:
        col = _load_col(cid)
        if not col:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        if not name:
            name = "作品_%02d" % (len(col["works"]) + 1)
        if any((w.get("name") or "") == name for w in col["works"]):
            return jsonify({"ok": False, "error": "这个作品集里已经有一个叫这个名字的作品了"}), 400
        w = {"id": _new_work_id(), "name": name, "created": time.time(),
             "dir": _work_dir_unique(col, name, "作品")}
        col["works"].append(w)
        _work_dir_path(cid, w)          # 空作品也先把文件夹建好，盘上一眼能看到位
        _save_col(cid, col)
        pub = _pub_work(cid, col, w)
    return jsonify({"ok": True, "work": pub})


@bp.route("/api/mosspad/col/<cid>/work/<wid>", methods=["PATCH"])
def api_work_rename(cid, wid):
    if not _WORK_ID_RE.match(wid or ""):
        return jsonify({"ok": False, "error": "作品 id 不对"}), 400
    name = _clean_name((request.get_json(silent=True) or {}).get("name"))
    if not name:
        return jsonify({"ok": False, "error": "名字不能为空"}), 400
    with _LOCK:
        col = _load_col(cid)
        w = _find_work(col, wid) if col else None
        if not w:
            return jsonify({"ok": False, "error": "没有这个作品"}), 404
        if any((x.get("name") or "") == name and x.get("id") != wid
               for x in col["works"]):
            return jsonify({"ok": False, "error": "这个名字已经被别的作品用了"}), 400
        if _is_watermark_work(w):
            # 水印作品分类靠磁盘目录 `水印/<tag>/...`，改名只改展示名，不动文件夹。
            w["name"] = name
            _save_col(cid, col)
            return jsonify({"ok": True, "work": _pub_work(cid, col, w)})
        old_dir = w.get("dir") or ""
        new_dir = _work_dir_unique(col, name, "作品", exclude=wid)
        w["name"] = name
        w["dir"] = new_dir
        # 磁盘上的文件夹跟着改名；这一档的卡片 `file` 前缀一起换。
        root = _col_dir(cid) or ""
        old_path = os.path.join(root, old_dir) if old_dir else ""
        new_path = os.path.join(root, new_dir) if new_dir else ""
        if old_path and new_path and old_dir != new_dir and os.path.isdir(old_path) \
                and not os.path.isdir(new_path):
            try:
                os.rename(old_path, new_path)
            except OSError as e:
                return jsonify({"ok": False, "error": "改文件夹名失败：%s" % e}), 500
        for c in col["cards"]:
            if (c.get("work") or "") != wid:
                continue
            f = str(c.get("file") or "")
            if old_dir and f.startswith(old_dir + "/"):
                c["file"] = new_dir + "/" + f[len(old_dir) + 1:]
        _work_dir_path(cid, w)
        _save_col(cid, col)
        pub = _pub_work(cid, col, w)
    return jsonify({"ok": True, "work": pub})


@bp.route("/api/mosspad/col/<cid>/work/<wid>", methods=["DELETE"])
def api_work_del(cid, wid):
    """删作品：这一档的页、提示词、图片一起删（前端另有二次确认）。"""
    with _LOCK:
        col = _load_col(cid)
        w = _find_work(col, wid) if col else None
        if not w:
            return jsonify({"ok": False, "error": "没有这个作品"}), 404
        for c in [c for c in col["cards"] if (c.get("work") or "") == wid]:
            path = _card_path(cid, dict(c))
            if path and os.path.isfile(path):
                os.remove(path)
            legacy = _legacy_path(cid, c.get("no") or 0)
            if legacy and os.path.isfile(legacy):
                os.remove(legacy)
        # 这一档的文件夹整个删掉（里面的图已经跟着上面删干净了）
        d = _col_dir(cid)
        sub = w.get("dir") or ""
        path = os.path.join(d, sub) if d and sub else ""
        if path and os.path.isdir(path):
            try:
                shutil.rmtree(path)
            except OSError:
                log.warning("MOSS 跑图台：删作品目录失败 %s", sub, exc_info=True)
        if _is_watermark_work(w) and d and path:
            _prune_empty_parents(d, path)
        col["cards"] = [c for c in col["cards"] if (c.get("work") or "") != wid]
        col["works"] = [x for x in col["works"] if x.get("id") != wid]
        _save_col(cid, col)
    return jsonify({"ok": True})


@bp.route("/api/mosspad/col/<cid>/work/<wid>/clone", methods=["POST"])
def api_work_clone(cid, wid):
    """扩展：拿这一档的**提示词**建一档新的，页数一样、一张图都没有。

    不带 base / LoRA / 采样参数——新那档是拿来换画风重跑的，画风由跑的时候
    用哪套决定（空页会按当时选的画风跑）。
    """
    body = request.get_json(silent=True) or {}
    name = _clean_name(body.get("name"))
    with _LOCK:
        if _is_ps(cid):
            return jsonify({"ok": False, "error": "预设空间不分作品"}), 400
        col = _load_col(cid)
        w = _find_work(col, wid) if col else None
        if not w:
            return jsonify({"ok": False, "error": "没有这个作品"}), 404
        if _is_watermark_work(w):
            return jsonify({"ok": False, "error": "水印作品不能扩展"}), 400
        if not name:
            name = (w.get("name") or "作品") + "_副本"
        if any((x.get("name") or "") == name for x in col["works"]):
            return jsonify({"ok": False, "error": "这个作品集里已经有一个叫这个名字的作品了"}), 400
        src = sorted([c for c in col["cards"] if (c.get("work") or "") == wid],
                     key=lambda c: int(c.get("no") or 0))
        if not src:
            return jsonify({"ok": False, "error": "这一档还没有页，没东西可扩展"}), 400
        nw = {"id": _new_work_id(), "name": name, "created": time.time(),
              "dir": _work_dir_unique(col, name, "作品")}
        col["works"].append(nw)
        _work_dir_path(cid, nw)
        no = _next_no(col)
        for i, c in enumerate(src):
            col["cards"].append({"no": no + i, "idx": i + 1, "work": nw["id"],
                                 "rev": 0, "file": _rel_file(nw, i + 1),
                                 "state": "empty",
                                 "prompt": c.get("prompt") or ""})
        _save_col(cid, col)
        pub = _pub_work(cid, col, nw)
    return jsonify({"ok": True, "work": pub})


@bp.route("/api/mosspad/col/<cid>/work/<wid>/watermark", methods=["POST"])
def api_work_watermark(cid, wid):
    """给作品批量叠水印，生成独立水印作品（2026-12-22 站主要）。

    原作品只读不动；成品落到 `水印/<水印标记>/<原作品文件夹>/`，并在作品集里
    登记成一张 `kind=watermark` 的独立作品卡片。同一个作品 + 同一个水印标记
    重跑时复用原水印作品并覆盖旧页；不同水印文字各自一个分类目录。
    """
    if cid == PAD_ID or _is_ps(cid):
        return jsonify({"ok": False, "error": "只有作品集里的作品能加水印"}), 400
    if not _WORK_ID_RE.match(wid or ""):
        return jsonify({"ok": False, "error": "作品 id 不对"}), 400
    data = request.get_json(silent=True) or {}
    items = comic_watermark.normalize_marks(data.get("marks") or [])
    if not items:
        return jsonify({"ok": False, "error": "没有水印：先在图上点一下放水印、填上文字"}), 400
    mark_dicts = [{"text": t, "x": x, "y": y} for t, x, y in items]
    try:
        opacity = float(data.get("opacity", 0.55))
    except (TypeError, ValueError):
        opacity = 0.55
    opacity = max(0.05, min(1.0, opacity)) if opacity == opacity else 0.55
    try:
        size = float(data.get("size") or 0.045)
    except (TypeError, ValueError):
        size = 0.045
    size = max(0.01, min(0.12, size))
    shadow = data.get("shadow", True) is not False
    tag = comic_watermark.safe_name(items[0][0], fallback="wm")

    with _LOCK:
        col = _load_col(cid)
        if not col:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        src_work = _find_work(col, wid)
        if not src_work:
            return jsonify({"ok": False, "error": "没有这个作品"}), 404
        if _is_watermark_work(src_work):
            return jsonify({"ok": False, "error": "水印作品不能再加水印，请回原作品操作"}), 400
        source_cards = sorted(
            [c for c in col["cards"]
             if (c.get("work") or "") == wid and _has_img(cid, c)],
            key=lambda c: (int(c.get("idx") or 0), int(c.get("no") or 0)))
        if not source_cards:
            return jsonify({"ok": False, "error": "这个作品还没有图，先出图再加"}), 400
        want = set()
        for x in (data.get("pages") or []):
            try:
                want.add(int(x))
            except (TypeError, ValueError):
                continue
        picked = [c for c in source_cards
                  if not want or int(c.get("no") or 0) in want]
        if not picked:
            return jsonify({"ok": False, "error": "至少勾一页要加水印的图"}), 400

        target = None
        for w in col.get("works") or []:
            if not _is_watermark_work(w):
                continue
            meta = w.get("watermark") or {}
            if meta.get("source_work") == wid and meta.get("tag") == tag:
                target = w
                break
        created = target is None
        source_name = src_work.get("name") or wid
        source_dir = src_work.get("dir") or source_name
        if created:
            base_name = _clean_name(data.get("name")) or \
                "%s_水印_%s" % (source_name, tag)
            target = {"id": _new_work_id(),
                      "name": _unique_work_name(col, base_name),
                      "created": time.time(),
                      "dir": _wm_dir_unique(cid, col, tag, source_dir),
                      "kind": _WM_KIND}
            col["works"].append(target)
            _work_dir_path(cid, target)

        wm_meta = {"text": items[0][0], "tag": tag,
                   "source_work": wid, "source_name": source_name,
                   "marks": [{"text": t, "x": x, "y": y} for t, x, y in items],
                   "opacity": opacity, "size": size, "shadow": shadow,
                   "updated": time.time()}
        old_cards = []
        if not created:
            old_cards = [c for c in col["cards"]
                         if (c.get("work") or "") == target["id"]]
            col["cards"] = [c for c in col["cards"]
                            if (c.get("work") or "") != target["id"]]

        root = _col_dir(cid)
        work_dir = _work_dir_path(cid, target)
        next_no = _next_no(col)
        used_idxs = set()
        done, skipped, new_paths = [], [], set()
        for sc in picked:
            src = _card_path(cid, dict(sc))
            if not src or not os.path.isfile(src):
                skipped.append(sc.get("no"))
                continue
            try:
                idx = int(sc.get("idx") or 0) or (len(done) + len(skipped) + 1)
            except (TypeError, ValueError):
                idx = len(done) + len(skipped) + 1
            while idx in used_idxs:
                idx += 1
            used_idxs.add(idx)
            dst = os.path.join(work_dir, "%02d.png" % idx)
            dst_rel = "%s/%02d.png" % (target.get("dir") or "", idx)
            try:
                comic_watermark.stamp(src, dst, mark_dicts, opacity=opacity,
                                      size=size, shadow=shadow)
            except Exception as exc:      # noqa: BLE001
                log.warning("MOSS 水印失败 页%s: %s", sc.get("idx"), exc)
                skipped.append(sc.get("no"))
                continue
            card = {"no": next_no, "idx": idx, "work": target["id"],
                    "rev": 1, "file": dst_rel, "state": "done",
                    "prompt": sc.get("prompt") or "",
                    "base": sc.get("base") or "",
                    "loras": sc.get("loras") or [],
                    "width": sc.get("width"), "height": sc.get("height"),
                    "steps": sc.get("steps"), "cfg": sc.get("cfg"),
                    "seed": sc.get("seed"),
                    "hires": sc.get("hires") or moss_hires.defaults()}
            col["cards"].append(card)
            new_paths.add(os.path.abspath(dst))
            done.append(sc.get("no"))
            next_no += 1

        if not done:
            if created:
                col["works"] = [w for w in col["works"] if w["id"] != target["id"]]
                if work_dir and os.path.isdir(work_dir):
                    shutil.rmtree(work_dir, ignore_errors=True)
            else:
                col["cards"].extend(old_cards)
            return jsonify({"ok": False, "error": "没有成功生成水印图"}), 400

        for oc in old_cards:
            p = _card_path(cid, dict(oc))
            if p and os.path.abspath(p) not in new_paths and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        target["watermark"] = wm_meta
        _save_col(cid, col)
        pub = _pub_work(cid, col, target)
    return jsonify({"ok": True, "work": pub, "created": created,
                    "count": len(done), "skipped": skipped, "tag": tag,
                    "dir": target.get("dir") or ""})


@bp.route("/api/mosspad/col/<cid>", methods=["DELETE"])
def api_col_del(cid):
    if cid == PAD_ID:
        return jsonify({"ok": False, "error": "生图页不能删"}), 400
    if _is_ps(cid):
        return jsonify({"ok": False, "error": "预设空间跟着来源卡片走，在来源卡片上删"}), 400
    d = _col_dir(cid)
    if not d or not os.path.isdir(d):
        return jsonify({"ok": False, "error": "没有这个作品集"}), 404
    with _LOCK:
        # 2026-12-20：集里卡片挂了预设空间 → 连整个预设空间文件夹一起删掉
        col = _load_col(cid)
        for c in (col or {}).get("cards") or []:
            sid = c.get("preset_space") or ""
            sd = _col_dir(sid) if _is_ps(sid) else ""
            if sd and os.path.isdir(sd):
                try:
                    shutil.rmtree(sd)
                except OSError:
                    log.warning("MOSS 跑图台：删预设空间目录失败 %s", sid, exc_info=True)
        shutil.rmtree(d)
    return jsonify({"ok": True})


@bp.route("/api/mosspad/col/<cid>/card/<int:no>", methods=["DELETE"])
def api_card_del(cid, no):
    """删掉这一格（卡）：图、提示词、画风组合、对比图一起删，不留空位。

    2026-12-18 站主要：删完留一张「空位·可以重跑」的壳太乱了，删除就该是删卡。
    编号不重排（`_next_no` 取 max+1），所以剩下的卡号会留空档，不会串页。
    """
    with _LOCK:
        col = _load_col(cid)
        card = _find_card(col, no) if col else None
        if not card:
            return jsonify({"ok": False, "error": "没有这一格"}), 404
        path = _card_path(cid, dict(card))
        if path and os.path.isfile(path):
            os.remove(path)
        sid = card.get("preset_space") or ""
        col["cards"] = [c for c in col["cards"] if (c.get("no") or 0) != no]
        if col.get("cover_no") == no:
            col.pop("cover_no", None)
        _save_col(cid, col)
        # 2026-12-20：删的是「来源卡片」→ 连它的整个预设空间文件夹一起删掉
        # （在预设空间里面删单张图走的是同一接口，但那张卡不带 preset_space，不会误删）
        sd = _col_dir(sid) if _is_ps(sid) else ""
        if sd and os.path.isdir(sd):
            try:
                shutil.rmtree(sd)
            except OSError:
                log.warning("MOSS 跑图台：删预设空间目录失败 %s", sid, exc_info=True)
    return jsonify({"ok": True, "removed": no})


@bp.route("/api/mosspad/col/<cid>/card/<int:no>/cover", methods=["PATCH"])
def api_card_cover(cid, no):
    """预设空间里选一张图当封面（只记页码，不动图）。"""
    if not _is_ps(cid):
        return jsonify({"ok": False, "error": "只有预设空间可以设封面"}), 400
    with _LOCK:
        col = _load_col(cid)
        card = _find_card(col, no) if col else None
        if not card:
            return jsonify({"ok": False, "error": "没有这一格"}), 404
        if not _has_img(cid, card):
            return jsonify({"ok": False, "error": "这一格还没有图，设不了封面"}), 400
        col["cover_no"] = int(no)
        _save_col(cid, col)
        out = {"cover_no": int(no), "cover_img": _cover_img(cid, col),
               "is_cover": True}
    return jsonify(dict(out, ok=True))


@bp.route("/api/mosspad/col/<cid>/card/<int:no>/cmp", methods=["PATCH"])
def api_card_cmp(cid, no):
    """这一格的对比图：最多 3 个，可以是画风库的画风，也可以是任何作品集里的一页。

    存的是带前缀的引用：`sty:<画风id>` / `card:<编号>`（本集） / `p:<作品集id>/<编号>`
    （可以跨作品集，比如拿作品二第 10 格来跟作品一的第 10 格比）。老数据里的裸画风 id 也认。
    纯展示、不重跑；存进 collection.json 是为了下次打开大图还在。
    """
    ids = (request.get_json(silent=True) or {}).get("styles")
    if not isinstance(ids, list):
        return jsonify({"ok": False, "error": "styles 要是数组"}), 400
    with _LOCK:
        col = _load_col(cid)
        card = _find_card(col, no) if col else None
        if not card:
            return jsonify({"ok": False, "error": "没有这一格"}), 404
        known = {s.get("id") for s in _load_styles()}
        pics = {c.get("no") for c in (col.get("cards") or [])
                if (c.get("no") or 0) != no and _has_img(cid, c)}
        keep = []

        def _page_ok(cid2, n):
            if n == no and cid2 == cid:
                return False                     # 别拿自己跟自己比
            other = _load_col(cid2)
            if not other:
                return False
            oc = _find_card(other, n)
            return bool(oc) and _has_img(cid2, oc)

        for ref in ids:
            ref = str(ref or "").strip()
            head, _, val = ref.partition(":")
            if head == "card":
                try:
                    n = int(val)
                except (TypeError, ValueError):
                    continue
                ref = "card:%d" % n
                if n in pics and ref not in keep:
                    keep.append(ref)
            elif head == "p":
                cid2, sep, nstr = val.rpartition("/")
                if not sep or not cid2:
                    continue
                try:
                    n = int(nstr)
                except (TypeError, ValueError):
                    continue
                ref = "p:%s/%d" % (cid2, n)
                if ref not in keep and _page_ok(cid2, n):
                    keep.append(ref)
            elif head == "sty":
                if val in known and ref not in keep:
                    keep.append(ref)
            elif ref in known:                        # 老格式：裸画风 id
                ref = "sty:" + ref
                if ref not in keep:
                    keep.append(ref)
        if len(keep) > 3:
            return jsonify({"ok": False, "error": "最多 3 个对比图"}), 400
        card["cmp"] = keep
        _save_col(cid, col)
        pub = _pub_card(cid, card)
    return jsonify({"ok": True, "card": pub})


@bp.route("/api/mosspad/gen", methods=["POST"])
def api_gen():
    """生图：新建一格（不给 `no`）或重跑某一格（给 `no`，覆盖那一张）。

    出图走 5174 统一队列；本接口只负责登记卡片 + 起一个 watcher 收尾。
    """
    data = request.get_json(silent=True) or {}
    cid = str(data.get("col") or PAD_ID).strip()
    locked = None
    if _is_ps(cid):
        # 预设空间锁死预设：底模 + LoRA 一律用空间里存的那份快照，前端传什么都忽略
        scol = _load_col(cid)
        if not scol:
            return jsonify({"ok": False, "error": "没有这个预设空间"}), 404
        locked = _space_meta(scol)
        if locked["base"] not in BASE_IDS:
            return jsonify({"ok": False, "error": "预设空间没记有效的底模"}), 400
    if locked:
        base = locked["base"]
        enabled = [dict(l) for l in locked["loras"]]
    else:
        base = str(data.get("base") or "").strip()
        if base not in BASE_IDS:
            return jsonify({"ok": False, "error": "先选一个底模"}), 400
        enabled = _norm_enabled(base, data.get("loras"))
        if enabled is None:
            return jsonify({"ok": False, "error": "LoRA 槽位不对"}), 400
    prompt = str(data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"ok": False, "error": "提示词是空的"}), 400
    if len(prompt) > _MAX_PROMPT:
        return jsonify({"ok": False, "error": "提示词太长了"}), 400
    steps, err = gen_steps.normalize(data.get("steps"))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    cfg, err = gen_params.normalize_cfg(data.get("cfg"))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    size, err, _note = gen_params.normalize_size(data.get("width"),
                                                 data.get("height"))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    seed, err = _norm_seed(data.get("seed"))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    hires, err = moss_hires.normalize(data.get("hires"))
    if err:
        return jsonify({"ok": False, "error": err}), 400

    with _LOCK:
        col = _load_col(cid, create=(cid == PAD_ID))
        if not col:
            return jsonify({"ok": False, "error": "没有这个作品集"}), 404
        created = data.get("no") is None
        padlike = (cid == PAD_ID or _is_ps(cid))   # 生图页 / 预设空间：不分作品、01 起编号
        work = str(data.get("work") or "").strip()
        w = _find_work(col, work) if work else None
        if _is_watermark_work(w):
            return jsonify({"ok": False, "error": "水印作品不能直接跑图"}), 400
        if created:
            # 作品集（非生图页）里新页必须落在某一档作品里：作品集内页只列作品，
            # 没有归属的页在界面上根本没地方显示。
            if not padlike and not w:
                return jsonify({"ok": False, "error": "先新建一个作品，再往里面跑"}), 400
            no = _next_no(col)
            if padlike:
                idx, rel = no, "%02d.png" % no
            else:
                idx = _next_idx(col, work)
                _work_dir_path(cid, w)
                rel = _rel_file(w, idx)
            card = {"no": no, "idx": idx, "work": work, "rev": 0,
                    "file": rel, "state": "empty"}
            col["cards"].append(card)
            before = None
        else:
            no = int(data["no"])
            card = _find_card(col, no)
            if not card:
                return jsonify({"ok": False, "error": "没有这一格"}), 404
            cw = _find_work(col, card.get("work") or "")
            if _is_watermark_work(cw):
                return jsonify({"ok": False, "error": "水印作品不能直接跑图"}), 400
            # 老卡补字段：不是生图页、有作品、但还没页序号/文件路径的
            if not padlike and card.get("work") and not card.get("idx"):
                cw = _find_work(col, card.get("work"))
                if cw:
                    card["idx"] = _next_idx(col, card["work"])
                    card["file"] = _rel_file(cw, card["idx"])
            # 没名额就原样退回：别把没跑成的词盖在旧图上。
            before = dict(card)
        card.update(prompt=prompt, base=base, loras=enabled, steps=steps,
                    cfg=cfg, width=size[0] if size else None,
                    height=size[1] if size else None, seed=seed,
                    hires=hires, state="queued", error="", job="")
        _save_col(cid, col)

        def _rollback():
            if created:
                col["cards"] = [x for x in col["cards"] if x is not card]
            else:
                card.clear()
                card.update(before)
            _save_col(cid, col)

        owner = _owner()
        try:
            job, busy = gen_api._enqueue_job(
                {"skill": base, "prompt": prompt,
                 "loras": _full_slots(base, enabled), "steps": steps, "cfg": cfg,
                 "width": size[0] if size else None,
                 "height": size[1] if size else None, "seed": seed,
                 "hires": hires,
                 # MOSS 走自己的暂存目录 + 独立 src：不再落 `web/生图页`，
                 # 也不会混进 `/gen` 自己的历史账本（2026-12-20）。
                 "out_dir": STAGE_OUT_REL},
                owner=owner, src="mosspad")
        except Exception:                                  # noqa: BLE001
            log.exception("MOSS 跑图台：入队失败")
            _rollback()
            return jsonify({"ok": False, "error": "入队失败，等一会儿再试"}), 500
        if job is None:
            _rollback()
            return jsonify({"ok": False, "busy": True, "error": busy}), 429
        card["job"] = job["id"]
        card["owner"] = owner
        _save_col(cid, col)
        pub = _pub_card(cid, card)
    _ensure_watch(cid, int(no), job)
    return jsonify({"ok": True, "card": pub})


# ─── 路由：图 ─────────────────────────────────────────────

def _send_img(path):
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "图不在了"}), 404
    w = gen_api._img_thumb_w(request.args.get("w"))
    if w:
        thumb = gen_api._img_thumb_file(path, w)
        if thumb:
            path = thumb
    resp = send_file(path, conditional=True, max_age=0)
    # 卡片会被重跑覆盖，所以不能 immutable；版本号在 `?v=` 上。
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.route("/api/mosspad/img/<cid>/<int:no>")
def api_img(cid, no):
    """按集合内全局编号取图；真实路径由卡片上的 `file` 决定（作品文件夹里的页）。"""
    col = _load_col(cid)
    card = _find_card(col, no) if col else None
    path = _card_path(cid, dict(card)) if card else ""
    if not path or not os.path.isfile(path):
        path = _legacy_path(cid, no)        # 还没迁移的扁平老数据
    return _send_img(path)


@bp.route("/api/mosspad/cover/<sid>")
def api_cover(sid):
    if not _STYLE_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "画风 id 不对"}), 400
    return _send_img(os.path.join(COVER_DIR, sid + ".png"))
