"""ComfyUI 输出目录分流：谁喊的图，就存进谁自己的文件夹。

## 它解决什么

`output/` 平铺着两千多张图，找「上周那个群画的那张」只能靠文件名猜。
ComfyUI 的 `SaveImage` 本来就支持 `filename_prefix` 带子目录（`qq/群_1/anima/Anima`），
目录不存在它会自己建 —— 所以不用我们搬文件，只要在**提交前**把前缀改掉。

## 目录长什么样

```
output/
├─ qq/
│  ├─ 群_885143276/anima-line/Anima_00042_.png
│  └─ 私聊_2596056376/qwen_image_v1/QwenI2I_00013_.png
├─ web/
│  ├─ 生图页/silver/Anima_00043_.png
│  └─ 漫画_C20261018-01/anima-line/Anima_00044_.png
└─ Anima_00045_.png        ← 你自己在 ComfyUI 终端手跑的（不带前缀改动）
```

## 关键取舍

- **只改保存节点**（`SaveImage` / `BatchPromptImageGenerator` 这三类）的前缀，
  不搬文件。搬完 `/view` 就找不到它了，还得给每一处取图逻辑补「去哪个目录找」；
  让 ComfyUI 自己往子目录里写，磁盘上一步到位，也没有「还没归档」的中间态。
- **改写必须幂等**：静默重抽 / 超时重跑会把同一个 workflow 再提交一次，
  每次都只取原前缀的 `basename` 再拼目录，不会叠成 `a/b/a/b/Anima`。
- **目录名只用号码**（`群_123` / `私聊_456`）：群名会改、会带 `:` `?` 这类
  非法字符，号码不会。要名字的那种做法见 `_safe` 的注释。
- **取图跟着要带 `subfolder`**：`output_images()` 直接返回相对路径
  （`qq/群_1/anima/Anima_0001_.png`），下游拿到的还是**一个字符串**，
  函数签名一个都不用改；真正拆开只在打 `/view` 那几处（`split_rel`）。
"""

import copy
import logging
import os
import re

log = logging.getLogger("comfy_out")

# Windows 路径里的非法字符 + 控制字符。群号是数字，其实碰不到；留着是为了
# 哪天把群名放进来（`_safe("原神:交流")` → `原神_交流`）也不会炸。
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# 相对路径的层级上限：防着哪天拼出个七八层的怪路径。
# 2026-11-24 从 4 提到 5：群友的漫画挪进 `工作台/` 之后最深的一条是
# `工作台/群友漫画台/<QQ>/<作品>/<渠道>`（5 段），停在 4 会把渠道名截掉、
# 两本书的图全糊在一个目录里。
_MAX_DEPTH = 5


def _safe(seg):
    """把一段路径文字变成能放进 Windows 文件名的样子。"""
    s = _BAD.sub("_", str(seg or "")).strip()
    s = s.strip(". ")                       # Windows 不允许结尾是点/空格
    return s or "_"


def split_rel(name):
    """`"qq/群_1/anima/Anima_0001_.png"` → `("Anima_0001_.png", "qq/群_1/anima")`。

    没有子目录时 subfolder 返回空串，正好是 ComfyUI `/view` 的默认值。
    反斜杠一并认（掉进日志/账本里的路径可能是 Windows 形态）。
    """
    s = str(name or "").replace("\\", "/").strip("/")
    if "/" not in s:
        return s, ""
    d, f = s.rsplit("/", 1)
    return f, d


def _join(*parts):
    segs = []
    for p in parts:
        for seg in str(p or "").replace("\\", "/").split("/"):
            seg = _safe(seg) if seg else ""
            if seg:
                segs.append(seg)
    return "/".join(segs[:_MAX_DEPTH])


def session_base(target, target_id):
    """会话 → 顶层目录。`group`/`private` 是 image_jobs 的两种 target。

    **网页侧（target=None）落 `工作台/`**（2026-11-24 用户拍板）：
    「网页端的工作台，要单独一个文件夹存，叫做"工作台"，不要和我的 web 混淆
    啊……工作台就存群友网页端的生图，你不要什么东西都放到我自己的文件夹
    里面 D:\\AI\\ComfyUI-nightly\\output\\web，这个是我自己用的文件夹」。

    `web/` 从此只放站主自己的东西（他本人跑图台 / 漫画台 / moss 台出的图），
    网页工作台上群友出的图一律进 `工作台/生图页/<渠道>/`。
    """
    if target == "group":
        return _join("qq", "群_%s" % target_id)
    if target == "private":
        return _join("qq", "私聊_%s" % target_id)
    return _join("工作台", "生图页")


