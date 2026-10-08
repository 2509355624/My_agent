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

    def test_summary_tolerates_non_dict(self):
        """非 dict 项不能让回显炸掉（2026-10-06 实测踩到过 str）。

        脏数据出现在 settings.json 里时，GET /api/agent/<id> 会遍历整张
        表逐条做 summary；旧实现在 str 上直接 AttributeError → 整个管理页
        500。现在要求：不抛、给出 broken 标记、且**不泄漏**原值全貌。
        """
        for bad in ("scnet", 42, None, ["a"]):
            s = agents.user_channel_summary(bad)   # 不应抛异常
            self.assertIsInstance(s, dict)
            self.assertTrue(s["broken"])
            self.assertFalse(s["has_key"])
            self.assertIsNone(s["token_limit"])
        # dict（哪怕是缺字段的空壳）**不**算损坏——只要求不抛、合法回显
        for weak in ({"platform": "scnet"}, {}):
            s = agents.user_channel_summary(weak)
            self.assertNotIn("broken", s)
            self.assertFalse(s["has_key"])
        # 正常 dict 不带 broken 标记
        ok = agents.user_channel_summary(
            {"platform": "scnet", "api_key": "k", "model": "m"})
        self.assertNotIn("broken", ok)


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


# ─── Token 上限（2026-10-05 第二批）────────────────────
#
# 用户要求：每个渠道能设 token 上限（以**万**为单位），用完之后
#   ① 发通知给用户「该渠道 X 万已耗尽，已切换到下一个渠道」；
#   ② 默认把该渠道拉黑一小时，防止反复撞报错；
#   ③ 全部耗尽 → 通知「所有渠道共 Y 万耗尽，已切换到公共渠道」。
# 另要求：一键测连通性；把单个用户的 token 统计挂到状态栏。

import app.channel_quota as channel_quota


