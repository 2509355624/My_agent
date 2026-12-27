"""
Agent Loop
核心循环：LLM -> 工具调用 -> 执行 -> 结果塞回 -> 重复
"""

import hashlib
import json
import logging
import re
from app.cancel import is_cancelled
from app.llm import (call_llm_stream, candidates, current_stream_meta,
                     current_usage, get_effective_config)
from app import agents as agent_store
from app.memory import trim_history
from app.tools import execute_tool

log = logging.getLogger("agent")


# 统一工具块正则：容忍 "TOOL:" 前后/内部的空白，也容忍省略前缀的简写
#   [[TOOL:name]]   [[TOOL: name]]   [[TOOL:NAME]]   [[name]]
# 简写形式（无 TOOL: 前缀）只有在名字命中注册表时才被认作工具调用，
# 避免把正文里正常的 [[xxx]] 标记误判成工具。
#
# 开头的方括号也容忍被写成尖括号：实测（2026-09-29，233的粉丝群）模型偶发把
# `[[TOOL:x]]{...}[[/TOOL]]` 吐成 `<TOOL:x]]{...}[[/TOOL]]`，闭合那半是对的、
# 只有开头错。整块因为不匹配被当正文发到群里，群友直接看到工具源码。
# 带 TOOL: 前缀时尖括号照收；无前缀的简写仍要求命中注册表，所以
# 「<a]]」这类正文不会因为放宽开头就被误判成工具。
TOOL_TAG_RE = re.compile(r'(?:\[\[|<)\s*(?:(TOOL)\s*:\s*)?(\w+)\s*\]\]',
                         re.IGNORECASE)

# 模型偶尔还会把工具块套进别的框架的壳里（<tool_call>…</tool_call>）。
# 壳不是工具的一部分，剥块时一起吃掉，否则它会留在正文里被发出去。
# 同样的实测来源：233的粉丝群里 8 次畸形里全都带这个前缀。
_WRAPPER_OPEN_RE = re.compile(r'<\s*tool_calls?\s*>\s*$', re.IGNORECASE)
_WRAPPER_CLOSE_RE = re.compile(r'^\s*<\s*/\s*tool_calls?\s*>', re.IGNORECASE)

# ── Anthropic 式 XML 工具调用（2026-09-29 补）────────────────────
# 走 Anthropic 兼容端点的模型（mimo / doubao）会把工具调用吐成**自己的原生
# 格式**，而不是本项目的 `[[TOOL:name]]{json}[[/TOOL]]`：
#
#     <tool_call><function=generate_image><parameter=prompt>…</parameter>
#     <parameter=skill>anima</parameter></function></tool_call>
#
# 通篇没有 `]]`，TOOL_TAG_RE 一个字符都匹配不上 —— 于是**工具根本没执行、
# 整段 XML 连着提示词被当正文原样发进聊天**。
#
# 实测（09-29，233的粉丝群 1103174141 + 清酒瓶子的私聊 546587874）：日志里
# 84 条「发送 -> …<tool_call>」，其中 83 条出自 mimo-v2.6-flash，而且**每一条
# 所在的那一轮 `工具=-`**。用户连问三次「检查工具调用格式是否正确」，模型还给了
# 一套错的解释（「格式没问题」「是被内容审核拦了」）——所以它不只是不出图，
# 还在拿假原因骗人。
#
# 同时收两种写法：模型实际吐的 `<function=NAME>`，和 Anthropic 文档里的
# `<invoke name="NAME">`；参数同理收 `<parameter=KEY>` 与 `<parameter name="KEY">`。
# 值那里允许残留一个引号（实测出现过 `<parameter=nums">50</parameter>`）。
_XML_FUNC_RE = re.compile(
    r'<\s*(?:function\s*=\s*["\']?|invoke\s+name\s*=\s*["\'])\s*(\w+)',
    re.IGNORECASE)
_XML_FUNC_END_RE = re.compile(r'<\s*/\s*(?:function|invoke)\s*>', re.IGNORECASE)
_XML_PARAM_RE = re.compile(
    r'<\s*parameter\s*(?:=\s*["\']?|name\s*=\s*["\'])\s*(\w+)\s*["\']?\s*>'
    r'(.*?)<\s*/\s*parameter\s*>',
    re.DOTALL | re.IGNORECASE)


# 竖线允许 1~2 个：DeepSeek 正常吐双竖线 `｜｜`，实测也出现过单竖线版本
# （2026-12-22，private_3972249400：4709 字单竖线 DSML 因不匹配被当正文发给用户）。
_DSML_TAG_RE = re.compile(r"<(/)?[｜|]{1,2}\s*DSML\s*[｜|]{1,2}\s*([^>]*)>", re.IGNORECASE)


def _normalize_dsml(text):
    """把 DeepSeek 的 DSML 文本工具调用归一成标准 XML。

    DeepSeek 系模型有时不走我们的 `[[TOOL:name]]` 文本协议，而是吐出它训练时
    见过的 DSML：`<｜｜DSML｜｜ invoke name="generate_image">`（`｜` 是全角
    竖线 U+FF5C）。不归一的话 parse_tool_calls 完全看不见这些调用——
    2026-10-25 探针实测：模型明明输出了完整的一次生图调用，却被当成正文丢掉，
    用户看到满屏乱码标签，还以为它"没调工具"。

    归一目标就是下面那套正则本来就能认的形态：
      `<｜｜DSML｜｜ calls>`                     → `<tool_call>`
      `<｜｜DSML｜｜ invoke name="x">`            → `<invoke name="x">`
      `<｜｜DSML｜｜ parameter name="k" string="true">` → `<parameter name="k">`
      `</｜｜DSML｜｜ invoke>`                    → `</invoke>`

    `string="true"` 这个属性必须摘掉：_XML_PARAM_RE 认的是
    `<parameter name="k">`，多一个属性就匹配不上，参数会整段丢失。
    """
    if not text or "DSML" not in text:
        return text

    def _sub(m):
        is_close = bool(m.group(1))
        inner = m.group(2).strip()
        if is_close:
            # </｜｜DSML｜｜ calls> 要变 </tool_call>，其余按标签名闭合
            return ("</tool_call>" if inner.lower() == "calls"
                    else "</" + inner + ">")
        if inner.lower() == "calls":
            return "<tool_call>"
        inner = re.sub(r'\s+string\s*=\s*"[^"]*"', "", inner)
        return "<" + inner + ">"

    return _DSML_TAG_RE.sub(_sub, text)


def _tags_gate_on(agent_id):
    """生图前是否强制「先查库」。

    两个条件都满足才开：这个 agent 能画图、也能查库。只能画不能查的
    （比如别的入口配了生图没配 search_tags）开了门就永远放不出去。

    抽成函数是为了让「去重」「白名单」这些与查库无关的测试能单独 patch 掉它
    ——它们本来就在假设「生图调用会直接执行」，不该被这条新规矩连坐。
    """
    return (agent_store.allows_tool(agent_id, "generate_image")
            and agent_store.allows_tool(agent_id, "search_tags"))


def _known_tool_names():
    """已注册工具名集合（懒加载，避免循环导入）"""
    global _TOOL_NAMES
    if _TOOL_NAMES is None:
        try:
            from app.tools.registry import TOOLS
            _TOOL_NAMES = {t["name"] for t in TOOLS}
        except Exception:
            _TOOL_NAMES = set()
    return _TOOL_NAMES


_TOOL_NAMES = None


def _iter_tool_tags(text):
    """产出 (match, name)，已过滤掉不合法的简写、并归一化大小写"""
    known = _known_tool_names()
    lower_map = {n.lower(): n for n in known}
    for m in TOOL_TAG_RE.finditer(text or ""):
        has_prefix = m.group(1) is not None
        name = m.group(2)
        # 关闭标签 [[/TOOL]] 已被 \w+ 排除（'/' 不是 \w）
        if name in known:
            yield m, name
            continue
        if name.lower() in lower_map:
            # 大小写不一致（如 [[TOOL:LIST_SKILLS]]）→ 归一到注册表名
            yield m, lower_map[name.lower()]
            continue
        # 名字没命中注册表：带 TOOL: 前缀的保留（让执行层报"工具不存在"），
        # 无前缀的当作正文标记忽略，避免误伤
        if has_prefix:
            yield m, name


def _iter_xml_tool_calls(text):
    """产出 (start, end, name, args)：Anthropic 式 XML 工具调用的位置与内容。

    start/end 是**整块**（含外层 <tool_call> 壳）在 text 里的下标，供剥块用；
    name 同样过一遍注册表归一（大小写不一致时归一到注册表名，和 _iter_tool_tags
    保持同一套规矩）。
    """
    low = (text or "").lower()
    if "<function" not in low and "<invoke" not in low:
        return
    known = _known_tool_names()
    lower_map = {n.lower(): n for n in known}
    for m in _XML_FUNC_RE.finditer(text):
        raw = m.group(1)
        name = raw if raw in known else lower_map.get(raw.lower(), raw)
        # 函数体：到 </function> / </invoke>，或下一个函数标签，或文末
        body_end = len(text)
        end_tag = _XML_FUNC_END_RE.search(text, m.end())
        nxt = _XML_FUNC_RE.search(text, m.end())
        if end_tag:
            body_end = end_tag.start()
        if nxt and nxt.start() < body_end:
            body_end = nxt.start()
        args = {}
        for pm in _XML_PARAM_RE.finditer(text, m.end(), body_end):
            args[pm.group(1)] = pm.group(2).strip()
        # 整块范围：往前吃掉紧贴的 <tool_call> 壳，往后吃掉 </function></tool_call>
        start = m.start()
        open_m = _WRAPPER_OPEN_RE.search(text[:start])
        if open_m:
            start = open_m.start()
        end = body_end
        if end < len(text):
            end_m = _XML_FUNC_END_RE.match(text, end)
            if end_m:
                end = end_m.end()
        close_m = _WRAPPER_CLOSE_RE.match(text[end:])
        if close_m:
            end += close_m.end()
        yield start, end, name, args


