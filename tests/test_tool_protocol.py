# -*- coding: utf-8 -*-
"""工具调用协议解析测试（app/agent.py）。

这是整个 Agent 的"协议层"，也是最少见、最容易被改坏的一层——为了让
本地小模型（会漏 `TOOL:` 前缀、大小写乱写、冒号后加空格）也能用，
这里刻意做了宽容解析。下面把这些宽容规则逐条钉死。

覆盖：
- parse_tool_calls：标准/简写/大小写/空白/缺关闭标签/多调用/非 JSON 参数
- 畸形形态容错：尖括号开头（<TOOL:x]]）、<tool_call> 外壳——2026-09-29 从
  233的粉丝群实测抓到的，8 次工具调用因此漏成正文发到群里
- Anthropic 式 XML（<function=name><parameter=k>v</parameter></function>）——
  2026-09-29 从清酒瓶子的私聊实测抓到的，84 次工具调用因此没执行、整段
  XML 连着提示词发进了聊天
- _strip_tool_blocks：剥离工具块但保留正文
- _history_for_llm：内部 tool_result -> LLM 的 user role 转换
"""

import unittest

from app.features.chat.agent import (parse_tool_calls, _strip_tool_blocks, _history_for_llm,
                       _iter_tool_tags)


class ParseToolCallsTest(unittest.TestCase):
    def test_standard_form(self):
        self.assertEqual(parse_tool_calls('[[TOOL:list_skills]][[/TOOL]]'),
                         [{"name": "list_skills", "args": {}}])

    def test_json_args(self):
        text = '[[TOOL:read_file]]{"skill_name": "sun", "filename": "skill.md"}[[/TOOL]]'
        calls = parse_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(calls[0]["args"],
                         {"skill_name": "sun", "filename": "skill.md"})

    def test_nested_braces_in_args(self):
        text = '[[TOOL:ingest_kb]]{"entries": [{"id": "a"}]}[[/TOOL]]'
        self.assertEqual(parse_tool_calls(text)[0]["args"],
                         {"entries": [{"id": "a"}]})

    def test_whitespace_after_colon(self):
        self.assertEqual(parse_tool_calls('[[TOOL: list_skills]]')[0]["name"],
                         "list_skills")
        self.assertEqual(parse_tool_calls('[[TOOL :list_skills]]')[0]["name"],
                         "list_skills")

    def test_uppercase_name_normalized_to_registry(self):
        self.assertEqual(parse_tool_calls('[[TOOL:LIST_SKILLS]]')[0]["name"],
                         "list_skills")

    def test_missing_closing_tag(self):
        self.assertEqual(parse_tool_calls('[[TOOL:list_skills]]')[0]["name"],
                         "list_skills")

    def test_short_form_recognized_when_name_known(self):
        # 小模型常见写法：省略 TOOL: 前缀，但名字能命中注册表 → 认
        self.assertEqual(parse_tool_calls('[[list_skills]]')[0]["name"],
                         "list_skills")

    def test_short_form_unknown_is_ignored(self):
        # 未命中注册表又没前缀 → 当作正文标记，不能误判成工具
        self.assertEqual(parse_tool_calls('这是一段 [[note]] 正文'), [])

    def test_unknown_name_with_prefix_is_kept(self):
        # 带前缀但工具不存在 → 保留，交给执行层报"未知工具"
        calls = parse_tool_calls('[[TOOL:ghost_tool]]{}')
        self.assertEqual([c["name"] for c in calls], ["ghost_tool"])

    def test_multiple_calls_in_one_reply(self):
        text = '先看看\n[[TOOL:list_skills]][[/TOOL]]\n[[TOOL:get_time]][[/TOOL]]'
        self.assertEqual([c["name"] for c in parse_tool_calls(text)],
                         ["list_skills", "get_time"])

    def test_non_json_args_fall_back_to_raw(self):
        calls = parse_tool_calls('[[TOOL:read_file]]{not json}')
        self.assertEqual(calls[0]["args"], {"raw": "{not json}"})

    def test_closing_tag_is_not_a_tool_call(self):
        self.assertEqual(parse_tool_calls('[[/TOOL]]'), [])

    def test_empty_inputs(self):
        self.assertEqual(parse_tool_calls(''), [])
        self.assertEqual(parse_tool_calls(None), [])


class IterToolTagsTest(unittest.TestCase):
    def test_yields_match_and_normalized_name(self):
        tags = list(_iter_tool_tags('[[TOOL:LIST_SKILLS]]'))
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0][1], "list_skills")

    def test_prefix_is_case_insensitive(self):
        tags = list(_iter_tool_tags('[[tool:list_skills]]'))
        self.assertEqual(tags[0][1], "list_skills")


