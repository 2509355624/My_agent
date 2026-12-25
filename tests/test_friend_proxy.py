# -*- coding: utf-8 -*-
"""5175 转发层：大图必须流式、Range 必须透传、qq 不能被客户端改。

这几条是「下载原图」的地基。转发一旦退回 `r.content`，一张 26MB 的图会在
5175 里多占一份内存，几个人同时下就把这个进程顶爆；Range 不转发则断点续传
和下载器分段全部退化成整包重传。
"""

import gzip
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import friend_app                       # noqa: E402
from app.gateways import friend_auth  # noqa: E402
from app.core import admin_auth      # noqa: E402


class _FakeResp(object):
    """够 `_forward` 用的最小响应：headers / iter_content / content / close。"""

    def __init__(self, body=b"0123456789" * 100, ctype="image/png", status=200,
                 extra=None):
        self.status_code = status
        self.content = body
        self.headers = {"Content-Type": ctype, "Content-Length": str(len(body))}
        self.headers.update(extra or {})
        self.closed = False

    def iter_content(self, n):
        for i in range(0, len(self.content), n):
            yield self.content[i:i + n]

    def close(self):
        self.closed = True


class StreamForwardTest(unittest.TestCase):

    def setUp(self):
        self.client = friend_app.app.test_client()
        self.client.set_cookie("fr_sess", friend_auth.issue_cookie("2509355624"))
        # 2026-11-03：网关改成「每个请求一个干净 session」（见
        # `friend_app._new_session`）——共用全局 `requests.Session` 会把
        # 上一个用户的 cookie 带给下一个用户（实测 B 能看到 A 的对话）。
        # 所以这里要 patch `_new_session` 返回的对象的 `.get`，而不再是
        # 模块级的 `_SESSION`。
        self._sess = mock.MagicMock()
        p = patch.object(friend_app, "_new_session", return_value=self._sess)
        p.start()
        self.addCleanup(p.stop)

    def _get(self, path, headers=None, resp=None):
        exp = resp or _FakeResp()
        with patch.object(self._sess, "get", return_value=exp) as m:
            r = self.client.get(path, headers=headers or {})
        return r, exp, m

    def test_image_download_is_streamed(self):
        """图片走 stream=True——否则整包读进 5175 内存。"""
        r, exp, m = self._get("/api/gal/img/7?s=full")
        self.assertTrue(m.call_args.kwargs.get("stream"))
        # 生成器要真的被消费才算走完流；消费完必须把上游连接关掉，
        # 否则客户端中途取消时 requests 的连接会一直挂着。
        self.assertEqual(len(r.data), len(exp.content))
        self.assertTrue(exp.closed, "流式响应结束后必须关上游连接")

    def test_non_image_api_is_not_streamed(self):
        """接口响都很小，流式没收益，别多一层生成器。"""
        _, _, m = self._get("/api/gal/list")
        self.assertFalse(m.call_args.kwargs.get("stream"))

    def test_range_header_is_forwarded(self):
        """断点续传靠 Range 透传：不转发就变成每次整包重传。"""
        resp = _FakeResp(status=206, extra={
            "Content-Range": "bytes 0-99/1000", "Accept-Ranges": "bytes"})
        r, _, m = self._get("/api/gal/img/7?s=full",
                            headers={"Range": "bytes=0-99"}, resp=resp)
        self.assertEqual(m.call_args.kwargs["headers"]["Range"], "bytes=0-99")
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.headers.get("Content-Range"), "bytes 0-99/1000")

    def test_length_and_accept_ranges_survive(self):
        """少 Content-Length 浏览器没有进度，少 Accept-Ranges 续传直接坏。"""
        resp = _FakeResp(status=206, extra={"Accept-Ranges": "bytes"})
        r, _, _ = self._get("/api/gal/img/7?s=full",
                            headers={"Range": "bytes=0-99"}, resp=resp)
        self.assertEqual(r.headers.get("Content-Length"), "1000")
        self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")

    def test_patch_is_forwarded_as_patch(self):
        """PATCH 必须原样转发（2026-11-26）。

        原来 `_forward` 只有 GET / DELETE / multipart / POST 四支，PATCH 落进
        最后那支被当成「追加」发出去；追加接口要 `msgs` 数组，于是每次都回
        400「参数不对」——工作台的出图结果 / 失败 / 终止一条都没写进服务端
        存档，只能靠随后那次全量 save 兜着，`job` 字段于是常年为空。
        """
        with patch.object(self._sess, "patch", return_value=_FakeResp()) as m:
            r = self.client.patch("/api/chat/archive",
                                  json={"job": "GP-1", "m": {"note": "已出图"}})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(m.call_args.kwargs["json"]["m"]["note"], "已出图")
        self.assertEqual(m.call_args.kwargs["json"]["qq"], "2509355624")
        self.assertFalse(self._sess.post.called, "PATCH 不能落到 POST 那一支")
    def test_cookie_qq_wins_over_query_qq(self):
        """改 URL 里的 qq 不能看别人的东西——一律用登录态里的号。"""
        _, _, m = self._get("/api/gal/img/7?s=full&qq=123456")
        self.assertEqual(m.call_args.kwargs["params"]["qq"], "2509355624")

    def test_not_logged_in_gets_401(self):
        anon = friend_app.app.test_client()
        r = anon.get("/api/gal/img/7?s=full")
        self.assertEqual(r.status_code, 401)

    def test_guest_can_read_the_gallery(self):
        """游客（2026-11-04）：带着游客标记能读，但不带任何 qq。"""
        anon = friend_app.app.test_client()
        anon.set_cookie(friend_app.GUEST_COOKIE, "1")
        sess = mock.MagicMock()
        with patch.object(friend_app, "_new_session", return_value=sess):
            with patch.object(sess, "get",
                              return_value=_FakeResp(
                                  body=b'{"ok": true}',
                                  ctype="application/json")) as m:
                r = anon.get("/api/gal/list?qq=2509355624")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("qq", m.call_args.kwargs["params"],
                         "游客自己带的 qq 不能转出去冒充别人")

    def test_workspace_guest_keeps_the_jf_mark(self):
        """访客在工作台的请求，`__jf=1` 必须和访客头一起带上（2026-11-28）。

        用户报「访客模式点＋选相册，传参考图说请从工作台上传参考图，而画廊
        画同款是好的」。根因就在这里：`_forward` 里访客头和 `__jf` 原先写成
        `elif`，访客一进来就被第一支吃掉，5174 的 `/api/gal/ref` 认不出「这是
        工作台」。画廊画同款走的是另一批不查 `__jf` 的接口，所以只有上传坏。
        """
        raw = "guestAAA0001.9999999999.sig"
        anon = friend_app.app.test_client()
        anon.set_cookie(friend_app.GUEST_COOKIE, "1")
        anon.set_cookie(friend_app.visitor.COOKIE_NAME, raw)
        with patch.object(friend_app, "_visitor_id", return_value="guestAAA0001"):
            with patch.object(self._sess, "get",
                              return_value=_FakeResp(
                                  body=b'{"ok": true}',
                                  ctype="application/json")) as m:
                r = anon.get("/api/gal/list")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(m.call_args.kwargs["params"].get("__jf"), "1",
                         "访客请求同样要带工作台标记，否则私有参考图一律 403")
        self.assertEqual(m.call_args.kwargs["headers"].get("X-Friend-Guest"), raw)
        self.assertNotIn("qq", m.call_args.kwargs["params"],
                         "访客不能顺带把某个 qq 冒充出去")

    def test_persona_cg_is_forwarded(self):
        """角色扮演的 CG 必须从 5175 转出去（2026-11-04）。

        用户报「网页端出图没有显示成果」：图出完了，但地址 `/api/image/web/...`
        在 5175 没有路由，手机端直接 404，5174 日志里连请求都没有。
        """
        r, exp, m = self._get(
            "/api/image/web/生图页/anima-line/Anima_00049_.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data), len(exp.content))
        self.assertIn("/api/image/web/生图页/anima-line/Anima_00049_.png",
                      m.call_args.args[0])
        self.assertTrue(m.call_args.kwargs.get("stream"), "8MB 的图要流式")

    def test_persona_cg_requires_login(self):
        anon = friend_app.app.test_client()
        r = anon.get("/api/image/web/生图页/anima-line/x.png")
        self.assertEqual(r.status_code, 401)

    def test_showcase_api_is_anonymous_but_never_injects_qq(self):
        anon = friend_app.app.test_client()
        sess = mock.MagicMock()
        response = _FakeResp(body=b'{"ok": true}', ctype="application/json")
        with patch.object(friend_app, "_new_session", return_value=sess):
            with patch.object(sess, "get", return_value=response) as m:
                r = anon.get("/api/showcase/chain?qq=2509355624")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("qq", m.call_args.kwargs["params"])
        self.assertIn("X-Friend-Token", m.call_args.kwargs["headers"])
        self.assertFalse(m.call_args.kwargs.get("stream"))

    def test_showcase_image_is_streamed(self):
        r, exp, m = self._get(
            "/api/showcase/image?tag=HT-00000001&session_id=abc")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.data), len(exp.content))
        self.assertTrue(m.call_args.kwargs.get("stream"))
        self.assertNotIn("qq", m.call_args.kwargs["params"])

    def test_showcase_submit_uses_dedicated_rate_bucket(self):
        response = _FakeResp(body=b'{"ok": true}', ctype="application/json")
        self._sess.post.return_value = response
        with patch.object(friend_app, "rate_ok", return_value=True) as rate:
            self.client.post("/api/showcase/image/submit", json={})
        rate.assert_any_call("showimg")

    def test_other_image_branches_are_not_exposed(self):
        """`/api/image` 底下 QQ 私聊/群聊的图不进公开群友网关。

        管理白名单走 5175 本地 admin_auth 闸：没有 ad_sess 直接 401，不把请求
        送到上游；带群友 fr_sess 的访客拿不到图。
        """
        r = self._client_for_qq().get("/api/image/qq/私聊_123/x.png")
        self.assertEqual(r.status_code, 401)

    def _client_for_qq(self):
        c = friend_app.app.test_client()
        c.set_cookie("fr_sess", friend_auth.issue_cookie("2509355624"))
        return c


