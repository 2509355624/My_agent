"""生图队列 + generate_image 的排队/异步分流测试。

原则：零网络、零显卡、零真实线程等待。ComfyUI 的 HTTP、QQ 发送端、worker
线程全 mock，只测判定逻辑（谁排队、谁被拒、超时怎么收场、失败怎么回话）。
"""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import requests

import app.core.agents as agents
from app.features.image import comfy_src
from app.features.image import jobs as image_jobs
from app.features.image import log as image_log
from app.features.image import nai
from app.features.qq import api as qq_api
from app.core import skills
from app.features.image import out as image_out
from app.core.cancel import Cancelled
from app.config import QQ_AGENT_ID
from app.tools.normal import generate_image


class _FakeTime:
    """替掉 image_jobs 眼里的 time。

    只换模块属性，不动 stdlib 的 time——后者会影响整个进程（含 mock 自己）。
    clock 默认是**定值**（防抖 / 冷却判定用）；要跑 _restart_comfy 的轮询循环
    时传一个会走的时钟进去，否则 `while time.time() - start < timeout` 永远成立。
    """

    def __init__(self, clock=None):
        self._clock = clock or (lambda: 1000.0)
        self.slept = []

    def time(self):
        return self._clock()

    def sleep(self, seconds):
        self.slept.append(seconds)


def _no_net_requests():
    """一个**永不出网**的 requests 替身。

    requests 这一层挡住，比逐条去挡调用点可靠：_abort / _report_and_free 里的
    /interrupt、/queue、/free 打的是**真机**——机器人正在出图时跑测试，会把
    那张真的掐掉、把模型卸掉。而挡函数又会连行为一起挡掉（ProcessTest 正是靠
    真跑 _abort 来断言 /interrupt 的载荷），所以挡在 requests 这一层最合适。

    /system_stats 和 /queue 给形状正确的空壳：_report_and_free 要拿它记一行
    显存/内存，_wait_comfy_idle 要判 queue_running 清空。给空 dict 的话前者
    只是少记一行日志，后者会一直判「没退场」——所以形状必须对。
    """
    def _resp(payload):
        resp = mock.Mock()
        resp.status_code = 200
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=payload)
        return resp

    def _get(url, *a, **k):
        url = str(url)
        if url.endswith("/system_stats"):
            return _resp({"devices": [{}], "system": {}})
        if url.endswith("/queue"):
            return _resp({"queue_running": [], "queue_pending": []})
        return _resp({})

    return mock.Mock(get=_get, post=lambda *a, **k: _resp({}))


# 会真碰 ComfyUI 的入口——测试里必须**全部**挡掉。
#
# 这份清单只留一份，是因为各写各的已经漏过两次：先漏 _wait_comfy_idle
# （ComfyUI 离线时干等 90 秒），2026-10-03 又漏 _restart_comfy——B' 把它接进
# 超时路径之后，GenerateImageSplitTest 里一个用例就把**用户的 ComfyUI 真重启
# 了**（comfyui_8188.log 里凭空多出一个 startup，跑测从 14 秒涨到 60 秒）。
_COMFY_IO_BLOCKERS = (
    ("_ensure_worker", lambda: None),
    ("_queue_prompt", lambda wf: "pid"),
    ("comfy_alive", lambda timeout=3: True),
    ("_comfy_up", lambda timeout=3: True),
    ("_wait_comfy_idle", lambda timeout=90: True),
    ("_restart_comfy", lambda *a, **k: True),
    ("_free_vram_gb", lambda: None),
)


def _block_comfy_io(case, send_image=None, send_text=None):
    """把 requests 和 _COMFY_IO_BLOCKERS 全部挡掉，并登记到 case 的 cleanup。

    send_image / send_text 由调用方传：各用例的替身不一样（有的要记账），
    而且这两个本来就该被替掉——发图/发文本会真去碰 QQ 接口。
    """
    pairs = [("requests", _no_net_requests())] + list(_COMFY_IO_BLOCKERS)
    if send_image is not None:
        pairs.append(("_send_image", send_image))
    if send_text is not None:
        pairs.append(("_send_text", send_text))
    for target, repl in pairs:
        p = mock.patch.object(image_jobs, target, repl)
        p.start()
        case.addCleanup(p.stop)


class _Base(unittest.TestCase):
    """统一把 worker 线程挡在门外：任务入队后由测试自己 _drain() 驱动。

    真起线程的话，断言就得跟后台线程抢时序；_ensure_worker 一成空操作，队列
    就变成测试手里的确定性对象。
    """

    def setUp(self):
        image_jobs._reset()
        # 全局累计重启的阈值也钉死为 0（.env 里配了 2）——和上面 _reset 一样
        # 是防 .env 漂进断言；要测它自己去 GlobalTotalReleaseTest 打开。
        p = mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_TOTAL", 0)
        p.start()
        self.addCleanup(p.stop)
        # 在途上限按时段变（10-12 / 22-24 每人 1 张）。老用例是按固定的 5 张
        # 写的，跑测时间不该改变它们的预期；高峰行为由 PeakInflightTest 单测。
        p = mock.patch.object(image_jobs, "inflight_limit",
                              return_value=(image_jobs.MAX_INFLIGHT, "", ""))
        p.start()
        self.addCleanup(p.stop)
        self.sent_images = []
        self.sent_texts = []
        # 编号是贴在图上的 caption，单独记一份：sent_images 保持 (target, tid,
        # path) 三元组，别为了加一列去动那一堆 [:2] / [2] 的老断言。
        self.sent_captions = []
        # seed 也单独记一份：它决定 caption 上那行字有没有最后一段。
        self.sent_seeds = []
        # 引用 / @ 也单独记一份：(reply_to, at_user)，空引用时是 ("", None)。
        self.sent_refs = []

        # `prompt=`（2026-10-06）：只在这些图**被审核拦下**时才用得上——进人工
        # 二审队列要带着它，管理员点过审补发后账本才补得上（编号 → 提示词）。
        # 替身接住它就行，老断言看的是前六项。
        # `anima_draw`（2026-12-07 补）：`out._send_image` 早前加了这个人设配图
        # 开关，桩没跟上 → 每次发送都抛 TypeError，本文件 30 多个用例一起红。
        # 桩只记老三样，参数照单全收即可。
        def _fake_image(target, tid, url, tag="", skill="", seed=None,
                        prompt="", notify=True, reply_to="", at_user=None,
                        anima_draw=None):
            self.sent_images.append((target, tid, url))
            self.sent_captions.append(tag)
            self.sent_seeds.append(seed)
            # 引用 / @（2026-10-30）：发图那一步按 job 上快照的值走，单独记一份
            # （(reply_to, at_user) 二元组），老断言不用改。
            self.sent_refs.append((reply_to, at_user))

        def _fake_text(target, tid, text):
            self.sent_texts.append((target, tid, text))

        _block_comfy_io(self, send_image=_fake_image, send_text=_fake_text)

    def _enqueue(self, ctx=("group", "9"), wf=None, skill=None, seed=None):
        return image_jobs.enqueue(ctx[0], ctx[1], wf or {"1": {}}, skill,
                                  seed=seed)


class PollTest(_Base):
    """轮询与取图：网络异常一律当「还没好」。"""

    def _patch_get(self, payload=None, error=None):
        """只替换 image_jobs 眼里那个 requests 模块，不动全局 requests。"""
        def _get(url, timeout=None):
            if error:
                raise error
            return mock.Mock(json=lambda: payload,
                             raise_for_status=lambda: None)
        p = mock.patch.object(image_jobs, "requests", mock.Mock(get=_get))
        p.start()
        self.addCleanup(p.stop)

    def test_returns_entry_when_prompt_finished(self):
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        self._patch_get(payload={"pid": entry})
        self.assertEqual(image_jobs.poll_once("pid"), entry)

    def test_returns_none_before_finished(self):
        self._patch_get(payload={})
        self.assertIsNone(image_jobs.poll_once("pid"))

    def test_network_error_is_treated_as_not_ready(self):
        self._patch_get(error=OSError("boom"))
        self.assertIsNone(image_jobs.poll_once("pid"))

    def test_output_images_flattens_nodes(self):
        entry = {"outputs": {"1": {"images": [{"filename": "a.png"}]},
                             "2": {"images": [{"filename": "b.png"}]}}}
        self.assertEqual(image_jobs.output_images(entry), ["a.png", "b.png"])

    def test_output_images_empty_when_no_image(self):
        self.assertEqual(image_jobs.output_images({"outputs": {}}), [])

    def test_output_images_keeps_the_subfolder(self):
        """2026-10-18 起 output 按会话分目录：只留文件名就再也取不到图了。"""
        entry = {"outputs": {"1": {"images": [
            {"filename": "Anima_1_.png", "subfolder": "qq/群_885/anima-line"},
            {"filename": "Anima_2_.png", "subfolder": ""},
        ]}}}
        self.assertEqual(image_jobs.output_images(entry),
                         ["qq/群_885/anima-line/Anima_1_.png", "Anima_2_.png"])

    def test_output_images_fills_a_missing_subfolder_from_the_job(self):
        """批量保存节点把 subfolder 报成空串，得用这次提交算出来的目录补上。

        不补的话，根目录里同名的老图会被当成刚画的那张发出去（2026-10-18 真机
        实测：`BatchPromptImageGenerator` 明明写进了子目录，history 仍是 ""）。
        """
        entry = {"outputs": {"33": {"images": [
            {"filename": "Anima_Fast_1_.png", "subfolder": ""}]}}}
        job = image_jobs.Job("group", "9", {}, skill="_persona_fast")
        self.assertEqual(image_jobs.output_images(entry, job=job),
                         ["qq/群_9/_persona_fast/Anima_Fast_1_.png"])

    def test_output_images_trusts_the_reported_subfolder(self):
        """节点报了 subfolder 就以它为准（SaveImage 是准的），别再套一层。"""
        entry = {"outputs": {"9": {"images": [
            {"filename": "Anima_1_.png", "subfolder": "qq/群_1/anima-line"}]}}}
        job = image_jobs.Job("group", "1", {}, skill="anima-line")
        self.assertEqual(image_jobs.output_images(entry, job=job),
                         ["qq/群_1/anima-line/Anima_1_.png"])

    def test_process_puts_the_map_of_chat_and_channel_in_the_prefix(self):
        """提交前把「会话/渠道」塞进 SaveImage 前缀——所有入口只有这一处。"""
        wf = {"9": {"class_type": "SaveImage",
                    "inputs": {"filename_prefix": "Anima"}}}
        job = image_jobs.Job("group", "885", wf, skill="anima-line")
        seen = {}
        with mock.patch.object(image_jobs, "_maybe_restart_for_clean_start"), \
                mock.patch.object(image_jobs, "_maybe_release_for_switch"), \
                mock.patch.object(image_jobs, "_maybe_release_for_low_vram"), \
                mock.patch.object(image_jobs, "_notice"), \
                mock.patch.object(image_jobs.comfy_out, "stamp",
                                  side_effect=lambda w, b: seen.setdefault("body", b) or w), \
                mock.patch.object(image_jobs, "_queue_prompt",
                                  side_effect=RuntimeError("stop here")):
            image_jobs.process(job)
        self.assertEqual(seen["body"], "qq/群_885/anima-line")


class SlowRestartTest(_Base):
    """采样降级 → **自动重启 ComfyUI 并重画同一张**（2026-10-28 用户拍板）。

    用户原话：「不要搞『机器太忙了』这个，你直接重启 comfyui 即可，然后重新跑
    这个图，而不是我手动的去处理」。所以这里钉三件事：

    1. 第一次太慢 → 重启一次 + 再提交一次（同一个 seed / 同一份工作流）；
    2. 只重来一次 —— 重启后还慢说明不是换页，别无限重启；
    3. 真失败时文案不许再让用户去「清理一下」，也别把 TooSlow 当成重画的建议。
    """

    def _job(self):
        wf = {"9": {"class_type": "SaveImage",
                    "inputs": {"filename_prefix": "moss"}}}
        return image_jobs.Job("group", "1", wf, skill="moss8")

    def _run(self, waits, restarts=True, pids=("p1", "p2")):
        job = self._job()
        with mock.patch.object(image_jobs, "_maybe_restart_for_clean_start"), \
                mock.patch.object(image_jobs, "_maybe_release_for_switch"), \
                mock.patch.object(image_jobs, "_maybe_release_for_low_vram"), \
                mock.patch.object(image_jobs, "_notice") as notice, \
                mock.patch.object(image_jobs, "_ledger_add"), \
                mock.patch.object(image_jobs, "_abort"), \
                mock.patch.object(image_jobs, "output_images", return_value=[]), \
                mock.patch.object(image_jobs, "_queue_prompt_retry",
                                  side_effect=list(pids)) as submit, \
                mock.patch.object(image_jobs, "wait_done", side_effect=waits), \
                mock.patch.object(image_jobs, "_restart_comfy",
                                  return_value=restarts) as restart:
            image_jobs.process(job)
        return job, submit, restart, notice

    def test_restarts_and_draws_it_again(self):
        job, submit, restart, _ = self._run(
            [image_jobs.TooSlow(48.0), {"outputs": {}}])
        self.assertEqual(restart.call_count, 1)
        self.assertEqual(submit.call_count, 2, "重启后必须重新提交同一张")
        self.assertEqual(job.slow_restarts, 1)
        self.assertNotIsInstance(job.error, image_jobs.TooSlow)

    def test_only_one_retry(self):
        """重启后还慢 → 收工，不再重启第二次。"""
        job, submit, restart, notice = self._run(
            [image_jobs.TooSlow(48.0), image_jobs.TooSlow(48.0)])
        self.assertEqual(restart.call_count, 1)
        self.assertEqual(submit.call_count, 2)
        self.assertIsInstance(job.error, image_jobs.TooSlow)
        notice.assert_called_once()

    def test_restart_failure_gives_up_without_redrawing(self):
        job, submit, restart, notice = self._run(
            [image_jobs.TooSlow(48.0)], restarts=False, pids=("p1",))
        self.assertEqual(restart.call_count, 1)
        self.assertEqual(submit.call_count, 1)
        self.assertIsInstance(job.error, image_jobs.TooSlow)
        notice.assert_called_once()

    def test_fail_text_does_not_ask_the_user_to_fix_it(self):
        text = image_jobs._fail_text(image_jobs.TooSlow(48.0), skill="moss8")
        self.assertNotIn("群主", text)
        self.assertNotIn("清理", text)
        self.assertIn("自动重启", text)


class WaitTest(_Base):
    """wait_done：出图就返回，一直不出就超时抛错。"""

    def test_returns_entry_once_ready(self):
        entry = {"outputs": {}}
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0):
            with mock.patch.object(image_jobs, "poll_once",
                                   side_effect=[None, None, entry]):
                self.assertEqual(image_jobs.wait_done("pid"), entry)

    def test_timeout_raises(self):
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0):
            with mock.patch.object(image_jobs, "poll_once", return_value=None):
                with self.assertRaises(TimeoutError):
                    # 给一个正的极小值：0 会被 wait_done 当成「没传」回退默认
                    image_jobs.wait_done("pid", timeout=0.001)

    def _slow(self, sit, times=10):
        """让进度读数恒为 sit 秒/步；不出图、不超时。"""
        return mock.patch.object(image_jobs.comfy_progress, "sit",
                                 return_value=sit)

    def test_slow_step_aborts_early(self):
        """连续两步都超过阈值 → 抛 TooSlow，而不是等到总超时。

        2026-10-28 实测：内存吃干后 50 步从 1.5 s/it 掉到 48 s/it（25 分钟）。
        总超时（几百秒）兜不住这种，只会白等。这里断言它在前几步就收工。
        """
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0):
            with mock.patch.object(image_jobs, "poll_once", return_value=None):
                with self._slow(48.0):
                    with self.assertRaises(image_jobs.TooSlow) as ctx:
                        image_jobs.wait_done("pid", timeout=60)
        self.assertAlmostEqual(ctx.exception.sit, 48.0)

    def test_single_slow_reading_does_not_abort(self):
        """一次越线不砍图——连击要够 SLOW_STEP_STRIKES 次。

        读数在 48 和正常值之间来回跳：只要没连续越线，就该继续等到出图。
        """
        entry = {"outputs": {}}
        seq = [48.0, 1.8, 48.0, 1.8, 1.9, 2.0, None]
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0):
            with mock.patch.object(image_jobs, "poll_once",
                                   side_effect=[None] * len(seq) + [entry]):
                with mock.patch.object(image_jobs.comfy_progress, "sit",
                                       side_effect=seq):
                    self.assertEqual(image_jobs.wait_done("pid", timeout=60),
                                     entry)

    def test_no_progress_data_never_aborts(self):
        """拿不到进度（WS 没连上 / 换成别的客户端）就当没这功能，照常等图。"""
        entry = {"outputs": {}}
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0):
            with mock.patch.object(image_jobs, "poll_once",
                                   side_effect=[None] * 30 + [entry]):
                with mock.patch.object(image_jobs.comfy_progress, "sit",
                                       return_value=None):
                    self.assertEqual(image_jobs.wait_done("pid", timeout=60),
                                     entry)


class IdleWaitTest(unittest.TestCase):
    """超时中断后的事件驱动等待：running 清空才放行，ComfyUI 挂了也不卡队。

    故意不继承 _Base——那里把 _wait_comfy_idle 本身 mock 成了空操作，
    继承它就没东西可测了。
    """

    def setUp(self):
        image_jobs._reset()

    def _mock_get(self, payloads):
        """GET /queue 依次返回 payloads 里的每一份；用尽后停在最后一份。"""
        seq = iter(payloads)

        def _get(url, timeout=None):
            try:
                payload = next(seq)
            except StopIteration:
                payload = payloads[-1]
            return mock.Mock(json=lambda: payload,
                             raise_for_status=lambda: None)

        return mock.patch.object(image_jobs, "requests",
                                 mock.Mock(get=_get, post=mock.Mock()))

    def test_returns_true_once_running_empty(self):
        posts = []
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0), \
                self._mock_get([{"queue_running": [], "queue_pending": []}]) \
                as reqs:
            reqs.post.side_effect = \
                lambda url, **kw: posts.append((url, kw.get("json")))
            self.assertTrue(image_jobs._wait_comfy_idle(timeout=5))
        # 空了之后要补一次 /free，把模型缓存也清掉
        self.assertTrue(any(u.endswith("/free") for u, _ in posts))

    def test_waits_until_running_clears(self):
        """旧任务还在跑就继续等，退场了才返回 True。"""
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0), \
                self._mock_get([{"queue_running": [{"x": 1}]},
                                {"queue_running": [{"x": 1}]},
                                {"queue_running": []}]):
            self.assertTrue(image_jobs._wait_comfy_idle(timeout=30))

    def test_gives_up_after_timeout(self):
        """ComfyUI 一直不空（比如挂了）——放弃等待，不能把队列卡死。"""
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0), \
                self._mock_get([{"queue_running": [{"x": 1}]}]):
            self.assertFalse(image_jobs._wait_comfy_idle(timeout=0.05))

    def test_network_error_counts_as_not_idle(self):
        """查不到队列状态时当「还没空」继续等，等满时限才放弃。"""
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(get=mock.Mock(
                                      side_effect=OSError("down")))):
            self.assertFalse(image_jobs._wait_comfy_idle(timeout=0.05))


class QueueTest(_Base):
    """谁排队、谁被拒。本地就一条队，多会话一起排（NAI 另有云端通道）。"""

    def test_jobs_line_up_across_conversations(self):
        """不同会话的任务进的是同一条队——这就是「全局串行」的意思。"""
        a, _ = self._enqueue(("group", "9"))
        b, _ = self._enqueue(("group", "8"))
        c, _ = self._enqueue(("private", "123"))
        self.assertEqual(list(image_jobs._COMFY.queue), [a, b, c])
        self.assertEqual(image_jobs.queue_depth(), 3)

    def test_ahead_counts_the_running_one(self):
        # 两个不同会话：同一会话上限是 1（2026-11-24），排不进第二张。
        a, _ = self._enqueue(("group", "9"))
        b, _ = self._enqueue(("group", "8"))
        self.assertEqual(image_jobs.ahead_of(a), 0)
        self.assertEqual(image_jobs.ahead_of(b), 1)
        image_jobs._take_nowait()          # 相当于 worker 开始跑 a
        self.assertEqual(image_jobs.ahead_of(b), 1)   # a 还在跑，仍在前头

    def test_nai_depth_counts_only_nai(self):
        """状态栏的数据源：nai_depth 只数 NAI 通道的在跑/在排，本地图不算。

        拆通道之前这两张是排在**同一条队**里的（老版本靠连调两次
        `_take_nowait()` 让 NAI 那张轮上）；现在它们各排各的——本地那张跑不跑
        都影响不到 NAI 的计数，这正是拆通道要的结果。
        """
        self._enqueue(("group", "9"))                    # 本地渠道
        self._enqueue(("group", "9"), wf="cat", skill="nai")
        image_jobs._take_nowait()          # 本地那张开跑
        self.assertEqual(image_jobs.nai_depth(), (0, 1))
        self.assertEqual(image_jobs.queue_depth(), 2)    # 总量是两条加起来的
        image_jobs._take_nowait(image_jobs._NAI)         # NAI 那张开跑
        self.assertEqual(image_jobs.nai_depth(), (1, 0))

    def test_per_session_limit(self):
        """每个会话只能占 `MAX_INFLIGHT` 个位，超了拒收并给出理由。

        2026-11-24 上限 5 → 1：一次只能排一张。断言不写死张数，跟着常量走。
        """
        for _ in range(image_jobs.MAX_INFLIGHT):
            job, reason = self._enqueue()
            self.assertIsNone(reason)
            self.assertIsNotNone(job)
        job, reason = self._enqueue()
        self.assertIsNone(job)
        self.assertIn("在画" if image_jobs.MAX_INFLIGHT <= 1 else "排着", reason)

    def test_one_session_can_hold_cap_slots(self):
        """一个会话最多排 MAX_INFLIGHT 张；跑完一张名额立刻归还，能再排一张。

        条数跟随常量走（2026-12-05 上限 5 → 2）。"""
        cap = image_jobs.MAX_INFLIGHT
        jobs = []
        for i in range(cap):
            job, reason = self._enqueue(wf={"1": {"p": i + 1}})
            self.assertIsNone(reason, "前 %d 张不该被拒" % cap)
            jobs.append(job)
        over, reason = self._enqueue(wf={"1": {"p": 99}})
        self.assertIsNone(over, "超出名额必须被拒：一人最多 %d 张" % cap)
        self.assertIn("排着" if cap > 1 else "在画", reason)
        # 跑完一张，名额立刻还回来，能再排一张。
        image_jobs._take_nowait()
        image_jobs._finish(jobs[0])
        again, reason = self._enqueue(wf={"1": {"p": 100}})
        self.assertIsNone(reason, "跑完一张就该空出一个名额")
        self.assertIsNotNone(again)

    def test_global_queue_has_room_for_several_sessions(self):
        """全局队列要容得下好几个会话各排满。

        2026-10-03：5（MAX_INFLIGHT）× 4 = 20（MAX_QUEUE），守的是「两个活跃群
        别把队列占满」。2026-11-24 上限改成 1 之后这条自动满足（20 ≥ 4），
        等式变成「20 个会话各一张」——比原来宽松得多，所以照原样保留。
        """
        self.assertGreaterEqual(image_jobs.MAX_QUEUE,
                                image_jobs.MAX_INFLIGHT * 4,
                                "全局队列要放得下至少 4 个排满的会话")

    def test_global_queue_limit_rejects_anyone(self):
        """全局队排满就拒——不管是谁的会话。这是「别一次塞太多」的总闸。"""
        for i in range(image_jobs.MAX_QUEUE):
            # 每次换会话，绕开每会话上限，专门顶全局这条
            job, reason = self._enqueue(("group", str(i)))
            self.assertIsNone(reason)
        job, reason = self._enqueue(("group", "999"))
        self.assertIsNone(job)
        self.assertIn("太多", reason)

    def test_slot_released_after_finish(self):
        job, _ = self._enqueue()
        self.assertEqual(image_jobs.inflight_count("group", "9"), 1)
        image_jobs._take_nowait()
        image_jobs._finish(job)
        self.assertEqual(image_jobs.inflight_count("group", "9"), 0)
        self.assertIsNone(self._enqueue()[1])


class ChannelSplitTest(_Base):
    """两条通道：本地（ComfyUI）与云端（NAI）各排各的（2026-10-03 拆）。

    拆之前 NAI 跟本地图混在同一条 FIFO 里——一张 NAI 要等前面十几张本地图
    跑完（最多十分钟），可它走的是云端、本机一帧都不渲染，纯属白等。现在它
    有自己的队列、自己的名额、自己的 worker。
    """

    def test_nai_goes_to_the_cloud_channel(self):
        """点一张 NAI：进的是云端队列，本地队列里看不见它。"""
        job, reason = self._enqueue(wf="cat", skill="nai")
        self.assertIsNone(reason)
        self.assertEqual(list(image_jobs._COMFY.queue), [])
        self.assertEqual(list(image_jobs._NAI.queue), [job])
        self.assertIs(job.chan, image_jobs._NAI)

    def test_nai_does_not_queue_behind_local_images(self):
        """本地堆着 5 张，NAI 该多快就多快。

        这是拆通道的核心收益，而且**必须从 ahead_of 上看出来**：模型是照它报
        「前面还有 N 张」的，要是还把两条队列加在一起数，它就会对一张立刻开画
        的 NAI 说「前面还有 5 张」——比不报还糟。
        """
        for i in range(5):                  # 每个会话各一张，绕开每会话上限
            job, reason = self._enqueue(("group", str(i)), skill="hd_3_clear")
            self.assertIsNone(reason)
        nai, reason = self._enqueue(("group", "9"), wf="cat", skill="nai")
        self.assertIsNone(reason)
        self.assertIsNotNone(nai)           # 少了这句，NAI 被拒时下面两条会空过
        self.assertEqual(image_jobs.ahead_of(nai), 0)
        self.assertEqual(image_jobs._take_nowait(image_jobs._NAI), nai)

    def test_limits_are_per_channel(self):
        """本地名额满了，NAI 照样进得来——两条队各算各的。"""
        for _ in range(image_jobs.MAX_INFLIGHT):
            self._enqueue(skill="hd_3_clear")
        self.assertIsNotNone(self._enqueue(skill="hd_3_clear")[1])   # 本地已满
        job, reason = self._enqueue(wf="cat", skill="nai")
        self.assertIsNone(reason)
        self.assertIsNotNone(job)

    def test_cloud_channel_has_its_own_queue_limit(self):
        """云端队排到 NAI_MAX_QUEUE 才拒收，本地的 20 张填不满它。"""
        for i in range(image_jobs.NAI_MAX_QUEUE):
            job, reason = self._enqueue(("group", str(i)), wf="x", skill="nai")
            self.assertIsNone(reason)
            self.assertIsNotNone(job)
        _, reason = self._enqueue(("group", "999"), wf="x", skill="nai")
        self.assertTrue(reason)
        self.assertIn("太多", reason)

    def test_cloud_channel_allows_parallel_takes(self):
        """云端通道能同时有 NAI_CONCURRENCY 个任务在跑（本地恒 0/1）。

        守的是 `_take_nowait` 里「已经在跑几张」这件事：本地的串行是靠单
        worker 保证的，云端要是照抄一句 `if running: return None`，并发就悄悄
        退化回 1——不会报错，只会又排起队来。
        """
        jobs = [self._enqueue(("group", str(i)), wf="x", skill="nai")[0]
                for i in range(image_jobs.NAI_CONCURRENCY)]
        taken = [image_jobs._take_nowait(image_jobs._NAI) for _ in jobs]
        self.assertEqual(taken, jobs)
        self.assertEqual(image_jobs.nai_depth(),
                         (image_jobs.NAI_CONCURRENCY, 0))
        for j in jobs:
            image_jobs._finish(j)
        self.assertEqual(image_jobs.nai_depth(), (0, 0))

    def test_two_channels_do_not_block_each_other(self):
        """两条通道互不阻塞——本地那张在队里，云端照取不误。

        原用例是「重渠道的冷却窗只管本地、不管云端」。2026-10-04 冷却窗关掉后
        前半句不成立了，但「拆两条通道」的核心诉求（云端不排本地那条队）还在，
        改成直接验证它，别被一起改坏。
        """
        local, _ = self._enqueue(("group", "1"), skill="qwen_image_v1")
        nai, _ = self._enqueue(("group", "2"), wf="cat", skill="nai")
        self.assertEqual(image_jobs._take_nowait(image_jobs._COMFY), local)
        self.assertEqual(image_jobs._take_nowait(image_jobs._NAI), nai)

    def test_inflight_counts_both_channels(self):
        """「这个人还有几张在路上」要两条一起数（私聊额度那行靠它）。"""
        self._enqueue(("private", "42"), skill="hd_3_clear")
        self._enqueue(("private", "42"), wf="cat", skill="nai")
        self.assertEqual(image_jobs.inflight_count("private", "42"), 2)

    def test_snapshot_exposes_both_queues(self):
        """状态页：老三个键还是本地通道，nai 是云端通道，depth 是合计。"""
        self._enqueue(skill="hd_3_clear")
        self._enqueue(wf="cat", skill="nai")
        self._enqueue(wf="dog", skill="nai_wide")
        s = image_jobs.snapshot()
        self.assertEqual(len(s["queued"]), 1)
        self.assertEqual([j["skill"] for j in s["queued"]], ["hd_3_clear"])
        self.assertEqual(s["nai"]["depth"], 2)
        self.assertEqual([j["skill"] for j in s["nai"]["queued"]],
                         ["nai", "nai_wide"])
        self.assertEqual(s["nai"]["running"], [])     # 云端是列表，不是 None
        self.assertEqual(s["depth"], 3)               # 两条加起来


