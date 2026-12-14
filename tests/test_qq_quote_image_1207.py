"""引用机器人自发图取不到图的修复（2026-12-07，怀远 1486431795 实录）。

背景：机器人发图时 `image_segment` 交给协议端的是本机临时副本
`file:///C:/…Temp/wb_qq_img/Anima_xxx__uid.png`，协议端把这一串**原样**存成那条
消息的 file 和 url。副本一被清（实测 12-06 / 12-07 那 8 次全是
`FileNotFoundError`），这条记录就成了永久死链；取图失败只打一行 warning，
本轮按纯文本走，模型去抓历史里别的账本原词，把「改这张图」做成了另一个人
（12-07 11:25 那单 00349）。

覆盖四道处理：
  1. `image_cache_url`：file:// → 裸文件名 → 协议端换 CDN（副本还在时有效）；
  2. `remember_image_url` / `lookup_image_url`：发图立刻把 CDN 记进账本，
     本机副本删了也不影响（治本那一层）；
  3. `_quote_image_url`：被引图片地址逐级救；
  4. `_resolve_quote`：id 对不上就丢弃（防协议端 client_sequence 串号）。
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, ".")

from app.features.qq import api as qq_api  # noqa: E402
from app.features.qq import message_parse as mp  # noqa: E402


class _TempStateMixin:
    """账本落盘重定向到临时目录，别写进真 state/。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="qq_img_ledger_")
        p = mock.patch.object(qq_api, "_img_ledger_path",
                              lambda: os.path.join(self.dir, "urls.json"))
        p.start()
        self.addCleanup(p.stop)

    def ledger(self):
        path = os.path.join(self.dir, "urls.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)


class ImageCacheUrlTest(unittest.TestCase):
    """`image_cache_url`：剥成裸文件名去问协议端。"""

    def setUp(self):
        p = mock.patch.object(qq_api, "_call")
        self.call = p.start()
        self.addCleanup(p.stop)

    def test_http_passthrough_without_calling(self):
        url = "https://multimedia.nt.qq.com.cn/x"
        self.assertEqual(qq_api.image_cache_url(url), url)
        self.call.assert_not_called()

    def test_file_uri_is_stripped_to_bare_name(self):
        """核心：file:// 整串协议端认不出（retcode 100），裸文件名才认。"""
        self.call.return_value = {"url": "https://cdn/a.jpg"}
        got = qq_api.image_cache_url(
            "file:///C:/Users/gjl/AppData/Local/Temp/wb_qq_img/Anima_00348__0de98af9.png")
        self.assertEqual(got, "https://cdn/a.jpg")
        self.assertEqual(
            self.call.call_args.args[1]["file"], "Anima_00348__0de98af9.png")

    def test_falls_back_to_raw_when_bare_name_fails(self):
        """裸名问不到、整串反而能问到（协议端版本差异）时的第二枪。"""
        self.call.side_effect = [RuntimeError("100"),
                                 {"url": "https://cdn/b.jpg"}]
        got = qq_api.image_cache_url("file:///C:/x/Anima_x.png")
        self.assertEqual(got, "https://cdn/b.jpg")
        self.assertEqual(len(self.call.call_args_list), 2)

    def test_returns_empty_when_nothing_works(self):
        self.call.side_effect = RuntimeError("100 image not found in cache")
        self.assertEqual(qq_api.image_cache_url("Anima_gone.png"), "")

    def test_empty_input(self):
        self.assertEqual(qq_api.image_cache_url(""), "")
        self.call.assert_not_called()


class ImageLedgerTest(_TempStateMixin, unittest.TestCase):
    """发图记账：本机副本没了也能按 message_id 拿出 CDN 直链。"""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(qq_api, "_call")
        self.call = p.start()
        self.addCleanup(p.stop)

    def test_remember_then_lookup(self):
        self.call.return_value = {"message": [
            {"type": "text", "data": {"text": "receipt"}},
            {"type": "image", "data": {"file": "file:///C:/x/Anima_1.png",
                                       "url": "https://cdn/1.jpg"}},
        ]}
        url = qq_api.remember_image_url("42")
        self.assertEqual(url, "https://cdn/1.jpg")
        self.assertEqual(qq_api.lookup_image_url("42"), "https://cdn/1.jpg")
        self.assertEqual(self.ledger()["42"]["url"], "https://cdn/1.jpg")

    def test_remember_uses_cache_url_when_stored_file_uri(self):
        """记录里 url 还是 file:// → 用裸名换一次，换到也记下来。"""
        self.call.side_effect = [
            {"message": [{"type": "image",
                          "data": {"file": "file:///C:/x/Anima_2.png",
                                   "url": "file:///C:/x/Anima_2.png"}}]},
            {"url": "https://cdn/2.jpg"},
        ]
        self.assertEqual(qq_api.remember_image_url("43"), "https://cdn/2.jpg")

    def test_remember_never_raises(self):
        self.call.side_effect = RuntimeError("协议端挂了")
        self.assertEqual(qq_api.remember_image_url("44"), "")

    def test_remember_skips_when_no_http_url_anywhere(self):
        self.call.return_value = {"message": [
            {"type": "image", "data": {"file": "x.png", "url": "file:///C:/x/x.png"}}]}
        self.assertEqual(qq_api.remember_image_url("45"), "")

    def test_lookup_unknown_and_empty(self):
        self.assertEqual(qq_api.lookup_image_url("nope"), "")
        self.assertEqual(qq_api.lookup_image_url(""), "")

    def test_falls_back_to_history_when_get_msg_has_no_image_id(self):
        """base64 段发出后 `get_msg` 的图片段 url/file **全空**（协议端本地库
        不留图，实测 -1985706880）。这时要靠聊天记录（服务端视角）拿 CDN 直链，
        否则自发图账本对 base64 这条改动等于废掉。"""
        self.call.return_value = {"message": [
            {"type": "image", "data": {"url": "", "file": "", "summary": ""}}]}
        hist = {"message_id": "47", "message": [
            {"type": "image", "data": {
                "url": "https://cdn/47.jpg",
                "file": "c5faa79947aa339778ba093ba7e6b7ac.png"}}]}
        with mock.patch.object(qq_api, "find_in_history",
                               return_value=hist) as fh:
            url = qq_api.remember_image_url("47", target="private",
                                            target_id="2509355624")
        self.assertEqual(url, "https://cdn/47.jpg")
        self.assertEqual(qq_api.lookup_image_url("47"), "https://cdn/47.jpg")
        self.assertEqual(fh.call_args.args[0], "47")

    def test_history_fallback_needs_a_session(self):
        """没有会话就没法翻记录——不许瞎翻，返回空。"""
        self.call.return_value = {"message": [
            {"type": "image", "data": {"url": "", "file": ""}}]}
        with mock.patch.object(qq_api, "find_in_history") as fh:
            self.assertEqual(qq_api.remember_image_url("48"), "")
        self.assertFalse(fh.called)

    def test_lookup_ignores_non_http_entry(self):
        with open(os.path.join(self.dir, "urls.json"), "w", encoding="utf-8") as f:
            json.dump({"46": {"url": "file:///C:/x.png", "at": 1}}, f)
        self.assertEqual(qq_api.lookup_image_url("46"), "")


class QuoteImageUrlTest(unittest.TestCase):
    """`_quote_image_url` 的抢救顺序：http → 账本 → 裸名换链 → 原样。"""

    def setUp(self):
        p = mock.patch.object(mp.qq_api, "image_cache_url", return_value="")
        self.cache = p.start()
        self.addCleanup(p.stop)

    def test_http_kept(self):
        self.assertEqual(mp._quote_image_url("https://cdn/a.jpg"), "https://cdn/a.jpg")
        self.cache.assert_not_called()

    def test_album_wins_over_cache_lookup(self):
        """账本最可靠（不依赖任何本机文件），比换链优先。"""
        self.assertEqual(
            mp._quote_image_url("file:///C:/x/Anima_1.png", "https://cdn/1.jpg"),
            "https://cdn/1.jpg")
        self.cache.assert_not_called()

    def test_falls_back_to_cache_lookup(self):
        self.cache.return_value = "https://cdn/2.jpg"
        self.assertEqual(mp._quote_image_url("file:///C:/x/Anima_2.png"),
                         "https://cdn/2.jpg")

    def test_keeps_raw_when_all_fails(self):
        self.assertEqual(mp._quote_image_url("file:///C:/x/Anima_3.png"),
                         "file:///C:/x/Anima_3.png")

    def test_fileid_left_to_downstream(self):
        """`fileid://` 是另一套流程，这里不碰。"""
        self.assertEqual(mp._quote_image_url("fileid://abc"), "fileid://abc")
        self.cache.assert_not_called()


class ResolveQuoteTest(unittest.TestCase):
    """`_resolve_quote`：取回的 id 对不上就丢弃（防串号）；账本兜底补图。"""

    def setUp(self):
        p = mock.patch.object(mp.qq_api, "get_message")
        self.get_message = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(mp.qq_api, "find_in_history", return_value=None)
        self.history = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(mp.qq_api, "lookup_image_url", return_value="")
        self.lookup = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(mp.qq_api, "self_uin", return_value="3842266925")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(mp.qq_api, "image_cache_url", return_value="")
        p.start()
        self.addCleanup(p.stop)

    def test_mismatched_id_is_discarded(self):
        """协议端按 client_sequence 解析引用会串号——拿到别人就宁可不读，
        绝不能把别人的图当基底去改。"""
        self.get_message.return_value = {
            "message_id": "999", "sender": {"user_id": 1486431795},
            "message": [{"type": "image", "data": {"url": "https://cdn/wrong.jpg"}}],
        }
        block, images, own = mp._resolve_quote({"kind": "reply", "id": "42"}, 300,
                                               with_owner=True)
        self.assertIn("无法读取", block)
        self.assertEqual(images, [])
        self.assertFalse(own)

    def test_own_receipt_with_album_url(self):
        """引用自己那张回执：正文是 HT 回执，图从账本补上。"""
        self.get_message.return_value = {
            "message_id": "42", "sender": {"user_id": 3842266925},
            "message": [
                {"type": "text", "data": {"text": "HT-20261207-112122-779 · 1232×1840"}},
                {"type": "image", "data": {"file": "file:///C:/x/Anima_1.png"}},
            ],
        }
        self.lookup.return_value = "https://cdn/ledger.jpg"
        block, images, own = mp._resolve_quote({"kind": "reply", "id": "42"}, 300,
                                               with_owner=True)
        self.assertTrue(own)
        self.assertEqual(images, ["https://cdn/ledger.jpg"])
        self.assertIn("HT-20261207-112122-779", block)

    def test_get_message_failure_falls_back_to_history(self):
        self.get_message.side_effect = RuntimeError("timeout")
        self.history.return_value = {
            "message_id": "42", "sender": {"user_id": 1486431795},
            "message": [{"type": "text", "data": {"text": "anima写实"}},
                        {"type": "image",
                         "data": {"url": "https://cdn/from_history.jpg"}}],
        }
        _block, images, _own = mp._resolve_quote({"kind": "reply", "id": "42"}, 300,
                                                 with_owner=True)
        self.assertEqual(images, ["https://cdn/from_history.jpg"])

    def test_both_paths_fail(self):
        self.get_message.side_effect = RuntimeError("timeout")
        block, images, _own = mp._resolve_quote({"kind": "reply", "id": "42"}, 300,
                                                with_owner=True)
        self.assertIn("无法读取", block)
        self.assertEqual(images, [])


if __name__ == "__main__":
    unittest.main()

class RememberLaterTest(_TempStateMixin, unittest.TestCase):
    """`_remember_image_url_later`：发完立刻问是 retcode 100（12-07 实测），
    必须等一会儿再问，且失败要重试。"""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(qq_api, "time")
        self.time = p.start()
        self.addCleanup(p.stop)

    def test_retries_until_registered(self):
        self.time.sleep.return_value = None
        with mock.patch.object(qq_api, "remember_image_url",
                               side_effect=["", "", "https://cdn/ok.jpg"]) as rem:
            self.assertTrue(qq_api._remember_image_url_later("7"))
        self.assertEqual(rem.call_count, 3)

    def test_gives_up_after_tries(self):
        self.time.sleep.return_value = None
        with mock.patch.object(qq_api, "remember_image_url", return_value="") as rem:
            self.assertFalse(qq_api._remember_image_url_later("8", tries=2))
        self.assertEqual(rem.call_count, 2)

    def test_first_success_stops(self):
        self.time.sleep.return_value = None
        with mock.patch.object(qq_api, "remember_image_url",
                               return_value="https://cdn/1.jpg") as rem:
            self.assertTrue(qq_api._remember_image_url_later("9"))
        self.assertEqual(rem.call_count, 1)

class SendImageSpawnsRememberTest(unittest.TestCase):
    """发送路径不阻塞：只是丢一个线程，等的是线程里的延迟重试。"""

    def test_send_image_spawns_background_remember(self):
        with mock.patch.object(qq_api, "_call",
                               return_value={"message_id": 555}), \
             mock.patch.object(qq_api, "_send_log"), \
             mock.patch.object(qq_api, "threading") as th:
            self.assertEqual(qq_api.send_image("group", "1", "D:/x.png"), "555")
        th.Thread.assert_called_once()
        # 2026-12-14：记账线程还要带上会话，get_msg 挑不到直链时靠聊天记录兜底
        self.assertEqual(th.Thread.call_args.kwargs["args"],
                         ("555", "group", "1"))
        self.assertEqual(th.Thread.call_args.kwargs["target"],
                         qq_api._remember_image_url_later)
        self.assertTrue(th.Thread.call_args.kwargs["daemon"])
        self.assertTrue(th.Thread.return_value.start.called)


class PrepareImagesFallbackTest(unittest.TestCase):
    """`QQBot._prepare_images`：取图失败后用协议端直链再试一次，仍失败才放弃。"""

    def setUp(self):
        from app.qq_bot import SessionRunner
        self.prepare = SessionRunner._prepare_images
        p = mock.patch("app.integrations.vision.fetch_image")
        self.fetch = p.start()
        self.addCleanup(p.stop)
        p = mock.patch("app.integrations.vision.to_data_url", lambda raw: "data:ok")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(qq_api, "image_cache_url")
        self.cache = p.start()
        self.addCleanup(p.stop)

    def test_happy_path_no_extra_call(self):
        self.fetch.return_value = b"raw"
        out, dropped = self.prepare(["https://cdn/a.jpg"])
        self.assertEqual(out, ["data:ok"])
        self.assertEqual(dropped, 0)
        self.cache.assert_not_called()

    def test_retries_with_cdn_url_after_local_copy_gone(self):
        """核心：本机 file:// 副本没了 → 换 CDN 直链重试，成功就不算失败。"""
        self.fetch.side_effect = [RuntimeError("本地临时副本已过期"), b"raw"]
        self.cache.return_value = "https://cdn/rescued.jpg"
        out, _dropped = self.prepare(["file:///C:/Temp/wb_qq_img/Anima_1.png"])
        self.assertEqual(out, ["data:ok"])
        self.assertEqual(self.fetch.call_args_list[0].args[0],
                         "file:///C:/Temp/wb_qq_img/Anima_1.png")
        self.assertEqual(self.fetch.call_args_list[1].args[0],
                         "https://cdn/rescued.jpg")

    def test_gives_up_quietly_when_rescue_also_fails(self):
        self.fetch.side_effect = RuntimeError("no image")
        self.cache.return_value = ""
        out, _dropped = self.prepare(["file:///C:/Temp/wb_qq_img/Anima_gone.png"])
        self.assertEqual(out, [])

    def test_no_urls(self):
        self.assertEqual(self.prepare([]), ([], 0))
