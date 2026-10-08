# -*- coding: utf-8 -*-
"""「我用了多少 token / 私人余额还剩多少」关键词直答测试。

用户 2026-10-05 报：问小小怪 token 消耗时模型乱答，要求命中关键词就绕过
AI 直接回。对应实现：`app/usage_query.py`（判定 + 组文案）与
`app/qq_bot.py` `_run_turn` 里的私聊直答分支。

这里只测纯函数与组织逻辑，不碰网络、不碰真实 settings。
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import app.agents as agents
import app.usage_query as uq


class LooksLikeUsageQueryTest(unittest.TestCase):
    def test_positive(self):
        for t in ("我现在消耗了多少token",
                  "我token还剩多少",
                  "我的私人余额还剩多少",
                  "查token",
                  "token余额",
                  "额度用了多少",
                  "token",
                  "消耗了多少 token",
                  "我的词元用量",
                  "还有多少额度"):
            self.assertTrue(uq.looks_like_usage_query(t), t)

    def test_negative(self):
        for t in ("今天天气怎么样",
                  "帮我画张图",
                  "我消耗了多少",
                  "你好呀小小怪",
                  "讲个笑话",
                  ""):
            self.assertFalse(uq.looks_like_usage_query(t), t)

    def test_none_safe(self):
        self.assertFalse(uq.looks_like_usage_query(None))


class BuildReplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.root, exist_ok=True)
        # 必须 patch agents.AGENTS_DIR（config 在 import 时已固化，改 env 无效）
        p = mock.patch.object(agents, "AGENTS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)

    def _write_settings(self, agent_id, channels):
        d = os.path.join(self.root, agent_id)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "settings.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"user_llm_channels": channels}, f, ensure_ascii=False)
        agents.clear_cache()

    def test_today_and_channel_balance(self):
        self._write_settings("qq", {
            "546587874": [
                {"platform": "scnet", "api_key": "sk-abcdef123456",
                 "model": "DeepSeek-V4.1-Flash", "base_url": "x",
                 "vision": False, "token_limit": 1000 * 10000},
            ],
        })
        # 让 usage 层给一个假的今日用量
        with mock.patch("app.usage.user_totals") as m_ut, \
             mock.patch("app.channel_quota.get_used", return_value=2000000):
            m_ut.return_value = {
                "calls": 3, "hit": 100, "miss": 50, "output": 30,
                "total": 180, "input": 150, "hit_rate": 0.6667,
            }
            text, ok = uq.build_reply("qq", "546587874")
        self.assertTrue(ok)
        self.assertIn("180", text)
        self.assertIn("今天", text)
        # 余额：上限 1000 万 - 已用 200 万 = 800 万
        self.assertIn("还剩 800 万", text)

    def test_no_channel_but_has_usage(self):
        self._write_settings("qq", {})
        with mock.patch("app.usage.user_totals") as m_ut:
            m_ut.return_value = {
                "calls": 1, "hit": 10, "miss": 5, "output": 3,
                "total": 18, "input": 15, "hit_rate": 0.6667,
            }
            text, ok = uq.build_reply("qq", "546587874")
        self.assertTrue(ok)
        self.assertIn("还没配置私人渠道", text)

    def test_nothing_at_all(self):
        self._write_settings("qq", {})
        with mock.patch("app.usage.user_totals") as m_ut:
            m_ut.return_value = {"calls": 0, "hit": 0, "miss": 0,
                                 "output": 0, "total": 0, "input": 0,
                                 "hit_rate": 0.0}
            text, ok = uq.build_reply("qq", "546587874")
        self.assertFalse(ok)
        self.assertIn("还没有产生", text)

    def test_stats_exception_degrades(self):
        """统计层炸了也不能抛——直答要退回一句兜底话。"""
        self._write_settings("qq", {})
        with mock.patch("app.usage.user_totals",
                        side_effect=RuntimeError("boom")):
            text, ok = uq.build_reply("qq", "1")
        self.assertFalse(ok)
        self.assertTrue(text)


class FmtWanTest(unittest.TestCase):
    def test_fmt(self):
        self.assertEqual(uq._fmt_wan(0), "0.0 万")
        self.assertEqual(uq._fmt_wan(6330000), "633.0 万")
        self.assertEqual(uq._fmt_wan(None), "0.0 万")


if __name__ == "__main__":
    unittest.main()