class WorkerSpawnTest(unittest.TestCase):
    """`_ensure_worker` 要给两条通道各起线程：本地 1 个，云端 NAI_CONCURRENCY 个。

    真起线程会跟别的用例抢时序（它们统统一 `_ensure_worker` 挡掉），所以这里
    把 `threading` 换成假的，只数它被怎么调起来——顺带验「已经起过就不再起」。
    """

    class _FakeThread:
        """假线程：start() 那一刻才记账（跟真线程一样，构造不等于跑起来）。"""

        def __init__(self, sink, target=None, args=(), daemon=None, name=""):
            self.sink, self.args, self.name = sink, args, name

        def start(self):
            self.sink.append((self.name, self.args))

    def setUp(self):
        image_jobs._reset()
        self.addCleanup(image_jobs._reset)
        self.addCleanup(setattr, image_jobs._COMFY, "worker_started", False)
        self.addCleanup(setattr, image_jobs._NAI, "worker_started", False)
        self.started = []
        fake = mock.Mock()
        fake.Thread = lambda **kw: WorkerSpawnTest._FakeThread(self.started, **kw)
        p = mock.patch.object(image_jobs, "threading", fake)
        p.start()
        self.addCleanup(p.stop)

    def test_one_thread_per_worker_slot(self):
        image_jobs._COMFY.worker_started = False
        image_jobs._NAI.worker_started = False
        image_jobs._ensure_worker()
        self.assertEqual(
            [name for name, _ in self.started],
            ["image-worker-comfy-0"] +
            ["image-worker-nai-%d" % i
             for i in range(image_jobs.NAI_CONCURRENCY)])
        # 每个线程拿到的都是自己那条通道——拿错了就是把云端任务喂给 ComfyUI
        # （2026-12-09：NAI_CONCURRENCY 从 2 改成 1，这里跟着并发数走，别再写死）
        self.assertEqual([args[0] for _, args in self.started],
                         [image_jobs._COMFY] +
                         [image_jobs._NAI] * image_jobs.NAI_CONCURRENCY)

    def test_second_call_starts_nothing(self):
        image_jobs._COMFY.worker_started = False
        image_jobs._NAI.worker_started = False
        image_jobs._ensure_worker()
        self.started.clear()
        image_jobs._ensure_worker()
        self.assertEqual(self.started, [])


class SkillPriorityTest(unittest.TestCase):
    """渠道权重：2026-10-04 起全部是 1（qwen 那套重渠道机制已按用户要求关闭）。"""

    def test_no_channel_is_heavy_anymore(self):
        """qwen 曾是唯一的重渠道（权重 5），2026-10-04 用户拍板关掉。

        原委：他连着跑漫画加字（连环 qwen i2i），被「qwen 永远排最后 + 跑完还
        隔 90 秒」卡成每张等 2.5~3 分钟。现在它与普通渠道同权、按入队顺序排。
        恢复路径见 `config.QWEN_COOLDOWN` 的注释（**三处要一起改**）。
        """
        self.assertEqual(skills.skill_priority("qwen_image_v1"), 1)

    def test_default_and_unknown_are_normal(self):
        """默认渠道、拼错的名字、写作类 skill —— 全都按普通活处理。

        「不认识就当普通活」是刻意的：权重写错方向（把普通渠道当成重的）
        会让它被无谓地延后，而延后一次就是让对方多等一张图的时间。
        """
        for name in ("hd_3_soft", "hd_3_gloss", "krea2", "image_gen_v1",
                     "nffa", "goutoujunshi", "没这个skill", "", None):
            self.assertEqual(skills.skill_priority(name), 1, name)

    def test_frontmatter_overrides_code_default(self):
        """skill 自己声明了 priority 就用它——给「以后再加渠道」留的口子。"""
        with mock.patch.object(skills, "load_skill", mock.Mock(return_value={
                "skill_md": "---\nkind: 生图\npriority: 7\n---\n\n# x\n"})):
            self.assertEqual(skills.skill_priority("whatever"), 7)

    def test_bogus_frontmatter_falls_back(self):
        """frontmatter 写了非数字：退回默认值，不能让一张图因为写错就发不出去。"""
        with mock.patch.object(skills, "load_skill", mock.Mock(return_value={
                "skill_md": "---\nkind: 生图\npriority: 高\n---\n\n# x\n"})):
            self.assertEqual(skills.skill_priority("whatever"), 1)

    def test_skill_with_no_md_falls_back_to_code_default(self):
        """读不到规范（目录没了 / 文件读不出来）也不能崩——按代码里的表算。"""
        with mock.patch.object(skills, "load_skill", mock.Mock(return_value=None)):
            self.assertEqual(skills.skill_priority("qwen_image_v1"), 1)

    def test_qwen_skill_md_no_longer_declares_priority(self):
        """真文件里那份 frontmatter 也必须**没有** priority——光清代码没用。

        2026-10-04 关机制时就是这么踩的：权重不止写在 `_SKILL_PRIORITY` 里，
        `skills/qwen_image_v1/SKILL.md` 的 frontmatter 也写了一份，而且
        frontmatter 优先（见 `skill_priority` 的实现）。只删代码那张表的话，
        机制会从 SKILL.md 里悄悄复活。
        """
        self.assertEqual(skills.skill_priority("qwen_image_v1"), 1)
        data = skills.load_skill("qwen_image_v1")
        self.assertIsNotNone(data)
        self.assertNotIn("priority",
                         skills._parse_frontmatter(data["skill_md"]),
                         "SKILL.md 的 frontmatter 又声明了 priority")


class QueuePriorityTest(_Base):
    """队列是纯先进先出——2026-10-04 起不再有「重渠道排最后」。

    原设计：qwen 权重 5，任何普通渠道（权重 1）都能插到它前面，跑完还要空一个
    冷却窗——防的是 qwen 连跑第二张 TDR（一套权重 10.5GB / 空闲 10.78GB，
    第 1 张必成、第 2 张必死）。用户 2026-10-04 拍板关掉，现在谁先入队谁先跑。
    """

    def test_qwen_keeps_its_queue_position(self):
        """核心：qwen 先入队就先跑，不再给后到的普通渠道让位。"""
        first, _ = self._enqueue(skill="qwen_image_v1")
        self._enqueue(skill="hd_3_soft")
        self.assertEqual(image_jobs._take_nowait(), first)

    def test_fifo_among_normal_jobs(self):
        """普通渠道之间还是先进先出——优先级不能把队列变成插队游戏。"""
        a, _ = self._enqueue(skill="hd_3_soft")
        b, _ = self._enqueue(skill="krea2")
        self.assertEqual(image_jobs._take_nowait(), a)
        self.assertEqual(image_jobs._take_nowait(), b)

    def test_fifo_among_heavy_jobs(self):
        """两个 qwen 之间也讲先来后到（排名键的第三个字段管这个）。"""
        a, _ = self._enqueue(skill="qwen_image_v1")
        b, _ = self._enqueue(skill="qwen_image_v1")
        self.assertEqual(image_jobs._take_nowait(), a)
        self.assertEqual(image_jobs._take_nowait(), b)

    def test_ahead_of_counts_priority_order(self):
        """报给对方的「前面还有 N 张」要按**出队顺序**数。

        qwen 先入队却排在后面，按入队顺序数就会报成 0 —— 模型于是跟对方说
        「已经在画了」，而实际前面还压着一张 anima。

        两个**不同会话**：同一会话上限是 1（2026-11-24），排不进第二张。
        """
        self._enqueue(("group", "9"), skill="hd_3_soft")
        heavy, _ = self._enqueue(("group", "8"), skill="qwen_image_v1")
        self.assertEqual(image_jobs.ahead_of(heavy), 1)

    def test_no_heavy_ceiling_anymore(self):
        """qwen 不再有「队里最多 3 张」的拒收——连排 6 张全收。

        老上限 `MAX_HEAVY_IN_QUEUE`（第 4 张直接拒）正是用户连着跑漫画加字时
        被拦的原因之一：第 4 张进来时模型只能回一句「画不了」。它的判据是
        `job.weight > 1`，权重清零后自动失效。
        """
        n = image_jobs.MAX_HEAVY_IN_QUEUE + 3
        for i in range(n):
            # 换会话绕开 per-session 上限，专门顶重渠道这条
            job, reason = self._enqueue(("group", str(i)), skill="qwen_image_v1")
            self.assertIsNone(reason, "第 %d 张不该被拒" % (i + 1))
            self.assertIsNotNone(job)

    def test_normal_ceiling_is_not_affected(self):
        """重渠道的上限绝不能卡到普通渠道头上。"""
        for i in range(image_jobs.MAX_HEAVY_IN_QUEUE):
            self._enqueue(("group", "h" + str(i)), skill="qwen_image_v1")
        job, reason = self._enqueue(("group", "n"), skill="hd_3_soft")
        self.assertIsNone(reason)
        self.assertIsNotNone(job)


class NoCooldownTest(_Base):
    """qwen 跑完之后不再隔 90 秒——2026-10-04 关掉冷却窗后的行为。

    原设计见 image_jobs 的「重渠道优先度」：冷却窗是留给残留权重散掉的（qwen
    连跑第二张会 TDR）。用户 2026-10-04 拍板关掉——他连环跑漫画加字，每张被卡
    2.5~3 分钟。现在 qwen 跑完立刻能接着跑。
    """

    def _run_heavy(self, ctx=("group", "9")):
        """真跑完一张 qwen。"""
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            job, reason = image_jobs.enqueue(ctx[0], ctx[1], {"1": {}},
                                             "qwen_image_v1")
            self.assertIsNone(reason)
            image_jobs._drain()
        return job

    def test_qwen_after_qwen_runs_immediately(self):
        """核心：qwen 跑完，下一张 qwen 立刻能开跑，不再等 90 秒。"""
        self._run_heavy()
        second, _ = self._enqueue(skill="qwen_image_v1")
        self.assertEqual(image_jobs._take_nowait(), second)

    def test_waits_stays_zero(self):
        """不再有「让行」这回事，计数恒为 0。

        老实现里 `waits` 其实也不是「让行几次」而是「每秒被轮询几次」（见
        image_jobs 那个「已知坑」），关掉之后它连虚增的机会都没有。
        """
        self._run_heavy()
        heavy, _ = self._enqueue(skill="qwen_image_v1")
        self.assertEqual(heavy.waits, 0)
        image_jobs._take_nowait()
        self.assertEqual(heavy.waits, 0)

    def test_no_cooldown_window_opens(self):
        """跑完不再开冷却窗（`_finish` 的判据是 `job.weight > 1`，权重已是 1）。"""
        self._run_heavy()
        self.assertEqual(image_jobs._COMFY.heavy_done_at, 0.0)

    def test_no_cooldown_after_a_normal_job(self):
        """普通渠道跑完照旧不开冷却。"""
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
            image_jobs._drain()
        nxt, _ = self._enqueue(skill="qwen_image_v1")
        self.assertEqual(image_jobs._take_nowait(), nxt)

    def test_old_gate_still_works_if_re_enabled(self):
        """机制没删、只是关了：把权重与冷却一起打开，旧行为还在（可回滚）。

        这就是 `config.QWEN_COOLDOWN` 注释里那条恢复路径——顺手证明它有效，
        免得哪天真崩了才发现改回去也不管用。
        """
        self.clock = [1000.0]
        for target, value in (
            ("time", _FakeTime(lambda: self.clock[0])),
            ("QWEN_COOLDOWN", 90.0),
            ("skill_priority", lambda s: 5 if s == "qwen_image_v1" else 1),
        ):
            p = mock.patch.object(image_jobs, target, value)
            p.start()
            self.addCleanup(p.stop)
        self._run_heavy()
        second, _ = self._enqueue(skill="qwen_image_v1")
        self.assertIsNone(image_jobs._take_nowait())        # 冷却中：不许开跑
        self.clock[0] += 91
        self.assertEqual(image_jobs._take_nowait(), second)


class ProcessTest(_Base):
    """跑任务：出图发回原会话、失败说一句、超时中断并清干净。"""

    def _entry(self, names=("a.png",)):
        return {"outputs": {"9": {"images": [{"filename": n} for n in names]}}}

    def test_success_sends_image_back(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(len(self.sent_images), 1)
        self.assertEqual(self.sent_images[0][:2], ("group", "9"))
        self.assertIn("a.png", self.sent_images[0][2])
        self.assertEqual(self.sent_texts, [])       # 只发图，不说话
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_private_target_kept(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue(("private", "123"))
            image_jobs._drain()
        self.assertEqual(self.sent_images[0][:2], ("private", "123"))

    def test_the_image_carries_its_tag(self):
        """出图那张要把自己的编号带上——worker 发的就是入队时定的那个。"""
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            job, _ = self._enqueue()
            image_jobs._drain()
        self.assertEqual(self.sent_captions, [job.tag])
        self.assertRegex(job.tag, r"^HT-\d{8}-\d{6}-\d{3}$")

    def test_the_image_carries_its_seed(self):
        """种子同样由 worker 原样转发：它在入队那一刻就定死了。

        worker 拿不到工作流里那个数（seed 混在几十个节点里），所以 caption 上
        那一段只能靠 Job.seed 这份快照——转发错了，对方抄下来的就是假种子。
        """
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue(seed=4100493889)
            image_jobs._drain()
        self.assertEqual(self.sent_seeds, [4100493889])

    def test_no_seed_reaches_the_sender_as_none(self):
        """没种子（NAI 云端图 / 老调用方）就传 None——caption 上那段不写。"""
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(self.sent_seeds, [None])

    def test_timeout_interrupts_and_cleans_comfyui(self):
        """超时不是「不等了」——要真把它从 ComfyUI 里摘掉并释放显存。

        从前任务已经在 ComfyUI 手里，agent 侧只能放弃等待，僵尸继续占着显存
        和队列。改成全局串行之后才敢用 /interrupt：那一刻正在跑的就是我们
        这一张。
        """
        posts = []
        with mock.patch.object(image_jobs, "wait_done",
                               side_effect=TimeoutError("超时")), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(post=lambda url, **kw:
                                            posts.append((url, kw.get("json"))))), \
                mock.patch.object(image_jobs, "_wait_comfy_idle",
                                  return_value=True) as idle:
            self._enqueue()
            image_jobs._drain()
        urls = [u for u, _ in posts]
        self.assertTrue(any(u.endswith("/interrupt") for u in urls))
        self.assertTrue(any(u.endswith("/free") for u in urls))
        # 中断必须是定向的：只杀自己这张，不能全局劈到别的 worker 正在跑的图
        self.assertIn({"prompt_id": "pid"},
                      [p for u, p in posts if u.endswith("/interrupt")])
        # 队列里那一份也要按 prompt_id 删掉
        self.assertIn({"delete": ["pid"]},
                      [p for u, p in posts if u.endswith("/queue")])
        # 中断后要等 ComfyUI 真正退场（queue_running 清空）才放行下一个任务
        idle.assert_called_once()

    def test_timeout_tells_group_to_redo(self):
        with mock.patch.object(image_jobs, "wait_done",
                               side_effect=TimeoutError("超时")), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(post=lambda *a, **k: None)):
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(self.sent_images, [])
        self.assertEqual(len(self.sent_texts), 1)
        self.assertEqual(self.sent_texts[0][:2], ("group", "9"))
        self.assertIn("超时", self.sent_texts[0][2])
        self.assertIn("重新生成", self.sent_texts[0][2])

    def test_empty_output_counts_as_failure(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value={"outputs": {}}), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(post=lambda *a, **k: None)):
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(self.sent_images, [])
        self.assertTrue(self.sent_texts)

    def test_send_failure_falls_back_to_notice(self):
        """图发出去失败也算失败：照样说一句，不让异常冒出 worker 线程。

        话术必须是「图画好了、只是没发出去」——**不能说「图没画出来」**：
        走到这一步图已经画好了，说没画出来是撒谎（2026-10-01 03:44
        Anima_00276_.png 那次就是这么骗人的）。
        """
        p = mock.patch.object(image_jobs, "_send_image",
                              side_effect=OSError("down"))
        p.start()
        self.addCleanup(p.stop)
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(len(self.sent_texts), 1)
        self.assertIn("图画好了", self.sent_texts[0][2])
        self.assertNotIn("图没画出来", self.sent_texts[0][2])

    def test_queue_keeps_running_after_a_failure(self):
        """前一张失败不该把队卡住——后面的人照跑。"""
        with mock.patch.object(
                image_jobs, "wait_done",
                side_effect=[TimeoutError("超时"), self._entry()]), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(post=lambda *a, **k: None)):
            self._enqueue()
            self._enqueue()
            image_jobs._drain()
        self.assertEqual(len(self.sent_images), 1)   # 第二张发出来了
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_web_job_keeps_entry_and_stays_silent(self):
        """网页侧（target=None）不往任何会话发消息，结果留给 job.entry。"""
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            job, _ = self._enqueue((None, None))
            image_jobs._drain()
        self.assertIsNotNone(job.entry)
        self.assertEqual(self.sent_images, [])
        self.assertEqual(self.sent_texts, [])


class SendImageTest(unittest.TestCase):
    """后台投递那条发图出口同样要过 image_out —— 两条路都不能把工作流带出去。"""

    def setUp(self):
        # _send_image 现在要读发图格式（load_settings），必须把 AGENTS_DIR 拨到
        # 临时目录：否则读的是真的 agents/qq/settings.json，结果跟着本机配置跑。
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(agents, "AGENTS_DIR",
                              os.path.join(self.tmp.name, "agents"))
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)

    def _capture(self, fmts, sent):
        from app.features.image import out as image_out
        return mock.patch.object(
            image_out, "prepare_for_send",
            lambda f, fmt="jpg": (fmts.append(fmt), "C:/tmp/y." + fmt)[1]), \
            mock.patch.object(qq_api, "send_image",
                              lambda target, tid, path, caption="":
                              sent.append((target, tid, path)))

    def test_goes_through_image_out(self):
        sent, fmts = [], []
        p1, p2 = self._capture(fmts, sent)
        with p1, p2:
            image_jobs._send_image("group", "9", "b.png")
        self.assertEqual(sent, [("group", "9", "C:/tmp/y.jpg")])
        self.assertEqual(fmts, ["jpg"])          # 没配过 = jpg

    def test_group_override_reaches_send_path(self):
        """单群设成 png 时，后台投递这条出口也得跟着走 png。"""
        agents.save_settings(QQ_AGENT_ID, {"image_send_format": "jpg",
                                           "image_send_format_overrides":
                                               {"9": "png"}})
        sent, fmts = [], []
        p1, p2 = self._capture(fmts, sent)
        with p1, p2:
            image_jobs._send_image("group", "9", "b.png")
        self.assertEqual(fmts, ["png"])

    def test_falls_back_to_comfy_url(self):
        """转换拉不到图时回落原图 URL，图照样发得出去。"""
        from app.features.image import out as image_out

        sent = []
        with mock.patch.object(image_out._session, "get",
                               mock.Mock(side_effect=OSError("comfy 不可达"))), \
             mock.patch.object(qq_api, "send_image",
                               lambda target, tid, path, caption="":
                               sent.append(path)):
            image_jobs._send_image("group", "9", "b c.png")
        self.assertIn("/view?filename=b%20c.png", sent[0])

    def _capture_captions(self):
        """抓 `_send_image` 发出去的 caption。

        附言那一段（`caption_note`，管理页可编辑）在下面 `CaptionNoteTest`
        单独测；这一族的用例只关心**第一行**那条信息串（编号 · 分辨率 ·
        渠道 · seed），所以这里统一把附言关掉，免得断言里塞满整段文案。
        """
        from app.features.image import out as image_out
        sent = []
        return mock.patch.object(image_out, "prepare_for_send",
                                 lambda f, fmt="jpg": "C:/tmp/y.jpg"), \
            mock.patch.object(qq_api, "send_image",
                              lambda target, tid, path, caption="":
                              sent.append((path, caption.splitlines()[0]
                                           if caption else ""))), sent

    def test_tag_goes_on_the_message_as_caption(self):
        """编号必须和图片在**同一条消息**里。

        这是整条链路的前提：群友引用这条消息时，qq_bot 会把正文拉回来
        （_resolve_quote → get_msg），编号才跟着引用重新进入模型输入。
        拆成两条消息的话，引用只会拿到空正文，编号就丢了。
        """
        p1, p2, sent = self._capture_captions()
        with p1, p2:
            image_jobs._send_image("group", "9", "b.png", "HT-20261001-074112-384")
        self.assertEqual(sent, [("C:/tmp/y.jpg", "HT-20261001-074112-384")])

    def test_no_tag_means_no_caption(self):
        """不传编号 = 不加那行字，行为与从前完全一致（老调用方不受影响）。"""
        p1, p2, sent = self._capture_captions()
        with p1, p2:
            image_jobs._send_image("group", "9", "b.png")
        self.assertEqual(sent, [("C:/tmp/y.jpg", "")])

    def test_caption_carries_size_and_skill(self):
        """编号后面跟分辨率、渠道——编号仍在前且原样（引用靠它被抠回来）。"""
        from app.features.image import out as image_out
        p1, p2, sent = self._capture_captions()
        with p1, p2, \
             mock.patch.object(image_out, "local_size", return_value="1024×1536"):
            image_jobs._send_image("group", "9", "b.png",
                                   "HT-20261001-074112-384", skill="hd_3_soft")
        self.assertEqual(
            sent, [("C:/tmp/y.jpg", "HT-20261001-074112-384 · 1024×1536 · hd_3_soft")])

    def test_caption_survives_missing_size(self):
        """量不出分辨率（图读不出来 / 回落到 ComfyUI URL）时只少这一项，别多出空档。"""
        from app.features.image import out as image_out
        p1, p2, sent = self._capture_captions()
        with p1, p2, \
             mock.patch.object(image_out, "local_size", return_value=""):
            image_jobs._send_image("group", "9", "b.png",
                                   "HT-20261001-074112-384", skill="hd_3_soft")
        self.assertEqual(sent, [("C:/tmp/y.jpg", "HT-20261001-074112-384 · hd_3_soft")])

    def test_audit_block_sends_nothing_at_all(self):
        """被审核拦下时连编号也不发——没图却挂个编号，比什么都不发更糟。"""
        from app.features.image import audit as image_audit
        p1, p2, sent = self._capture_captions()
        with p1, p2, mock.patch.object(image_audit, "allow_send",
                                       return_value=False):
            ok = image_jobs._send_image("group", "9", "b.png",
                                        "HT-20261001-074112-384")
        self.assertFalse(ok)
        self.assertEqual(sent, [])

    def test_caption_carries_the_seed(self):
        """seed 排在最后一段：编号还在最前，引用时照样被 TAG_RE 抠回来。

        这一行是给「拿种子改提示词重画」用的（2026-10-02 用户提）：caption 和
        图片在同一条消息里，群友引用它时整行回到模型眼前，种子于是自己就回来了
        ——不依赖模型记不记得。
        """
        from app.features.image import out as image_out
        p1, p2, sent = self._capture_captions()
        with p1, p2, \
             mock.patch.object(image_out, "local_size", return_value="1024×1536"):
            image_jobs._send_image("group", "9", "b.png",
                                   "HT-20261001-074112-384",
                                   skill="hd_3_soft", seed=4100493889)
        self.assertEqual(
            sent, [("C:/tmp/y.jpg",
                    "HT-20261001-074112-384 · 1024×1536 · hd_3_soft "
                    "· seed 4100493889")])

    def test_caption_writes_seed_zero(self):
        """0 是一个合法种子，不是「没传」——用 `if seed:` 判就把这张的种子弄丢了。"""
        from app.features.image import out as image_out
        p1, p2, sent = self._capture_captions()
        with p1, p2, \
             mock.patch.object(image_out, "local_size", return_value=""):
            image_jobs._send_image("group", "9", "b.png",
                                   "HT-20261001-074112-384", seed=0)
        self.assertEqual(sent, [("C:/tmp/y.jpg", "HT-20261001-074112-384 · seed 0")])

    def test_caption_without_seed_says_nothing_about_it(self):
        """没种子时不写「seed 空」之类的占位——整行与加这个功能之前一致。"""
        p1, p2, sent = self._capture_captions()
        with p1, p2:
            image_jobs._send_image("group", "9", "b.png", "HT-20261001-074112-384")
        self.assertNotIn("seed", sent[0][1])

    def test_refetches_the_copy_when_it_vanished(self):
        """副本被外部清掉时，从原图重取一份重发——**不让用户白等一张**。

        2026-10-31 23:03 真机事故：图 23:03:04 落盘，23:03:06 副本就没了，
        SnowLuma 报 ENOENT，用户收到「图画好了，但没发出去（）。」。图本身
        一直好好的在 ComfyUI output 里，重取一次就能发出去。
        """
        from app.features.image import out as image_out
        paths = iter(["C:/tmp/first.jpg", "C:/tmp/second.jpg"])
        calls = []

        def fake_send(target, tid, path, caption="", **kw):
            calls.append(path)
            if len(calls) == 1:
                raise RuntimeError(
                    "OneBot 调用失败 send_private_msg: {'status': 'failed', "
                    "'wording': \"ENOENT: no such file or directory, stat "
                    "'C:/tmp/first.jpg'\"}")

        with mock.patch.object(image_out, "prepare_for_send",
                               lambda f, fmt="jpg": next(paths)), \
             mock.patch.object(qq_api, "send_image", fake_send):
            self.assertTrue(image_jobs._send_image("group", "9", "b.png"))
        self.assertEqual(calls, ["C:/tmp/first.jpg", "C:/tmp/second.jpg"])

    def test_other_send_errors_still_raise(self):
        """只有「文件没了」才重取。别的失败重取一遍也是白搭，照旧往上报。"""
        from app.features.image import out as image_out
        with mock.patch.object(image_out, "prepare_for_send",
                               lambda f, fmt="jpg": "C:/tmp/y.jpg"), \
             mock.patch.object(qq_api, "send_image",
                               mock.Mock(side_effect=RuntimeError(
                                   "OneBot 调用失败 send_private_msg: "
                                   "{'retcode': 1200}"))):
            with self.assertRaises(RuntimeError):
                image_jobs._send_image("group", "9", "b.png")


class ReasonTest(unittest.TestCase):
    """失败原因必须是**原因**，不是 `OneBot 调用失败 xxx: ` 这个前缀。

    2026-10-31 用户报的那句「图画好了，但没发出去（OneBot 调用失败
    send_private_msg: ）。」：前缀正好 35 字，`_reason` 截 30 字，原因全没了。
    """

    _REAL = ("OneBot 调用失败 send_private_msg: {'status': 'failed', "
             "'retcode': 100, 'data': None, 'message': '', "
             "'wording': \"ENOENT: no such file or directory, stat "
             "'C:/tmp/wb_qq_img/a.png'\", 'echo': ''}")

    def test_wording_is_pulled_out(self):
        got = image_jobs._reason(RuntimeError(self._REAL))
        self.assertIn("ENOENT", got)
        self.assertIn("send_private_msg", got)
        self.assertNotEqual(got, self._REAL[:30])

    def test_retcode_is_used_when_no_wording(self):
        got = image_jobs._reason(RuntimeError(
            "OneBot 调用失败 send_private_msg: {'retcode': 1200}"))
        self.assertIn("1200", got)

    def test_plain_errors_are_still_short(self):
        self.assertEqual(image_jobs._reason(RuntimeError("connection refused")),
                         "connection refused")
        self.assertEqual(image_jobs._reason(TimeoutError()), "超时")


class MissingFileTest(unittest.TestCase):
    """`image_out.missing_file_error` 只认「读不到文件」，不能把别的错也认进来。"""

    def test_recognizes_enoent(self):
        from app.features.image import out as image_out
        for text in ("ENOENT: no such file or directory, stat 'x.png'",
                     "No such file or directory",
                     "cannot find the file specified"):
            with self.subTest(text=text):
                self.assertTrue(image_out.missing_file_error(RuntimeError(text)))

    def test_ignores_other_failures(self):
        from app.features.image import out as image_out
        for text in ("取图 404", "OneBot 调用失败 send_private_msg: "
                     "{'retcode': 1200}", "connection refused", ""):
            with self.subTest(text=text):
                self.assertFalse(image_out.missing_file_error(RuntimeError(text)))


class CaptionNoteTest(unittest.TestCase):
    """出图 caption 后面那段附言：管理页可编辑，三态（2026-10-06 用户拍板）。

    没设 = 内置默认；空串 = 这段不要；其余 = 用户自己写的那份。
    附言只在**有编号**时跟着走——`_caption` 没 tag 整行都不发。
    """

    def _note(self, stored):
        with mock.patch.object(agents, "caption_note", return_value=stored):
            return image_jobs._caption("HT-1", "b.png", "silver", image_out)

    def test_unset_falls_back_to_the_builtin_default(self):
        lines = self._note(None).splitlines()
        self.assertEqual(lines[0], "HT-1 · silver")
        self.assertIn("引用这张图", lines[1])

    def test_empty_string_switches_the_note_off(self):
        self.assertEqual(self._note("").splitlines(), ["HT-1 · silver"])

    def test_custom_note_is_appended_verbatim(self):
        self.assertEqual(self._note("要图喊我").splitlines(),
                         ["HT-1 · silver", "要图喊我"])

    def test_no_tag_sends_nothing_at_all(self):
        """没编号 = 整行不发，附言也不该单独刷一条。"""
        with mock.patch.object(agents, "caption_note", return_value=None):
            self.assertEqual(
                image_jobs._caption("", "b.png", "silver", image_out), "")


class ElapsedTest(unittest.TestCase):
    """日志里的耗时只算「开跑到发出去」，排队时间不算——否则排在第 5 位的
    那张，日志会写着它画了十分钟，实际是等了十分钟。"""

    def _job(self):
        return image_jobs.Job("group", "9", {"1": {}})

    def test_counts_from_start_not_enqueue(self):
        job = self._job()
        job.created = 1000.0 - 600      # 排了十分钟
        job.started = 1000.0 - 42       # 真正画了 42 秒
        with mock.patch.object(image_jobs, "time", _FakeTime(lambda: 1000.0)):
            self.assertAlmostEqual(image_jobs._elapsed(job), 42.0)

    def test_falls_back_to_enqueue_when_never_started(self):
        """异常路径没打上 started 时退回入队时刻——宁可多算，也别报负数。"""
        job = self._job()
        job.created = 1000.0 - 7
        with mock.patch.object(image_jobs, "time", _FakeTime(lambda: 1000.0)):
            self.assertAlmostEqual(image_jobs._elapsed(job), 7.0)


