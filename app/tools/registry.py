"""
工具注册表
所有工具在这里注册（普通工具 + RAG 工具），Agent 通过 execute_tool 统一调用。

目录结构：
  app/tools/normal/  普通工具（时间、搜索、文件、生图、Skill 管理、文档）
  app/tools/rag/     RAG 向量知识库工具（检索、入库、切块）
  app/rag/           RAG 引擎层（向量存储、embedding、daemon，非 Agent 工具）
"""

import logging

log = logging.getLogger(__name__)

TOOLS = []


def register_tool(name, description, function, parameters,
                  description_overrides=None, hidden_params=None):
    """注册一个工具。

    description_overrides / hidden_params 是可选的按 agent 定制：
    {agent_id: 描述} / {agent_id: [要藏起来的参数名]}。agent_prompt
    构建 prompt 时按调用方 agent 挑着用（如 QQ 机器人不显示角色底模）。
    """
    entry = {
        "name": name,
        "description": description,
        "function": function,
        "parameters": parameters,
    }
    if description_overrides:
        entry["description_overrides"] = description_overrides
    if hidden_params:
        entry["hidden_params"] = hidden_params
    TOOLS.append(entry)


def _drop_undeclared(tool, args):
    """丢掉 schema 里没声明的参数。

    LLM 会按「别的工具的习惯」乱塞参数。2026-10-25 实测：模型调
    generate_image 时塞了 negative_prompt / width / height / steps /
    cfg_scale / sampler —— 那是 SD WebUI 的 API，本工具只有
    prompt / skill / lora / source_image / seed。**kwargs 原样透传会抛
    TypeError，被下面那句 except 兜成「工具执行失败」，整个功能直接挂掉，
    用户看到的是「画不出来」，而不是「参数多了」。

    多传参数是模型的常态（尤其中小模型），不该让它把功能搞坏。丢键 +
    记一条日志：功能照常，日志里能看到模型在按什么习惯乱猜。
    """
    props = (tool.get("parameters") or {}).get("properties") or {}
    if not props:
        return args
    extra = [k for k in args if k not in props]
    if extra:
        log.warning("[tool] %s 收到未声明的参数，已丢弃：%s", tool["name"], extra)
        return {k: v for k, v in args.items() if k in props}
    return args


def _missing_required(tool, args):
    """schema 里标了 required 但这次没给的参数名。

    实测（2026-10-25）：模型连着发了 6 次 `search_tags`，`arguments` 全是
    `{}`，拿到的是 `search_tags() missing 1 required positional argument:
    'query'` —— 一句 Python 报错。模型看不懂这个，只会继续瞎试。

    缺参数是「模型的输出格式没填全」，不是工具坏了。要回一句它看得懂的：
    缺哪个、长什么样、补上再调。
    """
    req = (tool.get("parameters") or {}).get("required") or []
    return [k for k in req if k not in args or args[k] in (None, "")]


def execute_tool(name, args):
    """执行工具，返回结果字符串"""
    for tool in TOOLS:
        if tool["name"] == name:
            missing = _missing_required(tool, args)
            if missing:
                props = (tool.get("parameters") or {}).get("properties") or {}
                tips = []
                for k in missing:
                    desc = (props.get(k) or {}).get("description") or ""
                    # 描述可能很长（generate_image.prompt 有几百字），全塞进回执
                    # 会把上下文顶爆，也没人看得完。只留开头点明「是什么」。
                    if len(desc) > 40:
                        desc = desc[:40] + "…"
                    tips.append("%s（%s）" % (k, desc) if desc else k)
                log.warning("[tool] %s 缺必填参数：%s", name, missing)
                return ("参数不全：%s 必须给 %s，这次没有。"
                        "按上面的写法补上再调一次；**每次调用只填一组参数**，"
                        "要查多个值就分多次调用。"
                        % (name, "、".join(tips)))
            try:
                return tool["function"](**_drop_undeclared(tool, args))
            except Exception as e:
                return "工具执行失败: " + str(e)
    return "未知工具: " + name


# ─── 普通工具 ─────────────────────────────────────────
from app.tools.normal.get_time import tool as _get_time_tool
register_tool(**_get_time_tool)

from app.tools.normal.web_search import tool as _web_search_tool
register_tool(**_web_search_tool)

from app.tools.normal.load_skill import tool as _load_skill_tool
register_tool(**_load_skill_tool)

# 标签检索工具：只有装了 anima-tags 这个 skill 才注册（它要读 skill 目录下的
# data/tags.tsv）。没装的机器上注册了也是空转，干脆不暴露给模型。
from app.config import SKILLS_DIR as _SKILLS_DIR
import os as _os
if _os.path.isdir(_os.path.join(_SKILLS_DIR, "anima-tags")):
    from app.tools.normal.search_tags import tool as _search_tags_tool
    register_tool(**_search_tags_tool)

# 生图工具可选：没有 ComfyUI 的机器用 ENABLE_IMAGE_GEN=false 关掉
from app.config import ENABLE_IMAGE_GEN
if ENABLE_IMAGE_GEN:
    from app.tools.normal.generate_image import tool as _generate_image_tool
    register_tool(**_generate_image_tool)
    # 按编号查回「那张图当初用的什么提示词」：靠的是发图时贴在消息上的编号
    from app.tools.normal.recall_image import tool as _recall_image_tool
    register_tool(**_recall_image_tool)
    from app.tools.normal.comfy_workflow import tool as _cw_info, tool_update as _cw_update
    register_tool(**_cw_info)
    register_tool(**_cw_update)

