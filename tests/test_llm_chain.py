# -*- coding: utf-8 -*-
"""主备模型降级链测试（app/llm.py）。

覆盖：链解析、候选顺序（管理页指定的排链头、链内去重）、失败后拉黑与到期
恢复、下次请求跳过拉黑项、流式/非流式的降级，以及两条**不该切换**的红线
——已经吐过正文、用户点了停止。这两条防的是「换个模型重来」把用户看到的
话劈成两段，或者为一个没人等的请求白花钱。
"""

import json
import threading
import time
import unittest
from unittest import mock

import app.config as config
import app.llm as llm


def _sse(*texts):
    """构造 content 增量帧 + [DONE]。"""
    out = ["data: " + json.dumps({"choices": [{"delta": {"content": t}}]},
                                 ensure_ascii=False) for t in texts]
    out.append("data: [DONE]")
    return out


class _Resp:
    """假的 requests 响应。"""

    def __init__(self, status=200, lines=(), payload=None, reason="OK"):
        self.status_code = status
        self.reason = reason
        self.request = mock.Mock(url="https://example.invalid/chat/completions")
        self.elapsed = mock.Mock(total_seconds=lambda: 0.1)
        self._lines = list(lines)
        self._payload = payload if payload is not None else {
            "error": {"message": "余额不足"}}
        self.closed = False

    def iter_content(self, chunk_size=None):
        for line in self._lines:
            yield (line + "\n").encode("utf-8")

    def json(self):
        return self._payload

    def close(self):
        self.closed = True


class _CutResp(_Resp):
    """吐一块就断的流：模拟中途超时 / 连接被掐。"""

    def __init__(self, kind="content", text="半截"):
        super().__init__(lines=())
        self._key = "reasoning_content" if kind == "reasoning" else "content"
        self._text = text

    def iter_content(self, chunk_size=None):
        yield ("data: " + json.dumps(
            {"choices": [{"delta": {self._key: self._text}}]},
            ensure_ascii=False) + "\n").encode("utf-8")
        raise RuntimeError("连接被掐断")


class _ChainBase(unittest.TestCase):
    """把链固定成 volc:a → scnet2:b，并清掉跨用例的拉黑状态。"""

    CHAIN = "volc:a,scnet2:b"

    def setUp(self):
        llm.reset_chain_state()
        self.addCleanup(llm.reset_chain_state)
        p = mock.patch.object(llm, "LLM_FALLBACK_CHAIN", self.CHAIN)
        p.start()
        self.addCleanup(p.stop)

    def _patch_post(self, responses):
        """按顺序把响应发给每一次请求；用完最后一条就一直用它。"""
        calls = []

        def fake_post(url, **kwargs):
            calls.append({"url": url, "kwargs": kwargs})
            idx = min(len(calls) - 1, len(responses) - 1)
            return responses[idx]

        p = mock.patch.object(llm._session, "post", fake_post)
        p.start()
        self.addCleanup(p.stop)
        return calls


class OutboundProxyTest(unittest.TestCase):
    """出网口必须无视本机系统代理。

    本机常驻 Clash 类工具会把代理写进注册表；代理进程一旦换端口或被杀，
    requests 的默认行为就会去连那个没人监听的端口，于是**所有 provider 一起
    ProxyError**——表现成"模型全挂了"，换哪家都救不回来（2026-09-26 实撞：
    注册表指向 127.0.0.1:65532，该端口无监听）。所以 llm / vision 的出网必须
    显式 trust_env=False，与 qq_api / comfy_src / image_out / model_catalog 一致。
    """

    def test_llm_session_ignores_system_proxy(self):
        self.assertFalse(llm._session.trust_env)

    def test_vision_session_ignores_system_proxy(self):
        from app import vision
        self.assertFalse(vision._session.trust_env)


class ParseChainTest(unittest.TestCase):
    def test_parses_pairs(self):
        self.assertEqual(llm.parse_chain("volc:a,scnet2:b"),
                         [("volc", "a"), ("scnet2", "b")])

    def test_tolerates_spaces_and_blank_items(self):
        self.assertEqual(llm.parse_chain(" volc : a ,, scnet2:b ,"),
                         [("volc", "a"), ("scnet2", "b")])

    def test_bare_provider_uses_its_default_model(self):
        self.assertEqual(llm.parse_chain("volc"),
                         [("volc", config.PROVIDERS["volc"]["model"])])

    def test_unknown_provider_is_dropped(self):
        self.assertEqual(llm.parse_chain("nope:x,volc:a"), [("volc", "a")])

    def test_empty_means_no_chain(self):
        self.assertEqual(llm.parse_chain(""), [])
        self.assertEqual(llm.parse_chain(None), [])


