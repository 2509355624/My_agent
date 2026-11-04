"""四个动漫生图渠道（`anima_soft` / `anima_gloss` / `anima_curvy` / `anima_clear`）的架构锁。

## 这套用例锁的是什么

2026-09-30 20:xx 用户拍板：**去掉 SD 渠道（`image_gen_v1`），全套切动漫**。
（2026-10-01 用户又拍板把 SD 保留回来——所以它现在**是可用渠道**、不在 `RETIRED`
里；见下面 `RETIRED` 上方的说明。本文件锁的仍是那 4 个动漫常规渠道。）
四个渠道全部取自用户在 ComfyUI 里调好的双采样工作流：

| 渠道 | 来源 UI 文件 | 一段底模 | 二段底模 | 画布 → 输出 |
|---|---|---|---|---|
| **`anima_clear`（默认）** | `单realskin双采样` | Realskin | Realskin（同一块） | 728×1024 |
| `anima_soft` | `reality和realskin双采样` | Realskin | AnimeReality | 728×1024 |
| `anima_gloss` | `anime2` | AnimeReality | Realskin | 768×1024 → 848×1128 |
| `anima_curvy` | `harem和realskin双采样` | Harem | AnimeReality | 728×1024 |

**每次用户在这些 UI 文件里调完参数，对应的 `skills/*/workflow.json` 都要跟着重转**
（UI 格式 → API 格式，四渠道共用同一套流程，见任一 `skills/anima_*/skill.md` 文末）。

四个渠道**共用同一套两段采样骨架**，差别只在底模组合（表现为画风）：

    一段：UNETLoader(5) ─ LoRA(16 kibro 1.0) ─ LoRA(15 baka skin 0.5) ─┐
         CLIPLoader(6, Qwen3-0.6B) ─ CLIPTextEncode(4 正向 / 8 负向) ──┤
         EmptyLatentImage(9) 728×1024 ────────────────────────────────┤
                                                                      ▼
                                                    KSampler(2) er_sde/simple 10步 denoise 1.0
                                                                      │
                                                    LatentUpscaleBy(25) nearest-exact scale_by
                                                                      │
         UNETLoader(28) 裸底模（**不接 LoRA**）───────────────────────┤
                                                                      ▼
                                                    KSampler(27) euler/simple 5步 denoise 0.25
                                                                      │
                                                    VAEDecode(3) ─ SaveImage(23) prefix=Anima

节点编号在 `anima_gloss` 里整体不同（19/20/24 代替 27/28/25），`anima_clear`
甚至**只有一块底模**（二段直接指向节点 5）。所以这套用例**不按编号取**，
而是按 `class_type` + 连线拓扑去认——认出来的是**结构**，不是巧合的数字。

## 锁什么 / 不锁什么

**锁**（架构性的，改了就是改架构）：
- 两个 KSampler、两块（或一块）底模、一个放大节点、一条 LoRA 链；
- 谁连谁：二段必须吃**放大后**的 latent、LoRA 只能挂第一段、CLIP 不走 LoRA；
- denoise 的量级关系（一段 1.0 建构 / 二段 0.25 精修 → 二段必须用确定性 `euler`）；
- 每渠道的**底模组合**（换底模 = 换画风，值得被注意到）；
- 分辨率上限、`scale_by` 上限；
- 节点 4 是可代入模板（含 `@kibro` 触发词 + `__MULTI_PROMPTS__`，不含写死的角色）。

**不锁**（用户随手调的旋钮）：步数、CFG、一段的采样器名。
锁死了每次调参都要改测试，反而会让人嫌麻烦去删断言。

零网络、零显卡：只读 `skills/*/workflow.json`。
"""

import json
import os
import unittest
from unittest import mock

from app.skills import list_skills, load_skill, skill_priority

SKILLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "skills")

# 渠道 → (一段底模前缀, 二段底模前缀, 画布宽, 画布高, scale_by)
#
# 底模用**前缀**而不是全名，因为真实文件名带一长串 Civitai 后缀
# （`miaomiaoAnimeReality_ani11_3087842.safetensors`），前缀足以区分、又不会
# 因为用户重下了一版改名后缀而误报。
CHANNELS = {
    "anima_soft":  ("miaomiaoRealskin_anima13", "miaomiaoAnimeReality_ani11",
                    728, 1024, 1.0),
    "anima_gloss": ("miaomiaoAnimeReality_ani11", "miaomiaoRealskin_anima13",
                    768, 1024, 1.1),
    "anima_curvy": ("miaomiaoHarem_anima16", "miaomiaoAnimeReality_ani11",
                    728, 1024, 1.0),
    "anima_clear": ("miaomiaoRealskin_anima13", "miaomiaoRealskin_anima13",
                    728, 1024, 1.0),
}

# 默认渠道（不点名 skill 时走它）。`anima_clear` 和 `anima_soft` 一段底模相同、
# 只差二段，很像——用户明确说过「拿不准就用默认」。
#
# ⚠️ 这个值换过两次（`anima_soft` → `anima_clear`，2026-09-30 21:3x）。
# **换它要连累一批地方**，见 DefaultChannelTest 的说明。
DEFAULT_CHANNEL = "anima_clear"

# 名字以 `anima_` 开头、但**不属于**「4 画风 × 4 尺寸」那一族的渠道。
# 现在只有 `anima_lines`：底模组合完全另起一套（二段换成 silvermoonmix），
# 既不是画风档也不是尺寸档，`anima_<画风>` 拼不出它。
STANDALONE_ANIMA = {"anima_lines"}

# 归档到 skills/_archive_20260930/ 的老渠道——一个都不许再冒出来。
#
# ⚠️ `image_gen_v1` **不在这个名单里**：2026-10-01 用户拍板「qwen 解封、image_gen_v1
# 保留」，SD 渠道重新算**可用渠道**（`agents/draw/agent.json` 白名单里有它），
# 所以它的目录留在 `skills/` 下、`list_skills()` 照常吐出它。
# 同日结案：它的名字已经**写进工具描述**（16 动漫 + qwen + image_gen_v1 + krea2 +
# nai），QQ 白名单也放了它和 `krea2`。以前那条「已知遗留不一致 —— 模型看得见却
# 不知道什么时候该用」不成立了；`QqWhitelistTest`（test_image_jobs）钉的是新契约。
RETIRED = ("anima", "anima_realskin", "anima_2")

# ─── 2026-10-01 新增的 12 个高清渠道（3 档 × 4 画风）─────────────────
#
# 它们跟 4 个常规 anima 渠道**共用同一套两段采样骨架**——只是画布更大、
# 底模按画风换、一段采样器 / 二段步数按档位换。由 `_make_hd_channels.py` 从
# 「尺寸骨架 + 画风底模组合」展开生成（别手改某一份，否则 12 个会悄悄不一致）。
#
# 档位 → (画布宽, 画布高, scale_by, 输出宽, 输出高, 一段采样器, 一段步数, 二段步数)
HD_TIERS = {
    "fast": (1024, 1536, 1.0, 1024, 1536, "er_sde", 10, 5),
    "2":    (1024, 1536, 1.3, 1328, 2000, "dpmpp_2m", 10, 5),
    "3":    (1024, 1536, 1.5, 1536, 2304, "er_sde", 20, 20),
    # 2026-10-26 第四档：末端多一段像素域 3× 超分。
    # 2026-11-01 三档步数提到 20/20 后，第四档**不再**跟三档逐字节相同（仍是 10/10）。
    "4":    (1024, 1536, 1.5, 4608, 6912, "er_sde", 10, 10),
}

# 每个尺寸档的**像素域**超分倍数（1 = 没有超分节点）。
#
# 2026-10-26 用户要求「最后用像素放大」，但**没有**直接改 `hd_3_*`：
# 他原话是「要不把这个作为 4 档吧，我还没有测试这个私聊是否可以正常发送呢」。
# 所以超分单独成第四档，三档保持 1536×2304。
#
# 倍数先是 4×，当晚改成 3×——**不是因为画质，是因为发不出去**：4× 出
# 6144×9216，PNG 40~46 MB，实测 QQ 上传在 offset=0 就 `error_code=323`
# 硬拒（真实上限 32 MiB）。3× 出 4608×6912、PNG 约 27 MB，才送得到对方手上。
#
# ⚠️ **不要**用把 `LatentUpscaleBy` 的 `scale_by` 改大的方式做放大：实测
# 改 4 跑了 24 分 47 秒都没出图（DiT 的注意力 token 数按面积涨），
# 两次 `/interrupt` 都不响应，只能强杀 ComfyUI。
HD_PIXEL_UPSCALE = {"fast": 1, "2": 1, "3": 1, "4": 3}

# 本机没有 3× 模型，所以链路是「4× 模型 → ImageScaleBy ×0.75」。
HD4_UPSCALE_MODEL = "4x-AnimeSharp.pth"
HD4_MODEL_FACTOR = 4
HD4_DOWNSCALE_BY = 0.75
# 画风 → (一段底模前缀, 二段底模前缀)——跟 CHANNELS 那四个是同一套组合。
HD_STYLES = {
    "clear": ("miaomiaoRealskin_anima13", "miaomiaoRealskin_anima13"),
    "soft":  ("miaomiaoRealskin_anima13", "miaomiaoAnimeReality_ani11"),
    "gloss": ("miaomiaoAnimeReality_ani11", "miaomiaoRealskin_anima13"),
    "curvy": ("miaomiaoHarem_anima16", "miaomiaoAnimeReality_ani11"),
}
HD_CHANNELS = ["hd_%s_%s" % (t, s) for t in HD_TIERS for s in HD_STYLES]

# 这台 ComfyUI 的**内建**节点。多出来一个就说明混进了自定义节点（那台机器装不上）。
BUILTIN_NODES = {
    "VAELoader", "KSampler", "VAEDecode", "CLIPTextEncode", "UNETLoader",
    "CLIPLoader", "EmptyLatentImage", "LoraLoaderModelOnly", "SaveImage",
    "LatentUpscaleBy",
    # `hd_4_*` 末端像素超分用的三个，都是 ComfyUI 内建（`miao` 也在用前两个）
    "UpscaleModelLoader", "ImageUpscaleWithModel", "ImageScaleBy",
}

LORA_NODES = ("LoraLoaderModelOnly", "LoraLoader")


