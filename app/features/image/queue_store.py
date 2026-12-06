#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""还没开跑的生图任务落盘（`state/processing/<proc>/<tag>.json`）。

为什么要有（2026-12-05 用户提出）：重启 5174（网页）或 qq_bot（QQ）时，
**内存队列里的任务随进程一起消失**——用户对着「正在画」等半天，图永远不来。
这份存档让重启后能把还没开跑的任务原样捞出来重跑。

## 为什么按进程分目录

5174 和 qq_bot 是两个**独立进程**，两边都有自己的内存队列。以前那本
`state/pending_jobs.json` 是两个进程共写的：模块里的 `threading.Lock` 只在
进程内有效，`add()` 又是「读全量 → 改一条 → 写全量」，两个进程同时入队必然
互相覆盖、丢记录。以前丢一条只影响「通知丢了哪个」，现在丢一条就是丢一个任务。

改成**一任务一文件**之后：

  写 = 新建一个文件（tmp + `os.replace`，原子）
  删 = 删一个文件（幂等）
  读 = 扫自己这一层目录

没有共享状态，也就不需要跨进程锁。进程之间天然按目录隔开，谁也不会恢复
别人的任务。

## 为什么不并进 job_ledger

`job_ledger` 管的是 `submitted`——**已经交给 ComfyUI、拿到 prompt_id** 的单，
恢复方式是去 `/history/<prompt_id>` 把画好的图捞回来补发。这里管的是**还没
开跑**的单，恢复方式是重新入队重画。两种语义完全不同，混在一份文件里会互相
踩（`_resume_one` 会拿没有 prompt_id 的记录去问 ComfyUI）。

## 存什么

调用方给什么存什么，模块只要求 `tag`（同时是文件名和主键）。两份落盘：

  `<tag>.json` —— 任务参数（workflow / 会话 / 渠道 / 提示词 / 种子……）
  `<tag>.png`  —— 垫图的源图字节（可选，几 MB，所以不塞 JSON）

`tag` 形如 `HT-20261205-131500-123` / `GP-20261205-131500-123`，只含
字母数字和 `-`。落在文件名里之前会校验，挡掉路径穿越。

