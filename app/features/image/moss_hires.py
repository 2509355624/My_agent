"""MOSS 渠道二次采样（hires）：潜空间 ×1.2 放大后再跑一段精修采样（2026-12-19）。

站主要有 MOSS 跑图台（画风库测试）的自定义参数里加一个可开关的「二次采样」：
  - 开关：默认关；开了才插第二段，关着工作流一个字节不变；
  - 第二段步数：默认 15，可在跑图台改；
  - 放大：固定 LatentUpscaleBy ×1.2（nearest-exact，和 anima-line / rs29 同款）；
  - 第二段底模：MOSS 官方 / YUME / Realskin 三选一（不带第一段的 LoRA——
    换底模就是为了换个底模精修，再接 LoRA 会把选底模的意义冲掉）。
    cfg / sampler_name / scheduler 跟所选底模自己的模板走（官方 3.5 euler
    sgm_uniform、Realskin 2.5 er_sde simple），denoise 固定 0.25（和
    anima-line / hd_3 / rs29 的 ×1.2 精修同一个档）。

工作流结构（三个 MOSS 底模模板一致，2026-12-19 现状）：
  UNETLoader → MOSSLoRAToggle → SkipLayerGuidanceDiTSimple → ModelSamplingAuraFlow
    → KSampler → VAEDecodeTiled → SaveImage
二次采样在 KSampler 之后插：
  LatentUpscaleBy(×1.2) → 第二段 KSampler
第二段模型链 = 新 UNETLoader(所选底模) → 原样克隆第一段的
SkipLayerGuidance / ModelSamplingAuraFlow（沿用 SLG 22 / shift 5.0）。
原第一段输出的消费者（VAEDecodeTiled.samples）改接第二段 KSampler。

⚠️ 只改**提交前的内存工作流 dict**，绝不回写 skills/*/workflow.json 模板
（模板里有 `__SEED__` / `__MULTI_PROMPTS__` 非 JSON 字面量，和 gen_steps /
gen_params / lora_slots 同一条规矩）。
⚠️ 调用时机：必须放在 `_run` 里「步数 / CFG / 尺寸」那几轮统一改写**之后**。
`gen_steps.apply_steps` 会把所有 KSampler 的 steps 改成同一个数、`apply_cfg`
同理——先插第二段的话，15 步 / 所选底模的原生 cfg 会被跑图台那套盖掉。
"""

import copy

from app.core.skills import load_skill
from app.features.image import gen_steps

SCALE_BY = 1.2
DEFAULT_STEPS = 15
DEFAULT_MODEL = "rs"
DENOISE = 0.25
UPSCALE_METHOD = "nearest-exact"

# key → (界面名, 对应底模渠道 skill)
MODELS = (
    ("qunyou", "官方", "moss-qunyou"),
    ("yume", "YUME", "moss-yume"),
    ("rs", "Realskin", "moss-rs"),
)
_MODEL = {k: (label, skill) for k, label, skill in MODELS}

# 第一段 sampler 的 model 链上、要原样克隆给第二段的「模型补丁」节点。
_PATCH_CLASSES = ("ModelSamplingAuraFlow", "SkipLayerGuidanceDiTSimple")


def options():
    """界面下拉用：[{id, label}]。"""
    return [{"id": k, "label": label} for k, label, _skill in MODELS]


def defaults():
    return {"on": False, "steps": DEFAULT_STEPS, "model": DEFAULT_MODEL}


def normalize(raw):
    """把前端 / 卡片里存的 hires 规整成 `{on, steps, model}`；返回 `(opts, 错误)`。

    空值 → 默认关（老页面 / 老卡片没带这个字段也走这里）；有错 400 不静默吞。
    """
    if raw is None:
        return defaults(), None
    if isinstance(raw, bool):
        raw = {"on": raw}
    if not isinstance(raw, dict):
        return None, "二次采样参数格式不对"
    out = defaults()
    out["on"] = bool(raw.get("on", False))
    st = raw.get("steps")
    if st is None or (isinstance(st, str) and not st.strip()):
        st = DEFAULT_STEPS
    n, err = gen_steps.normalize(st)
    if err:
        return None, err.replace("步数", "二次采样步数", 1)
    out["steps"] = n
    model = str(raw.get("model") or DEFAULT_MODEL).strip()
    if model not in _MODEL:
        return None, "二次采样模型只能选 官方 / YUME / Realskin"
    out["model"] = model
    return out, None


def describe(raw):
    """一句话摘要（进跑图台日志）。"""
    opts, err = normalize(raw)
    if err or not opts or not opts.get("on"):
        return ""
    label = _MODEL.get(opts.get("model"), ("?",))[0]
    return ("二次采样：%s %d步 ×%g d%g" %
            (label, opts["steps"], SCALE_BY, DENOISE))


# ─── 工作流改写 ────────────────────────────────────────────