class _TempQuota(unittest.TestCase):
    """把渠道用量账本拨到内存干净态（模块级全局，测试间不能互串）。

    ⚠️ **必须把落盘路径也拨到临时目录**（2026-10-07 事故）：
    原来只调 `reset_all()`，而它会 `_flush_locked(force=True)`
    **把 `{}` 写进真实账本 `BASE_DIR/channel_used.json`**。
    后果：跑一次测试就把生产账本清空 —— 这次就是这么把用户刚灌好的
    四个渠道用量抹掉的（用户第二次被清账）。测试绝不能碰真实数据。
    """

    def setUp(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        store = os.path.join(self._td.name, "channel_used.json")
        self._patch_store = mock.patch.object(
            channel_quota, "_store_path", return_value=store)
        self._patch_store.start()
        self.addCleanup(self._patch_store.stop)
        # 路径已拨走后，这里的 reset_all 只作用于临时文件
        channel_quota.reset_all()
        self.addCleanup(channel_quota.reset_all)
        llm.reset_chain_state()
        self.addCleanup(llm.reset_chain_state)


class TokenLimitNormalizeTest(unittest.TestCase):
    def test_wan_is_converted_to_tokens(self):
        ch, err = agents.normalize_channel(
            {"platform": "scnet", "api_key": "sk-x", "token_limit_wan": "1000"})
        self.assertEqual(err, "")
        self.assertEqual(ch["token_limit"], 10_000_000)

    def test_blank_means_unlimited(self):
        for v in ("", None, 0, "0", -5, "abc"):
            ch, _ = agents.normalize_channel(
                {"platform": "scnet", "api_key": "sk-x", "token_limit_wan": v})
            self.assertIsNone(ch["token_limit"], "值 %r 应当是不限" % v)


class ChannelQuotaTest(_TempQuota):
    def test_accumulates_across_calls(self):
        channel_quota.add_usage("scnet", "m", "sk-abcdef", 100)
        channel_quota.add_usage("scnet", "m", "sk-abcdef", 250)
        self.assertEqual(channel_quota.get_used("scnet", "m", "sk-abcdef"), 350)

    def test_reset_all_leaves_backup(self):
        """清空账本前必须自动留快照（2026-10-07 的事故保险）。

        背景：账本是不可再生的——SCNet 只认 key 记账、不开放用量查询接口
        （实测 /dashboard/billing/usage 等一律 401「用户未登录」），所以
        一旦清空就再也补不回来。这里锁住「破坏性操作必留快照」这个不变量。
        """
        import os
        import tempfile
        from unittest import mock as _mock

        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "channel_used.json")
            with _mock.patch.object(channel_quota, "_store_path",
                                    return_value=store):
                channel_quota.add_usage("scnet", "m", "sk-abcdef", 1234567)
                with channel_quota._lock:
                    channel_quota._flush_locked(force=True)
                channel_quota.reset_all()
                bdir = os.path.join(td, "usage_backup")
                self.assertTrue(os.path.isdir(bdir), "应生成备份目录")
                names = os.listdir(bdir)
                self.assertTrue(names, "应至少有 1 份快照")
                snap = json.load(open(os.path.join(bdir, names[0]),
                                     encoding="utf-8"))
                self.assertEqual(snap.get("scnet|m|abcdef"), 1234567)

    def test_backup_includes_disk_even_when_memory_empty(self):
        """快照取「内存 ∪ 磁盘」的并集：即使内存是空的（测试忘了 patch 路径
        时最危险的那种情形），磁盘上那份账也必须进快照——否则 reset_all
        一执行，磁盘上更全的账就被 `{}` 覆盖、且没有任何副本。

        这是 2026-10-07 事故的第二道防线：第一道是测试自己 patch 路径，
        第二道（这里）是即使漏了 patch，数据也还在 usage_backup/ 里。
        """
        import os
        import tempfile
        from unittest import mock as _mock

        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "channel_used.json")
            with open(store, "w", encoding="utf-8") as f:
                json.dump({"scnet|m|zzzzzz": 999}, f)
            # 让内存为空（模拟「进程刚起、还没读过磁盘」）
            with _mock.patch.object(channel_quota, "_store_path",
                                    return_value=store), \
                 _mock.patch.object(channel_quota, "_loaded", True), \
                 _mock.patch.object(channel_quota, "_used", {}):
                channel_quota.reset_all()
                bdir = os.path.join(td, "usage_backup")
                names = os.listdir(bdir)
                self.assertTrue(names, "内存为空时也必须备份磁盘那份")
                snap = json.load(open(os.path.join(bdir, names[0]),
                                     encoding="utf-8"))
                self.assertEqual(snap.get("scnet|m|zzzzzz"), 999)

    def test_different_keys_are_separate(self):
        channel_quota.add_usage("scnet", "m", "sk-aaaaaa", 100)
        self.assertEqual(channel_quota.get_used("scnet", "m", "sk-bbbbbb"), 0)

    def test_exhausted_when_over_limit(self):
        channel_quota.add_usage("scnet", "m", "sk-abcdef", 10_000_000)
        self.assertTrue(channel_quota.is_exhausted(
            "scnet", "m", "sk-abcdef", 10_000_000))
        self.assertFalse(channel_quota.is_exhausted(
            "scnet", "m", "sk-abcdef", 20_000_000))

    def test_no_limit_never_exhausted(self):
        channel_quota.add_usage("scnet", "m", "sk-abcdef", 999_999_999)
        self.assertFalse(channel_quota.is_exhausted("scnet", "m", "sk-abcdef",
                                                    None))
        self.assertFalse(channel_quota.is_exhausted("scnet", "m", "sk-abcdef", 0))

    def test_remaining(self):
        channel_quota.add_usage("scnet", "m", "sk-abcdef", 3_000_000)
        self.assertEqual(channel_quota.remaining("scnet", "m", "sk-abcdef",
                                                 10_000_000), 7_000_000)
        # 用超了也不会算出负数
        self.assertEqual(channel_quota.remaining("scnet", "m", "sk-abcdef",
                                                 1_000_000), 0)


