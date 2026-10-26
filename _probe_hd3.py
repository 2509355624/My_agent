"""量一次 `hd_3_*` 的真实出图：耗时、尺寸、文件大小。

直接打 ComfyUI，不经过机器人（不占 QQ 额度、不发消息）。

    python _probe_hd3.py [渠道名]
"""

import io
import json
import os
import sys
import time
import uuid

import requests

COMFY = "http://127.0.0.1:8188"
skill = sys.argv[1] if len(sys.argv) > 1 else "hd_3_clear"

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

S = requests.Session()
S.trust_env = False          # 本机有系统代理，会劫持 localhost

raw = open("skills/%s/workflow.json" % skill, encoding="utf-8").read()
wf = json.loads(raw.replace(": __SEED__", ': "__SEED__"'))
wf["4"]["inputs"]["text"] = ("@kibro, masterpiece, best quality, 1girl, "
                             "silver hair, blue eyes, white dress, classroom, "
                             "window, afternoon light")
seed = int(time.time()) % 1000000
wf["2"]["inputs"]["seed"] = seed
wf["19"]["inputs"]["seed"] = seed

lat = wf["9"]["inputs"]
scale = wf["18"]["inputs"]["scale_by"]
factor = 4 if "4x" in wf["30"]["inputs"]["model_name"] else 2
print("渠道 %s：画布 %d×%d × latent %g × 超分 %d → 预期 %d×%d"
      % (skill, lat["width"], lat["height"], scale, factor,
         lat["width"] * scale * factor, lat["height"] * scale * factor))

r = S.post(COMFY + "/prompt", json={"prompt": wf,
                                    "client_id": str(uuid.uuid4())}, timeout=20)
if r.status_code != 200:
    print("提交失败 %s：%s" % (r.status_code, r.text[:800]))
    sys.exit(1)
pid = r.json()["prompt_id"]
print("已入队 %s，开始计时…" % pid)

t0 = time.time()
while True:
    time.sleep(3)
    try:
        h = S.get(COMFY + "/history/" + pid, timeout=8).json()
    except Exception:
        continue
    if pid in h:
        break
    if time.time() - t0 > 900:
        print("超过 15 分钟没出图，放弃")
        S.post(COMFY + "/interrupt", timeout=10)
        sys.exit(1)

el = time.time() - t0
e = h[pid]
print("完成，用时 %.1f 秒" % el)
print("状态 %s" % e.get("status", {}).get("status_str"))
for m in e.get("status", {}).get("messages", []):
    if m[0] == "execution_error":
        print("错误：%s" % str(m[1])[:500])

for nid, o in e.get("outputs", {}).items():
    for im in o.get("images", []):
        fn = im["filename"]
        p = os.path.join("D:/AI/ComfyUI/output", fn)
        try:
            from PIL import Image
            size = Image.open(p).size
            mb = os.path.getsize(p) / 1e6
            print("出图 %s  %d×%d  %.1f MB（%.1f MP）"
                  % (fn, size[0], size[1], mb, size[0] * size[1] / 1e6))
        except Exception as exc:
            print("出图 %s（读不到：%s）" % (fn, exc))
