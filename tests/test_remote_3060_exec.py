# -*- coding: utf-8 -*-
"""5070 远程通道执行、状态标记与回退本地的测试（全 mock，不碰真实 ComfyUI/QQ）。"""

import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from app.features.image import jobs as image_jobs
from app.features.image import remote_3060 as rmod
from app.core.cancel import Cancelled


def _fake_entry(rel):
    return {"outputs": {"9": {"images": [{"filename": rel.split("/")[-1],
                                         "subfolder": "/".join(rel.split("/")[:-1]),
                                         "type": "output"}]}}}


class _ScriptedClient:
    """同步脚本化客户端：submit 后直接把 handle 推到目标终态。"""

    def __init__(self, script, on_submit=None):
        self.script = script
        self.on_submit = on_submit
        self.cancelled = []
        self.dropped = []
        self._handles = {}
        self.ready = True
        self._node = {"can_accept": True, "vram_free_gb": 4.5}

    def is_ready(self):
        return self.ready

    def node_status(self):
        return dict(self._node)

    def disconnected_seconds(self):
        return 0.0

    def submit(self, task_id, skill, workflow, timeout_s):
        h = SimpleNamespace(state="queued", ahead=1, prompt_id=None, entry=None,
                            error=None, cond=threading.Condition())
        self._handles[task_id] = h
        if self.on_submit is not None:
            self.on_submit(task_id)
        kind, payload = self.script
        if kind == "error":
            h.state = "error"
            h.error = payload
        elif kind == "done":
            h.state = "done"
            h.prompt_id = "3060-pid"
            h.entry = _fake_entry("body/a.png")
        elif kind == "hang":
            pass
        elif kind == "after_running_hang":
            pass

    def get_handle(self, task_id):
        return self._handles.get(task_id)

    def send_cancel(self, task_id):
        self.cancelled.append(task_id)

    def drop_handle(self, task_id):
        self.dropped.append(task_id)


