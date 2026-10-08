# -*- coding: utf-8 -*-
"""「提取提示词」关键词直答测试。

用户 2026-10-07 要求：AI 发回带编号（HT-xxx）的图后，说一句「提取提示词」
就由系统**直接把账本里的原文发出来**，完全不经过模型。对应实现：
`app/prompt_query.py`（判定 + 组文案）与 `app/qq_bot.py` `_run_turn` 里的
私聊直答分支。

这里只测纯函数与组织逻辑，不碰网络、不碰真实 settings、不碰真实账本。
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from app import image_log
from app import prompt_query as pq


class LooksLikePromptQueryTest(unittest.TestCase):
    def test_positive(self):
        for t in ("提取提示词",
                  "提取提示词 HT-20261001-081132-772",
                  "这张图的提示词发我",
                  "把词条发我一下",
                  "提示词给我",
                  "prompt 是什么",
                  "这张的词条是什么",
                  "导出提示词",
                  "复制一下提示词",
                  "查提示词"):
            self.assertTrue(pq.looks_like_prompt_query(t), t)

    def test_negative(self):
        for t in ("今天天气怎么样",
                  "帮我画张图",
                  "你好呀小小怪",
                  "讲个笑话",
                  # 含「提示词」但没动词线索、且不短 —— 是在讨论怎么写，
                  # 不是在要原文。宁可漏，不可误伤。
                  "提示词怎么写比较好，教教我吧",
                  "画图提示词的技巧都有哪些",
                  # 短但没关键词
                  "提取一下",
                  ""):
            self.assertFalse(pq.looks_like_prompt_query(t), t)

    def test_none_safe(self):
        self.assertFalse(pq.looks_like_prompt_query(None))

    def test_keyword_is_mandatory(self):
        """没有「提示词/词条/prompt」之一就一定不命中——防止「提取」「发我」
        这类日常动词单枪匹马误触。"""
        self.assertFalse(pq.looks_like_prompt_query("提取"))
        self.assertFalse(pq.looks_like_prompt_query("发我一下"))


class _LogDirTest(unittest.TestCase):
    """把 image_log 指到临时账本。生产路径是 state/image_log.jsonl。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = image_log.PATH
        image_log.PATH = os.path.join(self.tmp.name, "image_log.jsonl")
        self.addCleanup(setattr, image_log, "PATH", self._old)


