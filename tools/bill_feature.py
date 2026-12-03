"""按「功能」切今天的账：读 calls-<date>.jsonl，按 feat 列聚合。

背景（2026-12-02）：对账时发现「会话维度」回答不了「哪个功能烧的钱」——
漫画、小说、联网搜索、角色卡、展示页这些入口原来都没设 usage scope，全落进
other 一个桶，账单上 ¥0.337 说不清是谁花的。2026-12-02 起这些入口各挂
`usage.feature("<名字>")`，只在流水里加一列 `feat`，不抢会话归属。

    python tools/bill_feature.py                # 今天
    python tools/bill_feature.py 2026-12-02     # 指定日期

单价默认用官方导出实测的有效单价（hit ¥0.0286/M、miss ¥1.4497/M、
out ¥5.843/M），来自 2026-12-02 的 amount CSV：amount×price 求和 = cost CSV
合计 ¥2.0691。官方页面写的 ¥0.02 / ¥1 / ¥4 是标价，实际折算偏高，别用它算。
"""

import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import usage  # noqa: E402

HIT = 0.0286 / 1e6
MISS = 1.4497 / 1e6
OUT = 5.843 / 1e6


def load(date):
    rows = []
    with open(usage.calls_path(date), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue          # 进程被 kill 时最后半行可能不完整
    return rows


def cost(hit, miss, out):
    return hit * HIT + miss * MISS + out * OUT


def main(date=None):
    date = date or __import__("time").strftime("%Y-%m-%d")
    try:
        rows = load(date)
    except OSError:
        print("没有这天的流水：%s" % usage.calls_path(date))
        return 1

    ok = [r for r in rows if r.get("ok", True)]
    fail = len(rows) - len(ok)
    print("%s：%d 行（成功 %d，失败 %d）" % (date, len(rows), len(ok), fail))

    # 只算官方付费（中转站 / 自定义渠道不花 DeepSeek 的钱）
    paid = [r for r in ok if (r.get("prov") or "") == "deepseek"]
    print("其中官方 deepseek：%d 行\n" % len(paid))

    buckets = collections.defaultdict(lambda: [0, 0, 0, 0])
    for r in paid:
        key = r.get("feat") or ("[无 feat] tag=" + (r.get("tag") or "?"))
        s = buckets[key]
        s[0] += 1
        s[1] += r.get("hit") or 0
        s[2] += r.get("miss") or 0
        s[3] += r.get("out") or 0

    total = sum(cost(s[1], s[2], s[3]) for s in buckets.values())
    print("%-26s %5s %10s %9s %8s %9s %7s" %
          ("功能", "次数", "hit", "miss", "out", "¥", "占比"))
    for key, s in sorted(buckets.items(), key=lambda x: -cost(*x[1][1:])):
        c = cost(s[1], s[2], s[3])
        print("%-26s %5d %10d %9d %8d %9.3f %6.1f%%" %
              (key, s[0], s[1], s[2], s[3], c, 100 * c / total if total else 0))
    print("%-26s %5d %10d %9d %8d %9.3f" %
          ("合计", sum(s[0] for s in buckets.values()),
           sum(s[1] for s in buckets.values()),
           sum(s[2] for s in buckets.values()),
           sum(s[3] for s in buckets.values()), total))
    if total:
        tt = sum(s[1] + s[2] for s in buckets.values())
        print("\n整体命中率 %.0f%%（命中 %d / 输入 %d）" %
              (100.0 * sum(s[1] for s in buckets.values()) / tt if tt else 0,
               sum(s[1] for s in buckets.values()), tt))
    if fail:
        print("失败行 %d 条（log_fail，不带 token，只占请求数）" % fail)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
