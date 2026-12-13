# -*- coding: utf-8 -*-
"""全局先来先服务（2026-12-05 方案 A）：全局单调号 + 入队即出票 + 按号 FIFO。

钉死四件事：

  1. 号源跨调用单调递增、落盘持久化，note_seq 不会把号往回拉；
  2. 票按全局号排序，ticket_ahead 只数号更小的存活票；优先票（漫画台独占）
     仍排在普通票前面；
  3. 入队即领号出票，先入队的号更小；任务终结摘票，不残留挡路；
  4. 重启恢复沿用老 gseq，号源推到不小于老号，新单不会从老号前面插进来。

零网络、零显卡：worker 线程挡在门外，只跑入队 / 终结 / 恢复这条判定链。
"""

import os
import time
import unittest
from unittest import mock

from app.features.image import comfy_gate
from app.features.image import jobs as image_jobs


def _clear_state():
    """清掉票目录与号源（测试 state 目录本就是临时目录）。"""
    for d in (comfy_gate.queue_dir(),):
        try:
            for name in os.listdir(d):
                os.remove(os.path.join(d, name))
            os.rmdir(d)
        except OSError:
            pass
    try:
        os.remove(comfy_gate._seq_path())
    except OSError:
        pass


class SeqSourceTest(unittest.TestCase):
    def setUp(self):
        _clear_state()

    def tearDown(self):
        _clear_state()

    def test_alloc_increments_and_persists(self):
        a = comfy_gate.alloc_seq()
        b = comfy_gate.alloc_seq()
        self.assertEqual(b, a + 1)
        # note_seq 只推高、不拉低；号源落盘后重新读得到。
        comfy_gate.note_seq(b + 5)
        self.assertEqual(comfy_gate._read_seq(), b + 5)
        comfy_gate.note_seq(b)
        self.assertEqual(comfy_gate._read_seq(), b + 5)

    def test_tickets_order_by_gseq_and_ahead_counts(self):
        t3 = comfy_gate.register_ticket(3)
        t1 = comfy_gate.register_ticket(1)
        t2 = comfy_gate.register_ticket(2)
        self.assertTrue(t1 and t2 and t3)
        names = comfy_gate._tickets()
        self.assertEqual([comfy_gate._ticket_seq(n) for n in names], [1, 2, 3])
        self.assertEqual(comfy_gate.ticket_ahead(3), 2)
        self.assertEqual(comfy_gate.ticket_ahead(1), 0)
        comfy_gate.drop_ticket(t1)
        self.assertEqual(comfy_gate.ticket_ahead(3), 1)

    def test_priority_no_longer_jumps_queue(self):
        """2026-12-13：`!` 优先票下线——priority 参数还在，但不影响排序。"""
        comfy_gate.register_ticket(10)
        pri = comfy_gate.register_ticket(1, priority=True)
        self.assertFalse(os.path.basename(pri).startswith("!"))
        names = comfy_gate._tickets()
        self.assertEqual([comfy_gate._ticket_seq(n) for n in names], [1, 10],
                         "顺序只认 gseq，priority 不再插队")

    def test_beat_leaves_unclaimed_ticket_alone(self):
        """没人认领的票不许续命：续命就等于队首永不过期，整队焊死。"""
        t = comfy_gate.register_ticket(7)
        old = time.time() - 100
        os.utime(t, (old, old))
        comfy_gate._beat_tickets()
        self.assertAlmostEqual(os.path.getmtime(t), old, delta=1.0)

    def test_beat_refreshes_ticket_in_hold(self):
        """真正在 hold() 里等的票才该被进程心跳保活。"""
        t = comfy_gate.register_ticket(8)
        self.addCleanup(comfy_gate._unmark_waiting, t)
        old = time.time() - 100
        os.utime(t, (old, old))
        comfy_gate._mark_waiting(t)
        comfy_gate._beat_tickets()
        self.assertGreater(os.path.getmtime(t), old)


