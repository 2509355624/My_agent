"""看门狗逻辑测试：只驱动 _cycle / _probe，把网络探测 / 重启 / 推送全 mock 掉。

覆盖：三态探测（online / offline / dead）、未到阈值不重启、到阈值触发重启并恢复、
登录态失效满宽限期才重启、重启后要扫码只推一条合并通知、一直没人扫码会退避、
重启连续失败放弃并退避、退避期内不动作、静默判据（假在线）、启动互斥（文件锁）、
    ComfyUI 分支（独立计数 / 进程树强杀 / 固定命令重启 / 失败才求助）。
不涉及真实 SnowLuma / ComfyUI / subprocess。
"""

from unittest import TestCase, mock
from unittest.case import skipIf

from app.workers import watchdog as wd


class WatchdogTriggerTest(TestCase):
    """重启入口不得再用会开窗口的一键启动批处理。"""

    def test_trigger_restart_uses_hidden_python_helper(self):
        with mock.patch.object(wd.subprocess, "Popen") as popen:
            self.assertTrue(wd._trigger_restart())
        args = popen.call_args.args[0]
        self.assertIn("app.workers.restart_services", args)
        self.assertNotIn("一键启动全部.bat", args)
        self.assertEqual(wd.subprocess.CREATE_NO_WINDOW,
                         popen.call_args.kwargs["creationflags"])
        self.assertEqual(wd.BASE_DIR, popen.call_args.kwargs["cwd"])


class ProbeStateTest(TestCase):
    """_probe 的三态：用 5099 WebUI 口区分「进程死了」和「活着但没登录」。"""

    def setUp(self):
        p = mock.patch.object(wd, "check_alive")
        self.alive = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wd, "_port_open")
        self.webui = p.start()
        self.addCleanup(p.stop)

    def test_online(self):
        self.alive.return_value = (3842266925, "小小怪")
        self.assertEqual(wd._probe()[0], "online")

    def test_empty_uid_is_offline(self):
        """拿得到响应但没有登录态 → 离线，不是死。"""
        self.alive.return_value = (0, "")
        self.assertEqual(wd._probe()[0], "offline")

    def test_connect_error_with_webui_up_is_offline(self):
        """:3000 只在登录成功后才监听 —— 连不上但 5099 在听 = 没登录，进程还活着。"""
        self.alive.side_effect = OSError("refused")
        self.webui.return_value = True
        self.assertEqual(wd._probe()[0], "offline")

    def test_connect_error_without_webui_is_dead(self):
        self.alive.side_effect = OSError("refused")
        self.webui.return_value = False
        self.assertEqual(wd._probe()[0], "dead")

    def test_webui_port_is_configurable(self):
        """SnowLuma WebUI=5099；_probe 必须跟着配置走。

        `_probe` 判「进程活着吗」就是拿这个口探的，所以它必须跟着协议端走，
        不能写死 5099 —— 否则换成 SnowLuma 后每次探活都会当成「进程死了」。
        """
        from app import config as cfg
        self.addCleanup(setattr, wd, "PROTOCOL_WEBUI_PORT", wd.PROTOCOL_WEBUI_PORT)
        wd.PROTOCOL_WEBUI_PORT = 5099
        self.alive.side_effect = OSError("refused")
        self.webui.return_value = True
        wd._probe()
        self.assertEqual(self.webui.call_args[0][0], 5099)
        # 默认值必须还是 SnowLuma 的 5099（现有部署不受影响）
        self.assertEqual(cfg.WEBUI_PORT, int(
            __import__("os").getenv("QQ_WEBUI_PORT", "5099")))


