# -*- coding: utf-8 -*-
"""「生图前必须先查库」这条规矩，到底靠什么保证。

背景（2026-10-25）：人设第四节、_TOOL_HINTS、generate_image 工具描述里
一共写了 4 处「先查库」，拿真模型探针跑下来——**一次都没查**，直接调
generate_image，还顺手塞 negative_prompt / steps / cfg_scale 这些本工具
根本没有的参数。小模型对祈使句的遵循度就是这么低，所以改成执行层硬挡。

本文件钉四件事：
  1. 门禁拦得住，且只拦一次（不能把一条消息卡死）
  2. 查过库就放行；改图（source_image）豁免
  3. DSML 格式的工具调用能被解析（不解析就等于模型没调工具）
  4. 标签库按分隔符归一后能查到（`silver hair` ↔ `silver_hair`）

口径：只钉标识符和次数，不钉文案措辞。
"""

import json
import unittest
from unittest import mock

import app.agent as agent
import app.config as config
from app.tools.registry import _drop_undeclared


class _ScriptedLLM:
    """按脚本依次产出回复，模拟 call_llm_stream 的 (kind, text) 契约。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def __call__(self, messages, **kwargs):
        self.calls += 1
        if not self.replies:
            yield "content", "（脚本已用尽）"
            return
        item = self.replies.pop(0)
        yield "content", item


def _block(name, **args):
    return "[[TOOL:%s]]%s[[/TOOL]]" % (name, json.dumps(args))


class _GateBase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(agent, "trim_history",
                              lambda h, agent_id=None, **kw: h)
        p.start()
        self.addCleanup(p.stop)
        self.executed = []

        def _fake_exec(name, args):
            self.executed.append((name, args))
            return "工具结果:" + name

        p = mock.patch.object(agent, "execute_tool", _fake_exec)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(config, "MAX_TURNS", 10)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(agent.agent_store, "allows_tool",
                              lambda aid, name: True)
        p.start()
        self.addCleanup(p.stop)
        self.history = []

    def _run(self, replies, ask="画一张银发女生"):
        fake = _ScriptedLLM(replies)
        p = mock.patch.object(agent, "call_llm_stream", fake)
        p.start()
        self.addCleanup(p.stop)
        return list(agent.run_agent_stream(ask, self.history, agent_id="qq"))

    def _names(self):
        return [n for n, _a in self.executed]


class TagsGateTest(_GateBase):
    def test_image_without_searching_is_blocked(self):
        """没查库直接生图 → 不执行，回执要提到 search_tags。"""
        self._run([_block("generate_image", prompt="1girl"), "好的"])
        self.assertNotIn("generate_image", self._names())
        results = [h for h in self.history if h.get("role") == "tool_result"]
        self.assertTrue(results)
        self.assertIn("search_tags", results[0]["content"])

    def test_searching_first_lets_the_image_through(self):
        """先查库再生图 → 都执行。"""
        self._run([
            _block("generate_image", prompt="1girl"),
            _block("search_tags", query="长发"),
            _block("generate_image", prompt="1girl, long hair"),
            "画好了",
        ])
        names = self._names()
        self.assertIn("search_tags", names)
        self.assertEqual(names.count("generate_image"), 1,
                         "查过库之后那张图应该放行，且只放行一次")

    def test_gate_only_blocks_once(self):
        """模型死活不查库也不能把消息卡死：第二次直接放行。"""
        self._run([
            _block("generate_image", prompt="1girl"),
            _block("generate_image", prompt="1girl, solo"),
            "画好了",
        ])
        self.assertEqual(self._names().count("generate_image"), 1)

    def test_editing_an_image_is_exempt(self):
        """改图（source_image）没有可查的画面要素，不该被挡。"""
        self._run([_block("generate_image", prompt="换成红裙子", source_image=1),
                   "改好了"])
        self.assertIn("generate_image", self._names())

    def test_agent_without_search_tags_has_no_gate(self):
        """只能画、不能查库的 agent 不能设这道门，否则永远放不出去。"""
        with mock.patch.object(agent, "_tags_gate_on", lambda _aid: False):
            self._run([_block("generate_image", prompt="1girl"), "画好了"])
        self.assertIn("generate_image", self._names())

    def test_search_tags_from_another_turn_does_not_count(self):
        """上一次 run 查过库不算数——作用域是一次 run。"""
        self._run([_block("search_tags", query="长发"), "查到了"])
        self.executed.clear()
        self._run([_block("generate_image", prompt="1girl"), "画好了"])
        self.assertNotIn("generate_image", self._names())


class DsmlParsingTest(unittest.TestCase):
    """DeepSeek 的 DSML 文本格式。

    实测（2026-10-25）：模型有时不走 [[TOOL:...]]，而是吐
    `<｜｜DSML｜｜ invoke name="generate_image">`。不解析的话工具调用整块
    丢失，用户看到的是一屏乱码标签，还会以为「它没调工具」。
    """

    FULL = (
        "<｜｜DSML｜｜ calls>\n"
        '<｜｜DSML｜｜ invoke name="generate_image">\n'
        '<｜｜DSML｜｜ parameter name="prompt" string="true">1girl, silver hair'
        "</｜｜DSML｜｜ parameter>\n"
        '<｜｜DSML｜｜ parameter name="skill" string="true">anima_clear'
        "</｜｜DSML｜｜ parameter>\n"
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )

    def test_parses_name_and_args(self):
        got = agent.parse_tool_calls(self.FULL)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["name"], "generate_image")
        self.assertEqual(got[0]["args"]["prompt"], "1girl, silver hair")
        self.assertEqual(got[0]["args"]["skill"], "anima_clear")

    def test_accepts_ascii_pipes(self):
        raw = ('<||DSML|| invoke name="search_tags">'
               '<||DSML|| parameter name="query" string="true">长发'
               "</||DSML|| parameter></||DSML|| invoke>")
        got = agent.parse_tool_calls(raw)
        self.assertEqual(got[0]["name"], "search_tags")
        self.assertEqual(got[0]["args"]["query"], "长发")

    def test_dsml_is_stripped_from_the_visible_text(self):
        """剥块后不能把 DSML 标签留在正文里发给用户。"""
        self.assertEqual(agent._strip_tool_blocks(self.FULL).strip(), "")

    def test_accepts_single_fullwidth_pipe(self):
        """实测 2026-12-22：模型吐过单竖线版本，此前不匹配被当正文发给用户。"""
        LT, GT = chr(60), chr(62)
        raw = (LT + "｜DSML｜ calls" + GT + "\n"
               + LT + '｜DSML｜ invoke name="search_tags"' + GT + "\n"
               + LT + '｜DSML｜ parameter name="query" string="true"' + GT
               + "blue hair"
               + LT + "/｜DSML｜ parameter" + GT + "\n"
               + LT + "/｜DSML｜ invoke" + GT + "\n"
               + LT + "/｜DSML｜ calls" + GT)
        got = agent.parse_tool_calls(raw)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["name"], "search_tags")
        self.assertEqual(got[0]["args"]["query"], "blue hair")
        self.assertEqual(agent._strip_tool_blocks(raw).strip(), "")

    def test_plain_text_is_untouched(self):
        self.assertEqual(agent._strip_tool_blocks("今天天气不错"), "今天天气不错")
        self.assertEqual(agent.parse_tool_calls("今天天气不错"), [])


class SearchTagsNormalizeTest(unittest.TestCase):
    """分隔符归一：库里是 `silver_hair`，prompt 里写 `silver hair`。

    不归一的话模型按 prompt 的写法查，一律零命中——实测「silver hair」
    「blue eyes」「white dress」三个全都没命中，白查十几轮。
    """

    def test_space_query_hits_underscore_tag(self):
        from app.tools.normal.search_tags import search_tags
        out = search_tags("long hair")
        self.assertIn("long_hair", out)
        self.assertNotIn("没有命中", out)

    def test_chinese_still_works(self):
        from app.tools.normal.search_tags import search_tags
        out = search_tags("长发")
        self.assertIn("命中", out)
        self.assertNotIn("没有命中", out)


class UndeclaredArgsTest(unittest.TestCase):
    """模型乱传参数不能把整个工具搞挂。

    实测：调 generate_image 时塞 negative_prompt / width / steps / cfg_scale
    / sampler（SD WebUI 的习惯），而本工具只有 prompt / skill / lora /
    source_image / seed。原样 **kwargs 透传会 TypeError，被兜成
    「工具执行失败」——用户看到的是「画不出来」。
    """

    TOOL = {"name": "t", "parameters": {"properties": {"prompt": {}, "skill": {}}}}

    def test_undeclared_keys_are_dropped(self):
        got = _drop_undeclared(self.TOOL, {"prompt": "x", "negative_prompt": "y",
                                          "steps": 28})
        self.assertEqual(got, {"prompt": "x"})

    def test_declared_keys_survive(self):
        got = _drop_undeclared(self.TOOL, {"prompt": "x", "skill": "miao"})
        self.assertEqual(got, {"prompt": "x", "skill": "miao"})

    def test_tool_without_schema_is_untouched(self):
        got = _drop_undeclared({"name": "t"}, {"a": 1})
        self.assertEqual(got, {"a": 1})

    def test_execute_tool_actually_uses_the_filter(self):
        """接线测试：只测 _drop_undeclared 抓不到「execute_tool 没接上它」。

        2026-10-06 踩过一次同类的坑（工具注册了、提示词也写了，但没接线，
        等于白做），所以这条必须从 execute_tool 这个真实入口打进去。
        """
        from app.tools import registry
        called = {}

        def _fn(**kw):
            called.update(kw)
            return "ok"

        registry.TOOLS.append({"name": "_probe_t", "function": _fn,
                               "parameters": {"properties": {"a": {}}}})
        try:
            registry.execute_tool("_probe_t", {"a": 1, "b": 2})
        finally:
            registry.TOOLS.pop()
        self.assertEqual(called, {"a": 1})


class NameArgsFormatTest(unittest.TestCase):
    """第三种变体：`<tool_call>` + `name: x` + `arguments: {json}`。

    实测（2026-10-25，第二次探针）：
        <tool_call>
        name: nai
        arguments: { "prompt": "...", "steps": 28 }
        </tool_call>
    既不是 [[TOOL:]] 也不是 <function=...>，也不是 DSML。不认这种，
    整块留在正文里，用户看到的就是一段像 JSON 的乱码。
    """

    RAW = (
        "我来帮你画这张。\n\n"
        "<tool_call>\n"
        "name: generate_image\n"
        'arguments: {\n  "prompt": "1girl, silver hair",\n  "steps": 28\n}\n'
        "</tool_call>\n\n"
        "出图后可以告诉我。"
    )

    def test_parses_name_and_arguments(self):
        got = agent.parse_tool_calls(self.RAW)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["name"], "generate_image")
        self.assertEqual(got[0]["args"]["prompt"], "1girl, silver hair")
        self.assertEqual(got[0]["args"]["steps"], 28)

    def test_block_is_stripped_from_the_visible_text(self):
        out = agent._strip_tool_blocks(self.RAW)
        self.assertNotIn("tool_call", out)
        self.assertNotIn("arguments", out)
        self.assertIn("我来帮你画这张", out)
        self.assertIn("出图后可以告诉我", out)

    def test_does_not_break_the_function_style_block(self):
        """`<tool_call><function=...>` 是老格式，不能被新解析器抢走。"""
        raw = ('<tool_call><function=generate_image>'
               "<parameter=prompt>1girl</parameter></function></tool_call>")
        got = agent.parse_tool_calls(raw)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["name"], "generate_image")
        self.assertEqual(got[0]["args"]["prompt"], "1girl")

    def test_parameter_name_is_not_mistaken_for_tool_name(self):
        """`<parameter name="prompt">` 里也有 name，不能当成工具名。"""
        raw = ('<tool_call>\n<function=generate_image>\n'
               '<parameter name="prompt">1girl</parameter>\n'
               "</function>\n</tool_call>")
        got = agent.parse_tool_calls(raw)
        self.assertEqual([c["name"] for c in got], ["generate_image"])

    def test_unclosed_blocks_are_all_parsed(self):
        """只开不闭、连着写好几个——2026-10-25 探针实测原文。

        ```
        <tool_call>
        {"name": "search_tags", "arguments": {"query": "银发"}}
        <tool_call>
        {"name": "search_tags", "arguments": {"query": "蓝眼"}}
        ```
        六个 `<tool_call>`、零个闭合。按成对标签切的话一个都解析不到，
        模型就会「查库 0 次」然后整段乱码发给用户。
        """
        raw = "\n".join('<tool_call>\n{"name": "search_tags", '
                        '"arguments": {"query": "q%d"}}' % i for i in range(3))
        got = agent.parse_tool_calls(raw)
        self.assertEqual([c["args"]["query"] for c in got], ["q0", "q1", "q2"])
        self.assertEqual(agent._strip_tool_blocks(raw).strip(), "")

    def test_plain_text_is_not_touched(self):
        self.assertEqual(agent.parse_tool_calls("今天天气不错"), [])
        self.assertEqual(agent._strip_tool_blocks("今天天气不错"), "今天天气不错")

    def test_json_block_with_mcp_prefix(self):
        """第四种变体：块内是纯 JSON，工具名还带 MCP 前缀。

        实测原文：`{"name": "mcp__tools__nai_generate", "arguments": {...}}`。
        不剥前缀的话，连 `mcp__tools__generate_image` 都会被白名单拦掉——
        名字对不上，模型却以为自己调对了。
        """
        raw = ('<tool_call>\n{"name": "mcp__tools__generate_image", '
               '"arguments": {"prompt": "1girl"}}\n</tool_call>')
        got = agent.parse_tool_calls(raw)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["name"], "generate_image")
        self.assertEqual(got[0]["args"]["prompt"], "1girl")

    def test_json_block_with_unknown_tool_keeps_raw_name(self):
        """不存在的工具要原样透出，好让执行层回一句「没有这个工具」。"""
        raw = ('<tool_call>\n{"name": "mcp__tools__nai_generate", '
               '"arguments": {"prompt": "1girl"}}\n</tool_call>')
        got = agent.parse_tool_calls(raw)
        self.assertEqual(got[0]["name"], "nai_generate")


class MissingRequiredArgsTest(unittest.TestCase):
    """缺必填参数要回一句模型看得懂的话。

    实测（2026-10-25）：模型连发 6 次 `search_tags`，`arguments` 全是 `{}`，
    拿到的是 `missing 1 required positional argument: 'query'` —— 一句 Python
    报错。模型看不懂，只会继续瞎试。
    """

    def test_missing_query_says_what_to_give(self):
        from app.tools.registry import execute_tool
        out = execute_tool("search_tags", {})
        self.assertIn("参数不全", out)
        self.assertIn("query", out)
        self.assertNotIn("positional argument", out)

    def test_missing_prompt_does_not_dump_the_whole_description(self):
        """prompt 的描述有几百字，全塞回执会把上下文顶爆。"""
        from app.tools.registry import execute_tool
        out = execute_tool("generate_image", {})
        self.assertIn("参数不全", out)
        self.assertLess(len(out), 300)

    def test_required_args_present_goes_through(self):
        from app.tools.registry import execute_tool
        out = execute_tool("search_tags", {"query": "长发"})
        self.assertNotIn("参数不全", out)


class QualityTagsTest(unittest.TestCase):
    """质量词兜底：18 个渠道模板全都没内置质量词。

    anima 系是 `@kibro, __MULTI_PROMPTS__`，miao 只有睫毛细节，vivid 只有
    画师串——模型不写就真没有。实测大约一半轮次会漏，漏了不报错、只是出图
    发素，属于最难发现的退化。
    """

    def test_adds_prefix_when_missing(self):
        from app.tools.normal.generate_image import _ensure_quality_tags
        self.assertEqual(_ensure_quality_tags("1girl, silver hair"),
                         "masterpiece, best quality, 1girl, silver hair")

    def test_keeps_prompt_that_already_has_it(self):
        from app.tools.normal.generate_image import _ensure_quality_tags
        p = "masterpiece, best quality, 1girl"
        self.assertEqual(_ensure_quality_tags(p), p)

    def test_score_7_counts_as_quality(self):
        from app.tools.normal.generate_image import _ensure_quality_tags
        p = "score_7, 1girl"
        self.assertEqual(_ensure_quality_tags(p), p)

    def test_absurdres_alone_does_not_count(self):
        """NAI 那套的词不算官方质量词，不能因为写了它就不补。"""
        from app.tools.normal.generate_image import _ensure_quality_tags
        got = _ensure_quality_tags("very aesthetic, absurdres, 1girl")
        self.assertTrue(got.startswith("masterpiece, best quality"))

    def test_empty_prompt_still_gets_tags(self):
        from app.tools.normal.generate_image import _ensure_quality_tags
        self.assertEqual(_ensure_quality_tags(""), "masterpiece, best quality")

    def test_generate_image_actually_calls_it(self):
        """接线测试：只测 _ensure_quality_tags 抓不到「调用点被删了」。

        2026-10-25 的 mutation check 就是这么漏的——函数还在、测试还绿，
        但 _generate_image 里那行调用没了，等于白兜。
        这里拦在 enqueue 之前，直接看交给 ComfyUI 的工作流里有没有质量词。
        """
        from app import image_jobs
        from app.tools.normal import generate_image as gi

        captured = {}

        class _Job:
            tag = "#1"

            def wait(self):
                return {"outputs": {}}

        def _fake_enqueue(target, target_id, workflow, skill, **kw):
            captured["wf"] = workflow
            return _Job(), None

        with mock.patch.object(image_jobs, "comfy_alive", lambda: True), \
             mock.patch.object(image_jobs, "find_pending_duplicate",
                               lambda *a, **k: None), \
             mock.patch.object(image_jobs, "enqueue", _fake_enqueue), \
             mock.patch.object(gi, "_charge_quota", lambda *a: ""), \
             mock.patch.object(gi, "_send_submit_notice", lambda *a, **k: None):
            gi._generate_image("1girl, silver hair", skill="anima_clear")

        self.assertIn("wf", captured, "没走到 enqueue，用例前提不成立")
        text = json.dumps(captured["wf"])
        self.assertIn("masterpiece", text)
        self.assertIn("best quality", text)


class PersonaHasNoStaleChannelTest(unittest.TestCase):
    """人设里不能再有「NAI 生图助手」这种死指令。

    实测：人设第一句写着「anime / NAI 生图助手」，模型就真去调 `nai` /
    `nai_generate` —— 本机根本没有这两个工具，只有 anima_* / vivid / miao
    三个渠道。这不是措辞问题，是它会直接把请求发到一个不存在的工具上。
    """

    def setUp(self):
        import os
        from app.config import BASE_DIR
        path = os.path.join(BASE_DIR, "agents", "qq", "prompt.md")
        with open(path, encoding="utf-8") as f:
            self.text = f.read()

    def test_does_not_claim_to_be_a_nai_bot(self):
        self.assertNotIn("NAI 生图助手", self.text)

    def test_says_nai_does_not_exist(self):
        self.assertIn("没有 nai 这个工具", self.text)

    def test_counts_searching_as_one_of_its_jobs(self):
        self.assertIn("查标签库", self.text)


if __name__ == "__main__":
    unittest.main()