def base_for(job):
    """这个任务该落哪个目录（不含渠道那一层）。

    `job.out_dir` 优先：漫画工作台把它设成 `web/漫画_<任务号>`，因为任务号只有
    它在入队时知道（见 `comic._submit`）。其余情况按 target 推断：
    `None` 就是网页侧（生图页 / 网页对话生成）。
    """
    out = str(getattr(job, "out_dir", "") or "").strip()
    if out:
        return _join(out)
    return session_base(getattr(job, "target", None),
                        getattr(job, "target_id", None))


def body_for_target(target, target_id, skill):
    """按 target 直接算目录体，不经过 Job（重启补发那条路要用）。"""
    base = session_base(target, target_id)
    skill = str(skill or "").strip()
    return _join(base, skill) if skill else base


def body_for(job):
    """完整的目录体：`<会话>/<渠道>`，作为 `filename_prefix` 的前半截。"""
    base = base_for(job)
    skill = str(getattr(job, "skill", "") or "").strip()
    return _join(base, skill) if skill else base


# 会往 output 目录写图的节点（skills/ 里现存的三种）。判据不用「等于
# SaveImage」是因为 `_persona_fast` / 漫画批量用的是
# `BatchPromptImageGenerator`（一次出一串），漏掉它那一整类图就还躺在根目录。
_SAVERS = ("SaveImage", "BatchPromptImageGenerator",
           "DualModelBatchPromptImageGenerator")


def _is_saver(node):
    ct = str((node or {}).get("class_type") or "")
    return ct in _SAVERS or ct.startswith("SaveImage")


def stamp(workflow, body):
    """把 workflow 里所有保存节点的前缀改成 `<body>/<原名>`，返回**新**对象。

    新对象而不是原地改：`process` 会拿同一份 `job.workflow` 反复提交（重抽、
    重跑），原地改虽然幂等但会把「原名前缀」丢在 job 上，出问题不好追。
    找不到保存节点时原样返回（云端渠道 / 非常规工作流，不该因此卡住）。
    """
    if not isinstance(workflow, dict) or not body:
        return workflow
    out = copy.deepcopy(workflow)
    hit = False
    for node in out.values():
        if not isinstance(node, dict) or not _is_saver(node):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        cur = str(inputs.get("filename_prefix") or "ComfyUI")
        # 只留最后一段再拼目录：重复调用不会叠成 a/b/a/b/Anima。
        name = os.path.basename(cur.replace("\\", "/")) or "ComfyUI"
        inputs["filename_prefix"] = "%s/%s" % (str(body).strip("/"), name)
        hit = True
    return out if hit else workflow


def describe(job):
    """日志用：这张图会落到哪个目录。"""
    return body_for(job) or "output 根目录"


def local_output_path(rel, root=None):
    """相对路径 → ComfyUI output 目录里的绝对路径（**不要求文件已存在**）。

    和 `local_output_file` 共用同一套越界校验；后者只负责「文件真的在盘上」
    这一层，方便取图。重画回收旧产物时，旧文件是存在的、新文件刚落盘，都走
    这里算路径，免得两处各写一份 `..` / 盘符判断。
    """
    if root is None:
        from app.config import COMFYUI_OUTPUT_DIR
        root = COMFYUI_OUTPUT_DIR
    root = (root or "").strip()
    if not root:
        return None
    parts = [x for x in str(rel or "").replace("\\", "/").split("/") if x]
    if not parts or ".." in parts:
        return None
    root_abs = os.path.abspath(root)
    path = os.path.abspath(os.path.join(root_abs, *parts))
    try:
        if os.path.commonpath([path, root_abs]) != root_abs:   # 越界
            return None
    except ValueError:              # 不同盘符时 commonpath 会抛
        return None
    return path


