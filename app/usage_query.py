"""「我用了多少 token」这一类问题的**关键词直答**（绕过 AI，直接回）。

背景（2026-10-05 用户报）：用户问「我现在消耗了多少 token / 我的 token 用量」，
模型有时会乱答（把生图额度、渠道额度、命中率混在一起编），甚至答非所问。
用户提议：命中「token / 消耗 / 用量」这类关键词时，**不走大模型**，直接由
本模块算好一段固定文案回过去。这样：
  - 省一次模型调用（这类问题每天可能问很多遍）；
  - 数字**一定准**（直接读账本，不经模型转述）。

回什么（用户明确要求）：
  1. 今天的 token 总消耗（总 / 命中 / 未命中 / 输出 / 命中率）——来自 usage.py；
  2. 配置的私有渠道**各自的剩余额度**（「私人余额还剩多少」）——来自
     app.channel_quota 按 (平台, 模型, key 尾) 累计的账。

**只在私聊生效**：群聊是多人共用的线，归不到某个人头上，命中关键词也不直答
（避免在群里刷一堆没人要的账单）。
"""

import logging
import re

log = logging.getLogger("usage_query")

# 命中即直答的关键词。都跟「token 用量」强相关，且不容易误伤日常闲聊：
#   - token / token 用量：英文词，平时不会出现在普通句子里；
#   - 消耗 / 用量 / 用了多少 / 还剩多少：偏账务，光「用了多少」可能问别的，
#     所以要求同时出现 token 或「额度/余额」才算命中（见 looks_like_usage_query）。
_KEYWORDS = ("token", "词元", "额度", "余额")

# 「问用量」的动词/疑问线索词
_ASK = ("多少", "消耗", "用量", "用掉", "花了", "还剩", "剩余", "查", "几万", "几百万")


def looks_like_usage_query(text):
    """这句是不是在问「token 用量 / 私人余额」。

    判定偏保守（宁可漏、不可误伤闲聊）：
      - 必须出现 _KEYWORDS 里的词（token / 额度 / 余额 / 词元）；
      - 且必须出现 _ASK 里的疑问线索，或者句子很短（<= 12 字，如「查token」）。
    这样「今天天气token」不会误触，而「我 token 还剩多少」「消耗了多少额度」
    这类会命中。
    """
    s = (text or "").strip().lower()
    if not s:
        return False
    if not any(k in s for k in _KEYWORDS):
        return False
    if any(a in s for a in _ASK):
        return True
    # 短句（纯查询式）："查token" "token余额" 这种
    return len(s) <= 12


def _fmt_wan(tokens):
    """token 数转「万」文本（一位小数），如 6330000 → '633.0 万'。"""
    try:
        n = int(tokens or 0)
    except (TypeError, ValueError):
        n = 0
    return "%.1f 万" % (n / 10000.0)


def build_reply(agent_id, target_id, date=None):
    """给某个私聊用户生成用量答复文本。返回 (text, ok)。

    ok=False 表示连「今日用量」都没查到（没聊过 / 统计异常），此时 text 也
    给一句兜底话，调用方仍可直接发出去。
    """
    qq = str(target_id or "")
    parts = []

    # ── 今日对话 token（usage.py，按 private_<QQ> 分组） ──
    today_ok = False
    try:
        from app import usage as usage_stats
        t = usage_stats.user_totals(qq, date)
        if t.get("calls"):
            today_ok = True
            day_label = ("今天" if not date
                         else ("%s 那天" % date))
            parts.append(
                "📅 %s你和小小怪聊天共用了 **%s** token：\n"
                "　· 总消耗 %s（命中 %s / 未命中 %s / 输出 %s）\n"
                "　· 前缀缓存命中率 %.1f%%"
                % (day_label, _fmt_wan(t["total"]),
                   t["total"], t["hit"], t["miss"], t["output"],
                   t["hit_rate"] * 100))
    except Exception:
        log.exception("读今日用量失败 qq=%s", qq)

    # ── 私有渠道余额（channel_quota + 渠道配置） ──
    chan_lines = []
    try:
        from app import agents as agent_store
        chain = agent_store.user_llm_channel(agent_id, qq)
        from app.config import USER_CHANNEL_PRESETS
        for c in chain:
            if not isinstance(c, dict):
                continue
            pf = str(c.get("platform") or "")
            label = (USER_CHANNEL_PRESETS.get(pf) or {}).get("label") or pf or "?"
            model = str(c.get("model") or "")
            summ = agent_store.user_channel_summary(c)
            limit_wan = summ.get("token_limit_wan") or 0
            used_wan = summ.get("used_wan") or 0
            if limit_wan:
                remain_wan = summ.get("remaining_wan")
                if remain_wan is None:
                    remain_wan = max(0, limit_wan - used_wan)
                chan_lines.append(
                    "　· %s（%s）：已用 %d 万 / 上限 %d 万，**还剩 %d 万**"
                    % (label, model or "?", used_wan, limit_wan, remain_wan))
            else:
                chan_lines.append(
                    "　· %s（%s）：已用 %d 万（未设上限）"
                    % (label, model or "?", used_wan))
    except Exception:
        log.exception("读私有渠道余额失败 qq=%s", qq)

    if chan_lines:
        parts.append("🔑 你配置的私人渠道余额：\n" + "\n".join(chan_lines))
    else:
        parts.append("🔑 你还没配置私人渠道（这轮走的是公共渠道，不扣你的额度）。")

    if not today_ok and not chan_lines:
        # 两边都空：至少给一句人话，别让用户等一个空回复
        return ("你今天还没有产生对话 token 消耗哦"
                "（今天还没找我聊过，或统计刚重置）。"), False

    return "\n\n".join(parts), today_ok or bool(chan_lines)
