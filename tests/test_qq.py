# -*- coding: utf-8 -*-
"""QQ 接入测试（app/qq_api.py + app/qq_bot.py + 多会话线）。

这条链路上最容易出错的不是网络，而是三处「翻译」：

1. Markdown → QQ 纯文本：QQ 不渲染 Markdown，漏降级就是满屏符号；
2. 长文 → 多条消息：单条有长度上限，不切就是被截断；
3. 事件 → 要不要回：判错就是机器人乱插话，或者被叫到却不理。

再加会话线隔离（每个人 / 每个群各一条历史，不能串）和「工具发过就别重复回发」。
真机（连 SnowLuma 收真实群消息）另做验证，这里只管逻辑。
"""

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import app.core.agents as agents
from app.features.image import comfy_status
from app.features.image import out as image_out
import app.features.qq.notify as notify
from app.features.qq import api as qq_api
import app.qq_bot as qq_bot
from app.features.qq import status as qq_status
from app.tools.normal import send_qq_message

# 模块级隔离：本文件里有几处用例会走到真实的「落盘」代码路径
# （_dispatch → recent.remember 记群聊背景、_deliver → 把自己说的话也记进去），
# 不把 AGENTS_DIR 挪走就会往 agents/qq/recent/ 里写测试夹具（群号 9 的张三），
# 每次跑测试都长几行——已经污染过真实数据目录一次，所以整份文件跑在临时目录里。
_tmp_root = None
_patch = None
_comfy_patch = None


def setUpModule():
    global _tmp_root, _patch, _comfy_patch
    _tmp_root = tempfile.TemporaryDirectory()
    root = os.path.join(_tmp_root.name, "agents")
    os.makedirs(os.path.join(root, "qq"), exist_ok=True)
    _patch = mock.patch.object(agents, "AGENTS_DIR", root)
    _patch.start()
    # comfy_status.snapshot 一律吃内存快照，任何路径都不走真网络
    # （状态栏已不再探测 ComfyUI，见 app/comfy_status 的模块注释）
    _comfy_patch = mock.patch.object(
        comfy_status, "snapshot",
        return_value={"online": True, "running": 0, "pending": 0, "ts": 0.0})
    _comfy_patch.start()


def tearDownModule():
    global _tmp_root, _patch, _comfy_patch
    if _patch is not None:
        _patch.stop()
        _patch = None
    if _comfy_patch is not None:
        _comfy_patch.stop()
        _comfy_patch = None
    if _tmp_root is not None:
        _tmp_root.cleanup()
        _tmp_root = None


class DataDirIsolationTest(unittest.TestCase):
    """守住上面那段 setUpModule：少了它，本文件会往真实 agents/ 里写夹具。"""

    def test_agents_dir_points_into_temp(self):
        real = os.path.realpath(agents.AGENTS_DIR)
        self.assertTrue(
            real.startswith(os.path.realpath(tempfile.gettempdir())),
            "测试期间的 AGENTS_DIR 必须是临时目录，实际是 %s" % real)


# ─── Markdown 降级 ──────────────────────────────────

class ToQqTextTest(unittest.TestCase):
    def test_strips_heading_and_bold(self):
        self.assertEqual(qq_api.to_qq_text("## 标题\n**重点**在这"),
                         "标题\n重点在这")

    def test_strips_code_fence_but_keeps_code(self):
        self.assertEqual(qq_api.to_qq_text("```python\nprint(1)\n```"),
                         "print(1)")

    def test_inline_code_loses_backticks(self):
        self.assertEqual(qq_api.to_qq_text("用 `search_kb` 查"), "用 search_kb 查")

    def test_link_becomes_text_plus_url(self):
        self.assertEqual(qq_api.to_qq_text("[点这里](https://a.com)"),
                         "点这里 https://a.com")

    def test_image_keeps_url_with_marker(self):
        self.assertEqual(qq_api.to_qq_text("![图](https://a.com/x.png)"),
                         "[图片] https://a.com/x.png")

    def test_bullet_and_hr(self):
        # 分隔线整行去掉；列表符号换成 ·，不要把内容吃掉
        self.assertEqual(qq_api.to_qq_text("- 甲\n- 乙\n\n---"), "· 甲\n· 乙")

    def test_quote_marker_removed(self):
        self.assertEqual(qq_api.to_qq_text("> 引用内容"), "引用内容")

    def test_snake_case_identifier_is_untouched(self):
        # 下划线强调的规则不能误伤代码里的蛇形命名
        self.assertEqual(qq_api.to_qq_text("my_var_name"), "my_var_name")

    def test_blank_input(self):
        self.assertEqual(qq_api.to_qq_text(""), "")
        self.assertEqual(qq_api.to_qq_text(None), "")


# ─── 长文切分 ───────────────────────────────────────

class SplitMessageTest(unittest.TestCase):
    def test_short_text_stays_one_message(self):
        self.assertEqual(qq_api.split_message("你好", 100), ["你好"])

    def test_empty_returns_nothing(self):
        self.assertEqual(qq_api.split_message(""), [])
        self.assertEqual(qq_api.split_message("   \n  "), [])

    def test_splits_on_paragraph_boundary(self):
        # 两个都装不下的段落要各自成条，而不是从中间劈开
        text = "A" * 60 + "\n\n" + "B" * 60
        self.assertEqual(qq_api.split_message(text, 100),
                         ["A" * 60, "B" * 60])

    def test_merges_short_paragraphs_to_fill_one_message(self):
        text = "a" * 30 + "\n\n" + "b" * 30 + "\n\n" + "c" * 30
        parts = qq_api.split_message(text, 70)
        self.assertEqual(parts, ["a" * 30 + "\n" + "b" * 30, "c" * 30])

    def test_overlong_single_line_is_hard_split(self):
        # 模型偶尔一整段不换行，这时只能硬切
        parts = qq_api.split_message("X" * 250, 100)
        self.assertEqual([len(p) for p in parts], [100, 100, 50])

    def test_every_chunk_fits_the_limit(self):
        text = "\n".join("第%d行" % i + "内容" * 20 for i in range(30))
        parts = qq_api.split_message(text, 80)
        self.assertTrue(parts)
        self.assertTrue(all(len(p) <= 80 for p in parts), "有超限的消息条")

    def test_no_content_lost(self):
        text = "第一段" * 20 + "\n\n" + "第二段" * 20
        joined = "".join(qq_api.split_message(text, 60))
        self.assertEqual(joined.replace("\n", ""), text.replace("\n", ""))


# ─── 图片消息段 ─────────────────────────────────────

class MergeBatchTest(unittest.TestCase):
    """排队攒下的多条消息合并成一条，并施加条数 / 字数上限。

    静默窗口只负责「等连发到齐」，它自己不限制攒多少——群里被刷屏时
    _pending 会一直涨，直接 join 出来的那一条会长到离谱，一次全灌进模型。
    """

    @staticmethod
    def _batch(*texts):
        return [{"text": t, "sender": ""} for t in texts]

    def test_joins_in_arrival_order(self):
        out = qq_bot._merge_batch(self._batch("第一句", "第二句"))
        self.assertEqual(out, "第一句\n第二句")

    def test_skips_empty_texts(self):
        out = qq_bot._merge_batch(self._batch("有", "", "有"))
        self.assertEqual(out, "有\n有")

    def test_image_only_message_is_signed(self):
        # 纯图消息没有文字，署名必须单独补一行——不署名模型会把图安到
        # 正好在说话的那个人头上（真事：被子教发的图被认成猫大侠发的）
        batch = [{"text": "猫大侠：今天真热", "sender": "猫大侠"},
                 {"text": "", "sender": "被子教", "images": ["http://x/1.jpg"]}]
        out = qq_bot._merge_batch(batch)
        self.assertEqual(out, "猫大侠：今天真热\n被子教：[图片]")

    def test_text_with_image_counts_pictures_inline(self):
        # 带字又带图的，句尾标注张数，模型才能把图片块对回发图的人
        batch = [{"text": "看这个", "sender": "阿强",
                  "images": ["http://x/1.jpg", "http://x/2.jpg"]}]
        self.assertEqual(qq_bot._merge_batch(batch),
                         "阿强：看这个（发了2张图）")

    def test_unsigned_tentative_item_gets_sender_prefix(self):
        # 主动接话入队的消息（tentative）没经过 dispatch 的加名，合并时补上；
        # 已经带名的（dispatch 加过的）不重复加
        batch = [{"text": "在吗", "sender": "张三"},
                 {"text": "张三：@机器人 你好", "sender": "张三"}]
        self.assertEqual(qq_bot._merge_batch(batch),
                         "张三：在吗\n张三：@机器人 你好")

    def test_senderless_line_inherits_previous_speaker(self):
        # 协议端偶尔不给名片/昵称，那一行就没有说话人。空行会被模型当成
        # 「不知道谁说的」进而安错人，所以跟着上一条已知的人走（同一人连发）。
        batch = [{"text": "服务器是什么", "sender": "大肥鱼"},
                 {"text": "还有别一口一个调教", "sender": ""}]
        self.assertEqual(
            qq_bot._merge_batch(batch),
            "大肥鱼：服务器是什么\n大肥鱼：还有别一口一个调教")

    def test_senderless_first_line_stays_unsigned(self):
        # 开头就没名字时没有可继承的人，宁可留白也不乱安一个
        self.assertEqual(
            qq_bot._merge_batch([{"text": "第一条", "sender": ""},
                                 {"text": "第二条", "sender": "张三"}]),
            "第一条\n张三：第二条")

    def test_senderless_line_not_inherited_without_prefix(self):
        # 私聊（prefix=False）不做继承——那里本来就没有「谁说的」这回事
        self.assertEqual(
            qq_bot._merge_batch([{"text": "在吗", "sender": "张三"},
                                 {"text": "还在吗", "sender": ""}],
                                prefix=False),
            "在吗\n还在吗")

    def test_private_chat_does_not_sign(self):
        # 私聊不需要署名（对面就一个人），保持旧行为
        batch = [{"text": "你好", "sender": "李四"}]
        self.assertEqual(qq_bot._merge_batch(batch, prefix=False), "你好")

    def test_empty_batch(self):
        self.assertEqual(qq_bot._merge_batch([]), "")

    def test_item_limit_keeps_newest(self):
        b = self._batch(*["m%d" % i for i in range(30)])
        out = qq_bot._merge_batch(b, max_items=3)
        self.assertEqual(out, "m27\nm28\nm29")

    def test_char_limit_keeps_newest(self):
        b = self._batch("a" * 100, "b" * 100, "c" * 100)
        out = qq_bot._merge_batch(b, max_items=0, max_chars=150)
        self.assertEqual(out, "c" * 100)          # 只装得下最近一条

    def test_char_limit_accumulates_multiple(self):
        b = self._batch("a" * 60, "b" * 60, "c" * 60)
        out = qq_bot._merge_batch(b, max_items=0, max_chars=150)
        self.assertEqual(out, "b" * 60 + "\n" + "c" * 60)

    def test_latest_message_kept_even_if_oversized(self):
        """最新那条永远保留——否则会把用户刚说的话整个吞掉，比超长更糟。"""
        b = self._batch("旧" * 10, "新" * 500)
        out = qq_bot._merge_batch(b, max_items=0, max_chars=100)
        self.assertEqual(out, "新" * 500)

    def test_zero_limits_mean_no_cap(self):
        b = self._batch(*["m%d" % i for i in range(30)])
        out = qq_bot._merge_batch(b, max_items=0, max_chars=0)
        self.assertEqual(len(out.split("\n")), 30)

    def test_only_quote_message_is_not_filtered_out(self):
        """只有引用、没有文字的消息不能被当成「空消息」丢掉。

        否则「引用一条 + 直接发送」会被静默过滤，用户等半天没反应。这里
        用「只留最近一条」反证：留下的必须是那条没有文字、只有引用的消息
        （它拼不出文字，所以结果为空串）。
        """
        batch = [
            {"text": "更早的一句", "sender": "", "images": [], "quotes": []},
            {"text": "", "sender": "", "images": [],
             "quotes": [{"kind": "reply", "id": "1"}]},
        ]
        self.assertEqual(qq_bot._merge_batch(batch, max_items=1), "")


