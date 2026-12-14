"""qq_api._call 对非对象响应的容错 + records_by_numbers 兜底。

背景（2026-09-26 凌晨 233 群实录）：send_sticker 已把图发出去，SnowLuma 返回的
响应体 json() 解析成了字符串，_call 里 data.get 崩掉、上层报「发送失败」——
模型于是以为图没发出去，下文接着编。修复：POST 完成后的非对象响应按成功处理。
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, ".")

from app.features.qq import stickers
from app.features.qq import api as qq_api  # noqa: E402


def _resp(json_value, raise_json_error=False):
    r = mock.Mock()
    r.status_code = 200
    r.text = "原始报文"
    if raise_json_error:
        r.json.side_effect = ValueError("no json")
    else:
        r.json.return_value = json_value
    return r


class CallResponseTest(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock()
        p = mock.patch.object(qq_api, "_session", self.session)
        p.start()
        self.addCleanup(p.stop)

    def test_string_response_treated_as_success(self):
        """非对象响应（实测偶发）：POST 已完成，按成功处理不抛错。"""
        self.session.post.return_value = _resp("奇怪的字符串")
        self.assertEqual(qq_api._call("send_group_msg", {}), {})

    def test_dict_response_returns_data(self):
        self.session.post.return_value = _resp(
            {"status": "ok", "retcode": 0, "data": {"message_id": 7}})
        self.assertEqual(qq_api._call("send_group_msg", {}), {"message_id": 7})

    def test_failed_status_still_raises(self):
        self.session.post.return_value = _resp(
            {"status": "failed", "retcode": 1200, "message": "bad"})
        with self.assertRaises(RuntimeError):
            qq_api._call("send_group_msg", {})

    def test_non_json_body_still_raises(self):
        self.session.post.return_value = _resp(None, raise_json_error=True)
        with self.assertRaises(RuntimeError):
            qq_api._call("send_group_msg", {})


class RecordsByNumbersTest(unittest.TestCase):
    def test_skips_non_dict_entries(self):
        tmp = tempfile.mkdtemp()
        real_file = os.path.join(tmp, "x.gif")
        with open(real_file, "wb") as f:
            f.write(b"x")
        p1 = mock.patch.object(stickers, "_dir", return_value=tmp)
        p2 = mock.patch.object(stickers, "_load_index",
                               return_value=["坏行", {"file": "x.gif"}])
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        picks = stickers.records_by_numbers("qq", "1,2")
        self.assertEqual([n for n, _ in picks], [2])


class SingleSegmentMessageTest(unittest.TestCase):
    """发「一条消息、里面一个图片段」时整条链路要能走通（含日志预览那层）。

    背景（2026-09-26 21:53 群实录）：send_sticker 传的是 `[seg]` 而不是
    `[[seg]]`，而 send_group 收到 list 是按「多条消息」解释的——于是那个 seg
    被当成"整条消息"，_send_log → _preview 去遍历它，拿到的是键名（字符串）
    → 'str' object has no attribute 'get'。图其实已经发出去了（_call 在前），
    工具却报「发送失败」，还中断了后面几张。

    与上面那次是同一个症状的第二个成因，所以两处都钉：调用方套对层数，
    _preview 自己也吞得下裸 dict（预览只是日志，不该有能力把发送弄挂）。
    """

    def setUp(self):
        self.session = mock.Mock()
        for name, value in (("_session", self.session),
                            ("_display_name", mock.Mock(return_value="测试群"))):
            p = mock.patch.object(qq_api, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_preview_tolerates_bare_segment(self):
        seg = {"type": "image", "data": {"file": "file:///x.gif"}}
        self.assertEqual(qq_api._preview(seg), "[图片]")

    def test_single_segment_message_sends_and_logs(self):
        self.session.post.return_value = _resp(
            {"status": "ok", "retcode": 0, "data": {}})
        seg = {"type": "image", "data": {"file": "file:///x.gif"}}
        qq_api.send_group(123, [[seg]])              # 从前这里会抛
        sent = self.session.post.call_args[1]["json"]["message"]
        self.assertEqual(sent, [seg])


class TempSessionFallbackTest(unittest.TestCase):
    """非好友私聊：被 QQ 拒了就用**群临时会话**重发。

    2026-09-30 实测（胡桃桃 3985441738 私聊小小怪）：机器人正常跑完一整轮，卡在
    最后一步投递——QQ 不允许给非好友发私聊。但对方是从 **233的粉丝群（1103174141）**
    发起的**临时会话**，带上那个群的 group_id 就发出去了。

    两条反直觉的事实（都是实测出来的，别想当然）：
    1. 临时会话**按群存在**——共同群有 7 个，只有 1103174141 通，其余都报
       `no such temp session`；
    2. **入站事件里不带 group_id**，所以「等对方发起后自动记」行不通，
       只能**挨个群试**（试错安全：没会话的群不会真把消息投出去）。
    """

    def setUp(self):
        qq_api._temp_group.clear()
        self.addCleanup(qq_api._temp_group.clear)
        qq_api._group_cache.update(ts=0.0, ids=[])
        self.addCleanup(qq_api._group_cache.update, ts=0.0, ids=[])
        self.session = mock.Mock()
        p = mock.patch.object(qq_api, "_session", self.session)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(qq_api, "_send_log")
        p.start()
        self.addCleanup(p.stop)
        # 机器人所在的群：探测就是在这几个群里挨个试
        p = mock.patch.object(qq_api, "get_group_list",
                              return_value=[{"group_id": "1041446471"},
                                            {"group_id": "1103174141"}])
        p.start()
        self.addCleanup(p.stop)
        # 2026-12-07：`send_image` 发出后会另起线程把 CDN 直链记进自发图账本。
        # 这几条测的是「兜底链路发了几条消息」，那个线程不是消息，按掉它，
        # 否则 payload 计数会多一条、还会在测试结束后乱跑。
        p = mock.patch.object(qq_api, "_remember_image_url_later")
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _ok():
        return _resp({"status": "ok", "retcode": 0, "data": {"message_id": 1}})

    @staticmethod
    def _not_friend():
        return _resp({"status": "failed", "retcode": 100, "data": None,
                      "wording": "send private message rejected: result=16 "
                                 "err=发送失败，请先添加对方为好友"})

    @staticmethod
    def _no_session():
        return _resp({"status": "failed", "retcode": 100, "data": None,
                      "wording": "cannot send to user 1 in group 2: "
                                 "no such temp session"})

    @staticmethod
    def _verify_identify_fail():
        """2026-10-01 03:44 实测的**第二种**「非好友」措辞。

        同一个非好友、同一秒：**文字**那条回老措辞（`请先添加对方为好友`），
        **图**那条回这个。老实现只认前者，于是图这条被判成真故障、兜底链路
        整个不启动，直接报「图没画出来」——可图已经画好了（Anima_00276_.png）。
        """
        return _resp({"status": "failed", "retcode": 100, "data": None,
                      "wording": "OIDB error 170019003 on 0x11c5_100: "
                                 "verify identify fail"})

    def _payloads(self):
        return [c.kwargs.get("json") for c in self.session.post.call_args_list]

    def test_plain_send_uses_no_group_id(self):
        self.session.post.return_value = self._ok()
        qq_api.send_private("3985441738", "你好")
        self.assertNotIn("group_id", self._payloads()[0])

    def test_uses_known_temp_session_directly(self):
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [self._not_friend(), self._ok()]
        self.assertEqual(len(qq_api.send_private("3985441738", "你好")), 1)
        sent = self._payloads()
        self.assertEqual(len(sent), 2)          # 没有多余的探测
        self.assertNotIn("group_id", sent[0])
        self.assertEqual(sent[1]["group_id"], 1103174141)
        self.assertEqual(sent[1]["user_id"], 3985441738)

    def test_probes_every_group_when_the_group_is_unknown(self):
        """入站事件不带 group_id，所以不知道是哪个群——只能挨个试。"""
        self.session.post.side_effect = [self._not_friend(),   # 普通私聊被拒
                                         self._no_session(),   # 群 1041446471 没会话
                                         self._ok()]           # 群 1103174141 通
        self.assertEqual(len(qq_api.send_private("3985441738", "你好")), 1)
        sent = self._payloads()
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[1]["group_id"], 1041446471)
        self.assertEqual(sent[2]["group_id"], 1103174141)

    def test_probe_remembers_the_winner_so_next_time_is_direct(self):
        self.session.post.side_effect = [self._not_friend(), self._no_session(),
                                         self._ok()]
        qq_api.send_private("3985441738", "第一条")
        self.assertEqual(qq_api.temp_group_of("3985441738"), "1103174141")
        # 第二次：一次普通私聊 + 一次带已知群的发送，不该再探测
        self.session.post.reset_mock()
        self.session.post.side_effect = [self._not_friend(), self._ok()]
        qq_api.send_private("3985441738", "第二条")
        sent = self._payloads()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1]["group_id"], 1103174141)

    def test_probe_gives_up_and_raises_when_no_group_has_a_session(self):
        """所有群都没有活跃临时会话时，老实报错——不能假装发成功。"""
        self.session.post.side_effect = [self._not_friend(),
                                         self._no_session(), self._no_session()]
        with self.assertRaises(RuntimeError) as ctx:
            qq_api.send_private("3985441738", "你好")
        self.assertTrue(qq_api.friend_required_error(ctx.exception))
        self.assertIsNone(qq_api.temp_group_of("3985441738"))

    def test_probe_does_not_swallow_real_errors(self):
        """探测途中撞上真故障（风控/超时）要照抛，不能被当成「这个群没会话」。"""
        self.session.post.side_effect = [self._not_friend(),
                                         self._resp_rate_limited()]
        with self.assertRaises(RuntimeError) as ctx:
            qq_api.send_private("3985441738", "你好")
        self.assertNotIn("no such temp session", str(ctx.exception))

    @staticmethod
    def _resp_rate_limited():
        return _resp({"status": "failed", "retcode": 100, "data": None,
                      "wording": "频率过快，请稍后再试"})

    def test_other_errors_are_not_masked_by_the_fallback(self):
        """别的失败照抛，不能都算成「对方不是好友」——那会掩盖真故障。"""
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.return_value = self._resp_rate_limited()
        with self.assertRaises(RuntimeError):
            qq_api.send_private("3985441738", "你好")
        self.assertEqual(len(self.session.post.call_args_list), 1)

    def test_only_the_failed_chunk_is_retried(self):
        """分段发送：已发出去的段不能重发（对方会收到两遍）。"""
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [self._ok(), self._not_friend(), self._ok()]
        self.assertEqual(len(qq_api.send_private("3985441738", ["第一段", "第二段"])), 2)
        sent = self._payloads()
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[1]["message"], "第二段")
        self.assertNotIn("group_id", sent[1])
        self.assertEqual(sent[2]["message"], "第二段")
        self.assertEqual(sent[2]["group_id"], 1103174141)

    def test_private_image_also_falls_back(self):
        """图这条尤其要兜：对方看到「在画了」然后什么都没有更难受。"""
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [self._not_friend(), self._ok()]
        qq_api.send_image("private", "3985441738", "D:/x.png")
        sent = self._payloads()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1]["group_id"], 1103174141)

    def test_image_with_the_new_wording_still_falls_back(self):
        """276 那次的完整复刻：图 + 新措辞，兜底链路必须照常启动。

        修好之前这里是 2 → 1（一次就抛，图白画了）。
        """
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [self._verify_identify_fail(), self._ok()]
        qq_api.send_image("private", "3985441738", "D:/x.png")
        sent = self._payloads()
        self.assertEqual(len(sent), 2)
        self.assertNotIn("group_id", sent[0])
        self.assertEqual(sent[1]["group_id"], 1103174141)

    def test_new_wording_probes_when_the_group_is_unknown(self):
        """新措辞也得能触发「逐群探测」（不知道是哪个群时）。"""
        self.session.post.side_effect = [self._verify_identify_fail(),
                                         self._no_session(),   # 1041446471
                                         self._ok()]           # 1103174141
        self.assertEqual(len(qq_api.send_private("3985441738", "你好")), 1)
        sent = self._payloads()
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[2]["group_id"], 1103174141)
        self.assertEqual(qq_api.temp_group_of("3985441738"), "1103174141")

    def test_group_image_still_uses_plain_group_send(self):
        self.session.post.return_value = self._ok()
        qq_api.send_image("group", "1103174141", "D:/x.png")
        sent = self._payloads()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["group_id"], 1103174141)
        self.assertEqual(len(self.session.post.call_args_list), 1)

    def test_note_temp_session_ignores_empty_values(self):
        qq_api.note_temp_session("", "1103174141")
        qq_api.note_temp_session("3985441738", "")
        self.assertIsNone(qq_api.temp_group_of("3985441738"))

    def test_stale_remembered_group_falls_back_to_probing(self):
        """记住的群**过期了**要忘掉它并重新探测，不能拿它一直撞。

        2026-10-01 实测：23:5x 还通的 1103174141，过一会儿就回
        `no such temp session` —— 临时会话有有效期。老实现拿记住的群发，
        失败就直接抛，**永远不重新探测**，于是「时灵时不灵」。
        """
        qq_api.note_temp_session("3985441738", "1103174141")   # 记着一个已过期的群
        self.session.post.side_effect = [self._not_friend(),   # 普通私聊被拒
                                         self._no_session(),   # 记住的群：过期了
                                         self._no_session(),   # 探测 1041446471
                                         self._ok()]           # 探测 1103174141：通了
        self.assertEqual(len(qq_api.send_private("3985441738", "你好")), 1)
        sent = self._payloads()
        self.assertEqual(len(sent), 4)
        self.assertEqual(sent[1]["group_id"], 1103174141)      # 先试记住的
        self.assertEqual(sent[3]["group_id"], 1103174141)      # 探测后再发
        self.assertEqual(qq_api.temp_group_of("3985441738"), "1103174141")

    def test_stale_group_is_forgotten_when_probing_also_fails(self):
        """过期群 + 探测全失败 → 缓存清掉，抛出的仍是「非好友」这个真因。"""
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [self._not_friend(),
                                         self._no_session(),   # 记住的群过期
                                         self._no_session(),   # 探测 1041446471
                                         self._no_session()]   # 探测 1103174141
        with self.assertRaises(RuntimeError) as ctx:
            qq_api.send_private("3985441738", "你好")
        self.assertTrue(qq_api.friend_required_error(ctx.exception))
        self.assertIsNone(qq_api.temp_group_of("3985441738"))

    def test_real_errors_on_remembered_group_are_not_treated_as_expiry(self):
        """用记住的群发时撞上**别的**错（风控/频率限制）→ 照抛，缓存也别误删。"""
        qq_api.note_temp_session("3985441738", "1103174141")
        self.session.post.side_effect = [
            self._not_friend(),
            _resp({"status": "failed", "retcode": 100, "data": None,
                   "wording": "发送太快，请稍后再试"})]
        with self.assertRaises(RuntimeError) as ctx:
            qq_api.send_private("3985441738", "你好")
        self.assertFalse(qq_api.friend_required_error(ctx.exception))
        self.assertEqual(qq_api.temp_group_of("3985441738"), "1103174141")
        self.assertEqual(len(self._payloads()), 2)             # 没有多余探测

    def test_forget_temp_session_is_safe_when_absent(self):
        qq_api.forget_temp_session("3985441738")               # 没有也不该炸
        self.assertIsNone(qq_api.temp_group_of("3985441738"))


class ImageSegmentBase64Test(unittest.TestCase):
    """本地图默认走 `base64://` 段（2026-12-14）。

    起因：`file://` 只是把本机路径交给协议端，它从不上传到 QQ，本机临时副本
    24h 一清就成永久死链——之后引用这张图 `get_image` 必 retcode 100。
    走 base64 段，协议端自己上传并把 QQ 的图片 id 记下来，引用才取得到。
    """

    def _png(self):
        # 1×1 透明 png，够真就行
        raw = bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d4944415478da63f8ffff3f0005fe02fea7d6a58b00"
            "00000049454e44ae426082")
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: os.path.exists(os.path.join(d, "a.png"))
                        and os.remove(os.path.join(d, "a.png")))
        p = os.path.join(d, "a.png")
        with open(p, "wb") as f:
            f.write(raw)
        return p, raw

    def test_local_file_becomes_base64_segment(self):
        p, raw = self._png()
        seg = qq_api.image_segment(p)
        self.assertEqual(seg["type"], "image")
        self.assertTrue(seg["data"]["file"].startswith("base64://"))
        import base64
        self.assertEqual(
            base64.b64decode(seg["data"]["file"][len("base64://"):]), raw)

    def test_opt_out_keeps_file_uri(self):
        """回退形态必须还在：base64 发不出去时要换回 file://。"""
        p, _ = self._png()
        seg = qq_api.image_segment(p, as_base64=False)
        self.assertTrue(seg["data"]["file"].startswith("file://"))

    def test_http_url_is_left_alone(self):
        seg = qq_api.image_segment("https://x.test/a.png")
        self.assertEqual(seg["data"]["file"], "https://x.test/a.png")

    def test_missing_file_falls_back_to_file_uri(self):
        """文件不在（或读不了）不能把发图这条路挂掉，退回 file:// 让协议端去报错。"""
        seg = qq_api.image_segment("a.png")
        self.assertTrue(seg["data"]["file"].startswith("file://"))

    def test_base64_rejected_by_server_retries_with_file_uri(self):
        """协议端不认 base64:// 时，要自动换 file:// 再发一次，图不能丢。"""
        p, _ = self._png()
        # 记下来的必须是**当时**的段：segs 是同一个列表对象，重试时会原地
        # 换掉最后一段，事后翻 payloads 看到的已经被改过。
        files = []

        def _call(action, payload, timeout=30):
            files.append(str(payload["message"][-1]["data"]["file"]))
            if files[-1].startswith("base64://"):
                raise RuntimeError("OneBot 调用失败 send_group_msg: bad base64")
            return {}

        with mock.patch.object(qq_api, "_call", side_effect=_call), \
                mock.patch.object(qq_api, "_send_log", lambda *a, **k: None):
            qq_api.send_image("group", "9", p, caption="图来了")
        self.assertEqual(len(files), 2)
        self.assertTrue(files[0].startswith("base64://"))
        self.assertTrue(files[1].startswith("file://"))