class WatchdogCycleTest(TestCase):

    def setUp(self):
        self.patchers = [
            mock.patch.object(wd, "_acquire_lock", lambda: None),
            mock.patch.object(wd, "_probe"),
            mock.patch.object(wd, "_trigger_restart", return_value=True),
            mock.patch.object(wd, "_await_outcome", return_value="online"),
            mock.patch.object(wd, "push_text", return_value=(True, "ok")),
            # 别在测试里真的去建 / 删 state/restart.flag
            mock.patch.object(wd.notify, "mark_restarting"),
            mock.patch.object(wd.notify, "clear_restarting"),
            mock.patch.object(wd.notify, "push_offline", return_value=(True, "ok")),
            # 静默判据另开一组（SilenceProbeTest）：这里关掉，免得去读真快照文件
            mock.patch.object(wd, "_silent_seconds", return_value=None),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    @staticmethod
    def new_state():
        return {"fails": 0, "restart_fails": 0, "offline_since": None,
                "backoff_until": 0.0, "silence_until": 0.0, "silence_gap": 0.0}

    def test_below_threshold_no_restart(self):
        wd._probe.side_effect = [("dead", "x"), ("dead", "x"), ("online", "ok")]
        s = self.new_state()
        wd._cycle(s, now=0.0)   # fail 1
        wd._cycle(s, now=1.0)   # fail 2
        wd._cycle(s, now=2.0)   # ok -> reset
        self.assertEqual(s["fails"], 0)
        wd._trigger_restart.assert_not_called()

    def test_threshold_triggers_restart_then_recovers(self):
        wd._probe.side_effect = [("dead", "x"), ("dead", "x"), ("dead", "x"),
                                 ("online", "ok")]
        s = self.new_state()
        for t in range(3):              # 连续 3 次失败
            wd._cycle(s, now=float(t))
        wd._trigger_restart.assert_called_once()
        wd._await_outcome.assert_called_once()
        wd._cycle(s, now=10.0)          # 恢复在线
        # 自动恢复**不通知**（09-29 用户要求：能自己登回来就别打扰）
        self.assertEqual(wd.push_text.call_count, 0)

    def test_no_premature_restart_message(self):
        """重启一发起不先发「正在自动重启」——只发结论那一条。"""
        wd._probe.return_value = ("dead", "x")
        s = self.new_state()
        for t in range(3):
            wd._cycle(s, now=float(t))
        titles = [c.args[0] for c in wd.push_text.call_args_list]
        self.assertNotIn("QQ 机器人正在自动重启", titles)

    def test_offline_within_grace_does_not_restart(self):
        """刚发现没登录时先别动 —— 人可能正在扫，SnowLuma 也可能正在快速登录。"""
        wd._probe.return_value = ("offline", "no login")
        s = self.new_state()
        wd._cycle(s, now=0.0)
        wd._cycle(s, now=wd.OFFLINE_GRACE - 1)
        wd._trigger_restart.assert_not_called()
        self.assertEqual(s["offline_since"], 0.0)

    def test_offline_past_grace_triggers_restart(self):
        """码过期了还没人扫 → 重启换一张新码（用户 09-29 明确要求）。"""
        wd._probe.return_value = ("offline", "no login")
        s = self.new_state()
        wd._cycle(s, now=0.0)
        wd._cycle(s, now=wd.OFFLINE_GRACE + 1)
        wd._trigger_restart.assert_called_once()

    def test_offline_grace_restarts_after_online(self):
        """中途回过在线 → 离线计时清零，不能拿旧起点凑满宽限期。"""
        wd._probe.side_effect = [("offline", ""), ("online", "ok"),
                                 ("offline", ""), ("offline", "")]
        s = self.new_state()
        wd._cycle(s, now=0.0)
        wd._cycle(s, now=10.0)
        self.assertIsNone(s["offline_since"])
        wd._cycle(s, now=1000.0)                       # 重新起算
        wd._cycle(s, now=1000.0 + wd.OFFLINE_GRACE - 1)
        wd._trigger_restart.assert_not_called()

    def test_dead_resets_offline_clock(self):
        wd._probe.side_effect = [("offline", ""), ("dead", "x")]
        s = self.new_state()
        wd._cycle(s, now=0.0)
        wd._cycle(s, now=1.0)
        self.assertIsNone(s["offline_since"])

    def test_qr_outcome_sends_one_merged_notification(self):
        """重启后要扫码：只推一条带二维码的通知，不再另发「已恢复」。"""
        wd._await_outcome.return_value = "qr"
        wd._probe.return_value = ("dead", "x")
        s = self.new_state()
        for t in range(3):
            wd._cycle(s, now=float(t))
        wd.notify.push_offline.assert_called_once()
        self.assertIn("扫码", wd.notify.push_offline.call_args.kwargs["title"])
        self.assertTrue(wd.notify.push_offline.call_args.kwargs["intro"])
        self.assertEqual(wd.push_text.call_count, 0)
        self.assertEqual(s["restart_fails"], 1)

    def test_restart_flag_handed_over_and_released(self):
        """重启窗口期把二维码通知权接管过来，无论结果如何都要还回去。"""
        wd._probe.return_value = ("dead", "x")
        s = self.new_state()
        for t in range(3):
            wd._cycle(s, now=float(t))
        wd.notify.mark_restarting.assert_called_once()
        wd.notify.clear_restarting.assert_called_once()

    def test_restart_flag_released_when_trigger_fails(self):
        wd._trigger_restart.return_value = False
        wd._probe.return_value = ("dead", "x")
        s = self.new_state()
        for t in range(3):
            wd._cycle(s, now=float(t))
        wd.notify.clear_restarting.assert_called_once()
        wd._await_outcome.assert_not_called()

    def test_give_up_after_max_restart_failures(self):
        wd._probe.return_value = ("dead", "x")   # 永远失败
        wd._await_outcome.return_value = "unknown"   # 重启也救不活
        s = self.new_state()
        for t in range(9):               # 3 轮失败 = 3 次触发
            wd._cycle(s, now=float(t))
        self.assertEqual(wd._trigger_restart.call_count, wd.MAX_RESTART_FAILS)
        self.assertGreater(s["backoff_until"], 0.0)
        wd.push_text.assert_any_call(
            "QQ 机器人需人工处理",
            "看门狗多次自动重启失败，SnowLuma 仍无法恢复，请检查。")

    def test_repeated_qr_outcomes_back_off(self):
        """一直没人扫码：重启 N 次后暂停自动重启，别再整夜反复杀进程。"""
        wd._probe.return_value = ("offline", "no login")
        wd._await_outcome.return_value = "qr"
        s = self.new_state()
        t = 0.0
        for _ in range(wd.MAX_RESTART_FAILS):
            wd._cycle(s, now=t)                      # 起算离线
            wd._cycle(s, now=t + wd.OFFLINE_GRACE + 1)
            t += 10 * wd.OFFLINE_GRACE               # 跳到下一轮，别撞上退避
        self.assertEqual(wd._trigger_restart.call_count, wd.MAX_RESTART_FAILS)
        self.assertGreater(s["backoff_until"], 0.0)
        wd.push_text.assert_any_call(
            "QQ 机器人仍在等待扫码",
            "已连续自动重启 %d 次仍停在扫码界面，暂停自动重启 %.0f 分钟；"
            "二维码换新后仍会推给你。"
            % (wd.MAX_RESTART_FAILS, wd.BACKOFF / 60))

    def test_online_clears_backoff(self):
        """真恢复了就把退避清掉，别让上一轮的退避耽误下一次掉线。"""
        s = self.new_state()
        s["backoff_until"] = 500.0
        s["restart_fails"] = 1
        wd._probe.return_value = ("online", "ok")
        wd._cycle(s, now=600.0)
        self.assertEqual(s["backoff_until"], 0.0)

    def test_backoff_suppresses_action(self):
        wd._probe.return_value = ("dead", "x")
        s = self.new_state()
        s["backoff_until"] = 1000.0      # 退避中
        wd._cycle(s, now=500.0)
        wd._trigger_restart.assert_not_called()

    def test_recovers_without_trigger_after_backoff(self):
        # 退避期过后、还没到失败阈值时自己恢复了
        wd._probe.side_effect = [("dead", "x"), ("online", "ok")]
        s = self.new_state()
        s["backoff_until"] = 0.0
        s["restart_fails"] = 1           # 上一轮重启失败过
        wd._cycle(s, now=0.0)            # fail 1（未到阈值，不重启）
        wd._cycle(s, now=1.0)            # 恢复
        wd._trigger_restart.assert_not_called()
        self.assertEqual(s["restart_fails"], 0)
        wd.push_text.assert_not_called()      # 恢复不通知


class SilenceProbeTest(TestCase):
    """静默判据（假在线）。

    ⚠️ 行为在 2026-09-30 改了：默认**只记日志、不重启**（`SILENCE_RESTART=False`）。
    原设计是「重启当探针」——自动登录 = 群里本来就安静（静默放过、不通知），
    要扫码 = 会话真被腾讯作废（推二维码）。

    但一天 32 次实测发现重启本身会**制造**掉线：重启走 `一键启动全部 force`，
    里面 `taskkill /IM QQ.exe /F` 再 `-q` 快速登录，腾讯把「刚登过又登」当异常登录、
    转身作废会话。硬证据：08:57:50 探针重启后 3 分钟（09:00:57）就掉线。

    所以两条路径都要测：默认不重启（只观察），以及显式开回去时老行为还在。
    """

    def setUp(self):
        self.patchers = [
            mock.patch.object(wd, "_acquire_lock", lambda: None),
            mock.patch.object(wd, "_probe", return_value=("online", "ok")),
            mock.patch.object(wd, "_trigger_restart", return_value=True),
            mock.patch.object(wd, "_await_outcome", return_value="online"),
            mock.patch.object(wd, "push_text", return_value=(True, "ok")),
            mock.patch.object(wd.notify, "mark_restarting"),
            mock.patch.object(wd.notify, "clear_restarting"),
            mock.patch.object(wd.notify, "push_offline", return_value=(True, "ok")),
            mock.patch.object(wd, "_silent_seconds"),
            mock.patch.object(wd, "SILENCE_RESTART", False),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    @staticmethod
    def new_state():
        return {"fails": 0, "restart_fails": 0, "offline_since": None,
                "backoff_until": 0.0, "silence_until": 0.0, "silence_gap": 0.0}

    def test_below_threshold_no_restart(self):
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS - 1
        s = self.new_state()
        wd._cycle(s, now=1000.0)
        wd._trigger_restart.assert_not_called()

    # ── 默认：只记录、不重启（09-30 起）──────────────────

    def test_default_is_observe_only(self):
        """⚠️ 默认必须先断言这个默认值 —— 整条改动的立足点。"""
        from app import config as cfg
        self.assertFalse(cfg.WATCHDOG_SILENCE_RESTART,
                         "静默重启默认必须是关的：它会把 QQ 反复踢下线")

    def test_past_threshold_does_not_restart(self):
        """静默超阈值 → **不重启**（只写日志）。"""
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        s = self.new_state()
        wd._cycle(s, now=1000.0)
        wd._trigger_restart.assert_not_called()
        wd.push_text.assert_not_called()

    def test_observe_only_still_counts_cooldown(self):
        """退避照旧推进 —— 否则日志会被刷爆。"""
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        s = self.new_state()
        wd._cycle(s, now=1000.0)
        self.assertEqual(s["silence_gap"], wd.SILENCE_COOLDOWN * 2)
        self.assertGreater(s["silence_until"], 1000.0)

    def test_observe_only_still_resets_on_activity(self):
        """不重启也要在收到消息时清零退避，下次真静默才判得准。"""
        s = self.new_state()
        s["silence_gap"] = 99999.0
        wd._silent_seconds.return_value = 5.0
        wd._cycle(s, now=1000.0)
        self.assertEqual(s["silence_gap"], 0.0)

    # ── 显式开回老行为（WATCHDOG_SILENCE_RESTART=1）──────

    def test_past_threshold_restarts_when_opted_in(self):
        """开回老行为 → 静默超阈值仍然重启当探针；自动登录回来不通知。"""
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        with mock.patch.object(wd, "SILENCE_RESTART", True):
            s = self.new_state()
            wd._cycle(s, now=1000.0)
        wd._trigger_restart.assert_called_once()
        wd.push_text.assert_not_called()

    def test_qr_outcome_notifies_when_opted_in(self):
        """开回老行为：要扫码 = 会话真被作废 → 必须通知。"""
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        wd._await_outcome.return_value = "qr"
        with mock.patch.object(wd, "SILENCE_RESTART", True):
            s = self.new_state()
            wd._cycle(s, now=1000.0)
        wd.notify.push_offline.assert_called_once()
        self.assertEqual(s["restart_fails"], 1)

    def test_cooldown_suppresses_repeat_restart_when_opted_in(self):
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        with mock.patch.object(wd, "SILENCE_RESTART", True):
            s = self.new_state()
            wd._cycle(s, now=1000.0)
            wd._trigger_restart.assert_called_once()
            wd._cycle(s, now=1001.0)          # 刚重启完，还在退避里
        wd._trigger_restart.assert_called_once()

    def test_gap_doubles_then_caps(self):
        """间隔倍增、封顶 —— 否则整夜没人说话会变成反复杀 QQ。"""
        wd._silent_seconds.return_value = wd.SILENCE_SECONDS + 1
        s = self.new_state()
        t = 1000.0
        gaps = []
        for _ in range(8):
            wd._cycle(s, now=t)
            gaps.append(s["silence_gap"])
            t = s["silence_until"] + 1
        self.assertEqual(gaps[0], wd.SILENCE_COOLDOWN * 2)
        self.assertEqual(gaps[-1], wd.SILENCE_MAX_GAP)

    def test_activity_resets_gap(self):
        """一有消息就把退避清零，别让上一轮的长间隔耽误下一次真故障。"""
        s = self.new_state()
        s["silence_gap"] = 99999.0
        wd._silent_seconds.return_value = 5.0
        wd._cycle(s, now=1000.0)
        self.assertEqual(s["silence_gap"], 0.0)

    def test_unreadable_snapshot_does_nothing(self):
        """读不到快照就不下判断 —— 那是进程级的毛病，交给探活分支。"""
        wd._silent_seconds.return_value = None
        s = self.new_state()
        wd._cycle(s, now=1000.0)
        wd._trigger_restart.assert_not_called()


class SilentSecondsTest(TestCase):
    """_silent_seconds：用快照的 ts 反推绝对时刻，别信会冻住的 last_activity_ago。"""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))
        self.path = self.dir + "/qq_status.json"

    def _write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def _call(self, now):
        with mock.patch.object(wd, "_STATUS_PATH", self.path):
            return wd._silent_seconds(now)

    def test_uses_ts_not_frozen_ago(self):
        # last_activity 的真实时刻 = ts - ago = 1000 - 3 = 997
        self._write('{"ts": 1000.0, "last_activity_ago": 3.0}')
        self.assertAlmostEqual(self._call(1100.0), 103.0, places=1)

    def test_missing_file(self):
        self.assertIsNone(self._call(1000.0))

    def test_stale_snapshot_is_unknown(self):
        """快照自己太旧 = qq_bot 的状态线程也停了 → 不下判断。"""
        self._write('{"ts": 1000.0, "last_activity_ago": 0.0}')
        self.assertIsNone(self._call(1000.0 + wd.STATUS_STALE + 1))

    def test_missing_field_is_unknown(self):
        self._write('{"ts": 1000.0}')
        self.assertIsNone(self._call(1000.0))

    def test_garbage_json(self):
        self._write("{not json")
        self.assertIsNone(self._call(1000.0))


