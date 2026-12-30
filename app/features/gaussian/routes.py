# -*- coding: utf-8 -*-
"""高斯图片网页台（页面 /gaussian）。

链路：上传图 -> 子进程调 SHARP 重建 PLY -> 网页 gsplat 查看；
调好幅度/角度后 -> 子进程离屏逐帧渲染出 MP4。

## 为什么子进程而不是进程内 import torch
主站 Flask 进程的解释器不一定带 ComfyUI 的 torch 环境；把重依赖隔离到
confyui_env 子进程，主站只做任务调度和产物下发，崩了也不拖垮 5174。
任务脚本见 tools/sharp_web_task.py。

## 存储
产物落在 ComfyUI output 下的 sharp/<jobid>/（src.png / model.ply / gaussian_<时间戳>.mp4），
内存任务表只记瞬时状态，重启即空；产物文件不主动删，按 output 目录清理规则走。

## 鉴权
这期跟跑图台/画廊一致：站内站主免登录，信任边界由公网闸兜底；挂 QQ 时再补
会话校验。
"""
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time

from flask import Blueprint, jsonify, request, send_file

from app.config import BASE_DIR, COMFYUI_OUTPUT_DIR
from app.gateways import friend_auth
from app.features.image import comfy_gate
from PIL import Image

log = logging.getLogger("gaussian_api")

bp = Blueprint("gaussian", __name__)

PYTHON = r"D:\AI\confyui_env\Scripts\python.exe"
TASK_SCRIPT = os.path.join(BASE_DIR, "tools", "sharp_web_task.py")
_FALLBACK_OUT = r"D:\AI\ComfyUI-nightly\output\sharp"
OUT_ROOT = (os.path.join(COMFYUI_OUTPUT_DIR, "sharp")
            if COMFYUI_OUTPUT_DIR else _FALLBACK_OUT)
os.makedirs(OUT_ROOT, exist_ok=True)

# 显存互斥统一走 comfy_gate（跨进程 FIFO 闸门），这里不再自造并发上限。
_REBUILD_TIMEOUT = 180
_RENDER_TIMEOUT = 900

# 一键出片的基准渲染参数（轻微晃动口径：0.12/0.08，黑底，96 帧 24fps = 4 秒）。
AUTO_PARAMS = {
    "ax": 0.12, "ay": 0.08, "fov": 60.0, "n_frames": 96, "fps": 24,
    "splat_scale": 1.0, "sharpen": 3.5, "ss": 1.5, "cull": 0.3,
    "bg_hex": "#000000",
}

_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _new_job_id():
    t = time.time()
    st = time.localtime(t)
    ms = int(round((t - int(t)) * 1000)) % 1000
    return "GW-%s-%s-%03d" % (time.strftime("%Y%m%d", st),
                              time.strftime("%H%M%S", st), ms)


def _workdir(job):
    """任务临时工作目录（系统 temp）：原图 / 点云 / 帧 PNG / 状态 json 都放这里，
    不进产物目录；成片后由 _cleanup_workdir 清掉。产物目录只留成片 MP4。"""
    wd = job.get("_workdir")
    if not wd:
        wd = tempfile.mkdtemp(prefix="gw-")
        job["_workdir"] = wd
    return wd


def _mp4_path(job_id):
    # 成片直接平铺在产物根目录，文件名带日期+时分秒+毫秒，避免 QQ 侧重名覆盖。
    return os.path.join(OUT_ROOT,
                        "gaussian_%s.mp4" % job_id.split("-", 1)[1])


def _cleanup_workdir(job):
    """删掉任务临时工作目录（含原图/点云/帧 PNG/状态 json）。幂等。"""
    wd = job.get("_workdir")
    if wd:
        shutil.rmtree(wd, ignore_errors=True)
        job["_workdir"] = ""


def _public(job):
    return {k: job.get(k) for k in
            ("id", "state", "width", "height", "error", "ts",
             "ply", "mp4", "params")}


