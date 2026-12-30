"""
SnowLuma（OneBot 11 兼容）HTTP API 封装 + QQ 文本适配

职责边界：只解决「一段文本 / 一张图 / 一个本机文件怎么变成 QQ 消息发出去」。
不含任何会话、触发、调度逻辑——那些在 app/qq_bot.py。

为什么需要这个文件：模型的输出是给网页端看的 Markdown，直接丢给 QQ 会
看到满屏 `**` 和 `#`，而且单条消息有长度上限会被截断。所以发送前必须
先降级成纯文本，再按段落切成若干条。
"""

import ast
import base64
import itertools
import json
import logging
import os
import re
import threading
import time

import requests

from app.config import (QQ_HTTP_URL, QQ_TOKEN, QQ_REPLY_MAX_CHARS,
                        QQ_CHAT_SPLIT_TRIGGER, QQ_CHAT_SPLIT_CHARS,
                        QQ_CHAT_SPLIT_MAX_PARTS)

log = logging.getLogger("qq_api")

# 连发多条之间的间隔。切分后的消息如果瞬间连发，容易被 QQ 判定为异常
_SEND_INTERVAL = 0.3


# ─── 发送日志：把「发给了谁」打进适配层终端 ─────────────

# SnowLuma 自己的日志有发送行但没有正文，适配层这边只有接收没有发送，
# 排查「它到底回给了谁」得两边对——干脆在发送的必经之路（本文件）补一行，
# 带上群名/昵称和内容预览。名字懒加载一次缓存住，拿不到就显示号码，
# 绝不因为取名字失败而拦发送。
_name_lock = threading.Lock()
_names = {}                 # {"group_<id>": 群名, "private_<id>": 昵称}
_names_fetched_at = 0.0     # 上次尝试拉名单的时刻（失败也要隔一阵才重试）
_NAMES_RETRY_AFTER = 600


def _display_name(kind, target_id):
    """group_<id> → 群名，private_<id> → 昵称；拿不到返回空串。"""
    global _names_fetched_at
    key = "%s_%s" % (kind, int(target_id))
    with _name_lock:
        if key not in _names and time.time() - _names_fetched_at > _NAMES_RETRY_AFTER:
            _names_fetched_at = time.time()
            for fetch, k, id_field, name_field in (
                    (get_group_list, "group", "group_id", "group_name"),
                    (get_friend_list, "private", "user_id", "nickname")):
                try:
                    for item in fetch():
                        _names["%s_%s" % (k, int(item.get(id_field, 0)))] = (
                            item.get(name_field) or "")
                except Exception:
                    pass          # 名单拿不到无所谓，发送才是正事
        return _names.get(key, "")


def group_display_name(group_id):
    """群号 → 群名，拿不到返回空串。给接话判断等日志复用。"""
    return _display_name("group", group_id)


def _send_log(kind, target_id, chunk):
    """一条实际发出的 QQ 消息打一行日志。kind: group / private。"""
    name = _display_name(kind, target_id)
    label = "群聊" if kind == "group" else "私聊"
    who = "%s(%s)" % (name, target_id) if name else str(target_id)
    log.info("发送 -> %s [%s]: %s", label, who, _preview(chunk))


def _preview(chunk):
    """把一条待发消息压成单行预览：文本取正文，其余段落用占位符。

    吞下三种形态：整条是字符串、段列表（`[{...}]`）、以及**漏了外层的单个
    段**（`{...}`）。最后那种是调用方传参少套一层造成的（`[seg]` 被当成
    「一个 chunk」），遍历它拿到的是键名而不是段，会报
    `'str' object has no attribute 'get'`。预览只是日志，不该有把事情弄挂的
    能力——这里兜住，真正的发送照旧按原样走。
    """
    if isinstance(chunk, str):
        s = chunk
    else:
        if isinstance(chunk, dict):
            chunk = [chunk]
        parts = []
        for seg in chunk:
            t = seg.get("type")
            if t == "text":
                parts.append((seg.get("data") or {}).get("text", ""))
            elif t == "image":
                parts.append("[图片]")
            else:
                parts.append("[%s]" % t)
        s = "".join(parts)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:60] + ("…" if len(s) > 60 else "")


# ─── 当前会话上下文（供工具层读取）────────────────────

# agent 一轮固定在一个线程里跑完，而 execute_tool(name, args) 的签名不便
# 再加参数（会牵动全部工具与既有测试），所以用线程本地变量传递「此刻在为
# 哪个 QQ 会话服务」——与 app/cancel.py 传递取消事件是同一套做法。
_local = threading.local()

# 轮次序号：每 bind_context 一次 +1。工具层靠它判断「这是新一轮还是同一轮里
# 的第 N 次迭代」——`execute_tool(name, args)` 的签名不便再加参数，而
# bind_context 恰好**一轮只调一次**（qq_bot 开跑前），是现成的轮次起点。
# 进程内单调递增，重启归零；只用于相等性比较，不做时间运算。
_turn_seq = itertools.count(1)


def bind_context(session_key, target, target_id, quoted_images=None,
                 own_images=None, user_text=None, quoted_text=None,
                 message_id=None, sender_uin=None, quoted_from_bot=None,
                 agent_mode=False):
    """绑定当前线程正在处理的 QQ 会话。target 取 "private" / "group"。

    quoted_images 是**本轮**消息引用（reply）到的图片直链，按被引消息里出现
    的先后排。图生图靠它才能落到「对方点名的那一张」：模型在群里看不见图片
    地址（上下文里只有 `[图片]` 占位符），报得出「第几张」却报不出链接，所以
    候选范围必须由 qq_bot 在开跑前圈死。

    own_images 是**本轮对方自己发出来的**图，按消息先后。`quoted_images` 为空
    时图生图退回用它——2026-10-04 用户拍板：发张图 + 报一句「图生图」就该能
    跑，不必再引用一遍那条图片消息。它的指向同样是确定的（就在本轮这条消息
    里），不会像「本会话最近一张」那样翻出几轮前不相干的图。

    user_text 是本轮**对方自己打字的那段话**（不含引用块——引用块里可能整段
    是上一次生图的提示词，拿它判「有没有明说要图生图」会自己骗自己）。
    生图侧现在还剩两道守卫吃它：`_hd_tier_guard`（只有画质形容词却传了 hd_*）
    和 `_t2i_guard`（明说文生图却传了 source_image）。图生图那道关键词硬闸
    2026-10-06 已拆，口径改写在提示词里交给模型判。
    不传 = 这一轮没有可判的原话（网页端）。

    image_source（2026-12-04）曾记「这张图是补上来的（上一条 / 上一张出的）」，
    跟着「补最近一张图」整套一起下线了：现在只有本轮真收到或真引用的图，
    不再需要这个来历字段。

    message_id / sender_uin（2026-10-30）：**点单那条消息本身**的 id 和点单人
    的 QQ 号。生图要几分钟，出图时早就不在「收消息」那一刻的上下文里了，所以
    必须在这里存下来，由 Job 一路带到发图那一行——见 `current_message_id`。

    quoted_from_bot（2026-12-06）：本轮引用的消息**是不是机器人自己发的**。
    `None` = 这轮没有引用（或没判出来），`True/False` = 判过。改图管道只认
    「引用的是我发的图」才敢用上一单的提示词；引用用户自己的图时正文同样
    可能是「（图片）」，光看文字分不出来（怀远 1486431795 那次吃错上一单）。
    """
    _local.session_key = session_key
    _local.target = target
    _local.target_id = target_id
    _local.quoted_images = list(quoted_images or [])
    _local.own_images = list(own_images or [])
    _local.quoted_text = str(quoted_text or "")
    _local.quoted_from_bot = quoted_from_bot
    _local.message_id = str(message_id or "")
    _local.sender_uin = sender_uin
    _local.turn_id = next(_turn_seq)
    _local.agent_mode = bool(agent_mode)
    if user_text is not None:
        _local.user_text = str(user_text)