class JobTagTest(unittest.TestCase):
    """Job 的编号：入队那一刻定下来，之后不再变。

    编号在**入队**时生成而不是发图时生成，是为了让「发图贴的号」和「以后写
    进账本的号」必然是同一个值——两处各自生成的话，中间隔着一两分钟，号就
    对不上了。
    """

    def setUp(self):
        image_jobs._reset()
        p = mock.patch.object(image_jobs, "_ensure_worker", lambda: None)
        p.start()
        self.addCleanup(p.stop)

    def test_generated_for_every_job(self):
        job = image_jobs.Job("group", "1", {})
        self.assertRegex(job.tag, r"^HT-\d{8}-\d{6}-\d{3}$")

    def test_explicit_tag_is_kept(self):
        """测试要固定编号时传得进来。"""
        job = image_jobs.Job("group", "1", {}, tag="HT-20261001-074112-384")
        self.assertEqual(job.tag, "HT-20261001-074112-384")

    def test_enqueue_keeps_the_same_tag(self):
        job, _ = image_jobs.enqueue("group", "1", {})
        self.assertEqual(image_jobs._COMFY.queue[-1].tag, job.tag)

    def test_the_tag_is_matchable_by_the_regex(self):
        """编号必须能被 image_log.TAG_RE 抠出来——不然引用回来也白搭。"""
        job = image_jobs.Job("group", "1", {})
        self.assertEqual(image_log.find_tags("引用这条：" + job.tag), [job.tag])


class ImageLedgerTest(unittest.TestCase):
    """图**真发出去了**才记账本。

    判据是「发出去」而不是「画出来」：没发出去的图不该有编号可查——否则对方
    拿编号问到一句提示词，手上却没有那张图，比查不到更糟。
    """

    def setUp(self):
        image_jobs._reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = image_log.PATH
        image_log.PATH = os.path.join(self.tmp.name, "image_log.jsonl")
        self.addCleanup(setattr, image_log, "PATH", self._old)
        for target, repl in (("_ensure_worker", lambda: None),
                             ("_queue_prompt", lambda wf: "pid"),
                             ("_wait_comfy_idle", lambda timeout=90: True),
                             ("_free_vram_gb", lambda: None),
                             ("_send_text", lambda t, tid, x: None)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, sent_ok, prompt="1girl, silver hair", seed=None):
        job = image_jobs.Job("group", "9", {}, skill="hd_fast", prompt=prompt,
                             seed=seed)
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry), \
                mock.patch.object(image_jobs, "_send_image",
                                  return_value=sent_ok):
            image_jobs.process(job)
        return job

    def test_prompt_is_carried_on_the_job(self):
        self.assertEqual(image_jobs.Job("g", "1", {}, prompt="abc").prompt,
                         "abc")

    def test_no_prompt_means_empty_string(self):
        """没传就是空串，不是 None——别让下游拿 None 去拼字符串。"""
        self.assertEqual(image_jobs.Job("g", "1", {}).prompt, "")

    def test_enqueue_passes_the_prompt(self):
        job, _ = image_jobs.enqueue("group", "9", {}, prompt="xyz")
        self.assertEqual(job.prompt, "xyz")

    def test_landed_image_is_recorded(self):
        job = self._run(True)
        row = image_log.lookup(job.tag)
        self.assertEqual(row["prompt"], "1girl, silver hair")
        # 2026-10-18 起账本存的是**相对路径**（按会话分目录了），
        # 这样以后拿着记录就能直接找到文件，不用再猜它在哪个子目录。
        self.assertEqual(row["file"], "qq/群_9/hd_fast/a.png")
        self.assertEqual(row["skill"], "hd_fast")

    def test_the_seed_is_recorded_too(self):
        """账本里的 seed 就是那张图真正跑的那一个（动漫渠道两段共用它）。

        对方只报了编号、没引用那条消息时（比如隔了一天再来问），caption 上的
        种子早就不在模型眼前了——这时只有账本答得出「这张用的什么种子」。
        """
        job = self._run(True, seed=4100493889)
        self.assertEqual(image_log.lookup(job.tag)["seed"], 4100493889)

    def test_seed_zero_is_recorded_as_zero(self):
        self.assertEqual(image_log.lookup(self._run(True, seed=0).tag)["seed"], 0)

    def test_no_seed_records_an_empty_string(self):
        """NAI 那种云端图没种子可记：存空串，不存 None。

        跟 prompt 一样——空串意味着「这张的种子我们不知道」，而 recall_image
        要据此回一句「种子没记下」，不能让下游拿 None 去拼字符串。
        """
        self.assertEqual(image_log.lookup(self._run(True).tag)["seed"], "")

    def test_undelivered_image_is_not_recorded(self):
        """发出去失败（含被审核拦下）的图，账本里查不到。"""
        job = self._run(False)
        self.assertIsNone(image_log.lookup(job.tag))


class GenerateImageSplitTest(unittest.TestCase):
    """generate_image：QQ 侧排队即返回，网页侧同步等出图。"""

    def setUp(self):
        image_jobs._reset()
        # 排队上限随时段变；这类“拒收话术”用例钉在非高峰，免得白天跑和夜里跑
        # 看到两句不同的话。
        p = mock.patch.object(image_jobs, "inflight_limit",
                              return_value=(image_jobs.MAX_INFLIGHT, "", ""))
        p.start()
        self.addCleanup(p.stop)
        for target, repl in (
            ("load_skill", mock.Mock(return_value={"workflow": {"1": {}}})),
            ("_qq_gate", mock.Mock(return_value=None)),
            ("is_cancelled", mock.Mock(return_value=False)),
        ):
            p = mock.patch.object(generate_image, target, repl)
            p.start()
            self.addCleanup(p.stop)
        # 这个类从前是**自己抄一份**清单的，于是漏了两次：先漏 _wait_comfy_idle
        # （ComfyUI 离线时干等 90 秒），2026-10-03 又漏 _restart_comfy——B' 把它
        # 接进超时路径之后，test_web_reports_timeout 把用户的 ComfyUI 真重启了。
        # 改成共用 _block_comfy_io 那份清单，漏不了。
        _block_comfy_io(self, send_image=mock.Mock(), send_text=mock.Mock())

        def _sync_wait(self, poll=2):
            """测试里没有 worker 线程，wait 时自己把队列同步跑完。

            真等的话 job.done 永远不会 set（没人处理它），用例会挂死。
            """
            image_jobs._drain()
            if self.error is not None:
                raise self.error
            return self.entry

        p = mock.patch.object(image_jobs.Job, "wait", _sync_wait)
        p.start()
        self.addCleanup(p.stop)

    def _entry(self):
        return {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}

    def _call(self, ctx, error=None):
        kw = ({"side_effect": error} if error is not None
              else {"return_value": self._entry()})
        with mock.patch.object(qq_api, "current_context", return_value=ctx), \
                mock.patch.object(image_jobs, "wait_done", **kw):
            out = generate_image.tool["function"]("a cat")
            image_jobs._drain()
            return out

    def test_qq_returns_immediately_without_waiting(self):
        out = self._call(("group", "9"))
        self.assertIn("任务已提交", out)
        self.assertEqual(image_jobs.inflight_count("group", "9"), 0)

    def test_qq_says_how_many_are_ahead(self):
        """排队时要告诉模型前面还有几张，好让它跟对方交代一句。

        **两个不同会话**（2026-11-24 起同一会话上限是 1，排不进第二张）：
        第一张占住队首，第二张在别的会话里排进来，报给它的应是「前面还有 1 张」。
        第二张仍换个词，免得被查重规则先拦下（那是另一条规则，这里要测的是
        排队提示本身）。
        """
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value={"outputs": {}}):
            generate_image.tool["function"]("a cat")        # 先占住队首
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "8")), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value={"outputs": {}}):
            out = generate_image.tool["function"]("a dog")  # 这一张排在后面
        self.assertIn("前面还有 1 张", out)

    def test_the_same_request_while_in_flight_is_not_submitted_twice(self):
        """同一件事还没出图又被提交一遍 → 不再排第二张（2026-10-01）。

        QQ 路径提交完立刻返回，模型这轮只拿到「排上了」；下一轮它要是没看到
        那条回执（上下文被压缩，或空头承诺守卫把如实汇报判成空头承诺），就会
        再提交一次——队列里于是多出一张一模一样的图。实测 2026-10-01 08:13
        就是这么连出两张 hd_3 的。
        """
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value={"outputs": {}}):
            generate_image.tool["function"]("a cat")
            out = generate_image.tool["function"]("a cat")   # 原样再来一遍
        self.assertIn("没有执行", out)
        self.assertEqual(image_jobs.inflight_count("group", "9"), 1)

    def test_another_session_may_submit_the_same_request(self):
        """查重按会话隔离：别人说同一句话当然要照画。

        它照样会被排到别人后面（队列是全局串行的），所以断言的是「没被查重
        拦下」，不是「立刻开画」。
        """
        with mock.patch.object(image_jobs, "wait_done",
                                return_value={"outputs": {}}):
            with mock.patch.object(qq_api, "current_context",
                                   return_value=("group", "9")):
                generate_image.tool["function"]("a cat")
            with mock.patch.object(qq_api, "current_context",
                                   return_value=("group", "8")):
                out = generate_image.tool["function"]("a cat")
        self.assertNotIn("没有执行", out)
        self.assertEqual(image_jobs.inflight_count("group", "8"), 1)

    def test_web_still_waits_and_returns_url(self):
        """网页侧拿到的是 /api/image/ 地址；2026-10-18 起后面还带目录。"""
        out = self._call((None, None))
        self.assertIn("/api/image/工作台/生图页/", out)
        self.assertTrue(out.rstrip().endswith("/a.png"), out)

    def test_web_reports_timeout(self):
        out = self._call((None, None), error=TimeoutError(
            "生成超时 (%ds)" % image_jobs.TASK_TIMEOUT))
        self.assertIn("超时", out)

    def test_qq_queue_full_does_not_reach_comfyui(self):
        """被拒时一步都不该碰 ComfyUI——否则就是没人发的孤儿图。

        从前是先 _queue_prompt 再查名额：被拒那一次图照样会画出来，可没有
        任何线程登记它，于是永远发不出去——群里看到的就是「图生成了但不发
        群」，模型还被告知「当没画过」。
        """
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value={"outputs": {}}), \
                mock.patch.object(image_jobs, "_queue_prompt",
                                  return_value="pid") as qp:
            # 每张换个词：同样的词会被查重拦下，那就测不到「名额满」这条了。
            for i in range(image_jobs.MAX_INFLIGHT):
                generate_image.tool["function"]("cat %d" % i)
            out = generate_image.tool["function"]("cat over")   # 被拒
            image_jobs._drain()
        # 上限=1 时话术是「你已经有一张在画了」，调大之后才回到「排着 N 张」。
        self.assertIn("在画" if image_jobs.MAX_INFLIGHT <= 1 else "排着", out)
        # 只有真正入了队的那几张被送进 ComfyUI
        self.assertEqual(qp.call_count, image_jobs.MAX_INFLIGHT)

    def test_offline_comfyui_still_queues_and_says_it_is_restarting(self):
        """ComfyUI 不在线（正在重启）也**照样收单**（2026-10-19 用户拍板）。

        从前这里当场拒掉，于是每一次重启的那十几秒里，用户点单 100% 收到
        「ComfyUI 没在线」——而实测十几天重启全部成功，拒的其实是它自己正在
        重启的窗口。现在照常入队，由 worker 在提交前等它回来（见 _worker）。

        回执必须换成「正在重启」：这一刻确实还没开工，说「正在画了」就是假承诺，
        模型会照着它去跟人保证「马上就好」。
        """
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")), \
                mock.patch.object(image_jobs, "comfy_alive",
                                  return_value=False), \
                mock.patch.object(image_jobs, "_queue_prompt") as qp:
            out = generate_image.tool["function"]("a cat")
        self.assertIn("正在重启", out)
        self.assertNotIn("正在画了", out)
        self.assertEqual(image_jobs.queue_depth(), 1)   # 收下了
        self.assertFalse(qp.called)                     # 但还没提交，worker 会先等


class SeedSubmissionTest(unittest.TestCase):
    """generate_image 的 seed 参数：能填、填进去的就是那一个数、填错当场报错。

    需求（2026-10-02 用户）：「图有多手多脚，我要拿到种子，改一下提示词，在这个
    种子的基础上再生成」。它成立的前提是**报出去的那个数字真的就是跑过的那一个**
    ——所以下面大半用例都在盯这一条：不多填、不少填、不钳位、不悄悄换一个。

    mock 布置与 GenerateImageSplitTest 相同（继承它会把那十条用例重跑一遍，
    所以这里只借它的 setUp）。
    """

    def setUp(self):
        GenerateImageSplitTest.setUp(self)

    def _entry(self):
        return GenerateImageSplitTest._entry(self)

    def _anima(self):
        """动漫渠道的骨架：两段采样，两个 KSampler、两处 `__SEED__`。"""
        return {"2": {"class_type": "KSampler",
                      "inputs": {"seed": "__SEED__", "steps": 10}},
                "27": {"class_type": "KSampler",
                       "inputs": {"seed": "__SEED__", "steps": 5}}}

    def _submit(self, prompt="a cat", **kw):
        generate_image.load_skill.return_value = {
            "workflow": kw.pop("workflow", self._anima())}
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")):
            return generate_image.tool["function"](prompt, **kw)

    def _job(self):
        self.assertEqual(len(image_jobs._COMFY.queue), 1)
        return image_jobs._COMFY.queue[0]

    def test_pinned_seed_lands_in_both_samplers(self):
        """两个采样器共用**同一个数**，不是两个种子。

        占位符是全局字符串替换（见 generate_image 里那段 ⚠️ 注释），所以「这张图
        的种子」始终就是 caption 上报出去的那一个：把它填回 ComfyUI 的两个
        KSampler 就能复现。别看到「双采样器」就以为要报两个号。
        """
        self._submit("a cat", seed=42)
        job = self._job()
        self.assertEqual(job.workflow["2"]["inputs"]["seed"], 42)
        self.assertEqual(job.workflow["27"]["inputs"]["seed"], 42)

    def test_no_placeholder_survives_the_substitution(self):
        """漏一处 `__SEED__` 就等于这张没按种子跑（ComfyUI 提交会失败）。"""
        self._submit("a cat", seed=42)
        self.assertNotIn("__SEED__", json.dumps(self._job().workflow))

    def test_recorded_seed_is_the_one_that_ran(self):
        """caption 和账本用的是 Job.seed——它必须和工作流里那个数相同。

        两处分开算的话（比如发图时再随机一次），对方抄到的种子就跟这张图无关了。
        """
        self._submit("a cat", seed=42)
        self.assertEqual(self._job().seed, 42)

    def test_omitted_seed_is_random_but_still_recorded(self):
        """不点名种子时系统随机——随机出来的那个照样要记着，否则这张的种子当场
        就丢了，下次想复现无从查起。"""
        self._submit("a cat")
        job = self._job()
        self.assertTrue(1 <= job.seed <= generate_image.SEED_MAX)
        self.assertEqual(job.workflow["2"]["inputs"]["seed"], job.seed)

    def test_empty_string_seed_counts_as_not_given(self):
        """模型常把没填的参数塞成空串：它该等同于「没传」（随机），而不是报错。"""
        self._submit("a cat", seed="")
        self.assertTrue(1 <= self._job().seed <= generate_image.SEED_MAX)

    def test_seed_zero_is_a_real_seed(self):
        """0 是合法种子，不是「没传」。用 `if seed:` 判会把这张的种子弄丢。"""
        self._submit("a cat", seed=0)
        self.assertEqual(self._job().seed, 0)

    def test_digit_string_is_accepted(self):
        """`seed: "1234567890"` 和 `seed: 1234567890` 都常见：execute_tool 是
        fn(**args)，不做类型清洗。"""
        self._submit("a cat", seed="4100493889")
        self.assertEqual(self._job().seed, 4100493889)

    def _refused(self, raw, *why):
        out = self._submit("a cat", seed=raw)
        self.assertEqual(image_jobs.queue_depth(), 0)    # 一张都没进队
        for w in why:
            self.assertIn(w, out)
        return out

    def test_out_of_range_is_refused_not_clamped(self):
        """钳到范围内 = 画一张对不上的图，对方还以为自己记错了号。

        宁可一句错话让他回头再确认一次——见 generate_image._resolve_seed。
        """
        self._refused(generate_image.SEED_MAX + 1, "超出范围")
        self._refused(-1, "超出范围")

    def test_non_numeric_is_refused(self):
        self._refused("abc", "不是一个数字")

    def test_bool_is_refused(self):
        """bool 是 int 的子类：不挡就会把 True 当成种子 1 悄悄画一张。"""
        self._refused(True, "不能是 true/false")

    def test_float_is_refused(self):
        self._refused(1.5, "整数")

    def test_bad_seed_bails_before_reading_the_skill(self):
        """种子在动手之前就定下来：一个抄错的号不该先把源图上传、工作流读满
        再报错（load_skill、垫图上传、探活都在它后面，见 _generate_image 顺序）。"""
        self._refused("abc", "不是一个数字")
        generate_image.load_skill.assert_not_called()

    def test_nai_refuses_a_seed_out_loud(self):
        """NAI 是云端出图，同一个数在它那边不保证复现（用户 2026-10-02：本机
        才有种子的意义）。但**必须明说**——默默忽略的话，对方会以为「同种子
        换提示词」在 NAI 上也成立，照着做就对不上图。"""
        out = self._submit("a cat", skill="nai", seed=42)
        self.assertIn("NAI", out)
        self.assertIn("种子", out)
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_pinned_seed_splits_the_duplicate_check(self):
        """点名的种子进意图指纹：同种子同提示词提交两遍算重复（那张就在队里），
        换个种子则是「真要两张」，照排。

        2026-11-24 起同一会话上限是 1，所以「换个种子照排」这条要用**另一个
        会话**验证——限流和查重是两道独立的闸，这里测的是查重那道。
        """
        with mock.patch.object(image_jobs, "wait_done",
                               return_value={"outputs": {}}), \
                mock.patch.object(qq_api, "current_context",
                                  return_value=("group", "9")):
            generate_image.load_skill.return_value = {"workflow": self._anima()}
            generate_image.tool["function"]("a cat", seed=1)
            same = generate_image.tool["function"]("a cat", seed=1)
        with mock.patch.object(image_jobs, "wait_done",
                               return_value={"outputs": {}}), \
                mock.patch.object(qq_api, "current_context",
                                  return_value=("group", "8")):
            generate_image.load_skill.return_value = {"workflow": self._anima()}
            other = generate_image.tool["function"]("a cat", seed=2)
        self.assertIn("没有执行", same)
        self.assertNotIn("没有执行", other)
        # 两个会话各一张：查重没拦、限流也没拦。
        self.assertEqual(image_jobs.inflight_count("group", "9"), 1)
        self.assertEqual(image_jobs.inflight_count("group", "8"), 1)

    def test_random_seed_does_not_split_the_duplicate_check(self):
        """**没点名时的随机数绝不进指纹**：否则模型两次「画一只猫」会被算成两个
        意图，查重直接失效——那正是 2026-10-01 重复出图的老路。"""
        with mock.patch.object(image_jobs, "wait_done",
                               return_value={"outputs": {}}), \
                mock.patch.object(qq_api, "current_context",
                                  return_value=("group", "9")):
            generate_image.load_skill.return_value = {"workflow": self._anima()}
            generate_image.tool["function"]("a cat")
            out = generate_image.tool["function"]("a cat")
        self.assertIn("没有执行", out)
        self.assertEqual(image_jobs.inflight_count("group", "9"), 1)

    def test_web_receipt_names_the_seed_it_ran(self):
        """网页端同步拿结果，回执里那个数就是这张图跑的种子。"""
        generate_image.load_skill.return_value = {"workflow": self._anima()}
        with mock.patch.object(qq_api, "current_context",
                               return_value=(None, None)), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value=self._entry()):
            out = generate_image.tool["function"]("a cat", seed=42)
        self.assertIn("seed: 42", out)


class _QueueOnlyTest(unittest.TestCase):
    """只跟队列记账打交道的用例：绝不能让它顺手起真 worker。

    enqueue() 会调 _ensure_worker 起一个常驻线程，而这个线程**不会**被 _reset
    收掉（_worker_started 是进程级的，见 _reset 的注释）。真起起来它就活到进程
    结束，跑到别的模块的用例里去抢任务，症状是随机某个用例失败——比如
    ProcessTest 里 _wait_comfy_idle 被调了两次（2026-10-01 实测，就是这么踩的）。
    """

    def setUp(self):
        image_jobs._reset()
        p = mock.patch.object(image_jobs, "_ensure_worker", lambda: None)
        p.start()
        self.addCleanup(p.stop)


class PendingDuplicateTest(_QueueOnlyTest):
    """同一件事还没出图又被提交一遍 → 不再排第二张（2026-10-01）。

    为什么要拦在代码层：QQ 路径下 generate_image 提交完立刻返回，模型那一轮
    只拿到「排上了」；下一轮它要是没看到这条回执（上下文被压缩，或空头承诺
    守卫把如实汇报判成空头承诺），就会再提交一次，队列里多出一张一模一样的
    图——实测 2026-10-01 08:13 就是这么连出两张 hd_3 的。
    """

    def _enqueue(self, prompt="a cat", skill=None, lora=None,
                 target="group", target_id="9"):
        intent = generate_image._intent_key(prompt, skill, lora)
        job, reason = image_jobs.enqueue(target, target_id, {"1": {}}, skill,
                                         prompt=prompt, intent=intent)
        self.assertIsNone(reason)
        return job, intent

    def test_the_same_intent_in_flight_is_a_duplicate(self):
        job, intent = self._enqueue()
        self.assertIs(image_jobs.find_pending_duplicate("group", "9", intent),
                      job)

    def test_a_different_prompt_is_not_a_duplicate(self):
        self._enqueue(prompt="a cat")
        other = generate_image._intent_key("a dog", None, None)
        self.assertIsNone(image_jobs.find_pending_duplicate("group", "9", other))

    def test_a_different_channel_is_not_a_duplicate(self):
        """换渠道是另一张图——hd_2 和 hd_3 不能互相顶掉。"""
        self._enqueue(skill=None)
        other = generate_image._intent_key("a cat", "hd_3", None)
        self.assertIsNone(image_jobs.find_pending_duplicate("group", "9", other))

    def test_another_sessions_intent_does_not_collide(self):
        """别的会话排着一张同样的图，跟这个会话没关系。"""
        _, intent = self._enqueue(target="group", target_id="8")
        self.assertIsNone(image_jobs.find_pending_duplicate("group", "9", intent))
        self.assertIsNotNone(
            image_jobs.find_pending_duplicate("group", "8", intent))

    def test_a_job_without_intent_never_matches(self):
        image_jobs.enqueue("group", "9", {"1": {}})
        intent = generate_image._intent_key("a cat", None, None)
        self.assertIsNone(image_jobs.find_pending_duplicate("group", "9", intent))

    def test_a_running_job_is_still_in_flight(self):
        """已经开跑但还没出图，照样算重复——对方什么都还没看到。"""
        job, intent = self._enqueue()
        image_jobs._take_nowait()
        self.assertIs(image_jobs.find_pending_duplicate("group", "9", intent),
                      job)

    def test_a_landed_image_is_no_longer_a_duplicate(self):
        """出过图之后再点一次同样的是有意为之。

        实测 2026-10-01 08:18 有人明说「三档同一份词条原样重跑一张 你看看
        这次细节对不对」——这种当重复拦下等于把正常需求堵死。
        """
        job, intent = self._enqueue()
        image_jobs._take_nowait()
        image_jobs._finish(job)
        self.assertIsNone(image_jobs.find_pending_duplicate("group", "9", intent))


class RecentActivityTest(_QueueOnlyTest):
    """守卫开火前问的那句「本会话有没有在途 / 刚出图」（2026-10-01）。

    没有它，「上一轮提交、这一轮汇报进度」会被判成空头承诺退回重来，而那段
    nudge 会让模型真的再提交一遍——正是重复出图的老路（见
    image_jobs.recent_activity 的注释）。
    """

    def test_a_queued_job_counts(self):
        image_jobs.enqueue("group", "9", {"1": {}})
        self.assertEqual(image_jobs.recent_activity("group", "9"), 1)

    def test_a_running_job_counts(self):
        image_jobs.enqueue("group", "9", {"1": {}})
        image_jobs._take_nowait()
        self.assertEqual(image_jobs.recent_activity("group", "9"), 1)

    def test_a_just_landed_image_counts(self):
        job, _ = image_jobs.enqueue("group", "9", {"1": {}})
        image_jobs._take_nowait()
        image_jobs._finish(job)
        self.assertEqual(image_jobs.recent_activity("group", "9"), 1)

    def test_a_long_gone_image_does_not_count(self):
        job, _ = image_jobs.enqueue("group", "9", {"1": {}})
        image_jobs._take_nowait()
        image_jobs._finish(job)
        # within 取负 = 窗口外。用 0 不行：Windows 的时钟精度会让 ts 和 now
        # 读到同一刻，`now - ts <= 0` 照样成立。
        self.assertEqual(image_jobs.recent_activity("group", "9", within=-1), 0)

    def test_another_session_does_not_count(self):
        image_jobs.enqueue("group", "8", {"1": {}})
        self.assertEqual(image_jobs.recent_activity("group", "9"), 0)

    def test_no_target_is_zero(self):
        self.assertEqual(image_jobs.recent_activity(None, None), 0)


class ComfyAliveTest(unittest.TestCase):
    """入队前探活：探不到就别收单，别让模型先承诺再被打脸。"""

    def _patch_get(self, error=None, raise_on_status=None):
        """只替换 image_jobs 眼里那个 requests，不动全局 requests。"""
        def _get(url, timeout=None):
            if error:
                raise error
            resp = mock.Mock()
            resp.raise_for_status = mock.Mock(side_effect=raise_on_status)
            return resp
        p = mock.patch.object(image_jobs, "requests", mock.Mock(get=_get))
        p.start()
        self.addCleanup(p.stop)

    def test_true_when_system_stats_answers(self):
        self._patch_get()
        self.assertTrue(image_jobs.comfy_alive())

    def test_false_when_connection_refused(self):
        """8188 没在听 = 这次事故的现场，必须探得出来。"""
        self._patch_get(error=OSError("Connection refused"))
        self.assertFalse(image_jobs.comfy_alive())

    def test_false_when_comfyui_answers_an_error(self):
        self._patch_get(raise_on_status=OSError("500 Server Error"))
        self.assertFalse(image_jobs.comfy_alive())


class WaitComfyUpTest(unittest.TestCase):
    """提交前等 ComfyUI 回来（2026-10-18）。

    现场：18:46:22 点「换种子重跑」→ 18:46:24 探活失败 → SystemExit → 那格
    永远是 pending，界面显示「排队」。重启实测 14~22 秒，所以必须是**等**，
    不是再探一次就判死。
    """

    def _patch(self, results):
        seq = iter(results)
        p = mock.patch.object(image_jobs, "_comfy_up",
                              side_effect=lambda timeout=3: next(seq, False))
        p.start()
        self.addCleanup(p.stop)
        self.slept = []
        self.now = 1000.0

        def _tick():
            self.now += image_jobs.COMFY_PROBE_GAP
            return self.now

        # 只替换 image_jobs 模块里那个 `time` 名字，**绝不 patch 全局 time
        # 模块的属性**——测试进程里还有别的线程在用 time.time()，全局改掉会
        # 让它们拿到假时间（第一版就是这么把整个文件跑超时的）。
        fake = mock.Mock()
        fake.time = _tick
        fake.sleep = self.slept.append
        p2 = mock.patch.object(image_jobs, "time", fake)
        p2.start()
        self.addCleanup(p2.stop)

    def test_returns_at_once_when_alive(self):
        self._patch([True])
        self.assertTrue(image_jobs.wait_comfy_up())
        self.assertEqual([], self.slept)      # 在线就别睡

    def test_waits_until_it_comes_back(self):
        """第四次探测才活（≈ 重启 8 秒）——正是用户遇到的那种窗口。"""
        self._patch([False, False, False, False, True])
        self.assertTrue(image_jobs.wait_comfy_up())
        self.assertEqual(4, len(self.slept))

    def test_gives_up_after_window(self):
        self._patch([False] * 500)
        self.assertFalse(image_jobs.wait_comfy_up(limit=6))
        # 6 秒窗口、2 秒一探：t=2、t=4 各探一次，t=6 已到期 → 睡两次
        self.assertEqual(2, len(self.slept))

    def test_limit_comes_from_env(self):
        """上限走 config（.env 的 COMFY_WAIT_UP），不在代码里写死。"""
        self.assertEqual(120.0, image_jobs.COMFY_WAIT_UP)

    def test_probe_never_logs_warning(self):
        """轮询里不能每 2 秒刷一条「本次不入队」（120 秒会刷 60 行）。"""
        self._patch([False, False, True])
        with mock.patch.object(image_jobs.log, "warning") as w:
            image_jobs.wait_comfy_up()
        self.assertLessEqual(w.call_count, 1)


