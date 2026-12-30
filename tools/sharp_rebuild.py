# -*- coding: utf-8 -*-
"""离屏 SHARP 单图 -> 3D 高斯 PLY 重建（不进 5174 队列、不调 8188 /prompt）。

复用 ComfyUI 自带推理封装：构造 model_config -> run_sharp_inference -> save_ply 落盘。
用法（confyui_env python）：
  python tools/sharp_rebuild.py
输入图 / 输出 PLY 见下方常量。
"""
import os
import sys
import time

COMFY_ROOT = r"D:\AI\ComfyUI-nightly"
RESTRUCTURE = r"D:\AI\my_agent_restructure"
SHARP_NODE = os.path.join(COMFY_ROOT, "custom_nodes", "ComfyUI-SHARP-Gaussian-Stereo")

sys.path.insert(0, COMFY_ROOT)
sys.path.insert(0, SHARP_NODE)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != RESTRUCTURE]
os.chdir(COMFY_ROOT)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

from gaussian_stereo.sharp_inference import run_sharp_inference  # noqa: E402
from gaussian_stereo.sharp.gaussians import save_ply  # noqa: E402

SRC_IMG = r"D:\AI\题材与分镜测试\妹妹的兔子拖鞋篇\P1.png"
OUT_PLY = r"D:\AI\ComfyUI-nightly\output\sharp_sample_slipper_p1.ply"
SHARP_CKPT = r"D:\AI\ComfyUI-nightly\models\sharp\sharp_2572gikvuh.pt"
FOCAL_MM = 30.0


def main():
    t_all = time.time()
    pil = Image.open(SRC_IMG).convert("RGB")
    arr = np.asarray(pil, dtype=np.uint8)
    h, w = arr.shape[:2]
    image = torch.from_numpy(arr.copy()).float().div_(255.0).unsqueeze(0)  # [1,H,W,C]
    print("source", SRC_IMG, f"{w}x{h}")

    model_config = {"model_path": SHARP_CKPT, "precision": "fp16", "dtype": "fp16"}
    t_inf = time.time()
    print("running SHARP inference (模型加载+encode+decode) ...")
    gaussians, f_px, image_shape, _ext, _int = run_sharp_inference(
        model_config, image, focal_length_mm=FOCAL_MM)
    t_inf_done = time.time()

    n = gaussians.mean_vectors.shape[1]
    print("gaussians:", n, "f_px:", round(float(f_px), 2), "shape:", image_shape)

    os.makedirs(os.path.dirname(OUT_PLY), exist_ok=True)
    save_ply(gaussians, f_px, image_shape, OUT_PLY)
    t_save = time.time()
    print("saved PLY:", OUT_PLY,
          f"{os.path.getsize(OUT_PLY) / 1048576:.1f} MB")
    print(f"[timing] inference(加载+推理) {t_inf_done - t_inf:.1f}s  存PLY {t_save - t_inf_done:.1f}s  总计 {t_save - t_all:.1f}s")


if __name__ == "__main__":
    main()