class AwaitOutcomeTest(TestCase):
    """_await_outcome 的三态判定：三条件缺一不可。"""

    def setUp(self):
        p = mock.patch.object(wd, "_probe", return_value=("dead", "x"))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wd, "_qr_written_since", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        # 假时钟：time.time() 每次往后跳 RECOVER_INTERVAL，循环能跑完不真等
        p = mock.patch.object(wd, "time")
        clock = p.start()
        self.addCleanup(p.stop)
        clock.time.side_effect = _FakeClock()
        clock.sleep = lambda s: None

    def test_online_wins(self):
        wd._probe.return_value = ("online", "ok")
        self.assertEqual(wd._await_outcome(0.0), "online")

    def test_qr_requires_grace_and_fresh_file(self):
        wd._probe.return_value = ("offline", "")
        wd._qr_written_since.return_value = True
        self.assertEqual(wd._await_outcome(0.0), "qr")

    def test_qr_not_declared_without_fresh_file(self):
        wd._probe.return_value = ("offline", "")
        wd._qr_written_since.return_value = False
        self.assertEqual(wd._await_outcome(0.0), "unknown")

    def test_dead_is_not_qr(self):
        """进程都没起来 → 不是「要扫码」。"""
        wd._probe.return_value = ("dead", "x")
        wd._qr_written_since.return_value = True
        self.assertEqual(wd._await_outcome(0.0), "unknown")


