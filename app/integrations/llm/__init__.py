"""
LLM 调用封装（支持多 Provider 动态路由）
"""

import codecs
import json
import logging
import os
import re
import threading
import time
import requests
from app.core.cancel import is_cancelled
from app.core.config.llm import (API_URL, API_KEY, MODEL, LLM_PROVIDER,
                                 PERSONA_PROVIDER, PERSONA_MODEL,
                                 PERSONA_PUBLIC_LABEL,
                                 PROVIDERS, OLLAMA_BASE_URL,
                                 LLM_FALLBACK_CHAIN, LLM_REQUEST_TIMEOUT,
                                 LLM_JUDGE_TIMEOUT,
                                 LLM_FALLBACK_TTL, LLM_RATE_LIMIT_TTL,
                                 LLM_CONCURRENCY_TTL, provider_vision,
                                 LLM_RETRY_TIMES, LLM_RETRY_DELAY, LLM_RETRY_BUDGET,
                                 get_llm_settings)

# 诊断行一律走 logging，不走 print——原因见 app/logsetup.py 的模块说明：
# print 落 stdout，被重定向/管道接管后是块缓冲，日志会「看起来丢了」。
log = logging.getLogger("llm")

# 页面/日志上「公共免费那家」显示成什么。只有展示用途：模型换了、名字没跟着
# 换，玩家看到的就还是旧模型名（2026-11-24 用户：「v4p 现在用不了」）。
PUBLIC_LABEL = PERSONA_PUBLIC_LABEL or "公用中转站"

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


def _settings():
    """每次请求读一次生效设置；管理页改 runtime_settings.json 后热生效。

    模块级常量仍保留为默认值，既兼容旧测试的 mock，也保证 runtime 文件坏掉
    时不会把请求打挂。runtime 里有同名键时以 runtime 为准。
    """
    try:
        settings = get_llm_settings()
        from app.core.config import runtime
        patch = runtime.load()
    except Exception:                       # pragma: no cover - 配置层兜底
        patch = {}
        settings = {
            "provider": LLM_PROVIDER,
            "fallback_chain": LLM_FALLBACK_CHAIN,
            "request_timeout": LLM_REQUEST_TIMEOUT,
            "judge_timeout": LLM_JUDGE_TIMEOUT,
            "fallback_ttl": LLM_FALLBACK_TTL,
            "rate_limit_ttl": LLM_RATE_LIMIT_TTL,
            "concurrency_ttl": LLM_CONCURRENCY_TTL,
            "retry_times": LLM_RETRY_TIMES,
            "retry_delay": LLM_RETRY_DELAY,
            "retry_budget": LLM_RETRY_BUDGET,
        }

    # 旧测试/旧代码会直接 mock 本模块常量；runtime 没写的项就认这些默认值。
    for key, field, default in (
        ("LLM_PROVIDER", "provider", LLM_PROVIDER),
        ("LLM_FALLBACK_CHAIN", "fallback_chain", LLM_FALLBACK_CHAIN),
        ("LLM_REQUEST_TIMEOUT", "request_timeout", LLM_REQUEST_TIMEOUT),
        ("LLM_JUDGE_TIMEOUT", "judge_timeout", LLM_JUDGE_TIMEOUT),
        ("LLM_FALLBACK_TTL", "fallback_ttl", LLM_FALLBACK_TTL),
        ("LLM_RATE_LIMIT_TTL", "rate_limit_ttl", LLM_RATE_LIMIT_TTL),
        ("LLM_CONCURRENCY_TTL", "concurrency_ttl", LLM_CONCURRENCY_TTL),
        ("LLM_RETRY_TIMES", "retry_times", LLM_RETRY_TIMES),
        ("LLM_RETRY_DELAY", "retry_delay", LLM_RETRY_DELAY),
        ("LLM_RETRY_BUDGET", "retry_budget", LLM_RETRY_BUDGET),
    ):
        if key not in patch:
            settings[field] = default
    return settings


# ─── 请求级自定义模型（2026-11-05 建 / 11-09 改成降级链）──────
# 网页端「自定义模型」：玩家自己的 OpenAI 兼容接口（base_url + model +
# api_key）只存在**浏览器 localStorage**，每轮聊天随请求体带给后端，这里
# 临时挂到当前线程（Flask 一请求一线程，threading.local 正好圈住一轮内部
# 的主回复 + 好感打分 + 小记压缩全部调用），请求结束由 persona_api 在
# finally 里摘掉。key 不落盘、不进 .env、不进任何会话状态。
#
# 2026-11-09 口径翻转：这些模型**不再是「整轮换人」，而是降级链的第二段**。
# 扮演链路永远是「① 公用中转站 V4 Pro（链头，免费）→ ② 玩家自定义模型
# （按列表顺序）」。中转站连不上时**不原地重试**，直接降级（2026-11-18
# 用户要求：连不上重试 3 次纯浪费时间）；只有 5xx / 读超时才在同一家短重试。
# 全局 LLM_FALLBACK_CHAIN（第一项就是付费的官方 DeepSeek）**不接在扮演链路
# 后面**——中转站闭站时不能让站主掏钱。玩家没配自定义模型 = 链尾空，全失败
# 就报错并让前端弹窗引导。
# 玩家没配自定义模型 = 链尾空，全失败就报错并让前端弹窗引导。
_PERSONA_CUSTOM_PID = "__persona_custom__"   # 只在 candidates() 里出现的伪 provider
_custom_ctx = threading.local()


class PersonaChainExhausted(RuntimeError):
    """扮演链路（中转站 + 玩家自定义模型）全挂，交给前端弹窗引导。

    单独立一个类型，是为了 persona_api 能精确认出来：不能把所有异常都包装成
    「中转站挂了」，游戏逻辑里的 KeyError / TypeError 必须照旧暴露成 500。
    """

    def __init__(self, message, has_custom=False):
        super().__init__(message)
        self.has_custom = bool(has_custom)


def _normalize_customs(cfg):
    """→ 有序、可用的自定义模型列表。兼容老前端的单条 dict。"""
    if isinstance(cfg, dict) and "models" in cfg:
        cfg = cfg.get("models")
    if isinstance(cfg, dict):
        cfg = [cfg]
    if not isinstance(cfg, list):
        return []
    out = []
    for m in cfg:
        if not isinstance(m, dict):
            continue
        base = str(m.get("base_url") or "").strip().rstrip("/")
        key = str(m.get("api_key") or "").strip()
        name = str(m.get("model") or "").strip()
        if not (base.startswith(("http://", "https://")) and key and name):
            continue
        out.append({"base_url": base, "model": name, "api_key": key,
                    "label": str(m.get("label") or "").strip()[:60]})
    return out


def set_custom_override(cfg, paid_after=False, force_model=None):
    """挂上 / 摘掉当前线程的「扮演降级链」。

    cfg=None 才摘除；传空列表 [] 表示「这是扮演请求、但玩家没配自定义模型」——
    这个状态也要记住，否则 candidates() 会把付费的全局链又接回来。

    paid_after（2026-11-10）：玩家把自定义模型拖到付费模型前面时为真——
    降级链里自定义段排在付费段之前。
    force_model（2026-11-10）：前端「本轮用 X」令牌，把指定模型提到链头、
    失败仍回落降级链；后台提炼线程一律不传（None），不会误强制。
    """
    if cfg is None:
        _custom_ctx.models = []
        _custom_ctx.active = False
        _custom_ctx.paid_after = False
        _custom_ctx.force_model = None
        # ⚠️ `used` 故意不清：persona_api 的 `finally` 会调到这里，而
        # after_request 还要读它给「当前模型」按钮回包。下一次扮演请求
        # 一进来（下面的分支）就会把它重置，不会串到别的玩家。
        return
    _custom_ctx.models = _normalize_customs(cfg)
    _custom_ctx.active = True
    _custom_ctx.used = None
    _custom_ctx.paid_after = bool(paid_after)
    _custom_ctx.force_model = _normalize_force(force_model)


