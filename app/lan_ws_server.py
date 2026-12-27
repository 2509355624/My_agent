"""3060 侧局域网 WebSocket 服务端（跑在 app.qq_bot 进程内）。

- 5070 把文生图任务推到这里 → 投进小小怪同一个 `image_jobs` 内存队列排队；
- 通过 `image_jobs._EVENT_SINK` 事件钩子拿到 dequeue/running/done 推送，
  不轮询 5070；队列位次用小小怪现成的 `image_jobs.ahead_of(job)`；
- `target=None` 提交 → 不发 QQ 消息、不扣私聊额度、不写发送账本；
- PNG 以二进制帧回传；只有收到 5070 `ack` 才删本地对应 PNG；超期未 ack 自动清扫。
"""

import hashlib
import json
import logging
import os
import queue
import threading
import time
from pathlib import Path

import requests
from websockets.sync.server import serve as ws_serve

from app.config import COMFYUI_URL, BASE_DIR

log = logging.getLogger("lan_ws_server")

MAX_WS_BYTES = 64 * 1024 * 1024
DEFAULT_PORT = 5180
DEFAULT_MAX_ACCEPT = 2
DEFAULT_TTL_S = 900.0


class _Session:
    """一条 5070 进程的 WS 连接（QQ bot 或 agent.py 各一条）。"""

    def __init__(self, sock, ip: str) -> None:
        self.sock = sock
        self.ip = ip
        self.send_lock = threading.Lock()
        self.ready = False

    def send_obj(self, obj: dict) -> bool:
        payload = json.dumps(obj, ensure_ascii=False)
        return self._send_raw(payload)

    def send_bytes(self, data: bytes) -> bool:
        return self._send_raw(data)

    def _send_raw(self, payload) -> bool:
        try:
            with self.send_lock:
                self.sock.send(payload)
            return True
        except Exception as exc:
            log.info("向 5070(%s) 推送失败：%s", self.ip, exc)
            return False


class _RemoteTask:
    def __init__(self, task_id: str, job, session, body: str) -> None:
        self.task_id = task_id
        self.job = job
        self.session = session
        self.body = body
        self.state = "queued"
        self.created_at = time.time()
        self.finished_at = None
        self.files_meta: list = []
        self.blobs: list = []
        self.local_paths: list = []

    def is_active(self) -> bool:
        if self.state in ("queued", "running"):
            return True
        return False


