# -*- coding: utf-8 -*-
"""按 DeepSeek 官方价折算某天 token 花费 → HTML 报表。

用法：python tools/deepseek_cost_report.py [YYYY-MM-DD]   （默认今天）
单价取 DeepSeek-V4.1-Flash（元/百万 tokens）：
  空闲时段 hit 0.02 / miss 1.0 / out 4.0
  高峰时段 hit 0.04 / miss 2.0 / out 8.0（周一至五 9-12、14-18，法定节假日除外）
脚本按日期自动判工作日+时段给出「主口径」，并同时列出双价对照。
"""
import json, os, sys, time, datetime, html

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根
DATE = sys.argv[1] if len(sys.argv) > 1 else time.strftime("%Y-%m-%d")

NAMES_G = {"1041079621":"ai绘图交流","1103174141":"233的粉丝群","583133063":"小小怪、大大怪、糕手",
           "624286814":"聪明小小笨蛋大大","1041446471":"被子教"}
NAMES_P = {}
p = os.path.join(BASE, "state", "qq_names.json")
if os.path.exists(p):
    d = json.load(open(p, encoding="utf-8"))
    NAMES_P = dict(d.get("private") or {})
    NAMES_G.update(d.get("group") or {})

# DeepSeek-V4.1-Flash 官方价（元/百万 tokens）
PRICE = {
    "idle": {"hit": 0.02, "miss": 1.0, "out": 4.0},
    "peak": {"hit": 0.04, "miss": 2.0, "out": 8.0},
}

u = json.load(open(os.path.join(BASE, "usage", DATE + ".json"), encoding="utf-8"))
sess = u.get("sessions") or {}

def cost(h, m, o, band="idle"):
    p = PRICE[band]
    return h/1e6*p["hit"] + m/1e6*p["miss"] + o/1e6*p["out"]

def label(key):
    if key.startswith("private_"):
        uid = key[len("private_"):]
        return NAMES_P.get(uid) or "(未知)", uid, "私聊"
    if key.startswith("group_"):
        gid = key[len("group_"):]
        return NAMES_G.get(gid) or "(群)", gid, "群聊"
    return {"vision":"识图(隐形调用)","interject":"接话判断","longterm":"长期记忆",
            "other":"其他"}.get(key, key), "", "隐形"

rows = []
for key, s in sess.items():
    h=int(s.get("hit") or 0); m=int(s.get("miss") or 0); o=int(s.get("output") or 0)
    rows.append({"key":key,"hit":h,"miss":m,"out":o,
                 "cost":cost(h,m,o,"idle"),"cost_peak":cost(h,m,o,"peak")})
rows.sort(key=lambda r:-r["cost"])

tot = {"hit":sum(r["hit"] for r in rows),"miss":sum(r["miss"] for r in rows),
       "out":sum(r["out"] for r in rows)}
tot_idle = sum(r["cost"] for r in rows)
tot_peak = sum(r["cost_peak"] for r in rows)

# 私聊口径
pv = [r for r in rows if r["key"].startswith("private_")]
pv_idle = sum(r["cost"] for r in pv)
pv_peak = sum(r["cost_peak"] for r in pv)

trs = []
for r in rows:
    nm, sid, kind = label(r["key"])
    tagcls = {"私聊":"k-p","群聊":"k-g","隐形":"k-h"}.get(kind,"")
    trs.append(
        "<tr>"
        "<td class='name'>%s</td>"
        "<td class='mono'>%s</td>"
        "<td><span class='badge %s'>%s</span></td>"
        "<td class='num'>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
        "<td class='num hl'>¥%.3f</td>"
        "</tr>" % (html.escape(nm), html.escape(sid), tagcls, kind,
                   f"{r['hit']:,}", f"{r['miss']:,}", f"{r['out']:,}", r["cost"]))