**坏文件一律跳过**：这是保险，不能反过来把出图搞挂。
"""
import json
import logging
import os
import re
import time
import threading

from app.config import state_path

log = logging.getLogger("queue_store")

# 进程名：`web`（5174 主站）或 `qq`（qq_bot）。启动时由入口文件 `set_proc()`；
# 不设就是 web——单测和手工脚本都算 web，独立目录、互不干扰。
PROC_DEFAULT = "web"
_proc = PROC_DEFAULT

_TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")

# 目录创建要串行：多个 worker 线程可能同时第一次写盘。
_dir_lock = threading.Lock()


def set_proc(name):
    """设定本进程的存档目录。入口文件启动时调一次。"""
    global _proc
    name = str(name or "").strip() or PROC_DEFAULT
    if not _TAG_RE.match(name):
        raise ValueError("非法进程名：%r" % name)
    _proc = name
    return _proc


def proc():
    return _proc


def _root(proc=None):
    """`state/processing/<proc>/`。测试进程会自动落到临时 state 目录。

    从 `state_path` 反推目录，是为了跟 `job_ledger` / `comfy_gate` 那些
    状态文件**用同一套落点规则**——测试进程自动隔离，生产恒在 `state/`。

    `proc` 显式传时用传的：网页任务台账（routes 的 `_JOBS`）落在 `webjobs`
    这一层，跟队列层分开——两层都由网页端恢复，但重建方式不一样。
    """
    base = os.path.dirname(state_path("_"))
    return os.path.join(base, "processing", str(proc or _proc))


def _ensure_dir(proc=None):
    d = _root(proc)
    with _dir_lock:
        os.makedirs(d, exist_ok=True)
    return d


def _json_path(tag, proc=None):
    return os.path.join(_root(proc), tag + ".json")


def _blob_path(tag, proc=None):
    return os.path.join(_root(proc), tag + ".png")


def _check_tag(tag):
    tag = str(tag or "")
    if not _TAG_RE.match(tag) or tag in (".", ".."):
        return ""
    return tag


def _atomic_write(path, data):
    """tmp + os.replace：同盘原子替换，读的一方永远看不到半截文件。"""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save(rec, blob=None, proc=None):
    """记一条任务。`blob` 是垫图的源图字节（PNG），没有就传 None。

    返回是否落盘成功。**写失败只记日志、不抛**——存档是保险，不能反过来
    把出图搞挂（跟 job_ledger 同一个口径）。
    """
    rec = dict(rec or {})
    tag = _check_tag(rec.get("tag"))
    if not tag:
        log.warning("存档缺 tag 或 tag 非法，跳过：%r", rec)
        return False
    rec.setdefault("created", time.time())
    rec.setdefault("pid", os.getpid())
    rec.setdefault("proc", proc or _proc)
    try:
        _ensure_dir(proc)
        payload = json.dumps(rec, ensure_ascii=False).encode("utf-8")
        _atomic_write(_json_path(tag, proc), payload)
        if blob:
            _atomic_write(_blob_path(tag, proc), blob)
        return True
    except (OSError, TypeError, ValueError):
        log.warning("任务存档写盘失败（不影响本次出图）：%s", tag, exc_info=True)
        return False


def load_blob(tag, proc=None):
    """取垫图源图字节；没有/读不出来返回 None。"""
    tag = _check_tag(tag)
    if not tag:
        return None
    try:
        with open(_blob_path(tag, proc), "rb") as f:
            return f.read()
    except OSError:
        return None


def load_all(proc=None):
    """读出这一层目录里的全部任务，按入队时间**从旧到新**排。

    先入先出：重启后先恢复的应该是当年排在前面的那张。坏文件跳过。
    """
    root = _root(proc)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    rows = []
    for name in names:
        if not name.endswith(".json"):
            continue
        tag = name[:-5]
        if not _check_tag(tag):
            continue
        try:
            with open(os.path.join(root, name), "r", encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            log.warning("任务存档读不出来，跳过：%s", name, exc_info=True)
            continue
        if not isinstance(rec, dict):
            continue
        rec.setdefault("tag", tag)
        rows.append(rec)
    rows.sort(key=lambda r: float(r.get("created") or 0))
    return rows


def drop(tag, proc=None):
    """任务终结（出图 / 失败 / 超时 / 取消）→ 删掉这两个文件。幂等。"""
    tag = _check_tag(tag)
    if not tag:
        return False
    ok = True
    for path in (_json_path(tag, proc), _blob_path(tag, proc)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            ok = False
            log.warning("任务存档删不掉：%s", path, exc_info=True)
    return ok


def clear(proc=None):
    """删掉这一层目录里的**全部**存档，返回删了几个文件。

    两个用处：测试之间清场（测试进程共用一个 state 目录，不清就会串味）；
    管理端「清空队列」时一起清，免得清完队列重启又把单恢复回来。
    只认 `.json` / `.png`，目录里的别的文件不碰。
    """
    root = _root(proc)
    n = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if not name.endswith((".json", ".png")):
            continue
        try:
            os.remove(os.path.join(root, name))
            n += 1
        except OSError:
            log.warning("任务存档清不掉：%s", name, exc_info=True)
    return n


def prune(max_age=6 * 3600, proc=None):
    """删掉超过 `max_age` 秒的存档，返回删了几条。

    什么时候会有这种残留：`_finish` 没走到的路径（被强杀、蓝屏）。重启时
    先 `load_all()` 恢复，恢复不了的（参数坏 / 渠道下架）留在盘上就成了垃圾。
    默认 6 小时——比任何一张图的最大排队 + 出图时间都长。
    """
    now = time.time()
    n = 0
    for rec in load_all(proc):
        try:
            old = now - float(rec.get("created") or 0) > max_age
        except (TypeError, ValueError):
            old = True
        if old and drop(rec.get("tag"), proc):
            n += 1
    return n