class SessionIsolationTest(unittest.TestCase):
    """每个转发请求必须用**独立** session（2026-11-03）。

    共用 `requests.Session` 会让上游的 `Set-Cookie` 泄漏给下一个用户：
    A 拿到的 `gs_id` 被 B 的请求自动带上，B 就变成了 A。
    实测：A 聊一句，B 打开链接看到那 2 条消息。
    """

    def test_new_session_returns_distinct_objects(self):
        a = friend_app._new_session()
        b = friend_app._new_session()
        self.assertIsNot(a, b)
        self.assertIsNot(a.cookies, b.cookies)

    def test_each_forward_creates_its_own_session(self):
        """转发两次 → 建两个 session，不能复用同一个。"""
        made = []

        def _fake():
            s = mock.MagicMock()
            made.append(s)
            return s

        client = friend_app.app.test_client()
        with patch.object(friend_app, "_new_session", side_effect=_fake):
            for _ in range(2):
                # 用 persona 这条（allow_guest=True）——它不会在登录检查那步
                # 就返回，能真正走到建 session 的地方。
                client.get("/api/persona/session")

        self.assertEqual(len(made), 2, "两次转发应该建两个 session")
        self.assertIsNot(made[0], made[1])

    def test_session_is_closed_after_use(self):
        """用完必须 close——否则连接一直挂着。"""
        sess = mock.MagicMock()
        with patch.object(friend_app, "_new_session", return_value=sess):
            client = friend_app.app.test_client()
            client.get("/api/persona/session")
        self.assertTrue(sess.close.called, "转发完要关 session")


