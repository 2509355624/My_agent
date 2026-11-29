"""把 `logs/vram_probe.jsonl` 汇总成一份人看的 md（2026-11-29）。

用法：
    python tools/vram_report.py                     # 汇总今天
    python tools/vram_report.py --date 2026-11-29   # 指定日期
    python tools/vram_report.py --path X.jsonl --out Y.md   # 自定义输入输出

它只读日志，不碰 ComfyUI、不改任何配置。判断两条重启机制留不留，看四个数：

1. **同渠道第 1 / 2 / 3 张的峰值差**——差不到 1.5GB，`COMFY_RELEASE_AFTER_SAME=2`
   就是白等 60~90 秒重启。
2. **重启总耗时占比**——超过 15% 就值得重算阈值。
3. **重启后第一张 vs 不重启时同渠道的峰值**——低 20% 以上才说明「要干净进程」
   这件事真有价值。
4. **未配对 job_start**——那些就是崩掉的图（TDR / 蓝屏），逐条能对上峰值。
"""

import argparse
import json
import os
import statistics
import sys
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(_ROOT, "logs", "vram_probe.jsonl")


def _load(path, date):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if date and not str(r.get("ts", "")).startswith(date):
                continue
            rows.append(r)
    return rows


def _fmt_mb(v):
    if v is None:
        return "—"
    return "%.1fGB" % (v / 1024)


def _pair(rows):
    """配 job_start ↔ job_end：按时间顺序、同 key 先到先出。"""
    pending = {}
    pairs = []
    lonely_start = []
    for r in rows:
        key = r.get("key", "")
        if r.get("ev") == "job_start":
            pending.setdefault(key, []).append(r)
        elif r.get("ev") == "job_end":
            q = pending.get(key) or []
            start = q.pop(0) if q else None
            pairs.append((start, r))
    for q in pending.values():
        lonely_start.extend(q)
    return pairs, lonely_start


def _segments(rows):
    """按重启事件把时间线切成若干「同一个 ComfyUI 进程」的段。"""
    seq = [r for r in rows if r.get("ev") in ("job_end", "restart")]
    seq.sort(key=lambda r: r.get("ts", ""))
    segs, restarts = [[]], []
    for r in seq:
        if r.get("ev") == "restart":
            restarts.append(r)
            segs.append([])
        else:
            segs[-1].append(r)
    return segs, restarts