class ComfyuiWatchTest(TestCase):
    """ComfyUI 分支：跟 SnowLuma 平行、独立计数，**静默重启**。

    为什么单独一套：ComfyUI 原先没有任何守护（SnowLuma 有自愈、qq_bot 有看门狗），
    崩了只能人工去《启动手册.txt》抄命令起它。2026-09-30 加进来。
    """

    def setUp(self):
        self.patchers = [
            mock.patch.object(wd, "_probe_comfyui"),
            mock.patch.object(wd, "_trigger_comfy_restart", return_value=True),
            mock.patch.object(wd, "push_text", return_value=(True, "ok")),
            # ⚠️ 默认总闸是关的（09-30），这里手动打开才测得到分支逻辑。
            mock.patch.object(wd, "COMFY_ENABLED", True),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    @staticmethod
    def new_state(seen=True):
        """seen=True 模拟「这个进程已经见过 ComfyUI 在线」——多数用例要这个前提。"""
        return {"comfy_fails": 0, "comfy_restart_fails": 0,
                "comfy_backoff_until": 0.0, "comfy_seen": seen}

    def test_enabled_by_default(self):
        """ComfyUI 看门狗默认开启，但仍受 comfy_seen 闩保护。"""
        from app import config as cfg
        self.assertTrue(cfg.WATCHDOG_COMFY_ENABLED)

    def test_disabled_switch_never_restarts(self):
        """总闸关掉时：即使连续失败、闩也开着，也**一次都不能重启**。"""
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        with mock.patch.object(wd, "COMFY_ENABLED", False):
            for _ in range(wd.MAX_FAILS * 3):
                wd._comfy_cycle(state)
        wd._trigger_comfy_restart.assert_not_called()
        self.assertEqual(state["comfy_fails"], 0)

    def test_alive_no_restart(self):
        wd._probe_comfyui.return_value = (True, "vram_free=9.0GB")
        wd._comfy_cycle(self.new_state())
        wd._trigger_comfy_restart.assert_not_called()

    def test_never_seen_alive_is_left_alone(self):
        """**核心性质（用户 09-30 拍板）**：本来就没开 ComfyUI → 不拉它。

        ComfyUI 是按需启动的，用户常常压根没开。要是「探不到就拉」，他故意
        不开（省显存跑别的）也会被强行拉起来。所以要有 `comfy_seen` 闩：
        从没在线过 = 它本来就没开，不动手、连失败都不记。
        """
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state(seen=False)
        for _ in range(wd.MAX_FAILS * 3):
            wd._comfy_cycle(state)
        wd._trigger_comfy_restart.assert_not_called()
        self.assertEqual(state["comfy_fails"], 0)
        self.assertFalse(state["comfy_seen"])

    def test_latch_arms_after_first_online(self):
        """先在线一次（闩置上）→ 再不通，这时才该管。"""
        state = self.new_state(seen=False)
        wd._probe_comfyui.return_value = (True, "vram_free=9.0GB")
        wd._comfy_cycle(state)
        self.assertTrue(state["comfy_seen"])
        wd._probe_comfyui.return_value = (False, "refused")
        for _ in range(wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(state)
        wd._trigger_comfy_restart.assert_called_once()

    def test_below_threshold_no_restart(self):
        """连续失败但没到 4 次：不动作。"""
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        wd._comfy_cycle(state)
        wd._comfy_cycle(state)
        wd._trigger_comfy_restart.assert_not_called()
        self.assertEqual(state["comfy_fails"], 2)

    def test_fourth_failure_triggers_restart(self):
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(state)
        wd._trigger_comfy_restart.assert_called_once()
        self.assertEqual(state["comfy_fails"], 0)   # 计数归零，重新数

    def test_restart_is_silent(self):
        """**核心性质**：拉起来的那一刻不推任何通知（用户 09-30 拍板）。

        ComfyUI 不需要人做任何事，跟 SnowLuma「恢复不通知」同一原则。
        """
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(state)
        wd.push_text.assert_not_called()

    def test_recovery_is_silent(self):
        """失败一次后自己好了 —— 也不通知。"""
        state = self.new_state()
        wd._probe_comfyui.return_value = (False, "refused")
        wd._comfy_cycle(state)
        wd._probe_comfyui.return_value = (True, "vram_free=9.0GB")
        wd._comfy_cycle(state)
        wd.push_text.assert_not_called()
        self.assertEqual(state["comfy_fails"], 0)

    def test_repeated_failure_asks_for_help(self):
        """连续 MAX_RESTART_FAILS 次都救不活才推「需人工处理」。"""
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.MAX_RESTART_FAILS * wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(state)
        self.assertTrue(wd.push_text.called)
        title, body = wd.push_text.call_args[0][:2]
        self.assertIn("人工", title + body)
        self.assertGreater(state["comfy_backoff_until"], 0.0)

    def test_backoff_skips_probing(self):
        """退避期内连探都不探。"""
        state = self.new_state()
        state["comfy_backoff_until"] = 1000.0
        wd._comfy_cycle(state, now=10.0)
        wd._probe_comfyui.assert_not_called()

    def test_bat_missing_is_not_a_crash(self):
        """启动脚本不在：记一次失败、退避，**不能抛异常**把整个看门狗带崩。"""
        wd._trigger_comfy_restart.return_value = False
        wd._probe_comfyui.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.MAX_RESTART_FAILS * wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(state)
        self.assertGreater(state["comfy_backoff_until"], 0.0)

    def test_independent_from_protocol_counters(self):
        """两边的计数器必须分开——ComfyUI 挂了不能把 SnowLuma 的失败计数也推上去。"""
        wd._probe_comfyui.return_value = (False, "refused")
        nap = {"fails": 0, "restart_fails": 0, "offline_since": None,
               "backoff_until": 0.0, "silence_until": 0.0, "silence_gap": 0.0}
        comfy = self.new_state()
        for _ in range(wd.COMFY_FAILS_BEFORE_RESTART):
            wd._comfy_cycle(comfy)
        self.assertEqual(nap["fails"], 0)
        self.assertEqual(nap["restart_fails"], 0)
        self.assertEqual(comfy["comfy_restart_fails"], 1)


class ComfyuiProbeTest(TestCase):
    """`_probe_comfyui` 的判定：HTTP 200 + 有 devices 才算活着。"""

    def _patch(self, payload=None, error=None, status=None):
        def _get(url, timeout=None):
            if error:
                raise error
            return mock.Mock(json=lambda: payload,
                             raise_for_status=lambda: None)
        sess = mock.Mock(get=_get)
        p = mock.patch.object(wd, "_comfy_session", lambda: sess)
        p.start()
        self.addCleanup(p.stop)

    def test_alive_when_devices_present(self):
        self._patch(payload={"devices": [{"vram_free": 9 * 2 ** 30}]})
        alive, detail = wd._probe_comfyui()
        self.assertTrue(alive)
        self.assertIn("9.0GB", detail)

    def test_dead_when_no_devices(self):
        """回了 200 但没有 devices —— 不是 ComfyUI（端口被别的进程占了）。"""
        self._patch(payload={"system": {}})
        self.assertFalse(wd._probe_comfyui()[0])

    def test_dead_on_connection_error(self):
        self._patch(error=OSError("refused"))
        self.assertFalse(wd._probe_comfyui()[0])


class ComfyuiRestartCommandTest(TestCase):
    """固定启动命令和进程树强杀参数。"""

    def test_restart_kills_port_pid_and_starts_requested_command(self):
        from app.features.image import comfy_launch
        fake = mock.Mock()
        fake.run.return_value = mock.Mock(returncode=0, stdout=b"")
        fake.Popen.return_value = mock.Mock()
        with mock.patch.object(wd, "subprocess", fake), \
             mock.patch("app.workers.watchdog.os.path.isfile", return_value=True), \
             mock.patch.object(wd, "_comfy_pid_by_port", return_value=1234), \
             mock.patch.object(comfy_launch, "COMFYUI_PYTHON",
                               "D:/AI/confyui_env/Scripts/python.exe"), \
             mock.patch.object(comfy_launch, "COMFYUI_ROOT", "D:/AI/ComfyUI_v037"), \
             mock.patch.object(comfy_launch, "COMFYUI_LAUNCH_ARGS",
                               "--listen 127.0.0.1 --port 8188 --enable-cors-header *"), \
             mock.patch.object(comfy_launch, "process_pids", return_value=[]):
            self.assertTrue(wd._trigger_comfy_restart())
        fake.run.assert_called_once_with(
            ["taskkill", "/F", "/T", "/PID", "1234"],
            capture_output=True, timeout=30,
            creationflags=fake.CREATE_NO_WINDOW,
        )
        args = fake.Popen.call_args
        self.assertEqual(args.args[0], [
            "D:/AI/confyui_env/Scripts/python.exe",
            __import__("os").path.join("D:/AI/ComfyUI_v037", "main.py"),
            "--listen", "127.0.0.1", "--port", "8188",
            "--enable-cors-header", "*",
        ])
        self.assertEqual(args.kwargs["cwd"], "D:/AI/ComfyUI_v037")


class ConsoleWatchTest(TestCase):
    """服务控制台（5177）分支：12-06 / 12-07 连着两天控制台莫名死掉，
    连带 QQ 机器人和网页进程一起死（用户 12-07 拍板：控制台死掉就拉起来）。

    跟 ComfyUI 分支的关键差别都在这儿钉住：**不设 seen 闩**（控制台不能按需
    不开）、**静默**（起来就好，不打扰人）、**连续拉不起来才求助**。
    """

    def setUp(self):
        self.patchers = [
            mock.patch.object(wd, "_probe_console"),
            mock.patch.object(wd, "_spawn_console", return_value=True),
            mock.patch.object(wd, "_wait_console_up", return_value=(True, "ok")),
            mock.patch.object(wd, "_console_pids", return_value=[]),
            mock.patch.object(wd, "push_text", return_value=(True, "ok")),
            mock.patch.object(wd, "CONSOLE_ENABLED", True),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    @staticmethod
    def new_state():
        return {"console_fails": 0, "console_restart_fails": 0,
                "console_backoff_until": 0.0, "console_restart_gap": 0.0}

    def test_enabled_by_default(self):
        """默认就该守：控制台是入口，没了等于整站失联。"""
        from app import config as cfg
        self.assertTrue(cfg.WATCHDOG_CONSOLE_ENABLED)
        self.assertEqual(cfg.WATCHDOG_CONSOLE_PORT, 5177)

    def test_alive_no_restart(self):
        wd._probe_console.return_value = (True, "control-panel ok")
        wd._console_cycle(self.new_state())
        wd._spawn_console.assert_not_called()

    def test_below_threshold_no_restart(self):
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART - 1):
            wd._console_cycle(state)
        wd._spawn_console.assert_not_called()
        self.assertEqual(state["console_fails"],
                         wd.CONSOLE_FAILS_BEFORE_RESTART - 1)

    def test_third_failure_spawns_console(self):
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
            wd._console_cycle(state)
        wd._spawn_console.assert_called_once()
        wd._wait_console_up.assert_called_once()
        self.assertEqual(state["console_fails"], 0)

    def test_no_seen_latch(self):
        """**核心性质**：控制台没有 comfy_seen 那种闩——它本来就是常驻的，
        探不到就是真死了，等三次就走重启。"""
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
            wd._console_cycle(state)
        self.assertEqual(wd._spawn_console.call_count, 1)

    def test_restart_is_silent(self):
        """拉起来那一刻不推通知（跟 ComfyUI / SnowLuma 恢复同一口径）。"""
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
            wd._console_cycle(state)
        wd.push_text.assert_not_called()

    def test_repeated_failures_ask_for_help(self):
        """连续几次都拉不起来 → 推一条「需人工处理」，并进退避。"""
        wd._probe_console.return_value = (False, "refused")
        wd._wait_console_up.return_value = (False, "still refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART * wd.MAX_RESTART_FAILS):
            state["console_backoff_until"] = 0.0     # 忽略退避，硬推多轮
            wd._console_cycle(state)
        wd.push_text.assert_called()
        self.assertIn("服务控制台", wd.push_text.call_args.args[0])

    def test_backoff_blocks_probing(self):
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        state["console_backoff_until"] = 9e9
        wd._console_cycle(state)
        wd._probe_console.assert_not_called()

    def test_kills_stuck_pid_before_spawning(self):
        """端口还占着但 /health 不通 = 卡死：先杀掉，否则新控制台会卡在
        「等端口释放」上（`CONTROL_WAIT_FREE=1`），等于白拉。"""
        wd._probe_console.return_value = (False, "refused")
        wd._console_pids.return_value = [25140]
        state = self.new_state()
        with mock.patch.object(wd, "_kill_console", return_value=True) as kill:
            for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
                wd._console_cycle(state)
        kill.assert_called_once_with(25140)
        wd._spawn_console.assert_called_once()

    def test_spawn_failure_counts_and_retries(self):
        """拉起失败（Popen 炸了）→ 计一次失败，不清零。"""
        wd._probe_console.return_value = (False, "refused")
        wd._spawn_console.return_value = False
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
            wd._console_cycle(state)
        self.assertEqual(state["console_restart_fails"], 1)

    def test_spawn_success_clears_retry_gap(self):
        """拉起来并在线 → 重试间隔归零，下次再挂还是从 5 分钟开始。"""
        wd._probe_console.return_value = (False, "refused")
        state = self.new_state()
        for _ in range(wd.CONSOLE_FAILS_BEFORE_RESTART):
            wd._console_cycle(state)
        self.assertEqual(state["console_restart_gap"], 0.0)
        self.assertEqual(state["console_restart_fails"], 0)

    def test_disabled_switch_never_probes(self):
        with mock.patch.object(wd, "CONSOLE_ENABLED", False):
            wd._console_cycle(self.new_state())
        wd._probe_console.assert_not_called()


class ConsoleSpawnTest(TestCase):
    """`_spawn_console` 真去拉进程时交的是什么参数（单独一类：上面那类把
    `_spawn_console` 整个 mock 掉了，测不到命令行）。"""

    def test_spawn_uses_autostart_and_no_browser(self):
        """拉起新控制台必须带 AUTOSTART=1（认领还活着的服务、只补真死了的）
        和 NO_BROWSER=1（半夜别弹浏览器）。"""
        with mock.patch.object(wd.subprocess, "Popen") as popen:
            self.assertTrue(wd._spawn_console())
        kwargs = popen.call_args.kwargs
        self.assertIn("app.features.control.panel", popen.call_args.args[0])
        self.assertEqual(kwargs["env"]["CONTROL_AUTOSTART"], "1")
        self.assertEqual(kwargs["env"]["CONTROL_NO_BROWSER"], "1")
        self.assertEqual(kwargs["env"]["CONTROL_WAIT_FREE"], "1")
        self.assertEqual(kwargs["cwd"], wd.BASE_DIR)
        self.assertTrue(kwargs["creationflags"] & wd.subprocess.CREATE_NO_WINDOW)

    def test_spawn_reports_failure_instead_of_raising(self):
        """Popen 炸了只记日志返回 False —— 看门狗不能因此死掉。"""
        with mock.patch.object(wd.subprocess, "Popen",
                               side_effect=OSError("boom")):
            self.assertFalse(wd._spawn_console())


class ConsoleKillTest(TestCase):
    """`_kill_console`：只杀自家控制台，端口被别人占着时一个都不动。"""

    def test_refuses_when_pid_is_not_the_panel(self):
        with mock.patch.object(wd, "_is_console_pid", return_value=False), \
             mock.patch.object(wd.subprocess, "run") as run:
            self.assertFalse(wd._kill_console(1234))
        run.assert_not_called()

    def test_kills_own_panel(self):
        with mock.patch.object(wd, "_is_console_pid", return_value=True), \
             mock.patch.object(wd.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"")
            self.assertTrue(wd._kill_console(1234))
        self.assertEqual(run.call_args.args[0],
                         ["taskkill", "/F", "/PID", "1234"])

    def test_unknown_pid_still_tries(self):
        """读不到命令行（psutil 缺失）时按「不排除」处理，照杀——
        否则控制台卡死就永远救不回来。"""
        with mock.patch.object(wd, "_is_console_pid", return_value=None), \
             mock.patch.object(wd.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"")
            self.assertTrue(wd._kill_console(1234))

    def test_taskkill_error_is_swallowed(self):
        with mock.patch.object(wd, "_is_console_pid", return_value=True), \
             mock.patch.object(wd.subprocess, "run", side_effect=OSError("x")):
            self.assertFalse(wd._kill_console(1234))


class ConsoleProbeTest(TestCase):
    """`_probe_console`：HTTP 200 + ok 才算活着（TCP 通不算）。"""

    def _patch(self, payload=None, error=None):
        def _get(url, timeout=None):
            if error:
                raise error
            return mock.Mock(json=lambda: payload,
                             raise_for_status=lambda: None)
        sess = mock.Mock(get=_get)
        p = mock.patch.object(wd, "_local_session", lambda: sess)
        p.start()
        self.addCleanup(p.stop)

    def test_alive_on_ok(self):
        self._patch(payload={"ok": True, "service": "control-panel"})
        alive, detail = wd._probe_console()
        self.assertTrue(alive)
        self.assertIn("control-panel", detail)

    def test_dead_when_ok_false(self):
        self._patch(payload={"ok": False})
        self.assertFalse(wd._probe_console()[0])

    def test_dead_on_connection_error(self):
        self._patch(error=OSError("refused"))
        self.assertFalse(wd._probe_console()[0])


class _FakeClock:
    """每次调用往后跳 RECOVER_INTERVAL，让 _await_outcome 的循环能跑完。"""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += wd.RECOVER_INTERVAL
        return self.t


@skipIf(wd.msvcrt is None, "文件锁只在 Windows 有")
class LockTest(TestCase):
    """`_acquire_lock` 的互斥必须**真的**生效。

    09-29 踩过：run() 里写的是 `_acquire_lock()`，返回值被丢掉 → 句柄被垃圾回收 →
    Windows 立刻释放锁 → 互斥形同虚设，能同时跑好几个看门狗（watchdog.log 里
    23:33:16 / 23:33:30 两条「活着但未登录」就是两个实例各写了一条）。
    """

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))
        self.path = self.dir + "/watchdog.lock"
        p = mock.patch.object(wd, "_LOCK_PATH", self.path)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wd, "_LOCK_FILE", None)
        p.start()
        self.addCleanup(p.stop)

    def _try_lock(self):
        """从另一个句柄抢同一把锁，成功返回 True。"""
        f = open(self.path, "a+")
        self.addCleanup(f.close)
        try:
            wd.msvcrt.locking(f.fileno(), wd.msvcrt.LK_NBLCK, 1)
            wd.msvcrt.locking(f.fileno(), wd.msvcrt.LK_UNLCK, 1)
            return True
        except OSError:
            return False

    def test_second_instance_exits(self):
        wd._acquire_lock()
        with self.assertRaises(SystemExit):
            wd._acquire_lock()

    def test_lock_survives_discarded_return_value(self):
        """回归：调用方不接返回值，锁也不能松。"""
        wd._acquire_lock()          # 故意丢掉返回值
        self.assertFalse(self._try_lock())
