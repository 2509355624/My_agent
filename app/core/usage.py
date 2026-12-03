"""每日 token 用量统计：按「天 + 会话」和「天 + 模型」两个维度聚合，另有一份
逐次调用的流水。

为什么需要它：MiMo / DeepSeek 后台只有总量，对不上「哪个群、哪个模型烧的钱」。
这里在 llm 层（_record_usage，流式/非流式共用口径）挂采集点，把每次调用的
命中/未命中/输出 token 归到当前**归属**名下——归属就是会话 key
（group_xxx / private_xxx），隐形调用（识图/接话判断/压缩摘要/长期记忆）
各有自己的类别名。

再按 **provider/model** 累一份（2026-10-03 补）：此前 record() 收了
provider/model 却只写日志、不做聚合，结果「不同模型到底花了多少」只能靠
grep 日志数行数，对不上账。

两份产物（都在 BASE_DIR/usage/，gitignore 内）：

  <date>.json        两个维度的汇总，管理页读它
      {"date": "...",
       "sessions": {"group_x": {"calls","hit","miss","output"}},
       "by_model": {"deepseek/deepseek-flash": {...}}}

  calls-<date>.jsonl  一行 = 一次真实调用，append-only
      {"t":"22:41:03","date":"...","tag":"group_x","kind":"stream",
       "prov":"deepseek","model":"deepseek-flash",
       "hit":14592,"miss":657,"out":537,"ms":1600,"ok":true}

    失败也记（`ok:false` + `err`）：降级链上被拉黑的那个候选原来只打一行
    [chain] 日志、不进账本，于是「账单 N 次 vs 日志 M 次」的缺口永远解释不了。
    append-only 还有个好处——进程被 kill 也只丢最后半行，不会污染已有记录。

归属通过线程本地变量传递：qq_bot 在轮次外层 scope(session_key)，内层的
识图、摘要等调用会被各自的 scope 覆盖成更具体的类别。落盘节流（默认
10 秒），进程重启最多丢最后一笔的落盘延迟，内存数据不丢的代价不值得付。
"""

import json
import logging
import os
import tempfile
import threading
import time

# 复用 config.py 的进程判据，**不在这里再实现一遍**。2026-11-10 的账单
# 事故就是因为两份副本各自演化：config.py 11-06 改成「只认进程入口」，
# usage.py 还留着 `"unittest" in sys.modules`，QQ 机器人运行途中被某个库
# 带进 unittest，整天流水全写进系统临时目录，管理页按会话的用量整个缺失。
from app.config import BASE_DIR, _is_test_process

log = logging.getLogger("usage")

# 落盘节流：两次写盘的最小间隔（秒）。统计场景不在乎这 10 秒的窗口。
_FLUSH_INTERVAL = 10.0

_local = threading.local()
_lock = threading.Lock()
# 流水 append 专用锁：写文件是磁盘 IO，不能塞进 _lock 拉长临界区
_call_lock = threading.Lock()

# {date: {tag: {"calls": n, "hit": n, "miss": n, "output": n}}}
_daily = {}
# {date: {"provider/model": {"calls": n, "hit": n, "miss": n, "output": n}}}
_by_model = {}
_dirty = set()          # 有未落盘改动的日期
_last_flush = 0.0

# {tag: 这条会话线最近一次调用的命中率}。**必须跨线程共享**：QQ 侧每条消息
# 换一个线程（asyncio.to_thread 从线程池取），而压缩跑在 save_history 里，
# 读不到发起那次调用的线程上的 usage。memory.trim_window 靠它判断「这条会话线
# 现在热不热」——2026-10-03 之前那里硬塞 hit_rate=0.0，等于把
# LOW_HIT_RATE=0.3 这个「命中率高就别压」的保护整个关掉了。
_last_hit = {}
_HIT_KEEP = 500         # 只留最近用过的若干条，防止长期运行无限增长


def _today():
    return time.strftime("%Y-%m-%d")


