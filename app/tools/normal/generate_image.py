"""ComfyUI 生图工具"""

import os
import logging

import requests
import json
import random
from flask import request
from app import comfy_src, image_jobs
from app import nai as nai_mod
from app.cancel import Cancelled, is_cancelled
from app.config import COMFYUI_URL, DISABLED_IMAGE_SKILLS, QQ_AGENT_ID
from app.skills import load_skill, load_workflow

log = logging.getLogger("generate_image")


# 支持图生图（垫图）的 skill。本机有**两种图生图，机制不一样，别当成一件事**：
#
#   ① **重绘** = 动漫 12 档（`anima_*` / `hd_fast_*` / `hd_2_*`）。
#      `LoadImage → VAEEncode` 把源图编成 latent，一段 KSampler 在**它上面**
#      按 denoise 0.6 重新采样：构图大致还在，但整张画面都是重画的。
#      「照这张的姿势画一张动漫版」「垫它当参考」是这条路。
#   ② **编辑** = `qwen_image_v1`（2026-10-02 开放）。
#      源图**不进 latent**，而是当参考图送进 `TextEncodeQwenImage21`——一路进
#      视觉 token（模型「看见」这张图），一路进 conditioning 的
#      `reference_latents`（按位置拼进序列）。KSampler 吃的是那个节点吐出来的
#      **空 latent**，所以 denoise **写死 1**：它是「从零采样、但被参考图钉住」，
#      给它 0.6 等于在一个全零 latent 上减半噪声，位置信息直接乱掉。
#      「把外套换成红色，其余不动」这种**只改一处**的请求是它最强，
#      动漫档的重绘做不到这个精度（用户原话：qwen 图生图是最强的）。
#
# 两种都要对方**明确**说「改这张 / 垫这张」才传 `source_image`——光是引用了图
# 不算。这条边界写在两处（本文件末尾的工具描述 + agent_prompt 的 generate_image
# 条目），2026-09-27 整条链路停用就是因为模型「一看见引用图就往改图上想」。
#
# **hd_3_* / hd_4_* 不给**：三档本身就贵（1.5× + 二段 10 步，实测纯执行
# ~150 秒），四档再叠一段 3× 像素超分（整张 201.2 秒），加图生图只会更久。
# 注意这跟图生图的开销无关——图生图只比文生图多一次
# VAEEncode（实测 +3~6 秒，见 `_make_i2i_workflows.py`），是这两档自己贵。
#
# ① 动漫重绘的骨架（`workflow_i2i.json`）由 `_make_i2i_workflows.py` 从同目录的
# 文生图骨架生成：删 EmptyLatentImage、加 LoadImage + VAEEncode、一段 denoise
# 换占位符。二段的放大倍率照抄不动——所以出图尺寸是「源图缩到本档画布长边」再乘它。
_I2I_TIERS = ("anima", "hd_fast", "hd_2")   # hd_3 不给图生图
_I2I_STYLES = ("clear", "soft", "gloss", "curvy")
_I2I_ANIMA_SKILLS = tuple(t + "_" + s for t in _I2I_TIERS for s in _I2I_STYLES)
# 2026-10-06 私有化：qwen 编辑式改图**整体下线**（小小怪只有 anima 一族渠道）。
# 原先这里是 `_I2I_ANIMA_SKILLS + ("qwen_image_v1",)`；现在图生图只剩「重绘」
# 这一种机制——`LoadImage → VAEEncode → KSampler(denoise 0.6)`。
_I2I_SKILLS = _I2I_ANIMA_SKILLS

# ① 一段的重绘强度。**不给模型调**——它一调就会以为「调低 = 只微调」，
# 而对方要的是「照这张重画一张」。0.6 是实测既保得住构图、又出得来细节的位置。
# （qwen 那条不吃这个数：它的 latent 是空的，denoise 只能是 1，见上。）
I2I_DENOISE = 0.6

