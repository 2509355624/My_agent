"""图生图：源图解析 / 缩放 / 上传，以及工具里的分流与占位符注入。

零网络、零落盘：图片下载与 ComfyUI 上传全部 mock 掉。这里唯一碰磁盘的是
「本地路径」那两条用例——它们故意拿本测试文件自己当那张图。

本机图生图有**三套机制**，白名单都在 `_I2I_SKILLS` 里，形状却完全不同：

- **重绘**（2026-10-01 重开）：动漫 12 档 `anima_*` / `hd_fast_*` / `hd_2_*`
  （2026-10-07 起全被屏蔽，骨架还留在磁盘上）。`LoadImage → VAEEncode` 把源图
  编成 latent，一段按 `I2I_DENOISE` 重新采样——整张重画，构图大致在。
- **编辑**（2026-10-02 开放）：`qwen_image_v1`。源图**不进 latent**，走
  `TextEncodeQwenImage21` 的参考图通道，KSampler 吃那个节点吐的空 latent、
  denoise 写死 1。见 `QwenEditFlowTest`。
- **锁构图**（2026-10-10 新增）：`silver` / `silver-hd` / `hd_3_×4`，6 个在售渠道。
  `EmptyLatentImage` **留着**、一段 denoise 仍是 1，参考图只走
  `Canny → ImageInvert → AnimaLLLiteApply` 给模型注入构图条件——出图是重画的，
  尺寸也仍是本档画布。见 `LLLiteI2IShapeTest`。

**「什么时候才允许垫图」这条边界不在这里测**——它写在工具描述里
（见 test_image_lora 的 description 用例）。这里只管
「模型传了 source_image 之后，工作流到底怎么走」。
"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from PIL import Image

from app.features.qq import stickers
from app.features.image import comfy_src
from app.features.image import nai
from app.core import agents
from app.core import agents as agent_store
from app.features.qq import api as qq_api
from app.features.image import jobs as image_jobs
from app.integrations import vision
from app.core.skills import load_workflow
from app.tools.normal import generate_image as gi

SKILLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "skills")


def _png(w, h, mode="RGB"):
    fill = (200, 120, 90) if mode == "RGB" else (200, 120, 90, 128)
    buf = io.BytesIO()
    Image.new(mode, (w, h), fill).save(buf, "PNG")
    return buf.getvalue()


class PickTest(unittest.TestCase):
    def test_blank_and_synonyms_mean_the_first(self):
        for spec in ("", "最新", "最近", "这张", "last", "第一张"):
            self.assertEqual(comfy_src._pick(spec, 3), 0)

    def test_number_counts_forward(self):
        self.assertEqual(comfy_src._pick("1", 3), 0)
        self.assertEqual(comfy_src._pick("2", 3), 1)
        self.assertEqual(comfy_src._pick("3", 3), 2)

    def test_out_of_range_names_the_count(self):
        with self.assertRaises(RuntimeError) as cm:
            comfy_src._pick("4", 3)
        self.assertIn("没有第 4 张", str(cm.exception))

    def test_not_a_number(self):
        with self.assertRaises(RuntimeError) as cm:
            comfy_src._pick("随便", 3)
        self.assertIn("只能填数字", str(cm.exception))


class ResolveTest(unittest.TestCase):
    KEY = ("group", 999001)

    def setUp(self):
        self._saved = dict(stickers._RECENT_IMAGES)

    def tearDown(self):
        stickers._RECENT_IMAGES.clear()
        stickers._RECENT_IMAGES.update(self._saved)

    def _qq(self, quoted=None):
        """假装此刻正在处理一个 QQ 会话，并给出**本轮引用**到的那几张图。"""
        return (
            mock.patch.object(qq_api, "current_context", lambda: self.KEY),
            mock.patch.object(qq_api, "current_quoted_images",
                              lambda: list(quoted or [])),
        )

    def _qq_own(self, own=None, quoted=None):
        """QQ 会话，带上**他自己本轮发的图**（以及可选的引用）。

        与 `_qq` 分开而不是加参数：`_qq` 的返回值被一堆旧用例解包成两元组，
        改签名会把它们全炸掉。
        """
        p1, p2 = self._qq(quoted)
        p3 = mock.patch.object(qq_api, "current_own_images",
                               lambda: list(own or []))
        return p1, p2, p3

    def test_qq_falls_back_to_the_own_image(self):
        """没引用，但**他自己发了图** → 就用那张（2026-10-04 用户拍板）。

        现场：他发图 + 说「qwen 图生图，加上文字」，旧代码只认引用 → 回
        「没看到引用的图片」，连着三轮没出图。发图本身就是在递素材。
        """
        p1, p2, p3 = self._qq_own(["http://img/mine.jpg"])
        with p1, p2, p3, mock.patch.object(vision, "fetch_image",
                                           lambda u: b"RAW:" + u.encode()):
            raw, note = comfy_src.resolve("1")
        self.assertEqual(raw, b"RAW:http://img/mine.jpg")
        self.assertIn("刚发", note)      # 垫的是哪张要说清楚，别让它说错

    def test_qq_quote_wins_over_the_own_image(self):
        """两张都在时**引用优先**——引用是更明确的「就这张」。"""
        p1, p2, p3 = self._qq_own(["http://img/mine.jpg"],
                                  quoted=["http://img/quoted.jpg"])
        with p1, p2, p3, mock.patch.object(vision, "fetch_image",
                                           lambda u: b"RAW:" + u.encode()):
            raw, note = comfy_src.resolve("1")
        self.assertEqual(raw, b"RAW:http://img/quoted.jpg")
        self.assertEqual(note, "引用的那张图")

    def test_qq_lone_quote_is_just_the_quoted_one(self):
        p1, p2 = self._qq(["http://img/a.jpg"])
        with p1, p2, mock.patch.object(vision, "fetch_image",
                                       lambda u: b"RAW:" + u.encode()):
            raw, note = comfy_src.resolve("1")
        self.assertEqual(raw, b"RAW:http://img/a.jpg")
        self.assertEqual(note, "引用的那张图")

    def test_qq_number_walks_forward(self):
        p1, p2 = self._qq(["http://img/a.jpg", "http://img/b.jpg"])
        with p1, p2, mock.patch.object(vision, "fetch_image",
                                       lambda u: b"RAW:" + u.encode()):
            raw, note = comfy_src.resolve("2")
        self.assertEqual(raw, b"RAW:http://img/b.jpg")
        self.assertIn("第 2 张", note)

    def test_qq_without_any_image_asks_for_one(self):
        """本轮一张图都没有（引用空的、自己也没发）→ 报错，绝不凭空画。"""
        p1, p2, p3 = self._qq_own([])
        with p1, p2, p3:
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.resolve("1")
        self.assertIn("引用那张图", str(cm.exception))

    def test_qq_ignores_images_from_earlier_turns(self):
        """核心契约：**几轮之前**发过的图不算数，绝不退回「本会话最近那张」。

        判据是「**这一轮**」而不是「谁发的」——本轮他自己发的算数（见
        test_qq_falls_back_to_the_own_image），几轮前的缓冲不算：随手垫一张
        不相干的图，比让他重发一次糟得多。
        """
        stickers.note_image(self.KEY, "http://img/loose.jpg", "233")
        p1, p2, p3 = self._qq_own([])
        with p1, p2, p3:
            with self.assertRaises(RuntimeError):
                comfy_src.resolve("1")

    def test_qq_out_of_range_is_named(self):
        p1, p2 = self._qq(["http://img/a.jpg"])
        with p1, p2:
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.resolve("2")
        self.assertIn("有 1 张图", str(cm.exception))

    def test_qq_refuses_links_and_paths(self):
        p1, p2 = self._qq(["http://img/a.jpg"])
        with p1, p2:
            for spec in ("http://evil/x.png", "C:\\Windows\\win.ini",
                         "/etc/passwd"):
                with self.assertRaises(RuntimeError) as cm:
                    comfy_src.resolve(spec)
                self.assertIn("不能填链接或路径", str(cm.exception))

    def test_web_takes_local_path(self):
        with mock.patch.object(qq_api, "current_context", lambda: (None, None)):
            raw, note = comfy_src.resolve(__file__)
        self.assertGreater(len(raw), 0)
        self.assertIn("本地文件", note)

    def test_web_takes_url(self):
        with mock.patch.object(qq_api, "current_context", lambda: (None, None)), \
                mock.patch.object(vision, "fetch_image", lambda u: b"RAW"):
            raw, note = comfy_src.resolve("https://x/y.png")
        self.assertEqual(raw, b"RAW")
        self.assertIn("链接", note)

    def test_web_blank_and_missing_file_are_errors(self):
        with mock.patch.object(qq_api, "current_context", lambda: (None, None)):
            with self.assertRaises(RuntimeError):
                comfy_src.resolve("")
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.resolve(os.path.join(tempfile.gettempdir(),
                                               "wb_no_such_file.png"))
        self.assertIn("找不到这个文件", str(cm.exception))


class FitTest(unittest.TestCase):
    def test_long_side_fits_and_aspect_kept(self):
        _, (w, h) = comfy_src.fit(_png(800, 400))
        self.assertEqual((w, h), (1216, 608))
        self.assertEqual(w % 8, 0)
        self.assertEqual(h % 8, 0)

    def test_portrait_long_side_is_height(self):
        _, (w, h) = comfy_src.fit(_png(768, 1536))
        self.assertEqual(h, 1216)
        self.assertLess(w, h)

    def test_small_image_is_enlarged(self):
        _, (w, h) = comfy_src.fit(_png(100, 100))
        self.assertEqual((w, h), (1216, 1216))

    def test_custom_long_side(self):
        """高清档按自己的画布缩（长边 1536），不是恒定的 1216。

        小图也照样放大到画布长边——垫图出来的尺寸就等于这一步的尺寸。
        """
        _, (w, h) = comfy_src.fit(_png(512, 768), max_side=1536)
        self.assertEqual((w, h), (1024, 1536))

    def test_alpha_is_flattened(self):
        raw, _ = comfy_src.fit(_png(64, 64, "RGBA"))
        im = Image.open(io.BytesIO(raw))
        self.assertEqual(im.mode, "RGB")

    def test_garbage_raises(self):
        with self.assertRaises(RuntimeError) as cm:
            comfy_src.fit(b"definitely not an image")
        self.assertIn("读不出来", str(cm.exception))


class UploadTest(unittest.TestCase):
    class _Resp(object):
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def setUp(self):
        # upload 现在会先等 ComfyUI 上线（起在入队之前，够不着 worker 的等待）。
        # 单元测试不碰网络：默认「它在线」，各用例要模拟掉线自己再 patch。
        wait = mock.patch.object(image_jobs, "wait_comfy_up", return_value=True)
        wait.start()
        self.addCleanup(wait.stop)
        # 重发间隔置 0，别让用例真睡 2 秒。
        gap = mock.patch.object(comfy_src, "_RETRY_GAP", 0)
        gap.start()
        self.addCleanup(gap.stop)

    def _post(self, payload, seen):
        def fake(url, files=None, data=None, timeout=None):
            seen["url"] = url
            seen["files"] = files
            seen["data"] = data
            return self._Resp(payload)
        return fake

    def test_posts_bytes_and_returns_name(self):
        seen = {}
        payload = {"name": "i2isrc_ab.png", "subfolder": "", "type": "input"}
        with mock.patch.object(comfy_src._session, "post",
                               self._post(payload, seen)):
            name = comfy_src.upload(b"PNGDATA")
        self.assertEqual(name, "i2isrc_ab.png")
        self.assertTrue(seen["url"].endswith("/upload/image"))
        self.assertEqual(seen["files"]["image"][1], b"PNGDATA")
        self.assertTrue(seen["files"]["image"][0].startswith("i2isrc_"))
        self.assertEqual(seen["data"], {"overwrite": "true"})

    def test_subfolder_is_prefixed(self):
        seen = {}
        payload = {"name": "i2isrc_ab.png", "subfolder": "sub", "type": "input"}
        with mock.patch.object(comfy_src._session, "post",
                               self._post(payload, seen)):
            name = comfy_src.upload(b"x")
        self.assertEqual(name, "sub/i2isrc_ab.png")

    def test_failure_raises_runtime_error(self):
        def boom(*a, **kw):
            raise OSError("connection refused")
        with mock.patch.object(comfy_src._session, "post", boom):
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.upload(b"x")
        # 文案要能直接当回执发出去（`_fail_text` 认这个前缀，原样转给对方）
        self.assertTrue(str(cm.exception).startswith("源图没能传进 ComfyUI"))

    def test_waits_for_comfy_before_uploading(self):
        """上传前先等 ComfyUI——图生图起在入队之前，够不着 worker 那层等待。"""
        seen = {}
        payload = {"name": "i2isrc_ab.png", "subfolder": ""}
        with mock.patch.object(image_jobs, "wait_comfy_up",
                               return_value=True) as wait:
            with mock.patch.object(comfy_src._session, "post",
                                   self._post(payload, seen)):
                comfy_src.upload(b"x")
        self.assertEqual(wait.call_count, 1)
        # 上限必须跟文生图 worker 走同一个配置，不然又会出现两套口径
        self.assertEqual(wait.call_args.kwargs["limit"],
                         image_jobs.COMFY_WAIT_UP)

    def test_never_comes_up_does_not_post(self):
        """等满了还不起来：直接说「正在重启」，不去白传一次。"""
        with mock.patch.object(image_jobs, "wait_comfy_up", return_value=False):
            with mock.patch.object(comfy_src._session, "post") as post:
                with self.assertRaises(RuntimeError) as cm:
                    comfy_src.upload(b"x")
        post.assert_not_called()
        self.assertIn("正在重启", str(cm.exception))
        self.assertIn("再发一次", str(cm.exception))

    def test_connection_failure_retries_once(self):
        """连接被拒重发一次：ComfyUI 刚起来的第一下常是这种。"""
        calls = []

        def boom(*a, **kw):
            calls.append(1)
            raise OSError("[WinError 10061] 由于目标计算机积极拒绝，无法连接。")
        with mock.patch.object(comfy_src._session, "post", boom):
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.upload(b"x")
        self.assertEqual(len(calls), 2)
        self.assertIn("没在运行", str(cm.exception))

    def test_timeout_is_not_retried(self):
        """读超时说明它卡在别的任务上，重发只是再等一个 60 秒。"""
        calls = []

        def boom(*a, **kw):
            calls.append(1)
            raise OSError("HTTPConnectionPool: Read timed out. (read timeout=60)")
        with mock.patch.object(comfy_src._session, "post", boom):
            with self.assertRaises(RuntimeError) as cm:
                comfy_src.upload(b"x")
        self.assertEqual(len(calls), 1)
        self.assertIn("没应答", str(cm.exception))


class LoadWorkflowTest(unittest.TestCase):
    def test_missing_returns_none(self):
        self.assertIsNone(load_workflow(os.path.join("skills", "nope",
                                                     "workflow.json")))

    def test_broken_json_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bad.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("{ 这不是 json")
            self.assertIsNone(load_workflow(p))

    def test_bare_seed_placeholder_survives_parsing(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "wf.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"1": {"class_type": "KSampler", '
                        '"inputs": {"seed": __SEED__}}}')
            wf = load_workflow(p)
        self.assertEqual(wf["1"]["inputs"]["seed"], "__SEED__")


class I2IWorkflowShapeTest(unittest.TestCase):
    """`workflow_i2i.json` 的骨架形状——**两种机制分开验**。

    动漫那 12 份由 `_make_i2i_workflows.py` 从同目录的文生图骨架生成，
    **很容易漏跑一个渠道**——漏了那个渠道垫图会当场报「没有图生图工作流」。
    qwen 那份是**手写**的（机制不同，脚本刻意不生成它）。这里逐份验结构，
    不认任何具体节点编号（每个渠道的 id 都不一样）。

    ⚠️ **锁构图那 6 份不在本类里**（`LLLiteI2IShapeTest` 管）：它们的形状跟这 12 份
    正好相反（留 EmptyLatentImage、没有 VAEEncode），套这里的断言会全红。

    只读文件，不碰网络。
    """

    def _load(self, skill):
        wf = load_workflow(os.path.join(SKILLS, skill, "workflow_i2i.json"))
        self.assertIsNotNone(wf, "%s 缺 workflow_i2i.json" % skill)
        return wf

    def test_the_whitelist_is_redraw_plus_lllite_plus_qwen(self):
        """白名单 = 12 个重绘档 + 7 个锁构图档 + qwen 两个编辑/修复档 + 极光 + anima-real。

        2026-11-18 用户拍板：qwen-hd / qwen30 已下架，不再进白名单；
        krea2 系只给 `krea2-jiguang` 做同渠道图生图试点。
        2026-12-04 P1：`rs29` / `anima-real` / `anima-line` / `anima-2s` 都走真垫图
        （VAEEncode + d0.6）——rs29 套 Canny+LLLite 实测锁不住姿势（2.9B 上 LLLite
        不生效），所以锁构图组仍是 6 个；白名单 = 12 + 6 + qwen 两个 + 极光 + 这 4 个
        = 25 条。
        2026-12-05 三度收紧：群友实测 anima/silver/hd_3/rs29 垫图「脸和配色被自家
        LoRA 整体重画」，用户拍板只留 qwen 两个 + 极光；NAI 一起关。
        两张封存表（12 + 6）仍保留在模块里，骨架文件没删，所以这里只断言白名单
        收缩、不再断言「白名单 = 两张表 + 那 4 条」。
        """
        self.assertEqual(len(gi._I2I_ANIMA_SKILLS), 12)
        self.assertEqual(len(gi._I2I_LLLITE_SKILLS), 6)
        # 封存表还在（要开回来直接加回白名单）
        for sealed in gi._I2I_ANIMA_SKILLS + gi._I2I_LLLITE_SKILLS:
            self.assertNotIn(sealed, gi._I2I_SKILLS)
        self.assertEqual(
            gi._I2I_SKILLS,
            ("qwen_image_v1", "qwen-restore", "krea2-jiguang", "sty-qinggan"))
        self.assertEqual(len(gi._I2I_SKILLS), 4)
        # 两组机制不许重叠：同一份骨架不可能既删 EmptyLatentImage 又留着它
        self.assertEqual(
            set(gi._I2I_ANIMA_SKILLS) & set(gi._I2I_LLLITE_SKILLS), set())
        for skill in ("qwen_image_v1", "krea2-jiguang", "qwen-restore",
                      "sty-qinggan"):
            self.assertIn(skill, gi._I2I_SKILLS)
        for skill in ("krea2", "krea2-mingyin", "qwen-hd", "qwen30",
                      "image_gen_v1", "nffa", "miao", "cunny",
                      "anima-line", "anima-real", "anima-2s", "rs29",
                      "silver", "silver-hd", "hd_3_clear"):
            self.assertNotIn(skill, gi._I2I_SKILLS)

    def test_all_twelve_have_the_i2i_shape(self):
        for skill in gi._I2I_ANIMA_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                kinds = [n["class_type"] for n in wf.values()]
                # 图生图的全部差别就在 latent 从哪来：空 latent 换成编码源图
                self.assertNotIn("EmptyLatentImage", kinds)
                self.assertEqual(kinds.count("LoadImage"), 1)
                self.assertEqual(kinds.count("VAEEncode"), 1)
                # 采样/放大那一整套照抄文生图，一样不少
                self.assertEqual(kinds.count("KSampler"), 2)
                self.assertEqual(kinds.count("LatentUpscaleBy"), 1)

    def test_the_two_placeholders_are_there_to_be_filled(self):
        """运行时只替换这两个占位符，重绘骨架里必须原样留着它们。"""
        for skill in gi._I2I_ANIMA_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                self.assertTrue(any(
                    (n.get("inputs") or {}).get("image") == "__SOURCE_IMAGE__"
                    for n in wf.values()), "LoadImage 没留 __SOURCE_IMAGE__")
                self.assertTrue(any(
                    (n.get("inputs") or {}).get("denoise") == "__DENOISE__"
                    for n in wf.values()), "一段 KSampler 没留 __DENOISE__")

    def test_the_encoder_feeds_the_first_stage(self):
        """一段必须吃 VAEEncode 出来的 latent——接错了就等于没垫图。"""
        for skill in gi._I2I_ANIMA_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                enc = [nid for nid, n in wf.items()
                       if n["class_type"] == "VAEEncode"][0]
                stage1 = [nid for nid, n in wf.items()
                          if n["class_type"] == "KSampler"
                          and n["inputs"].get("latent_image") == [enc, 0]]
                self.assertEqual(len(stage1), 1,
                                 "没有唯一的一段 KSampler 吃 VAEEncode 的 latent")

    def test_qwen_edit_skeleton_is_a_different_shape(self):
        """qwen 的**漫画加气泡骨架**（`workflow_i2i.json`）不是重绘那一套。

        参考图进的是 `TextEncodeQwenImage21`（视觉 token + reference_latents），
        latent 由那个节点的第三个输出给出——**空** latent。所以 denoise 必须写死
        1：给 0.6 等于在全零 latent 上半重绘，参考图的位置信息直接被搅乱。
        2026-11-18 起 QQ 生图改用 `workflow_i2i_qq.json`（1536 / LoRA / denoise 1.0），
        这份原文件留给漫画加气泡，**必须保持 denoise 1、不加 LoRA**。
        """
        skill = "qwen_image_v1"
        wf = self._load(skill)
        kinds = [n["class_type"] for n in wf.values()]
        self.assertEqual(kinds.count("LoadImage"), 1)
        self.assertEqual(kinds.count("TextEncodeQwenImage21"), 1)
        self.assertNotIn("VAEEncode", kinds)
        self.assertNotIn("EmptyLatentImage", kinds)
        self.assertNotIn("EmptySD3LatentImage", kinds)
        self.assertEqual(kinds.count("KSampler"), 1)
        self.assertNotIn("__DENOISE__", json.dumps(wf))
        self.assertNotIn("LoraLoaderModelOnly", kinds)
        load = [nid for nid, n in wf.items()
                if n["class_type"] == "LoadImage"][0]
        self.assertEqual(wf[load]["inputs"]["image"], "__SOURCE_IMAGE__")
        enc = [nid for nid, n in wf.items()
               if n["class_type"] == "TextEncodeQwenImage21"][0]
        self.assertEqual(wf[enc]["inputs"]["images.image_1"], [load, 0])
        ks = [n for n in wf.values()
              if n["class_type"] == "KSampler"][0]["inputs"]
        self.assertEqual(ks["latent_image"], [enc, 2])
        self.assertEqual(ks["positive"], [enc, 0])
        self.assertEqual(ks["negative"], [enc, 1])
        self.assertEqual(ks["denoise"], 1)

    def test_qwen_qq_i2i_skeleton_uses_new_params(self):
        """QQ 生图的 qwen i2i：1248 面积档 / 25 步 / 真人 LoRA / `__DENOISE__` / 2x。"""
        wf = load_workflow(os.path.join(
            SKILLS, "qwen_image_v1", "workflow_i2i_qq.json"))
        self.assertIsNotNone(wf)
        enc = [n for n in wf.values()
               if n["class_type"] == "TextEncodeQwenImage21"][0]["inputs"]
        self.assertEqual(enc["resolution"], 1248)
        lora = [nid for nid, n in wf.items()
                if n["class_type"] == "LoraLoaderModelOnly"]
        self.assertEqual(len(lora), 1)
        ks = [n for n in wf.values()
              if n["class_type"] == "KSampler"][0]["inputs"]
        self.assertEqual(ks["steps"], 25)
        self.assertEqual(ks["model"], [lora[0], 0])
        self.assertEqual(ks["denoise"], "__DENOISE__")
        self.assertIn("UpscaleModelLoader", [n["class_type"] for n in wf.values()])

    def test_hd_3_is_not_in_the_redraw_group(self):
        """三档**不在重绘组里**——它 2026-10-10 起走的是锁构图那条（见下一个类）。

        这条钉的是「别顺手把 hd_3_* 塞进 `_I2I_ANIMA_SKILLS`」：那一组的骨架是
        `LoadImage → VAEEncode` 形状，hd_3 的骨架里根本没有 VAEEncode。
        """
        for style in ("clear", "soft", "gloss", "curvy"):
            skill = "hd_3_" + style
            self.assertTrue(os.path.isdir(os.path.join(SKILLS, skill)),
                            "文生图渠道 %s 应该还在" % skill)
            self.assertNotIn(skill, gi._I2I_ANIMA_SKILLS)
            self.assertIn(skill, gi._I2I_LLLITE_SKILLS)


class QwenT2IParamsTest(unittest.TestCase):
    """2026-11-18 Qwen 文生图统一口径：25 步 / 1024×1536 / 真人 LoRA / 2x。"""

    def _wf(self):
        wf = load_workflow(os.path.join(SKILLS, "qwen_image_v1",
                                        "workflow.json"))
        self.assertIsNotNone(wf)
        return wf

    def test_steps_and_base_resolution(self):
        wf = self._wf()
        ks = [n["inputs"] for n in wf.values()
              if n["class_type"] == "KSampler"][0]
        self.assertEqual(ks["steps"], 25)
        self.assertEqual(ks["cfg"], 1.0)
        latent = [n["inputs"] for n in wf.values()
                  if n["class_type"] == "EmptySD3LatentImage"][0]
        self.assertEqual((latent["width"], latent["height"]), (1024, 1536))

    def test_real_lora_is_wired_into_the_sampler(self):
        wf = self._wf()
        lora = [nid for nid, n in wf.items()
                if n["class_type"] == "LoraLoaderModelOnly"]
        self.assertEqual(len(lora), 1)
        self.assertEqual(wf[lora[0]]["inputs"]["lora_name"],
                         "hina_QwenImage2.1_asianMix_Lora_v3.0-rank64.safetensors")
        ks = [n["inputs"] for n in wf.values()
              if n["class_type"] == "KSampler"][0]
        self.assertEqual(ks["model"], [lora[0], 0])

    def test_output_goes_through_2x_upscale(self):
        wf = self._wf()
        up = [nid for nid, n in wf.items()
              if n["class_type"] == "ImageUpscaleWithModel"]
        self.assertEqual(len(up), 1)
        save = [n["inputs"] for n in wf.values()
                if n["class_type"] == "SaveImage"][0]
        self.assertEqual(save["images"], [up[0], 0])


class Krea2JiguangI2IShapeTest(unittest.TestCase):
    """2026-11-18 krea2 只在极光上加同渠道图生图（其余 krea2 仍只文生图）。"""

    def test_only_jiguang_has_an_i2i_skeleton(self):
        self.assertTrue(os.path.exists(os.path.join(
            SKILLS, "krea2-jiguang", "workflow_i2i.json")))
        for skill in ("krea2-mingyin", "krea2-real", "krea2-general"):
            self.assertFalse(os.path.exists(os.path.join(
                SKILLS, skill, "workflow_i2i.json")),
                "%s 不该有 i2i 骨架" % skill)

    def test_shape_is_redraw_with_placeholders(self):
        wf = load_workflow(os.path.join(SKILLS, "krea2-jiguang",
                                        "workflow_i2i.json"))
        self.assertIsNotNone(wf)
        kinds = [n["class_type"] for n in wf.values()]
        self.assertEqual(kinds.count("LoadImage"), 1)
        self.assertEqual(kinds.count("VAEEncode"), 1)
        self.assertEqual(kinds.count("KSampler"), 2)
        self.assertTrue(any(
            (n.get("inputs") or {}).get("image") == "__SOURCE_IMAGE__"
            for n in wf.values()))
        self.assertTrue(any(
            (n.get("inputs") or {}).get("denoise") == "__DENOISE__"
            for n in wf.values()))
        self.assertIn("LatentUpscaleBy", kinds)
        self.assertIn("UpscaleModelLoader", kinds)


class LLLiteI2IShapeTest(unittest.TestCase):
    """锁构图骨架（`silver` / `silver-hd` / `hd_3_×4`）——**形状和上面那 12 份相反**。

    这 6 份由 `_make_i2i_workflows.py --only lllite` 生成：`EmptyLatentImage` 留着、
    一段 denoise 仍是 1.0，参考图只走一条 LLLite 支路
    （`ModelPatchLoader + LoadImage + Canny + ImageInvert + AnimaLLLiteApply`）。

    设计口径（用户 2026-10-10 拍板）：
    - **输出尺寸是渠道自己的画布**，参考图只当构图条件、不参与定尺寸；
    - **不是垫图重绘**——「在这张图上改」那条路只给 qwen；
    - 「锁不锁构图」不另加参数，模型传不传 `source_image` 就是那个开关。

    实测（本机 5070，2026-10-09）：LLLite **耗时 +0 秒**、同 seed 像素差 0.0000、
    提示词与参考图冲突时**提示词赢**。所以别把它当姿态复刻用。

    只读文件，不碰网络。
    """

    # 生成脚本 `_make_i2i_workflows.py` 里的同名常量。**改了那边必须同步改这里**
    # ——这几条断言就是拿来钉住「脚本跑过、而且参数没被人手改」的。
    PATCH = "anima-lllite-any-test-like-v2.safetensors"
    STRENGTH = 0.92
    END = 0.92
    CANNY = (0.12, 0.3)
    CHAIN = ("ModelPatchLoader", "LoadImage", "Canny", "ImageInvert",
             "AnimaLLLiteApply")

    def _load(self, skill):
        wf = load_workflow(os.path.join(SKILLS, skill, "workflow_i2i.json"))
        self.assertIsNotNone(wf, "%s 缺 workflow_i2i.json" % skill)
        return wf

    def _one(self, wf, class_type):
        ids = [nid for nid, n in wf.items() if n["class_type"] == class_type]
        self.assertEqual(len(ids), 1,
                         "预期恰好 1 个 %s，实际 %d 个" % (class_type, len(ids)))
        return ids[0]

    def _stage1(self, wf):
        lat = self._one(wf, "EmptyLatentImage")
        stage1 = [nid for nid, n in wf.items()
                  if n["class_type"] == "KSampler"
                  and n["inputs"].get("latent_image") == [lat, 0]]
        self.assertEqual(len(stage1), 1, "没有唯一的一段 KSampler 吃空 latent")
        return stage1[0], lat

    def test_the_six_are_all_visible_and_have_a_skeleton(self):
        """6 个锁构图档都在售（`list_skills` 里看得到）——不然模型点不到这个名字。"""
        from app.core.skills import list_skills
        visible = set(list_skills())
        self.assertEqual(len(gi._I2I_LLLITE_SKILLS), 6)
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                self.assertIn(skill, visible, "%s 对外不可见，模型点不到" % skill)
                self.assertTrue(os.path.isdir(os.path.join(SKILLS, skill)))
                self._load(skill)

    def test_latent_is_still_empty_so_the_output_is_our_canvas(self):
        """`EmptyLatentImage` 必须**留着**，尺寸就是本档画布 1024×1536。

        这正是「参考图只是参考图」的实现：出图尺寸由本档画布定，参考图不参与。
        跟那 12 份重绘骨架**正好相反**（它们删了 EmptyLatentImage 换 VAEEncode）。
        """
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                kinds = [n["class_type"] for n in wf.values()]
                self.assertNotIn("VAEEncode", kinds)
                lat = wf[self._one(wf, "EmptyLatentImage")]["inputs"]
                self.assertEqual((lat["width"], lat["height"]), (1024, 1536))
                self.assertEqual(lat["batch_size"], 1)
                # 采样 / 放大那一整套照抄文生图，一样不少
                self.assertEqual(kinds.count("KSampler"), 2)
                self.assertEqual(kinds.count("LatentUpscaleBy"), 1)

    def test_first_pass_denoise_is_still_one(self):
        """一段 denoise 保持 1.0，且**不许**出现 `__DENOISE__`。

        垫图重绘那 12 份这里留的是 `__DENOISE__`（运行时灌 `I2I_DENOISE` = 0.6）。
        这一组要是漏了那个占位符进去，运行时会把 0.6 灌进来——等于把参考图当垫图
        用，半重绘，出图就不是「重画」而是「描」了。
        """
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                stage1, _ = self._stage1(wf)
                self.assertEqual(wf[stage1]["inputs"]["denoise"], 1)
                self.assertNotIn("__DENOISE__", json.dumps(wf))

    def test_the_lllite_chain_is_wired_end_to_end(self):
        """五个节点各一个，链条必须是 `LoadImage → Canny → ImageInvert → LLLite`。"""
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                for kind in self.CHAIN:
                    self._one(wf, kind)
                patch = self._one(wf, "ModelPatchLoader")
                load = self._one(wf, "LoadImage")
                canny = self._one(wf, "Canny")
                inv = self._one(wf, "ImageInvert")
                apply = self._one(wf, "AnimaLLLiteApply")

                # 运行时只替换这一个占位符（`_apply_i2i_placeholders`）
                self.assertEqual(wf[load]["inputs"]["image"], "__SOURCE_IMAGE__")
                self.assertEqual(wf[canny]["inputs"]["image"], [load, 0])
                self.assertEqual(wf[inv]["inputs"]["image"], [canny, 0])
                self.assertEqual(wf[apply]["inputs"]["image"], [inv, 0])
                self.assertEqual(wf[apply]["inputs"]["model_patch"], [patch, 0])
                self.assertEqual(wf[patch]["inputs"]["name"], self.PATCH)
                self.assertEqual(wf[apply]["inputs"]["strength"], self.STRENGTH)
                self.assertEqual(wf[apply]["inputs"]["start_percent"], 0.0)
                self.assertEqual(wf[apply]["inputs"]["end_percent"], self.END)
                self.assertEqual((wf[canny]["inputs"]["low_threshold"],
                                  wf[canny]["inputs"]["high_threshold"]),
                                 self.CANNY)

    def test_lllite_sits_between_the_model_chain_and_the_first_pass(self):
        """一段的 `model` 必须指向 LLLite，LLLite 的 `model` 再接回原来的模型链尾。

        接错方向等于没接：`AnimaLLLiteApply.model` 要是接到了自己或二段，ComfyUI
        要么报环、要么整条支路白挂（模型没被 patch，参考图完全不生效）。
        """
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                wf = self._load(skill)
                apply = self._one(wf, "AnimaLLLiteApply")
                stage1, _ = self._stage1(wf)
                self.assertEqual(wf[stage1]["inputs"]["model"], [apply, 0])

                src = wf[apply]["inputs"]["model"][0]
                self.assertIn(src, wf, "LLLite 的 model 指向不存在的节点 %s" % src)
                self.assertNotEqual(src, apply, "LLLite 的 model 接到了自己")
                # 模型链尾只喂 LLLite 一个：还有别的消费者的话，插进去会顺带改到它
                consumers = [nid for nid, n in wf.items()
                             if nid != apply
                             and (n.get("inputs") or {}).get("model") == [src, 0]]
                self.assertEqual(consumers, [],
                                 "模型链尾 %s 还被 %s 消费" % (src, consumers))
                # 二段不吃 LLLite——它在 denoise 0.25 上只做细节精修，构图早定了
                stage2 = [nid for nid, n in wf.items()
                          if n["class_type"] == "KSampler" and nid != stage1][0]
                self.assertNotEqual(wf[stage2]["inputs"]["model"], [apply, 0])

    def test_the_t2i_skeleton_is_untouched(self):
        """锁构图只加在 `workflow_i2i.json` 上——文生图骨架一个节点都不许多。

        顺手钉住「生成脚本没把两种骨架写串」：A 路的产物里出现 LLLite 节点、
        或者 B 路的产物污染了 `workflow.json`，都算串了。
        """
        for skill in gi._I2I_LLLITE_SKILLS:
            with self.subTest(skill=skill):
                t2i = load_workflow(os.path.join(SKILLS, skill, "workflow.json"))
                self.assertIsNotNone(t2i)
                kinds = {n["class_type"] for n in t2i.values()}
                self.assertFalse(
                    kinds & set(self.CHAIN),
                    "%s 的文生图骨架混进了图生图节点：%s"
                    % (skill, kinds & set(self.CHAIN)))
                self.assertIn("EmptyLatentImage", kinds)


class _I2IRunner(object):
    """跑 generate_image 本体，拦住提交那一刻看它到底送了什么。

    故意不是 TestCase——两个 i2i 用例类（本机 12 渠道 / NAI 云端）共用这套拦截，
    直接继承 TestCase 的话基类的用例会在子类里再跑一遍。
    """

    KEY = ("group", 999001)

    def _run(self, comfy_alive=True, **kw):
        captured = {}

        def fake_queue(workflow):
            captured.update(workflow)
            return "pid-i2i"

        gi.image_jobs._reset()
        for patcher in (
            mock.patch.object(gi, "_qq_gate", lambda: None),
            # 入队前探活 / 提交前查显存水位：不挡就会真去 GET 真机的
            # /system_stats——本模块自称「零网络」，这两条是漏网的。
            # `comfy_alive` 由调用方决定真假：垫图正是要在「它不在线」时照样
            # 入队（2026-10-31），所以这一个不能写死。
            mock.patch.object(gi.image_jobs, "comfy_alive",
                              lambda: comfy_alive),
            mock.patch.object(gi.image_jobs, "_free_vram_gb", lambda: None),
            # 提交动作现在发生在 image_jobs 的 worker 里，所以拦的是它那边
            mock.patch.object(gi.image_jobs, "_queue_prompt", fake_queue),
            mock.patch.object(gi.image_jobs, "_ensure_worker", lambda: None),
            mock.patch.object(gi.image_jobs, "wait_done",
                              # abort 是 2026-10-22 加的任务级中断信号（漫画台
                              # 「中断全部」）；这条链路不测中断，收下不用。
                              lambda pid, timeout=None, abort=None:
                                  {"outputs": {}}),
            mock.patch.object(gi.image_jobs, "_send_text", lambda *a: None),
            mock.patch.object(gi, "is_cancelled", lambda: False),
            mock.patch.object(qq_api, "current_context", lambda: self.KEY),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        out = gi._generate_image(**kw)
        gi.image_jobs._drain()          # 队列是同步驱动的，提交那一刻才看得见
        return out, captured

    def _feed(self, name="i2isrc_x.png", seen=None):
        """把「取图 → 缩放 → 上传」三步全换成假的。

        `seen` 非 None 时顺手记下 fit 的 max_side——那是源图被缩到多少的凭据。
        """
        def fake_fit(raw, max_side=None):
            if seen is not None:
                seen["max_side"] = max_side
            return b"FIT", (max_side or comfy_src.MAX_SIDE, 8)

        return (
            mock.patch.object(comfy_src, "resolve",
                              lambda spec: (b"RAW", "引用的那张图")),
            mock.patch.object(comfy_src, "fit", fake_fit),
            # wait 是 2026-10-31 加的：worker 等到 ComfyUI 在线后才传，传的时候
            # 自然不用再等一遍（`_upload_i2i` 传 wait=False）。
            mock.patch.object(comfy_src, "upload",
                              lambda raw, wait=True: name),
        )

    def _kinds(self, wf):
        return {n["class_type"] for n in wf.values()}

    def _one(self, wf, class_type):
        hits = [nid for nid, n in wf.items() if n["class_type"] == class_type]
        self.assertEqual(len(hits), 1, "预期恰好一个 %s，实际 %s"
                         % (class_type, hits))
        return hits[0]


class I2IFlowTest(_I2IRunner, unittest.TestCase):
    """**重绘**式垫图的管道：换骨架、填占位符、按本档画布缩源图。

    2026-12-05 三度收紧后，重绘式垫图只剩 `qwen_image_v1` / `qwen-restore` /
    `krea2-jiguang`，所以这一类的垫图用例**统一点名 `krea2-jiguang`**——它和当年
    那 12 个动漫档是同一形状（LoadImage → VAEEncode → 一段采样，denoise 0.6），
    管道逻辑完全一样，只是渠道名字换了。已封存的 12 + 6 档改成断言「降级文生图」。

    （qwen 的垫图是**编辑**形状，单独在 `QwenEditFlowTest`。）
    """

    def test_default_call_is_still_text2img(self):
        """不传 source_image 就**一行图生图逻辑都不走**——文生图原样不动。"""
        out, wf = self._run(prompt="1girl, solo", skill="anima_clear")
        self.assertIn("任务已提交", out)
        kinds = self._kinds(wf)
        self.assertIn("EmptyLatentImage", kinds)
        self.assertNotIn("LoadImage", kinds)
        self.assertNotIn("VAEEncode", kinds)
        self.assertNotIn("垫的是", out)
        texts = [n["inputs"].get("text") for n in wf.values()
                 if n["class_type"] == "CLIPTextEncode"]
        self.assertIn("@kibro, 1girl, solo", texts)   # 模板前缀没被弄丢

    def test_source_image_switches_to_i2i(self):
        """给了源图：骨架换成 LoadImage → VAEEncode → 一段采样。"""
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            out, wf = self._run(prompt="把衣服换成红色", skill="krea2-jiguang",
                                source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("垫的是引用的那张图", out)      # 垫了哪张要回给模型，免得它说错
        kinds = self._kinds(wf)
        self.assertIn("LoadImage", kinds)
        self.assertIn("VAEEncode", kinds)
        self.assertNotIn("EmptyLatentImage", kinds)
        load = self._one(wf, "LoadImage")
        self.assertEqual(wf[load]["inputs"]["image"], "i2isrc_x.png")
        enc = self._one(wf, "VAEEncode")
        self.assertEqual(wf[enc]["inputs"]["pixels"], [load, 0])

    def test_the_first_stage_takes_the_encoded_source(self):
        """一段的 latent 来自编码后的源图，denoise 定死 0.6（不给模型调）。"""
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            _, wf = self._run(prompt="x", skill="krea2-jiguang", source_image="1")
        enc = self._one(wf, "VAEEncode")
        stage1 = [nid for nid, n in wf.items()
                  if n["class_type"] == "KSampler"
                  and n["inputs"].get("latent_image") == [enc, 0]]
        self.assertEqual(len(stage1), 1)
        self.assertEqual(wf[stage1[0]]["inputs"]["denoise"], gi.I2I_DENOISE)

    def test_denoise_from_the_model_is_ignored(self):
        """模型传了 denoise 也不认——它一调就会以为「调低 = 只微调」。"""
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1", denoise=0.2)
        self.assertIn("任务已提交", out)
        enc = self._one(wf, "VAEEncode")
        stage1 = [nid for nid, n in wf.items()
                  if n["class_type"] == "KSampler"
                  and n["inputs"].get("latent_image") == [enc, 0]][0]
        self.assertEqual(wf[stage1]["inputs"]["denoise"], gi.I2I_DENOISE)

    def test_krea2_jiguang_uses_the_global_i2i_denoise(self):
        """极光 i2i 走全局 0.6，源图缩到它自己的 1216 画布。"""
        seen = {}
        p1, p2, p3 = self._feed(seen=seen)
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1")
        self.assertIn("任务已提交", out)
        enc = self._one(wf, "VAEEncode")
        stage1 = [nid for nid, n in wf.items()
                  if n["class_type"] == "KSampler"
                  and n["inputs"].get("latent_image") == [enc, 0]][0]
        self.assertEqual(wf[stage1]["inputs"]["denoise"], gi.I2I_DENOISE)
        self.assertEqual(seen["max_side"], 1216)

    def test_source_is_scaled_to_the_channels_own_canvas(self):
        """本档画布缩源图的逻辑只对**还能垫图**的渠道生效。

        2026-12-05 三度收紧前这里钉的是「anima_clear 缩到 1024 / hd_fast 系缩到
        1536」；那三档已封存，填 `source_image` 直接降级文生图，所以现在钉的是
        「**不再按本档画布缩源图**」——空 latent 在、没有 VAEEncode、回执里点了名。
        """
        for skill in ("anima_clear", "hd_fast_clear", "hd_2_gloss"):
            with self.subTest(skill=skill):
                seen = {}
                p1, p2, p3 = self._feed(seen=seen)
                with p1, p2, p3:
                    out, wf = self._run(prompt="x", skill=skill, source_image="1")
                self.assertIn("任务已提交", out)
                self.assertIn("不接图生图", out, skill)
                kinds = self._kinds(wf)
                self.assertIn("EmptyLatentImage", kinds)
                self.assertNotIn("VAEEncode", kinds)
                self.assertNotIn("max_side", seen, skill)

    def test_every_supported_tier_can_be_fed(self):
        """还能垫图的**重绘**档来者不拒；已封存的 12 档一律降级、不留半个占位符。

        2026-12-05 三度收紧：`anima_soft` / `hd_2_clear` 这些已经关了，不能再用
        「能喂进去」去钉它们；管道能力改由 `krea2-jiguang` 代表。
        """
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("VAEEncode", self._kinds(wf))
        for skill in ("anima_soft", "anima_curvy", "hd_fast_gloss",
                      "hd_2_clear", "hd_2_curvy"):
            with self.subTest(sealed=skill):
                p1, p2, p3 = self._feed()
                with p1, p2, p3:
                    out, wf = self._run(prompt="x", skill=skill,
                                        source_image="1")
                self.assertIn("任务已提交", out)
                self.assertIn("不接图生图", out, skill)
                self.assertNotIn("VAEEncode", self._kinds(wf), skill)

    def test_second_stage_upscale_survives(self):
        """二段放大照抄不动——极光垫图仍走 1.5× 那段 latent 放大。"""
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            _, wf = self._run(prompt="x", skill="krea2-jiguang", source_image="1")
        up = self._one(wf, "LatentUpscaleBy")
        self.assertEqual(wf[up]["inputs"]["scale_by"], 1.5)

    def test_a_channel_without_a_skeleton_degrades_to_t2i(self):
        """没有 i2i 骨架的渠道（`nffa`）**不再硬拒**：丢掉垫图、按文生图重画。

        2026-10-11 改的，原先这里钉的是「nffa 不支持图生图」那句拒收。起因是
        233 群实录：引用图 +「anima 写实，要全身照，脚趾露出」被模型垫了图 →
        `anima-real` 没有骨架 → 对方拿到一句「不支持」，还得自己补一句「文生图」
        重发一遍，而「照这张改词重画」本来就是默认动作。

        ⚠️ 这里**故意不 patch** `comfy_src.resolve`：本轮没有任何图，真去取图会
        报「这儿没有图」。所以它没被调到，本身就是「降级发生在读源图之前」的
        凭据——顺序反了这条会红。
        """
        out, wf = self._run(prompt="x", skill="nffa", source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("nffa 不接图生图", out)     # 说明里点名是哪个渠道
        self.assertTrue(wf)                         # 图照出：走本档文生图骨架
        self.assertNotIn("VAEEncode", self._kinds(wf))

    def test_lllite_channel_submits_the_lock_composition_chain(self):
        """`silver` 的锁构图链**已封存**：填 `source_image` 退回文生图，不挂 LLLite。

        2026-12-05 三度收紧前这里钉的是「空 latent 留着、denoise 仍是 1、LLLite
        挂在模型链上」；那 6 档现在一起关（群友实测垫图脸和配色被重画），
        所以改成钉「降级」：工作流里既没有 LLLite 那串节点、也没有 LoadImage。
        """
        p1, p2, p3 = self._feed(name="i2isrc_silver.png")
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="silver", source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("不接图生图", out)
        kinds = self._kinds(wf)
        self.assertIn("EmptyLatentImage", kinds)
        self.assertNotIn("VAEEncode", kinds)
        self.assertNotIn("LoadImage", kinds)
        self.assertNotIn("__DENOISE__", json.dumps(wf))
        for kind in ("ModelPatchLoader", "Canny", "ImageInvert",
                     "AnimaLLLiteApply"):
            self.assertNotIn(kind, kinds)

    def test_source_failure_reports_and_submits_nothing(self):
        """取不到源图就报错，**绝不悄悄退回文生图**。

        对方以为改的是自己那张，收到的却是凭空画的，比直接报错糟得多。
        """
        with mock.patch.object(comfy_src, "resolve",
                               side_effect=RuntimeError("这儿没有图")):
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1")
        self.assertEqual(out, "这儿没有图")
        self.assertEqual(wf, {})

    def test_upload_failure_stops_the_job_but_keeps_it_queued(self):
        """上传失败在 worker 里收场：这张不提交，但**入队本身是成功的**。

        2026-10-31 之前上传发生在入队前，失败时 `_generate_image` 直接返回
        「传不进去」，一张都没排上。现在源图跟着任务进队列，等 ComfyUI 上线
        才传——传不上去是 worker 阶段的事，所以：
          · 回执照常是「已提交」（对，它确实排上了）
          · 但工作流不会被提交给 ComfyUI（否则画出来的是没垫图的另一张）
          · 失败由 `_notice` 单独发一句，对方不会干等
        """
        p1, p2, _ = self._feed()
        with p1, p2, mock.patch.object(comfy_src, "upload",
                                       side_effect=RuntimeError("传不进去")):
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1")
        self.assertIn("任务已提交", out)
        self.assertEqual(wf, {})

    def test_offline_comfy_still_queues_the_i2i(self):
        """ComfyUI 不在线时，垫图**照样排进队列**，回执说「正在重启，自动开画」。

        用户原话（2026-10-31）：「难道不应该是垫图到队列，然后等待 ComfyUI
        跑起来之后自动跑吗？应该是说 ComfyUI 正在重启，重启后自动推送。」

        以前上传发生在入队之前，探不到 ComfyUI 就直接返回「源图传不进」，
        一张都没排上——这正是「有时候报这个错」的来源。
        """
        p1, p2, p3 = self._feed(name="i2isrc_after_wake.png")
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="krea2-jiguang",
                                source_image="1", comfy_alive=False)
        # 是「排上了」而不是「传不进去」
        self.assertIn("任务已收到", out)
        self.assertIn("正在重启", out)
        self.assertNotIn("传不进", out)
        # 而且工作流确实提交了，LoadImage 里是上传后的真名（不是占位符）
        load = self._one(wf, "LoadImage")
        self.assertEqual(wf[load]["inputs"]["image"], "i2isrc_after_wake.png")

    def test_blank_source_image_is_not_i2i(self):
        """空串等于没传（`if str(source_image or "").strip()`）——别把它当垫图。"""
        out, wf = self._run(prompt="x", source_image="")
        self.assertIn("任务已提交", out)
        self.assertIn("EmptyLatentImage", self._kinds(wf))


class QwenEditFlowTest(_I2IRunner, unittest.TestCase):
    """qwen 的图生图 = **编辑**：源图当参考图进文本编码节点，不是进 latent。

    2026-11-18 用户统一口径：QQ 生图走 `workflow_i2i_qq.json`——1248 面积档
    （≈1024×1536）/ 25 步 / 真人 LoRA / denoise 1.0 / 末尾 2x。denoise 由
    `I2I_DENOISE_BY_SKILL` 按渠道给，模型传的值一律不认。**1.0 是硬口径**：编解码
    节点吐的是全零 latent，实测 0.85 会出平铺废图，别按「保留原图」去调低。
    `resolution` 也别写 1536：实测 16G 内存直接被打爆、ComfyUI 重启。
    """

    def _edit(self, **kw):
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            return self._run(prompt="change her coat to red, keep everything "
                                     "else exactly the same",
                             skill="qwen_image_v1", source_image="1", **kw)

    def test_edit_channel_is_open(self):
        """白名单里有它：传 source_image 不再被拒，回执也说清了垫的是哪张。"""
        out, wf = self._edit()
        self.assertIn("任务已提交", out)
        self.assertIn("垫的是引用的那张图", out)
        kinds = self._kinds(wf)
        self.assertIn("LoadImage", kinds)
        self.assertIn("TextEncodeQwenImage21", kinds)
        # 重绘那条链一格都没掺进来
        self.assertNotIn("VAEEncode", kinds)
        self.assertNotIn("EmptySD3LatentImage", kinds)

    def test_the_instruction_reaches_the_edit_encoder(self):
        """指令进的是 `TextEncodeQwenImage21.prompt`——写错地方等于没下指令。"""
        _, wf = self._edit()
        enc = self._one(wf, "TextEncodeQwenImage21")
        self.assertIn("change her coat to red",
                      wf[enc]["inputs"]["prompt"])

    def test_the_reference_enters_through_the_encoder(self):
        """源图文件名填进 LoadImage，且 LoadImage 接到编码节点的 images.image_1。"""
        _, wf = self._edit()
        load = self._one(wf, "LoadImage")
        self.assertEqual(wf[load]["inputs"]["image"], "i2isrc_x.png")
        enc = self._one(wf, "TextEncodeQwenImage21")
        self.assertEqual(wf[enc]["inputs"]["images.image_1"], [load, 0])

    def test_denoise_is_one(self):
        """Qwen i2i denoise 定死 1.0，模型传什么都不改。

        2026-11-18 实测：`TextEncodeQwenImage21` 的 latent 输出是全零，
        0.85 在零 latent 起跑会出平铺废图；参考图走 reference_latents，
        保原样靠 prompt，不靠降 denoise。
        """
        for kw in ({}, {"denoise": 0.2}, {"denoise": 0.85}):
            with self.subTest(**kw):
                _, wf = self._edit(**kw)
                ks = [n for n in wf.values()
                      if n["class_type"] == "KSampler"][0]
                self.assertEqual(ks["inputs"]["denoise"], 1.0)

    def test_no_placeholder_survives_the_submit(self):
        """占位符一个都不许带着走：`__DENOISE__` 漏在骨架里会被灌进 0.6。"""
        _, wf = self._edit()
        self.assertNotIn("__", json.dumps(wf, ensure_ascii=False))

    def test_seed_is_still_honoured(self):
        """种子在本渠道照样有效（对方点名要「用这个种子再改一次」）。"""
        p1, p2, p3 = self._feed()
        with p1, p2, p3:
            out, wf = self._run(prompt="x", skill="qwen_image_v1",
                                source_image="1", seed=12345)
        self.assertIn("任务已提交", out)
        ks = [n for n in wf.values() if n["class_type"] == "KSampler"][0]
        self.assertEqual(ks["inputs"]["seed"], 12345)

    def test_source_fits_the_qwen_canvas(self):
        """源图按 Qwen 文生图画布长边缩：`EmptySD3LatentImage` 的 1024×1536
        → 1536，再由节点 `resolution=1248` 归到约 1024×1536 面积档。
        """
        seen = {}
        p1, p2, p3 = self._feed(seen=seen)
        with p1, p2, p3:
            out, _ = self._run(prompt="x", skill="qwen_image_v1",
                               source_image="1")
        self.assertIn("任务已提交", out)
        self.assertEqual(seen["max_side"], 1536)

    def test_source_failure_submits_nothing(self):
        """取不到源图就报错，**绝不退回文生图**——改图失败却凭空画一张，
        对方看不出那张不是他给的那张。"""
        with mock.patch.object(comfy_src, "resolve",
                               side_effect=RuntimeError("这儿没有图")):
            out, wf = self._run(prompt="x", skill="qwen_image_v1",
                                source_image="1")
        self.assertEqual(out, "这儿没有图")
        self.assertEqual(wf, {})

    def test_other_channels_degrade_but_still_point_at_qwen(self):
        """没有骨架的档降级成文生图，但回执里仍要指出「只改一处」走 qwen——
        不然模型只会把它换成别的渠道，出图画风和构图一起跑。

        （样例 2026-10-10 从 `hd_3_clear` 换成 `nffa`：前者现在有锁构图骨架了。
        2026-10-11 拒收改降级，这里钉的「给出路」那半句不变。）
        """
        out, wf = self._run(prompt="x", skill="nffa", source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("qwen_image_v1", out)
        self.assertNotIn("不支持图生图", out)

    def test_text2img_on_qwen_is_untouched(self):
        """不传 source_image 时走原来的文生图骨架，一格图生图逻辑都不掺。"""
        out, wf = self._run(prompt="a corgi on a beach", skill="qwen_image_v1")
        self.assertIn("任务已提交", out)
        kinds = self._kinds(wf)
        self.assertIn("EmptySD3LatentImage", kinds)
        self.assertNotIn("LoadImage", kinds)
        self.assertNotIn("TextEncodeQwenImage21", kinds)


class NaiI2ITest(unittest.TestCase):
    """NAI 的垫图**已于 2026-12-05 关闭**（同一天用户选的「一起关」）。

    这里保留的仍是 NAI 云分支（`generate_image` 里在 ComfyUI 那套之前），
    钉的是：`source_image` 一律丢弃、不再取图、不再带 base64 快照；
    NAI 三层闸（agent 开关 / 仅 QQ / 群）照旧生效。
    """

    KEY = ("group", 999001)

    def _run(self, allowed=True, context=None,
             resolve_result=(b"RAW", "引用的那张图"),
             prepared=("QUJD-B64", 1216, 832), **kw):
        """跑 NAI 分支。覆写一律走参数，**不要在测试体里再叠 patch**——
        _run 的 addCleanup 晚于外层 with 恢复，会把外层 patch 的值泄漏给
        后面的用例（真实撞过：no_quote 泄漏进了 ResolveTest）。

        `prepared` 是 nai.prepare_image 的返回值（base64 + 出图宽高）——
        真实实现按**源图比例**算尺寸，测试里直接给一个固定值。
        """
        captured = {}
        fake_job = mock.Mock()

        def fake_enqueue(target, target_id, workflow, skill=None, nai_i2i=None,
                         prompt=None, intent=None):
            captured.update({"target": target, "target_id": target_id,
                             "workflow": workflow, "skill": skill,
                             "nai_i2i": nai_i2i, "intent": intent})
            return fake_job, None

        def fake_resolve(spec):
            if isinstance(resolve_result, Exception):
                raise resolve_result
            return resolve_result

        why = "" if allowed else "NAI 未在本 agent 启用（管理页全局开关未开）"
        for patcher in (
            mock.patch.object(gi, "_qq_gate", lambda: None),
            mock.patch.object(gi.image_jobs, "enqueue", fake_enqueue),
            mock.patch.object(gi.image_jobs, "ahead_of", lambda job: 0),
            mock.patch.object(gi, "is_cancelled", lambda: False),
            mock.patch.object(qq_api, "current_context",
                              lambda: self.KEY if context is None else context),
            mock.patch.object(agents, "nai_allowed",
                              lambda *a, **k: (allowed, why)),
            mock.patch.object(comfy_src, "resolve", fake_resolve),
            mock.patch.object(nai, "prepare_image", lambda raw: prepared),
            # 回执自 2026-10-04 起由工具**直接发**（_qq_receipt）——不挡住的
            # 话这条分支会真去连适配层发消息。
            mock.patch.object(gi.image_jobs, "_send_text", lambda *a: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        out = gi._generate_image(**kw)
        return out, captured

    def test_source_image_is_dropped_at_the_door(self):
        """2026-12-05 三度收紧：**NAI 不再垫图**，`source_image` 直接丢掉。

        以前这里钉的是「base64 快照进队 + 尺寸/强度一起快照」；用户在同一天选了
        「NAI 一起关」，所以现在钉的是相反的事：`nai_i2i` 恒为 None、取图那步
        根本不会被调用、回执里要告诉模型「要改图走 qwen 或极光」。
        """
        out, cap = self._run(prompt="make it night", skill="nai",
                             source_image="1")
        self.assertIn("任务已提交", out)
        self.assertIn("不再垫图", out)
        self.assertIn("krea2 极光", out)
        self.assertEqual(cap["skill"], "nai")
        self.assertEqual(cap["workflow"], "make it night")
        self.assertIsNone(cap["nai_i2i"])
        self.assertTrue(cap["intent"])

    def test_denoise_no_longer_means_anything(self):
        """没有 i2i 快照了，denoise 传什么都不会进 job。"""
        for value in (0.35, "随便", 5):
            with self.subTest(denoise=value):
                out, cap = self._run(prompt="x", skill="nai",
                                     source_image="1", denoise=value)
                self.assertIn("任务已提交", out)
                self.assertIsNone(cap["nai_i2i"])

    def test_text2img_still_has_no_snapshot(self):
        out, cap = self._run(prompt="a cat", skill="nai")
        self.assertIn("任务已提交", out)
        self.assertNotIn("垫的是", out)
        self.assertNotIn("不再垫图", out)
        self.assertIsNone(cap["nai_i2i"])

    def test_without_quote_no_longer_asks_for_one(self):
        """以前「没引用就报错让对方引用」；现在根本不垫，所以也不会去取图。"""
        out, cap = self._run(
            prompt="x", skill="nai", source_image="1",
            resolve_result=RuntimeError("没看到引用的图片，垫不了图。"))
        self.assertIn("任务已提交", out)
        self.assertIn("不再垫图", out)
        self.assertNotEqual(cap, {})
        self.assertEqual(cap["workflow"], "x")

    def test_gate_refusal_covers_i2i_too(self):
        """NAI 闸没过，i2i 和 t2i 拒法一致——不新增开关。"""
        out, cap = self._run(allowed=False, prompt="x", skill="nai",
                             source_image="1")
        self.assertIn("未在本 agent 启用", out)
        self.assertEqual(cap, {})

    def test_web_is_refused(self):
        out, cap = self._run(context=(None, None), prompt="x", skill="nai",
                             source_image="1")
        self.assertIn("仅支持 QQ", out)
        self.assertEqual(cap, {})

    # ---- 横版渠道 `nai_wide`（2026-10-03 加） ----

    def test_wide_channel_keeps_its_name_in_the_job(self):
        """`nai_wide` 必须原样进 job.skill——worker 靠它决定文生图的横竖。"""
        out, cap = self._run(prompt="a cat", skill="nai_wide")
        self.assertIn("任务已提交", out)
        self.assertEqual(cap["skill"], "nai_wide")
        self.assertEqual(cap["workflow"], "a cat")
        self.assertIsNone(cap["nai_i2i"])

    def test_wide_channel_shares_the_nai_gate(self):
        """横竖是同一套闸：没开通 NAI 的群，nai_wide 同样进不来。"""
        out, cap = self._run(allowed=False, prompt="x", skill="nai_wide")
        self.assertIn("未在本 agent 启用", out)
        self.assertEqual(cap, {})

    def test_i2i_size_follows_the_source_not_the_channel(self):
        """2026-12-05 起 NAI 不再垫图：给了源图也不会有快照、尺寸当然也不跟源图。"""
        out, cap = self._run(prompt="x", skill="nai_wide", source_image="1",
                             prepared=("QUJD-B64", 832, 1216))
        self.assertIn("任务已提交", out)
        self.assertIn("不再垫图", out)
        self.assertIsNone(cap["nai_i2i"])

    def test_wide_and_portrait_are_separate_intents(self):
        """同一个 prompt 走两个渠道不该被当成重复提交（指纹含 skill）。"""
        _, plain = self._run(prompt="1girl", skill="nai")
        _, wide = self._run(prompt="1girl", skill="nai_wide")
        self.assertNotEqual(plain["intent"], wide["intent"])


if __name__ == "__main__":
    unittest.main()
