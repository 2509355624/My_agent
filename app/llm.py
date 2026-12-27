"""
LLM 调用封装（支持多 Provider 动态路由）
"""

import codecs
import json
import logging
import threading
import time
import requests
from app.cancel import is_cancelled
from app.config import (API_URL, API_KEY, MODEL, LLM_PROVIDER,
                        PROVIDERS, OLLAMA_BASE_URL, CONTEXT_BUDGET,
                        LLM_FALLBACK_CHAIN, LLM_REQUEST_TIMEOUT,
                        LLM_FALLBACK_TTL, LLM_RATE_LIMIT_TTL)

# 诊断行一律走 logging，不走 print——原因见 app/logsetup.py 的模块说明：
# print 落 stdout，被重定向/管道接管后是块缓冲，日志会「看起来丢了」。
log = logging.getLogger("llm")

# 跨调用状态（缓存优化用）：记录最近一次请求的 token 用量与命中率。
#
# **按线程各存一份**。QQ 适配层会让多个群在各自线程里并发跑同一轮 LLM，若
# 共用一个字典，A 群刚写进去的 3 万 token 会被 B 群读去判断「我该不该压缩
# 历史」——上下文本来很短的 B 群会被误摘要，而 A 群真正该压的时候又可能读到
# B 群的小数字而漏压。会话之间只有这一点共享状态，隔离掉就没有串号问题了。
_USAGE_LOCAL = threading.local()

_EMPTY_USAGE = {"total_tokens": 0, "hit_tokens": 0, "miss_tokens": 0, "hit_rate": 0.0}

# 出网不走本机系统代理。本机常驻 Clash 类工具会把代理写进注册表，代理进程
# 一旦换端口或被杀，requests 的默认行为就会去连那个没人监听的端口——于是
# 所有 provider 一起 ProxyError，换哪家模型都救不回来（2026-09-26 实撞）。
# 换成直连后 volc / scnet / deepseek 官方全部可达，本地 ollama 更不该走代理。
# 与 qq_api / comfy_src / image_out / model_catalog 同款。
_session = requests.Session()
_session.trust_env = False


def _usage():
    """当前线程的用量记录（首次访问时惰性建一份）。"""
    d = getattr(_USAGE_LOCAL, "d", None)
    if d is None:
        d = dict(_EMPTY_USAGE)
        _USAGE_LOCAL.d = d
    return d


def current_usage():
    """当前线程最近一次 LLM 调用的用量快照（返回拷贝，改不到内部状态）。

    app/memory.trim_history 用它决定该不该压缩历史；agent 循环每轮取一次、
    传给下一轮，这样压缩判断用的始终是「这条会话线自己」的真实用量。
    """
    return dict(_usage())


# ─── 降级链切换事件（2026-10-05）──────────────────────
#
# 一轮对话可能多次调用 LLM（正文、识图、摘要…），每次调用内部又可能因为
# 「上一条私有渠道额度耗尽」而切到链上的下一条。用户要求「切了就通知我
# 一句」——但通知不该由 llm 层发（它拿不到 QQ 会话对象，也不该知道
# qq_api）。所以这里只**记录**事件，由 qq_bot 在轮次末尾取走、统一发。
#
# 按线程存（与 _USAGE_LOCAL 同理）：QQ 侧多个会话各自在线程池里跑，事件
# 不能跨会话串。取用是「取走即清」语义（take_events），避免同一件
# 事被两轮重复播报。
_EVENT_LOCAL = threading.local()


def _events():
    d = getattr(_EVENT_LOCAL, "events", None)
    if d is None:
        d = []
        _EVENT_LOCAL.events = d
    return d


def record_event(kind, **info):
    """记一条链切换事件（线程本地）。kind:
      - "channel_exhausted"：一条私有渠道额度用完，切下一条（info: label/limit）
      - "all_exhausted"：所有私有渠道用完，回落公共链（info: total_limit）
    """
    ev = {"kind": kind}
    ev.update(info)
    _events().append(ev)


def take_events():
    """取走并清空当前线程的事件（取走即清，避免重复播报）。"""
    d = _events()
    out = list(d)
    d.clear()
    return out


# 流式调用的元信息（finish_reason / reasoning 与 content 的字数），同样按线程
# 隔离。agent 循环在「吐空回复」（流正常结束但正文零字）时拿它打诊断日志：
# reasoning 字数大 = 思维链把额度花完了、正文没动笔；finish_reason 能区分
# stop / length 等收尾方式。纯诊断用，不参与任何控制流。
_STREAM_LOCAL = threading.local()


def _stream_meta():
    d = getattr(_STREAM_LOCAL, "meta", None)
    if d is None:
        d = {"finish_reason": None, "reasoning_chars": 0, "content_chars": 0}
        _STREAM_LOCAL.meta = d
    return d