# ─── 测试隔离 ────────────────────────────────────────
# 测试跑一遍不能往**真实** usage/ 里灌假记录。原先只靠 test_usage.py 自己
# patch BASE_DIR，而调用流水是每轮对话、每次失败都写的——别的测试文件
# （test_agent_loop / test_llm_stream / test_vision…）并不知道要 patch，于是
# 那些 `https://example.invalid` 的 mock 调用全落进了真实账本（2026-10-03
# 实测：跑一次全量测试就往 calls-*.jsonl 里灌了上百行假记录，第二天对账
# 永远对不上）。
#
# 判据复用 config.py 的 `_is_test_process()`（顶部导入），只认进程入口。
# 不再在这里留第二份实现——这次的事故就是两份副本各自演化造成的。
_TEST_DIR = None
_ORIG_BASE = BASE_DIR


def _usage_dir():
    global _TEST_DIR
    # 测试显式 patch 了 BASE_DIR（test_usage.py 就是这么做）→ 听它的
    if BASE_DIR != _ORIG_BASE:
        return os.path.join(BASE_DIR, "usage")
    if _is_test_process():
        if _TEST_DIR is None:
            _TEST_DIR = tempfile.mkdtemp(prefix="agent_usage_test_")
        return _TEST_DIR
    return os.path.join(BASE_DIR, "usage")


def _usage_path(date):
    return os.path.join(_usage_dir(), "%s.json" % date)


def _calls_path(date):
    return os.path.join(_usage_dir(), "calls-%s.jsonl" % date)


def calls_path(date=None):
    """当天的调用流水文件路径（对账脚本 tools/bill.py 用）。"""
    return _calls_path(date or _today())


def model_key(provider, model):
    """模型维度的分组键。provider / model 各缺一个也能成键（"-" 占位）——
    否则「配了 provider 没填 model」的调用会整条从模型维度里丢掉。"""
    return "%s/%s" % (provider or "-", model or "-")


# 延迟解析 qq_api 的会话键函数（避免 core -> features 的模块级循环导入）。
# 用 list 当哨兵：None 也是一个确定了的结果，不能和「还没试过」混为一谈。
_BIND_FN = []


def _bound_key_fn():
    """取 `qq_api.current_session_key`；取不到就返回 None（只解析一次）。"""
    if _BIND_FN:
        return _BIND_FN[0]
    try:
        from app.features.qq.api import current_session_key as fn
    except Exception:                                  # noqa: BLE001
        fn = None
    _BIND_FN.append(fn)
    return fn


def _bound_key():
    """本轮绑定的会话键（没有绑定 / 取失败一律 None）。"""
    fn = _bound_key_fn()
    if not fn:
        return None
    try:
        return fn()
    except Exception:                                  # noqa: BLE001
        return None


def current_tag():
    """当前线程的归属名；没设过就按会话绑定兜底，再不行才是 other。

    2026-11-28：这条兜底是「无归属」桶长期虚高的根因之一。跑图台
    （`/api/runbench/gen` 的后台线程）、网页工作台都 `bind_context()` 绑好了
    会话键，却没设 usage scope；QQ 轮里派生的线程同理。于是「明明是某个会话
    花的钱」全记进 other。未设 scope 时先问 qq_api 要本轮会话键。
    """
    tag = getattr(_local, "tag", None)
    if tag:
        return tag
    return _bound_key() or "other"


def set_tail(n):
    """记下本轮「尾巴」的估算 token 数（状态栏 + extra_context）。

    尾巴挂在消息数组末尾、每轮都变，所以每轮必 miss——它的大小直接决定
    命中率天花板（≈ 1 − 尾巴/prompt）。只用于日志展示，不参与计费聚合。
    """
    _local.tail = int(n or 0)


def current_tail():
    """当前线程记下的尾巴 token 数；没设过是 0。"""
    return int(getattr(_local, "tail", 0) or 0)