class FailTextTest(unittest.TestCase):
    """失败话术：连接类错误说人话，别把 HTTPConnectionPool 半截乱码丢进群。"""

    _RAW = ("HTTPConnectionPool(host='127.0.0.1', port=8188): "
            "Max retries exceeded with url: /prompt")

    def test_unreachable_says_offline(self):
        text = image_jobs._fail_text(OSError(self._RAW))
        self.assertIn("没在线", text)
        self.assertNotIn("HTTPConnectionPool", text)

    def test_nai_402_and_429_get_different_advice(self):
        """402 和 429 要说成两件事（2026-12-09）。

        现场：跑图台一次连发 5 张 nai，全挂 402，日志只有「402 Client Error:
        Payment Required」，谁都看不出是额度没了；另一头同号并发又会 429
        Concurrent generation is locked。两句混成一句「图没画出来（NAI：402
        Client Error…）」，对方不知道该等还是该充钱。
        """
        exc429 = RuntimeError(
            "NAI 生成失败 429：并发被锁（同一 token 不能同时生成）"
            "（NAI 原文：Concurrent generation is locked）")
        t429 = image_jobs._fail_text(exc429, skill="nai")
        self.assertIn("正在生成", t429)
        self.assertIn("等", t429)

        exc402 = RuntimeError(
            "NAI 生成失败 402：Anlas 余额/配额不足（NAI 原文：Payment Required）")
        t402 = image_jobs._fail_text(exc402, skill="nai")
        self.assertIn("额度不够", t402)
        self.assertIn("Anlas", t402)
        # 两句话术必须真的不同，别又混成一句
        self.assertNotEqual(t429, t402)

    def test_timeout_keeps_its_own_wording(self):
        text = image_jobs._fail_text(TimeoutError("生成超时 (600s)"))
        self.assertIn("超时", text)
        self.assertIn("重新生成", text)

    def test_send_stage_does_not_blame_comfyui(self):
        """投递阶段失败跟 ComfyUI 在不在无关，别往它头上安。"""
        text = image_jobs._fail_text(OSError("down"), stage="send")
        self.assertIn("图画好了", text)
        self.assertNotIn("没在线", text)

    def test_send_stage_never_claims_the_image_was_not_drawn(self):
        """图都画好了，投递失败时**绝不能说「图没画出来」**（2026-10-01 03:44）。

        现场：Anima_00276_.png 明明出图了（3.89MB），胡桃桃收到的却是
        「图没画出来（OneBot 调用失败 send_private_msg: ）」——话术把人引向
        「重画一次」这个完全没用的方向。根因在 qq_api 漏认措辞，但谎话是
        这里说的，所以在这儿钉住。
        """
        for exc in (OSError("down"),
                    RuntimeError("OneBot 调用失败 send_private_msg: ")):
            text = image_jobs._fail_text(exc, stage="send")
            self.assertNotIn("图没画出来", text)
            self.assertIn("图画好了", text)

    def test_send_stage_names_the_friend_problem_when_that_is_the_cause(self):
        """非好友发不出去 → 直接说「加好友」，别甩半截 OneBot 报文。"""
        exc = RuntimeError(
            "OneBot 调用失败 send_private_msg: {'status': 'failed', "
            "'retcode': 100, 'data': None, 'wording': 'OIDB error 170019003 "
            "on 0x11c5_100: verify identify fail'}")
        text = image_jobs._fail_text(exc, stage="send")
        self.assertIn("加好友", text)
        self.assertNotIn("OneBot", text)

    def test_http_error_is_not_reported_as_offline(self):
        """ComfyUI 活着、只是把工作流拒了——那不是「没在线」。

        判据是「异常带不带 response」：requests 只有真拿到回应才会挂上
        response，ConnectionError 那个字段恒为 None。
        """
        import requests
        resp = requests.Response()
        resp.status_code = 400
        exc = requests.exceptions.HTTPError("400 Bad Request", response=resp)
        self.assertFalse(image_jobs._is_unreachable(exc))
        self.assertNotIn("没在线", image_jobs._fail_text(exc))

    def test_comfy_crash_is_told_apart_from_slowness(self):
        """**ComfyUI 中途崩了 ≠ 画得慢**——这是 09-30 那个坑的锁。

        现场（user/comfyui_8188.prev.log 01:19:41）：ComfyUI 原生崩溃
        （faulthandler 只有 C 栈、没有 Python 帧 = SIGSEGV 一类硬崩）。可当时
        那张图等满 180 秒后报的是「画超时了……麻烦重新生成一次」——把「服务没了」
        说成「这次慢」，用户会一次次白重试。所以现在等图期间会再探一次
        /system_stats：探不到就改判 `ComfyGone`。
        """
        text = image_jobs._fail_text(image_jobs.ComfyGone())
        self.assertIn("掉线", text)
        self.assertNotIn("重新生成一次", text)
        self.assertNotIn("超时", text)

    def test_gone_message_points_at_recovery_not_retry(self):
        """话术要告诉人「等它自己起来」，而不是「你再画一次」。"""
        text = image_jobs._fail_text(image_jobs.ComfyGone())
        self.assertIn("重新起来", text)


class ComfyGoneTest(_Base):
    """等图期间 ComfyUI 没了 → 说「掉线」，不要说「画得慢」。

    单测 `_fail_text(ComfyGone())` 只证明话术对；这里证明**接线**也对：
    `_drain` 走到超时分支时真的会去探活，探不到就换成 `ComfyGone`。
    """

    def _timeout_run(self, comfy_alive):
        """跑一张必然超时的图；comfy_alive = 超时后探活的结果。"""
        p = mock.patch.object(image_jobs, "_comfy_up", lambda timeout=3: comfy_alive)
        p.start()
        self.addCleanup(p.stop)
        with mock.patch.object(image_jobs, "wait_done",
                               side_effect=TimeoutError("生成超时 (180s)")):
            self._enqueue()
            image_jobs._drain()

    def test_crash_during_wait_becomes_comfy_gone(self):
        self._timeout_run(comfy_alive=False)
        self.assertEqual(len(self.sent_texts), 1)
        text = self.sent_texts[0][2]
        self.assertIn("掉线", text)
        self.assertNotIn("重新生成一次", text)

    def test_slow_render_keeps_the_timeout_wording(self):
        """ComfyUI 还在、只是慢：照旧说「超时，重新生成一次」。"""
        self._timeout_run(comfy_alive=True)
        text = self.sent_texts[0][2]
        self.assertIn("超时", text)
        self.assertNotIn("掉线", text)


