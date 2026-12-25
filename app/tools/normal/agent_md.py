# -*- coding: utf-8 -*-
"""QQ 私聊 Agent 的用户专属纠错记录 Agent.md。

按 QQ 号隔离：state/agent_md/private_<QQ>.md。
只允许私聊会话调用；QQ 号从 qq_api.current_context() 取，绝不接受模型传入。
内容由 Agent 在用户确认结论后自行写入，最多 3000 字；超限拒绝，必须精简合并。
"""

import os

from app.config import BASE_DIR
from app.features.qq.api import current_context

MAX_CHARS = 3000


def _caller_qq():
    """返回当前私聊 QQ 号；非私聊 / 非 QQ 会话返回 (None, 拒绝原因)。"""
    target, target_id = current_context()
    if target != "private" or not target_id:
        return None, "Agent.md 仅限 QQ 私聊使用（群聊和网页端不支持）。"
    qq = str(target_id)
    if not qq.isdigit():
        return None, "当前私聊 QQ 号无效，无法访问 Agent.md。"
    return qq, None


def _md_path(qq):
    return os.path.join(str(BASE_DIR), "state", "agent_md",
                        "private_%s.md" % str(qq))


def load_for_qq(qq):
    """给 qq_bot 注入用：返回某个 QQ 的 Agent.md 原文；没有/无效返回空串。"""
    qq = str(qq or "")
    if not qq.isdigit():
        return ""
    path = _md_path(qq)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read(MAX_CHARS).strip()
    except FileNotFoundError:
        return ""
    except Exception:
        return ""


def agent_md_read():
    """读取当前私聊用户专属的 Agent.md 原文。"""
    qq, err = _caller_qq()
    if err:
        return err
    text = load_for_qq(qq)
    if not text:
        return "当前用户的 Agent.md 还是空的，还没有记录规则。"
    return text


def agent_md_update(content):
    """用精简后的完整 Markdown 更新当前私聊用户的 Agent.md（最多 3000 字）。"""
    qq, err = _caller_qq()
    if err:
        return err
    content = str(content or "").strip()
    if not content:
        return "错误：Agent.md 内容不能为空。"
    if len(content) > MAX_CHARS:
        return ("错误：Agent.md 最多 %d 字，当前 %d 字。"
                "请合并同主题、删掉重复和过时规则后再写入。"
                % (MAX_CHARS, len(content)))
    path = _md_path(qq)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content + "\n")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        return "写入失败: " + str(e)
    return "已更新当前用户的 Agent.md（%d/%d 字）。" % (len(content), MAX_CHARS)


tool_read = {
    "name": "agent_md_read",
    "description": (
        "读取当前私聊用户专属的 Agent.md 原文。"
        "用户问“Agent.md 里写了什么 / 你记住了什么 / 你记了哪些规则”时调用；"
        "把返回的原文展示给用户，不要只凭印象总结。仅限 QQ 私聊。"
    ),
    "function": agent_md_read,
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

tool_update = {
    "name": "agent_md_update",
    "description": (
        "用精简后的完整 Markdown 更新当前私聊用户的 Agent.md，最多 3000 字。"
        "只记录用户确认过的生图规则，每条写清“应该怎么写；不要怎么写”；"
        "写入前合并同主题、删掉重复和过时条目，保留仍有效的旧规则。"
        "超过 3000 字会被拒绝，必须继续精简合并。仅限 QQ 私聊。"
    ),
    "function": agent_md_update,
    "parameters": {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "更新后的 Agent.md 完整 Markdown 内容（不超过 3000 字）",
            }
        },
        "required": ["content"],
    },
}