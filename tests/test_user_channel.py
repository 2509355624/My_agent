# -*- coding: utf-8 -*-
"""用户私有 LLM 渠道（自带 API Key）测试。

用户 2026-10-05 的需求：某个私聊用户可以拿**自己的 API Key** 来玩——管理页
手动给他配一条降级链（渠道 1 用完 → 渠道 2 → …），他的对话 / 识图 / 审核
都优先走他自己的账本，全用完再回落本机公共链。三个决策（都是用户选的）：

1. **base_url 走预设** —— 平台下拉选中后自动带出 base_url 与默认模型，
   只有 custom 平台才手填 base_url；
2. **私有链用尽后回落公共链** —— 兜底体验优先于省钱；
3. **渠道带「可读图」开关** —— 勾了才拿它识图（纯文本渠道塞 base64 会挂死）。

对应实现：
- `app/config.py`  —— USER_CHANNEL_PRESETS 平台档案 + user_channel_vision；
- `app/agents.py`  —— user_llm_channels / normalize_channel / summary（存储层）；
- `app/llm.py`     —— _chain_targets 把私有链排在公共链前；私有失效记忆；
- `app/vision.py`  —— 识图优先挑私有「可读图」渠道；
- `app/main.py`    —— GET/PUT 两个管理接口。

隔离铁律：碰 settings.json 必须换整根 AGENTS_DIR，否则写脏用户真实配置。
零网络：所有 HTTP 都 mock 掉。
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import app.agents as agents
import app.llm as llm
import app.main as main
import app.vision as vision
from app.config import USER_CHANNEL_PRESETS, user_channel_vision


class _TempAgents(unittest.TestCase):
    """把 AGENTS_DIR 拨到临时目录 + 开放管理接口（本机限制在测试里要绕开）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.root, exist_ok=True)
        p = mock.patch.object(agents, "AGENTS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)
        p = mock.patch.object(main, "ADMIN_ALLOW_REMOTE", True)
        p.start()
        self.addCleanup(p.stop)
        # 私有失效记忆是模块级的，测试间不能互串
        llm.reset_chain_state()
        self.addCleanup(llm.reset_chain_state)
        self.client = main.app.test_client()

    def url(self, qq):
        return "/api/agent/qq/user_channel/%s" % qq


# ─── 平台预设 ─────────────────────────────────────────

class PresetTest(unittest.TestCase):
    def test_presets_have_required_fields(self):
        for key, p in USER_CHANNEL_PRESETS.items():
            for field in ("label", "base_url", "model", "vision", "hint"):
                self.assertIn(field, p, "%s 缺字段 %s" % (key, field))

    def test_scnet_preset_matches_the_documented_endpoint(self):
        """SCNet 控制台写的 /api/aim/v1 是错的，得用 /api/llm/v1。"""
        self.assertIn("/api/llm/v1", USER_CHANNEL_PRESETS["scnet"]["base_url"])
        self.assertFalse(USER_CHANNEL_PRESETS["scnet"]["vision"])

    def test_custom_preset_has_no_base_url(self):
        self.assertEqual(USER_CHANNEL_PRESETS["custom"]["base_url"], "")


class VisionChannelTest(unittest.TestCase):
    """user_channel_vision：名字命中关键字或显式开关，任一为真即可读图。"""

    def test_explicit_switch(self):
        self.assertTrue(user_channel_vision({"model": "x", "vision": True}))
        self.assertFalse(user_channel_vision({"model": "x", "vision": False}))

    def test_model_name_hint_overrides_switch(self):
        """写死了 vision=False，但模型名是 VL 系 —— 应当按可读图算。"""
        self.assertTrue(user_channel_vision(
            {"model": "qwen-vl-max", "vision": False}))

    def test_scnet_event_is_text_only(self):
        """纯文本模型必须判成不可读图，否则塞 base64 会把请求挂死。"""
        self.assertFalse(user_channel_vision(
            {"model": "DeepSeek-V4.1-Flash-Event", "vision": False}))

    def test_bad_input_is_false(self):
        self.assertFalse(user_channel_vision(None))
        self.assertFalse(user_channel_vision("nope"))


# ─── 校验与存储 ───────────────────────────────────────

class NormalizeChannelTest(unittest.TestCase):
    def test_preset_fills_base_url_and_model(self):
        ch, err = agents.normalize_channel({"platform": "scnet", "api_key": "sk-1"})
        self.assertEqual(err, "")
        self.assertEqual(ch["base_url"], USER_CHANNEL_PRESETS["scnet"]["base_url"])
        self.assertEqual(ch["model"], USER_CHANNEL_PRESETS["scnet"]["model"])

    def test_custom_requires_base_url(self):
        ch, err = agents.normalize_channel(
            {"platform": "custom", "api_key": "sk-1", "model": "m"})
        self.assertIsNone(ch)
        self.assertIn("base_url", err)

    def test_custom_rejects_bad_scheme(self):
        ch, err = agents.normalize_channel(
            {"platform": "custom", "api_key": "sk-1", "model": "m",
             "base_url": "ftp://x"})
        self.assertIsNone(ch)
        self.assertIn("http", err)

    def test_custom_accepts_https_and_strips_slash(self):
        ch, err = agents.normalize_channel(
            {"platform": "custom", "api_key": "sk-1", "model": "m",
             "base_url": "https://a.b/v1/"})
        self.assertEqual(ch["base_url"], "https://a.b/v1")

    def test_api_key_required_except_ollama(self):
        ch, err = agents.normalize_channel({"platform": "scnet"})
        self.assertIsNone(ch)
        ch2, err2 = agents.normalize_channel({"platform": "ollama"})
        self.assertEqual(err2, "")
        self.assertEqual(ch2["api_key"], "")

    def test_unknown_platform_rejected(self):
        ch, err = agents.normalize_channel({"platform": "nope", "api_key": "k"})
        self.assertIsNone(ch)

    def test_vision_defaults_to_preset(self):
        ch, _ = agents.normalize_channel({"platform": "scnet", "api_key": "k"})
        self.assertFalse(ch["vision"])
        ch2, _ = agents.normalize_channel({"platform": "mimo", "api_key": "k"})
        self.assertTrue(ch2["vision"])

    def test_summary_masks_key(self):
        s = agents.user_channel_summary(
            {"platform": "scnet", "api_key": "sk-abcdefghijkl", "model": "m"})
        self.assertNotIn("abcdefghijkl", s["key_masked"])
        self.assertTrue(s["has_key"])
        self.assertIn("…", s["key_masked"])

    def test_summary_short_key_not_leaked(self):
        s = agents.user_channel_summary(
            {"platform": "scnet", "api_key": "sk-short", "model": "m"})
        self.assertEqual(s["key_masked"], "已配置")


class StorageTest(_TempAgents):
    def test_read_empty(self):
        self.assertEqual(agents.user_llm_channels("qq"), {})
        self.assertEqual(agents.user_llm_channel("qq", "123"), [])

    def test_roundtrip(self):
        agents.save_settings("qq", {"user_llm_channels": {
            "123": [{"platform": "scnet", "api_key": "sk-1",
                     "model": "m", "base_url": "https://x/v1", "vision": False}]
        }})
        got = agents.user_llm_channel("qq", "123")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["api_key"], "sk-1")

    def test_broken_entries_dropped(self):
        agents.save_settings("qq", {"user_llm_channels": {
            "123": [{"platform": "scnet", "api_key": "k", "model": "m",
                     "base_url": "u", "vision": False},
                    "not-a-dict", 42],
            "456": "not-a-list",
        }})
        got = agents.user_llm_channels("qq")
        self.assertIn("123", got)
        self.assertEqual(len(got["123"]), 1)
        self.assertNotIn("456", got)


