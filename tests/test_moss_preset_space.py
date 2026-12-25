# -*- coding: utf-8 -*-
"""MOSS 跑图台 · 预设空间（2026-12-20）。

锁这些不变量：
1. 从某张卡片建预设空间 → 落 `画风库/预设空间/ps_<来源集>_<卡号>/`，
   来源卡片上挂 `preset_space`（含里面几张图，给「预设空间 N」徽标用）；
2. 预设空间里出图：底模 + LoRA 一律用空间里存的快照，前端传别的也会被覆盖；
3. 预设空间里删单张图只删那张卡（文件夹还在）；删来源卡片则整个预设空间文件夹一起删；
4. 预设空间只列在 `/api/mosspad/preset-spaces`，不混进作品集列表；
5. 页面文案：卡片按钮压缩成 重跑/改词/复制，画风库有「预设空间」入口，
   预设空间页写明「当前使用的预设：来自 N 号图」。
"""
import json
import os
import shutil
import tempfile
import unittest

import app as app_pkg  # noqa: F401
from app.features.mosspad import routes as R


def _app():
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(R.bp)
    a.config["TESTING"] = True
    return a


BASE_CARD = {
    "no": 41, "idx": 41, "work": "", "rev": 1, "file": "41.png", "state": "done",
    "prompt": "a test prompt", "base": "moss-rs",
    "loras": [{"slot": 1, "name": "moss-a.safetensors", "strength": 0.8},
              {"slot": 2, "name": "moss-b.safetensors", "strength": 1.2}],
    "width": 896, "height": 1344, "steps": 30, "cfg": 3.0,
    "hires": {"on": True, "steps": 18, "model": "yume"},
}


class PresetSpaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mosspad_ps_")
        self._orig = {k: getattr(R, k) for k in (
            "ROOT", "COLS_DIR", "LIB_DIR", "COVER_DIR", "PAD_DIR", "PS_DIR",
            "STYLES_JSON", "SEED_SRC_DIR", "_owner", "_full_slots", "_watch")}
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
        R._full_slots = lambda base, enabled: [dict(x, on=True) for x in enabled]
        R._watch = lambda *a, **k: None

        def fake_enqueue(payload, owner="", src=""):
            self._enq.append(dict(payload, owner=owner, src=src))
            return {"id": "job-%d" % len(self._enq), "state": "running"}, ""
        R.gen_api._enqueue_job = fake_enqueue
        # 生图页里先放一张 41 号卡片（带图）
        R._save_col("pad", {"name": "生图页", "created": 1, "works": [],
                            "cards": [dict(BASE_CARD)]})
        with open(os.path.join(R.PAD_DIR, "41.png"), "wb") as f:
            f.write(b"\x89PNG fake")
        self.client = _app().test_client()

    def tearDown(self):
        R.gen_api._enqueue_job = self._orig_enq
        for k, v in self._orig.items():
            setattr(R, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _open_space(self, no=41):
        r = self.client.post("/api/mosspad/col/pad/card/%d/preset-space" % no)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d = r.get_json()
        self.assertTrue(d["ok"])
        return d

    def test_create_space_folder_and_badge(self):
        d = self._open_space()
        self.assertTrue(d["created"])
        sid = d["space"]["id"]
        self.assertEqual(sid, "ps_pad_41")
        sp_dir = os.path.join(R.PS_DIR, sid)
        self.assertTrue(os.path.isdir(sp_dir))
        meta = json.load(open(os.path.join(sp_dir, "collection.json"), encoding="utf-8"))
        self.assertEqual(meta["kind"], "preset")
        self.assertEqual(meta["source_col"], "pad")
        self.assertEqual(meta["source_no"], 41)
        self.assertEqual(meta["preset"]["base"], "moss-rs")
        self.assertEqual(len(meta["preset"]["loras"]), 2)
        self.assertEqual(meta["preset"]["hires"]["steps"], 18)
        # 再点一次是「进」不是重建
        d2 = self._open_space()
        self.assertFalse(d2["created"])
        self.assertEqual(d2["space"]["id"], sid)
        # 来源卡片带上预设空间徽标（此时 0 张）
        col = self.client.get("/api/mosspad/col/pad").get_json()
        c41 = next(c for c in col["cards"] if c["no"] == 41)
        self.assertEqual(c41["preset_space"]["id"], sid)
        self.assertEqual(c41["preset_space"]["count"], 0)

    def test_gen_in_space_locks_base_and_loras(self):
        sid = self._open_space()["space"]["id"]
        r = self.client.post("/api/mosspad/gen", json={
            "col": sid, "base": "moss-yume",          # 故意传错的底模
            "loras": [{"slot": 9, "name": "evil.safetensors", "on": True, "strength": 2}],
            "prompt": "manga test page", "width": 896, "height": 1344,
            "steps": 30, "cfg": 3, "seed": None})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        card = r.get_json()["card"]
        self.assertEqual(card["base"], "moss-rs")        # 锁死成来源卡片的底模
        self.assertEqual([l["name"] for l in card["loras"]],
                         ["moss-a.safetensors", "moss-b.safetensors"])
        self.assertEqual(self._enq[-1]["skill"], "moss-rs")
        self.assertEqual([l["name"] for l in self._enq[-1]["loras"]],
                         ["moss-a.safetensors", "moss-b.safetensors"])
        # 出图落在预设空间自己的文件夹里（01.png）
        sp = json.load(open(os.path.join(R.PS_DIR, sid, "collection.json"), encoding="utf-8"))
        self.assertEqual(sp["cards"][0]["file"], "01.png")
        # 假装跑完有图 → 徽标计数变 1
        sp["cards"][0]["state"] = "done"
        sp["cards"][0]["rev"] = 1
        with open(os.path.join(R.PS_DIR, sid, "01.png"), "wb") as f:
            f.write(b"\x89PNG fake")
        R._save_col(sid, sp)
        col = self.client.get("/api/mosspad/col/pad").get_json()
        c41 = next(c for c in col["cards"] if c["no"] == 41)
        self.assertEqual(c41["preset_space"]["count"], 1)
        lst = self.client.get("/api/mosspad/preset-spaces").get_json()["spaces"]
        self.assertEqual(len(lst), 1)
        self.assertEqual(lst[0]["source_no"], 41)
        self.assertEqual(lst[0]["count"], 1)
        # 空间详情带锁定预设信息
        detail = self.client.get("/api/mosspad/col/" + sid).get_json()
        self.assertEqual(detail["kind"], "preset")
        self.assertEqual(detail["source_no"], 41)
        self.assertTrue(detail["source_img"].startswith("/api/mosspad/img/pad/41"))
        # 预设空间不混进作品集列表
        cols = self.client.get("/api/mosspad/cols").get_json()["cols"]
        self.assertEqual(cols, [])

    def test_delete_card_in_space_keeps_folder_but_delete_source_cascades(self):
        sid = self._open_space()["space"]["id"]
        sp_file = os.path.join(R.PS_DIR, sid, "collection.json")
        sp = json.load(open(sp_file, encoding="utf-8"))
        sp["cards"].append({"no": 1, "idx": 1, "rev": 1, "file": "01.png", "state": "done",
                            "origin_no": 42, "prompt": "p", "base": "moss-rs",
                            "loras": BASE_CARD["loras"]})
        R._save_col(sid, sp)
        with open(os.path.join(R.PS_DIR, sid, "01.png"), "wb") as f:
            f.write(b"\x89PNG fake")
        # 空间里删单张图 → 卡没了，空间还在（原本归档的 origin_no 透出给前端）
        card = self.client.get("/api/mosspad/col/" + sid).get_json()["cards"][0]
        self.assertEqual(card["origin_no"], 42)
        r = self.client.delete("/api/mosspad/col/%s/card/1" % sid)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(os.path.isdir(os.path.join(R.PS_DIR, sid)))
        # 删来源卡片 41 → 整个预设空间文件夹一起删
        r = self.client.delete("/api/mosspad/col/pad/card/41")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(os.path.exists(os.path.join(R.PS_DIR, sid)))
        self.assertEqual(self.client.get("/api/mosspad/preset-spaces").get_json()["spaces"], [])

    def test_cannot_delete_preset_space_directly(self):
        sid = self._open_space()["space"]["id"]
        r = self.client.delete("/api/mosspad/col/" + sid)
        self.assertEqual(r.status_code, 400)

    def test_set_cover_and_delete_fallback(self):
        sid = self._open_space()["space"]["id"]
        sp_file = os.path.join(R.PS_DIR, sid, "collection.json")
        sp = json.load(open(sp_file, encoding="utf-8"))
        sp["cards"] = [
            {"no": 1, "idx": 1, "rev": 1, "file": "01.png", "state": "done",
             "prompt": "a", "base": "moss-rs", "loras": BASE_CARD["loras"]},
            {"no": 2, "idx": 2, "rev": 1, "file": "02.png", "state": "done",
             "prompt": "b", "base": "moss-rs", "loras": BASE_CARD["loras"]},
        ]
        R._save_col(sid, sp)
        for fn in ("01.png", "02.png"):
            with open(os.path.join(R.PS_DIR, sid, fn), "wb") as f:
                f.write(b"\x89PNG fake")
        # 默认封面是最后一张
        detail = self.client.get("/api/mosspad/col/" + sid).get_json()
        self.assertTrue(next(c for c in detail["cards"] if c["no"] == 2)["is_cover"])
        # 设为 1 号封面
        r = self.client.patch("/api/mosspad/col/%s/card/1/cover" % sid)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        detail = self.client.get("/api/mosspad/col/" + sid).get_json()
        self.assertEqual(detail["cover_no"], 1)
        self.assertIn("/api/mosspad/img/%s/1" % sid, detail["cover_img"])
        self.assertTrue(next(c for c in detail["cards"] if c["no"] == 1)["is_cover"])
        self.assertFalse(next(c for c in detail["cards"] if c["no"] == 2)["is_cover"])
        spaces = self.client.get("/api/mosspad/preset-spaces").get_json()["spaces"]
        self.assertIn("/api/mosspad/img/%s/1" % sid, spaces[0]["cover"])
        # 删掉封面卡后自动回退到剩下的最后一张
        self.assertEqual(self.client.delete("/api/mosspad/col/%s/card/1" % sid).status_code, 200)
        detail = self.client.get("/api/mosspad/col/" + sid).get_json()
        self.assertIsNone(detail["cover_no"])
        self.assertIn("/api/mosspad/img/%s/2" % sid, detail["cover_img"])
        # 非预设空间不让设
        r = self.client.patch("/api/mosspad/col/pad/card/41/cover")
        self.assertEqual(r.status_code, 400)


class PresetPagesTest(unittest.TestCase):
    def setUp(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.web = os.path.join(root, "web")

    def _read(self, fn):
        with open(os.path.join(self.web, fn), encoding="utf-8") as f:
            return f.read()

    def test_preset_page_copy(self):
        html = self._read("moss_preset.html")
        self.assertIn("当前使用的预设：来自 ", html)
        self.assertIn("已锁定", html)
        self.assertIn("/api/mosspad/gen", html)
        self.assertIn("/api/mosspad/styles", html)
        self.assertIn("存为画风", html)
        self.assertIn("来自 ' + no + ' 号预设", html)
        js = self._read("moss_pad.js")
        self.assertIn("预设空间 · ", js)           # 对比选择器：预设空间来源
        self.assertIn("预设 ' + (sp.source_no || '?') + ' 号", js)  # 跨空间对比写明来源
        self.assertIn("it.title ||", js)           # 大图标题优先用「来自 N 号预设」
        self.assertIn("‹ 返回", html)                # 预设空间页有返回按钮
        styles = self._read("moss_styles.html")
        self.assertIn("mosspad.styles.anchor", styles)
        self.assertIn("saveAnchor()", styles)
        self.assertIn("restoreAnchor()", styles)
        self.assertIn("sessionStorage.removeItem(ANCHOR_KEY)", styles)

    def test_card_buttons_compacted_and_entry_added(self):
        js = self._read("moss_pad.js")
        for label in ("'重跑'", "'改词'", "'复制'", "'删除'"):
            self.assertIn(label, js)
        self.assertNotIn("text: '复制词'", js)
        self.assertNotIn("text: '改画面词'", js)
        html = self._read("moss_styles.html")
        self.assertIn("'预设空间'", html)
        self.assertIn("/preset-space", html)
        self.assertIn("复制预设", html)
        self.assertIn("存为画风", html)
        css = self._read("moss_pad.css")
        self.assertIn(".btn.ps .psn", css)
        self.assertIn(".pshead", css)


if __name__ == "__main__":
    unittest.main()