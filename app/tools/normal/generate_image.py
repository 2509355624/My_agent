"""ComfyUI 生图工具"""

import os
import logging
import re

import requests
import json
import random
from flask import request
from app.features.image import comfy_src
from app.features.image import jobs as image_jobs
from app.features.image import char_guard
from app.features.image import nai as nai_mod
from app.core.cancel import Cancelled, is_cancelled
from app.config import (COMFYUI_URL, DISABLED_IMAGE_SKILLS,
                        IMAGE_DEFAULT_SKILL, QQ_AGENT_ID)
from app.core.skills import load_skill, load_workflow

log = logging.getLogger("generate_image")


# 支持图生图（垫图）的 skill。本机有**两种图生图，机制不一样，别当成一件事**：
#
#   ① **重绘** = 动漫 12 档（`anima_*` / `hd_fast_*` / `hd_2_*`）。
#      **2026-10-07 起这 12 个渠道已「屏蔽」**（目录还在原地、`load_skill` 照样
#      能加载，但 `list_skills()` 不再吐它们——见 `app/skills.ARCHIVED_SKILLS`），
#      所以它们**不再是可点名的渠道**，图生图这条路也就没有入口了。
#      （三档 `hd_3_*` 从来就没给过 i2i 骨架，所以这一族整条路是断的。）
#      `LoadImage → VAEEncode` 把源图编成 latent，一段 KSampler 在**它上面**
#      按 denoise 0.6 重新采样：构图大致还在，但整张画面都是重画的。
#   ② **编辑** = `qwen_image_v1`（2026-10-02 开放）。
#      源图**不进 latent**，而是当参考图送进 `TextEncodeQwenImage21`——一路进
#      视觉 token（模型「看见」这张图），一路进 conditioning 的
#      `reference_latents`（按位置拼进序列）。KSampler 吃的是那个节点吐出来的
#      **空 latent**，所以 denoise **写死 1**：它是「从零采样、但被参考图钉住」，
#      给它 0.6 等于在一个全零 latent 上减半噪声，位置信息直接乱掉。
#      「把外套换成红色，其余不动」这种**只改一处**的请求是它最强，
#      动漫档的重绘做不到这个精度。**但它是慢渠道**：一套权重 10.5GB，实测一张
#      要 1~2 分钟（anime 20~30 秒），所以**它不是图生图的默认渠道**——
#      2026-10-02 用户明确：「不要让 AI 默认就用 qwen，太耗时」。
#
# 该不该垫图（传不传 `source_image`）**由 AI 判**，代码不设关键词闸
# （2026-10-06 用户拍板：原先那三处「扫本轮原话找图生图/垫图/改图/重绘」的
# 硬编码全删——`_i2i_gate` 拒收、`_i2i_force` 反向补垫图、`direct_gen._i2i_intent`
# 路由，一份词表三个消费点。用户原话：「没有兜底没有问题，大模型自己就知道
# 怎么去做，我们不需要代码去给它硬兜底」。他早就不跑本地 9B，改走 API 大模型，
# 当年「小模型一看见引用图就想改图」那个病根已经不成立）。
# 于是这条边界**只写在文案里**，共三处，改行为要三处一起改：
#   1. 本文件末尾的工具描述与 `source_image` / `prompt` 参数说明；
#   2. `agent_prompt._TOOL_HINTS` 的 generate_image 条目；
#   3. `direct_gen._MASTER_TEMPLATE` / `_REVISE_TEMPLATE` 的【图生图】段。
# 文案口径（2026-11-18 最终版）：**引用图 + 明确指向这张图改局部**才填
# `source_image`——「换掉这件衣服 / 去掉眼镜 / 手指改成 5 个 / 修某个局部」
# 都算；渠道优先沿用原渠道（有 i2i 骨架才留：qwen 系、krea2-jiguang），
# 没有骨架或查不到原渠道就落 qwen_image_v1。
# **引用图 + 要另一张画面（换姿势 / 换角度 / 要全身照 / 重画一版）→ 不垫**：
# 拿那张图当初的提示词把新需求并进去、沿用原渠道文生图重画。
# **没有引用图、只说「换成白裙子」→ 同样是改提示词文生图，不是图生图。**
# 模糊指令交给 AI 判断，代码不写关键词闸门。
#
# ⚠️ 动漫档（`anima_*` / `hd_*`）的**垫图重绘**仍然**已经从文案里撤掉**：不是后端
# 关了（`_I2I_SKILLS` 照旧放行，真传了照样能跑），而是用户口径「Anima 改图最差劲，
# 图生图只要 qwen 一条途径」。2026-10-07 那 12 个渠道又被**屏蔽**了
# （`app/skills.ARCHIVED_SKILLS`），所以模型连名字都看不到、更点不到。
# **别再往提示词里写回「照那张的构图重画用动漫档」。**
#
# 2026-10-10 补了**另一种** i2i，落在 6 个在售渠道上：`silver` / `silver-hd` /
# `hd_3_×4`（见 `_I2I_LLLITE_SKILLS`）。它**不是垫图重绘**——`EmptyLatentImage`
# 留着、一段 denoise 仍是 1.0，参考图只走 LLLite 支路给模型注入构图条件，
# 出图是重新画的、尺寸也仍是本档画布（silver 1228×1843 / hd_3 3072×4608）。
# 用户口径：「图生图（在这张图上改）依旧是给到 qwen 的明确指令；引用图片然后跑图，
# 走这个新的」。实测耗时 **+0 秒**、同 seed 完全可复现（像素差 0.0000）、
# 提示词与参考图冲突时**提示词赢**（32 维 FiLM 装不下空间布局，别宣传成姿态复刻）。
# 骨架由 `_make_i2i_workflows.py --only lllite` 生成，插入点在「一段 KSampler
# 的 model 源」后面（通常是 LoRA 链尾，二段不碰）。**改那条链要重跑脚本。**
# ⚠️ 依赖 `models/model_patches/anima-lllite-any-test-like-v2.safetensors`；
# 本机 `ComfyUI_v037/extra_model_paths.yaml` 没有 `model_patches` 项，那份补丁是
# 手工拷进 `models/model_patches/` 的——换机器不加那一行这条链会静默失败。
#
# 「三档太贵所以不给 i2i」那条**已作废**：150 秒是 3060 笔记本上量的，5070 上
# hd_3 实测 ~50 秒，用户 2026-10-10 明确要求上。
#
# ① 垫图重绘的骨架（`workflow_i2i.json`）由 `_make_i2i_workflows.py` 从同目录的
# 文生图骨架生成：删 EmptyLatentImage、加 LoadImage + VAEEncode、一段 denoise
# 换占位符。二段的放大倍率照抄不动——所以出图尺寸是「源图缩到本档画布长边」再乘它。
# **这 12 份骨架还在磁盘上**（屏蔽不挪文件），但对应的渠道不可点名了。
# ② qwen 的编辑式改图：骨架是**手写**的 `skills/qwen_image_v1/workflow_i2i.json`
# （跟上面那个生成脚本无关，机制完全不同），denoise 定死在文件里 = 1。
# 2026-10-07 加 `qwen-hd`：同一份手改骨架，只把末尾放大换成 4x（node 60），
# 所以「qwen 超清 + 垫图改图」也走得通。（放大模型 2026-10-08 换成
# `4x-AnimeSharp.pth`——原 `4xUltrasharpV10` 出图常超 32 MiB 被腾讯拒收。）
_I2I_TIERS = ("anima", "hd_fast", "hd_2")   # 垫图重绘那 12 个（全是已屏蔽的旧档）
_I2I_STYLES = ("clear", "soft", "gloss", "curvy")
_I2I_ANIMA_SKILLS = tuple(t + "_" + s for t in _I2I_TIERS for s in _I2I_STYLES)

# 2026-10-10 新增：**锁构图**那一组，6 个在售渠道。
# ⚠️ 骨架形状和上面那 12 份**相反**——它们的 `workflow_i2i.json` 里
# `EmptyLatentImage` 留着、一段 denoise 仍是 1.0，参考图只走 LLLite 支路
# （`Canny → ImageInvert → AnimaLLLiteApply`），出图是重新画的、尺寸也仍是本档画布。
# 别把两个名单混在一起跑「形状」断言（`tests/test_image_i2i.py` 分了两组）。
_I2I_LLLITE_SKILLS = ("silver", "silver-hd") + tuple(
    "hd_3_" + s for s in _I2I_STYLES)

_I2I_SKILLS = (_I2I_ANIMA_SKILLS + _I2I_LLLITE_SKILLS
               + ("qwen_image_v1", "qwen-charsheet", "qwen-restore",
                  # 2026-11-18 用户拍板：krea2 只给极光做**同渠道图生图试点**。
                  # 其余 krea2 目录没有 workflow_i2i.json，填了会自动退回文生图。
                  "krea2-jiguang"))
               # ⚠️ qwen-hd / qwen30 已于 2026-11-18 对外下架（旧点名词在
               # direct_gen 里映射到默认 qwen_image_v1），不再留在这张表里。

# ① 一段的重绘强度。**不给模型调**——它一调就会以为「调低 = 只微调」，
# 而对方要的是「照这张重画一张」。0.6 是实测既保得住构图、又出得来细节的位置。
#
# 2026-11-18 实测修正：Qwen 2.1 的 `TextEncodeQwenImage21` 第三个输出是
# **全零 latent**（参考图走 `reference_latents` + 视觉 token，不进 latent）。
# 在这个零 latent 上给 denoise 0.85，实测出的是平铺动物/风景废图——不是「保留
# 原图」，而是从「半噪声的灰图」起跑。所以 Qwen 必须 denoise 1.0，和官方口径
# 一致；要保构图/服装质感靠 prompt 把物理细节写清楚，不靠降 denoise。
# 其余渠道仍走 `I2I_DENOISE`（源图 VAEEncode 的真实重绘）。
# 漫画加气泡用另一个 `workflow_i2i.json`（denoise 1、不加 LoRA），两套互不影响。
I2I_DENOISE = 0.6
I2I_DENOISE_BY_SKILL = {"qwen_image_v1": 1.0}


def _i2i_denoise(skill):
    return I2I_DENOISE_BY_SKILL.get(skill, I2I_DENOISE)

# ─── 图生图的触发判据：交 AI，代码不判（2026-10-06 拆闸）────────
#
# 这里原先有一整套「扫本轮原话找机制词」的硬编码，三个消费点全部已删：
#   `_I2I_EXPLICIT_RE`（图生图|i2i|垫|改图|修图|p图|重绘…）
#   `_I2I_ASKING_RE`（在问功能 ≠ 在下命令）
#   `_I2I_NO_INTENT_NOTE`（拒收话术）
#   `_i2i_gate`（模型传了 source_image 但原话没命中 → 拒）
#   `_i2i_force`（原话命中但模型没传 → 代码抢在模型前面补上垫图）
# 删的原话依据：「这个硬编码给我去掉，改成让 AI 自己判断，AI 知道怎么判断的」
# 「没有兜底没有问题，大模型自己就知道怎么去做」。
# 判据现在只活在上面列的那三份文案里。历史上留着它们是因为本地 9B 执行不了
# 负向指令（实测「不要图生图」两句里一句照样传 source_image），而那个模型
# 已经不用了。
# 同族但**你没点名、我留着没动**的两道：`_hd_tier_guard`（原话没有档位依据
# 却传了 hd_* → 降回默认档）、`_t2i_guard`（明说「文生图」却传了 source_image
# → 去掉垫图）。要一起拆的话说一声。


# ── 尺寸档守卫（2026-10-04）────────────────────────────────────────
# 「高清」在中文里是两个意思：**带「档」是档位名**（用户从 ComfyUI 导工作流时
# 就是这么叫的：高清快档 / 高清二档 / 高清三档），**不带「档」是画质形容词**
# （高清一点 / 清晰 / 画质好），后者要的是「别糊」而不是「要更大尺寸」。
#
# 为什么要有这层：实测 9B（qwen3.8-9b-heretic）**只学得会正向映射**——
# 描述里写「高清二档 → hd_2_*」它记住了，但「只说了画质形容词就不传 skill」
# 这条**负向规则它执行不了**：7 个 case 各跑 2 遍，光说「高清」的两个都传了
# hd_fast/hd_2，「清晰点」传了 hd_fast。而这条判据是确定性的（有没有「档」字
# / 有没有像素数字），拿代码判一次比指望小模型记住可靠。
# 跟上面拆掉的那几道同一个证据源（qq_api 的本轮原话），网页端没有原话 → 不拦。
_HD_TER_RE = re.compile(
    r"(?:高清|超清)?\s*"
    r"(快\s*档|一\s*档|二\s*档|三\s*档|1档|2档|3档)"        # 档位名
    r"|(?<![0-9A-Za-z_])anima(?![0-9A-Za-z_])"               # 2026-10-07 anima ≡ 三档
    r"|(?:1\d{3}|2\d{3})\s*[x×*]\s*(?:1\d{3}|2\d{3})"        # 1328×2000
    r"|(?:当|做|作)\s*壁纸|竖屏长图|要最大",                  # 明确用途
    re.I,
)
_HD_QUALITY_ONLY_RE = re.compile(
    r"高清|清晰|清楚|画质|精细|高清度|不糊|别糊|别太糊|太糊|模糊|模糊点")


def _hd_tier_guard(skill, default_skill):
    """模型传了 hd_* 档，但对方原话里没有档位依据 → 降回默认档，返回 (skill, note)。

    只在 QQ 会话轮里判（拿不到原话时一律放行：没证据源就别拦）。
    **只降不升**：对方明明报了「二档」而模型没传 skill，不在这里补——补了就是
    代码替模型猜用户意图，而"报了档却没传"在实测里没出现过（9B 恰恰相反，
    是见到「高清」就乱传）。真要补也不能猜画风，只能等模型自己传。
    """
    if not skill or not skill.startswith("hd_"):
        return skill, ""
    from app.features.qq import api as qq_api

    text = qq_api.current_turn_text()
    if text is None:                      # 网页端 / 单测：无证据，不拦
        return skill, ""
    if _HD_TER_RE.search(text):
        return skill, ""                   # 有档位依据，放行
    if not _HD_QUALITY_ONLY_RE.search(text):
        return skill, ""                   # 连画质词都没提，判不准，别乱动
    log.info("尺寸档降级：原话只有画质形容词（%r），不带 skill 参数降回 %s",
             text[:60], default_skill)
    # 把原话里**实际命中的那个词**回给对方，别只说「这类词」——
    # 他得知道到底是哪个词让系统换了渠道，下次才好改口。
    hit = _HD_QUALITY_ONLY_RE.search(text).group(0)
    return default_skill, (
        "（系统已自动调整：对方原话里的「%s」只是画质形容词、没报任何档位名或"
        "具体像素，所以没用 %s，已按默认的 %s 出图。对方真要更大尺寸，"
        "下次让他直接说「anima」「三档」或报像素。）" % (hit, skill, default_skill)
    )


# ── 文生图守卫（2026-10-04）────────────────────────────────────────
# 「明说了文生图就不许垫图」。它和 `_hd_tier_guard` 是同族（都扫本轮原话），
# 2026-10-06 拆图生图硬闸时**用户没点名这两条，所以留着**——要一起拆再说。
#
# 当初加它的实测依据（本地 qwen3.8-9b-heretic，2 遍）：对方说「不要图生图了，
# 文生图」，9B 两次里一次传了 `source_image`。跟 `_hd_tier_guard` 同一个病根
# ——**负向指令它执行不了**（「别垫图」/「不要图生图」都是负向），而正向映射
# 「文生图 = 不传 source_image」它学得会。与其指望它记住禁令，不如代码判。
_T2I_ONLY_RE = re.compile(
    r"文生图|纯文生"
    r"|不(?:要|用|走)?(?:图生图|垫图|参照图|参考图)"
    r"|别(?:用)?(?:图生图|垫图|参照图|参考图)"
    r"|重新生成|重画|从头画|重新画"
)

