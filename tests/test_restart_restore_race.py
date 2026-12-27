# -*- coding: utf-8 -*-
"""重启恢复竞态与等锁取消（2026-12-27）：

1. 网页任务恢复尚未完成时，mosspad `_reconcile` 不把 running 卡片误判「已中断」；
2. 重启恢复后 `_JOBS` 里的在跑任务，`_reconcile` 会补挂 `_watch`（去重），
   画完后能把图收尾到卡片，不再永久卡在「在画」；
3. `cancel_tag` 发生在「已从队列取出、正在 comfy_gate.hold 等跨进程锁」阶段时，
   hold 立刻抛 GateAborted，worker 走 _finish 完整收工，不进入 process、不发超时提示。
"""

import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from app.features.image import comfy_gate
from app.features.image import jobs as image_jobs
from app.features.image import routes as image_routes
from app.features.mosspad import routes as mosspad_routes


class HoldAbortCheckTest(unittest.TestCase):
    def test_abort_check_raises_gate_aborted_and_cleans_ticket(self):
        ticket = comfy_gate.make_ticket(False)
        self.assertTrue(os.path.isfile(ticket))
        calls = []

        def _abort():
            calls.append(1)
            return True

        t0 = time.time()
        with self.assertRaises(comfy_gate.GateAborted):
            comfy_gate.hold("取消单", timeout=30, ticket=ticket, abort_check=_abort)
        self.assertLess(time.time() - t0, 2.0)
        self.assertFalse(os.path.isfile(ticket))     # hold finally 把票摘干净了


class WorkerGateCancelTest(unittest.TestCase):
    def _run_one(self, job, hold_side_effect=None):
        pending = [job]

        def _take(chan):
            if pending:
                return pending.pop()
            raise SystemExit

        with mock.patch.object(image_jobs, "_take", _take), \
             mock.patch.object(image_jobs, "wait_comfy_up", return_value=True), \
             mock.patch.object(image_jobs, "_submit_i2i_source", return_value=True) as i2i, \
             mock.patch.object(image_jobs, "process") as pr, \
             mock.patch.object(image_jobs, "_notice") as nt, \
             mock.patch.object(image_jobs, "_finish") as _fin, \
             mock.patch.object(image_jobs, "_maybe_restart_for_ram"), \
             mock.patch.object(image_jobs.comfy_gate, "hold") as hold:
            if hold_side_effect is not None:
                hold.side_effect = hold_side_effect
            else:
                hold.return_value = mock.Mock()
            with self.assertRaises(SystemExit):
                image_jobs._worker(image_jobs._COMFY)
        return pr, nt, _fin, hold, i2i

    def test_gate_aborted_calls_finish_not_process_not_notice(self):
        job = image_jobs.Job("group", "9", {"1": {}}, skill="moss-rs")
        pr, nt, fin, hold, _i2i = self._run_one(
            job, hold_side_effect=comfy_gate.GateAborted("cancel"))
        fin.assert_called_once_with(job)
        pr.assert_not_called()
        nt.assert_not_called()          # 用户主动取消，不弹「等锁超时」提示
        self.assertIsInstance(job.error, image_jobs.Cancelled)

    def test_worker_passes_abort_check_that_follows_stopped_and_cancel(self):
        job = image_jobs.Job("group", "9", {"1": {}}, skill="moss-rs")
        _pr, _nt, _fin, hold, _i2i = self._run_one(job)
        self.assertEqual(hold.call_count, 1)
        _args, kwargs = hold.call_args
        cb = kwargs.get("abort_check")
        self.assertTrue(callable(cb))
        self.assertFalse(cb())
        job.stopped = True
        self.assertTrue(cb())
        job.stopped = False
        job.cancel.set()
        self.assertTrue(cb())

    def test_already_stopped_job_never_uploads_or_holds(self):
        job = image_jobs.Job("group", "9", {"1": {}}, skill="moss-rs")
        job.stopped = True
        pr, nt, fin, hold, i2i = self._run_one(job)
        i2i.assert_not_called()
        hold.assert_not_called()
        pr.assert_not_called()
        nt.assert_not_called()
        fin.assert_called_once_with(job)