class ImageSegmentTest(unittest.TestCase):
    def test_http_url_passes_through(self):
        url = "http://127.0.0.1:8188/view?filename=a.png"
        self.assertEqual(qq_api.image_segment(url)["data"]["file"], url)

    def test_local_path_becomes_file_uri(self):
        seg = qq_api.image_segment(r"D:\AI\agent_my_test\data\a.png")
        self.assertTrue(seg["data"]["file"].startswith("file:///"))
        self.assertNotIn("\\", seg["data"]["file"])
        self.assertIn("a.png", seg["data"]["file"])


# ─── 多会话线（agents.session_file）──────────────────

class SessionKeyTest(unittest.TestCase):
    def test_key_lands_under_sessions_dir(self):
        path = agents.session_file("qq", "group_123")
        self.assertTrue(path.endswith(os.path.join("sessions", "group_123.jsonl")),
                        path)

    def test_without_key_still_uses_main_session(self):
        self.assertTrue(agents.session_file("qq").endswith("session.jsonl"))

    def test_different_keys_get_different_files(self):
        a = agents.session_file("qq", "private_1")
        b = agents.session_file("qq", "private_2")
        self.assertNotEqual(a, b)

    def test_illegal_key_falls_back_to_main_session(self):
        # 会话存不下来比抛异常打断一轮对话更糟，所以是兜底而不是报错
        for bad in ("../evil", "a/b", "a\\b", "..", ".hidden", "x" * 100, "中文键"):
            path = agents.session_file("qq", bad)
            self.assertTrue(path.endswith("session.jsonl"), bad)

    def test_safe_session_key(self):
        self.assertEqual(agents.safe_session_key("private_12345"), "private_12345")
        self.assertEqual(agents.safe_session_key(" group_9 "), "group_9")
        self.assertIsNone(agents.safe_session_key(""))
        self.assertIsNone(agents.safe_session_key(None))
        self.assertIsNone(agents.safe_session_key("中文"))


# ─── 事件解析 ───────────────────────────────────────

class ParseSegmentsTest(unittest.TestCase):
    def test_array_format_detects_at_self(self):
        ev = {"self_id": 111, "message": [
            {"type": "at", "data": {"qq": "111"}},
            {"type": "text", "data": {"text": " 你好"}},
        ]}
        text, at_me, _imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "你好")
        self.assertTrue(at_me)

    def test_at_someone_else_is_not_at_me(self):
        ev = {"self_id": 111, "message": [
            {"type": "at", "data": {"qq": "222"}},
            {"type": "text", "data": {"text": "你好"}},
        ]}
        _text, at_me, _imgs = qq_bot._parse_segments(ev)
        self.assertFalse(at_me)

    def test_image_url_is_collected(self):
        """带 url 的图片段收集地址（不在这里下载，下载在 worker 线程里做）。"""
        ev = {"self_id": 1, "message": [
            {"type": "image", "data": {"file": "x.jpg",
                                       "url": "https://example.com/a.jpg"}},
            {"type": "text", "data": {"text": "看看这个"}},
        ]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "看看这个")
        self.assertEqual(imgs, ["https://example.com/a.jpg"])

    def test_multiple_images_all_collected(self):
        ev = {"self_id": 1, "message": [
            {"type": "image", "data": {"url": "u1"}},
            {"type": "text", "data": {"text": "两张"}},
            {"type": "image", "data": {"url": "u2"}},
        ]}
        _text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(imgs, ["u1", "u2"])

    def test_mface_with_url_is_collected_as_image(self):
        """商城表情包（mface）带 url 时按普通图收——表情库/识图都认它。"""
        ev = {"self_id": 1, "message": [
            {"type": "mface", "data": {"emoji_id": "1",
                                       "url": "https://example.com/m.gif"}},
        ]}
        _text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(imgs, ["https://example.com/m.gif"])

    def test_mface_without_url_becomes_placeholder(self):
        ev = {"self_id": 1, "message": [{"type": "mface", "data": {}}]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "[表情]")
        self.assertEqual(imgs, [])

    def test_image_without_url_falls_back_to_placeholder(self):
        """只有本地文件名（file）时拿不到图，退回占位文本，不能当成有图。"""
        ev = {"self_id": 1, "message": [
            {"type": "image", "data": {"file": "x.jpg"}},
            {"type": "face", "data": {"id": "1"}},
            {"type": "text", "data": {"text": "看看"}},
        ]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "[图片][表情]看看")
        self.assertEqual(imgs, [])

    def test_cq_string_image_url_is_collected(self):
        """CQ 码格式（raw_message）也要能认出图片地址。"""
        ev = {"self_id": "111",
              "raw_message": "[CQ:image,file=x.jpg,url=https://e.com/b.png] 看"}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "看")
        self.assertEqual(imgs, ["https://e.com/b.png"])

    def test_cq_string_format(self):
        ev = {"self_id": "111", "raw_message": "[CQ:at,qq=111] 在吗"}
        text, at_me, _imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "在吗")
        self.assertTrue(at_me)

    def test_cq_string_at_someone_else(self):
        ev = {"self_id": "111", "raw_message": "[CQ:at,qq=999] 在吗"}
        _text, at_me, _imgs = qq_bot._parse_segments(ev)
        self.assertFalse(at_me)


class FileSegmentTest(unittest.TestCase):
    """QQ 的「文件」通道发上来的图（2026-11-15 用户要求）。

    病根：`_parse_segments` 原先只认 text/at/image/mface/face，`file` 段整段
    被静默丢掉——群里 @ 了却「没有内容」，私聊连轮都不进，用户看到的就是
    「大大怪识别不了我发的图」。
    """

    def test_image_file_with_url_is_collected(self):
        ev = {"self_id": 1, "message_type": "group", "group_id": 9,
              "message": [
                  {"type": "file", "data": {"file": "参考图.PNG",
                                            "url": "https://e.com/f.png"}},
                  {"type": "text", "data": {"text": "照这个画"}},
              ]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "照这个画")
        self.assertEqual(imgs, ["https://e.com/f.png"])

    def test_image_file_without_url_becomes_fileid_ref(self):
        """只有 file_id 时记成伪地址，由 worker 线程换成真链接（这里不联网）。"""
        ev = {"self_id": 1, "message_type": "group", "group_id": 9,
              "message": [{"type": "file",
                           "data": {"file": "a.jpg", "file_id": "FID/1",
                                    "busid": "102"}}]}
        _text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(len(imgs), 1)
        self.assertTrue(imgs[0].startswith("fileid://group/9/102/"))
        self.assertTrue(imgs[0].endswith("FID%2F1"))

    def test_private_file_uses_user_id(self):
        ev = {"self_id": 1, "message_type": "private", "user_id": 77,
              "message": [{"type": "file",
                           "data": {"name": "b.webp", "file_id": "X"}}]}
        _text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(imgs, ["fileid://private/77/0/X"])

    def test_non_image_file_becomes_placeholder(self):
        """压缩包/文档不当图收——留一行文字，模型才知道对方发过东西。"""
        ev = {"self_id": 1, "message_type": "group", "group_id": 9,
              "message": [{"type": "file",
                           "data": {"file": "资料.zip", "file_id": "Z"}}]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "[文件：资料.zip]")
        self.assertEqual(imgs, [])

    def test_file_without_name_or_id_is_placeholder(self):
        ev = {"self_id": 1, "message": [{"type": "file", "data": {}}]}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "[文件：未命名]")
        self.assertEqual(imgs, [])

    def test_cq_string_image_file_is_collected(self):
        ev = {"self_id": "1", "message_type": "group", "group_id": "9",
              "raw_message": "[CQ:file,file=c.png,url=https://e.com/c.png] 看"}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "看")
        self.assertEqual(imgs, ["https://e.com/c.png"])

    def test_cq_string_non_image_file_is_placeholder(self):
        ev = {"self_id": "1", "raw_message": "[CQ:file,file=a.pdf] 在吗"}
        text, _at, imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "[文件：a.pdf] 在吗")
        self.assertEqual(imgs, [])

    def test_resolve_file_ref_calls_the_api(self):
        with mock.patch("app.features.qq.api.file_url",
                        return_value="https://e.com/real.png") as fu:
            got = qq_bot._resolve_file_ref("fileid://group/9/102/FID%2F1")
        self.assertEqual(got, "https://e.com/real.png")
        fu.assert_called_once_with("group", "9", "FID/1", busid="102")

    def test_resolve_file_ref_passes_through_plain_urls(self):
        self.assertEqual(qq_bot._resolve_file_ref("https://e.com/a.png"),
                         "https://e.com/a.png")

    def test_resolve_file_ref_keeps_ref_when_api_fails(self):
        """解析失败原样返回：fetch_image 会抛，_prepare_images 记一行跳过。"""
        with mock.patch("app.features.qq.api.file_url", return_value=""):
            got = qq_bot._resolve_file_ref("fileid://private/77/0/X")
        self.assertEqual(got, "fileid://private/77/0/X")

    def test_prepare_images_resolves_file_ref_first(self):
        """_prepare_images 是唯一能发 HTTP 的地方：伪地址必须先换成真链接。"""
        seen = []
        with mock.patch("app.features.qq.api.file_url",
                        return_value="https://e.com/real.jpg"), \
             mock.patch("app.integrations.vision.fetch_image",
                        side_effect=lambda u: (seen.append(u), b"RAW")[1]), \
             mock.patch("app.integrations.vision.to_data_url", return_value="data:x"):
            out, dropped = qq_bot.SessionRunner._prepare_images(
                ["fileid://group/9/7/F%2F1"])
        self.assertEqual(out, ["data:x"])
        self.assertEqual(dropped, 0)
        self.assertEqual(seen, ["https://e.com/real.jpg"])

    def test_file_url_prefers_group_api(self):
        """取文件链接按 get_group_file_url → get_file 兜底，只认 http/file。"""
        calls = []

        def fake_call(action, payload=None, timeout=20):
            calls.append(action)
            if action == "get_group_file_url":
                return {"url": "https://e.com/g.png"}
            return {"url": "should-not-be-used"}

        with mock.patch("app.features.qq.api._call", side_effect=fake_call):
            got = qq_api.file_url("group", "9", "F", busid="7")
        self.assertEqual(got, "https://e.com/g.png")
        self.assertEqual(calls, ["get_group_file_url"])

    def test_file_url_falls_back_and_rejects_base64(self):
        """get_file 可能把内容塞进 file 字段——那不是 URL，不能交给 fetch。"""
        def fake_call(action, payload=None, timeout=20):
            if action == "get_group_file_url":
                raise RuntimeError("不支持")
            return {"file": "AAABBBBCCCC"}       # base64，不是地址

        with mock.patch("app.features.qq.api._call", side_effect=fake_call):
            self.assertEqual(qq_api.file_url("group", "9", "F"), "")


# ─── 引用消息（reply / forward 段）───────────────────

