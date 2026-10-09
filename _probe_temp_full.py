# -*- coding: utf-8 -*-
"""逐个群试临时会话，**打印完整错误原文**，并支持加间隔。

为什么要这个脚本：`_probe_temp.py` 把错误截断到 90 字符，看不出到底是
`no such temp session`（真的没会话）还是**频率限制**（试太快了）。
这两者的处置完全相反：前者该换群，后者该退避重试。

用法：
    python _probe_temp_full.py [目标QQ] [间隔秒]
"""
import sys
import time

import app.qq_api as qq_api

TARGET = sys.argv[1] if len(sys.argv) > 1 else "3985441738"
GAP = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0


def main():
    groups = qq_api.get_group_list()
    print("目标 %s；机器人 %d 个群；间隔 %ss\n" % (TARGET, len(groups), GAP))
    ok = []
    for i, g in enumerate(groups):
        gid = g.get("group_id")
        if i and GAP:
            time.sleep(GAP)
        try:
            qq_api._call("send_private_msg",
                         {"user_id": int(TARGET), "group_id": int(gid),
                          "message": "[探测] 忽略"},
                         timeout=15)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            # 把 wording 抠出来，一眼看出是「没会话」还是「被限流」
            import re
            m = re.search(r"'wording':\s*'([^']*)'", msg)
            wording = m.group(1) if m else msg[:120]
            kind = "没会话" if "no such temp session" in wording else "⚠其他错"
            print("  %-12s %-8s %s" % (gid, kind, wording))
            continue
        ok.append(str(gid))
        print("  %-12s ✅ 可以（%s）" % (gid, g.get("group_name")))
    print("\n能走临时会话的群：%s" % (ok or "无"))


if __name__ == "__main__":
    main()
