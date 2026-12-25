# -*- coding: utf-8 -*-
"""MOSS 二次采样（app/features/image/moss_hires.py）测试。

钉住三件事：
1. 默认关 / 参数规整（步数默认 15、模型三选一、越界 400 文案）；
2. 开了以后在真实 MOSS 底模模板（moss-rs）上插的东西对：
   LatentUpscaleBy ×1.2 接第一段 KSampler、第二段 KSampler 用所选底模的
   UNETLoader + 克隆的 ModelSampling/SkipLayer 链、VAEDecode 改接第二段、
   第一段与 MOSSLoRAToggle 原样不动；
3. 三选一底模确实换成了对应的 unet 与原生 cfg / 采样器（官方 / YUME / Realskin），
   且第二段不挂在 LoRA 上。
"""

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.features.image import moss_hires
from app.features.image.routes import generate_image_build

BASE_SKILL = "moss-rs"
UNET = {
    "qunyou": "moss_image_sft_int8_convrot.safetensors",
    "yume": "MossYume_v02_int8_convrot.safetensors",
    "rs": "MiaoMiao RealSkin MOSS SFT 1.0 INT8.safetensors",
}


def _wf(skill=BASE_SKILL, prompt="1girl", seed=12345):
    wf = generate_image_build(skill, prompt, seed)
    assert wf, "模板 %s 没加载出来" % skill
    return copy.deepcopy(wf)


class NormalizeTest(unittest.TestCase):
    def test_none_is_default_off(self):
        opts, err = moss_hires.normalize(None)
        self.assertIsNone(err)
        self.assertEqual(opts, {"on": False, "steps": 15, "model": "rs"})

    def test_defaults_shape_and_options(self):
        self.assertEqual(moss_hires.defaults(),
                         {"on": False, "steps": 15, "model": "rs"})
        ids = [o["id"] for o in moss_hires.options()]
        self.assertEqual(ids, ["qunyou", "yume", "rs"])

    def test_steps_and_model_roundtrip(self):
        opts, err = moss_hires.normalize({"on": True, "steps": "20", "model": "yume"})
        self.assertIsNone(err)
        self.assertEqual(opts, {"on": True, "steps": 20, "model": "yume"})

    def test_blank_steps_falls_back_to_15(self):
        for v in ("", "  ", None):
            opts, err = moss_hires.normalize({"on": True, "steps": v})
            self.assertIsNone(err, repr(v))
            self.assertEqual(opts["steps"], 15)

    def test_bad_values_rejected(self):
        for raw in ({"on": True, "steps": 0}, {"on": True, "steps": "abc"},
                    {"on": True, "model": "nope"}, "x"):
            opts, err = moss_hires.normalize(raw)
            self.assertIsNone(opts, repr(raw))
            self.assertTrue(err, repr(raw))