# 刻意**不带外层括号**：回执那边会用「（垫图：%s）」把它括起来，套两层
# 就变成「（（…））」。同理别用句号收尾——拼接处本来就有。
_T2I_FORCED_NOTE = (
    "系统已自动调整：对方本轮明说了「文生图」，所以没垫图、没参照他发的那张，"
    "按他自己描述 / 反推的提示词重新画了一张"
)

# 渠道没有 i2i 骨架时的**降级**说明（2026-10-11）。
#
# 这里原先是**硬报错**（「nffa 不支持图生图…」）。留着它的代价在 233 群实录里
# 才看出来：垫不垫图是模型判的，而它只要判错一次（引用图 + 普通需求也垫），
# 对方拿到的就不是一张图、而是一句「不支持」，还得自己补一句「文生图」重发
# 一遍——明明「照这张改词重画」本来就是默认动作（见 `caption_note` 第 2 条）。
# 所以改成降级：**丢掉 source_image、按提示词走文生图**，把这句说明塞进回执，
# 图照出。跟下面「取不到源图 → 报错、**绝不退回文生图凭空画一张**」不冲突：
# 那条是对方明说要改这张图、却拿不到图（退回文生图 = 骗他）；这条是渠道根本
# 接不了参考图（不出图 = 白跑一轮）。
# 自带外层括号（跟 `_hd_tier_guard` 那句一个写法）：回执拼装认这个前缀，
# 不再套一层「垫的是」。
_I2I_DEGRADE_NOTE = (
    "（系统已自动调整：%s 没有图生图骨架、改不了那张图，所以没垫它、"
    "按提示词重新画了一张。对方要「只改一处、其余原样」，"
    "就用 qwen_image_v1 + source_image。）"
)


def _t2i_guard(is_i2i):
    """对方明说「文生图」而模型却传了 source_image → 挡掉垫图，放行文生图。

    返回 (是否继续, 给回执的说明)。与 `_hd_tier_guard` 一样只在 QQ 轮里判
    （`current_turn_text()` 为 None = 网页端/单测，没有原话这个证据源，不拦）。
    """
    if not is_i2i:
        return True, ""
    from app.features.qq import api as qq_api

    text = qq_api.current_turn_text()
    if text is None:
        return True, ""
    m = _T2I_ONLY_RE.search(text)
    if not m:
        return True, ""
    log.info("去掉垫图：本轮原话明说了「%s」，按文生图重画", m.group(0))
    return True, _T2I_FORCED_NOTE


# ── 「要提示词守卫」已删除（2026-10-06）──────────────────────────────
#
# 这里原先是 `_prompt_ask_guard` + `_PROMPT_NOUN_RE` / `_PROMPT_ASK_RE` /
# `_PROMPT_ASK_NOTE`：原话命中「提示词/种子 + 给我/是什么/停」就把整单生图
# 拒掉，指路 recall_image。立它的起因是 2026-10-04 实测「这个的提示词是
# 什么」连烧 3 张额度。
#
# 但它只认关键词、不认意图，误拦比它治的病更碍事——233 群实录：「引用这张图，
# 我要她抓手的手势，角色换成花火」是**改图请求**，只因正文带「提示词」三个
# 字就被整单拒掉。用户 2026-10-06 拍板：
#   「我们加了太多这种硬编码的规则了，导致 AI 它变得特别傻…能就我们让 AI
#     来做的，我们就直接让 AI 来做，不要为了省那几毛钱，那几千 token 就搞得
#     那么复杂」
# 判意图这件事本来就该模型做：要词条它会调 recall_image，要新图它就画。
# 别再把这条加回来——要治「白烧额度」就把 `recall_image` 的工具描述写清楚，
# 别在代码里猜对方想干嘛。


# 没点名 skill 时的文生图默认渠道。
#
# 2026-09-30 20:3x 起：**本机只剩 4 个动漫渠道，SD 渠道（image_gen_v1）已归档。**
# （2026-10-01 用户又拍板把 SD 保留回来——`skills/image_gen_v1/` 留在原地、
# `agents/draw/agent.json` 白名单里有它，所以它**又是可用渠道**了。
# 同日补齐：工具描述里已经写上它（Anima 家族 16 个 + qwen + image_gen_v1 + krea2 +
# nai），QQ 白名单也放了它和 krea2——上面那条「已知的遗留不一致」结案。
# 2026-10-02 又加了 `nffa`（Illustrious 系画风 + 手/脸两段修复，一张 40~75 秒，
# 用户点名才走）；2026-10-03 再加 `nai_wide`（NAI 横版 1216×832，跟 `nai` 竖版
# 共用同一套闸 / 额度 / 队列，只是文生图的构图方向不同）：可传名字现在是
# 16 + qwen + image_gen_v1 + krea2 + nffa + nai + nai_wide = 22 个。）
# 2026-10-08 用户拍板把 `krea2` 一条**按挂的风格 LoRA 拆成 5 条**（krea2米山舞 /
# krea2日系 / krea2亚洲真人 / krea2动漫真人 / krea2真人cos），通用 `krea2` 下架：
# 光说「krea2」不再算点名。`_FIXED_CHAN_MAP` / `_FIXED_CHAN_RE` 里放的是 5 个
# 中文点名别名（带风格词），目录名是 ASCII（krea2-yoneyama 等）。
# 四个都由用户当天的 ComfyUI 工作流直接转来，共用同一套两段采样骨架，
# **差别在底模组合，表现为画风差异**——所以渠道名按**视觉特征**取，
# 模型看到名字就能联想效果（用户要求「形象的命名，这样有辨识度」）：
#
#   - `anima_clear`：清透素净、光最平。realskin → realskin（同一块底模）。728×1024。
#   - `anima_soft`：柔光哑光素肌。realskin → reality。728×1024。
#   - `anima_gloss`：冷调油光亮面。reality → realskin。768×1024 → 1.1× → 848×1128。
#   - `anima_curvy`：丰腴强光影。harem → reality。728×1024。
#
# ⚠️ **2026-10-07 起下面这段已经过时**：用户拍板取消快档 / 最小档 / 二档，
# **只剩三档**（`hd_3_<画风>`，末尾带 2x 像素放大 → 3072×4608）。那 12 个旧渠道
# 现在**留在原地但被屏蔽**（`app/skills.ARCHIVED_SKILLS`），16 个里对外只剩 4 个。
# 留着它是因为它记着「画风 = 哪两块底模」那套对应关系——**那套关系没变**。
#
# 2026-10-01 先加了**三个尺寸渠道**（用户从 ComfyUI 导的 `高清快挡` / `高清二档` /
# `高清三档`），随后扩成**画风 × 尺寸档**的完整交叉，共 16 个：
#   - 画风 4 种：clear / soft / gloss / curvy（就是上面那 4 套底模组合）；
#   - 尺寸档 4 档：普通档 `anima_<画风>`（画布 728~768×1024）+ 三个高清档
#     `hd_fast_<画风>` / `hd_2_<画风>` / `hd_3_<画风>`（画布都是 1024×1536）。
# **画风和尺寸是两维正交的**，不再是「一类渠道」。
#
# 高清档画布 1024×1536 → latent 128×192，输出 = round(latent × scale_by) × 8：
#   - `hd_fast_*`：放大 1×   → **1024×1536**。步数和常规渠道一样（10/5），**速度差不多**。
#   - `hd_2_*`：   放大 1.3× → **1328×2000**（round(166.4)=166、round(249.6)=250）。中间档。
#   - `hd_3_*`：   放大 1.5× → **1536×2304**。本机最大也最慢（二段 10 步），更吃显存。
#
# 12 个高清渠道由 `_make_hd_channels.py` 从「尺寸骨架 × 底模组合」生成，
# **不要手工改其中某一份 workflow.json** —— 手改会让 16 个渠道之间悄悄不一致。
# ⚠️ 高清档的正向模板是 `@kibro, __MULTI_PROMPTS__`，但用户存的工作流里
# **没有 `@kibro`**（ComfyUI 存的是当时那张图的完整词），所以**重导尺寸骨架**时
# 必须显式传 `--prefix "@kibro, "`，否则脚本识别不出前缀、画风会不对。
#
# 命名依据是**同种子两轮实测**（`_compare_channels.py`，对比图见
# `D:\AI\ComfyUI\output\_channel_compare.png`）：两轮特征一致 → 是模型特征不是种子运气。
# 最硬的一条是 `anima_curvy` 的体型差异，两轮都明显。
#
# ⚠️ 默认渠道换过四次（`anima` → `anima_realskin` → `anima_soft` → `anima_clear`
# → **`silver`**，2026-10-06
# 用户拍板：「我们默认渠道就是 sILVR，把它做成默认渠道就行了」——**不做管理页
# 的默认渠道下拉**，写死在代码里），
# **每次换都会连累一批写死名字的地方**（工具描述、拒收话术、4 个 skill.md 的「默认」标记、
# `comfy_workflow.py` 的默认参数、以及一批测试）。所以：
#   - 下面这个常量是**唯一真相源**，话术/描述里要提默认渠道名一律 `%` 它，别写字面量；
#   - 换默认渠道时按 `tests/test_image_channels.py::DefaultChannelTest` 的报错清单挨个改。
#
# 工作流都直接取自用户 ComfyUI 里导出的文件——他每调一次就要重导一次，
# 步数/CFG/采样器/放大倍率**都是他随手调的旋钮，别把这里的数字当契约**。
# 历史：更早有过「单底模 anima」「双底模 anima_2」「anima_realskin / anima 两个渠道」
# 等阶段，都已随本次切换归档到 `skills/_archive_20260930/`。
T2I_DEFAULT_SKILL = IMAGE_DEFAULT_SKILL


# ─── QQ 侧生图开关 ───────────────────────────────────

def _qq_gate():
    """QQ 会话里的生图总闸 + 单群闸 + **私聊每日额度闸**；网页端不受限。

    靠 qq_api 的线程本地绑定知道「此刻在为哪个 QQ 会话服务」。管理页
    关掉后下一轮就生效（settings.json 走 mtime 缓存），不用重启。拒绝
    时返回一句模型能转述的话，而不是抛错——让它正常回话「生图被关了」，
    别让整轮变成工具执行失败。
    """
    from app.features.qq import api as qq_api
    from app.core.agents import image_gen_allowed, image_quota_allowed
    target, target_id = qq_api.current_context()
    if target is None:
        return None
    ok, why = image_gen_allowed(QQ_AGENT_ID, target, target_id)
    if not ok:
        return ("错误：" + why
                + "，本次不生成图片。别再重试，"
                  "直接告诉对方现在画不了。")
    # 私聊每日额度（群聊恒放行，见 agents.image_quota_allowed）。文案和上面那条
    # 刻意不同：这条的出路是「明天再来」，说成「现在画不了」会让对方以为机器坏了
    # 而反复重试。
    ok, why = image_quota_allowed(QQ_AGENT_ID, target, target_id)
    if not ok:
        # 「这一轮」这个限定词别删（2026-10-01 用户报「加了白名单 AI 还说我
        # 限额」）：原来写的是「别再重试」，模型读成**永久**禁令，之后哪怕
        # 管理员已经把人加进免额名单，它也不再调一次工具确认，只照着这段
        # 旧拒绝回话。限死本轮即可——额度状态另有每轮的
        # `agents.image_quota_line` 兜底。
        return ("错误：" + why
                + "，本次不生成图片。这一轮别再重试，也别说「稍等」「马上好」，"
                  "直接告诉对方今天的额度用完了、明天再来；"
                  "对方问起就说这是私聊的每日限制。")
    return None


def _charge_quota(job, target, target_id):
    """接单成功 → 扣一个私聊额度名额，并在 job 上打标记；返回一句实时余额。

    扣额放在「真正接单之后」（用户 2026-09-30 选的方案）：这样拒收（队列满、
    渠道停用、ComfyUI 没在线）一张都不扣，而**连点刷队列**又拦得住——额度在
    提交那一刻就占了。

    `job.quota_charged` 是「这张到底扣没扣」的唯一凭据：worker 的 `_finish`
    只认它，不靠自己重新推断（推不出来——它看不见这次是私聊还是群聊之外的信息）。

    返回值是给提交回执拼尾巴用的（见 `_quota_balance`），不该说话时为空串。
    调用方都把它接上；单元测试直接调这个函数、忽略返回值也没问题。
    """
    if target != "private":
        return ""
    from app.features.image import quota as image_quota
    n = image_quota.charge(target_id)
    job.quota_charged = True
    log.info("私聊生图额度：%s 今日已用 %d 张", target_id, n)
    return _quota_balance(target_id, n)


def _quota_balance(target_id, used):
    """刚扣完额度后那句「现在还剩几张」，拼进提交回执。

    为什么额度行（`agents.image_quota_line`）还不够：它一轮**只算一次**，算的
    是本轮开跑之前的数。同一轮里连画两张时模型看到的还是那个旧数，而额度闸
    每次调工具都现读账本——「行说还能画 3 张、工具却拒了」就是这么来的。扣完
    当下把数写进回执，模型手里就有了和闸同源的最新值。

    限流关掉 / 免额名单里时不返回：那种情况下没数可报，硬加一句「不限量」
    只会挤掉真正要说的那句「画好会自动发」。
    """
    from app.core.agents import (private_image_daily_limit,
                            private_image_quota_whitelist)
    limit = private_image_daily_limit(QQ_AGENT_ID)
    if limit <= 0 or str(target_id) in private_image_quota_whitelist(QQ_AGENT_ID):
        return ""
    return ("（今天私聊额度 %d/%d，**剩 %d 张**，这是刚扣完的实时数，"
            "别照本轮开头那行额度说。）" % (used, limit, max(0, limit - used)))


# ─── 提交回执：后台直发（2026-10-04 用户拍板）─────────────
#
# 用户原话：「AI 提交任务之后直接发一个回执，就说任务已经提交、前面还有 XX 在
# 排队，这个是**直接发的、不是经过 AI**——它老是瞎编东西，我要的是最直接的来自
# 后台的回执。」张数是 `image_jobs.ahead_of` 现算的，本来是真的；坏就坏在它得
# 经模型那张嘴转述一遍 —— 一转述就编。所以提交成功那一刻**工具自己发**。
#
# 只直发 QQ 会话（`target is not None`）：网页端本来就要等出图，没有这条回执。
# 直发成功的回执以 `image_jobs.RECEIPT_SENT_MARK` 开头，agent.py 的掐断判据与
# qq_bot 的「本轮别再采纳模型正文」都认它（格式只有一个真相源，别在这儿重写）。
_RECEIPT_QUEUED = "任务已提交，前面还有 %d 张在排队。"
# 按来源拆开报（2026-11-29 用户拍板）：他原话「任务已提交，前面还有 10 张在
# 排队。QQ 十张，网页零张」，为的是看哪边空就去哪边跑。两栏只有 QQ 和网页
# ——跑图台 / 漫画台 / moss / 群友都在网页进程里，全归网页（见
# `comfy_gate.proc_src`）。数的是**张数**不是人数：一次交 5 张就是 5 张。
_RECEIPT_QUEUED_SPLIT = "任务已提交，前面还有 %d 张在排队（QQ %d 张，网页 %d 张）。"
_RECEIPT_RUNNING = "任务已提交，正在画了。"
# ComfyUI 不在线（多半正在重启，实测 14~22 秒）时的回执（2026-10-19）。
# **绝不能沿用「正在画了」**：这一刻它确实还没开工，说了就是假承诺，模型会
# 照着这句去跟人保证「马上就好」，十几秒后图还没出来，前后打架。
_RECEIPT_WAITING = ("任务已收到，ComfyUI 正在重启（一般十几秒），"
                    "它一上线就自动开始画。")
