"""
QQ 接入适配层（NapCat / OneBot 11）

独立进程运行：

    python -m app.qq_bot

不并进 app/main.py 的理由：QQ 掉线重连、协议端重启、扫码失效这些事不该
影响网页端；反过来改网页端代码要重启，也不该把 QQ 连接一起断掉。两边共享
同一套 app.* 代码，只是进程分开。

链路：

    QQ → NapCat(:3001 WS 推事件) → 本模块 → run_agent_stream
                                          → NapCat(:3000 HTTP) → QQ

几条设计取舍：

1. **一条会话线 = 一个 session_key**。私聊是 private_<QQ号>，群聊是
   group_<群号>，各自落 agents/qq/sessions/<key>.jsonl。这样群里张三说的话
   和李四的上下文不会串，私聊也不会串到群里去。
2. **同一条会话线永远串行**。模型回复有先后顺序，并发跑会让后一句先回、
   上下文还互相干扰；不同会话线之间才并行。
3. **排队期间的消息合并**。群里连发三句会攒成一条一起送进去，而不是白跑
   三轮 LLM（也避免机器人刷屏式地回三条）。
4. **本轮调用过 send_qq_message 就不再自动回发正文**。否则同一句话会被
   发两遍。
"""

import asyncio
import inspect
import json
import logging
import os
import re
import time

try:
    import msvcrt                      # Windows 文件锁，用于单实例保护
except ImportError:                    # 非 Windows 平台退化为不做检查
    msvcrt = None

from app import (agents as agent_store, image_jobs, image_out, interject,
                 logsetup, longterm, notify, qq_api, qq_status, recent,
                 usage)
from app.agent import run_agent_stream, tail_tokens
from app.agent_prompt import build_stable_prompt
from app.config import (
    BASE_DIR, QQ_AGENT_ID, QQ_BOT_NAME, QQ_BLACKLIST_USERS,
    QQ_CONTEXT_MAX_CHARS, QQ_CONTEXT_MESSAGES,
    QQ_DEBOUNCE_SECONDS, QQ_FORWARD_THRESHOLD, QQ_GROUP_AT_ONLY,
    QQ_GROUP_KEYWORDS,
    QQ_MAX_CONCURRENCY, QQ_MEMORY_INJECT_LIMIT, QQ_MEMORY_INJECT_MAX_CHARS,
    QQ_PENDING_MAX_CHARS, QQ_PENDING_MAX_ITEMS,
    QQ_PRIVATE_ENABLE, QQ_QUOTE_MAX_CHARS, QQ_TOKEN, QQ_TURN_TIMEOUT,
    QQ_WHITELIST_GROUPS, QQ_WHITELIST_USERS, QQ_WS_URL,
    QQ_IMAGE_ATTACH_MAX_EDGE, provider_vision,
)
from app.memory import load_history, save_history

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:          # 旧版 websockets 的兼容路径
    from websockets import connect as ws_connect

log = logging.getLogger("qq_bot")

# 首次连接失败后的重试间隔（秒），指数退避到上限。NapCat 启动后需要先扫码
# 登录，3001 要等登录成功才监听，所以适配层刚起来时连不上属于常态。
_RECONNECT_MIN = 5
_RECONNECT_MAX = 60

# websockets 用 proxy=None 显式关掉代理，旧版本没有这个参数。不关代理会被
# 本机的 Clash 之类劫持：连 ws://127.0.0.1 的握手会被送去代理，换回
# 502 InvalidProxyStatus 并让进程当场退出。
try:
    _WS_SUPPORTS_NO_PROXY = "proxy" in inspect.signature(ws_connect).parameters
except (TypeError, ValueError):
    _WS_SUPPORTS_NO_PROXY = False

# 与 app/main.py 的 SESSION_EVENTS 同义：这几类事件出流时消息已写进 history，
# 所以看到就要落盘（生图可能阻塞很久，不落盘的话进程被杀会丢整轮）
SESSION_EVENTS = ("user", "assistant", "tool_result", "aborted")

# 生图工具返回的是相对地址 /api/image/<file>，这里把它换成协议端能直接拉的
# ComfyUI 地址。不用网页端的 /api/image 是因为适配层是独立进程，不该依赖
# 网页端 Flask 同时开着。
_IMAGE_PATH_RE = re.compile(r"/api/image/([^\s)\"'，。]+)")
_CQ_RE = re.compile(r"\[CQ:([a-z_]+)((?:,[^\]]*)?)\]")

# 每轮往 extra_context 里塞几条「最近生图」回执。3 条是用户点名要的粒度
# （2026-09-29）——够它回答「刚才那张好了没」，又不至于把尾巴撑长。
IMAGE_RECALL_COUNT = 3


def _norm_reply(text):
    """回复正文的归一化形式，用于同轮去重：只抹平空白差异，不改字。"""
    return " ".join((text or "").split())


# ─── 会话线的 system 头 ──────────────────────────────

def _session_prompt_extra(session_key):
    """该会话线在 settings.json 里的自定义提示词（管理页按会话编辑）。

    键 session_prompts = {"group_<群号>": "...", "private_<QQ号>": "..."}；
    没配或空串 = 用默认人设，不打折。
    """
    from app.agents import load_settings
    try:
        prompts = load_settings(QQ_AGENT_ID).get("session_prompts") or {}
    except Exception:
        return ""
    return str(prompts.get(session_key) or "").strip()


def _session_prompt_agent(session_key):
    """该会话线「借用」的 agent id（settings.json 的 session_prompt_agents）。

    配了就用那个 agent 的**完整**稳定层 system prompt 当基底（整个换人，
    不只是加一段）；没配 / 配了自己 / 配了个不存在的 id = 回默认人设。
    """
    from app import agents as agent_store
    try:
        m = (agent_store.load_settings(QQ_AGENT_ID)
             .get("session_prompt_agents") or {})
    except Exception:
        return ""
    aid = str(m.get(session_key) or "").strip()
    if not aid or aid == QQ_AGENT_ID:
        return ""
    if agent_store.safe_agent_id(aid) is None:
        return ""
    return aid


def _session_system_prompt(session_key):
    """该会话线的**人设覆盖**（settings.json 的 session_system_prompts）。

    非空 = 顶替 agents/<id>/prompt.md 那一层，其余各段（工具调用协议、工具列表、
    安全规则、行为规则、Skill 目录、环境说明、稳定参考块）照常动态拼装。
    想给某个群 / 私聊单独改人设就走这里。别整份替换——那会把工具目录和
    Skill 目录写成快照，之后加工具加技能就全对不上了。
    """
    from app.agents import load_settings
    try:
        m = load_settings(QQ_AGENT_ID).get("session_system_prompts") or {}
    except Exception:
        return ""
    return str(m.get(session_key) or "").strip()


def _effective_agent(session_key):
    """这条会话线实际生效的 agent。

    配了人设覆盖就回 QQ 默认——覆盖是本会话专属的，比借用更具体，所以让借用
    让位；历史也仍落 QQ 自己的目录（跟「借用」不同：借用是整轮被接管）。
    """
    if _session_system_prompt(session_key):
        return QQ_AGENT_ID
    return _session_prompt_agent(session_key) or QQ_AGENT_ID


def _session_env_note(session_key):
    """生成当前会话环境的系统级说明，让模型一开始就知道自己处在私聊还是群聊、对面是谁。

    之前 agents/qq/prompt.md 写死「在 QQ 群里」，导致私聊也被当成群聊、bot 一直按
    群友人设在演。这里按 session_key 解析出 target/target_id 动态生成，不靠模型自猜。
    """
    target, _, target_id = session_key.partition("_")
    try:
        from app import qq_names
        name = (qq_names.name_for(target, target_id) or "") if target_id else ""
    except Exception:
        name = ""
    if target == "group":
        where = ("群聊「%s」(群号 %s)" % (name, target_id)) if name else ("群聊(群号 %s)" % target_id)
        return ("【当前环境】你正处在**群聊**里：%s。群里有多个真人，你是其中一个"
                "群友——不是客服、不是公众号、别点名所有人、别当主持，按群友的方式接话。"
                % where)
    # private（以及其它未知情况按私聊处理，最保守）
    who = ("对方 QQ %s（昵称 %s）" % (target_id, name)) if name else ("对方 QQ %s" % target_id)
    return ("【当前环境】你正和%s进行**私聊**（一对一，没有群友在旁边）。"
            "私聊里你可以给这个人单独存长期记忆（memory_* 工具），"
            "这些只属于他一个人——别当成群聊，也绝不要把 A 的东西用在 B 身上。"
            % who)


def _stable_blocks(session_key):
    """会钉进系统头的「稳定参考块」：长期记忆（私聊 / 群聊都注入）。

    2026-10-06 私有化改造时这里曾下线表情包清单；2026-10-08 回退恢复后，
    清单改走 `_run_turn` 里的 extra_context 通道（每轮现取现用、出流即弃），
    **不再钉系统头**——库有 50 张、900+ 字，钉进系统头等于把前缀缓存撑大，
    而表情包是「想发才发」的锦上添花，不值得长期占位。
    长期记忆维持「钉在历史之前」的做法——内容一天也就写几次，放系统头 =
    前缀缓存里只付一次钱；两种会话都注入（用户明确要求「长期规范每轮注入」）。

    ⚠️ 必须逐字节稳定：每次调用输出不一样的话，系统头会每轮重写，反而把
    整段前缀缓存打没。改动前先确认确定性（记忆按时间序输出）。
    """
    parts = []
    mem = longterm.format_memories(QQ_AGENT_ID,
                                   session_key.split("_", 1)[1],
                                   QQ_MEMORY_INJECT_LIMIT,
                                   QQ_MEMORY_INJECT_MAX_CHARS)
    if mem:
        parts.append(mem)
    return "\n\n".join(parts)