class ImageReplyAtTest(unittest.TestCase):
    """发图带引用 + @（2026-10-30）。

    群友点单、几分钟后图才出来，那时他早不盯着群了；把图挂回他那句话下面
    并 @ 一下，才叫「告诉他跑好了」。
    """

    def setUp(self):
        self.payloads = []
        p = mock.patch.object(
            qq_api, "_call",
            side_effect=lambda action, payload, timeout=30:
            self.payloads.append(payload) or {})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(qq_api, "_send_log", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)

    def _types(self, i=0):
        return [s["type"] for s in self.payloads[i]["message"]]

    def test_reply_comes_first_then_at_then_text_then_image(self):
        """引用必须是**第一段**（QQ 只认第一段的 reply），@ 排在图和字之前。"""
        qq_api.send_image("group", "9", "a.png", caption="图来了",
                          reply_to="153", at_user=42)
        self.assertEqual(self._types(), ["reply", "at", "text", "image"])
        segs = self.payloads[0]["message"]
        self.assertEqual(segs[0]["data"]["id"], "153")
        self.assertEqual(segs[1]["data"]["qq"], "42")

    def test_without_refs_the_message_shape_is_unchanged(self):
        """没引用没 @ 就是老样子，别平白多出空段。"""
        qq_api.send_image("group", "9", "a.png", caption="图来了")
        self.assertEqual(self._types(), ["text", "image"])

    def test_reply_failure_resends_without_reply(self):
        """点单消息被撤回时协议端会拒 → 剔掉引用重发，**图不能丢**。"""
        def _call(action, payload, timeout=30):
            self.payloads.append(payload)
            if any(s["type"] == "reply" for s in payload["message"]):
                raise RuntimeError("OneBot 调用失败 send_group_msg: reply not found")
            return {}
        with mock.patch.object(qq_api, "_call", side_effect=_call):
            qq_api.send_image("group", "9", "a.png", caption="图来了",
                              reply_to="153", at_user=42)
        self.assertEqual(len(self.payloads), 2)
        # 重发那次去掉的只有引用，@ 和人话、图都还在
        self.assertEqual([s["type"] for s in self.payloads[1]["message"]],
                         ["at", "text", "image"])

    def test_failure_without_reply_is_raised_as_before(self):
        with mock.patch.object(qq_api, "_call",
                               side_effect=RuntimeError("断了")):
            with self.assertRaises(RuntimeError):
                qq_api.send_image("group", "9", "a.png", caption="图来了")


class MessageIdContextTest(unittest.TestCase):
    """点单那条消息的 id / 说话人号要能存进线程上下文再读出来。"""

    def tearDown(self):
        qq_api.clear_context()

    def test_roundtrip(self):
        qq_api.bind_context("group_9", "group", "9", message_id="153",
                            sender_uin=42)
        self.assertEqual(qq_api.current_message_id(), "153")
        self.assertEqual(qq_api.current_sender_uin(), 42)

    def test_clear_wipes_them(self):
        qq_api.bind_context("group_9", "group", "9", message_id="153",
                            sender_uin=42)
        qq_api.clear_context()
        self.assertEqual(qq_api.current_message_id(), "")
        self.assertIsNone(qq_api.current_sender_uin())

    def test_unbound_reads_are_harmless(self):
        """网页端 / 单测直接调工具时没有绑定：空串和 None，不抛。"""
        qq_api.clear_context()
        self.assertEqual(qq_api.current_message_id(), "")
        self.assertIsNone(qq_api.current_sender_uin())


if __name__ == "__main__":
    unittest.main()
