# -*- coding: utf-8 -*-
"""抽卡池四档尺度判定规则（单一出处，后端抽卡与离线打包共用）。

档位：0 安全 / 1 轻度 / 2 重度 / 3 放开。
优先级 3 > 2 > 1 > 0；命中高档即归高档。

- 服饰：按套装整体尺度，英文 tag 为主、中文标题为辅。
- 动作 / 表情：旧三档 level 映射四档，旧 2（全开）按 explicit 行为词拆成 3 放开 / 2 重度。

只做规则判定，不写盘。词表刻意用词边界 + 排除短语，避免子串误伤
（bracelet 命中 bra、tutu 命中 slip、背带裤命中 suspender、泰迪熊命中 teddy 等）。
"""
import re

# ── 动作 / 表情：explicit 行为词（命中即「放开 3」）──────────────────────
EXPLICIT_RE = re.compile(
    r"masturbation|fingering|\bpussy\b|\bpenis\b|\bvagina\b|\bsex\b|intercourse|"
    r"vaginal|\banal\b|fellatio|\boral\b|blowjob|handjob|cunnilingus|after sex|"
    r"after vaginal|after anal|after fellatio|ejaculation|\bcum\b|creampie|orgasm|"
    r"gangbang|penetration|nipples?|topless|\bnude\b|\bnaked\b|sexual|doggystyle|"
    r"cowgirl|mating press|bondage|restrained|tentacle|incest|twincest|\brape\b|\bntr\b|"
    r"dildo|vibrator|anus|ass insertion|licking pussy|sucking breast|breast sucking|"
    r"facial|areola|sadism|masochism|drooling on another|pussy juice|spread pussy|"
    r"presenting pussy|object insertion|object in|crotch rub",
    re.I)

# ── 服饰：放开 3（明确全裸 / 露点）─────────────────────────────────────
# 注意：Danbooru 的 naked_ 前缀多为「裸穿外衣 / 裸色配件」，不等于全裸，
# 已在 NEGATE_PHRASES 里按短语抹除，不在此泛化匹配 naked。
# 全裸状态白名单只列具体短语（人体彩绘/裹床单/裸体装/近乎全裸围裙），
# 不泛化 naked，避免把裸穿外衣误升级。
OUTFIT_R3 = re.compile(
    r"\bnude\b|\btopless\b|\bareolae?\b|\bnipples?\b|crotchless|assless|pubic|"
    r"\bpussy\b|\bpenis\b|fully nude|\bbottomless\b|"
    r"naked paint|naked sheet|naked costume|nearly naked apron",
    re.I)

# ── 服饰：重度 2（内衣 / 吊带袜 / 暴露挑逗装）───────────────────────────
OUTFIT_R2 = re.compile(
    r"\blingerie\b|\bbra\b|brassiere|pantie|underwear|g-string|\bthong\b|\bgarter\b|"
    r"suspender stockings|suspender belt|\bbabydoll\b|\bchemise\b|nightgown|negligee|"
    r"\bteddy\b|\bcorset\b|bodystocking|fishnets|\bleotard\b|see-through|see through|"
    r"\bsheer\b|transparent|semi-transparent|open shirt|open kimono|open robe|open vest|"
    r"open dress|cleavage|underboob|sideboob|wet (clothes|shirt|dress|leotard|bodysuit)|"
    r"micro bikini|thong bikini|highleg|side tie bikini|breastless|pelvic curtain|"
    r"latex (suit|leotard|bodysuit)|naked apron|nude apron|only apron|translucent|"
    r"undone bikini|open swimsuit|sideless|slingshot|string bikini|chain bikini|metal bikini",
    re.I)

# ── 服饰：轻度 1（泳装 / 略性感日常）────────────────────────────────────
OUTFIT_R1 = re.compile(
    r"\bbikini\b|\bswimsuit\b|school swimsuit|one-piece swimsuit|swim trunks|\bspeedo\b|"
    r"rash guard|off-shoulder|off shoulder|\bhalter\b|crop top|tube top|camisole|"
    r"tank top|sundress|sports bra|yoga pants|tight dress|side slit|low neckline|"
    r"swimsuit cover|athletic leotard|athletic_leotard|open pajamas",
    re.I)

# ── 排除短语：判档前先从文本抹除，避免子串 / 前缀误伤 ──────────────────
# naked_<外衣/配件>：裸穿或裸色，不按裸体升级；sports bra 不是普通文胸；
# tail garter 是尾巴配件不是吊袜；背带裤 / 日常袍服 / 普通围裙同理。
NEGATE_PHRASES = [
    # 裸穿外衣 / 裸色配件（非全裸）
    "naked shirt", "naked kimono", "naked boots", "naked legs", "naked sweater",
    "naked robe", "naked camisole", "naked hoodie", "naked jacket", "naked cardigan",
    "naked vest", "naked dress", "naked jumpsuit", "naked overalls", "naked poncho",
    "naked coat", "naked cape", "naked shawl", "naked capelet", "naked shoes",
    "naked ascot", "naked belt", "naked veil", "naked hat", "naked pants",
    "naked skirt", "naked lab coat",
    # 子串 / 词根误伤
    "teddy bear", "suspender pants", "suspender skirt", "tail garter",
    "double breasted", "breastplate", "sports bra", "bralette",
    "athletic leotard", "athletic_leotard", "sports leotard", "heattech leotard",
    # 日常袍服 / 普通围裙
    "taoist robe", "tibetan clothes", "mongolian clothes", "mongolian robe",
    "country lolita", "waist apron", "pinafore",
]

# 中文标题辅助词（英文判不定时兜底）。注意「裸体围裙/裸体衬衫」是裸穿语境，
# 不按全裸计；放开只认全裸/露点/一丝不挂。
ZH_R3 = re.compile(r"全裸|露点|一丝不挂")
ZH_R2 = re.compile(r"内衣|胸罩|文胸|内裤|丁字|吊带袜|吊袜|睡裙|衬裙|束腰|兔女郎|透视|透明装|敞开|乳沟|露胸|网袜|连身袜|裸体围裙")
ZH_R1 = re.compile(r"比基尼|泳装|泳衣|露肩|挂脖|短上衣|吊带衫|瑜伽服|紧身裙|开叉裙")


def _norm(tags):
    return " ".join(str(t).strip().replace("_", " ") for t in tags if t).lower()


def _strip_negations(text):
    for p in NEGATE_PHRASES:
        text = text.replace(p, " ")
    return text


def classify_outfit(title, en_tags):
    """服饰套装整体尺度 → 0/1/2/3。"""
    text = _strip_negations(_norm(en_tags))
    zh = str(title or "")
    if OUTFIT_R3.search(text) or ZH_R3.search(zh):
        return 3
    if OUTFIT_R2.search(text) or ZH_R2.search(zh):
        return 2
    if OUTFIT_R1.search(text) or ZH_R1.search(zh):
        return 1
    return 0


def map_pose_level(old_lvl, en_tags):
    """动作：旧 level → 四档。旧 2 按 explicit 词拆 3 / 2。"""
    old_lvl = int(old_lvl)
    if old_lvl <= 0:
        return 0
    if old_lvl == 1:
        return 1
    return 3 if EXPLICIT_RE.search(_norm(en_tags)) else 2


def map_expr_level(old_lvl, en_tags):
    """表情：旧 level → 四档。旧 2 按 explicit 词拆 3 / 2。"""
    old_lvl = int(old_lvl)
    if old_lvl <= 0:
        return 0
    if old_lvl == 1:
        return 1
    return 3 if EXPLICIT_RE.search(_norm(en_tags)) else 2
