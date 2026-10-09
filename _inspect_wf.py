# -*- coding: utf-8 -*-
"""一次性：把几个 UI 工作流的拓扑压成短摘要，方便肉眼对比。"""
import io, json, os, sys
sys.path.insert(0, r"D:\AI\My_agent")
from _sync_comfy_workflow import ui_to_api

D = r"D:\AI\ComfyUI\user\default\workflows"
FILES = ["anime2.json",
         "reality和realskin双采样.json",
         "harem和realskin双采样.json",
         "单realskin双采样.json"]

SHOW = ("unet_name", "vae_name", "clip_name", "lora_name", "ckpt_name",
        "strength_model", "strength_clip", "type", "device",
        "width", "height", "batch_size", "scale_by", "upscale_method",
        "seed", "steps", "cfg", "sampler_name", "scheduler", "denoise",
        "filename_prefix")

for fn in FILES:
    p = os.path.join(D, fn)
    print("=" * 78)
    print("### %s   (%d bytes)" % (fn, os.path.getsize(p)))
    api = ui_to_api(json.load(io.open(p, encoding="utf-8")))
    for nid in sorted(api, key=lambda x: int(x)):
        nd = api[nid]
        inp = nd["inputs"]
        bits = []
        for k in SHOW:
            if k in inp:
                v = inp[k]
                if isinstance(v, str) and len(v) > 70:
                    v = v[:70] + "...(%d)" % len(inp[k])
                bits.append("%s=%r" % (k, v))
        # 连线
        for k, v in inp.items():
            if isinstance(v, list):
                bits.append("%s<-[%s:%s]" % (k, v[0], v[1]))
        print("  [%s] %s" % (nid, nd["class_type"]))
        for b in bits:
            print("        ", b)
    # 提示词全文长度
    for nid, nd in api.items():
        if nd["class_type"] == "CLIPTextEncode":
            t = nd["inputs"].get("text", "")
            print("  -- 节点%s 提示词 %d 字，开头: %r" % (nid, len(t), t[:90]))
    print()
