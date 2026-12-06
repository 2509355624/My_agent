"""跑一张 Layout JSON（官方 Experimental 接口）的图。

Layout JSON 由 `apply_prompt_placeholders` 塞进 workflow 的 `__MULTI_PROMPTS__`，
模型按 `items[].bbox` 把人物/文字画进框里 —— 这是 moss 4 步文字准的唯一正道。

    python tools/run_moss_layout.py --layout tools/layouts/hanabi_cos.json
    python tools/run_moss_layout.py --layout ... --seed 123 --prefix MOSS-Image/xxx

⚠️ bbox 越界 = 静默失败（4 步档吐噪点、status 仍 success），提交前必做区间校验。
⚠️ 耗时只认 ComfyUI 日志 `Prompt executed in` 或 /history 首末消息差；
   客户端 wall clock 会把队列里别人的任务算进来。
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, ".")
from app.skills import load_workflow  # noqa: E402
from app.tools.normal.generate_image import apply_prompt_placeholders  # noqa: E402

BASE = "http://127.0.0.1:8188"
_OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(url, timeout=20):
    with _OP.open(urllib.request.Request(url, headers={"User-Agent": "moss"}), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def post(path, obj, timeout=60):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(obj).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with _OP.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check_bbox(layout, width, height):
    """abs_centralized：原点在画布中心，格式 yxyx。越界不会报错，只会出噪点。"""
    hx, hy = width // 2, height // 2
    bad = []
    for i, it in enumerate(layout.get("items", [])):
        y1, x1, y2, x2 = it["bbox"]
        if not (-hy <= y1 < y2 <= hy) or not (-hx <= x1 < x2 <= hx):
            bad.append((i, it.get("label"), it["bbox"]))
    for i, lab, bb in bad:
        print("  !! bbox 越界 #%d %s %s（合法 x∈[-%d,%d] y∈[-%d,%d]）" % (i, lab, bb, hx, hx, hy, hy))
    return not bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--layout", required=True)
    ap.add_argument("--skill", default="moss")
    ap.add_argument("--adapter", default="rapid-moss-4step")
    ap.add_argument("--steps", type=int, default=4)
    ap.add_argument("--lora-strength", type=float, default=1.0)
    ap.add_argument("--width", type=int, default=1088)
    ap.add_argument("--height", type=int, default=1920)
    ap.add_argument("--seed", type=int, default=20261023)
    ap.add_argument("--prefix", default="MOSS-Image/layout")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()

    with open(args.layout, encoding="utf-8") as f:
        layout = json.load(f)

    if not check_bbox(layout, args.width, args.height):
        print("坐标校验失败，已中止（越界会静默出噪点）")
        return 1
    print("坐标校验: 全部在界内 (%dx%d)" % (args.width, args.height), flush=True)

    wf = load_workflow("skills/%s/workflow.json" % args.skill)
    for node in wf.values():
        ct = node["class_type"]
        if ct == "RapidMOSSAdapter":
            node["inputs"]["adapter"] = args.adapter
            node["inputs"]["steps"] = args.steps
            node["inputs"]["lora_strength"] = args.lora_strength
        elif ct == "EmptyFlux2LatentImage":
            node["inputs"]["width"] = args.width
            node["inputs"]["height"] = args.height
            node["inputs"]["batch_size"] = 1
        elif ct == "SaveImage":
            node["inputs"]["filename_prefix"] = args.prefix

    wf = apply_prompt_placeholders(json.dumps(wf, ensure_ascii=False),
                                   json.dumps(layout, ensure_ascii=False), args.seed)
    if isinstance(wf, str):
        wf = json.loads(wf)

    t0 = time.time()
    try:
        r = post("/prompt", {"prompt": wf, "client_id": "moss-layout"})
    except urllib.error.HTTPError as e:
        print("提交失败 HTTP %s\n%s" % (e.code, e.read().decode("utf-8", "replace")[:1500]))
        return 1
    if "prompt_id" not in r:
        print("提交返回异常：", json.dumps(r, ensure_ascii=False)[:1500])
        return 1
    pid = r["prompt_id"]
    print("prompt_id %s | %d 步 | seed %d" % (pid, args.steps, args.seed), flush=True)

    while time.time() - t0 < args.timeout:
        time.sleep(3)
        try:
            h = get(BASE + "/history/" + pid)
        except Exception:
            continue
        if pid not in h:
            continue
        entry = h[pid]
        st = entry.get("status", {})
        msgs = st.get("messages", [])
        exec_s = ""
        if len(msgs) >= 2 and "timestamp" in msgs[0][1] and "timestamp" in msgs[-1][1]:
            exec_s = " | ComfyUI 内部 %.2f 秒" % ((msgs[-1][1]["timestamp"] - msgs[0][1]["timestamp"]) / 1000.0)
        print("完成 客户端 %.1f 秒%s status=%s" % (time.time() - t0, exec_s, st.get("status_str")), flush=True)
        for node in (entry.get("outputs") or {}).values():
            for im in node.get("images", []):
                print("图片:", im.get("subfolder"), im.get("filename"), flush=True)
        if st.get("status_str") != "success":
            for m in msgs[-3:]:
                print("  ", str(m)[:600])
        return 0
    print("超时 %ds" % args.timeout)
    return 2


if __name__ == "__main__":
    sys.exit(main())
