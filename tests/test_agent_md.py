# -*- coding: utf-8 -*-
"""QQ 私聊 Agent.md 纠错记录：按 QQ 隔离、3000 字上限、仅私聊可用。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from app.features.qq import api as qq_api
from app.tools.normal import agent_md


class AgentMdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(agent_md, "BASE_DIR", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(qq_api.clear_context)

    def _bind(self, target, target_id):
        qq_api.bind_context("%s_%s" % (target, target_id), target, target_id)

    def test_roundtrip_and_per_qq_isolation(self):
        self._bind("private", "111")
        self.assertIn("空的", agent_md.agent_md_read())
        self._bind("private", "111")
        res = agent_md.agent_md_update("1. 翘二郎腿：写清左右腿几何；不要只写 crossed_legs。")
        self.assertIn("已更新", res)
        self.assertIn("crossed_legs", agent_md.agent_md_read())
        self.assertTrue(os.path.exists(os.path.join(
            self.tmp.name, "state", "agent_md", "private_111.md")))

        self._bind("private", "222")
        self.assertIn("空的", agent_md.agent_md_read())
        self.assertEqual(agent_md.load_for_qq("222"), "")
        self.assertIn("crossed_legs", agent_md.load_for_qq("111"))

    def test_max_3000_chars_and_reject_over_limit(self):
        self._bind("private", "111")
        self.assertIn("已更新", agent_md.agent_md_update("旧规则"))
        over = agent_md.agent_md_update("长" * (agent_md.MAX_CHARS + 1))
        self.assertIn("最多 3000 字", over)
        self.assertEqual(agent_md.agent_md_read(), "旧规则")
        exact = "长" * agent_md.MAX_CHARS
        self.assertIn("已更新", agent_md.agent_md_update(exact))
        self.assertEqual(agent_md.agent_md_read(), exact)

    def test_only_private_qq_can_access(self):
        self._bind("group", "999")
        self.assertIn("仅限 QQ 私聊", agent_md.agent_md_read())
        self.assertIn("仅限 QQ 私聊", agent_md.agent_md_update("规则"))
        qq_api.clear_context()
        self.assertIn("仅限 QQ 私聊", agent_md.agent_md_read())
        self.assertEqual(agent_md.load_for_qq("abc"), "")

    def test_prompt_and_tool_whitelist_registered(self):
        root = os.path.join(os.path.dirname(agent_md.__file__), "..", "..", "..")
        with open(os.path.join(root, "agents", "qq_agent", "prompt.md"),
                  encoding="utf-8") as f:
            self.assertIn("Agent.md 纠错记录", f.read())
        with open(os.path.join(root, "agents", "qq_agent", "agent.json"),
                  encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertIn("agent_md_read", cfg["tools"])
        self.assertIn("agent_md_update", cfg["tools"])


if __name__ == "__main__":
    unittest.main()