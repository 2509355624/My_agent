"""动漫生图渠道的架构锁——2026-10-07 起**只剩 4 个 `hd_3_<画风>`**。

## 2026-10-07 的收缩（先读这段，别被别处的旧表带跑）

用户原话：「取消 anima 的快档、普通、二档，只留一个三档，到时候就是你说
anima，就跑三档加上 x2 像素」。所以：

- 常规档 `anima_*`（728~768×1024）、快档 `hd_fast_*`、二档 `hd_2_*`
  **12 个渠道全部下架**——目录**还在原地**（那 12 份 `workflow_i2i.json`
  动漫重绘骨架要留着），但 `list_skills()` 不再吐它们
  （`app/skills.ARCHIVED_SKILLS`）→ 对外**不再是渠道**，`ARCHIVED_20261007`
  钉住这点。
- 活着的只有 `hd_3_clear|soft|gloss|curvy`，末尾多了一道 **2x 像素放大**
  （`UpscaleModelLoader`(40) → `ImageUpscaleWithModel`(41)），最终输出
  **3072×4608**（latent 段是 1536×2304）。
- 代码侧旧档位词（快档 / 二档 / 一档）一律映射到 `hd_3_*`，见
  `direct_gen._TIER_MAP`；用户说「anima」= 三档。

## 这套用例锁的是什么

四个渠道**共用同一套两段采样骨架**，差别只在底模组合（表现为画风）：

    一段：UNETLoader(5) ─ LoRA(16 kibro 0.6) ─ LoRA(15 baka skin 0.5) ─┐
         CLIPLoader(6, Qwen3-0.6B) ─ CLIPTextEncode(4 正向 / 8 负向) ──┤
         EmptyLatentImage(9) 1024×1536 ───────────────────────────────┤
                                                                      ▼
                                                    KSampler(2) er_sde/simple 20步 denoise 1.0
                                                                      │
                                                    LatentUpscaleBy(18) nearest-exact 1.5×
                                                                      │
         UNETLoader(20) 裸底模（**不接 LoRA**）───────────────────────┤
                                                                      ▼
                                                    KSampler(19) euler/simple 10步 denoise 0.25
                                                                      │
                                                    VAEDecode(3) ─ ImageUpscaleWithModel(41) ×2
                                                                      │
                                                    SaveImage(23) prefix=Anima

⚠️ 上面这套编号是 `hd_3_*` 这一族的（4 个渠道**编号一致**，跟已归档的
`anima_gloss` 那种「19/20/24 代替 27/28/25」不是一回事）。不过用例仍然
**不按编号取**，而是按 `class_type` + 连线拓扑去认——认出来的是**结构**，
不是巧合的数字。

## 锁什么 / 不锁什么

**锁**（架构性的，改了就是改架构）：
- 两个 KSampler、两块底模、一个 latent 放大节点、一个像素放大节点、一条 LoRA 链；
- 谁连谁：二段必须吃**放大后**的 latent、LoRA 只能挂第一段、CLIP 不走 LoRA、
  存图必须吃**像素放大之后**的图；
- denoise 的量级关系（一段 1.0 建构 / 二段 0.25 精修 → 二段必须用确定性 `euler`）；
- 每渠道的**底模组合**（换底模 = 换画风，值得被注意到）；
- 分辨率与放大倍率（画布 1024×1536 / latent 1.5× / 像素 2× → 3072×4608）；
- 节点 4 是可代入模板（含 `@kibro` 触发词 + `__MULTI_PROMPTS__`，不含写死的角色）。

**不锁**（用户随手调的旋钮）：步数、CFG、一段的采样器名。
锁死了每次调参都要改测试，反而会让人嫌麻烦去删断言。

零网络、零显卡：只读 `skills/*/workflow.json`。

（2026-10-02 起本文件末尾还锁了一个**非动漫**渠道 `nffa`（Illustrious 系 + 手脸
两段修复，见 `NffaChannelTest`）——它跟上面那套两段采样骨架**无关**，别套用
`CHANNELS` / `BUILTIN_NODES` 那批常量。）
"""

import json
import os
import unittest
from unittest import mock

from app.core.skills import list_skills, load_skill, skill_priority

# 2026-11-29：生产侧 `load_workflow()` 默认按 `state/image_upscale_policy.json`
# 把末尾像素放大旁路掉（kreas 2x / qwen-hd、silver-hd 4x 全摘）。而这些用例
# 断言的是**磁盘上的原始骨架**（放大节点还在），骨架事实必须从原文件核对，
# 所以本模块里把旁路关掉——测的是「模板长什么样」，不是「今天开关开没开」。
from app.core import skills as _skills
_skills.upscale_bypass_enabled = lambda path=None: False

SKILLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "skills")

# 渠道 → (一段底模前缀, 二段底模前缀, 画布宽, 画布高, latent 放大倍率)
#
# 动漫族**现在只剩这一族**：4 个 `hd_3_<画风>`。
#
# 2026-10-07 用户拍板：「取消 anima 的快档、普通、二档，只留一个三档，到时候
# 就是你说 anima，就跑三档加上 x2 像素」。所以常规档（`anima_*`，728~768×1024）
# 与快档 / 二档（`hd_fast_*` / `hd_2_*`）**全部下架**——目录留着，只是
# `list_skills()` 不再吐它们（见 `app/skills.ARCHIVED_SKILLS`）。
#
# 底模用**前缀**而不是全名，因为真实文件名带一长串 Civitai 后缀
# （`miaomiaoAnimeReality_ani11_3087842.safetensors`），前缀足以区分、又不会
# 因为用户重下了一版改名后缀而误报。
CHANNELS = {
    "hd_3_clear": ("miaomiaoRealskin_anima13", "miaomiaoRealskin_anima13",
                   1024, 1536, 1.5),
    "hd_3_soft":  ("miaomiaoRealskin_anima13", "miaomiaoAnimeReality_ani11",
                   1024, 1536, 1.5),
    "hd_3_gloss": ("miaomiaoAnimeReality_ani11", "miaomiaoRealskin_anima13",
                   1024, 1536, 1.5),
    "hd_3_curvy": ("miaomiaoHarem_anima16", "miaomiaoAnimeReality_ani11",
                   1024, 1536, 1.5),
}

# 2026-10-07 下架（屏蔽）的 12 个渠道（常规档 4 + 快档 4 + 二档 4）。
# 目录还在 `skills/` 下，但 `list_skills()` 不再吐它们——一个都不许再冒出来。
ARCHIVED_20261007 = tuple(
    ["anima_" + s for s in ("clear", "curvy", "gloss", "soft")]
    + ["hd_fast_" + s for s in ("clear", "curvy", "gloss", "soft")]
    + ["hd_2_" + s for s in ("clear", "curvy", "gloss", "soft")]
)

# 默认生图渠道（不点名 skill 时走它）。2026-10-06 用户拍板：「我们默认渠道就是
# sILVR，把它做成默认渠道就行了，不用加那个什么默认渠道管理」——所以它是**写死**
# 的，没有管理页旋钮。
#
# ⚠️ 这个值换过三次（`anima` → `anima_realskin` → `anima_soft` → `anima_clear`
# → `silver`），**每一次都有写死名字的地方漏掉**，见 DefaultChannelTest 的说明。
DEFAULT_CHANNEL = "silver"

# `comfy_workflow` 那两个工具（get/update_workflow）的默认 skill。它跟上面的
# 默认生图渠道**是两回事**：那两个工具按「两段采样」骨架读写工作流，拿
# `hd_3_clear` 当样本渠道，silver 那种结构套不上去。
WORKFLOW_TOOL_CHANNEL = "hd_3_clear"

# 归档到 skills/_archive_20260930/ 的老渠道——一个都不许再冒出来。
#
# ⚠️ `image_gen_v1` **不在这个名单里**：2026-10-01 用户拍板「qwen 解封、image_gen_v1
# 保留」，SD 渠道重新算**可用渠道**（`agents/draw/agent.json` 白名单里有它），
# 所以它的目录留在 `skills/` 下、`list_skills()` 照常吐出它。
# 同日结案：它的名字已经**写进工具描述**（16 动漫 + qwen + image_gen_v1 + krea2 +
# nai），QQ 白名单也放了它和 `krea2`。以前那条「已知遗留不一致 —— 模型看得见却
# 不知道什么时候该用」不成立了；`QqWhitelistTest`（test_image_jobs）钉的是新契约。
RETIRED = ("anima", "anima_realskin", "anima_2")

# ─── 高清渠道（2026-10-07 起只剩三档：1 档 × 4 画风）────────────────
#
# 由 `_make_hd_channels.py` 从「尺寸骨架 + 画风底模组合」展开生成，
# 末尾再统一注入一对像素放大节点（`40` / `41`）。别手改某一份，
# 否则 4 个会悄悄不一致。
#
# 档位 → (画布宽, 画布高, latent scale_by, 一段输出宽, 一段输出高,
#          一段采样器, 一段步数, 二段步数)
# 2026-10-11 09:1x 用户拍板：**一段 10 → 20 步**（A/B 实测同 seed 对照，逐像素
# 可复现；只 +12.3 s 采样，4 对里至少 1 例消除了「多画一只猫」这类结构错误）。
# 二段仍是 10 步，没动。
HD_TIERS = {
    # 二段步数 2026-10-19 由 10 调到 20（用户要求「一段二段都是 20 步」）。
    # 注意 denoise 仍是 0.25——20 步的日程只取最后 1/4，实际有效约 5 步。
    # 2026-10-26 用户拍板四档统一 20+20 → **15+15**（原话：「之前改到 20x20 其实
    # 和 15x15 没有区别」），四份 workflow.json 与 `_make_hd_channels.py` 同步改了。
    "3": (1024, 1536, 1.5, 1536, 2304, "er_sde", 15, 15),
}
# 画风 → (一段底模前缀, 二段底模前缀)——跟 CHANNELS 那四个是同一套组合。
HD_STYLES = {
    "clear": ("miaomiaoRealskin_anima13", "miaomiaoRealskin_anima13"),
    "soft":  ("miaomiaoRealskin_anima13", "miaomiaoAnimeReality_ani11"),
    "gloss": ("miaomiaoAnimeReality_ani11", "miaomiaoRealskin_anima13"),
    "curvy": ("miaomiaoHarem_anima16", "miaomiaoAnimeReality_ani11"),
}
HD_CHANNELS = ["hd_%s_%s" % (t, s) for t in HD_TIERS for s in HD_STYLES]

# 末尾那道**像素放大**：`UpscaleModelLoader`(40) → `ImageUpscaleWithModel`(41)。
# 最终输出 = 上面「一段输出」× PIXEL_UPSCALE = 1536×2304 → **3072×4608**。
PIXEL_UPSCALE = 2
UPSCALE_MODEL = "2x_Ani4Kv2_G6i2_Compact_107500.pth"
UPSCALE_LOAD_NODE = "40"
UPSCALE_APPLY_NODE = "41"

