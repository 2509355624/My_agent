"""anima-tags 标签库检索工具（32.8 万条 Danbooru 标签，含中文对照）。

背景（2026-10-06）：小小怪的提示词工作交给 skills/anima-tags（32.8 万条标签库，
12.5 MB）。SKILL.md 里写的是「用 grep 查 tags.tsv」——那是给有 shell 的 agent
写的；QQ 侧的小小怪没有 shell 工具，既不能整读 12.5 MB（数百万 token），也没有
grep 可调。于是把「查库」这件事做成一个**按需调用、只回若干条**的工具。

设计取舍：
  - **不做内存索引**：全文件顺序扫描实测 0.09~0.21 秒，完全够用；32.8 万条的
    dict 索引要 ~100 MB 常驻内存，而这个工具一天可能只被调几次，不值当。
  - **只返回命中行本身**，不做排序、不附热度——对齐 SKILL.md 的铁律 8
    「所有词条同级」，选择权完全在用户。
  - 类别码原样带出（0/1/3/4/5），模型才知道 `silver_wolf_(honkai:_star_rail)`
    是角色而不是普通词。
"""

import os

from app.config import SKILLS_DIR

# 标签库位置：skills/anima-tags/data/tags.tsv。用 config 的 SKILLS_DIR 而不是
# 从 __file__ 反推——本文件在 app/tools/normal/ 下，反推要退三层且和
# agens/ 目录结构耦合；SKILLS_DIR 是全局唯一真相。
TSV_PATH = os.path.join(SKILLS_DIR, "anima-tags", "data", "tags.tsv")

# 类别码 → 中文名。booru 通用约定，原样透出，不做筛选。
CATEGORY_NAMES = {
    "0": "general",
    "1": "artist",
    "3": "copyright",
    "4": "character",
    "5": "meta",
}

# 单次返回上限。命中过多时告诉模型「还有更多」，让它自己加限定词，
# 而不是自动按热度挑（SKILL.md 铁律 8 禁止排序/推荐）。
_MAX_LIMIT = 50
_DEFAULT_LIMIT = 20


def _iter_rows():
    """逐行产出 (标签名, 中文名, 类别码)。坏行直接跳过。"""
    with open(TSV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 3:
                yield parts[0], parts[1], parts[2]


def _norm(s):
    """标签名归一：下划线 / 连字符 / 连续空白一律当单个空格，大小写不敏感。

    库里的标签是 booru 写法（`silver-haired_girl`），而 prompt 里写的是
    空格（`silver hair`）。模型自然按 prompt 的写法去查——2026-10-25 实测：
    「silver hair」「blue eyes」「white dress」**全部零命中**，可它们明明就在
    库里，只是分隔符不同。不归一的话模型查十几次有一半是白查。
    """
    return " ".join(s.replace("_", " ").replace("-", " ").lower().split())


def _match(query, mode):
    """按模式过滤，返回 (精确命中, 模糊命中)。

    - mode=cn   只匹配中文列
    - mode=en   只匹配标签名列
    - mode=auto 两列都试（先精确后模糊）
    """
    q = (query or "").strip()
    ql = _norm(q)
    exact, fuzzy = [], []
    if not q:
        return exact, fuzzy

    for name, cn, cat in _iter_rows():
        hit_exact = False
        hit_fuzzy = False
        if mode in ("auto", "cn"):
            if cn == q:
                hit_exact = True
            elif q in cn:
                hit_fuzzy = True
        if not hit_exact and mode in ("auto", "en"):
            name_n = _norm(name)
            if name_n == ql:
                hit_exact = True
            elif ql and ql in name_n:
                hit_fuzzy = True
        if hit_exact:
            exact.append((name, cn, cat))
        elif hit_fuzzy:
            fuzzy.append((name, cn, cat))
    return exact, fuzzy


def search_tags(query, mode="auto", limit=_DEFAULT_LIMIT):
    """在 anima 标签库里查标签。返回一段给模型看的文本。

    query: 中文词（如「长发」）、英文标签片段（如「school.uniform」）、
           或完整标签名（如「silver_wolf_(honkai:_star_rail)」）
    mode:  auto=中英都查（默认）/ cn=只查中文 / en=只查标签名
    limit: 返回上限（默认 20，最多 50）
    """
    if not os.path.exists(TSV_PATH):
        return ("[标签库不可用] 找不到 " + TSV_PATH +
                "。请确认 skills/anima-tags/data/tags.tsv 存在。")

    q = (query or "").strip()
    if not q:
        return "错误: query 不能为空。给一个中文词或英文标签片段。"

    mode = (mode or "auto").strip().lower()
    if mode not in ("auto", "cn", "en"):
        mode = "auto"
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = _DEFAULT_LIMIT
    limit = max(1, min(limit, _MAX_LIMIT))

    exact, fuzzy = _match(q, mode)

    # 精确命中优先：库里存在同名标签时，模糊结果只是噪音（对齐 SKILL.md
    # 「精确零命中 ≠ 不存在，但反过来说精确命中就是结论」的检索习惯）。
    picked = exact if exact else fuzzy

    if not picked:
        return ("[标签库] 「%s」没有命中。\n"
                "可换成更短的中文词、或英文片段再查一次"
                "（例如「银发」查不到时，试「白」或 silver）。" % q)

    shown = picked[:limit]
    lines = ["[标签库 · %s] 命中 %d 条%s："
             % (q, len(picked),
                "（精确）" if exact else "（模糊）")]
    for name, cn, cat in shown:
        lines.append("  %s | %s | %s" % (name, cn, CATEGORY_NAMES.get(cat, cat)))
    if len(picked) > limit:
        lines.append("…还有 %d 条未显示。加限定词（更长的中文/英文片段）可缩小范围。"
                     % (len(picked) - limit))
    lines.append("提示：类别 character/copyright 是角色与作品，artist 是画师，"
                 "general 是画面要素。这些标签可直接写进 prompt。")
    return "\n".join(lines)


tool = {
    "name": "search_tags",
    "description": "在 anima 标签库（32.8 万条，含中文对照）里查标签，"
                   "用于把中文画面描述转成准确的英文 prompt 标签。",
    "function": search_tags,
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "中文词（如「长发」）或英文标签片段（如 long hair）",
            },
            "mode": {
                "type": "string",
                "description": "auto=中英都查（默认）/ cn=只查中文 / en=只查标签名",
            },
            "limit": {
                "type": "integer",
                "description": "返回上限，默认 20，最多 50",
            },
        },
        "required": ["query"],
    },
}
