# -*- coding: utf-8 -*-
"""单帧探针：对指定 PLY 用官方原点机位 + sway4 高清档渲染一张全尺寸 PNG（只读，不进队列）。

用法（confyui_env python）：
  set PLY=<ply路径> && python tools/sharp_probe_ply.py
输出：state/sharp_probe/probe_full.png + probe_face.png
"""
import math
import os
import sys

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
RESTRUCTURE = r"D:\AI\my_agent_restructure"
sys.path.insert(0, COMFY_ROOT)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != RESTRUCTURE]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from comfy_extras import nodes_gaussian_splat as G  # noqa: E402

PLY = os.environ.get("PLY", r"D:\AI\ComfyUI-nightly\output\sharp_sample_slipper_p1.ply")
W, H = 896, 1344
FOV = 60.0
SHARPEN = 3.5
SS = 1.5
CULL = 0.3
OUT_DIR = r"D:\AI\my_agent_restructure\state\sharp_probe"


def main():
    data = open(PLY, "rb").read()
    xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    to = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(device=dev, dtype=torch.float32)
    xyz_t, sc, rt = to(xyz), to(scale), to(rot)
    rgb = (to(sh[:, 0, :]) * G._C0 + 0.5).clamp(0, 1)
    op = to(opacity).reshape(-1)
    if CULL > 0:
        m = op > CULL
        xyz_t, rgb, op, sc, rt = xyz_t[m], rgb[m], op[m], sc[m], rt[m]
    print("kept", xyz_t.shape[0])

    z = xyz_t[:, 2]
    orbit_z = float(z.min().item()) * 1.5
    eye_w = torch.tensor([0.0, 0.0, 0.0], device=dev)
    tgt_w = torch.tensor([0.0, 0.0, -orbit_z], device=dev)
    cam = G._lookat_camera_info(eye_w, tgt_w, FOV, dev, zoom=1.0)

    rw, rh = round(W * SS), round(H * SS)
    bg = G._hex_to_rgb("#000000")
    img, _ = G._render_gaussian(
        xyz_t, rgb, op, sc, rt, rw, rh, 1.0, bg, cam,
        sharpen=SHARPEN, headlight_shading=0.0, render_style="color")
    arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
    im = Image.fromarray(arr).resize((W, H), Image.LANCZOS) if SS != 1.0 else Image.fromarray(arr)

    os.makedirs(OUT_DIR, exist_ok=True)
    full = os.path.join(OUT_DIR, "probe_full.png")
    im.save(full)
    # 脸部裁切（中上偏中，按 896x1344 估算）
    face = im.crop((300, 360, 600, 620)).resize((600, 520), Image.LANCZOS)
    face.save(os.path.join(OUT_DIR, "probe_face.png"))
    print("saved", full, im.size, "orbitZ", round(orbit_z, 3))


if __name__ == "__main__":
    main()