class ReconcileRestoreTest(unittest.TestCase):
    def setUp(self):
        # 隔离模块级 watcher 去重表
        with mosspad_routes._WATCH_LOCK:
            mosspad_routes._WATCHING.clear()

    def _col(self):
        return {"cards": [
            {"no": 1, "state": "done", "job": "", "file": "01.png", "owner": "me"},
            {"no": 2, "state": "running", "job": "GP-773", "file": "", "error": "", "owner": "me"},
        ]}

    def test_reconcile_skips_while_web_restore_pending(self):
        col = self._col()
        with mock.patch.object(mosspad_routes.gen_api, "web_restore_pending", return_value=True), \
             mock.patch.object(mosspad_routes.gen_api, "_JOBS", {}):
            changed = mosspad_routes._reconcile("col1", col)
        self.assertFalse(changed)
        self.assertEqual(col["cards"][1]["state"], "running")
        self.assertEqual(col["cards"][1]["job"], "GP-773")

    def test_reconcile_reattaches_single_watcher_and_finishes(self):
        col = self._col()
        job = {"id": "GP-773", "state": "running", "file": ""}
        started = threading.Event()
        release = threading.Event()
        calls = []

        def _fake_watch(cid, no, j):
            calls.append((cid, no, j["id"]))
            started.set()
            release.wait(3)

        with mock.patch.object(mosspad_routes.gen_api, "web_restore_pending", return_value=False), \
             mock.patch.object(mosspad_routes.gen_api, "_JOBS", {"GP-773": job}), \
             mock.patch.object(mosspad_routes, "_watch", _fake_watch):
            try:
                # 第一轮：恢复进行中，不该动卡片，但应补起 watcher
                changed = mosspad_routes._reconcile("col1", col)
                self.assertFalse(changed)
                self.assertTrue(started.wait(2))
                # 连续再触发两次轮询，watcher 仍在等结果 → 不应重复挂线程
                for _ in range(3):
                    mosspad_routes._reconcile("col1", col)
                time.sleep(0.1)
                self.assertEqual(calls, [("col1", 2, "GP-773")])
                self.assertEqual(col["cards"][1]["state"], "running")
                self.assertEqual(col["cards"][1]["job"], "GP-773")
            finally:
                release.set()
            # 等 _run_watch 的 finally 把去重键清掉
            for _ in range(50):
                with mosspad_routes._WATCH_LOCK:
                    if not mosspad_routes._WATCHING:
                        break
                time.sleep(0.02)

        # 真实 _watch 收尾路径：job 跑完变 done 后，_watch 会调 _finish 落图并改 done
        done_col = self._col()
        job["state"] = "done"
        job["file"] = os.path.join(tempfile.gettempdir(), "fake_stage_773.png")
        job["secs"] = 47.5
        job["seed"] = 123
        finished = []

        def _fake_finish(cid, card, fref, seed, secs):
            card.update(state="done", file="02.png", job="", error="", secs=secs, seed=seed)
            finished.append((cid, card["no"], fref, seed, secs))

        with mock.patch.object(mosspad_routes, "_load_col", return_value=done_col), \
             mock.patch.object(mosspad_routes, "_save_col", return_value=None), \
             mock.patch.object(mosspad_routes, "_finish", _fake_finish):
            mosspad_routes._ensure_watch("col1", 2, job)
            for _ in range(100):
                if finished:
                    break
                time.sleep(0.05)
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0][0:2], ("col1", 2))
        self.assertEqual(done_col["cards"][1]["state"], "done")
        self.assertEqual(done_col["cards"][1]["file"], "02.png")


if __name__ == "__main__":
    unittest.main()