# 没点名 skill 时的文生图默认渠道。
#
# 2026-09-30 20:3x 起：**本机只剩 4 个动漫渠道，SD 渠道（image_gen_v1）已归档。**
# （2026-10-01 用户又拍板把 SD 保留回来——`skills/image_gen_v1/` 留在原地、
# `agents/draw/agent.json` 白名单里有它，所以它**又是可用渠道**了。
# 同日补齐：工具描述里已经写上它（ Anima 家族 16 个 + qwen + image_gen_v1 + krea2 +
# nai 共 19 个名字），QQ 白名单也放了它和 krea2——上面那条「已知的遗留不一致」结案。）
# 四个都由用户当天的 ComfyUI 工作流直接转来，共用同一套两段采样骨架，
# **差别在底模组合，表现为画风差异**——所以渠道名按**视觉特征**取，
# 模型看到名字就能联想效果（用户要求「形象的命名，这样有辨识度」）：
#
#   - `anima_clear`（**默认**）：清透素净、光最平。realskin → realskin（同一块底模）。728×1024。
#   - `anima_soft`：柔光哑光素肌。realskin → reality。728×1024。
#   - `anima_gloss`：冷调油光亮面。reality → realskin。768×1024 → 1.1× → 848×1128。
#   - `anima_curvy`：丰腴强光影。harem → reality。728×1024。
#
# 2026-10-01 先加了**三个尺寸渠道**（用户从 ComfyUI 导的 `高清快挡` / `高清二档` /
# `高清三档`），随后扩成**画风 × 尺寸档**的完整交叉，共 16 个：
#   - 画风 4 种：clear / soft / gloss / curvy（就是上面那 4 套底模组合）；
#   - 尺寸档 4 档：普通档 `anima_<画风>`（画布 728~768×1024）+ 三个高清档
#     `hd_fast_<画风>` / `hd_2_<画风>` / `hd_3_<画风>`（画布都是 1024×1536）
#     + 2026-10-26 新开的 `hd_4_<画风>`（同画布，末端 3× 像素超分）。
# **画风和尺寸是两维正交的**，不再是「一类渠道」。
#
# 高清档画布 1024×1536 → latent 128×192，输出 = round(latent × scale_by) × 8：
#   - `hd_fast_*`：放大 1×   → **1024×1536**。步数和常规渠道一样（10/5），**速度差不多**。
#   - `hd_2_*`：   放大 1.3× → **1328×2000**（round(166.4)=166、round(249.6)=250）。中间档。
#   - `hd_3_*`：   放大 1.5× → **1536×2304**。本机最大也最慢（二段 10 步），更吃显存。
#   - `hd_4_*`：   放大 1.5× → 1536×2304，**再经末端 3× 像素超分 → 4608×6912**。
#     采样跟 `hd_3_*` 逐字节相同，只多一段超分：`ImageUpscaleWithModel`
#     （`4x-AnimeSharp.pth`，节点 30/31）→ `ImageScaleBy` ×0.75（节点 32）。
#     本机没有 3× 模型，所以先 4× 再降采样，落点正好 3×。
#     2026-10-26 实测**整张 201.2 秒**、PNG 27.5 MB（JPEG 约 2 MB）。
#     ⚠️ 超分是**像素域**的，不是把 latent 撑大——后者实测 4× 跑 24 分钟
#     都没出图（见 `_make_hd4_channel.py` 开头的记录）。
#     **单开一档而不是改 `hd_3_*`**：用户当时还没验证大图私聊发不发得出去，
#     想留一条退路。
#     ⚠️ **为什么是 3× 不是 4×**：4× 出 6144×9216、PNG 40~46 MB，实测 QQ
#     上传在 offset=0 就 `error_code=323` 硬拒（真实上限 32 MiB），图根本
#     到不了对方。3× 的 PNG 约 27 MB，才在线上。这个尺寸是「能不能送达」
#     定下来的，别看着「4 档」就以为还能再放大。
#
# 12 个高清渠道由 `_make_hd_channels.py` 从「尺寸骨架 × 底模组合」生成，
# **不要手工改其中某一份 workflow.json** —— 手改会让 16 个渠道之间悄悄不一致。
# `hd_4_*` 另外由 `_make_hd4_channel.py` 从 `hd_3_*` 复制生成（只加超分节点）。
# ⚠️ 高清档的正向模板是 `@kibro, __MULTI_PROMPTS__`，但用户存的工作流里
# **没有 `@kibro`**（ComfyUI 存的是当时那张图的完整词），所以**重导尺寸骨架**时
# 必须显式传 `--prefix "@kibro, "`，否则脚本识别不出前缀、画风会不对。
#
# ── 2026-10-23：加第 17 个渠道 `vivid`（**SDXL，跟上面 16 个不是同一个架构**）──
# 用户：「v90-saturation-contrast-line 这个工作流给小小怪装上」+ 指定画师串前缀。
#   - 底模 `unholyDesireMixSinister_v90`（SDXL Checkpoint，自带 CLIP/VAE）；
#   - **单段**采样：dpmpp_2m / karras / 24 步 / CFG 7 / denoise 1，768×1024，无放大；
#   - 3 个 LoRA 必须是 **`_XL` 版**（用户文件里写的是 SD1.5 版，挂上去等于没挂）；
#   - 正向 = **写死的画师串前缀 + `__MULTI_PROMPTS__`**，那串就是画风的全部来源；
#   - **没有 `workflow_i2i.json`**，所以不在 `_I2I_SKILLS` 里（垫图会明确报不支持）。
# 结构上是 `CheckpointLoaderSimple` + `LoraLoader`（带 clip 槽），跟 anima 的
# `UNETLoader` + `LoraLoaderModelOnly` 完全不同 —— 改 `comfy_workflow` 那套
# 按节点认结构的逻辑时要记得还有这一种形状。
#
# 命名依据是**同种子两轮实测**（`_compare_channels.py`，对比图见
# `D:\AI\ComfyUI\output\_channel_compare.png`）：两轮特征一致 → 是模型特征不是种子运气。
# 最硬的一条是 `anima_curvy` 的体型差异，两轮都明显。
#
# ── 2026-10-27：加第 23 个渠道 `anima_lines`（anima 线条）──
# 用户：「帮我解压 anima 线条，然后给小小怪配置 anima 线条，模型和 lora 还有
# 工作流都准备好了」。来源 `C:\Users\LEGION\Downloads\anima线条.zip`。
#   - **Anima 架构，但两段用两块不同的底模**：一段 `miaomiaoRealskin_anima13`
#     串 6 个画风 LoRA，二段换成 `silvermoonmixAnimaEvolved_v2329BTurbo`
#     （5.6 GB，裸底模、绕过整条 LoRA 链）；末端 2x 像素超分 → 2464×3680。
#   - 两个 KSampler 都是 **cfg 1 / 20 步**（distilled 底模的工作点，别调高）。
#   - 正向模板**没有触发词前缀**，就是 `__MULTI_PROMPTS__` 本身 —— 重导时
#     必须显式 `--prefix ""`。
#   - 实测 149.0 秒（首跑）/ 211.8 秒（紧接着第二跑，被全局 180 秒掐掉）→
#     `config.SKILL_TIMEOUTS` 单独给 420 秒。
#   - 没有 `workflow_i2i.json`，不在 `_I2I_SKILLS` 里。
# 它跟 `anima_*` 那 16 个**不是画风档也不是尺寸档**：底模组合完全另起一套，
# 所以是独立渠道，不能靠 `anima_<画风>` 拼出来。
#
# ⚠️ 默认渠道换过两次（`anima_soft` → `anima_clear`，2026-09-30 21:3x 用户拍板），
# **每次换都会连累一批写死名字的地方**（工具描述、拒收话术、4 个 skill.md 的「默认」标记、
# `comfy_workflow.py` 的默认参数、以及一批测试）。所以：
#   - 下面这个常量是**唯一真相源**，话术/描述里要提默认渠道名一律 `%` 它，别写字面量；
#   - 换默认渠道时按 `tests/test_image_channels.py::DefaultChannelTest` 的报错清单挨个改。
#
# 工作流都直接取自用户 ComfyUI 里导出的文件——他每调一次就要重导一次，
# 步数/CFG/采样器/放大倍率**都是他随手调的旋钮，别把这里的数字当契约**。
# 历史：更早有过「单底模 anima」「双底模 anima_2」「anima_realskin / anima 两个渠道」
# 等阶段，都已随本次切换归档到 `skills/_archive_20260930/`。
T2I_DEFAULT_SKILL = "anima_clear"


