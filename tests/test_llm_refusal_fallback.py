# -*- coding: utf-8 -*-
"""中转站内容拒答 → 官方 DeepSeek 同请求重放（2026-12-20）。

背景：hfapi 中转站对部分改图/聊天请求直接回 HTTP 400
「Inappropriate input/output rejected for security reasons」，或回 200 +
整段「改图请求未能成功，请重试」。以前这被当普通失败抛给用户；现在继承全局
（未点名 provider）时要把同一份 messages 原样再发给官方 DeepSeek 一次。
"""

import json
import unittest
from unittest import mock

import app.integrations.llm as llm


def _sse(*texts):
    out = ["data: " + json.dumps({"choices": [{"delta": {"content": t}}]},
                                 ensure_ascii=False) for t in texts]
    out.append("data: [DONE]")
    return out


class _Resp:
    def __init__(self, status=200, lines=(), payload=None, reason="OK"):
        self.status_code = status
        self.reason = reason
        self.request = mock.Mock(url="https://example.invalid/chat/completions")
        self.elapsed = mock.Mock(total_seconds=lambda: 0.1)
        self._lines = list(lines)
        self._payload = payload if payload is not None else {
            "error": {"message": "余额不足"}}

    def iter_content(self, chunk_size=None):
        for line in self._lines:
            yield (line + "\n").encode("utf-8")

    def json(self):
        return self._payload

    def close(self):
        pass


def _ok(text):
    return _Resp(payload={"choices": [{"message": {"content": text}}]})


def _refuse(status=400, detail="上游返回 400：Inappropriate input/output rejected for security reasons"):
    return _Resp(status=status, reason="Bad Request",
                 payload={"error": {"message": detail}})


class RefusalFallbackTest(unittest.TestCase):
    MESSAGES = [{"role": "user", "content": "原请求：把手改成插兜"}]

    def setUp(self):
        llm.reset_chain_state()
        self.addCleanup(llm.reset_chain_state)
        self.settings = {
            "provider": "cx_relay",
            "model": "m-relay",
            "vision_provider": "deepseek",
            "vision_model": "deepseek-flash",
            "fallback_chain": "cx_relay:m-relay,deepseek:deepseek-flash",
            "fallback_enabled": False,          # 全局降级链关着也要能拒答补打官方
            "request_timeout": 5,
            "judge_timeout": 5,
            "fallback_ttl": 3600,
            "rate_limit_ttl": 30,
            "concurrency_ttl": 60,
            "retry_times": 2,
            "retry_delay": 0,
            "retry_budget": 10,
        }
        p = mock.patch.object(llm, "_settings", side_effect=lambda: dict(self.settings))
        p.start()
        self.addCleanup(p.stop)
        providers = {
            "cx_relay": {"base_url": "https://relay.invalid/v1", "model": "m-relay",
                         "api_key": "k1", "vision": False, "reasoning_effort": ""},
            "deepseek": {"base_url": "https://api.deepseek.invalid",
                         "model": "deepseek-flash", "api_key": "k2",
                         "vision": True, "reasoning_effort": ""},
        }
        d = mock.patch.dict(llm.PROVIDERS, providers)
        d.start()
        self.addCleanup(d.stop)

    def _patch_post(self, responses):
        calls = []

        def fake_post(url, **kwargs):
            calls.append({"url": url, "body": kwargs.get("json")})
            idx = min(len(calls) - 1, len(responses) - 1)
            return responses[idx]

        p = mock.patch.object(llm._session, "post", fake_post)
        p.start()
        self.addCleanup(p.stop)
        return calls

    def test_http_400_refusal_retries_official_with_same_messages(self):
        calls = self._patch_post([_refuse(), _ok("官方回复")])
        out = llm.call_llm(self.MESSAGES)
        self.assertEqual(out, "官方回复")
        self.assertEqual(len(calls), 2)
        self.assertIn("relay.invalid", calls[0]["url"])
        self.assertIn("api.deepseek.invalid", calls[1]["url"])
        self.assertEqual(calls[1]["body"]["messages"], self.MESSAGES)
        self.assertEqual(llm._DEAD, {})        # 拒答不拉黑中转站

    def test_200_refusal_text_retries_official(self):
        calls = self._patch_post([_ok("改图请求未能成功，请重试"), _ok("官方回复")])
        self.assertEqual(llm.call_llm(self.MESSAGES), "官方回复")
        self.assertEqual(len(calls), 2)

    def test_stream_400_refusal_retries_official(self):
        calls = self._patch_post([_refuse(), _Resp(lines=_sse("官方回复"))])
        out = list(llm.call_llm_stream(self.MESSAGES))
        self.assertEqual(out, [("content", "官方回复")])
        self.assertEqual(len(calls), 2)        # 不为去掉扩展字段再重发一次拒答请求
        self.assertEqual(calls[1]["body"]["messages"], self.MESSAGES)
        self.assertEqual(llm._DEAD, {})

    def test_stream_200_refusal_text_is_not_shown_and_retries_official(self):
        calls = self._patch_post([
            _Resp(lines=_sse("改图请求未能成功，", "请重试")),
            _Resp(lines=_sse("官方", "回复")),
        ])
        out = list(llm.call_llm_stream(self.MESSAGES))
        self.assertEqual(out, [("content", "官方回复")])
        self.assertEqual(len(calls), 2)

    def test_official_refusal_also_fails_without_loop(self):
        calls = self._patch_post([_refuse(), _refuse()])
        with self.assertRaises(RuntimeError):
            llm.call_llm(self.MESSAGES)
        self.assertEqual(len(calls), 2)
        self.assertEqual(llm._DEAD, {})

    def test_explicit_provider_stays_strict_no_official_retry(self):
        calls = self._patch_post([_refuse()])
        with self.assertRaises(RuntimeError):
            llm.call_llm(self.MESSAGES, provider="cx_relay", strict=True)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()