"""把 `hd_3_*` 复制成 `hd_4_*`：同样的采样骨架，**末端多一次像素域 3× 超分**。

## 为什么是「新开一档」而不是改 `hd_3`

2026-10-26 用户原话：「要不把这个作为 4 档吧，我还没有测试这个私聊是否可以
正常发送呢」。所以 `hd_3_*` 保持原样（1536×2304），超分单独成一档，
想用的时候点名 `hd_4_*`，不想用还是 `hd_3_*`。

## 为什么是 3× 而不是 4×

先是做了 4×（6144×9216），实测**发不出去**：QQ 的 highway 上传有 32 MiB
硬上限，超了在 `offset=0` 就 `error_code=323` 秒拒。4× 的 PNG 是 40~46 MB，
而 QQ 那条线只能过 31.88 MB（实测 32.03 MB 就挂）。

3× = 4608×6912，PNG 实测 **27.2 MB**，稳稳在线内。所以用户 2026-10-26
晚改口「改成 3x 吧」。**这是「图要能发到对方手上」这条硬约束定下来的尺寸，
不是审美选择**——想再大就得先解决上传。

## 两档的差别

    hd_3_*:  VAEDecode(3) ──────────────────────────────────────→ SaveImage(23)
    hd_4_*:  VAEDecode(3) → ImageUpscaleWithModel(31) → ImageScaleBy(32) → SaveImage(23)
                          ↑ UpscaleModelLoader(30) 4x-AnimeSharp.pth      ↑ ×0.75

模型只有 4× 的（本机就 `4x-AnimeSharp.pth` 和 `2x_Ani4Kv2…` 两个），
没有 3× 的成品，所以**先 4× 再降采样 0.75**：留着 AnimeSharp 的去噪 / 锐化
收益，落点正好 3×。直接 `ImageScaleBy 3×`（纯插值、不过模型）更省时，
但细节明显软一档，不值。

采样（画布 / latent 1.5 / 步数 / 底模 / 提示词模板）**逐字节相同**，
所以 `hd_4_<画风>` 的画风跟 `hd_3_<画风>` 一模一样，只是大 3 倍。

出图 = 1024×1536 × 1.5 × 4 × 0.75 = **4608×6912（31.8 MP）**。

## 用法

    python _make_hd4_channel.py          # 干跑
    python _make_hd4_channel.py --write  # 真写
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.join(HERE, "skills")

SOURCE_TIER = "hd_3"
NEW_TIER = "hd_4"

# 四档的采样步数**自己钉住**，不再跟着 `hd_3_*` 走。
#
# 2026-11-01 三档两段从 10/10 提到 20/20（修虹膜彩噪）。如果这里只是照抄源工作流，
# 重跑本脚本就会把四档一起带成 20/20——出图更大更慢，PNG 也更接近 32 MiB 的
# QQ 上限。用户当时只要求改三档，所以四档固定 10/10。
HD4_STEPS = 10

UPSCALE_MODEL = "4x-AnimeSharp.pth"
LOADER_ID = "30"
UPSCALE_ID = "31"
DOWNSCALE_ID = "32"
SAVE_ID = "23"

# 4× 模型出来 6144×9216，乘 0.75 落到 4608×6912（= 1.5 × 3）。
DOWNSCALE_BY = 0.75
DOWNSCALE_METHOD = "lanczos"

# 画风：名字 + 中文名 + 点词 + 一句话特征。底模从源工作流里读，不在这里写第二遍。
STYLES = [
    ("clear", "清透素净", "清透 / 素净 / 自然 / 光别那么硬",
     "最柔和均匀、光最平、哑光、素净、对比最低"),
    ("soft", "柔光哑光素肌", "柔一点 / 素 / 干净 / 温柔 / 层次多一点",
     "柔光、哑光、皮肤细腻偏素、对比低、层次稍多"),
    ("gloss", "冷调油光", "亮面 / 油光 / 高光 / 冷色 / 通透",
     "冷调偏蓝、油光高光明显、锐利、3D 感"),
    ("curvy", "丰腴强光影", "丰满 / 大胸 / 身材好 / 光影强 / 氛围感",
     "胸围明显更大、光影强烈、皮肤油亮、氛围浓"),
]

# 12 个老高清渠道 skill.md 里的排序句要跟着改。
#
# 这个文件被改过三轮，三份历史措辞都要能认出来，逐级替换到最新：
#   EDITED_ORDER —— 2026-10-26 上半场（4× 直接加在 hd_3 上，已作废）
#   ORIGINAL_ORDER —— 更早的三档原文
#   FOURX_ORDER —— 4× 那版四档（PNG 发不出去，已作废）
#   NEW_ORDER —— 现在这版 3×
# 逐级替换而不是一把换，是为了重复跑也幂等（已经改过的不会叠）。
EDITED_ORDER = ("三档排序：`hd_fast_*`（1× → 1024×1536）< `hd_2_*`（1.3× → 1328×2000）\n"
                "< `hd_3_*`（1.5× latent + 末端 4× 超分 → 6144×9216）。")
ORIGINAL_ORDER = ("三档排序：`hd_fast_*`（1× → 1024×1536）< `hd_2_*`（1.3× → 1328×2000）\n"
                  "< `hd_3_*`（1.5× → 1536×2304）。")
FOURX_ORDER = ("四档排序：`hd_fast_*`（1× → 1024×1536）< `hd_2_*`（1.3× → 1328×2000）\n"
               "< `hd_3_*`（1.5× → 1536×2304）"
               "< `hd_4_*`（1.5× latent + 末端 4× 超分 → 6144×9216）。")
NEW_ORDER = ("四档排序：`hd_fast_*`（1× → 1024×1536）< `hd_2_*`（1.3× → 1328×2000）\n"
             "< `hd_3_*`（1.5× → 1536×2304）"
             "< `hd_4_*`（1.5× latent + 末端 3× 超分 → 4608×6912）。")

SKILL_MD = """---
kind: 生图
---

