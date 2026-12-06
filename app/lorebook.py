"""角色卡的「世界书」（chara_card_v2 `character_book` / 酒馆 World Info）。

## 为什么需要它

酒馆的卡是自包含的：人设之外还有一本世界书，条目按关键词触发、按预算注入。
我们把酒馆卡导进来时，人设和示例都能塞进 system 头，**只有世界书无处可放**——
病娇木名的 137 条全是 Hololive 全员设定，莉莉亚的 16 条是整片大陆的城市和人物。
不接这本，木名只剩「一个病娇猫头鹰」，莉莉亚会掉设定。

## 存储

一张卡一本，文件在 `agents/qq/lorebooks/<card_id>.json`：

    {"name": "...", "budget": 500, "depth": 50,
     "entries": [{"keys": [...], "secondary": [...], "selective": false,
                  "content": "英文原文", "contentZh": "中文（可空）",
                  "order": 10, "constant": false, "enabled": true}]}

`contentZh` 留空就用英文原文——模型读得懂，只是中文检索（RAG）会差一点。

## 两道取用，各管一段

1. **关键词**（默认，确定性）：ASCII 词按词边界匹配（`Lamy` 不会命中 `Lamyx`），
   中文键按子串。命中按 `insertion_order` 排序，按预算截断。这就是酒馆的主路径，
   而且世界书的预算本来就只有 500 token（≈ 4 条），照抄即可。
2. **向量兜底**（可选）：中文演出的玩家问「拉米是谁」，英文键 `Lamy` 一个都命不中。
   这时按语义从条目里捞 1~2 条补上预算。**只在 daemon 已就绪时做**，不阻塞聊天轮。

## 预算为什么可以放宽

两张卡自带的 `token_budget` 是 500 / 512 token，酒馆照它执行。我们把它当**参考值**
而不是上限：本机 12 亿 token 预算，一轮多注 1200 token 连零头都算不上，而少注一条
就是「她不知道自己在哪」。默认 `PERSONA_LORE_TOKENS=1200`，不设开关（打开就能玩）。

## 注入位置

命中内容拼进**最后一条玩家消息**（和回忆、发展线同处），不拼进 system 头——
头是前缀缓存，动态内容插进去会把缓存打散，一轮两万 token 时这一步很贵。
"""
import hashlib
import json
import logging
import os
import re
import threading

from app.config import BASE_DIR, PERSONA_LORE_RAG, PERSONA_LORE_TOKENS

log = logging.getLogger("lorebook")

LORE_DIR = os.path.join(BASE_DIR, "agents", "qq", "lorebooks")
MAX_DEPTH = 20            # 扫多少条历史（书里写 50 的那种，最多也就扫 20 条）
RAG_K = 3                 # 语义兜底最多取几条
RAG_DISTANCE = 0.62       # 比记忆原文层（0.70）紧一点：世界书条目长，宁可少注

_LOCK = threading.Lock()
_CACHE = {}               # card_id -> book dict
_RE = {}                  # (card_id, 序号) -> 编译好的 ASCII 正则
_INDEXING = set()         # 正在建索引的卡，避免重复起线程


# ─── 读盘 ────────────────────────────────────────────

def path(card_id):
    cid = _safe_id(card_id)
    return os.path.join(LORE_DIR, cid + ".json") if cid else ""


def _safe_id(card_id):
    cid = str(card_id or "").strip()
    return cid if re.match(r"^[A-Za-z0-9_\-]{1,64}$", cid) else ""


def exists(card_id):
    p = path(card_id)
    return bool(p) and os.path.exists(p)


def load(card_id):
    """读一本世界书（进程内缓存）。没有就返回空书，调用方不用判 None。"""
    cid = _safe_id(card_id)
    if not cid:
        return _empty()
    with _LOCK:
        if cid in _CACHE:
            return _CACHE[cid]
    p = path(cid)
    book = _empty()
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                book = _norm_book(raw)
        except (OSError, ValueError):
            log.exception("读世界书失败 %s", p)
    with _LOCK:
        _CACHE[cid] = book
    return book


def save(card_id, book):
    """写盘（导入器用）。写完清缓存，下一次 load 读新的。"""
    cid = _safe_id(card_id)
    if not cid:
        raise ValueError("卡 id 不合法：%r" % (card_id,))
    os.makedirs(LORE_DIR, exist_ok=True)
    p = path(cid)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_norm_book(book), f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    clear_cache(cid)
    return p