# ─── QQ 侧生图开关 ───────────────────────────────────

def _qq_gate():
    """QQ 会话里的生图总闸 + 单群闸 + **私聊每日额度闸**；网页端不受限。

    靠 qq_api 的线程本地绑定知道「此刻在为哪个 QQ 会话服务」。管理页
    关掉后下一轮就生效（settings.json 走 mtime 缓存），不用重启。拒绝
    时返回一句模型能转述的话，而不是抛错——让它正常回话「生图被关了」，
    别让整轮变成工具执行失败。
    """
    from app import qq_api
    from app.agents import image_gen_allowed, image_quota_allowed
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
    from app import image_quota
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
    from app.agents import (private_image_daily_limit,
                            private_image_quota_whitelist)
    limit = private_image_daily_limit(QQ_AGENT_ID)
    if limit <= 0 or str(target_id) in private_image_quota_whitelist(QQ_AGENT_ID):
        return ""
    return ("（今天私聊额度 %d/%d，**剩 %d 张**，这是刚扣完的实时数，"
            "别照本轮开头那行额度说。）" % (used, limit, max(0, limit - used)))


# ─── 提交后的系统播报 ────────────────────────────────
#
# 2026-10-04 用户需求：**提交状态直接由系统发给用户，不靠 AI 转述**。
#
# 原设计把「已排队 / 前面还有 N 张」只当成 tool_result 回给模型，再由模型写
# 一句正文发出去。问题在于这条正文完全由模型自由发挥：
#   · 它可能把「排在第 5 位」说成「已经在画了」；
#   · 也可能整轮压根没调工具、却回一句「画着呢」（空头承诺守卫只拦得下一部分）。
# 用户原话：「ai 会撒谎」——所以要的是**代码给出的事实**，不经过模型的嘴。
#
# 措辞与「图片编号」（tag）绑定：群友引用这条消息时编号会回到模型眼前，
# 以后查「那张图什么提示词/种子」直接用这个编号（见 app/image_log.py）。
# 只在 QQ 会话发（target 非 None）；网页端本来就是同步等结果，不需要。

def _submit_notice_text(ahead, tag=None):
    """提交播报那句话。ahead>0 = 排队中，ahead<=0 = 已在画。

    编号放最前且原样（形如 HT-xxx）——它是群友引用时被正则抠回来的锚点，
    与图上 caption 同一套编号规则（见 image_jobs._caption / image_log）。
    不带编号时（NAI 那种不进账本的图）就不写那一段，整句与从前一致。
    """
    head = ("%s " % tag) if tag else ""
    if ahead > 0:
        return ("%s任务已提交，前面还有 %d 张排队，排到就画，画好会自动发到群里。"
                % (head, ahead))
    return "%s任务已提交，正在画，画好会自动发到群里。" % head


