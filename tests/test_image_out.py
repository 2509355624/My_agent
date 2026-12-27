# -*- coding: utf-8 -*-
"""app/image_out.py：对外发图前的重编码（jpg / png）与回落。

这个模块是「图不把工作流带出去」的唯一落点，两条底线都得钉住：
转成功必须是目标格式、且不带 PNG 里的 tEXt 工作流元数据；转失败必须
回落成 ComfyUI 原图 URL（图还得发得出去，不能卡在这一步）。

png 那条路还多一条：必须是**无损**的——选 png 的全部意义就在这。

零网络：下载那一层整个 mock 掉，只用内存里的假 PNG 当素材。
"""

import io
import os
import threading
import time
import unittest
from unittest import mock

from PIL import Image, PngImagePlugin

from app import image_out


def _png_bytes(with_meta=True, mode="RGB", size=(32, 32), color=None):
    """造一张像 ComfyUI 产出的 PNG —— 关键是带着 tEXt 元数据。"""
    if color is None:
        color = (200, 30, 60) if mode == "RGB" else (200, 30, 60, 255)
    im = Image.new(mode, size, color)
    buf = io.BytesIO()
    kw = {}
    if with_meta:
        info = PngImagePlugin.PngInfo()
        info.add_text("prompt", '{"1": {"class_type": "VAELoader"}}')
        info.add_text("workflow", '{"nodes": []}')
        kw["pnginfo"] = info
    im.save(buf, "PNG", **kw)
    return buf.getvalue()


