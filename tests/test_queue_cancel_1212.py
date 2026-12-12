# -*- coding: utf-8 -*-
"""状态页「终止这一张」+ 排队存档不再漏删（2026-12-12）。

背景：moss 台每页入队后把 `job.tag` 改成「任务名#页号」（为了单页终止认得
它），收尾时 `_ledger_done` 却按改名后的 tag 去删存档，删的是个不存在的文件
——真档留在 `state/processing/web/` 里，下次重启被 `_restore_queued` 当成
没跑完的单再画一遍（群聊「情书撒了一地」被重跑 3 次就是这个）。

这里钉住四件事，缺一条这个坑就会回来：

1. 改名之后收尾，仍按**入队时的真名**删档（`Job.store_tag`）；
2. 排队中被取消的那张，名额/票/存档一并还清（它永远走不到 `_finish`）；
3. moss 页带 `web_job` 标记 → 队列层不落档，重启恢复无从重排；
4. 跨进程中断指令：5174 写文件、qq_bot 执行并删文件。

原则同 test_image_jobs：零网络、零显卡、零真实线程（worker 一律挡掉）。
"""

import os
import sys
import unittest
from unittest import mock

from app.features.image import jobs as image_jobs
from app.features.image import queue_store
from app.features.qq import status as qq_status


class _QueueCase(unittest.TestCase):
    """每个用例都从干净队列开始，且绝不拉起真 worker。"""

    def setUp(self):
        image_jobs._reset()
        queue_store.clear()
        for target, repl in (("_ensure_worker", lambda: None),
                             ("_queue_prompt", lambda wf: "pid"),
                             ("_wait_comfy_idle", lambda timeout=90: True),
                             ("_free_vram_gb", lambda: None)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        image_jobs._reset()
        queue_store.clear()


class StoreTagTest(_QueueCase):
    """改名后收尾仍删得掉档（就是「重跑 3 次」那条根）。"""

    def test_renamed_tag_still_drops_the_archive(self):
        job, why = image_jobs.enqueue(None, None, {"1": {}}, skill="anima_soft",
                                      out_dir="web/moss漫画/测试本")
        self.assertIsNotNone(job, why)
        store_name = job.store_tag
        self.assertTrue(store_name)
        self.assertEqual(len(queue_store.load_all()), 1, "入队应当落一份存档")

        # moss 台的真实动作：把 tag 改成「任务名#页号」
        job.tag = "测试本#2"
        image_jobs._finish(job)

        left = queue_store.load_all()
        self.assertEqual(left, [], "按改名后的 tag 删不到档 —— 会重启重跑")

    def test_store_tag_differs_from_renamed_tag(self):
        job, why = image_jobs.enqueue(None, None, {"1": {}}, skill="anima_soft")
        self.assertIsNotNone(job, why)
        before = job.store_tag
        job.tag = "别的名字#1"
        self.assertEqual(job.store_tag, before, "store_tag 不能被改名带走")


class CancelQueuedTest(_QueueCase):
    """排队中被取消：队列、名额、存档三样都要清。"""

    def test_cancel_queued_drops_queue_and_archive(self):
        job, why = image_jobs.enqueue("group", "1", {"1": {}}, skill="anima_soft")
        self.assertIsNotNone(job, why)
        self.assertEqual(len(queue_store.load_all()), 1)

        hit = image_jobs.cancel_tag(job.tag, "测试终止")
        self.assertTrue(hit)
        snap = image_jobs.snapshot()
        self.assertEqual(snap["queued"], [])
        self.assertEqual(queue_store.load_all(), [],
                         "取消掉的单留着存档 → 重启会被重画")
        self.assertTrue(job.done.is_set())

    def test_cancel_missing_tag_is_false(self):
        self.assertFalse(image_jobs.cancel_tag("不存在的号"))


class MossPageNoArchiveTest(_QueueCase):
    """moss 页带 web_job 标记 → 队列层不落档（重启不重排）。"""

    def test_web_job_marked_job_is_not_stored(self):
        job, why = image_jobs.enqueue(None, None, {"1": {}}, skill="moss-qunyou",
                                      out_dir="web/moss漫画/测试本",
                                      web_job="moss:测试本#1")
        self.assertIsNotNone(job, why)
        self.assertEqual(queue_store.load_all(), [],
                         "带 web_job 的单不该落队列层存档")
        self.assertEqual(image_jobs._restore_queued(), 0,
                         "带 web_job 的单不该被启动恢复重排")


class CrossProcessCancelTest(unittest.TestCase):
    """跨进程中断指令：写信箱 → 执行 → 删文件。"""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="qcmd_")
        p = mock.patch.object(qq_status, "cancel_cmd_dir", return_value=self.dir)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._clean)

    def _clean(self):
        try:
            for name in os.listdir(self.dir):
                os.remove(os.path.join(self.dir, name))
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_request_then_accept(self):
        self.assertTrue(qq_status.request_cancel("HT-1#2", "测试"))
        files = [n for n in os.listdir(self.dir) if n.endswith(".json")]
        self.assertEqual(len(files), 1)

        with mock.patch.object(image_jobs, "cancel_tag",
                               return_value=True) as ct:
            self.assertEqual(qq_status.accept_cancel_requests(), 1)
        ct.assert_called_once()
        self.assertEqual(ct.call_args[0][0], "HT-1#2")
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".json")],
                         [], "指令读完要删，免得每秒重放")

    def test_bad_tag_is_refused(self):
        self.assertFalse(qq_status.request_cancel("../../逃逸"))
        self.assertFalse(qq_status.request_cancel(""))


class WiringTest(unittest.TestCase):
    """接线级断言：接口、页面按钮都真的在。"""

    @staticmethod
    def _read(*parts):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, *parts), encoding="utf-8") as f:
            return f.read()

    def test_main_exposes_cancel_route(self):
        src = self._read("app", "main.py")
        self.assertIn('@app.route("/api/status/cancel"', src)
        self.assertIn("image_jobs.cancel_tag", src)
        self.assertIn("qq_status.request_cancel", src)

    def test_status_page_has_kill_button(self):
        html = self._read("web", "status.html")
        self.assertIn("killCell", html)
        self.assertIn("/api/status/cancel", html)
        self.assertIn("button.kill", html)

    def test_moss_page_passes_web_job(self):
        src = self._read("app", "features", "comic", "moss_api.py")
        self.assertIn("web_job=", src,
                      "moss 页必须带 web_job，否则队列层存档会被重启重排")

    def test_bot_loop_drains_cancel_cmds(self):
        src = self._read("app", "features", "qq", "status.py")
        self.assertIn("accept_cancel_requests()", src)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    unittest.main()