class CharIntrosRouteTest(unittest.TestCase):
    """`/char_intros.json`（2026-11-09）：角色卡详情里那一节的数据源。

    以前 5175 **完全不发静态文件**，而 `persona.html` 里是相对路径
    `fetch("/char_intros.json")`——手机上（走隧道 → 5175）永远 404，角色卡
    详情里「角色介绍 / 萌娘百科」整节消失，本机 5174 却看得到。用户报的
    「貌似只有我自己的本地电脑可以看到」就是这条。

    数据文件是本地内容（`.gitignore` 忽略），没这个文件时跳过——不能因为
    某台机器没铺角色介绍就让测试红。
    """

    FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "web", "char_intros.json")

    def setUp(self):
        if not os.path.exists(self.FILE):
            self.skipTest("本机没有 web/char_intros.json")

    def _client(self, logged_in):
        c = friend_app.app.test_client()
        if logged_in:
            c.set_cookie("fr_sess", friend_auth.issue_cookie("2509355624"))
        return c

    def test_logged_in_gets_the_json(self):
        r = self._client(True).get("/char_intros.json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/json")
        self.assertTrue(json.loads(r.get_data(as_text=True)))

    def test_anonymous_gets_nothing(self):
        r = self._client(False).get("/char_intros.json")
        self.assertEqual(r.status_code, 404)

    def test_persona_page_fetches_that_exact_path(self):
        """页面里的路径和路由必须逐字一致，少个斜杠就又 404。"""
        with open(os.path.join(os.path.dirname(self.FILE), "persona.html"),
                  encoding="utf-8") as f:
            html = f.read()
        self.assertIn('fetch("/char_intros.json"', html)


