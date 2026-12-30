"""
QQ 接入适配层（SnowLuma / OneBot 11）

独立进程运行：

    python -m app.qq_bot

不并进 app/main.py 的理由：QQ 掉线重连、协议端重启、扫码失效这些事不该
影响网页端；反过来改网页端代码要重启，也不该把 QQ 连接一起断掉。两边共享
同一套 app.* 代码，只是进程分开。

链路：

    QQ → SnowLuma(:3001 WS 推事件) → 本模块 → run_agent_stream
                                          → SnowLuma(:3000 HTTP) → QQ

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
import threading
import time

try:
    import msvcrt                      # Windows 文件锁，用于单实例保护
except ImportError:                    # 非 Windows 平台改用 fcntl.flock
    msvcrt = None

try:
    import fcntl                       # Linux / macOS 文件锁
except ImportError:
    fcntl = None

from app.features.qq import status as qq_status
from app.features.qq import notify
from app.features.persona import galgame
from app.core import logsetup
from app.features.chat import longterm
from app.features.chat import interject, recent
from app.features.qq import stickers
from app.features.chat import confirm_gate
from app.features.image import lora_bot
from app.core import usage
from app.features.qq import play_bot, solo_bot, trigger
from app.features.image import direct_gen
from app.features.comic import moss_bot
from app.features.qq import api as qq_api
from app.features.qq.message_parse import (
    _cq_arg, _file_name, _is_image_file, _file_ref,
    _resolve_file_ref, _parse_segments, _extract_quotes,
    _quote_body, _resolve_quote,
)
from app.features.image import jobs as image_jobs
from app.features.persona import service as persona
from app.features.card import bot as card_bot
from app.features.image import log as image_log
from app.features.image import out as image_out
from app.features.chat.agent import run_agent_stream, tail_tokens
from app.features.chat.agent_prompt import build_stable_prompt
from app.config import (
    BASE_DIR, QQ_AGENT_ID, QQ_AGENT_MODE_ID, QQ_BOT_NAME, QQ_BLACKLIST_USERS,
    QQ_CONTEXT_MAX_CHARS, QQ_CONTEXT_MESSAGES,
    QQ_DEBOUNCE_SECONDS, QQ_GROUP_AT_ONLY, QQ_GROUP_KEYWORDS,
    QQ_LONG_REPLY_CARD_CHARS, QQ_LONGTERM_MEMORY, QQ_MAX_CONCURRENCY,
    QQ_MEMORY_INJECT_LIMIT, QQ_MEMORY_INJECT_MAX_CHARS,
    QQ_PENDING_MAX_CHARS, QQ_PENDING_MAX_ITEMS,
    QQ_PRIVATE_ENABLE, QQ_QUOTE_MAX_CHARS, QQ_TOKEN, QQ_TURN_TIMEOUT,
    QQ_WHITELIST_GROUPS, QQ_WHITELIST_USERS, QQ_WS_URL,
)
from app.features.chat.memory import (QQ_BOT_TURNS, load_history,
                                      save_history, strip_noise)

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:          # 旧版 websockets 的兼容路径
    from websockets import connect as ws_connect

log = logging.getLogger("qq_bot")

# 首次连接失败后的重试间隔（秒），指数退避到上限。SnowLuma 启动后需要先扫码
# 登录，3001 要等登录成功才监听，所以适配层刚起来时连不上属于常态。
_RECONNECT_MIN = 5
_RECONNECT_MAX = 60

# galgame 模式已关闭（2026-11-04 用户要求）：`gal 开局` 这类关键词不再触发，
# 已经在游戏里的会话下一句话就回落到原来的生图机器人链路。改回 True 即恢复，
# 进度存档（state/galgame_saves）不删，只是不再认它的命令。
GAL_ENABLED = False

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

# 整轮一个字都没说时的兜底回复（2026-11-15 用户要求：「大大怪必须有回应，
# 不然我觉得出 bug 了怎么不回复」）。
# 触发场景：主模型连续返回 200 空正文，`agent.py` 的 `[llm-empty]` 原地重试
# 预算用尽后 break，这一轮没有任何正文 → `_deliver` 见 reply 为空就什么都不发，
# 群里「@ 了却不理」跟死机在用户眼里一模一样。
# 语气跟人设一致：一句话、口语、不解释为什么。
_EMPTY_TURN_REPLY = "刚才走神了，再说一遍？"


def _needs_empty_fallback(reply, sent_by_tool, receipt_spoke, images, voluntary):
    """整轮一个字都没说、也没做过任何事 → 该补一句兜底回复。

    只补**确实没开过口**的轮：
      sent_by_tool   模型自己调 send_qq_message 发过话
      receipt_spoke  后台已经把生图回执直发进会话
      images         本轮有图要发（图本身就是回应）
      voluntary      这轮本来就是它自己跳出来接话，没回是正常
    其余一律放行——「@ 了你却一个字都不说」才是要救的那个场景。
    """
    return (not (reply or "").strip()
            and not sent_by_tool and not receipt_spoke
            and not images and not voluntary)


def _norm_reply(text):
    """回复正文的归一化形式，用于同轮去重：只抹平空白差异，不改字。"""
    return " ".join((text or "").split())


# ─── 会话线的 system 头 ──────────────────────────────

def _session_prompt_extra(session_key):
    """该会话线在 settings.json 里的自定义提示词（管理页按会话编辑）。

    键 session_prompts = {"group_<群号>": "...", "private_<QQ号>": "..."}；
    没配或空串 = 用默认人设，不打折。
    """
    from app.core.agents import load_settings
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
    from app.core import agents
    from app.core import agents as agent_store
    try:
        m = (agent_store.load_settings(QQ_AGENT_ID)
             .get("session_prompt_agents") or {})
    except Exception:
        return ""
    aid = str(m.get(session_key) or "").strip() if isinstance(m, dict) else ""
    if aid and aid != QQ_AGENT_ID and agent_store.safe_agent_id(aid):
        return aid
    # 私聊 Agent 模式：白名单/赞助资格 + 本人发过 /agent 才走独立助手；
    # 默认是 API 模式（见 app/features/image/agent_mode.py）。
    if session_key.startswith("private_"):
        uid = session_key.split("_", 1)[1]
        try:
            from app.features.image import agent_mode
            if (agent_store.is_private_agent_user(QQ_AGENT_ID, uid)
                    and agent_mode.active(uid)):
                return QQ_AGENT_MODE_ID
        except Exception:
            pass
    return ""


def _history_hard_turns(run_agent, session_key):
    """私聊 Agent 模式不按 6 轮硬裁，走 30K token 预算 + 缓存感知压缩。"""
    if run_agent == QQ_AGENT_MODE_ID and session_key.startswith("private_"):
        return 0
    return QQ_BOT_TURNS


def _session_system_prompt(session_key):
    """该会话线的**人设覆盖**（settings.json 的 session_system_prompts）。

    非空 = 顶替 agents/<id>/prompt.md 那一层，其余各段（工具调用协议、工具列表、
    安全规则、行为规则、Skill 目录、环境说明、稳定参考块）照常动态拼装。
    想给某个群 / 私聊单独改人设就走这里。别整份替换——那会把工具目录和
    Skill 目录写成快照，之后加工具加技能就全对不上了。
    """
    from app.core.agents import load_settings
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


def _session_env_note(session_key, borrowed=False):
    """生成当前会话环境的系统级说明，让模型一开始就知道自己处在私聊还是群聊、对面是谁。

    之前 agents/qq/prompt.md 写死「在 QQ 群里」，导致私聊也被当成群聊、bot 一直按
    群友人设在演。这里按 session_key 解析出 target/target_id 动态生成，不靠模型自猜。

    borrowed=True（这条会话线被别的 agent 接管）时只报**事实**，不加人格指令。
    原先那段「你是其中一个群友——不是客服、不是公众号、别当主持」是写给 QQ 生图
    机器人的行为约束；套到被借的通用助手头上，等于强行把它从「私人助理」掰成
    「群友」，是群内借用和网页端表现不一致的原因之一（2026-10-20）。

    ⚠️ **这里绝不能出现群名/昵称**（2026-10-03 撤掉）。这段文字被钉进 system 头，
    也就是**前缀缓存的最前面**；而昵称来自 `qq_names` 这个**会变的**缓存
    （`state/qq_names.json` 被测试覆写过一次、重启后要等 `refresh_lists` 才填上、
    群主改名也会变），于是「有昵称」和「没昵称」两种头来回翻转——每翻一次，
    这条会话的整段前缀缓存作废，下一轮按全价重读 24K token。
    实测就是这么翻的：31 条会话的落盘头与现算头**全部**对不上，diff 出来正是
    `…（昵称 233）进行私聊` → `…2509355624进行私聊`。
    模型想知道对面叫什么，从对话正文里看得到（群消息自带昵称前缀），
    这里只需要「私聊还是群聊 + 对象 id」这两件稳定事实。
    """
    target, _, target_id = session_key.partition("_")
    if target == "group":
        if borrowed:
            return ("【当前环境】你正处在 QQ 群聊（群号 %s）里，回复会直接发到群里，"
                    "群里有多个真人、所有人都看得到你说的话。" % target_id)
        return ("【当前环境】你正处在**群聊**里（群号 %s）。群里有多个真人，你是其中一个"
                "群友——不是客服、不是公众号、别点名所有人、别当主持，按群友的方式接话。"
                "⚠️ 这个群**不画连续漫画**（silver 漫画一次十张会把群刷屏）："
                "有人要漫画就说明群里只能画单张、多格剧情请私聊，别去调"
                " generate_comic。"
                % target_id)
    # private（以及其它未知情况按私聊处理，最保守）
    if borrowed:
        return ("【当前环境】你正和 QQ %s 进行私聊（一对一），回复会直接发给对方。"
                % target_id)
    return ("【当前环境】你正和对方 QQ %s 进行**私聊**（一对一，没有群友在旁边）。"
            "私聊里你可以给这个人单独存记忆、存生图预设（memory_*/preset_* 工具），"
            "这些只属于他一个人——别当成群聊，也绝不要把 A 的东西用在 B 身上。"
            % target_id)


def _stable_blocks(session_key, aid=QQ_AGENT_ID):
    """会钉进系统头的「稳定参考块」：表情包清单 + 长期记忆（群聊才有）。

    这两块的内容在会话内基本不变（表情包库存已满、不再收藏；长期记忆一天
    也就写几次），所以放进系统头 = 历史之前 = 前缀缓存里，只付一次钱。
    它们原先挂在 extra_context（消息数组末尾、每轮都变）里，等于每轮全价
    重付——2026-09-29 实测这两块占尾巴 ~1160 tokens。

    ⚠️ 必须逐字节稳定：每次调用输出不一样的话，系统头会每轮重写，反而把
    整段前缀缓存打没。改动前先确认确定性（catalog 按索引行号、记忆按时间序）。
    """
    parts = []
    # 表情包清单只在 send_sticker 还在白名单时注入：纯生图 agent 用不到它，
    # 882 字钉在头里纯属死重（2026-10-04 白名单砍到 4 个生图工具后补的判据）。
    # 只在 QQ 自己的头像限内注入：表情包库是 QQ 机器人的库存，被借的 agent
    # 没有这一套，塞清单等于给它一份并不存在的素材目录。
    from app.core.agents import allows_tool
    menu = (stickers.catalog(aid)
            if (aid == QQ_AGENT_ID
                and allows_tool(aid, "send_sticker")) else "")
    if menu:
        parts.append(menu)
    if session_key.startswith("group_") and QQ_LONGTERM_MEMORY:
        # 记忆按**当前生效的 agent** 读（2026-10-20）。压缩历史时
        # `_digest_turns_async(run_agent, ...)` 写的是被借 agent 自己的
        # `memory/group_<号>.jsonl`，读取端原先却写死 QQ_AGENT_ID——借用线
        # 的记忆只写不读，是死数据。改成同源读写后，被借的助手在群里
        # 能接上自己上次压缩出来的记忆。
        mem = longterm.format_memories(aid,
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
    # 借用线只要事实（在群里 / 在私聊、回复发到哪），不要 QQ 机器人那段
    # 「你是群友不是客服」的人格指令——那会把被借的助手掰回群友腔。
    borrowed = aid != QQ_AGENT_ID
    stable = stable + "\n\n" + _session_env_note(session_key, borrowed=borrowed)
    # 稳定参考块同样钉在系统头里：内容与原先一字不差，只是从「每轮必 miss
    # 的尾巴」挪到了「历史之前的前缀缓存」。
    # 2026-10-20：借用线也注入，但按**被借 agent** 读自己的记忆（表情包仍只给
    # QQ 自己的库存）。原先整块跳过 → 压缩时写进 main 目录的记忆永远读不回来。
    blocks = _stable_blocks(session_key, aid)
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
                 aid, session_key,
                 hard_turns=_history_hard_turns(aid, session_key))


def _sync_session_head(session_key, aid):
    """人设/配置/附加词变了就把首条 system 换成最新内容。

    内容没变一个字节都不动，保住这条会话的前缀缓存。返回是否替换了。

    ⚠️ 这里换一次头，这条会话的**整段前缀缓存就作废**（system 是第一条消息，
    前缀缓存只认「从头开始逐字节相同的最长前缀」，头一变后面全废）。
    所以这行日志必须留着：换头是**静默**发生的（人设改了、长期记忆写了、
    表情包清单变了都会触发），不打日志就没法知道「这条会话为什么突然全价」。
    2026-10-03 实测：改一次 prompt.md → 31 条会话的头全部漂移，每条下次
    来消息各全价重读一遍约 22K 字（≈15K token）。**改人设前先攒着一起改。**
    """
    from app.features.chat.memory import peek_system
    head, aid = _session_head(session_key, aid)
    if peek_system(aid, session_key) == head:
        return False
    keep = [m for m in load_history(aid, session_key)
            if m.get("role") != "system"]
    save_history([{"role": "system", "content": head}] + keep,
                 aid, session_key,
                 hard_turns=_history_hard_turns(aid, session_key))
    log.info("[head] %s 的 system 头已重写（%d 字）→ 这条会话前缀缓存作废，"
             "下一轮按全价重读", session_key, len(head))
    return True


# ─── 账本事实注入（2026-10-26 用户拍板）─────────────────────────
#
# 引用一条带编号的回执时，被引正文里只有 `HT-xxx · 分辨率 · 渠道 · seed`
# 这一行，**没有提示词本体**。切 API 直读之后模型只能看到画面，于是它想
# 复刻就照着画面重新编一串词——看着像，但细节全变、seed 也对不上。
#
# 事实本来就在 `state/image_log.jsonl`（编号 → 当初真实用过的词），以前只能
# 靠模型自己想起来调 `recall_image`。现在直接附在本轮请求里：**给事实，
# 不替它决策**（铁律：代码只做检测，判断权归 AI）——这里只陈述「那张图当初
# 是什么」，说不说、怎么用全由模型判。
#
# 走 `extra_context` 通道（和生图回执同一条）：每轮现取现用、出流即弃、
# **不写回 history**。写回去的话，一段 800 字的原词会跟着会话活到被压缩，
# 旧账本和新需求混在一起，比不给更乱。
_LEDGER_PROMPT_LIMIT = 800   # 单条原词最多展示多少字（超了给指路）
_LEDGER_MAX_ITEMS = 3        # 一轮最多附几张（引用多张时按出现顺序取前几张）


def _ledger_note(blocks, limit=None, max_items=None):
    """把引用正文里出现的 HT 编号换成「账本事实」段；没编号/查不到返回空串。

    引用别人的图、或账本被清过时自然返回空——那种情况看图才是唯一依据，
    不该编一段假的原词出来。
    """
    limit = _LEDGER_PROMPT_LIMIT if limit is None else limit
    max_items = _LEDGER_MAX_ITEMS if max_items is None else max_items
    tags = []
    for block in (blocks or []):
        try:
            found = image_log.find_tags(block)
        except Exception:
            log.exception("[账本] 编号解析失败")
            continue
        for tag in found:
            if tag not in tags:
                tags.append(tag)
    if not tags:
        return ""
    lines = []
    for tag in tags[:max_items]:
        try:
            row = image_log.lookup(tag) or {}
        except Exception:
            log.exception("[账本] 查询失败 %s", tag)
            continue
        prompt = (row.get("prompt") or "").strip()
        if not prompt:
            continue
        head = "- %s" % tag
        skill = (row.get("skill") or "").strip()
        if skill:
            head += " ｜ 渠道 %s" % skill
        seed = str(row.get("seed") or "").strip()
        if seed:
            head += " ｜ seed %s" % seed
        if len(prompt) > limit:
            prompt = (prompt[:limit]
                      + "……（原词过长已截断，要全文调 recall_image）")
        lines.append(head + "\n  原词：" + prompt)
    if not lines:
        return ""
    return ("[账本] 被引这张图当初真实用过的提示词（编号查到的，比看图重编准；"
            "要复刻或改这张就以它为准）：\n" + "\n".join(lines))


_LAST_PROMPT_LIMIT = 6000


def _last_image_note(target, target_id, limit=None):
    """把本会话上一张成功出图的真实原词附给私聊 Agent。

    1379675234（2026-12-24）：用户只说「夕阳更明显，只改光线，其他不要动」，
    历史被压缩后模型手里没有原词，于是按摘要重写了一整段，服装/姿势/构图全漂。
    每轮现取现用（走 extra_context，不写回 history），要求局部修改时以它为
    底稿，只动用户点名的那一处，其余逐字保留。
    """
    limit = _LAST_PROMPT_LIMIT if limit is None else limit
    try:
        row = image_log.latest_for(target, target_id) or {}
    except Exception:
        log.exception("[上一张原词] 查询失败 %s/%s", target, target_id)
        return ""
    prompt = (row.get("prompt") or "").strip()
    if not prompt:
        return ""
    tag = (row.get("tag") or "").strip()
    skill = (row.get("skill") or "").strip()
    seed = str(row.get("seed") or "").strip()
    head = ["[上一张图的真实原词]",
            "这是本会话上一张成功出图的真实提示词（不是摘要）。"]
    meta = []
    if tag:
        meta.append("图号 " + tag)
    if skill:
        meta.append("渠道 " + skill)
    if seed:
        meta.append("seed " + seed)
    if meta:
        head.append("｜".join(meta))
    if len(prompt) > limit:
        prompt = (prompt[:limit]
                  + "……（原词过长已截断，要全文调 recall_image）")
    head.append("原词：" + prompt)
    head.append(
        "如果本轮只是在这张图上改局部（光线 / 表情 / 服装 / 一个物件 / 一个姿势等），"
        "必须以上面这段原词为底稿：只替换或增删用户这次明确提到的那一处，其余词逐字保留；"
        "不要凭记忆或摘要重写整段，不要改用户没提到的服装、构图、背景、姿势、画风。"
        "如果本轮是全新画面需求，忽略这段。")
    return "\n".join(head)


def _session_key(target, target_id):
    return "%s_%s" % (target, target_id)


# 行首署名（「233：」「昵称：[图片]」），判定纯图时要先剥掉它，否则「谁发的」
# 会被当成内容。
_SIGNATURE_RE = re.compile(r"(?m)^[^\s：:]{1,32}[：:]")


def _is_bare_image(text):
    """这条消息除了图什么都没有（署名、`[图片]` 占位、`（发了N张图）` 都不算内容）。"""
    s = re.sub(r"（发了\d+张图）", "", text or "")
    s = _SIGNATURE_RE.sub("", s)
    s = s.replace("[图片]", "")
    return not s.strip(" ：:\n\t\r")


# _should_reply 拒绝的原因之一，单独提出来是因为 _dispatch 要按它分流：
# 只有「没被 @、也没命中触发词」这一类才值得再问一句「那我要不要主动接
# 一句」——它意味着「这条不是冲机器人来的，但也许可以搭个话」。别的拒绝
# 理由（黑名单、群不在白名单、@ 了却什么都没发）都该照旧丢掉。
REASON_NO_MENTION = "未 @ 且未命中关键词"

# 「自定义预设」= 查公开预设池（2026-10-30）。2026-10-30 二修改成**关键词
# 命中**，不再要求斜杠 + 整句（用户口径是「群友有时候会打错字」），正则与
# `app/direct_gen.py` 那两份保持一字不差。
# **2026-10-31 收紧**：不再「等同被 @」——回执本身把这个词印在群聊里，
# 谁复述一句就会被当成指令。现在要喊一声机器人（@ 或「大大怪」）才放行，
# 判据见 `app/trigger.py`。
_PRESET_CMD_RE = re.compile(r"自定义预设")

# 「预设网页」= 要群友页地址（2026-10-30）。二修同上，也是关键词命中；两条
# 同时出现时先认这条（给地址），所以判断顺序不能反。
# 门槛与上一条同步收紧（2026-10-31）：喊名字才给地址。
_PRESET_WEB_RE = re.compile(
    r"预设网页|画图网页|群友页|预设地址|群友网址")

# 「/画廊」= 要画廊地址（2026-11-01）。**必须带斜杠且顶在句首**——「画廊」
# 两个字在群聊里太常见，纯关键词命中等于每聊一次就甩一次链接。斜杠已经是
# 门槛，所以这条**不用再喊名字**。正则与
# `app/direct_gen.py` 那份保持一字不差。
_GALLERY_RE = re.compile(r"^\s*[\/／]\s*画廊")
# 「/换装」= 双图换装网页（2026-11-11），同 /画廊：斜杠即命令、群里免 @。
# 正则与 `app/direct_gen.py` 那份保持一字不差。回链接正文在 direct_gen._outfit_text。
_OUTFIT_RE = re.compile(r"^\s*[\/／]\s*换装")
# 「/漫画台」= 群友漫画工作台地址（2026-11-11），同 /画廊：斜杠即命令、群里
# 免 @。正则与 `app/direct_gen.py` 那份保持一字不差。正文在 _comic_studio_text。
_COMIC_STUDIO_RE = re.compile(r"^\s*[\/／]\s*漫画台")
# 「/工作台」= 新界面聊天页地址（2026-11-25），同 /画廊：斜杠即命令、群里
# 免 @。正则与 `app/direct_gen.py` 那份保持一字不差。
# 三个入口各指各的：画廊→作品墙、漫画台→群友版漫画台、工作台→/workspace/。
_WORKBENCH_RE = re.compile(r"^\s*[\/／]\s*工作台")
# 「/跑图台」= 随心配跑图页面地址，正则与 `direct_gen.py` 的 `_RUNBENCH_RE` 一致。
_RUNBENCH_RE = re.compile(r"^\s*[\/／]\s*跑图台")

# 「/管理页」= 5174 管理后台的公网地址（2026-11-16），**站主私聊专属**。
# 和上面几条链接指令不同：这条不进 direct_gen.decide()（那边没有发送者 QQ
# 号，做不了权限判断），而是在 _dispatch 拿到 user_id 之后就地处理。斜杠
# 即命令、零 LLM、不过私聊白名单闸；非站主和群聊一律静默不理——链接一旦
# 发到群里就是所有人可见，管理后台不能这么暴露。
_ADMIN_LINK_RE = re.compile(r"^\s*[\/／]\s*管理页")


def _maybe_admin_link(ev, text, user_id, target, target_id):
    """/管理页：站主私聊回管理页公网地址。命中并返回 True 表示这条已吞掉。

    权限判据复用 `config.GALLERY_OWNER_QQ`（.env 里配的站主 QQ），**不在这里
    写死账号**；该常量留空 = 管理功能整体关闭，宁可谁都拿不到也不猜。
    非站主 / 群聊命中了也是静默不理，连「有这个指令」都不暴露，所以返回
    True 后调用方直接 return。
    """
    if not _ADMIN_LINK_RE.match(text or ""):
        return False
    from app.config import GALLERY_OWNER_QQ
    if (target == "private" and GALLERY_OWNER_QQ
            and str(user_id) == str(GALLERY_OWNER_QQ)):
        # 管理页挂在群友网关 5175 的白名单反代上（不再单独开管理隧道），
        # 地址 = 群友隧道根路径 + /admin。
        from app.features.qq import friend_site
        url = friend_site.url()
        if url:
            body = "管理页（公网）：%s/admin" % url
        else:
            body = ("群友隧道还没起来：state/friend_url.txt 里没有地址，"
                    "先跑「启动群友隧道.bat」。")
        qq_api.send_private(
            target_id, body,
            reply_to=str(ev.get("message_id") or "") or None)
        log.info("站主 %s 私聊索取管理页地址：%s", user_id, url or "未启动")
    return True


_AGENT_MODE_CMD_RE = re.compile(r"^\s*[\/／]\s*(agent|api)\s*$", re.I)


def _maybe_private_agent_command(ev, text, user_id, target, target_id):
    """私聊斜杠命令：/agent 开启 Agent 模式，/api 切回 API 模式。

    只有白名单里的赞助用户能用 /agent（总开关关时谁都不能用）；其他人
    默认就是 API，回一句说明即可。命中返回 True，由调用方直接 return。
    """
    if target != "private":
        return False
    m = _AGENT_MODE_CMD_RE.match(text or "")
    if not m:
        return False
    want = m.group(1).lower() == "agent"
    reply_to = str(ev.get("message_id") or "") or None
    try:
        from app.core import agents as agent_store
        from app.features.image import agent_mode
        eligible = agent_store.is_private_agent_user(QQ_AGENT_ID, target_id)
        if want:
            if not eligible:
                body = ("Agent 模式目前只对赞助用户开放，你当前仍是 API 模式"
                        "（每张 5 积分）。")
            else:
                agent_mode.set_active(target_id, True)
                body = ("已开启 Agent 模式：每张图扣 7 积分（API 模式是 5 积分/张），"
                        "会更消耗积分。\n发 /api 可切回 API 模式。")
        else:
            agent_mode.set_active(target_id, False)
            if eligible:
                body = ("已切回 API 模式：每张图扣 5 积分。\n"
                        "发 /agent 可再开启 Agent 模式（每张 7 积分）。")
            else:
                body = "当前是 API 模式：每张图扣 5 积分。"
        qq_api.send_private(target_id, body, reply_to=reply_to)
    except Exception:
        log.exception("私聊 Agent 模式命令处理失败 %s", target_id)
    return True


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
    from app.core.agents import load_settings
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


def _at_only_groups():
    """本 agent 设成「只认 @」的群（settings.json 的 at_only_groups）。

    循环导入：`app.core.agents` 只在函数里取——跟本模块其它地方一个写法。
    读盘失败（设置文件坏了）返回空集而不是抛错：它在每轮消息的热路径上，
    宁可退回全局规则（关键词照旧生效），也不能让消息处理整个挂掉。
    """
    from app.core import agents
    from app.core import agents as agent_store
    try:
        return agent_store.at_only_groups(QQ_AGENT_ID)
    except Exception:
        return set()


def _groups_muted():
    """全局群聊静音（settings.json 的 groups_muted）。

    与 `at_only_groups` 正交：那只是「收窄到只认 @」，这个是**全都不回**
    ——群里连 @ 都不生效，私聊照常。用于把机器人当纯私人工具：群里的消息
    一律不接，私聊才理。存 true = 所有群静音；存一组群号 = 只静音这几个。
    读盘失败返回 False（不静音）——热路径上宁可多回一句也不能整条链路挂掉。
    """
    from app.core import agents
    from app.core import agents as agent_store
    try:
        return agent_store.groups_muted(QQ_AGENT_ID)
    except Exception:
        return False


def _should_reply(ev, target, target_id, text, at_me, has_image=False,
                  has_quote=False):
    """判定这条消息要不要回。返回 (bool, 原因)，原因只用于日志。

    has_image / has_quote 参与判定的理由：@ 了机器人却只发一张图、或者只
    引用一条消息不写字（"这句怎么回"），都是常见用法，以前只看 text 会把
    它们整个丢掉。注意「有内容」判据是 `text or has_image or has_quote`
    ——这些也算内容，但**不 @ 的群里仍然不看**，触发规则没放宽。

    **私聊例外（2026-10-07 用户拍板）**：私聊里「有内容」只认 text。单发
    一张图 / 只引用一条消息而不写字，**什么都不做**——图不进 AI 的眼（但
    进了会话历史），等用户接着发一条文本，那一轮再把邻近的图带上处理。
    原先 private 分支 `return (has_content, ...)` 会让一张裸图直接触发整轮，
    就是「用户话还没说完，AI 已经反推完图」那个 bug 的根。

    触发顺序：黑名单 → 群白名单 → **全局静音** → @ → 关键词 → 全量模式。被管理页设成
    「只认 @」的群会跳过关键词那一档（见 _at_only_groups）。
    """
    user_id = str(ev.get("user_id", ""))
    has_content = bool(text) or bool(has_image) or bool(has_quote)

    if user_id in QQ_BLACKLIST_USERS:
        return False, "在黑名单里"

    if target == "private":
        ok, why = _private_gate(user_id)
        if not ok:
            return False, why
        # 私聊只认文本：裸图 / 裸引用一律不回，交给下一轮带文本时一并处理。
        if not text:
            return False, "私聊无文本（裸图/裸引用，不看）"
        return True, "私聊"

    group_id = str(target_id)
    if QQ_WHITELIST_GROUPS and group_id not in QQ_WHITELIST_GROUPS:
        return False, "群不在白名单"

    # 全局静音：在 @ 之前挡，连 @ 都不回（私聊不受影响）。
    muted = _groups_muted()
    if muted is True or (muted and group_id in muted):
        return False, "群聊已静音"

    if at_me:
        # 纯图（连引用正文都没有）不回（2026-12-04 用户拍板）：没给需求就动手
        # 不合规范。私聊群聊同一口径，兜底那一段在 _run_turn 里。
        return (bool(text) or bool(has_quote), "被 @")
    # 「/画廊」同理：斜杠即命令，群里不用 @ 也不用喊名字（见上方常量注释）。
    if _GALLERY_RE.match(text):
        return True, "画廊指令（带斜杠）"
    # 「/换装」同理：斜杠即换装页命令，免 @（与 /画廊 同口径）。
    if _OUTFIT_RE.match(text):
        return True, "换装指令（带斜杠）"
    # 「/漫画台」同理：斜杠即漫画台地址命令，免 @（与 /画廊 同口径）。
    if _COMIC_STUDIO_RE.match(text):
        return True, "漫画台指令（带斜杠）"
    # 「/工作台」同理：斜杠即工作台地址命令，免 @（与 /画廊 同口径）。
    if _WORKBENCH_RE.match(text):
        return True, "工作台指令（带斜杠）"
    # 「#游客模式」（2026-11-06）：独立游客页地址。群里同样不用 @；谁发都给
    # ——链接本来就是拿去分享的（用户拍板）。判据见 app/solo_bot.py。
    if solo_bot.SOLO_RE.search(text):
        return True, "游客模式指令"
    # 「/角色库」（2026-11-06）：同样是斜杠即命令，不用 @。
    if lora_bot.ROLELIB_RE.search(text):
        return True, "角色库指令（带斜杠）"
    # 「/玩法」（2026-11-12）：生图渠道一览，斜杠即命令、不用 @（与 /角色库
    # 同口径：斜杠 + 两个字已经够独特，不会在闲聊里误撞）。
    if play_bot.PLAY_RE.search(text):
        return True, "玩法指令（带斜杠）"
    # 2026-10-31：预设网页 / 自定义预设这两条**不再无条件放行**，得先喊一声
    # 机器人（@ 或「大大怪」）。它们原本「关键词命中就免 @」，结果菜单和回执
    # 把这两个词印在群聊里，谁复述一句就把地址/名单甩出来。判据见 app/trigger.py。
    if trigger.called(text) and _PRESET_WEB_RE.search(text):
        return True, "预设网页指令（喊了名字）"
    if trigger.called(text) and _PRESET_CMD_RE.search(text):
        return True, "预设指令（喊了名字）"
    # 「只认 @」的群（管理页可逐群开）：关键词这条路直接掐掉，只有真 @ 才回。
    if group_id not in _at_only_groups():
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


def _ach_line(ach):
    """成就解锁的通知文案（2026-11-04）。

    单独一条气泡，不并进正文尾行：夹在状态行里会被当成「她又变了」划过去，
    成就得有个停顿。多解几个就一次列完，不刷屏。
    """
    items = [a for a in (ach or []) if isinstance(a, dict)]
    if not items:
        return ""
    head = "🏅 解锁成就" if len(items) == 1 else "🏅 解锁 %d 个成就" % len(items)
    rows = [head, ""]
    for a in items:
        rows.append("%s %s" % (a.get("icon") or "🏅", a.get("name") or "成就"))
    rows += ["", "发「成就」看全部。"]
    return "\n".join(rows)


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
    from app.features.qq import api as qq_api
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


# ─── 上一轮 message_id 账本（回退用，2026-11-05）──────────────────
#
# 2026-11-05 用户实测：重启适配层后，引用**重启前**那张聊天记录卡片发「回退」，
# 机器人只回「先引用我上一条回复」——账本原来只活在进程内存里，一重启就空，
# 而重启恰恰是改完代码第一件要做的事。
#
# 落盘到 `state/qq_last_turn.json`：{session_key: [message_id, ...]}。
# 账本很小（一轮几条 id），只在扮演轮结束/回退时写一次，不是每轮一次。
_LAST_TURN_LOCK = threading.Lock()


def _last_turn_file():
    """账本路径**现算**（不缓存）：测试会把 `qq_bot.BASE_DIR` 指到临时目录。"""
    return os.path.join(str(BASE_DIR), "state", "qq_last_turn.json")


def _load_last_turn(key):
    """读这条会话线上一轮发出的消息 id（文件不存在/坏了返回空表）。"""
    try:
        with open(_last_turn_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    ids = data.get(key) if isinstance(data, dict) else None
    return [str(x) for x in ids] if isinstance(ids, list) else []


def _save_last_turn(key, ids):
    """把账本落盘（空表 = 删掉这条，别留空壳）。"""
    path = _last_turn_file()
    with _LAST_TURN_LOCK:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        ids = [str(x) for x in (ids or []) if x]
        if ids:
            data[key] = ids
        else:
            data.pop(key, None)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            log.warning("回退账本落盘失败 %s", path, exc_info=True)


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
        # 静默窗口：默认 1.5 秒（群里连发三句算一条）。扮演态会把它换成
        # `persona.DEBOUNCE_SECONDS`（10 秒）——角色扮演是按句子聊的，
        # 1.5 秒会把「他说完一句、停两秒又补一句」切成两轮各回一遍，
        # 而两轮各出一张图。见 _dispatch 里设它的那一行。
        self.debounce = QQ_DEBOUNCE_SECONDS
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
        # 「回退」（2026-11-04）：上一条扮演回复真正发出去的 message_id 列表
        # （长回复分段、配图各算一条）。用户引用其中任意一条发「回退」，就
        # 把这批全撤回 + 历史回滚。`_turn_ids` 是本轮收集中间的容器（跑完
        # 移交 last_turn_ids），None = 当前不在扮演轮里。
        # 2026-11-05：账本落盘（`state/qq_last_turn.json`）——重启进程后
        # 引用上一轮卡片照样能退，否则每次改完代码重启就废一次。
        self.last_turn_ids = _load_last_turn(self.session_key)
        self._turn_ids = None

    def submit(self, text, sender_name="", images=None, quotes=None,
               tentative=False, at_me=False, reply_to="", sender_uin=None):
        """tentative=True 表示「这条没 @ 机器人、也没命中触发词」——它不是
        非回不可的消息，要不要开口得先问一次判断模型（见 _run_turn 开头）。
        at_me=True 表示这条是**真 @**（区别于关键词命中/全量模式）：直达管道
        的兜底行为看它（@ 轮兜底回菜单，关键词轮兜底静默）。
        reply_to 是本条消息的 message_id —— 扮演态回话时要引用它。
        sender_uin 是说话人的 QQ 号：出图要几分钟，发图时早就不在收消息那一刻
        了，@ 他得靠这个号（见 qq_api.bind_context）。
        """
        item = {"text": text, "sender": sender_name,
                "images": images or [], "quotes": quotes or [],
                "tentative": bool(tentative), "at_me": bool(at_me),
                "reply_to": str(reply_to or ""),
                "sender_uin": sender_uin}
        self._pending.append(item)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while self._pending:
            # 静默窗口：等连发的后续消息到齐再一起处理
            self.state = "debouncing"
            self.state_since = time.monotonic()
            await asyncio.sleep(self.debounce)
            batch, self._pending = self._pending[:], []
            if not batch:
                continue
            # 纯回链接/菜单指令零 LLM，放在抢并发槽之前直回：模型槽被慢请求
            # 占满时，用户发 /跑图台 只是要个网址，不该跟着模型排队卡死。
            n_fast = 0
            kept = []
            for it in batch:
                if self.target and await asyncio.to_thread(
                        self._try_fast_link, it):
                    n_fast += 1
                else:
                    kept.append(it)
            if n_fast:
                log.info("▶ %s 纯链接/菜单指令免并发槽直回（%d 条）",
                         self.session_key, n_fast)
            batch = kept
            if not batch:
                self.state = "idle"
                self.state_since = time.monotonic()
                self.turn_preview = ""
                self.batch_senders = []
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
    def _prepare_images(urls):
        """下载图片并转成 data URL，返回 (可用列表, 被丢弃的张数)。

        单张失败只记日志、跳过——一张图挂了不该让整轮对话停住，这正是
        「看不到这张图」的降级路径（模型会如实说看不到，而不是编内容）。
        """
        from app.config import QQ_IMAGE_MAX_COUNT
        from app.integrations.vision import fetch_image, to_data_url

        if not urls:
            return [], 0
        picked = urls[:QQ_IMAGE_MAX_COUNT] if QQ_IMAGE_MAX_COUNT > 0 else urls
        out = []
        for i, url in enumerate(picked, 1):
            try:
                # `fileid://` 伪地址（QQ「文件」通道发的图）先换成真实链接，
                # 会发 HTTP —— 这里已经是 worker 线程，可以放心调。
                out.append(to_data_url(fetch_image(_resolve_file_ref(url))))
            except Exception as exc:
                # 本机副本救不回时的第二条路（2026-12-07）：机器人自己发的图，
                # 协议端库里存的是**发图时的本机 file:// 临时件**，24 小时一过
                # 就被 out._sweep 清掉，这条消息的图就永久取不到了（怀远
                # 12-06 / 12-07 的「取图失败 → 瞎生成」全是这个）。但图本身在
                # 腾讯 CDN 上还有，协议端也能用**裸文件名**换出来（实测
                # `get_image("Anima_00348__0de98af9.png")` → CDN https）。
                # 换不出就照旧跳过，不编内容。
                alt = qq_api.image_cache_url(url)
                if alt and alt != url:
                    try:
                        out.append(to_data_url(fetch_image(alt)))
                        log.info("取图失败后，用协议端 CDN 直链救回（第 %d 张）", i)
                        continue
                    except Exception as exc2:             # noqa: BLE001
                        exc = exc2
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

    def _try_fast_link(self, item):
        """零 LLM 的链接/菜单指令在抢并发槽前直接回掉；命中并处理返回 True。

        只处理无图、无引用、非 tentative 的指令消息；token 签发函数依赖
        `qq_api.current_context()` 认会话，所以调用前必须绑 context、用完清掉。
        """
        if item.get("tentative") or item.get("images") or item.get("quotes"):
            return False
        txt = (item.get("text") or "").strip()
        if not txt:
            return False
        is_solo = bool(solo_bot.SOLO_RE.search(txt))
        is_rolelib = bool(lora_bot.ROLELIB_RE.search(txt))
        is_play = bool(play_bot.PLAY_RE.search(txt))
        slash_fn = None
        if _GALLERY_RE.match(txt):
            slash_fn = direct_gen._gallery_text
        elif _OUTFIT_RE.match(txt):
            slash_fn = direct_gen._outfit_text
        elif _COMIC_STUDIO_RE.match(txt):
            slash_fn = direct_gen._comic_studio_text
        elif _WORKBENCH_RE.match(txt):
            slash_fn = direct_gen._workbench_text
        elif _RUNBENCH_RE.match(txt):
            slash_fn = direct_gen._runbench_text
        if not (is_solo or is_rolelib or is_play or slash_fn):
            return False

        qq_api.bind_context(self.session_key, self.target, self.target_id)
        try:
            if is_solo:
                solo_bot.send(self.target, self.target_id)
            elif is_rolelib:
                lora_bot.send(self.target, self.target_id)
            elif is_play:
                play_bot.send(self.target, self.target_id)
            else:
                body = slash_fn()
                if body:
                    send = (qq_api.send_group if self.target == "group"
                            else qq_api.send_private)
                    send(self.target_id, body,
                         reply_to=str(item.get("reply_to") or "") or None)
        except Exception:
            log.exception("纯链接指令处理失败 %s text=%r", self.session_key, txt[:30])
        finally:
            qq_api.clear_context()
        return True

    def _run_turn_scoped(self, batch):
        """给整轮挂上用量归属（app/usage 的每日统计按会话分组靠它）。"""
        with usage.scope(self.session_key):
            self._run_turn(batch)

    def _run_persona_turn(self, batch):
        """扮演轮的壳（2026-11-04）：开收 message_id 账本，怎么退场都收口。

        真正的一轮在 `_persona_turn_inner`。账本记的是这一轮发出去的所有
        QQ 消息 id（正文分段、配图），跑完移交 `last_turn_ids` 给「回退」
        用——用户引用其中任意一条发「回退」，就把这批全撤回。
        """
        self._turn_ids = []
        try:
            self._persona_turn_inner(batch)
        finally:
            self.last_turn_ids = self._turn_ids or []
            self._turn_ids = None
            _save_last_turn(self.session_key, self.last_turn_ids)

    def _persona_turn_inner(self, batch):
        """扮演态的一轮。**跟生图那条路完全没有交集**，所以单列一个函数。

        两件事：把这几条连发拼成一句 → `persona` 那边一次调用 → 发回正文，
        再拿它顺手写的那行「画面：」去出一张 ≈2~3 秒的快图（`persona.draw`，
        走内部渠道 `_persona_fast`）。

        图**在后台线程里出**：正文先发出去，图晚两三秒跟上来。等在这儿的话，
        这张图会把适配层的并发槽多占几秒，聊天节奏就被它拖住了。
        """
        texts = [(it.get("text") or "").strip() for it in batch]
        texts = [t for t in texts if t]
        # 引用内容（2026-11-03）：扮演态原来**只看 text、不看 quotes**，
        # 所以引用一条聊天记录卡片再说话，角色完全看不到卡片里写了什么。
        # 群里「引用消息 + 出图」这条用法就是靠它。
        quoted = []
        for it in batch:
            for q in (it.get("quotes") or []):
                try:
                    block, _q_imgs = _resolve_quote(q, QQ_QUOTE_MAX_CHARS)
                except Exception:                # noqa: BLE001
                    log.exception("扮演态解析引用失败")
                    block = ""
                if block:
                    quoted.append(block)
        quoted_text = "\n\n".join(quoted)
        if not texts and not quoted_text:
            return
        # 引用**触发这条会话的那句**（合并批的第一条），不是最后一条：
        # 连发三条时，对方看到「机器人引用了我最先说的那句」，指向最清楚。
        reply_to = str(batch[0].get("reply_to") or "")
        # 群里说话人的 QQ：群聊按人隔离状态（见 `persona._persona_key`）。
        # 取**第一条**的，和 `reply_to` 同一个口径——这一批就是他连发的那几句。
        sender_uin = str(batch[0].get("sender_uin") or "")
        key = persona._persona_key(self.session_key, sender_uin)  # noqa: SLF001
        card = persona.active_card(key)

        # ── 「出图」：anima-line 单张横屏 CG（2026-11-04 换线）──────────
        # 2026-11-03 那一版是 moss 一页六格，实测剧情差、出图慢，已换掉。
        # 现在走 `_comic_from_persona` → `persona.draw_shot`：画面行（她每轮
        # 自己写的英文定稿）+ 角色外观串直喂 anima-line，零额外 LLM 调用。
        # moss 漫画链**保留**，但那只剩群聊 `/moss` 在用（见 handle_command）。
        # 引用内容一起带过去：用户引用某条聊天记录说「出图」，那段记录就是
        # 他要画的剧情。
        joined = "\n".join(texts)
        if persona.is_shot_request(joined) and card is not None:
            self._comic_from_persona(card, key, reply_to, sender_uin,
                                     extra=quoted_text)
            return
        if not joined:
            return

        turn = None
        try:
            turn = persona.run_turn(self.session_key, joined,
                                    self.target,
                                    batch[0].get("sender") or "",
                                    sender_uin=sender_uin)
        except Exception:
            log.exception("扮演轮异常 %s", self.session_key)
        if turn is None:
            return
        if turn.reply.strip():
            # 攻略模式（2026-11-03）：回复尾部带一行关系状态，让玩家每轮
            # 都有「她对我的态度」的体感；数值本身不藏，但档位才是重点。
            # 〔心声〕 只是给网页端上色用的记号，QQ 是纯文本，发出去前剥掉
            out = persona.strip_thought_marker(turn.reply)
            aff = getattr(turn, "aff", None)
            # 自由模式没有 `tail_line`，这里每轮补一条「此刻」窄条（2026-11-05
            # 用户要求：箭头 ▶ 指着哪一格就报哪一格）；攻略模式 tail_line 已经
            # 把状态报了一遍，再叠窄条就是两段状态，所以那边传空串。
            status_key = key
            if aff and aff.get("active"):
                tail = persona.affection.tail_line(aff)          # noqa: SLF001
                if tail:
                    out = out + "\n\n" + tail
                    status_key = ""
            self._deliver(False, out, [], "", reply_to=reply_to,
                          persona_key=key, status_key=status_key)
            if aff and aff.get("just_ended"):
                # 结局提示**单独一条气泡**。2026-11-04 起把「再给我一次机会」
                # 摆在第一位：进局子那一刻玩家容易以为存档要没了，得先给他
                # 一个看得见的出口，再说自由模式和重新开始。
                # 2026-11-04 晚：「毕业」结局退休，这里只剩进局子。
                left = int(aff.get("mercy") or 0)
                if left > 0:
                    hint = ("🚨 攻略失败……她报警了。\n"
                            "想再试一次就发「#再给我一次机会 %d/3」，"
                            "她留下来，你接着攻略。\n"
                            "「#清空存档」是把这条线彻底删掉（聊天记录、好感、"
                            "成就一起清，还会要你二次确认），删了就找不回来。" % left)
                else:
                    hint = ("🚨 攻略失败……她报警了，三次机会也用完了。\n"
                            "发「#自由模式」可以无视好感继续聊，数值封存着。\n"
                            "「#清空存档」是把这条线彻底删掉，删了就找不回来。")
                try:
                    self._deliver(False, hint, [], "")
                except Exception:
                    log.exception("结局提示发送失败 %s", self.session_key)
            # 里程碑（2026-11-04 晚）：和结局长得像，但**不是收场**——只道贺
            # 一句，不摆任何「接下来怎么办」的出口，免得把玩家吓成「这局完了」。
            if aff and aff.get("just_milestone"):
                mc = persona.affection.milestone_cfg(        # noqa: SLF001
                    aff["just_milestone"])
                mname = str(mc.get("name") or "新的阶段")
                try:
                    self._deliver(False, "💞 %s。\n故事还在往下走。" % mname, [], "")
                except Exception:
                    log.exception("里程碑提示发送失败 %s", self.session_key)
            # 成就（2026-11-04）：结算说这轮解锁了什么，单独一条气泡。
            # 和正文分开是有意的——夹在尾巴里会被当成普通状态行划过去，
            # 成就得有个「叮」的停顿。一次最多解两个（升级 + 进档同轮）。
            ach = (aff or {}).get("ach") or []
            if ach:
                try:
                    self._deliver(False, _ach_line(ach), [], "")
                except Exception:
                    log.exception("成就提示发送失败 %s", self.session_key)

    def _comic_from_persona(self, card, key, reply_to="", sender_uin="",
                            extra=""):
        """「出图」→ anima-line 单张横屏 CG（2026-11-04 用户拍板换线）。

        原来（2026-11-03 拍板）是 moss 一页六格；实测剧情差、磨叽、出图慢，
        改成单张关键场景 CG：画面行（她每轮自己写的英文画面定稿）直接拼
        角色外观串喂 anima-line，零额外 LLM 调用，几十秒出图。moss 漫画链
        **保留**——群聊 /moss 命令还在用它。

        引用内容（`extra`）在单张路径里不参与：没有画面行就提示没得画，
        不拿中文引用原文硬喂给 CLIP。
        """
        threading.Thread(target=self._draw_shot_persona,
                         args=(card, key, reply_to),
                         name="persona-shot", daemon=True).start()

    def _draw_shot_persona(self, card, key, reply_to=""):
        """`_comic_from_persona` 的后台执行体：出图 → 发回本会话。

        `reply_to` 必须一路传进 `draw_shot`（2026-11-05 修）：以前这里只拿它
        发图，没传给 `draw_shot`，于是 `image_jobs.enqueue(reply_to="")`
        在后台线程里自己去读本轮上下文——那时早不是本轮了，读出来是空，
        图就不引用玩家的消息。

        提交成功先回一句「已提交」（2026-11-05 用户要求）：出图几十秒到
        一两分钟，不回执用户甚至不知道这一轮到底有没有提交任务。回执交给
        `image_jobs._send_text`——那边一律走聊天记录卡片，不刷屏。
        """
        def _receipt(job):
            # 入队那一刻 ComfyUI 不在线（多半在重启，实测 14~22 秒）：现在
            # 这单照样进了队，worker 提交前会等它回来——回执不能说「在画了」，
            # 得说「排上了，它上线就画」（对齐 QQ 生图 2026-10-19 的口径）。
            if getattr(job, "comfy_down", False):
                image_jobs._send_text(
                    self.target, self.target_id,
                    "配图任务已排队，ComfyUI 正在重启（一般十几秒），"
                    "它一上线就自动开始画，画好会发到这里。")
                return
            ahead = 0
            split = None
            try:
                ahead = image_jobs.ahead_of(job)
            except Exception:
                ahead = 0
            if ahead > 0:
                # 按 QQ / 网页拆两栏（2026-11-29）：用户要拿这个数决定去
                # 哪边排。拆不准（老格式计数 / 异常）就整句退回老写法——
                # 报一个假的「网页 0 张」比不拆更坑。
                try:
                    sp = image_jobs.ahead_split(job)
                except Exception:
                    sp = None
                if (sp and sp.get("total") == ahead
                        and sp["total"] == sp.get("qq", 0) + sp.get("web", 0)):
                    split = sp
            line = ("配图任务已提交，前面还有 %d 张，画好会自动发到这里。" % ahead
                    if ahead > 0
                    else "配图任务已提交，画好会自动发到这里。")
            if split:
                line = ("配图任务已提交，前面还有 %d 张（QQ %d 张，网页 %d 张），"
                        "画好会自动发到这里。"
                        % (ahead, split["qq"], split["web"]))
            image_jobs._send_text(self.target, self.target_id, line)

        try:
            name, note = persona.draw_shot(card, key, reply_to=reply_to,
                                           on_submit=_receipt)
        except Exception:
            log.exception("扮演出图异常 %s", key)
            name, note = "", "出图这步出了岔子，再试一次？"
        if name:
            # 走 _deliver 而不是 qq_api.send_image：发送格式、审核闸门这些
            # 都在那里。quiet_images：被审核拦下时不吭声。
            self._deliver(False, "", [name], "", quiet_images=True,
                          reply_to=reply_to)
        elif note:
            self._deliver(False, note, [], "", reply_to=reply_to)

    def _draw_persona(self, scene, reply_to="", spoken="", state=""):
        """扮演态配图（跑在后台线程里）：出一张图，画好就发回这条会话。

        `reply_to` 是**本轮玩家那条消息的 id**，必须在消息线程上取好传进来——
        后台线程里 `qq_api` 的上下文已经不是本轮了（见 `persona.draw`）。
        `spoken` 是这一轮她说的话，取前 20 字当图的 caption，让「这张图对应
        哪句话」一眼能对上。
        `state` 是这一轮「状态」行，**服装词只能从这儿来**——模型写「画面」
        那一行时经常整段不写衣服（2026-11-02 实测三次，出来全是裸体）。

        **没有画面就不画、画不出来也不吭声**——图是附赠，聊天才是正事（判据都
        在 `persona.draw` 里）。出场前再取一次卡：出图要一两分钟，这中间对方
        完全可能已经发了 `#出戏`。
        """
        card = persona.active_card(self.session_key)
        if card is None:
            return
        try:
            name = persona.draw(scene, card, self.session_key,
                                reply_to=reply_to, state=state)
        except Exception:
            log.exception("扮演配图异常 %s", self.session_key)
            return
        if name:
            # 走 _deliver 而不是 qq_api.send_image：发送格式、审核闸门、
            # 「开过口要重新计时」这三件事都在那里，别绕过去。
            # quiet_images：被审核拦下时也不吭声（见 _deliver 的说明）。
            self._deliver(False, "", [name], persona.image_caption(spoken),
                          quiet_images=True, reply_to=reply_to)

    def start_cg(self, scene):
        """galgame 的 CG 挂后台线程出，画好发回本会话。

        跟 `_draw_persona` 一个思路，区别只在渠道：这边走 `galgame.draw_cg`
        （anima 渠道，一张几十秒），所以等图的时候正文早就发出去了，节奏不受影响。
        """
        threading.Thread(target=self._draw_gal_cg, args=(scene,),
                         name="galgame-cg", daemon=True).start()

    def _draw_gal_cg(self, scene):
        try:
            name = galgame.draw_cg(scene, self.session_key)
        except Exception:
            log.exception("galgame CG 异常 %s", self.session_key)
            return
        if name:
            # quiet_images：被审核拦下不吭声——游戏里突然冒一句「图没过审」
            # 比没有图更出戏。
            self._deliver(False, "", [name], "", quiet_images=True)

    def _run_galgame_turn(self, batch):
        """galgame 态的一轮：**1 次** LLM 调用，正文 + 建议动作一次发完，CG 挂后台。

        跟扮演态是同一条路子（`_run_persona_turn`），差别在于模型要多交一份
        结构化结果（正文 / 事实 / 好感 / 建议动作 / 是否翻章），由 `galgame`
        校验后才落地。**翻章和状态范围的最终决定权在代码**：模型只提，改不动。
        """
        texts = [(it.get("text") or "").strip() for it in batch]
        texts = [t for t in texts if t]
        if not texts:
            return
        # 引用**触发这条会话的那句**（合并批的第一条）：连发三条时，对方看到
        # 「机器人引用了我最先说的那句」，指向最清楚。同 _run_persona_turn。
        reply_to = str(batch[0].get("reply_to") or "")
        turn = None
        try:
            turn = galgame.run_turn(self.session_key, "\n".join(texts),
                                    self.target, batch[0].get("sender") or "")
        except Exception:
            log.exception("galgame 轮异常 %s", self.session_key)
        if turn is None:
            return
        if turn.reply.strip():
            self._deliver(False, turn.reply, [], "", reply_to=reply_to)
        if turn.scene.strip():
            self.start_cg(turn.scene)

    def _run_turn(self, batch):
        """在 worker 线程里跑一轮（run_agent_stream 是同步生成器）。"""
        # 这条会话线有没有被别的 agent 接管（settings 的 session_prompt_agents）。
        # 接管 = **整轮换人**：人设、工具白名单、上下文预算、历史目录全换。
        #
        # 下面有三段「生图机器人」自己的前置逻辑——扮演态、生图确认闸、直达
        # 生图管道——它们都在模型上场**之前**就把整轮代答掉了。借用时它们必须
        # 让路，否则被借的 agent 永远接不到消息：群里明明借给了通用助手，
        # 回复还是 direct_gen 用 QQ 人设 + 渠道表吐出来的那套（2026-10-19
        # 用户报的就是这个，12:28 那轮 system 头已是 main 的，回复仍是
        # `[direct] 模型判回话`）。
        run_agent = _effective_agent(self.session_key)
        # 私聊 Agent 模式是 QQ 自己的专用助手：不算“外来借用”，快路和账本
        # 照常保留；只是跳过大怪直达管道，把整轮交给 Agent 循环。
        private_agent = (run_agent == QQ_AGENT_MODE_ID
                         and self.target == "private")
        borrowed = (run_agent != QQ_AGENT_ID) and not private_agent
        # galgame 态**排在扮演态前面**：两者都是「这条会话被接管」，但 galgame
        # 手里有进度要推进，扮演态只是个长期状态。会话同时命中两个（先
        # `gal 开局`、之后又发了 `#和泉纱雾`）时游戏优先——不然人正在选分支，
        # 机器人突然跳去自由聊天，进度就卡在那一格了。
        if not borrowed and GAL_ENABLED and galgame.active(self.session_key):
            self._run_galgame_turn(batch)
            return
        # galgame 已关：这条会话要是还压在游戏进度里，下一句就地退场。不退的话
        # 状态文件会一直挂着，将来改回 True 会从半截剧情里把人叫回来。
        if not borrowed and not GAL_ENABLED and galgame.active(self.session_key):
            galgame.leave(self.session_key)
        # 扮演态走自己那条路：不给工具、只一次调用、纯文字。判定放在最前面，
        # 因为下面整段都是「生图机器人」的逻辑（confirm_gate / direct_gen /
        # agent 循环），扮演态一个都不该碰上。
        #
        # 2026-11-02：**群聊也走扮演态了**。判定要按**人**算
        # （`_persona_key`），不然群里 A 在演、B 说句话也会被当成 A。
        if not borrowed:
            _pk = persona._persona_key(  # noqa: SLF001
                self.session_key, batch[0].get("sender_uin") or "")
            if persona.active_card(_pk) is not None:
                self._run_persona_turn(batch)
                return
        # 表情包收藏：群图趁链接活着赶紧落盘，跟「这轮回不回」无关——
        # 接话被拒的轮次里出现的图也照收。下载是阻塞 IO，好在已经在
        # worker 线程上。失败只记日志，别让它碰倒整轮对话。
        if self.target == "group":
            try:
                stickers.collect(QQ_AGENT_ID,
                                 [(u, it.get("sender") or "")
                                  for it in batch
                                  for u in (it.get("images") or [])])
            except Exception:
                log.exception("表情包收藏出错 %s", self.session_key)

        # 整批都是「没点名机器人」的消息时，先让判断模型决定要不要开口。只要
        # 混进一条 @ 或命中触发词的，就照常回，不必问。
        voluntary = all(it.get("tentative") for it in batch)
        # 真 @（区别于关键词命中/全量模式）：直达管道的兜底行为看它——
        # @ 轮兜底回菜单，关键词轮兜底静默（2026-10-05 用户拍板）。
        at_me = any(it.get("at_me") for it in batch)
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
            # 「把最近一张图捞出来给接话轮看」已于 2026-10-05 按用户要求整个
            # 移除：识图只认本轮明确给的图（消息本体 + 引用块），绝不翻最近
            # 消息的图——翻出来的图和当前话题对不上，反推/生图全跑偏。
            # 2026-12-04 晚同一条规矩扩到**全部轮次**：那次只撤了接话轮，
            # 正轮又被加回来一遍（12-04 上午），结果「画一个胡桃」照样被当成
            # 改上一张图。别再往回加。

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
        # 「对方自己发的图」先单独留一份：下面 `image_urls = quote_images + ...`
        # 会把引用图拼到前面，之后就分不出谁是本来就在这条消息里的了。
        # 图生图没有引用时退回这份（见 comfy_src.resolve / qq_api.own_images）。
        own_images = list(image_urls)

        # 引用/转发的正文不在这条消息里，得回头问协议端。放在这里而不是
        # _dispatch 里，是因为那时还没判定「这条要不要回」——否则群里每来
        # 一条消息都要白跑一次 HTTP。这也是 IO，必须在 worker 线程上做。
        quote_blocks, quote_images = [], []
        quoted_text = ""            # 第一条引用的正文原文（直达管道用）
        # 本轮引用的消息是不是**我自己发的**（2026-12-06）：`None` = 没有引用，
        # True/False = 判过。多引用时只有「每一条都是我发的」才算 True——引用
        # 用户自己的图时正文同样只剩「（图片）」，光看文字分不出来，改图管道
        # 只能靠这个事实决定要不要用上一单的提示词（怀远 1486431795 实录）。
        quoted_from_bot = None
        for it in batch:
            who = it.get("sender") or ""
            for q in (it.get("quotes") or []):
                block, q_images, from_bot = _resolve_quote(
                    q, QQ_QUOTE_MAX_CHARS, with_owner=True)
                if not block:
                    continue
                if quoted_from_bot is None:
                    quoted_from_bot = bool(from_bot)
                elif not from_bot:
                    quoted_from_bot = False
                # 正文原文（去掉「[引用 xx 的消息]」头）留给直达管道的
                # 「引用提示词 + 渠道词」场景；只收第一条，多引用不叠加。
                if not quoted_text:
                    quoted_text = re.sub(r"^\[引用[^\]]*\]\s*",
                                         "", block, count=1)
                # 署名必须跟着「引用这条消息的人」，不能只写被引的人——
                # 否则模型看到一段没有主人的引用，只能猜是谁在说话。
                if who and not block.startswith(who + "："):
                    block = who + "：" + block
                quote_blocks.append(block)
                quote_images.extend(q_images)
        # 引言里的图是被引那条消息里的，主人不在合并窗口里，宁可留空也不乱安
        image_urls = quote_images + image_urls
        image_owners = [""] * len(quote_images) + image_owners

        # 点收来源：本轮见过的图（消息本体的 + 引用块里的）记进「最近图片」
        # 缓冲，模型调 collect_sticker 时按「最近第几张」取链。引用里的图
        # 只走识图、不进自动收藏，这条缓冲是它唯一的落点。
        for _u, _w in zip(image_urls, image_owners):
            try:
                stickers.note_image((self.target, self.target_id), _u, _w)
            except Exception:
                pass
        # 对方**自己打字**的那一段，在引用块拼进来之前先留一份。生图侧那两道
        # 守卫靠它判原话（`_hd_tier_guard` / `_t2i_guard`；图生图的关键词闸
        # 2026-10-06 已拆，改由模型自己判），
        # 所以绝不能拿拼好引用块的版本去判：引用块里常常是上一次生图的整段
        # 提示词，里面出现「换成 / 去掉 / 重画」这类词的概率很高，那是机器
        # 自己写的话，不是对方的要求。
        own_text = text
        if quote_blocks:
            text = "\n\n".join(quote_blocks + ([text] if text else []))

        # 纯图消息一个字都不回（2026-12-04 用户拍板，私聊群聊同一口径）：没给
        # 需求就动手不合规范。
        # 2026-12-04 晚**再回退**：配套的「图先留在槽里、下一句自动接上」整套
        # 下线（见下方取图段注释）——发了图又没引用，这一轮就是什么都不做，
        # 对方要改图得引用那张图。
        if not quoted_text.strip() and _is_bare_image(own_text):
            return

        if not text and not image_urls:
            return

        data_urls, dropped = self._prepare_images(image_urls)
        if dropped > 0:
            text = (text + "\n（另有 %d 张图片超过单条上限，未读取）"
                    % dropped).strip()

        # 引用里明确有图、却一张都没读出来 —— **不许装作没看到图继续跑**。
        # 2026-12-07 怀远那批就是这么坏的：机器人自发图存的是本机临时副本路径，
        # 副本被清后取图失败，日志只打一行 warning，然后本轮按纯文本走，模型
        # 去抓历史里别的账本原词，把「改这张图」做成了另一个人（00349 那次）。
        # 现在已经加了 CDN 账本 + 裸名换链两道救，真救不回来就如实说一句，
        # 让对方重发——比瞎画一张强。
        if quote_images and not data_urls:
            # 2026-12-14（用户实测后定）：**账本命中就不许卡在这里**。
            #
            # 触发这一段的真实场景：引用几天前机器人发的图。那条消息在协议端
            # 库里只存了发送参数（本机 `file:///C:/…Temp/wb_qq_img/xxx.png`），
            # 临时副本 24h 一清就永久死链——这不是「用户图没了」，是**图上没有
            # 交给 QQ 存**（见 api.image_segment / send_private_file 的注释）。
            #
            # 而这类引用**根本不需要图**：正文里那行 `HT-… · 尺寸 · 渠道 · seed`
            # 跟着引用回来了，账本里有当时真实用过的整段提示词，改词是纯文本的
            # 活。以前这里一刀切「图取不到就回一句重发」，等于把最该走通的路径
            # 挡在门口（12-13 05:57 那单 HT-…-055735-714 就这么被误伤的）。
            #
            # 所以判据改成：引用正文里能抠到编号、账本也查得到 → 放行，继续按
            # 纯文本轮跑（`_translate` 的 anchor / 改图管道的账本命中都接得住
            # 这段原词）。只有账本也查不到时，才如实让对方重发——那种情况确实
            # 手上什么都没有，瞎画一张比说一句实话更糟。
            _cited_hit = ""
            for _t in image_log.find_tags(quoted_text or ""):
                if image_log.lookup(_t):
                    _cited_hit = _t
                    break
            if _cited_hit:
                log.info("引用图取不到，但账本命中 %s（%d 张图）→ 按纯文本改词继续跑",
                         _cited_hit, len(quote_images))
            else:
                log.warning("引用的 %d 张图一张都没取到、账本也没有编号，如实告知",
                            len(quote_images))
                note = ("你引用的那张图我这边取不到了（当时存的临时副本过期了），"
                        "麻烦重新发一下原图，或者引用我刚发的那张。")
                reply_to = str(batch[0].get("message_id") or "") or None
                try:
                    if self.target == "private":
                        qq_api.send_private(self.target_id, note, reply_to=reply_to)
                    else:
                        qq_api.send_group(self.target_id, note, reply_to=reply_to)
                except Exception:
                    log.exception("告知「引用的图取不到」失败 %s", self.session_key)
                return

        if not text and not data_urls:
            return

        # 「本轮没图就去槽里捞上一张」已于 2026-12-04 晚整套下线（今天第二次
        # 撤同一件事，上一次是 2026-10-05，见上面 voluntary 那段的老注释）：
        # 捞出来的图会被模型当成「他说的就是这张」，明明是「画一个胡桃」也会
        # 走成图生图。现在的口径只有一句——**本轮真收到或真引用的图才给 AI**，
        # 别的来源一概不传，模型看不到也就垫不了。

        # 借用的会话线由被借的 agent **整轮接管**：跑它的身份、它的工具
        # 白名单、它的上下文预算；历史也落它自己的 sessions 目录（切回
        # 默认人设时，小小怪原来的历史原样还在）。run_agent 在函数开头就算
        # 好了——上面那三段前置逻辑要不要让路，全靠它决定。
        history = load_history(run_agent, self.session_key)
        if not history or history[0].get("role") != "system":
            _ensure_system_prompt(self.session_key)
            history = load_history(run_agent, self.session_key)
        elif _sync_session_head(self.session_key, run_agent):
            # 人设/配置/附加词变了，首条 system 已被替换 → 重新读一份带
            # 新头的历史。没变时一个字节都不动，前缀缓存不受影响。
            history = load_history(run_agent, self.session_key)

        # 把报错 / 回执菜单类的 tool_result 挡在模型视野之外（2026-11-26 用户
        # 拍板）。这是「AI 莫名其妙说画不了」的直因：上一轮那条
        # `错误：超出显存（qwen_image_v1）` / `错误：生图功能在本群已被管理员
        # 关闭` 会作为 tool_result 留在历史里，模型看到就照着继续拒，哪怕这次
        # 根本没问题。
        #
        # 只对**没用借**的生图机器人做：被借的通用助手要读真实失败原因才做得了
        # 决策。`strip_noise` 返回新列表，落盘那份不受影响（老记录也会被滤掉，
        # 所以不需要清洗脚本）。
        if not borrowed or private_agent:
            history = strip_noise(history)

        # 群里垫一层「刚才在聊什么」的背景，让回复接得上话，而不是干巴巴地
        # 只答那一句。走 extra_context 而不是拼进 text：拼进 text 会写进会话
        # 历史，每轮重复堆一份，十几轮就把预算占满；这条通道每轮现取现用、
        # 出流即弃（与状态栏同一处理，见 app/agent.py 的 _status_message）。
        #
        # ⚠️ 借用线**不喂**（2026-10-20）：这是 QQ 机器人的眼睛，不是被借
        # 助手的。实测群 1041079621 这条注入 1941 字，内容混着群友贴的小说
        # 片段和一堆 `[图片]` 占位——网页端的通用助手永远看不到这些，硬塞
        # 进来就等于告诉它「你正参与这个群的闲聊」，是两边表现不一样的
        # 最大来源。被借的 agent 只需要 history 里的正式对话。
        extra_context = ""
        if self.target == "group" and not borrowed:
            extra_context = recent.format_recent(
                QQ_AGENT_ID, self.target_id,
                QQ_CONTEXT_MESSAGES, QQ_CONTEXT_MAX_CHARS)
        # 私聊 Agent 模式的用户专属纠错记录：每轮现取现用、出流即弃，不写回
        # history；按 QQ 号隔离，避免一个用户的规则污染另一个用户。
        if private_agent:
            try:
                from app.tools.normal import agent_md as _agent_md
                md = _agent_md.load_for_qq(self.target_id)
                if md:
                    block = (
                        "【当前用户的 Agent.md 纠错记录】\n"
                        "以下是此前和这位用户确认过的生图规则，生图时必须遵守。\n"
                        "如果与本轮用户的明确要求冲突，先按本轮要求执行，并问用户是否更新这条记录。\n"
                        "如果与系统硬规则冲突，以系统规则为准。\n\n"
                        + md
                    )
                    extra_context = (extra_context + "\n\n" + block
                                     if extra_context else block)
            except Exception:
                log.exception("Agent.md 注入失败 %s", self.session_key)
            has_quoted_ledger = False
            if quote_blocks:
                try:
                    has_quoted_ledger = bool(_ledger_note(quote_blocks))
                except Exception:
                    has_quoted_ledger = False
            if not has_quoted_ledger:
                try:
                    last_note = _last_image_note(self.target, self.target_id)
                    if last_note:
                        extra_context = (extra_context + "\n\n" + last_note
                                         if extra_context else last_note)
                except Exception:
                    log.exception("上一张原词注入失败 %s", self.session_key)
        # 长期记忆 / 表情包清单原先注入在这里，2026-09-29 搬到了系统头
        # （见 _stable_blocks）——内容一字不变，但从「每轮必 miss 的尾巴」
        # 挪进了前缀缓存，等于从每轮全价重付变成只付一次。别再挪回来。

        # 生图回执：图由 worker 直接发回会话，模型在提交那一刻之后就**收不到
        # 任何回音**——不给它这行，它就会以为图还没跑、反复说「我再帮你画一张」
        # （2026-09-29 用户提）。会话级事实，走同一条 extra_context 通道
        # （每轮现取现用、出流即弃，不写回 history）。
        # 借用线跳过：那是 QQ 生图机器人的回执口径，被借的 agent 的工具结果
        # 自己就在 history 里，不需要也没法理解这套说法。
        if not borrowed:
            try:
                jobs_line = image_jobs.recent_line(self.target, self.target_id,
                                                   IMAGE_RECALL_COUNT,
                                                   str(batch[0].get("sender_uin") or ""))
                if jobs_line:
                    extra_context = (extra_context + "\n\n" + jobs_line
                                     if extra_context else jobs_line)
            except Exception:
                log.exception("生图回执注入失败 %s", self.session_key)

        # 引用到自家图（回执正文里有 HT 编号）→ 把这几种「面上看不到的事实」
        # 摆到模型眼前：当初真实用过的提示词、渠道、种子。同一条 extra_context
        # 通道（每轮现取现用、出流即弃、不写回 history），见 _ledger_note。
        if (not borrowed or private_agent) and quote_blocks:
            try:
                ledger = _ledger_note(quote_blocks)
                if ledger:
                    extra_context = (extra_context + "\n\n" + ledger
                                     if extra_context else ledger)
            except Exception:
                log.exception("账本事实注入失败 %s", self.session_key)

        # 私聊生图额度状态：额度拒过一次之后，那句拒绝会作为 tool_result 留在
        # history 里，模型会一直照着它回话——哪怕管理员已经把人加进免额名单
        # （2026-10-01 用户报「加了白名单，AI 还说我限额了」）。这行给它当下
        # 的锚点，与上面那条回执同通道：每轮现取现用、出流即弃，不写回 history。
        # 借用线同样跳过：被借的 agent 不受这份私聊额度约束。
        if not borrowed:
            try:
                from app.core.agents import image_quota_line
                quota_line = image_quota_line(QQ_AGENT_ID, self.target,
                                              self.target_id,
                                              agent_mode=private_agent)
                if quota_line:
                    extra_context = (extra_context + "\n\n" + quota_line
                                     if extra_context else quota_line)
            except Exception:
                log.exception("额度状态注入失败 %s", self.session_key)

        # 工具层靠线程本地变量知道「此刻在为哪个会话服务」，
        # send_qq_message 不带参数时就发回这里。两批图一并带上：引用图 + 对方
        # 自己发的图。模型在群里看不见图片地址、只报得出「第几张」，源图候选
        # 必须在这里圈死；引用为空时退回「他自己发的那张」（见 comfy_src.resolve）。
        qq_api.bind_context(self.session_key, self.target, self.target_id,
                            quoted_images=quote_images, own_images=own_images,
                            user_text=own_text, quoted_text=quoted_text,
                            # 点单那条消息的 id 与点单人的号（2026-10-30）：
                            # 出图后要「引用他这句 + @ 他一下」，见 qq_api.send_image。
                            message_id=batch[0].get("reply_to") or "",
                            sender_uin=batch[0].get("sender_uin"),
                            quoted_from_bot=quoted_from_bot,
                            agent_mode=private_agent)
        # moss 小漫画的「回头续集」确认（2026-10-31）：私聊里从中间某页重开
        # 会把后面几页踢出主线，所以先弹一句问。**排在生图确认闸前面**——
        # 两个 pending 可能同时挂着，截断比白画一张严重得多，先让它吃。
        # 不是发起人说话时它自己放过（pending 留着），不挡生图那一路。
        if not (voluntary or borrowed):
            try:
                if moss_bot.consume_if_confirmed(
                        self.target, self.target_id, own_text,
                        batch[0].get("sender_uin")):
                    qq_api.clear_context()
                    return
            except Exception:                   # noqa: BLE001
                log.exception("moss 截断确认闸出错 %s", self.session_key)
        # 生图确认闸（2026-10-04）：上一轮的生图被 confirm_gate 拦下等确认，
        # 这条消息若是确认话（好/确认/跑吧…）就原样入队发回执、接管整轮；
        # 不是确认话就作废 pending 放行。主动接话轮不消费（群聊路人的「好」
        # 不该引爆一张没确认过的图）。见 app/confirm_gate.py。
        # 借用线整轮不消费：确认闸是生图机器人的语义，被借的 agent 没有
        # pending 这一说；留着 pending 不动，切回默认人设时它还在。
        # 2026-11-15 用户拍板关闸（settings.json confirm_gate_enabled，默认关）：
        # 闸关了这里也不消费——一句「好」不接管任何轮，整段跳过。
        confirm_reply = (None if (voluntary or borrowed)
                         or not confirm_gate.enabled()
                         else confirm_gate.consume_if_confirmed(
                             self.target, self.target_id, own_text))
        if confirm_reply is not None:
            try:
                self._deliver(False, confirm_reply, [], "")
            finally:
                qq_api.clear_context()
            return
        # 造卡（2026-10-19）：`<渠道> 造卡 <需求>` 整轮接管，回一张**合并转发**
        # 的角色卡卡片（封面 + 五段设定）。必须排在直达管道**前面**——direct_gen
        # 拿到「造卡」会当画面内容，最后画成一张「女孩举着写有造卡的牌子」。
        # 借用线让路：这套是生图机器人的语义，被借的 agent 不该被它接管。
        msg_id = str(batch[0].get("reply_to") or "")
        if not borrowed or private_agent:
            # `#游客模式`（2026-11-06）：回一张聊天记录卡片，里面是独立游客页
            # 的当前地址。整轮接管，必须排在直达管道前面——否则「游客模式」
            # 会被当成画面需求去跑图。群聊私聊都给，见 _should_reply。
            if solo_bot.SOLO_RE.search(own_text or ""):
                solo_bot.send(self.target, self.target_id)
                return
            # `/角色库`（2026-11-06）：合并转发列出当前 60 个角色 + 支持的渠道。
            # 零 LLM、只读配置；必须排在直达管道前面，否则「角色库」会被当成
            # 画面需求画出来。斜杠即命令，群里不用 @。
            if lora_bot.ROLELIB_RE.search(own_text or ""):
                lora_bot.send(self.target, self.target_id)
                return
            # `/玩法`（2026-11-12）：合并转发列出所有生图渠道 + 画廊链接，人话
            # 功效说明。零 LLM、只读常量；同样排在直达管道前面，否则「玩法」
            # 会被当成画面需求画出来。斜杠即命令，群里不用 @。
            if play_bot.PLAY_RE.search(own_text or ""):
                play_bot.send(self.target, self.target_id)
                return
            card_hit, card_skill, card_body = card_bot.parse(own_text)
            if card_hit:
                try:
                    if not card_skill:
                        self._deliver(False, card_body, [], "", reply_to=msg_id)
                    else:
                        card_bot.start(self.target, self.target_id, card_skill,
                                       card_body, reply_to=msg_id)
                finally:
                    qq_api.clear_context()
                return
            # 引用一张角色卡卡片说「重新生成」 → 只重画封面，文案一个字不动
            # （人设是用户已经认可的那一版，重写只会把它冲掉）。账本对不上
            # 就不接管，交给下面的管道——那可能只是句普通聊天。
            if card_bot.wants_redo(own_text):
                for q in (batch[0].get("quotes") or []):
                    if q.get("kind") != "reply":
                        continue
                    took, tip = card_bot.start_redo(
                        self.target, self.target_id, q.get("id"), reply_to=msg_id)
                    if took:
                        try:
                            if tip:
                                self._deliver(False, tip, [], "", reply_to=msg_id)
                        finally:
                            qq_api.clear_context()
                        return
            # moss 漫画（2026-10-22）：`moss漫画 <一句话剧情>` 整轮接管，出一页
            # 四格。必须同样排在直达管道**前面**——这个词里含渠道词 `moss`，
            # 交给 direct_gen 会画出一张写着「moss漫画」四个字的图。
            # 编剧/出图都在后台线程里跑（约 90 秒），这条消息线程立刻放行。
            # 2026-10-31：四个词统一加触发门槛——必须真 @，或者句子里带
            # 「大大怪」（判据在 app/trigger.py）。只写 `moss合集` 不接管：
            # 回执本身就把这四个词印在群聊里，谁复述一句就会被当成指令。
            # 私聊没有 @ 这回事，直接放行。
            # 引用信息：`moss续集` / `moss重画` / `moss合集` **全靠它定位是哪
            # 一系列第几页**（2026-10-31 用户拍板：四个词必须带 moss 前缀）。
            # `q.id` 就是发图时拿到的 message_id，`quoted_text` 是被引那条的
            # 正文——里面有卡上印的 `S7K3-P05`。转发（forward 段）之后 id 变了，
            # 正文照样会被 `_resolve_quote` 展开，编号就在里面，所以
            # 「转发到私聊自己玩」也能接上（见 moss_msgs）。
            # 注意：**不做「扫到编号就主动开口」**——那样机器人自己发一句
            # 带编号的话，又被自己扫到，就是死循环。纯转发走普通聊天管道。
            quote_id = ""
            for _it in batch:
                for _q in (_it.get("quotes") or []):
                    if _q.get("id"):
                        quote_id = str(_q["id"])
                        break
                if quote_id:
                    break
            moss_hit, moss_act, moss_payload, moss_tip = moss_bot.parse(
                own_text, at_me=(at_me or self.target == "private"),
                quote_id=quote_id, quote_text=quoted_text)
            if moss_hit:
                try:
                    if not moss_act:
                        self._deliver(False, moss_tip, [], "", reply_to=msg_id)
                    else:
                        ok, why = moss_bot.start(
                            self.target, self.target_id, moss_act, moss_payload,
                            quote_id=quote_id, quote_text=quoted_text,
                            reply_to=msg_id,
                            sender_uin=batch[0].get("sender_uin"))
                        if not ok and why:
                            self._deliver(False, why, [], "", reply_to=msg_id)
                finally:
                    qq_api.clear_context()
                return
        # 直达生图管道（2026-10-04，10-05 两次扩版）：@ 轮和关键词轮都过一次
        # 轻量 LLM（direct_gen.decide）——AI 判意图：生图 → 直接入队；聊天/
        # 提问 → 把 reply 发出去；引用图+意见 → 改图管道（识图→修正→重生成）。
        # **不再有「命中触发词就回菜单」这条兜底**（2026-10-05 23:xx 用户拍板）。
        # agent 循环只留给总开关关闭（DIRECT_GEN=0）和主动接话轮。
        # 见 app/direct_gen.py。
        #
        # 借用线不走这里：直达管道吃的是 QQ 的人设 + 渠道表 + 图片回执，只做
        # 「判意图 → 入队 / 回一句」，一次轻量调用就把整轮吃掉。借给通用助手
        # 要的是让它自己调工具干活，接进来等于没换人（2026-10-19 用户报）。
        direct_reply = (None if borrowed
                        else direct_gen.decide(own_text, history, voluntary,
                                               data_urls=data_urls or None,
                                               at_me=at_me,
                                               agent_id=QQ_AGENT_ID,
                                               skip_llm=private_agent))
        if direct_reply is not None:
            try:
                if direct_reply:
                    self._deliver(False, direct_reply, [], "")
            finally:
                qq_api.clear_context()
            # 指令落史：只落成功入队的轮（""）。菜单/错误提示不落——转译
            # 上下文的最近 10 条里就不该有这些（2026-10-05 用户点名）。
            # 不落的话「刚才那只」这类指代也没有依据可查。
            if direct_reply == "":
                try:
                    # **只落用户原话，不落 `[直达生图] <渠道>：<整段提示词>`**
                    # （2026-11-26 用户拍板删除）。
                    #
                    # 那条记录行是 assistant 身份、内容是完整提示词（实测 3768
                    # 条 / 79.8 万字 / 中位 218 字 / 最长 4949 字），而**它从来
                    # 没有被转译看到过**——`direct_gen._recent_lines` 只挑
                    # `role=="user"`，删掉前后输出逐字节相同（已实测）。
                    #
                    # 上一张的渠道 + 提示词走【上一张】那条独立通路：
                    # `_last_job()` 先读进程内 `_LAST_JOB`，空了从
                    # `state/image_log.jsonl` 账本兜底，跨重启可用。引用图的场景
                    # 另走 `_ledger_note`（按 HT 编号查同一条账本）。
                    # 所以删它不影响「换成白色毛衣」这类改写。
                    #
                    # 真正在吃这条行的是 agent 循环（DIRECT_GEN=0 / 主动接话轮），
                    # 那正是「AI 照着自己上一轮的话继续说」的来源之一。
                    history.append({"role": "user", "content": own_text})
                    save_history(history, run_agent, self.session_key,
                                 hard_turns=QQ_BOT_TURNS)
                except Exception:
                    log.exception("直达轮落史失败 %s", self.session_key)
            else:
                # 聊天回话轮（direct_gen._translate 的 {reply} 态）：问答对
                # 落史，下一轮才有上下文。只落真回话轮（_QA_LAST 里有记录的）。
                qa = direct_gen.pop_qa(self.session_key)
                if qa:
                    try:
                        history.append({"role": "user", "content": qa[0]})
                        history.append({"role": "assistant",
                                        "content": qa[1]})
                        save_history(history, run_agent, self.session_key,
                                 hard_turns=QQ_BOT_TURNS)
                    except Exception:
                        log.exception("问答轮落史失败 %s", self.session_key)
            return
        sent_by_tool = False
        # 后台直发的生图回执（见 generate_image._qq_receipt）：有它就不再采纳
        # 模型本轮的正文——它一转述排队张数就瞎编，后台那句才是真的。
        receipt_spoke = ""
        reply_parts, images = [], []
        # 同一轮里模型有时会把上一段原样再生成一遍（工具结果回来后失了记性），
        # 堆进同一条消息就是复读。按归一化正文去重，只丢完全重复的段。
        seen_replies = set()

        try:
            # strict=True：管理界面指定了模型就只打它，失败原地重试、不查拉黑表、
            # 不顺链换家（本地模型一次 400/500 被 3600s 拉黑后整晚静默降级到
            # deepseek，测试全白测）。没指定模型的 agent 照旧走兜底链。
            # force_vision=False（2026-10-26 用户拍板，原为 True）：带图消息
            # 由主模型直接读图，看图与调工具在同一次请求里完成。
            # 翻过来的两条依据（都是实测）：
            #   1. **请求次数**：识图分离 = 每条带图消息 2 次请求（识图 + 主对话）。
            #      中转站限额 1000 次/天，我们近 16 天日均 1017 次已经贴线，
            #      而 vision 类占 18~44%——省这一次是最直接的减负。
            #   2. **token 反而更省**：识图那一次固定 2742 token（其中约 1920 是
            #      中转站自己注入的系统提示），而把图直接挂进主请求只多 452。
            # 原来写 True 的理由是「本地 llama MiMo 识图零成本」，但 vision_model
            # 早已指向云端中转站，那个前提已经不存在了。
            # 能力兜底不在这里判：agent.py 会按本轮实际生效模型的 provider_vision
            # 决定走直读还是退回识图转文字，配了纯文本家（volc / scnet）照样安全。
            for ev in run_agent_stream(text, history, agent_id=run_agent,
                                       image=data_urls or None,
                                       image_owners=image_owners or None,
                                       extra_context=extra_context or None,
                                       session_key=self.session_key,
                                       strict=True, force_vision=False):
                etype = ev.get("type")
                # 先落盘再处理（与 main.py 的契约一致）
                if etype in SESSION_EVENTS:
                    try:
                        save_history(
                            history, run_agent, self.session_key,
                            hard_turns=_history_hard_turns(
                                run_agent, self.session_key))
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
                        res = str(ev.get("result") or "")
                        # 工具已经把回执直接发进会话了（带 image_jobs 的标记）→
                        # 记下那句人话，收尾按「开过口」记冷却与群背景；本轮的
                        # 模型正文随后整体丢弃（见下面的 receipt_spoke 分支）。
                        line = image_jobs.receipt_line(res)
                        if line:
                            receipt_spoke = line
                        images.extend(_IMAGE_PATH_RE.findall(res))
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
                                                 run_agent))
            except Exception:
                log.exception("收尾落盘失败 %s", self.session_key)

        if receipt_spoke:
            # 回执已经由后台直接发进会话，模型这几句（爱编排队张数）就不要了。
            reply_parts = []
        # 同一轮的多段正文用换行分隔——空串直接拼会把「图在路上了」和
        # 「你要的图来了」黏成一行，群里看着像说错了话。
        reply = "\n".join(p for p in reply_parts if p.strip())
        # 空回复兜底（2026-11-15）：主模型连续返回 200 空正文时，agent 的
        # `[llm-empty]` 重试预算用尽会 break，这一轮一个字都没有 → 直接进
        # `_deliver` 会因 `reply` 为空而**什么都不发**（群里「@ 了却不理」
        # 在用户眼里就是死机）。判据见 `_needs_empty_fallback`。
        if _needs_empty_fallback(reply, sent_by_tool, receipt_spoke,
                                 images, voluntary):
            log.warning("整轮无正文（模型连续空回复），发兜底：%s",
                        self.session_key)
            reply = _EMPTY_TURN_REPLY
        self._deliver(sent_by_tool, reply, images, receipt_spoke)

    def _deliver(self, sent_by_tool, reply, images, receipt_spoke="",
                 reply_to="", quiet_images=False, persona_key="", status_key=""):
        """把结果发回 QQ。图片过一遍 image_out（jpg 压扁丢元数据 / png 原样带
        工作流），格式看管理页开关。

        `receipt_spoke` 是**后台已经直发**的那句生图回执（见
        `generate_image._qq_receipt`）：这种情况下正文已被丢弃，但机器人确实
        开过口，冷却计时与群聊背景照记——不然刚回完就接着接话。

        `reply_to` 是本条消息的 message_id：给了就带引用发（扮演态要「谁 @ 就
        引用谁那句」）。图片那条不带——`send_image` 走的是另一条拼段的路。

        `quiet_images=True`（2026-10-16，扮演态配图）：图被审核拦下时**不吭声**
        ——那一张没来就没来，聊天照常往下走；在角色扮演里插一句「这张没过审」
        比少一张图更出戏。也不把它算成「开过口」（它确实一个字都没说）。

        两个和扮演相关的开关（2026-11-05）：
        `persona_key` 非空 = 这一轮是扮演轮，**正文一律走聊天记录卡片**
        （反复要图时不让人物回执刷屏；最终图照旧单发）。
        `status_key` 非空 = 在卡片底部附一条「此刻」窄条（自由模式用；
        攻略模式已经有 `tail_line` 状态块，调用方传空串，别叠两遍）。
        """
        from app.core.agents import image_send_format
        send_text = (qq_api.send_group if self.target == "group"
                     else qq_api.send_private)
        spoke = False

        if not sent_by_tool and reply.strip():
            plain = qq_api.to_qq_text(reply).strip() or reply.strip()
            # 扮演轮：把「此刻」窄条一起塞进卡片底部（2026-11-05 用户要求）。
            # 只报箭头 ▶ 指着的那一格；完整阶梯表还是手动发「状态」才看。
            brief = persona.status_brief(status_key) if status_key else ""
            try:
                # 扮演轮**一律**走聊天记录卡片（2026-11-05 用户要求）：反复
                # 要图时人物回执不再把会话刷屏，最终图照常单发（见下面的 images）。
                # 其余路径维持原阈值：短回复还是普通气泡。
                if persona_key or len(plain) >= QQ_LONG_REPLY_CARD_CHARS:
                    # 正文一个节点，状态一个节点——点开卡片先看正文，再看
                    # 「此刻」；不拆节点的话状态会跟正文黏成一坨。
                    # reply_to 不能挂在卡片内部，卡片本身的引用能力由协议端决定。
                    nodes = [qq_api.node_segment(plain, name=QQ_BOT_NAME)]
                    if brief:
                        nodes.append(qq_api.node_segment(brief, name=QQ_BOT_NAME))
                    try:
                        data = qq_api.send_forward(self.target, self.target_id, nodes)
                        # 卡片的 message_id **是拿得到的**（send_forward 返回协议端
                        # data 里的 message_id）。必须记进本轮账本：用户引用这张
                        # 聊天记录卡片发「回退/撤回」时，判据就是它。之前没记，
                        # 所以引用卡片永远回退不了（2026-11-05 用户实测）。
                        self._remember_ids([(data or {}).get("message_id")])
                    except Exception as exc:
                        # 合并转发失败时回退普通发送；底层 send_* 仍会按 QQ 单条限制
                        # 兜底分段，保证卡片能力偶发不可用时正文不丢。
                        # 状态也一起带上：卡片折了不代表「此刻」就不用看了。
                        text = plain + ("\n\n" + brief if brief else "")
                        self._remember_ids(send_text(self.target_id, text,
                                                reply_to=reply_to or None))
                        log.warning("长回复聊天记录卡片发送失败，已回退普通消息 %s：%s",
                                    self.session_key, exc)
                else:
                    self._remember_ids(send_text(self.target_id, plain,
                                            reply_to=reply_to or None))
                spoke = True
            except Exception as exc:
                # 非好友拒收是可预期的策略限制，给一句人话；别的失败照旧留堆栈。
                if not _note_private_send_failure(self.target, self.target_id, exc):
                    log.exception("回发文字失败 %s", self.session_key)

        # 一轮里的多张图用同一个格式，别每张都去读一遍 settings（热路径）
        fmt = image_send_format(QQ_AGENT_ID, self.target, self.target_id)
        from app.features.image import audit as image_audit
        blocked = 0
        for name in images:
            try:
                path = image_out.prepare_for_send(name, fmt)
                # 审核闸门：跟 image_jobs 那两个出口共用同一个函数。
                # 审的是 prepare_for_send 的产物，也就是真正要发出去的那份字节。
                if not image_audit.allow_send(path, QQ_AGENT_ID,
                                              self.target, self.target_id,
                                              notify=not quiet_images):
                    blocked += 1
                    continue
                mid = qq_api.send_image(self.target, self.target_id, path)
                # send_image 返回这条图的 message_id（拿不到是 ""）——
                # 扮演轮里发的图也在回退范围内（2026-11-04）。
                self._remember_ids([mid])
                spoke = True
            except Exception as exc:
                if not _note_private_send_failure(self.target, self.target_id, exc):
                    log.exception("回发图片失败 %s", self.session_key)
        # 被拦的图也算「开过口」：审核模块已经回了一句提示到群里，
        # 冷却得重新计时，不然刚拦完就接着接话。
        # 静默投递不算——那边一个字都没发出去（见 quiet_images）。
        if blocked and not quiet_images:
            spoke = True

        # 后台直发的回执也算「开过口」：温度/冷却要重新计时。
        if receipt_spoke:
            spoke = True
        # 只要它真的开了口，两件事跟着来（只对群聊）：
        # 1) 冷却重新计时——30 秒管的是这张嘴，被 @ 的回复也算说话，否则
        #    刚回完就接话，接出来的内容跟刚回的撞车；
        # 2) 发言进群聊缓存——背景里看不到自己刚说过什么，模型就会换个
        #    说法复读上一句（实测复读过）。
        if spoke and self.target == "group":
            interject.mark_spoke(QQ_AGENT_ID, self.target_id)
            recent.remember(QQ_AGENT_ID, self.target_id, QQ_BOT_NAME,
                            reply or receipt_spoke)

    # ── 回退（2026-11-04）────────────────────────────────
    def _remember_ids(self, ids):
        """发出去的 message_id 记进本轮账本（回退撤回用，2026-11-04）。

        只在扮演轮里记（`_turn_ids` 非 None）——galgame / 命令回执那些路径
        共用同一个 runner，不能被误当成扮演回复。不是 id 列表（测试桩返回
        条数 int 之类）或空串都跳过。
        """
        if self._turn_ids is None or not isinstance(ids, (list, tuple)):
            return
        for mid in ids:
            if mid:
                self._turn_ids.append(str(mid))

    def can_rollback(self, quoted_ids):
        """引用的 id 里有没有一条正是上一条扮演回复本身。

        这是「回退」的真正闸门：词谁都会打，但只有引用了机器人上一轮的
        消息才算数——只回退一级，退不了更早的。
        """
        return any(str(q) in self.last_turn_ids
                   for q in (quoted_ids or []) if q)

    def recall_last_turn(self):
        """把上一条扮演回发的每条消息撤回（尽力而为）。返回撤回条数。

        撤不回的情况（消息超过时限、合并转发卡片、协议端抽风）只跳过
        不报错——账本回滚是另一条腿，不跟这里绑。账本本身由
        `persona.rollback_last_turn` 负责，撤回只是把聊天记录擦干净。
        """
        ids, self.last_turn_ids = self.last_turn_ids, []
        _save_last_turn(self.session_key, [])
        ok = 0
        for mid in ids:
            try:
                qq_api.delete_msg(mid)
                ok += 1
            except Exception as exc:
                log.info("回退：撤回 %s 没成功（%s），跳过", mid, exc)
        return ok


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
        # SnowLuma 被踢时会推 bot_offline notice，正文里就是掉线原因（tag=tipsTitle、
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
        # 静默告警的心跳：收到的消息（含 SnowLuma 上报的自己发言 = 发送）都算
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
        # 缓存持久化到 state/qq_names.json，重启不丢（见 app/features/qq/names.py）。
        if target == "private" and sender:
            from app.features.qq import names as qq_names
            qq_names.note_private(target_id, sender)

        # ── /管理页（站主私聊专属）─────────────────────────────
        # 拦在 _should_reply 之前：这是零成本直回指令，不该进私聊白名单闸，
        # 也不该进模型队列。非站主 / 群聊由 _maybe_admin_link 静默吞掉。
        if _maybe_admin_link(ev, text, user_id, target, target_id):
            return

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

        # ── 私聊 /agent ↔ /api：赞助用户自己切换生图模式 ──────────
        if _maybe_private_agent_command(ev, text, user_id, target, target_id):
            return

        session_key = _session_key(target, target_id)

        # ── 角色扮演：三条 `#` 命令 + 扮演态的静默窗口 ──────────────
        # 拦在加说话人前缀之前（命令要认整条原文），也拦在下面所有生图逻辑
        # 之前。群里照旧要 @ 才走得到这儿 —— 这里已经在 _should_reply 放行
        # 之后，所以没开「不 @ 也能使唤它」这个口子。
        #
        # 2026-11-02：**群聊也能进扮演态了**，但按人隔离——同一个人在不同群里
        # 是两条线，同一个群里不同人是不同的线（见 `persona._persona_key`）。
        # 群里的尺度由 `_GROUP_NOTE` 压着，而且群里不出图。
        #
        # 2026-11-03：把 `addressed` 传下去。群里手打「@大大怪 #青梅竹马」时
        # `#` 前面还有东西，不剥前缀就认不出命令，整条会落到 direct_gen 被当成
        # 画面需求（实测群友发这个，机器人回「青梅竹马这个主题前面已经画过一张了」）。
        persona_key = persona._persona_key(session_key, user_id)  # noqa: SLF001

        # ── 回退（2026-11-04）：引用我上一条扮演回复发「回退」────────
        # 发错消息秒撤回，但 AI 已经接上了——剧情乱套。撤回是用户自己的事，
        # 这里管的是把 AI 那边擦干净：撤回它的回复、历史删一轮、好感/游戏日/
        # 心情退回这轮之前。拦在 handle_command 之前，因为命令认的是
        # 「引用 + 整词」，词表在 handle_command 的普通命令流里不认它。
        if persona.is_rollback_text(text,
                                    addressed=(at_me or trigger.called(text))):
            # 引用「聊天记录卡片」在多数协议端上报成 reply 段（id 就是卡片自己的
            # message_id，`_deliver` 发卡片时会记进账本）；有的实现把被引用的合并
            # 转发展开成 forward 段，id 也一并认——同一种操作别换个协议端就失效
            # （2026-11-05 用户实测引用卡片回退无效，根因是卡片 id 没记账本）。
            qids = [str(q.get("id") or "") for q in (quotes or [])
                    if q.get("kind") in ("reply", "forward")]
            runner = self._runner_for(session_key, target, target_id)
            _rb_reply = str(ev.get("message_id") or "") or None
            _rb_send = (qq_api.send_group if target == "group"
                        else qq_api.send_private)
            if not runner.can_rollback(qids):
                # 记下到底对不上什么：引用给的是什么 id、账本里有什么。
                # 上一次只回提示、不留证据，排查全靠猜（2026-11-05 补）。
                log.info("回退被拒 %s：引用=%s 账本=%s",
                         persona_key, qids, runner.last_turn_ids)
                _rb_send(target_id, "要回退的话，先**引用我上一条回复**，"
                         "再单独发「#回退」。只能退上一条，退不了更早的。",
                         reply_to=_rb_reply)
                return
            _rb_res = persona.rollback_last_turn(persona_key,
                                                 sender_uin=user_id)
            if not _rb_res.get("ok"):
                _rb_send(target_id,
                         "回不了：" + str(_rb_res.get("error") or "没有可退的轮"),
                         reply_to=_rb_reply)
                return
            _rb_n = runner.recall_last_turn()
            _rb_note = ("撤回了 %d 条消息" % _rb_n) if _rb_n \
                else "消息过了时限撤不回了，但记录已经回滚"
            _rb_send(target_id, "⏪ 已回退上一轮（%s）。重新说吧。" % _rb_note,
                     reply_to=_rb_reply)
            return

        _addr = (at_me or trigger.called(text))
        # 引用的消息 id（2026-11-05）：删档确认要核对「引用的是不是那条警告」。
        qids = [str(q.get("id") or "") for q in (quotes or [])
                if q.get("kind") in ("reply", "forward")]
        cmd = persona.handle_command(persona_key, text, addressed=_addr,
                                     quoted_ids=qids)
        if cmd is not None:
            # 2026-11-03：`#角色扮演` 的规则很长，走「聊天记录卡片」发出去
            # （点开才展开，不刷屏）。其它命令仍是一句话，直接发。
            node_texts = None
            if persona.is_roster_request(text, addressed=(at_me or trigger.called(text))):
                try:
                    # 私聊才带网页入口，群里不带（外链在群聊容易被风控）。
                    site = ""
                    if target == "private":
                        from app.features.qq import friend_site
                        site = friend_site.url()
                    node_texts = persona.roster_nodes(site_url=site)
                except Exception:                # noqa: BLE001
                    log.exception("生成规则卡片失败 %s", session_key)
            elif persona.is_affection_query(text, addressed=(at_me or trigger.called(text))):
                # 「好感」档案（2026-11-03）：两页卡片——档案页 + 最近变化页。
                try:
                    node_texts = persona.affection.detail_nodes(
                        persona.resolve_line(persona_key))      # noqa: SLF001
                except Exception:                # noqa: BLE001
                    log.exception("生成好感档案失败 %s", session_key)
            elif persona.is_achievement_query(text, addressed=(at_me or trigger.called(text))):
                # 「成就」（2026-11-04）：解锁的列出来，没解锁的只留锁。
                try:
                    node_texts = persona.affection.achievement_nodes(
                        persona.resolve_line(persona_key))      # noqa: SLF001
                except Exception:                # noqa: BLE001
                    log.exception("生成成就卡片失败 %s", session_key)
            elif persona.is_status_query(text, addressed=(at_me or trigger.called(text))):
                # 「状态」（2026-11-04 深夜）：整张面板——每行一个数值，
                # 左边当前、右边门槛，够格亮、不够灰。玩家要的是「还差多少」。
                try:
                    _t = persona.affection.panel_text(
                        persona.resolve_line(persona_key))      # noqa: SLF001
                    node_texts = [_t] if _t else None
                except Exception:                # noqa: BLE001
                    log.exception("生成状态面板失败 %s", session_key)
            try:
                if node_texts:
                    nodes = [qq_api.node_segment(t, name=QQ_BOT_NAME, uin=0)
                             for t in node_texts]
                    qq_api.send_forward(target, target_id, nodes)
                else:
                    send = (qq_api.send_group if target == "group"
                            else qq_api.send_private)
                    ids = send(target_id, cmd,
                               reply_to=str(ev.get("message_id") or "") or None)
                    # 删档第一步的警告：把这条消息的 id 记进 pending，
                    # 之后只有**引用它**回确认句才真删（2026-11-05 用户要求）。
                    if persona.is_wipe_request(text, addressed=_addr):
                        persona.note_wipe_prompt(persona_key, ids)
            except Exception:
                log.exception("回角色扮演命令失败 %s", session_key)
                # 卡片发失败就退回纯文字——规则不能因为协议端不支持卡片就没了
                if node_texts:
                    try:
                        send = (qq_api.send_group if target == "group"
                                else qq_api.send_private)
                        send(target_id, cmd)
                    except Exception:
                        log.exception("规则退回纯文字也失败 %s", session_key)
            return

        # ── galgame：`gal 开局` / `gal 结束` / `gal 存档` 这类命令 ──────
        # 2026-11-04 用户要求关闭 gal 模式：`GAL_ENABLED` 为 False 时这里恒为
        # None，`gal xxx` 落到普通聊天链，不再有进入游戏的关键词入口。
        #
        # `addressed` 把「这条消息在叫我」这件事一起传下去：群里发
        # 「@大大怪 gal 开局」时正文可能带着名字（协议端把 at 段转成文本，
        # 或者用户手打了昵称），不剥掉前缀就永远对不上 `gal` 开头。
        gal = (galgame.handle_command(
            session_key, text, addressed=(at_me or trigger.called(text)))
            if GAL_ENABLED else None)
        if gal is not None:
            try:
                send = (qq_api.send_group if target == "group"
                        else qq_api.send_private)
                if gal.reply:
                    send(target_id, gal.reply,
                         reply_to=str(ev.get("message_id") or "") or None)
            except Exception:
                log.exception("回 galgame 命令失败 %s", session_key)
            # 开场的 CG 挂后台出：一张几十秒，等在这儿命令回执就被拖到几十秒后。
            if gal.scene:
                self._runner_for(session_key, target, target_id).start_cg(
                    gal.scene)
            return

        runner = self._runner_for(session_key, target, target_id)
        # 扮演态换成 10 秒窗口（见 SessionRunner.debounce）：按句子聊天时，
        # 1.5 秒会把「他说完一句、停两秒又补一句」切成两轮，回两遍、出两张图。
        # 放在 submit 之前设——_loop 是在 submit 之后才开始 sleep 的。
        runner.debounce = (persona.DEBOUNCE_SECONDS
                           if persona.active_card(session_key) is not None
                           else QQ_DEBOUNCE_SECONDS)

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
        # 带字数：2026-10-17 排查「moss渠道 + 一大段 JSON 没出图」时，日志只截
        # 60 字、看不出原文多长，没法判断是「超长被截断」还是「模型判成聊天」。
        log.info("← %s %s（%s，%d 字）: %s%s", target, target_id, reason,
                 len(text), text[:60].replace("\n", " "), extra)
        runner.submit(
            text, sender, image_urls, quotes,
            at_me=(reason.startswith("被 @") or reason == "私聊"),
            reply_to=str(ev.get("message_id") or ""),
            # 群友点单出图后要 @ 回到他：昵称会改、号不会，所以存号。
            # sender.user_id 与事件顶层的 user_id 是同一个值，取到哪个都行
            # （有些协议端实现只在其中一处给）。
            sender_uin=((ev.get("sender") or {}).get("user_id")
                        or ev.get("user_id")))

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
        # 掉线通知：盯 SnowLuma 的 qrcode.png，机器人要人工扫码时把二维码推到手机。
        # 放在 _probe 之后 —— 它启动时会先探一次活，判断「是不是已经卡在待扫码」。
        notify.start_watcher()
        # 状态后台的心跳源：把本进程的内存状态（谁在排队 / 生图队列 / SnowLuma）
        # 落成 JSON，Flask 那个进程读它。文件停更 = 本进程卡死，后台会标红。
        qq_status.start(self)

        kwargs = {"proxy": None} if _WS_SUPPORTS_NO_PROXY else {}
        if QQ_TOKEN:
            kwargs["additional_headers"] = {"Authorization": "Bearer " + QQ_TOKEN}

        # 两层重连各管一件事，缺一不可：
        #   - 内层 async for 管「连上之后断开」，它自带指数退避重连；
        #   - 外层 while 管「第一次就没连上」—— 这种失败会让 connect 直接
        #     抛异常冒泡出去，内置重连根本轮不到，进程会当场退出。SnowLuma
        #     还没扫码登录时正是这种情况。
        delay = _RECONNECT_MIN
        while True:
            try:
                async for ws in ws_connect(QQ_WS_URL, **kwargs):
                    log.info("已连接 %s", QQ_WS_URL)
                    delay = _RECONNECT_MIN    # 连上了就把退避重置回去
                    # 重启补发（2026-10-17）：上一个进程死掉时「已提交、没投递
                    # 完」的图还躺在 ComfyUI 的 history/output 里，趁刚连上
                    # （能发消息了）把它们捞回来。内部有闩，只会启动一次；
                    # 后台线程跑，补发要等 ComfyUI 出图也不会挡住收消息。
                    image_jobs.resume_pending()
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

    两个适配层同时连着 SnowLuma 的 WS 时，同一条 QQ 消息会被两个进程各处理
    一遍 —— 同一个会话里回两遍，而且两份上下文会互相覆盖。Windows 的文件
    锁随进程结束（包括被强杀）由内核自动释放，所以不用担心残留锁文件。

    拿不到锁文件本身（如目录只读）时不拦启动，只记一条警告。
    """
    global _SINGLETON_HANDLE
    if msvcrt is None and fcntl is None:
        return True
    path = os.path.join(BASE_DIR, ".qq_bot.lock")
    try:
        handle = open(path, "a+b")
    except OSError as e:
        log.warning("无法创建锁文件 %s（%s），跳过单实例检查", path, e)
        return True
    try:
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _SINGLETON_HANDLE = handle          # 持有引用，避免被 GC 提前关掉

    # 把 PID 落到 `.qq_bot.pid`，给「重启QQ机器人.bat」精确结束**这一个**进程用。
    # ⚠️ 它**不能**按窗口标题杀：本机这些窗口是 Windows Terminal 托管的，一个
    # WindowsTerminal.exe 里挂着好几个标签页（实测 QQBOT-ADAPTER 和 SNOWLUMA
    # 是同一个进程，标题随当前标签页变），按标题杀会把协议端一起端掉——那就得
    # 重新扫码了。第一行是自己，第二行是父进程（`cmd /k` 起的，结束它才能把
    # 那个标签页收掉）。
    try:
        with open(os.path.join(BASE_DIR, ".qq_bot.pid"), "w") as f:
            f.write("%d %d\n" % (os.getpid(), os.getppid()))
    except OSError as e:
        log.warning("写 PID 文件失败（%s）——「重启QQ机器人.bat」会退回按连接找进程", e)
    return True


