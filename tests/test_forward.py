"""转发卡片（「聊天记录」气泡）测试。

覆盖三层：
  1. `qq_api.split_for_forward` —— 按空行分段、超长合并、空输入；
  2. `qq_api.forward_node` / `send_forward` —— payload 形状、私聊兜底；
  3. `qq_bot.SessionRunner._send_text` —— 超阈值转卡片、卡片失败退回连发。

原则：零网络。`_call` / `_call_private` 一律 mock。
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, ".")

from app import qq_api  # noqa: E402


class SplitForForwardTest(unittest.TestCase):
    def test_empty_returns_empty(self):
        self.assertEqual(qq_api.split_for_forward(""), [])
        self.assertEqual(qq_api.split_for_forward("   \n\n  "), [])
        self.assertEqual(qq_api.split_for_forward(None), [])

    def test_multi_paragraph_stays_one_block(self):
        """**整篇一个 node**（2026-10-10 用户要求）。

        多段落也不能切——用户在 QQ 里要能「一次全选、直接复制」，
        切成多个气泡就没法整块选中了（这是用户抱怨的原话）。
        """
        text = "第一段\n\n第二段\n\n第三段"
        self.assertEqual(qq_api.split_for_forward(text), [text])

    def test_single_paragraph_one_node(self):
        self.assertEqual(qq_api.split_for_forward("就一句话"), ["就一句话"])

    def test_long_text_well_under_limit_stays_one_block(self):
        """几千字的正文/提示词必须仍是一整块（常用场景）。"""
        text = ("masterpiece, best quality, " * 200)   # ≈ 5600 字
        self.assertGreater(len(text), 5000)
        blocks = qq_api.split_for_forward(text)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0], text.strip())

    def test_no_word_lost(self):
        """整块化以后，「不丢字」这条不变量仍要成立。"""
        text = "甲\n\n乙\n\n丙"
        blocks = qq_api.split_for_forward(text)
        self.assertEqual("\n\n".join(blocks), text)

    def test_overflow_still_splits_as_safety_valve(self):
        """超过单 node 上限时**必须**切——这是「发得出去」的底线，不是排版。

        正常长度不会触发（见上一条），只有真·超长篇才走到这里。
        """
        limit = 100
        text = "字" * 250
        blocks = qq_api.split_for_forward(text, limit=limit)
        self.assertGreater(len(blocks), 1)
        for b in blocks:
            self.assertLessEqual(len(b), limit)
        self.assertEqual("".join(blocks), text)


class ForwardNodeTest(unittest.TestCase):
    def test_node_shape(self):
        n = qq_api.forward_node("正文", user_id=123, nickname="小明")
        self.assertEqual(n["type"], "node")
        self.assertEqual(n["data"]["user_id"], 123)
        self.assertEqual(n["data"]["nickname"], "小明")
        self.assertEqual(n["data"]["content"],
                         [{"type": "text", "data": {"text": "正文"}}])

    def test_defaults_to_self_identity(self):
        """不给 user_id/nickname 时用机器人自己的——不能显示成陌生号码。"""
        n = qq_api.forward_node("正文")
        self.assertEqual(n["data"]["user_id"], qq_api._self_id())
        self.assertEqual(n["data"]["nickname"], qq_api._self_name())


class SendForwardTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        p = mock.patch.object(qq_api, "_call",
                              side_effect=lambda a, pl=None, timeout=20:
                              self.calls.append((a, pl)) or {})
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(qq_api, "_send_log")
        p2.start()
        self.addCleanup(p2.stop)

    def test_private_action_and_payload(self):
        n = qq_api.send_forward("private", 546587874, "甲\n\n乙")
        self.assertEqual(n, 1)
        action, payload = self.calls[0]
        self.assertEqual(action, "send_private_forward_msg")
        self.assertEqual(payload["user_id"], 546587874)
        # 多段落也**只出一个 node**（整块可复制，2026-10-10）
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["type"], "node")

    def test_group_action_and_payload(self):
        qq_api.send_forward("group", 233, "甲\n\n乙\n\n丙")
        action, payload = self.calls[0]
        self.assertEqual(action, "send_group_forward_msg")
        self.assertEqual(payload["group_id"], 233)
        self.assertNotIn("user_id", payload)
        self.assertEqual(len(payload["messages"]), 1)

    def test_empty_text_sends_nothing(self):
        self.assertEqual(qq_api.send_forward("private", 1, ""), 0)
        self.assertEqual(self.calls, [])


class SendForwardPrivateFallbackTest(unittest.TestCase):
    """私聊转发卡片的「非好友 → 群临时会话」兜底。"""

    def setUp(self):
        p = mock.patch.object(qq_api, "_send_log")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(qq_api, "note_temp_session")
        self.note = p.start()
        self.addCleanup(p.stop)

    def test_uses_known_temp_group(self):
        calls = []

        def fake_call(action, payload=None, timeout=20):
            calls.append(payload)
            if "group_id" not in payload:
                raise RuntimeError("发送失败，请先添加对方为好友")
            return {}

        with mock.patch.object(qq_api, "_call", side_effect=fake_call), \
                mock.patch.object(qq_api, "temp_group_of", return_value=233):
            qq_api.send_forward("private", 546587874, "甲\n\n乙")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["group_id"], 233)
        self.assertEqual(calls[1]["messages"], calls[0]["messages"])

    def test_other_error_propagates(self):
        """不是「非好友」的错要照抛，别把真故障伪装成策略限制。"""
        with mock.patch.object(qq_api, "_call",
                               side_effect=RuntimeError("风控拒绝")):
            with self.assertRaises(RuntimeError):
                qq_api.send_forward("private", 546587874, "甲\n\n乙")

    def test_probes_groups_when_group_unknown(self):
        """不知道是哪个群时挨个探测，成功即记住。"""
        tried = []

        def fake_call(action, payload=None, timeout=20):
            tried.append(payload.get("group_id"))
            # 首次（无 group_id）报「非好友」→ 触发探测；探测时 111 这个群
            # 没会话、222 能发。
            if payload.get("group_id") is None:
                raise RuntimeError("发送失败，请先添加对方为好友")
            if payload.get("group_id") == 111:
                raise RuntimeError("no such temp session")
            return {}

        with mock.patch.object(qq_api, "_call", side_effect=fake_call), \
                mock.patch.object(qq_api, "temp_group_of", return_value=None), \
                mock.patch.object(qq_api, "_bot_groups",
                                  return_value=[111, 222]):
            qq_api.send_forward("private", 546587874, "甲")
        self.assertEqual(tried, [None, 111, 222])
        self.note.assert_called_once_with(546587874, 222)


class ForwardThresholdConfigTest(unittest.TestCase):
    """钉死默认阈值。用户 2026-10-09 明确要求「超过 300 字就用卡片」。

    这条不是测逻辑，是测**配置值本身**——阈值改小会显著改变私聊观感
    （日常闲聊答得长点都会进卡片），这种决定应该被测试挡住而不是
    悄悄被某次重构改掉。
    """

    def test_default_threshold_is_300(self):
        from app import config
        self.assertEqual(config.QQ_FORWARD_THRESHOLD, 300)


class NodeLimitConfigTest(unittest.TestCase):
    """钉死单 node 上限。**这是「整块不切」需求的真正开关。**

    2026-10-10 用户抱怨卡片把内容切碎了没法整块复制。原先这个值跟着
    `QQ_REPLY_MAX_CHARS`(700) 走 —— 一个几千字的提示词会被切成好几块。
    现在给到 20000，常见长度恒为**一整块**。

    谁要是把它调回 700 之类的值，这个需求立刻回归——所以必须钉住。
    """

    def test_node_limit_is_large_enough_for_whole_prompts(self):
        from app import qq_api
        # 常见生图提示词几百到两千字、写作正文几千字 → 都要装得下
        self.assertGreaterEqual(qq_api.FORWARD_NODE_LIMIT, 10000)

    def test_a_5000_char_prompt_is_one_block(self):
        from app import qq_api
        text = "词" * 5000
        self.assertEqual(len(qq_api.split_for_forward(text)), 1)


class SendTextAutoForwardTest(unittest.TestCase):
    """SessionRunner._send_text：超阈值转卡片，否则走原路。"""

    def _runner(self, target="private", target_id=546587874, threshold=1000):
        from app import qq_bot
        r = qq_bot.SessionRunner.__new__(qq_bot.SessionRunner)
        r.target = target
        r.target_id = target_id
        r.session_key = "private|546587874"
        # 阈值从 config 读，测试里把它钉死，免得受环境变量影响
        self._patch = mock.patch.object(qq_bot, "QQ_FORWARD_THRESHOLD", threshold)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        return r

    def test_short_goes_normal_path(self):
        r = self._runner()
        with mock.patch.object(qq_api, "send_forward") as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text("短回复")
        fwd.assert_not_called()
        sp.assert_called_once_with(546587874, "短回复")

    def test_long_goes_forward(self):
        r = self._runner(threshold=10)
        long_text = "很长的正文" * 20
        with mock.patch.object(qq_api, "send_forward",
                               return_value=3) as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text(long_text)
        fwd.assert_called_once()
        self.assertEqual(fwd.call_args[0][0], "private")
        self.assertEqual(fwd.call_args[0][1], 546587874)
        self.assertEqual(fwd.call_args[0][2], long_text)
        sp.assert_not_called()

    def test_exactly_at_threshold_stays_normal(self):
        """边界语义：长度**等于**阈值不转卡片（只有严格超过才转）。

        钉死这条是因为 `>` 改成 `>=` 不会让上面任何一条测试变红——
        短回复测试用的是 3 字 / 阈值 1000，永远碰不到边界。
        """
        r = self._runner(threshold=10)
        with mock.patch.object(qq_api, "send_forward") as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text("字" * 10)
        fwd.assert_not_called()
        sp.assert_called_once()

    def test_one_over_threshold_goes_forward(self):
        r = self._runner(threshold=10)
        with mock.patch.object(qq_api, "send_forward") as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text("字" * 11)
        fwd.assert_called_once()
        sp.assert_not_called()

    def test_forward_failure_falls_back_to_split(self):
        """卡片发不出去不能吞掉回复，必须退回切分连发。"""
        r = self._runner(threshold=10)
        long_text = "很长的正文" * 20
        with mock.patch.object(qq_api, "send_forward",
                               side_effect=RuntimeError("协议端不支持")) as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text(long_text)
        fwd.assert_called_once()
        sp.assert_called_once_with(546587874, long_text)

    def test_threshold_zero_disables(self):
        r = self._runner(threshold=0)
        with mock.patch.object(qq_api, "send_forward") as fwd, \
                mock.patch.object(qq_api, "send_private") as sp:
            r._send_text("很长的正文" * 500)
        fwd.assert_not_called()
        sp.assert_called_once()

    def test_group_target_uses_send_group(self):
        r = self._runner(target="group", target_id=233, threshold=10)
        with mock.patch.object(qq_api, "send_forward",
                               side_effect=RuntimeError("x")), \
                mock.patch.object(qq_api, "send_group") as sg:
            r._send_text("很长的正文" * 20)
        sg.assert_called_once()


if __name__ == "__main__":
    unittest.main()
