# -*- coding: utf-8 -*-
"""群聊「违规禁言」账本：AI 出图被判违规累计到阈值 → 在该群静默一段时间。

## 它解决什么（2026-10-04 用户需求）

群里 AI 画的图会过发图前审核（见 app/image_audit.py）。偶尔被判违规是正常的，
但**连续/累计很多次**说明这个群在把机器人往擦边内容上带，或者提示词被反复
踩线。用户要的是：**累计 5 次违规 → 禁言这个群 1 小时**（不回复），1 小时
后再重新累计。禁言期间被 @ / 命中关键词 → 回一句「禁言中，X点X分解封」。

## 计数口径（用户原话：「累计 5 次就禁言 1 小时，一个小时后重新累计，任何时间累计」）

- **不分天**：跨天累计（不是「每天归零」），凑满 5 次就触发。
- **只数「判违规」**，不数「审核没生效」——后者是识图服务抖动（fail-closed 的
  `failed=True`），跟内容违规无关，把它算进来会让服务一抖就把群禁了。
- 触发后**计数清零**并开始 1 小时冷却；冷却结束再从 0 累计。
- 阈值 / 时长可通过 settings.json 覆盖（`group_mute_threshold` /
  `group_mute_minutes`），默认 5 次 / 60 分钟。

## 存储形态

`state/group_mute.json`（`state/` 在 .gitignore 里，不进仓库）：

    {"groups": {
        "1103174141": {"violations": 3, "muted_until": 0.0}
    }}

`violations` 是冷却期外的累计次数；`muted_until` 是 Unix 时间戳，0 = 不在禁言。
**不设 date 字段**——计数是跨天累计的，不需要按天翻页。冷却是否结束只看
`muted_until` 和当前时间，不依赖任何定时器。

## 绝不抛错

它在发图路径（image_jobs / qq_bot）和回复判定路径上。磁盘满、JSON 被手改坏，
都只能让计数退回「进程内内存值」，**不能让出图或回复挂掉**。
"""

import json
import logging
import os
import threading
import time

from app.config import BASE_DIR

log = logging.getLogger("group_mute")

# 测试可以改它指向临时目录；生产恒为 state/group_mute.json。
PATH = os.path.join(BASE_DIR, "state", "group_mute.json")

# 默认阈值 / 禁言时长（分钟）。settings.json 可覆盖。
DEFAULT_THRESHOLD = 5
DEFAULT_MINUTES = 60

# 内存镜像：磁盘写失败时的兜底，也是「本进程刚记过什么」的唯一事实。
_state = {"groups": {}}
_unsynced = False
_lock = threading.Lock()


def _read_disk():
    """读文件；坏掉/不存在一律当空账。调用方必须已持 _lock。"""
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    groups = data.get("groups")
    if not isinstance(groups, dict):
        groups = {}
    out = {}
    for gid, slot in groups.items():
        if not isinstance(slot, dict):
            continue
        try:
            v = int(slot.get("violations") or 0)
            until = float(slot.get("muted_until") or 0)
        except (TypeError, ValueError):
            continue
        out[str(gid)] = {"violations": max(0, v), "muted_until": max(0.0, until)}
    return {"groups": out}


def _write_disk():
    """原子落盘（tmp + os.replace）。失败只记日志，不抛。调用方必须已持 _lock。"""
    global _unsynced
    try:
        d = os.path.dirname(PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False)
        os.replace(tmp, PATH)
        _unsynced = False
        return True
    except OSError:
        _unsynced = True
        log.warning("违规禁言账本写盘失败（内存计数仍然生效）", exc_info=True)
        return False


def _sync_locked():
    """把内存对齐到磁盘（上次写盘失败时例外，那时磁盘反而是旧的）。
    调用方必须已持 _lock。"""
    global _unsynced
    if not _unsynced:
        disk = _read_disk()
        if disk is not None:
            _state.update(disk)


def _slot(gid):
    """取某群的槽（调用方持锁）。没有就建一个空槽。"""
    return _state["groups"].setdefault(
        str(gid), {"violations": 0, "muted_until": 0.0})


