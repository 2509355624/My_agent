"""量一次「把 latent 放大倍率改成 N 倍」到底跑不跑得动。

⚠️ **别在本机试 4×**：2026-10-26 实测 `hd_3_clear` 的 `scale_by=4`（latent
512×768 = 39 万 token）跑了 **24 分 47 秒都没出图**，两次 `POST /interrupt`
都返回 200 但任务不停，最后只能 `taskkill` 强杀 ComfyUI。要更大的图请走
**像素域超分**（见 `_make_hd4_channel.py`），不要动这个数。

顺带记一个坑：GPU 被占满时 `/system_stats` 会阻塞到 HTTP 超时（它要读
`torch.cuda.mem_get_info`），**不能用它判断 ComfyUI 死活**——`/interrupt`
或 `/queue` 能秒回就说明服务是活的。

不经过机器人，直接拿 `skills/hd_3_clear/workflow.json` 改节点 18 的
`scale_by` 丢给 ComfyUI，边跑边记时间和显存峰值。

    python _probe_upscale.py 2      # 2 倍
    python _probe_upscale.py 4      # 4 倍（本机跑不动，见上）
"""

import io
import json
import sys
import time
import uuid

import requests

COMFY = "http://127.0.0.1:8188"
SKILL = "hd_3_clear"
WF = "skills/%s/workflow.json" % SKILL

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

scale = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0

# 本机有系统代理，requests 会把它捡起来 → localhost 变 502
S = requests.Session()
S.trust_env = False

raw = open(WF, encoding="utf-8").read()
wf = json.loads(raw.replace(": __SEED__", ': "__SEED__"'))

base = wf["9"]["inputs"]
w0, h0 = base["width"], base["height"]
wf["18"]["inputs"]["scale_by"] = scale
wf["2"]["inputs"]["seed"] = int(time.time()) % 1000000
wf["19"]["inputs"]["seed"] = wf["2"]["inputs"]["seed"]

lat_w, lat_h = w0 // 8, h0 // 8
out_w = round(lat_w * scale) * 8
out_h = round(lat_h * scale) * 8
print("基础画布 %d×%d → latent %d×%d → scale_by=%g → 输出 %d×%d（%.1f MP）"
      % (w0, h0, lat_w, lat_h, scale, out_w, out_h, out_w * out_h / 1e6))
print("latent token 数：%d" % (round(lat_w * scale) * round(lat_h * scale)))

pid = str(uuid.uuid4())
r = S.post(COMFY + "/prompt", json={"prompt": wf, "client_id": pid}, timeout=15)
if r.status_code != 200:
    print("提交失败 %s：%s" % (r.status_code, r.text[:600]))
    sys.exit(1)
prompt_id = r.json()["prompt_id"]
print("已入队 %s，开始计时…" % prompt_id)

t0 = time.time()
peak_vram = 0.0
peak_ram = 0.0
last = 0
while True:
    time.sleep(3)
    el = time.time() - t0
    try:
        st = S.get(COMFY + "/system_stats", timeout=5).json()
        dev = st["devices"][0]
        used = (dev["vram_total"] - dev["vram_free"]) / 1073741824
        ram = (st["system"]["ram_total"] - st["system"]["ram_free"]) / 1073741824
        peak_vram = max(peak_vram, used)
        peak_ram = max(peak_ram, ram)
    except Exception:
        pass
    try:
        h = S.get(COMFY + "/history/" + prompt_id, timeout=5).json()
    except Exception:
        h = {}
    if prompt_id in h:
        el = time.time() - t0
        entry = h[prompt_id]
        status = entry.get("status", {})
        print("\n完成，用时 %.1f 秒" % el)
        print("状态：%s" % status.get("status_str"))
        for m in status.get("messages", []):
            if m[0] == "execution_error":
                print("错误：%s" % str(m[1])[:400])
        outs = entry.get("outputs", {})
        for nid, o in outs.items():
            for im in o.get("images", []):
                print("出图：%s" % im.get("filename"))
        print("峰值显存 %.2f GB / 6.0，峰值系统内存 %.2f GB / 31.9"
              % (peak_vram, peak_ram))
        break
    if int(el) // 15 > last:
        last = int(el) // 15
        print("  %3ds  显存 %.2f GB  内存 %.2f GB" % (el, peak_vram, peak_ram))
    if el > 1800:
        print("\n超过 30 分钟还没出，放弃。显存峰值 %.2f GB" % peak_vram)
        S.post(COMFY + "/interrupt", timeout=5)
        break
