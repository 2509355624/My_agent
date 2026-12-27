"""5070 远程任务执行编排：走 WS 长链接向 3060 派单、等推送、落盘并复用投递，失败回本地。"""

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.core.cancel import Cancelled
from app.features.image import comfy_out

log = logging.getLogger("remote_3060")

# 远程任务已移交回本地 _COMFY 队列时返回给 process/_worker 的哨兵：
# 本地 _COMFY 最终会负责跑完并调用唯一的 _finish，远程这一次不再 _finish。
DEFERRED_TO_LOCAL = object()

_CLIENT = None
_CLIENT_LOCK = threading.Lock()


@dataclass
class RemoteDeps:
    """由 jobs.py 注入的本地依赖回调，保持 remote_3060 不反向 import jobs。"""

    landscape_wf: Callable
    timeout_for: Callable
    handoff_local: Callable
    deliver: Callable
    fail_notice: Callable
    queue_timeout: float
    run_timeout_floor: float
    disconnect_grace: float


def get_client():
    """返回进程内共享的 WS 客户端（首次调用时按配置创建并后台连接）。"""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            from app.core.config.image import (REMOTE_3060_WS_URL,
                                               REMOTE_3060_TOKEN)
            from app.features.image.ws_client_3060 import Remote3060Client
            client = Remote3060Client(
                REMOTE_3060_WS_URL, REMOTE_3060_TOKEN,
                file_writer=_write_files)
            client.start()
            _CLIENT = client
    return _CLIENT


def prewarm_client() -> bool:
    """进程启动时后台预热 3060 WS 长连接（非阻塞）。

    未启用远程分流或未配 token 时不做任何事（测试进程 REMOTE_3060_ENABLED=False，
    因此单测不会拉起真实网络线程）。这样 5070 在跑图时新来的白名单任务不必现等握手。
    """
    from app.core.config.image import REMOTE_3060_ENABLED, REMOTE_3060_TOKEN
    if not (REMOTE_3060_ENABLED and REMOTE_3060_TOKEN):
        return False

    def _run():
        try:
            get_client()
        except Exception as exc:  # noqa: BLE001
            log.warning("预热 3060 WS 客户端失败（后续任务触发时会重试）：%s", exc)

    threading.Thread(target=_run, daemon=True, name="remote3060-prewarm").start()
    return True


def reset_client() -> None:
    """测试用：释放当前客户端句柄引用（不断开后台正在跑的会话）。"""
    global _CLIENT
    with _CLIENT_LOCK:
        _CLIENT = None


def _noncolliding_path(p: Path) -> Path:
    """远端文件名序号与本机独立，同名已存在时改成 _r3060_N 后缀，绝不覆盖已有图。"""
    if not p.exists():
        return p
    for n in range(1, 10000):
        cand = p.with_name("%s_r3060_%d%s" % (p.stem, n, p.suffix))
        if not cand.exists():
            return cand
    raise FileExistsError("远程回传文件重名过多，无法分配新文件名：%s" % p)


def _write_files(files_meta: list, blobs: list, manifest: dict) -> None:
    """把远端回传字节原子写入本机 ComfyUI output 目录（同名自动改名不覆盖）。

    同时把 entry 里对应图片的 subfolder/filename 对齐到实际落盘的文件名，
    保证下游 `output_images(entry)` 一定指向刚落盘的那个文件。
    """
    entry_imgs = []
    for node in ((manifest.get("entry") or {}).get("outputs") or {}).values():
        if isinstance(node, dict):
            entry_imgs.extend(
                img for img in (node.get("images") or []) if isinstance(img, dict))
    for idx, (meta, blob) in enumerate(zip(files_meta, blobs)):
        rel = str(meta.get("rel") or "").strip("/\\").replace("\\", "/")
        path = comfy_out.local_output_path(rel)
        if not path:
            raise ValueError("远程图片路径不合法：%r" % meta.get("rel"))
        p = _noncolliding_path(Path(path))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(".%s.%d.%s.ws3060.tmp" % (p.name, os.getpid(), uuid.uuid4().hex[:8]))
        tmp.write_bytes(blob)
        os.replace(str(tmp), str(p))
        if idx < len(entry_imgs):
            sub, _, name = rel.rpartition("/")
            entry_imgs[idx]["subfolder"] = sub
            entry_imgs[idx]["filename"] = p.name


def is_remote_channel(chan) -> bool:
    """按通道名判断是否为 3060 远程通道（避免循环引用 _GPU3060 实例）。"""
    return getattr(chan, "name", None) == "gpu3060"