def _session_head(session_key, aid):
    """这条会话线应有的 system 头 = 该 agent 稳定层 + 会话附加词 + 环境说明
    + 稳定参考块（表情包清单 / 长期记忆）。

    优先级从高到低：人设覆盖 > 借用助手 > 会话附加词 > 默认人设。
    人设覆盖只顶 prompt.md 那一层，工具目录 / Skill 目录 / 环境说明照常拼装。

    返回 (head, 实际生效的 agent_id)。borrow 的 agent 构建失败时回落
    QQ 默认稳定层。agent_prompt.sync_session_system 不感知会话附加词，
    QQ 侧的同步一律走这里，别用它。
    """
    override = _session_system_prompt(session_key)
    try:
        stable = build_stable_prompt(aid, persona_override=override or None)
    except Exception:
        stable = build_stable_prompt(QQ_AGENT_ID,
                                     persona_override=override or None)
        aid = QQ_AGENT_ID
    extra = _session_prompt_extra(session_key)
    if extra:
        stable = (stable + "\n\n## 会话专属人设（优先于上面的角色定义）\n\n"
                  + extra)
    # 环境说明是会话级稳定事实，直接钉在系统头里，模型从第一条消息就知道
    # 自己在私聊还是群聊、对面是谁——而不是永远按群聊人设演。
    stable = stable + "\n\n" + _session_env_note(session_key)
    # 稳定参考块同样钉在系统头里：内容与原先一字不差，只是从「每轮必 miss
    # 的尾巴」挪到了「历史之前的前缀缓存」。借用别的 agent 的会话线不注入
    # ——接管者没有这套表情包和记忆。
    if aid == QQ_AGENT_ID:
        blocks = _stable_blocks(session_key)
        if blocks:
            stable = stable + "\n\n" + blocks
    return stable, aid


def _ensure_system_prompt(session_key):
    """把这条会话线的首条固定为稳定的 system 消息（prefix cache 锚点）。

    会话线借用了别的 agent（session_prompt_agents）就**整个换成那个
    agent 的身份**：system 用它的稳定层，历史也落它自己的目录——
    它就是这条会话线的主人，不是套壳。每轮重建/同步首条 system，
    管理页改完下一条消息就生效。
    """
    aid = _effective_agent(session_key)
    head, aid = _session_head(session_key, aid)
    keep = [m for m in load_history(aid, session_key)
            if m.get("role") != "system"]
    save_history([{"role": "system", "content": head}] + keep,
                 aid, session_key)


def _sync_session_head(session_key, aid):
    """人设/配置/附加词变了就把首条 system 换成最新内容。

    内容没变一个字节都不动，保住这条会话的前缀缓存。返回是否替换了。
    """
    from app.memory import peek_system
    head, aid = _session_head(session_key, aid)
    if peek_system(aid, session_key) == head:
        return False
    keep = [m for m in load_history(aid, session_key)
            if m.get("role") != "system"]
    save_history([{"role": "system", "content": head}] + keep,
                 aid, session_key)
    return True


# ─── 事件解析 ────────────────────────────────────────

def _cq_arg(rest, key):
    """从 CQ 码的参数串里取一个值（`...,url=http://x,y=1` 这种形式）。"""
    for part in (rest or "").lstrip(",").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == key:
                return v.strip()
    return ""


def _parse_segments(ev):
    """从事件里取出文本、@ 标记、以及图片地址列表。

    OneBot 有两种上报格式：message 数组（结构化）和 raw_message 字符串
    （CQ 码）。NapCat 配的是哪种都要能认，所以两条路都走。

    图片在这里**只取地址，不下载**：下载是 IO，得放到 worker 线程里做
    （见 SessionRunner._prepare_images），事件循环上不能有阻塞操作。
    """
    self_id = str(ev.get("self_id", ""))
    segs = ev.get("message")

    if isinstance(segs, list):
        parts, at_me, images = [], False, []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            sdata = seg.get("data") or {}
            if stype == "text":
                parts.append(str(sdata.get("text", "")))
            elif stype == "at":
                if str(sdata.get("qq", "")) == self_id:
                    at_me = True
            elif stype == "image":
                url = str(sdata.get("url") or "")
                if url:
                    images.append(url)
                else:
                    # 只给了本地文件名（file）时拿不到图，退回占位说明
                    parts.append("[图片]")
            elif stype == "mface":
                # 商城表情包：NapCat 一般带 url，能当普通图收（表情库/识图都认）
                url = str(sdata.get("url") or "")
                if url:
                    images.append(url)
                else:
                    parts.append("[表情]")
            elif stype == "face":
                parts.append("[表情]")
        return "".join(parts).strip(), at_me, images

    raw = str(ev.get("raw_message") or "")
    images = []

    def _sub(m):
        name, rest = m.group(1), m.group(2)
        if name == "at" and ("qq=" + self_id) in rest:
            _sub.at_me = True
        elif name == "image":
            url = _cq_arg(rest, "url")
            if url:
                images.append(url)
        elif name == "mface":
            url = _cq_arg(rest, "url")
            if url:
                images.append(url)
        return ""

    _sub.at_me = False
    return _CQ_RE.sub(_sub, raw).strip(), _sub.at_me, images


def _extract_quotes(ev):
    """取出这条消息里的引用来源（reply / forward 段）。

    这两类段只带一个 id，被引用的正文不在这条消息里，所以单独提取出来，
    留到 _run_turn 里再回头查——那时才确认了「这条消息确实要回」，否则
    群里每来一条消息都要白跑一次 HTTP。

    与 _parse_segments 分开，是因为两者性质不同：text / at / image 是消息
    本体（决定回不回、谁来问），引用只是本轮的附加上下文。

    返回 [{"kind": "reply", "id": ...}] 或
         [{"kind": "forward", "id": ..., "nodes": [...]}]。
    """
    out = []
    segs = ev.get("message")

    if isinstance(segs, list):
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            stype, sdata = seg.get("type"), seg.get("data") or {}
            if stype == "reply":
                mid = str(sdata.get("id") or "")
                if mid:
                    out.append({"kind": "reply", "id": mid})
            elif stype == "forward":
                nodes = sdata.get("content")
                out.append({
                    "kind": "forward",
                    "id": str(sdata.get("id") or ""),
                    "nodes": nodes if isinstance(nodes, list) else None,
                })
        return out

    raw = str(ev.get("raw_message") or "")
    for m in _CQ_RE.finditer(raw):
        name, rest = m.group(1), m.group(2)
        if name == "reply":
            mid = _cq_arg(rest, "id")
            if mid:
                out.append({"kind": "reply", "id": mid})
        elif name == "forward":
            fid = _cq_arg(rest, "id")
            if fid:
                out.append({"kind": "forward", "id": fid, "nodes": None})
    return out


def _quote_body(ev, limit):
    """把一条被引用的消息渲染成 (正文, 说话人, 图片地址列表)。

    这里直接复用 _parse_segments：get_msg 返回的结构与 WS 上报的消息事件
    同构，同一套解析逻辑拿来就能用。注意**里层的引用不再展开**——只解析
    正文，它自己带的 reply 段直接忽略，否则「引用了引用」会一层层追下去。
    """
    text, _at, images = _parse_segments(ev)
    who = ((ev.get("sender") or {}).get("card")
           or (ev.get("sender") or {}).get("nickname") or "")
    body = text or ("（图片）" if images else "（没有可读内容）")
    if limit > 0 and len(body) > limit:
        body = body[:limit] + "……（过长已截断）"
    return body, who, images


def _resolve_quote(q, limit):
    """把一个引用来源拉取并渲染成 (文本块, 图片地址列表)。

    拉取失败一律降级成一句说明：引用只是本轮的补充上下文，取不到不该让
    整轮对话失败（与取图失败的处理一致）。返回空文本表示这条引用没内容。
    """
    if q.get("kind") == "forward":
        nodes = q.get("nodes")
        if not nodes and q.get("id"):
            try:                     # 兜底：forward 段没带 content 时再问一次
                nodes = qq_api.get_forward_msg(q["id"]).get("messages") or []
            except Exception as exc:
                log.warning("拉取转发的聊天记录失败 %s：%s", q.get("id"), exc)
                return "[转发的聊天记录无法读取]", []
        lines, images, total = [], [], 0
        for node in (nodes or []):
            if not isinstance(node, dict):
                continue
            body, who, node_images = _quote_body(node, limit)
            lines.append("%s：%s" % (who, body) if who else body)
            images.extend(node_images)
            total += len(lines[-1])
            if limit > 0 and total >= limit:
                lines.append("……（记录过长，已截取）")
                break
        if not lines:
            return "", []
        return "[转发的聊天记录]\n" + "\n".join(lines), images

    try:
        msg = qq_api.get_message(q.get("id"))
    except Exception as exc:
        log.warning("拉取引用的消息失败 %s：%s", q.get("id"), exc)
        return "[引用的消息无法读取]", []
    body, who, images = _quote_body(msg, limit)
    head = "[引用 %s 的消息] " % who if who else "[引用的消息] "
    return head + body, images


