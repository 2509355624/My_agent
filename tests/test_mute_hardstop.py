# -*- coding: utf-8 -*-
"""2026-10-04 两条「静默/禁言」需求的测试：

1. **私聊额度用尽 → 硬静默**：用满每日生图额度后，系统回一次固定话，
   之后到次日 00:00 对该私聊用户**完全不再回复**（`app/qq_bot._private_quota_hardstop`）。
2. **群聊违规累计禁言**：AI 的图被审核累计判违规 5 次 → 禁言该群 1 小时；
   禁言期间 @ 它 / 命中关键词 → 回「禁言中，X点X分解封」（`app/group_mute.py`
   + `app/qq_bot._group_mute_gate`）。

隔离：碰账本必须换整根 PATH 到临时目录；碰 agents/settings 换 AGENTS_DIR。
零网络、零显卡。
"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

import app.group_mute as group_mute
import app.image_quota as image_quota
import app.qq_bot as qq_bot
import app.qq_api as qq_api


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        # group_mute 账本
        p = mock.patch.object(group_mute, "PATH",
                              os.path.join(self.tmp.name, "mute.json"))
        p.start(); self.addCleanup(p.stop)
        group_mute.reset(); self.addCleanup(group_mute.reset)

        # image_quota 账本
        p = mock.patch.object(image_quota, "PATH",
                              os.path.join(self.tmp.name, "quota.json"))
        p.start(); self.addCleanup(p.stop)
        image_quota.reset(); self.addCleanup(image_quota.reset)

        # QQ 发送：拦掉真发送
        self.sent = []
        for name in ("send_group", "send_private"):
            p = mock.patch.object(
                qq_api, name,
                lambda tid, text, *a, _n=name, **k: self.sent.append((_n, tid, text)))
            p.start(); self.addCleanup(p.stop)

        # 私聊固定话记账清空
        qq_bot._quota_notice_sent.clear()
        self.addCleanup(qq_bot._quota_notice_sent.clear)


# ─── 1. 私聊硬静默 ─────────────────────────────────

class PrivateHardstopTest(_Base):

    def _patch(self, limit=10, used=None, whitelist=(), hardstop=True,
               quota_on=True, overrides=None):
        settings = {"private_image_daily_limit": limit}
        if hardstop is not None:
            settings["private_quota_hardstop"] = hardstop
        if quota_on is not None:
            settings["private_image_quota_on"] = quota_on
        if whitelist:
            settings["private_image_quota_whitelist"] = list(whitelist)
        if overrides:
            settings["private_image_daily_limit_overrides"] = dict(overrides)
        p = mock.patch.object(qq_bot, "QQ_AGENT_ID", "xiao")
        p.start(); self.addCleanup(p.stop)
        p = mock.patch("app.agents.load_settings", lambda aid: dict(settings))
        p.start(); self.addCleanup(p.stop)
        if used:
            for uid, n in used.items():
                for _ in range(n):
                    image_quota.charge(uid)

    def test_under_limit_is_allowed(self):
        self._patch(limit=10, used={"123": 3})
        allow, notice = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)
        self.assertEqual(notice, "")

    def test_at_limit_blocks_and_notices_once(self):
        self._patch(limit=10, used={"123": 10})
        allow, notice = qq_bot._private_quota_hardstop("123")
        self.assertFalse(allow)
        self.assertIn("生图额度耗尽", notice)
        self.assertIn("不会再进行回复", notice)
        # 第二次：同一人同一天 → 静默，不再重复发
        allow2, notice2 = qq_bot._private_quota_hardstop("123")
        self.assertFalse(allow2)
        self.assertEqual(notice2, "")

    def test_over_limit_also_blocked(self):
        self._patch(limit=10, used={"123": 12})
        allow, notice = qq_bot._private_quota_hardstop("123")
        self.assertFalse(allow)
        self.assertTrue(notice)

    def test_whitelisted_user_is_allowed(self):
        self._patch(limit=10, used={"123": 99}, whitelist=["123"])
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)

    def test_hardstop_off_falls_back_to_old_behavior(self):
        self._patch(limit=10, used={"123": 10}, hardstop=False)
        allow, notice = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)
        self.assertEqual(notice, "")

    def test_unlimited_quota_is_allowed(self):
        self._patch(limit=0, used={"123": 99})
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)

    def test_quota_switched_off_is_allowed(self):
        self._patch(limit=10, used={"123": 99}, quota_on=False)
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)

    # ── 单用户覆盖优先（2026-10-04）──

    def test_override_tightens_the_hardstop_threshold(self):
        """全局 10，单独给 123 设 3 → 用到 3 张就该硬静默，不是等到 10。"""
        self._patch(limit=10, used={"123": 3}, overrides={"123": 3})
        allow, notice = qq_bot._private_quota_hardstop("123")
        self.assertFalse(allow)
        self.assertIn("3次", notice)      # 文案跟随生效额度

    def test_override_loosens_below_global_usage(self):
        """全局 3，单独给 123 设 10 → 用了 3 张还不该静默。"""
        self._patch(limit=3, used={"123": 3}, overrides={"123": 10})
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)

    def test_override_zero_never_hardstops(self):
        self._patch(limit=1, used={"123": 99}, overrides={"123": 0})
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertTrue(allow)

    def test_override_beats_whitelist_for_hardstop(self):
        """单独调小的人，即使也进了免额名单，到了单独上限仍要静默。"""
        self._patch(limit=10, used={"123": 2}, whitelist=["123"],
                    overrides={"123": 2})
        allow, _ = qq_bot._private_quota_hardstop("123")
        self.assertFalse(allow)

    def test_other_user_unaffected_by_someone_elses_override(self):
        self._patch(limit=10, used={"123": 3, "456": 3}, overrides={"123": 3})
        allow_other, _ = qq_bot._private_quota_hardstop("456")
        self.assertTrue(allow_other)


# ─── 2. 群违规禁言 ────────────────────────────────

class GroupMuteLedgerTest(_Base):

    def test_threshold_triggers_mute_and_resets(self):
        # 前 4 次只累计，不禁言
        for i in range(4):
            dismissed, n, until = group_mute.record_violation("g1", 5, 60)
            self.assertFalse(dismissed)
            self.assertEqual(n, i + 1)
            self.assertEqual(until, 0.0)
        # 第 5 次触发
        dismissed, n, until = group_mute.record_violation("g1", 5, 60)
        self.assertTrue(dismissed)
        self.assertEqual(n, 0)          # 计数清零
        self.assertGreater(until, time.time())
        # 触发后处于禁言
        self.assertTrue(group_mute.is_muted("g1"))
        self.assertGreater(group_mute.remaining_seconds("g1"), 3500)

    def test_muted_group_does_not_accumulate(self):
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        self.assertTrue(group_mute.is_muted("g1"))
        # 禁言期间再来一次违规：不累计、不延长
        dismissed, n, until = group_mute.record_violation("g1", 5, 60)
        self.assertFalse(dismissed)
        self.assertEqual(n, 0)

    def test_expired_mute_is_not_muted(self):
        # 直接把 muted_until 设成过去
        with group_mute._lock:
            group_mute._state["groups"]["g1"] = {
                "violations": 0, "muted_until": time.time() - 10}
        self.assertFalse(group_mute.is_muted("g1"))
        self.assertEqual(group_mute.remaining_seconds("g1"), 0)

    def test_unmute_clears(self):
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        self.assertTrue(group_mute.is_muted("g1"))
        was = group_mute.unmute("g1")
        self.assertTrue(was)
        self.assertFalse(group_mute.is_muted("g1"))
        self.assertEqual(group_mute.info("g1")["violations"], 0)

    def test_persists_across_reload(self):
        for _ in range(3):
            group_mute.record_violation("g1", 5, 60)
        # 模拟重启：清内存，从磁盘重读
        with group_mute._lock:
            group_mute._state["groups"] = {}
        self.assertEqual(group_mute.info("g1")["violations"], 3)


class GroupMuteGateTest(_Base):

    def _patch(self, on=True, threshold=5, minutes=60):
        settings = {"group_mute_on": on,
                    "group_mute_threshold": threshold,
                    "group_mute_minutes": minutes}
        p = mock.patch.object(qq_bot, "QQ_AGENT_ID", "xiao")
        p.start(); self.addCleanup(p.stop)
        p = mock.patch("app.agents.load_settings", lambda aid: dict(settings))
        p.start(); self.addCleanup(p.stop)
        qq_bot._MUTE_NOTICE_LAST.clear()
        self.addCleanup(qq_bot._MUTE_NOTICE_LAST.clear)

    def test_not_muted_allows(self):
        self._patch()
        allow, notice = qq_bot._group_mute_gate("g1", at_me=True, text="")
        self.assertTrue(allow)

    def test_muted_at_me_returns_unmute_time(self):
        self._patch()
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        allow, notice = qq_bot._group_mute_gate("g1", at_me=True, text="")
        self.assertFalse(allow)
        self.assertIn("禁言中", notice)
        self.assertIn("解封", notice)

    def test_muted_keyword_returns_notice(self):
        self._patch()
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        p = mock.patch.object(qq_bot, "QQ_GROUP_KEYWORDS", ("小小怪",))
        p.start(); self.addCleanup(p.stop)
        allow, notice = qq_bot._group_mute_gate("g1", at_me=False, text="小小怪在吗")
        self.assertFalse(allow)
        self.assertIn("禁言中", notice)

    def test_muted_plain_message_is_silent(self):
        self._patch()
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        allow, notice = qq_bot._group_mute_gate("g1", at_me=False,
                                                text="今天天气不错")
        self.assertFalse(allow)
        self.assertEqual(notice, "")

    def test_notice_is_rate_limited(self):
        self._patch()
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        _, n1 = qq_bot._group_mute_gate("g1", at_me=True, text="")
        _, n2 = qq_bot._group_mute_gate("g1", at_me=True, text="")
        self.assertTrue(n1)          # 第一次给提示
        self.assertEqual(n2, "")     # 60 秒内不再重复

    def test_switch_off_allows(self):
        self._patch(on=False)
        for _ in range(5):
            group_mute.record_violation("g1", 5, 60)
        allow, _ = qq_bot._group_mute_gate("g1", at_me=True, text="")
        self.assertTrue(allow)


# ─── 3. 违规计数接线（image_audit）─────────────────

class ViolationCountingTest(_Base):

    def test_group_violation_increments(self):
        import app.image_audit as image_audit
        with mock.patch("app.agents.group_mute_on", lambda aid: True), \
             mock.patch("app.agents.group_mute_threshold", lambda aid: 5), \
             mock.patch("app.agents.group_mute_minutes", lambda aid: 60):
            image_audit._note_group_violation("xiao", "g1")
        self.assertEqual(group_mute.info("g1")["violations"], 1)

    def test_failed_audit_does_not_count(self):
        """审核没生效（failed=True）不该计入违规——那是识图抖动。"""
        import app.image_audit as image_audit
        v = image_audit.Verdict(False, reason="timeout", failed=True)
        with mock.patch("app.image_audit.check", return_value=v), \
             mock.patch("app.agents.image_audit_enabled", lambda *a: True), \
             mock.patch("app.agents.image_audit_prompt", lambda aid: ""), \
             mock.patch("app.agents.group_mute_on", lambda aid: True):
            ok = image_audit.allow_send("nope.png", "xiao", "group", "g1")
        self.assertFalse(ok)
        self.assertEqual(group_mute.info("g1")["violations"], 0)

    def test_real_violation_counts_via_allow_send(self):
        import app.image_audit as image_audit
        v = image_audit.Verdict(False, reason="nudity", category="nudity")
        with mock.patch("app.image_audit.check", return_value=v), \
             mock.patch("app.image_audit._notify_blocked", lambda *a: None), \
             mock.patch("app.agents.image_audit_enabled", lambda *a: True), \
             mock.patch("app.agents.image_audit_prompt", lambda aid: ""), \
             mock.patch("app.agents.group_mute_on", lambda aid: True), \
             mock.patch("app.agents.group_mute_threshold", lambda aid: 5), \
             mock.patch("app.agents.group_mute_minutes", lambda aid: 60):
            ok = image_audit.allow_send("x.png", "xiao", "group", "g1")
        self.assertFalse(ok)
        self.assertEqual(group_mute.info("g1")["violations"], 1)


if __name__ == "__main__":
    unittest.main()