# 这台 ComfyUI 的**内建**节点。多出来一个就说明混进了自定义节点（那台机器装不上）。
BUILTIN_NODES = {
    "VAELoader", "KSampler", "VAEDecode", "CLIPTextEncode", "UNETLoader",
    "CLIPLoader", "EmptyLatentImage", "LoraLoaderModelOnly", "SaveImage",
    "LatentUpscaleBy", "UpscaleModelLoader", "ImageUpscaleWithModel",
    "ImageScaleBy",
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
    """动漫族**只剩 4 个**（`hd_3_<画风>`），旧档位一个都不许回来。

    2026-10-26 加的 `rs29` **故意不算进这一族**：它是 clear 的「同画风、换 2.9B
    底模」版，不属于尺寸档 × 画风的展开组合。它也没挂 `anima_` / `hd_` 前缀，
    所以下面这条 startswith 断言天然不会把它算进来——校验单独放在
    `TwoStageTest.test_rs29_is_clear_with_the_29b_base`。
    """

    def test_the_anima_family_is_exactly_the_four_hd_3_channels(self):
        found = sorted(s for s in list_skills()
                       if s.startswith(("anima_", "hd_")))
        self.assertEqual(found, sorted(CHANNELS),
                         "动漫渠道集合变了——加/删渠道是有意为之吗？")

    def test_the_twelve_legacy_tiers_are_masked_not_deleted(self):
        """2026-10-07 下架的 12 个旧渠道（常规档 4 + 快档 4 + 二档 4）。

        **是「屏蔽」不是「删掉」**：目录还在 `skills/` 下——那 12 份
        `workflow_i2i.json`（动漫重绘骨架）要留着，用户只要求取消**尺寸档**、
        没要求砍掉图生图能力。屏蔽只挡「对外可见」这一层：`list_skills()`
        不再吐它们（`app/skills.ARCHIVED_SKILLS`）→ 管理页、技能计数、
        渠道白名单、工具描述、`direct_gen._allowed_skills()` 全都看不到，
        模型点不到；而 `load_skill()` 走纯文件系统路径，照样能加载。

        所以这里**两条都要断**：
        ① `list_skills()` 里没有（对外不可见）；
        ② `load_skill()` 仍然能加载（文件没动，动漫图生图那条路没断）。
        """
        skills = list_skills()
        for name in ARCHIVED_20261007:
            self.assertNotIn(name, skills, "%s 不该再出现在技能列表里" % name)
            data = load_skill(name)
            self.assertIsNotNone(
                data, "%s 的目录不该被挪走——屏蔽只挡对外可见这一层" % name)
            self.assertIsNotNone(data["workflow"], name)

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
        """LoRA 链只挂第一段：底模 → kibro(0.6) → baka skin(0.5) → 一段采样器。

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
            # 2026-10-24：kibro 由 1.0 降到 0.6——满强度改写 UNET 注意力、压过底模
            # 自身的解剖先验，手脚结构跟着画师的坏习惯走。触发词 `@kibro` 仍在
            # 节点 4，强度不影响触发词是否生效。
            kibro = [st for fn, st in by_name.items() if "kibro" in fn]
            baka = [st for fn, st in by_name.items() if "baka" in fn]
            self.assertEqual(kibro, [0.6], name)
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
        """latent 放大倍率 = **1.5**（三档唯一的值），不许再往上调。

        本机（RTX 5070 12GB + 16GB）两段要先后装两块底模，没余量。

        ⚠️ 末尾还有一道 **2x 像素放大**——那是独立的一步
        （`ImageUpscaleWithModel`，见 `test_pixel_upscale_is_2x_and_wired_last`），
        跟这里的 latent 倍率**不是一回事**，别把两者混着调。
        """
        for name in CHANNELS:
            wf = _load(name)
            up = wf[_upscale(wf)]
            self.assertEqual(up["inputs"]["upscale_method"], "nearest-exact", name)
            self.assertLessEqual(up["inputs"]["scale_by"], 1.5, name)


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
        """`hd_3_soft` = realskin→reality；`hd_3_gloss` = reality→realskin。

        这就是「两个渠道其实是同一对底模换个顺序」这件事的锁——用户原来的
        `anime2.json` 就是这个组合，`hd_3_soft` 是把它反过来。
        """
        soft = CHANNELS["hd_3_soft"]
        gloss = CHANNELS["hd_3_gloss"]
        self.assertEqual((soft[0], soft[1]), (gloss[1], gloss[0]))

    def test_clear_and_soft_share_the_first_stage_base(self):
        """`hd_3_clear` 和 `hd_3_soft` **第一段底模相同**，只差第二段。

        所以它俩出图很像——这也是「默认画风 clear」几乎零成本的原因，
        以及为什么 skill.md 里反复写「拿不准就用默认」。
        """
        self.assertEqual(CHANNELS["hd_3_clear"][0], CHANNELS["hd_3_soft"][0])
        self.assertNotEqual(CHANNELS["hd_3_clear"][1], CHANNELS["hd_3_soft"][1])

    def test_clear_reuses_one_base_for_both_passes(self):
        """`hd_3_clear` 两段读**同一个底模文件**（realskin → realskin）。

        同文件不会重复吃显存（ComfyUI 的 `model_management` 按 model 对象缓存），
        所以这是零成本的。

        ⚠️ 跟取消前的 `anima_clear` 不一样：那边两个采样器共用**一个**
        `UNETLoader` 节点；这边的骨架恒为**两个**节点（`5` 一段 / `20` 二段），
        只是 `unet_name` 相同——`_make_hd_channels.py` 按这两个号写底模，不合并节点。
        """
        wf = _load("hd_3_clear")
        loaders = _all(wf, "UNETLoader")
        self.assertEqual(len(loaders), 2)
        files = {wf[n]["inputs"]["unet_name"] for n in loaders}
        self.assertEqual(len(files), 1, "hd_3_clear 两段底模应该是同一块")
        self.assertTrue(next(iter(files)).startswith("miaomiaoRealskin_anima13"))
        base_id, _chain = _lora_chain(wf)
        s2_model = wf[_stage2(wf)]["inputs"]["model"][0]
        self.assertEqual(wf[base_id]["inputs"]["unet_name"],
                         wf[s2_model]["inputs"]["unet_name"])

    def test_all_four_have_two_loaders(self):
        """四个渠道的骨架都是**两个** UNETLoader（`5` 一段 / `20` 二段）。"""
        for name in CHANNELS:
            self.assertEqual(len(_all(_load(name), "UNETLoader")), 2, name)

    def test_rs29_is_clear_with_the_29b_base(self):
        """2026-10-26 新增 `rs29`：**画风/参数照抄 clear，只把底模换成 2.9B**。

        用户原话：「在 anima-clear 的基础上，增加新的渠道……符合特定的」，
        名字定为 `rs29`（realskin 2.9 的缩写）。

        它不是第 5 个画风：`_STYLE_RE` 里没有 `rs29`，画风词照旧只有
        clear / soft / gloss / curvy，所以它只能靠点名走。

        ⚠️ 两段必须是**同一块 2.9B**（同 clear 的两段同底模结构）：
        混一块 1.3B 会同时驻留两份底模，还会混出没定义过的画风。
        """
        wf = _load("rs29")
        loaders = _all(wf, "UNETLoader")
        self.assertEqual(len(loaders), 2, "rs29 也是两段骨架")
        files = {wf[n]["inputs"]["unet_name"] for n in loaders}
        self.assertEqual(files, {"miaomiaoRealskin_anima29B10.safetensors"},
                         "rs29 两段都该是 2.9B，不该混 1.3B")
        steps = {wf[n]["inputs"]["steps"] for n in _all(wf, "KSampler")}
        self.assertEqual(steps, {15}, "rs29 两段都该是 15 步（与 hd_3_* 同步）")
        # 跟 clear 的骨架同构：采样器 / latent 放大 / 末尾像素放大都对得上
        wf_clear = _load("hd_3_clear")
        for ct in ("LatentUpscaleBy", "ImageUpscaleWithModel", "UpscaleModelLoader"):
            self.assertEqual(len(_all(wf, ct)), len(_all(wf_clear, ct)), ct)


# ─── 分辨率 / 输出尺寸 ─────────────────────────────────────────────

class ResolutionTest(unittest.TestCase):
    """**安全锁**：分辨率是独立杠杆，别往上调。"""

    def test_canvas_matches_the_declared_size(self):
        """2026-09-27 调到 1024×1536 后，单张图就把整机拖到黑屏关机。

        728×1024 / 768×1024 是实测的安全档。想调高先读 `skills/hd_3_*/skill.md`
        里那段警告，别直接改这些数。
        """
        for name, (_, _, w, h, _) in CHANNELS.items():
            latent = _load(name)[_one(_load(name), "EmptyLatentImage")]["inputs"]
            self.assertEqual((latent["width"], latent["height"]), (w, h), name)

    # 渠道 → 实际输出尺寸（像素）
    OUTPUT = {
        "hd_3_clear": (3072, 4608),
        "hd_3_soft": (3072, 4608),
        "hd_3_gloss": (3072, 4608),
        "hd_3_curvy": (3072, 4608),
    }

    def test_output_size_is_the_canvas_times_the_upscale(self):
        """实际输出 = 画布 ÷ 8（→ latent）→ `round()` → × scale_by → × 8 → **× 2**。

        ComfyUI 的 `LatentUpscaleBy` 先按 8 折成 latent 再放大（`nodes.py:1393`）：
        1024×1536 → 128×192 → ×1.5 → `round(192)=192`、`round(288)=288` → ×8 =
        **1536×2304**；末尾 `ImageUpscaleWithModel` 再 ×2 → **3072×4608**。

        ⚠️ 2026-10-07 之前只有 1.1× 那种「latent 放大」，没有末尾那道像素放大。
        用户拍板「anima = 三档 + x2 像素」后输出翻倍——**这是用户要的**，
        别看到 3072×4608 就以为算错了。
        """
        for name, (_, _, w, h, scale) in CHANNELS.items():
            latent_out = (round(w / 8 * scale) * 8, round(h / 8 * scale) * 8)
            got = (latent_out[0] * PIXEL_UPSCALE, latent_out[1] * PIXEL_UPSCALE)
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

    def test_anima_line_default_prefix_is_shared_by_qq_and_gen_pad(self):
        """QQ 与跑图台共用的工作流构建结果必须带完整 anima-line 前缀。"""
        from app.tools.normal import generate_image as gi
        from app.features.image import routes as gen_api

        prefix = ("tianliang_duohe_fangdongye, (ask $askzy$:0.6), ciloranko, "
                  "(sho_(sho_lwlw):0.8), masterpiece, best quality, ultra-detailed, "
                  "absurdres, sensitive, ")
        prompt = "1girl, solo, white shirt"
        for builder in (gi.build_t2i_workflow, gen_api.generate_image_build):
            wf = builder("anima-line", prompt, 12345)
            text = wf["4"]["inputs"]["text"]
            self.assertEqual(text, prefix + prompt)
            self.assertEqual(text.count("tianliang_duohe_fangdongye"), 1)
            self.assertEqual(text.count("sensitive"), 1)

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
        from app.core import agents
        from app.core import agents as agent_store
        for name in CHANNELS:
            self.assertTrue(agents.allows_skill("qq", name), name)

    def test_default_channel_constant_is_the_declared_one(self):
        """不点名时的默认渠道恒为 `DEFAULT_CHANNEL`（当前 = `silver`）。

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
        """整个 Skill 目录里**恰好一个**渠道自称默认，且那个是 `DEFAULT_CHANNEL`。

        「默认」这两个字**纯粹是从 skill.md 标题读出来的**——
        `agent_prompt._build_skill_list` 没有任何判定逻辑，所以换默认渠道
        **必须手改 skill.md 的标题**（漏了这条就会有两个/零个自称默认）。
        动漫那一族的标题只许说「该族默认画风」，不许说「默认生图渠道」。
        """
        from app.features.chat.agent_prompt import _build_skill_list
        lines = _build_skill_list("qq").splitlines()
        defaults = [l for l in lines if "默认生图渠道" in l]
        self.assertEqual(len(defaults), 1, "有多个渠道自称默认：%r" % defaults)
        self.assertIn(DEFAULT_CHANNEL, defaults[0])
        for name in CHANNELS:
            line = [l for l in lines if "**%s**" % name in l]
            self.assertEqual(len(line), 1, name)
            self.assertNotIn("默认生图渠道", line[0],
                             "%s 的标题还自称默认生图渠道" % name)

    def test_tool_description_covers_all_four_and_no_retired_names(self):
        """工具描述要写全四个渠道，且**一个已归档的渠道 id 都不许出现**。

        ⚠️ 裸的 `anima` **不再算旧渠道名**：2026-10-07 起它是用户点三档的口语词
        （用户原话「你说 anima，就跑三档加上 x2 像素」），描述里必须留着它当判据。
        要挡的是那些**带下划线的完整 id**（`anima_clear` / `hd_fast_*` / `hd_2_*`）——
        它们已经不在 `skills/` 了，写进描述模型就会照着编出不存在的渠道名。
        """
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        for name in CHANNELS:
            self.assertIn(name, desc, "描述里缺了渠道 %s" % name)
        for gone in ARCHIVED_20261007 + ("anima_realskin", "anima_2"):
            self.assertNotIn(gone, desc, "描述里还留着已归档的渠道 %s" % gone)
        # 裸 `anima` 是**口语档位词**，必须在场（否则模型认不出「说 anima」）
        self.assertIn("anima", desc)
        # `image_gen_v1` 2026-10-01 起是**保留渠道**，所以不再按「老渠道」排除；
        # 但它也确实没被写进描述（见 RETIRED 上面的说明）——这里不断言它的出现与否。
        # 参数说明里的可选值也要对得上
        self.assertIn(DEFAULT_CHANNEL, tool["parameters"]["properties"]["skill"]["description"])


class DefaultChannelTest(unittest.TestCase):
    """默认渠道是**唯一真相源**——凡是话术里提到它的地方都必须跟着走。

    ## 这条锁为什么必须存在

    默认渠道在本项目换过**四次**（`anima` → `anima_realskin` → `anima_soft`
    → `anima_clear` → `silver`，2026-10-06），**每一次都有写死名字的地方漏掉**。
    最阴的一次是 `generate_image` 里那两句**拒收话术**：

        "直接改用默认的 anima_realskin 重画（prompt 改写成 anima 的标签式英文写法）"

    —— 它们是**字符串**，按代码 grep 搜不到、测试也没覆盖，于是渠道归档之后
    这句话还挂在代码里好几天，模型会照着它去点名一个不存在的渠道。
    现在话术改成 `+ T2I_DEFAULT_SKILL +` 拼接，本类负责钉住「别再写回字面量」。

    ## 换默认渠道时要改的清单（改完跑本类 + 全量）

    `app/tools/normal/generate_image.py`（常量 + 工具描述 + `skill` 参数说明）、
    `app/direct_gen.py`（`_FALLBACK_SKILL` + 菜单 / 指南 / 两个模板里的渠道段）、
    `app/agent_prompt.py`（`_TOOL_HINTS` 的渠道那行 + `_BRIEF_PARAM_EXTRA`）、
    当前默认渠道自己的 `skills/<它>/skill.md` 标题、
    4 个 `skills/anima_*/skill.md` 的渠道表（别再自称默认）。
    **例外**：`comfy_workflow.py` 那两个工具的默认 skill 是「两段采样骨架的样本
    渠道」，跟生图默认渠道无关，见 `WORKFLOW_TOOL_CHANNEL`。

    ⚠️ 2026-10-16 起 `direct_gen` 里「用户没点名渠道」的默认**不再是这个常量**：
    换成默认走 anima多图 3 张（`_translate` 末尾），silver 退成兜底单图渠道。
    本类锁的始终是 `generate_image` 那条**单图**工具路的默认，那边仍是 silver。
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

    def test_comfy_workflow_defaults_follow_the_sample_channel(self):
        """`get_workflow` / `update_workflow` 的默认 `skill` 钉在样本渠道上。

        这里踩过一次：默认值曾经写死 `image_gen_v1`，SD 渠道归档之后
        **不传 skill 直接抛「没有 workflow.json」**——工具看起来像坏了。

        2026-10-06 默认**生图**渠道换成 silver 时，这两个默认值**故意没跟**：
        那两个工具按「两段采样」骨架读写工作流，`anima_clear` 才是套得上去的
        样本渠道。所以这里断言的是 `WORKFLOW_TOOL_CHANNEL`，不是
        `DEFAULT_CHANNEL`——但参数说明必须把「它不是默认生图渠道」讲明白，
        否则模型会以为不传 skill 的生图也走 anima_clear。
        """
        import inspect
        from app.tools.normal import comfy_workflow as cw
        for fn in (cw.get_workflow, cw.update_workflow):
            self.assertEqual(inspect.signature(fn).parameters["skill"].default,
                             WORKFLOW_TOOL_CHANNEL, fn.__name__)
        for name, spec in (("get_workflow", cw.tool), ("update_workflow", cw.tool_update)):
            self.assertEqual(spec["name"], name)
            prop = spec["parameters"]["properties"]["skill"]["description"]
            self.assertIn("默认生图渠道是 silver", prop, name)

    def test_refusal_messages_are_actionable_and_leak_no_retired_channel(self):
        """**停用渠道**那句拒收话术必须给出路，且不许出现已归档的渠道名。

        ① 垫图那句：**2026-10-11 起不再是拒收**——没有 i2i 骨架的档（如 `nffa`）
           直接**降级文生图**（丢掉 source_image 按文生图重画），不再弹「不支持
           图生图」。那句断言搬去了 `test_image_i2i.py`，这里不再验。
        ② 停用渠道那句：必须指到**当前**默认渠道。
           2026-01 起真配置里**已经没有停用渠道**（全部解封），所以这里
           **显式 patch** 一份停用名单来验机制，不再依赖真配置。
        """
        from app.tools.normal import generate_image as gi

        with mock.patch.object(gi, "DISABLED_IMAGE_SKILLS", ["krea2"]), \
                mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None):
            off = gi._generate_image(prompt="x", skill="krea2")

        self.assertIn("停用", off)                   # 确实是那句拒收
        self.assertIn(DEFAULT_CHANNEL, off, "停用渠道拒收话术没指到当前默认渠道")

        # 历史渠道名一个都不许出现在话术里（它们已经不在 skills/ 了）
        for retired in RETIRED:
            self.assertNotIn(retired + " ", off,
                             "拒收话术里还留着已归档的渠道名 %s" % retired)

    def test_docs_agree_on_which_channel_is_default(self):
        """默认渠道的 skill.md 标题标「默认」，其余（含动漫那四个）都不许标。

        动漫那一族自己的文档以前写着「`anima_clear`（默认）· 不点名就用它」，
        2026-10-06 起那不成立，也不许写回来：不点名走的是 `silver`。
        """
        def title(name):
            with open(os.path.join(SKILLS, name, "skill.md"), encoding="utf-8") as f:
                return [l for l in f.read().splitlines() if l.startswith("# ")][0]

        self.assertIn("默认生图渠道", title(DEFAULT_CHANNEL),
                      "%s 的 skill.md 标题没标「默认生图渠道」" % DEFAULT_CHANNEL)
        for name in tuple(CHANNELS) + ("jank",):
            first = title(name)
            self.assertNotIn("默认生图渠道", first,
                             "%s 的 skill.md 标题还自称默认生图渠道：%r" % (name, first))
            self.assertNotIn("（默认）", first,
                             "%s 的 skill.md 标题还带着旧的「（默认）」：%r" % (name, first))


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


class RoleNameRuleTest(unittest.TestCase):
    """角色还原靠**名字**，不靠外貌堆砌（2026-10-04 拍板）。

    现场：同一轮「婚礼」需求，AI 连跑 5 个渠道。写了 `rudeus greyrat,
    mushoku tensei` 的 nai / anima / nffa 都像，唯独 qwen 那版把名字丢了、
    只写「一位年轻男子」，角色全走形。

    根因是规则本身把「角色」定义成了外貌清单（发型 / 发色 / 瞳色 / 体型 /
    服装 / 年龄），一个字都没提名字——模型照着清单交差，自然只写外貌。

    这组断言钉住四件事：名字写最前、qwen 的自然语言不算例外、
    用户报的名字不许省、认不出要说明。
    """

    @staticmethod
    def _desc():
        from app.tools.normal.generate_image import tool
        return tool["description"]

    def test_tool_description_puts_the_name_first(self):
        desc = self._desc()
        self.assertIn("认得出就把名字写在 prompt 最前面", desc)
        self.assertIn("名字写在 prompt 最前面", desc)
        # 外貌降为补充——不然模型照样堆一长串设定，还容易和原作打架
        self.assertIn("只补与原设定不同的地方", desc)

    def test_qwen_is_not_an_exception(self):
        """qwen 那条最容易被误解成「写自然语言就不用写专有名词」。

        它自己的 skill.md 还写着「像在跟人描述画面」，不点破这层，模型
        切进描述模式就会把角色退化成「一位少女」。
        """
        self.assertIn("自然语言句子里照样要写名字", self._desc())

    def test_prompt_param_also_says_start_with_the_name(self):
        from app.tools.normal.generate_image import tool
        param = tool["parameters"]["properties"]["prompt"]["description"]
        self.assertIn("开头先写角色名", param)

    def test_user_supplied_name_must_be_kept_verbatim(self):
        self.assertIn("一个字都不许省", self._desc())

    def test_unknown_character_must_be_admitted(self):
        self.assertIn("是按外形画的", self._desc())

    def test_qwen_skill_md_carries_the_same_rule(self):
        path = os.path.join(SKILLS, "qwen_image_v1", "SKILL.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("写自然语言 ≠ 省略专有名词", text)


# ─── 4 个高清渠道（2026-10-07 起只剩三档：1 档 × 4 画风）─────────────

class HdChannelTest(unittest.TestCase):
    """4 个 `hd_3_<画风>` 渠道的架构锁——**动漫族现在只剩这一族**。

    由 `_make_hd_channels.py` 从「尺寸骨架 + 画风底模组合」展开生成，
    末尾统一注入一对像素放大节点（`40` / `41`）。

    2026-10-07 用户拍板取消快档 / 最小档 / 二档，16 个变 4 个；骨架仍是那套
    两段采样，只是画布 1024×1536、latent 放大 1.5×、末尾再多一道 2x 像素放大
    （→ 3072×4608）。架构断言基本照搬上面的 `SharedSkeletonTest` / `BaseModelTest`。
    """

    def test_only_the_four_third_tier_channels_exist(self):
        """恰好这 4 个 hd_* 渠道；多一个 / 少一个都说明生成脚本跑歪了。"""
        found = sorted(s for s in list_skills() if s.startswith("hd_"))
        self.assertEqual(found, sorted(HD_CHANNELS),
                         "高清渠道集合变了——重跑 _make_hd_channels.py 了吗？")

    def test_each_is_a_scannable_image_skill(self):
        for name in HD_CHANNELS:
            data = load_skill(name)
            self.assertIsNotNone(data, name)
            self.assertEqual(data["kind"], "生图", name)
            self.assertIsNotNone(data["workflow"], name)

    def test_qq_whitelist_includes_all_four(self):
        """QQ 机器人必须能看见这 4 个渠道，否则默认画风传不进来、也点不到。

        这条直接钉住 `agents/qq/agent.json` 的 skills 白名单——**加高清渠道时
        忘了把它写进白名单**是这类改动最容易踩的坑（模型描述里写了，
        白名单却没有，结果点名 hd_* 直接被 `allows_skill` 拒）。
        """
        from app.core import agents
        from app.core import agents as agent_store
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
            # 末尾那道像素放大：装载器 1 + 应用 1
            self.assertEqual(len(_all(wf, "UpscaleModelLoader")), 1, name)
            self.assertEqual(len(_all(wf, "ImageUpscaleWithModel")), 1, name)

    def test_pixel_upscale_is_2x_and_wired_last(self):
        """末尾那对放大节点（`40` / `41`）必须是 2x，且**接在解码之后**。

        链路：一段 → latent 放大(18) → 二段 → 解码(3) → **像素放大(41) → 存图(23)**。
        2026-10-07 用户拍板「anima = 三档 + x2 像素」，所以这一段是**刻意加的**，
        不是脚本跑歪。
        """
        for name in HD_CHANNELS:
            wf = _load(name)
            load, apply_node = UPSCALE_LOAD_NODE, UPSCALE_APPLY_NODE
            self.assertEqual(wf[load]["class_type"], "UpscaleModelLoader", name)
            self.assertEqual(wf[load]["inputs"]["model_name"], UPSCALE_MODEL, name)
            self.assertEqual(wf[apply_node]["class_type"],
                             "ImageUpscaleWithModel", name)
            self.assertEqual(wf[apply_node]["inputs"]["upscale_model"], [load, 0],
                             name)
            # 源图 = 解码节点（3），不是二段采样器
            self.assertEqual(wf[apply_node]["inputs"]["image"],
                             [_one(wf, "VAEDecode"), 0], name)
            # SaveImage 读的是放大结果，不是解码结果
            self.assertEqual(wf[_one(wf, "SaveImage")]["inputs"]["images"],
                             [apply_node, 0], name)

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
            # 2026-10-24：kibro 由 1.0 降到 0.6——满强度改写 UNET 注意力、压过底模
            # 自身的解剖先验，手脚结构跟着画师的坏习惯走。触发词 `@kibro` 仍在
            # 节点 4，强度不影响触发词是否生效。
            kibro = [st for fn, st in by_name.items() if "kibro" in fn]
            baka = [st for fn, st in by_name.items() if "baka" in fn]
            self.assertEqual(kibro, [0.6], name)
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
        """画布恒为 1024×1536，latent 放大 1.5×，末尾再 ×2 像素 → **3072×4608**。

        这条锁住「别把高清渠道的画布 / 放大倍率调歪」——它们比常规渠道重得多，
        画布一旦往上调就会重演 2026-09-27 把整机拖黑屏的事故。
        """
        for name in HD_CHANNELS:
            tier = name.split("_")[1]
            cw, ch, scale, ow, oh, _, _, _ = HD_TIERS[tier]
            wf = _load(name)
            latent = wf[_one(wf, "EmptyLatentImage")]["inputs"]
            self.assertEqual((latent["width"], latent["height"]), (cw, ch), name)
            up = wf[_upscale(wf)]
            self.assertEqual(up["inputs"]["upscale_method"], "nearest-exact", name)
            self.assertAlmostEqual(up["inputs"]["scale_by"], scale, msg=name)
            got = (round(cw / 8 * scale) * 8, round(ch / 8 * scale) * 8)
            self.assertEqual(got, (ow, oh),
                             "%s latent 段输出：期望 %r，按公式算得 %r"
                             % (name, (ow, oh), got))
            self.assertEqual((ow * PIXEL_UPSCALE, oh * PIXEL_UPSCALE),
                             (3072, 4608),
                             "%s 最终输出该是 latent 段 × %dx 像素"
                             % (name, PIXEL_UPSCALE))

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
            self.assertIn("_make_hd_channels.py", text,
                          "%s 的 skill.md 没说明是生成脚本产物" % name)

    def test_tool_description_covers_all_four(self):
        """工具描述要写全这 4 个渠道，且**不许再提**已归档的 12 个旧档位。

        模型只会照着描述里出现的名字传 skill——描述里留着 `anima_clear` /
        `hd_2_clear`，它就会编出不存在的渠道名，`allows_skill` 再拒掉，
        用户看到的是「莫名其妙失败了」。
        """
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        for name in HD_CHANNELS:
            self.assertIn(name, desc, "工具描述没写渠道 %s" % name)
        self.assertIn("只剩三档", desc)
        for gone in ARCHIVED_20261007:
            self.assertNotIn(gone, desc, "工具描述还在提已归档的 %s" % gone)
        self.assertIn("动漫渠道", desc)
        for prefix in ("hd_3_",):
            self.assertIn(prefix, desc, "描述里没提到档位 %s" % prefix)
        for gone in ("hd_fast_", "hd_2_"):
            self.assertNotIn(gone, desc, "描述里还留着已取消的档位 %s" % gone)
        self.assertIn(DEFAULT_CHANNEL, desc)
        self.assertIn(DEFAULT_CHANNEL,
                      tool["parameters"]["properties"]["skill"]["description"])


KREA2_CHANNELS = [
    "krea2-anime2real", "krea2-asianmix", "krea2-coscandid", "krea2-creamy",
    "krea2-general", "krea2-jiguang", "krea2-shanliang", "krea2-xianshi",
]

# 二段的 denoise 分两档（2026-12-15）：表里没写的按 0.35。
# 极光 / 闪亮 / 现实这三条 2026-11-17 就单独调到 4 步 / 0.42 了（极光是
# krea2 族唯一的 i2i 渠道，denoise 高一点才有「按提示词重画」的力度），
# 这次只把其余五条从 2 步 / 0.3 提到 4 步 / 0.35，不动它们。
KREA2_STAGE2_DENOISE = {
    # 2026-12-15 四点扫描（0.30 / 0.42 / 0.55 / 0.70，同 seed）后用户拍板：
    # 「我感觉二段 0.7 的效果会好一些，我肉眼看上去是观感最好的」。梯度实测
    # 0.42 与 0.55 是锐度峰值（15.63 / 15.68），0.70 降到 15.11——细发丝被洗掉、
    # 只剩大块明暗，观感上更「重」但也更整体，用户按观感选了 0.70。
    "krea2-jiguang": 0.7,
    "krea2-shanliang": 0.42,
    "krea2-xianshi": 0.42,
}

# 每条渠道的 LoRA 层数（表里没写的按单层 = 极光旧梦）。
# 2026-12-15 用户拍板「直接挂载这个 hina 到极光，包括极光的图生图，闪亮也挂，
# 要 1.0 的」：极光 t2i/i2i 与闪亮的 t2i 各多一层
# `hina_krea2Turbo_lora_tqd_v4.0.safetensors` @1.0。闪亮原有 Melancholy v2，
# 所以是 3 层。权衡记录见 `skills/krea2-jiguang/skill.md` 的 LoRA 段。
KREA2_LORA_LAYERS = {
    "krea2-jiguang": 2,
    "krea2-shanliang": 3,
    "krea2-xianshi": 2,
}

# 潜空间放大倍率（表里没写的按 1.5）。
# 2026-12-15 用户拍板把极光 / 闪亮两条从 1.5 降到 **1.2**：「不要 1.5 倍的放大了，
# 改成 1.2 的放大，这个会好一些」。动因是动漫档在 1.5× bislerp 插值 + 二段只有
# 4 步 / 0.42 的情况下，轮廓会留一圈盖不掉的硬边；1.2 的插值幅度更小、更好盖。
KREA2_LATENT_SCALE = {
    "krea2-jiguang": 1.2,
    "krea2-shanliang": 1.2,
}

# 成品尺寸 = round(画布/8 × 倍率) × 8（末尾 4x 已被全局旁路）。
# 1.5 是整数友好档：104×1.5=156、152×1.5=228 → 1248×1824，无取整误差。
# 1.2 不是：104×1.2=124.8→125、152×1.2=182.4→182 → **1000×1456**。
KREA2_FINAL_SIZE = {
    "krea2-jiguang": (1000, 1456),
    "krea2-shanliang": (1000, 1456),
}

# 2026-12-10 用户拍板封存四条（30 天用量 ≤10 次）：米山舞 / 柔光 / 写实 / 鬼针草。
# 目录已挪进 `skills/_off/`，不再进形状锁；旧点名词仍留在 `_FIXED_CHAN_MAP`
# 里兜底（点了落默认档，不会把词塞进提示词）。
KREA2_ARCHIVED_20261210 = [
    "krea2-yoneyama", "krea2-softlight", "krea2-real", "krea2-guizhencao",
]

# 骨架 `krea2` 和 rella / pokemon / mingyin / minggui / jiguang-1x 的目录早就不在了，
# 不再算「原地保留」——这里只圈还在卖的 8 条。
KREA2_ALL_DIRS = list(KREA2_CHANNELS)

# 中文点名别名 → 目录名。顺序与 `direct_gen._FIXED_CHAN_RE` 里的分支一致
# （同族里没有互相做前缀的名字，所以顺序不敏感，但保持一致好核对）。
KREA2_ALIASES = (
    ("krea2米山舞", "krea2-yoneyama"),
    ("krea2日系", "krea2-rella"),
    ("krea2亚洲真人", "krea2-asianmix"),
    ("krea2动漫真人", "krea2-anime2real"),
    ("krea2真人cos", "krea2-coscandid"),
    ("krea2宝可梦", "krea2-pokemon"),
    ("krea2柔光", "krea2-softlight"),
    ("krea2奶油", "krea2-creamy"),
    ("krea2写实", "krea2-real"),
    ("krea2通用", "krea2-general"),
    ("krea2铭音", "krea2-mingyin"),
    ("krea2鬼针草", "krea2-guizhencao"),
    ("krea2铭鬼", "krea2-minggui"),
)

# 还在卖的 8 条对应的别名（工具描述里必须写全这几个，封存的不算）。
KREA2_LIVE_ALIASES = tuple(
    (a, c) for a, c in KREA2_ALIASES if c in KREA2_CHANNELS
)


class Krea2ChannelTest(unittest.TestCase):
    """krea2 系 13 条（2026-10-08 拆 5 条 → 10-09/10-10 加到 10 条 →
    10-15 加 铭音/鬼针草/铭鬼）的形状锁。铭鬼是族里**唯一的双 LoRA**
    渠道（铭音 0.6 + 鬼针草 1.0 串链），LoRA 节点数的断言给开了口子，
    链路本身由 test_minggui_dual_lora_chain 单独钉。

    2026-10-09 改动：原来 krea2 是 **832×1216 单段 → 4x → 3328×4864**，
    最终 16.19 MP 全场最大，但**真实细节只有 1.01 MP（全场最低）**——末尾那道
    像素放大只会重采样、**造不出新细节**，16 倍全是被拉大的那 1.01 MP。
    现在在一段和二段之间插了 `LatentUpscaleBy(2.0)` + 第二遍扩散，真实细节
    1.01 → 4.05 MP，最终仍是 3328×4864。
    """

    def test_all_ten_exist(self):
        """恰好这 13 条。多一条 / 少一条都说明目录建歪了。"""
        found = sorted(s for s in list_skills() if s.startswith("krea2-"))
        self.assertEqual(found, sorted(KREA2_CHANNELS),
                         "krea2 渠道集合变了——目录建漏了还是名字写错了？")

    def test_each_is_a_scannable_image_skill(self):
        for name in KREA2_CHANNELS:
            data = load_skill(name)
            self.assertIsNotNone(data, name)
            self.assertEqual(data["kind"], "生图", name)
            self.assertIsNotNone(data["workflow"], name)

    def test_retired_bare_krea2_is_hidden_but_still_loadable(self):
        """通用 `krea2` 已下架，但目录**原地保留**（它是生成那 5 条时的骨架）。

        所以两件事必须同时成立：`list_skills()` 里没有它（点名不到、不对外），
        而 `load_skill()` 照样能读（文件没动）。只改一处会漏。
        """
        self.assertNotIn("krea2", list_skills())
        self.assertIsNotNone(load_skill("krea2"))

    def test_skeleton_is_the_shared_two_stage(self):
        """第二遍扩散就是这次改动的本体：2 个 KSampler + 1 个 LatentUpscaleBy。"""
        for name in KREA2_CHANNELS:
            wf = _load(name)
            self.assertEqual(len(_all(wf, "KSampler")), 2, name)
            self.assertEqual(len(_all(wf, "LatentUpscaleBy")), 1, name)
            self.assertEqual(len(_all(wf, "VAEDecode")), 1, name)
            self.assertEqual(len(_all(wf, "SaveImage")), 1, name)
            self.assertEqual(len(_all(wf, "EmptyLatentImage")), 1, name)
            # krea2 的底模是 GGUF，走 UnetLoaderGGUF（不是 UNETLoader）
            self.assertEqual(len(_all(wf, "UnetLoaderGGUF")), 1, name)
            self.assertEqual(len(_all(wf, "CLIPLoader")), 1, name)
            # LoRA 层数按渠道钉：默认单层（极光旧梦）；
            # 2026-12-15 用户把 `hina_krea2Turbo_lora_tqd_v4.0`（亚洲真人 LoRA）
            # 以 1.0 直接挂进极光 / 闪亮（闪亮本来就有 Melancholy，于是 3 层）。
            self.assertEqual(len(_all(wf, "LoraLoaderModelOnly")),
                             KREA2_LORA_LAYERS.get(name, 1), name)
            # 末尾那道像素放大：装载器 1 + 应用 1
            self.assertEqual(len(_all(wf, "UpscaleModelLoader")), 1, name)
            self.assertEqual(len(_all(wf, "ImageUpscaleWithModel")), 1, name)

    def test_latent_upscale_sits_between_the_two_passes(self):
        """链路必须是一段 → LatentUpscaleBy → 二段 → 解码。

        解码**吃错一段**就等于第二遍白加（图还是 1.01 MP 的真实细节），
        所以这里逐个连线钉住，而不只是数节点个数。

        倍率演进：2.0（2026-10-09 加第二遍扩散时）→ **1.2**（2026-11-15 降口径）
        → **1.5**（2026-11-16 用户拍板「一次采样之后 1.5x 放大，然后二次采样」）
        → **1.2**（2026-12-15 只回极光 / 闪亮两条，治动漫档的边缘线条感，
        见 `KREA2_LATENT_SCALE`；其余六条仍是 1.5）。

        插值 **2026-12-15 从 `nearest-exact` 换成 `bislerp`**：1.5 不是整数倍，
        最近邻会按 1/2/1/2 复制行列，把 8px 的潜空间单元拉成 8/16px 不等的硬块；
        二段又只有 2~4 步、覆盖不住，硬块一路留到最后，100% 放大看脸就是方块纹理。
        `bislerp` 是潜空间双线性球面插值，出来的底子本身就是连续过渡的。
        """
        for name in KREA2_CHANNELS:
            wf = _load(name)
            up = _upscale(wf)
            s1, s2 = _stage1(wf), _stage2(wf)
            self.assertEqual(wf[up]["inputs"]["samples"][0], s1, name)
            self.assertEqual(wf[up]["inputs"]["upscale_method"], "bislerp", name)
            self.assertEqual(wf[up]["inputs"]["scale_by"],
                             KREA2_LATENT_SCALE.get(name, 1.5), name)
            self.assertEqual(wf[s2]["inputs"]["latent_image"][0], up, name)
            self.assertEqual(wf[s2]["inputs"]["denoise"],
                             KREA2_STAGE2_DENOISE.get(name, 0.35), name)
            self.assertEqual(wf[_one(wf, "VAEDecode")]["inputs"]["samples"][0], s2, name)

    def test_stage2_runs_four_steps(self):
        """二段 **4 步**（2026-12-15 从 2 步提上来）；denoise 见 `KREA2_STAGE2_DENOISE`。

        **为什么从 2 步回到 4 步**：2 步在 denoise 0.3~0.42 上只够「拂一遍」，
        潜空间放大留下的硬块（`nearest-exact` 时代尤其明显）它修不平，等于把
        30% 的新细节盖在 70% 的方块底子上。步数 ×2 只多花几秒（二段跑在
        1248×1824，实测约 5.8 s/步），换来的是二段真能把放大后的底子重画一遍。

        历史（2026-10-09 那轮 8 → 3 → 2 的 A/B）仍旧成立：2 步与 3 步肉眼分不出、
        1 步明显劣化。那时末尾还有一道 4x 像素放大在替二段「擦平」硬块；现在
        末尾放大已旁路，二段是自己扛细节的最后一步，所以步数得给回来。

        一段仍锁 8 步（见 `test_cfg_is_one_and_negative_is_empty`）：它跑在
        832×1216 上，砍它省不了多少却直接动成图质量。

        denoise 分两档：多数渠道 0.35（原 0.3 稍抬，配合 4 步把放大痕迹压实）；
        `krea2-jiguang` / `krea2-shanliang` / `krea2-xianshi` 本来就是
        4 步 / 0.42（2026-11-17 单独调过，改图重绘比例更高），这次不动。
        """
        for name in KREA2_CHANNELS:
            wf = _load(name)
            s2 = _stage2(wf)
            self.assertEqual(wf[s2]["inputs"]["steps"], 4, name)
            self.assertEqual(wf[s2]["inputs"]["denoise"],
                             KREA2_STAGE2_DENOISE.get(name, 0.35), name)

    def test_skill_md_steps_match_the_workflow(self):
        """文档里的步数必须等于 workflow.json 里的步数——**骨架 `krea2` 也算**。

        2026-10-09 真出过这个漏子：9 份 workflow.json 从 8 步 → 3 步 → 2 步
        改了两次，9 份 skill.md 却还写着「8 步 / denoise 0.5」，漂了一天没人
        发现。原因是 `SkillDocTest` 只管「有没有指到本测试文件」，**会变的
        事实**（步数、尺寸这类）一个都没锁——文档是模型唯一的信息源，它写错
        就等于模型答错。所以这里补上这一条。

        步数**不硬编码**：从 workflow 里读出来再比，以后再调自动跟着走。
        顺带钉死 `python _make_krea2_channels.py`——生成脚本已删除，文档里
        再出现「跑一下生成脚本」就是把人往坑里带（原来 5 份文档里都挂着它）。
        """
        for name in KREA2_ALL_DIRS:
            with self.subTest(channel=name):
                wf = _load(name)
                s1, s2 = _stage1(wf), _stage2(wf)
                with open(os.path.join(SKILLS, name, "skill.md"),
                          encoding="utf-8") as f:
                    text = f.read()
                # 二段那句「N 步 / denoise X」是文档里唯一写死采样参数的地方。
                # **步数和 denoise 都从 workflow 读**：这里原来把 denoise 硬编码成
                # 0.5，用户 2026-11-15 调成 0.3 之后这一片就全红了（测试逼着文档
                # 写错的数字），11-16 改倍率时一并改成动态比对。
                den = wf[s2]["inputs"]["denoise"]
                want = "%d 步 / denoise %s" % (wf[s2]["inputs"]["steps"],
                                               "%g" % den)
                self.assertIn(want, text,
                              "%s 的 skill.md 二段参数跟 workflow 对不上（应为「%s」）"
                              % (name, want))
                self.assertIn("%d 步 / " % wf[s1]["inputs"]["steps"], text,
                              "%s 的 skill.md 一段步数跟 workflow 对不上" % name)
                self.assertNotIn("python _make_krea2_channels.py", text,
                                 "%s 的 skill.md 还让人跑已删除的生成脚本" % name)
                self.assertIn("tests.test_image_channels", text,
                              "%s 的 skill.md 没指到本测试文件" % name)

    def test_final_pixel_upscale_is_4x_then_halved_to_2x(self):
        """末尾放大 = **4x 写实超分 + 0.5 降采样**，净仍是 2x（2026-12-14 用户拍板 F 方案）。

        原来是 `2x_Ani4Kv2_G6i2_Compact_107500.pth`（2.3 MB、**动漫向**）：它把发丝
        当线稿描边，krea2 放大后头发边缘出锯齿（实测同 seed 六组对照，见
        `.tmp/k2hair`）。换成 `4xNMKDSuperscale`（写实向）4 倍超分，再用
        `ImageScaleBy(0.5, lanczos)` 降回，等于「先超采样再降采样」，边缘自然柔化。

        输出尺寸不变（仍 2496×3648），所以**不会**越过腾讯 32 MiB 上传限——
        4x 直出 6656×9728 / PNG 约 62 MB 的老坑会报
        `highway upload error_code=323`，这条是把 4x 降回 2x 而不是让 4x 直出。
        """
        for name in KREA2_CHANNELS:
            wf = _load(name)
            model = wf[_one(wf, "UpscaleModelLoader")]["inputs"]["model_name"]
            self.assertEqual(model, "4xNMKDSuperscale_4xNMKDSuperscale.pt", name)
            apply_node = _one(wf, "ImageUpscaleWithModel")
            halve = _one(wf, "ImageScaleBy")
            self.assertEqual(wf[halve]["inputs"]["image"], [apply_node, 0], name)
            self.assertEqual(wf[halve]["inputs"]["upscale_method"], "lanczos", name)
            self.assertEqual(wf[halve]["inputs"]["scale_by"], 0.5, name)
            # SaveImage 读降采样结果，不是 4x 原图
            self.assertEqual(wf[_one(wf, "SaveImage")]["inputs"]["images"],
                             [halve, 0], name)

    def test_final_size_matches_the_latent_scale(self):
        """最终尺寸 = round(画布/8 × 倍率) × 8（末尾 4x 已被全局旁路）。

        演进：4x 时代 3328×4864（真实细节只有 1.01 MP）→ 插第二遍扩散后仍
        3328×4864（2.0× latent）→ 2026-11-15 降成 1.2× 出 2000×2912 →
        2026-11-16 用户拍板 1.5×：832×1216 → 二段 1248×1824 →（当时末尾还有
        2x）2496×3648 → 2026-12-15 末尾放大整条撤掉，直出 1248×1824 →
        **同日极光 / 闪亮回 1.2×，直出 1000×1456**（`KREA2_FINAL_SIZE`）。

        末尾那道放大在生产里已经被 `state/image_upscale_policy.json` 旁路
        （`keep_upscale` 里不再有 `krea2-`），所以**用户拿到的就是这里算的数**；
        `workflow.json` 里仍留着 4x + 0.5 的节点，只在关掉旁路时才回到 2x 尺寸。

        按 ComfyUI 的真实取整算（latent 先 /8 再乘倍率、`round()` 到整格、再 ×8），
        1.5 是整数友好档（156 / 228，无误差），1.2 不是（124.8→125 / 182.4→182）。
        """
        for name in KREA2_CHANNELS:
            wf = _load(name)
            lat = wf[_one(wf, "EmptyLatentImage")]["inputs"]
            scale = wf[_upscale(wf)]["inputs"]["scale_by"]
            fw = round(lat["width"] / 8 * scale) * 8
            fh = round(lat["height"] / 8 * scale) * 8
            self.assertEqual((fw, fh), KREA2_FINAL_SIZE.get(name, (1248, 1824)),
                             "%s 最终尺寸算出来是 %dx%d" % (name, fw, fh))
            # 竖屏：高 > 宽（横屏由 image_jobs.landscape_workflow 对调宽高）
            self.assertGreater(lat["height"], lat["width"], name)

    def test_cfg_is_one_and_negative_is_empty(self):
        """cfg=1 时分类器引导无效，负面词写了也白写。

        钉住这个前提：哪天有人把 cfg 调上去，负面词会**突然开始生效**、
        画风跟着变，而 SKILL.md 里还写着「不要写负面提示词」。
        """
        for name in KREA2_CHANNELS:
            wf = _load(name)
            s1 = _stage1(wf)
            self.assertEqual(wf[s1]["inputs"]["cfg"], 1, name)
            self.assertEqual(wf[s1]["inputs"]["steps"], 8, name)
            neg = wf[s1]["inputs"]["negative"][0]
            self.assertEqual(wf[neg]["inputs"]["text"], "", name)

    def test_qq_and_draw_whitelists_include_all_ten(self):
        """两个 agent 的白名单都要有这 13 条。

        `allows_skill()` **只认** `agents/*/agent.json` 的 skills 白名单：
        目录建了、工具描述写了，白名单漏了照样点不到（会被静默降级成 silver）。
        """
        from app.core import agents
        from app.core import agents as agent_store
        for agent_id in ("qq", "draw"):
            for name in KREA2_CHANNELS:
                self.assertTrue(agents.allows_skill(agent_id, name),
                                "%s 白名单缺 %s" % (agent_id, name))

    def test_chinese_aliases_are_all_routed(self):
        """13 个中文点名别名都要进 `_FIXED_CHAN_MAP` + 正则，夹空格也认。"""
        from app.features.image.direct_gen import _FIXED_CHAN_MAP, _FIXED_CHAN_RE, _parse_channel
        for alias, cid in KREA2_ALIASES:
            with self.subTest(alias=alias):
                self.assertEqual(_FIXED_CHAN_MAP.get(alias), cid)
                self.assertEqual(_parse_channel("%s 1girl" % alias), (cid, "1girl"))
                # 名字里夹空格也认（`krea2 宝可梦` / `krea2 真人 cos`）
                spaced = alias.replace("krea2", "krea2 ", 1)
                self.assertEqual(_parse_channel("%s 1girl" % spaced), (cid, "1girl"))
        # 2026-10-16 用户拍板改口径：光说「krea2」现在落 krea2-general
        # （旧口径「已下架、不算点名、整句交出去」被推翻，见
        # `test_direct_gen.ChannelParseTest.test_bare_krea2_now_falls_back...`）；
        # **带前缀的长名照旧**，不许被裸词抢。
        self.assertEqual(_parse_channel("krea2 一个女孩"),
                         ("krea2-general", "一个女孩"))
        self.assertEqual(_parse_channel("krea2米山舞 1girl")[0], "krea2-yoneyama")

    def test_tool_description_lists_all_ten(self):
        """工具描述那张渠道清单要写全在卖的 8 条**别名**，否则模型编不出新渠道名。

        2026-12-10：米山舞 / 柔光 / 写实 / 鬼针草封存后，描述里只留 8 条，
        旧说法用一句「已封存、落默认档」兜底。
        """
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        for alias, _cid in KREA2_LIVE_ALIASES:
            self.assertIn(alias, desc, "工具描述没写渠道 %s" % alias)
        self.assertIn("8 条", desc)
        for gone in ("krea2米山舞", "krea2柔光", "krea2写实", "krea2鬼针草"):
            self.assertNotIn(gone + "`", desc, "描述里还把封存的 %s 当渠道列着" % gone)

    def test_revise_template_lists_all_ten_ids(self):
        """改图管道（`_REVISE_TEMPLATE`）里要写全在卖的 8 条**目录名**。

        它不走 `_MASTER_TEMPLATE`，渠道清单得自己写一份——两处漏一处，
        那条管道就认不出新渠道（用户引用一张图 + 点名 krea2奶油 → 静默走默认档）。
        """
        from app.features.image.direct_gen import _REVISE_TEMPLATE
        for name in KREA2_CHANNELS:
            self.assertIn(name, _REVISE_TEMPLATE, "_REVISE_TEMPLATE 缺 %s" % name)


class MingguiDualLoraTest(unittest.TestCase):
    """`krea2-minggui`（2026-10-15 用户拍板的混搭）的链路锁。

    族里其它条都只有一个 LoRA 槽，铭鬼要**两个**：铭音 0.6 接底模、
    鬼针草 1.0 串在它后面，两个采样器**必须吃链尾**——漏改引用的话
    鬼针草静默不生效（跟 nffa 描边槽踩过的坑同一款），所以逐连线钉住。
    """

    NAME = "krea2-minggui"

    def test_chain_order_and_strengths(self):
        wf = _load(self.NAME)
        base_id, chain = _lora_chain(wf)
        self.assertEqual(wf[base_id]["class_type"], "UnetLoaderGGUF")
        # _lora_chain 从采样器那头往回走，chain[0] = 链尾（鬼针草）
        self.assertEqual([(n, f, st) for n, f, st in chain],
                         [("16", "krea2_鬼针草.safetensors", 1),
                          ("14", "krea2_铭音.safetensors", 0.6)])
        # 两个采样器一律吃链尾 16，不许还有人指着 14
        tail = chain[0][0]
        for s in ("7", "31"):
            self.assertEqual(wf[s]["inputs"]["model"], [tail, 0])
        for nid, node in wf.items():
            if nid == tail:
                continue
            for key, val in node.get("inputs", {}).items():
                if isinstance(val, list) and val and val[0] == "14":
                    self.fail("节点 %s.%s 还挂在铭音槽上，应改指链尾 16" % (nid, key))

    def test_trigger_word_still_baked_in(self):
        """铭音在链上，它的触发词就得带上（已拼进节点 4，别重复）。"""
        wf = _load(self.NAME)
        pos = wf[_stage1(wf)]["inputs"]["positive"][0]
        self.assertEqual(wf[pos]["inputs"]["text"],
                         "meion krea2 style, __MULTI_PROMPTS__")


class NffaChannelTest(unittest.TestCase):
    """`nffa`（2026-10-02 上线）的形状锁。

    它跟上面那 16 个动漫渠道**不是一套骨架**：底模是 Illustrious 系 SDXL
    （`CheckpointLoaderSimple`，不是 UNETLoader），LoRA 是**两个槽串联**
    （画风 `NffaV1.3` → 描边 `add_outline_XL`，2026-10-03 用户按 UI 实测固化），
    而且出图前后固定跑**两段修复**（`FaceDetailer` + YOLO 检测框，先手后脸）。
    所以它用的是自定义节点（comfyui-impact-pack），`test_no_custom_nodes`
    那两条只圈动漫渠道，别把它套进去。

    锁的是结构（谁修手、谁修脸、LoRA 挂在哪、seed 几处），不锁步数/CFG——
    那些是用户随手调的旋钮。零网络、零显卡：只读 `skills/nffa/`。
    """

    NAME = "nffa"

    def _wf(self):
        return _load(self.NAME)

    def test_base_and_two_lora_slots(self):
        """底模 + 两个 LoRA 槽**串联**：画风槽 `NffaV1.3` 挂在底模之后，
        描边槽 `add_outline_XL` 串在它后面，下游一律吃**链尾**。

        链条顺序是本渠道的关键：漏改引用的话下游还挂在画风槽上，
        add_outline 就**静默不生效**（不报错、只是没描边），所以这里
        还要逐条查「除了链尾，还有谁指着画风槽」。
        """
        wf = self._wf()
        ckpt = _one(wf, "CheckpointLoaderSimple")
        self.assertTrue(wf[ckpt]["inputs"]["ckpt_name"]
                        .startswith("waiIllustriousSDXL"),
                        wf[ckpt]["inputs"]["ckpt_name"])
        slots = _all(wf, "LoraLoader") + _all(wf, "LoraLoaderModelOnly")
        self.assertEqual(len(slots), 2, slots)
        # 画风槽：挂在底模之后，双强度 1.0
        style = [k for k in slots
                 if wf[k]["inputs"]["lora_name"].startswith("NffaV1.3")]
        self.assertEqual(len(style), 1, style)
        style = style[0]
        self.assertEqual(wf[style]["inputs"]["strength_model"], 1)
        self.assertEqual(wf[style]["inputs"]["strength_clip"], 1)
        self.assertEqual(wf[style]["inputs"]["model"], [ckpt, 0])
        # 描边槽：串在画风槽之后（0.3 是用户自己调出来那个强度）
        outline = [k for k in slots if k != style][0]
        self.assertEqual(wf[outline]["inputs"]["lora_name"],
                         "add_outline_XL.safetensors")
        self.assertEqual(wf[outline]["inputs"]["model"], [style, 0])
        self.assertEqual(wf[outline]["inputs"]["clip"], [style, 1])
        self.assertEqual(wf[outline]["inputs"]["strength_model"], 0.3)
        # 除了描边槽自己，**不该有人还指着画风槽**——指着它等于绕开了描边
        for nid, node in wf.items():
            if nid == outline:
                continue
            for key, val in node.get("inputs", {}).items():
                if isinstance(val, list) and val and val[0] == style:
                    self.fail("节点 %s.%s 还挂在画风槽 %s 上，应改指链尾 %s"
                              % (nid, key, style, outline))
        self.assertNotIn("Dogma", json.dumps(wf))   # 那台机器上还没这个文件

    def test_two_stage_sampling_then_two_detailers(self):
        """采样骨架：一段 → 1.1× 放大 → 二段 → VAEDecode → 修手 → 修脸 → 存图。

        顺序是本渠道最大的结构差别，**先手后脸**不能颠倒（两段都改像素，
        后者覆盖前者；用户测成功的那张就是这个顺序）。
        """
        wf = self._wf()
        samplers = _all(wf, "KSampler")
        self.assertEqual(len(samplers), 2, samplers)
        up = _one(wf, "LatentUpscaleBy")
        # 按连线认「二段」：吃放大结果的那个采样器——不认编号
        stage2 = [k for k in samplers if wf[k]["inputs"]["latent_image"][0] == up]
        self.assertEqual(len(stage2), 1, "二段采样器没接在放大之后")
        stage1 = [k for k in samplers if k != stage2[0]][0]
        self.assertEqual(wf[up]["inputs"]["samples"][0], stage1)
        self.assertLessEqual(wf[up]["inputs"]["scale_by"], 1.1)
        decode = _one(wf, "VAEDecode")
        self.assertEqual(wf[decode]["inputs"]["samples"][0], stage2[0])
        detailers = _all(wf, "FaceDetailer")
        self.assertEqual(len(detailers), 2, detailers)
        hand = [k for k in detailers
                if wf[k]["inputs"]["image"][0] == decode]
        self.assertEqual(len(hand), 1, "没有一段修复直接吃 VAEDecode")
        face = [k for k in detailers if wf[k]["inputs"]["image"][0] == hand[0]]
        self.assertEqual(len(face), 1, "二段修复没接在一段修复之后（先手后脸）")
        save = _one(wf, "SaveImage")
        self.assertEqual(wf[save]["inputs"]["images"][0], face[0])
        self.assertEqual(wf[save]["inputs"]["filename_prefix"], "Nffa")

    def test_detectors_are_hand_then_face(self):
        wf = self._wf()
        decode = _one(wf, "VAEDecode")
        by_detector = {}
        for k in _all(wf, "FaceDetailer"):
            det = wf[k]["inputs"]["bbox_detector"][0]
            by_detector[wf[det]["inputs"]["model_name"]] = k
        self.assertEqual(sorted(by_detector),
                         ["bbox/face_yolov8m.pt", "bbox/hand_yolov8s.pt"])
        self.assertEqual(wf[by_detector["bbox/hand_yolov8s.pt"]]["inputs"]["image"][0],
                         decode, "修手那段的检测器不该是脸模型")

    def test_prompt_is_bare_placeholder_and_negative_is_baked(self):
        """正向词**不拼任何画风前缀**（krea2 会拼 `Yoneyama Mai Style`），
        负面词写死在工作流里——所以模型再往 prompt 叠一串负面词就是重复。"""
        wf = self._wf()
        texts = [n["inputs"]["text"] for n in wf.values()
                 if n.get("class_type") == "CLIPTextEncode"]
        self.assertIn("__MULTI_PROMPTS__", texts)
        self.assertTrue(any("worst quality" in t for t in texts))
        self.assertNotIn("@kibro", json.dumps(wf))
        # 修手那段的正向词固定写死（跟主提示词无关）
        self.assertTrue(any(t.startswith("good hand") for t in texts))

    def test_one_seed_for_all_four_samplers(self):
        """两个 KSampler + 两个 FaceDetailer 共用**同一个** `__SEED__`——
        caption 只报得出一个数，凑不齐 4 处就说明有人手改过。"""
        raw = _raw(self.NAME)
        self.assertEqual(raw.count("__SEED__"), 4, raw.count("__SEED__"))
        self.assertNotIn("__CHARACTER__", raw)
        self.assertNotIn("__DENOISE__", raw)      # 不支持垫图，没有重绘占位符

    def test_canvas_is_portrait_single(self):
        wf = self._wf()
        lat = wf[_one(wf, "EmptyLatentImage")]["inputs"]
        self.assertEqual((lat["width"], lat["height"]), (1024, 1536))
        self.assertEqual(lat["batch_size"], 1)

    def test_no_i2i_workflow_and_not_whitelisted(self):
        """它明确**不支持图生图**：既没有 `workflow_i2i.json`，也不在
        `_I2I_SKILLS` 里——传 source_image 会当场被拒，别悄悄退回文生图。"""
        from app.tools.normal.generate_image import _I2I_SKILLS
        self.assertNotIn(self.NAME, _I2I_SKILLS)
        self.assertFalse(os.path.exists(
            os.path.join(SKILLS, self.NAME, "workflow_i2i.json")))

    def test_every_link_points_at_an_existing_node(self):
        wf = self._wf()
        for nid, node in wf.items():
            for key, val in node.get("inputs", {}).items():
                if (isinstance(val, list) and len(val) == 2
                        and isinstance(val[0], str)):
                    self.assertIn(val[0], wf,
                                  "nffa 节点 %s.%s 指向不存在的节点 %r"
                                  % (nid, key, val[0]))


class ToolDescriptionBudgetTest(unittest.TestCase):
    """工具描述改成要点式之后，**判据一条都不许丢**（2026-10-04）。

    背景：接本地 ollama 小模型当主对话时，发现「工具描述给太少」和
    「给太多」两头都要命——

    - 给太少：9B 不会主动去 `load_skill`，所以**决策判据必须在工具描述
      里**（什么时候换渠道、什么时候传 source_image、角色名必写…），
      挪进 skill 文档等于这些判据对小模型不可见。
    - 给太多：`generate_image` 一条 description 就吃掉系统头 1/4，
      而 9B 的窗口只有 16384，挤掉的是留给对话的额度。

    所以这次精简的**唯一合法理由**是「渠道画面特征/参数细节在
    `Available Skills` 的一行摘要和 skill 文档里已经有一份」，不是删判据。
    下面这组断言就是防止「下次再精简时顺手把判据也删了」。

    另一条同样重要：渠道名清单在 `skill` 参数里**不再重复**——
    它已经在 `Available Skills` 里逐行列出，重复两遍只是白占位置。
    """

    #: 每一条都是模型必须看到的**判据**，不是渠道细节。
    #: 措辞别锁死（描述本来就会重写），但语义必须在场。
    RULES = {
        "默认渠道": "不传就是默认渠道 silver",
        "别编渠道名": "别编别的 skill 名出来",
        "换渠道门槛": "只有用户点名画风",
        "高清但没更大": "只是形容词 = 别动",
        "clear_soft难分": "分不清也走默认",
        "角色名最前": "名字写在 prompt 最前面",
        "qwen也写名字": "自然语言句子里照样要写名字",
        "用户报名字不省": "原样写进去",
        "认不出要承认": "我没认出来",
        "nffa槽会顶画风": "画风顶掉",
        # 2026-10-11 口径再翻转：明说「图生图 / 照着画 / 复刻」才填 source_image；
        # 引用 / 附图 + 只是提需求 = 照这张改词重画，不垫图。
        "引用图明说图生图才垫": "引用图片：明说「图生图」才垫",
        # 2026-10-17 用户拍板「图生图就走 qwen 这一条路」：原渠道 / 点名渠道
        # 都没有时配 qwen_image_v1，不再是「渠道不用改」。
        "垫图跟原渠道": "两样都没有就配",
        "没骨架别垫": "没有图生图骨架",
        "看图点评不垫": "只是让你看图点评",
        "图生图两条路": "qwen 系两条",
        "动漫垫图重绘已撤掉": "垫图重绘已经从用法里撤掉",
        "引用自己的图沿用渠道": "用那张图当初的渠道",
        "hd3不支持垫图": "不支持垫图",
        "改图只写一句": "不要把整张图重新描述一遍",
        "绝不退回文生图": "绝不退回文生图凭空画一张",
        "一次只改一处": "一次只交代一处改动最稳",
        "nai需开通": "仅限管理员为特定群开通",
        "横版才nai_wide": "才传 nai_wide",
        "竖改横做不到": "别应承",
        "唯一多张渠道": "唯一支持一次出多张",
        "分隔只有它认": "只有 skill=image_gen_v1 认",
        "lora格式": "文件名:强度",
        "seed范围": "0 ~ 4294967295",
    }

    @staticmethod
    def _tool():
        from app.tools.normal.generate_image import tool
        return tool

    def test_every_rule_survives(self):
        tool = self._tool()
        blob = tool["description"] + " " + " ".join(
            (p.get("description") or "")
            for p in tool["parameters"]["properties"].values())
        missing = sorted(k for k, needle in self.RULES.items() if needle not in blob)
        self.assertEqual([], missing,
                         "工具描述精简时丢了这些判据：%s" % "、".join(missing))

    def test_description_stays_lean(self):
        """留个天花板，防止改回去又变成长散文。"""
        desc = self._tool()["description"]
        # 2026-10-08：5000 → 5150。krea2 一条按风格 LoRA 拆成 5 条，
        # description 里那张「渠道清单」必须跟着变长；旧上限只剩 35 字余量，
        # 塞不下 5 个名字 + 两条用法（点名带风格词 / 动漫真人的触发词）。
        # 2026-10-10：5150 → 7000（**用户拍板**：「提示词长度我最多允许你 7000 字」）。
        # 同批改的是【引用图片】段的口径翻转：引用图 + 要画 → 传 source_image、
        # 渠道不用改（silver / silver-hd / 高清三档都有锁构图骨架）。
        # 2026-10-26：7000 → 10000（**用户拍板**：「单次文本长度最大 1 万字，
        # 一万字差不多 5000 token，中转站额度扛得住」）。目的不是灌水，是
        # 允许把「同一参数在不同渠道下的差别」写全，减少模型自己猜的空间。
        self.assertLess(len(desc), 10000,
                        "主 description 涨到 %d 字，越过 1 万字上限" % len(desc))

    def test_hd_jargon_is_not_a_size_request(self):
        """「高清 / 大图」这类词**不能**触发换尺寸档——它俩曾经自相矛盾。

        旧描述里同时写着两句：
          「只说『大图 / 高清』没说多大 → hd_fast_clear」
          「只说『高清』但没提要更大 → 仍然默认 anima_clear」
        一句让它上去、一句让它下来。9B 撞上这句时是随机的：同一句
        「来张高清的初音未来」连跑三次，实测给出「无工具块 /
        hd_fast_clear / 不传」三种结果。

        2026-10-04：**「高清」有两个意思，得按有没有「档」字分开判**——
        用户是照 ComfyUI 里导出的工作流名字说话的（高清三档 / anima），
        那是**点名了尺寸档、必须传**；而光秃秃的「高清 / 清晰 / 画质好」只是
        形容词，**不传**。两条都得写进描述，否则要么吞掉用户点名的档位，
        要么把形容词当换档理由。

        2026-10-07 只剩三档，所以「高清快档 / 高清二档」这两个写法退场，
        `anima` 成为等价的点名词。
        """
        desc = self._tool()["description"]
        # 不带「档」的画质形容词 → 不换档
        self.assertIn("只是形容词 = 别动", desc)
        # 点名的写法 → 必须换
        for token in ("高清三档", "anima", "三档"):
            self.assertIn(token, desc,
                          "描述里必须留着 %s 这种点名写法" % token)
        self.assertIn("当壁纸", desc)
        # 旧的两句自相矛盾的说法，一句都不许再出现
        self.assertNotIn("没说多大 → `hd_fast_clear`", desc)
        self.assertNotIn("仍然默认 anima_clear**，别自作主张上 hd_", desc)

    def test_skill_param_does_not_relist_channels(self):
        """`skill` 参数不逐个列 4 个 hd_3_ 画风。

        `Available Skills` 里已经逐行给出一行摘要（渠道名 + 画风 + 何时用），
        参数描述里再把 `hd_3_soft / hd_3_gloss / hd_3_curvy` 抄一遍是纯浪费，
        这一族压成 `hd_3_<画风>（4 个）`。

        **2026-10-19：上限 400 → 520。** 可选值原来是一份手写枚举，现在改成
        `skills/` 里实际装了什么就生成什么（见 `generate_image._installed_channels`），
        为的是「导出给别人的包只带一个渠道时，模型不会去点没装的名字」。
        机器生成的清单比手写的长几十字，但不再需要人来同步——上限留着的目的是
        防止又写回长散文，不是防止列举渠道本身。
        **2026-10-24 晚：上限 520 → 560。** 一天里多了两个渠道：
        `silverqaq`（silver+qaq 隔离变量实验的临时渠道，测完待删）和
        `sf`（完整版底模渠道，silver-full 缩写，用户起名），每个给清单添
        14 字（`" / 名字"`），当前 534。渠道继续加就继续抬——每次抬都要在
        注释里记清是谁加的。
        """
        param = self._tool()["parameters"]["properties"]["skill"]["description"]
        self.assertIn("Available Skills", param,
                      "应该把渠道清单指到 Available Skills 那份一行摘要")
        # **2026-11-09：上限 560 → 640。** 新增 `anima-2s`（角色扮演生图的
        # 默认渠道，「大大怪，anima 2s」）。⚠️ 抬之前它就已经是 **586** 了——
        # `anima_clear/curvy/gloss/soft` 2026-11-06 从归档放回、`sf` /
        # `semi-thick` / `rs29` 陆续进来，这条上限一直没跟着抬（不是本次才超的）。
        # 再往上加渠道时，先看是不是又漏抬了。
        # **2026-11-28：上限 640 → 700。** 新增三条「二」渠道
        # （`anima-clear-2` / `anima-soft-2` / `anima-gloss-2`，用户点词
        # 「Clear 二 / Soft 二 / Gloss 二」），清单各自 +14 字，当前 **671**。
        self.assertLess(len(param), 700,
                        "skill 参数又涨回 %d 字（精简前是 947）" % len(param))
        # 至少别把四个画风全名逐一抄一遍
        for ch in ("hd_3_soft", "hd_3_gloss", "hd_3_curvy"):
            self.assertNotIn(ch, param,
                             "skill 参数里重复列了 %s（Available Skills 已有一份）" % ch)


class HdTierGuardTest(unittest.TestCase):
    """尺寸档守卫 `_hd_tier_guard`（2026-10-04）。

    为什么描述里已经写了判据、还要这层代码：**9B 执行不了负向规则。**
    实测（qwen3.8-9b-heretic，7 个 case 各 2 遍）——
      · 带「档」的（高清二档 / 高清三档 / 高清快档）→ 5/6 传对 hd_* 档；
      · 不带「档」的（高清 / 高清一点 / 清晰点）→ **只有 1/6 传对**，
        其余传成 hd_fast / hd_2 / hd_3，还有一个干脆没调工具。
    也就是说「别为形容词换档」这条它学不会，而「把形容词当换档理由」学得
    很好。判据本身是确定性的（有没有「档」字 / 有没有像素数字），拿代码判
    一次比指望小模型记住可靠 —— 跟 `_i2i_gate` 同一个证据源、同一套思路。
    """

    @staticmethod
    def _guard(skill, text, default="silver"):
        from app.tools.normal import generate_image as gi
        from app.features.qq import api as qq_api
        with mock.patch.object(qq_api, "current_turn_text",
                               return_value=text):
            return gi._hd_tier_guard(skill, default)

    def test_tier_named_keeps_hd_channel(self):
        """用户报了档位 → 放行，hd_* 原样保留。"""
        for text, why in (
            ("画一张绫华，高清二档", "带档（旧档位词照认）"),
            ("来个鲁迪乌斯，高清三档", "带档"),
            ("画个黑发少女，高清快档", "快档（旧档位词照认）"),
            ("来个二档的", "光说档位"),
            ("来个 anima 的", "说 anima（≡ 三档）"),
            ("要 3072×4608 那张", "直接报像素"),
            ("来张当壁纸的", "明说用途"),
        ):
            for skill in ("hd_3_clear", "hd_3_soft", "hd_3_gloss"):
                got, note = self._guard(skill, text)
                self.assertEqual(skill, got,
                                 "「%s」（%s）报了档位却被降级了" % (text, why))
                self.assertEqual("", note, "放行时不该带回执备注")

    def test_quality_word_only_downgrades(self):
        """只有画质形容词 → 降回默认渠道 + 带回执说明。"""
        for text, hit in (("画一张绫华，高清", "高清"), ("高清一点", "高清"),
                          ("清晰点", "清晰"), ("画质好点", "画质"),
                          ("要精细的", "精细"), ("别太糊", "别太糊")):
            got, note = self._guard("hd_3_clear", text)
            self.assertEqual("silver", got,
                             "「%s」只是画质形容词，不该换 hd_ 档" % text)
            self.assertIn("自动调整", note,
                          "降级必须告诉对方，否则他以为自己要到了大图")
            # %s 忘了替换就会原样出现在给用户看的话里（接缝处就是这么漏的）
            self.assertNotIn("%s", note,
                             "回执里还留着未替换的 %%s 占位符：%r" % note)
            self.assertNotIn("{}%", note)
            # 且要带上原话里**实际命中的那个词**，让他知道是哪个词触发的
            self.assertIn("「%s」" % hit, note,
                          "回执没点名是哪个词触发的降级：%r" % note)

    def test_no_evidence_passes_through(self):
        """网页端（拿不到原话）不拦 —— 没有证据不能当成「他没说要」。"""
        from app.features.qq import api as qq_api
        from app.tools.normal import generate_image as gi
        with mock.patch.object(qq_api, "current_turn_text",
                               return_value=None):
            self.assertEqual("hd_3_clear", gi._hd_tier_guard("hd_3_clear",
                                                             "silver")[0])

    def test_unrelated_text_passes_through(self):
        """既没档位也没画质词 → 判不准，别乱动（可能是引用/上文语境）。"""
        for text in ("照这张画一张", "跟刚才一样的", "再来一张"):
            got, note = self._guard("hd_3_clear", text)
            self.assertEqual("hd_3_clear", got,
                             "「%s」信息不足，不该动模型选的档位" % text)
            self.assertEqual("", note)

    def test_non_hd_skill_untouched(self):
        """非 hd_* 渠道（silver/qwen/krea2/nai）一律不管。"""
        for skill in ("silver", "qwen_image_v1", "krea2", "nai"):
            self.assertEqual(skill, self._guard(skill, "高清一点")[0])

    def test_guard_runs_after_nai_branch(self):
        """守卫必须**排在 NAI 分流之后**。

        NAI 是云端渠道，压根不读本机 skill 目录，画布/档位那套概念对它没有
        意义；把它拦下来降级成 silver 只会让 NAI 根本没画成。
        位置错了不会让任何现有用例变红（`nai` 压根不是 hd_ 前缀，守卫自己
        会放行），所以必须拿源码位置单独钉住。
        """
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        i_nai = src.index("if skill in image_jobs.NAI_SKILLS:")
        # 注意取**第一处**调用：守卫若被挪到 NAI 前面，源码里就会出现两次
        # 调用，只断言「后一处在 NAI 之后」会漏掉它。
        i_guard = src.index("skill, hd_note = _hd_tier_guard("
                            if "skill, hd_note = _hd_tier_guard(" in src
                            else "_hd_tier_guard(")
        self.assertEqual(1, src.count("_hd_tier_guard(skill"),
                         "_generate_image 里守卫被调了不止一次，"
                         "顺序判据会失效——只留一处")
        self.assertLess(i_nai, i_guard,
                        "守卫跑到 NAI 分流前面去了，NAI 会被误降级")
        # 且守卫必须在读 skill 目录之前（降级后要重新解析渠道）
        self.assertLess(i_guard, src.index("skill_data = load_skill(skill)"))

    def test_guard_only_downgrades_never_upgrades(self):
        """只降不升：对方报了「二档」而模型没传 skill，**不在这里补**。

        补了等于代码替模型猜意图，而且猜画风没依据（该 hd_3_clear 还是
        hd_3_soft？）。实测里「报了档却没传」没出现过 —— 9B 是反过来的，
        见到「高清」就乱传，那才是要治的。
        """
        got, note = self._guard(None, "画一张绫华，高清二档")
        self.assertIsNone(got, "守卫只该拦 hd_ → 默认，不该凭空造渠道")
        self.assertEqual("", note)

    def test_receipt_note_survives_source_image(self):
        """垫图分支里 `source_note` 会被 comfy_src.resolve 覆写，
        降级说明必须一起传下去，不能被顶掉。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        self.assertIn("hd_note", src,
                      "垫图分支拿到的 source_note 必须并上 hd_note，"
                      "否则降级提示会被垫图说明顶掉")
        # 且不能是裸赋值（那会丢）
        self.assertNotIn("raw, source_note = comfy_src.resolve", src,
                         "不能直接覆写 source_note，会把降级提示冲掉")



class T2iGuardTest(unittest.TestCase):
    """文生图守卫：对方明说「文生图」→ 不许垫图。

    实测（2026-10-04，qwen3.8-9b-heretic，各跑 2 遍）：对方说
    「不要图生图了，文生图」，9B 两次里一次传了 `source_image`、一次才没传。
    跟 `_hd_tier_guard` 同一个病根——**负向指令它执行不了**。所以代码判。
    """

    def _guard(self, is_i2i, text):
        from unittest import mock
        from app.tools.normal import generate_image as gi
        with mock.patch("app.features.qq.api.current_turn_text", return_value=text):
            return gi._t2i_guard(is_i2i)

    def test_explicit_t2i_drops_source(self):
        for text in ("不要图生图了，文生图", "文生图", "纯文生图",
                     "不要垫图", "别用参考图", "重新生成", "重画一张"):
            ok, note = self._guard(True, text)
            self.assertTrue(ok, "不该拦下整次调用（%s）" % text)
            self.assertIn("文生图", note,
                          "「%s」明说文生图，却没告诉对方已去掉垫图" % text)
            self.assertNotIn("%s", note, "回执里留着未替换的占位符")
            # 回执那边会再套一层「（垫图：%s）」，note 自带括号就变成「（（…））」
            self.assertFalse(note.startswith("（") and note.endswith("）"),
                             "note 自带外层括号，会被回执套成「（（…））」：%r" % note)

    def test_no_intent_keeps_i2i(self):
        """没说文生图 → 不动 i2i，别误伤正常的垫图。"""
        for text in ("改这件外套", "图生图", "垫图重绘", "跑图"):
            ok, note = self._guard(True, text)
            self.assertEqual((ok, note), (True, ""),
                             "「%s」没说文生图，却把垫图去掉了" % text)

    def test_not_i2i_is_noop(self):
        self.assertEqual(self._guard(False, "文生图"), (True, ""))

    def test_web_no_user_text_passes(self):
        """网页端/单测没有原话这个证据源，一律不拦（拿不到证据就别动模型的决定）。"""
        from unittest import mock
        from app.tools.normal import generate_image as gi
        with mock.patch("app.features.qq.api.current_turn_text", return_value=None):
            self.assertEqual(gi._t2i_guard(True), (True, ""))

    def test_gate_runs_before_nai_split(self):
        """必须挡在 NAI 分流之前——NAI 走云端但共用同一个 source_image，
        放后面就会漏判。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        self.assertLess(src.index("_t2i_guard(is_i2i)"),
                        src.index("if skill in image_jobs.NAI_SKILLS:"),
                        "文生图守卫在 NAI 分流之后 → NAI 垫图漏判")

    def test_resets_is_i2i_before_branches(self):
        """改完 source_image 必须重算 is_i2i，否则下面所有分支仍按垫图走。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        i_call = src.index("_t2i_guard(is_i2i)")
        # 紧接着应是清空 + 重算
        tail = src[i_call:i_call + 200]
        self.assertIn('source_image = ""', tail)
        self.assertIn("is_i2i = False", tail)

    def test_note_reaches_receipt(self):
        """改判说明必须进回执通道 source_note，否则对方不知道图变了。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        self.assertIn("hd_note + t2i_note", src,
                      "t2i_note 没并进 source_note，回执里看不到")


class I2iForceRemovedTest(unittest.TestCase):
    """「代码抢在模型前面补垫图」那道反向守卫已删除（2026-10-06 用户拍板）。

    它原来跟 `_i2i_gate` 成对：原话命中机制词而模型没传 `source_image` → 代码
    自己把垫图补上。删它的依据是用户那句话——「改成让 AI 它自己去判断，没有兜底
    没有问题」。**补垫图比拒收更危险**：那是代码替用户决定「这张要拿去垫」，
    一旦词表误命中（「重绘是什么意思」当年就在拦截名单里、却在这条里被算成
    命令），对方拿到的就是一张被垫糊了的图，而他只是问了一句。
    """

    def test_symbol_is_gone(self):
        from app.tools.normal import generate_image as gi
        self.assertFalse(hasattr(gi, "_i2i_force"), "_i2i_force 又回来了")

    def test_no_source_image_means_text_to_image_whatever_the_words_are(self):
        """原话再怎么「像要改图」，模型没传 `source_image` 就是文生图。

        探针：`load_skill` 收到的必须是默认渠道，且**谁都不许去读源图**。
        """
        import inspect
        from unittest import mock
        from app.tools.normal import generate_image as gi
        self.assertNotIn("is_i2i = _i2i", inspect.getsource(gi._generate_image))
        boom = mock.Mock(side_effect=AssertionError("不该去读源图"))
        with mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None), \
                mock.patch.object(gi.char_guard, "check", lambda p: None), \
                mock.patch.object(gi, "load_skill", lambda skill: None), \
                mock.patch.object(gi.comfy_src, "resolve", boom), \
                mock.patch("app.features.qq.api.current_turn_text",
                           return_value="图生图 把衣服换成jk"):
            out = gi._generate_image(prompt="change her coat to red")
        self.assertIn(gi.T2I_DEFAULT_SKILL, out)   # 落默认渠道，没被代码补成垫图

    def test_t2i_guard_is_still_there_but_alone(self):
        """同族的 `_t2i_guard`（明说文生图却不传 source_image）**留着**——
        用户 10-06 点名拆的是图生图那三处，没提这条。这里钉住「没被顺手删掉」，
        也钉住它不再有个反向孪生。
        """
        from app.tools.normal import generate_image as gi
        self.assertTrue(callable(gi._t2i_guard))
        self.assertFalse(hasattr(gi, "_i2i_gate"))


class PromptAskGuardRemovedTest(unittest.TestCase):
    """「要提示词守卫」已删除（2026-10-06 用户拍板），这里钉住**别再加回来**。

    那道闸（原 `generate_image._prompt_ask_guard`）的判据是
    「提示词/种子 + 给我/是什么/停」，只认关键词、不认意图。实测误伤：
    233 群「引用这张图，我要她抓手的手势，角色换成花火」是**改图请求**，
    只因正文带「提示词」三个字就被整单拒掉。

    用户原话：「我们加了太多这种硬编码的规则了，导致 AI 它变得特别傻…
    能就我们让 AI 来做的，我们就直接让 AI 来做，不要为了省那几毛钱」。
    """

    def test_guard_is_gone(self):
        from app.tools.normal import generate_image as gi
        self.assertFalse(hasattr(gi, "_prompt_ask_guard"))
        self.assertFalse(hasattr(gi, "_PROMPT_NOUN_RE"))
        self.assertFalse(hasattr(gi, "_PROMPT_ASK_RE"))

    def test_generate_image_source_has_no_prompt_keyword_gate(self):
        """生图主流程里不许再出现按「提示词」字样拒单的代码。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        # 查调用形态（带括号）：注释里会提到它解释「为什么删」，那是该留的。
        self.assertNotIn("_prompt_ask_guard()", src)

    def test_asking_for_prompt_is_left_to_the_model(self):
        """要词条的原话不再被代码拦——该由模型判（调 recall_image 还是生成）。"""
        import inspect
        from app.tools.normal import generate_image as gi
        src = inspect.getsource(gi._generate_image)
        # 留着这条注释，是给后来人看的：别因为「它又白烧了一张」就加回来。
        self.assertIn("2026-10-06 用户拍板删除", src)


class BriefToolParamTest(unittest.TestCase):
    """简短模式必须**保留** generate_image 的参数级说明（2026-10-04）。

    踩坑记录：brief 最初把参数说明整段砍掉，只留工具级首句
    「调用 ComfyUI 生成图片」。同一条原话「qwen 重绘一下这只手」各跑 3 遍：

      brief 关 → 3/3  skill=qwen_image_v1 + source_image=1   ✅
      brief 开 → 0/3  1 遍压根不调工具、2 遍传
                     source_image='last' / '[233 发来的图片]'（非法值）

    非法值会被 comfy_src._pick 拒掉 → 垫不了图 → 它转而**编造**
    （「✅ 已完成重绘」+ 假 markdown 图片链接，或一本正经地说它没有生图
    能力、建议你去用 Photoshop）。所以这里断言的是**信息不能丢**。
    """

    def _line(self, brief):
        from app.features.chat import agent_prompt as ap
        from unittest import mock
        with mock.patch.dict("os.environ", {"PROMPT_BRIEF":
                                            "1" if brief else "0"}):
            for line in ap._build_tool_list("qq", brief=brief).splitlines():
                if line.startswith("- **generate_image**"):
                    return line
        self.fail("工具列表里没有 generate_image")

    def test_brief_keeps_skill_channel_hint(self):
        line = self._line(True)
        self.assertIn("默认 silver", line, "brief 下丢了默认渠道名")
        self.assertIn("hd_3_", line, "brief 下丢了档位映射")
        self.assertIn("qwen_image_v1", line, "brief 下丢了 qwen 渠道映射")
        # 2026-11-11：新渠道只写进工具描述正文不够，brief 会把它压掉，
        # 模型在 system 头里连「qwen真人」这四个字都看不到。
        self.assertIn("qwen真人", line, "brief 下丢了 qwen-real 的中文点名词")
        self.assertIn("qwen-real", line, "brief 下丢了 qwen-real 的 id")

    def test_qq_system_head_mentions_qwen_real(self):
        from app.features.chat.agent_prompt import build_stable_prompt
        head = build_stable_prompt("qq")
        self.assertIn("qwen真人", head)
        self.assertIn("qwen-real", head)

    def test_brief_keeps_source_image_legal_value(self):
        line = self._line(True)
        self.assertIn("只填数字 1", line,
                      "brief 下没说清 source_image 只认 1 → 模型会传 last/占位符")

    def test_brief_keeps_seed_constraint(self):
        # seed 的坑是「nai 传了直接报错」，属于填错即失败的硬约束。
        self.assertIn("seed", self._line(True))
        self.assertIn("才传", self._line(True))

    def test_brief_other_tools_stay_terse(self):
        # 反向约束：别把 brief 修成「等于没 brief」。2026-10-04 晚白名单
        # 砍成 4 个纯生图工具后，名单外的工具（web_search 等）整行不出现
        # ——比「压短」更彻底。
        from app.features.chat import agent_prompt as ap
        from unittest import mock
        with mock.patch.dict("os.environ", {"PROMPT_BRIEF": "1"}):
            tools = ap._build_tool_list("qq", brief=True)
        for gone in ("web_search", "send_qq_message", "memory_save",
                     "preset_save", "send_sticker", "collect_sticker"):
            self.assertNotIn("**%s**" % gone, tools,
                             "工具 %s 已出白名单，brief 下不该再列出" % gone)
        self.assertIn("**generate_image**", tools, "生图工具必须在场")

    def test_not_brief_unchanged(self):
        # 非 brief 模式**本来就不带**参数级说明（工具级首句 + 完整参数说明
        # 在别处，见 P_IMAGE 那段生图方法）。这里钉住的是「brief 的改动没
        # 顺手把非 brief 也改了」——两条路径的差异必须一直在。
        line = self._line(False)
        self.assertNotIn("=", line.split(":")[0], "非 brief 下参数行不该有 =说明")
        self.assertIn("source_image:string", line)


class CustomChannelTest(unittest.TestCase):
    """用户自定义渠道 silver / jank 必须靠 **AI 提示词** 暴露给模型（2026-10-06）。

    ## 这条锁的来龙去脉

    渠道路由是两条路：① 代码直判 `_parse_channel`（关键词→渠道，硬路由）；
    ② AI 判 `_translate` / `_MASTER_TEMPLATE`（模型自己决定 skill）。

    silver / jank **只走第 ② 条路**——代码不认这俩词（`_parse_channel` 对
    「silver 和泉纱雾」返回 (None, …)），于是交给 `_translate` 的 AI 去决定 skill。
    所以模型必须**在提示词里看到 silver / jank 是合法 skill**，才会传
    `skill="silver"` / `"jank"`。

    2026-10-06 之前的坑：只改了 `generate_image` 的工具描述，但 QQ 直达路径读的是
    `_MASTER_TEMPLATE`，那份渠道清单里没有 silver / jank，模型不知道这俩是合法
    skill，于是落回 anime 档（群聊实录「silver 和泉纱雾」被画成了 hd_3_clear）。

    ## 用户铁律（别破）

    **禁止在 `_parse_channel` 里硬编码 silver / jank 的关键词→渠道映射**
    （那是代码替模型拍板，用户明确不要）。正确做法就是把它写进 AI 提示词，
    让模型自己选。下面的 `test_custom_channels_are_not_hardcoded_in_parser`
    就是钉住这条红线。
    """

    def test_master_template_lists_custom_channels(self):
        """QQ 直达路径的 AI 提示词必须列出这些渠道名。"""
        from app.features.image.direct_gen import _MASTER_TEMPLATE
        for name in ("silver", "jank"):
            with self.subTest(name=name):
                self.assertIn(name, _MASTER_TEMPLATE)

    def test_tool_description_lists_custom_channels(self):
        """agent / 网页路径的工具描述也得提（双保险）。"""
        from app.tools.normal.generate_image import tool
        for name in ("silver", "jank"):
            with self.subTest(name=name):
                self.assertIn(name, tool["description"])

    def test_custom_channels_are_allowed_skills(self):
        """模型传 skill=silver / silver-hd / jank 时，不能被 `_allowed_skills` 拒掉。"""
        from app.features.image.direct_gen import _allowed_skills
        allowed = _allowed_skills()
        for name in ("silver", "jank"):
            with self.subTest(name=name):
                self.assertIn(name, allowed)

    def test_custom_channels_have_workflows(self):
        from app.core.skills import load_skill
        for name in ("silver", "silver-hd", "jank"):
            with self.subTest(name=name):
                data = load_skill(name)
                self.assertIsNotNone(data, name)
                self.assertEqual(data["kind"], "生图", name)
                self.assertIsNotNone(data["workflow"], name)

    def test_custom_channels_are_not_hardcoded_in_parser(self):
        """红线：silver / silver-hd / jank 不许进代码级关键词路由
        （`_FIXED_CHAN_MAP` / 正则），也**不许**写死进 `_FIXED_SKILLS` 允许名单。

        它们靠「落进 skills/ 即是可用渠道」由 `_allowed_skills()` 动态放行
        （见同文件那处改动），而不是写死在任何代码名单里。这条锁保证以后有人
        图省事把它们加进硬路由 / 硬名单时立刻报错——用户明确不要这种硬编码。
        """
        from app.features.image.direct_gen import _FIXED_CHAN_MAP, _FIXED_CHAN_RE, _FIXED_SKILLS
        for name in ("silver", "silver-hd", "jank"):
            with self.subTest(name=name):
                self.assertNotIn(name, _FIXED_CHAN_MAP)
                self.assertNotIn(name, _FIXED_SKILLS)
        # 用户在消息里点名这几个词，也不能被那道正则命中
        self.assertIsNone(_FIXED_CHAN_RE.search("silver 和泉纱雾"))
        self.assertIsNone(_FIXED_CHAN_RE.search("用 jank 画一张"))
        self.assertIsNone(_FIXED_CHAN_RE.search("silver-hd 女骑士"))
        self.assertIsNone(_FIXED_CHAN_RE.search("silver超清 女骑士"))


# ─── anima 的 LoRA 堆叠版（2026-10-11 新增两条）────────────────────

class AnimaLoraChannelTest(unittest.TestCase):
    """`anima-line` / `anima-real` —— 2026-10-11 用户加的两条**独立**动漫渠道。

    ## 为什么是独立渠道，不是第 5、6 个画风

    跟 `hd_3_*` 那一族**不是同一套配方**：一段堆 **6 条 LoRA**（2026-12-13 曾删掉
    `star cat-000022` 0.35 与 `reina_v1_epoch14` 0.8——两条角色 LoRA 把体型往
    成熟丰满拉，纤细/幼态角色对不上；**2026-12-16 站主按成品图
    `Anima_00090_.png` 让原样恢复**，见 `test_shape_is_the_four_lora_recipe`）、二段换
    `silvermoonmix` turbo 底模（**裸接**）、euler 10 + 15 步 cfg 1、latent 只
    放大 1.2×，输出 2456×3686（那一族是 er_sde 20 步 cfg 5 / latent 1.5× /
    3072×4608）。所以名字用**连字符** `anima-line` 而不是 `anima_line`——后者会被
    `ChannelSetTest` 那条「动漫族只剩 4 个」的前缀扫描误当成旧档位。

    ## ⚠️ 点名词**故意不叫「anima柔和」**（同名当天改的）

    初版叫「anima柔和」/`anima-soft`，同日用户拍板改名成「anima线条」/`anima-line`：
    **「柔和」是 `_STYLE_ALIASES` 里活的画风词**（柔和→soft = `hd_3_soft`），拿它
    当点名词就和画风词**双关**了——粉丝群里「高光的地方再柔和一点」这种日常说法
    满地都是，大大怪分不清是形容词还是点名。
    副作用是这套「固定渠道词排在画风解析之前」的 hack 也不用再靠了：
      · 「anima线条」/「anima 线条」/ 字面 id `anima-line` → `anima-line`
      · 「anima柔和」/「anima 柔和」→ 落回 `hd_3_soft`（= 三档 + soft 画风，
        就是它在改名前的本来含义；**没留旧别名**，见下面那条锁）
    `线条` 不在画风表、也不在任何渠道名里，光说「线条」什么都不触发。

    ⚠️ **字面 id 也要在正则里**：只写 `anima\\s*线条` 时，「anima-line」只是不认；
    但同族的 `anima-real` 会落到 `_STYLE_RE`，`real` 被当画风吃掉、正文里留个
    `-real`（2026-10-11 实测）。别把 id 从固定表挪出去。
    """

    NAMES = ("anima-line", "anima-real")

    def test_both_load_as_image_skills(self):
        for name in self.NAMES:
            with self.subTest(name=name):
                data = load_skill(name)
                self.assertIsNotNone(data, name)
                self.assertEqual(data["kind"], "生图", name)
                # 2026-12-16：anima-line 按站主给的成品图恢复成 6 条 LoRA（+2 节点 = 20）；
                # anima-real 仍是 12-13 那版 4 条（18）。
                want = 20 if name == "anima-line" else 18
                self.assertEqual(len(data["workflow"]), want, name)

    def test_qq_can_see_and_use_them(self):
        """白名单（`allows_skill`）与 `_allowed_skills()` 都得放行。

        漏了 `agents/qq/agent.json` 那一份 = 模型看不见，就算传了 skill 也会被
        静默降级成默认档（2026-10-06 silver 实录）。
        """
        from app.core import agents
        from app.core import agents as agent_store
        from app.features.image.direct_gen import _allowed_skills
        allowed = _allowed_skills()
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertTrue(agents.allows_skill("qq", name), name)
                self.assertIn(name, allowed)

    def test_shape_is_the_four_lora_recipe(self):
        """两段采样 + latent 1.2× + LoRA 链 + 裸接的 silvermoonmix 二段。

        **anima-line 2026-12-16 恢复成 6 条**：站主翻出成品图 `Anima_00090_.png`
        让按图里的链原样恢复——detailer 0.35 → star cat 0.35 → MODARE 0.3 →
        cowani 0.8 → detailer 0.8 → reina 0.8（即 12-13 删掉 star cat / reina
        之前的那一套，首条 detailer 也从 0.15 回到 0.35）。代价已知：双 detailer
        会把轮廓/袜口/膝盖拉出硬描边，star cat 与 reina 会把体型往成熟丰满顶。
        **anima-real 仍是 12-13 那版 4 条**（detailer 0.35 → MODARE 0.3 →
        cowani 0.8 → detailer 0.8），没跟着改。
        """
        want_chain = {"anima-line": 6, "anima-real": 4}
        for name in self.NAMES:
            with self.subTest(name=name):
                wf = _load(name)
                self.assertEqual(len(_all(wf, "KSampler")), 2, name)
                self.assertEqual(wf[_upscale(wf)]["inputs"]["scale_by"], 1.2, name)
                _, chain = _lora_chain(wf)
                self.assertEqual(len(chain), want_chain[name], name)
                # 二段底模**裸接**：model 直接来自 UNETLoader，中间没有 LoRA
                ref = wf[_stage2(wf)]["inputs"]["model"]
                self.assertEqual(wf[ref[0]]["class_type"], "UNETLoader", name)
                self.assertTrue(
                    _base_file(wf, ref).startswith("silvermoonmixAnimaEvolved"),
                    name)

    def test_prompt_keeps_the_artist_tags(self):
        """节点 4 = 画师 tag + 质量词 + `__MULTI_PROMPTS__`（用户拍板：都留）。"""
        for name in self.NAMES:
            with self.subTest(name=name):
                text = _load(name)["4"]["inputs"]["text"]
                for tag in ("tianliang_duohe_fangdongye", "ciloranko",
                            "masterpiece", "best quality"):
                    self.assertIn(tag, text, name)
                self.assertTrue(text.endswith("__MULTI_PROMPTS__"), name)
                self.assertIn("worst quality",
                              _load(name)["8"]["inputs"]["text"], name)

    def test_seeds_stay_placeholders(self):
        for name in self.NAMES:
            self.assertEqual(_raw(name).count("__SEED__"), 2, name)

    def test_named_forms_resolve_to_the_new_channels(self):
        from app.features.image.direct_gen import _parse_channel
        for text, want in (("anima线条", "anima-line"),
                           ("anima 线条", "anima-line"),
                           ("anima-line 少女", "anima-line"),
                           ("用 anima-line 画", "anima-line"),
                           ("anima写实", "anima-real"),
                           ("anima 写实 少女", "anima-real"),
                           ("用 anima-real 画", "anima-real")):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], want)

    def test_style_alias_still_wins_for_the_bare_words(self):
        """裸画风词 / 旧点名词都落回 `hd_3_soft`——改名后**双关已消除**。

        三条都是同一件事：「柔和」从头到尾只有一个意思（`_STYLE_ALIASES` 柔和→soft），
        「anima」只是三档。旧点名词**没留别名**，所以「anima柔和」现在也是它。
        谁哪天把「anima柔和」又加回 `_FIXED_CHAN_MAP`，这里立刻红。
        """
        from app.features.image.direct_gen import _parse_channel
        for text in ("柔和 少女", "anima soft", "三档 柔和",
                     "anima柔和", "anima 柔和"):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], "hd_3_soft")

    def test_the_line_word_does_not_collide_with_anything(self):
        """「线条」不是画风词、不是渠道词——光说它什么都不触发。

        这正是选它当点名词的原因：换成它之后，群里「线条干净点」这种日常说法
        不会误锁渠道（`_STYLE_ALIASES` / `_FIXED_CHAN_MAP` 里都没有它）。
        """
        from app.features.image.direct_gen import _parse_channel, _FIXED_CHAN_MAP, _STYLE_ALIASES
        self.assertNotIn("线条", _FIXED_CHAN_MAP)
        self.assertNotIn("线条", _STYLE_ALIASES)
        for text in ("线条", "线条 少女", "线条干净点"):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], None, text)

    def test_no_i2i_skeleton_yet(self):
        """用户拍板「先不做」——所以没有 `workflow_i2i.json`，也**不在** `_I2I_SKILLS`。

        传了 `source_image` 会被当场拒（不是悄悄退回文生图凭空画一张）。
        """
        from app.tools.normal import generate_image as gi
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertNotIn("workflow_i2i.json",
                                 os.listdir(os.path.join(SKILLS, name)), name)
                self.assertNotIn(name, gi._I2I_SKILLS)