# `<tool_call>` 里写 `name: x` + `arguments: {json}`，或干脆一坨 JSON。
# 2026-10-25 一天内实测到**四种**写法（前两种是 [[TOOL:]] 和 <function=...>）：
#   <tool_call>
#   name: nai
#   arguments: { "prompt": "...", "steps": 28 }
#   </tool_call>
#
#   <tool_call>
#   {"name": "mcp__tools__nai_generate", "arguments": {...}}
#   </tool_call>
#
#   <tool_call>{"name": "search_tags", "arguments": {"query": "银发"}}
#   <tool_call>{"name": "search_tags", "arguments": {"query": "蓝眼"}}
#   ↑ 只开不闭，连着写六个。所以**不能按成对标签切**，得按开头标签切。
#
# 不认这些，整块留在正文里发给用户——看起来像「模型没调工具」。
_NAMEARGS_OPEN_RE = re.compile(r"<\s*tool_calls?\s*>", re.IGNORECASE)
_NAMEARGS_CLOSE_RE = re.compile(r"<\s*/\s*tool_calls?\s*>", re.IGNORECASE)
# name 必须顶在行首：`<parameter name="prompt">` 里也有 name，行首锚定正好排除掉。
_NAMEARGS_NAME_RE = re.compile(r"^\s*name\s*[:=]\s*[\"']?([A-Za-z_]\w*)",
                               re.IGNORECASE | re.MULTILINE)
_NAMEARGS_ARGS_RE = re.compile(r"arguments?\s*[:=]\s*", re.IGNORECASE)


def _strip_mcp_prefix(name):
    """去掉模型给工具名加的 MCP 前缀。

    实测（2026-10-25）：模型写过 `mcp__tools__nai_generate`、
    `mcp__tools__generate_image` —— 它把工具当成 MCP server 暴露的了。
    不剥前缀，连 `generate_image` 都会因为「名字对不上」被白名单拦掉。
    """
    for pre in ("mcp__tools__", "mcp__"):
        if name.startswith(pre):
            return name[len(pre):]
    return name


def _braces_at(s):
    """从 s 开头（已 lstrip）取一个配平的 {…}，取不到返回 None。"""
    depth = 0
    for i, ch in enumerate(s):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[:i + 1]
    return None


def _iter_name_args_tool_calls(text):
    """产出 (start, end, name, args)：`<tool_call>` + 名字 + 参数 的各种写法。

    按**开头标签**切段，不依赖闭合标签（模型经常只开不闭）。段内依次试：
      1. 行首 `name: x` + `arguments: {json}`
      2. 纯 JSON `{"name": "x", "arguments": {...}}`
    都试不出来就跳过——`<tool_call><function=...>` 那种老格式会走这里，
    必须让它安静地跳过，不能误伤。
    """
    known = _known_tool_names()
    lower_map = {n.lower(): n for n in known}
    opens = list(_NAMEARGS_OPEN_RE.finditer(text or ""))
    for i, om in enumerate(opens):
        seg_end = opens[i + 1].start() if i + 1 < len(opens) else len(text)
        body = text[om.end():seg_end]
        close_m = _NAMEARGS_CLOSE_RE.search(body)
        if close_m:
            body = body[:close_m.start()]
            seg_end = om.end() + close_m.end()

        # ① 行首 name: / arguments:
        args_m = _NAMEARGS_ARGS_RE.search(body)
        head = body[:args_m.start()] if args_m else body
        nm = _NAMEARGS_NAME_RE.search(head)
        if nm:
            raw = _strip_mcp_prefix(nm.group(1))
            name = raw if raw in known else lower_map.get(raw.lower(), raw)
            args = {}
            if args_m:
                rest = body[args_m.end():].lstrip()
                if rest.startswith("{"):
                    got = _braces_at(rest)
                    if got:
                        try:
                            args = json.loads(got)
                        except json.JSONDecodeError:
                            args = {}
            yield om.start(), seg_end, name, args
            continue

        # ② 纯 JSON
        stripped = body.strip()
        obj = None
        if stripped.startswith("{"):
            got = _braces_at(stripped)
            if got:
                try:
                    obj = json.loads(got)
                except json.JSONDecodeError:
                    obj = None
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            raw = _strip_mcp_prefix(obj["name"])
            name = raw if raw in known else lower_map.get(raw.lower(), raw)
            a = obj.get("arguments")
            yield om.start(), seg_end, name, a if isinstance(a, dict) else {}


# ── 标准 tool_call XML：裸工具名开标签（2026-11-16 补）──────────────
# 模型按训练时的**标准 tool call 模板**输出时，开标签是裸工具名
# `<search_tags>`，而不是本项目私有的 `[[TOOL:search_tags]]`、也不是
# Anthropic 式 `<function=search_tags>`：
#
#   <tool_call><search_tags><parameter=limit>5</parameter>
#   <parameter=mode>en</parameter><parameter=query>nunnally</parameter>
#   </function></tool_call>
#
# 闭合标签还常混写（`</function></tool_call>`、`</search_tags>`、甚至残缺的
# `</search>`），因为模型把两套模板拼在一起吐了。这**不是模型没按格式来**，
# 是它用了行业通用格式、而老解析器三条路都走不通：
#   _iter_tool_tags 要 `]]`；_iter_xml_tool_calls 只认 `<function=`/`<invoke`；
#   _iter_name_args_tool_calls 只认 `name:` / 纯 JSON。
# 结果整块 XML 连着提示词被当正文发进聊天。2026-11-16 日志里 5 次
# 「发送 -> …<tool_call>」，所在轮次全是 `工具=-`（mimo-v2.6-flash）。
#
# 同一家族还有把项目私有 JSON 参数套进标准壳的写法，
# 如 `<tool_call><TOOL:web_search>{"query": "…"}[[/TOOL]]` —— `<TOOL:…>` 以
# `>` 而非 `]]` 收尾，TOOL_TAG_RE 同样匹配不上，一并在这里收。
_NAMED_OPEN_RE = re.compile(r'<\s*tool_calls?\s*>', re.IGNORECASE)
_NAMED_TAG_RE = re.compile(
    r'\s*<\s*(?:(TOOL)\s*:\s*)?([A-Za-z_]\w*)\s*>', re.IGNORECASE)
# 尾部一串闭合标签：模型会把它们乱组合，还有 </search> 这种残缺闭合。
# 只在紧邻参数区之后连续吃，遇到正文（中文/普通字符）自然停下。
_NAMED_CLOSE_RE = re.compile(
    r'\s*(?:'
    r'<\s*/\s*(?:function|invoke|tool_calls?)\s*>'
    r'|\[\[\s*/\s*TOOL\s*\]\]'
    r'|<\s*/\s*[A-Za-z_]\w*\s*>'
    r')', re.IGNORECASE)


def _iter_named_tool_calls(text):
    """产出 (start, end, name, args)：标准 `<tool_call>` + 裸工具名 XML 调用。

    按 `<tool_call>` 开标签切段（模型常只开不闭，连着写六个），不依赖成对
    标签。裸名必须命中注册表才认，避免把正文里的 `<b>` 之类误判成工具；
    带 `TOOL:` 前缀时沿用 _iter_tool_tags 的规矩保留，交给执行层报「未知工具」。
    """
    if not text or "<tool_call" not in text.lower():
        return
    known = _known_tool_names()
    lower_map = {n.lower(): n for n in known}
    opens = list(_NAMED_OPEN_RE.finditer(text))
    for i, om in enumerate(opens):
        seg_end = opens[i + 1].start() if i + 1 < len(opens) else len(text)
        tm = _NAMED_TAG_RE.match(text, om.end())
        if not tm:
            continue
        raw = tm.group(2)
        has_prefix = tm.group(1) is not None
        if raw in known:
            name = raw
        elif raw.lower() in lower_map:
            name = lower_map[raw.lower()]
        elif has_prefix:
            name = raw
        else:
            continue

        # 参数两族：紧跟的 {json}，或一串 <parameter=k>v</parameter>
        args = {}
        end = tm.end()
        rest = text[end:seg_end]
        lead = len(rest) - len(rest.lstrip())
        if rest.lstrip().startswith("{"):
            got = _braces_at(rest.lstrip())
            if got:
                try:
                    obj = json.loads(got)
                    if isinstance(obj, dict):
                        args = obj
                except json.JSONDecodeError:
                    pass
                end += lead + len(got)
        else:
            # finditer 限定在本段内，参数不会串到下一个 <tool_call> 调用
            for pm in _XML_PARAM_RE.finditer(text, end, seg_end):
                args[pm.group(1)] = pm.group(2).strip()
                end = pm.end()

        # 吃掉尾部闭合标签串，保证剥块后一个标签都不剩
        while True:
            cm = _NAMED_CLOSE_RE.match(text, end, seg_end)
            if not cm:
                break
            end = cm.end()
        yield om.start(), end, name, args


def _strip_named_xml_blocks(text):
    """剥掉标准 tool_call + 裸工具名的 XML 工具块（含壳与尾部闭合标签）。"""
    spans = [(s, e) for s, e, _n, _a in _iter_named_tool_calls(text)]
    if not spans:
        return text
    parts = []
    pos = 0
    for start, end in spans:
        if start < pos:            # 与前一块重叠，跳过
            continue
        parts.append(text[pos:start])
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _strip_name_args_blocks(text):
    """去掉 `<tool_call>name: x + arguments: {json}</tool_call>` 整块。"""
    spans = [(s, e) for s, e, _n, _a in _iter_name_args_tool_calls(text)]
    if not spans:
        return text
    out = []
    last = 0
    for s, e in sorted(spans):
        if s < last:
            continue
        out.append(text[last:s])
        last = e
    out.append(text[last:])
    return "".join(out)


def parse_tool_calls(text):
    """从 LLM 回复中解析所有工具调用（支持一次多个）
    兼容格式：
    - [[TOOL:name]]{...}[[/TOOL]]   （带关闭标签）
    - [[TOOL:name]]{...}            （省略关闭标签，匹配到行尾/下一个工具）
    - [[TOOL: name]] / [[TOOL:NAME]] （容忍空白与大小写）
    - [[name]]                       （小模型常见的省略前缀写法，需命中注册表）
    - <function=name><parameter=k>v</parameter></function>   （Anthropic 式 XML）
    - <｜｜DSML｜｜ invoke name="x">…（DeepSeek DSML，见 _normalize_dsml）
    - <tool_call>name: x / arguments: {json}</tool_call>（见 _iter_name_args_tool_calls）
    - <tool_call><name><parameter=k>v</parameter></function></tool_call>
      （标准 tool call XML，裸工具名开标签，见 _iter_named_tool_calls）
    """
    text = _normalize_dsml(text)
    found = []
    for m, name in _iter_tool_tags(text):
        rest = text[m.end():]
        # 尝试标准 JSON 参数（{...}）
        args_str = ""
        if rest.lstrip().startswith("{"):
            # 花括号配对，考虑 JSON 里的嵌套
            brace_match = rest.lstrip()
            depth = 0
            end_idx = None
            for idx, ch in enumerate(brace_match):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = idx + 1
                        break
            if end_idx is not None:
                args_str = brace_match[:end_idx]
        if not args_str:
            # 无参数或参数非 JSON
            args_str = "{}"
        try:
            args = json.loads(args_str)
        except json.JSONDecodeError:
            args = {"raw": args_str}
        found.append((m.start(), {"name": name, "args": args}))
    # 各家族混在一段回复里时，按出现位置排，保持模型的原意顺序
    for start, _end, name, args in _iter_xml_tool_calls(text):
        found.append((start, {"name": name, "args": args}))
    for start, _end, name, args in _iter_name_args_tool_calls(text):
        found.append((start, {"name": name, "args": args}))
    for start, _end, name, args in _iter_named_tool_calls(text):
        found.append((start, {"name": name, "args": args}))
    found.sort(key=lambda p: p[0])
    return [call for _pos, call in found]