class PageRoutingTest(unittest.TestCase):
    """`/` = 画廊，`/preset` = 自定义预设（2026-11-01 用户拍板）。

    用户原话：「我希望进去之后就是默认画廊，然后右上角才是自定义预设的功能，
    因为画廊才是核心」。所以根路径改发画廊，预设降成二级入口。

    `/gallery` 必须留着——QQ 里已经发出去的 `/画廊` 链接、群友的浏览器收藏
    都还指着它，删了就全是 404。
    """

    GALLERY = "画廊"
    PRESET = "大大怪 · 生图页"

    def _client(self, logged_in):
        c = friend_app.app.test_client()
        if logged_in:
            c.set_cookie("fr_sess", friend_auth.issue_cookie("2509355624"))
        return c

    def _title(self, path, logged_in):
        r = self._client(logged_in).get(path)
        self.assertEqual(r.status_code, 200, path)
        return r.get_data(as_text=True)

    def test_root_is_the_gallery_when_logged_in(self):
        html = self._title("/", True)
        self.assertIn("<title>" + self.GALLERY + "</title>", html)
        self.assertNotIn(self.PRESET, html)

    def test_root_falls_back_to_the_login_page(self):
        """没登录不能直接给画廊——它会一直在那儿转圈等着 401。"""
        html = self._title("/", False)
        self.assertIn(self.PRESET, html)

    def test_preset_page_serves_the_old_root(self):
        for logged in (True, False):
            with self.subTest(logged=logged):
                html = self._title("/preset", logged)
                self.assertIn(self.PRESET, html)

    def test_old_gallery_url_still_works(self):
        """QQ 里已经发出去的链接不能碎：`/gallery` 发作品墙，不 404。

        **2026-11-25 用户纠正指向**：以前这里 302 到 `/workspace/`（工作台），
        等于「画廊」和「工作台」是同一个页面。现在三个入口各指各的——
        画廊→作品墙、漫画台→群友版漫画台、工作台→`/workspace/`。
        所以这里断言的是「200 且真是画廊页」，不再有 302。
        """
        for logged in (True, False):
            with self.subTest(logged=logged):
                r = self._client(logged).get("/gallery")
                self.assertEqual(r.status_code, 200, "/gallery")
                self.assertIn("画廊", r.get_data(as_text=True)[:4000])

    def test_gallery_links_to_the_preset_page(self):
        """右上角那个入口得指对地方，否则点一下 404。"""
        html = self._title("/", True)
        self.assertIn('href="/preset"', html)

    def test_preset_page_links_back_to_root(self):
        html = self._title("/preset", True)
        self.assertIn('href="/"', html)

    def test_login_page_offers_both_doors(self):
        """登录页得同时给出「画廊（要登录）」和「工坊（直接进）」两条路。

        工坊那个是真链接（不用登录也能走到），画廊那个只是把光标送进 QQ
        框——登录卡本身就是画廊的门，再叠一层跳转只会让人以为地址跑了。
        """
        html = self._title("/", False)
        self.assertIn('href="/workshop"', html, "工坊入口没接上就点不过去")
        self.assertIn('id="entGallery"', html)

    def test_login_page_hides_guest_gallery(self):
        """游客逛画廊的入口已撤（2026-11-05 用户拍板：不登录不能看画廊）。

        `/guest` 路由本身留着（老链接和票据测试还用），只是登录页不再摆入口。
        """
        html = self._title("/", False)
        self.assertNotIn('href="/guest"', html)

    def test_guest_ticket_opens_the_gallery(self):
        c = friend_app.app.test_client()
        r = c.get("/guest")
        self.assertEqual(r.status_code, 302)
        self.assertIn(friend_app.GUEST_COOKIE + "=1",
                      r.headers.get("Set-Cookie", ""))
        html = c.get("/").get_data(as_text=True)
        self.assertIn("<title>" + self.GALLERY + "</title>", html)

    def test_guest_still_does_not_see_the_preset_page(self):
        c = friend_app.app.test_client()
        c.set_cookie(friend_app.GUEST_COOKIE, "1")
        html = c.get("/preset").get_data(as_text=True)
        self.assertIn(self.PRESET, html, "预设页仍该落在登录页")