class Anima2sChannelTest(unittest.TestCase):
    """`anima-2s` —— 2026-11-09 用户从 anima-line 派生的换底模版。

    用户原话：「基于 anima 线条的基础改造得来……一次采样模型改为
    `miaomiaoRealskin_anima29B10`，二次采样模型改为
    `silvermoonmixAnimaEvolved_v2329BTurbo`，一次采样步长为 10，二次采样步长为 5。
    渠道命名为 anima 2s……这个新渠道将取代 anima 线条，作为新的角色扮演生图的
    默认渠道」，触发词是「大大怪，anima 2s」。

    跟 anima-line 的**骨架差别只有一张底模和采样参数**：4 条 LoRA 同序同强度（
    2026-12-13 删掉 star cat / reina 后剩 4 条）、
    1.2× latent、2x 像素放大、negative 一个都没动。2026-11-09 二次调参后
    两段步数 15 / 10、两段采样器都是 `er_sde`；节点 4 只留 4 个画师 tag
    作固定前缀，质量词实测对 Anima 没影响，已移除。
    """

    NAME = "anima-2s"

    def test_loads_as_image_skill(self):
        data = load_skill(self.NAME)
        self.assertIsNotNone(data, self.NAME)
        self.assertEqual(data["kind"], "生图", self.NAME)
        # 20 → 18：2026-12-13 统一删掉 star cat / reina 两个 LoRA 节点
        self.assertEqual(len(data["workflow"]), 18, self.NAME)

    def test_stage1_is_the_29b_base(self):
        """一段底模 = 2.9B（1.3B 换成它，这就是「29b 的模式」那一半）。"""
        wf = _load(self.NAME)
        base = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
        self.assertEqual(base, "miaomiaoRealskin_anima29B10.safetensors")

    def test_stage2_is_silvermoonmix_and_bare(self):
        """二段 = silvermoonmix turbo，**裸接**（中间不许插 LoRA）。"""
        wf = _load(self.NAME)
        ref = wf[_stage2(wf)]["inputs"]["model"]
        self.assertEqual(wf[ref[0]]["class_type"], "UNETLoader")
        self.assertEqual(wf[ref[0]]["inputs"]["unet_name"],
                         "silvermoonmixAnimaEvolved_v2329BTurbo.safetensors")

    def test_steps_are_15_and_10_both_er_sde(self):
        """一段主导手部结构、二段细化；低步数 + 0.25 重绘容易多手多脚。"""
        wf = _load(self.NAME)
        self.assertEqual(wf[_stage1(wf)]["inputs"]["steps"], 15)
        self.assertEqual(wf[_stage2(wf)]["inputs"]["steps"], 10)
        # cfg 跟 anima-line 一样留 1；rs29 的 cfg 3 是另一条渠道的口径。
        self.assertEqual(wf[_stage1(wf)]["inputs"]["cfg"], 1)
        self.assertEqual(wf[_stage2(wf)]["inputs"]["cfg"], 1)
        self.assertEqual(wf[_stage1(wf)]["inputs"]["denoise"], 1)
        self.assertEqual(wf[_stage2(wf)]["inputs"]["denoise"], 0.25)
        self.assertEqual(wf[_stage1(wf)]["inputs"]["sampler_name"], "er_sde")
        self.assertEqual(wf[_stage2(wf)]["inputs"]["sampler_name"], "er_sde")

    def test_skeleton_is_unchanged_from_anima_line(self):
        """1.2× latent + 2x 像素放大 + 同一串负向；LoRA 链写死比对。

        这个渠道 2026-11-09 从 anima-line 派生，2026-12-13 两边一起删掉
        star cat / reina。**2026-12-16 anima-line 按站主成品图恢复成 6 条后，
        本渠道没跟着改**（仍是 4 条：双 detailer + MODARE 0.3 + cowani 0.8，
        末条是 `Anima_in_real` 0.8，与 anima-line 的分叉点）。所以不再拿
        anima-line 的链当基准，改成本渠道自己的固定清单。
        """
        mine, theirs = _load(self.NAME), _load("anima-line")
        _, chain = _lora_chain(mine)
        want = [
            ("Anima_in_real_update_v2_epoch_20.safetensors", 0.8),
            ("_cowani_epoch_10.safetensors", 0.8),
            ("ANIMA_MODARE_V2.safetensors", 0.3),
            ("anima_context_detailer_base10.safetensors", 0.35),
        ]                                   # 从采样器那端往回数
        self.assertEqual(len(chain), len(want), self.NAME)
        for i, ((_, f, s), (wf_name, wf_s)) in enumerate(zip(chain, want)):
            self.assertEqual((f, s), (wf_name, wf_s), "第 %d 条 LoRA 不符" % (i + 1))
        self.assertEqual(mine[_upscale(mine)]["inputs"]["scale_by"], 1.2)
        up = _all(mine, "UpscaleModelLoader")
        self.assertEqual(len(up), 1, self.NAME)
        self.assertEqual(mine[up[0]]["inputs"]["model_name"],
                         "2x_Ani4Kv2_G6i2_Compact_107500.pth")
        # 2026-11-09：节点 4 只留 4 个画师 tag 作固定前缀，质量词实测对
        # Anima 没有影响，已移除——不再和 anima-line 逐字相等。
        prefix = ("tianliang_duohe_fangdongye, (ask $askzy$:0.6), "
                  "ciloranko, (sho_(sho_lwlw):0.8), ")
        text = mine["4"]["inputs"]["text"]
        self.assertTrue(text.startswith(prefix))
        self.assertEqual(text[len(prefix):], "__MULTI_PROMPTS__")
        for word in ("masterpiece", "best quality", "ultra-detailed",
                     "absurdres", "sensitive"):
            self.assertNotIn(word, text)
        self.assertEqual(mine["8"]["inputs"]["text"],
                         theirs["8"]["inputs"]["text"])
        self.assertEqual(_raw(self.NAME).count("__SEED__"), 2)

    def test_named_forms_resolve(self):
        from app.features.image.direct_gen import _parse_channel, _strip_own_names
        for text, want in (("anima 2s 少女", "anima-2s"),
                           ("anima2s 少女", "anima-2s"),
                           ("anima-2s 少女", "anima-2s"),
                           ("用 anima 2s 画", "anima-2s")):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], want)
        # 生产路径：群里先剥昵称再解析（用户点名「大大怪，anima 2s」）。
        self.assertEqual(
            _parse_channel(_strip_own_names("大大怪，anima 2s，一个少女")),
            ("anima-2s", "一个少女"))

    def test_qq_and_persona_both_use_it(self):
        from app.features.image import char_loras
        from app.core import agents
        from app.core import agents as agent_store
        from app.features.persona import service as persona
        from app.features.image.direct_gen import _allowed_skills
        self.assertTrue(agents.allows_skill("qq", self.NAME))
        self.assertIn(self.NAME, _allowed_skills())
        # 角色 LoRA 要能挂到 2.9B 上（同架构），否则 IP 角色这张图就白挂。
        self.assertIn(self.NAME, char_loras.CHAR_LORA_SKILLS)
        # 用户拍板：取代 anima-line 成为角色扮演生图的默认渠道。
        self.assertEqual(persona.SHOT_SKILL, self.NAME)

    def test_no_i2i_skeleton(self):
        from app.tools.normal import generate_image as gi
        self.assertNotIn("workflow_i2i.json",
                         os.listdir(os.path.join(SKILLS, self.NAME)))
        self.assertNotIn(self.NAME, gi._I2I_SKILLS)