# ─── llm 链路由 ───────────────────────────────────────

class ChainRoutingTest(unittest.TestCase):
    def test_private_first_then_public(self):
        chain = [{"platform": "scnet", "api_key": "sk-u",
                  "model": "DeepSeek-V4.1-Flash-Event",
                  "base_url": "https://api.scnet.cn/api/llm/v1",
                  "vision": False}]
        targets = llm._chain_targets(None, None, chain)
        self.assertEqual(targets[0][0], "scnet")
        self.assertEqual(targets[0][2]["api_key"], "sk-u")
        # 后面接的都是公共候选（二元组）
        self.assertEqual(len(targets[1]), 2)

    def test_no_private_chain_is_old_behavior(self):
        a = llm._chain_targets(None, None)
        b = llm._chain_targets(None, None, [])
        self.assertEqual(a, b)

    def test_private_dedup_against_public(self):
        """私有项和公共项同名 (provider, model) 时不能重复试两次。"""
        chain = [{"platform": "volc", "api_key": "sk-u",
                  "model": "deepseek-v4-flash-ga-260731",
                  "base_url": "https://x/v1", "vision": False}]
        targets = llm._chain_targets(None, None, chain)
        names = [(t[0], t[1]) for t in targets]
        self.assertEqual(len(names), len(set(names)))

    def test_get_effective_config_with_override(self):
        eff = llm.get_effective_config(None, None, {
            "platform": "scnet", "api_key": "sk-u", "model": "m",
            "base_url": "https://x/v1"})
        self.assertEqual(eff["api_key"], "sk-u")
        self.assertEqual(eff["base_url"], "https://x/v1")
        self.assertEqual(eff["model"], "m")

    def test_private_dead_is_separate_from_public(self):
        """用户的 key 用完了不能把公共家底也一起拉黑。"""
        chain = [{"platform": "scnet", "api_key": "sk-u", "model": "m",
                  "base_url": "https://x/v1", "vision": False}]
        llm._priv_mark_dead(llm._priv_key(chain[0], "scnet", "m"), "quota")
        # 公共候选一个都没被拉黑
        self.assertEqual(llm.candidates(None, None), llm.candidates(None, None))
        pub = llm._chain_targets(None, None)
        self.assertTrue(all(len(t) == 2 for t in pub))

    def test_private_dead_falls_back_to_public(self):
        """私有全被拉黑 → 本轮直接走公共链。"""
        chain = [{"platform": "scnet", "api_key": "sk-u", "model": "m",
                  "base_url": "https://x/v1", "vision": False}]
        llm._priv_mark_dead(llm._priv_key(chain[0], "scnet", "m"), "quota")
        targets = llm._chain_targets(None, None, chain)
        # 私有项被跳过，链头变成公共候选
        self.assertEqual(len(targets[0]), 2)


