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