class feature:
    """功能标签：只给流水**加一列**，不动归属（tag）。

    2026-12-02：对账发现「会话维度」回答不了「哪个功能烧的钱」——漫画、小说、
    联网搜索、角色卡、展示页这些入口原来都没设 scope，全落进 other 一个桶，
    账单上 ¥0.337 说不清是谁花的。但给它们设 scope 又会把「这本漫画是谁点的」
    从会话行挤掉，两头都要。

    所以单开一列：`feat` 只进流水（calls-<date>.jsonl），不参与 sessions /
    by_model 聚合，也不影响 current_tag()。不是同类 cid 就什么都不变——
    没有 feat 的调用照旧写不出这个键（log_call 会丢掉值为 None 的字段）。
    """

    def __init__(self, name):
        self.name = name
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_local, "feat", None)
        _local.feat = self.name
        return self

    def __exit__(self, *exc):
        _local.feat = self._prev
        return False


def current_feature():
    """当前线程的功能标签；没设过返回 None（流水里就不写这一列）。"""
    return getattr(_local, "feat", None)


class scope_or:
    """子归属：外层已经有归属就继承，没有才用自己的类别名。

    2026-11-28：`vision` / `interject` 原来各自硬设类别名，QQ 轮里的识图、
    插话判定于是全从会话行掉进「无归属」桶——账单上看不出钱是谁花的。
    这两件事是**替某个会话干的活**，钱该记在那个会话头上；只有真没有会话
    （后台巡检）时才用自己的名字。

    外层没设 scope、但线程已经 `qq_api.bind_context()` 绑了会话的（跑图台
    后台出图就是这种），也按会话算——`bind_context` 已经说明了「这是谁的」。
    """

    def __init__(self, fallback):
        self.fallback = fallback
        self._prev = None

    def __enter__(self):
        outer = getattr(_local, "tag", None)
        self._prev = outer
        if not outer:
            outer = _bound_key()
        _local.tag = outer or self.fallback
        return self

    def __exit__(self, *exc):
        _local.tag = self._prev
        return False


class scope:
    """上下文管理器：把当前线程的用量归属设为 tag（嵌套时内层生效）。"""

    def __init__(self, tag):
        self.tag = tag
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_local, "tag", None)
        _local.tag = self.tag
        return self

    def __exit__(self, *exc):
        _local.tag = self._prev
        return False


def _bump(slot, hit, miss, output):
    """往一个聚合槽里累一笔（会话维度与模型维度共用同一套口径）。"""
    slot["calls"] = slot.get("calls", 0) + 1
    slot["hit"] = slot.get("hit", 0) + hit
    slot["miss"] = slot.get("miss", 0) + miss
    slot["output"] = slot.get("output", 0) + output