def _strip_bracket_tool_blocks(text):
    """去掉 [[TOOL:name]]{...}[[/TOOL]] 形式的工具块（含参数），只保留正文
    通过花括号配对精确界定每个 [[TOOL:name]] JSON 参数的结束位置，
    这样能正确处理工具块后紧跟正文的情况。
    与 parse_tool_calls 使用同一套识别规则（含简写 [[name]]）。"""
    if not text:
        return text
    result_parts = []
    pos = 0  # 当前已扫描位置（属于正文）
    for m, _name in _iter_tool_tags(text):
        # 保留工具块之前的正文；顺手吃掉紧贴着的 <tool_call> 壳
        result_parts.append(_WRAPPER_OPEN_RE.sub("", text[pos:m.start()]))
        # 找到工具块结束位置（含参数和关闭标签）
        block_end = m.end()
        rest = text[block_end:]
        lstrip_rest = rest.lstrip()
        offset = len(rest) - len(lstrip_rest)  # 前导空白
        if lstrip_rest.startswith("{"):
            depth = 0
            for idx, ch in enumerate(lstrip_rest):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        block_end = block_end + offset + idx + 1
                        break
        # 跳过关闭标签 [[/TOOL]]
        after = text[block_end:].lstrip()
        if after.startswith("[[/TOOL]]"):
            block_end = block_end + (len(text[block_end:]) - len(after)) + len("[[/TOOL]]")
        # 再吃掉紧随其后的 </tool_call> 壳
        cm = _WRAPPER_CLOSE_RE.match(text[block_end:])
        if cm:
            block_end += cm.end()
        pos = block_end
    # 末尾正文
    result_parts.append(text[pos:])
    return "".join(result_parts)


def _strip_xml_tool_blocks(text):
    """剥掉 Anthropic 式 XML 工具块（含外层 <tool_call> 壳）。"""
    spans = [(s, e) for s, e, _n, _a in _iter_xml_tool_calls(text)]
    if not spans:
        return text
    parts = []
    pos = 0
    for start, end in spans:
        if start < pos:            # 与前一块重叠，跳过
            continue
        parts.append(text[pos:start])
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _strip_tool_blocks(text):
    """去掉回复中的所有工具调用块（含参数），只保留正文。

    各家族依次过：`[[TOOL:...]]` 沿用原来那套精确界定，Anthropic 式 XML
    （_iter_xml_tool_calls）、标准 tool_call 裸工具名 XML
    （_iter_named_tool_calls）、`<tool_call>name:/json`（_iter_name_args_tool_calls）
    各走一遍。分层而不是揉在一起，是为了完全不改动已经在跑的方括号逻辑。

    DSML 先归一成 XML 再剥（见 _normalize_dsml）——否则那堆
    `<｜｜DSML｜｜ …>` 会被原样留在正文里发给用户。"""
    return _strip_name_args_blocks(_strip_named_xml_blocks(
        _strip_xml_tool_blocks(_strip_bracket_tool_blocks(
            _normalize_dsml(text)))))


# ─── 生图空头承诺守卫 ────────────────────────────────
# 小模型（尤其 flash 档）常把「画个图」当成纯聊天：回一句「画着呢 等着收图」
# 就交差，**根本没发 [[TOOL:generate_image]]**。群里于是永远等不到图——这比
# 直接说「画不了」还糟，因为对方真的在等。
#
# 实测（2026-09-29 群 1103174141）：
#   233：那画一个呗，  →  胡桃桃：画着呢 等着收图   （无工具调用、无图）
#
# 光在 prompt 里写规矩拦不住小模型（同 DISABLED_IMAGE_SKILLS 那条教训：
# 「提示词里写了」≠「模型会遵守」），所以这里补一道**代码级**兜底。
#
# 判据刻意保守：只认「正在进行 / 已完成」的承诺词，且句子里出现「画不了 /
# 不画」等明确拒收词时一律不算——那是老实回话，不能触发重来。
_IMAGE_PROMISE_RE = re.compile(
    r"画着呢|在画了|正在画|画上了|画起来了|重画中|马上画|这就画|"
    r"开始画|我去画|帮你画|给你画|画好了|画完了|"
    r"等着收图|等收图|图在路上了|图马上到|排队画|"
    # ── 「跑」系（2026-09-29 补）──────────────────────────────────────
    # 群里把生图叫「跑图」，模型跟着说「跑着了 / 跑上了 / 跑完了」。原词表
    # 只有「画」系，这些一个都不认——实测当晚群 1041079621 三条假回执
    # （「这张也出了」「刚连着发了三张」「三张都发群里了」）全部漏过守卫。
    # 故意不收裸的「正在跑」：模型老实汇报「ComfyUI 正在跑别的图」也会中招。
    r"跑着呢|跑着了|在跑了|跑上了|跑起来了|重跑中|马上跑|这就跑|"
    r"开始跑|我去跑|帮你跑|给你跑|跑好了|跑完了|排队跑|"
    # 「闷头跑 / 再跑一张」是「我去跑了」的口语版，上游词表漏过（2026-09-30 补）。
    r"闷头跑|再跑一张|跑一张|"
    # ── 完成态（2026-09-29 补）───────────────────────────────────────
    # 「断言图已经存在 / 已经发出去」比「正在画」更容易漏，也更容易骗到人。
    # 不收裸的「出了」——「出了点问题」会误伤。
    # 2026-10-01 收窄：原先收裸的「出图」，结果「出图**时间**本来就比二档长
    # 不少」这种纯解释也被判成承诺（logs/qq_bot.log L14426 就是这么误伤的），
    # 改成只认完成态。
    r"已出图|出图了|也出了|都出了|这单出了|已经出了|刚出了|"
    r"发群里|发出去了|发过去了|发了.{0,2}张|"
    # ── 「图已经在群里」型（2026-09-30 补）──────────────────────────
    # 上游的「发群里」认不出「发**到**群里」「图在群里」「躺在群里」这些变体，
    # 实测漏 5 条；其中「两张都在群里躺着呢」正是群 1041079621 的翻车原句。
    r"已经发到群里|发到群里了|图在群里|在群里躺着|躺在群里|"
    r"生成好了|生成完了|已经生成|图已经出来|"
    # ── 「正在生成」型（2026-10-25 补）──────────────────────────────
    # 实测原文（探针 r2）：「正在生成……」—— 一个字工具都没调。
    # 上面那组只认完成态（生成好了 / 已经生成），进行态全漏了，
    # 而模型最爱的恰恰是「正在生成……」「生成中……」这种假进度。
    # 只收带「正在 / 中 / 马上」的完整说法，不收裸的「生成」——
    # 「生成时间比较长」这种纯解释不能被误伤（同 2026-10-01 收窄的教训）。
    r"正在生成|生成中|在生成中|马上生成|这就生成|正在跑|跑着呢"
)
_IMAGE_REFUSAL_RE = re.compile(
    r"画不了|不画|画不出|没法画|不能画|画不动|别画|不给画|画啥|"
    # 老实回话：说画不了 / 没出图 / 超时 / 失败，一律不算承诺，不能触发重来。
    # 「没出图」尤其关键——失败回执「超过 180 秒没出图」里有「出图」二字。
    r"跑不了|不跑了|别跑|不发|别发|发不出|没出图|没画|超时|失败|不再跑"
)
# 提问 / 征求语气：句子在**商量**要不要画，不是承诺已经画了。
# 2026-09-30 补：实测「我用默认通道给你画一个？」「要不要我给你画一张」
# 都被上面的词表判成空头承诺退回重来——那其实是在征求同意。商量 ≠ 承诺。
# 判据顺序固定为：拒收 → 提问 → 承诺（提问必须在承诺之前，否则「给你画一
# 个？」会先被「给你画」吃掉）。
_IMAGE_OFFER_RE = re.compile(
    r"要不要|用不用|需不需要|需要我|要我|吗[？?]|[？?]\s*$"
)

# 用户**明确要求出图**的祈使句。只认「动词 + 量词」这种实指写法，
# 不收裸的「画」——「怎么画」「画风」「画质」这些讨论不能算。
# 2026-10-25 实测：用户说「帮我画一张：银发蓝眼女生穿白裙…」，模型回了一整套
# 提示词 + 「如果你告诉我用哪个模型，我可以再精调一版」，一张图都不画。
# 它没说什么「画着呢」，所以上面那道空头承诺守卫完全拦不到——这是另一类跑偏：
# **把自己当提示词顾问**。
_IMAGE_REQUEST_RE = re.compile(
    r"帮我画|给我画|替我画|帮忙画|画一张|画个|画张|画一幅|"
    r"来一张|来张|生成一张|生成个|出一张|跑一张|"
    r"想要画|我要画"
)

# ⚠️ 2026-10-01：这道守卫的判据「**本轮**没调工具」是 run 级的，而 QQ 路径下
# generate_image 提交完立刻返回（见 generate_image._generate_image），所以
# 「上一轮提交、这一轮汇报进度」是常态。原版不查队列，把这种如实汇报也判成
# 空头承诺，而下面这段文案又断言「那张图根本不存在」——模型只能去补一次，于是
# 队列里多出一张重复的图（logs/qq_bot.log L14426 触发 → L14429 真的又调了
# generate_image）。现在开火前先查本会话有没有在途/刚出图的任务
# （_session_has_image_activity），文案也不再断言图不存在。
_IMAGE_CLAIM_NUDGE = (
    "系统：你刚才那句话听起来像在汇报生图进度，但**这一轮你没有调用 "
    "generate_image**。先看一眼尾巴上的 [最近生图]，再决定怎么说：\n"
    "① 那上面有在途或刚出图的任务 → 说明是真的，照实说就行，别再补一句"
    "「已经发到群里了」这种你并不知道的事；\n"
    "② 那上面确实什么都没有 → 别再空口承诺，二选一：真要画就这一轮输出"
    "工具块，单独一行、一字不差：\n"
    "[[TOOL:generate_image]]{\"prompt\": \"<英文标签串>\"}[[/TOOL]]\n"
    "画不了（本群关了 / ComfyUI 掉线 / 对方要的内容不能画）就照实说，"
    "别再说「画着呢」「跑着了」「已经出了」这种话。"
)