class ApplyTest(unittest.TestCase):
    def test_off_leaves_workflow_untouched(self):
        wf = _wf()
        before = copy.deepcopy(wf)
        self.assertEqual(moss_hires.apply(wf, {"on": False}), 0)
        self.assertEqual(wf, before)
        self.assertEqual(moss_hires.apply(wf, None), 0)
        self.assertEqual(wf, before)

    def test_default_second_pass_structure(self):
        wf = _wf()
        base_before = copy.deepcopy(wf["70"])
        n = moss_hires.apply(wf, {"on": True, "steps": 15, "model": "rs"}, seed=777)
        self.assertGreater(n, 0)
        # 第一段原样不动
        self.assertEqual(wf["70"], base_before)
        # 新节点：UNETLoader / SkipLayer / ModelSampling / LatentUpscaleBy / KSampler
        new_ids = set(wf) - {"1", "2", "3", "10", "30", "40", "50", "51", "60", "70", "80", "90"}
        self.assertTrue(new_ids, "没有插入新节点")
        by_ct = {}
        for nid in new_ids:
            by_ct.setdefault(wf[nid]["class_type"], []).append(nid)
        for ct in ("UNETLoader", "SkipLayerGuidanceDiTSimple", "ModelSamplingAuraFlow",
                   "LatentUpscaleBy", "KSampler"):
            self.assertIn(ct, by_ct, "缺节点 %s" % ct)
        hi = wf[by_ct["KSampler"][0]]["inputs"]
        up = wf[by_ct["LatentUpscaleBy"][0]]["inputs"]
        # 放大：接第一段输出，×1.2 nearest-exact
        self.assertEqual(up["samples"], ["70", 0])
        self.assertEqual(up["scale_by"], 1.2)
        self.assertEqual(up["upscale_method"], "nearest-exact")
        # 第二段采样器：接放大后的 latent、15 步、d0.25、Realskin 原生 cfg/采样器
        self.assertEqual(hi["latent_image"], [by_ct["LatentUpscaleBy"][0], 0])
        self.assertEqual(hi["steps"], 15)
        self.assertEqual(hi["denoise"], 0.25)
        self.assertEqual(hi["seed"], 777)
        self.assertEqual(hi["cfg"], 2.5)
        self.assertEqual(hi["sampler_name"], "er_sde")
        self.assertEqual(hi["scheduler"], "simple")
        # 第二段模型链：UNETLoader(Realskin) → SLG → AuraFlow → KSampler，不经过 MOSSLoRAToggle
        unet_id = by_ct["UNETLoader"][0]
        self.assertEqual(wf[unet_id]["inputs"]["unet_name"], UNET["rs"])
        hi_src = wf[hi["model"][0]]
        self.assertEqual(hi_src["class_type"], "ModelSamplingAuraFlow")
        slg = wf[hi_src["inputs"]["model"][0]]
        self.assertEqual(slg["class_type"], "SkipLayerGuidanceDiTSimple")
        self.assertEqual(slg["inputs"]["model"], [unet_id, 0])
        self.assertEqual(slg["inputs"]["single_layers"], "22")
        # 第一段输出的消费者改接第二段（VAEDecodeTiled.samples）
        self.assertEqual(wf["80"]["inputs"]["samples"], [by_ct["KSampler"][0], 0])
        # 第一段仍挂在 MOSSLoRAToggle 的链上
        self.assertEqual(wf["70"]["inputs"]["model"], ["40", 0])

    def test_model_choice_switches_unet_and_native_sampler(self):
        for key, label in (("qunyou", "官方"), ("yume", "YUME")):
            wf = _wf()
            moss_hires.apply(wf, {"on": True, "steps": 18, "model": key}, seed=1)
            unets = [nd for nd in wf.values() if nd["class_type"] == "UNETLoader"
                     and nd["inputs"]["unet_name"] == UNET[key]]
            self.assertEqual(len(unets), 1, label)
            hi = next(nd["inputs"] for nd in wf.values()
                      if nd["class_type"] == "KSampler"
                      and nd["inputs"]["denoise"] == 0.25)
            self.assertEqual(hi["steps"], 18)
            self.assertEqual(hi["cfg"], 3.5)
            self.assertEqual(hi["sampler_name"], "euler")
            self.assertEqual(hi["scheduler"], "sgm_uniform")

    def test_second_pass_does_not_use_lora_toggle(self):
        wf = _wf()
        moss_hires.apply(wf, {"on": True}, seed=2)
        toggle_id = next(nid for nid, nd in wf.items()
                         if nd["class_type"] == "MOSSLoRAToggle")
        hi = next(nd["inputs"] for nd in wf.values()
                  if nd["class_type"] == "KSampler" and nd["inputs"]["denoise"] == 0.25)
        # 第二段模型链上没有任何节点引用 MOSSLoRAToggle
        cur = hi["model"]
        seen = set()
        while isinstance(cur, list) and cur:
            nid = str(cur[0])
            self.assertNotEqual(nid, toggle_id)
            self.assertNotIn(nid, seen, "模型链绕圈了")
            seen.add(nid)
            nd = wf.get(nid) or {}
            if nd.get("class_type") == "UNETLoader":
                break
            cur = (nd.get("inputs") or {}).get("model")
        else:
            self.fail("第二段模型链没走到 UNETLoader")

    def test_apply_steps_then_hires_keeps_15(self):
        # _run 里的顺序：先 apply_steps(30)，再插二次采样 → 第二段仍是 15 步
        from app.features.image import gen_steps
        wf = _wf()
        gen_steps.apply_steps(wf, 30)
        moss_hires.apply(wf, {"on": True, "steps": 15}, seed=3)
        self.assertEqual(wf["70"]["inputs"]["steps"], 30)
        hi = next(nd["inputs"] for nd in wf.values()
                  if nd["class_type"] == "KSampler" and nd["inputs"]["denoise"] == 0.25)
        self.assertEqual(hi["steps"], 15)
        self.assertEqual(gen_steps.describe(wf), "30+15")


if __name__ == "__main__":
    unittest.main()