class BuildReplyTest(_LogDirTest):
    def test_returns_the_original_prompt_verbatim(self):
        image_log.save("HT-20261001-081132-772", prompt="1girl, silver hair",
                       skill="hd_fast", seed=7)
        text, ok = pq.build_reply("qq", "private", "546587874",
                                  "提取提示词 HT-20261001-081132-772")
        self.assertTrue(ok)
        self.assertIn("1girl, silver hair", text)
        self.assertIn("hd_fast", text)
        self.assertIn("seed 7", text)

    def test_accepts_a_whole_quote_block(self):
        """引用正文里带着编号时（qq_bot 已把引用并进 text），也能抠出来。"""
        image_log.save("HT-20261001-081132-772", prompt="原始词条")
        text, ok = pq.build_reply("qq", "private", "546587874",
                                  "[引用 胡桃桃 的消息] HT-20261001-081132-772"
                                  "[图片] 提取提示词")
        self.assertTrue(ok)
        self.assertIn("原始词条", text)

    def test_no_tag_falls_back_to_newest(self):
        """正文里没编号时，退一步用最近那张——「提取提示词」后没跟编号，
        用户多半指的就是刚刚那张。"""
        image_log.save("HT-20261001-081132-001", prompt="第一张",
                       target="private", target_id="546587874")
        image_log.save("HT-20261001-081132-002", prompt="第二张",
                       target="private", target_id="546587874")
        text, ok = pq.build_reply("qq", "private", "546587874", "提取提示词")
        self.assertTrue(ok)
        self.assertIn("第二张", text)
        self.assertNotIn("第一张", text)

    def test_newest_is_scoped_to_the_session(self):
        """别人的会话里刚发过图，不能被他串到——只认自己这条线。"""
        image_log.save("HT-20261001-081132-001", prompt="别人的图",
                       target="private", target_id="455242826")
        image_log.save("HT-20261001-081132-002", prompt="我的图",
                       target="private", target_id="546587874")
        text, ok = pq.build_reply("qq", "private", "546587874", "提取提示词")
        self.assertTrue(ok)
        self.assertIn("我的图", text)
        self.assertNotIn("别人的图", text)

    def test_unknown_tag_says_it_does_not_know(self):
        """查不到 = 老实说不知道，绝不编一段出来。"""
        text, ok = pq.build_reply("qq", "private", "546587874",
                                  "提取提示词 HT-20261001-081132-772")
        self.assertFalse(ok)
        self.assertIn("查不到", text)
        self.assertIn("不编", text)

    def test_unknown_tag_does_not_fall_back_to_newest(self):
        """**关键**：给了编号但查不到时，绝不能拿「最近那张」顶上。

        否则用户问 A 图、系统回 B 图的提示词——他会照着跑、结果对不上，
        还以为是自己记错了。这比说「查不到」糟得多（用户明确禁止「编」）。
        这里故意让账本里**有**一张最近的图，若实现回退就必然发错。
        """
        image_log.save("HT-20261001-081132-999", prompt="另一张图的词",
                       target="private", target_id="546587874")
        text, ok = pq.build_reply("qq", "private", "546587874",
                                  "提取提示词 HT-20250101-000000-000")
        self.assertFalse(ok)
        self.assertIn("查不到", text)
        self.assertNotIn("另一张图的词", text)

    def test_no_number_and_no_history_points_at_the_quote(self):
        text, ok = pq.build_reply("qq", "private", "546587874", "提取提示词")
        self.assertFalse(ok)
        self.assertIn("引用", text)
        self.assertIn("HT-", text)

    def test_empty_prompt_is_honest(self):
        """记账时没拿到提示词（老图）——说实话，不编。"""
        image_log.save("HT-20261001-081132-772", prompt="")
        text, ok = pq.build_reply("qq", "private", "546587874",
                                  "提取提示词 HT-20261001-081132-772")
        self.assertTrue(ok)
        self.assertIn("没记下提示词", text)

    def test_seed_zero_is_a_real_seed(self):
        image_log.save("HT-20261001-081132-772", prompt="1girl", seed=0)
        text, _ = pq.build_reply("qq", "private", "546587874",
                                 "提取提示词 HT-20261001-081132-772")
        self.assertIn("seed 0", text)

    def test_multiple_tags_all_returned(self):
        image_log.save("HT-20261001-081132-001", prompt="甲")
        image_log.save("HT-20261001-081132-002", prompt="乙")
        text, ok = pq.build_reply(
            "qq", "private", "546587874",
            "提取提示词 HT-20261001-081132-001 HT-20261001-081132-002")
        self.assertTrue(ok)
        self.assertIn("甲", text)
        self.assertIn("乙", text)

    def test_partial_hits_still_return_the_known_one(self):
        """一真一假时，真的那行照给（不打回「查不到」）。"""
        image_log.save("HT-20261001-081132-001", prompt="有的")
        text, ok = pq.build_reply(
            "qq", "private", "546587874",
            "提取提示词 HT-20261001-081132-001 HT-20261001-000000-000")
        self.assertTrue(ok)
        self.assertIn("有的", text)

    def test_broken_ledger_degrades(self):
        """账本读炸了也不能抛——退回一句兜底话（直答挂在调模型之前，
        它挂了不能把整轮对话带崩）。"""
        with mock.patch.object(image_log, "find_tags",
                               side_effect=RuntimeError("boom")):
            text, ok = pq.build_reply("qq", "private", "546587874",
                                      "提取提示词 HT-20261001-081132-772")
        self.assertFalse(ok)
        self.assertTrue(text)
        self.assertIn("账本读炸", text)


class SaveLookupRoundtripTest(_LogDirTest):
    """账本写入的字段名必须和 prompt_query 读的一致（target/target_id/
    prompt/skill/seed）——错一个字段，`_newest_tag` 的会话过滤就静默失效。"""

    def test_fields_roundtrip(self):
        image_log.save("HT-20261001-081132-772", prompt="词",
                       skill="anima_soft", seed=42,
                       target="private", target_id="546587874")
        row = image_log.lookup("HT-20261001-081132-772")
        self.assertIsInstance(row, dict)
        self.assertEqual(row["target"], "private")
        self.assertEqual(row["target_id"], "546587874")
        text, _ = pq.build_reply("qq", "private", "546587874",
                                 "提取提示词 HT-20261001-081132-772")
        self.assertIn("anima_soft", text)
        self.assertIn("seed 42", text)


