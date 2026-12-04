# -*- coding: utf-8 -*-
r"""「上一张图」改从聊天记录取（2026-12-04 用户拍板）。

现场：借用槽位里存的是 %TEMP%\wb_qq_img 下的裸盘路径，被当成图片地址喂给
requests，群回执成了 `图片下载失败：No connection adapters were found for
'C:\Users\…'`。用户原话：「不需要从我们本机里面拿这个图片，我们拿 QQ 那边
真实的那张图片就行了，从聊天记录那边拿」。

所以这里钉两件事：
1. `last_image_message` 翻历史只认 http(s) 直链（腾讯 CDN），本机路径一律不认；
2. `note_bot_image` 的槽位只剩元信息，不留 path / data_url。
"""

import unittest
from unittest import mock

from app.features.qq import api as qq_api
from app.features.qq import recent


def _msg(mid, uid, url, ts=0):
    return {"message_id": mid, "time": ts, "sender": {"user_id": uid},
            "message": [{"type": "image", "data": {"url": url}}]}


class LastImageMessageTest(unittest.TestCase):
    def test_group_history_takes_last_one_from_self(self):
        msgs = [_msg(1, 100, "https://cdn/1", 10),
                _msg(2, 200, "https://cdn/2", 20)]
        with mock.patch.object(qq_api, "_call",
                               return_value={"messages": msgs}), \
             mock.patch.object(qq_api, "self_uin", return_value="200"):
            got = qq_api.last_image_message("group", 1041079621)
            self.assertEqual(got, ("https://cdn/2", "2", 20))
            got_user = qq_api.last_image_message("group", 1041079621,
                                                 from_self=False)
            self.assertEqual(got_user, ("https://cdn/1", "1", 10))

    def test_private_uses_friend_history_and_falls_back(self):
        seen = []

        def fake(action, payload=None, timeout=None):
            seen.append(action)
            if action == "get_friend_msg_history":
                raise RuntimeError("unsupported")
            return {"messages": [_msg(7, 1, "https://cdn/3", 30)]}

        with mock.patch.object(qq_api, "_call", side_effect=fake), \
             mock.patch.object(qq_api, "self_uin", return_value="200"):
            got = qq_api.last_image_message("private", 3860141682,
                                            from_self=False)
        self.assertEqual(got, ("https://cdn/3", "7", 30))
        self.assertEqual(seen,
                         ["get_friend_msg_history", "get_private_msg_history"])

    def test_local_paths_are_never_returned(self):
        msgs = [{"message_id": 9, "sender": {"user_id": 200},
                 "message": [{"type": "image",
                              "data": {"url": r"C:\Users\gjl\AppData\Local"
                                              r"\Temp\wb_qq_img\x.png"}}]}]
        with mock.patch.object(qq_api, "_call",
                               return_value={"messages": msgs}), \
             mock.patch.object(qq_api, "self_uin", return_value="200"):
            self.assertEqual(qq_api.last_image_message("group", 1),
                             ("", "", 0))

    def test_empty_or_broken_history_is_blank_not_raise(self):
        with mock.patch.object(qq_api, "_call", return_value=None), \
             mock.patch.object(qq_api, "self_uin", return_value="200"):
            self.assertEqual(qq_api.last_image_message("group", 1), ("", "", 0))
        with mock.patch.object(qq_api, "_call",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(qq_api, "self_uin", return_value="200"):
            self.assertEqual(qq_api.last_image_message("group", 1), ("", "", 0))


class BotSlotTest(unittest.TestCase):
    def test_slot_keeps_metadata_only(self):
        recent.note_bot_image("group_1", prompt="1girl, solo",
                              skill="qwen_image_v1", seed=42, tag="HT-1")
        slot = recent.get_bot_image("group_1")
        self.assertNotIn("path", slot)
        self.assertNotIn("data_url", slot)
        self.assertEqual(slot["prompt"], "1girl, solo")
        self.assertEqual(slot["skill"], "qwen_image_v1")
        self.assertEqual(slot["seed"], 42)


if __name__ == "__main__":
    unittest.main()
