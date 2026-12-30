# -*- coding: utf-8 -*-
"""推近(数字变焦)对比探针：同机位不同 zoom 并排，看主体占比与黑边挤出程度。

用法（confyui_env python）：
  set PLY=<ply路径> && python tools/sharp_zoom_compare.py
输出：state/sharp_probe/zoom_compare.png
"""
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

PLY = os.environ.get("PLY", r"D:\AI\ComfyUI-nightly\output\sharp_sample_slipper_p1.ply")
W, H = 896, 1344
FOV = 60.0
SHARPEN = 3.5
SS = 1.5
CULL = 0.3
ZOOMS = [1.0, 1.2, 1.4]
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

    z = xyz_t[:, 2]
    orbit_z = float(z.min().item()) * 1.5
    eye_w = torch.tensor([0.0, 0.0, 0.0], device=dev)
    tgt_w = torch.tensor([0.0, 0.0, -orbit_z], device=dev)
    rw, rh = round(W * SS), round(H * SS)
    bg = G._hex_to_rgb("#000000")

    tiles = []
    for zoom in ZOOMS:
        cam = G._lookat_camera_info(eye_w, tgt_w, FOV, dev, zoom=zoom)
        img, _ = G._render_gaussian(
            xyz_t, rgb, op, sc, rt, rw, rh, 1.0, bg, cam,
            sharpen=SHARPEN, headlight_shading=0.0, render_style="color")
        arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
        im = Image.fromarray(arr).resize((W, H), Image.LANCZOS)
        im.thumbnail((280, 420), Image.LANCZOS)
        canvas = Image.new("RGB", (280, 450), (30, 30, 30))
        canvas.paste(im, ((280 - im.width) // 2, 26))
        ImageDraw.Draw(canvas).text((8, 6), f"zoom {zoom}", fill=(255, 255, 255))
        tiles.append(canvas)
        print("done zoom", zoom)

    grid = Image.new("RGB", (280 * len(tiles), 450), (0, 0, 0))
    for i, t in enumerate(tiles):
        grid.paste(t, (i * 280, 0))
    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, "zoom_compare.png")
    grid.save(out)
    print("saved", out, grid.size)


if __name__ == "__main__":
    main()
