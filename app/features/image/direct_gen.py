#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直达生图管道（2026-10-04，10-05 两次扩版）。

动机：agent 路径一轮动辄几万 token（系统头 + 历史 + 工具协议 + 多轮循环），
而「@我 画一只猫」这种请求本质只需要一次轻量转译。这条管道用**一次 LLM 调用**
把请求转成 {渠道, 提示词}，代码直接入队——整轮不过 agent。

⚠️ 2026-10-05 晚用户拍板（原话）：「**ai 必须参与决策，绝对不能绕过 ai**！
不要代码层面去做各种解析适配，我现在的 token 完全可以做到 ai 直接判断，
匹配关键词 nai，然后把 nai 需求和用户要求需要调用 nai 告诉 ai 即可」。
据此的硬约束：
- **提示词一律由 AI 产出**。代码里不存在「英文提示词原样入队」「引用抽英文段
  直通」「成品串原样透传」这类零转译旁路——它们既是绕过 AI，也是正文被正则
  改坏的现场（`1girl, soft lighting` 被判成 anima_soft，soft 还被删掉）。
- **代码只做关键词匹配**：认出开头的渠道/档位/画风词 → 映射成一个渠道 id →
  连用户原文一起交给 AI（`_translate`）。正文一个字不碰。

结构（2026-10-05 23:xx 三改：**删掉「命中触发词就回菜单」的自动兜底**）：
- 用户**明确**要菜单（「菜单」「/菜单」「help」）→ 写死常量，零 LLM。
  **其余一切纯文本轮一律交给 AI 判意图**——要画图就出 prompt 入队，是聊天/
  提问就把 `reply` 发出去。没有菜单兜底了（用户原话：「AI 识别用户的意图…
  不要搞这个菜单触发了！别人艾特大大怪，大大怪给他一个回复」）。
- 渠道词（「三档,glss,初音未来」「默认初音未来」「NAI，…，三档」）→ **代码
  正则先抽渠道**，**优先级 = 位置**（用户拍板：谁靠前谁赢，不按类型排序）；
  画风词打错/没打 → 该档默认 clear。抽出来的渠道作为 `chan_hint` 明写给 AI。
- 纯文本轮（裸 @ + 描述 / 画图动词 / 聊天 / 提问 / 私聊裸英文）→ 一次
  `_translate`（AI 判渠道 + 判意图 + 写提示词，或直接回话）。
- 引用正文 + 只打渠道词（「大大怪 三档」引用一条带提示词的消息）→ 引用
  正文当描述，走锁定渠道扩写（引用正文原样交给 AI，不再抽英文段）。
- 带 `::` 权号的**成品串** → 也过一次 AI，权号/画师串规则写在唯一模板里；
  渠道点名词优先，两边都判不出 → 回问，绝不静默落默认档。
- 引用生图回执 +「再来一张 / 重跑一版」→ **交给 AI 判**（2026-10-17 删掉
  关键词早退）：账本里那张图的真提示词 + 会话最近一次生图当**事实**写进模板，
  由模型决定原样重跑还是顺手改一处。
- 引用图 + @（没别的说）→ **反推提示词**发回去，不生成；引用图 + 档位
  （「三档」，或「快档 基于图片帮我生成」这类空话）→ 反推后直接生成；
  引用图 +「帮我生成这个 / 跑一下这张图」（没渠道）→ 默认档反推后重画。
- 引用图 +「反推提示词」（`_REVERSE_RE`，零 AI，2026-10-07 用户拍板）→
  **识图模型用自己那份提示词（`_TAGS_PROMPT`）出英文混合式提示词、原样发**，
  不经过主人设、不经过改图管道。这是"识图先出词、文本模型只负责递"的落点。
  （形态 2026-10-26 从「纯 tag」放开到「标签 + 短语」，理由见 `_TAGS_PROMPT`。）
- 引用图 + 意见 → 改图，**一律真识图**（2026-10-05 用户拍板：账本里存的是
  当时那句提示词，和画面实际内容可能已经对不上——背景改透明那次没看图，
  出图就不是用户要的）。一次带图调用，账本提示词只当「最可信旁证」写进
  prompt，不再作唯一事实来源。**垫不垫图由模型判**（2026-10-06 用户拍板，
  原话：「什么出现图生图、垫图、改图、重绘，这个硬编码给我去掉就行了，改成
  让 AI 它自己去判断」）：代码不再扫原话认机制词，模型输出的
  `source_image` 字段决定这一轮入队垫哪张图。**引用图本身不要求垫图**
  （2026-10-11 口径：明说「图生图 / 照着画 / 复刻」这类才垫；只是提需求 =
  改词重画），文案口径写死在 `_REVISE_TEMPLATE` 的【图生图】段。
  模型判「不是修改请求」
  （夸奖、闲聊）时**照旧把反推发回**（2026-10-07 改：原先关键词轮静默吞轮，
  会把一段已生成好的反推整段丢掉——群 1103174141 实录）。引用图 + @ / 档位 /
  「生成这个」仍优先用账本提示词（零调用）。
- 引用消息但没渠道词（「生图」「这词什么意思」）→ 也交给 AI：引用正文和
  用户原话合并成一条描述喂 `_translate`，AI 自己决定是照着画还是答话。
- **agent 已退场（2026-10-05 用户拍板）**：@ 轮要么走工具要么回话。
  唯一放行（decide 返回 None）是总开关关闭（ENABLED=False）、主动接话轮
  （voluntary）、裸 @/空消息、以及转译调用失败。

⚠️ **2026-10-05 23:xx 用户再次拍板，转译模板合并成唯一一条**（原话）：
「提示词的构成就是：人设是什么？你是一个绘图 AI；第二段就是这是你的工具列表，
500~600 字，简单写清楚它有什么工具；第三段是用户的历史对话；最后一个就是最近
的用户需求，就这么简单。」「我一直想通过硬编码指令的方式去调用生图工具，但我
错了——AI 本身就能胜任整个工作，我们本末倒置了。」

据此：`_TRANSLATE_TEMPLATE` / `_LOCKED_TEMPLATE` / `_WEIGHTED_LOCKED_TEMPLATE`
/ `_WEIGHTED_JUDGE_TEMPLATE` 四条模板**全部删除**，只剩 `_MASTER_TEMPLATE`
（人设 + 两个工具 + 渠道清单 + 历史 + 用户原话）。**不再按渠道注入专属规则。**
`_translate` 现在返回三态：`{skill,prompt}` 生图 / `{reply}` 聊天 / `None` 失败。
"""
import difflib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager

from app.features.image import random_tags
from app.features.qq import trigger
from app.integrations import llm
from app.features.qq import api as qq_api
from app.features.image import jobs as image_jobs
from app.features.image import log as image_log
from app.config import IMAGE_DEFAULT_SKILL, NAI_VISIBLE, QQ_GROUP_KEYWORDS
from app.features.chat.confirm_gate import _ATTRIBUTION_RE
from app.core.skills import list_skills, load_skill

log = logging.getLogger(__name__)

# 总开关（.env DIRECT_GEN=0 可关）：管道只影响「@ + 画图动词」的轮，关掉后
# 全部落回 agent。测试里用 mock.patch.object(direct_gen, "ENABLED", False)
# 关——不然跑真实 _run_turn 的用例会截胡，甚至真调转译 API。
ENABLED = os.getenv("DIRECT_GEN", "1") == "1"

# 前置搜索（.env DIRECT_SEARCH=0 可关）。
#
# 开：转译之前把**用户完整原话**交给 `search_agent`，由它自己判断查什么
#     （标签库 search_tags + 必要时 web_search 核对出处），拿回一份 ≤2000 字
#     资料塞进模板。解决两个问题：**角色不对**、**提示词不符合要求**。
# 关：完全走老路，一个字都不多花。
#
# 关掉它的场景：搜索 Agent 出问题要紧急熔断、或者想对比「有没有搜索」的
# 效果差。关掉后 _translate 的模板里那一格是空的，模型按自己的判断写。
# 成本（实测）：搜索 Agent 约 1,254 token/张（2 轮），500 张/天约 80 万，
# 占 600 万文本额度的 13%。2026-11-02 资料上限 600→2000 字后，进转译那一段
# 的 input 会变长，账单重开/提额后要重新量一次。
SEARCH_ENABLED = os.getenv("DIRECT_SEARCH", "1") == "1"

# ⚠️ 2026-11-02：`DIRECT_SEARCH_AGENT`（只开 LLM 补漏层、保留免费定点抽取的
# 中间态）**已删除**。用户当天拍板拆掉「代码定点抽取作前置」——完整原话交给
# 搜索 Agent，查什么由模型自己判断（理由见 `_prefetch_search` 的说明）。
# 只剩一层之后这个中间态没有意义了；要省钱就整条 `DIRECT_SEARCH=0` 关掉。
# `.env` 里那行 `DIRECT_SEARCH_AGENT=1` 留着也无害，代码不再读它。

# ─── 渠道清单 ────────────────────────────────────────────
# hd 渠道是「档位_画风」的组合命名（skills/ 下真实存在）；其余是固定渠道名。
# 别让这个集合和 skills/ 目录漂移：_allowed_skills() 每次现场核对目录，
# 对不上的（被屏蔽/新增）以目录为准加减。
# 2026-10-07 用户拍板：anima 族的**快档 / 最小档 / 二档全取消，只剩三档**
# （`hd_3_<画风>`，末尾带 2x 像素放大 → 3072×4608）。原话：「取消 anima 的快档、
# 普通、二档，只留一个三档，到时候就是你说 anima，就跑三档加上 x2 像素」。
# 12 个旧目录**原地保留、只是被屏蔽**（`app/skills.ARCHIVED_SKILLS` →
# `list_skills()` 不再吐它们，但 `load_skill` 照样能加载，i2i 重绘骨架要用）。
# `_allowed_skills()` 现场扫目录后自然只剩这 4 个。
_HD_TIERS = ("3",)
_HD_STYLES = ("clear", "curvy", "gloss", "soft")
_FIXED_SKILLS = ("image_gen_v1", "image_gen_v1_hires", "nffa",
                 "cunny", "miao", "qwen_image_v1", *image_jobs.NAI_SKILLS)
# 内部渠道（2026-11-13）：目录名 `_` 开头、不对外点名，但能被代码点中
# （`_parse_channel` 认「随心配」→ `_anima_random`）。`list_skills()` 会跳过它们，
# 所以 `_allowed_skills()` 里要单独按磁盘实况放行，否则点名后被静默降级成默认档。
_INTERNAL_CHANNELS = ("_anima_random",)
# 默认单图渠道（与 generate_image.py 里那个 T2I 默认常量同一个值）：**既是**
# 「用户没点名渠道」时的默认出图方式（判据在 `_translate` 末尾），**也是**单张
# 那几条路的落点——改图（`_revise` 判不出渠道）、随机口令、`/直通`、还有
# 「默认」这个老档位词。
#
# 2026-10-17 用户拍板翻回来：「帮我把 silver 作为默认渠道吧，现在这个 anima多图
# 效果太差了」——2026-10-16 那天曾把默认换成 anima多图 3 张，实测画质不行。
# ⚠️ anima多图 没下架，原话点名仍走它的专路（`_ANIMA_MULTI_RE`）。
# ⚠️ 改默认渠道**必须同时改模板**：`_MASTER_TEMPLATE` / `_REVISE_TEMPLATE` 里
# 只要还写着「默认渠道 = 某某」，模型就会**主动填 skill**，`if not skill` 那条
# 默认分支永远走不到，代码改了等于没改。
#
# silver / jank 不进 `_FIXED_SKILLS`，由 `_allowed_skills()` 现场扫 skills/ 目录放行。
_FALLBACK_SKILL = IMAGE_DEFAULT_SKILL

# 图生图（模型填了 `source_image: 1`）却判不出渠道时的落点（2026-10-17）。
# 只给**垫图**兜底用：溯源不到原渠道、模型也没填渠道时才落这里；不垫图（改词重画）
# 仍落 `_FALLBACK_SKILL`。溯源成功的改图优先沿用账本原渠道，不默认 Qwen。
# ⚠️ 模板里写着「没有原渠道就填 qwen_image_v1」，模型通常自己会填，这条兜底只管它漏填。
_I2I_FALLBACK_SKILL = "qwen_image_v1"

# 与 generate_image.py 的 `_I2I_SKILLS` 保持一致：只有这三条骨架真接垫图。
_I2I_SKILLS = ("qwen_image_v1", "qwen-restore", "krea2-jiguang", "sty-qinggan")
_I2I_INTENT_RE = re.compile(
    r"图生图|i2i|垫图|在这张(?:上|图上)?改|照着画|复刻|改这张|"
    r"这张图改|原图改|重绘这张|基于这张|以这张为底", re.I)
_RESTORE_INTENT_RE = re.compile(r"修复|修清楚|去糊|去噪|修图|高清修复", re.I)


def _i2i_guard(text, skill, source_image):
    """模型误填垫图标记时，按明确改图意图和渠道白名单兜底。

    只靠模型 `source_image=1` 不够：弱模型看到引用图就会把“参考画面”误判成
    “在原图上重绘”。没有明确改图意图，或渠道没有 i2i 骨架，都清掉垫图标记。
    """
    if not source_image:
        return False
    if skill and skill not in _I2I_SKILLS:
        log.info("[direct] 忽略模型垫图标记：渠道 %s 不在 i2i 白名单", skill)
        return False
    if not (_I2I_INTENT_RE.search(text or "") or _RESTORE_INTENT_RE.search(text or "")):
        log.info("[direct] 忽略模型垫图标记：原话没有明确改图/修复意图")
        return False
    return True


def _allowed_skills():
    allowed = set(_FIXED_SKILLS)
    allowed.update("hd_%s_%s" % (t, s) for t in _HD_TIERS for s in _HD_STYLES)
    # 以 skills/ 目录实况校正：目录里没有了就剔除（防屏蔽后照发）。
    # ⚠️ NAI 是**虚拟渠道**（image_jobs 云分支，skills/ 下没有目录），
    # 不参与目录核对，否则永远被误杀。
    try:
        present = set(list_skills())
        # 用户自定义的生图渠道（silver / jank 这类）落进 skills/ 就是可用渠道，
        # 不用再写死进 _FIXED_SKILLS——否则 AI 即使被告知这两个渠道、传了
        # skill=silver，也会被下面这层（out_skill not in _allowed_skills）静默
        # 降级成默认档，等于白告诉 AI（2026-10-06 实录：silver 和泉纱雾 被画成
        # hd_3_clear）。只收「磁盘上存在且确为 生图 类」的目录，避免把写作类
        # skill 当生图渠道放行。
        for sk in (present - allowed - set(image_jobs.NAI_SKILLS)):
            sd = load_skill(sk)
            if sd and sd.get("kind") == "生图":
                allowed.add(sk)
        # 仍以磁盘实况收口：写死名单里目录已被删的渠道剔除（防点名已屏蔽渠道
        # 还去 enqueue 报「找不到 workflow」）。NAI 是虚拟云端渠道，不参与核对。
        allowed &= present | set(image_jobs.NAI_SKILLS)
    except Exception:
        log.exception("list_skills 失败，渠道校验跳过目录核对")
    # 内部渠道（2026-11-13）：目录名 `_` 开头 → `list_skills()` 故意跳过（不对外
    # 点名、不进管理页/计数），但它们**能被代码点中**（`_parse_channel` 认
    # 「随心配」→ `_anima_random`）。若不加回白名单，`_translate` 末尾的
    # `out_skill in _allowed_skills()` 校验过不了，会把它当「不存在的渠道」静默
    # 降到默认 silver（2026-11-13 实测：anima随心配 出的是 silver）。这里按磁盘
    # 实况单独放行——目录在、kind=生图 才算数，删了目录就自动失效。
    try:
        for _sk in _INTERNAL_CHANNELS:
            _sd = load_skill(_sk)
            if _sd and _sd.get("kind") == "生图":
                allowed.add(_sk)
    except Exception:
        log.exception("内部渠道放行失败，跳过")
    return allowed


# ─── sty 风格渠道族（2026-12-04 补回 AI 提示词）─────────────────────────
# 病根：这 36 条渠道批量落进 skills/ 与 `_allowed_skills()` 白名单后，**只走了
# 代码层**，没回填到给模型看的《渠道对照表》（`_MASTER_TEMPLATE` 的「三、
# 渠道对照表」里 `sty-` 一个字都没有）。12-02 拆闸后模型自己填 skill，它翻不到
# 这些 id，于是「来一张外国小萝莉的图片sty-caramel」被画成 `hd_3_curvy`
# （2026-12-04 群 1103174141 实录）。
#
# 为什么不把 36 条常驻进模板：实测最坏渲染 10325 字，预算 10500，余量只有
# 175 字；36 条光 id 就要 430+ 字。硬塞会当场撑破
# `test_prompt_budget_with_a_named_channel`，而且 36 条挤在本来就长的表里
# 只会稀释注意力。所以：模板里常驻**一句族说明**（让模型知道有这一族），
# 命中时才**精确补出那一条**（id + 中文名当事实，填不填仍由模型判）。
#
# ⚠️ 命中提示只是**事实**，不是硬路由（用户铁律：代码不替模型拍板渠道）。
# 措辞写的是「若他在点名渠道就照抄，只是形容颜色就忽略」。
_STYLE_CHANNEL_CACHE = []


def _style_channels():
    """`_allowed_skills()` 里的 sty-* 渠道：[(id, 中文名)]，按 id 排序。

    取一次就缓存：目录只在重启后才会变（新渠道不重启本来就认不到，
    见 `_FIXED_CHAN_RE` 那段注释），不必每条消息重读 36 个 skill 文件。
    """
    if _STYLE_CHANNEL_CACHE:
        return _STYLE_CHANNEL_CACHE
    out = []
    try:
        for sk in sorted(s for s in _allowed_skills() if s.startswith("sty-")):
            sd = load_skill(sk) or {}
            out.append((sk, (sd.get("label") or "").strip()))
    except Exception:
        log.exception("sty 渠道清单构建失败，按空处理")
        return out
    if out:
        _STYLE_CHANNEL_CACHE.extend(out)
    return out


# ─── MOSS 画风库编号渠道（2026-12-19）────────────────────────────────
# 站主 MOSS 画风库的每条画风同步成一个固定渠道（`tools/sync_moss_style_channels.py`）：
#   rs-01…（moss-rs / RS-MOSS）· gf-01…（moss-qunyou / MOSS 官方版）·
#   yume-01…（moss-yume / YUME）
# 和 sty-* 一样不逐条常驻模板：模板里只有一句族说明，原话点到编号时由
# `_style_channel_hint` 精确补出「编号（首行简介 = 编号 · 画风库名/组合）」。
# ⚠️ 编号里带连字符，`_SKILL_ID_RE` 天然能认成渠道词（进白名单后 QQ 点名可锁定）。
_MOSS_STYLE_PREFIXES = ("rs-", "gf-", "yume-")
_MOSS_STYLE_RE = re.compile(
    r"(?<![0-9a-z_-])((?:rs|gf|yume)-\d{2,})(?![0-9a-z_-])")
_MOSS_STYLE_CACHE = {}


def _moss_style_channels():
    """现役的 MOSS 画风库渠道 {id: 首行简介}。

    取一次就缓存（目录只在重启后才会变，和 `_style_channels` 同口径）。
    """
    if _MOSS_STYLE_CACHE:
        return _MOSS_STYLE_CACHE
    try:
        for sk in sorted(_allowed_skills()):
            if not sk.startswith(("rs-", "gf-", "yume-")):
                continue
            sd = load_skill(sk) or {}
            desc = ""
            for line in str(sd.get("skill_md") or "").splitlines():
                if line.strip().startswith("# "):
                    desc = line.strip()[2:].strip()
                    break
            _MOSS_STYLE_CACHE[sk] = desc
    except Exception:                                  # noqa: BLE001
        log.exception("MOSS 画风渠道清单构建失败，按空处理")
    return _MOSS_STYLE_CACHE


def _style_channel_hint(text):
    """原话里点了 sty 渠道（英文 id 或中文名）/ MOSS 画风库编号渠道 → 事实提示。

    返回 "" 表示没点名，模板保持原样（不吃预算）。
    贴句尾、没空格也算（实录就是「图片sty-caramel」这么打的）。
    """
    raw = str(text or "")
    if not raw.strip():
        return ""
    norm = re.sub(r"\s+", "", raw).lower()
    hits = []
    for cid, label in _style_channels():
        if cid in norm or (label and label in raw):
            hits.append((cid, label))
        if len(hits) >= 4:
            break
    if len(hits) < 4:
        moss = _moss_style_channels()
        for cid in _MOSS_STYLE_RE.findall(raw.lower()):
            if any(c == cid for c, _ in hits) or cid not in moss:
                continue
            hits.append((cid, moss[cid] or cid.upper()))
            if len(hits) >= 4:
                break
    if not hits:
        return ""
    lines = "、".join("%s（%s）" % (c, l) if l else c for c, l in hits)
    return ("\n原话点了风格渠道：%s。是点名就原样填进 `skill`，别留空也别换别的渠道"
            "（只是形容颜色 / 质感才忽略）。\n" % lines)


_MENU_RE = re.compile(r"^\s*[\/／!！]?\s*(菜单|帮助|帮助菜单|help|指令)\s*$",
                      re.I)
# 详细使用指南：带斜杠的「/菜单」或「使用指南」。裸「菜单」仍是短菜单——
# 2026-10-05 用户拍板：日常场景短菜单就够，详细版给主动要的人。
_GUIDE_RE = re.compile(
    r"^\s*(?:[\/／]\s*菜单|使用指南|详细指南|详细使用指南|使用说明|帮助指南)\s*$",
    re.I)
# 「自定义预设」= 列公开预设池（2026-10-30）。**关键词命中即可**（同日二修，
# 用户口径：「群友有时候会打错字，我们说『自定义预设』都默认触发」）。
# 原先要求带斜杠 + 整句精确，实测群里没人那么打字，等于没这功能。
# 走确定性查库、零 LLM：40 个名字让模型背一遍既费 token 又可能写错。
_PRESET_CMD_RE = re.compile(r"自定义预设")

# 「预设网页」= 要群友页的网址（2026-10-30 用户拍板，同日二修放宽）。
# **关键词命中即可**：不打斜杠、句子里顺带提到都触发。代价是「预设网页打不开」
# 这类也会直回地址——但那正是用户要的效果（宁可多回一句，也别让群友卡在
# 「怎么打都不对」上）。**这条要排在 `_PRESET_CMD_RE` 前面**：两句同时出现时
# （「自定义预设网页」），指向地址比甩一张名单更像他要的。
# 群聊里只回「私聊我发你」——虽然进页面要 QQ 号 + 私聊验证码、陌生人本来就
# 进不去，也没必要把入口挂在群里（管理员拍板的选项）。
_PRESET_WEB_RE = re.compile(
    r"预设网页|画图网页|群友页|预设地址|群友网址")

# 「/画廊」= 要画廊的网址（2026-11-01 用户拍板）。**和上面几条不一样：
# 必须带斜杠，且要顶在句首**。理由是「画廊」这两个字在群聊里太常见
# （「这个画廊不错」「P站画廊」），纯关键词命中等于每聊一次就甩一次链接；
# 而斜杠本身就是「我在打指令」的信号，代价只是群友要记得打符号——用户
# 自己选的这条。
# 因为斜杠已经把误触挡住，这条**不再过 `trigger.called` 那道闸**（群里
# 不用 @ 也不用喊名字），和 `/直通-` 前缀同理：符号即命令。
# 链接就是把群友页根地址拼上 `/gallery`——画廊和预设页同一个站点、同一套
# 登录态，不另起服务。
_GALLERY_RE = re.compile(r"^\s*[\/／]\s*画廊")
# 「/工作台」= 新界面（聊天优先的 workspace，2026-11-25 用户加的）。
# **必须和 /画廊 分开**：三个入口各有各的落地页——
#   画廊   → 作品墙（自定义预设 / 提示词工坊 / 角色扮演 / 漫画台 / 小说模式 都在那边）
#   漫画台 → 群友版漫画台
#   工作台 → 新界面 chat
# 以前 /画廊 和 /漫画台 都甩到 /workspace/，等于三个入口指一个地方，用户
# 2026-11-25 纠正过。这条与它们同口径：斜杠即命令、不过 addressed 闸。
_WORKBENCH_RE = re.compile(r"^\s*[\/／]\s*工作台")
# 「/换装」= 双图换衣服/换姿势网页（2026-11-11）。同样斜杠即命令、不用 @；
# 回的是带 HMAC 令牌的 /outfit 链接（令牌含来源会话 + 过期，免登录）。
# 与 `_GALLERY_RE` 一字不差地挂在 decide 的零成本直回段，正则两份要同步。
_OUTFIT_RE = re.compile(r"^\s*[\/／]\s*换装")
# 「/漫画台」= 群友漫画工作台地址（2026-11-11）。同样斜杠即命令、不用 @、
# 零 LLM 直回隧道地址；门控解锁（?from=qq）跟 /画廊 同一套（见 friend_app._gate）
# 地同口径，正则三份要同步。
_COMIC_STUDIO_RE = re.compile(r"^\s*[\/／]\s*漫画台")
# 「/存预设」「/预设列表」**已下线**（2026-11-25 用户拍板：「入口提示注释掉，
# 指令也一起注释掉」「就发斜杠纯预设也没有反应」）。正则一并注释，和下面入口
# 判定那四行对应——只注释一半会留下一个没人用的正则，下次改的人还得猜它到底
# 还生效不生效。用户：「之前随心配其实没人用……现在自定义预设其实根本就没有人
# 存，大家伙都是在用那几个常用的」。
# _SAVE_PRESET_RE = re.compile(r"^\s*[\/／]\s*存预设\s*([^\s]+)")
# _LIST_PRESET_RE = re.compile(r"^\s*[\/／]\s*预设列表")
# 「/跑图台」= 随心配预设面板网页（2026-11-13）。斜杠即命令、不用 @、
# 零 LLM 直回带令牌的链接（与 /换装 同口径：令牌含来源会话 + 过期，免登录）。
_RUNBENCH_RE = re.compile(r"^\s*[\/／]\s*跑图台")

# ─── 私聊兜底：不打斜杠也认（2026-11-15 用户要求）─────────────────────
# 起因：群友以为「/」是可选的，私聊里只打「画廊」「跑图台」永远不生效。
# 11-15 当天实录五次：07:17「画廊」、14:58「跑图台」、17:31「发画廊」、
# 17:33「画廊 指令」、18:53「大大怪发  画廊」——机器人每次都回「我这边
# 没有这个功能」，群友绕了六分钟才在 17:34:31 打对「/画廊」。用户原话：
# 「他们以为/不是必须的，这个是操作习惯的问题」。
#
# **只做私聊**：群里「画廊」两个字太常见（「这个画廊不错」「P站画廊」），
# 放开等于每聊一次甩一次链接。群聊的判定与免 @ 白名单仍只认斜杠（qq_bot
# 那份 `_GALLERY_RE` / `_OUTFIT_RE` / `_COMIC_STUDIO_RE` 一个字没改）。
#
# 三道限制（用户 2026-11-15 拍板）：
#   1. 本轮带图 → 不劫。带图说「换装」是「把这件衣服换上去」的改图需求，
#      不是要网页；11-15 08:06 那条裸「换装」就是被当成生图提示词跑了一张图。
#   2. 去掉空白标点后 ≤10 字：真人打字全是「画廊」「发画廊」「画廊 指令」
#      这种短句；一整段话里顺带提到不算。
#   3. 关键词必须落在前 5 个字内：「帮我把这张图换装一下」这种改图需求落在
#      第 6 个字之后，不劫。
_PRIVATE_ENTRY_KW = (
    ("runbench", "跑图台"),
    ("workbench", "工作台"),
    ("outfit", "换装"),
    ("gallery", "画廊"),
)
_PRIVATE_KW_MAX_CHARS = 10
_PRIVATE_KW_HEAD_CHARS = 5
_KW_STRIP_RE = re.compile(
    r"[\s，。！？、,.!?~～…·:：;；\"'“”‘’()（）\[\]【】{}<>《》_\-—]+")


def _private_entry_kw(text, has_image=False):
    """私聊里不打斜杠的入口词。命中返回 'gallery' / 'outfit' / 'runbench'。

    判据与来历见上方 `_PRIVATE_ENTRY_KW` 注释；**群里恒返回 None**，群聊的
    斜杠命令不走这里（由 `_GALLERY_RE` 那三条正则自己管）。
    """
    if has_image:
        return None
    if qq_api.current_context()[0] != "private":
        return None
    flat = _KW_STRIP_RE.sub("", text or "")
    if not flat or len(flat) > _PRIVATE_KW_MAX_CHARS:
        return None
    hits = [(flat.find(word), key) for key, word in _PRIVATE_ENTRY_KW
            if word in flat]
    if not hits:
        return None
    pos, key = min(hits)
    return key if pos < _PRIVATE_KW_HEAD_CHARS else None


# 生图意图粗判（画图动词）。「生成」后面 0~4 字内接「图」才算，避免
# 「生成一下总结」误中。
_INTENT_RE = re.compile(r"画|绘|来张|来一张|来幅|生成.{0,4}图|图.{0,2}一[张幅]")
# ⚠️ 「再来一张 / 重跑 / 换种子」这条**关键词早退已删**（2026-10-17 用户
# 拍板「让 AI 自己去判断如何做」）。原来这里有个 `_AGAIN_RE`，命中就零调用
# 直出上次的提示词，两处（`_revise` 开头、`decide` 的渠道词之前）都在用。
# 别再加回来：它替用户决定「这是重跑、不是改」，而且判据依赖进程内
# `_LAST_JOB`（bot 重启即空）。现在由 AI 判，事实由账本 + `{recent}` 提供。
# 引用正文里的噪音：菜单和生图回执不能当提示词用。
_NOISE_QUOTE_RE = re.compile(r"HT-\d{8}|任务已提交|生图完成")
_RECENT_NOISE_RE = re.compile(r"^🎨|任务已提交|生图完成|HT-\d{8}")
# 2026-11-18 用户拍板：最近对话只留**最近 5 条用户消息**，AI 侧一条都不喂
# ——它只是生图机器人，不需要看自己前面回了什么。上一张的渠道和提示词
# 改由独立的【上一张】（`_last_job` + 账本兜底）提供，不再塞进【最近对话】。
# 历史理由（2026-10-16 实测）：AI 自己的拒绝话术一旦回喂，下一轮会照着继续拒；
# 所以 AI 侧纯文本回话一律不喂。`[直达漫画]` 的中文 brief 也不能回喂（会被
# 逐字抄成下一轮 brief）。现在连 `[直达生图]` 也不进最近对话了，指代由
# 【上一张】负责。
# 引用块里的**占位符**：图片取不到 url（"​[图片]"）、下载失败（"（图片）"）、
# get_msg 拉不到被引消息（"[引用的消息无法读取]"——引用机器人自己发的回执
# 就是这种）。2026-10-05 02:59 实录：占位符被当提示词喂进转译，9B 把最近
# 对话里的旧 tag 原样抄出来，生成与引用毫无关系。一律当「没有引用」处理。
_PLACEHOLDER_QUOTE_RE = re.compile(
    r"^\[[^\[\]]{0,14}(?:图片|表情|无法读取)[^\[\]]{0,14}\]$"
    r"|^（(?:图片|表情)）$"
    r"|（没有可读内容）|无法读取")
# **自己发的**纯图消息：正文只剩「[图片]」占位符（qq_api 把图片 CQ 转译成
# 这个），一张或多张连排、可有空白。2026-10-05 用户拍板：只发图、没给任何
# 生图指令 = **绝不跑图**——归一成空文本走「空文本+图 → 反推」分支。
# 16:33 私聊实录：占位符被当成真话掉进 _revise 改图管道，识图完直接入队
# 生图了。真实意见（「改成猫」「三档」）不受影响——占位符后面有字就不归一。
_IMG_ONLY_RE = re.compile(r"^\s*(?:\[图片\]\s*)+$")

# ─── 渠道解析（代码直判，LLM 不再碰渠道） ─────────────────
# 档位是最核心的关键词；画风词是可选项。用户口径（2026-10-05）：档位打了、
# 画风词打错或没打 → 按该档默认画风 clear。
# 2026-10-07 只剩三档，所以**所有档位词一律映射到 "3"**：用户还在说「二档 /
# 快档 / 一档」时按用户口径「当没说过、照跑三档」。词照旧从正文里抠掉，
# 不许漏进提示词。
# `anima` 也当「档位词」用——用户原话「你说 anima，就跑三档加上 x2 像素」，
# 它与「三档」完全等价，后面可跟画风词（`anima soft` → hd_3_soft）。
# ⚠️ 它是这里面**唯一**的 ASCII 词，必须带边界：danbooru 标签和模型名里到处
# 是下划线连词（`miaomiaoRealskin_anima13`），不挡就会从中间误命中。
_TIER_MAP = {"三档": "3", "3档": "3", "二档": "3", "2档": "3",
             "快档": "3", "一档": "3", "1档": "3", "anima": "3"}
_TIER_RE = re.compile(r"(三档|二档|一档|快档|[123]档|默认"
                      r"|(?<![0-9A-Za-z_])anima(?![0-9A-Za-z_]))", re.I)
# 出图方向词（2026-10-07 加）：**指令词，不是画面内容**。在这里从「给 AI 看的
# 正文」里抠掉，免得模型把它当描述写进提示词（中文写进英文 tag 串就是垃圾）。
# ⚠️ 判据**不在这儿**——`image_jobs.turn_is_landscape()` 读的是本轮**原话**
#    （`qq_api.current_turn_text`），所以抠掉不影响横屏生效。
# 只认这三个明确的词；「横向」「横的」不认——它们太容易出现在正常描述里
# （「横向构图」「横的条纹」），认了就是误伤。
_LANDSCAPE_STRIP_RE = re.compile(r"[，,、:：]?\s*(?:横屏|横版|横图)\s*[，,、:：]?")
# 英文画风词的前后不能是字母或下划线：「一档curvy」连写也要认（CJK 后面 \b
# 不成立，2026-10-05 踩过），但「glossy」这种词中片段不能算。⚠️ 下划线也必须
# 挡住——10-05 私聊实录：画师串里的 `0.8::soft_focus::` 被认成画风 soft，
# 一条点名 nai 的权重串落到了 anima_soft（danbooru tag 全用下划线连词）。
_STYLE_RE = re.compile(r"(?<![a-z_])(clear|curvy|gloss|soft)(?![a-z_])"
                       r"|清晰|肉感|油亮|柔和|柔软", re.I)
_STYLE_ALIASES = {"clear": "clear", "curvy": "curvy", "gloss": "gloss",
                  "soft": "soft", "清晰": "clear", "肉感": "curvy",
                  "油亮": "gloss", "柔和": "soft", "柔软": "soft"}
# 固定渠道词：用户点名就锁定，不劳 LLM。前后不能是字母数字（防 sdXL、
# 「qwen2」这类词中片段误中），**下划线也必须挡**——danbooru tag 全用下划线
# 连词，不挡的话 `anime_nffa_1`、`artist:okonogi_nai` 里的词会被当成点名词，
# 从中间把提示词剪断（2026-10-05 实测）。
#
# ⚠️ 2026-10-08：**通用 `krea2` 已下架**（`app/skills.ARCHIVED_SKILLS`），
# krea2 系按挂的 LoRA 拆成 8 条，中文长名进这张表。
# ⚠️ **长名必须在 `_FIXED_CHAN_RE` 里排在 `krea2` 前面**（这里已经没有裸 `krea2`
# 了，但同族长短名共存时同理）：正则同起点左优先，短名排前面会把长名吃掉。
# 2026-10-08 实测过：当时 `krea2` 在前，`krea2米山舞 1girl` 被解析成
# `('krea2', '米山舞 1girl')` —— 渠道锁成通用档，还把风格名当正文塞进提示词。
# 名字里允许夹空格（`krea2 米山舞` 也认），`_fixed_chan` 会先把空白去掉再查表。
_FIXED_CHAN_MAP = {"sd": "image_gen_v1",
                   "krea2米山舞": "krea2-yoneyama",
                   "krea2日系": "krea2-rella",
                   "krea2亚洲真人": "krea2-asianmix",
                   "krea2动漫真人": "krea2-anime2real",
                   "krea2真人cos": "krea2-coscandid",
                   "krea2宝可梦": "krea2-pokemon",
                   "krea2柔光": "krea2-softlight",
                   "krea2奶油": "krea2-creamy",
                   "krea2写实": "krea2-real",
                   "krea2通用": "krea2-general",
                   # 2026-10-15 用户加的两条新风格 LoRA（铭音带触发词 meion krea2
                   # style；鬼针草是 LoKr+DoRA，元数据里没有触发词）。
                   "krea2铭音": "krea2-mingyin",
                   "krea2鬼针草": "krea2-guizhencao",
                   # 2026-10-15 用户拍板的混搭：铭音 0.6 打底 + 鬼针草 1.0，
                   # 族里唯一的双 LoRA 工作流（骨架多一个节点 16）。
                   "krea2铭鬼": "krea2-minggui",
                   # 2026-11-04 用户挪进 loras 目录的新风格 LoRA（914 MB，
                   # diffusion_model.* + attn.gate，元数据没有触发词）。
                   # 点名词「krea2极光」（2026-11-04 晚从「krea2极光旧梦」缩短）；
                   # 裸「极光」是独特词，也一并认。
                   "krea2极光": "krea2-jiguang",
                   "极光": "krea2-jiguang",
                   "krea2-jiguang": "krea2-jiguang",
                   # 2026-11-17 用户拍板的极光**单次采样版**（1024×1536、
                   # 一段 8 步、末尾不挂 2x 超分）。和上面那条挂同一个 LoRA，
                   # 只把放大链全拆掉。
                   # ⚠️ key 里不能带空格，`_fixed_chan` 会先去空白再查表；
                   # 正则侧另见 `_FIXED_CHAN_RE` 的顺序说明。
                   "krea2极光单次": "krea2-jiguang-1x",
                   "极光单次": "krea2-jiguang-1x",
                   "krea2-jiguang-1x": "krea2-jiguang-1x",
                   # 2026-11-28 用户拍板的双 LoRA 混搭（极光旧梦 1.0 + in_real 1.0，
                   # 见 `skills/krea2-xianshi/`）。点名词「krea2现实」——
                   # ⚠️ 和「krea2写实」（`krea2-real`，单挂 超写实 LoRA）只差一个字，
                   # 别以为是同一个：现实 = 极光 + in_real，写实 = krea2-超写实。
                   "krea2现实": "krea2-xianshi",
                   # 2026-12-05：极光旧梦 + zidiusArt Melancholy v2 双 LoRA
                   # （照 krea2现实 的骨架，只把 in_real 换成新 LoRA）。
                   # ⚠️ **只登记带 krea2 前缀的写法**：裸「闪亮」是常用形容词
                   # （「闪亮的头发」几乎每轮都有），全句可认会把正常提示词
                   # 劫持成渠道名。要裸词的话用户得自己说「krea2闪亮」。
                   "krea2闪亮": "krea2-shanliang",
                   "krea2-shanliang": "krea2-shanliang",
                   # 2026-12-12 用户新建的五 LoRA 叠层渠道（目录 `skills/k2-dongman/`，
                   # 界面名「krea2-动漫」）。**id 故意不带 `krea2-` 前缀**：那个前缀
                   # 被 `Krea2ChannelTest` 和 QQ 工具描述锁成恰好 N 条，再加一条
                   # 老测试当场红，所以目录/id 叫 k2-dongman，展示名仍是 krea2-动漫。
                   #
                   # ⚠️ 三条写法都要登记，而且必须**排在裸 `krea2` 兜底之前**
                   #    （`_FIXED_CHAN_RE` 侧同理）：群里说「krea2 动漫」如果不认
                   #    长名，裸 `krea2` 会把它吃成 `krea2-general`，剩下的「动漫」
                   #    还会被当正文塞进提示词（2026-12-12 群 233 实录：
                   #    原话「krea2 动漫」→ 实跑 krea2-general，模型自己填的
                   #    `krea2-anime2real` 又被「原话点名压过模型」那条规则压掉）。
                   # `krea2动漫` 与 `krea2-动漫` 是**同一个渠道的两种写法**，
                   # 后者是界面名原样（`_fixed_chan` 只去空白、不删连字符）。
                   "krea2动漫": "k2-dongman",
                   "krea2-动漫": "k2-dongman",
                   "k2dongman": "k2-dongman",
                   "k2-dongman": "k2-dongman",
                   "qwen": "qwen_image_v1",
                   "qwen角色设定表": "qwen-charsheet",
                   "qwen修复": "qwen-restore",
                   # 2026-11-18 用户拍板「Qwen 统一」：qwen-hd / qwen30 / qwen-real
                   # 三个对外渠道下架，能力和进默认 qwen_image_v1（25 步、
                   # 1024×1536、默认真人 LoRA、2x）。旧点名词仍在这里**保底吃掉**
                   # （不让它们漏进提示词），但全部落到默认档；渠道清单里不再出现。
                   "qwen-hd": "qwen_image_v1",
                   "qwen30步": "qwen_image_v1", "qwen30": "qwen_image_v1",
                   "qwen真人": "qwen_image_v1",
                   "nffa": "nffa", "nai": "nai",
                   "cunny": "cunny", "miao": "miao",
                   # 2026-10-11 新增：anima 的 LoRA 堆叠版（6 条 LoRA + silvermoonmix
                   # turbo 二段）。⚠️ **跟 `hd_3_*` 不是同一族**（那族是 er_sde 20 步
                   # cfg5 / latent 1.5× / 输出 3072×4608；这两条是 euler 10+15 步 cfg1 /
                   # latent 1.2× / 输出 2456×3686），所以不做成第 5、6 个画风。
                   #
                   # ⚠️ **点名词故意不用「柔和」**（id 也不叫 `anima-soft`）。
                   # 2026-10-11 用户拍板从「anima柔和」改名成「anima线条」：「柔和」
                   # 是 `_STYLE_ALIASES` 里活的画风词（柔和→soft = `hd_3_soft`），
                   # 拿它当点名词会和画风词双关——粉丝群里「高光的地方再柔和一点」
                   # 这种日常说法全是「柔和」，大大怪分不清是形容词还是点名。
                   # ⚠️ 改名后**没有留旧别名**：「anima柔和」现在落回 `hd_3_soft`
                   # （= anima 三档 + soft 画风，就是它在改名前的本来含义）。
                   # 「线条」不在画风表、也不在任何渠道名里，光说「线条」什么都不触发。
                   "anima线条": "anima-line",
                   "anima写实": "anima-real",
                   # 2026-10-15 新增：anima 的 7 条 LoRA 混搭版（用户在 ComfyUI 里
                   # 搭的单段配方：鬼针草 2.2/V3.9/v4.0 三代 + 画师风格 4 条，
                   # er_sde 30 步 cfg 4 → 2x Ani4K，输出 2048×3072）。同样**不做成
                   # 画风**——「鬼针草」不在画风表里，但为防以后手滑加进去双关，
                   # 点名词走固定表，跟线条/写实同款待遇。
                   "anima鬼针草": "anima-guizhencao",
                   # 2026-10-23 用户新增：anima 的「肉感」配方（miaomiaoHarem
                   # anima16 底模 + Anima_Turbo LoRA v0.2 + qaq 1.4，euler 8 步
                   # cfg1 → 2x Ani4K，默认 1024×1536 出 2048×3072）。
                   # ⚠️ **点名词必须带 `anima` 前缀**，和线条/写实/鬼针草同款待遇。
                   # 裸「肉感」坚决不登记——它已经是 `_STYLE_ALIASES` 里活的画风词
                   # （肉感 → curvy = `hd_3_curvy`），拿它当点名词会和画风词双关，
                   # 正是 2026-10-11「anima柔和」改名那次踩过的坑。
                   "anima肉感": "anima-flesh",
                   # ⚠️ 渠道 **id 本身**（`anima-line` / `anima-real`）也进固定表。
                   # 不进的后果 2026-10-11 实测过：正则认不出带连字符的 id →
                   # 落到 `_STYLE_RE`，「anima-soft」被 `soft` 抢成 `hd_3_soft`、
                   # 「anima-real」更糟（`real` 被当画风吃掉，正文里留个 `-real`）。
                   # 模型在 JSON 里填 id 那一路本来就有 `_fixed_chan` 兜底，坏的是
                   # **原话里直接打 id** 这条（`_parse_channel` 拿的是原话）。
                   "anima-line": "anima-line",
                   "anima-real": "anima-real",
                   "anima-guizhencao": "anima-guizhencao",
                   "anima-flesh": "anima-flesh",
                   # 2026-11-09 用户新建：anima-line 的换底模版——一段 1.3B →
                   # realskin 2.9B，两段步数 20/20 → 10/5，其余（6 条 LoRA、
                   # silvermoonmix 二段、1.2× latent、2x 像素放大）一字不动。
                   # 用户原话：「我这个 29b 的模式和 silver 的结合」。
                   # 点名词「anima 2s」= `anima2s`（`_fixed_chan` 去空格小写），
                   # id 本身 `anima-2s` 也登记——理由同上面那批连字符 id：
                   # 不登记的话 `_STYLE_RE` 会把 `2s` 啃掉，正文里剩个 `-2s`。
                   "anima2s": "anima-2s",
                   "anima-2s": "anima-2s",
                   # 2026-12-10 用户新建：anima-line 只换**一段底模**（1.3B →
                   # realskin 2.9B）+ 一段 cfg 1 → 3，其余（6 条 LoRA、
                   # silvermoonmix 二段、1.2× latent、2x 像素放大）一字不动；
                   # 默认画布 1024×1536。用户原话「就叫做 anima-2n 吧」。
                   # 点名词「anima 2n」= `anima2n`（`_fixed_chan` 去空格小写），
                   # id 本身 `anima-2n` 也登记——理由同上面那批连字符 id：
                   # 不登记的话 `_TIER_RE` 的裸 `anima` 会把它吃成 hd_3_clear。
                   "anima2n": "anima-2n",
                   "anima-2n": "anima-2n",
                   # 2026-12-11 站主拍板从底模对比里留下的两条成品线：
                   # ae = aestheticV11 暗调底模（暗部重、光暗层次分明，治「画面太亮」）；
                   # mh = miaomiao Realskin anima13（线条干净、背景完整、暖调不过曝）。
                   # ⚠️ id 原名 + 去分隔写法都登记：不登记的话裸 `anima` 会被 `_TIER_RE`
                   #    当三档吃掉、落 `hd_3_clear`（同上面 2s/2n 那批的教训）。
                   "anima-ae": "anima-ae", "animaae": "anima-ae",
                   "anima-mh": "anima-mh", "animamh": "anima-mh",
                   # 2026-11-30 光润：anima-line 骨架一字不动，一段 detailer 换成 qaq 1.4，
                   # 皮肤更光润。点名词「anima光润」/「光润」。
                   "anima-guangrun": "anima-guangrun", "animaguangrun": "anima-guangrun",
                   "anima光润": "anima-guangrun", "光润": "anima-guangrun",
                   # Q 版渠道：粗黑描边 + 平涂 + 大头小身（chibi），贴纸 / 表情包 /
                   # 反应镜头。整条只有一条 LoRA。点名词「q版 / Q版 / anima q版」。
                   "anima-q": "anima-q", "animaq": "anima-q",
                   "q版": "anima-q", "animaq版": "anima-q",
                   # 2026-12-15 DYL 肥鱼堆上架，界面名「anima-淡彩」（目录/id 仍是
                   # `anima-dyl`，封面 key、历史图都按 id 找）。「淡彩」「肥鱼」都是
                   # 渠道专名，画风表里没有，全句可认（光润/半厚涂同款待遇）。
                   # ⚠️ 裸 ASCII「dyl」故意不进表：短 id 进 difflib typo 候选池
                   #    容易被劫持（sf 的既有教训）；要打英文就打全「anima dyl」。
                   "anima淡彩": "anima-dyl",
                   "anima-淡彩": "anima-dyl",
                   "淡彩": "anima-dyl",
                   "肥鱼": "anima-dyl",
                   "anima肥鱼": "anima-dyl",
                   "animadyl": "anima-dyl",
                   "anima-dyl": "anima-dyl",
                   # 手滑多打一个 b：「animab2n」/「anima b 2n」去空格小写后都是
                   # 这一个键。正则认得出（见下面 `_FIXED_CHAN_RE`），但 `_fixed_chan`
                   # 兜底是**原样当渠道名返回**，map 缺条目就会拿一串乱码去出图。
                   "animab2n": "anima-2n",
                   # 2026-11-28 用户新增三条「二」渠道（`anima-clear-2` /
                   # `anima-soft-2` / `anima-gloss-2`）：把各自原渠道里用到
                   # Realskin **1.3B** 的那一段换成 2.9B
                   # (`miaomiaoRealskin_anima29B10`)，其余参数一字不动
                   # （clear 两段都换 / soft 只换一段 / gloss 只换精修段）。
                   # 点名词是**中文「二」、不带杠**——用户原话「不要加杠二……
                   # 大大怪那边他是通过指令直接去说的，他有可能说 Clear 二」。
                   # ⚠️ `_fixed_chan` 会 `re.sub(r"\s+","")` 再 lower，所以键写成
                   #    去空格形态：`anima clear 二` → `animaclear二`。
                   # ⚠️ 前缀写法与裸写法都收——群里有人只说「soft 二」。
                   # ⚠️ id 本身也登记，理由同上面那批连字符 id（不然 `-2` 会被
                   #    `_SKILL_ID_RE` 之外的东西啃掉，正文里剩个 `-2`）。
                   "animaclear二": "anima-clear-2",
                   "clear二": "anima-clear-2",
                   "animasoft二": "anima-soft-2",
                   "soft二": "anima-soft-2",
                   "animagloss二": "anima-gloss-2",
                   "gloss二": "anima-gloss-2",
                   "anima-clear-2": "anima-clear-2",
                   "anima-soft-2": "anima-soft-2",
                   "anima-gloss-2": "anima-gloss-2",
                   # 2026-11-13 ANIMA 随心配（随机配）：双模型两段，底模从 anima
                   # 池随机选 2 个（可重复）、画风 LoRA 随机选 5 个（不重复）、
                   # 角色卡第 6 槽。点名词「随心配」/「ANIMA随心配」都认。
                   # ⚠️ 「随心配」是渠道专名，画风表/档位词里都没有，不会双关。
                   "随心配": "_anima_random",
                   "anima随心配": "_anima_random",
                   # 2026-10-24 用户新建的**半厚涂测试渠道**：配方逐行照抄 silver，
                   # 只把 `Anima_in_real_update_v2_epoch_20`（元数据标题 `@Ani3rel`，
                   # Anima→写实/3D）从 **1.0 降到 0.55**、`_cowani_epoch_10` 0.8→0.5，
                   # 再往正向插半厚涂风格前缀。起因是用户反馈 silver 厚涂感重、
                   # 对比度和饱和度偏高，要一条对照渠道。
                   # ⚠️ 0.55 是实测平衡点：降到 0.4 连远景结构一起糊掉（发雾），
                   #    这只 LoRA 同时负责锐度，不是只负责「厚」。
                   # ⚠️「半厚涂」**全句可认**（跟宝可梦 / 米山舞同款待遇）：
                   # 它是渠道专名，`_STYLE_ALIASES` 里没有这一条，不会被画风词抢。
                   # ⚠️ 默认渠道仍然是 `silver`，本渠道不点名绝不自动跑。
                   "半厚涂": "semi-thick",
                   "semi-thick": "semi-thick",
                   # 2026-10-24 新建的**完整版底模渠道**（用户起名 `sf`，
                   # 即 silver-full 的缩写）：Civitai 的 SilvermoonMix-Anima-Evolved
                   # v2.3 **INT8 完整版**（非 Turbo），配方见 `skills/sf/`。
                   # 现参数 12+8 步 / cfg 2 / euler / **零 LoRA**
                   # （cfg 3.5+零LoRA 实测会出六趾，2026-10-25 定 cfg 2；
                   # int8 挂 LoRA 慢的旧结论已证伪，见 skills/sf/skill.md）。
                   # ⚠️ **只收中文点名词，ASCII 的 `sf` 故意不进本表**：
                   #    `_lead_typo_channel` 的候选池就是本表的 ASCII 键，而
                   #    短 id 进池子最危险——任何以 s 开头的输入（「s 一张图」）
                   #    都可能被 difflib 判成打错渠道词劫到 sf。裸 id 走
                   #    `_SKILL_ID_RE` 那条路（跟 krea2-coscandid 同款），不经过本表。
                   # ⚠️ 默认渠道仍是 silver，本渠道不点名绝不自动跑。
                   "完整版": "sf",
                   "silver完整版": "sf",
                   # ── 2026-10-16 用户拍板：krea2 系的中文点名词**不带 `krea2`
                   # 前缀也认**（原话「也放开吧，让 ai 自己选个 krea2 的，不然
                   # 老是跑偏」）。私聊实录：`亚洲真人 不穿衣服 高抬腿 腿部特写`
                   # 认不出渠道 → 落默认 anima多图（10 格漫画）。分两档收录，
                   # 理由见下面 `_KREA2_PLAIN_RE`。
                   "亚洲真人": "krea2-asianmix",
                   "动漫真人": "krea2-anime2real",
                   "宝可梦": "krea2-pokemon",
                   "米山舞": "krea2-yoneyama",
                   "铭音": "krea2-mingyin",
                   # ⚠️「鬼针草」两边同名（anima / krea2 各挂一条）。无前缀时
                   # 按用户拍板落 **krea2** 那条；要 anima 的打全名「anima鬼针草」。
                   "鬼针草": "krea2-guizhencao",
                   # 光打「krea2」两个字 → krea2 系最中性的那条（用户拍板）。
                   # ⚠️ 通用 `krea2` 渠道 2026-10-08 已下架（ARCHIVED_SKILLS），
                   # 这里不是把它请回来，是给「没指定具体变体」一个落点。
                   "krea2": "krea2-general",
                   # ↓ 通用词那一档，**只认开头**（见 `_KREA2_PLAIN_RE`）
                   "写实": "krea2-real",
                   "通用": "krea2-general",
                   "奶油": "krea2-creamy",
                   "柔光": "krea2-softlight",
                   # moss（MOSS-Image，本地 5B）：2026-10-28 晚**收敛成一条 25 步**。
                   # 用户原话「改成 25 步长吧，25 步长的效果可以了，不需要 50 步长了…
                   # 我们 moss 以后就一个 25 步长的渠道即可，这个时间消耗是值得的，
                   # 比 8 步长的快速版本好用，8 步长效果很差」。
                   # ⇒ `moss8` / `moss50` / `moss_page` / 4 步 `moss` 全部进
                   #   `app/skills.ARCHIVED_SKILLS`（目录原地保留：`tools/run_moss_*.py`
                   #   那些一次性脚本还按老名字取工作流，历史图也要按老目录显示）。
                   #
                   #   `moss` / `moss4` / `moss8` / `moss50` / `moss25`
                   #   （含「步」「v」后缀）→ 全部落 `skills/moss-qunyou/`
                   #        896×1344 竖屏 / **20 步** / VAEDecodeTiled，热态约 60 秒
                   #        （12-10 晚从 1024×1536 降档避 OOM，账见 jobs.py 里
                   #        `moss-qunyou` 那条的时间线）。
                   #
                   # ⚠️ 渠道**名字**保留 `moss-qunyou` 不改：漫画台 `/moss`、
                   #    历史任务 `spec.json`、`moss_api.LEGACY_SKILLS` 全按它找图，
                   #    改名要连带迁历史数据，没收益。
                   # ⚠️ 老说法一律**不报错**、全部落到这 25 步渠道——用户不想再看到
                   #    同一模型分出好几个步数档。`moss45` 仍然停用（10-20 就改名了），
                   #    别再往表里加，它只会让老用户以为还有 45 步那一档。
                   "moss": "moss-qunyou", "moss4": "moss-qunyou", "moss4步": "moss-qunyou",
                   "moss8": "moss-qunyou", "moss8步": "moss-qunyou",
                   "moss8v": "moss-qunyou",
                   "moss25": "moss-qunyou", "moss25步": "moss-qunyou",
                   "moss50": "moss-qunyou", "moss50步": "moss-qunyou",
                   # 横版渠道 2026-10-29 已下架（用户：「只保留 moss 的默认 + 一个光影」），
                   # 老说法一律落回默认竖版，别报未知渠道。
                   "mosswide": "moss-qunyou", "moss-wide": "moss-qunyou",
                   "moss横屏": "moss-qunyou", "moss横版": "moss-qunyou",
                   "moss横图": "moss-qunyou",
                   # 光影档（`skills/moss-light/`）：原来 moss 默认那套多 LoRA 组合
                   # （光影 + nai5 + 米山舞 + 光润皮肤）搬到独立渠道，默认档则只剩 nai5。
                   # 老说法 moss光影1/2/3 一并归到这里——不再分档。
                   # ⚠️ 中文别名必须整词登记：正则剥下来的 token 查不到这张表就会
                   #    把「moss光影」原样当渠道 id 报未知。
                   "moss光影": "moss-light", "mosslight": "moss-light",
                   "moss光影1": "moss-light", "moss光影2": "moss-light",
                   "moss光影3": "moss-light",
                   "mosslight1": "moss-light", "mosslight2": "moss-light",
                   "mosslight3": "moss-light",
                   "moss-light1": "moss-light", "moss-light2": "moss-light",
                   "moss-light3": "moss-light",
                   "日系": "krea2-rella"}
_FIXED_CHAN_RE = re.compile(
    r"(?<![0-9A-Za-z_])"
    r"(anima\s*线条|anima\s*写实|anima\s*鬼针草|anima\s*肉感"
    # 2026-12-04 群友实录「写了 Anima 线条，结果跑了 clear」：中文写法本来就能
    # 认，但很多人写英文 `anima line`（中间带空格/下划线）——原正则只有
    # `anima-line` 连字符版，空格版落不到这儿，剩下的裸 `anima` 被 `_TIER_RE`
    # 吃成三档 → hd_3_clear。这里把分隔符放开成 `[\s\-_]*`。
    r"|anima[\s\-_]*line|anima[\s\-_]*real|anima[\s\-_]*guizhencao|anima[\s\-_]*flesh"
    # 2026-11-09 新增 `anima 2s`（29B 一段 × silver 二段，见 `skills/anima-2s/`）。
    # ⚠️ 两种写法都要登记：`anima\s*2s` 管「anima 2s / anima2s」，
    #    `anima-2s` 管 id 原名——`anima\s*2s` 匹配不到中间的连字符。
    # ⚠️ 必须排在裸 `anima` 档位词前面（本正则本来就先于 `_TIER_RE` 尝试，
    #    排在组内哪个位置不影响，但别把它挪到 `_TIER_RE` 之后）。
    r"|anima\s*2s|anima-2s"
    # 2026-12-10 新增 `anima 2n`（anima-line 只换一段底模成 2.9B + 一段 cfg 3，
    # 见 `skills/anima-2n/`）。写法和 `anima 2s` 同款，但分隔放宽：
    # `[\s\-_]*` 吃掉空格 / 连字符 / 下划线，`b?` 兜用户手滑多打的那个 b。
    # 起因（2026-12-10 14:44 真事）：群里打「animab2n」，旧正则认不出 →
    # 模型自己的 `anima-2s` 生效，白跑一张。
    r"|anima[\s\-_]*b?[\s\-_]*2n"
    # 2026-12-11 两条成品线（ae = aestheticV11 暗调 / mh = Realskin anima13），
    # 与 2s/2n 同款：id 原名 + 去分隔写法都进正则，别让裸 `anima` 把它吃成三档。
    r"|anima[\s\-_]*ae|anima-ae"
    r"|anima[\s\-_]*mh|anima-mh"
    # 光润（anima-line 换 detailer → qaq 1.4）；Q 版（chibi 大头小身）。
    # 中文专名全句可认：「光润」「q版」不在画风表里，不会误伤日常描述。
    r"|anima[\s\-_]*guangrun|anima-guangrun|anima\s*光润|光润"
    # `anima q版` 长写法排在裸 `anima q` 前面：同起点左优先，先吃「q版」整串，
    # 别把「版」字留在正文里。
    r"|anima\s*q版|anima[\s\-_]*q|anima-q|q版"
    # 淡彩（DYL 肥鱼堆：官方裸底模 + 5 LoRA，见 `skills/anima-dyl/`）。
    # 中文专名「淡彩」「肥鱼」全句可认（画风表里没有这两个词）；id 原名与
    # 去分隔写法都登记——新建渠道不重启时模块级 `_CHANNELS` 认不到它，
    # 写进正则就不依赖那份白名单（anima-clear-2 的既有教训）。
    r"|anima\s*淡彩|anima-淡彩|淡彩"
    r"|anima\s*肥鱼|肥鱼"
    r"|anima[\s\-_]*dyl"
    # 2026-11-28 新增三条「二」渠道（`anima-clear-2` / `anima-soft-2` /
    # `anima-gloss-2`）：各自原渠道里用到 Realskin 1.3B 的那一段换成
    # Realskin 2.9B，参数一字不动。点名词是**中文「二」、不带杠**（用户原话
    # 「不要加杠二……他有可能说 Clear 二」）。
    # ⚠️ 带 `anima` 前缀的长写法必须写在本组里、并且排在裸画风词那三个分支
    #    前面（组内左优先）：否则「anima clear 二」的 `anima` 会被 `_TIER_RE`
    #    当档位词、`clear` 被 `_STYLE_RE` 当画风词，拼成 `hd_3_clear`。
    # ⚠️ 尾巴 `(?![档])` 留给「clear 二档」——二档是已取消的旧档位词
    #    （`_TIER_MAP` 仍映射到三档），不能把它中间的「二」字吃掉。
    r"|anima\s*clear\s*二|anima\s*soft\s*二|anima\s*gloss\s*二"
    r"|clear\s*二(?![档])|soft\s*二(?![档])|gloss\s*二(?![档])"
    # 同上三条的 **id 原名**（`anima-clear-2` 等）。必须写进本正则：① 开头
    # `_FIXED_CHAN_RE.match(lead)` 就能锁住，不依赖 `_allowed_skills()` 那份
    # 白名单（白名单来自模块级 `_CHANNELS` 常量，新建渠道不重启认不到——
    # 实测「anima-clear-2 一个女孩」会掉到 hd_3_clear）。
    r"|anima-clear-2|anima-soft-2|anima-gloss-2"
    # 2026-11-13 ANIMA 随心配（随机配）。两种写法都登记：`anima\s*随心配` 管
    # 「anima 随心配 / anima随心配」，裸 `随心配` 管不带前缀的。⚠️ 必须排在裸
    # `anima` 档位词（`_TIER_RE`）前面——「anima 随心配」里的 `anima` 会被当
    # 档位词吃掉（≡三档 → hd_3_clear），整串登记才能把它锁到随心配渠道。
    r"|anima\s*随心配|随心配"
    # 2026-10-24 半厚涂测试渠道（配方照抄 silver，降写实化 LoRA + 加半厚涂前缀）。
    # 中文名全句可认：它是渠道专名，画风表里没有「半厚涂」这一条。
    # `semi-thick` 整串必须写全 —— 只写 `semi` 会把 `-thick` 落在正文里。
    r"|半厚涂|semi-thick"
    # 2026-10-24 完整版底模渠道（用户起名 `sf`，即 silver-full 缩写）。
    # 「完整版」是独特词，全句可认。`silver\s*完整版` 整串登记的理由：`完整版`
    # 前面是字母，公共 lookbehind `(?<![0-9A-Za-z_])` 会把它挡住，不整串写就落空。
    # `sf` 写在本正则里**安全**——difflib 的 typo 候选池只取
    # `_FIXED_CHAN_MAP` 的 ASCII 键（本正则不是池子），而 `sf` 故意
    # 不进那个表（原因见上面 map 里的长注释）。命中后 `_fixed_chan` 查不到键
    # 会原样返回 token，它本身就是合法渠道 id。
    r"|完整版|silver\s*完整版|sf"
    # 2026-10-26 新增 `rs29`（Realskin 2.9B 底模版 clear，见 `skills/rs29/`）。
    # ⚠️ 必须写进本正则：`_SKILL_ID_RE` 要求 id 里至少有一个 `-` / `_`，
    #    而 `rs29` 是纯字母数字，走不了那条路（`sf` 同理，所以它也在这里）。
    # ⚠️ **不往 `_FIXED_CHAN_MAP` 里加**：那是 difflib typo 候选池的 ASCII 键来源，
    #    短 id 进池子容易被「s 一张图」这类输入劫持（`sf` 的既有教训）。
    #    命中后 `_fixed_chan` 查不到键会原样返回 token，token 本身就是合法渠道 id。
    # ⚠️ 尾巴 `29` 不写 `\s*`：用户会说「rs29」，不会说「rs 29」。
    r"|rs29"
    r"|krea2\s*米山舞|krea2\s*日系|krea2\s*亚洲真人"
    r"|krea2\s*动漫真人|krea2\s*真人\s*cos"
    r"|krea2\s*宝可梦|krea2\s*柔光|krea2\s*奶油"
    r"|krea2\s*写实|krea2\s*通用"
    r"|krea2\s*铭音|krea2\s*鬼针草|krea2\s*铭鬼"
    # 2026-11-17 极光单次采样版（`krea2-jiguang-1x`）。⚠️ **必须排在下面
    # `krea2\s*极光` 前面**：正则同起点左优先，短名在前会把「krea2极光单次」
    # 吃成「krea2极光」，剩下的「单次」还会被当正文塞进提示词。
    r"|krea2\s*极光\s*单\s*次"
    r"|krea2\s*极光"
    # 2026-11-28 双 LoRA 渠道（极光旧梦 + in_real）。跟「krea2写实」只差一个字，
    # 但只有整串登记才认得出：不写这条的话，尾部前瞻 `(?![0-9A-Za-z_-])` 挡不住
    # 中文「现」，兜底的裸 `krea2` 会把它吃成 `krea2-general`，剩下的「现实」
    # 还会被当正文塞进提示词。
    r"|krea2\s*现实"
    # 2026-12-05 双 LoRA 渠道（极光旧梦 + zidiusArt Melancholy v2，见
    # `skills/krea2-shanliang/`）。同「现实」的理由：不整串登记的话，兜底的裸
    # `krea2` 会把「krea2闪亮」吃成 `krea2-general`，剩下的「闪亮」还会被当
    # 正文塞进提示词。id 原名同样必须写进本正则（新建渠道不重启时模块级
    # `_CHANNELS` 认不到它，走 `_SKILL_ID_RE` 那条路会落空——anima-clear-2
    # 的教训）。裸「闪亮」**故意不登记**：它是常用形容词，全句可认会误伤提示词。
    r"|krea2\s*闪亮"
    r"|krea2-shanliang"
    # 2026-12-12 五 LoRA 叠层渠道（`skills/k2-dongman/`，界面名「krea2-动漫」）。
    # ⚠️ **必须排在裸 `krea2(?![0-9A-Za-z_-])` 前面**：裸词的尾部前瞻只挡
    #    ASCII，中文「动」挡不住，「krea2 动漫」会被吃成 `krea2`（→ general），
    #    剩下「动漫」还会当正文塞进提示词。这正是 2026-12-12 群 233 那次
    #    「明明点了 krea2 动漫却跑 general」的直接原因。
    # ⚠️ 位置也在 `krea2\s*动漫真人`（anime2real）**之后**：正则同起点左优先，
    #    挪到前面会把「krea2动漫真人」吃成动漫渠道、把「真人」留在正文里。
    # ⚠️ id 原名 `k2-dongman` 同样写进来：新建渠道时模块级 `_CHANNELS` 白名单
    #    要等重启才认得到，写进正则就不再依赖它（`anima-clear-2` 的既有教训）。
    r"|krea2\s*动漫|krea2-动漫|k2[\s\-_]*dongman"
    r"|qwen\s*角色设定表"
    r"|qwen\s*修复"
    # 2026-11-18：qwen30 / qwen真人 / qwen-hd 已下架，但旧说法还要**吃掉**
    # （不让「30步」「真人」漏进提示词），映射统一在 `_FIXED_CHAN_MAP` 里落到
    # 默认 qwen_image_v1。正则仍需排在裸词 `qwen` 前面，理由同旧注释：
    # `qwen30` 里的 `qwen` 会被尾部前瞻挡住，不显式认就整句交给模型。
    r"|qwen\s*30\s*步?"
    # 2026-11-11 晚补：qwen-real 的中文点名词。⚠️ 必须排在下面裸词 `qwen`
    # 之前——裸 `qwen` 的尾部前瞻 `(?![0-9A-Za-z_])` 只挡 ASCII 字母数字，
    # 中文「真」挡不住，不整串登记就会把「qwen真人」吃成 `qwen`（落默认
    # qwen_image_v1），剩下的「真人」还被当正文塞进提示词。19:27/19:30/19:35
    # 三次实测都栽在这里。
    r"|qwen\s*真人"
    # 2026-10-16 用户拍板放开的 krea2 系中文点名词（不带 `krea2` 前缀也认，
    # 这批是**独特词**——当正文形容词用几乎不可能，所以全句可认）。
    # 2026-11-17 极光单次的裸词（同上，长名排前面；「极光单次」不是日常
    # 形容词，全句可认）。
    r"|亚洲真人|动漫真人|宝可梦|米山舞|铭音|鬼针草|极光单次|极光"
    # 光打「krea2」两个字 → 落 krea2-general 兜底（用户拍板）。
    # ⚠️ 两条约束都不能省：
    #   ① 必须排在上面所有 `krea2\s*xxx` 长名**之后**——正则同起点左优先，
    #      短名在前会把长名吃掉（2026-10-08 实测 `krea2米山舞` 被吃成 `krea2`）；
    #   ② 尾部要**额外挡住 `-`**：公共尾巴 `(?![0-9A-Za-z_])` 对连字符放行，
    #      不挡的话机器人回执里那句 `krea2-coscandid：…` 会被吃成 `krea2`
    #      （渠道锁成 general），刚修好的「id 直接点名」那条路又坏掉。
    r"|krea2(?![0-9A-Za-z_-])"
    # moss（MOSS-Image，本地 5B）：英文单词 id，但中文用户的「moss」不会拿去当
    # 画面内容（苔藓一般写「青苔」），整词可认。
    # ⚠️ 2026-10-28 晚起 **所有 moss 说法都落同一条 25 步渠道**，原语「moss 以后就
    #    一个 25 步长的渠道即可」。这里的多档写法纯粹是**为了别让老说法漏进正文**，
    #    不是真的还有 8/50 步两档（它们已进 `ARCHIVED_SKILLS`）。
    # ⚠️ 长名必须排在裸 `moss` 前：`moss4` / `moss8` / `moss25` / `moss50` 里的数字
    #    本来就被尾部 `(?![0-9A-Za-z_])` 挡住（裸 `moss` 的前瞻看见数字直接失败），
    #    不显式登记就整句交给模型了。
    #    `\s*步?` 末尾那个「步」必须一起吃掉（跟上面 `qwen\s*30\s*步?` 同理）：
    #    用户会写「moss25步 招牌」，不吞掉的话正文里会剩一个孤零零的「步」。
    #    ⚠️ `moss45` 停用（10-20 就改名成 50 步了），这里别加回来。
    #    `moss8v` 是 10-26 那份竖屏实验目录的旧名，留别名只是让「moss8v 跑一张」
    #    不报错，而且必须排在 `moss\s*8\s*步?` 前面把尾巴那个 v 一起吃掉。
    r"|sd|qwen-hd|qwen|nffa|nai|cunny|miao"
    r"|moss\s*50\s*步?|moss\s*25\s*步?|moss\s*4\s*步?"
    r"|moss\s*8\s*v|moss\s*8\s*步?"
    # moss 横屏（2026-10-29 渠道下架）：仍整词吃掉，避免「横屏」两个字漏进正文；
    # 归一到 moss-qunyou（竖版），不再有独立横版渠道。
    r"|moss[-\s]*(?:wide|横屏|横版|横图)"
    # 光影档（2026-10-29）：排在裸 `moss` 前，「moss光影」才能整词吃掉；
    # 只写 `moss` 会把「光影」当正文喂进提示词。`[-\s]*` 同时认 `moss-light`
    # 与「moss 光影」；尾巴的 1/2/3 是老分档说法，一并吃掉归到同一条。
    r"|moss[-\s]*(?:light|光影)\s*[123]?"
    r"|moss)"
    r"(?![0-9A-Za-z_])",
    re.I)

# krea2 系里**通用词**那几条的中文点名词（2026-10-16 用户拍板放开）。
# ⚠️ 跟上面那批「独特词」分开收录，因为独特性差得远：这几个在日常语境里本来
# 就是形容词（「写实点的」「奶油色调」「日系写真」），塞进 `_FIXED_CHAN_RE`
# 会在**全句**乱抢（那里句中是 `search`）、还把词从正文里抠掉。
# 所以这里只认**开头**那一次，而且**后面得跟分隔符或行尾**——用户在句首点名
# 才算渠道（`写实 不穿衣服 高抬腿`）；`写实点的猫` / `日系风格的少女` 留在
# 正文里，AI 自己看得懂那是描述。
_KREA2_PLAIN_RE = re.compile(r"(写实|通用|奶油|柔光|日系)(?=[\s,，、。:：]|$)")

# 开头/句中点名的**渠道 id 原名**（带 `-` / `_` 的复合名，如 `krea2-coscandid`）。
# 2026-10-16 私聊实录：用户把机器人回执里那句
# `[直达生图] krea2-coscandid：realistic cosplay photo, 1girl, …` 整行复制回来
# 当指令发（同一句试了三次），三次都判「没点名渠道」→ 走默认 anima多图。
# 病根：`_FIXED_CHAN_RE` 里登记的**全是中文名**（`krea2真人cos` 等），
# 38 个渠道里 **29 个用 id 喊它都认不出**（silver / silver-hd / hd_3_* /
# jank / qwen_image_v1 / krea2-* 全系…）。
# ⚠️ **只收含 `-` / `_` 的复合 id，不收 `silver` / `jank` 这类单词 id**：
#   - 「silver 三档」→ hd_3_clear 是**既有行为**（`LeftmostChannelTest` 钉着）；
#   - `silver hair, 1girl, blue eyes` 这种英文 tag 开头会把 `silver` 认成渠道。
# 复合名在英文 tag 里几乎不出现，再叠「必须命中白名单」这道闸，误判率≈0。
_SKILL_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]*")


def _norm_chan_key(s):
    """渠道名归一化：去空格 / 连字符 / 下划线 / 斜杠，转小写。

    2026-12-04：用来让「anima line」「ANIMA_LINE」「/anima-line」「animaline」
    这些写法都落到同一个键上——用户不是背 id，他在群里手打，分隔符和大小写
    永远对不齐。
    """
    return re.sub(r"[\s\-_/]+", "", str(s or "")).lower()


_CHAN_NORM_MAP = None


def _chan_norm_map():
    """归一化键 → 渠道 id。`_FIXED_CHAN_MAP` 的键值 + `_allowed_skills()` 全量。

    lazy 构建：`_allowed_skills()` 要读 skills/ 目录，不能在模块导入期跑。
    """
    global _CHAN_NORM_MAP
    if _CHAN_NORM_MAP is None:
        m = {}
        for k, v in _FIXED_CHAN_MAP.items():
            m.setdefault(_norm_chan_key(k), v)
        allowed = sorted(_allowed_skills() or ())
        # 手写渠道优先于生成出来的 MOSS 画风编号：rs29 只属于 anima，
        # 不能被归一化同键的 MOSS rs-29 抢走（rs-29 本身仍可精确命中）。
        for s in allowed:
            if not str(s).startswith(_MOSS_STYLE_PREFIXES):
                m.setdefault(_norm_chan_key(s), s)
        for s in allowed:
            if str(s).startswith(_MOSS_STYLE_PREFIXES):
                m.setdefault(_norm_chan_key(s), s)
        _CHAN_NORM_MAP = m
    return _CHAN_NORM_MAP


def _fixed_chan(token, text):
    """固定渠道词 → 渠道 id（与「qwen」→ qwen_image_v1 同一类「认渠道名」逻辑）。

    「qwen 超清 / qwen超清」这类旧点名词仍认，但 2026-11-18 起 qwen-hd
    已下架，统一落默认 qwen_image_v1（25 步 / 1024×1536 / 真人 LoRA / 2x）。
    认它只是**为了把旧词从正文里吃掉**，不是替 AI 拍板意图。
    """
    token = re.sub(r"\s+", "", token).lower()
    if token == "qwen" and "超清" in text:
        return "qwen_image_v1"
    if token in (_allowed_skills() or ()):
        return token
    hit = _chan_norm_map().get(_norm_chan_key(token))
    if hit:
        return hit
    return _FIXED_CHAN_MAP.get(token, token)


# ─── 渠道名软修（2026-12-04）────────────────────────────────────
# 群友实录：写了「Anima 线条」却被画成 clear。中文写法本来就认，出问题的是
# 英文手打——`anima line` / `anima_lien` / `anima ln` 这类。这里只修
# **「anima + 一个英文后缀词」** 这一种结构：后缀认得出来就换成标准词，
# 认不出来原样放行（交给模型判，别乱猜）。
_ANIMA_WORD_RE = re.compile(
    r"(?<![0-9A-Za-z_])anima[\s\-_]+([A-Za-z]{3,14})(?![0-9A-Za-z_])", re.I)
_ANIMA_SUFFIX_MAP = {
    "line": "anima-line", "real": "anima-real", "flesh": "anima-flesh",
    "guizhencao": "anima-guizhencao",
    "clear": "anima-clear", "soft": "anima-soft", "gloss": "anima-gloss",
}
# 中文后缀（「Anima 真人」「anima 线」）：`_ANIMA_WORD_RE` 只吃英文，中文另走一张表。
# 按 key 长度倒序套用，「线条」要排在「线」前面，否则先命中单字把「条」剩下来。
_ANIMA_CN_MAP = {
    "线条": "line", "线稿": "line", "线": "line",
    "真人": "real", "写实": "real",
    "鬼针草": "guizhencao",
    "肉感": "flesh", "肉": "flesh",
    "通透感": "clear", "通透": "clear",
    "柔和": "soft", "油光": "gloss",
}


def _fix_chan_typo(text):
    """把「anima <打错/带分隔符的后缀>」修成标准渠道词。其余一个字不动。"""
    def _rep(m):
        w = m.group(1).lower()
        if w in _ANIMA_SUFFIX_MAP:
            return " " + _ANIMA_SUFFIX_MAP[w] + " "
        hit = difflib.get_close_matches(
            w, sorted(_ANIMA_SUFFIX_MAP), n=1, cutoff=0.72)
        if hit:
            return " " + _ANIMA_SUFFIX_MAP[hit[0]] + " "
        return m.group(0)
    out = _ANIMA_WORD_RE.sub(_rep, text or "")
    # 中文后缀（「Anima 真人」→ anima-real）。长 key 先套，别让单字抢走。
    for cn in sorted(_ANIMA_CN_MAP, key=len, reverse=True):
        out = re.sub(
            r"(?<![0-9A-Za-z_])anima[\s\-_]*" + re.escape(cn),
            " anima-" + _ANIMA_CN_MAP[cn] + " ", out, flags=re.I)
    return out
# 中文正则在画风判定里当「命令区边界」用，见 _parse_channel。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 开头点名的渠道词前面可能残留的前导噪音（@ 剥完的空格、打错的「：，/」）。
# 只在这儿容错，正文里的标点一律不动。
_LEAD_SEP_RE = re.compile(r"^[\s,，、:：/!！。]+")
# 描述尾巴上的动词残渣：「这个猪 跑 nai」剥掉渠道词后剩「这个猪 跑」。
_DESC_TAIL_RE = re.compile(
    r"\s*(?:帮我|给我)?\s*(?:跑|画一张|生成一张|来一张|来一幅|出一张?图?|生图)\s*$")

# ─── 单次调用封顶（无工具无循环） ─────────────────────────
# agent 循环一轮能滚出十几万 token（while 拉工具结果再续写），单次管道
# 固定一次调用封顶——成本差百倍（2026-10-05 用户拍板）。**聊天和生图现在
# 共用 `_translate` 这一次调用**：不再有独立的私聊问答模板/分支，AI 判
# 「要画图」就出图、判「是聊天」就把 `reply` 发出去。
# 问句尾巴：`_lead_typo_channel` 判「开头那个 ASCII 词是不是打错的渠道词」
# 时用来排除问句（问句不可能是下单）。
_QA_RE = re.compile(r"[?？]\s*$")
# 本轮回复的落史暂存：session_key -> (user_text, reply)。qq_bot 送出回复
# 后 pop 出来落 history，下一轮才有上下文（聊天轮靠它记住 AI 说过什么）。
# 没被 pop 的（排队轮）会在下一个非空 direct_reply 轮被冲掉，不积累。
_QA_LAST = {}

# 引用图轮的反推式识图指令：要**英文 danbooru tag 全量细节**（改图和反推
# 共用）。别用「简洁描述」——2026-10-05 群实录教训：一两百字的简述喂给修正
# 调用，出图跟引用的图毫无关系。
# 2026-10-26 从「只输出纯 Danbooru tag」改成「英文混合式 + 槽位清单」。
# 依据：本机 49 个渠道里 43 个是 Qwen 系编码器（anima 系 Qwen3-0.6B、
# krea2 系 Qwen3-VL-4B、qwen 系 Qwen3-VL-8B），本身是语言模型，读得懂句子；
# 纯 tag 串会把「杯子放在桌子左侧」这类空间关系整条丢掉，而 tag 库里
# **没有**方位关系标签（实测 on table / to the left 都查不到）——只堆 tag
# 结构上就表达不出来。混合式两边都安全：SD 系退化成标签不崩，Qwen 系吃满。
# 顺序照 `skills/ai-prompts/references/models.md` §Anima（主体→服装→动作→
# 场景→构图）与 §Qwen-Image（分区游走、方位短语开头）合起来排。
# 2026-12-03 用户拍板：看图规范全站统一到用户实测有效的那一份（原是他写在
# 管理页的识图模板），正文一字不动，只把末尾的输出形态改成一行英文正向词——
# 反推结果要直接进生图队列，中文段落进工作流就是污染。
_VISION_SPEC = (
    "请根据附件图片，逆推一份可直接用于生图的提示词。"
    "目标是尽量复现画面，不是猜测原始提示词。\n\n"
    "先抓住这张图最有辨识度的 3 个特征，再按「主体与外观 → 姿势和道具 → "
    "构图与镜头 → 场景和光影 → 画风与材质」写正向提示词。\n\n"
    "具体要求：\n"
    "- 用「画面左侧／右侧」标注位置；区分画面左右和人物自身的左右。"
    "明确人物朝向、视线、手放在哪里、道具与谁接触。\n"
    "- 写清画幅、取景到哪里、哪些物体被裁切，以及前景、中景和背景的关系。"
    "别把目测角度写成实测参数。\n"
    "- 光影要写光从哪里来、照亮哪里、阴影偏什么色。少用「神级光影」这类空泛词。\n"
    "- 只写能从图里看见或合理判断的内容。看不清就省略，"
    "不擅自补角色名、动作、镜头焦距或模型参数。\n"
    "- 容易跑偏的地方在正向里写死，例如手放在箱顶、猫在箱上，不靠反向词兜。"
)

_TAGS_PROMPT = (
    _VISION_SPEC
    # 2026-12-04 用户拍板：**不要再强制短标签串**。原话「tags 算是有问题的，
    # 我要求 AI 识别到什么就输出一段，输出它看到的东西就行，它本身就吃自然
    # 语言」。强制「一行 danbooru 标签」会把左右位置、谁扶哪、光从哪来这些
    # **关系**整条压掉（tag 库里没有方位标签），反推出的词拿去重画必然对不上。
    # 现在只要求：一段连贯英文描述 + 名词可以带 danbooru 写法。
    + "\n\n输出：**只输出一段英文描述**（不分行、不分点、不写中文、不解释）。"
      "像跟人讲这张图一样连着写：谁在画面哪里、朝哪看、手在哪、和什么接触、"
      "光从哪来、背景是什么。**位置和关系必须写成句子**"
      "（standing on the left / leaning against the desk / holding a cup in her right hand），"
      "不要为了凑标签把它们丢掉。可以保留 danbooru 名词（1girl / twintails / "
      "school uniform），但整段要读得通。不写质量词（工作流已内置）。"
)

# 反推回复的头（2026-10-07 用户拍板改成**一行短头**）：
#   「反推的是：」
#   「1girl, solo, ...」   ← 纯英文 tag，原样，不再附加任何中文描述
# 旧头是一长串「这张图的提示词反推如下，引用本条 + 渠道词（如「三档」）可
# 直接生成：」——用户原话「一行一行的来，不要一大堆字堆在一起」，且要求
# 反推结果**纯英文**（中文描述进提示词是污染，引用时会被一起带走）。
# 改完后整段回复就是「头 + 英文 tag」，干净、可直接复制去生图。
_REVERSE_HEADER = "反推的是："


def _is_english_tags(s):
    """描述是不是本来就是英文提示词（用户贴的最终 prompt，直通零转译）。"""
    s = (s or "").strip()
    return len(s) >= 4 and s.isascii() and any(c.isalpha() for c in s)


def _quote_merge(quoted, desc):
    """「引用正文 + 用户补的话」合并成转译输入（引用+渠道词+额外话路径）。

    引用是噪音/占位符就只用用户自己的话。两样都没有返回 ""。

    2026-10-05 用户拍板：**不再抽英文段**。以前豆包那种「好的，提示词如下：
    …」的包装会先被正则剥出英文本体再直通，那是代码替 AI 做解析；现在引用
    正文原样交给 AI，让它自己决定留哪句（用户原话：「不要代码层面去做各种
    解析适配」）。
    """
    q = (quoted or "").strip()
    if q and not _NOISE_QUOTE_RE.search(q) and not q.startswith("🎨") \
            and not _PLACEHOLDER_QUOTE_RE.search(q):
        return q + ("\n（用户补充：%s）" % desc if desc else "")
    return desc


# 这里原先有两道**代码判图生图**的闸，2026-10-06 按用户要求删掉，一个不留：
#   - `_i2i_intent(text)`：扫原话找机制词（图生图/垫图/改图/重绘/i2i），
#     命中就把这轮路由成垫图轮、还给 qwen 开了「改动指令直通」的零调用旁路；
#   - `_redraw_capable(skill)`：垫图轮只认动漫档，模型填了别的渠道就**静默
#     降回默认档**——「一说图生图就掉回 anima」那个怪事的病根就是这一行。
# 用户原话：「什么出现图生图、垫图、改图、重绘，这个硬编码给我去掉就行了，
# 改成让 AI 它自己去判断」「没有兜底没有问题。因为大模型它自己就知道怎么去做，
# 我们不需要代码去给它硬兜底的」。现在垫不垫图只看模型输出的 `source_image`
# 字段（判据写在 `_REVISE_TEMPLATE` 的文案里），渠道也不再由代码换。


def _lead_commands(text):
    """从开头吃掉一串「档位词 / 画风词 / 分隔符」，返回 (tier, style, 正文)。

    只吃**开头的命令词**，遇到第一个不是命令词的东西就停——后面的全算正文，
    一个字不碰。这是「代码只认渠道关键词、不解析提示词」的落点（2026-10-05
    用户拍板：「ai 必须参与决策，不要代码层面去做各种解析适配」）。

    画风词额外要一道闸：**后面得有中文正文，或者前面已经吃到了档位词**。
    不然 `soft lighting, 1girl` 这种英文 tag 串会被当成「画风 soft」——既抢
    渠道、又把 soft 从正文里删掉（2026-10-05 实测：`1girl, soft lighting,
    blue hair` 被判成 anima_soft，正文烂成 `1girl,   lighting, blue hair`）。
    """
    tier = style = None
    rest = text
    while True:
        rest = _LEAD_SEP_RE.sub("", rest, count=1)
        m = _TIER_RE.match(rest)
        if m and tier is None:
            # `.lower()` 只为 `anima`（`_TIER_RE` 带 re.I，`ANIMA` 也得认）；
            # 中文键不受影响。
            tier = _TIER_MAP.get(m.group(1).lower(), "base")
            rest = rest[m.end():]
            continue
        m = _STYLE_RE.match(rest)
        if m and style is None:
            body = rest[m.end():]
            if tier is not None or _CJK_RE.search(body):
                style = _STYLE_ALIASES.get(m.group(0).lower(),
                                           _STYLE_ALIASES.get(m.group(0)))
                rest = body
                continue
        break
    return tier, style, rest


def _tier_skill(tier, style):
    """档位 + 画风 → 渠道 id。

    2026-10-07 只剩三档，所以不再按档位分支：打了任何档位词（三档 / 二档 /
    快档 / 一档 / anima…）或只打了画风词，**一律落 `hd_3_<画风>`**；画风没打
    或打错就是 `hd_3_clear`。唯一例外是「默认」且没说画风——那是「默认渠道」
    的意思，照旧回 `silver`。
    """
    if tier == "base" and not style:
        return _FALLBACK_SKILL
    return "hd_3_%s" % (style or "clear")


def _fix_typo_style(rest):
    """档位后紧跟的纯 ASCII 短词像是打错的画风词（glss→gloss）就纠回来。

    只纠**档位后第一个**词，且贴得回来才认；贴不回来按档位默认 clear，
    原词留在正文里不丢（「三档,miku,初音未来」→ hd_3_clear + 描述含 miku）。
    返回 (style or None, 纠正后的 rest)。
    """
    segs = [s for s in re.split(r"[\s,，、:：]+", rest) if s]
    cand = segs[0].strip(".。!！?？") if segs else ""
    if not cand or not cand.isascii() or not 3 <= len(cand) <= 8 \
            or _INTENT_RE.search(cand):
        return None, rest
    close = difflib.get_close_matches(cand.lower(), _HD_STYLES, n=1,
                                      cutoff=0.75)
    if not close:
        return None, rest
    return close[0], rest.replace(cand, " ", 1)


def _parse_channel(text):
    """代码直判渠道。返回 `(skill or None, 剩余描述)`。

    代码只干一件事：**认出用户点名的渠道/档位/画风词**，映射成一个渠道 id；
    提示词怎么写全交给 AI（2026-10-05 用户拍板：「ai 必须参与决策，绝对不能
    绕过 ai」）。所以这里**只认命令词**，正文一个字不碰。

    **优先级 = 位置**（2026-10-05 用户拍板原话：「从开头开始匹配，第一个匹配
    到的是谁…谁靠前，谁的优先级最高」）：固定渠道词（nai/sd/qwen/…）和档位词
    （三档/二档/快档/默认）谁先出现谁赢，**不按类型排序**——所以
    「NAI，…，三档」是 nai（NAI 靠前）、「三档 … nai」是 hd_3_clear。
    画风词（clear/curvy/gloss/soft）只在**开头**认：它当画面内容的时候太多
    （`柔和室内光`、`soft lighting`），全文乱搜会抢渠道、还会把那个词从正文
    里删掉。

    **多个渠道词（2026-10-07 用户拍板）**：**严格取从左到右第一个命中的**，
    不做二次上报、不做兜底裁决（「他打 Six 三档，那就走 Six；如果是三档 Six，
    那就走三档——就看哪一个排在第一」）。AI 判不准 → 走默认渠道。

    - 「三档 gloss 初音未来」→ hd_3_gloss / 初音未来
    - 「anima soft 初音」    → hd_3_soft / 初音（`anima` ≡ 三档）
    - 「三档,glss,初音未来」 → hd_3_gloss / 初音未来（glss 贴回 gloss）
    - 「三档 猫」            → hd_3_clear / 猫（画风没打，默认 clear）
    - 「二档 curvy 初音」    → hd_3_curvy / 初音（旧档位词一律落三档）
    - 「默认初音未来」       → silver / 初音未来（「默认」= 默认渠道）
    - 「gloss 一个女孩」     → hd_3_gloss / 一个女孩（只打画风）
    - 「sd 一只猫」          → image_gen_v1 / 一只猫（固定渠道词）
    - 「NAI，…，三档」       → nai / …（谁靠前谁优先）
    - 「这个猪 跑 nai」      → nai / 这个猪（渠道词不限位置）
    - 「nai，少女 柔和光线」  → nai / 少女 柔和光线（**开头**渠道词最高优先）
    - 「1girl, soft lighting」→ (None, 原文)  ← soft 是画面内容，不是画风词
    - 「silver 三档」        → hd_3_clear / silver（silver 认不出，落档位；silver
                                留在正文里，由 AI 判是不是渠道）
    - 「亚洲真人 高抬腿」     → krea2-asianmix / 高抬腿（krea2 裸后缀，全句可认）
    - 「krea2 一只猫」        → krea2-general / 一只猫（裸 krea2 兜底）
    - 「奶油 一只猫」         → krea2-creamy / 一只猫（通用词**只认开头**）
    - 「写实点的猫」          → (None, 原文)  ← 通用词后不跟分隔符时是描述
    - 「krea2-coscandid：…」  → krea2-coscandid / …（id 原名，见 `_SKILL_ID_RE`）
    - 没有任何渠道词         → (None, 原文)
    """
    text = text.strip()
    # 2026-12-04：先把「anima <打错的后缀>」修成标准渠道词（见 `_fix_chan_typo`）。
    text = _fix_chan_typo(text)
    # 「anima多图」**不是档位词**：`anima` 在 `_TIER_RE` 里 ≡ 三档，不加这道闸
    # 就会被吃成 `hd_3_clear`、把「多图」整条渠道顶掉（2026-10-16 群 1104825153
    # 实录：原话「anima 多图」→ 直达入队 hd_3_clear）。点名它时**不锁渠道**，
    # 交给 `_decide` 的 anima多图 专路（见下面「前置搜索」之前那段）。
    if _ANIMA_MULTI_RE.search(text):
        return None, text
    # ① 写在**开头**的固定渠道词最高优先，档位/画风词一律不许顶掉它
    # （2026-10-05 私聊 2509355624 实录：「nai，真人 Cos 阿米娅…柔和…」里的
    # 「柔和」被当画风，一条点名 NAI 的单落到了 anima_soft。用户原话：「我
    # 写了 nai 了！前缀已经是 nai 了！」）。画风词留在描述里不动——它对 NAI
    # 只是画面内容，不是渠道。
    lead = _LEAD_SEP_RE.sub("", text, count=1)
    hm = _FIXED_CHAN_RE.match(lead)
    if hm:
        skill = _fixed_chan(hm.group(0), text)
        desc = _DESC_TAIL_RE.sub("", lead[hm.end():].strip())
        desc = re.sub(r"^[\s,，、:：]+|[\s，、]+$", "", desc)
        return skill, desc

    # ①-2 krea2 系的**通用词**后缀（写实 / 通用 / 奶油 / 柔光 / 日系）：
    # 同样只认**开头**这一次，且后跟分隔符（2026-10-16 用户拍板放开，理由
    # 见 `_KREA2_PLAIN_RE`）。放在固定渠道词之后，所以「nai 写实 …」这种
    # 前面点了名的一律按那个渠道走；档位词同理（`三档 写实 …` 开头是档位，
    # 这里不匹配，照旧落 `hd_3_clear`）。
    pm = _KREA2_PLAIN_RE.match(lead)
    if pm:
        skill = _fixed_chan(pm.group(1), text)
        desc = _DESC_TAIL_RE.sub("", lead[pm.end():].strip())
        desc = re.sub(r"^[\s,，、。:：]+|[\s，、]+$", "", desc)
        return skill, desc

    tier, style, rest = _lead_commands(text)
    if tier is not None and style is None:
        style, rest = _fix_typo_style(rest)

    if tier is None and style is None:
        # ② 开头没有命令词 → 固定渠道词和档位词都可能在句子中间
        # （「这个猪 跑 nai」「画个女孩 三档」），**取位置最靠前的那个**。
        hits = []
        fm = _FIXED_CHAN_RE.search(text)
        if fm:
            hits.append((fm.start(), "fixed", fm))
        # 渠道 id 原名（复合名 + 命中白名单），跟「fixed」同一档：
        # 它同样是「用户点名的渠道」，只是写的是机器人自己印的那个 id。
        # finditer 按位置升序，第一个命中的就是最靠前的那个。
        allowed = set(_allowed_skills())
        for im in _SKILL_ID_RE.finditer(text):
            if im.group(0).lower() in allowed:
                hits.append((im.start(), "fixed", im))
                break
        tm = _TIER_RE.search(text)
        if tm:
            hits.append((tm.start(), "tier", tm))
        if not hits:
            return None, text
        _pos, kind, m = min(hits, key=lambda h: h[0])
        if kind == "fixed":
            skill = _fixed_chan(m.group(0), text)
            desc = text[:m.start()] + " " + text[m.end():]
            desc = _DESC_TAIL_RE.sub("", desc.strip())
            desc = re.sub(r"^[\s,，、:：\-]+|[\s,，、:：\-]+$", "", desc)
            return skill, desc
        # 句子中间的档位词：它后面紧跟的画风词一并认，档位词本身抠掉。
        tier, style, rest = _lead_commands(text[m.start():])
        if style is None:
            style, rest = _fix_typo_style(rest)
        rest = text[:m.start()] + " " + rest

    skill = _tier_skill(tier, style)
    desc = _DESC_TAIL_RE.sub("", rest.strip())
    desc = re.sub(r"^[\s,，、:：]+|[\s,，、:：]+$", "", desc)
    return skill, desc


# ─── 成品提示词轮（NAI 权重串 `::`）与 AI 判渠道 ────────────
#
# 2026-10-05 用户拍板，两条硬要求：
#   ① 他开头写了渠道词（nai）就**必须**走那个渠道——「我要用 nai，大模型
#      为什么不能自己判断」：能判的交给他判，判不出**不许**静默换 anima。
#   ② 带权号的画师串（`1.1::artist:x::`、`-1::_multiple_views::`）是**成品
#      提示词**，权号语法一个字不许动。以前三处转译模板写着「禁止权重语法
#      ::」，结果 19:23 群聊那次渠道对了、权重却被抹平成平铺 tag——对 NAI
#      而言 `::` 是官方语法，那条禁令本来就不该套在它身上。
#
# ⚠️ 2026-10-05 晚用户加码（原话：「全部都要求过 ai，ai 必须参与决策，绝对
#    不能绕过 ai！」）：成品串**不再零转译直通**，照样过一次 AI（见
#    `_translate(..., weighted=True)`）。代码的活儿只剩「认出开头的渠道词」，
#    正文交给 AI；模板里把「权号/画师串/负号/换行一律原样保留」写成硬要求，
#    免得模型把成品串翻译成平铺 tag。
_FINAL_PROMPT_RE = re.compile(r"::")


def _named_channel(text):
    """原文**开头**有没有明确点名的固定渠道词。有 → (skill, 剥掉该词的正文)。

    比 `_parse_channel` 保守，专为成品串服务：
    - 只认固定渠道词，不认档位/画风词（成品串里的 `soft_focus`、`clear sky`
      会被那边当画风误吃）；
    - 点名词必须出现在第一个 `::` **之前**——串正文里出现的 `nai` 是 tag，
      不是指令（边界正则与 `_FIXED_CHAN_RE` 同源，前后连下划线都不许挨着）。
    """
    text = text or ""
    m = _FIXED_CHAN_RE.search(text)
    first_w = text.find("::")
    if not m or (first_w >= 0 and m.start() > first_w):
        return None, text
    skill = _fixed_chan(m.group(0), text)
    # 只抠掉那一个词本身，**其余字节一律不动**（换行、连续空格、结尾逗号都
    # 原样保留——用户要的是「一个字不改」，替他压段落或抹掉标点就是改）。
    # 只清开头那个因抠词留下的孤立分隔符，且不碰 `-`：`-1::tag::` 的负号
    # 是语义（负向权重），吃掉它整段负面提示词就变正面了。
    rest = text[:m.start()] + text[m.end():]
    rest = re.sub(r"^[\s,，、:：]+", "", rest)
    rest = re.sub(r"\s+$", "", rest)
    return skill, rest


def _weighted_channel(text):
    """成品串的渠道判定：返回 (skill or None, 正文)。

    只认**第一个 `::` 之前**的命令词——串正文里出现的 `nai` / `soft_focus`
    是 tag，不是指令（`_named_channel` 认固定渠道词，`_lead_commands` 认
    档位/画风）。正文只剥掉开头那串命令词，其余一个字不动。
    """
    named, body = _named_channel(text)
    if named:
        return named, body
    cut = text.find("::")
    tier, style, _rest = _lead_commands(text[:cut] if cut >= 0 else text)
    if tier is None and style is None:
        return None, text
    return _tier_skill(tier, style), _lead_commands(text)[2]


_LEAD_TOKEN_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]{1,7})(?![A-Za-z0-9_])")

# 开头的渠道词打错、又同时像两个渠道时的回问（不赌、不静默兜底）。
_LEAD_AMBIGUOUS_TEXT = ("开头那个词我不确定是哪个渠道——你说的可能是 %s。"
                        "把渠道词写清楚再发一次就行（只回一个词也可以）。")


def _lead_typo_channel(text):
    """开头那个**代码认不出**的 ASCII 短词，可能是打错的渠道词。

    2026-10-05 私聊实录：「MAI 正面提示词： 真人 Cosplay 阿米娅…」——MAI 是
    nai 手滑，代码正则认不出就等于没点渠道，整条掉进默认档 anima_soft。
    判据用编辑距离，**不叫模型自由猜**：实测同样这条输入，路由器一次回空串、
    一次回 qwen_image_v1，渠道判定不能靠运气。规则和画风词打错（glss→gloss）
    同源：只贴得回**一个**渠道就当打错直接锁定；几个都像就返回候选让调用方
    回问；一个都不像就当没这回事（普通聊天不白烧任何调用）。
    返回 (skill or None, 去掉该词的正文, 候选渠道词元组)。
    """
    m = _LEAD_TOKEN_RE.match(text)
    if not m:
        return None, text, ()
    token = m.group(1)
    rest = text[m.end():]
    # 只在「开头独立 ASCII 词 + 正文是中文描述」时判：裸英文 tag 的第一个词是
    # 提示词本体（那是直通轮），问句是私聊问答轮，都不该被当成打错的渠道词。
    if (_is_english_tags(text) or _QA_RE.search(rest)
            or not re.search(r"[\u4e00-\u9fff]", rest)):
        return None, text, ()
    # 候选池只放 ASCII 词：krea2 那 8 个中文长名也是渠道词，但输入 token 是
    # `_LEAD_TOKEN_RE` 抠出来的 ASCII 词，拿它去跟中文串比编辑距离只会得到
    # 「krea → krea2米山舞」这种看似命中、实则随机的候选，回问文案也没法看。
    #
    # 2026-12-04：再加**复合 id**（带 `-` / `_`、长度 ≥5）——群友手打
    # 「anima-lien」「krea2-miyanzu」这种才有得贴。**不收回 `silver` / `jank`
    # 这类单词 id**：短词容易劫持「s 一张图」，那是既有教训（见上方注释）。
    pool = set(k for k in _FIXED_CHAN_MAP if k.isascii())
    pool.update(s for s in _allowed_skills()
                if ("-" in s or "_" in s) and len(s) >= 5)
    cands = difflib.get_close_matches(token.lower(), sorted(pool),
                                      n=3, cutoff=0.6)
    body = re.sub(r"^[\s,，、:：]+", "", _LEAD_SEP_RE.sub("", rest, count=1))
    body = _DESC_TAIL_RE.sub("", body).strip()
    if len(cands) == 1:
        skill = _chan_norm_map().get(_norm_chan_key(cands[0]))
        return (skill or _FIXED_CHAN_MAP.get(cands[0], cands[0])), body, ()
    return None, body, tuple(cands)


# 成品串但两边都判不出渠道时的回问（零入队，绝不静默跑默认档）。
_FINAL_PROMPT_NO_CHAN_TEXT = (
    "这段带权号的提示词我照原样收下了，但这轮没说渠道，我不敢替你选"
    "（选错就是整张图换风味）。在前面补一个渠道词再发："
    "nai（画师串/权号这种写法就是它的）/ silver（单张·最快）/ "
    "anima（三档）/ sd / qwen / nffa / jank / krea2米山舞"
    "（krea2 系 14 条按风格拆，点名要带风格词）。")


MENU_TEXT = (
    "🎨 三种出图方式\n"
    "@我 + 描述（中英都行）\n"
    "今日老婆 / 随机萝莉 / 随机兽耳 / 随机女仆\n"
    "贴一段英文提示词\n"
    # 2026-11-29 晚放回 silver-hd：短菜单不列渠道清单，但「要更大的图」这条
    # 得让人看得见（同 2026-10-07 的拍板）。放在「三种方式」之后另起一行，
    # 不许插进那三条里——上面那行写的就是「三种」。
    "要更大的图：点名 silver-hd（3x 超清，慢、单张约 18 MB）\n"
    "\n"
    "引用一张图：\n"
    "+「三档」照着画 ｜ 「反推提示词」给纯英文 tag\n"
    "+ 说需求 = 照这张改词重画 ｜ 「qwen 图生图」= 只改那一处\n"
    "\n"
    "📇 造卡：一句话出角色卡（设定 + 封面，合成一张卡片）\n"
    "　渠道 造卡 需求 ｜ 例：anima线条 造卡 一个傲娇的女高中生\n"
    "　渠道可省，省了走 anima-line · 封面按该渠道默认分辨率出，两三分钟\n"
    "　引用那张卡片说「重新生成」→ 只换种子重画封面\n"
    "\n"
    "🀄 moss漫画：一句话出一页漫画（编剧写分镜 + 台词），可以连载\n"
    "　例：moss漫画 雨夜便利店，两个陌生人共用一把伞\n"
    "　默认六格 · 1024×1536 · 约 100~250 秒\n"
    "　续/重画/合集：先引用那一页的图再发命令\n"
    "　完整玩法：说「moss漫画说明书」\n"
    "\n"
    "「/更多渠道」= 档位/画风/其他AI ｜ 「使用指南」= 详细玩法\n"
    "「/画廊」= 看大家出过的图（私聊发你网址，私聊直接说「画廊」也行）\n"
    "「/漫画台」= 写剧本 + 跑漫画的工作台（私聊发你网址）\n"
    "「/工作台」= 一句话直接要图的聊天界面（私聊发你网址，说「工作台」也行）"
)

GUIDE_TEXT = (
    "🎨 使用指南 · 一行一项\n"
    "@我（或喊「大大怪」）+ 渠道 + 描述就能出图。\n"
    "\n"
    "【怎么写】渠道名写在最前面，后面接需求\n"
    "　不写渠道 → silver 单张快出（默认渠道）\n"
    "　silver 水晶城堡 ｜ 单张快出 · 不写渠道也是它\n"
    "　anima 女骑士 ｜ 三档 + 2x 像素放大（3072×4608）\n"
    "　anima gloss 女骑士 ｜ gloss 油亮\n"
    "　三档 clear 水晶城堡 ｜ 跟 anima 等价\n"
    "　anima 1girl, blue hair ｜ 英文照过 AI\n"
    "　只说画风词（clear/soft/gloss/curvy）→ 也是三档\n"
    "\n"
    "【档位】只剩三档（快档 / 最小档 / 二档 2026-10-07 取消）\n"
    "　　　说 anima 或三档都行 · 不写渠道词 = silver 单张\n"
    "\n"
    "【画风】clear 清晰 ｜ curvy 肉感\n"
    "　　　gloss 油亮 ｜ soft 柔和\n"
    "　　　打错或没打 → 按该档默认\n"
    "\n"
    "【点名渠道】把渠道名写最前面就行\n"
    # 2026-11-29 晚放回 silver-hd（当天早上刚归档）。尺寸按开关走：旁路开
    # （默认）时与 silver 同尺寸，关掉才出 3696×5520。
    "　silver-hd　silver 的 3x 超清版（3696×5520；放大开关开着时同 silver 尺寸）\n"
    "　anima多图　双模型两段 · 一次 3 张（要明说）\n"
    "　rs29　跟 anima clear 同参数，底模换 realskin 2.9（更新版）\n"
    "　jank　NoobAI 自定义（有权号词就用它）\n"
    "　anima线条　anima 堆 6 条 LoRA 的版本 · 2456×3686\n"
    "　anima 2s　同上，一段底模换成 realskin 2.9B · 15+10 步 · 双 er_sde\n"
    "　anima写实　同上，一段底模换成 AnimeReality\n"
    "　anima鬼针草　anima 堆 7 条 LoRA 的混搭 · 2048×3072\n"
    "　qwen　慢·写实·能在图里写中文字｜25 步 · 1024×1536 · 真人 LoRA · 2x\n"
    "　qwen角色设定表　7 分区 character design sheet（2304×1536 / 16 步）\n"
    "　qwen修复　引用图 → 去糊/去噪修清楚（1536 面积档 / 25 步）\n"
    "　sd　　一次多张，多段用 --- 分隔\n"
    "　krea2系　14 条按风格拆：krea2米山舞 / krea2日系 / krea2亚洲真人\n"
    "　　　　　/ krea2动漫真人 / krea2真人cos / krea2宝可梦\n"
    "　　　　　/ krea2柔光 / krea2奶油 / krea2写实 / krea2通用\n"
    "　　　　　/ krea2铭音 / krea2鬼针草 / krea2铭鬼 / krea2极光\n"
    "　　　　　（点名要带风格词；极光有图生图）\n"
    "　nffa　　插画感\n"
    "　cunny　超分重渠道 · 单张 2~4 分钟\n"
    "　miao　　皮肤质感滑嫩 · 2x 出 3072×4608\n"
    "　moss　　MOSS-Image · 图里写中英文最准 · **20 步 896×1344 约 60 秒**\n"
    "　　　　　（只挂 nai5 一个 LoRA，触发词自动加，不用写 @//neoanime/；\n"
    "　　　　　8/50 步档与横版都已下架，说「moss横屏」也落这一条）\n"
    "　moss光影 同骨架的多 LoRA 光影组合（光影 + nai5 + 米山舞 + 光润皮肤）\n"
    "　　　　　· 写实向 · 点名「moss光影」才走\n"
    # 2026-12-06 封存：NAI 账号已停用，菜单里不再列这条（隐藏不是删除，
    # NAI_VISIBLE 改回 True 就恢复）。
    + ("　nai　　 NovelAI 云端 · 认画师串/权号\n" if NAI_VISIBLE else "")
    + "\n"
    "【引用玩法】\n"
    "　引用提示词 + 只发渠道词 → 照跑\n"
    "　（豆包的客套话整段复制也认，自动抽英文本体）\n"
    "　引用图 +「提取提示词」→ 给当初那串词（零调用）\n"
    "　引用图 +「反推提示词」→ 纯英文 tag 反推（零 AI）\n"
    "　引用图 + 说需求（「把头发改成银色」）→ 改词后同渠道重画\n"
    "　引用图 + 只@我 → 反推\n"
    "　引用图 + 档位 / 「生成这个」→ 反推后生成\n"
    "　引用图 +「qwen 图生图 + 怎么改」→ 只改那一处（1~2 分钟）\n"
    "　引用图 +「qwen修复」→ 把这张图修清楚（不放大）\n"
    "　出图回执 +「再来一张」→ 换种子重跑\n"
    "\n"
    "【造卡】一句话出角色卡：六项设定 + 封面（走渠道默认尺寸）\n"
    "　写法：渠道 造卡 需求（渠道可省，省了走 anima-line）\n"
    "　例：anima线条 造卡 一个傲娇的女高中生 ｜ krea2 造卡 古代女帝\n"
    "　两三分钟回一张聊天记录卡片：封面 + 开场白/简介/说话风格/\n"
    "　背景记忆/补充规则，都是照着星陨AI 创建表单的框写的，\n"
    "　复制粘贴就能建卡\n"
    "　不满意 → 引用那张卡片说「重新生成」：只换种子重画封面，\n"
    "　设定一个字不动、也不再重发一遍\n"
    "　封面过不过审跟普通生图同一个开关\n"
    "\n"
    "【moss漫画】一句话出一页四格，编剧自己写分镜和台词\n"
    "　写法：moss漫画 一句话剧情\n"
    "　例：moss漫画 雨夜便利店，两个陌生人共用一把伞\n"
    "　　moss漫画 清晨，一只胖橘猫跳上还在睡觉的男主人胸口\n"
    "　720×1280 竖屏（抖音 9:16）、30 步、约 90 秒\n"
    "　不用写 tag、不用写画风——它吃自然语言，风格按剧情自己定\n"
    "　先回一句标题 + 四格台词，再出图：理解跑偏了这时候就能喊停\n"
    "\n"
    "【随机口令】今日老婆 ｜ 随机萝莉 / 兽耳 / 女仆\n"
    "\n"
    "【画廊】私聊说「画廊」或发「/画廊」→ 给网址，进去看大家出过的图\n"
    "　（私聊里不打斜杠也认：「画廊」「发画廊」「画廊链接」都行）\n"
    "　要填 QQ 号 + 私聊验证码才能进 · 能点赞/收藏/下载\n"
    "　群里发只回一句「私聊我发你」，不发链接\n"
    "\n"
    "【工作台】私聊说「工作台」或发「/工作台」→ 一句话直接要图的聊天界面\n"
    "　（和画廊不是同一个地方：画廊是作品墙，工作台是聊天里出图）\n"
    "\n"
    "【跑图台】私聊说「跑图台」→ 给带令牌的网址，挑一套随心配预设直接出图\n"
    "【换装】私聊说「换装」→ 给双图换装/换姿势网页（带图片就不认，照旧改图）\n"
    "\n"
    "【漫画台】私聊发「/漫画台」→ 给网址，进去写剧本 + 跑漫画\n"
    "　一句话出剧本、一键跑 10 格：底图优先队列约 150 秒，跑完自动加气泡台词\n"
    "　要填 QQ 号 + 私聊验证码才能进 · 漫画次数用完找站长加\n"
    "\n"
    "提示词用中文描述就行，我来转成画法。"
)

# 「/更多渠道」：把全部跑法一行一项罗列（2026-10-07 用户定稿排版——
# 渠道名英文左列、右边接一句人话解释；只留一组例子；方括号分段。
# QQ 是比例字体，列对齐用全角空格「　」比半角稳）。
#
# 2026-10-21 重排（用户：「/更多渠道 也是写不清楚，一大堆字」）。改了三件事，
# 文本反而更长——**这是有意的**：回执被压到只留 5 个常用渠道（见
# `generate_image._RECEIPT_NOTE_DEFAULT`），原来挂在回执上的玩法必须在这里
# 找得到，否则就从群友眼前彻底消失了。长的代价只落在**主动查的人**身上，
# 而回执是每张图都跟着发、被动刷屏的那一条。
#   ① 常用 5 个（anima / krea2 / qwen / miao / silver）置顶并标 ★，
#      判据是 `state/image_log.jsonl` 6799 张账本的实际频次；
#   ② 补齐回执里删掉的玩法：横屏 / 漫画 / 聊角色 / 造卡，集中进【一句话玩法】；
#   ③ 顺序按「群友实际会问什么」排：默认 → 常用 → 其他渠道 → 一句话玩法 →
#      引用玩法。原来引用玩法夹在渠道中间，查到一半要往上翻。
MORE_CHAN_TEXT = (
    "🧭 全部渠道\n"
    "用法：渠道名 + 需求　例：anima 女骑士 ｜ krea2 日系 银发少女\n"
    "★ 是群里最常用的\n"
    "\n"
    "【★默认】silver\n"
    "【★anima】anima ｜ 画风加 clear / curvy / gloss / soft\n"
    "　　　　　rs29 = 同 clear，底模换 realskin 2.9（更新版）\n"
    "【★krea2】krea2 ｜ 风格加 米山舞 / 日系 / 亚洲真人 / 动漫真人 / 真人cos / 宝可梦\n"
    "　　　　　柔光 / 奶油 / 写实 / 通用 / 铭音 / 鬼针草 / 铭鬼 / 极光（极光有图生图）\n"
    "【★qwen】qwen ｜ 25 步 / 1024×1536 / 真人 LoRA（图生图 1248 面积档，均不放大）\n"
    "【★miao】miao\n"
    "\n"
    "【其他】moss ｜ moss光影 ｜ silver-hd（3x 超清，慢）\n"
    "　　　　qwen角色设定表 ｜ qwen修复 ｜ 半厚涂 ｜ sf ｜ anima多图\n"
    "　　　　anima线条 ｜ anima 2s ｜ anima 2n ｜ anima写实 ｜ anima鬼针草 ｜ anima肉感 ｜ anima光润 ｜ anima ae ｜ anima mh ｜ Q版 ｜ anima淡彩 ｜ jank\n"
    "　　　　sd ｜ nffa ｜ cunny ｜ nai\n"
    "\n"
    "【随心配】随心配 白毛少女　（底模随机选 2 + 画风 LoRA 随机选 5，抽卡出图，\n"
    "　　　　　点角色照挂 LoRA；caption 里带回这次抽到的模型 + LoRA + seed）\n"
    "\n"
    "【玩法】\n"
    "横屏：silver 横屏 一个女孩\n"
    "漫画：silver漫画 10个 雷电将军在樱花树下\n"
    "moss漫画：moss漫画 雨夜便利店，两个陌生人共用一把伞（一页四格）\n"
    "造卡：anima-line 造卡 需求 ｜ 引用卡片说「重新生成」换种子\n"
    "随机：今日老婆 ｜ 随机萝莉 ｜ 随机兽耳 ｜ 随机女仆\n"
    "聊天：#角色扮演 ｜ #角色名\n"
    "剧情：gal 开局 → 回 A/B 推进 ｜ gal 状态 / 存档 / 读档 / 结束\n"
    "\n"
    "【引用】\n"
    "引用图：提取提示词 / 反推提示词 / 说需求改图\n"
    "引用回执：再来一张 = 换种子"
)

# 随机口令与今日老婆（2026-10-05）：斜杠可带可不带，认纯口令。
_RANDOM_CMD_RE = re.compile(r"^\s*/?\s*随机(萝莉|兽耳|女仆)\s*$")
_WAIFU_CMD_RE = re.compile(r"^\s*/?\s*今日老婆\s*$")
# 「/更多渠道」按**关键词**识别（2026-10-05 用户口径）：消息里含「更多渠道」即回
# 全部跑法，不再要求整条精确匹配——用户实际发过「：更多渠道」（全角冒号）掉进兜底。
_MORE_CHAN_RE = re.compile(r"更多渠道")

# ─── 「/直通-」零 token 直出（2026-10-07 用户拍板）──────────
#
# 用户原话：「如果我要保留渠道+提示词直接生成…就应该是特定格式前缀来保证…
# 自己人想要跑的话，就不需要消耗 token 了」「严格点吧，默认后面接英文提示词」。
#
# **为什么必须带前缀**：裸写「silver 三档 1girl」代码不敢直接跑——它可能是
# 聊天、是讨论、是问句，必须过一次 AI 才知道是不是下单。前缀是用户**主动
# 拍板「这就是下单」**的信号，代码才敢跳过 AI、跳过搜索，零 token 直发。
#
# 格式：`/直通-<渠道段>|<英文提示词>`
#   - 前缀 `/直通-`（全角/半角斜杠都认），**顶格**（前面可留空格）。
#   - 渠道段与提示词之间用 **`|`（半角竖线）** 分隔——**刻意**不用 `-`：连字符
#     在提示词里到处都是（`blue-hair`、NAI 负号权号 `-1::tag::`），拿它当分隔
#     必撞车（10-07 实测 `三档-gloss-1girl` 会把 gloss 吞进正文）。`|` 在
#     danbooru/NAI 标签流里几乎不出现，语义又天然是「分段」。
#   - **第一个 `|` 之前** = 渠道段（里面用空格隔档位/画风：`三档 gloss`）。
#   - **第一个 `|` 之后** = 提示词，**原样直发**（`|`、`-`、`::` 一律不碰）。
#   - 没写 `|`（整条都是渠道段）→ 解析不出提示词 → 回一句提示，不入队。
# 严格匹配（用户要求）：渠道段解析不出渠道 → 落回原管道（交 AI），不猜。
_DIRECT_RE = re.compile(r"^\s*[\/／]\s*直通\s*[-－—]\s*(?P<body>.*?)\s*$",
                        re.S)
# 光有前缀、后面空的（`/直通-`）：`body` 为空，单独回格式提示。
_DIRECT_HEAD_RE = re.compile(r"^\s*[\/／]\s*直通\s*[-－—]\s*$")


def _parse_direct(text):
    """`/直通-` 前缀解析。返回 (skill, prompt, err)。

    命中前缀且渠道可认、提示词非空 → (skill, prompt, "")，调用方直接入队。
    其余情况 err 非空（调用方原样发回会话），skill 为 None：
      - 没写 `|`            → 提醒「用 | 分隔渠道和提示词」
      - 渠道段认不出         → 返回 ("", "", None) 哨兵：**落回原管道**（交 AI），
                              not 直通（严格匹配，不猜）。
    """
    m = _DIRECT_RE.match(text)
    if not m:
        return None, None, None
    body = m.group("body").strip()
    if not body:
        return None, None, ("直通格式：`/直通-渠道|英文提示词`\n"
                            "例：/直通-silver|1girl, blue hair\n"
                            "　　/直通-三档 gloss|1girl, blue hair")
    if "|" not in body:
        # 整条都是渠道段，没给提示词——多半是忘了写 `|`。
        return None, None, ("直通格式：`/直通-渠道|英文提示词`\n"
                            "渠道和提示词之间要用 `|` 隔开。\n"
                            "例：/直通-silver|1girl, blue hair\n"
                            "　　/直通-三档 gloss|1girl, blue hair")
    chan_seg, prompt = body.split("|", 1)
    prompt = prompt.strip()
    chan_seg = chan_seg.strip()
    if not prompt:
        return None, None, ("`|` 后面没写提示词。补上英文提示词再发，"
                            "例：/直通-silver|1girl, blue hair")
    # 渠道段 → 渠道 id。silver 是**默认单图档**，`_parse_channel` 平时不认这个
    # 单字（`silver hair, 1girl` 这种英文 tag 开场会被误判）；直通里显式写了就
    # 按单图档处理（用户给的例子里有它）。
    if chan_seg.strip().lower() == _FALLBACK_SKILL:
        return _FALLBACK_SKILL, prompt, ""
    skill, _desc = _parse_channel(chan_seg)
    if not skill:
        # 渠道段认不出 → 不直通，交回原管道（严格匹配）。用哨兵区分于 err。
        return "", None, None
    if skill not in _allowed_skills():
        return "", None, None
    return skill, prompt, ""

# ─── 「/自定义预设」─────────────────────────────────────────
# QQ 号 → 昵称，10 分钟缓存。列表里带上归属（`zdy-光影（小明）`）——
# 只列名字的话，40 个名字里挑一个，群友根本不知道该去找谁问。
_NICK_CACHE = {"ts": 0.0, "map": {}}


def _nick_lookup(qq):
    now = time.time()
    if now - _NICK_CACHE["ts"] > 600:
        try:
            rows = qq_api.get_friend_list() or []
            m = {}
            for f in rows:
                uid = str(f.get("user_id") or "")
                if uid:
                    m[uid] = (f.get("remark") or f.get("nickname") or "").strip()
            _NICK_CACHE["map"] = m
        except Exception:
            # 好友列表拿不到就只列名字，**不能因为查不到昵称就把整条指令废掉**
            log.warning("好友列表取不到，预设列表里不显示归属", exc_info=True)
        _NICK_CACHE["ts"] = now      # 失败也记时间，别每条消息都撞一次
    return _NICK_CACHE["map"].get(str(qq), "")


def _preset_pool_text():
    from app.features.image import lora_presets
    return lora_presets.describe_pool(nick=_nick_lookup)


def _preset_web_text():
    """`/预设网页` 的正文。零 LLM：只读一个文件，读不到就照实说。

    地址由 `friend_tunnel.py` 在拿到 Quick Tunnel 域名的那一刻写进
    `state/friend_url.txt`——隧道重启就换地址，缓存或硬编任何一个旧值都会
    发出一串打不开的链接。
    """
    from app.features.qq import friend_site
    url = friend_site.url()
    if not url:
        return ("群友页的隧道现在没开，所以没有地址可发（Quick Tunnel 每次重启"
                "都会换域名，旧的发过去也是打不开的）。\n"
                "让群主双击「启动群友隧道.bat」，起来之后这里就有了。")
    tgt, _tid = qq_api.current_context()
    if tgt == "group":
        # 群里只给一句（2026-10-30 用户拍板）：进页面本来就要 QQ 号 + 私聊
        # 验证码、陌生人进不去，但也没必要把入口挂在群里。
        return "群友页的网址我私聊发你——先加我好友，私聊发「预设网页」就行。"
    return ("群友页：%s\n"
            "打开后填你的 QQ 号，点「获取验证码」，验证码会发到这个私聊里。\n"
            "进去可以调 LoRA 组合、存成预设；之后私聊或群里发"
            "「zdy-名字 + 提示词」就能直接用那套。" % url)


def _gallery_text():
    """`/画廊` 的正文。零 LLM：只读一个文件，拼上 `/gallery`。

    地址 = `state/friend_url.txt` 里的隧道地址 + `/gallery`。
    隧道没开就照实说，不猜旧地址（旧域名早就 1033 了）。

    **2026-11-25 用户纠正**：以前这里发的是 `/workspace/`（新界面），那是
    「工作台」，不是画廊。画廊那一侧才是自定义预设 / 提示词工坊 / 角色扮演
    / 漫画台 / 小说模式的集合地，所以现在发 `/gallery`，由 5175 出真正的
    作品墙（见 friend_app.py 的 gallery_page）。
    """
    from app.features.qq import friend_site
    url = friend_site.url()
    if not url:
        return ("画廊在群友页里，隧道现在没开，所以没有地址可发"
                "（Quick Tunnel 每次重启都会换域名，旧的发过去也是打不开的）。\n"
                "让群主双击「启动群友隧道.bat」，起来之后这里就有了。")
    tgt, _tid = qq_api.current_context()
    if tgt == "group":
        # 群里只给一句（和「预设网页」同口径）：内容本来就要登录才看得到，
        # 入口也没必要挂在群里。
        return "画廊在群友页里，网址我私聊发你——先加我好友，私聊发「画廊」就行（不用加斜杠）。"
    # `?from=qq` 是给 5175 的解锁标记：/play 会在浏览器里种 7 天的 fr_solo，
    # 之后访问画廊页会被 _gate 挡回游客页。带这个参数的只可能是刚从 QQ 指令
    # 拿到的链接，网关会先清标记再按正常鉴权走（未登录 → 登录页）。
    return ("画廊：%s/gallery?from=qq\n"
            "打开后填你的 QQ 号，点「获取验证码」，验证码会发到这个私聊里。\n"
            "进去是作品墙，点开一张能收藏、下载；右上角是各功能入口"
            "（预设 / 工坊 / 扮演 / 漫画台 / 小说）。" % url)


def _workbench_text():
    """`/工作台` 的正文。零 LLM：只读一个文件，拼上 `/workspace/`。

    工作台 = 聊天优先的新界面（`/workspace/`）。它和「画廊」不是一回事
    （2026-11-25 用户澄清）：那边是作品墙 + 各种功能入口，这边是一句话直接
    开口要图。
    """
    from app.features.qq import friend_site
    url = friend_site.url()
    if not url:
        return ("工作台在群友页里，隧道现在没开，所以没有地址可发"
                "（Quick Tunnel 每次重启都会换域名，旧的发过去也是打不开的）。\n"
                "让群主双击「启动群友隧道.bat」，起来之后这里就有了。")
    tgt, _tid = qq_api.current_context()
    if tgt == "group":
        return "工作台在群友页里，网址我私聊发你——先加我好友，私聊发「工作台」就行（不用加斜杠）。"
    return ("工作台：%s/workspace/?from=qq\n"
            "打开后填你的 QQ 号，点「获取验证码」，验证码会发到这个私聊里。\n"
            "在里面直接说想要什么就能出图，画好会自动弹出来；出过的图往下翻都在。"
            % url)


def _comic_studio_text():
    """`/漫画台` 的正文。零 LLM：只读一个文件，拼上 `/comic`。

    地址 = 隧道地址 + `/comic`，5175 出群友版漫画台
    （`comic_studio_friend.html`）。隧道没开照实说，不猜旧地址。
    `?from=qq` 与 /画廊 同一个作用：5175 的 _gate 会先解开 /play 的页面锁
    再按正常鉴权走（未登录 → 登录页）。

    **2026-11-25 用户纠正**：以前这里也发 `/workspace/`，和画廊、工作台
    撞成同一个落地页，用户点「漫画台」进的是聊天界面。
    """
    from app.features.qq import friend_site
    url = friend_site.url()
    if not url:
        return ("漫画台在群友页里，隧道现在没开，所以没有地址可发"
                "（Quick Tunnel 每次重启都会换域名，旧的发过去也是打不开的）。\n"
                "让群主双击「启动群友隧道.bat」，起来之后这里就有了。")
    tgt, _tid = qq_api.current_context()
    if tgt == "group":
        # 群里只给一句（和「/画廊」同口径）：进页面本来就要 QQ 号 + 私聊
        # 验证码，入口也没必要挂在群里。
        return "漫画台在群友页里，网址我私聊发你——先加我好友，私聊发「/漫画台」就行。"
    return ("漫画台：%s/comic?from=qq\n"
            "打开后填你的 QQ 号，点「获取验证码」，验证码会发到这个私聊里。\n"
            "写一句话剧情就能成书，出完的漫画在这台的「我的漫画作品」里逐页重画。"
            % url)


def _outfit_text():
    """`/换装` 的正文。零 LLM：读隧道地址 + 签一个带来源的令牌拼 /outfit。

    令牌把「结果推回哪个会话」编进链接，所以私聊发的链接回私聊、群发的回群，
    不用登录、不用记账号。6 小时过期（隧道域名会变，旧的发过去也打不开）。
    """
    from app.features.qq import friend_site
    from app.gateways import friend_auth
    from app.features.qq import api as qq_api
    url = friend_site.url()
    if not url:
        return ("换装页现在打不开——隧道没开，让群主双击"
                "「启动群友隧道.bat」，起来之后再发 /换装。")
    tgt, tid = qq_api.current_context()
    if not tgt or not tid:
        return "认不出你从哪发的，重新私聊我发一次 /换装。"
    k = friend_auth.make_outfit_token(tgt, tid)
    if not k:
        return "这个会话没法发换装链接，私聊我发 /换装 试试。"
    where = "这里" if tgt == "private" else "本群"
    return ("换装：%s/outfit?k=%s\n"
            "打开后左边传「衣服/姿势来源」、右边传「要被换的人」，"
            "选换衣服或换姿势，出好图我直接发回%s。\n"
            "（链接 6 小时内有效，别转发给不认识的人）" % (url, k, where))


def _save_preset_text(raw_name):
    """`/存预设 名字`：把最近一次随心配配方存成命名预设（2026-11-13）。

    配方来源 = `anima_random.load_last()`（最近一次随心配抽卡落盘的那份）。
    没存过（还没玩过随心配 / 重启后还没抽）就照实说，不瞎编。
    同名覆盖（用户拍板）。
    存成功后，若最近那次抽卡已出图（`image_rel` 有值），顺手把那张成品图
    复制成预设封面（2026-11-13 用户拍板：预设封面自动抓大大怪刚出的图，
    不用图片管理页手动存）。
    """
    from app.features.image import anima_random
    from app.features.bench import api as runbench_api
    last = anima_random.load_last()
    if not last:
        return ("还没存到随心配配方——先玩一次「随心配」出图，"
                "再发 /存预设 名字 就能把那次抽到的配方存下来。")
    name, err = runbench_api.save(
        raw_name, last.get("models"), last.get("loras"), seed=last.get("seed"))
    if err:
        return err
    n_model = len(last.get("models") or [])
    n_lora = len(last.get("loras") or [])
    # 抓封面：只做「有图就复制」这个事实动作，图没有就留空，不编不猜。
    cover_note = ""
    image_rel = last.get("image_rel") or ""
    if image_rel:
        from app.features.image import comfy_out
        src = comfy_out.local_output_file(image_rel)
        if src and os.path.isfile(src):
            ok_cov, _err = runbench_api.save_cover(name, src)
            if ok_cov:
                cover_note = "（封面已抓这张图）"
    return ("已存预设「%s」（%d 底模 + %d LoRA）。%s\n"
            "以后发「随心配 %s」就能按这套配方出图。"
            % (name, n_model, n_lora, cover_note, name))


def _list_preset_text():
    """`/预设列表`：列出所有已存的随心配预设名（2026-11-13）。零 LLM。"""
    from app.features.bench import api as runbench_api
    names = runbench_api.list_names()
    if not names:
        return ("还没有存过预设。玩「随心配」出图后，发 /存预设 名字 就能存下来。")
    return "已存的随心配预设（%d 个）：\n%s" % (
        len(names), "、".join(names))


def _runbench_text():
    """`/跑图台` 的正文。零 LLM：读隧道地址 + 签带来源的令牌拼 /runbench。

    和 `/换装` 完全同款：令牌把「结果推回哪个会话」编进链接，免登录、不记
    账号，分享给别人也能用，结果仍回原会话。6 小时过期。
    """
    from app.features.qq import friend_site
    from app.gateways import friend_auth
    from app.features.qq import api as qq_api
    url = friend_site.url()
    if not url:
        return ("跑图台现在打不开——隧道没开，让群主双击"
                "「启动群友隧道.bat」，起来之后再发 /跑图台。")
    tgt, tid = qq_api.current_context()
    if not tgt or not tid:
        return "认不出你从哪发的，重新私聊我发一次 /跑图台。"
    k = friend_auth.make_runbench_token(tgt, tid)
    if not k:
        return "这个会话没法发跑图台链接，私聊我发 /跑图台 试试。"
    where = "这里" if tgt == "private" else "本群"
    return ("跑图台：%s/runbench?k=%s\n"
            "打开后点一张「官方渠道」卡片，填一句提示词，就用那个渠道出图，"
            "出好我直接发回%s。\n"
            "（链接 6 小时内有效，别转发给不认识的人）" % (url, k, where))


# ─── 提示词的「写法 + 语言」按渠道分家 ─────────────────────
# 2026-10-05 用户点名要明确写进模板：「如果我给的是中文的需求，他要翻译成
# 英文再跑图」——**这条必须明写**，不然模型看到中文输入很容易把中文原样抄进
# prompt（以前是靠「danbooru 标签式英文」顺带暗示，不够硬）。
# 写法分家（对齐 skills/qwen_image_v1/SKILL.md）：
#   - 标签渠道（hd_* / image_gen_v1 / krea2-* / nffa / nai）
#     → 逗号分隔的英文 danbooru 标签串
#   - qwen_image_v1 → **完整主谓宾的自然语言句子**，不写标签堆、不写负面词
#     （SKILL.md 原话：「这里写自然语言句子，不写标签」「英文最好，中文也认」）
# 唯一不翻译的：**要出现在画面里的文字**（招牌、台词、LOGO）——照原样用引号写。
_PROMPT_LANG_TAGS = (
    "prompt 写法：**英文 danbooru 标签串**（逗号分隔短语）。"
    "**位置和关系不许省**：标签之间允许夹短语（on the left / leaning on the desk / "
    "holding a cup in her right hand），谁在谁左边、手放在哪必须写出来。"
    "**用户给的是中文需求就先翻译成英文再写，prompt 字段里不许出现中文**。")
_PROMPT_LANG_QWEN = (
    "prompt 写法：**完整主谓宾的英文自然语言句子**（不是标签堆、不写负面词）。"
    "把「谁在画面哪里、朝哪看、手扶在哪、和什么接触、光从哪来」用句子写清楚；"
    "用户给的是中文需求就翻成英文句子；"
    "**要出现在画面里的文字**（招牌、台词、LOGO）用引号原样写、别翻译。"
    # 2026-12-07：加字 / 改字这类请求整段可以直接用中文——qwen 的文本编码器
    # qwen3vl_8b 中文原生（comic.py 实测），为了凑英文把台词翻掉反而是 16:58
    # 那单丢字的主因之一。
    "**例外**：加文字 / 改画面文字这类请求，「加 / 改哪句」的指令与台词**直接写中文**，"
    "整段用中文写也完全可以，绝不许把台词翻译成英文。")
_PROMPT_LANG_ANY = (
    "prompt 写法：**一律英文**。用户给的是中文需求就先翻译成英文再写，"
    "prompt 字段里不许出现中文（**画面文字本身**、以及走 qwen 加字 / 改字时的"
    "「加 / 改哪句」指令除外，那两处必须原样保留中文）。默认渠道用 danbooru "
    "标签串（逗号分隔短语，允许夹位置/关系短语）；"
    "qwen_image_v1 与 krea2 系（Qwen-VL 文本编码器）写完整主谓宾的自然语言句子，"
    "**要出现在画面里的文字**（招牌、台词、LOGO）用引号原样写、别翻译。")


def _prompt_lang(skill):
    """按渠道给「写法 + 语言」那一句。skill 为空（渠道还没定）给通用版。

    2026-12-04 用户拍板：**按编码器分家**，不按「除 qwen 全是标签」一刀切。
    krea2 系挂的是 Qwen3-VL-4B、qwen 系是 Qwen3-VL-8B，都是语言模型编码，
    句子比标签串更能把空间关系带过去；CLIP 系（hd_* / sd / nffa / nai /
    silver）还是标签串为主，但允许夹关系短语。
    """
    if not skill:
        return _PROMPT_LANG_ANY
    s = str(skill).lower()
    if s.startswith("qwen") or s.startswith("krea2"):
        return _PROMPT_LANG_QWEN
    return _PROMPT_LANG_TAGS




# ─── 照片感通用写法（2026-10-23 用户拍板：从 qwen 专用提升成通用方法）──
# 来路：8 张同 seed 对照实测（产物在 `web/实测_qwen写实/`）。同一条需求写
# `photo-realistic ... natural skin texture`，出来是磨皮网红脸（面部高频能量
# 186，全场最低）；换成「皮肤分区 + 侧后轮廓光 + 一半脸进阴影」立刻像照片。
# 变量拆开验过：**光的方向是主因**（只留光、皮肤词全删也成立），皮肤词是次因。
#
# 2026-10-23 用户判定：这不是 qwen 专有，而是「照片感从哪来」的通用方法
# ——「其实完全可以直接加到我们的怎么写提示词里面，这个本身就是一个通用的
# 方法」。所以它从「点名 qwen 时附加的 chan_hint」改成正文里的一节，
# `_MASTER_TEMPLATE` 与 `_REVISE_TEMPLATE` 共用同一份。
# qwen 专有的那条（cfg=1.0、负向完全不生效）留在渠道表的 qwen 行，不混进通用规则。
#
# ⚠️ 里面的英文例子是实测配方，改措辞可以，**别删例子**——删了就退回
# 「写 white stockings 这种空词」，而那正是被证明无效的写法。
_REAL_PORTRAIT_RULES = (
    "\n【照片感从哪来】只在这轮要真人照片感时才套：原话明确要真人 / 照片感 / "
    "写实照片 / 抓拍感，或走 qwen 这轮要真实照片。**二次元、插画、漫画、赛璐璐、"
    "Q 版、贴纸风一条都不许用**——不写 pores / photograph / 抓拍 / 焦段，"
    "那些词会把画面拉成照片。\n"
    "- 光先定方向：主光从哪来、另一侧有没有轮廓光、另一半脸是不是落进阴影。"
    "例 `soft key light from the window plus a warm rim light from behind, "
    "the other side of the face falls into shadow`。只写 soft / natural lighting "
    "会得到平光，平光就是塑料感的来源。\n"
    "- 皮肤写物理状态和高光落点：半哑光的底，T 区（额头、鼻梁、鼻尖）有淡淡"
    "皮脂高光，脸颊 / 下颌 / 眼周保持哑光，鼻翼有细微毛孔，肤色轻微不均。\n"
    "- 皮肤缺陷词一次挑 2~3 个（pores / freckles / slight redness），"
    "写多了会放大成一张脏脸。\n"
    "- 织物同样写物理状态：织法、拉伸后的变形、拉伸处的透光、光在纤维上那层"
    "软反射。白丝 `sheer white stockings, fine knit weave, soft sheen along the "
    "thigh, slight gathering at the knee`。"
    "`white stockings` / `fabric texture` 这类词没有物理信息，等于没写。\n"
    "- 收尾补一句拍摄条件（焦段 / 光圈 / 胶片颗粒），再补「像朋友随手拍的抓拍，"
    "不是杂志拍摄」。\n"
    "- `photo-realistic`、`realistic`、`8k`、`masterpiece` 会把画面拉回精修"
    "写真的默认值，越写越假——它们不提供任何拍摄信息。\n"
)


# ─── 渠道专属写法（2026-11-18 用户拍板常驻公共固定块）────────────────
# 用户原话：「Qwen 规则和 Krea2 规则作为一个默认注入它会好一些……把 8100 字
# 变成 1 万字，但 1900 字是命中缓存的，费用并不多。」所以这两段是**固定
# 前缀**的一部分，不按当轮渠道临时拼——每轮都全量命中缓存，只在正文里
# 按渠道取用。两段加起来约 980 字（实测 979），别再把单条渠道规则散到模板各处。
# ─── Qwen 加文字 / 改文字（2026-12-07 补）──────────────────────────
#
# 起因：16:58 私聊 2831674699「qwen，附上文字"我奉命对你使用美人计…"」文字没加上，
# 而 16:24 群 1103174141「把文字改成"别这样子"」成功出字。逐条对照
# `app/features/comic/comic.py` 里跑通的加气泡规则（那边的注释全是实测踩坑），
# 失败那单有六处偏差：加字指令翻成了英文、文字用「」中文引号、没写载体形状与位置、
# 没写排版、缺正面保留句、「往图上加新文字」压根没有对应写法（旧规则只教了
# 「把原文 X 改成 Y」，而画面里本来没有原文，模型只能自由发挥）。
#
# qwen 的文本编码器是 qwen3vl_8b（中文原生），node 20 就是 TextEncodeQwenImage21：
# **正向提示词直接写中文即可**。画面上的台词更是必须原样保留原文——一句中文台词
# 翻成英文，画出来就是英文，等于把台词改错。
#
# 三条铁律与 comic.py 113-141 行同源：
#   ① 精确文本只用**英文双引号**包住，不加 `EXACT` / `文字：` 之类标记词
#      —— 带标记词时成品气泡里真画出过 "EXACT" 这个单词；
#   ② 原话里的中文引号 `「」『』“”` 先剥掉再包 —— qwen 会在中文引号处把一句
#      台词断成两个气泡（comic 04 格实测）；
#   ③ 不写否定句 —— cfg=1.0 时负向被完全抵消，而写在正向里的否定句反而诱发
#      幻觉（白熊效应，2026-10-11 用户点名）；要保住的东西正面列出来。
_QWEN_TEXT_RULES = (
    "- **往图上加文字 / 改画面文字**（qwen 最容易做错的一类，五条写全）：\n"
    "  ① **写中文，别翻英文**（编码器中文原生）；台词**一句都不许漏、不许翻译、"
    "不许只写前半句**，整句只用**一对**英文双引号包住（折成几行也只包这一对，"
    "别每行各加一对，否则会画成好几块字），原话的「」『』“”先剥掉——中文引号会被"
    "当断句边界。\n"
    "  ② **写载体**：白色圆角框 + 黑色细边框 + 黑体；海报 / 招牌写原有材质底色。\n"
    "  ③ **写位置**：人物脸部以外的空白处；有说话人就写「尾巴指向画面中的谁」，"
    "**别写左上 / 右上**——双人图会连错人。\n"
    "  ④ **写排版**：居中、每行不超过 8 个字、字迹清晰；**行数 = 字数 ÷ 8 向上取整**，"
    "34 字就写 5 行。**宁可多排几行，也不许删字或只写前半句**。\n"
    "  ⑤ **末尾正面保留句**：人物、服装、姿势、背景和画风保持不变。\n"
    "  · **加新文字**写「添加一个对话框，放人物脸部以外的空白处……」，"
    "别写「把原文改成」——原来没字。\n"
    "  · **改已有文字**写「哪里、原文、改成什么」+「字体字号颜色位置不变」，一次一处。\n"
)

_QWEN_RULES = (
    "\n【Qwen 专属规则｜走 qwen 时按这段写】\n"
    "- **什么时候才走 Qwen**（2026-12-14 收窄定位）：① 原图上编辑——改物件、"
    "换背景、改手改姿势、改画面文字、修复、多图融合；② 用户明确要真人照片感"
    "（「真人版 / 转真人 / 做成真实照片」）。**这条渠道底模挂的是真人 LoRA，"
    "选了它就是照片**：要二次元 / 插画 / 漫画 / 赛璐璐 / Q 版画风，别选 qwen，"
    "回 anima 系。纯文字描述、没提真人也没提编辑 → 不要往 qwen 上导。\n"
    "- Qwen 吃**自然语言句子**，不吃 tag 堆。用完整英文句子写清主体、服装、"
    "动作、镜头、光线；一个句子说一件事，别把 30 个 tag 用逗号串起来。"
    "**例外是画面文字与加字 / 改字指令：写中文**，见下面「往图上加文字」那条。\n"
    "- 换装不是换一个名词。必须把新衣服的**材质、织法、厚薄、褶皱、光泽、"
    "缝合线、与身体的接触阴影**写出来，再写「保留脸、发型、姿势、背景」。"
    "只写 `change her coat to red` 会得到一块贴上去的纯色皮，这就是贴图感的来源。\n"
    "- 改手 / 改肢体时，写清**解剖关系**和**布料互动**：手从口袋里抽出来时，"
    "口袋口的布料被带起、指节压在布料上、袖口堆叠在手腕。不要只写 "
    "`show her hands`。\n"
    "- 一次只交代一处改动最稳。要改衣服、手势、背景三件事，分三次调用；"
    "一次全塞进去，Qwen 会平均化，三处都只改一半。\n"
    "- cfg = 1.0，负面提示不生效，所有约束都写进正向句；"
    "`photo-realistic` / `realistic` / `8k` / `masterpiece` 是写实人像的负面词，"
    "别写（**要「真人版 / 动漫转真人」时除外**，见下面那条）。\n"
    # 2026-12-04 用户报「Qwen 明明能把图变真人版，为什么现在不行」。查证：
    # Qwen-Image-Edit 官方能力清单里就有「风格转换 · 动漫转真人」（2509 起，
    # 社区另有 qwen-anime-to-realistic LoRA）；本机渠道是 qwen-image-2.1 +
    # asianMix LoRA，同为编辑模型，同样能转。之前不行是**提示词侧没写这条能力**
    # ——模型只看到 krea2 / anima 的选项，就把它当「更精致」导去了 krea2-jiguang
    # （image_log 实证：真人类请求全落 krea2-jiguang / anima-line，无一走 qwen）。
    # 补一段能力表，约 500 字；用户同日把预算从 10500 抬到 12000。
    "- **Qwen 能做的编辑（全部靠参考图，不是凭空画）**：\n"
    "  ① **动漫转真人**（本机最强、别的渠道做不了）：二次元 / 插画 / 赛璐璐 → "
    "真实照片。保持脸型、五官、发型、服装、姿势、构图、背景不变，只把皮肤、"
    "发丝、布料换成真实材质和摄影级光影。**只有这一条要写 real photograph**，"
    "别抄到不转真人的轮次里。\n"
    "  ② 风格迁移（黑白漫画 / 水彩 / 厚涂 / 赛璐璐 / 素描线稿 / 复古胶片），"
    "画面结构不动、只换画法。**画法必须写死**（黑白写 `black and white manga, "
    "clean lineart, screentone shading, no color`）——只写 black and white 会出"
    "一张黑白照片，因为底模 baked 了真人 LoRA、cfg=1 负面词不生效。\n"
    "  ③ 老照片修复上色、去划痕降噪、增强细节。\n"
    "  ④ 去杂物 / 换背景 / 改手改姿势 / 换视角（人物一致性保留得好）。\n"
    "  ⑤ 多图融合（人物+人物 / 商品 / 场景，1~3 张最佳）；"
    "⑥ 字体 / 字号 / 颜色 / 材质级文字编辑。\n"
    + _QWEN_TEXT_RULES +
    "- 默认参数（代码已写死，不用你填）：文生图 25 步 / 1024×1536 / 真人 LoRA；"
    "图生图 25 步 / 1248 面积档（≈1024×1536）/ **denoise 1.0**，直出 1024×1536、"
    "不做末尾放大。Qwen 2.1 的参考图不进 latent（走 reference_latents），"
    "把 denoise 调低只会出平铺废图；要保原样就把「保留脸、姿势、背景、光线」"
    "写进正向句。\n"
)

_KREA2_RULES = (
    "\n【Krea2 专属规则｜走 krea2 时按这段写】\n"
    "- 骨架句 + 属性锚混写：动作分工、位置关系、物件先后写完整句子；"
    "发色、服饰材质、镜头参数用短语。\n"
    "- 顺序：骨架句在前，属性锚居中，镜头与光收尾。\n"
    "- 极光没有触发词，风格由渠道定；krea2 全系 cfg=1，负面词不生效，"
    "要保住的都写进正向句。\n"
    "- 换装写织物物理状态（织法、拉伸变形、透光、褶皱走向），"
    "只写 `white dress` 会得到一块没布感的色块。\n"
    "- `krea2-jiguang` 能接参考图（krea2 系里**唯一**能垫的一条，全站能垫的也只有它和 qwen）："
    "引用极光图 + 明确指向这张图改局部时用它"
    "（denoise 0.6，保住构图重画细节）；其余 krea2 渠道垫图已关、只能文生图。\n"
)

_CHANNEL_RULES = _QWEN_RULES + _KREA2_RULES

_NEGATION_RULE = (
    "### 否定要求不要进正向词\n"
    "正向 prompt 里每个词都会被模型当成要画出来的东西。打码、审查遮挡、马赛克化"
    "这类词不属于画面内容：写进去，模型会真在图上糊一块或加遮挡条。\n"
    "用户说不要某样东西、不要配饰、不要背景、不要额外物件时，不要在正向词里"
    "复述这个被否定的东西；只写要画出来的正面状态，不需要的物件直接省略。"
    "想让画面清楚，就写具体可见细节（五官、皮肤质感、衣料纹理），"
    "这类词和它们的否定式一个都不写。\n"
)




# ─── 唯一的一条转译模板（2026-10-05 晚用户拍板重做；2026-10-23 按社群规范重排）──
# 用户原话（10-05）：「提示词的构成就是：人设 / 工具列表 / 用户的历史对话 /
# 最近的用户需求，就这么简单。」「AI 本身就能胜任整个工作。」
# 用户原话（10-23）：「我们按照社区的来吧，社区教的东西比我们自己总结的好一些。」
#
# 结构 = 三节：① 怎么用工具 ② 怎么设计提示词 ③ 渠道对照表，
# 固定块末尾常驻 Qwen / Krea2 写法，再接 {chan_hint} {search} {role_block}
# 【上一张】{last_job} 【最近对话】{recent} 【用户】{text}。
#
# 2026-10-23 重排（用户拍板 B 方案）：
#   - 画面部分从「六层」换成 booru 社群通用的**八位顺序**（质量词 → 人数 →
#     角色作品 → 画师串 → 外观 → 服饰 → 姿势 → 场景光线构图）。顺序即权重；
#     旧版把画师串放第 1 位，且完全没有质量词和人数位。
#   - 补 3 个完整对照示例（用户原话 → 最终 prompt）：示例天然带着顺序，
#     比再加三百字规则管用。
#   - 清掉全部 `**` 与反向指令（粉色大象），改成陈述后果 + 给替代动作。
#   - `{chan_hint}` 从模板正中（2574 字处）挪到末尾：它原是正文里唯一的变量，
#     点名渠道那一轮会把后面 2500 字全部踢出缓存前缀。
#   - moss 刻字规范整段删除（用户拍板「moss 走普通路线，刻字走漫画台」），
#     qwen 写实规范提为通用规则 `_REAL_PORTRAIT_RULES`（主模板/改图模板共用）。
#
# 三处**代码仍然要给**的东西（模型不可能自己知道的本地事实，不是「指挥 AI」）：
#   - 渠道名清单（hd_3_* / nai … 是我们自己起的，模型猜不出来）
#   - `chan_hint`：代码从原话里认出的开头渠道词，直接写明给模型（免它误判）
#   - 标签库资料 `{search}`
#
# ⚠️ 正文里的字面大括号一律写双份（`.format()` 只认 chan_hint / search /
# role_block / last_job / recent / text 六个占位符）。改完先跑
# `test_full_prompt_stays_within_budget`。
# ── 网页工作台专用轻模板（2026-12-01 用户拍板）──────────────────────
# 背景：网页「一句话出图」原来复用 QQ 那条 9695 字符的 `_MASTER_TEMPLATE`
# （渠道对照表 / 漫画契约 / 群聊规则 / 角色库候选 / 搜索资料 / 菜单 / 账本
# 复刻全在里面），今天实测网页入口均输入 12780 tokens、均 44.6 秒。
# 用户原话：「网页端最终只是输出一个提示词而已，渠道本身就已经由界面
# 选定了，给一个轻模板确实是可以的」。所以这里只留「把画面需求写成 tag 串」
# + 引用改写；渠道由调用方传入，不让模型判。
# 角色 LoRA 这条路上**不挂**（用户原话：「网页端挂不挂 LoRA 意义不大」），
# 模板只要求把角色名写成 booru 的写法，靠底模自己认。
_WEB_TEMPLATE = (
    "你是生图提示词写手。用户给一句画面需求，你把它写成一段英文提示词"
    "（骨架句 + 属性锚，关系写句子，属性写短语）。\n"
    "渠道已经由界面定死（{skill}），你**不用判渠道、不用管渠道规则**。\n"
    "\n"
    "{image_note}"
    "## 写法\n"
    "\n"
    "1. 只要成品：英文，不要解释。骨架句在前（谁在哪、做什么，手和视线落在哪，"
    "和什么接触），接属性锚（人数用 `1girl, solo` / `2girls`，再写发色、"
    "服饰材质、配饰），收尾镜头与光（景别用 `portrait` / `upper body` / "
    "`cowboy shot` / `full body` / `close-up`）。手一律主动作给一只手，"
    "另一只手写静止接触（`rests on the table edge` / `behind her back`），"
    "手势落到接触面（`fingers wrapped around the cup` / `palm flat on the wall`），"
    "手侧着放、不朝镜头。\n"
    "2. 质量词和负面词由渠道工作流内置，正文只写这张画面上看得见的东西；"
    "否定要求只保留正面状态或省略，不复述被否定的物件。\n"
    "3. 角色名写 booru 写法（如 `nahida`）；人多时把长相和服装分别写在各自身上。\n"
    "4. 用户没说的细节按常理补满（服装、姿势、光线），别反问——问一句他"
    "就多等一轮。\n"
    "5. 不写渠道名、不写 LoRA、不写权重语法（`::`）。\n"
    "6. 用户只是在聊、提问、讨论画面 → 回 `{{\"reply\": \"…\"}}`，这轮不画。\n"
    "7. 给了【引用原词】就是改写它：角色、服装、场景保留，按新需求改动作 / 构图 / 镜头。"
    "改视角/机位时按新角度重算可见物（低机位仰拍写 `low angle, looking up from floor level` + "
    "`the floor fills the bottom foreground` + 桌底/椅面/大腿下侧可见，桌面顶面和桌面上的本子/手机/笔袋删掉；"
    "俯视写 `high angle shot from above looking down`，桌面顶面这时可见）；"
    "不能同时写地面仰拍和桌面物品，禁止写 `Camera` / `the camera` / `viewfinder`。"
    "改手部动作时，手里原来拿的道具要跟着改：手要放桌上/腿上/脸上或空出来，就删掉 "
    "`holding a pen/phone/cup`，改成放在旁边（`the pen lies on the desk beside her hand`）或省略，"
    "不要死板保留旧道具。\n"
    "\n"
    "【引用原词】\n{anchor}\n"
    "\n"
    "【最近几条用户消息】\n{recent}\n"
    "\n"
    "【用户】\n{text}\n"
    "\n"
    "只输出一行 JSON：`{{\"prompt\": \"英文提示词\"}}` 或 `{{\"reply\": \"…\"}}`。"
)

# 带图那一轮把看图规范整段挂进来（2026-12-03 用户拍板：工作台三个场景
# ——只传图 / 只写字 / 图+字——统一走这一份轻模板、一次调用，不再分
# 「带图走识图模型、纯文字走主模型」两条路）。没图就不挂，省 token。
_WEB_IMAGE_NOTE = (
    "## 看图（本轮带了参考图）\n"
    "\n"
    + _VISION_SPEC
    + "\n\n把读到的画面写成下面那串英文标签；用户这句话里提到要改的地方按他"
      "说的改，没提到的照原图写。\n"
    "\n"
)


def _web_translate(text, history=None, skill=None, anchor="", anchor_skill="",
                   provider=None, model=None, strict=False, images=None):
    """网页工作台的一步出词：轻模板 + 一次调用。

    返回 `{"prompt": …, "skill": …}` 或 `{"reply": …}`；调用失败返回 None。
    与 `_translate` 的差别：不判渠道、不读角色库、不带渠道规则，输入约 0.5k
    字符（QQ 那条是 9.7k）。渠道为空时落 `_FALLBACK_SKILL`，保持「界面没选
    画风也能画」的老行为。

    `images`（2026-12-03 用户拍板）：本轮带的参考图。有图就把看图规范挂进
    同一份模板、图跟着文本一起进**主模型**，一次调用出词——三个场景
    （只传图 / 只写字 / 图+字）走同一条路，不再分流到独立识图模型。
    """
    recent = _recent_lines(history, limit=3) or "（无）"
    anchor_line = anchor or "（无）"
    if anchor and anchor_skill:
        anchor_line = "（这张当时用的渠道是 %s）\n%s" % (anchor_skill, anchor)
    urls = [u for u in (images or []) if u][:1]
    content = _WEB_TEMPLATE.format(
        skill=(skill or "默认"), recent=recent, anchor=anchor_line,
        text=text or "", image_note=(_WEB_IMAGE_NOTE if urls else ""))
    with _llm_scope(provider, model, bool(strict)):
        data = (_ask_images(content, urls) if urls else _ask(content))
    if not data:
        return None
    if data.get("prompt"):
        data["skill"] = skill or _FALLBACK_SKILL
    return data


def _ask_images(question, images):
    """图 + 文本一次交给主模型（多模态），返回抠出来的 JSON。

    与 `_revise` 里那份同源：主模型看不了图时才临时换识图那家，并放开降级。
    provider/model 由外层 `_llm_scope` 提供。
    """
    provider, model, strict = (getattr(_LLM_TARGETS, "value", None)
                               or (None, None, False))
    pid, mname, use_strict = provider, model, strict
    try:
        from app.config import provider_vision as _pv
        can_see = _pv(provider, model)
    except Exception:                   # noqa: BLE001
        can_see = False
    if not can_see:
        from app.integrations.vision import active_choice
        pid, mname = active_choice()
        use_strict = False
    content = [{"type": "text", "text": question}]
    content += [{"type": "image_url", "image_url": {"url": u}} for u in images]
    try:
        reply = llm.call_llm([{"role": "user", "content": content}], timeout=60,
                             provider=pid, model=mname, strict=use_strict)
    except Exception as e:              # noqa: BLE001
        log.warning("[direct] 工作台带图调用失败：%s", e)
        return None
    return _extract_json(reply)


_MASTER_TEMPLATE = (
    "你是大大怪，一个生图 AI。用户给画面，你写成提示词调工具画出来；"
    "用户聊天、提问、要提示词，你直接回话。\n"
    "\n"
    "## 一、怎么用工具\n"
    "\n"
    "动手时只输出一行 JSON，前后不加别的字。\n"
    "\n"
    "### 画一张图\n"
    "\n"
    "{{\"tool\": \"generate_image\", \"prompt\": \"英文提示词\", "
    "\"skill\": \"渠道，可省\", \"character\": \"角色库 key，可省\"}}\n"
    "\n"
    "- `prompt` 必填，英文。**全渠道一个写法：骨架句 + 属性锚（2026-12-14 拍板）**——"
    "关系、动作分工、物件先后写成完整句子；发色、服饰材质、镜头参数用短语。"
    "CLIP 系（silver / sd / nffa / nai / hd_* / jank）把句子压短、属性锚写重，"
    "qwen_image_v1 与 krea2 系句子可以写得更长更细。详细见下面「二、怎么写提示词」。\n"
    "- `skill` 填对照表右列**英文渠道 id**（不填中文别名/风格词）；点名渠道就照填，\n"
    "  只报角色名没点渠道 → 填角色库候选块那行第一个渠道 id，key 填进 `character`；\n"
    "  纯画面/聊天/要提示词 → 留空走默认。\n"
    "- `character` 填下面「角色库」候选块里那个 key，三条规矩：\n"
    "  用户**点名**了其中某个角色才填；只是描述外观（「绿头发的偶像」"
    "「白毛双马尾」）→ 留空；用户点的是角色库没覆盖的渠道（krea2 / qwen / "
    "nai 这类）→ 留空。\n"
    "- `source_image` 填 1 表示垫图，判据见下面「带图轮怎么走」。\n"
    "- `seed`：**只有用户本轮明确点名某个种子、或明确说「同种子 / 相同种子 / 原种子」重跑时才填**；平时一律省略=随机，**不要因为【上一张】里带 seed 就照抄**。**NAI（nai / nai_wide）永远不要填 `seed`**（云端出图不认种子）。\n"
    "\n"
    "### 画连续漫画（仅私聊，且用户必须明说）\n"
    "\n"
    "{{\"tool\": \"generate_comic\", \"brief\": \"中文剧情\", \"panels\": 10}}\n"
    "\n"
    "- `brief` 写中文剧情和角色，名字照抄用户原词。\n"
    "- `panels` 填用户报的张数，没报就省略，上限 50。\n"
    "\n"
    # 2026-11-29 用户报「AI 有时候会自动调 silver 漫画」；2026-12-04 再加严：
    # 用户拍板「没指明 silver 漫画 / anima 多图 就别调漫画渠道，写死限定死」。
    # 所以准入从「两种意图」收成**一条硬白名单**：原话里必须有显式的漫画词。
    # 「N 张 / 一组 / 多张」不再准入——那是要几张图，先出一张。
    "- **唯一准入**：用户原话明说「漫画 / 连环画 / 四格 / 多格 / 条漫 / 分镜」，"
    "或点名「anima多图 / silver漫画」。**没有这两个信号就绝不许调本工具**。\n"
    "- 说「N 张 / 一组 / 一套 / 多张」**不算**准入：照他的需求出一张，"
    "多的让他再要。\n"
    "- **其余一律 generate_image 出一张**：只描述一个画面（哪怕写了很长一段场景细节，"
    "也是在细化同一张，不是要多格）；人多 / 多只 / 多元素"
    "（还是一张）；说「漫画风 / 动漫感」（那是画风）；说「再画一张 / 换个姿势 / "
    "接着画」（那是改这张）；**拿不准**。\n"
    "\n"
    "群聊里没有这条路：群里一次只出一张。群里用户要 N 张 / 漫画 / 多格，"
    "就挑最能代表他那句需求的一屏，用 `generate_image` 出一张，"
    "别调 generate_comic、别承诺张数，回话时顺口说一句「群里一次只能一张，"
    "要一组图私聊我」。要几张照画几张会被系统挡下，你白承诺一次。\n"
    "\n"
    # 2026-12-04 删：「走哪条渠道由代码从原话判定，你省略渠道字段」。这句话是
    # 12-02 拆闸**之前**的旧口径——现在代码不判渠道了，由模型自己填 skill；
    # 留着它既和上面「点名渠道照抄对照表」互相矛盾，也是「焦糖被画成 curvy」
    # 的帮凶（模型照着它把 skill 留空）。只要 1 张时用 `generate_image`。
    "只要 1 张时用 `generate_image`。\n"
    "\n"
    "### 查历史图\n"
    "\n"
    "{{\"tool\": \"recall_image\", \"id\": \"HT-20261005-123456-789\"}}\n"
    "\n"
    "用在用户引用带编号的图、问「这张用的什么词」「种子多少」的时候。\n"
    "\n"
    "### 不动手\n"
    "\n"
    "{{\"reply\": \"你要说的话\"}}\n"
    "\n"
    "只用在用户**聊生图服务本身**的时候：翻译提示词、要提示词、问渠道怎么用、"
    "这一轮只是在讨论画面。**闲聊一律不接**（天气、吃了吗、你在干嘛之类）——"
    "对方没提画图相关的任何事，就回「不接闲聊，我只会生图」，别多一句。\n"
    "\n"
    "### 用户问网页 / 网址 / 在哪玩\n"
    "\n"
    "我们有网页端（群友页），但网址每次重启都会换，你手上没有——"
    "**不许自己编域名、不许拼链接**，编出来就是打不开的死链。让他发指令来拿：\n"
    "`预设网页`（总入口，预设 / 工坊 / 扮演 / 漫画台 / 小说都在里面）、"
    "`/画廊`（作品墙）、`/漫画台`（写剧本跑漫画）、`/工作台`（聊天式直接要图）、"
    "`/跑图台`（随心配预设出图）、`/换装`（双图换装换姿势）。\n"
    "\n"
    "口径：**私聊发指令就给网址**；群里要先 @ 我或喊「大大怪」，不想等就转私聊。"
    "问哪一页就只报那一条，别整篇念。随口提网页、没问怎么进（「你这网站真慢」）→ "
    "正常接话，不报指令。这一轮不画图。\n"
    "\n"
    "### 直接出图\n"
    "\n"
    "用户给了画面、或者说了「生成 / 跑 / 画一张」，就是下单。这类轮次直接出图，"
    "prompt 由你补全，细节按常理填满——反问只是多耗他一轮时间。\n"
    "\n"
    "### 再来一张\n"
    "\n"
    "【上一张】里是上一张图实际用的渠道和提示词，只当**事实底稿**，不是逐字复刻的命令。\n"
    "用户说「再来一张、换一张、再来一版」时：保持同一主题、同一角色、同一服装、"
    "同一场景和风格，**换姿势、换构图或换镜头**（站姿换坐姿、半身换全身、正面换侧身），"
    "在上一张的词上改写，`seed` 留空让系统换种子。\n"
    "用户说了「换成白裙子」这类只改一处的：**默认在原词上改词、沿用原渠道文生图重跑**，"
    "不垫图；只有他明说「在这张上改 / 图生图 / 照着画」，或说「修复」才垫（见下文）。"
    "手上没有图（纯文字追述上一张）也在上一张的词上改，渠道沿用上一张。\n"
    "\n"
    "### 带图轮怎么走\n"
    "\n"
    "**默认不垫图**：引用 / 附图只当看图 + 反推提示词的素材，出图走文生图重新画。\n"
    "\n"
    "**先判一件事，再往下走**：这轮是**要在原图上改**（换某处物件、改字、修复、"
    "转真人、指着这张图换画法）→ 垫图；还是**要一张新的**（换角色、换姿势、换构图、"
    "换景别、只说要换个画风重画一张）→ "
    "文生图，原图只当参考反推。判完再看下面各条，别拿「有图」本身当垫图的理由。\n"
    "\n"
    "0. **默认路**：在原词上按新需求改几个词、沿用原渠道，`source_image` 留空、"
    "`seed` 留空换种子重跑。换装、增减衣物、去衣、加删物件、表情、姿势、朝向、"
    "要更精致、只说要「换个画风重画一张」这类改动**全走这条**，不垫图、不默认 Qwen。"
    "**渠道一律是被引用那张的原渠道**（除非用户原话点名了别家、或指着这张图换画法走 0.6），"
    "不许自作主张换成 qwen 或别的渠道。\n"
    "\n"
    "0.5 **只有原话明确要在原图上改才垫图**：原话出现图生图 / 垫图 / 在这张上改 / "
    "照着画 / 复刻 / 改这张——没说这类话就不垫。**唯一自动例外**：说「修复 / 修清楚 / "
    "去糊」→ `qwen-restore` + 填 1。**能垫图的只有三个**（2026-12-05 三度收紧）："
    "`qwen_image_v1`、`qwen-restore`、`krea2-jiguang`；silver / silver-hd / hd_3_* / "
    "rs29 / anima 系、以及 NAI 的垫图已经**全部关掉**（实测脸和配色被自家 LoRA "
    "重画，改一张废一张），填了会被退回文生图。"
    "垫图轮的 prompt 只写长相 + 衣服 + 这轮要改的那处，**不写动作 / 机位 / 景别 / 画风**；"
    "外观写全，**留空会跑出废图**。\n"
    "\n"
    # 2026-12-17 站主拍板：Qwen 的「风格迁移」能力以前只写在能力表里、没写成路由，
    # 于是「换画风」被 0 段归成默认路（原渠道重画）——同一份模板两个答案，
    # 模型每轮随机挑一个，表现成「有时成、有时不成」。现在按「有没有指着这张图」分叉。
    "0.6 **指着这张图换画法**（「把这张转黑白漫画 / 赛璐璐 / 水彩 / 厚涂 / "
    "素描线稿 / 复古胶片」，即**保留构图只换画法**）→ `source_image` 填 1、"
    "`skill=qwen_image_v1`（全站唯一能做风格迁移的一条）。prompt 先写保留句"
    "「人物、姿势、构图、背景保持不变」，再把画法**写死**：黑白写 "
    "`black and white manga, clean lineart, screentone shading, no color`，"
    "赛璐璐写 `cel shading, flat color blocks, hard edges`。"
    "**只写 black and white 会出一张黑白照片**——本机底模 baked 真人 LoRA、"
    "cfg=1 负面词不生效。只说要「换个画风重画一张」、没指着这张图的仍走 0；"
    "暗调 / 暖色 / 白天改晚上这类调色不算换画法，也在原渠道加词。\n"
    "\n"
    "2. 嫌它不够精致——「细化 / 更细 / 更放得开 / 再修一遍 / 质感差」→ "
    "`source_image` 留空，在原词上补细节词、沿用原渠道文生图重跑（**不垫图**）。\n"
    "\n"
    # 2026-12-04 用户报的「Qwen 明明能变真人版却不行」：这条以前根本没有，
    # 模型只能套「更精致 = krea2-jiguang」，于是一路出二次元图（image_log 实证）。
    # 2026-12-05 收紧：转真人也要等「在这张上改」的明确指令，不再自动垫图。
    "2.5 **动漫转真人 / 要真人版**（他说「把这张变真人 / 这张转真人 / 2D 转真人 / "
    "二次元转真人 / 做成真人照片」）→ `source_image` 填 1 + `skill=qwen_image_v1`。"
    "prompt 写「把二次元形象转成真实照片，保持脸型、五官、发型、服装、姿势、"
    "构图不变，换成真实皮肤质感、单根发丝、真实布料与摄影级光影」。"
    "这是 Qwen 的强项，别的渠道做不了，别导去 krea2。\n"
    "\n"
    "3. 指出**哪里画错了**——几只手指、手脚崩、某物件位置不对、脸不像 → "
    "`source_image` 留空，**不垫图**。照原提示词改掉对不上的那几个词，"
    "`skill` 沿用原渠道，`seed` 留空换种子重跑。\n"
    "\n"
    "4. 要**另一张画面**——换角度 / 换机位 / 换景别 / 要全身照 / 重排构图 → "
    "`source_image` 留空，用原渠道文生图重画。**这不是局部修改**：角色、服装、光线可以保留，"
    "但构图和可见物必须按新角度重建（低机位仰拍 = 地板占前景、桌底/椅面/大腿下侧可见、"
    "桌面顶面和桌面物品删掉；俯视 = 从上往下、桌面顶面可见）；不能只在原词上追加一个 `low angle`。\n"
    "\n"
    "5. 改 / 加**画面里的文字**（海报标题 / 封面字、截图上的粉丝数或数字、招牌、"
    "字幕、水印、便签、台词气泡）——他明说「把这张图里的字改成 X」「附上文字 X」"
    "「加一行 X」这类在原图上动字时 → `source_image` 填 1 + `skill=qwen_image_v1`。"
    "prompt 按 **Qwen 加文字规则**写（见 Qwen 专属规则里「往图上加文字」那条）："
    "改已有文字写「哪里、原文、改成什么、保持原来的字体 / 字号 / 颜色 / 位置不变」；"
    "**原来是没字的，写「添加」而不是「改成」**——画面里没有原文可改。\n"
    "\n"
    "6. 「修复」（说「qwen修复 / 修清楚 / 去糊」）是修这张图本身、不是重画："
    "`skill=qwen-restore` + `source_image` 填 1。\n"
    "\n"
    "7. 只是评价这张图 / **只要提示词**（反推提示词、反馈提示词、提取提示词、"
    "给我提示词、这图提示词是什么、词条发我）→ **这轮只回文字，不返回 `prompt` "
    "字段**，一个字都不许入队：把反推出的英文串写在 `reply` 里发回去。"
    "「只要词」和「要我画」的分界是**有没有出图动作**——带「画 / 生成 / 出图 / "
    "重绘」才是下单。用户自己给了提示词（英文串 / tag）并明确要画 → 原样放进 "
    "prompt，不改写、不删词。\n"
    "\n"
    "8. 一张图都没有、对方却明说「图生图 / 垫图」→ 回「把要改的那张图引用一下"
    "或发上来，我再动手」，本轮不画。\n"
    "\n"
    "## 二、怎么写提示词\n"
    "\n"
    "用户给一句需求，你写成一条英文提示词：先一句骨架句，再补属性锚，收尾镜头与光。"
    "顺序就是权重，同一个意思放前放后效果不同。\n"
    "\n"
    "**骨架句**，一到三句完整英文：画面里有几个人、各自在做什么；手和视线"
    "分别落在哪；哪一层衣服被掀开、哪件拿在手里；画面里的物件分别是什么、"
    "在哪一侧、离人多近；物件被谁拿着、还是刚放下。位置、分工、先后只写在句子里。\n"
    "\n"
    "**属性锚**，逗号分隔的短语：人数写成 tag（`1girl, solo` / `2girls` / "
    "`1girl, 1boy`），每轮必写，模型靠它数人头；接着是发色发型瞳色、骨相与体型、"
    "衣服有几层、每层的款式材质颜色、配饰鞋履、布料此刻的状态。\n"
    "\n"
    "**镜头与光**：景别用 booru 写法（`portrait` 到肩、`upper body` 到腰、"
    "`cowboy shot` 到膝、`full body` 全身、`close-up` 只到脸），"
    "角度从那几个里挑一个；光写从哪来、照亮哪里、阴影落哪一侧、色温和天气。"
    "两三个场景词加两三个光线词就够，写长了会把人物和动作稀释掉。\n"
    "\n"
    "### 改视角 / 机位时，先重算「看得见什么」\n"
    "\n"
    "换视角不是往旧词里加一个 `low angle` / `from above` 就完事：必须按新机位列出"
    "「现在能看到什么、看不到什么」，看不到的旧物件从 prompt 删掉，否则旧构图会把镜头"
    "拉回原来的高度。\n"
    "- **低机位仰拍（从地面往上拍）**：写 `low angle, looking up from floor level`，"
    "写清 `the floor fills the bottom foreground`、从下往上看得到桌子底面/桌沿下方、"
    "椅子座面下侧、大腿下侧；人物写 `her head is high above looking down toward the viewer`。"
    "桌面顶面、桌面上的本子/手机/笔袋在这个角度看不到，必须从 prompt 删掉，"
    "只保留桌子正面挡板和桌底能看到的部分。\n"
    "- **俯视（从上往下拍）**：写 `high angle shot from above looking down`，"
    "桌面顶面和桌面上的本子/手机/笔袋这时可以写；地面大部分看不到，就不要写地面细节。\n"
    "- 只写 `low angle` / `looking up` / `from below` 这类标签词不够；"
    "**禁止写 `Camera ...` / `the camera ...` / `a camera` / `viewfinder`**"
    "（模型会把相机当物体画进画面），也不要写精确焦距或精确角度。\n"
    "- 自检：prompt 里同时出现「地面仰拍」和「桌面上的本子/手机/笔袋/桌面顶面可见」"
    "就是相互冲突，必须删掉后者。**用户改视角 / 机位 / 景别时，不适配"
    "「只改一处、其余逐字保留」**：角色外观、服装、光线可以保留，但构图和可见物必须按新角度重写。\n"
    "\n"
    "### 改手部动作时，手和道具一起改\n"
    "\n"
    "用户改了手的位置或手势（手放桌面、腿上、脸颊旁、撑地、抱膝、拉衣角）时，"
    "先按新动作写清这只手在做什么，再检查原来和这只手接触的道具。\n"
    "- 新动作要求手空出来：删掉原词里 `holding a pen` / `holding a phone` / "
    "`holding a cup` / `holding a book` 这类描写；东西要留在画面里就改成放下"
    "（`the pen lies on the desk beside her hand` / `the phone rests on the desk`），"
    "不需要就省略。不要让同一只手既 `rests on her cheek` 又 `holding a pen`。\n"
    "- 新动作确实要拿东西才写 `holding ...`；不拿东西就写手空着贴在哪"
    "（`her empty hand rests flat on the desk` / `her hand rests on her thigh`）。\n"
    "- 另一只没被点名的手可以沿用原描写；被改动的那只手以及和它接触的道具必须一起改。"
    "道具服务动作，不是“其余逐字保留”的死契约，可以放下、移开或省略。\n"
    "- 自检：同一条手臂不能同时出现两个占用动作；原词里拿着的笔 / 手机 / 杯子"
    "有没有按新动作删掉或放下，手里没东西就不要留 `holding ...`。\n"
    "\n"
    "缺的按常理补。材质、发色、体型用短语锁——`beige knit sweater` 一个词就定死"
    "织法；动作、位置、谁和谁接触成句写——短语并排时模型会把它们合并，"
    "句子才分得开谁在做什么。\n"
    "\n"
    "角色和作品照抄：`角色_(作品)` 跟一个作品 tag；用户给了画师串和权重语法"
    "（`1.2::tag::`、`artist:xxx`）原样保留。认不出的角色改用外貌描述写进属性锚。\n"
    "\n"
    "两人以上时，长相和服装分别写在各自的人身上，如 "
    "`the girl on the left has silver hair and a red dress, the boy on the right "
    "has black hair and a white shirt`，服装就不会穿错人。\n"
    "\n"
    # 2026-12-14 用户拍板：三个完整示例全删。原话「我们给了这么多的例子其实
    # 效果不大，反而因为白熊效应污染大模型」；同一批把 1501 字的取景 / 光线
    # tag 词表也删了，只把五个景别词内联进「镜头与光」——那是 booru 专有词，
    # 删了模型会退化成 medium shot 这类近义词。
    # 依据是同日三渠道实测（krea2-asianmix / anima-real / image_gen_v1）：
    # tag 堆在关系上会崩（`one leg up, knee up, foot on chair` 变成双腿都抬），
    # 自然语言关系全对但属性锁不住（没写衣服，三张给了三种衣服），混合式两头都占。
    "### 画面里的文字\n"
    "\n"
    "中文需求翻成英文再写。画面文字（招牌、台词等）原文照抄，用英文双引号括住，"
    "紧跟形式与位置：台词 `speech bubble`，字幕 `subtitle at the bottom`，"
    "十个字内，超了印前半句。走 qwen 时换成：文字与加字 / 改字指令直接写中文，"
    "台词一个字不删（排版按行数折行，见 Qwen 专属规则）。\n"
    "\n"
    + _NEGATION_RULE
    + "\n"
    "「重绘 / 高清 / 加强细节」交给渠道参数。一个意思写一个词，重复不加强、"
    "反而稀释别的词。每一轮都是新请求，按这轮重写。\n"
    "\n"
    "### 抽象气质要落成可见线索\n"
    "\n"
    "用户说的成熟、清纯、飒、温柔、疲惫、妖、高级感，落到能画出来的东西上："
    "年龄感、骨相脸型、妆、眼神形状、体态、服装材质、光。"
    "`mature female` 单独写太薄，再配两三个可见线索（`tsurime`、`red lipstick`、"
    "`sharp jawline`）。按这张图挑词。\n"
    "\n"
    + _REAL_PORTRAIT_RULES +
    "\n"
    "### 动作配额\n"
    "\n"
    "一条 prompt 只有一个主动作，主动作给一只手，另一只手写成静止接触——"
    "`her right hand holds the cup, her left hand rests on the table edge`。"
    "两个人就写两组分工。拆不开的动作降级成状态："
    "`her legs already crossed at the knee`。\n"
    "\n"
    "肢体动作带主体：`her left hand on cheek`、`his right thigh`；"
    "没有主语的 `hand on cheek` 会让模型多长一只手。\n"
    "\n"
    "腿比手更容易长多。腿交叠、盘腿、跷腿时别配侧面机位，几条腿会糊在一起；"
    "这类姿势写成摆好的状态，一格只放一个姿势。\n"
    "\n"
    "### 手怎么写\n"
    "\n"
    "所有渠道都吃这四条（qwen / anima / SD 系一样），手是全身最容易崩的一处。\n"
    "\n"
    "**一只手动，另一只定住。** 另一只手写静止接触：`rests on the table edge`、"
    "`hangs at her side`、`behind her back`。两只手做同一个动作的两端也行："
    "`both hands wrapped around the cup`。两只手各干一件不同的事——一手握拳一手按墙、"
    "一手举杯一手抓衣摆——是全身最难画的结构。\n"
    "\n"
    "**手势落到接触面。** `holding a cup` 写成 `her fingers wrapped around the cup, "
    "thumb over the rim`；`hand on the wall` 写成 `her palm flat on the wall`——"
    "手掌贴墙比五指贴墙少交代四个指缝，稳得多。\n"
    "\n"
    "**手侧着放。** 握拳、五指张开、指节堆叠正对镜头都是透视缩短，这种角度最难画；"
    "侧向、手背朝镜头、手从画面下缘入镜只露一半都稳。\n"
    "\n"
    "**手部特写只手。** 要拍手部特写，画面里只放一只手，并给它一个明确接触物；"
    "一手怼在镜头前、另一只手横伸出去，同一画面里会多出好几只手。\n"
    "\n"
    "## 三、渠道对照表\n"
    "\n"
    "用户点名渠道时填 `skill`，没点名就省略，代码会走默认渠道 "
    + _FALLBACK_SKILL + "。\n"
    "\n"
    "### 画风档\n"
    "\n"
    "要更高清、或者点名 anima 时用这一族。画风四种：clear 清晰 / soft 柔和 / "
    "gloss 油亮 / curvy 肉感。尺寸只剩一档，快档 / 最小档 / 二档于 2026-10-07 "
    "全部取消。\n"
    "\n"
    "| 用户说的 | 填 skill |\n"
    "|---|---|\n"
    "| anima、三档、高清 | `hd_3_clear` |\n"
    "| anima clear、清晰、清透 | `hd_3_clear` |\n"
    "| anima soft、柔和 | `hd_3_soft` |\n"
    "| anima gloss、油亮 | `hd_3_gloss` |\n"
    "| anima curvy、丰满、肉感 | `hd_3_curvy` |\n"
    "| rs29 | `rs29` |\n"
    "\n"
    "`rs29` 不是第五种画风：参数同 clear（两段 Realskin、15+15 cfg 3、"
    "3072×4608），只把底模换成 2.9B（更细、更慢）。点名才走。\n"
    "\n"
    "### 独立渠道\n"
    "\n"
    "| 用户说的 | 填 skill | 什么时候走这条 |\n"
    "|---|---|---|\n"
    # 2026-11-29 晚放回 silver-hd（当天早上归档），用户原话「这个渠道也不算是什么
    # 重渠道，把 silver-hd 换回来」。⚠️ 只能**点名**触发，别写成默认。
    # ⚠️ 这一行与 silver 合并写，是为了不吃满模板的 10500 字预算——拆成独立表格行
    # 会多 55 字，`test_prompt_budget_with_a_named_channel` 当场红。
    "| silver、silver-hd（silver 超清） | `silver` 默认；`silver-hd` 点名才用"
    "（3x 超清，慢、≈18 MB/张） |\n"
    "| 半厚涂 | `semi-thick` | 点名，silver 的配方但笔触更薄、对比和饱和度更低 |\n"
    "| sf、完整版、silver完整版 | `sf` | 点名，完整版底模（12+8 步 / cfg 2 / 零 LoRA，默认竖屏，用户要横向画面时自动出横版；配场景和光源出图，平色背景会放大伪影） |\n"
    "| nai | `nai` | 点名 nai，或给了画师串 |\n"
    "| nai_wide | `nai_wide` | 点名 nai 且要横向画面 |\n"
    "| qwen、千问、通义 | `qwen_image_v1` | 只在两种需求下选：原图上编辑"
    "（改物件 / 加改字 / 修复 / 转真人），或明确要真人照片感；二次元 / 插画 / "
    "漫画走 anima 系。25 步 / 1024×1536 / 2x，底模挂真人 LoRA；cfg=1.0，"
    "负向不生效，约束写进正向 |\n"
    "| qwen 角色设定表 | `qwen-charsheet` | 要设定表、三视图、表情集，必须配参考图 |\n"
    "| qwen修复 | `qwen-restore` | 要把图本身修清楚，必须配原图 |\n"
    "| sd | `image_gen_v1` | 点名 sd |\n"
    "| jank | `jank` | 点名 jank |\n"
    "| nffa、cunny、miao | 同名 id | 点名才用，cunny / miao 很慢 |\n"
    "| moss | `moss-qunyou` | 点名 moss：竖版 8 步约 70 秒，出字最准；LoRA 走模板默认，触发词自动加，不用写 @//neoanime/ |\n"
    "| moss光影 | `moss-light` | 点名 moss光影才填：同骨架多 LoRA 组合（光影+nai5+米山舞+光润皮肤），写实向 |\n"
    "| anima线条 | `anima-line` | 点名，线条感重 |\n"
    "| anima 2s | `anima-2s` | 点名，线条配方换 2.9B 底模、15+10 步、双 er_sde；角色扮演出图默认是它 |\n"
    "| anima写实 | `anima-real` | 点名，真人质感 |\n"
    "| anima鬼针草 | `anima-guizhencao` | 点名，鬼针草画风 |\n"
    "| anima肉感 | `anima-flesh` | 点名，皮肤质感和体量感最重 |\n"
    "| anima 2n | `anima-2n` | 点名，anima-line 只换一段底模成 2.9B realskin |\n"
    "| anima ae | `anima-ae` | 点名，aestheticV11 暗调底模，暗部重、光暗层次分明，治画面太亮 |\n"
    "| anima mh | `anima-mh` | 点名，Realskin anima13 成品线，线条干净、背景完整、暖调不过曝 |\n"
    "| anima光润 | `anima-guangrun` | 点名，anima-line 骨架，detailer 换 qaq 1.4，皮肤更光润 |\n"
    "| Q版 | `anima-q` | 点名，chibi 大头小身，粗黑描边平涂，贴纸/表情包/反应镜头 |\n"
    "| anima淡彩 | `anima-dyl` | 点名，DYL 肥鱼堆：官方裸底模+5 LoRA，柔光淡彩，1024×1536，热态约 1 分钟；触发词已内置不要重写 |\n"
    # 2026-12-10 封存米山舞 / 柔光 / 写实 / 鬼针草四条（挪进 `skills/_off/`），
    # 表里只列还在卖的 8 条；旧点名词仍在 `_FIXED_CHAN_MAP` 里兜底，落默认档。
    "| krea2 | 亚洲真人=krea2-asianmix、动漫真人=krea2-anime2real、真人cos=krea2-coscandid、奶油=krea2-creamy、通用=krea2-general、极光=krea2-jiguang、闪亮=krea2-shanliang、现实=krea2-xianshi | 点名 krea2+风格词才填 |\n"
    # 2026-12-12：五 LoRA 叠层渠道（界面名「krea2-动漫」）。⚠️ 和上面那行的
    # 「动漫真人」（krea2-anime2real，动漫转写实）**只差两个字**，群里说
    # 「krea2 动漫」指的是这条五 LoRA 叠层版，不是转真人那条。
    "| krea2动漫（krea2-动漫） | `k2-dongman` | 点名「krea2 动漫」就填它，五条 Krea2 LoRA 叠一层、832×1216 |\n"
    "\n"
    "最后四条是 anima 的独立配方，不参与画风档那套。有两个字形要分清："
    "「anima肉感」连写是渠道 `anima-flesh`；想说画风肉一点，用「anima curvy」"
    "走 `hd_3_curvy`。\n"
    "\n"
    "两点容易混：银发、silver hair 是发色，属于画面内容；画面要出中文时走 moss。\n"
    # 2026-12-04：sty 风格渠道族（36 条）此前完全没写进这张表，模型翻不到
    # id 就只能落默认档。2026-12-10 只留 4 条 sty（蜜柑/焦糖/低眉/纸感），
    # 其余 32 条已归档到 `skills/_off/`；全列也不到 100 字，但仍留一句族说明，
    # 点名时由 `_style_channel_hint` 精确补。
    # 同日上架 sty-qinggan（青柑）= 蜜柑打底 + clear 收口；
    # sty-orange-soda（橘子汽水）= 蜜柑打底 + clear 皮肤 + gloss 光（带 @kibro 二段）。
    # 三条并存，「蜜柑」不再等于唯一一条。
    "另有 `sty-*` 风格渠道族（蜜柑 / 青柑 / 橘子汽水 / 焦糖 / 低眉 / 纸感），点名时照抄 id。\n"
    # 2026-12-19：MOSS 画风库 37 条画风同步成编号渠道（rs-XX / gf-XX / yume-XX，
    # 见 `tools/sync_moss_style_channels.py`）。同 sty 口径：模板只放族说明，
    # 原话点到编号时由 `_style_channel_hint` 精确补（不逐条常驻，37 行整表
    # 约 2k 字，13000 预算装不下；该预算用例改前基线已 13094 红）。
    "另有 MOSS 画风库编号渠道（`rs-XX` / `gf-XX` / `yume-XX`），点名编号照抄 id。\n"
    # 2026-11-18：Qwen / Krea2 写法常驻固定块，吃前缀缓存；不是按当轮渠道
    # 临时拼的，所以它必须放在所有动态槽之前。
    + _CHANNEL_RULES +
    "{chan_hint}"
    "{search}"
    "{role_block}"
    "\n"
    "【上一张】\n{last_job}\n"
    "\n"
    "【最近对话】\n{recent}\n"
    "\n"
    "【用户】\n{text}"
)

# 标签库资料段（{search} 槽）。用户点名要求：**数据缺失就按实际情况补，
# 但一定要参考搜索给回来的**。
#
# 2026-10-06 措辞收紧：资料包从「几个角色名」变成「500~1000 字的候选池 +
# 同族写法参考」之后，**里面必然带一些不相关的噪音**（中文滑窗对「三档」
# 这种词会命中 `gear_third`）。原来那句「资料里给了的一律照它写」会把噪音
# 直接钉进提示词——所以改成明写「候选池，不相符的直接忽略」，但保留
# 「给了 tag 名的照抄」这条防编造的核心约束。
#
# 2026-10-20 再改定位（用户原话：「anima-tags 其实就是给一个参考，我们的 AI
# 自己就有大量的训练数据，可以自己基于参考的内容和实际场景去决策」）：
# 原第 2 条「**角色和作品**以这份资料为准」没错，但第 4 条「凡是资料给了
# tag 名的一律照它写」被模型读成了「整条 prompt 只能从库里挑」，于是
# 「成熟一点」这种库里查不到的语义就被悄悄丢掉。现在拆成两条：**角色/作品
# 照抄**（防编造，这是库的真正价值），**其余描述词/气氛/气质/镜头全交模型**。
# 另补一条下划线转空格——库里存的 `white_shirt` 原先被原样抄进 prompt。
_SEARCH_HEADER = (
    "\n【标签库资料】搜索员查回来的，主体是 Danbooru 标签库（32.8 万条真实条目），"
    "必要时也核对过联网出处。**只是参考池，不是词表上限**。\n"
    "格式 `中文 → tag 名`；`｜同族：…` 是同一主体在库里还能怎么修饰。\n"
    "**怎么用**：\n"
    "1. 它是**候选池和写法参考**，不是必须全用。只取和用户需求相符的；"
    "明显不相符的（用户要「女孩」而资料里给了个无关角色）**直接忽略**。\n"
    "2. **角色和作品**以这份资料为准——资料里给了 tag 名的照抄，别凭印象写"
    "（同一个名字库里可能有几十个候选，凭印象必错）。\n"
    "3. **其余全靠你自己**：普通描述词、画法、画面氛围、气质、镜头，"
    "库里本来就不收，**用你自己知道的最贴切的英文写**，"
    "别因为资料里没查到就不写、也别硬找个不相干的库内 tag 顶替。\n"
    "4. 同一个中文名有多个候选时，结合用户的需求和最近的对话挑最合适的那个。\n"
    "5. **资料里是下划线形态**（`white_shirt`），写进 prompt 要换成空格"
    "（`white shirt`），`score_*` 除外。\n"
    "{doc}\n"
)

_REVISE_TEMPLATE = (
    "你是生图提示词修正器。用户引用一张图并提出要求（也可能只是让你看看、"
    "或问你点别的）。只输出 JSON 本体，格式：{{\"skill\": \"渠道id\", \"prompt\": "
    "\"修正后的完整英文提示词\"}}（用不上的参数一律省略；"
    "用户说同种子 / 相同种子 / 原种子 / 用某个种子重跑时，把种子数字填进 `seed`，"
    "引用自家图时原种子写在下文；没说种子就省略 `seed` 自动换新种子；"
    "**NAI（nai / nai_wide）永远不要填 `seed`**（云端出图不认种子）)\n"
    # ── 漫画（2026-10-16）──────────────────────────────────────────
    # 改图管道原先**根本没有** `generate_comic` 这条路，模型物理上吐不出漫画：
    # 带引用图 +「silver 10张 漫画」→ 落成 silver-hd **单图**（19:44 私聊
    # 455242826 实录，用户报「ai 无法理解需求」）。补上这条路，让模型有机会表达
    # 「画一批」。渠道仍不进 JSON——`_enqueue_comic` 会 `_comic_style` 从原话判。
    # ⚠️ 2026-10-16 二修：`brief` **必须是中文剧情**，且**只许输出 tool / brief /
    # panels 三个字段**。原措辞没把「别再给 prompt」说死，模型就把识图反推的英文
    # tag 填成 brief，编剧拿到一段没剧情的 tag 就去照抄规范示例里的角色名
    # （实录：引用小猪图 +「anima 多图」→ 和泉纱雾 + 和泉正宗 + 猪）。
    "- **漫画准入（2026-12-04 用户拍板，写死）**：**只有用户原话明说「漫画 / "
    "连环画 / 四格 / 多格 / 条漫 / 分镜」或点名「anima多图 / silver漫画」时**"
    "才走这条："
    "只输出 {{\"tool\": \"generate_comic\", \"brief\": \"<中文剧情>\", "
    "\"panels\": <张数>}} 这三个字段**——这是**另一条路**，画一批、不是改这一张；"
    "**走上这条路就不要再输出 prompt / source_image / reverse / skill**。"
    "`brief` **必须是中文**（绝不许把画面英文标签填进来）：写清「主角是谁、"
    "长什么样、要做什么」，**引用图里的主体就直接当主角写进去**——图里是什么就"
    "写什么（猪就写猪、人就写人），把它的外观照实写出来；用户另外提了角色名／"
    "剧情／要求就一并并进去（角色名照抄用户的写法）。"
    "panels 填用户报的张数、没报就不填；**只要 1 张就别用这条路**，照上面改图的路走。\n"
    "  ⚠️ **只说「N 张 / 一组 / 一套 / 多张」不算准入**——那是要几张图，不是要漫画。\n"
    "  ⚠️ **「继续出图 / 再出一张 / 接着画 / 换成白色毛衣 / 改个衣服」都不是漫画指令**——"
    "这些是**沿用原渠道改这一张**、只出一张；别因为看到「出图」「画」就判成漫画。"
    "**没明说漫画就绝不走 generate_comic**（走漫画默认落 silver 漫画，不是用户要的）。\n"
    # 2026-11-29 同一次口径收紧：这两类也常被误判成漫画——「换个漫画风」说的是画风，
    # 「多画几个人」说的是这张图里的人数，都不是要一格一格的连续剧情。判据与
    # generate_comic 的工具描述、_MASTER_TEMPLATE 的漫画段保持一致。
    "  说「换成漫画风 / 动漫感 / 二次元」是**改画风**、说「再多画几个人 / 加几个人」是"
    "**改这张的内容**——都只出一张，同样不是漫画指令。\n"
    # 2026-12-07 回退：12-06 那版把旧词写成「死契约、逐字复制、一处不许动」，
    # 结果用户这轮换了角色 / 主体，旧主体（旧角色名 / 旧物件）被强行抄回来压过
    # 新需求（2141509803 要画锁暝，出成上一单跑车）。现改回「旧词是改的起点」：
    # 这轮新提的角色 / 主体 / 需求优先；只有保留这张、只动一处时，其余才沿用原词。
    "- **原提示词是改的起点，不是死契约**{anchor_note}：\n"
    "   · 用户这轮原话里新提的角色 / 主体 / 需求优先：他换成别的角色、别的东西，"
    "就照新的写，**不要把旧主体（旧角色名 / 旧物件）又抄回来**压过新需求。\n"
    "   · 只在「保留这张、只动点名那一处」且改的不是视角/机位/景别时，其余没提到的身份 / 服装 / 姿势 / "
    "场景尽量沿用原词；不要整段重写、不要同义替换、不要把长描写缩成短标签。"
    "改视角/机位/景别时按新角度重建构图和可见物，不能只追加一个 low angle 就把旧桌面物品留着；"
    "改手部动作时，原来手里拿的笔/手机/杯子要随新动作删掉或放下（`the pen lies on the desk beside her hand`），"
    "不能让同一只手一边贴脸/放桌上一边还写着 holding。\n"
    "   · 用户说「改 / 换 / 去掉 / 加上」但没点名角色 → 角色身份沿用旧的；"
    "只有他明说「换成 XX 角色 / 换成银发 / 换个瞳色」才改这些。\n"
    "- 原提示词是「（无）」时才按画面整段描述：那种情况说明这张不是本机器人画的图。\n"
    # 2026-12-05 用户拍板：引用自家回执（账本查得到原词 + 原渠道）默认改词重跑——
    # 在原词上改几个词、沿用原渠道、换种子；局部改动也走这条，不默认垫图、不默认 Qwen。
    # Qwen 垫图只留给：改画面文字、动漫转真人、修复、点名 Qwen、溯源不到原渠道又要保构图。
    "- **渠道和垫不垫图（2026-12-05 二次拍板）：默认不垫图。**\n"
    "  ⓿ **默认路**：**`source_image` 留空**，把这张图当参考反推出一版新词，"
    "在原词上按新需求改几个词，`skill` 沿用原渠道，`seed` 留空换种子"
    "（用户明说同种子 / 相同种子时例外，填原种子），"
    "走文生图重新画。换装、增减衣物、去衣、加删物件、表情、姿势、朝向、换画风、要更精致"
    "这类改动**全走这条**——不垫图、不默认 Qwen。**改手部动作时，手里原来的道具跟着手走**："
    "手要放桌面/腿上/脸上/撑地或空出来，就删掉 `holding a pen/phone/cup`，"
    "改成放下（`the pen lies on the desk beside her hand`）或省略，不要死板保留旧道具。\n"
    "  ① **只有原话明确要在原图上改才垫图**：出现图生图 / 垫图 / 在这张上改 / 照着画 / "
    "复刻 / 改这张。**唯一自动例外**：说「修复 / 修清楚 / 去糊」→ `qwen-restore` + 填 1。"
    "**能垫图的只有三个**（2026-12-05 三度收紧）：`qwen_image_v1`、`qwen-restore`、"
    "`krea2-jiguang`；silver / silver-hd / hd_3_* / rs29 / anima 系、以及 NAI 的垫图"
    "已经全部关掉（实测脸和配色被自家 LoRA 重画），填了会被静默退回文生图。\n"
    "　　**垫图轮的 prompt 怎么写（实测口径，务必照做）**：只写「角色长什么样 + "
    "穿什么 + 这轮要改的那一处」，**不写动作 / 姿势 / 机位 / 景别 / 画风词**——"
    "姿势和构图由底图锁着，写了反而跟底图打架；画风由渠道自带，写了会盖掉它。"
    "外观必须写全：发色、瞳色、发型、服装逐件写清；"
    "**prompt 留空会跑出废图**（实测过：空词 → 金发无脸、站姿乱跑、画面跑偏）。\n"
    "  ② 要更精致——细化 / 更细 / 更放得开 / 质感差 / 再修一遍 → `source_image` 留空，"
    "在原词上补细节词、沿用原渠道文生图重跑（不垫图）；\n"
    "  ②.5 只说要**换个画风重画一张**（「换成厚涂 / 水彩 / 赛璐璐」「换个画风但人别动」"
    "而**没指着这张图**）→ 不垫图：把要的画风词写进 prompt、沿用原渠道文生图重画；"
    "他点名极光、或在极光上改，才按 ① 垫；\n"
    "  ②.6 **指着这张图换画法**（「把这张 / 这张图 / 它」+ 转黑白漫画 / 赛璐璐 / "
    "水彩 / 厚涂 / 素描线稿 / 复古胶片，保留构图只换画法）→ `source_image` 填 1、"
    "`skill=qwen_image_v1`（全站唯一能做风格迁移）。prompt 先写保留句「人物、姿势、"
    "构图、背景保持不变」，再把画法写死（黑白：`black and white manga, clean lineart, "
    "screentone shading, no color`），末尾 `keep everything else exactly the same`；"
    "只写 black and white 会出一张黑白照片（底模 baked 真人 LoRA、cfg=1 负面词不生效）。"
    "暗调 / 暖色 / 白天改晚上这类调色不算换画法，仍走 0；\n"
    "  ③ 指出哪里画错了——几只手指、手脚崩、物件位置不对、脸不像 → `source_image` 留空，"
    "照原提示词改掉对不上的那几个词，`skill` 沿用原渠道，`seed` 留空换种子重跑；\n"
    "  ④ 要另一张画面——换角度 / 换机位 / 换景别 / 要全身照 / 重排构图 → `source_image` 留空，"
    "按新角度重算可见物（低机位仰拍写地板前景 + 桌底/椅面/大腿下侧可见，桌面顶面和桌面物品删掉；"
    "俯视写 high angle shot from above；俯拍时桌面顶面可见），角色/服装/光线可保留，原渠道文生图；"
    "不能只在旧词上追加一个 low angle。\n"
    "  ⑤ 用户**点名**渠道（如「krea2极光」「anima线条」「换成 silver」）→ 照他点的填，"
    "压过上面全部默认；用户自己给了提示词就原样用，不改写、不删词。\n"
    "- **渠道**：用户原话点名了渠道就照他点的填；没点名时按这轮需求判渠道，"
    "**不要硬锁回上一张的渠道**。只有判不出渠道才走默认。\n"
    # 渠道清单必须写在这里：改图管道不走 `_MASTER_TEMPLATE`，模板里没有 id
    # 表时模型听不懂「换 silver」，只会沿用原渠道（2026-10-06 19:22 群
    # 580929233 实录：引用图 +「silver 生成」→ 又跑了一次 jank）。
    "- 渠道 id 只有这些（用户点名换渠道时照左边说的话填右边那个）：\n"
    "  **用户没点名渠道时，渠道一律是被引用那张的原渠道（只有 ②/②-2/③ 那几类"
    "明说要垫图的效果例外）；原渠道查不到（不是自家图）才留空走默认**；\n"
    # 2026-12-06 用户报的 bug（私聊 1294417693 原话 `anima-line` + 引用图 →
    # 落成 hd_3_clear）：模型把 `-line` 当后缀漏掉，拿「anima = 三档」那条换算
    # 成 hd_3_clear，白名单放行、画风整个换掉。病根是两张表紧挨着、三档那条
    # 排在前面。现在**独立配方排在前面**，并写死「整串照填、不许拆」。
    "  ⚠️ **原话里出现了哪个渠道 id，就原样填那个，一个字都不许拆、不许换算。**"
    "带连字符的整串是一个渠道名（`anima-line` 就是 anima-line，不是「anima 三档"
    "加个 line 后缀」，**绝不能换算成 hd_3_clear**）；`-` 后面的字漏掉就换错渠道了。"
    "这条优先于下面每一条。\n"
    "  anima-line / anima-2s / anima-2n / anima-real / anima-guizhencao / anima-flesh / "
    "anima-ae / anima-mh / anima-guangrun / anima-q / anima-dyl = "
    "说「anima线条 / anima 2s / anima 2n / anima写实 / anima鬼针草 / anima肉感 / "
    "anima ae / anima mh / anima光润 / Q版 / anima淡彩」"
    "（独立配方，不在画风体系里；原话写了 anima-line 这类整串就填它，"
    "**别往三档上靠**）；\n"
    "  anima（= 三档）= hd_3_<画风>（**只对应裸 `anima` 或「三档 / 二档 / 默认档」"
    "这类档位词**，带连字符的 anima-xxx 不归这条；"
    "文生图末尾带 2x 像素放大 → 3072×4608；"
    "**垫图已关**，只能文生图；"
    "画风只有 clear/soft/gloss/curvy 四种，例「anima gloss」= hd_3_gloss，"
    "没说画风 = hd_3_clear）；\n"
    "  nai / nai_wide = 说「nai」（画师串和权重语法认这两个）；\n"
    # 2026-11-29 晚放回 silver-hd（当天早上归档时这行被删过）。
    # 2026-12-05：两者的图生图已关，只剩文生图。
    "  silver / silver-hd = 说「silver」/「silver 超清」（silver-hd 是 3x 超清，"
    "慢、单张 ≈18 MB；**垫图已关，只能文生图**；"
    "文生图末尾放大被全局旁路时两者同尺寸，这不是错误）；\n"
    "  qwen_image_v1 = 说「qwen / 千问 / 通义」（统一 25 步 / 1024×1536 / 真人 LoRA；"
    "图生图 1248 面积档 / denoise 1.0，直出 1024×1536 不放大；"
    "qwen-hd / qwen30 / qwen真人 已下架，旧说法一律落到这里）；"
    "image_gen_v1 = 说「sd」；\n"
    "  krea2-asianmix / krea2-anime2real / krea2-coscandid / krea2-creamy / "
    "krea2-general / krea2-jiguang / krea2-xianshi / krea2-shanliang"
    " = krea2 系 8 条，用户原话点「krea2亚洲真人 / krea2动漫真人 / krea2真人cos / "
    "krea2奶油 / krea2通用 / krea2极光 / krea2现实 / krea2闪亮」时对应填；\n"
    # 2026-12-10 封存米山舞 / 柔光 / 写实 / 鬼针草四条，旧说法仍认但一律落默认档；
    # 同日核对：rella / pokemon / mingyin / minggui / jiguang-1x 的目录早就不在了，
    # 上面这份清单也一并收敛，免得模型照旧清单填一个不存在的 id。
    "  ⚠️ 2026-12-10 封存米山舞 / 柔光 / 写实 / 鬼针草（已挪进 `skills/_off/`），"
    "极光单次版（`krea2-jiguang-1x`）也早下架：这些旧说法照样认、"
    "但都落默认档，**别再当渠道填**；说「极光单次」同样落 `krea2-jiguang`；\n"
    "  qwen-charsheet = 说「qwen 角色设定表」（**7 分区** character design sheet 工作流，\n"
    "  qwen-image-2.1 上，2304×1536 / 16 步，不放大；右下细节格不画文字）。\n"
    "  qwen-restore = 说「qwen修复」（**引用图修复**工作流，qwen-image-2.1 + 修复 LoRA，\n"
    "  1536 面积档 / 25 步，不放大；引用图轮由代码专路直接入队，不用你填 skill）。\n"
    "  ⚠️ 通用「krea2」已下架，原话只说了 krea2 没带风格词时**别填 krea2 系**"
    "（那 8 个名字都不是他说的），skill 别填。\n"
    "  nffa / cunny / miao = 原话点名才填；\n"
    "  moss = 原话点名「moss」才填（MOSS-Image 5B，**20 步** / 896×1344 / "
    "约 60 秒，画面出字最准，纯文生图；8 步 / 50 步两档已下架，"
    "说「moss8 / moss50」也一律落这一条）；\n"
    "  moss-light = 原话点名「moss光影」才填（同 moss 骨架，多 LoRA 光影组合"
    "——光影+nai5+米山舞+光润皮肤，竖版 20 步；老说法 moss光影1/2/3 也归这条）；\n"
    "  jank = 原话明说「jank」才填（用户自定义渠道）。\n"
    "  「银发 / silver hair」是画发色、不是点名渠道，别因为它就改填 silver。\n"
    "【图生图：默认不垫图】\n"
    "引用 / 附图本身**不等于要垫图**。默认把这张图当参考、反推出一版新词，"
    "**不填 `source_image`**，走文生图重新画。先判一件事：用户有没有**明说**要在原图上改"
    "（图生图 / 垫图 / 在这张上改 / 照着画 / 复刻 / 改这张），或说了「修复」。\n"
    " ① **默认路（绝大多数需求）**：引用带编号的自家回执、或自己附的图 + 说「哪里不对 / "
    "把 X 改成 Y」（换装、增减衣物、表情、姿势、朝向、要更精致这类局部改动也算）"
    "→ **不垫图**（不填 `source_image`），在原词上改几个词 / 补细节，skill 沿用原渠道。\n"
    "   先把画面看清楚：手几根、瞳色、姿势、衣服、画面里有没有多余的人；"
    "再对照账本原词，判是**哪个词写错了**还是**画面跑偏了**，只改对不上的那几处。"
    "**账本词和画面对不上时以画面为准**，别整段重写、别把对的部分也换掉。\n"
    "   改完直接重跑：**不填 `seed`**——不填就自动换一个新种子。"
    "要的是另一张画面（换姿势 / 换角度 / 换机位 / 换景别 /「重画一版」/ 同感觉再来一张）"
    "也走这条：不垫图、改词、换种子、原渠道重跑。**但改视角/机位/景别不是逐字保留局部词**："
    "角色/服装/光线可保留，构图和可见物必须按新角度重算。低机位仰拍写 "
    "`low angle, looking up from floor level`、`the floor fills the bottom foreground`、"
    "从下往上看得到桌底/椅面下侧/大腿下侧、`her head is high above looking down toward the viewer`，"
    "桌面顶面和桌面上的本子/手机/笔袋必须删掉（这个角度看不到，留着会把镜头拉回平视）；"
    "俯视写 `high angle shot from above looking down`，桌面顶面和桌面物品这时可以写；"
    "禁止写 `Camera` / `the camera` / `viewfinder`，也不能只追加一个 `low angle`。"
    "改手部动作同理：手要放桌上/腿上/脸上/撑地或空出来，就删掉原词里的 "
    "`holding a pen/phone/cup`，改成放在旁边或省略，不要死板保留旧道具；"
    "同一条手臂不能同时既接触别处又 `holding ...`。\n"
    "   同画面只调色 / 换光（加滤镜 / 暗调 / 亮调 / 暖色 / 「白天改成晚上」）："
    "原提示词**原样保留**，只在末尾**追加**色彩与光线词"
    "（`dark tone, moody lighting, low-key lighting` / `warm color grade, "
    "golden hour` / `night scene, moonlight`），不重新描述画面。"
    "**换画法不在这一条**（要换画法见 ②-3）。\n"
    " ② **他明说要在原图上改 / 加画面里的文字**（「把这张图里的字改成 X」"
    "「附上文字 X」「加一行 X」「在这张图上写 X」），或点名 "
    "Qwen / 千问 / 通义要他动这张 → **垫图走 Qwen**："
    "`source_image` 填 1、`skill` 填 `qwen_image_v1`"
    "（1248 面积档 / denoise 1.0 / 直出 1024×1536，不放大）。\n"
    "   prompt 按 **Qwen 加文字规则**写（Qwen 专属规则里「往图上加文字」那条），要点："
    "**中文直接写、台词一个字不改**，精确文本只用英文双引号包住并把「」『』剥掉；"
    "写清载体（白色圆角框 / 黑色细边框 / 黑体，或原有材质底色）、位置（人物脸部以外"
    "的空白处）、排版（2 到 3 行居中、每行不超过 8 个字、字迹清晰）；"
    "末尾补正面保留句「人物、服装、姿势、背景和画风保持不变」，"
    "**别用 `keep everything else exactly the same` 这种英文否定式兜底**。\n"
    "   **改已有文字**写「哪里、原来写的是什么、改成什么」+「字体 / 字号 / 颜色 / "
    "位置保持不变」，一次只改一处；**原来是没字的必须写「添加」**，写「改成」模型会"
    "因为没有原文而乱摆位置或干脆不画（2026-12-07 16:58 那单就是这么丢的字）。\n"
    "   文字类包括：海报 / 封面标题、截图上的粉丝数或数字、招牌、字幕、水印、便签。"
    "Qwen 在文字上最强（中英双语，能保住原字体字号）；换装 / 增减衣物这类溯源成功的 "
    "局部改动走 ① 原渠道改词，不默认垫 Qwen。罕见字 / 书法字一次改不对就再改一次，别退回重画。\n"
    "   他明说要在原图上重画、又点名 **Krea2 极光**（保构图换细节）→ `source_image` 填 1、"
    "`skill` 填 `krea2-jiguang`（denoise 0.6）；**只说极光只是换出图渠道，不垫图**。\n"
    # 2026-12-04：动漫转真人必须走 qwen + 垫图。以前这条没写，模型把它当
    # 「更精致」丢给 krea2-jiguang，结果永远出二次元（用户报的正是这个）。
    " ②-2 **他明说把这张转真人**（「把这张变真人版 / 这张转真人 / 2D 转真人 / "
    "二次元转真人 / 做成真人照片」）→ `source_image` 填 1、`skill=qwen_image_v1`。"
    "prompt 写「把二次元形象转成真实照片，保持脸型、五官、发型、服装、姿势、"
    "构图不变，换成真实皮肤质感、单根发丝、真实布料与摄影级光影」。"
    "这是 Qwen 独有的强项，**别导去 krea2 / anima**。\n"
    # 2026-12-17 站主拍板：Qwen-Image-Edit 官方能力里「风格迁移」是 high-level 语义编辑，
    # 本机能做但提示词侧从来没给路由——① 还把「换画风」归进不垫图清单，同一份模板两个答案，
    # 表现成用户报的「有时候成功有时候不成功」。这里按「有没有指着这张图」切开。
    " ②-3 **他指着这张图换画法**（「把这张转黑白漫画 / 赛璐璐 / 水彩 / 厚涂 / "
    "素描线稿 / 复古胶片」，即**保留构图只换画法**）→ `source_image` 填 1、"
    "`skill=qwen_image_v1`（全站唯一能做风格迁移的一条）。prompt 先写保留句"
    "「人物、姿势、构图、背景保持不变」，再把画法**写死**：黑白写 "
    "`black and white manga, clean lineart, screentone shading, no color`，"
    "赛璐璐写 `cel shading, flat color blocks, hard edges`，水彩写 "
    "`watercolor wash, soft bleeding edges`。"
    "**只写 black and white 会出一张黑白照片**——本机底模 baked 真人 LoRA、cfg=1 "
    "负面词完全不生效。只说要「换个画风重画一张」、没指着这张图的，仍走 ①；"
    "暗调 / 暖色 / 白天改晚上这类调色不算换画法，也在 ① 原渠道加词。\n"
    " ③ **修复**（引用图 + 「修复 / 修清楚 / 去糊 / 去噪」）= 把这张图本身修清楚，"
    "不是重画 → `skill` 填 `qwen-restore`、`source_image` 填 1，"
    "prompt 只写用户额外提的要求（没提就空着）。"
    "⚠️ 原话里带「qwen」的修复，代码专路已经自己入队了、轮不到你；"
    "**只打「修复」两个字时得你自己填**。没给图就直说「修复 得配一张图」。\n"
    " ④ **带图但什么都没说要改哪**（「照着这个再跑一版」「不用做其它改变」"
    "「换个种子重画」）→ **不许留空、不许反问**：prompt 直接填这张图完整的"
    "画面描述（自家图用账本原词，别人的图按画面写全），照 ① 改词重跑。\n"
    "  只是评价这张图 / 问图什么来头 → **不填** `source_image`，按点评回复。\n"
    "- {lang}\n"
    # 写实人像通用写法：改图管道**不走** `_MASTER_TEMPLATE`，所以这里也要有
    # 一份，与主模板共用 `_REAL_PORTRAIT_RULES`（2026-10-23 起不再按渠道附加）。
    # 来路：2026-10-20 22:57 前这里没有任何注入点，群里三条「qwen + 引用图」
    # 产出的 prompt 里连 `A realistic photograph ... photorealistic style`
    # 都出来了——正是这套规则要压掉的写法。
    + _REAL_PORTRAIT_RULES
    # 2026-11-18：改图模板也常驻 Qwen / Krea2 写法——换装、改手势的物理细节
    # 主要在这条管道上用到，和主模板共用同一份固定文案。
    + _CHANNEL_RULES
    + _NEGATION_RULE
    + "- 禁止权重语法 (tag:1.2)、{{tag}}、::\n"
    "- 具体角色没把握就写外貌特征+作品名，不要编造不存在的角色名\n"
    # 逃逸口**一直开着**：以前代码扫原话认机制词，认到就换成「必须出 prompt」
    # 那段（`_ESCAPE_FORBIDDEN`，2026-10-06 随图生图硬编码一起删）。现在由模型
    # 自己判「这轮是改图还是随口评价」，它判成评价就只回反推。
    "- **别反问**（2026-10-07 用户拍板）：用户明确要改 / 要重画（「换XX」"
    "「改XX」「跑一张」「再来一版」）就直接给 prompt，不许问「要不要改」"
    "「这样可以吗」「确认一下」。\n"
    # 2026-10-17 用户拍板：删掉 `_AGAIN_RE` 关键词早退，把「最近一次生图」当
    # **事实**喂给模型，让它自己判断是重跑还是改。所以这里得告诉它这份事实怎么用。
    # 2026-12-06：`{recent}` 在改图管道里已经恒空（有图就看图，不给上一单，
    # 见 `_revise` 的 else 分支）。所以这条以前写的「就用本会话最近一次生图
    # 那行」已经没有那一行了，改成「照画面重写」——否则模型会去找一个不存在的段。
    "- 用户说「再来一张 / 重跑一版 / 换个种子 / 再画一次」而**没说要改什么** → "
    "prompt 直接用上面「原提示词」（它是「（无）」就照这张画面重写整段），"
    "skill 沿用当时的渠道（用户点名换才换），**不反问、不留空**。\n"
    "- **用户的话不是修改/生图请求**（夸奖、闲聊、问别的事）→ 只输出一个 "
    "reverse 字段，值 = 这张图的英文描述（一段读得通的句子，把谁在画面哪里、"
    "朝哪看、手在哪、和什么接触都写出来；名词可以带 danbooru 写法，"
    "但别只罗列标签、别照抄这句话）\n"
    "{search}"
    "原提示词（渠道 {last_skill}）：\n{last_prompt}\n"
    "{recent}"
    "用户的话：{text}"
)

# 会话最近一次直达入队的任务（修正/重跑管道的「原提示词」来源）。
# 内存态就够：这些场景发生在刚出图之后，进程重启丢了也就是少个上下文。
_LAST_JOB = {}
_JOB_LOCK = __import__("threading").Lock()


def _seed_ok(seed):
    return seed is not None and str(seed).strip() != ""


# 用户原话里明确在要种子（不是在普通画面词里出现 seed）：同种子/原种子，或写了数字
_SEED_ASK_RE = re.compile(
    r"(?:同|相同|同一个?|同样的?|这个|用这个|原)种子|"
    r"(?:seed|种子)\s*[:：=]?\s*\d+", re.I)


def _asks_seed(text, seed=None):
    t = str(text or "")
    if _SEED_ASK_RE.search(t):
        return True
    return _seed_ok(seed) and str(seed).strip() in t


def _drop_unasked_nai_seed(skill, text, seed):
    """NAI 不认 seed：用户没点名种子时，丢掉模型从【上一张】顺手抄来的 seed。

    用户原话明确要种子时保留，让 generate_image 照旧回那句「NAI 种子指定不了」，
    不能把用户真正的诉求默默吞掉。
    """
    if (str(skill or "").strip() in image_jobs.NAI_SKILLS and _seed_ok(seed)
            and not _asks_seed(text, seed)):
        log.info("[direct] %s 不认 seed，忽略模型自填的 %s（原话没点名种子）",
                 skill, seed)
        return None
    return seed


def _remember_job(session_key, skill, prompt, seed=None):
    job = {"skill": skill, "prompt": prompt}
    # NAI 的种子不可复现，别记进【上一张】再被模型抄回来
    if str(skill or "").strip() in image_jobs.NAI_SKILLS:
        seed = None
    if _seed_ok(seed):
        job["seed"] = seed
    with _JOB_LOCK:
        _LAST_JOB[session_key] = job


# 会话最近一次「直达动作」的一句话，给 `qq_bot` 落史用——下一轮的【最近对话】
# 里得有 AI 上一轮到底干了什么。单张生图和连续漫画都走这儿，格式统一。
#
# 为什么不复用 `_LAST_JOB`：那份的语义是「单张任务」，`_revise`（引用图改图）
# 和 `_revise` 的 `{recent}` 事实都拿它当**单张提示词**用；漫画的 brief 是
# 中文剧情，塞进去会被当成提示词重跑一张垃圾图。所以两件事分开记。
_LAST_DESC = {}


def _note_desc(line):
    """记下本轮直达动作。取不到会话就不记——落史是附赠，不许影响主流程。"""
    try:
        key = qq_api.current_session_key()
    except Exception:
        return
    if not key:
        return
    with _JOB_LOCK:
        _LAST_DESC[key] = line


def last_direct_desc(session_key):
    """上一轮直达动作的一句话（qq_bot 落史用）；没干过返回 ""。"""
    with _JOB_LOCK:
        return _LAST_DESC.get(session_key, "")


def _last_job(session_key):
    """上一张图的渠道 + 提示词。先读内存，空了从账本兜底（跨进程重启）。

    2026-11-18 用户要求：「再来一张」跨重启也要能拿到上一张的渠道和提示词。
    `_LAST_JOB` 是进程内字典，bot 一重启就空；账本 `state/image_log.jsonl`
    有 target / target_id / skill / prompt，按会话取最后一行即可。
    """
    with _JOB_LOCK:
        job = dict(_LAST_JOB[session_key]) if session_key in _LAST_JOB else None
    try:
        # 只给**当前会话**兜底：账本里别的会话的记录不能串过来。
        if session_key and qq_api.current_session_key() != session_key:
            return job
        target, target_id = qq_api.current_context()
    except Exception:                                  # noqa: BLE001
        if job:
            return job
        return None
    if not target or not target_id:
        return job
    row = image_log.latest_for(target, target_id)
    if job:
        # 内存里是入队时记的，随机种子要等发图落账后才有；同会话同提示词才补。
        if (not _seed_ok(job.get("seed")) and row
                and row.get("prompt") == job.get("prompt")
                and row.get("skill") == job.get("skill")):
            if _seed_ok(row.get("seed")):
                job["seed"] = row.get("seed")
            if row.get("tag"):
                job["tag"] = row.get("tag")
        return job
    if not row or not row.get("prompt"):
        return None
    out = {"skill": row.get("skill") or "", "prompt": row.get("prompt") or "",
           "tag": row.get("tag") or ""}
    if _seed_ok(row.get("seed")):
        out["seed"] = row.get("seed")
    return out


def _last_job_line(job, limit=200):
    """【上一张】那一段的渲染；没有上一张就写「（无）」。

    `limit`：引用卡片那条路给整串（2026-11-27）——用户明确指的就是那一张，
    截一半就不是它了；「再来一张」那种顺手带上的上下文仍只给 200 字够用。
    """
    if not job:
        return "（无）"
    out = "[直达生图] %s：%s" % (job.get("skill") or "默认",
                                 (job.get("prompt") or "")[:limit])
    if _seed_ok(job.get("seed")):
        out += "\nseed：%s" % job.get("seed")
    return out


def _is_channel_word(tok):
    """`tok` 是不是**用户点名的渠道 / 档位 / 画风词**（整词，不含正文）。

    只给「署名例外」用：命中就说明这个冒号前缀是**指令**，不是群聊署名。
    """
    t = (tok or "").strip()
    if not t:
        return False
    low = t.lower()
    return (low in _allowed_skills() or t in _FIXED_CHAN_MAP
            or bool(_FIXED_CHAN_RE.fullmatch(t))
            or t in _TIER_MAP or low in _TIER_MAP
            or t in _STYLE_ALIASES or low in _STYLE_ALIASES)


def _strip_attribution(text):
    """剥掉群聊署名前缀（「胡桃桃：好」这种），每行各剥一次。

    ⚠️ **渠道名不许当署名剥掉**（2026-10-16 用户报）。`_ATTRIBUTION_RE` 的形状
    是「行首 1~20 字 + 全角冒号」，而用户点渠道最顺手的写法正好长这样——他
    直接抄机器人回执里那句 `krea2-coscandid：realistic cosplay photo, 1girl…`。
    实测这层会把前缀整个吃掉、渠道跟着丢、静默落默认渠道：23:01 / 23:05 /
    23:06 三次「krea2-coscandid：…」全中（`_parse_channel` 拿到的是剥完的纯
    英文，自然认不出）。所以先看一眼前缀是不是认得出的渠道词，是就**不剥**。
    （同一个正则以前也踩过类似的坑，见 `confirm_gate` 里关于 NAI 权号 `::`
    那段——那次是半角冒号，这次是全角。）
    """
    out = []
    for line in (text or "").split("\n"):
        m = _ATTRIBUTION_RE.match(line or "")
        if m:
            head = m.group(0).strip()
            if head.endswith("："):
                head = head[:-1].strip()
            if _is_channel_word(head):
                out.append(line)
                continue
        out.append(_ATTRIBUTION_RE.sub("", line or "", count=1))
    return "\n".join(out)


def _strip_own_names(text):
    """剥掉消息开头的机器人自己的名字（含文字 @ 的括号扩展）。

    群实录（2026-10-05 01:07）：「@大大怪（生图机器人，贼拉快，种类多） 三档
    soft 初音未来」顶着昵称扩展，渠道词永远匹配不上。名字表 = 群触发关键词
    （QQ_GROUP_KEYWORDS，就是机器人的名字们）。
    """
    t = (text or "").strip()
    for _ in range(3):                       # 最多剥三层（名字叠名字很少见）
        t = re.sub(r"^[＠@]\s*", "", t)
        for kw in sorted(QQ_GROUP_KEYWORDS, key=len, reverse=True):
            # 名字后面的括号扩展（「大大怪（生图机器人，贼拉快，种类多）」）
            # 和分隔符都可有可无：「大大怪 三档」「大大怪三档」都要剥干净。
            m = re.match(
                re.escape(kw) + r"(?:\s*[（(][^）)]{0,40}[）)])?\s*", t)
            if m:
                t = t[m.end():]
                break
        else:
            break
    return t.strip()


def _recent_lines(history, limit=5):
    """最近 **5 条用户消息**，压成短行给转译调用看指代。

    2026-11-18 用户拍板：「最近对话改成 5 条用户消息即可，它只是一个生图
    机器人，不需要看自己前面回了什么。」所以 **AI 侧一条都不留**——包括
    `[直达生图]` 记账行。上一张的渠道和提示词改由独立的【上一张】
    （`last_job` + 账本兜底）提供，见 `_last_job`。

    菜单和生图回执整行滤掉（2026-10-05 用户点名）：不然最近 5 条全是
    「🎨 生图直达…」，指代上下文等于没有。
    """
    lines = []
    for m in history or []:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if not isinstance(c, str) or not c.strip():
            continue
        if _RECENT_NOISE_RE.search(c):
            continue
        lines.append("用户：%s" % c.strip()[:120])
    return "\n".join(lines[-limit:])


def _extract_json(text):
    """从回复里抠 JSON。容错 ```json 围栏、前后废话；抠不出返回 None。"""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _llm_target(agent_id):
    """把 agent 的模型选择解析成 `call_llm` 的 provider/model/strict。

    管理页给 QQ agent 选了 provider，就该连直达生图这条轻量调用也走它——
    此前这里恒走 `.env` 的全局降级链，页面写着「DeepSeek 官方」、日志却
    先打中转站，用户看到的「选了官方仍在降级」就是这个缺口。

    只有 agent.json 真写了 provider 才 strict：选了谁就只用谁，连不上不
    往后降级；没选（沿用全局链）时保持旧行为，空 provider 不改变候选链。
    """
    if not agent_id:
        return None, None, False
    try:
        from app.core import agents as agent_store
        cfg = agent_store.agent_config(agent_id)
        provider = str(cfg.get("provider") or "").strip() or None
        model = str(cfg.get("model") or "").strip() or None
        return provider, model, bool(provider)
    except Exception:                                  # noqa: BLE001
        log.warning("[direct] 读取 agent 模型配置失败，回退全局链", exc_info=True)
        return None, None, False


_LLM_TARGETS = threading.local()


@contextmanager
def _llm_scope(provider=None, model=None, strict=False):
    """当前线程的模型选择作用域。

    `_translate` 内部有多个 `_ask` / 重问调用，逐层传参既啰嗦，也会让
    `patch.object(direct_gen, "_ask", side_effect=fake_ask)` 这类老用例
    因多一个关键字参数直接 TypeError。用线程本地作用域，`_ask(content)`
    的调用形态保持不变，模型选择只在当前这一轮生效、退出即还原。
    """
    old = getattr(_LLM_TARGETS, "value", None)
    _LLM_TARGETS.value = (provider, model, strict)
    try:
        yield
    finally:
        if old is None:
            try:
                del _LLM_TARGETS.value
            except AttributeError:
                pass
        else:
            _LLM_TARGETS.value = old


def _ask(content):
    """一次 LLM 调用 + 抠 JSON。拿不到有效结果返回 None。

    provider/model/strict 由 `_llm_scope` 提供：管理页给 QQ agent 选了模型，
    直达生图这条轻量调用也走它；没有作用域时才落回全局链。
    """
    provider, model, strict = (getattr(_LLM_TARGETS, "value", None)
                               or (None, None, False))
    try:
        reply = llm.call_llm(
            [{"role": "user", "content": content}], timeout=60,
            provider=provider, model=model, strict=strict)
    except Exception as e:
        log.warning("[direct] LLM 调用失败：%s", e)
        return None
    data = _extract_json(reply)
    if not data:
        log.warning("[direct] 输出不是 JSON（%r）", (reply or "")[:120])
    return data


def pop_qa(session_key):
    """取走本轮回复的落史记录（user_text, reply），没有返回 None。"""
    return _QA_LAST.pop(session_key, None)


def _humanize_error(result):
    """工具返回的「错误：…」文案是写给模型看的，尾巴带着指示语句。
    直达管道直接发给真人，只留第一句。"""
    first = result.split("。")[0].strip()
    return first if first.endswith("。") else first + "。"


# 取图类失败的原文特征（2026-12-04）。`generate_image` 的垫图分支只
# `return str(e)`，不走「错误：」，requests 抛的原文就会一路流到群回执。
_FETCH_FAIL_RE = re.compile(
    r"图片下载失败|No connection adapters|Invalid URL|图片读不出来", re.I)


def _random_resample(kind):
    """随机口令被审核拦下时，worker 用来换一条新提示词的可调用体。

    kind：萝莉 / 兽耳 / 女仆（同主题重抽）或 waifu（整个角色重抽）。
    任何异常都吞掉返回 ""——重抽失败走兜底话术，不该炸 worker 线程。
    """
    def fn():
        try:
            if kind == "waifu":
                return random_tags.draw_waifu()[1]
            return random_tags.sample_prompt(kind)
        except Exception:
            log.exception("[direct] 随机重抽失败（%s）", kind)
            return ""
    return fn


def _enqueue(skill, prompt, text, source_image=False, seed=None,
             resample_fn=None, character="", skip_dup=False, prompt_fix=False,
             ratio=None, landscape=None):
    """转译结果落队。返回要发回会话的文本；成功且回执已直发返回 ""。

    source_image=True → 垫本轮引用的那张图（传 "1"，下游 comfy_src.resolve
    解析；引用图取不到会报错回给用户）。**只有模型在改图 JSON 里自己填了
    `source_image` 才会是 True**（2026-10-06 起代码不再扫原话判）。
    seed 非空 → 复刻账本里那张图的种子（引用 HT 图换档场景），下游
    _resolve_seed 会校验范围；只往本机渠道传（NAI 拒收 seed）。
    resample_fn 非空 → 随机口令的「被拦静默重抽」钩子（见 _random_resample）。
    character 非空 → 大大怪在角色库候选块里挑好的 key（2026-11-06），直通
    `char_loras.apply(key=…)`；空串 = 旧行为（走向量召回 + 大模型判定）。
    skip_dup=True（2026-11-26 跑图台抽卡专用）→ 跳过 `_generate_image` 里的
    「同会话同参数图在途就不排第二张」守卫。那个守卫是给 QQ 对话里模型的重复
    误提交用的；跑图台连排 5 张同渠道同提示词（种子各不同）是用户明确要的，
    不该被它吞掉。QQ / 群友路径不传，恒 False，行为不变。
    prompt_fix=True（2026-12-02 用户拍板，**只有跑图台抽卡直达传**）→ 出图前
    先让 AI 补正提示词里的身体错位/多手多脚/物件归属矛盾。QQ 点名渠道那条
    链路不传，已有的 AI 辅助渠道一律不动。
    ratio（2026-12-17 站主拍板，QQ 跑图台会显式传；2026-12-22 起 QQ 直达生图
    也认自然语言比例）→ 目标宽高比 `"2:3"`：下游只改画布宽高、保面积，耗时
    不变（见 `gen_params.apply_ratio`）。垫图那张跳过的判断在 `generate_image`
    里，不在这儿重复。显式没传时从原话里认一次（`16:9` / `横屏` 等）。
    """
    from app.tools.normal import generate_image as gi
    if not ratio and text:
        from app.features.image import gen_params as _gp
        ratio = _gp.ratio_from_text(text)
    extra = {}
    if ratio:
        extra["ratio"] = ratio
    if landscape is not None:
        extra["landscape"] = landscape
    source_image = _i2i_guard(text, skill, source_image)
    if source_image:
        extra["source_image"] = "1"
    # 原话没点名种子时，模型自填的占位种子一律忽略；NAI 另有不兼容兜底。
    if _seed_ok(seed) and not _asks_seed(text, seed):
        log.info("[direct] 原话没点名种子，忽略模型自填 seed=%s", seed)
        seed = None
    seed = _drop_unasked_nai_seed(skill, text, seed)
    if _seed_ok(seed):
        extra["seed"] = seed
    if resample_fn:
        extra["resample_fn"] = resample_fn
    if character:
        extra["character"] = character
    if prompt_fix:
        extra["prompt_fix"] = True
    # 随心配预设复用（2026-11-13）：skill 已判成 `_anima_random`，原话里若
    # 带了某个预设名（如「随心配 可爱画风」），就把预设名传给下游按配方出图，
    # 不随机抽卡。只做「库里有没有这个名字」的事实匹配，不猜近似。
    if skill == "_anima_random" and text:
        from app.features.bench import api as runbench_api
        for _pn in runbench_api.list_names():
            if _pn in text:
                extra["anima_preset"] = _pn
                break
    # 原话里带 `zdy-xxx` 令牌 → 交给下游套用那套 LoRA 槽位。
    # **在这里抽而不是让十几个调用点各传一遍**：漏掉一个的表现是「预设说了
    # 却没生效」，出图了、风格不对，最难查的那种。
    from app.features.image import lora_presets as _lp
    _hit = _lp.extract(text or "")
    _tok = ""
    if _hit:
        _tok = (text or "")[_hit[1]:_hit[2]]
        extra["preset"] = _tok
        # 令牌不是画面内容：留在提示词里会被当成标签画进图里
        if _tok in prompt:
            prompt = prompt.replace(_tok, " ").strip(" ，,、。")
        # ── 预设自带渠道（2026-10-30 修，同日晚二修）──────────────────
        # 预设是在某个渠道上调出来的一套**槽位号**，槽号只对那个模板有意义。
        # 而调用方没点名渠道时传下来的 `skill` 不是用户的选择：可能是兜底
        # 默认档，更常见的是模型自己猜的（实测 `zdy-233跑一版` 被模型填成
        # silver-hd）。拿它套 moss 的槽位 = 3 个 moss LoRA 被按顺序塞进
        # silver 的 2 个槽，出一张风格全错的图。
        # 判据只用代码可检测的事实：**原话里有没有点名渠道**。没点名就一律
        # 交给预设自己的渠道；点名了就按点名的跑（`_named_channel` 只认固定
        # 渠道词，不认画风词，不会把 `soft_focus` 这类误当渠道）。
        _named, _ = _named_channel(text or "")
        # `_named_channel` 只认一张固定词表，而 silver / silver-hd / krea2-*
        # 这些是后来从 skills/ 目录长出来的渠道，不在表里（实测「silver
        # zdy-233」它返回 None）。所以再补一条字面判据：**原话里真的出现了
        # 那个渠道 id** 也算点名。查的是完整 id，不是两个字的关键词，
        # 不会把正文里的普通词误判成渠道。
        if not _named and skill and str(skill).lower() in (text or "").lower():
            _named = skill
        if not _named:
            skill = None
    # skill 为 None = 「交给下游定」（预设渠道，再不行才默认档）。日志里
    # 不能打成 None，否则查日志时看不出这单到底走了哪条。
    _shown = skill or (_tok if _hit else "默认")
    try:
        result = gi._generate_image(
            prompt, skill=skill, _skip_confirm=True,
            user_text=text, skip_dup=skip_dup, **extra)
    except Exception:
        log.exception("[direct] 直接入队失败")
        return "生图请求没发出去，稍后再试。"
    # 先判错误再记「已入队」：从前这两行在错误路径上也会打，日志写着
    # 「直达入队成功」而实际什么都没排上（2026-10-30 查 `zdy-233` 时踩到）。
    # 2026-12-04 补：`generate_image` 的垫图分支取图失败时 return 的是
    # `str(e)`（**没有** `错误：` 前缀），所以这条判据一直漏——当天 13:23 /
    # 13:40 两次把 requests 的 `No connection adapters were found for
    # 'C:\Users\…'` 当成回执原文发进了群。这里按「取图类失败」再兜一道。
    if result.startswith("错误：") or _FETCH_FAIL_RE.search(result or ""):
        log.warning("[direct] 未入队：%s %r → %s", _shown, prompt[:50],
                    result[:120])
        if result.startswith("错误："):
            return _humanize_error(result)
        return "这张图我没取到，让对方把图再发一次就好。"
    log.info("[direct] 直达入队：%s %r（原话 %r）", _shown, prompt[:50],
             text[:50])
    _note_desc("[直达生图] %s：%s" % (_shown, prompt[:200]))
    if result.startswith(image_jobs.RECEIPT_SENT_MARK):
        return ""          # 回执已由工具直发，本轮闭嘴
    return result


# 「anima多图」的触发词（2026-10-16 用户拍板的新渠道名）。**只认这一个写法**，
# 不给单字「anima」放行——「anima线条 / anima写实 / anima鬼针草」是**单张生图
# 渠道**的点名词（见 `_FIXED_CHAN_MAP` / `_FIXED_CHAN_RE`），单看「anima」会把
# 两者搅在一起。
_ANIMA_MULTI_RE = re.compile(r"anima\s*多图", re.I)


def _comic_style(text):
    """原话里点没点名「anima多图」→ "anima"；没点名 → ""（render 侧落回 silver）。

    代码判定，**不让模型复议**：模型习惯把「要好几张」一律当 silver 漫画（模板里
    写的就是那一条），交给它判容易把「anima多图」静默降级成 silver——同 2026-10-08
    「要 10 张漫画、模型填 skill=sd 被回落 silver」那次事故的性质。
    """
    return "anima" if _ANIMA_MULTI_RE.search(text or "") else ""


# ─── 漫画准入白名单（2026-12-04 用户拍板，写死）──────────────────────
# 用户原话：「如果用户没有指明 silver 漫画或者是 anima 多图，那么就不要给它
# 调用漫画渠道，写死限定死」。
# 背景：11-29 那版把「N 张 / 一组 / 一套 / 多张」也当准入，模型见到复数元素
# （人多、多只、多元素）就往漫画泛化，群里时不时蹦一条 10 格漫画白等一分多钟。
# 现在准入只剩**显式的漫画词**：说「N 张」不算——那是要几张图，先给一张。
_COMIC_ASK_RE = re.compile(
    r"漫画(?![风感脸眼])|连环画|条漫|四格|多格|分镜|格子图", re.I)
# 点名渠道的两种说法单独认（「silver 漫画」「anima 多图」）。
_COMIC_ASK_CHAN_RE = _ANIMA_MULTI_RE
# 否定句不算准入：「不要漫画」「别画多格」「不用分镜」。
_COMIC_DENY_RE = re.compile(
    r"(?:不|别|不要|不用|无需|没必要|甭)[^，,。；;！!\n]{0,6}"
    r"(?:漫画|多图|多格|条漫|分镜|连环画)")


def _comic_requested(text):
    """本轮原话是否**明确**要漫画/多图。代码判定，不让模型复议。

    只看原话，不看模型给的 brief / style——那是模型自己的判断，不能当准入证据。
    """
    t = _COMIC_DENY_RE.sub(" ", text or "")
    return bool(_COMIC_ASK_RE.search(t) or _COMIC_ASK_CHAN_RE.search(t))


def _quote_as_brief(tags):
    """把「引用图的识图反推结果」包成一句**中文** brief 交编剧。

    ⚠️ **绝不许把英文 tag 直接当剧情**（2026-10-16 用户报的现场）。识图反推的
    tag 只是**画面描述**，编剧（`comic_story.write_story`）拿到一段没有剧情、
    没有中文的 tag，无从下笔就会去**照抄规范里的示例角色名**——实录：「，anima
    多图」+ 引用一张小猪图 → 出图是「和泉纱雾 + 和泉正宗（1boy）+ 猪」，固定块
    一字不差是 `skills/storyboard-prompt/skill.md` 的男女双人示例。

    用户拍板：**引用图 + 多图 = 把引用图里的内容当主角画成多格**。所以这里如实
    把图里的东西写成主角描述交出去，不回问用户、也不替它编剧情。
    返回 "" = 连画面都没认出来（调用方照常走「说清要画什么」那条提示）。
    """
    tags = (tags or "").strip()
    return ("主角就是引用图里的这个东西：%s" % tags) if tags else ""


def _enqueue_comic(comic, text):
    """漫画轮落队。语义与 `_enqueue` 完全一致：回执已直发返回 ""，否则返回要发的话。

    执行体就是 `generate_comic._generate_comic`——和工具路径同一份代码（闸门、
    剧本、整批后台渲染、回执直发都在里面），不在这儿重写一遍。
    """
    from app.tools.normal import generate_comic as gc
    from app.features.comic import story as comic_story
    brief = (comic.get("brief") or "").strip()
    if not brief:
        return "漫画这条我没看清要画什么故事，把剧情再说一次。"
    # 渠道：契约里钉了就用钉的——**默认路**（没点名渠道）用户什么都没说，
    # 是 `_translate` 代码钉的 anima；没钉才看原话里有没有「anima多图」字样
    # （那是点名路）。`style` 空 = 落回 silver 漫画（默认 10 格）。
    style = (comic.get("style") or "").strip() or _comic_style(text)
    try:
        result = gc._generate_comic(brief, panels=comic.get("panels"), style=style)
    except Exception:
        log.exception("[direct] 漫画入队失败")
        return "漫画请求没发出去，稍后再试。"
    panels = comic_story.clamp_panels(
        comic.get("panels"), default=comic_story.default_panels(style))
    # 群聊只画一格（2026-10-30 用户拍板）：判据在 `generate_comic._generate_comic`
    # 里（那边已经把格数钉成 1）。这里**必须同步**——否则账本写「10 格」而实际
    # 只出一张，`_recent_lines` 会把那个假的格数当事实回喂给下一轮。
    if qq_api.current_context()[0] == "group":
        panels = 1
    log.info("[direct] 漫画入队：%d 格 %r（style=%s，原话 %r）", panels, brief[:50],
             style, text[:50])
    if result.startswith("错误："):
        # 被闸拦掉（生图关了 / 额度用完）= **一张都没画**，
        # 绝不能写进「本轮做了什么」的账本：那一行会被 `_recent_lines` 当事实
        # 回喂给下一轮，模型会照着「[直达漫画] 10 格」继续往下说。
        return _humanize_error(result)
    _note_desc("[直达漫画] %d 格：%s" % (panels, brief[:200]))
    if result.startswith(image_jobs.RECEIPT_SENT_MARK):
        return ""          # 回执已由工具直发，本轮闭嘴
    return result


# 资料包总上限。**2026-11-02 用户拍板：给搜索 Agent 最多 2000 字回复。**
# 原来是「代码定点抽取 ≤600 + Agent ≤600，合计 1000」，那套同一天拆掉了
# （见 `_prefetch_search`）。超了从尾巴截。
DOC_MAX_CHARS = 2000


def _prefetch_search(text):
    """把用户这一轮的**完整原话**交给搜索 Agent，拿回一份资料。失败返回 ""。

    **用户 2026-10-06 拍板：全部流程默认先走一遍搜索**，所以搜索提到
    `decide()` 入口统一做一次，`_translate` 和 `_revise` 共用——原先只有
    `_translate` 内部会搜，改图管道 `_revise` 根本不经过它，导致群里最常见
    的「图生图，角色换XX」从来没走过搜索。

    **2026-11-02 用户拍板，拆掉「代码定点抽取作前置」。** 原话：
    「代码定点抽取给我去除，完整用户问题直接给搜索 agent，然后大模型自己处理，
    我们人是无法用代码处理用户的问题的，或者你定点抽取之后，完整的用户问题
    也要给搜索agent，让agent进行判断，主要还是要大模型自己去进行搜索才是正确
    的，不然人工干预没有意义。」

    所以原来那段 ① `search_tags.extract()` 整段删了，连带交给模型的
    「已经查过哪些词」摘要（hint）一起删。**理由不是它不准，而是它错位**：
    代码先扫一遍、再把「这些词查过了」写进提示词，等于用一份人写的规则框住
    模型该查什么；代码扫漏的词，模型看到「已查过」就不会再补——而它恰恰是
    唯一能补上「绫华 → 神里绫华」这类盲区的一层。

    现在只剩一步：完整原话进 → 资料出（≤2000 字）。查什么、查几个、要不要
    联网，全由模型自己判断。

    失败/查不到返回 ""，调用方按「没有资料」继续走原来的路——搜索是增强，
    不是主链路，它挂了不该让生图也挂。
    """
    if not SEARCH_ENABLED:
        return ""
    text = (text or "").strip()
    if not text:
        return ""

    try:
        from app.features.chat import search_agent
        out = search_agent.search(text) or ""
    except Exception:
        log.exception("[direct] 前置搜索失败，按无资料继续")
        return ""

    out = out.strip()
    if len(out) > DOC_MAX_CHARS:
        out = out[:DOC_MAX_CHARS].rstrip() + "…"
    return out


# 「点名渠道最高优先级」的兜底话术（2026-10-16 用户拍板）。仅用于「模型已经
# 吐了漫画契约、但用户原话里点了渠道」这一种冲突，追加在**同一条内容**末尾
# 重问一次——同一份前缀，prompt cache 基本全命中，实测 0.1~0.3 秒。
# `%s` 出现两次：渠道 id（说给模型听的那一个）。
_COMIC_VETO_NOTE = (
    "\n\n【更正，以本条为准】不要用 generate_comic：用户已经点名了渠道 **%s**，"
    "点名渠道优先级最高，本轮就按这个渠道画**一张**（就算他嘴上说要好几张）。"
    "只输出 {{\"tool\": \"generate_image\", \"prompt\": \"英文提示词\", "
    "\"skill\": \"%s\"}}。\n")


def _retry_without_comic(content, named):
    """点名渠道时重问一次，只要单图 prompt。仍要漫画 / 拿不到 JSON → None。"""
    try:
        data = _ask(content + _COMIC_VETO_NOTE % (named, named))
    except Exception:
        log.exception("[direct] 重问（去漫画）失败")
        return None
    if not data or (data.get("tool") or "").strip() == "generate_comic":
        return None
    return data


# 用户没点名漫画、模型却吐了漫画契约 → 同一份内容末尾补一句重问一次
# （前缀相同，prompt cache 全命中，实测 0.1~0.3 秒）。
# 2026-12-04 用户拍板：「没指明 silver 漫画 / anima 多图 就别调漫画渠道」。
_COMIC_NOT_ASKED_NOTE = (
    "\n\n【更正，以本条为准】本轮用户**没有**要求漫画，也没说要好几张，"
    "不要用 generate_comic。就按他描述的那个画面出一张："
    "只输出 {{\"tool\": \"generate_image\", \"prompt\": \"英文提示词\"}}。\n")


def _retry_comic_not_asked(content):
    """原话没要漫画却吐了 comic → 重问一次只要单图。仍要漫画 / 没 JSON → None。"""
    try:
        data = _ask(content + _COMIC_NOT_ASKED_NOTE)
    except Exception:
        log.exception("[direct] 重问（原话没要漫画）失败")
        return None
    if not data or (data.get("tool") or "").strip() == "generate_comic":
        return None
    return data


# 点名渠道却只回了话 → 重问一次用。2026-10-17 现场：私聊「moss渠道 + 一大段
# JSON 提示词」，模型判成「贴资料给我看」，回了一句「收到，按你给的分镜描述
# 直接出图——不过画面裁切到喉部…」，**图一张没出**。同一句话在群里 21:05 /
# 21:11 都正常出图，说明不是渠道识别问题、是模型这一轮的意图判断摇摆。
# 用户口径：「都说了 moss 渠道和提示词了，直接生图即可了呀」。
_REPLY_VETO_NOTE = (
    "\n\n【更正，以本条为准】用户**点名了渠道 %s**，并且给了正文——这是下单，"
    "不是聊天。正文哪怕是一段 JSON / 元数据 / 英文串，也只是你写提示词的素材："
    "照它把画面转译成英文 prompt，直接输出 "
    "{{\"tool\": \"generate_image\", \"prompt\": \"英文提示词\", \"skill\": \"%s\"}}。"
    "**不许只回 reply、不许反问「要不要画」**。"
    "只有原话确实是在提问（「这个渠道怎么样」「能画什么」）才允许 reply。\n")


def _retry_force_prompt(content, named):
    """点名渠道却只回了话 → 重问一次，逼它出 prompt。

    仍坚持 reply（真在闲聊 / 真缺素材）返回 None，调用方按原话回。
    """
    try:
        data = _ask(content + _REPLY_VETO_NOTE % (named, named))
    except Exception:
        log.exception("[direct] 重问（要点名渠道出图）失败")
        return None
    if not data or not (data.get("prompt") or "").strip():
        return None
    return data


def _role_key_ok(skill, key):
    """`character` 只在**真会挂角色 LoRA 的渠道**上才留着（2026-11-06）。

    契约里已经写明「用户点 krea2 / qwen / moss / nai 就留空」，但模型偶尔照填
    （实测 `krea2 坎特蕾拉` 仍给了 cantarella）。下游 `char_loras` 按白名单
    会拦、图是对的，可这个字段一路带到日志里就是噪音。这里补一道代码侧闸：
    渠道不在角色库白名单 → 直接清空，不依赖模型自觉。
    """
    if not key:
        return ""
    from app.features.image import char_loras
    return key if skill in char_loras.CHAR_LORA_SKILLS else ""


def _translate(text, history, skill=None, weighted=False, no_default=False,
               doc=None, provider=None, model=None, strict=False, anchor=None,
               anchor_skill="", anchor_seed=""):
    """给本轮转译套上 agent 的模型选择，再跑正文。

    正文 `_translate_body` 保持原签名和 `_ask(content)` 单参调用形态，
    老的 fake_ask / 直接调用用例不会因为多一个关键字参数而失败。

    `anchor`（2026-11-27）：卡片上「引用」交上来的**那张图当初的提示词**。
    有它就当【上一张】喂给模板（比内存/账本更可信——用户明确指的是这张），
    模型在它上面改词、纯文生图重跑。

    `anchor_skill`（2026-12-01）：被引用那张**当时的渠道**（账本可查）。
    只当事实写给模型看，不当硬闸门——用户没点名渠道时它会看见
    「这张当时用的是 X，建议沿用」，换不换仍由模型判。
    """
    with _llm_scope(provider, model, strict):
        return _translate_body(text, history, skill=skill, weighted=weighted,
                               no_default=no_default, doc=doc, anchor=anchor,
                               anchor_skill=anchor_skill,
                               anchor_seed=anchor_seed)


def _translate_body(text, history, skill=None, weighted=False, no_default=False,
                    doc=None, anchor=None, anchor_skill="", anchor_seed=""):
    """一次 LLM 调用 → 生图任务，或一句聊天回复。**所有提示词都由它产出**。

    2026-10-05 晚用户拍板重做：**只有一条模板 `_MASTER_TEMPLATE`**（人设 +
    工具列表 + 最近对话 + 用户原话），不按渠道分模板、不按轮拼渠道规则。
    2026-11-18 追加：Qwen / Krea2 写法常驻固定块（`_CHANNEL_RULES`），
    仍是一条模板，只是把「按渠道取用」的说明一起写进公共前缀吃缓存。
    用户原话：「AI 本身就能胜任整个工作，我一直想通过硬编码指令去操控 AI，
    这本身就是错的。」

    返回值四态：
      - {"skill":…, "prompt":…}  → 要画**一张**，调用方入队。**没点名渠道时
                                   也是这一态**（2026-10-17 起默认 = silver）
      - {"comic":…}              → 要画**一批**（漫画 / 多图），调用方走
                                   `_enqueue_comic`。只有模型自己判出「用户要
                                   漫画 / 多图 / N 张」才会出现
                                   ⚠️ **点名了渠道（`skill` 入参非空）就没有这一态**
                                   ——点名渠道最高优先级，模型吐 comic 也会被
                                   按点名的渠道拉回单图（见下面 comic 契约那段）
      - {"reply": "…"}           → 模型判断这轮不用动手，直接把这句发出去
      - None                     → 调用没成功 / 没拿到有效内容，调用方兜底

    参数：
      skill        代码从用户原话里认出的渠道词，作为 chan_hint 明写给模型，
                   同时兜底（模型没给或给了个不存在的渠道时用它）。传 None
                   表示「没认出渠道词」，完全交给模型判。多个渠道词时，这里是
                   **从左到右第一个命中的那个**（2026-10-07 用户拍板）。
      weighted     保留形参：成品串（`::` 权号）现在与普通请求共用同一条模板，
                   权号规则写在模板的「提示词怎么写」段里。**不再影响模板选择。**
      no_default   True → 模型既没判出渠道、代码也没认出来时返回 None
                   （调用方回问），**不静默落默认档**烧一张错风味的图。
                   ⚠️ 只有成品串那条路传 True；普通轮次两边都判不出 = 走默认
                   渠道 silver 单图（见末尾那段）。
    """
    named = (skill or "").strip()
    # 搜索资料由调用方（`decide`）统一算好传进来——**一次请求只搜一次**，
    # 所有分支共用。没传就是空串，模板里那一格为空，照老路走。
    doc = doc or ""
    if named:
        # 点名渠道 = **最高优先级**（2026-10-16 用户拍板，原话：「用户明确点名
        # 渠道，必须使用该渠道去跑，出现冲突的时候，比如点名 nffa，然后又点
        # 多图，nffa 没有多图，我们默认以最开始的渠道来进行生图，点名渠道必须
        # 是最高优先级的」）。所以这里把话说死，别让它吐漫画契约；代码侧另有
        # 一道兜底（见下面 comic 契约那段）。
        hint = ("\n本轮开头点名了渠道：%s，就用它，优先级最高——按它画一张，"
                "不用 generate_comic（嘴上说要好几张也一样）。\n"
                "打了渠道名就等于下单：正文哪怕只是一段 JSON / 元数据 / 英文串 / "
                "分镜表，那也是他给的提示词素材，照它转译成 prompt 直接出图"
                "（他在问渠道本身则除外）。\n" % named)
    else:
        hint = ""
    # sty 族点名提示（2026-12-04）：只在原话真的出现某个 sty id / 中文名时拼，
    # 没点名就一个字不加（预算余量只有 175 字，见 `_style_channels` 注释）。
    # 放在 named 分支之后：`named` 是代码还没拆的那条老路，两边同时有也不冲突。
    hint += _style_channel_hint(text)
    # 群聊只出单图（2026-10-30 用户拍板）：模板那条 generate_comic 的路在群里
    # 其实走不通——`generate_comic` 自己开头就有一道「群聊禁 silver 漫画」的硬
    # 闸（2026-10-20 用户要求，防刷屏）。但模板正文还在教模型「要好几张只有这
    # 一条路」，于是群里读到「画 5 张」时它会先答应、再撞闸、再改口道歉。所以
    # 把「本轮是不是群聊」明写在 hint 里，让它开口前就落到单图。
    # 判据走 qq_api 的线程本地绑定（本函数恒在会话线程里跑）；网页端/测试没有
    # 绑定时 current_context() 返回 (None, None)，in_group=False，行为不变。
    if qq_api.current_context()[0] == "group":
        hint += ("\n本轮在**群聊**：不管用户要几张，只出一张。用 generate_image "
                 "画最能代表他那句需求的一张，不要 generate_comic、不要承诺「N 张」；"
                 "回话时顺口提一句「群里一次只能一张，要一组图私聊我」。\n")
    # 角色库候选块（2026-11-06 用户拍板）：检索在本地做、不花 token，结果只是
    # **参考资料**——用不用由大大怪自己定，中间那层「角色库 AI 判定」已经删掉。
    # 没有候选、或检索炸了，整块为空，模板回到原样。
    try:
        from app.features.image import char_loras as _cl
        from app.features.image import lora_lib
        # 点名的渠道压根没有角色库（krea2 / qwen / moss / nai 这些）→ 整块不拼，
        # 省 token、也免得模型照着候选块去填一个用不上的 character。
        # 没点名（named 空）时仍照拼：模型可能自己判进 anima 系，给了它就能选。
        if named and named not in _cl.CHAR_LORA_SKILLS:
            role_block = ""
        else:
            role_block = lora_lib.preview_block(text)
    except Exception:                                  # noqa: BLE001
        log.warning("[direct] 角色库检索异常，候选块留空", exc_info=True)
        role_block = ""
    # 2026-11-18：上一张的事实单独给【上一张】，最近对话只留 5 条用户消息。
    # 内存没有就查账本（跨重启兜底）；取不到写「（无）」。
    prev = None
    if anchor:
        # 引用卡片（2026-11-27 用户拍板：「引用的其实是那一个提示词」）：
        # 用户点引用时前端交上来的原词，直接当【上一张】——它比内存 / 账本
        # 里那条更可信，用户明确指的就是这张。模型在它上面改新需求、纯文生图
        # 重跑，整条路不垫图。
        prev = {"skill": (named or anchor_skill or ""), "prompt": anchor}
        if _seed_ok(anchor_seed):
            prev["seed"] = anchor_seed
        # 2026-12-07 撤掉 12-06 的渠道硬口径：上一张的渠道只作事实旁证，
        # 模型按这轮需求判，不强制沿用；代码侧也不再锁回原渠道。
        if anchor_skill and not named:
            hint += ("\n用户引用的是他自己之前画的那张，当时用的渠道是 %s，"
                     "仅供参考；这轮渠道按需求判，不强制沿用。\n" % anchor_skill)
    else:
        try:
            prev = _last_job(qq_api.current_session_key())
        except Exception:                              # noqa: BLE001
            log.warning("[direct] 取上一张任务失败，按无处理", exc_info=True)
            prev = None
    content = _MASTER_TEMPLATE.format(
        recent=_recent_lines(history) or "（无）",
        last_job=_last_job_line(prev, 1000 if anchor else 200),
        text=text,
        search=(_SEARCH_HEADER.format(doc=doc) if doc else ""),
        role_block=role_block,
        chan_hint=hint)
    data = _ask(content)
    if not data:
        return None
    # ── 漫画（2026-10-08）：第三种形态 ───────────────────────────────
    # QQ 的 @ 轮不跑主 Agent 循环（见 `qq_bot` 的调度注释），`generate_comic`
    # 那个工具在 QQ 里调不到，漫画只能从这条 JSON 契约进来。
    # brief 是**中文剧情**，不套下面「prompt 必须英文 + 渠道白名单」那套校验：
    # 渠道由 `_comic_style` 从原话判定（silver / anima），格数由
    # `comic_story.clamp_panels` 按渠道取默认，都不需要在这儿再判一遍。
    # 模型若多吐一个 `skill`（模板里已经没有它了，但习惯难改）**直接丢掉**。
    if (data.get("tool") or "").strip() == "generate_comic" and not _comic_requested(text):
        # ── 漫画硬白名单（2026-12-04 用户拍板）──────────────────────────
        # 原话里没有显式的漫画词（也没有点名 anima多图 / silver漫画）→ 一律
        # 不出漫画。先补一句重问（便宜）；重问还坚持漫画，就拿它的 brief 当
        # 提示词出**一张**——宁可提示词差点，也别白跑十格让人等一分多钟。
        again = _retry_comic_not_asked(content)
        if again:
            log.info("[direct] 模型原判漫画，原话没要漫画 → 改出一张")
            data = again
        else:
            brief = (data.get("brief") or data.get("prompt") or "").strip()
            log.warning("[direct] 重问后仍要漫画，原话没要 → 按单张出（brief 当提示词）")
            return {"skill": named, "prompt": brief} if brief else None
    if (data.get("tool") or "").strip() == "generate_comic":
        if named:
            # ── 点名渠道最高优先级（2026-10-16 用户拍板）──────────────────
            # comic 契约原先排在「渠道优先级」那行**之前**，而且是无条件接受，
            # 所以模型改判成漫画时点名的渠道会被整个丢掉。实录（私聊
            # 2509355624 22:02，原话「krea2 鬼针草，横屏，和泉纱雾」）：
            # 代码明明认出了 krea2-guizhencao 并写进 chan_hint，模型照抄上一轮
            # 「[直达漫画] 20 格：和泉纱雾…」的格式吐了 comic → 出 silver 漫画
            # 10 格。用户拍板：点名渠道必须最高优先级。
            # 补一次调用把话说死（带 cache，约 0.2 秒）；仍要漫画就退回用它给的
            # brief 出一张——宁可提示词差点，也不能把点名的渠道丢掉。
            again = _retry_without_comic(content, named)
            if again:
                log.info("[direct] 模型原判漫画，点名渠道 %s 优先 → 改出一张",
                         named)
                data = again
            else:
                brief = (data.get("brief") or data.get("prompt") or "").strip()
                log.warning("[direct] 重问后仍要漫画，按点名渠道 %s 出一张"
                            "（brief 当提示词）", named)
                return {"skill": named, "prompt": brief} if brief else None
        else:
            brief = (data.get("brief") or data.get("prompt") or "").strip()
            if not brief:
                return None
            return {"comic": {"brief": brief,
                              "panels": data.get("panels")}}
    # 角色库 key（2026-11-06）：模型从候选块里自己挑的那一个，空串 = 不用。
    # 这里**只做形状裁剪**，不校验存在性——查库由 `char_loras.entry_by_key`
    # 负责，查不到就当没点名，不让一个瞎填的 key 拦掉整单。
    char_key = str(data.get("character") or "").strip()[:60]
    user_prompt = (data.get("prompt") or "").strip()
    reply = (data.get("reply") or "").strip()
    if not user_prompt and named and reply:
        # ── 点名渠道却只回了话 = 大概率是模型判错了（2026-10-17 现场）──────
        # 私聊「moss渠道 + 一大段 JSON 提示词」→ 模型回「收到，按你给的分镜
        # 描述直接出图…」，图一张没出。同一句话在群里 21:05 / 21:11 都正常，
        # 所以不是渠道识别问题。用户口径：「都说了 moss 渠道和提示词了，
        # 直接生图即可了呀」。重问一次把话说明白，**仍然回话就照它回话**
        # （真在问问题的那种不硬掰成出图）。
        again = _retry_force_prompt(content, named)
        if again:
            log.info("[direct] 模型原判回话，点名渠道 %s → 重问后出图：%.60s",
                     named, (again.get("prompt") or "")[:60])
            data = again
            user_prompt = (data.get("prompt") or "").strip()
            reply = (data.get("reply") or "").strip()
        else:
            log.warning("[direct] 点名渠道 %s 仍只回话、没出图：%.80s",
                        named, reply)
    seed = data.get("seed")
    if _seed_ok(seed) and not _asks_seed(text, seed):
        log.info("[direct] 原话没点名种子，忽略模型自填 seed=%s", seed)
        seed = None
    if not user_prompt:
        # 模型选择不动手（聊天 / 问答 / 只要提示词）→ 把话原样带出去。
        if not reply:
            return None
        # 回话轮以前一点日志都不留，出问题时没法查「它为什么没画」
        # （2026-10-17 就是靠猜）。这里留一行，带点名渠道和回复开头。
        log.info("[direct] 模型判回话（点名 %s）：%.60s", named or "无", reply)
        # 聊天回复也落史暂存：qq_bot 送出后 pop 出来写进 history，下一轮的
        # 最近对话里才有 AI 说过的话（生图轮走 [直达生图] 那条路，不经这里）。
        try:
            _QA_LAST[qq_api.current_session_key()] = (text, reply)
        except Exception:
            log.exception("[direct] 聊天回复落史暂存失败")
        return {"reply": reply}
    # 渠道优先级：**代码点名的（skill 入参）> 模型判的**。用户开头写了 nai
    # 就要 nai，模型不许在这一步复议顶掉（2026-10-05 私聊事故的另一半——
    # 以前是 `模型值 or 代码值`，等于把点名的渠道交给模型重新裁决）。
    judged = (data.get("skill") or "").strip()
    judged_raw = judged  # 归一化前留档：回落默认时落进日志，便于看模型到底填了啥
    # 模型有时填的是**命令词**而不是渠道 id（模板里写着「sd = image_gen_v1」，
    # 它就直接填 `sd`），而白名单里只有 id → 会静默降级成默认档。
    # 2026-10-08 实录：用户要 10 张漫画，模型填 skill="sd"，回落 silver。
    if judged:
        judged = _fixed_chan(judged, text)
    # 2026-12-07 撤掉 12-06 的「引用自家图无条件硬沿用原渠道」：模型填的合法
    # 渠道就采信，不再锁回上一单渠道；只有它填的不在白名单才往下回落默认。
    out_skill = named or judged
    if out_skill in _allowed_skills():
        out = {"skill": out_skill, "prompt": user_prompt,
               "character": _role_key_ok(out_skill, char_key)}
        if _seed_ok(seed):
            out["seed"] = seed
        return out
    allowed = _allowed_skills()
    fallback = (named if named in allowed else
                judged if judged in allowed else "")
    if fallback:
        log.warning("[direct] 未知渠道（点名 %r / 模型归一 %r / 原始 %r），改用 %s",
                    named, judged, judged_raw, fallback)
        out = {"skill": fallback, "prompt": user_prompt,
               "character": _role_key_ok(fallback, char_key)}
        if _seed_ok(seed):
            out["seed"] = seed
        return out
    if no_default:
        # 成品串：判不出就回问，绝不静默换默认档烧一张错风味的图。
        return None
    # ── 谁也没点名渠道 → 默认出图方式 = silver 单图（2026-10-17 用户拍板）──
    # 用户原话：「帮我把 silver 作为默认渠道吧，现在这个 anima多图效果太差了」。
    # 这是把 2026-10-16「默认 = anima多图 3 张」的口径**翻回来**：anima 那条
    # 批量工作流要多喂一段剧本、画质也不稳，用户实测后否掉了。
    #
    # anima多图 **没下架**：原话点名「anima多图」仍走 `_ANIMA_MULTI_RE` 专路，
    # 只是不再是「什么都没说」时的落点。
    #
    # 这里只把 skill 顶成 `_FALLBACK_SKILL`（silver），提示词用模型刚写好的
    # 那份英文 tag——不走 comic 契约，就是**一张**普通单图。
    if named:
        # 点名了、但那个 skill 目录不存在（改名 / 忘了带走 skills / 进程没重启
        # 而目录已经被换掉）。**绝不能跟「没点名」共用一条日志**：2026-10-18
        # 00:36 用户写「moss4 渠道」拿到的正是「没点名渠道，走默认 silver」，
        # 害得排查方向跑偏到分辨率上——真相是进程还是 00:20 启动的旧代码，
        # 而 00:28 目录已把 `moss4` 改成 `moss`，旧 id 自然查不到。
        log.warning("[direct] 点名的渠道 %r 不存在（skills 里没有；查目录名 /"
                    " 是否重启过），退回默认 %s：%r",
                    named, _FALLBACK_SKILL, text[:50])
    else:
        log.info("[direct] 没点名渠道，走默认渠道 %s（模型填的 skill=%r）：%r",
                 _FALLBACK_SKILL, judged_raw, text[:50])
    out = {"skill": _FALLBACK_SKILL, "prompt": user_prompt,
           "character": _role_key_ok(_FALLBACK_SKILL, char_key)}
    if _seed_ok(seed):
        out["seed"] = seed
    return out


def _recall_tags(data_urls, numbered=True):
    """引用图 → 英文提示词反推（「反推返回」「反推后生成」共用）。

    输出形态是**英文混合式**（标签打底 + 短语补空间关系），不再是纯 tag 串——
    纯 tag 表达不了「哪一侧、什么材质」，而本机 88% 的渠道是吃得下句子的
    Qwen 系编码器。详见 `_TAGS_PROMPT` 上方注释。

    走 .env 的识图配置（VISION_PROVIDER/VISION_MODEL，2026-10-05 起是
    火山 doubao-seed-2.1-turbo；此前钉死 DeepSeek 官方）。识图调用本来
    就不过降级链，不指定 provider = 跟着配置走。最多看 3 张，全部失败
    返回 ""。

    numbered=True（回给用户看）多图带「（第 N 张）」前缀；False（结果
    直接当生成提示词入队）多图用「, 」拼接——中文前缀进提示词是污染。
    """
    from app.integrations.vision import describe
    urls = (data_urls or [])[:3]
    outs = []
    for i, data_url in enumerate(urls, 1):
        try:
            text = (describe(data_url, prompt=_TAGS_PROMPT) or "").strip()
        except Exception:
            log.exception("[direct] 引用图反推失败（第 %d 张）", i)
            continue
        if not text:
            continue
        outs.append("（第 %d 张）%s" % (i, text)
                    if numbered and len(urls) > 1 else text)
    return ", ".join(outs) if not numbered else "\n\n".join(outs)


# 图 + 需求**一次**出词（2026-11-27 用户拍板，工作台专用）。
#
# 用户原话：「一个识图模型，它本身就能够拿到图片和用户的需求，然后去跑图」。
# 所以工作台上传图 / 画同款不再「先 `_recall_tags` 反推、再 `_translate` 转译」
# ——那是两次模型调用，而且第二步的模型根本没看过图，只拿到一段中文。
#
# 这里把 `_TAGS_PROMPT`（反推那套写法规则）和用户要求拼成**一条**指令，图跟着
# prompt 一起进多模态模型：一次调用，模型边看边按需求改，直接吐能进工作流的
# 英文提示词。跑图台那条两次调用的老路没动（用户 2026-11-27：「先不用修」）。
_IMAGE_REQUEST_PROMPT = (
    _TAGS_PROMPT
    + "\n\n这一张不只是照搬：用户对画面提了要求，按他的要求改对应的部分，"
      "他没提到的照原图写。\n"
      "用户的要求：%s\n"
      "只输出那一行英文提示词，不要解释、不要中文、不要分点。"
)


def _tags_with_request(images, request=""):
    """图 + 用户需求 → **一次视觉调用** 产出出图提示词。

    多图时每张各调一次（视觉接口一次只能带一张），英文逗号拼起来；工作台
    一次最多 3 张、正常就 1 张，也就是一次调用。

    失败返回 ``""``：调用方按「没读出来」提示重发。不静默退回纯文生图——
    用户明确传了图却按文字画，比直接说读不出来更让人困惑。
    """
    from app.integrations.vision import describe
    urls = [u for u in (images or []) if u][:3]
    if not urls:
        return ""
    req = (request or "").strip() or "（没有额外要求，照这张画）"
    prompt = _IMAGE_REQUEST_PROMPT % req
    outs = []
    for i, url in enumerate(urls, 1):
        try:
            text = (describe(url, prompt=prompt) or "").strip()
        except Exception:                              # noqa: BLE001
            log.exception("[direct] 图+需求一次转译失败（第 %d 张）", i)
            continue
        if text:
            outs.append(text)
    return ", ".join(outs)


# 上游拒答时给用户的话（2026-10-07）：绝不能把「The request was rejected…」
# 那种英文报错当反推结果发出去（实测一天 7 次，群 3 私聊 4）。
_REVERSE_REFUSED_TEXT = "这张图我读不出来（内容没过审核），换一张再试。"


def _reverse_text(tags):
    """反推结果拼成回复；空 tags / 上游拒答 都给兜底提示。

    ⚠️ 拒答判据放在这**唯一出口**：反推有三条路（`_REVERSE_RE` 硬触发、
    改图兜底的 `_is_english_tags`、JSON 里的 `reverse` 字段），它们全都汇到
    这里，所以在这拦一道就全覆盖了。背景见 vision.looks_like_refusal 上方。
    """
    tags = (tags or "").strip()
    if not tags:
        return "没认出这张图，重发一次试试。"
    from app.integrations import vision
    if vision.looks_like_refusal(tags):
        return _REVERSE_REFUSED_TEXT
    return _REVERSE_HEADER + "\n" + tags


# 「提取提示词」直通（2026-10-07 用户拍板，收窄到**这 5 个字**）：命中 →
# 引用/正文里带 HT 编号时，直接把这张图当初真实用的提示词发回去，零 LLM、
# 比让 AI 现推准。这是**唯一保留**的硬编码话术，因为它落在自家账本上、足够确定。
#
# 用户原话：「我就只需要这一句话就行了…提取提示词…它只需要这 5 个字，其他的
# 全部给我删掉，其他的全部都给我跑 AI」「你永远无法揣测用户意图…交给大模型，
# 至少能覆盖 99%」。所以原先那条 `_PROMPT_ASK_RE`（动词 + 提示词/词条…）
# 已删：用户说「我要这个图片的提示词」「这个提示词是什么」这类，正则永远盖
# 不全，一律交给 AI（工具 `recall_image` 与模板已覆盖）。
# 只认裸的「提取提示词」（可带标点/空格）。账本没中（引用的不是自家图）就
# 不劫这轮，照旧走下面的流程。
_PROMPT_BARE_RE = re.compile(
    r"^\s*提取提示词\s*[。.!！~～？?]*\s*$")

# ── 「只要提示词、不要出图」总闸（2026-12-04 用户报的 bug）────────────
#
# 现网实录：用户连着说「反推提示词 / 反馈提示词 / 给我提示词 / 提示词是什么」，
# 大大怪**直接下了一单图**。根因有三条：
#   ① 老闸门 `_PROMPT_BARE_RE` 只认**裸的**那 5 个字，带前后缀就不中；
#   ② `_REVERSE_RE` 要求 `data_urls` 非空才生效，没带图/图没解析出来就漏；
#   ③ 模板第 7 条只写了「`source_image` 留空」，没说「别返回 prompt 字段」，
#      模型理解成「不垫图，但照样出这一张」。
# 用户原话：「他现在很倾向于去出图，但有时候用户其实只是要提示词而已」。
#
# 判据取**保守**的一侧：整句必须提到「提示词/词条」，且**不含任何出图动作**，
# 才认定「要词不要画」。带了「画 / 生成 / 出图 / 重绘」的一律交 AI（那是真下单，
# 拦错了代价比漏拦大）。「改提示词 / 优化提示词 / 评价」也不拦，那不是要词。
_PROMPT_NOUN_RE = re.compile(r"(提示词|提示語|提示语|词条|詞條)")
_PROMPT_ASK_VERB_RE = re.compile(
    r"(反推|反导|反導|反馈|反饋|提取|给我|发我|我要|要一下|要下|来一份|"
    r"是什么|是多少|怎么写的|用的什么|用的啥|哪来的|看一下|看下|瞧瞧)")
# 只要出现这些，就是**真要画**：整句交回 AI，不做硬拦。
_DRAW_ACTION_RE = re.compile(
    r"(生成|出图|出一张|来一张|做一张|画一张|画个|画一个|跑一张|"
    r"重画|重绘|改图|改画|垫图|修图|直接画|直接出|照着画)")
# 「改词 / 评词」不是「要词」，也交 AI。
_PROMPT_EDIT_RE = re.compile(
    r"(改|优化|润色|翻译|扩写|缩短|精简|评价|怎么样|好不好|能用|能用来|对不对)")
_PROMPT_BARE_ONLY_RE = re.compile(
    r"^\s*(?:这[张幅]?图?的?\s*)?(?:提示词|提示語|提示语|词条|詞條)"
    r"\s*[。.!！~～？?]*\s*$")


def _asks_prompt_only(text):
    """这句是不是「只要提示词、别出图」。（2026-12-04）

    命中后由 `decide` 走「账本 → 识图反推 → 要图」三段，**任何一段都不入队**。
    """
    t = (text or "").strip()
    if not t or len(t) > 30:
        return False
    if not _PROMPT_NOUN_RE.search(t):
        return False
    if _DRAW_ACTION_RE.search(t) or _PROMPT_EDIT_RE.search(t):
        return False
    return bool(_PROMPT_ASK_VERB_RE.search(t) or _PROMPT_BARE_ONLY_RE.match(t))


# 要词但一张图都没有时的回话（2026-12-04）：说清「没画」，别让对方以为跑过了。
_NEED_IMAGE_FOR_PROMPT = ("把那张图引用一下或者发上来，我给你反推提示词。"
                          "（这轮没有出图）")

# 「反推提示词」硬触发（2026-10-07 用户拍板，**零 AI 调用**）：原话
# 「我们可以设置指令，反推提示词，然后触发后调用反推提示词的模型」。
#
# 和 `_PROMPT_BARE_RE`（提取提示词 = 翻自家账本）是**两回事**：
#   - 提取提示词 → 账本里躺着这张图当时真跑的串，直接发，最准；
#   - 反推提示词 → 账本没有（引用的是别人的图）时，让**识图模型**用自己的
#     提示词（_TAGS_PROMPT）看图出英文 tag。
# 以前后者被塞进改图管道 `_revise` 的 JSON 模板（主人设），识图模型既要读图
# 又要挑渠道、吐 JSON，结果要么解析失败（「改图请求没解析出来」）、要么在
# 关键词轮被 `at_me=False` 静默丢掉（2026-10-07 群 1103174141 两条实录）。
# 现在明确命中就直出，不再过主人设。用户原话：「识图模型是要单独把提示词
# 跑出来的」「纯英文 tag，原样发」。
#
# 只认「反推」二字（可带「提示词/词条」，可带前后缀和标点）。前面允许一句
# 引导语（「识别图片，」「大大怪，」「帮我」），后面允许一句跟进指令
# （「然后生成」「看看」）——真实群里就是这么说的（2026-10-07 实录：
# 「识别图片，反推提示词」「大大怪，反推提示词，然后生成」）。
# **不动**裸的「识别图片」这类含糊说法——那交给 AI（否则「识别图片里写了
# 什么字」会被劫）。
_REVERSE_RE = re.compile(
    r"^\s*(?:[^，,。.!！~～？?\n]{0,12}[，,]\s*)?"
    r"(?:请|帮我|麻烦)?\s*"
    r"反推\s*(?:一?下\s*)?(?:这[些张张]图\s*的?\s*)?"
    r"(?:提示词|提示語|词条|詞條|tag|tags)?\s*"
    r"(?:[，,。.!！~～]?\s*(?:然后|再|接着)?\s*(?:生成|出图|画|看看))?"
    r"\s*[。.!！~～？?]*\s*$",
    re.I)

# 「反推 / 反导」闸门（2026-12-04 恢复，用户拍板）。
# 12-02 拆闸把 `_REVERSE_RE` 的调用点删了，常量留成死代码，反推全靠模型在
# JSON 里吐 `reverse`；结果同一天里「反推提示词」时好时坏——13:40 正常回了
# 合并转发，13:34「反导提示词」和 13:36「大大怪，反推提示词」都**直接下了
# 一单图**（image_log 有案）。用户原话：「我要的是反推提示词，结果他给我跑
# 图」「把之前那个闸门加回来吧」。
# 口径沿用 2026-10-07 那份（`_REVERSE_RE` 管整句），另补一条只认
# 「反导/反推 + 提示词」的说法，因为群里真实出现过「阿梦：反导提示词」这种
# 带昵称前缀的句式，整句锚定按不住。两条都窄到必须有「反推/反导」这个词；
# 「反推的不对」「这画的是什么」不拦（交给 AI）。
_REVERSE_ALIAS_RE = re.compile(
    r"反\s*(?:推|导|導)\s*(?:一?下\s*)?(?:这[些张张]\s*图?的?\s*)?(?:的\s*)?"
    r"(?:提示词|提示語|词条|詞條|tag|tags)", re.I)


def _ledger_hit(source):
    """引用正文/原话里的 HT 编号 → 账本 (提示词, 渠道, 种子)。没中返回 ("", "", "")。

    账本是本机器人每次生图落下的账：编号对应当时**真实用掉**的提示词，
    比看图现推准。引用别人的图查不到，返回空。seed 是那张图生下来用的
    种子（空串 = 没记录），供「换档复刻」用。
    """
    try:
        tags = image_log.find_tags(source or "")
    except Exception:
        log.exception("[direct] 账本查询失败")
        return "", "", ""
    if not tags:
        return "", "", ""
    row = image_log.lookup(tags[0]) or {}
    return ((row.get("prompt") or "").strip(),
            (row.get("skill") or "").strip(),
            str(row.get("seed") or "").strip())


def _is_own_receipt(quoted):
    """引用正文是不是本机器人的生图回执壳（编号 / 回执噪声词，或账本命中）。

    只用来拦「纯回执、无新需求」的轮次：这种轮次等同只发一张图，不该触发 AI。
    """
    if _NOISE_QUOTE_RE.search(quoted or ""):
        return True
    return bool(_ledger_hit(quoted)[0])


# 认 seed 的本机渠道前缀（与 generate_image 工具描述里那句清单同源）：
# NAI 不认 seed（传了直接报错），所以换档复刻只往这些渠道带种子。
# ⚠️ `krea2` 这条是**前缀**匹配，`krea2-yoneyama` 等 5 条靠它覆盖
# （2026-10-08 krea2 系拆 5 条后没改这里，改的是注释）。
_LOCAL_SEED_SKILL_RE = re.compile(r"^(anima_|hd_|qwen_image_v1|qwen30|image_gen_v1|krea2|nffa|cunny|miao|moss)")

# 身份词：从原提示词里认「角色身份」用的标签（2026-12-06）。
# 只认**不带衣服/动作**的那几类——发色发型、瞳色、耳/角、发饰、光环、角色名，
# 正是用户抱怨「角色变成别人」时先丢的一批。衣服/姿势/场景由模型按需求改，
# 这里刻意不管，免得把用户要改的地方又填回去。
_IDENTITY_TOKEN_RE = re.compile(
    r"\b(hair|eyes|ears|ear|horns?|halo|ahoge|braids?|ponytail|bangs|sidelocks|"
    r"hair ornament|hair clips?|hair flower|hairband)\b")
# 用户这轮**点名要改身份**时整段回填要跳过（「换成银发」「换个瞳色」这类）。
# 2026-12-07 补「换成 / 改成 / 变成」：「换成至冬女皇吧」这类换角色说法原来
# 一个关键词都不命中，旧角色名 + 旧发色被原样贴回，和新角色叠在一条词里
# （1294417693 实录）。
_IDENTITY_SKIP_RE = re.compile(
    r"发|毛|瞳|眼|色|染|马|辫|刘海|换成|改成|变成|换个人|换个角色|换角色|"
    r"换人|角色换|角色是|另一个人")


def _ident_slot(tok):
    """身份标签归到哪个「槽」（eyes / hair / ears / …）；认不出返回 ""。

    归槽是为了**替换而不是叠加**：新词里已经有 `light green hair` 时，不能
    再补一条 `purple hair` 上去（两条发色同时存在，模型只会更乱），得用原词
    的那条把它换掉。`hair between eyes` 这类算发型、不算瞳色，单独排除。
    """
    t = (tok or "").strip().lower()
    if not t:
        return ""
    if t.endswith("eyes") and "hair between" not in t:
        return "eyes"
    if t.endswith("hair") and "pubic" not in t and "armpit" not in t:
        return "hair"
    for tail, slot in (("ears", "ears"), ("ear", "ears"),
                       ("horns", "horns"), ("horn", "horns"),
                       ("halo", "halo"), ("ahoge", "ahoge"),
                       ("ponytail", "ponytail"), ("braid", "braid"),
                       ("braids", "braid"), ("bangs", "bangs"),
                       ("twintails", "twintails"), ("twintail", "twintails"),
                       ("sidelocks", "sidelocks")):
        if t.endswith(tail):
            return slot
    if "hair ornament" in t or "hair clip" in t or "hair flower" in t:
        return "hair-ornament"
    return ""


def _keep_identity(anchor, new, text):
    """把原提示词里的**角色身份词**补回新 prompt；返回 (新 prompt, 改动了哪些)。

    2026-12-06 加的第二道保险。模板已改成契约式，但出词用的是快模型，实测
    仍会漏掉角色名/发色/瞳色（劉小冉 13:49 那轮：浴室、湿身、姿势都逐字
    继承，只有身份被换成别人）。这里在入队前做一次纯文本比对：

    - 角色名（`lauma (genshin impact)`）缺了就补；
    - 发色/发型、瞳色这类**同槽**的，新词里有别的值就用原词换掉；
    - 耳/角/光环/发饰缺了就补。

    用户这轮点名要改身份（含「发 / 瞳 / 换角色」等字眼）时整段跳过，不动手。
    """
    if not anchor or not new:
        return new, []
    if _IDENTITY_SKIP_RE.search(text or ""):
        return new, []
    parts = [p.strip() for p in re.split(r",\s*", new) if p.strip()]
    new_slots = {}
    for i, p in enumerate(parts):
        s = _ident_slot(p)
        if s and s not in new_slots:
            new_slots[s] = i
    # 原词的身份标签按槽归组（一个槽可能有多条：`long hair` + `purple hair`）
    anchor_slots = {}
    for tok in (p.strip() for p in re.split(r",\s*", anchor.lower())):
        if not tok:
            continue
        s = _ident_slot(tok)
        if s:
            anchor_slots.setdefault(s, []).append(tok)
    filled = []
    for slot, toks in anchor_slots.items():
        want = ", ".join(toks)
        if slot in ("eyes", "hair") and slot in new_slots:
            # 同槽被改成了别的值（瞳色/发色漂移）→ 原地换回原词，不叠加
            i = new_slots[slot]
            if parts[i].strip().lower() not in toks:
                filled.append("%s→%s" % (parts[i].strip(), want))
                parts[i] = want
            continue
        if slot in new_slots:
            continue
        parts.append(want)
        filled.append(want)
    # 发型形状也属于身份：原词里没有 `ponytail / braid / bangs` 这些，新词却
    # 冒出来一条，会和刚换回来的长发打架（`long hair` + `short ponytail`）。
    # 只在原词确实写了发色/发型时才修剪，没写就不猜。
    if "hair" in anchor_slots:
        drop = {"ponytail", "braid", "bangs", "sidelocks", "ahoge", "twintails"}
        kept = [p for p in parts
                if not (_ident_slot(p) in drop and _ident_slot(p) not in anchor_slots)]
        if len(kept) != len(parts):
            filled.append("修剪发型冲突 %d 条" % (len(parts) - len(kept)))
            parts = kept
    # 角色名最后插到最前：放在替换之后，避免插入把上面的槽位号顶偏。
    # 双保险（2026-12-07）：新词里已经写了别的角色名（`Name (series)` 形式）
    # 就不再补旧角色名——否则两个角色叠在一条提示词里，画面看着还是旧角色
    # （1294417693「换成至冬女皇」轮：旧名 nicole demara 被回填，和新名
    # tsaritsa 叠加）。
    new_lower = ", ".join(parts).lower()
    new_has_name = bool(re.search(r"[a-z0-9'\-. ]+\([^)]+\)", new_lower))
    for m in re.finditer(r"([a-z0-9'\-. ]+\([^)]+\))", anchor.lower()):
        name = m.group(1).strip()
        if name and name not in new_lower:
            if new_has_name:
                continue
            parts.insert(0, name)
            filled.append(name)
    if not filled:
        return new, []
    return ", ".join(parts), filled


def _revise(text, data_urls, history, channel=None, at_me=False, doc=None,
            provider=None, model=None, strict=False, ratio=None):
    """改图管道：引用图 + 意见 → 一次调用 → 重跑。

    引用带图改图**一律真识图**（2026-10-05 用户拍板）：账本里存的是当时那句
    提示词，和画面实际内容可能已经对不上（背景改透明那次没看图，出图就不是
    用户要的）。账本提示词降级为「最可信旁证」写进 prompt，不再是唯一来源。

    垫不垫图（`source_image`）**由模型在这一次调用里判**：它输出 JSON 里带
    `source_image: 1` 才入队垫图，判据是模板里的【图生图】段（**明说「图生图 /
    照着画 / 复刻」才垫**；只提需求 = 改词重画）。代码不扫原话认机制词。
    ⚠️ 判错了也不会报错：渠道没有 i2i 骨架时 `generate_image` 会**丢掉
    source_image、按文生图重画**（2026-10-11），别在模板里教模型去等一句拒收。

    **渠道**：点名渠道 > 模型填的 > 账本原渠道 > 按垫不垫图走默认
    （垫图兜底 → `qwen_image_v1`，不垫图 → silver，2026-10-17 用户拍板）。
    默认按反推的词文生图（沿用账本原渠道），不垫图、不默认 Qwen（2026-12-05）。
    2026-10-06 曾禁止「因为要垫图就换渠道」，现在只放开**判不出渠道时**这一个
    落点——点名/模型填的渠道一律不动，那不是静默降档，是补默认值。

    **「再来一张 / 重跑一版」不再零调用直出**（2026-10-17 用户拍板「让 AI 自己
    去判断如何做」）：账本真词 + 会话最近一次生图（`{recent}`）当事实给模型，
    由它决定原样重跑还是改一处。代价是 +1 次 LLM。

    返回 None = 模型判定这轮不是修改请求（夸奖、闲聊、问别的）：@ 轮回反推
    文本、关键词轮静默，由本函数内部处理。
    """
    session_key = qq_api.current_session_key()
    quoted = (qq_api.current_quoted_text() or "").strip()
    # 2026-10-17 用户拍板：**删掉「再来一张」的关键词早退**（原先这里
    # `_AGAIN_RE` 命中 + 内存 `_LAST_JOB` 有值就零调用直出）。它有两个毛病：
    #   ① 抢在 AI 前面替用户决定「这是重跑、不是改」（用户原话：「让 AI 自己去
    #      判断如何做」，代码只该给事实、不该做决定）；
    #   ② `_LAST_JOB` 是进程内字典，bot 一重启就空 → 20:18:30 私聊「重跑一版」
    #      + 引用带 HT 编号的回执，明明账本查得到真词，却回了「没找到最近一次
    #      生图的记录」。现在这条路改由下面两件事承担：账本（`_ledger_hit`，
    #      重启不丢）+ 会话最近一次生图（当**事实**写进模板 `{recent}`），
    #      判「重跑还是改」的活交回模型。代价 = 多 1 次 LLM（+1~2 秒）。
    last = _last_job(session_key)
    anchor_prompt, anchor_skill, anchor_seed = _ledger_hit(quoted + " " + text)
    own = bool(anchor_prompt)        # 引用的**是不是自家图**（账本命中）
    anchor_used = own
    # 2026-12-06 用户拍板（怀远 1486431795 复现两单）：判据只有一条——
    # **被引用的那条消息是不是机器人自己发的**。引用用户自己的图时正文同样
    # 只剩「（图片）」，以前靠「私聊 + 占位」猜成自家回执，把上一单的词
    # 塞进来，模型就照上一单（吃汉堡）加词重跑。现在这个事实由 QQ 层按
    # 被引消息的 sender QQ 号判好传进来（`quoted_from_bot`），不再猜文本。
    # 另外本轮只要用户自己发了图（`own_images`），一律按他的图走——引用一条
    # 我的文字、另附一张他的图，也不能拿上一单顶。
    try:
        quoted_from_bot = bool(qq_api.current_quoted_from_bot())
        own_images = qq_api.current_own_images()
    except Exception:                              # noqa: BLE001
        quoted_from_bot, own_images = False, []
    if own:
        anchor_note = "是这张图当时的真实提示词（账本可查），作为改的起点"
        if anchor_skill:
            anchor_note += "；这张当时用的渠道是 %s，仅供参考，不强制沿用" % anchor_skill
        if _seed_ok(anchor_seed):
            anchor_note += "；原种子是 %s（用户说同种子 / 相同种子 / 原种子重跑时 seed 填它）" % anchor_seed
        recent = ""
    elif last and quoted_from_bot and not own_images:
        # 引用的确实是**我发的图**（sender 是机器人自己），但编号没抠回来
        # （正文被截断 / 图在文字之外 / 老消息账本查不到）→ 用本会话上一张
        # 顶上，仅作旁证。用户引用自己的图 + 提需求不走这里。
        anchor_prompt, anchor_skill = last["prompt"], last.get("skill") or ""
        anchor_seed = last.get("seed") or ""
        anchor_used = True
        anchor_note = ("引用的是本机器人发的图，但编号没读回来；下面是本会话上一张的"
                       "提示词，可能就是这张的上一版，仅作旁证，按你这轮需求自己判用不用")
        if _seed_ok(anchor_seed):
            anchor_note += "；原种子是 %s（用户说同种子 / 相同种子 / 原种子重跑时 seed 填它）" % anchor_seed
        recent = ""
    else:
        anchor_skill, anchor_prompt, anchor_seed = "（无）", "（无）", ""
        # 这张是用户自己发的 / 引用的，账本里没有它的原词。照画面重写，
        # 不许抓最近一单当原词只在上面加词重跑。
        anchor_note = (
            "没有（这张不是我画的，是用户自己发的或引用的，账本里查不到它的原词）："
            "这一轮照画面重新写出整段英文提示词，**不许把本会话最近任何一单的词"
            "当成这张的原词**，用户这轮点的改动直接写进重写后的词里")
        # 只要有图就不给上一单；纯文字轮（`_translate`）照旧接上一单。
        recent = ""
    # sty 族点名提示（2026-12-04）：引用图 +「换成焦糖」这种也走改图管道，
    # 不接这一句，模型同样翻不到 sty id、只会沿用原渠道。
    # 拼进 `anchor_note` 而不是新开 format 槽：`.format` 的参数字面在测试里
    # 写死了（test_template_still_formats），多一个槽会直接 KeyError。
    anchor_note += _style_channel_hint(text)
    # 2026-12-06：基底来源留一行痕。以前这类投诉只能靠翻账本 + 日志时间戳倒推
    # 「模型用的是哪份词」，现在一眼能看：账本命中 = 自家图；回执兜底 = 引用
    # 本机器人发的图但编号没读回来；画面 = 用户自己的图，照画面重写。
    log.info("[direct] 改图基底：本轮图 %d 张 / 引用 %r / 账本命中=%s / "
             "引用来自机器人=%s / 用户自图=%d / 基底=%s",
             len(data_urls or []), (quoted or "")[:20], own,
             quoted_from_bot, len(own_images or []),
             "账本原词" if own else
             ("本会话上一张（回执兜底）" if anchor_used else "画面（无原词）"))
    if _seed_ok(anchor_seed):
        log.info("[direct] 引用原种子：%s", anchor_seed)
    ask = _REVISE_TEMPLATE.format(
        search=(_SEARCH_HEADER.format(doc=doc) if doc else ""),
        anchor_note=anchor_note,
        last_skill=anchor_skill,
        last_prompt=anchor_prompt,
        recent=recent,
        lang=_prompt_lang(channel or anchor_skill),
        text=text)
    from app.integrations.llm import call_llm
    from app.integrations.vision import describe

    def _ask_image(question):
        """改图管道的那一次调用（重问时按同一形态重放）。

        识图判据（2026-12-07 回退到 11 月有效口径）：
        - **自家回执**（账本命中 / 回执兜底）：账本里就是当时真跑的那段提示词，
          改词直接在那段文字上改即可，**不发图、不识图**，走纯文本 `call_llm`，
          零识图开销。用户原话：「没有必要每次引用我的生成结果都一直在识图」。
        - **外部图 / 用户自己发的图**：账本查不到原词，才真识图（`describe`）。
        """
        if own or anchor_used or not data_urls:
            return call_llm([{"role": "user", "content": question}],
                            provider=provider, model=model, strict=strict)
        return describe(data_urls[0], prompt=question)

    try:
        reply = _ask_image(ask)
    except Exception:
        log.exception("[direct] 改图调用失败")
        return "改图请求没发出去，稍后再试。"
    data = _extract_json(reply)
    if not data:
        # 模型没吐 JSON（回了散文 / 一段 tag）。这类回复在带图的轮次里**几乎
        # 总是"它其实看懂了图、只是没按 JSON 说"**——2026-10-07 群 1103174141
        # 12:02:01 实录：识图模型回了 60 字散文，代码直接回「改图请求没解析
        # 出来」。兜一道：识别出来本来就是英文 tag → 当成反推发回去；否则
        # 再退一步，用识图模型自己的提示词（_TAGS_PROMPT）重跑一次反推。
        # 这条兜底只在 data_urls 非空时到得了（调用方保证）。
        if _is_english_tags(reply):
            return _reverse_text(reply.strip())
        fallback = _recall_tags(data_urls)
        if fallback:
            return _reverse_text(fallback)
        return "改图请求没解析出来，换个说法再试（如「手改成插兜」）。"
    # ── 漫画 / N张（2026-10-16）：带引用图的轮次也能画一批 ──────────────
    # 原先只有 `_translate` 认 `generate_comic`，`_revise` 不认；又因为**带引用图
    # 一律走 `_revise`**（见 `decide` 的「引用图轮」），所以凡带图就再也吐不出
    # 漫画——用户「silver 10张 漫画」+ 引用一张图 → 落成 silver-hd 单图
    # （19:44 私聊 455242826 实录）。模板已补这条路，这里接住它。
    # 渠道不进 JSON：`_enqueue_comic` → `_comic_style` 从原话判（silver / anima）。
    if (data.get("tool") or "").strip() == "generate_comic" and not _comic_requested(text):
        # 漫画硬白名单（2026-12-04）：带图轮同样只认原话里的显式漫画词。
        # 原话没要漫画 → 重问一次；还坚持漫画就拿 brief 当提示词改一张。
        try:
            again = _extract_json(_ask_image(ask + _COMIC_NOT_ASKED_NOTE))
        except Exception:
            log.exception("[direct] 改图重问（原话没要漫画）失败")
            again = None
        if again and (again.get("tool") or "").strip() != "generate_comic":
            log.info("[direct] 模型原判漫画，原话没要漫画 → 改出一张")
            data = again
        else:
            brief = (data.get("brief") or data.get("prompt") or "").strip()
            if not brief:
                return "改图请求没解析出来，换个说法再试（如「手改成插兜」）。"
            log.warning("[direct] 重问后仍要漫画，原话没要 → 按单张改（brief 当提示词）")
            data = {"prompt": brief}
    if (data.get("tool") or "").strip() == "generate_comic" and channel:
        # 点名渠道最高优先级（2026-10-16 用户拍板，口径与 `_translate` 完全一致，
        # 只是这里的调用可能带图、得按同一形态重放一次识图）。重问后它就落到
        # 下面**通用改图分支**（prompt / reverse / source_image 那套），渠道由
        # `channel or 模型填的` 定格——点名的那个赢。
        try:
            again = _extract_json(_ask_image(
                ask + _COMIC_VETO_NOTE % (channel, channel)))
        except Exception:
            log.exception("[direct] 改图重问（去漫画）失败")
            again = None
        if again and (again.get("tool") or "").strip() != "generate_comic":
            log.info("[direct] 模型原判漫画，点名渠道 %s 优先 → 改出一张",
                     channel)
            data = again
        else:
            brief = (data.get("brief") or data.get("prompt") or "").strip()
            if not brief:
                return "改图请求没解析出来，换个说法再试（如「手改成插兜」）。"
            log.warning("[direct] 重问后仍要漫画，按点名渠道 %s 出一张"
                        "（brief 当提示词）", channel)
            data = {"prompt": brief}
    if (data.get("tool") or "").strip() == "generate_comic":
        brief = (data.get("brief") or "").strip()
        if not _CJK_RE.search(brief):
            # ⚠️ **识图反推的英文 tag 绝不许原样当「剧情」喂编剧**（2026-10-16 修）。
            # 带图轮次的 `prompt`（以及抄错栏时的 `brief`）都只是识图反推的
            # 画面 tag（`no humans, animal focus, pig, pink pig...`）——原样递过去，
            # 编剧无从下笔就去**照抄规范示例里的角色名**：实录引用一张小猪图 +
            # 「anima 多图」→ 出图是「和泉纱雾 + 和泉正宗（1boy）+ 小猪」，固定块
            # 一字不差是规范里的男女双人示例。
            # 用户拍板：**引用图 + 多图 = 把引用图里的内容当主角画成多格**。
            # 所以这里把画面描述包成一句中文说明交出去——不回问用户，也不拿
            # 英文 tag 硬当剧情（那样编剧同样无从下笔）。
            quote = (data.get("prompt") or "").strip() or brief
            brief = _quote_as_brief(quote)
            if not brief:
                return "漫画这条我没看清要画什么故事，把剧情再说一次。"
        return _enqueue_comic({"brief": brief, "panels": data.get("panels")}, text)
    rev = (data.get("reverse") or "").strip()
    if rev:
        # 模型判定「这轮不是修改请求」→ 把它识别出的 prompt 发回去。
        #
        # ⚠️ 2026-10-07 修：以前是 `_reverse_text(rev) if at_me else None`，
        # 关键词轮（不是 @，只是命中触发词）会**静默丢掉整段反推**。群
        # 1103174141 12:02:58 实录：识图成功出了 598 字、JSON 也解析了，
        # 结果因为 at_me=False 一个字都没发出去（用户报的"后台有日志但群里
        # 没回复"）。判据修正：**能走到这里说明 data_urls 非空**（调用方已
        # 保证），即"用户确实给了图、模型确实读了图"，那就没有理由不发。
        # 关键词轮本来就是"用户在叫我"（冷却闸只管主动接话，见 qq_bot），
        # 丢回复不是止刷屏、是故障。
        return _reverse_text(rev)
    # 垫不垫图 = **模型在 JSON 里说的算**（2026-10-06 拆掉代码扫原话认机制词，
    # 判据改写在 `_REVISE_TEMPLATE` 的【图生图】段）。模型没填 / 填 0 = 文生图。
    si = data.get("source_image")
    source_image = si is True or str(si or "").strip() == "1"
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        # ⚠️ 空 prompt **不一定是失败**：`qwen-restore` 的修复指令内置在工作流
        # 里，模板明说「没提就空着」，模型交空串是对的。以前一律回「改图请求
        # 没解析出来」——用户「引用图 + 修复」就永远走不通（2026-10-17 日志：
        # 裸「修复」+ 引用图 3 次全落这句）。判据是**模型自己填的渠道能不能
        # 空 prompt**，不是代码拿词表猜他想干什么。
        own_skill = (channel or (data.get("skill") or "").strip())
        if source_image and own_skill == "qwen-restore":
            pass
        else:
            return "改图请求没解析出来，换个说法再试（如「手改成插兜」）。"
    model_skill = (data.get("skill") or "").strip()
    skill = channel or model_skill
    # 原话点名渠道兜底（2026-12-06）：模型偶尔把用户点名的渠道拆错——实录
    # 私聊 1294417693 原话 `anima-line` + 引用图，模型把 `line` 当后缀漏掉、
    # 拿「anima = 三档」换算成 hd_3_clear，白名单校验直接放行，画风整个换掉
    # （HT-20261206-194000-851）。模板已收紧，但弱模型不可信，这里再兜一道。
    # 判据只有一条事实：**原话里完整出现了白名单里的渠道 id**（走
    # `_parse_channel` 的 id 原名路，含 `anima-line` / `moss-light` /
    # `krea2-jiguang` 这类带分隔符的整串）。不做别名联想、不猜拼写；
    # 不带分隔符的裸词（silver hair 是发色）和「anima多图」那条专路都不进。
    # `channel` 有值时它是调用方已经定死的点名渠道，优先级更高，不覆盖。
    named_skill, _named_desc = "", ""
    if not channel and text:
        named_skill, _named_desc = _parse_channel(text)
        if named_skill and named_skill in _allowed_skills() \
                and named_skill != model_skill:
            log.info("[direct] 原话点名渠道 %s 压过模型填的 %r（原话 %r）",
                     named_skill, model_skill, text)
            skill = named_skill
    # 渠道：点名渠道 > 模型填的 > 账本原渠道（仅当模型填的不在白名单时回落）
    # > 按垫不垫图走默认。2026-12-07 撤掉 12-06 那次「引用自家图无条件硬沿用
    # 原渠道」：旧渠道被锁回，用户这轮换了角色 / 主体也压不上去。模型填的合法
    # 就采信，只有它填的不在白名单才回落账本原渠道。
    if skill not in _allowed_skills():
        skill = anchor_skill if anchor_skill in _allowed_skills() else ""
    seed = data.get("seed")
    source_image = _i2i_guard(text, skill, source_image)
    if _seed_ok(seed) and not _asks_seed(text, seed):
        log.info("[direct] 原话没点名种子，忽略模型自填 seed=%s", seed)
        seed = None
    if not skill:
        # 判不出渠道 → 按「垫不垫图」分两支兜底（2026-10-17 用户拍板）：
        #   垫图   → `qwen_image_v1`（垫图兜底里最合用的那条）
        #   不垫图 → `_FALLBACK_SKILL`（silver 单图）
        skill = _I2I_FALLBACK_SKILL if source_image else _FALLBACK_SKILL
    _remember_job(session_key, skill, prompt, seed)
    return _enqueue(skill, prompt, text, source_image=source_image, seed=seed,
                    ratio=ratio)


def decide(own_text, history, voluntary, data_urls=None, at_me=True,
           agent_id=None, skip_llm=False):
    """直达管道入口。返回值：
    - None      ：不接管（总开关关闭 / 主动接话轮 / 裸 @ 空消息 / 转译失败）
    - ""        ：已接管但闭嘴（引用图 + 夸奖这类「不是修改请求」的反推轮，
                  吞掉整轮，绝不让它掉回 agent 接话）
    - 其他文本  ：接管并把这段发回会话（生图回执 / 聊天回话 / 反推 / 菜单）

    2026-10-05 23:xx 用户拍板：**删掉菜单触发与 `_INTENT_RE`/`at_me` 闸**——
    「AI 识别用户的意图，是画图就画，是聊天就回话」。纯文本轮一律过一次
    `_translate`（人设 + 工具 + 历史 + 原话），AI 判不了才不接管。用户原话：
    「别人艾特大大怪，大大怪给他一个回复」「正常交流就行了，问一次回一次」。
    """
    # 模型选择统一由调用方传入的 agent 决定（QQ 传 QQ_AGENT_ID）。放在最前，
    # 后面所有 `_translate` / `_revise` 共用同一份，不会一条轮里两个模型。
    provider, model, strict = _llm_target(agent_id)
    text = _strip_own_names(_strip_attribution(own_text))
    # 比例要从「抠掉横屏之前」的原话认：`_LANDSCAPE_STRIP_RE` 会把「横屏」
    # 两个字洗掉，等 `_enqueue` 再认就来不及了（2026-12-22 QQ 对话比例）。
    from app.features.image import gen_params as _gp
    turn_ratio = _gp.ratio_from_text(text)
    # 「横屏 / 横版 / 横图」是出图方向指令，不是画面内容 → 抠掉再给 AI 看
    # （判据在 image_jobs，读的是原话，所以这儿抠掉不影响横屏生效）。
    text = _LANDSCAPE_STRIP_RE.sub(" ", text).strip()
    if _IMG_ONLY_RE.match(text):
        text = ""       # 裸图（只发图没说话）：见 _IMG_ONLY_RE 处的拍板
    session_key = qq_api.current_session_key()
    quoted = (qq_api.current_quoted_text() or "").strip()
    # ── 零成本关键词直出，先过「在跟我说话」这道闸（2026-10-31 用户拍板）──
    # 菜单 / 回执把这些词印在群聊里，谁复述一句就会被当成指令：说「使用指南」
    # 就刷一整篇长文，说「预设网页打不开」就把地址甩出来。判据见 app/trigger.py
    # ——群里必须 @ 或喊「大大怪」，私聊不受限（调用方传 at_me=True）。
    # ⚠️ 用 `own_text` 不能用 `text`：后者开头的名字已经被 `_strip_own_names`
    # 剥掉了，「大大怪 使用指南」剥完只剩「使用指南」，闸门当场失效。
    # 「/画廊」= 画廊地址（2026-11-01）。**故意不过 `addressed` 闸**：
    # 斜杠本身就是「我在打指令」的信号，群里不用 @ 也不用喊名字
    # （判据和理由见 `_GALLERY_RE` 注释）。
    if _GALLERY_RE.match(text):
        return _gallery_text()
    # 「/换装」= 双图换装/换姿势网页（2026-11-11）。与 /画廊 同口径：斜杠即
    # 命令、不过 addressed 闸、零 LLM 直回带令牌的链接。
    if _OUTFIT_RE.match(text):
        return _outfit_text()
    # 「/漫画台」= 群友漫画工作台地址（2026-11-11）。与 /画廊 同口径：
    # 斜杠即命令、不过 addressed 闸、零 LLM 直回隧道地址。
    if _COMIC_STUDIO_RE.match(text):
        return _comic_studio_text()
    # 「/工作台」= 新界面聊天页（2026-11-25）。和 /画廊、/漫画台 三个入口
    # 各有各的落地页，不再三个都甩到 /workspace/。
    if _WORKBENCH_RE.match(text):
        return _workbench_text()
    # 「/存预设」「/预设列表」**已下线**（2026-11-25 用户拍板）。
    # 用户原话：「之前随心配其实没人用……现在自定义预设其实根本就没有人存。
    # 大家伙都是在用那几个常用的」，要求「入口提示注释掉，指令也一起注释掉，
    # 就发斜杠纯预设也没有反应」。所以这两条判定连同提示一起注释掉——发了
    # 不该有反应的命令，最好的回答就是当没看见（它会掉进后面的正常对话，
    # 而不是回一句「这个功能没了」，那种回复同样是「有反应」）。
    # 存储层（app/features/bench/api.py）和群友页的存预设按钮都还在，只是
    # QQ 里的斜杠入口不再接。要恢复就把下面四行取消注释。
    # m = _SAVE_PRESET_RE.match(text)
    # if m:
    #     return _save_preset_text(m.group(1))
    # if _LIST_PRESET_RE.match(text):
    #     return _list_preset_text()
    # 「/跑图台」= 随心配预设面板网页（2026-11-13）。斜杠即命令、不用 @、
    # 零 LLM 直回带令牌的链接。
    if _RUNBENCH_RE.match(text):
        return _runbench_text()
    # ── 私聊兜底：上面三条不打斜杠也认（2026-11-15 用户要求）──────────
    # 只补「用户没打那个斜杠」这一种情况：私聊 + 没带图 + 短句 + 关键词在
    # 前 5 字。群聊走不到这儿（`_private_entry_kw` 里判 target）。判据的来历
    # 和三次实测见常量区注释。
    _kw = _private_entry_kw(text, has_image=bool(data_urls))
    if _kw == "gallery":
        return _gallery_text()
    if _kw == "outfit":
        return _outfit_text()
    if _kw == "runbench":
        return _runbench_text()
    if _kw == "workbench":
        return _workbench_text()
    addressed = trigger.called(own_text, at_me)
    # 「预设网页」= 群友页地址（2026-10-30）。零 LLM，只读一个文件；
    # 放在这里而不是模板里——地址每次重启都变，模型记不住也不该记。
    # 关键词命中即可（见 `_PRESET_WEB_RE` 注释），所以用 search 不是 match。
    if addressed and _PRESET_WEB_RE.search(text):
        return _preset_web_text()
    # 「自定义预设」= 列公开池，零 LLM 查库直回（见上方 `_PRESET_CMD_RE`）。
    # 排在地址后面：两句都出现时给地址（见常量区注释）。
    if addressed and _PRESET_CMD_RE.search(text):
        return _preset_pool_text()
    # 详细使用指南（/菜单、使用指南）：零 LLM，常量直回。比菜单判断更前，
    # 因为「/菜单」含「菜单」二字，得先于短菜单分支。
    if addressed and _GUIDE_RE.match(text):
        return GUIDE_TEXT
    # 用户**明确**要菜单（「菜单」「/菜单」「help」）→ 零 LLM 直回常量。
    # 2026-10-05 用户拍板：**删掉「命中触发词/关键词就回菜单」的自动兜底**。
    # 普通轮次一律交给 AI 判意图——是画图就画，是聊天/提问就回话，不再用
    # 硬编码菜单吞掉整轮。用户原话：「AI 识别用户的意图…不要搞这个菜单触发了」。
    if addressed and _MENU_RE.match(text) and not data_urls:
        return MENU_TEXT
    # 裸 @ / 空消息：没内容可判 → 不接管，交回上层。
    # 但如果**引用了正文**（「引用一段提示词 + 只喊大大怪」），内容就在引用里，
    # 不能当空消息放走：放走后 agent 只会把历史里的 `[直达生图]` 行抄回来，
    # 看着像下单、实际一张图都不出（2026-11-19 群 1041079621 实录）。
    # 这里让它继续走下面的默认 `_translate`，由 AI 拿引用正文判「照着画 / 回话」。
    if not text and not data_urls and not quoted:
        return None
    # 纯回执、自己没提任何新需求：引用 / 转发来的是本机器人那条生图回执壳
    # （HT 编号 / 「任务已提交 / 生图完成」，账本也查得到），等同只发了一张图——
    # 这轮不触发 AI（识图 / 判意图 / 生图），静默等下一句带需求（2026-12-05）。
    if not text and not data_urls and quoted and _is_own_receipt(quoted):
        return None
    # 只发图、没说话 → 不接管（2026-12-04 用户拍板：纯图消息一个字都不回，
    # 私聊群聊同一口径，拦截点在 qq_bot._should_reply / _run_turn）。2026-10-07
    # 这条原会把纯图直接反推成提示词；现在要反推得把话说出来（「反推这张」），
    # 由下面的模型分支判。
    if not text and data_urls and ENABLED and not voluntary:
        return None
    if not ENABLED:
        return None
    # 主动接话轮（没人 @ 它）不进管道，行为维持原样。
    if voluntary:
        return None

    # 「/更多渠道」：不再回那一大段旧渠道清单，直接给跑图台链接（官方渠道
    # 页面里是完整的，零 API）。关键词命中即可（见 _MORE_CHAN_RE），但同样要
    # 先过「在跟我说话」的闸——它正是印在菜单最后一行那个词。
    if addressed and _MORE_CHAN_RE.search(text):
        return _runbench_text()

    # 「#游客会话」（2026-11-08 用户改名，原来叫「游客会话查看」，太长）：
    # 只给管理员发链接，零 API。链接指向 5175（Tunnel 指向那边），不是 5174。
    if addressed and "#游客会话" in text:
        # ⚠️ 这里**不能**写 `from app import qq_api`：本函数后面（2802 行附近）
        # 还要用 `qq_api.current_session_key()`，函数内 import 会把它变成局部名，
        # 在那之前访问就是 UnboundLocalError（2026-11-08 实测，私聊发指令直接炸）。
        # 用别名，不碰外面的同名符号。
        from app.gateways import guest_view as _gv
        from app.features.qq import api as _qqapi
        try:
            sender = str(_qqapi.current_sender_uin() or "")
        except Exception:                            # noqa: BLE001
            sender = ""
        # 群号不算管理员：只认「谁在问」，不认「在哪儿问」。
        try:
            ok_admin = bool(sender) and _gv.is_admin(sender)
        except Exception:                            # noqa: BLE001
            ok_admin = False
        if not ok_admin:
            return "这个入口只给管理员。"
        try:
            from app.config import BASE_DIR
            import os as _os
            with open(_os.path.join(BASE_DIR, "state", "friend_url.txt"),
                      encoding="utf-8") as _f:
                base = _f.read().strip().rstrip("/")
        except Exception:                            # noqa: BLE001
            base = ""
        if not base:
            return "隧道地址还没起来（state/friend_url.txt 是空的）。"
        return ("游客会话查看（只读）：\n%s/guest-view\n"
                "打开后输入管理员 QQ，验证码会私聊发给你。" % base)

    # 私聊 Agent 模式：零成本斜杠入口照常回（上面已经处理），其余整轮交给
    # agent 循环。以前这里没有这一步，导致 /agent 只改了扣费和目录，实际仍
    # 由 API 模式的直达翻译接管整轮（2026-12-23 修复）。
    if skip_llm:
        return None

    # 「只要提示词」统一闸（2026-12-04 用户报的 bug，见 `_asks_prompt_only`）：
    # 「提取提示词 / 反推提示词 / 反馈提示词 / 给我提示词 / 这图提示词是什么」
    # 全部走这里，**三段都不入队**——
    #   ① 账本命中（引用的是自家图，带 HT 编号）→ 发当时真实用掉的那串，零调用；
    #   ② 本轮有图但账本没中 → 识图模型按 `_TAGS_PROMPT` 反推一段英文；
    #   ③ 一张图都没有 → 回「把图发我」，明确说这轮没画。
    # 老版本只有 ①（裸「提取提示词」）和 ②（且要求 `data_urls` 非空），其余说法
    # 一律掉给 AI，AI 见「提示词」就返回 {"prompt": …} 入队 → 白跑一张。
    # `_REVERSE_RE` 仍保留在同一个分支里：它管「反推」「反推一下这张图」这种
    # 没提「提示词」三个字的说法，判据同样是不出图。
    if (_asks_prompt_only(text)
            or _REVERSE_RE.search(text)
            or _REVERSE_ALIAS_RE.search(text)):
        prompt, skill, seed = _ledger_hit(quoted + " " + text)
        if prompt:
            extra = ""
            if skill:
                extra += "渠道：" + skill + "\n"
            if seed:
                extra += "种子：" + seed + "\n"
            return ("这张图当初用的提示词：\n" + prompt
                    + ("\n" + extra if extra else ""))
        if data_urls:
            tags = _recall_tags(data_urls)
            if tags:
                return _reverse_text(tags)
        # 账本没中、手上也没图：**绝不往下走让模型下单**（这正是用户报的 bug）。
        return _NEED_IMAGE_FOR_PROMPT

    # 渠道识别全部交回模型（2026-12-02 拆闸）：代码不再从原话里抠渠道词、
    # 不做别名匹配 / 拼写猜测，也不按点名渠道提前入队。原话整句交给 AI，
    # 由它在工具参数里填 skill；AI 返回的渠道不在表里时，下面 _translate /
    # _revise 末尾落默认渠道。
    ch, desc = None, text

    # ── 前置搜索：全部流程默认先走一遍搜索 Agent（用户 2026-10-06 拍板）──
    # 放在这里而不是 `_translate` 里面，是为了让下面**所有**会产出提示词的
    # 分支共用同一份资料——改图管道 `_revise` 原先根本不经过 `_translate`，
    # 所以群里最常见的「图生图，角色换XX」一直没走过搜索。
    # 一次请求只搜一次；上面的早退分支（菜单 / 裸图 / 随机口令）都已经 return，
    # 不会白搜。（原先这里还列着「提示词反问」那条早退，2026-10-06 随硬编码
    # 一起删了——见上面那段注释。它没了不影响这行结论：引用图轮现在会走到
    # 搜索，而那正是用户要的「改图也先搜一遍」。）
    doc = _prefetch_search(
        _quote_merge(quoted, text) if quoted.strip() else text)

    # ── 引用图轮 ──────────────────────────────────────────
    # 2026-10-07 用户拍板：**发图 + 指令默认走 AI**，把原先这批
    # 「代码认死话术」的路由全删（`_GENERIC_I2I_RE` / `_RUN_THIS_RE` /
    # `_IMG_GEN_INTENT_RE` / `_DESCRIBE_RE` 都删了）。用户原话：「你期望
    # 用户说这六句话，但实际上他说的话根本匹配不到这六句话…必须走 AI」。
    # 2026-12-02 再拆：要不要垫图、走哪条渠道全由模型在 JSON 里填
    # `source_image` / `skill`，代码不再按预设或渠道词抢先反推入队；
    # 图生文（「这画的是什么」）也走这里，模型判不是修改请求就回一段反推文本。
    if data_urls:
        # 带图轮一律交改图管道：图 + 用户这句一起给 AI，要不要垫图、走哪条
        # 渠道由模型在 JSON 里填 source_image / skill，代码不再按预设或渠道词
        # 抢先反推入队（2026-12-02 拆闸）。
        reply = _revise(text, data_urls, history, channel=None, at_me=at_me,
                        doc=doc, provider=provider, model=model, strict=strict,
                        ratio=turn_ratio)
        return reply if reply is not None else ""

    # ── 成品提示词轮（带 NAI 权号 `::`）：过一次 AI，权号语法一个字不许动 ──
    # 这类串是用户自己调好的成品（`1.1::artist:x::`、`-1::tag::` 是 NAI 官方
    # 语法）。2026-10-05 晚用户拍板「ai 必须参与决策，绝对不能绕过 ai」：
    # 不再零转译直通，照样过一次 AI；渠道由模型判，代码不再从开头抠渠道词。
    # 放在引用图轮之后、「再来一张」之前：带图的轮另有规则。
    if _FINAL_PROMPT_RE.search(text) and at_me:
        skill, body = None, text
        if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", body):
            return ("权号串我只看到渠道词，正文是空的。把整段提示词一起发，"
                    "别只有渠道词。")
        data = _translate(body, history, skill=skill, weighted=True,
                          no_default=True, doc=doc,
                          provider=provider, model=model, strict=strict)
        if data and data.get("reply"):
            # 模型判断这串不是下单（比如群里贴串讨论）→ 直接回话，不入队。
            return data["reply"]
        if data and data.get("comic"):
            return _enqueue_comic(data["comic"], text)
        if not data:
            return _FINAL_PROMPT_NO_CHAN_TEXT
        _remember_job(session_key, data["skill"], data["prompt"], data.get("seed"))
        return _enqueue(data["skill"], data["prompt"], text,
                        character=(data.get("character") or ""),
                        seed=data.get("seed"), ratio=turn_ratio)

    # 2026-10-17 用户拍板：**删掉「再来一张」的关键词早退**（原来是
    # `_AGAIN_RE` 命中 + 内存 `_LAST_JOB` 有值就零调用直出）。理由同 `_revise`：
    # 代码不该替用户决定「这是重跑、不是改」；而且 `_LAST_JOB` 是进程内字典，
    # bot 一重启就空，同一句话重启前能跑、重启后就不认。现在这句话落到下面的
    # AI 分支——它要的事实就在最近对话里：`[直达生图] <渠道>：<提示词>` 那行
    # （`_RECENT_AI_KEEP_RE` 专门保留，见本文件顶部说明）。
    # 带图轮的「再来一张」事实更全：`_revise` 里有账本 + `{recent}`。
    #
    # 2026-12-06 用户拍板：**删掉「引用回执 → 原样重跑上一单」这条直出闸**。
    # 原代码是
    #     if last and quoted and _NOISE_QUOTE_RE.search(quoted):
    #         return _enqueue(last["skill"], last["prompt"], text)
    # 判据只看「引用的是自家回执 + 本会话有上一单」，**没看原话里有没有新需求**
    # —— 用户「阿黑颜、粉心瞳孔、双手比耶、地上水渍」这种明确要求被整段丢掉，
    # 原样重跑上一张（怀远 1486431795 22:41 实录：要金发阿黑颜，出的是上一张
    # 红 polo 成熟女，提示词逐字相同）。而且它替用户判了「这是重跑不是改」，
    # 与 2026-10-17 删 `_AGAIN_RE` 的口径自相矛盾。
    # 现在回执只作为**事实**（`_ledger_hit` 给的 anchor 词 + 渠道）交给模型，
    # 原样重跑还是改词，由模型自己判。纯回执（没说话）那条守卫在 `decide`
    # 更前面（`_is_own_receipt`），不受影响。
    log.info("[direct] 引用回执走模型判断（原话 %r）", (text or "")[:40])

    # 走到这里 = 没图 / 没成品串 / 没「再来一张」的纯文本轮
    #（可能带引用）。一律交给 AI 判意图：要画图就出图，是聊天/提问就回话。
    # 2026-10-05 用户拍板：删掉 `_INTENT_RE`/`at_me` 闸与菜单兜底——
    # 「AI 识别用户的意图，是画图就画，是聊天就回话」，一次请求一次回复。
    # ⚠️ 这里是**默认出图方式**的落点：`_translate` 拿不到任何渠道（代码没
    # 认出、模型也没点名）时回的是 `{"skill": "silver", …}`——2026-10-17 起
    # 默认 = silver 单图（此前是 anima多图 3 张，用户实测画质不行否掉了）。
    # 这个分支原本就在，不用另加判断。
    src = _quote_merge(quoted, text) if quoted.strip() else text
    # 2026-12-01 用户报的 bug：引用回执（带 HT 编号）+ 说新需求 → 画出来的是
    # silver，不是那张原来的渠道。原因就是这一支原来只把引用文本拼进 `src`、
    # 历史还清空，模型手上**没有任何「这张当时用的什么渠道」**的信息，只能猜，
    # 而它默认爱猜 silver。账本查得到就把 prompt + 渠道当事实写进模板（不设
    # 闸门，换不换仍由模型判）。
    anchor_prompt = anchor_skill = anchor_seed = ""
    if quoted.strip():
        _ap, _apskill, _seed = _ledger_hit(quoted)
        if _ap:
            anchor_prompt, anchor_skill, anchor_seed = _ap, _apskill, _seed
            if text:
                # 回执文字只有编号和「已出图」的壳，没有画面信息，别重复塞一遍。
                src = text
    data = _translate(src, [] if quoted.strip() else history, doc=doc,
                      provider=provider, model=model, strict=strict,
                      anchor=anchor_prompt or None, anchor_skill=anchor_skill,
                      anchor_seed=anchor_seed)
    if data and data.get("reply"):
        return data["reply"]
    if data and data.get("comic"):
        return _enqueue_comic(data["comic"], text)
    if data:
        _remember_job(session_key, data["skill"], data["prompt"], data.get("seed"))
        return _enqueue(data["skill"], data["prompt"], text,
                        character=(data.get("character") or ""),
                        seed=data.get("seed"), ratio=turn_ratio)
    return None      # 转译失败 → 不接管，交回上层（不再回菜单）
