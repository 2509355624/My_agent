"""一次性冒烟：把某个动漫渠道真跑一张，验尺寸 / 模型是否齐全。

**会占显卡、要 ComfyUI 在线**，所以不是测试用例（别放进 tests/）。
走的是**真实链路** `generate_image._generate_image`：占位符替换、LoRA 接管、
comfy_alive、入队、等图、output_images 全都过一遍，不是自己拼 JSON 提交
—— 这样才能同时验到「图能不能被取回来」（`filename_prefix` 带不带 `/`）。

用法：
    D:/AI/my_env/Scripts/python.exe _smoke_channel.py                  # 冒烟「默认渠道」
    D:/AI/my_env/Scripts/python.exe _smoke_channel.py anima_gloss
    D:/AI/my_env/Scripts/python.exe _smoke_channel.py anima_curvy --keep
    D:/AI/my_env/Scripts/python.exe _smoke_channel.py --all             # 四个各来一张

不给 `--keep` 就把本次新出的图删掉。

⚠️ **不给参数时故意不传 `skill`**，走的是 `generate_image` 里
`if not skill: skill = T2I_DEFAULT_SKILL` 那条**真实默认路径**——
显式传 `skill="anima_clear"` 测不到它（那条分支压根不执行）。
默认渠道名从模块里 import，**不在这里写字面量**（写死过一次，换渠道就漏）。

⚠️ **机器人正在跑的时候别清队列**（会打断别人正在排的图）。脚本会先看
`/queue`：本来就不空的话**不清**，而且只删「我们自己返回的那一张文件名」，
不按 `output/` 目录 diff 批量删 —— diff 会把机器人同时出的图也算进来。
"""

import json
import os
import re
import sys
import time

sys.path.insert(0, r"D:\AI\My_agent")
os.chdir(r"D:\AI\My_agent")

import requests  # noqa: E402

from app.config import COMFYUI_URL  # noqa: E402
from app.tools.normal.generate_image import (  # noqa: E402
    _generate_image, T2I_DEFAULT_SKILL)

# 渠道 → 期望的实际输出尺寸（像素）
EXPECT = {
    "anima_clear": (728, 1024),
    "anima_soft": (728, 1024),
    "anima_gloss": (848, 1128),   # 768×1024 过 1.1× 放大
    "anima_curvy": (728, 1024),
    # 2026-10-01 新增的 3 个「尺寸渠道」：画风同 anima_gloss，只差出图大小。
    # 画布都是 1024×1536 → latent 128×192，输出 = round(latent × scale_by) × 8。
    "hd_fast": (1024, 1536),      # scale_by=1   → 128×192   → 1024×1536
    "hd_2": (1328, 2000),         # scale_by=1.3 → 166×250   → 1328×2000
    "hd_3": (1536, 2304),         # scale_by=1.5 → 192×288   → 1536×2304
    # 2026-10-26 新增第四档：采样跟 hd_3 一样，末端多一段像素域 3× 超分
    # （`4x-AnimeSharp.pth` 节点 30/31 → `ImageScaleBy` ×0.75 节点 32）
    # → 1536×2304 × 3 = 4608×6912。
    # 实测整张 201.2 秒，所以 `config.SKILL_TIMEOUT_PREFIXES` 给 hd_4_ 配了 420 秒。
    # **不是 4×**：4× 是 6144×9216，PNG 40 MB，QQ 上传必挂（见 app/image_out.py）。
    "hd_4": (4608, 6912),
    # 2026-10-23 新增：SDXL 单段渠道（v90 + 3 个 XL LoRA + 写死画师串）。
    # 画布就是 768×1024，没有放大节点，出图 = 画布。
    "vivid": (768, 1024),
    # 2026-10-23 新增：SDXL 皮肤质感渠道。**没有 KSampler**（采样在自定义节点
    # `BatchPromptImageGenerator` 内部），主采样 1024×1536 → hires 1536×2304
    # → 2x 超分 → **3072×4608**。全套 ~60~70 秒。
    "miao": (3072, 4608),
    # 2026-10-27 新增：anima 线条。Anima 架构但**两段两块不同底模**（一段
    # miaomiaoRealskin_anima13 + 6 LoRA，二段 silvermoonmixAnimaEvolved 裸底模），
    # 画布 1024×1536 → latent ×1.2（1232×1840）→ 2x 超分 → **2464×3680**。
    # 实测 149.0 / 211.8 秒，所以 `config.SKILL_TIMEOUTS` 给它单独配了 420 秒。
    "anima_lines": (2464, 3680),
}