def _session_key(target, target_id):
    return "%s_%s" % (target, target_id)


def scene_marker(target):
    """告诉模型「你现在在私聊还是群聊」。**内容尺度规则全靠它生效。**

    人设第十五节写了「私聊允许成人向 NSFW、群聊完全禁止」，但模型没有
    任何别的途径知道自己在哪种会话——`build_stable_prompt` 只收 agent_id、
    不区分场景（同一个 agent 的私聊群聊共用一份人设）。

    不注入这句的后果很具体：群聊里有人起哄让它写，它照人设里「私聊可以写」
    那半截理解，就真写了——**该静音的场合出声，是最坏的一种错**。
    所以每轮都显式给一句，且放在 extra_context 最前面（最先被看到）。
    """
    if target == "private":
        return ("[会话场景] 这是**私聊**，只有用户和你两个人。"
                "按人设第十五节走私聊规则。")
    return ("[会话场景] 这是**群聊**，有第三人在场。"
            "按人设第十五节走群聊规则：任何色情内容都不出，"
            "正文不写、图不出、暗示性的也不发。")


# _should_reply 拒绝的原因之一，单独提出来是因为 _dispatch 要按它分流：
# 只有「没被 @、也没命中触发词」这一类才值得再问一句「那我要不要主动接
# 一句」——它意味着「这条不是冲机器人来的，但也许可以搭个话」。别的拒绝
# 理由（黑名单、群不在白名单、@ 了却什么都没发）都该照旧丢掉。
REASON_NO_MENTION = "未 @ 且未命中关键词"

# 主动接话时往前翻多少条消息找「最近一张图」。判断模型的上下文是
# QQ_INTERJECT_CONTEXT_MESSAGES(12) 条，图再老多半已经不在当前话题里了。
_INTERJECT_IMAGE_LOOKBACK = 12


def _private_gate(user_id):
    """私聊闸：settings.json 优先（管理页热改，不用重启），缺省回落 .env。

    settings 里写了 private_enable / private_whitelist / private_whitelist_on
    就听 settings 的；这些键都没写的老部署按 .env 的 QQ_PRIVATE_ENABLE /
    QQ_WHITELIST_USERS 照旧跑（名单空 = 不限制）。管理页一旦写过白名单，
    语义就是真白名单：名单外一律不回，空名单 = 谁都私聊不了。
    private_whitelist_on=False = 白名单开关关掉，名单不生效、谁都能聊
    （用户 2026-09-26 加的需求，方便临时放开）。
    load_settings 按 mtime 缓存，管理页改完下一条消息就生效。
    """
    from app.agents import load_settings
    try:
        s = load_settings(QQ_AGENT_ID)
    except Exception:
        s = {}
    if "private_enable" in s:
        if s.get("private_enable") is False:
            return False, "私聊已被管理员关闭"
    elif not QQ_PRIVATE_ENABLE:
        return False, "私聊未开启"
    if s.get("private_whitelist_on") is False:
        pass    # 白名单开关关着：不看名单，任何人的私聊都放行（黑名单/总开关照拦）
    elif "private_whitelist" in s:
        wl = [str(x) for x in (s.get("private_whitelist") or [])]
        if str(user_id) not in wl:
            return False, ("私聊白名单为空" if not wl else "不在私聊白名单")
    elif QQ_WHITELIST_USERS and user_id not in QQ_WHITELIST_USERS:
        return False, "不在私聊白名单"
    return True, ""


# 私聊「额度耗尽」固定话只发一次的记账：{(agent_id, user_id, date): True}。
# 进程级内存即可——它只防「同一轮/同一天里重复发同一句话」，重启后重发一次
# 无伤大雅（对方最多多收到一条提示）。
_quota_notice_sent = {}


def _private_quota_hardstop(user_id):
    """私聊额度用尽后的硬静默闸。

    返回 (allow, notice)。allow=False 时**整条私聊都不再回**：
      - 若今天还没发过固定话 → notice = 那句提示（由调用方发一次）；
      - 已经发过 → notice = ""（完全沉默）。

    触发条件：私聊额度开着的、且该用户已用完**生效上限**（单用户覆盖优先于
    全局，见 agents.private_image_user_limit），且 `private_quota_hardstop` 开着。
    免额名单 / 不限量（生效上限 <= 0）一律放行。
    """
    from app.agents import (private_image_daily_limit,
                            private_image_quota_whitelist,
                            private_image_user_limit,
                            private_quota_hardstop_on,
                            PRIVATE_QUOTA_EXHAUSTED_NOTICE)
    try:
        aid = QQ_AGENT_ID
        if not private_quota_hardstop_on(aid):
            return True, ""
        # 单用户覆盖优先（2026-10-04）：单独设过就按它算，否则按全局 + 免额名单。
        override = private_image_user_limit(aid, user_id)
        if override is not None:
            if override <= 0:
                return True, ""
            limit = override
        else:
            limit = private_image_daily_limit(aid)
            if limit <= 0:
                return True, ""
            if str(user_id) in private_image_quota_whitelist(aid):
                return True, ""
        from app import image_quota
        if image_quota.used(user_id) < limit:
            return True, ""
    except Exception as exc:
        # 读配置出岔子不该把私聊整体堵死——放行，退回从前行为。
        log.warning("私聊硬静默闸判定失败，放行：%s", exc)
        return True, ""

    key = (QQ_AGENT_ID, str(user_id), time.strftime("%Y-%m-%d"))
    if _quota_notice_sent.get(key):
        return False, ""
    _quota_notice_sent[key] = True
    # 文案里的次数用实际生效的额度，别写死 10——额度改了（含单独设的）提示也得跟着改。
    notice = PRIVATE_QUOTA_EXHAUSTED_NOTICE
    try:
        if int(limit) != 10:
            notice = notice.replace("今日10次生图额度耗尽",
                                    "今日%d次生图额度耗尽" % int(limit))
    except (TypeError, ValueError):
        pass
    return False, notice


# ─── 群聊违规禁言 ─────────────────────────────────────
#
# 2026-10-04 用户需求：群里 AI 的图被审核累计判违规 5 次 → 禁言该群 1 小时；
# 禁言期间被 @ / 命中关键词 → 回「禁言中，X点X分解封」。见 app/group_mute.py。

_MUTE_NOTICE_LAST = {}      # {群号: 上次回禁言提示的时间戳}，防提示刷屏


def _mute_notice_text(group_id):
    """禁言提示「禁言中，X点X分解封」。解封时间取本地时分。"""
    from app import group_mute
    until = group_mute.muted_until(group_id)
    if not until:
        return ""
    lt = time.localtime(until)
    return "禁言中，%d点%02d分解封。" % (lt.tm_hour, lt.tm_min)


def _group_mute_gate(group_id, at_me, text):
    """群聊禁言闸。返回 (allow, notice)。

    allow=False 时：
      - 若这条是 @ 机器人 / 命中关键词（冲它来的）→ notice = 禁言提示
        （同一群 60 秒内只提示一次，免得刷屏）；
      - 否则 notice = ""（不 @ 的群聊消息，静默忽略）。
    """
    from app import group_mute
    from app.agents import group_mute_on
    try:
        if not group_mute_on(QQ_AGENT_ID):
            return True, ""
        if not group_mute.is_muted(group_id):
            return True, ""
    except Exception as exc:
        log.warning("群禁言闸判定失败，放行：%s", exc)
        return True, ""

    # 禁言中。只有「冲它来的」才回提示，且限频。
    targeted = bool(at_me)
    if not targeted:
        for kw in QQ_GROUP_KEYWORDS:
            if kw and kw in (text or ""):
                targeted = True
                break
    if not targeted:
        return False, ""
    gid = str(group_id)
    now = time.time()
    if now - _MUTE_NOTICE_LAST.get(gid, 0) < 60:
        return False, ""
    _MUTE_NOTICE_LAST[gid] = now
    return False, _mute_notice_text(gid)


def _should_reply(ev, target, target_id, text, at_me, has_image=False,
                  has_quote=False):
    """判定这条消息要不要回。返回 (bool, 原因)，原因只用于日志。

    has_image / has_quote 参与判定的理由：@ 了机器人却只发一张图、或者只
    引用一条消息不写字（"这句怎么回"），都是常见用法，以前只看 text 会把
    它们整个丢掉。注意「有内容」判据是 `text or has_image or has_quote`
    ——这些也算内容，但**不 @ 的群里仍然不看**，触发规则没放宽。
    """
    user_id = str(ev.get("user_id", ""))
    has_content = bool(text) or bool(has_image) or bool(has_quote)

    if user_id in QQ_BLACKLIST_USERS:
        return False, "在黑名单里"

    if target == "private":
        ok, why = _private_gate(user_id)
        if not ok:
            return False, why
        return (has_content, "私聊")

    group_id = str(target_id)
    if QQ_WHITELIST_GROUPS and group_id not in QQ_WHITELIST_GROUPS:
        return False, "群不在白名单"

    if at_me:
        return (has_content, "被 @")
    for kw in QQ_GROUP_KEYWORDS:
        if kw in text:
            return True, "命中关键词 " + kw
    if not QQ_GROUP_AT_ONLY:
        return (has_content, "群全量模式")
    return False, REASON_NO_MENTION


