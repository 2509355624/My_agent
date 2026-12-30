# -*- coding: utf-8 -*-
"""单帧清晰度对比探针：官方原点机位下并排渲染几档参数，拼成 2x2 对比图（只读 PLY，不进队列）。

用法（confyui_env python）：
  python tools/sharp_compare.py
输出：state/sharp_probe/compare.png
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
from PIL import Image, ImageDraw  # noqa: E402

from comfy_extras import nodes_gaussian_splat as G  # noqa: E402

PLY = r"D:\AI\ComfyUI-nightly\output\sharp_sample_bear_p3.ply"
OUT = r"D:\AI\my_agent_restructure\state\sharp_probe\compare.png"
W, H = 896, 1344
FOV = 60.0


def render_one(xyz, rgb, op, sc, rt, cam, sharpen, ss, cull):
    dev = xyz.device
    if cull > 0:
        m = op > cull
        xyz, rgb, op, sc, rt = xyz[m], rgb[m], op[m], sc[m], rt[m]
    rw, rh = round(W * ss), round(H * ss)
    bg = G._hex_to_rgb("#000000")
    img, _ = G._render_gaussian(
        xyz, rgb, op, sc, rt, rw, rh, 1.0, bg, cam,
        sharpen=sharpen, headlight_shading=0.0, render_style="color")
    arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
    im = Image.fromarray(arr)
    if ss != 1.0:
        im = im.resize((W, H), Image.LANCZOS)
    return im


def main():
    data = open(PLY, "rb").read()
    xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    to = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(device=dev, dtype=torch.float32)
    xyz_t, sc, rt = to(xyz), to(scale), to(rot)
    rgb = (to(sh[:, 0, :]) * G._C0 + 0.5).clamp(0, 1)
    op = to(opacity).reshape(-1)

    z = xyz_t[:, 2]
    orbit_z = float(z.min().item()) * 1.5
    eye_w = torch.tensor([0.0, 0.0, 0.0], device=dev)
    tgt_w = torch.tensor([0.0, 0.0, -orbit_z], device=dev)
    cam = G._lookat_camera_info(eye_w, tgt_w, FOV, dev, zoom=1.0)

    variants = [
        ("A baseline  sharp2.0 1x", dict(sharpen=2.0, ss=1.0, cull=0.0)),
        ("B cull>0.3  sharp3.5 1x", dict(sharpen=3.5, ss=1.0, cull=0.3)),
        ("C sharp3.0  1.5x SS",     dict(sharpen=3.0, ss=1.5, cull=0.0)),
        ("D combo cull+1.5x sharp3.5", dict(sharpen=3.5, ss=1.5, cull=0.3)),
    ]
    tiles = []
    for label, kw in variants:
        im = render_one(xyz_t, rgb, op, sc, rt, cam, **kw)
        im.thumbnail((420, 630), Image.LANCZOS)
        canvas = Image.new("RGB", (420, 660), (30, 30, 30))
        canvas.paste(im, ((420 - im.width) // 2, 24))
        d = ImageDraw.Draw(canvas)
        d.text((8, 6), label, fill=(255, 255, 255))
        tiles.append(canvas)
        print("done", label)

    grid = Image.new("RGB", (420 * 2, 660 * 2), (0, 0, 0))
    for i, t in enumerate(tiles):
        grid.paste(t, ((i % 2) * 420, (i // 2) * 660))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    grid.save(OUT)

    # 全分辨率存 D 用于裁局部核对
    imd = render_one(xyz_t, rgb, op, sc, rt, cam, sharpen=3.5, ss=1.5, cull=0.3)
    imd.save(r"D:\AI\my_agent_restructure\state\sharp_probe\D_full.png")
    ima = render_one(xyz_t, rgb, op, sc, rt, cam, sharpen=2.0, ss=1.0, cull=0.0)
    ima.save(r"D:\AI\my_agent_restructure\state\sharp_probe\A_full.png")
    face = Image.new("RGB", (1240, 540), (0, 0, 0))
    face.paste(ima.crop((250, 330, 560, 600)).resize((620, 540), Image.LANCZOS), (0, 0))
    face.paste(imd.crop((250, 330, 560, 600)).resize((620, 540), Image.LANCZOS), (620, 0))
    face.save(r"D:\AI\my_agent_restructure\state\sharp_probe\face_compare.png")
    print("saved", OUT, grid.size)


if __name__ == "__main__":
    main()