class ExtractQuotesTest(unittest.TestCase):
    """引用段只带一个 id，被引用的正文不在这条消息里。

    以前这两类段走到 _parse_segments 就被静默丢掉：数组形式不匹配任何
    分支，CQ 码形式被正则替换成空串。于是「引用一句 + 问怎么回」在模型
    眼里就是光秃秃的一句问话，完全不知道在说哪句。
    """

    def test_array_reply(self):
        ev = {"message": [
            {"type": "reply", "data": {"id": "1532711165"}},
            {"type": "text", "data": {"text": "这句怎么回"}},
        ]}
        self.assertEqual(qq_bot._extract_quotes(ev),
                         [{"kind": "reply", "id": "1532711165"}])

    def test_array_forward_keeps_inline_nodes(self):
        nodes = [{"sender": {"nickname": "甲"}, "message": []}]
        ev = {"message": [{"type": "forward",
                           "data": {"id": "768", "content": nodes}}]}
        self.assertEqual(qq_bot._extract_quotes(ev),
                         [{"kind": "forward", "id": "768", "nodes": nodes}])

    def test_forward_without_content_keeps_id_for_lookup(self):
        """协议端不下发 content 时要留下 id，好在展开时回头查一次。"""
        ev = {"message": [{"type": "forward", "data": {"id": "768"}}]}
        self.assertEqual(qq_bot._extract_quotes(ev),
                         [{"kind": "forward", "id": "768", "nodes": None}])

    def test_cq_string_reply(self):
        ev = {"raw_message": "[CQ:reply,id=1532711165] 这句怎么回"}
        self.assertEqual(qq_bot._extract_quotes(ev),
                         [{"kind": "reply", "id": "1532711165"}])

    def test_cq_string_forward(self):
        ev = {"raw_message": "[CQ:forward,id=768] 看这个"}
        self.assertEqual(qq_bot._extract_quotes(ev),
                         [{"kind": "forward", "id": "768", "nodes": None}])

    def test_reply_without_id_is_ignored(self):
        ev = {"message": [{"type": "reply", "data": {}}]}
        self.assertEqual(qq_bot._extract_quotes(ev), [])

    def test_no_quote_returns_empty(self):
        ev = {"message": [{"type": "text", "data": {"text": "你好"}}]}
        self.assertEqual(qq_bot._extract_quotes(ev), [])

    def test_quote_segment_never_leaks_into_text(self):
        """引用段不该混进正文——正文要干干净净地参与触发词匹配。"""
        ev = {"message": [
            {"type": "reply", "data": {"id": "1"}},
            {"type": "text", "data": {"text": "帮我看看"}},
        ]}
        text, _at, _imgs = qq_bot._parse_segments(ev)
        self.assertEqual(text, "帮我看看")


class ResolveQuoteTest(unittest.TestCase):
    """把引用来源展开成「文本 + 图片地址」。

    拉取失败一律降级成一句说明：引用只是本轮的补充上下文，取不到不该让
    整轮对话失败（与取图失败的处理一致）。
    """

    @staticmethod
    def _msg(text, nickname="温知澄", images=()):
        segs = [] if not text else [{"type": "text", "data": {"text": text}}]
        segs += [{"type": "image", "data": {"url": u}} for u in images]
        return {"sender": {"nickname": nickname}, "message": segs}

    def test_reply_is_fetched_and_rendered(self):
        """get_msg 返回的结构与 WS 事件同构，所以直接复用同一套解析。"""
        msg = self._msg("我机器人弄不进来")
        with mock.patch.object(qq_api, "get_message", lambda mid, **kw: msg):
            block, images = qq_bot._resolve_quote(
                {"kind": "reply", "id": "1532711165"}, 3000)
        self.assertEqual(block, "[引用 温知澄 的消息] 我机器人弄不进来")
        self.assertEqual(images, [])

    def test_reply_images_are_returned_for_download(self):
        """引用里的图要一起带出来，否则「引用一张截图问怎么回」等于没解决。"""
        msg = self._msg("", images=["https://e.com/a.jpg"])
        with mock.patch.object(qq_api, "get_message", lambda mid, **kw: msg):
            block, images = qq_bot._resolve_quote(
                {"kind": "reply", "id": "1"}, 3000)
        self.assertEqual(images, ["https://e.com/a.jpg"])
        self.assertIn("（图片）", block)

    def test_reply_fetch_failure_degrades(self):
        def boom(mid, **kw):
            raise RuntimeError("消息不存在")

        with mock.patch.object(qq_api, "get_message", boom):
            block, images = qq_bot._resolve_quote(
                {"kind": "reply", "id": "999"}, 3000)
        self.assertEqual(block, "[引用的消息无法读取]")
        self.assertEqual(images, [])

    def test_group_card_name_wins_over_nickname(self):
        msg = {"sender": {"card": "群名片", "nickname": "真名"},
               "message": [{"type": "text", "data": {"text": "在吗"}}]}
        with mock.patch.object(qq_api, "get_message", lambda mid, **kw: msg):
            block, _ = qq_bot._resolve_quote({"kind": "reply", "id": "1"}, 3000)
        self.assertIn("群名片", block)
        self.assertNotIn("真名", block)

    def test_long_quote_is_truncated(self):
        """引用可能是一整条长回复，不封顶会把上下文预算吃光。"""
        msg = self._msg("长" * 500)
        with mock.patch.object(qq_api, "get_message", lambda mid, **kw: msg):
            block, _ = qq_bot._resolve_quote({"kind": "reply", "id": "1"}, 100)
        self.assertIn("过长已截断", block)
        self.assertLess(len(block), 200)

    def test_forward_uses_inline_nodes_without_api_call(self):
        """forward 段自带 content 时不该再跑一次 HTTP。"""
        nodes = [{"sender": {"nickname": "甲"},
                  "message": [{"type": "text", "data": {"text": "在吗"}}]},
                 {"sender": {"nickname": "乙"},
                  "message": [{"type": "text", "data": {"text": "在"}}]}]
        called = []
        with mock.patch.object(qq_api, "get_forward_msg",
                               lambda fid, **kw: called.append(fid) or {}):
            block, _ = qq_bot._resolve_quote(
                {"kind": "forward", "id": "768", "nodes": nodes}, 3000)
        self.assertEqual(called, [], "自带 content 时不该再请求一次")
        self.assertTrue(block.startswith("[转发的聊天记录]"))
        self.assertIn("甲：在吗", block)
        self.assertIn("乙：在", block)

    def test_forward_falls_back_to_api_without_inline_nodes(self):
        data = {"messages": [{"sender": {"nickname": "甲"},
                              "message": [{"type": "text",
                                           "data": {"text": "在吗"}}]}]}
        with mock.patch.object(qq_api, "get_forward_msg",
                               lambda fid, **kw: data):
            block, _ = qq_bot._resolve_quote(
                {"kind": "forward", "id": "768", "nodes": None}, 3000)
        self.assertIn("甲：在吗", block)

    def test_forward_fetch_failure_degrades(self):
        def boom(fid, **kw):
            raise RuntimeError("找不到相关的聊天记录")

        with mock.patch.object(qq_api, "get_forward_msg", boom):
            block, _ = qq_bot._resolve_quote(
                {"kind": "forward", "id": "1", "nodes": None}, 3000)
        self.assertEqual(block, "[转发的聊天记录无法读取]")

    def test_embedded_quote_is_not_expanded(self):
        """只展开一层：被引用的消息自己又带 reply 段时，不再往下追。

        否则「引用了引用」会一层层查下去，既慢又可能绕成环。
        """
        msg = {"sender": {"nickname": "甲"},
               "message": [{"type": "reply", "data": {"id": "2"}},
                           {"type": "text", "data": {"text": "在吗"}}]}
        calls = []
        with mock.patch.object(qq_api, "get_message",
                               lambda mid, **kw: calls.append(mid) or msg):
            block, _ = qq_bot._resolve_quote({"kind": "reply", "id": "1"}, 3000)
        self.assertEqual(calls, ["1"], "不该递归拉取里层的引用")
        self.assertEqual(block, "[引用 甲 的消息] 在吗")


# ─── 触发判定 ───────────────────────────────────────

