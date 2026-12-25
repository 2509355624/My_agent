# -*- coding: utf-8 -*-
"""MOSS 跑图台单份落盘（2026-12-20）。

钉住三件事：
1. MOSS 任务入队带独立 out_dir + src="mosspad"；`_out_dir_for` 优先认 out_dir，
   不再把图落到 `web/生图页`；
2. `_finish` 把暂存图复制到卡片位置后，删掉 `_staging` 里的原件；
3. 清理只认 `_staging` 目录：非暂存来源绝不删除（防止误删别处文件）。
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

import app as app_pkg  # noqa: F401
from app.features.image import routes as R
from app.features.mosspad import routes as M


class OutDirTest(unittest.TestCase):
    def test_explicit_out_dir_wins(self):
        job = {"src": "mosspad", "out_dir": "web/moss跑图台/_staging"}
        self.assertEqual(R._out_dir_for(job), "web/moss跑图台/_staging")

    def test_comfy_out_keeps_staging_dir_name(self):
        from types import SimpleNamespace
        from app.features.image import comfy_out
        job = SimpleNamespace(out_dir="web/moss跑图台/_staging", skill="moss-rs",
                              target=None, target_id=None)
        self.assertEqual(comfy_out.body_for(job),
                         "web/moss跑图台/_staging/moss-rs")

    def test_genpad_still_uses_shengtuye(self):
        self.assertEqual(R._out_dir_for({"src": "genpad"}), "web/生图页")

    def test_workspace_has_no_override(self):
        self.assertIsNone(R._out_dir_for({"src": "workspace"}))

    def test_enqueue_keeps_mosspad_src_and_out_dir(self):
        owner = "__test_mosspad_single_copy__"
        job = None
        try:
            with mock.patch.object(R.image_jobs, "inflight_limit",
                                   return_value=(5, "", "")), \
                 mock.patch.object(R, "_job_store_save"), \
                 mock.patch.object(R, "_archive_back"), \
                 mock.patch.object(R.threading, "Thread") as th:
                job, err = R._enqueue_job(
                    {"skill": "moss-rs", "prompt": "p",
                     "out_dir": "web/moss跑图台/_staging"},
                    owner=owner, src="mosspad")
                self.assertIsNone(err)
                self.assertTrue(th.return_value.start.called)
            self.assertIsNotNone(job)
            self.assertEqual(job["src"], "mosspad")
            self.assertEqual(job["out_dir"], "web/moss跑图台/_staging")
            self.assertEqual(R._out_dir_for(job), "web/moss跑图台/_staging")
        finally:
            if job:
                R._JOBS.pop(job["id"], None)


class FinishCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mosspad_single_")
        self.stage = os.path.join(self.tmp, "_staging")
        self.card_dir = os.path.join(self.tmp, "card")
        self._orig = (M.STAGE_DIR, M._card_path, R._local_file)
        M.STAGE_DIR = self.stage
        M._card_path = lambda cid, c: os.path.join(self.card_dir,
                                                    os.path.basename(c["file"]))

    def tearDown(self):
        M.STAGE_DIR, M._card_path, R._local_file = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, path, data=b"\x89PNG test"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def test_stage_source_removed_after_copy(self):
        src = os.path.join(self.stage, "moss-rs", "rs_00001_.png")
        self._write(src)
        R._local_file = lambda ref: src
        card = {"no": 1, "file": "01.png", "rev": 0}
        M._finish("pad", card, "web/moss跑图台/_staging/moss-rs/rs_00001_.png",
                  123, 4.5)
        dst = os.path.join(self.card_dir, "01.png")
        self.assertTrue(os.path.isfile(dst))
        self.assertEqual(open(dst, "rb").read(), b"\x89PNG test")
        self.assertFalse(os.path.exists(src))
        self.assertFalse(os.path.isdir(os.path.dirname(src)))
        self.assertEqual(card["state"], "done")
        self.assertEqual(card["seed"], 123)
        self.assertEqual(card["rev"], 1)

    def test_external_source_is_never_deleted(self):
        src = os.path.join(self.tmp, "生图页", "moss-rs", "rs_00001_.png")
        self._write(src)
        R._local_file = lambda ref: src
        card = {"no": 1, "file": "01.png", "rev": 0}
        M._finish("pad", card, "web/生图页/moss-rs/rs_00001_.png", 1, 1)
        self.assertTrue(os.path.isfile(os.path.join(self.card_dir, "01.png")))
        self.assertTrue(os.path.isfile(src))

    def test_missing_source_with_existing_dst_still_done(self):
        dst = os.path.join(self.card_dir, "01.png")
        self._write(dst, b"already copied")
        R._local_file = lambda ref: ""
        card = {"no": 1, "file": "01.png", "rev": 2}
        M._finish("pad", card, "missing", 9, 1)
        self.assertEqual(card["state"], "done")
        self.assertEqual(card["rev"], 3)

    def test_missing_source_and_dst_errors(self):
        R._local_file = lambda ref: ""
        card = {"no": 1, "file": "01.png", "rev": 0}
        M._finish("pad", card, "missing", 9, 1)
        self.assertEqual(card["state"], "error")
        self.assertIn("找不到", card["error"])


if __name__ == "__main__":
    unittest.main()