def _send_submit_notice(target, target_id, ahead, tag=None):
    """由系统直接把提交状态发到会话里；返回是否发出去了。

    **绝不因为发送失败而影响提交本身**：图已经在队列里了，播报只是锦上添花。
    失败只记日志（非好友私聊这类可预期失败降级成一条 warning，不打堆栈）。
    """
    from app import agents, qq_api
    if not agents.image_submit_notice(QQ_AGENT_ID):
        return False
    text = _submit_notice_text(ahead, tag)
    try:
        if target == "group":
            qq_api.send_group(target_id, text)
        else:
            qq_api.send_private(target_id, text)
        log.info("提交播报已直接发出（%s %s，前面 %d 张）：%s",
                 target, target_id, ahead, text)
        return True
    except Exception as exc:
        if qq_api.friend_required_error(exc):
            log.warning("提交播报发不出去 %s %s：对方还不是好友",
                        target, target_id)
        else:
            log.warning("提交播报发不出去 %s %s：%s", target, target_id, exc)
        return False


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

    兼容 LoraLoader（带 clip）和 LoraLoaderModelOnly（krea2 用的，只挂 model）。
    不硬编码节点 id（两个工作流的 id 编号不同），沿 model 输入的连线走：
    第一个槽的 model 来自 checkpoint 加载节点，后面每个槽的 model 来自前一个槽。

    起点识别用**小写包含**：ComfyUI 里同一个加载器有多种拼写——`CheckpointLoaderSimple`
    （image_gen_v1）、`UnetLoaderGGUF`（krea2）、`UNETLoader`（anima）。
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

    画布就写在**文生图骨架**的 `EmptyLatentImage` 里（图生图骨架把它删了，换成
    LoadImage + VAEEncode），所以这里读的是同一个 skill 目录的 `workflow.json`——
    不另立元数据，也就不会跟骨架走散。
    """
    for node in (workflow or {}).values():
        if node.get("class_type") == "EmptyLatentImage":
            ins = node.get("inputs") or {}
            try:
                return max(int(ins.get("width", 0)), int(ins.get("height", 0)))
            except (TypeError, ValueError):
                return None
    return None


# 官方 model card 推荐的质量词。只认这几个：`very aesthetic` / `absurdres`
# 是 NAI 那套的词，模型常顺手写，但它们**不算**官方质量词，不能当「已经写了」。
_QUALITY_TAGS = ("masterpiece", "best quality", "score_7")
_QUALITY_PREFIX = "masterpiece, best quality"


def _ensure_quality_tags(prompt):
    """prompt 里没有官方质量词就补在最前面。

    为什么要在代码层兜：23 个渠道的模板全都没有质量词（见调用处的注释），
    全靠模型自己写，而 flash 模型实测大约一半轮次会漏。漏了不会报错，
    只是出图发素——这种「不报错的退化」最难发现，所以不赌模型自觉。
    """
    low = (prompt or "").lower()
    if any(t in low for t in _QUALITY_TAGS):
        return prompt
    return _QUALITY_PREFIX + (", " + prompt if prompt else "")


def _generate_image(prompt, skill=None, lora=None, source_image="",
                    denoise=None, seed=None, use_character=None):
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

    # NAI（NovelAI）云端生图：群主独立 token，与 ComfyUI 完全隔离。
    # 不碰下面那套 ComfyUI 探活 / 加载 / skill：它走自己的云分支（见
    # image_jobs._process_nai），token 只给指定群用（app/agents.nai_allowed）。
    # 必须在 ComfyUI 探活之前就分流，否则没开 ComfyUI 的机器会被卡在探活那句。
    # 图生图（垫图）与文生图共用同一套 NAI 闸：nai_allowed 不放行，
    # i2i 也一样进不来——不新增开关。
    if skill == "nai":
        from app import nai, qq_api
        from app.agents import nai_allowed
        # 种子这事儿到 NAI 门口就停：它是云端出的图，模型版本、参数都在别人
        # 机器上，同一个数在 NAI 那边不保证还是同一张图（用户 2026-10-02 明确
        # 「NAI 加种子无意义」）。但**必须明说**，不能默默忽略——不然对方以为
        # 「同种子换提示词」这套在 NAI 上也成立，照着做就对不上图了。
        if seed is not None and str(seed).strip():
            return ("错误：NAI 是云端出图，种子指定不了（它那边同一个数也不保证"
                    "复现同一张）。要按种子重画只能走本机渠道：anima_* / hd_*_* / "
                    "qwen_image_v1 / image_gen_v1 / krea2。")
        target, target_id = qq_api.current_context()
        ok, why = nai_allowed(QQ_AGENT_ID, target, target_id)
        if not ok:
            return ("错误：" + why + "，本次不使用 NAI。"
                    "直接告诉对方现在用不了，别再重试。")
        if target is None:
            return "错误：NAI 仅支持 QQ 使用，网页端用不了。"
        # 垫图：只认本轮引用的图（comfy_src.resolve 的既有契约），取图失败
        # 就实话实说，绝不退回文生图——对方以为改的是自己那张，收到的却是
        # 凭空画的，比直接报错糟得多。base64 在这里算好快照进队列：
        # worker 线程读不到 qq_api 的线程本地上下文。
        nai_i2i = None
        if str(source_image or "").strip():
            try:
                raw, note = comfy_src.resolve(source_image)
                nai_i2i = {"image": nai.prepare_image(raw),
                           "strength": _nai_strength(denoise), "note": note}
            except RuntimeError as e:
                return str(e)
        intent = _intent_key(prompt, skill, lora)
        if image_jobs.find_pending_duplicate(target, target_id, intent) is not None:
            log.info("拦下重复生图（NAI）：%s %s 已有一张同参数的图在途",
                     target, target_id)
            return _DUPLICATE_NOTE
        return _enqueue_nai(prompt, target, target_id, nai_i2i, intent)

    # 垫图（图生图）：**模型传了 source_image 才算**，走下面那个 i2i 分支。
    #
    # 引用一张图本身**不触发它**——默认仍然是「只看，照它反推提示词画一张新的」。
    # 这条边界写在工具描述里（见本文件末尾的【引用图片】段），别在这里放宽：
    # 2026-09-27 整条链路停用，就是因为模型「一看见引用图就往改图上想」。
    is_i2i = bool(str(source_image or "").strip())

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

    skill_data = load_skill(skill)
    if not skill_data or not skill_data["workflow"]:
        return "错误: 找不到 Skill '" + skill + "'"

    # 图生图：给了源图就换成图生图工作流，并先把源图送进 ComfyUI 的 input
    # 目录。取图 / 缩放 / 上传任何一步失败都当场返回，**不退回文生图**——
    # 对方以为改的是自己那张，收到的却是凭空画的，比直接报错糟得多。
    workflow = skill_data["workflow"]
    source_note, denoise_txt, uploaded = "", "", ""
    if is_i2i:
        if skill not in _I2I_SKILLS:
            # ⚠️ 话术里**不许提 qwen_image_v1**：它早已下线、也不在 QQ 白名单里，
            # 提了模型会真的把它传进来，然后拿到「找不到 Skill」。
            # 2026-10-23 加 vivid 时顺手修掉（vivid 走的正是这条分支）。
            return ("错误: " + skill + " 不支持图生图（垫图 / 改图）。"
                    "去掉 source_image 按文生图重来；对方确实要垫图，就换一个"
                    "支持的渠道——照那张的构图重画一张，用 "
                    "anima_clear / hd_fast_clear / hd_2_clear（按对方要的尺寸挑）。")
        # 重绘档吃这个数；qwen 的骨架里 denoise 写死 1、没有 `__DENOISE__`
        # 可替（见模块开头②），所以这里对它是个空操作。
        denoise_txt = "%.2f" % I2I_DENOISE
        i2i = load_workflow(
            os.path.join(skill_data["path"], "workflow_i2i.json"))
        if not i2i:
            return "错误: Skill '" + skill + "' 没有图生图工作流"
        try:
            raw, source_note = comfy_src.resolve(source_image)
            # 缩到本档画布的长边（不是 comfy_src 默认的 1216）：图生图的出图
            # 尺寸就是「这一步缩出来的尺寸 × 二段放大倍率」，所以高清档必须
            # 按自己的画布缩，否则垫图出来的还是源图那个大小。
            # qwen 那一档不受这个尺寸影响：它的文生图骨架是 EmptySD3LatentImage，
            # `_canvas_long_side` 读不出画布 → 落回 MAX_SIDE，而出图尺寸最终由
            # 骨架里 `resolution` 那个面积档决定——这一步对它只是归一化
            # （EXIF 方向 / 透明通道 / 8 的倍数），不是定尺寸。
            fitted, _size = comfy_src.fit(
                raw, max_side=_canvas_long_side(skill_data["workflow"])
                or comfy_src.MAX_SIDE)
            uploaded = comfy_src.upload(fitted)
        except RuntimeError as e:
            return str(e)
        workflow = i2i

    workflow_str = json.dumps(workflow)

    # 替换占位符。seed 已经在上面定好了（对方点名就照用，没点名才随机）。
    #
    # ⚠️ 动漫系渠道（anima_* / hd_*_*）是**两段采样**，工作流里有两个 KSampler、
    # 两处 `__SEED__`，而下面这两行是**全局替换** ⇒ 一二段拿到的是同一个数。
    # 所以「这张图的种子」始终就是报出去的那一个数：把它填回 ComfyUI 的两个
    # KSampler 就能复现。别看到「两个采样器」就以为要报两个种子。
    # __MULTI_PROMPTS__ 可以独占一个 JSON 字符串，也可以嵌在更大字符串里
    # （如节点 4 = "@kibro, __MULTI_PROMPTS__"，工作流自带固定画风/触发词前缀）。
    # 统一按「字符串内部转义替换」处理，两种都兼容。
    # ─── 质量词兜底 ─────────────────────────────────────
    # 官方 model card 要求 prompt 以 `masterpiece, best quality` 打头，而
    # **23 个渠道的模板里一个都没内置**（anima 系是 `@kibro,
    # __MULTI_PROMPTS__`，miao 只有睫毛细节，vivid 只有画师串）。
    # 2026-10-25 探针实测：模型大约一半的轮次会漏写质量词，漏了出图明显发素。
    # 这里兜一道——没有就补、有就不动。
    prompt = _ensure_quality_tags(prompt)
    prompt_escaped = prompt.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '')
    workflow_str = workflow_str.replace("__MULTI_PROMPTS__", prompt_escaped)
    # 连引号一起换掉：ComfyUI 的 KSampler.seed 是 INT 字段，只替内容、留着引号
    # 就变成字符串 "123456"，提交时类型校验不过。老写法是给自定义节点用的
    # （它对 seed 类型不敏感），换成标准 KSampler 后必须落成真数字。
    workflow_str = workflow_str.replace('"__SEED__"', str(seed))
    workflow_str = workflow_str.replace("__SEED__", str(seed))  # 兜底：裸占位符
    if is_i2i:
        # 垫图专用占位符：源图文件名（按 JSON 字符串转义填，避免文件名里的
        # 引号把 JSON 打破）与重绘强度。这两个只在 workflow_i2i.json 里出现。
        workflow_str = workflow_str.replace('"__SOURCE_IMAGE__"',
                                            json.dumps(uploaded))
        workflow_str = workflow_str.replace('"__DENOISE__"', denoise_txt)

    workflow = json.loads(workflow_str)

    # 用户点名换 lora 才走这段；不传 lora 时一行替换逻辑都不执行，
    # 工作流原样提交，跟从前完全一样。
    if lora:
        err = _apply_loras(workflow, lora)
        if err:
            return err

    # 入队前先确认 ComfyUI 真的在。队列在 agent 侧，enqueue 从来不碰
    # ComfyUI，所以它挂了也照样「成功」，模型就会拿到一句「已经排上队了」
    # 去跟对方承诺，几十秒后 worker 才撞上连接失败——群里先看到承诺、再看
    # 到「图没画出来」，前后打架。探不到就当场拒掉，让模型老老实实说画不了。
    if not image_jobs.comfy_alive():
        return ("错误：ComfyUI 现在没在线（" + COMFYUI_URL + " 连不上），"
                "这张画不了。直接告诉对方现在画不了、让他稍后再试，"
                "不要说图已经在画了或者马上就好。")

    # 排进**全局串行队列**：同一时刻 ComfyUI 里最多只有一张图在跑，其余老老
    # 实实排队（见 image_jobs）。从前是这里直接 _queue_prompt 提交、排队发生
    # 在 ComfyUI 内部——agent 侧看不见也管不着，多个会话并发时 N×2 张一起灌
    # 进去，显存瞬间见底。会话身份在这一刻快照下来：worker 线程读不到 qq_api
    # 的线程本地上下文。
    from app import qq_api
    target, target_id = qq_api.current_context()
    # 同一件事还没出图又被提交一遍：不再排第二张。模型这一轮要么是没看到
    # 上一轮的回执（上下文被压缩 / 守卫误判成空头承诺），要么是把「再跑一张」
    # 当成了默认动作——两种都不该真的多出一张图。只在**在途**时拦（见
    # image_jobs.find_pending_duplicate）。
    intent = _intent_key(prompt, skill, lora, seed if seed_pinned else None)
    if image_jobs.find_pending_duplicate(target, target_id, intent) is not None:
        log.info("拦下重复生图：%s %s 已有一张同参数的图在途，不再排第二张",
                 target, target_id)
        return _DUPLICATE_NOTE
    # prompt 一路带到队列里，只为出图后记账本（编号 → 提示词）；出图用的是
    # 上面填好的 workflow。seed 同样一路带到底：发图那行 caption 要贴它、
    # 账本要存它（见 image_jobs._caption / image_log.save）。
    job, reason = image_jobs.enqueue(target, target_id, workflow, skill,
                                     prompt=prompt, intent=intent, seed=seed)
    if reason is not None:
        # 拒收时工作流还在手上，ComfyUI 一点算力都没浪费，也不会留下「画了
        # 却没人发」的孤儿图。
        return reason
    # 接单成功才扣私聊额度（拒收一张不扣）。失败由 worker 的 _finish 退回来。
    quota_tail = _charge_quota(job, target, target_id)

    if target is not None:
        # 提交完立刻返回，图由 worker 画好后自己发回原群。留在这儿同步等会把
        # 适配层的并发槽（默认 2 个）占住几分钟——文本回复和别的群都得陪着等
        # 显卡。
        ahead = image_jobs.ahead_of(job)
        # ★ 系统直接播报「已提交 / 前面还有 N 张」——不经模型的嘴。
        # 模型转述会撒谎（把排在第 5 位说成「已经在画了」），所以提交状态
        # 由代码给事实（见本文件 _send_submit_notice 上方那段注释）。
        _send_submit_notice(target, target_id, ahead, tag=job.tag)
        # 返回给模型的 tool_result：**明确告诉它状态已由系统发出**，让它别再
        # 复读排队/进度。它只需把真正想说的话（画的是什么、垫的是哪张）说完。
        note = ("垫的是%s。" % source_note) if source_note else ""
        return ("[已提交] 系统**已经把提交状态直接发给对方了**（含排队位次），"
                "你**不要再提**「排队 / 前面有几张 / 已经在画 / 马上好 / 稍等」"
                "这类进度话，也不要输出图片地址。" + note
                + "直接把你要说的正文说完就收尾，图会自己发到会话里。"
                + quota_tail)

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
    images = image_jobs.output_images(history_entry)

    if not images:
        return "错误: 生成完成但未找到输出图片"

    # 用相对路径（不带 host）：任何端(手机/平板/PC)访问时都用当前站点 origin 加载
    urls = ["/api/image/" + img for img in images]

    return ("生成成功！seed: " + str(seed)
            + ("（垫图：%s）" % source_note if source_note else "")
            + "\n图片地址:\n" + "\n".join(urls))


def _nai_strength(denoise):
    """denoise 参数 → NAI 的 strength（重绘噪声）。不传/写错用默认 0.7，
    越界钳回 [0.1, 0.9]——垫图不会「完全不变」也不会「完全看不出原图」。"""
    try:
        s = float(denoise)
    except (TypeError, ValueError):
        return nai_mod.NAI_I2I_STRENGTH
    return min(0.9, max(0.1, s))


def _enqueue_nai(prompt, target, target_id, nai_i2i=None, intent=None):
    """把一张 NAI 图排进全局串行队列（复用现有队列，见 image_jobs）。

    NAI 是云端调用，也占「这一轮」的并发，跟 ComfyUI 的图混在同一条队列里
    排队不会更慢，还能让对方看到「前面还有几张」。enqueue 的 workflow 字段
    在这里塞的是 prompt 字符串——cloud 分支靠 skill 判断怎么用它；
    nai_i2i 非 None 时是图生图（快照好的源图 base64 + 强度）。
    """
    # 不传 prompt：NAI 走 _process_nai，图的 caption 不带编号、也不进账本
    # （用户选的「只做 anime」）。这里传了也是死数据。
    job, reason = image_jobs.enqueue(target, target_id, prompt, skill="nai",
                                     nai_i2i=nai_i2i, intent=intent)
    if reason is not None:
        # 拒收时什么算力都没花，也没有孤儿图。
        return reason
    # NAI 也占私聊额度（用户 2026-09-30 选的「一起算」）：额度是「私聊每天
    # 最多几张图」这个承诺，跟图是从本机还是云端出来的无关。
    quota_tail = _charge_quota(job, target, target_id)
    ahead = image_jobs.ahead_of(job)
    # 同样由系统直接播报（NAI 图不带编号，所以 tag 不传）。理由见本文件
    # _send_submit_notice 上方那段注释。
    _send_submit_notice(target, target_id, ahead, tag=None)
    note = ("垫的是%s。" % nai_i2i["note"]) if nai_i2i else ""
    return ("[已提交] 系统**已经把提交状态直接发给对方了**（含排队位次），"
            "你**不要再提**「排队 / 前面有几张 / 已经在画 / 马上好 / 稍等」"
            "这类进度话，也不要输出图片地址。" + note
            + "直接把你要说的正文说完就收尾，图会自己发到会话里。"
            + quota_tail)


tool = {
    "name": "generate_image",
    "description": "调用 ComfyUI 生成图片。**说要画图就必须真的调它**——"
                  "只在回复里写「画着呢 / 在画了」而没有工具块，等于没画。"
                  "【渠道】共 23 个 = 16 个动漫档（4 画风：clear 默认最平光 / soft 柔光 / "
                  "gloss 冷调油光 / curvy 丰腴强光影，× 4 尺寸档：anima_ 小 / "
                  "hd_fast_ 中大 / hd_2_ 大 / hd_3_ 大（1536×2304）/ "
                  "hd_4_ 最大（4608×6912，要 3~4 分钟），"
                  "名字就是两维拼起来"
                  "（如 hd_fast_curvy））+ **vivid**（SDXL 浓彩描线：高饱和强对比、"
                  "线条感重，固定 768×1024）+ **miao**（SDXL 皮肤质感：滑嫩通透，"
                  "3072×4608，**要 4~5 分钟**，慢但最细）+ **anima_lines**"
                  "（anima 线条：两段换底模 + 6 个画风 LoRA，线条清楚细节密，"
                  "2464×3680，**要 3~4 分钟**）。"
                  "**vivid / miao / anima_lines 都不支持垫图**。"
                  "**别编别的渠道名**。不传 skill = anima_clear。"
                  "用户只说「大图 / 高清」→ hd_fast_clear；**只在用户点名画风 / 尺寸，"
                  "或明确要「更柔 / 更亮 / 更丰满 / 更大 / 更浓更鲜艳 / 皮肤质感好」"
                  "时才换渠道**，平时一律不传。"
                  "「超大图 / 4K / 能放大看清细节 / 要打印」→ hd_4_ 档"
                  "（末端 3× 超分，4608×6912，比 miao 还大，要 3~4 分钟）。"
                  "「线条清楚 / 线条感 / 画风细腻 / 细节多 / 要线稿那种锐利感」→ anima_lines。"
                  "【prompt 写法】**先用 search_tags 把中文画面词查成库内真实标签再拼**，"
                  "别凭印象编。逗号分隔的标签式英文短句，只写一段（**不要用 --- 分隔**，"
                  "要多个变体就分多次调用）。**必须写完整角色描述**（发型/发色/瞳色/体型/服装/年龄）"
                  "——没有任何渠道自带角色。"
                  "**多人必须写人数标签**（`2girls` / `1girl, 1boy`），并给每个角色**单独写一组特征**"
                  "（如 `long silver hair and blue eyes, short black hair and green eyes`）——"
                  "混成一个平铺列表，两人的特征会串成一样。**4 人以上会糊脸**，先提醒对方要不要拆几张。"
                  "**按官方 6 段顺序排**：质量/安全级 → 人数 → 角色 → 系列 → 画师 → 一般标签，"
                  "段间顺序不能乱、段内随意。**质量词要自己写**（`masterpiece, best quality` 打头），"
                  "`anima_*` 工作流只内置了画师标签、没内置质量词；**画师标签不要写**"
                  "（`anima_*` 已内置 `@kibro`，vivid / miao / anima_lines 各自钉死，"
                  "再写就是两个画师，画风会飘）。"
                  "**负向词不用写也不用回**：渠道里钉死了，本工具也没有这个参数。"
                  "【引用图片：默认只看，不改】对方引用一张图，**默认只是让你看得见它**："
                  "照它反推提示词、用默认渠道画一张新的（「看特征 / 复刻 / 参考这个风格 / 照着画一张」"
                  "都走这条），或者对方只是让你看图 / 点评时直接回话。"
                  "**只有明确要「改这张图 / 垫这张图 / 把X换成Y」时才传 source_image**"
                  "——光是引用了图不算。"
                  "【图生图：只有「重绘」这一种】`source_image=1` = 垫对方本轮**引用**的"
                  "那张图（没引用就垫不了，让他引用一条带图的消息再 @ 你一次）。"
                  "机制是「照这张重画一张」——构图大致还在，但整张画面都会重画，"
                  "**做不到只改一处、其余原样保住**。所以 prompt 照旧写**完整的英文标签串**"
                  "（把要改的地方直接写进新描述里），**不要**写成一句改动指令。"
                  "对方若要求「只把 X 换成 Y、别的都不动」，如实告诉他做不到这么精细，"
                  "只能照这张的构图重画一张。"
                  "**`hd_3_<画风>` / `hd_4_<画风>` 不支持垫图**。**分不清就问一句「是要改这张，还是想要一张新的」**。"
                  "取不到源图会当场报错——**绝不退回文生图凭空画一张**。",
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
            "prompt": {"type": "string", "description": "逗号分隔的标签式英文短句，只写一段（不要用 --- 分隔），标签先用 search_tags 查过。按官方 6 段顺序：质量词（masterpiece, best quality）→ 人数 → 角色 → 系列 → 一般标签；不要写画师标签（渠道已内置），不要写负向。必须含人数标签（1girl / 2girls / 1girl, 1boy）和完整角色描述（发型/发色/瞳色/体型/服装/年龄）；多人时每个角色单独一组特征。改图时只写一句改动指令，不要把整张图重新描述一遍"},
            "skill": {"type": "string", "description": "渠道名。不传 = anima_clear。23 个可选 = 16 个动漫档（4 画风 clear 默认最平光 / soft 柔光 / gloss 冷调油光，也叫 anime2 / curvy 丰腴强光影 × 4 尺寸 anima_ 默认小档 / hd_fast_ 中大 / hd_2_ 大 / hd_3_ 大 1536×2304 / hd_4_ 最大 4608×6912（末端 3× 超分，要 3~4 分钟），如 hd_fast_curvy）+ vivid（SDXL 浓彩描线，高饱和强对比，768×1024）+ miao（SDXL 皮肤质感，滑嫩，3072×4608，要 4~5 分钟）+ anima_lines（anima 线条，两段换底模 + 6 个 LoRA，线条清楚细节密，2464×3680，要 3~4 分钟）+ rs35（MOSS RealSkin 半写实画风，640×960，自然语言英文提示词，不支持垫图，单张较慢）。vivid / miao / anima_lines / rs35 都不支持垫图，hd_3_/hd_4_ 也不支持。只在用户点名画风或尺寸时才传"},
            "lora": {"type": "string", "description": "可选。「文件名:强度」逗号分隔。仅在用户点名要换 lora 时传"},
            "source_image": {"type": "string", "description": "垫图：填 1 = 垫对方本轮引用的那张图。只在明确要改图/垫图时才传；只是引用了图或看图点评都不传。图生图只有「重绘」一种机制：prompt 写完整标签串（把要改的地方写进新描述），做不到只改一处其余不动。hd_3_ 档不支持垫图"},
            "seed": {"type": "integer", "description": "生图种子。只在对方点名要用某个种子重画时才传，平时不传（不传=随机）。同一张图需提示词+渠道+种子都一样"}
        },
        "required": ["prompt"]
    }
}
