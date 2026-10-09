"""「提取提示词」——命中关键词**直答**，把那张图当初真正跑的提示词原文发出去。

## 它解决什么

`recall_image` 工具已经能做「按编号查提示词」，但它是**给模型用的**：模型看到
引用里的编号、自己判断要不要调工具、再把结果转述一遍。多两道手：
  - 模型可能判断错（觉得没必要查、或者自己编一段）；
  - 转述时可能改写、加戏、漏掉渠道和种子。

用户 2026-10-07 要求：加一个**关键词直触**——说「提取提示词」就由系统
直接把提示词原文发到聊天里，**完全不经过模型**。这样：
  - 吐出来的就是账本里的原文，一个字不差；
  - 省一次模型调用；
  - 模型没有「编」的机会。

## 跟 recall_image 的分工

- `recall_image`（工具）：给**模型**用。群友引用一张图随口问「这张啥词条」，
  模型自己决定查不查、怎么答。灵活，但依赖模型判断。
- 本模块（直答）：给**用户**用。明确说了「提取提示词」，就当他一定要原文，
  系统直接给。确定、不跑偏。

两者读的是**同一个账本**（`app/image_log.py`），不会不一致。

## 编号从哪来

按优先级：
  1. **消息正文里直接出现的编号**（HT-20261001-081132-772）；
  2. **引用的那条消息**里的编号——发图时编号和图片在同一条消息，群友引用
     它时编号就跟着回到正文（`qq_bot` 会把引用正文拼进来，见 `_quote_body`）；
  3. 正文里没有编号时，退一步用**最近发出的那张图**——「提取提示词」后面
     没跟编号时，用户多半指的就是刚刚那张。

## 只在私聊生效

同 `usage_query`：群聊是多人共用的线，归不到某个人头上，也避免在群里刷屏。
群里命中关键词不直答，照常走模型（模型可以用 `recall_image` 工具自己查）。
"""

import logging
import re

log = logging.getLogger("prompt_query")

# 触发词。用户原话说的就是「提取提示词」，这里放宽几种常见说法，
# 但**必须**含「提示词 / 词条 / prompt」之一，避免误伤日常闲聊。
_KEYWORDS = ("提示词", "词条", "prompt")

# 动词线索：出现其一才算「在要提示词」，而不是在聊提示词这件事。
_VERBS = ("提取", "发我", "发一下", "给我", "来一份", "导出", "复制",
          "是什么", "多少", "查", "看下", "看一下", "给我看")

# 「请教/讨论」的句式标记：出现其一就判**不是**要原文，哪怕句子里有动词线索
# 或很短。典型：「提示词怎么写比较好」「画图提示词的技巧都有哪些」——
# 这类是在问方法，不是在要那张图的词。
_HOW_TO = ("怎么", "如何", "哪些", "哪种", "是什么样", "为什么", "有什么",
           "技巧", "教程", "推荐", "建议", "比较好", "好一点", "吗？", "吗?",
           "吗", "呢")


def looks_like_prompt_query(text):
    """这句是不是在「提取提示词」。

    偏保守（宁可漏、不可误伤）：
      - 必须出现 _KEYWORDS 之一（提示词 / 词条 / prompt）；
      - 出现任何 _HOW_TO 标记（怎么/哪些/技巧/吗…）就直接判否——那是在
        请教方法，不是在要那张图的原文；
      - 否则要么出现 _VERBS 线索，要么是**很短的祈使句**（<= 8 字，
        如用户原话「提取提示词」5 字）。

    这样「提示词怎么写比较好」「画图提示词的技巧都有哪些」不会误触，
    而「提取提示词」「这张的词条发我」会命中。
    """
    s = (text or "").strip().lower()
    if not s:
        return False
    if not any(k in s for k in _KEYWORDS):
        return False
    if any(w in s for w in _HOW_TO):
        return False
    if any(v in s for v in _VERBS):
        return True
    return len(s) <= 8


def _render_full(row):
    """把账本一行渲染成一段可直接发的原文（不经过模型改写）。

    与 recall_image._render 保持同口径，但这里**是最终发出的文本**，
    所以标题更明确一点，让对方一眼看出这是提示词原文。
    """
    import time as _t
    prompt = (row.get("prompt") or "").strip()
    lines = []
    lines.append("🎨 这张图的提示词（原文，未经改写）：")
    lines.append("")
    lines.append(prompt if prompt else "（这张当初没记下提示词）")

    bits = []
    if row.get("skill"):
        bits.append("渠道 " + str(row["skill"]))
    if row.get("seed") is not None and row.get("seed") != "":
        try:
            bits.append("seed %d" % int(row["seed"]))
        except (TypeError, ValueError):
            pass
    if row.get("ts"):
        bits.append(_t.strftime("%m-%d %H:%M", _t.localtime(row["ts"])))
    if bits:
        lines.append("")
        lines.append("（" + "，".join(bits) + "）")
    return "\n".join(lines)


def _newest_tag(target, target_id):
    """这条会话里**最近发出的一张图**的编号；没有则 None。

    用于「提取提示词」后面没跟编号的场景——用户多半指刚发的那张。
    从账本尾部倒着找：账本是追加写、按时间序，最后一个匹配项就是最近的。
    """
    try:
        from app import image_log
        import json as _json
        import os as _os
        last = None
        with image_log._lock:
            if not _os.path.exists(image_log.PATH):
                return None
            with open(image_log.PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = _json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if (str(row.get("target") or "") == str(target or "")
                            and str(row.get("target_id") or "")
                            == str(target_id or "")):
                        last = row.get("tag")
        return last
    except Exception:
        log.exception("找最近一张图失败 target=%s/%s", target, target_id)
        return None


def build_reply(agent_id, target, target_id, text):
    """生成「提取提示词」的直答文本。返回 (reply, ok)。

    ok=False 表示没找到可提取的图/提示词，reply 仍是一句可发的兜底话。

    全程兜底：任何一步炸了（账本损坏、正则炸、查表炸）都退回一句兜底话，
    **绝不往上抛**——这是插在调模型之前的一条捷径，它挂掉不能把整轮对话带崩。
    """
    from app import image_log

    try:
        tags = image_log.find_tags(text)[:5]
        picked = []
        for t in tags:
            row = image_log.lookup(t)
            if row is not None:
                picked.append(row)

        # ⚠️ 只在**正文里根本没有编号**时才退到「最近那张」。
        #    给了编号却查不到时**绝不能**兜底 —— 那会把另一张图的提示词
        #    当成他要的那张发过去，等于替用户认错了图（这正是他明确禁止的
        #    「编」）。宁可老实说「查不到」。
        if not picked and not tags:
            t = _newest_tag(target, target_id)
            if t:
                row = image_log.lookup(t)
                if row is not None:
                    picked.append(row)
    except Exception:
        log.exception("提取提示词查账本失败 text=%r", (text or "")[:60])
        return ("查提示词的时候账本读炸了，这次没取出来。"
                "过一会儿再发一次「提取提示词」试试。"), False

    if not picked:
        if tags:
            return ("这个编号在账本里查不到（%s）：可能是很早以前的图"
                    "（编号机制是后来才加的），或者那次没写进账本。"
                    "老实说查不到，不编。" % "、".join(tags)), False
        return ("没找到要提取的图。你**引用**那张图、或者在消息里带上它的编号"
                "（形如 HT-20261001-081132-772，跟图片在同一条消息里），"
                "再发一次「提取提示词」就行。"), False

    return "\n\n".join(_render_full(r) for r in picked), True