class LanHub:
    """协议核心：会话鉴权、任务派发/取消/回传/确认/重连同步（不绑定真实 socket 可单测）。"""

    def __init__(self, token: str, allowed_ips, max_accept: int = DEFAULT_MAX_ACCEPT,
                 ttl_s: float = DEFAULT_TTL_S, output_dir: str = r"D:\AI\ComfyUI\output",
                 enqueue_fn=None, remove_queued_fn=None, abort_fn=None,
                 status_probe_fn=None, queue_counts_fn=None) -> None:
        self.token = token
        self.allowed_ips = set(allowed_ips)
        self.max_accept = int(max_accept)
        self.ttl_s = float(ttl_s)
        self.output_dir = Path(output_dir)
        self._lock = threading.RLock()
        self._sessions: set = set()
        self._tasks: dict[str, _RemoteTask] = {}
        self._event_q: queue.Queue = queue.Queue()
        self._enqueue_fn = enqueue_fn
        self._remove_queued_fn = remove_queued_fn
        self._abort_fn = abort_fn
        self._status_probe_fn = status_probe_fn
        self._queue_counts_fn = queue_counts_fn
        self._last_local_counts = None

    # ─── 默认真实依赖（惰性绑定，测试全注入假实现）──────────────
    def _default_enqueue(self, target, target_id, workflow, skill=None, **kw):
        from app import image_jobs
        return image_jobs.enqueue(target, target_id, workflow, skill=skill, **kw)

    def _default_remove_queued(self, job):
        from app import image_jobs
        return image_jobs.remove_queued_job(job)

    def _default_abort(self, prompt_id):
        from app import image_jobs
        image_jobs._abort(prompt_id)

    def _default_probe(self):
        try:
            resp = requests.get(COMFYUI_URL + "/system_stats", timeout=3)
            data = resp.json()
            devs = data.get("devices") or []
            free_gb = (devs[0].get("vram_free", 0) / float(2 ** 30)) if devs else 0.0
            return True, round(free_gb, 2)
        except Exception as exc:
            log.info("3060 ComfyUI 探活失败：%s", exc)
            return False, 0.0

    def _default_queue_counts(self):
        """只统计 3060 本地 QQ/网页任务，不把远程 5070 派来的任务算进本机负载。

        远程任务入队时 target 恒为 None（见 _on_submit），本地任务 target 非 None。
        """
        from app import image_jobs
        with image_jobs._lock:
            running = 0
            cur = image_jobs._running
            if cur is not None and getattr(cur, "target", None) is not None:
                running = 1
            queued = sum(1 for j in image_jobs._queue
                         if getattr(j, "target", None) is not None)
            return running, queued

    # ─── 会话生命周期与鉴权 ──────────────────────────────────
    def add_session(self, sock, ip: str, auth_header: str):
        ip_ok = (not self.allowed_ips) or (ip in self.allowed_ips)
        token_ok = bool(self.token) and (auth_header == "Bearer %s" % self.token)
        if not (ip_ok and token_ok):
            log.warning("拒绝未授权 WS 接入 ip=%s token_ok=%s", ip, token_ok)
            return None
        sess = _Session(sock, ip)
        with self._lock:
            self._sessions.add(sess)
        return sess

    def remove_session(self, sess: _Session) -> None:
        with self._lock:
            self._sessions.discard(sess)

    def handle_connection(self, websocket) -> None:
        ip = websocket.remote_address[0] if websocket.remote_address else ""
        headers = websocket.request.headers if websocket.request else {}
        sess = self.add_session(websocket, ip, headers.get("Authorization", ""))
        if sess is None:
            try:
                websocket.close(code=1008, reason="unauthorized")
            except Exception as exc:
                log.debug("关闭未授权连接异常：%s", exc)
            return
        log.info("5070 会话接入：ip=%s", ip)
        try:
            while True:
                raw = websocket.recv()
                self.handle_message(sess, raw)
        except Exception as exc:
            log.info("5070 WS 连接结束（%s）：%s", ip, type(exc).__name__)
        finally:
            self.remove_session(sess)
            try:
                websocket.close()
            except Exception as exc:
                log.debug("关闭 WS 连接异常：%s", exc)

    # ─── 入站消息分发 ────────────────────────────────────────
    def handle_message(self, sess: _Session, raw) -> None:
        if isinstance(raw, (bytes, bytearray)):
            log.debug("忽略来自 5070 的意外二进制帧")
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("收到非 JSON 消息，忽略（ip=%s）", sess.ip)
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "hello":
            self._on_hello(sess, msg)
        elif not sess.ready:
            sess.send_obj({"type": "error", "reason": "请先完成 hello 握手"})
        elif mtype == "submit":
            self._on_submit(sess, msg)
        elif mtype == "ack":
            self._on_ack(msg.get("task_id"))
        elif mtype == "cancel":
            self._on_cancel(msg.get("task_id"))
        elif mtype == "sync":
            self._on_sync(sess, msg)

    def _on_hello(self, sess: _Session, msg: dict) -> None:
        if msg.get("token") != self.token:
            sess.send_obj({"type": "error", "reason": "hello token 不符"})
            return
        sess.ready = True
        sess.send_obj({"type": "hello_ok", "proto": 1, "max_accept": self.max_accept})
        self._send_node_status(sess)

    def _node_status(self) -> dict:
        with self._lock:
            remote_active = sum(1 for t in self._tasks.values() if t.is_active())
        probe = self._status_probe_fn or self._default_probe
        comfy_up, vram_gb = probe()
        counts_fn = self._queue_counts_fn or self._default_queue_counts
        local_running, local_queued = counts_fn()
        return {
            "type": "node_status", "comfy_up": bool(comfy_up),
            "vram_free_gb": vram_gb, "local_running": local_running,
            "local_queued": local_queued, "remote_active": remote_active,
            "max_accept": self.max_accept,
            "can_accept": bool(comfy_up and remote_active < self.max_accept
                               and local_running == 0 and local_queued == 0),
        }

    def _send_node_status(self, target: _Session | None = None) -> None:
        st = self._node_status()
        with self._lock:
            self._last_local_counts = (st["local_running"], st["local_queued"])
            sessions = list(self._sessions) if target is None else [target]
        for s in sessions:
            if s.ready:
                s.send_obj(st)

    def _push_status_if_local_changed(self) -> None:
        """本地队列计数变化时主动广播 node_status（纯内存比对，不变则不触发 HTTP 探活）。"""
        counts_fn = self._queue_counts_fn or self._default_queue_counts
        cur = counts_fn()
        with self._lock:
            prev = self._last_local_counts
        if cur != prev:
            self._send_node_status()

    def _ahead(self, job) -> int:
        from app import image_jobs
        return image_jobs.ahead_of(job)

    def _push_queued_updates(self) -> None:
        with self._lock:
            waiting = [t for t in self._tasks.values() if t.state == "queued"]
        for t in waiting:
            ahead = self._ahead(t.job)
            t.session.send_obj({"type": "queued", "task_id": t.task_id, "ahead": ahead})

    def _on_submit(self, sess: _Session, msg: dict) -> None:
        tid = str(msg.get("task_id") or "")
        skill = msg.get("skill")
        workflow = msg.get("workflow") or {}
        if not tid or not workflow:
            sess.send_obj({"type": "error", "task_id": tid, "reason": "submit 参数不完整"})
            return
        with self._lock:
            if tid in self._tasks:
                return
        st = self._node_status()
        if not st["can_accept"]:
            sess.send_obj({"type": "error", "task_id": tid,
                           "reason": "3060 算力通道忙或 ComfyUI 离线"})
            return
        body = str(msg.get("body") or "") or _body_from_workflow(workflow)
        enqueue = self._enqueue_fn or self._default_enqueue
        job, reason = enqueue(None, "lan5070_%s" % tid[:10], workflow, skill=skill)
        if job is None:
            sess.send_obj({"type": "error", "task_id": tid,
                           "reason": reason or "3060 队列拒收"})
            self._send_node_status()
            return
        task = _RemoteTask(tid, job, sess, body)
        with self._lock:
            self._tasks[tid] = task
        sess.send_obj({"type": "queued", "task_id": tid, "ahead": self._ahead(job)})
        self._send_node_status()

    def _on_ack(self, task_id) -> None:
        with self._lock:
            task = self._tasks.pop(str(task_id or ""), None)
        if task is not None:
            self._delete_local_files(task)

    def _on_cancel(self, task_id) -> None:
        with self._lock:
            task = self._tasks.pop(str(task_id or ""), None)
        if task is None:
            return
        job = task.job
        if task.state == "queued" and not getattr(job, "prompt_id", None):
            remover = self._remove_queued_fn or self._default_remove_queued
            remover(job)
        elif getattr(job, "prompt_id", None):
            aborter = self._abort_fn or self._default_abort
            aborter(job.prompt_id)
        task.state = "cancelled"
        self._delete_local_files(task)
        task.session.send_obj({"type": "error", "task_id": task.task_id,
                               "reason": "cancelled"})
        self._send_node_status()
        self._push_queued_updates()

    def _on_sync(self, sess: _Session, msg: dict) -> None:
        ids = list(msg.get("task_ids") or [])
        with self._lock:
            unknown = [tid for tid in ids if tid not in self._tasks]
            known = [self._tasks[tid] for tid in ids if tid in self._tasks]
        for t in known:
            t.session = sess
        sess.send_obj({"type": "sync_reply", "unknown": unknown})
        for t in known:
            self._resend_state(t)
        self._send_node_status(sess)

    def _resend_state(self, task: _RemoteTask) -> None:
        if task.state == "running":
            task.session.send_obj({"type": "running", "task_id": task.task_id,
                                   "prompt_id": task.job.prompt_id})
        elif task.state == "done_sent":
            self._send_result_frames(task)
        else:
            task.session.send_obj({"type": "queued", "task_id": task.task_id,
                                   "ahead": self._ahead(task.job)})

    # ─── image_jobs 事件桥（worker 线程只投递内存队列，绝不阻塞）────────
    def on_image_event(self, job, kind: str) -> None:
        self._event_q.put_nowait((kind, job))

    def _dispatch_event(self, kind: str, job) -> None:
        try:
            self._handle_job_event(kind, job)
        except Exception as exc:
            task = self._find_task_by_job(job)
            log.exception("处理 3060 任务事件失败（%s）", kind)
            if task is not None and task.state not in ("done_sent", "cancelled"):
                with self._lock:
                    self._tasks.pop(task.task_id, None)
                task.state = "error"
                task.finished_at = time.time()
                task.session.send_obj({"type": "error", "task_id": task.task_id,
                                       "reason": "3060 结果收集失败：%s" % exc})
            self._send_node_status()

    def drain_events_once(self) -> None:
        """同步清空当前已入队的任务事件（测试与后台循环共用）。"""
        while True:
            try:
                kind, job = self._event_q.get_nowait()
            except queue.Empty:
                return
            self._dispatch_event(kind, job)

    def run_event_loop(self, stop_event: threading.Event) -> None:
        """后台常驻事件消费循环：空队列 5 秒醒一次做未 ack 清理与本地负载同步。"""
        last_local_check = 0.0
        while not stop_event.is_set():
            try:
                kind, job = self._event_q.get(timeout=5.0)
                self._dispatch_event(kind, job)
            except queue.Empty:
                pass
            self.drain_events_once()
            self.sweep_expired()
            now = time.monotonic()
            if now - last_local_check >= 2.0:
                last_local_check = now
                self._push_status_if_local_changed()
            stop_event.wait(0.05)

    def _find_task_by_job(self, job):
        with self._lock:
            for t in self._tasks.values():
                if t.job is job:
                    return t
        return None

    def _handle_job_event(self, kind: str, job) -> None:
        if kind == "dequeue":
            self._push_queued_updates()
            return
        task = self._find_task_by_job(job)
        if task is None or task.state == "cancelled":
            return
        if kind == "running":
            task.state = "running"
            task.session.send_obj({"type": "running", "task_id": task.task_id,
                                   "prompt_id": job.prompt_id})
            self._send_node_status()
        elif kind in ("done", "cancelled"):
            if kind == "cancelled" or job.error is not None or not job.skill_done:
                reason = str(job.error or "3060 未产出图片")
                task.state = "error"
                task.finished_at = time.time()
                task.session.send_obj({"type": "error", "task_id": task.task_id,
                                       "reason": reason})
            else:
                self._collect_result(task, job)
                self._send_result_frames(task)
            self._send_node_status()
            self._push_queued_updates()

    def _collect_result(self, task: _RemoteTask, job) -> None:
        files, blobs, paths = [], [], []
        for node in ((job.entry or {}).get("outputs") or {}).values():
            if not isinstance(node, dict):
                continue
            for img in (node.get("images") or []):
                if not isinstance(img, dict) or not img.get("filename"):
                    continue
                item = self._read_one_image(img, task.body)
                if item is not None:
                    files.append(item[0])
                    blobs.append(item[1])
                    if item[2]:
                        paths.append(item[2])
        task.files_meta, task.blobs, task.local_paths = files, blobs, paths
        if not files:
            raise RuntimeError("3060 出图完成但 entry 里找不到结果图片")
        task.state = "done_sent"
        task.finished_at = time.time()

    def _read_one_image(self, img: dict, body: str):
        name = str(img.get("filename") or "")
        sub = str(img.get("subfolder") or "").strip("/\\")
        path = self._locate_local_file(name, sub, body)
        if path is not None:
            blob = path.read_bytes()
            rel_sub = sub or body
        else:
            resp = requests.get(COMFYUI_URL + "/view", params={
                "filename": name, "subfolder": sub, "type": "output"}, timeout=30)
            resp.raise_for_status()
            blob = resp.content
            rel_sub = sub or body
        rel = ("%s/%s" % (rel_sub.replace("\\", "/"), name)) if rel_sub else name
        meta = {"rel": rel, "size": len(blob),
                "sha256": hashlib.sha256(blob).hexdigest()}
        return meta, blob, (str(path) if path is not None else None)

    def _locate_local_file(self, name: str, sub: str, body: str):
        root = self.output_dir.resolve()
        candidates = []
        if sub:
            candidates.append(root / sub / name)
        if body and body != sub:
            candidates.append(root / body / name)
        candidates.append(root / name)
        for cand in candidates:
            try:
                rp = cand.resolve()
                if rp.is_relative_to(root) and rp.is_file():
                    return rp
            except OSError:
                continue
        return None

    def _send_result_frames(self, task: _RemoteTask) -> None:
        ok = task.session.send_obj({
            "type": "result", "task_id": task.task_id,
            "entry": task.job.entry or {}, "files": task.files_meta})
        if not ok:
            return
        for blob in task.blobs:
            if not task.session.send_bytes(blob):
                return

    def _delete_local_files(self, task: _RemoteTask) -> None:
        root = self.output_dir.resolve()
        for p in task.local_paths:
            try:
                rp = Path(p).resolve()
                if rp.is_relative_to(root) and rp.is_file():
                    rp.unlink()
            except OSError as exc:
                log.warning("清理已交付临时图片失败 %s：%s", p, exc)
        task.local_paths = []
        task.blobs = []

    def sweep_expired(self, now: float | None = None) -> int:
        """清扫超期未 ack 的结果（防 5070 死机后本地磁盘/内存堆积）。"""
        now = time.time() if now is None else now
        with self._lock:
            stale = [t for t in self._tasks.values()
                     if (t.finished_at is not None and now - t.finished_at > self.ttl_s)
                     or (t.finished_at is None and t.state == "error"
                         and now - t.created_at > self.ttl_s)]
            for t in stale:
                self._tasks.pop(t.task_id, None)
        for t in stale:
            self._delete_local_files(t)
        if stale:
            self._send_node_status()
        return len(stale)


