# -*- coding: utf-8 -*-
"""`DELETE /api/chat/archive` 的两种用法（2026-11-30）。

· 带 `{"ids": [...]}` → 只删这几条（工作台卡上的「删除这条」）；
· 不带 body → 整档清空（原「清空聊天记录」那条路还在）。

顺带钉住一条口径：删记录**不碰磁盘上的图**——这条接口根本不知道 output 目录，
测试里也无法「顺手」把图删掉，所以这里只断言档位文件本身的变化。
"""
import json
import os
import shutil
import tempfile
import unittest

from flask import Flask

import app.features.chat.routes as R


class TestChatArchiveDelete(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chat_arc_")
        self._old_dir = R.DIR
        self._old_owner = R._owner
        R.DIR = self.tmp
        R._owner = lambda: "tester"
        app = Flask(__name__)
        app.register_blueprint(R.bp)
        self.client = app.test_client()
        self.file = os.path.join(self.tmp, "tester.json")
        self._write([
            {"k": "user", "id": "u1", "t": "第一句"},
            {"k": "img", "id": "i1", "userId": "u1", "file": "a.png"},
            {"k": "user", "id": "u2", "t": "第二句"},
            {"k": "img", "id": "i2", "userId": "u2", "file": "b.png"},
        ])

    def tearDown(self):
        R.DIR = self._old_dir
        R._owner = self._old_owner
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, msgs):
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump({"v": 1, "qq": "tester", "msgs": msgs}, f, ensure_ascii=False)

    def _read(self):
        with open(self.file, encoding="utf-8") as f:
            return json.load(f)["msgs"]

    def test_delete_only_given_ids(self):
        r = self.client.delete("/api/chat/archive", json={"ids": ["i1", "u1"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True, "n": 2})
        self.assertEqual([m["id"] for m in self._read()], ["u2", "i2"])

    def test_single_id_key_is_accepted(self):
        r = self.client.delete("/api/chat/archive", json={"id": "i2"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["n"], 1)
        self.assertEqual([m["id"] for m in self._read()], ["u1", "i1", "u2"])

    def test_ids_without_hit_keeps_archive(self):
        r = self.client.delete("/api/chat/archive", json={"ids": ["nope"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["n"], 0)
        self.assertEqual(len(self._read()), 4)

    def test_no_body_still_clears_whole_archive(self):
        r = self.client.delete("/api/chat/archive")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(os.path.isfile(self.file))


if __name__ == "__main__":
    unittest.main()