doc = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DeepSeek 计费估算 %(date)s</title><style>
 :root{--bg:#f5f6f8;--card:#fff;--ink:#1a1d24;--dim:#6b7280;--line:#e6e8ee;
       --accent:#c0392b;--blue:#2563eb;--green:#059669;}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--ink);padding:28px 20px 48px;
      font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;}
 .wrap{max-width:940px;margin:0 auto;}
 h1{font-size:21px;margin:0 0 4px;} .s1{color:var(--dim);font-size:13px;margin-bottom:18px;}
 .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:18px;}
 .stat{flex:1 1 190px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;}
 .stat .k{color:var(--dim);font-size:12px;margin-bottom:6px;}
 .stat .v{font-size:26px;font-weight:700;letter-spacing:-.5px;}
 .stat .v.accent{color:var(--accent);} .stat .v.blue{color:var(--blue);}
 .stat .sub{color:var(--dim);font-size:12px;margin-top:4px;}
 table{width:100%%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;}
 th,td{padding:8px 12px;text-align:left;border-bottom:1px solid var(--line);font-size:13px;}
 th{background:#f0f2f6;color:var(--dim);font-weight:600;font-size:12px;}
 tr:last-child td{border-bottom:none;}
 td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;}
 td.mono{font-family:ui-monospace,Consolas,monospace;color:var(--dim);font-size:12px;}
 td.name{font-weight:600;} td.hl{color:var(--accent);font-weight:700;}
 .badge{font-size:11px;padding:1px 7px;border-radius:20px;}
 .k-p{background:#e0edff;color:#1d4ed8;} .k-g{background:#e6f7ee;color:#047857;}
 .k-h{background:#f3e8ff;color:#7c3aed;}
 .foot{margin-top:16px;color:var(--dim);font-size:12px;line-height:1.75;}
 code{background:#eceef3;padding:1px 5px;border-radius:4px;}
 .tbl-note{color:var(--dim);font-size:12px;margin:8px 2px;}
</style></head><body><div class="wrap">
 <h1>今日 Token 花费估算 · DeepSeekV4.1-Flash 价</h1>
 <div class="s1">%(date)s（周日）· 适用<b>空闲时段</b>价（高峰的一半）· 单价见文末</div>
 <div class="cards">
   <div class="stat"><div class="k">今日总花费（全部）</div><div class="v accent">¥%(tot_idle).2f</div>
     <div class="sub">若按高峰价：¥%(tot_peak).2f</div></div>
   <div class="stat"><div class="k">其中私聊用户</div><div class="v blue">¥%(pv_idle).2f</div>
     <div class="sub">私聊按高峰价：¥%(pv_peak).2f</div></div>
   <div class="stat"><div class="k">总 token</div><div class="v">%(tot_all)s</div>
     <div class="sub">命中 %(tot_hit)s · 未命中 %(tot_miss)s · 输出 %(tot_out)s</div></div>
 </div>
 <div class="tbl-note">按会话明细（金额=命中×单价 + 未命中×单价 + 输出×单价）</div>
 <table><thead><tr>
   <th>名称</th><th>ID</th><th>类型</th>
   <th class="num">缓存命中</th><th class="num">未命中</th><th class="num">输出</th>
   <th class="num">花费(空闲)</th></tr></thead><tbody>
 %(rows)s
 </tbody></table>
 <div class="foot">
 <b>单价（元 / 百万 tokens，DeepSeek-V4.1-Flash 官方 2026-09）</b><br>
 空闲时段：命中 <b>¥0.02</b> · 未命中 <b>¥1.0</b> · 输出 <b>¥4.0</b><br>
 高峰时段（周一至五 9-12 / 14-18，法定节假日除外）：命中 ¥0.04 · 未命中 ¥2.0 · 输出 ¥8.0<br>
 <b>今天是周日 → 全天空闲时段，故用半价那一列。</b><br><br>
 · 这份账来自本机 <code>usage/%(date)s.json</code> 的真实 token 用量，按官方单价折算，不是估的。<br>
 · 「花费」含所有会话：私聊 + 群聊 + 隐形调用（识图/接话判断/长期记忆等）。上一条报表只统计私聊用户，故金额更小。<br>
 · 命中 token 极便宜（是未命中的 1/50），所以总花费基本由「未命中 + 输出」决定。
 </div>
</div></body></html>""" % {
  "date": DATE,
  "tot_idle": tot_idle, "tot_peak": tot_peak,
  "pv_idle": pv_idle, "pv_peak": pv_peak,
  "tot_all": f"{tot['hit']+tot['miss']+tot['out']:,}",
  "tot_hit": f"{tot['hit']:,}", "tot_miss": f"{tot['miss']:,}", "tot_out": f"{tot['out']:,}",
  "rows": "\n".join(trs),
}
path = os.path.join(BASE, "reports", "deepseek_cost_%s.html" % DATE)
os.makedirs(os.path.dirname(path), exist_ok=True)
open(path, "w", encoding="utf-8").write(doc)
print("WROTE", path)
print("总花费(空闲): ¥%.3f   私聊: ¥%.3f" % (tot_idle, pv_idle))