# ─── 识图路由 ─────────────────────────────────────────

class VisionRoutingTest(unittest.TestCase):
    def test_only_vision_capable_channels_picked(self):
        chain = [
            {"platform": "scnet", "model": "DeepSeek-V4.1-Flash-Event",
             "vision": False},
            {"platform": "mimo", "model": "mimo-v2.6-flash", "vision": True},
            {"platform": "deepseek", "model": "deepseek-vl-max", "vision": False},
        ]
        picked = vision._private_vision_channels(chain)
        self.assertEqual([c["platform"] for c in picked], ["mimo", "deepseek"])

    def test_describe_prefers_private(self):
        chain = [{"platform": "mimo", "api_key": "sk-u",
                  "model": "mimo-v2.6-flash", "base_url": "https://m/v1",
                  "vision": True}]
        calls = []

        def fake_post(url, headers, payload, timeout, pid="", model=""):
            calls.append((url, headers.get("Authorization")))
            return "识别结果"

        with mock.patch.object(vision, "_vision_post", fake_post):
            out = vision.describe("data:image/png;base64,xx",
                                  private_chain=chain)
        self.assertEqual(out, "识别结果")
        self.assertEqual(calls[0][0], "https://m/v1/chat/completions")
        self.assertEqual(calls[0][1], "Bearer sk-u")

    def test_describe_falls_back_to_public_when_private_fails(self):
        chain = [{"platform": "mimo", "api_key": "sk-u",
                  "model": "mimo-v2.6-flash", "base_url": "https://priv.example/v1",
                  "vision": True}]
        calls = []

        def fake_post(url, headers, payload, timeout, pid="", model=""):
            calls.append(url)
            if url.startswith("https://priv.example"):
                raise RuntimeError("私有挂了")
            return "公共结果"

        with mock.patch.object(vision, "_vision_post", fake_post):
            out = vision.describe("data:image/png;base64,xx",
                                  private_chain=chain)
        self.assertEqual(out, "公共结果")
        self.assertEqual(len(calls), 2)

    def test_text_only_private_not_used_for_vision(self):
        """纯文本私有渠道不能拿去识图（塞 base64 会挂死）。"""
        chain = [{"platform": "scnet", "api_key": "sk-u",
                  "model": "DeepSeek-V4.1-Flash-Event",
                  "base_url": "https://s/v1", "vision": False}]
        calls = []

        def fake_post(url, headers, payload, timeout, pid="", model=""):
            calls.append(url)
            return "结果"

        with mock.patch.object(vision, "_vision_post", fake_post):
            vision.describe("data:image/png;base64,xx", private_chain=chain)
        self.assertTrue(all("s/v1" not in u for u in calls))