_args = [a for a in sys.argv[1:] if not a.startswith("--")]
KEEP = "--keep" in sys.argv
RUN_ALL = "--all" in sys.argv

# (要传给 generate_image 的 skill, 用于查期望尺寸的渠道名)
# 第一个元素是 None ⇒ **不传 skill**，走真实默认路径。
if RUN_ALL:
    JOBS = [(n, n) for n in EXPECT]
elif _args:
    JOBS = [(a, a) for a in _args]
else:
    JOBS = [(None, T2I_DEFAULT_SKILL)]

PROMPT = ("1girl, solo, long black hair, red eyes, black thighhighs, "
          "standing, looking at viewer, hand on hip, "
          "simple grey background, soft studio light, upper body")

# 工作流里所有「加载类」输入 → 该字段属于哪类节点。
#
# 按**节点自己的 class_type** 查，不按固定类名查：`lora_name` 在 anima 一族是
# `LoraLoaderModelOnly`，在 SDXL 渠道（vivid）是 `LoraLoader`（还带 clip 槽）。
# 写死一个类名会把另一种渠道的 LoRA 全判成「不在库」。
LOADER_INPUTS = {
    "ckpt_name": "CheckpointLoaderSimple",
    "unet_name": "UNETLoader",
    "lora_name": ("LoraLoaderModelOnly", "LoraLoader"),
    "clip_name": "CLIPLoader",
    "vae_name": "VAELoader",
    # miao 的超分模型（`ImageUpscaleWithModel` 上游）。漏了它，超分模型
    # 没装也照样「体检通过」，要到实跑时才炸。
    "model_name": "UpscaleModelLoader",
}

OUT_DIR = r"D:\AI\ComfyUI\output"


