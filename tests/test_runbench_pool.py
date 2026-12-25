# -*- coding: utf-8 -*-
"""QQ 跑图台首屏瘦身（2026-12-20）：卡池拆出 `/api/runbench/pool` + 小号封面。

锁四条：
1. 页面本身不再内联 `__CARD_B64`（原来 1.52MB 占整页 91%），并改为按需 fetch；
2. `/api/runbench/pool` 回的是 **gzip 字节**（`application/octet-stream`、不带
   `Content-Encoding`），因为 5175 反代会把带 Content-Encoding 的上游响应自动
   解压再转发，那样 1.1MB 会退化成 5MB 明文；前端自己解压；
3. 卡池文件缺失 404、过期/缺失 .gz 时自动重压；
4. `/api/runbench/cover/<name>?s=sm` 发 320px 小图，不带参数仍是 480px 原档。
"""
import gzip
import json
import os
import tempfile
import unittest

import app as app_pkg  # noqa: F401  （确保 app 包先加载）
from app.features.bench import api as runbench_api
from app.features.bench import web as rb


def _app():
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(rb.bp)
    a.config["TESTING"] = True
    return a


class PoolApiTest(unittest.TestCase):
    def setUp(self):
        self.client = _app().test_client()
        self.dir = tempfile.mkdtemp(prefix="rb_pool_")
        self.json_path = os.path.join(self.dir, "runbench_cardpool.json")
        self.gz_path = self.json_path + ".gz"
        self.pool = {"en2zh": {"a": "甲"}, "roles": [1, 2, 3], "poolCount": 3}
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(self.pool, f, ensure_ascii=False)
        self._orig = rb.state_path
        rb.state_path = lambda name: os.path.join(self.dir, name)

    def tearDown(self):
        rb.state_path = self._orig

    def test_pool_returns_gzip_bytes_without_content_encoding(self):
        resp = self.client.get("/api/runbench/pool")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "application/octet-stream")
        # 关键：不能带 Content-Encoding（否则 5175 反代会先解压，白传 5MB）
        self.assertNotIn("Content-Encoding", resp.headers)
        self.assertIn("max-age=3600", resp.headers.get("Cache-Control", ""))
        raw = resp.get_data()
        self.assertEqual(raw[:2], b"\x1f\x8b", "应当是 gzip 字节流")
        self.assertEqual(json.loads(gzip.decompress(raw).decode("utf-8")), self.pool)

    def test_pool_fast_path_hits_cache_then_rebuilds_stale(self):
        # 预热：第一次请求现压并在 .gz 落地
        self.assertEqual(self.client.get("/api/runbench/pool").status_code, 200)
        self.assertTrue(os.path.isfile(self.gz_path))
        # 源 JSON 更新（mtime 变新）→ 旧 .gz 过期，重压出新内容
        pool2 = dict(self.pool, poolCount=99)
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(pool2, f, ensure_ascii=False)
        os.utime(self.gz_path, (1, 1))
        resp = self.client.get("/api/runbench/pool")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(gzip.decompress(resp.get_data()).decode("utf-8")),
                         pool2)

    def test_pool_missing_returns_404_json(self):
        os.remove(self.json_path)
        resp = self.client.get("/api/runbench/pool")
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.get_json().get("ok"))


class SmallCoverRouteTest(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.client = _app().test_client()
        self.tmp = tempfile.mkdtemp(prefix="rb_cover_sm_")
        big = os.path.join(self.tmp, "big.png")
        Image.new("RGB", (800, 1200), (30, 90, 180)).save(big)
        runbench_api.save_cover("小图路由", big)

    def test_sm_query_returns_320_thumb(self):
        resp = self.client.get("/api/runbench/cover/小图路由?s=sm")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/jpeg")
        sm_bytes = len(resp.get_data())
        # 不带 s 仍是原 480px 档，且比小图大
        resp2 = self.client.get("/api/runbench/cover/小图路由")
        self.assertEqual(resp2.status_code, 200)
        self.assertGreater(len(resp2.get_data()), sm_bytes)
        self.assertIn("immutable", resp.headers.get("Cache-Control", ""))

    def test_sm_query_on_missing_cover_is_404(self):
        resp = self.client.get("/api/runbench/cover/根本没有?s=sm")
        self.assertEqual(resp.status_code, 404)


class PageSlimTest(unittest.TestCase):
    """runbench.html 静态断言：卡池已拆出、封面走小图。"""

    def test_html_no_inline_pool_and_fetches_pool_lazily(self):
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "web", "runbench.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertNotIn("__CARD_B64", html, "内联卡池必须删掉")
        self.assertLess(len(html.encode("utf-8")), 300 * 1024,
                        "页面本身应 < 300KB（改前 1.6MB）")
        self.assertIn("/api/runbench/pool", html)
        self.assertIn("DecompressionStream", html)
        self.assertIn("fflate", html, "老内核兜底用的 fflate 不能删")
        self.assertIn("?s=sm", html)
        # 卡池只应在 cLoadPool 里被 fetch，首屏脚本里不能再有 base64 解卡池
        self.assertNotIn("atob(", html)


if __name__ == "__main__":
    unittest.main()