# ─── 取数 / 拓扑小工具 ──────────────────────────────────────────────

def _load(name):
    data = load_skill(name)
    assert data and data["workflow"], name + " 加载不到"
    return data["workflow"]


def _raw(name):
    """磁盘原文——`__SEED__` 是裸占位符，解析后变成字符串，只能数原文。"""
    with open(os.path.join(SKILLS, name, "workflow.json"), encoding="utf-8") as f:
        return f.read()


def _all(wf, cls):
    """按 class_type 取节点 id，按数字序排好。"""
    return sorted((k for k, n in wf.items() if n.get("class_type") == cls),
                  key=int)


def _one(wf, cls):
    hits = _all(wf, cls)
    assert len(hits) == 1, "期望恰好一个 %s，实际 %r" % (cls, hits)
    return hits[0]


def _stage1(wf):
    """一段采样器：latent 来自 `EmptyLatentImage` 的那个。"""
    latent = _one(wf, "EmptyLatentImage")
    for k in _all(wf, "KSampler"):
        if wf[k]["inputs"]["latent_image"][0] == latent:
            return k
    raise AssertionError("找不到一段采样器（没有 KSampler 吃 EmptyLatentImage）")


def _stage2(wf):
    """二段采样器：不是一段的那个。"""
    s1 = _stage1(wf)
    rest = [k for k in _all(wf, "KSampler") if k != s1]
    assert len(rest) == 1, "KSampler 数量不是 2：%r" % _all(wf, "KSampler")
    return rest[0]


def _upscale(wf):
    return _one(wf, "LatentUpscaleBy")


def _base_file(wf, model_ref):
    """沿 LoRA 链走到 UNETLoader，返回底模文件名（找不到返回 None）。"""
    nid = model_ref[0]
    seen = set()
    while nid not in seen:
        seen.add(nid)
        n = wf[nid]
        ct = n.get("class_type")
        if ct == "UNETLoader":
            return n["inputs"]["unet_name"]
        if ct == "CheckpointLoaderSimple":
            return n["inputs"]["ckpt_name"]
        if ct in LORA_NODES:
            nid = n["inputs"]["model"][0]
            continue
        return None
    return None


def _lora_chain(wf):
    """返回 (底模装载节点, [(lora节点, 文件名, 强度), ...])，从采样器那头往里走。"""
    nid = wf[_stage1(wf)]["inputs"]["model"][0]
    chain = []
    while wf[nid].get("class_type") in LORA_NODES:
        chain.append((nid, wf[nid]["inputs"]["lora_name"],
                      wf[nid]["inputs"]["strength_model"]))
        nid = wf[nid]["inputs"]["model"][0]
    return nid, chain


# ─── 渠道集合 ──────────────────────────────────────────────────────

class ChannelSetTest(unittest.TestCase):
    """恰好四个动漫渠道，老渠道一个都不许回来。"""

    def test_exactly_the_four_channels_exist(self):
        # `anima_lines`（2026-10-27 加）**不在这四个里面**：它不是「画风 × 尺寸」
        # 那一族的成员，底模组合整个另起一套，是独立渠道（见 AnimaLinesTest）。
        # 所以这里按名字排除，而不是把它塞进 CHANNELS —— 塞进去会让下面几条
        # 「四渠道共用骨架」的断言对它误判。
        found = [s for s in list_skills()
                 if s.startswith("anima_") and s not in STANDALONE_ANIMA]
        self.assertEqual(sorted(found), sorted(CHANNELS),
                         "动漫渠道集合变了——加/删渠道是有意为之吗？")

    def test_each_is_a_scannable_image_skill(self):
        for name in CHANNELS:
            data = load_skill(name)
            self.assertIsNotNone(data, name)
            self.assertEqual(data["kind"], "生图", name)
            self.assertIsNotNone(data["workflow"], name)

    def test_none_is_marked_as_heavy(self):
        """四个都是普通权重——重渠道那套是给 qwen 准备的，跟动漫渠道无关。"""
        for name in CHANNELS:
            self.assertEqual(skill_priority(name), 1, name)

    def test_retired_channels_stay_archived(self):
        """`anima` / `anima_realskin` / `anima_2` 已归档。

        它们在 `skills/_archive_20260930/` 下，`list_skills()` 跳过 `_` 开头的
        目录——**这条锁住那个 skip**（曾经它漏进去过，会让管理页多出死渠道）。

        ⚠️ 这条 2026-10-01 真的红过一次：注释里写了好几天「已归档」，但归档目录
        根本没建、`skills/anima` 一直在原地——所以「归档」必须**物理上挪走**才算数，
        光改注释和名单没用。`image_gen_v1` 那天被用户拍板保留，已移出名单。
        """
        skills = list_skills()
        for name in RETIRED:
            self.assertNotIn(name, skills, "%s 不该再出现在技能列表里" % name)
            self.assertIsNone(load_skill(name),
                              "%s 已经归档，不该还能加载" % name)


# ─── 四个渠道共用的骨架 ────────────────────────────────────────────

class SharedSkeletonTest(unittest.TestCase):
    """四个渠道共用同一套两段采样骨架——逐渠道过一遍。"""

    def test_two_samplers_one_upscale(self):
        for name in CHANNELS:
            wf = _load(name)
            self.assertEqual(len(_all(wf, "KSampler")), 2, name)
            self.assertEqual(len(_all(wf, "LatentUpscaleBy")), 1, name)
            self.assertEqual(len(_all(wf, "VAEDecode")), 1, name)
            self.assertEqual(len(_all(wf, "SaveImage")), 1, name)

    def test_second_pass_reads_the_upscaled_latent(self):
        """链路：一段 → 放大 → 二段 → 解码。

        **别把二段的 latent 改回直接吃一段** —— 那等于把放大节点晾在一边
        （它还占着一次上采样）。
        """
        for name in CHANNELS:
            wf = _load(name)
            s1, s2, up = _stage1(wf), _stage2(wf), _upscale(wf)
            self.assertEqual(wf[up]["inputs"]["samples"], [s1, 0], name)
            self.assertEqual(wf[s2]["inputs"]["latent_image"], [up, 0], name)
            self.assertEqual(wf[_one(wf, "VAEDecode")]["inputs"]["samples"],
                             [s2, 0], name)

    def test_both_passes_carry_the_prompt_not_a_fixed_character(self):
        """两段都读节点 4（正向）/ 8（负向）——两段都真的在跑同一段提示词。"""
        for name in CHANNELS:
            wf = _load(name)
            for s in (_stage1(wf), _stage2(wf)):
                self.assertEqual(wf[s]["inputs"]["positive"], ["4", 0], name)
                self.assertEqual(wf[s]["inputs"]["negative"], ["8", 0], name)

    def test_first_pass_builds_second_pass_refines(self):
        """一段 denoise=1 从零建构，二段 denoise=0.25 只精修。

        **只锁 denoise 这个结构量**（步数/CFG/一段采样器都是用户随手调的旋钮）。
        """
        for name in CHANNELS:
            wf = _load(name)
            d1 = wf[_stage1(wf)]["inputs"]["denoise"]
            d2 = wf[_stage2(wf)]["inputs"]["denoise"]
            self.assertEqual(d1, 1, name)
            self.assertEqual(d2, 0.25, name)
            self.assertLess(d2, d1, name)

    def test_second_pass_is_deterministic(self):
        """二段必须是确定性采样器 `euler` + `simple`。

        denoise 只有 0.25、是在既有 latent 上补细节；用 SDE 系（`er_sde`）
        会把已经干净的图重新注入噪声——表现为头发糊、蕾丝融、手指断。
        **一段不锁**：它 denoise=1.0 从零建构图，用什么都行。
        """
        for name in CHANNELS:
            wf = _load(name)
            s2 = wf[_stage2(wf)]["inputs"]
            self.assertEqual(s2["sampler_name"], "euler", name)
            self.assertEqual(s2["scheduler"], "simple", name)

    def test_loras_only_on_the_first_pass(self):
        """LoRA 链只挂第一段：底模 → kibro(1.0) → baka skin(0.5) → 一段采样器。

        两个硬约束：
        ① 链必须**终止在 UNETLoader**（不是凭空接一个 LoRA）；
        ② **二段走裸底模**，model 必须直接指向 UNETLoader 节点——「优化」成接
           LoRA 链尾能让 ComfyUI 少装一次模型，但二段画风会跟着变，用户否掉了。
        """
        for name in CHANNELS:
            wf = _load(name)
            base_id, chain = _lora_chain(wf)
            self.assertEqual(wf[base_id]["class_type"], "UNETLoader", name)
            self.assertEqual(len(chain), 2, name)
            by_name = {fn: st for _, fn, st in chain}
            self.assertEqual(len(by_name), 2, "%s 的 LoRA 重名了" % name)
            kibro = [st for fn, st in by_name.items() if "kibro" in fn]
            baka = [st for fn, st in by_name.items() if "baka" in fn]
            self.assertEqual(kibro, [1], name)
            self.assertEqual(baka, [0.5], name)
            # 二段不接 LoRA：它的 model 源节点必须是底模装载器
            s2_model = wf[_stage2(wf)]["inputs"]["model"][0]
            self.assertEqual(wf[s2_model]["class_type"], "UNETLoader", name)

    def test_clip_does_not_go_through_lora(self):
        """CLIP 由 `CLIPLoader(6)` 单独喂，**不经过 LoRA**。

        `LoraLoaderModelOnly` 根本没有 clip 输出槽，接到它上面会被 ComfyUI 拒。
        这条挡住「照抄 SDXL 那套把 clip 也串进 LoRA」。
        """
        for name in CHANNELS:
            wf = _load(name)
            clip_id = _one(wf, "CLIPLoader")
            self.assertEqual(wf[clip_id]["inputs"]["clip_name"],
                             "qwen_3_06b_base.safetensors", name)
            for enc in ("4", "8"):
                self.assertEqual(wf[enc]["inputs"]["clip"], [clip_id, 0], name)

    def test_output_is_a_flat_anima_prefix(self):
        """`SaveImage` 前缀必须是 `Anima`——**不能带 `/`**。

        带 `/` 会被 ComfyUI 当成子目录，机器人回传路径时对不上输出目录。
        """
        for name in CHANNELS:
            wf = _load(name)
            img = wf[_one(wf, "SaveImage")]
            self.assertEqual(img["inputs"]["filename_prefix"], "Anima", name)
            self.assertNotIn("/", img["inputs"]["filename_prefix"], name)

    def test_upscale_factor_is_capped(self):
        """放大倍率封顶 1.1×——`scale_by` 上去是平方级的显存和耗时。

        本机（RTX 5070 12GB + 16GB）两段要先后装两块底模，没余量。
        """
        for name in CHANNELS:
            wf = _load(name)
            up = wf[_upscale(wf)]
            self.assertEqual(up["inputs"]["upscale_method"], "nearest-exact", name)
            self.assertLessEqual(up["inputs"]["scale_by"], 1.1, name)


