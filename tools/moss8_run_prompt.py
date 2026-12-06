#!/usr/bin/env python3
"""一次性直提脚本：moss8 适配器工作流 + 用户指定提示词，跑完下载结果图。"""
import json, sys, time, urllib.request, urllib.parse, os, argparse

ap = argparse.ArgumentParser()
ap.add_argument("--slg", default="")          # single_layers 值，空=不加 SLG
ap.add_argument("--lora", action="append", default=[])  # \"文件名.safetensors:强度\"，可多次，链式挂在 adapter 前
ap.add_argument("--out", default=r"D:\AI\agent_my_test\web\实测_moss8\R3_fkey_8step.png")
ap.add_argument("--prefix", default="M8_FKEY")
args = ap.parse_args()

BASE = "http://127.0.0.1:8188"
WF = r"D:\AI\agent_my_test\skills\moss8\workflow.json"
PROMPT_FILE = r"D:\AI\agent_my_test\web\实测_moss8\fkey_prompt.txt"
OUT = args.out
SEED = 20261025
W, H = 1024, 1536

prompt = open(PROMPT_FILE, encoding="utf-8").read()
raw = open(WF, encoding="utf-8").read().replace("__SEED__", str(SEED))
w = json.loads(raw)
w["30"]["inputs"]["width"] = W
w["30"]["inputs"]["height"] = H
w["20"]["inputs"]["text"] = prompt          # 整体替换（与漫画页工具同规则）
# LoRA 链：LoraLoaderModelOnly 链式挂在 RapidMOSSAdapter(40) 之前的裸底模上（群友语义：只挂 model）
prev = "10"
for i, spec in enumerate(args.lora):
    name, _, s = spec.rpartition(":")
    nid = str(41 + i)
    w[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
        "model": [prev, 0], "lora_name": name, "strength_model": float(s) if s else 1.0}}
    print("LoRA %d: %s @ %s" % (i + 1, name, s or "1.0"), flush=True)
    prev = nid
if args.lora:
    w["40"]["inputs"]["model"] = [prev, 0]
if args.slg:
    # 在 RapidMOSSAdapter(40) 与 BasicGuider(50) 之间插跳层引导
    w["46"] = {"class_type": "SkipLayerGuidanceDiTSimple", "inputs": {
        "model": ["40", 0], "double_layers": "", "single_layers": args.slg,
        "start_percent": 0, "end_percent": 1}}
    w["50"]["inputs"]["model"] = ["46", 0]
    print("SLG on: single_layers =", args.slg, flush=True)
w["90"]["inputs"]["filename_prefix"] = args.prefix
json.dump(w, open(r"D:\AI\agent_my_test\web\实测_moss8\api_fkey.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)

req = urllib.request.Request(BASE + "/prompt",
    data=json.dumps({"prompt": w}).encode("utf-8"),
    headers={"Content-Type": "application/json"})
pid = json.load(urllib.request.urlopen(req))["prompt_id"]
print("submitted:", pid, flush=True)

t0 = time.time()
while time.time() - t0 < 900:
    time.sleep(3)
    try:
        h = json.load(urllib.request.urlopen(BASE + "/history/" + pid))
    except Exception:
        continue
    if pid in h:
        e = h[pid]
        st = e.get("status", {})
        if st.get("status_str") == "error":
            for m in st.get("messages", []):
                print("ERROR:", m)
            sys.exit(1)
        imgs = []
        for nid, out in e.get("outputs", {}).items():
            for img in out.get("images", []):
                imgs.append(img)
        if imgs:
            img = imgs[0]
            url = "%s/view?filename=%s&subfolder=%s&type=%s" % (
                BASE, urllib.parse.quote(img["filename"]),
                urllib.parse.quote(img.get("subfolder", "")), img.get("type", "output"))
            data = urllib.request.urlopen(url).read()
            open(OUT, "wb").write(data)
            print("saved:", OUT, len(data), "bytes | wall %.1fs" % (time.time() - t0), flush=True)
            sys.exit(0)
print("timeout", file=sys.stderr)
sys.exit(2)