def _normalize_force(token):
    """把前端传来的「本轮用 X」令牌归一成内部形态。

    支持：public/free/relay/v4pro（公用 V4 Pro）、paid/vip/balance/代充
    （代充付费）、custom:<i>（第 i 条自定义模型）。其它一律返回 None（不强制）。
    """
    if not token:
        return None
    t = str(token).strip().lower()
    if t in ("public", "free", "relay", "v4pro"):
        return ("public",)
    if t in ("paid", "vip", "balance", "代充"):
        return ("paid",)
    if t.startswith("custom:") or t.startswith("c:"):
        try:
            return ("custom", int(t.split(":", 1)[1]))
        except (ValueError, IndexError):
            return None
    return None


def _resolve_force_candidate():
    """把「本轮强制模型」令牌解析成 (provider, model)；解析不出 / 不可用返回 None。"""
    f = getattr(_custom_ctx, "force_model", None)
    if not f:
        return None
    if f[0] == "public":
        # 公用模型就是「链头」，直接用配置里的 provider/model（2026-11-24）。
        # 以前这里拼的是 PERSONA_MODEL，模型名一换、玩家本地还存着旧名字时，
        # 点「本轮用公用」会拿一个服务端不认的模型名去请求——症状是「公用/
        # 这个按钮点了就报错」。链头值只有一处真源，不该再从这里拼。
        if PERSONA_PROVIDER:
            return (PERSONA_PROVIDER, PERSONA_MODEL or "")
        return None
    if f[0] == "paid":
        try:
            from app.features.persona import billing as persona_billing
            if persona_billing.paid_enabled():
                return persona_billing.paid_target()
        except Exception:
            return None
        return None
    if f[0] == "custom":
        customs = persona_customs()
        i = f[1]
        if 0 <= i < len(customs):
            return (_PERSONA_CUSTOM_PID, str(i))
        return None
    return None


def _custom_active():
    """当前线程的自定义模型列表；没挂 / 空列表返回 None。"""
    if not getattr(_custom_ctx, "active", False):
        return None
    models = getattr(_custom_ctx, "models", None) or []
    return list(models) if models else None


def persona_chain_active():
    """本线程是不是「扮演链路」（决定 candidates 接不接全局降级链）。"""
    return bool(getattr(_custom_ctx, "active", False))


def persona_customs():
    """当前线程的自定义模型列表副本（没有就是 []）。"""
    return list(getattr(_custom_ctx, "models", None) or [])


def get_custom_override():
    """当前线程的自定义模型配置副本（现在是列表）；没挂返回 None。

    角色扮演的记忆提炼在后台线程跑，拿不到请求线程的覆盖，所以要在
    入队时先存一份，后台线程再 `set_custom_override` 回来。空列表也要传
    （`[]` 而不是 None）——不然后台线程会退回全局链，又烧到官方 DeepSeek。
    """
    if not persona_chain_active():
        return None
    return persona_customs()


def persona_last_model():
    """本轮真正回话的是谁，供前端「当前模型」按钮显示；没跑过返回 None。"""
    return getattr(_custom_ctx, "used", None)


def _note_persona_used(pid, eff):
    """调用成功后记下这一轮用的是公用模型还是玩家的自定义模型。"""
    if not persona_chain_active():
        return
    if pid == _PERSONA_CUSTOM_PID:
        _custom_ctx.used = {"kind": "custom",
                            "name": str(eff.get("model") or "自定义模型"),
                            "label": "自定义模型"}
        return
    try:
        # 2026-11-10：代充用户中转站挂了会落到付费官方，不能还标成「免费」。
        from app.features.persona import billing as persona_billing
        if (pid, str(eff.get("model") or "")) == persona_billing.paid_target():
            _custom_ctx.used = {"kind": "paid",
                                "name": "官方 DeepSeek（站主代充）",
                                "label": "官方 DeepSeek（代充余额）"}
            return
    except Exception:                # 展示标记坏了不该影响回包
        pass
    _custom_ctx.used = {"kind": "public", "name": PUBLIC_LABEL,
                        "label": PUBLIC_LABEL + "（免费）"}


def describe_effective(provider=None, model=None):
    """一行说清「现在真正在用的是谁」，供启动日志与排障用。

    2026-11-02 加：`config.MODEL` 是被自定义 provider 覆盖前的旧默认值，和
    实际生效的 model 经常不是一回事（当前 MODEL 指火山的
    `deepseek-v4-flash-ga-260731`，实际跑的是中转站的 `deepseek-v4.1-flash`）。
    排障时看错这两行会一路走偏，所以把它们一起念出来。
    """
    try:
        eff = get_effective_config(provider, model)
    except Exception:                           # noqa: BLE001  配置坏了不该拦住启动
        return "llm 生效配置解析失败"
    key = str(eff.get("api_key") or "")
    tail = ("…" + key[-4:]) if len(key) > 4 else ""
    return ("[llm] 生效 provider=%s  base_url=%s  model=%s  key=%s****%s"
            % (eff.get("provider"), eff.get("base_url"), eff.get("model"),
               ("…" if tail else ""), tail))


def default_provider():
    """当前全局默认 provider。

    正常路径读管理页可热更新的设置；旧测试/旧代码把 `CURRENT_PROVIDER`
    改成别的值时仍以它为准，保持兼容。
    """
    if CURRENT_PROVIDER and CURRENT_PROVIDER != LLM_PROVIDER:
        return CURRENT_PROVIDER
    return _settings()["provider"]


def get_effective_config(provider=None, model=None):
    """解析出一次请求要用的 (base_url, model, api_key, provider)"""
    # 扮演降级链里的自定义模型：伪 provider + 列表下标，从线程本地取配置。
    # 只认 http(s)，避免把玩家手滑填的东西拼进 URL。
    if provider == _PERSONA_CUSTOM_PID:
        try:
            idx = int(str(model or "0"))
        except (TypeError, ValueError):
            idx = 0
        ms = persona_customs()
        if 0 <= idx < len(ms):
            c = ms[idx]
            return {"provider": "custom", "base_url": c["base_url"],
                    "model": c["model"], "api_key": c["api_key"],
                    "reasoning_effort": ""}
        provider, model = None, None
    # 兼容老调用方：没点名 provider/model 时，挂着自定义配置就直接取第一条。
    # 扮演链路不会走这里（`persona._llm_call` 永远点名链头），这条只服务
    # 直接调 get_effective_config() 的日志 / 老前端。
    if not provider and not model:
        cust = _custom_active()
        if cust:
            c = cust[0]
            return {"provider": "custom", "base_url": c["base_url"],
                    "model": c["model"], "api_key": c["api_key"],
                    "reasoning_effort": ""}
    default_pid = default_provider()
    provider = (provider or default_pid).lower()
    if provider not in PROVIDERS:
        provider = default_pid if default_pid in PROVIDERS else LLM_PROVIDER
    cfg = PROVIDERS[provider]
    default_model = cfg["model"]
    if provider == default_pid:
        # 全局文本槽可以选到具体型号（deepseek-flash 能读图、v4-pro 不能），
        # 没点名 model 时就用槽里那个，而不是 provider 的出厂默认。
        try:
            default_model = str(_settings().get("model") or "") or default_model
        except Exception:                # noqa: BLE001  配置坏了退回 provider 默认
            pass
    return {
        "provider": provider,
        "base_url": cfg["base_url"],
        "model": model or default_model,
        "api_key": cfg["api_key"],
        # 自定义中转站（2026-10-22）：只有它们会写这一项。内置几家一律空串，
        # 请求体里就一个字都不多带——不能因为加了这么个功能，让火山/DeepSeek
        # 的请求体多出个它们不认识的字段（400 降级重试要跑很多冤枉路）。
        "reasoning_effort": str(cfg.get("reasoning_effort") or "").strip(),
    }