class WorkflowIntegrityTest(unittest.TestCase):
    """结构性体检——工作流得是「能提交」的图，不只是字段齐全。"""

    def test_no_custom_nodes(self):
        for name in CHANNELS:
            wf = _load(name)
            used = {n.get("class_type") for n in wf.values()}
            self.assertTrue(used <= BUILTIN_NODES,
                            "%s 混进了非内建节点：%r" % (name, used - BUILTIN_NODES))

    def test_every_link_points_at_an_existing_node(self):
        """任何 `[node_id, slot]` 连线都得指到真实存在的节点上。

        手改 workflow.json（尤其换底模节点）时最容易留下的就是悬空连线——
        ComfyUI 提交时才报错，那已经太晚了。
        """
        for name in CHANNELS:
            wf = _load(name)
            for nid, node in wf.items():
                for key, val in node.get("inputs", {}).items():
                    if (isinstance(val, list) and len(val) == 2
                            and isinstance(val[0], str)):
                        self.assertIn(val[0], wf,
                                      "%s 节点 %s.%s 指向不存在的节点 %r"
                                      % (name, nid, key, val[0]))


# ─── 每渠道的底模组合（真正的差异点）────────────────────────────────

class BaseModelTest(unittest.TestCase):
    """底模组合 = 画风。换了就是换了渠道，必须被人看见。"""

    def test_stage_bases_match_the_declared_combo(self):
        for name, (base1, base2, _, _, _) in CHANNELS.items():
            wf = _load(name)
            got1 = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
            got2 = _base_file(wf, wf[_stage2(wf)]["inputs"]["model"])
            self.assertTrue(got1 and got1.startswith(base1),
                            "%s 一段底模：期望 %s*，实际 %r" % (name, base1, got1))
            self.assertTrue(got2 and got2.startswith(base2),
                            "%s 二段底模：期望 %s*，实际 %r" % (name, base2, got2))

    def test_soft_and_gloss_are_the_same_pair_reversed(self):
        """`anima_soft` = realskin→reality；`anima_gloss` = reality→realskin。

        这就是「两个渠道其实是同一对底模换个顺序」这件事的锁——用户原来的
        `anime2.json` 就是这个组合，`anima_soft` 是把它反过来。
        """
        soft = CHANNELS["anima_soft"]
        gloss = CHANNELS["anima_gloss"]
        self.assertEqual((soft[0], soft[1]), (gloss[1], gloss[0]))

    def test_clear_and_soft_share_the_first_stage_base(self):
        """`anima_clear` 和 `anima_soft` **第一段底模相同**，只差第二段。

        所以它俩出图很像——这也是「默认渠道在它俩之间换」几乎零成本的原因，
        以及为什么 skill.md 里反复写「拿不准就用默认」。
        """
        self.assertEqual(CHANNELS["anima_clear"][0], CHANNELS["anima_soft"][0])
        self.assertNotEqual(CHANNELS["anima_clear"][1], CHANNELS["anima_soft"][1])

    def test_clear_reuses_one_base_for_both_passes(self):
        """`anima_clear` 两段是**同一块** realskin——所以它只有一块底模装载器。

        同文件不会重复吃显存（ComfyUI 的 `model_management` 按 model 对象缓存），
        所以这是零成本的；但它确实是四个里唯一「单底模」的。
        """
        wf = _load("anima_clear")
        self.assertEqual(len(_all(wf, "UNETLoader")), 1)
        s1_base = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
        s2_base = _base_file(wf, wf[_stage2(wf)]["inputs"]["model"])
        self.assertEqual(s1_base, s2_base)
        # 二段直接指向节点 5（那段底模装载器本身），没有第二块
        self.assertEqual(wf[_stage2(wf)]["inputs"]["model"],
                         [_one(wf, "UNETLoader"), 0])

    def test_the_other_three_have_two_loaders(self):
        for name in ("anima_soft", "anima_gloss", "anima_curvy"):
            self.assertEqual(len(_all(_load(name), "UNETLoader")), 2, name)


# ─── 分辨率 / 输出尺寸 ─────────────────────────────────────────────

class ResolutionTest(unittest.TestCase):
    """**安全锁**：分辨率是独立杠杆，别往上调。"""

    def test_canvas_matches_the_declared_size(self):
        """2026-09-27 调到 1024×1536 后，单张图就把整机拖到黑屏关机。

        728×1024 / 768×1024 是实测的安全档。想调高先读 `skills/anima_*/skill.md`
        里那段警告，别直接改这些数。
        """
        for name, (_, _, w, h, _) in CHANNELS.items():
            latent = _load(name)[_one(_load(name), "EmptyLatentImage")]["inputs"]
            self.assertEqual((latent["width"], latent["height"]), (w, h), name)

    # 渠道 → 实际输出尺寸（像素）
    OUTPUT = {
        "anima_soft": (728, 1024),
        "anima_gloss": (848, 1128),
        "anima_curvy": (728, 1024),
        "anima_clear": (728, 1024),
    }

    def test_output_size_is_the_canvas_times_the_upscale(self):
        """实际输出 = 画布 ÷ 8（→ latent）→ `round()` → × scale_by → × 8。

        ComfyUI 的 `LatentUpscaleBy` 先按 8 折成 latent 再放大（`nodes.py:1393`）。
        只有 `anima_gloss` 用 1.1×：768×1024 → 96×128 → `round(105.6)=106`、
        `round(140.8)=141` → **848×1128**。其余三个 `scale_by=1`，输出 = 画布。
        """
        for name, (_, _, w, h, scale) in CHANNELS.items():
            got = (round(w / 8 * scale) * 8, round(h / 8 * scale) * 8)
            self.assertEqual(got, self.OUTPUT[name],
                             "%s 输出尺寸：期望 %r，按公式算得 %r"
                             % (name, self.OUTPUT[name], got))


# ─── 提示词模板 ────────────────────────────────────────────────────

class PromptTemplateTest(unittest.TestCase):
    """节点 4 必须是**可代入的模板**，不能是写死的角色。"""

    def test_positive_is_the_kibro_template(self):
        """模板恒为 `@kibro, __MULTI_PROMPTS__`。

        `@kibro` 是 okitatsuki LoRA 的触发词，**不能丢**——LoRA 文件元数据
        `ss_tag_frequency` 里它出现 165/165 次（训练集每张图都带）。

        这个坑踩过多次：把用户在 ComfyUI 里调好的工作流搬进 skills 时，节点 4
        存的是**那张图当时的完整提示词**（几百上千字）。`generate_image` 的机制
        是「把 `__MULTI_PROMPTS__` 换成模型给的提示词」——那串字里没有占位符，
        于是模型传什么都被原样丢弃，连着画好几张都是同一个角色。**每次从
        ComfyUI 导工作流都会带上这个坑，所以这条锁必须一直在。**
        """
        for name in CHANNELS:
            wf = _load(name)
            self.assertEqual(wf["4"]["inputs"]["text"],
                             "@kibro, __MULTI_PROMPTS__", name)

    def test_negative_is_the_shared_quality_string(self):
        for name in CHANNELS:
            wf = _load(name)
            neg = wf["8"]["inputs"]["text"]
            self.assertIn("worst quality", neg, name)
            self.assertNotIn("__MULTI_PROMPTS__", neg, name)

    def test_seeds_stay_placeholders(self):
        """两个 KSampler 的 seed 都必须是裸 `__SEED__` 占位符。

        （改节点 4 时踩过：用 `json.loads(replace('__SEED__','0'))` 读进来再
        `json.dumps` 写回，占位符被永久变成了 0 —— 每张图都一模一样。所以改成
        字符串级替换，并加这条锁。写死成数字等于每张图同一个种子。）
        """
        for name in CHANNELS:
            self.assertEqual(_raw(name).count("__SEED__"), 2, name)

    def test_no_character_placeholder_anywhere(self):
        """`__CHARACTER__` 随角色底模机制一起下线了，工作流里不该再有。"""
        for name in CHANNELS:
            self.assertNotIn("__CHARACTER__", _raw(name), name)
            self.assertNotIn("character.txt",
                             os.listdir(os.path.join(SKILLS, name)), name)


# ─── 可见性 / 默认渠道 ─────────────────────────────────────────────

