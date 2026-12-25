# -*- coding: utf-8 -*-
"""私聊 Agent 局部修改：上一张真实原词注入 + prompt.md 硬规则。

背景（2026-12-24，QQ 1379675234）：用户说只改光线、其他不要动，历史压缩后
模型手里没有上一张原词，便按摘要重写了整段。现在每轮把本会话上一张成功
出图的真实 prompt 放进 extra_context，并要求以它为底稿做最小修改。
"""

import os
import unittest
from unittest import mock

import app.qq_bot as qq_bot


class LastImageNoteTest(unittest.TestCase):
    def test_note_contains_real_prompt_and_metadata(self):
        row = {"tag": "HT-1", "skill": "anima-2n", "seed": 123,
               "prompt": "1girl, sitting on a chair, sunset light"}
        with mock.patch.object(qq_bot.image_log, "latest_for", return_value=row):
            note = qq_bot._last_image_note("qq", "137")
        self.assertIn("HT-1", note)
        self.assertIn("anima-2n", note)
        self.assertIn("123", note)
        self.assertIn("1girl, sitting on a chair, sunset light", note)
        self.assertIn("逐字保留", note)
        self.assertIn("不要凭记忆或摘要重写整段", note)

    def test_long_prompt_truncated_with_recall_hint(self):
        row = {"tag": "HT-2", "prompt": "a" * 7000}
        with mock.patch.object(qq_bot.image_log, "latest_for", return_value=row):
            note = qq_bot._last_image_note("qq", "137", limit=100)
        self.assertIn("recall_image", note)
        self.assertNotIn("a" * 101, note)

    def test_empty_when_no_previous_image(self):
        with mock.patch.object(qq_bot.image_log, "latest_for", return_value=None):
            self.assertEqual(qq_bot._last_image_note("qq", "137"), "")

    def test_lookup_error_is_swallowed(self):
        with mock.patch.object(qq_bot.image_log, "latest_for",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(qq_bot._last_image_note("qq", "137"), "")


class LocalEditPromptRuleTest(unittest.TestCase):
    def test_prompt_has_hard_local_edit_rule(self):
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                            "agents", "qq_agent", "prompt.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("必须先拿到上一张的真实原词", text)
        self.assertIn("其余词逐字保留", text)
        self.assertIn("不要凭记忆或摘要重写整段", text)


if __name__ == "__main__":
    unittest.main()