class TimeoutRestartTest(_Base):
    """超时之后**只要 ComfyUI 还活着**就重启它，别让后面每一张陪葬。

    2026-10-03 加。两种成因都算数：

    ① **退不了场**：`/interrupt` 设的是一个**协作**标志，节点跑完一步才去读它。
       卡在一次不返回的 CUDA 调用里（TDR / 僵尸）时这个标志永远读不到 →
       `queue_running` 永远不清空 → 后面每一张都撞上同一个忙队列，一张接一张
       地超时（09-30 的级联）。
    ② **退场了、但这张烧满了 180 秒**：说明机器状态已经不对了。实测级联：
       03:05:09 超时（内存还有 6.3GB）之后，03:08:19 紧接着又超时（内存 0.1GB）
       ——第一张慢死，第二张接着死。

    两种情况 ComfyUI 都**不会自己好**。⚠️ 真挂了（探不到）**不能**重启——
    `_restart_comfy` 会白等满 COMFY_RESTART_WAIT(180s) 才放弃，而下一张本来也
    只会撞上「ComfyUI 没在线」。
    """

    def _timeout_run(self, idle, alive):
        """跑一张必然超时的图；idle/alive = 清理与探活的结果。"""
        self.restarts = []
        for target, repl in (
                ("_wait_comfy_idle", lambda timeout=90: idle),
                ("_comfy_up", lambda timeout=3: alive),
                ("_restart_comfy", lambda *a, **k: self.restarts.append(1) or True)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(image_jobs, "wait_done",
                               side_effect=TimeoutError("生成超时 (180s)")):
            self._enqueue()
            image_jobs._drain()

    def test_stuck_after_interrupt_triggers_restart(self):
        """探得到却退不了场 = 卡住 → 重启一次；话术仍按「超时」说。"""
        self._timeout_run(idle=False, alive=True)
        self.assertEqual(len(self.restarts), 1)
        text = self.sent_texts[0][2]
        self.assertIn("超时", text)
        self.assertNotIn("掉线", text)

    def test_slow_timeout_also_restarts(self):
        """退场了、但这张烧满了 180 秒 → 机器状态已经不对，也清一次。"""
        self._timeout_run(idle=True, alive=True)
        self.assertEqual(len(self.restarts), 1)
        text = self.sent_texts[0][2]
        self.assertIn("超时", text)
        self.assertNotIn("掉线", text)

    def test_dead_comfy_is_not_restarted(self):
        """真挂了不重启：白等 180 秒没意义，说「掉线」比说「重试」诚实。"""
        self._timeout_run(idle=False, alive=False)
        self.assertEqual(self.restarts, [])
        self.assertIn("掉线", self.sent_texts[0][2])


class ChannelSwitchTest(_Base):
    """换渠道先 /free：跨渠道必释放。

    背景（2026-09-27 实测）：12GB 显存 + 16GB 内存撑不住两个渠道的模型同时
    驻留。动漫渠道（现默认 hd_3_clear）连跑两张都正常，紧接着同一个 ComfyUI 会话里跑 qwen
    （文本编码器 6GB + unet 4.5GB），采样到一半就 TDR，ComfyUI 变成僵尸。
    所以 skill 一变就先 /free 把上一个渠道的模型卸掉。
    同渠道连画原本永不释放，2026-10-05 起连画满 COMFY_RELEASE_AFTER_SAME
    张后也放一次（见 SameChannelReleaseTest）。
    """

    def setUp(self):
        super().setUp()
        self.events = []

        def _free():
            self.events.append("free")

        def _submit(wf):
            self.events.append("submit")
            return "pid"

        for target, repl in (("_report_and_free", _free),
                             ("_queue_prompt", _submit)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, skill=None):
        """入队一张并同步跑完。wait_done 必须挡掉，否则会真去轮询 ComfyUI。"""
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            image_jobs.enqueue("group", "9", {"1": {}}, skill)
            image_jobs._drain()

    def test_first_job_does_not_free(self):
        """第一次没有「上一个渠道」，没什么可卸的。"""
        self._run(skill="hd_3_soft")
        self.assertEqual(self.events, ["submit"])

    def test_same_skill_twice_never_frees(self):
        """同渠道连画必须保持模型热的——否则每次都白等一次重新加载。"""
        self._run(skill="hd_3_soft")
        self._run(skill="hd_3_soft")
        self.assertEqual(self.events, ["submit", "submit"])

    def test_switch_frees_before_submitting(self):
        """顺序要紧：先 free 再 submit，否则新任务还是和旧模型抢显存。"""
        self._run(skill="hd_3_soft")
        self.events.clear()
        self._run(skill="qwen_image_v1")
        self.assertEqual(self.events, ["free", "submit"])

    def test_switching_back_also_frees(self):
        """来回切也算切换，两个方向都要释放。"""
        self._run(skill="hd_3_soft")
        self._run(skill="qwen_image_v1")
        self.events.clear()
        self._run(skill="hd_3_soft")
        self.assertEqual(self.events, ["free", "submit"])

    def test_no_skill_keeps_old_behaviour(self):
        """老调用方不传 skill：绝不能因此多打 /free，行为要和从前一样。"""
        self._run()
        self._run()
        self.assertEqual(self.events, ["submit", "submit"])

    def test_skill_none_after_real_skill_is_not_a_switch(self):
        """传 None 不是「换渠道」——不能拿 None 去和 anima 比出一次切换。"""
        self._run(skill="hd_3_soft")
        self.events.clear()
        self._run()
        self.assertEqual(self.events, ["submit"])


class SameChannelReleaseTest(_Base):
    """同渠道连画满 N 张后，下一张提交前彻底重启 ComfyUI（2026-10-05）。

    背景（用户实录）：qwen 权重 10.5GB / 显存 11.94GB，ComfyUI 每张跑完
    残留 1.6~2.1GB 不清，连画第 3 张起 UNet 装不下、每步从内存搬 4.5GB、
    速度 ×8 → 卡死撞超时。残留叠进换页态后 /free 救不回来，当天先是改成
    连画 N 张打 /free，随后用户拍板升级成**直接重启**（显存+内存清零，
    每次约 60~90 秒不能出图，知情选定）。
    """

    def setUp(self):
        super().setUp()
        self.events = []

        def _restart():
            self.events.append("restart")
            return True

        def _free():
            self.events.append("free")

        def _submit(wf):
            self.events.append("submit")
            return "pid"

        for target, repl in (("_restart_comfy", _restart),
                             ("_report_and_free", _free),
                             ("_queue_prompt", _submit)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        # 2026-11-08 新增的「切进重渠道先重启」按**渠道切换事件**触发，跟本类
        # 测的「同渠道连画 N 张」是两套机制。这里屏蔽掉它，本类才只盯自己那条
        # 计数；新机制自己的用例在 HeavySwitchRestartTest。
        p = mock.patch.object(image_jobs, "_maybe_restart_for_heavy_switch",
                              lambda job: None)
        p.start()
        self.addCleanup(p.stop)
        # 钉死阈值，别跟着 .env 漂（.env 优先于 config 默认值）
        p = mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_SAME", 2)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, skill):
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            image_jobs.enqueue("group", "9", {"1": {}}, skill)
            image_jobs._drain()

    def test_third_consecutive_submit_restarts_first(self):
        """连画第 3 张：先重启再 submit，顺序不能反。"""
        self._run("qwen_image_v1")
        self._run("qwen_image_v1")
        self.events.clear()
        self._run("qwen_image_v1")
        self.assertEqual(self.events, ["restart", "submit"])

    def test_first_two_stay_hot(self):
        """前 2 张不重启——不能退化成每张都重启。"""
        self._run("qwen_image_v1")
        self._run("qwen_image_v1")
        self.assertEqual(self.events, ["submit", "submit"])

    def test_cycle_every_third(self):
        """重启后重新计数：节奏是第 3、6、9…张冷启动。"""
        for _ in range(6):
            self._run("qwen_image_v1")
        # 6 张 = 6 次 submit + 2 次重启（第 3、6 张提交前）
        self.assertEqual(self.events,
                         ["submit", "submit", "restart", "submit",
                          "submit", "restart", "submit", "submit"])

    def test_restart_failure_falls_back_to_free(self):
        """重启被拒/没回来：退回打一发 /free，队列不能原地卡死。"""
        with mock.patch.object(image_jobs, "_restart_comfy",
                               return_value=False):
            self._run("qwen_image_v1")
            self._run("qwen_image_v1")
            self.events.clear()
            self._run("qwen_image_v1")
        self.assertEqual(self.events, ["free", "submit"])

    def test_switch_resets_counter(self):
        """中途换渠道归零：切回来之后又要连画满 N 张才放。"""
        self._run("qwen_image_v1")
        self._run("qwen_image_v1")
        self._run("hd_3_soft")          # 换渠道 free，计数归 1
        self._run("qwen_image_v1")       # 切回，计数 1
        self.events.clear()
        self._run("qwen_image_v1")       # 才第 2 张，必须保持热
        self.assertEqual(self.events, ["submit"])

    def test_zero_disables(self):
        """0 = 回到从前：同渠道连画永不释放。"""
        with mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_SAME", 0):
            for _ in range(4):
                self._run("qwen_image_v1")
        self.assertEqual(self.events, ["submit"] * 4)

    def test_per_skill_map_overrides_the_default(self):
        """按渠道覆盖（2026-10-13）：anima-line=5 时第 6 张才重启，
        同批 qwen 仍按默认 2——两渠道阈值互不影响。"""
        with mock.patch.dict(image_jobs.COMFY_RELEASE_AFTER_SAME_MAP,
                             {"anima-line": 5}, clear=True):
            for _ in range(6):
                self._run("anima-line")
        # 前 5 张不重启，第 6 张提交前重启一次
        self.assertEqual(self.events,
                         ["submit"] * 5 + ["restart", "submit"])
        # 切到没列进名单的 qwen：切换先 free，之后还是默认 2（第 3 张重启）
        self.events.clear()
        for _ in range(3):
            self._run("qwen_image_v1")
        self.assertEqual(self.events,
                         ["free", "submit", "submit", "restart", "submit"])


class GlobalTotalReleaseTest(_Base):
    """全局累计重启（2026-10-15）：计数**不分渠道**，堵「换渠道清零」的盲区。

    用户实录：qwen → krea2 → qwen 轮着点，每条渠道的连画计数都被换渠道清零，
    SameChannelReleaseTest 那条规则永远攒不满；第 3 张（qwen 回来那张）提交时
    残留已经叠到内存 0.9GB，跑到一半假死（10-15 12:37 卡死现场）。全局阈值 2
    → 第 3 张提交前先整个重启。
    """

    def setUp(self):
        super().setUp()
        self.events = []

        def _restart():
            self.events.append("restart")
            return True

        def _free():
            self.events.append("free")

        def _submit(wf):
            self.events.append("submit")
            return "pid"

        for target, repl in (("_restart_comfy", _restart),
                             ("_report_and_free", _free),
                             ("_queue_prompt", _submit)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        # 屏蔽 2026-11-08 的「切进重渠道先重启」：本类测的是**不分渠道的累计
        # 计数**，那套按切换事件触发的重启会把 total_run 清零，混进来就测不准。
        # 新机制的用例在 HeavySwitchRestartTest。
        p = mock.patch.object(image_jobs, "_maybe_restart_for_heavy_switch",
                              lambda job: None)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_TOTAL", 2)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, skill):
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            image_jobs.enqueue("group", "9", {"1": {}}, skill)
            image_jobs._drain()

    def test_user_scenario_qwen_krea2_qwen(self):
        """用户报的卡死场景：第 3 张（qwen 回来那张）提交前必须先重启。"""
        self._run("qwen_image_v1")
        self._run("krea2-real")
        self.events.clear()
        self._run("qwen_image_v1")
        self.assertEqual(self.events, ["restart", "submit"])

    def test_switching_still_frees_when_total_not_due(self):
        """没攒满全局阈值时，换渠道照样 /free——两条规则各管各的。"""
        self._run("qwen_image_v1")          # total 0→1，冷启动无动作
        self._run("krea2-real")             # total 1→2，换渠道 free
        self.assertEqual(self.events, ["submit", "free", "submit"])

    def test_restart_covers_the_switch_free(self):
        """攒满时走重启就不再打换渠道的 /free——重启后一个模型都不在。"""
        self._run("qwen_image_v1")
        self._run("krea2-real")             # total 到 2
        self.events.clear()
        self._run("hd_3_soft")              # 换渠道，但全局先到点 → 只有 restart
        self.assertEqual(self.events, ["restart", "submit"])

    def test_cycle_every_third_across_channels(self):
        """节奏：第 3、6、9…张（不分渠道怎么换）提交前冷启动。"""
        for s in ("qwen_image_v1", "krea2-real", "hd_3_soft",
                  "qwen_image_v1", "krea2-real", "hd_3_soft"):
            self._run(s)
        # 6 张 = 6 次 submit + 第 3、6 张提交前各 1 次重启；没攒满时的换渠道
        # free 照打（第 2、4 张），重启路径里的换渠道 free 不打（第 5 张紧随
        # 第 3 张的重启、算新一轮，第 5→6 张之间 krea2→hd_3_soft 是真切换）
        self.assertEqual(
            self.events,
            ["submit",                       # 1 qwen   冷启动
             "free", "submit",               # 2 krea2  换渠道 free（total→2）
             "restart", "submit",            # 3 hd_3   全局到点，重启覆盖 free
             "free", "submit",               # 4 qwen   新一轮 total 1→2，换渠道 free
             "restart", "submit",            # 5 krea2  全局又到点
             "free", "submit"])              # 6 hd_3   新一轮 total 1→2，换渠道 free

    def test_restart_failure_falls_back_to_free(self):
        """重启被拒/没回来：退回打一发 /free，队列不能原地卡死。"""
        with mock.patch.object(image_jobs, "_restart_comfy",
                               return_value=False):
            self._run("qwen_image_v1")
            self._run("krea2-real")
            self.events.clear()
            self._run("qwen_image_v1")
        self.assertEqual(self.events, ["free", "submit"])

    def test_zero_disables_global(self):
        """0 = 关：行为完全回到「同渠道规则 + 换渠道 free」。"""
        with mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_TOTAL", 0):
            for s in ("qwen_image_v1", "krea2-real", "qwen_image_v1"):
                self._run(s)
        self.assertEqual(self.events,
                         ["submit", "free", "submit", "free", "submit"])


class HeavySwitchRestartTest(unittest.TestCase):
    """切进重渠道先重启一次 ComfyUI（2026-11-08 用户拍板）。

    按**渠道切换事件**判，不读显存/内存水位（那两张 CLEAN_START_* 表已被
    275 次采样否决、保持为空）。这里只盯「有没有调 _restart_comfy」，不跑进程。
    """

    def setUp(self):
        self.prev_last = image_jobs._COMFY.last_skill
        self.prev_gap = image_jobs._COMFY.last_restart_try
        self.calls = []
        # 2026-12-06 加了「冷却」和「显存够就不重启」两条闸，这里的默认前提是
        # 「很久没重启过 + 问不到显存」（= 保守，按老口径重启），单独测这两条
        # 闸的用例自己改。
        image_jobs._COMFY.last_restart_try = 0.0
        p0 = mock.patch.object(image_jobs, "_free_vram_gb", return_value=None)
        p0.start()
        self.addCleanup(p0.stop)

        def _restart():
            self.calls.append("restart")
            return True

        p = mock.patch.object(image_jobs, "_restart_comfy", _restart)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        image_jobs._COMFY.last_skill = self.prev_last
        image_jobs._COMFY.last_restart_try = self.prev_gap

    def _run(self, skill, prev):
        image_jobs._COMFY.last_skill = prev
        self.calls.clear()
        image_jobs._maybe_restart_for_heavy_switch(mock.Mock(skill=skill))
        # 真 process() 里紧随其后的 _maybe_release_for_switch 会把本次渠道记回
        # last_skill；补上这一步，才能验证「同一批漫画只触发一次」。
        image_jobs._COMFY.last_skill = skill
        return list(self.calls)

    def test_prefix_covers_the_whole_family(self):
        for s in ("krea2", "krea2-real", "qwen_image_v1", "qwen-hd",
                  "moss", "moss-light", "moss-qunyou", "moss8", "moss_page",
                  # 2026-12-06 按 peak_mb 实测扩列（见 HEAVY_SKILL_PREFIXES 注释）
                  "miao", "image_gen_v1",
                  "anima-real", "anima-line", "anima-2s"):
            self.assertTrue(image_jobs._is_heavy_skill(s), s)
        for s in ("sd", "silver", "hd_3_clear", "rs29", "nai", "", None):
            self.assertFalse(image_jobs._is_heavy_skill(s), s)

    def test_light_to_heavy_restarts(self):
        """用户原话场景：第一次 anima，第二次切到 MOSS / krea2 / qwen。"""
        for heavy in ("moss-qunyou", "krea2-real", "qwen_image_v1"):
            self.assertEqual(self._run(heavy, "anima-line"), ["restart"], heavy)

    def test_heavy_to_heavy_restarts_too(self):
        self.assertEqual(self._run("moss", "krea2-real"), ["restart"])

    def test_same_heavy_channel_only_restarts_once(self):
        """一批漫画十几格同渠道连画：只有切进来那一格重启。"""
        self.assertEqual(self._run("moss", "anima-line"), ["restart"])
        for _ in range(3):
            self.assertEqual(
                self._run("moss", image_jobs._COMFY.last_skill), [])

    def test_cold_start_needs_no_restart(self):
        """冷启动 / 刚重启完本身就是干净进程。"""
        self.assertEqual(self._run("moss", None), [])

    def test_light_to_light_never_restarts(self):
        """轻→轻两边都不沾重渠道，不重启（2026-11-14 口径）。

        2026-12-06 换掉原来的 `("sd", "anima-line")` 样例：anima-line 已按实测
        归到重渠道（均值 11488MB、76% 贴顶），现在两边都得挑真的轻渠道。
        """
        self.assertEqual(self._run("hd_3_clear", "silver"), [])

    def test_heavy_to_light_restarts(self):
        """重→轻也要重启：krea2 跑完切 silver，旧进程里还压着 krea2 权重。"""
        self.assertEqual(self._run("silver", "krea2-real"), ["restart"])
        self.assertEqual(self._run("anima-line", "moss"), ["restart"])

    def test_restart_refused_does_not_block_submit(self):
        """重启被漫画台占用挡下时只记日志，不抛、不阻断这一张。"""
        with mock.patch.object(image_jobs, "_restart_comfy", return_value=False):
            self.assertEqual(self._run("moss", "anima-line"), [])

    # ── 2026-12-06 蓝屏复盘后加的两条闸 ────────────────────────────────
    def test_recent_restart_suppresses_the_next_one(self):
        """两分钟内刚重启过就不再重启——当天 16 次强杀就是没有这条闸。"""
        image_jobs._COMFY.last_restart_try = time.time() - 30
        self.assertEqual(self._run("moss", "anima-line"), [])
        # 冷却过去了照旧重启
        image_jobs._COMFY.last_restart_try = (
            time.time() - image_jobs.HEAVY_SWITCH_RESTART_GAP - 1)
        self.assertEqual(self._run("moss", "anima-line"), ["restart"])

    def test_enough_free_vram_skips_the_restart(self):
        """显存还富裕就不重启（残留不脏，重启纯属白杀）。"""
        with mock.patch.object(image_jobs, "_free_vram_gb",
                               return_value=image_jobs.HEAVY_SWITCH_MIN_FREE_VRAM_GB + 1):
            self.assertEqual(self._run("moss", "anima-line"), [])
        # 差一点点就不够，重启
        with mock.patch.object(image_jobs, "_free_vram_gb",
                               return_value=image_jobs.HEAVY_SWITCH_MIN_FREE_VRAM_GB - 0.5):
            self.assertEqual(self._run("moss", "anima-line"), ["restart"])

    def test_qwen_has_a_higher_vram_threshold(self):
        """qwen 权重 10.5GB：8GB 余量够 moss 跑、不够 qwen 跑。"""
        with mock.patch.object(image_jobs, "_free_vram_gb", return_value=8.0):
            self.assertEqual(self._run("moss", "anima-line"), [])
            self.assertEqual(self._run("qwen_image_v1", "anima-line"), ["restart"])

    # ── 2026-12-10 归族：同族变体互切不重启 ───────────────────────────
    def test_same_family_variants_do_not_restart(self):
        """`anima-line ↔ anima-2s` 是同一族，不重启（用户原话「anima 渠道就是
        同一族的呀」）。

        现场代价：这两条被当成「换了渠道」，任务一交替就每张重启一次，
        12:33~12:59 半小时记了 14 次「已重启完成」，12:47 那次 reboot 撞上
        旧进程还在跑图，8188 的 listen socket 被打成 `WinError 64` 死掉。
        """
        for a, b in (("anima-2s", "anima-line"), ("anima-line", "anima-2s"),
                     ("anima-real", "anima-line"), ("anima-tags", "anima-2s")):
            self.assertEqual(self._run(a, b), [], "%s → %s 同族不该重启" % (b, a))

    def test_family_grouping_does_not_swallow_other_families(self):
        """归族只收 anima，别把别的渠道也顺手并进来。"""
        self.assertEqual(image_jobs._skill_family("anima-line"), "anima")
        self.assertEqual(image_jobs._skill_family("anima-2s"), "anima")
        for other in ("moss-qunyou", "krea2-real", "qwen_image_v1", "silver"):
            self.assertEqual(image_jobs._skill_family(other), other)


class _TickingClock:
    """每读一次往前走 step 秒——把轮询循环快速推到超时。"""

    def __init__(self, start=1000.0, step=10.0):
        self.t = start
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


class RestartOnLowRamTest(unittest.TestCase):
    """可用内存过低就重启 ComfyUI（走 Manager 的 /manager/reboot）。

    为什么必须是「重启」而不是「/free」：/free 只做
    model.to(offload_device)——把权重从显存搬到 CPU、**不删**，所以进程
    RSS 一个字节都不降（2026-09-27 实测 8025 → 8025 MB）。而 ComfyUI 的
    常驻内存每张图涨约 600MB、只涨不落。16GB 物理内存被挤干之后的症状是
    「卡」不是「崩」：GGUF 每次从磁盘重读（5.5s → 68s）、采样卡在 0/N 一百
    秒，最后被 IMAGE_GEN_TIMEOUT 掐掉。
    """

    def setUp(self):
        image_jobs._reset()
        # 水位必须钉死：默认值会被 .env 覆盖（本机 COMFY_MIN_FREE_RAM_GB=2.0），
        # 于是用例里的 1.5GB 不再「低于水位」，重启永远不触发——判定逻辑没坏，
        # 是这条用例在跟着环境走。钉成 3.0，跟 .env 无关。
        self._threshold(3.0)
        self.stat_calls = []
        self.reboot_calls = []
        # `_comfy_queue_idle`（2026-12-10）在「重启完成」判定里会多问一次
        # `/queue`；默认应答是空队列 = 真重启后的干净进程。要模拟「旧进程
        # 还在跑图」的用例自己改 `self.queue_payload`。
        self.queue_calls = []
        self.queue_payload = {"queue_running": [], "queue_pending": []}
        self.queue_error = None
        # `_restart_comfy` 探到「太快回来」时会转去进程级强杀。测试里绝不能
        # 让它真跑——那会 os.kill 掉本机 8188 上正在出图的 ComfyUI。
        p = mock.patch.object(image_jobs, "_force_restart_comfy",
                              mock.Mock(return_value=False))
        p.start()
        self.addCleanup(p.stop)

    def _patch(self, stats, reboot_status=200, clock=None, reboot_error=None):
        """装一个假的 requests + 假的 time。

        stats 是 /system_stats 的应答序列：数字 = 那一刻可用多少 GB，异常
        实例 = 那一刻连不上。序列用完就重复最后一项。
        reboot_error 用来模拟真实的重启应答——ComfyUI 是先 exit 再回包的，
        所以真机上拿到的是连接重置而不是 200。
        """
        seq = list(stats)
        box = {"i": 0}

        def _next_stats():
            idx = min(box["i"], len(seq) - 1)
            box["i"] += 1
            item = seq[idx]
            if isinstance(item, Exception):
                raise item
            resp = mock.Mock()
            resp.status_code = 200
            resp.raise_for_status = mock.Mock()
            resp.json = mock.Mock(
                return_value={"system": {"ram_free": item * 2 ** 30}})
            return resp

        def _get(url, timeout=None):
            if url.endswith("/system_stats"):
                self.stat_calls.append(url)
                return _next_stats()
            if url.endswith("/queue"):
                self.queue_calls.append(url)
                if self.queue_error is not None:
                    raise self.queue_error
                resp = mock.Mock()
                resp.status_code = 200
                resp.json = mock.Mock(return_value=self.queue_payload)
                return resp
            if url.endswith("/manager/reboot"):
                self.reboot_calls.append(url)
                if reboot_error is not None:
                    raise reboot_error
                resp = mock.Mock()
                resp.status_code = reboot_status
                return resp
            raise AssertionError("测试没预期的 URL：" + url)

        def _post(url, json=None, timeout=None):
            # 2026-12-06 起 `_manager_reboot` 先试 Manager 4.x 的
            # `POST /v2/manager/reboot`，404 才退回老的 GET。这里默认按「没有
            # v2」应答，让这批用例继续走原来那套 GET 断言；v2 自己那条路径
            # 由 `ManagerV2RebootTest` 单独测。
            if url.endswith("/v2/manager/reboot"):
                resp = mock.Mock()
                resp.status_code = 404
                return resp
            raise AssertionError("测试没预期的 URL：" + url)

        for name, repl in (("requests", mock.Mock(get=_get, post=_post)),
                           ("time", _FakeTime(clock))):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _threshold(self, gb):
        p = mock.patch.object(image_jobs, "COMFY_MIN_FREE_RAM_GB", gb)
        p.start()
        self.addCleanup(p.stop)

    def test_above_threshold_does_not_restart(self):
        self._patch([5.0])
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(self.reboot_calls, [])

    def test_below_threshold_restarts(self):
        """1.5GB = 本次事故的现场（实测 1.60GB 可用），必须重启。"""
        self._patch([1.5])
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(len(self.reboot_calls), 1)

    def test_exactly_at_threshold_does_not_restart(self):
        """等于水位不算「低于」——边界不能来回抖。"""
        self._patch([3.0])
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(self.reboot_calls, [])

    def test_zero_threshold_disables_the_feature(self):
        """0 = 关掉：连 /system_stats 都不该问。"""
        self._threshold(0)
        self._patch([0.5])
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(self.reboot_calls, [])
        self.assertEqual(self.stat_calls, [])

    def test_unreachable_stats_does_not_restart(self):
        """问不到内存数就别动手——ComfyUI 可能根本没开。"""
        self._patch([OSError("Connection refused")])
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(self.reboot_calls, [])

    def test_min_gap_blocks_a_second_restart(self):
        """连着两张都低于水位，只重启一次——不然就变成每张都重启。"""
        self._patch([1.5])
        image_jobs._maybe_restart_for_ram()
        image_jobs._maybe_restart_for_ram()
        self.assertEqual(len(self.reboot_calls), 1)

    def test_rejected_reboot_is_not_retried_on_every_image(self):
        """重启被拒（403）也算「试过了」。

        不记的话每张图都会再发一次请求、白等 3 秒、还刷一条警告。
        """
        self._patch([1.5], reboot_status=403)
        for _ in range(3):
            image_jobs._maybe_restart_for_ram()
        self.assertEqual(len(self.reboot_calls), 1)

    def test_restart_returns_true_when_comfyui_comes_back(self):
        """轮询到它回来就算成功——中间那几次连不上是正常的。"""
        self._patch([OSError("down"), OSError("down"), 6.0],
                    clock=_TickingClock())
        self.assertTrue(image_jobs._restart_comfy(timeout=120))

    def test_busy_queue_means_the_old_process_is_still_drawing(self):
        """端口回话 ≠ 换了个干净进程（2026-12-10 实录）。

        `reboot` 发出去时旧进程手上那张图还在跑（50.57 秒后才
        `Prompt executed`），而 `/system_stats` 是纯读内存的 handler、照样
        秒回 200 —— 13 秒就判「重启完成」，新实例随后抢 8188，旧实例的
        listen socket 被打成 `WinError 64`，端口死掉、8GB 显存焊住。
        """
        self.queue_payload = {"queue_running": [[0, "qwen", {}, {}, ["7"]]],
                              "queue_pending": []}
        self._patch([6.0], clock=_TickingClock())
        self.assertFalse(image_jobs._restart_comfy(timeout=30))
        self.assertTrue(self.queue_calls, "判完成之前必须先问一次 /queue")

    def test_pending_queue_also_blocks_the_judgement(self):
        """排队中也一样：新进程里不可能有排队。"""
        self.queue_payload = {"queue_running": [],
                              "queue_pending": [[1, "anima-2s", {}, {}, ["8"]]]}
        self._patch([6.0], clock=_TickingClock())
        self.assertFalse(image_jobs._restart_comfy(timeout=30))

    def test_unreachable_queue_is_not_ready(self):
        """`/queue` 答不上来也算没回来，宁可多等一轮。"""
        self.queue_error = OSError("Connection refused")
        self._patch([6.0], clock=_TickingClock())
        self.assertFalse(image_jobs._restart_comfy(timeout=30))

    def test_instant_come_back_is_treated_as_a_fake_restart(self):
        """「0 秒就重启好了」= 旧进程一步都没动（2026-10-24 现场）。

        `/manager/reboot` 和 `/system_stats` 都是 aiohttp 的 handler，event loop
        一被堵死，reboot 也回不了包；而 `/system_stats` 恰好还能答，于是这里 3 秒
        就判「重启完成」。真实重启 13~24 秒，所以只给 5 秒口子，低于它就转进程级强杀。
        """
        self._patch([6.0])          # clock 定值 → elapsed 恒为 0
        fake = mock.Mock(return_value=True)
        with mock.patch.object(image_jobs, "_force_restart_comfy", fake):
            self.assertTrue(image_jobs._restart_comfy(timeout=120))
        fake.assert_called_once()

    def test_restart_returns_false_when_it_never_comes_back(self):
        """一直连不上就放弃返回 False，不能在这儿无限等。"""
        self._patch([OSError("down")], clock=_TickingClock())
        self.assertFalse(image_jobs._restart_comfy(timeout=30))

    def test_rejected_restart_returns_false_without_waiting(self):
        self._patch([5.0], reboot_status=403)
        self.assertFalse(image_jobs._restart_comfy(timeout=120))
        self.assertEqual(self.stat_calls, [])       # 没轮询，直接放弃

    def test_connection_reset_on_reboot_still_counts_as_restarting(self):
        """实测：ComfyUI 是**先 exit 再回包**的。

        客户端拿到的是 `ConnectionResetError`（10054），不是 200。这不能当
        失败——否则它真在重启时我们却判定失败、不等它回来，下一张图就撞上
        「ComfyUI 没在线」那句话，白等一场。
        """
        self._patch([OSError("down"), 6.0],
                    reboot_error=ConnectionResetError(10054, "reset"),
                    clock=_TickingClock())
        self.assertTrue(image_jobs._restart_comfy(timeout=120))

    def test_connection_reset_then_never_back_still_returns_false(self):
        """连接重置只说明「请求发出去了」，不代表一定会回来。"""
        self._patch([OSError("down")],
                    reboot_error=ConnectionResetError(10054, "reset"),
                    clock=_TickingClock())
        self.assertFalse(image_jobs._restart_comfy(timeout=30))

    def test_restart_clears_the_remembered_channel(self):
        """重启后 ComfyUI 里一个模型都没有了，别以为上个渠道还是热的。"""
        image_jobs._COMFY.last_skill = "hd_3_soft"
        self._patch([6.0], clock=_TickingClock())
        self.assertTrue(image_jobs._restart_comfy(timeout=120))
        self.assertIsNone(image_jobs._COMFY.last_skill)

    def _drive_worker(self, chan):
        """跑一个 worker 线程，记录它按什么顺序调了哪些步骤（跑完一张就退）。

        `_take` 第二次被调就抛 SystemExit 让线程干净退出——不然它会在
        `chan.wake.wait(1)` 上一直转。
        """
        calls = []
        job = mock.Mock()

        def _take(c):
            if calls.count("take"):
                raise SystemExit
            calls.append("take")
            return job

        for name, repl in (("_take", _take),
                           ("process", lambda j: calls.append("process")),
                           ("_finish", lambda j: calls.append("finish")),
                           ("_maybe_restart_for_ram",
                            lambda: calls.append("ram"))):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

        t = threading.Thread(target=image_jobs._worker, args=(chan,),
                             daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "worker 没按预期退出")
        return calls

    def test_worker_checks_ram_after_every_job(self):
        """本地 worker 必须在每张跑完之后看一眼内存。

        没有这条，_maybe_restart_for_ram 就是个没人调用的死函数——而它失效
        的方式是静默的：照常出图，只是内存一路涨到卡死。
        """
        self.assertEqual(self._drive_worker(image_jobs._COMFY),
                         ["take", "process", "finish", "ram"])

    def test_cloud_worker_never_touches_comfyui_memory(self):
        """云端通道跑完一张**不去看** ComfyUI 的内存水位。

        守的是 `_worker` 里那句 `if not chan.local: continue`：少了它，NAI
        每出一张图都会去探一次 ComfyUI 的内存，内存偏低时甚至会在一个只跑
        云端的机器上无端触发重启。
        """
        self.assertEqual(self._drive_worker(image_jobs._NAI),
                         ["take", "process", "finish"])


class ManagerRebootEndpointTest(unittest.TestCase):
    """`_manager_reboot` 该打哪个接口（2026-12-06）。

    ComfyUI 0.43 的 `--enable-manager` 开后，内核内置集成只注册
    `POST /v2/manager/reboot`，而且 handler 第一句就是 `reject_non_json_post`
    —— 不带 JSON body 会直接 400。老版本装成 custom node 时才是
    `GET /manager/reboot`。两个都得试，否则还是会掉回 taskkill。
    """

    def _patch(self, post_status=200, post_exc=None, get_status=200):
        self.posted = []
        self.got = []

        def _post(url, json=None, timeout=None):
            self.posted.append((url, json))
            if post_exc is not None:
                raise post_exc
            resp = mock.Mock()
            resp.status_code = post_status
            return resp

        def _get(url, timeout=None):
            self.got.append(url)
            resp = mock.Mock()
            resp.status_code = get_status
            return resp

        p = mock.patch.object(image_jobs, "requests",
                              mock.Mock(post=_post, get=_get))
        p.start()
        self.addCleanup(p.stop)

    def test_v2_post_is_tried_first_with_a_json_body(self):
        self._patch(post_status=200)
        self.assertEqual(image_jobs._manager_reboot(), 200)
        self.assertEqual(len(self.posted), 1)
        self.assertTrue(self.posted[0][0].endswith("/v2/manager/reboot"))
        self.assertEqual(self.posted[0][1], {})   # 空 dict 也必须是 JSON body
        self.assertEqual(self.got, [])            # 命中了就别再打老接口

    def test_falls_back_to_the_legacy_get(self):
        self._patch(post_status=404, get_status=200)
        self.assertEqual(image_jobs._manager_reboot(), 200)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(len(self.got), 1)
        self.assertTrue(self.got[0].endswith("/manager/reboot"))

    def test_both_missing_returns_404(self):
        self._patch(post_status=404, get_status=404)
        self.assertEqual(image_jobs._manager_reboot(), 404)

    def test_connection_reset_means_it_restarted(self):
        """`os.execv` 会掐断连接——那是「已经发出去了」，不是失败。"""
        self._patch(post_exc=ConnectionResetError(10054, "reset"))
        self.assertIsNone(image_jobs._manager_reboot())
        self.assertEqual(self.got, [])


class ReleaseOnLowVramTest(unittest.TestCase):
    """显存低于水位就先 /free 再提交（2026-09-27 加）。

    针对的场景：ComfyUI **从不把上一个任务清干净**——日志里那句
    `Unloaded partially: 2896.25 MB freed, 1591.04 MB remains loaded` 就是
    证据，残留 1.6~2.1GB 会一路叠上去。动漫渠道（现默认 hd_3_clear，峰值约 5.4GB）扛得住，但 qwen
    一张就要 11.1GB / 11.94GB，连画第三张就触发 nvlddmkm 153、进程消失
    （16:09 成 / 16:12 成 / 16:14 崩）。

    「换渠道先 /free」那条规则管不到「同渠道连画」，所以补这一条。
    """

    def setUp(self):
        image_jobs._reset()
        self.free_calls = []
        self.posts = []

    def _patch(self, vram):
        """vram = _free_vram_gb 的返回值（None 表示问不到）。"""
        def _fake_free():
            self.free_calls.append(vram)
            return vram

        def _post(url, json=None, timeout=None):
            self.posts.append(url)
            return mock.Mock(status_code=200)

        def _get(url, timeout=None):
            resp = mock.Mock()
            resp.json = lambda: {"devices": [{}], "system": {}}
            return resp

        for name, repl in (("_free_vram_gb", _fake_free),
                           ("requests", mock.Mock(get=_get, post=_post))):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _threshold(self, gb):
        p = mock.patch.object(image_jobs, "COMFY_MIN_FREE_VRAM_GB", gb)
        p.start()
        self.addCleanup(p.stop)

    def test_above_threshold_does_not_free(self):
        """动漫渠道跑完还剩约 5.5GB——不该动它，模型保持热的。"""
        self._patch(8.0)
        self._threshold(5.0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [])

    def test_below_threshold_frees(self):
        """qwen 跑完只剩约 0.8GB——下一张必须先清。"""
        self._patch(0.8)
        self._threshold(5.0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [image_jobs.COMFYUI_URL + "/free"])

    def test_exactly_at_threshold_does_not_free(self):
        """判据是「低于」水位才动手，等于水位不算。"""
        self._patch(5.0)
        self._threshold(5.0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [])

    def test_threshold_is_the_vram_knob_not_the_ram_one(self):
        """读的必须是显存水位，不是内存水位——两个水位名字只差一个词。

        把内存水位钉到 1.0、显存水位定成 8.0、显存剩 5.0：正确实现该清
        （5.0 < 8.0），读错配置的话 5.0 >= 1.0 就漏过去了。这条专门用来
        区分「读了哪个配置」——别的测试区分不出来，顶部那个「关掉」的早退
        会先把它们挡住。
        """
        self._patch(5.0)
        self._threshold(8.0)
        p = mock.patch.object(image_jobs, "COMFY_MIN_FREE_RAM_GB", 1.0)
        p.start()
        self.addCleanup(p.stop)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [image_jobs.COMFYUI_URL + "/free"])

    def test_zero_threshold_disables_the_feature(self):
        self._patch(0.1)
        self._threshold(0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [])

    def test_disabled_does_not_even_query(self):
        """关掉时连查都不该查——省一次没用的 HTTP。"""
        self._patch(0.1)
        self._threshold(0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.free_calls, [])

    def test_unreachable_stats_does_not_free(self):
        """问不到就什么都别做——宁可照常提交，也别拿猜的水位瞎清。"""
        self._patch(None)
        self._threshold(5.0)
        image_jobs._maybe_release_for_low_vram()
        self.assertEqual(self.posts, [])

    def test_process_frees_before_submitting(self):
        """调用点必须在提交**之前**——顺序反了就等于没清。"""
        self._threshold(5.0)
        order = []

        def _spy():
            order.append("free")

        def _queue(workflow):
            order.append("submit")
            raise RuntimeError("提交失败，后面不用跑")

        for name, repl in (("_maybe_release_for_low_vram", _spy),
                           ("_queue_prompt", _queue),
                           ("_notice", lambda job, stage="submit": None)):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

        image_jobs.process(image_jobs.Job("private", "1", {}, None))
        self.assertEqual(order, ["free", "submit"])


class DisabledChannelTest(unittest.TestCase):
    """停用渠道的硬闸：模型点名也没用，而且一步都不该碰 ComfyUI。

    这是**机制**用例：每个都显式把某个渠道塞进 `DISABLED_IMAGE_SKILLS` 再验，
    所以跟「现在有没有渠道真被停用」无关。

    为什么需要这道闸：光靠「不进 skills 白名单」挡不住——白名单只管提示词里
    列不列，模型记得这个名字照样能把 skill 传进来。停用必须落在代码里。

    ⚠️ 2026-10-01 用户拍板**全部解封**，`DISABLED_IMAGE_SKILLS` 已清空
    （qwen_image_v1 与 krea2 都放开）。所以本类里的 krea2 只是**举例用的名字**，
    不代表它真的停用——真配置的状态由 `test_real_config_disables_nothing` 钉。
    """

    def setUp(self):
        image_jobs._reset()
        self.comfy = mock.Mock(return_value=True)
        self.load = mock.Mock(return_value={"workflow": {"1": {}}})
        for target, repl in (("comfy_alive", self.comfy),
                             ("_ensure_worker", lambda: None),
                             ("_send_image", mock.Mock()),
                             ("_send_text", mock.Mock()),
                             ("_free_vram_gb", lambda: None)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        for target, repl in (("load_skill", self.load),
                             ("_qq_gate", mock.Mock(return_value=None)),
                             ("is_cancelled", mock.Mock(return_value=False))):
            p = mock.patch.object(generate_image, target, repl)
            p.start()
            self.addCleanup(p.stop)

    def _disabled(self, names):
        """换掉停用清单——不 patch 就得改真配置才能测「恢复」那条。"""
        p = mock.patch.object(generate_image, "DISABLED_IMAGE_SKILLS", names)
        p.start()
        self.addCleanup(p.stop)

    def _call(self, **kw):
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "9")):
            return generate_image.tool["function"](**kw)

    def test_named_krea2_is_refused(self):
        self._disabled(["krea2"])
        out = self._call(prompt="a cat", skill="krea2")
        self.assertIn("停用", out)
        self.assertFalse(self.comfy.called)     # 一步都没碰 ComfyUI
        self.assertFalse(self.load.called)      # 连 skill 都没去读

    def test_i2i_without_naming_a_channel_lands_on_a_capable_default(self):
        """只给 source_image 不给 skill：落默认渠道 silver，而它**能**垫图。

        口径 2026-10-10 翻转。在此之前这里断言的是「默认渠道拒收」——当时 silver
        没有骨架。现在 silver 进了锁构图组（`_I2I_LLLITE_SKILLS`），所以
        「引用图 + 不点名渠道」要一路走到 ComfyUI 探活，而不是当场报错。
        """
        self._disabled([])
        self.load.return_value = {
            "workflow": {"9": {"class_type": "EmptyLatentImage",
                               "inputs": {"width": 1024, "height": 1536}}},
            "path": os.path.join("skills", "silver")}
        with mock.patch.object(generate_image, "load_workflow",
                               lambda p: {"43": {"class_type": "LoadImage",
                                                 "inputs": {"image":
                                                            "__SOURCE_IMAGE__"}}}), \
                mock.patch.object(generate_image.comfy_src, "resolve",
                                  lambda spec: (b"RAW", "引用的那张图")), \
                mock.patch.object(generate_image.comfy_src, "fit",
                                  lambda raw, max_side=None: (b"FIT",
                                                              (1024, 1536))), \
                mock.patch.object(generate_image.comfy_src, "upload",
                                  lambda raw: "i2isrc_x.png"):
            out = self._call(prompt="把衣服换成红色", source_image="1")
        self.assertNotIn("不支持图生图", out)
        self.assertIn("任务已提交", out)
        self.assertTrue(self.comfy.called)      # 走到底了：探活过 ComfyUI

    def test_i2i_source_is_scaled_to_the_channel_canvas(self):
        """点名会垫图的渠道时，源图按**本档画布的长边**缩，不是 comfy_src 的 1216。

        图生图的出图尺寸就是这一步缩出来的尺寸再乘二段放大倍率，缩错了高清档
        就名不副实。

        ⚠️ 用的 `anima_clear` 是 2026-10-07 **下架**的渠道：目录还在、`load_skill`
        照样能加载（屏蔽只挡 `list_skills()`），所以这条照旧成立——它钉的是
        「按画布缩」这个机制，不是「这个渠道还能被点名」。
        """
        self._disabled([])
        self.load.return_value = {
            "workflow": {"9": {"class_type": "EmptyLatentImage",
                               "inputs": {"width": 728, "height": 1024}}},
            "path": os.path.join("skills", "anima_clear")}
        seen = {}

        def fake_fit(raw, max_side=None):
            seen["max_side"] = max_side
            return b"FIT", (728, 1024)

        with mock.patch.object(generate_image, "load_workflow",
                               lambda p: {"30": {"class_type": "LoadImage"}}), \
                mock.patch.object(generate_image.comfy_src, "resolve",
                                  lambda spec: (b"RAW", "引用的那张图")), \
                mock.patch.object(generate_image.comfy_src, "fit", fake_fit), \
                mock.patch.object(generate_image.comfy_src, "upload",
                                  lambda raw: "i2isrc_x.png"):
            out = self._call(prompt="把衣服换成红色", skill="anima_clear",
                             source_image="1")

        self.assertIn("任务已提交", out)
        self.assertEqual(seen["max_side"], 1024)     # 728×1024 画布的长边
        self.assertTrue(self.comfy.called)           # 走到底了：探活过 ComfyUI

    def test_i2i_is_refused_on_a_channel_without_a_skeleton(self):
        """没有骨架的渠道（`nffa`）不给图生图：点名也一样拒，一步都不碰 ComfyUI。

        样例 2026-10-10 从 `hd_3_clear` 换成 `nffa`——三档现在有锁构图骨架了。
        """
        self._disabled([])
        out = self._call(prompt="把衣服换成红色", skill="nffa",
                         source_image="1")
        self.assertIn("不支持图生图", out)
        self.assertFalse(self.comfy.called)

    def test_refusal_tells_the_model_what_to_do(self):
        """拒收不能只说「不行」——模型得知道下一步该干嘛，否则它会开始编。"""
        self._disabled(["krea2"])
        out = self._call(prompt="a cat", skill="krea2")
        # 给出可用的替代——用常量而不是字面量，免得换默认渠道时又漏一条
        from app.tools.normal.generate_image import T2I_DEFAULT_SKILL
        self.assertIn(T2I_DEFAULT_SKILL, out)
        self.assertIn("别跟对方提", out)          # 别把渠道名甩给用户

    def test_other_channels_are_untouched(self):
        """闸只挡停用的那个，别的渠道照常走。"""
        self._disabled(["krea2"])
        out = self._call(prompt="a cat", skill="hd_3_soft")
        self.assertNotIn("停用", out)
        self.assertTrue(self.comfy.called)      # 正常路径照旧会探活

    def test_empty_list_re_enables_it(self):
        """开关清空就恢复——证明这是配置项，不是写死的判断。"""
        self._disabled([])
        out = self._call(prompt="a cat", skill="krea2")
        self.assertNotIn("停用", out)
        self.assertTrue(self.comfy.called)

    def test_real_config_disables_nothing(self):
        """真配置里**没有任何渠道被停用**——2026-10-01 用户拍板全部解封。

        这条以前钉的是「qwen + krea2 必须停用」。用户解封后反过来钉：列表必须
        是空的，免得哪天有人（或某个残留的 .env）又悄悄把渠道关掉、让用户点名的
        渠道莫名其妙画不出来。
        """
        from app.config import DISABLED_IMAGE_SKILLS
        self.assertEqual(list(DISABLED_IMAGE_SKILLS), [])

    def test_real_config_keeps_the_runnable_channels(self):
        """四个动漫渠道是**能跑**的渠道，绝不能被误列进停用清单
        （那样就一张图都画不出了）。"""
        from app.config import DISABLED_IMAGE_SKILLS
        for name in ("hd_3_soft", "hd_3_gloss", "hd_3_curvy", "hd_3_clear"):
            self.assertNotIn(name, DISABLED_IMAGE_SKILLS, name)


class QqWhitelistTest(unittest.TestCase):
    """QQ 白名单要**精确**：只放它该用的渠道，别的一律看不见。

    白名单不列出 = 模型想不起来，这比「调用时被拒」更早一层；两件事都要做
    —— 09-27 已经吃过一次（光靠白名单挡不住模型传参，所以停用还得有代码闸，
    见 DisabledChannelTest）。

    ⚠️ 2026-10-01 起 `DISABLED_IMAGE_SKILLS` 已清空，所以这里测的**不再是
    「停用渠道」**，而是「QQ 本身提不提供哪些渠道」。同日用户拍板把
    `image_gen_v1`（SD）与 `krea2` 也放给 QQ——它们以前只在 `agents/draw` 里。
    2026-10-02 又放了新上的 `nffa`。
    2026-10-07 动漫族缩到一档（三档）：`anima_*` / `hd_fast_*` / `hd_2_*` 这 12 个
    目录仍在盘上、`load_skill` 照样能加载（i2i 重绘骨架要用），但被
    `app/skills.ARCHIVED_SKILLS` 屏蔽——`list_skills()` 不再吐、白名单也不放。
    现在 QQ 侧的隐藏项 = **那 12 个被屏蔽的旧档** + 已归档的老名字 + 画图助手
    专用 / 未上线的那几个。
    """

    # QQ 提供的：4 个动漫渠道（4 画风 × 1 尺寸档，只剩三档）+ qwen + SD + nffa
    # + 2026-10-08 按风格 LoRA 拆出来的 krea2 系 5 条（通用 `krea2` 已下架）。
    VISIBLE = tuple("hd_3_" + style
                    for style in ("clear", "soft", "gloss", "curvy")) + (
                        "qwen_image_v1", "image_gen_v1", "nffa",
                        "krea2-yoneyama", "krea2-rella", "krea2-asianmix",
                        "krea2-anime2real", "krea2-coscandid")
    # QQ 不提供的：2026-10-07 屏蔽的 12 个旧档 + 已归档的老名字（含通用 krea2）
    # + draw 专用 / 未上线
    HIDDEN = tuple("%s_%s" % (tier, style)
                   for tier in ("anima", "hd_fast", "hd_2")
                   for style in ("clear", "soft", "gloss", "curvy")) + (
        "anima", "anima_2", "anima_realskin", "krea2",
        "image_gen_v1_hires", "nsfw_pose_gen", "pose_library")

    def test_qq_whitelist_matches_the_offered_channels(self):
        from app.core import agents
        from app.core import agents as agent_store
        for name in self.VISIBLE:
            self.assertTrue(agents.allows_skill("qq", name), name)
        for name in self.HIDDEN:
            self.assertFalse(agents.allows_skill("qq", name), name)

    def test_qq_skill_list_only_advertises_the_offered_channels(self):
        from app.features.chat.agent_prompt import _build_skill_list
        block = _build_skill_list("qq")
        for name in self.VISIBLE:
            self.assertIn("**" + name + "**", block, name)
        for name in self.HIDDEN:
            self.assertNotIn("**" + name + "**", block, name)

    def test_description_no_longer_calls_krea2_disabled(self):
        """krea2 解封后，描述里不能再写「已停用 / 不要传」这种话——
        它现在是**备选渠道**，只在用户点名时才用。"""
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        self.assertNotIn("已停用", desc)
        self.assertNotIn("不要传 skill=krea2", desc)
        self.assertIn("krea2", desc)
        # qwen 依旧可用，尺寸也还写着（2026-10-03 起文生图是 1024×1536）
        self.assertIn("qwen_image_v1", desc)
        self.assertIn("1024×1536", desc)

    def test_description_teaches_when_to_use_nffa(self):
        """新渠道必须**带着用法**进描述（2026-10-02 的规矩：加能力不写模型
        看得见的用法 = 白加）。这里钉三件最容易说错的事：只在点名时用、
        提示词全自己写（不拼画风前缀）、不支持垫图。"""
        from app.tools.normal.generate_image import tool
        desc = tool["description"]
        self.assertIn("nffa", desc)
        self.assertIn("1024×1536", desc)
        self.assertIn("不拼画风前缀", desc)
        self.assertIn("不支持垫图", desc)
        # 参数枚举里也得有它，否则模型传值会被当成非法
        self.assertIn("nffa", tool["parameters"]["properties"]["skill"]["description"])


class CleanStartTest(_Base):
    """「开跑前先要一个干净的 ComfyUI」（2026-09-27 加，见
    image_jobs.CLEAN_START_SKILLS）。

    ## 2026-09-30：这张清单被清空了，这些用例改成守「它必须保持惰性」

    原先 `CLEAN_START_SKILLS = {"anima_2": 6.0}`——理由是「两段采样要摊开
    5.4GB，而脏状态只剩 5.5GB，余量太薄」。**这个理由站不住脚**：

      * 09-30 的 comfyui_8188.log 里，那套两段（10+5）工作流在**同一个脏进程**
        上连跑 8 次全成（10.7~11.7 秒），最密两张只隔 1 秒——ComfyUI 自己的
        DynamicVRAM 会在两段之间换出不需要的权重，峰值并没有真叠到 5.4GB。
      * 真正崩过的那次（01:57:30 CUDA error）跑的是**旧的单段 15 步**，跟两段
        采样没有因果关系。
      * 代价却是实的：这个门槛在一天里白重启了 **23 次** ComfyUI。

    而它现在更危险——两段那套已经是**全部四个动漫渠道**（默认 `hd_3_clear`）。
    要是把 6.0 顺手挪到它们头上，每张默认图都要先重启一次（60~90 秒），
    比原来的 bug 更糟。

    所以下面测的是**反过来的性质**：机制留着（改 `{}` 即可重现），但对包括
    `hd_3_soft` 在内的任何渠道都不再触发重启。
    """

    def setUp(self):
        super().setUp()
        self.restarts = []
        p = mock.patch.object(image_jobs, "_restart_comfy",
                              lambda *a, **k: self.restarts.append(True) or True)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, skill, vram):
        """跑一张 skill 渠道的图；vram = 提交前 ComfyUI 报的空闲显存。"""
        p = mock.patch.object(image_jobs, "_free_vram_gb", lambda: vram)
        p.start()
        self.addCleanup(p.stop)
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry):
            self._enqueue(skill=skill)
            image_jobs._drain()

    def test_no_channel_is_registered_for_a_clean_start(self):
        """**核心不变量**：清单必须是空的。

        页面上写 `{"hd_3_soft": 6.0}` 这类「为两段采样预备重启」的配置一律判红——
        那会让默认渠道每张图都白等一分钟。
        """
        self.assertEqual(image_jobs.CLEAN_START_SKILLS, {})

    def test_default_channel_never_restarts_even_on_a_dirty_state(self):
        """hd_3_soft 撞上脏状态（5.6GB）也不重启——它就是两段采样那条，实测够用。"""
        self._run("hd_3_soft", 5.6)
        self.assertEqual(self.restarts, [])
        self.assertEqual(len(self.sent_images), 1)

    def test_default_channel_never_restarts_on_a_critical_state(self):
        """哪怕显存低到 0.5GB 也不为它重启——低水位由 `/free` 那道闸管
        （COMFY_MIN_FREE_VRAM_GB），跟「预备重启」不是一回事。"""
        self._run("hd_3_soft", 0.5)
        self.assertEqual(self.restarts, [])

    def test_unknown_vram_does_not_restart(self):
        """显存问不到就别折腾：那种情况 ComfyUI 多半已经不在了，重启请求
        同样发不出去——照常提交，让 _notice 去说「ComfyUI 没在线」。"""
        self._run("hd_3_soft", None)
        self.assertEqual(self.restarts, [])
        self.assertEqual(len(self.sent_images), 1)