class VisibilityTest(unittest.TestCase):
    """QQ 机器人得能看见四个渠道，否则默认渠道也传不进来。"""

    def test_qq_whitelist_includes_all_four(self):
        from app import agents
        for name in CHANNELS:
            self.assertTrue(agents.allows_skill("qq", name), name)

    def test_default_channel_constant_is_the_declared_one(self):
        """不点名时的默认渠道恒为 `DEFAULT_CHANNEL`（当前 = `anima_clear`）。

        signature 的 `skill` 默认值必须是 None——`execute_tool` 是 `fn(**args)`，
        只有「模型压根没传 skill」才会落到默认值，靠它才分得开「没点名」和
        「点名了默认渠道」。
        """
        import inspect
        from app.tools.normal.generate_image import (
            _generate_image, T2I_DEFAULT_SKILL)
        self.assertEqual(T2I_DEFAULT_SKILL, DEFAULT_CHANNEL)
        self.assertIsNotNone(load_skill(T2I_DEFAULT_SKILL))
        self.assertIsNone(inspect.signature(_generate_image)
                          .parameters["skill"].default)

    def test_skill_list_marks_exactly_one_channel_as_default(self):
        """技能列表里**恰好一个**动漫渠道自称「默认」，且那个是 `DEFAULT_CHANNEL`。

        这条同时钉住两件事：① skill.md 的标题写了「默认」；② 只有那一个写了。
        「默认」这两个字**纯粹是从 skill.md 标题读出来的**——
        `agent_prompt._build_skill_list` 没有任何判定逻辑，所以改默认渠道
        **必须手改 skill.md 的标题**（漏了这条就会有两个/零个自称默认）。

        2026-10-06 瘦身：16 个生图渠道在技能列表里被**折叠成一行**（原先每个
        渠道一行、共 433 token，现约 162 token）。折叠行形如
        `- **生图渠道（16 个）**: anima_clear, anima_curvy, ... —— 名字 = 画风 × 尺寸`。
        所以这里改成「折叠行恰好一行、含全部渠道名、有且只有一处『默认』」。
        """
        from app.agent_prompt import _build_skill_list
        listing = _build_skill_list("qq")
        lines = [l for l in listing.splitlines()
                 if any(n in l for n in CHANNELS) and "生图渠道" in l]
        self.assertEqual(len(lines), 1,
                         "16 个生图渠道应折叠成 1 行，实际 %d 行：%r"
                         % (len(lines), lines))
        folded = lines[0]
        for name in CHANNELS:
            self.assertIn(name, folded, "折叠行里缺了渠道 %s" % name)
        # 折叠行末尾统一注明「怎么选见 generate_image 工具说明」——默认渠道
        # 只在工具描述里点明（见下一条测试），这里只是不再逐渠道称「默认」。
        self.assertIn("generate_image", folded)

    def test_tool_description_names_the_families_not_every_channel(self):
        """工具描述只列**画风 / 尺寸两维**，不再逐渠道枚举（2026-10-06 瘦身）。

        原先描述里把 16 个渠道名全写一遍（约 1400 token），现在压成
        「共 16 个 = 4 画风 × 4 尺寸档」，具体名字靠 skill 列表那行给出。
        `anima` 得用词边界匹配——它是 `anima_soft` / `anima_gloss` 的前缀。
        """
        import re
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        # 四个画风的后缀名要点到，否则模型拼不出渠道名
        for style in HD_STYLES:
            self.assertIn(style, desc, "描述里缺了画风 %s" % style)
        for prefix in ("hd_fast_", "hd_2_", "hd_3_"):
            self.assertIn(prefix, desc, "描述里缺了尺寸档 %s" % prefix)
        # 「anima 线条」是 `anima_lines` 的中文名（2026-10-27 加），不是老渠道
        # `anima`。先把中文名换成渠道名再查，否则会被这条误伤。
        self.assertIsNone(re.search(r"\banima\b", desc.replace("anima 线条", "anima_lines")),
                          "描述里还留着裸的旧渠道名 anima")
        for name in ("anima_realskin", "anima_2"):
            self.assertNotIn(name, desc, "描述里还留着老渠道 %s" % name)
        self.assertIn(DEFAULT_CHANNEL,
                      tool["parameters"]["properties"]["skill"]["description"])


class DefaultChannelTest(unittest.TestCase):
    """默认渠道是**唯一真相源**——凡是话术里提到它的地方都必须跟着走。

    ## 这条锁为什么必须存在

    默认渠道在本项目换过**三次**（`anima` → `anima_realskin` → `anima_soft`
    → `anima_clear`），**每一次都有写死名字的地方漏掉**。最阴的一次是
    `generate_image` 里那两句**拒收话术**：

        "直接改用默认的 anima_realskin 重画（prompt 改写成 anima 的标签式英文写法）"

    —— 它们是**字符串**，按代码 grep 搜不到、测试也没覆盖，于是渠道归档之后
    这句话还挂在代码里好几天，模型会照着它去点名一个不存在的渠道。
    现在话术改成 `+ T2I_DEFAULT_SKILL +` 拼接，本类负责钉住「别再写回字面量」。

    ## 换默认渠道时要改的清单（改完跑本类 + 全量）

    `app/tools/normal/generate_image.py`（常量 + 工具描述 + `skill` 参数说明）、
    `app/tools/normal/comfy_workflow.py`（两个函数的默认参数 + 两处参数说明）、
    `app/agent_prompt.py`（`_TOOL_HINTS` 的渠道那行）、
    4 个 `skills/anima_*/skill.md` 的标题与渠道表。
    """

    def test_tool_description_names_exactly_the_current_default(self):
        """描述里要提当前默认，且**不许把别的渠道标成「默认」**。

        「别的渠道（默认）」这种串台写法比漏写更糟——模型会照它去传 skill。
        """
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        self.assertIn(DEFAULT_CHANNEL, desc)
        for other in CHANNELS:
            if other != DEFAULT_CHANNEL:
                self.assertNotIn(other + "（默认）", desc,
                                 "描述里把 %s 也标成了默认" % other)

    def test_skill_param_description_names_the_current_default(self):
        from app.tools.normal.generate_image import tool
        prop = tool["parameters"]["properties"]["skill"]["description"]
        self.assertIn(DEFAULT_CHANNEL, prop)
        for other in CHANNELS:
            if other != DEFAULT_CHANNEL:
                self.assertNotIn(other + "（默认", prop,
                                 "参数说明里把 %s 也标成了默认" % other)

    def test_comfy_workflow_defaults_follow_the_default_channel(self):
        """`get_workflow` / `update_workflow` 的默认 `skill` 也得跟着走。

        这里踩过一次：默认值曾经写死 `image_gen_v1`，SD 渠道归档之后
        **不传 skill 直接抛「没有 workflow.json」**——工具看起来像坏了。
        """
        import inspect
        from app.tools.normal.comfy_workflow import get_workflow, update_workflow
        for fn in (get_workflow, update_workflow):
            self.assertEqual(inspect.signature(fn).parameters["skill"].default,
                             DEFAULT_CHANNEL, fn.__name__)

    def test_refusal_messages_are_actionable_and_leak_no_retired_channel(self):
        """两句**拒收话术**都得给出路，且不许出现已归档的渠道名。

        ① 垫图被拒的那句（点到了不给垫图的档，如 `hd_3_*`）：要让模型知道
           「去掉 source_image 按文生图重来」，或换一个支持垫图的档。
           —— 这里**不要求**它指到默认渠道：用户点名 hd_3 时把他往 anima_clear
           引是降级，正确出路是「同一个渠道别垫图」或「换到 hd_2 / hd_fast」。
        ② 停用渠道那句：必须指到**当前**默认渠道。
           2026-10-01 起真配置里**已经没有停用渠道**（全部解封），所以这里
           **显式 patch** 一份停用名单来验机制，不再依赖真配置。

        两句都拦在**任何网络调用之前**（垫图那句只读一次本地 skill 文件），
        所以这里能直接调，不需要 mock ComfyUI。
        """
        from app.tools.normal import generate_image as gi

        with mock.patch.object(gi, "DISABLED_IMAGE_SKILLS", ["krea2"]), \
                mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None):
            i2i = gi._generate_image(prompt="x", skill="hd_3_clear",
                                     source_image="1")
            off = gi._generate_image(prompt="x", skill="krea2")

        self.assertIn("不支持图生图", i2i)            # 确实是那句拒收
        self.assertIn("source_image", i2i)          # 且给出了路：去掉它
        self.assertIn("停用", off)                   # 确实是那句拒收
        self.assertIn(DEFAULT_CHANNEL, off, "停用渠道拒收话术没指到当前默认渠道")

        # 历史渠道名一个都不许出现在话术里（它们已经不在 skills/ 了）
        for msg in (i2i, off):
            for retired in RETIRED:
                self.assertNotIn(retired + " ", msg,
                                 "拒收话术里还留着已归档的渠道名 %s" % retired)

    def test_all_four_docs_agree_on_which_channel_is_default(self):
        """4 个 skill.md 的渠道表要**口径一致**：只有默认那个标「默认」。"""
        for name in CHANNELS:
            with open(os.path.join(SKILLS, name, "skill.md"), encoding="utf-8") as f:
                first = [l for l in f.read().splitlines() if l.startswith("# ")][0]
            if name == DEFAULT_CHANNEL:
                self.assertIn("默认", first,
                              "%s 的 skill.md 标题没标「默认渠道」：%r" % (name, first))
            else:
                self.assertNotIn("默认渠道", first,
                                 "%s 的 skill.md 标题还自称「默认渠道」：%r"
                                 % (name, first))


class SkillDocTest(unittest.TestCase):
    """每个渠道的 skill.md 得指到**现在还在**的测试文件。"""

    def test_docs_point_at_this_test_module(self):
        for name in CHANNELS:
            path = os.path.join(SKILLS, name, "skill.md")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("tests.test_image_channels", text,
                          "%s 的 skill.md 没指到本测试文件" % name)
            self.assertNotIn("test_image_anima", text,
                             "%s 的 skill.md 还在指已归档的测试" % name)
            self.assertNotIn("test_image_sd", text, name)


# ─── 12 个高清渠道（3 档 × 4 画风）──────────────────────────────────

