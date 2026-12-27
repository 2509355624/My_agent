"""5070 → 3060 的 WebSocket 长链接客户端（无 HTTP 轮询，收状态推送与 PNG 二进制帧）。"""

import hashlib
import json
import logging
import threading
import time

from websockets.sync.client import connect as ws_connect

log = logging.getLogger("ws_3060_client")

# PNG 原图经常 2~6MB；websockets 默认 max_size=1MiB 会把大图连接直接掐断。
MAX_WS_BYTES = 64 * 1024 * 1024


def verify_blobs(files_meta: list, blobs: list) -> bool:
    """校验收齐的二进制帧数量、字节数与 SHA-256 全部与清单一致。"""
    if not isinstance(files_meta, list) or len(files_meta) != len(blobs):
        return False
    for meta, blob in zip(files_meta, blobs):
        if len(blob) != int(meta.get("size", -1)):
            return False
        if hashlib.sha256(blob).hexdigest() != meta.get("sha256"):
            return False
    return True


class _TaskHandle:
    """单个远程任务的内存状态容器，靠 Condition 唤醒等待方（不轮询网络）。"""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.state = "queued"
        self.ahead = 0
        self.prompt_id = None
        self.entry = None
        self.error = None
        self.files = None
        self.blobs: list = []

    def notify(self) -> None:
        with self.cond:
            self.cond.notify_all()