def is_remote_job(job) -> bool:
    return is_remote_channel(getattr(job, "chan", None))


def _prep_workflow(job, deps: RemoteDeps):
    body = comfy_out.body_for(job)
    wf = deps.landscape_wf(job, job.workflow) if job.landscape else job.workflow
    try:
        from app.features.image import default_loras
        wf = default_loras.apply(job.skill, wf)
    except Exception:
        log.exception("3060 任务默认 LoRA 装填失败 %s，按原工作流提交", job.skill)
    wf = comfy_out.stamp(wf, body)
    return wf


def _job_cancelled(job) -> bool:
    if getattr(job, "stopped", False):
        return True
    ev = getattr(job, "cancel", None)
    return isinstance(ev, threading.Event) and ev.is_set()


def _phase_state(job, handle, client, deps: RemoteDeps,
                 want_running: bool, deadline: float):
    """检查一次当前阶段结果；None 表示继续等。"""
    if _job_cancelled(job):
        return "stopped"
    state = handle.state
    if state == "done":
        return "done"
    if state == "error":
        return "failed"
    if want_running and state == "running":
        return "running"
    if not client.is_ready() and \
            client.disconnected_seconds() > deps.disconnect_grace:
        return "disconnected"
    if time.time() >= deadline:
        return "timeout"
    return None


def _wait_phase(job, handle, client, deps: RemoteDeps,
                timeout_s: float, want_running: bool) -> str:
    """在 Condition 上等状态推送；0.3s 唤醒一次仅为响应用户本地取消。"""
    deadline = time.time() + max(0.0, float(timeout_s))
    while True:
        with handle.cond:
            outcome = _phase_state(job, handle, client, deps,
                                   want_running, deadline)
            if outcome is not None:
                return outcome
            remain = deadline - time.time()
            handle.cond.wait(min(0.3, max(0.01, remain)))


def _fallback_or_fail(job, deps: RemoteDeps, reason: Any):
    """把任务交回本地 _COMFY 重跑一次；已经回退过的失败只记一次错，不循环。"""
    if getattr(job, "remote_retried", False):
        err = reason if isinstance(reason, Exception) else RuntimeError(str(reason))
        job.error = err
        deps.fail_notice(job, err)
        return None
    log.warning("3060 任务转回 5070 本地重跑（%s %s）：%s",
                job.skill or "?", job.tag or "", reason)
    deps.handoff_local(job)
    return DEFERRED_TO_LOCAL


def _finish_remote_success(job, handle, deps: RemoteDeps):
    job.entry = handle.entry or {}
    job.skill_done = True
    job.error = None
    job.remote_state = "done"
    deps.deliver(job, job.entry)


def process_remote(job, deps: RemoteDeps, client=None):
    """在远程通道 worker 里执行一个 job（同步，返回 None 或 DEFERRED_TO_LOCAL）。"""
    job.remote_node = "3060"
    job.remote_state = "queued"
    job.prompt_id = None          # 绝不把远端 prompt_id 喂给本机 ComfyUI /view
    job.comfy_started = None
    job.started = time.time()
    client = client or get_client()
    tid = uuid.uuid4().hex
    job.remote_task_id = tid
    try:
        if _job_cancelled(job):
            job.error = Cancelled("用户终止了这个任务")
            return None
        wf = _prep_workflow(job, deps)
        try:
            client.submit(tid, job.skill, wf, deps.timeout_for(job))
        except Exception as exc:
            return _fallback_or_fail(job, deps, exc)
        handle = client.get_handle(tid)
        if handle is None:
            return _fallback_or_fail(job, deps, "远程任务句柄丢失")
        return _run_submitted(job, handle, client, deps)
    finally:
        try:
            client.drop_handle(tid)
        except Exception as exc:
            log.debug("清理远程任务句柄异常 task=%s：%s", tid, exc)


def _run_submitted(job, handle, client, deps: RemoteDeps):
    outcome = _wait_phase(job, handle, client, deps, deps.queue_timeout, True)
    if outcome == "running":
        job.remote_state = "running"
        job.comfy_started = time.time()
        timeout_s = max(deps.timeout_for(job), deps.run_timeout_floor)
        outcome = _wait_phase(job, handle, client, deps, timeout_s, False)
    if outcome == "done":
        _finish_remote_success(job, handle, deps)
        return None
    if outcome == "stopped":
        client.send_cancel(job.remote_task_id)
        job.error = Cancelled("用户终止了这个任务")
        return None
    client.send_cancel(job.remote_task_id)
    reason = handle.error or ("3060 任务超时或断连（%s）" % outcome)
    return _fallback_or_fail(job, deps, reason)