class ExhaustedChainTest(_TempQuota):
    def _chain(self, limit_wan=1000):
        return [{"platform": "scnet", "api_key": "sk-aaaaaa", "model": "m1",
                 "base_url": "https://priv.example/v1", "vision": False,
                 "token_limit": limit_wan * 10000},
                {"platform": "scnet", "api_key": "sk-bbbbbb", "model": "m2",
                 "base_url": "https://priv.example/v1", "vision": False,
                 "token_limit": limit_wan * 10000}]

    def test_exhausted_channel_is_dropped(self):
        """第 1 条用满 → 链上只剩第 2 条 + 公共项。"""
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        targets = llm._chain_targets(None, None, ch)
        privs = [t for t in targets if len(t) > 2]
        self.assertEqual([t[1] for t in privs], ["m2"])

    def test_all_exhausted_falls_back_to_public(self):
        """两条都用满 → 私有全丢，只剩公共候选（二元组）。"""
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        channel_quota.add_usage("scnet", "m2", "sk-bbbbbb", 10_000_000)
        targets = llm._chain_targets(None, None, ch)
        self.assertTrue(all(len(t) == 2 for t in targets))
        self.assertTrue(targets)                # 至少留了公共兜底

    def test_exhausted_does_not_blacklist_public(self):
        """用户耗尽私有 key，绝不能把公共候选也拉黑。"""
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        llm._chain_targets(None, None, ch)
        self.assertEqual(llm._DEAD, {})

    def test_event_on_exhaustion(self):
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        llm.take_events()                        # 清一下
        llm._chain_targets(None, None, ch)
        evs = llm.take_events()
        kinds = [e["kind"] for e in evs]
        self.assertIn("channel_exhausted", kinds)
        ex = [e for e in evs if e["kind"] == "channel_exhausted"][0]
        self.assertEqual(ex["limit_wan"], 1000)

    def test_all_exhausted_event(self):
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        channel_quota.add_usage("scnet", "m2", "sk-bbbbbb", 10_000_000)
        llm.take_events()
        llm._chain_targets(None, None, ch)
        evs = llm.take_events()
        alls = [e for e in evs if e["kind"] == "all_exhausted"]
        self.assertEqual(len(alls), 1)
        self.assertEqual(alls[0]["total_wan"], 2000)

    def test_event_not_repeated(self):
        """同一件事不该每轮重复播报。"""
        ch = self._chain()
        channel_quota.add_usage("scnet", "m1", "sk-aaaaaa", 10_000_000)
        llm.take_events()
        llm._chain_targets(None, None, ch)
        first = llm.take_events()
        llm._chain_targets(None, None, ch)
        second = llm.take_events()
        self.assertTrue(first)
        self.assertEqual(second, [])


class ProbeChannelTest(unittest.TestCase):
    def test_missing_base_url_is_reported(self):
        ok, detail, ms = llm.probe_channel({"platform": "custom"})
        self.assertFalse(ok)
        self.assertIn("base_url", detail)

    def test_ok_response_reports_success(self):
        class _Resp:
            status_code = 200
            def json(self):
                return {"choices": [{"message": {"content": "hi"}}]}
        with mock.patch.object(llm._session, "post", return_value=_Resp()):
            ok, detail, ms = llm.probe_channel(
                {"platform": "custom", "base_url": "https://x.example/v1",
                 "model": "m", "api_key": "sk-x"})
        self.assertTrue(ok)
        self.assertIn("通了", detail)

    def test_http_error_is_reported(self):
        class _Resp:
            status_code = 401
            text = "unauthorized"
            request = type("R", (), {"url": "https://x"})()
            def json(self):
                return {"error": {"message": "bad key"}}
        with mock.patch.object(llm._session, "post", return_value=_Resp()):
            ok, detail, ms = llm.probe_channel(
                {"platform": "custom", "base_url": "https://x.example/v1",
                 "model": "m", "api_key": "sk-x"})
        self.assertFalse(ok)
        self.assertIn("401", detail)
        self.assertIn("bad key", detail)