def _reasoning_field(eff, extras=True):
    """思考档位字段（grok 系）。空 = 不下发，走服务端默认。

    `extras=False` 是 400 降级重试那条路：服务端若不认这个字段，去掉它再试
    一次才可能成功，所以这里也要跟着闭嘴。
    """
    if not extras:
        return {}
    v = str((eff or {}).get("reasoning_effort") or "").strip()
    return {"reasoning_effort": v} if v else {}


def call_llm(messages, timeout=None, provider=None, model=None, strict=False,
             max_tokens=None, temperature=None):
    """调用 LLM，返回回复文本（失败时按降级链依次往下试）。

    - provider: 'volc' / 'doubao' / 'deepseek' / 'scnet' / 'scnet2' / 'mimo' / 'ollama'
    - model: 覆盖该 provider 的默认模型
    - timeout: 单次尝试的超时；不传用当前生效的 request_timeout
    - strict: True 只打指定的那一个，失败不再顺链换家（见 candidates）
    - max_tokens: 输出上限。不传就不带这个字段（服务端默认）。长输出（比如 50 格
      漫画一次出完）必须显式给，否则会被服务端默认上限截在半句话上（2026-10-22）。
    - temperature: 采样温度。**不传就不带这个字段**，走服务端默认（一般 0.7），
      免得改了这里影响所有调用方。角色扮演那边要 1.0 以上才有「野性」——
      见 `persona.run_turn`。
    兼容旧调用 call_llm(messages)：用当前生效配置。
    """
    settings = _settings()
    timeout = timeout or settings["request_timeout"]
    # 2026-11-09：不再有「自定义模型整轮换人」的短路分支。链头永远是调用方
    # 点名的那个模型（扮演 = 公用中转站 V4 Pro），玩家的自定义模型排在后面，
    # 由 candidates() 统一装配，三次重试 / 拉黑 / 记流水都走同一套循环。
    targets = list(_chain_targets(provider, model, strict=strict))
    last_err = None
    tried_official = False
    i = 0
    while i < len(targets):
        pid, mname = targets[i]
        i += 1
        eff = get_effective_config(pid, mname)
        _log_effective(eff, stream=False, attempt=(i, len(targets)))
        body = {"messages": messages, "stream": False, "model": eff["model"]}
        if max_tokens:
            body["max_tokens"] = int(max_tokens)
        if temperature is not None:
            body["temperature"] = float(temperature)
        body.update(_reasoning_field(eff))
        started = time.time()
        for attempt in range(1, settings["retry_times"] + 1):
            try:
                out = _call_provider(eff, body, timeout)
                if _refusal_fallback_scope(provider) and looks_like_refusal_text(out):
                    err = LLMRefusalError("LLM 返回拒答：" + out.strip()[:120])
                    err.llm_refusal = True
                    raise err
                _note_persona_used(pid, eff)
                return out
            except Exception as e:
                last_err = e
                if _schedule_official_retry(e, provider, pid, mname, targets, i,
                                            tried_official, require_vision=False):
                    tried_official = True
                    break
                if _is_refusal_error(e):
                    # 内容拒答与请求内容绑定，拉黑整家会误伤后续正常请求
                    log.warning("[chain] %s / %s 拒答，不重试不拉黑：%s",
                                pid, mname, _brief(e, 100))
                    break
                wait = _retry_wait(attempt, started, e, settings)
                if wait is None:
                    if _is_unreachable(e):
                        log.warning("[chain] %s / %s 连不上，不重试，直接降级：%s",
                                    pid, mname, _brief(e, 80))
                    _mark_dead((pid, mname), _brief(e), ttl=_ttl_for(e, settings))
                    break
                log.warning("[retry] %s / %s 第 %d/%d 次失败：%s；%.1f 秒后再试",
                            pid, mname, attempt, settings["retry_times"],
                            _brief(e, 80), wait)
                time.sleep(wait)
    if persona_chain_active():
        raise PersonaChainExhausted(
            str(last_err) if last_err else "扮演链路全部不可用",
            has_custom=bool(persona_customs())) from last_err
    raise last_err


def test_custom(base_url, model, api_key, timeout=20.0):
    """「测试链接」（2026-11-05）：拿用户自带的配置发一条 ping 小请求。

    返回 (ok, 耗时秒, 信息)——成功时 info 是模型回话的前 60 字，失败时是
    错误原文（截 300 字）。独立于线程覆盖：测试的是「还没保存的草稿配置」，
    不碰 _custom_ctx。
    """
    eff = {
        "provider": "custom",
        "base_url": str(base_url or "").strip().rstrip("/"),
        "model": str(model or "").strip(),
        "api_key": str(api_key or "").strip(),
        "reasoning_effort": "",
    }
    body = {
        "messages": [{"role": "user", "content": "ping"}],
        "stream": False,
        "model": eff["model"],
        "max_tokens": 16,
    }
    t0 = time.time()
    try:
        reply = _call_provider(eff, body, timeout)
        elapsed = round(time.time() - t0, 1)
        return True, elapsed, (reply or "").strip()[:60]
    except Exception as e:                       # noqa: BLE001  错误原文就是测试结果
        return False, round(time.time() - t0, 1), str(e)[:300]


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


class LLMRefusalError(RuntimeError):
    """上游内容审核拒答（不是超时/限流这类故障）。"""


# 2026-12-20：中转站（hfapi）内容审核拒答的实测形态：
#   HTTP 400 | 上游返回 400：Inappropriate input/output rejected for security reasons
# 以及部分中转会回 200 + 整段固定话术「改图请求未能成功，请重试」。
# 只认这些固定拒答话术，不把模型正常说的「不能画」误判成故障。
_REFUSAL_RE = re.compile(
    r"Inappropriate input/output rejected|"
    r"rejected for security reasons|"
    r"considered high risk|"
    r"content[_ -]?(?:policy|filter|moderation)|"
    r"safety (?:filter|policy|check)|"
    r"敏感(?:内容|词)|内容(?:违规|审核)|审核不通过|"
    r"改图请求未能成功|请求未能成功[，,]?\s*请重试",
    re.I,
)


def looks_like_refusal_text(text):
    """整段文本是不是上游的内容拒答话术（供同步结果和测试复用）。"""
    t = str(text or "").strip()
    return bool(t) and len(t) <= 300 and bool(_REFUSAL_RE.search(t))


def _is_refusal_error(err):
    return bool(getattr(err, "llm_refusal", False)) or looks_like_refusal_text(str(err))


def _refusal_fallback_scope(provider):
    """只有「继承全局」（调用方没点名 provider）的普通调用才自动改打官方。

    排除网页角色扮演链路：那条链有独立的付费闸门，没充值绝不许碰站主官方。
    """
    return not str(provider or "").strip() and not persona_chain_active()


def _official_refusal_target(require_vision=False):
    """拒答后改打官方 DeepSeek 的目标；官方没配 key 就返回 None。"""
    cfg = PROVIDERS.get("deepseek") or {}
    if not cfg.get("api_key"):
        return None
    settings = _settings()
    model = ""
    if require_vision and str(settings.get("vision_provider") or "").lower() == "deepseek":
        model = str(settings.get("vision_model") or "").strip()
    if not model:
        for p, m in parse_chain(settings.get("fallback_chain") or ""):
            if p == "deepseek":
                model = m
                break
    model = model or str(cfg.get("model") or "").strip()
    if not model or (require_vision and not provider_vision("deepseek", model)):
        return None
    return ("deepseek", model)