def _drop_pid_file():
    """优雅退出时删掉 PID 文件。

    内容第一段不是自己就别动——可能已经是新实例写的了（老进程收尾慢于新进程
    启动时会发生）。被 taskkill /F 强杀时这个函数根本不会跑，留个死 PID 也不
    要紧：「重启QQ机器人.bat」杀之前会先确认那个 PID 还是 python.exe。
    """
    path = os.path.join(BASE_DIR, ".qq_bot.pid")
    try:
        with open(path) as f:
            parts = f.read().split()
        if parts and parts[0] == str(os.getpid()):
            os.remove(path)
    except (OSError, ValueError):
        pass


def main():
    # 控制台 + logs/qq_bot.log（轮转）。模型调用（[llm]）和降级（[chain]）现在
    # 都走 logging，所以窗口滚动 / 重定向都吃不掉它们。
    logsetup.setup("qq_bot")
    # 任务存档目录（2026-12-05）：QQ 层的排队任务写 `state/processing/qq`，
    # 和 5174 的 `web` 分开。必须在任何 enqueue / resume_pending 之前设好，
    # 否则重启恢复会去读网页那层的目录。
    try:
        from app.features.image import queue_store
        queue_store.set_proc("qq")
    except Exception:                              # noqa: BLE001
        log.exception("设置任务存档目录失败")
    if not QQ_AGENT_ID:
        log.error("QQ_AGENT_ID 为空，先配好 .env 再启动")
        return
    if not _acquire_single_instance():
        log.error("已有 QQ 适配层在运行，本次退出。"
                  "要重启请先结束旧进程，或改用 一键启动QQ机器人.bat")
        return
    try:
        from app.features.image import remote_3060
        remote_3060.prewarm_client()
    except Exception:                              # noqa: BLE001
        log.exception("3060 WS 预热启动失败")
    try:
        asyncio.run(QQBot().run())
    except KeyboardInterrupt:
        log.info("已停止")
    finally:
        _drop_pid_file()


if __name__ == "__main__":
    main()
