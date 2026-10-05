"""用户私有渠道的 token 用量账本：按渠道累计「已用多少 token」。

用户 2026-10-05 的需求：给每个私有渠道设一个 **token 上限**（以万为单位，
比如「1000 万」），用完之后：
  1. 发一条通知给用户 —— 「该渠道额度 1000 万 token 已耗尽，已切换到下一个渠道」；
  2. 默认把这条渠道**拉黑一小时**，防止反复去撞同一个报错（额度耗尽通常返回
     429/402，每轮白撞一次会白白拖慢响应）；
  3. 若所有私有渠道都用完了，回落公共链，并再通知一句
     「所有渠道共 X 万 token 耗尽，已切换到公共渠道」。

**跟 app/usage.py 的区别**（很重要，别混）：
- `usage.py` 记的是**按天、按会话**（group_xxx/private_xxx）的账，是给管理页
  看「今天谁烧了多少」的；
- 这里记的是**按渠道、累计**（跨天不重置）的账，是给「这个渠道还剩多少额度」
  判断用的——额度是用户充的一次性总额，按天重置就永远用不完，判断会失效。
- 两者在 `_record_usage` 里同点采集、各记各的，互不干扰。

**账本键**：跟 llm._priv_key 同一口径 —— (平台, 模型, key 尾部六位)。
之所以带 key 尾：同一平台换一把 key 就是换了一个额度池，不能把旧账算到新的头上。

**落盘**：BASE_DIR/channel_used.json（gitignore 内）。跨进程重启保留——
额度累计不能因为重启就清零，否则「用完了」永远触发不了。写盘节流，
与 usage 同样的原子写（临时文件 + replace）。
"""

import json
import logging
import os
import threading
import time

from app.config import BASE_DIR

log = logging.getLogger("channel_quota")

# 落盘节流：两次写盘的最小间隔（秒）。额度判断看内存，落盘只为跨重启保留。
_FLUSH_INTERVAL = 10.0

# 渠道额度耗尽后的默认拉黑时长（秒）。用户明确要求「默认拉黑一个小时」，
# 防止反复去请求同一个已耗尽的额度池拿报错。
EXHAUST_TTL = float(os.getenv("CHANNEL_EXHAUST_TTL", "3600"))

_lock = threading.Lock()
# {(platform, model, key_tail): 已用 token 数}
_used = {}
_dirty = False
_last_flush = 0.0
_loaded = False


def _store_path():
    return os.path.join(BASE_DIR, "channel_used.json")


def _key(platform, model, api_key):
    """账本键：平台 + 模型 + key 尾部六位（与 llm._priv_key 同口径）。

    传进来的是**明文 key**（内部用），落盘前只存尾部——账本文件里不留明文 key。
    """
    k = str(api_key or "")
    return "%s|%s|%s" % (str(platform or "").lower(),
                         str(model or ""), k[-6:])


def _load_locked():
    """把磁盘账本读进内存（只读一次）。调用方必须已持锁。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(_store_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k, v in data.items():
                try:
                    _used[k] = int(v or 0)
                except (TypeError, ValueError):
                    continue
    except (OSError, ValueError):
        pass


def _flush_locked(force=False):
    """写盘（原子写）。调用方必须已持锁。"""
    global _dirty, _last_flush
    if not _dirty:
        return
    if not force and time.time() - _last_flush < _FLUSH_INTERVAL:
        return
    path = _store_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_used, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        _dirty = False
        _last_flush = time.time()
    except OSError as e:
        log.warning("渠道用量落盘失败 %s：%s", path, e)


def add_usage(platform, model, api_key, tokens):
    """给一条私有渠道累加 tokens（一次调用消耗的总量：命中 + 未命中 + 输出）。

    热路径（每轮对话/每次识图都调），必须够轻：内存累加 + 节流写盘。
    tokens <= 0 直接返回，不产生无意义的写盘。
    """
    try:
        n = int(tokens or 0)
    except (TypeError, ValueError):
        return
    if n <= 0:
        return
    k = _key(platform, model, api_key)
    with _lock:
        _load_locked()
        _used[k] = _used.get(k, 0) + n
        global _dirty
        _dirty = True
        _flush_locked()


def get_used(platform, model, api_key):
    """这条渠道累计已用多少 token（没记过就是 0）。"""
    k = _key(platform, model, api_key)
    with _lock:
        _load_locked()
        return _used.get(k, 0)


def remaining(platform, model, api_key, limit):
    """还剩多少 token；limit 为 None / <=0 = 不限，返回 None。"""
    if not limit or limit <= 0:
        return None
    return max(0, int(limit) - get_used(platform, model, api_key))


def is_exhausted(platform, model, api_key, limit):
    """这条渠道的额度是不是已经用完了。limit 空/0 = 不限 → 永远 False。"""
    if not limit or limit <= 0:
        return False
    return get_used(platform, model, api_key) >= int(limit)


def reset(platform, model, api_key):
    """把一条渠道的用量清零（管理页「重置用量」用；也方便测试）。"""
    global _dirty
    k = _key(platform, model, api_key)
    with _lock:
        _load_locked()
        if k in _used:
            _used.pop(k, None)
            _dirty = True
            _flush_locked(force=True)


def reset_all():
    """清空全部账本（测试用）。"""
    global _dirty
    with _lock:
        _used.clear()
        _dirty = True
        _flush_locked(force=True)


# 进程启动不预读——第一次用到才读，避免拖慢 import。_load_locked 内做 lazy。