# 第二行报**这一张走的哪条渠道**（2026-10-06 用户拍板：「提交任务的时候，可以
# 说明生图的渠道是什么」）。渠道 id 是我们自己起的名字，原样报——它同时是
# 「渠道名 + 你的需求」那条用法的示范，用户看着这行就知道下次怎么点名。
_RECEIPT_CHANNEL = "当前渠道：%s"
# 附言的内置默认（管理页 `receipt_note` 一整段可改掉，见 agents.receipt_note）。
#
# 2026-10-07 用户拍板「把我全部的可用渠道都加上去」，于是这里列过 35 个渠道、
# 5 行、340 字——每张图的回执都跟着发一遍，实测刷屏（2026-10-21 用户：
# 「35 个渠道太多，每次都刷屏，/更多渠道 也是写不清楚，一大堆字」）。
#
# 2026-10-21 改回「回执只放常用的 5 个，全量交给 /更多渠道」。这 5 个不是拍脑袋，
# 是 `state/image_log.jsonl` 6799 张账本的实际频次（2026-09-30 ~ 10-21）：
#   anima（hd_3_* 合计）1538 张 22.6% ｜ krea2 系 800 张 11.8%
#   silver 777 张 11.4% ｜ qwen 系 744 张 10.9% ｜ miao 186 张 2.7%
# 第 5 位选 miao（186）而不是 silver-hd（104）：前四个回答「画什么风格」，
# 后者是「怎么处理这张图」（放大/修复那类），前者更常被群友直接点名。
#
# ⚠️ 改这段要**同时改 `agents/qq/settings.json` 的 `receipt_note`**——那份覆盖
#    优先，只改这里不生效（2026-10-07 实录：改了这里，线上回执一个字没变）。
#    反过来亦然：只改 settings 不动这里，管理页把框清空就又退回旧的长版。
# ⚠️ 全量清单在 `direct_gen.MORE_CHAN_TEXT`（`/更多渠道` 直发的文本）。两边必须
#    同步：回执里出现的这 5 个名字，/更多渠道 里必须有；回执里不再提的玩法
#    （横屏 / 漫画 / 聊角色 / 超清 / 修复 / 造卡 / 引用）也必须在那份里找得到,
#    否则就是从群友眼前彻底消失了。
_RECEIPT_NOTE_DEFAULT = (
    "想换渠道就发「渠道名 + 你的需求」（例：anima 女骑士 ｜ krea2 日系 银发少女）\n"
    "常用：silver（默认·快）/ anima（三档·最高清）/ krea2 系 13 风格"
    " / qwen（写实·能写中文）/ miao（皮肤质感）\n"
    "剧情：私聊发「gal 开局」→ 回 A/B 推进 ｜ gal 状态 / 存档 / 读档 / 结束\n"
    "全部渠道 / 引用玩法 / 造卡 / 聊角色：@%s /更多渠道"
)


def receipt_note_default():
    """内置的提交回执附言（把机器人名字填进去）。管理页拿它当编辑框初始内容。"""
    from app.config import QQ_BOT_NAME
    return _RECEIPT_NOTE_DEFAULT % QQ_BOT_NAME


# ─── 回执尾巴的三个入口（2026-11-13 用户要求）─────────────
#
# 用户原话：「可以做到每次任务回执给跑图台的最新链接吗？……反正回执是给到消息
# 卡片的，这样大家其实能够直接从回执去进到跑图台的链接」「角色扮演的链接也给
# 吧，画廊也给」。三条硬规则，缺一条就变成坑：
#
#   1. **地址必须现读**（`friend_site.url()`），一个字都不能写进 `receipt_note`。
#      Quick Tunnel 每次重启都换域名，写死在设置文本里的地址第二天就是 1033。
#      「隧道重启后还能进」靠的不是稳定域名，而是**每条新回执都带当时那个域名**。
#   2. **隧道没开就一条链接都不给**（`url()` 返回 ""）。宁可少一行，也别发三条
#      必然打不开的地址——回执最不该干的事就是给出假入口。
#   3. **跑图台令牌必须按会话现签**，不能缓存复用：令牌里编着「出好的图推回哪个
#      会话」，群里那份是本群的、私聊那份是那个人的。签一次就能用一天（见
#      `config.QQ_RECEIPT_LINK_TTL_HOURS`），比 `/跑图台` 的 6 小时长，因为回执
#      是留在聊天记录里给人回头点的。
#
# 角色扮演 / 画廊不带令牌（页面自己按登录态处理），但都要带 `from=qq`：
# 进过 `/play` 的浏览器会带 7 天的 fr_solo，不带这个参数会被 5175 挡回游客页，
# 看起来像「链接发错了」（2026-11-06 踩过一次，/gallery 和 /comic 都是这样修的）。
# 2026-11-23 定稿：**5174 本机跑原始页给站主，5175 隧道跑新界面给群友**。
# 所以回执里直接给 `/workspace/`（5175 的正牌落地页）；`/gallery`、`/comic`
# 在 5175 只是留着让旧收藏还能用的 302 跳板，不再往新回执里写。
def _receipt_links(target, target_id):
    """回执末尾那三行入口；隧道没开 / 开关关掉 → ""（一个字都不加）。"""
    from app.features.qq import friend_site
    from app.gateways import friend_auth
    from app.config import QQ_RECEIPT_LINKS, QQ_RECEIPT_LINK_TTL_HOURS
    if not QQ_RECEIPT_LINKS:
        return ""
    url = friend_site.url()
    if not url:
        return ""
    lines = []
    k = friend_auth.make_runbench_token(target, target_id,
                                        exp_hours=QQ_RECEIPT_LINK_TTL_HOURS)
    if k:      # 认不出会话（target_id 不是 QQ 号）时只给另外两个，不瞎签
        lines.append("跑图台 %s/runbench?k=%s" % (url, k))
    lines.append("角色扮演 %s/persona?from=qq" % url)
    # 2026-11-25 指向纠正：这行标着「画廊」就必须真的是画廊（作品墙）。
    # 工作台是另一个入口，单独给一行——以前这行发的是 /workspace/，名不副实。
    lines.append("画廊 %s/gallery?from=qq" % url)
    lines.append("工作台 %s/workspace/?from=qq" % url)
    return "\n".join(lines)


def _receipt_text(ahead, skill=None, waiting=False, preset="", split=None):
    """后台直发的回执正文：短、纯状态、像系统回执（不给模型留编的余地）。

    三段拼起来：状态句 → 当前渠道 → 附言（管理页可编辑，没设就用内置默认）。
    `skill` 为空（老调用方 / 手工构造的 Job）就少报一行，不硬编一个渠道名上去。

    `preset` 非空（用了 `zdy-` 自定义预设）→ 渠道那行带上预设名。**必须报**：
    预设把渠道顶成了 moss-qunyou，只写渠道会让人以为「我点的 zdy-233 没生效」
    （2026-10-30 群聊实录，用户当场就问「怎么没显示 zdy-233」）。两件事都对，
    就都写出来，不另起一行——回执本来就不该长。

    `waiting` = 入队时 ComfyUI 不在线（正在重启，见 `image_jobs.comfy_alive`）。
    这时状态句换成「正在重启，上线就画」，且**不报排在第几**——前面那几张也在
    等同一台机器，报个「前面还有 3 张」只会让人以为它在慢慢挪。

    `split` = `{"qq": n, "web": m}`（2026-11-29）。给了就把状态句换成带两栏的
    版本，让群友知道该去 QQ 还是网页排。**没给就退回老句式**：数字拆不准时
    宁可少说一句，也别给一个假分流建议。
    """
    from app.core import agents
    from app.core import agents as agent_store
    if waiting:
        lines = [_RECEIPT_WAITING]
    elif ahead > 0:
        if split:
            lines = [_RECEIPT_QUEUED_SPLIT % (ahead, split.get("qq", 0),
                                              split.get("web", 0))]
        else:
            lines = [_RECEIPT_QUEUED % ahead]
    else:
        lines = [_RECEIPT_RUNNING]
    if skill and preset:
        lines.append(_RECEIPT_CHANNEL % skill + "（预设 %s）" % preset)
    elif skill:
        lines.append(_RECEIPT_CHANNEL % skill)
    elif preset:
        lines.append("当前预设：%s" % preset)
    note = agent_store.receipt_note(QQ_AGENT_ID)
    if note is None:
        note = receipt_note_default()          # 没设过 = 用内置那份
    if note:
        lines.append(note)
    return "\n".join(lines)


def _send_receipt(target, target_id, receipt):
    """把回执**直接**发进会话；发成功返回 True。

    发不出去（适配层掉线、私聊非好友）返回 False——调用方退回老文案让模型
    转述，**绝不在这儿假装发过**：那正是这次要修的毛病。
    """
    try:
        image_jobs._send_text(target, target_id, receipt)
    except Exception:
        log.exception("生图回执直发失败 %s %s", target, target_id)
        return False
    return True


def _note_tail(source_note):
    """回执尾巴：垫图说明套「垫的是…」，系统自动调整的说明**不套**。

    两类说明走的是同一个 `source_note` 通道：
      - 垫图说明（「引用的那张图」这类）→ 「（垫的是…。）」；
      - 系统自动调整（`_hd_tier_guard` / `_t2i_guard` / 没骨架降级）→ 自带
        括号或以「系统已自动调整」起头，再套一层「垫的是」就成了病句
        （2026-10-11 加降级时顺手修的：原先 `hd_note` 出来是
        「（垫的是（系统已自动调整：…））」）。
    """
    if not source_note:
        return ""
    if source_note.startswith("（"):
        return source_note
    if source_note.startswith("系统已自动调整"):
        return "（%s。）" % source_note
    return "（垫的是%s。）" % source_note


def _split_for(ahead, job):
    """「前面还有几张」按 QQ / 网页拆开的那两个数；拆不准就返回 None。

    拆不准的两种情形，都退回老句式（只说总数）：
      · `ahead_split` 算不出来（老调用方 / 手搓 Job / 出了异常）；
      · 拆分总数和 `ahead` 对不上，或者总数 ≠ 两栏之和 —— 后者意味着计数
        目录里有**认不出来源**的老格式文件（还没重启的旧进程写的），硬塞进
        某一栏就是给对方一个假的分流建议，比不拆更糟。
    """
    if ahead <= 0:
        return None
    try:
        sp = image_jobs.ahead_split(job)
    except Exception:
        log.exception("按来源拆排队数失败（不影响出图）")
        return None
    if not sp or sp.get("total") != ahead:
        return None
    if sp["total"] != sp.get("qq", 0) + sp.get("web", 0):
        return None
    return sp


def _qq_receipt(job, target, target_id, source_note="", quota_tail="",
                preset=""):
    """QQ 侧提交成功后的回执（本机 / NAI 两条提交路径共用）。

    能直发就直发——返回以 `image_jobs.RECEIPT_SENT_MARK` 开头的文本，交给
    agent.py 掐断循环、qq_bot 闭嘴；发不出去才退回老文案（由模型转述），
    至少不会整轮一声不响。

    `quota_tail` 是**给模型看的**实时余额（只有私聊且限流时非空），直发那条
    不带它——回执要短、要像系统回执，别把额度说明也念给群里听。
    """
    ahead = image_jobs.ahead_of(job)
    split = _split_for(ahead, job)
    # `is True` 而不是 truthy：测试和别处会传 `mock.Mock()` 当 job，任何
    # getattr 都吐一个子 Mock（恒真），否则 NAI 那两个用例会被误判成「在等
    # ComfyUI」。真 Job 这里是 `bool(...)` 赋的值，恒为 True/False。
    waiting = getattr(job, "comfy_down", False) is True
    receipt = _receipt_text(ahead, getattr(job, "skill", None), waiting=waiting,
                            preset=preset, split=split)
    # 群聊一律单图（2026-10-30 用户拍板）：回执里把这条讲明白，省得群里反复
    # 要「再来几张」。只加进**直发**那条（群友真能看到的那句）；下面「发给模型
    # 转述」的几条不加——模板里已经交代过，写两遍只会挤掉真正要说的话。
    if target == "group":
        receipt += "\n（群里一次只出一张，要一组图私聊我）"
    # 三个入口放**最后**：卡片收起来时预览的是第一行，别让链接抢掉「任务已提交」
    # 那句话；点开卡片又能直接点进去（见 `_receipt_links` 的三条规则）。
    _links = _receipt_links(target, target_id)
    if _links:
        receipt += "\n" + _links
    tail = _note_tail(source_note) + quota_tail
    if _send_receipt(target, target_id, receipt):
        return (image_jobs.RECEIPT_SENT_MARK + receipt + "\n"
                + "（上面那句系统已经直接发到会话里了：**不要再复述排队 / 张数**，"
                  "也不用说「稍等 / 马上好」，本轮别再为这件事说什么。）"
                + tail)
    if waiting:
        # 发不出去时退回让模型转述的口径：跟直发那句一致，别让它说成「正在画」。
        return ("任务收到了，ComfyUI 正在重启（一般十几秒），它一上线就会自动开始画，"
                "画好会自动发到群里。"
                "不要输出图片地址，也不要说「图在下面 / 稍等」，"
                "直接把想说的话说完就行。" + tail)
    if ahead > 0:
        # 退回模型转述时也带上两栏（2026-11-29）：直发失败了，群友能看到的
        # 就只剩这句，分流信息不能在这一支上丢。拆不准就只报总数。
        if split:
            _ahead_txt = "前面还有 %d 张（QQ %d 张，网页 %d 张）" % (
                ahead, split["qq"], split["web"])
        else:
            _ahead_txt = "前面还有 %d 张" % ahead
        return ("已经排上队了（%s），排到就画，" % _ahead_txt
                + "画好会自动发到群里。"
                  "不要输出图片地址，也不要说「图在下面 / 稍等」，"
                  "直接把想说的话说完就行。" + tail)
    return ("已经在画了，画好会自动发到群里。"
            "不要输出图片地址，也不要说「图在下面 / 稍等」，"
            "直接把想说的话说完就行。" + tail)


# ─── 工具函数 ────────────────────────────────────────

def _parse_loras(lora_str):
    """「名字:强度,名字:强度」-> [(name, strength), ...]。

    格式刻意从简（小模型要写得出来）：强度一个数同时给 model 和 clip。
    写错抛 ValueError，消息里带上原因，让模型能自己纠正。
    """
    specs = []
    for part in lora_str.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, raw = part.rpartition(":")
        if not sep or not name.strip():
            raise ValueError("lora 参数格式应为「文件名:强度」：" + part)
        try:
            strength = float(raw)
        except ValueError:
            raise ValueError("lora 强度要是数字：" + part)
        specs.append((name.strip(), strength))
    if not specs:
        raise ValueError("lora 参数是空的")
    return specs