def current_stream_meta():
    """当前线程最近一次流式调用的元信息快照（返回拷贝）。"""
    return dict(_stream_meta())


# 主线程视图，只为兼容既有读取方式（含测试）而保留。多线程场景请改用
# current_usage()，它按线程取，才是准的。
LAST_USAGE = _usage()

# 当前生效的 provider（web 端切换后更新）。默认取 .env 的 LLM_PROVIDER
CURRENT_PROVIDER = LLM_PROVIDER


def get_effective_config(provider=None, model=None, override=None):
    """解析出一次请求要用的 (base_url, model, api_key, provider)

    override（2026-10-05）：一条**用户私有渠道** dict（自带 api_key/base_url/
    vision）。给了它就用它整条覆盖——这是「用户自带 key 玩」的落点：请求带着
    用户自己的 key 出去，账记在他头上。override 里的 provider 只是标签（给
    日志和 vision 判断用），不查 PROVIDERS（因为平台可能不在本机家底表里）。
    """
    if isinstance(override, dict):
        pid = str(override.get("platform") or "").strip().lower()
        return {
            "provider": pid or "custom",
            "base_url": str(override.get("base_url") or ""),
            "model": model or str(override.get("model") or ""),
            "api_key": str(override.get("api_key") or ""),
        }
    provider = (provider or CURRENT_PROVIDER or LLM_PROVIDER).lower()
    if provider not in PROVIDERS:
        provider = LLM_PROVIDER
    cfg = PROVIDERS[provider]
    return {
        "provider": provider,
        "base_url": cfg["base_url"],
        "model": model or cfg["model"],
        "api_key": cfg["api_key"],
    }


def call_llm(messages, timeout=None, provider=None, model=None,
             private_chain=None):
    """调用 LLM，返回回复文本（失败时按降级链依次往下试）。

    - provider: 'volc' / 'doubao' / 'deepseek' / 'scnet' / 'scnet2' / 'mimo' / 'ollama'
    - model: 覆盖该 provider 的默认模型
    - timeout: 单次尝试的超时；不传用 LLM_REQUEST_TIMEOUT
    - private_chain: 用户私有渠道链（见 app.agents.user_llm_channel）。给了它
      就**先花用户自己的额度**，全失败再回落本机公共链。不传 = 老行为。
    兼容旧调用 call_llm(messages)：用当前生效配置。
    """
    timeout = timeout or LLM_REQUEST_TIMEOUT
    targets = _chain_targets(provider, model, private_chain)
    last_err = None
    for i, tgt in enumerate(targets):
        pid, mname = tgt[0], tgt[1]
        override = tgt[2] if len(tgt) > 2 else None
        eff = get_effective_config(pid, mname, override)
        _log_effective(eff, stream=False, attempt=(i + 1, len(targets)))
        body = {"messages": messages, "stream": False, "model": eff["model"]}
        try:
            return _call_provider(eff, body, timeout, channel=override)
        except Exception as e:
            last_err = e
            if override is not None:
                _private_failure(override, pid, mname, e)
            else:
                _mark_dead((pid, mname), _brief(e), ttl=_ttl_for(e))
    raise last_err