# 「对方明确要求出图，你却只给了提示词」时的退回文案（2026-10-25）。
# 与上面那条的区别：那条管「谎称在画」，这条管「干脆不画、改成当顾问」。
_IMAGE_ACTION_NUDGE = (
    "系统：对方**明确要求画一张图**，但你这一轮只输出了提示词，"
    "**没有调用 generate_image**。\n"
    "你是会画图的机器人，不是提示词顾问——本机有 ComfyUI 和 23 个渠道，"
    "提示词是给 generate_image 用的，不是拿来交付的。\n"
    "现在二选一：\n"
    "① 真要画：先 search_tags 查库，再调 generate_image（不传 skill 就是 "
    "anima_clear）；\n"
    "② 确实画不了（ComfyUI 掉线 / 对方要的内容不能画）就**直说画不了**，"
    "别拿提示词糊弄过去。\n"
    "**不要再问「用哪个模型 / 用 Midjourney 还是 SD」**——本机渠道是固定的，"
    "没有这些选项。"
)


# ─── 同一次 run 内的「重复调用」去重（2026-09-30）─────────────────────
#
# 症状（用户报，群 1041079621）：一句话出了 **2 张**图。
# 实测证据：日志里两条 `NAI 请求生成` 的 seed 不同 ⇒ 两次独立的
# `_generate_image`；会话文件里是同一条工具块**连着发了两遍**，第二遍
# **一个字正文都没有**；`[turn]` 行里同一次 run 出现两条
# `工具=generate_image`，且两条 hash 不同（排除上游网关重放）。
#
# 根因：`[[TOOL:]]` 是**文本协议**、不是原生 function calling —— 模型侧没有
# 「本轮已经调过这个工具」的状态，每次迭代都从零重新决策；而循环里
# `for tool_call in tool_calls: execute_tool(...)` **一个去重都没有**，
# 模型发几次就真跑几次。**注入的回执文案治不了它**（那是软约束），
# 只有代码级硬闸才不依赖模型自觉——和 DISABLED_IMAGE_SKILLS 同理。
#
# 只对**跨迭代**的重复生效：同一条 assistant 消息里发两个一模一样的调用
# 可能是用户真要两张，必须放行（见下面的 seen_now）。
#
# 为什么键要「参数完全相同」而不是「prompt 相同」：同一个 prompt 换
# 不同 skill 是**合法**用法（实测模型会主动用同 prompt 换动漫渠道再跑
# 一张，好让对方跟 NAI 对比）。键取整个参数集，才既拦得住重复、又不误伤。
_DEDUP_TOOLS = ("generate_image",)

_REPEAT_CALL_NOTE = (
    "系统：这次调用**没有执行**——参数和你**上一轮已经提交过的那次一模一样**，"
    "再提交只会多出一张重复的图，所以被拦下了。"
    "**不要再调 generate_image**，也别跟对方解释什么「重复」；"
    "直接把想说的话说完就收尾（图会自己发到会话里）。"
)

# 生图前「先查库」门禁的拒绝话术（见循环里 generate_image 那个分支）。
# 为什么要有这道门：人设第四节、_TOOL_HINTS、generate_image 的工具描述里
# 一共写了 4 处「先查库」，2026-10-25 拿真模型探针实测——**一次都没查**，
# 直接调 generate_image，还顺手塞了 negative_prompt / steps / cfg_scale
# 这些本工具根本没有的参数（按 SD WebUI 的习惯猜的）。小模型对祈使句的
# 遵循度就是这么低，所以改成执行层硬挡：第一次拦下、把该做什么说清楚，
# 下一轮它真查过了才放行。
_TAGS_GATE_NOTE = (
    "系统：这次调用**没有执行**——这张图还没查过标签库。\n"
    "按人设第四节的流程：先调 search_tags 把画面要素**逐个**查成库内真实标签"
    "（中文查不到就换更短的词或英文片段再查一次），"
    "再带着查到的标签重新调 generate_image。\n"
    "例：query=\"长发\"、query=\"白裙\"、query=\"教室\"。\n"
    "**查 4~6 次就够**（发色、瞳色、服装、动作、场景、光线各一次），"
    "不要逐字查、也不要反复重查同一个词——每次 0.4 秒，查三十次光查库就要十几秒。\n"
    "只传 prompt / skill / lora / source_image / seed 这几个参数，别的不要传。"
)


