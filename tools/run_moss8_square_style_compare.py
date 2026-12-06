import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import image_jobs
from app.config import COMFYUI_OUTPUT_DIR

WORKFLOW = r"D:\AI\agent_my_test\skills\moss8\workflow.json"
OUT_DIR = r"D:\AI\agent_my_test\web\实测_moss8\style_compare_no_slg"
SEED = 202610271813
WIDTH = HEIGHT = 1024

BASE = (
    "one cute adult woman, short dark brown bob haircut, large expressive amber eyes, "
    "wearing a cream cardigan over a sky-blue dress, sitting beside a sunny cafe window, "
    "a small cup and an open sketchbook on the wooden table, three-quarter view, "
    "warm morning light, clean composition, single character, no text, no letters, "
    "no speech bubble, no caption, no watermark, no logo, adult character, "
)

STYLES = [
    (
        "01_clear_cel",
        "cute polished 2D anime illustration, clear cel shading, clean thin lineart, "
        "soft pastel palette, bright eyes, gentle kawaii mood, refined commercial anime key visual",
    ),
    (
        "02_watercolor",
        "soft watercolor storybook illustration, delicate colored pencil outlines, "
        "transparent washes, paper texture, muted pastel colors, hand-painted children's picture book mood",
    ),
    (
        "03_retro_90s",
        "1990s retro anime screencap, hand-painted cel animation, warm film colors, "
        "slightly grainy analog texture, expressive classic anime eyes, vintage OVA atmosphere",
    ),
    (
        "04_chibi",
        "cute super-deformed chibi anime illustration, three-head-tall adult character, "
        "rounded shapes, oversized expressive eyes, bold clean outlines, playful pastel colors",
    ),
]


def load_workflow():
    with open(WORKFLOW, encoding="utf-8") as handle:
        return json.loads(handle.read().replace("__SEED__", str(SEED)))


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for name, style in STYLES:
        workflow = load_workflow()
        workflow["20"]["inputs"]["text"] = BASE + style
        workflow["30"]["inputs"]["width"] = WIDTH
        workflow["30"]["inputs"]["height"] = HEIGHT
        workflow["60"]["inputs"]["noise_seed"] = SEED
        workflow.pop("46", None)
        workflow["50"]["inputs"]["model"] = ["40", 0]
        workflow["90"]["inputs"]["filename_prefix"] = "MOSS-Image/style_compare_no_slg/" + name
        print("submit:", name, "| no SLG | 1024x1024", flush=True)
        job, reason = image_jobs.enqueue(
            None,
            "style-compare-" + name,
            workflow,
            skill="moss50",
            prompt=BASE + style,
            seed=SEED,
            quiet=True,
            out_dir="style_compare_no_slg/" + name,
        )
        if job is None:
            raise SystemExit(reason or "enqueue failed: " + name)
        started = time.time()
        entry = job.wait()
        elapsed = time.time() - started
        rels = image_jobs.output_images(entry, job)
        if not rels:
            raise SystemExit("no output image: " + name)
        source = os.path.join((COMFYUI_OUTPUT_DIR or "").strip(), rels[0].replace("/", os.sep))
        if not os.path.isfile(source):
            raise SystemExit("output missing: " + source)
        target = os.path.join(OUT_DIR, name + ".png")
        shutil.copyfile(source, target)
        print("saved:", target, "%.1fs" % elapsed, flush=True)


if __name__ == "__main__":
    main()