class NaiCloudTest(_Base):
    """NAI 云端分支：完全不碰 ComfyUI，图由 NovelAI 出，worker 发回原群。"""

    def setUp(self):
        super().setUp()
        # 审核开关读的是 settings.json（热路径），拨到临时目录：否则本机
        # agents/qq/settings.json 里 image_audit_groups=true 会让这些用例
        # 走真审核，假路径读图失败 → fail-closed 拦下 → 断言全崩。
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(agents, "AGENTS_DIR",
                              os.path.join(self.tmp.name, "agents"))
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)
        self.nai_calls = []
        self.nai_wide = []          # 每次调用带的 wide 标志（渠道横竖）

        def fake_generate(prompt, wide=False, timeout=None):
            self.nai_calls.append(prompt)
            self.nai_wide.append(wide)
            return b"PNGDATA"

        p = mock.patch.object(nai, "generate", fake_generate)
        p.start()
        self.addCleanup(p.stop)
        self.nai_sent = []          # qq_api.send_image 捕获（cloud 分支走这条）
        p = mock.patch.object(qq_api, "send_image",
                             lambda t, tid, path: self.nai_sent.append(
                                 (t, tid, path)))
        p.start()
        self.addCleanup(p.stop)
        # save_bytes 会真写盘；这里替成固定路径，测试保持密闭（不落真实文件）。
        p = mock.patch.object(image_out, "save_bytes",
                             lambda data, ext="png", stem="img": "/fake/nai.png")
        p.start()
        self.addCleanup(p.stop)

    def test_nai_sends_without_comfyui(self):
        """一张 nai：调用 NAI、写盘、发回群；ComfyUI 一点没碰。"""
        self._enqueue(("group", "9"), wf="a cat prompt", skill="nai")
        image_jobs._drain()
        self.assertEqual(self.nai_calls, ["a cat prompt"])
        self.assertEqual(self.nai_wide, [False])    # 竖版渠道
        self.assertEqual(len(self.nai_sent), 1)
        # ComfyUI 那条发图 / 提交路径都没走
        self.assertEqual(len(self.sent_images), 0)
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_nai_wide_asks_for_landscape(self):
        """`nai_wide` 渠道：还是同一套云端分支，只是让 NAI 出横版。"""
        self._enqueue(("group", "9"), wf="a wide cat", skill="nai_wide")
        image_jobs._drain()
        self.assertEqual(self.nai_calls, ["a wide cat"])
        self.assertEqual(self.nai_wide, [True])
        self.assertEqual(len(self.nai_sent), 1)
        self.assertEqual(len(self.sent_images), 0)
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_nai_depth_counts_both_orientations(self):
        """状态栏的 nai 队列数把横竖两个渠道一起算（问的是「忙不忙」）。"""
        self._enqueue(("group", "9"), wf="x", skill="nai")
        self._enqueue(("group", "9"), wf="y", skill="nai_wide")
        running, pending = image_jobs.nai_depth()
        self.assertEqual(running + pending, 2)
        image_jobs._drain()
        self.assertEqual(image_jobs.nai_depth(), (0, 0))

    def test_nai_failure_notifies_not_sends(self):
        """NAI 调用挂了：发一句说明，但不发图、不假装成功。"""
        p = mock.patch.object(nai, "generate",
                             mock.Mock(side_effect=RuntimeError("NAI 挂了")))
        p.start()
        self.addCleanup(p.stop)
        self._enqueue(("group", "9"), wf="x", skill="nai")
        image_jobs._drain()
        self.assertEqual(len(self.nai_sent), 0)
        self.assertTrue(any("NAI" in t for _, _, t in self.sent_texts))

    def test_nai_blocked_by_audit_sends_nothing(self):
        """审核拦下 NAI 的图：不发图、不报错（提示由 image_audit 自己回）。"""
        from app.features.image import audit as image_audit
        with mock.patch.object(image_audit, "allow_send", return_value=False):
            self._enqueue(("group", "9"), wf="x", skill="nai")
            image_jobs._drain()
        self.assertEqual(len(self.nai_sent), 0)
        self.assertEqual(self.sent_texts, [])


class NaiRoutingTest(unittest.TestCase):
    """generate_image：skill=nai 的分流 + 开关判定（不动 ComfyUI）。"""

    def setUp(self):
        for target, repl in (("_qq_gate", mock.Mock(return_value=None)),
                             ("is_cancelled", mock.Mock(return_value=False))):
            p = mock.patch.object(generate_image, target, repl)
            p.start()
            self.addCleanup(p.stop)
        for target, repl in (("_send_image", mock.Mock()),
                             ("_send_text", mock.Mock()),
                             ("_ensure_worker", lambda: None),
                             ("comfy_alive", mock.Mock(return_value=True)),
                             ("_free_vram_gb", lambda: None),
                             ("_wait_comfy_idle", lambda timeout=90: True)):
            p = mock.patch.object(image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(image_jobs.Job, "wait",
                             lambda self, poll=2: self.entry)
        p.start()
        self.addCleanup(p.stop)

    def _call(self, skill, ctx, nai_ok=True, nai_reason=""):
        with mock.patch.object(agents, "nai_allowed",
                               return_value=(nai_ok, nai_reason)), \
                mock.patch.object(qq_api, "current_context", return_value=ctx), \
                mock.patch.object(image_jobs, "enqueue",
                                 return_value=(mock.Mock(done=mock.Mock()),
                                               None)) as eq, \
                mock.patch.object(image_jobs, "ahead_of", return_value=0):
            out = generate_image.tool["function"]("a cat", skill=skill)
            return out, eq

    def test_nai_refused_when_not_allowed(self):
        out, eq = self._call("nai", ("group", "9"), nai_ok=False,
                            nai_reason="本群未开通 NAI")
        self.assertIn("本群未开通 NAI", out)
        self.assertFalse(eq.called)              # 没入队

    def test_nai_enqueues_when_allowed(self):
        out, eq = self._call("nai", ("group", "9"), nai_ok=True)
        self.assertIn("任务已提交", out)
        self.assertTrue(eq.called)
        _, kwargs = eq.call_args
        self.assertEqual(kwargs.get("skill"), "nai")

    def test_nai_wide_enqueues_with_its_own_name(self):
        """横版渠道进同一个云端分支，但 job.skill 要保留自己的渠道名
        （worker 靠它决定文生图的横竖）。"""
        out, eq = self._call("nai_wide", ("group", "9"), nai_ok=True)
        self.assertIn("任务已提交", out)
        self.assertTrue(eq.called)
        _, kwargs = eq.call_args
        self.assertEqual(kwargs.get("skill"), "nai_wide")

    def test_nai_wide_refused_when_not_allowed(self):
        """横竖共用同一套闸：没开通的群传 nai_wide 也不画。"""
        out, eq = self._call("nai_wide", ("group", "9"), nai_ok=False,
                             nai_reason="本群未开通 NAI")
        self.assertIn("本群未开通 NAI", out)
        self.assertFalse(eq.called)

    def test_nai_web_refused(self):
        out, eq = self._call("nai", (None, None), nai_ok=True)
        self.assertIn("仅支持 QQ", out)
        self.assertFalse(eq.called)

    def test_description_still_a_string(self):
        # 改 description 容易把隐式字符串拼接弄成 tuple（见模块注释）。
        # 2026-09-30：`description_overrides` 删了（角色底模机制下线），
        # 两端共用同一份 description，所以这里只验它本身。
        self.assertIsInstance(generate_image.tool["description"], str)
        self.assertIn("nai", generate_image.tool["description"])
        # 横版渠道也必须写进描述，否则模型永远不知道有这么个选择
        self.assertIn("nai_wide", generate_image.tool["description"])
        self.assertIn("nai_wide", generate_image.tool["parameters"]
                      ["properties"]["skill"]["description"])


class RecentOutcomesTest(_Base):
    """生图回执：模型提交之后就再也收不到消息，全靠 recent_line 知道结果。

    这是 2026-09-29 用户提的「AI 老是说要重新帮忙跑图」的正面修法——回执必须
    真反映「出没出图」，也必须只报本会话的，否则模型会拿别群的图串台。
    """

    def _entry(self, names=("a.png",)):
        return {"outputs": {"9": {"images": [{"filename": n} for n in names]}}}

    def test_success_recorded_and_rendered(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue(skill="hd_3_soft")
            image_jobs._drain()
        line = image_jobs.recent_line("group", "9")
        self.assertIn("已完成：", line)
        self.assertIn("已出图（hd_3_soft）", line)
        # 带完成时刻：模型要能分清「刚才那张」和「很久以前那张」
        self.assertRegex(line, r"\d\d:\d\d 已出图")
        # 明说「没列出来的 = 还没提交」——这是「AI 撒谎」的正面修法
        self.assertIn("还没提交", line)
        # 旧措辞「别再问要不要重画」会把「对方说没看到 → 该重跑」堵死
        self.assertNotIn("别再问", line)
        self.assertIn("重跑", line)

    def test_failure_recorded_with_reason(self):
        with mock.patch.object(image_jobs, "wait_done",
                               side_effect=TimeoutError("超时")), \
                mock.patch.object(image_jobs, "requests",
                                  mock.Mock(post=lambda *a, **k: None)):
            self._enqueue(skill="hd_3_soft")
            image_jobs._drain()
        line = image_jobs.recent_line("group", "9")
        self.assertIn("失败（hd_3_soft：超时）", line)

    def test_only_the_last_three_and_newest_is_last(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            for _ in range(4):
                self._enqueue(skill="hd_3_soft")
                image_jobs._drain()
        items = image_jobs.recent_outcomes("group", "9", 3)
        self.assertEqual(len(items), 3)
        self.assertTrue(all(r["ok"] for r in items))
        self.assertIn("最新在后", image_jobs.recent_line("group", "9", 3))

    def test_inflight_job_is_reported_as_not_yet_drawn(self):
        """还没跑完的任务也要报出来——否则模型分不清「刚提交」和「早跑完」，
        会把上一条已完成当成对方刚发的那张（2026-09-29 群 1041079621）。"""
        self._enqueue(skill="nai")          # 不 _drain：留在队列里
        line = image_jobs.recent_line("group", "9")
        self.assertIn("还没出图", line)
        self.assertIn("排队中", line)
        self.assertNotIn("已出图", line)

    def test_inflight_of_other_session_is_not_visible(self):
        self._enqueue(("group", "8"), skill="nai")
        self.assertEqual(image_jobs.recent_line("group", "9"), "")
        self.assertIn("还没出图", image_jobs.recent_line("group", "8"))

    def test_other_sessions_are_not_visible(self):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue(("group", "9"), skill="hd_3_soft")
            image_jobs._drain()
        self.assertNotEqual(image_jobs.recent_line("group", "9"), "")
        self.assertEqual(image_jobs.recent_line("group", "8"), "")

    def test_web_target_has_no_recall(self):
        # 网页侧同步等结果，模型直接从工具返回值就知道成没成，不需要回执
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=self._entry()):
            self._enqueue((None, None), skill="hd_3_soft")
            image_jobs._drain()
        self.assertEqual(image_jobs.recent_outcomes(None, None), [])
        self.assertEqual(image_jobs.recent_line(None, None), "")

    def test_empty_when_nothing_ran(self):
        self.assertEqual(image_jobs.recent_line("group", "9"), "")


class TaskTimeoutBySkillTest(unittest.TestCase):
    """按渠道分级的出图时限（2026-10-04 加）。

    背景：用户说「我任务都在 80 秒以下」，要全局改 80。但实测日志里
    （`渠道 X，seed Y，耗时 Z 秒` 统计）各渠道中位数差 4 倍——hd_3_clear
    16.6s 而 hd_3_curvy 68.3s，一个全局数必然在两头出错。所以改成查表。

    2026-10-07 用户拍板「全部改成 180 秒，不要区分」→ 分档这套**取消**了，
    SKILL_TIMEOUTS 清空、所有渠道统一走 TASK_TIMEOUT。查表机制本身保留，
    所以这几条改成钉「**不再分档**」+「没配的渠道仍回落全局」。
    2026-10-10 下午用户重新开口：qwen 系四条 300 秒（见下）——**仍是分档，
    但只有这一组例外**，其余一律 180。
    2026-10-10 晚再抬到 **400 秒**：角色表画布提到 3072×2048，
    用户原话「我能接受 5 分钟一张图」，300 秒余量太薄。
    2026-10-10 16:05 用户又砍步数（角色表 25→16、修复 18→16，理由「耗时太长」），
    **400 秒上限没动**——用户只说了步数。
    2026-10-10 17:07 用户把上限**收到 220 秒**（同一轮又把角色表画布改回
    3072×2048，并给角色表与修复各挂一条 4x 超分链）。真机实测角色表那条
    534.88 秒都没跑完 ⇒ 220 装不下它；但上限是用户当次指令，照办。
    2026-10-10 17:2x~17:39 用户连改三轮（画布退回 2304×1536 → 4x 换 2x → 不放大），
    **上限始终 220，没动**。
    """

    def test_every_channel_gets_the_same_limit(self):
        """2026-10-07 用户拍板「全部改成 180 秒，是全部，不要区分」→ 分档表清空，
        所有渠道一律回落 TASK_TIMEOUT（= .env 的 IMAGE_GEN_TIMEOUT，现 180）。

        2026-10-10 晚用户重新开口：**qwen 系四条**（`qwen_image_v1` / `qwen-hd` /
        `qwen-charsheet` / `qwen-restore`）先是 400 秒；**2026-10-10 17:07 收到 220 秒**。
        这条只锁「例外只有这几条、且它们取同一个值」，**不锁步数、也不锁画布**。
        **除这几条之外**，任何渠道都不许再拿一个跟别人不一样的数。
        2026-10-16 用户加了 `qwen30`（qwen 的 30 步副本），同属这一组。
        """
        for skill in ("image_gen_v1", "nffa", "hd_3_clear",
                      "hd_3_curvy", "hd_3_gloss", "hd_3_soft", "krea2",
                      "cunny", "miao", "silver", "silver-hd", "jank",
                      "krea2-real", "krea2-general"):
            self.assertEqual(image_jobs.task_timeout(skill),
                             image_jobs.TASK_TIMEOUT, skill)
        self.assertEqual(image_jobs.TASK_TIMEOUT, 180)
        # 例外：qwen 系那几条一律 220（2026-10-16 加 `qwen30`）；
        # 2026-10-17 加 `moss`（MOSS-Image 5B + 9 GB 文本编码器）：22:41 用户把
        # 画布抬到 1088×1920 / 40 步，稳定态约 277 秒 + 冷启动 75 秒 → 300 会
        # 在快出图那一刻被砍，单抬到 480。
        # 2026-10-17 20:57 用户又单点 `qwen-restore` 抬到 300（16 步 → 25 步，1536 档
        # 折算 ≈175 秒）→ 它也单独一档，**qwen 其余三条仍是 220**，别跟着一起改。
        # 2026-10-18 用户把 moss 拆成两条，并**把默认让给 4 步那条**（00:25 原话
        # 「我喊 moss，你给我默认跑 moss4，除非有人喊 moss45 才跑 45 步长的」）：
        # `moss`(180) = DMD 4 步（实测 26.7~28.1 秒，180 秒留够读 9 GB 编码器）；
        # `moss50`(520) = 50 步慢速档（45 步实测 142 秒 / 首张 205 秒，每步 ≈2.5 秒
        # 外推 50 步 ≈155 秒 → 2026-10-20 用户拍板提到 50 步并改名）。
        # 2026-10-20 同时加 `moss_page`(700)：整页漫画，SLG 全段翻倍。
        # 2026-10-23 加 `moss8`(300)：8 步 DMD2 档（实测跑不通，值先留着）。
        # 2026-10-24 加 `_comic_batch`(240)：连续漫画批量。注意它**不是可点名渠道**
        #   ——目录以 `_` 开头、`list_skills()` 跳过，由 `comic_story.COMIC_SKILL`
        #   指定。之前它一直**不在本表**，吃的是 180 兜底；格数上限从 30 抬到 50
        #   之后 180 不够用，用户拍板 240。
        # 2026-10-24 晚加 `sf`(360)：完整版底模（INT8 非 Turbo）渠道，sf 是
        #  silver-full 缩写（用户起名，原话「直接sf吧」）。现参数 12+8 步 /
        #  cfg 1，真实执行 42~46 s；360 是留给「每画一张 ComfyUI 自动重启一次」
        #  的等待窗口（轮询虚高 40~95 s，判耗时才认日志 Prompt executed in）。
        #  ⚠️ 别拿这个数当当前配置一定跑得完的证据（moss8 那条同款教训）。
        # 2026-10-28 加 `moss-qunyou`，当天晚些从 900 收到 **420**：它是唯一活着的
        #   moss 竖版渠道（8/50/整页三档全部下架），步数 50 → 25，1024×1536。
        #   实测重启后第一张 74.1 秒（含冷加载），420 ≈ 冷启 130 秒的 3 倍余量。
        #   QQ 侧现在也能点它（`moss` 及其所有老喊法都归一到这里）。
        # 2026-10-29 加 `moss-light`(420)：原默认那套多 LoRA 组合搬到独立渠道，
        #   同骨架同像素数 → 同档。同日下架 `moss-wide` / `moss-light1/2`
        #   （目录已移到 `skills/_off/`，不该再出现在这张表里）。
        # 2026-11-16 加 `krea2-jiguang`(300)：用户把极光的 latent 放大单独从
        #   1.5 → **2.0**（「2x 这个是最完美的形态」），二段 1664×2432、
        #   末尾 2x → 3328×4864（16.19 MP，1.5× 的 1.78 倍）。同日 1.5× 实测
        #   51.7~131.8 秒（37 张，中位 ≈77），2.0× 估 90~210 ⇒ 180 接不住。
        #   ⚠️ 只这一条，其余 krea2 仍 1.5× / 180。
        # 2026-12-10 加 `anima-2n`(300)：anima-line 只换一段底模（1.3B → realskin
        #   2.9B）+ 一段 cfg 1 → 3，画布 1024×1536、20 步。2.9B 比 1.3B 深一倍多，
        #   实测 832×1216 / 20 步单张 81 s，外推 1024×1536 ≈145 s；再叠冷载
        #   读盘就咬到 180 的兜底了，所以单给 300（≈ 热态 2 倍余量）。
        self.assertEqual(sorted(image_jobs.SKILL_TIMEOUTS),
                         ["_comic_batch", "anima-2n", "krea2-jiguang", "moss",
                          "moss-light",
                          "moss-qunyou", "moss50", "moss8", "moss_page",
                          "qwen-charsheet", "qwen-hd", "qwen-real",
                          "qwen-restore", "qwen30",
                          "qwen_image_v1", "sf"])
        for skill in ("qwen_image_v1", "qwen-hd", "qwen-charsheet", "qwen30"):
            self.assertEqual(image_jobs.task_timeout(skill), 220, skill)
        self.assertEqual(image_jobs.task_timeout("moss"), 180)
        self.assertEqual(image_jobs.task_timeout("moss50"), 520)
        self.assertEqual(image_jobs.task_timeout("moss8"), 300)
        self.assertEqual(image_jobs.task_timeout("moss_page"), 700)
        self.assertEqual(image_jobs.task_timeout("moss-qunyou"), 420)
        # 2026-10-29 光影档：同骨架同像素数 → 同档超时
        self.assertEqual(image_jobs.task_timeout("moss-light"), 420)
        self.assertEqual(image_jobs.task_timeout("_comic_batch"), 240)
        # 2026-11-15 修复链加了「1.2× latent 放大 + 二次采样 + 末尾 2× 超分」
        # ⇒ 300 装不下（≈272 s 估算），单独抬到 420。
        self.assertEqual(image_jobs.task_timeout("qwen-restore"), 420)
        self.assertEqual(image_jobs.task_timeout("sf"), 360)
        # 2026-11-16 极光单独 2.0× → 300（见上面键清单那条注释）
        self.assertEqual(image_jobs.task_timeout("krea2-jiguang"), 300)
        # 2026-12-10 anima-2n 单独 300（2.9B 比 1.3B 慢，180 咬不住）
        self.assertEqual(image_jobs.task_timeout("anima-2n"), 300)
        # 其余 krea2 渠道没进表，照旧回落全局 180
        self.assertEqual(image_jobs.task_timeout("krea2-general"),
                         image_jobs.TASK_TIMEOUT)

    def test_unknown_skill_falls_back_to_global(self):
        """没配的渠道仍走 TASK_TIMEOUT——新渠道不能因为漏配就变慢。"""
        self.assertEqual(image_jobs.task_timeout("将来新增的渠道"),
                         image_jobs.TASK_TIMEOUT)
        self.assertEqual(image_jobs.task_timeout(None), image_jobs.TASK_TIMEOUT)

    def test_accepts_a_job_or_a_skill_name(self):
        """process() 手里有 job，异常路径上只有渠道名——两种都得收。"""
        job = image_jobs.Job("group", "9", {}, skill="hd_3_clear")
        self.assertEqual(image_jobs.task_timeout(job), 180)
        self.assertEqual(image_jobs.task_timeout("hd_3_clear"), 180)

    def test_survives_garbage_input(self):
        """热路径上不能因为一个怪值就抛——抛了整张图的处理就断了。

        只有**不可 hash** 的值会让 `dict.get` 抛 TypeError（实测 object()、123、
        None 都安全返回默认值），所以用例只拿 list/dict 撞——拿别的测不到
        那个 except，测了等于没测。
        """
        # 挡掉真实 HTTP：这条断言不该去连 ComfyUI（慢 40 多秒只为证明一句
        # 纯函数的返回值不抛，不值）。
        with mock.patch.object(image_jobs, "_comfy_up", return_value=True), \
                mock.patch.object(image_jobs, "_restart_comfy"), \
                mock.patch.object(image_jobs, "_free_ram_gb", return_value=9.0), \
                mock.patch.object(image_jobs, "_free_vram_gb", return_value=9.0):
            for junk in (object(), 123, None, ["x"], {"k": 1}, ("t",)):
                self.assertEqual(image_jobs.task_timeout(junk),
                                 image_jobs.TASK_TIMEOUT, repr(junk))

    def test_limit_is_what_wait_done_receives(self):
        """真正传给 wait_done 的必须是查表结果，不是全局值。

        钉这一条是因为超时判定有三条路径（process / _fail_text 的文案 /
        重启原因那句），它们都读同一个函数——但只有 process 那条是
        「真的会等这么久」，其余只是给人看的字。
        """
        seen = []

        def fake_wait_done(prompt_id, timeout=None, abort=None):
            # abort 是 2026-10-22 加的任务级中断信号（漫画台「中断全部」）；
            # 这条用例只管超时那条路，收下不用。
            seen.append(timeout)
            raise TimeoutError("生成超时 (%ds)" % timeout)

        # 2026-10-07 起不再分档：两个渠道拿到的是同一个数（180）。挑一个重的
        # 一个轻的，正是为了钉住「重渠道不再有特权」。
        for skill, want in (("hd_3_clear", 180), ("image_gen_v1", 180)):
            seen.clear()
            job = image_jobs.Job("group", "9", {}, skill=skill)
            job.target = None          # 免得 _notice 真去发消息
            with mock.patch.object(image_jobs, "_maybe_restart_for_clean_start"), \
                    mock.patch.object(image_jobs, "_maybe_release_for_switch"), \
                    mock.patch.object(image_jobs, "_maybe_release_for_low_vram"), \
                    mock.patch.object(image_jobs, "_queue_prompt",
                                      return_value="pid-" + skill), \
                    mock.patch.object(image_jobs, "_comfy_up", return_value=False), \
                    mock.patch.object(image_jobs, "_restart_comfy") as rst, \
                    mock.patch.object(image_jobs, "wait_done", fake_wait_done):
                image_jobs.process(job)
            # 超时后那条分支会探活并可能重启 ComfyUI：探不到活就不重启（真实现
            # 也是这么判的），否则这条用例会白等 COMFY_RESTART_WAIT 那么久。
            self.assertFalse(rst.called, skill)
            self.assertEqual(seen, [want], skill)

    def test_fail_text_uses_the_same_limit(self):
        """给用户看的那句也要跟着查表走，否则说「超过 X 秒」而实际只等了别的数。"""
        for skill in ("hd_3_clear", "image_gen_v1", "将来新增的渠道"):
            self.assertIn("超过 180 秒", image_jobs._fail_text(
                TimeoutError("x"), skill=skill), skill)


class SilentRetryTest(_Base):
    """随机口令被审核拦下 → **静默重抽**（2026-10-05）。

    图是机器人自己推的服务，不该把「未过审」甩给用户：拦下 → resample_fn
    换提示词同 job 重跑（不重新入队、不再扣额度），重抽期间零话术，重抽尽
    才回一句**不提审核**的软话术。用户点的单（无 resample_fn）行为不变。
    """

    def _patch_send(self, results):
        """_send_image 替身：按 results 顺序决定放行/拦截，记录 notify。"""
        seen = []
        def fake_send(target, tid, name, tag="", skill="", seed=None,
                      notify=True, prompt="", reply_to="", at_user=None,
                      anima_draw=None):
            seen.append({"notify": notify, "seed": seed})
            return results.pop(0) if results else False
        p = mock.patch.object(image_jobs, "_send_image", fake_send)
        p.start()
        self.addCleanup(p.stop)
        return seen

    def _run(self, resample_fn=None, prompt="p0"):
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry), \
             mock.patch.object(image_jobs.image_log, "save") as m_save:
            job, reason = image_jobs.enqueue("group", "9", {"1": {}},
                                             "hd_3_clear", prompt=prompt,
                                             resample_fn=resample_fn)
            self.assertIsNone(reason)
            image_jobs._drain()
        return job, m_save

    def test_retry_until_pass_is_silent(self):
        seen = self._patch_send([False, False, True])   # 前两张拦，第三张过
        draws = []
        def resample():
            draws.append(len(draws))
            return "p%d" % (len(draws),)
        job, m_save = self._run(resample_fn=resample)
        self.assertEqual(len(seen), 3)                  # 3 次尝试
        self.assertFalse(seen[0]["notify"])             # 重抽期间全部静默
        self.assertFalse(seen[1]["notify"])
        self.assertFalse(seen[2]["notify"])             # silent 标记全程不变
        self.assertEqual(job.prompt, "p2")              # 账本记的是发出那张
        self.assertEqual(job.retry_left, 0)
        self.assertEqual(self.sent_texts, [])           # 自始至终零话术
        m_save.assert_called_once()                     # 只有发出那张进账本
        self.assertEqual(m_save.call_args.kwargs["prompt"], "p2")

    def test_retry_exhausted_sends_soft_notice(self):
        self._patch_send([])                            # 全拦
        with mock.patch("app.features.qq.api.send_group") as sg:
            job, _ = self._run(resample_fn=lambda: "pn")
        self.assertEqual(sg.call_args.args,
                         ("9", image_jobs.RANDOM_BLOCKED_NOTICE))
        self.assertNotIn("审核", image_jobs.RANDOM_BLOCKED_NOTICE)
        self.assertEqual(job.retry_left, 0)
        self.assertEqual(job.prompt, "pn")              # 重抽尽：停在最后一条

    def test_resample_returns_empty_falls_back_to_notice(self):
        # 重抽拿不出新提示词 → 不重跑，直接兜底话术
        self._patch_send([False])
        with mock.patch("app.features.qq.api.send_group") as sg:
            self._run(resample_fn=lambda: "")
        self.assertEqual(sg.call_args.args,
                         ("9", image_jobs.RANDOM_BLOCKED_NOTICE))

    def test_user_job_keeps_old_blocked_behavior(self):
        # 用户点的单（无 resample_fn）：拦下即回 image_audit 的话术，不重抽。
        # 话术本身在 allow_send 里发（此处 mock 掉），worker 层零动作。
        seen = self._patch_send([False])
        with mock.patch("app.features.qq.api.send_group") as sg:
            self._run()                                 # 不传 resample_fn
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["notify"])
        sg.assert_not_called()


class BatchBlockedNoticeTest(_Base):
    """一次出多张（漫画 10 格 / anima 多图）：审核提示**按批汇总一句**（2026-10-18）。

    用户报的现场：一批 10 格全被拦，群里连出 10 句一模一样的「这张图没过审，
    没发出去。换个描述再试试？」——而漫画的画面是模型自己写的分镜，用户根本
    没有「换个描述」这个动作可做。图仍然逐张过审、逐张进人工二审队列，变的
    只是**说几遍**。
    """

    def _run(self, n, ok_count):
        """n 张图，前 ok_count 张放行；返回 `_send_image` 收到的 notify 列表。"""
        names = ["a%d.png" % i for i in range(n)]
        entry = {"outputs": {"9": {"images": [{"filename": x} for x in names]}}}
        notices = []
        order = list(range(n))

        def fake_send(target, tid, name, tag="", skill="", seed=None,
                      notify=True, prompt="", reply_to="", at_user=None,
                      anima_draw=None):
            notices.append(notify)
            return order.pop(0) < ok_count

        with mock.patch.object(image_jobs, "_send_image", fake_send), \
                mock.patch.object(image_jobs, "wait_done", return_value=entry), \
                mock.patch.object(image_jobs.image_log, "save"):
            self._enqueue()
            image_jobs._drain()
        return notices

    def test_all_blocked_says_it_once(self):
        notices = self._run(10, 0)
        self.assertEqual(10, len(notices))
        self.assertTrue(all(n is False for n in notices), "逐张都要静默")
        self.assertEqual(1, len(self.sent_texts), "10 句刷屏 → 只留 1 句")
        text = self.sent_texts[0][2]
        self.assertIn("10 张都没过审", text)

    def test_partial_blocked_gives_the_counts(self):
        self._run(10, 8)
        self.assertEqual(1, len(self.sent_texts))
        text = self.sent_texts[0][2]
        self.assertIn("2 张没过审", text)
        self.assertIn("8 张已发", text)

    def test_single_image_keeps_the_old_notice(self):
        """单张不归这儿管：allow_send 自己回一句，worker 再补就是重复。"""
        notices = self._run(1, 0)
        self.assertTrue(notices[0], "单张的 notify 不能被关掉")
        self.assertEqual([], self.sent_texts)