class EnqueueFifoTest(unittest.TestCase):
    """入队 / 终结这条链上的号与票生命周期。"""

    def setUp(self):
        image_jobs._reset()
        _clear_state()
        # worker 线程不起，测试自己驱动入队 / 终结。
        p = mock.patch.object(image_jobs, "_ensure_worker", lambda: None)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        image_jobs._reset()
        _clear_state()

    def _enqueue(self, tid):
        return image_jobs.enqueue("private", tid, {"1": {}},
                                  skill="anima-line")

    def test_enqueue_allocates_gseq_in_order_and_finish_drops_ticket(self):
        j1, reason1 = self._enqueue("1")
        j2, reason2 = self._enqueue("2")
        self.assertIsNone(reason1)
        self.assertIsNone(reason2)
        self.assertLess(j1.gseq, j2.gseq)
        self.assertTrue(j1.ticket and j2.ticket)
        # 二号前面只有一号那张票。
        self.assertEqual(comfy_gate.ticket_ahead(j2.gseq), 1)
        # 一号终结 → 摘票，二号前面清空。
        image_jobs._finish(j1)
        self.assertEqual(comfy_gate.ticket_ahead(j2.gseq), 0)
        self.assertEqual(j1.ticket, "")

    def test_restore_preserves_gseq_and_advances_source(self):
        rec = {
            "tag": "HT-20261205-235959-001",
            "workflow": {"1": {}},
            "target": "private",
            "target_id": "7",
            "skill": "anima-line",
            "gseq": 42,
            "seq": 5,
            "weight": 1,
            "created": 1700000000.0,
        }
        self.assertTrue(image_jobs._restore_one(rec))
        job = next(j for j in image_jobs._COMFY.queue if j.tag == rec["tag"])
        self.assertEqual(job.gseq, 42)
        self.assertTrue(job.ticket)
        # 号源不小于老号，后面新单领不到 42 前面。
        self.assertGreaterEqual(comfy_gate._read_seq(), 42)

    def test_restore_without_gseq_allocates_new(self):
        rec = {
            "tag": "HT-20261205-235959-002",
            "workflow": {"1": {}},
            "target": "private",
            "target_id": "8",
            "skill": "anima-line",
            "seq": 3,
            "weight": 1,
            "created": 1700000000.0,
        }
        self.assertTrue(image_jobs._restore_one(rec))
        job = next(j for j in image_jobs._COMFY.queue if j.tag == rec["tag"])
        self.assertGreater(job.gseq, 0)
        self.assertTrue(job.ticket)

    def test_next_ready_picks_global_head_when_seq_misordered(self):
        """恢复混排后 seq 与 gseq 错位：本地出队必须按 gseq 取全局队首。

        若按 seq 抽单，会抽到全局队首后面的那张，卡在闸门口死等；真正的
        全局队首留在队列里没人取，串行队列就堵死（2026-12-06 实录）。
        """
        j1, _ = self._enqueue("mis-a")   # seq 小、原始 gseq 小
        j2, _ = self._enqueue("mis-b")   # seq 大、原始 gseq 大
        # 制造错位：seq 仍是 j1 < j2，但 gseq 对调，j2 才是全局队首。
        j1.gseq, j2.gseq = j2.gseq, j1.gseq
        with image_jobs._lock:
            head = image_jobs._next_ready(image_jobs._COMFY)
        self.assertIs(head, j2)

    def test_next_ready_treats_missing_gseq_as_last(self):
        """还没领到 gseq 的单（云端 / 测试替身）兜底排末尾，不拿 0 插到最前。"""
        j1, _ = self._enqueue("nogseq-a")
        j2, _ = self._enqueue("nogseq-b")
        j2.gseq = 0
        with image_jobs._lock:
            head = image_jobs._next_ready(image_jobs._COMFY)
        self.assertIs(head, j1)


if __name__ == "__main__":
    unittest.main()
