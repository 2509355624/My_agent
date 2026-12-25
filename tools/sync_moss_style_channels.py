# -*- coding: utf-8 -*-
"""把 MOSS 画风库的每条画风同步成 QQ 跑图台的固定渠道（CLI 入口）。

核心逻辑已搬到 `app/features/mosspad/style_sync.py`，网页保存/改名/删除
画风时会自动调用同一套逻辑，不用再手动跑脚本或重启。

    python tools/sync_moss_style_channels.py            # 同步（幂等）
    python tools/sync_moss_style_channels.py --dry-run  # 只看会做什么
    python tools/sync_moss_style_channels.py --prune    # 把画风库已删的渠道
                                                        # 移进 _trash_channels_<日期>/
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.features.mosspad import style_sync  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description="MOSS 画风库 → QQ 跑图台渠道同步")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--prune", action="store_true",
                    help="把画风库已删的 sid 对应的渠道目录移进 _trash_channels_<日期>/")
    args = ap.parse_args(argv)
    return style_sync.sync_all(dry_run=args.dry_run, prune=args.prune)


if __name__ == "__main__":
    sys.exit(main())