def _next_id(wf):
    nums = [int(k) for k in wf if str(k).lstrip("-").isdigit()]
    return str((max(nums) + 1) if nums else 1)


def _base_sampler(wf):
    """第一段 KSampler：latent_image 来自 Empty* 画布节点。"""
    for nid, nd in (wf or {}).items():
        if (nd or {}).get("class_type") != "KSampler":
            continue
        ins = nd.get("inputs") or {}
        lat = ins.get("latent_image")
        src = str(lat[0]) if isinstance(lat, list) and lat else ""
        ct = str((((wf.get(src) or {}).get("class_type")) or ""))
        if ct.startswith("Empty"):
            return str(nid), nd
    return None, None


def _spec(model_key):
    """第二段底模的模板参数：unet 文件名 + 原生 cfg / 采样器 / 调度器。"""
    _label, skill = _MODEL[model_key]
    wf = (load_skill(skill) or {}).get("workflow") or {}
    unet = ""
    ks = {}
    for nd in (wf or {}).values():
        ct = (nd or {}).get("class_type")
        ins = (nd or {}).get("inputs") or {}
        if ct == "UNETLoader" and not unet:
            unet = str(ins.get("unet_name") or "")
        if ct == "KSampler" and not ks:
            ks = ins
    return {"unet": unet, "cfg": ks.get("cfg"),
            "sampler_name": ks.get("sampler_name"),
            "scheduler": ks.get("scheduler")}


def _clone_patches(wf, link, model_link):
    """克隆第一段 sampler 的 model 链尾（ModelSampling / SkipLayer）给第二段。

    从 sampler.model 往上游走，碰到不在 `_PATCH_CLASSES` 里的节点（MOSS 是
    MOSSLoRAToggle）就停——LoRA 不进第二段。返回 `(新链尾连线, 新建节点 id 列表)`。
    """
    patches = []
    cur = link
    for _ in range(8):
        if not (isinstance(cur, list) and cur):
            break
        nd = wf.get(str(cur[0])) or {}
        ct = nd.get("class_type")
        if ct not in _PATCH_CLASSES:
            break
        patches.append((ct, copy.deepcopy(nd.get("inputs") or {})))
        cur = (nd.get("inputs") or {}).get("model")
    target = list(model_link)
    created = []
    for ct, ins in reversed(patches):        # 从靠近底模的那头往外建
        nid = _next_id(wf)
        ins["model"] = target
        wf[nid] = {"class_type": ct, "inputs": ins}
        target = [nid, 0]
        created.append(nid)
    return target, created


def apply(wf, raw, seed=None):
    """按 hires 配置在工作流 dict 上插入第二段采样；返回插入的节点数（0 = 没开/不适用）。"""
    if not isinstance(wf, dict) or not wf:
        return 0
    opts, err = normalize(raw)
    if err or not opts or not opts.get("on"):
        return 0
    base_id, base_nd = _base_sampler(wf)
    if not base_id:
        return 0
    spec = _spec(opts["model"])
    if not spec["unet"]:
        return 0
    bin_ = base_nd.get("inputs") or {}

    unet_id = _next_id(wf)
    wf[unet_id] = {"class_type": "UNETLoader",
                   "inputs": {"unet_name": spec["unet"],
                              "weight_dtype": "default"}}
    model_link, patches = _clone_patches(wf, bin_.get("model"), [unet_id, 0])

    up_id = _next_id(wf)
    wf[up_id] = {"class_type": "LatentUpscaleBy",
                 "inputs": {"samples": [base_id, 0],
                            "upscale_method": UPSCALE_METHOD,
                            "scale_by": SCALE_BY}}

    hi_id = _next_id(wf)
    cfg = spec["cfg"] if spec["cfg"] is not None else bin_.get("cfg", 1.0)
    wf[hi_id] = {"class_type": "KSampler", "inputs": {
        "model": model_link,
        "positive": list(bin_.get("positive") or []),
        "negative": list(bin_.get("negative") or []),
        "latent_image": [up_id, 0],
        "seed": int(seed or 0),
        "steps": int(opts["steps"]),
        "cfg": cfg,
        "sampler_name": spec["sampler_name"] or bin_.get("sampler_name"),
        "scheduler": spec["scheduler"] or bin_.get("scheduler"),
        "denoise": DENOISE,
    }}

    # 第一段输出的消费者（MOSS 模板里是 VAEDecodeTiled.samples）改接第二段。
    new_ids = {unet_id, up_id, hi_id, *patches}
    moved = 0
    for nid, nd in wf.items():
        if nid in new_ids:
            continue
        ins = (nd or {}).get("inputs")
        if not isinstance(ins, dict):
            continue
        for k, v in list(ins.items()):
            if isinstance(v, list) and v and str(v[0]) == base_id:
                ins[k] = [hi_id, v[1] if len(v) > 1 else 0]
                moved += 1
    return 1 + len(new_ids) + moved