class RemoteProcessTest(unittest.TestCase):
    def setUp(self):
        image_jobs._reset()
        self._patches = [
            mock.patch.object(image_jobs, "_ensure_worker", lambda: None),
            mock.patch.object(image_jobs, "_ensure_remote_worker", lambda: None),
            mock.patch.object(image_jobs, "_store_queued", lambda j: None),
            mock.patch.object(image_jobs, "_ledger_queued", lambda j: None),
            mock.patch.object(image_jobs, "_ledger_done", lambda j: None),
            mock.patch.object(image_jobs.comfy_gate, "alloc_seq", lambda: 99),
            mock.patch.object(image_jobs.comfy_gate, "register_ticket", lambda *a, **k: "t-99"),
            mock.patch.object(image_jobs.comfy_gate, "add_pending", lambda *a, **k: None),
            mock.patch.object(image_jobs.comfy_gate, "drop_ticket", lambda *a, **k: None),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(image_jobs._reset)
        self.landed = []

    def _deps(self, tmp_dir):
        def deliver(job, entry):
            job.entry = entry
            job.skill_done = True
            self.landed.append((job.tag, entry))

        return rmod.RemoteDeps(
            landscape_wf=lambda job, wf: wf,
            timeout_for=lambda job: 60.0,
            handoff_local=image_jobs._handoff_remote_to_local,
            deliver=deliver,
            fail_notice=lambda job, exc: setattr(job, "error", exc),
            queue_timeout=0.15, run_timeout_floor=0.15, disconnect_grace=30.0,
        )

    def _enqueue_remote(self):
        with mock.patch.object(image_jobs, "REMOTE_3060_ENABLED", True), \
             mock.patch.object(image_jobs, "REMOTE_3060_TOKEN", "tok"), \
             mock.patch.object(image_jobs, "_remote_route_ready",
                               return_value=(True, True)):
            # 5070 本地队列先压 1 张在跑，模拟本地显卡忙
            busy = image_jobs.Job("group", "g1", {}, "krea2-general")
            image_jobs._COMFY.running.append(busy)
            job, reason = image_jobs.enqueue(
                None, "remote-test", {"1": {"class_type": "SaveImage", "inputs": {}}},
                skill="miao", prompt="girl")
        self.assertIsNone(reason, reason)
        self.assertIs(job.chan, image_jobs._GPU3060)
        return job

    def test_enqueue_routes_second_job_to_remote_only_when_local_busy(self):
        client = _ScriptedClient(("done", None))
        with mock.patch.object(rmod, "_CLIENT", client), \
             mock.patch.object(image_jobs, "REMOTE_3060_ENABLED", True), \
             mock.patch.object(image_jobs, "REMOTE_3060_TOKEN", "tok"), \
             mock.patch.object(image_jobs, "_remote_route_ready",
                               return_value=(True, True)):
            image_jobs._reset()
            # 本地空闲时第一张留 5070
            j1, _ = image_jobs.enqueue(None, "u1", {}, skill="miao")
            self.assertIs(j1.chan, image_jobs._COMFY)
            # 本地在跑时第二张去 3060
            j2, reason = image_jobs.enqueue(None, "u2", {}, skill="miao")
            self.assertIsNone(reason)
            self.assertIs(j2.chan, image_jobs._GPU3060)

    def test_remote_success_sets_node_and_entry_without_local_gate(self):
        job = self._enqueue_remote()
        client = _ScriptedClient(("done", None))
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(rmod, "get_client", return_value=client), \
             mock.patch.object(image_jobs.comfy_gate, "hold",
                               side_effect=AssertionError("remote must not hold local gate")), \
             mock.patch.object(image_jobs, "_restart_comfy",
                               side_effect=AssertionError("remote must not restart local comfy")):
            rmod.process_remote(job, self._deps(td), client=client)
            self.assertEqual(job.remote_node, "3060")
            self.assertIsNotNone(job.entry)
            self.assertTrue(job.skill_done)
            self.assertEqual(client.dropped, [job.remote_task_id])

    def test_queue_timeout_hands_off_to_local_comfy_once(self):
        job = self._enqueue_remote()
        client = _ScriptedClient(("hang", None))
        with mock.patch.object(image_jobs.comfy_out, "stamp", lambda wf, body: wf):
            ret = rmod.process_remote(job, self._deps(tempfile.gettempdir()),
                                      client=client)
        self.assertIs(ret, rmod.DEFERRED_TO_LOCAL)
        self.assertTrue(job.remote_retried)
        self.assertIs(job.chan, image_jobs._COMFY)
        self.assertIn(job, image_jobs._COMFY.queue)
        self.assertNotIn(job, image_jobs._GPU3060.running)
        self.assertIsNone(job.error)
        self.assertFalse(job.done.is_set())
        self.assertEqual(client.cancelled, [job.remote_task_id])
        # 名额从远程通道挪到了本地通道
        self.assertEqual(sum(image_jobs._GPU3060.per_session.values()), 0)
        self.assertEqual(sum(image_jobs._COMFY.per_session.values()), 1)

    def test_second_failure_does_not_loop_and_sets_error(self):
        job = self._enqueue_remote()
        job.remote_retried = True
        client = _ScriptedClient(("error", "显存不足"))
        with mock.patch.object(image_jobs.comfy_out, "stamp", lambda wf, body: wf):
            ret = rmod.process_remote(job, self._deps(tempfile.gettempdir()),
                                      client=client)
        self.assertIsNot(ret, rmod.DEFERRED_TO_LOCAL)
        self.assertIsNotNone(job.error)
        self.assertEqual(len(image_jobs._COMFY.queue), 0)

    def test_user_stop_sends_cancel_but_never_requeues_local(self):
        job = self._enqueue_remote()

        def stop_after_submit(_tid):
            job.stopped = True

        client = _ScriptedClient(("hang", None), on_submit=stop_after_submit)
        with mock.patch.object(image_jobs.comfy_out, "stamp", lambda wf, body: wf):
            ret = rmod.process_remote(job, self._deps(tempfile.gettempdir()),
                                      client=client)
        self.assertIsNot(ret, rmod.DEFERRED_TO_LOCAL)
        self.assertIsInstance(job.error, Cancelled)
        self.assertEqual(client.cancelled, [job.remote_task_id])
        self.assertEqual(len(image_jobs._COMFY.queue), 0)

class RemoteWriteFilesTest(unittest.TestCase):
    def _run_write(self, root, files_meta, blobs, manifest):
        from pathlib import Path as _Path

        def fake_local_output_path(rel):
            return str(_Path(root) / rel)

        with mock.patch.object(rmod.comfy_out, "local_output_path", fake_local_output_path):
            rmod._write_files(files_meta, blobs, manifest)

    def test_existing_same_name_file_is_not_overwritten(self):
        from pathlib import Path as _Path

        with tempfile.TemporaryDirectory() as td:
            sub = "web/生图页/miao"
            d = _Path(td) / sub
            d.mkdir(parents=True)
            old = d / "a_00001_.png"
            old.write_bytes(b"LOCAL_ORIGINAL")
            manifest = {"entry": {"outputs": {"9": {"images": [
                {"filename": "a_00001_.png", "subfolder": sub, "type": "output"}]}}}}
            self._run_write(td, [{"rel": sub + "/a_00001_.png"}], [b"REMOTE_BYTES"], manifest)

            self.assertEqual(old.read_bytes(), b"LOCAL_ORIGINAL")
            img = manifest["entry"]["outputs"]["9"]["images"][0]
            self.assertEqual(img["subfolder"], sub)
            new_name = img["filename"]
            self.assertNotEqual(new_name, "a_00001_.png")
            self.assertEqual((_Path(td) / sub / new_name).read_bytes(), b"REMOTE_BYTES")
            # 目录下不留临时文件
            self.assertEqual(len(list(d.iterdir())), 2)

    def test_batch_internal_duplicate_rel_both_kept(self):
        from pathlib import Path as _Path

        with tempfile.TemporaryDirectory() as td:
            sub = "web/生图页/miao"
            d = _Path(td) / sub
            d.mkdir(parents=True)
            (d / "a_00001_.png").write_bytes(b"OLD")
            rel = sub + "/a_00001_.png"
            manifest = {"entry": {"outputs": {"9": {"images": [
                {"filename": "a_00001_.png", "subfolder": sub, "type": "output"},
                {"filename": "a_00001_.png", "subfolder": sub, "type": "output"},
            ]}}}}
            self._run_write(td, [{"rel": rel}, {"rel": rel}], [b"FIRST", b"SECOND"], manifest)
            imgs = manifest["entry"]["outputs"]["9"]["images"]
            self.assertEqual(len({i["filename"] for i in imgs}), 2)
            self.assertEqual((d / "a_00001_.png").read_bytes(), b"OLD")
            self.assertEqual(
                {(d / i["filename"]).read_bytes() for i in imgs}, {b"FIRST", b"SECOND"})


if __name__ == "__main__":
    unittest.main()
