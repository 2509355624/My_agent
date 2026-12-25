# -*- coding: utf-8 -*-
"""MOSS 画风库 → QQ 跑图台渠道同步（CLI 与网页热更新共用）。

画风库每条画风对应一个固定渠道 `skills/<编号>/`：
    moss-qunyou → gf-01…
    moss-rs     → rs-01…
    moss-yume   → yume-01…

网页保存 / 改名 / 删除画风时直接调用这里的 `hot_sync_style` /
`hot_prune_style`，同步完清掉 direct_gen 的渠道缓存；CLI 仍保留在
`tools/sync_moss_style_channels.py`。
"""

import io
import json
import logging
import os
import shutil
import time

from app.config import SKILLS_DIR
from app.core.skills import load_skill, load_workflow
from app.features.bench import api as runbench_api
from app.features.image import lora_slots
from app.features.mosspad import routes as mp

log = logging.getLogger("mosspad.style_sync")

BASE_PREFIX = {
    "moss-qunyou": "gf",
    "moss-rs": "rs",
    "moss-yume": "yume",
}
GROUP = "moss-style"
# `skills/` 在仓库根下；删除的渠道目录移到这里而不是硬删，方便手工找回。
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))


def map_path():
    return os.path.join(mp.LIB_DIR, "渠道编号.json")