def clear_context():
    """摘掉绑定。worker 线程是复用的，不清理会把上一个会话带进下一轮。"""
    for attr in ("session_key", "target", "target_id", "quoted_images",
                 "own_images", "turn_id", "user_text", "quoted_text",
                 "message_id", "sender_uin", "quoted_from_bot", "agent_mode"):
        if hasattr(_local, attr):
            delattr(_local, attr)


def current_context():
    """返回 (target, target_id)；不在 QQ 会话里时返回 (None, None)。"""
    return (getattr(_local, "target", None),
            getattr(_local, "target_id", None))


def current_turn_id():
    """当前这一轮的编号；不在 QQ 会话里时返回 0。

    0 是个「永远不会和真编号相等」的哨兵：没绑定上下文时工具本来就发不出去，
    调用方按同一轮处理即可，不必额外分支。
    """
    return getattr(_local, "turn_id", 0)


def current_quoted_images():
    """本轮引用的消息里带的图片直链，按出现顺序；没绑定或没引用时为空表。"""
    return list(getattr(_local, "quoted_images", None) or [])


def current_quoted_text():
    """本轮引用的**第一条**消息的正文原文（不含「[引用 xx 的消息]」头和
    署名前缀）。直达管道的「引用提示词 + 渠道词」场景靠它；没引用时为空串。
    """
    return getattr(_local, "quoted_text", "") or ""


def current_message_id():
    """本轮**触发这条回复的消息**的 id；不在 QQ 会话里或拿不到时为 ""。

    出图要几分钟，等图的时候「收消息那一刻」早就过去了，所以发图那一行只能
    靠这个值把图挂回点单那句下面（`send_image(reply_to=...)`）。
    """
    return getattr(_local, "message_id", "") or ""


def current_sender_uin():
    """本轮说话人的 QQ 号；拿不到时为 None。

    只给「图好了，@ 他一下」用——比昵称可靠：群名片随时会改，号不会。
    """
    return getattr(_local, "sender_uin", None)


def current_session_key():
    """本轮绑定的会话键（如 group_123 / private_456）；网页 / 单测里为 None。"""
    return getattr(_local, "session_key", None)


def current_agent_mode():
    """本轮 QQ 私聊是否走 Agent 模式（由 qq_bot 在 bind_context 时告知）。

    生图工具靠它决定扣 5 还是 7 积分；网页 / 单测没绑定时按普通 API 模式。
    """
    return bool(getattr(_local, "agent_mode", False))


def current_own_images():
    """本轮对方**自己发出来的**图片直链，按消息先后；没绑定或没发图时为空表。

    刻意与 `current_quoted_images` 分开、不合并：图生图只在其中一份里取源图
    （引用优先，空了才退回这份），合并会让「第几张」的序号含义变糊。
    """
    return list(getattr(_local, "own_images", None) or [])


def current_quoted_from_bot():
    """本轮引用的消息是不是机器人自己发的；没引用 / 判不出来时返回 None。

    `None` 和 `False` 对调用方含义不同：None 是「这轮压根没引用」，
    False 是「引用了，但不是我的」。改图管道只认 `True` 才敢用上一单的
    提示词——引用用户自己的图时正文同样可能是「（图片）」，光看文字分不出来。
    """
    return getattr(_local, "quoted_from_bot", None)


def current_turn_text():
    """本轮**对方自己打的那段话**；不在 QQ 轮里时返回 None（不是空串）。
    这个 None / "" 的区分是整条判据的地基：

    - `None` = 不在 QQ 会话轮里（网页端、单元测试里直接调工具）——没有原话
      可判，调用方**不该**拿它当「对方没说要图生图」；
    - `""` = 在 QQ 轮里，但对方这轮一个字没打（只发了图 / 只引用了图）——
      这恰恰是「没明说要图生图」，调用方要按没说要处理。
    """
    return getattr(_local, "user_text", None)


# ─── 底层调用 ────────────────────────────────────────

# SnowLuma 就在本机 127.0.0.1，请求必须绕开系统代理：本机装了 Clash 这类工具
# 时会把代理写进 Windows 注册表，而 requests 在环境变量为空时会 fallback
# 去读注册表，结果连 127.0.0.1 的请求也被送去代理、换回一个 502。
# trust_env=False 让这个 session 完全不理会环境变量与注册表里的代理设置。
_session = requests.Session()
_session.trust_env = False
# 这个 session 是**跨线程共用**的：agent 的工具线程、qq_bot、生图 worker
# （2026-10-03 起本地 1 个 + 云端 NAI_CONCURRENCY 个）都会并发走 _call。
# 能共用是因为 `_call` 从不动 session 上的可变状态——headers 逐请求传、不碰
# cookie，而 urllib3 的连接池本身是线程安全的。以后要在这里加 session 级别的
# header / 认证 / 重试钩子，就得先想想并发（那才是 requests.Session 真正不
# 安全的用法）。


def _call(action, payload=None, timeout=20):
    """调一个 OneBot action，返回 data 字段。

    OneBot 11 的返回约定是 {"status": "ok", "retcode": 0, "data": {...}}，
    失败时 retcode 非 0（也有实现只给 status="failed"）。两个都看。
    """
    url = QQ_HTTP_URL + "/" + action
    headers = {"Content-Type": "application/json"}
    if QQ_TOKEN:
        headers["Authorization"] = "Bearer " + QQ_TOKEN

    resp = _session.post(url, json=payload or {}, headers=headers, timeout=timeout)
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError("OneBot 返回不是 JSON：" + resp.text[:200])

    if not isinstance(data, dict):
        # POST 已经完成：请求送达且 SnowLuma 已处理——发送类 action 走到这一步，
        # 消息多半已经发出去了。实测偶发响应不是预期对象（json() 解析成字符串），
        # 之前在这里 data.get 崩掉、被上层当「发送失败」上报，模型便以为图没发
        # 出去，下文接着编「发不出来」——比丢一次返回值严重得多。按成功处理，
        # 原文进日志留证。
        log.warning("OneBot %s 返回非对象响应，按成功处理：%s",
                    action, str(data)[:120])
        return {}

    if data.get("status") == "failed" or data.get("retcode") not in (0, None):
        raise RuntimeError("OneBot 调用失败 %s: %s" % (action, str(data)[:300]))
    return data.get("data") or {}


# 协议端失败时抛的是 `OneBot 调用失败 <action>: <返回体 dict>`，**真实原因在
# 返回体的 `wording` 里**（SnowLuma 的字段名），别的实现叫 `message` / `msg`。
# 调用方拿到异常时通常只剩一个冒号——2026-10-31 用户看到的就是
# `图画好了，但没发出去（OneBot 调用失败 send_private_msg: ）`，因为调用方
# 按 30 字截断，而这句话的前缀正好 35 字。这里把原因挖出来，别再让人猜。
_ONEBOT_FAIL_RE = re.compile(r"OneBot 调用失败\s*(\S+?)\s*:\s*(.*)", re.S)


