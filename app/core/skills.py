"""
Skill 管理
加载、列出 Skills

兼容两种 skill 目录结构：
1. 本地生图 skill：
   skills/<name>/
       skill.md          # 小写规则
       workflow.json     # 生图工作流

2. 标准/脚手架 skill（GitHub 下载风格）：
   skills/<name>/              # 可能多一层同名嵌套
       SKILL.md                # 大写主规范
       VERSION
       references/*.md         # 拆招手册/参考
       assets/
"""

import logging
import os
import json
from app.config import SKILLS_DIR, state_path

log = logging.getLogger("skills")

# 末尾像素放大（`ImageUpscaleWithModel`）的全局旁路开关（2026-11-29）。
#
# 为什么要有它：krea2 的 2x / qwen-hd 的 4x / silver-hd 的 4x 都是同一个节点，
# 只是挂的模型不同。12GB 卡上这一步排在采样结束、模型刚卸载之后——整卡只剩
# 1GB 出头时要一次性开 4~6GB 的卷积中间张量，直接把驱动拖成 0x116
# （2026-11-29 08:25 那次蓝屏就停在这一步）。而这个放大只重采样、不造新细节
# （`krea2-anime2real/skill.md` 自己写着），所以按用户拍板「全部取消」。
#
# 开关落在 state/ 的一个小 JSON 上，`load_workflow` 每次读——改文件即时生效，
# 不用重启；删掉文件 = 回到默认（旁路）。
UPSCALE_POLICY_FILE = state_path("image_upscale_policy.json")