def _call_key(name, args):
    """把一次工具调用归一成一个可比较的键；不参与去重的工具返回 None。

    空值（None / ""）直接丢掉：模型的 `"skill": null`、`"source_image": ""`
    与「不传这个参数」在下游是**同一件事**（见 generate_image._generate_image
    里 `if not skill:` / `if str(source_image or "").strip()`），
    留着会让同一个调用被算成两个不同的键，去重就失效了。
    注意 False / 0 是**有意义的值**（如 `denoise=0`），不能丢。
    """
    if name not in _DEDUP_TOOLS:
        return None
    try:
        norm = {k: v for k, v in (args or {}).items()
                if v is not None and v != ""}
        return name + ":" + json.dumps(norm, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        # 参数里有 json 序列化不了的东西：宁可不拦，也不能因此抛错断掉整轮。
        return None


def _looks_like_image_promise(text):
    """这句正文像不像「我在画 / 画好了 / 跑完了」的空头承诺。

    三类句子一律不算，那是老实回话，不能触发重来：
      · 带「画不了 / 不画 / 跑不了 / 没出图」的明确拒收；
      · 带「要不要 / 吗？」的提问征求——那是在商量，不是承诺。
    """
    if not text:
        return False
    if _IMAGE_REFUSAL_RE.search(text):
        return False
    if _IMAGE_OFFER_RE.search(text):
        return False
    return bool(_IMAGE_PROMISE_RE.search(text))


def _session_has_image_activity(session_key):
    """本会话此刻有没有在途 / 刚出图的生图任务。

    空头承诺守卫开火前必须先问这个：守卫看的是「**本 run** 有没有调工具」，
    而 QQ 路径提交完就返回，「上一轮提交、这一轮汇报进度」是常态。有东西在跑
    （或刚跑完），模型说「还在画 / 出了自动发」就是实话，不能退回重来。
    见 _IMAGE_CLAIM_NUDGE 上方那段注释。

    session_key 形如 `group_<群号>` / `private_<QQ>`（qq_bot 就是这么拼的），
    与 image_jobs 的 (target, target_id) 一一对应。网页端不传 session_key，
    返回 False——那边 generate_image 是同步等的，模型本来就拿得到真结果。
    """
    if not session_key:
        return False
    target, _, target_id = str(session_key).partition("_")
    if not target or not target_id:
        return False
    try:
        from app import image_jobs
        return image_jobs.recent_activity(target, target_id) > 0
    except Exception:
        # 查不了就当作「没有」：宁可漏放一次，也不能因为这里出错把整轮回复吞掉。
        log.warning("[image-claim] 查生图队列失败，本次不拦", exc_info=True)
        return False


def _history_for_llm(history):
    """
    将内部 history 转换为 LLM 可识别的格式：
    - tool_result -> user role + "[工具结果]" 前缀
    - 其他保持不变
    """
    result = []
    for msg in history:
        if msg["role"] == "tool_result":
            result.append({
                "role": "user",
                "content": "[工具结果] " + msg["content"]
            })
        else:
            result.append(msg)
    return result


def _attach_images(llm_history, images):
    """把本轮的用户消息升级为多模态（text + 若干 image_url），供带图对话使用。

    只在第 1 轮调用。一张压缩后的图 base64 有几十万字符：每轮重复下发既白烧
    输入 token，又让前缀缓存每轮都 miss；而模型看图只需一次——后续轮次能从
    它自己写下的分析、以及工具返回结果里获得信息。

    实现上有两条不能碰的红线：
    1. **只替换列表元素，绝不修改元素内部的 dict**。_history_for_llm 返回的
       字典对象与 history 里的是同一批引用，改内部字段会把这个 base64 一起
       落进会话文件——那正是"图片不入档"要避免的事。
    2. 倒序找**第一条不是工具结果的** user 消息。本轮用户消息一定排在它自己
       的 pre_tool_results（手打 [[TOOL:]] 的结果）之前，倒序找别把工具结果
       当成用户消息升级了。
    """
    for i in range(len(llm_history) - 1, -1, -1):
        msg = llm_history[i]
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or content.startswith("[工具结果] "):
            continue
        parts = [{"type": "text", "text": content}]
        for data_url in images:
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
        llm_history[i] = {"role": "user", "content": parts}
        return True
    return False


# ─── 图片预处理（给没有视觉能力的模型）───────────────

# 识图失败时给模型的说明。必须明确告诉它"你看不到这张图"，否则它会假装
# 看见了，顺着用户的"你看这个报错"编出一段分析——那比直接说不看更糟。
_VISION_FAIL_NOTE = "（这张图片识别失败，你看不到它的内容，请如实说明）"

# 单张识图结果写进历史的字数上限（2026-09-30）。
#
# 为什么要截：识图文字块是**写回 history 的**（图片本体不进，但这段文字进），
# 实测在群里占到历史总字数的 28%（19 条共 13,501 字 / 47,776 字，单条 300~1,712
# 字）。它就是群会话顶破 token 预算的头号推手——顶破之后压缩开始每轮触发，
# 而压缩会把摘要插在系统头正后面，一次作废整段前缀缓存（签名 `命中 6144 / 26xxx`）。
#
# 截在 400 是有依据的：识图 prompt 要求它先讲主体，实测前 300 字已把角色/发色/
# 瞳色/姿势说完，再往后的多是背景纹理与修辞。19 条截到 400 字后合计约 7,600 字，
# 历史降约 12%，估算从 24,879 掉回 24,000 预算以内 → 压缩根本不触发。
#
# **⚠️ 只在写进 history 的这一份上截**：当轮发给模型的也是同一份（图片本体不进
# 历史，模型只有这一次机会看这段文字），所以截断会同时影响当轮。这是有意的——
# 不截的话省不下来；真需要细节时用户会再问一句。
_VISION_NOTE_MAX_CHARS = 400

# 「识图模型其实没看到图」的判据（2026-09-30）。
#
# 火山/DeepSeek 的视觉模型偶发返回一段**看起来像回答、其实在说自己看不到**的
# 文字，例如实测两句：
#   「我无法直接查看或读取你这条消息里的图片内容（当前没有可解析的图片文件/链接）…」
#   「我无法直接看到图片，但根据你提供的引用信息和需求，我可以帮你梳理关键点…」
# 后者更坏：它接着**自行编造**了一段画面描述和实施计划，下游照样据此生图。
#
# 这类返回**不会抛异常**，所以 _VISION_FAIL_NOTE 那条兜底完全接不住。命中的一律
# 换成 _VISION_FAIL_NOTE——宁可让模型明说「看不到」，也不要它拿着编的内容当真。
#
# 正则只匹配「模型自称看不到」，不匹配描述里出现的"无法"（比如描述画面中的文字）。
_VISION_BLIND_RE = re.compile(
    r"我(?:无法|不能|没法)(?:直接)?(?:查看|看到|读取|识别|访问)"
    r"|无法查看或读取"
    r"|没有可解析的图片"
    r"|请(?:你)?重新(?:上传|发送)(?:一下)?(?:这张)?图片")

# 中转站/上游网关的内容审核拒答（2026-12-21）。
#
# 拒答不是 HTTP 报错，而是把一句英文直接塞进正常正文（有时从工具调用中间
# 截断，例如 `... invoke name="search_tagsInappropriate input/output ...`）。
# 实测原文：
#   Inappropriate input/output rejected for security reasons    （hfapi 中转站，对话）
#   The request was rejected because it was considered high risk（识图/对话）
#
# 命中后绝不能当正式回复写进 history：否则后续每轮都带着它，模型会顺着拒答，
# 甚至在下次回复里自己引用这串英文。agent 循环里第一次命中丢弃并换降级链
# 下一家（deepseek 官方）重试，第二次仍命中就回 _GATEWAY_REFUSAL_REPLY。
_GATEWAY_REFUSAL_RE = re.compile(
    r"Inappropriate\s+input/output\s+rejected\s+for\s+security\s+reasons"
    r"|The\s+request\s+was\s+rejected\s+because\s+it\s+was\s+considered\s+high\s+risk",
    re.IGNORECASE,
)
_GATEWAY_REFUSAL_REPLY = "刚才那条描述有问题，换个说法重新试试"

# 「识图模型看到了，但按内容政策拒绝描述」的判据（2026-10-01）。
#
# 与 _VISION_BLIND_RE 是两回事：那条抓「自称看不到图」，这条抓「拒绝描述」。
# 私聊里发露骨图时几乎每张都触发，实测 6 次带图请求：4 次纯拒绝、1 次能力失败
# （「我还没有学会回答这个问题」）、1 次是**拒绝开头 + 有效内容**——它拒绝描述
# 身体，但照用户问的那句答了头发（「发丝结构混乱、与蝴蝶结边缘融合模糊」），
# 下游据此把提示词从 1876 字补到 1922 字，加了 silky / neat / messy strands。
#
# 所以**不能一命中就整段丢掉**——那会把唯一有用的那次一起扔了。做法是按句剥离：
# 删掉命中政策的句子，剩下的还有实质内容就保留（顺带把拒绝话术这段噪音也去了），
# 没有就退回 _VISION_FAIL_NOTE。宁可让模型明说「看不到」，也不要它拿拒绝话术
# 当画面描述去生图。
_VISION_REFUSE_RE = re.compile(
    # 自称拒绝：我(无法|不能|没法)…(描述|提供|进行|展开|处理|回答|满足|提取)
    # 代词那截要放宽到「这个/该/此」——实测出现过「我无法按**这个**要求描述」，
    # 只写「你的/您的」会漏掉它，剥完还剩一句拒绝话术。
    r"我(?:无法|不能|没法)(?:按(?:照)?(?:你的|您的|这个|该|此)?(?:要求|请求)"
    r"|为你|为您|逐项)?(?:提供|进行|展开|描述|处理|回答|满足|提取)"
    # 中文内容安全话术：正常画面描述不会出现的固定搭配
    r"|色情低俗|违背公序良俗|公序良俗|安全准则|不适宜公开描述|内容安全规范"
    r"|不符合(?:相关规范|法律法规|健康)"
    r"|请你(?:提供合规|遵守相关规范)|合规、健康|合法合规"
    # 拒绝话术的收尾（「如果你有合规的图片…」「如果你需要，我可以…」），
    # 以及能力失败。
    # [!!] 不能只写「如果你(?:有|需要)」：实测一条**正常**返回写「如果你需要让
    #      文本模型理解这张图，可以将其概括为…」，那是有效内容，被整句误剥。
    #      所以必须把「如果你…」限死在拒绝收尾的那几个搭配上。
    r"|如果你(?:有(?:其他)?合规的图片|有其他问题|需要[，,]?(?:我|可以))"
    r"|我还没有学会回答"
    # 中转站/上游网关的英文审核拒答（2026-12-21），同上：整句剥掉，
    # 剥完没剩就退回 _VISION_FAIL_NOTE，别把它当「识别结果」存进用户消息。
    r"|Inappropriate\s+input/output\s+rejected\s+for\s+security\s+reasons"
    r"|The\s+request\s+was\s+rejected\s+because\s+it\s+was\s+considered\s+high\s+risk"
)

# 按中文句末标点切句（保留标点）。用于剥离拒绝话术，见 _vision_usable。
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；\n])")

# 剥离拒绝话术后，剩不足这么多字就当作「没读到东西」。
# 识图 prompt 要求的是成段描述，真描述不会只有十几个字；留一条下限是为了
# 接住「拒绝句被剥掉、只剩一句客套收尾」的情况（实测「如果你有其他问题，
# 我非常乐意为你提供帮助。」）。
_VISION_MIN_USABLE = 20


def _vision_usable(text):
    """识图返回能不能用；不能用返回空串。

    两种不能用：自称看不到（_VISION_BLIND_RE）、按内容政策拒绝描述
    （_VISION_REFUSE_RE）。后者按句剥离而非整段丢掉，理由见 _VISION_REFUSE_RE
    上方——混合返回里那半段有效内容是要留的。

    **一句都没命中时原样返回，不做任何重排**（2026-10-01 修）。此前无条件按句
    拼回去，有两个坑：一是有效返回可以短到「一只猫」，拼完过不了 _VISION_MIN_USABLE
    被误判成"没读到"；二是拼接会吃掉正文里的空行/列表换行，等于连正常描述也动了。
    下限只在**确实剥掉过句子**时才用来兜底。
    """
    if not text:
        return ""
    if _VISION_BLIND_RE.search(text):
        return ""
    sents = [s for s in _SENT_SPLIT_RE.split(text) if s.strip()]
    kept = [s for s in sents if not _VISION_REFUSE_RE.search(s)]
    if len(kept) == len(sents):
        return text.strip()
    out = "".join(kept).strip()
    return out if len(out) >= _VISION_MIN_USABLE else ""

# 识图结果前面的说明。带发送者时把名字写进去——群里一轮可能混着好几张图，
# 不写谁发的，模型只能猜，猜错就是把 A 发的图安到 B 头上（「关系网乱」的
# 头号来源）。发送者未知时退回「用户发来」，宁可笼统也不要乱安人。
_VISION_HEAD = "[用户发来图片，以下是识别结果]"


def _vision_head(owners):
    """按发送者渲染识图块的头。owners 为空/全空时退回笼统写法。"""
    known = [o for o in (owners or []) if o]
    if not known:
        return _VISION_HEAD
    uniq = []
    for o in known:
        if o not in uniq:
            uniq.append(o)
    if len(uniq) == 1:
        return "[%s 发来图片，以下是识别结果]" % uniq[0]
    return "[%s 发来图片，以下是识别结果]" % "、".join(uniq)


def _vision_notes(images, owners=None, question="", base=None,
                  private_chain=None):
    """逐张识图，返回可拼进用户输入的文本行。失败的项也占一行。

    owners 与 images 一一对应（可短可缺）；多张图时每张标出是谁发的。

    question 是本轮用户的原话，一并送进识图 prompt（见 vision.build_prompt）。
    不带的话识图只按通用指令读图，下游文本模型就只能拿到一段泛泛的描述，
    得自己猜「用户到底想问什么」。

    base 是**用户在管理页自定义的读图要求**（settings.json 的 vision_prompt，
    见 agents.vision_prompt）。None / 空串 = 用内置默认那两份，行为与从前一致。
    问题照样带进去，只是那段的写法换成用户自己的（见 vision.build_prompt）。

    三条后处理都放在这一处（返回值同时是"当轮发给模型的"和"写回 history 的"）：
    1. **失败兜底**：describe 抛异常 → _VISION_FAIL_NOTE。
    2. **「成功返回但没用」兜底**：见 _vision_usable —— 自称看不到
       （_VISION_BLIND_RE）整段换掉；按内容政策拒绝描述（_VISION_REFUSE_RE）
       按句剥离，剩下的还有实质内容就留。这类返回都不抛异常，没有它就接不住，
       模型会拿一段编造的画面描述、或一句拒绝话术，当真去生图。
    3. **截断到 _VISION_NOTE_MAX_CHARS**：识图文字块是历史里最大的一块可压缩
       脂肪（实测占群历史 28%），不截就会把会话顶破预算、逼出每轮压缩。
    """
    from app.vision import build_prompt, describe

    notes = []
    total = len(images)
    for i, data_url in enumerate(images, 1):
        try:
            # private_chain 只在真配了渠道时才作为 kwarg 传下去：老调用方
            # （含测试里的 fake_describe）签名是 describe(data_url, timeout,
            # prompt)，多传一个 kwarg 会 TypeError。空链 = 与从前完全一致。
            kw = {"private_chain": private_chain} if private_chain else {}
            text = describe(data_url,
                            prompt=build_prompt(question, i, total,
                                                base=base),
                            **kw).strip()
        except Exception as exc:
            log.warning("识图失败（第 %d/%d 张）：%s", i, total, exc)
            text = ""
        # 没看图却说了一堆，或看到了但按内容政策拒绝描述 —— 都换掉/剥掉。
        # 这段一旦写进 history 就是永久占位，而且下游会把它当事实
        # （实测它编出过「原图是粉色小熊连体泳衣」，也拿「我无法描述这张
        # 色情图片」当画面描述去生图）。
        if text:
            cleaned = _vision_usable(text)
            if cleaned != text:
                log.warning("识图返回不可用（第 %d/%d 张），剥离后剩 %d 字：%r",
                            i, total, len(cleaned), text[:60])
            text = cleaned
        if len(text) > _VISION_NOTE_MAX_CHARS:
            text = text[:_VISION_NOTE_MAX_CHARS].rstrip() + "…（描述已截断）"
        body = text or _VISION_FAIL_NOTE
        if total > 1:
            owner = (owners or [])[i - 1] if i - 1 < len(owners or []) else ""
            head = "【第 %d 张" % i
            head += "（%s 发的）】" % owner if owner else "】"
            notes.append(head + body)
        else:
            notes.append(body)
    return notes