class ShouldReplyTest(unittest.TestCase):
    def setUp(self):
        for name, value in (
            ("QQ_PRIVATE_ENABLE", True),
            ("QQ_GROUP_AT_ONLY", True),
            ("QQ_GROUP_KEYWORDS", []),
            ("QQ_WHITELIST_GROUPS", []),
            ("QQ_WHITELIST_USERS", []),
            ("QQ_BLACKLIST_USERS", []),
        ):
            p = mock.patch.object(qq_bot, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _override(self, name, value):
        p = mock.patch.object(qq_bot, name, value)
        p.start()          # addCleanup 是后进先出，后打的补丁先撤销
        self.addCleanup(p.stop)

    def _reply(self, target="group", target_id="9", text="你好",
               at_me=False, user_id="1"):
        return qq_bot._should_reply({"user_id": user_id}, target, target_id,
                                    text, at_me)

    def test_private_replies_by_default(self):
        ok, reason = self._reply(target="private", target_id="1")
        self.assertTrue(ok)
        self.assertIn("私聊", reason)

    def test_private_can_be_turned_off(self):
        self._override("QQ_PRIVATE_ENABLE", False)
        ok, _ = self._reply(target="private", target_id="1")
        self.assertFalse(ok)

    def test_private_without_text_is_skipped(self):
        # 只发了个表情或图片、没有文字时不去打扰模型
        ok, _ = self._reply(target="private", target_id="1", text="")
        self.assertFalse(ok)

    def test_group_requires_at_by_default(self):
        ok, _ = self._reply(text="随便聊聊")
        self.assertFalse(ok)
        ok, _ = self._reply(text="你好", at_me=True)
        self.assertTrue(ok)

    def test_group_full_mode_replies_without_at(self):
        self._override("QQ_GROUP_AT_ONLY", False)
        ok, _ = self._reply(text="随便聊聊")
        self.assertTrue(ok)

    def test_keyword_bypasses_at_requirement(self):
        self._override("QQ_GROUP_KEYWORDS", ["小助手"])
        ok, reason = self._reply(text="小助手在吗")
        self.assertTrue(ok)
        self.assertIn("关键词", reason)

    def test_play_command_is_slash_only(self):
        """`/玩法` 斜杠即命令，群里不用 @（与 /角色库 同口径）。"""
        ok, reason = self._reply(text="/玩法")
        self.assertTrue(ok)
        self.assertIn("玩法指令", reason)
        ok, reason = self._reply(text="大大怪 /玩法")
        self.assertTrue(ok)
        self.assertIn("玩法指令", reason)
        # 没斜杠的「玩法」不触发（避免闲聊误撞）
        ok, _ = self._reply(text="这个玩法不错")
        self.assertFalse(ok)

    def test_group_whitelist_blocks_other_groups(self):
        self._override("QQ_WHITELIST_GROUPS", ["9"])
        ok, _ = self._reply(target_id="8", text="你好", at_me=True)
        self.assertFalse(ok)
        ok, _ = self._reply(target_id="9", text="你好", at_me=True)
        self.assertTrue(ok)

    def test_user_whitelist_blocks_other_users(self):
        self._override("QQ_WHITELIST_USERS", ["1"])
        ok, _ = self._reply(target="private", target_id="2", user_id="2")
        self.assertFalse(ok)

    def test_blacklist_beats_whitelist(self):
        self._override("QQ_WHITELIST_USERS", ["1"])
        self._override("QQ_BLACKLIST_USERS", ["1"])
        ok, _ = self._reply(target="private", target_id="1", user_id="1")
        self.assertFalse(ok)


class AtOnlyGroupTest(unittest.TestCase):
    """「只认 @」的群：关键词那条路被掐掉，只有真 @ 才回。

    2026-10-04 用户要求：ai绘图交流群嫌它话多，必须点名才回。与
    interject_muted（关主动发言）正交——那条管「能不能主动开口」，这条管
    「叫它的时候要不要 @」，两个都开 = 只有 @ 才有反应。
    """

    def setUp(self):
        for name, value in (
            ("QQ_PRIVATE_ENABLE", True),
            ("QQ_GROUP_AT_ONLY", True),
            ("QQ_GROUP_KEYWORDS", ["小助手"]),
            ("QQ_WHITELIST_GROUPS", []),
            ("QQ_WHITELIST_USERS", []),
            ("QQ_BLACKLIST_USERS", []),
        ):
            p = mock.patch.object(qq_bot, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _only(self, groups):
        p = mock.patch.object(qq_bot, "_at_only_groups", lambda: set(groups))
        p.start()
        self.addCleanup(p.stop)

    def _reply(self, target_id="9", text="小助手在吗", at_me=False):
        return qq_bot._should_reply({"user_id": "1"}, "group", target_id,
                                    text, at_me)

    def test_keyword_works_without_the_gate(self):
        ok, reason = self._reply()
        self.assertTrue(ok)
        self.assertIn("关键词", reason)

    def test_keyword_ignored_in_an_at_only_group(self):
        self._only(["9"])
        ok, reason = self._reply()
        self.assertFalse(ok)
        self.assertIn("未 @", reason)

    def test_at_still_wakes_an_at_only_group(self):
        """加严只掐关键词，@ 这条主路一步都不能少。"""
        self._only(["9"])
        ok, reason = self._reply(at_me=True)
        self.assertTrue(ok)
        self.assertIn("被 @", reason)

    def test_other_groups_keep_the_keyword(self):
        self._only(["9"])
        ok, reason = self._reply(target_id="8")
        self.assertTrue(ok)
        self.assertIn("关键词", reason)

    def test_private_chats_are_not_affected(self):
        """私聊没有 @ 的概念，名单对它无效。"""
        self._only(["1"])
        ok, _ = qq_bot._should_reply({"user_id": "1"}, "private", "1",
                                     "小助手在吗", False)
        self.assertTrue(ok)

    def test_gate_reads_the_real_settings_file(self):
        """_at_only_groups 真的去读 settings.json，不是只测被 patch 的替身。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(agents, "AGENTS_DIR", tmp.name)
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)
        agents.save_settings("qq", {"at_only_groups": ["1041079621"]})
        self.assertEqual(qq_bot._at_only_groups(), {"1041079621"})
        ok, reason = self._reply(target_id="1041079621")
        self.assertFalse(ok, "名单是从配置文件读出来的，关键词也不该放行")
        self.assertIn("未 @", reason)


class QuoteTriggerTest(unittest.TestCase):
    """只引用、不写字的消息也算「有内容」。

    「引用一条 + @机器人 + 直接发送」是常见用法，以前 has_content 只看
    text 和图，这种消息会被整个丢掉，用户等半天没反应。
    """

    def setUp(self):
        for name, value in (
            ("QQ_GROUP_AT_ONLY", True),
            ("QQ_GROUP_KEYWORDS", []),
            ("QQ_WHITELIST_GROUPS", []),
            ("QQ_BLACKLIST_USERS", []),
        ):
            p = mock.patch.object(qq_bot, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _reply(self, text="", at_me=False, has_quote=False, has_image=False):
        return qq_bot._should_reply({"user_id": "1"}, "group", "9", text,
                                    at_me, has_image, has_quote)

    def test_quote_counts_as_content_when_at(self):
        ok, _ = self._reply(at_me=True, has_quote=True)
        self.assertTrue(ok)

    def test_empty_without_quote_is_still_skipped(self):
        ok, _ = self._reply(at_me=True)
        self.assertFalse(ok)

    def test_quote_does_not_bypass_the_at_requirement(self):
        """引用了消息但没 @ 也没命中关键词时，群里仍然不理。

        触发规则只在「这条算不算有内容」上放宽，没有变宽到「引用即唤醒」。
        """
        ok, reason = self._reply(has_quote=True)
        self.assertFalse(ok)
        self.assertIn("未 @", reason)


class RunTurnQuoteTest(unittest.TestCase):
    """展开出来的引用块拼在正文前面，让模型先看到「在说哪句」。"""

    def _run(self, batch, get_message):
        seen = {}
        self.seen = seen

        def fake_stream(text, history, agent_id=None, image=None, **kw):
            seen["text"] = text
            # 生图的图生图硬闸读的是线程本地里的**对方原话**，这里顺手取一份
            # 断言用（bind 在跑循环之前，见 qq_bot._run_turn）。
            seen["user_text"] = qq_api.current_turn_text()
            return iter(())

        runner = qq_bot.SessionRunner(None, "group_9", "group", "9")
        with mock.patch.object(qq_bot, "run_agent_stream", fake_stream), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None), \
             mock.patch.object(qq_bot.stickers, "collect", return_value=0), \
             mock.patch.object(qq_bot.stickers, "catalog", return_value=""), \
             mock.patch.object(qq_bot.direct_gen, "ENABLED", False), \
             mock.patch.object(qq_api, "get_message", get_message):
            runner._run_turn(batch)
        return seen.get("text")

    def test_quote_block_is_prepended_to_text(self):
        msg = {"sender": {"nickname": "温知澄"},
               "message": [{"type": "text",
                            "data": {"text": "我机器人弄不进来"}}]}
        text = self._run(
            [{"text": "233：这句怎么回", "sender": "233", "images": [],
              "quotes": [{"kind": "reply", "id": "1"}]}],
            lambda mid, **kw: msg)
        # 引用块要带「谁引用的」——只写被引的人，模型会看到一段没有主人的话
        self.assertEqual(
            text,
            "233：[引用 温知澄 的消息] 我机器人弄不进来\n\n233：这句怎么回")

    def test_failed_quote_still_lets_the_turn_run(self):
        def boom(mid, **kw):
            raise RuntimeError("消息不存在")

        text = self._run(
            [{"text": "这句怎么回", "sender": "", "images": [],
              "quotes": [{"kind": "reply", "id": "999"}]}],
            boom)
        self.assertEqual(text, "[引用的消息无法读取]\n\n这句怎么回")

    def test_bound_user_text_excludes_the_quote_block(self):
        """绑给工具层的「原话」必须是对方自己打的那句，不含引用块。

        图生图硬闸拿它判「这轮有没有明说要改图」（见
        `generate_image._i2i_gate`）。引用块里常常是上一次生图的整段提示词，
        里面出现「换成 / 去掉 / 重画」的概率很高——那是机器自己写的话，拼进去
        等于让闸门自己骗自己。
        """
        msg = {"sender": {"nickname": "天枢"},
               "message": [{"type": "text",
                            "data": {"text": "1girl, red coat, 把背景换成海边"}}]}
        text = self._run(
            [{"text": "她身上穿的什么颜色", "sender": "233", "images": [],
              "quotes": [{"kind": "reply", "id": "1"}]}],
            lambda mid, **kw: msg)
        self.assertIn("换成", text)                       # 模型看得见引用块
        # 合并窗口会给对方那句打上「谁说的」前缀，那是原话的一部分，留着无妨；
        # 关键是引用块里那句机器自己写的「换成」不能混进来。
        self.assertEqual(self.seen["user_text"], "233：她身上穿的什么颜色")
        self.assertNotIn("换成", self.seen["user_text"])


class StrictModeTest(unittest.TestCase):
    """QQ 适配层必须给 run_agent_stream 传 strict=True。

    2026-10-04 实测：本地 llama 一次 400/500 被 3600s 拉黑后，QQ 侧顺着
    兜底链整晚静默降级到 deepseek——管理界面明明指定了模型，测试全白测。
    QQ 的语义从此是「指定谁就只打谁」：strict 不查拉黑表、失败原地重试、
    绝不换家。没指定模型的 agent 走 candidates() 的兜底链，不受影响。
    """

    def test_qq_passes_strict_true(self):
        seen = {}

        def fake_stream(text, history, agent_id=None, image=None, **kw):
            seen.update(kw)
            return iter(())

        runner = qq_bot.SessionRunner(None, "group_9", "group", "9")
        with mock.patch.object(qq_bot, "run_agent_stream", fake_stream), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None), \
             mock.patch.object(qq_bot.stickers, "collect", return_value=0), \
             mock.patch.object(qq_bot.stickers, "catalog", return_value=""), \
             mock.patch.object(qq_bot.direct_gen, "ENABLED", False):
            runner._run_turn([{"text": "你好", "sender": "233", "images": []}])
        self.assertIs(seen.get("strict"), True)


class BorrowedTurnTest(unittest.TestCase):
    """借用别的 agent 时，生图机器人那三段前置逻辑必须全部让路。

    2026-10-19 用户报：群里明明借给了通用助手，回复还是生图机器人那套
    （日志里 `[direct] 模型判回话`，system 头却已经是 main 的）。根因是
    `direct_gen.decide` 在模型上场之前就把整轮吃了——它拿 QQ 的人设和渠道表
    回一句话，被借的 agent 一个工具都没跑过。confirm_gate 与扮演态同理。
    """

    def _turn(self, borrowed, batch=None, active_card=None,
              private_agent=False, decide_return="QUICK REPLY"):
        if private_agent:
            runner = qq_bot.SessionRunner(None, "private_42", "private", "42")
        else:
            runner = qq_bot.SessionRunner(None, "group_9", "group", "9")
        seen = {"called": False, "agent_id": None}

        def fake_stream(text, history, agent_id=None, **kw):
            seen["called"] = True
            seen["agent_id"] = agent_id
            return iter(())

        if private_agent:
            eff = lambda k: qq_bot.QQ_AGENT_MODE_ID
        else:
            eff = (lambda k: "main") if borrowed else (lambda k: qq_bot.QQ_AGENT_ID)
        batch = batch or [{"text": "看下你的 skills", "sender": "233",
                           "images": [], "quotes": []}]
        with mock.patch.object(qq_bot, "_effective_agent", eff), \
             mock.patch.object(qq_bot, "run_agent_stream", fake_stream), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "_sync_session_head",
                               lambda *a: False), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None), \
             mock.patch.object(qq_bot.stickers, "collect", return_value=0), \
             mock.patch.object(qq_bot.stickers, "catalog", return_value=""), \
             mock.patch.object(qq_bot.recent, "format_recent",
                               return_value=""), \
             mock.patch.object(qq_bot.image_jobs, "recent_line",
                               return_value=""), \
             mock.patch.object(qq_bot.direct_gen, "decide",
                               return_value=decide_return) as decide, \
             mock.patch.object(qq_bot.confirm_gate, "consume_if_confirmed",
                               return_value=None) as confirm, \
             mock.patch.object(qq_bot.persona, "active_card",
                               return_value=active_card) as card, \
             mock.patch.object(runner, "_run_persona_turn") as persona_turn, \
             mock.patch.object(runner, "_deliver"):
            runner._run_turn(batch)
        return seen, decide, confirm, card, persona_turn

    def test_borrowed_turn_goes_to_the_agent_loop(self):
        seen, decide, confirm, _card, _pt = self._turn(True)
        self.assertTrue(seen["called"], "借用线必须进 agent 循环")
        self.assertEqual(seen["agent_id"], "main")
        decide.assert_not_called()
        confirm.assert_not_called()

    def test_borrowed_turn_skips_persona(self):
        seen, _d, _c, card, persona_turn = self._turn(
            True, active_card={"name": "纱雾"})
        card.assert_not_called()
        persona_turn.assert_not_called()
        self.assertTrue(seen["called"])

    def test_default_turn_still_uses_direct_gen(self):
        seen, decide, _c, _card, _pt = self._turn(False)
        decide.assert_called_once()
        self.assertFalse(seen["called"], "默认线不该多跑一次 agent 循环")

    def test_private_agent_turn_skips_direct_gen_llm_and_goes_to_agent_loop(self):
        seen, decide, _c, _card, _pt = self._turn(
            False, private_agent=True, decide_return=None)
        decide.assert_called_once()
        self.assertTrue(decide.call_args.kwargs.get("skip_llm"))
        self.assertTrue(seen["called"], "私聊 Agent 模式必须进 agent 循环")
        self.assertEqual(seen["agent_id"], qq_bot.QQ_AGENT_MODE_ID)


class StickerCollectTest(unittest.TestCase):
    """群聊每轮开头要收藏图片（跟回不回无关）；私聊不收。"""

    def _run(self, target, target_id, batch):
        runner = qq_bot.SessionRunner(None, "%s_%s" % (target, target_id),
                                      target, target_id)
        with mock.patch.object(qq_bot, "run_agent_stream",
                               lambda *a, **k: iter(())), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None), \
             mock.patch.object(qq_bot.stickers, "collect",
                               return_value=0) as collect, \
             mock.patch.object(qq_bot.stickers, "catalog", return_value=""), \
             mock.patch.object(qq_bot.direct_gen, "ENABLED", False):
            runner._run_turn(batch)
        return collect

    def test_group_turn_collects_images_with_sender(self):
        collect = self._run("group", "9", [
            {"text": "看图", "sender": "被子教", "images": ["http://x/1.jpg"],
             "quotes": [], "tentative": True},
        ])
        collect.assert_called_once_with(
            qq_bot.QQ_AGENT_ID, [("http://x/1.jpg", "被子教")])

    def test_group_turn_without_images_still_calls_collect(self):
        collect = self._run("group", "9",
                            [{"text": "纯文字", "sender": "甲",
                              "images": [], "quotes": []}])
        collect.assert_called_once_with(qq_bot.QQ_AGENT_ID, [])

    def test_private_turn_does_not_collect(self):
        collect = self._run("private", "1",
                            [{"text": "你好", "sender": "李四",
                              "images": ["http://x/1.jpg"], "quotes": []}])
        collect.assert_not_called()


class DispatchQuoteTest(unittest.TestCase):
    """事件进来时要把引用来源一并交给会话执行器。

    这一环以前是断的：_parse_segments 不认识 reply / forward 段，引用被
    静默丢掉，模型只看到一句无头无尾的问话。
    """

    def setUp(self):
        for name, value in (
            ("QQ_GROUP_AT_ONLY", True),
            ("QQ_GROUP_KEYWORDS", []),
            ("QQ_WHITELIST_GROUPS", []),
            ("QQ_BLACKLIST_USERS", []),
        ):
            p = mock.patch.object(qq_bot, name, value)
            p.start()
            self.addCleanup(p.stop)
        # 主动接话是另一条链路，有自己的用例（tests/test_interject.py）。这里
        # 要固定的是触发规则本身，所以显式关掉它，不受 .env 当前配置影响。
        p = mock.patch.object(qq_bot.interject, "enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def _dispatch(self, segs, at=True):
        captured = {}

        class FakeRunner:
            def submit(self, text, sender, images, quotes=None,
                       tentative=False, user_id="", at_me=False,
                       reply_to="", sender_uin=None):
                captured.update(text=text, sender=sender,
                                images=images, quotes=quotes,
                                user_id=user_id, reply_to=reply_to,
                                sender_uin=sender_uin)

        msg = list(segs)
        if at:
            msg = [{"type": "at", "data": {"qq": "111"}}] + msg
        ev = {"post_type": "message", "message_type": "group",
              "self_id": 111, "user_id": 1, "group_id": "9",
              "sender": {"nickname": "张三"}, "message": msg}
        bot = qq_bot.QQBot()
        bot._runner_for = lambda key, t, tid: FakeRunner()
        bot._dispatch(json.dumps(ev))
        return captured

    def test_quote_is_passed_to_runner(self):
        got = self._dispatch([
            {"type": "reply", "data": {"id": "153"}},
            {"type": "text", "data": {"text": "这句怎么回"}},
        ])
        self.assertEqual(got["text"], "张三：这句怎么回")
        self.assertEqual(got["quotes"], [{"kind": "reply", "id": "153"}])

    def test_quote_only_message_reaches_runner_without_prefix(self):
        """引用一条 + 不写字也要能进来，且不该留下「张三：」这种空归属。"""
        got = self._dispatch([{"type": "reply", "data": {"id": "153"}}])
        self.assertEqual(got["text"], "")
        self.assertEqual(got["quotes"], [{"kind": "reply", "id": "153"}])

    def test_sender_uin_is_carried_to_runner(self):
        """点单人的号要一路带到 runner（2026-10-30）。

        出图要几分钟，发图那一刻早就不在「收消息」的上下文里了；@ 回他只能
        靠这里存下来的号，昵称随时会改。
        """
        got = self._dispatch([{"type": "text", "data": {"text": "画个猫"}}])
        self.assertEqual(got["sender_uin"], 1)

    def test_at_without_any_content_is_still_ignored(self):
        self.assertEqual(self._dispatch([]), {})

    def test_quote_alone_without_at_is_ignored_in_group(self):
        """触发规则没有因为引用而放宽：群里不 @ 就还是不理。"""
        got = self._dispatch([
            {"type": "reply", "data": {"id": "1"}},
            {"type": "text", "data": {"text": "看看"}},
        ], at=False)
        self.assertEqual(got, {})


# ─── 生图结果里的图片地址 ───────────────────────────

class ImagePathExtractTest(unittest.TestCase):
    def test_extracts_relative_image_urls(self):
        result = "生成成功！seed: 1\n图片地址:\n/api/image/a.png\n/api/image/b.png"
        self.assertEqual(qq_bot._IMAGE_PATH_RE.findall(result), ["a.png", "b.png"])

    def test_ignores_text_without_image(self):
        self.assertEqual(qq_bot._IMAGE_PATH_RE.findall("生成失败"), [])


# ─── 回发去重与图片投递 ─────────────────────────────

class DeliverTest(unittest.TestCase):
    """本轮调过 send_qq_message 就不再自动回发正文，否则同一句话发两遍。"""

    def _runner(self):
        return qq_bot.SessionRunner(None, "group_9", "group", "9")

    def test_tool_sent_skips_auto_reply(self):
        sent = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: (sent.append(text), 1)[1]):
            self._runner()._deliver(True, "工具已经发过了", [])
        self.assertEqual(sent, [])

    def test_no_tool_send_replies_normally(self):
        sent = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: (sent.append(text), 1)[1]):
            self._runner()._deliver(False, "正常回复", [])
        self.assertEqual(sent, ["正常回复"])

    def test_reply_is_plain_text_no_at_segment(self):
        # 回复是整条纯文本——不再垫 @ 消息段，模型自己在正文里称呼人
        # （"233，你说的我知道呀"）。@ 段会真提醒对方，跟别的自动回复
        # 机器人互相 @ 就是死循环。
        sent = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, msg, limit=None, reply_to=None: (sent.append(msg), 1)[1]):
            self._runner()._deliver(False, "正常回复", [])
        self.assertEqual(sent, ["正常回复"])
        self.assertNotIsInstance(sent[0], list)

    def test_long_reply_is_one_forward_card(self):
        card = []
        plain = "长" * 200
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: card.append(
                    (target, target_id, nodes))):
            with mock.patch.object(qq_api, "send_group") as send_group:
                self._runner()._deliver(False, plain, [])
        self.assertEqual(len(card), 1)
        self.assertEqual(card[0][0:2], ("group", "9"))
        self.assertEqual(len(card[0][2]), 1)
        self.assertEqual(card[0][2][0]["data"]["name"], qq_bot.QQ_BOT_NAME)
        content = card[0][2][0]["data"]["content"]
        self.assertEqual(content, [qq_api.text_segment(plain)])
        send_group.assert_not_called()

    def test_long_reply_markdown_is_converted_before_card(self):
        card = []
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: card.append(nodes)):
            self._runner()._deliver(False, "**标题**\n" + "内容" * 100, [])
        text = card[0][0]["data"]["content"][0]["data"]["text"]
        self.assertTrue(text.startswith("标题\n"))
        self.assertNotIn("**", text)

    def test_long_reply_card_failure_falls_back_to_plain_send(self):
        plain = "长" * 200
        sent = []
        with mock.patch.object(qq_api, "send_forward",
                               side_effect=RuntimeError("协议端不支持")), \
             mock.patch.object(
                 qq_api, "send_group",
                 lambda gid, msg, limit=None, reply_to=None: (
                     sent.append(msg), 1)[1]):
            self._runner()._deliver(False, plain, [])
        self.assertEqual(sent, [plain])

    def test_reply_below_card_threshold_stays_one_plain_message(self):
        sent = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, msg, limit=None, reply_to=None: (sent.append(msg), 1)[1]), \
             mock.patch.object(qq_api, "send_forward") as send_forward:
            self._runner()._deliver(False, "短" * 199, [])
        self.assertEqual(sent, ["短" * 199])
        send_forward.assert_not_called()

    def test_persona_reply_always_goes_out_as_card(self):
        """扮演轮再短也走聊天记录卡片（2026-11-05）——反复要图时不刷屏。"""
        card = []
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: card.append(nodes)):
            with mock.patch.object(qq_api, "send_group") as send_group:
                self._runner()._deliver(False, "嗯。", [], persona_key="group_9")
        self.assertEqual(len(card), 1)
        send_group.assert_not_called()

    def test_persona_card_id_goes_into_rollback_ledger(self):
        """卡片自己的 message_id 必须记账本，否则引用卡片发「回退」永远不认。"""
        runner = self._runner()
        runner._turn_ids = []
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: {"message_id": 777}):
            runner._deliver(False, "正文", [], persona_key="group_9")
        self.assertEqual(runner._turn_ids, ["777"])
        # 一轮结束时 `_run_persona_turn` 把账本移交给 last_turn_ids
        runner.last_turn_ids = runner._turn_ids
        self.assertTrue(runner.can_rollback(["777"]))

    def test_persona_card_carries_brief_as_second_node(self):
        """「此刻」窄条单独一个节点，不跟正文黏成一坨。"""
        card = []
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: card.append(nodes)), \
             mock.patch.object(qq_bot.persona, "status_brief",
                               lambda key: "📊 此刻"):
            self._runner()._deliver(False, "正文", [], persona_key="group_9",
                                    status_key="group_9")
        self.assertEqual(len(card[0]), 2)
        self.assertEqual(card[0][1]["data"]["content"][0]["data"]["text"],
                         "📊 此刻")

    def test_card_failure_keeps_brief_in_plain_fallback(self):
        """卡片发不出去时，正文和「此刻」一起走普通消息，状态不能丢。"""
        sent = []
        with mock.patch.object(qq_api, "send_forward",
                               side_effect=RuntimeError("协议端不支持")), \
             mock.patch.object(
                 qq_api, "send_group",
                 lambda gid, msg, limit=None, reply_to=None: (
                     sent.append(msg), 1)[1]), \
             mock.patch.object(qq_bot.persona, "status_brief",
                               lambda key: "📊 此刻"):
            self._runner()._deliver(False, "正文", [], persona_key="group_9",
                                    status_key="group_9")
        self.assertEqual(sent, ["正文\n\n📊 此刻"])

    def test_no_brief_when_status_key_empty(self):
        """攻略模式已经有 tail_line，status_key 空串时卡片只放正文一个节点。"""
        card = []
        with mock.patch.object(
                qq_api, "send_forward",
                lambda target, target_id, nodes: card.append(nodes)):
            self._runner()._deliver(False, "正文", [], persona_key="group_9")
        self.assertEqual(len(card[0]), 1)

    def test_empty_reply_is_not_sent(self):
        sent = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: (sent.append(text), 1)[1]):
            self._runner()._deliver(False, "   ", [])
        self.assertEqual(sent, [])

    def test_images_go_out_as_comfy_view_urls(self):
        """转 JPEG 失败时回落成 ComfyUI 原图 URL —— 不能因为转换把图卡住。"""
        seen = []
        with mock.patch.object(
                qq_api, "send_image",
                lambda target, tid, path, caption="": (seen.append((target, path)), 1)[1]), \
             mock.patch.object(image_out._session, "get",
                               mock.Mock(side_effect=OSError("comfy 不可达"))):
            self._runner()._deliver(True, "", ["a.png"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], "group")
        self.assertIn("/view?filename=a.png", seen[0][1])

    def test_images_are_sent_as_local_jpeg(self):
        """默认路径：发出去的是本地 JPEG，PNG 里的工作流元数据不跟着走。"""
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, "PNG")
        resp = mock.Mock(content=buf.getvalue())
        resp.raise_for_status = lambda: None

        seen = []
        with mock.patch.object(
                qq_api, "send_image",
                lambda target, tid, path, caption="": (seen.append(path), 1)[1]), \
             mock.patch.object(image_out._session, "get", return_value=resp):
            self._runner()._deliver(True, "", ["a.png"])
        self.assertEqual(len(seen), 1)
        self.assertNotIn("/view?", seen[0])
        self.assertTrue(seen[0].lower().endswith(".jpg"))
        os.remove(seen[0])

    def test_group_can_be_switched_to_png(self):
        """单群设成 png：发出去的是 ComfyUI 原图，字节原样、带着工作流。

        2026-10-18 用户拍板：工作流里没有密钥，对方存下来拖进 ComfyUI 能复现
        才是要的效果（改前这条断言的是「不带元数据」）。

        这里要**再套一层** AGENTS_DIR：本文件的模块级临时目录是所有用例共享的，
        而按字母序这条跑在 test_images_are_sent_as_local_jpeg（钉死 .jpg）之前，
        写到共享目录里就会把那条用例串成假失败。
        """
        import io
        from PIL import Image, PngImagePlugin

        from app.config import QQ_AGENT_ID

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(agents, "AGENTS_DIR",
                             os.path.join(tmp.name, "agents"))
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)
        agents.save_settings(QQ_AGENT_ID,
                             {"image_send_format_overrides": {"9": "png"}})

        buf = io.BytesIO()
        info = PngImagePlugin.PngInfo()
        info.add_text("prompt", '{"1": {"class_type": "VAELoader"}}')
        Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, "PNG", pnginfo=info)
        resp = mock.Mock(content=buf.getvalue())
        resp.raise_for_status = lambda: None

        seen = []
        with mock.patch.object(
                qq_api, "send_image",
                lambda target, tid, path, caption="": (seen.append(path), 1)[1]), \
             mock.patch.object(image_out._session, "get", return_value=resp):
            self._runner()._deliver(True, "", ["a.png"])
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].lower().endswith(".png"), seen[0])
        with Image.open(seen[0]) as im:
            self.assertIn("prompt", im.info)
        with open(seen[0], "rb") as f:
            self.assertEqual(f.read(), buf.getvalue())
        os.remove(seen[0])

    def test_private_runner_uses_private_send(self):
        sent = []
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        with mock.patch.object(
                qq_api, "send_private",
                lambda uid, text, limit=None, reply_to=None: (sent.append(uid), 1)[1]):
            runner._deliver(False, "回你", [])
        self.assertEqual(sent, ["1"])

    # ── 开口之后的连带动作：冷却重置 + 自己的话进群聊缓存 ──

    def _spoke_recorder(self):
        p = mock.patch.object(qq_bot.interject, "mark_spoke")
        marker = p.start()
        self.addCleanup(p.stop)
        return marker

    def _remember_recorder(self):
        p = mock.patch.object(qq_bot.recent, "remember")
        rec = p.start()
        self.addCleanup(p.stop)
        return rec

    def test_group_reply_marks_spoke_and_records_recent(self):
        # 冷却管的是这张嘴：被 @ 的正常回复也要重置接话冷却；自己的发言要进
        # 群聊缓存，否则背景里看不到自己刚说过什么，模型会复读
        self._spoke_recorder()
        rec = self._remember_recorder()
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: 1):
            self._runner()._deliver(False, "刚回的一句话", [])
        qq_bot.interject.mark_spoke.assert_called_once_with(
            qq_bot.QQ_AGENT_ID, "9")
        rec.assert_called_once_with(qq_bot.QQ_AGENT_ID, "9",
                                    qq_bot.QQ_BOT_NAME, "刚回的一句话")

    def test_private_reply_neither_marks_nor_records(self):
        self._spoke_recorder()
        rec = self._remember_recorder()
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        with mock.patch.object(
                qq_api, "send_private",
                lambda uid, text, limit=None, reply_to=None: 1):
            runner._deliver(False, "回你", [])
        qq_bot.interject.mark_spoke.assert_not_called()
        rec.assert_not_called()

    def test_failed_send_does_not_mark_or_record(self):
        self._spoke_recorder()
        rec = self._remember_recorder()

        def boom(gid, text, limit=None, reply_to=None):
            raise RuntimeError("发不出去")

        with mock.patch.object(qq_api, "send_group", boom):
            self._runner()._deliver(False, "发不出去的话", [])
        qq_bot.interject.mark_spoke.assert_not_called()
        rec.assert_not_called()

    def test_tool_sent_only_does_not_record_reply_text(self):
        # 工具自己发的话不经过这里，没有可记录的正文；空回复也一样
        self._spoke_recorder()
        rec = self._remember_recorder()
        with mock.patch.object(qq_api, "send_group",
                               lambda gid, text, limit=None, reply_to=None: 1):
            self._runner()._deliver(True, "工具已经发过了", [])
        qq_bot.interject.mark_spoke.assert_not_called()
        rec.assert_not_called()


class EmptyTurnFallbackTest(unittest.TestCase):
    """2026-11-15：整轮一个字都没说时必须补一句。

    用户原话「大大怪必须有回应的，不然我觉得出 bug 了怎么不回复」。
    触发源是主模型连续返回 200 空正文——`agent.py` 的 `[llm-empty]` 原地重试
    两次后 break，本轮没有任何正文，而 `_deliver` 见 reply 为空就什么都不发。
    """

    def test_silent_turn_gets_a_fallback(self):
        self.assertTrue(qq_bot._needs_empty_fallback("", False, "", [], False))

    def test_whitespace_only_counts_as_silent(self):
        self.assertTrue(
            qq_bot._needs_empty_fallback("  \n\t ", False, "", [], False))

    def test_real_reply_is_left_alone(self):
        self.assertFalse(
            qq_bot._needs_empty_fallback("画好了", False, "", [], False))

    def test_tool_speech_is_not_overwritten(self):
        self.assertFalse(qq_bot._needs_empty_fallback("", True, "", [], False))

    def test_receipt_speech_is_not_overwritten(self):
        self.assertFalse(
            qq_bot._needs_empty_fallback("", False, "图在跑了", [], False))

    def test_images_are_a_reply_by_themselves(self):
        self.assertFalse(
            qq_bot._needs_empty_fallback("", False, "", ["a.png"], False))

    def test_voluntary_turn_stays_silent(self):
        """主动接话轮没话说就是不说，别去刷存在感。"""
        self.assertFalse(qq_bot._needs_empty_fallback("", False, "", [], True))

    def test_fallback_text_is_short_and_not_empty(self):
        text = qq_bot._EMPTY_TURN_REPLY.strip()
        self.assertTrue(text)
        self.assertLessEqual(len(text), 20)


# ─── 主动发送工具 ───────────────────────────────────

class SendQqMessageToolTest(unittest.TestCase):
    def setUp(self):
        qq_api.clear_context()
        self.addCleanup(qq_api.clear_context)

    def test_uses_current_context_when_target_omitted(self):
        qq_api.bind_context("group_9", "group", "9")
        calls = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: (calls.append((gid, text)), ["m1"])[1]):
            out = send_qq_message._send_qq_message("你好")
        self.assertEqual(calls, [("9", "你好")])
        self.assertIn("已发送", out)

    def test_explicit_target_overrides_context(self):
        qq_api.bind_context("group_9", "group", "9")
        calls = []
        with mock.patch.object(
                qq_api, "send_private",
                lambda uid, text, limit=None, reply_to=None: (calls.append((uid, text)), ["m1"])[1]):
            send_qq_message._send_qq_message("悄悄话", target="private",
                                             target_id="123")
        self.assertEqual(calls, [(123, "悄悄话")])

    def test_half_specified_target_is_completed_from_context(self):
        # 只给 target_id 不给 target 时，用当前会话的类型补齐
        qq_api.bind_context("group_9", "group", "9")
        calls = []
        with mock.patch.object(
                qq_api, "send_group",
                lambda gid, text, limit=None, reply_to=None: (calls.append(gid), ["m1"])[1]):
            send_qq_message._send_qq_message("转发", target_id="77")
        self.assertEqual(calls, [77])

    def test_without_context_and_target_reports_error(self):
        # 网页端调用又不给目标：不该静默发到随便哪里
        out = send_qq_message._send_qq_message("你好")
        self.assertIn("没有指定发送目标", out)

    def test_non_numeric_target_id_is_reported(self):
        out = send_qq_message._send_qq_message("x", target="group",
                                               target_id="abc")
        self.assertIn("必须是数字", out)

    def test_bad_target_name_is_reported(self):
        out = send_qq_message._send_qq_message("x", target="channel",
                                               target_id="1")
        self.assertIn("group 或 private", out)

    def test_empty_message_is_reported(self):
        qq_api.bind_context("group_9", "group", "9")
        self.assertIn("不能为空", send_qq_message._send_qq_message("   "))

    def test_send_failure_is_reported_not_raised(self):
        # 工具里抛异常会被 execute_tool 包成"工具执行失败"，这里自己先说清楚
        qq_api.bind_context("group_9", "group", "9")

        def boom(gid, text, limit=None, reply_to=None):
            raise RuntimeError("连不上协议端")

        with mock.patch.object(qq_api, "send_group", boom):
            out = send_qq_message._send_qq_message("你好")
        self.assertIn("发送失败", out)
        self.assertIn("连不上协议端", out)


# ─── 线程本地上下文 ─────────────────────────────────

class ThreadLocalContextTest(unittest.TestCase):
    def setUp(self):
        qq_api.clear_context()
        self.addCleanup(qq_api.clear_context)

    def test_context_isolated_between_threads(self):
        # worker 线程是复用的，一个会话的上下文不能串到另一个会话
        import threading
        seen = {}

        def worker():
            seen["ctx"] = qq_api.current_context()

        qq_api.bind_context("group_9", "group", "9")
        t = threading.Thread(target=worker)
        t.start()
        t.join()
        self.assertEqual(seen["ctx"], (None, None))

    def test_clear_context_removes_binding(self):
        qq_api.bind_context("group_9", "group", "9")
        self.assertEqual(qq_api.current_context(), ("group", "9"))
        qq_api.clear_context()
        self.assertEqual(qq_api.current_context(), (None, None))

    def test_quoted_images_travel_with_the_binding(self):
        qq_api.bind_context("group_9", "group", "9",
                            quoted_images=["http://img/a.jpg"])
        self.assertEqual(qq_api.current_quoted_images(),
                         ["http://img/a.jpg"])

    def test_quoted_images_default_empty(self):
        qq_api.bind_context("group_9", "group", "9")
        self.assertEqual(qq_api.current_quoted_images(), [])

    def test_clear_context_drops_quoted_images_too(self):
        # 线程是复用的：上一轮引用的图不能带进下一轮
        qq_api.bind_context("group_9", "group", "9", quoted_images=["http://i"])
        qq_api.clear_context()
        self.assertEqual(qq_api.current_quoted_images(), [])

    def test_user_text_travels_with_the_binding(self):
        qq_api.bind_context("group_9", "group", "9", user_text="把她外套换成红色")
        self.assertEqual(qq_api.current_turn_text(), "把她外套换成红色")

    def test_user_text_is_none_when_there_is_no_turn(self):
        """None（不在 QQ 轮里）和 ""（在轮里但对方没打字）是两回事。

        生图的图生图硬闸靠这个区分决定「放行」还是「拦」，见
        `generate_image._i2i_gate`——把 None 当空串会让网页端的调用全被拦掉。
        """
        self.assertIsNone(qq_api.current_turn_text())
        qq_api.bind_context("group_9", "group", "9")
        self.assertIsNone(qq_api.current_turn_text())
        qq_api.bind_context("group_9", "group", "9", user_text="")
        self.assertEqual(qq_api.current_turn_text(), "")

    def test_clear_context_drops_user_text(self):
        qq_api.bind_context("group_9", "group", "9", user_text="改一下")
        qq_api.clear_context()
        self.assertIsNone(qq_api.current_turn_text())


# ─── 连接层：代理绕过 + 首次失败重试 ──────────────────

class ConnectRobustnessTest(unittest.TestCase):
    """这两条都是真机上炸出来的，不是假想问题。

    本机装了 Clash 这类工具时，代理会写进环境变量与注册表，于是连
    127.0.0.1 的回环请求也被送去代理，换回 502。更麻烦的是 websockets
    把 InvalidProxyStatus 当成不可重试的致命错误直接抛出（它只重试
    ConnectionRefusedError 这类），进程当场就没了 —— 真机日志里正是
    这条路径，而不是普通的连不上。

    所以两条都要治：HTTP 侧 trust_env=False，WS 侧显式 proxy=None。
    外层 while 重试是兜底，防的是同类「不可重试异常」再出现。
    """

    def test_http_session_bypasses_system_proxy(self):
        self.assertFalse(qq_api._session.trust_env,
                         "trust_env 必须为 False，否则会被系统代理接管")

    def test_ws_disables_proxy(self):
        self.assertTrue(qq_bot._WS_SUPPORTS_NO_PROXY,
                        "当前 websockets 版本应支持 proxy=None")

    def test_first_connect_failure_retries_instead_of_crashing(self):
        calls = []

        def fake_connect(url, **kw):
            calls.append(kw)
            raise OSError("connection refused")

        async def scenario():
            bot = qq_bot.QQBot()
            with mock.patch.object(qq_bot, "ws_connect", fake_connect), \
                 mock.patch.object(qq_api, "check_alive",
                                   side_effect=OSError("probe failed")), \
                 mock.patch.object(qq_bot, "_RECONNECT_MIN", 0.01), \
                 mock.patch.object(qq_bot, "_RECONNECT_MAX", 0.01), \
                 mock.patch.object(qq_status, "start"), \
                 mock.patch.object(notify, "start_watcher"):
                # ⚠️ 这两个后台线程必须挡掉：run() 会起「状态快照」和
                # 「掉线通知」两条常驻线程，它们不随 wait_for 超时结束，
                # 会一直活到测试进程退出。不挡的话：
                #   1. 状态线程每秒覆写**生产**的 state/qq_status.json，
                #      和正在跑的 qq_bot 抢同一个文件（Windows 报 WinError 5），
                #      后台页面显示的是测试造的假数据；
                #   2. 通知线程真去盯 SnowLuma 的 qrcode.png，可能给用户手机
                #      推一条假的「机器人掉线」。
                try:
                    await asyncio.wait_for(bot.run(), timeout=0.15)
                except asyncio.TimeoutError:
                    pass                # 预期：一直在重试，所以超时

        asyncio.run(scenario())
        self.assertGreaterEqual(len(calls), 3, "首次连不上时没有重试")
        self.assertIsNone(calls[0].get("proxy"), "未显式关闭代理")


# ─── 单实例保护 ─────────────────────────────────────

class SingleInstanceTest(unittest.TestCase):
    """两个适配层同时连着 SnowLuma 时，同一条 QQ 消息会被回两遍，必须拦住。"""

    def setUp(self):
        self._saved = qq_bot._SINGLETON_HANDLE
        qq_bot._SINGLETON_HANDLE = None

    def tearDown(self):
        self._release()
        qq_bot._SINGLETON_HANDLE = self._saved

    def _release(self):
        """关掉当前句柄 —— Windows 上文件被占用时临时目录删不掉。"""
        if qq_bot._SINGLETON_HANDLE is not None:
            qq_bot._SINGLETON_HANDLE.close()
            qq_bot._SINGLETON_HANDLE = None

    def test_second_acquire_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(qq_bot, "BASE_DIR", d):
                self.assertTrue(qq_bot._acquire_single_instance())
                self.assertFalse(qq_bot._acquire_single_instance())
            self._release()

    def test_lock_released_after_handle_closed(self):
        """进程退出后锁要能被下一个进程拿到，不能残留死锁。"""
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(qq_bot, "BASE_DIR", d):
                self.assertTrue(qq_bot._acquire_single_instance())
                self._release()
                self.assertTrue(qq_bot._acquire_single_instance())
            self._release()

    def test_missing_msvcrt_does_not_block(self):
        """非 Windows 平台不做检查，不能因此起不来。"""
        with mock.patch.object(qq_bot, "msvcrt", None):
            self.assertTrue(qq_bot._acquire_single_instance())

    def test_pid_file_records_self_and_parent(self):
        """`.qq_bot.pid` 是「重启QQ机器人.bat」唯一能用的认人依据，格式要钉住。

        **不能改成按窗口标题杀进程**：本机这些窗口是 Windows Terminal 托管的，
        一个 WindowsTerminal.exe 里挂着好几个标签页（实测 QQBOT-ADAPTER 和
        SNOWLUMA 是同一个进程，标题随当前标签页变），按标题杀会把协议端一起
        端掉 —— 那就得重新扫码。所以第一段写自己，第二段写父进程（`cmd /k`
        起的，结束它才能把那个标签页收掉）。
        """
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(qq_bot, "BASE_DIR", d):
                self.assertTrue(qq_bot._acquire_single_instance())
                self._release()
                with open(os.path.join(d, ".qq_bot.pid")) as f:
                    parts = f.read().split()
            self.assertEqual(parts, [str(os.getpid()), str(os.getppid())])

    def test_drop_pid_file_only_removes_own(self):
        """收尾只删自己写的那份：内容第一段不是自己就别动。

        老进程收尾慢于新进程启动时，文件里已经是新实例的 PID 了，删掉它会让
        重启脚本认不出正在跑的那个。
        """
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".qq_bot.pid")
            with mock.patch.object(qq_bot, "BASE_DIR", d):
                with open(path, "w") as f:
                    f.write("999999 1\n")
                qq_bot._drop_pid_file()
                self.assertTrue(os.path.exists(path), "别人的 PID 文件被删了")

                with open(path, "w") as f:
                    f.write("%d 1\n" % os.getpid())
                qq_bot._drop_pid_file()
                self.assertFalse(os.path.exists(path), "自己的 PID 文件没删掉")


class TurnReplyDedupTest(unittest.TestCase):
    """同一轮里重复的正文只发一次，多段之间换行。

    线上事故：一轮里模型先说了「泳装白丝可以…」，调完工具（发图）之后失了
    记性，把同一段原样又生成一遍，两段被空串拼进一条消息，群里看着就是复读。
    """

    _BATCH = [{"text": "你好", "sender": "233", "images": []}]

    def _run(self, events):
        sent = {}

        def fake_stream(text, history, agent_id=None, image=None, **kw):
            return iter(events)

        runner = qq_bot.SessionRunner(None, "group_9", "group", "9")
        # 第 4 个参数是「后台已直发的生图回执」（见 qq_bot._deliver）——
        # 这个类只关心正文怎么拼，不再手写签名，跟着走。
        runner._deliver = lambda sent_by_tool, reply, images, *a: sent.update(
            reply=reply)
        with mock.patch.object(qq_bot, "run_agent_stream", fake_stream), \
             mock.patch.object(qq_bot, "load_history", lambda *a, **k: []), \
             mock.patch.object(qq_bot, "_ensure_system_prompt",
                               lambda *a: None), \
             mock.patch.object(qq_bot, "save_history", lambda *a, **k: None), \
             mock.patch.object(qq_bot.stickers, "collect", return_value=0), \
             mock.patch.object(qq_bot.stickers, "catalog", return_value=""), \
             mock.patch.object(qq_bot.direct_gen, "ENABLED", False):
            runner._run_turn(list(self._BATCH))
        return sent.get("reply")

    @staticmethod
    def _said(*texts):
        return [{"type": "assistant", "content": t} for t in texts]

    def test_duplicate_reply_is_sent_once(self):
        reply = self._run(self._said("泳装白丝可以 行不", "图在路上了",
                                     "泳装白丝可以 行不", "白毛猫耳来了"))
        self.assertEqual(reply, "泳装白丝可以 行不\n图在路上了\n白毛猫耳来了")

    def test_whitespace_difference_still_counts_as_duplicate(self):
        reply = self._run(self._said("一样的话", " 一样的话 \n"))
        self.assertEqual(reply, "一样的话")

    def test_distinct_replies_are_all_kept(self):
        reply = self._run(self._said("第一句", "第二句", "第三句"))
        self.assertEqual(reply, "第一句\n第二句\n第三句")

    def test_parts_are_not_glued_together(self):
        # 空串拼接会得到「图在路上了白毛猫耳来了」——群里看着像说错话
        reply = self._run(self._said("图在路上了", "白毛猫耳来了"))
        self.assertNotIn("路上了白毛", reply)
        self.assertEqual(reply, "图在路上了\n白毛猫耳来了")

    def test_blank_part_is_dropped(self):
        reply = self._run(self._said("", "  \n ", "有话说"))
        self.assertEqual(reply, "有话说")

    def test_dedup_is_scoped_to_one_turn(self):
        # 跨轮不算复读：同一句话在两次独立回复里都要发出去
        self.assertEqual(self._run(self._said("同样一句")), "同样一句")
        self.assertEqual(self._run(self._said("同样一句")), "同样一句")

    def test_norm_reply_collapses_whitespace(self):
        self.assertEqual(qq_bot._norm_reply(" a\n b\t\tc "), "a b c")
        self.assertEqual(qq_bot._norm_reply(""), "")
        self.assertEqual(qq_bot._norm_reply(None), "")


# ─── _loop：单轮卡死护栏 ─────────────────────────────
# 2026-09-27 事故：某群 runner 卡 ~16 分钟，积压消息全部迟到，且卡点不在
# 任何已设超时的网络调用上。护栏 = wait_for 砍超时轮次 + 并发槽必须归还。

class LoopTurnTimeoutTest(unittest.TestCase):
    def test_hung_turn_cut_and_sem_released(self):
        runner = qq_bot.SessionRunner(mock.Mock(), "group_9", "group", "9")
        runner.bot.sem = asyncio.Semaphore(2)
        started = threading.Event()

        def hung_turn(batch):              # 模拟卡死的轮次
            started.set()
            time.sleep(0.5)                # 比 QQ_TURN_TIMEOUT 长；asyncio.run
                                           # 收尾要等这个线程退出，别设太长

        async def main():
            runner.submit("小小怪？", "233")
            await asyncio.wait_for(runner._loop(), timeout=10)

        with mock.patch.object(qq_bot, "QQ_TURN_TIMEOUT", 0.1), \
             mock.patch.object(qq_bot, "QQ_DEBOUNCE_SECONDS", 0.01), \
             mock.patch.object(runner, "_run_turn", hung_turn), \
             self.assertLogs("qq_bot", level="ERROR") as logs:
            asyncio.run(main())
        self.assertTrue(started.is_set())          # 轮次确实开跑过（不是没进）
        self.assertEqual(runner._pending, [])      # 批次被消费
        # 并发槽归还：卡死的轮次占的坑必须还回来，否则第二个会话跟着陪葬
        self.assertEqual(runner.bot.sem._value, 2)
        self.assertTrue(any("单轮超时" in m for m in logs.output))

    def test_healthy_turn_still_runs(self):
        runner = qq_bot.SessionRunner(mock.Mock(), "group_9", "group", "9")
        runner.bot.sem = asyncio.Semaphore(2)
        seen = []

        async def main():
            runner.submit("在吗", "张三")
            await asyncio.wait_for(runner._loop(), timeout=10)

        with mock.patch.object(qq_bot, "QQ_TURN_TIMEOUT", 5), \
             mock.patch.object(qq_bot, "QQ_DEBOUNCE_SECONDS", 0.01), \
             mock.patch.object(runner, "_run_turn",
                               lambda batch: seen.append(batch)):
            asyncio.run(main())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0]["text"], "在吗")


class PersonaTurnTest(unittest.TestCase):
    """扮演态一轮的接线：正文先发出去，图在后台线程里出、画好再发回。

    出图那条路本身（`persona.draw`、契约行解析、提示词拼装）在
    tests/test_persona.py 里测；这里只管三件事：正文发没发、要不要起线程、
    画好的图有没有交给 `_deliver`。
    """

    def _runner(self):
        # 2026-11-02：改成私聊。群聊现在**不出图**（图发到群里所有人可见、
        # 又没法指向具体某个人），这些配图用例必须在私聊前提下测。
        return qq_bot.SessionRunner(None, "private_9", "private", "9")

    def setUp(self):
        # `_run_persona_turn` 会把回退账本落盘：指到临时目录，别写真实 state/。
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._base = mock.patch.object(qq_bot, "BASE_DIR", self._tmp.name)
        self._base.start()
        self.addCleanup(self._base.stop)

    def _batch(self, text="在吗"):
        return [{"text": text, "sender": "张三", "reply_to": "m1",
                 "sender_uin": "10000"}]

    def test_reply_goes_out_and_no_auto_draw(self):
        """2026-11-03 起**不再自动配图**——用户主动说「出图」才出。

        原来这轮是「正文发出去 + 起线程画一张快图」，现在配图整条挪到了
        `_comic_from_persona`（走 moss 漫画出六格）。
        """
        runner = self._runner()
        turn = qq_bot.persona.Turn("你好呀", "1girl, sitting, smile",
                                   "害羞", 8, "坐在桌前 · 白T恤")
        with mock.patch.object(qq_bot.persona, "run_turn", return_value=turn), \
             mock.patch.object(runner, "_deliver") as dv, \
             mock.patch.object(qq_bot.threading, "Thread") as th:
            runner._run_persona_turn(self._batch())
        self.assertEqual(dv.call_args[0][1], "你好呀")           # 正文
        self.assertEqual(dv.call_args[1]["reply_to"], "m1")     # 引用触发那句
        th.assert_not_called()                                  # 不出图

    def test_shot_request_goes_to_single_cg(self):
        """「出图」→ 单张横屏 CG（2026-11-04 换线，原 moss 五格漫画）。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value={"name": "纱雾"}), \
             mock.patch.object(runner, "_comic_from_persona") as cc, \
             mock.patch.object(qq_bot.persona, "run_turn") as rt:
            runner._run_persona_turn(self._batch("出图"))
        cc.assert_called_once()
        rt.assert_not_called()          # 出图这一轮不跑对话

    def test_shot_request_forwards_quoted_text(self):
        """引用聊天记录说「出图」→ 那段记录跟着一起给 moss。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value={"name": "纱雾"}), \
             mock.patch.object(qq_bot, "_resolve_quote",
                               return_value=("[转发的聊天记录]\n他：在窗边", [])), \
             mock.patch.object(runner, "_comic_from_persona") as cc:
            batch = [{"text": "出图", "sender": "张三", "reply_to": "m1",
                      "sender_uin": "10000",
                      "quotes": [{"kind": "forward", "id": "f1"}]}]
            runner._run_persona_turn(batch)
        extra = cc.call_args[1]["extra"]
        self.assertIn("在窗边", extra)

    def test_shot_delivers_single_cg(self):
        """「出图」→ 后台线程 draw_shot，成图发回本会话。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.threading, "Thread") as th, \
             mock.patch.object(runner, "_deliver") as dv, \
             mock.patch.object(qq_bot.persona, "draw_shot",
                               return_value=("a.png", "")):
            runner._comic_from_persona({"name": "纱雾"}, "private_9")
            th.assert_called_once()
            # 后台体立刻执行（补丁还在场内）
            th.call_args[1]["target"](*th.call_args[1]["args"])
        dv.assert_called_once()
        self.assertEqual(dv.call_args[0][2], ["a.png"])

    def test_shot_submits_a_card_receipt(self):
        """出图提交成功先回一句回执（2026-11-05 用户要求）。

        出图要几十秒到一两分钟，不回执用户根本不知道这单排上没有。
        回执统一走 `image_jobs._send_text`（那边用聊天记录卡片发）。
        """
        runner = self._runner()
        sent = []

        def fake_draw(card, key, reply_to="", on_submit=None):
            on_submit(object())          # 真提交成功那一刻
            return "a.png", ""

        with mock.patch.object(qq_bot.threading, "Thread") as th, \
             mock.patch.object(runner, "_deliver"), \
             mock.patch.object(qq_bot.persona, "draw_shot",
                               side_effect=fake_draw), \
             mock.patch.object(qq_bot.image_jobs, "ahead_of", return_value=2), \
             mock.patch.object(qq_bot.image_jobs, "_send_text",
                               lambda t, tid, text: sent.append((t, tid, text))):
            runner._comic_from_persona({"name": "纱雾"}, "private_9")
            th.call_args[1]["target"](*th.call_args[1]["args"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][:2], ("private", "9"))
        self.assertIn("已提交", sent[0][2])
        self.assertIn("前面还有 2 张", sent[0][2])

    def test_shot_refusal_gets_a_note(self):
        """没画出来（没画面行 / 排队满）→ 把原因发回会话，不静默。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.threading, "Thread") as th, \
             mock.patch.object(runner, "_deliver") as dv, \
             mock.patch.object(qq_bot.persona, "draw_shot",
                               return_value=("", "这一轮没有可画的画面")):
            runner._comic_from_persona({"name": "纱雾"}, "private_9")
            th.call_args[1]["target"](*th.call_args[1]["args"])
        self.assertIn("没有可画的画面", dv.call_args[0][1])

    def test_plain_chat_does_not_trigger_comic(self):
        runner = self._runner()
        turn = qq_bot.persona.Turn("嗯。", "", "平静", 3, "")
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value={"name": "纱雾"}), \
             mock.patch.object(qq_bot.persona, "run_turn", return_value=turn), \
             mock.patch.object(runner, "_comic_from_persona") as cc, \
             mock.patch.object(runner, "_deliver"):
            runner._run_persona_turn(self._batch("出图了"))
        cc.assert_not_called()

    def test_low_intensity_skips_draw(self):
        """情绪不强也不再自动出图（本来就只是聊天）。"""
        runner = self._runner()
        turn = qq_bot.persona.Turn("嗯。", "1girl, sitting", "平静", 3, "坐在桌前")
        with mock.patch.object(qq_bot.persona, "run_turn", return_value=turn), \
             mock.patch.object(runner, "_deliver"), \
             mock.patch.object(qq_bot.threading, "Thread") as th:
            runner._run_persona_turn(self._batch())
        th.assert_not_called()

    def test_no_scene_line_means_no_draw(self):
        """模型没写「画面：」那一行 → 这一轮不出图（代码不兜底凑一张）。"""
        runner = self._runner()
        turn = qq_bot.persona.Turn("你好呀", "", "害羞", 8, "")
        with mock.patch.object(qq_bot.persona, "run_turn", return_value=turn), \
             mock.patch.object(runner, "_deliver") as dv, \
             mock.patch.object(qq_bot.threading, "Thread") as th:
            runner._run_persona_turn(self._batch())
        dv.assert_called_once()
        th.assert_not_called()

    def test_empty_reply_sends_nothing(self):
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "run_turn",
                               return_value=qq_bot.persona.Turn("", "")), \
             mock.patch.object(runner, "_deliver") as dv:
            runner._run_persona_turn(self._batch())
        dv.assert_not_called()

    def test_draw_delivers_the_image(self):
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value={"name": "纱雾"}), \
             mock.patch.object(qq_bot.persona, "draw",
                               return_value="a.png") as dr, \
             mock.patch.object(runner, "_deliver") as dv:
            runner._draw_persona("1girl")
        dr.assert_called_once()
        # 只发图、不带文字；被审核拦下时也不吭声（quiet_images）。
        # 2026-11-02 起多传一个 reply_to（图要引用玩家那条消息）。
        dv.assert_called_once_with(False, "", ["a.png"], "", quiet_images=True,
                                   reply_to="")

    def test_draw_failure_changes_nothing_in_the_chat(self):
        """画不出来就画不出来——聊天那边一个字都不该多。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value={"name": "纱雾"}), \
             mock.patch.object(qq_bot.persona, "draw", return_value=""), \
             mock.patch.object(runner, "_deliver") as dv:
            runner._draw_persona("1girl")
        dv.assert_not_called()

    def test_leaving_before_the_image_lands_drops_it(self):
        """出图要两三秒，这中间对方完全可能已经发了 `#出戏` → 这张不发了。"""
        runner = self._runner()
        with mock.patch.object(qq_bot.persona, "active_card",
                               return_value=None), \
             mock.patch.object(qq_bot.persona, "draw") as dr, \
             mock.patch.object(runner, "_deliver") as dv:
            runner._draw_persona("1girl")
        dr.assert_not_called()
        dv.assert_not_called()