def _schedule_official_retry(err, provider, pid, mname, targets, idx,
                            tried_official, require_vision=False):
    """中转站内容拒答 → 下一轮改打官方 DeepSeek，且不拉黑中转站。

    只对「继承全局」且当前候选是中转站（自定义 cx_* provider）生效；
    同一次调用最多补打官方一次，避免拒答时来回循环。
    """
    if tried_official or not _is_refusal_error(err):
        return False
    if not _refusal_fallback_scope(provider) or not str(pid or "").startswith("cx_"):
        return False
    off = _official_refusal_target(require_vision)
    if not off or off == (pid, mname):
        return False
    if off in targets[idx:]:
        targets.remove(off)
    targets.insert(idx, off)
    log.warning("[chain] %s / %s 拒答：%s；原请求改打官方 %s / %s（不拉黑中转站）",
                pid, mname, _brief(err, 100), off[0], off[1])
    return True


def _raise_with_detail(resp, detail=None):
    detail = _extract_error(resp) if detail is None else detail
    note = ""
    if resp.status_code == 404:
        note = "（404：一般表示 model 的接入点ID/模型ID 未被该 API Key 开通或不存在。火山引擎请填控制台里的 ep-xxxx 接入点ID，或改为已开通的模型ID）"
    msg = f"LLM 请求失败 HTTP {resp.status_code} {resp.reason} @{resp.request.url}"
    if detail:
        msg += f" | {detail}"
    if note:
        msg += note
    err = RuntimeError(msg)
    if resp.status_code in (400, 403, 422, 451) and looks_like_refusal_text(detail):
        err.llm_refusal = True
    raise err


def _record_usage(usage, elapsed=None, provider="", model="", kind="llm"):
    """把一次响应的 usage 折算成命中率写入**当前线程**的用量记录（流式/非流式共用口径）。

    kind 只进调用流水（stream = 主对话，sync = 摘要/判断这类隐形调用）。

    - 火山/DeepSeek 口径：prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - OpenAI 口径兜底：prompt_tokens_details.cached_tokens
    流式下多数服务端只在末帧带 usage，且需要在请求里声明
    stream_options.include_usage。
    同时归账到 app/usage 的每日统计（归属 = 当前线程的 usage.scope）。
    """
    if not usage:
        return
    hit = usage.get("prompt_cache_hit_tokens")
    miss = usage.get("prompt_cache_miss_tokens")
    if hit is None:
        details = usage.get("prompt_tokens_details") or {}
        hit = details.get("cached_tokens", 0)
        miss = (usage.get("prompt_tokens") or 0) - (hit or 0)
    elif miss is None:
        # 2026-11-06：DeepSeek 会只回 hit、不回 miss，原来 miss 保持 None，
        # 下一行 `%d` 直接抛 TypeError，每轮打一串 logging traceback。
        miss = max(0, int(usage.get("prompt_tokens") or 0) - int(hit or 0))
    total = (hit or 0) + (miss or 0)
    if total <= 0:
        return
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
    tag = "-"
    try:
        from app.core import usage as usage_stats
        # 会话归属 + 实际模型都打进这一行（2026-10-03）。原来只有百分比，
        # 出了冷调用根本查不出是「哪个会话 / 哪家模型」——日志是多会话并发
        # 交错的，光靠上下文猜不准。这两个字段是后面做归因分析的唯一抓手。
        tag = usage_stats.current_tag()
        _n = usage_stats.current_tail()
        if _n:
            mark += "  尾巴≈%d" % _n
    except Exception:                # 标记失败不能影响主链路
        pass
    if rate < 0.5:
        mark += "  ⚠冷调用"
    out = int(usage.get("completion_tokens") or 0)
    # out= 是 2026-10-03 补的：output 按 ¥4/M 计费，是全天账单里最贵的一项，
    # 而这一行原来只报命中率——只看日志根本看不出钱花在哪。
    # think= 是 2026-10-04 补的（按**字数**）：思维链同样混在 completion 里按
    # output 计费，out= 大得离谱时看不出是「正文长」还是「想太久」。那天的
    # 现场就是 out=22036 / 耗时 99 秒，根因是关思考的白名单漏了 DeepSeek 官方。
    # 字数从流式的 reasoning delta 现数（_stream_meta），跨 provider 都准；
    # 同步调用不涉及思维链，这一项为空。
    think = ""
    if kind == "stream":
        try:
            think = " think=%d" % _stream_meta()["reasoning_chars"]
        except Exception:
            think = ""
    log.info("[cache] %s %s/%s 命中 %d / %d tokens = %.1f%% (未命中 %d) out=%d%s%s%s",
             tag, provider or "-", model or "-",
             hit, total, rate * 100, miss, out, think, tail, mark)

    try:
        from app.core import usage as usage_stats
        usage_stats.record(hit or 0, miss or 0, output=out,
                           provider=provider, model=model,
                           elapsed=elapsed, kind=kind)
    except Exception:                # 统计挂了不能影响主链路
        pass
    try:
        # 2026-11-10 代充：同步/流式共用的唯一采集点。只有「真的打到付费段」
        # 的调用才扣钱；免费中转 / 自带 Key 记零元流水。调用失败没有 usage，
        # 根本走不到这里，天然不会误扣。
        from app.features.persona import billing as persona_billing
        persona_billing.record_call(provider=provider, model=model,
                                    hit=hit or 0, miss=miss or 0, out=out,
                                    kind=kind, tag=tag)
    except Exception:                # 记账挂了不能影响主链路
        pass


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


# 429 的口径（2026-11-09 用户重定：「重试 3 次，失败就 30 秒拉黑，之后再尝试」）。
#
# 从前这里把 429 分两种：并发冲突（短 TTL）和额度到顶（拉黑一整天）。实战
# 打脸的是 hfapi 中转站：并发上限只有 2，而**角色扮演一轮就要打编剧+写作两次
# 调用**，两个玩家同时在线必撞 429。11-09 实录：17:46 起 hfapi 两个模型被
# 连着拉黑 86400 秒——站明明是好的（vision 同刻还在正常用它），人却整天走
# **付费的官方 DeepSeek**。用户原话：「中转站是正常的呀，现在角色扮演是
# deepseek 官方，很费钱的」。
#
# 现在的口径：**429 一律按瞬时处理**——同一家重试 3 次，全失败拉黑 30 秒，
# 到期自动回头试。不再细分「额度到顶」：猜错的代价只是每 30 秒白撞一次 429
# （429 不计费、几乎不占时），比黑一整天走付费官方便宜太多。用户算过账：
# 「这个对我没有损失，只是等待久一点而已」。
_CONCURRENCY_HINTS = ("concurrency", "too many concurrent",
                      "too many requests", "rate limit", "rate_limit")

# 服务端临时不可用的状态码（2026-11-03）。
#
# 为什么单独判：中转站的并发上限很低，同一时刻占满了就回 503。它和
# 「concurrency」是同一个病（同时的请求太多），只是措辞不同。之前这类
# 失败落到 `LLM_FALLBACK_TTL`（.env 里设的 3600 秒），一个过载就把中转站
# 黑一小时——而其实等几十秒、在飞的请求返回之后就能再用。
#
# 502/504 同理：网关扛不住、上游超时，都是「等一下就好」，不是模型退役。
_TRANSIENT_HINTS = (
    "503", "502", "504",
    "service unavailable", "bad gateway", "gateway timeout",
    "temporarily unavailable", "overloaded",
    # 2026-11-09 补：读超时 / 连接被对端掐断同样是「等一下就好」。
    # 当天实录：11 次 `Read timed out` 和 1 次 `Connection aborted /
    # RemoteDisconnected` 全被当成硬故障拉黑 3600 秒，一次秒级抖动把中转站
    # 关了整整一小时，后面全走付费的官方 DeepSeek。用户原话：「中转站可能
    # 只是这一秒钟有问题，然后直接就禁言一个小时」。
    "timed out", "timeout",
    "connection aborted", "connection reset", "connection error",
    "remote end closed", "remote disconnected",
)