def _lora_chain(workflow):
    """按 checkpoint→lora 链的顺序返回 lora 节点 id 列表。

    兼容 LoraLoader（带 clip）和 LoraLoaderModelOnly（krea2-* 用的，只挂 model）。
    不硬编码节点 id（两个工作流的 id 编号不同），沿 model 输入的连线走：
    第一个槽的 model 来自 checkpoint 加载节点，后面每个槽的 model 来自前一个槽。

    起点识别用**小写包含**：ComfyUI 里同一个加载器有多种拼写——`CheckpointLoaderSimple`
    （image_gen_v1）、`UnetLoaderGGUF`（krea2-*）、`UNETLoader`（anima）。
    原来写成 `"UnetLoader" in class_type` 是大小写敏感的，`UNETLoader` 全大写**匹配不上**，
    于是 anima 的两个 lora 槽整条链找不到，点名换 lora 会误报「当前工作流没有 lora 槽」。
    """
    loaders = {nid: node for nid, node in workflow.items()
               if node.get("class_type") in ("LoraLoader",
                                             "LoraLoaderModelOnly")}
    sources = {}
    for nid, node in loaders.items():
        src = (node.get("inputs") or {}).get("model")
        sources[nid] = src[0] if isinstance(src, list) and src else None
    ckpts = {nid for nid, node in workflow.items()
             if "checkpointloader" in (node.get("class_type") or "").lower()
             or "unetloader" in (node.get("class_type") or "").lower()}
    chain, current = [], next(
        (nid for nid, src in sources.items() if src in ckpts), None)
    while current is not None and current not in chain:
        chain.append(current)
        current = next((nid for nid, src in sources.items()
                        if src == current and nid not in chain), None)
    return chain


def _available_loras():
    """从 ComfyUI 实时拉 lora 清单；拿不到返回 None（不拦截，交给 ComfyUI 自己拒）。

    清单不塞进工具描述——几十个文件名每轮都发不值当，只在写错时才拿来救场。
    """
    try:
        resp = requests.get(COMFYUI_URL + "/object_info/LoraLoader", timeout=10)
        resp.raise_for_status()
        return list(resp.json()["LoraLoader"]["input"]["required"]["lora_name"][0])
    except Exception:
        return None


def _apply_loras(workflow, lora_str):
    """把 AI 指定的 lora 填进槽位。传了就**完全接管**：没填满的槽强度归零，
    工作流里默认那组 lora 不再掺和——避免「指定了角色 lora 但饱和度修正
    还在捣乱」的混搭怪相。出错返回模型能转述的一句话，成功返回 None。
    """
    try:
        specs = _parse_loras(lora_str)
    except ValueError as e:
        return str(e)
    names = _available_loras()
    if names:
        bad = [n for n, _ in specs if n not in names]
        if bad:
            return ("错误: 这些 lora 不存在: " + ", ".join(bad)
                    + "。可用 lora: " + ", ".join(names))
    chain = _lora_chain(workflow)
    if not chain:
        return "错误: 当前工作流没有 lora 槽，去掉 lora 参数用默认的画就行"
    specs = specs[:len(chain)]          # 传多了按槽位截断，不报错
    for i, nid in enumerate(chain):
        inputs = workflow[nid]["inputs"]
        model_only = workflow[nid]["class_type"] == "LoraLoaderModelOnly"
        if i < len(specs):
            name, strength = specs[i]
            inputs["lora_name"] = name
            inputs["strength_model"] = strength
            if not model_only:
                inputs["strength_clip"] = strength
        else:
            # 闲槽等效关闭：强度归零（ModelOnly 没有 clip 输入，别塞进去，
            # 否则 ComfyUI 会报未知输入）
            inputs["strength_model"] = 0.0
            if not model_only:
                inputs["strength_clip"] = 0.0
    return None


def _intent_key(prompt, skill, lora, seed=None):
    """一次生图请求的「意图指纹」：模型给的那几样原始参数。

    不能拿 workflow 当指纹——不点名种子时里面每次都填随机 seed，两次一模一样
    的请求也会算出两个不同的值，查重就永远不中。空值归一掉：skill 不传和传
    "" 在下游是同一件事。

    `seed` **只在对方点名种子时才并进指纹**（调用方不点名就传 None）：点名
    种子的那次提交是「拿这个数再画一张」，跟同时发出的随机提交根本不是一回事，
    不该被重复提交守卫吞掉；而两次**同种子同提示词**的连点仍然算重复。
    """
    bits = [str(prompt or ""), str(skill or ""), str(lora or "")]
    if seed is not None:
        bits.append(str(seed))
    return json.dumps(bits, ensure_ascii=False)


SEED_MAX = 2 ** 32 - 1


