"""2026-12-29 回归测试：
- 流式只收 `: keep-alive` 心跳不收正文时按墙钟断开（不被心跳续命）；
- 正常 `data:` 流不受影响；
- 纯链接指令在抢并发槽之前直接回掉，不占 sem。
"""
import asyncio
import time
import types
import unittest
from unittest import mock

import requests

from app.integrations import llm
from app import qq_bot


class StreamKeepAliveTimeoutTest(unittest.TestCase):
    class _Resp:
        status_code = 200

        def __init__(self, lines, delay=0.0):
            self._lines = lines
            self._delay = delay
            self.closed = False

        def close(self):
            self.closed = True

        def iter_content(self, chunk_size=None):
            for line in self._lines:
                if self._delay:
                    time.sleep(self._delay)
                yield (line + "\n").encode("utf-8")

    def test_keepalive_only_raises_timeout_and_closes(self):
        resp = self._Resp([": keep-alive"] * 20, delay=0.03)
        with mock.patch.object(llm, "LLM_STREAM_IDLE_TIMEOUT", 0.15), \
             mock.patch.object(llm._session, "post", return_value=resp):
            gen = llm._stream_once({"provider": "deepseek", "base_url": "http://x",
                                    "model": "m", "api_key": "k"},
                                   [{"role": "user", "content": "hi"}], 60, None)
            with self.assertRaises(requests.exceptions.Timeout):
                list(gen)
        self.assertTrue(resp.closed)

    def test_real_data_flow_not_broken_by_keepalive(self):
        resp = self._Resp([
            ": keep-alive",
            'data: {"choices": [{"delta": {"content": "你"}}]}',
            ": keep-alive",
            'data: {"choices": [{"delta": {"content": "好"}}]}',
            "data: [DONE]",
        ])
        with mock.patch.object(llm, "LLM_STREAM_IDLE_TIMEOUT", 2.0), \
             mock.patch.object(llm._session, "post", return_value=resp):
            out = list(llm._stream_once(
                {"provider": "deepseek", "base_url": "http://x",
                 "model": "m", "api_key": "k"},
                [{"role": "user", "content": "hi"}], 60, None))
        self.assertEqual([t for k, t in out if k == "content"], ["你", "好"])
        self.assertTrue(resp.closed)


class FastLinkBeforeSemTest(unittest.TestCase):
    def _make_runner(self):
        class _BoomSem:
            async def __aenter__(self):
                raise AssertionError("纯链接指令不该碰并发信号量")

            async def __aexit__(self, *a):
                return False

        bot = types.SimpleNamespace(sem=_BoomSem())
        return qq_bot.SessionRunner(bot, "private_999999001", "private", "999999001")

    def test_runbench_command_bypasses_sem(self):
        runner = self._make_runner()
        async def _go():
            runner.debounce = 0.01
            runner.submit("/跑图台")
            await runner._task

        with mock.patch.object(qq_bot.qq_api, "send_private", return_value=[1]) as send, \
             mock.patch("app.features.image.direct_gen._runbench_text",
                        return_value="跑图台：https://example.test/runbench?k=abc"):
            asyncio.run(_go())
        self.assertTrue(send.called)
        self.assertIn("https://example.test/runbench?k=abc", send.call_args.args[1])
        self.assertEqual(runner.state, "idle")
        self.assertEqual(runner._pending, [])

    def test_non_command_text_does_not_match_fastlink(self):
        runner = self._make_runner()
        with mock.patch.object(qq_bot.qq_api, "send_private") as send:
            handled = runner._try_fast_link({"text": "帮我画一张跑图台的截图"})
        self.assertFalse(handled)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
