# -*- coding: utf-8 -*-
"""MOSS 画风库热同步：新增 / 改名 / 删除画风时立即同步 QQ 渠道。"""
import json
import os
import shutil
import tempfile
import unittest

import app as app_pkg  # noqa: F401
from app.core import skills as core_skills
from app.features.bench import api as runbench_api
from app.features.image import lora_slots
from app.features.mosspad import routes as R
from app.features.mosspad import style_sync


def _app():
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(R.bp)
    a.config["TESTING"] = True
    return a


class StyleHotSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mosspad_sync_")
        self._orig = {k: getattr(R, k) for k in (
            "ROOT", "COLS_DIR", "LIB_DIR", "COVER_DIR", "PAD_DIR", "PS_DIR",
            "STYLES_JSON", "SEED_SRC_DIR", "_owner", "_watch")}
        self._orig_paths = (
            style_sync.SKILLS_DIR, style_sync.REPO_ROOT,
            lora_slots.SKILLS_DIR, core_skills.SKILLS_DIR,
        )
        R.ROOT = self.tmp
        R.COLS_DIR = os.path.join(self.tmp, "作品集")
        R.LIB_DIR = os.path.join(self.tmp, "画风库")
        R.COVER_DIR = os.path.join(R.LIB_DIR, "画风封面")
        R.PAD_DIR = os.path.join(R.LIB_DIR, "生图页")
        R.PS_DIR = os.path.join(R.LIB_DIR, "预设空间")
        R.STYLES_JSON = os.path.join(R.LIB_DIR, "styles.json")
        R.SEED_SRC_DIR = os.path.join(self.tmp, "seed")
        R._owner = lambda: "tester"
        R._watch = lambda *a, **k: None

        temp_skills = os.path.join(self.tmp, "skills")
        shutil.copytree(os.path.join("skills", "moss-rs"),
                        os.path.join(temp_skills, "moss-rs"))
        style_sync.SKILLS_DIR = temp_skills
        style_sync.REPO_ROOT = self.tmp
        lora_slots.SKILLS_DIR = temp_skills
        core_skills.SKILLS_DIR = temp_skills
        R._ensure_dirs()
        R._save_col("pad", {"name": "生图页", "created": 1, "works": [], "cards": []})
        slots = lora_slots.read_slots(R._wf("moss-rs"))
        self.slot = next(s for s in slots if s.get("on"))
        R._save_styles([])
        self.client = _app().test_client()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(R, k, v)
        (style_sync.SKILLS_DIR, style_sync.REPO_ROOT,
         lora_slots.SKILLS_DIR, core_skills.SKILLS_DIR) = self._orig_paths
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add_pad_card(self):
        col = R._load_col("pad")
        col["cards"] = [{
            "no": 1, "idx": 1, "rev": 1, "file": "01.png", "state": "done",
            "prompt": "test", "base": "moss-rs",
            "loras": [{"slot": self.slot["slot"], "name": self.slot["name"],
                       "strength": 0.8}],
        }]
        R._save_col("pad", col)
        with open(os.path.join(R.PAD_DIR, "01.png"), "wb") as f:
            f.write(b"\x89PNG fake")

    def test_create_style_from_preset_space_uses_card_image_and_locked_loras(self):
        self._add_pad_card()
        r = self.client.post("/api/mosspad/col/pad/card/1/preset-space")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        psid = r.get_json()["space"]["id"]
        sp = R._load_col(psid)
        sp["cards"] = [
            {"no": 1, "idx": 1, "rev": 1, "file": "01.png", "state": "done",
             "prompt": "p1", "base": "moss-yume",
             "loras": [{"slot": 9, "name": "evil.safetensors", "strength": 2}]},
            {"no": 2, "idx": 2, "rev": 1, "file": "02.png", "state": "done",
             "prompt": "p2", "base": "moss-yume",
             "loras": [{"slot": 9, "name": "evil.safetensors", "strength": 2}]},
        ]
        R._save_col(psid, sp)
        for name, data in (("01.png", b"\x89PNG first"), ("02.png", b"\x89PNG second")):
            with open(os.path.join(R.PS_DIR, psid, name), "wb") as f:
                f.write(data)
        # 前端故意传错底模 / LaRA，后端也必须用预设空间锁定快照 + 选中的 2 号图
        r = self.client.post("/api/mosspad/styles", json={
            "col": psid, "no": 2, "base": "moss-yume",
            "loras": [{"slot": 9, "name": "evil.safetensors", "strength": 2}]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d = r.get_json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["channel"], "rs-01")
        self.assertEqual(d["action"], "created")
        self.assertEqual(d["style"]["base"], "moss-rs")
        self.assertEqual([l["name"] for l in d["style"]["loras"]], [self.slot["name"]])
        self.assertEqual(d["style"]["preset_space"], psid)
        with open(os.path.join(R.COVER_DIR, d["style"]["id"] + ".png"), "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG second")
        with open(runbench_api.cover_path("rs-01"), "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG second")
        # 同一预设空间再点另一张：只更换这一个画风的封面，不新增画风/渠道
        r = self.client.post("/api/mosspad/styles", json={
            "col": psid, "no": 1, "base": "moss-yume",
            "loras": [{"slot": 9, "name": "evil.safetensors", "strength": 2}]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d2 = r.get_json()
        self.assertEqual(d2["action"], "updated")
        self.assertEqual(d2["style"]["id"], d["style"]["id"])
        self.assertEqual(d2["channel"], "rs-01")
        styles = json.load(open(R.STYLES_JSON, encoding="utf-8"))["styles"]
        self.assertEqual(len(styles), 1)
        self.assertEqual(len(json.load(open(style_sync.map_path(), encoding="utf-8"))["by_sid"]), 1)
        with open(os.path.join(R.COVER_DIR, d["style"]["id"] + ".png"), "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG first")
        with open(runbench_api.cover_path("rs-01"), "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG first")

    def test_create_rename_delete_hot_sync(self):
        self._add_pad_card()
        r = self.client.post("/api/mosspad/styles", json={
            "base": "moss-rs", "col": "pad", "no": 1,
            "loras": [{"slot": self.slot["slot"], "name": self.slot["name"],
                       "strength": 0.8}]})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d = r.get_json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["channel"], "rs-01")
        sid = d["style"]["id"]
        # skills/rs-01 与跑图台封面已落盘，缓存被清
        skill_md = os.path.join(self.tmp, "skills", "rs-01", "skill.md")
        self.assertTrue(os.path.isfile(skill_md))
        self.assertIn("RS-01 ·", open(skill_md, encoding="utf-8").read())
        self.assertTrue(os.path.isfile(runbench_api.cover_path("rs-01")))
        self.assertIn("rs-01", json.load(open(style_sync.map_path(), encoding="utf-8"))["by_sid"].values())
        # 改名同步到 channel 简介，编号不变
        r = self.client.patch("/api/mosspad/styles/%s" % sid, json={"name": "新名字"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("新名字", open(skill_md, encoding="utf-8").read())
        # 删除：画风没了，渠道目录挪进回收目录，跑图台封面删掉，映射清空
        r = self.client.delete("/api/mosspad/styles/%s" % sid)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(sid, json.load(open(style_sync.map_path(), encoding="utf-8"))["by_sid"])
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, "skills", "rs-01")))
        self.assertTrue(any(
            os.path.isdir(os.path.join(root, "rs-01"))
            for root, dirs, _ in os.walk(self.tmp) if "_trash_channels_" in root))
        self.assertFalse(os.path.isfile(runbench_api.cover_path("rs-01")))


if __name__ == "__main__":
    unittest.main()