class WorkshopPageTest(unittest.TestCase):
    """提示词工坊：第三方做的纯前端单文件（4.6MB），挂在 /workshop。

    两件事是这个页面的全部技术含量，漏一个手机上就用不了：

    1. **必须压缩着发**。本机是家用上行 + Cloudflare 隧道，4.6MB 原文要
       三秒多；gzip 完 600KB 上下，一秒内。所以这里钉「带了 Accept-Encoding
       就回 gzip，且解压回来一个字节不差」。
    2. **不能每次都重传**。`_secure` 默认把所有页面设成 `no-store`（共享
       设备退出登录后不该还翻得到东西），对几 MB 的单文件就是灾难。这里
       单独放行，文件到底换没换交给 ETag。
    """

    BODY = ("<!doctype html><meta charset='utf-8'><title>工坊</title>"
            + "<div class='tag'>雨夜 便利店 两个人的伞</div>" * 300)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ws_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "index.html")
        self.write(self.BODY)
        for name, val in (("WORKSHOP_HTML", self.path),):
            p = patch.object(friend_app, name, val)
            p.start()
            self.addCleanup(p.stop)
        friend_app._ws_cache.clear()
        self.addCleanup(friend_app._ws_cache.clear)

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def client(self, logged_in=True):
        c = friend_app.app.test_client()
        if logged_in:
            c.set_cookie("fr_sess", friend_auth.issue_cookie("2509355624"))
        return c

    def test_logged_in_gets_the_workshop(self):
        r = self.client().get("/workshop")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["Content-Type"].startswith("text/html"))
        self.assertIn("雨夜 便利店", r.get_data(as_text=True))

    def test_logged_out_still_gets_the_workshop(self):
        """**不登录也给**（2026-11-01 用户拍板）。

        它是纯前端单文件，不调接口、不读登录态，登录与否看到的字节一样，
        挡着只会白让群友多收一次验证码。这条测试钉的就是「别再有人给它
        加回登录判断」——真要加，得先想清楚为什么。
        """
        r = self.client(False).get("/workshop")
        self.assertEqual(r.status_code, 200)
        self.assertIn("雨夜 便利店", r.get_data(as_text=True))
        self.assertIsNone(r.headers.get("Set-Cookie"),
                          "不登录的访客不该被塞会话 cookie")

    def test_gzip_when_the_client_asks(self):
        r = self.client().get("/workshop", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(r.headers.get("Vary"), "Accept-Encoding")
        self.assertEqual(gzip.decompress(r.data).decode("utf-8"), self.BODY)
        self.assertLess(len(r.data), len(self.BODY.encode("utf-8")) / 2,
                        "压不动就说明 gzip 根本没生效")

    def test_can_be_cached_but_not_forever(self):
        r = self.client().get("/workshop")
        cc = r.headers.get("Cache-Control")
        self.assertIn("private", cc)
        self.assertNotIn("no-store", cc, "no-store 等于每次刷新重传几 MB")
        self.assertIn("max-age=600", cc)
        self.assertIn("ETag", r.headers)

    def test_unchanged_file_is_a_304(self):
        c = self.client()
        etag = c.get("/workshop").headers["ETag"]
        r = c.get("/workshop", headers={"If-None-Match": etag})
        self.assertEqual(r.status_code, 304)
        self.assertEqual(r.data, b"", "304 不该再带一遍正文")
        # gzip 是另一种字节，自己有 ETag，也要能单独 304
        gz = c.get("/workshop", headers={"Accept-Encoding": "gzip"})
        r = c.get("/workshop", headers={"Accept-Encoding": "gzip",
                                        "If-None-Match": gz.headers["ETag"]})
        self.assertEqual(r.status_code, 304)

    def test_content_type_is_not_doubled(self):
        """`text/html; charset=utf-8; charset=utf-8` 这种重复是 Flask 又补了一次。"""
        r = self.client().get("/workshop")
        self.assertNotIn("charset=utf-8; charset", r.headers["Content-Type"])

    def test_new_file_breaks_the_cache(self):
        """换了版本（1.3.5 → 1.3.6）页面必须跟着变，不能被浏览器缓存糊住。"""
        c = self.client()
        old = c.get("/workshop").headers["ETag"]
        self.write(self.BODY + "<p>1.3.6</p>")
        os.utime(self.path, (time.time() + 5, time.time() + 5))
        r = c.get("/workshop", headers={"If-None-Match": old})
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(r.headers["ETag"], old)
        self.assertIn("1.3.6", r.get_data(as_text=True))

    def test_missing_configuration_says_so_without_leaking_paths(self):
        with patch.object(friend_app, "WORKSHOP_HTML", ""):
            r = self.client().get("/workshop")
        self.assertEqual(r.status_code, 404)
        body = r.get_data(as_text=True)
        self.assertIn("还没配上", body)
        self.assertNotIn("D:\\", body, "别把本机路径吐给群友")

    def test_vanished_file_is_404_not_500(self):
        os.remove(self.path)
        r = self.client().get("/workshop")
        self.assertEqual(r.status_code, 404)


class HtmlGzipTest(unittest.TestCase):
    """所有 HTML 页面走统一出口压缩（2026-11-06，A 方案）。

    静态页 `send_from_directory` 是 direct_passthrough，反代回来的
    `/persona` 是普通 Response，两种都得压对；客户端不支持时字节必须
    一个不差；已经压过的 /workshop 不能被压第二遍。缓存口径不动：
    页面仍然 no-store，这里只省传输字节。
    """

    def setUp(self):
        self.client = friend_app.app.test_client()
        friend_app._gz_cache.clear()
        self.addCleanup(friend_app._gz_cache.clear)

    def _raw(self, name):
        with open(os.path.join(friend_app.WEB_DIR, name), "rb") as f:
            return f.read()

    def test_static_page_is_gzipped_and_lossless(self):
        raw = self._raw("compat.html")
        r = self.client.get("/compat", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(r.headers.get("Vary"), "Accept-Encoding")
        self.assertEqual(int(r.headers["Content-Length"]), len(r.data))
        self.assertEqual(gzip.decompress(r.data), raw, "解压回来必须一字节不差")
        self.assertLess(len(r.data), len(raw) / 2, "HTML 压不动就是没生效")

    def test_client_without_gzip_gets_the_original_bytes(self):
        r = self.client.get("/compat")
        self.assertIsNone(r.headers.get("Content-Encoding"))
        self.assertEqual(r.data, self._raw("compat.html"))
        self.assertEqual(r.headers.get("Vary"), "Accept-Encoding")

    def test_caching_policy_is_unchanged(self):
        """B 方案没做：页面仍 no-store，压缩不等于放开缓存。"""
        r = self.client.get("/compat", headers={"Accept-Encoding": "gzip"})
        self.assertIn("no-store", r.headers.get("Cache-Control", ""))
        self.assertNotIn("ETag", r.headers,
                         "原文的 ETag 对 gzip 字节不成立，必须去掉")

    def test_repeated_request_hits_the_compression_cache(self):
        a = self.client.get("/compat", headers={"Accept-Encoding": "gzip"})
        b = self.client.get("/compat", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(a.data, b.data)
        self.assertEqual(len(friend_app._gz_cache), 1)

    def test_proxied_persona_page_is_also_gzipped(self):
        """5174 反代回来的聊天页是普通 Response，也要覆盖到。"""
        html = ("<!doctype html><title>角色扮演</title>"
                + "<div class='bubble'>今天下雨了</div>" * 400).encode("utf-8")
        fake = _FakeResp(body=html, ctype="text/html; charset=utf-8")
        sess = mock.MagicMock()
        sess.get.return_value = fake
        with patch.object(friend_app, "_new_session", return_value=sess):
            r = self.client.get("/persona", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(r.data), html)

    def test_already_gzipped_response_is_not_compressed_twice(self):
        resp = friend_app.app.response_class(b"already-gzipped",
                                             mimetype="text/html")
        resp.headers["Content-Encoding"] = "gzip"
        with friend_app.app.test_request_context(
                "/x", headers={"Accept-Encoding": "gzip"}):
            out = friend_app._gzip_html(resp)
        self.assertEqual(out.data, b"already-gzipped")

    def test_non_html_response_is_left_alone(self):
        resp = friend_app.app.response_class(b'{"ok":true}',
                                             mimetype="application/json")
        with friend_app.app.test_request_context(
                "/x", headers={"Accept-Encoding": "gzip"}):
            out = friend_app._gzip_html(resp)
        self.assertIsNone(out.headers.get("Content-Encoding"))
        self.assertEqual(out.data, b'{"ok":true}')


class AdminRelayTest(unittest.TestCase):
    """站主专属反代（2026-12-25）：本地 admin_auth 闸 + 直连本机 5174。"""

    def setUp(self):
        self.sess = mock.MagicMock()
        p = patch.object(friend_app, "_new_session", return_value=self.sess)
        p.start()
        self.addCleanup(p.stop)

    def _resp(self, body=b'{"ok": true}', ctype="application/json",
              status=200):
        r = mock.MagicMock()
        r.status_code = status
        r.content = body
        r.headers = {"Content-Type": ctype}
        r.cookies = {}
        r.iter_content = lambda n: [body]
        return r

    def _admin_client(self):
        c = friend_app.app.test_client()
        c.set_cookie(admin_auth.COOKIE_NAME, admin_auth.issue_cookie("owner"))
        return c

    def test_anon_admin_page_redirects_to_login(self):
        c = friend_app.app.test_client()
        r = c.get("/admin")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/admin/login")
        self.assertFalse(self.sess.request.called, "未登录不该打到上游")

    def test_anon_admin_api_is_401(self):
        c = friend_app.app.test_client()
        r = c.get("/api/usage")
        self.assertEqual(r.status_code, 401)
        self.assertFalse(self.sess.request.called)

    def test_anon_root_is_public_gallery(self):
        """未登录根路径仍是群友画廊/登录页，不走管理反代。"""
        c = friend_app.app.test_client()
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.sess.request.called)

    def test_admin_root_relays_to_5174(self):
        """站主登录态根路径 → 5174 Agent Web 首页。"""
        self.sess.request.return_value = self._resp(
            body=b"<html>agent web</html>", ctype="text/html")
        c = self._admin_client()
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        args = self.sess.request.call_args
        self.assertEqual(args.args[0], "GET")
        self.assertEqual(args.args[1], friend_app.ADMIN_UPSTREAM + "/")
        self.assertEqual(args.kwargs["headers"]["X-Friend-Token"],
                         friend_auth.secret())

    def test_admin_api_relays_to_5174(self):
        self.sess.request.return_value = self._resp()
        c = self._admin_client()
        r = c.get("/api/agents")
        self.assertEqual(r.status_code, 200)
        args = self.sess.request.call_args
        self.assertEqual(args.args[1],
                         friend_app.ADMIN_UPSTREAM + "/api/agents")
        # 上游不收到 ad_sess 群友态以外的 cookie；令牌头必须带上。
        self.assertNotIn(admin_auth.COOKIE_NAME, args.kwargs["headers"])

    def test_admin_gen_branch_relays(self):
        """跑图台接口在管理态也直连 5174，不进群友登录闸。"""
        self.sess.request.return_value = self._resp()
        c = self._admin_client()
        r = c.post("/api/gen/channels")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.sess.request.call_args.args[1],
                         friend_app.ADMIN_UPSTREAM + "/api/gen/channels")

    def test_admin_providers_branch_relays(self):
        """公开 /api/providers 在管理态也直连 5174，不裁剪成群友精简清单。"""
        self.sess.request.return_value = self._resp()
        c = self._admin_client()
        r = c.get("/api/providers")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.sess.request.call_args.args[1],
                         friend_app.ADMIN_UPSTREAM + "/api/providers")

    def test_admin_login_page_is_local(self):
        """登录页由 5175 本地签发，不经过上游 5174。"""
        c = friend_app.app.test_client()
        r = c.get("/admin/login")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/admin/login/check", r.get_data(as_text=True))
        self.assertFalse(self.sess.request.called)

    def test_admin_login_check_wrong_password_is_401(self):
        with patch.object(admin_auth, "configured", return_value=True), \
             patch.object(admin_auth, "verify_password",
                          return_value=(False, "账号或密码不对")):
            c = friend_app.app.test_client()
            r = c.post("/admin/login/check", json={"user": "x", "password": "y"})
        self.assertEqual(r.status_code, 401)

    def test_admin_login_check_success_sets_cookie(self):
        with patch.object(admin_auth, "configured", return_value=True), \
             patch.object(admin_auth, "verify_password",
                          return_value=(True, "")):
            c = friend_app.app.test_client()
            r = c.post("/admin/login/check", json={"user": "owner", "password": "x"})
        self.assertEqual(r.status_code, 200)
        self.assertIn(admin_auth.COOKIE_NAME, r.headers.get("Set-Cookie", ""))

    def test_unknown_path_is_404(self):
        c = self._admin_client()
        r = c.get("/no_such_admin_page")
        self.assertEqual(r.status_code, 404)
        self.assertFalse(self.sess.request.called)

    def test_public_image_dir_is_not_admin_path(self):
        """公开两支图片目录不能被 `/api/image/` 管理前缀兜住。"""
        anon = friend_app.app.test_client()
        r = anon.get("/api/image/web/x.png")
        # 走公开 proxy_web_img → _forward 未登录 401，不是管理闸拦截。
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