def clear_cache(card_id=""):
    with _LOCK:
        if card_id:
            cid = _safe_id(card_id)
            _CACHE.pop(cid, None)
            for k in [k for k in _RE if k[0] == cid]:
                _RE.pop(k, None)
        else:
            _CACHE.clear()
            _RE.clear()


def _empty():
    return {"name": "", "budget": 0, "depth": 6, "entries": []}


def _norm_book(raw):
    entries = []
    for i, e in enumerate(raw.get("entries") or []):
        if not isinstance(e, dict):
            continue
        content = str(e.get("content") or "").strip()
        if not content:
            continue
        keys = _keys(e.get("keys"))
        entries.append({
            "keys": keys,
            "secondary": _keys(e.get("secondary")),
            "selective": bool(e.get("selective")),
            "logic": _as_int(e.get("selectiveLogic"), 0),
            "content": content,
            "contentZh": str(e.get("contentZh") or "").strip(),
            "order": _as_int(e.get("order"), i),
            "constant": bool(e.get("constant")),
            "enabled": e.get("enabled") is not False,
        })
    try:
        depth = int(raw.get("depth") or 6)
    except (TypeError, ValueError):
        depth = 6
    return {"name": str(raw.get("name") or "").strip(),
            "budget": _as_int(raw.get("budget"), 0),
            "depth": max(1, min(MAX_DEPTH, depth)),
            "entries": entries}