class CandidatesTest(_ChainBase):
    def test_configured_model_leads_the_chain(self):
        # 管理页配了 scnet2:b → 它排链头，链里重复的那项去掉
        self.assertEqual(llm.candidates("scnet2", "b"),
                         [("scnet2", "b"), ("volc", "a")])

    def test_without_provider_chain_starts_at_first_item(self):
        self.assertEqual(llm.candidates(), [("volc", "a"), ("scnet2", "b")])

    def test_unknown_provider_is_ignored(self):
        self.assertEqual(llm.candidates("nope", "x"),
                         [("volc", "a"), ("scnet2", "b")])

    def test_banned_candidate_is_skipped(self):
        llm._mark_dead(("volc", "a"), "额度不足")
        self.assertEqual(llm.candidates(), [("scnet2", "b")])

    def test_all_banned_falls_back_to_full_chain(self):
        for key in (("volc", "a"), ("scnet2", "b")):
            llm._mark_dead(key, "x")
        # 全拉黑说明情况变了（额度刚到账之类），照原样全试一遍比直接报错好
        self.assertEqual(llm.candidates(), [("volc", "a"), ("scnet2", "b")])

    def test_expired_ban_stops_counting(self):
        with mock.patch.object(llm, "LLM_FALLBACK_TTL", 0):
            llm._mark_dead(("volc", "a"), "x")
        self.assertEqual(llm.candidates(), [("volc", "a"), ("scnet2", "b")])

    def test_ban_is_shared_across_threads(self):
        t = threading.Thread(target=llm._mark_dead,
                             args=(("volc", "a"), "额度不足"))
        t.start()
        t.join()
        self.assertEqual(llm.candidates(), [("scnet2", "b")])


