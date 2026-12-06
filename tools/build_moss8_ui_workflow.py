#!/usr/bin/env python3
"""生成 moss 8 步适配器链路 + SLG22 + 3 个 LoRA 挂载点的 ComfyUI UI 工作流。"""
import json

FK_PROMPT = open(r"D:\AI\agent_my_test\web\实测_moss8\fkey_prompt.txt", encoding="utf-8").read().strip()
LORA_DIR_DEFAULT = "realskin_r32_comfy.safetensors"

nodes = []
links = []
next_link = [1]

def add(nid, ntype, pos, widgets, inputs=(), outputs=(), size=None, title=""):
    nodes.append({
        "id": nid, "type": ntype, "pos": list(pos),
        "size": size or [220, 60], "flags": {}, "order": 0, "mode": 0,
        "inputs": [{"name": n, "type": t, "link": None} for n, t in inputs],
        "outputs": [{"name": n, "type": t, "links": []} for n, t in outputs],
        "title": title, "properties": {"Node name for S&R": ntype},
        "widgets_values": widgets,
    })

def connect(from_id, from_slot, to_id, to_slot):
    lid = next_link[0]; next_link[0] += 1
    links.append([lid, from_id, from_slot, to_id, to_slot, "MODEL" if False else ""])
    # 修正 type：从节点输出声明里拿
    fn = next(n for n in nodes if n["id"] == from_id)
    ltype = fn["outputs"][from_slot]["type"]
    links[-1][5] = ltype
    fn["outputs"][from_slot]["links"].append(lid)
    tn = next(n for n in nodes if n["id"] == to_id)
    tn["inputs"][to_slot]["link"] = lid

# ── 加载器 ──
add(1, "MOSSImageUNETLoader", [40, 200],
    ["moss_image_sft_int8_convrot.safetensors", "default"], size=[300, 80],
    outputs=[("MODEL", "MODEL")])
add(2, "MOSSImageCLIPLoader", [40, 420],
    ["qwen3.5_9b_int8_convrot.safetensors", "default"], size=[300, 80],
    outputs=[("CLIP", "CLIP")])
add(3, "VAELoader", [40, 620], ["flux2-vae.safetensors"], size=[260, 60],
    outputs=[("VAE", "VAE")])

# ── LoRA 链（3 个挂载点，默认强度 0 = 不挂，测哪个就把哪个强度调起来）──
lora_names = [LORA_DIR_DEFAULT, "chenbin_style_v2_blush_1500step_rank32.safetensors",
              "maliker_moss_base_style_v3_e40.safetensors"]
for i, name in enumerate(lora_names):
    add(41 + i, "LoraLoaderModelOnly", [400, 200 + i * 130],
        [name, 0], size=[300, 60],
        inputs=[("model", "MODEL")], outputs=[("MODEL", "MODEL")])
connect(1, 0, 41, 0); connect(41, 0, 42, 0); connect(42, 0, 43, 0)

# ── 适配器（8 步）──
add(40, "RapidMOSSAdapter", [760, 200],
    ["lodestones-8step", 8, 1.0], size=[300, 90],
    inputs=[("model", "MODEL")],
    outputs=[("MODEL", "MODEL"), ("SAMPLER", "SAMPLER"), ("SIGMAS", "SIGMAS")])
connect(43, 0, 40, 0)

# ── SLG 22（画质件：高密度文字/漫画必开）──
add(46, "SkipLayerGuidanceDiTSimple", [1120, 200],
    ["", "22", 0, 1], size=[280, 90],
    inputs=[("model", "MODEL")], outputs=[("MODEL", "MODEL")])
connect(40, 0, 46, 0)

# ── 提示词 ──
add(4, "CLIPTextEncode", [400, 700],
    [FK_PROMPT], size=[520, 420],
    inputs=[("clip", "CLIP")], outputs=[("CONDITIONING", "CONDITIONING")])
connect(2, 0, 4, 0)

# ── 引导/噪声/采样 ──
add(50, "BasicGuider", [1460, 200], [], size=[220, 60],
    inputs=[("model", "MODEL"), ("conditioning", "CONDITIONING")],
    outputs=[("GUIDER", "GUIDER")])
connect(46, 0, 50, 0); connect(4, 0, 50, 1)

add(60, "RandomNoise", [1120, 460], [20261025], size=[220, 60],
    outputs=[("NOISE", "NOISE")])

add(6, "EmptyFlux2LatentImage", [1120, 620], [1024, 1536, 1], size=[260, 90],
    outputs=[("LATENT", "LATENT")])

add(70, "SamplerCustomAdvanced", [1740, 200], [], size=[240, 100],
    inputs=[("noise", "NOISE"), ("guider", "GUIDER"), ("sampler", "SAMPLER"),
            ("sigmas", "SIGMAS"), ("latent_image", "LATENT")],
    outputs=[("LATENT", "LATENT"), ("OUTPUT", "OUTPUT")])
connect(60, 0, 70, 0); connect(50, 0, 70, 1); connect(40, 1, 70, 2)
connect(40, 2, 70, 3); connect(6, 0, 70, 4)

# ── 解码/保存 ──
add(80, "VAEDecode", [2040, 200], [], size=[220, 60],
    inputs=[("samples", "LATENT"), ("vae", "VAE")], outputs=[("IMAGE", "IMAGE")])
connect(70, 0, 80, 0); connect(3, 0, 80, 1)

add(90, "SaveImage", [2320, 200], ["MOSS-Image/moss8_ui"], size=[300, 90],
    inputs=[("images", "IMAGE")])
connect(80, 0, 90, 0)

for i, n in enumerate(nodes):
    n["order"] = i

wf = {
    "last_node_id": max(n["id"] for n in nodes),
    "last_link_id": next_link[0] - 1,
    "nodes": nodes, "links": links, "groups": [], "config": {}, "extra": {},
    "version": 0.4,
}
out = r"D:\AI\ComfyUI_v037\user\default\workflows\moss8_adapter_8step.json"
json.dump(wf, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ── 自校验 ──
w2 = json.load(open(out, encoding="utf-8"))
ids = {n["id"] for n in w2["nodes"]}
for l in w2["links"]:
    assert l[1] in ids and l[3] in ids, "link 指向不存在的节点: %s" % l
print("OK ->", out)
print("节点 %d 个 / 连线 %d 条" % (len(w2["nodes"]), len(w2["links"])))
print("链路: UNET(1) → LoRA×3(41-43) → RapidMOSSAdapter lodestones-8step/8步(40) → SLG22(46) → BasicGuider(50) → SamplerCustomAdvanced(70) → VAEDecode(80) → SaveImage(90)")