class MalformedFormTest(unittest.TestCase):
    """模型偶尔吐出的畸形形态（2026-09-29 真机取证）。

    样本来自 233的粉丝群会话文件：368 次工具调用里 8 次写成
    `<tool_call><TOOL:name]]{json}[[/TOOL]]`——闭合那半是对的，只有开头把
    `[[` 写成了 `<`，还多套了一层 `<tool_call>`。整块因为不匹配被当正文
    发进群里，群友直接看到工具源码。
    """

    def test_angle_bracket_opening_accepted(self):
        self.assertEqual(parse_tool_calls('<TOOL:list_skills]]'),
                         [{"name": "list_skills", "args": {}}])

    def test_real_leaked_sample_parses(self):
        # 逐字取自群里那条泄漏消息
        text = '<tool_call><TOOL:send_sticker]]{"nums": "11"}[[/TOOL]]'
        calls = parse_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "send_sticker")
        self.assertEqual(calls[0]["args"], {"nums": "11"})

    def test_angle_opening_with_json_args(self):
        calls = parse_tool_calls('<TOOL:generate_image]]{"prompt": "x"}[[/TOOL]]')
        self.assertEqual(calls[0]["name"], "generate_image")
        self.assertEqual(calls[0]["args"], {"prompt": "x"})

    def test_bare_angle_form_needs_registry_hit(self):
        # 无 TOOL: 前缀时仍要求名字命中注册表，正文里的 <note]] 不能误判
        self.assertEqual(parse_tool_calls('正文 <note]] 标记'), [])

    def test_angle_closing_alone_is_not_a_call(self):
        self.assertEqual(parse_tool_calls('</TOOL]]'), [])
        self.assertEqual(parse_tool_calls('<TOOL]]'), [])

    def test_strip_swallows_wrapper_and_block(self):
        text = '<tool_call><TOOL:send_sticker]]{"nums": "11"}[[/TOOL]]'
        self.assertEqual(_strip_tool_blocks(text).strip(), '')

    def test_strip_swallows_wrapper_before_standard_tag(self):
        # 另一种变体：标签本身是对的，只是外面多套了壳
        out = _strip_tool_blocks('我来查一下 <tool_call>[[TOOL:list_skills]][[/TOOL]]')
        self.assertIn("我来查一下", out)
        self.assertNotIn("tool_call", out)
        self.assertNotIn("TOOL:", out)

    def test_strip_swallows_closing_wrapper(self):
        out = _strip_tool_blocks('[[TOOL:get_time]][[/TOOL]]</tool_call> 好了')
        self.assertNotIn("tool_call", out)
        self.assertIn("好了", out)

    def test_plain_angle_brackets_in_prose_untouched(self):
        text = '条件 a < b 且 c > d，就这样'
        self.assertEqual(_strip_tool_blocks(text), text)
        self.assertEqual(parse_tool_calls(text), [])