class RateLimitBanTest(_ChainBase):
    """429（频率/额度到顶）要拉黑一整天，而不是默认的 600 秒。

    429 不是「这条请求失败」，是「这家这一阵都不给了」——免费额度按天重置，
    600 秒后重试纯属白撞。拉黑一整天，让降级链直接把请求交给还能用的模型。
    其余失败（网络抖动、模型退役）保持短 TTL，到期自愈，不用重启进程。
    """

    def test_rate_limit_ttl_defaults_to_a_full_day(self):
        self.assertEqual(config.LLM_RATE_LIMIT_TTL, 86400)

    def test_429_error_gets_the_long_ttl(self):
        err = RuntimeError("LLM 请求失败 HTTP 429 Too Many Requests @https://x")
        self.assertEqual(llm._ttl_for(err), llm.LLM_RATE_LIMIT_TTL)

    def test_other_error_gets_the_short_ttl(self):
        self.assertEqual(llm._ttl_for(RuntimeError("HTTP 500 Server Error")),
                         llm.LLM_FALLBACK_TTL)

    def test_explicit_ttl_overrides_the_default(self):
        before = time.time()
        llm._mark_dead(("volc", "a"), "x", ttl=123)
        remain = llm._DEAD[("volc", "a")] - before
        self.assertAlmostEqual(remain, 123, delta=5)

    def test_mark_dead_without_ttl_uses_the_short_default(self):
        before = time.time()
        llm._mark_dead(("volc", "a"), "额度不足")
        remain = llm._DEAD[("volc", "a")] - before
        self.assertAlmostEqual(remain, llm.LLM_FALLBACK_TTL, delta=5)

    def test_429_through_stream_bans_for_a_day(self):
        before = time.time()
        self._patch_post([_Resp(status=429, reason="Too Many Requests"),
                          _Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        remain = llm._DEAD[("volc", "a")] - before
        self.assertGreater(remain, llm.LLM_RATE_LIMIT_TTL - 10)

    def test_429_through_sync_bans_for_a_day(self):
        before = time.time()
        self._patch_post([_Resp(status=429, reason="Too Many Requests"),
                          _Resp(payload={"choices": [
                              {"message": {"content": "ok"}}]})])
        llm.call_llm([{"role": "user", "content": "hi"}])
        remain = llm._DEAD[("volc", "a")] - before
        self.assertGreater(remain, llm.LLM_RATE_LIMIT_TTL - 10)

    def test_non_429_failure_keeps_the_short_ban(self):
        before = time.time()
        self._patch_post([_Resp(status=500, reason="Server Error"),
                          _Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        remain = llm._DEAD[("volc", "a")] - before
        self.assertLess(remain, llm.LLM_FALLBACK_TTL + 10)


class StreamFallbackTest(_ChainBase):
    def test_falls_through_to_next_candidate(self):
        self._patch_post([_Resp(status=429, reason="Too Many Requests"),
                          _Resp(lines=_sse("备胎的回复"))])
        out = list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(out, [("content", "备胎的回复")])

    def test_failed_candidate_is_banned(self):
        self._patch_post([_Resp(status=429), _Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertGreater(llm._DEAD.get(("volc", "a"), 0), 0)

    def test_success_leaves_no_ban(self):
        self._patch_post([_Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(llm._DEAD, {})

    def test_next_call_skips_the_banned_candidate(self):
        calls = self._patch_post([_Resp(status=429),
                                  _Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(len(calls), 2)
        backup_url = calls[1]["url"]

        before = len(calls)
        list(llm.call_llm_stream([{"role": "user", "content": "再来一句"}]))
        # 主模型已被拉黑：这一次直接打备胎，不用先白撞一次
        self.assertEqual(len(calls) - before, 1)
        self.assertEqual(calls[-1]["url"], backup_url)

    def test_content_already_spoken_does_not_switch(self):
        # 正文都吐出来了，换模型重来会让群里看到两段接不上的话
        calls = self._patch_post([_CutResp(kind="content"),
                                  _Resp(lines=_sse("不该出现"))])
        with self.assertRaises(RuntimeError):
            list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(len(calls), 1)

    def test_reasoning_alone_still_allows_switch(self):
        # 思考内容只是展示，不算开工——卡在这里更应该换一个模型重想
        self._patch_post([_CutResp(kind="reasoning"),
                          _Resp(lines=_sse("备胎的回复"))])
        out = list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(out, [("reasoning", "半截"), ("content", "备胎的回复")])

    def test_all_failed_raises_the_last_error(self):
        self._patch_post([_Resp(status=500, reason="Server Error"),
                          _Resp(status=503, reason="Unavailable")])
        with self.assertRaises(RuntimeError) as cm:
            list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertIn("503", str(cm.exception))

    def test_cancel_tries_nothing(self):
        calls = self._patch_post([_Resp(lines=_sse("x"))])
        ev = threading.Event()
        ev.set()
        out = list(llm.call_llm_stream([{"role": "user", "content": "hi"}],
                                       cancel_event=ev))
        self.assertEqual(out, [])
        self.assertEqual(calls, [])

    def test_timeout_is_passed_to_each_attempt(self):
        calls = self._patch_post([_Resp(status=429), _Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}]))
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assertEqual(c["kwargs"]["timeout"], llm.LLM_REQUEST_TIMEOUT)

    def test_explicit_timeout_wins(self):
        calls = self._patch_post([_Resp(lines=_sse("ok"))])
        list(llm.call_llm_stream([{"role": "user", "content": "hi"}],
                                 timeout=7))
        self.assertEqual(calls[0]["kwargs"]["timeout"], 7)


class CallLlmFallbackTest(_ChainBase):
    def _ok(self, text):
        return _Resp(payload={"choices": [{"message": {"content": text}}]})

    def test_falls_through_and_returns_text(self):
        self._patch_post([_Resp(status=429, reason="Too Many Requests"),
                          self._ok("备胎回复")])
        self.assertEqual(llm.call_llm([{"role": "user", "content": "hi"}]),
                         "备胎回复")

    def test_all_failed_raises_the_last_error(self):
        self._patch_post([_Resp(status=500, reason="Server Error"),
                          _Resp(status=402, reason="Payment Required")])
        with self.assertRaises(RuntimeError) as cm:
            llm.call_llm([{"role": "user", "content": "hi"}])
        self.assertIn("402", str(cm.exception))

    def test_timeout_passed_to_each_attempt(self):
        calls = self._patch_post([_Resp(status=429), self._ok("ok")])
        llm.call_llm([{"role": "user", "content": "hi"}])
        self.assertEqual([c["kwargs"]["timeout"] for c in calls],
                         [llm.LLM_REQUEST_TIMEOUT, llm.LLM_REQUEST_TIMEOUT])

    def test_explicit_timeout_wins(self):
        calls = self._patch_post([self._ok("ok")])
        llm.call_llm([{"role": "user", "content": "hi"}], timeout=9)
        self.assertEqual(calls[0]["kwargs"]["timeout"], 9)


class EmptyChainTest(_ChainBase):
    CHAIN = ""

    def test_no_chain_and_no_provider_uses_env_default(self):
        eff = llm.get_effective_config(None, None)
        self.assertEqual(llm._chain_targets(None, None),
                         [(eff["provider"], eff["model"])])

    def test_explicit_provider_still_wins_when_chain_empty(self):
        self.assertEqual(llm.candidates("volc", "m"), [("volc", "m")])


class DefaultChainTest(unittest.TestCase):
    """**线上那条链长什么样**（不 patch，读真实配置）。

    2026-10-29 用户拍板：「把这个（hfapi 网关）作为小小怪的降级链路的第一
    优先级，然后火山引擎和超算的降级链路可以去掉了，这两个没 token 了，
    我说的是公共的部分哈」。
    2026-11-16 用户再指定顺序：① 中转站 hfapi ② DeepSeek 官方 ③ 小米 MiMo
    （原先是 hfapi → mimo → deepseek，官方与 mimo 对调）。

    这条测试锁的就是那句话。它读的是**实际生效**的 `LLM_FALLBACK_CHAIN`
    ——`.env` 里有一条显式值会覆盖 `config.py` 的默认值，两边都必须长这样，
    所以这里不 mock，谁写回去就红给谁看。

    **为什么值得专门锁**：把一家没额度的 provider 写回链头，不会有任何报错，
    只会让每次请求先白撞一次 429；而 429 会被拉黑一整天，日志里天天刷同一行。
    功能看着「正常」（后面还有兜底），只是每次多等一个来回。
    """

    # 用户明确说没 token 的两家（连带它们的变体）。
    RETIRED = {"volc", "doubao", "scnet", "scnet2"}

    def test_head_is_the_hfapi_gateway(self):
        chain = llm.parse_chain(config.LLM_FALLBACK_CHAIN)
        self.assertTrue(chain, "降级链是空的")
        self.assertEqual(chain[0], ("hfapi", "deepseek-v4.1-flash"),
                         "链头必须是 hfapi 网关的 deepseek-v4.1-flash")

    def test_retired_providers_are_gone(self):
        chain = llm.parse_chain(config.LLM_FALLBACK_CHAIN)
        bad = [c for c in chain if c[0] in self.RETIRED]
        self.assertEqual(bad, [],
                         "火山/超算已经没额度，不该再出现在公共降级链里：%r" % (bad,))

    def test_lower_fallbacks_are_kept(self):
        """摘掉两家之后仍要留保底——链只剩一项等于关掉降级。"""
        chain = [c[0] for c in llm.parse_chain(config.LLM_FALLBACK_CHAIN)]
        self.assertIn("mimo", chain)
        self.assertIn("deepseek", chain)

    def test_official_deepseek_ranks_before_mimo(self):
        """2026-11-16 用户指定：中转站 → DeepSeek 官方 → 小米 MiMo。

        只是两个兜底项对调，写反了不会有任何报错，只会静默改掉 hfapi
        403/429 之后先走谁——所以得像链头一样锁死顺序。
        """
        chain = llm.parse_chain(config.LLM_FALLBACK_CHAIN)
        self.assertEqual(chain[:3],
                         [("hfapi", "deepseek-v4.1-flash"),
                          ("deepseek", "deepseek-flash"),
                          ("mimo", "mimo-v2.6-flash")])

    def test_hfapi_provider_is_registered(self):
        cfg = config.PROVIDERS.get("hfapi")
        self.assertIsNotNone(cfg, "hfapi 没进 PROVIDERS，parse_chain 会把它丢掉")
        self.assertEqual(cfg["base_url"], "https://hfapi.cloud/v1")
        self.assertEqual(cfg["model"], "deepseek-v4.1-flash")

    def test_hfapi_is_marked_as_vision(self):
        """实测能读图（喂一张写着 HELLO 42 的图，回的就是它）。

        标错的两种代价不对称：真能读图标成 False 只是多跑一道识图预处理；
        不能读图标成 True 会把 base64 塞进纯文本模型、整条请求挂死
        （火山那条线就是这么死的，见 config.PROVIDERS 里的注释）。
        """
        self.assertTrue(config.PROVIDERS["hfapi"]["vision"])
        self.assertTrue(config.provider_vision("hfapi", "deepseek-v4.1-flash"))

    def test_hfapi_gets_the_extra_fields(self):
        """thinking / stream_options 实测都收，不进白名单就拿不到 usage。"""
        self.assertIn("hfapi", llm._EXTRA_FIELDS_PROVIDERS)


class LogFormatTest(unittest.TestCase):
    """模型调用行走的是 logging（logger 名 `llm`），不是 print。

    这是刻意换的：print 落 stdout，输出一旦被重定向/管道接管就是块缓冲，
    `logging` 的行还在、这些行却要攒满 8KB 才吐——2026-09-27 用户报
    「看不到模型调用日志」就是这个原因（见 app/logsetup.py）。
    """

    def test_attempt_is_shown(self):
        eff = {"provider": "volc", "model": "m"}
        with self.assertLogs("llm", level="INFO") as cm:
            llm._log_effective(eff, stream=True, attempt=(2, 3))
        line = cm.output[0]
        self.assertIn("stream [2/3]", line)
        self.assertIn("volc / m", line)

    def test_without_attempt_has_no_index(self):
        """不带序号时不出现 [n/m]——链只有一项时别让日志看着像降级过。"""
        eff = {"provider": "volc", "model": "m"}
        with self.assertLogs("llm", level="INFO") as cm:
            llm._log_effective(eff, stream=False)
        line = cm.output[0]
        self.assertIn("sync", line)
        self.assertNotIn("[1/", line)


if __name__ == "__main__":
    unittest.main()