# {chan} · 高清四档 × {style_cn}

**高清四档** 的尺寸，**{style_cn}** 的画风。

四档 = 三档的采样骨架 + **末端一次像素域 3× 超分**。画风跟 `hd_3_{style}`
**逐字节相同**（同一套底模、同一份提示词模板），只是出图大 3 倍。

> ⚠️ 采样步数跟三档**不一样**：三档 2026-11-01 起两段都是 20 步，本档仍是
> 10/10（见下表）。本档没有跟着提步数，是**有意**的——四档 PNG 已经 26 MiB，
> 贴着 QQ 的 32 MiB 上限，步数再涨体积还会往上走。

| | 本渠道 |
|---|---|
| 一段底模 | `{s1}` |
| 二段底模 | `{s2}` |
| 一段采样 | `er_sde` · 10 步 · cfg 5 |
| 二段采样 | `euler` · 10 步 · cfg 5 · denoise 0.25 |
| latent 放大 | `1.5×`（`nearest-exact`，夹在两段之间，只为二段精修） |
| 末端超分 | `{model}`（**像素域** 4×）→ `ImageScaleBy` ×0.75，净 3× |
| 画布 → 输出 | 1024×1536 → **{out}**（{mp:.1f} MP） |

## 画风：{style_cn}

{desc}。点词：{words}。

## 尺寸：高清四档

四档排序：`hd_fast_*`（1× → 1024×1536）< `hd_2_*`（1.3× → 1328×2000）
< `hd_3_*`（1.5× → 1536×2304）< `hd_4_*`（1.5× latent + 末端 3× 超分 → 4608×6912）。

> ⚠️ 本档是本机**最大也最慢**的：采样约 150 秒 + 超分，整张 **3~4 分钟**。
> PNG 约 27 MB（**刚好在 QQ 32 MiB 上传线内**），JPEG 约 2 MB。
>
> **为什么不是 4×**：4× 是 6144×9216，PNG 40~46 MB，QQ 上传在 `offset=0`
> 就 `error_code=323` 拒掉，图根本到不了对方。3× 是「能发出去」的上限。

**为什么不是把 latent 撑大**：`LatentUpscaleBy` 的 `scale_by` 改 4 实测跑
24 分 47 秒都没出图（DiT 的注意力 token 数按面积涨），中途 `/interrupt`
也不响应。像素域超分不动采样，代价小两个数量级。

## 提示词

节点 4 的模板是 `@kibro, __MULTI_PROMPTS__`。`@kibro` 是 kibro LoRA 的触发词，
**不能丢**。负向在节点 8，未改动。**不支持垫图**（跟 `hd_3_*` 一样）。

## 怎么来的（别手改 workflow.json）

本渠道由 `_make_hd4_channel.py` 从 `{src}` **复制**而来——采样部分逐字节相同，
只在末端加了 `UpscaleModelLoader(30)` + `ImageUpscaleWithModel(31)` +
`ImageScaleBy(32)`：

```bat
cd /d D:\\AI\\My_agent
python _make_hd4_channel.py --write
```