class HdChannelTest(unittest.TestCase):
    """12 个高清渠道的架构锁。

    2026-10-01 由 `_make_hd_channels.py` 从「尺寸骨架 + 画风底模组合」展开生成。
    它们跟 4 个常规 anima 渠道**共用同一套两段采样骨架**——只是画布更大、
    底模按画风换、一段采样器 / 二段步数按档位换。架构断言基本照搬上面的
    `SharedSkeletonTest` / `BaseModelTest`，只是画布 / 放大倍率 / 采样器按档位走。
    """

    def test_all_twelve_exist_and_nothing_else(self):
        """恰好这 12 个 hd_* 渠道；多一个 / 少一个都说明生成脚本跑歪了。"""
        found = sorted(s for s in list_skills() if s.startswith("hd_"))
        self.assertEqual(found, sorted(HD_CHANNELS),
                         "高清渠道集合变了——重跑 _make_hd_channels.py 了吗？")

    def test_each_is_a_scannable_image_skill(self):
        for name in HD_CHANNELS:
            data = load_skill(name)
            self.assertIsNotNone(data, name)
            self.assertEqual(data["kind"], "生图", name)
            self.assertIsNotNone(data["workflow"], name)

    def test_qq_whitelist_includes_all_twelve(self):
        """QQ 机器人必须能看见这 12 个渠道，否则默认渠道传不进来、也点不到。

        这条直接钉住 `agents/qq/agent.json` 的 skills 白名单——**加高清渠道时
        忘了把它写进白名单**是这类改动最容易踩的坑（模型描述里写了 16 个，
        白名单却只有 4 个，结果点名 hd_* 直接被 `allows_skill` 拒）。
        """
        from app import agents
        for name in HD_CHANNELS:
            self.assertTrue(agents.allows_skill("qq", name), name)

    def test_skeleton_is_the_shared_two_stage(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            self.assertEqual(len(_all(wf, "KSampler")), 2, name)
            self.assertEqual(len(_all(wf, "LatentUpscaleBy")), 1, name)
            self.assertEqual(len(_all(wf, "VAEDecode")), 1, name)
            self.assertEqual(len(_all(wf, "SaveImage")), 1, name)
            self.assertEqual(len(_all(wf, "UNETLoader")), 2, name)
            self.assertEqual(len(_all(wf, "LoraLoaderModelOnly")), 2, name)
            self.assertEqual(len(_all(wf, "CLIPLoader")), 1, name)
            self.assertEqual(len(_all(wf, "EmptyLatentImage")), 1, name)

    def test_topology_stage1_upscale_stage2_decode(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            s1, s2, up = _stage1(wf), _stage2(wf), _upscale(wf)
            self.assertEqual(wf[up]["inputs"]["samples"], [s1, 0], name)
            self.assertEqual(wf[s2]["inputs"]["latent_image"], [up, 0], name)
            self.assertEqual(wf[_one(wf, "VAEDecode")]["inputs"]["samples"],
                             [s2, 0], name)

    def test_both_passes_read_the_prompt_template(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            for s in (_stage1(wf), _stage2(wf)):
                self.assertEqual(wf[s]["inputs"]["positive"], ["4", 0], name)
                self.assertEqual(wf[s]["inputs"]["negative"], ["8", 0], name)

    def test_first_pass_builds_second_pass_refines(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            d1 = wf[_stage1(wf)]["inputs"]["denoise"]
            d2 = wf[_stage2(wf)]["inputs"]["denoise"]
            self.assertEqual(d1, 1, name)
            self.assertEqual(d2, 0.25, name)
            self.assertLess(d2, d1, name)

    def test_second_pass_is_deterministic(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            s2 = wf[_stage2(wf)]["inputs"]
            self.assertEqual(s2["sampler_name"], "euler", name)
            self.assertEqual(s2["scheduler"], "simple", name)

    def test_loras_only_on_the_first_pass(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            base_id, chain = _lora_chain(wf)
            self.assertEqual(wf[base_id]["class_type"], "UNETLoader", name)
            self.assertEqual(len(chain), 2, name)
            by_name = {fn: st for _, fn, st in chain}
            self.assertEqual(len(by_name), 2, name)
            kibro = [st for fn, st in by_name.items() if "kibro" in fn]
            baka = [st for fn, st in by_name.items() if "baka" in fn]
            self.assertEqual(kibro, [1], name)
            self.assertEqual(baka, [0.5], name)
            # 二段不接 LoRA：它的 model 源节点必须是底模装载器
            s2_model = wf[_stage2(wf)]["inputs"]["model"][0]
            self.assertEqual(wf[s2_model]["class_type"], "UNETLoader", name)

    def test_clip_does_not_go_through_lora(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            clip_id = _one(wf, "CLIPLoader")
            self.assertEqual(wf[clip_id]["inputs"]["clip_name"],
                             "qwen_3_06b_base.safetensors", name)
            for enc in ("4", "8"):
                self.assertEqual(wf[enc]["inputs"]["clip"], [clip_id, 0], name)

    def test_base_combos_match_the_style(self):
        """高清渠道的画风 = 两段底模组合，跟同画风的常规渠道是同一套组合。"""
        for name in HD_CHANNELS:
            tier, style = name.split("_")[1], name.split("_")[2]
            base1, base2 = HD_STYLES[style]
            wf = _load(name)
            got1 = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
            got2 = _base_file(wf, wf[_stage2(wf)]["inputs"]["model"])
            self.assertTrue(got1 and got1.startswith(base1),
                            "%s 一段底模：期望 %s*，实际 %r" % (name, base1, got1))
            self.assertTrue(got2 and got2.startswith(base2),
                            "%s 二段底模：期望 %s*，实际 %r" % (name, base2, got2))

    def test_resolution_matches_the_tier(self):
        """画布恒为 1024×1536，放大倍率按档位走，输出 = 画布 × scale_by × 像素超分。

        这条锁住「别把高清渠道的画布 / 放大倍率调歪」——它们比常规渠道重得多，
        画布一旦往上调就会重演 2026-09-27 把整机拖黑屏的事故。
        """
        for name in HD_CHANNELS:
            tier = name.split("_")[1]
            cw, ch, scale, ow, oh, _, _, _ = HD_TIERS[tier]
            factor = HD_PIXEL_UPSCALE[tier]
            wf = _load(name)
            latent = wf[_one(wf, "EmptyLatentImage")]["inputs"]
            self.assertEqual((latent["width"], latent["height"]), (cw, ch), name)
            up = wf[_upscale(wf)]
            self.assertEqual(up["inputs"]["upscale_method"], "nearest-exact", name)
            self.assertAlmostEqual(up["inputs"]["scale_by"], scale, msg=name)
            got = (round(cw / 8 * scale) * 8 * factor,
                   round(ch / 8 * scale) * 8 * factor)
            self.assertEqual(got, (ow, oh),
                             "%s 输出：期望 %r，按公式算得 %r" % (name, (ow, oh), got))

    def test_stage1_sampler_and_steps_match_the_tier(self):
        for name in HD_CHANNELS:
            tier = name.split("_")[1]
            _, _, _, _, _, samp1, st1, st2 = HD_TIERS[tier]
            wf = _load(name)
            s1 = wf[_stage1(wf)]["inputs"]
            self.assertEqual(s1["sampler_name"], samp1, name)
            self.assertEqual(s1["steps"], st1, name)
            self.assertEqual(wf[_stage2(wf)]["inputs"]["steps"], st2, name)

    def test_output_prefix_is_flat_anima(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            img = wf[_one(wf, "SaveImage")]
            self.assertEqual(img["inputs"]["filename_prefix"], "Anima", name)
            self.assertNotIn("/", img["inputs"]["filename_prefix"], name)

    def test_no_custom_nodes(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            used = {n.get("class_type") for n in wf.values()}
            self.assertTrue(used <= BUILTIN_NODES,
                            "%s 混进了非内建节点：%r" % (name, used - BUILTIN_NODES))

    def test_every_link_points_at_an_existing_node(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            for nid, node in wf.items():
                for key, val in node.get("inputs", {}).items():
                    if (isinstance(val, list) and len(val) == 2
                            and isinstance(val[0], str)):
                        self.assertIn(val[0], wf,
                                      "%s 节点 %s.%s 指向不存在的节点 %r"
                                      % (name, nid, key, val[0]))

    def test_prompt_template_and_seeds(self):
        for name in HD_CHANNELS:
            wf = _load(name)
            self.assertEqual(wf["4"]["inputs"]["text"],
                             "@kibro, __MULTI_PROMPTS__", name)
            neg = wf["8"]["inputs"]["text"]
            self.assertIn("worst quality", neg, name)
            self.assertNotIn("__MULTI_PROMPTS__", neg, name)
            self.assertEqual(_raw(name).count("__SEED__"), 2, name)
            self.assertNotIn("__CHARACTER__", _raw(name), name)

    def test_skill_md_is_accurate_and_generated(self):
        """每个 hd 渠道的 skill.md 得指到本渠道、列出正确的两段底模、
        且声明是生成脚本产物（别手改 workflow.json）。"""
        for name in HD_CHANNELS:
            tier, style = name.split("_")[1], name.split("_")[2]
            base1, base2 = HD_STYLES[style]
            path = os.path.join(SKILLS, name, "skill.md")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            first = [l for l in text.splitlines() if l.startswith("# ")][0]
            self.assertTrue(first.startswith("# " + name),
                            "%s 的 skill.md 标题没以渠道名开头：%r" % (name, first))
            self.assertIn(base1, text, "%s 的 skill.md 没列一段底模 %s" % (name, base1))
            self.assertIn(base2, text, "%s 的 skill.md 没列二段底模 %s" % (name, base2))
            # 四档是 `_make_hd4_channel.py` 从三档复制出来的，生成脚本不是同一个
            script = "_make_hd4_channel.py" if tier == "4" else "_make_hd_channels.py"
            self.assertIn(script, text,
                          "%s 的 skill.md 没说明是生成脚本产物" % name)

    def test_tool_description_covers_all_twenty_three(self):
        """工具描述要写全 23 个渠道（16 anima 系 + vivid + miao + anima_lines）。

        2026-10-06 私有化瘦身：这段描述从 1973 token 压到约 550，措辞由
        「16 个动漫渠道」变成「共 16 个 = 4 画风 × 4 尺寸档」。同时 qwen /
        krea2 / SD / nai 等非动漫渠道的说明整体删除——小小怪只有 anima 一族。
        2026-10-23 加 `vivid`（SDXL 单段）+ `miao`（SDXL 皮肤质感）后变 18 个。
        2026-10-26 加第四档 `hd_4_*`（像素域 3× 超分）后变 22 个。
        2026-10-27 加 `anima_lines` 后变 23 个：anima 系仍是 16 个，
        所以「16 个」和「23 个」**都要在**。
        """
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        self.assertIn("23 个", desc)
        self.assertIn("16 个", desc)     # anima 系那 16 个
        self.assertIn("4 画风", desc)
        for prefix in ("hd_fast_", "hd_2_", "hd_3_", "hd_4_"):
            self.assertIn(prefix, desc, "描述里没提到档位 %s" % prefix)
        self.assertIn(DEFAULT_CHANNEL, desc)
        for extra in ("vivid", "miao", "anima_lines"):
            self.assertIn(extra, desc, "描述里没提新渠道 %s" % extra)
            self.assertIn(extra,
                          tool["parameters"]["properties"]["skill"]["description"])
        # 已下线的渠道名不该再出现在描述里（不再给模型任何选择余地）
        for gone in ("qwen", "krea2", "nai"):
            self.assertNotIn(gone, desc, "描述里还残留已下线渠道 %s" % gone)


class VividChannelTest(unittest.TestCase):
    """`vivid`：第 17 个渠道，**SDXL 单段**，跟 anima 一族不是同一套骨架。

    2026-10-23 用户给的 `v90-saturation-contrast-line` 工作流 + 指定的画师串前缀。
    它跟 anima 的差别大到「按 anima 的假设去写断言」会全错（没有二段、没有
    LatentUpscaleBy、底模是 CheckpointLoaderSimple 不是 UNETLoader），
    所以单独一组锁。

    这组锁的重点不是「参数好不好看」，而是**三个会让画风整体跑偏的坑**：
    ① LoRA 必须是 `_XL` 版（SD1.5 版挂 SDXL = 等于没挂）；
    ② 正向提示词必须保留画师串前缀（那是画风的全部来源）；
    ③ filename_prefix 不能带 `/`（带了图就取不回来，群里收不到）。
    """

    PREFIX_MARKS = ("tianliang duohe fangdongye", "ciloranko", "noyu",
                    "ningen mame", "kedama_milk", "deadflow", "fkey",
                    "wlop", "year 2023", "disheveled hair",
                    "photo background", "nekoda_(maoda)")
    XL_LORAS = ("add_saturation_XL.safetensors",
                "add_contrast_XL.safetensors",
                "add_outline_XL.safetensors")
    # 用户 ComfyUI 文件里写的是这三个 **SD1.5** 版——挂到 SDXL 上等于没挂。
    SD15_LORAS = ("add_saturation.safetensors",
                  "hotarucontrast_v100.safetensors",
                  "FZB_line_weights.safetensors")

    def test_is_a_scannable_image_skill(self):
        data = load_skill("vivid")
        self.assertIsNotNone(data, "vivid 加载不到")
        self.assertEqual(data["kind"], "生图")
        self.assertIsNotNone(data["workflow"])

    def test_single_stage_sdxl_structure(self):
        """一个采样器、没有放大节点、底模走 CheckpointLoaderSimple。"""
        wf = _load("vivid")
        self.assertEqual(len(_all(wf, "KSampler")), 1, "vivid 是单段，只该有一个 KSampler")
        self.assertEqual(_all(wf, "LatentUpscaleBy"), [], "vivid 不该有放大节点")
        self.assertEqual(_all(wf, "UNETLoader"), [], "SDXL 走 Checkpoint，不该有 UNETLoader")
        base = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
        self.assertEqual(base, "unholyDesireMixSinister_v90.safetensors")

    def test_three_lora_are_the_xl_versions(self):
        """三个 LoRA 必须是 `_XL` 版——SD1.5 版挂 SDXL 上**等于没挂**。"""
        wf = _load("vivid")
        _, chain = _lora_chain(wf)
        names = sorted(c[1] for c in chain)
        self.assertEqual(names, sorted(self.XL_LORAS))
        for bad in self.SD15_LORAS:
            self.assertNotIn(bad, names, "退回 SD1.5 版 LoRA 了，画风会整个变掉")

    def test_lora_strengths_match_the_users_file(self):
        wf = _load("vivid")
        _, chain = _lora_chain(wf)
        self.assertEqual(len(chain), 3)
        for _, name, strength in chain:
            self.assertAlmostEqual(strength, 0.5, msg=name)

    def test_positive_keeps_the_artist_prefix(self):
        """正向 = **画师串前缀 + `__MULTI_PROMPTS__`**，前缀一个字都不能少。

        那串画师串就是本渠道画风的**全部来源**（用户明确要求「默认带这个前缀」）。
        删掉 → 出图退化成裸 v90，跟渠道名对不上。
        """
        wf = _load("vivid")
        pos = wf[wf[_stage1(wf)]["inputs"]["positive"][0]]["inputs"]["text"]
        self.assertTrue(pos.endswith("__MULTI_PROMPTS__"),
                        "模板末尾必须是 __MULTI_PROMPTS__，否则模型传的词会被丢掉")
        for mark in self.PREFIX_MARKS:
            self.assertIn(mark, pos, "画师串前缀里缺了 %r" % mark)

    def test_params_match_the_users_file(self):
        """24 步 / CFG 7 / dpmpp_2m + karras / 768×1024 —— 照抄用户那份工作流。"""
        wf = _load("vivid")
        s = wf[_stage1(wf)]["inputs"]
        self.assertEqual(s["steps"], 24)
        self.assertEqual(s["cfg"], 7)
        self.assertEqual(s["sampler_name"], "dpmpp_2m")
        self.assertEqual(s["scheduler"], "karras")
        self.assertEqual(s["denoise"], 1)
        latent = wf[_one(wf, "EmptyLatentImage")]["inputs"]
        self.assertEqual((latent["width"], latent["height"]), (768, 1024))

    def test_seed_is_a_placeholder(self):
        """`__SEED__` 必须是裸占位符，且只有一个采样器 → 只该出现 1 次。"""
        self.assertEqual(_raw("vivid").count("__SEED__"), 1)

    def test_filename_prefix_has_no_path_separator(self):
        """带 `/` 的 prefix 会把图存进 output 子目录 → `image_out` 取不回来。"""
        wf = _load("vivid")
        pfx = wf[_one(wf, "SaveImage")]["inputs"]["filename_prefix"]
        self.assertNotIn("/", pfx)
        self.assertNotIn("\\", pfx)

    def test_not_offered_for_i2i(self):
        """没有 `workflow_i2i.json`，所以**不能**进图生图白名单。"""
        from app.tools.normal.generate_image import _I2I_SKILLS
        self.assertNotIn("vivid", _I2I_SKILLS)
        self.assertFalse(os.path.exists(
            os.path.join(SKILLS, "vivid", "workflow_i2i.json")))

    def test_qq_whitelist_includes_it(self):
        """白名单不列 = 模型看不见，等于没装。"""
        from app import agents
        self.assertTrue(agents.allows_skill("qq", "vivid"))


class MiaoChannelTest(unittest.TestCase):
    """`miao`：第 18 个渠道，SDXL 皮肤质感。

    2026-10-23 用户搬来的安装包（`skills/miao_pack_20261023/`）。它比 vivid 更
    特殊——**整份工作流没有 KSampler**：采样在自定义节点
    `BatchPromptImageGenerator` 内部，正向词从 `multi_prompts` 槽进，末端还有
    一道 2x 超分。按 anima / vivid 的假设写断言会全错。

    锁的是**四类会静默跑偏**的点：
    ① 采样参数（45 步 / CFG 6 / hires 1536×2304 denoise 0.4）；
    ② 三个 LoRA 的强度（`add_contrast_XL` 是 **-1 负强度**，改符号画风就反了）；
    ③ 负面词（写死的眼妆词是「滑嫩」的一半来源，清空就没了）；
    ④ `EnvString`(节点 55) 不许回来（读 DEEPSEEK_API_KEY，没设就整个渠道报错）。
    """

    BASE = "miaomiaoRealskin_epsV13.safetensors"
    UPSCALER = "2x_Ani4Kv2_G6i2_Compact_107500.pth"
    # LoRA → 期望的 strength_model
    LORAS = {
        "add_contrast_XL.safetensors": -1,
        "add_saturation_XL.safetensors": 0.2,
        "facial expression style v2.1.safetensors": 0.8,
    }
    # 画师串（写在 base_prompt 里，不是正向词模板里）
    ARTIST_MARKS = ("tianliang_duohe_fangdongye", "ciloranko", "sho_(sho_lwlw)")

    def test_is_a_scannable_image_skill(self):
        data = load_skill("miao")
        self.assertIsNotNone(data, "miao 加载不到")
        self.assertEqual(data["kind"], "生图")
        self.assertIsNotNone(data["workflow"])

    def test_has_no_ksampler(self):
        """采样在自定义节点内部 —— 有 KSampler 反而说明同步时选错了工作流。"""
        wf = _load("miao")
        self.assertEqual(_all(wf, "KSampler"), [], "miao 不该有 KSampler")
        self.assertEqual(len(_all(wf, "BatchPromptImageGenerator")), 1)

    def test_base_and_upscaler(self):
        wf = _load("miao")
        ckpt = _one(wf, "CheckpointLoaderSimple")
        self.assertEqual(wf[ckpt]["inputs"]["ckpt_name"], self.BASE)
        up = _one(wf, "UpscaleModelLoader")
        self.assertEqual(wf[up]["inputs"]["model_name"], self.UPSCALER)
        # 超分必须真的接在 SaveImage 上游，否则等于白装
        self.assertEqual(len(_all(wf, "ImageUpscaleWithModel")), 1)

    def test_three_lora_strengths(self):
        """`add_contrast_XL` 是 **-1**（降对比）——符号反了画风就翻过来。"""
        wf = _load("miao")
        gen = wf[_one(wf, "BatchPromptImageGenerator")]["inputs"]
        nid = gen["model"][0]
        found = {}
        while wf[nid].get("class_type") in LORA_NODES:
            found[wf[nid]["inputs"]["lora_name"]] = wf[nid]["inputs"]["strength_model"]
            nid = wf[nid]["inputs"]["model"][0]
        self.assertEqual(set(found), set(self.LORAS))
        for name, want in self.LORAS.items():
            self.assertAlmostEqual(found[name], want, msg=name)

    def test_main_sampling_params(self):
        wf = _load("miao")
        s = wf[_one(wf, "BatchPromptImageGenerator")]["inputs"]
        self.assertEqual((s["width"], s["height"]), (1024, 1536))
        self.assertEqual(s["steps"], 45)
        self.assertEqual(s["cfg"], 6)
        self.assertEqual(s["sampler_name"], "dpmpp_2m")
        self.assertEqual(s["scheduler"], "karras")
        self.assertEqual(s["denoise"], 1)

    def test_hires_is_on_at_production_size(self):
        """hires 关掉的话真实细节只有 1.57MP（2026-10-09 实测 PSNR 51.2dB）。"""
        wf = _load("miao")
        s = wf[_one(wf, "BatchPromptImageGenerator")]["inputs"]
        self.assertTrue(s["enable_hires"], "hires 被关掉了——真实细节会掉到 1.57MP")
        self.assertEqual((s["hires_width"], s["hires_height"]), (1536, 2304))
        self.assertAlmostEqual(s["hires_denoise"], 0.4)
        self.assertEqual(s["hires_steps"], 20)

    def test_positive_goes_through_multi_prompts(self):
        """正向词不在 CLIPTextEncode 里，走 multi_prompts → PrimitiveStringMultiline。"""
        wf = _load("miao")
        gen = wf[_one(wf, "BatchPromptImageGenerator")]["inputs"]
        src = wf[gen["multi_prompts"][0]]
        self.assertEqual(src["class_type"], "PrimitiveStringMultiline")
        self.assertEqual(src["inputs"]["value"], "__MULTI_PROMPTS__")

    def test_base_prompt_keeps_the_artist_string(self):
        wf = _load("miao")
        bp = wf[_one(wf, "BatchPromptImageGenerator")]["inputs"]["base_prompt"]
        for mark in self.ARTIST_MARKS:
            self.assertIn(mark, bp, "画师串里缺了 %r" % mark)

    def test_negative_prompt_is_not_empty(self):
        """写死的眼妆负面词是「滑嫩」的一半来源，清空就没了。"""
        wf = _load("miao")
        neg = wf[_one(wf, "CLIPTextEncode")]["inputs"]["text"]
        for word in ("eyeliner", "eyeshadow", "realistic", "3d"):
            self.assertIn(word, neg)
        self.assertGreater(len(neg), 100)

    def test_env_string_node_stays_dropped(self):
        """节点 55 是 `EnvString`（读 DEEPSEEK_API_KEY），没接下游但没设变量就抛错。

        同步时必须带 `--drop 55`；漏了会让整个渠道报一个毫不相关的错。
        """
        wf = _load("miao")
        self.assertEqual(_all(wf, "EnvString"), [])

    def test_seed_is_a_placeholder(self):
        self.assertEqual(_raw("miao").count("__SEED__"), 1)

    def test_filename_prefix_has_no_path_separator(self):
        wf = _load("miao")
        pfx = wf[_one(wf, "SaveImage")]["inputs"]["filename_prefix"]
        self.assertNotIn("/", pfx)
        self.assertNotIn("\\", pfx)

    def test_not_offered_for_i2i(self):
        from app.tools.normal.generate_image import _I2I_SKILLS
        self.assertNotIn("miao", _I2I_SKILLS)

    def test_qq_whitelist_includes_it(self):
        from app import agents
        self.assertTrue(agents.allows_skill("qq", "miao"))

    def test_has_a_longer_timeout_than_the_global_one(self):
        """miao 实测 253s > 全局 180s —— 不放宽时限它每张都会被掐掉。

        2026-10-23 首轮冒烟就是这么失败的：跑了 193.7s 后报
        「生成超时 (180s)，这张已经中断」，看着像渠道坏了，其实是时限不够。
        """
        from app.config import IMAGE_GEN_TIMEOUT, image_timeout
        self.assertGreater(image_timeout("miao"), IMAGE_GEN_TIMEOUT,
                           "miao 的时限必须比全局长，否则必被掐")
        self.assertGreaterEqual(image_timeout("miao"), 300)
        # 别的渠道不许被顺带放宽——全局时限是「卡死别堵队列」的保险
        self.assertEqual(image_timeout("anima_clear"), IMAGE_GEN_TIMEOUT)
        self.assertEqual(image_timeout("vivid"), IMAGE_GEN_TIMEOUT)
        self.assertEqual(image_timeout(None), IMAGE_GEN_TIMEOUT)


class Hd4PixelUpscaleTest(unittest.TestCase):
    """`hd_4_*` 末端的**像素域 3× 超分**（2026-10-26）。

    ## 为什么单开一档，而不是改 `hd_3_*`

    用户原话：「要不把这个作为 4 档吧，我还没有测试这个私聊是否可以正常
    发送呢」。大图能不能过 QQ 还没验证，所以留了 `hd_3_*`（1536×2304）
    这条退路——**三档一个超分节点都不许有**，这条同样要锁。

    ## 为什么倍数从 4× 降成 3×

    4× 出 6144×9216、PNG 40~46 MB。实测 QQ 的 highway 上传在 `offset=0`
    就 `error_code=323` 硬拒，真实上限 **32 MiB**（31.88 MiB 过、32.03 MiB 挂），
    图根本到不了对方。3× 出 4608×6912、PNG 约 27 MB，才送得出去。
    **这个尺寸是「能不能送达」定下来的，不是审美选择**——别看着「四档」
    就把倍数调回去。

    ## 为什么是「4× 模型 + ×0.75」而不是直接 3×

    本机只有 4×（`4x-AnimeSharp.pth`）和 2× 两个超分模型，没有 3× 的成品。
    直接 `ImageScaleBy 3×`（纯插值、不过模型）更省时，但细节软一档。

    ## 为什么不能用 latent 放大

    先试的是把 `LatentUpscaleBy` 的 `scale_by` 从 1.5 改到 4 —— latent
    512×768 = 39 万 token，**跑了 24 分 47 秒都没出图**，两次 `/interrupt`
    都返回 200 但任务不停，最后只能强杀 ComfyUI。像素域超分不动采样
    （还是 1536×2304），实测整张 201.2 秒、PNG 27.5 MB。
    """

    CHANNELS = ["hd_4_" + s for s in HD_STYLES]

    def test_four_channels_have_the_upscale_chain(self):
        for name in self.CHANNELS:
            wf = _load(name)
            loader = _one(wf, "UpscaleModelLoader")
            self.assertEqual(wf[loader]["inputs"]["model_name"],
                             HD4_UPSCALE_MODEL, name)

    def test_save_image_consumes_the_downscaler(self):
        """链路必须是 VAEDecode → 超分 → 降采样 → SaveImage，一环都不能断。

        接成孤儿节点等于没加；跳过降采样就回到 4×（PNG 40 MB，发不出去）。
        """
        for name in self.CHANNELS:
            wf = _load(name)
            up = _one(wf, "ImageUpscaleWithModel")
            scale = _one(wf, "ImageScaleBy")
            self.assertEqual(wf[_one(wf, "SaveImage")]["inputs"]["images"][0],
                             scale, "%s：SaveImage 没吃降采样后的图" % name)
            self.assertEqual(wf[scale]["inputs"]["image"][0], up,
                             "%s：降采样没接在超分后面" % name)
            # 超分的输入必须是 VAEDecode，别接成第二个 KSampler
            self.assertEqual(wf[up]["inputs"]["image"][0], _one(wf, "VAEDecode"),
                             name)

    def test_downscale_lands_on_3x(self):
        """4× 模型 + ×0.75 = 净 3×。这个 0.75 就是「图发得出去」的那一刀。"""
        for name in self.CHANNELS:
            wf = _load(name)
            kw = wf[_one(wf, "ImageScaleBy")]["inputs"]
            self.assertAlmostEqual(kw["scale_by"], HD4_DOWNSCALE_BY, msg=name)
            self.assertEqual(kw["upscale_method"], "lanczos", name)
            self.assertAlmostEqual(HD4_MODEL_FACTOR * HD4_DOWNSCALE_BY,
                                   HD_PIXEL_UPSCALE["4"], msg=name)

    def test_model_is_4x(self):
        for name in self.CHANNELS:
            wf = _load(name)
            model = wf[_one(wf, "UpscaleModelLoader")]["inputs"]["model_name"]
            self.assertTrue(model.startswith("4x"), "%s 用的是 %r" % (name, model))

    def test_latent_stage_is_untouched(self):
        """像素超分不能顺手把 latent 那一段也放大——那才是会 OOM 的那条路。"""
        for name in self.CHANNELS:
            wf = _load(name)
            self.assertAlmostEqual(wf[_upscale(wf)]["inputs"]["scale_by"], 1.5,
                                   msg=name)

    def test_only_the_fourth_tier_has_upscale(self):
        """前三档一个超分 / 缩放节点都不许有——`hd_3_*` 是留给退路的那一档。"""
        for tier in ("hd_fast", "hd_2", "hd_3"):
            for style in HD_STYLES:
                name = "%s_%s" % (tier, style)
                wf = _load(name)
                for node in ("ImageUpscaleWithModel", "UpscaleModelLoader",
                             "ImageScaleBy"):
                    self.assertEqual(_all(wf, node), [],
                                     "%s 不该有 %s 节点" % (name, node))

    def test_final_size_is_4608x6912(self):
        """4608×6912 = 31.8 MP，PNG 约 27 MB —— 刚好在 QQ 的 32 MiB 上传线内。

        调到 4×（6144×9216）PNG 就是 40~46 MB，`error_code=323` 必挂。
        """
        for name in self.CHANNELS:
            wf = _load(name)
            latent = wf[_one(wf, "EmptyLatentImage")]["inputs"]
            scale = wf[_upscale(wf)]["inputs"]["scale_by"]
            factor = HD_PIXEL_UPSCALE["4"]
            w = latent["width"] * scale * factor
            h = latent["height"] * scale * factor
            self.assertEqual((w, h), (4608, 6912), name)

    def test_timeout_covers_the_measured_run(self):
        """实测 201.2 秒，全局 180 秒会把它每张都掐掉。

        三档从 2026-11-01 起两段 20/20，约 300 秒，同样必须走前缀时限。
        """
        from app.config import IMAGE_GEN_TIMEOUT, image_timeout
        for name in self.CHANNELS:
            self.assertGreater(image_timeout(name), 201.2,
                               "%s 的时限撑不住实测耗时" % name)
            self.assertGreater(image_timeout(name), IMAGE_GEN_TIMEOUT, name)
        # 前缀别误伤：一二档还是全局时限
        for name in ("hd_fast_clear", "hd_2_clear", "anima_clear"):
            self.assertEqual(image_timeout(name), IMAGE_GEN_TIMEOUT, name)
        # 三档 20/20 步之后也超了全局时限，必须单独放宽
        for name in ("hd_3_clear", "hd_3_soft", "hd_3_gloss", "hd_3_curvy"):
            self.assertGreater(image_timeout(name), 250, name)

    def test_description_states_the_size(self):
        from app.tools.normal.generate_image import tool
        self.assertIn("4608×6912", tool["description"])
        # 4× 那版尺寸不该再出现在工具描述里——模型会照着它跟用户许诺
        self.assertNotIn("6144×9216", tool["description"])


class AnimaLinesTest(unittest.TestCase):
    """`anima_lines`（anima 线条，2026-10-27 加）。

    来源 `Downloads\anima线条.zip`（用户 2026-10-27 给的包），原话「模型和 lora 还有
    工作流都准备好了，就等你搭建起来即可」。

    ## 它跟 `anima_*` 那 16 个的本质区别

    **两段用的不是同一块底模**：一段 `miaomiaoRealskin_anima13` 串 6 个画风
    LoRA，二段整个换成 `silvermoonmixAnimaEvolved_v2329BTurbo`（5.6 GB）并且
    **绕过整条 LoRA 链**。所以它既不是画风档也不是尺寸档，`anima_<画风>` 拼不出
    它来，必须单开一个渠道目录。

    这条「二段绕过 LoRA」看着像接线错误，其实是用户在 ComfyUI 里就这么连的，
    **有意如此**——把它「修」成接链尾会直接变成另一张图，所以这里锁死。

    ## 为什么 cfg 必须是 1

    两块底模都是 distilled / turbo，cfg 1 是设计工作点。调高会过曝、硬边、色彩崩。
    这跟 `anima_*`（cfg 5）**方向相反**，最容易被「顺手统一」掉，所以单独锁一条。

    ## 已知怪点（没改，只记录）

    `anima_context_detailer_base10` 在链上挂了两次（节点 16 @0.35、节点 30 @0.8），
    等效强度约 1.15。源 UI 版就是这样，不确定是不是故意的，所以照抄。
    """

    NAME = "anima_lines"
    BASE1 = "miaomiaoRealskin_anima13"
    BASE2 = "silvermoonmixAnimaEvolved_v2329BTurbo"

    # 一段 LoRA 链，**从底模往外**的顺序：(文件名, strength_model)
    LORA_CHAIN = [
        ("anima_context_detailer_base10.safetensors", 0.35),
        ("star cat-000022.safetensors", 0.35),
        ("ANIMA_MODARE_V2.safetensors", 0.3),
        ("_cowani_epoch_10.safetensors", 0.8),
        ("anima_context_detailer_base10.safetensors", 0.8),
        ("reina_v1_epoch14.safetensors", 0.8),
    ]

    def test_two_stages_use_different_base_models(self):
        """两段必须是**两块不同**的底模——这是它存在的全部理由。"""
        wf = _load(self.NAME)
        base1 = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
        base2 = _base_file(wf, wf[_stage2(wf)]["inputs"]["model"])
        self.assertTrue((base1 or "").startswith(self.BASE1),
                        "一段底模不对：%r" % base1)
        self.assertTrue((base2 or "").startswith(self.BASE2),
                        "二段底模不对：%r" % base2)
        self.assertNotEqual(base1, base2,
                            "两段用成同一块底模了，那它就跟 anima_* 没区别")

    def test_six_loras_all_on_the_first_stage(self):
        """6 个 LoRA 全挂一段；二段的 model 必须**直接**来自 UNETLoader。"""
        wf = _load(self.NAME)
        self.assertEqual(len(_all(wf, "LoraLoaderModelOnly")), 6,
                         "一段的 LoRA 数量变了：%r" % _all(wf, "LoraLoaderModelOnly"))
        self.assertEqual(len(_all(wf, "LoraLoader")), 0,
                         "本渠道只该有 LoraLoaderModelOnly（不接 CLIP）")
        # 二段的 model 来源不能是 LoRA 节点
        src = wf[_stage2(wf)]["inputs"]["model"][0]
        self.assertEqual(wf[src]["class_type"], "UNETLoader",
                         "二段接进 LoRA 链了——用户的工作流是绕过链尾的，别改")

    def test_lora_chain_order_and_strengths(self):
        """链上顺序和强度照抄用户工作流。`_lora_chain` 是从采样器往里走的，反过来比。"""
        wf = _load(self.NAME)
        base_node, chain = _lora_chain(wf)
        self.assertEqual(wf[base_node]["inputs"]["unet_name"].split(".")[0],
                         self.BASE1, "一段链头不是 %s" % self.BASE1)
        got = [(name, strength) for _nid, name, strength in chain]
        self.assertEqual(list(reversed(got)), self.LORA_CHAIN,
                         "一段 LoRA 链跟源工作流不一致了")

    def test_context_detailer_is_stacked_twice(self):
        """同一个 LoRA 挂了两次（0.35 + 0.8）。**锁住，别顺手去重**。

        这是源工作流的原样，去掉一条画风就变了。真觉得细节糊，该降的是 0.35
        那条（skill.md 里写了），不是删。
        """
        wf = _load(self.NAME)
        names = [n["inputs"]["lora_name"]
                 for n in wf.values()
                 if n.get("class_type") == "LoraLoaderModelOnly"]
        self.assertEqual(
            names.count("anima_context_detailer_base10.safetensors"), 2,
            "context_detailer 应该挂两次（0.35 + 0.8），现在 %d 次" % names.count(
                "anima_context_detailer_base10.safetensors"))

    def test_cfg_is_one_on_both_stages(self):
        """distilled 底模的工作点是 cfg 1。调高会过曝崩色。"""
        wf = _load(self.NAME)
        for sid in (_stage1(wf), _stage2(wf)):
            self.assertEqual(wf[sid]["inputs"]["cfg"], 1,
                             "KSampler(%s) 的 cfg 不是 1" % sid)

    def test_stage2_eats_the_upscaled_latent(self):
        """LatentUpscaleBy 必须夹在两段中间，1.2×。"""
        wf = _load(self.NAME)
        up = _upscale(wf)
        self.assertEqual(wf[up]["inputs"]["samples"][0], _stage1(wf),
                         "放大节点没吃一段的输出")
        self.assertEqual(wf[_stage2(wf)]["inputs"]["latent_image"][0], up,
                         "二段没吃放大后的 latent")
        self.assertAlmostEqual(wf[up]["inputs"]["scale_by"], 1.2)

    def test_final_size_is_2464x3680(self):
        """1024×1536 → latent 128×192 → ×1.2 → 154×230 → 2x → 2464×3680。"""
        wf = _load(self.NAME)
        latent = wf[_one(wf, "EmptyLatentImage")]["inputs"]
        self.assertEqual((latent["width"], latent["height"]), (1024, 1536))
        scale = wf[_upscale(wf)]["inputs"]["scale_by"]
        up = _one(wf, "UpscaleModelLoader")
        model = wf[up]["inputs"]["model_name"]
        self.assertTrue(model.startswith("2x"), "末端不是 2x 超分：%r" % model)
        w = round(latent["width"] / 8 * scale) * 8 * 2
        h = round(latent["height"] / 8 * scale) * 8 * 2
        self.assertEqual((w, h), (2464, 3680))

    def test_save_image_consumes_the_upscaler(self):
        """末端超分必须真的接在 SaveImage 前面——接成孤儿节点等于没加。"""
        wf = _load(self.NAME)
        up = _one(wf, "ImageUpscaleWithModel")
        self.assertEqual(wf[_one(wf, "SaveImage")]["inputs"]["images"][0], up)
        self.assertEqual(wf[up]["inputs"]["image"][0], _one(wf, "VAEDecode"),
                         "超分没吃 VAEDecode 的输出")

    def test_timeout_covers_the_measured_run(self):
        """实测 149.0 / 211.8 秒。全局 180 秒把第二次直接掐掉了，所以单独配时限。"""
        from app.config import IMAGE_GEN_TIMEOUT, image_timeout
        self.assertGreater(image_timeout(self.NAME), 211.8,
                           "时限撑不住实测的 211.8 秒")
        self.assertGreater(image_timeout(self.NAME), IMAGE_GEN_TIMEOUT)
        # 别误伤：没配覆盖的渠道还是全局时限（hd_4_ / hd_3_ 都配了 420，不在此列）
        for name in ("anima_clear", "hd_fast_clear", "hd_2_clear"):
            self.assertEqual(image_timeout(name), IMAGE_GEN_TIMEOUT, name)

    def test_positive_has_no_trigger_prefix(self):
        """正向模板就是 `__MULTI_PROMPTS__` 本身——6 个 LoRA 都不靠触发词。"""
        wf = _load(self.NAME)
        pos = wf[_stage1(wf)]["inputs"]["positive"][0]
        self.assertEqual(wf[pos]["class_type"], "CLIPTextEncode")
        text = wf[pos]["inputs"]["text"]
        self.assertEqual(text, "__MULTI_PROMPTS__",
                         "正向被加了前缀，重导时忘了传 --prefix \"\"？")

    def test_not_in_i2i_and_rejects_source_image(self):
        from app.tools.normal import generate_image as gi
        self.assertNotIn(self.NAME, gi._I2I_SKILLS)
        self.assertFalse(os.path.exists(
            os.path.join(SKILLS, self.NAME, "workflow_i2i.json")),
            "本渠道不该有图生图工作流")

    def test_only_builtin_nodes(self):
        wf = _load(self.NAME)
        extra = {n["class_type"] for n in wf.values()} - BUILTIN_NODES
        self.assertEqual(extra, set(), "混进了非内建节点：%r" % extra)

    def test_skill_md_documents_the_channel(self):
        path = os.path.join(SKILLS, self.NAME, "skill.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        first = [l for l in text.splitlines() if l.startswith("# ")][0]
        self.assertIn(self.NAME, first, "skill.md 标题没写渠道名：%r" % first)
        for base in (self.BASE1, self.BASE2):
            self.assertIn(base, text, "skill.md 没列底模 %s" % base)
        self.assertIn("2464×3680", text, "skill.md 没写出图尺寸")
        # 重导命令得带 --prefix ""，不然会报「没识别出触发词前缀」
        self.assertIn('--prefix ""', text)

    def test_description_mentions_it(self):
        from app.tools.normal.generate_image import tool
        self.assertIn(self.NAME, tool["description"])
        self.assertIn(self.NAME,
                      tool["parameters"]["properties"]["skill"]["description"])
        self.assertIn("2464×3680", tool["description"])

    def test_whitelisted_for_qq(self):
        """白名单漏了它，模型连「有这个渠道」都不知道，工具描述里写了也白写。"""
        path = os.path.join(os.path.dirname(SKILLS), "agents", "qq", "agent.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn(self.NAME, data["skills"])


if __name__ == "__main__":
    unittest.main()
