# -*- coding: utf-8 -*-
"""服务控制台：服务清单、状态颜色、API 鉴权与重启动作。

这些测试不启动真实进程；进程托管器用 FakeManager 顶替。
"""

import socket
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.features.control import launch as launch_module
from app.features.control import manager as manager_module
from app.features.control import panel as panel_module
from app.features.control.panel import create_app
from app.features.control.specs import default_specs, status_color, status_label


class FakeManager:
    specs = {"agent": object(), "qqbot": object(), "comfyui": object()}

    def __init__(self):
        self.calls = []

    def _check(self, sid):
        if sid not in self.specs:
            raise KeyError(sid)

    def status(self):
        return {
            "ok": True,
            "services": [
                {
                    "id": "agent",
                    "name": "Agent Web",
                    "group": "核心",
                    "status": "running",
                    "color": "green",
                    "label": "运行中",
                    "detail": "PID 123 · 5174",
                    "pid": 123,
                    "port": 5174,
                    "restarts": 0,
                },
                {
                    "id": "qqbot",
                    "name": "QQ 机器人",
                    "group": "QQ",
                    "status": "waiting",
                    "color": "yellow",
                    "label": "等待登录",
                    "detail": "协议端未登录",
                    "pid": 456,
                    "port": None,
                    "restarts": 1,
                },
                {
                    "id": "comfyui",
                    "name": "ComfyUI",
                    "group": "可选",
                    "status": "stopped",
                    "color": "red",
                    "label": "已停止",
                    "detail": "未启动",
                    "pid": None,
                    "port": 8188,
                    "restarts": 0,
                },
            ],
            "summary": {"running": 1, "yellow": 1, "stopped": 1, "total": 3},
        }

    def restart(self, sid):
        self._check(sid)
        self.calls.append((sid, "restart"))
        return {"ok": True, "status": "restarting"}

    def start(self, sid):
        self._check(sid)
        self.calls.append((sid, "start"))
        return {"ok": True, "status": "starting"}

    def stop(self, sid):
        self._check(sid)
        self.calls.append((sid, "stop"))
        return {"ok": True, "status": "stopping"}

    def restart_all(self):
        self.calls.append(("*", "restart"))
        return {"ok": True, "status": "restarting"}


class SpecsTest(unittest.TestCase):
    def test_default_specs_cover_the_nine_service_windows(self):
        ids = {spec.id for spec in default_specs()}
        self.assertEqual(
            {
                "agent",
                "friend",
                "friend_tunnel",
                "admin",
                "admin_tunnel",
                "snowluma",
                "qqbot",
                "watchdog",
                "comfyui",
            },
            ids,
        )

    def test_admin_tunnel_points_at_5176_and_uses_its_own_url_file(self):
        admin = next(s for s in default_specs() if s.id == "admin_tunnel")
        self.assertEqual("http://127.0.0.1:5176", admin.env["FRIEND_TUNNEL_TARGET"])
        self.assertEqual("admin_url.txt", admin.env["FRIEND_TUNNEL_URL_FILE"])

    def test_agent_command_starts_the_root_entry(self):
        agent = next(s for s in default_specs() if s.id == "agent")
        self.assertTrue(agent.command[-1].endswith("agent.py"))
        self.assertEqual(5174, agent.port)

    def test_comfyui_does_not_start_through_cmd_batch(self):
        """ComfyUI 直接起 python；批处理会派生额外的 cmd/PowerShell 闪窗。"""
        comfy = next(s for s in default_specs() if s.id == "comfyui")
        self.assertNotIn("启动ComfyUI.bat", comfy.command)
        self.assertTrue(any(str(part).endswith("main.py")
                            for part in comfy.command))

    def test_every_service_autostarts_including_watchdog_and_comfyui(self):
        """2026-11-29 用户拍板：控制台一启动就把九张全拉起来。

        看门狗和 ComfyUI 原来都是手动的；ComfyUI 是出图核心，断电重启后没人点
        等于整站不能出图，而且看门狗有 `comfy_seen` 闩、没见过 8188 在线就不会
        救它。看门狗则改成「延后 180 秒」自启——它一起来就探活，撞上服务还在
        启动中会误判 dead 再重启三项服务。
        """
        specs = {s.id: s for s in default_specs()}
        self.assertTrue(specs["agent"].autostart)
        self.assertTrue(specs["comfyui"].autostart)
        self.assertEqual(0, specs["comfyui"].start_delay)
        self.assertTrue(specs["watchdog"].autostart)
        self.assertEqual(180, specs["watchdog"].start_delay)

    def test_launcher_is_minimal_and_restarts_panel_idempotently(self):
        bat = (Path(__file__).resolve().parents[1] / "启动控制台.bat").read_text(
            encoding="utf-8")
        self.assertIn('start "" "%PYW%" -m app.features.control.launch', bat)
        self.assertNotIn("netstat", bat.lower())
        self.assertNotIn("findstr", bat.lower())
        self.assertNotIn("timeout", bat.lower())
        self.assertNotIn("goto wait", bat.lower())

    def test_status_colors_are_three_state(self):
        self.assertEqual("green", status_color("running"))
        for state in ("starting", "restarting", "waiting"):
            self.assertEqual("yellow", status_color(state))
        for state in ("stopped", "error"):
            self.assertEqual("red", status_color(state))

    def test_status_labels_are_human_readable(self):
        self.assertEqual("运行中", status_label("running"))
        self.assertEqual("重启中", status_label("restarting"))
        self.assertEqual("等待登录", status_label("waiting"))
        self.assertEqual("已停止", status_label("stopped"))


