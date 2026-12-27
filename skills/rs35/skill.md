---
kind: 生图
---

# rs35 · MOSS RealSkin（RS-35 渠道，MOSS-Image INT8）

渠道名 `rs35`。底模 `MiaoMiao RealSkin MOSS SFT 1.0 INT8.safetensors`（MOSS-Image INT8 ConvRot），文本编码器 `qwen3.5_9b_w4a8_gptq.safetensors`（CLIPLoader `type=moss_image`），VAE `flux2-vae_small.safetensors`。

- 仅文生图（T2I），不支持垫图 / 图生图。
- 画布 640×960（6GB 降配版），25 步，cfg 2.5，`er_sde` + `simple`，SLG `single_layers=22`（double_layers 空），`ModelSamplingAuraFlow` shift=5.0，分块 VAE 解码（tile 256 / overlap 64）。
- LoRA 走自研 `MOSSLoRAToggle`（前向 patch，不合并 int8 权重，防反量化爆显存）：开启槽 4（ningen_mame 1.35）、21（prompt-skill 0.3）、28（maliker_style 0.2）、34（cineatmo 1.0）、35（detail_tweaker 1.35）、38（PornMaster Slider 2.0）、40（MOSS_Detailer 0.4）；其余槽关闭且 `lora_i=None`。槽 22 的 1.13GB 蒸馏 LoRA 按 6GB 版保持关闭。
- 提示词写法：MOSS 走自然语言英文描述（主体外观、动作姿态、服装、场景、构图镜头、光影氛围写具体成句），比纯 SD tag 堆砌更合适；不要自己乱改负面词，负面词已在节点 51 固定。
- 首次加载文本编码器+底模较重（合计约 12.4GB 权重（CLIP 6.84 GiB + 底模 5.04 GiB）），单张耗时明显高于 anima 系列，不要在没出图时连续重复提交。