def png_size(path):
    """PNG: 8 字节签名 + 4 长度 + 'IHDR' + 宽(4) 高(4)，大端。"""
    with open(path, "rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n", "不是 PNG"
    return (int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"))


def _combo_options(raw):
    """从 /object_info 的字段定义里取可选值清单。

    ComfyUI **0.37 起部分节点换了新格式**（2026-10-23 装 miao 时踩到）：

        老格式：["ckpt_name", {"default": ...}]   → 候选在 raw[0]，是个 list
        新格式：["COMBO", {"options": [...]}]      → 候选在 raw[1]["options"]

    只认老格式的话，新格式那批节点（`UpscaleModelLoader` 就是）的候选会
    被读成字符串 `"COMBO"`，`val in "COMBO"` 恒为 False →
    **模型明明在库里却被判成「不在库」**，冒烟直接拒绝跑。
    """
    if not isinstance(raw, list) or not raw:
        return []
    first = raw[0]
    if isinstance(first, list):
        return first
    if first == "COMBO" and len(raw) > 1 and isinstance(raw[1], dict):
        opts = raw[1].get("options")
        if isinstance(opts, list):
            return opts
    return []


def _available(oi, node, field):
    """某个加载器字段的可选值清单（新旧两种 object_info 格式都认）。"""
    try:
        return _combo_options(oi[node]["input"]["required"][field])
    except (KeyError, IndexError, TypeError):
        return []


def check_assets(skill, oi):
    """把该渠道 workflow.json 里引用的模型/文本编码器/VAE 逐个对照 /object_info。"""
    with open(os.path.join("skills", skill, "workflow.json"), encoding="utf-8") as f:
        raw = f.read().replace(": __SEED__", ': "__SEED__"')
    wf = json.loads(raw)
    used = {n.get("class_type") for n in wf.values()}
    print("  节点类型:", ", ".join(sorted(used)))
    missing = [n for n in used if n not in oi]
    print("  本机缺失节点:", missing or "无")
    bad = []
    for nid, node in wf.items():
        cls = node.get("class_type")
        for field, val in (node.get("inputs") or {}).items():
            if field not in LOADER_INPUTS:
                continue
            pool = _available(oi, cls, field)
            ok = val in pool
            print("    %s.%s = %s → %s" % (nid, field, val, "在库" if ok else "!! 不在库"))
            if not ok:
                bad.append("%s.%s=%s" % (nid, field, val))
    return missing, bad


def run_one(pass_skill, skill, oi, busy):
    """pass_skill=None ⇒ 不传 skill（测默认路径）；skill 只用来查期望尺寸。"""
    how = "（**不传 skill**，走默认路径）" if pass_skill is None else ""
    print("\n" + "=" * 66)
    print("=== 渠道 %s%s（期望 %dx%d） ===" % (skill, how, *EXPECT[skill]))
    missing, bad = check_assets(skill, oi)
    if missing or bad:
        print("!! 资源不全，跳过实跑：缺失节点=%r 缺失模型=%r" % (missing, bad))
        return 1

    before = set(os.listdir(OUT_DIR)) if os.path.isdir(OUT_DIR) else set()
    t0 = time.time()
    if pass_skill is None:
        out = _generate_image(prompt=PROMPT)          # ← 默认渠道就靠这条分支
    else:
        out = _generate_image(prompt=PROMPT, skill=pass_skill)
    print("  耗时: %.1fs" % (time.time() - t0))
    print("  返回:", out)

    m = re.search(r"/api/image/(\S+)", out)
    if not m:
        print("  !! 没拿到图片文件名，冒烟失败")
        return 1
    fname = m.group(1)
    path = os.path.join(OUT_DIR, fname)
    ok = True
    if os.path.exists(path):
        w, h = png_size(path)
        ok = (w, h) == EXPECT[skill]
        print("  尺寸: %dx%d → %s" % (w, h, "OK" if ok else "!! 不对"))
        print("  大小: %.2f MB" % (os.path.getsize(path) / 1e6))
    else:
        print("  !! 文件不存在:", path)
        ok = False

    new = sorted(set(os.listdir(OUT_DIR)) - before)
    if new != [fname]:
        print("  本次期间 output/ 新增:", new, "（有别的进程在出图，只碰自己这张）")

    if KEEP:
        print("  保留", fname)
    else:
        try:
            os.remove(path)          # 只删自己那一张，绝不按 diff 批量删
            print("  已删", fname)
        except OSError as e:
            print("  删不掉", fname, e)
    return 0 if ok else 1


def main():
    print("=== ComfyUI /object_info ===")
    oi = requests.get(COMFYUI_URL + "/object_info", timeout=120).json()
    print("节点总数:", len(oi))

    q = requests.get(COMFYUI_URL + "/queue", timeout=30).json()
    busy = len(q.get("queue_running", [])) + len(q.get("queue_pending", []))
    print("队列 running=%d pending=%d" % (len(q.get("queue_running", [])),
                                          len(q.get("queue_pending", []))))
    if busy:
        # ⚠️ 2026-09-30 实测踩到：机器人正在跑的时候清队列会**打断别人的图**。
        print("!! 队列不空 —— 机器人/看门狗在跑。本次**不清队列**，只删自己那张。")

    print("默认渠道（T2I_DEFAULT_SKILL）:", T2I_DEFAULT_SKILL)

    rc = 0
    for pass_skill, skill in JOBS:
        rc |= run_one(pass_skill, skill, oi, busy)

    print("\n=== 收尾 ===")
    if busy:
        print("队列本来就不空 → 不清队列（避免打断别人的图）")
    else:
        requests.post(COMFYUI_URL + "/queue", json={"clear": True}, timeout=30)
        print("已清队列")
    q = requests.get(COMFYUI_URL + "/queue", timeout=30).json()
    print("清后 running=%d pending=%d" % (len(q.get("queue_running", [])),
                                          len(q.get("queue_pending", []))))
    print("\n结果:", "全部 OK" if rc == 0 else "有失败")
    return rc


if __name__ == "__main__":
    sys.exit(main())
