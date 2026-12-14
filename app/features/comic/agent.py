"""comic_agent —— 编剧 Agent：查库写剧本，每个标签都必须真实存在。

## 为什么要有这一层（2026-10-11）

`comic_writer.write_script` 是**单次 API 调用**，模型只能凭记忆写标签。实测
它稳定犯两类错：

1. **写成自然语言**——`girl stepping off the bus with one foot on the ground`、
   `male hand grabbing her wrist from behind`。渲染器的分词器把这些句子切碎，
   位置关系全丢 → 错位。
2. **编造标签**——`male hand grabbing her wrist from behind` 切出来是
   `male` + `hand` + `grabbing`：`male` 直接触发「一个男性角色」、`hand` 触发
   「手」、`grabbing` 触发「抓握」，却**没有任何一个词在约束「只出手、不出
   身体」**，模型于是补出一整个男人、甚至多只手。库里其实有正解
   （`disembodied hand` / `holding another's wrist`），但不查库就永远不知道。

## 2026-10-11 追加：换了标签还不够，**人数标签是另一半**

用户拿三张实测图来问「手为什么总是画错」。查标签库 + danbooru 官方 wiki
复核后，根因不止「标签选错」：

`solo` 的含义是「画面里只有一个角色」，而 danbooru 官方角色计数规则
（`tag_group:character_count`）明确写着「Disembodied hands and other body
parts are **counted**」——**一只手也算一个角色**。于是 `1girl, solo` 配
「抓手腕」是**自相矛盾的指令**，模型只能三选一妥协，三种都被实测到了：

    01 格  把手画成她自己的（落进 holding own wrist / own hands clasped 的语义）
    02 格  干脆放弃抓握动作，保住 solo
    03 格  硬画第二只手，但没有词约束「只出手、不出身体」→ 一团畸形的手

正解要三条一起改，缺一条都不成立：

    ① 人数：出现第二方身体部位 → `1girl, solo focus, 1other`（**绝不再写 solo**）
    ② 抓握：`holding another's wrist`（不是模糊的 `hand around wrist`）
    ③ 来源：`pov` + `pov hands` —— 声明那只手属于镜头外的视角方

用户按这套改后实测通过（`Anima_00083_.png`：视角方的手从画面左下伸入、
解剖正确、攥住她的手臂）。所以下面提示词的规则 5 / 6 是**必须**的，别删。

第一类靠提示词能治，第二类**只能靠查库**——32.8 万条标签库和检索工具
（`search_tags`）都是现成的，缺的只是「让编剧真的去查」这一步。

## 三道防线

    ① 提示词：规范全文 + 「只能写标签」的硬规则 + 「先查完再写」的工作方式
    ② Agent 循环：模型自己调 search_tags / read_file / web_search 查证
    ③ 代码判据：产出后把每格 `画面:` 拆成标签**逐个查库**，查不到的当不合格
       打回重写（最多 tries 次，最后一次容忍并记警告）

③ 是必须的——项目一贯的做法是「模型做不到的规则，由代码判」。①②是软约束，
模型仍可能蒙一个库里没有的 tag 出来，只有③能兜住。

## 2026-10-11 追加：查库会失控，**轮次预算必须由代码管**

上线当天用户实测就撞上了：日志里第 12 轮的 6 行**全是** `search_tags`，上限一到
返回空正文，下游报「只解析到 0 格」，界面上是一个空白剧本。两稿 24 轮，一次正文
都没交。

根因是**没人管预算**。提示词要求「每个要用的标签都先查一次」，而 3 格 ≈ 60 个
标签，模型一轮只发 6 个左右的查询——光查库就要十轮，它却在专心查库，不知道自
己快没机会动笔了。所以补两条：

    ① 轮次分两段：查库段（工具可用）+ **强制动笔段**（工具关闭，只要正文，
       见 WRITE_RESERVE）。到点由代码锁工具，不靠模型自觉。
    ② 每轮回灌工具结果时**报剩余轮数**，让它自己会算「还剩几轮、该批量查了」。

配套两个 bug 一起修了：

- **兜底是死代码**。`last_text` 原来只在「无工具调用」分支里赋值，而那个分支必
  然 `return`——于是「达到上限返回最后一稿」永远返回空串，模块文档承诺的兜底从
  来没生效过。现在改成单独的 `fallback`，中间轮的半截稿也留一份。
- **空剧本不能静默落地**。`write_script` 原来对空正文也走「最后一次容忍」，
  返回空串后 `comic_api` 照样建任务目录、写一个空 `script.md`，前端一片空白。
  现在空正文单独识别、单独回炉，最后仍空则**抛异常**（`comic_api` 转 502 报错）
  ——「标签没验过但稿子在」能容忍，「什么都没有」容忍不了。

## 两条容易踩的实现约束

- **备选记录必须抽走**。规范要求「歧义必问」，但自动流程没人可问（用户
  2026-10-11 拍板：自选 + 记备选）。agent 在格末写 `备选:` 行，代码用
  `_extract_notes` 抽出来统一挪到剧本**头部**。不抽不行——`comic.parse_script_text`
  对未知行是按「续行」处理的（`cur[field] += line`），留在格里会被拼进
  `画面:` 或 `标签:`，直接污染提示词。
- **`spec.md` 里没有任何花括号**（已核对），但仍用 `str.replace` 而不是
  `str.format` 拼模板：规范是用户随时会改的外部文件，将来写进一个 `{}`
  就会让 format 抛异常，replace 不会。

## 2026-10-11 追加：把编剧从 comic_writer 换过来时，**规范掉了**

用户拿一话「抓包」来问「感觉 AI 没有遵守那份 skill 的规范」。查下来不是模型
不听话，是**规范压根没喂**：

- 《连续剧情提示词生成规范》（`app/comic_spec.md`）只有 `comic_writer` 在读，
  而网页端的编剧早就换成本模块了 —— 于是那份规范只剩旧 CLI
  （`python -m app.features.comic.comic write`）在用，Agent 这边一个字都没看到。
  实跑核对过：`_system_prompt(3)` 里 `'连续剧情' in text` 是 **False**。
- 现在和 anima-tags 规范一起全文注入（见 `_story_spec_text`）。它的「输出格式」
  一节仍**不执行** —— 本流程的输出是剧本契约（`## NN` / `画面:` / `气泡:`），
  只取它的内容规则。

## 2026-10-11 追加：**剧情不成立**是比标签更难治的一类错

同一话里用户指出的真问题：01 `气泡: 别跟着我……`（她已经知道有人跟着）、
02 `气泡: 谁——！`（又变成刚发现）—— 前后自相矛盾；而且三格都是同一个瞬间的
三个切面，剧情零推进。根因是提示词只要求「每格有新信息」，**没要求整话是一条
故事线**。现在：

- 新增【整话必须是一条故事线】段落，把上面那个真实反例原样写进去；
- 旁白从「一条可选」改成**多条必写**（`标签1:` `标签2:` `标签3:`）——
  这一栏负责讲剧情（前情 + 这一格推进了什么），台词只负责演情绪；
- 每条气泡必须带说话人前缀 `（女）` / `（我）`，它决定气泡尾巴指向谁，
  写不清 qwen 会把镜头外「我」说的话挂到女生头上（见 comic._tail_note）。

## 2026-10-11 追加：**泛类必须具体**与**镜头人称不许跳**

用户拿第二组实测图又指出两条：

1. **`backpack` / `sailor collar` 这类只有类别名、没有颜色的写法还在出现。**
   规则 7 / 12 早就写了「不许只写 `backpack`」，模型却交出
   `backpack, backpack on one shoulder`——它以为「带了姿态就算具体了」。
   于是背包本身仍然没有颜色，三格画面三个色（用户原话：「所有泛类必须明确
   的加上具体的描述，是什么颜色的呀，什么形状的呀」）。
   现在加两条硬判据：`bare_wearables`（衣物 / 随身物件没写颜色）+
   `duplicate_wearables`（同一件东西写两遍，模型会画两个包）。
2. **03 格凭空补出一个男生。** 01/02 格明明只用 `pov hands` 把「我」写成
   一只手，03 格却写了 `1girl, 1boy` + `black hoodie, grey pants`。用户原话：
   「我图三看到个男的很难受……我这个角色的镜头视角抛出镜头，结果第三个场景
   就直接出问题」。
   根因是**规则 6 里我自己写的一句**：「那只手明显是男性手臂时可写 `1boy`
   代替 `1other`」——正是它教模型把视角方实体化。现已删除，改由
   `pov_conflicts` 判：**整话只要有 `pov` / `pov hands`，任何格都不许写
   `1boy`**，并在规则 14 里把「人称定下就不许变」写死。

## 模型

`provider` / `model` 由调用方传入（漫画页的下拉），不传就走全局默认——
与 `comic_writer` 的 `llm.call_llm` 同一个口径。
"""

import logging
import os
import re

from app.features.comic import writer as comic_writer
from app.integrations import llm
from app.core import usage
from app.features.comic import comic
from app.features.chat.agent import parse_tool_calls, _strip_tool_blocks
from app.tools.sandbox import resolve_in_skills
from app.tools.normal.search_tags import search_tags, _index, DEFAULT_INDEX
from app.tools.normal.web_search import tool as _web_search_tool
from app.tools.normal.read_file import tool as _read_file_tool

log = logging.getLogger("comic.agent")

# agent 循环轮数上限。编剧要查的词比「只做搜索」的 search_agent 多得多
# （发型/瞳色/服装/动作/手部/场景/构图，一格就七八个，十格要几十个），
# 但也不能无界——12 轮 × 单轮几十秒正好落在「等得住」的范围里。
MAX_ROUNDS = 12

# 最后几轮留给「强制动笔」：这几轮**不执行工具**，只要正文。
#
# 留 2 轮而不是 1 轮，是因为第一轮锁工具时模型可能仍在输出 `[[TOOL:...]]`
# （实测它在查库节奏里刹不住），那时只能再催一轮。查到 12 轮上限却一个字没
# 写出来，比多烧一轮贵得多（用户拿到的是空白剧本）。
WRITE_RESERVE = 2

# 跳过查库（`no_search=True`）时的轮数上限。没有查库段，走向只有两种：一轮就
# 交稿 / 模型还在吐工具调用被催。3 轮够用（1 + 2 次催稿），比 12 轮省时间。
NO_SEARCH_ROUNDS = 3

# 转入强制动笔段时插的这一条。措辞要「命令式 + 说明工具已关闭」：
# 只说「请写剧本」模型会继续查库，必须明确告诉它那些行**不会被受理**。
_FORCE_WRITE = (
    "【查库时间到】从这一轮起**工具已经关闭**——你再输出 `[[TOOL:...]]` 我也只"
    "会当废文本丢掉，不会执行、不会给你结果。现在**立刻**输出完整剧本：每一格"
    "都要有 `画面:` 和 `气泡:`，只输出剧本本身，不要解释、不要围栏。\n"
    "标签只用你已经查到的那些；没查过的词就用语义最近的已知标签，"
    "**绝对不许新造库里可能没有的词**。"
)
# 单次 LLM 调用超时。比 search_agent 的 30s 长：编剧最后一轮要一口气吐出
# 整份剧本（十格），输出量大。
CALL_TIMEOUT = 90
# 单轮工具结果上限。工具结果要一直留在 messages 里，不封顶会把上下文撑爆。
#
# ⚠️ 2026-10-11 之前是 2000，**这是我自己埋的浪费源**。实测（22:05 那次运行，
# usage/ + logs/ 可查）：模型每轮被提示词催着「一轮写 15~25 行都行」，实际索要
# 2,232~4,346 字符，而上限 2000 把其中 **10%~53% 砍掉**；截断只保留前 2000 字符，
# 所以批次里排在**后面**的查询**必然白查**。模型看不到结果 → 下一轮重查：223 次
# 查库里有 76 次是跨轮重复（`pov hands` / `backlighting` 各 5 遍，轮内重复 0 次），
# 于是 8 次运行**每一次都查满 10 轮**才被动笔。
# 6000 装得下一轮 25 个查询的典型返回（均 150~250 字符），两头就不用互相打架了。
MAX_TOOL_CHARS = 6000

# 规范文件（相对 skills/）。用户改它不用重启——每次现读。
_SPEC_REL = "anima-tags/references/spec.md"

_TOOLS = {
    "search_tags": search_tags,
    "read_file": _read_file_tool["function"],
    "web_search": _web_search_tool["function"],
}

# ─── 代码判据：标签存在性 ───────────────────────────────
#
# 官方前缀标签**不在 booru 词库里**（anima-tags 规范第 2 节），查库必落空，
# 所以先豁免掉。它们本身写法固定，写错的风险很低。
_PREFIX_TAGS = frozenset((
    "masterpiece", "best quality", "good quality", "normal quality",
    "worst quality", "low quality",
    "safe", "sensitive", "nsfw", "explicit",
    "newest", "recent", "mid", "early", "old",
    "ye-pop", "deviantart",
))
_YEAR_RE = re.compile(r"^year \d{4}$")
_SCORE_RE = re.compile(r"^score_\d+$")
# 权重语法：整段长成 `(tag:1.2)`。只认「整段」——`reverse:1999` 这种带冒号
# 但不带括号的系列名不会被误伤（碰巧它也不该被当成权重）。
_WEIGHT_RE = re.compile(r"^\((?P<tag>.+?):(?P<w>\d+(?:\.\d+)?)\)$")
_PANEL_LINE_RE = re.compile(r"^\s*##\s+\d{1,3}\s*$")


def _norm_tag(part):
    """把剧本里的一段标签文本归一成**带空格的规范形态**。

    处理：去权重括号 → 拆转义括号 → 去 artist 的 @ 前缀 → 小写 → 空格归一。

    ⚠️ **刻意不转下划线**。官方前缀标签是带空格的（`best quality`、
    `year 2025`），若在这里就转成 `best_quality`，下面的豁免名单（按空格写）
    会全部失配，每个前缀标签都被当成「库里没有」→ 剧本永远不合格。
    2026-10-11 由 test_prefix_tags_exempt 逮到，别改回去。
    """
    t = (part or "").strip().lower()
    m = _WEIGHT_RE.match(t)
    if m:
        t = m.group("tag").strip()
    t = t.replace("\\(", "(").replace("\\)", ")")
    t = t.lstrip("@")                       # artist tag 在库里不带 @
    return re.sub(r"\s+", " ", t).strip()


def _db_key(tag):
    """规范形态 → 库里存的下划线形态（`hand around wrist` → `hand_around_wrist`）。"""
    return tag.replace(" ", "_")


def _by_tag():
    """标签库索引（库内 tag 名 → 中文/类别）。取不到就返回 None。

    复用 search_tags 的 `_index`（带 mtime 失效的内存缓存）而不是自己再读
    一遍 12MB 的 tsv——同一份索引只该建一次。
    """
    path, err = resolve_in_skills(DEFAULT_INDEX, allow_absolute=True)
    if err or not path:
        return None
    try:
        return _index(path)["by_tag"]
    except Exception:                        # 索引坏了不能带崩生图链路
        log.warning("标签库索引构建失败，本轮跳过标签校验", exc_info=True)
        return None


def missing_tags(text):
    """把每格 `画面:` 拆成标签逐个查库，返回 [(格号, 库里没有的标签), ...]。

    索引拿不到时返回空表——校验是增强，不是主链路。
    """
    idx = _by_tag()
    if idx is None:
        return []
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        for part in (p["scene"] or "").split(","):
            tag = _norm_tag(part)
            if not tag:
                continue
            # 豁免判定用**带空格**的形态（前缀标签就是带空格的写法）
            if tag in _PREFIX_TAGS or _YEAR_RE.match(tag) or _SCORE_RE.match(tag):
                continue
            key = _db_key(tag)
            if key not in idx:
                out.append((p["no"], key))
    return out


# ─── 代码判据：库里存在但语义错的禁用标签 ────────────────
#
# 这是一类**特别危险**的标签：它在库里真实存在，所以 missing_tags 的存在性
# 校验会放行；但它的语义不是我们要的，写进去必然出问题。
#
# 典型是 `hand around wrist`——没写明「是谁的手」，实测被渲染成「她自己抓自己
# 手腕」（库里有 holding own wrist 正好对上这个语义）。2026-10-11 用户连续
# 三张图 + 一稿剧本都在踩它，提示词里明令换成 `holding another's wrist` 也没用
# ——模型对 `hand around wrist` 的熟悉度远高于那个长写法。
#
# 结论和 solo 那条一样：**库里存在的错标签，存在性校验一个都拦不住，只能专门盯。**
_BANNED_TAGS = frozenset(("hand_around_wrist",))


# 第三人称档：禁止出现的机位标签（归一后按下划线形态存，比较时走 _db_key）。
# `1other` 也在里面——它是「只入画一只手」的写法，语义上属于 POV。
_POV_TAGS = {"pov", "female_pov", "male_pov", "pov_hands", "1other"}


def pov_tags_in(text):
    """找出仍写着 POV 系标签的格，返回 [(格号, 标签), ...]。

    只给 `pov_mode="third"` 用。它检测的不是「画得好不好」，而是一个事实：
    **这一话明确要求第三人称，剧本里却还在用第一人称机位**。按用户 2026-10-22
    的定调，这种跑偏不在这里判不合格回炉，而是算进清单交给补正 AI 去改。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        for part in (p["scene"] or "").split(","):
            key = _db_key(_norm_tag(part))
            if key in _POV_TAGS:
                out.append((p["no"], key))
    return out


def banned_tags(text):
    """找出用了禁用标签（库里存在但语义错）的格，返回 [(格号, 库里形态), ...]。"""
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        for part in (p["scene"] or "").split(","):
            key = _db_key(_norm_tag(part))
            if key in _BANNED_TAGS:
                out.append((p["no"], key))
    return out


# ─── 代码判据：人数标签与「第二方身体部位」互斥 ──────────
#
# `solo` 的含义是「画面里只有一个角色」，而 danbooru 官方角色计数规则
# （tag_group:character_count）明确「一只手也算一个角色」。所以画面里一旦要求
# 出现第二方的身体部位，`1girl, solo` 就成了自相矛盾的指令——实测模型会三选一
# 妥协：把手画成她自己的（落进 holding own wrist 的语义）、放弃抓握动作、或画
# 出一团畸形的手（2026-10-11 用户三张实测图各中一种）。
#
# 必须用代码判：这些标签**库里全都存在**，missing_tags 的存在性校验拦不住，
# 只能查语义冲突。而 `solo` 在模型的训练记忆里太常见，光靠提示词叮嘱没用。
# 除身体部位外，`1boy` / `1other` 本身也在**声明「画面上还有第二个人」**——
# 一格写了 `solo`（画面只有一个人）又写 `1boy`，是同一个自相矛盾。
# 2026-10-11 追加：用户拿 03 格 `1girl, 1boy` 来问「为什么凭空多出一个男的」。
_SECOND_PARTY_EXACT = frozenset(("pov_hands", "1boy", "1other"))


def _has_second_party(tag):
    """这一段标签是否声明了「第二方的身体部位入画」。

    三种写法都算：视角方的手（`pov hands`）、没有身体的手（`disembodied *`）、
    以及 `another` 家族（`holding another's wrist` / `grabbing another's arm` …）。
    按词根 `another` 判而不是 `another's`——实测模型会漏撇号写成
    `holding another wrist`，那样精确匹配就漏检了。
    反过来 `holding own wrist`（抓自己手腕）不含 another，不算——那种格写
    `solo` 是对的，不能误伤。
    """
    key = _db_key(tag)
    if key in _SECOND_PARTY_EXACT:
        return True
    if key.startswith("disembodied_"):
        return True
    return "another" in key


def solo_conflicts(text):
    """找出「写了 `solo`、却又要求第二方身体部位入画」的格。

    返回 [(格号, 库里形态的标签), ...]。纯文本判断，不依赖标签库索引。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        parts = [t for t in (_norm_tag(x) for x in (p["scene"] or "").split(",")) if t]
        # 只认精确的 `solo`——`solo focus` 是允许的写法，不能误伤
        if "solo" not in parts:
            continue
        for t in parts:
            if _has_second_party(t):
                out.append((p["no"], _db_key(t)))
                break
    return out


# ─── 代码判据：衣物 / 随身物件必须写明具体描述 ──────────
#
# 用户 2026-10-11 定调：**所有泛类都必须加上具体的描述**——「是什么颜色的呀，
# 什么形状的呀」。规则 7 / 12 早就写了「不许只写 `backpack`」，实测仍然失守：
# 模型交出 `backpack, backpack on one shoulder`，它以为「带了姿态就算是具体
# 了」，而背包本身仍然没有颜色，三格画面三个色。
#
# 判据只认**角色穿戴 / 随身**的类别词。`door` / `handrail` / `seat` 这类场景
# 物件不需要指定颜色（要求了也没意义），把它们拉进来只会误伤。
#
# 「颜色」必须真的写出来：`backpack on one shoulder` 里的姿态、`sailor collar`
# 里的款式、`pleated skirt` 里的款式，**都不算**。这正是用户反复抱怨的那条
# （裙子一次深藏青、一次浅蓝）。
_COLOR_WORDS = frozenset((
    "white", "black", "grey", "gray", "silver", "gold", "golden", "blonde",
    "brown", "red", "crimson", "scarlet", "pink", "blue", "navy", "indigo",
    "green", "purple", "violet", "orange", "yellow", "beige", "cream",
    "ivory", "khaki", "teal", "cyan", "turquoise", "magenta", "maroon",
    "olive", "lavender", "mint", "wine", "amber", "dark", "light", "pale",
    "bright", "deep", "colorful", "multicolored", "two-tone", "transparent",
))

_WEARABLE_WORDS = frozenset((
    # 随身
    "backpack", "bag", "satchel", "handbag", "purse", "briefcase",
    "umbrella", "watch", "necklace", "earrings", "choker", "brooch",
    "glasses", "sunglasses", "earphones", "headphones", "headset",
    "scarf", "neckerchief", "tie", "bowtie", "belt", "ribbon", "hairband",
    # 上装
    "shirt", "blouse", "sweater", "cardigan", "vest", "jacket", "coat",
    "hoodie", "uniform", "clothes", "outfit", "dress", "sailor",
    # 下装
    "skirt", "pants", "trousers", "jeans", "shorts", "leggings",
    # 鞋袜 / 内衣 / 其他
    "socks", "stockings", "shoes", "boots", "sneakers", "sandals",
    "gloves", "mittens", "bra", "panties", "underwear", "pajamas",
    "swimsuit", "apron", "collar",
))

# 「部件」词：用来判断两个同类标签是不是同一件东西（`duplicate_wearables`）。
# `sailor shirt` 与 `sailor collar` 共享 `sailor` 这个类别词，但一个是上衣、
# 一个是领子，是规范要求分开写的两件，不能算重复。
_GARMENT_PART_WORDS = frozenset((
    "shirt", "blouse", "sweater", "cardigan", "vest", "jacket", "coat",
    "hoodie", "uni", "dress", "skirt", "pants", "trousers", "jeans", "shorts",
    "socks", "stockings", "shoes", "boots", "sneakers", "sandals",
    "collar", "sleeve", "sleeves", "tie", "bowtie", "ribbon", "belt",
    "scarf", "neckerchief", "hat", "cap", "gloves", "bag", "backpack",
))


def _scene_tags(p):
    """一格 `画面:` 拆成规范形态的标签列表（去空、去重、保序）。"""
    out, seen = [], set()
    for part in (p["scene"] or "").split(","):
        tag = _norm_tag(part)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def _fmt_by_panel(pairs, limit=4):
    """[(格号, 名字), ...] → 「格 01 的 `a`、`b`；格 02 的 `c`」，**按格聚合**。

    一条一格是读不顺的：三格各错三处就是九条「格 0X 的 …」，模型只看到
    重复噪音。按格聚合后一眼能看出「这一格错了哪几个」。
    """
    by = {}
    for no, name in pairs:
        by.setdefault(no, []).append(name)
    return "；".join(
        "格 %s 的 %s" % (no, "、".join("`%s`" % n for n in names))
        for no, names in list(by.items())[:limit])


def _tag_tokens(tag):
    """标签切词：**空格和连字符都切**（`black-framed glasses` → black / framed / glasses）。

    2026-10-12 实跑误报：`black-framed glasses` 被 bare_wearables 判成「没写颜色」
    ——颜色明明写了，只是写成了复合词。原来的 `tag.split()` 只按空格切，
    `black-framed` 整个词匹配不上色词表，于是这份剧本被白打回一稿。
    """
    return set(re.split(r"[^a-z]+", tag.lower()))


def bare_wearables(text):
    """找出「衣物 / 随身物件没写颜色」的格，返回 [(格号, 库里形态的 tag), ...]。

    `pleated skirt`（有款式没颜色）、`sailor collar`、`backpack on one shoulder`
    都算不合格，要写成 `white pleated skirt` / `white sailor collar` /
    `white backpack on one shoulder`。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        for tag in _scene_tags(p):
            toks = _tag_tokens(tag)
            if not (toks & _WEARABLE_WORDS):
                continue
            if toks & _COLOR_WORDS:
                continue
            out.append((p["no"], _db_key(tag)))
    return out


def duplicate_wearables(text):
    """同一格里同一件东西被写了两次，返回 [(格号, 类别词), ...]。

    典型是 `backpack` + `backpack on one shoulder`：模型想表达「单肩背」，
    却把类别名又抄了一遍。两个标签会让模型画**两个包**，而且第一个还没颜色。

    ⚠️ **两人及以上同框的格不判这条**（2026-10-12 实跑发现）。两个角色各穿
    一套时，同名衣物是**合法**的（甲 `navy pleated skirt`、乙 `grey skirt`），
    而规则 16 的英语点名句里还会带上 `white cardigan` / `white sailor uniform`
    这些词 —— 平铺计数会把它们当成「同一件写了两次」，把一份好剧本（05 格）
    误判成不合格、白烧一稿。所以多人格直接跳过（`1girl, 1boy` 也算多人，
    见 `_two_people`）。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        tags = _scene_tags(p)
        if _two_people(tags):                # 两个人各穿一套，同名衣物合法
            continue
        seen = {}
        for tag in tags:
            toks = _tag_tokens(tag)
            cats = toks & _WEARABLE_WORDS
            # 同一类别词下，"部件"不同就是**两件不同的东西**：
            # `white sailor shirt`（上衣）+ `white sailor collar`（领子）都带
            # `sailor`，但它们是规范 23V2「服饰锚」要求**分开写**的两件。
            # 2026-12-06 第六档首跑实测：老写法把它们记成同一件，每一格都误报
            # 「写了两次」，两稿全被判不合格——判据和规则直接打架。
            parts = frozenset(toks & _GARMENT_PART_WORDS)
            for cat in sorted(cats):
                key = (cat, parts)
                if key in seen:
                    out.append((p["no"], cat))
                else:
                    seen[key] = tag
    return list(dict.fromkeys(out))


# 每一格都必须声明第一人称视角（2026-10-12 用户拍板：全篇默认 POV，没有第三人称格）。
# 视角标签族。⚠️ `_scene_tags` 归一是**空格形态**（`pov hands` / `female pov`），
# 所以下划线形态只作兼容编剧手写，比较时两种都得认——只写下划线会让
# `female pov` 的格被误报「没写视角」（2026-10-12《小树林里的姐姐》实测）。
_POV_FAMILY = frozenset(("pov", "pov_hands", "pov hands",
                         "female_pov", "female pov"))
_POV_FEMALE = frozenset(("female_pov", "female pov"))

# 画面里合法的人物计数只有 `1girl`（观众的手入画时再加 `1other`）。写这些就是
# 画里多出一个人——男性角色是**观众本人扮演的**，永远不该出现在画面里。
_FORBIDDEN_PEOPLE = frozenset(("1boy", "2boys", "multiple boys"))
# 「两位女主同框」——单人 POV 里同样禁（画里只能有一个人），但 2026-12-01 新增的
# `pov_multi` 档就是专门为它开的。单列一个集合，两种档位各取所需。
_FORBIDDEN_MULTI_GIRLS = frozenset(("2girls", "multiple girls", "multiple_girls"))


def pov_conflicts(text, allow_multi=False):
    """画面里出现第二个人物（`1boy` / 多人计数）的格，返回 [(格号, tag), ...]。

    2026-10-12 用户拍板：**单人 POV 下画面里永远只有一个女主**。
    镜头＝观众的眼睛；剧情里的男性角色（黄毛 / 哥哥 / 上司……）是**观众本人
    扮演的**，只能以手入画（`pov hands` + 动作标签），绝不完整入画——`1boy`
    写上去模型就补出一个完整的男人（脸、身体、衣服全都有），观众就从镜头
    后面被拽进画面里了（2026-10-11 实测：03 格凭空多出一个男生）。

    2026-12-01 新增 `allow_multi=True`（`pov_multi` 档专用）：只放行
    `2girls` 系，**`1boy` / `2boys` 照旧无条件拦**——男性永不入画这条两档一致。

    2026-10-11 旧版只拦「已声明 pov 的话里的 `1boy`」，给第三人称双人剧本
    留了口子；《夜路遇黄毛》实测：旁白全是「我」却一个 pov 都没写，旧判据
    全放行，黄毛被画成金发女生、金发蹭上黑发女主。新默认下**无条件**拦。
    """
    bad = _FORBIDDEN_PEOPLE if allow_multi else (_FORBIDDEN_PEOPLE | _FORBIDDEN_MULTI_GIRLS)
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        ts = set(_scene_tags(p))
        for tag in bad & ts:
            out.append((p["no"], tag))
    return out


# ── 餐桌戏构图判据（2026-12-08 用户实拍纠错后新增）──────────────────────────
#
# 明明写的是「面对面吃饭」，连出五格：斜侧坐、整条大腿露在外面、桌子缩成画面
# 左边一角。这段代码负责在交稿时把构图当**硬事实**再核一遍——**只认词，不认意图**。
#
# ⚠️ 2026-12-08 二次修正（用户拿「生姜牛肉」那支实拍成片对照后推翻旧判据）：
#
# 旧判据要求 `eye level` + `upper body`，并把 `closed legs` / `knees together`
# 当**安全词**（下面那行 `probe.replace(...)` 甚至主动把它们抹掉再检查）。结果
# 照这套写的「减肥计划」五格全露腿——而用户认可的「生姜牛肉」一个腿部词都没写，
# 腿一根没露。对照两版得到的结论，和旧判据正好相反：
#
#   露腿的真正诱因是**提示词里出现了腿部词**。`legs` / `knees` / `thighs` /
#   `closed legs` / `knees together` 里都带着「腿」这个概念，模型看到就会判定
#   「这张图该有腿」，然后拉远镜头去把它画出来——桌子跟着缩小、凳子被凭空补上。
#   写这些词是想管住腿，实际是在召唤腿。
#
# 第二件事：`upper body` 单独压不住，要配 `waist up` 一起写；遮挡也不能说
# 「桌沿在画面底部」（那等于告诉模型底部以下还有空间，它就拿腿去填），得说桌子
# **占掉下半幅**（`fill the entire bottom half of the frame`）——占位而不是定位。
#
# 所以现在的要求是：**必须 `upper body` + `waist up`；禁一切腿部词。**
# `eye level` 不再必填（生姜牛肉没写，照样合格），但写了也不拦。
_TABLE_SCENE_MARKERS = ("dining table", "dining room", "cafeteria table",
                        "table edge", "across the table")
_TABLE_REQUIRED_TAGS = ("upper body", "waist up")
# 出现这些就是「镜头会被拉远去展示腿」→ 必露腿。
# 这里**故意包含 `closed legs` / `knees together`**：它们是坐姿词，但同样带着
# 「腿」这个概念，实测写了反而更容易露腿（见上面那段对照）。
_TABLE_BAD_TAGS = frozenset((
    "full body", "cowboy shot", "bare legs", "legs", "thighs", "feet",
    "closed legs", "knees", "sitting upright",
    "sitting sideways", "sideways", "side view", "three quarter view",
    "spread legs", "legs apart", "long pants", "jeans",
    "from above", "high angle", "top down", "kneeling", "cross-legged",
))


def table_scene_composition(text):
    """餐桌戏构图不合格的格 → [(格号, 说明), ...]。

    说明是给人读的一句话（「禁词 `full body`」/「缺 `eye level`」），
    调用方直接拼进问题清单。检测不到餐桌戏的格一律放行。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        scene = (p["scene"] or "").lower()
        if not any(m in scene for m in _TABLE_SCENE_MARKERS):
            continue
        # 禁词按**子串**查：`light grey long pants`、`white loose full body …` 这类
        # 带颜色/修饰的写法，精确集合匹配会漏（2026-12-08 实测漏掉 long pants）。
        # 查中后从探针里删掉，避免 `bare legs` 与裸 `legs` 重复报。
        #
        # ⚠️ 原来这里还有 `.replace("closed legs", "").replace("knees together", "")`
        # ——把两个坐姿词当安全词抹掉再查。2026-12-08 对照「生姜牛肉」成片后删掉：
        # 它们不是安全词，是露腿的诱因（见上方常量区的说明）。现在它们进了
        # `_TABLE_BAD_TAGS`，探针不再放行。
        probe = scene
        bad = []
        for kw in sorted(_TABLE_BAD_TAGS, key=len, reverse=True):
            if kw in probe:
                bad.append(kw)
                probe = probe.replace(kw, " ")
        # 只硬卡「会不会露腿」的两件事：取景必须双重锁死（`upper body` + `waist up`）。
        # `eye level` 不再列入必检——用户认可的「生姜牛肉」没写它，照样合格；
        # 它防的是俯拍，而俯拍在 `waist up` 到位时本来就拍不到腿。
        miss = [t for t in _TABLE_REQUIRED_TAGS if t not in scene]
        if bad or miss:
            parts = []
            if bad:
                parts.append("禁词 " + " / ".join("`%s`" % b for b in bad))
            if miss:
                parts.append("缺 " + " / ".join("`%s`" % m for m in miss))
            out.append((p["no"], "；".join(parts)))
    return out


def pov_missing(text):
    """没写任何视角标签的格 → [(格号, "pov"), ...]。

    全篇第一人称是默认规范（2026-10-12 拍板）：每一格都是观众的眼睛在看
    女主。旁白里的「我」只有落在画面标签上（`pov` / `pov hands` /
    `female_pov`）才成立，否则模型按第三人称机位渲染——《夜路遇黄毛》
    实测：旁白全是「我」，画面一个 pov 都没有，渲染成旁观机位拍两个人。

    只做检测出清单（交给补正员补写），不是准入闸门。
    """
    _, panels = comic.parse_script_text(text)
    return [(p["no"], "pov") for p in panels
            if not (_POV_FAMILY & set(_scene_tags(p)))]


def pov_mixed(text):
    """`pov` 与 `female_pov` 混用的格 → [(格号, 少数派标签), ...]。

    规则 14：整话统一，不许一半一半。视角标签代表「镜头后的人是谁」——
    同一话里不可能一会儿男一会儿女。哪侧是错的代码判不了（得读需求：
    同样两个标签在百合话里 female_pov 对、在黄毛话里 pov 对），但「混用」
    本身是纯计数。检测出来连同格号给补正员，由它读需求定统一成哪个。
    2026-10-12 真跑《夜路遇黄毛》实测：01/02/05 写 pov、03/04 写
    female_pov——镜头后是黄毛（男），混用会把男生的手画成女生的。
    """
    _, panels = comic.parse_script_text(text)
    pairs = [(p["no"], set(_scene_tags(p))) for p in panels]
    with_pov = [no for no, ts in pairs if "pov" in ts]
    with_fpov = [no for no, ts in pairs if _POV_FEMALE & ts]
    if not with_pov or not with_fpov:
        return []
    fpov_is_minority = len(with_fpov) <= len(with_pov)
    minority = with_fpov if fpov_is_minority else with_pov
    tag = "female_pov" if fpov_is_minority else "pov"
    return [(no, tag) for no in minority]


# ─── POV V2 判据（2026-12-05 引入，2026-12-08 并入 V3）───────────
#
# 只服务 V3 一档（原 `pov_v2` 已并进 `pov_v3`），原 `pov` 档的判据一条都不动。
# 起因：《猫神大人的愿望事务所》14 格实跑——许愿者 A/B/C 只活在旁白里，画面
# 14/14 全是猫神一个人。用户认可这个写法（第三方走旁白转述），所以要把「第三
# 方只走旁白」从口头约定变成代码查得到的事实。
#
# 只做检测出清单（交给补正员改），不是准入闸门——和其余判据同一个分工。

_BUBBLE_FIELD_RE = re.compile(r"^\s*气泡[12]?\s*[:：]\s*(.+)$")
_BUBBLE_PREFIX_RE = re.compile(r"^\s*[（(【\[]\s*([^）)】\]]{1,6})\s*[）)】\]]")
_PANEL_NO_RE = re.compile(r"^\s*##\s*(\d{1,2})\s*$")


def offstage_bubbles(text):
    """把画外第三方写成气泡的格 → [(格号, 前缀), ...]。

    判据直接用解析器自己的口径：这个前缀 `comic._speaker_of` 认不认得出。
    认得出（女 / 我 / 男 / 左女 / 右女 / 妹妹 / 她……）= 画面里或镜头后那两人
    之一；认不出（许愿者A / 路人 / 老板……）= 画外第三方，而 `_split_speaker`
    遇到认不出的前缀会**整段留着**——最后原样印到图上。
    """
    out, no = [], "全篇"
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = _PANEL_NO_RE.match(line)
        if m:
            no = "%02d" % int(m.group(1))
            continue
        m = _BUBBLE_FIELD_RE.match(line)
        if not m:
            continue
        pm = _BUBBLE_PREFIX_RE.match(m.group(1))
        if not pm:
            continue
        name = pm.group(1).strip().strip("：: ")
        if comic._speaker_of(name):
            continue
        out.append((no, name))
    return out


def other_without_hands(text):
    """写了 `1other` 却没有 `pov hands` 的格 → [(格号, "1other"), ...]。

    `1other` 唯一合法的含义是「镜头外那只手入画」。没有手部标签的 `1other`，
    模型只能补一整个人进来——在 V2 里那正好是「画外第三方被偷渡进画面」的
    样子。原 `pov` 档这条同样成立，但**不在那一档启用**（2026-12-05 约定：
    不动原档）。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        # ⚠️ 这里必须同时认空格和下划线两种写法：`_scene_tags` 产出的是
        # `pov hands`（空格），而 2026-12-06 之前的代码查的是 `pov_hands`，
        # 于是**每一格写了 `1other` + `pov hands` 的正确剧本都被误报**
        # （第六档首跑实测：04/06 两格明明有 `pov hands`，仍被判「缺手部标签」）。
        ts = set(_scene_tags(p))
        flat = {t.replace("_", " ") for t in ts}
        if "1other" in ts and "pov hands" not in flat:
            out.append((p["no"], "1other"))
    return out


# ─── 构图-服饰冲突（2026-10-12）───────────────────────────
#
# 《小树林里的姐姐》02 格实测：构图 `upper body`（只拍胸以上）却写了鞋类——
# 画里的人没有脚，鞋没地方长，模型只能把鞋塞给镜头（观众），画面下角多出
# 一双不属于任何人的小白鞋，整格崩坏。观众（「我」）默认只有一双手，更不该
# 有鞋。**景别决定拍得到哪些部位，服饰标签不许超出画面拍到的范围。**

# 构图标签 → 该构图下「拍不到」的部位组。`full body` 什么都拍得到，不在表里。
# 部位组：footwear=鞋类，legwear=腿部穿戴，bottoms=下半身衣物。
_COMPOSITION_SCOPE = (
    ("close-up", ("footwear", "legwear", "bottoms")),
    ("portrait", ("footwear", "legwear", "bottoms")),
    ("upper body", ("footwear", "legwear")),
    ("cowboy shot", ("footwear",)),
)

_FOOTWEAR_WORDS = frozenset(("shoe", "shoes", "sneakers", "loafers", "boots",
                             "sandal", "sandals", "heels", "pumps", "uwabaki",
                             "slippers", "footwear"))
_LEGWEAR_WORDS = frozenset(("kneehighs", "thighhighs", "pantyhose", "socks",
                            "tights", "legwarmers"))
_BOTTOM_WORDS = frozenset(("skirt", "shorts", "pants", "trousers", "jeans"))


def _tags_in_groups(tags, groups):
    """返回 tags 里属于这些部位组的标签。切词用 _tag_tokens（空格连字符都切），
    所以 `white sneakers`、`over-kneehighs` 都认得出来。"""
    words = set()
    for g in groups:
        if g == "footwear":
            words |= _FOOTWEAR_WORDS
        elif g == "legwear":
            words |= _LEGWEAR_WORDS
        elif g == "bottoms":
            words |= _BOTTOM_WORDS
    out = []
    for t in tags:
        if _tag_tokens(t) & words:
            out.append(t)
    return out


def composition_conflicts(text):
    """构图拍不到的部位却写了服饰标签 → [(格号, 构图, 服饰标签), ...]。

    只做检测出清单（交给补正员删标签或改构图），不是准入闸门。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        ts = set(_scene_tags(p))
        if "full body" in ts:
            continue                     # 拍得到一切，不可能冲突
        for comp, groups in _COMPOSITION_SCOPE:
            if comp not in ts:
                continue
            for tag in _tags_in_groups(ts, groups):
                out.append((p["no"], comp, tag))
            break                        # 一格认一个最严构图，别重复报
    return out


# ─── 跨格服饰连续性（2026-12-13）───────────────────────────
#
# 起因：14 页的稿子写到后段，上一格还穿着 `white camisole`，下一格只写裙子，
# 上衣被当成「没变的部分」省略掉。每格生图都是独立提示词、模型没有记忆，
# 省掉的层就真的消失——上半身空着，或者它自己补一件完全不相干的衣服。
# 量化（comics/ 下 175 份 ≥10 格稿）：82 处丢层，全篇后 1/3 占 41 处、前 1/3
# 只有 9 处。不是不懂规范（「三·补 A」写着每格写全），是长稿记忆衰减。
#
# 判据故意做得**很松**：只报「上一格这一桶有、这一格整桶空」。同桶里换一件
# （`white shirt` → `sailor uniform`）不报，特写拍不到的桶不报，写了动作词
# 或把衣服挂到别处的格也不报——宁可漏，不要用一堆误报把稿子反复打回。

_OUTFIT_ACCESS = frozenset((
    "collar", "ribbon", "tie", "bowtie", "belt", "scarf", "neckerchief",
    "hairband", "glasses", "sunglasses", "earphones", "headphones", "headset",
    "necklace", "earrings", "choker", "brooch", "watch", "bag", "backpack",
    "satchel", "handbag", "purse", "briefcase", "umbrella", "gloves", "mittens",
))
_OUTFIT_TOP = frozenset((
    "shirt", "blouse", "sweater", "cardigan", "vest", "jacket", "coat",
    "hoodie", "uniform", "dress", "sailor", "clothes", "outfit",
    "camisole", "tank", "tshirt", "kimono", "yukata", "apron", "jersey",
))
_OUTFIT_BRA = frozenset(("bra", "bikini"))
_OUTFIT_BOTTOM = _BOTTOM_WORDS | frozenset((
    "panties", "underwear", "bloomers", "leggings", "pajamas"))
_OUTFIT_FEET = _FOOTWEAR_WORDS | _LEGWEAR_WORDS | frozenset((
    "sock", "stockings", "tabi", "geta"))

# 桶的中文名 + 词表。顺序即报错顺序：上装最先——它是实测丢得最多的一桶。
_OUTFIT_BUCKETS = (
    ("上装", _OUTFIT_TOP),
    ("下装", _OUTFIT_BOTTOM),
    ("鞋袜", _OUTFIT_FEET),
    ("内衣", _OUTFIT_BRA),
)

# 「已经不在身上」的短语：挂在臂弯 / 在床上 / 拿在手里 / 掉在地上。
# 命中任意一条就认为这一层已经交代过，不再要求它出现在「身上」。
_OUTFIT_OFF = (
    "on the bed", "on the chair", "on the floor", "on the bench", "on the desk",
    "on the sofa", "on the table", "on the stool", "over her forearm",
    "over her arm", "over one arm", "in her hand", "in her hands", "holding",
    "hanging", "lying", "dropped", "around her ankles", "around her waist",
    "beside her", "beside the", "next to", "under her",
    "sliding down her legs", "lowered to her", "pulled down", "pushed down",
    "half off", "off one shoulder", "at her elbow", "at her elbows",
    "at her waist", "at her feet",
)

# 哪些景别拍不到哪些桶。**按桶细分**：`upper body` 拍不到下装和鞋袜，
# 但上装 / 内衣就在画面里——2026-12-13 实跑逮到：格 06 是 `upper body`、
# 上身只剩 `white lace bra`，整格被「特写豁免」放过，图上还是缺一层。
# `cowboy shot` 能看到大腿，只有鞋袜拍不到（与 `_COMPOSITION_SCOPE` 一致）。
_SHOT_SKIP_BUCKETS = (
    (frozenset(("upper body", "waist up", "from waist up")),
     frozenset(("下装", "鞋袜"))),
    (frozenset(("cowboy shot",)), frozenset(("鞋袜",))),
    (frozenset(("close-up", "close up", "portrait", "bust", "face")),
     frozenset(("上装", "下装", "鞋袜", "内衣"))),
)


def _shot_skip(shots):
    """这一格按景别拍不到的桶名集合。"""
    for tags, buckets in _SHOT_SKIP_BUCKETS:
        if shots & tags:
            return buckets
    return frozenset()

# 动作词：英文短语 + 中文旁白里的动词。有动作就算正常换装，不报丢层。
_OUTFIT_ACTION_RE = re.compile(
    r"\b(pull(?:ing|ed)?|tak(?:e|ing|en)\s+off|remov(?:e|ing|ed)|"
    r"slid(?:e|ing)?|slip(?:ping|ped)?|lower(?:ing|ed)?|unbutton\w*|unzip\w*|"
    r"stepp?(?:ing|ed)?\s+out|kick(?:ing|ed)?\s+off|peel(?:ing|ed)?|"
    r"tug(?:ging|ged)?|lift(?:ing|ed)?|push(?:ing|ed)?\s+(?:down|off)|"
    r"chang(?:e|ing|ed)|undress\w*|strip(?:ping|ped)?)\b"
    r"|脱|换|穿|褪|拿下|摘下|解开|挂在|搁在|放在|丢|踢开|套上|披上",
    re.I,
)


def _outfit_layers(p):
    """一格的衣服分层：返回 ({桶: [tag]}, {已脱/挂起的桶}, 这一格的景别集合)。"""
    on = {name: [] for name, _ in _OUTFIT_BUCKETS}
    off = set()
    shots = set()
    for tag in _scene_tags(p):
        shots.add(tag)
        toks = _tag_tokens(tag)
        if toks & _OUTFIT_ACCESS:
            continue                     # 领子 / 领带 / 腰带 / 包不算一层
        bucket = None
        for name, words in _OUTFIT_BUCKETS:
            if toks & words:
                bucket = name
                break
        if not bucket:
            continue
        if any(f in tag for f in _OUTFIT_OFF):
            off.add(bucket)
        else:
            on[bucket].append(tag)
    return on, off, shots


def outfit_drops(text):
    """跨格丢层：上一格这一桶有衣服、这一格整桶空了，且没有脱衣动作。

    返回 [(格号, 桶名, 上一格那几层的 tag)]。只做检测出清单（交给补正员补标签），
    不是准入闸门。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    prev = None
    for p in panels:
        on, off, shots = _outfit_layers(p)
        skip = _shot_skip(shots)
        if prev is not None:
            # 只看**画面行**有没有动作：旁白里写「她把吊带脱了」不算交代——
            # 生图模型看不到旁白，画面上照样是空着上半身。2026-12-13 实跑
            # 8 格稿逮到：格 06 画面里 `camisole` 没了，旁白写了「吊带也脱了」，
            # 于是整条判据被放过，图上还是缺一层。
            if not _OUTFIT_ACTION_RE.search(p.get("scene") or ""):
                for name, _ in _OUTFIT_BUCKETS:
                    if name in skip:
                        continue
                    if prev.get(name) and not on[name] and name not in off:
                        out.append((p["no"], name, prev[name]))
        prev = on
    return out


# ─── 多人同框（2026-10-12）───────────────────────────────
#
# 用户那一话第 5 格：`2girls` + 两套外貌平铺交叉（`navy pleated skirt` 写了两遍、
# 中间夹着 `brown hair`），动作又是分不出主宾的 `hug` —— 画出来谁抱谁、谁是学姐
# 谁是学妹全乱。用户原话：「很明显的没有写清楚，girl1 是什么，girl2 是什么，
# girl1 拥抱 girl2，然后才是场景」。
#
# 库里没有 `girl1` / `girl2`（实测：`2girls`、`multiple girls` 有），所以「点名」
# 只能走规范第 3 / 5 节那条：**先点名角色、再描述外观**的英语短语。这一半是提示词
# 的活（见规则 16）。代码只兜**算得出来的那一半**：写了 `2girls` 却只凑得出一套
# 外貌 —— 那模型一定画不出两个人，必然有一个消失或变成同一张脸。

# 写了这些就是「一格里有两个人及以上同框」。
_MULTI_PEOPLE = frozenset(("2girls", "multiple girls", "multiple_girls", "2boys"))


def _two_people(tags):
    """这一格是不是**两个人同框**——只用来判断「同名衣物是否合法」。

    2026-10-12 实跑误报：05 格是 `1girl, 1boy`，没被 `_MULTI_PEOPLE` 认成多人，
    于是规范**强制要求**的英语点名句
    `the blonde-haired boy in a black jacket is ... the black-haired girl in a white serafuku`
    里那两件 `jacket`，被 `duplicate_wearables` 平铺计数当成「同一件写了两次」，
    一口气误报 4 条（把一份好剧本判成不合格）。所以「一女一男」「一女+一other」
    也算两人：两人各穿一套时，同名衣物是合法的。
    """
    s = set(tags)
    if _MULTI_PEOPLE & s:
        return True
    return "1girl" in s and ("1boy" in s or "1other" in s)


def _appearance_colors(tags):
    """这一格数得出几个**不同的发色** —— 也就是能分出几套外貌。

    只看含头发 / 发型词的标签，取里面的色词（`black hair` → black、
    `silver-white long hair` → silver / white；`the black-haired girl …` 也算）。
    **瞳色不算**：`blue eyes` 人人都有，拿它计数会把「其实只有一个角色」糊过去
    （同 bare_hair_color 的边界）。
    """
    colors = set()
    for tag in tags:
        low = tag.lower()
        if "hair" not in low and not any(m in low for m in _HAIR_MARKERS):
            continue
        colors.update(w for w in re.split(r"[^a-z]+", low) if w in _HAIR_COLOR_WORDS)
    return colors


def merged_people(text):
    """多人同框却只写得出**一套**外貌的格，返回 [(格号, 人数标签), ...]。

    判据：这一格声明了 `2girls` / `multiple girls`，却数不出两个不同的发色 ——
    说明编剧只写了一个角色的外貌，画面里那第二个人要么不出现、要么和第一个
    长成同一张脸。用户实测的两种表现（2026-10-11）都在这一条线上：04 格
    「青梅整个消失、哭的人变成了我」、05 格「两个人分不清谁是谁」。

    局限：两个角色**同发色**时（双胞胎式）会误报。本项目每一话都用发色区分
    角色（黑长直 / 棕短发 / 银发），所以这条足够用；真遇到同发色的剧本，
    把这条判据当提示看，别当铁律。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        tags = _scene_tags(p)
        multi = _MULTI_PEOPLE & set(tags)
        if not multi:
            continue
        if len(_appearance_colors(tags)) >= 2:
            continue
        out.append((p["no"], sorted(multi)[0]))
    return out


# ─── V3 专属判据（2026-12-06 随逐格换人引入，2026-12-08 并入 pov_v3）───
#
# 逐格换人这一档，画面里永远只有一个人，**所以「两个人」这件事不体现在人数
# 标签上**——模型很可能老老实实写 `1girl, solo`，却把两位女主的头发 / 瞳色
# 都塞进同一串。这类格用人数标签查不出来，只能数「这一格有几套外貌」。
def mixed_leads(text):
    """一格没声明双人、却数得出两套发色的格 → [(格号, 发色们), ...]。

    判据：这一格**没有** `2girls` / `multiple girls`，却出现 ≥2 个不同的发色词
    （`black hair` + `blonde hair`）= 两位女主被塞进了同一个画面。第六档的
    核心就是「一格一人」，这种格画出来必然是两个人、或者一个人长成两个人。

    局限与 `merged_people` 同源：同发色的两位女主会漏报。本项目每一话都用
    发色区分角色，实用上够了。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        tags = _scene_tags(p)
        if _MULTI_PEOPLE & set(tags):        # 双人档的合法写法，交给 merged_people
            continue
        colors = _appearance_colors(tags)
        if len(colors) >= 2:
            out.append((p["no"], " / ".join(sorted(colors))))
    return out


# 「第二个人混进这一格」的短语信号。`_appearance_colors` 只数含 hair 的标签，
# 拦不住把第二人写成「blonde girl beside her」这种——2026-12-06 第六档首跑
# 实测：06 格就是靠 `blonde girl beside her` 把闺蜜塞进来的，人数标签还老实
# 写着 `1girl, solo focus`，只有短语能抓到。
_EXTRA_PERSON_RE = re.compile(
    r"another\s+(?:girl|woman|boy|person|figure)"
    r"|second\s+(?:girl|woman|boy|person)"
    r"|(?:girl|woman|boy|person)\s+(?:beside|next to|behind|in front of)\s+her"
    r"|beside\s+her\b|next\s+to\s+her\b"
    r"|another\s+one\s+(?:beside|behind|next)"
    r"|also\s+being\s+\w+", re.I)


def extra_person(text):
    """没声明双人、却用短语把第二个人写进画面的格 → [(格号, 命中的短语), ...]。

    这是 `mixed_leads` 的补集：那个查「两套发色」，这个查「另一个人的短语」。
    两者都指向同一个错误——这一档一格只能有一个人。命中的写法举例：
    `blonde girl beside her`、`another girl behind her`、`also being patted`。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        if _MULTI_PEOPLE & set(_scene_tags(p)):   # 双人档的合法写法
            continue
        for tag in _scene_tags(p):
            if _EXTRA_PERSON_RE.search(tag):
                out.append((p["no"], tag))
                break
    return out


# `人物:` 行里的分隔符——写了两个名字就是两个女主同框。
_WHO_SPLIT_RE = re.compile(r"[、,，/／+＋]|和|与|跟")


def who_multi(text):
    """`人物:` 一行写了两个及以上名字的格 → [(格号, 那一行原文), ...]。

    第六档每格必须只有一个名字（空镜写「无」）。这一行不进 prompt，是纯结构
    声明，所以这里能判得很硬：分隔符一切，数出 ≥2 个名字就是写错了。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        who = (p.get("who") or "").strip()
        if not who:
            continue
        names = [x.strip() for x in _WHO_SPLIT_RE.split(who) if x.strip()]
        if len(names) >= 2:
            out.append((p["no"], who))
    return out


def who_missing(text):
    """第六档里没写 `人物:` 行的格号列表。

    这一行是「这一格是谁」的唯一结构证据：缺了它，校验就没法把外貌和角色对上，
    补正员也不知道该照哪一段名册改。空镜必须写 `人物: 无`——**留空不行**，
    留空和「忘了写」在解析上长得一模一样。
    """
    _, panels = comic.parse_script_text(text)
    return [p["no"] for p in panels if not (p.get("who") or "").strip()]


# 需求里每个女主都是一段「设定：」——用它的段数当名册人数，比解析角色名稳
# （角色名那一行会带 emoji、序号、加粗符，清洗容易出错；设定段是硬格式）。
_BRIEF_SETTING_RE = re.compile(r"^\s*设定\s*[:：]", re.M)
_BRIEF_NAME_CLEAN_RE = re.compile(r"[^\u4e00-\u9fa5A-Za-z]")


def _roster_from_brief(brief):
    """从需求里抽女主名册：`设定：` 上一行就是她的名字。抽不出返回 []。

    例：
        主角：
        👧 妹妹
        设定：黑发双马尾……
        👩‍🦱 妹妹闺蜜
        设定：金发双马尾……
    返回 ["妹妹", "妹妹闺蜜"]。
    """
    lines = [l.strip() for l in (brief or "").splitlines()]
    names = []
    for i, line in enumerate(lines):
        if not _BRIEF_SETTING_RE.match(line) or i == 0:
            continue
        name = _BRIEF_NAME_CLEAN_RE.sub("", lines[i - 1]).strip()
        # 上一行是空 / 是别的字段名（主角、剧情…）就说明这个名册段没有名字
        if not name or name in ("主角", "视角", "剧情", "设定"):
            continue
        names.append(name)
    return names


def who_coverage(brief, text):
    """名册里**一次都没在画面里出场**的女主 → [名字, ...]。

    这是第六档最容易翻车的地方，2026-12-06 首跑实测：模型把「每格只有一个人」
    执行得太彻底——六格全给了妹妹，闺蜜从头到尾只活在旁白里（「金发的那位凑了
    上来」），整话等于只有一个人，翻页换人的效果完全没了。

    名册抽不出来（旧格式一句话需求）就跳过这条：宁可漏报，不能拿猜出来的名单
    去判不合格。
    """
    roster = _roster_from_brief(brief)
    if len(roster) < 2:
        return []
    _, panels = comic.parse_script_text(text)
    seen = " ".join((p.get("who") or "") for p in panels)
    return [n for n in roster if n not in seen]


# 需求里出现这些词就是**女女向 / 百合**：「我」是女性，第一人称视角必须写
# `female_pov` 而不是 `pov`（`pov` 的先验是男性第一人称）。
_FEMALE_POV_HINTS = re.compile(r"百合|女女|女同|性转|yuri|gl\b", re.I)


def female_pov_missing(text, brief):
    """女女向剧本用了 `pov` 却没写 `female_pov` 的格 → [(格号, "pov"), ...]。

    2026-10-12 用户实报：「剧本明确了是百合向，但是第一人称却是男生的手」。
    根因：`pov` 这个标签的先验就是**男性第一人称**，而规则 14 又不许「我」的
    人和服饰入画 —— 视角方的性别**没有别的出口**，只能靠 `female_pov` 说出来。

    判据必须读 `brief`：视角方的性别是剧情事实，代码算不出来（同一段
    `pov, pov hands` 在「妹妹的哥哥」那话里是**对的**，在百合话里就是错的），
    只能从需求里认。跟 `invented_names` 一样是可选判据，`brief` 不传就跳过。
    已知局限：只认关键词，需求用别的方式表达女女向（「两个女孩的故事」）认不出。
    """
    if not _FEMALE_POV_HINTS.search(brief or ""):
        return []
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        tags = set(_scene_tags(p))
        if "pov" in tags and not (_POV_FEMALE & tags):
            out.append((p["no"], "pov"))
    return out


# 「视角:」行里的性别词。命中男词=视角方是男性 → 全篇 `pov`；女词 → `female_pov`。
# 两边都不中（视角行缺失 / 写的是「我」这类认不出性别的词）→ 跳过，不猜。
_POV_MALE_WORDS = ("哥哥", "弟弟", "爸爸", "父亲", "叔叔", "舅舅", "爷爷",
                   "外公", "男人", "少爷", "男孩", "老公", "男友", "帅哥")
_POV_FEMALE_WORDS = ("姐姐", "妹妹", "妈妈", "母亲", "阿姨", "姑妈", "婶婶",
                     "奶奶", "外婆", "姥姥", "女人", "小姐", "女孩", "女友")

_VIEWER_LINE_RE = re.compile(r"^\s*视角\s*[:：]\s*(.+?)\s*$", re.M)


def pov_direction(brief, text):
    """需求「视角:」行声明的性别和画面视角标签侧对不上 → [(格号, 错标签), ...]。

    2026-10-12《雨夜公交站》实测：需求明明是哥哥视角（哥哥和妹妹躲雨），
    编剧全篇自作主张写 `female pov`。方向一错整话作废，而 `pov_mixed` 只能抓
    「一半一半」，抓不住「全篇统一地错」——用户拍板需求里手写「视角:」行，
    这里拿它当权威对账。

    声明的性别认不出（没写视角行 / 写的是「我」这类词）→ 返回空，不猜。
    只做检测出清单，不是准入闸门。
    """
    m = _VIEWER_LINE_RE.search(brief or "")
    if not m:
        return []
    line = m.group(1)
    if any(w in line for w in _POV_MALE_WORDS):
        wrong = _POV_FEMALE                # 男视角却写 female pov
    elif any(w in line for w in _POV_FEMALE_WORDS):
        wrong = frozenset(("pov",))        # 女视角却写 pov
    else:
        return []
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        ts = set(_scene_tags(p))
        if wrong & ts:
            out.append((p["no"], sorted(wrong & ts)[0]))
    return out


# ─── 发色 / 凭空人名（2026-10-11 十轮）───────────────────
#
# 这两条都是「补正 AI」暴露出来的：用干净上下文 + 规范全文真跑一轮补正，强模型
# （deepseek-v4-pro）确实补上了发色，但**顺手塞进了 `Izumi Sagiri`**——那是规范
# 第 74 行示例里的角色名，被它当素材抄了。三个补正稿跑 check() 全部 ok=True，
# 说明原有五条判据一条都兜不住。于是补这两条。
#
# 发色这条的另一半故事：规范第二节（L55 / L63）明写「发色、发型、瞳色、发饰
# **必须写死**」，编剧 AI 却三格全漏（只写 `twintails, blue eyes`）——**同一个
# 要求在提示词里、在规范里都写了，两道 AI 都漏**。只有代码能兜住。

# 画面里出现这些词，就说明这一格画了头发 → 必须有发色。
_HAIR_MARKERS = (
    "hair", "twintail", "twin_tail", "twin tail", "ponytail", "bangs", "braid",
    "hime_cut", "hime cut", "bob_cut", "bob cut", "ahoge", "drill",
)

# 色词表（**发色专用**）。**故意不含 `dark`／`light` 这类不是颜色的修饰**——
# `dark eyes` 会被误判成「写了颜色」。
#
# ⚠️ 2026-12-08 改名：这份原来也叫 `_COLOR_WORDS`，和上面第 401 行给**衣物**用的
# 那份撞名。模块级同名变量后写的覆盖先写的 —— 于是 `bare_wearables()` 拿到的是
# 这张窄表，`cream loose hoodie` / `beige …` / `ivory …` 这些明明写了颜色的，
# 全被误报成「没写颜色」，白打回一稿。
# 两张表用途不同（衣物要宽：cream/beige/khaki 都要算；发色要窄：dark/light 不能算），
# 只能各起各的名字，不能共用一个变量。
_HAIR_COLOR_WORDS = frozenset((
    "black", "brown", "blonde", "blond", "silver", "silver-white", "white", "pink",
    "red", "crimson", "blue", "purple", "violet", "green", "grey", "gray",
    "orange", "gold", "golden", "ash", "auburn", "crimson", "navy", "turquoise",
    "lilac", "platinum", "rose", "yellow", "aqua", "teal", "mint", "lavender",
))

# 专有人名：两个及以上首字母大写的词（`Izumi Sagiri`）。故意只认这种形态——
# danbooru 下划线式（`izumi_sagiri`）没法和 `white_earphones` 这类正常写法区分，
# 会造成误报，所以不认。见 invented_names 的说明。
_NAME_RE = re.compile(r"\b([A-Z][a-z]{1,})(?:[ _]([A-Z][a-z]{1,}))+\b")


def _has_color_word(tag):
    """这个标签里有没有色词（按词判，不看子串——`silver` 不能被 `silverware` 骗过）。"""
    for w in re.split(r"[^A-Za-z\-]+", tag):
        if w.lower() in _HAIR_COLOR_WORDS:
            return True
    return False


def bare_hair_color(text):
    """找「画了头发却没写发色」的格，返回 [(格号, 触发它的发型标签), ...]。

    为什么能代码判：规范第二节把发色列为**必须写死**的项（模型每格独立生成、
    没有记忆，不写死就会黑发绿发来回变），而发型标签一旦出现就说明这一格画了
    头发。判据取**两者同现**：格里有发型标签、却没有任何「色词 + 头发/发型」的
    标签 → 报。

    两个刻意的边界：
      - 一格**完全没提头发**时不报（可能是背影、剪影、只画手的 POV 格），
        报它是误伤。
      - `blue eyes` 不算「写了发色」——所以判据要求色词和头发/发型词出现在
        **同一个标签**里（`black hair`、`silver-white long hair`、`blonde
        twintails` 都算），否则 `blue eyes` 会永远把这条判据糊过去。
    """
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        tags = _scene_tags(p)
        hairish = [t for t in tags
                   if any(m in t.lower() for m in _HAIR_MARKERS)]
        if not hairish:
            continue                                  # 没画头发，不报
        if any(_has_color_word(t) for t in hairish):
            continue                                  # 有发色了
        out.append((p["no"], hairish[0]))
    return out


def invented_names(text, allowed):
    """找「`allowed` 里没有的专有人名」，返回 [(格号, 人名), ...]。

    `allowed` 传**原始需求 + 编剧原稿**拼起来的文本。用途有两处：
      - 补正稿：不许凭空多出角色（实测 `Izumi Sagiri`）；
      - 编剧稿：编剧同样可能抄规范示例里的角色名，而且是同一批示例。

    为什么读名字而不读「标签在不在库里」：角色名本来就千奇百怪、库里查不到是
    常态（规范也说库只是参考），拿库当白名单会把合法角色名全部误杀。改成**相对
    需求与原稿**判：需求里你写了这个名字，原稿里有的名字，都放行；凭空冒出来的
    才报——那一定是抄示例或幻想。

    局限（说清楚，别当它是万能的）：只认 `Izumi Sagiri` 这种 Title Case 形态。
    danbooru 下划线式 `izumi_sagiri` 与 `white_earphones` 这类正常多词标签无法
    区分，认了会大量误报，故不认。
    ⚠️ 因此必须在**原始画面行**上匹配，不能走 `_scene_tags`——`_norm_tag` 会把
    整段小写化（见它的说明），大写形态一归一就没了，判据会永远返回空。
    """
    low = (allowed or "").lower().replace("_", " ")
    _, panels = comic.parse_script_text(text)
    out = []
    for p in panels:
        for m in _NAME_RE.finditer(p["scene"] or ""):
            name = m.group(0)
            if name.lower().replace("_", " ") not in low:
                out.append((p["no"], name))
    return out


# ─── 单行校验：给「扮演的画面行」用（2026-11-08）─────────────
#
# 漫画那边一稿十格，能按格号逐条报；扮演每轮只有**一行** tag，没有分格结构，
# `parse_script_text` 吃不动。这里把它包成一个假的一格剧本再走同一套判据，
# **规则一份、两个入口**，免得扮演这边另写一套慢慢和漫画那边漂移。
#
# 为什么扮演也需要这道校验：演员写的是 Danbooru tag，和漫画剧本同一套语法。
# 实测踩的三个坑（`solo` 配 `pov hands`、`hand around wrist`、`pov` 用在女女向）
# 在漫画那边早就有代码判据了，扮演这边一直没接。

_LINE_POV_HINT = ("pov", "female_pov", "male_pov", "pov_hands", "1other",
                  "disembodied_hand", "disembodied_arm")


def audit_line(text, pov_mode="pov"):
    """校验**一行** tag 串（扮演的画面行）。返回 `[(kind, 标签, 说明)]`。

    只跑和「单行」有关、且不需要跨格上下文的判据：solo 冲突、禁用标签、
    女女向用错视角、视角标签缺失。跨格那几条（配色统一、发饰位置一致、
    两人合并）在这里没有意义，不跑。

    `pov_mode="free"` 时整组停用——和 `collect_issues` 同一个口径。
    """
    from app.features.comic import comic as _comic
    raw = str(text or "")
    parts = [x.strip() for x in raw.split(",") if x.strip()]
    keys = [_db_key(_norm_tag(x)) for x in parts]

    out = []
    if pov_mode in ("pov", "pov_multi", "pov_v3"):
        # ① solo 和第二方身体部位冲突
        if "solo" in keys:
            for k, orig in zip(keys, parts):
                if _has_second_party(k):
                    out.append(("solo_conflict", k,
                                "写了 solo 又要第二方的身体入画，模型会画出畸形的手"))
                    break
        # ② 禁用标签（库里存在但语义错）
        for k, orig in zip(keys, parts):
            if k in _BANNED_TAGS:
                out.append(("banned_tag", k,
                            "没写明是谁的手，会被画成她自己抓自己"))
        # ③ pov hands 却没写 1other —— 那只手没有归属
        if "pov_hands" in keys and "1other" not in keys:
            out.append(("pov_direction", "pov_hands",
                        "有 pov hands 却没有 1other，模型不知道那只手属于谁"))
        # ④ 1other 却没有 pov hands —— 声明了第二方却不说是手
        if "1other" in keys and "pov_hands" not in keys:
            out.append(("pov_direction", "1other",
                        "有 1other 却没有 pov hands，第二方会变成一个完整的人"))
        # ⑤ 女女向写 pov 而不是 female_pov（只在台词里有「我」是女性时才有意义，
        #    这里判不了性别，只提示：two girls 同框时 pov 的先验是男性）
        if "pov" in keys and ("2girls" in keys or "1girl" in keys):
            pass  # 交给契约提示词，不在代码里猜
    return out


def repair_line(text, pov_mode="pov"):
    """按判据**自动修**一行 tag，返回 `(新文本, 改了什么[])`。

    只做「有唯一正确答案」的修改——去掉矛盾词、补齐配对词。
    需要判断的地方（配色、姿态）一律不动，交给人眼或补正 AI。
    """
    issues = audit_line(text, pov_mode=pov_mode)
    if not issues:
        return str(text or ""), []
    parts = [x.strip() for x in str(text or "").split(",") if x.strip()]
    keys = [_db_key(_norm_tag(x)) for x in parts]
    changed = []

    def drop(key):
        nonlocal parts, keys
        keep = [(p, k) for p, k in zip(parts, keys) if k != key]
        if len(keep) != len(parts):
            parts = [x[0] for x in keep]
            keys = [x[1] for x in keep]
            changed.append("去掉 %s" % key)

    def add(key):
        nonlocal parts, keys
        if key not in keys:
            parts.append(key)
            keys.append(key)
            changed.append("补上 %s" % key)

    for kind, tag, _ in issues:
        if kind == "solo_conflict":
            # 有第二方身体就不能要 solo
            drop("solo")
        elif kind == "banned_tag":
            # hand around wrist → 语义等价的正确写法
            drop(tag)
            # 补成库里那种写法（下划线是归一形态，交出去用 Danbooru 的空格形态）
            add("holding another's wrist")
        elif kind == "pov_direction":
            if tag == "pov_hands":
                add("1other")
            elif tag == "1other":
                add("pov_hands")
    return ", ".join(parts), changed


def collect_issues(text, brief="", original="", pov_mode="pov"):
    """把代码判据能发现的问题整理成**结构化清单**，供补正 AI 与界面使用。

    这是 2026-10-11 十轮定下的分工：代码负责「算得出来的事实」，补正 AI 只负责
    「照着清单把字补上」。**不给它清单它会自由发挥**——实测 flash 版补正 AI
    三格各追加一句自己编的 `warm interior bus light`，pro 版则塞进 `Izumi Sagiri`。
    给了清单，它就没有编的空间。

    返回 [{"no": 格号（跨格问题为空）, "kind": 类别, "detail": 一句话}]。
    kind 取值：missing_hair_color / bare_wearable / duplicate_wearable /
    solo_conflict / banned_tag / pov_conflict / pov_missing / pov_mixed /
    pov_direction / merged_people / female_pov / composition_conflict /
    table_scene / invented_name / pov_in_third（只在 pov_mode="third" 下产生）。
    """
    issues = []
    # 非 POV 模式（free / third）：下面 7 条 POV 判据整组停用（2026-10-22 用户拍板）。
    # 它们都以「全篇第一人称」为前提，模式换了前提就没了。其余判据照旧。
    no_pov = pov_mode not in ("pov", "pov_multi", "pov_v3")

    def _add(kind, pairs, detail, by_tag=True):
        for no, tag in pairs:
            issues.append({"no": no, "kind": kind, "tag": tag,
                           "detail": detail % tag})

    _add("missing_hair_color", bare_hair_color(text),
         "「%s」这一格画了头发却没写发色，规范要求发色必须写死"
         "（例：`black hair`、`silver-white long hair`）")
    for no, msg in (() if pov_mode != "pov_v3" else table_scene_composition(text)):
        issues.append({"no": no, "kind": "table_scene", "tag": msg,
                       "detail": "餐桌戏构图不合格（%s）：面对面的餐桌戏只能是"
                                 "「只到腰 + 桌子占掉下半幅」。补 `upper body` 和 "
                                 "`waist up`（两个都要写），桌子写成 `<材质> table "
                                 "filling the entire bottom half of the frame`；"
                                 "**所有腿部词一律删光**（`legs` / `knees` / "
                                 "`thighs` / `closed legs` / `knees together` / "
                                 "`sitting upright`）——写了腿的模型就会去画腿，"
                                 "这是露腿的直接原因，不是解决办法" % msg})
    if pov_mode == "third":
        # 这一档的跑偏（还留着 pov / pov hands / 1other）交给补正 AI 改：
        # **不判不合格、不回炉**——回炉会白烧一稿，而补正本来就要跑一遍。
        for no, tag in pov_tags_in(text):
            issues.append({"no": no, "kind": "pov_in_third", "tag": tag,
                           "detail": "这一话要求第三人称，这一格却还写着 `%s` —— "
                                     "把机位改成旁观：删掉 pov 系标签，人数写 "
                                     "`1girl, 1boy`（单人特写写 `1girl, solo`），"
                                     "手写清归属（`his hand`）" % tag})
    for no, tag in bare_wearables(text):
        issues.append({"no": no, "kind": "bare_wearable", "tag": tag,
                       "detail": "「%s」只有类别名、没写颜色，要写成"
                                 "「颜色 + 款式/物件」（例：`white %s`）" % (tag, tag)})
    for no, cat in duplicate_wearables(text):
        issues.append({"no": no, "kind": "duplicate_wearable", "tag": cat,
                       "detail": "这一格把「%s」写了两次（是同一件东西），"
                                 "合并成一个标签、颜色写在里面" % cat})
    for no, tag in (() if no_pov else solo_conflicts(text)):
        issues.append({"no": no, "kind": "solo_conflict", "tag": tag,
                       "detail": "这一格写了 `solo` 又要求第二方入画，把 `solo` "
                                 "换成 `solo focus` 并补 `1other`（**不许写 "
                                 "`1boy`**）"})
    for no, tag in banned_tags(text):
        issues.append({"no": no, "kind": "banned_tag", "tag": tag,
                       "detail": "`%s` 语义错（没说清是谁的手），换成 "
                                 "`holding another's wrist`" % tag})
    for no, tag in (() if no_pov else pov_conflicts(
            text, allow_multi=(pov_mode == "pov_multi"))):
        issues.append({"no": no, "kind": "pov_conflict", "tag": tag,
                       "detail": "画面里只允许女主一个人：男性角色是观众本人扮演"
                                 "的，只能以手入画（`pov hands` + 动作标签），"
                                 "删掉「%s」" % tag})
    for no, tag in (() if no_pov else merged_people(text)):
        issues.append({"no": no, "kind": "merged_people", "tag": tag,
                       "detail": "这一格写了 `%s`（两个人同框）却只写得出**一套**"
                                 "外貌：两个人的发型 / 瞳色 / 服饰要分开各写一套，"
                                 "并用一句英语短语点名谁是谁、谁对谁做" % tag})
    for no, tag in (() if no_pov else female_pov_missing(text, brief)):
        issues.append({"no": no, "kind": "female_pov", "tag": tag,
                       "detail": "这一话是女女向（百合），「我」是女性：把 `pov` "
                                 "换成 `female_pov`（`pov` 默认画出一只男人的手）"})
    for no, tag in (() if no_pov else pov_missing(text)):
        issues.append({"no": no, "kind": "pov_missing", "tag": tag,
                       "detail": "这一格没写视角标签：全篇默认第一人称 POV，"
                                 "补 `pov`（女女向补 `female_pov`）"})
    for no, tag in (() if no_pov else pov_mixed(text)):
        issues.append({"no": no, "kind": "pov_mixed", "tag": tag,
                       "detail": "这一格的视角标签和整话其他格混用了（`pov` 与 "
                                 "`female_pov` 不许一半一半）：读需求确认镜头后"
                                 "的「我」是男是女，把「%s」统一成另一种" % tag})
    for no, tag in (() if no_pov else pov_direction(brief, text)):
        issues.append({"no": no, "kind": "pov_direction", "tag": tag,
                       "detail": "需求「视角:」行声明的性别和这一格的「%s」对不上："
                                 "按视角行改——男性视角全篇 `pov`，女性视角全篇 "
                                 "`female_pov`（`pov` 的先验是男性第一人称）" % tag})
    for no, comp, tag in composition_conflicts(text):
        issues.append({"no": no, "kind": "composition_conflict", "tag": tag,
                       "detail": "这一格构图是 `%s`（拍不到那个部位），却写了 "
                                 "`%s`：画里的人没有这个部位，模型只能把它塞"
                                 "给镜头（观众），画面会崩坏（2026-10-12 实测："
                                 "upper body 配 white sneakers，画面下角长出"
                                 "一双不属于任何人的鞋）。**把构图改大**"
                                 "（`%s` → `cowboy shot` 或 `full body`）——"
                                 "**不许删 `%s`**：同一人的服饰每格必须一致，"
                                 "删一件就是让她凭空换装（2026-10-12 实测："
                                 "close-up 格删掉 navy pleated skirt，下一格"
                                 "裙子直接从人身上消失）" % (comp, tag, comp, tag)})
    # 凭空人名：allowed 用「需求 + 原稿」，所以只有**补正稿新增**的人名会被报。
    for no, name in invented_names(text, (brief or "") + "\n" + (original or "")):
        issues.append({"no": no, "kind": "invented_name", "tag": name,
                       "detail": "画面里出现了「%s」，但原始需求和编剧原稿里都"
                                 "没有这个名字——**删掉它**" % name})
    if pov_mode == "pov_v3":
        # V3：V2 那两条照旧（画外第三方仍只走旁白），再加「一格一人」的结构判据。
        # 这三条都只看 `人物:` 行与外貌串，不猜语义。
        for no, name in offstage_bubbles(text):
            issues.append({"no": no, "kind": "offstage_bubble", "tag": name,
                           "detail": "「%s」不在这一格画面里，不许写气泡——这句"
                                     "改成 `标签:` 旁白转述（名字当前缀会被原样"
                                     "印到图上）" % name})
        for no, tag in other_without_hands(text):
            issues.append({"no": no, "kind": "stray_other", "tag": tag,
                           "detail": "这一格写了 `%s` 却没有 `pov hands`：要么把"
                                     "「我」的手真的写进画面，要么删掉退回 "
                                     "`1girl, solo`" % tag})
        for no, colors in mixed_leads(text):
            issues.append({"no": no, "kind": "mixed_lead", "tag": colors,
                           "detail": "这一格同时写了 %s 两套发色，却没声明双人——"
                                     "两个女主被塞进同一个画面了。只留 `人物:` "
                                     "那一位的外貌，另一位从这一格里全部删掉"
                                     "（她只活在旁白里）" % colors})
        for no, who in who_multi(text):
            issues.append({"no": no, "kind": "who_multi", "tag": who,
                           "detail": "`人物: %s` 写了不止一位——这一档一格只画"
                                     "一个人，把这一格拆成两格，或删掉不在画面"
                                     "里的那位" % who})
        for no, tag in extra_person(text):
            issues.append({"no": no, "kind": "extra_person", "tag": tag,
                           "detail": "这一格用「%s」把另一个人写进了画面——这一档"
                                     "一格只有一位女主，把这个短语删掉，另一位"
                                     "的事写进 `标签:` 旁白" % tag})
        for name in who_coverage(brief, text):
            issues.append({"no": "", "kind": "who_coverage", "tag": name,
                           "detail": "「%s」在整话里一次都没出场——她只活在旁白"
                                     "里。名册里的每一位都要真的成为某一格的"
                                     " `人物:`，否则翻页换人就不成立" % name})
        for no in who_missing(text):
            issues.append({"no": no, "kind": "who_missing", "tag": "人物",
                           "detail": "这一格没写 `人物:` 行。补上这一格画面里"
                                     "是谁（名册里的名字）；空镜写 `人物: 无`"})
    return issues


# ─── 备选记录的抽取与归位 ───────────────────────────────

_NOTE_RE = re.compile(r"^\s*(?:备选|备选记录|候选)\s*[:：]\s*(.+?)\s*$")


def _extract_notes(text):
    """抽走所有 `备选:` 行，返回 (干净的剧本文本, 备选行列表)。

    必须在 parse / 校验 / 落盘之前调用（见模块说明：留下会被当续行吃掉）。
    """
    kept, notes = [], []
    for line in (text or "").splitlines():
        m = _NOTE_RE.match(line)
        if m:
            notes.append(m.group(1).strip())
        else:
            kept.append(line)
    return "\n".join(kept).strip(), notes


def _place_notes(text, notes):
    """把备选行插到「第一个 `## NN` 之前」。

    只能放这个位置：`parse_script_text` 在头部（还没遇到第一格时）只认标题和
    任务号，其余行**直接忽略**——格内任何位置都会被当续行拼进上一个字段。
    """
    if not notes:
        return text
    # 同一格会把同样的备选写两遍（实测常见），保序去重
    notes = list(dict.fromkeys(notes))
    lines = (text or "").splitlines()
    # 已经自带 [xxx] 前缀的（如 [警告]）原样用，其余按备选记录编号——
    # 不判断就会叠成 `[备选] [警告] …`（实测踩过）。
    block = [(n if n.startswith("[") else "[备选] " + n) for n in notes] + [""]
    at = next((i for i, ln in enumerate(lines) if _PANEL_LINE_RE.match(ln)), None)
    if at is None:                            # 没有格子（理论上校验会先拦下）
        return "\n".join(lines + [""] + block).strip()
    head = lines[:at]
    while head and not head[-1].strip():
        head.pop()
    return "\n".join(head + [""] + block + lines[at:]).strip()


_PREAMBLE_HEAD_RE = re.compile(r"^\s*#")


# 「状态账本」三行（2026-10-26）。编剧动笔前先写这三行再写分镜，用来防跨格穿帮：
# 脱了外套下一格又穿回去、扫帚凭空消失、被抱着下一格已经瘫在墙角。
#
# 模型偶尔写成 `账本：服饰：…` / `【账本】-服饰: …`，所以只认「账本」+ 分隔符 +
# 三类关键词，其余行一概不动（宁可漏抽，也不要把正文吃掉）。
_LEDGER_LINE_RE = re.compile(
    r"^\s*[【\[]?\s*(?:状态)?账本\s*[】\]]?\s*[-－—–:：]\s*"
    r"(服饰|道具|位置)\s*[:：]\s*(.*)$")


def _extract_ledger(text):
    """抽走「状态账本」三行，返回 (剩下的正文, ["服饰：…", "道具：…", …])。

    必须在 `_strip_preamble` **之前**调：账本按要求写在 `# 标题：` 前面，而
    `_strip_preamble` 会把第一个 `#` 之前的内容整段砍掉，晚一步就丢了。

    账本不参与校验（`check` 只看格子），也不进生图提示词；抽出来的行由
    `_place_notes` 放回剧本头部当备注——作者确认剧本时能一眼看到服饰 / 道具 /
    位置的轨迹，补正和修订也会把它当头部忽略（`parse_script_text` 只认第一个
    `## NN` 之后的格子）。
    """
    if not text:
        return text, []
    kept, ledger = [], []
    for ln in text.splitlines():
        m = _LEDGER_LINE_RE.match(ln)
        if m:
            item = (m.group(1) + "：" + m.group(2)).strip()
            if item not in ledger:
                ledger.append(item)
            continue
        kept.append(ln)
    if not ledger:
        return text, []
    return "\n".join(kept), ledger


def _with_ledger(notes, ledger):
    """把账本行挂到备选记录前面（同进剧本头部注释区）。"""
    if not ledger:
        return notes
    return ["[账本] " + x for x in ledger] + list(notes)


def _strip_preamble(text):
    """砍掉剧本开头的碎碎念，从第一行 `#`/`##` 起算。

    模型交卷前爱先来一句自言自语，实测原话：
    「剧本已足够：用 `grabbing another's arm`（抓他人手臂…），配 `from side`…」
    这句留在 script.md 里很脏，而它在第一个 `## 01` 之前本来就会被解析器忽略
    ——所以剥掉它不影响契约，只是让交出去的文件干净。
    """
    lines = (text or "").splitlines()
    for i, ln in enumerate(lines):
        if _PREAMBLE_HEAD_RE.match(ln):
            return "\n".join(lines[i:]).strip()
    return (text or "").strip()


# ─── 提示词 ─────────────────────────────────────────────

def _spec_text():
    """Anima 提示词规范全文（每次现读，改文件不用重启）。"""
    path, err = resolve_in_skills(_SPEC_REL, allow_absolute=True)
    if err or not path or not os.path.isfile(path):
        log.warning("规范文件读不到（%s）：%s", _SPEC_REL, err or "文件不存在")
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# ─── 自由视角模式：把规范里的「唯一 POV」章节裁掉（2026-10-22）──
#
# ⚠️ 只靠 system 里加一句「第十一节本次不作数」压不住——9B 类模型处理不了自相
# 矛盾的规则，大模型也常在两段里各听一半（实测常态）。所以按**代码切片**：注入
# 前把规范里限定「全篇第一人称、不许双人」的部分整段删掉，模型根本看不到它。
#
# 裁两处，因为规范里说了两遍：
#   ① 第十一节「镜头人称：全篇第一人称 POV」（含表 + 为什么），从标题到第十二节前；
#   ② 第十二节「特别强调」第 7 条（三行总结）。
# ⚠️ 用正则切标题，用户改规范时如果标题变了会切不中——**只记日志、不抛错**，
# 让提示词带着原文跑（宁可多一条限制，也不能把编剧挂掉）。这是检测式，不是闸门。
_POV_SECTION_RE = re.compile(r"\n## 十一、镜头人称.*?(?=\n## 十二、)", re.S)
_POV_SUMMARY_RE = re.compile(r"\n7\. \*\*全篇第一人称 POV\*\*.*?(?=\n\nAI 的唯一任务)", re.S)
# 第九节「常见错误对照」里那一行：拿「03 格写了 1girl, 1boy」当反例。自由模式下
# 双人同框正是要写的东西，留着这一行等于在规范里埋一条反向指令。
_POV_ERROR_ROW_RE = re.compile(r"\n\| 01/02 格 `pov hands`[^\n]*")
_POV_CUTS = (_POV_SECTION_RE, _POV_SUMMARY_RE, _POV_ERROR_ROW_RE)


def _strip_pov_sections(text):
    """从规范全文里删掉「唯一 POV」那三处，返回 (新文本, 删了几处)。"""
    if not text:
        return text, 0
    cut = 0
    for rex in _POV_CUTS:
        text, n = rex.subn("", text)
        cut += n
    if cut < len(_POV_CUTS):
        log.warning("[非 POV 模式] 规范里只切到 %d 处 POV 章节（应为 %d）——"
                    "comic_spec.md 的标题可能改过了，检查 _POV_*_RE",
                    cut, len(_POV_CUTS))
    return text, cut


def _story_spec_text(pov_mode="pov"):
    """《连续剧情提示词生成规范》全文（`app/comic_spec.md`，每次现读）。

    复用 `comic_writer._spec_text()`：同一份文件只该有一处读取逻辑，用户在
    comic_writer 那边改了路径/编码，这里跟着走。读不到不能让编剧挂掉——规范
    是增强，硬规则段还在。

    只要不是 pov（free / third）就把「全篇第一人称 POV」的三处章节裁掉（见上方
    说明）——两种非 POV 模式都要回到规范原本的能力：单人与**男女双人**都写。
    `pov_v3` 是 V2 与逐格换人的合并档，**不裁**，在其后追加 V2 章 + V3 章。
    """
    try:
        text = comic_writer._spec_text()
    except OSError:
        log.warning("连续剧情规范读不到（%s）", comic_writer._SPEC_PATH)
        return ""
    if pov_mode == "pov_v3":
        # V3 = V2 章 + 名册章 一并给出（V2 那章是 V3 的放宽对象，补正员要知道
        # 放宽的是哪一条、没放宽的是哪几条）。全部 POV 章节原样有效。
        return (text.rstrip() + "\n\n" + _SPEC_POV_V2 + "\n\n"
                + _SPEC_POV_SWITCH + "\n")
    if pov_mode in _K2_MODES:
        # krea2 档：POV 那几章通篇是 `pov` / `pov hands` / `1other` 这类标签指令，
        # 和「整段英文句子」的写法直接对撞，所以按非 POV 口径先裁掉（裁法复用
        # free / third 那条老路，不新写一份），再追自己的一致性章。内容版块
        # （场景 / 服饰颜色 / 灯光氛围 / 跨格状态）原样保留——那些与写法无关。
        text, _ = _strip_pov_sections(text)
        return text.rstrip() + "\n\n" + _K2_SPEC_CHAPTER + "\n"
    if pov_mode != "pov":
        text, _ = _strip_pov_sections(text)
        # 2026-12-01：多角色档在裁掉单人章节后，补一段专门讲双人编排的规范，
        # 不然规范里一句「画面只有一个人」的残留都会跟新规则打架。
        if pov_mode == "pov_multi":
            text = text.rstrip() + "\n\n" + _SPEC_POV_MULTI + "\n"
    return text


# POV 多角色档专用的规范补充章（接在《连续剧情规范》全文后面）。
_SPEC_POV_MULTI = """## 十一·M  POV 第一人称 · 多角色（两位女主同框）

> 2026-12-01 新增的第四档。**画面里可以同时出现两位女主**；男性角色（「我」）
> 依然永不入画，只有手。以下每一条都是实测跑出来的，别凭感觉改。

### 1. 人数与标签
- 两位女主：`pov, 2girls`（「我」是女性时 `female_pov, 2girls`）。
- 「我」的手也入画：`pov, 2girls, 1other` + `pov hands` + 手部动作标签。
- **`solo` 一律不写**（与 2girls 矛盾）；`1boy` / `2boys` 一律不写。
- 三位以上本档不支持。

### 2. 站位：左右锁死
- 每格用 `on the left, ...` / `on the right, ...` 把两人分开。
- 「先点名，再说外貌」：`on the left, a blonde girl with ...`。
- 谁在左谁在右，第一格定死，全篇不许换——台词前缀 `（左女）` / `（右女）`
  就是靠这个位置指人的。

### 3. 服饰：各写一段
- 一个人的发色 / 发型 / 瞳色 / 上衣 / 领饰 / 裙子，全写在她自己那一句里。
- 同一件衣物词只属于一个人（除非剧情要求两人同款，要明写
  `both wearing the same ...`）。
- 两套外观平铺成一条 tag 串 = 服饰被平均（实测：两人穿成同款白毛衣 + 红领结）。
- 双马尾写物理位置：`high twintails tied on top of her head` /
  `low twintails hanging over her shoulders`。

### 4. 一格里只有一个主动作
- 说话的人：`she turns her face toward the camera and talks`。
- 听的人：只写静态（`she stays one step back and listens` + 表情 + 视线）。
- 要锁定动作归属，另一个人的手必须写「收起来」：
  `she keeps both hands down at her sides`。
- 别拼精细手势，用有接触的动作：`she grabs the blonde girl's arm`。

### 5. 视线与距离
- 说话的人迈半步（`half a step closer to the camera`），听的人
  `one step further back`。
- 两人**都**要写清看哪儿；不写，视线会一起溜向画面下方。

### 6. 景别
- 对话格统一 `cowboy shot`；不用 `close-up` / `medium shot`（画面一收，
  场景和视线一起丢）。
- 坐姿 + 桌子：`a wooden round table in the immediate foreground at the bottom
  of the frame` + `sitting across the table from the viewer`，两人自然只露
  上半身；别和 `cowboy shot` / `upper body` 同时写（互相打架）。

### 7. 五格节奏（实测最稳）
| 格 | 谁出力 | 写法要点 |
| --- | --- | --- |
| 01 | 左女 | 她贴镜头说话、往镜头半步；右女退后听 |
| 02 | 左女 | 她做一个接触动作（牵/抓/搂）；右女僵住 |
| 03 | 右女 | 换她出力，往镜头逼近质问；左女收手 |
| 04 | 左女 | 回击 + 更近；右女退 |
| 05 | 右女 | 情绪落点，特写允许（这一格才用 close-up） |
"""


# POV V2 档专用的规范补充章（接在《连续剧情规范》全文后面）。
# 与规则段 `_POV_V2_EXTRA` 是同一套口径的两种文体：规则段给编剧当硬规则读，
# 这一章给补正员 / 修订助手当规范读（`_story_spec_text` 注入）。
_SPEC_POV_V2 = """## 十一·V2  POV 第一人称 · 反应向（画外第三方只走旁白）

> 2026-12-05 新增。**它不替换上面的第十一节**：镜头仍然是观众的眼睛，画面里
> 仍然只有女主一个人。变的是「对面那些人怎么处理」。每条都是实测跑出来的。

### 1. 画外第三方不进画面
- 第三方 = 女主与「我」之外的任何角色：许愿者、排队的人、路人、围观群众、
  求婚者。
- `画面:` 里不许出现他们的人数标签（`1boy` / `1other` / `2girls` /
  `multiple girls` / `two people`）、身体部位（手、小短手、脚、头顶、衣角、
  背影）、服饰、动作词。
- 他们要出现在故事里，只有一条通道：`标签1/2/3:` 旁白转述。
- 他们头顶的符号（`￥`、爱心、叹气云）、手里举的东西，同样是旁白信息。

### 2. 台词归属
- 气泡只有 `（女）`（画面里的女主）与 `（我）`（镜头后的观众）两种前缀。
- 第三方说的话写进旁白转述，**不许写成气泡**——名字前缀不在说话人词表里，
  解析会把前缀原样印到图上。
- 女主的台词是对画外事件的反应，不是对画外的人提问。

### 3. 一格一个反应
- 画面 = 姿态 + 表情 + 景别 + 场景；剧情推进交给旁白。
- 每格必须有明确表情标签；连续两格同一个表情 = 剧情零推进。
- 反应向不排斥互动向：需要「我」出手的格，照旧走第十一节的规则 14–20。

### 4. 服饰锚
- 衣服拆成形制件逐件写（上装形制 / 内衬 / 领饰 / 下装 / 袜鞋），每格重复。
- 只写总称（`red mini shrine maiden outfit`）= 模型自由发挥，实测会漂成
  吊带短裙。
- 不许出现 `camisole` / `halter top` / `slip dress` 这类改形制的近义词，
  除非剧本真的换装（换装要有动作格）。"""


# ─── 工具段：查库 / 不查库两版（2026-10-22）──────────────────
#
# 用户要一个「跳过检索」的选项：大模型现在够强，把规则给全，它凭训练里已有的
# Danbooru 标签知识就能写，不必先花十几轮查库。两版工具段二选一填进
# `_SYSTEM_TMPL` 的 `__TOOLS__`：
#
#   _TOOLS_SECTION       默认。教它用 search_tags / read_file / web_search。
#   _NO_SEARCH_SECTION   跳过查库。**必须整段换掉**，不能只把轮次预算改小——
#                        只要提示词里还写着「第一步永远是查库」，模型就会在第一
#                        轮吐一堆 `[[TOOL:...]]`；而跳过模式下工具是关的（轮次
#                        预算 0，第一轮就进强制动笔段），白烧一轮才收敛。
#
# 规范正文、POV 硬规则、格数/气泡长度那些**两版完全一样**：用户要的「把规则
# 给她、她自己就能写」靠的是那些，不是查库流程。
_TOOLS_SECTION = """【你能用的三个工具，以及**怎么调用**】
调用必须写成下面这样一行（可以一次写多行，我会一次性全执行完再回给你）：

[[TOOL:search_tags]]{"query": "抓手腕"}

- **search_tags** —— 查 Danbooru 标签库（32.8 万条，带中文对照）。query 给
  中文名（抓手腕 / 眼泪 / 百褶裙）或英文 tag 名（hand_grab / tears），也可以
  直接给一句话。返回候选列表，每行是「tag 中文名 cat=类别」（4=角色 3=作品
  0=通用 1=画师）。随机抽用
  [[TOOL:search_tags]]{"random": true, "cat": "1", "count": 3}
- **read_file** —— 读 skills/ 里的文件：
  [[TOOL:read_file]]{"path": "anima-tags/references/examples.md"}
- **web_search** —— 联网查角色出处，只在标签库查不到时用：
  [[TOOL:web_search]]{"query": "银狼 出自哪部作品"}

⚠️ **查库只能写成上面的 `[[TOOL:...]]{...}` 格式**。写成「search_tags: 抓手腕」
这样的普通文字，系统看不见、也不会执行——你会白等一整轮（2026-10-11 实测
就是这么错的，29 个查询全成了废文本）。

【第一步永远是查库——先把这一话要用的标签查完，再动笔写剧本】
⚠️ **你有轮次预算，超了系统会强制你动笔（那时工具就关了）。**
- 查库阶段大约 10 轮，之后系统会发一条「查库时间到」并**关闭工具**，逼你用
  手上已经查到的标签动笔。所以：
  - **一轮要批量查**：一次回复里可以写 15~25 行工具调用，别一轮只查 5 个。
  - **同一个词不要查第二遍**：查过的结果就在对话里，回头看一眼就行。
  - **把预算花在不确定的词上**：动作、手部、构图、光照、道具这些最容易踩坑；
    只要有一点点不确定就先查。
- 每个要用的标签都先调 search_tags 查一次。查中文（「抓手腕」「哭泣」）可以，
  直接查英文 tag（hand_grab、tears）也可以；不确定英文叫什么就查中文。
- 库里命中 → 用返回的 tag 名（把下划线换成空格写进剧本）。
- 一个中文名出来几十个候选 → 自己挑最贴合画面的那一个，把**其他候选**记进
  `备选:` 行（见下面「歧义怎么办」）。
- 查不到 → 换个说法再查；换两三次仍查不到，**分两类处理**：
  - **动作 / 属性 / 服饰**：用语义最近的库里标签，**绝不自己造新 tag**。
  - **物件与空间关系**（`on the left side of the red wooden desk`、`beside her right
    knee`、`within her reach`）：这类**本来就不在库里**，直接按英文介词短语写，
    别拿最近的标签去凑——凑出来的标签表达不了方位，模型只会把道具画飘。
- 需要时用 read_file 读完整规范（anima-tags/references/spec.md）与示例
  （anima-tags/references/examples.md）；用 web_search 查某个角色的作品出处。
- **拿不准「标签怎么和句子混着写」→ 读 `ai-prompts/references/hybrid-flow.md`**
  （分工原则：标签管稳定属性，句子管空间关系 / 互动 / 因果，口诀「骨架用 tag，
  血肉用句子」）。**拿不准 Anima 的写法与权重 → 读 `ai-prompts/references/models.md`
  的「## Anima」一节**（三写法都合法、权重 1.5 起步、标签 dropout 不必穷举）。
  这两个文件按需读，别一上来就全读。
"""

# 跳过查库版。三件事必须说死：没有工具 / 立刻出稿 / 标签怎么写。
# 最后一段是补丁：下面硬规则里还散着几句「先查库再写」「写前查库」，那几句在
# 查库模式是对的，这里统一改口，不然模型会以为自己还有工具。
_NO_SEARCH_SECTION = """【这一次**没有工具**，不需要查任何东西，直接写剧本】
- 你**没有**可调用的工具：查不了标签库、读不了 skills/ 里的文件、也上不了网。
  `[[TOOL:...]]{...}` 这类写法一律当废文本丢掉，**一个字都不会执行**——写了
  只会浪费你唯一的一轮机会。
- 规范和示例都已经在下面的规则里给你了。**从第一轮就输出完整剧本**：每一格
  都要有 `画面:` 和 `气泡:`，只输出剧本本身，不要解释、不要围栏。
- 标签靠你自己的知识写：优先用你熟悉的 Danbooru 通用标签（`black hair`、
  `white shirt`、`standing`、`looking at viewer` 这种），写不准时用最直白的
  英文描述词，**不要为了"看起来像标签"生造怪词**。下划线换成空格写。
- 需要给某个标签写备选时，直接凭记忆写 `备选:` 行，不用去核对。
- ⚠️ 下面规则里凡出现「先查库再写」「写前查库」「查库确认」的地方，本次一律
  理解为「凭你已经知道的知识直接写」。
"""

# POV 硬规则段（规则 14–20）原文，从 `_SYSTEM_TMPL` 里抽出来单放（2026-10-22）。
#
# 为什么抽出来：用户要一个「不加 POV 硬性规则」的自由模式——POV 只是**展示形式**
# 的一种，双人同框的机位同样是漫画。抽成常量后 `_system_prompt` 按模式二选一，
# `_pov_rules_text()`（补正员 / 修订助手复用）也还从这一份切，改一处三处同步。
_POV_RULES_SECTION = """【POV 视角硬规则（规则 14–20）开始】
14. **全篇默认第一人称 POV：镜头＝观众的眼睛，画面里永远只有女主一个人。**
   （2026-10-12 用户拍板，没有第三人称格——不要考虑双人同框、多人、旁观机位。）
   - **每一格都必须写视角标签 `pov`**；「我」是女性（百合 / 女女向）时写
     `female_pov`，不是 `pov`——`pov` 默认画男人的手（2026-10-12 用户实报）。
     整话写法要统一：要么全 `female_pov`，要么全 `pov`，不许一半一半。
   - 剧情里的男性角色（黄毛 / 哥哥 / 上司……）是**观众本人扮演的**：他不入画，
     观众通过自己的手（`pov hands`）参与剧情——我们抓她 → `pov hands` +
     `holding another's wrist` 这类；她对着镜头（对我们）做动作 → 用
     `* viewer` 族标签，但**只有「没有落点」的写法安全**：
     `looking_at_viewer`（看镜头）、`reaching_towards_viewer`（伸手）、
     `pointing_at_viewer`（指向我）之类；
     `grabbing viewer` / `hugging viewer` 这种**要碰到我身体的接触类**动作标签
     整族禁写。**指向 / 招手 / 递东西不算接触类**——它们不需要我的身体在场就
     成立，照写 `pointing_at_viewer`，别换成 `pointing_at_another`（那是反方向，
     边界与原因见规则 20）。
   - 「我」永远只以**手或手臂**入画，脸和身体一律不出现；**不许给「我」写
     服饰**（`black hoodie`、`grey pants` 这类词等于在说「画一个穿这些的人」）。
   - 旁白里的「我」必须和画面视角对得上：旁白是「我」的剧情，画面标签里就
     得有 `pov` / `pov hands`（或 `female_pov`）——只有旁白有「我」、画面没有
     视角标签，模型会按第三人称机位渲染（2026-10-12《夜路遇黄毛》实测：
     旁白全是「我」，画面一个 pov 都没写，渲染成旁观机位拍两个人，黄毛被
     画成金发女生、金发蹭上黑发女主）。

15. **`画面:` 里写的外貌永远是女主的，不是「我」的。** 「我」（观众）没有
   外貌、没有服饰——只有手（见规则 14）。
   - 剧情主体是谁（妹妹 / 青梅 / 学姐 / 学妹）→ 写**她**的外貌，**别把「我」
     那套习惯性抄上去**。
   抄上去的后果很具体：模型把画面里唯一的那个人画成「我」，而这一格**该出现的
   那个人整个消失**（2026-10-11 实测：一格要画「青梅红着眼眶」，画面词里却
   只有「我」的黑长直 + 紫眼 + 白水手服，最后哭的人变成了「我」）。
   自检：这一格 `标签:` / `气泡:` 讲的是谁，`画面:` 里的外貌就得是谁的。

16. **画面里永远只有一个人物（女主）。** 如果剧情看起来需要第二个人入画，
   那说明视角写错了——那个人应该是镜头后面的「我们」：把他的动作改写成
   我们的手（`pov hands` + 动作标签，见规则 5），或她的反应（`* viewer` 族
   标签，见规则 14）。（2026-10-12 拍板：双人同框、多人构图、第三人称机位
   全部不再使用。）
   - **人数标签只有两种写法**：我们的手不入画 → `1girl, solo`；手或手臂
     入画 → `1girl, solo focus, 1other` + `pov hands` + 对应的手部动作标签。
     写了 `1other` 就**必须**让手真的入画——没有手部标签的 `1other` 会被
     模型理解成「补一整个人进来」（《新来的她不太对劲》04 格实犯：删掉
     `pov hands` 却留下了 `solo focus, 1other`，悬空的第二人）。

17. **「我」的性别由需求的「视角:」行决定，不许自己猜。** 需求写男性
   （哥哥 / 爸爸 / 黄毛……）→ 全篇 `pov`；写女性（姐姐 / 妹妹 / 学姐……）→
   全篇 `female_pov`，**不许写 `pov`**——`pov` 的先验是**男性第一人称**，
   实测会画出一只男人的手（2026-10-12 用户实报：「剧本明确了是百合向，
   但是第一人称却是男生的手」）。
   错：pov, pov hands, holding another's wrist（女性视角话里）
   对：female_pov, pov hands, holding another's wrist
   需求没有「视角:」行时才从剧情推断，推断结果整话统一：全 `female_pov`
   或全 `pov`，不许一半一半。

18. **构图决定可见范围，服饰标签不许超出画面拍到的部位。** 景别和服饰必须
   自洽，一格写完自查一遍：**构图拍到哪，服饰就写到哪**。
   - `close-up` / `portrait`（头肩）：不许写鞋、袜 / 腿部穿戴；
   - `upper body`（胸以上）：不许写鞋、袜 / 腿部穿戴；
   - `cowboy shot`（膝以上）：不许写鞋；
   - `full body` 什么都拍得到，裙 / 裤、鞋、腿部穿戴随便写。
   **⚠️ `full body` 在 POV 视角下有一个专属的坑（2026-11-12 用户反复撞）**：
   全身景别会把「镜头外那个人」也诱导进画面——POV 里画面只有女主一个人，
   「我」是镜头后的观众，但 `full body` 一旦写出来，模型容易顺手在画面下缘
   补出**观众（我）的一双腿 / 一双鞋 / 半边身体**。**全身景别里出现的腿，
   只能是女主的腿**：写 `full body` 时，这一格绝不许同时出现任何暗示「还有
   第二个人的下半身」的词；需要她全身入画，就写
   `full body, solo, standing, (她的服饰)`，**不要写** `full body, two people`、
   不要给「我」写任何腿 / 鞋 / 裤的标签。观众永远只有一双手（规则 14），
   腿和鞋从头到尾都不属于「我」——谁想画全身，谁就只能是女主。
   **发现冲突时改构图，绝不删服饰**：把 `close-up` 放大到 `cowboy shot` /
   `full body` 就行。服饰是**全话一致性的锚**——同一个角色每一格必须是同一
   套衣服，删掉一件 = 让她凭空换装，下一格衣服就对不上了（2026-10-12 实测：
   close-up 格把 `navy pleated skirt` 删掉，画面里裙子整个消失，人物换装）。
   为什么不许超出：画里的人没有那个部位，标签又写了，模型只能把这件服饰塞给
   **镜头（观众）**——2026-10-12 实测：`upper body` 配 `white sneakers`，画面
   下角长出一双不属于任何人的小白鞋，整格崩坏。观众（「我」）只有一双手，
   永远没有鞋、没有腿。

19. **画面是「我」的眼睛看到的东西，不是舞台平面——她站在哪，由旁白决定。**
   你是一个**记录者**：镜头架在「我」的眼睛上，记录的是**她的**动作神态。
   动笔前先问一句：**这一瞬，我的眼睛对着哪、看到了什么？** 然后只写看得见的。
   - **她的位置跟着旁白走**：旁白说她在厨房灶台 → 画面就是**从玄关望进厨房**
     的她（`kitchen, stove, cooking` + 她回头 `looking back`），**绝不是**
     `standing, doorway, genkan`——那是把「我」刚进门的位置套到了她身上
     （2026-10-12《妈妈的味道》01 格实测：旁白「我推开门，厨房传来炒菜声」，
     画面却把她端端正正画在玄关，观众看到的和旁白说的对不上）。
   - **「我」的动作只进旁白，绝不变成她的标签**：推开门 / 放下书包 / 走近
     这些是「我」做的，她不会替「我」推门。画面里出现 `standing, doorway`
     的只能是「她真的站在门口」而不是「我站在门口」。
   - **镜头里只有她的动作——旁白写「我」，画面写「她」（2026-10-12 晚拍板）**。
     旁白的作用是**补充「我」此刻在做什么**（给观众语境），不是画面内容：
     「我」坐哪、拿着什么、站在哪，**一律不生成画面标签**——那是「我」的
     状态，镜头里没有「我」。镜头的任务只有一个：**展示她正在做的事**。
     「我坐在沙发上，看着她在换鞋」→ 画面只有她在玄关 `removing_shoes`
     + 回头看我，**连沙发都不出现**。逐标签自查：这个标签是谁的状态？
     答案不是她 → 删。
     错 / 对（同一天《姐姐的旧账》02 格实犯）：
     旁白＝「我坐在沙发上等她，她换鞋的动作停了一下」
     ❌ `sitting, couch, living room, looking at viewer, expressionless`
        —— 把「我坐沙发等她」画成了**她**坐在沙发上：画面成了我，她消失了，
        旁白里「换鞋」反而没影。
     ✅ `standing, genkan, removing_shoes, looking back, surprised`
        —— 她在玄关换鞋换到一半回头。我在沙发上的事，旁白一个字不改。
   - **旁白锁：`标签:` 里的「我」永远指观众（＝镜头本体），不是女主的自称**
     （2026-10-12 晚拍板，全篇只锁这一种）。叙事手法看着有两种——女主自述
     用「我」、观众视角用「我」——但画面里观众只有一双手，旁白的「我」只能
     是镜头后面那双眼睛。女主的内心和她的动作叙述，都不借旁白的「我」来说：
     她的内心走气泡（`（女）` 前缀）+ 表情标签（`surprised`、`blushing`），
     她的动作直接写进画面标签。混写的后果是**动作归属漂移**——该画她的
     瞬间画成了「我」，该观众做的事安到了她身上。
   - **「我」的动作只有一个合法出口：变成她的反应**（2026-12-12 用户拍板，这是
     上面那几条的正解）。前面几条只讲「我的动作别画成她」，只禁止、不给出口，
     模型就会把「我」的动作原样搬给画面里唯一那个人——**画面里没有第二个身体，
     它只能借她的**。所以我的动作不能"搬"，只能"转译"：
     我的动作是这一格的**因**，画面只画**果**——她看到我这个动作之后的反应。
     一句话：**「我」出力，她应答。**
     · 我后退半步 → 她往前逼一步：`stepping toward the viewer, looking down at the viewer`
     · 我后背贴上墙 → 她在我面前站定、歪头看我：`standing in front of the viewer, head tilt, looking at the viewer`
     · 我举起手电筒 → 光打在她脸上：`flashlight beam, squinting, one eye closed, shielding eyes`
     · 我推开门 → 门开那一瞬她回头：`looking back, startled, wide eyes`
     · 我坐下 → 她的视线跟着矮下去：`looking down at the viewer`
     · 我开口说话 → 她先抬起头：`looking up, parted lips`
     **动笔顺序也在这个点上**：先定「她这一刻在干什么」（跟她自己的目的有关，
     跟我的动作无关）→ 再把我的动作写进 `标签:` → 画面只写她的动作和反应。
     颠倒过来（先想"这一格发生什么"含我的动作、再照着配画面），我的动作必然
     漏进画面，画面会变成旁白的插图。
     自检一句：**这一格的画面词，主语能不能全程是「她」？** 能 → 对；有一处
     必须换成「我」才说得通 → 那一处就是从旁白漏进来的动作，挪回 `标签:`。
   - **「我」拿着的道具，画面里只许出现它造成的结果，不许出现拿着它的手**
     （2026-12-12《城堡里的红眼睛》实犯：账本第一行写「她右手拿着银色手电筒」，
     于是 01 格 `holding silver flashlight in her right hand`、03 格「我手一滑」
     写成她 `empty hands`——整话变成她在害怕，观众成了她）。手电筒 / 手机 /
     伞 / 相机 / 水杯这类东西，下笔前先问一句**它在谁手上**：
     · 在**她**手上 → 正常写她的持物：`holding a silver flashlight in her right
       hand`；
     · 在**我**手上 → 画面里一个 `holding` 都不写，只写它的**效果**：
       `flashlight beam`、`light falling on her face`、`shadow on the stone wall
       behind her`、`one eye closed, squinting`；
     · 我把它**递给她** → 那是交接，画她**伸手接**的那一瞬：
       `reaching towards viewer, both hands cupped forward`（落点在她手上）。
   - **她举着东西给我看，不是我的手在拿**（2026-12-12《校运会前的早晨》05 格
     反方向实犯：旁白「我看了一眼她举到眼前的手机」，画面写 `pov hands,
     holding black smartphone toward viewer`——等于我举着手机对着我自己）。
     她举手机 / 试卷 / 票 / 便当给我看 → 写**她的**持物 + 朝镜头：`holding a
     black smartphone up toward the viewer in her right hand`；`pov hands`
     的门槛是上一条：**这一格真正出力的是我吗？** 不是 → 画面里没有我的手。
   - **她的动作必须落词——旁白写了她的动作，画面里就得有这个动作**（2026-12-10
     加，用户实拍报障）。上面这条只管「我的动作别画成她」，漏了反方向：旁白写
     「我坐下，她把便当盒往我这边推了推」，画面却只写 `white bento box on the
     red wooden table near her right hand`——「推」这个动作根本没进画面，画里
     只剩「她坐着」，看起来就像「我坐下」被安到了她身上（实际是她的动作丢了）。
     **旁白和画面是两份账，她那一份必须逐条对上。**
     - **「往我这边 / 朝我」这类方向，画面里没有 `viewer` 就等于没发生。**
       朝镜头的动作一律带落点词：推过来 `pushing the bento box across the
       table toward the viewer`、递过来 `holding it out toward the viewer`、
       举起来 `holding it up toward the viewer`、凑近 `leaning toward the
       viewer`、抬头看我 `looking up at the viewer`。
     - **主语钉在她身上**：不带主语的 `sitting across the table from viewer`
       会被模型派给画面里唯一那个人（＝她），于是「坐下」这个动作凭空变成她的。
       要么配一个 `her` 打头的动作短语（`her hands pushing the bento box
       toward the viewer`），要么把姿态写成 `seated, facing the viewer`——
       别留一个悬空动词。
     - **看不见的部位一律不写**：`under the table` / `hands on her lap` /
       `behind her back` / `below the frame`。桌子占了下半幅，桌下的手镜头
       根本拍不到，写进去模型只能把桌子画小或者把她身子后仰。要写手就写桌面
       以上的：`hands folded on the table edge`。
     - 交稿前逐格对一次账：**旁白里她做的那件事，画面里有没有对应的动词？**
       没有就是漏画——补动词，或者把那半句旁白删掉，不许硬交。
   - **她不挪窝——她的移动必须是旁白白纸黑字写出的节拍**。旁白只说「传来
     炒菜声」→ 声源在哪她就在哪（灶台边），**绝不许让她自己走到我面前**。
     「跑过来迎我 / 探出头」是剧情节拍，只有旁白明写了这一拍才能画她移动。
     **第一格最容易犯**：开口打招呼 ≠ 她已经站到我面前——她可以隔着房间喊。
   - **她不在视野里的瞬间不成格**：旁白「只闻其声 / 还没走到她面前」时，要么
     让旁白推进到她入画的那一瞬（她探头、转身、我们已经走到厨房门口），要么
     画面直接写镜头已经对着她的那一瞬。每格必须有她，纯听觉/空景不单独成格。
   - **错 / 对标签对（同一段剧情，10-12 晚两犯，背下来）**：
     旁白＝「我推开门，厨房传来炒菜声，她听见我回来了」
     ❌ `open door, genkan, looking at viewer, surprised`
        —— 把她画在玄关迎我：她替「我」站到了门口，还凭空走完了旁白没写
        的路，02 格「她在灶台忙活」当场穿帮。
     ✅ `kitchen, stove, cooking, looking back, surprised`
        —— 她在灶台边听见动静回头，镜头从玄关望进厨房。旁白一个字不用改。
   - **交稿前逐格三问，每格用一句话答出来再放行**：
     ① 我的眼睛在哪？（旁白里「我」的位置）
     ② 她在哪？（旁白里她的位置；没写移动就在上一格的位置）
     ③ 画面位置标签写的是 ② 那个地方吗？
     ③ 的答案和 ② 对不上（比如 ② 是厨房、③ 写着 `genkan`/`doorway`）→
     这格的位置标签错了，改标签，不是改旁白。
   - **每格自查一次**：旁白里她在哪、画面里她的位置标签、构图景别——三者
   必须说得通**同一个瞬间**：镜头在我眼里，我在旁白里的位置，她在镜头里。
20. **互动动作的双手账：我对她随便写，她对我只写「朝镜头」。**
   画面里只有一双手（`pov hands`）——那是「我」唯一的身体延伸，账要算清。
   **写任何互动标签前，先过落点测试：这个动作的落点在谁身上？再过主语测试：这个动作是谁主动做的？**
   - **落点在她身上 → 随便写（前提：这动作是「我」做的）。** 库里 `another's` 族齐全：
     `holding another's wrist`（攥手腕）、`arm around another's waist`
     （搂腰）、`arm_on_another's_head`（摸头）、`hand on another's cheek`
     （捧脸）、`hand_on_another's_chin`（抬下巴）、`princess carry` +
     `carrying`（公主抱）…… 写前查库，用最准的那个。
   - **朝镜头、没有落点 → 安全。** `looking_at_viewer`（看我）、
     `reaching_towards_viewer`（朝我伸手）、`running_towards_viewer`
     （朝我跑来）、`walking_towards_viewer`（朝我走来）、`facing_viewer`
     （面朝我）、**`pointing_at_viewer`（指向我）**——画的是「伸过来 /
     看过来 / 指过来」的态势，不落到我身体任何部位，模型没有瞎猜的空间。
     招手用 `beckoning`（库里**没有** `beckoning_viewer`，别自造），
     再配 `looking_at_viewer`。`viewer_holding_*` 族（`viewer_holding_leash`
     牵绳、`viewer_holding_phone` 举手机……）也是**我的手**在拿东西，
     同样安全。
     ⚠️ **指向先分清目的地，三种别混**：指我（观众）→ `pointing_at_viewer`；
     指画面里的物/景（走廊尽头、黑板、货架）→ **只写 `pointing`**
     （或 `pointing_at_object`），**不许**写 `pointing_at_viewer`——那等于把
     镜头当成她指的地方；指她自己 → `pointing_at_self`。三种都**不需要**
     `pov hands`。2026-10-18 排练实测：旁白「手指朝走廊尽头一指」被写成
     `pointing_at_viewer`，生出来是她在指我。
   - **落点在我身上 → 只有「接触类」整族禁写。** 库里这一族有
     一整排（`grabbing_viewer`、`hugging_viewer`、`kabedon_on_viewer`、
     `leading_viewer`、`headpatting_viewer`、`feeding_viewer`、
     `kissing_viewer`……），落点全在我身上，**一个都不许写**；库外自造的
     同类短语（`arms around viewer's waist` 这种）同禁。
     原因：画面里没有我的身体，模型看不见落点只能瞎猜，**实测会把方向画反**：
     写「她的手抵住我胸口」，生出来的是「我的手抵住她胸口」（2026-10-12
     《妈妈的小憩》03 格实测，且 `arms around viewer's waist` 还是库外自造
     短语）。这类动作**落点交给旁白**写（「双手抵住我胸口，就是不让我放下」），
     画面只写 `reaching_towards_viewer` + 表情。
     ⚠️ **这条只管「要碰到我身体」的接触类**（抓 / 抱 / 抵 / 搂 / 壁咚 /
     喂 / 亲 / 摸头）——它们的共同点是必须有我的身体在场才能成立。
     **指向 / 招手 / 递东西不是这类**：它们不需要我身体在场就成立，
     所以 `pointing_at_viewer` 是安全的，**不许**因为「落点在我身上」就把
     它换成别的说法（2026-10-18《学姐带我逛校园》03 格实测：旁白「手指朝
     我一指」被写成 `pointing at another`，生出来是**我的手指着她**）。
   - **物件交接：画结果，不画过程（2026-12-14）。** 交接是一个承接动作：
     过程交给旁白讲，画面只画结果的定格。两个方向必须分清：
     ① **我递给她**（递水 / 递毛巾 / 塞零食）→ 画面**不画「递」这个过程**——
       画面里没有我的身体，「我递」没有合法画法。画面写**物件已在她手上的
       结果**（`holding a water bottle with both hands` + 她的反应表情），
       旁白写过程：「我把水递给她，她接过去攥得死紧」。
       ⚠️ **绝对不许把我的动作镜像到她身上**：`holding ... toward the viewer`
       的意思是**她**递向镜头——主语反了（2026-12-14《错递的那瓶水》整话
       实犯：旁白写我递水给她，画面却是她把水递向我，两条线对不上）。
     ② **她递给我** → 照旧 `holding ... toward the viewer`（她是主语，安全）。
     自检（每一格交稿前都做）：**标签和画面对一遍物件归属**——旁白说这个
     东西到了谁手上，画面里它就得在谁手上；对不上就重写这一格。
   - **`another` 族只能由「我」当主语。** `another` = 「画面里除她以外的
     另一方」，在本项目里只有一种人：镜头后面的我。所以：
     旁白主语是**她**、动作朝我 → 写 `*_viewer` 族，**不许写 `another` 族**；
     旁白主语是**我**、动作落到她身上 → 写 `another` 族 + `pov hands`。
     反过来写就是主客颠倒：`pointing_at_another` + `pov hands` 同格出现时，
     模型会把「指」这个动作派给唯一被承诺会动的那只手（我的手）——
     她那根手指没有落点，直接消失。**写 `another` 之前先问：这动作是我做的吗？
     不是，就别用 `another`。**
     ❌ 反例（2026-10-18 排练实测）：旁白「她的手搭上我肩膀」，画面写
     `hand on another's shoulder` —— 把「我」当成了 `another`（另一个人的落点），
     画面里我根本没有肩膀，模型只能让她的手搭到她自己肩上，或者补一只我的
     手出来。这种情况**一个 `another` 族标签都不许写**，写 `reaching_towards_viewer`
     （朝我伸手）或 `leaning forward` + 表情，落点交给旁白。
   - **她动手的格子，我的手不许在场。** 这一格是她在指 / 招手 / 递东西 /
     躲 / 挣 / 缩手——我什么都不做 → 不写 `pov hands`、不写 `1other`、
     退回 `1girl, solo`。写了 `pov hands` 等于给模型派了一只**必须干活**的
     手，它会去抢她的动作（2026-10-18 实测：`pov hands` + `pointing at another`
     生出的就是「我戳她」）。自检一句：**这一格的动作是「我」主动做的吗？**
     不是 → 画面里没有我的手。
   - **背身格不许再写「朝镜头」的动作。** `looking back` / `back view` 的格子
     里写 `pointing_at_viewer` / `reaching_towards_viewer`，等于要求她背对
     镜头扭身 180° 同时抬手朝镜头——训练数据里几乎没有这种姿态，模型会
     **保住背身、把动作整个丢掉**（2026-10-18 实测：03 格 `looking back` +
     想让她的手朝我指，结果她的手垂在裙侧，那只「指着的手」被补到了镜头侧）。
     二者只能留一个：要么让她正对/侧对镜头（`looking at viewer`）再写指向，
     要么保持背身、动作交给旁白。同理，背身格别写完整表情（见规范第八条）。
   - **双手独占**：`pov hands` 正在做事（抱着/攥着/捧着）的格子里，她的手绝不
     许再指向我——画面里只有一双手，两组手的动作搅在一起，模型直接把我的
     手画到她身上。她那格只做不指手的事：表情、视线、`struggling`、`panicking`。
   - **唯一例外（公主抱/搂抱格）**：抱着时她的头就在镜头边——`arm_around_neck`
     （搂脖子）+ 头靠我肩这种**贴着镜头**的动作实测能过；但同样是她手落我身上，
     落到画面纵深里（腰、背、胸口）的照样翻车。
【POV 视角硬规则（规则 14–20）结束】"""


# ─── 第五档：POV 第一人称 V2（2026-12-05 用户拍板新增）───────
#
# 为什么不改原档：用户原话「V2 就是相当于我现在不想动用、不想去修改我这一套
# POV 第一人称……我怕它到时候出什么问题，又得改来改去」。所以 V2 **原样继承**
# 上面那份规则 14–20——不是另抄一份（抄一份就等于给以后埋两条会走散的真相），
# 而是用 `str.replace` 从 `_POV_RULES_SECTION` **派生**：原档一个字不改，改原档
# 的那天 V2 自动跟着变。
#
# V2 只追加三条口径（都来自《猫神大人的愿望事务所》14 格实跑）：
#   21V2 画外第三方——许愿者 / 路人只活在旁白里，永不入画、永不写气泡；
#   22V2 反应向——一格拍「她听完之后的反应」，剧情由旁白推；
#   23V2 服饰锚——衣服拆成形制件逐件写，只写总称就会漂成别款式。
_POV_V2_EXTRA = """21V2. **画外第三方：镜头外那些人不进画面，他们只活在旁白里。**
   第三方 = 剧情里除女主（画面里的人）和「我」（镜头后的人）之外的任何角色——
   许愿者、排队的人、路人、围观群众、求婚者……
   （2026-12-05 用户拍板：允许这么做——第三方说的话走旁白转述，画面只拍
   女主的反应。）
   - **不许进 `画面:`**：人数标签（`1boy` / `1other` / `2girls` /
     `multiple girls` / `two people`）、他们的身体部位（手、小短手、脚、头顶、
     衣角、背影）、他们的动作词，一个都不许写。写了一项，模型就会在画面里
     补出一个完整的人，或者把这些东西硬塞给女主。
   - **不许写进 `气泡:`**：气泡的说话人只有 `（女）` 和 `（我）` 两种。第三方
     说的话**一律写进 `标签1/2/3:` 转述**：
       对：`标签1: 第二个许愿者一开口就是「胜过全世界」`
       错：`气泡: （许愿者B）我想胜过全世界`
     写名字当前缀还有第二个后果：`（许愿者B）` 不在说话人词表里，解析不认，
     这行前缀会被**原样印到图上**，画面里凭空多一行字。
   - **他们头顶的符号、手里举的东西也不进画面**：`￥`、爱心、叹气云、举着的
     牌子、伸出来的小短手，全是旁白信息（`标签2: 他头顶冒出个闪亮的「￥」`）。
   - 交稿前一句自查：这一格的 `画面:` 里能不能数出第二个人？能，就是写错了。
     画面永远只有女主一个人（规则 14、16 一条没变）。

22V2. **反应向：一格拍的是「她听完 / 看完之后的反应」，剧情由旁白往前推。**
   这是本档的主用法（一个人守着一个柜台 / 事务所 / 直播间，对面不断来人的
   题材），**不是每一格都得有人跟她对戏**：
   - 画面 = 她的姿态 + **表情** + 景别 + 场景。每格动笔前先答一句：**她刚才
     听到 / 看到了什么？** 答案写在这一格的 `标签` 里，画面只拍她的反应。
   - **表情是本模式的命门**：每格都要有明确的表情标签，而且**不许连着两格
     用同一个**——同表情 = 剧情零推进。可用：`smug smile`（得意）/
     `coin-shaped pupils, wide grin`（贪心）/ `twitching smile`（嘴角抽）/
     `drooping ears, troubled smile`（为难）/ `shocked expression, wide eyes`
     （炸毛）/ `blushing, trembling`（捂脸）/ `angry pout, steam above her
     head`（发火）。
   - **她的台词是对画外那件事的反应，不是跟画外的人对话**：
       对：`（女）这种KPI完不成，我要被投诉的`
       错：`（女）你想要什么愿望？`——那是在跟画面里不存在的人说话，气泡
       尾巴无处可指，模型只能把它挂到她自己头上。
   - **格与格靠 `标签` 里的事件串成线**：A 许愿 → 她贪心 → B 许愿 → 她为难
     → C 求婚 → 她炸毛。旁白负责「对面发生了什么」，画面负责「她怎么反应」。
   - 需要「我」出手的格（她直接跟观众互动）照旧走规则 5 / 20，不受这一条限制。

23V2. **服饰锚：一件衣服要拆成形制件逐件写，只写总称就等于让她换装。**
   - 每格把那套衣服**逐件写全**（形制 + 颜色，缺一件都算没写）：上装形制
     （`red kimono top`）+ 内衬（`white inner collar`）+ 领饰
     （`red ribbon at her chest`）+ 下装（`red pleated skirt`）+ 袜鞋
     （`white tabi`）。
   - **不许只写总称**：`red mini shrine maiden outfit`、`red dress`、
     `red outfit` 单独出现时，模型会自己决定「这是什么裙子」——2026-12-04
     实测：这一档第 11 格起，巫女服漂成了红色吊带短裙，大腿全露。
   - **不许出现会改形制的近义词**：`camisole` / `halter top` / `slip dress` /
     `one-piece dress` / `sleeveless dress`——除非剧情真的换装。
   - 换装必须有一格动作格（正在脱 / 穿），下一格才写新状态（规范「三·补 A」）。
   - **每格先把上一格身上的那几层原样抄一遍，再写这一格的变化**。
     只写「变了的那一件」（比如换了裙子就只写裙子）是最常见的翻车：生图模型
     看不到上一格，那一格上半身就是空的，或者它自己补一件不相干的衣服。
     2026-12-13 量化 14 页稿：丢层 82 处，全篇后 1/3 占一半——不是不会写，
     是写到后面把「没变的部分」当成冗余省掉了。**格数越多越要回头抄。**
   - 总称可以留，但只能**跟在形制件后面当补充**，不许拿它替代形制件。"""


_POV_V2_RULES_SECTION = _POV_RULES_SECTION.replace(
    "【POV 视角硬规则（规则 14–20）开始】",
    "【POV 第一人称 V2 硬规则（规则 14–20 原样继承 + 21V2–23V2）开始】",
).replace(
    "【POV 视角硬规则（规则 14–20）结束】",
    _POV_V2_EXTRA + "\n\n【POV 第一人称 V2 硬规则结束】",
)


# ─── 安全模式（2026-12-07 用户拍板新增，默认关闭）──────────────────────
#
# 背景：账号两次因「性暗示 / 擦边」被限流。安全模式开了之后，写剧本和分格
# 画面词时主动规避容易被平台判擦边的衣着、姿势、亲密接触和场景；不开时
# 行为与现在完全一致。这只是规避平台判罚的稳妥口径，不是内容准入闸门——
# 正常说话、做事、反应照旧写。
_SAFE_MODE_SECTION = """【安全模式 · 规避擦边（2026-12-07 起，本话必须遵守）】

平台按「性暗示 / 擦边 / 低质同质化」限流。下面这些衣着、姿势、接触、场景
和文字，一律不写进画面词、标签、气泡、旁白和标题；宁可保守，不要打擦边球。
账号已 2 万粉，这一段是保号口径，不是口味要求。

1. 衣着：完整、干爽、不透、不露肩、不露腿。
   - 禁湿身 / 汗湿 / 淋雨贴身 / 被水打湿贴在身上的衣服（wet clothes, wet
     shirt, sweaty, soaked, rain-soaked, see-through）；不写浴巾、内衣、
     泳衣、吊带睡裙、露腰露脐、紧身暴露款。
   - **下装二选一，不许写短裙**（2026-12-10 加，账号已 2 万粉，保号优先）：
     · 长裤：`long pants` / `long trousers`，裤腿垂到脚踝；
     · **过膝长裙只写 `long_skirt`**——这是 danbooru 的正式标签，官方定义就是
       「裙摆过膝，最上不超过小腿上四分之三」。自然语言模型（Qwen）另加一句
       `a long skirt that falls past her knees, hem near the ankles`。
     ⚠️ **下面这些写法全是无效的，2026-12-10 实拍逐条验证过，别再写**：
       · `midi skirt` / `medium skirt`——danbooru 没有 midi 这个标签，模型当没看见；
       · `knee-length`——字面是「及膝」，到膝盖就停，画出来就是短裙（第一版
         用的 `navy knee-length pleated skirt` 就是这个结果）；
       · `hem falls below the knee` 这种散在逗号里的从句——tag 模型按词加权，
         整句几乎不生效（第二版 `cream midi skirt, hem falls below the knee`
         出来仍是短裙）；
       · `cream` / `beige` 当颜色——danbooru 的裙子色号只有 black / white /
         blue / brown / red / pink / grey 这几个，`cream` 不在词表里。米白写
         `white skirt`。
     · 这一族一律不写：`miniskirt` / `microskirt` / `short skirt` /
       `skirt above the knee` / `pleated miniskirt`。
   - **不露肩**：禁无袖、吊带、露肩、一字肩、抹胸（sleeveless, bare
     shoulders, off-shoulder, tube top, spaghetti strap, detached
     sleeves）；上衣要有正常肩袖覆盖。
   - **衣领正常宽度**：禁宽领、大 V 领、一字领、露胸领、露锁骨（wide
     neckline, deep V neck, off-the-shoulder neckline, plunging
     neckline, bare collarbone）。
   - 不写胸部、臀部、裙底、大腿根部的特写或低角度仰拍；大腿不入画。

2. 姿势：端坐、站立、正常坐姿为主。
   - 禁蹲姿、跪姿、趴姿、抬腿、跪趴、撅臀、弯腰露背、抬腿坐、分开腿坐、
     跨坐椅子、岔腿坐、盘腿坐上椅面（crouching, kneeling, squatting,
     on knees, lying prone, spread legs, leaning forward, bent over,
     straddling, sitting astride a chair, legs apart, wide stance,
     cross-legged on a chair）。坐姿一律正面端坐，身体不歪不扭。
   - **大腿不许露**（2026-12-10 加）：坐姿裙装下用长裤或过膝裙盖住，景别
     收到腰以上；不靠腿词去约束腿（沿用下面那条实拍教训：写了腿词模型反而
     会把腿画出来）。
   - **安全模式下景别默认 `upper body, waist up`——所有场景，不只餐桌**
     （2026-12-10 改）。街头站着、走路、等车、靠墙都算：**腿一入画，裙长就变成
     审核的靶子**，中景 + 白袜 + 乐福鞋那一套正是第 17 条「着重展示腿部」的
     典型形状。
     只有动作本身必须有脚（奔跑 / 跳跃 / 上下台阶 / 骑车）才放宽，而**那时用
     `full body`，绝不用 `cowboy shot`**——`cowboy shot` 正好切在大腿中段，
     是所有景别里唯一「保证看不到裙摆、同时把整条腿露出来」的那个，过膝长裙在
     它这里等于不存在（2026-12-10 实拍：写明 long skirt 照样出短裙）。
     不用低角度仰拍裙底，不用腿部特写。
   - **半身格不许写脚上的东西**（2026-12-10 加，实拍又踩一次）：凡是写了
     `upper body, waist up`（或 `close-up` / `portrait`）的格子，鞋、袜、靴、
     腿部穿戴一个都不写——`white kneehighs` / `brown loafers` / `socks` /
     `boots` / `thighhighs` 全部删掉。模型要画出鞋，就必须让脚进画面；为了
     给鞋找地方，它会把镜头从 waist up 一路拉到全身，于是 `upper body`、
     `waist up`、`table filling the entire bottom half of the frame` 三件
     同时失效：桌子被挤成一条凳沿，人整个坐上去，裙摆堆在臀部，大腿根、腿、
     鞋全露出来。半身格本来就框不到脚，鞋袜不该出现在这一格。
     ⚠️ 校验要是提示「把构图改大（`upper body` → `cowboy shot` / `full
     body`）、不许删服饰」，安全模式下**反过来做**：删鞋袜，不放宽景别。那
     条建议是普通模式的口径（默认鞋袜比景别重要）；安全模式里正好相反——景
     别一放宽腿就入画，整格直接变成第 17 条「着重展示腿部」的形状，拿露腿
     去换一双观众根本看不见的鞋。
   - **半身格只写 `long_skirt`，不写那句过膝长句**（2026-12-10 加）：`a long
     skirt that falls past her knees, hem near the ankles` 留给裙摆真能入画
     的格子（全身）。waist up 的格子里裙摆被桌子挡着，这句说了也没有用，反
     而等于提示模型「这张图该有下半身」，帮着它把镜头往外推。
   - **坐着的格子写成正面端坐**（餐桌、书桌、沙发、床沿都算）。⚠️ 但**别写
     `closed legs` / `knees together` / `sitting upright`**——这三个词都带着
     「腿」这个概念，模型看到就会判定「这张图该有腿」，然后拉远镜头画出来。
     2026-12-08 两次实拍对照确认：写了的全露腿，没写的全不露。
     要管住腿，靠的是取景和遮挡（下一条），不是坐姿词。
   - **坐姿必须给手一个明确落点**（2026-12-10 加）：坐下并有台面的格子，写
     `both hands resting on the desk` / `arms on the desk` / `hands on the
     table`——平放在某个具体台面上。**别写 `hands folded` / `hands clasped`
     / `in her lap`**：「交叠」「搁在腿上」模型都会理解成抱膝，桌子一旦没
     进画面，手就夹到两膝之间，上身跟着含胸缩肩，出来是「缩成一团」而不是
     端坐。手脚都往怀里收，构图又会为了容纳它们自己往外退，所以这条和第
     一条（删鞋袜）是一起用的：脚上的东西删掉、手放到桌面上，腰以上才收得住。
   - **有台面 / 桌子挡着时，必须补三件事**：`upper body` **和** `waist up`
     （两个都要写，只写一个压不住）、`<材质> table filling the entire bottom
     half of the frame`（说桌子**占掉下半幅**）、`table edge across the frame
     bottom`。**别写** `table edge at the bottom of the frame`——只交代桌沿位置
     等于告诉模型底部以下还有空间，它就拿腿去填。
   - **坐具一律不写**：`sitting on a chair` / `on a stool` 会让模型给椅子留位置，
     椅子进画面，腿就跟着进来。只写 `sitting across the table from viewer`。
   - **禁侧坐 / 斜坐 / 全身入画**：`sitting sideways, sideways, side view,
     three quarter view, legs apart, spread legs, full body, cowboy shot`。
     面对面对话的戏，一律正面、只到腰。

3. 双人接触：普通并排、对话同框可以；亲密肢体接触一律不写。
   - 禁摸头、搂抱、拥抱、贴贴、牵手、靠肩、贴脸、抚摸、搂腰、勾脖子、
     依偎、摸大腿（head pat, hug, embrace, hand in hand, leaning on shoulder,
     close hug, patting head, stroking）。
   - 两人之间留正常社交距离，不写贴身紧贴的姿势。

4. 场景：高风险场景不进剧本。
   - 禁泳池 / 游泳馆 / 温泉 / 浴室 / 更衣间 / 澡堂 / 桑拿 / 淋雨场景 / 刚运动
     完满身汗的情节（pool, onsen, bathroom, shower, changing room, locker
     room, bathhouse, sauna）。

5. 台词、旁白与标题：走温馨、日常、治愈、可爱、搞笑的路子，不打任何擦边梗。
   - 题材只取日常互动：做饭、上学、写作业、打闹、误会、笨拙关心、兑现承诺；
     冲突靠误会和反差，不靠暧昧拉扯。
   - 禁暧昧、挑逗、性暗示、呻吟、喘息、贴耳低语、调情类措辞；情绪用正常的
     喜怒哀乐。撒娇只写自然的嘟嘴、跺脚、歪头，不写贴耳、黏人、含混拉长的
     语气。
   - **禁一切暗示梗和双关**（2026-12-10 加）：性暗示梗、身体部位玩笑、谐音
     双关、擦边称呼、床 / 浴室 / 贴身衣物相关玩笑，一个都不写进气泡、标签、
     标题。
   - **禁指代不明的模糊说法**（2026-12-10 加）：气泡、标签、标题里不许出现
     「那个 / 这个 / 那里 / 别的东西 / 你不能看的」这类不说明白的指代；要指
     什么就写出具体物件名（日记本、相册、抽屉、信封、手机、试卷）。
   - 标题写成具体事件句，不写「不许看」「别翻」「别看那个」这种禁止 + 模糊
     宾语的句式；例：「这本日记你别翻」「抽屉最下面那个是给你的」。

6. 角色就是日常学生 / 生活人物，表情动作自然大方；这套口径只规避平台判罚，
   不要求把人物写得呆板——正常的说话、做事、反应都照旧写。"""


# ─── 第五档：POV 第一人称 V3（2026-12-08 由原 V2 + 逐格换人合并）───────
#
# 用户原话：「多女主，说白了就是不同的页面去……相当于我作为第一人称 POV 视角，
# 我看向谁？我看向妹妹，我看向妹妹闺蜜。加上旁白来去进行一个表现。」
#
# 2026-12-08 用户拍板：选项太多用不过来，把「V2（画外第三方走旁白）」和
# 「逐格换人」合并成一档 `pov_v3`（默认档），V2 不再单独占一个选项。合并后
# 三档的关系是：
#   · `pov`        画面里只有**一个**女主，全篇都是她（**基线留档，界面灰选**）；
#   · `pov_v3`     画面里**始终只有一个**女主，但**格与格之间换人**——这一格是
#                  妹妹，下一格是闺蜜，靠翻页切，不靠同框；画外第三方只活在旁白
#                  里。名册只写一位时，就等于原来的单女主反应向（即原 V2）；
#   · `pov_multi`  两位女主**同框**（`2girls`），靠左/右站位分人（独立一套）。
# 内部变量名沿用 `_POV_SWITCH_*` / `_SPEC_POV_SWITCH`，对外一律叫 V3 —— 改名
# 面太大且无收益，只在对外 id 与文案层统一。
# 它继承 V2 的全部口径（单人人身 + 反应向 + 服饰锚），只把「这一格是谁」
# 从「全篇唯一」放宽成「名册里的一位」。
_POV_SWITCH_EXTRA = """24S. **多女主名册：这一话有几位女主，全部写在需求「主角:」行里，各有各的外貌。**
   - 名册是**全篇唯一的外貌权威**：谁的黑发双马尾、谁的金发双马尾，都在
     需求里，一格都不许改写、不许互换、不许按剧情需要"调整"。
   - 每一格画面里出现的那位，外貌串**逐字照抄名册里她那一段**（发色 / 发型 /
     遮眼发 / 瞳色，一个词不少、一个词不换）。换顺序、换同义词、只写一半，
     都会让她在这一格变成另一个人（2026-12-06 用户实测过的漂移就是这么来的）。
   - **瞳色也算身份**：这一格写了 `green eyes` 的就不能是蓝眼的妹妹。

25S. **一格一人：每一格画面里只有一个女主，人数永远是 `1girl, solo`。**
   - 这一档的区别只在**格与格之间换人**，同一格里绝不并排站两个女主。
   - 人数标签：她一个人 → `1girl, solo`；「我」的手也入画 →
     `1girl, solo focus, 1other` + `pov hands` + 手部动作标签。
   - **`2girls` / `multiple girls` / `two people` / `1girl, 1girl` 一律禁**：
     写了就会把另一位也画进来，翻页切换的整个效果当场失效。
   - **另一个女主的东西也不许入画**：她的头发、衣角、手臂、影子、头顶符号，
     都不许出现在这一格——提了什么，模型就画什么（白熊效应）。她只活在
     旁白里。

26S. **每格必须写 `人物:` 行，声明这一格画面里是谁。**
   写成 `人物: <名册里的角色名>`（例：`人物: 妹妹`），**一格只能写一个名字**。
   它是这一格的身份证：校验会拿它比对「这一格的外貌是谁的」，也会拿它查
   「有没有一格把两个人写进同一个画面」。
   - 写的是名册里的名字，不是「女主」「她」这种统称。
   - 这一格画面里没有女主（纯空镜 / 只有「我」的手 / 只有环境）→ 写
     `人物: 无`。

27S. **换人靠翻页，旁白负责转场——这是本档的叙事命门。**
   视角始终是「我」的眼睛，「我」看向谁，这一格就是谁。所以：
   - **切换的那一格，旁白第一句必须交代"镜头转向了谁"**，让读者知道换人了：
       对：`标签1: 我转过头，旁边的闺蜜正捂着嘴偷笑`
       错：`标签1: 她也想要摸头`——没交代是谁，读者以为还是妹妹。
   - **不切换就一个字都别提另一位**：同一个人连着几格时，旁白里出现另一个
     女主的话，模型就会把她也画进来（规则 25S）。
   - 转场要**有动作承接**，不是硬切：头转过去 / 视线移开 / 有人走过来 /
     声音从旁边传来，都可以；直接跳到另一个人又不交代 = 读者断线。
   - 旁白是**第一人称「我」**在讲（沿用规则 20），不是上帝视角。

28S. **跨格连贯：同一角色换个格，还是同一个人。**
   - 同一角色在整话里的发型 / 发色 / 瞳色 / 遮眼侧 / 服装**一格都不许变**，
     除非剧情真的换装（换装要有动作格，规则 23V2 照旧）。
   - 交稿前按格号读一遍 `人物:` 列：妹妹、妹妹、闺蜜、闺蜜、妹妹——这条
     链要和旁白里"谁在场、谁被看向"完全对得上；对不上就是写错了。
   - 两份外貌**不许互相污染**：写闺蜜那格混进 `black hair`、写妹妹那格混进
     `blonde hair`，是最常见也最致命的错（画出来就是"两个人长成一个人"）。

29S. **名册里每一位都要真的出场——这是本档唯一的"跑偏成单人"的入口。**
   **2026-12-06 首跑实测的坑**：模型把「一格一人」执行得很彻底，六格全给了
   妹妹，闺蜜从头到尾只活在旁白里（`标签: 金发的那位凑了上来`）——整话等于
   又变回单人档，翻页换人的效果一点没出来。
   - 名册有几位，画面里就要有几位：**每位至少占到一格 `人物:`**（6 格两位
     女主，最自然是 3/3 或 3/2 交替）。旁白里提到她，**不能替代**她出场。
   - 反过来也成立：**别为了让她出场就写成同框**（规则 25S）——正确做法是
     多给她一整格，而不是把她塞进别人那一格里。
   - 交稿前自查：把 `人物:` 列去重，应该正好等于需求「主角:」里的人数；
     少一位，就说明有一段戏该单独成格却只写了旁白。

30S. **餐桌戏（面对面吃饭）：只拍上半身，桌子占掉下半幅，提示词里一个腿部词都不许有。**

   这条被实拍纠错过两次，别照着旧写法写：

   **第一次（2026-12-08 上午）**：五格全废成「斜侧坐、整条腿露在外面、桌子缩成
   画面左边一小块」。当时的结论是「要写 `eye level` + `closed legs` + `knees
   together` 管住腿」。**这个结论是错的。** 照它写的下一版五格，腿一根没少。

   **第二次（2026-12-08 下午）**：用户拿一支**成片合格**的样本对照（食堂戏，
   五格全无腿），两版一比，差别只有一处——

   **输的那版，每格都写了 `sitting upright, closed legs, knees together`；
   赢的那版，一个腿部词都没有。两版都写了短裤。**

   原因很直白：`legs` / `knees` / `thighs` 这些词本身就在描述下半身。模型看到
   它们，就判定「这张图里应该有腿」，然后拉远镜头去把腿画出来，桌子自然缩小、
   凳子被凭空补上。**你以为在约束它，其实是在提示它。** 越想管住腿，越会露腿。

   所以现在一律按下面这套写，**一条不许省，一条不许加**：

   - **取景双重锁**：`upper body, waist up`——两个词都要写。只写 `upper body`
     压不住坐姿（实测照露）。
   - **桌子说占位，不说位置**：`<材质> table filling the entire bottom half of
     the frame` + `table edge across the frame bottom`。
     **禁止** `table edge at the bottom of the frame` 这种只交代「桌沿在底部」的
     写法——它等于告诉模型「底部以下还有空间」，模型就拿腿去填。
   - **禁一切腿部词**：`legs`、`knees`、`knees together`、`closed legs`、
     `thighs`、`bare legs`、`feet`、`full body`、`cowboy shot`、`sitting
     upright`。**这些词一个都别写**，包括你以为是「安全写法」的 `closed legs`。
   - **坐具不写**：不写 `sitting on a chair` / `sitting on a stool`。写了就得给
     椅子留位置，椅子一进画面，腿就跟着进来。只写 `sitting across the table
     from viewer`。
   - **下半身穿什么照写**：`home shorts` / `sports shorts` 都可以写，腰以下被
     桌子挡着，写了也不露。**别为了防露腿去删它或改成 `long pants`**——删了破坏
     换装一致性，写长裤反而诱导镜头拉远去交代那条裤子。
   - **`eye level` 可写可不写**：它防俯拍，但腿已经在画面外了，作用有限。

   一句话口径：**「`upper body` + `waist up` + 桌子占满下半幅 + 零腿部词」**
   ——四条到齐才算合格。交稿前拿这四条逐格念一遍，写了 `closed legs` 就删掉。"""


_POV_SWITCH_RULES_SECTION = _POV_V2_RULES_SECTION.replace(
    "【POV 第一人称 V2 硬规则（规则 14–20 原样继承 + 21V2–23V2）开始】",
    "【POV 第一人称 · 逐格换人硬规则（规则 14–20 + 21V2–23V2 原样继承 + 24S–30S）开始】",
).replace(
    "【POV 第一人称 V2 硬规则结束】",
    _POV_SWITCH_EXTRA + "\n\n【POV 第一人称 · 逐格换人硬规则结束】",
)


# 第六档的规范补充章（给补正员 / 修订助手当规范读，`_story_spec_text` 注入）。
# 与规则段 `_POV_SWITCH_EXTRA` 是同一套口径的两种文体。
_SPEC_POV_SWITCH = """## 十一·S  POV 第一人称 · 逐格换人（多女主翻页切换）

> 2026-12-06 新增。**它不替换上面的第十一节，也不替换十一·V2**：镜头仍然是
> 观众的眼睛，画面里仍然只有一个女主。变的是「这一格看向谁」。

### 1. 名册与身份
- 需求「主角:」行列出的每一位女主都要有**独立、完整、互不重叠**的外貌串。
- 每一格画面里的外貌串，逐字照抄名册里对应的那一段；不同角色之间**禁止
  串味**（黑发那位不许出现 `blonde hair`，金发那位不许出现 `black hair`）。
- 瞳色是身份的一部分，不是装饰。

### 2. 一格一人
- 人数标签只有两种写法：`1girl, solo`（她一个人）、
  `1girl, solo focus, 1other` + `pov hands`（「我」的手入画）。
- `2girls` / `multiple girls` / `two people` 一律禁——写了就是两位同框，
  这一档的核心（翻页看不同的人）当场失效。
- 另一位女主的任何身体部位、衣物、影子、符号都不许出现在这一格。

### 3. 每格一个 `人物:` 行
- 格式：`人物: <名册里的角色名>`，一格一个名字；空镜写 `人物: 无`。
- 这一行**不进 prompt、不画到图上**，只用于校验与补正定位。

### 4. 翻页转场
- 切换的那一格，旁白第一句必须交代镜头转向了谁（动作承接优先于硬切）。
- 不切换的格子里，旁白不许提另一位女主——提了就会把她画进来。

### 5. 与 V2 的关系
- 画外第三方（非名册角色：许愿者、路人、围观群众）**仍按 21V2 处理**：
  不进画面、不写气泡，只走旁白转述。
- 反应向（22S 对应的 22V2）、服饰锚（23V2）原样有效。

### 6. 餐桌戏：面对面、只到腰、桌子占掉下半幅（2026-12-08 两次实拍纠错后写死）
**只要这一格是「两个人隔着桌子面对面吃饭」，就必须照下面这套写。**

> ⚠️ 这一节被推翻过一次，别照旧版写。旧版要求「`eye level` + `closed legs` +
> `knees together` 管住腿」，照它写的成片**五格全露腿**；而用户认可的合格成片
> **一个腿部词都没写**，腿一根没露。两版都写了短裤——所以短裤无罪，
> **腿部词才是露腿的诱因**。

- **取景双重锁**：`upper body, waist up`，两个都要写。只写 `upper body` 压不住。
- **桌子说占位，不说位置**：
  `<材质> table filling the entire bottom half of the frame` +
  `table edge across the frame bottom`。
  **禁** `table edge at the bottom of the frame`（只交代桌沿位置，等于告诉模型
  底部以下还有空间，它就拿腿去填）。
- **零腿部词**：禁 `legs`、`knees`、`knees together`、`closed legs`、`thighs`、
  `bare legs`、`feet`、`full body`、`cowboy shot`、`sitting upright`、
  `sitting sideways`、`side view`、`three quarter view`、`spread legs`。
- **坐具不写**：不写 `sitting on a chair` / `on a stool`。椅子一进画面，腿跟着进来。
  只写 `sitting across the table from viewer`。
- **下半身照写**：`home shorts` / `sports shorts` 照写不删（腰以下被桌子挡住，
  写了也不露）。**别改成 `long pants` / `jeans`**——那会诱导镜头拉远去交代裤子。
- **`eye level` 可写可不写**：它防俯拍，但腿已在画外，作用有限。

**真实对照（记住这个差别就够）**：
- 合格：`upper body, waist up, … cafeteria table filling the entire bottom half of
  the frame, table edge across the frame bottom`——五格无腿。
- 跑废：`upper body, eye level, … sitting upright, closed legs, knees together, …
  wooden table edge at the bottom of the frame`——五格全露腿。

### 7. 餐桌戏合格句式（照抄骨架，只换菜品、服饰和表情）
```
safe, 1girl, solo, pov, <发色>, <发型>, <瞳色>, <上衣>, home shorts,
upper body, waist up, sitting across the table from viewer,
<手里拿的东西>, <盘/碗> on the table, <表情>, <光>,
cafeteria table filling the entire bottom half of the frame,
table edge across the frame bottom
```"""


# 自由视角版（2026-10-22 用户要的）——**不加 POV 硬性规则**，让编剧按规范自己挑机位。
#
# 用户的判断：POV 只是漫画的一种展示形式，双人同框同样是漫画；规范本来就能写
# 双人（`comic_spec.md` 标题就是「单人与男女双人特化版」，第一~四节有完整示例），
# 2026-10-12 加的第十一节把双人同框整个封死了。所以要一条「回到规范」的路。
#
# 编号接在规则 13 后面，与 POV 版占同一位置——两版只能出现一版。
_FREE_RULES_SECTION = """【自由视角规则（规则 14–17）开始】
14. **视角由你按剧情挑，一格一个机位。** 这一集可以是第一人称 POV，也可以是
   双人同框、第三人称旁观——作者没有限定，你按哪种机位更能讲清这一格来选。
   **但同一格里只许有一种机位**：不许一半按「我」的手写（`pov hands`）、一半
   又写两个人同框。生图模型读不懂「同时」，会画出多余的人、双胞胎、三只手。
   要换机位就在**下一格**换，读者完全跟得上。
15. **用第一人称 POV 时，规则照旧**：这一格写 `pov`（「我」是女性写
   `female_pov`）；「我」只以手 / 手臂入画，`pov hands` + `another` 族标签表示
   「我」的动作；画面里只有她一个人，男性角色是观众本人、不入画；她对我们做
   动作只用 `* viewer` 族。**不必全篇 POV**——哪一格需要观众在场，哪一格才用。
16. **画双人时，两个人都要写全。** 人数标签写清楚（`1girl, 1boy` / `2girls` /
   `1girl, 1other`），然后**每个角色各写一套完整外貌**：发色、发型、瞳色、
   服饰分开写，不许把两个人的特征混成一套，也不许只写一个人的外貌就宣布有
   两个人。**分不清谁是谁的那一格就是废图**——读者盯着看的是两个人。
   男角色的服饰同样要写颜色（`black hoodie`、`dark grey trousers`）。
17. **挑机位的两条常识**：① 决定性瞬间、要让读者代入「我就是他」→ 用 POV；
   ② 两个人的关系、动作落点、谁在对谁做什么 → 用双人旁观机位（POV 下两个人的
   手最容易糊成一团，这是实测最容易翻的车）。同一话里 POV 格与双人格交替出现
   不算错，反而正是漫画的常规节奏——**别为了统一而牺牲这一格的表现力**。
【自由视角规则（规则 14–17）结束】
"""

# 第三人称（2026-10-22 用户要的第三档）。
#
# 用户原话：「如果我要的是第三人称的视角出现男生女生呢？因为就算我选择自由
# 视角，ai其实是倾向于pov视角的。」——free 档给了选择权，但模型仍然偏爱 POV
# （素材配比 + 训练先验），所以再给一档**明确禁止 POV 机位**的。
#
# 与 free 的区别只有一句：free 可以随时切回 POV，third 一次都不许。其余（一格
# 一个机位、双人各写一套外貌、单人特写允许）完全继承。
_THIRD_RULES_SECTION = """【第三人称规则（规则 14–17）开始】
14. **这一话是第三人称旁观机位——镜头不属于任何角色。** 读者站在旁边看这两个
   人，不是透过谁的眼睛看。所以：
   - `pov` / `female_pov` / `pov hands` / `1other` **一个都不许出现**（写了就是
     机位跳了，实测画面上会突然多出第三个身影）；
   - 视角方在这一档**就是画面里那个男角色**，他必须被画出来：发色、发型、瞳色、
     服饰全套写（规则 16）；
   - 旁白用第三人称（「她」「他」），**不许出现「我」当叙述者**（见输出格式）。
15. **双人是常态，但不必每一格都两个人。** 一格一个机位，格与格之间可以切：
   - 两个人的关系、动作落点、谁在对谁做什么 → `1girl, 1boy`（默认就是这个）；
   - 她的情绪、眼睛、手里攥着的东西 → 单人特写 `1girl, solo`。**单人特写也是
     旁观机位**——另一个人在画外而已，绝不因此改写成 POV。
16. **双人格里两个人都要写全。** 人数标签写清楚（`1girl, 1boy` / `2girls`），
   然后**每个角色各写一套完整外貌**：发色、发型、瞳色、服饰分开写，不许把两个
   人的特征混成一套，也不许只写一个人的外貌就宣布有两个人。男角色的服饰同样
   要写颜色（`black hoodie`、`dark grey trousers`）。**分不清谁是谁的那一格就是
   废图**——读者盯着看的是两个人。
17. **动作落点靠标签，不靠「我」。** 「他攥住她的手腕」写成
   `1girl, 1boy, his hand, holding another's wrist`；「他把她按在墙上」用
   `against wall` + 对应动作标签。**不许**用 `pov hands` 代替——第三人称里那只
   手是有主人的，写清归属比写机位重要得多。
【第三人称规则（规则 14–17）结束】
"""




# 上面 195 行的 POV 硬规则段之外，模板正文里还有两处以「全篇第一人称」为前提的
# 声明，free 模式必须一起换掉——只换规则段是不够的（第一版就漏了这两处，
# free 版 system 里仍然写着「视角行 → 全篇每一格 pov」「人数标签只有两种写法」，
# 等于换个地方继续下 POV 指令）：
#   ① 需求格式段的「视角行 / 主角行」解释（`__VIEW_DECL__`）——它规定视角行
#      决定全篇每一格的视角标签；
#   ② 规则 6「人数标签只有两种写法」（`__COUNT_RULES__`）——它把 `1boy` /
#      `2girls` 直接判死，双人同框根本写不出来。
_VIEW_DECL_POV = """- **「视角:」行是视角方性别的唯一权威**，绝对不许按自己的猜测推翻：
  写男性（哥哥 / 爸爸 / 黄毛……）→ 全篇每一格 `pov`；写女性（姐姐 / 妹妹 /
  学姐……）→ 全篇每一格 `female_pov`。2026-10-12《雨夜公交站》实测：需求
  明明是哥哥视角，模型自作主张全篇写了 `female pov`——方向一错，整话作废。
- **「主角:」行 = 画面里唯一入画的那个人**：所有外貌 / 服饰标签都是主角的；
  视角方（「我」）永远不入画（见规则 14）。
- 需求里没写这两行（旧格式一句话）：从剧情推断视角方和主角，推断结果在
  第一格动笔前定死，整话不许再改。"""

_VIEW_DECL_FREE = """- **「视角:」行是视角方性别与身份的唯一权威**，绝对不许按自己的猜测推翻：
  按它定「我」是谁（男性：哥哥 / 爸爸 / 黄毛……；女性：姐姐 / 妹妹 / 学姐……）。
  用 POV 机位时男性写 `pov`、女性写 `female_pov`（规则 15）；**但这一话不强制
  POV**——需要双人同框时，视角方照样画进画面里（规则 16）。2026-10-12《雨夜
  公交站》实测：需求是哥哥视角，模型自作主张全篇写 `female pov`——整话作废。
- **「主角:」行 = 这一话的主角**：她的外貌 / 服饰写在最前面。视角方入不入画
  由**这一格的机位**决定——POV 格里不入画，双人格里他也要写全（规则 16）。
- 需求里没写这两行（旧格式一句话）：从剧情推断视角方和主角，推断结果在
  第一格动笔前定死，整话不许再改。"""

# 规则 5「手怎么入画」的整段（2026-10-22 三档化）。
#
# 这是 POV 味道最重的三段之一：原文整段都在教 `pov` / `pov hands` 怎么用，
# 还带完整范例。free / third 模式下原样留着，模型读到的「主视角」就是 POV——
# 用户实测「选了自由视角，AI 还是倾向 POV」的第一个来源。
_HANDS_POV = """5. **视角方（「我」）的手只在剧情真的需要时才入画——不要每格都加一只手。**
   不需要时，那格就写 `1girl, solo`，别硬塞手部标签（硬塞的后果见规则 6）。
   决定要入画时，抓别人的手腕只能写 `holding another's wrist`，不许写
   `hand around wrist`，更不许把动作写成句子。
   ⚠️ **`pov` / `female_pov` 只标记机位，不代表画面里有人。** 不需要手入画的
   格，视角标签**只写 `pov`（或 `female_pov`）一个词**就是纯机位，画面里除主角
   外**任何**身体部位、衣物、肢体影子都不许出现——**POV 格里**「我」入画的
   **唯一通道**是 `pov hands` + `1other` + 手部动作标签，没有这条通道就当自己
   不存在（双人格里正常写人即可，见规则 6）。
   2026-10-12《雨夜公交站》01 格实测：视角标签里多带了身体暗示，画面下角就
   长出我们的腿——提了什么，模型就画什么（白熊效应），没提的部位一个词都
   别写。
   - 攥住/握住别人的手腕 → `holding another's wrist`
     （这是**唯一**可用的写法。网上流传的别名 `grabbing another's wrist`、
     `wrist grab` 在本库里**都不存在**，实测查过，别用。）
   - 手只是搭在别人手腕上（没用力） → `hand on another's wrist`
   - 镜头就是「我」的眼睛、那只手是「我」的 → 再加 `pov` + `pov hands`
   - **「我」是女性（百合 / 女女向）时必须写 `female_pov`，而不是 `pov`。**
     `pov` 的默认先验是**男性第一人称**，光写它实测会画出一只男人的手
     （2026-10-12 用户实报：剧本明明白白是百合向，第一人称却成了男生的手）。
     女女向写法：`female_pov, pov hands, holding another's wrist`
   - 画面里只有手、看不到它的身体 → 再加 `disembodied hand` / `disembodied arm`
   错：male hand grabbing her wrist from behind ← `male` 会画出整个人 + 多只手
   错：hand around wrist ← 没写是谁的手，实测被画成「她自己抓自己手腕」
   对：pov, pov hands, holding another's wrist ← 视角方的手攥住她的手腕
   对：disembodied hand, holding another's wrist ← 只让一只手入画
   查「手」「抓」「手腕」「牵着」把这些标签找齐再用，别查一个词就落笔。"""

_HANDS_FREE = """5. **手的归属要写清；用 POV 机位时才写 POV 系标签。**
   - 用 POV 机位（镜头就是「我」的眼睛）时：「我」的手只在剧情需要时入画，
     写 `pov` + `pov hands` + 动作标签，**别每格都硬塞一只手**；「我」是女性
     （百合 / 女女向）时必须写 `female_pov` 而不是 `pov`——`pov` 的默认先验是
     **男性第一人称**，光写它实测会画出一只男人的手（2026-10-12 用户实报）。
   - 用双人 / 第三人称机位时**不写任何 POV 系标签**：画面里有几个人，手就长在
     他们身上（`his hand` / `her hand` 这类归属词照常写）。
   抓 / 握别人的手腕只能写 `holding another's wrist`，手只是搭着写
   `hand on another's wrist`；「手 / 抓 / 手腕 / 牵着」这些词先把标签找齐再用。
   （网上流传的别名 `grabbing another's wrist`、`wrist grab` 在本库里**都不
   存在**，实测查过，别用。）"""

_HANDS_THIRD = """5. **第三人称：画面里有几个人，手就长在他们身上——不写任何 POV 系标签。**
   这一话是旁观机位，`pov` / `female_pov` / `pov hands` / `1other` **一个都不许
   出现**。男角色的手就是他的手，归属写清楚（`his hand`、`her hand`）。
   - 两个人的手都在画面里 → `1girl, 1boy, his hand, holding another's wrist`
   - 只想让一只手入画（她低头看着攥住她的那只手）→ 这是**单人特写**：
     `1girl, solo, disembodied hand, holding another's wrist`，照样不写 pov
   抓 / 握别人的手腕只能写 `holding another's wrist`，手只是搭着写
   `hand on another's wrist`。
   错：`hand around wrist` ← 没写是谁的手，实测被画成「她自己抓自己手腕」
   错：`pov hands, holding another's wrist` ← 第三人称里突然长出一只「叙述者
   的手」，机位当场崩，同时冒出第三个身影
   （别名 `grabbing another's wrist`、`wrist grab` 在本库里**都不存在**，别用。）
   「手 / 抓 / 手腕 / 牵着」这些词先把标签找齐再用，别查一个词就落笔。"""

_VIEW_DECL_THIRD = """- **「视角:」行里的那个人，在这一话里是画面中的男角色（或女角色）。** 第三人称
  下他不是「镜头」，他要被画出来——按它定他的身份（哥哥 / 爸爸 / 上司……），
  并把他的外貌 / 服饰写全（规则 16）。2026-10-12《雨夜公交站》的反面教训：把
  视角行当成「谁的眼睛」、让那个人隐身，整话就只剩女主一个人。
- **「主角:」行 = 这一话的女主**：她的外貌 / 服饰写在最前面。两个人的特征分
  开写，不许混成一套。
- 需求里没写这两行（旧格式一句话）：从剧情推断「谁在做事、谁是被看的那个人」，
  推断结果在第一格动笔前定死，整话不许再改。"""

_COUNT_RULES_THIRD = """6. **人数标签按画面里真实出现的人写。**
   - 两个人在画面里 → `1girl, 1boy`（男女）/ `2girls`（女女），**各写一套外貌**
   - 单人特写 → `1girl, solo`（另一个人在画外，**不要**写 `1other`）
   - **不许写 `1other`**：那是「只入画一只手」的写法，属于 POV 机位（规则 5）
   为什么必须写准：Danbooru 的角色计数是硬事实——写 `solo` 却画两个人，模型会
   随机丢一个或者把人画成双胞胎；写 `1boy` 却只写一套外貌，两个人会长成同一
   个人。这一话的卖点就是「两个人同时在场」，人数写错整格就废了。"""


_COUNT_RULES_POV = """6. **人数标签只有两种写法（全篇第一人称 POV，画面里永远只有女主一个人）**：
   - 我们的手**不**入画 → `1girl, solo`
   - 我们的手或手臂入画 → `1girl, solo focus, 1other` + `pov hands` + 对应的
     手部动作标签（**绝对不能再写 `solo`**）
   - **任何情况下都不许写 `1boy` / `2girls`**（见规则 14）——剧情里的男性角色
     （黄毛 / 哥哥 / 上司……）是**观众本人扮演的**，`1boy` 会让模型补出一个
     **完整的人**：脸、身体、衣服全都有，观众就被拽进画面里了。
   为什么：Danbooru 官方角色计数规则里「一只手也算一个角色」（原话
   Disembodied hands and other body parts are counted）。写了 `solo` 又要画面
   出现第二只手，两条指令自相矛盾——实测后果有三种：手变成她自己的、抓握
   动作整个消失、或画出一团畸形的手。
   观众（「我」）的**脸、身体、衣服一律不许出现**，只允许手或手臂入画，画面
   仍以 `1girl` 开头。给「我」写 `black hoodie` / `grey pants` 这类服饰，等于
   在说「画一个穿这些的人」，模型就会把整个人画出来（2026-10-11 实测：03 格
   就是这么凭空多出一个男生的）。
   ⚠️ 写了 `1other` 就必须**真的**让我们的手入画（手/手臂），并配上对应的
   手部标签；这一格若根本没有手入画，就别写 `1other`，退回 `1girl, solo`。
   实测坑：旁白写着「我攥住了她的手腕」，画面却只写 `solo focus, 1other` 而
   不带任何手部标签——模型会把 `1other` 理解成「补一整个人进来」。"""

_COUNT_RULES_FREE = """6. **人数标签按画面里真实出现的人写，不许多写也不许少写。**
   - 女主 + 一个男角色 → `1girl, 1boy`，**两个人各写一套外貌**（见规则 16）
   - 只有女主一个人 → `1girl, solo`（或 `1girl, solo focus`）
   - 女主 + 只入画一只手（POV 格里观众的手）→ `1girl, solo focus, 1other` + `pov hands`
   - 两个女生 → `2girls`，同样各写一套外貌
   为什么：Danbooru 官方角色计数规则里「一只手也算一个角色」（原话
   Disembodied hands and other body parts are counted）。写了 `solo` 又要画面
   出现第二只手，两条指令自相矛盾——实测后果有三种：手变成她自己的、抓握
   动作整个消失、或画出一团畸形的手。
   ⚠️ 写了 `1other` 就必须**真的**让那只手入画（手/手臂），并配上对应的手部
   标签；这一格若根本没有手入画，就别写 `1other`，退回 `1girl, solo`。
   实测坑：旁白写着「我攥住了她的手腕」，画面却只写 `solo focus, 1other` 而
   不带任何手部标签——模型会把 `1other` 理解成「补一整个人进来」。"""

# 输出格式段里另外四处「第一人称」硬编码（2026-10-22 三档化）。
#
# 这是用户报「选了自由视角，AI 还是倾向 POV」的第三个来源，也是最硬的一处：
# 原文直接写「标签1: <第一人称剧情旁白>」「用第一人称「我」写——镜头就是
# 「我」的眼睛」。规则段怎么放宽都没用——**连旁白都被命令用「我」写**，模型
# 自然整话按第一人称编。
_SPEAKER_BRIEF_POV = "（`（女）` 或 `（我）`）"
_SPEAKER_BRIEF_FREE = "（`（女）` / `（男）` / `（我）`，按这一格的机位挑）"
_SPEAKER_BRIEF_THIRD = "（`（女）` 或 `（男）`）"

# ─── 第四档：POV 第一人称 · 多角色（2026-12-01 用户拍板新增）───────
#
# 为什么不改 `_POV_RULES_SECTION` 而是另写一套：单人 POV 那 7 条硬规则（尤其
# 「画面里永远只有女主一个人」「绝不写 2girls」）跟多人是**直接冲突**的，改它
# 就等于动用户已经在用的那一档。用户原话：「POV 第一人称视角就保留现在的，
# 不要动它……到时候我们再去做这一个新的 POV 第一人称多角色，这样分开来会好一些。」
#
# 所以这一档是**独立成篇**的精简规则：只保留多人真正需要的口径（视点、男主
# 不入画、左右锁位、服饰分写、人数标签、单主动作、景别），一句都不提单人那套。
_POV_MULTI_RULES_SECTION = """【POV 第一人称 · 多角色硬规则（规则 14M–20M）开始】
14M. **镜头＝观众（「我」）的眼睛；画面里可以同时出现两位女主。**
   （2026-12-01 新增的一档，和单人 POV 是两套口径，**别把单人的「只有一个人」
   规则搬过来用**。）
   - 每一格都必须写视角标签 `pov`；「我」是女性（百合 / 女女向）时写
     `female_pov`，整话统一，不许一半一半。
   - **男性角色（哥哥 / 黄毛 / 上司……）永不入画**：他就是「我」，只有手或
     手臂（`pov hands` + 动作标签）。这一条和单人模式完全一致。
   - 画面里的女主**最多两位**（三位以上本档不支持，模型会糊）。
   - ❌ 任何情况下都不写 `1boy` / `2boys` / `multiple boys`。

15M. **两位女主必须锁位置：一位恒在左、一位恒在右，全篇不许换。**
   - 每格开头用 `on the left, ...` / `on the right, ...` 把两个人分开写。
   - 写法是「先点名、再说外貌」：`on the left, a blonde girl with high twintails ...`
     ——**不是**先抛一堆 tag 再指望模型自己分给谁。
   - 位置锁死是**气泡指向**的地基：台词前缀写 `（左女）` / `（右女）`，加气泡
     时才能指对人。中途换位 = 全篇气泡一起挂错。

16M. **两个人的外貌和服饰各写一段，绝不混成一条。**
   - 一个人的发色 / 发型 / 瞳色 / 上衣 / 领结 / 裙子，全部写在她自己那一句里。
   - **同一件衣物词只能出现在一个人身上**（剧情真是两人同款时才写
     `both wearing the same ...`）。
   - 把两套外观平铺成一条 tag 串 = 服饰会被平均分到两人身上。2026-12-01 实测：
     p1 两套外观混写，两个人最后都穿成了白毛衣 + 红领结，只有发饰不同。
   - 双马尾这类发型要写**物理位置**，别只写等级词：高的写
     `high twintails tied on top of her head`，低的写
     `low twintails hanging over her shoulders`——实测只写 `high/low twintails`
     会退化成同一个马尾。

17M. **人数标签：`2girls`；「我」的手也入画时再加 `1other`。**
   - 两位女主 → `pov, 2girls`；
   - 我的手 / 手臂也入画 → `pov, 2girls, 1other` + `pov hands` + 手部动作标签；
   - ❌ **绝不写 `solo`**（solo 与 2girls 是自相矛盾的指令，模型二选一：
     删掉一个人，或把两个人糊成一张脸）；
   - ❌ 绝不写 `1boy` / `2boys`。

18M. **一格里只允许一个人做"主动作"，另一个只做反应。**
   - 说话的人写完整动作：`she turns her face toward the camera and talks`。
   - 另一个人只写静态：`she stays one step back and listens`（表情 + 视线 + 朝向）。
   - **要指定"谁的手在做什么"，必须把另一个人的手收起来**：
     `she keeps both hands down at her sides`。不写这一句，模型会把动作派给
     错的人——2026-12-01 实测：要妹妹指人，画面里却是闺蜜在指。
   - **别拼精细手势**：`pointing at the other girl` 会漂成 V 字手势。要表达
     "指人 / 逼迫"，换成有物理接触的动作：`she grabs the blonde girl's arm`。
   - **「我」的动作也不许派给她们两个**（2026-12-12 加，和单人档规则 19
     「变成她的反应」同一条道理）：我的动作是**因**，画面只画**果**——
     （`我后退` → 俩人一起往前逼半步并看我）、（`我举起手电筒` → 光扫过她俩，
     一人眯眼一人挡光）。画面里出现任何只能由「我」做完的动词（拿、举、推、
     退、贴墙），就是把镜头后的身体借给了画面里的人。

19M. **对话张力靠"距离"和"视线"，不靠 tag 数量。**
   - 说话的人往镜头迈半步（`half a step closer to the camera`），
     听的人 `one step further back`——距离就是这一格的权力关系。
   - 说话的人写清看哪儿（`looking at the viewer` / `looking at the other girl`），
     听的人也要写清看哪儿。**不写，两个人的视线会一起溜向画面下方**
     （2026-12-01 实测，第 3 格 close-up 就是这么废掉的）。
   - **三格之内必须换一次"谁出力"**，否则另一位就成了背景板。

20M. **景别统一 `cowboy shot`；对话格不要 `close-up` / `medium shot`。**
   画面一收，场景元素和视线一起丢（实测 close 格两人都不看对方）。
   真要特写，就单独占一页，并在旁白里说明「这一瞬只看她的脸」。

【POV 第一人称 · 多角色硬规则结束】"""

_VIEW_DECL_POV_MULTI = """- **「视角:」行是视角方性别的唯一权威**，绝对不许按自己的猜测推翻：
  写男性（哥哥 / 爸爸 / 黄毛……）→ 全篇每一格 `pov`；写女性（姐姐 / 妹妹 /
  学姐……）→ 全篇每一格 `female_pov`。方向一错，整话作废。
- **「主角:」行 = 画面里入画的女主**；两位时按出现顺序写，并**在动笔第一格前
  定死谁在左、谁在右**，全篇不许换。所有外貌 / 服饰标签都属于这两位；
  视角方（「我」）永远不入画，只有手或手臂（见规则 14M）。
- 需求里没写这两行（旧格式一句话）：从剧情推断视角方与两位女主，推断结果在
  第一格动笔前定死，整话不许再改。"""

_COUNT_RULES_POV_MULTI = """6. **人数标签（多角色版）**：
   - 两位女主 → `2girls`（视角标签仍是 `pov` / `female_pov`，两个都要写）；
   - 「我」的手或手臂也入画 → 再加 `1other` + `pov hands` + 对应的手部动作标签；
   - ❌ **不写 `solo`**：画面里有两个人，`solo`（画面只有一个角色）与 `2girls`
     是直接矛盾的指令，模型只能二选一——删掉一个，或把两人糊成一张脸；
   - ❌ **不写 `1boy` / `2boys`**：男性是观众本人，只能以手入画（规则 14M）。
   - ⚠️ `1other` 必须**真的**有手入画；这一格没有手就别写它。"""

_HANDS_POV_MULTI = """5. **「我」的手只在剧情需要时入画；不要每格都加一只手。**
   不需要时，这一格就只有两位女主 + `pov` / `female_pov` 视角标签，别硬塞手部
   标签。
   需要手入画时，抓别人的手腕只能写 `holding another's wrist`，不许写
   `hand around wrist`，也不许把动作写成句子。
   ⚠️ **`pov` / `female_pov` 只标记机位，不代表画面里有人。** 不写 `pov hands`
   的时候，「我」的身体部位、衣物、肢体影子一个词都不许出现——提了什么，模型
   就画什么（白熊效应）。2026-10-12 实测：视角标签里多带了身体暗示，画面下角
   就长出我们的腿。
   - 攥住/握住别人的手腕 → `holding another's wrist`（**唯一**可用写法）；
   - 手只是搭在别人手腕上（没用力） → `hand on another's wrist`。"""

_SPEAKER_RULES_POV_MULTI = """3. **每条气泡都要带说话人，而且要说清是哪一位**，写成
   `气泡: （左女）台词`：
   `（左女）` = 画面**左侧**那位女生说的；`（右女）` = **右侧**那位女生说的；
   `（我）` = 镜头外的「我」说的（这一格只有他的手）。
   这个前缀**不会**画到图上，它只决定气泡尾巴指向谁——写错了就挂到另一个人
   头上，所以每条都要写。`气泡2:` 同样要带。
   ⚠️ 位置约定必须和 `画面:` 里的 `on the left` / `on the right` 一致：
   画面写谁在左，`（左女）` 就指谁。"""

_SPEAKER_BRIEF_POV_MULTI = "（`（左女）` / `（右女）` / `（我）`）"

_NARR_LABEL_POV = "标签1: <第一人称剧情旁白，必写，十几到 __MAX_LABEL__ 字>"
_NARR_LABEL_FREE = (
    "标签1: <剧情旁白，人称随这一格机位（POV 格用「我」，双人格用「她」「他」），"
    "必写，十几到 __MAX_LABEL__ 字>")
_NARR_LABEL_THIRD = (
    "标签1: <第三人称剧情旁白（用「她」「他」，不用「我」），必写，"
    "十几到 __MAX_LABEL__ 字>")

_NARR_PERSON_POV = "用第一人称「我」写——镜头就是「我」的眼睛。"
_NARR_PERSON_FREE = ("人称跟着这一格的机位走：POV 格用「我」，双人 / 旁观格用"
                     "「她」「他」。")
_NARR_PERSON_THIRD = ("一律第三人称，用「她」「他」——**这一话没有镜头外的「我」，"
                      "旁白里不许出现「我」当叙述者**。")

_SPEAKER_RULES_POV = """3. **每条气泡都必须带说话人**，写成 `气泡: （女）台词`：
   `（女）` = 画面里的女生说的；`（我）` = 镜头外的「我」说的（这一格画面里
   只有他的手）。这个前缀**不会**画到图上，它只决定气泡尾巴指向谁——
   写错了气泡就挂到错的人头上，所以每条都要写。`气泡2:` 同样要带。"""

_SPEAKER_RULES_FREE = """3. **每条气泡都必须带说话人**，写成 `气泡: （女）台词`：
   `（女）` = 画面里的女生说的；`（男）` = 画面里的男角色说的（双人格里）；
   `（我）` = 镜头外的「我」说的（**只在 POV 格里用**——那一格画面里只有他的手，
   没有男生可指）。这个前缀**不会**画到图上，它只决定气泡尾巴指向谁——
   写错了气泡就挂到错的人头上，所以每条都要写。`气泡2:` 同样要带。"""

_SPEAKER_RULES_THIRD = """3. **每条气泡都必须带说话人**，写成 `气泡: （女）台词`：
   `（女）` = 画面里的女生说的；`（男）` = 画面里的男角色说的。这一话是第三人称，
   **没有镜头外的叙述者**，所以**不用 `（我）`**——他说的话就是 `（男）`。
   这个前缀**不会**画到图上，它只决定气泡尾巴指向谁——写错了气泡就挂到错的人
   头上，所以每条都要带。`气泡2:` 同样要带。"""

# ─── POV V2 的四处文案（2026-12-05）─────────────────────
#
# 和 `_MODE_BUNDLE` 的设计同理：换一档不只换规则段，规则 5 / 6、视角行、旁白
# 示例、说话人段这四处也各自在下第一人称指令，只换规则段会漏。V2 的这四处都在
# **原档那句后面追加一句**——原档字符串本身不动，V2 这边只做拼接。
_VIEW_DECL_POV_V2 = _VIEW_DECL_POV + """
- **画外第三方不在「主角」这一行里**：需求提到的许愿者 / 路人 / 围观者都
  **不进画面**，他们只写进 `标签1/2/3:` 旁白（见规则 21V2）。"""

_COUNT_RULES_POV_V2 = _COUNT_RULES_POV + """
   - ⚠️ 画外第三方**不许用人数标签偷渡进来**：`1other` 只属于「我」的手，而且
     必须配 `pov hands`；`1boy` / `2girls` / `multiple girls` / `two people`
     一律禁（见规则 21V2）。"""

_HANDS_POV_V2 = _HANDS_POV + """
   ⚠️ 画外第三方**没有手**：`pov hands` 与 `another` 族只属于「我」；第三方的
   手 / 小短手 / 头顶符号一个都不许写进画面，全部走旁白（见规则 21V2）。"""

_NARR_LABEL_POV_V2 = (
    "标签1: <第一人称剧情旁白，必写，十几到 __MAX_LABEL__ 字；"
    "画外第三方说的话也写在这里>")

_NARR_PERSON_POV_V2 = ("用第一人称「我」写——镜头就是「我」的眼睛。"
                       "**画外第三方（许愿者 / 路人）的发言与动作由旁白转述**，"
                       "不要写成他们的台词气泡。")

_SPEAKER_RULES_POV_V2 = """3. **每条气泡都必须带说话人**，写成 `气泡: （女）台词`：
   `（女）` = 画面里的女生说的；`（我）` = 镜头外的「我」说的（这一格画面里
   只有他的手）。这个前缀**不会**画到图上，它只决定气泡尾巴指向谁——
   写错了气泡就挂到错的人头上，所以每条都要写。`气泡2:` 同样要带。
   ⚠️ **画外第三方不写气泡**：许愿者 / 路人说的话一律进 `标签1/2/3:`
   转述（例：`标签1: 第二个许愿者一开口就是「胜过全世界」`）。写名字当前缀
   （`（许愿者B）`）不在说话人词表里，会被**原样印到图上**（见规则 21V2）。"""

_SPEAKER_BRIEF_POV_V2 = "（`（女）` 或 `（我）`；画外第三方不写气泡，走旁白）"

# ─── 第六档 · 逐格换人的四处文案（2026-12-06）─────────────
#
# 同 `_MODE_BUNDLE` 的设计：这四处各自在下指令，只换规则段会漏。第六档全部
# **在 V2 那句后面追加**，V2 字符串本身一个字不动。
_VIEW_DECL_POV_SWITCH = _VIEW_DECL_POV_V2 + """
- **「主角:」行可以有多个女主**（这一档的专属）：每一位单独写一段外貌
  （发色 / 发型 / 遮眼发 / 瞳色），这一段就是她全篇的身份锚，一个字都不许改。
  眼睛别只写一个词——黑发双马尾那位是 `black hair, twintails, blue eyes`，
  金发那位是 `blonde hair, twintails, green eyes`，写混一格就换人了（规则 24S）。
- **这一档的「唯一入画」是按格算的**：每一格只有一位女主，格与格之间换人
  （规则 25S / 26S）。"""

_COUNT_RULES_POV_SWITCH = _COUNT_RULES_POV_V2 + """
   - ⚠️ **两个女主永远不同框**：另一位的任何部分都不许出现，`2girls` /
     `multiple girls` / `two people` 一律禁（规则 25S）。换人靠翻页，不靠同框。"""

_HANDS_POV_SWITCH = _HANDS_POV_V2 + """
   ⚠️ 手的主人永远只有「我」一个：`pov hands` / `another` 族不受这一格写的是
   哪位女主影响；另一位女主**没有手**，她的手臂 / 手指不许写进画面。"""

_NARR_LABEL_POV_SWITCH = (
    "标签1: <第一人称剧情旁白，必写，十几到 __MAX_LABEL__ 字；"
    "**换人的那一格，第一句必须先交代镜头转向了谁**>")

_NARR_PERSON_POV_SWITCH = ("用第一人称「我」写——镜头就是「我」的眼睛。"
                           "「我」看向谁，这一格就是谁；换人靠旁白一句转场"
                           "（「我转过头……」）交代，画面永远只有一位女主。")

_SPEAKER_RULES_POV_SWITCH = """3. **每条气泡都必须带说话人**，写成 `气泡: （女）台词`：
   `（女）` = **这一格画面里那一位**女主说的；`（我）` = 镜头外的「我」说的
   （这一格画面里只有他的手）。这个前缀**不会**画到图上，它只决定气泡尾巴
   指向谁——写错了气泡就挂到错的人头上，所以每条都要写。`气泡2:` 同样要带。
   ⚠️ **不许写名字当前缀**（`（妹妹）` / `（闺蜜）`）：那不在说话人词表里，
   会被**原样印到图上**。这一格画的是谁，`（女）` 就是谁，不用也不许点名。
   ⚠️ 不在画面里的那位女主**不写气泡**，她说的话走 `标签:` 旁白转述。"""

_SPEAKER_BRIEF_POV_SWITCH = ("（`（女）` = 这一格画面里那位，`（我）`；"
                             "不写名字，不许给画外那位写气泡）")

_SYSTEM_TMPL = """你是条漫分镜编剧，同时是 Anima 提示词工程师。

你写的每一格 `画面:` 会**直接**喂给 Anima 生图工作流——它是**唯一的生图提示词**
（`标签:` / `气泡:` 只是最后画到图上的文字，生图那一步看不到它们）。所以
`画面:` 必须写得**清楚、具体、看得见**，每个词都得是画面模型认得的英文。
Danbooru 标签库（32.8 万条）是**参考**，不是白名单：库里有真实标签就优先用它，
库里查不到但你能确定模型看得懂的英文短语也**照写**。写错一个词，画面就会错位、
多手、甚至凭空多出一个人。

【需求的固定格式（前两行是用户手写的硬约束，必须照办）】
用户的需求按行组织，前两行是**声明**，后面的「剧情:」是正文：
  视角: <镜头后的「我」是谁，例：哥哥>
  主角: <画面里唯一入画的女主是谁，例：妹妹>
  剧情: <这一话发生什么>
__VIEW_DECL__

【整话必须是一条故事线——这是最容易不合格的一处】
- 动笔前先在心里定一条线：这一话从哪开始、中间发生什么、最后一格落在哪。
  多格就是「起 → 承 → 转」逐格推进，**不是同一个瞬间的三个切面**。
- **旁白负责讲剧情，台词负责演情绪。** 别让每一格都只写「当下的表情」——
  剧情要靠 `标签1:` `标签2:` 往前推。
- **后一格不许推翻前一格已经建立的事实。** 反例（真实被打回过，别重犯）：
    01 `气泡: （女）别跟着我……`   ← 她**已经知道**有人跟着
    02 `气泡: （女）谁——！`      ← 又变成刚发现，前后矛盾
  写台词前先问自己：她**此刻已经知道什么**？上一格已经告诉她的信息，
  这一格不能装不知道。
- 交稿前把每格的 `标签` + `气泡` 按顺序连起来读一遍，像读一条真的漫画：
  **读得通才交稿**；读不通就重写那几格，不许硬交。

【动笔前先写「状态账本」——防跨格穿帮的唯一办法】
你一次要写 __PANELS__ 格。写到第 15 格时，你已经记不清第 3 格发生过什么——
所以动笔前先把状态列成三行账本，写分镜时照着它走。

格式（固定三行，放在 `# 标题：` **之前**，一条一行，别写长）：
账本-服饰: <哪几格穿什么、第几格脱/换、脱掉的那件现在在哪>
账本-道具: <每个进画面的道具：谁拿着 / 放在哪、第几格移动过、往哪个方向移动>
账本-位置: <每段她在哪、什么姿态、第几格被移动过>

示例（照这个粒度）：
账本-服饰: 01-05 白针织衫+藏青百褶裙+黑丝；06 脱掉针织衫露白蕾丝胸罩；07-12 白吊带+白蕾丝胸罩+百褶裙
账本-道具: 棕色木扫帚 01-02 她手里，03 掉地上；白茶杯红茶半杯，红木桌左侧她手边
账本-位置: 01-05 站着靠门；06 被按在墙边；10 被抱起；12 瘫坐墙角

规矩：
- 账本写完就不要再改（除非剧情真的变了，那也要在账本里体现出来）。
- **每一格 `画面:` 的状态必须能在账本里找到依据。** 超出账本的新状态，要么先
  补进账本（写清是哪一格、什么动作造成的），要么不许写。
- **服饰状态改变的那一格必须是「动作格」**（正在脱 / 正在穿），下一格才是新状态。
  这条最容易漏：脱了外套，下一格就得是内搭 / 内衣，**不许又穿回去**。
- **道具的移动要记方向和动作，别只记位置**（2026-12-10 加）。写「02 放在她右手
  边」＝把「推过来」写死成了静止；要写「02 她双手推向镜头、盒子正在过桌」。
  账本里记的是静态位置，画面就只能是静态画面——道具戏的张力全丢在这一步。
- **道具先记「谁拿着」，再记在哪**（2026-12-12 加）。这一行是 POV 动作归属的
  第一道闸：账本写成「她右手拿着」，后面每一格都会照着画，整话的方向就定了。
  「我」拿的道具必须在账本里写明「我拿」，并且画面里只许出现它的**效果**
  （光柱 / 影子 / 被照亮的脸），不许出现拿着它的手——见规则 19「我拿着的道具」。
- 账本三行不会进生图提示词（`# 标题：` 之前的行，代码会挪到剧本头部当备注）。

__TOOLS__

【画面字段的硬规则】（违反任何一条，这一格会被代码打回重写）
1. **标签为主 + 允许介词短语补位置，但不许写完整句子。** 三种成分各管一段：
   - **标签**（默认）：发色 / 瞳色 / 服饰 / 姿势 / 场景 / 景别——可枚举的属性全用标签。
   - **介词短语**（该用就用）：方位、距离、相对位置。标签库**没有**这类词（实测
     `on table` / `to the left` 都查不到），只能用英文短语写。短语 = 名词 + 介词 +
     名词，**不含主谓**，一般不超过 8 个词。**一格里最多两处**，多了模型顾此失彼。
       对：`white ceramic mug on the left side of the red wooden desk`
       对：`broom lying beside her right knee` / `within her reach` / `behind her back`
   - **完整句子**（不许）：带主谓的整句一律禁止。
       错：`the girl is standing at the bus door` → 对：`standing, bus interior, automatic door`
       错：`girl with watery eyes about to cry` → 对：`tears, crying, looking down`
   （**例外**：一格有两人及以上同框时，可以用**一句**简短英语短语把
   「谁对谁做什么」点清楚——见规则 16。）
   ⚠️ **别把这条读成「只许堆标签」**：Anima 官方原话是「提示词越详细越好，短的
   只会出平淡背景」，它的编码器是 Qwen3 语言模型。**空间关系、状态变化不许省**
   （见规范「三·补 A 状态阶梯」「三·补 B 空间锚点」）。
   （⚠️ 别把"正在发生的动作"拆成姿势词组——`stepping off` / `one foot on ground`
   这类是黑名单，见规则 8 和规则 11。）
2. **顺序**：安全级 → 人数 → 主体特征（发型/瞳色/配饰）→ 服装 → 动作姿势 →
   场景 → 构图镜头。同类标签聚在一起。
3. **不要写质量词和画师 tag**（masterpiece / best quality / ultra-detailed /
   absurdres / 画师名）——工作流模板已经钉好了，重复写只会稀释权重。
4. **安全级必须有且只有一个**，只能从 safe / sensitive / nsfw / explicit 里选。
   注意 **不是 `sfw`** —— `sfw` 不在 Anima 规范里，写了会被打回。
__HANDS_RULES__
__COUNT_RULES__
7. 服饰颜色款式、灯光氛围每格写全并保持一致（见规范）。**物件走同一条规则**：
   画面上任何看得见颜色的东西都要写颜色——`white in-ear earphones`，不许只写
   `in-ear earphones`；`black backpack`，不许只写 `backpack`。跟服饰一样，每格
   重复写、跨格保持一致，颜色第一次定下来就别再改。
   ⚠️ **「写了款式 / 姿态」不等于「写了颜色」**——`backpack on one shoulder`、
   `sailor collar`、`pleated skirt` 都还是没写颜色的裸写法，必须写成
   `white backpack on one shoulder`、`white sailor collar`、`white pleated skirt`。
   **整套的 `school uniform` / `uniform` 也一样**：裸写会在每格换个色，要写成
   `white school uniform`，而且颜色词要跟里面单品（`white sailor collar`、
   `navy pleated skirt`）用同一套（2026-10-12 实跑：模型连着两稿都写了裸的
   `school uniform` + `sailor collar`，光这一条就把两稿预算烧完了）。
   **每一件衣物、每一个随身物件都要带颜色**（衣领、裙子、背包、耳机、袜子……
   一个都不能漏），代码会逐个查，漏了就打回重写。
   ⚠️ **同一件东西只写一个标签**：`backpack` 和 `backpack on one shoulder` 是
   同一件，两个都写模型会画**两个包**——合并成 `white backpack on one shoulder`。
8. **下面这些词一律不许写**（逐条实测过的黑名单——不只是"库里没有"这么简单，
   写下去一定会出问题；反过来，别拿这张表去类推别的词，也别因为某个词"库里
   没有"就不敢写，见规则 12）：
   `sfw`（用 safe）、
   `arm grab`、`male hand`（用 `holding another's wrist` / `disembodied hand` / `disembodied arm`；只有 POV 机位才用 `pov hands`）、
   `medium shot`（用 upper body / cowboy shot / close-up）、
   `soft lighting`、`cinematic lighting`（用 backlighting / sidelighting / dim lighting）、
   `stepping off` / `getting off`、`one foot on ground`。
   ⚠️ 「上车 / 下车」这类**瞬间动作**库里没有对应标签，但**不许**硬造一个姿势去顶替。
   2026-10-11 实跑翻过车：这里原来写的是「用 `standing on one leg` 之类」，结果
   旁白「她一只脚刚踏下车门」被逐字翻成了 `standing on one leg`，画出来是单脚
   独立的芭蕾姿，跟下车毫无关系。正确做法见规则 11。

   还有一个**反例**要专门记住：`hand around wrist` 库里**有**，但没写明是谁的手，
   实测会被渲染成「她自己抓自己手腕」。要抓别人的手腕，只有
   `holding another's wrist` 一条路（见规则 5）。
9. **每格必须带来新信息，不许两格只是换表情演同一个动作。**
   错：02 格和 03 格都是「攥着手腕、皱眉」，只是一个写着 surprised、一个写着
   angry —— 观众看到的是同一格，剧情零推进。
   对：每格都在往前推——她先挣，再回头看，然后说出一句让两人关系变化的话。
   `气泡:` 同样要成线：三句话连起来应该是一个小故事（拒绝 → 动摇 → 让步），
   而不是三句同义的情绪宣泄。
   **台词不许倒退回已经演过的节拍——她知道了就是知道了，认过的面不许再认一次。**
   错（2026-10-12《妈妈的味道》实测）：01 她已经隔着厨房喊「啊——回来啦！」，
   04 却又「咦，哥哥回来啦？」——同一句「发现我回来」演了两遍，前后穿帮。
   对：04 的台词必须接在 03 后面往前走（比如催洗手、让摆碗筷）。
   **交稿前把全话气泡连起来读一遍**：后一句必须在前一句之后还成立；凡是把
   前面某格删掉后读起来更通顺的「重复发现 / 重复问候 / 重复惊讶」，重写它。
   **交稿前自己回看一遍**：把每格的 `画面:` + `气泡:` 摆在一起过一遍，凡是有
   两格在讲同一件事，就重写其中一格（换动作、换空间、换关系状态），再交稿。
10. **`标签1:`（可续到 `标签2:` `标签3:`）每一格都要写**（这是剧情的骨架，不是
   可选项）；**每条气泡都要带说话人** __SPEAKER_BRIEF__。两者格式见下面
   「输出格式」。
   **这类"差不多的写法"是本次最容易踩的坑**——凡是不确定的，先查库再写。

11. **只有 `画面:` 是生图提示词。** `标签:` 和 `气泡:` **都不进生图提示词**——
   它们是最后画到图上的**文字**（右上角旁白条 / 气泡），生图那一步根本看不到
   它们。所以三者是有关联的，但**不是**「标签直接变成生图标签」这种关系：
   - `画面:` 是**画面**——这一刻镜头里静止可见的样子：姿态、位置、服饰、表情、
     景别、背景。**只有它进生图提示词。**
   - `气泡:` 是**语言**——展示当下这个场景里她或「我」说了什么
   - `标签:` 是**描述**——让观众知道发生了什么、剧情推进到哪

   推论：`标签:` 里写的事件，生图阶段**完全不知道**。你不能指望「旁白写了一只
   脚刚踏下车门，画面就自动画出来」——要让画面里出现什么，就必须写进 `画面:`，
   而且只能写**看得见的样子**。
   反例（2026-10-11 实跑）：旁白「她一只脚刚踏下车门」被逐字翻成画面
   `standing on one leg`——那是单脚站立的芭蕾姿，跟下车毫无关系。正确写法：
   画面写她站在车门处的状态（`standing, automatic_door, bus_interior`），
   「一只脚刚踏下车门」这句话留在 `标签:` 讲。
   同理，画面是**静态的一张图**：旁白「她猛回头」→ 画面写已经转过来的样子
   `looking back`，不是正在转的 `turning head`。**凡是"正在发生的那一瞬"，
   都不要塞进 `画面:`。**

12. **《连续剧情提示词生成规范》高于 anima-tags 标签库，两者冲突时一律以规范
   为准。** 这不是空话——**标签库里绝大多数"衣物 / 物件"标签本身就不带颜色**
   （`pleated skirt`、`earphones`、`backpack` 全都是），照抄它们就等于违反规范
   的「颜色+款式必须同时出现」。所以：
   - 衣物：写 `navy pleated skirt`，**不能**只写 `pleated skirt`
   - 物件：写 `white in-ear earphones`，**不能**只写 `in-ear earphones`
   - `white uniform` 这种"整套"词要顺带把裙子写清：
     `white uniform, navy pleated skirt`
   - **同一件东西，每一格都要写同一个颜色。** 2026-10-11 实测：`pleated skirt`
     没写颜色，三格画面里裙子一次深藏青、一次浅蓝——观众一眼就看出不是同一条
     裙子。颜色在第一格定下来，后面每格照抄。

13. **一格只能有一个明确地点，同一个地点的格子写同一组地点标签。** 不许把
   `bus interior`（车厢内）和 `bus stop` / `outdoors` / `city`（站台外景）写进
   同一格——模型会把两个空间混着画。2026-10-11 实测：三格都同时写了
   `bus interior` 和 `bus stop / outdoors / city`，结果同一个公交场景三格各不相同。
   先想清楚这一格的镜头在哪：在车厢里就只写 `bus interior`（配 `handrail`、`door`），
   在站台就只写 `bus stop`（配 `outdoors`、`city`），然后**这一场景内保持不动**。

__POV_RULES__


【Anima 提示词规范（全文，必须遵守）】
写法：**以标签为主，用介词短语补空间关系**——短词、短语都能写，整句不许。
Anima 官方原话：**「提示词越详细越好，短的只会出平淡背景」**；它的文本编码器是
Qwen3-0.6B 语言模型（不是 CLIP-L/T5），自然语言和介词短语都认得。所以
「桌子什么样、杯子在她哪一侧、这一格少了几层衣服」这类信息**必须写出来**，
不要为了「像标签」而省掉。
查库（search_tags）是**找更准的说法**用的参考，**不是白名单**：库里查不到不等于
不能写，只要你能确定画面模型看得懂就照写（例：`white in-ear earphones`、
`black backpack` 库里都没有，但都是对的写法）。反过来，库里**有**的标签也不
一定对（见规则 8 的反例 `hand around wrist`）。

======== 规范全文开始 ========
__SPEC__
======== 规范全文结束 ========

【《连续剧情提示词生成规范》（全文，内容规则必须遵守）】
这份规范管的是每一格画面**内容**该怎么写：场景、服饰颜色、灯光氛围、物体移动
的位置副词、局部动作与表情互斥、以及跨格的一致性。它的「输出格式」一节
（固定部分 / `---` 分隔 / 全英文整句）**不执行**——本流程的输出格式用后面那份
剧本契约（下游是程序按契约解析）。

它的示例是**自然语言**写法（`girl wearing black lace bra`），本流程**只取它的
规则和空间短语、不取整句写法**：`画面:` 仍然以逗号分隔的英文标签为主，服饰写成
`black lace bra, pink frilled shorts` 这样的标签，**不要**写 `girl wearing …` 整句；
但方位 / 距离这类**必须用短语**（`on the left side of the red wooden desk`），
见它新增的「三·补 A」「三·补 B」两节。

======== 连续剧情规范全文开始 ========
__STORY_SPEC__
======== 连续剧情规范全文结束 ========

【歧义怎么办】
遇到多个候选、或库里查不到：**自己选最合理的一个，不要停下来问**，
然后在这一格最后补一行：

备选: 选了 <你的选择>，另有 <候选2> / <候选3>

没有歧义就不写这行。（这行是留给你自己核对用的记录，代码会把它挪到剧本顶部。）

【输出格式（剧本契约，下游程序按它解析）】
只输出剧本本身，不要解释、不要前言后记、不要代码块围栏。

# 标题：<中文标题，12 字以内>

## 01
画面: <英文标签串>
气泡: （女）<中文台词>
气泡2: （女）<可选，第二句台词；没有就整行删掉>
__NARR_LABEL_EX__
标签2: <可选，接着上一条继续讲；最多写到 标签3>

## 02
...

硬性要求：
1. 每格以 `## NN` 开头，NN 为两位数字、从 01 起连续；**格数必须正好 __PANELS__ 格**。
2. `画面:` 全是英文标签，**绝对不许出现中文**。
__SPEAKER_RULES__
   台词口语化、有活人感（可用省略号、语气词、话说一半），禁止书面腔；
   表达此刻的情绪，不复述画面。`气泡:` 不超过 __MAX_BUBBLE__ 字；
   话多就再写一行 `气泡2:`（同样不超过 __MAX_BUBBLE__ 字），不是把一条写长。
   **台词还要咬住这一格画面里的一个东西**：写 `气泡:` 之前先看 `画面:` 里有什么
   可指的具体物件或动作（伞 / 鞋 / 杯子 / 她的手 / 门 / 一碗面），台词就是对这个
   东西的反应——她在说伞，画面里就得真有伞。`画面:` 里没写的物件不要出现在
   台词里：那会让出图往画面之外跑，回来是一格图和话对不上。
4. `标签1:` `标签2:` `标签3:` 是画面右上角的**剧情旁白条**，
   **每一格至少要有一条**（别整行删掉），每条十几到 __MAX_LABEL__ 字，
   最多 __MAX_LABELS__ 条。__NARR_PERSON__
   **这一栏负责讲剧情**：第一条可以交代前情（例：`妹妹生闷气离家出走`），
   后面几条写这一格推进了什么（例：`一只脚已经踩上车门`）。
   **不要写成时间地点**（「傍晚」「公交车站」这种没有剧情信息的不要写），
   也不要复述画面里已经看得见的东西。
   它和 `气泡:` 是两条互补的线：气泡是**她**说的，标签是**「我」**这边的推进。
   ⚠️ `标签:` 是**旁白，不是台词**：不要带 `（女）`/`（我）` 前缀，也不要写成
   角色的口语。想加**第二句台词**就写 `气泡2:`，**不要写 `标签2:`**——写成
   `标签2:` 会让这句台词被当成旁白、`气泡2` 整条丢掉（代码会判不合格打回）。
5. 剧情节奏：__PACING__
6. 不要写 `任务号:` 这一行。
"""


# ─── krea2 自然语言档（2026-12-12）──────────────────────────
#
# 站主要一条「专门跑 krea2 画风」的编剧档：机位规则照 V3 抄一份（**原 V3 一个字
# 不动**，它仍是默认档、仍按标签写），只把「画面:」的写法换成 krea2 吃的那套
# ——整段英文自然语言句子。
#
# 为什么要成档而不是加个开关：krea2 的编码器是 Qwen3-VL 4B，吃完整句子；
# Anima 那套「标签为主、不许完整句子」的硬规则与它直接对撞。两条写法只能二选一，
# 混在一份提示词里，模型会写成四不像（半标签半句子的串，两边都不吃）。
#
# 三处必须同时换，缺一处就会退回标签写法：
#   ① system 提示词的【画面字段的硬规则】整块；
#   ② 【Anima 提示词规范】整块（含 __SPEC__ 标签库全文）；
#   ③ 输出格式样例里的 `画面: <英文标签串>` 与「不许中文标签」那两条。
_K2_MODES = frozenset(("pov_v3_k2",))

_K2_VIEW_DECL = """- **「视角:」行在这一档只决定机位高度与俯仰**，不写任何标签（写法见文末
  【krea2 自然语言通道】）：写男性（哥哥 / 爸爸 / 黄毛……）→ 机位略高于她、
  轻微俯视；写女性（姐姐 / 妹妹 / 学姐……）→ 平视或略低。整话统一，一格都
  不许改——方向一错，压迫感和亲密度整个反过来。
- **「主角:」行 = 画面里唯一入画的那个人**：她的发色 / 发型 / 发饰 / 瞳色 /
  服装全部从这一行来，写成一段，全话逐字复用（见「角色卡」）。
- 需求里没写这两行（旧格式一句话）：从剧情推断视角方和主角，推断结果在
  第一格动笔前定死，整话不许再改。"""

# k2 档的机位规则段：V3 那份（规则 14–30S）通篇是 `pov` / `1girl, solo` /
# `2girls` 这类标签指令，整块塞进自然语言档会把模型拽回标签写法。这里把
# **同一条口径**改写成句子版，一条不少（每格一人 / 镜头是观众的眼睛 / 第三方
# 只走旁白 / 换人靠翻页 / 一格一件事 / 服饰逐件写 / 餐桌戏 / 状态账本）。
_K2_RULES_SECTION = """【krea2 机位硬规则（句划版·规则 14–30S 的同一口径）开始】
K1. **画面里永远只有她一个人。** 旁白里出现的第二个人、路过的、举牌的、
    「另外那个姑娘」——谁都不许进画面，他们只写进 `标签:` 旁白。
K2. **镜头就是观众的眼睛。** 机位句写 `the camera is at the viewer's eye
    level, straight-on, seeing her from the front`；不许写任何 `pov` 类标签。
K3. **「我」只有手能入画。** 要写手就写 `two hands come into the frame from
    the bottom edge`；**不许**给「我」写身体、衣服、腿或鞋——写了就会补出一个
    完整的人。
K4. **一格一人、换人换格。** 同一格绝不并排两位女主；要切到另一个人，就在
    旁白第一句交代「镜头转向了谁」。
K5. **一格一件事。** 动作句只写一个主动作；「我」的动作是**因**，画面只画她
    的**果**（我后退半步 → 她往前逼一步），从不把「我」的动作写成她的动作。
K6. **服饰逐件写全（形制 + 颜色）。** 不许只写总称（`sailor uniform` 这种）——
    总称会让模型自己决定款式。换装必须有一格动作格（正在脱 / 正在穿），下一格
    才写新状态。
K7. **餐桌戏句式版：** 写 `the frame stops at her waist and a table fills the
    bottom half of the image`，**一个腿部词都不写**（`legs` / `knees` /
    `thighs` / `sitting on a chair` 一律不出现——越想管住腿越会露腿）。
K8. **状态账本照旧。** 道具移动、脱衣、被抱起，都先有一格动作格，下一格才写
    新状态。
【krea2 机位硬规则结束】"""

_K2_INTRO = """你是条漫分镜编剧，同时是 krea2 画风提示词工程师。

你写的每一格 `画面:` 会**直接**喂给 krea2 生图渠道（k2-dongman）——它是**唯一的
生图提示词**（`标签:` / `气泡:` 只是最后画到图上的文字，生图那一步看不到它们）。
krea2 的文本编码器是 Qwen3-VL 4B，**吃完整的英文句子**、不吃 booru 标签串：这一话
`画面:` 就是一段英文自然语言描述。镜头在哪、谁在做什么、光从哪边来，写错一处，
画面就整段跑偏。"""

_K2_SCREEN_RULES = """【画面字段的格式（krea2 通道版）】（违反任何一条，这一格会被代码打回重写）
1. `画面:` = **一整段英文自然语言**：不许写成逗号堆叠的标签串，不许写下划线标签，
   不许写 `(tag:1.2)` 权重。句子按固定五段顺序推进（细则见文末
   【krea2 自然语言通道】一节）：
   画风卡 → 角色卡 → 场景卡 → 机位 / 视角句 → 动作句 + 光影句。
2. **四张卡逐字复用**：第 02 格起的画风卡 / 角色卡 / 场景卡 / 机位句，直接把第
   01 格那四段复制过来，一个字都不改；只有动作句和光影句可以变。
3. **禁止用 `same` / `unchanged` / `as before` 代替描述**——krea2 没有跨格记忆，
   写「same desk」它会自己补成另一个房间（2026-12-12 实测：三页跑出卧室 / 教室 /
   夜景三个地点）。场景卡每一格都要写全。
4. 每格画面里**只画一位女主**；要表达「我在看」就把机位写成「镜头在观众眼睛的
   位置」。不许给「我」写身体或衣服——写了它就会把一个人画进来。
5. 一格一件事：动作句只写一个主动作，剧情靠换格推进，不靠一句里塞三个动作。
6. 不写负面提示词（krea2 全系不吃负面词）；要排除的东西写成正向短句，例如画风卡
   末尾的 `no text, no watermark, no speech bubble`。"""

_K2_SPEC_INTRO = """【krea2 提示词说明（本话适用）】
krea2 走自然语言，本话**不需要**查 booru 标签、也不需要「标签为主」的写法：
`画面:` 就是一段英文描述。原来那份 Anima 标签规范（固定部分 / 七要素 / 标签顺序）
**本话不执行**——但它的**内容要求**仍然有效（服饰颜色写全、光源方向写清、跨格
状态不许打架、一格一地点），见下一节《连续剧情提示词生成规范》。"""

_K2_SPEC_CHAPTER = """## 十一·K  krea2 自然语言档（跨格一致性）

> 2026-12-12 新增。krea2 吃整句英文，但它**没有跨格记忆**——同一话的每一格都是
> 独立生成，模型之间不共享任何状态。三页实拍：第 2、3 页只写了 `same desk`，
> 跑出来是教室和夜景。一致性只能靠「把不变量逐字写回去」，不能靠模型记性。

### 1. 四张卡（同一话内逐字复用）
- **画风卡**：媒介 / 上色法 / 质感 / 禁止文字。全话一字不改。
- **角色卡**：发色发型（含发饰数量与位置）、瞳色、面部锚点（腮红 / 雀斑）、
  服装三件套各自带颜色（上衣 / 领子与领巾 / 裙子）。全话一字不改。
- **场景卡**：地点 + 时间 + **空间锚点**（从画面左到右各有什么、她身后是什么、
  窗在哪一侧）。全话一字不改。
- **机位卡**：镜头在哪、多高、什么焦段、裁到哪个部位。全话一字不改。
- 只有「动作句」和「光影句」是变量；光影只能在这个场景卡的光源框架内变化。

### 2. 场景卡写全——这是最容易翻车的一处
- 不写「同一个房间」，写「哪张桌子、桌上从左到右有哪几件东西、她身后是什么」。
- 光源写方向 + 色温 + 谁打的（`warm desk lamp from the left edge` /
  `cool screen glow from below center`），每格重复一遍。
- 换场必须**整段重写场景卡**，并在旁白里交代换场；一格一地点。

### 3. 分格与文字
- krea2 不出分格线、不写字。每格只画一张单一画幅，格线与气泡留给后期拼版。
- 画面里一律不写台词；台词只进 `气泡:`。

### 4. 交稿前的六项验收
发饰数量与位置、领巾 / 领结的结法、上衣长短、裙长、桌面物件顺序、光源方向——
六项逐格对齐；对不上就改这一格的动作句 / 光影句，**不许动卡**。

### 5. 和 V3 的关系
机位规则（每格一人、画外第三方只走旁白、反应向、服饰锚、逐格换人）**全部继承
V3**，一个字没放宽；这一档只换了 `画面:` 的**写法**，不换内容口径。"""

_K2_FORMAT_SECTION = """【krea2 自然语言通道（2026-12-12 起，这一话必须遵守）】

这一话的 `画面:` 直接喂给 krea2。上面那些「标签为主」的条款**这一话全部作废**，
按下面这套写：

1. **五段式**，一段一句（句间用句号），顺序固定：
   ① 画风卡：媒介 / 上色法（cel shading + soft airbrush）/ 质感（glossy skin、
      crisp hair highlights）/ 禁止文字；
   ② 角色卡：发色发型（含发饰数量与位置）+ 瞳色 + 面部锚点 + 服装三件套
      逐件带颜色；
   ③ 场景卡：地点 + 时间 + 空间锚点（从画面左到右有什么、她身后是什么、
      窗在哪一侧）+ 环境基调；
   ④ 机位 / 视角句：镜头在哪、多高、焦段、裁到哪（POV 就写「镜头在观众眼睛的
      位置」，不写 `pov` 标签）；
   ⑤ 动作句 + 光影句：这一格唯一的主动作，加上光源方向 / 色温 / 谁打的。
2. **四张卡逐字复用**（第 02 格起复制第 01 格那四段，一字不改）。
3. **不许用 `same` / `unchanged` 代替描述**——krea2 没有跨格记忆。
4. 不写 booru 标签、不写下划线、不写权重、不写 `1girl` 这类计数标签；
   用句子说清「画面里只有她一个人」。
5. 不写负面提示词；要排除的写成正向短句。
6. 一格一地点、一格一件事；分格线与气泡不归你管（后期拼版加）。
7. 交稿前六项自检：发饰、领巾结法、上衣长短、裙长、桌面物件顺序、光源方向——
   六项逐格对齐，对不上就改动作句 / 光影句，不许改卡。"""


# ─── moss 自然语言档（2026-12-13）────────────────────────────
#
# 和前两档的本质差别：**一页 = 一张图**。krea2 档仍是「一格一张、气泡后期用
# qwen 贴上去」；这一档把分格线、气泡、中文台词一起交给生图模型画，所以：
#   · 剧本里没有 `气泡:` / `标签:` 两行，台词全在 `画面:` 的英文里；
#   · 后端没有阶段二（加气泡），页数 = 批次数；
#   · 不走标签审计、不走补正员（判据只看结构事实，见 `_moss_nl_check`）。
#
# 规则来源是 2026-12-13 三轮实拍收敛出来的五步写法（单格最稳、两格其次、
# 三格必须全中近景；Global 逐字照抄就够管一致性，不需要锚点表）。**不要再往
# 里加「角色/场景锚点表」这类结构**——用户已明确否决。
_MOSS_NL_MODES = frozenset(("moss_nl",))

_MOSS_NL_SYSTEM = """你是条漫编剧，同时是 MOSS-Image 的生图提示词工程师。

这一档**一页 = 一张图**：你写的每页 `画面:` 会原样作为唯一提示词发给 MOSS
生图渠道，分格线、气泡、中文台词全部由它画进图里（后期不再贴字）。所以：

- 一页一个 `## 第 N 页` 标题，页内**只有一行 `画面:`**（太长可以直接折到下一行，
  不要另起字段）；
- **不要写 `气泡:` / `气泡2:` / `标签1:` / `人物:` 这些字段**——台词、旁白、
  动作一律写进 `画面:` 的英文里；
- 不写画风串、不写 booru 标签、不写负面词；`画面:` 里除引号里的中文台词外，
  **一个中文字都不许有**。
- 需求里写了 `视角:` / `主角:` 就照着理解，但不要把它们抄成单独的行。

【输出格式】（照这个骨架写，只换尖括号里的内容）

# 标题：<中文标题，不超过 12 字>

## 第 1 页
画面: <一整段英文>

## 第 2 页
画面: <一整段英文>

共 __PAGES__ 页，一页都不能多、不能少。

【每页 `画面:` 的五步写法（顺序固定）】

1. **版式句**（三选一，逐字照抄）：
   - 单格：A full-color manga page, one single panel filling the whole page.
   - 上下两格：A full-color manga page divided into two vertical panels (top
     and bottom) with a clear black border and a thin white gutter between them.
   - 上中下三格：A full-color manga page divided into three panels stacked top
     to bottom, with clear black borders and thin white gutters.
   一页 1~3 格，默认单格或两格。**不许四格五格，不许左右并排两格**。三格页
   **每一格都必须是中景或特写**——出现全身 / 远景 / 空镜，那一格的人就会掉成
   幼态、跟别的格不是同一个人。

2. **Global character design:** 一段，写清发型发色（含发饰）、瞳色、整套衣服
   （上衣 / 领子与领结 / 裙子或裤子 / 袜子 / 鞋，每件都带颜色）。**每页逐字
   照抄同一段**；换装页就改这一页的 Global（写进格子里会退化成「一整条连衣裙」）。
   发带写成明确形态：a plain wide cream cloth headband, no bow。

3. **逐格描述**：一格一句到两句，用 `Panel 1 (top panel): ` /
   `Panel 2 (bottom panel): ` 开头。
   - 顺序：景别 → 这一下在做什么 → 表情（只写脸上看得见的大件：眼睛、嘴、脸红）
     → 环境两三样东西；
   - 一格只写一个定格动作，写成摆得出来的姿态（`sitting at the desk with a
     pencil in her right hand`），不要写「正要 / 准备 / 慢慢地」；
   - 同一件道具、同一个位置跨页出现时，用同一句话写回来。

4. **气泡与文字**：这一页有几句话就写几个气泡，按说话顺序从左上到右下：
   A small round speech bubble next to her says "我回来啦…".
   台词用中文，一句不超过 10 个字；说话人不同就写清位置（`next to her` /
   `above her head`）。每页最后必须收一句：
   Only these speech bubbles: "…". No other text, no narration boxes, no sound
   effects.
   这一页一句台词都没有时，写 No text anywhere on this page.（不写它会自己
   编日文台词、加爱心符号）。

5. **页尾一句氛围**：光从哪来、什么颜色、整体气氛。

【硬规则】
- **禁 mirror / reflection**：不写镜子、倒影、玻璃反光里的人（写了会出现两个她）。
- **禁贴脸级微细节**：不写「嘴角一点酱汁」「发丝粘在脸上」这种小到画不准的东西。
- 不写爱情线、不写身体接触（牵手、搂抱、贴脸、靠肩）；兄妹日常只写一起做事、
  互相照应。不要 NTR、不要骨科暗示。
- 相邻两页不许是同一件事；一页只发生一件事，剧情靠翻页推进。
- 躺着盖被子写 under a blanket up to her shoulders, only her head and arms
  visible above the blanket。
- Global 里没写过的人，不许出现在画面里。"""


def _moss_nl_system(pages, safe_mode=False):
    """moss 档的 system：一份独立的自然语言提示词（不套 `_SYSTEM_TMPL`）。

    为什么不走 krea2 那套「切块改写」：那一档和 V3 共用剧本契约（`气泡:` 还在、
    还要贴字），只换 `画面:` 的写法；这一档连契约都换了（一页一段、无气泡行、
    无阶段二），在标签版模板上切十几刀比另立一份更难维护。
    """
    text = _MOSS_NL_SYSTEM.replace("__PAGES__", str(pages))
    if safe_mode:
        text = text + "\n\n" + _SAFE_MODE_SECTION
    return text


# 视角三档的文案表（2026-10-22 加第三档）。
#
# 一档 = 一整套「跟机位有关」的文案，共 8 组。**为什么要成表而不是各处 if**：
# 用户实测「选了自由视角，AI 还是倾向 POV」，根因是 POV 措辞散在模板正文的 5 处
# （规则 5 手部、规则 6 人数、规则 14–20、旁白示例、旁白人称）。只换规则段，
# 剩下 4 处继续下第一人称指令，模型当然照旧写 POV。成表之后新增一档只加一行，
# 不会再漏。
#
# 顺序：规则段 / 需求格式段视角行 / 人数规则 / 手部规则 /
#       旁白示例 / 气泡说话人段 / 旁白人称作答 / 说话人简短括注
_MODE_BUNDLE = {
    "pov": (_POV_RULES_SECTION, _VIEW_DECL_POV, _COUNT_RULES_POV, _HANDS_POV,
            _NARR_LABEL_POV, _SPEAKER_RULES_POV, _NARR_PERSON_POV,
            _SPEAKER_BRIEF_POV),
    "free": (_FREE_RULES_SECTION, _VIEW_DECL_FREE, _COUNT_RULES_FREE, _HANDS_FREE,
             _NARR_LABEL_FREE, _SPEAKER_RULES_FREE, _NARR_PERSON_FREE,
             _SPEAKER_BRIEF_FREE),
    "third": (_THIRD_RULES_SECTION, _VIEW_DECL_THIRD, _COUNT_RULES_THIRD,
              _HANDS_THIRD, _NARR_LABEL_THIRD, _SPEAKER_RULES_THIRD,
              _NARR_PERSON_THIRD, _SPEAKER_BRIEF_THIRD),
    # 2026-12-01 第四档：POV 第一人称多角色（两位女主同框，男性仍只出手）
    "pov_multi": (_POV_MULTI_RULES_SECTION, _VIEW_DECL_POV_MULTI,
                  _COUNT_RULES_POV_MULTI, _HANDS_POV_MULTI, _NARR_LABEL_POV,
                  _SPEAKER_RULES_POV_MULTI, _NARR_PERSON_POV,
                  _SPEAKER_BRIEF_POV_MULTI),
    # 2026-12-08 第五档：POV 第一人称 V3 —— 原「V2」与「逐格换人」两档合并后的
    # 默认档。V2 全量继承（规则 14–20 + 21V2–23V2），再追加「多女主名册 /
    # 一格一人 / `人物:` 行 / 翻页转场 / 跨格一致」24S–28S。原 `pov` 档一个字
    # 都没动（它是留档对照的基线，界面上灰掉不可选）。
    "pov_v3": (_POV_SWITCH_RULES_SECTION, _VIEW_DECL_POV_SWITCH,
               _COUNT_RULES_POV_SWITCH, _HANDS_POV_SWITCH,
               _NARR_LABEL_POV_SWITCH, _SPEAKER_RULES_POV_SWITCH,
               _NARR_PERSON_POV_SWITCH, _SPEAKER_BRIEF_POV_SWITCH),
    # 2026-12-12 第六档：krea2 自然语言档。机位规则八段**整组复用 V3**（元组
    # 直接引用同一批常量，不是复制文本——V3 改一处这里自动同步），只额外把
    # `画面:` 的写法换成整段英文句子（见 `_K2_*` 与 `_system_prompt` 里的替换）。
    # ⚠️ 别为了「省事」把它并进 V3 的条件判断里：V3 是默认档，任何改动都会
    # 立刻影响站主每天在跑的稿子。
    "pov_v3_k2": (_POV_SWITCH_RULES_SECTION, _VIEW_DECL_POV_SWITCH,
                  _COUNT_RULES_POV_SWITCH, _HANDS_POV_SWITCH,
                  _NARR_LABEL_POV_SWITCH, _SPEAKER_RULES_POV_SWITCH,
                  _NARR_PERSON_POV_SWITCH, _SPEAKER_BRIEF_POV_SWITCH),
}

_MODE_KEYS = ("__POV_RULES__", "__VIEW_DECL__", "__COUNT_RULES__",
              "__HANDS_RULES__", "__NARR_LABEL_EX__", "__SPEAKER_RULES__",
              "__NARR_PERSON__", "__SPEAKER_BRIEF__")

# krea2 档要切掉的四块标签条款。锚点全是模板里只出现一次的大标题字面量——
# `tests/test_comic_k2_mode.py` 逐个断言它们还能切到，模板一改就会红（比
# 「切不到就静默保留标签写法」安全得多）。
_K2_BLOCK_INTRO = re.compile(
    r"你是条漫分镜编剧，同时是 Anima 提示词工程师。.*?多手、甚至凭空多出一个人。",
    re.S)
_K2_BLOCK_SCREEN = re.compile(
    r"【画面字段的硬规则】.*?(?=【Anima 提示词规范（全文，必须遵守）】)", re.S)
_K2_BLOCK_SPEC = re.compile(
    r"【Anima 提示词规范（全文，必须遵守）】.*?"
    r"(?=【《连续剧情提示词生成规范》（全文，内容规则必须遵守）】)", re.S)
_K2_BLOCK_NOTE = re.compile(
    r"它的示例是\*\*自然语言\*\*写法.*?「三·补 A」「三·补 B」两节。", re.S)

# 被切掉的第 4 块的替身：k2 这一话**正是**整句写法，所以原来「只取规则、
# 不取整句写法」那句必须反过来说，否则模型会自己把句子拆回标签。
_K2_SPEC_NOTE = """它的示例就是**自然语言**写法（`a girl wearing a black lace bra`），
本话**正是**这种写法：`画面:` 直接写 `a girl wearing ...` 这样的完整英文句子，
**不要**再转成逗号分隔的标签。它「三·补 A 状态阶梯」「三·补 B 空间锚点」两节
在本话照样有效（状态变化与相对位置必须写出来）。"""


def _k2_rewrite_template(text):
    """把 Anima 标签版 system 改写成 krea2 自然语言版（只对 `pov_v3_k2` 生效）。

    为什么切块改写而不是另立一份 `_SYSTEM_TMPL_K2`：`_SYSTEM_TMPL` 是全站唯一
    出处（工具段、账本段、故事线要求、格数与输出契约都在里面）。复制一份出来，
    下次改任何一条规则都要改两处，迟早早漂移。这里只换**与写法有关**的四块，
    其余原样继承。
    """
    text = _K2_BLOCK_INTRO.sub(lambda m: _K2_INTRO, text, count=1)
    text = _K2_BLOCK_SCREEN.sub(lambda m: _K2_SCREEN_RULES + "\n\n", text, count=1)
    text = _K2_BLOCK_SPEC.sub(lambda m: _K2_SPEC_INTRO + "\n\n", text, count=1)
    text = _K2_BLOCK_NOTE.sub(lambda m: _K2_SPEC_NOTE, text, count=1)
    text = text.replace("画面: <英文标签串>", "画面: <英文自然语言段落>")
    text = text.replace(
        "2. `画面:` 全是英文标签，**绝对不许出现中文**。",
        "2. `画面:` 是一整段英文自然语言（**绝对不许出现中文**），至少写到"
        "「角色 + 场景 + 动作」这三句，短了会被打回。")
    return text


def _system_prompt(panels, no_search=False, pov_mode="pov", safe_mode=False):
    """拼整份 system。

    三个正交开关：
      - no_search=True  装「没有工具」那版工具段（见 `_TOOLS_SECTION`）；
      - pov_mode 五档（见 `_MODE_BUNDLE`）：
        `pov`   全篇第一人称硬规则（默认，2026-10-22 之前的行为）
        `free`  机位自己挑，可以双人同框
        `third` 第三人称旁观机位，双人为常态，禁用一切 POV 系标签
        `pov_multi` 第一人称、两位女主同框（2026-12-01）
        `pov_v3`    第一人称 V3（默认档）：规则 14–20 原样继承 + 画外第三方走
                    旁白 + 反应向 + 服饰锚 + 多女主名册逐格换人（2026-12-08
                    合并原 V2 / 逐格换人；原 `pov` 档作基线留档，未动）
      - safe_mode=True  追加「规避擦边」安全段（2026-12-07，默认关）；不开
                        与现有行为完全一致。

    各档共用的部分（规范正文、格数、长度、禁用词、颜色规则）一个字不动——
    换模式只是换机位口径，**不是放宽画面质量要求**。
    """
    if pov_mode in _MOSS_NL_MODES:
        # moss 档（2026-12-13）：整份独立提示词，不套标签版模板（契约不同，
        # 见 `_moss_nl_system`）。放最前面，省掉后面所有占位符替换。
        return _moss_nl_system(panels, safe_mode=safe_mode)
    text = _SYSTEM_TMPL
    text = text.replace("__TOOLS__",
                        _NO_SEARCH_SECTION if no_search else _TOOLS_SECTION)
    # krea2 档在套模式段**之前**改写模板：它切掉的那两块里有 `__HANDS_RULES__`
    # / `__COUNT_RULES__` 占位符，先切后填不会留下半个占位符。
    if pov_mode in _K2_MODES:
        text = _k2_rewrite_template(text)
    bundle = _MODE_BUNDLE.get(pov_mode) or _MODE_BUNDLE["pov"]
    if pov_mode in _K2_MODES:
        # 只换前两段：机位规则段与「视角/主角」声明段在 k2 档必须是句子版，
        # V3 那两段通篇 `pov` / `1girl, solo` 标签，塞进去会把模型拽回标签写法。
        # 后六段（旁白示例 / 说话人 / 旁白人称 / 括注）只管剧本格式，原样继承。
        # 注：`__POV_RULES__` 那段已被 `_k2_rewrite_template` 整块切掉，所以这里
        # 的 RULES 值只是占位（不会落地）；真正的句子版规则在下面末尾追加。
        bundle = (_K2_RULES_SECTION, _K2_VIEW_DECL) + tuple(_MODE_BUNDLE["pov_v3"][2:])
    for key, val in zip(_MODE_KEYS, bundle):
        text = text.replace(key, val)
    text = text.replace("__SPEC__", _spec_text() or "（规范文件读取失败，按上面的硬规则执行）")
    text = text.replace("__STORY_SPEC__",
                        _story_spec_text(pov_mode)
                        or "（规范文件读取失败，按上面的硬规则执行）")
    text = text.replace("__MAX_BUBBLE__", str(comic_writer.MAX_BUBBLE))
    text = text.replace("__MAX_LABEL__", str(comic_writer.MAX_LABEL))
    text = text.replace("__MAX_LABELS__", str(comic_writer.MAX_LABELS))
    text = text.replace("__PANELS__", str(panels))
    text = text.replace("__PACING__", comic_writer._pacing(panels))
    if pov_mode in _K2_MODES:
        # 五段式写法细则 + 句子版机位规则放在**末尾**：它们要压过前面所有
        # 「标签为主」的残句，放在最后模型更容易照办（安全段仍在后面，优先级更高）。
        text = text + "\n\n" + _K2_RULES_SECTION + "\n\n" + _K2_FORMAT_SECTION
    if safe_mode:
        text = text + "\n\n" + _SAFE_MODE_SECTION
    return text


# ─── 工具执行 ───────────────────────────────────────────

def _parse_args(raw):
    """工具参数是模型吐的 JSON 串，容错解析（失败返回 {}）。"""
    import json
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except Exception:
        m = re.search(r"\{.*\}", raw or "", re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {}


def _dedup_key(name, args):
    """算「这个调用是不是查过的东西」——返回去重键，None 表示不该去重。

    同一稿里查过的词不再查第二次。实测（2026-10-11，22:05 那次运行）：
    223 次 search_tags 里 **76 次是跨轮重复**（`pov hands` / `backlighting`
    各查了 5 遍），**轮内重复 0 次**——所以缓存挂在整次 run 上，不是挂在一轮里。

    模型为什么重查：它要的结果被 MAX_TOOL_CHARS 砍掉了（见那个常量的注释）。
    两处一起治——上限放宽让它一次看全，确有重复时直接告知「已查过」，那条
    就不占本轮的字符预算了。`random` 抽标签刻意不去重：那是有意多抽几次，
    同样的参数本来也该给出不同结果。查询词先 lower + 去空格再比，
    免得 `Tears` / ` tears ` 当成两个词各查一遍。
    """
    if name == "search_tags":
        if args.get("random"):
            return None
        q = str(args.get("query") or "").strip().lower()
        return ("search_tags", re.sub(r"\s+", " ", q)) if q else None
    if name in ("read_file", "web_search"):
        for k in ("path", "query"):
            v = str(args.get(k) or "").strip()
            if v:
                return (name, re.sub(r"\s+", " ", v))
    return None


def _run_tool(call):
    """执行一次工具调用，返回给模型看的结果文本。"""
    name = (call.get("name") or "").strip()
    if name not in _TOOLS:
        return ("错误: 没有这个工具。你只有 search_tags（查标签库）、"
                "read_file（读 skills/ 内的文件）、web_search（联网查角色出处）。")
    args = _parse_args(call.get("args"))
    query = str(args.get("query") or "").strip()
    try:
        if name == "search_tags":
            if args.get("random"):
                return search_tags(random=True, cat=args.get("cat"),
                                   count=args.get("count") or 3,
                                   pattern=args.get("pattern"))
            if not query:
                return "错误: 缺少 query（要随机抽就把 random 设为 true）。"
            return search_tags(query)
        if name == "read_file":
            path = str(args.get("path") or "").strip()
            if not path:
                return "错误: 缺少 path（相对 skills/ 的路径）。"
            return _TOOLS["read_file"](path)
        # web_search：search_agent 那边也是按位置传 (query, 条数)，同口径
        if not query:
            return "错误: 缺少 query。"
        try:
            n = max(1, min(int(args.get("max_results") or 5), 10))
        except Exception:
            n = 5
        return _TOOLS["web_search"](query, n)
    except Exception as e:                    # 工具炸了不能带崩编剧
        log.exception("[comic-agent] %s 执行失败", name)
        return "工具执行失败: " + str(e)


def _strip(text):
    """剥掉模型混进来的工具调用块（复用 agent 里那份，两族都过）。"""
    return _strip_tool_blocks(text or "").strip()


def _emit(progress, msg):
    """进度回调只用于界面展示，出任何问题都不该影响主链路。"""
    if not progress:
        return
    try:
        progress(msg)
    except Exception:
        pass


# ─── agent 循环 ─────────────────────────────────────────

def run_rounds(messages, provider=None, model=None, max_rounds=MAX_ROUNDS,
               progress=None, no_search=False, strict=False):
    """跑 agent 循环，返回模型最终交出的正文（可能为空串）。

    轮次分两段：

        1 .. max_rounds - WRITE_RESERVE   查库段：工具调用会被执行
        之后 WRITE_RESERVE 轮              强制动笔段：**工具关闭**，只要正文

    `no_search=True`（2026-10-22 用户要的「跳过检索」）：查库段直接置 0，第 1 轮
    就是强制动笔轮，工具一次都不执行。**提示词那侧必须同步换成
    `_NO_SEARCH_SECTION`**（`write_script` 负责），否则模型会白吐一轮工具调用。

    为什么必须有强制段（2026-10-11 用户实测）：第一版把「查够了就动笔」交给
    模型自己判断，结果两稿 24 轮**全程在查库**——日志里第 12 轮的 6 行全是
    search_tags，上限一到就返回空正文，下游报「只解析到 0 格」。提示词要求
    「每个标签都先查一次」，3 格 ≈ 60 个标签，模型一轮只发 6 个查询，光查库
    就得十轮，而它不知道自己在烧最后的机会。所以预算改由代码管。

    返回空串由调用方 `write_script` 负责回炉/报错——本函数只管跑轮到有正文为止。
    """
    fallback = ""             # 过程稿兜底：只在最终也没交出正文时才用
    nudged = False            # 第一轮没查库时只打回一次，防死循环
    seen = {}                 # 已查过的 (工具, 参数) → 首次查它的轮号（跨轮去重）
    # 跳过查库 = 预算 0：`forced` 从第 1 轮起就为 True，工具永远不执行。
    search_rounds = 0 if no_search else max(1, max_rounds - WRITE_RESERVE)
    if no_search:
        log.info("[comic-agent] 跳过查库模式：直接从第 1 轮动笔")

    for round_no in range(1, max_rounds + 1):
        forced = round_no > search_rounds
        # 「查库时间到」那条只在真有过查库段时才插；跳过模式下模型压根没查过，
        # 塞一句「时间到」反而会让它以为自己漏了什么。
        if round_no == search_rounds + 1 and not no_search:
            log.info("[comic-agent] 查库段用完（%d 轮），转入强制动笔", search_rounds)
            _emit(progress, "查库结束，开始写剧本")
            messages.append({"role": "user", "content": _FORCE_WRITE})

        try:
            with usage.feature("comic"):      # 12 轮 agent 循环：最贵的一段，单列
                reply = llm.call_llm(messages, timeout=CALL_TIMEOUT,
                                     provider=provider, model=model, strict=strict)
        except Exception as e:
            if strict:
                # 中转站优先模式（2026-11-11）：调用失败要抛给 comic_api 的
                # _friend_llm，让它探测「中转站挂了」并换道代充；吞掉的话上层
                # 只会看到空稿，区分不了「站挂」和「模型摆烂」。
                raise
            log.warning("[comic-agent] 第 %d 轮调用失败：%s", round_no, e)
            return fallback
        if not reply or not reply.strip():
            log.warning("[comic-agent] 第 %d 轮空回复", round_no)
            return fallback

        # 强制动笔段：工具已关闭，只认正文。模型在这里输出工具调用只能再催一轮，
        # 那些行不执行——一执行就把这一轮又变回查库轮，永远收敛不了。
        if forced:
            doc = _strip(reply)
            if doc:
                log.info("[comic-agent] 第 %d 轮（强制）交出正文 %d 字",
                         round_no, len(doc))
                return doc
            log.warning("[comic-agent] 第 %d 轮（强制）仍只输出工具调用", round_no)
            _emit(progress, "模型还在往工具上调，继续催稿")
            messages.append({"role": "assistant", "content": reply})
            # 跳过查库时不能说「用你已经查到的」（它一个都没查），改口说凭知识写。
            tail = ("标签凭你的知识直接写，写法要具体、颜色写进去。"
                    if no_search else
                    "标签用你已经查到的，不要新造。")
            messages.append({"role": "user", "content":
                             "你又输出了工具调用——**工具已经关闭**，那几行等于"
                             "什么都没写。现在只输出剧本本身（每一格都要有 "
                             "`画面:` 和 `气泡:`），" + tail})
            continue

        calls = parse_tool_calls(reply)
        if not calls:
            # 第一轮直接交正文 = 凭记忆编标签，正是本模块要治的毛病。
            # 实测（2026-10-11）：系统提示里写「第一步永远是查库」**挡不住**——
            # 模型觉得自己知道那些标签，两稿都是一轮就交卷，写出 `pouting` /
            # `grey_lighting` / `hand_out` 这些库里没有的词。所以这里用代码
            # 打回一次，逼它先查。只打回一次：第二轮仍不查就认了（认的是
            # 「模型不肯配合」，不是「标签没问题」——下游还有出口校验兜底）。
            if round_no == 1 and not nudged:
                nudged = True
                log.info("[comic-agent] 第 1 轮没查库，打回要求先查")
                _emit(progress, "模型想直接写，已打回要求先查库")
                fb = _strip(reply)
                if fb:
                    # 留作兜底：这份稿子标签没验过，但万一模型被打了回之后就
                    # 再也不交稿（实测就是这样），有它总比空手强。
                    fallback = fb
                messages.append({"role": "assistant", "content": reply})
                messages.append({"role": "user", "content":
                                 "停——你还没有查过库就直接写剧本了。剧本里每一个"
                                 "标签都必须查证过才能用。请**先**输出工具调用，"
                                 '格式必须是这样一行：[[TOOL:search_tags]]{"query": "抓手腕"}'
                                 "（一次可以写多行，把这一话要用的标签一次查全），"
                                 "等我把结果给你之后再写剧本。"})
                continue
            doc = _strip(reply)
            log.info("[comic-agent] %d 轮结束，交出正文 %d 字", round_no, len(doc))
            return doc or fallback

        # 过程稿兜底：模型边查边写时那半截不算成品（收尾轮的完整剧本才算），
        # 但真到最后什么都没交出来时，有半截比空手强。
        # ⚠️ 原版这里**不留**过程稿，而唯一给 last_text 赋值的地方就是上面那个
        # 「无工具调用」分支——那个分支必然 return，于是「达到上限则返回最后一稿」
        # 永远返回空串，模块承诺的兜底从来没生效过（2026-10-11 实测「0 格」）。
        doc = _strip(reply)
        if doc:
            fallback = doc

        results = []
        for c in calls:
            cname = (c.get("name") or "?").strip()
            a = _parse_args(c.get("args"))
            if a.get("random"):
                what = "随机 cat=%s" % a.get("cat")
            else:
                what = a.get("query") or a.get("path") or ""
            key = _dedup_key(cname, a)
            if key and key in seen:
                # 已经查过就**不再执行**，只回一句。内容就在上面的对话里，
                # 重复贴一遍既挤占本轮预算、又鼓励它下轮接着重复。
                r = ("（`%s` 第 %d 轮已经查过，结果就在上面的对话里，不再重复"
                     "贴一遍——**同一个词不要反复查**）" % (what, seen[key]))
                log.info("[comic-agent] 第 %d 轮 %s(%s) → 跳过（第 %d 轮已查）",
                         round_no, cname, what, seen[key])
                _emit(progress, "%s(%s) 已查过" % (cname, what))
            else:
                r = _run_tool(c)
                if key:
                    seen[key] = round_no
                log.info("[comic-agent] 第 %d 轮 %s(%s) → %d 字",
                         round_no, cname, what, len(r))
                _emit(progress, "%s(%s)" % (cname, what))
            results.append("【%s】\n%s" % (cname, r))
        joined = "\n\n".join(results)
        if len(joined) > MAX_TOOL_CHARS:
            joined = joined[:MAX_TOOL_CHARS] + "\n…（结果已截断）"

        left = search_rounds - round_no
        if left > 0:
            tail = ("\n\n还剩 %d 轮查库机会，用完后系统会**强制**你动笔（届时工具"
                    "关闭）。要查的词请一次性批量发出来（一轮写 15~25 行都行，"
                    "比一轮只查 5 个快得多）；**已经查过的词不要重复查**。"
                    % left)
        else:
            tail = "\n\n这是最后一轮查库机会，下一轮必须动笔输出完整剧本。"

        messages.append({"role": "assistant", "content": reply})
        messages.append({"role": "user", "content":
                         "【工具结果 %d/%d 轮】\n%s%s"
                         % (round_no, search_rounds, joined, tail)})

    log.warning("[comic-agent] 达到 %d 轮上限仍未交出正文（兜底稿 %d 字）",
                max_rounds, len(fallback))
    return fallback


# ─── 校验 ───────────────────────────────────────────────

_K2_MIN_PERIODS = 2      # 至少三句（两个句号）才像「整段句子」
_K2_MIN_CHARS = 80       # 标签串一般 30~60 字符，80 是安全的下界


def _k2_check_nl(text):
    """krea2 档唯一的内容判据：`画面:` 必须真的是整段英文句子，不是标签串。

    为什么不复用那堆标签判据：它们全部以「标签」为语法单位（`solo` 冲突、
    `1other`、衣物没写颜色、发色缺失），一串自然语言句子进去会满屏误报——
    模型为了讨好判据只能把句子拆回标签，正好把这一档写废。所以 k2 只判
    结构性事实（句号数量 + 长度），其余交给提示词里的人话规则（六项自检）。
    """
    _, got = comic.parse_script_text(text)
    bad = []
    for p in got:
        s = (p.get("scene") or "").strip()
        if s.count(".") < _K2_MIN_PERIODS or len(s) < _K2_MIN_CHARS:
            bad.append(p["no"])
    if bad:
        return False, (
            "这些格的 `画面:` 看着还是标签串或太短（%s）：krea2 档要求**整段英文"
            "自然语言**——画风卡 + 角色卡 + 场景卡 + 机位句 + 动作/光影句，至少"
            "三句。把这一格改写成完整句子（`a girl with ... sits at ... , the "
            "camera is ...`），不要逗号堆标签。" % "、".join(bad[:8]))
    return True, ""


_MOSS_NL_MIN_CHARS = 300   # 一页提示词（版式 + Global + 逐格 + 气泡 + 氛围）远不止这个长度
_MOSS_NL_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_MOSS_NL_QUOTED = re.compile(r'"[^"]*"')


def _moss_nl_check(text, pages):
    """moss 档的结构判据：只看「能不能直接送生图」，不判标签语义。

    三条：页数对得上、每页 `画面:` 够长（不是一句话糊过去的标签串）、引号外
    没有中文（中文只允许出现在台词引号里，漏出去会被生图当成噪声）。跟 krea2
    档同一个理由：标签判据拿句子喂进去会满屏误报，模型为了讨好判据会把提示词
    拆回标签，正好把这一档写废。
    """
    _, got = comic.parse_script_text(text)
    if len(got) != pages:
        return False, ("只解析到 %d 页，要求 %d 页——每一页都要以 `## 第 N 页` "
                       "开头，页内只有一行 `画面:`" % (len(got), pages))
    short, cjk = [], []
    for p in got:
        s = (p.get("scene") or "").strip()
        if len(s) < _MOSS_NL_MIN_CHARS:
            short.append(p["no"])
            continue
        # 引号外出现中文 = 两个问题都算：要么把 `气泡:` / `标签:` 写进了画面，
        # 要么旁白漏成了中文。生图只认英文，中文漏出去会变成噪声字块。
        if _MOSS_NL_CJK.search(_MOSS_NL_QUOTED.sub("", s)):
            cjk.append(p["no"])
    why = []
    if short:
        why.append("这些页的 `画面:` 太短（%s）：必须把版式句 + Global character "
                   "design + 逐格描述 + 气泡与收尾句 + 氛围句一次写全"
                   % "、".join(short[:8]))
    if cjk:
        why.append("这些页的 `画面:` 在引号外出现了中文（%s）：中文只许写在台词"
                   "引号里，其余全部是英文（`气泡:` / `标签:` 这类字段也不要写）"
                   % "、".join(cjk[:8]))
    if why:
        return False, "；".join(why)
    return True, ""


def check(text, panels, brief="", pov_mode="pov"):
    """按契约 + 标签库校验剧本，返回 (是否合格, 问题描述)。

    结构性问题（格数不对、字段缺）先短路——那种情况下列标签问题没有意义。
    其余判据**一次全报**：原来的写法是命中一条就返回，模型一轮只看得到
    一条错，改完下一轮又冒出另一条。2026-10-11 实跑逮到：一稿里 `hand around
    wrist`（禁用）和 `solo` 配第二方身体部位（冲突）同时存在，模型只被告知了
    后者——前者一路活到交稿。两稿预算下，一条一条报根本改不完。

    **只判语义，不判存在性**：`hand around wrist` 语义错、`solo` 配第二方身体
    部位互斥、衣物 / 随身物件没写颜色（`bare_wearables`）、同一件东西写两遍
    （`duplicate_wearables`）、POV 剧本里冒出 `1boy`（`pov_conflicts`）、画了
    头发却没写发色（`bare_hair_color`），这几类判不合格；而「库里查不到」不算错
    （`white_earphones`、`black_backpack` 都不在库，但写法是对的），只写日志。
    库是参考，不是白名单。

    `brief` 可选：传了才启用「凭空人名」判据（`invented_names`）——拿需求当
    白名单，需求里没出现过的专有人名一律报。不传就跳过那条（老调用点行为不变）。

    `pov_mode="free"`：自由视角模式，**POV 那 6 条判据全部停用**（不许双人 /
    每格要视角标签 / 多人只写一套外貌 / solo 冲突 / 女女向用错 pov / 视角行
    对不上）。其余判据照旧——自由视角是放宽机位，不是放宽画面质量。
    """
    if pov_mode in _MOSS_NL_MODES:
        # moss 档（2026-12-13）：一页一段自然语言、没有 `气泡:` / `标签:` 行，
        # 通用契约（每格必须有气泡和旁白）在它身上不成立。只做结构判据。
        return _moss_nl_check(text, panels)
    ok, why = comic_writer._validate(text, panels)
    if not ok:
        return False, why
    if pov_mode in _K2_MODES:
        # krea2 档走自然语言，下面那几十条标签判据一条都不适用（详见
        # `_k2_check_nl` 的说明）。这里**立刻返回**，别让它们误伤。
        return _k2_check_nl(text)

    problems = []
    # ── POV 六条判据：自由视角模式下整组停用（2026-10-22 用户拍板）──
    # 这几条拦的都是「默认全篇第一人称」这个前提：不许双人、每格要视角标签、
    # 多人只能写一套外貌……前提没了，判据也就无从谈起。空列表 = 不报。
    # 下面是「只关 POV 那 6 条」的范围：solo_conflicts / pov_conflicts /
    # pov_missing / merged_people / female_pov_missing / pov_direction。
    # 禁用标签、没写颜色、漏发色、重复写、凭空人名**一条都不动**——那些跟
    # 机位无关，漏了画面直接崩。
    no_pov = pov_mode not in ("pov", "pov_multi", "pov_v3")
    # 餐桌戏判据只挂 V3（2026-12-08）：原 `pov` 是留档对照锚点，规则段一个字
    # 没改，给它报餐桌戏它也修不动，所以那一档连判据都不开。
    tc = () if pov_mode != "pov_v3" else table_scene_composition(text)
    if tc:
        items = "、".join("格 %s（%s）" % (no, msg) for no, msg in tc[:8])
        problems.append(
            "这些格的**餐桌戏构图不合格**（%s）：面对面的餐桌戏只能是「只到腰 + "
            "桌子占掉下半幅」。补 `upper body` 和 `waist up`（两个都要写）；桌子"
            "写成 `<材质> table filling the entire bottom half of the frame`；"
            "**所有腿部词删光**（`legs` / `knees` / `thighs` / `closed legs` / "
            "`knees together` / `sitting upright`）——写了腿，模型就会去画腿，"
            "这正是露腿的原因，不是解决办法。坐具也不要写（`sitting on a chair` "
            "会让模型给椅子留位置）。下半身服饰照写不用删（腰以下被桌子挡住）。"
            "详见规则 30S。" % items)
    conf = [] if no_pov else solo_conflicts(text)
    if conf:
        items = "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in conf[:6])
        problems.append(
            "这些格既写了 `solo`（画面里只有一个人），又要求第二个人或第二方"
            "身体部位（%s）入画：Danbooru 官方计数规则里「一只手也算一个角色」，"
            "两条指令互斥。**先判这个动作是谁做的**："
            "① 是「我」主动做的（攥她手腕 / 搂她腰）→ 把 `solo` 换成 `solo focus`，"
            "补 `1other` + `pov hands` + 那个 `another` 族标签；"
            "② 是「她」做的、落点在我身上（她的手搭我肩 / 抱我 / 抵我胸）→ "
            "**删掉那个 `another` 族标签**，退回 `1girl, solo`，落点交给旁白"
            "（它本该是 `*_viewer` 的「朝镜头」版本，见规则 20）。"
            "⚠️ **不要写 `1boy`**——它会补出一个完整的人（见下一条）。"
            % items)
    banned = banned_tags(text)
    if banned:
        items = "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in banned[:6])
        problems.append(
            "这些格用了语义错误的标签：%s。`hand around wrist` 库里"
            "确实存在，但它没写明是谁的手，实测会被画成「她自己抓自己"
            "手腕」。要抓别人的手腕只能写 `holding another's wrist`"
            "（POV 机位下视角方的手再加 `pov` + `pov hands`），不用抓的格就整段"
            "删掉、只留人数标签。" % items)
    bare = bare_wearables(text)
    if bare:
        items = _fmt_by_panel(bare)
        problems.append(
            "这些衣物 / 随身物件**只有类别名、没写颜色**：%s。画面模型没有记忆，"
            "同一件东西不写颜色，每一格都会换个色。把颜色写进这个标签里："
            "`backpack` → `white backpack on one shoulder`、`sailor collar` →"
            " `white sailor collar`、`pleated skirt` → `white pleated skirt`。"
            "款式和姿态（`on one shoulder`）**不等于**颜色。" % items)
    hair = bare_hair_color(text)
    if hair:
        items = _fmt_by_panel(hair)
        problems.append(
            "这些格**画了头发却没写发色**（%s）：规范第二节把发色列为必须写死的项"
            "——模型每一格都是独立生成、没有记忆，不写死就会这一格黑发、下一格"
            "换成别的颜色。发色和发型要写成同一个标签：`black hair`、"
            "`silver-white long hair`、`blonde twintails`。"
            "⚠️ `blue eyes` 这类瞳色**不算**写了发色。" % items)
    dup = duplicate_wearables(text)
    if dup:
        items = _fmt_by_panel(dup)
        problems.append(
            "同一格里同一件东西写了两次（%s）：`backpack` 和 `backpack on one "
            "shoulder` 是**同一件**，两个都写模型会画两个包。合并成一个标签，"
            "颜色写在里面（`white backpack on one shoulder`）。" % items)
    drops = outfit_drops(text)
    if drops:
        items = "；".join(
            "格 %s 缺%s（上一格是 %s）" % (
                no, name, "、".join("`%s`" % t for t in tags[:2]))
            for no, name, tags in drops[:6])
        problems.append(
            "这些格**丢了上一格还在穿的一层衣服**：%s。每一格都是独立生成、模型"
            "没有记忆——上一格写了 `white camisole`，这一格只写裙子，画出来上半身"
            "就是空的（或者它自己补一件完全不相干的衣服）。**修法只有一种：把上一格"
            "的那几层原样补回这一格的 `画面:`**，别改剧情、别改景别、别动其它标签。"
            "只有这一格真的在脱衣时才算例外：真有动作就把「哪件离开身体、它现在"
            "在哪、身上还剩哪几层」一起写进 `画面:`（例：`white camisole, white "
            "sailor uniform hanging over her forearm`）。⚠️ **动作只写在旁白里"
            "不算**——生图模型看不到旁白，画面行里没动作，图上就是凭空少一层。"
            % items)
    pov = [] if no_pov else pov_conflicts(
        text, allow_multi=(pov_mode == "pov_multi"))
    if pov:
        items = "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in pov[:6])
        problems.append(
            "画面里只允许女主一个人（全篇第一人称 POV），%s 出现了别人：剧情里的"
            "男性角色（黄毛 / 哥哥 / 上司……）是**观众本人扮演的**，`1boy` 会补出"
            "**一个完整的人**（脸、身体、衣服全都有），把观众从镜头后面拽进画面。"
            "把计数标签删掉——「我」只以手或手臂入画，手部标签照旧（`pov hands` "
            "+ `holding another's wrist`）；也**不要给「我」写服饰**"
            "（`black hoodie` / `grey pants` 都会把整个人画出来）。" % items)
    if pov_mode == "pov_v3":
        ob = offstage_bubbles(text)
        if ob:
            items = "、".join("格 %s 的 `（%s）`" % (no, nm) for no, nm in ob[:6])
            problems.append(
                "这些格把**画外第三方**写成了气泡（%s）：气泡只有 `（女）`（画面里"
                "的女主）和 `（我）`（镜头后的观众）两种前缀，第三方说的话要改成"
                " `标签:` 旁白转述（例：`标签1: 第二个许愿者一开口就是「胜过全"
                "世界」`）。名字当前缀不在说话人词表里，解析会把前缀原样印到图上"
                "（见规则 21V2）。" % items)
        so = other_without_hands(text)
        if so:
            items = "、".join("格 %s" % no for no, _ in so[:6])
            problems.append(
                "%s 写了 `1other` 却没有 `pov hands`：`1other` 的唯一含义是「镜头"
                "外那只手入画」，没有手部标签它只会让模型补出一整个人——V2 里"
                "画外第三方不进画面。要么补 `pov hands` + 手部动作标签，要么删掉"
                " `1other` 退回 `1girl, solo`（见规则 21V2）。" % items)
    if pov_mode == "pov_v3":
        # V3 三条：两套外貌挤进一格 / `人物:` 写了两位 / `人物:` 没写。
        # 全是结构判据，不猜语义，所以能直接判不合格。
        ml = mixed_leads(text)
        if ml:
            items = _fmt_by_panel(ml)
            problems.append(
                "这些格把**两位女主的外貌写进了同一个画面**（%s）：这一档一格只画"
                "一个人，换人靠翻页。按这一格的 `人物:` 行，只留她那一套外貌，另一"
                "位的头发 / 瞳色 / 服饰从这一格里全部删掉——她只活在旁白里（见规则"
                " 25S）。" % items)
        wm = who_multi(text)
        if wm:
            items = "、".join("格 %s 的 `%s`" % (no, who) for no, who in wm[:6])
            problems.append(
                "这些格的 `人物:` 行写了不止一位（%s）：`人物:` 一格只能写一个"
                "名字。要么把这一格拆成两格（各画一位），要么删掉不在画面里的"
                "那一位（见规则 26S）。" % items)
        wmiss = who_missing(text)
        if wmiss:
            items = "、".join("格 %s" % no for no in wmiss[:6])
            problems.append(
                "%s 没写 `人物:` 行：这一档每格都必须声明画面里是谁，空镜写"
                " `人物: 无`。没有这一行，校验没法把外貌和角色对上，补正员也"
                "不知道该照哪一段名册改（见规则 26S）。" % items)
        extra = extra_person(text)
        if extra:
            items = "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in extra[:6])
            problems.append(
                "这些格用短语把**另一个人**写进了画面（%s）：这一档一格只画一位"
                "女主，`X beside her` / `another girl` / `also being patted` 这类"
                "写法会让模型真把第二个人补出来。把这个短语删掉，第二个人做的事"
                "写进 `标签:` 旁白（见规则 25S / 27S）。" % items)
        cov = who_coverage(brief, text)
        if cov:
            problems.append(
                "**「%s」在整话里一次都没出场**：她只活在旁白里（画面里的 `人物:`"
                " 全是同一个人）。这一档的核心就是翻页看不同的人——名册里每一位"
                "都要真的成为某一格的 `人物:`。按剧情给她分几格（两人交替，"
                "切换那一格用旁白交代镜头转向了她），**不是**把她塞进别人那一格"
                "（那会变成同框，见规则 25S）。" % "」「".join(cov))
    nopov = [] if no_pov else pov_missing(text)
    if nopov:
        items = "、".join("格 %s" % no for no, _ in nopov[:6])
        problems.append(
            "%s 没写视角标签：全篇默认第一人称 POV（镜头＝观众的眼睛），每一格"
            "都必须带 `pov`（女女向整话统一用 `female_pov`）。只有旁白里有"
            "「我」、画面没有视角标签，模型会按第三人称机位渲染——实测整格"
            "画风全错。" % items)
    merged = [] if no_pov else merged_people(text)
    if merged:
        items = _fmt_by_panel(merged)
        problems.append(
            "这些格写了多人同框（%s），却**只写得出一个角色的外貌**。全篇第一人称"
            " POV 下画面里永远只有女主一个人：把这一格改写成单人格——「另一个人」"
            "是镜头后的观众，用 `pov hands`（我们的手）或 `* viewer` 族标签"
            "（她对我们做动作）来表达，多人计数标签删掉。" % items)
    fpov = [] if no_pov else female_pov_missing(text, brief)
    if fpov:
        items = "、".join("格 %s" % no for no, _ in fpov[:6])
        problems.append(
            "这一话的需求是**女女向（百合）**，「我」是女性，但 %s 用的是 `pov`："
            "`pov` 这个标签的先验是**男性第一人称**，实测会画出一只男人的手"
            "（用户 2026-10-12 实报：「剧本明确了是百合向，但是第一人称却是男生的"
            "手」）。把 `pov` 换成 `female_pov`，`pov hands` 照旧；整话统一，"
            "不许一半 `pov` 一半 `female_pov`。" % items)
    direction = [] if no_pov else pov_direction(brief, text)
    if direction:
        items = "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in direction[:6])
        problems.append(
            "需求「视角:」行声明了视角方的性别，%s 却对不上：**「视角:」行是"
            "唯一权威，不许按自己的猜测写**。男性视角（哥哥 / 爸爸 / 黄毛……）"
            "全篇 `pov`，女性视角（姐姐 / 妹妹 / 学姐……）全篇 `female_pov`。"
            "把对不上的视角标签全部换成视角行声明的那一侧，整话统一。"
            "2026-10-12《雨夜公交站》实测：哥哥视角被写成了 female pov，"
            "方向一错整话作废。" % items)
    if (brief or "").strip():
        names = invented_names(text, brief)
        if names:
            items = _fmt_by_panel(names)
            problems.append(
                "这些格出现了**原始需求里没有的专有人名**（%s）。角色名只能来自"
                "作者的需求——凭空冒出来的名字会把一个完全不相干的角色画进画面。"
                "（提示：分镜规范里的示例角色名**不是素材**，不许抄。）" % items)
    # 库存在性**判不合格会反噬**（2026-10-11 由用户定调：tags 库只是参考，
    # AI 要有自我判断）。原来这里把「库里查不到」当硬回炉，后果是**惩罚写具体**：
    # 库里没有 `white_earphones`、`black_backpack`，模型老老实实写「白色耳机」
    # 就被打回，只能退回泛化的 `earphones`——正好和规范「物件也要写颜色」对撞。
    # 所以现在只在日志里留一条参考，不进回炉消息。
    # ⚠️ 保留 `banned_tags` / `solo_conflicts` 做硬判据：那两条是**语义错**
    # （库里存在但画出来是错的 / 两条指令互斥），不是「库里没有」。
    miss = missing_tags(text)
    if miss:
        log.info("[标签参考] %d 个标签库里查不到（仅供参考，不拦）：%s",
                 len(miss),
                 "、".join("格 %s 的 `%s`" % (no, tg) for no, tg in miss[:8]))
    if problems:
        return False, "\n".join(problems)
    return True, ""


# ─── 对外入口 ───────────────────────────────────────────

# 前情提要的字数上限（2026-10-18 连续剧需求）。
# 一集 10 格的「气泡 + 旁白」约 600~900 字，4000 字够接四五集。**不做摘要**：
# 摘要有损（它会把伏笔和语气一起抹平），而上下文远没到上限——用户自己算过
# 这笔账，不需要再造一层压缩。
PREV_STORY_LIMIT = 4000


def prev_story_text(script_path, limit=PREV_STORY_LIMIT):
    """把一个剧本压成「前情提要」：每格只留气泡 + 旁白，画面行整段丢掉。

    **为什么丢画面行**：它写的是发色 / 服饰 / 景别 / 灯光，是给生图模型的；
    前情只需要「发生了什么、说了什么」。留着它既费字数，还会误导编剧把上一集
    的服饰照抄到这一集（换了场景就该换衣服）。

    2026-10-18 用户提的连载需求：新一集编剧时得知道前面演到哪了，否则每集都
    从零开始，人物关系原地打转、认过的面反复认。写成独立函数是因为它只依赖
    `script.md` 的契约，不碰任何状态。
    """
    try:
        with open(script_path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    _, panels = comic.parse_script_text(text)
    blocks = []
    for p in panels:
        lines = ["## %s" % p["no"]]
        for key, skey in (("bubble", "speaker"), ("bubble2", "speaker2")):
            said = (p.get(key) or "").strip()
            if said:
                who = (p.get(skey) or "").strip() or "女"
                lines.append("（%s）%s" % (who, said))
        for one in (p.get("label") or "").split("\n"):
            if one.strip():
                lines.append(one.strip())
        blocks.append("\n".join(lines))
    body = "\n\n".join(blocks).strip()
    if limit and len(body) > limit:
        body = body[:limit].rstrip() + "…"
    return body


def prev_outfit(script_path, limit=160):
    """上一集最后一格的**画面行**（发色/服饰/景别都在里面）。

    2026-11-07 用户点名：`prev_story_text` 故意丢了画面行，理由是「换集通常
    换场景，衣服该跟着换」。但**同一场戏跨集**时衣服会断——上一集客厅里她
    穿灰色针织衫，这一集还是那个客厅，剧本却重新给她编一套。

    所以这里只取**最后一格**、只取画面行，由调用方决定要不要带（前端那个
    「沿用上一集服装」勾选），并且带的时候会明确说「场景连续才沿用，
    换场景就重写」——不推翻原来的取舍，只是补上「连续场景」这个缺口。

    读不到 / 没有画面行返回空串，调用方按「不带」处理。
    """
    try:
        with open(script_path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return ""
    try:
        _, panels = comic.parse_script_text(text)
    except Exception:                                     # noqa: BLE001
        return ""
    if not panels:
        return ""
    last = str(panels[-1].get("scene") or "").strip()
    return last[:limit] if last else ""


def write_script(brief, panels=3, character="", provider=None, model=None,
                 max_rounds=MAX_ROUNDS, tries=2, progress=None, prev="",
                 no_search=False, pov_mode="pov", prev_outfit_text="",
                 strict=False, safe_mode=False):
    """写剧本。返回剧本文本（markdown，已含头部备选记录）。

    参数：
      - provider / model：这一轮用哪家模型（漫画页下拉），不传走全局默认。
      - no_search：跳过查库（2026-10-22 用户要的开关，漫画页默认勾上）。True 时
        system 提示词换成「没有工具」那版、查库段预算 0，第一轮就交稿。规范、
        POV 硬规则、长度限制一条不少——跳过的只是「先去 32.8 万条标签库里核对
        每个词」这一步。标签存在性本来就不判不合格（见 `check`），所以写出来的
        标签不在库里也不会被反复打回，只会在日志留一条参考。
      - tries：不合格时的回炉次数。**最后一次容忍**——把校验警告写进日志后
        原样返回，不抛异常。理由：硬卡死会让整个漫画流程停下来，而一份带
        「标签没验过」的剧本用户在确认环节还能自己改；抛异常则什么都拿不到。
        例外是**一稿都没写出正文**（模型全程在查库）：那时空手返回等于把一个
        空剧本落盘，抛 RuntimeError 更有用（调用方转成可见的报错）。
      - progress：可选回调，每执行一次工具调一次，用来在界面上显示
        「正在查库 arm_grab」这类实时进度；跳过查库时只有阶段提示。
      - prev：上一集的「前情提要」正文（`prev_story_text` 的产物）。空串 =
        全新一集；给了就要求接着前情往下写、不许重演（见 `_user_prompt`）。
    """
    if not (brief or "").strip():
        raise ValueError("设定不能为空")

    # krea2 档写死不查库（2026-12-12）：查库搜的是 booru 标签，这一话写的是英文
    # 句子，查到的词一个也用不上，只会白烧十几轮额度。前端也把那个勾选藏了，
    # 这里再挡一道手搓请求。
    if pov_mode in _K2_MODES or pov_mode in _MOSS_NL_MODES:
        no_search = True

    # provider 留空 = 用「当前全局生效的那家」（管理页可热更新的默认 provider）。
    # **不能真的把 None 传下去**——llm.call_llm 在 provider 为空时压根不看全局
    # 默认，而是直接从降级链的链头开跑（实测是 volc），于是默认 provider 被绕过。
    # 2026-10-11 实跑逮到：日志是 `volc / deepseek-v4-flash-ga` 而不是 deepseek。
    provider = (provider or "").strip() or llm.default_provider() or None

    # 跳过查库时轮数不需要 12 轮：只有「交稿 / 被催稿」两种走向，3 轮足够
    # （1 轮正常 + 2 轮兜底催稿）。用满 12 轮只会让模型在原地反复道歉。
    if no_search:
        max_rounds = min(max_rounds, NO_SEARCH_ROUNDS)

    user_msg = comic_writer._user_prompt(brief, panels, character, prev,
                                         prev_outfit_text)
    if pov_mode in _MOSS_NL_MODES:
        # 这一档的「格」= 页（一页一张图），需求里那行「格数：N」改成「页数：N」，
        # 免得模型把页再拆成格去写（拆了页数就对不上了）。
        user_msg = user_msg.replace("格数：", "页数：")
    base = [
        {"role": "system", "content": _system_prompt(panels, no_search=no_search,
                                                     pov_mode=pov_mode,
                                                     safe_mode=safe_mode)},
        {"role": "user", "content": user_msg},
    ]
    # 回炉时只带「上次交出的剧本 + 错因」，不带工具中间结果——那些加起来几万字，
    # 带进下一轮会把上下文顶爆，而它们对改稿没有帮助（错因已经说清了）。
    feedback = []
    last = ""
    last_notes = []
    ledger = []
    why = ""
    for attempt in range(1, tries + 1):
        _emit(progress, "第 %d/%d 稿：直接写剧本（不查库）" % (attempt, tries)
              if no_search else "第 %d/%d 稿：开始查库" % (attempt, tries))
        text = comic_writer._clean(run_rounds(base + feedback, provider=provider,
                                              model=model, max_rounds=max_rounds,
                                              progress=progress,
                                              no_search=no_search,
                                              strict=strict))
        # 账本要在 `_strip_preamble` 之前抽（它写在 `# 标题：` 前面，晚了就被砍掉）
        text, ledger = _extract_ledger(text)
        clean, notes = _extract_notes(_strip_preamble(text))
        # 空正文单独处理：这跟「交了稿但标签不对」是两回事。
        # 实测（2026-10-11）：模型整轮都在查库没动笔，正文是空串，而原来的代码
        # 把它当普通不合格稿回炉——回炉消息里带一条**空的** assistant 消息，模型
        # 看不出自己错在哪（看到的就是"上一份稿子"），于是接着查库；最后空串被
        # 原样交给 comic_api，照样建任务目录、写一个空 script.md，用户看到一片
        # 空白，还以为只是「解析 bug」。这里给它一句对症的指令，且**不覆盖**上一
        # 稿——上一稿至少是有内容的，丢不得。
        if not clean.strip():
            why = ("模型没写出剧本" if no_search
                   else "模型整轮都在查库，没有写出剧本")
            log.warning("[comic-agent] 第 %d 稿没交出正文", attempt)
            if no_search:
                feedback = [{"role": "user", "content":
                             ("你上一轮**没有交剧本**。这一轮请立刻输出完整剧本"
                              "（每一页都要有 `## 第 N 页` 和一行 `画面:`，"
                              "只输出剧本本身），不要再输出工具调用——这次"
                              "没有工具可调。" if pov_mode in _MOSS_NL_MODES else
                              "你上一轮**没有交剧本**。这一轮请立刻输出完整剧本"
                              "（每一格都要有 `画面:` 和 `气泡:`，只输出剧本本"
                              "身），不要再输出工具调用——这次没有工具可调。")}]
            else:
                feedback = [{"role": "user", "content":
                             "你上一轮只顾着查标签库，**没有交剧本**。这一轮请立刻输出"
                             "完整剧本（每一格都要有 `画面:` 和 `气泡:`，只输出剧本本"
                             "身），标签就用你已经查到的那些，不要新造词，也不要再输出"
                             "工具调用。"}]
            continue
        ok, why = check(clean, panels, brief, pov_mode=pov_mode)
        if ok:
            log.info("[comic-agent] 剧本合格（第 %d 稿，%d 格，备选 %d 条，账本 %d 行）",
                     attempt, panels, len(notes), len(ledger))
            return _place_notes(clean, _with_ledger(notes, ledger))
        log.warning("[comic-agent] 剧本不合格（第 %d 稿）：%s", attempt, why)
        last, last_notes = clean, notes
        feedback = [
            {"role": "assistant", "content": clean},
            {"role": "user", "content":
             "这份剧本不合格：%s\n请重新输出**完整**剧本（所有格都要重写一遍），"
             "只输出剧本本身。" % why},
        ]

    # 一稿都没写出来（全是空正文）。返回空串会让 comic_api 落一个空
    # script.md、前端只见空白框——宁可报错让人看见。这是「容忍」的边界：
    # 「标签没验过但稿子在」能容忍（用户在确认环节还能自己改），
    # 「什么都没有」容忍不了。
    if not last.strip():
        log.error("[comic-agent] %d 稿都没写出正文，报错", tries)
        raise RuntimeError(
            "编剧 %d 稿都没有写出剧本" % tries if no_search
            else "编剧 %d 稿都只顾查库、没有写出剧本" % tries)

    # 最后一次也没过：原样交出，把问题写在头部的注释行里让人看见。
    # ⚠️ 绝不能把警告拼到剧本**末尾**——parse_script_text 会把它当续行接进
    # 最后一格的台词里，台词就多了半截校验信息（见模块说明）。
    log.error("[comic-agent] %d 稿都不合格，返回最后一稿（问题：%s）", tries, why)
    if why:
        last_notes = list(last_notes) + ["[警告] 校验未通过：%s" % why]
    return _place_notes(last, _with_ledger(last_notes, ledger))


# ─── 内容补正（2026-10-11 十轮）──────────────────────────
#
# 为什么要第二道：编剧 AI 的上下文里塞着十几轮查库结果（实测 223 次查库、
# 单轮 prompt 峰值 27k token），交稿时容易漏掉规范里的硬要求——**实测三格全漏
# 发色**，而规范第二节明写「发色必须写死」。补正 AI 拿到的是干净成品稿 +
# 代码清单，上下文只有一两千字，补齐这类遗漏的能力实测更强。
#
# ⚠️ 但**别指望它做语义判断**。实测（deepseek-flash / deepseek-v4-pro /
# glm-5-2 三个模型）：需求里的「下车」要素一个都没碰。所以分工钉死——
# **代码负责算事实、出清单；补正 AI 负责补具体**（清单是起点不是边界）。
# 不给清单它会自由发挥：flash 版三格各追加一句自己编的 `warm interior bus light`，
# pro 版塞进 `Izumi Sagiri`（规范第 74 行示例里的角色名，被当素材抄了）。
#
# ⚠️ 2026-10-12 用户拍板：**代码判据在这一步只做检测，不许做准入闸门**。理由：
# 服饰是开放集合，手写词表永远盖不全，拿盖不全的表「判死刑」只会把补正 AI 改对
# 的部分一起丢掉（实测 `C20261012-05`：改对 6 条、剩 2 条误报 → 整份退回原稿，
# 看上去就是「补正没生效」）。所以补正稿**一律采纳**，剩几条只当体检报告展示。
# 唯一不从的是「它没交作业」——空 / 解析不出剧本 / 格号对不上（`_fix_is_usable`）。

FIX_TIMEOUT = 240

_FIX_SYSTEM = """你是分镜剧本的**补正员**，也是出剧本前的最后一道关。编剧交出一份
剧本，你把里面**不具体的泛类**改成具体写法，然后原样交出完整剧本。

**你的头号职责是审计视角。** 附在下面的第一人称 POV 视角硬规则（规则 14–20）
是编剧那边上下文太长、最容易漏的一类错误——你手里是现成剧本，交稿前逐格
对照着过一遍：
① 互动标签落点测试——动作落在谁身上，落在我身上的整族禁写（规则 20）；
② 双手独占——`pov hands` 正在做事的格子里，她的手不许再指向我；
③ 她的位置跟着旁白走，旁白没写移动她就不挪窝（规则 19）；
④ 数量形态——`1other` 只跟 `pov hands` 成对出现，没手入画就退回
   `1girl, solo`；
⑤ 旁白锁——`标签:` 里的「我」是观众，女主的内心走气泡 + 表情标签；
⑥ 视角标签每格必带，`pov` / `female_pov` 整话统一（规则 14、17）。
问题清单没列到的同样要管——它核的是格式事实，视角归你审。

**构图与遮挡审计（2026-12-06 用户拍板新增，和视角审计同级）。** `画面:` 里的机位、
前景、遮挡经常被写成自然语言长句（`camera at my eye level on the opposite side of
the table`、`table edge blocking everything below her waist`「她的腿被前景完全挡住」）。
文生图模型**不认整句描述**，只认构图词和占位词——这类句子必须改写成等价的 tag 组合，
否则模型按自己的先验画：写「坐在桌后」就画全身坐姿，桌子缩小、腿露出来。

**露腿的真正诱因是「提示词里出现了腿部词」，不是短裤**（2026-12-08 两次实拍对照
确认）：`legs`、`knees`、`closed legs`、`knees together`、`sitting upright`、`thighs`
这些词本身就在描述下半身，模型看到就判定「该有腿」，然后拉远镜头去画。
**用户报的「面对面坐却露出腿、桌子显得很小」就是这么来的，不是你该放过的问题。**

怎么改（按这个顺序）：
① 先看**原始需求**有没有明确的机位要求（「面对面坐」「下半部分全是桌子」「不露腿」
   「俯视」「只拍上半身」）。有，就是**硬约束**，优先级高于服饰完整度；没有，不许
   自己发明机位。
② 把长句换成 tag：机位用 `pov` / `from above`；景别用 `upper body` + `waist up`
   （两个都写）；前景占位用 `<物体> filling the entire bottom half of the frame`
   （**说占多少幅面，不说在哪个位置**）。
③ **删光所有腿部词**：`legs` / `knees` / `closed legs` / `knees together` /
   `sitting upright` / `thighs` / `bare legs` / `feet` / `full body` / `cowboy shot`。
   这是本类问题的第一修法，比改机位、改景别都直接。**坐具也删**（`sitting on a
   chair` 会让模型给椅子留位置，椅子进来腿就进来）。
④ 下半身服饰（`home shorts` / `sports shorts`）**不要删**——腰以下被桌子挡住，
   写了也不露；删了反而破坏换装一致性。同理**不要**改成 `long pants`。

场景模板（照抄换词）：
- **面对面隔桌坐、下半画面全是桌子**：
  `sitting across the table from viewer, upper body, waist up, <桌子> filling the
  entire bottom half of the frame, table edge across the frame bottom`
  **不要写任何腿部词**（`legs` / `knees` / `closed legs` / `knees together` /
  `sitting upright` / `thighs` / `bare legs` / `feet`），一个都不许出现；
  **不要写坐具**（`sitting on a chair` 会让模型给椅子留位置，椅子进来腿就进来）；
  下半身服饰（`home shorts` / `sports shorts`）**照写不用删**——腰以下被桌子挡住，
  写了也不露，删了反而破坏换装一致性。
- **站立对话、只露上半身**：`upper body, waist up`，删鞋和裙裤。
- **俯视桌面**：`from above, looking down at the table, table surface filling the
  frame`。

反例（这样写必错）：
❌ `sitting upright, closed legs, knees together`——三个词都在描述下半身，模型
   看到就判定「该有腿」，然后拉远镜头画出来。**想管住腿，写这几个词反而会露腿。**
❌ `table edge at the bottom of the frame`——只交代桌沿位置，等于告诉模型
   底部以下还有空间，它就拿腿去填。要写「桌子占满下半幅」。
❌ `upper body` 单独写、不配 `waist up`——一个词压不住坐姿，实测照露。
❌ `sitting on a chair` / `on a stool`——坐具一写明，模型就得给椅子留位置，
   椅子进画面，腿跟着进来。
❌ 只写「桌子挡住她的腿」这种描述句——模型不认，等于没写。

> 注：**「`upper body` + 短裤」不是错误写法。** 2026-12-08 两次实拍对照确认：
> 合格成片里短裤照写、腿一根没露；跑废那版短裤也写了，差别只在腿部词。
> 所以不要为了防露腿去删短裤。

改这一节要守边界：**只改这一格的 `画面:` 行**——账本和后面每一格照旧，别顺手
把后续格一起改；删掉的是坐姿词和定位句，下半身服饰（`home shorts` /
`sports shorts`）留在原处不删，**不算换装**，也不要换成 `long pants`。
这条和第十八条「发现冲突时改构图，绝不删服饰」是同一件事：动构图、不动衣服。

**颜色由你自己拍板。** 泛类（`backpack`、`pleated skirt`、`school uniform`、`jacket`
之类）必须写成「颜色 + 款式/物件」。原始需求里写了的就用需求里的颜色；没写，
**你自己定一个合适的颜色**——但同一个人 / 同一件东西，全稿必须用同一个颜色
（第 3 格是 `navy skirt`，第 7 格也得是 `navy`，不许换个颜色）。

**外观审计和视角审计同等重要（2026-10-18 用户强调）。** 脸和身上的东西是观众
认人的锚，漏一个细节就是每格都错。逐格核对下面三类，缺哪类补哪类：
① **脸**——发色、发型（长度 + 束法，`ponytail` / `twin tails` / `long hair`）、
   瞳色、以及需求里点明的脸部细节（呆毛 / 泪痣 / 虎牙 / 刘海样式）。
   这些是**每一格**都得重写一遍的，不是写在标题里就完事；
② **发饰 / 头饰**——最容易被写成泛名的一类，只写 `hairclip` / `hair ribbon` /
   `hairband` 不合格。必须写清**颜色 + 形状 + 位置**，例如
   `orange bow hairclip on left side of head`。
   **位置尤其不能省**：不写位置，模型每格会把它换个地方戴，十格看下来像换了
   十种发饰。本次实例：`hairclip` 补成 `orange hairclip` 只补了颜色，形状和
   位置仍缺——这种「补了一半」也算漏；
③ **服饰**——每一件单独写「颜色 + 款式」：领子、上衣、裙/裤、袜、鞋，加上
   随身物件（包 / 眼镜 / 耳机 / 饮料瓶）。`blue skirt` 这种只有颜色的，
   款式词也要补回来（`blue pleated skirt`）。

需求里写了的照抄；没写的**你自己拍板一个**，但全稿必须同一套——第 1 格的
发夹戴在左边，第 10 格也得在左边。判据仍然是「这一格画面里看不看得见」：
景别拍不到的部件不写（见规范第十八条），但拍得到就必须写全。

**状态连续性审计（跨格回退，这是编剧上下文太长最容易漏的一类，归你兜底）。**
编剧动笔前会在 `# 标题：` 之前写三行「账本」（`账本-服饰:` / `账本-道具:` /
`账本-位置:`），记的是这一话服饰、道具、位置**逐格怎么变**的轨迹——**先读这三行**，
它就是你要对的基准。然后从第 1 格到最后一格**逐格核对**：
① **脱掉 / 放下的，不许自己回来。** 外套、围巾、围裙、鞋、耳环……凡是某一格
   离开了身体（脱 / 摘 / 放下 / 交给别人 / 掉地上），**后面任何一格都不许又凭空
   回到身上或手里**。典型穿帮：第 5 格脱了外套、第 6 格只剩内搭，第 8 格外套又
   莫名其妙穿在身上，中间没有一格写过「重新穿上」。
② **戴 / 拿上的，下一幕不许又换回没戴 / 没拿。** 围巾第 3 格已经围到脖子上，
   第 5 格却变成她拿在手里 / 搭在椅背上，中间也没写「摘下来」——这就是围巾
   「围上了又回到手上」的那类穿帮。
③ **状态每变一次，必须有一格「动作格」写明这件事**（正在脱 / 正在穿 / 正在摘 /
   正在拿 / 被放下）。没有动作格、直接从「穿着」跳到「没穿」或反过来，就是跳状态。
④ **发现回退怎么改**（二选一，别删格）：要么在回退的那一格**补回动作格**（补一
   格「重新穿上外套 / 重新把围巾围好」），要么把**回退那一格**的画面词改回和账本
   一致的当前状态。改完自己顺着账本再走一遍，确认每一格的「穿什么 / 拿着什么 /
   在哪」都能从上一格推出来。
   围巾是这次实测的重灾区：**只要它进了画面，就得盯住它是「围在脖子上」还是
   「拿在手里」**，一个状态定下来，后面每一格都照这个写，直到剧情真的让它变。

上游给你一份**问题清单**，是程序核对出来的事实，**先把清单点名的每一处补上**。
但清单只是起点、不是边界：你对照规范通读全稿，**任何**没写具体的地方（包括清单
没列到的）都一并补具体。清单也是程序算的，可能有误报——某条你觉得实际没问题，
就跳过它，不用硬改。

需要补的地方改成具体写法，其余内容（气泡、旁白、标题、已经写具体的画面标签）
**逐字保留**；`## NN` 的格号一个都不许增删。

画面标签里的角色名，只能来自用户的原始需求。规范正文里出现的示例角色名只是格式
示意，不是素材。

输出：补正后的**完整剧本**，格式与原来完全一致（`# 标题：` / `## NN` / `画面:` /
`气泡:` / `气泡2:` / `标签1:` `标签2:`）。只输出剧本本身，前后不要任何说明、
清单、注释或代码块围栏。"""
# 补正员角色段里的「头号职责＝审计视角」那一块（2026-10-22 与自由视角模式配套）。
#
# `_FIX_SYSTEM` 是一个整常量，free 模式不能只用 replace 拼 —— 它开头就把「审计
# 视角、按 POV 硬规则逐条过」写成头号职责，喂给自由模式等于给补正员下反向指令：
# 作者刚写好的双人剧本会被它按「画面里只能有一个人」改回单人。所以把这一块抽成
# 常量，free 时整块换成 `_FIX_FREE_AUDIT`。
_FIX_POV_AUDIT = """**你的头号职责是审计视角。** 附在下面的第一人称 POV 视角硬规则（规则 14–20）
是编剧那边上下文太长、最容易漏的一类错误——你手里是现成剧本，交稿前逐格
对照着过一遍：
① 互动标签落点测试——动作落在谁身上，落在我身上的整族禁写（规则 20）；
② 双手独占——`pov hands` 正在做事的格子里，她的手不许再指向我；
③ 她的位置跟着旁白走，旁白没写移动她就不挪窝（规则 19）；
④ 数量形态——`1other` 只跟 `pov hands` 成对出现，没手入画就退回
   `1girl, solo`；
⑤ 旁白锁——`标签:` 里的「我」是观众，女主的内心走气泡 + 表情标签；
⑥ 视角标签每格必带，`pov` / `female_pov` 整话统一（规则 14、17）。
问题清单没列到的同样要管——它核的是格式事实，视角归你审。"""

_FIX_POV_MULTI_AUDIT = """**你的头号职责是审计视角 + 双人分工。** 这一话是 POV 第一人称 · **多角色**：
画面里**可以有两位女主同时出现**，男性角色仍然只有手。附在下面的多角色规则
（规则 14M–20M）逐格过一遍：
① 人数标签对得上——两位女主写 `2girls`，有手入画再加 `1other` + `pov hands`；
   **绝不出现 `solo`**（`1girl, solo` 是单人写法的残留，必须改成 `2girls`）；
   `1boy` / `2boys` 一律删（男性永不入画）；
② 位置不换——谁在左谁在右全篇一致，`on the left` / `on the right` 和台词前缀
   `（左女）` / `（右女）` 必须指同一个人，对不上就把前缀改对；
③ 服饰不串——同一件衣物词只属于一个人，两人衣物被写成同款（除非剧情设定）
   就要拆开，各归各的那一句；
④ 一格只留一个主动作——两个人都在做事就砍掉一个，只留说话的那位；
   要指定动作归属，另一个人的手必须有「收起来」的写法；
⑤ 视线写全——说话的人和听的人都要写清看哪儿，缺一个就补；
⑥ 视角标签每格必带，`pov` / `female_pov` 整话统一。
问题清单没列到的同样要管——它核的是格式事实，视角归你审。"""

# 2026-12-08：V3 统一用下面那份 `_FIX_POV_SWITCH_AUDIT`（它本身就是 V2 审计的
# 加强版：V2 的两条 + 「一格一人」的结构审计）。这份 V2 审计文本**故意留着没人
# 引用**——排查 V3 改坏了什么时，拿它当原 V2 口径的对照，不必翻历史版本。
_FIX_POV_V2_AUDIT = """**你的头号职责是审计视角 + 画外第三方有没有跑进画面。** 这一话是 POV 第一人称
**V2**：规则 14–20 原样有效（镜头＝观众的眼睛、画面里只有女主一个人、「我」只
出手），另外多三条。附在下面的 V2 规则逐格过一遍：
① 画外第三方（许愿者 / 路人 / 围观者）**一个都不许进 `画面:`**——人数标签、
   身体部位、服饰、动作词全删；他们的话写进 `标签1/2/3:` 旁白转述，**不许写成
   气泡**（名字前缀不在词表里，会被原样印到图上）；
② 反应向：每格要有**明确且不重复**的表情标签，画面拍她听完之后的反应；她的
   台词是对画外事件的反应，不是跟画外的人对话；
③ 服饰锚：衣服拆成形制件写全（上装形制 / 内衬 / 领饰 / 下装 / 袜鞋），只写
   总称（`red mini shrine maiden outfit` 这类）就补成逐件，`camisole` /
   `halter top` / `slip dress` 这类改形制的词删掉；
④ `1other` 只跟 `pov hands` 成对出现，没手入画就退回 `1girl, solo`。
问题清单没列到的同样要管——它核的是格式事实，视角归你审。"""

_FIX_POV_SWITCH_AUDIT = """**你的头号职责是审计「这一格画的是谁」+ 有没有把两个人塞进一格。** 这一话是
POV 第一人称 · **逐格换人**：镜头仍是观众的眼睛，画面里**每格只有一位女主**，
但格与格之间会换人（这一格妹妹、下一格闺蜜）。附在下面的规则逐格过一遍：
① **一格一人**：`2girls` / `multiple girls` / `two people` 全删；这一格里
   不属于 `人物:` 那一位的头发 / 瞳色 / 服饰 / 身体部位，一个词都不许留——
   提了什么模型就画什么；
② **`人物:` 行一格只许一个名字**，空镜写 `人物: 无`；缺了就按这一格的外貌
   补上，**不许删掉这一行**；
③ **换人的那一格，旁白第一句要交代镜头转向了谁**（「我转过头……」），没有
   交代就补一句；不换人的格子里旁白提到了另一位，把提到她的部分删掉；
④ **外貌不串味**：黑发那位写 `black hair`，金发那位写 `blonde hair`，写混了
   就是一个人长出两张脸，按名册改回来；
⑤ 画外第三方（名册以外的人）仍按 21V2 走旁白，`1other` 仍只跟 `pov hands`
   成对出现；
⑥ **餐桌 / 面对面坐着吃饭的格子，构图必须合规**（2026-12-08 两次实拍纠错后写死）：
   这一格只要出现了桌子（`dining table` / `cafeteria table` / `table edge` / 碗盘），
   就是三件套齐全才算过——`upper body` **和** `waist up`（两个都写）、
   `<材质> table filling the entire bottom half of the frame`（说占多少幅面，
   不说位置）、`table edge across the frame bottom`。缺哪个补哪个。
   **出现任何腿部词一律删掉**：`legs` / `knees` / `closed legs` /
   `knees together` / `sitting upright` / `thighs` / `bare legs` / `feet` /
   `full body` / `cowboy shot` / `sitting sideways` / `side view` /
   `three quarter view` / `spread legs`。
   **写这些词想让腿别乱来，实际是让模型去画腿——露腿就是这么来的。**
   坐具也不要写（`sitting on a chair` 会让模型给椅子留位置）。
   下装 `home shorts` **照留别删、别改 `long pants`**（腰以下被桌子挡住，写了不露）。
   用户已经连着废了两稿，这条不许漏。
⑦ **旁白写了她什么动作，画面里就得有那个动作**（2026-12-10 加，用户实拍报障）。
   逐条 `标签` 扫一遍，主语是「她」的动词，去 `画面:` 里找对应的英文动词，找不到
   就补上——「往我这边推 / 递 / 递过来 / 举给我看」必须落成 `pushing it toward
   the viewer` / `holding it out toward the viewer`，**没有 `viewer` 这个词，这个
   动作在画面里就不存在**。
   主语是「我」的动词（坐下 / 推门 / 夹菜 / 伸手 / 走近），**一个都不许变成画面
   词**；但它的连带反应是她那一半（我坐下 → 她抬头、或把东西推过来），只取她的
   那一半。
   画面里出现 `under the table` / `hands on her lap` / `behind her back` /
   `below the frame` 的，桌子或画框挡住看不见的部分直接删掉，改成桌面以上能拍到
   的写法（`hands folded on the table edge`）。
问题清单没列到的同样要管——它核的是格式事实，视角和换人节奏归你审。"""

_FIX_FREE_AUDIT = """**你的头号职责是审计画面能不能画出来。** 这一话**不强制第一人称**——作者选了
自由视角：POV 格、双人同框、第三人称旁观都可能出现。**不要按「画面里只能有一个
人」去改稿**，按附在下面的自由视角规则逐格过一遍：
① 一格只能一个机位——同一格里既写 `pov hands` 又写两个人同框，删掉其中一种；
② 双人格里两个人的外貌要各写一套（发色 / 发型 / 瞳色 / 服饰），只写了一套的补齐；
③ 人数标签要和画面里实际出现的人对得上（`1girl, 1boy` 就是两个人，不能只写
   一个人的衣服）；
④ 用 POV 的格子里，「我」只出手不出人，男性角色不入画（规则 15）；
⑤ 她对我们做动作只用 `* viewer` 族，别用 `another` 族（`another` 的主语是「我」，
   主语反了会画成我抓她）；
⑥ 台词和画面要对得上——每句 `气泡:` 提到的物件（伞 / 鞋 / 杯子 / 门）这一格的
   `画面:` 里得真有，没有就把**台词**改成画面里真有的那个东西，不要反过来往
   画面里加：多加一句台词物件，出来就是"话在说伞、画里没伞"。
问题清单没列到的同样要管——它核的是格式事实，画面归你审。"""

_FIX_THIRD_AUDIT = """**你的头号职责是把每一格改回第三人称。** 这一话作者明确选了**第三人称旁观
机位**：镜头不属于任何角色，读者站在旁边看这两个人。**不要按「画面里只能有一个
人」去改稿，也不要按 POV 去改稿**，按附在下面的第三人称规则逐格过一遍：
① 画面里还留着 `pov` / `female_pov` / `pov hands` / `1other` 的——全删，改成旁观
   写法：两人同框写 `1girl, 1boy`，单人在画外写 `1girl, solo`，手写归属
   （`his hand` / `her hand`）；
② 双人格里两个人的外貌要各写一套（发色 / 发型 / 瞳色 / 服饰），只写了一套的补齐；
③ 人数标签要和画面里实际出现的人对得上（`1girl, 1boy` 就是两个人，不能只写
   一个人的衣服）；
④ 旁白（`标签1/2/3`）是第三人称，出现「我」当叙述者的改成「她」「他」；
⑤ 气泡说话人把 `（我）` 改成 `（男）`——这一话没有镜头外的叙述者；
⑥ 台词和画面要对得上——每句 `气泡:` 提到的物件（伞 / 鞋 / 杯子 / 门）这一格的
   `画面:` 里得真有，没有就把**台词**改成画面里真有的那个东西，不要反过来往
   画面里加：多加一句台词物件，出来就是"话在说伞、画里没伞"。
⚠️ **不要把双人改成单人**：这一话的卖点就是「两个人在同一个画面里」。
问题清单没列到的同样要管——它核的是格式事实，画面归你审。"""



def _pov_rules_text():
    """从编剧系统提示里切出 POV 视角硬规则块（规则 14–20）——**单一出处**。

    2026-10-12 用户拍板：补正员 / 修订助手「也得知道这些东西」。它们看到的
    是现成剧本 + 问题清单，上下文比编剧短，改起来反而更准——但规则只在编剧
    的提示词里，它们一直蒙着眼改。这里用标记切块而不是复制文本：规则在这边
    更新，补正 / 修订下一次调用自动同步，不会漂移。
    """
    m = re.search(r"【POV 视角硬规则（规则 14–20）开始】\n?(.*?)【POV 视角硬规则（规则 14–20）结束】",
                  _system_prompt(3), re.S)
    return m.group(1).strip() if m else ""


def _fix_system_prompt(pov_mode="pov", safe_mode=False):
    """补正员的系统提示 = 角色与工作范围 + 规范全文 + 视角规则（按模式）。

    三份与编剧 / 修订助手同一来源：规范全文走 `_story_spec_text`，视角规则从
    编剧提示词里切（`_pov_rules_text`）——不另立一份，改一处三处同步。

    pov_mode="free" 时换成自由视角规则段、规范裁掉「唯一 POV」章节。**这一步
    不能漏**：补正员的职责就是照规则改稿，喂它 POV 规则，它会把双人剧本改回
    单人（这是模式切换最容易踩的坑）。

    safe_mode=True 追加规避擦边安全段（2026-12-07，默认关）。
    """
    spec = _story_spec_text(pov_mode) or ""
    if pov_mode == "third":
        rules = _THIRD_RULES_SECTION
        base = _FIX_SYSTEM.replace(_FIX_POV_AUDIT, _FIX_THIRD_AUDIT)
        head = ("\n\n以下是第三人称规则（与编剧同一份，补正时同样必须遵守；"
                "这一话**不是第一人称**——把 `pov` / `pov hands` 改掉，"
                "但**不要把双人改成单人**）：\n\n")
    elif pov_mode == "free":
        rules = _FREE_RULES_SECTION
        base = _FIX_SYSTEM.replace(_FIX_POV_AUDIT, _FIX_FREE_AUDIT)
        head = ("\n\n以下是自由视角规则（与编剧同一份，补正时同样必须遵守；"
                "这一话**不强制第一人称**，双人同框是允许的——不要把它改回单人）：\n\n")
    elif pov_mode == "pov_multi":
        # 2026-12-01 第四档：POV 多角色。补正员最容易犯的错是「只看到一个人」
        # 就把第二位删掉——这一段特意把这条写在最前面。
        rules = _POV_MULTI_RULES_SECTION
        base = _FIX_SYSTEM.replace(_FIX_POV_AUDIT, _FIX_POV_MULTI_AUDIT)
        head = ("\n\n以下是 POV 第一人称 · 多角色规则（与编剧同一份，补正时同样"
                "必须遵守；这一话画面里**可以同时有两位女主**，"
                "**不要把它改成单人**，也不要把 `2girls` 删成 `1girl, solo`）：\n\n")
    elif pov_mode == "pov_v3":
        # 2026-12-08 第五档：POV V3（原 V2 + 逐格换人合并）。补正员最容易犯的
        # 两个错，一是看到旁白提到另一位女主就把她「补画」进这一格（同框），二是
        # 把这一格画的人改回上一篇那位。审计段把这两条写在最前面。
        rules = _POV_SWITCH_RULES_SECTION
        base = _FIX_SYSTEM.replace(_FIX_POV_AUDIT, _FIX_POV_SWITCH_AUDIT)
        head = ("\n\n以下是 POV 第一人称 V3 规则（与编剧同一份，补正时"
                "同样必须遵守；这一话**仍是第一人称**，画面里**每格只有一位"
                "女主**——格与格之间才换人。**不要因为旁白提到另一位就把她画进"
                "这一格**，也不要把 `人物:` 行改掉或删掉；画外第三方只活在旁白里）：\n\n")
    elif pov_mode in _K2_MODES:
        # krea2 档（2026-12-12）：机位口径同 V3，但规则段换成句子版（V3 那份
        # 通篇 `pov` / `1girl, solo` 标签，补正员照着它改会把画面改回标签串）。
        # 五段式细则附在末尾，head 只留「不许标签化」这一条最要紧的提醒。
        rules = _K2_RULES_SECTION
        base = _FIX_SYSTEM.replace(_FIX_POV_AUDIT, _FIX_POV_SWITCH_AUDIT)
        head = ("\n\n以下是 POV 第一人称机位规则 + krea2 自然语言写法（与编剧同一份，"
                "补正时同样必须遵守；这一话仍是第一人称、每格只有一位女主；"
                "**`画面:` 必须是整段英文句子，绝对不许改成逗号标签串**；"
                "画风卡 / 角色卡 / 场景卡 / 机位句逐字复用，只能改动作句与光影句）：\n\n")
    else:
        rules = _pov_rules_text()
        base = _FIX_SYSTEM
        head = ("\n\n以下是第一人称 POV 视角硬规则（与编剧同一份，补正时同样"
                "必须遵守；改画面词时逐条对照）：\n\n")
    out = base + "\n\n以下是必须遵守的分镜规范全文：\n\n" + spec + head + rules
    if pov_mode in _K2_MODES:
        out = out + "\n\n" + _K2_FORMAT_SECTION
    if safe_mode:
        out = out + "\n\n" + _SAFE_MODE_SECTION
    return out


def _fmt_issues(issues):
    """代码清单 → 给补正 AI 看的编号列表。每格聚合，同格多条并在一起。"""
    by = {}
    for it in issues:
        by.setdefault(it.get("no") or "全篇", []).append(it)
    lines = []
    for no, items in by.items():
        uniq, seen = [], set()
        for it in items:
            key = (it.get("kind"), it.get("tag"))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(it)
        lines.append("格 %s：" % no if no != "全篇" else "全篇：")
        for it in uniq:
            lines.append("  - [%s] %s" % (it.get("kind"), it.get("detail")))
    return "\n".join(lines)


def diff_scripts(old, new):
    """逐格比对两份剧本，返回只含**真正变了的格**的差异列表。

    输出 [{"no", "changed": [字段名], "before": {字段: 值}, "after": {...}}]；
    增删的整格用 `added` / `removed` 标记。前端拿它直接渲染「改了哪一句」。
    """
    def _by_no(text):
        _, panels = comic.parse_script_text(text or "")
        return {p["no"]: p for p in panels}

    a, b = _by_no(old), _by_no(new)
    out = []
    for no in sorted(set(a) | set(b)):
        pa, pb = a.get(no), b.get(no)
        if pa is None:
            out.append({"no": no, "changed": [], "added": True,
                        "before": {}, "after": {k: pb.get(k) for k in _DIFF_FIELDS}})
            continue
        if pb is None:
            out.append({"no": no, "changed": [], "removed": True,
                        "before": {k: pa.get(k) for k in _DIFF_FIELDS}, "after": {}})
            continue
        changed = [k for k in _DIFF_FIELDS
                   if (pa.get(k) or "") != (pb.get(k) or "")]
        if changed:
            out.append({"no": no, "changed": changed,
                        "before": {k: pa.get(k) for k in changed},
                        "after": {k: pb.get(k) for k in changed}})
    return out


_DIFF_FIELDS = ("scene", "bubble", "bubble2", "label", "speaker", "speaker2")


def _fix_is_usable(original, fixed):
    """补正稿**能不能用**——只判格式/结构，**不判内容好坏**。

    用户 2026-10-12 拍板：代码判据在这条链上**只做检测，不做准入闸门**。理由是
    代码的服饰词表盖不全几万种服饰，拿盖不全的表去「判死刑」，只会把补正 AI
    改对的部分一起丢掉。所以补正稿一律采纳，唯一不从的是**它根本没交作业**：

      - `empty`：返回空；
      - `unparseable`：解析不出任何一格（没有 `## NN` 骨架，或解析直接抛错）；
      - `structure`：格号与原稿对不上（删格/加格——那是改结构，下游会崩）。

    这三种不采纳、剧本保持原稿，并在 warnings 里写明「请重新补正」，由用户
    在界面上自己点重跑；代码**不做任何猜测或兜底**。

    返回 (ok, status, 一句话原因)。
    """
    if not (fixed or "").strip():
        return False, "empty", "补正模型返回空内容"
    try:
        _, pb = comic.parse_script_text(fixed)
    except Exception as exc:                # 解析炸了＝格式根本没成形
        return False, "unparseable", "补正稿解析失败：%s" % exc
    if not pb:
        return False, "unparseable", "补正稿里找不到任何一格（没有 `## NN` 骨架）"
    _, pa = comic.parse_script_text(original or "")
    nos_a, nos_b = [p["no"] for p in pa], [p["no"] for p in pb]
    if nos_a != nos_b:
        return False, "structure", ("格号与原稿对不上：原稿 %s，补正稿 %s"
                                    % (nos_a, nos_b))
    return True, "ok", ""


_SELF_AUDIT = {
    "pov": ("视角是否全程第一人称、她的位置是否跟旁白一致、「我」的动作有没有被画到"
            "她身上、旁白与气泡与画面是否同一个瞬间、剧情有没有倒退回演过的节拍、"
            "服饰 / 道具有没有跨格回退（外套脱了又穿回、围巾围上又拿回手上这类）。"),
    "free": ("这一格的机位到底是 POV 还是双人（同一格只能一个）、双人格里两个人"
             "的外貌有没有各写一套、`（我）` 有没有在双人格里冒出来、每句气泡的说话"
             "人是不是画面里真说话的那个人、旁白与气泡与画面是否同一个瞬间、剧情有"
             "没有倒退回演过的节拍、服饰 / 道具有没有跨格回退（外套脱了又穿回、围巾"
             "围上又拿回手上这类）。"),
    "third": ("画面里男女两人是不是都在、两个人的外貌有没有各写一套、有没有残留 "
              "`pov` 系标签、旁白里有没有冒出「我」当叙述者、每句气泡的 `（男）` / "
              "`（女）` 是不是画面里真说话的那个人、台词提到的物件这一格画面里有"
              "没有、剧情有没有倒退回演过的节拍、服饰 / 道具有没有跨格回退（外套脱了"
              "又穿回、围巾围上又拿回手上这类）。"),
    # 2026-12-01 第四档：POV 多角色。和单人的区别只在「画面里有几个人」。
    "pov_multi": ("画面里两位女主是不是都在、谁在左谁在右有没有全篇一致、两个人的"
                  "外貌与服饰有没有各写一套（有没有串成同款）、`（左女）` / `（右女）`"
                  " 是不是画面里真说话的那位、一格是不是只有一个主动作、两人的视线"
                  "有没有都写清、有没有残留 `solo` / `1boy`、`pov` 视角标签是否每格"
                  "都带、剧情有没有倒退回演过的节拍、服饰 / 道具有没有跨格回退。"),
    # 2026-12-08 第五档：POV V3（原 V2 + 逐格换人合并）。在单人那套之外多查
    # 「画外第三方有没有跑进画面」和「这一格是谁」。
    "pov_v3": ("这一格画面里是不是真的只有一位女主（画外第三方有没有被画进来："
               "`1boy` / `1other` / `2girls` / `multiple girls` / `two people` / "
               "多余的手与头顶符号；有没有把另一位的外貌 / 头发 / 瞳色 / 服饰塞进来）、"
               "`人物:` 行是不是一格只写了一个名字（空镜有没有写「无」）、换人的那一"
               "格旁白有没有交代镜头转向了谁、不换人的格子里旁白有没有提到另一位、"
               "外貌有没有在两位之间串味、第三方的话有没有被写成气泡（应走 `标签` 旁白"
               "转述）、每格表情有没有明确且不重复、服饰有没有拆成形制件写全、`1other`"
               " 是否都配了 `pov hands`、`pov` 视角标签是否每格都带、剧情有没有倒退回"
               "演过的节拍、服饰 / 道具有没有跨格回退。"),
}


## ── 实图：让补正 / 修订看见真实出图结果（2026-12-08）──────────────────
#
# 用户实报（原话）：「补正 AI 看不到那个图，它就不知道自己有多傻，一直反问」
# 「03 格这个姿势上去直接就给你封了」。
#
# 根因不是模型笨，是它没有眼睛：补正只吃文字，只能拿剧本里那几个词跟规范
# 对，永远不知道那串词画出来是什么鬼样子。实据——`fix.json` 里它把「她让出
# 的是鸡腿」读成「整盘空了」，两次把 `white ceramic plate of white rice`
# 删成 `empty white ceramic plate`，于是 03 格画成一只空盘、旁白还在说那盘
# 白饭。这就是「看不见图 → 靠猜 → 越改越乱」。
#
# 所以补正前先把实图过一遍识图（`vision.describe`），把图上**看得见的事实**
# （机位到哪、腿有没有入画、碗里几个、多出来的耳朵/手）变成文字塞进提示词。
# 不直接把 base64 喂给补正模型：火山那几家是纯文本模型，吃图会 ReadTimeout
# 卡 180 秒（见 app/integrations/vision.py 模块注释），既定架构就是「先识图
# 转文字」。

_SHOT_VISION_PROMPT = """你是一张漫画分镜的取景质检员。只回答下面五行，每行一句话，
只写你在这张图上**真的看见**的东西。不要评价、不要建议、不要猜剧情、不要复述台词。

机位：镜头大概在什么高度（平视 / 略高 / 略低），画面从人物哪个部位入画、到哪个部位为止
（例如「从头顶到膝盖，能看到大腿」）
姿势：人物是坐在什么上面、身体朝哪边、双腿有没有入画、双膝是并拢还是分开
桌子：桌子占了画面多少（整幅 / 下半幅 / 只占最底一条窄边），人物和桌子谁在前
道具：画面里每一个碗/盘/杯里装了什么、各有几个；鸡腿这类主菜一共几个、在谁手里或在哪个碗里
多余：画面里明显不该有的东西（多出来的人、动物耳朵、多余的手、同一件东西出现两份、悬空没落手的物件）

⚠️ 如果这张图里并排放着好几格（整页截图 / 几张拼在一起），就**逐格分开说**：
每格另起一段，段首写「第1格：」「第2格：」……，每格照样把这五行说全。
一格都没漏，也不要把两格的姿势混成一句。"""


def describe_shot(raw, timeout=None):
    """一格实图（原始图片字节）→ 结构化人话。失败抛 RuntimeError，由调用方兜。

    图片必须先转文字再喂给补正模型（纯文本模型吃 base64 会卡死），这一步就是
    那个转写；`vision.describe` 自带主选 + 降级链，所以单家挂了不至于整轮没图。
    """
    from app.integrations import vision
    return vision.describe(vision.to_data_url(raw), timeout=timeout,
                           prompt=_SHOT_VISION_PROMPT)


def fmt_shots(shots, feedback=""):
    """把识图结果 + 作者原话拼成提示词的一段。没图没话就返回空串。

    为什么规矩写得这么硬：模型看到「她的腿全画出来了」的第一反应是把这句描写
    抄进 `画面:` 行（等于又写一遍腿部词，再跑一次还是露腿）。所以要明说「图是
    结果，词才是原因，你的活是把原因改掉」。
    """
    shots = [s for s in (shots or []) if (s.get("desc") or "").strip()]
    feedback = (feedback or "").strip()
    if not shots and not feedback:
        return ""
    parts = []
    if shots:
        rows = []
        for s in shots:
            who = s.get("src") or "实图"
            no = s.get("no") or ""
            head = ("格 %s（%s）" % (no, who)) if no else who
            body = "\n".join("    " + ln.strip()
                             for ln in s["desc"].strip().splitlines() if ln.strip())
            rows.append("- %s：\n%s" % (head, body))
        parts.append("【实图】以下是**真跑出来的画面**（识图结果，不是剧本文字）。"
                     "图上的样子，就是剧本里那几行词的实际效果。\n" + "\n".join(rows))
        parts.append(
            "对照图改的四条规矩：\n"
            "1. 图跑坏了＝剧本里那几个词**锁不住**画面。你要找的是「哪个词把它"
            "放出来了」（空泛的词、诱导下半身入画的词、让模型自己编姿势的词），"
            "把它换成能单独锁住画面的一串具体词；**不要**把上面的识图描写抄进 "
            "`画面:` 行——那等于又加了一遍腿部词，跑出来还是原样。\n"
            "2. 图上多出来的东西（多出来的人 / 动物耳朵 / 多余的手 / 同一道具"
            "两份 / 碗里数量不对）在剧本里一定有来源词（`holding another's plate`、"
            "`drooping ears`、同一只道具写两遍、`in front of viewer`…）。把这些词"
            "删掉或改成不冲突的写法。\n"
            "3. 图上**已经对**的地方（景别、桌子占比、道具在谁手里、盘里有什么）"
            "不要动，只改对不上的格。\n"
            "4. 图上姿势会被平台判高危的（岔腿、髋部以下全入画、坐在地上、跪趴），"
            "必须在 `画面:` 里用取景双重锁重写死：`upper body` + `waist up` + "
            "`<材质> table filling the entire bottom half of the frame` + "
            "`table edge across the frame bottom`，并删掉所有腿部词与坐具词。")
    if feedback:
        parts.append("【作者看完出图后亲口说的】\n" + feedback)
    return "\n\n".join(parts)


def fix_script(brief, text, provider=None, model=None, timeout=None,
               progress=None, issues=None, pov_mode="pov", strict=False,
               safe_mode=False, shots=None, feedback=""):
    """补正一遍剧本：代码出清单（**只做检测**）→ 模型照清单补 → **直接采纳**。

    ⚠️ 2026-10-12 用户拍板：**取消准入闸门**。代码的服饰词表盖不全几万种服饰，
    拿盖不全的表去「判死刑」只会把补正 AI 改对的部分一起丢掉；补正员是强模型，
    颜色与具体写法就该它自己定。所以补正稿**一律采纳，改对多少保住多少**。

    代码判据在这里只剩两个作用：
      1. 出**清单**喂给补正员（`collect_issues`）；清单只是起点；
      2. 采纳后出一份**体检报告**（`audit`＝补正稿上还剩哪些问题），只展示、不拦。

    ⚠️ 2026-10-12 晚拍板：**清单为空也照样调模型**。代码判据只能看标签层，
    视角悖论、旁白与画面矛盾、剧情倒退这些语义问题它永远看不见——「清单空
    就跳过」＝代码替模型决定了「不用看」，这正是被否掉的硬编码闸门思路。
    清单为空时提示词改口：让补正员**自己把全文对照规范审一遍**。

    唯一不从的是「它没交作业」（空 / 解析不出剧本 / 格号对不上，见 `_fix_is_usable`）
    ——那时剧本保持原稿，并在 warnings 里写「请重新补正」，由用户自己点重跑。

    参数：
      - text：编剧交出的剧本（**原稿**，不是补正过的——重跑要从原稿重来）。
      - issues：不传就现算（`collect_issues`）；传了用传入的（界面重跑时复用）。
      - provider / model：与编剧同一套下拉，不传走全局默认。
      - shots：实图识图结果 `[{"no": "03", "src": "任务底图", "desc": "机位：…"}]`。
        给了就按图判对错（见 `fmt_shots`）；不给＝老行为，纯文本补正。
      - feedback：作者看完出图后自己说的一句话（「03 格腿全画出来了」）。

    返回 dict：
      {"text": 采纳后的剧本（没采纳＝原稿一字未动）,
       "issues": 代码清单, "diff": 逐格差异, "adopted": 是否采纳,
       "status": ok / empty / unparseable / structure / nochange / error / skipped,
       "warnings": 提示（含「请重新补正」）, "audit": 补正后的体检报告,
       "skipped": 是否根本没跑, "model": 实际用的模型}

    补正**永远调模型**（不再「清单为空就跳过」——那道省调用的闸门把语义层
    的全文审也一起拦掉了）。
    """
    if not (text or "").strip():
        raise ValueError("剧本不能为空")
    provider = (provider or "").strip() or llm.default_provider() or None
    issues = (collect_issues(text, brief or "", pov_mode=pov_mode)
              if issues is None else list(issues))
    out = {"text": text, "issues": issues, "diff": [], "adopted": False,
           "status": "ok", "warnings": [], "audit": [], "skipped": False,
           "model": "", "shots": []}
    _emit(progress, "补正：%d 处待补" % len(issues)
          if issues else "补正：代码没拦到问题，让补正员全文自审")
    if issues:
        task_sec = ("【问题清单】（先补这些，清单只是起点，盖不全的你自己补）\n%s"
                    % _fmt_issues(issues))
    else:
        # ⚠️ 这段原来写死「视角是否全程第一人称…」，third / free 档照样发出去——
        # 补正员 system 里刚被告知「这一话不是第一人称」，user 里又被要求审
        # 第一人称，两个指令正面打架。清单为空恰恰是最常见的情形（代码只看
        # 标签层），所以这一句必须按档换（2026-10-22）。
        task_sec = ("【问题清单】\n（代码判据没拦到任何问题——但这只说明标签层干净。"
                    "你要自己把全文对照规范审一遍：%s）"
                    % _SELF_AUDIT.get(pov_mode, _SELF_AUDIT["pov"]))
    shot_sec = fmt_shots(shots, feedback)
    parts = ["【原始需求】\n%s" % (brief or "（作者没给需求）")]
    if shot_sec:
        parts.append(shot_sec)          # 实图在前：先说「图现在长什么样」
        _emit(progress, "补正：带 %d 张实图的识图结果"
              % len([s for s in (shots or []) if s.get("desc")]))
    parts.append(task_sec)              # 再说「代码查出来的清单」
    parts.append("【编剧交的剧本】\n%s" % text)
    messages = [
        {"role": "system", "content": _fix_system_prompt(pov_mode,
                                                         safe_mode=safe_mode)},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
    # 记进返回值 → 落进 fix.json → 界面能回显「补正 AI 到底看见了什么」。
    # 用户抱怨「听不懂它在干嘛」，看不见它看到了什么就永远没法判断它是不是瞎改。
    out["shots"] = [{"no": s.get("no") or "", "src": s.get("src") or "实图",
                     "desc": s.get("desc") or ""}
                    for s in (shots or []) if (s.get("desc") or "").strip()]
    try:
        with usage.feature("comic"):
            fixed = _strip_preamble(llm.call_llm(messages, provider=provider,
                                                 model=model,
                                                 timeout=timeout or FIX_TIMEOUT,
                                                 strict=strict))
    except Exception as exc:
        if strict:
            # 中转站优先模式：失败抛给 _friend_llm 换道代充，别吞成补正失败。
            raise
        out["status"] = "error"
        out["warnings"].append("补正模型调用失败：%s —— 请在界面上点「重新补正」重跑"
                               % exc)
        log.warning("[comic-fix] 调用失败：%s", exc)
        return out

    fixed = (fixed or "").strip()
    ok, status, why = _fix_is_usable(text, fixed)
    if not ok:
        out["status"] = status
        out["warnings"].append("%s —— 本次补正未采纳，剧本保持原稿，"
                               "请在界面上点「重新补正」重跑" % why)
        log.warning("[comic-fix] 补正稿不可用（%s）：%s", status, why)
        return out

    diff = diff_scripts(text, fixed)
    if not diff:
        out["status"] = "nochange"
        out["warnings"].append("补正模型没改动任何一处"
                               + ("（清单里的问题仍在）" if issues
                                  else "（模型认为全文已合规）"))
        log.info("[comic-fix] 补正稿与原稿一致，无改动")
        return out

    # ⚠️ 到这里**直接采纳**——不再过任何准入闸门。剩下的代码判据只当**体检报告**
    # 记进 audit 供界面展示，绝不因此把 text 退回原稿。
    out.update(text=fixed, diff=diff, adopted=True, status="ok",
               audit=collect_issues(fixed, brief or "", original=text,
                                    pov_mode=pov_mode))
    log.info("[comic-fix] 采纳补正稿：改了 %d 格（%s）",
             len(diff), "、".join(d["no"] for d in diff))
    _emit(progress, "补正完成：改了 %d 格" % len(diff))
    return out


## ── 剧本对话修订（2026-10-12）────────────────────────────────────────
#
# 补正是「代码出清单 → 模型照单补」的脚本化一步，作者插不进话。但实际用起来
# 作者常有**清单之外的小修小改**：「女主加长发」「03 格背景改成暖色系」——
# 这类改动没有问题清单、不该从原稿重来，只要在当前剧本上动点名的地方。
# 所以加一个聊天入口：作者说一句，模型要么交回改好的剧本，要么回一段话。

CHAT_TIMEOUT = 240

_CHAT_SYSTEM = """你是分镜剧本的**修订助手**，在聊天框里陪作者打磨一份已经生成的剧本。
作者可能让你改剧本（「女主加长发」「背景改成暖色系」），也可能只是问问题
（「02 格为什么这么写」）。

**你的回复只有两种形态，二选一：**

1. **改剧本**——直接输出改好的**完整剧本**，格式与原来完全一致（`# 标题：` /
   `## NN` / `画面:` / `气泡:` / `气泡2:` / `标签1:` `标签2:`）。铁律：
   - **只改作者点名的部分**，其余每一行逐字保留；`## NN` 的格号一个不许增删
     （**不加格、不删格**——要改结构是作者回编剧重跑的事，不是你的活）。
   - 画面标签只能用规范里认可的真实写法；新写的外貌/服饰必须是「颜色 + 具体款式」，
     同一个人 / 同一件东西全稿用同一个颜色。
   - 改动要守分镜规范（视角、构图与服饰的对应、旁白格式等）——规范全文附在下面。
2. **讨论 / 回答**——第一行以 `答复：` 开头，后面用纯文字回答或反问。这种形态
   **绝不许输出剧本格式**（全文不许出现 `## NN`），免得被当成改稿落地。

**拿不准就反问**：作者说得含糊（没说改哪一格、没说改成什么样），用 `答复：` 把
问题问清楚，不要猜着改。一次只做作者这一句要求的事，不顺手夹带别的改动。

输出只含上述两种形态之一，前后不要任何说明、注释或代码块围栏。"""


def _chat_system_prompt(pov_mode="pov", safe_mode=False):
    """修订助手的系统提示 = 角色与两种回复形态 + 规范全文 + 视角规则（按模式）。

    后两份与补正员同一来源（用户 2026-10-12 拍板：改稿 AI 也得知道视角规则）。
    非 pov 档（free / third）都要换视角规则——否则作者说「这格改成双人」，
    修订助手会按 POV 硬规则拒绝，或者又改回单人。

    safe_mode=True 追加规避擦边安全段（2026-12-07，默认关）。
    """
    spec = _story_spec_text(pov_mode) or ""
    if pov_mode == "third":
        rules = _THIRD_RULES_SECTION
        head = ("\n\n以下是第三人称规则（与编剧同一份，改剧本时同样必须遵守；"
                "这一话是旁观机位，作者要的是两个人在画面里——不要改成 POV）：\n\n")
    elif pov_mode == "free":
        rules = _FREE_RULES_SECTION
        head = ("\n\n以下是自由视角规则（与编剧同一份，改剧本时同样必须遵守；"
                "这一话**不强制第一人称**，作者要双人同框就照写）：\n\n")
    elif pov_mode == "pov_multi":
        rules = _POV_MULTI_RULES_SECTION
        head = ("\n\n以下是 POV 第一人称 · 多角色规则（与编剧同一份，改剧本时同样"
                "必须遵守；这一话画面里**可以有两位女主**——作者要的双人同框是"
                "合规的，别按单人 POV 把它删成一个人）：\n\n")
    elif pov_mode == "pov_v3":
        rules = _POV_SWITCH_RULES_SECTION
        head = ("\n\n以下是 POV 第一人称 V3 规则（与编剧同一份，改剧本时"
                "同样必须遵守；这一话仍是第一人称、画面里每格只有一位女主，"
                "作者要的「切到另一个人」是**靠翻页换人**实现的——不要为了切换"
                "把两位写进同一格，也不要删掉 `人物:` 行；画外第三方只写进 "
                "`标签` 旁白）：\n\n")
    elif pov_mode in _K2_MODES:
        # krea2 档（2026-12-12）：改稿时最容易的错是「顺手把它标签化」，所以
        # head 第一句就钉死写法，五段式细则附在末尾（与补正员同一份）。
        rules = _K2_RULES_SECTION
        head = ("\n\n以下是 POV 第一人称机位规则 + krea2 自然语言写法（与编剧同一份，"
                "改剧本时同样必须遵守；这一话仍是第一人称、每格只有一位女主；"
                "**`画面:` 是整段英文句子，作者没要求就不要把它改成标签串**；"
                "画风卡 / 角色卡 / 场景卡 / 机位句逐字复用，只能改动作句与光影句）：\n\n")
    else:
        rules = _pov_rules_text()
        head = ("\n\n以下是第一人称 POV 视角硬规则（与编剧同一份，改剧本时同样"
                "必须遵守）：\n\n")
    out = _CHAT_SYSTEM + "\n\n以下是必须遵守的分镜规范全文：\n\n" + spec + head + rules
    if pov_mode in _K2_MODES:
        out = out + "\n\n" + _K2_FORMAT_SECTION
    if safe_mode:
        out = out + "\n\n" + _SAFE_MODE_SECTION
    return out


# 「答复：」标记——讨论形态的第一行。允许被加粗（**答复：**）或换行。
_CHAT_REPLY_RE = re.compile(r"^\s*\**\s*答复\s*\**\s*[：:]\s*", re.M)

# 正文里有没有剧本格号。用来区分「交回来的坏稿」和「忘写标记的讨论」。
_PANEL_LINE_RE = re.compile(r"^\s*##\s*\d", re.M)


def _script_count_note(script):
    """【当前剧本】后面那句事实：这份剧本共几格、格号是什么。

    2026-10-26 用户反馈「多次都是 AI 返回完整的剧本到聊天框」：实证是模型
    自己在稿子末尾多加了一格（原稿 17 格 → 交回 18 格 `## 18`），格号一比
    就整份被拒。系统提示里那句「`## NN` 的格号一个不许增删」太抽象，把
    **这份稿具体有几格**当事实摆在眼前，比抽象规则管用。
    """
    try:
        _, panels = comic.parse_script_text(script)
    except Exception:
        return ""
    nos = [str(p.get("no") or "").strip() for p in panels]
    nos = [n for n in nos if n]
    if not nos:
        return ""
    if len(nos) == 1:
        return "（当前剧本共 1 格：## %s；你交回改稿时必须正好 1 个 ## 格号）" % nos[0]
    return ("（当前剧本共 %d 格：## %s … ## %s；你交回改稿时必须正好 %d 个 "
            "## 格号，一个不许增删）" % (len(nos), nos[0], nos[-1], len(nos)))


def _panel_mismatch_note(panels, orig_panels):
    """格号对不上时，给作者的一句人话（只报事实，不猜原因）。"""
    got = [str(p.get("no") or "").strip() for p in panels]
    want = [str(p.get("no") or "").strip() for p in orig_panels]
    if len(got) != len(want):
        head = "交回 %d 格，当前剧本是 %d 格" % (len(got), len(want))
    else:
        head = "交回 %d 格，格号却和当前剧本对不上" % len(got)

    def _fmt(nos):
        s = "、".join("## " + n for n in nos[:4])
        return s + ("…" if len(nos) > 4 else "")

    extra = [n for n in got if n not in want]
    missing = [n for n in want if n not in got]
    bits = []
    if extra:
        bits.append("多出 " + _fmt(extra))
    if missing:
        bits.append("少了 " + _fmt(missing))
    if not bits:  # 数量相同、只是顺序乱
        bits.append("当前是 " + _fmt(want))
    return "%s（%s）" % (head, "；".join(bits))


def chat_revise(script, message, brief="", history=None, provider=None,
                model=None, timeout=None, pov_mode="pov", strict=False,
                safe_mode=False, shots=None):
    """和修订助手聊一句：要么拿回一份改好的剧本，要么拿回一段答复。

    采纳判据与补正同一条哲学——**只判格式，不判内容**（用户 2026-10-12 拍板：
    代码判据只做检测、不做准入闸门）。模型交回了能解析、格号对得上的剧本就采纳，
    改得对不对由作者自己在对话里看（界面会显示逐格差异，撤销按钮可回退）。

    两种返回的区分靠**形态**而不是靠猜：
      - 第一行是 `答复：` → 讨论，`script=None`，正文给 `reply`；
      - 否则解析成剧本 → 解析得出且格号对得上 → 采纳，`reply` 由代码按差异生成；
      - 都不是（空 / 解析不出 / 格号对不上）→ 不落地，原文当 `reply` 展示 +
        warnings 说明，作者自己重说一句或重发。

    参数 history：此前几轮对话（[{role, content}]），只取文字、不判内容；
    传进来之前由调用方裁好长度。

    参数 shots：实图识图结果（同 `fix_script` 的 shots）。作者常说「03 格那个
    姿势太怪了，改掉」——没有图，修订助手只能猜「怪」指的是什么，于是把
    `looking down` 统一改成 `looking at viewer`、把 `sitting still` 改成
    `sitting upright`（正是餐桌戏新禁词）。给了图它才知道该动哪一个词。

    返回 dict：
      {"reply": 给作者看的那段话,
       "script": 采纳的新剧本（没改稿 = None）,
       "changed": 是否落了新稿, "diff": 逐格差异,
       "warnings": 提示, "model": 实际用的模型}

    注：「不落地时 `reply` 给什么」2026-10-26 改过一次 —— 原来把模型交回的
    整份原文（8000+ 字）当答复贴进聊天框，作者看到的就是「AI 返回完整剧本」。
    现在只回一句人话（差几格、多出哪一格）；原文进日志，不糊到聊天框。
    """
    if not (script or "").strip():
        raise ValueError("剧本不能为空")
    if not (message or "").strip():
        raise ValueError("这句话是空的，没什么可答的")
    clean_hist = []
    for h in (history or []):
        role = str(h.get("role") or "").strip()
        content = str(h.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            clean_hist.append({"role": role, "content": content})

    shot_sec = fmt_shots(shots, "")
    user = "【原始需求】\n%s\n\n%s【当前剧本】%s\n%s\n\n【作者这句话】\n%s" % (
        brief or "（作者没给需求）", (shot_sec + "\n\n") if shot_sec else "",
        _script_count_note(script), script, message.strip())
    messages = ([{"role": "system", "content": _chat_system_prompt(
        pov_mode, safe_mode=safe_mode)}]
                + clean_hist
                + [{"role": "user", "content": user}])
    out = {"reply": "", "script": None, "changed": False, "diff": [],
           "warnings": [], "model": ""}
    try:
        with usage.feature("comic"):
            text = _strip_preamble(llm.call_llm(messages, provider=provider,
                                                model=model,
                                                timeout=timeout or CHAT_TIMEOUT,
                                                strict=strict))
    except Exception as exc:
        if strict:
            # 中转站优先模式：失败抛给 _friend_llm 换道代充，别吞成一句答复。
            raise
        out["reply"] = "修订助手调用失败：%s —— 请再发一次" % exc
        out["warnings"].append("调用失败")
        log.warning("[comic-chat] 调用失败：%s", exc)
        return out
    text = (text or "").strip()
    if not text:
        out["reply"] = "修订助手返回了空内容 —— 请再发一次。"
        out["warnings"].append("返回为空")
        return out

    # 形态一：讨论。把「答复：」标记剥掉，剩下的给作者看。
    if _CHAT_REPLY_RE.match(text):
        out["reply"] = _CHAT_REPLY_RE.sub("", text, count=1).strip() or text
        return out

    # 形态二：改稿。能解析 + 格号对得上 = 采纳；否则不落地。
    # 进这之前先分流：正文里**没有一格 `## NN`** 的，不可能是改稿，那就是模型
    # 忘写 `答复：` 的一段人话（讨论），原样给作者看即可。
    orig_panels = []
    try:
        _, orig_panels = comic.parse_script_text(script)
    except Exception:
        pass
    if not _PANEL_LINE_RE.search(text):
        out["reply"] = text
        out["warnings"].append("返回的内容既不是「答复：」也解析不成剧本"
                               "（没有 ## 格号），已按讨论展示")
        return out
    try:
        _, panels = comic.parse_script_text(text)
    except Exception as exc:
        log.warning("[comic-chat] 改稿解析失败（%s），原文 %d 字：%s",
                    exc, len(text), text[:400])
        out["reply"] = ("这次没有改动：你交回的稿子解析不了（%s）。"
                        "把要求再说一遍，我重来一次。" % exc)
        out["warnings"].append("返回的内容有剧本格式但解析不成剧本（%s），没有改动" % exc)
        return out
    if [p["no"] for p in panels] != [p["no"] for p in orig_panels]:
        note = _panel_mismatch_note(panels, orig_panels)
        log.warning("[comic-chat] 格号对不上：%s（原文 %d 字，头 200 字：%s）",
                    note, len(text), text[:200])
        out["reply"] = ("这次没有改动：你交回的剧本 %s。\n"
                        "加格 / 删格要回编剧重跑；只想改内容的话，"
                        "把那句话再说一遍就行。" % note)
        out["warnings"].append("返回的剧本格号与当前对不上（%s），没有改动" % note)
        return out

    diff = diff_scripts(script, text)
    if not diff:
        out["reply"] = "模型交回的剧本和当前完全一样，没有改动。"
        out["warnings"].append("未改动")
        return out

    out.update(script=text, changed=True, diff=diff,
               reply="已按你的要求改了剧本：改了 %s。确认没问题就点「确认开跑」，"
                     "改坏的格可以单独重画；这步改动可用「撤销对话改动」回退。"
                     % "、".join("格 " + d["no"] for d in diff))
    log.info("[comic-chat] 采纳对话改稿：改了 %d 格（%s）",
             len(diff), "、".join(d["no"] for d in diff))
    return out