**改采样参数改 `hd_3_*`，改超分改这个脚本**，然后重跑。步数是例外：
`HD4_STEPS` 会把两段都钉回 10 步，所以三档调步数不会带跑本档。
"""


def _load(path):
    raw = open(path, encoding="utf-8").read()
    return json.loads(raw.replace(": __SEED__", ': "__SEED__"'))


def _dump(path, wf):
    txt = json.dumps(wf, ensure_ascii=False, indent=2)
    # 写回裸占位符：load_workflow 靠 ": __SEED__" 认它（见 app/skills.py）
    txt = txt.replace(': "__SEED__"', ": __SEED__")
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt + "\n")


def build_workflow(src):
    wf = json.loads(json.dumps(src))       # 深拷贝
    # 采样步数钉死（见 HD4_STEPS 的注释）：源工作流涨到 20 步时别把四档带跑。
    for node in wf.values():
        if "KSampler" in node.get("class_type", ""):
            node["inputs"]["steps"] = HD4_STEPS
    for nid in (LOADER_ID, UPSCALE_ID, DOWNSCALE_ID):
        wf.pop(nid, None)
    wf[LOADER_ID] = {
        "class_type": "UpscaleModelLoader",
        "inputs": {"model_name": UPSCALE_MODEL},
    }
    wf[UPSCALE_ID] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {"upscale_model": [LOADER_ID, 0], "image": ["3", 0]},
    }
    # 本机没有 3× 模型，所以 4× 之后再降采样。这一步不能省：
    # 少了它出图就是 6144×9216，PNG 40 MB，QQ 直接拒收。
    wf[DOWNSCALE_ID] = {
        "class_type": "ImageScaleBy",
        "inputs": {"image": [UPSCALE_ID, 0],
                   "upscale_method": DOWNSCALE_METHOD,
                   "scale_by": DOWNSCALE_BY},
    }
    wf[SAVE_ID]["inputs"]["images"] = [DOWNSCALE_ID, 0]
    return wf


def patch_siblings(write):
    """把 12 个老高清渠道 skill.md 里的「三档排序」改成四档（3× 版）。"""
    n = 0
    for tier in ("hd_fast", "hd_2", "hd_3"):
        for style, _, _, _ in STYLES:
            path = os.path.join(SKILLS, "%s_%s" % (tier, style), "skill.md")
            if not os.path.exists(path):
                continue
            txt = open(path, encoding="utf-8").read()
            new = txt.replace(EDITED_ORDER, ORIGINAL_ORDER)
            new = new.replace(ORIGINAL_ORDER, FOURX_ORDER)
            new = new.replace(FOURX_ORDER, NEW_ORDER)
            if new != txt:
                n += 1
                if write:
                    open(path, "w", encoding="utf-8").write(new)
    print("老渠道排序句：%d 份待改%s" % (n, "" if write else "（干跑）"))


def main(write):
    for style, style_cn, words, desc in STYLES:
        src_name = "%s_%s" % (SOURCE_TIER, style)
        dst_name = "%s_%s" % (NEW_TIER, style)
        src_path = os.path.join(SKILLS, src_name, "workflow.json")
        if not os.path.exists(src_path):
            print("%-16s 缺源工作流，跳过" % dst_name)
            continue
        src = _load(src_path)
        wf = build_workflow(src)

        s1 = wf["5"]["inputs"]["unet_name"]
        s2 = wf["20"]["inputs"]["unet_name"]
        lat = wf["9"]["inputs"]
        scale = wf["18"]["inputs"]["scale_by"]
        factor = 4 * DOWNSCALE_BY
        w = int(lat["width"] * scale * factor)
        h = int(lat["height"] * scale * factor)
        print("%-16s %s + %s → 画布 %d×%d × %g × %g → 出图 %d×%d（%.1f MP）"
              % (dst_name, s1.replace(".safetensors", ""),
                 s2.replace(".safetensors", ""), lat["width"], lat["height"],
                 scale, factor, w, h, w * h / 1e6))
        if not write:
            continue

        d = os.path.join(SKILLS, dst_name)
        os.makedirs(d, exist_ok=True)
        _dump(os.path.join(d, "workflow.json"), wf)
        with open(os.path.join(d, "skill.md"), "w", encoding="utf-8") as f:
            f.write(SKILL_MD.format(
                chan=dst_name, style=style, style_cn=style_cn, s1=s1, s2=s2,
                model=UPSCALE_MODEL, out="%d×%d" % (w, h),
                mp=w * h / 1e6, desc=desc, words=words, src=src_name))

    patch_siblings(write)
    print("\n%s" % ("已写入" if write else "干跑，加 --write 才写"))


if __name__ == "__main__":
    main("--write" in sys.argv)