# ─── 一批消息的合并 ──────────────────────────────────

def _merge_batch(batch, max_items=None, max_chars=None, prefix=True):
    """把攒下来的一批消息拼成一条文本，并施加两道闸。

    静默窗口只负责「等连发到齐」，它自己不限制攒下多少：群里被刷屏时
    _pending 会一直涨，直接 join 出来的那一条会长到离谱，一次全灌进模型
    （既撑爆上下文预算，也把真正有用的近期内容冲淡）。所以这里只取最近的：

    - 条数上限：超过就只保留最后 max_items 条；
    - 字数上限：从最新往前装，装不下就停，更旧的丢掉。

    **最新的那条永远保留**，哪怕它自己就超过字数上限——否则会把用户刚说
    的话整个吞掉，那比超长更糟。两个上限 <=0 表示该项不限制。

    prefix=True（群聊）时给消息署名：合并窗口里可能混着好几个人的消息，
    谁说的哪句必须跟着走——尤其纯图消息，不署名模型会把图安到正好在
    说话的那个人头上。dispatch 已给「要回的」文本加过前缀，startswith
    挡住重复；主动接话入队的（tentative）没加过，在这里补上。
    
    偶尔有一条解析不出发送者（协议端没给名片/昵称）。这时跟着上一条已知的
    人走——空行会被模型当成「不知道谁说的」，进而把话安错人。按时间正序过
    一遍才能补，所以署名先算完，再走下面的截断（截断是从新往旧取的）。
    """
    if max_items is None:
        max_items = QQ_PENDING_MAX_ITEMS
    if max_chars is None:
        max_chars = QQ_PENDING_MAX_CHARS

    # 只发图不打字、只引用不写字的消息也算一条，不能按 text 过滤掉，否则
    # 「@机器人 + 一张图」「引用一句 + 直接发送」会被整条丢弃。图的下载与
    # 张数上限在 _run_turn / _prepare_images 里管，引言在 _resolve_quote 里拉。
    items = [x for x in batch
             if x.get("text") or x.get("images") or x.get("quotes")]
    if max_items > 0 and len(items) > max_items:
        log.info("待处理 %d 条，只取最近的 %d 条", len(items), max_items)
        items = items[-max_items:]

    # 第一步：按时间正序算好每行的署名（无名行跟着上一条已知的人）
    staged, last_who = [], ""
    for it in items:
        t = it["text"]
        who = it.get("sender") or ""
        if who:
            last_who = who
        owner = who or (last_who if prefix else "")
        n_img = len(it.get("images") or [])
        if prefix and owner and t and not t.startswith(owner + "："):
            t = owner + "：" + t
        if n_img:
            # 图的署名跟着消息走：有字的在句尾标张数，纯图的给一行占位
            if t:
                t += "（发了%d张图）" % n_img
            elif prefix and owner:
                t = owner + "：[图片]"
            else:
                t = "[图片]"
        staged.append(t)

    # 第二步：从最新往回装，装不下就停（最新的那条一定在）
    lines, total = [], 0
    for t in reversed(staged):
        if lines and max_chars > 0 and total + len(t) > max_chars:
            break
        if t:
            lines.append(t)
        total += len(t)
    lines.reverse()
    return "\n".join(lines).strip()


# ─── 一条会话线的串行执行器 ──────────────────────────

# 「对方不是好友、私聊发不出去」的管理员通知，每个对象每天最多推一次。这个失败
# 会**反复发生**（对方每发一条消息就试一次发送），不设闸会把通知刷爆。
_FRIEND_REQUIRED_NOTIFIED = set()


def _note_private_send_failure(target, target_id, exc):
    """私聊回发失败时给一条**看得见**的信号。返回 True = 已识别并处理。

    背景（2026-09-30 用户报「小小怪无法回复私聊，后台就闪一下，然后就没有了」）：
    机器人其实**正常处理**了那条私聊——跑了一整轮、模型也生成了回复，卡在最后
    一步投递：协议端拒收，因为 QQ 不允许给非好友发私聊
    （`retcode 100 / result=16「发送失败，请先添加对方为好友」`）。

    原先这条只在 `_deliver` 里被 `log.exception` 记成一段堆栈，看着像代码崩了，
    实际是 QQ 的策略限制——**加好友就能好**。所以这里把它降级成一条说得清的
    WARNING，并顺手推一次管理员通知；否则用户永远只能看到「闪一下」。
    """
    from app import qq_api
    if target != "private" or not qq_api.friend_required_error(exc):
        return False
    log.warning("私聊发不出去：%s 还不是好友（QQ 不允许给陌生人发私聊）。"
                "让对方先加好友，或改到群里说。", target_id)
    today = time.strftime("%Y-%m-%d", time.localtime())
    key = (today, str(target_id))
    if key in _FRIEND_REQUIRED_NOTIFIED:
        return True
    # 只留今天的键，免得这个集合随天数无限涨。
    for k in [k for k in _FRIEND_REQUIRED_NOTIFIED if k[0] != today]:
        _FRIEND_REQUIRED_NOTIFIED.discard(k)
    _FRIEND_REQUIRED_NOTIFIED.add(key)
    try:
        notify.push_text(
            "有人私聊，但我回不了",
            "QQ %s 发来私聊，机器人处理完了却发不出去——对方还不是好友。<br>"
            "QQ 不允许给非好友发私聊，让他加一下好友就行。<br>"
            "（同一个对象每天只推一次这条提醒）" % target_id)
    except Exception:
        log.debug("推「私聊发不出去」通知没成功", exc_info=True)
    return True