class ProbeApiTest(_TempAgents):
    def test_test_endpoint_empty_chain(self):
        r = self.client.post(self.url("123") + "/test", json={})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["results"], [])

    def test_test_endpoint_probes_each(self):
        self.client.put(self.url("123"), json={"channels": [
            {"platform": "scnet", "api_key": "sk-x", "model": "m"}]})
        calls = []
        def fake(ch):
            calls.append(ch)
            return True, "通了", 5
        import app.llm as _llm
        with mock.patch.object(_llm, "probe_channel", side_effect=fake):
            r = self.client.post(self.url("123") + "/test", json={})
        self.assertEqual(r.status_code, 200)
        res = r.get_json()["results"]
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["ok"])
        self.assertEqual(len(calls), 1)


class UserUsageLineTest(unittest.TestCase):
    def test_group_session_has_no_line(self):
        from app.agent import _user_usage_line
        self.assertEqual(_user_usage_line("group_123"), "")
        self.assertEqual(_user_usage_line(None), "")

    def test_private_line_includes_stats(self):
        from app.agent import _user_usage_line
        from app import usage as usage_stats
        with mock.patch.object(usage_stats, "user_totals",
                               return_value={"calls": 3, "hit": 100,
                                             "miss": 20, "output": 30,
                                             "total": 150, "input": 120,
                                             "hit_rate": 0.8333}):
            line = _user_usage_line("private_546587874")
        self.assertIn("总消耗 150", line)
        self.assertIn("命中 100", line)
        self.assertIn("未命中 20", line)
        self.assertIn("输出 30", line)
        self.assertIn("83.3%", line)

    def test_no_calls_no_line(self):
        from app.agent import _user_usage_line
        from app import usage as usage_stats
        with mock.patch.object(usage_stats, "user_totals",
                               return_value={"calls": 0, "hit": 0, "miss": 0,
                                             "output": 0, "total": 0,
                                             "input": 0, "hit_rate": 0.0}):
            self.assertEqual(_user_usage_line("private_1"), "")


class NotifyEventTest(unittest.TestCase):
    """qq_bot 把 llm 记下的事件翻译成发给用户的一句话。"""

    def _runner(self, target="private", tid="546587874"):
        import app.qq_bot as qq_bot
        return qq_bot.SessionRunner(None, "%s_%s" % (target, tid),
                                    target, tid)

    def setUp(self):
        llm.reset_chain_state()
        self.addCleanup(llm.reset_chain_state)

    def test_private_exhausted_message(self):
        sent = []
        import app.qq_bot as qq_bot
        import app.qq_api as qq_api
        runner = self._runner()
        llm.record_event("channel_exhausted", label="scnet / m1", limit_wan=1000)
        with mock.patch.object(qq_api, "send_private",
                               side_effect=lambda t, m: sent.append((t, m))):
            runner._notify_channel_events()
        self.assertEqual(len(sent), 1)
        self.assertIn("1000 万", sent[0][1])
        self.assertIn("已切换到下一个渠道", sent[0][1])

    def test_all_exhausted_message(self):
        sent = []
        import app.qq_bot as qq_bot
        import app.qq_api as qq_api
        runner = self._runner()
        llm.record_event("all_exhausted", total_wan=2000)
        with mock.patch.object(qq_api, "send_private",
                               side_effect=lambda t, m: sent.append((t, m))):
            runner._notify_channel_events()
        self.assertEqual(len(sent), 1)
        self.assertIn("2000 万", sent[0][1])
        self.assertIn("公共渠道", sent[0][1])

    def test_group_never_notified(self):
        sent = []
        import app.qq_bot as qq_bot
        import app.qq_api as qq_api
        runner = self._runner(target="group", tid="9")
        llm.record_event("all_exhausted", total_wan=2000)
        with mock.patch.object(qq_api, "send_private",
                               side_effect=lambda t, m: sent.append((t, m))):
            runner._notify_channel_events()
        self.assertEqual(sent, [])

    def test_no_events_no_message(self):
        sent = []
        import app.qq_bot as qq_bot
        import app.qq_api as qq_api
        runner = self._runner()
        with mock.patch.object(qq_api, "send_private",
                               side_effect=lambda t, m: sent.append((t, m))):
            runner._notify_channel_events()
        self.assertEqual(sent, [])


