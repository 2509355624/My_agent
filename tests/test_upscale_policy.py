"""末尾像素放大旁路的两层开关（2026-12-14）。

背景：`state/image_upscale_policy.json` 从 2026-11-29 起是**全局旁路**——
12GB 卡在采样刚结束、模型刚卸载那一步开 4~6GB 卷积张量会拖成 0x116，所以
按用户拍板「全站取消末尾放大」。

2026-12-14 用户改口：「让 krea2 吃到这个，反正它只要 1 分钟」。krea2 族末尾
换成 4x 写实超分 + 0.5 降采样（治头发锯齿，见 `test_image_channels.
Krea2ChannelTest.test_final_pixel_upscale_is_4x_then_halved_to_2x`），单张只多
7s，值得吃。但其余 100 多个渠道不能跟着一起放大，于是开关拆成两层：

- `bypass`：全站总闸（仍为 true）
- `keep_upscale`：白名单，放行的渠道**照常跑放大**（条目是目录名，或以
  `-` / `*` 结尾做前缀匹配，`krea2-` 覆盖整族 8 条）

本文件不设桩，测的是真实函数——`test_image_channels` 那边把
`upscale_bypass_enabled` 打成了 `lambda path=None: False`，所以在那个文件里
测不到白名单。
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from app.core import skills as _skills

SKILLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "skills")

KREA2 = ["krea2-anime2real", "krea2-asianmix", "krea2-coscandid", "krea2-creamy",
         "krea2-general", "krea2-jiguang", "krea2-shanliang", "krea2-xianshi"]


class UpscalePolicyTest(unittest.TestCase):

    def _policy(self, data):
        """把开关文件换成一个临时文件，返回它的路径（用例结束自动删）。"""
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        patcher = mock.patch.object(_skills, "UPSCALE_POLICY_FILE", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(os.remove, path)
        return path

    def _path(self, name):
        return os.path.join(SKILLS, name, "workflow.json")

    def test_whitelisted_channel_keeps_its_upscale(self):
        """白名单里的渠道：函数说不旁路，加载出来的骨架里放大节点还在。"""
        self._policy({"bypass": True, "keep_upscale": ["krea2-"]})
        for name in KREA2:
            with self.subTest(channel=name):
                path = self._path(name)
                self.assertFalse(_skills.upscale_bypass_enabled(path), name)
                wf = _skills.load_workflow(path, apply_policy=True)
                types = {n.get("class_type") for n in wf.values()}
                self.assertIn("ImageUpscaleWithModel", types, name)
                self.assertIn("ImageScaleBy", types, name)

    def test_other_channels_still_bypassed_globally(self):
        self._policy({"bypass": True, "keep_upscale": ["krea2-"]})
        for name in ("anima-line", "qwen_image_v1", "hd_3_clear"):
            with self.subTest(channel=name):
                path = self._path(name)
                self.assertTrue(_skills.upscale_bypass_enabled(path), name)
                wf = _skills.load_workflow(path, apply_policy=True)
                types = {n.get("class_type") for n in wf.values()}
                self.assertNotIn("ImageUpscaleWithModel", types, name)

    def test_empty_whitelist_is_the_old_global_behaviour(self):
        """没有白名单时行为和 2026-11-29 完全一致：一律旁路。"""
        self._policy({"bypass": True})
        for name in ("krea2-asianmix", "anima-line"):
            with self.subTest(channel=name):
                self.assertTrue(
                    _skills.upscale_bypass_enabled(self._path(name)), name)

    def test_master_switch_off_means_everyone_upscales(self):
        """总闸关掉（false）= 大家都不旁路，白名单这时候不起作用。"""
        self._policy({"bypass": False, "keep_upscale": ["krea2-"]})
        for name in ("krea2-asianmix", "anima-line"):
            with self.subTest(channel=name):
                self.assertFalse(
                    _skills.upscale_bypass_enabled(self._path(name)), name)

    def test_switching_bypass_does_not_wipe_the_whitelist(self):
        """管理页那个开关只改 `bypass`，别把白名单顺手抹掉。

        2026-11-29 那一版 `set_upscale_bypass` 是**整份覆写** `{"bypass": x}`，
        白名单加进来之后就会在点一次开关时静默丢失。
        """
        path = self._policy({"bypass": True, "keep_upscale": ["krea2-"]})
        self.assertTrue(_skills.set_upscale_bypass(False))
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["keep_upscale"], ["krea2-"])
        self.assertFalse(data["bypass"])

    def test_path_without_skill_name_falls_back_to_global(self):
        """猜不出渠道名时按全局口径走，不因为路径陌生就放行放大。"""
        self._policy({"bypass": True, "keep_upscale": ["krea2-"]})
        for path in ("", None, "/tmp/somewhere/workflow.json", "skills/"):
            with self.subTest(path=path):
                self.assertTrue(_skills.upscale_bypass_enabled(path))

    def test_bypassed_krea2_still_degrades_scale_to_one(self):
        """krea2 万一被旁路（总闸关或者白名单被删），`ImageScaleBy` 必须还原成 1.0。

        这条链现在是 `4x → ImageScaleBy(0.5)`：放大节点摘掉后如果 0.5 留着，
        解码结果会被再压一半（1248×1824 → 624×912），比不放大还糊。
        `bypass_image_upscale` 已经处理 `silver-hd` 的 4x→0.75，这里钉住 krea2
        同款情形。
        """
        path = self._path("krea2-asianmix")
        wf = _skills.load_workflow(path, apply_policy=False)
        self.assertIn("ImageScaleBy", {n.get("class_type") for n in wf.values()})
        wf = _skills.bypass_image_upscale(wf)
        types = {n.get("class_type") for n in wf.values()}
        self.assertNotIn("ImageUpscaleWithModel", types)
        self.assertNotIn("UpscaleModelLoader", types)
        scale_ids = [k for k, n in wf.items()
                     if n.get("class_type") == "ImageScaleBy"]
        self.assertEqual(len(scale_ids), 1)
        self.assertEqual(float(wf[scale_ids[0]]["inputs"]["scale_by"]), 1.0)
        # 直连解码节点
        decode = [k for k, n in wf.items()
                  if n.get("class_type") == "VAEDecode"][0]
        self.assertEqual(wf[scale_ids[0]]["inputs"]["image"], [decode, 0])


if __name__ == "__main__":
    unittest.main()
