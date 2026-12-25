# -*- coding: utf-8 -*-
"""MOSS 跑图台 · 作品加水印（2026-12-22）。

钉住站主要的行为：
1. 作品集里给作品加水印 → 生成 `kind=watermark` 的独立作品卡片；
2. 成品落 `水印/<水印标记>/<原作品文件夹>/`，原作品文件一个字节不动；
3. 不同水印文字各自目录；同一作品 + 同一水印重跑复用原水印作品并覆盖旧页；
4. 水印作品只改展示名不动目录；删除水印作品只删自己的文件夹，并收掉空的水印父目录；
5. 水印作品不能再跑图/扩展；
6. 前端有「加水印」入口、弹窗和水印作品只读展示。
"""
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from urllib.parse import quote

from PIL import Image

import app as app_pkg  # noqa: F401
from app.features.mosspad import routes as R


def _app():
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(R.bp)
    a.config["TESTING"] = True
    return a


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


CID = "测试集"
WID = "wabc1234"


class MossWatermarkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mosspad_wm_")
        self._orig = {k: getattr(R, k) for k in (
            "ROOT", "COLS_DIR", "LIB_DIR", "COVER_DIR", "PAD_DIR", "PS_DIR",
            "STYLES_JSON", "SEED_SRC_DIR", "STAGE_DIR")}
        R.ROOT = self.tmp
        R.COLS_DIR = os.path.join(self.tmp, "作品集")
        R.LIB_DIR = os.path.join(self.tmp, "画风库")
        R.COVER_DIR = os.path.join(R.LIB_DIR, "画风封面")
        R.PAD_DIR = os.path.join(R.LIB_DIR, "生图页")
        R.PS_DIR = os.path.join(R.LIB_DIR, "预设空间")
        R.STYLES_JSON = os.path.join(R.LIB_DIR, "styles.json")
        R.SEED_SRC_DIR = os.path.join(self.tmp, "seed")
        R.STAGE_DIR = os.path.join(R.ROOT, "_staging")
        R._ensure_dirs()
        self.col_dir = os.path.join(R.COLS_DIR, CID)
        self.work_dir = os.path.join(self.col_dir, "原作品")
        os.makedirs(self.work_dir, exist_ok=True)
        cards = []
        for idx in (1, 2):
            Image.new("RGB", (120, 180), (30 + idx * 20, 40, 50)).save(
                os.path.join(self.work_dir, "%02d.png" % idx))
            cards.append({"no": idx, "idx": idx, "work": WID, "rev": 1,
                          "file": "原作品/%02d.png" % idx, "state": "done",
                          "prompt": "prompt %d" % idx, "base": "moss-rs",
                          "loras": [{"slot": 1, "name": "a.safetensors",
                                     "strength": 0.8}],
                          "width": 896, "height": 1344, "steps": 30, "cfg": 3,
                          "seed": 100 + idx})
        R._save_col(CID, {"name": CID, "created": 1, "cards": cards,
                          "works": [{"id": WID, "name": "原作品",
                                     "dir": "原作品", "created": 1}]})
        self.client = _app().test_client()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(R, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _post_wm(self, text="dy：233", pages=None, **extra):
        body = {"marks": [{"text": text, "x": 0.5, "y": 0.5}],
                "opacity": 0.55, "size": 0.045, "shadow": True}
        if pages is not None:
            body["pages"] = pages
        body.update(extra)
        return self.client.post(
            "/api/mosspad/col/%s/work/%s/watermark" % (quote(CID, safe=""), WID),
            json=body)

    def _col(self):
        return self.client.get(
            "/api/mosspad/col/%s" % quote(CID, safe="")).get_json()

    def test_creates_separate_work_folder_and_keeps_source(self):
        src1 = os.path.join(self.work_dir, "01.png")
        src2 = os.path.join(self.work_dir, "02.png")
        before = (_sha(src1), _sha(src2))
        r = self._post_wm()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["created"])
        self.assertEqual(d["count"], 2)
        self.assertEqual(d["tag"], "dy233")
        self.assertEqual(d["dir"], "水印/dy233/原作品")
        self.assertEqual(d["work"]["kind"], "watermark")
        self.assertEqual(d["work"]["watermark"]["tag"], "dy233")
        wm_dir = os.path.join(self.col_dir, "水印", "dy233", "原作品")
        self.assertTrue(os.path.isfile(os.path.join(wm_dir, "01.png")))
        self.assertTrue(os.path.isfile(os.path.join(wm_dir, "02.png")))
        self.assertNotEqual(_sha(os.path.join(wm_dir, "01.png")), before[0])
        self.assertEqual((_sha(src1), _sha(src2)), before)
        col = self._col()
        self.assertEqual(len(col["works"]), 2)
        wm = next(w for w in col["works"] if w["id"] == d["work"]["id"])
        self.assertEqual(wm["kind"], "watermark")
        raw = R._load_col(CID)
        wm_cards = [c for c in raw["cards"] if c["work"] == wm["id"]]
        self.assertEqual([c["file"] for c in wm_cards],
                         ["水印/dy233/原作品/01.png",
                          "水印/dy233/原作品/02.png"])
        img = self.client.get("/api/mosspad/img/%s/%d" % (
            quote(CID, safe=""), wm_cards[0]["no"]))
        self.assertEqual(img.status_code, 200)
        self.assertTrue(img.data.startswith(b"\x89PNG"))

    def test_different_watermarks_are_classified_by_folder(self):
        d1 = self._post_wm("dy：233").get_json()
        d2 = self._post_wm("xhs：001").get_json()
        self.assertTrue(d1["created"])
        self.assertTrue(d2["created"])
        self.assertNotEqual(d1["work"]["id"], d2["work"]["id"])
        self.assertEqual(d1["dir"], "水印/dy233/原作品")
        self.assertEqual(d2["dir"], "水印/xhs001/原作品")
        self.assertTrue(os.path.isdir(
            os.path.join(self.col_dir, "水印", "dy233", "原作品")))
        self.assertTrue(os.path.isdir(
            os.path.join(self.col_dir, "水印", "xhs001", "原作品")))
        self.assertEqual(len(self._col()["works"]), 3)

    def test_same_tag_rerun_reuses_work_and_replaces_old_pages(self):
        d1 = self._post_wm("dy：233").get_json()
        wm_dir = os.path.join(self.col_dir, "水印", "dy233", "原作品")
        self.assertTrue(os.path.isfile(os.path.join(wm_dir, "02.png")))
        r = self._post_wm("dy：233", pages=[1], opacity=0.8)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d2 = r.get_json()
        self.assertFalse(d2["created"])
        self.assertEqual(d2["work"]["id"], d1["work"]["id"])
        self.assertEqual(len(self._col()["works"]), 2)
        self.assertEqual(d2["work"]["pages"], 1)
        self.assertTrue(os.path.isfile(os.path.join(wm_dir, "01.png")))
        self.assertFalse(os.path.exists(os.path.join(wm_dir, "02.png")))

    def test_rename_keeps_dir_and_delete_removes_only_watermark_folder(self):
        d = self._post_wm().get_json()
        wid = d["work"]["id"]
        r = self.client.patch(
            "/api/mosspad/col/%s/work/%s" % (quote(CID, safe=""), wid),
            json={"name": "我的水印版"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        w = r.get_json()["work"]
        self.assertEqual(w["name"], "我的水印版")
        self.assertEqual(w["dir"], "水印/dy233/原作品")
        self.assertTrue(os.path.isdir(
            os.path.join(self.col_dir, "水印", "dy233", "原作品")))
        r = self.client.delete(
            "/api/mosspad/col/%s/work/%s" % (quote(CID, safe=""), wid))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertFalse(os.path.exists(
            os.path.join(self.col_dir, "水印", "dy233", "原作品")))
        self.assertFalse(os.path.exists(
            os.path.join(self.col_dir, "水印", "dy233")))
        self.assertTrue(os.path.isfile(os.path.join(self.work_dir, "01.png")))
        self.assertEqual(len(self._col()["works"]), 1)

    def test_watermark_work_cannot_be_generated_or_cloned(self):
        d = self._post_wm().get_json()
        wid = d["work"]["id"]
        col = self._col()
        wm_card = next(c for c in col["cards"] if c["work"] == wid)
        r = self.client.post("/api/mosspad/gen", json={
            "col": CID, "work": wid, "base": "moss-rs", "prompt": "a",
            "width": 896, "height": 1344, "steps": 30, "cfg": 3})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/mosspad/gen", json={
            "col": CID, "no": wm_card["no"], "prompt": "a",
            "base": "moss-rs", "width": 896, "height": 1344,
            "steps": 30, "cfg": 3})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(
            "/api/mosspad/col/%s/work/%s/clone" % (quote(CID, safe=""), wid),
            json={"name": "副本"})
        self.assertEqual(r.status_code, 400)

    def test_watermark_rejects_empty_marks_and_works_without_images(self):
        r = self.client.post(
            "/api/mosspad/col/%s/work/%s/watermark" % (quote(CID, safe=""), WID),
            json={"marks": []})
        self.assertEqual(r.status_code, 400)
        # 新建一个空作品，加水印应提示还没图
        r = self.client.post(
            "/api/mosspad/col/%s/works" % quote(CID, safe=""),
            json={"name": "空作品"})
        empty_wid = r.get_json()["work"]["id"]
        r = self.client.post(
            "/api/mosspad/col/%s/work/%s/watermark" % (
                quote(CID, safe=""), empty_wid),
            json={"marks": [{"text": "dy", "x": 0.5, "y": 0.5}]})
        self.assertEqual(r.status_code, 400)

    def test_frontend_has_watermark_entry_and_dialog(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "web", "moss_pad.html"), encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(root, "web", "moss_pad.css"), encoding="utf-8") as f:
            css = f.read()
        with open(os.path.join(root, "web", "moss_pad.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("openWatermark", html)
        self.assertIn("加水印", html)
        self.assertIn('id="wmDlg"', html)
        self.assertIn("readonly: readonlyWork", html)
        self.assertIn("dialog.wm", css)
        self.assertIn("hooks.readonly", js)


if __name__ == "__main__":
    unittest.main()