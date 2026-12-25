# -*- coding: utf-8 -*-
"""私聊 Agent 模式的「个人选择」：赞助用户发 /agent 打开、/api 关闭。

白名单（settings.json 的 `private_agent_users`）决定**谁有资格**切，
这个文件只记**已经切到 Agent 的那个人**。默认不在文件里 = API 模式，
所以所有人默认还是 API，不会因为进了白名单就自动多扣积分。

存储 `state/private_agent_mode.json`：

    {"active": {"1379675234": true}}

文件很小，每次直接读盘写盘（同 balance.py，不设内存镜像，避免两个进程
各有一份互相覆盖）。机器人进程写，管理员进程只读/不读。
"""

import json
import logging
import os
import threading

from app.config import state_path

log = logging.getLogger("private_agent_mode")

PATH = state_path("private_agent_mode.json")

_lock = threading.Lock()


def _read():
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    active = data.get("active")
    if not isinstance(active, dict):
        return {}
    return {str(k): True for k, v in active.items() if v is True}


def _write(active):
    try:
        d = os.path.dirname(PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"active": active}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PATH)
        return True
    except OSError:
        log.warning("私聊 Agent 模式偏好写盘失败", exc_info=True)
        return False


def active(uid):
    """该 QQ 是否自己切到了 Agent 模式（默认 False = API）。"""
    key = str(uid or "")
    if not key:
        return False
    with _lock:
        return key in _read()


def active_users():
    with _lock:
        return set(_read().keys())


def set_active(uid, on):
    """设置某人的 Agent 模式开关；返回落盘后的状态（写盘失败也返回内存意图）。"""
    key = str(uid or "")
    if not key:
        return False
    with _lock:
        data = _read()
        if on:
            data[key] = True
        else:
            data.pop(key, None)
        _write(data)
        return bool(on)


def clear(uid):
    return set_active(uid, False)

def clear_all():
    """总开关关闭时清空所有个人选择，重新打开后大家回到默认 API。"""
    with _lock:
        _write({})