def record(hit, miss, output=0, provider="", model="", elapsed=None,
           kind="", ok=True):
    """记一笔。同时累到「会话」和「provider/model」两个维度，并落一行流水。

    provider/model 传了才建模型维度的账；elapsed 是本次耗时（秒），只进流水。
    """
    global _last_flush
    date = _today()
    hit = int(hit or 0)
    miss = int(miss or 0)
    output = int(output or 0)
    with _lock:
        tag = current_tag()
        day = _daily.setdefault(date, {})
        _bump(day.setdefault(tag, {}), hit, miss, output)
        if provider or model:
            mslot = _by_model.setdefault(date, {}).setdefault(
                model_key(provider, model), {})
            _bump(mslot, hit, miss, output)
        # 顺带更新「这条会话线最近热不热」。在锁内直接写，不走 note_hit_rate
        # ——_lock 是普通 Lock，重入会死锁。
        tot = hit + miss
        if tot > 0:
            _last_hit[tag] = float(hit) / tot
            if len(_last_hit) > _HIT_KEEP:
                for k in list(_last_hit)[:_HIT_KEEP // 2]:
                    _last_hit.pop(k, None)
        _dirty.add(date)
        due = time.time() - _last_flush >= _FLUSH_INTERVAL
    log_call({"date": date, "tag": tag, "kind": kind or "llm",
              "prov": provider, "model": model,
              "hit": hit, "miss": miss, "out": output,
              "ms": int(elapsed * 1000) if elapsed else None, "ok": ok})
    if due:
        flush()


def log_call(entry):
    """追加一行调用流水到 usage/calls-<date>.jsonl。

    entry 里没给的字段用默认值补齐（t=当前时刻、date=今天、tag=当前归属）。
    值为 None 的字段会被丢掉，流水里不写一堆空键。
    """
    date = entry.get("date") or _today()
    e = {"t": time.strftime("%H:%M:%S"), "date": date, "tag": current_tag()}
    # 功能维度（2026-12-02 补）：失败行也要带，否则「谁失败的多」照样看不见。
    # 没设就不写这个键——老格式的账不该凭空多一列 null。
    feat = current_feature()
    if feat:
        e["feat"] = feat
    for k, v in entry.items():
        if v is not None:
            e[k] = v
    try:
        os.makedirs(_usage_dir(), exist_ok=True)
        line = json.dumps(e, ensure_ascii=False)
        with _call_lock:
            with open(_calls_path(date), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except (OSError, TypeError, ValueError) as exc:
        log.warning("调用流水写入失败 %s：%s", _calls_path(date), exc)


def log_fail(provider, model, err, kind="llm"):
    """记一次失败（降级链上被拉黑的那个候选）。

    只记日志的失败等于没记——账单是按「请求数」算的，失败也占一次调用，
    不落流水就永远对不上「账单 N 次 vs 日志 M 次」。
    """
    reason = " ".join(str(err).split())[:120]
    log_call({"kind": kind, "prov": provider, "model": model,
              "ok": False, "err": reason})


def last_hit_rate(tag):
    """某条会话线最近一次调用的命中率（0~1）；没记过返回 None。

    调用方要区分「已知很热」和「不知道」——不知道时应当退回保守行为，
    不能当成 0（那会误触提前压缩）。
    """
    if not tag:
        return None
    with _lock:
        return _last_hit.get(str(tag))


def flush():
    """把内存里攒的用量写盘（原子写：临时文件 + replace）。"""
    global _last_flush
    with _lock:
        dates = list(_dirty)
        _dirty.clear()
        _last_flush = time.time()
        os.makedirs(_usage_dir(), exist_ok=True)
        for date in dates:
            payload = {
                "date": date,
                "sessions": _daily.get(date) or {},
                "by_model": _by_model.get(date) or {},
            }
            path = _usage_path(date)
            tmp = path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=1)
                os.replace(tmp, path)
            except OSError as e:
                log.warning("用量落盘失败 %s：%s", path, e)
                _dirty.add(date)             # 失败的下轮再试


def daily(date=None):
    """读一天的聚合结果（内存优先，落盘文件兜底——供跨进程/重启后查看）。"""
    date = date or _today()
    with _lock:
        data = _daily.get(date)
        if data is not None:
            return {"date": date, "sessions": data,
                    "by_model": _by_model.get(date) or {}}
    try:
        with open(_usage_path(date), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            d.setdefault("sessions", {})
            d.setdefault("by_model", {})
            d.setdefault("date", date)
            return d
    except (OSError, ValueError):
        pass
    return {"date": date, "sessions": {}, "by_model": {}}


def load_all_dates():
    """已有落盘的日期列表（管理页做日期选择用）。

    只认 <date>.json，流水 calls-<date>.jsonl 天然被排除（后缀不同）。
    """
    try:
        return sorted(f[:-5] for f in os.listdir(_usage_dir())
                      if f.endswith(".json"))
    except OSError:
        return []


def _merge_saved(saved, bucket):
    """把磁盘上的一份聚合并进内存（同日重启不能让账劈两半）。"""
    for key, slot in (saved or {}).items():
        cur = bucket.setdefault(key, {})
        for k in ("calls", "hit", "miss", "output"):
            cur[k] = cur.get(k, 0) + int(slot.get(k, 0) or 0)


def _load_from_disk_into_memory():
    """进程启动时把「今天可能已有的半份账」并回内存，避免同日重启把账劈两半。"""
    date = _today()
    saved = daily(date)
    with _lock:
        _merge_saved(saved.get("sessions"), _daily.setdefault(date, {}))
        _merge_saved(saved.get("by_model"), _by_model.setdefault(date, {}))


_load_from_disk_into_memory()
