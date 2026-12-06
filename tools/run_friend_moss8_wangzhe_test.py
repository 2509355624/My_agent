import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import image_jobs
from app.config import COMFYUI_OUTPUT_DIR

UI_WORKFLOW = r"D:\AI\ComfyUI_v037\user\default\workflows\moss8.json"
LORA = "wangzhe_moss.safetensors"
OUT = r"D:\AI\agent_my_test\web\实测_moss8\friend_moss8_wangzhe_square.png"
SEED = 202610271832
WIDTH = HEIGHT = 1024
PROMPT = (
    "wangzhe, cute polished 2D anime illustration, full-color manga-style character art, "
    "one adorable adult woman with short dark brown bob hair and large amber eyes, "
    "wearing a cream cardigan over a sky-blue dress, sitting beside a sunny cafe window, "
    "a small cup and an open sketchbook on a wooden table, three-quarter view, "
    "soft cel shading, clean lineart, warm morning light, expressive gentle smile, "
    "no text, no letters, no dialogue, no speech bubble, no caption, no watermark, no logo"
)


def load_api_workflow():
    with open(UI_WORKFLOW, encoding="utf-8") as handle:
        ui = json.load(handle)
    nodes = {node["id"]: node for node in ui["nodes"]}
    links = {link[0]: link for link in ui["links"]}
    workflow = {}
    for node_id, node in nodes.items():
        node_type = node.get("type")
        if node_type in {"PrimitiveStringMultiline", "PrimitiveInt", "PrimitiveFloat", "CR Seed"}:
            continue
        if node.get("mode", 0) == 2:
            continue
        inputs = {}
        for item in node.get("inputs", []):
            name = item.get("name")
            link_id = item.get("link")
            if link_id is not None and link_id in links:
                link = links[link_id]
                inputs[name] = [str(link[1]), link[2]]
        widgets = node.get("widgets_values", [])
        if node_id == 1:
            inputs.update({"unet_name": widgets[0], "weight_dtype": widgets[1]})
        elif node_id == 31:
            inputs.update({"clip_name": widgets[0], "type": widgets[1], "device": widgets[2]})
        elif node_id == 32:
            inputs["vae_name"] = widgets[0]
        elif node_id == 48:
            inputs.update({"lora_name": LORA, "strength_model": 1.0, "strength_clip": 1.0})
        elif node_id == 4:
            inputs["text"] = PROMPT
        elif node_id == 5:
            inputs["text"] = "worst quality, blurry, malformed, extra limbs, bad hands, text, letters, watermark"
        elif node_id == 6:
            inputs.update({"width": WIDTH, "height": HEIGHT, "batch_size": 1})
        elif node_id == 16:
            inputs.update({"seed": SEED, "steps": 8, "cfg": 1.0,
                           "sampler_name": "euler", "scheduler": "sgm_uniform", "denoise": 1.0})
        elif node_id == 18:
            inputs["filename_prefix"] = "MOSS-Image/friend_moss8_wangzhe_square"
        elif node_id == 90:
            inputs["filename_prefix"] = "MOSS-Image/friend_moss8_wangzhe_square"
        class_type = node_type
        if node_id == 31:
            class_type = "MOSSImageCLIPLoader"
            inputs.pop("type", None)
        if node_id == 13:
            inputs.update({"double_layers": "", "single_layers": "22",
                           "start_percent": 0.0, "end_percent": 1.0})
        if node_id == 15:
            inputs.update({"shift": 5.0, "sampling": "flow"})
        workflow[str(node_id)] = {"class_type": class_type, "inputs": inputs}
    return workflow


def main():
    workflow = load_api_workflow()
    print("submit: friend moss8 + %s @ 1.0 | 1024x1024 | 8 steps" % LORA, flush=True)
    job, reason = image_jobs.enqueue(
        None,
        "friend-moss8-wangzhe-square",
        workflow,
        skill="moss50",
        prompt=PROMPT,
        seed=SEED,
        quiet=True,
        out_dir="friend_moss8_wangzhe_square",
    )
    if job is None:
        raise SystemExit(reason or "enqueue failed")
    started = time.time()
    entry = job.wait()
    print("finished: %.1fs" % (time.time() - started), flush=True)
    rels = image_jobs.output_images(entry, job)
    if not rels:
        raise SystemExit("no output image")
    source = os.path.join((COMFYUI_OUTPUT_DIR or "").strip(), rels[0].replace("/", os.sep))
    if not os.path.isfile(source):
        raise SystemExit("output missing: " + source)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    shutil.copyfile(source, OUT)
    print("saved:", OUT, os.path.getsize(OUT), flush=True)


if __name__ == "__main__":
    main()