# 网络类瞬时异常按类型认（见 _is_transient 的说明）。
_TRANSIENT_TYPES = (
    requests.exceptions.Timeout,          # ReadTimeout / ConnectTimeout
    requests.exceptions.ConnectionError,  # 含 RemoteDisconnected
    ConnectionError,                      # 含 ConnectionResetError/AbortedError
    TimeoutError,
)


def _is_transient(err):
    """瞬时故障：值得在同一个候选上立刻重试，拉黑也只拉短时间。

    - 解析类异常（TypeError/AttributeError/KeyError）= 对方回了 2xx 但 body
      不成形（null / 缺字段），重试一次多半就好；
    - 限流 / 并发冲突（中转站并发上限 2，角色扮演一轮两次调用 + 两个玩家
      同时在线必撞 429——11-09 起这类按瞬时处理，重试两下常常就好了，见
      `_CONCURRENCY_HINTS` 上方）；
    - 5xx 网关错误 / 读超时 / 连接被掐。

    ⚠️ 网络类异常按**类型**判，不只看字符串：中文系统上
    `ConnectionResetError(10054)` 的 str 是「远程主机强迫关闭了一个现有的
    连接」，一个英文关键词都匹配不到（2026-11-09 实测）。
    """
    if isinstance(err, (TypeError, AttributeError, KeyError)):
        return True
    if isinstance(err, _TRANSIENT_TYPES):
        return True
    text = str(err).lower()
    return any(h in text for h in _CONCURRENCY_HINTS + _TRANSIENT_HINTS)


def _is_unreachable(err):
    """连不上：不该在原地重试，直接走下一个候选。

    2026-11-18 用户口径：中转站连不上时重试 3 次纯浪费时间，连不上就走正常
    降级链路。这里把「连接没建立起来」单独拎出来，与「连上了但读超时 / 5xx」
    区分开——后者仍然值得在同一家短重试。

    ConnectTimeout / ConnectionError 覆盖：拒绝连接、DNS 解析失败、代理不可达、
    对端没响应就断开。读超时（ReadTimeout）不在这一类，保持原重试行为。
    """
    if isinstance(err, (requests.exceptions.ConnectTimeout,
                        requests.exceptions.ConnectionError,
                        ConnectionRefusedError, ConnectionResetError,
                        ConnectionAbortedError)):
        return True
    text = str(err).lower()
    return any(h in text for h in (
        "connection refused", "failed to establish a new connection",
        "connect timeout", "connection timed out",
        "name or service not known", "nodename nor servname",
        "getaddrinfo failed", "proxy error",
    ))


def _ttl_for(err, settings=None):
    """这个失败该拉黑多久；settings 由调用方传入，保证同一轮内一致。"""
    settings = settings or _settings()
    if _is_transient(err):
        return settings["concurrency_ttl"]
    if "429" in str(err).lower():
        return settings["rate_limit_ttl"]
    return settings["fallback_ttl"]


def _retry_wait(attempt, started, err, settings=None):
    """同一候选失败后要不要再试一次 → 需要等待的秒数；不重试返回 None。

    - `attempt`：**已经失败**的次数（1 起）。达到 retry_times 就停。
    - 只有瞬时/限流故障才重试（见 `_is_transient`）；余额耗尽、key 失效、
      400 这类重试多少次都一样，立刻降级。
    - **连不上**（见 `_is_unreachable`）不重试，直接降级——用户 2026-11-18
      要求，中转站连不上时重试 3 次纯浪费时间。
    - retry_budget 是总时长闸：读超时一次就吃掉 request_timeout，再重试三次
      等于让用户干等三分钟，超预算直接降级。
    """
    settings = settings or _settings()
    if _is_unreachable(err):
        return None
    if attempt >= settings["retry_times"]:
        return None
    if not _is_transient(err):
        return None
    elapsed = time.time() - started
    if elapsed >= settings["retry_budget"]:
        return None
    wait = settings["retry_delay"] * attempt
    if elapsed + wait > settings["retry_budget"]:
        return None
    return wait


def _sleep_with_cancel(seconds, cancel_event=None):
    """睡指定秒数，期间每 0.2 秒看一眼取消信号；被取消返回 False。"""
    end = time.time() + max(0.0, seconds)
    while True:
        if cancel_event is not None and is_cancelled(cancel_event):
            return False
        left = end - time.time()
        if left <= 0:
            return True
        time.sleep(min(0.2, left))


def _mark_dead(key, reason, ttl=None):
    """把这个候选拉黑一段时间。失败是常态（额度用完、模型退役），只记日志。"""
    ttl = _settings()["fallback_ttl"] if ttl is None else ttl
    with _DEAD_LOCK:
        _DEAD[key] = time.time() + ttl
    log.info("[chain] %s / %s 拉黑 %.0fs（%s）", key[0], key[1], ttl, reason)
    # 失败也落一行流水（2026-10-03 补）：账单按「请求数」算，失败同样占一次
    # 调用。只打日志不进账本的话，「账单 N 次 vs 日志 M 次」这种缺口永远查不出来。
    try:
        from app.core import usage as usage_stats
        usage_stats.log_fail(key[0], key[1], reason)
    except Exception:                # 统计挂了不能影响主链路
        pass


def reset_chain_state():
    """清空失效记忆（测试用，也可在管理页做「立刻重试主模型」）。"""
    with _DEAD_LOCK:
        _DEAD.clear()