class RunTurnIntegrationTest(_LogDirTest):
    """直答分支挂在 `qq_bot._run_turn` 上，靠的是 `own_image_count` 而不是
    `image_urls` —— 因为用户最自然的用法是**引用那张图**再打「提取提示词」，
    而引用里的图会被并进 image_urls。这里把这条判据钉死。"""

    def setUp(self):
        super().setUp()
        from app import qq_api
        self.qq_api = qq_api

    def _run(self, batch, get_message=None):
        """跑一轮 `_run_turn`（私聊），返回 (发给用户的文本列表, 是否走了模型)。"""
        from app import qq_bot
        sent = []
        seen = {}

        def fake_stream(text, history, agent_id=None, image=None, **kw):
            seen["model"] = True
            return iter(())

        runner = qq_bot.SessionRunner(None, "private_546587874",
                                      "private", "546587874")
        patches = [
            mock.patch.object(qq_bot, "run_agent_stream", fake_stream),
            mock.patch.object(qq_bot, "load_history", lambda *a, **k: []),
            mock.patch.object(qq_bot, "_ensure_system_prompt",
                              lambda *a: None),
            mock.patch.object(qq_bot, "save_history", lambda *a, **k: None),
            mock.patch.object(self.qq_api, "send_private",
                              lambda tid, t, **k: sent.append(t)),
        ]
        if get_message is not None:
            patches.append(mock.patch.object(self.qq_api, "get_message",
                                             get_message))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        runner._run_turn(batch)
        return sent, seen.get("model", False)

    def _quoted_image(self, mid=None, **kw):
        """一张带编号的图消息（发图时编号就在同一条消息的 caption 里）。

        签名必须吃 `(mid, **kw)`——`qq_api.get_message(id)` 是这么调的；
        少个参数会让引用拉取静默失败、测试靠兜底路径假绿。

        图片段必须用 `data.url`（`_parse_segments` 只认 url；只给 `file`
        会退化成占位文本「[图片]」、**不进 image_urls**），否则这条测试
        就测不到「引用里的图会不会被当成图片任务」这件事。
        """
        return {"sender": {"nickname": "小小怪"},
                "message": [{"type": "text",
                             "data": {"text": "HT-20261001-081132-772 1024x1024 "
                                              "hd_fast seed 7"}},
                            {"type": "image",
                             "data": {"url": "http://example.invalid/a.png"}}]}

    def test_quoted_image_triggers_the_shortcut(self):
        """引用带编号的图 + 「提取提示词」→ 直答，绕过模型。

        这条要走**引用正文里那个编号**，不能靠 `_newest_tag` 兜底——所以
        账本这行**不写 target/target_id**：`_newest_tag` 按会话过滤就会漏掉它，
        只有「从引用正文里抠出编号再查」这条路能命中。若实现回退成兜底，
        直答内容会变成「没找到要提取的图」，断言就挂。
        """
        image_log.save("HT-20261001-081132-772", prompt="引用图的原词")
        sent, went_to_model = self._run(
            [{"text": "提取提示词", "sender": "546587874", "images": [],
              "quotes": [{"kind": "reply", "id": "1"}]}],
            self._quoted_image)
        self.assertFalse(went_to_model, "命中直答时不该再调模型")
        self.assertTrue(sent)
        self.assertIn("引用图的原词", sent[0])

    def test_own_attached_image_falls_through_to_the_model(self):
        """自己**带**图（真要图生图/让模型看图）时不算直答，照常走模型。"""
        image_log.save("HT-20261001-081132-772", prompt="1girl")
        sent, went_to_model = self._run(
            [{"text": "提取提示词", "sender": "546587874",
              "images": ["file:///tmp/mine.png"], "quotes": []}])
        self.assertTrue(went_to_model, "自己带图时该走模型，不该被直答截胡")
        self.assertFalse(sent)

    def test_keyword_without_any_image_uses_recent(self):
        """没引用也没带图时，退一步查「最近那张」——是直答、不走模型。"""
        image_log.save("HT-20261001-081132-772", prompt="最近的词",
                       target="private", target_id="546587874")
        sent, went_to_model = self._run(
            [{"text": "提取提示词", "sender": "546587874",
              "images": [], "quotes": []}])
        self.assertFalse(went_to_model)
        self.assertTrue(sent)
        self.assertIn("最近的词", sent[0])

    def test_unrelated_text_does_not_trigger(self):
        sent, went_to_model = self._run(
            [{"text": "今天天气怎么样", "sender": "546587874",
              "images": [], "quotes": []}])
        self.assertTrue(went_to_model)
        self.assertFalse(sent)

    def test_group_is_never_shortcut(self):
        """群聊不直答——多人共用的线，归不到某个人头上。"""
        from app import qq_bot
        image_log.save("HT-20261001-081132-772", prompt="词",
                       target="group", target_id="9")
        seen = {}
        sent = []

        def fake_stream(text, history, agent_id=None, image=None, **kw):
            seen["model"] = True
            return iter(())

        runner = qq_bot.SessionRunner(None, "group_9", "group", "9")
        with mock.patch.object(qq_bot, "run_agent_stream", fake_stream), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None):
            runner._run_turn([{"text": "提取提示词", "sender": "1",
                               "images": [], "quotes": []}])
        # 走模型的路在群里会走 send_qq_message，这里只断言「没被直答截胡」：
        # 模型流被调到了。
        self.assertTrue(seen.get("model"))


if __name__ == "__main__":
    unittest.main()