def _upscale_policy():
    """读开关文件；读不到返回空 dict（等于默认旁路）。"""
    try:
        with open(UPSCALE_POLICY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _skill_name_of(path):
    """从 `skills/<name>/workflow.json` 取出 `<name>`；取不到返回空串。"""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == "skills":
            return parts[i + 1] if i + 1 < len(parts) else ""
    return ""


def _keep_upscale(data, name):
    """`keep_upscale` 里点名保留这条渠道吗。

    2026-12-14 用户拍板：旁路仍全局开着（12GB 卡扛不住全站一起放大），但
    **krea2 族单独放行**——它末尾是 4x 写实超分 + 0.5 降采样，单张只多 7s，
    而原来那个 2.3 MB 动漫超分把写实发丝描成锯齿。所以开关拆成两层：
    `bypass` 管全站、`keep_upscale` 是白名单。

    白名单条目：目录名（全等），或以 `-` / `*` 结尾（前缀匹配，`krea2-` 覆盖
    整族 8 条）。
    """
    for k in (data.get("keep_upscale") or []):
        k = str(k or "").strip()
        if not k:
            continue
        if name == k:
            return True
        if k[-1] in "-*" and name.startswith(k[:-1]):
            return True
    return False


def upscale_bypass_enabled(path=None):
    """末尾像素放大是否旁路。默认 True（1 = 取消放大）。

    `path` 传进来时先过白名单：命中 `keep_upscale` 的渠道**照常放大**。
    """
    data = _upscale_policy()
    if not bool(data.get("bypass", True)):
        return False
    name = _skill_name_of(path) if path else ""
    if name and _keep_upscale(data, name):
        return False
    return True


def set_upscale_bypass(enabled):
    """写开关文件；返回是否写入成功。

    **读-改-写**：`keep_upscale` 白名单不能被这个开关顺手抹掉。
    """
    try:
        os.makedirs(os.path.dirname(UPSCALE_POLICY_FILE), exist_ok=True)
        data = _upscale_policy()
        data["bypass"] = bool(enabled)
        with open(UPSCALE_POLICY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except OSError as e:
        log.warning("写超分开关失败 %s: %s", UPSCALE_POLICY_FILE, e)
        return False


_UPSCALE_NODE = "ImageUpscaleWithModel"
_UPSCALE_LOADER = "UpscaleModelLoader"


def _drop_orphan_upscale_loaders(wf):
    """删掉已经没人引用的 `UpscaleModelLoader`（放大节点摘掉后才可能成为孤儿）。"""
    for lid in [k for k, v in wf.items()
                if isinstance(v, dict) and v.get("class_type") == _UPSCALE_LOADER]:
        used = any(
            isinstance(val, list) and len(val) == 2 and val[0] == lid
            for node in wf.values()
            if isinstance(node, dict)
            for val in (node.get("inputs") or {}).values()
        )
        if not used:
            wf.pop(lid, None)


def bypass_image_upscale(wf):
    """把末尾的像素放大整个摘掉，让解码结果直通下游。

    全站 100 多个渠道共用同一种节点（`ImageUpscaleWithModel`），所以按
    `class_type` 摘一次就全覆盖，不用改磁盘上任何一份 workflow.json。

    做法：记下放大节点的上游 `inputs["image"]`（一般是 `VAEDecode` 的
    `[id, 0]`），把全工作流里指向放大节点的引用改指上游，删节点；
    `UpscaleModelLoader` 变成孤儿时一并删。支持链式（放大→放大）循环到没有。

    结构不认识（上游不是 `[id, idx]`）时**跳过这一条**：宁可这张多跑一步，
    也不要交出一张接线错的工作流。
    """
    if not isinstance(wf, dict):
        return wf
    # 2026-11-29：`skills/silver-hd/` 的放大链是
    # `ImageUpscaleWithModel(4x) → ImageScaleBy(0.75, lanczos)`——0.75 那层是为
    # 「4x 缩到 3x」服务的抗锯齿下采样。放大节点一旦摘掉，它会把解码结果再压成
    # 0.75 倍（1229×1843 → 922×1382，比 silver 还小），等于「点名超清反而更糊」。
    # 旁路的语义是「不放大、也不额外缩」，所以这里记下「上游原本是放大节点」的
    # `ImageScaleBy`，摘完统一还原成 1.0。只动这一类、不做全局扫描：别的渠道
    # 若真有意思缩图，也不会被误改（全站 workflow 里只有 silver-hd 那两个文件
    # 带 `scale_by: 0.75`，grep 过）。
    scaled_after_upscale = set()
    while True:
        ups = [k for k, v in wf.items()
               if isinstance(v, dict) and v.get("class_type") == _UPSCALE_NODE]
        if not ups:
            break
        dropped = False
        for uid in ups:
            src = ((wf.get(uid) or {}).get("inputs") or {}).get("image")
            if not (isinstance(src, list) and len(src) == 2
                    and isinstance(src[0], str)):
                continue
            for other_id, other in wf.items():
                if not isinstance(other, dict):
                    continue
                ins = other.get("inputs")
                if not isinstance(ins, dict):
                    continue
                for key, val in list(ins.items()):
                    if isinstance(val, list) and len(val) == 2 and val[0] == uid:
                        ins[key] = [src[0], src[1]]
                        if other.get("class_type") == "ImageScaleBy":
                            scaled_after_upscale.add(other_id)
            wf.pop(uid, None)
            dropped = True
        if not dropped:
            break
    for sid in scaled_after_upscale:
        node = wf.get(sid)
        if not isinstance(node, dict):
            continue
        ins = node.get("inputs")
        if not isinstance(ins, dict):
            continue
        try:
            if float(ins.get("scale_by", 1)) < 1:
                ins["scale_by"] = 1.0
        except (TypeError, ValueError):
            continue
    _drop_orphan_upscale_loaders(wf)
    return wf


def _resolve_skill_dir(skill_name):
    """定位 skill 真实目录，处理**同名**嵌套层。
    例如 skills/foo/foo/SKILL.md 会下探到真正含 SKILL.md / skill.md 的那一层。

    注意：只认「子目录名 == skill 名」这一种嵌套。子目录名不同（如
    skills/foo-main/foo/）**不会**下探，此时返回 base，上层会读到空。
    2026-09-15 迁移后 skills/ 下已无同名嵌套形态，逻辑保留以防再次遇到。
    """
    base = os.path.join(SKILLS_DIR, skill_name)
    if not os.path.isdir(base):
        return None
    # 若内部还有同名子目录，且当前层没有规范文件，则下探
    nested = os.path.join(base, skill_name)
    if os.path.isdir(nested) and not _contains_spec(base):
        return nested
    return base


def _contains_spec(d):
    """该目录是否含 skill 主规范文件（SKILL.md / skill.md）"""
    for fname in ("SKILL.md", "skill.md"):
        if os.path.exists(os.path.join(d, fname)):
            return True
    return False


def _read_md(d):
    """读取目录下的 SKILL.md（大写优先）或 skill.md（小写回退）

    剥掉开头的 UTF-8 BOM：带 BOM 时首行会变成 `\ufeff---`，frontmatter /
    一行简介的「首行是否分隔线」判断会静默失效（Windows 工具另存为很常见）。
    """
    for fname in ("SKILL.md", "skill.md"):
        p = os.path.join(d, fname)
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read().lstrip("\ufeff")
    return ""


def _read_references(d):
    """读取 references/ 目录下所有 .md，拼成可附带的规范内容"""
    ref_dir = os.path.join(d, "references")
    if not os.path.isdir(ref_dir):
        return ""
    parts = []
    for f in sorted(os.listdir(ref_dir)):
        if f.endswith(".md"):
            p = os.path.join(ref_dir, f)
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    parts.append("<!-- 参考: %s -->\n%s" % (f, fh.read()))
            except OSError:
                continue
    return "\n\n".join(parts)


def _parse_frontmatter(text):
    """解析规范顶部的 YAML frontmatter，只取简单的单行 `key: value`。

    够用即可——本项目只用 kind 一个字段，不为此引入 YAML 依赖。
    无 frontmatter 或未闭合时返回空 dict。
    """
    if not text:
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fm = {}
    for line in lines[1:]:
        s = line.strip()
        if s in ("---", "..."):
            break
        if not s or s.startswith("#") or ":" not in s:
            continue
        k, _, v = s.partition(":")
        fm[k.strip().lower()] = v.strip().strip('"').strip("'")
    return fm


def load_workflow(path, apply_policy=True):
    """读一份 ComfyUI API 格式的工作流，失败返回 None。

    `: __SEED__` 是裸占位符、不是合法 JSON，先补引号再解析——工作流里写
    `"seed": __SEED__` 表示每张图换种子，调用侧再把引号连内容一起换成真值。
    一个 skill 可能有多份（`workflow.json` 文生图 / `workflow_i2i.json` 图生图），
    所以这里单独暴露出来给调用方按路径取，不只跟着 load_skill 走。

    `apply_policy`（2026-11-29）：默认 True = 按 `state/image_upscale_policy.json`
    的开关旁路掉末尾像素放大。要看「磁盘上原始骨架」的调用方（骨架断言测试、
    核对脚本）传 False，否则读到的是已经摘掉放大节点的版本。
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().replace(": __SEED__", ': "__SEED__"')
        wf = json.loads(raw)
    except (OSError, json.JSONDecodeError) as e:
        log.warning("工作流解析失败 %s: %s", path, e)
        return None
    if apply_policy and upscale_bypass_enabled(path):
        wf = bypass_image_upscale(wf)
    return wf


def load_skill(skill_name):
    """加载 Skill: 返回
    {name, workflow, skill_md, version, kind, references}
    - skill_md: 主规范（SKILL.md 优先生成大写）
    - version: VERSION 文件内容（若有）
    - kind: 规范 frontmatter 声明的类型（生图/写作）；未声明时为空串
    - references: references/ 目录下所有 md 原文（若有）

    （曾经还有 `character` = `character.txt` 的角色底模，2026-09-30 随
    SD 渠道一起下线——**代码侧**没有任何地方再读它。磁盘上 `character.txt`
    还留着 4 份（image_gen_v1 / image_gen_v1_hires / nsfw_pose_gen /
    writing），是死文件；2026-10-01 已把工作流里的 `__CHARACTER__` 占位符
    全部清掉，当时漏清了会把这个字面量直接喂进提示词。）
    """
    skill_dir = _resolve_skill_dir(skill_name)
    if not skill_dir:
        return None

    # 生图工作流（可选，只有生图 skill 有）
    workflow_path = os.path.join(skill_dir, "workflow.json")
    workflow = load_workflow(workflow_path)
    if os.path.exists(workflow_path) and workflow is None:
        # 文件在却读不出来：整体判失败，别让上层拿到一个没有工作流的 skill
        return None

    skill_md = _read_md(skill_dir)
    references = _read_references(skill_dir)

    # 类型声明（可选）：给「不出图但属于生图链路」的 skill（资料库、参数存档）用
    fm = _parse_frontmatter(skill_md)
    kind = fm.get("kind", "")
    # 展示名（可选）：渠道 id 是 ASCII（目录名），但界面上要给中文名时写这里
    # （2026-10-29 `moss-light` → 「moss光影」）。
    label = fm.get("label", "")
    # 分组（可选，2026-12-17）：QQ 跑图台顶部横滑标签按底模族分。写在渠道自己身上，
    # 新建渠道只加一行 `group: anima` 就自动归位，前端不用再维护一张映射表。
    # 留空 = 由 `image.routes._group_of()` 按 id 前缀兜底，不用给四十多个目录挨个补。
    group = fm.get("group", "")

    

    version = ""
    ver_path = os.path.join(skill_dir, "VERSION")
    if os.path.exists(ver_path):
        with open(ver_path, "r", encoding="utf-8") as f:
            version = f.read().strip()

    return {
        "name": skill_name,
        "path": skill_dir,
        "workflow": workflow,
        "skill_md": skill_md,
        "version": version,
        "kind": kind,
        "label": label,
        "group": group,
        "references": references,
    }


# 2026-10-07：这些渠道的**目录还在原地**（保留文生图骨架 + 图生图骨架），
# 但**不再作为渠道对外**——用户拍板取消 anima 族的快档 / 最小档 / 二档，只留
# 三档 `hd_3_<画风>`。原话：「取消 anima 的快档、普通、二档，只留一个三档，
# 到时候就是你说 anima，就跑三档加上 x2 像素」。
#
# 2026-10-08 又加一条：`krea2`。用户拍板「原来的 krea2 删掉，只留 5 个带风格的
# 新名」（原话：「我想要 krea 挂载这些风格……到时候我们就是 krea2米山舞，krea2日系，
# krea2亚洲真人，krea2动漫真人，krea2真人cos」）。krea2 系按**挂哪个 LoRA** 拆成
# `krea2-yoneyama` / `krea2-rella` / `krea2-asianmix` / `krea2-anime2real` /
# `krea2-coscandid` 五条。**通用 `krea2` 这个名字从此不可点名**。
# 目录同样**原地保留**——`krea2-*` 各条就是照它复制的（只改节点 4 的风格前缀
# 和节点 14 的 LoRA 名），改采样 / 尺寸 / 放大模型时它仍是唯一的参照物。
#
# ⚠️ 为什么是「屏蔽」而不是「挪走」：挪走会连带丢掉那 12 份
# `workflow_i2i.json`（动漫重绘骨架），而用户只要求取消**尺寸档**、
# 没要求砍掉图生图能力。屏蔽只挡「对外可见」这一层：
# `list_skills()` 不吐它们 → 管理页、技能计数、渠道白名单、工具描述、
# `direct_gen._allowed_skills()` 全都看不到，模型也就点不到它们；
# 而 `load_skill()` 走的是纯文件系统路径（`_resolve_skill_dir`），
# **照样能加载**，所以动漫图生图那条路没断。
#
# ⚠️ 屏蔽不等于禁用：`direct_gen._allowed_skills()` 会**现场扫 skills/ 目录**
# 把 `kind: 生图` 的目录都放行，所以光加进这里不够——`direct_gen._FIXED_CHAN_MAP`
# / `_FIXED_CHAN_RE` 和 `agents/*/agent.json` 的 `skills` 白名单也要同步清掉，
# 否则点名 `krea2` 仍会被锁住并跑到（实测过）。
#
# 2026-10-28 再加一条：`moss`（MOSS-Image 的 **4 步**加速档）。用户拍板
# 「moss 4步长删除掉吧，这个渠道已经被 moss 8步长替代了」。
# ⚠️ 它其实早就不再被点名了——2026-10-26 起 `direct_gen._FIXED_CHAN_MAP` 里
# 裸 `moss` / `moss4` / `moss4步` 全落 `moss8`，`skills/moss/` 只剩「测试样本」
# 这一个用途。这次是把它从**对外渠道**里彻底摘掉：跑图台 `channels()`、
# 漫画工作台、管理页、技能计数、AI 能看到的名字，全都不再出现。
# 目录仍原地保留：`tests/test_comic_render_opts.py` / `test_image_jobs.py`
# 拿它当 **4 步 DMD 链（SamplerCustomAdvanced + step_codes）** 的唯一样本，
# 那套「custom 链步数不可改、尺寸可改」的渲染参数逻辑要靠它钉住；
# `load_skill("moss")` 走文件系统路径，照样能读。
#
# 2026-10-28 晚再收一批：`moss8`（8 步）/ `moss50`（50 步）/ `moss_page`（整页
# 50 步）一起下架。用户拍板「改成 25 步长吧…我们 moss 以后就一个 25 步长的渠道
# 即可…8 步长效果很差」——MOSS 只留 `moss-qunyou` 一条（已改 25 步），
# 名字保留是因为漫画台 `/moss`、历史任务的 `spec.json`、`moss_api.LEGACY_SKILLS`
# 全都按这个名字找图，改名要连带改历史数据，没好处。
# 三个目录原地保留：`tools/run_moss_comic_page.py --skill`、`tools/run_moss_pages.py`
# 这些一次性跑图脚本还按老名字取工作流，删了脚本就跑不了；而且它们只是
# 「不同步数的同一份工作流」，留着当对照样本。
ARCHIVED_SKILLS = tuple(
    # 2026-11-06：anima 四个画风档（clear / curvy / gloss / soft）全部从归档里
    # 放出来。用户拍板：「anima」= clear，另外三个（浑圆/光泽/柔光）也是常用档，
    # 之前能跑、后来跑不了，是 2026-10-28 那次一起被摘掉了——现在全部还回来。
    # 放出来的效果：`list_skills()` 会吐它们，QQ 的渠道校验、跑图台、AI 的渠道
    # 清单都能看到，点名就能跑。
    ["hd_fast_" + s for s in ("clear", "curvy", "gloss", "soft")]
    + ["hd_2_" + s for s in ("clear", "curvy", "gloss", "soft")]
    # 2026-11-06：krea2 也放出来——用户点名用它却回落到 silver，那种
    # 「渠道串号」就是这么来的：归档 = list_skills 不吐它 = QQ 的
    # _allowed_skills 里没有 = direct_gen 认不出 = 静默降级成默认档。
    + ["moss", "moss8", "moss50", "moss_page"]
    # 2026-11-18 用户拍板：Qwen 统一到默认 qwen_image_v1（25 步 / 1024×1536 /
    # 真人 LoRA / 2x，i2i denoise 1.0）。qwen-hd / qwen30 / qwen-real 对外下架，
    # 目录留在磁盘上但不再出现在任何技能/渠道清单；旧点名词在 direct_gen 里
    # 映射到默认 qwen。
    + ["qwen-hd", "qwen30", "qwen-real"]
    # 2026-11-29 晚**改口放回** silver-hd（同一早上刚归档）。用户原话「这个渠道
    # 也不算是什么重渠道……把 silver-hd 换回来」——头天群里仍有人点它，点名后被
    # 当未知渠道拒掉。当初归档的理由是「取消末尾放大后只剩 922×1382，名不副实」，
    # 那条已经用 `bypass_image_upscale()` 里新增的「摘放大时顺带把 0.75 下采样
    # 还原成 1.0」解决：旁路开（默认）时它出 1229×1843，与 silver 同尺寸；
    # 把 `state/image_upscale_policy.json` 的 bypass 关掉就回到 3696×5520 的 3x。
    # ⚠️ 别再把它加回这张表：加回来 = `list_skills()` 不吐 = 跑图台 / 管理页 /
    # AI 渠道清单同时消失 = 点名落成「未知渠道」。
)


def list_skills():
    """列出所有**对外可见**的 Skill（保留顶层目录名）

    两类要挡：
    - `_` 开头的目录：那是**归档/暂存**用的（如 `skills/_archive_20260930/`
      放被替换掉的老生图渠道）。它们不是 skill，不该出现在任何技能列表里。
      `_build_skill_list` 本来就会因为「没有 skill.md」而跳过它们，但
      `list_skills()` 是裸目录列举——不挡的话归档目录会漏进管理页和技能计数。
    - `ARCHIVED_SKILLS`：**留在原地但已下架**的渠道（见上面的说明）。
    """
    if not os.path.isdir(SKILLS_DIR):
        return []
    return [d for d in os.listdir(SKILLS_DIR)
            if not d.startswith("_")
            and d not in ARCHIVED_SKILLS
            and os.path.isdir(os.path.join(SKILLS_DIR, d))]


# 生图渠道的调度权重（见 image_jobs 的「重渠道优先度」）。
#
# 权重 = 该渠道在生图队列里值几个「普通名额」。默认 1；越大越靠后、越不该连跑。
#
# ⚠️ **2026-10-04 按用户要求清空**（原为 `{"qwen_image_v1": 5}`）。用户连着跑
# 漫画加字（连环 qwen i2i）时，被"qwen 永远排最后 + 跑完还隔 90 秒"卡得每张
# 要等 2.5~3 分钟，拍板「我现在没有任何的重渠道」，要求 qwen 跟普通渠道一样
# 按入队顺序排队。**清空后所有渠道权重都是 1**，`_order` 退化成纯先进先出，
# 连带 `MAX_HEAVY_IN_QUEUE`（qwen 最多排 3 张的拒收）也自动失效。
#
# 恢复路径与当初为什么要给 5（qwen 连跑第二张 TDR 的实测），见 config.py 的
# `QWEN_COOLDOWN` 注释——**两处必须一起改回来**，只改一处不够。
#
# 放代码里当默认值而不是只放 skill 的 frontmatter：frontmatter 是给「下一个人
# 加渠道」用的开关，而 qwen 这条是实测出来的硬约束，不该因为谁会丢一个文件就
# 失效。frontmatter 里同名字段优先（单个 skill 可以自己声明）。
_SKILL_PRIORITY = {}


def skill_priority(skill_name):
    """这个生图渠道在队列里的权重；普通渠道是 1。

    skill 名取自 `generate_image` 的参数——它在没点名时已经填好了默认渠道，
    所以这里不用管「不传 skill」的情况。没见过的名字（新加的渠道、拼错的、
    写作类 skill）一律按 1 处理：不认识就当普通活，别让它插队。
    """
    if not skill_name:
        return 1
    data = load_skill(skill_name)
    if data:
        raw = _parse_frontmatter(data.get("skill_md") or "").get("priority")
        if raw:
            try:
                n = int(float(raw))
                if n > 0:
                    return n
            except ValueError:
                log.warning("skill %s 的 priority 不是数字：%r，按默认权重处理",
                            skill_name, raw)
    return _SKILL_PRIORITY.get(skill_name, 1)


def skill_summary(skill_md):
    """从规范全文里抽一行简介，供 list_skills 展示。

    踩过的坑：带 YAML frontmatter 的规范首行是 `---`，直接取首行只能得到
    一个 `---`，对模型选 skill 毫无信息量。这里按优先级取：
    首个 markdown 标题 > 首个非空且非分隔线的正文行。
    """
    if not skill_md:
        return ""

    lines = skill_md.splitlines()
    start = 0

    # 跳过 YAML frontmatter（首行 --- 到下一个 --- / ... 为止）
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                start = i + 1
                break
        else:
            start = len(lines)  # 没有闭合的 frontmatter，视为无正文

    body = lines[start:]

    for line in body:
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()

    for line in body:
        s = line.strip()
        if s and set(s) != {"-"}:
            return s

    return ""