def _clip_line(text, limit):
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def onebot_reason(text, limit=80):
    """把 OneBot 失败串翻成一句人话；不是这个形状就返回空串。"""
    m = _ONEBOT_FAIL_RE.search(text or "")
    if not m:
        return ""
    action, body = m.group(1), (m.group(2) or "").strip()
    data = {}
    try:
        got = ast.literal_eval(body)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        got = None
    if isinstance(got, dict):
        data = got
    for key in ("wording", "message", "msg", "detail"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return "%s 失败：%s" % (action, _clip_line(val, limit))
    rc = data.get("retcode")
    if rc not in (None, 0, "0"):
        return "%s 失败（retcode %s，协议端没给原因）" % (action, rc)
    if body and not data:
        return "%s 失败：%s" % (action, _clip_line(body, limit))
    return "%s 失败（协议端没给原因）" % action


def error_reason(exc, limit=80):
    """异常 → 一句给人看的原因。协议端错误走解析，其它原样短截。"""
    text = str(exc or "") or type(exc).__name__
    return onebot_reason(text, limit) or _clip_line(text, limit)


def file_url(target, target_id, file_id, busid="", timeout=20):
    """取一个「文件」的下载地址，拿不到返回空串。

    2026-11-15：QQ 的「文件」通道发上来的图，消息段里有时只有 `file_id`
    没有 `url`。`_parse_segments` 在 WS 消息循环上不能发 HTTP，所以先记成
    `fileid://` 伪地址，由 worker 线程（`qq_bot._prepare_images`）调到这里。

    SnowLuma 的取文件链接是 `get_group_file_url` / `get_private_file_url`；
    标准 OneBot 只有 `get_file`。三个都试：谁先给出 http(s) / file:// 地址
    就用谁。**不接受 base64**——`get_file` 可能把文件内容直接塞进 `file`，
    那串不是 URL，交给 `fetch_image` 只会炸。
    """
    payloads = []
    if target == "group":
        try:
            bus = int(str(busid or "0"))
        except (TypeError, ValueError):
            bus = 0
        payloads.append(("get_group_file_url",
                         {"group_id": target_id, "file_id": file_id,
                          "busid": bus}))
    else:
        payloads.append(("get_private_file_url",
                         {"user_id": target_id, "file_id": file_id}))
    payloads.append(("get_file", {"file_id": file_id}))
    for action, payload in payloads:
        try:
            data = _call(action, payload, timeout=timeout)
        except Exception as exc:                 # noqa: BLE001
            log.info("取文件链接 %s 失败：%s", action, exc)
            continue
        url = str((data or {}).get("url") or "").strip()
        if url.startswith(("http://", "https://", "file://")):
            return url
    return ""


def check_alive(timeout=5):
    """探活：能取到登录信息就说明协议端在线。"""
    info = _call("get_login_info", timeout=timeout)
    return info.get("user_id"), info.get("nickname")


def get_message(message_id, timeout=10):
    """按 id 取一条历史消息，用于展开「引用」段。

    引用（reply）段里只有一个 message_id，被引用的正文不在这条消息里，
    得回头查。返回的字段与 WS 上报的消息事件**同构**（message /
    raw_message / sender / message_type），所以能直接交给 qq_bot 现有的
    解析逻辑复用，不必另写一套。
    """
    return _call("get_msg", {"message_id": message_id}, timeout=timeout)


def get_forward_msg(forward_id, timeout=10):
    """按 id 取一张「转发的聊天记录」卡片的全部节点。
    多数情况下 forward 段自带 content 数组，用不上这个接口；这里是兜底，
    以及万一 SnowLuma 某个版本不下发 content 时的退路。
    """
    return _call("get_forward_msg", {"id": forward_id}, timeout=timeout)


# ─── 自发图的地址救回（2026-12-07）────────────────────
#
# 背景（怀远 1486431795 实录，12-06 / 12-07 连踩）：
#   机器人发图时 `image_segment` 交给协议端的是 **`file:///C:/…Temp\wb_qq_img\
#   Anima_xxx__uid.png`**（本机临时副本）。协议端把这串**原样**存成那条消息的
#   `file` 和 `url`（实测 data/3842266925/messages.db：`file` 和 `url` 都是同一个
#   file:// 路径）。临时副本 24 小时后被 `out._sweep` 清掉，这条记录就变成永久死链。
#
#   用户自己发的图没这问题：QQ 上报的 `file` 是服务端文件名（`A3591C….jpg`）、
#   `url` 是腾讯 CDN 直链，什么时候取都在。
#
# 协议端本来有个补救：`get_msg` 时会拿 `data.file` 去 `getImageInfo` 给图片**重签**
# 一条新直链。但它拿到的是 file:// 整串，媒体缓存按这个名字查不到——
# 12-07 实测两种形态：
#   get_image(file="Anima_00348__0de98af9.png")            → 腾讯 CDN https ✅
#   get_image(file="file:///C:/…/Anima_00348__0de98af9.png") → image not found ❌
#
# 所以救回只要做一件事：**把 file:// 剥成裸文件名再问一次协议端**。


def image_cache_url(ref, timeout=10):
    """把协议端手里的图片引用换成它现在能给下载的 http 地址；换不出返回空串。

    `ref` 可以是 file:// URI、裸文件名或 http 地址。命中时给的是腾讯 CDN 直链
    （`multimedia.nt.qq.com.cn`），**与本机文件是否还在无关**——临时副本删了、
    ComfyUI 原图删了都不影响，因为图在 QQ 那边。
    """
    raw = str(ref or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    name = os.path.basename(raw.replace("\\", "/").split("?")[0])
    for candidate in dict.fromkeys([name, raw]):
        if not candidate:
            continue
        try:
            data = _call("get_image", {"file": candidate}, timeout=timeout)
        except Exception as exc:                          # noqa: BLE001
            log.info("换图片直链失败（%s）：%s", candidate, exc)
            continue
        url = str((data or {}).get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            return url
    return ""


# ─── 自发图 CDN 账本（2026-12-07）────────────────────
#
# 上一条路（`image_cache_url`）只能救「协议端 media 缓存里还认这个名字」的图，
# 也就是本机副本还在的时候。12-07 实测：副本被清掉的图，裸名去问一律
# `retcode 100 image not found in cache`——**协议端的 media 缓存只是本机文件的
# 索引**，文件没了它也就什么都没了。
#
# 所以治本得在**发的时候**把地址记下来：`send_image` 发出后立刻 `get_msg`
# 一次（那一刻本机文件还在，协议端能刷出腾讯 CDN 直链），把它记进
# `state/qq_image_urls.json`，key 是那条消息的 message_id。之后谁引用这张图，
# 不管本机副本和 ComfyUI 原图在不在，都能拿出直链。
_IMG_LEDGER_LOCK = threading.Lock()
_IMG_LEDGER_KEEP_DAYS = 60
_IMG_LEDGER_MAX = 4000


def _img_ledger_path():
    from app.core.config.paths import state_path
    return state_path("qq_image_urls.json")


def _img_ledger_read():
    path = _img_ledger_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _img_ledger_write(data):
    path = _img_ledger_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("自发图地址账本写入失败（%s）：%s", path, exc)


def lookup_image_url(message_id):
    """按消息 id 查自发图的 CDN 直链；没有返回空串。"""
    mid = str(message_id or "").strip()
    if not mid:
        return ""
    with _IMG_LEDGER_LOCK:
        row = _img_ledger_read().get(mid)
    url = str((row or {}).get("url") or "").strip() if isinstance(row, dict) else ""
    return url if url.startswith(("http://", "https://")) else ""


def _scan_cdn_url(msg, timeout=8):
    """从一条消息里挑出图片的 CDN 直链。挑不到返回空串。"""
    for seg in (msg.get("message") or []):
        if not isinstance(seg, dict) or seg.get("type") != "image":
            continue
        data = seg.get("data") or {}
        cand = str(data.get("url") or "").strip()
        if cand.startswith(("http://", "https://")):
            return cand
        cand = image_cache_url(data.get("file"), timeout=timeout)
        if cand:
            return cand
    return ""


def remember_image_url(message_id, timeout=8, target=None, target_id=None):
    """发图成功后记下这条消息里图片的 CDN 直链。**尽力而为，绝不抛。**

    必须在「本机文件还在」的时候调（`send_image` 返回后立刻调就是），
    这时协议端 `get_msg` 的图片重签才会成功。

    2026-12-14：发图改 `base64://` 段之后，`get_msg` 回来的图片段 `url` 和
    `file` **都是空的**（协议端本地库既不存 base64 原文也不存上传后的名字，
    实测 -1985706880 / -459147369 两条对比：老的 file:// 有本机路径、新的
    全空）。但**服务端视角的聊天记录里是完整的 CDN 直链 + QQ 侧的图片名**
    （同一张图 `find_in_history` 0.6 秒就拿到 `multimedia.nt.qq.com.cn/...`）。
    所以 get_msg 挑不到就翻一次聊天记录兜底——否则 base64 这条改动等于把
    自发图账本废掉，之后引用这张图永远没有地址。
    """
    mid = str(message_id or "").strip()
    if not mid:
        return ""
    url = ""
    try:
        msg = _call("get_msg", {"message_id": mid}, timeout=timeout) or {}
    except Exception as exc:                              # noqa: BLE001
        log.info("自发图地址记账失败，get_msg 没取到 %s：%s", mid, exc)
        msg = {}
    if isinstance(msg, dict):
        url = _scan_cdn_url(msg, timeout=timeout)
    if not url and target and target_id:
        try:
            hist = find_in_history(mid, target, target_id, count=20,
                                   timeout=timeout)
        except Exception:                                 # noqa: BLE001
            hist = None
        if isinstance(hist, dict):
            url = _scan_cdn_url(hist, timeout=timeout)
            if url:
                log.info("自发图地址记账改用聊天记录：%s", mid)
    if not url:
        return ""
    now = time.time()
    with _IMG_LEDGER_LOCK:
        data = _img_ledger_read()
        data[mid] = {"url": url, "at": int(now)}
        cutoff = now - _IMG_LEDGER_KEEP_DAYS * 86400
        data = {k: v for k, v in data.items()
                if isinstance(v, dict) and int(v.get("at") or 0) >= cutoff}
        if len(data) > _IMG_LEDGER_MAX:
            keep = sorted(data.items(), key=lambda kv: int(kv[1].get("at") or 0))
            data = dict(keep[-_IMG_LEDGER_MAX:])
        _img_ledger_write(data)
    log.info("已记下自发图直链 %s → %s", mid, url[:70])
    return url


def _remember_image_url_later(message_id, target=None, target_id=None,
                              tries=4, delay=2.5):
    """发出去之后**过一会儿**再记账。返回是否记上。

    为什么不能紧接着就记（2026-12-07 12:58:56 实测打脸）：`send_image` 一返回
    就去问，协议端媒体缓存还没注册这张图，`get_msg` / `get_image` 全是
    `retcode 100 image not found in cache`；过上几分钟再问，同一个 message_id
    就能拿到 CDN 直链了。等 2.5 秒开始、最多 4 次（约 10 秒）足够覆盖注册延迟。

    `target` / `target_id` 只用于「get_msg 挑不到就翻聊天记录」那条兜底
    （base64 段发出后协议端本地库不留图，见 `remember_image_url`）。
    """
    for _ in range(tries):
        time.sleep(delay)
        try:
            if remember_image_url(message_id, target=target,
                                  target_id=target_id):
                return True
        except Exception:                                 # noqa: BLE001
            log.info("自发图延迟记账出错，稍后重试", exc_info=True)
    log.warning("自发图地址记账最终失败：%s（之后引用这张图要现场换链）", message_id)
    return False


def find_in_history(message_id, target=None, target_id=None, count=50, timeout=20):
    """在当前会话的聊天记录里按 message_id 捞一条消息；没找到返回 None。

    **为什么要这条**：`get_msg` 读的是协议端本地库里「首次收到时存下的副本」，
    机器人自己发的那条存的是发送参数（本机 file:// 路径）；而聊天记录列表是
    服务端视角的数据，图片地址早就刷成 CDN 了。引用解析拿记录里的版本更接近
    「对方屏幕上看到的那条」。

    找不到（引用太老、超出 count 窗口）就返回 None，调用方退回 `get_message`。

    ⚠️ **这是慢路径，别当首选**：真机实测 count=100 要 40~50 秒、还会把协议端
    拖到超时（2026-12-07）。所以 `_resolve_quote` 的顺序是 get_msg 先、失败才
    来这里；count 保持 50，别为了覆盖率调大。
    """
    mid = str(message_id or "").strip()
    if not mid:
        return None
    if target is None or target_id is None:
        target, target_id = current_context()
    target = str(target or "").strip()
    target_id = str(target_id or "").strip()
    if not target or not target_id:
        return None
    action, key = _HISTORY_ACTIONS.get(target, ("", ""))
    if not action:
        return None
    payload = {key: int(target_id), "count": int(count)}
    data = None
    try:
        data = _call(action, payload, timeout=timeout)
    except Exception as exc:                              # noqa: BLE001
        fb = _HISTORY_FALLBACK.get(target)
        if not fb:
            log.info("拉聊天记录找消息失败 %s：%s", mid, exc)
            return None
        try:
            data = _call(fb[0], {fb[1]: int(target_id), "count": int(count)},
                         timeout=timeout)
        except Exception:                                 # noqa: BLE001
            return None
    msgs = data.get("messages") if isinstance(data, dict) else data
    if not isinstance(msgs, list):
        return None
    for msg in msgs:
        if isinstance(msg, dict) and str(msg.get("message_id") or "") == mid:
            return msg
    return None


# ─── 从聊天记录里找「上一张图」（2026-12-04）────────────────────
# 用户原话：「我们不需要从我们本机里面拿这个图片，我们拿 QQ 那边真实的那张
# 图片就行了，从聊天记录那边拿」。实测（当天 13:41 群 1041079621 历史）：
# 亲手发的出图在 `get_group_msg_history` 里同样是 image 段 + 腾讯 CDN 的
# https 直链（`multimedia.nt.qq.com.cn/download?…`），file 字段只是文件名。
# 所以「上一张图」根本不必留本地副本——留副本既多读一次盘，又把
# C:\Users\<用户>\AppData\… 这种本机路径带进垫图链路（12-04 那次 InvalidSchema 就是
# 它：裸盘路径喂给 requests，报 No connection adapters）。
# 这里只按会话翻最近 N 条，取「谁发的最后一张图」，拿到的是直链。

_self_id_cache = ""


def self_uin(timeout=5):
    """机器人自己的 QQ 号（判「这张是不是我发的」）。拿不到返回空串。"""
    global _self_id_cache
    if _self_id_cache:
        return _self_id_cache
    try:
        info = _call("get_login_info", timeout=timeout) or {}
    except Exception:                              # noqa: BLE001
        return ""
    _self_id_cache = str(info.get("user_id") or "")
    return _self_id_cache


_HISTORY_ACTIONS = {
    "group": ("get_group_msg_history", "group_id"),
    "private": ("get_friend_msg_history", "user_id"),
}
_HISTORY_FALLBACK = {"private": ("get_private_msg_history", "user_id")}


def last_image_message(target, target_id, from_self=True, count=20, timeout=15):
    """翻最近 `count` 条聊天记录，取最后一张图，返回 (url, message_id, ts)。

    `from_self=True` 只认机器人自己发的（「你上一次出的那张图」）；
    False 只认对方发的。没有图 / 协议端不支持该接口 → ("", "", 0)，不抛。
    count 默认 20：活跃群十来条里经常一张图都没有（实测群 1041079621 的
    最近 10 条全在聊天，机器人那张图要到第 30 条才出现），窗口太小朋友一句
    「脚不对」就对不上图了。
    """
    action, key = _HISTORY_ACTIONS.get(target, ("", ""))
    if not action:
        return "", "", 0
    payload = {key: int(target_id), "count": int(count)}
    data = None
    try:
        data = _call(action, payload, timeout=timeout)
    except Exception:                              # noqa: BLE001
        fb = _HISTORY_FALLBACK.get(target)
        if fb:
            try:
                data = _call(fb[0], {fb[1]: int(target_id), "count": int(count)},
                             timeout=timeout)
            except Exception:                      # noqa: BLE001
                data = None
    if not isinstance(data, dict):
        return "", "", 0
    msgs = data.get("messages") or data.get("message") or []
    if not isinstance(msgs, list):
        return "", "", 0
    # 两个方向都要认得出「谁是我」，所以这里恒查一次自己的 QQ 号。
    me = self_uin()
    found = ("", "", 0)
    for m in msgs:
        if not isinstance(m, dict):
            continue
        sender = str(((m.get("sender") or {}).get("user_id"))
                     or m.get("user_id") or "")
        if from_self and me and sender and sender != me:
            continue
        if (not from_self) and me and sender == me:
            continue
        for seg in (m.get("message") or []):
            if not isinstance(seg, dict) or seg.get("type") != "image":
                continue
            url = str((seg.get("data") or {}).get("url") or "").strip()
            if url.startswith(("http://", "https://")):
                found = (url, str(m.get("message_id") or ""),
                         int(m.get("time") or 0))
    return found


# 取名字用的两个接口超时给得很短：它们是纯锦上添花（把 group_123 显示成
# 群名），SnowLuma 没开时应该立刻放弃，而不是让整个管理页等二十秒。
_NAME_TIMEOUT = 3


def get_group_list(timeout=_NAME_TIMEOUT):
    """机器人加入的群列表，用于把 group_<群号> 显示成群名。"""
    data = _call("get_group_list", timeout=timeout)
    return data if isinstance(data, list) else []


def get_friend_list(timeout=_NAME_TIMEOUT):
    """好友列表，用于把 private_<QQ号> 显示成昵称。"""
    data = _call("get_friend_list", timeout=timeout)
    return data if isinstance(data, list) else []


# ─── Markdown → QQ 纯文本 ────────────────────────────

# 处理顺序有讲究：图片 ![alt](url) 必须在普通链接之前，否则会先被
# 链接规则吃掉一个 "!"；行内代码要在加粗之前，避免代码里的 * 被当强调。
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_FENCE_RE = re.compile(r"^\s*```.*$", re.M)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?", re.M)
_HR_RE = re.compile(r"^\s{0,3}([-*_])\s*(\1\s*){2,}$", re.M)
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+", re.M)
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_UNDERSCORE_BOLD_RE = re.compile(r"(?<![A-Za-z0-9_])__([^_\n]+)__(?![A-Za-z0-9_])")
_ITALIC_RE = re.compile(r"(?<![A-Za-z0-9_*])\*([^*\n]+)\*(?![A-Za-z0-9_*])")
_CODE_RE = re.compile(r"`([^`\n]+)`")


def to_qq_text(text):
    """把 Markdown 降级成适合 QQ 显示的纯文本。

    保留内容和换行结构，只剥掉标记符号——不做「智能改写」，避免动到
    正文本身（模型写的字不该在传输层被改）。
    """
    if not text:
        return ""

    out = text.replace("\r\n", "\n").replace("\r", "\n")

    out = _IMAGE_RE.sub(lambda m: "[图片] " + m.group(2), out)
    out = _LINK_RE.sub(lambda m: (m.group(1) + " " + m.group(2)).strip(), out)
    out = _FENCE_RE.sub("", out)
    out = _HEADING_RE.sub("", out)
    out = _QUOTE_RE.sub("", out)
    out = _HR_RE.sub("", out)
    out = _BULLET_RE.sub(lambda m: m.group(1) + "· ", out)

    out = _CODE_RE.sub(r"\1", out)
    out = _BOLD_RE.sub(r"\1", out)
    out = _UNDERSCORE_BOLD_RE.sub(r"\1", out)
    out = _ITALIC_RE.sub(r"\1", out)

    # 连续 3 个以上空行压成 1 个（去掉围栏/分隔线后常留下成片空行）
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# ─── 长文切分 ────────────────────────────────────────

def _atomic_pieces(text, limit):
    """把文本拆成不超过 limit 字的原子块，优先在段落/行边界切。"""
    pieces = []
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if len(block) <= limit:
            pieces.append(block)
            continue
        for line in block.split("\n"):
            line = line.rstrip()
            if not line:
                continue
            # 单行本身超限（模型偶尔写出一整段没有换行的长文）：硬切
            while len(line) > limit:
                pieces.append(line[:limit])
                line = line[limit:]
            if line:
                pieces.append(line)
    return pieces


def split_message(text, limit=None):
    """切成若干条不超过 limit 字的消息，尽量不让一个段落被拆开。"""
    limit = limit or QQ_REPLY_MAX_CHARS
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks, buf = [], ""
    for piece in _atomic_pieces(text, limit):
        if not buf:
            buf = piece
        elif len(buf) + len(piece) + 1 <= limit:
            buf = buf + "\n" + piece
        else:
            chunks.append(buf)
            buf = piece
    if buf:
        chunks.append(buf)
    return chunks


# 句末切点：中文/英文句号问号叹号、省略号、换行。**故意不用逗号**——逗号切开
# 会把一句话掰成两条半句，读起来像结巴，比小作文还怪。
_SENT_END = re.compile(r"(?<=[。！？!?…\n])")


def _pack_sentences(block, limit):
    """把一段没有换行的文字，按句末标点攒成每条约 limit 字的几条。"""
    parts, buf = [], ""
    for sent in _SENT_END.split(block):
        sent = sent.strip()
        if not sent:
            continue
        if not buf:
            buf = sent
        elif len(buf) + len(sent) <= limit:
            buf += sent
        else:
            parts.append(buf)
            buf = sent
    if buf:
        parts.append(buf)
    return parts


def split_chat(text, limit=None, max_parts=None):
    """把一段回复切成「像群友发的那样」的几条短消息。

    跟 `split_message` 的分工：那个管「一条消息发不出去」（700 字按段落切），
    这个管「发得出去，但不像人在群里说话」（实测均长 138 字、最长 369，而群里
    真人一条 5~15 字）。

    **切分以换行为主，句读为辅**：提示词已经教它「一句一条、回车换行 = 分条」，
    所以换行就是它自己想分几次说——尊重这个意图，一行发一条；某一行自己还长，
    才对那一行按句末标点再攒。没换行的长文是兜底路径（模型没按提示词来）。

    下面几种情况一个字都不拆：
      - 短于 TRIGGER 且只有一行：本来就一句话，拆了反而碎
      - 含 http/https 的单行：URL 里的 `?` `&` 会被当句读切，宁可整段发
      - 以「错误」「（这边」开头：系统提示不是聊天，拆开就没法看了
      - 以 🧭 开头：渠道清单这类结构化排版，一行一项不是「想分几次说」
      - 含 `<tool_use>` / DSML：工具调用漏成正文，拆开就是三条 XML 垃圾刷屏

    不改字、不重排、不加语气——内容一个字都不动，只决定分几次发出去。
    """
    text = (text or "").strip()
    if not text:
        return []
    limit = limit or QQ_CHAT_SPLIT_CHARS
    max_parts = max_parts or QQ_CHAT_SPLIT_MAX_PARTS
    head = text[:6]
    if head.startswith("错误") or head.startswith("（这边"):
        return [text]
    # 🧭 开头 = 渠道清单这类**结构化回复**：一行一项是排版，不是「想分几次说」。
    # 28 行的清单按 max_parts=3 会切成「两行 + 一大坨」，比原样发更难读。
    # 两个来源都靠这个前缀：`/更多渠道` 命令回执（MORE_CHAN_TEXT）和 AI 被问
    # 「有哪些渠道」时的回答（_MASTER_TEMPLATE「被问渠道清单」段教它带前缀）。
    if head.startswith("🧭"):
        return [text]
    # 工具调用漏成正文（模型吐 <tool_use> / DSML 那种）时不能拆：拆完会变成
    # 三条 XML 垃圾刷屏，而且上层还指望拿到完整串去解析。原样交出去。
    if "<tool_use>" in text or "DSML" in text:
        return [text]

    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if len(lines) == 1:
        if len(text) <= QQ_CHAT_SPLIT_TRIGGER:
            return [text]
        if "http://" in text or "https://" in text:
            return [text]
        parts = _pack_sentences(text, limit)
    else:
        parts = []
        for ln in lines:
            if len(ln) <= limit or "http://" in ln or "https://" in ln:
                parts.append(ln)
            else:
                parts.extend(_pack_sentences(ln, limit))

    if len(parts) <= 1:
        return [text]
    # 超出条数上限的一股脑并进最后一条：宁可最后一条偏长，也不许把群刷屏。
    # 用换行拼而不是直接接——按行切出来的几句直接接会黏成一句没标点的话。
    if len(parts) > max_parts:
        parts = parts[:max_parts - 1] + ["\n".join(parts[max_parts - 1:])]
    return [p for p in parts if p.strip()]


# ─── 消息段 ──────────────────────────────────────────

def text_segment(text):
    return {"type": "text", "data": {"text": text}}


# 一张图 base64 成段的上限。超过就不塞 JSON（几百 MB 的字符串会把协议端
# 的解析拖死），退回 file:// 形态。
_B64_MAX_BYTES = 12 * 1024 * 1024


def image_segment(path_or_url, as_base64=True):
    """构造图片消息段。

    有两种来源：生图工具产出的本地文件路径，或模型给出的 http 图片地址。
    本地路径要转成 file:// URI（Windows 的反斜杠必须先换成正斜杠）。

    **2026-12-14 起本地文件优先用 `base64://`**：`file://` 交给协议端的是
    「发送参数」，它只在库里存这串本机路径，从不上传到 QQ——本机临时副本
    24h 一清（out._sweep），那条消息就成了永久死链，之后谁引用这张图都
    取不到字节（`get_image` 一律 retcode 100）。用户实测：引用几天前**用户
    自己发的**图能取到（那是协议端接收流程存下来的媒体），引用几天前**机器人
    发的**图取不到 —— 差别只在「发送时图有没有交给 QQ」。
    走 base64 段，协议端拿到的是字节、自己上传并记下 QQ 的图片 id，引用时
    `get_image` 就能一直重签直链。`as_base64=False` 只给发送失败时的回退用。
    """
    src = str(path_or_url).strip()
    if src.startswith(("http://", "https://")):
        return {"type": "image", "data": {"file": src}}
    if as_base64:
        try:
            if os.path.getsize(src) <= _B64_MAX_BYTES:
                with open(src, "rb") as f:
                    raw = f.read()
                if raw:
                    return {"type": "image",
                            "data": {"file": "base64://" + base64.b64encode(raw).decode("ascii")}}
        except Exception:                             # noqa: BLE001
            # 读不了就退回 file://，别让发图这条路因为编码挂掉
            log.warning("图片转 base64 失败，退回 file:// 发送：%s", src)
    abs_path = os.path.abspath(src).replace("\\", "/")
    if not abs_path.startswith("/"):
        abs_path = "/" + abs_path
    return {"type": "image", "data": {"file": "file://" + abs_path}}


def video_segment(path_or_url, name=""):
    """构造视频消息段（OneBot 11 `video` 段）。本地路径转 file:// URI。

    name 作为上传后的文件名，避免多条视频都叫同一文件名在客户端重名覆盖。
    """
    src = str(path_or_url).strip()
    if src.startswith(("http://", "https://")):
        data = {"file": src}
    else:
        abs_path = os.path.abspath(src).replace("\\", "/")
        if not abs_path.startswith("/"):
            abs_path = "/" + abs_path
        data = {"file": "file://" + abs_path}
    if name:
        data["name"] = name
    return {"type": "video", "data": data}


def at_segment(user_id):
    """@ 某人（OneBot 11：`{"type":"at","data":{"qq":...}}`）。

    和引用不是一回事：引用只把被引那句摆在上面，**手机端会不会因此弹提醒
    取决于对方的客户端设置**；`at` 段是 QQ 自己的「有人叫你」，一定提醒。
    所以「图好了，把点单的人叫回来」要两个一起带（2026-10-30 用户拍板：
    「引用 + 真 @」）。

    qq 必须转字符串：协议端两种写法都收，但数字 id 走 JSON 大整数容易在
    中间层丢精度，字符串最稳。
    """
    return {"type": "at", "data": {"qq": str(user_id)}}


def reply_segment(message_id):
    """引用回复段（OneBot 11：`{"type":"reply","data":{"id":...}}`）。

    挂在消息段数组**最前面**，QQ 里那条消息就成了「引用着对方那一句」的
    样子。角色扮演要的就是这个：谁 @ 就回谁，回的时候把他那句带上
    （2026-10-16 用户点名：「他就可以引用谁的那个回复，然后再去回复他」）。

    id 原样转字符串：协议端报上来的是数字串，但 OneBot 两种写法都能收，
    这里不做猜测、也不做校验。
    """
    return {"type": "reply", "data": {"id": str(message_id)}}


# ─── 发送 ────────────────────────────────────────────

# 协议端拒绝给「非好友」发私聊时的固定话术。QQ 的反骚扰策略：机器人账号不能给
# 陌生人发私聊，必须先加好友。**判据认这些话术、不认 retcode**——retcode 100 太
# 笼统，别的发送失败（风控、频率限制）也用它。
#
# 为什么是**一组**而不是一句（2026-10-01 03:44 实测）：同一秒、同一个非好友
# （胡桃桃 3985441738）、同一个进程，**图和文字拿到的措辞居然不一样**——
#   文字：`发送失败，请先添加对方为好友`（老措辞，result=16）
#   图片：`OIDB error 170019003 on 0x11c5_100: verify identify fail`（新措辞）
# 只认老措辞的代价很大：图这条被判成「真故障」，于是 `_call_private` 既不重试
# 也不探测，直接报失败——可图**明明已经画好了**（Anima_00276_.png，3.89MB），
# 胡桃桃收到的是「图没画出来（OneBot 调用失败 send_private_msg: ）」。
# 0x11c5_100 就是 SnowLuma 发私聊那条 OIDB 命令，170019003 是它的身份校验失败码，
# 与 result=16 同源：没有可用的私聊通道（不是好友、也没有活跃临时会话）。
FRIEND_REQUIRED_HINTS = (
    "请先添加对方为好友",
    "verify identify fail",
)


def friend_required_error(exc):
    """这个异常是不是「对方不是好友，所以私聊发不出去」？

    2026-09-30 用户报「小小怪无法回复私聊，后台闪一下然后就没有了」，根因就是
    它：机器人**正常处理**了那条私聊，最后一步投递被 QQ 拒了。调用方靠这个函数
    把「策略限制」和「真出故障」分开，前者不该打一整段堆栈。

    2026-10-01 补上第二种措辞（见 `FRIEND_REQUIRED_HINTS` 的注释）——漏认它
    会让「重试 + 群临时会话兜底」整条链路都不启动。
    """
    text = str(exc)
    return any(hint in text for hint in FRIEND_REQUIRED_HINTS)


# ─── 群临时会话（非好友唯一的回复通道）────────────────

# user_id -> 那个群的 group_id。非好友从群里发起临时会话时记下来，回复被
# 「非好友」拒了就带上它重发。**进程内内存即可**：临时会话本身也会过期，
# 没必要落盘。
_temp_group = {}
_temp_lock = threading.Lock()


def note_temp_session(user_id, group_id):
    """记下「这个人是通过哪个群的临时会话找过来的」。

    2026-09-30 实测（胡桃桃 3985441738）：它和机器人共同在 5 个群里，但对 4 个群
    发 `group_id` 都报 `no such temp session`，只有 **1103174141（233的粉丝群）**
    成功——说明临时会话是**按群**存在、**得由对方先发起**的。

    两种写入来源：入站事件里若带 `group_id`（`qq_bot._dispatch` 的钩子，实测
    **通常不带**）会直接记；记不上也没关系，`_probe_temp_group` 会挨个群试出来。
    """
    if not user_id or not group_id:
        return
    with _temp_lock:
        _temp_group[str(user_id)] = str(group_id)


def temp_group_of(user_id):
    """这个人上次是从哪个群发起的临时会话；没有就返回 None。"""
    with _temp_lock:
        return _temp_group.get(str(user_id))


def forget_temp_session(user_id):
    """忘掉记着的那个群。

    **临时会话会过期**（2026-10-01 00:0x 实测：23:5x 还通的 1103174141，过一会儿
    就回 `no such temp session` 了）。记住的群一旦失效，如果还拿它去发，就会
    **每次都失败、而且永远不去重新探测**——所以失效时必须主动忘掉它。
    """
    with _temp_lock:
        _temp_group.pop(str(user_id), None)


# 「这个群对这个用户没有活跃临时会话」——试错探测时靠它区分「换个群再试」和
# 「真出故障了」。
NO_TEMP_SESSION_HINT = "no such temp session"


def _is_no_temp_session(exc):
    return NO_TEMP_SESSION_HINT in str(exc)


# 机器人所在的群号，缓存 5 分钟。临时会话探测要挨个群试，每次现拉群列表太浪费。
_group_cache = {"ts": 0.0, "ids": []}


def _bot_groups():
    """机器人所在的群号列表；取不到返回空列表（探测就跳过，不影响正常发送）。"""
    now = time.time()
    if _group_cache["ids"] and now - _group_cache["ts"] < 300:
        return list(_group_cache["ids"])
    try:
        groups = get_group_list()
    except Exception:
        log.debug("取群列表失败，临时会话探测跳过", exc_info=True)
        return []
    ids = [str(g.get("group_id")) for g in groups if g.get("group_id")]
    _group_cache.update(ts=now, ids=ids)
    return list(ids)


def _probe_temp_group(user_id, message, timeout=30):
    """不知道对方是从哪个群来的，就**挨个群试**一遍。成功返回 True。

    为什么必须试：临时会话是**按群**存在的（2026-09-30 实测：胡桃桃和机器人共同在
    5 个群里，只有 233的粉丝群 那个通），而**入站事件里根本不带 group_id**——
    加了「收到就记下群号」的钩子之后跑了两轮真实私聊，日志里 `群临时会话` 一次都
    没出现过。所以指望入站事件告诉我们用哪个群是行不通的，只能试。

    试错是**安全**的：对没有会话的群，QQ 直接回 `no such temp session`，
    **消息不会真的发出去**（实测对 4 个群试都是这个错，没有任何人收到东西）。
    成功的那个记下来，下次直接用，不用再试。
    """
    for gid in _bot_groups():
        try:
            _call("send_private_msg",
                  {"user_id": int(user_id), "group_id": int(gid),
                   "message": message}, timeout=timeout)
        except RuntimeError as exc:
            # 两种措辞都等于「这个群没有会话」（见 FRIEND_REQUIRED_HINTS），
            # 换下一个；别的错（风控/超时）照抛，别吞。
            if _is_no_temp_session(exc) or friend_required_error(exc):
                continue
            raise
        note_temp_session(user_id, gid)
        log.info("试出群临时会话：%s 在群 %s，已记住", user_id, gid)
        return True
    return False


def _call_private(user_id, message, timeout=30):
    """发一条私聊；被「非好友」拒了就改用**群临时会话**重发。

    QQ **不允许**给非好友直接发私聊（result=16「请先添加对方为好友」），但如果
    对方是从某个群发起的**临时会话**，带上那个群的 `group_id` 就能发出去——
    SnowLuma 支持这个参数（OneBot 11 的 `send_private_msg.group_id`）。

    **只在这一种错误上换路子**：别的失败照抛，免得把真故障掩盖成「对方不是好友」。

    记住的群**过期了要重新探测**：临时会话有有效期，缓存里的群可能已经失效；
    这时如果还傻乎乎拿它发，就会每次都失败、永远不探测（2026-10-01 修的就是这个）。
    """
    try:
        return _call("send_private_msg",
                     {"user_id": int(user_id), "message": message}, timeout=timeout)
    except RuntimeError as exc:
        if not friend_required_error(exc):
            raise
        gid = temp_group_of(user_id)
        if gid is not None:
            log.info("私聊被拒（%s 还不是好友），用已知的群临时会话重发（群 %s）",
                     user_id, gid)
            try:
                return _call("send_private_msg",
                             {"user_id": int(user_id), "group_id": int(gid),
                              "message": message}, timeout=timeout)
            except RuntimeError as exc2:
                # 带上 group_id 还报「不是好友」也是同一种「这个群没会话」——
                # 措辞可能是 `no such temp session`，也可能又是
                # `verify identify fail`（QQ 两种都用，见 FRIEND_REQUIRED_HINTS）。
                # 只认前一种的话，撞上后一种就会在这里直接抛出去，永远不再探测。
                if not (_is_no_temp_session(exc2)
                        or friend_required_error(exc2)):
                    raise
                # 记着的这个群会话过期了——忘掉它，落到下面重新探测
                forget_temp_session(user_id)
                log.info("记着的临时会话群 %s 已过期，忘掉它，改为重新逐群探测", gid)
        # 还不知道是哪个群（入站事件不带 group_id）——挨个试，试到就记住。
        log.info("私聊被拒（%s 还不是好友），不知道是哪个群，开始逐群探测", user_id)
        if _probe_temp_group(user_id, message, timeout):
            return {}
        raise


def _with_reply(chunk, i, reply_to):
    """给**第一段**挂引用段，后面几段原样发。

    只挂第一段：多段是同一句话被长度切开的续，段段都挂会变成连着引用好几条，
    群里刷屏。返回仍是「一条消息」，段数组或纯文本都吃。
    """
    if not reply_to or i:
        return chunk
    rest = chunk if isinstance(chunk, list) else [text_segment(chunk)]
    return [reply_segment(reply_to)] + rest


def send_private(user_id, message, limit=None, reply_to=None):
    """给某个好友发消息（自动分段）。返回发出的各条 `message_id` 列表
    （哪条拿不到 id 就是 ""——拿 id 是为了「回退」能撤回，2026-11-04）。

    非好友直接私聊会被 QQ 拒；能救的情况由 `_call_private` 兜底（群临时会话）。
    **逐条兜底**而不是整段重发：这样已经发出去的段不会重复发一遍。
    reply_to 见 `_with_reply`。
    """
    chunks = message if isinstance(message, list) else split_message(
        to_qq_text(message), limit)
    ids = []
    for i, chunk in enumerate(chunks):
        if i:
            time.sleep(_SEND_INTERVAL)
        seg = _with_reply(chunk, i, reply_to)
        data = _call_private(user_id, seg)
        ids.append(str((data or {}).get("message_id") or ""))
        _send_log("private", user_id, seg)
    return ids


def send_private_file(user_id, path, name=""):
    """给好友私聊发一个**本机文件**（漫画台的两个成品 zip 走这里）。

    协议端是 SnowLuma（`@snowluma/runtime`），它的 OneBot 11 兼容动作表里
    `upload_private_file` 是带 `run` 的真实现：`groupFile.uploadPrivate()` 上传
    成功后会自己补一条 `type:"file"` 的私聊消息。参数为
    `user_id / file / name / upload_file`，`file` 收「本地路径 / URL / base64」
    字符串。项目原先只发过图片消息段（`image_segment` 的 `file://` URI），
    从没调过这个 action。

    **路径写法做双形态回退**：先给 Windows 正斜杠绝对路径（`D:/AI/...`），
    协议端解析不了再退 `file:///D:/...`（`image_segment` 已验证的形态）。
    两种都指向同一个本机文件，不重跑生成、不复制第二份。首次上线看日志确认
    命中哪一支即可。

    超时给 180 秒：zip 几十 MB，QQ 端上传比一张图慢得多，别按 `_call`
    默认的 20 秒把已经送出去的文件误判成失败。
    """
    uid = str(user_id or "").strip()
    src = os.path.abspath(str(path)).replace("\\", "/")
    src_uri = "file:///" + src.lstrip("/")
    last = None
    for candidate in (src, src_uri):
        try:
            data = _call("upload_private_file",
                         {"user_id": uid, "file": candidate,
                          "name": str(name or os.path.basename(src)),
                          "upload_file": True},
                         timeout=180)
            log.info("私聊文件已送 %s：%s（%s）", uid, name or src, candidate)
            return data or {}
        except Exception as exc:                # 路径形态不认 / 协议端离线
            last = exc
            log.warning("私聊文件发送失败（形态 %s）%s：%s",
                        "file://" if candidate.startswith("file:") else "path",
                        uid, exc)
    raise RuntimeError("QQ 文件发送失败：%s" % last)


def send_private_video(user_id, path, caption="", name=""):
    """私聊发一段视频：先视频段直发，协议端不认就退文件消息。

    视频体积大，不走 base64（图片那套 base64:// 段不适合 MB 级视频）；
    file:// 本机路径交给协议端上传。失败兜底 `send_private_file` 发文件。
    name 为上传文件名，缺省取本地文件名。
    """
    segs = []
    if caption:
        segs.append(text_segment(to_qq_text(caption)))
    segs.append(video_segment(path, name=name))
    try:
        return _call_private(user_id, segs, timeout=180)
    except Exception as exc:
        log.warning("私聊视频段发不出去（%s），退文件：%s", user_id, exc)
        send_private_file(user_id, path, name=name or os.path.basename(path))


def send_group(group_id, message, limit=None, reply_to=None):
    """往某个群发消息（自动分段）。返回各条 `message_id` 列表（同上）。
    reply_to 见 `_with_reply`。"""
    chunks = message if isinstance(message, list) else split_message(
        to_qq_text(message), limit)
    ids = []
    for i, chunk in enumerate(chunks):
        if i:
            time.sleep(_SEND_INTERVAL)
        seg = _with_reply(chunk, i, reply_to)
        data = _call("send_group_msg",
                     {"group_id": int(group_id), "message": seg}, timeout=30)
        ids.append(str((data or {}).get("message_id") or ""))
        _send_log("group", group_id, seg)
    return ids


def delete_msg(message_id):
    """撤回一条消息（OneBot `delete_msg`，2026-11-04 回退功能用）。

    撤**自己发的**消息一般没有时限/权限问题；对方的消息要管理员。
    消息太老、合并转发卡片、协议端不支持时 OneBot 会报错——调用方自己
    兜（回退的口径：撤不回就跳过，账本照回滚）。
    """
    mid = str(message_id or "").strip()
    if not mid.isdigit():
        raise ValueError("delete_msg：message_id 不是数字：%r" % mid)
    return _call("delete_msg", {"message_id": int(mid)}, timeout=10)


def node_segment(content, name="", uin=0):
    """合并转发卡片里的一个节点 = 聊天记录里的一条「消息」。

    content 是消息段数组（`[text_segment(...)]` / `[image_segment(...)]`），
    也接受纯字符串，省得每个调用点都包一层。
    """
    body = content if isinstance(content, list) else [text_segment(str(content))]
    return {"type": "node",
            "data": {"name": str(name or ""),
                     "uin": str(uin or 0),
                     "content": body}}


def send_forward(target, target_id, nodes, timeout=60):
    """把若干节点以「聊天记录卡片」合并转发出去（**一条**消息）。

    比一张张发强的地方很具体：一套漫画十来张图、一张角色卡配五段设定，逐条
    发会把群刷掉；合并成卡片，点开才展开（2026-10-19 用户要的）。

    返回协议端响应——里面的 `message_id` 是**这张卡片自己的 id**，角色卡要拿
    它做「引用这张卡片说重新生成」时的索引（见 app/card_bot.py 的消息账本）。

    ⚠️ 私聊这一路没有 `_call_private` 那套「非好友 → 群临时会话」兜底：
    合并转发在临时会话里的支持情况取决于协议端，失败就如实抛出去，别吞。
    """
    if not nodes:
        raise ValueError("合并转发至少要有一个节点")
    if target == "group":
        action, key = "send_group_forward_msg", "group_id"
    elif target == "private":
        action, key = "send_private_forward_msg", "user_id"
    else:
        raise ValueError("target 只能是 group / private：%r" % (target,))
    data = _call(action, {key: int(target_id), "messages": nodes}, timeout=timeout)
    _send_log(target, target_id, "[合并转发 %d 条]" % len(nodes))
    return data


def send_image(target, target_id, image_path, caption="", reply_to=None,
               at_user=None):
    """发一张图（可选带一句文字 / 引用 / @）。target 取 "private" 或 "group"。

    私聊走 `_call_private` 同一套「非好友 → 群临时会话」兜底。**图这条尤其要兜**：
    对方看到「在画了」然后什么都没有，比文字发不出去更让人干等。

    `reply_to` / `at_user`（2026-10-30，群友点单出图要提醒到人）：段顺序
    **引用 → @ → 文字 → 图**。引用必须在最前面，QQ 只认第一段的 reply；
    @ 排在引用后面、图前面，这样一条消息里既显示「回复了 XXX」又直接点了名。

    `reply_to` 指向的消息**可能已经被撤回**（点单到出图隔几分钟是常态）。
    这时协议端要么报错、要么把引用段吞掉，前者会让整张图发不出去——所以
    发送失败时**剔掉引用段重发一次**，宁可没有引用也不能丢图。

    返回发出那条消息的 `message_id`（字符串），拿不到就返回 ""。
    2026-10-31 起 moss 小漫画靠它做「引用这张图 → 从这一页续集」的定位：
    引用段里带回来的 `id` 就是这里返回的值，中间不经过任何猜测。
    拿不到也不抛——图发出去才是正事，账本记不上顶多是那一页之后引用认不出来。
    """
    segs = []
    if reply_to:
        segs.append(reply_segment(reply_to))
    if at_user:
        segs.append(at_segment(at_user))
    if caption:
        segs.append(text_segment(to_qq_text(caption)))
    segs.append(image_segment(image_path))
    data = {}

    def _send(parts):
        if target == "private":
            return _call_private(target_id, parts, timeout=60)
        return _call("send_group_msg",
                     {"group_id": int(target_id), "message": parts}, timeout=60)

    try:
        data = _send(segs)
    except RuntimeError as exc:
        # ① base64 段发不出去（协议端不认这个形态）→ 换回 file:// 再发一次。
        #   图不能丢：宁可之后引用取不到，也不能这一张直接发不出去。
        if str((segs[-1].get("data") or {}).get("file", "")).startswith("base64://"):
            log.warning("base64 图片段发不出去（%s %s），换 file:// 重发：%s",
                        target, target_id, exc)
            segs[-1] = image_segment(image_path, as_base64=False)
            try:
                data = _send(segs)
                exc = None
            except RuntimeError as exc2:
                exc = exc2
        if exc is not None:
            # ② 带引用的图发不出去（引用目标已撤回等）→ 剔掉引用段重发。
            bare = [s for s in segs if s.get("type") != "reply"]
            if len(bare) == len(segs):
                raise                 # 本来就没带引用，照原样往上报
            log.warning("带引用的图发不出去（%s %s），去掉引用重发一次：%s",
                        target, target_id, exc)
            segs = bare
            data = _send(segs)
    # 日志必须在 return 前面：加返回值那次把它落到了 return 之后，
    # 等于发图一行日志都不打（2026-10-31 修）。
    _send_log(target, target_id, segs)
    mid = str((data or {}).get("message_id") or "")
    if mid:
        # 2026-12-07：**趁着本机文件还在**，把这张图在 QQ 那边的 CDN 直链记下来。
        # 协议端存库的是发送参数（`file:///C:/…/Temp/wb_qq_img/xxx.png`），临时件
        # 一清就成死链，之后再引用这张图永远取不到（怀远 12-06/12-07 那一串
        # 「取图失败 → 拿老账本瞎生成」就是这么来的）。
        # **必须异步 + 延迟**：发完立刻问还没注册（实测 retcode 100），丢线程里
        # 隔 2.5 秒起问，不耽误这条消息的发送返回。
        threading.Thread(target=_remember_image_url_later,
                         args=(mid, target, target_id),
                         daemon=True).start()
    return mid
