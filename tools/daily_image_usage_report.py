# -*- coding: utf-8 -*-
"""今日「私聊用户」生图数 + 人均 token（去最高/最低）——生成 HTML 报表。
口径：
· 生图数：image_log.jsonl 里 tag 含今日日期且 target==private 的行（按人聚合）
· token：usage/<date>.json 的 private_* 会话；计费口径 = miss + output
用法：python _daily_report.py [YYYY-MM-DD]，默认今天。
"""
import json, os, sys, time, datetime, html

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根（本脚本在 tools/ 下）

def load_names():
    p = os.path.join(BASE, "state", "qq_names.json")
    if os.path.exists(p):
        try:
            return dict(json.load(open(p, encoding="utf-8")).get("private") or {})
        except Exception:
            return {}
    return {}

def count_images(date):
    """返回 {uid: count}；按 tag 里的日期过滤（tag 即出图时刻，最准确）。"""
    d8 = date.replace("-", "")
    out = {}
    p = os.path.join(BASE, "state", "image_log.jsonl")
    if not os.path.exists(p):
        return out
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("target") != "private":
                continue
            if d8 not in str(r.get("tag") or ""):
                continue
            uid = str(r.get("target_id") or "")
            out[uid] = out.get(uid, 0) + 1
    return out

def load_usage(date):
    p = os.path.join(BASE, "usage", date + ".json")
    if not os.path.exists(p):
        return {}
    return json.load(open(p, encoding="utf-8")).get("sessions") or {}

def build(date):
    names = load_names()
    imgs = count_images(date)
    sess = load_usage(date)
    rows = {}
    for key, slot in sess.items():
        if not key.startswith("private_"):
            continue
        uid = key[len("private_"):]
        r = rows.setdefault(uid, {"uid": uid, "imgs": 0, "calls": 0,
                                  "hit": 0, "miss": 0, "output": 0})
        r["calls"] += int(slot.get("calls") or 0)
        r["hit"] += int(slot.get("hit") or 0)
        r["miss"] += int(slot.get("miss") or 0)
        r["output"] += int(slot.get("output") or 0)
    for uid, c in imgs.items():
        r = rows.setdefault(uid, {"uid": uid, "imgs": 0, "calls": 0,
                                  "hit": 0, "miss": 0, "output": 0})
        r["imgs"] = c
    for r in rows.values():
        r["name"] = names.get(r["uid"]) or "(未知)"
        r["tok"] = r["miss"] + r["output"]       # 计费口径
    table = sorted(rows.values(), key=lambda x: (-x["imgs"], -x["tok"]))
    return rows, table

def trimmed_mean(vals):
    v = sorted(vals)
    if len(v) < 3:
        return None
    t = v[1:-1]
    return {"n": len(t), "sum": sum(t), "mean": sum(t) / len(t),
            "lo": v[0], "hi": v[-1]}

def render(date, table):
    toks = [r["tok"] for r in table]
    tm = trimmed_mean(toks)
    total_img = sum(r["imgs"] for r in table)
    trs = []
    for i, r in enumerate(table, 1):
        trs.append(
            "<tr>"
            "<td class='num'>%d</td>"
            "<td class='name'>%s</td>"
            "<td class='mono'>%s</td>"
            "<td class='num hl'>%d</td>"
            "<td class='num'>%d</td>"
            "<td class='num'>%s</td>"
            "<td class='num'>%s</td>"
            "<td class='num'>%s</td>"
            "</tr>" % (
                i, html.escape(r["name"]), r["uid"], r["imgs"],
                r["calls"], f"{r['miss']:,}", f"{r['output']:,}",
                f"{r['tok']:,}"))
    if tm:
        tm_html = (
            "<div class='stat'><div class='k'>人均计费 token · 全体</div>"
            "<div class='v'>%s</div><div class='sub'>%d 人</div></div>"
            "<div class='stat'><div class='k'>人均计费 token · 去最高最低</div>"
            "<div class='v accent'>%s</div>"
            "<div class='sub'>%d 人（去掉最低 %s / 最高 %s）</div></div>"
            % (f"{sum(toks)/len(toks):,.0f}", len(toks),
               f"{tm['mean']:,.0f}", tm["n"],
               f"{tm['lo']:,}", f"{tm['hi']:,}"))
    else:
        tm_html = ("<div class='stat'><div class='k'>人均计费 token</div>"
                   "<div class='v'>人数不足 3，无法去极值</div></div>")

    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>今日生图 & token 统计 %(date)s</title>
