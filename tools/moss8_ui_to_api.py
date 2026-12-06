#!/usr/bin/env python
"""把群友的 UI 工作流 moss8.json 转成 ComfyUI API 格式，产出「8 步开 / 关」两个变体。

UI 里 8 步开关的实现方式：
  - 节点 48 LoraLoader（MOSS-turbo-lora_latest.safetensors，保存时 bypass）
      开 = 挂上 LoRA；关 = 整节点跳过（model/clip 直通上游）
  - KSampler(16) 的 steps/cfg 接原语节点：23/25 = 关（50 步 / cfg 3），
      24/26 = 开（8 步 / cfg 1）；API 格式里内联字面值
  - 节点 47 rgthree Power Lora Loader：10 个 LoRA 全 on=false = 直通，
      API 里直接 bypass（UNET / CLIPLoader 直连下游）
  - 节点 54 CR Seed：API 里内联其 seed 值
  - 节点 40/41/42（LoRA 触发词 + 主体 JSON 提示词 + 拼接）：内联成最终正向文本

用法：
  python tools/moss8_ui_to_api.py --off --out web/实测_moss8/api_off.json
  python tools/moss8_ui_to_api.py --on  --out web/实测_moss8/api_on.json
  # --on 默认替换成我们实测过的 MOSS_Image_SFT_8_steps_dmd_v0.1.safetensors，
  # 可用 --lora 换成 loras 目录里任一见得到的文件（如 lodestones-8-steps-dmd2-lora.safetensors）
"""
import argparse
import json

UI_WORKFLOW = r"D:\AI\ComfyUI_v037\user\default\workflows\moss8.json"


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--on", action="store_true", help="8 步开：挂 LoRA + steps 8 / cfg 1")
    g.add_argument("--off", action="store_true", help="8 步关：无 LoRA + steps 50 / cfg 3")
    ap.add_argument("--lora", default="MOSS_Image_SFT_8_steps_dmd_v0.1.safetensors",
                    help="ON 变体使用的 LoRA 文件名（默认 = 我们适配器实测过的那份）")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    w = json.load(open(UI_WORKFLOW, encoding="utf-8"))
    nodes = {n["id"]: n for n in w["nodes"]}

    def wv(nid, idx=0):
        return nodes[nid]["widgets_values"][idx]

    positive = wv(40) + ", " + wv(41)  # LoRA 触发词 + 主体（JSON layout）
    negative = wv(5)
    seed = wv(54)
    steps, cfg = (8, 1) if args.on else (50, 3)

    out = {}
    # 群友用标准 UNETLoader（他们机器的 moss-image 插件给标准 loader 注册了
    # moss 模型类型）；我们这台标准 loader 报 "Could not detect model type"，
    # 换成跑通过的同职能节点 MOSSImageUNETLoader。
    out["1"] = {"class_type": "MOSSImageUNETLoader", "inputs": {
        "unet_name": wv(1, 0), "weight_dtype": wv(1, 1)}}
    # 群友机器上的 moss-image 插件给标准 CLIPLoader 注册了 type='moss_image'，
    # 我们这台没注册（提交报 value_not_in_list）。换成跑通过的同职能节点
    # MOSSImageCLIPLoader（skills/moss8/workflow.json 就在用它）。
    out["31"] = {"class_type": "MOSSImageCLIPLoader", "inputs": {
        "clip_name": wv(31, 0), "device": wv(31, 2)}}
    out["32"] = {"class_type": "VAELoader", "inputs": {"vae_name": wv(32, 0)}}
    out["6"] = {"class_type": "EmptyFlux2LatentImage", "inputs": {
        "width": wv(6, 0), "height": wv(6, 1), "batch_size": wv(6, 2)}}

    if args.on:
        out["48"] = {"class_type": "LoraLoader", "inputs": {
            "model": ["1", 0], "clip": ["31", 0],
            "lora_name": args.lora, "strength_model": 1, "strength_clip": 1}}
        model_src, clip_src = ["48", 0], ["48", 1]  # slot 0=MODEL, slot 1=CLIP
    else:
        model_src, clip_src = ["1", 0], ["31", 0]

    out["13"] = {"class_type": "SkipLayerGuidanceDiTSimple", "inputs": {
        "model": model_src, "double_layers": wv(13, 0), "single_layers": wv(13, 1),
        "start_percent": wv(13, 2), "end_percent": wv(13, 3)}}
    # 群友用 ModelSamplingAuraFlow(shift 5, flow)——在我们机器上「关」态跑出
    # 纯噪声；跑通过的 moss50 骨架用的是 ModelSamplingSD3(shift 5.0)。
    # moss 的 DiT 走 SD3 系 shift 曲线，AuraFlow 是另一套 sigma 调度。先单变量
    # 对齐这一点，其余（SLG end=1、画布 1024×1536、负向大池）保持群友原样。
    out["15"] = {"class_type": "ModelSamplingSD3", "inputs": {
        "model": ["13", 0], "shift": wv(15, 0)}}
    out["4"] = {"class_type": "CLIPTextEncode", "inputs": {
        "text": positive, "clip": clip_src}}
    out["5"] = {"class_type": "CLIPTextEncode", "inputs": {
        "text": negative, "clip": clip_src}}
    out["16"] = {"class_type": "KSampler", "inputs": {
        "model": ["15", 0], "positive": ["4", 0], "negative": ["5", 0],
        "latent_image": ["6", 0], "seed": seed, "steps": steps, "cfg": cfg,
        "sampler_name": "euler", "scheduler": "sgm_uniform", "denoise": 1}}
    out["17"] = {"class_type": "VAEDecode", "inputs": {
        "samples": ["16", 0], "vae": ["32", 0]}}
    out["18"] = {"class_type": "SaveImage", "inputs": {
        "images": ["17", 0], "filename_prefix": "MOSS-Image/SFT_8step_toggle"}}

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("%s -> %s | steps=%d cfg=%g seed=%d lora=%s" % (
        "ON " if args.on else "OFF", args.out, steps, cfg, seed,
        args.lora if args.on else "(无)"))


if __name__ == "__main__":
    main()