class PanelApiTest(unittest.TestCase):
    def setUp(self):
        self.manager = FakeManager()
        self.app = create_app(self.manager, token="test-token")
        self.client = self.app.test_client()

    def test_status_requires_token(self):
        r = self.client.get("/api/status")
        self.assertEqual(401, r.status_code)

    def test_status_returns_nine_cards_payload(self):
        r = self.client.get("/api/status", headers={"X-Control-Token": "test-token"})
        self.assertEqual(200, r.status_code)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(3, len(data["services"]))
        self.assertEqual("green", data["services"][0]["color"])

    def test_restart_calls_manager_once(self):
        r = self.client.post(
            "/api/services/agent/restart",
            headers={"X-Control-Token": "test-token"},
        )
        self.assertEqual(200, r.status_code)
        self.assertEqual([("agent", "restart")], self.manager.calls)
        self.assertEqual("restarting", r.get_json()["status"])

    def test_start_and_stop_routes(self):
        self.client.post(
            "/api/services/qqbot/start",
            headers={"X-Control-Token": "test-token"},
        )
        self.client.post(
            "/api/services/qqbot/stop",
            headers={"X-Control-Token": "test-token"},
        )
        self.assertEqual([("qqbot", "start"), ("qqbot", "stop")], self.manager.calls)

    def test_unknown_service_is_404(self):
        r = self.client.post(
            "/api/services/nope/restart",
            headers={"X-Control-Token": "test-token"},
        )
        self.assertEqual(404, r.status_code)

    def test_page_injects_token_and_is_square_dashboard(self):
        r = self.client.get("/")
        self.assertEqual(200, r.status_code)
        html = r.get_data(as_text=True)
        self.assertIn("test-token", html)
        self.assertIn("服务控制台", html)
        self.assertIn("grid-template-columns: repeat(3", html)
        self.assertEqual("no-store", r.headers.get("Cache-Control"))

    def test_page_has_a_separate_restart_console_button(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("重启控制台", html)
        self.assertIn("/api/panel/restart", html)

    def test_restart_console_route_requires_token(self):
        panel_module._PANEL_RESTARTING = False
        r = self.client.post("/api/panel/restart")
        self.assertEqual(401, r.status_code)
        self.assertFalse(panel_module._PANEL_RESTARTING)

    def test_restart_console_route_spawns_only_a_replacement(self):
        panel_module._PANEL_RESTARTING = False
        with patch.object(panel_module, "_spawn_replacement") as spawn, \
                patch.object(panel_module, "_exit_process") as exit_process:
            r = self.client.post(
                "/api/panel/restart",
                headers={"X-Control-Token": "test-token"},
            )
        self.assertEqual(200, r.status_code)
        self.assertEqual("restarting", r.get_json()["status"])
        spawn.assert_called_once()
        panel_module._PANEL_RESTARTING = False

    def test_restart_console_does_not_spawn_twice(self):
        panel_module._PANEL_RESTARTING = True
        try:
            with patch.object(panel_module, "_spawn_replacement") as spawn:
                r = self.client.post(
                    "/api/panel/restart",
                    headers={"X-Control-Token": "test-token"},
                )
            self.assertEqual(200, r.status_code)
            self.assertTrue(r.get_json()["busy"])
            spawn.assert_not_called()
        finally:
            panel_module._PANEL_RESTARTING = False

    def test_replacement_console_does_not_autostart_other_services(self):
        with patch.object(panel_module.subprocess, "Popen") as popen:
            panel_module._spawn_replacement()
        kwargs = popen.call_args.kwargs
        self.assertEqual("0", kwargs["env"]["CONTROL_AUTOSTART"])
        self.assertEqual("1", kwargs["env"]["CONTROL_NO_BROWSER"])
        self.assertEqual("1", kwargs["env"]["CONTROL_WAIT_FREE"])


class ControlLaunchTest(unittest.TestCase):
    def test_existing_panel_is_replaced_without_autostart(self):
        with patch.object(launch_module, "panel_pid", return_value=13516), \
                patch.object(launch_module, "spawn_panel") as spawn, \
                patch.object(launch_module, "_taskkill") as kill, \
                patch.object(launch_module.logging, "basicConfig"):
            self.assertEqual(0, launch_module.main())
        spawn.assert_called_once_with(autostart=False, open_browser=True)
        kill.assert_called_once_with(13516)

    def test_cold_start_keeps_autostart(self):
        with patch.object(launch_module, "panel_pid", return_value=None), \
                patch.object(launch_module, "spawn_panel") as spawn, \
                patch.object(launch_module.logging, "basicConfig"):
            self.assertEqual(0, launch_module.main())
        spawn.assert_called_once_with(autostart=True, open_browser=True)

    def test_taskkill_never_uses_tree_flag(self):
        with patch.object(launch_module.subprocess, "run") as run:
            launch_module._taskkill(1234)
        cmd = run.call_args.args[0]
        self.assertIn("/PID", cmd)
        self.assertIn("1234", cmd)
        self.assertNotIn("/T", cmd)


class ControlTokenTest(unittest.TestCase):
    """令牌必须跨进程重启保持不变。

    2026-12-07 现场：看门狗把控制台重新拉起，新进程生成了新随机 token，用户
    浏览器里开着的旧页面每个 /api 都回 401，被当成「控制台又掉了」。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ctl_token_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _state(self, name):
        return str(Path(self.tmp) / name)

    def test_token_is_persisted_and_reused(self):
        with patch.object(panel_module, "state_path", self._state):
            first = panel_module._control_token()
            second = panel_module._control_token()
        self.assertGreaterEqual(len(first), 16)
        self.assertEqual(first, second)
        self.assertEqual(
            first,
            (Path(self.tmp) / "control_token.txt").read_text(encoding="utf-8"),
        )

    def test_short_or_broken_file_is_regenerated(self):
        path = Path(self.tmp) / "control_token.txt"
        path.write_text("short", encoding="utf-8")
        with patch.object(panel_module, "state_path", lambda name: str(path)):
            got = panel_module._control_token()
        self.assertGreaterEqual(len(got), 16)
        self.assertNotEqual("short", got)

    def test_unwritable_state_still_returns_usable_token(self):
        """落盘失败不能把控制台拦死，退回临时 token。"""
        with patch.object(panel_module, "state_path",
                          lambda name: "Z:/no/such/dir/" + name):
            got = panel_module._control_token()
        self.assertGreaterEqual(len(got), 16)

    def test_create_app_reuses_the_same_token_across_restarts(self):
        with patch.object(panel_module, "state_path", self._state):
            first = create_app(FakeManager())
            second = create_app(FakeManager())
        self.assertEqual(first.config["CONTROL_TOKEN"],
                         second.config["CONTROL_TOKEN"])

    def test_explicit_token_wins_over_the_file(self):
        with patch.object(panel_module, "state_path", self._state):
            app = create_app(FakeManager(), token="explicit")
        self.assertEqual("explicit", app.config["CONTROL_TOKEN"])


class PanelRestartHelperTest(unittest.TestCase):
    def test_waits_until_old_console_releases_5177(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]

        def close_later():
            time.sleep(0.6)
            server.close()

        closer = threading.Thread(target=close_later)
        closer.start()
        try:
            self.assertTrue(panel_module._wait_for_port_free(port, timeout=3.0))
        finally:
            closer.join(timeout=2.0)
            try:
                server.close()
            except OSError:
                pass


class ComfyZombieTest(unittest.TestCase):
    """控制台不能只看「PID 在不在」：半死的 ComfyUI 会永远挡住启动。

    2026-12-10 现场：8188 的 listen socket 被打成 `[WinError 64]` 之后，进程
    和 8GB 显存还焊着，但端口没人监听。面板一直显示「启动中 · PID 10472」，
    用户点两次启动都 200、进程一动没动（PID 没变，`started_at` 却被刷新，
    于是永远显示「1 分钟」）。
    """

    def setUp(self):
        specs = default_specs()
        self.spec = next(s for s in specs if s.id == "comfyui")
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        self.mgr = manager_module.ServiceManager(specs=[self.spec], root=root)

    def _launch(self, existing, port_open, age):
        """跑一次 `_launch`，把真起进程那步全换成探针。"""
        killed, spawned = [], []
        fake_proc = Mock()
        fake_proc.pid = 999
        fake_proc.poll.return_value = None

        def _spawn(spec):
            spawned.append(spec.id)
            return fake_proc, {}

        with patch.object(self.mgr, "_existing_comfy_pids",
                          return_value=existing), \
             patch.object(self.mgr, "_port_open", return_value=port_open), \
             patch.object(self.mgr, "_oldest_age", return_value=age), \
             patch.object(self.mgr, "_kill_pid",
                          side_effect=lambda pid, tree=True: killed.append(pid)), \
             patch.object(self.mgr, "_wait_existing",
                          return_value=("starting", "等旧进程")), \
             patch.object(self.mgr, "_wait_ready",
                          return_value=("running", "在跑")), \
             patch.object(self.mgr, "_spawn", side_effect=_spawn):
            self.mgr._launch(self.spec, "启动失败")
        return killed, spawned

    def test_zombie_is_cleared_then_a_real_process_starts(self):
        killed, spawned = self._launch([10472, 23708], port_open=False, age=500)
        self.assertEqual(killed, [10472, 23708])
        self.assertEqual(spawned, ["comfyui"])
        self.assertEqual(self.mgr._states["comfyui"].status, "running")

    def test_young_process_is_left_alone(self):
        """还在正常启动窗口里（<90 秒）的进程不许动——它可能正加载权重。"""
        killed, spawned = self._launch([10472], port_open=False, age=20)
        self.assertEqual(killed, [])
        self.assertEqual(spawned, [])
        self.assertEqual(self.mgr._states["comfyui"].status, "starting")

    def test_port_open_means_it_is_simply_already_running(self):
        killed, spawned = self._launch([10472], port_open=True, age=500)
        self.assertEqual(killed, [])
        self.assertEqual(spawned, [])

    def test_unknown_age_is_treated_as_still_starting(self):
        """问不到进程年龄（psutil 缺/权限不足）就别硬杀。"""
        killed, spawned = self._launch([10472], port_open=False, age=None)
        self.assertEqual(killed, [])
        self.assertEqual(spawned, [])


if __name__ == "__main__":
    unittest.main()