<style>
  :root{--bg:#f5f6f8;--card:#fff;--ink:#1a1d24;--dim:#6b7280;--line:#e6e8ee;
        --accent:#c0392b;--accent2:#2563eb;}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
       padding:28px 20px 48px;}
  .wrap{max-width:920px;margin:0 auto;}
  h1{font-size:21px;margin:0 0 4px;}
  .sub1{color:var(--dim);font-size:13px;margin-bottom:20px;}
  .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:20px;}
  .stat{flex:1 1 200px;background:var(--card);border:1px solid var(--line);
        border-radius:12px;padding:14px 16px;}
  .stat .k{color:var(--dim);font-size:12px;margin-bottom:6px;}
  .stat .v{font-size:24px;font-weight:700;letter-spacing:-.3px;}
  .stat .v.accent{color:var(--accent);}
  .stat .sub{color:var(--dim);font-size:12px;margin-top:4px;}
  table{width:100%%;border-collapse:collapse;background:var(--card);
        border:1px solid var(--line);border-radius:12px;overflow:hidden;}
  th,td{padding:9px 12px;text-align:left;border-bottom:1px solid var(--line);
        font-size:13px;}
  th{background:#f0f2f6;color:var(--dim);font-weight:600;font-size:12px;
     text-transform:none;}
  tr:last-child td{border-bottom:none;}
  td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;}
  td.mono{font-family:ui-monospace,Consolas,monospace;color:var(--dim);font-size:12px;}
  td.name{font-weight:600;}
  td.hl{color:var(--accent);font-weight:700;}
  .foot{margin-top:16px;color:var(--dim);font-size:12px;line-height:1.7;}
  code{background:#eceef3;padding:1px 5px;border-radius:4px;font-size:12px;}
</style></head><body><div class="wrap">
  <h1>今日生图 &amp; Token 统计</h1>
  <div class="sub1">%(date)s · 仅统计私聊用户（私聊会话 = 一个真实用户）</div>
  <div class="cards">
    <div class="stat"><div class="k">私聊用户数</div>
      <div class="v">%(nuser)d</div></div>
    <div class="stat"><div class="k">今日私聊生图总数</div>
      <div class="v">%(timg)d</div></div>
    %(tm)s
  </div>
  <table>
    <thead><tr>
      <th class="num">#</th><th>昵称</th><th>QQ</th>
      <th class="num">生图</th><th class="num">调用</th>
      <th class="num">输入(miss)</th><th class="num">输出</th>
      <th class="num">计费token</th>
    </tr></thead>
    <tbody>%(rows)s</tbody>
  </table>
  <div class="foot">
    <b>口径说明</b><br>
    · 生图数：<code>state/image_log.jsonl</code> 中编号日期为今日、且 <code>target=private</code> 的记录，按人聚合。<br>
    · token：<code>usage/%(date)s.json</code> 的 <code>private_*</code> 会话。<b>计费 token = 输入未命中(miss) + 输出</b>——
      缓存命中(hit)近乎免费故不计入（若按「全部输入+输出」口径，人均会高出约一个量级）。<br>
    · 人均去极值：先把每个人的计费 token 排序，去掉 1 个最低、1 个最高，再求平均（即截尾均值）。<br>
    · 群聊按「群」记 token、不按成员拆分，故本表不含群消息；这也是只统计私聊的原因。
  </div>
</div></body></html>""" % {
        "date": date, "nuser": len(table), "timg": total_img,
        "tm": tm_html, "rows": "\n".join(trs)}

if __name__ == "__main__":
    date = sys.argv[1] if len(sys.argv) > 1 else time.strftime("%Y-%m-%d")
    rows, table = build(date)
    out = render(date, table)
    path = os.path.join(BASE, "reports", "image_usage_%s.html" % date)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    print("WROTE", path)
    print("users:", len(table), "images:", sum(r["imgs"] for r in table))