class _Resp:
    """requests 响应的最小替身。"""

    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.d = image_out._out_dir()
        self.before = set(os.listdir(self.d))

    def tearDown(self):
        # 产物落在系统 temp 里，测试自己收拾干净，不给下回留垃圾
        for name in set(os.listdir(self.d)) - self.before:
            try:
                os.remove(os.path.join(self.d, name))
            except OSError:
                pass

    def _run(self, resp=None, exc=None, filename="Anima_00001_.png", fmt=None):
        get = (mock.Mock(side_effect=exc) if exc is not None
               else mock.Mock(return_value=resp))
        with mock.patch.object(image_out._session, "get", get):
            if fmt is None:
                return image_out.prepare_for_send(filename)
            return image_out.prepare_for_send(filename, fmt)

    def test_converts_to_jpeg_and_drops_metadata(self):
        got = self._run(_Resp(_png_bytes()))
        self.assertTrue(os.path.isfile(got), got)
        self.assertTrue(got.lower().endswith(".jpg"))
        with Image.open(got) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertNotIn("prompt", im.info)
            self.assertNotIn("workflow", im.info)

    def test_keeps_pixel_size(self):
        got = self._run(_Resp(_png_bytes(size=(64, 48))))
        with Image.open(got) as im:
            self.assertEqual(im.size, (64, 48))

    def test_falls_back_to_view_url_when_request_fails(self):
        """ComfyUI 拉不到图（或整个不可达）时不能把图卡住。"""
        got = self._run(exc=OSError("connection refused"))
        self.assertTrue(got.startswith("http"))
        self.assertIn("/view?filename=Anima_00001_.png", got)

    def test_falls_back_to_view_url_when_vae_outputs_file(self):
        """ComfyUI 返回的不是图片（比如 404 的 JSON）时同样回落。"""
        got = self._run(_Resp(b'{"error": "not found"}'))
        self.assertIn("/view?filename=Anima_00001_.png", got)

    def test_filename_is_url_encoded_in_fallback(self):
        got = self._run(exc=OSError("boom"), filename="a b&c.png")
        self.assertIn("a%20b%26c.png", got)

    def test_alpha_png_gets_white_background(self):
        """带透明的图直接转 RGB 会把透明区压成黑块，看着像坏图。"""
        im = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        got = self._run(_Resp(buf.getvalue()))
        rgb = Image.open(got).convert("RGB")
        self.assertTrue(all(c > 240 for c in rgb.getpixel((8, 8))),
                        rgb.getpixel((8, 8)))

    def test_png_format_drops_metadata(self):
        """切成 png 也不能把工作流带出去——这才是这个模块存在的理由。"""
        got = self._run(_Resp(_png_bytes()), fmt="png")
        self.assertTrue(os.path.isfile(got), got)
        self.assertTrue(got.lower().endswith(".png"))
        with Image.open(got) as im:
            self.assertEqual(im.format, "PNG")
            self.assertNotIn("prompt", im.info)
            self.assertNotIn("workflow", im.info)

    def test_png_format_is_lossless(self):
        """无损 = 像素逐点一致；不然凭什么比 jpg 大十倍。"""
        src = _png_bytes(size=(48, 40))
        got = self._run(_Resp(src), fmt="png")
        with Image.open(got) as im:
            out = im.convert("RGB").tobytes()
        with Image.open(io.BytesIO(src)) as im:
            want = im.convert("RGB").tobytes()
        self.assertEqual(out, want)

    def test_png_format_keeps_alpha(self):
        """jpg 那条路要铺白底；png 是无损，透明通道得留着。"""
        im = Image.new("RGBA", (16, 16), (10, 20, 30, 0))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        got = self._run(_Resp(buf.getvalue()), fmt="png")
        with Image.open(got) as out:
            self.assertEqual(out.mode, "RGBA")
            self.assertEqual(out.getpixel((8, 8)), (10, 20, 30, 0))

    def test_png_format_keeps_pixel_size(self):
        got = self._run(_Resp(_png_bytes(size=(70, 30))), fmt="png")
        with Image.open(got) as im:
            self.assertEqual(im.size, (70, 30))

    def test_unknown_format_falls_back_to_jpg(self):
        """野值不能透给 PIL 的 save(format=...)——那会直接抛错把图卡住。"""
        got = self._run(_Resp(_png_bytes()), fmt="webp")
        self.assertTrue(got.lower().endswith(".jpg"), got)

    def test_png_format_falls_back_to_view_url_on_failure(self):
        got = self._run(exc=OSError("connection refused"), fmt="png")
        self.assertIn("/view?filename=Anima_00001_.png", got)

    def test_png_encode_uses_fast_compress_level(self):
        """png 重编码不许再用 `optimize=True`。

        它等于 zlib 9 级 + 逐 filter 试：56.6 MP 上实测 64 秒（省 3 MB），
        而 compress_level=6 只要 7 秒——而那张图本来就超上限要降 jpg，
        等于白烧一分钟。这条钉住「别再改回去」。
        """
        real_save = Image.Image.save
        calls = []

        def spy(self, fp, format=None, **kw):
            calls.append((format, dict(kw)))
            return real_save(self, fp, format, **kw)

        # 素材要在打桩**之前**造好：_png_bytes 自己也走 Image.save，
        # 放在 with 里会先被 spy 抓到一次，看着像「调了两次 PNG」。
        src = _png_bytes()
        with mock.patch.object(Image.Image, "save", spy):
            self._run(_Resp(src), fmt="png")

        png_calls = [kw for fmt, kw in calls if fmt == "PNG"]
        self.assertEqual(len(png_calls), 1, calls)
        self.assertNotIn("optimize", png_calls[0], "png 又用上 optimize 了")
        self.assertEqual(png_calls[0].get("compress_level"),
                         image_out.PNG_COMPRESS_LEVEL)

    def test_png_over_the_upload_limit_falls_back_to_jpg(self):
        """超过 QQ 上传上限的 png 必须就地降 jpg，不能让图发不出去。

        实测：28.73 MB 能发，32.03 MB 报 `error_code=323` 秒失败；
        56.6 MP 的 png 是 40 MB，硬发就是必挂。这里把上限压到 10 字节
        来触发同一条分支——不必真造一张 30 MB 的图。
        """
        src = _png_bytes(size=(64, 48))
        with mock.patch.object(image_out, "PNG_MAX_SEND_BYTES", 10):
            got = self._run(_Resp(src), fmt="png")
        self.assertTrue(got.lower().endswith(".jpg"), got)
        with Image.open(got) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.size, (64, 48))
            # 降级也得把工作流甩掉，不能因为换了格式就漏
            self.assertNotIn("prompt", im.info)

    def test_png_fallback_flattens_alpha(self):
        """降级那条路也得铺白底：RGBA 直接存 JPEG 会抛，图就卡住了。"""
        im = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        with mock.patch.object(image_out, "PNG_MAX_SEND_BYTES", 10):
            got = self._run(_Resp(buf.getvalue()), fmt="png")
        self.assertTrue(got.lower().endswith(".jpg"), got)
        with Image.open(got) as out:
            self.assertEqual(out.format, "JPEG")
            self.assertTrue(all(c > 240 for c in out.convert("RGB").getpixel((8, 8))))

    def test_png_fallback_removes_the_oversized_file(self):
        """降级后不能把那个 40 MB 的 png 留在 temp 里——它没人会再读。"""
        before = set(os.listdir(self.d))
        with mock.patch.object(image_out, "PNG_MAX_SEND_BYTES", 10):
            got = self._run(_Resp(_png_bytes()), fmt="png")
        new = set(os.listdir(self.d)) - before
        self.assertEqual([n for n in new if n.lower().endswith(".png")], [],
                         "超限的 png 没删：%s" % new)
        self.assertTrue(got.lower().endswith(".jpg"))

    def test_png_limit_stays_under_the_measured_ceiling(self):
        """上限别往上调：32 MiB 是实测的 QQ 硬线（31.88 过、32.03 挂）。

        调高等于让图必挂。下限也不能太低——四档 3× 的 png 是 27 MB，
        压到 25 MiB 以下它就会被白白降级成 jpg。
        """
        self.assertLess(image_out.PNG_MAX_SEND_BYTES, 32 * 1024 * 1024)
        self.assertGreater(image_out.PNG_MAX_SEND_BYTES, 28 * 1024 * 1024)

    def test_sweep_drops_expired_and_keeps_fresh(self):
        old = os.path.join(self.d, "old.jpg")
        fresh = os.path.join(self.d, "fresh.jpg")
        open(old, "wb").close()
        open(fresh, "wb").close()
        past = time.time() - image_out.KEEP_SECONDS - 10
        os.utime(old, (past, past))
        image_out._sweep(self.d)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))

    def test_session_ignores_env_proxy(self):
        """回环地址不能被系统代理劫持（本机常驻 Clash 之类，一劫持就 502）。"""
        self.assertFalse(image_out._session.trust_env)