def probe_channel(channel, timeout=15):
    """给一条私有渠道发一次**最小**请求，测连通性。返回 (ok, detail, ms)。

    用户 2026-10-05 要求：管理页填好渠道后有个「一键测试连通性」按钮。
    这里就是那个按钮的后端——发一句 "ping"、max_tokens=1，只看能不能
    正常拿到 200 与一条 choices。**不写任何账**（不是真实对话，也不该
    计入用户额度），不碰失效记忆（测失败不代表要用它跑业务）。

    ok=True 时 detail 是一句「通了，模型 xxx，耗时 Nms」；
    ok=False 时 detail 是服务端错误正文（尽量取 error.message）。
    任何异常都吞成 ok=False，绝不让探测把管理页带崩。
    """
    ch = channel if isinstance(channel, dict) else {}
    pid = str(ch.get("platform") or "").strip().lower() or "custom"
    model = str(ch.get("model") or "")
    base = str(ch.get("base_url") or "").rstrip("/")
    if not base:
        from app.config import USER_CHANNEL_PRESETS
        base = str((USER_CHANNEL_PRESETS.get(pid) or {}).get("base_url") or "")
    if not base:
        return False, "没有可用的 base_url", 0
    if pid == "ollama":
        # Ollama 用原生 /api/chat，且不需要 key
        url = base + "/api/chat"
        body = {"model": model, "messages": [{"role": "user", "content": "ping"}],
                "stream": False}
        headers = {"Content-Type": "application/json"}
    else:
        url = base + "/chat/completions"
        body = {"model": model, "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}]}
        headers = {"Authorization": "Bearer " + str(ch.get("api_key") or ""),
                   "Content-Type": "application/json"}
    started = time.monotonic()
    try:
        resp = _session.post(url, json=body, headers=headers, timeout=timeout)
    except Exception as exc:
        return False, "请求失败：%s" % _brief(exc, 120), \
            int((time.monotonic() - started) * 1000)
    ms = int((time.monotonic() - started) * 1000)
    if resp.status_code >= 400:
        detail = _extract_error(resp) or resp.text[:160]
        return False, "HTTP %d：%s" % (resp.status_code, detail), ms
    try:
        data = resp.json()
    except Exception:
        return False, "响应无法解析成 JSON", ms
    if not isinstance(data, dict):
        return False, "响应不是预期的 JSON 对象", ms
    # ollama 与 OpenAI 兼容两种返回形状都认
    ok = bool(data.get("choices") or data.get("message"))
    if not ok:
        return False, "响应里没有 choices（多半模型名不对）", ms
    return True, "通了（模型 %s，%dms）" % (model or "?", ms), ms


def _extract_error(resp):
    """从失败响应里取出服务端返回的错误正文（优先 error.message）"""
    try:
        d = resp.json()
    except Exception:
        d = {}
    msg = d.get("error") or d.get("message") or d.get("detail") or ""
    if isinstance(msg, dict):
        msg = msg.get("message") or msg.get("code") or str(msg)
    if not msg:
        return ""
    return str(msg)


def _raise_with_detail(resp):
    detail = _extract_error(resp)
    note = ""
    if resp.status_code == 404:
        note = "（404：一般表示 model 的接入点ID/模型ID 未被该 API Key 开通或不存在。火山引擎请填控制台里的 ep-xxxx 接入点ID，或改为已开通的模型ID）"
    msg = f"LLM 请求失败 HTTP {resp.status_code} {resp.reason} @{resp.request.url}"
    if detail:
        msg += f" | {detail}"
    if note:
        msg += note
    raise RuntimeError(msg)


def _record_usage(usage, elapsed=None, provider="", model="", channel=None):
    """把一次响应的 usage 折算成命中率写入**当前线程**的用量记录（流式/非流式共用口径）。

    - 火山/DeepSeek 口径：prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - OpenAI 口径兜底：prompt_tokens_details.cached_tokens
    流式下多数服务端只在末帧带 usage，且需要在请求里声明
    stream_options.include_usage。
    同时归账到 app/usage 的每日统计（归属 = 当前线程的 usage.scope）。

    channel（2026-10-05）：非 None 时表示这次调用花的是**用户私有渠道**
    （一条 override dict）。除上面的按天账外，再往 app.channel_quota 记一笔
    **按渠道累计**的账——那是判「这条渠道额度还剩多少」的依据（额度是用户
    充的一次性总额，跨天不重置）。两条账各自独立、互不影响。
    """
    if not usage:
        return
    hit = usage.get("prompt_cache_hit_tokens")
    miss = usage.get("prompt_cache_miss_tokens")
    if hit is None:
        details = usage.get("prompt_tokens_details") or {}
        hit = details.get("cached_tokens", 0)
        miss = (usage.get("prompt_tokens") or 0) - (hit or 0)
    total = (hit or 0) + (miss or 0)
    if total <= 0:
        return
    out = int(usage.get("completion_tokens") or 0)
    rate = (hit or 0) / total
    u = _usage()                     # 写当前线程那一份，不与其他会话互串
    u["total_tokens"] = total
    u["hit_tokens"] = hit or 0
    u["miss_tokens"] = miss or 0
    u["hit_rate"] = rate

    tail = f"  {elapsed:.1f}s" if elapsed is not None else ""
    # 两个标记，用来解释「这一轮为什么这么贵」：
    #   尾巴≈N  —— 状态栏 + extra_context 挂在消息数组末尾，每轮必 miss，
    #              它就是命中率的天花板（命中率 ≈ 1 − 尾巴/prompt）。
    #   ⚠冷调用 —— 命中 <50%，多半是压缩重写了历史或被服务端驱逐，前缀整个作废。
    # 没有这两项时，日志里只能看到一个孤零零的百分比，看不出钱花在哪。
    mark = ""
    try:
        from app import usage as usage_stats
        _n = usage_stats.current_tail()
        if _n:
            mark += "  尾巴≈%d" % _n
    except Exception:                # 标记失败不能影响主链路
        pass
    if rate < 0.5:
        mark += "  ⚠冷调用"
    # hit / miss 服务端可能回成 null（hfapi 偶发），%d 吃到 None 会抛
    # TypeError；logging 自己吞掉异常、往 stderr 刷 traceback，不影响记账，
    # 但日志里那一整条 [cache] 行就没了。统一按 0 兜底再交给格式化。
    log.info("[cache] 命中 %d / %d tokens = %.1f%% (未命中 %d)%s%s",
             hit or 0, total, rate * 100, miss or 0, tail, mark)

    try:
        from app import usage as usage_stats
        usage_stats.record(hit or 0, miss or 0, output=out,
                           provider=provider, model=model)
    except Exception:                # 统计挂了不能影响主链路
        pass

    if channel is not None:
        # 私有渠道：再记一笔「按渠道累计」的账（hit+miss+output = 这次真正
        # 消耗的 token 总量）。额度判断按这个总量的口径走。
        try:
            from app import channel_quota
            channel_quota.add_usage(
                channel.get("platform"), channel.get("model"),
                channel.get("api_key"), (hit or 0) + (miss or 0) + out)
        except Exception:            # 记账失败绝不能影响主链路
            log.exception("私有渠道用量记账失败")


def _log_effective(eff, stream, attempt=None):
    """每次真实请求打一行用了谁——管理页切了模型之后，这里就是「实际生效」的
    唯一铁证（配置链路对不对，看这行比看后台展示准）。

    两个入口都要打：call_llm（摘要/接话判断）走 _call_provider，主对话走
    call_llm_stream，后者不经过 _call_provider——只打一处会让主对话全程无声。

    attempt=(第几次, 共几次) 时带上序号，降级切换在日志里一眼可见：
    `[llm] volc / deepseek-v4-flash stream [1/3]` 后面紧跟一行 `[2/3]`，
    就说明主模型失败、已经切到备胎了。识图（app/vision.py）也打同一前缀，
    所以 grep 一下 "[llm]" 就能捞到本进程的**全部**模型调用。

    时间戳交给 logging 的 asctime，别再自己拼一份。
    """
    tag = "stream" if stream else "sync"
    if attempt:
        tag += " [%d/%d]" % attempt
    log.info("[llm] %s / %s %s", eff["provider"], eff["model"], tag)


# ─── 候选链与失效记忆 ────────────────────────────────
# 某个候选失败后短期不再试它，省掉「每条消息都先白撞一次」的等待。跨线程
# 共享（同一个模型对所有会话都是坏的），所以不能像 _USAGE_LOCAL 那样按线程
# 分开存。到期自动恢复，额度充值/服务恢复后不用重启。
_DEAD = {}
_DEAD_LOCK = threading.Lock()


def parse_chain(text):
    """解析 "provider:model,provider2:model2" → [(provider, model), ...]。

    容忍空格、空项、只写 provider（用它的默认模型）；未知 provider 直接丢
    （写错了就当作没这一项，总比把请求发给一个不存在的地址好）。
    """
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        pid, _, mname = part.partition(":")
        pid = pid.strip().lower()
        cfg = PROVIDERS.get(pid)
        if not cfg:
            continue
        out.append((pid, mname.strip() or cfg["model"]))
    return out


def _brief(err, limit=60):
    """错误信息压成一行，够写进日志和拉黑理由就行。"""
    text = " ".join(str(err).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _ttl_for(err):
    """这个失败该拉黑多久：429（频率/额度到顶）→ 24 小时，其余用默认 TTL。

    429 不是「这条请求失败」，是「这家这一阵都不给了」——免费额度按天重置，
    600 秒后重试纯属白撞。拉黑一整天，让降级链直接把请求交给还能用的模型。
    其余失败（网络抖动、模型退役）保持短 TTL，到期自愈，不用重启。
    """
    if "429" in str(err):
        return LLM_RATE_LIMIT_TTL
    return LLM_FALLBACK_TTL


# 用户私有渠道的失效记忆：{(平台, 模型, key尾部): 到期时间}。
#
# 跟 _DEAD 分开存，理由：_DEAD 是「本机这些家底坏了」的名单，是**跨用户共享**
# 的（同一个本机模型对所有会话都是好的/坏的）；而私有渠道的失效是**某个用户
# 自己的 key** 的问题——他的额度用完不代表本机家底坏了，写进 _DEAD 会误伤
# 所有其他会话。用 key 尾部做区分，保证同一平台的不同用户互不干扰。
#
# 到期自动恢复（用户充值后不用重启/改配置）。
_PRIVATE_DEAD = {}
_PRIVATE_DEAD_LOCK = threading.Lock()


def _priv_key(override, pid, model):
    """私有渠道的失效键：平台 + 模型 + key 尾部六位（区分同平台的不同 key）。"""
    k = str((override or {}).get("api_key") or "")
    return (pid, model, k[-6:])


def _priv_mark_dead(key, reason, ttl=None):
    ttl = LLM_FALLBACK_TTL if ttl is None else ttl
    with _PRIVATE_DEAD_LOCK:
        _PRIVATE_DEAD[key] = time.time() + ttl
    log.info("[chain] 私有 %s / %s 暂时跳过 %.0fs（%s）", key[0], key[1], ttl, reason)


def _priv_alive(key):
    with _PRIVATE_DEAD_LOCK:
        return _PRIVATE_DEAD.get(key, 0) <= time.time()


def _private_failure(override, pid, model, err):
    """一条私有渠道调用失败时的统一处理。

    分两种情况（2026-10-05 用户要求「额度用完默认拉黑一个小时」）：
    - 额度耗尽（本地账本显示已用满 token_limit）→ 用 EXHAUST_TTL（默认 3600 秒）
      拉黑。这是确定性的、不是抖动，短 TTL 只会每轮白撞一次报错。
    - 其它失败（429/网络）→ 走 _ttl_for 的通用判定（429 24h、其余 600s）。

    通知事件不在这里发——这里在 llm 层，拿不到 QQ 会话对象。本函数只把
    「哪条渠道因何失效」记进日志；切链的通知由 qq_bot 在轮次末尾统一发。
    """
    from app import channel_quota
    try:
        limit = override.get("token_limit")
        exhausted = channel_quota.is_exhausted(
            pid, model, override.get("api_key"), limit)
    except Exception:
        exhausted = False
    if exhausted:
        _priv_mark_dead(_priv_key(override, pid, model),
                        "额度已耗尽", ttl=channel_quota.EXHAUST_TTL)
    else:
        _priv_mark_dead(_priv_key(override, pid, model), _brief(err),
                        ttl=_ttl_for(err))


def _mark_dead(key, reason, ttl=None):
    """把这个候选拉黑一段时间。失败是常态（额度用完、模型退役），只记日志。"""
    ttl = LLM_FALLBACK_TTL if ttl is None else ttl
    with _DEAD_LOCK:
        _DEAD[key] = time.time() + ttl
    log.info("[chain] %s / %s 拉黑 %.0fs（%s）", key[0], key[1], ttl, reason)


def reset_chain_state():
    """清空失效记忆（测试用，也可在管理页做「立刻重试主模型」）。"""
    with _DEAD_LOCK:
        _DEAD.clear()
    with _PRIVATE_DEAD_LOCK:
        _PRIVATE_DEAD.clear()
    with _NOTIFIED_LOCK:
        _NOTIFIED.clear()
    _EVENT_LOCAL.events = []


def candidates(provider=None, model=None):
    """本次请求依次尝试的 (provider, model) 列表。

    链头是调用方指定的那个（agent 配置 / 管理页选择），后面接降级链里其余
    项，重复的去掉——所以管理页手动切换依然优先，链只负责兜底。

    已被拉黑的直接跳过（省掉「每条消息都先白撞一次」的等待）；如果全都被拉黑
    了就照原样全试一遍：「全都不可用」意味着情况变了（比如额度刚到账），
    直接报错不如重试一轮。
    """
    head = None
    pid = (provider or "").strip().lower()
    if pid in PROVIDERS:
        head = (pid, (model or "").strip() or PROVIDERS[pid]["model"])

    seen, ordered = set(), []
    for item in ([head] if head else []) + parse_chain(LLM_FALLBACK_CHAIN):
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    if not ordered:
        return []

    now = time.time()
    alive = [c for c in ordered if _DEAD.get(c, 0) <= now]
    return alive or ordered


def _chain_targets(provider, model, private_chain=None):
    """把候选列表兜到「至少有一个」——链关掉且调用方也没指定时，仍按老路走
    get_effective_config 的默认 provider。

    private_chain（2026-10-05）：用户私有渠道链（app.agents.user_llm_channel
    的产物）。给了它就把私有候选**排在公共候选之前**——先花用户自己的额度，
    全用尽了才动本机的公共链。私有链为空 = 行为与从前完全一致。

    两道剔除（2026-10-05 加 token 上限后）：一条私有渠道被跳过，可能是
    (a) 已被失效记忆拉黑（额度耗尽拉黑一小时 / 429 拉黑一天 / 其余 600s），
    或 (b) 本地账本显示它**已经用满 token 上限**。两种都整个丢掉，
    直接走后面的候选——这正是「用完一个自动切下一个」的落点。
    """
    priv = _private_targets(private_chain)
    all_priv = list(priv)
    # 已被私有失效记忆拉黑、或本地账本已判耗尽的，直接**整个丢掉**（不是
    # 「留一个硬试」）：用户 key 用尽的典型失败是 429，重试它每轮都要白等
    # 一次超时，而公共链就在后面等着——「全用完就回落公共链」是用户拍板的
    # 兜底策略，这里必须让位。TTL 到期自动恢复（用户充了值就又能用）。
    if priv:
        priv = [t for t in priv if _priv_usable(t)]
    if all_priv:
        _emit_switch_events(all_priv, priv)
    pub = candidates(provider, model)
    if priv:
        # 私有项去重后接上公共项；公共项里与私有同 (provider, model) 的会被
        # 去掉——避免「用户自带 key 跑失败 → 又拿本机 key 重试同一个模型」，
        # 那种重试大概率同样失败，白等一轮。
        ordered, seen = [], set()
        for item in priv + pub:
            key = item[:2]           # (pid, model)
            if key in seen:
                continue
            seen.add(key)
            ordered.append(item)
        return ordered
    if pub:
        return pub
    eff = get_effective_config(provider, model)
    return [(eff["provider"], eff["model"])]


# 已经播报过「耗尽」的渠道键，避免每轮重复通知同一件事。
# key = (label, 上限万) 之类能代表「这条渠道」的东西，进程内有效即可——
# 重启后重播一次无伤大雅（用户至多看到一次重复）。
_NOTIFIED = set()
_NOTIFIED_LOCK = threading.Lock()


def _emit_switch_events(before, after):
    """对比「剔除前 / 剔除后」的私有链，决定要不要发切换通知。

    before/after 都是 [(pid, model, override), ...]。被剔除的每一条，如果是
    **因为额度耗尽**（不是单纯 429 拉黑），且还没播报过，就记一条
    "channel_exhausted" 事件。全部被剔除（after 为空）再补一条
    "all_exhausted"（汇总所有渠道的上限万数）。

    只记录、不发送——发送在 qq_bot（见 record_event 的模块注释）。
    """
    after_keys = {_priv_key(t[2], t[0], t[1]) for t in after}
    dropped = [t for t in before if _priv_key(t[2], t[0], t[1]) not in after_keys]
    if not dropped:
        return
    try:
        from app import channel_quota
    except Exception:
        return
    exhausted = []
    for t in dropped:
        ch, pid, model = t[2], t[0], t[1]
        try:
            if channel_quota.is_exhausted(pid, model, ch.get("api_key"),
                                          ch.get("token_limit")):
                exhausted.append(t)
        except Exception:
            continue
    if not exhausted:
        return
    for t in exhausted:
        ch = t[2]
        label = "%s / %s" % (t[0], t[1])
        limit = ch.get("token_limit") or 0
        nk = (label, limit)
        with _NOTIFIED_LOCK:
            if nk in _NOTIFIED:
                continue
            _NOTIFIED.add(nk)
        record_event("channel_exhausted", label=label,
                     limit_wan=limit // 10000)
        log.info("[chain] 私有渠道额度耗尽：%s（上限 %d 万 token）", label,
                 limit // 10000)
    # 全部私有渠道都不可用了 → 回落公共链，也要通知一句
    if before and not after:
        total_wan = sum((t[2].get("token_limit") or 0) // 10000 for t in before)
        nk = ("__all__", total_wan)
        with _NOTIFIED_LOCK:
            if nk not in _NOTIFIED:
                _NOTIFIED.add(nk)
                record_event("all_exhausted", total_wan=total_wan)
                log.info("[chain] 全部私有渠道耗尽（共 %d 万），回落公共链",
                         total_wan)


def _priv_usable(tgt):
    """一条私有候选现在还能不能试：未被拉黑 且 额度没耗尽。"""
    ch, pid, model = tgt[2], tgt[0], tgt[1]
    if not _priv_alive(_priv_key(ch, pid, model)):
        return False
    try:
        from app import channel_quota
        if channel_quota.is_exhausted(pid, model, ch.get("api_key"),
                                      ch.get("token_limit")):
            return False
    except Exception:                # 账本读挂了就当没耗尽，让请求照常走
        pass
    return True


def _private_targets(private_chain):
    """把用户私有渠道链转成候选元组列表 [(pid, model, override), ...]。

    用三元组而非二元组，是为了跟公共候选（二元组）区分标记——见
    candidates()/get_effective_config 的 override 参数。

    **私有候选不参与公共的失效记忆 _DEAD**：那是「本机这些家底坏了」的名单，
    用户自己 key 的额度耗尽不该写进本机名单（换了别的用户、或他充了值，
    结论都不同）。私有链自己的失败记录见 _PRIVATE_DEAD。
    """
    out = []
    for ch in (private_chain or []):
        if not isinstance(ch, dict):
            continue
        pid = str(ch.get("platform") or "").strip().lower()
        model = str(ch.get("model") or "").strip()
        if not pid or not model:
            continue
        out.append((pid, model, ch))
    return out


def _call_provider(eff, body, timeout, channel=None):
    """按 provider 分派请求。返回回复文本（用了谁由调用方打日志）。

    channel：非 None = 这次走的是用户私有渠道（override dict）。透传给
    _record_usage，让私有调用额外汇总到 app.channel_quota（额度判断用）。
    """
    if eff["provider"] == "ollama":
        return _call_ollama(eff["base_url"], body, timeout)

    # 豆包系默认带思考，摘要/判断这类同步调用不需要，显式关掉换速度。
    # deepseek 系不加（默认就是关的，加 enabled 反而让摘要慢下来）。
    if eff["provider"] in _EXTRA_FIELDS_PROVIDERS:
        t = _thinking_type(eff["provider"], eff["model"])
        if t == "disabled":
            body["thinking"] = {"type": "disabled"}

    url = eff["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + eff["api_key"],
        "Content-Type": "application/json",
    }
    resp = _session.post(url, json=body, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        _raise_with_detail(resp)
    data = resp.json()

    _record_usage(data.get("usage"), resp.elapsed.total_seconds(),
                  provider=eff["provider"], model=eff["model"],
                  channel=channel)

    message = (data.get("choices") or [{}])[0].get("message") or {}
    return message.get("content") or ""


def _call_ollama(base_url, body, timeout):
    """Ollama 原生 /api/chat 接口（OpenAI 兼容的 send 字段）"""
    url = base_url.rstrip("/") + "/api/chat"
    ollama_body = {
        "model": body.get("model"),
        "messages": body.get("messages", []),
        "stream": False,
    }
    resp = _session.post(url, json=ollama_body, timeout=timeout)
    if resp.status_code >= 400:
        _raise_with_detail(resp)
    data = resp.json()
    return data["message"]["content"]


# ─── 流式（SSE）──────────────────────────────────────
# thinking / stream_options 这两个扩展字段只在火山方舟侧确认支持；DeepSeek
# 官方的思考能力由模型自身决定，塞未知字段可能被判 400。所以按 provider
# 白名单下发，并在真撞上 400 时降级重试一次。
#
# hfapi（2026-10-29 接入）实测两个字段都收：带 `thinking` + `stream_options`
# 打流式，200 且末帧回 usage。它必须进来——不进的话流式调用拿不到 usage，
# memory.py 的压缩判断就只能靠估算。
_EXTRA_FIELDS_PROVIDERS = ("volc", "doubao", "hfapi")


def _thinking_type(provider, model):
    """火山系 / hfapi 网关模型 thinking 字段的取值（None = 不带这个字段）。

    - deepseek 系（火山托管 / hfapi 网关）：默认关思维链，必须显式 enabled
      才有思考。hfapi 上的 `deepseek-v4.1-flash` 是 always_thinking（关不掉），
      发 enabled 与不发效果一样，实测都 200。
    - 豆包系：默认就带思考，聊天场景要快，显式 disabled 压掉
      （2026-09-27 用户实测「太慢了」）。
    - 其他（glm 等）：字段习惯没验证过，不带，走模型默认。
    """
    name = (model or "").lower()
    if "deepseek" in name:
        return "enabled"
    if "doubao" in name or provider == "doubao":
        return "disabled"
    return None


def _build_stream_body(eff, messages, extras=True):
    """构造流式请求体。extras=False 时只带最保守的字段（400 降级重试用）。"""
    body = {"messages": messages, "stream": True, "model": eff["model"]}
    if extras and eff["provider"] in _EXTRA_FIELDS_PROVIDERS:
        # 火山多个 DeepSeek 版本默认关闭思维链，必须显式开启；
        # 豆包相反——默认带思考，显式关掉换速度
        t = _thinking_type(eff["provider"], eff["model"])
        if t:
            body["thinking"] = {"type": t}
        # 末帧回传 usage，否则缓存命中统计在流式下会断掉
        body["stream_options"] = {"include_usage": True}
    return body


def _iter_sse_lines(resp):
    """把 SSE 响应切成行。

    用增量解码器按 UTF-8 解码：SSE 响应头常不带 charset，交给 requests 猜
    编码容易把中文解成乱码；而 HTTP 分块又可能把一个多字节汉字劈成两半，
    所以必须用 incremental decoder 而不是逐块 decode。
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    for chunk in resp.iter_content(chunk_size=None):
        if not chunk:
            continue
        buf += decoder.decode(chunk)
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            yield line
    buf += decoder.decode(b"", final=True)
    if buf:
        yield buf


def _parse_sse_line(line, provider="", model="", channel=None):
    """解析一行 SSE，返回 [(kind, text)]，kind ∈ {"reasoning", "content"}。

    非 data 行、坏 JSON、空 delta、[DONE] 一律返回空列表——流里出现噪声
    不应该中断整次回答。

    channel（2026-10-05）：非 None = 这次流式调用走的是用户私有渠道；
    末帧带 usage 时透传给 _record_usage，额外汇总到 app.channel_quota。
    """
    line = (line or "").strip()
    if not line or not line.startswith("data:"):
        return []
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return []
    try:
        chunk = json.loads(payload)
    except json.JSONDecodeError:
        return []
    if not isinstance(chunk, dict):
        return []
    _record_usage(chunk.get("usage"), provider=provider, model=model,
                  channel=channel)

    meta = _stream_meta()
    out = []
    for choice in chunk.get("choices") or []:
        if choice.get("finish_reason"):
            meta["finish_reason"] = choice["finish_reason"]
        delta = choice.get("delta") or {}
        # 思考内容在前，正文在后（同一帧里可能同时有，保持这个顺序）
        if delta.get("reasoning_content"):
            meta["reasoning_chars"] += len(delta["reasoning_content"])
            out.append(("reasoning", delta["reasoning_content"]))
        if delta.get("content"):
            meta["content_chars"] += len(delta["content"])
            out.append(("content", delta["content"]))
    return out


def _stream_once(eff, messages, timeout, cancel_event, channel=None):
    """对固定的 (provider, model) 发一次流式请求，逐块产出 (kind, text)。

    channel：非 None = 用户私有渠道，透传到 _parse_sse_line 做按渠道记账。
    """
    if eff["provider"] == "ollama":
        yield "content", _call_ollama(
            eff["base_url"], {"model": eff["model"], "messages": messages}, timeout)
        return

    url = eff["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + eff["api_key"],
        "Content-Type": "application/json",
    }
    resp = _session.post(url, json=_build_stream_body(eff, messages, True),
                         headers=headers, timeout=timeout, stream=True)
    if resp.status_code == 400:
        # 有的模型不认 thinking / stream_options，去掉扩展字段重试一次
        resp.close()
        resp = _session.post(url, json=_build_stream_body(eff, messages, False),
                             headers=headers, timeout=timeout, stream=True)
    if resp.status_code >= 400:
        _raise_with_detail(resp)

    try:
        for line in _iter_sse_lines(resp):
            # 逐块检查取消信号。用 return 而非抛异常结束：finally 里的
            # resp.close() 会断开上游，未生成的 token 不再产生也不再计费。
            if is_cancelled(cancel_event):
                return
            for kind, text in _parse_sse_line(line, eff["provider"],
                                              eff["model"], channel=channel):
                yield kind, text
    finally:
        resp.close()


def call_llm_stream(messages, timeout=None, provider=None, model=None,
                    cancel_event=None, private_chain=None):
    """流式调用 LLM，逐块产出 (kind, text)；失败时按降级链依次往下试。

    kind 只有两种：
      - "reasoning"：思考内容，**仅供展示，绝不能写回 messages**——
        模型侧要求思考内容不参与后续上下文，写回去还会毒化前缀缓存。
      - "content"：正文增量。

    cancel_event: 可选，threading.Event。置位即停止读取并关闭上游连接。
      **这是用户点「停止」后唯一能立刻生效的位置**——被中断时模型往往正在
      长篇思考，早一步断开就少生成一批 token（也就少计费）。半截正文由
      agent 循环按"已收到多少算多少"落盘，这里不负责收尾。

    换模型的边界是「正文」：一旦已经产出过 content 再失败，就不再往下切，
    直接把异常抛给上层——换个模型重来会让用户看到两段接不上的话。思考内容
    （reasoning）不算开工，它只是展示，切了重想不影响正确性。用户点了停止
    也不再尝试下一个（没人等着看，没必要花这笔钱）。

    private_chain（2026-10-05）：用户私有渠道链。给了它就先花用户自己 key 的
    额度，全失败再回落本机公共链（用户拍板：兜底体验优先于省钱）。

    Ollama 走非流式，整体作为单个 content 块产出（行为与 call_llm 一致），
    该分支无法中断。
    timeout 在流式下是"两次数据块之间的最大间隔"，而非整次响应上限。
    """
    timeout = timeout or LLM_REQUEST_TIMEOUT
    # 元信息按「一次 call_llm_stream」清零：降级链换模型重试后，读到的是
    # 最后一次（也就是最终成功那次）的数字，正是诊断想要的口径。
    _stream_meta().update(finish_reason=None, reasoning_chars=0, content_chars=0)
    targets = _chain_targets(provider, model, private_chain)
    last_err = None
    for i, tgt in enumerate(targets):
        if is_cancelled(cancel_event):
            return
        pid, mname = tgt[0], tgt[1]
        override = tgt[2] if len(tgt) > 2 else None
        eff = get_effective_config(pid, mname, override)
        _log_effective(eff, stream=True, attempt=(i + 1, len(targets)))
        spoke = False
        try:
            for kind, text in _stream_once(eff, messages, timeout, cancel_event,
                                           channel=override):
                if kind == "content":
                    spoke = True
                yield kind, text
            return
        except Exception as e:
            if spoke:
                raise
            last_err = e
            if override is not None:
                _private_failure(override, pid, mname, e)
            else:
                _mark_dead((pid, mname), _brief(e), ttl=_ttl_for(e))
    raise last_err
