"""扮演链路的 LLM 出口：注入回复预算，再交给统一网关。

链头由管理页「全局文本模型调度」决定（2026-12-02）；玩家自己选过模型的，
由调用方通过 `pick` 覆盖。
"""

from app.integrations import llm

# 回复 token 上限：防止服务端默认值把话砍在半句上。32768 是上限不是配额。
REPLY_MAX_TOKENS = 32768


def call(messages, pick, **kw):
    """用角色扮演专用模型调用；`pick` 是本轮选中的 provider/model。"""
    kw.setdefault("max_tokens", REPLY_MAX_TOKENS)
    if pick.get("provider"):
        kw.setdefault("provider", pick["provider"])
    # 没 pick（玩家没自选）= 不传 provider/model，交给 candidates() 用全局文本槽。
    # 以前这里兜 PERSONA_PROVIDER，前台切官方、这边还在撞中转站。
    if pick.get("id"):
        kw.setdefault("model", pick["id"])
    return llm.call_llm(messages, **kw)