def local_output_file(rel, root=None):
    """相对路径 → ComfyUI output 目录里的真实文件；没有就返回 None。

    2026-11-10 从 `main._local_output_file` 下沉到这里：跑图台 `/api/gen/img`
    也要走「先读盘、再打 /view」，两份路径校验迟早漂移（和 `usage.py` 落后
    `config.py` 是同一类事故）。

    **为什么必须读盘**：2026-10-18 实测，图 21:05:00 已写盘、21:05:01 RAM
    守卫重启 ComfyUI，浏览器 21:05:04 / 21:05:15 两次取图全 404，21:05:31
    服务回来后同样地址才 200。而 `<img>` 拿到 404 不会自己重试，用户看到
    的就是「生成成功、前端显示失败」。取图不该依赖一个随时会重启的服务。

    返回 None 的三种情形都退回 `/view` 代理：`COMFYUI_OUTPUT_DIR` 没配
    （远端 ComfyUI，本机没有 output 目录）、路径越界、或文件不在那儿。
    `..` 一律不认——那不是我们写出去的路径。

    `root` 不传就按 `app.config.COMFYUI_OUTPUT_DIR`；`main` 侧显式传它自己的
    模块级变量，好让既有测试照旧 patch 而不用改一圈。
    """
    path = local_output_path(rel, root)
    return path if path and os.path.isfile(path) else None


def prune_orphan_panel_runs(body, keep_panels, root=None):
    """收敛任务目录里的格产物：不在剧本的整格删，在剧本的只留最新一张。

    `keep_panels` 是当前剧本的格号集合。文件名按 `_stamp_panel_no` 的约定解析
    `<前缀>_<格号>_<序号>_.png`；没有格号的老手工图不动，其他渠道目录也不动。
    同一格留序号最大的那张（split 两遍时就是第二遍的成品），旧的删掉。
    """
    probe = local_output_path(str(body or "").strip("/") + "/_probe", root)
    if not probe:
        return []
    directory = os.path.dirname(probe)
    keep = {str(n).strip().zfill(2) for n in (keep_panels or [])}
    removed = []
    kept_runs = {}
    try:
        names = os.listdir(directory)
    except OSError:
        return removed
    for f in names:
        if not f.lower().endswith(".png"):
            continue
        m = re.match(r"^.*_(\d+)_(\d+)_?\.png$", f, re.I)
        if not m:
            continue                         # 没有格号的老图，不碰
        panel = m.group(1).zfill(2)
        path = os.path.join(directory, f)
        if panel not in keep:
            try:
                os.remove(path)
                removed.append(f)
            except OSError:
                pass
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        kept_runs.setdefault(panel, []).append((int(m.group(2)), mtime, f))
    for runs in kept_runs.values():
        best = max(runs, key=lambda x: (x[0], x[1]))[2]
        for _, _, f in runs:
            if f == best:
                continue
            try:
                os.remove(os.path.join(directory, f))
                removed.append(f)
            except OSError:
                pass
    return removed


def prune_same_panel_runs(rel, panel_no, root=None):
    """删掉同一格在 ComfyUI output 里的历史运行图，只留 `rel` 这一张。

    漫画「从底图重画」一格时，`SaveImage` 每次都会追加全局序号：
    `QwenI2I_04_00001_.png` → `QwenI2I_04_00002_.png`。成品 `final/<格号>_final.png`
    是覆盖的，但 output 目录会一格攒出多张，用户看到的就是「重画后图越来越多」。
    这里按 `<前缀>_<格号>_` 只清同格旧图，不碰其他格，也不碰 raw 底图。

    只在**新图成功落盘后**调用；清不掉时返回空列表，不影响主流程。
    """
    keep = local_output_path(rel, root)
    if not keep or not os.path.isfile(keep):
        return []
    name = os.path.basename(keep)
    token = ("_%02d_" % int(panel_no)
             if str(panel_no).isdigit() else "_%s_" % str(panel_no))
    idx = name.find(token)
    if idx < 0:
        return []
    prefix = name[:idx] + token          # `QwenI2I_04_`
    directory = os.path.dirname(keep)
    removed = []
    try:
        names = os.listdir(directory)
    except OSError:
        return removed
    for f in names:
        if f == name or not f.lower().endswith(".png"):
            continue
        if not f.startswith(prefix):
            continue
        try:
            os.remove(os.path.join(directory, f))
            removed.append(f)
        except OSError:
            pass
    return removed