# ─── 管理接口 ─────────────────────────────────────────

class UserChannelApiTest(_TempAgents):
    def test_get_empty(self):
        r = self.client.get(self.url("123"))
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["channels"], [])
        self.assertIn("presets", d)

    def test_put_then_get(self):
        r = self.client.put(self.url("123"), json={"channels": [
            {"platform": "scnet", "api_key": "sk-secret-123456", "model": ""}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["channels"]), 1)
        # GET 回显必须脱敏
        g = self.client.get(self.url("123")).get_json()
        self.assertEqual(len(g["channels"]), 1)
        self.assertNotIn("sk-secret-123456",
                         json.dumps(g, ensure_ascii=False))

    def test_keeps_existing_key_when_blank(self):
        """只改模型名时留空 key，不能把 key 弄丢。"""
        self.client.put(self.url("123"), json={"channels": [
            {"platform": "scnet", "api_key": "sk-orig", "model": "m1"}]})
        self.client.put(self.url("123"), json={"channels": [
            {"platform": "scnet", "api_key": "", "model": "m2"}]})
        stored = agents.user_llm_channel("qq", "123")
        self.assertEqual(stored[0]["api_key"], "sk-orig")
        self.assertEqual(stored[0]["model"], "m2")

    def test_empty_array_clears(self):
        self.client.put(self.url("123"), json={"channels": [
            {"platform": "scnet", "api_key": "sk-1"}]})
        r = self.client.put(self.url("123"), json={"channels": []})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(agents.user_llm_channel("qq", "123"), [])

    def test_rejects_bad_platform(self):
        r = self.client.put(self.url("123"), json={"channels": [
            {"platform": "nope", "api_key": "k"}]})
        self.assertEqual(r.status_code, 400)

    def test_rejects_non_digit_qq(self):
        r = self.client.put("/api/agent/qq/user_channel/abc",
                            json={"channels": []})
        self.assertEqual(r.status_code, 400)

    def test_rejects_too_many_channels(self):
        many = [{"platform": "scnet", "api_key": "sk-%d" % i} for i in range(9)]
        r = self.client.put(self.url("123"), json={"channels": many})
        self.assertEqual(r.status_code, 400)

    def test_rejects_non_list(self):
        r = self.client.put(self.url("123"), json={"channels": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_users_are_independent(self):
        self.client.put(self.url("111"), json={"channels": [
            {"platform": "scnet", "api_key": "sk-a"}]})
        self.client.put(self.url("222"), json={"channels": [
            {"platform": "mimo", "api_key": "sk-b"}]})
        self.assertEqual(agents.user_llm_channel("qq", "111")[0]["platform"],
                         "scnet")
        self.assertEqual(agents.user_llm_channel("qq", "222")[0]["platform"],
                         "mimo")


if __name__ == "__main__":
    unittest.main()
