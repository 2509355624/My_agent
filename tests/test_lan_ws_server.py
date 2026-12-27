# -*- coding: utf-8 -*-
"""3060 局域网 WebSocket 服务协议测试：假 socket + 临时目录，零真实显卡/网络。"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app import lan_ws_server as srv


class _FakeSock:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)

    def texts(self):
        return [json.loads(m) for m in self.sent if isinstance(m, str)]

    def blobs(self):
        return [m for m in self.sent if isinstance(m, (bytes, bytearray))]

    def of_type(self, t):
        return [m for m in self.texts() if m.get("type") == t]


class _FakeJob:
    def __init__(self, skill):
        self.skill = skill
        self.target = None
        self.target_id = "lan"
        self.prompt_id = None
        self.entry = None
        self.skill_done = False
        self.error = None


class LanHubTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.out_root = Path(self.td.name)
        self.jobs = []
        self.removed = []
        self.aborted = []

        def fake_enqueue(target, target_id, workflow, skill=None, **kw):
            j = _FakeJob(skill)
            self.jobs.append(j)
            return j, None

        def fake_remove(job):
            self.removed.append(job)
            job.done = True
            return True

        def fake_abort(pid):
            self.aborted.append(pid)

        self.hub = srv.LanHub(
            token="secret", allowed_ips=("192.168.0.128", "127.0.0.1"),
            max_accept=2, output_dir=str(self.out_root),
            enqueue_fn=fake_enqueue, remove_queued_fn=fake_remove,
            abort_fn=fake_abort, status_probe_fn=lambda: (True, 4.5))
        self.sock = _FakeSock()
        self.sess = self.hub.add_session(self.sock, "192.168.0.128", "Bearer secret")

    def _hello(self):
        self.hub.handle_message(self.sess, json.dumps({"type": "hello", "token": "secret"}))

    def test_auth_rejects_bad_ip_or_bad_bearer(self):
        self.assertIsNone(self.hub.add_session(_FakeSock(), "10.0.0.9", "Bearer secret"))
        self.assertIsNone(self.hub.add_session(_FakeSock(), "192.168.0.128", "Bearer wrong"))

    def test_hello_returns_hello_ok_and_node_status(self):
        self._hello()
        self.assertEqual(len(self.sock.of_type("hello_ok")), 1)
        st = self.sock.of_type("node_status")[-1]
        self.assertTrue(st["comfy_up"])
        self.assertTrue(st["can_accept"])
        self.assertEqual(st["vram_free_gb"], 4.5)

    def test_submit_uses_internal_queue_target_none_and_pushes_running(self):
        self._hello()
        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "t1", "skill": "miao",
            "workflow": {"9": {"class_type": "SaveImage",
                               "inputs": {"filename_prefix": "body_t1/img"}}},
            "timeout_s": 420, "body": "body_t1",
        }))
        self.assertEqual(len(self.jobs), 1)
        job = self.jobs[0]
        self.assertIsNone(job.target)  # 不发 QQ 群、不走账本/额度
        self.assertEqual(job.skill, "miao")
        self.assertEqual(len(self.sock.of_type("queued")), 1)

        # 模拟 image_jobs 真正提交 ComfyUI 后的事件回调
        job.prompt_id = "pid-123"
        self.hub.on_image_event(job, "running")
        self.hub.drain_events_once()
        run = self.sock.of_type("running")
        self.assertEqual(len(run), 1)
        self.assertEqual(run[0]["prompt_id"], "pid-123")

    def test_done_sends_manifest_and_binary_png_and_deletes_local_on_ack(self):
        self._hello()
        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "t2", "skill": "miao",
            "workflow": {"9": {"class_type": "SaveImage", "inputs": {}}}, "body": "miao_body",
        }))
        job = self.jobs[0]
        d = self.out_root / "miao_body"
        d.mkdir(parents=True)
        p = d / "a_00001_.png"
        payload = b"\x89PNG-fake-bytes-123456"
        p.write_bytes(payload)
        job.entry = {"outputs": {"9": {"images": [
            {"filename": "a_00001_.png", "subfolder": "miao_body", "type": "output"}]}}}
        job.skill_done = True
        job.error = None

        self.hub.on_image_event(job, "done")
        self.hub.drain_events_once()
        res = self.sock.of_type("result")
        self.assertEqual(len(res), 1)
        self.assertEqual(len(res[0]["files"]), 1)
        meta = res[0]["files"][0]
        self.assertEqual(meta["size"], len(payload))
        self.assertEqual(meta["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(self.sock.blobs(), [payload])
        self.assertTrue(p.exists(), "ack 之前绝不能删本地原图")

        self.hub.handle_message(self.sess, json.dumps({"type": "ack", "task_id": "t2"}))
        self.assertFalse(p.exists(), "收到 ack 后必须删掉本地结果图片")
        self.assertNotIn("t2", self.hub._tasks)

    def test_miao_empty_subfolder_falls_back_to_body_dir(self):
        self._hello()
        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "t3", "skill": "miao",
            "workflow": {"9": {"class_type": "SaveImage", "inputs": {}}}, "body": "miao_body",
        }))
        job = self.jobs[0]
        d = self.out_root / "miao_body"
        d.mkdir(parents=True)
        p = d / "b_00001_.png"
        p.write_bytes(b"data")
        job.entry = {"outputs": {"9": {"images": [
            {"filename": "b_00001_.png", "subfolder": "", "type": "output"}]}}}
        job.skill_done = True
        self.hub.on_image_event(job, "done")
        self.hub.drain_events_once()
        self.assertEqual(len(self.sock.blobs()), 1)
        self.hub.handle_message(self.sess, json.dumps({"type": "ack", "task_id": "t3"}))
        self.assertFalse(p.exists())

    def test_cancel_queued_and_running_and_sync_unknown(self):
        self._hello()
        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "tq", "skill": "miao", "workflow": {"1": {}},
        }))
        self.hub.handle_message(self.sess, json.dumps({"type": "cancel", "task_id": "tq"}))
        self.assertEqual(len(self.removed), 1)

        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "tr", "skill": "miao", "workflow": {"1": {}},
        }))
        job = self.jobs[-1]
        job.prompt_id = "running-pid"
        self.hub.handle_message(self.sess, json.dumps({"type": "cancel", "task_id": "tr"}))
        self.assertEqual(self.aborted, ["running-pid"])

        self.hub.handle_message(self.sess, json.dumps(
            {"type": "sync", "task_ids": ["t_missing", "tr"]}))
        rep = self.sock.of_type("sync_reply")[-1]
        self.assertIn("t_missing", rep["unknown"])

    def test_expired_unacked_results_are_swept(self):
        self._hello()
        self.hub.handle_message(self.sess, json.dumps({
            "type": "submit", "task_id": "told", "skill": "miao", "workflow": {"1": {}},
        }))
        task = self.hub._tasks["told"]
        p = self.out_root / "old.png"
        p.write_bytes(b"old")
        task.local_paths = [str(p)]
        task.state = "done_sent"
        task.finished_at = 100.0
        self.hub.sweep_expired(now=100.0 + self.hub.ttl_s + 1)
        self.assertFalse(p.exists())
        self.assertNotIn("told", self.hub._tasks)

    def test_can_accept_false_when_local_queue_busy(self):
        self._hello()
        for counts in ((1, 0), (0, 2), (1, 3)):
            self.hub._queue_counts_fn = lambda c=counts: c
            st = self.hub._node_status()
            self.assertFalse(st["can_accept"], "本机非空闲时不应允许远程派单: %r" % (counts,))
            self.hub.handle_message(self.sess, json.dumps({
                "type": "submit", "task_id": "t_busy_%d_%d" % counts, "skill": "miao",
                "workflow": {"1": {}},
            }))
        self.assertEqual(self.jobs, [], "本机忙碌时 submit 必须在入队前被拒")
        self.assertTrue(any("忙" in e.get("reason", "") for e in self.sock.of_type("error")))

    def test_default_queue_counts_excludes_remote_jobs(self):
        from app import image_jobs as _ij
        remote_running = SimpleNamespace(target=None, target_id="lan5070_abc")
        local_queued = SimpleNamespace(target="private", target_id="10001")
        remote_queued = SimpleNamespace(target=None, target_id="lan5070_def")
        with _ij._lock:
            old_r, old_q = _ij._running, _ij._queue
            _ij._running = remote_running
            _ij._queue = [local_queued, remote_queued]
        try:
            # 只有 1 个远程任务在跑、本机排了 1 个 QQ 任务 → local=(0, 1)
            self.assertEqual(self.hub._default_queue_counts(), (0, 1))
            with _ij._lock:
                _ij._queue = [remote_queued]
            self.assertEqual(self.hub._default_queue_counts(), (0, 0))
            with _ij._lock:
                _ij._running = local_queued
            self.assertEqual(self.hub._default_queue_counts(), (1, 0))
        finally:
            with _ij._lock:
                _ij._running, _ij._queue = old_r, old_q

    def test_local_change_pushes_node_status_once(self):
        self._hello()
        state = {"c": (0, 0)}
        self.hub._queue_counts_fn = lambda: state["c"]
        self.hub._send_node_status()
        n0 = len(self.sock.of_type("node_status"))
        self.hub._push_status_if_local_changed()
        self.assertEqual(len(self.sock.of_type("node_status")), n0, "计数没变不应重复推送")
        state["c"] = (1, 0)
        self.hub._push_status_if_local_changed()
        self.assertEqual(len(self.sock.of_type("node_status")), n0 + 1)
        self.assertFalse(self.sock.of_type("node_status")[-1]["can_accept"])
        state["c"] = (0, 0)
        self.hub._push_status_if_local_changed()
        self.assertTrue(self.sock.of_type("node_status")[-1]["can_accept"])


if __name__ == "__main__":
    unittest.main()
