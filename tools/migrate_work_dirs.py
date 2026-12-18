"""把 MOSS 跑图台的作品集从「一个作品集一堆 NN.png」迁成「一个作品一个文件夹」。

用法（先停生图队列，5174 最好先关掉跑图任务）：
    & "D:\\AI\\confyui_env\\Scripts\\python.exe" tools\\migrate_work_dirs.py [--dry]

做三件事，纯移动 + 改 JSON，不删任何图：
  1. 每个作品挑一个能当 Windows 文件夹名的 `dir`（作品名，撞车补 _2）
  2. 该作品的卡片按 `no` 排序，页序号 `idx` 从 01 重新数，`file` 写成 `<dir>/<idx>.png`
  3. 根目录里对应的 `NN.png` 用 shutil.move 挪进作品文件夹（目标已存在就跳过）
改之前把 collection.json 备份成 collection.json.bak_<时间>_bydir。
"""

import json
import os
import re
import shutil
import sys
import time

ROOT = os.getenv("MOSSPAD_ROOT") or os.path.join(
    os.getenv("COMFYUI_OUTPUT_DIR") or r"D:\AI\ComfyUI-nightly\output",
    "web", "moss跑图台")
COLS_DIR = os.path.join(ROOT, "作品集")
PAD_ID = "pad"

_DIR_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_dir(name, fallback):
    s = _DIR_BAD.sub("_", str(name or "")).strip().strip(".")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:48] or fallback


def uniq_dir(works, name, fallback, exclude=None):
    used = {(w.get("dir") or "") for w in works if w.get("id") != exclude}
    base = safe_dir(name, fallback)
    cand, i = base, 2
    while cand in used:
        cand = "%s_%d" % (base, i)
        i += 1
    return cand


def main(dry=False):
    if not os.path.isdir(COLS_DIR):
        print("没有作品集目录：", COLS_DIR)
        return 1
    for cid in sorted(os.listdir(COLS_DIR)):
        d = os.path.join(COLS_DIR, cid)
        if not os.path.isdir(d) or cid == PAD_ID:
            continue
        p = os.path.join(d, "collection.json")
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as f:
            col = json.load(f)
        works = col.get("works") or []
        cards = col.get("cards") or []
        if not works:
            print("[%s] 没有作品，跳过" % cid)
            continue

        moved = skipped = missing = 0
        for w in works:
            if not w.get("dir"):
                w["dir"] = uniq_dir(works, w.get("name"), w.get("id") or "作品")
            wdir = os.path.join(d, w["dir"])
            wcards = sorted([c for c in cards if (c.get("work") or "") == w.get("id")],
                            key=lambda c: int(c.get("no") or 0))
            for i, c in enumerate(wcards, 1):
                c["idx"] = i
                c["file"] = "%s/%02d.png" % (w["dir"], i)
                src = os.path.join(d, "%02d.png" % int(c.get("no") or 0))
                dst = os.path.join(wdir, "%02d.png" % i)
                if os.path.isfile(dst):
                    skipped += 1
                    continue
                if not os.path.isfile(src):
                    missing += 1        # 空页 / 已经挪过的
                    continue
                if dry:
                    moved += 1
                    continue
                os.makedirs(wdir, exist_ok=True)
                shutil.move(src, dst)
                moved += 1

        loose = [c for c in cards if not (c.get("work") or "")]
        if not dry:
            bak = p + ".bak_%s_bydir" % time.strftime("%Y%m%d_%H%M%S")
            shutil.copyfile(p, bak)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(col, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        print("[%s] 作品 %d 个｜挪图 %d｜目标已有 %d｜没源文件(空页) %d｜无作品卡 %d%s"
              % (cid, len(works), moved, skipped, missing, len(loose),
                 "（dry）" if dry else ""))
        for w in works:
            print("    %-22s -> %s/" % (w.get("name") or w.get("id"), w.get("dir")))
    return 0


if __name__ == "__main__":
    sys.exit(main("--dry" in sys.argv))
