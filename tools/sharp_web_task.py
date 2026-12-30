# -*- coding: utf-8 -*-
"""高斯网页台的离屏任务执行器（由 5174 后端起子进程调用，confyui_env 解释器跑）。

两种模式，参数从任务 JSON 读，结果写同目录 result.json：
  mode=rebuild : 单图 -> SHARP 重建 PLY
  mode=render  : 已有 PLY -> 逐帧光栅化 + ffmpeg 合成 MP4

任务 JSON 字段见 app/gaussian_api.py 下发的结构。本脚本不 import 主站 app，
避免 Flask 进程与 ComfyUI 的 torch 环境互相干扰。
"""
import json
import math
import os
import subprocess
import sys
import time

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
SHARP_NODE = os.path.join(COMFY_ROOT, "custom_nodes",
                          "ComfyUI-SHARP-Gaussian-Stereo")
CKPT = os.path.join(COMFY_ROOT, "models", "sharp",
                    "sharp_2572gikvuh.pt")
FFMPEG = r"D:\gitlab\ffmpeg\ffmpeg\bin\ffmpeg.exe"
FOCAL_MM = 30.0

sys.path.insert(0, COMFY_ROOT)
sys.path.insert(0, SHARP_NODE)
# 剔除已知会抢 import 的旧工作目录，避免其包名先于 ComfyUI 被解析（沿用旧离屏脚本口径）。
sys.path[:] = [p for p in sys.path
                if os.path.abspath(p) not in
                (r"D:\AI\my_agent_restructure",
                 r"D:\AI\my_agent_restructure\tools")]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from gaussian_stereo.sharp_inference import run_sharp_inference  # noqa: E402
from gaussian_stereo.sharp.gaussians import save_ply  # noqa: E402
from comfy_extras import nodes_gaussian_splat as G  # noqa: E402


def _result(task_dir, **payload):
    payload.setdefault("ok", False)
    with open(os.path.join(task_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def do_rebuild(task):
    src = task["src_img"]
    out_ply = task["out_ply"]
    pil = Image.open(src).convert("RGB")
    arr = np.asarray(pil, dtype=np.uint8)
    h, w = arr.shape[:2]
    image = torch.from_numpy(arr.copy()).float().div_(255.0).unsqueeze(0)
    model_config = {"model_path": CKPT, "precision": "fp16", "dtype": "fp16"}
    gaussians, f_px, shape, _ext, _int = run_sharp_inference(
        model_config, image, focal_length_mm=FOCAL_MM)
    os.makedirs(os.path.dirname(out_ply), exist_ok=True)
    save_ply(gaussians, f_px, shape, out_ply)
    return w, h


def _load_splat(ply_path):
    data = open(ply_path, "rb").read()
    xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    to = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(
        device=dev, dtype=torch.float32)
    xyz_t = to(xyz)
    rgb = (to(sh[:, 0, :]) * G._C0 + 0.5).clamp(0, 1)
    op = to(opacity).reshape(-1)
    sc = to(scale)
    rt = to(rot)
    return dev, xyz_t, rgb, op, sc, rt


def do_render(task):
    ply_path = task["out_ply"]
    out_mp4 = task["out_mp4"]
    W = int(task["width"])
    H = int(task["height"])
    fov = float(task.get("fov", 60.0))
    n_frames = int(task.get("n_frames", 60))
    fps = int(task.get("fps", 24))
    ax = float(task.get("ax", 0.12))
    ay = float(task.get("ay", 0.08))
    splat_scale = float(task.get("splat_scale", 1.0))
    sharpen = float(task.get("sharpen", 3.5))
    ss = float(task.get("ss", 1.5))
    cull = float(task.get("cull", 0.3))
    bg_hex = task.get("bg_hex", "#000000")

    dev, xyz, rgb, op, sc, rt = _load_splat(ply_path)
    if cull > 0:
        m = op > cull
        xyz, rgb, op, sc, rt = xyz[m], rgb[m], op[m], sc[m], rt[m]

    # 官方查看器默认机位：相机在原点朝前看，target 取最近点前方 1.5 倍距离。
    z = xyz[:, 2]
    min_z = float(z.min().item())
    orbit_z = min_z * 1.5
    eye_w = torch.tensor([0.0, 0.0, 0.0], device=dev)
    tgt_w = torch.tensor([0.0, 0.0, -orbit_z], device=dev)
    bg = G._hex_to_rgb(bg_hex)
    rw, rh = round(W * ss), round(H * ss)

    # 帧 PNG 放后端下发的临时帧目录（不进产物目录）；没下发时回退成片旁的 frames。
    frames_dir = task.get("frames_dir") or os.path.join(
        os.path.dirname(out_mp4), "frames")
    os.makedirs(frames_dir, exist_ok=True)
    for f in os.listdir(frames_dir):
        os.remove(os.path.join(frames_dir, f))

    t0 = time.time()
    for fr in range(n_frames):
        # 末帧停在 (n-1)/n 而不是 1：避免末帧与首帧完全重合，循环播放时同帧放两遍造成顿挫。
        t = fr / n_frames if n_frames > 1 else 0.0
        dx = ax * math.sin(2 * math.pi * t)
        dy = ay * math.sin(2 * math.pi * t + math.pi / 2)
        eye = eye_w + torch.tensor([dx, dy, 0.0], device=dev)
        cam = G._lookat_camera_info(eye, tgt_w, fov, dev, zoom=1.0)
        img, _mask = G._render_gaussian(
            xyz, rgb, op, sc, rt, rw, rh, splat_scale, bg, cam,
            sharpen=sharpen, headlight_shading=0.0, render_style="color")
        arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
        im = Image.fromarray(arr)
        if ss != 1.0:
            im = im.resize((W, H), Image.LANCZOS)
        im.save(os.path.join(frames_dir, "frame_%05d.png" % (fr + 1)))

    os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
    if os.path.exists(out_mp4):
        os.remove(out_mp4)
    cmd = [FFMPEG, "-y", "-framerate", str(fps), "-i",
           os.path.join(frames_dir, "frame_%05d.png"),
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
           "-pix_fmt", "yuv420p", out_mp4]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("ffmpeg 失败:\n" + r.stderr[-1500:])
    secs = time.time() - t0
    return W, H, secs


def main():
    task_path = sys.argv[1]
    task_dir = os.path.dirname(os.path.abspath(task_path))
    with open(task_path, encoding="utf-8") as f:
        task = json.load(f)
    try:
        if task["mode"] == "rebuild":
            w, h = do_rebuild(task)
            _result(task_dir, ok=True, mode="rebuild", width=w, height=h,
                    ply=task["out_ply"])
        elif task["mode"] == "render":
            w, h, secs = do_render(task)
            _result(task_dir, ok=True, mode="render", width=w, height=h,
                    mp4=task["out_mp4"], secs=round(secs, 1))
        else:
            _result(task_dir, ok=False, error="未知模式 %r" % task.get("mode"))
    except Exception as e:
        import traceback
        traceback.print_exc()
        _result(task_dir, ok=False, error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