def _run_subprocess(job, task, timeout):
    """子进程跑任务脚本，结果写回 job。线程内调用。"""
    task_dir = _workdir(job)
    task_json = os.path.join(task_dir, "task_%s.json" % task["mode"])
    with open(task_json, "w", encoding="utf-8") as f:
        json.dump(task, f, ensure_ascii=False)
    try:
        proc = subprocess.Popen(
            [PYTHON, TASK_SCRIPT, task_json],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace")
        job["proc"] = proc
        out, _ = proc.communicate(timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError("任务进程退出码 %s" % proc.returncode)
        result_path = os.path.join(task_dir, "result.json")
        with open(result_path, encoding="utf-8") as f:
            result = json.load(f)
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "任务失败")
        if task["mode"] == "rebuild":
            job["ply"] = result["ply"]
            job["width"] = result["width"]
            job["height"] = result["height"]
            job["state"] = "done"
        else:
            job["mp4"] = result["mp4"]
            job["state"] = "done"
    except Exception as e:
        log.warning("高斯任务 %s 失败: %s", job["id"], e)
        job["state"] = "error"
        job["error"] = str(e)[:500]


def _with_gate(label, job, fn):
    """拿 comfy_gate 本地显存独占锁跑 fn()；超时/异常置 error，finally 放锁。"""
    gate = None
    try:
        try:
            gate = comfy_gate.hold(label)
        except TimeoutError as exc:
            job["state"] = "error"
            job["error"] = str(exc)[:500]
            log.warning("高斯等显存锁超时: %s", exc)
            return
        fn()
    finally:
        if gate is not None:
            gate.release()


def _rebuild_thread(job, task):
    def _run():
        job["state"] = "rebuilding"
        _run_subprocess(job, task, _REBUILD_TIMEOUT)
    _with_gate("高斯重建 " + job["id"], job, _run)


def _render_thread(job, task):
    def _run():
        job["state"] = "rendering"
        _run_subprocess(job, task, _RENDER_TIMEOUT)
    try:
        _with_gate("高斯渲染 " + job["id"], job, _run)
    finally:
        _cleanup_workdir(job)


def _auto_thread(job, rebuild_task, render_task):
    """一键出片：拿显存锁 → 重建 PLY → 渲染 MP4 → 放锁。

    锁包住整道（含尾部 ffmpeg 合成）：ffmpeg 只吃 CPU 不抢显存，整段持锁多占
    几十秒 CPU，换取不把子进程拆开；显存互斥由 comfy_gate 保证 FIFO 串行。
    """
    def _run():
        # 走到这里说明已经拿到显存锁（轮到自己），才发「开始生成」。
        _notify_started(job)
        job["state"] = "rebuilding"
        _run_subprocess(job, rebuild_task, _REBUILD_TIMEOUT)
        if job["state"] != "done":
            return
        job["state"] = "rendering"
        _run_subprocess(job, render_task, _RENDER_TIMEOUT)
        if job["state"] == "done" and job.get("mp4"):
            _deliver_qq(job)
    try:
        _with_gate("高斯 " + job["id"], job, _run)
    finally:
        _release_pending(job)
        _cleanup_workdir(job)


def _add_pending(job):
    """登记进全局待跑计数（只作报数账本，不接生图额度/在途名额）。失败不挡出图。"""
    try:
        comfy_gate.add_pending(1)
        job["_pending"] = True
    except Exception as e:
        log.warning("高斯待跑计数登记失败（%s），不影响出图", e)
        job["_pending"] = False


def _release_pending(job):
    """任务终结时摘掉待跑计数，幂等。"""
    if not job.get("_pending"):
        return
    try:
        comfy_gate.release_pending(1)
    except Exception as e:
        log.warning("高斯待跑计数释放失败（%s）", e)
    job["_pending"] = False


def _ahead_count():
    """前面还有几张：全局待跑总数减去自己这一张。读不到兜底 0。"""
    try:
        return max(0, comfy_gate.pending_total() - 1)
    except Exception:
        return 0


def _notify_queued(job, ahead):
    """入队后立刻私聊：正在排队 + 前面几张。失败只记日志，不挡任务。"""
    target = job.get("qq_target")
    tid = job.get("qq_target_id")
    if target != "private" or not tid:
        return
    try:
        from app.features.qq import api as qq_api
        if ahead > 0:
            msg = ("高斯图片已提交，正在排队，前面还有 %d 张，轮到后自动生成，"
                   "成片私聊发回 QQ。" % ahead)
        else:
            msg = "高斯图片已提交，前面没有排队任务，马上开始生成，成片私聊发回 QQ。"
        qq_api.send_private(int(tid), msg)
        log.info("高斯排队通知私聊 %s（前面 %d 张）", tid, ahead)
    except Exception as e:
        log.warning("高斯排队通知失败 %s: %s", tid, e)


def _notify_started(job):
    """拿到显存锁、真正开跑后私聊一条（此时前面已是 0，不带排队数）。"""
    target = job.get("qq_target")
    tid = job.get("qq_target_id")
    if target != "private" or not tid:
        return
    try:
        from app.features.qq import api as qq_api
        qq_api.send_private(int(tid), "高斯图片开始生成，成片完成后发回。")
        log.info("高斯开始通知私聊 %s", tid)
    except Exception as e:
        log.warning("高斯开始通知失败 %s: %s", tid, e)


def _deliver_qq(job):
    """成片后私聊回发 MP4（仅跑图台私聊令牌绑定的会话）。失败只记日志，不重试。"""
    target = job.get("qq_target")
    tid = job.get("qq_target_id")
    mp4 = job.get("mp4")
    if target != "private" or not tid:
        log.info("高斯任务未绑私聊会话，跳过回发（target=%r）", target)
        return
    if not mp4 or not os.path.isfile(mp4):
        log.warning("高斯成片文件不存在，跳过回发：%s", mp4)
        return
    try:
        from app.features.qq import api as qq_api
        qq_api.send_private_video(int(tid), mp4, caption="高斯图片成片",
                                  name=os.path.basename(mp4))
        log.info("高斯成片已私聊发回 %s（%s）", tid, os.path.basename(mp4))
    except Exception as e:
        log.warning("高斯成片回发 QQ 失败 %s: %s", tid, e)


def _bind_runbench_token(job, k):
    """跑图台令牌解析出私聊会话就记到 job 上；群聊/无效令牌不绑。"""
    parsed = friend_auth.parse_runbench_token(k or "")
    if not parsed:
        log.info("高斯任务令牌未解析成功（k=%r），不回发 QQ", (k or "")[:16])
        return
    target, target_id = parsed
    if target == "private":
        job["qq_target"] = "private"
        job["qq_target_id"] = target_id
        log.info("高斯任务绑定私聊会话 %s", target_id)
    else:
        log.info("高斯任务令牌为群聊 %s，不私聊回发", target_id)


@bp.route("/api/gaussian/rebuild", methods=["POST"])
def api_rebuild():
    """上传图片 -> 重建 PLY。multipart 字段 file。"""
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "没收到图片"}), 400
    upload = request.files["file"]
    if not upload.filename:
        return jsonify({"ok": False, "error": "图片名为空"}), 400

    job_id = _new_job_id()
    job = {"id": job_id, "state": "queued", "src": "", "ply": "",
           "mp4": "", "width": 0, "height": 0, "params": {},
           "error": "", "ts": time.time(), "proc": None}
    task_dir = _workdir(job)
    src_path = os.path.join(task_dir, "src.png")

    try:
        pil = Image.open(upload.stream).convert("RGB")
        w, h = pil.size
        pil.save(src_path)
    except Exception as e:
        _cleanup_workdir(job)
        return jsonify({"ok": False, "error": "图片解析失败: %s" % e}), 400

    job["src"] = src_path
    job["width"], job["height"] = w, h
    ply_path = os.path.join(task_dir, "model.ply")
    task = {"mode": "rebuild", "src_img": src_path, "out_ply": ply_path}

    with _JOBS_LOCK:
        _JOBS[job_id] = job
    threading.Thread(target=_rebuild_thread, args=(job, task),
                     daemon=True).start()
    return jsonify({"ok": True, "job": _public(job)})


