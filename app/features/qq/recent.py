"""会话级「最近一张图」的两个槽（2026-12-04 用户拍板）。

QQ 里对方几乎不引用图：要么先把图发上来、下一句才说要改哪儿，要么对着机器人
刚出的图说「脚不对」。两种情况都要「图就在眼前」，所以这里各留一个槽：

- `user`：私聊里对方最近一条**带图消息**的图（原始直链）。群聊不记——群友一般
  自己引用（用户口径：这一条只对私聊做）。
- `bot`：本会话最近一次**真发出去**的出图（本地副本 + 那次的 prompt / skill /
  seed），用来接「指出画面哪里错」的那一轮。

进程内、不落盘、一槽只留一张。重启后为空，等于「没有可指代的图」，退回让用户
发一张的老路。每条会话最多两张图的内存占用，超过 _MAX_SESSIONS 就按时间淘汰最旧的。
"""

import os
import threading
import time

_MAX_SESSIONS = 200

_lock = threading.Lock()
_slots = {"user": {}, "bot": {}}


def _trim(kind):
    """会话数超过上限时，按时间戳淘汰最旧的那批（调用方已持锁）。"""
    store = _slots[kind]
    if len(store) <= _MAX_SESSIONS:
        return
    oldest = sorted(store.items(), key=lambda kv: kv[1].get("ts", 0))
    for key, _ in oldest[:len(store) - _MAX_SESSIONS]:
        store.pop(key, None)


def note_user_image(session_key, url):
    """记下对方最近一条带图消息的图。url 是 QQ 图片直链或 fileid 伪地址。"""
    if not session_key or not url:
        return
    with _lock:
        _slots["user"][session_key] = {"url": str(url), "ts": time.time()}
        _trim("user")


def get_user_image(session_key):
    with _lock:
        slot = _slots["user"].get(session_key)
        return dict(slot) if slot else None


def note_bot_image(session_key, filename, prompt="", skill="", seed=None,
                   tag=""):
    """记下刚发出去的那张图。filename 是 ComfyUI 输出的相对路径。

    图在这里就压缩成 data URL 存着：下一轮「脚不对」要模型真的看见它，而
    output 目录里的原图动辄十几 MB，每轮现读现压不值得。
    """
    if not session_key or not filename:
        return
    path, data_url = "", ""
    try:
        from app.features.image import out as image_out
        path = image_out.prepare_for_send(filename)
    except Exception:                              # noqa: BLE001
        path = ""
    try:
        if path and os.path.isfile(path):
            from app.integrations.vision import to_data_url
            with open(path, "rb") as f:
                data_url = to_data_url(f.read())
    except Exception:                              # noqa: BLE001
        data_url = ""
    with _lock:
        _slots["bot"][session_key] = {
            "path": path, "data_url": data_url, "prompt": prompt or "",
            "skill": skill or "", "seed": seed, "tag": tag or "",
            "ts": time.time(),
        }
        _trim("bot")


def get_bot_image(session_key):
    with _lock:
        slot = _slots["bot"].get(session_key)
        return dict(slot) if slot else None


def forget(session_key):
    with _lock:
        _slots["user"].pop(session_key, None)
        _slots["bot"].pop(session_key, None)
