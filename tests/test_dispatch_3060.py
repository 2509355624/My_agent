# -*- coding: utf-8 -*-
"""3060 远程算力分流纯函数测试：零网络、零显卡、零队列副作用。"""

import unittest

from unittest.mock import patch

from app.features.image import dispatch_3060 as disp


class DispatchEligibilityTest(unittest.TestCase):
    def _ok_kwargs(self, **over):
        kw = dict(
            skill="miao", enabled=True, token="secret-token",
            allowed_skills=("miao", "anima_clear"),
            local_busy=True, remote_ready=True, remote_can_accept=True,
            remote_depth=0, remote_max_queue=2,
        )
        kw.update(over)
        return kw

    def test_whitelist_skill_with_idle_remote_and_busy_local_routes_remote(self):
        for skill in ("miao", "anima_clear"):
            with self.subTest(skill=skill):
                self.assertTrue(disp.should_route_remote(**self._ok_kwargs(skill=skill)))

    def test_non_whitelist_heavy_skill_stays_local(self):
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(skill="krea2-general")))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(skill="rs35")))

    def test_disabled_or_missing_token_stays_local(self):
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(enabled=False)))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(token="")))

    def test_i2i_and_priority_batch_stay_local(self):
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(i2i_src=b"png")))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(nai_i2i={"image": "x"})))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(priority=True)))
        wf_ph = {"1": {"inputs": {"image": "__I2I_SRC__"}}}
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(workflow=wf_ph)))
        wf_ph2 = {"1": {"inputs": {"image": "__SOURCE_IMAGE__"}}}
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(workflow=wf_ph2)))

    def test_local_idle_keeps_single_job_on_5070(self):
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(local_busy=False)))

    def test_remote_unavailable_or_full_stays_local(self):
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(remote_ready=False)))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(remote_can_accept=False)))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(remote_depth=2)))
        self.assertFalse(disp.should_route_remote(**self._ok_kwargs(remote_depth=3)))

    def test_run_timeout_uses_larger_of_channel_and_floor(self):
        self.assertEqual(disp.run_timeout_seconds(180, 420), 420.0)
        self.assertEqual(disp.run_timeout_seconds(600, 420), 600.0)

    def test_config_exposes_remote_constants_and_disabled_in_test_process(self):
        from app.core.config import image as image_cfg
        self.assertFalse(image_cfg.REMOTE_3060_ENABLED)
        self.assertIn("miao", image_cfg.REMOTE_3060_SKILLS)
        self.assertTrue(image_cfg.REMOTE_3060_WS_URL.startswith("ws://"))


class RouteChannelCrossProcessTest(unittest.TestCase):
    """_route_channel 的 local_busy 必须看到别的进程占卡/排队（网页 vs QQ）。"""

    def _route(self, skill, pending_total=0, holder=None, own_depth=0, remote_ok=(True, True)):
        from app.features.image import jobs

        with patch.object(jobs, "REMOTE_3060_ENABLED", True), \
             patch.object(jobs, "REMOTE_3060_TOKEN", "tok"), \
             patch.object(jobs, "REMOTE_3060_SKILLS", ("miao", "hd_3_clear", "rs-35")), \
             patch.object(jobs._COMFY, "depth", return_value=own_depth), \
             patch.object(jobs.comfy_gate, "pending_total", return_value=pending_total), \
             patch.object(jobs.comfy_gate, "holder", return_value=holder), \
             patch.object(jobs, "_remote_route_ready", return_value=remote_ok):
            return jobs._route_channel(skill)

    def test_other_process_pending_routes_whitelist_to_3060(self):
        # 模拟网页 agent.py 正在 ComfyUI 排队，本进程 QQ qq_bot 内存队列为空
        from app.features.image import jobs
        ch = self._route("hd_3_clear", pending_total=3, holder=None, own_depth=0)
        self.assertIs(ch, jobs._GPU3060)

    def test_other_process_holder_without_pending_still_busy(self):
        from app.features.image import jobs
        ch = self._route("rs-35", pending_total=0, holder={"pid": 1234}, own_depth=0)
        self.assertIs(ch, jobs._GPU3060)

    def test_truly_idle_local_keeps_whitelist_on_5070(self):
        from app.features.image import jobs
        ch = self._route("hd_3_clear", pending_total=0, holder=None, own_depth=0)
        self.assertIs(ch, jobs._COMFY)

    def test_moss_rs_base_channel_never_routed_to_3060(self):
        from app.features.image import jobs
        # moss-rs 是 RS-MOSS 底模基础渠道，不是 rs-35 画风；3060 未部署，必须留本机
        ch = self._route("moss-rs", pending_total=3, holder={"pid": 1234}, own_depth=0)
        self.assertIs(ch, jobs._COMFY)

    def test_busy_local_but_3060_cannot_accept_stays_local(self):
        from app.features.image import jobs
        ch = self._route("hd_3_clear", pending_total=3, holder=None, remote_ok=(True, False))
        self.assertIs(ch, jobs._COMFY)


class RemotePrewarmTest(unittest.TestCase):
    def test_prewarm_noop_when_disabled(self):
        from app.features.image import remote_3060
        with patch("app.core.config.image.REMOTE_3060_ENABLED", False), \
             patch.object(remote_3060, "get_client") as gc:
            self.assertFalse(remote_3060.prewarm_client())
            gc.assert_not_called()

    def test_prewarm_starts_background_get_client_when_enabled(self):
        import threading
        from app.features.image import remote_3060
        called = threading.Event()

        def _fake_get():
            called.set()
            return object()

        with patch("app.core.config.image.REMOTE_3060_ENABLED", True), \
             patch("app.core.config.image.REMOTE_3060_TOKEN", "tok"), \
             patch.object(remote_3060, "get_client", side_effect=_fake_get):
            self.assertTrue(remote_3060.prewarm_client())
            self.assertTrue(called.wait(2.0))


if __name__ == "__main__":
    unittest.main()