class AnthropicXmlFormTest(unittest.TestCase):
    """Anthropic 式 XML 工具调用（2026-09-29 真机取证）。

    走 Anthropic 兼容端点的模型（mimo / doubao）会把工具调用吐成自己的原生
    格式，通篇没有 `]]`，老解析器一个字符都匹配不上 —— 结果是**工具没执行、
    整段 XML 连着提示词原样发进聊天**。日志里 84 条「发送 -> …<tool_call>」，
    83 条出自 mimo-v2.6-flash，而且每一条所在的那一轮 `工具=-`。

    下面的样本逐字取自清酒瓶子的私聊会话文件
    （agents/qq/sessions/private_546587874.jsonl）。

    ⚠️ 样本里出现的 `skill=anima_2` 是**当时真实发出来的内容**，`anima_2` 这个
    渠道后来已删除。**别把它「顺手改成 anima」**——一改就不再是逐字取证，这些
    用例是靠「原文长什么样」立住的，不是靠渠道名。
    """

    def test_real_leaked_generate_image(self):
        text = ('队列空着 跑一张<tool_call><function=generate_image>'
                '<parameter=prompt>anime illustration, young woman with pink '
                'twintails, masterpiece</parameter>'
                '<parameter=skill>anima_2</parameter></function></tool_call>')
        calls = parse_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "generate_image")
        self.assertEqual(calls[0]["args"]["skill"], "anima_2")
        self.assertTrue(
            calls[0]["args"]["prompt"].startswith("anime illustration"))

    def test_real_leaked_multi_param_chinese(self):
        text = ('这轮就是二采画的<tool_call><function=memory_save>'
                '<parameter=content>用户生图默认偏好：使用 anima_2（双底模二采）'
                '作为默认生图渠道，除非另有指定。</parameter>'
                '<parameter=tags>生图,偏好,anima_2</parameter>'
                '<parameter=note>用户表示自己默认二采</parameter>'
                '</function></tool_call>')
        args = parse_tool_calls(text)[0]["args"]
        self.assertEqual(args["tags"], "生图,偏好,anima_2")
        self.assertEqual(args["note"], "用户表示自己默认二采")
        self.assertIn("anima_2", args["content"])

    def test_real_leaked_no_parameter(self):
        calls = parse_tool_calls(
            '<tool_call><function=memory_list></function></tool_call>')
        self.assertEqual(calls, [{"name": "memory_list", "args": {}}])

    def test_stray_quote_after_parameter_name(self):
        # 实测畸形：<parameter=nums">50</parameter>
        text = ('笑死 这图给你供上了<tool_call><function=send_sticker>'
                '<parameter=nums">50</parameter></function></tool_call>')
        self.assertEqual(parse_tool_calls(text)[0]["args"], {"nums": "50"})

    def test_deepseek_dsml_form(self):
        # 2026-12-23 私聊 1379675234 实测：模型吐出 DeepSeek 原生 DSML 标签，
        # 竖线是全角 U+FF5C，参数标签还带 string="true" 属性。
        text = ('\n\n<｜｜DSML｜｜ calls>\n'
                '<｜｜DSML｜｜ invoke name="generate_image">\n'
                '<｜｜DSML｜｜ parameter name="prompt" string="true">a cat</｜｜DSML｜｜ parameter>\n'
                '<｜｜DSML｜｜ parameter name="skill" string="true">sty-qinggan</｜｜DSML｜｜ parameter>\n'
                '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>')
        calls = parse_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "generate_image")
        self.assertEqual(calls[0]["args"],
                         {"prompt": "a cat", "skill": "sty-qinggan"})
        self.assertEqual(_strip_tool_blocks(text).strip(), "")

    def test_canonical_invoke_form(self):
        text = ('<tool_call><invoke name="generate_image">'
                '<parameter name="prompt">a cat</parameter></invoke></tool_call>')
        self.assertEqual(
            parse_tool_calls(text),
            [{"name": "generate_image", "args": {"prompt": "a cat"}}])

    def test_name_case_normalized(self):
        calls = parse_tool_calls('<function=GENERATE_IMAGE>'
                                 '<parameter=prompt>x</parameter></function>')
        self.assertEqual(calls[0]["name"], "generate_image")

    def test_bare_function_without_wrapper(self):
        # 不带 <tool_call> 壳也要认（两种都实测出现过）
        calls = parse_tool_calls('<function=generate_image>'
                                 '<parameter=prompt>x</parameter></function>')
        self.assertEqual(calls[0]["args"], {"prompt": "x"})

    def test_multiple_calls_keep_order(self):
        text = ('先查后画<tool_call><function=queue_status></function></tool_call>'
                '<tool_call><function=generate_image><parameter=prompt>x'
                '</parameter></function></tool_call>')
        self.assertEqual([c["name"] for c in parse_tool_calls(text)],
                         ["queue_status", "generate_image"])

    def test_strip_removes_xml_and_wrapper(self):
        text = ('队列空着 跑一张<tool_call><function=generate_image>'
                '<parameter=prompt>a very long prompt here</parameter>'
                '<parameter=skill>anima_2</parameter></function></tool_call>')
        self.assertEqual(_strip_tool_blocks(text).strip(), "队列空着 跑一张")

    def test_strip_leaves_no_xml_behind(self):
        """剥块之后一个字都不该剩 —— 剩了就是又一次「把源码发进群」。"""
        samples = [
            '<tool_call><function=memory_list></function></tool_call>',
            '前<tool_call><function=send_sticker><parameter=nums>3'
            '</parameter></function></tool_call>后',
            '<function=generate_image><parameter=prompt>x</parameter></function>',
        ]
        for text in samples:
            out = _strip_tool_blocks(text)
            for marker in ("tool_call", "function=", "parameter"):
                self.assertNotIn(marker, out,
                                 "%r 里还留着 %s" % (text, marker))

    def test_prose_angle_brackets_untouched(self):
        text = '条件 a < b 且 c > d，就这样'
        self.assertEqual(_strip_tool_blocks(text), text)
        self.assertEqual(parse_tool_calls(text), [])

    def test_mixed_families_in_one_reply(self):
        """两族混用（真实出现过：<tool_call> 壳套着 [[TOOL:...]]）。"""
        text = '<tool_call><TOOL:send_sticker]]{"nums": "11"}[[/TOOL]]'
        self.assertEqual(parse_tool_calls(text),
                         [{"name": "send_sticker", "args": {"nums": "11"}}])
        self.assertEqual(_strip_tool_blocks(text).strip(), '')