def muted_until(group_id):
    """这个群禁言到什么时刻（Unix 时间戳）。0 / 已过期 = 没在禁言。"""
    gid = str(group_id or "")
    if not gid:
        return 0.0
    with _lock:
        _sync_locked()
        until = float(_slot(gid).get("muted_until") or 0)
    return until if until > time.time() else 0.0


def is_muted(group_id):
    """现在这个群是不是禁言中。"""
    return muted_until(group_id) > 0


def remaining_seconds(group_id):
    """还剩多少秒解封；没在禁言返回 0。"""
    u = muted_until(group_id)
    return max(0, int(u - time.time())) if u else 0


def record_violation(group_id, threshold=DEFAULT_THRESHOLD,
                     minutes=DEFAULT_MINUTES):
    """记一次「判违规」。返回 (是否因此触发禁言, 累计次数, 解封时间戳)。

    - 已在禁言期 → 不再累计（禁言期间它还画不了图，不会又判违规）。
    - 累计到 threshold → 清零 + 开始 minutes 分钟禁言，返回 dismissed=True。
    """
    gid = str(group_id or "")
    if not gid:
        return False, 0, 0.0
    try:
        threshold = max(1, int(threshold))
    except (TypeError, ValueError):
        threshold = DEFAULT_THRESHOLD
    try:
        minutes = max(1, int(minutes))
    except (TypeError, ValueError):
        minutes = DEFAULT_MINUTES

    now = time.time()
    with _lock:
        _sync_locked()
        s = _slot(gid)
        if float(s.get("muted_until") or 0) > now:
            # 禁言中：不累计（正常也到不了这里）。返回当前状态。
            return False, int(s.get("violations") or 0), float(s["muted_until"])
        n = int(s.get("violations") or 0) + 1
        if n >= threshold:
            until = now + minutes * 60
            s["violations"] = 0
            s["muted_until"] = until
            _write_disk()
            log.warning("群 %s 违规累计达 %d 次，禁言 %d 分钟（至 %s）",
                        gid, threshold, minutes,
                        time.strftime("%H:%M", time.localtime(until)))
            return True, 0, until
        s["violations"] = n
        _write_disk()
        return False, n, 0.0


def info(group_id, threshold=DEFAULT_THRESHOLD):
    """给管理页看的一条：{"violations": n, "muted_until": ts, "muted": bool,
    "remaining": secs, "threshold": n, "unmute_at_text": "X点X分"}。"""
    gid = str(group_id or "")
    if not gid:
        return {"violations": 0, "muted_until": 0.0, "muted": False,
                "remaining": 0, "threshold": threshold, "unmute_at_text": ""}
    try:
        threshold = max(1, int(threshold))
    except (TypeError, ValueError):
        threshold = DEFAULT_THRESHOLD
    with _lock:
        _sync_locked()
        s = _slot(gid)
        v = int(s.get("violations") or 0)
        until = float(s.get("muted_until") or 0)
    now = time.time()
    muted = until > now
    return {"violations": v,
            "muted_until": until if muted else 0.0,
            "muted": muted,
            "remaining": max(0, int(until - now)) if muted else 0,
            "threshold": threshold,
            "unmute_at_text": time.strftime("%H:%M", time.localtime(until))
                             if muted else ""}


def snapshot(threshold=DEFAULT_THRESHOLD):
    """全体 {群号: info}，管理页显示用。"""
    with _lock:
        _sync_locked()
        gids = list(_state["groups"].keys())
    return {g: info(g, threshold) for g in gids}


def unmute(group_id):
    """手动解封（管理页用）：清掉禁言并把计数归零。返回是否本来在禁言。"""
    gid = str(group_id or "")
    if not gid:
        return False
    with _lock:
        _sync_locked()
        s = _slot(gid)
        was = float(s.get("muted_until") or 0) > time.time()
        s["violations"] = 0
        s["muted_until"] = 0.0
        _write_disk()
    return was


def reset():
    """清空内存镜像（测试用；不动磁盘）。"""
    global _unsynced
    with _lock:
        _state["groups"] = {}
        _unsynced = False