class Remote3060Client:
    """后台常驻一条 WS 长连接；断线自动重连，重连后向 3060 同步在途 task_id。"""

    def __init__(self, url: str, token: str, *, connect_fn=None,
                 file_writer=None, reconnect_gap: float = 2.0) -> None:
        self._url = url
        self._token = token
        self._connect_fn = connect_fn or ws_connect
        self._file_writer = file_writer
        self._reconnect_gap = float(reconnect_gap)
        self._handles: dict[str, _TaskHandle] = {}
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._ws = None
        self._connected = False
        self._started = False
        self._node_status: dict = {}
        self._disconnected_since = None
        self._xfer_tid = None

    def start(self) -> None:
        """启动后台连接线程（幂等）。"""
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run_loop, daemon=True,
                         name="ws-3060-client").start()

    def is_ready(self) -> bool:
        with self._lock:
            return bool(self._connected and self._ws is not None)

    def disconnected_seconds(self) -> float:
        with self._lock:
            if self._connected or self._disconnected_since is None:
                return 0.0
            return max(0.0, time.time() - self._disconnected_since)

    def node_status(self) -> dict:
        with self._lock:
            return dict(self._node_status)

    def get_handle(self, task_id: str):
        with self._lock:
            return self._handles.get(task_id)

    def drop_handle(self, task_id: str) -> None:
        with self._lock:
            self._handles.pop(task_id, None)

    def submit(self, task_id: str, skill: str, workflow: dict,
               timeout_s: float) -> bool:
        handle = _TaskHandle()
        with self._lock:
            self._handles[task_id] = handle
        try:
            self._send_json({"type": "submit", "task_id": task_id,
                             "skill": skill, "workflow": workflow,
                             "timeout_s": timeout_s})
        except Exception:
            with self._lock:
                self._handles.pop(task_id, None)
            raise
        return True

    def send_cancel(self, task_id: str) -> None:
        try:
            self._send_json({"type": "cancel", "task_id": task_id})
        except Exception as exc:
            log.info("发送 3060 取消失败（task=%s）：%s", task_id, exc)

    def _send_json(self, obj: dict) -> None:
        with self._lock:
            ws = self._ws
        if ws is None:
            raise ConnectionError("3060 WebSocket 当前无连接")
        payload = json.dumps(obj, ensure_ascii=False)
        with self._send_lock:
            ws.send(payload)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            self._session_once()
            self._stop.wait(self._reconnect_gap)

    def _session_once(self) -> None:
        ws = None
        try:
            ws = self._connect_fn(
                self._url, proxy=None, max_size=MAX_WS_BYTES,
                additional_headers={"Authorization": "Bearer %s" % self._token},
                ping_interval=20, ping_timeout=20, open_timeout=10, close_timeout=5)
            with self._lock:
                self._ws = ws
                self._connected = False
                self._xfer_tid = None
            self._send_json({"type": "hello", "token": self._token, "proto": 1})
            while not self._stop.is_set():
                msg = ws.recv()
                if isinstance(msg, (bytes, bytearray)):
                    self._handle_binary(bytes(msg))
                else:
                    self._handle_text(msg)
        except Exception as exc:
            log.info("3060 WS 会话结束（%s）：%s", self._url, type(exc).__name__)
        finally:
            self._teardown(ws)

    def _teardown(self, ws) -> None:
        with self._lock:
            if self._ws is ws:
                self._ws = None
                self._connected = False
                self._xfer_tid = None
                if self._disconnected_since is None:
                    self._disconnected_since = time.time()
        if ws is not None:
            try:
                ws.close()
            except Exception as exc:
                log.debug("关闭 3060 WS 句柄异常（忽略）：%s", exc)

    def _handle_text(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("收到非 JSON 的 3060 文本帧，忽略")
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "hello_ok":
            self._on_hello_ok()
            return
        if mtype == "node_status":
            self._on_node_status(msg)
            return
        tid = msg.get("task_id")
        handle = self.get_handle(tid) if tid else None
        if mtype == "sync_reply":
            self._on_sync_reply(msg)
        elif handle is not None and mtype == "queued":
            handle.state = "queued"
            handle.ahead = int(msg.get("ahead", 0))
            handle.notify()
        elif handle is not None and mtype == "running":
            handle.state = "running"
            handle.prompt_id = msg.get("prompt_id")
            handle.notify()
        elif handle is not None and mtype == "result":
            handle.files = msg.get("files") or []
            handle.blobs = []
            handle.entry = msg.get("entry") or {}
            handle.notify()
            self._xfer_tid = tid
        elif handle is not None and mtype == "error":
            handle.state = "error"
            handle.error = msg.get("reason") or "3060 执行失败"
            handle.notify()

    def _handle_binary(self, data: bytes) -> None:
        tid = self._xfer_tid
        handle = self.get_handle(tid) if tid else None
        if handle is None or handle.files is None:
            log.debug("收到无对应任务清单的 3060 二进制帧，丢弃")
            return
        handle.blobs.append(data)
        if len(handle.blobs) < len(handle.files):
            return
        self._finish_transfer(tid, handle)

    def _finish_transfer(self, tid: str, handle: _TaskHandle) -> None:
        files, blobs = handle.files, handle.blobs
        manifest = {"entry": handle.entry}
        self._xfer_tid = None
        handle.files = None
        handle.blobs = []
        if not verify_blobs(files, blobs):
            handle.state = "error"
            handle.error = "3060 回传图片哈希/大小校验不符"
            handle.notify()
            return
        try:
            if self._file_writer is not None:
                self._file_writer(files, blobs, manifest)
            self._send_json({"type": "ack", "task_id": tid})
        except Exception as exc:
            log.warning("3060 图片落盘或回执失败（task=%s）：%s", tid, exc)
            handle.state = "error"
            handle.error = "3060 图片落盘失败：%s" % exc
            handle.notify()
            return
        handle.state = "done"
        handle.notify()

    def _on_hello_ok(self) -> None:
        with self._lock:
            self._connected = True
            self._disconnected_since = None
            inflight = [tid for tid, h in self._handles.items()
                        if h.state not in ("done", "error")]
        self._send_json({"type": "sync", "task_ids": inflight})

    def _on_node_status(self, msg: dict) -> None:
        clean = {k: v for k, v in msg.items() if k != "type"}
        with self._lock:
            self._node_status = clean

    def _on_sync_reply(self, msg: dict) -> None:
        for tid in (msg.get("unknown") or []):
            handle = self.get_handle(tid)
            if handle is not None and handle.state not in ("done", "error"):
                handle.state = "error"
                handle.error = "3060 重启或丢失该任务记录"
                handle.notify()