class Anima2nChannelTest(unittest.TestCase):
    """`anima-2n` —— 2026-12-10 用户从 anima-line 派生的第二个换底模版。

    用户原话：「就叫做 anima-2n 吧，然后默认 1024×1536，然后的话那个 2x 放大的
    节点是有函数屏蔽的这个不用担心」。

    跟 `anima-2s` 是两回事（别混）：本渠道**只换一段底模 + 抬一段 cfg**，
    4 条 LoRA（含双 detailer，2026-12-13 删掉 star cat / reina 后剩 4 条）、
    二段 euler 20 步、1.2× latent 全照 anima-line；
    anima-2s 那条是 15/10 步、双 er_sde、第 5 条换 Anima_in_real。
    """

    NAME = "anima-2n"

    def test_loads_as_image_skill(self):
        data = load_skill(self.NAME)
        self.assertIsNotNone(data, self.NAME)
        self.assertEqual(data["kind"], "生图", self.NAME)
        # 18 = 20 个节点里摘掉了 2x 放大的那对（bypass 开着时，见下面那条）
        self.assertGreaterEqual(len(data["workflow"]), 16, self.NAME)

    def test_stage1_is_the_29b_base(self):
        wf = _load(self.NAME)
        base = _base_file(wf, wf[_stage1(wf)]["inputs"]["model"])
        self.assertEqual(base, "miaomiaoRealskin_anima29B10.safetensors")

    def test_stage2_is_silvermoonmix_and_bare(self):
        wf = _load(self.NAME)
        ref = wf[_stage2(wf)]["inputs"]["model"]
        self.assertEqual(wf[ref[0]]["class_type"], "UNETLoader")
        self.assertEqual(wf[ref[0]]["inputs"]["unet_name"],
                         "silvermoonmixAnimaEvolved_v2329BTurbo.safetensors")

    def test_first_pass_is_cfg_3_while_the_turbo_refiner_stays_at_1(self):
        """2.9B 是 bf16 非 turbo，一段 cfg 1 会向均值塌缩（实测发灰发软）。

        二段是 turbo，cfg 1 才是它的正常档，跟着抬到 3 只会把图烧掉。
        """
        wf = _load(self.NAME)
        s1, s2 = wf[_stage1(wf)]["inputs"], wf[_stage2(wf)]["inputs"]
        self.assertEqual(s1["cfg"], 3, "一段必须是 cfg 3")
        self.assertEqual(s2["cfg"], 1, "二段 turbo 保持 cfg 1")
        self.assertEqual(s1["steps"], 20)
        self.assertEqual(s2["steps"], 20)
        self.assertEqual(s1["sampler_name"], "er_sde")
        self.assertEqual(s2["sampler_name"], "euler")
        self.assertEqual(s1["denoise"], 1)
        self.assertEqual(s2["denoise"], 0.25)

    def test_skeleton_is_identical_to_anima_line(self):
        """4 条 LoRA（连双 detailer 都一致），写死比对。

        2026-12-16 anima-line 按站主成品图恢复成 6 条（多了 star cat / reina、
        首条 detailer 回 0.35），**本渠道没跟着改**，仍是 12-13 这版 4 条。
        """
        mine, theirs = _load(self.NAME), _load("anima-line")
        _, chain = _lora_chain(mine)
        want = [
            ("anima_context_detailer_base10.safetensors", 0.8),
            ("_cowani_epoch_10.safetensors", 0.8),
            ("ANIMA_MODARE_V2.safetensors", 0.3),
            ("anima_context_detailer_base10.safetensors", 0.35),
        ]                                   # 从采样器那端往回数
        self.assertEqual(len(chain), 4, self.NAME)
        for i, ((_, f, s), (wf_name, wf_s)) in enumerate(zip(chain, want)):
            self.assertEqual((f, s), (wf_name, wf_s), "第 %d 条 LoRA 不符" % (i + 1))
        self.assertEqual(mine[_upscale(mine)]["inputs"]["scale_by"], 1.2)
        self.assertEqual(mine["8"]["inputs"]["text"],
                         theirs["8"]["inputs"]["text"])
        prefix = ("tianliang_duohe_fangdongye, (ask $askzy$:0.6), "
                  "ciloranko, (sho_(sho_lwlw):0.8), masterpiece, best quality, "
                  "ultra-detailed, absurdres, sensitive, ")
        text = mine["4"]["inputs"]["text"]
        self.assertTrue(text.startswith(prefix))
        self.assertEqual(text[len(prefix):], "__MULTI_PROMPTS__")
        self.assertEqual(_raw(self.NAME).count("__SEED__"), 2)

    def test_canvas_is_1024x1536(self):
        wf = _load(self.NAME)
        latent = _all(wf, "EmptyLatentImage")
        self.assertEqual(len(latent), 1, self.NAME)
        self.assertEqual(wf[latent[0]]["inputs"]["width"], 1024)
        self.assertEqual(wf[latent[0]]["inputs"]["height"], 1536)

    def test_upscale_nodes_are_kept_on_disk_and_the_policy_function_strips_them(self):
        """用户的「函数屏蔽」：节点留在工作流里，运行时由 `bypass_image_upscale()` 摘掉。

        本文件顶部把 `upscale_bypass_enabled` 打了 `lambda: False` 的桩（其余用例
        要看未旁路的完整骨架），所以这里不验 `load_skill()`，直接验那个函数本身：
        磁盘原文必须有 2x 放大这对节点，函数一跑就得消失、SaveImage 回接到 VaEDecode。
        """
        from app.core import skills as _skills
        import copy as _copy
        raw = _skills.load_workflow(os.path.join(SKILLS, self.NAME, "workflow.json"),
                                    apply_policy=False)
        up = _all(raw, "UpscaleModelLoader")
        self.assertEqual(len(up), 1, "磁盘原文里 2x 放大节点必须还在")
        self.assertEqual(raw[up[0]]["inputs"]["model_name"],
                         "2x_Ani4Kv2_G6i2_Compact_107500.pth")
        self.assertEqual(len(_all(raw, "ImageUpscaleWithModel")), 1)

        stripped = _skills.bypass_image_upscale(_copy.deepcopy(raw))
        self.assertEqual(len(_all(stripped, "UpscaleModelLoader")), 0)
        self.assertEqual(len(_all(stripped, "ImageUpscaleWithModel")), 0)
        save = _one(stripped, "SaveImage")
        src = stripped[save]["inputs"]["images"][0]
        self.assertIn(src, stripped, "SaveImage 的上游被摘没了")
        self.assertEqual(stripped[src]["class_type"], "VAEDecode")
        self.assertEqual(len(stripped), len(raw) - 2)

    def test_named_forms_resolve(self):
        from app.features.image.direct_gen import _parse_channel, _strip_own_names
        for text, want in (("anima 2n 少女", "anima-2n"),
                           ("anima2n 少女", "anima-2n"),
                           ("anima-2n 少女", "anima-2n"),
                           ("用 anima 2n 画", "anima-2n")):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], want)
        # 2026-12-10 群里真事：手滑多打一个 b（「animab2n」）也得认出来，
        # 认不出就会被模型自己填的 `anima-2s` 顶掉，白跑一张。
        for text in ("，animab2n", "animab2n", "anima b 2n"):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], "anima-2n")
        # 别把 2s 抢过来（两条只差一个字母）
        self.assertEqual(_parse_channel("anima 2s 少女")[0], "anima-2s")
        self.assertEqual(
            _parse_channel(_strip_own_names("大大怪，anima 2n，一个少女")),
            ("anima-2n", "一个少女"))

    def test_registered_everywhere_a_channel_needs(self):
        from app.core import agents
        from app.features.image import char_loras, lora_lib
        from app.features.image.direct_gen import _allowed_skills
        from app.features.image import routes
        self.assertTrue(agents.allows_skill("qq", self.NAME))
        self.assertIn(self.NAME, _allowed_skills())
        self.assertIn(self.NAME, [c["id"] for c in routes.channels()])
        self.assertEqual(
            routes.channels()[[c["id"] for c in routes.channels()].index(self.NAME)]["label"],
            "anima-2n")
        self.assertIn(self.NAME, char_loras.CHAR_LORA_SKILLS)
        self.assertIn(self.NAME, lora_lib.ANIMA_CHANNELS)
        self.assertEqual(routes.channels()[0]["id"], "silver", "排序没被这条改动带歪")

    def test_timeout_is_more_than_the_default(self):
        """2.9B 比 1.3B 慢：180 秒（默认）咬不住，得单独给到 300。"""
        from app.features.image import jobs
        self.assertEqual(jobs.SKILL_TIMEOUTS.get(self.NAME), 300)

    def test_no_i2i_skeleton(self):
        from app.tools.normal import generate_image as gi
        self.assertNotIn("workflow_i2i.json",
                         os.listdir(os.path.join(SKILLS, self.NAME)))
        self.assertNotIn(self.NAME, gi._I2I_SKILLS)