class BuildWorkflowTest(unittest.TestCase):
    """build_t2i_workflow：重抽重建工作流的规则与 _generate_image 共用一份。

    转义规则原来内联在 _generate_image 里，抽出来给 worker 的静默重抽复用——
    这里钉住规则本体：提示词转义、种子落成真数字、占位符零残留。
    """

    def test_escape_seed_and_no_placeholder_left(self):
        wf = generate_image.build_t2i_workflow(
            "hd_3_clear", 'a"b\\c\nd __SEED__ mess', 42)
        s = json.dumps(wf)
        self.assertNotIn("__MULTI_PROMPTS__", s)
        self.assertNotIn("__SEED__", s)                 # 引号版和裸版都清干净
        # 种子替换是**全局**的：提示词里恰好写着 __SEED__ 也会被换掉——
        # 既有行为（与重构前同一份代码），这里钉住它防将来悄悄变向。
        self.assertIn('a\\"b\\\\c\\nd 42 mess', s)
        # 种子是 INT：节点里必须是数字 42，不是字符串 "42"
        seeds = [n["inputs"]["seed"] for n in wf.values()
                 if isinstance(n, dict) and "seed" in n.get("inputs", {})]
        self.assertTrue(seeds and all(v == 42 for v in seeds))
        self.assertTrue(all(isinstance(v, int) for v in seeds))

    def test_missing_skill_returns_none(self):
        self.assertIsNone(generate_image.build_t2i_workflow(
            "no_such_skill_xyz", "x", 1))


