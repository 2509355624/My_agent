"""给 `hd_3_*` 四个渠道的末端加**像素域**超分（默认 4×，`4x-AnimeSharp`）。

## 为什么是末端像素超分，不是把 latent 撑大

`LatentUpscaleBy` 撑大的是「二段精修用的 latent」——分辨率越高，DiT 的注意力
token 数按面积涨，本机 6GB 实测 `scale_by=4`（latent 512×768 = 39 万 token）
**跑了 24 分 47 秒都没出图**，中途 `/interrupt` 也不响应，只能强杀。
末端像素超分不动采样：采样还是 1536×2304，超分模型只在像素域放大，代价小得多。

## 模型

`models/upscale_models/4x-AnimeSharp.pth`（Kim2091/AnimeSharp，67 MB，
动漫专用 4×）。2026-10-26 经用户代理（`nano.exe`，`127.0.0.1:65532`）从
HuggingFace 拉的——本机默认代理（`sandbox-cli` 的 60033）对 HF 一律 502。

## 插在哪

    VAEDecode(3) → ImageUpscaleWithModel(31) → SaveImage(23)

`LatentUpscaleBy(18)` 的 `scale_by` **不动**（还是 1.5）——它管「二段在多大的
latent 上精修」，跟末端超分是两件事。最终尺寸 =
`1024×1536 × 1.5 × 4 = 6144×9216`（56.6 MP）。

要改成 2×：把 `UPSCALE_MODEL` 换成 `2x_Ani4Kv2_G6i2_Compact_107500.pth`
（出图 3072×4608，跟 `miao` 一样大）。本脚本幂等，重复跑不会叠节点。

## 用法

    python _set_hd3_upscale.py          # 干跑，只看要改什么
    python _set_hd3_upscale.py --write  # 真写
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.join(HERE, "skills")

STYLES = ("clear", "soft", "gloss", "curvy")
CHANNELS = ["hd_3_" + s for s in STYLES]

# 4× 动漫超分（2026-10-26 拉的）。换 2× 就换成
# "2x_Ani4Kv2_G6i2_Compact_107500.pth"
UPSCALE_MODEL = "4x-AnimeSharp.pth"

LOADER_ID = "30"
UPSCALE_ID = "31"
# 旧版本（2× 跑两遍）用过的节点，重跑时要清掉，否则会残留成孤儿节点
STALE_IDS = ("32",)
SAVE_ID = "23"


def _load(path):
    raw = open(path, encoding="utf-8").read()
    return json.loads(raw.replace(": __SEED__", ': "__SEED__"'))


def _dump(path, wf):
    txt = json.dumps(wf, ensure_ascii=False, indent=2)
    # 写回裸占位符：load_workflow 靠 ": __SEED__" 认它（见 app/skills.py）
    txt = txt.replace(': "__SEED__"', ": __SEED__")
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt + "\n")


def patch(wf):
    notes = []
    for nid in (LOADER_ID, UPSCALE_ID) + STALE_IDS:
        if nid in wf:
            del wf[nid]
            notes.append("删掉旧节点 %s" % nid)

    wf[LOADER_ID] = {
        "class_type": "UpscaleModelLoader",
        "inputs": {"model_name": UPSCALE_MODEL},
    }
    wf[UPSCALE_ID] = {
        "class_type": "ImageUpscaleWithModel",
        "inputs": {
            "upscale_model": [LOADER_ID, 0],
            "image": ["3", 0],          # VAEDecode
        },
    }
    notes.append("节点 %s：ImageUpscaleWithModel ← VAEDecode(3)，模型 %s"
                 % (UPSCALE_ID, UPSCALE_MODEL))

    old = wf[SAVE_ID]["inputs"]["images"]
    wf[SAVE_ID]["inputs"]["images"] = [UPSCALE_ID, 0]
    notes.append("SaveImage 的输入 %s → %s" % (old[0], UPSCALE_ID))
    return notes


def patch_skill_md(path, factor, w, h, with_note=False):
    """同步 skill.md 里的「放大 / 画布→输出 / 三档排序」。

    这三处在 12 个 hd_* 渠道的 skill.md 里都是**同一句话**，只改 hd_3 自己的
    那一份会让 `hd_fast_*` / `hd_2_*` 里那句排序说明继续写 1536×2304。

    `with_note` 只对 hd_3 自己的那 4 份开——超分节点只加在它们身上。
    """
    if not os.path.exists(path):
        return
    txt = open(path, encoding="utf-8").read()
    orig = txt

    txt = txt.replace(
        "| 放大 | `1.5×`（`nearest-exact`，夹在两段之间） |\n"
        "| 画布 → 输出 | 1024×1536 → **1536×2304** |",
        "| latent 放大 | `1.5×`（`nearest-exact`，夹在两段之间，只为二段精修） |\n"
        "| 末端超分 | `%s`（**像素域**，采样完再放大 %d×） |\n"
        "| 画布 → 输出 | 1024×1536 → **%d×%d**（%.1f MP） |"
        % (UPSCALE_MODEL, factor, w, h, w * h / 1e6))

    txt = txt.replace(
        "< `hd_3_*`（1.5× → 1536×2304）。",
        "< `hd_3_*`（1.5× latent + 末端 %d× 超分 → %d×%d）。"
        % (factor, w, h))

    # 生成脚本留下的老 bug：`tkey` 是 "3"，拼出来成了 `3_clear`
    txt = txt.replace("走 `3_clear`", "走 `hd_3_clear`")

    if with_note:
        txt = txt.replace(
            "**改尺寸参数改骨架、改画风改底模，然后重跑脚本**——手改某一份会让 12 个渠道\n"
            "之间悄悄不一致。",
            "**改尺寸参数改骨架、改画风改底模，然后重跑脚本**——手改某一份会让 12 个渠道\n"
            "之间悄悄不一致。\n"
            "\n"
            "> 末端超分（节点 `30` / `31`）**不是** `_make_hd_channels.py` 生成的，由\n"
            "> `_set_hd3_upscale.py --write` 补——重跑生成脚本会把它冲掉，记得再跑一次。")

    if txt != orig:
        with open(path, "w", encoding="utf-8") as f:
            f.write(txt)


def main(write):
    factor = 4 if "4x" in UPSCALE_MODEL else 2
    for chan in CHANNELS:
        path = os.path.join(SKILLS, chan, "workflow.json")
        if not os.path.exists(path):
            print("%-16s 找不到 workflow.json" % chan)
            continue
        wf = _load(path)
        notes = patch(wf)
        lat = wf["9"]["inputs"]
        scale = wf["18"]["inputs"]["scale_by"]
        w = lat["width"] * scale * factor
        h = lat["height"] * scale * factor
        print("%-16s 画布 %d×%d → latent %g× → 超分 %d× → 出图 %d×%d（%.1f MP）"
              % (chan, lat["width"], lat["height"], scale, factor,
                 w, h, w * h / 1e6))
        for n in notes:
            print("    %s" % n)
        if write:
            _dump(path, wf)
            patch_skill_md(os.path.join(SKILLS, chan, "skill.md"),
                           factor, w, h, with_note=True)
            for sib in ("hd_fast_", "hd_2_"):
                patch_skill_md(os.path.join(SKILLS, sib + chan[len("hd_3_"):],
                                            "skill.md"), factor, w, h)
    print("\n%s" % ("已写入" if write else "干跑，加 --write 才写"))


if __name__ == "__main__":
    main("--write" in sys.argv)