class AnimaGuizhencaoTest(unittest.TestCase):
    """`anima-guizhencao` —— 2026-10-15 用户加的第三条独立动漫渠道。

    跟 `anima-line` / `anima-real`（两段 6 LoRA cfg 1）**不是一套配方**：
    单段 er_sde 30 步 **cfg 4**（负向生效）、7 条 LoRA（鬼针草三代 +
    4 条画风/画师）、无 latent 中间放大、末尾 2x Ani4K，输出 2048×3072。
    所以它**不进** `AnimaLoraChannelTest.NAMES`，链路在这里单独钉。

    前缀 `@4x0style, @gu1ugu1u, @khsty1e, @gpt-image-2, ...` 是**固定的**
    （2026-10-15 用户拍板），用户的提示词拼在它后面。
    """

    NAME = "anima-guizhencao"

    def test_loads_as_image_skill(self):
        data = load_skill(self.NAME)
        self.assertIsNotNone(data, self.NAME)
        self.assertEqual(data["kind"], "生图", self.NAME)

    def test_qq_can_see_and_use_it(self):
        from app.core import agents
        from app.core import agents as agent_store
        from app.features.image.direct_gen import _allowed_skills
        self.assertTrue(agents.allows_skill("qq", self.NAME), self.NAME)
        self.assertIn(self.NAME, _allowed_skills())

    def test_shape_is_the_single_pass_seven_lora_recipe(self):
        wf = _load(self.NAME)
        samplers = _all(wf, "KSampler")
        self.assertEqual(len(samplers), 1, self.NAME)
        self.assertEqual(wf[samplers[0]]["inputs"]["cfg"], 4, self.NAME)
        self.assertEqual(wf[samplers[0]]["inputs"]["steps"], 30, self.NAME)
        # 无 latent 中间放大：KSampler 直出 → VAEDecode → 2x Ani4K
        self.assertEqual(_all(wf, "LatentUpscaleBy"), [], self.NAME)
        up_model = _all(wf, "UpscaleModelLoader")
        self.assertEqual(len(up_model), 1, self.NAME)
        self.assertTrue(_all(wf, "ImageUpscaleWithModel"), self.NAME)
        base_id, chain = _lora_chain(wf)
        self.assertEqual(wf[base_id]["class_type"], "UNETLoader", self.NAME)
        self.assertEqual(_base_file(wf, [base_id, 0]),
                         "anima_aestheticV11.safetensors", self.NAME)
        # 链序 + 强度（_lora_chain 从采样器往回走，chain[0] = 链尾）
        self.assertEqual([(n, f, st) for n, f, st in chain], [
            ("34", "Artist-Style-gulugulu.safetensors", 0.5),
            ("31", "Artist-Style-khstyle.safetensors", 0.5),
            ("30", "anima_鬼针草_v4.0.safetensors", 0.5),
            ("29", "snima_鬼针草_V3.9.safetensors", 0.5),
            ("28", "Style-Onineko.safetensors", 0.3),
            ("15", "Style-gpt-image-2.safetensors", 0.35),
            ("16", "anima_鬼针草_2.2.safetensors", 0.35),
        ], self.NAME)
        # 采样器必须吃链尾，不许有人还挂在中间某条上
        tail = chain[0][0]
        self.assertEqual(wf[samplers[0]]["inputs"]["model"], [tail, 0], self.NAME)

    def test_prefix_is_fixed_and_prompt_appends_after_it(self):
        """前缀一字不动：4 个 @ 记号 + 质量词，`__MULTI_PROMPTS__` 永远在最后。"""
        text = _load(self.NAME)["4"]["inputs"]["text"]
        self.assertTrue(text.startswith(
            "@4x0style, @gu1ugu1u, @khsty1e, @gpt-image-2, "
            "masterpiece, absurdres, very aesthetic, best quality, "
            "highres, newest, score_9, score_8, "), text)
        self.assertTrue(text.endswith("__MULTI_PROMPTS__"), text)
        # cfg 4 → 负向真实生效，也得在
        self.assertIn("bad anatomy", _load(self.NAME)["8"]["inputs"]["text"],
                      self.NAME)

    def test_seed_is_a_single_placeholder(self):
        self.assertEqual(_raw(self.NAME).count("__SEED__"), 1, self.NAME)

    def test_named_forms_resolve_to_it(self):
        from app.features.image.direct_gen import _parse_channel
        for text, want in (("anima鬼针草", self.NAME),
                           ("anima 鬼针草", self.NAME),
                           ("anima-guizhencao 少女", self.NAME),
                           ("用 anima-guizhencao 画", self.NAME)):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], want)

    def test_bare_word_now_lands_on_krea2(self):
        """裸「鬼针草」→ **krea2** 那条（2026-10-16 用户拍板改口径）。

        旧口径（已推翻）：两边同名，光说「鬼针草」谁也别抢、不触发。
        用户拍板：无前缀时落 krea2；要 anima 那条的打全名「anima鬼针草」。
        """
        from app.features.image.direct_gen import _parse_channel
        self.assertEqual(_parse_channel("krea2鬼针草 少女")[0], "krea2-guizhencao")
        self.assertEqual(_parse_channel("anima鬼针草 少女")[0], "anima-guizhencao")
        for text in ("鬼针草", "鬼针草 少女"):
            with self.subTest(text=text):
                self.assertEqual(_parse_channel(text)[0], "krea2-guizhencao", text)

    def test_no_i2i_skeleton(self):
        from app.tools.normal import generate_image as gi
        self.assertNotIn("workflow_i2i.json",
                         os.listdir(os.path.join(SKILLS, self.NAME)), self.NAME)
        self.assertNotIn(self.NAME, gi._I2I_SKILLS)