@bp.route("/api/gaussian/auto", methods=["POST"])
def api_auto():
    """上传图片 -> 自动重建 PLY -> 自动基准参数渲染 MP4，一条龙不用手动分步。"""
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "没收到图片"}), 400
    upload = request.files["file"]
    if not upload.filename:
        return jsonify({"ok": False, "error": "图片名为空"}), 400

    job_id = _new_job_id()
    job = {"id": job_id, "state": "queued", "src": "", "ply": "",
           "mp4": "", "width": 0, "height": 0, "params": dict(AUTO_PARAMS),
           "error": "", "ts": time.time(), "proc": None,
           "qq_target": "", "qq_target_id": ""}
    task_dir = _workdir(job)
    src_path = os.path.join(task_dir, "src.png")

    try:
        pil = Image.open(upload.stream).convert("RGB")
        w, h = pil.size
        pil.save(src_path)
    except Exception as e:
        _cleanup_workdir(job)
        return jsonify({"ok": False, "error": "图片解析失败: %s" % e}), 400

    job["src"] = src_path
    job["width"], job["height"] = w, h
    ply_path = os.path.join(task_dir, "model.ply")
    frames_dir = os.path.join(task_dir, "frames")
    mp4_path = _mp4_path(job_id)
    _bind_runbench_token(job, request.form.get("k") or "")
    _add_pending(job)
    _notify_queued(job, _ahead_count())
    rebuild_task = {"mode": "rebuild", "src_img": src_path, "out_ply": ply_path}
    render_task = {"mode": "render", "out_ply": ply_path, "out_mp4": mp4_path,
                   "frames_dir": frames_dir,
                   "width": w, "height": h, **AUTO_PARAMS}

    with _JOBS_LOCK:
        _JOBS[job_id] = job
    threading.Thread(target=_auto_thread, args=(job, rebuild_task, render_task),
                     daemon=True).start()
    return jsonify({"ok": True, "job": _public(job)})