class SessionRunner:
    """把同一条会话线上的消息排队、合并、串行交给 agent。

    _pending 攒消息，_loop 在静默窗口结束后一次性取走——这样群里连发三句
    只会跑一轮。取走时经 _merge_batch 施加条数与字数上限，防刷屏灌爆。
    不同 SessionRunner 之间互不影响，并发上限由外部信号量控制。
    """

    def __init__(self, bot, session_key, target, target_id):
        self.bot = bot
        self.session_key = session_key
        self.target = target
        self.target_id = target_id
        self._pending = []
        self._task = None
        # 状态后台的可观测字段：本轮处在哪个阶段、从什么时候开始。
        # 阶段 = debouncing（攒连发）→ waiting_slot（抢并发槽）→ running
        # （抢到了，在跑模型）→ idle（空闲）。
        # waiting_slot 才是「我以为卡了」的真正现场：QQ_MAX_CONCURRENCY 个
        # 槽占满后，后面的会话就停在 `async with self.bot.sem` 那一行干等，
        # 从日志上什么都看不出来。把它暴露出来，后台才能显示「谁在排队」。
        self.state = "idle"
        self.state_since = time.monotonic()
        self.turn_preview = ""      # 本轮首条消息（谁在问什么）
        self.batch_senders = []     # 本轮合并了哪些人的消息

    def submit(self, text, sender_name="", images=None, quotes=None,
               tentative=False):
        """tentative=True 表示「这条没 @ 机器人、也没命中触发词」——它不是
        非回不可的消息，要不要开口得先问一次判断模型（见 _run_turn 开头）。
        """
        item = {"text": text, "sender": sender_name,
                "images": images or [], "quotes": quotes or [],
                "tentative": bool(tentative)}
        self._pending.append(item)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while self._pending:
            # 静默窗口：等连发的后续消息到齐再一起处理
            self.state = "debouncing"
            self.state_since = time.monotonic()
            await asyncio.sleep(QQ_DEBOUNCE_SECONDS)
            batch, self._pending = self._pending[:], []
            if not batch:
                continue
            t0 = time.monotonic()
            # 抢槽前：从这里到拿到 sem 之间，就是「谁在排队」的现场
            self.state = "waiting_slot"
            self.state_since = t0
            self.turn_preview = (batch[0].get("text") or "")[:40]
            self.batch_senders = [b.get("sender") or "" for b in batch]
            try:
                async with self.bot.sem:
                    waited = time.monotonic() - t0
                    self.state = "running"
                    self.state_since = time.monotonic()
                    if waited > 30:
                        # 并发槽迟迟拿不到 = 有轮次占着坑不干活。2026-09-27
                        # 的单群卡死事故里，卡点不在任何已设超时的调用上，
                        # 这行警告就是为下次定位留的探针。
                        log.warning("%s 等并发槽 %.0f 秒（上限 %d），"
                                    "疑似有轮次卡死", self.session_key,
                                    waited, QQ_MAX_CONCURRENCY)
                    # 整轮硬上限：单群卡死不再传染（保险丝，见 QQ_TURN_TIMEOUT）。
                    # 超时放弃的是「等结果」这件事——线程还在后台跑，它若真
                    # 完成了，回复仍会发出去（迟到总比没有强）。
                    await asyncio.wait_for(
                        asyncio.to_thread(self._run_turn_scoped, batch),
                        timeout=QQ_TURN_TIMEOUT)
            except asyncio.TimeoutError:
                log.error("%s 单轮超时（%d 秒）放弃：n=%d 首条=%r——"
                          "线程仍在后台，回复可能迟到",
                          self.session_key, QQ_TURN_TIMEOUT, len(batch),
                          (batch[0].get("text") or "")[:40])
            except Exception:
                log.exception("处理 %s 的会话时出错", self.session_key)
            finally:
                log.info("▶ %s 一轮结束（%d 条，耗时 %.0f 秒）",
                         self.session_key, len(batch),
                         time.monotonic() - t0)
                # 成功 / 超时 / 异常都回 idle；while 再查 _pending，有新消息
                # 就进下一轮（重新置 debouncing）。
                self.state = "idle"
                self.state_since = time.monotonic()
                self.turn_preview = ""
                self.batch_senders = []

    @staticmethod
    def _prepare_images(urls, max_edge=None):
        """下载图片并转成 data URL，返回 (可用列表, 被丢弃的张数)。

        单张失败只记日志、跳过——一张图挂了不该让整轮对话停住，这正是
        「看不到这张图」的降级路径（模型会如实说看不到，而不是编内容）。

        max_edge：原生多模态链路传大一点（config.QQ_IMAGE_ATTACH_MAX_EDGE），
        反推提示词要靠它看清小道具和图内文字；识图转文字链路不传，走 1024。
        """
        from app.config import QQ_IMAGE_MAX_COUNT
        from app.vision import fetch_image, to_data_url

        if not urls:
            return [], 0
        picked = urls[:QQ_IMAGE_MAX_COUNT] if QQ_IMAGE_MAX_COUNT > 0 else urls
        out = []
        for i, url in enumerate(picked, 1):
            try:
                out.append(to_data_url(fetch_image(url), max_edge))
            except Exception as exc:
                log.warning("取图失败（第 %d 张）：%s", i, exc)
        return out, len(urls) - len(picked)

    def _should_interject(self):
        """这批消息没点名机器人，问一次判断模型：此刻值不值得主动开口。

        跑在 worker 线程里（调用方已经是 to_thread）。不放在 _dispatch 是有
        意的：模型首次加载要几十秒，堵在 WS 消息循环上会把所有群一起卡住。
        """
        verdict = interject.decide(QQ_AGENT_ID, self.target_id)
        if not verdict or not verdict["pass"]:
            return False
        return interject.speaking()

    def _run_turn_scoped(self, batch):
        """给整轮挂上用量归属（app/usage 的每日统计按会话分组靠它）。"""
        with usage.scope(self.session_key):
            self._run_turn(batch)

    def _run_turn(self, batch):
        """在 worker 线程里跑一轮（run_agent_stream 是同步生成器）。"""
        # 整批都是「没点名机器人」的消息时，先让判断模型决定要不要开口。只要
        # 混进一条 @ 或命中触发词的，就照常回，不必问。
        voluntary = all(it.get("tentative") for it in batch)
        if voluntary and not self._should_interject():
            return
        # 回复对象不在协议层指定——模型自己在正文里称呼人（"233，你说的
        # 我知道呀"），上下文里每条消息都带昵称，它天然知道在跟谁说话。
        if voluntary:
            # 主动开口不是「回复谁」——那些群消息也不是对它说的，所以不能当
            # 正文喂进去，否则模型会以为自己被问了。上下文由 extra_context
            # 的群聊背景负责，这里只留一句说明。
            batch = [{"text": interject.INTERJECT_PROMPT, "sender": "",
                      "images": [], "quotes": []}]
            # 判断模型看不见图（上下文里图只是 "[图片]" 占位符）。它判「接」
            # 往往就是好奇那张图——把最近两张真正捞出来给主模型看，不然只能
            # 对着看不见的东西装懂。两张是因为群里经常连着甩表情，光看最新
            # 一张常常不够。每张都带上「是谁发的」：不署名的话，模型会把它
            # 安到最近在发言的那个人头上。
            recs = recent.recent_image_records(QQ_AGENT_ID, self.target_id,
                                               _INTERJECT_IMAGE_LOOKBACK, 2)
            if recs:
                batch[0]["images"] = [r["m"] for r in recs]
                owners = []
                for r in recs:
                    who = r.get("n") or r.get("u") or ""
                    if who and who not in owners:
                        owners.append(who)
                if owners:
                    batch[0]["text"] += "\n（最近的 %d 张图片是 %s 发的）" \
                        % (len(recs), " 和 ".join(owners))

        text = _merge_batch(batch, prefix=(self.target == "group"))
        # 图片段单独收集：只发图不打字是合法用法（"帮我看下这个"），
        # 不能因为 text 为空就把整轮丢掉。owner 与 image_urls 一一对应，
        # 识图文字块靠它写清「谁发的图」，否则模型会把图安错人。
        image_urls = []
        image_owners = []
        for it in batch:
            who = it.get("sender") or ""
            for u in (it.get("images") or []):
                image_urls.append(u)
                image_owners.append(who)
        # 本条消息**自己带**的图有几张（不含引用里的）。后面「提取提示词」靠它
        # 判断这轮是「顺手引了张图来问词」还是「真的要处理一张图」——见下文。
        own_image_count = len(image_urls)

        # 引用/转发的正文不在这条消息里，得回头问协议端。放在这里而不是
        # _dispatch 里，是因为那时还没判定「这条要不要回」——否则群里每来
        # 一条消息都要白跑一次 HTTP。这也是 IO，必须在 worker 线程上做。
        quote_blocks, quote_images = [], []
        for it in batch:
            who = it.get("sender") or ""
            for q in (it.get("quotes") or []):
                block, q_images = _resolve_quote(q, QQ_QUOTE_MAX_CHARS)
                if not block:
                    continue
                # 署名必须跟着「引用这条消息的人」，不能只写被引的人——
                # 否则模型看到一段没有主人的引用，只能猜是谁在说话。
                if who and not block.startswith(who + "："):
                    block = who + "：" + block
                quote_blocks.append(block)
                quote_images.extend(q_images)
        # 引言里的图是被引那条消息里的，主人不在合并窗口里，宁可留空也不乱安
        image_urls = quote_images + image_urls
        image_owners = [""] * len(quote_images) + image_owners

        if quote_blocks:
            text = "\n\n".join(quote_blocks + ([text] if text else []))

        if not text and not image_urls:
            return

        # 原生多模态链路给大图：反推提示词要靠它看清小道具 / 服饰细节 / 图内
        # 文字。识图转文字链路（模型没视觉）仍走 1024——那边只要一段描述，
        # 大图纯属多烧 token（2026-11-03 用户反馈反推「不是一个级别」的根因之一）。
        _attach_edge = None
        try:
            _aid = _effective_agent(self.session_key)
            _acfg = agent_store.agent_config(_aid)
            if provider_vision(_acfg.get("provider"), _acfg.get("model")):
                _attach_edge = QQ_IMAGE_ATTACH_MAX_EDGE
        except Exception:
            log.exception("判断视觉能力失败，按小图处理 %s", self.session_key)

        data_urls, dropped = self._prepare_images(image_urls, _attach_edge)
        if dropped > 0:
            text = (text + "\n（另有 %d 张图片超过单条上限，未读取）"
                    % dropped).strip()
        if not text and not data_urls:
            return

        # 借用的会话线由被借的 agent **整轮接管**：跑它的身份、它的工具
        # 白名单、它的上下文预算；历史也落它自己的 sessions 目录（切回
        # 默认人设时，小小怪原来的历史原样还在）。
        run_agent = _effective_agent(self.session_key)
        history = load_history(run_agent, self.session_key)

        # 用户私有渠道链（2026-10-05）：这个私聊用户自带 key 的降级链。取不到
        # 就是 []，整条链路行为与从前完全一致；取到就让他这轮对话/识图/摘要
        # 都优先走他自己的账本（llm/vision 层负责「全失败再回落公共链」）。
        # **只在私聊生效**：群聊是多人共用的会话线，一条群消息不该花某个群友
        # 私人的额度；而且群会话的 target_id 是群号，本来就查不到用户渠道。
        private_chain = []
        if self.target == "private":
            try:
                private_chain = agent_store.user_llm_channel(
                    run_agent, self.target_id)
            except Exception:
                log.exception("取用户私有渠道失败 %s", self.session_key)

        if not history or history[0].get("role") != "system":
            _ensure_system_prompt(self.session_key)
            history = load_history(run_agent, self.session_key)
        elif _sync_session_head(self.session_key, run_agent):
            # 人设/配置/附加词变了，首条 system 已被替换 → 重新读一份带
            # 新头的历史。没变时一个字节都不动，前缀缓存不受影响。
            history = load_history(run_agent, self.session_key)

        # 群里垫一层「刚才在聊什么」的背景，让回复接得上话，而不是干巴巴地
        # 只答那一句。走 extra_context 而不是拼进 text：拼进 text 会写进会话
        # 历史，每轮重复堆一份，十几轮就把预算占满；这条通道每轮现取现用、
        # 出流即弃（与状态栏同一处理，见 app/agent.py 的 _status_message）。
        extra_context = scene_marker(self.target)
        if self.target == "group":
            recent_ctx = recent.format_recent(
                QQ_AGENT_ID, self.target_id,
                QQ_CONTEXT_MESSAGES, QQ_CONTEXT_MAX_CHARS)
            if recent_ctx:
                extra_context = extra_context + "\n\n" + recent_ctx
        # 长期记忆 / 表情包清单原先注入在这里，2026-09-29 搬到了系统头
        # （见 _stable_blocks）——内容一字不变，但从「每轮必 miss 的尾巴」
        # 挪进了前缀缓存，等于从每轮全价重付变成只付一次。别再挪回来。

        # 生图回执：图由 worker 直接发回会话，模型在提交那一刻之后就**收不到
        # 任何回音**——不给它这行，它就会以为图还没跑、反复说「我再帮你画一张」
        # （2026-09-29 用户提）。会话级事实，走同一条 extra_context 通道
        # （每轮现取现用、出流即弃，不写回 history）。
        try:
            jobs_line = image_jobs.recent_line(self.target, self.target_id,
                                               IMAGE_RECALL_COUNT)
            if jobs_line:
                extra_context = (extra_context + "\n\n" + jobs_line
                                 if extra_context else jobs_line)
        except Exception:
            log.exception("生图回执注入失败 %s", self.session_key)

        # 私聊生图额度状态：额度拒过一次之后，那句拒绝会作为 tool_result 留在
        # history 里，模型会一直照着它回话——哪怕管理员已经把人加进免额名单
        # （2026-10-01 用户报「加了白名单，AI 还说我限额了」）。这行给它当下
        # 的锚点，与上面那条回执同通道：每轮现取现用、出流即弃，不写回 history。
        try:
            from app.agents import image_quota_line
            quota_line = image_quota_line(QQ_AGENT_ID, self.target,
                                          self.target_id)
            if quota_line:
                extra_context = (extra_context + "\n\n" + quota_line
                                 if extra_context else quota_line)
        except Exception:
            log.exception("额度状态注入失败 %s", self.session_key)

        # 表情包清单：把整库目录亮给模型，看图挑编号自己发。
        # 2026-10-06 私有化改造时随表情包一起下线，2026-10-08 回退恢复。
        # 走 extra_context 这条「每轮现取现用、出流即弃」的通道，不写回
        # history——库有 50 张，钉进历史等于每轮白背一遍。
        # 私聊也注入：库是全 agent 共享的，私聊里照样可以甩群里收的表情。
        # ⚠️ 2026-11-03：改成「白名单里有 send_sticker 才注入」。人设改成
        # 「专家提示词 + 生图助手」后表情包工具已从 agent.json 摘掉，但这行
        # 菜单是**无条件**注入的，菜单末尾写着「想甩表情就调 send_sticker 报编号」
        # ——模型会看到一个自己根本没有的工具名，然后去调它。这正是「人设里
        # 不能出现白名单外工具名」那个坑的代码版。
        try:
            # ⚠️ 别在这里 `from app import agents as agent_store`：本函数
            # （_run_turn）从头到尾用的是**模块级**的那个 agent_store，
            # 函数内任何一处局部 import 都会让 Python 把整段的
            # agent_store 判成局部变量，996/1023 行就 UnboundLocalError
            # （2026-11-11 实测：视觉判定和私有渠道每轮都静默失败）。
            if agent_store.allows_tool(QQ_AGENT_ID, "send_sticker"):
                from app import stickers
                menu = stickers.catalog(QQ_AGENT_ID)
                if menu:
                    extra_context = (extra_context + "\n\n" + menu
                                     if extra_context else menu)
        except Exception:
            log.exception("表情包清单注入失败 %s", self.session_key)

        # 「我用了多少 token / 私人余额还剩多少」——命中关键词**直答**，
        # 不走大模型（2026-10-05 用户要求）。理由：这类问题模型常乱答（把生图
        # 额度、渠道额度、命中率混着编），且每天可能问很多遍，直答既准确又省
        # 一次调用。只在私聊生效（群聊是多人线，归不到某个人）。
        # 放在这里 = 图片/引用都已解析完、extra_context 也已拼好，正好是
        # 「马上要调模型」的前一刻；命中就直接回、return，不落任何会话历史
        # （账单问答没往对话里塞的价值，还省 token）。
        if self.target == "private" and not image_urls and text \
                and len(batch) == 1:
            try:
                from app import usage_query
                if usage_query.looks_like_usage_query(text):
                    reply_text, _ok = usage_query.build_reply(
                        run_agent, self.target_id)
                    if reply_text:
                        try:
                            qq_api.send_private(self.target_id, reply_text)
                        except Exception:
                            log.exception("发用量直答失败 %s", self.session_key)
                        log.info("↩ %s 命中用量关键词，直答（绕过模型）：%r",
                                 self.session_key, text[:30])
                        return
            except Exception:
                # 直答挂了就照常走模型，绝不能让这条捷径把整轮对话带崩
                log.exception("用量关键词直答失败 %s", self.session_key)

        # 「提取提示词」——命中关键词**直答**，把那张图当初真正跑的提示词
        # 原文直接发出去，**完全不经过模型**（2026-10-07 用户要求）。
        # 理由同上面的用量直答：模型转述时会改写/加戏，直答给的是账本原文，
        # 一个字不差，还省一次调用。只在私聊生效。
        # ⚠️ 必须排在用量直答**之后但仍在调模型之前**；两者关键词不重叠
        # （「提示词/词条/prompt」vs「token/额度/余额」），不会互相抢。
        #
        # 判「这轮不是图片任务」用的是 **own_image_count**（本条消息自己带的图），
        # 而不是 image_urls —— 用户最常见的用法恰恰是**引用那张图**再打「提取
        # 提示词」，而引用里的图会被并进 image_urls（见上面 quote_images 那段）。
        # 若拿 image_urls 挡，最自然的用法反而被拦掉。自己带图（真的要图生图、
        # 或让模型看图）时才算图片任务，照常走模型。
        if (self.target == "private" and not own_image_count and text
                and len(batch) == 1):
            try:
                from app import prompt_query
                if prompt_query.looks_like_prompt_query(text):
                    # 引用的正文在上面已经并进 text 了（见 quote_blocks 那段），
                    # 所以编号常在 text 里直接能找到，不用再单独传引用。
                    reply_text, _ok = prompt_query.build_reply(
                        run_agent, self.target, self.target_id, text)
                    if reply_text:
                        try:
                            qq_api.send_private(self.target_id, reply_text)
                        except Exception:
                            log.exception("发提示词直答失败 %s", self.session_key)
                        log.info("↩ %s 命中提示词关键词，直答（绕过模型）：%r",
                                 self.session_key, text[:30])
                        return
            except Exception:
                log.exception("提示词关键词直答失败 %s", self.session_key)

        # 工具层靠线程本地变量知道「此刻在为哪个会话服务」，
        # send_qq_message 不带参数时就发回这里。引用图一并带上：图生图只认
        # 「对方引用的那张」，而模型在群里看不见图片地址、只报得出「第几张」，
        # 候选范围必须在这里圈死（见 comfy_src.resolve）。
        qq_api.bind_context(self.session_key, self.target, self.target_id,
                            quoted_images=quote_images)
        sent_by_tool = False
        reply_parts, images = [], []
        # 同一轮里模型有时会把上一段原样再生成一遍（工具结果回来后失了记性），
        # 堆进同一条消息就是复读。按归一化正文去重，只丢完全重复的段。
        seen_replies = set()

        try:
            for ev in run_agent_stream(text, history, agent_id=run_agent,
                                       image=data_urls or None,
                                       image_owners=image_owners or None,
                                       extra_context=extra_context or None,
                                       session_key=self.session_key,
                                       private_chain=private_chain or None):
                etype = ev.get("type")
                # 先落盘再处理（与 main.py 的契约一致）
                if etype in SESSION_EVENTS:
                    try:
                        save_history(history, run_agent, self.session_key)
                    except Exception:
                        log.exception("落盘失败 %s", self.session_key)
                if etype == "assistant":
                    piece = ev.get("content", "") or ""
                    norm = _norm_reply(piece)
                    if norm and norm in seen_replies:
                        log.info("丢弃同轮重复回复（%d 字）：%s",
                                 len(piece), norm[:40])
                    else:
                        if norm:
                            seen_replies.add(norm)
                        reply_parts.append(piece)
                elif etype == "tool_result":
                    if ev.get("name") == "send_qq_message":
                        sent_by_tool = True
                    elif ev.get("name") == "generate_image":
                        images.extend(
                            _IMAGE_PATH_RE.findall(str(ev.get("result") or "")))
        except Exception:
            log.exception("agent 循环异常 %s", self.session_key)
            reply_parts.append("（这边出了点问题，稍后再试）")
        finally:
            qq_api.clear_context()
            try:
                # reserve=尾部状态栏（含 extra_context）的估算：它不在 history
                # 里、每轮都进 prompt，不预留的话压缩后真实 prompt 会超预算
                # 一整条尾巴（实测群聊 ~2.5K token）。见 memory.trim_window。
                save_history(history, run_agent, self.session_key,
                             reserve=tail_tokens(history, extra_context,
                                                 session_key=self.session_key))
            except Exception:
                log.exception("收尾落盘失败 %s", self.session_key)

        # 同一轮的多段正文用换行分隔——空串直接拼会把「图在路上了」和
        # 「你要的图来了」黏成一行，群里看着像说错了话。
        reply = "\n".join(p for p in reply_parts if p.strip())
        self._deliver(sent_by_tool, reply, images, private_chain=private_chain)
        # 渠道额度/降级通知（2026-10-05）：私有渠道用尽切换时告知用户一句。
        # 放在 _deliver 之后——先让正常回复出去，通知再补一句，避免通知把
        # 正文挤到后面看起来像答非所问。只在私聊发（群聊没有私有渠道）。
        self._notify_channel_events(private_chain)

    def _notify_channel_events(self, private_chain=None):
        """把本轮 llm 层记下的「渠道耗尽/回落公共」事件发给用户（私聊）。

        用户 2026-10-05 明确要求的两句话：
          - 单条渠道：「该渠道额度 X 万 token 已耗尽，已切换到下一个渠道」
          - 全部耗尽：「所有渠道共 Y 万 token 耗尽，已切换到公共渠道」

        事件由 app.llm.record_event 记在线程本地（取走即清，见 take_events），
        本函数在轮次末尾统一取走并发送——同一件事不会被两轮重复播报。
        只对私聊生效：群聊是多人共用的线，且本就查不到用户私有渠道。
        发送失败绝不抛（通知是锦上添花，挂了不能影响主链路）。
        """
        if self.target != "private":
            return
        try:
            from app import llm as _llm
            events = _llm.take_events()
        except Exception:
            return
        if not events:
            return
        # 一轮里可能有「渠道 1 耗尽」+「全部耗尽」两条，按顺序拼成一整段，
        # 用换行分隔，用户一眼看清发生了什么。
        lines = []
        for ev in events:
            kind = ev.get("kind")
            if kind == "channel_exhausted":
                lines.append("你配置的渠道「%s」额度 %d 万 token 已耗尽，"
                             "已切换到下一个渠道。"
                             % (ev.get("label", "?"), ev.get("limit_wan", 0)))
            elif kind == "all_exhausted":
                lines.append("你配置的所有渠道共 %d 万 token 已达上限，"
                             "已切换到公共渠道（由我这边兜底，你照常聊即可）。"
                             % ev.get("total_wan", 0))
        if not lines:
            return
        try:
            qq_api.send_private(self.target_id, "\n".join(lines))
            log.info("← private %s 已发渠道耗尽通知 %d 条",
                     self.target_id, len(lines))
        except Exception as exc:
            if not _note_private_send_failure(self.target, self.target_id, exc):
                log.warning("发渠道耗尽通知失败 %s：%s", self.target_id, exc)

    def _send_text(self, reply):
        """发一段文字回复。**超长自动包成「聊天记录」转发卡片。**

        为什么要转卡片：写作类回复动辄几千字，按 `QQ_REPLY_MAX_CHARS`（700）
        切开会连发十几条，刷屏刷到没法看，中间还夹着「你发了 N 条消息」的
        系统提示。包成一张转发卡片，QQ 里只占一个气泡，点开才是全文。

        判据只看**长度**，不看内容类型——这样模型完全无感，不需要它自己
        判断「这次该不该用卡片」。阈值见 `QQ_FORWARD_THRESHOLD`，配 0 关闭。

        卡片发送**失败要退回连发**：卡片是锦上添花的显示效果，不能因为协议端
        某个版本不支持转发、就把整条回复吞掉。
        """
        threshold = QQ_FORWARD_THRESHOLD
        if threshold > 0 and len(reply) > threshold:
            try:
                n = qq_api.send_forward(self.target, self.target_id, reply)
                log.info("← %s %s 长文 %d 字已包成转发卡片（%d 段）",
                         self.target, self.target_id, len(reply), n)
                return
            except Exception:
                log.exception("转发卡片发送失败 %s，退回切分连发", self.session_key)
        send_text = (qq_api.send_group if self.target == "group"
                     else qq_api.send_private)
        send_text(self.target_id, reply)

    def _deliver(self, sent_by_tool, reply, images, private_chain=None):
        """把结果发回 QQ。图片过一遍 image_out（甩掉工作流元数据），格式看管理页开关。"""
        from app.agents import image_send_format
        spoke = False

        if not sent_by_tool and reply.strip():
            try:
                self._send_text(reply)
                spoke = True
            except Exception as exc:
                # 非好友拒收是可预期的策略限制，给一句人话；别的失败照旧留堆栈。
                if not _note_private_send_failure(self.target, self.target_id, exc):
                    log.exception("回发文字失败 %s", self.session_key)

        # 一轮里的多张图用同一个格式，别每张都去读一遍 settings（热路径）
        fmt = image_send_format(QQ_AGENT_ID, self.target, self.target_id)
        from app import image_audit
        blocked = 0
        for name in images:
            try:
                path = image_out.prepare_for_send(name, fmt)
                # 审核闸门：跟 image_jobs 那两个出口共用同一个函数。
                # 审的是 prepare_for_send 的产物，也就是真正要发出去的那份字节。
                if not image_audit.allow_send(path, QQ_AGENT_ID,
                                              self.target, self.target_id,
                                              private_chain=private_chain or None):
                    blocked += 1
                    continue
                qq_api.send_image(self.target, self.target_id, path)
                spoke = True
            except Exception as exc:
                if not _note_private_send_failure(self.target, self.target_id, exc):
                    log.exception("回发图片失败 %s", self.session_key)
        # 被拦的图也算「开过口」：审核模块已经回了一句提示到群里，
        # 冷却得重新计时，不然刚拦完就接着接话。
        if blocked:
            spoke = True

        # 只要它真的开了口，两件事跟着来（只对群聊）：
        # 1) 冷却重新计时——30 秒管的是这张嘴，被 @ 的回复也算说话，否则
        #    刚回完就接话，接出来的内容跟刚回的撞车；
        # 2) 发言进群聊缓存——背景里看不到自己刚说过什么，模型就会换个
        #    说法复读上一句（实测复读过）。
        if spoke and self.target == "group":
            interject.mark_spoke(QQ_AGENT_ID, self.target_id)
            recent.remember(QQ_AGENT_ID, self.target_id, QQ_BOT_NAME, reply)