class MossFourStepRetiredTest(unittest.TestCase):
    """moss 4 步档（`skills/moss/`）2026-10-28 下架。

    用户原话「moss 4步长删除掉吧，这个渠道已经被 moss 8步长替代了」。
    处理方式跟 `krea2` / `anima_*` 一样，走 `app/skills.ARCHIVED_SKILLS`：
    **对外不吐、点名不到**，但目录原地保留——它现在是 4 步 DMD 链
    （`SamplerCustomAdvanced` + `step_codes`）唯一的测试样本，
    `test_comic_render_opts` 靠它钉「custom 链步数不可改、尺寸可改」。
    """

    def test_hidden_from_channel_lists(self):
        """`list_skills()` 不吐它 → 跑图台 / 漫画工作台 / 管理页都看不到。"""
        self.assertNotIn("moss", list_skills())

    def test_still_loadable_from_disk(self):
        """屏蔽只挡「对外可见」这一层，文件还在，`load_skill()` 照样能读。"""
        data = load_skill("moss")
        self.assertIsNotNone(data)
        self.assertEqual(data["kind"], "生图")
        self.assertIsNotNone(data["workflow"])

    def test_gen_pad_offers_only_one_moss_channel(self):
        """2026-10-28 晚起 MOSS 步数档**只有 `moss-qunyou` 一条**（25 步）。

        用户原话「我们 moss 以后就一个 25 步长的渠道即可，8 步长效果很差」——
        `moss8` / `moss50` / `moss_page` 已经跟 4 步 `moss` 一样进
        `ARCHIVED_SKILLS`，跑图台的渠道清单里这四个名字都应该消失。
        （横版 `moss-wide` 与光影 1/2 已于 10-29 下架，见 MossTwoChannelTest。）
        """
        from app.features.image.routes import channels
        ids = {c["id"] for c in channels()}
        for gone in ("moss", "moss8", "moss50", "moss_page"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, ids)
        self.assertIn("moss-qunyou", ids)

    def test_moss_comic_runs_thirty_steps_while_the_pad_template_stays_20(self):
        """漫画台 30 步 / cfg 3.5，跑图台模板 20 步 / cfg 3.0。

        **这是刻意分档，不是漂移。** 两边的取值路径本来就不一样：

        · 跑图台直接吃 `skills/moss-qunyou/workflow.json` → 20 步 / cfg 3.0，
          用户在跑图台可以手填覆盖；步数沿革：25 步（初始）→ 12-07 因真 OOM
          临时压到 8 步 → 12-10 用户拍板回到 20 步（「8 步效果太垃圾」），
          画布同时从 1024×1024 改到 1024×1536；
        · 漫画台 `_draw()` 提交前按 `moss_api.STEPS / CFG` 覆写 → 30 步 / cfg 3.5，
          六格版式（每格仅 341px 宽）留一点采样余量。

        所以这里不要求两处相等，但**两边的值都必须写死断言**：任何一边被手滑
        改掉（作者、编辑器、一次 merge），这里立刻红。
        """
        from app.features.comic import moss_api

        wf = load_skill("moss-qunyou")["workflow"]
        samplers = [n for n in wf.values()
                    if n.get("class_type") in ("KSampler", "KSamplerAdvanced")]
        self.assertEqual(len(samplers), 1)
        self.assertEqual(samplers[0]["inputs"]["steps"], 20)     # 跑图台模板
        self.assertEqual(samplers[0]["inputs"]["cfg"], 3.0)
        latent = [n for n in wf.values()
                  if n.get("class_type") == "EmptyFlux2LatentImage"][0]["inputs"]
        self.assertEqual((latent["width"], latent["height"]), (1024, 1536))
        self.assertEqual(moss_api.STEPS, 30)                     # 漫画台覆写
        self.assertEqual(moss_api.CFG, 3.5)
        self.assertEqual(moss_api.SKILL, "moss-qunyou")

    def test_nai5_slot_is_on_by_default(self):
        """nai5（8 号槽）模板默认开——QQ 侧没有面板，全靠模板兜底。

        前缀由 `lora_slots.nai5_prefix` 按这个状态动态拼（见
        test_lora_slots.py），这里只钉模板事实。
        """
        wf = load_skill("moss-qunyou")["workflow"]
        toggles = [n for n in wf.values()
                   if n.get("class_type") == "MOSSLoRAToggle"]
        self.assertEqual(len(toggles), 1)
        inp = toggles[0]["inputs"]
        self.assertEqual(inp.get("lora_8"), "moss-nai5.safetensors")
        self.assertTrue(inp.get("on_8"))