def _body_from_workflow(workflow: dict) -> str:
    for node in workflow.values():
        if not isinstance(node, dict):
            continue
        if "SaveImage" not in str(node.get("class_type") or ""):
            continue
        prefix = str((node.get("inputs") or {}).get("filename_prefix") or "")
        if "/" in prefix.replace("\\", "/"):
            return prefix.replace("\\", "/").rsplit("/", 1)[0]
    return ""


_HUB = None


def start_from_env() -> LanHub | None:
    """在 qq_bot 单实例进程里启动局域网 WS 服务（默认监听 0.0.0.0:5180）。

    未配 `LAN_WS_TOKEN` 时直接跳过（不影响 QQ 机器人正常跑图）。
    """
    global _HUB
    if _HUB is not None:
        return _HUB
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
    token = os.getenv("LAN_WS_TOKEN", "").strip()
    if not token:
        log.info("LAN_WS_TOKEN 未配置，跳过 3060 局域网 WS 服务")
        return None
    port = int(os.getenv("LAN_WS_PORT", str(DEFAULT_PORT)))
    ips = tuple(x.strip() for x in os.getenv(
        "LAN_WS_ALLOWED_IPS", "192.168.0.128,127.0.0.1").split(",") if x.strip())
    max_accept = int(os.getenv("LAN_WS_MAX_ACCEPT", str(DEFAULT_MAX_ACCEPT)))
    output_dir = os.getenv("LAN_COMFY_OUTPUT_DIR", r"D:\AI\ComfyUI\output")
    hub = LanHub(token, ips, max_accept=max_accept, output_dir=output_dir)
    server = ws_serve(hub.handle_connection, host="0.0.0.0", port=port,
                      max_size=MAX_WS_BYTES, ping_interval=20, ping_timeout=20)
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="lan-ws-server").start()

    from app import image_jobs
    image_jobs._EVENT_SINK = hub.on_image_event
    stop_event = threading.Event()
    threading.Thread(target=hub.run_event_loop, args=(stop_event,), daemon=True,
                     name="lan-ws-events").start()
    _HUB = hub
    log.info("3060 局域网 WS 服务已启动：0.0.0.0:%d（白名单 IP %s）", port, ips)
    return hub