def candidates(provider=None, model=None, require_vision=False, strict=False):
    """本次请求依次尝试的 (provider, model) 列表。

    链头是调用方指定的那个（agent 配置 / 管理页选择），后面接降级链里其余
    项，重复的去掉——所以管理页手动切换依然优先，链只负责兜底。

    strict=True：**只要链头，不兜底**（网页端「我选谁就是谁」，失败即失败）。
    此时降级链与失效记忆都不参与——模型之前失败过也照样发（用户明确选的它），
    失败原样抛给调用方。调用方没指定链头时不生效，退回下面的老路：否则会返回
    空表，等于把请求变成必然失败。

    require_vision=True：只留**能直接读图**的候选（config.provider_vision）。
    带图的轮次必须这么调——图片是以多模态（base64）塞进 messages 的，纯文本
    模型收到 base64 不报错、而是**整条请求挂死**（见 config.PROVIDERS 上方
    注释，实测 ReadTimeout）。降级链里有 volc 系纯文本 provider，带图时降到
    它就是白等一个超时。过滤后若一个都不剩（调用方没指定有视觉的模型），
    退回原样——宁可照老路试，也不返回空表。

    已被拉黑的直接跳过（省掉「每条消息都先白撞一次」的等待）；如果全都被拉黑
    了就照原样全试一遍：「全都不可用」意味着情况变了（比如额度刚到账），
    直接报错不如重试一轮。
    """
    settings = _settings()
    head = None
    pid = (provider or "").strip().lower()
    if pid in PROVIDERS:
        head = (pid, (model or "").strip() or PROVIDERS[pid]["model"])
    elif not pid:
        # 调用方没点名 = 用管理页「全局文本模型调度」那一格（2026-12-02）。
        # 全局槽从「只有 provider」扩成「provider + 型号」，这里必须补链头：
        # 不补的话链头仍是链字符串第一项，选中的型号永远轮不到。
        #
        # 2026-12-15：**带图轮次先挑视觉槽**。文本槽和视觉槽现在是两格（用户
        # 当天拍板：文本走中转站、识图走官方），而 `attach_mode and turn_count
        # == 1` 只置 require_vision、不点名 provider——不在这里先挑视觉槽，head
        # 就会落在文本槽（中转站 deepseek-v4.1-flash-1214，vision=False），撞下面
        # 那个「不能读图 + 已关闭降级链」的 RuntimeError，带图对话整轮失败。
        # 点名了但读不了图的不动：那是调用方明确选的，照老路试，不能偷偷换模型。
        if require_vision:
            v_pid = str(settings.get("vision_provider") or "").strip().lower()
            if v_pid in PROVIDERS:
                v_head = (v_pid, str(settings.get("vision_model") or "").strip()
                          or PROVIDERS[v_pid]["model"])
                if provider_vision(*v_head):
                    head = v_head
        if head is None:
            g_pid = str(settings.get("provider") or "").strip().lower()
            if g_pid in PROVIDERS:
                head = (g_pid, (model or "").strip()
                        or str(settings.get("model") or "").strip()
                        or PROVIDERS[g_pid]["model"])

    # 2026-12-05 用户拍板：网页扮演里**没充值的人一律不许打站主付费的官方**。
    # 12-04 那次只撤掉了「链尾兜底」，挡不住「链头本来就是官方」——
    # 玩家没自选模型时 current_model() 跟全局文本槽（= deepseek 官方），
    # 或前端缓存了旧的 model 值，head 就直接落在官方上，一天烧 1.9 元
    # （12-05 实测 398 次调用全在 deepseek/deepseek-flash）。这里在拼链之前
    # 就掐死：没余额 → PersonaChainExhausted → 503 relay_down → 前端弹提示。
    # 已充值玩家不受影响：paid_enabled() 为真时照旧走他自己的余额。
    if persona_chain_active() and head:
        paid_pid, paid_ok = "", False
        try:
            from app.features.persona import billing as persona_billing
            paid_pid = persona_billing.paid_target()[0]
            paid_ok = persona_billing.paid_enabled()
        except Exception:                # noqa: BLE001  账本挂了按没余额处理
            log.warning("[persona] 计费闸门读取失败，按未充值处理", exc_info=True)
        if paid_pid and head[0] == paid_pid and not paid_ok:
            raise PersonaChainExhausted(
                "网页扮演不再提供免费的官方模型额度，"
                "请接一个你自己的模型，或充值后再用官方",
                has_custom=bool(persona_customs()))

    # 严格模式：只有链头，一条链尾都不接。_DEAD 也不查——用户明确选了它，
    # 之前失败过是上一轮的事，这一轮照样发。
    if head and strict:
        return [head]

    # 全局“关掉降级链”：只约束**没点名 provider**的通用调用。
    # 调用方点名了 provider（角色扮演白名单、群友免费层、临时指定），说明那条
    # 链路有自己的链规则，不能被这个全局开关一刀切——否则玩家手选中转站时，
    # 连官方的兜底都会被砍掉（2026-12-02 实测就是这个症状）。
    if head and not pid and not settings.get("fallback_enabled", True):
        if require_vision and not (head[0] == _PERSONA_CUSTOM_PID
                                   or provider_vision(*head)):
            raise RuntimeError(
                "模型 %s/%s 不能读图，且已关闭降级链（管理页「全局模型调度」）"
                % head)
        return [head]

    # 2026-11-09：扮演链路的链尾换成玩家自己的模型，**不接全局降级链**。
    # 那条链第一项就是付费的官方 DeepSeek，中转站闭站时接上去等于站主掏钱。
    # 其它功能（QQ 机器人、漫画、识图……）照旧走全局链，不受影响。
    #
    # 2026-11-10 代充：唯一例外是**已充值的人**——在中转站与自带模型之间
    # 插一段站主付费的官方 DeepSeek，用的就是他自己的余额。没登记 / 余额
    # 用完 / 后台提炼线程都没有计费上下文，这里就不会插，链子保持原样。
    if persona_chain_active():
        # 付费段与自定义模型的先后可由玩家排（paid_after）：默认付费在自定义前，
        # 玩家也能把自定义拖到付费前面（想先试自己的模型）。
        customs = [(_PERSONA_CUSTOM_PID, str(i))
                   for i in range(len(persona_customs()))]
        paid = []
        try:
            from app.features.persona import billing as persona_billing
            if persona_billing.paid_enabled():
                paid = [persona_billing.paid_target()]
        except Exception:                # 账本挂了不能拦住聊天
            log.warning("[persona] 计费闸门读取失败，跳过付费段", exc_info=True)
        tail = customs + paid if getattr(_custom_ctx, "paid_after", False) else paid + customs
        # 2026-12-04 用户拍板：**撤销 12-02 那条站主付费官方兜底**。
        #
        # 12-02 加它的理由是「中转站 401 时整轮断掉、没法降级到我自己付费的
        # DeepSeek」。代价是：中转站一闭站，每一轮都静默落到站主的 key 上，
        # 前端那个「接一个你自己的模型」的引导永远弹不出来。用户实测「跑图
        # 70 张才一毛，角色扮演 10 轮就一毛」——扮演每轮带设定、记忆、长
        # 上下文，单轮比一张图贵两个数量级，这笔钱他明确说不承担。
        #
        # 现在的口径：中转站坏了就**不可玩**，回 503 `relay_down`，前端弹窗
        # 引导玩家接自己的 DeepSeek（UI 早就做好了，一键预填）。已充值玩家
        # 的 `paid` 段保留——那是他自己的余额，不是站主的钱。
        # ⚠️ 不要再把全局链 / 官方兜底加回来，除非用户当轮明确要求。
    else:
        tail = parse_chain(_settings()["fallback_chain"])
    chain = ([head] if head else []) + tail
    # 本轮强制模型（前端「本轮用 X」）：提到链头，其余作兜底——失败仍回落，不丢轮。
    forced = _resolve_force_candidate()
    if forced is not None:
        chain = [forced] + [c for c in chain if c != forced]
    seen, ordered = set(), []
    for item in chain:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    if not ordered:
        # 扮演链路空表不能返回给 `_chain_targets`——那里会补
        # `get_effective_config()` 的默认值，而默认值正是站主付费的官方。
        if persona_chain_active():
            raise PersonaChainExhausted(
                "网页扮演没有可用的模型：请接一个你自己的模型，或充值后再试",
                has_custom=bool(persona_customs()))
        return []

    if require_vision:
        # 玩家自带模型能不能读图无从得知（老口径也是直接发），别把它滤掉。
        vision_ok = [c for c in ordered
                     if c[0] == _PERSONA_CUSTOM_PID or provider_vision(c[0], c[1])]
        if vision_ok:
            ordered = vision_ok

    now = time.time()
    alive = [c for c in ordered if _DEAD.get(c, 0) <= now]
    return alive or ordered


def _chain_targets(provider, model, require_vision=False, strict=False):
    """把候选列表兜到「至少有一个」——链关掉且调用方也没指定时，仍按老路走
    get_effective_config 的默认 provider。"""
    cands = candidates(provider, model, require_vision, strict)
    if cands:
        return cands
    eff = get_effective_config(provider, model)
    return [(eff["provider"], eff["model"])]