# QQ 主动推送工具：只有开了 QQ 接入才注册。没配 QQ 的机器不该让模型看见
# 一个必然失败的工具（与 ENABLE_IMAGE_GEN 同一取舍）
from app.config import QQ_ENABLE
if QQ_ENABLE:
    from app.tools.normal.send_qq_message import tool as _send_qq_tool
    register_tool(**_send_qq_tool)

    # 表情包三件套：只在 QQ 接入时注册（表情包库目录、最近图片缓冲都是 QQ 侧
    # 的东西，别的入口注册了也是空转）。2026-10-08 随「回退大砍一刀」加回——
    # 实现一直在（app/tools/normal/{send,delete,collect}_sticker.py），
    # 只是当初瘦身时把注册和工具白名单一起摘了。
    from app.tools.normal.send_sticker import tool as _send_sticker_tool
    register_tool(**_send_sticker_tool)
    from app.tools.normal.delete_sticker import tool as _delete_sticker_tool
    register_tool(**_delete_sticker_tool)
    from app.tools.normal.collect_sticker import tool as _collect_sticker_tool
    register_tool(**_collect_sticker_tool)

    # QQ 私聊「文生图预设」向量库：仅 QQ 会话可用（群聊/网页端由工具内部拒绝）
    from app.tools.rag.preset_tools import (
        TOOL_SCHEMA as _PRESET_SCHEMA,
        preset_save as _preset_save_fn,
        preset_search as _preset_search_fn,
        preset_list as _preset_list_fn,
        preset_delete as _preset_delete_fn,
    )
    for _pname, _pfn in (
        ("preset_save", _preset_save_fn),
        ("preset_search", _preset_search_fn),
        ("preset_list", _preset_list_fn),
        ("preset_delete", _preset_delete_fn),
    ):
        register_tool(
            name=_pname,
            description=_PRESET_SCHEMA[_pname]["function"]["description"],
            function=_pfn,
            parameters=_PRESET_SCHEMA[_pname]["function"]["parameters"],
        )

    # QQ 私聊「通用长期记忆」向量库：按 QQ 号隔离，自动打标签，仅 QQ 私聊可用
    from app.tools.rag.memory_tools import (
        TOOL_SCHEMA as _MEMORY_SCHEMA,
        memory_save as _memory_save_fn,
        memory_search as _memory_search_fn,
        memory_list as _memory_list_fn,
        memory_delete as _memory_delete_fn,
    )
    for _mname, _mfn in (
        ("memory_save", _memory_save_fn),
        ("memory_search", _memory_search_fn),
        ("memory_list", _memory_list_fn),
        ("memory_delete", _memory_delete_fn),
    ):
        register_tool(
            name=_mname,
            description=_MEMORY_SCHEMA[_mname]["function"]["description"],
            function=_mfn,
            parameters=_MEMORY_SCHEMA[_mname]["function"]["parameters"],
        )

from app.tools.normal.list_skills import tool as _list_skills_tool
register_tool(**_list_skills_tool)

from app.tools.normal.list_files import tool as _list_files_tool
register_tool(**_list_files_tool)

from app.tools.normal.read_file import tool as _read_file_tool
register_tool(**_read_file_tool)

from app.tools.normal.write_file import tool as _write_file_tool
register_tool(**_write_file_tool)

from app.tools.normal.delete_file import tool as _delete_file_tool
register_tool(**_delete_file_tool)

from app.tools.normal.documents import (
    tool_list as _doc_list_tool,
    tool_info as _doc_info_tool,
    tool_read as _doc_read_tool,
    tool_search as _doc_search_tool,
)
register_tool(**_doc_list_tool)
register_tool(**_doc_info_tool)
register_tool(**_doc_read_tool)
register_tool(**_doc_search_tool)

# ─── RAG 知识库工具 ───────────────────────────────────
from app.tools.rag.kb_tools import (
    TOOL_SCHEMA as _KB_SCHEMA,
    search_kb as _search_kb_fn,
    ingest_kb as _ingest_kb_fn,
    list_kb as _list_kb_fn,
    delete_kb as _delete_kb_fn,
    delete_entries as _delete_entries_fn,
    chunk_document as _chunk_doc_fn,
)

# search_kb
register_tool(
    name="search_kb",
    description=_KB_SCHEMA["search_kb"]["function"]["description"],
    function=_search_kb_fn,
    parameters=_KB_SCHEMA["search_kb"]["function"]["parameters"],
)

# ingest_kb
register_tool(
    name="ingest_kb",
    description=_KB_SCHEMA["ingest_kb"]["function"]["description"],
    function=_ingest_kb_fn,
    parameters=_KB_SCHEMA["ingest_kb"]["function"]["parameters"],
)

# list_kb
register_tool(
    name="list_kb",
    description=_KB_SCHEMA["list_kb"]["function"]["description"],
    function=_list_kb_fn,
    parameters=_KB_SCHEMA["list_kb"]["function"].get("parameters", {"type": "object", "properties": {}}),
)

# delete_kb
register_tool(
    name="delete_kb",
    description=_KB_SCHEMA["delete_kb"]["function"]["description"],
    function=_delete_kb_fn,
    parameters=_KB_SCHEMA["delete_kb"]["function"]["parameters"],
)

# delete_entries
register_tool(
    name="delete_entries",
    description=_KB_SCHEMA["delete_entries"]["function"]["description"],
    function=_delete_entries_fn,
    parameters=_KB_SCHEMA["delete_entries"]["function"]["parameters"],
)

# chunk_document
register_tool(
    name="chunk_document",
    description=_KB_SCHEMA["chunk_document"]["function"]["description"],
    function=_chunk_doc_fn,
    parameters=_KB_SCHEMA["chunk_document"]["function"]["parameters"],
)