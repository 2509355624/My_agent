"""大图压成 JPG（2026-12-14）。

krea2 族末尾换 4x 写实超分后，2496×3648 的 PNG 从 8.5MB 涨到 15MB（超分模型
在平滑区烘了层高频颗粒，PNG 对颗粒极贵）。同一张存 JPG q95 + 4:4:4 只要 3.5MB、
PSNR 41.7dB。`comfy_out.compact_image` 只处理**超过阈值**的大图，小 PNG 一张
都不碰，所以下游对 `.png` 的假设（漫画台命名、图库、缩略图）大部分不受影响。

这里测的是纯函数本身：阈值、幂等、失败退回原路。
"""

import os
import tempfile
import unittest
from unittest import mock

from PIL import Image

from app.features.image import comfy_out


def _noise_png(path, w=1400, h=2000):
    """造一张压不动的大 PNG（随机噪声，PNG 基本 1:1 存）。"""
    raw = os.urandom(w * h * 3)
    Image.frombytes("RGB", (w, h), raw).save(path, "PNG")


class CompactImageTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _make_big(self, rel="big/ch.png"):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _noise_png(path)
        return path

    def test_big_png_becomes_jpg_and_shrinks(self):
        png = self._make_big()
        png_size = os.path.getsize(png)
        self.assertGreater(png_size, comfy_out._COMPACT_OVER_MB * 1024 * 1024)
        rel = comfy_out.compact_image("big/ch.png", root=self.root)
        self.assertEqual(rel, "big/ch.jpg")
        jpg = os.path.join(self.root, "big", "ch.jpg")
        self.assertTrue(os.path.isfile(jpg))
        self.assertLess(os.path.getsize(jpg), png_size)
        # 原 PNG 删掉：省空间才是目的
        self.assertFalse(os.path.isfile(png))

    def test_quality_and_subsampling_are_the_agreed_ones(self):
        """用户拍板「JPG q95、无色度抽样」——别被谁改成 q85 抽 4:2:0。"""
        self.assertEqual(comfy_out._COMPACT_QUALITY, 95)
        self.assertEqual(comfy_out._COMPACT_OVER_MB, 6.0)
        with open(os.path.abspath(comfy_out.__file__), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("subsampling=0", src)

    def test_small_png_is_left_alone(self):
        rel_dir = os.path.join(self.root, "small")
        os.makedirs(rel_dir)
        path = os.path.join(rel_dir, "a.png")
        Image.new("RGB", (400, 600), (120, 90, 60)).save(path, "PNG")
        self.assertEqual(comfy_out.compact_image("small/a.png", root=self.root),
                         "small/a.png")
        self.assertTrue(os.path.isfile(path))

    def test_is_idempotent(self):
        """第二次调用直接用现成的 .jpg，不重编码、不重删。"""
        self._make_big()
        first = comfy_out.compact_image("big/ch.png", root=self.root)
        mtime = os.path.getmtime(os.path.join(self.root, "big", "ch.jpg"))
        second = comfy_out.compact_image("big/ch.png", root=self.root)
        self.assertEqual((first, second), ("big/ch.jpg", "big/ch.jpg"))
        self.assertEqual(
            mtime, os.path.getmtime(os.path.join(self.root, "big", "ch.jpg")))

    def test_leftover_png_is_cleaned_on_second_call(self):
        """上次删除失败留下的 PNG：再调一次要把它清掉。"""
        self._make_big()
        comfy_out.compact_image("big/ch.png", root=self.root)
        stray = os.path.join(self.root, "big", "ch.png")
        Image.new("RGB", (10, 10)).save(stray, "PNG")   # 假装没删干净
        comfy_out.compact_image("big/ch.png", root=self.root)
        self.assertFalse(os.path.isfile(stray))

    def test_missing_file_returns_original(self):
        self.assertEqual(comfy_out.compact_image("nope/x.png", root=self.root),
                         "nope/x.png")

    def test_non_png_is_not_touched(self):
        for rel in ("a/b.webp", "a/b.jpg", "a/b.mp4", ""):
            self.assertEqual(comfy_out.compact_image(rel, root=self.root), rel)

    def test_no_output_dir_means_noop(self):
        """远端 ComfyUI（没配 COMFYUI_OUTPUT_DIR）原样返回，不该报错。"""
        with mock.patch.object(comfy_out, "local_output_path", return_value=None):
            self.assertEqual(comfy_out.compact_image("big/ch.png"), "big/ch.png")


class OutputImagesWiringTest(unittest.TestCase):
    """`image_jobs.output_images()` 必须把每张图都过一遍 compact_image。"""

    def test_every_image_goes_through_compact(self):
        from app.features.image import jobs

        entry = {"outputs": {"9": {"images": [
            {"filename": "A_00001_.png", "subfolder": "web/x/anima"},
            {"filename": "A_00002_.png", "subfolder": ""},
        ]}}}
        seen = []

        def fake(rel):
            seen.append(rel)
            return rel.replace(".png", ".jpg")

        with mock.patch.object(comfy_out, "compact_image", side_effect=fake):
            out = jobs.output_images(entry, body="web/x/anima")
        self.assertEqual(seen, ["web/x/anima/A_00001_.png",
                                "web/x/anima/A_00002_.png"])
        self.assertEqual(out, ["web/x/anima/A_00001_.jpg",
                               "web/x/anima/A_00002_.jpg"])


class ComicKeepsPngTest(unittest.TestCase):
    """漫画任务目录那层的口径写死 `.png`（命名 / 正则 / 缩略图都认 png）。

    ComfyUI 那头把大图压成 JPG 之后，`comic._download` 收到的就是 JPEG 字节，
    必须转回 PNG 才落盘——否则 `send_from_directory` 会按 `.png` 声明 MIME，
    页面上一排破图。
    """

    def _jpg_bytes(self):
        import io
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (200, 140, 90)).save(buf, "JPEG", quality=95)
        return buf.getvalue()

    def test_jpeg_is_converted_back_to_png(self):
        from app.features.comic import comic
        raw = self._jpg_bytes()
        self.assertEqual(raw[:3], b"\xff\xd8\xff")
        out = comic._as_png(raw)
        self.assertEqual(out[:8], b"\x89PNG\r\n\x1a\n")
        with_close = Image.open(__import__("io").BytesIO(out))
        self.assertEqual(with_close.format, "PNG")

    def test_png_bytes_pass_through_untouched(self):
        from app.features.comic import comic
        import io
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (10, 20, 30)).save(buf, "PNG")
        raw = buf.getvalue()
        self.assertIs(comic._as_png(raw), raw)      # 同一份对象，没重编码

    def test_broken_bytes_fall_back_to_raw(self):
        """转不了就原样写回——宁可存一张坏图，也别把整格图弄丢。"""
        from app.features.comic import comic
        raw = b"\xff\xd8\xff" + b"\x00" * 20
        self.assertEqual(comic._as_png(raw), raw)


if __name__ == "__main__":
    unittest.main()