# ─── 适配层主体 ──────────────────────────────────────

class QQBot:
    def __init__(self):
        self.runners = {}
        self.sem = None

    def _runner_for(self, session_key, target, target_id):
        runner = self.runners.get(session_key)
        if runner is None:
            runner = SessionRunner(self, session_key, target, target_id)
            self.runners[session_key] = runner
        return runner

    def _dispatch(self, raw):
        """处理一条 WS 事件。消息事件照常派发；掉线通知单独接一下。"""
        try:
            ev = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(ev, dict):
            return
        # NapCat 被踢时会推 bot_offline notice，正文里就是掉线原因（tag=tipsTitle、
        # message=tipsDesc）。从前这里一律按「非 message 就丢」处理，等于对掉线
        # 零感知；现在至少把原因留下来，交给掉线通知（app/notify.py）带出去。
        if (ev.get("post_type") == "notice"
                and ev.get("notice_type") == "bot_offline"):
            log.warning("协议端掉线：tag=%s msg=%s",
                        ev.get("tag"), ev.get("message"))
            notify.note_offline_reason(ev.get("tag"), ev.get("message"))
            return
        if ev.get("post_type") != "message":
            return

        mtype = ev.get("message_type")
        if mtype == "group":
            target, target_id = "group", str(ev.get("group_id", ""))
        elif mtype == "private":
            target, target_id = "private", str(ev.get("user_id", ""))
            # 群临时会话（OneBot 里是 private + sub_type=group，带 group_id）：
            # 这是**非好友唯一能收到回复的通道**，得记住对方是从哪个群找过来的，
            # 回复被「非好友」拒了才好带着 group_id 重发（见 qq_api._call_private）。
            # 好友私聊不带 group_id，这里是空操作。
            if ev.get("group_id"):
                qq_api.note_temp_session(target_id, ev.get("group_id"))
                log.info("私聊来自群临时会话：%s（群 %s）", target_id,
                         ev.get("group_id"))
        else:
            return
        # 静默告警的心跳：收到的消息（含 NapCat 上报的自己发言 = 发送）都算
        # 活动。恢复活动会重置「疑似冻结」告警，见 app/notify.py。
        notify.note_activity()
        if not target_id or target_id == "0":
            return

        text, at_me, image_urls = _parse_segments(ev)
        quotes = _extract_quotes(ev)
        self_id = str(ev.get("self_id", ""))
        user_id = str(ev.get("user_id", ""))
        sender = ((ev.get("sender") or {}).get("card")
                  or (ev.get("sender") or {}).get("nickname") or "")

        # 私聊昵称：消息事件里 sender.card/nickname 是免费的，非好友也能拿到。
        # 比 get_friend_list 兜底更靠谱（朋友列表只覆盖好友），所以这是主入口。
        # 缓存持久化到 state/qq_names.json，重启不丢（见 app/qq_names.py）。
        if target == "private" and sender:
            from app import qq_names
            qq_names.note_private(target_id, sender)

        # 群消息**一律**先记进「最近群聊」缓存，不管回不回、也不管是不是自己
        # 发的。原先不 @ 机器人的消息在这里就直接丢了，模型每轮只看得到「有人
        # 问了它一句」，所以只能一问一答。记在判定之前是有意的——要回的那条
        # 同样是群聊的一部分（它另外还会作为正文进会话历史）。
        if target == "group" and (text or image_urls):
            recent.remember(QQ_AGENT_ID, target_id, sender or user_id,
                            text or "[图片]", user_id,
                            image=(image_urls[0] if image_urls else ""))

        # 自己发的消息也会被上报（reportSelfMessage），要跳过，否则会自问自答。
        # 放在记缓存之前会把「自己说过的话」从上下文里挖掉，所以放它后面。
        if self_id and user_id == self_id:
            return

        # ── 群聊「硬禁言」（2026-10-05 用户需求）──
        # 管理员手动禁言的群，AI **一句都不说**：@ 它不回、命中关键词不回、
        # 也不主动接话。放在 _should_reply 之前 = 连「主动接话」的入队机会都
        # 没有；放在最靠前 = 最省——不调模型、不发消息、不落历史。
        # 与「违规累计禁言」不同：后者是自动触发的限时禁言，期间被 @ 还会回
        # 一句解封时间；这里是彻底的静默。
        if target == "group":
            try:
                if agent_store.group_silent(QQ_AGENT_ID, target_id):
                    log.debug("群 %s 被硬禁言，整条忽略", target_id)
                    return
            except Exception:
                # 判定挂了不能把群聊带崩，按「不禁言」处理（放行）
                log.exception("硬禁言判定失败 %s", target_id)

        ok, reason = _should_reply(ev, target, target_id, text, at_me,
                                   bool(image_urls), bool(quotes))
        if not ok:
            # 只有「没被 @、也没命中触发词」这一类才交给主动接话——它意味着
            # 「这条不是冲机器人来的，但也许能搭个话」。@ 了却什么都没发、
            # 在黑名单、群不在白名单这些照旧丢掉：前者说明对方还没说完或按错
            # 了，让机器人凭空开口很奇怪；后两者是用户明确划的界。
            #
            # 判断不放这儿——_dispatch 跑在 WS 消息循环上，而这里要调模型，
            # 会把所有群一起卡住。所以照常入队，由 worker 线程在解抖窗口之后
            # 决定要不要开口（见 SessionRunner._run_turn）。
            if reason == REASON_NO_MENTION and interject.enabled():
                self._runner_for(
                    _session_key(target, target_id), target, target_id
                ).submit(text, sender, image_urls, quotes, tentative=True)
            else:
                log.debug("跳过 %s %s：%s", target, target_id, reason)
            return

        # ── 私聊额度用尽后的硬静默（2026-10-04）──
        # 过了白名单等基本判定之后，先看额度是不是满了。满了就整条不回，
        # 只在今天第一次时由系统回一句固定话（不经模型）。
        if target == "private":
            allow, notice = _private_quota_hardstop(user_id)
            if not allow:
                if notice:
                    try:
                        qq_api.send_private(target_id, notice)
                        log.info("← private %s 额度耗尽，已发固定话",
                                 target_id)
                    except Exception as exc:
                        if not _note_private_send_failure(
                                target, target_id, exc):
                            log.warning("发额度耗尽提示失败 %s：%s",
                                        target_id, exc)
                else:
                    log.info("← private %s 额度耗尽，静默不回", target_id)
                return

        # ── 群聊违规禁言闸（2026-10-04）──
        # 禁言期间：@ 它 / 命中关键词 → 回一句「禁言中，X点X分解封」；
        # 否则静默。都不进模型（省钱，也避免它在禁言期乱说话）。
        if target == "group":
            allow, notice = _group_mute_gate(target_id, at_me, text)
            if not allow:
                if notice:
                    try:
                        qq_api.send_group(target_id, notice)
                        log.info("← group %s 禁言中，已回解封时间",
                                 target_id)
                    except Exception as exc:
                        log.warning("发禁言提示失败 %s：%s", target_id, exc)
                else:
                    log.info("← group %s 禁言中，静默", target_id)
                return

        session_key = _session_key(target, target_id)

        # 群里要带上说话人，否则模型不知道是谁在问；私聊不用。
        # 没有文字时不加——「引用一条 + 不写字」的正文本来就是空的，硬拼
        # 出一个「张三：」只会让模型看到一行没有内容的归属标记。
        if target == "group" and sender and text:
            text = sender + "：" + text

        extra = ""
        if image_urls:
            extra += " +%d 张图" % len(image_urls)
        if quotes:
            extra += " +%d 条引用" % len(quotes)
        log.info("← %s %s（%s）: %s%s", target, target_id, reason,
                 text[:60].replace("\n", " "), extra)
        self._runner_for(session_key, target, target_id).submit(
            text, sender, image_urls, quotes)

    async def _probe(self):
        """启动时探一下协议端在不在，不在就只警告、照常去连 WS。"""
        try:
            uid, nick = await asyncio.to_thread(qq_api.check_alive)
            log.info("协议端在线：%s（%s）", nick, uid)
        except Exception as e:
            log.warning("协议端探活失败：%s", e)

    async def run(self):
        self.sem = asyncio.Semaphore(QQ_MAX_CONCURRENCY)
        log.info("QQ 接入启动：agent=%s，事件源=%s", QQ_AGENT_ID, QQ_WS_URL)
        await self._probe()
        # 掉线通知：盯 NapCat 的 qrcode.png，机器人要人工扫码时把二维码推到手机。
        # 放在 _probe 之后 —— 它启动时会先探一次活，判断「是不是已经卡在待扫码」。
        notify.start_watcher()
        # 状态后台的心跳源：把本进程的内存状态（谁在排队 / 生图队列 / NapCat）
        # 落成 JSON，Flask 那个进程读它。文件停更 = 本进程卡死，后台会标红。
        qq_status.start(self)

        kwargs = {"proxy": None} if _WS_SUPPORTS_NO_PROXY else {}
        if QQ_TOKEN:
            kwargs["additional_headers"] = {"Authorization": "Bearer " + QQ_TOKEN}

        # 两层重连各管一件事，缺一不可：
        #   - 内层 async for 管「连上之后断开」，它自带指数退避重连；
        #   - 外层 while 管「第一次就没连上」—— 这种失败会让 connect 直接
        #     抛异常冒泡出去，内置重连根本轮不到，进程会当场退出。NapCat
        #     还没扫码登录时正是这种情况。
        delay = _RECONNECT_MIN
        while True:
            try:
                async for ws in ws_connect(QQ_WS_URL, **kwargs):
                    log.info("已连接 %s", QQ_WS_URL)
                    delay = _RECONNECT_MIN    # 连上了就把退避重置回去
                    try:
                        async for raw in ws:
                            self._dispatch(raw)
                    except Exception as e:
                        log.warning("连接断开：%s", e)
                log.warning("连接已结束，%d 秒后重连", delay)
            except Exception as e:
                log.warning("连接失败：%s，%d 秒后重试", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RECONNECT_MAX)