def _keys(v):
    if isinstance(v, str):
        v = [x for x in re.split(r"[,，、]+", v)]
    if not isinstance(v, (list, tuple)):
        return []
    out = []
    for k in v:
        k = str(k or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ─── 匹配 ────────────────────────────────────────────

def _re_for(cid, idx, key):
    """ASCII 键编译成「词边界」正则；带中文的键返回 None（走子串）。"""
    if not re.search(r"[A-Za-z0-9]", key):
        return None
    sk = (cid, idx, key)
    with _LOCK:
        r = _RE.get(sk)
        if r is not None:
            return r
    r = re.compile(r"(?<![A-Za-z0-9])" + re.escape(key) + r"(?![A-Za-z0-9])", re.I)
    with _LOCK:
        _RE[sk] = r
    return r


def _hit(cid, idx, key, hay, low):
    r = _re_for(cid, idx, key)
    if r is None:
        return key in hay
    return bool(r.search(low))


def _entry_hit(cid, idx, e, hay, low):
    if not e["keys"]:
        return False                       # 没有键的条目只能靠 constant 进来
    if not any(_hit(cid, idx, k, hay, low) for k in e["keys"]):
        return False
    if not (e["selective"] and e["secondary"]):
        return True
    got = [(_hit(cid, idx, k, hay, low)) for k in e["secondary"]]
    logic = e.get("logic") or 0
    if logic == 1:
        return not all(got)
    if logic == 2:
        return not any(got)
    if logic == 3:
        return all(got)
    return any(got)                        # 0 = AND_ANY，社区卡最常见


def match(card_id, texts, extra=""):
    """按关键词挑出这一轮该注入的条目（已按 order 排序、未按预算截断）。"""
    book = load(card_id)
    if not book["entries"]:
        return []
    parts = [str(t or "") for t in (texts or [])]
    if extra:
        parts.append(str(extra))
    hay = "\n".join(parts)
    if not hay.strip():
        return []
    low = hay.lower()
    cid = _safe_id(card_id)
    out = []
    for i, e in enumerate(book["entries"]):
        if not e["enabled"]:
            continue
        if e["constant"]:
            out.append((e["order"], i, e))
        elif _entry_hit(cid, i, e, hay, low):
            out.append((e["order"], i, e))
    out.sort(key=lambda x: (x[0], x[1]))
    return [e for _o, _i, e in out]


# ─── 预算 ────────────────────────────────────────────

def est_tokens(s):
    """粗估 token：中文约 1.6 字/token，其余约 4 字符/token。够用来卡预算。"""
    s = str(s or "")
    cjk = sum(1 for ch in s if "\u3400" <= ch <= "\u9fff")
    return int(cjk / 1.6 + (len(s) - cjk) / 4)


def _body(e):
    return e.get("contentZh") or e.get("content") or ""


def pack(entries, budget=None):
    """按预算装条目。**装不下就整条跳过，绝不截半条**——半条设定比没有更糟。"""
    cap = int(budget if budget is not None else PERSONA_LORE_TOKENS)
    out, used = [], 0
    for e in entries:
        t = est_tokens(_body(e))
        if used + t > cap and out:
            continue
        out.append(e)
        used += t
        if used >= cap:
            break
    return out


# ─── 语义兜底（RAG）──────────────────────────────────

def _coll(card_id):
    h = hashlib.sha1(str(card_id).encode("utf-8")).hexdigest()[:16]
    return "lore_" + h


def _client():
    from app import persona_rag
    return persona_rag._client()          # noqa: SLF001  复用同一个 daemon，别起第二个


def _ensure_index(card_id):
    """把条目灌进向量库（每卡一次，后台线程）。失败只记日志，不影响聊天。"""
    cid = _safe_id(card_id)
    if not cid or cid in _INDEXING:
        return
    with _LOCK:
        _INDEXING.add(cid)
    try:
        book = load(cid)
        if not book["entries"]:
            return
        client = _client()
        if not client.is_ready():
            return
        coll = _coll(cid)
        cur = client.list_entries(coll, timeout=10) or {}
        have = len(cur.get("entries") or cur.get("docs") or [])
        if have >= len(book["entries"]):
            return
        docs = []
        for i, e in enumerate(book["entries"]):
            head = "、".join(e["keys"][:6])
            docs.append({"id": "lore-%d" % i,
                         "content": (head + "\n" + _body(e))[:900],
                         "metadata": {"kind": "lore", "order": e["order"]}})
        r = client.ingest(coll, docs)
        log.info("世界书入库 %s：%d 条（%s）", cid, len(docs),
                 "ok" if r.get("ok") else r.get("error"))
    except Exception:                     # noqa: BLE001
        log.exception("世界书入库失败 %s", cid)
    finally:
        with _LOCK:
            _INDEXING.discard(cid)


def _rag_extra(card_id, query, picked, room_tokens):
    """语义再捞几条：中文问句命中不了英文键时兜底。daemon 没就绪就返回空。"""
    if not PERSONA_LORE_RAG or not str(query or "").strip() or room_tokens <= 60:
        return []
    cid = _safe_id(card_id)
    if not cid:
        return []
    try:
        client = _client()
        if not client.is_ready():
            threading.Thread(target=_ensure_index, args=(cid,),
                             name="lore-index", daemon=True).start()
            return []
    except Exception:                     # noqa: BLE001
        return []
    threading.Thread(target=_ensure_index, args=(cid,), name="lore-index",
                     daemon=True).start()
    try:
        coll = _coll(cid)
        cur = client.list_entries(coll, timeout=8) or {}
        if not (cur.get("entries") or cur.get("docs")):
            return []
        r = client.search(coll, query, k=RAG_K, timeout=8, allow_start=False,
                          where={"kind": "lore"})
    except Exception:                     # noqa: BLE001
        return []
    if not r or not r.get("ok"):
        return []
    book = load(cid)
    seen = {id(e) for e in picked}
    seen_keys = {(_body(e)[:40]) for e in picked}
    out, used = [], 0
    for d in r.get("docs") or []:
        try:
            if float(d.get("distance", 1.0)) > RAG_DISTANCE:
                continue
        except (TypeError, ValueError):
            continue
        try:
            idx = int(str(d.get("id") or "").split("-")[-1])
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(book["entries"])):
            continue
        e = book["entries"][idx]
        if id(e) in seen or _body(e)[:40] in seen_keys or not e["enabled"]:
            continue
        t = est_tokens(_body(e))
        if used + t > room_tokens:
            continue
        out.append(e)
        seen.add(id(e))
        seen_keys.add(_body(e)[:40])
        used += t
    return out


# ─── 组装 ────────────────────────────────────────────

def build_block(card_id, texts, extra="", budget=None, query=""):
    """这一轮要注入的世界书块；没有命中返回空串（调用方原样跳过）。"""
    book = load(card_id)
    if not book["entries"]:
        return ""
    cap = int(budget if budget is not None else PERSONA_LORE_TOKENS)
    picked = pack(match(card_id, texts, extra), cap)
    used = sum(est_tokens(_body(e)) for e in picked)
    more = _rag_extra(card_id, query, picked, cap - used)
    if more:
        picked = picked + more
    if not picked:
        return ""
    lines = ["【这个世界里的事实】（下面这些是真的，写的时候当常识用，"
             "不必解释，也不必整段复述）"]
    for e in picked:
        lines.append("- " + " ".join(_body(e).split()))
    return "\n".join(lines)


def depth_of(card_id):
    return load(card_id)["depth"]


def stats(card_id):
    """给脚本/接口看的一行摘要。"""
    b = load(card_id)
    return {"name": b["name"], "entries": len(b["entries"]),
            "chars": sum(len(_body(e)) for e in b["entries"]),
            "bookBudget": b["budget"], "depth": b["depth"]}