class StripToolBlocksTest(unittest.TestCase):
    def test_removes_block_but_keeps_prose(self):
        text = '我来查一下。\n[[TOOL:get_time]][[/TOOL]]\n稍等。'
        out = _strip_tool_blocks(text)
        self.assertNotIn("TOOL:", out)
        self.assertIn("我来查一下。", out)
        self.assertIn("稍等。", out)

    def test_removes_json_args_too(self):
        text = 'ok [[TOOL:read_file]]{"skill_name": "a", "filename": "b.md"}[[/TOOL]] done'
        out = _strip_tool_blocks(text)
        self.assertNotIn("read_file", out)
        self.assertNotIn("filename", out)
        self.assertIn("ok", out)
        self.assertIn("done", out)

    def test_removes_short_form(self):
        out = _strip_tool_blocks('看 [[list_skills]]')
        self.assertNotIn("list_skills", out)
        self.assertIn("看", out)

    def test_unknown_short_form_left_untouched(self):
        text = '引用 [[note]] 标记'
        self.assertEqual(_strip_tool_blocks(text), text)

    def test_nested_json_args_swallowed_whole(self):
        text = '[[TOOL:ingest_kb]]{"entries": [{"id": "x", "content": "y"}]}[[/TOOL]]'
        self.assertEqual(_strip_tool_blocks(text).strip(), '')

    def test_empty_input(self):
        self.assertEqual(_strip_tool_blocks(''), '')


class HistoryForLlmTest(unittest.TestCase):
    def test_tool_result_becomes_user_with_prefix(self):
        history = [
            {"role": "user", "content": "hi"},
            {"role": "tool_result", "content": "res", "tool_name": "get_time"},
            {"role": "assistant", "content": "ok"},
        ]
        out = _history_for_llm(history)
        self.assertEqual(out[1]["role"], "user")
        self.assertEqual(out[1]["content"], "[工具结果] res")
        # 其它消息原样透传
        self.assertEqual(out[0], history[0])
        self.assertEqual(out[2], history[2])


class TruncatedToolCallTest(unittest.TestCase):
    """回复被硬截断时的工具块（2026-10-04）。

    现场：本地 ollama 的 num_ctx 只有 16384，而全局压缩预算 30000 是给
    云端 128K 窗口设的——预算线高过物理墙 1.8 倍，压缩永远来不及触发，
    prompt 撞满窗口（实测 prompt_eval_count=16377/16384, done=length），
    模型只剩 7 token 可写，工具块的 JSON 写到一半就被砍断。
    """

    # 从真实会话里抓的那一条（len=276）：{ 开了但永远闭不上
    CUT = ('[[TOOL:generate_image]]{"prompt": "anime style girl, 12-13 years old,'
           ' head and shoulders close-up, round baby')

    def test_truncated_flagged_not_empty_args(self):
        """截断块要标出来，而不是悄悄变成 args={}。

        args={} 会让执行层报 "missing 1 required positional argument"，
        模型看不懂自己错在哪，于是原样重写一遍、再被截断，反复几轮。
        """
        calls = parse_tool_calls(self.CUT)
        self.assertEqual(len(calls), 1)
        args = calls[0]["args"]
        self.assertTrue(args.get("__truncated__"))
        # 真正收到的那半截要留着（提示语要靠它算长度）
        self.assertIn("anime style girl", args.get("_partial") or "")
        # 关键：不能是空参数——那是"报缺参数"的根源
        self.assertNotEqual(args, {})

    def test_normal_block_not_flagged(self):
        """闭合正常的块绝不能被误判成截断（否则每次调用都不执行）。"""
        for good in ('[[TOOL:generate_image]]{"prompt": "a cat"}[[/TOOL]]',
                     '[[TOOL:generate_image]]{"prompt": "a cat"}',
                     '[[TOOL:list_skills]]'):
            for c in parse_tool_calls(good):
                self.assertFalse(c["args"].get("__truncated__"),
                                 "正常块被误标成截断: %r" % good)

    def test_truncated_json_never_leaks_to_chat(self):
        """最重要的一条：残缺的 JSON 文本绝不能发进聊天。

        原先 strip 只吃掉 [[TOOL:name]] 标签，残缺的 JSON 原样留在正文里，
        用户在私聊里收到的是一串断掉的 JSON。
        """
        self.assertEqual(_strip_tool_blocks(self.CUT).strip(), "")

    def test_body_before_truncated_block_kept(self):
        """块之前说过的话要留住——不能因为截断把整轮回复都吞掉。"""
        mixed = "马上就好。\n" + self.CUT
        self.assertEqual(_strip_tool_blocks(mixed).strip(), "马上就好。")

    def test_body_after_complete_block_kept(self):
        """回归：闭合正常的块后面跟正文，仍要保留正文。"""
        txt = '[[TOOL:generate_image]]{"prompt": "a"}[[/TOOL]]画完了'
        self.assertEqual(_strip_tool_blocks(txt), "画完了")