class MossTwoChannelTest(unittest.TestCase):
    """2026-10-29 用户拍板：moss 只留 2 条渠道。

    - `moss-qunyou`（裸「moss」）= **只挂 8 号 nai5 一个 LoRA**
    - `moss-light`（显示名 moss光影）= 原来那套四件套（5/8/10/12）
    横版 `moss-wide` 与光影 1/2 同日下架，目录移到 `skills/_off/`。
    """

    LIGHT_SLOTS = {5: 1.5, 8: 0.8, 10: 0.8, 12: 0.8}

    def test_only_two_moss_channels_are_listed(self):
        from app.features.image.routes import channels
        ids = {c["id"] for c in channels()}
        self.assertIn("moss-qunyou", ids)
        self.assertIn("moss-light", ids)
        for gone in ("moss", "moss8", "moss50", "moss_page",
                     "moss-wide", "moss-light1", "moss-light2"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, ids)

    def test_default_channel_only_has_nai5(self):
        wf = load_skill("moss-qunyou")["workflow"]
        toggles = [n for n in wf.values()
                   if n.get("class_type") == "MOSSLoRAToggle"]
        self.assertEqual(len(toggles), 1)
        inp = toggles[0]["inputs"]
        on = {i: round(float(inp.get("strength_%d" % i)), 4)
              for i in range(1, 15) if inp.get("on_%d" % i)}
        self.assertEqual(on, {8: 0.8})
        self.assertEqual(inp.get("lora_8"), "moss-nai5.safetensors")
        # 默认档前缀整段清空：nai5 触发词由 lora_slots 动态拼，写死会重复
        text = [n for n in wf.values()
                if n.get("class_type") == "CLIPTextEncode"][0]["inputs"]["text"]
        self.assertEqual(text.split("__MULTI_PROMPTS__")[0], "")

    def test_light_keeps_the_four_slot_combo(self):
        wf = load_skill("moss-light")["workflow"]
        inp = [n for n in wf.values()
               if n.get("class_type") == "MOSSLoRAToggle"][0]["inputs"]
        got = {i: round(float(inp.get("strength_%d" % i)), 4)
               for i in range(1, 15) if inp.get("on_%d" % i)}
        self.assertEqual(got, self.LIGHT_SLOTS)

    def test_light_same_skeleton_as_the_default(self):
        """同骨架：1024×1536 / 20 步 / cfg 3 —— 别偷偷改尺寸或步数。

        步数 25 → 20 是 2026-12-10 用户拍板，与 `moss-qunyou` 同步（原话
        「改成 20 步长」「8 步长效果太垃圾」）。
        """
        wf = load_skill("moss-light")["workflow"]
        lat = [n for n in wf.values()
               if n.get("class_type") == "EmptyFlux2LatentImage"][0]
        self.assertEqual((lat["inputs"]["width"],
                          lat["inputs"]["height"]), (1024, 1536))
        ks = [n for n in wf.values()
              if n.get("class_type") in ("KSampler", "KSamplerAdvanced")][0]
        self.assertEqual(ks["inputs"]["steps"], 20)
        self.assertEqual(ks["inputs"]["cfg"], 3)

    def test_light_bakes_the_nai5_prefix(self):
        """光影档挂着 nai5，但 `NAI5_SKILL` 只认 moss-qunyou，
        动态前缀不会给它拼——所以触发词必须烘焙在模板固定前缀里。"""
        from app.features.image import lora_slots
        wf = load_skill("moss-light")["workflow"]
        text = [n for n in wf.values()
                if n.get("class_type") == "CLIPTextEncode"][0]["inputs"]["text"]
        self.assertIn(lora_slots.NAI5_PREFIX, text)
        self.assertEqual(lora_slots.nai5_prefix("moss-light"), "")

    def test_aliases(self):
        from app.features.image import direct_gen
        for text, want in (("moss 一只猫", "moss-qunyou"),
                           ("moss光影 一只猫", "moss-light"),
                           ("moss 光影 少女", "moss-light"),
                           ("moss-light 猫", "moss-light"),
                           ("moss光影1 猫", "moss-light"),
                           ("moss光影2 猫", "moss-light"),
                           ("moss光影3 猫", "moss-light"),
                           ("moss-light1 猫", "moss-light"),
                           # 横版渠道下架后，老说法落回竖版默认，不报未知
                           ("moss横屏 风景", "moss-qunyou"),
                           ("moss-wide 风景", "moss-qunyou")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text)[0], want)

    def test_timeouts_and_whitelist(self):
        from app.features.image import jobs as image_jobs
        self.assertEqual(image_jobs.SKILL_TIMEOUTS.get("moss-qunyou"), 420)
        self.assertEqual(image_jobs.SKILL_TIMEOUTS.get("moss-light"), 420)
        for gone in ("moss-wide", "moss-light1", "moss-light2"):
            self.assertNotIn(gone, image_jobs.SKILL_TIMEOUTS)
        import json as _json
        with open("agents/qq/agent.json", encoding="utf-8") as f:
            agent = _json.load(f)
        skills = agent.get("skills", [])
        self.assertIn("moss-qunyou", skills)
        self.assertIn("moss-light", skills)
        for gone in ("moss-wide", "moss-light1", "moss-light2"):
            self.assertNotIn(gone, skills)

    def test_gen_pad_shows_the_chinese_label(self):
        """跑图台渠道列表显示中文名（skill.md 的 `label`），id 仍是 ASCII。"""
        from app.features.image.routes import channels
        by_id = {c["id"]: c for c in channels()}
        self.assertEqual(by_id["moss-light"]["label"], "moss光影")
        self.assertEqual(by_id["moss-light"]["steps"], "20")


