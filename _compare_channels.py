# -*- coding: utf-8 -*-
"""四渠道同种子对比：同一段提示词 + 同一个 seed 各出一张，看风格差异。

为什么不用 `generate_image._generate_image`：它每次随机 seed，
四张图的差异会被随机性盖掉，没法比风格。这里直接拿 skill 的 workflow.json
把占位符换成**固定 seed** 再提交，其它一律照真实链路（同样的正负提示词、
同样的 LoRA 链）。

⚠️ 只提交、**绝不清队列**（机器人可能正在跑）；跑完只删自己这四张。
"""

import io
import json
import os
import sys
import time

sys.path.insert(0, r"D:\AI\My_agent")
os.chdir(r"D:\AI\My_agent")

import requests  # noqa: E402

from app.config import COMFYUI_URL  # noqa: E402
from app.skills import load_skill  # noqa: E402

CHANNELS = ["anima_realskin_reality", "anima_anime2",
            "anima_harem_reality", "anima_realskin"]

SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 20260930   # 固定种子，四张一样
PROMPT = ("1girl, solo, long silver hair, red eyes, pale skin, "
          "visible collarbone, white lace dress with thin straps, "
          "standing, looking at viewer, upper body, soft window light, "
          "detailed skin, masterpiece, best quality, absurdres, "
          "anime illustration")

OUT_DIR = r"D:\AI\ComfyUI\output"

S = requests.Session()
S.trust_env = False      # 本机有 Clash，别让它拦 127.0.0.1


def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    return (int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"))


def build(skill):
    """拿 workflow.json 原文做占位符替换，和 generate_image 里那几行等价。"""
    d = load_skill(skill)
    raw = io.open(os.path.join(d["path"], "workflow.json"), encoding="utf-8").read()
    esc = PROMPT.replace('\\', '\\\\').replace('"', '\\"')
    raw = raw.replace("__MULTI_PROMPTS__", esc)
    raw = raw.replace('"__SEED__"', str(SEED)).replace("__SEED__", str(SEED))
    return json.loads(raw)


def main():
    q = S.get(COMFYUI_URL + "/queue", timeout=30).json()
    print("提交前队列: running=%d pending=%d（不清，只排队）"
          % (len(q.get("queue_running", [])), len(q.get("queue_pending", []))))
    print("固定 seed: %d" % SEED)
    print("提示词: %s\n" % PROMPT)

    jobs = []
    for ch in CHANNELS:
        wf = build(ch)
        r = S.post(COMFYUI_URL + "/prompt", json={"prompt": wf}, timeout=60).json()
        if "prompt_id" not in r:
            print("!! %s 提交失败: %s" % (ch, json.dumps(r, ensure_ascii=False)[:400]))
            continue
        jobs.append((ch, r["prompt_id"]))
        print("已提交 %-24s prompt_id=%s" % (ch, r["prompt_id"]))

    print("\n等出图 ...")
    results = {}
    t0 = time.time()
    while jobs and time.time() - t0 < 600:
        time.sleep(4)
        for ch, pid in list(jobs):
            h = S.get(COMFYUI_URL + "/history/" + pid, timeout=30).json()
            entry = h.get(pid)
            if not entry:
                continue
            imgs = [i for o in (entry.get("outputs") or {}).values()
                    for i in (o.get("images") or [])]
            if not imgs:
                continue
            results[ch] = imgs[0]
            jobs.remove((ch, pid))
            print("  完成 %-24s -> %s" % (ch, imgs[0].get("filename")))
    if jobs:
        print("!! 超时未完成:", [c for c, _ in jobs])

    print("\n" + "=" * 74)
    print("%-24s %-28s %-12s %s" % ("渠道", "文件", "尺寸", "MB"))
    print("-" * 74)
    for ch in CHANNELS:
        im = results.get(ch)
        if not im:
            print("%-24s %s" % (ch, "（没出图）"))
            continue
        p = os.path.join(OUT_DIR, im["filename"])
        if os.path.exists(p):
            w, h = png_size(p)
            print("%-24s %-28s %-12s %.2f"
                  % (ch, im["filename"], "%dx%d" % (w, h),
                     os.path.getsize(p) / 1e6))
        else:
            print("%-24s %-28s %s" % (ch, im["filename"], "文件不在 output/"))
    print("\n（图都留在 output/ 里，没删也没清队列）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