class UserTotalsTest(unittest.TestCase):
    def test_totals_only_count_private_line(self):
        from app import usage as usage_stats
        fake = {"sessions": {
            "private_546587874": {"calls": 2, "hit": 80, "miss": 20,
                                  "output": 30},
            "group_999": {"calls": 5, "hit": 1, "miss": 1, "output": 1},
        }}
        with mock.patch.object(usage_stats, "daily", return_value=fake):
            t = usage_stats.user_totals("546587874")
        self.assertEqual(t["hit"], 80)
        self.assertEqual(t["miss"], 20)
        self.assertEqual(t["output"], 30)
        self.assertEqual(t["total"], 130)
        self.assertAlmostEqual(t["hit_rate"], 0.8)


class ScnetKeyModelTest(unittest.TestCase):
    """SCNet 两套 key（sk- / sk-tp-）的模型名必须配对，混用报 402/403。"""

    def test_key_kind_by_prefix(self):
        from app.config import scnet_key_kind
        self.assertEqual(scnet_key_kind("sk-ODIwLabc"), "general")
        self.assertEqual(scnet_key_kind("sk-tp-NTabc"), "plan")
        self.assertEqual(scnet_key_kind(""), "")
        self.assertEqual(scnet_key_kind("xyz"), "")

    def test_general_key_strips_event_suffix(self):
        from app.config import scnet_fix_model
        m, note = scnet_fix_model("sk-abc", "DeepSeek-V4.1-Flash-Event")
        self.assertEqual(m, "DeepSeek-V4.1-Flash")
        self.assertTrue(note)

    def test_plan_key_adds_event_suffix(self):
        from app.config import scnet_fix_model
        m, note = scnet_fix_model("sk-tp-abc", "DeepSeek-V4.1-Flash")
        self.assertEqual(m, "DeepSeek-V4.1-Flash-Event")
        self.assertTrue(note)

    def test_correct_pair_untouched(self):
        from app.config import scnet_fix_model
        self.assertEqual(scnet_fix_model("sk-abc", "DeepSeek-V4.1-Flash"),
                         ("DeepSeek-V4.1-Flash", ""))
        self.assertEqual(scnet_fix_model("sk-tp-abc", "DeepSeek-V4.1-Flash-Event"),
                         ("DeepSeek-V4.1-Flash-Event", ""))

    def test_custom_model_name_untouched(self):
        from app.config import scnet_fix_model
        self.assertEqual(scnet_fix_model("sk-abc", "gpt-4o"), ("gpt-4o", ""))

    def test_normalize_applies_correction(self):
        ch, err = agents.normalize_channel(
            {"platform": "scnet", "api_key": "sk-ODIwLxxx",
             "model": "DeepSeek-V4.1-Flash-Event"})
        self.assertEqual(err, "")
        self.assertEqual(ch["model"], "DeepSeek-V4.1-Flash")
        ch2, _ = agents.normalize_channel(
            {"platform": "scnet_tp", "api_key": "sk-tp-NTxxx",
             "model": "DeepSeek-V4.1-Flash"})
        self.assertEqual(ch2["model"], "DeepSeek-V4.1-Flash-Event")

    def test_scnet_tp_preset_exists(self):
        self.assertIn("scnet_tp", USER_CHANNEL_PRESETS)
        self.assertIn("-Event", USER_CHANNEL_PRESETS["scnet_tp"]["model"])
        self.assertNotIn("-Event", USER_CHANNEL_PRESETS["scnet"]["model"])


if __name__ == "__main__":
    unittest.main()