class SweepAsyncTest(PrepareTest):
    """清扫必须和发图解耦。

    2026-11-11：image-worker 卡在 `prepare_for_send → _sweep → os.remove`
    上整整三天，全局唯一的串行 worker 一停，后面所有生图全堵在队列里，
    状态栏还照着残留的 _running 报「正在画 1 张、排队 2 张」。
    """

    def setUp(self):
        super().setUp()
        with image_out._sweep_lock:
            image_out._sweep_last_start = 0.0
            image_out._sweep_thread = None

    def test_prepare_for_send_never_calls_synchronous_sweep(self):
        """发图链路只许碰 _sweep_async，不许直接调 _sweep。"""
        # 必须把素材传给 _run：它内部也会 patch 一次 _session.get，
        # 传 None 会把外层的 patch 盖掉，prepare_for_send 直接走失败回落。
        with mock.patch.object(image_out, "_sweep_async") as async_sweep, \
                mock.patch.object(image_out, "_sweep") as sync_sweep:
            self._run(resp=_Resp(_png_bytes()), fmt="jpg")
        async_sweep.assert_called_once()
        sync_sweep.assert_not_called()

    def test_hanging_sweep_does_not_block_the_caller(self):
        """清扫线程卡死时，调用方必须立刻返回（不是等它删完）。"""
        entered = threading.Event()
        release = threading.Event()

        def _stuck(_d):
            entered.set()
            release.wait(10)          # 模拟 os.remove 被句柄卡住

        try:
            with mock.patch.object(image_out, "_sweep", _stuck):
                t0 = time.time()
                image_out._sweep_async(self.d)
                elapsed = time.time() - t0
            self.assertTrue(entered.wait(2), "后台清扫线程没起来")
            self.assertLess(elapsed, 1.0,
                            "_sweep_async 竟然等了清扫线程 %.2fs" % elapsed)
        finally:
            release.set()             # 别把 daemon 线程留到测试结束

    def test_alive_sweep_thread_blocks_another_one(self):
        """前一个清扫还卡着时不再堆新线程（最多留一个僵尸 daemon）。"""
        release = threading.Event()

        def _stuck(_d):
            release.wait(10)

        try:
            with mock.patch.object(image_out, "_sweep", _stuck):
                image_out._sweep_async(self.d)
                first = image_out._sweep_thread
                with image_out._sweep_lock:
                    image_out._sweep_last_start = 0.0   # 强行绕过时间窗
                image_out._sweep_async(self.d)
                self.assertIs(image_out._sweep_thread, first,
                              "上一个还活着却又起了一个清扫线程")
        finally:
            release.set()