_SINGLETON_HANDLE = None


def _acquire_single_instance():
    """抢占单实例锁；已有实例在跑时返回 False。

    两个适配层同时连着 NapCat 的 WS 时，同一条 QQ 消息会被两个进程各处理
    一遍 —— 同一个会话里回两遍，而且两份上下文会互相覆盖。Windows 的文件
    锁随进程结束（包括被强杀）由内核自动释放，所以不用担心残留锁文件。

    拿不到锁文件本身（如目录只读）时不拦启动，只记一条警告。
    """
    global _SINGLETON_HANDLE
    if msvcrt is None:
        return True
    path = os.path.join(BASE_DIR, ".qq_bot.lock")
    try:
        handle = open(path, "a+b")
    except OSError as e:
        log.warning("无法创建锁文件 %s（%s），跳过单实例检查", path, e)
        return True
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return False
    _SINGLETON_HANDLE = handle          # 持有引用，避免被 GC 提前关掉
    return True


def main():
    # 控制台 + logs/qq_bot.log（轮转）。模型调用（[llm]）和降级（[chain]）现在
    # 都走 logging，所以窗口滚动 / 重定向都吃不掉它们。
    logsetup.setup("qq_bot")
    if not QQ_AGENT_ID:
        log.error("QQ_AGENT_ID 为空，先配好 .env 再启动")
        return
    if not _acquire_single_instance():
        log.error("已有 QQ 适配层在运行，本次退出。"
                  "要重启请重新运行 启动QQ机器人.bat"
                  "（它会先结束旧进程），或使用 一键启动全部.bat 重启整套。")
        return
    try:
        from app import lan_ws_server
        lan_ws_server.start_from_env()
    except Exception:
        log.exception("3060 局域网 WS 服务启动失败（不影响 QQ 跑图）")
    try:
        asyncio.run(QQBot().run())
    except KeyboardInterrupt:
        log.info("已停止")


if __name__ == "__main__":
    main()
