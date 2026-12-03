"""出图前的「AI 补正」：把成品 tag 串丢给 LLM 做一次体检，再交 ComfyUI。

为什么加这一层（2026-12-02 用户拍板）：
    抽卡实测出现了**身体错位**——手从背后长出来、两条腿接在一条腿上、
    「背上背包」和「手里拎着包」同时成立、机位自相矛盾。这类问题不是模型
    画不好，是**提示词本身就自相矛盾**，模型只能瞎猜。补正就是出图前先把
    这些矛盾改掉。

设计边界（照用户要求收窄，别让它变成二次创作）：
    只改「可数、可判对错」的东西：人数、肢体数量与朝向、物件归属、
    机位/景别冲突、不可实现的姿势。**不加画质词、不加画师名、不添人物、
    不改画风、不翻译**。改完长度不许超过原串的 1.4 倍（防它絮叨）。

失败一律放行原串（fail-open）：上游挂了、返回中文、返回解释、超时，
都当没补正处理——补正是保险，不是闸门。
"""
import logging
import os
import re

log = logging.getLogger("prompt_fix")

# 开关：默认开。想临时关掉在 .env 里写 PROMPT_FIX=0，不用改代码。
DEFAULT_MAX_GROW = 1.4          # 补正后长度上限 = 原串 × 这个系数
MAX_TOKENS = 500
TIMEOUT = 25

_SYSTEM = """你是文生图提示词的校对员。用户会给你一条逗号分隔的英文提示词（tag 串），你要找出其中**自相矛盾、不可实现、或者会让模型画出多余肢体**的地方，改掉它们，然后原样交回一条改好的 tag 串。

只允许改这五类：
1. 人体数量与肢体：明确几个角色、每个角色几只手几时脚、手在哪、朝哪。消除"多出一只手""手从背后长出""两条腿接成一条"这类歧义。
2. 冲突动作：同时出现"背对镜头"和"直视镜头"、"手插口袋"和"双手举起"等，保留语义更清楚的一方。
3. 物件归属：背包、手机、伞、餐盘是谁拿的、拿在哪只手上。没有归属的一律写清。
4. 机位/景别冲突："全身"和"脸部特写"同时出现时只留一个；"广角全景"和"浅景深特写"同理。
5. 不可实现的姿势：写成人体关节能做到的姿势。

禁止：
- 不加画质词、不加分辨率词、不加画师名、不添新的人物或道具；
- 不改画风、光线、色调、氛围的描述；
- 不翻译成中文，不解释，不输出任何前后缀说明。

输出只有一行：改好的英文 tag 串，逗号分隔。长度不超过原来的 1.4 倍。如果原串没有矛盾，原样返回。"""


def enabled():
    return os.environ.get("PROMPT_FIX", "1").strip() != "0"


_CN = re.compile(r"[\u4e00-\u9fff]")


def _clean(out, src):
    """把模型的回答洗干净。→ (改好的串, 拒收原因)。"""
    out = (out or "").strip()
    if not out:
        return "", "空回复"
    # 模型爱加代码块/引号/前缀，先剥外壳
    out = out.strip("`").strip()
    out = re.sub(r"^```[a-zA-Z]*", "", out).strip("`").strip()
    if "\n" in out:                      # 多行 = 大概率在解释，只取最长的一行
        lines = [x.strip() for x in out.splitlines() if x.strip()]
        out = max(lines, key=len) if lines else ""
    out = out.strip('"').strip("“”").strip()
    if not out:
        return "", "空回复"
    if _CN.search(out):
        return "", "回了中文"
    if re.match(r"^(here|sure|certainly|the corrected|okay)", out, re.I):
        return "", "回了说明"
    if len(out) > max(80, int(len(src) * DEFAULT_MAX_GROW)):
        return "", "太长（%d 字）" % len(out)
    # 丢了一半以上 = 大概率把内容删没了（实测模型偶尔只回一个 "1girl"）
    if len(out) < max(6, int(len(src) * 0.5)):
        return "", "太短（丢了内容）"
    return out, ""


def refine(prompt, skill="", text="", timeout=TIMEOUT):
    """补正一条英文提示词。任何异常都原样返回。"""
    src = (prompt or "").strip()
    if not src or not enabled():
        return src
    try:
        from app.integrations import llm
        from app.core import usage
        msgs = [{"role": "system", "content": _SYSTEM},
                {"role": "user", "content": src}]
        with usage.feature("prompt_fix"):
            raw = llm.call_llm(msgs, max_tokens=MAX_TOKENS,
                               temperature=0.3, timeout=timeout)
        good, why = _clean(raw, src)
        if not good:
            log.info("[补正] 拒收（%s），按原串出图：%r", why, src[:60])
            return src
        if good == src:
            return src
        log.info("[补正] 采纳（%s）：%r → %r", skill or "-", src[:80], good[:80])
        return good
    except Exception:
        log.warning("[补正] 上游失败，按原串出图", exc_info=True)
        return src