class LandscapeTest(_Base):
    """横屏（2026-10-07）：本轮原话说「横屏 / 横版 / 横图」→ 尺寸节点宽高对调。

    判据跟 `generate_image._hd_tier_guard` 同源（读本轮原话
    `qq_api.current_turn_text`），所以「认得出」和「认不出时一个字都不改」
    两件都要钉——后者更要紧，误伤会直接改掉用户没要的尺寸。

    为什么不是每个渠道存一份横版工作流（像 `nai_wide` 那样）：本机 13 个渠道的
    尺寸节点 id 各不相同（8/9/15/23/30/53）、class_type 也有三种，逐个复制要
    手工维护 13 份；对调只需认「哪个节点带 width+height」这一条。
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(qq_api.clear_context)

    def _bind(self, text):
        qq_api.bind_context("group_9", "group", "9", user_text=text)

    # ── 判据 ────────────────────────────────────────────────
    def test_the_three_words_are_recognized(self):
        for t in ("silver 横屏 一个女孩", "anima 横版 女孩", "画个横图"):
            self._bind(t)
            self.assertTrue(image_jobs.turn_is_landscape(), t)

    def test_lookalike_words_are_not_recognized(self):
        """「横向」「横的」不认——它们太容易出现在正常描述里，认了就是误伤。"""
        for t in ("横向构图一个女孩", "横的条纹", "silver 一个女孩", ""):
            self._bind(t)
            self.assertFalse(image_jobs.turn_is_landscape(), t)

    def test_no_turn_text_means_no_change(self):
        """拿不到原话（网页端 / 单测直接调工具）→ 不改尺寸，别替调用方猜。"""
        qq_api.clear_context()
        self.assertFalse(image_jobs.turn_is_landscape())

    # ── 对调 ────────────────────────────────────────────────
    def test_every_local_channel_canvas_is_swapped(self):
        for skill in ("hd_3_clear", "hd_3_soft", "silver", "silver-hd",
                      "image_gen_v1", "jank", "qwen_image_v1", "krea2",
                      "nffa", "cunny", "miao", "moss", "moss50", "qwen30"):
            wf = skills.load_skill(skill)["workflow"]
            nid = image_jobs._find_size_node(wf)
            self.assertIsNotNone(nid, skill)
            ins = wf[nid]["inputs"]
            before = (ins["width"], ins["height"])
            got = image_jobs.landscape_workflow(wf)[nid]["inputs"]
            self.assertEqual((got["width"], got["height"]),
                             (before[1], before[0]), skill)

    def test_moss50_canvas_is_the_1m_square_at_50_steps(self):
        """`moss50` 画布 1024×1024（官方 1M 档）/ **50 步**（2026-10-20 拍板）。

        2026-10-18 00:25 用户把**默认让给 4 步那条**（喊「moss」= 4 步），
        慢速档**必须原话点名**才走。2026-10-20 23:10 用户要求 45 → 50 步、
        渠道名同步改 `moss50`（旧名 `moss45` 停用），画布一个字没动。
        45 步那档跑过实拍对比：35 步 120 秒 / 40 步 130 秒 / 45 步 142 秒，
        用户看片后选 45（字和纹理最实，只比 35 贵 22 秒）；50 步踩官方推荐值。
        中途试过 1024×1536(1.57M) 与 1088×1920(2.09M)：面积上去以后每步成本
        从 2.5 秒涨到 4.1 秒、再到断崖，2M 上 40 步直接超时 → 回到方图。
        **方图没有横竖之分**：`landscape_workflow()` 照样对调宽高，对调前后相同。
        """
        wf = skills.load_skill("moss50")["workflow"]
        nid = image_jobs._find_size_node(wf)
        ins = wf[nid]["inputs"]
        self.assertEqual((ins["width"], ins["height"]), (1024, 1024))
        self.assertEqual(ins["width"] % 16, 0)
        self.assertEqual(ins["height"] % 16, 0)
        wide = image_jobs.landscape_workflow(wf)[nid]["inputs"]
        self.assertEqual((wide["width"], wide["height"]), (1024, 1024))
        ks = [n for n in wf.values() if n["class_type"] == "KSampler"][0]
        self.assertEqual(ks["inputs"]["steps"], 50)

    def test_moss50_saves_the_decoded_pixels_without_upscaling(self):
        """`moss50` 不做像素放大：SaveImage 直接吃 VAEDecode（2026-10-17 22:41）。

        用户原话「2x 放大取消」——插值放大不增细节，只把 1 MB 的图撑到
        6~8 MB（QQ 发图更慢）。清晰度靠画布面积 + 步数，不靠事后摊像素。
        本机唯一的 2x 超分模型是动漫向 ESRGAN，会重绘笔画，而 moss 的全部
        价值就是字准，更不能挂在它后面。
        """
        wf = skills.load_skill("moss50")["workflow"]
        self.assertEqual(image_jobs._find_size_node(wf), "30")

        save = [n for n in wf.values() if n["class_type"] == "SaveImage"][0]
        src_nid = save["inputs"]["images"][0]
        self.assertEqual(wf[src_nid]["class_type"], "VAEDecode")
        # 整条链上一个放大节点都不许剩
        self.assertFalse([n for n in wf.values()
                          if n["class_type"] in ("ImageScaleBy", "ImageScale",
                                                 "ImageUpscaleWithModel")])

    def test_moss_is_the_dmd_four_step_chain(self):
        """`moss` = DMD 4 步版，也是**默认档**（2026-10-18 00:25 用户拍板）。

        用户原话「我喊 moss，你给我默认跑 moss4，除非有人喊 moss45 才跑 45 步长的，
        不然太耗时了」——所以 `skills/moss/` 装的就是 4 步这条，慢速档搬去了
        `skills/moss50/`（2026-10-20 由 45 步提到 50 步）。底模 / VAE / 编码器跟
        慢速档完全一样，只多挂一个 DMD
        蒸馏适配器（`RapidMOSSAdapter`，文件在 `models/rapid_moss/rapid-moss-4step/`）。

        这条链**没有 cfg**：适配器自己吐 `sampler` + `sigmas`，`BasicGuider` 单条件
        单前向。所以图里出现 `KSampler` / `SkipLayerGuidanceDiTSimple` /
        `ModelSamplingSD3` 任何一个都是错的——它们会多算一次前向，既慢又糊。
        `LoraLoaderModelOnly` 也不行：适配器差分是 fp32，通用 loader 的 bf16 舍入
        会把差分吃掉，画面直接崩。

        画布 1088×1920：2026-10-18 00:36 用户拍板「改成 1080x1920」——1080 不是 16 的
        倍数（latent /16 会截成 1072），落 1088；面积 2.09M，比 1024×1536 大 33%，
        4 步仍只要 31.2 秒。方向沿用全渠道约定（写死竖屏，说「横屏」才对调）。
        """
        wf = skills.load_skill("moss")["workflow"]
        nid = image_jobs._find_size_node(wf)
        self.assertIsNotNone(nid)
        ins = wf[nid]["inputs"]
        self.assertEqual((ins["width"], ins["height"]), (1088, 1920))
        self.assertEqual(ins["width"] % 16, 0)
        self.assertEqual(ins["height"] % 16, 0)
        wide = image_jobs.landscape_workflow(wf)[nid]["inputs"]
        self.assertEqual((wide["width"], wide["height"]), (1920, 1088))

        types = {n["class_type"] for n in wf.values()}
        for banned in ("KSampler", "SkipLayerGuidanceDiTSimple",
                       "ModelSamplingSD3", "LoraLoaderModelOnly"):
            self.assertNotIn(banned, types, banned)

        aid = [k for k, n in wf.items() if n["class_type"] == "RapidMOSSAdapter"][0]
        adapter = wf[aid]["inputs"]
        self.assertEqual(adapter["adapter"], "rapid-moss-4step")
        self.assertEqual(adapter["steps"], 4)
        self.assertEqual(adapter["lora_strength"], 1.0)

        # sampler / sigmas 必须吃适配器的 1、2 号出口（就是那 4 个蒸馏 sigma），
        # 别自己填 scheduler——KSampler 那套在这儿根本没有位置。
        smp = [n for n in wf.values()
               if n["class_type"] == "SamplerCustomAdvanced"][0]["inputs"]
        self.assertEqual(smp["sampler"], [aid, 1])
        self.assertEqual(smp["sigmas"], [aid, 2])

        # 出图就是画布像素：不做任何放大（同 moss 那条的理由）
        save = [n for n in wf.values() if n["class_type"] == "SaveImage"][0]
        self.assertEqual(wf[save["inputs"]["images"][0]]["class_type"], "VAEDecode")

    def test_moss8_is_the_eight_step_portrait_chain(self):
        """`moss8` = QQ 侧 8 步渠道（2026-10-28 改成 nightly 原生结构）。

        这次换的不只是节点名，是**整条链路**：v037 那套 `MOSSImageUNETLoader` /
        `MOSSImageCLIPLoader` / `RapidMOSSAdapter` 是 rapid_moss 插件提供的，
        nightly（0.43.0）一个都没有——`CLIPLoader` 自己就认 `moss_image` 类型、
        `moss_image_sft_int8_convrot` 走原生 int8 路径。所以用标准
        `UNETLoader` + `CLIPLoader` + `ModelSamplingAuraFlow` + `KSampler`。

        钉住的配方（与界面那份工作流、今天实测 8 步 40 秒那版一致）：
        **1024×1536 竖屏**、8 步、cfg 3、euler/sgm_uniform、**SLG22**、
        AuraFlow shift 5。LoRA 走自建的 `MOSSLoRAToggle`（前向 patch，不合并
        权重——int8 一合并就是 20GB 必 OOM），默认只开 **maliker @0.4**。

        模型文件也必须对得上：`qwen3.5_9b_w4a8_gptq` + `flux2-vae_small`，
        跟漫画台（`moss-qunyou`）同一套。两个渠道用不同编码器，来回切一次
        就要重读 7GB。
        """
        wf = skills.load_skill("moss8")["workflow"]
        nid = image_jobs._find_size_node(wf)
        self.assertIsNotNone(nid)
        ins = wf[nid]["inputs"]
        self.assertEqual((ins["width"], ins["height"]), (1024, 1536))
        # 说「横屏」时是把宽高对调，不是另写一个画布
        wide = image_jobs.landscape_workflow(wf)[nid]["inputs"]
        self.assertEqual((wide["width"], wide["height"]), (1536, 1024))

        types = {n["class_type"] for n in wf.values()}
        # v037 专属节点一个都不许留：nightly 上它们直接报「节点不存在」
        for gone in ("MOSSImageUNETLoader", "MOSSImageCLIPLoader",
                     "RapidMOSSAdapter", "MOSSModelSampling",
                     "MOSSLoRAForwardPatch", "ModelSamplingSD3"):
            self.assertNotIn(gone, types, gone)

        unet = [n for n in wf.values() if n["class_type"] == "UNETLoader"][0]
        self.assertEqual(unet["inputs"]["unet_name"],
                         "moss_image_sft_int8_convrot.safetensors")
        clip = [n for n in wf.values() if n["class_type"] == "CLIPLoader"][0]
        self.assertEqual(clip["inputs"]["clip_name"],
                         "qwen3.5_9b_w4a8_gptq.safetensors")
        # type 必须是 moss_image：缺了它编码器按普通 qwen 走，出图全黑
        self.assertEqual(clip["inputs"]["type"], "moss_image")
        vae = [n for n in wf.values() if n["class_type"] == "VAELoader"][0]
        self.assertEqual(vae["inputs"]["vae_name"], "flux2-vae_small.safetensors")

        ks = [n for n in wf.values() if n["class_type"] == "KSampler"][0]["inputs"]
        self.assertEqual(ks["steps"], 8)
        self.assertEqual(ks["cfg"], 3.0)
        self.assertEqual((ks["sampler_name"], ks["scheduler"]),
                         ("euler", "sgm_uniform"))

        # LoRA 只能走自建的前向 patch 节点，且默认只开 maliker 一个
        on = [n for n in wf.values() if n["class_type"] == "MOSSLoRAToggle"]
        self.assertEqual(len(on), 1)
        ins = on[0]["inputs"]
        opened = [(ins[k.replace("on_", "lora_")], ins[k.replace("on_", "strength_")])
                  for k in ins if k.startswith("on_") and ins[k]]
        self.assertEqual(opened, [("moss-maliker_moss_base_style_v3_e40.safetensors", 0.4)])

        slg = [n for n in wf.values()
               if n["class_type"] == "SkipLayerGuidanceDiTSimple"]
        self.assertEqual(len(slg), 1)
        self.assertEqual(slg[0]["inputs"]["single_layers"], "22")
        self.assertEqual(slg[0]["inputs"]["double_layers"], "")
        self.assertEqual(slg[0]["inputs"]["start_percent"], 0)
        self.assertEqual(slg[0]["inputs"]["end_percent"], 1)
        # 链路必须是 LoRA → SLG → AuraFlow → KSampler，缺一环或换序都出不了图
        self.assertEqual(wf[slg[0]["inputs"]["model"][0]]["class_type"],
                         "MOSSLoRAToggle")
        aura = [n for n in wf.values()
                if n["class_type"] == "ModelSamplingAuraFlow"]
        self.assertEqual(len(aura), 1)
        self.assertEqual(aura[0]["inputs"]["shift"], 5.0)
        self.assertEqual(wf[ks["model"][0]]["class_type"], "ModelSamplingAuraFlow")

        # 正向必须带触发词：LoRA 开了但触发词没拼进去，等于白挂。
        # 2026-10-28 前缀补齐成群友 UI 里 `title=「lora触发词」` 的原串（五个词），
        # 与 `moss-qunyou` 一致；这条渠道当天晚些已下架（进 ARCHIVED_SKILLS），
        # 目录仍可 load，所以这里继续钉「链 + 前缀」防止哪天被静默改回去。
        text = [n for n in wf.values() if n["class_type"] == "CLIPTextEncode"][0]
        self.assertEqual(text["inputs"]["text"],
                         "@realskin,@z1999,maliker,748cm,ningen_mame, "
                         "__MULTI_PROMPTS__")

    def test_the_original_workflow_is_never_mutated(self):
        """返回新对象而不是原地改：静默重抽会重建 `job.workflow` 再递归调
        `process`，原地改会被对调两次（等于没改）。"""
        wf = skills.load_skill("hd_3_clear")["workflow"]
        snapshot = json.loads(json.dumps(wf))
        out = image_jobs.landscape_workflow(wf)
        self.assertIsNot(out, wf)
        self.assertEqual(wf, snapshot)

    def test_hires_pair_follows_the_canvas(self):
        """`BatchPromptImageGenerator` 还带一组 hires_width / hires_height
        （enable_hires 默认 false），一并换掉——不然哪天开了它放大那级还是竖的。"""
        wf = skills.load_skill("jank")["workflow"]
        nid = image_jobs._find_size_node(wf)
        ins = image_jobs.landscape_workflow(wf)[nid]["inputs"]
        self.assertEqual((ins["hires_width"], ins["hires_height"]),
                         (1536, 1024))

    def test_workflow_without_a_size_node_is_untouched(self):
        wf = {"1": {"class_type": "KSampler", "inputs": {"steps": 10}}}
        self.assertIs(image_jobs.landscape_workflow(wf), wf)

    def test_non_numeric_size_is_untouched(self):
        """宽高不是数（模板占位符之类）→ 原样返回，绝不因为这点事把图卡住。"""
        wf = {"9": {"class_type": "EmptyLatentImage",
                    "inputs": {"width": "__W__", "height": 1536}}}
        self.assertIs(image_jobs.landscape_workflow(wf), wf)

    # ── 落到提交上 ──────────────────────────────────────────
    def _enqueue_bound(self, text, skill, workflow=None):
        """在**绑定了本轮原话**的线程里真跑一遍 `enqueue`，返回 job。

        必须走真 `enqueue`——判据是在那儿拍板的（见 `Job.landscape`）。手搓
        `Job` 会绕开被测的那一步：第一版就是这么写的，于是「同线程 process」
        全绿、生产必挂（worker 线程读不到线程本地变量）。
        """
        self._bind(text)
        job, reason = image_jobs.enqueue(
            "group", "9", workflow, skill=skill)
        self.assertIsNone(reason)
        return job

    def _process_and_capture(self, job):
        """真跑一遍 `process`，把交给 ComfyUI 的那份 workflow 抓回来。"""
        seen = []

        def fake_queue(w):
            seen.append(w)
            return "pid"

        job.target = None                   # 免得 _notice 真去发消息
        with mock.patch.object(image_jobs, "_maybe_restart_for_clean_start"), \
                mock.patch.object(image_jobs, "_maybe_release_for_switch"), \
                mock.patch.object(image_jobs, "_maybe_release_for_low_vram"), \
                mock.patch.object(image_jobs, "_queue_prompt", fake_queue), \
                mock.patch.object(image_jobs, "wait_done",
                                  side_effect=TimeoutError("x")), \
                mock.patch.object(image_jobs, "_comfy_up",
                                  return_value=False), \
                mock.patch.object(image_jobs, "_restart_comfy"):
            image_jobs.process(job)
        self.assertEqual(len(seen), 1)
        return seen[0]

    def _queued_canvas(self, text, skill):
        wf = skills.load_skill(skill)["workflow"]
        return self._canvas_of(
            self._process_and_capture(self._enqueue_bound(text, skill, wf)))

    def _canvas_of(self, wf):
        nid = image_jobs._find_size_node(wf)
        ins = wf[nid]["inputs"]
        return (ins["width"], ins["height"])

    def test_process_queues_the_landscape_workflow(self):
        self.assertEqual(self._queued_canvas("silver 横屏 一个女孩", "silver"),
                         (1536, 1024))

    def test_process_keeps_the_canvas_without_the_word(self):
        self.assertEqual(self._queued_canvas("silver 一个女孩", "silver"),
                         (1024, 1536))

    def test_process_swaps_the_anima_canvas_too(self):
        self.assertEqual(
            self._queued_canvas("anima 横屏 一个女孩", "hd_3_clear"),
            (1536, 1024))

    def test_the_decision_is_taken_at_enqueue_time_not_in_the_worker(self):
        """**这就是第一版真正的 bug**（2026-10-07 修）。

        `process()` 跑在常驻的 `image-worker-*` 线程里，而 qq_api 的上下文是
        `threading.local()`、只在 qq_bot 的会话线程（asyncio 事件循环那一条）
        绑过 → 在 worker 里读 `current_turn_text()` 恒为 None，生产上横屏
        **一次都不会生效**。实测：主线程绑 `'silver 横屏 一个女孩'`，子线程
        读出 None。

        所以判据必须在入队时快照。这里把原话清掉（模拟 worker 拿不到上下文）
        再 process——快照还在，尺寸就该照换。
        """
        job = self._enqueue_bound("silver 横屏 一个女孩", "silver",
                                  skills.load_skill("silver")["workflow"])
        qq_api.clear_context()      # 模拟 worker：本轮上下文早没了
        self.assertIsNone(qq_api.current_turn_text())
        self.assertEqual(self._canvas_of(self._process_and_capture(job)),
                         (1536, 1024))

    def test_the_snapshot_survives_a_real_thread_hop(self):
        """复刻生产拓扑：**入队在会话线程，`process` 在另一个线程**。

        第一版在 `process()` 里现读 `current_turn_text()`，这条必挂（worker
        线程读出来是 None）。断言在线程里抛不会传出来，所以自己接住再重抛。
        """
        job = self._enqueue_bound("silver 横屏 一个女孩", "silver",
                                  skills.load_skill("silver")["workflow"])
        box = {}

        def work():
            try:
                box["wf"] = self._process_and_capture(job)
            except BaseException as exc:
                box["err"] = exc

        t = threading.Thread(target=work, name="fake-image-worker")
        t.start()
        t.join()
        if "err" in box:
            raise box["err"]
        self.assertEqual(self._canvas_of(box["wf"]), (1536, 1024))

    def test_enqueue_without_turn_text_stays_portrait(self):
        """网页端 / 单测直接入队：没有原话这个证据源 → 不改尺寸。"""
        qq_api.clear_context()
        job, reason = image_jobs.enqueue("group", "9", {"1": {}}, "silver")
        self.assertIsNone(reason)
        self.assertFalse(job.landscape)

    # ── NAI ────────────────────────────────────────────────
    def _run_nai(self, text, skill="nai"):
        """跑一遍 NAI 分支，返回 `nai.generate` 收到的 wide 值。"""
        job = self._enqueue_bound(text, skill, "a girl")
        job.target = None                   # 出完图就返回，别走发图那半
        with mock.patch.object(nai, "generate",
                               return_value=b"png") as g, \
                mock.patch.object(image_out, "save_bytes",
                                  return_value="/tmp/x.png"):
            image_jobs._process_nai(job)
        return g.call_args.kwargs.get("wide")

    def test_nai_landscape_reuses_the_existing_wide_channel(self):
        """「nai 横屏」= 复用已有的 `nai_wide`（云端只有横竖两档，不新开路径）。"""
        self.assertTrue(self._run_nai("nai 横屏 一个女孩"))

    def test_nai_without_the_word_stays_portrait(self):
        self.assertFalse(self._run_nai("nai 一个女孩"))

    def test_nai_wide_channel_needs_no_word(self):
        """`nai_wide` 是独立渠道名，本来就走横版——别被这次改动弄丢。"""
        self.assertTrue(self._run_nai("随便", skill="nai_wide"))


class QuietJobTest(_Base):
    """静默出图（2026-10-16，扮演态配图）：worker 只把图跑出来，投递交给调用方。

    ⚠️ 这条是**实测 bug 的回归测试**：最初实现成「照样发，只是不带 caption」，
    而调用方 `persona.draw` 拿到文件名后还会自己发一张（走 `_deliver`，那边要过
    发送格式与审核闸门）→ 群里一次冒出两张一模一样的图。所以这里钉死的是
    「quiet 的 job **一张都不发**」，不是「发但不带字」。
    """

    def _entry(self):
        return {"outputs": {"9": {"images": [{"filename": "a.png"}]}}}

    def _run(self, skill="_persona_fast", quiet=True, **wait):
        with mock.patch.object(image_jobs, "wait_done",
                               return_value=wait.pop("entry", self._entry()),
                               **wait):
            job, reason = image_jobs.enqueue("group", "9", {"1": {}}, skill,
                                             quiet=quiet)
            self.assertIsNone(reason)
            image_jobs._drain()
        return job

    def test_quiet_job_is_not_sent_by_the_worker(self):
        job = self._run()
        self.assertEqual(self.sent_images, [])      # 一张都不发
        self.assertEqual(self.sent_texts, [])       # 也不刷任何话术
        self.assertIsNotNone(job.entry)             # 图在这儿，调用方自己取

    def test_normal_job_still_sends_one(self):
        """默认路径一点没变：跑完就发回会话（带编号 caption）。"""
        self._run(skill="silver", quiet=False)
        self.assertEqual(len(self.sent_images), 1)
        self.assertTrue(self.sent_captions[0])

    def test_quiet_failure_is_silent(self):
        """画不出来（超时/掉线）也不吭声——聊天里那一声「没画出来」比不画还糟。"""
        job = self._run(side_effect=TimeoutError("画超时了"))
        self.assertEqual(self.sent_texts, [])
        self.assertIsNotNone(job.error)


class SubmitWaitTest(unittest.TestCase):
    """提交前等 ComfyUI 上线（2026-10-19 用户拍板）。

    入口不再拒单（见 `GenerateImageSplitTest.test_offline_comfyui_still_queues…`），
    等待整体挪到了 worker：`_take` 之后、`comfy_gate.hold()` 之前。位置是这次
    改动的全部要害——放在入口会堵住 qq_bot 的会话线程，放在 hold 之后会锁死
    漫画台那个进程，放在 process 里面会先去跑一遍重启判断。
    """

    def _run_one(self, wait_ok, local=True):
        job = image_jobs.Job("group", "9", {"1": {}}, skill="silver")
        pending = [job]

        def _take(chan):
            if pending:
                return pending.pop()
            raise SystemExit          # 第二圈把 worker 的 while True 打断

        chan = image_jobs._COMFY if local else image_jobs._NAI
        with mock.patch.object(image_jobs, "_take", _take), \
             mock.patch.object(image_jobs, "wait_comfy_up",
                               return_value=wait_ok) as w, \
             mock.patch.object(image_jobs, "process") as pr, \
             mock.patch.object(image_jobs, "_notice") as nt, \
             mock.patch.object(image_jobs, "_finish") as _fin, \
             mock.patch.object(image_jobs, "_maybe_restart_for_ram"), \
             mock.patch.object(image_jobs.comfy_gate, "hold") as hold:
            hold.return_value = mock.Mock()
            with self.assertRaises(SystemExit):
                image_jobs._worker(chan)
        return job, w, pr, nt, hold

    def test_waits_before_submitting(self):
        job, w, pr, nt, _hold = self._run_one(wait_ok=True)
        w.assert_called_once_with(gap=image_jobs.SUBMIT_PROBE_GAP)
        pr.assert_called_once_with(job)
        nt.assert_not_called()

    def test_gives_up_as_comfy_gone_when_it_never_comes_back(self):
        job, _w, pr, nt, hold = self._run_one(wait_ok=False)
        self.assertIsInstance(job.error, image_jobs.ComfyGone)
        self.assertEqual(job.error.waited, image_jobs.COMFY_WAIT_UP)
        pr.assert_not_called()            # 没提交
        nt.assert_called_once_with(job)   # 但要说一声，别让人干等
        hold.assert_not_called()          # 更没白占跨进程锁

    def test_cloud_channel_never_waits(self):
        """NAI 走云端，本机 ComfyUI 在不在跟它一个字节的关系都没有。"""
        _job, w, pr, _nt, _hold = self._run_one(wait_ok=True, local=False)
        w.assert_not_called()
        pr.assert_called_once()


class AbortBatchTest(_Base):
    """「中断全部」（2026-10-22，漫画台）：摘排队、还名额、不碰别的批次。

    这套东西的意义就在「停干净」——少做任何一件，用户改完参数重跑都会撞上
    自己刚才那批的残留：队列名额被占着会拒收，in-flight 计数不还会让 enqueue
    以为「这个会话已经排着 N 张」。
    """

    def test_cancel_batch_drops_only_that_batch(self):
        # 同一会话要同时在途两张，只有优先票走得通（上限是 1，见 MAX_INFLIGHT）：
        # 独占批量「一次推一整批」正是这么入队的，这条用例要的就是那个形态。
        a, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                  batch="comic", priority=True)
        b, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                  batch="comic", priority=True)
        c, _ = image_jobs.enqueue("group", "9", {"1": {}}, skill="krea2")
        self.assertEqual(image_jobs.cancel_batch("comic"), 2)
        # 漫画那两张没了；群里那张一根汗毛都没动
        self.assertEqual(image_jobs.queue_depth(), 1)
        for job in (a, b):
            self.assertTrue(job.done.is_set())
            self.assertIsInstance(job.error, Cancelled)
        self.assertIsNone(c.error)
        self.assertFalse(c.done.is_set())

    def test_cancel_batch_returns_the_inflight_slot(self):
        # 2026-11-24：无名主（漫画台 / 跑图台）的会话键改成每次入队现生成，
        # `inflight_count(None, None)` 按约定恒返回 0（见 jobs.inflight_count）。
        # 名额有没有还回去，直接看通道里的在途表——那才是减回去的那份账。
        job, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                    batch="comic")
        chan = image_jobs._channel_of("krea2")
        pk = image_jobs._person_of_job(job)
        self.assertEqual(chan.per_session.get(pk), 1)
        image_jobs.cancel_batch("comic")
        self.assertNotIn(chan.per_session.get(pk), (1, 2),
                         "摘掉之后名额要还回去")

    def test_running_batch_finds_the_taken_job(self):
        """正在跑的那张已经不在队列里（worker 取进了 running），摘不到——
        中断接口靠 running_batch() 把它找出来单独打断。"""
        job, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                    batch="comic")
        self.assertIs(image_jobs._take_nowait(), job)
        self.assertEqual(image_jobs.running_batch("comic"), [job])
        self.assertEqual(image_jobs.running_batch("other"), [])
        self.assertEqual(image_jobs.cancel_batch("comic"), 0)   # 队列里没有了
        image_jobs._finish(job)

    def test_job_wait_raises_when_cancel_set(self):
        """任务级 Event 置位 → 等结果的那一头立刻醒（不用等出图）。"""
        job, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                    batch="comic")
        job.cancel.set()
        with self.assertRaises(Cancelled):
            job.wait(poll=0.01)

    def test_wait_done_aborts_without_touching_comfy(self):
        """中断不是超时：立刻抛 Cancelled，让 process 走定向 /interrupt，
        而不是判「状态不对」把 ComfyUI 重启掉。"""
        ev = threading.Event()
        ev.set()
        with mock.patch.object(image_jobs, "poll_once") as poll:
            with self.assertRaises(Cancelled):
                image_jobs.wait_done("pid", 5, abort=ev)
            poll.assert_not_called()
        # 没置位就照常等出图（老路径一个字没变）
        with mock.patch.object(image_jobs, "poll_once", lambda pid: {"outputs": {}}):
            self.assertEqual(image_jobs.wait_done("pid", 5, abort=threading.Event()),
                             {"outputs": {}})

    def test_comic_watch_raises_gone_without_waiting_full_timeout(self):
        """漫画批次等图时探活：ComfyUI 中途没了就立刻抛 ComfyGone。

        现场（2026-11-18）：ComfyUI 重启窗口里点一键加气泡，旧等待逻辑会
        先耗满 180 秒才去探活；一本 10 格每格都这么耗，半小时后回来还没图。
        这里要求它按探测间隔发现掉线，而不是等总超时。
        """
        with mock.patch.object(image_jobs, "POLL_INTERVAL", 0), \
                mock.patch.object(image_jobs, "COMFY_GONE_PROBE", 0), \
                mock.patch.object(image_jobs, "poll_once", return_value=None), \
                mock.patch.object(image_jobs, "_comfy_up", return_value=False):
            with self.assertRaises(image_jobs.ComfyGone):
                image_jobs.wait_done("pid", timeout=60, watch_comfy=True)



class ComicBatchRestartLimitTest(unittest.TestCase):
    """漫画批量不该被「同渠道连画 2 张」管着（2026-10-22 修）。

    10-18 给漫画换过阈值（`COMFY_RELEASE_AFTER_COMIC`），但只换了 `total_run`
    那条，同渠道那条漏了——一本十格全是同一个渠道，于是照样每 2 格重启一次。
    重启那一格的 `/prompt` 提交给正在关停的旧进程 → 30 秒读超时 → 整格标红
    （用户 C20261022-06：05~08 四格连挂）。
    """

    def setUp(self):
        image_jobs._reset()
        self.addCleanup(image_jobs._reset)
        self.restarts = []
        for name, repl in (("COMFY_RELEASE_AFTER_SAME", 2),
                           ("COMFY_RELEASE_AFTER_COMIC", 6),
                           ("COMFY_RELEASE_AFTER_TOTAL", 0),
                           ("_report_and_free", lambda *a, **k: None),
                           ("_restart_comfy", lambda *a, **k: self.restarts.append(1) or True)):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _job(self, batch="comic", skill="krea2-pokemon"):
        job = mock.Mock()
        job.skill = skill
        job.batch = batch
        return job

    def _warm(self, skill, same_run):
        """假装这个渠道已经连画了 same_run 张。"""
        image_jobs._COMFY.last_skill = skill
        image_jobs._COMFY.same_run = same_run
        image_jobs._COMFY.total_run = 0

    def test_low_load_comic_does_not_restart_at_two(self):
        self._warm("anima-line", 2)
        image_jobs._maybe_release_for_switch(self._job(skill="anima-line"))
        self.assertEqual(self.restarts, [])

    def test_low_load_anima_restarts_at_ten(self):
        """anima 漫画允许连续 10 张后再清理。"""
        self._warm("anima-line", 10)
        image_jobs._maybe_release_for_switch(self._job(skill="anima-line"))
        self.assertEqual(len(self.restarts), 1)

    def test_sd_alias_restarts_at_ten(self):
        """漫画台的 sd 实际 skill id 是 image_gen_v1。"""
        self._warm("image_gen_v1", 10)
        image_jobs._maybe_release_for_switch(self._job(skill="image_gen_v1"))
        self.assertEqual(len(self.restarts), 1)

    def test_heavy_comic_channels_do_not_use_ten(self):
        """krea2/qwen/moss 不读取漫画放宽值，仍按原同渠道阈值。"""
        for skill in ("krea2-pokemon", "qwen_image_v1", "moss"):
            with self.subTest(skill=skill):
                self._warm(skill, 2)
                image_jobs._maybe_release_for_switch(self._job(skill=skill))
        self.assertEqual(len(self.restarts), 3)

    def test_other_batches_keep_the_old_threshold(self):
        """群聊单张没变：还是 2 张一重启，别把这条顺手改掉了。"""
        self._warm("krea2-pokemon", 2)
        image_jobs._maybe_release_for_switch(self._job(batch=None))
        self.assertEqual(len(self.restarts), 1)

    def test_zero_batch_limit_falls_back_to_the_same_skill_limit(self):
        """关闭漫画放宽值后，低负载渠道也回到原同渠道阈值。"""
        with mock.patch.object(image_jobs, "COMFY_RELEASE_AFTER_COMIC", 0):
            self._warm("anima-line", 5)
            image_jobs._maybe_release_for_switch(self._job(skill="anima-line"))
        self.assertEqual(len(self.restarts), 1)


class SubmitRetryTest(unittest.TestCase):
    """提交撞上 ComfyUI 重启窗口要重试，不能把那一格判死（2026-10-22）。

    探活救不了：`/system_stats` 在旧进程退出前一直回 200（`_restart_comfy`
    就是被它骗到「已重启完成，耗时 0 秒」），唯一可信的信号是提交成不成。

    ⚠️ `_force_restart_comfy` 在这里**一律被替掉**（默认返回 False = 没强杀）：
    它真的会 `os.kill` 本机 8188 上的进程，测试里要是让它跑，跑一次单测就把
    正在给群友出图的 ComfyUI 杀了。要验证强杀逻辑的用例自己覆盖这个替身。
    """

    def setUp(self):
        self.force_calls = []

        def _no_force(**kwargs):
            self.force_calls.append(kwargs)
            return False

        for name, repl in (("SUBMIT_RETRY_GAP", 0),
                           ("SUBMIT_RETRY_TRIES", 4),
                           ("wait_comfy_up", lambda **k: True),
                           ("_force_restart_comfy", _no_force)):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, errors):
        """按给定异常序列假提交；用完好返回 prompt_id。"""
        calls = []

        def _post(workflow, timeout=None):
            calls.append(1)
            if len(calls) <= len(errors):
                raise errors[len(calls) - 1]
            return "pid-%d" % len(calls)

        with mock.patch.object(image_jobs, "_queue_prompt", _post):
            got = image_jobs._queue_prompt_retry({"1": {}})
        return got, len(calls)

    def test_retries_after_a_read_timeout(self):
        """用户现场那条：Read timed out (read timeout=30)。"""
        got, n = self._run([requests.exceptions.ReadTimeout("read timed out")])
        self.assertEqual(got, "pid-2")
        self.assertEqual(n, 2)

    def test_retries_when_comfyui_is_refusing_connections(self):
        got, n = self._run([requests.exceptions.ConnectionError("refused"),
                            requests.exceptions.ConnectionError("refused")])
        self.assertEqual(got, "pid-3")
        self.assertEqual(n, 3)

    def test_gives_up_after_the_attempt_budget(self):
        err = requests.exceptions.ReadTimeout("read timed out")
        with self.assertRaises(requests.exceptions.ReadTimeout):
            self._run([err] * 10)

    def test_does_not_retry_a_bad_workflow(self):
        """参数错 / 工作流坏不是「等一等就好」，重试只是白等。"""
        bad = requests.exceptions.HTTPError("400 Client Error")
        with self.assertRaises(requests.exceptions.HTTPError):
            self._run([bad, bad, bad])


class ForceRestartOnHungSubmitTest(unittest.TestCase):
    """连续「连得上却不回包」→ 强杀 ComfyUI 进程再拉起来（2026-10-24）。

    真实故障现场：8188 端口在、`/system_stats` 3 毫秒回 200，`/prompt` 却
    永远不回包；`/manager/reboot` 自己也超时，`_restart_comfy` 探到
    `/system_stats` 还在就记「已重启完成，耗时 0 秒」——进程一步都没动。
    所以判据只能是「提交本身反复失败」，动作只能是从进程外面杀。
    """

    def setUp(self):
        self.force_calls = []

        def _no_force(**kwargs):
            self.force_calls.append(kwargs)
            return False

        for name, repl in (("SUBMIT_RETRY_GAP", 0),
                           ("SUBMIT_RETRY_TRIES", 4),
                           ("wait_comfy_up", lambda **k: True),
                           ("_force_restart_comfy", _no_force)):
            p = mock.patch.object(image_jobs, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _run(self, errors, force_ok=False):
        calls = []

        def _post(workflow, timeout=None):
            calls.append(1)
            if len(calls) <= len(errors):
                raise errors[len(calls) - 1]
            return "pid-%d" % len(calls)

        def _force(**kwargs):
            self.force_calls.append(kwargs)
            return force_ok

        with mock.patch.object(image_jobs, "_queue_prompt", _post), \
                mock.patch.object(image_jobs, "_force_restart_comfy", _force):
            return image_jobs._queue_prompt_retry({"1": {}}), len(calls)

    def test_force_restart_after_repeated_read_timeouts(self):
        """第一次超时只是等着重试，第二次才判假死——别一见超时就杀进程。"""
        err = requests.exceptions.ReadTimeout("read timed out")
        got, n = self._run([err, err], force_ok=True)
        self.assertEqual(got, "pid-3")
        self.assertEqual(n, 3)
        self.assertEqual(len(self.force_calls), 1)

    def test_one_timeout_is_not_enough_to_kill_it(self):
        """单次超时可能只是撞上正常重启窗口，这时候杀进程反而打断它。"""
        err = requests.exceptions.ReadTimeout("read timed out")
        with mock.patch.object(image_jobs, "SUBMIT_FORCE_RESTART_AFTER", 5):
            got, n = self._run([err, err], force_ok=True)
        self.assertEqual(got, "pid-3")
        self.assertEqual(self.force_calls, [])

    def test_refused_connection_never_triggers_a_kill(self):
        """连不上 = 8188 还没监听，是真的在重启，等它回来就行。"""
        err = requests.exceptions.ConnectionError("refused")
        with self.assertRaises(requests.exceptions.ConnectionError):
            self._run([err] * 10)
        self.assertEqual(self.force_calls, [])

    def test_kills_the_process_only_once(self):
        """强杀过一次还救不回来，就别反复杀——那是别的问题，只会抖动。"""
        err = requests.exceptions.ReadTimeout("read timed out")
        with self.assertRaises(requests.exceptions.ReadTimeout):
            self._run([err] * 10, force_ok=True)
        self.assertEqual(len(self.force_calls), 1)

    def test_failed_force_restart_falls_back_to_plain_retry(self):
        err = requests.exceptions.ReadTimeout("read timed out")
        got, n = self._run([err, err, err], force_ok=False)
        self.assertEqual(got, "pid-4")
        self.assertEqual(len(self.force_calls), 1)

    def test_marks_the_exception_when_kill_did_not_help(self):
        """文案要能区分「还没强杀过」和「强杀过也没救回来」。"""
        err = requests.exceptions.ReadTimeout("read timed out")
        with self.assertRaises(requests.exceptions.ReadTimeout) as ctx:
            self._run([err] * 10, force_ok=True)
        self.assertTrue(getattr(ctx.exception, "force_restart_tried", False))
        self.assertIn("已经强制重启过一轮",
                      image_jobs._fail_text(ctx.exception, "submit", "silver"))


class OrderRefTest(_Base):
    """出图挂回点单那条消息 + @ 点单人（2026-10-30）。

    用户在群里看到的现场：几分钟前点了单，图出来了却没人知道。所以发图那一行
    要把图挂到他那句话下面，并 @ 他一下。
    """

    def _bind(self, target="group", tid="9", mid="153", uin=42):
        qq_api.bind_context("%s_%s" % (target, tid), target, tid,
                            message_id=mid, sender_uin=uin)
        self.addCleanup(qq_api.clear_context)

    def test_job_snapshots_the_order_message(self):
        """入队那一刻就得存下来：worker 线程里线程本地变量早不是本轮了。"""
        self._bind()
        job, reason = self._enqueue()
        self.assertIsNone(reason)
        self.assertEqual(job.reply_to, "153")
        self.assertEqual(job.at_user, 42)

    def test_private_orders_do_not_at(self):
        """私聊 @ 自己没意义，只引用不点名。"""
        self._bind(target="private", tid="123")
        job, _ = self._enqueue(ctx=("private", "123"))
        self.assertEqual(job.reply_to, "153")
        self.assertIsNone(job.at_user)

    def test_no_context_means_no_refs(self):
        """网页端 / 跑图台没有 QQ 上下文：空引用，发图行为与从前一致。"""
        job, _ = self._enqueue()
        self.assertEqual(job.reply_to, "")
        self.assertIsNone(job.at_user)

    def test_every_image_of_a_batch_carries_it(self):
        """一次点单出多张：**每张都挂**（2026-10-30 用户拍板）。"""
        self._bind()
        entry = {"outputs": {"9": {"images": [
            {"filename": n} for n in ("a.png", "b.png", "c.png")]}}}
        with mock.patch.object(image_jobs, "wait_done", return_value=entry), \
                mock.patch.object(image_jobs.image_log, "save"):
            job, _ = self._enqueue()
            image_jobs._drain()
        self.assertFalse(getattr(job, "error", ""), "这批图不该失败")
        self.assertEqual(self.sent_refs, [("153", 42)] * 3)

    def test_explicit_empty_reply_wins_over_context(self):
        """确认闸重入队时会显式传当初快照的值（可能为空）：不能又被上下文覆盖。"""
        self._bind()
        job, _ = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_clear",
                                    reply_to="", at_user=None)
        self.assertEqual(job.reply_to, "")
        self.assertIsNone(job.at_user)


class GroupPerUserLimitTest(_Base):
    """群聊按「群号 + 用户号」上锁（2026-11-24）。

    起因：群里的 target_id 一直是**群号**，于是全群共用一把锁——A 在画图，
    B 发一句就被拒。实测 2026-11-24 16:58 一分钟内连着挡掉两个人，日志里
    是同一句「你已经有一张在画了」。

    私聊的 target_id 本来就是用户号，一人一把，所以私聊行为一个字节都没变。
    """

    def _bind(self, target, tid, uin):
        qq_api.bind_context("%s_%s" % (target, tid), target, tid,
                            message_id="153", sender_uin=uin)
        self.addCleanup(qq_api.clear_context)

    def test_two_people_in_one_group_do_not_block_each_other(self):
        self._bind("group", "9", 1001)
        a, why_a = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
        self.assertIsNone(why_a)
        # 换个人在同一个群说话：他该有自己的名额
        self._bind("group", "9", 1002)
        b, why_b = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
        self.assertIsNone(why_b, "同一个群里的第二个人不该被第一个挡住")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)

    def test_one_person_can_queue_five_in_a_group(self):
        """按人上锁 + 2026-11-25 恢复每人 5 张：同一个人在群里也能排 5 张。

        与 test_one_session_can_hold_five_slots 同源：这里盯的是群聊绑定
        （_bind）后锁认的是本人而不是群号，名额口径跟着 MAX_INFLIGHT 走。"""
        self._bind("group", "9", 1001)
        for i in range(image_jobs.MAX_INFLIGHT):
            job, why = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
            self.assertIsNone(why, "前 %d 张不该被拒" % image_jobs.MAX_INFLIGHT)
            self.assertIsNotNone(job)
        _, why = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
        self.assertIsNotNone(why, "超出名额必须被拒")
        self.assertTrue("排着" in why or "在画" in why)

    def test_private_is_unchanged(self):
        """私聊本来就是一人一把锁：不同的人各排各的，用同一个 target_id 也不会互相挡。"""
        image_jobs.enqueue("private", "1001", {"1": {}}, "hd_3_soft")
        job, why = image_jobs.enqueue("private", "1002", {"1": {}}, "hd_3_soft")
        self.assertIsNone(why)

    def test_slot_is_returned_under_the_same_key(self):
        """出队要按入队那把锁减回去，否则名额永久泄漏。"""
        self._bind("group", "9", 1001)
        job, _ = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
        self.assertEqual(image_jobs.inflight_count("group", "9", "1001"), 1)
        image_jobs._finish(job)
        self.assertEqual(image_jobs.inflight_count("group", "9", "1001"), 0)

    def test_queue_key_carries_the_speaker(self):
        """钥匙长什么样：群号 + 冒号 + 用户号；私聊原样。"""
        self._bind("group", "9", 1001)
        job, _ = image_jobs.enqueue("group", "9", {"1": {}}, "hd_3_soft")
        self.assertEqual(job.lock_key, ("group", "9:1001"))
        # 发图还发到群里，target_id 不能被污染
        self.assertEqual(job.target_id, "9")
        job2, _ = image_jobs.enqueue("private", "77", {"1": {}}, "hd_3_soft")
        self.assertEqual(job2.lock_key, ("private", "77"))


class I2iSourceQueueTest(unittest.TestCase):
    """垫图的源图跟着任务进队列（2026-10-31 用户拍板）。

    用户原话：「难道不应该是垫图到队列，然后等待 ComfyUI 跑起来之后自动跑吗？
    应该是说 ComfyUI 正在重启，重启后自动推送。」所以上传从「入队之前」挪到
    「worker 等到 ComfyUI 在线之后」：入队时工作流里是占位名，此刻才换成真名。

    这里测的是那个换名动作本身（`_submit_i2i_source`），不碰网络。
    """

    PLACEHOLDER = "__I2I_SRC__"

    def _job(self, name=None):
        name = self.PLACEHOLDER if name is None else name
        wf = {"1": {"class_type": "LoadImage", "inputs": {"image": name}}}
        job = image_jobs.Job("group", "1", wf, "anima_clear")
        job.i2i_src = b"PNGBYTES"
        job.i2i_name = name
        return job

    def test_placeholder_is_swapped_for_the_real_name(self):
        job = self._job()
        with mock.patch.object(comfy_src, "upload",
                               lambda raw, wait=True: "i2isrc_real.png"):
            self.assertTrue(image_jobs._submit_i2i_source(job))
        self.assertEqual(job.workflow["1"]["inputs"]["image"],
                         "i2isrc_real.png")

    def test_bytes_are_dropped_after_upload(self):
        """队列里挂着十几张垫图就是十几兆，传完必须放手。"""
        job = self._job()
        with mock.patch.object(comfy_src, "upload",
                               lambda raw, wait=True: "x.png"):
            image_jobs._submit_i2i_source(job)
        self.assertIsNone(job.i2i_src)
        self.assertEqual(job.i2i_name, "")

    def test_upload_does_not_wait_again(self):
        """worker 已经等到 ComfyUI 在线了，上传时再等一遍是白等。"""
        seen = {}

        def fake(raw, wait=True):
            seen["wait"] = wait
            return "x.png"

        with mock.patch.object(comfy_src, "upload", fake):
            image_jobs._submit_i2i_source(self._job())
        self.assertIs(seen["wait"], False)

    def test_failure_marks_the_job_instead_of_raising(self):
        """传不上去要能收场：挂错误、返回 False，别把 worker 线程炸掉。"""
        job = self._job()
        with mock.patch.object(comfy_src, "upload",
                               side_effect=RuntimeError("传不进去")):
            self.assertFalse(image_jobs._submit_i2i_source(job))
        self.assertEqual(str(job.error), "传不进去")

    def test_text2img_job_is_untouched(self):
        job = image_jobs.Job("group", "1", {"1": {}}, "anima_clear")
        with mock.patch.object(comfy_src, "upload",
                               side_effect=AssertionError("文生图不该上传")):
            self.assertTrue(image_jobs._submit_i2i_source(job))

    def test_mock_job_is_not_treated_as_i2i(self):
        """测试里有人拿 Mock 当 job：Mock 上取什么都非 None，别顺手传一张。"""
        with mock.patch.object(comfy_src, "upload",
                               side_effect=AssertionError("Mock 不该上传")):
            self.assertTrue(image_jobs._submit_i2i_source(mock.Mock()))

    def test_enqueue_keeps_the_source_on_the_job(self):
        image_jobs._reset()
        with mock.patch.object(image_jobs, "_ensure_worker", lambda: None):
            job, why = image_jobs.enqueue(
                "group", "1", {"1": {}}, "anima_clear",
                i2i_src=b"PNG", i2i_name=self.PLACEHOLDER)
        self.assertIsNone(why)
        self.assertEqual(job.i2i_src, b"PNG")
        self.assertEqual(job.i2i_name, self.PLACEHOLDER)


class ComfyRejectLogTest(unittest.TestCase):
    """ComfyUI 拒收（4xx）时，响应体要落到日志里。

    2026-11-12 nffa 只出 400 的教训：`raise_for_status()` 把响应体（哪个节点、
    哪个输入不合法）连着异常一起丢了，日志里只剩一句 "400 Client Error: Bad
    Request"。真因是 `UltralyticsDetectorProvider` 的模型列表为空，传
    `bbox/face_yolov8m.pt` 被判 value_not_in_list —— 这句话就在响应体里。
    """

    def test_4xx_body_is_logged_then_raised(self):
        resp = mock.Mock()
        resp.status_code = 400
        resp.text = '{"error":{"message":"value_not_in_list"}}'
        resp.raise_for_status.side_effect = requests.HTTPError("400 Client Error")
        with mock.patch.object(image_jobs.requests, "post", return_value=resp), \
                mock.patch.object(image_jobs.comfy_progress, "ensure_started",
                                  lambda *a, **k: None), \
                mock.patch.object(image_jobs.comfy_progress, "client_id",
                                  lambda: "cid"), \
                self.assertLogs("image_jobs", level="WARNING") as cm:
            with self.assertRaises(requests.HTTPError):
                image_jobs._queue_prompt({"1": {"class_type": "X"}})
        self.assertTrue(
            any("[comfy-reject]" in line and "value_not_in_list" in line
                for line in cm.output), cm.output)

    def test_200_still_returns_the_prompt_id(self):
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"prompt_id": "pid-1"}
        with mock.patch.object(image_jobs.requests, "post", return_value=resp), \
                mock.patch.object(image_jobs.comfy_progress, "ensure_started",
                                  lambda *a, **k: None), \
                mock.patch.object(image_jobs.comfy_progress, "client_id",
                                  lambda: "cid"):
            self.assertEqual(image_jobs._queue_prompt({"1": {}}), "pid-1")


class PeakInflightTest(_Base):
    """在途上限：按时段分三档（2026-12-06 按台账负载曲线重划）。

    晚高峰 20:00-02:00 给 2 张，凌晨 04:00-09:00 给 4 张，其余 3 张。
    2026-11-25 那次「没有高峰」的拍板针对的是旧的人为时段表（10-12/22-24
    每人 1 张），这次按真实逐小时负载重划，别用那条结论回滚。
    """

    REAL_LIMIT = staticmethod(image_jobs.inflight_limit)

    @staticmethod
    def _ts(hour, minute=30):
        return datetime(2026, 12, 6, hour, minute).timestamp()

    def test_three_grades_by_hour(self):
        cases = {
            0: 2, 1: 2, 2: 3, 3: 3, 4: 4, 5: 4, 6: 4, 7: 4, 8: 4,
            9: 3, 10: 3, 11: 3, 12: 3, 13: 3, 14: 3, 15: 3, 16: 3,
            17: 3, 18: 3, 19: 3, 20: 2, 21: 2, 22: 2, 23: 2,
        }
        for hour, cap in cases.items():
            limit, _label, _window = self.REAL_LIMIT(self._ts(hour))
            self.assertEqual(cap, limit, "%d 点应为 %d 张" % (hour, cap))

    def test_peak_labels_only_on_peak_hours(self):
        for hour in (20, 22, 23, 0, 1):
            _limit, label, window = self.REAL_LIMIT(self._ts(hour))
            self.assertEqual(("晚高峰", "20:00-02:00"), (label, window))
        for hour in (4, 6, 8):
            _limit, label, window = self.REAL_LIMIT(self._ts(hour))
            self.assertEqual(("凌晨低谷", "04:00-09:00"), (label, window))
        for hour in (10, 15, 19):
            _limit, label, window = self.REAL_LIMIT(self._ts(hour))
            self.assertEqual(("", ""), (label, window))

    def test_peak_table_is_gone(self):
        self.assertFalse(hasattr(image_jobs, "PEAK_WINDOWS"))
        self.assertFalse(hasattr(image_jobs, "PEAK_HINT"))

    def test_full_session_rejects_the_next(self):
        # 按当前时段档位充满，再多提交一张要被拒并说明原因。
        cap = image_jobs.inflight_limit()[0]
        ctx = ("group", "9")
        for _ in range(cap):
            job, reason = self._enqueue(ctx)
            self.assertIsNone(reason)
            self.assertIsNotNone(job)
        extra, reason = self._enqueue(ctx)
        self.assertIsNone(extra)
        self.assertIn("排着", reason)
        self.assertIn("等前面跑完", reason)
        self.assertIn("最多 %d 张" % cap, reason)

    def test_busy_text_mentions_the_current_cap(self):
        reason = image_jobs.inflight_busy_text(5, 3)
        self.assertIn("排着", reason)
        self.assertIn("最多 3 张", reason)
        self.assertNotIn("高峰", reason)


class ComfyFailedTest(_Base):
    """ComfyUI 自己判了失败时，不许再说「跑完了但没找到图片」（2026-12-07）。

    现场：moss-qunyou 两单跑完 history 里有 entry、`outputs` 是空的，显存峰值
    12082 / 12162MB（卡 12227MB）。旧代码只认「有没有 entry」，把执行失败说成
    「跑完了没找到图片」，真正的 OOM 全被吞掉——查原因只能从显存曲线反推。
    """

    _ERR = {
        "outputs": {},
        "status": {
            "status_str": "error",
            "messages": [
                ["execution_start", {"timestamp": 1}],
                ["execution_error", {
                    "node_id": "80",
                    "node_type": "VAEDecodeTiled",
                    "exception_type": "torch.OutOfMemoryError",
                    "exception_message": "Allocation on device failed",
                }],
            ],
        },
    }

    def test_reads_node_and_reason(self):
        node, detail = image_jobs.comfy_failure(self._ERR)
        self.assertEqual(node, "VAEDecodeTiled")
        self.assertIn("OutOfMemoryError", detail)
        self.assertIn("Allocation on device", detail)

    def test_success_is_not_a_failure(self):
        entry = {"outputs": {"9": {"images": [{"filename": "a.png"}]}},
                 "status": {"status_str": "success", "messages": []}}
        self.assertIsNone(image_jobs.comfy_failure(entry))

    def test_old_entry_without_status_is_not_a_failure(self):
        self.assertIsNone(image_jobs.comfy_failure({"outputs": {}}))

    def test_process_reports_the_real_error(self):
        job = image_jobs.Job(
            "private", "123",
            {"9": {"class_type": "SaveImage", "inputs": {}}},
            skill="moss-qunyou")
        with mock.patch.object(image_jobs, "_maybe_restart_for_clean_start"), \
                mock.patch.object(image_jobs, "_maybe_restart_for_heavy_switch"), \
                mock.patch.object(image_jobs, "_maybe_release_for_switch"), \
                mock.patch.object(image_jobs, "_maybe_release_for_low_vram"), \
                mock.patch.object(image_jobs, "_ledger_add"), \
                mock.patch.object(image_jobs, "comfy_out") as comfy_out, \
                mock.patch.object(image_jobs, "_queue_prompt_retry",
                                  return_value="pid"), \
                mock.patch.object(image_jobs, "wait_done",
                                  return_value=dict(self._ERR)), \
                mock.patch.object(image_jobs, "_notice") as notice:
            comfy_out.body_for.return_value = ""
            comfy_out.stamp.side_effect = lambda wf, body: wf
            image_jobs.process(job)
        self.assertIsInstance(job.error, image_jobs.ComfyFailed)
        self.assertIn("OutOfMemoryError", str(job.error))
        notice.assert_called_once()

    def test_fail_text_hides_oom_from_the_user(self):
        """OOM 不给对方看技术细节（2026-12-10 用户拍板）。

        原先会回「这张把显存/内存撑爆了（…），这次显存峰值 12082 MB」。
        用户原话：「用户他不需要看到这个东西，你只需要告诉用户，刚才那张图
        画失败了，重新生成一次就行」。所以这里钉死：文本里不出现显存/内存/
        峰值数字，只留一句重喊。
        """
        exc = image_jobs.ComfyFailed(
            detail="torch.OutOfMemoryError: Allocation on device failed",
            node="VAEDecodeTiled")
        text = image_jobs._fail_text(exc, skill="moss-qunyou", peak_mb=12082)
        for banned in ("显存", "内存", "12082", "撑爆", "OutOfMemory"):
            self.assertNotIn(banned, text)
        self.assertIn("重新生成", text)
        self.assertNotIn("跑完了", text)

    def test_fail_text_without_oom_keeps_the_reason(self):
        exc = image_jobs.ComfyFailed(detail="ValueError: bad latent", node="70")
        text = image_jobs._fail_text(exc, skill="moss-qunyou")
        self.assertIn("bad latent", text)
        self.assertNotIn("跑完了", text)


class VramFullRestartTest(_Base):
    """恢复前卡已经占满（<1.5GB 空闲）就先重启——只认「满了」，不猜水位死区。"""

    def test_restart_when_vram_is_full(self):
        with mock.patch.object(image_jobs, "_free_vram_gb", return_value=0.4), \
                mock.patch.object(image_jobs, "_restart_comfy",
                                  return_value=True) as restart:
            self.assertTrue(image_jobs._restart_if_vram_full())
        restart.assert_called_once()

    def test_no_restart_when_there_is_room(self):
        with mock.patch.object(image_jobs, "_free_vram_gb", return_value=5.0), \
                mock.patch.object(image_jobs, "_restart_comfy") as restart:
            self.assertFalse(image_jobs._restart_if_vram_full())
        restart.assert_not_called()

    def test_unknown_vram_never_restarts(self):
        with mock.patch.object(image_jobs, "_free_vram_gb", return_value=None), \
                mock.patch.object(image_jobs, "_restart_comfy") as restart:
            self.assertFalse(image_jobs._restart_if_vram_full())
        restart.assert_not_called()

    def test_cooldown_blocks_a_second_restart(self):
        image_jobs._COMFY.last_restart_try = time.time()
        with mock.patch.object(image_jobs, "_free_vram_gb", return_value=0.4), \
                mock.patch.object(image_jobs, "_restart_comfy") as restart:
            self.assertFalse(image_jobs._restart_if_vram_full())
        restart.assert_not_called()


if __name__ == "__main__":
    unittest.main()