class RollbackQQTest(unittest.TestCase):
    """回退（2026-11-04）：引用机器人上一条扮演回复发「回退」。

    闸门在引用匹配（can_rollback），词单发不算；撤回是尽力而为——
    消息太老 / 合并转发卡片撤不回时跳过，账本回滚不跟它绑。
    """

    def setUp(self):
        # 回退账本要落盘（state/qq_last_turn.json）：指到临时目录，
        # 别把测试里的 message_id 写进真实 state/（2026-11-05）。
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._base = mock.patch.object(qq_bot, "BASE_DIR", self._tmp.name)
        self._base.start()
        self.addCleanup(self._base.stop)

    def test_whole_word_only(self):
        self.assertTrue(qq_bot.persona.is_rollback_text("#回退"))
        self.assertFalse(qq_bot.persona.is_rollback_text("回退"))
        self.assertFalse(qq_bot.persona.is_rollback_text("我们回退一下"))

    def test_recall_word_is_also_rollback(self):
        """2026-11-05 用户要求：「撤回」和「回退」一样算回退命令。"""
        self.assertTrue(qq_bot.persona.is_rollback_text("/撤回"))
        self.assertTrue(qq_bot.persona.is_rollback_text("@大大怪 #撤回", addressed=True))
        self.assertFalse(qq_bot.persona.is_rollback_text("撤回"))
        self.assertFalse(qq_bot.persona.is_rollback_text("我们撤回一下"))

    def test_can_rollback_matches_quoted_id(self):
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        runner.last_turn_ids = ["101", "102"]
        self.assertTrue(runner.can_rollback(["102"]))
        self.assertTrue(runner.can_rollback(["999", "101"]))
        self.assertFalse(runner.can_rollback(["999"]))
        self.assertFalse(runner.can_rollback([]))
        self.assertFalse(runner.can_rollback([""]))    # 空引用不算

    def test_ledger_survives_a_restart(self):
        """2026-11-05 用户实测：重启进程后引用上一轮卡片发「回退」被拒。

        根因就是账本只在内存里——重启正好发生在改完代码要先做的那一步。
        现在落盘，重开进程照样认。
        """
        qq_bot._save_last_turn("private_1", ["11", "12"])
        fresh = qq_bot.SessionRunner(None, "private_1", "private", "1")
        self.assertEqual(fresh.last_turn_ids, ["11", "12"])
        self.assertTrue(fresh.can_rollback(["12"]))
        # 别的会话线不受影响
        other = qq_bot.SessionRunner(None, "private_2", "private", "2")
        self.assertEqual(other.last_turn_ids, [])

    def test_remember_ids_only_in_persona_turn(self):
        """message_id 账本只在扮演轮里记——其它路径（galgame 等）共享 runner，
        不能被误当成扮演回复。"""
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        runner._remember_ids(["55"])          # 轮外：不记
        self.assertEqual(runner.last_turn_ids, [])
        runner._turn_ids = []
        runner._remember_ids(["66", "", 77])  # 轮内：记，空串跳过
        self.assertEqual(runner._turn_ids, ["66", "77"])

    def test_remember_ids_ignores_count_fakes(self):
        """测试桩把 send_* 桩成返回条数 int——不能把 int 当列表迭代炸掉。"""
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        runner._turn_ids = []
        runner._remember_ids(1)
        self.assertEqual(runner._turn_ids, [])

    def test_recall_last_turn_records_and_clears(self):
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        runner.last_turn_ids = ["1", "2"]
        rec = []
        with mock.patch.object(qq_api, "delete_msg",
                               lambda mid: rec.append(mid)):
            n = runner.recall_last_turn()
        self.assertEqual(n, 2)
        self.assertEqual(rec, ["1", "2"])
        self.assertEqual(runner.last_turn_ids, [])   # 撤完清空，防重复回退
        self.assertEqual(qq_bot._load_last_turn("private_1"), [])   # 落盘也清掉

    def test_recall_is_best_effort(self):
        runner = qq_bot.SessionRunner(None, "private_1", "private", "1")
        runner.last_turn_ids = ["1", "2"]

        def boom(mid):
            if mid == "1":
                raise RuntimeError("消息太老，撤不回了")

        with mock.patch.object(qq_api, "delete_msg", boom):
            n = runner.recall_last_turn()
        self.assertEqual(n, 1)                # 失败的那条跳过，另一条照撤


if __name__ == "__main__":
    unittest.main()
