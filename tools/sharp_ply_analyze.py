# -*- coding: utf-8 -*-
"""分析 PLY 点云 opacity 分布与不同阈值下的核心范围（只读）。"""
import os
import sys

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
RESTRUCTURE = r"D:\AI\my_agent_restructure"
sys.path.insert(0, COMFY_ROOT)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != RESTRUCTURE]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from comfy_extras import nodes_gaussian_splat as G  # noqa: E402

PLY = r"D:\AI\ComfyUI-nightly\output\sharp_sample_bear_p3.ply"
data = open(PLY, "rb").read()
xyz, scale, rot, opacity, sh = G._GAUSSIAN_PARSERS["ply"](data)

op = opacity
print("n", len(op))
for q in (0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99):
    print("opacity q%.2f = %.3f" % (q, float(np.quantile(op, q))))

for thr in (0.0, 0.1, 0.2, 0.3, 0.5):
    m = op > thr
    x = xyz[m]
    if len(x) == 0:
        continue
    c = x.mean(0)
    d = np.linalg.norm(x - c, axis=1)
    print("thr %.1f  n=%7d  center=%s  extent99=%.3f  bbox x[%.2f,%.2f] y[%.2f,%.2f] z[%.2f,%.2f]" % (
        thr, m.sum(), c.round(2).tolist(),
        float(np.quantile(d, 0.99)),
        x[:, 0].min(), x[:, 0].max(),
        x[:, 1].min(), x[:, 1].max(),
        x[:, 2].min(), x[:, 2].max()))
