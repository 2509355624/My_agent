# -*- coding: utf-8 -*-
"""3060 远程算力分流纯函数测试：零网络、零显卡、零队列副作用。"""

import unittest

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


if __name__ == "__main__":
    unittest.main()
