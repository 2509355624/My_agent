"""提示词清洗：moss 专属写法清洗 + 全渠道通用的打码词兜底过滤。

## 为什么需要这一步

QQ 侧生图有一套通用写法（`agents/qq/image_guide.md` §六）：质量词 + 人数 tag +
标签串 + 权重语法。46 个渠道里 42 个是 Qwen 系语言编码器、4 个是 SD 系，
这套写法在它们身上都成立。

moss 不在其中：它是 Qwen3.5-9B **语言**编码器（`skills/moss-image-prompt/SKILL.md`
§5「单向因果染色定律」），读的是分块自然语言。对它来说

- `masterpiece, best quality, score_7` 不加分、只挤占前段注意力（而前段正是
  写「谁在做什么」的位置）；
- `(tag:1.2)` 这种权重语法会被当**字面文本**塞进编码器；
- `censored` / `watermark` / `cosplay` 在正向里出现等于主动要求画出来
  （规范 §1 必删 B/C）。

2026-11-04 实测：群友把第三方 bot 的提示词整段抄进 moss，两 girl 同框那张
姿态全错（说好的「一人躺一人站」画成两人都趴着）——属性全挤在一条标签串里，
「the other girl」绑不到具体的人。写法问题归写法（见 image_guide §七），
但垃圾串至少可以确定地删掉。

## 这里的边界

只做**能确定判定**的字符串清洗，不看画面内容、不判断写得好不好——那部分
交给模型。判据只有一张固定词表和一个正则，删不掉的词一律不碰。
"""

import re

# 质量词：booru 系模型靠它们把画质拉起来，moss 的模板前缀与 LoRA 触发词已经
# 接管了这件事，再写一遍只是稀释。`score_N` 是 NAI 体系专有的评分词。
_QUALITY = (
    "masterpiece", "best quality", "high quality", "highest quality",
    "top quality", "ultra quality", "amazing quality", "good quality",
    "normal quality", "absurdres", "highres", "high resolution",
    "very aesthetic", "aesthetic", "newest", "recent",
    "ultra detailed", "extremely detailed", "ultra-detailed",
    "ultra hd", "uhd", "hdr", "8k wallpaper", "4k wallpaper",
    "8k", "4k", "2k",
)

# 规范 §1 必删：打码与退化词、Coser 假人感。它们在正向里会被当成画面要求。
_BANNED = (
    "censored", "mosaic censoring", "bar censor", "uncensored",
    "watermark", "signature", "patreon", "patreon username",
    "cosplay", "cosplayer", "cosplay wig",
)

# 打码 / 审查类词：正向 prompt 里出现这些，模型会真在图上糊一块或加遮挡条。
# 2026-11-27 群友报「大大怪总是打码」——根因是 **非 moss 渠道没有兜底**：
# 系统提示词写了「别写这类词」，但 silver 的出图记录里仍大量出现 `uncensored`。
# 所以这一层对所有渠道生效，出图前统一删，不能只靠模型自觉。
# 只收确定属于「审查/打码」的词；`covered` / `obscured` 也可能是正常画面
# 描述（被云遮住、被头发盖住），不收，判断留给模型。
_CENSOR = (
    "mosaic censoring", "no censorship", "without mosaic", "remove mosaic",
    "no mosaic", "no censoring", "no censor", "remove censor",
    "censor bar", "bar censor",
    "uncensored", "censored", "censoring", "censorship", "censor",
    "mosaics", "mosaic", "pixelation", "pixelated",
    "不要打码", "不许打码", "不要马赛克", "去掉马赛克", "去除马赛克",
    "审查遮挡", "打码", "无码", "马赛克", "遮挡",
)

_WEIGHT_RE = re.compile(r"\(\s*([^()]*?)\s*:\s*\d+(?:\.\d+)?\s*\)")
_SCORE_RE = re.compile(r"\bscore_\d+(?:\.\d+)?\b", re.I)
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


def is_moss(skill):
    """这条渠道是不是 moss 系（`moss-qunyou` / `moss-light` …）。

    只认 `moss` 本身和 `moss-` 前缀：以后再加 `moss-xxx` 变体不用回来补词表，
    而 `mossy` 这种只是开头的别的渠道不会被误伤。
    2026-12-19：MOSS 画风库编号渠道（`rs-XX` / `gf-XX` / `yume-XX`，
    见 `tools/sync_moss_style_channels.py`）也是 moss 骨架，一并算 moss 系。
    """
    s = str(skill or "").strip().lower()
    return s == "moss" or s.startswith(("moss-", "rs-", "gf-", "yume-"))


def _strip_exact(text, words):
    """按整词删 `words`，替换为逗号。中文词走朴素替换（没有词边界）。"""
    out = " " + text + " "
    for w in sorted(words, key=len, reverse=True):
        if re.match(r"^[A-Za-z]", w):
            # 前后都要求不是字母数字，避免 `masterpieces` 被切开
            out = re.sub(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(w),
                         ",", out, flags=re.I)
        else:
            out = out.replace(w, ",")
    return out.strip()


def _strip_words(text):
    """删质量词 + moss 必删词。数字词 `8k` 前后加空格比对，不靠 `\\b`。"""
    return _strip_exact(text, _QUALITY + _BANNED)


def strip_noise(prompt):
    """删质量词 / 权重语法 / 打码词，返回清理后的提示词。

    **按行处理、不合并行**：moss 的分块写法（`<|left_subject|>…<|/left_subject|>`）
    靠换行隔离，一旦把整段拍平，块结构就没了。每行内部再按逗号切、丢掉变空的
    片段、用 `, ` 拼回去——`On the left, a girl sits on the rock.` 这种句子
    切完再拼完全等价，句号留在原处。
    """
    text = str(prompt or "")
    if not text.strip():
        return text
    # 权重语法先展开成裸标签：`(smile:1.2)` → `smile`，别让括号进编码器
    text = _WEIGHT_RE.sub(r"\1", text)
    text = _SCORE_RE.sub(",", text)
    text = _strip_words(text)

    return _join_lines(text)


def _join_lines(text):
    """按行切逗号、丢空段、`, ` 拼回去；分块写法靠换行隔离，不能拍平。"""
    lines = []
    for raw_line in text.splitlines():
        segs = []
        for seg in re.split(r"[,，]", raw_line):
            seg = _MULTI_SPACE.sub(" ", seg).strip()
            if seg.strip(",，. "):
                segs.append(seg)
        line = ", ".join(segs).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def strip_censor(prompt):
    """删打码 / 审查类词，**所有渠道通用**（2026-11-27）。

    和 `clean()` 的分工：`clean` 是 moss 专属写法清洗，`strip_censor` 是
    出图前对每条提示词兜底——模型没守住「别写这类词」时，这里挡住，别让
    `uncensored` 这种词进 ComfyUI 把画面真糊一块。
    """
    text = str(prompt or "")
    if not text.strip():
        return text
    cleaned = _join_lines(_strip_exact(text, _CENSOR))
    # 洗空了退回原文：空提示词等于「随便画一张」，比多一个词更糟
    return cleaned or text


def clean(skill, prompt):
    """moss 渠道才清洗，其余渠道原样返回。

    调用点只有一处（`generate_image` 拼 nai5 前缀之前），所以这里判断渠道，
    不要求调用方每次都记得先问 `is_moss`。
    """
    if not is_moss(skill):
        return prompt
    cleaned = strip_noise(prompt)
    # 洗空了就退回原文：空提示词是「随便画一张」，比重画一次还糟
    return cleaned or prompt