@bp.route("/api/gaussian/render", methods=["POST"])
def api_render():
    """按当前参数把已有 PLY 渲染成 MP4。json: id + 幅度/角度等参数。"""
    data = request.get_json(silent=True) or {}
    job_id = str(data.get("id") or "").strip()
    job = _JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "任务不存在，先重建"}), 404
    if not job.get("ply") or not os.path.isfile(job["ply"]):
        return jsonify({"ok": False, "error": "点云还没重建好"}), 400
    if job["state"] in ("rebuilding", "rendering"):
        return jsonify({"ok": False, "error": "任务进行中，稍等"}), 400

    def _num(key, default, lo, hi):
        try:
            v = float(data.get(key, default))
            return min(hi, max(lo, v))
        except (TypeError, ValueError):
            return default

    params = {
        "ax": _num("ax", 0.12, 0.0, 0.6),
        "ay": _num("ay", 0.08, 0.0, 0.6),
        "fov": _num("fov", 60.0, 20.0, 100.0),
        "n_frames": int(_num("n_frames", 96, 12, 240)),
        "fps": int(_num("fps", 24, 12, 30)),
        "splat_scale": _num("splat_scale", 1.0, 0.2, 3.0),
        "sharpen": _num("sharpen", 3.5, 0.0, 8.0),
        "ss": _num("ss", 1.5, 1.0, 2.0),
        "cull": _num("cull", 0.3, 0.0, 0.8),
        "bg_hex": str(data.get("bg_hex") or "#000000"),
    }
    job["params"] = params

    mp4_path = _mp4_path(job_id)
    frames_dir = os.path.join(job.get("_workdir") or "", "frames")
    task = {"mode": "render", "out_ply": job["ply"], "out_mp4": mp4_path,
            "frames_dir": frames_dir,
            "width": job["width"], "height": job["height"], **params}
    with _JOBS_LOCK:
        # 提交即置 rendering，不能留着上一轮的 done，否则前端轮询会误判完成、
        # 去拉还没生成的 mp4。
        job["state"] = "rendering"
        job["mp4"] = ""
        job["error"] = ""
    threading.Thread(target=_render_thread, args=(job, task),
                     daemon=True).start()
    return jsonify({"ok": True, "job": _public(job)})


@bp.route("/api/gaussian/status/<job_id>")
def api_status(job_id):
    job = _JOBS.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    return jsonify({"ok": True, "job": _public(job)})


@bp.route("/api/gaussian/ply/<job_id>")
def api_ply(job_id):
    job = _JOBS.get(job_id)
    if not job or not job.get("ply") or not os.path.isfile(job["ply"]):
        return jsonify({"ok": False, "error": "点云不存在"}), 404
    return send_file(job["ply"], conditional=True,
                     mimetype="application/octet-stream")


@bp.route("/api/gaussian/src/<job_id>")
def api_src(job_id):
    job = _JOBS.get(job_id)
    if not job or not job.get("src") or not os.path.isfile(job["src"]):
        return jsonify({"ok": False, "error": "原图不存在"}), 404
    return send_file(job["src"], conditional=True, mimetype="image/png")


@bp.route("/api/gaussian/mp4/<job_id>")
def api_mp4(job_id):
    job = _JOBS.get(job_id)
    if not job or not job.get("mp4") or not os.path.isfile(job["mp4"]):
        return jsonify({"ok": False, "error": "视频还没渲染好"}), 404
    return send_file(job["mp4"], conditional=True,
                     mimetype="video/mp4")