# ─── 大图压成 JPG（2026-12-14，用户拍板「JPG q95、无色度抽样」）──────────
#
# 起因：krea2 族末尾换成 4x 写实超分之后，2496×3648 的 PNG 从 8.5MB 涨到
# 15MB（`4xNMKDSuperscale` 在平滑区也烘焙了一层高频颗粒，而 PNG 是无损
# 编码、对颗粒极贵）。同一张图存 JPG q95 + 4:4:4 只有 3.5MB，PSNR 41.7dB
# ——肉眼看不出，40 以下才开始在纯色渐变里出色块。
#
# **只给超过阈值的图动手**：绝大多数渠道出 1~3MB 的 PNG，一个都不碰，下游
# 对 `.png` 后缀的假设全部不受影响；会被换成 `.jpg` 的只有 krea2 4x、rs29、
# miao 这类十几 MB 的大图（2026-12-14 全库 6917 张里只有 110 张 >10MB）。
#
# 为什么不在 ComfyUI 里直接出 JPG：内置保存节点只有 png / exr / avif
# （`SaveImageAdvanced` 实测），`SaveImage` 的 PNG 是写死的；为此改 ComfyUI
# 源码或加自定义节点都会在下次升级时被覆盖，还得多重启一个进程。
_COMPACT_OVER_MB = 6.0
_COMPACT_QUALITY = 95


def compact_image(rel, root=None):
    """太大的 PNG → 同目录同名的 JPG（q95、色度不抽样），返回新的相对路径。

    幂等：`.jpg` 已经躺在盘上就直接用它（不重编码、不重删）。
    **任何一步出错都原样返回 rel**——省磁盘是优化，不能变成「出图失败」的新
    原因。原 PNG 只在 JPG 确实写出来、且确实更小时才删。

    调用点：`image_jobs.output_images()`，也就是图刚落盘、任何下游（发图 /
    记账 / 网页地址 / 漫画台下载）还没拿到路径之前。
    """
    rel = str(rel or "").replace("\\", "/").strip("/")
    if not rel.lower().endswith(".png"):
        return rel
    jpg_rel = rel[:-4] + ".jpg"
    png_path = local_output_path(rel, root)
    jpg_path = local_output_path(jpg_rel, root)
    if not png_path or not jpg_path:
        return rel                       # 远端 ComfyUI / 路径不合法
    if os.path.isfile(jpg_path) and os.path.getsize(jpg_path):
        _drop(png_path)                  # 上次压过了（PNG 可能没删干净）
        return jpg_rel
    try:
        size = os.path.getsize(png_path)
    except OSError:
        return rel                       # 图还没写盘 / 被清理了
    if size <= _COMPACT_OVER_MB * 1024 * 1024:
        return rel
    tmp = jpg_path + ".tmp"
    try:
        from PIL import Image
        with Image.open(png_path) as im:
            im.convert("RGB").save(tmp, "JPEG", quality=_COMPACT_QUALITY,
                                   subsampling=0, optimize=False)
        if not os.path.isfile(tmp) or not os.path.getsize(tmp):
            raise RuntimeError("转码后是空文件")
        os.replace(tmp, jpg_path)
    except Exception as e:               # noqa: BLE001 — 什么错都不该让出图挂
        log.warning("大图转 JPG 失败，保留 PNG：%s（%s）", rel, e)
        _drop(tmp)
        return rel
    if os.path.getsize(jpg_path) >= size:
        _drop(jpg_path)                  # 极少数（本来就不是照片）反而更大
        return rel
    _drop(png_path)
    log.info("大图转 JPG：%s → %s（%.1fMB → %.1fMB）", rel, jpg_rel,
             size / 1024 / 1024, os.path.getsize(jpg_path) / 1024 / 1024)
    return jpg_rel


def _drop(path):
    """删文件，删不掉就算了（Windows 上文件被占着是常态）。"""
    try:
        os.remove(path)
    except OSError:
        pass