def _load_styles():
    try:
        with io.open(mp.STYLES_JSON, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    st = data.get("styles") if isinstance(data, dict) else None
    return st if isinstance(st, list) else []


def _load_map():
    path = map_path()
    try:
        with io.open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("by_sid", {})
    data.setdefault("next", {})
    return data


def _save_map(data):
    path = map_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _alloc(mapping, base):
    """给一条新画风分一个 <前缀>-NN。编号只增不复用（对照表里记 next）。"""
    pref = BASE_PREFIX[base]
    used = [int(c.split("-")[1]) for c in mapping["by_sid"].values()
            if isinstance(c, str) and c.startswith(pref + "-")
            and c.split("-")[1].isdigit()]
    nxt = max([int(mapping["next"].get(pref) or 1)] + [u + 1 for u in used])
    mapping["next"][pref] = nxt + 1
    return "%s-%02d" % (pref, nxt)


def _preview_alloc(mapping, base):
    """dry-run 用：不动磁盘，只在内存里临时分一个号。"""
    pref = BASE_PREFIX[base]
    used = [int(c.split("-")[1]) for c in mapping["by_sid"].values()
            if isinstance(c, str) and c.startswith(pref + "-")
            and c.split("-")[1].isdigit()]
    nxt = max([int(mapping["next"].get(pref) or 1)] + [u + 1 for u in used])
    mapping["next"][pref] = nxt + 1
    cid = "%s-%02d" % (pref, nxt)
    mapping["by_sid"]["__pending__%d" % nxt] = cid
    return cid


def _combo_slots(base, style):
    """画风的「开着的几条」→ 底模模板的全量槽位 [{slot,name,strength,on}]。"""
    base_slots = lora_slots.read_slots(
        (load_skill(base) or {}).get("workflow") or {})
    if not base_slots:
        raise ValueError("底模 %s 的模板里没有 MOSSLoRAToggle 槽位" % base)
    by_slot = {int(s["slot"]): s for s in base_slots}
    want = {}
    for l in style.get("loras") or []:
        if not isinstance(l, dict) or l.get("on") is False:
            continue
        slot = int(l.get("slot") or 0)
        name = str(l.get("name") or "").strip()
        if slot not in by_slot:
            raise ValueError("槽 %d 不在底模 %s 的模板里" % (slot, base))
        if by_slot[slot]["name"] != name:
            raise ValueError("槽 %d 名字对不上：画风里是 %r，模板里是 %r"
                             % (slot, name, by_slot[slot]["name"]))
        want[slot] = float(l.get("strength", 1.0))
    if not want:
        raise ValueError("画风没有开着的 LoRA")
    return [{"slot": s["slot"], "name": s["name"],
             "strength": want.get(int(s["slot"]), s["strength"]),
             "on": int(s["slot"]) in want} for s in base_slots]


def _skill_md(cid, label, style, slots, combo):
    base = style["base"]
    base_cn = dict(mp.BASES).get(base, base)
    lines = [
        "---",
        "kind: 生图",
        "label: %s" % label,
        "group: %s" % GROUP,
        "---",
        "",
        "# %s · %s" % (label, combo),
        "",
        "MOSS 画风库画风的固定渠道（`tools/sync_moss_style_channels.py` 自动生成，",
        "别手改——要改名/调 LoRA 去 `/moss_styles` 画风库改，改完会自动同步）。",
        "",
        "- 编号：`%s`（画风库 id `%s`）" % (cid, style.get("id") or ""),
        "- 底模：`%s`（%s）" % (base, base_cn),
        "- 画风库当前名：%s" % combo,
        "- 封面：`画风封面/%s`" % (style.get("cover") or ((style.get("id") or "") + ".png")),
        "- LoRA 槽位（槽号 = 模板 `MOSSLoRAToggle` 的槽号）：",
    ]
    for s in slots:
        if not s.get("on"):
            continue
        lines.append("  - %d `%s` @ %g" % (s["slot"], s["name"],
                                            float(s["strength"])))
    return "\n".join(lines) + "\n"


def _write_table(assigned):
    """人看的对照表（编号 / 底模 / 画风库 id / 画风库名）。"""
    path = os.path.join(mp.LIB_DIR, "渠道编号.md")
    base_cn = dict(mp.BASES)
    lines = [
        "# MOSS 画风库 → QQ 跑图台渠道对照表",
        "",
        "由 `tools/sync_moss_style_channels.py` 生成；编号只增不复用，别手排。",
        "QQ 聊天里直接报编号点名（例：`rs-06 画一只猫`）。",
        "",
        "| 编号 | 底模 | 画风库 id | 画风库名（LoRA 组合） |",
        "|---|---|---|---|",
    ]
    for cid, st in sorted(assigned, key=lambda x: (x[0].split("-")[0], int(x[0].split("-")[1]))):
        lines.append("| %s | %s | `%s` | %s |" % (
            cid.upper(), base_cn.get(st.get("base"), st.get("base")),
            st.get("id") or "", (st.get("name") or "").replace("|", "\\|")))
    try:
        with io.open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        log.warning("写渠道对照表失败 %s", path, exc_info=True)


def sync_one(cid, label, style, dry=False):
    """把一条画风落成 skills/<cid>/ + 封面。返回做了什么。"""
    base = style["base"]
    slots = _combo_slots(base, style)
    combo = (style.get("name") or "").strip() or \
        " · ".join("%s %g" % (s["name"].replace(".safetensors", ""),
                              float(s["strength"]))
                   for s in slots if s.get("on"))
    skill_dir = os.path.join(SKILLS_DIR, cid)
    wf_path = os.path.join(skill_dir, "workflow.json")
    md_path = os.path.join(skill_dir, "skill.md")
    base_wf = os.path.join(SKILLS_DIR, base, "workflow.json")
    md = _skill_md(cid, label, style, slots, combo)
    if dry:
        return "新建" if not os.path.isdir(skill_dir) else "更新"
    os.makedirs(skill_dir, exist_ok=True)
    if not os.path.isfile(wf_path):
        shutil.copyfile(base_wf, wf_path)
    # `lora_slots._patch` 是文本级替换、不转义反斜杠：槽 29 的文件名是
    # `moss\gemini-moss-v1.safetensors`（JSON 里写 `\\`），原样塞进去会写成
    # 非法 JSON。这里先转义再交给 save_default（落盘仍是合法的一个反斜杠，
    # 重跑幂等）。
    for_save = [dict(s, name=str(s["name"]).replace("\\", "\\\\"))
                for s in slots]
    ok, msg = lora_slots.save_default(cid, for_save)
    if not ok:
        raise RuntimeError("写 workflow 失败：%s" % msg)
    bak = wf_path + ".bak-lora"
    if os.path.isfile(bak):
        os.remove(bak)
    with io.open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    # 回读自检：解析得开、两个占位符还在、槽位等于画风
    wf = load_workflow(wf_path)
    if not wf:
        raise RuntimeError("workflow 回读解析失败：%s" % wf_path)
    got = {s["slot"]: s for s in lora_slots.read_slots(wf) if s.get("on")}
    want = {s["slot"]: s for s in slots if s.get("on")}
    if set(got) != set(want):
        raise RuntimeError("槽位开关回读对不上：%s" % wf_path)
    # 封面：从画风库的封面原件复制进 runbench_covers（同名覆盖）
    src = os.path.join(mp.COVER_DIR, style.get("cover") or
                       ((style.get("id") or "") + ".png"))
    dst = runbench_api.cover_path(cid)
    if not os.path.isfile(src):
        raise RuntimeError("画风封面不存在：%s" % src)
    if (not os.path.isfile(dst)
            or os.path.getmtime(dst) < os.path.getmtime(src)
            or os.path.getsize(dst) != os.path.getsize(src)):
        ok, err = runbench_api.save_cover(cid, src)
        if not ok:
            raise RuntimeError("封面复制失败：%s" % err)
    runbench_api.ensure_thumb(cid)
    return "ok"


def _trash_channel(cid):
    """渠道目录移进 _trash_channels_<日期>/（不硬删，方便找回）。"""
    src = os.path.join(SKILLS_DIR, cid)
    if not os.path.isdir(src):
        return ""
    tr = os.path.join(REPO_ROOT, "_trash_channels_%s" % time.strftime("%Y%m%d"))
    os.makedirs(tr, exist_ok=True)
    dst = os.path.join(tr, cid)
    if os.path.exists(dst):
        dst = "%s_%d" % (dst, int(time.time() * 1000))
    shutil.move(src, dst)
    return dst


def _delete_runbench_cover(cid):
    try:
        runbench_api.delete_cover(cid)
    except Exception:                                  # noqa: BLE001
        log.warning("删跑图台封面失败 %s", cid, exc_info=True)


def invalidate_caches():
    """清掉 direct_gen 里按目录缓存过的渠道清单（热更新的关键）。"""
    try:
        from app.features.image import direct_gen
        direct_gen._STYLE_CHANNEL_CACHE.clear()
        direct_gen._MOSS_STYLE_CACHE.clear()
    except Exception:                                  # noqa: BLE001
        log.warning("清 direct_gen 渠道缓存失败", exc_info=True)


def _regen_table(mapping):
    assigned = []
    for st in _load_styles():
        cid = mapping["by_sid"].get(str(st.get("id") or ""))
        if cid and isinstance(cid, str):
            assigned.append((cid, st))
    _write_table(assigned)


def hot_sync_style(style):
    """网页侧保存 / 改名后同步这一条画风；返回分配到的渠道编号。"""
    sid = str(style.get("id") or "").strip()
    base = str(style.get("base") or "").strip()
    if not sid or base not in BASE_PREFIX:
        raise ValueError("画风缺 id 或底模不认")
    mapping = _load_map()
    cid = mapping["by_sid"].get(sid)
    if not cid:
        cid = _alloc(mapping, base)
    sync_one(cid, str(cid).upper(), style)
    mapping["by_sid"][sid] = cid
    _save_map(mapping)
    _regen_table(mapping)
    invalidate_caches()
    return cid


def hot_prune_style(sid):
    """画风从画风库删除后，同步移除 QQ 渠道和封面；返回被移走的渠道编号。"""
    sid = str(sid or "").strip()
    mapping = _load_map()
    cid = mapping["by_sid"].pop(sid, None)
    if not cid:
        invalidate_caches()
        return None
    _save_map(mapping)
    _trash_channel(cid)
    _delete_runbench_cover(cid)
    _regen_table(mapping)
    invalidate_caches()
    return cid


def sync_all(dry_run=False, prune=False):
    """CLI 全量同步（保持 2026-12-19 工具脚本行为）。"""
    styles = _load_styles()
    if not styles:
        print("画风库空的（读不到 styles.json）：%s" % mp.STYLES_JSON)
        return 1
    mapping = _load_map()
    by_sid = mapping["by_sid"]
    assigned = []
    for st in styles:
        sid = str(st.get("id") or "").strip()
        base = str(st.get("base") or "").strip()
        if not sid or base not in BASE_PREFIX:
            print("跳过（缺 id 或底模不认）：%r base=%r" % (sid, base))
            continue
        cid = by_sid.get(sid)
        if not cid:
            cid = _alloc(mapping, base) if not dry_run else \
                _preview_alloc(mapping, base)
            by_sid[sid] = cid
        assigned.append((cid, st))
    live_sids = {str(st.get("id")) for st in styles}
    orphans = sorted((c, s) for s, c in by_sid.items()
                     if s not in live_sids and not str(s).startswith("__pending__"))

    if dry_run:
        print("[dry-run] 将同步 %d 条画风：" % len(assigned))
        for cid, st in assigned:
            print("  %-8s ← %-16s %s" % (cid, st.get("base"), st.get("name")))
        if orphans:
            print("[dry-run] 画风库里已没有、但还挂着编号的：%s"
                  % ", ".join("%s(%s)" % (c, s) for c, s in orphans))
        return 0

    bad = 0
    for cid, st in assigned:
        try:
            sync_one(cid, cid.upper(), st)
            print("  %-8s ← %-12s %s" % (cid, st.get("base"), st.get("name")))
        except Exception as exc:                         # noqa: BLE001
            bad += 1
            print("  !! %-6s %s" % (cid, exc))
    mapping["next"] = mapping.get("next") or {}
    _save_map(mapping)
    _write_table([(cid, st) for cid, st in assigned])
    invalidate_caches()
    print("完成：%d 条同步成功，%d 条失败；对照表 %s"
          % (len(assigned) - bad, bad, map_path()))

    if orphans:
        print("画风库里已没有、但还挂着编号的 %d 条：%s"
              % (len(orphans), ", ".join("%s(%s)" % (c, s) for c, s in orphans)))
        if prune:
            for c, s in orphans:
                _trash_channel(c)
                _delete_runbench_cover(c)
                print("  移除渠道 %s（画风库 id %s）" % (c, s))
                del by_sid[s]
            _save_map(mapping)
            _regen_table(mapping)
            invalidate_caches()
    return 1 if bad else 0