def build(rows, date):
    pairs, lonely = _pair(rows)
    segs, restarts = _segments(rows)

    lines = []
    lines.append("# 显存峰值 / 重启成本日报 %s" % date)
    lines.append("")
    if not rows:
        lines.append("当天没有探针记录。")
        return "\n".join(lines)

    ends = [r for r in rows if r.get("ev") == "job_end"]
    ok_n = sum(1 for r in ends if r.get("ok"))
    bad_n = len(ends) - ok_n
    lines.append("- 出图记录 **%d** 张（成功 %d / 失败 %d），未配对 start **%d** 条"
                 % (len(ends), ok_n, bad_n, len(lonely)))
    peaks = [r.get("peak_mb") for r in ends if r.get("peak_mb")]
    if peaks:
        lines.append("- 整卡显存峰值：最高 **%s**，中位 %s"
                     % (_fmt_mb(max(peaks)), _fmt_mb(int(statistics.median(peaks)))))
    if restarts:
        total_ms = sum(r.get("ms") or 0 for r in restarts)
        ok_r = sum(1 for r in restarts if r.get("ok"))
        lines.append("- 重启 **%d** 次（成功 %d），合计 **%.1f 分钟**"
                     % (len(restarts), ok_r, total_ms / 60000))
    lines.append("")

    # ── 同渠道第 n 张 ──────────────────────────
    lines.append("## 同渠道连画：第 n 张的峰值")
    lines.append("")
    lines.append("| 段 | 渠道 | 第几张 | 峰值 | 起点 | 结果 |")
    lines.append("|---|---|---|---|---|---|")
    nth = {}
    for si, seg in enumerate(segs, 1):
        counter = {}
        for r in sorted(seg, key=lambda x: x.get("ts", "")):
            sk = r.get("skill") or "(默认)"
            counter[sk] = counter.get(sk, 0) + 1
            n = counter[sk]
            nth.setdefault((sk, n), []).append(r.get("peak_mb"))
            lines.append("| %d | %s | %d | %s | %s | %s |"
                         % (si, sk, n, _fmt_mb(r.get("peak_mb")),
                            _fmt_mb(r.get("start_mb")),
                            "✅" if r.get("ok") else ("❌ " + (r.get("err") or "")[:40])))
    lines.append("")

    # ── 判据 1 ────────────────────────────────
    # 只在**同一个进程段内**比第 1 张和第 3 张：跨段混着取中位会把「重启前
    # 已经热了」和「重启后从干净开始」两种情形稀释成一个没有意义的数。
    lines.append("## 结论一：同渠道「跑两张就重启」还要不要")
    lines.append("")
    deltas = []
    in_seg = {}
    for si, seg in enumerate(segs, 1):
        cnt = {}
        for r in sorted(seg, key=lambda x: x.get("ts", "")):
            sk = r.get("skill") or "(默认)"
            cnt[sk] = cnt.get(sk, 0) + 1
            in_seg.setdefault(si, {}).setdefault(sk, {})[cnt[sk]] = r.get("peak_mb")
    for si, sk_map in in_seg.items():
        for sk, d in sk_map.items():
            if d.get(1) and d.get(3):
                delta = (d[3] - d[1]) / 1024
                deltas.append(delta)
                verdict = ("可以放宽（第 3 张没比第 1 张热 %.1fGB < 1.5GB）" % delta
                           if delta < 1.5 else
                           ("建议保留（第 3 张比第 1 张热 %.1fGB ≥ 1.5GB）" % delta))
                lines.append("- 段 %d `%s`：第 1 张 %s → 第 3 张 %s（Δ%.1fGB）→ **%s**"
                             % (si, sk, _fmt_mb(int(d[1])), _fmt_mb(int(d[3])),
                                delta, verdict))
    if not deltas:
        lines.append("- 样本还不够（需要同一段里同渠道跑到第 3 张）。")
    lines.append("")

    # ── 判据 3 ────────────────────────────────
    # 按渠道比：重启后**该渠道**第一张 vs 段内该渠道第二张及以后。原来按
    # 「段内第一张」比，会被「重启后第一张恰好是 krea2」这种换渠道情形带偏。
    lines.append("## 结论二：换渠道重启有没有换来更低的峰值")
    lines.append("")
    first_after, others = {}, {}
    for si, seg in enumerate(segs):
        cnt = {}
        for r in sorted(seg, key=lambda x: x.get("ts", "")):
            sk = r.get("skill") or "(默认)"
            if not r.get("peak_mb"):
                continue
            cnt[sk] = cnt.get(sk, 0) + 1
            if si == 0:
                continue
            if cnt[sk] == 1:
                first_after.setdefault(sk, []).append(r["peak_mb"])
            else:
                others.setdefault(sk, []).append(r["peak_mb"])
    judged2 = False
    for sk in sorted(set(first_after) & set(others)):
        a = statistics.median(first_after[sk])
        b = statistics.median(others[sk])
        drop = (b - a) / b * 100 if b else 0
        judged2 = True
        lines.append("- `%s`：重启后第 1 张 %s，段内其余 %s（低 %.0f%%）→ **%s**"
                     % (sk, _fmt_mb(int(a)), _fmt_mb(int(b)), drop,
                        "值得留" if drop >= 20 else "差别不大，可以只按水位重启"))
    if not judged2:
        lines.append("- 样本不够（需要「某渠道重启后接着跑」的对比）。")
    lines.append("")

    # ── 判据 2 ────────────────────────────────
    lines.append("## 结论三：重启耗时占比")
    lines.append("")
    if restarts and ends:
        span = max(r.get("ts", "") for r in ends)
        first_ts = min(r.get("ts", "") for r in ends)
        try:
            dur = (datetime.fromisoformat(span) - datetime.fromisoformat(first_ts)).total_seconds()
        except Exception:
            dur = 0
        total_s = sum((r.get("ms") or 0) / 1000 for r in restarts)
        pct = (total_s / dur * 100) if dur else 0
        lines.append("- 当天出图跨度 %.1f 小时，重启合计 %.1f 分钟（**%.0f%%**）→ %s"
                     % (dur / 3600, total_s / 60, pct,
                        "占比偏高，值得重算阈值" if pct > 15 else "占比正常"))
    else:
        lines.append("- 当天没有重启。")
    lines.append("")

    # ── 重启明细 ───────────────────────────────
    lines.append("## 重启明细")
    lines.append("")
    if restarts:
        lines.append("| 时间 | 原因 | 结果 | 耗时 | 重启前 | 重启后 |")
        lines.append("|---|---|---|---|---|---|")
        for r in restarts:
            lines.append("| %s | `%s` | %s | %.0fs | %s | %s |"
                         % (r.get("ts", "")[-8:], r.get("reason", ""),
                            "✅" if r.get("ok") else "❌",
                            (r.get("ms") or 0) / 1000,
                            r.get("before") or "—", r.get("after") or "—"))
    else:
        lines.append("（无）")
    lines.append("")

    # ── 崩溃清单 ───────────────────────────────
    lines.append("## 未配对 job_start（崩溃 / 被进程带走）")
    lines.append("")
    if lonely:
        lines.append("| 时间 | 渠道 | 开跑时整卡已用 |")
        lines.append("|---|---|---|")
        for r in sorted(lonely, key=lambda x: x.get("ts", "")):
            lines.append("| %s | %s | %s |"
                         % (r.get("ts", "")[-8:], r.get("skill") or "(默认)",
                            _fmt_mb(r.get("used_mb"))))
        lines.append("")
        lines.append("> 这些图的 `job_end` 没写出来，说明进程在跑它们的过程中没了。")
    else:
        lines.append("（无）")
    lines.append("")

    # ── 明细 ─────────────────────────────────
    lines.append("## 每张明细")
    lines.append("")
    lines.append("| 时间 | 渠道 | 峰值 | 起点 | 耗时 | 结果 |")
    lines.append("|---|---|---|---|---|---|")
    for start, end in sorted(pairs, key=lambda p: p[1].get("ts", "")):
        lines.append("| %s | %s | %s | %s | %.0fs | %s |"
                     % (end.get("ts", "")[-8:], end.get("skill") or "(默认)",
                        _fmt_mb(end.get("peak_mb")), _fmt_mb(end.get("start_mb")),
                        end.get("dur_s") or 0,
                        "✅" if end.get("ok") else ("❌ " + (end.get("err") or "")[:40])))
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--path", default=LOG_PATH)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    rows = _load(args.path, args.date)
    text = build(rows, args.date)
    out = args.out or os.path.join(_ROOT, "logs", "vram_probe_%s.md" % args.date)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(out)


if __name__ == "__main__":
    sys.exit(main())