class JiguangSingleChannelTest(unittest.TestCase):
    """`krea2-jiguang-1x`（极光单次）—— 2026-11-17 新增的第二条极光。

    用户原话：「加装一个 krea2 生图，极光的，然后设置单次采样，然后分辨率是
    1024x1536」；三个岔路当场拍板：**新增独立渠道不动老极光**、**末尾不挂
    2x 超分（成品就 1024×1536）**、**步数照抄极光第一段的 8 步**。

    这条渠道存在的意义就是「不放大」，所以断言主体是 **NotIn**：没有 latent
    放大、没有第二段 KSampler、没有像素超分。哪天有人「顺手」给它补回放大链，
    它就和 `krea2-jiguang` 完全一样了，还占掉一个渠道名——这里拦下来。
    """

    NAME = "krea2-jiguang-1x"

    def setUp(self):
        from app.core.skills import load_workflow
        path = os.path.join(SKILLS, self.NAME, "workflow.json")
        self.wf = load_workflow(path)
        self.assertIsNotNone(self.wf, "workflow.json 读不出来")

    def _node(self, cls):
        hits = _all(self.wf, cls)
        self.assertEqual(len(hits), 1, "%s 应该正好一个，实际 %s" % (cls, hits))
        return self.wf[hits[0]]["inputs"]

    def test_one_sampler_only(self):
        """只有一段采样：8 步 / cfg 1 / denoise 1 / euler + simple。"""
        ks = self._node("KSampler")
        self.assertEqual(ks["steps"], 8)
        self.assertEqual(ks["cfg"], 1)
        self.assertEqual(ks["denoise"], 1)
        self.assertEqual(ks["sampler_name"], "euler")
        self.assertEqual(ks["scheduler"], "simple")

    def test_no_upscale_chain_at_all(self):
        """整条放大链都不该出现——这是它和 `krea2-jiguang` 的唯一区别。"""
        for cls in ("LatentUpscaleBy", "UpscaleModelLoader",
                    "ImageUpscaleWithModel"):
            self.assertEqual(_all(self.wf, cls), [], cls)

    def test_canvas_is_1024x1536_and_goes_straight_to_save(self):
        """1024×1536 → KSampler → VAEDecode → SaveImage，中间不插任何节点。"""
        latent_ids = _all(self.wf, "EmptyLatentImage")
        self.assertEqual(len(latent_ids), 1)
        latent = self.wf[latent_ids[0]]["inputs"]
        self.assertEqual((latent["width"], latent["height"]), (1024, 1536))

        sampler_id = _all(self.wf, "KSampler")[0]
        self.assertEqual(self.wf[sampler_id]["inputs"]["latent_image"],
                         [latent_ids[0], 0])

        decode_id = _all(self.wf, "VAEDecode")[0]
        self.assertEqual(self.wf[decode_id]["inputs"]["samples"],
                         [sampler_id, 0])
        save = self._node("SaveImage")
        self.assertEqual(save["images"], [decode_id, 0])
        self.assertEqual(save["filename_prefix"], "Krea2_jiguang_1x")

    def test_single_seed_placeholder(self):
        """单段 → 原文只有一个 `__SEED__`（两段渠道是两个）。"""
        self.assertEqual(_raw(self.NAME).count("__SEED__"), 1)

    def test_same_lora_as_full_jiguang(self):
        """挂同一个极光 LoRA，只挂 model、强度 1.0（同族传统）。"""
        lora = self._node("LoraLoaderModelOnly")
        self.assertEqual(lora["lora_name"], "krea2_极光旧梦L-1.1.safetensors")
        self.assertEqual(lora["strength_model"], 1)
        self.assertEqual(lora["model"], ["1", 0])      # GGUF 底模，不挂 clip

    def test_not_a_copy_of_full_jiguang(self):
        """两份工作流不能是同一份文件（复制目录后忘了改的经典翻车）。"""
        self.assertNotEqual(_raw(self.NAME), _raw("krea2-jiguang"))

    def test_landscape_swaps_to_1536x1024(self):
        """横屏走 `landscape_workflow()` 自动对调，成品跟着横过来。"""
        from app.features.image.jobs import landscape_workflow
        wide = landscape_workflow(self.wf)
        latent_id = _all(wide, "EmptyLatentImage")[0]
        latent = wide[latent_id]["inputs"]
        self.assertEqual((latent["width"], latent["height"]), (1536, 1024))
        # 原对象不能被就地改（静默重抽会递归调 process，改两次等于没改）
        orig = _all(self.wf, "EmptyLatentImage")[0]
        self.assertEqual((self.wf[orig]["inputs"]["width"],
                          self.wf[orig]["inputs"]["height"]), (1024, 1536))

    def test_shows_up_on_gen_pad_with_chinese_label(self):
        """跑图台渠道列表自动带出来（`_allowed_skills` 扫目录 + SKILL.md label）。"""
        from app.features.image.routes import channels
        by_id = {c["id"]: c for c in channels()}
        self.assertIn(self.NAME, by_id)
        self.assertEqual(by_id[self.NAME]["label"], "极光单次")
        self.assertEqual(by_id[self.NAME]["steps"], "8")

    def test_no_extra_timeout_entry(self):
        """不单独配超时——1024×1536 单段比完整版快得多，吃 180 兜底就够。

        完整版 `krea2-jiguang` 是 300 秒（它要到 3328×4864）。这条要是也进
        `SKILL_TIMEOUTS`，说明有人把它当成完整版在调，先回来看这条测试。
        """
        from app.features.image import jobs as image_jobs
        self.assertNotIn(self.NAME, image_jobs.SKILL_TIMEOUTS)


if __name__ == "__main__":
    unittest.main()