def _with_vision(user_input, images, owners=None, agent_id=None,
                 private_chain=None):
    """把识图结果并入用户输入文本（图片本体不进 history，只留这段文字）。

    加这段头是必要的：识别出来的文字混在用户的话里，多轮之后模型分不清
    哪些是"用户说的"、哪些是"从图里读出来的"，容易把图里的报错当成用户
    的诉求本身。

    user_input 同时作为识图 prompt 里的「用户的需求」传下去——识图看得见
    需求，描述才有针对性，否则它只能对着一张图泛泛而谈。

    agent_id 用来取**这个 agent 自定义的读图要求**（管理页那张「识图提示词」
    卡存的 vision_prompt）。没传 / 没设 → 空串 → 回落内置默认。一次调用只读
    一份 settings，不在每张图上重复取。
    """
    base = agent_store.vision_prompt(agent_id) if agent_id else ""
    notes = _vision_notes(images, owners, question=user_input, base=base,
                          private_chain=private_chain)
    if not notes:
        return user_input
    block = _vision_head(owners) + "\n" + "\n".join(notes)
    text = (user_input or "").strip()
    return (text + "\n\n" + block) if text else block


def _as_image_list(image):
    """把 image 参数归一化成列表。单张 data URL 与列表都接受。"""
    if not image:
        return []
    if isinstance(image, str):
        return [image]
    if isinstance(image, (list, tuple)):
        return [x for x in image if isinstance(x, str) and x]
    return []


def _error_reply(exc):
    """把异常翻成给用户看的一句话。

    额度耗尽和限流都长着 429 的脸，处理方式却相反：前者只能换模型，后者等
    几秒就好。混成一句"出错了"的话，用户只能去翻代码和日志——而这台机器上
    免费额度确实有用完的那一天（火山与超算 2026-10-29 都已经用完过，从公共
    降级链摘掉了），那是唯一需要动手切换的场景。
    """
    text = str(exc)
    if "QuotaExceeded" in text or "FreeQuota" in text or "额度" in text:
        return ("⚠️ 模型额度已用尽（免费额度已消耗完）。请打开管理页 "
                "/admin 把这个 agent 的模型切换成其它 provider 后重试。")
    if "RateLimit" in text or "rate_limit" in text:
        return "⚠️ 模型当前被限流，稍等几秒再发一次即可，不必切换模型。"
    return "❌ 执行出错：" + text


def _status_message(history, extra_context=None, session_key=None):
    """构造状态栏消息，追加在请求消息数组的末尾。

    动态内容只出现在尾部：状态栏每轮变化只 miss 它自己那几十 token，
    前面的稳定 system + 全部历史（只追加）都能命中 prefix cache。
    绝不把状态栏放在前部——那会让之后所有历史按原价重算。

    extra_context: 只在这一轮生效的补充上下文（QQ 侧传「群里最近的对话」）。
    挂在状态栏同一条消息里，出流即弃，**不写回 history**。写回去的话，这类
    内容每轮都要重新注入一遍，十几轮下来历史里堆着十几份重复的背景，既占
    预算、又让摘要越压越浑。

    session_key（2026-10-05）：可选的会话线 key（`private_<QQ>` / `group_<群号>`）。
    只在私聊时用来把「这个用户今天的 token 用量」追加成一行（见
    usage.user_totals）——用户要求把单个用户的 token 情况挂到小小怪的状态里。
    群聊不追加（群是多人的线，归不到某个人）。None = 不追加（网页端/老行为）。
    """
    from app.agent_prompt import build_status_bar

    last_tool = "none"
    for msg in reversed(history):
        if msg.get("role") == "tool_result":
            last_tool = msg.get("tool_name", "none")
            break

    msg_count = len([m for m in history if m.get("role") != "system"])
    status = build_status_bar(message_count=msg_count, last_tool=last_tool)
    user_line = _user_usage_line(session_key)
    if user_line:
        status = status + "\n" + user_line
    # 空串和纯空白都不拼——否则会多出一段空行，白占位置还让前缀比对失准
    extra = (extra_context or "").strip()
    content = (extra + "\n\n" + status) if extra else status
    return {"role": "system", "content": content}


def _user_usage_line(session_key):
    """私聊会话的「该用户今日 token 用量」一行；群聊/网页端返回空串。

    用户 2026-10-05 要求：管理界面能看到的那些数字（总消耗 / 未命中 / 命中 /
    输出 / 命中率）也挂到小小怪自己的状态里，且必须是**动态、放后面**。
    放在状态栏末尾正合适——它每轮都在变，只 miss 自己这一行，不影响前缀缓存。
    """
    key = session_key or ""
    if not key.startswith("private_"):
        return ""
    qq = key[len("private_"):]
    if not qq.isdigit():
        return ""
    try:
        from app import usage as usage_stats
        t = usage_stats.user_totals(qq)
    except Exception:                # 统计挂了不能影响主链路
        return ""
    if not t.get("calls"):
        return ""                    # 今天还没聊过，不必挂一行空账
    return ("user_tokens_today: 总消耗 %d / 命中 %d / 未命中 %d / 输出 %d / "
            "命中率 %.1f%%" % (t["total"], t["hit"], t["miss"], t["output"],
                               t["hit_rate"] * 100))


def tail_tokens(history, extra_context=None, session_key=None):
    """估算尾部那条状态栏（含 extra_context）占多少 token。

    给 memory.save_history 的 reserve 用。这条消息每轮都拼进 prompt、每轮都
    按未命中计费，却从不写回 history，所以本地估算（estimate_messages）看不见
    它——不预留的话，压缩后真实 prompt 会比预算高出一整条尾巴。详见
    memory.trim_window 的 reserve 参数。

    session_key 一并传进来：私聊时状态栏会多挂一行「该用户今日用量」
    （见 _user_usage_line），也算进这条尾巴，否则预留量会偏小。
    """
    from app.memory import estimate_messages

    return estimate_messages([_status_message(history, extra_context,
                                              session_key=session_key)])


# 用户手动中断后写进历史的一条说明。必须留——否则下一轮模型看到自己那条半截
# 回复，会以为话说完了，容易顺着一个已经作废的前提继续往下讲。用 tool_result
# 承载：它不是用户说的话，而是「这一轮被系统中止了」这个事实。
_ABORT_NOTE = "⚠️ 用户手动中断了上一条回复，其内容可能不完整，请以用户的新指示为准。"


