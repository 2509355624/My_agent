# -*- coding: utf-8 -*-
"""离屏渲染 SHARP 高斯正面单帧探针：验证正面机位构图（不进 5174 队列、不调 /prompt）。

用法（confyui_env python）：
  python tools/sharp_sway_probe.py
输出：state/sharp_probe/front_single.png
"""
import math
import os
import sys

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
RESTRUCTURE = r"D:\AI\my_agent_restructure"

# 必须在 import comfy 之前把 ComfyUI 根放到最前，并剔掉 restructure，避免 `app` 包被抢先。
sys.path.insert(0, COMFY_ROOT)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != RESTRUCTURE]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from comfy_extras import nodes_gaussian_splat as G  # noqa: E402

PLY = r"D:\AI\ComfyUI-nightly\output\sharp_sample_bear_p3.ply"
OUT = r"D:\AI\my_agent_restructure\state\sharp_probe\front_single.png"
W, H = 896, 1344
FOV = 35.0
# 取景系数：分母越大机位越近。0.9 为节点默认边距，这里收紧到 1.5 拉近主体。
DIST_SCALE = float(os.environ.get("DIST_SCALE", "1.5"))


def main():
    data = open(PLY, "rb").read()
    xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    to = lambda a: torch.from_numpy(np.ascontiguousarray(a)).to(device=dev, dtype=torch.float32)

    xyz_t = to(xyz)
    rgb = (to(sh[:, 0, :]) * G._C0 + 0.5).clamp(0, 1)
    op = to(opacity).reshape(-1)
    sc = to(scale)
    rt = to(rot)

    center = xyz_t.mean(0)
    extent = float(G._quantile((xyz_t - center).norm(dim=-1), 0.99).item())
    dist = extent / (math.tan(math.radians(FOV) / 2) * DIST_SCALE)
    print("device", dev, "center", center.tolist(),
          "extent", round(extent, 3), "dist", round(dist, 3))

    # 正面：yaw=0, pitch=0，朝向 +Z。
    base_cam = G._orbit_camera_info(0.0, 0.0, dist, FOV, center, dev)
    print("base_cam", base_cam)

    bg = G._hex_to_rgb("#000000")
    img, _mask = G._render_gaussian(
        xyz_t, rgb, op, sc, rt, W, H, 1.0, bg, base_cam,
        sharpen=2.0, headlight_shading=0.0, render_style="color")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    arr = (img.cpu().numpy().clip(0, 1) * 255).astype(np.uint8)
    Image.fromarray(arr).save(OUT)
    print("saved", OUT, arr.shape)


if __name__ == "__main__":
    main()
