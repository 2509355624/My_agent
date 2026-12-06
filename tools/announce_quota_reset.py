# -*- coding: utf-8 -*-
"""给「今天画过图的人」发一条私聊：生图额度已重置（2026-12-06）。

背景：私聊每日生图额度是**今天才启用**的。上午已经有人画了 30 多张，不清零
的话一上线就被拦——等于拿上线前的用量惩罚新规则。账本已于 12:49 清空，
这份脚本负责把那件事告诉当事人。

三条口径（用户当场定的）：
- **只发今天画过图的人**（账本备份里的 16 人），不漏也不扩；
- 话术**不提**「你已经用了 30 多张」——旧用量已经作废，提它只会让人以为被追账；
- 慢发（每人间隔 3 秒），一次 16 条连发容易被 QQ 风控掐。

跑法（仓库根）：
    .\\confyui_env\\Scripts\\python.exe -X utf8 tools\\announce_quota_reset.py --dry
    .\\confyui_env\\Scripts\\python.exe -X utf8 tools\\announce_quota_reset.py

`--dry` 只打印名单和话术，不真发。发送是**不可逆**的，先 dry 一遍再发。
"""
import io
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

BACKUP = os.path.join(ROOT, "state", "image_quota.bak_20261206_124941.json")
NAMES = os.path.join(ROOT, "state", "qq_names.json")
LOG = os.path.join(ROOT, "logs", "announce_quota_reset.log")

MESSAGE = ("今天的私聊生图额度已经重置，从现在开始重新算："
           "每人每天 30 张，赞助用户不限量。之前画的不算数，可以继续画。")

GAP = 3.0   # 秒；连发太快会被 QQ 风控


def recipients():
    with io.open(BACKUP, encoding="utf-8") as f:
        used = json.load(f).get("used") or {}
    # 画得多的排前面：万一中途被风控掐断，重灾区先收到
    return sorted(used, key=lambda q: (-used[q], q))


def names():
    with io.open(NAMES, encoding="utf-8") as f:
        return (json.load(f) or {}).get("private") or {}


def main():
    dry = "--dry" in sys.argv
    n = names()
    todo = recipients()
    print("收件人 %d 人：" % len(todo))
    for qq in todo:
        print("  %s %s" % (qq, n.get(qq, "")))
    print("\n话术：\n" + MESSAGE + "\n")
    if dry:
        print("--dry：没发。")
        return 0

    from app.features.qq import api as qq_api
    ok, bad = 0, []
    with io.open(LOG, "a", encoding="utf-8") as log:
        log.write("\n=== %s 开始群发（%d 人）===\n"
                  % (time.strftime("%Y-%m-%d %H:%M:%S"), len(todo)))
        for i, qq in enumerate(todo):
            if i:
                time.sleep(GAP)
            try:
                ids = qq_api.send_private(qq, MESSAGE)
                ok += 1
                print("  OK  %s %s  ids=%s" % (qq, n.get(qq, ""), ids))
                log.write("OK %s %s %s\n" % (qq, n.get(qq, ""), ids))
            except Exception as exc:        # noqa: BLE001 单人失败不拖累整批
                bad.append(qq)
                print("  FAIL %s %s  %s" % (qq, n.get(qq, ""), exc))
                log.write("FAIL %s %s %r\n" % (qq, n.get(qq, ""), exc))
    print("\n发完：成功 %d，失败 %d %s" % (ok, len(bad), bad or ""))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