class BareJsonToolCallTest(unittest.TestCase):
    """2026-12-24 实测：模型漏写工具壳，只吐一串 generate_image 参数 JSON。"""

    SAMPLE = ('{"skill": "anima-real", "prompt": "1girl, mature female, '
              'sitting on a dark armchair", "seed": 1, "source_image": 1}')

    def test_bare_json_parsed_as_generate_image(self):
        calls = parse_tool_calls(self.SAMPLE)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "generate_image")
        self.assertEqual(calls[0]["args"]["skill"], "anima-real")
        self.assertEqual(calls[0]["args"]["seed"], 1)
        self.assertEqual(calls[0]["args"]["source_image"], 1)
        self.assertEqual(_strip_tool_blocks(self.SAMPLE).strip(), "")

    def test_bare_json_with_surrounding_prose(self):
        text = "好的，按这个跑：\n" + self.SAMPLE + "\n稍等。"
        self.assertEqual(parse_tool_calls(text)[0]["name"], "generate_image")
        self.assertEqual(_strip_tool_blocks(text).strip(), "好的，按这个跑：\n\n稍等。")

    def test_bare_json_with_tool_key(self):
        text = ('{"tool": "generate_image", "prompt": "a cat", '
                '"skill": "anima-2n"}')
        calls = parse_tool_calls(text)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("tool", calls[0]["args"])

    def test_prompt_containing_braces_and_quotes(self):
        text = ('{"prompt": "a sign that says \\"hello {world}\\"", '
                '"skill": "anima-2n"}')
        calls = parse_tool_calls(text)
        self.assertEqual(calls[0]["args"]["prompt"],
                         'a sign that says "hello {world}"')

    def test_plain_prompt_json_not_misjudged(self):
        # 只有 prompt 没有 generate_image 其它参数，或含未知键 → 当普通正文
        for text in ('{"prompt": "a cat"}',
                     '{"name": "a", "prompt": "a cat"}',
                     '{"prompt": "a cat", "tool": "send_sticker"}'):
            self.assertEqual(parse_tool_calls(text), [], text)
            self.assertEqual(_strip_tool_blocks(text), text)

    def test_unwrap_json_prompt_inside_generate_image(self):
        from app.tools.normal.generate_image import _unwrap_json_tool_prompt
        prompt, skill, source_image, seed = _unwrap_json_tool_prompt(
            self.SAMPLE)
        self.assertEqual(prompt, "1girl, mature female, sitting on a dark armchair")
        self.assertEqual(skill, "anima-real")
        self.assertEqual(source_image, "1")
        self.assertEqual(seed, 1)

    def test_unwrap_outer_explicit_params_win(self):
        from app.tools.normal.generate_image import _unwrap_json_tool_prompt
        prompt, skill, source_image, seed = _unwrap_json_tool_prompt(
            self.SAMPLE, skill="anima-2n", source_image="abc.png", seed=99)
        self.assertEqual(skill, "anima-2n")
        self.assertEqual(source_image, "abc.png")
        self.assertEqual(seed, 99)

    def test_unwrap_plain_prompt_untouched(self):
        from app.tools.normal.generate_image import _unwrap_json_tool_prompt
        self.assertEqual(
            _unwrap_json_tool_prompt("1girl, sitting on a chair, {draft}"),
            ("1girl, sitting on a chair, {draft}", None, "", None))
        self.assertEqual(
            _unwrap_json_tool_prompt("{not json}"),
            ("{not json}", None, "", None))


if __name__ == "__main__":
    unittest.main()