def _post_sync_wallclock(url, body, headers, timeout):
    """发非流式请求并套一层墙钟硬上限。

    socket read 超时管不住「隔一会儿吐一点字节吊着不断」的服务端（12-29 实测
    vision 被 trickle 拖到 903s），到期后调用方立刻抛 Timeout 换降级链，不再
    被无限吊住。超时后未返回的后台 daemon 线程不阻塞主流程。
    """
    box = {}

    def _run():
        try:
            box["resp"] = _session.post(url, json=body, headers=headers,
                                        timeout=timeout)
        except Exception as exc:                    # noqa: BLE001
            box["err"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    limit = float(timeout or LLM_REQUEST_TIMEOUT) + 5.0
    worker.join(limit)
    if worker.is_alive():
        raise requests.exceptions.Timeout(
            "非流式请求超过墙钟上限 %.0fs 未返回完整响应，主动放弃" % limit)
    if "err" in box:
        raise box["err"]
    return box["resp"]


def _call_provider(eff, body, timeout):
    """按 provider 分派请求。返回回复文本（用了谁由调用方打日志）。"""
    if eff["provider"] == "ollama":
        return _call_ollama(eff["base_url"], body, timeout)

    # 摘要/判断这类同步调用同样不需要思维链，显式关掉换速度。火山系统一发
    # disabled（见 _thinking_type）；deepseek 系以前靠「不加字段」依赖模型默认，
    # 现在也显式声明，免得哪次默认值一变就悄悄变贵。
    if eff["provider"] in _EXTRA_FIELDS_PROVIDERS:
        t = _thinking_type(eff["provider"], eff["model"])
        if t == "disabled":
            body["thinking"] = {"type": "disabled"}

    url = eff["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + eff["api_key"],
        "Content-Type": "application/json",
    }
    resp = _post_sync_wallclock(url, body, headers, timeout)
    if resp.status_code >= 400:
        _raise_with_detail(resp)
    # ⚠️ 2026-11-03：`or {}` 不是画蛇添足。服务端（实测 DeepSeek 官方）故障时
    # 可能回 2xx + body「null」，resp.json() 解析出 **None**，下面 data.get(...)
    # 抛 TypeError——而这个 TypeError 会被 _ttl_for 归进「其余」档拉黑 3600s，
    # 一小时的瞬时故障当成硬故障拉黑（当天日志：18:12:56 / 18:14:50 两次）。
    data = resp.json() or {}

    _record_usage(data.get("usage"), resp.elapsed.total_seconds(),
                  provider=eff["provider"], model=eff["model"], kind="sync")

    message = (data.get("choices") or [{}])[0].get("message") or {}
    # 截断诊断（2026-11-06）：`finish_reason == "length"` = 输出被服务端上限
    # 砍断。以前这里什么都不看，玩家只看到一句说到一半的话（末尾还带省略号），
    # 完全分不清是模型自己收的尾还是被砍的。只在真砍断时打一条 warning。
    try:
        fr = (data.get("choices") or [{}])[0].get("finish_reason")
    except (TypeError, AttributeError):
        fr = None
    if fr == "length":
        log.warning("[reply-truncated] 输出被服务端上限截断（model=%s，正文 %d 字）。"
                    "调用方该显式给 max_tokens", eff["model"],
                    len(message.get("content") or ""))
    content = message.get("content") or ""
    if not content.strip():
        # 2026-11-12：中转站过载时不一定会报 429，实测有「回 200 + 空 choices
        # 或空正文」的形态。原来这里静默返回空串，上层只报「模型没有返回内容」，
        # 日志里一行痕迹都没有——跟链路真的断了长得一模一样，只能靠有没有
        # [cache] 用量行去反推。这里只登记事实（finish / 思考字数 / choices 数），
        # 不做任何兜底判断：空正文该不该重试由调用方决定。
        log.warning("[empty-reply] %s / %s 返回 200 但正文为空"
                    "（finish=%s，思考 %d 字，choices %d）",
                    eff["provider"], eff["model"], fr,
                    len(str(message.get("reasoning_content") or "")),
                    len(data.get("choices") or []))
    return content


def _call_ollama(base_url, body, timeout):
    """Ollama 原生 /api/chat 接口（原生口径，非 OpenAI 兼容端点）。

    `think:False` 是必需的，不能省：本地模型（qwen3.8-9b-heretic 等）**默认
    开思考**（`ollama show` 的 capabilities 里 default=true），而思考内容走
    另一个 `message.thinking` 字段。原先这里既不关思考、返回时又只取
    `message.content`，于是思考把额度花完时正文就是空字符串——**思考其实
    存在，只是被丢掉了**，界面上表现为「没输出」（2026-10-04 实测：同一句
    「用一句话说明光合作用」，思考 2963 字 / 正文 51 字，关掉后 0 字 / 45 字，
    耗时 21s → 0.5s）。

    注意：**不关思考也不会影响工具调用**。本项目的工具协议是正文里的
    `[[TOOL:name]]{json}` 文本块（app/agent.py 的 _iter_xml_tool_calls 解析），
    不是原生 function calling，所以 ollama 的 tool_calls 字段丢不丢无所谓。
    实测带不带 think，两次都正常吐出协议块。

    顺带把两个诊断字段填上：ollama 这条路提前 return，从不经过
    _parse_sse_line，所以 `reasoning=0字 finish=None` 一直是「统计缺失」而不是
    「思考为零」——agent 的空回复日志因此看不出真相。填上之后，空回复日志
    能直接告诉你是「思考吃光正文」还是「模型真什么都没说」。
    """
    url = base_url.rstrip("/") + "/api/chat"
    ollama_body = {
        "model": body.get("model"),
        "messages": body.get("messages", []),
        "stream": False,
        "think": False,
    }
    resp = _session.post(url, json=ollama_body, timeout=timeout)
    if resp.status_code >= 400:
        _raise_with_detail(resp)
    data = resp.json() or {}
    msg = data.get("message") or {}
    content = msg.get("content") or ""
    # 思考虽已关掉，这里仍记录字数：万一某天模型仍吐 thinking，诊断日志要能
    # 区分「思考吃掉正文」和「模型什么都没说」，而不是像现在这样永远显示 0。
    meta = _stream_meta()
    meta["finish_reason"] = data.get("done_reason") or meta["finish_reason"]
    meta["reasoning_chars"] += len(msg.get("thinking") or "")
    meta["content_chars"] += len(content)
    if not content:
        log.warning("[ollama-empty] 正文为空（thinking=%d字 finish=%s）",
                    meta["reasoning_chars"], meta["finish_reason"])
    return content


# ─── 流式（SSE）──────────────────────────────────────
# thinking / stream_options 按 provider 白名单下发，真撞上 400 时降级重试一次
# （见 _stream_once）。
#
# 2026-10-04 实测（api.deepseek.com / deepseek-flash，流式与非流式都试了）：
# 这两个字段 DeepSeek 官方**全收**，HTTP 200，usage 照常回。原先只放火山，
# 注释里担心「DeepSeek 官方塞未知字段会被判 400」——实测不成立。
# 而 deepseek-flash 是**默认开思考**的：同一份真实系统头，不关思考那轮
# completion 22036 token（其中 reasoning 占 21k）、耗时 99 秒；显式 disabled
# 后思考 0 字、completion 1 token。这条线从 10-03 晚切过来就一直没关过思考，
# 是当时"贵在 output"那笔账的回潮。
_EXTRA_FIELDS_PROVIDERS = ("volc", "doubao", "deepseek")


def _thinking_type(provider, model):
    """模型 thinking 字段的取值（None = 不带这个字段）。

    2026-10-03 起**一律显式关思维链**，理由是钱：推理 token 按 output 计费
    （火山 ¥4/M，DeepSeek 官方 ¥4/M 同档），实测占过全天账单的 72%；同一份
    真实系统头只切这个开关，completion 537 → 6 token、9.0s → 1.6s。
    本机只跑生图，不需要思维链。2026-10-04 实测 DeepSeek 官方默认**开**思考，
    同样收 disabled（见 _EXTRA_FIELDS_PROVIDERS 上方注释）。

    - deepseek 系：默认开或默认关都显式 disabled，不赌默认值——之前正是靠
      "不加字段"赌了一次，白烧了一天的思考 token。
    - 豆包系：默认就带思考，显式 disabled 压掉（2026-09-27 用户实测「太慢了」）。
    - 其他（glm 等）：字段习惯没验证过，不带，走模型默认。
    """
    name = (model or "").lower()
    if provider in ("deepseek", "doubao") or "deepseek" in name or "doubao" in name:
        return "disabled"
    return None


def _build_stream_body(eff, messages, extras=True):
    """构造流式请求体。extras=False 时只带最保守的字段（400 降级重试用）。"""
    body = {"messages": messages, "stream": True, "model": eff["model"]}
    # 自定义中转站的思考档位：跟别的 extras 一样，降级重试那次不带。
    body.update(_reasoning_field(eff, extras))
    if extras and eff["provider"] in _EXTRA_FIELDS_PROVIDERS:
        # 各家默认值相反（火山托管版默认关、豆包/DeepSeek 官方默认带），统一按
        # _thinking_type 的结论下发，不赌默认值。
        t = _thinking_type(eff["provider"], eff["model"])
        if t:
            body["thinking"] = {"type": t}
        # 末帧回传 usage，否则缓存命中统计在流式下会断掉（DeepSeek 官方实测
        # 不带这个字段也回 usage，带着更稳）。
        body["stream_options"] = {"include_usage": True}
    elif extras and eff["provider"] == "llama":
        # llama-server 支持 include_usage（OpenAI 兼容口径），但**不声明就不回**
        # → _record_usage 拿到空直接 return → total_tokens 恒 0 → trim_history
        # 的压缩判据永不成立 → 历史无界增长撞 num_ctx。2026-10-04 实锤：网页端
        # 打本地 MiMo，request 17587 tokens > 16384 窗口 HTTP 400。llama 回的
        # usage 无缓存字段，走 _record_usage 的 OpenAI 兜底口径（hit=0，
        # miss=prompt_tokens），total 正好是压缩判据要的 prompt 大小。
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


def _parse_sse_line(line, provider="", model=""):
    """解析一行 SSE，返回 [(kind, text)]，kind ∈ {"reasoning", "content"}。

    非 data 行、坏 JSON、空 delta、[DONE] 一律返回空列表——流里出现噪声
    不应该中断整次回答。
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
                  kind="stream")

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


# 流式「非心跳空闲墙钟上限」（秒）：只管收到下一个真实 `data:` 帧的最长间隔，
# 不限制整次回答总时长（正常出字后会持续续上）；0 = 关闭。
LLM_STREAM_IDLE_TIMEOUT = float(os.getenv("LLM_STREAM_IDLE_TIMEOUT", "45"))


def _stream_once(eff, messages, timeout, cancel_event):
    """对固定的 (provider, model) 发一次流式请求，逐块产出 (kind, text)。"""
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
        # 内容审核拒答不是扩展字段不兼容，原样重发只会再被拒一次
        detail = _extract_error(resp)
        if looks_like_refusal_text(detail):
            resp.close()
            _raise_with_detail(resp, detail)
        # 有的模型不认 thinking / stream_options，去掉扩展字段重试一次
        resp.close()
        resp = _session.post(url, json=_build_stream_body(eff, messages, False),
                             headers=headers, timeout=timeout, stream=True)
    if resp.status_code >= 400:
        _raise_with_detail(resp)

    try:
        last_data_t = time.monotonic()
        for line in _iter_sse_lines(resp):
            # 逐块检查取消信号。用 return 而非抛异常结束：finally 里的
            # resp.close() 会断开上游，未生成的 token 不再产生也不再计费。
            if is_cancelled(cancel_event):
                return
            # 2026-12-29 实测 DeepSeek 官方拥塞时回 HTTP 200 后只吐
            # `: keep-alive` 注释帧，一帧就重置一次 socket 读超时，导致
            # 60s 读超时永不触发、单轮干挂到 600s 保险丝。注释帧不算有效
            # 进展：超过 idle_limit 秒没有真实 SSE data 帧就抛 Timeout
            # 断流，按瞬时故障短拉黑并走原有降级链。
            if line.lstrip().startswith("data:"):
                last_data_t = time.monotonic()
            elif LLM_STREAM_IDLE_TIMEOUT > 0 and (
                    time.monotonic() - last_data_t) > LLM_STREAM_IDLE_TIMEOUT:
                raise requests.exceptions.Timeout(
                    "流式 %.0fs 无有效 data 数据（仅收到 keep-alive 心跳），主动断开"
                    % LLM_STREAM_IDLE_TIMEOUT)
            for kind, text in _parse_sse_line(line, eff["provider"],
                                              eff["model"]):
                yield kind, text
    finally:
        resp.close()


def call_llm_stream(messages, timeout=None, provider=None, model=None,
                    cancel_event=None, require_vision=False, strict=False):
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

    Ollama 走非流式，整体作为单个 content 块产出（行为与 call_llm 一致），
    该分支无法中断。
    timeout 在流式下是"两次数据块之间的最大间隔"，而非整次响应上限。

    require_vision=True：降级链只走能直接读图的候选。**带图的轮次必须置位**——
    messages 里塞的是 base64 多模态内容，纯文本 provider 收到不会报错而是挂死
    （见 `candidates`）。

    strict=True：只打调用方指定的那一个模型，失败不换家（见 `candidates`）。
    注意换模型的边界（"已吐过 content 就不换"）在严格模式下已经用不上——压根
    没有下一家可换，异常直接抛给调用方。
    """
    settings = _settings()
    timeout = timeout or settings["request_timeout"]
    # 元信息按「一次 call_llm_stream」清零：降级链换模型重试后，读到的是
    # 最后一次（也就是最终成功那次）的数字，正是诊断想要的口径。
    _stream_meta().update(finish_reason=None, reasoning_chars=0, content_chars=0)
    targets = list(_chain_targets(provider, model, require_vision, strict))
    last_err = None
    tried_official = False
    i = 0
    while i < len(targets):
        pid, mname = targets[i]
        i += 1
        if is_cancelled(cancel_event):
            return
        eff = get_effective_config(pid, mname)
        _log_effective(eff, stream=True, attempt=(i, len(targets)))
        started = time.time()
        for attempt in range(1, settings["retry_times"] + 1):
            spoke = False
            # 继承全局时先攒一小段正文再吐：中转站有时回 200 + 整段拒答话术，
            # 要赶在正文露出去之前认出来才能无感改打官方。
            refusal_scope = _refusal_fallback_scope(provider)
            pending = ""
            try:
                for kind, text in _stream_once(eff, messages, timeout, cancel_event):
                    if kind == "content" and refusal_scope:
                        pending += text
                        if looks_like_refusal_text(pending):
                            err = LLMRefusalError("LLM 返回拒答：" + pending.strip()[:120])
                            err.llm_refusal = True
                            raise err
                        if len(pending) < 120:
                            continue
                        text, pending = pending, ""
                    if kind == "content":
                        spoke = True
                    yield kind, text
                if pending:
                    if looks_like_refusal_text(pending):
                        err = LLMRefusalError("LLM 返回拒答：" + pending.strip()[:120])
                        err.llm_refusal = True
                        raise err
                    spoke = True
                    yield "content", pending
                _note_persona_used(pid, eff)
                return
            except Exception as e:
                if spoke:
                    raise
                last_err = e
                if _schedule_official_retry(e, provider, pid, mname, targets, i,
                                            tried_official, require_vision=require_vision):
                    tried_official = True
                    break
                if _is_refusal_error(e):
                    log.warning("[chain] %s / %s 拒答，不重试不拉黑：%s",
                                pid, mname, _brief(e, 100))
                    break
                wait = _retry_wait(attempt, started, e, settings)
                if wait is None:
                    if _is_unreachable(e):
                        log.warning("[chain] %s / %s 连不上，不重试，直接降级：%s",
                                    pid, mname, _brief(e, 80))
                    _mark_dead((pid, mname), _brief(e), ttl=_ttl_for(e, settings))
                    break
                log.warning("[retry] %s / %s 第 %d/%d 次失败：%s；%.1f 秒后再试",
                            pid, mname, attempt, settings["retry_times"],
                            _brief(e, 80), wait)
                if not _sleep_with_cancel(wait, cancel_event):
                    return
    if persona_chain_active():
        raise PersonaChainExhausted(
            str(last_err) if last_err else "扮演链路全部不可用",
            has_custom=bool(persona_customs())) from last_err
    raise last_err