def _resolve_seed(raw):
    """把模型/对方给的种子折成一个真种子。返回 (seed, 点名了吗, 错话)。

    为什么**越界报错而不是钳位**：种子是用来复现的。对方说「用 42 号种子」，
    钳到别的数就得到一张对不上的图，他还以为是自己记错了——一句错话比一张
    悄悄不同的图有用得多。

    为什么要认字符串：模型填参数时 `seed: "1234567890"` 和 `seed: 1234567890`
    都常见（`execute_tool` 是 `fn(**args)`，不做类型清洗）。

    `True`/`False` 单独挡：bool 是 int 的子类，不挡就会把「True」当成种子 1
    悄悄画一张（同 `private_image_quota` 那个接口里对 True 的处理）。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return random.randint(1, SEED_MAX), False, ""
    if isinstance(raw, bool):
        return None, False, ("错误：seed 得是个数字（0 ~ %d），不能是 true/false。"
                             "不知道种子是多少就别传这个参数。" % SEED_MAX)
    if isinstance(raw, str):
        text = raw.strip().replace("_", "").replace(",", "").replace(" ", "")
        try:
            value = int(text)
        except ValueError:
            return None, False, ("错误：seed「%s」不是一个数字。种子就是图号旁边"
                                 "那串纯数字，照原样填；不确定就别传，系统会随机。"
                                 % raw)
    elif isinstance(raw, int):
        value = raw
    else:                       # float / dict / 其它模型现编的东西
        return None, False, ("错误：seed 得是 0 ~ %d 的整数，不能是 %r。"
                             "不确定就别传这个参数。" % (SEED_MAX, raw))
    if not 0 <= value <= SEED_MAX:
        return None, False, ("错误：种子 %d 超出范围（只能是 0 ~ %d 的整数）。"
                             "对方给的那个号八成抄错了，跟他再确认一次。"
                             % (value, SEED_MAX))
    return value, True, ""


# 同一件事在还没出图之前又被提交一遍时的回执。不是「拒收」——那张图确实存在，
# 只是不需要第二张，所以措辞必须让模型明白「已经有了」，否则它会以为没提交上，
# 转头又试一次（这正是 2026-10-01 重复出图的老路）。
_DUPLICATE_NOTE = (
    "系统：这次调用**没有执行**——这个会话里已经有一张**参数完全一样**的图还"
    "没出，它就在队列里（见尾巴上的 [最近生图]）。不用再提交，也别跟对方解释"
    "什么「重复」；直接把想说的话说完就收尾，图会自己发到会话里。"
    "对方真要一张不一样的，他会明说。"
)


def _canvas_long_side(workflow):
    """本档画布的长边，读不出来返回 None。

    图生图的出图尺寸 = 「源图缩到画布长边」再乘二段的放大倍率，**跟源图原始尺寸
    无关**。不缩的话：垫一张小图，高清档出来还是小图，「高清」就名不副实；垫一张
    4000×3000 的大图，一段的 latent 会被撑到爆显存。

    画布就写在**文生图骨架**的 `EmptyLatentImage` / `EmptySD3LatentImage`
    里（图生图骨架把它删了，换成 LoadImage + VAEEncode），所以这里读的是同一个
    skill 目录的 `workflow.json`——不另立元数据，也就不会跟骨架走散。

    2026-11-18：Qwen 2.1 用的是 `EmptySD3LatentImage`（1024×1536），以前只认
    `EmptyLatentImage` → 读不出画布 → 落回 MAX_SIDE 1216。一并认之后，Qwen
    图生图的源图会缩到 1536 长边，再由 `TextEncodeQwenImage21.resolution=1248`
    归到约 1024×1536 的面积档（不是 1536²，别再把节点值当宽高）。
    """
    for node in (workflow or {}).values():
        if node.get("class_type") in ("EmptyLatentImage", "EmptySD3LatentImage"):
            ins = node.get("inputs") or {}
            try:
                return max(int(ins.get("width", 0)), int(ins.get("height", 0)))
            except (TypeError, ValueError):
                return None
    return None


def apply_prompt_placeholders(workflow_str, prompt, seed):
    """把提示词和种子填进工作流 JSON 字符串，返回工作流 dict。

    从 `_generate_image` 抽出来（2026-10-05）：随机口令被审核拦下后 worker
    要**同 job 重跑**，重跑时得用同一套规则重建工作流——规则只留这一份，
    两处共用，别让转义规则悄悄分叉。

    替换规则（原样保留，别动）：
    - `__MULTI_PROMPTS__` → 转义后的提示词。可以独占一个 JSON 字符串，也
      可以嵌在更大字符串里（如节点 4 = "@kibro, __MULTI_PROMPTS__"，工作流
      自带固定画风/触发词前缀）。统一按「字符串内部转义替换」处理。
    - `"__SEED__"`（连引号）→ 裸数字。ComfyUI 的 KSampler.seed 是 INT 字段，
      只替内容、留着引号就变成字符串 "123456"，提交时类型校验不过；老写法
      是给自定义节点用的（对 seed 类型不敏感），换标准 KSampler 后必须落成
      真数字。`__SEED__` 裸占位符兜底再替一遍。
    - ⚠️ 动漫系渠道（anima_* / hd_*_*）是**两段采样**，工作流里有两个
      KSampler、两处 `__SEED__`，而这里是**全局替换** ⇒ 一二段拿到同一个数。
      「这张图的种子」始终就是报出去的那一个数。
    """
    prompt_escaped = (prompt.replace('\\', '\\\\').replace('"', '\\"')
                      .replace('\n', '\\n').replace('\r', ''))
    workflow_str = workflow_str.replace("__MULTI_PROMPTS__", prompt_escaped)
    workflow_str = workflow_str.replace('"__SEED__"', str(seed))
    workflow_str = workflow_str.replace("__SEED__", str(seed))  # 兜底：裸占位符
    return json.loads(workflow_str)


# 垫图源图的占位名（2026-10-31）。入队时工作流里填它，worker 等到 ComfyUI
# 上线、真正上传完之后再换成 `/upload/image` 返回的文件名。
#
# 为什么能用一个固定串、不用每张随机：替换是在 worker 里对着**这一张自己的
# workflow** 做的，不同任务各改各的副本，撞不上。带双下划线是为了在 json 里
# 一眼看出「这是没换掉的占位」，别跟 ComfyUI 那边的真文件名混淆。
_I2I_SRC_PLACEHOLDER = "__I2I_SRC__"


def _apply_i2i_placeholders(workflow, uploaded, denoise_txt):
    """图生图专用占位符（只在 workflow_i2i.json 里出现）。"""
    for key, val in (('"__SOURCE_IMAGE__"', json.dumps(uploaded)),
                     ('"__DENOISE__"', denoise_txt)):
        s = json.dumps(workflow).replace(key, val)
        workflow = json.loads(s)
    return workflow


def build_t2i_workflow_parts(skill, prompt, seed, user_text="", key="",
                             apply_character=True):
    """建工作流的中间态：返回 `(workflow, prompt)`，**不填提示词/种子占位符**。

    2026-11-19 漫画台的角色 LoRA 要用：渲染参数卡会重建 LoRA 链，角色节点
    必须先套参数、再插进链头，最后才把追加了 trigger/identity 的提示词填回
    占位符。顺序错了参数卡会把角色节点冲掉。
    """
    sd = load_skill(skill)
    if not sd or not sd["workflow"]:
        return None, prompt
    # nai5 触发词（2026-10-28）：moss 挂了 nai5 槽时按模板状态拼前缀。
    # 这里不知道调用方会不会显式关槽（跑图台），所以一律按模板拼，
    # 显式关的场景由 gen_api._run 里 strip_nai5_prefix 剥掉。
    from app.features.image import lora_slots
    prompt = lora_slots.nai5_prefix(skill) + prompt
    if not apply_character:
        return sd["workflow"], prompt
    # 角色 LoRA（2026-11-04）：prompt 里点名了库里的角色 → 模板副本插一个
    # 角色 LoRA 节点、触发词追加进提示词。没命中零干预；文件缺失时
    # match 返回 None（宁可角色不像，不能整单报 value_not_in_list）。
    from app.features.image import char_loras
    # `key`（2026-11-08）：角色卡上写死的 LoRA key。给了就直接查库，
    # 不再走向量召回 + 大模型判定——扮演配图每轮都出图，多一次判定就是
    # 多一次延迟和一次调用；卡上已经知道她是谁了，没必要再问一遍。
    wf, prompt = char_loras.apply(skill, prompt, sd["workflow"],
                                  user_text=user_text, key=key)
    return wf, prompt


def build_t2i_workflow(skill, prompt, seed, user_text="", key=""):
    """按渠道模板 + 提示词 + 种子构建**文生图**工作流 dict。

    供 worker 的「随机口令被拦静默重抽」用（image_jobs.process）。skill 不
    存在或没有工作流返回 None（重抽路径拿到 None 就放弃重试，走兜底话术）。
    """
    wf, prompt = build_t2i_workflow_parts(skill, prompt, seed,
                                          user_text=user_text, key=key)
    if wf is None:
        return None
    return apply_prompt_placeholders(json.dumps(wf), prompt, seed)



def _generate_image(prompt, skill=None, lora=None, source_image="",
                    denoise=None, seed=None, use_character=None, preset=None,
                    anima_preset=None,
                    _skip_confirm=False, resample_fn=None, user_text="",
                    character="", skip_dup=False):
    # `character`（2026-11-06）：大大怪在角色库候选块里挑好的 key，直通
    # `char_loras.apply(key=…)`——有空就不走向量召回 + 大模型判定，省一次调用
    # 也省一个误判点。空串 = 旧行为（走 `match`），这是整套改动的回滚开关。
    #
    # `user_text`（2026-11-06）：**用户原话**，只给角色库判断用。
    # 为什么必须单独传：`prompt` 到这一步已经被 direct_gen 翻译成英文 tag 定稿
    # （`1girl, solo, robin_(honkai:_star_rail), long blonde hair ...`）。角色库
    # 要回答的是「用户**点名**了谁」——拿翻译稿去判，等于让机器人读自己写的
    # 文本：用户说「知更鸟」，翻译稿里是 `robin_(honkai:_star_rail)`，中文模型
    # 认不出，判定 skip，LoRA 不挂，最后画成模型自己想象的人。用户原话才是
    # 唯一可信的输入。网页跑图台没有「原话」（用户直接写提示词），传空 → 退回
    # 用 prompt 本身，行为与从前一致。
    # `_skip_confirm`：直达生图管道（app/direct_gen.py）专用——用户打的就是
    # 「渠道+描述」的明确指令，等于已经确认过了，再拦一发确认卡纯属多一轮。
    # agent 路径保持默认 False（拦）。
    # `resample_fn`（2026-10-05）：**随机口令专用**——无参可调用体，被审核拦下
    # 时由 worker 调它换一条新提示词同 job 重跑（静默，不回「未过审」，见
    # image_jobs.process 的拦截分支）。普通生图不传，拦截行为与从前一致。
    # `denoise`：**只有 NAI 图生图**消费它（见下面的 `_nai_strength(denoise)`）。
    # 本机渠道的图生图强度由 `I2I_DENOISE` 定死，不收这个参数——见下面的 i2i 分支。
    # `source_image` 两边都认（本机走 workflow_i2i.json，NAI 走云端）。
    #
    # `seed`：**只有本机渠道认**（NAI 那条分支见下面，它直接拒）。不传 = 系统
    # 随机；传了就把这个数填进工作流，用于「同一个种子、换提示词」再画一张。
    # 校验和「为什么越界报错而不是钳位」写在 `_resolve_seed` 里。
    #
    # `use_character`（2026-09-30 随角色底模机制一起下线）：原义是「用这个 skill
    # 自带的角色底模」，而**只有 image_gen_v1 有 `character.txt`**。SD 归档后
    # 所有动漫渠道（含后来加的尺寸渠道）都没有角色底模，传了也不生效。参数本身已从工具描述和
    # `parameters` 里删掉（模型看不到它），这里留着是**最后一道兜底**：
    # `execute_tool` 是 `fn(**args)`（registry.py:40，不做参数过滤），模型万一
    # 手滑传了它，删掉签名就会抛 TypeError 被包成「工具执行失败」，模型会以为
    # 工具坏了、反复重试。`__CHARACTER__` 占位符的替换则一并删了——没有工作流再用它。

    # 提交前先看一眼：已经中断就别再往 ComfyUI 队列里塞新任务了
    if is_cancelled():
        return "已中断：用户取消了本次生成。"

    gate = _qq_gate()
    if gate is not None:
        return gate

    # ⚠️ 这里原先有一道「要提示词守卫」`_prompt_ask_guard`：原话命中
    # 「提示词/种子 + 给我/是什么/停」就**整单拒掉**，指路 recall_image。
    # 2026-10-06 用户拍板删除——原话：
    #   「我们加了太多这种硬编码的规则了，导致 AI 它变得特别傻…
    #     能就我们让 AI 来做的，我们就直接让 AI 来做，不要为了省那几毛钱」
    # 病根是它只认关键词、不认意图：「引用这张图，我要她抓手的手势，角色换成
    # 花火」明明是改图请求，只因为正文带「提示词」就被整单拒掉（233 群实录）。
    # 现在交给模型自己判：要词条就调 recall_image，要新图就画。

    # 角色点名守卫（2026-10-04）：原话点名角色 A、prompt 写的却是角色 B
    # → 拒回要求整条重写（实测「画纳西妲」抄出整套胡桃模板，正向规则
    # 压不住高频锚定）。放在 NAI 分流前，两条渠道共用。
    refused = char_guard.check(prompt)
    if refused:
        return refused

    # 该不该垫图 = 模型传没传 `source_image`，代码不再扫原话判（2026-10-06 拆掉
    # 了 `_i2i_gate` / `_i2i_force` 这一对，理由见文件开头那段「交 AI 判」）。
    # `is_i2i` 仍在 NAI 分流**之前**算：两条渠道共用同一个 source_image 参数。
    is_i2i = bool(str(source_image or "").strip())

    # 预设命中的**原始槽位快照**。和 `lora` 字符串是两种给法：字符串按顺序
    # 填进前 N 个槽，会丢掉「第几个槽」这个信息——预设开了 1/5/9 号槽，
    # 转成字符串后会被填到 1/2/3。带 toggle 节点的渠道优先用这份快照。
    preset_slots = None
    # 预设只记了槽号、没记 LoRA 名（老版网页存的）→ 有 toggle 的渠道照样能套，
    # 没有槽位开关的渠道套不了，得回网页重存。见下面 `apply_slots` 那段。
    preset_no_name = False
    # 回执里要报的预设名（`zdy-233`）。预设会顶掉渠道，只报渠道会让人以为
    # 「我点的预设没生效」——两件事都写出来。
    preset_label = ""

    # ── 群友自定义预设（`zdy-xxx`，2026-10-30）────────────────────
    # 预设 = 一套 LoRA 槽位组合，群友在网页上自己调好存下来的。它和 `lora`
    # 参数说的是同一件事，所以**预设优先**：既然点了名就按存的那套跑。
    # 一半预设一半手填会混出一个谁都没要过的组合，出了问题还复现不了。
    #
    # 查谁：群里看**本轮说话人**（群号不是人），私聊就是对方本人。
    # 群聊只认公开池、私聊先认自己的——分流规则在 lora_presets.resolve 里。
    if preset:
        from app.features.image import lora_presets as _lp
        from app.features.qq import api as _qq
        # 走局部变量而不是直接比对模块常量：test_image_channels 拿源码里
        # 「对 NAI 分流那行」当锚点，多一处同名语句会让它误判顺序。
        _nai_set = image_jobs.NAI_SKILLS
        if skill in _nai_set:
            return ("错误：自定义预设是一套 LoRA 组合，NAI 是云端出图、套不了 LoRA。"
                    "这次别传 skill（走本机渠道），或者干脆不用预设。")
        _tgt, _tid = _qq.current_context()
        _in_group = (_tgt == "group")
        _who = _qq.current_sender_uin() if _in_group else (_tid or _qq.current_sender_uin())
        _found, _perr = _lp.resolve(preset, qq=_who, in_group=_in_group)
        if not _found:
            return _perr
        preset_label = _lp.label(_lp.clean_name(preset))
        _lora_str = _lp.lora_string(_found)
        preset_slots = _found.get("loras") or []
        # 「有没有开着的槽」和「能不能拼出 `名字:强度` 串」是两件事，别拿后者
        # 当前者用（2026-10-30 修）：老版网页存预设时漏带 LoRA 名字，落盘的
        # 槽位只有 槽号/开关/强度，`lora_string` 必然返回空串。这种预设套到
        # moss 系完全能跑——`apply_slots` 按槽号填，名字沿用模板；只有**没有
        # 槽位开关**的渠道才真需要那个串。所以判据看 on，不看字符串。
        # 缺 `on` 字段按「开着」算，和 `save()` / `lora_string()` 的默认值对齐
        _on_slots = [s for s in preset_slots if s.get("on", True)]
        if not _on_slots:
            return ("「%s」这套预设里的 LoRA 全关着，套上去等于没开 LoRA。"
                    "让他回网页把槽位调好、重新存一次。"
                    % _lp.label(_lp.clean_name(preset)))
        # 空串也要显式覆盖：留着模型手填的 lora 就成了「预设 + 手填」混搭，
        # 出来的组合谁都没要过，还复现不了。
        lora = _lora_str
        preset_no_name = not _lora_str
        if preset_no_name:
            log.info("预设 %s 只记了槽号、没记 LoRA 名（老数据），按槽位套用",
                     preset)
        # 预设记着它当初是在哪个渠道上数的 —— 没点名渠道就回那个渠道。
        # 槽位编号和 LoRA 文件名都绑死在那个模板上，套到别的渠道轻则强度错位、
        # 重则直接「这些 lora 不存在」。
        if not skill and _found.get("skill"):
            skill = _found["skill"]
            log.info("预设自带渠道 → %s（槽位号只对这个模板有意义）", skill)
        log.info("生图套用自定义预设 %s（%s，%d 个 LoRA，渠道 %s）", preset,
                 "群聊" if _in_group else "私聊",
                 len(_on_slots), skill or "默认")

    # 对方**明说了文生图**而模型却传了 source_image → 去掉垫图，按文生图重画。
    # 必须在 `is_i2i` 算出来**之后、`if skill in NAI` 分流之前**：① 改完要重新算
    # is_i2i，下面所有分支都以它为准；② NAI 走云端也是同一个 source_image 参数，
    # 不该漏判。（这条与 `_hd_tier_guard` 同族——都要扫本轮原话，2026-10-06
    # 拆图生图硬闸时用户没点名这两条，**留着没动**。）
    _, t2i_note = _t2i_guard(is_i2i)
    if t2i_note:
        source_image = ""
        is_i2i = False

    # NAI（NovelAI）云端生图：群主独立 token，与 ComfyUI 完全隔离。
    # 不碰下面那套 ComfyUI 探活 / 加载 / skill：它走自己的云分支（见
    # image_jobs._process_nai），token 只给指定群用（app/agents.nai_allowed）。
    # 必须在 ComfyUI 探活之前就分流，否则没开 ComfyUI 的机器会被卡在探活那句。
    # 图生图（垫图）与文生图共用同一套 NAI 闸：nai_allowed 不放行，
    # i2i 也一样进不来——不新增开关。横竖两个渠道（`nai` / `nai_wide`）也共用
    # 同一套闸和同一份额度，没有任何新开关。
    if skill in image_jobs.NAI_SKILLS:
        from app.features.image import nai
        from app.features.qq import api as qq_api
        from app.core.agents import nai_allowed
        # 种子这事儿到 NAI 门口就停：它是云端出的图，模型版本、参数都在别人
        # 机器上，同一个数在 NAI 那边不保证还是同一张图（用户 2026-10-02 明确
        # 「NAI 加种子无意义」）。但**必须明说**，不能默默忽略——不然对方以为
        # 「同种子换提示词」这套在 NAI 上也成立，照着做就对不上图了。
        if seed is not None and str(seed).strip():
            return ("错误：NAI 是云端出图，种子指定不了（它那边同一个数也不保证"
                    "复现同一张）。要按种子重画只能走本机渠道：anima_* / hd_*_* / "
                    "qwen_image_v1 / image_gen_v1 / krea2-* / nffa。")
        target, target_id = qq_api.current_context()
        ok, why = nai_allowed(QQ_AGENT_ID, target, target_id)
        if not ok:
            return ("错误：" + why + "，本次不使用 NAI。"
                    "直接告诉对方现在用不了，别再重试。")
        if target is None:
            return "错误：NAI 仅支持 QQ 使用，网页端用不了。"
        # 垫图：只认本轮引用的图（comfy_src.resolve 的既有契约），取图失败
        # 就实话实说，绝不退回文生图——对方以为改的是自己那张，收到的却是
        # 凭空画的，比直接报错糟得多。base64 和**出图尺寸**在这里一起算好、
        # 快照进队列：worker 线程读不到 qq_api 的线程本地上下文。
        # 尺寸跟着**源图比例**走、跟渠道横竖无关（见 nai.prepare_image）——
        # 垫一张竖图进来不该被裁成横的。
        nai_i2i = None
        if str(source_image or "").strip():
            try:
                raw, note = comfy_src.resolve(source_image)
                image_b64, span_w, span_h = nai.prepare_image(raw)
                nai_i2i = {"image": image_b64,
                           "strength": _nai_strength(denoise), "note": note,
                           "width": span_w, "height": span_h}
            except RuntimeError as e:
                return str(e)
        intent = _intent_key(prompt, skill, lora)
        # 群聊按人上锁（2026-11-24），口径同 ComfyUI 那条。
        who = (qq_api.current_sender_uin() or "") if str(target) == "group" else ""
        # skip_dup：跑图台批量/抽卡专用——同一个会话连着排 5 张「同提示词同渠道」
        # 是用户明确要的（种子不同、各出各的），不是模型的重复误提交。查重守卫
        # 只该管 QQ 对话里模型把「再跑一张」当默认动作那种重复（2026-11-26）。
        if not skip_dup and image_jobs.find_pending_duplicate(
                target, target_id, intent, who) is not None:
            log.info("拦下重复生图（NAI）：%s %s 已有一张同参数的图在途",
                     target, target_id)
            return _DUPLICATE_NOTE
        # 2026-11-18 用户拍板：生图不再二次确认。用户给需求 → 直接入队，
        # 不再回「即将画什么，回复好才跑」。`confirm_gate` 仍留给其它链路用。
        return _enqueue_nai(prompt, target, target_id, nai_i2i, intent, skill)

    # 垫图（图生图）= **模型传没传 `source_image`**，代码不判原话（2026-10-06
    # 拆掉了这里的 `_i2i_gate`，见文件开头的留档）。什么时候该传写在下面两处文案：
    # 本文件末尾的工具描述与 `source_image` 参数说明、`agent_prompt._TOOL_HINTS`。
    #
    # 口径（2026-11-18 最终版）：**引用图 + 明确指向这张图改局部才填**——
    # 那张图会当构图条件喂进去；渠道优先沿用原渠道（有 i2i 骨架才留：
    # qwen 系、krea2-jiguang），否则落 qwen_image_v1。
    # 引用图 + 要另一张画面（换姿势 / 换角度 / 重画）→ **不填**，照这张改词重画。
    # 没有引用图、只说「换成白裙子」也是文生图。
    # ⚠️ 这条边界只写在文案里（三处，见文件开头），代码不扫原话判。

    # 没点名 skill 时的默认渠道：文生图照旧 T2I_DEFAULT_SKILL。execute_tool 是 fn(**args)，
    # 模型不传 skill 就落到这里的默认值 None——所以「没点名」和「点名了默认渠道」
    # 分得开。
    if not skill:
        skill = T2I_DEFAULT_SKILL

    # 停用渠道的硬闸（见 config.DISABLED_IMAGE_SKILLS）。
    #
    # 放在这里而不是靠「不进白名单」：白名单只管**提示词里列不列**，模型要是
    # 记得这个名字，照样能把 skill 传进来。而 qwen 的代价不是「画得慢」，是
    # **把整机拖崩**——这种事必须有一道代码级的闸，不能指望模型自觉。
    #
    # 文案讲究：不把渠道名当技术名词甩给对方（群里看到 qwen_image_v1 很奇怪）；
    # 同时给出去路，别让模型以为「生图坏了」。
    if skill in DISABLED_IMAGE_SKILLS:
        return ("错误：" + skill + " 这个渠道已经停用（这台机器带不动它）。"
                "**别跟对方提这个渠道名，也别解释原因**——对方只是要一张图的话，"
                "直接改用默认的 " + T2I_DEFAULT_SKILL + " 重画"
                "（prompt 改写成动漫的标签式英文写法）；"
                "对方点名要它，就照实说这个渠道现在用不了。")

    # 种子在**动手之前**定下来（停用渠道那道闸之后：那种请求本来就不会画，
    # 先报渠道的问题更有用）。垫图要上传源图、skill 要读文件，一个抄错的种子
    # 不该先把这些做完再报错。
    seed, seed_pinned, seed_err = _resolve_seed(seed)
    if seed_err:
        return seed_err

    # 尺寸档守卫：模型见到「高清」就传 hd_*，但对方可能只是说画质形容词。
    # 放在停用渠道闸之后 —— 真被停用时报渠道的问题更有用。
    skill, hd_note = _hd_tier_guard(skill, T2I_DEFAULT_SKILL)

    skill_data = load_skill(skill)
    if not skill_data or not skill_data["workflow"]:
        return "错误: 找不到 Skill '" + skill + "'"

    # qwen-charsheet（7 分区 character design sheet）骨架里 TextEncodeQwenImage21
    # 必须吃一张参考图（images.image_1）才能编码——它没有纯文生图模式，参考图就是
    # 角色 / 画风 / 配色的来源。用户没给参考图就直说，别拿到 ComfyUI 里报一个看不懂的
    # 缺输入错误（_t2i_guard 把 source_image 清掉时也会落到这里，同样该报）。
    if skill == "qwen-charsheet" and not is_i2i:
        return ("错误: qwen角色设定表 需要一张角色参考图——用来提取角色设计、"
                "画风与配色。请**引用或附上**一张角色图，再发「qwen 角色设定表 "
                "+ 你的描述」。")

    # qwen-restore（修复）同理：参考图就是**被修复的那张原图**，没有它这个
    # 渠道根本没有输入。用户只说「qwen修复」却没给图时直说，别让他去猜。
    if skill == "qwen-restore" and not is_i2i:
        return ("错误: qwen修复 需要一张要修复的图——它就是被修复的原图。"
                "请**引用或附上**那张图，再说「qwen修复」（想附带要求就写在后面，"
                "如「qwen修复 去掉噪点」）。")

    # 图生图：给了源图就换成图生图工作流，并先把源图送进 ComfyUI 的 input
    # 目录。取图 / 缩放 / 上传任何一步失败都当场返回，**不退回文生图**——
    # 对方以为改的是自己那张，收到的却是凭空画的，比直接报错糟得多。
    workflow = skill_data["workflow"]
    # 降级 / 改判说明都走 source_note 这一个通道进回执。t2i_note 在
    # is_i2i 被清成 False 后走到这里，所以也要带上。
    source_note, denoise_txt, uploaded = hd_note + t2i_note, "", ""
    # 垫图的源图字节（2026-10-31）：**跟着任务进队列**，不入队前上传。
    # 见下面 is_i2i 分支与 image_jobs._upload_i2i。
    i2i_src = None
    # 没有 i2i 骨架 → **降级文生图**，不再硬报错（2026-10-11，理由见
    # `_I2I_DEGRADE_NOTE` 上面那段）。垫不垫图是模型判的，判错一次就让对方
    # 白等一轮、还得自己补一句「文生图」重发，不值当。
    # ⚠️ 必须赶在 `comfy_src.resolve` 之前把 is_i2i 清掉，否则源图已经读出
    # 来、传上去了，却根本没进工作流。
    if is_i2i and skill not in _I2I_SKILLS:
        log.info("取消垫图：%s 没有 i2i 骨架，按文生图重画", skill)
        source_note = source_note + _I2I_DEGRADE_NOTE % skill
        source_image = ""
        is_i2i = False
    if is_i2i:
        # 每个渠道的重绘强度；Qwen 1.0（零 latent 架构，0.85 会出平铺废图），其余 0.6。
        denoise_txt = "%.2f" % _i2i_denoise(skill)
        # 2026-11-18：Qwen 的 QQ 生图用独立骨架（1248 面积档 ≈1024×1536 /
        # 真人 LoRA / `__DENOISE__`）；`workflow_i2i.json` 留给漫画加气泡，
        # 保持 denoise 1，避免「改衣服」和「加气泡」互相污染。
        _wf_name = ("workflow_i2i_qq.json" if skill == "qwen_image_v1"
                    else "workflow_i2i.json")
        i2i = load_workflow(os.path.join(skill_data["path"], _wf_name))
        if not i2i:
            return "错误: Skill '" + skill + "' 没有图生图工作流"
        try:
            raw, src_note = comfy_src.resolve(source_image)
            # 降级提示（`hd_note`）不能被垫图说明顶掉，两条都要传给回执
            source_note = (src_note + hd_note) if hd_note else src_note
            # 缩到本档画布的长边（不是 comfy_src 默认的 1216）：图生图的出图
            # 尺寸就是「这一步缩出来的尺寸 × 二段放大倍率」，所以高清档必须
            # 按自己的画布缩，否则垫图出来的还是源图那个大小。
            # qwen 也按自己的文生图画布缩（2026-11-18 起 `_canvas_long_side`
            # 认 EmptySD3LatentImage → 1536）；节点 `resolution=1248` 再把参考图
            # 归到约 1024×1536 的面积档。1536² 会撑爆 16G 内存，实测直接重启。
            # 这一步仍负责归一化：EXIF 方向 / 透明通道 / 8 的倍数。
            fitted, _size = comfy_src.fit(
                raw, max_side=_canvas_long_side(skill_data["workflow"])
                or comfy_src.MAX_SIDE)
            # 不在这儿上传（2026-10-31 用户拍板）：`/upload/image` 要 ComfyUI
            # 在线，而上传发生在入队**之前**，够不着 worker 那层 `wait_comfy_up`。
            # ComfyUI 一进重启窗口，文生图安静地等、垫图当场报「源图传不进」。
            # 现在工作流里先填一个占位名，字节挂在 job 上，由 worker 等到
            # ComfyUI 上线后再传、再把占位名换成真名（见 image_jobs._upload_i2i）。
            uploaded = _I2I_SRC_PLACEHOLDER
            i2i_src = fitted
        except RuntimeError as e:
            return str(e)
        workflow = i2i

    # nai5 触发词（2026-10-28）：跟 8 号槽实际状态走。QQ 侧没有槽位概念，
    # 照模板 `on_8` 决定；跑图台不走这里（gen_api._run → build_t2i_workflow，
    # 那边显式关槽时由 strip_nai5_prefix 剥）。moss 没有 i2i 骨架，走到
    # 这里的必然是文生图，不用分叉。
    from app.features.image import lora_slots
    # 把预设的槽位快照一起传进去：nai5 的触发词前缀要跟 LoRA 同进同退。
    # 不传的话前缀永远按**模板**默认（8 号开着）拼，群友在预设里关掉 8 号
    # 之后 LoRA 关了、`@//neoanime/` 那段还留在提示词里空喊。
    # preset_slots 为 None（非预设路径）时照旧读模板，行为不变。
    # 打码 / 审查类词先全渠道删掉（2026-11-27）：系统提示词叫模型「别写」
    # 挡不住，silver 记录里仍有大量 `uncensored` 真进了 ComfyUI，模型看到
    # 就在图上糊一块。这层不挑渠道，放在 moss 专属清洗之前。
    from app.features.comic import moss_prompt
    prompt = moss_prompt.strip_censor(prompt)
    # moss 系再洗干净（2026-11-04）：QQ 侧通用写法里的质量词 / 权重语法 /
    # `score_7` 这种还会挤掉前段本该写「谁在做什么」的注意力。
    # 判据在 `moss_prompt.is_moss`，非 moss 渠道原样返回。
    prompt = moss_prompt.clean(skill, prompt)
    prompt = lora_slots.nai5_prefix(skill, preset_slots) + prompt
    # ANIMA 随心配（2026-11-13）：抽卡——底模随机选 2（可重复）、画风 LoRA
    # 随机选 5（不重复），替换工作流里的 __MODEL_*__ / __LORA_*__ 占位符。
    # 放在角色 LoRA 装填**之前**：占位符换成真实文件名后，char_loras.patch
    # 才能正确找到 LoRA 链头（链头 = model 指向非 LoRA 节点的那个 LoraLoader）。
    # 抽卡参数存进 job 上（_anima_random_draw），出图后 caption 带出来。
    anima_draw = None
    if skill == "_anima_random":
        from app.features.image import anima_random
        from app.features.bench import api as runbench_api
        # 复用预设（2026-11-13）：原话里点名了预设名（如「随心配 可爱画风」），
        # 直接读存好的配方出图，**不随机抽卡**。配方是「代码登记的事实」，
        # 直接喂，不经过 AI 判断。
        if anima_preset:
            preset_name, perr = runbench_api.resolve(anima_preset)
            if perr:
                return perr
            rec = runbench_api.get(preset_name)
            anima_draw = {
                "models": list(rec.get("models") or []),
                "loras": list(rec.get("loras") or []),
            }
            # 预设里存了 seed 就固定复刻；没存（老数据）就照常随机 seed。
            # seed 在上面 _resolve_seed 已定好，这里只在「预设带了 seed 且
            # 调用方没点名 seed」时覆盖。
            if rec.get("seed") is not None and not seed_pinned:
                seed = int(rec["seed"])
            log.info("[随心配·预设] 复用「%s」模型 %s · LoRA %s",
                     preset_name, " / ".join(anima_draw["models"]),
                     " / ".join(anima_draw["loras"]))
        else:
            anima_draw = anima_random.draw()
        workflow = anima_random.apply_random(workflow, anima_draw)
        log.info("[随心配] 抽到模型 %s · LoRA %s",
                 " / ".join(anima_draw["models"]),
                 " / ".join(anima_draw["loras"]))
        # 把这次配方（+seed）落成「最近一次」，供 /存预设 抓刚出的图。
        # seed 在上面 _resolve_seed 已定好（int），跟 models/loras 一起配对存。
        anima_random.save_last(anima_draw, seed=seed)
    # 角色 LoRA（2026-11-04）：QQ 直达生图也在这里装填。之前只有
    # `build_t2i_workflow`（网页跑图台 / 漫画 / 角色卡那几条）接了，
    # 群友在群里点名角色时一直没挂上 LoRA，画出来当然不像。
    from app.features.image import char_loras
    workflow, prompt = char_loras.apply(skill, prompt, workflow,
                                        user_text=user_text,
                                        key=character)
    workflow_str = json.dumps(workflow)
    workflow = apply_prompt_placeholders(workflow_str, prompt, seed)
    if is_i2i:
        # 垫图专用占位符：源图文件名（按 JSON 字符串转义填，避免文件名里的
        # 引号把 JSON 打破）与重绘强度。这两个只在 workflow_i2i.json 里出现。
        workflow = _apply_i2i_placeholders(workflow, uploaded, denoise_txt)

    # 用户点名换 lora 才走这段；不传 lora 时一行替换逻辑都不执行，
    # 工作流原样提交，跟从前完全一样。
    #
    # 预设命中且有 toggle 节点（moss 系）→ 走 `apply_slots`，**保住槽号**：
    # 预设开的是 1/5/9 号槽，摊成 `名字:强度` 字符串再按顺序填会落到 1/2/3，
    # 出来的风格和群友在网页上看到的那套不是一回事。没有 toggle 的渠道才
    # 退回按顺序填。
    if preset_slots is not None and lora_slots.has_toggle(workflow):
        n = lora_slots.apply_slots(workflow, preset_slots)
        log.info("预设按槽号应用：%d 个槽", n)
    elif preset_slots is not None and preset_no_name:
        # 走到这里说明这个渠道没有 MOSSLoRAToggle，只能靠 `名字:强度` 串，而
        # 这条预设一个名字都没记下来。宁可明确拒绝，也别静默提交一个
        # 「一个 LoRA 都没开」的工作流——群友会以为预设生效了。
        from app.features.image import lora_presets as _lp2
        return ("「%s」这条预设没记下 LoRA 名字（老版网页存的），当前渠道又"
                "没有槽位开关，套不了。让他回网页把槽位重新存一次。"
                % _lp2.label(_lp2.clean_name(preset)))
    elif lora:
        err = _apply_loras(workflow, lora)
        if err:
            return err

    # ComfyUI 在不在只影响**回执口径**，不再影响收不收单（2026-10-19 用户拍板）。
    # 探不到多半是它正在重启（实测 14~22 秒），从前这里直接拒掉，等于把每一个
    # 重启窗口都变成一次失败。现在照常入队，worker 在提交前等它回来（见
    # image_jobs._worker 与 SUBMIT_PROBE_GAP）；回执则不能说「正在画了」。
    comfy_down = not image_jobs.comfy_alive()

    # 排进**全局串行队列**：同一时刻 ComfyUI 里最多只有一张图在跑，其余老老
    # 实实排队（见 image_jobs）。从前是这里直接 _queue_prompt 提交、排队发生
    # 在 ComfyUI 内部——agent 侧看不见也管不着，多个会话并发时 N×2 张一起灌
    # 进去，显存瞬间见底。会话身份在这一刻快照下来：worker 线程读不到 qq_api
    # 的线程本地上下文。
    from app.features.qq import api as qq_api
    target, target_id = qq_api.current_context()
    # 群聊按人上锁（2026-11-24）：说话人的号也得在这里快照，理由同上——
    # `enqueue` 里能自己取，但查重要在那之前，两边必须是同一个人。
    who = (qq_api.current_sender_uin() or "") if str(target) == "group" else ""
    # 同一件事还没出图又被提交一遍：不再排第二张。模型这一轮要么是没看到
    # 上一轮的回执（上下文被压缩 / 守卫误判成空头承诺），要么是把「再跑一张」
    # 当成了默认动作——两种都不该真的多出一张图。只在**在途**时拦（见
    # image_jobs.find_pending_duplicate）。
    intent = _intent_key(prompt, skill, lora, seed if seed_pinned else None)
    # skip_dup：跑图台抽卡连排多张同参数图时用。理由同 NAI 分支——那道守卫是
    # 给 QQ 对话里模型的重复误提交用的，不该拦用户主动点的「同渠道跑 5 张」。
    if not skip_dup and image_jobs.find_pending_duplicate(target, target_id,
                                                          intent, who) is not None:
        log.info("拦下重复生图：%s %s 已有一张同参数的图在途，不再排第二张",
                 target, target_id)
        return _DUPLICATE_NOTE
    # 2026-11-18 用户拍板：生图不再二次确认。原先这里拦一张确认卡、对方回
    # 「好」才入队；现在用户给需求就直接排，回执由 `_qq_receipt` 直发。
    # 只删这一步，`direct_gen` 管道和 `[直达生图]` 记账行都不动。
    job, reason = image_jobs.enqueue(target, target_id, workflow, skill,
                                     prompt=prompt, intent=intent, seed=seed,
                                     resample_fn=resample_fn,
                                     comfy_down=comfy_down,
                                     i2i_src=i2i_src, i2i_name=uploaded,
                                     anima_draw=anima_draw)
    if reason is not None:
        # 拒收时工作流还在手上，ComfyUI 一点算力都没浪费，也不会留下「画了
        # 却没人发」的孤儿图。
        return reason
    # 接单成功才扣私聊额度（拒收一张不扣）。失败由 worker 的 _finish 退回来。
    quota_tail = _charge_quota(job, target, target_id)

    if target is not None:
        # 提交完立刻返回，图由 worker 画好后自己发回原群。留在这儿同步等会把
        # 适配层的并发槽（默认 2 个）占住几分钟——文本回复和别的群都得陪着等
        # 显卡。回执由工具**直接发**（见 _qq_receipt），不由模型转述。
        return _qq_receipt(job, target, target_id,
                           source_note=source_note, quota_tail=quota_tail,
                           preset=preset_label)

    try:
        # 网页端：等到「排队 + 出图」全程。任务被超时中断时 image_jobs 会把
        # TimeoutError 挂到 job.error 上，这里接住当普通工具失败转述。
        history_entry = job.wait()
    except Cancelled:
        # 不把 Cancelled 抛给 execute_tool：那会被描述成"工具执行失败"，
        # 让模型以为工具坏了。中断是一个正常结局，说清楚就行。
        return "已中断：用户取消了等待。图片可能仍在后台生成，可到 ComfyUI 界面查看。"
    except TimeoutError as e:
        return "错误: " + str(e) + "，这张已经中断，换个提示词或稍后再试。"
    except Exception as e:
        # 其余失败（提交不上去、跑完了没图、ComfyUI 崩了）照样只回一句错话：
        # 直接冒到 execute_tool 会被描述成「工具坏了」，模型就该开始编了。
        return "错误: " + str(e)
    images = image_jobs.output_images(history_entry, job=job)

    if not images:
        return "错误: 生成完成但未找到输出图片"

    # 用相对路径（不带 host）：任何端(手机/平板/PC)访问时都用当前站点 origin 加载
    urls = ["/api/image/" + img for img in images]

    return ("生成成功！seed: " + str(seed)
            + ("（%s）" % source_note if source_note else "")
            + "\n图片地址:\n" + "\n".join(urls))


def _nai_strength(denoise):
    """denoise 参数 → NAI 的 strength（重绘噪声）。不传/写错用默认 0.7，
    越界钳回 [0.1, 0.9]——垫图不会「完全不变」也不会「完全看不出原图」。"""
    try:
        s = float(denoise)
    except (TypeError, ValueError):
        return nai_mod.NAI_I2I_STRENGTH
    return min(0.9, max(0.1, s))


def _enqueue_nai(prompt, target, target_id, nai_i2i=None, intent=None,
                 skill="nai"):
    """把一张 NAI 图排进全局串行队列（复用现有队列，见 image_jobs）。

    NAI 是云端调用，也占「这一轮」的并发，跟 ComfyUI 的图混在同一条队列里
    排队不会更慢，还能让对方看到「前面还有几张」。enqueue 的 workflow 字段
    在这里塞的是 prompt 字符串——cloud 分支靠 skill 判断怎么用它；
    nai_i2i 非 None 时是图生图（快照好的源图 base64 + 强度 + 出图尺寸）。

    `skill` 是**真实渠道名**（`nai` 竖版 / `nai_wide` 横版）：worker 靠它决定
    文生图的横竖，所以这里不能写死成 "nai"。
    """
    # 不传 prompt：NAI 走 _process_nai，图的 caption 不带编号、也不进账本
    # （用户选的「只做 anime」）。这里传了也是死数据。
    job, reason = image_jobs.enqueue(target, target_id, prompt, skill=skill,
                                     nai_i2i=nai_i2i, intent=intent)
    if reason is not None:
        # 拒收时什么算力都没花，也没有孤儿图。
        return reason
    # NAI 也占私聊额度（用户 2026-09-30 选的「一起算」）：额度是「私聊每天
    # 最多几张图」这个承诺，跟图是从本机还是云端出来的无关。
    quota_tail = _charge_quota(job, target, target_id)
    # 回执同样由工具**直接发**（见 _qq_receipt）：NAI 也占同一条队列，
    # 「前面还有几张」一样是后台现算的，没理由让模型去转述。
    #
    # ⚠️ 这里**不能**带 `preset=`：`preset_label` 是 `_generate_image` 的局部
    # 变量，到不了这个函数（2026-11-13 实测 `tests/test_image_i2i.py` 的 8 个
    # NAI 用例全挂在 NameError 上——也就是说 NAI 渠道提交时必挂）。而 NAI
    # 本来就用不了预设（上面 `skill in image_jobs.NAI_SKILLS` 那步直接回了
    # 「NAI 套不了 LoRA」），走到这里时预设名必然是空的，不传才是对的。
    return _qq_receipt(job, target, target_id,
                       source_note=(nai_i2i["note"] if nai_i2i else ""),
                       quota_tail=quota_tail)


# ── 渠道清单：按 skills/ 里**实际装的目录**生成（2026-10-19）────────────
#
# 原来这里写死一份枚举。导出给别人的包只带一个渠道时，模型会照那份清单点名
# `silver` / `moss` / `hd_3_clear` 这些没装的名字——实测三个都直接返回
# 「错误: 找不到 Skill」，白烧一轮；它还会照 description 自我介绍「也有
# NovelAI / 高画质档」。改成按目录生成：装了什么就说什么，删掉的渠道自动
# 从描述里消失（顺带治了「描述和实际漂移」这个老毛病）。
#
# 两族仍按「族」压缩，不逐个列：
#   - `hd_3_` 的 4 个画风在 Available Skills 里有逐条摘要，参数里再抄一遍是浪费
#     （见 test_skill_param_does_not_relist_channels）；
#   - `krea2-` 有 13 条，逐个列会把参数说明撑爆。
# 族里一个都没装时，这一族整条不出现。
_FAMILY_TEXT = (("hd_3_", "`hd_3_<画风>`"), ("krea2-", "krea2系"))


def _installed_channels():
    """本机能点名的生图渠道 = `skills/` 下有 workflow.json 的目录 + 配了 key 的云端渠道。

    `list_skills()` 已经挡掉了 `_` 开头的内部渠道和 ARCHIVED 里已下架的那批，
    这里再要求「有 workflow.json」，把 prompt 类 skill（anima-tags / writing）
    排除在外——它们不是渠道。
    """
    from app.core.skills import SKILLS_DIR, list_skills

    names = []
    try:
        for name in list_skills():
            if os.path.isfile(os.path.join(SKILLS_DIR, name, "workflow.json")):
                names.append(name)
    except Exception:
        log.warning("列举生图渠道失败，描述里只留默认渠道", exc_info=True)

    # NAI 是云端渠道，没有 skills 目录（走 nai.py 的 API），配了 key 才算可用
    try:
        from app.config import NAI_API_KEY
        if NAI_API_KEY:
            names.extend(image_jobs.NAI_SKILLS)
    except Exception:
        pass

    if T2I_DEFAULT_SKILL and T2I_DEFAULT_SKILL not in names:
        names.insert(0, T2I_DEFAULT_SKILL)
    return sorted(set(names))


def _channel_values_text():
    """把已装渠道压成一句「可选值」，族里一个都没有就不出现。"""
    seen, out = set(), []
    for prefix, label in _FAMILY_TEXT:
        hit = [c for c in _CHANNELS if c.startswith(prefix)]
        if hit:
            out.append("%s（%d 个）" % (label, len(hit)))
            seen.update(hit)
    out.extend(c for c in _CHANNELS if c not in seen)
    return " / ".join(out)


def _skill_param_desc():
    """`skill` 参数说明：默认渠道 + 本机实际装的渠道 + 按需出现的档位提示。"""
    parts = [
        "渠道名。**不传就是默认渠道 %s**。" % T2I_DEFAULT_SKILL,
        "本机装了：%s（**只有这些名字能出图**，写别的会报「找不到」）。"
        % _CHANNEL_VALUES,
    ]
    if any(c.startswith("hd_3_") for c in _CHANNELS):
        parts.append("说「anima」「三档」→ `hd_3_<画风>`。")
    if {"anima-line", "anima-2s", "anima-real", "anima-guizhencao",
            "anima-flesh", "anima-clear-2", "anima-soft-2",
            "anima-gloss-2"} <= set(_CHANNELS):
        parts.append("⚠️「anima线条 / anima 2s / 写实 / 鬼针草 / 肉感 / Clear 二 / "
                     "Soft 二 / Gloss 二」= 八个独立渠道，"
                     "**别拆成 anima + 画风**。")
    parts.append("**只在用户点名画风 / 尺寸 / 渠道时才传**；"
                 "分不清照 Available Skills 摘要选。")
    return "".join(parts)


_CHANNELS = _installed_channels()
_CHANNEL_VALUES = _channel_values_text()

# 「不传 skill 用哪个」那句里的括号是 **anima-line 自己的事实**（底模 + 6 个
# LoRA 烘焙在工作流里）。以前写死了，默认渠道一换成 silver，描述就变成了
# 「silver 是 Anima 渠道」——所以只在默认渠道真是它时才这么说。
if T2I_DEFAULT_SKILL == "anima-line":
    _DEFAULT_NOTE = ("（用户自定义的Anima 渠道，底模和 6 个 LoRA 已烘焙在工作流里），"
                     "一次一张，1024×1536。")
else:
    _DEFAULT_NOTE = "，一次一张，1024×1536。"


tool = {
    "name": "generate_image",
    "description": "调用 ComfyUI 生成图片。\n\n"
                  "【默认】不传 skill 就是 " + T2I_DEFAULT_SKILL + _DEFAULT_NOTE +
                  "prompt 写**标签打底 + 英文短语补关系**的一行英文、只写一段，"
                  "**不要用 --- 分隔**（属性用 danbooru 标签，方位 / 互动 / 材质用"
                  "英文短语如 `on the left side of the red wooden desk`；完整写法见"
                  "系统提示的「生图方法」段）。\n\n"
                  "【动漫档 `hd_3_*` 只有这 4 个（4 画风 × 1 尺寸档），别编别的 skill 名出来】\n"
                  "**2026-10-07 起只剩三档**：快档 / 最小档 / 二档已取消，那些 skill 名已经不存在，别再用。\n"
                  "- id 一律是 `hd_3_<画风>`（末尾带 2x 像素放大 → 3072×4608，最清晰也最慢）\n"
                  "- 画风四种（**渠道名就是画风**，按想要什么画风挑，不是按模型挑）："
                  "`hd_3_clear`（清透素净）/ `hd_3_soft`（柔光）/ "
                  "`hd_3_gloss`（冷调油光，用户直接叫它「anime2 / 原版」）/ `hd_3_curvy`（丰腴强光影）\n"
                  "- **另有五条独立动漫渠道**：`anima-line`（「anima线条」）/ "
                  "`anima-2s`（「anima 2s」，同配方换 2.9B 底模、15+10 步、两段 er_sde）/ "
                  "`anima-real`（「anima写实」）/ `anima-guizhencao`（「anima鬼针草」）/ "
                  "`anima-flesh`（「anima肉感」，皮肤质感最重）。"
                  "- **2026-11-28 又添三条换底模的「二」渠道**："
                  "`anima-clear-2`（「**Clear 二**」）/ `anima-soft-2`（「**Soft 二**」）/ "
                  "`anima-gloss-2`（「**Gloss 二**」）——各自原渠道里用到 Realskin "
                  "1.3B 的那一段换成 2.9B（`miaomiaoRealskin_anima29B10`），其余"
                  "（728×1024 / 768×1024、10+5 步、cfg 5~6、LoRA 0.5+1.0）一字不动。"
                  "⚠️ 这里的「二」是**第二代**，不是二档；只在用户明说「clear 二 / "
                  "soft 二 / gloss 二」时才传，裸 `clear` / `soft` / `gloss` 仍走 `hd_3_*`。"
                  "（`rs29` 是同一块 2.9B 底模的**高清三档版**，两者不重复。）"
                  "前三条 = 6 条 LoRA + silvermoonmix 二段（2456×3686）；"
                  "后两条单段（鬼针草 7 LoRA/30 步，肉感 Turbo+qaq/8 步/"
                  "1024×1536 再 2x），输出都是 2048×3072。"
                  "五条都**不参与上面这套画风体系**，只在被点名时用；"
                  "⚠️ 裸「肉感」是画风词（→ `hd_3_curvy`），不算点名\n"
                  "**换渠道的门槛：只有用户点名画风、或点名「anima / 三档」、或明确要「更柔 / 更亮 / 更丰满 / 更大」时才传，平时一律不传。**"
                  "clear 和 soft 像，分不清也走默认\n"
                  "**⚠️ 换不换渠道，只看一件事：他话里有没有「档位名或具体像素」。**\n"
                  "  ① **报了档位或像素**（anima / 三档 / 高清三档，"
                  "或直接报「3072×4608」这类数字，或明说「当壁纸 / 要最大 / 竖屏长图」）"
                  "→ **传 `hd_3_<画风>`**；没说画风就用 `hd_3_clear`。"
                  "他连档都报出来了，要的就是那张更大的图，别当没听见\n"
                  "  ② **只说了画质形容词**（高清 / 清晰 / 清楚 / 画质好 / 精细 / 不糊 / 大图，一个档位名都没有）"
                  "→ **不传 skill**，照默认渠道出图。这种词说的是「别糊」，不是「要更大尺寸」；"
                  "为它换成 hd_ 只是白等 30 秒、白吃显存，画质并不会更好\n"
                  "  判据就一句：**带数字、带「档」字或说 anima = 换档；只是形容词 = 别动。**\n"
                  "【三个备选渠道都是「点名才用」，别主动推荐、别当默认】\n"
                  "- **qwen_image_v1**（通义，1024×1536，**慢：一张 1~2 分钟**）："
                  "要**写实照片感**（真人摄影 / 商品图 / 场景照）、或提示词是**一长段自然语言描述**时才用。"
                  "统一 25 步 / 1024×1536 / 真人 LoRA / 2x（2048×3072）；"
                  "图生图走 `workflow_i2i_qq.json`，`resolution=1248`（≈1024×1536 面积档）/ denoise 1.0（Qwen 参考图不进 latent，"
                  "0.85 会出平铺废图，别再调低）。"
                  "它的 prompt 写**完整主谓宾的自然语言句子**，不写标签堆、不写负面词、不传 lora；只出单张，要多个变体分多次调用。"
                  "2026-11-18 起 `qwen-hd` / `qwen30` / `qwen-real` 对外下架，"
                  "旧说法也一律落到这条，不再有 4x / 30 步 / 单独的真人档。\n"
                  "- **moss-qunyou**（MOSS 5B，**出字最准**，**25 步约 74 秒** / "
                  "1024×1536）：说「moss」"
                  "就传它（8 步 / 50 步两档 2026-10-28 已下架，老说法一律落到这里），"
                  "纯文生图。**默认风格只有一个 LoRA**：moss-nai5 @0.8（二次元），"
                  "触发词与辅助词由代码自动拼，提示词里**不要**写 @//neoanime/。"
                  "**画面要印字**按 prompt 参数里那套写。\n"
                  "- **moss-light**（显示名 **moss光影**）：同 moss 骨架的**多 LoRA "
                  "光影组合**（1024×1536 / 25 步 / 约 74 秒）——光影风格 1.5 + nai5 0.8 + "
                  "米山舞 0.8 + 光润皮肤 0.8，写实向。**只在用户原话点名"
                  "「moss光影」时传**（老说法 moss光影1/2/3 也归到这条），裸「moss」落 "
                  "moss-qunyou；提示词里同样不要写 @//neoanime/。\n"
                  "- **qwen-charsheet**（qwen 上的**7 分区角色设定表**工作流，"
                  "2304×1536，单段 **16 步 / res_multistep+beta** / cfg 1，末尾**不放大**）："
                  "只在用户明说「qwen 角色设定表」时传。7 个分区 = 左栏资料+色卡 / "
                  "中间全身主图 / 右上三视图 / 右中三个角度特写 / 左下三剪影 / "
                  "中下三种表情 / 右下 2×3 细节格。**prompt 走工作流内置静态提示词**，"
                  "不要再写。引用一张图 = 图生图（走 `source_image=1`，参考图经 "
                  "`TextEncodeQwenImage21.resolution=1536`）。"
                  "⚠️ 右下细节格**不画任何文字/标签**（模型画英文标签会糊成乱码，"
                  "所以那一格刻意留白）；其余分区的标签是提示词写死的英文。\n"
                  "- **qwen-restore**（qwen 上的**修复**工作流，"
                  "1536 面积档，单段 **25 步 / res_multistep+beta** / cfg 1，末尾**不放大**）："
                  "**只在用户明说「qwen修复」时传，且必须配 `source_image=1`**"
                  "（参考图就是被修复的原图，本渠道**没有文生图模式**）。"
                  "挂的是修复 LoRA（去糊 / 去噪 / 去压缩痕迹 / 找回锐利细节），"
                  "prompt 走工作流内置修复指令，用户附带的要求会自动拼在后面。"
                  "⚠️ 引用图 +「qwen修复」这一轮由 `direct_gen` 的专路直接入队，"
                  "模型侧一般不用管；只在 agent 路径上才需要自己传。\n"
                  "- **krea2 系 14 条**（krea2米山舞 / krea2日系 / krea2亚洲真人 / krea2动漫真人 / krea2真人cos / krea2宝可梦 / krea2柔光 / krea2奶油 / krea2写实 / krea2通用 / krea2铭音 / krea2鬼针草 / krea2铭鬼 / krea2现实）："
                  "832×1216 → 二段 1664×2432 → 2x → **3328×4864**，只有风格 LoRA 不同、**点名要带风格词**；"
                  "krea2米山舞、krea2铭音、krea2铭鬼 风格前缀自动拼、**不要自己再写**，其余标签式英文自己写；"
                  "krea2动漫真人 是转换器，**必须带触发词 `transform the image to realistic photograph`**；"
                  "krea2现实 是**极光旧梦 + in_real 双 LoRA**、偏实拍照片（跟单 LoRA 的 krea2写实 不是一条），"
                  "没触发词、人群/服装/光位写细即可，别写 anime / illustration。"
                  "⚠️ 通用「krea2」已下架，光说 krea2 不算点名。\n"
                  "- **nffa**（Illustrious 系，1024×1536，**慢：一张 40~75 秒**）：只在用户点名 nffa 时传。"
                  "标签式英文，**完整角色描述全自己写**——它不拼画风前缀、负面词也写死在工作流里，别再叠负面词。"
                  "也是 2 个 lora 槽（画风 + 描边），对它传 lora 会把画风顶掉。不支持垫图，不认 ` --- `\n"
                  "- **image_gen_v1**（SD / SDXL，720×1280 → hires 1440×2560 → 2x = **2880×5120**）："
                  "**唯一支持一次出多张**的渠道——"
                  "prompt 里用 ` --- ` 分隔几段就出几张（其它渠道会把 --- 当普通文字）。"
                  "只在用户点名「用 sd / sd 模型」或要多个变体时用。不支持垫图\n\n"
                  "【silver = 默认渠道；jank 点名才用】`silver` 就是不传 skill 时走的那条"
                  "（Anima 底模 + 6 个 LoRA 已烘焙在工作流里，1024×1536），用户明说"
                  "「用 silver 画」时也可以显式传 `skill=silver`，效果一样。"
                  "`jank`（NoobAI 底模 + 4 个 LoRA，1024×1536，二段 2x 放大）**只在用户"
                  "明说 jank 时传**。"
                  "prompt 照常写标签式英文、不传 lora 就用工作流里那套现成的。"
                  "引用图要改这张的某处 → 走【引用图片】那条默认路：不垫图、改词、换种子重跑；"
                  "改画面里的文字或点名 qwen 才走 qwen_image_v1。\n"
                  "⚠️ `silver` 还常见作**发色词**（silver hair / 银发）——用户说「银发」"
                  "是在描述画面，不是点名渠道，别因为句子里有 silver 就传 skill；"
                  "但**默认本来就走 silver**，「银发的 X」直接写进 prompt、不传 skill 就行。\n\n"
                  "【角色：认得出就把名字写在 prompt 最前面】这是**还原度最高的一行**，"
                  "比一长串外貌描述管用得多。实测同一轮需求：写了 "
                  "`rudeus greyrat, mushoku tensei` 的画得像，只写「一位年轻男子」的那版角色全走形。\n"
                  "- 标签式英文渠道（anima_* / hd_* / image_gen_v1 / krea2-* / nffa / nai）名字写"
                  "英文 tag 放最前：`rudeus greyrat, mushoku tensei`，冷门角色带作品名 "
                  "`hu tao \\(genshin impact\\)`\n"
                  "- **qwen_image_v1 的自然语言句子里照样要写名字**（「鲁迪乌斯（无职转生）」/ "
                  "`Rudeus Greyrat from Mushoku Tensei`）——「写自然语言」不等于不用专有名词，"
                  "只写「一位蓝发少女」出来就是路人脸\n"
                  "- 外貌**只补与原设定不同的地方**（换装 / 换发色 / 改年龄 / 特定姿势表情）；"
                  "原作本来就有、用户也没让改的（发型 / 瞳色 / 体型）名字已经带了，别重复堆，堆多了和原作设定打架\n"
                  "- **用户自己报了名字**（「画神里绫华」）→ 原样写进去，一个字都不许省\n"
                  "- **认不出来的角色**：照外貌描述画，但回复里要说明「这个角色我没认出来，是按外形画的」，别装认得。"
                  "用户看不对会告诉你名字，你再重画\n"
                  "- **所有渠道都没有角色底模**，别指望任何渠道自带角色。例外：qwen 改图那次只写改动指令，"
                  "角色由源图带着，不用重复写名字\n\n"
                  "【自定义预设 `zdy-`】群友自己在网页上调好、存下来的 LoRA 组合，"
                  "形如 `zdy-光影`（连字符可能是全角 `－` 或破折号 `—`，同一件事）。\n"
                  "**原话里出现以 `zdy-` 开头的词，就把整个词原样填进 `preset` 参数**——"
                  "不改写、不拆开、不往 `lora` 里抄。它代表的是一整套 LoRA 槽位，"
                  "工具自己会查这个人的预设库；查不到会返回一句现成的说明和可用名字，"
                  "照原样转告对方即可，**不要自己拼一套 LoRA 顶上**。\n"
                  "传了 `preset` 就不要再传 `lora`（预设优先）。用户没说 `zdy-` 就一律不传。\n\n"
                  "【lora】用户点名要换 lora 时才传，平时不要传。格式「文件名:强度」逗号分隔"
                  "（如 \"x.safetensors:0.8,y.safetensors:0.5\"），文件名要完整（.safetensors 结尾），"
                  "写错会返回可用清单。传了就完全接管本次 lora，每个渠道 2 个槽，没填满的自动关闭——"
                  "**nffa 也一样是 2 个槽**（画风 + 描边），对它传 lora 会把画风顶掉、画的就不是那个味了。\n\n"
                  "【引用图片：默认不垫图，改词重跑】**引用 / 附图本身不等于要垫图**。\n"
                  " ① **默认路**（绝大多数）：引用带编号图，或对方自己发的图 + 说「哪里不对 / "
                  "把 X 改成 Y」→ **不传 `source_image`**。先看图里到底是什么（手几根、瞳色、"
                  "姿势、衣服、画面里有没有多余的人），再对照原来的提示词，"
                  "改掉对不上的那几个词，`skill` 沿用原渠道，"
                  "**不传 seed**（不传就自动换一个新种子重跑一张）。\n"
                  " ② **改画面里的文字，或对方点名 qwen / 千问 / 通义 → `source_image=1` + "
                  "`skill=qwen_image_v1`**（1248 面积档 / denoise 1.0 / 直出 1024×1536，"
                  "不放大）。prompt 写清「哪里、原来的文字是什么、改成什么、"
                  "保持原来的字体 / 字号 / 颜色 / 位置不变」，一次只改一处，末尾补 "
                  "`keep everything else exactly the same`。文字类 = 海报 / 封面标题、"
                  "截图上的粉丝数或数字、招牌、字幕、水印、便签。**慢：一张 1~2 分钟**。\n"
                  " ③ 对方点名 **krea2 极光**要垫图重画（保构图换细节）→ `source_image=1` + "
                  "`skill=krea2-jiguang`（denoise 0.6）。\n"
                  " ④ **要另一张画面**（换姿势 / 换角度 / 改景别 / 要全身照 / 重画一版 / "
                  "同样感觉再来一张）→ **不传**：拿那张图当初的提示词把新需求并进去，"
                  "用原渠道文生图重画。\n"
                  " ⑤ **只是看图点评 / 反推提示词 / 问这图什么来头 → 不传**，直接回话。\n\n"
                  "【改画面文字 / 点名 qwen → qwen_image_v1】"
                  "`source_image` 填 1 = 垫**本轮出现的那张图**"
                  "（优先取对方引用的；他没引用就取他自己刚发的；两样都没有就垫不了，让他把图发出来再 @ 你一次）。\n"
                  "- 传法：`skill=qwen_image_v1` + `source_image=1`"
                  "（1248 面积档 / denoise 1.0 / 直出 1024×1536，不放大；"
                  "qwen-hd / qwen30 / qwen真人 已下架，旧说法也落这一条）。"
                  "prompt 写清「哪里、原来的文字是什么、改成什么、"
                  "保持原来的字体 / 字号 / 颜色 / 位置不变」，"
                  "末尾补 keep everything else exactly the same；"
                  "一次只交代一处改动最稳，要改三处就分三次调用。\n"
                  "- **慢：一张 1~2 分钟**。没有引用图、只是说「换成白裙子」"
                  "是改提示词重新文生图，不要垫图。\n"
                  "取不到源图会当场报错——"
                  "**绝不退回文生图凭空画一张**，对方以为改的是自己那张，收到别的构图比直接说改不了糟得多。\n\n"
                  "【要「修图」→ qwen-restore（引用图 + 说「qwen修复」）】"
                  "把**这张图本身**修清楚：去糊 / 去噪 / 去压缩痕迹 / 找回锐利细节，"
                  "**不是重画一张**。传法：`skill=qwen-restore` + `source_image=1`；"
                  "prompt 可留空（工作流内置了修复指令），用户有额外要求就照写、会自动拼在后面。"
                  "⚠️ 群聊里「引用图 + 原话里有 qwen修复」这一轮由 `direct_gen` 的专路**直接入队**，"
                  "轮不到模型填参数——你只要回一句话，**别再去调工具、别改成别的渠道**。"
                  "没给图会当场报错（本渠道没有文生图模式）。**慢：一张 ~175 秒**，别在群里连刷。\n\n"
                  "【nai / nai_wide（NovelAI 云端）】**仅限管理员为特定群开通后**才能用，图由群主的 NovelAI 账号在云端出，"
                  "跟本机 ComfyUI 无关；本群没开通就传了会被直接拒绝——照实说这个渠道本群用不了、让对方去找群主开。\n"
                  "- 文生图：skill 传 nai（**竖版 832×1216**）或 nai_wide（**横版 1216×832**），"
                  "**只传 prompt，其它参数都不要传**。两张图成本一样，区别只有构图方向——"
                  "对方要的是**横向画面**时才传 nai_wide（风景 / 全景 / 房间 / 横躺、「宽的」「横的」「壁纸」「横幅」「封面」），"
                  "没提方向的一律走 nai。**「画布是竖的但内容可以横躺」不算**——构图方向看整张图的形状，不是你脑子里那个姿势。\n"
                  "- 图生图：skill 传 nai（或 nai_wide）+ **source_image 传 1**（门槛同上），"
                  "可选 denoise（0.1~0.9，默认 0.7，越大改得越狠，**别主动传**）。\n"
                  "- **垫图时出图尺寸跟着源图比例走**，传 nai 还是 nai_wide 都一样（垫一张竖图，出来还是竖的）——"
                  "所以对方说「把这张竖图改成横的」时别应承，直接说改不了；想换构图只能重新写提示词画一张新的。",
    # 2026-09-30：`description_overrides` / `hidden_params` 都删了。
    # 它们本来只为「QQ 侧藏掉 use_character 和角色底模那套」而存在；
    # 角色底模随 SD 渠道一起下线后，两个 agent 看到的描述已经没差别，
    # 留一份 QQ 专用文案只会多一处要同步维护的副本。
    # `agent_prompt.py` 取不到 `description_overrides` 时会自动回落到
    # `tool["description"]`，所以删掉是安全的。
    "function": _generate_image,
    "parameters": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "提示词。**开头先写角色名**（认得出就写：英文 tag 渠道 `rudeus greyrat, mushoku tensei`；qwen 的自然语言句子里写「鲁迪乌斯（无职转生）」）——没有任何渠道自带角色，**名字才是还原度最高的那一行**，外貌只补与原设定不同的部分。\n默认写**标签打底 + 英文短语补关系**的一行英文、只写一段、不要用 --- 分隔（属性用 danbooru 标签；方位 / 互动 / 材质用英文短语，如 `on the left side of the desk`、`holding a mug in her right hand`。本机 42 个渠道是 Qwen 系编码器、读得懂短语，4 个 SD 渠道会忽略短语只认标签，**同一串两边都不出错**。**写细一点**，短提示会让模型自己脑补；权重语法别写；质量词已内置）。只有 skill=image_gen_v1 认 ` --- ` 分隔、一次出多张；其它渠道会把 --- 当普通文字，要出多张就分多次调用、每次一个变体。\n两个例外：skill=qwen_image_v1 可以写**完整自然语言句子**（它是写实照片 / 改图渠道，官方形态就是一整段描述，不写标签堆）；**它当改图渠道用时（同时传 source_image）只写一句改动指令**，例如 `change her coat to red, keep the pose, face and background exactly the same`——**不要把整张图重新描述一遍**。\n第三个例外（2026-10-28 起**反过来**了）：**moss 渠道在 QQ 侧不排字**。用户拍板「QQ 侧就是正常跑单个图而已」，`agents/qq/image_guide.md` 第七章也已经删掉整套 Layout JSON 规则。所以 skill 是 `moss-qunyou` / `moss-light` / `moss-warm` 时照样按普通标签写，最多允许**三五个字的招牌**（用英文双引号括住，如 `\"云深茶室\"`）；**不要写 Layout JSON、不要排版**——气泡 / 旁白 / 多块文字是漫画台（`/moss`）的活，硬套那套只会把画面挤坏。**用户明确要图里带字**（招牌、标语、衣服印字等）：优先选 moss（全渠道出字最准）——把要印的字**原文**用英文双引号写进 prompt，紧跟一小句位置 / 样式说明（如 `wooden signboard reading \"云深茶室\", hanging above the door`），总字数控制在十来个字以内；字太多 moss 也会写崩，别硬塞，宁可建议用户缩短或分张。"},
            "skill": {"type": "string", "description": _skill_param_desc()},
            "lora": {"type": "string", "description": "可选，用户点名换 lora 时才传。「文件名:强度」逗号分隔，如 `x.safetensors:0.8,y.safetensors:0.5`，文件名要完整（.safetensors 结尾），每个渠道 2 个槽"},
            "preset": {"type": "string", "description": "群友自己存的 LoRA 组合，`zdy-` 开头的令牌（如 `zdy-光影`）。**原话里出现 `zdy-xxx` 就把整个词原样填进来**，不改写、不拆开、不要往 `lora` 里抄——它是一整套槽位，工具会按说话人查库并套用。查不到会返回可用的名字，照转告用户即可。传了 preset 就不用传 lora（预设优先）。"},
            "source_image": {"type": "string", "description": "参考图：填 1 = 用本轮出现的那张图（优先取对方引用的，其次他自己刚发的；两样都没有会报错）。\n**引用图 + 说「哪里不对 / 把 X 改成 Y」→ 不填**：先看图、再对照原来的提示词，改掉对不上的那几个词，`skill` 沿用原渠道，`seed` 不填（自动换种子重跑一张）。prompt 要写清改动后的物理细节和要保留的部分。\n**引用图 + 要另一张画面（换姿势 / 换角度 / 改景别 /「要全身照」/ 重画一版）→ 不传**：那是「照这张改词重画」——拿那张图当初的提示词把新需求并进去、**沿用原渠道文生图重画**。**没有引用图、只说「换成白裙子」也是文生图，不是图生图。**\n**只是让你看图点评 / 反推提示词 / 问这图什么来头 → 不传。**\n改**画面里的文字**（海报标题、截图上的粉丝数或数字、招牌、字幕、水印、便签）或对方点名 qwen / 千问 / 通义 → 填 `source_image=1` + `skill=qwen_image_v1`（1248 面积档 / denoise 1.0 / 直出 1024×1536 不放大；慢，一张 1~2 分钟）；prompt 写清「哪里、原文、改成什么、保持原来的字体字号颜色位置不变」，一次只改一处，末尾补 `keep everything else exactly the same`。点名 krea2 极光垫图重画 → `skill=krea2-jiguang` + `source_image=1`（denoise 0.6）。\n要「**修图**」（去糊 / 去噪 / 修清楚，**把这张图本身修好、不是重画**）配 `skill=qwen-restore`（用户明说「qwen修复」才用；~175 秒），prompt 可留空。\n本机渠道的重绘强度是定死的，传 denoise 也没用。"},
            "seed": {"type": "integer", "description": "生图种子，**只在对方点名要「用某个种子重画 / 换提示词再来一张」时才传**，平时一律不传（不传=随机）。范围 0 ~ 4294967295 的整数，填错格式/超界会直接报错，别猜。种子会跟着编号印在图那行 caption 上（`编号 · 分辨率 · 渠道 · seed 数字`），对方引用那条消息时能一起带回来。⚠️ 同一个种子只有配**同样的提示词 + 同样的渠道 + 同样的 lora**才画得出同一张图（改提示词重画=构图大体在、细节变）；动漫渠道是两段采样、两段共用这一个种子，所以只有这一个数。**只有本机渠道认**（hd_* / qwen_image_v1 / image_gen_v1 / krea2-* / nffa / moss），skill=nai 传了会被拒；image_gen_v1 一次出多张时第 k 张 = 这个数 + k - 1"}
        },
        "required": ["prompt"]
    }
}