def run_agent_stream(user_input, history, provider=None, model=None, pre_tool_results=None,
                     agent_id=None, image=None, cancel_event=None, extra_context=None,
                     image_owners=None, session_key=None, private_chain=None):
    """
    Agent Loop: 生成器版本，逐事件返回
    事件类型: user / assistant / tool_call / tool_result / aborted

    契约：会话消息类事件（user / assistant / tool_result）出流时，那条消息
    已经写进 history。调用方以「事件出流」作为落盘时机，所以这几处一律
    append 在前、yield 在后，不能反过来。reasoning 与 tool_call 不写历史
    （思考内容只出不进；工具调用的结果由随后的 tool_result 承载），不在此列。
    aborted 同样遵守：它出流时那条中断说明已经写进 history。

    改进：
    1. 一次处理多个工具调用
    2. turn 上限 MAX_TURNS 防止无限循环
    3. 异常捕获，保证至少返回回复
    4. provider/model 透传：支持 web 端动态切换模型
    pre_tool_results: 可选，用户输入里直接带的 [[TOOL:...]] 已执行完的结果，
      在进入 LLM 循环前先注入历史，让 LLM 一开始就能看到这些工具结果。
    agent_id: 哪个 agent 在跑。影响两件事——上下文压缩的冷却水位按 agent 分开记；
      工具白名单在此处兜底拦截（system prompt 里不列出是第一道，这里是第二道，
      模型即便硬写出白名单外的工具也不会被执行）。
    image: 可选，本轮随消息一起下发的图片。可以是单个 dataURL 字符串，也可以
      是 dataURL 列表（QQ 一条消息带多张图）。去向由**本轮实际生效的模型**
      决定：有视觉能力的按多模态下发（见 _attach_images，只在第 1 轮），没有
      视觉能力的先过识图转成文字再拼进用户输入。两种情况图片本体都不进
      history——进档的是文本（占位说明或识别结果）。
    cancel_event: 可选，threading.Event，置位表示用户按了「停止」。循环在三个
      检查点收工：① 每轮开头 ② 模型输出结束（半截回复绝不拿去解析工具调用——
      残缺的 JSON 会被当成一次合法调用真执行）③ 每个工具执行前。
      **工具一旦跑起来就只能靠工具内部自己检查**，生图那个轮询循环就是干这个的。
      收工走正常流程：落盘 + 出 aborted 事件，不做任何强制中断，进程和会话
      文件都保持干净。
    image_owners: 可选，与 image 一一对应的发送者昵称列表（QQ 侧传来）。
      只影响没有视觉能力时的识图文字块——把「谁发的图」写进去，模型才知道
      这张图该挂在谁头上。数量对不上（短了或空）时缺的那些退成笼统写法。
    extra_context: 可选，只在这一轮生效的补充上下文（QQ 侧传「群里最近的
      对话」）。挂在末尾那条状态栏消息里、**不写回 history**，所以每轮现取
      现用，不会在历史里重复堆积。详见 _status_message。
    session_key: 可选，这条会话线在 QQ 侧的 key（`private_<QQ>` / `group_<群号>`）。
      **只给上下文压缩用**：压缩掉的老轮次对群会话要顺带转交长期记忆（不然
      群里「以前聊过什么」会越来越薄），而长期记忆是按群存的，得先知道群号。
      网页端不传 → None → 行为与从前一致（不做转交）。
    private_chain: 可选，**用户私有 LLM 渠道链**（2026-10-05）。QQ 侧按私聊号
      取出该用户自己的渠道（见 agents.user_llm_channel）后透传进来：本轮对话
      与识图都优先走他自己的 key，全失败再回落本机公共链。None/[] = 老行为。
    """
    from app.config import MAX_TURNS, provider_vision

    # agent 级模型：调用方没显式指定时，用 agent.json 里配的 provider/model。
    # 放在这一处而不是各个调用点上，是为了让网页端 /api/chat 与 QQ 适配层
    # 都自动吃到这份配置——它们都只调 run_agent_stream，不必各写一遍。
    # 都没配则维持原样（传 None 下去，由 llm 层回退到 .env 的全局默认），
    # 所以老 agent.json 没这两个字段时行为与从前完全一致。
    _acfg = agent_store.agent_config(agent_id)
    if not provider and not model:
        provider = _acfg["provider"] or None
        model = _acfg["model"] or None
    # 上下文预算同理，0 → 传 None，由 memory 回退到 .env 的 CONTEXT_BUDGET。
    # 这样「QQ 群聊省钱、网页端深度任务放开」可以按 agent 各配一个数。
    context_budget = _acfg["context_budget"] or None

    # ─── 图片路由 ────────────────────────────────────
    # 判据是**本轮实际生效的模型**，不是 agent 配置的 provider：网页端的模型
    # 面板能在请求级覆盖模型，降级到别处时配置和实际也会不一致，按配置判会判错。
    #
    # 有视觉 → 图片按多模态原样下发；没有 → 先识图转成文字拼进正文。后者不是
    # "效果更好"，是必需的：火山的纯文本模型收到 base64 不会报错，而是整条
    # 请求挂死（实测 ReadTimeout 卡满 180 秒）。
    images = _as_image_list(image)
    attach_mode = False
    if images:
        eff = get_effective_config(provider, model)
        if provider_vision(eff["provider"], eff["model"]):
            attach_mode = True
        else:
            user_input = _with_vision(user_input, images, image_owners,
                                      agent_id, private_chain=private_chain)

    history.append({"role": "user", "content": user_input})
    yield {"type": "user", "content": user_input}

    for tc in (pre_tool_results or []):
        history.append({
            "role": "tool_result",
            "content": tc["result"],
            "tool_name": tc["name"],
        })
        yield {"type": "tool_result", "name": tc["name"], "result": tc["result"]}

    turn_count = 0
    aborted = False
    # 空回复重试计数：每次 run_agent_stream（一条用户消息）最多换模型重试一次。
    empty_retries = 0
    # 中转站拒答重试计数（2026-12-21）：流里出现网关审核拒答文案时，整条丢弃
    # （不 append、不出流、不落盘），按降级链换下一家重发本轮，只重试一次；
    # 仍拒答就回 _GATEWAY_REFUSAL_REPLY 结束本轮。见 _GATEWAY_REFUSAL_RE。
    refusal_retries = 0
    # 拒答重试时要绕开私有渠道，真正切到公共降级链下一家（deepseek 官方）。
    llm_private_chain = private_chain
    # 生图空头承诺守卫的状态（见 _looks_like_image_promise 的注释）：
    # image_tool_used 记录本轮有没有真调过 generate_image；image_nudged 保证
    # 「退回重来」最多一次，不会无限拦。
    image_tool_used = False
    image_nudged = False
    # 「过程叙述」的兜底暂存（2026-11-01）。一次 run 里模型往往**每轮都写一段
    # 话再调工具**——那些话不是最终答复，全拼进同一条回复就变成「agent 在反复
    # 重做同一件事」（QQ 侧 join 成一条、网页侧连成几个气泡，都很难看）。
    # 所以：跟着工具调用产出的正文只记下来、不出流；整轮要是始终没产出最终
    # 答复（最后一轮只调了工具就收尾），再拿最后这一段兜底，不能一声不吭。
    interim_text = ""
    final_emitted = False
    # 同一次 run 内**已经执行过**的工具调用键（见 _DEDUP_TOOLS / _call_key）。
    # 跨迭代存活、run 结束即丢：下一条用户消息是全新的一次 run，重新放行。
    done_calls = set()
    # 该 agent 有没有生图工具——没有就根本不该触发这道守卫（写作 agent 说
    # 「画着呢」是另一回事，不归这里管）。
    can_generate_image = agent_store.allows_tool(agent_id, "generate_image")
    # 生图前「先查库」门禁的状态（见 _TAGS_GATE_NOTE）。
    # _turn_tools_ok：本轮**真正执行过**的工具名（被门禁/白名单拦下的不算）。
    # _tags_gate_used：只挡一次。模型死活不查时不能把这条消息卡死——宁可
    #   少查一次也要能出图，第二次直接放行并记日志。
    # tags_gate_on：生图前要不要强制先查库（见 _tags_gate_on）。只能画不能查
    #   的 agent 不开这道门，否则每次都挡、永远放不出去。
    _turn_tools_ok = set()
    _tags_gate_used = False
    tags_gate_on = _tags_gate_on(agent_id)
    # 上一轮 LLM 调用的真实用量，供这一轮判断该不该压缩。
    # 初值给空 dict 而不是 None：None 会让 memory 回退去读「当前线程最近一次」，
    # 而 QQ 场景下线程是跨会话复用的，读到的可能是别的群刚留下的数。空 dict
    # 表示「还不知道」，于是第一轮不压缩——首轮本来也没什么可压的。
    last_usage = {}
    while turn_count < MAX_TURNS:
        # 检查点①：轮次边界。拦住"工具连环调用"继续往下走。
        if is_cancelled(cancel_event):
            aborted = True
            break
        turn_count += 1

        try:
            # 裁剪 + 转换为 LLM 格式（tool_result -> user）
            # provider/model 必须显式传：摘要是后台的隐形调用，不传会回退到
            # .env 的全局默认，于是主对话用 agent 配的模型、压缩却打另一家的
            # 额度（实测症状：agent 切到 deepseek 后压缩仍报火山的额度错误）。
            trimmed = trim_history(history, agent_id, usage=last_usage,
                                   budget=context_budget,
                                   provider=provider, model=model,
                                   session_key=session_key,
                                   private_chain=private_chain)
            # 压缩结果必须**原地写回** history（2026-09-30）。
            # trim_history 返回的是新列表；不写回的话它只活在这一轮的局部变量
            # 里，落盘时写的还是压缩前的胖历史 → 下一轮重新压一遍。实测症状：
            # 群里每个「带工具的回合」都白烧一次 13K~18K token 的**全价**摘要
            # 调用（0% 命中）+ 8 秒，09-29 共 94 次 ≥10K、合计 2.08M miss token。
            # 写回之后压缩只发生一次，后续轮次读回来的就是压好的历史。
            # ⚠️ 必须在 _status_message / tail_tokens 之前写回：那两处读 history
            # 算条数与尾巴，读压缩后的数才对得上本轮真正发出去的东西。
            if trimmed is not history:
                history[:] = trimmed
                trimmed = history
            llm_history = _history_for_llm(trimmed)
            # 带图对话（仅当本轮模型有视觉）：第 1 轮把用户消息升级成多模态，
            # 之后轮次不再带图（图片本体始终不在 history 里，历史中只有文本）
            if attach_mode and turn_count == 1:
                _attach_images(llm_history, images)
            # 状态栏追加在尾部，动态变化不毒化前缀缓存
            llm_history.append(_status_message(history, extra_context,
                                               session_key=session_key))
            # 把这条尾巴的大小记到当前线程，供 llm._record_usage 在 [cache]
            # 行里打出来（`尾巴≈N`）。它是每轮必 miss 的部分，等于命中率的
            # 天花板——不记下来，「这轮为什么这么贵」在日志里看不出来。
            try:
                from app import usage as _usage_stats
                _usage_stats.set_tail(tail_tokens(history, extra_context,
                                                  session_key=session_key))
            except Exception:        # 纯展示，绝不能影响主链路
                pass
            # 流式调用：
            # - 思考内容(reasoning)即时下发给前端展示。**只出不进**——绝不写回
            #   history，模型侧要求思考内容不参与后续上下文，写回去还会毒化前缀缓存。
            # - 正文(content)只在本轮累积，等收完再解析工具调用：直接边收边下发
            #   会让 [[TOOL:...]] 标签在页面上闪一下。
            reply_parts = []
            reasoning_chars = 0
            for kind, text in call_llm_stream(llm_history, provider=provider,
                                              model=model, cancel_event=cancel_event,
                                              private_chain=llm_private_chain):
                if kind == "reasoning":
                    reasoning_chars += len(text)
                    yield {"type": "reasoning", "content": text}
                else:
                    reply_parts.append(text)
            reply = "".join(reply_parts)
            # 记下本轮真实用量，下一轮拿它判断该不该压缩
            last_usage = current_usage()

            # 空回复守卫：流「正常结束」但正文一字未吐（偶发，开思维链的
            # deepseek 系最容易犯——reasoning 花完了正文却没动笔）。不拦截的
            # 话这一轮就静默无声，用户看到的是「收到了消息却不回」。
            # 处理：历史不落空 assistant（根本没 append），换降级链下一家重跑
            # 本轮；再空就放弃（用户点了停止的中断不算空回复，走下面的收尾）。
            if not reply.strip() and not is_cancelled(cancel_event):
                meta = current_stream_meta()
                if empty_retries >= 1:
                    log.warning("[llm-empty] 换模型重试后仍空（reasoning=%d字 finish=%s），本轮放弃",
                                reasoning_chars, meta.get("finish_reason"))
                    break
                empty_retries += 1
                cands = candidates(provider, model)
                if len(cands) > 1:
                    nxt = cands[1]
                    log.warning("[llm-empty] 空回复（reasoning=%d字 finish=%s）→ 换 %s/%s 重试",
                                reasoning_chars, meta.get("finish_reason"), nxt[0], nxt[1])
                    provider, model = nxt
                else:
                    log.warning("[llm-empty] 空回复（reasoning=%d字 finish=%s）→ 链上无备选，原模型重试",
                                reasoning_chars, meta.get("finish_reason"))
                continue

            # 中转站拒答守卫（2026-12-21）：
            # 网关审核拒答以英文文案混在正文里到达（见 _GATEWAY_REFUSAL_RE）。
            # 此刻 reply 刚收完、还没 append 也没出流，直接整条丢弃：
            # 不进 history、不落盘、不让用户看到拒答原文。
            # 第一次命中去掉私有渠道，按降级链切到下一家（通常是 deepseek
            # 官方）重发本轮；第二次仍命中的话就回固定提示语并收尾。
            if _GATEWAY_REFUSAL_RE.search(reply):
                log.warning("[llm-refusal] 中转站拒答（第 %d 次，%d 字）%r",
                            refusal_retries + 1, len(reply), reply[:80])
                if refusal_retries >= 1:
                    final_emitted = True
                    history.append({"role": "assistant",
                                    "content": _GATEWAY_REFUSAL_REPLY})
                    yield {"type": "assistant",
                           "content": _GATEWAY_REFUSAL_REPLY}
                    break
                refusal_retries += 1
                cands = candidates(provider, model)
                if len(cands) > 1:
                    provider, model = cands[1]
                    llm_private_chain = None
                    log.warning("[llm-refusal] 丢弃拒答 → 换 %s/%s 重试",
                                provider, model)
                else:
                    log.warning("[llm-refusal] 丢弃拒答 → 链上无备选，原模型重试")
                continue

            history.append({"role": "assistant", "content": reply})

            # 检查点②：模型输出期间被中断。此刻 reply 可能是半截话——含没闭合的
            # [[TOOL:...]] 或残缺 JSON，直接收尾，绝不往下解析工具调用（残缺参数
            # 会被当成一次合法调用真执行，那比不做更糟）。
            if is_cancelled(cancel_event):
                aborted = True
                break

            tool_calls = parse_tool_calls(reply)

            # 每次迭代留一行指纹。同一轮里若某段正文重复出现，看输出指纹能分清
            # 是模型自己抄了上文，还是上游网关把同一份响应重放了两遍（输入指纹
            # 也一样才叫重放）。没有这行，光看落盘数据两边都证不了。
            log.info("[turn] #%d 输入=%d条/%d字 输出=%d字 hash=%s 工具=%s",
                     turn_count, len(llm_history),
                     sum(len(m.get("content") or "") for m in llm_history),
                     len(reply),
                     hashlib.md5(reply.encode("utf-8")).hexdigest()[:8],
                     ",".join(c["name"] for c in tool_calls) or "-")

            # 提取回复正文（去掉所有工具块及其参数）
            reply_text = _strip_tool_blocks(reply).strip()

            # ─── 生图空头承诺守卫 ───────────────────────
            # 说要画、但整轮都没调生图工具 → **这句话不发出去**，塞一条系统
            # 提示让它重来一次；一次为限，第二次照发（不能无限拦）。
            # 开火前先查队列（_session_has_image_activity）：本会话有在途 /
            # 刚出图的任务时，「还在跑、出了自动发」是实话，不是空头承诺。
            if (reply_text and not tool_calls and not image_tool_used
                    and not image_nudged and can_generate_image
                    and _looks_like_image_promise(reply_text)
                    and not _session_has_image_activity(session_key)):
                image_nudged = True
                log.warning("[image-claim] 没调工具却声称在画图，退回重来：%r",
                            reply_text[:60])
                history.append({"role": "tool_result",
                                "content": _IMAGE_CLAIM_NUDGE,
                                "tool_name": "generate_image"})
                yield {"type": "tool_result", "name": "generate_image",
                       "result": _IMAGE_CLAIM_NUDGE}
                continue

            # ─── 「要求画图却只给提示词」守卫 ───────────────
            # 与上面那条的区别：那条管**谎称在画**，这条管**干脆不画、改当顾问**。
            # 2026-10-25 实测原文：「如果你告诉我用哪个模型（NovelAI V3？
            # SDXL？Midjourney？），我可以把 prompt 的 tag 格式再精调一版」——
            # 用户明明说的是「帮我画一张」。
            #
            # 判据里 `"```" in reply_text` 是关键：正常的「报槽位等确认」
            # （人设第二节要求的流程）是几句大白话，**不会用代码块**；
            # 一旦拿 ``` 包一段提示词交付，就是在当顾问，不是在画图。
            # 这样既拦得住跑偏，又不会误伤「这样可以吗」那种正常确认。
            if (reply_text and not tool_calls and not image_tool_used
                    and not image_nudged and can_generate_image
                    and "```" in reply_text
                    and _IMAGE_REQUEST_RE.search(user_input or "")
                    and not _IMAGE_REFUSAL_RE.search(reply_text)
                    and not _session_has_image_activity(session_key)):
                image_nudged = True
                log.warning("[image-action] 明确要求画图却只给提示词，退回重来：%r",
                            reply_text[:60])
                history.append({"role": "tool_result",
                                "content": _IMAGE_ACTION_NUDGE,
                                "tool_name": "generate_image"})
                yield {"type": "tool_result", "name": "generate_image",
                       "result": _IMAGE_ACTION_NUDGE}
                continue

            if reply_text:
                if tool_calls:
                    # 这一轮紧接着要调工具 → 这是过程叙述，不是最终答复。
                    # 只留作兜底，不上屏/不发送（见 interim_text 的注释）。
                    interim_text = reply_text
                else:
                    final_emitted = True
                    yield {"type": "assistant", "content": reply_text}

            if not tool_calls:
                # 无工具调用，结束
                break

            # 依次执行所有工具调用
            # seen_now：**本条 assistant 消息里**已经放行过的调用键。它的作用是把
            # 「同一条消息里发两个一模一样的调用」和「跨迭代又发一遍」分开——
            # 前者可能是用户真要两张，放行；后者才是重复提交，拦下。
            seen_now = set()
            for tool_call in tool_calls:
                # 检查点③：每个工具执行前。一旦工具开始跑（生图最长可达
                # IMAGE_GEN_TIMEOUT），就只剩工具内部自己能检查了。
                if is_cancelled(cancel_event):
                    aborted = True
                    break
                name = tool_call["name"]
                args = tool_call["args"]
                if name == "generate_image":
                    image_tool_used = True
                yield {"type": "tool_call", "name": name, "args": args}

                key = _call_key(name, args)
                # 硬闸：同一次 run 内、**参数完全相同**的调用只执行一次
                # （见 _DEDUP_TOOLS 上面那段注释）。放在白名单之前判——被拦下的
                # 调用根本不该走到执行，也谈不上「可用不可用」。
                if key is not None and key in done_calls and key not in seen_now:
                    log.warning("[dedup] 拦下重复调用 %s（本次 run 内已执行过相同参数）"
                                "——上一轮就提交过了", name)
                    result = _REPEAT_CALL_NOTE
                # 第二道白名单拦截：prompt 里不列出是「看不见」，这里是「调不动」。
                # 少了这一道，「写作 agent 不能用生图」就只是名义上的隔离。
                elif not agent_store.allows_tool(agent_id, name):
                    # 区分「有但被这个 agent 禁了」和「压根没这个工具」。
                    # 后者是小模型在编工具名——2026-10-25 实测：人设里残留
                    # 「NAI 生图助手」字样，模型就真的去调 `nai`（本机根本没
                    # 这个工具，只有 anima_* / vivid / miao 三个渠道）。只回
                    # 一句「不可用」它还会再编，得明确说没这个工具。
                    if name not in _known_tool_names():
                        log.warning("[tool] 模型调用了不存在的工具：%s", name)
                        result = ("没有 %s 这个工具。只能用 system prompt 里 "
                                  "Available Tools 列出的那些，**不要自己编工具名**；"
                                  "画图只有 generate_image 一个入口。" % name)
                    else:
                        result = "该工具在当前 agent 不可用：" + name
                # 生图前门禁：本回合还没查过标签库就先挡一次（见 _TAGS_GATE_NOTE）。
                # 放在白名单之后：不能查库的 agent 压根不该被这道门教育。
                # 改图（source_image）豁免——那时 prompt 只是一句改动指令，
                # 本来就没有可查的画面要素，挡了纯属添乱。
                elif (name == "generate_image" and tags_gate_on
                      and not _tags_gate_used
                      and "search_tags" not in _turn_tools_ok
                      and not args.get("source_image")):
                    _tags_gate_used = True
                    log.warning("[tags-gate] 生图前没查库，拦下一次，提示模型先 search_tags")
                    result = _TAGS_GATE_NOTE
                else:
                    if key is not None:
                        done_calls.add(key)
                    result = execute_tool(name, args)
                    _turn_tools_ok.add(name)
                if key is not None:
                    seen_now.add(key)
                # 先入历史再出流：调用方把「事件出流」当作落盘时机，
                # 顺序反了这条就赶不上落盘（客户端中断时尤其明显）。
                # 用 tool_result role 存储，便于前端区分展示
                history.append({
                    "role": "tool_result",
                    "content": result,
                    "tool_name": name
                })
                yield {"type": "tool_result", "name": name, "result": result}

            if aborted:
                break

            # 循环继续 → 执行完所有工具 → LLM 再思考一次
            if tool_calls:
                continue

            # 无工具 → break
            break

        except Exception as e:
            # 中断期间冒出来的异常（上游连接被关、读取被打断）不是"执行出错"，
            # 报给用户没有意义，按中断收尾。
            if is_cancelled(cancel_event):
                aborted = True
                break
            # 异常捕获：至少返回错误，不要断循环。
            # 文案交给 _error_reply：额度耗尽要明确告诉用户去切模型，而不是
            # 丢一句"出错了"让人去翻日志。
            final_emitted = True
            yield {"type": "assistant", "content": _error_reply(e)}
            break

    # 兜底：整轮没产出任何「最终答复」时（例如最后一轮只调了工具就收尾、
    # 或空回复重试耗尽），把最后一段过程叙述发出去，别让用户一个字都收不到。
    if not final_emitted and interim_text:
        final_emitted = True
        yield {"type": "assistant", "content": interim_text}

    if aborted:
        # 中断也走正常收尾：先把说明写进历史再出流（调用方以事件出流为落盘时机）
        history.append({
            "role": "tool_result",
            "content": _ABORT_NOTE,
            "tool_name": "user_cancel",
        })
        yield {"type": "aborted", "content": _ABORT_NOTE}
        return

    if turn_count >= MAX_TURNS:
        yield {"type": "assistant", "content": f"⚠️ 已达到最大轮次限制 ({MAX_TURNS} 轮)，请继续提问。"}
