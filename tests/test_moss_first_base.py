# -*- coding: utf-8 -*-
"""MOSS 跑图台 · 一次采样底模可选（2026-12-20）。

锁这些不变量：
1. 正常作品集 / 画风库出图可以指定一次采样底模（moss-qunyou / moss-yume / moss-rs），
   后端按所选底模提交 skill，任务落 MOSS 自己的 _staging 且 src=mosspad；
2. 画风库和作品集页启用「一次采样底模」下拉，并按 LoRA 文件名跨底模映射；
3. 预设空间继续锁定：页面不渲染/不传 baseSwitch，仍使用空间快照底模。
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import app as app_pkg  # noqa: F401
from app.features.image import lora_slots
from app.features.mosspad import routes as R

REPO = Path(__file__).resolve().parent.parent


def _app():
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(R.bp)
    a.config["TESTING"] = True
    return a


class FirstBaseApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mosspad_fb_")
        self._orig = {k: getattr(R, k) for k in (
            "ROOT", "COLS_DIR", "LIB_DIR", "COVER_DIR", "PAD_DIR", "PS_DIR",
            "STYLES_JSON", "SEED_SRC_DIR", "_owner", "_watch")}
        self._orig_enq = R.gen_api._enqueue_job
        R.ROOT = self.tmp
        R.COLS_DIR = os.path.join(self.tmp, "作品集")
        R.LIB_DIR = os.path.join(self.tmp, "画风库")
        R.COVER_DIR = os.path.join(R.LIB_DIR, "画风封面")
        R.PAD_DIR = os.path.join(R.LIB_DIR, "生图页")
        R.PS_DIR = os.path.join(R.LIB_DIR, "预设空间")
        R.STYLES_JSON = os.path.join(R.LIB_DIR, "styles.json")
        R.SEED_SRC_DIR = os.path.join(self.tmp, "seed")
        R._ensure_dirs()
        self._enq = []
        R._owner = lambda: "tester"
        R._watch = lambda *a, **k: None

        def fake_enqueue(payload, owner="", src=""):
            self._enq.append(dict(payload, owner=owner, src=src))
            return {"id": "job-%d" % len(self._enq), "state": "running"}, ""
        R.gen_api._enqueue_job = fake_enqueue
        R._save_col("pad", {"name": "生图页", "created": 1, "works": [], "cards": []})
        self.client = _app().test_client()

    def tearDown(self):
        R.gen_api._enqueue_job = self._orig_enq
        for k, v in self._orig.items():
            setattr(R, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_normal_pad_gen_accepts_chosen_first_base(self):
        slots = lora_slots.read_slots(R._wf("moss-yume"))
        s4 = next(x for x in slots if x["slot"] == 4)
        r = self.client.post("/api/mosspad/gen", json={
            "col": "pad", "base": "moss-yume",
            "loras": [{"slot": 4, "name": s4["name"], "strength": 0.7, "on": True}],
            "prompt": "compare base", "width": 896, "height": 1344,
            "steps": 30, "cfg": 3.5, "seed": None})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        card = r.get_json()["card"]
        self.assertEqual(card["base"], "moss-yume")
        self.assertEqual(card["loras"][0]["name"], s4["name"])
        self.assertEqual(card["loras"][0]["slot"], 4)
        job = self._enq[-1]
        self.assertEqual(job["skill"], "moss-yume")
        self.assertEqual(job["src"], "mosspad")
        self.assertEqual(job["out_dir"], "web/moss跑图台/_staging")
        on = [x for x in job["loras"] if x.get("on")]
        self.assertEqual([x["name"] for x in on], [s4["name"]])
        self.assertEqual(on[0]["strength"], 0.7)


class FirstBaseFrontendTest(unittest.TestCase):
    def _read(self, name):
        return (REPO / "web" / name).read_text(encoding="utf-8")

    def test_shared_params_has_base_selector_and_remap(self):
        js = self._read("moss_pad.js")
        for needle in ("一次采样底模", "baseSwitch", "remapLoras", "onBase",
                       "setBases"):
            self.assertIn(needle, js)
        self.assertIn("bsMo.disabled = true", js)

    def test_styles_and_works_enable_base_switch(self):
        for name in ("moss_styles.html", "moss_pad.html"):
            s = self._read(name)
            self.assertIn("baseSwitch: true", s, name)
            self.assertIn("onBase", s, name)
        self.assertIn("M.remapLoras", self._read("moss_styles.html"))
        self.assertIn("M.remapLoras", self._read("moss_pad.html"))

    def test_preset_space_stays_locked_without_base_switch(self):
        s = self._read("moss_preset.html")
        self.assertNotIn("baseSwitch", s)
        self.assertIn("M.composer(null, gen)", s)
        self.assertIn("meta.preset.base", s)


if __name__ == "__main__":
    unittest.main()
