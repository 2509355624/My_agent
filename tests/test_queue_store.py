#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排队任务落盘 + 重启恢复（2026-12-05 用户拍板）。

三层各测一段：

  1. `queue_store`：一任务一文件、按进程分目录、原子写、坏文件跳过；
  2. `jobs`：入队时把**够重跑**的东西写下去（含 `workflow` 和垫图源图），
     重启时 `_restore_queued()` 能重建回队列，跳过网页托管的和活进程的；
  3. `routes`：网页端 `_JOBS` 台账的存档与恢复。

零网络、零显卡、零真线程等待——worker / ComfyUI / 发消息全 mock。
"""

import json
import os
import shutil
import threading
import time
import unittest
import uuid
from unittest import mock

from app.features.image import jobs as image_jobs
from app.features.image import queue_store


def _isolate(case):
    """每个用例一层独立目录：`queue_store` 按 proc 分目录，换个名字就隔离。

    测试进程共用同一个临时 state，不隔离的话前一个用例的存档会被后一个
    `load_all` 读进来。
    """
    name = "t" + uuid.uuid4().hex[:12]
    root = queue_store._root(name)
    queue_store.set_proc(name)
    case.addCleanup(queue_store.set_proc, queue_store.PROC_DEFAULT)
    case.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
    return name


def _fake_requests():
    """永不出网的 requests 替身（形状给够 `_report_and_free` 用）。"""
    def _resp(payload):
        r = mock.Mock()
        r.status_code = 200
        r.raise_for_status = mock.Mock()
        r.json = mock.Mock(return_value=payload)
        return r

    def _get(url, *a, **k):
        url = str(url)
        if url.endswith("/system_stats"):
            return _resp({"devices": [{}], "system": {}})
        if url.endswith("/queue"):
            return _resp({"queue_running": [], "queue_pending": []})
        return _resp({})

    return mock.Mock(get=_get, post=lambda *a, **k: _resp({}))


def _block_io(case):
    """把一切会碰外部世界的入口挡掉。"""
    pairs = [
        ("requests", _fake_requests()),
        ("_ensure_worker", lambda: None),
        ("_queue_prompt", lambda wf: "pid"),
        ("comfy_alive", lambda timeout=3: True),
        ("_comfy_up", lambda timeout=3: True),
        ("_wait_comfy_idle", lambda timeout=90: True),
        ("_restart_comfy", lambda *a, **k: True),
        ("_free_vram_gb", lambda: None),
        ("_send_text", lambda *a, **k: None),
        ("_send_image", lambda *a, **k: None),
    ]
    for target, repl in pairs:
        p = mock.patch.object(image_jobs, target, repl)
        p.start()
        case.addCleanup(p.stop)


class QueueStoreTest(unittest.TestCase):
    """最底层：一个任务一个文件，写读删都是原子的 / 幂等的。"""

    def setUp(self):
        self.proc = _isolate(self)

    def test_roundtrip_and_order(self):
        queue_store.save({"tag": "B", "created": 200.0, "n": 2})
        queue_store.save({"tag": "A", "created": 100.0, "n": 1})
        rows = queue_store.load_all()
        self.assertEqual([r["tag"] for r in rows], ["A", "B"])   # 先入先出
        self.assertEqual(rows[1]["n"], 2)

    def test_blob_roundtrip(self):
        blob = b"\x89PNG\r\n\x1a\n" + b"x" * 32
        queue_store.save({"tag": "I1"}, blob=blob)
        self.assertEqual(queue_store.load_blob("I1"), blob)
        self.assertIsNone(queue_store.load_blob("没有这张"))

    def test_drop_is_idempotent(self):
        queue_store.save({"tag": "D1"}, blob=b"png")
        self.assertTrue(queue_store.drop("D1"))
        self.assertTrue(queue_store.drop("D1"))          # 再删一次也不炸
        self.assertEqual(queue_store.load_all(), [])
        self.assertIsNone(queue_store.load_blob("D1"))

    def test_proc_isolation(self):
        queue_store.save({"tag": "P1"})
        other = queue_store._root("另一个进程")
        try:
            self.assertEqual(queue_store.load_all(proc="另一个进程"), [])
            queue_store.save({"tag": "P2"}, proc="另一个进程")
            self.assertEqual([r["tag"] for r in queue_store.load_all()], ["P1"])
            self.assertEqual(
                [r["tag"] for r in queue_store.load_all(proc="另一个进程")],
                ["P2"])
        finally:
            shutil.rmtree(other, ignore_errors=True)

    def test_bad_tag_rejected(self):
        self.assertFalse(queue_store.save({"tag": "../逃逸"}))
        self.assertFalse(queue_store.save({"tag": ""}))
        self.assertFalse(queue_store.save({"tag": "a" * 81}))
        self.assertEqual(queue_store.load_all(), [])

    def test_corrupt_file_skipped(self):
        queue_store.save({"tag": "OK"})
        with open(os.path.join(queue_store._root(), "坏文件.json"), "w",
                  encoding="utf-8") as f:
            f.write("{不是 json")
        rows = queue_store.load_all()
        self.assertEqual([r["tag"] for r in rows], ["OK"])

    def test_no_tmp_left_behind(self):
        queue_store.save({"tag": "T1"}, blob=b"png")
        names = set(os.listdir(queue_store._root()))
        self.assertEqual(names, {"T1.json", "T1.png"})


def _rec(tag, **kw):
    rec = {
        "tag": tag,
        "workflow": {"1": {"class_type": "KSampler",
                           "inputs": {"seed": 7, "steps": 28}}},
        "target": "group", "target_id": "9", "skill": "anima-line",
        "prompt": "cat girl", "seed": 7, "weight": 1, "seq": 3,
        "created": time.time(),
        # 一个几乎不可能存在的 pid：模拟「上个进程已经死了」
        "pid": 999999,
    }
    rec.update(kw)
    return rec


class StoreQueuedTest(unittest.TestCase):
    """入队即落盘：存下来的东西必须够重跑。"""

    def setUp(self):
        self.proc = _isolate(self)
        image_jobs._reset()
        _block_io(self)
        p = mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_TOTAL", 0)
        p.start()
        self.addCleanup(p.stop)

    def test_enqueue_writes_workflow(self):
        wf = {"1": {"class_type": "KSampler", "inputs": {"seed": 42}}}
        job, err = image_jobs.enqueue("group", "9", wf, "anima-line", seed=42)
        self.assertIsNone(err)
        self.assertIsNotNone(job)
        rows = queue_store.load_all()
        self.assertEqual(len(rows), 1)
        rec = rows[0]
        self.assertEqual(rec["workflow"], wf)      # ← 恢复的唯一依据
        self.assertEqual(rec["tag"], job.tag)
        self.assertEqual(rec["target"], "group")
        self.assertEqual(rec["target_id"], "9")
        self.assertEqual(rec["skill"], "anima-line")
        self.assertEqual(rec["seed"], 42)
        self.assertEqual(rec["pid"], os.getpid())

    def test_i2i_source_blob_saved(self):
        src = b"\x89PNG\r\n\x1a\n" + b"src" * 100
        image_jobs.enqueue("group", "9", {"1": {}}, "qwen_image_v1",
                           i2i_src=src, i2i_name="__I2I_SRC__")
        rows = queue_store.load_all()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["i2i_blob"])
        self.assertEqual(queue_store.load_blob(rows[0]["tag"]), src)

    def test_quiet_and_nai_not_stored(self):
        image_jobs.enqueue("group", "9", {"1": {}}, "anima-line", quiet=True)
        self.assertEqual(queue_store.load_all(), [])
        image_jobs.enqueue("group", "9", {"1": {}},
                           sorted(image_jobs.NAI_SKILLS)[0])
        self.assertEqual(queue_store.load_all(), [])

    def test_web_managed_job_not_stored(self):
        """网页台账管的单不落队列档（不然重启时两层各恢复一遍）。"""
        job, err = image_jobs.enqueue("web", "alice", {"1": {}}, "anima-line",
                                      web_job="GP-20261205-131500-123")
        self.assertIsNone(err)
        self.assertEqual(job.web_job, "GP-20261205-131500-123")
        self.assertEqual(queue_store.load_all(), [])

    def test_done_drops_store(self):
        job, _err = image_jobs.enqueue("group", "9", {"1": {}}, "anima-line")
        self.assertEqual(len(queue_store.load_all()), 1)
        image_jobs._ledger_done(job)
        self.assertEqual(queue_store.load_all(), [])


class RestoreQueuedTest(unittest.TestCase):
    """重启恢复：能重建的排回去，该跳过的别碰。"""

    def setUp(self):
        self.proc = _isolate(self)
        image_jobs._reset()
        _block_io(self)

    def _chan(self, skill="anima-line"):
        return image_jobs._channel_of(skill)

    def test_restores_job(self):
        queue_store.save(_rec("HT-R1"))
        n = image_jobs._restore_queued()
        self.assertEqual(n, 1)
        chan = self._chan()
        self.assertEqual(len(chan.queue), 1)
        job = chan.queue[0]
        self.assertEqual(job.tag, "HT-R1")
        self.assertEqual(job.workflow["1"]["inputs"]["seed"], 7)
        self.assertEqual(job.prompt, "cat girl")
        self.assertEqual(job.priority, False)
        # 存档**先留着**：等真跑完 `_finish` 才删，中途再崩一次还能接着恢复
        self.assertEqual(len(queue_store.load_all()), 1)

    def test_skip_web_managed(self):
        queue_store.save(_rec("HT-W1", web_job="GP-1"))
        self.assertEqual(image_jobs._restore_queued(), 0)
        self.assertEqual(len(self._chan().queue), 0)

    def test_skip_live_process(self):
        ppid = os.getppid()
        if ppid <= 1:
            self.skipTest("拿不到父进程 pid")
        queue_store.save(_rec("HT-L1", pid=ppid))
        self.assertEqual(image_jobs._restore_queued(), 0)
        self.assertEqual(len(self._chan().queue), 0)

    def test_skip_submitted_in_ledger(self):
        """已提交到 ComfyUI、等 resume_pending 补发的单不许再重排。"""
        from app.features.image import job_ledger
        queue_store.save(_rec("HT-S1"))
        pending = {"HT-S1": {"tag": "HT-S1", "prompt_id": "pid-1",
                             "state": "submitted"}}
        with mock.patch.object(job_ledger, "load", return_value=pending):
            self.assertEqual(image_jobs._restore_queued(), 0)
        self.assertEqual(len(self._chan().queue), 0)
        self.assertEqual(len(queue_store.load_all()), 1,
                         "存档留给补发流程处理，不在这里删")

    def test_drop_broken_workflow(self):
        queue_store.save(_rec("HT-B1", workflow=None))
        self.assertEqual(image_jobs._restore_queued(), 0)
        self.assertEqual(queue_store.load_all(), [])        # 坏档直接清掉

    def test_missing_blob_gives_up(self):
        queue_store.save(_rec("HT-I1", i2i_blob=True,
                              i2i_name="__I2I_SRC__"))     # 没存 png
        self.assertEqual(image_jobs._restore_queued(), 0)
        self.assertEqual(len(self._chan().queue), 0)
        self.assertEqual(queue_store.load_all(), [])

    def test_over_limit_keeps_rest(self):
        for i in range(image_jobs._RESUME_QUEUED_MAX + 3):
            queue_store.save(_rec("HT-M%02d" % i, created=1000.0 + i))
        n = image_jobs._restore_queued()
        self.assertEqual(n, image_jobs._RESUME_QUEUED_MAX)
        # 超出的不恢复、也不删档：下次启动还有机会
        self.assertEqual(len(queue_store.load_all()),
                         image_jobs._RESUME_QUEUED_MAX + 3)

    def test_oldest_first(self):
        queue_store.save(_rec("HT-O2", created=2000.0))
        queue_store.save(_rec("HT-O1", created=1000.0))
        image_jobs._restore_queued()
        chan = self._chan()
        self.assertEqual([j.tag for j in chan.queue], ["HT-O1", "HT-O2"])


class WebJobsStoreTest(unittest.TestCase):
    """网页端 `_JOBS` 台账：存参数、剥掉 Event、重启后重建并重跑。"""

    def setUp(self):
        from app.features.image import routes as rt
        self.rt = rt
        self.proc = _isolate(self)
        # 网页台账固定落在 `webjobs` 这一层（`_job_store_save(proc=...)` 写死
        # 了那个名字），各用例共用会互相看见——这里换成本用例的独立名字。
        p = mock.patch.object(rt, "_WEBJOBS_PROC", self.proc)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(rt._JOBS.clear)

    def _job(self, jid="GP-20261205-131500-123"):
        return {"id": jid, "ts": time.time(), "skill": "anima-line",
                "prompt": "cat", "seed": 1, "source_images": [],
                "state": "queued", "error": "", "file": "",
                "abort": threading.Event()}

    def test_save_strips_abort(self):
        job = self._job()
        self.rt._job_store_save(job)
        rows = queue_store.load_all(proc=self.rt._WEBJOBS_PROC)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("abort", rows[0])
        self.assertEqual(rows[0]["id"], job["id"])
        self.assertEqual(rows[0]["pid"], os.getpid())
        # 原 job 上的 Event 不能被动
        self.assertIsInstance(job["abort"], threading.Event)

    def test_drop(self):
        job = self._job()
        self.rt._job_store_save(job)
        self.rt._job_store_drop(job["id"])
        self.assertEqual(queue_store.load_all(proc=self.rt._WEBJOBS_PROC), [])

    def test_restore_rebuilds_and_reruns(self):
        self.rt._job_store_save(self._job("GP-RESTORE-1"))
        ran = []
        with mock.patch.object(self.rt, "_run", side_effect=ran.append), \
                mock.patch.object(self.rt, "_archive_back",
                                  lambda *a, **k: None):
            n = self.rt.restore_jobs()
        self.assertEqual(n, 1)
        got = self.rt._JOBS["GP-RESTORE-1"]
        self.assertEqual(got["state"], "queued")
        self.assertEqual(got["prompt"], "cat")
        self.assertIsInstance(got["abort"], threading.Event)
        for _ in range(100):
            if ran:
                break
            time.sleep(0.01)
        self.assertEqual(len(ran), 1)

    def test_restore_skips_live_process(self):
        rec = self._job("GP-LIVE-1")
        rec["pid"] = os.getpid() + 100000
        self.rt._job_store_save(rec)
        # 伪造一个「还活着」的判定：不拉起真进程，只换判定函数
        with mock.patch.object(image_jobs, "other_process_alive",
                               lambda pid: True), \
                mock.patch.object(self.rt, "_run", lambda job: None), \
                mock.patch.object(self.rt, "_archive_back",
                                  lambda *a, **k: None):
            self.assertEqual(self.rt.restore_jobs(), 0)
        self.assertNotIn("GP-LIVE-1", self.rt._JOBS)

    def test_restore_over_limit_keeps_newest(self):
        for i in range(4):
            self.rt._job_store_save(self._job("GP-K%d" % i))
        with mock.patch.object(self.rt, "_run", lambda job: None), \
                mock.patch.object(self.rt, "_archive_back",
                                  lambda *a, **k: None):
            n = self.rt.restore_jobs(limit=2)
        self.assertEqual(n, 2)
        # `load_all` 按创建时间从旧到新，留下最新的两条
        self.assertIn("GP-K3", self.rt._JOBS)
        self.assertIn("GP-K2", self.rt._JOBS)


if __name__ == "__main__":
    unittest.main()
