# -*- coding: utf-8 -*-
"""SHARP 高斯正面小晃动视频：离屏逐帧渲染 + ffmpeg 合成 mp4（不走 5174 队列、不调 8188 /prompt）。

机位：官方查看器默认模型——相机在原图机位（原点朝前看）、60° 标准视角、整张铺开；
逐帧在正面机位附近做小幅 world 平移（左右+上下），target 锁最近点前方，不环绕、不前推、不做数字变焦。
复用已有 PLY，不重跑 SHARP 重建。

用法（confyui_env python）：
  python tools/sharp_sway_render.py
参数见下方常量；SS 为超采样倍率，CULL 为弱点剔除阈值。
"""
import math
import os
import subprocess
import sys
import time

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
RESTRUCTURE = r"D:\AI\my_agent_restructure"
sys.path.insert(0, COMFY_ROOT)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != RESTRUCTURE]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from comfy_extras import nodes_gaussian_splat as G  # noqa: E402

# ---- 可调参数 ----
PLY = os.environ.get("PLY", r"D:\AI\ComfyUI-nightly\output\sharp_sample_bear_p3.ply")
W, H = 896, 1344
FOV = 60.0                # 官方查看器无内参时的默认垂直视角（不再用 35° 长焦）
N_FRAMES = 60
FPS = 24
AX = 0.12                 # 左右晃动幅度（world 单位，已减半）
AY = 0.08                 # 上下晃动幅度（world 单位，已减半）
SPLAT_SCALE = 1.0
SHARPEN = 3.5             # winner-take-more 颜色偏置，越高边缘越硬
SS = 1.5                  # 超采样倍率：高分辨率渲染再 LANCZOS 缩回，抗锯齿更干净
CULL = 0.3                # 剔除 opacity 低于该值的半透明弱点（0 = 不剔）
BG_HEX = "#000000"

FRAMES_DIR = os.environ.get("FRAMES_DIR", r"D:\AI\ComfyUI-nightly\temp\sharp_sway4_frames")
OUT_MP4 = os.environ.get("OUT_MP4", r"D:\AI\ComfyUI-nightly\output\sharp\bear_sway4_00001_.mp4")
FFMPEG = r"D:\gitlab\ffmpeg\ffmpeg\bin\ffmpeg.exe"


def load_splat():
    data = open(PLY, "rb").read()
    xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    to = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(device=dev, dtype=torch.float32)
    xyz_t = to(xyz)
    rgb = (to(sh[:, 0, :]) * G._C0 + 0.5).clamp(0, 1)
    op = to(opacity).reshape(-1)
    sc = to(scale)
    rt = to(rot)
    return dev, xyz_t, rgb, op, sc, rt


def base_camera(xyz_t, dev):
    # 官方查看器默认模型：相机在原图机位（splat 原点）朝前看，target 取最近点前 1.5 倍距离，
    # 不按点云半径拉轨道距离。splat 帧 z 向前；world 帧 z 翻转，故 target_world.z = -orbitZ。
    center = xyz_t.mean(0)
    z = xyz_t[:, 2]
    min_z = float(z.min().item())
    orbit_z = min_z * 1.5
    eye_w = torch.tensor([0.0, 0.0, 0.0], device=dev)
    tgt_w = torch.tensor([0.0, 0.0, -orbit_z], device=dev)
    print("center", center.tolist(), "minZ", round(min_z, 3),
          "orbitZ", round(orbit_z, 3), "frames", N_FRAMES)
    return eye_w, tgt_w


def sway_camera(pos, tgt, fr, dev):
    t = fr / (N_FRAMES - 1)
    dx = AX * math.sin(2 * math.pi * t)
    dy = AY * math.sin(2 * math.pi * t + math.pi / 2)
    eye = pos + torch.tensor([dx, dy, 0.0], device=dev)
    return G._lookat_camera_info(eye, tgt, FOV, dev, zoom=1.0)


def main():
    dev, xyz, rgb, op, sc, rt = load_splat()
    if CULL > 0:
        m = op > CULL
        xyz, rgb, op, sc, rt = xyz[m], rgb[m], op[m], sc[m], rt[m]
        print("cull>%.2f  kept %d splats" % (CULL, xyz.shape[0]))
    pos, tgt = base_camera(xyz, dev)
    bg = G._hex_to_rgb(BG_HEX)
    rw, rh = round(W * SS), round(H * SS)

    os.makedirs(FRAMES_DIR, exist_ok=True)
    for f in os.listdir(FRAMES_DIR):
        os.remove(os.path.join(FRAMES_DIR, f))

    t0 = time.time()
    for fr in range(N_FRAMES):
        cam = sway_camera(pos, tgt, fr, dev)
        img, _mask = G._render_gaussian(
            xyz, rgb, op, sc, rt, rw, rh, SPLAT_SCALE, bg, cam,
            sharpen=SHARPEN, headlight_shading=0.0, render_style="color")
        arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
        im = Image.fromarray(arr)
        if SS != 1.0:
            im = im.resize((W, H), Image.LANCZOS)
        im.save(os.path.join(FRAMES_DIR, "frame_%05d.png" % (fr + 1)))
        if fr == 0 or fr % 10 == 0:
            print("frame %d/%d  %.1fs" % (fr + 1, N_FRAMES, time.time() - t0))

    os.makedirs(os.path.dirname(OUT_MP4), exist_ok=True)
    if os.path.exists(OUT_MP4):
        os.remove(OUT_MP4)
    cmd = [FFMPEG, "-y", "-framerate", str(FPS), "-i",
           os.path.join(FRAMES_DIR, "frame_%05d.png"),
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", OUT_MP4]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("ffmpeg 失败:\n" + r.stderr[-1500:])
    print("DONE", OUT_MP4, "%.1fs" % (time.time() - t0),
          "%.1f MB" % (os.path.getsize(OUT_MP4) / 1024 / 1024))


if __name__ == "__main__":
    main()
