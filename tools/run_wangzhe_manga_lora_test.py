import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import image_jobs
from app.config import COMFYUI_OUTPUT_DIR

WORKFLOW = r"D:\AI\agent_my_test\skills\moss8\workflow.json"
PROMPT = r"D:\AI\agent_my_test\web\实测_moss8\wangzhe_color_manga_prompt.txt"
LORA = "wangzhe_moss.safetensors"
OUT = r"D:\AI\agent_my_test\web\实测_moss8\wangzhe_color_manga_lora.png"


def main():
    with open(WORKFLOW, encoding="utf-8") as handle:
        workflow = json.loads(handle.read().replace("__SEED__", "1326859416"))
    with open(PROMPT, encoding="utf-8") as handle:
        prompt = handle.read().strip()

    workflow["20"]["inputs"]["text"] = prompt
    workflow["60"]["inputs"]["noise_seed"] = 1326859416
    workflow["90"]["inputs"]["filename_prefix"] = "MOSS-Image/wangzhe_color_manga_lora"
    workflow["41"] = {
        "class_type": "LoraLoaderModelOnly",
        "inputs": {
            "model": ["10", 0],
            "lora_name": LORA,
            "strength_model": 1.0,
        },
    }
    workflow["40"]["inputs"]["model"] = ["41", 0]

    print("submit: moss8 + %s @ 1.0" % LORA, flush=True)
    job, reason = image_jobs.enqueue(
        None,
        "wangzhe-color-manga-lora",
        workflow,
        skill="moss50",
        prompt=prompt,
        seed=1326859416,
        quiet=True,
        out_dir="wangzhe_color_manga_lora",
    )
    if job is None:
        raise SystemExit(reason or "enqueue failed")
    started = time.time()
    entry = job.wait()
    print("finished: %.1fs" % (time.time() - started), flush=True)
    rels = image_jobs.output_images(entry, job)
    if not rels:
        raise SystemExit("no output image")
    src_root = (COMFYUI_OUTPUT_DIR or "").strip()
    source = os.path.join(src_root, rels[0].replace("/", os.sep))
    if not os.path.isfile(source):
        raise SystemExit("output missing: " + source)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    shutil.copyfile(source, OUT)
    print("saved:", OUT, os.path.getsize(OUT), flush=True)


if __name__ == "__main__":
    main()
