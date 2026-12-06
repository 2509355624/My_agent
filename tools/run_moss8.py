"""跑一张 MiaoMiao Harem MOSS + DMD2 8 步的测试图。

工作流取自用户在 ComfyUI 里那份 UI 稿（`moss8步长.json`）的提示词与参数，
但**用 API 格式提交**，并且走 `image_jobs.enqueue`——和 QQ 机器人同一条队列、
同一个 `comfy_gate` 独占锁，所以能验证真实排队与显存策略。

链路（与 UI 稿补全后一致）：
  UNETLoader → LoraLoader(DMD2) → ModelSamplingAuraFlow(shift5)
            → SkipLayerGuidanceDiTSimple(22) → KSampler(8步/cfg1/euler/sgm_uniform)
"""
import argparse
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import image_jobs  # noqa: E402
from app.config import COMFYUI_OUTPUT_DIR  # noqa: E402

UI_WF = r"D:/AI/ComfyUI_v037/user/default/workflows/moss8步长.json"
MODEL = "miaomiaoHaremMOSS_baseV10_int8.safetensors"
CLIP = "qwen3.5_9b_int8_convrot.safetensors"
VAE = "flux2-vae.safetensors"
LORA = "lodestones-8-steps-dmd2-lora.safetensors"
OUT_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "dist", "moss8")


def ui_prompts():
    """从 UI 稿里取质量词 / 主体 JSON / 负向词，保证和用户在 ComfyUI 里看到的一致。"""
    wf = json.load(open(UI_WF, encoding="utf-8"))
    nodes = {n["id"]: n for n in wf["nodes"]}
    quality = nodes[40]["widgets_values"][0].strip()
    body = nodes[41]["widgets_values"][0].strip()
    negative = nodes[5]["widgets_values"][0].strip()
    return quality + ", " + body, negative, body


def build_workflow(positive, negative, seed, steps, cfg, width, height,
                   slg=True, lora_strength=1.0):
    wf = {
        "1": {"class_type": "MOSSImageUNETLoader",
              "inputs": {"unet_name": MODEL, "weight_dtype": "default"}},
        "31": {"class_type": "MOSSImageCLIPLoader",
               "inputs": {"clip_name": CLIP, "device": "default"}},
        "32": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "48": {"class_type": "LoraLoader",
               "inputs": {"model": ["1", 0], "clip": ["31", 0],
                          "lora_name": LORA,
                          "strength_model": lora_strength,
                          "strength_clip": 1.0}},
        "15": {"class_type": "ModelSamplingAuraFlow",
               "inputs": {"model": ["48", 0], "shift": 5.0, "sampling": "flow"}},
        "4": {"class_type": "CLIPTextEncode",
              "inputs": {"clip": ["48", 1], "text": positive}},
        "5": {"class_type": "CLIPTextEncode",
              "inputs": {"clip": ["48", 1], "text": negative}},
        "6": {"class_type": "EmptyFlux2LatentImage",
              "inputs": {"width": width, "height": height, "batch_size": 1}},
        "17": {"class_type": "VAEDecode",
               "inputs": {"samples": ["16", 0], "vae": ["32", 0]}},
        "18": {"class_type": "SaveImage",
               "inputs": {"images": ["17", 0],
                          "filename_prefix": "MOSS-Image/miaoHarem_8step"}},
    }
    model_src = ["15", 0]
    if slg:
        wf["13"] = {"class_type": "SkipLayerGuidanceDiTSimple",
                    "inputs": {"model": ["15", 0], "double_layers": "",
                               "single_layers": "22",
                               "start_percent": 0.0, "end_percent": 1.0}}
        model_src = ["13", 0]
    wf["16"] = {"class_type": "KSampler",
                "inputs": {"model": model_src,
                           "positive": ["4", 0], "negative": ["5", 0],
                           "latent_image": ["6", 0], "seed": seed,
                           "steps": steps, "cfg": cfg,
                           "sampler_name": "euler", "scheduler": "sgm_uniform",
                           "denoise": 1.0}}
    return wf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=1066292772800337)
    ap.add_argument("--steps", type=int, default=8)
    ap.add_argument("--cfg", type=float, default=1.0)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=1536)
    ap.add_argument("--no-slg", action="store_true", help="关掉 SLG（DMD 模型常不需要）")
    ap.add_argument("--lora", type=float, default=1.0)
    ap.add_argument("--tag", default="dmd2")
    args = ap.parse_args()

    positive, negative, _ = ui_prompts()
    wf = build_workflow(positive, negative, args.seed, args.steps, args.cfg,
                        args.width, args.height, slg=not args.no_slg,
                        lora_strength=args.lora)

    os.makedirs(OUT_ROOT, exist_ok=True)
    print("模型 %s | LoRA %s | %dx%d | %d 步 cfg %.1f | SLG %s"
          % (MODEL, LORA, args.width, args.height, args.steps, args.cfg,
             "关" if args.no_slg else "22(0~1)"), flush=True)

    # 走 QQ 那条队列：同一把 comfy_gate 独占，skill=moss50 只是借它 520 秒的超时预算
    job, reason = image_jobs.enqueue(
        None, "moss8-%s" % args.tag, wf, skill="moss50",
        prompt=positive[:200], seed=args.seed, quiet=True,
        out_dir="dist_moss8")
    if job is None:
        raise SystemExit("入队被拒：%s" % (reason or "未知原因"))

    t0 = time.time()
    entry = job.wait()
    elapsed = time.time() - t0
    rels = image_jobs.output_images(entry, job)
    print("完成 %.1f 秒 → %d 个文件" % (elapsed, len(rels)), flush=True)

    saved = []
    for i, rel in enumerate(rels, 1):
        local = os.path.join((COMFYUI_OUTPUT_DIR or "").strip(),
                             rel.replace("/", os.sep))
        if not os.path.isfile(local):
            print("  找不到本地文件：%s" % local)
            continue
        dst = os.path.join(OUT_ROOT, "moss8_%s_%d.png" % (args.tag, i))
        shutil.copyfile(local, dst)
        saved.append(dst)
        print("  →", dst, "%.1f MB" % (os.path.getsize(dst) / 2**20))
    if not saved:
        raise SystemExit("没有拿到图")
    print("总耗时 %.1f 秒" % elapsed)


if __name__ == "__main__":
    main()
