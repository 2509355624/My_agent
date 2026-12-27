# -*- coding: utf-8 -*-
"""Remote3060Client 协议与帧处理测试：只用 fake socket，不连真实网络。"""

import hashlib
import json
import unittest

from app.features.image.ws_client_3060 import (
    MAX_WS_BYTES, Remote3060Client, verify_blobs,
)


def _meta_for(blobs):
    return [
        {"rel": "工作台/miao/a.png", "size": len(b),
         "sha256": hashlib.sha256(b).hexdigest()}
        for b in blobs
    ]


class _FakeWS:
    def __init__(self, inbox=None):
        self.sent = []
        self.inbox = list(inbox or [])
        self.closed = False

    def send(self, msg):
        self.sent.append(msg)

    def recv(self):
        if not self.inbox:
            raise OSError("fake EOF")
        item = self.inbox.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True

    def json_sent(self):
        return [json.loads(m) for m in self.sent if isinstance(m, str)]


class VerifyBlobsTest(unittest.TestCase):
    def test_verify_blobs_size_and_sha256(self):
        blobs = [b"hello-png-bytes", b"second"]
        self.assertTrue(verify_blobs(_meta_for(blobs), blobs))
        self.assertFalse(verify_blobs(_meta_for(blobs), [b"corrupted", b"second"]))
        self.assertFalse(verify_blobs(_meta_for(blobs), [blobs[0]]))


class RemoteClientProtocolTest(unittest.TestCase):
    def setUp(self):
        self.written = []
        self.conn_kwargs = []
        self.ws = _FakeWS()

        def fake_connect(url, **kwargs):
            self.conn_kwargs.append((url, kwargs))
            return self.ws

        self.client = Remote3060Client(
            "ws://192.168.0.127:5180/ws", "tok123",
            connect_fn=fake_connect,
            file_writer=lambda meta, blobs, manifest: (
                self.written.append((meta, blobs, manifest)) or True),
        )

    def _session(self):
        # 跑一次握手后脚本耗尽自然退出的会话（全程同步，无线程竞态）
        self.client._session_once()

    def test_connect_kwargs_bypass_proxy_and_allow_large_png_frames(self):
        self.client._session_once()
        url, kw = self.conn_kwargs[0]
        self.assertIsNone(kw.get("proxy"))
        self.assertEqual(kw.get("max_size"), MAX_WS_BYTES)
        self.assertGreaterEqual(MAX_WS_BYTES, 64 * 1024 * 1024)
        self.assertEqual(kw.get("additional_headers", {}).get("Authorization"),
                         "Bearer tok123")
        self.assertTrue(any(m.get("type") == "hello" for m in self.ws.json_sent()))

    def test_hello_ok_marks_ready_and_receives_node_status(self):
        self.ws.inbox = [
            json.dumps({"type": "hello_ok", "proto": 1}),
            json.dumps({"type": "node_status", "can_accept": True,
                        "vram_free_gb": 4.8, "remote_active": 0}),
        ]
        self._session()
        self.assertEqual(self.client.node_status().get("vram_free_gb"), 4.8)
        self.assertIn("can_accept", self.client.node_status())

    def test_submit_queued_running_and_binary_result_ack(self):
        self.ws.inbox = [json.dumps({"type": "hello_ok"})]
        self._session()
        self.assertFalse(self.client.is_ready())  # 会话已退出

        # 直接驱动帧处理，模拟连接存活期间的事件流
        self.client._connected = True
        self.client._ws = self.ws
        self.assertTrue(self.client.submit("t1", "miao", {"1": {}}, 420))
        self.client._handle_text(json.dumps(
            {"type": "queued", "task_id": "t1", "ahead": 2}))
        h = self.client.get_handle("t1")
        self.assertEqual(h.state, "queued")
        self.assertEqual(h.ahead, 2)

        self.client._handle_text(json.dumps(
            {"type": "running", "task_id": "t1", "prompt_id": "p-1"}))
        self.assertEqual(h.state, "running")
        self.assertEqual(h.prompt_id, "p-1")

        blobs = [b"png-one", b"png-two"]
        manifest = {"type": "result", "task_id": "t1",
                    "files": _meta_for(blobs),
                    "entry": {"outputs": {"9": {"images": []}}}}
        self.client._handle_text(json.dumps(manifest))
        for b in blobs:
            self.client._handle_binary(b)
        self.assertEqual(h.state, "done")
        self.assertEqual(h.entry, manifest["entry"])
        self.assertEqual(len(self.written), 1)
        self.assertEqual(self.written[0][1], blobs)
        acks = [m for m in self.ws.json_sent()
                if m.get("type") == "ack" and m.get("task_id") == "t1"]
        self.assertEqual(len(acks), 1)

    def test_corrupted_binary_result_never_sends_ack_and_marks_error(self):
        self.client._connected = True
        self.client._ws = self.ws
        self.client.submit("tbad", "miao", {}, 100)
        blobs = [b"real-png"]
        manifest = {"type": "result", "task_id": "tbad",
                    "files": _meta_for(blobs), "entry": {}}
        self.client._handle_text(json.dumps(manifest))
        self.client._handle_binary(b"tampered-png")
        h = self.client.get_handle("tbad")
        self.assertEqual(h.state, "error")
        self.assertEqual(self.written, [])
        acks = [m for m in self.ws.json_sent() if m.get("type") == "ack"]
        self.assertEqual(acks, [])

    def test_error_and_sync_unknown_mark_handle_failed(self):
        self.client._connected = True
        self.client._ws = self.ws
        self.client.submit("t_err", "miao", {}, 100)
        self.client._handle_text(json.dumps(
            {"type": "error", "task_id": "t_err", "reason": "显存不足"}))
        self.assertEqual(self.client.get_handle("t_err").state, "error")

        self.client.submit("t_lost", "miao", {}, 100)
        self.client._handle_text(json.dumps(
            {"type": "sync_reply", "unknown": ["t_lost"]}))
        h = self.client.get_handle("t_lost")
        self.assertEqual(h.state, "error")
        self.assertTrue(h.error)

    def test_send_cancel_and_drop_handle(self):
        self.client._connected = True
        self.client._ws = self.ws
        self.client.submit("tc", "miao", {}, 100)
        self.client.send_cancel("tc")
        self.assertTrue(any(m.get("type") == "cancel" and m.get("task_id") == "tc"
                            for m in self.ws.json_sent()))
        self.client.drop_handle("tc")
        self.assertIsNone(self.client.get_handle("tc"))

    def test_reconnect_sends_sync_for_inflight_tasks(self):
        # 预置一个在途 handle（模拟断连前的任务）
        self.client._connected = True
        self.client._ws = self.ws
        self.client.submit("keep1", "miao", {}, 100)
        self.client._connected = False
        self.ws.inbox = [json.dumps({"type": "hello_ok"})]
        self._session()
        types = [m.get("type") for m in self.ws.json_sent()]
        self.assertIn("sync", types)
        sync_msg = [m for m in self.ws.json_sent() if m.get("type") == "sync"][0]
        self.assertIn("keep1", sync_msg.get("task_ids", []))


if __name__ == "__main__":
    unittest.main()
