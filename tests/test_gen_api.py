"""跑图台（app/gen_api.py）测试。

覆盖：渠道清单（本地渠道要求 workflow、NAI 云端渠道不要求 workflow）、提交
校验、worker 落账本（ComfyUI 与 NAI 成功/失败）、状态轮询、历史（倒序 / 清空
截止）、供图代理（路径穿越防护 / ComfyUI 不在线 / NAI 临时图片）。

账本经 state_path 在测试进程自动落临时目录，不碰生产 state/。
"""

import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock

from flask import Response

from app.features.image import gen_params
from app.features.image import routes as gen_api
from app.features.comic import comic
from app.features.image import jobs as image_jobs
from app import (main)
from app.core.skills import load_skill


def _wait(pred, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


class ChannelsTest(unittest.TestCase):
    def setUp(self):
        self.c = main.app.test_client()

    def test_list_hides_the_sealed_nai_channels(self):
        """2026-12-06 封存：NAI 账号停用，跑图台不再列 nai / nai_wide。

        「隐藏不是删除」——`app/features/image/nai.py`、jobs 里的云端分支、
        管理页那边的白名单配置全都还在，把 `config.NAI_VISIBLE` 改回 True
        就整条回来（那时这条测试也要跟着改回原样）。
        """
        d = self.c.get("/api/gen/channels").get_json()
        self.assertTrue(d["ok"])
        by_id = {c["id"]: c for c in d["channels"]}
        self.assertIn("silver", by_id)
        self.assertNotIn("nai", by_id)
        self.assertNotIn("nai_wide", by_id)
        for cid, meta in by_id.items():
            if meta.get("cloud"):
                continue
            sd = load_skill(cid)
            self.assertIsNotNone(sd, cid)
            self.assertTrue(sd.get("workflow"), cid)

    def test_head_channels_come_first(self):
        d = self.c.get("/api/gen/channels").get_json()
        ids = [c["id"] for c in d["channels"]]
        self.assertEqual(ids[0], "silver")           # 常用置顶，silver 是默认档


class SubmitTest(unittest.TestCase):
    def setUp(self):
        self.c = main.app.test_client()

    def _submit(self, **kw):
        body = {"skill": "silver", "prompt": "1girl, solo"}
        body.update(kw)
        return self.c.post("/api/gen/submit", json=body)

    def tearDown(self):
        # active-cap 用例用占位线程模拟排队；结束后清掉 queued 状态，
        # 避免污染后续提交校验用例。
        with gen_api._JOBS_LOCK:
            for job in gen_api._JOBS.values():
                if job["state"] == "queued":
                    job["state"] = "done"

    def test_empty_prompt_is_400(self):
        r = self._submit(prompt="   ")
        self.assertEqual(r.status_code, 400)
        self.assertIn("空", r.get_json()["error"])

    def test_unknown_skill_is_400(self):
        r = self._submit(skill="不存在的渠道")
        self.assertEqual(r.status_code, 400)
        self.assertIn("未知渠道", r.get_json()["error"])

    def test_too_long_prompt_is_400(self):
        r = self._submit(prompt="x" * (gen_api._MAX_PROMPT + 1))
        self.assertEqual(r.status_code, 400)
        self.assertIn("太长", r.get_json()["error"])

    def test_artist_prefix_is_ignored_on_local_channels(self):
        """画师串只对 NAI 有意义；本机渠道带了也不能漏进 prompt。

        （NAI 那一半在 2026-12-06 封存后没法测了——跑图台不再受理 nai 渠道。）
        """
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="silver", prompt="1girl, solo",
                             artist_prefix="@must_not_leak")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["job"]["prompt"], "1girl, solo")

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_artist_prefix_is_accepted_only_for_nai(self):
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="nai", prompt="1girl, solo",
                             artist_prefix="@artist_a, @artist_b")
        self.assertEqual(r.status_code, 200)
        jid = r.get_json()["job"]["id"]
        self.assertTrue(_wait(lambda: gen_api._JOBS[jid]["state"] == "done"))
        self.assertEqual(r.get_json()["job"]["prompt"],
                         "@artist_a, @artist_b, 1girl, solo")

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="silver", prompt="1girl, solo",
                             artist_prefix="@must_not_leak")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["job"]["prompt"], "1girl, solo")

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_artist_prefix_too_long_is_400(self):
        r = self._submit(skill="nai", artist_prefix="x" * (gen_api._NAI_PREFIX_MAX + 1))
        self.assertEqual(r.status_code, 400)
        self.assertIn("画师串太长", r.get_json()["error"])

    def test_steps_out_of_range_is_400(self):
        """步数是可选参数，但填错要当场退——别等出图线程跑几十秒才炸。"""
        for bad in (0, 101, 999):
            r = self._submit(steps=bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("步数", r.get_json()["error"])

    def test_steps_non_integer_is_400(self):
        r = self._submit(steps="很多")
        self.assertEqual(r.status_code, 400)
        self.assertIn("整数", r.get_json()["error"])

    def test_cfg_out_of_range_is_400(self):
        for bad in (-1, 21, "abc"):
            r = self._submit(cfg=bad)
            self.assertEqual(r.status_code, 400, repr(bad))
            self.assertIn("CFG", r.get_json()["error"])

    def test_negative_too_long_is_400(self):
        r = self._submit(negative="x" * (gen_params.NEG_MAX + 1))
        self.assertEqual(r.status_code, 400)
        self.assertIn("太长", r.get_json()["error"])

    def test_cfg_and_negative_are_optional_and_kept_on_job(self):
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(cfg="3.5", negative="  bad hands  ")
        self.assertEqual(r.status_code, 200)
        job = r.get_json()["job"]
        self.assertEqual(job["cfg"], 3.5)
        self.assertEqual(job["negative"], "bad hands")     # 提交时就去掉首尾空白

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r2 = self._submit()
        self.assertIsNone(r2.get_json()["job"]["cfg"])
        self.assertIsNone(r2.get_json()["job"]["negative"])

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_cfg_and_negative_ignored_for_cloud_channel(self):
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="nai", cfg=3.5, negative="bad hands",
                             width=1536, height=2048)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.get_json()["job"]["cfg"])
        self.assertIsNone(r.get_json()["job"]["negative"])
        self.assertIsNone(r.get_json()["job"]["width"])

    def test_size_needs_both_sides(self):
        for w, h in ((1536, None), (None, 2048)):
            r = self._submit(width=w, height=h)
            self.assertEqual(r.status_code, 400, repr((w, h)))
            self.assertIn("整数", r.get_json()["error"])

    def test_size_junk_is_400(self):
        self.assertEqual(self._submit(width="abc", height=2048).status_code, 400)
        self.assertEqual(self._submit(width=0, height=2048).status_code, 400)

    def test_size_is_aligned_to_multiple_of_eight(self):
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="moss-qunyou", width=1530, height=2050)
        job = r.get_json()["job"]
        self.assertEqual((job["width"], job["height"]), (1528, 2048))

    def test_size_is_ignored_for_channels_without_the_entry(self):
        """silver 带放大链，跑图台不给尺寸入口；带上来也忽略，不报错。"""
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="silver", width=1536, height=2048)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.get_json()["job"]["width"])
        self.assertIsNone(r.get_json()["job"]["height"])

    def test_steps_is_optional_and_kept_on_job(self):
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(steps=45)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["job"]["steps"], 45)
            r2 = self._submit()
            self.assertEqual(r2.status_code, 200)
            self.assertIsNone(r2.get_json()["job"]["steps"])

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_steps_ignored_for_cloud_channel(self):
        """NAI 是云端参数，本地步数没有意义：传了也不往 job 上挂。"""
        def finish(job):
            job["state"] = "done"

        with mock.patch.object(gen_api, "_run", side_effect=finish):
            r = self._submit(skill="nai", steps=45)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.get_json()["job"]["steps"])

    def test_active_cap_rejects_sixth(self):
        """在途满上限时再提交一张被拒，且话术说得清「上一张还在画」。

        2026-11-24 上限 5 → 1：一次只跑一张，所以第一张成功、第二张就该被拒。
        条数跟着 `_MAX_ACTIVE` 走，改常量时不用再改这个文件。
        """
        gate = threading.Event()

        def _block(job):
            gate.wait(5)

        cap = gen_api._MAX_ACTIVE
        with mock.patch.object(gen_api, "_run", _block):
            for _ in range(cap):
                self.assertEqual(self._submit().status_code, 200)
            r = self._submit()
            self.assertEqual(r.status_code, 400)
            err = r.get_json()["error"]
            self.assertIn("在画" if cap <= 1 else "等一张再发", err)
            gate.set()      # 放占位线程退场，别留挂在测试进程里


class CancelTest(unittest.TestCase):
    """中断按钮（2026-11-04）：只认本台还没结束的任务，置位自己的 abort。"""

    def setUp(self):
        self.c = main.app.test_client()

    def test_unknown_id_is_404(self):
        r = self.c.post("/api/gen/cancel", json={"id": "nope"})
        self.assertEqual(r.status_code, 404)

    def test_queued_job_gets_abort_flag(self):
        ev = threading.Event()
        job = {"id": "t-cancel", "state": "queued", "abort": ev}
        with gen_api._JOBS_LOCK:
            gen_api._JOBS["t-cancel"] = job
        try:
            r = self.c.post("/api/gen/cancel", json={"id": "t-cancel"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(ev.is_set())
            job["state"] = "done"
            r = self.c.post("/api/gen/cancel", json={"id": "t-cancel"})
            self.assertEqual(r.status_code, 400)
            self.assertIn("结束", r.get_json()["error"])
        finally:
            with gen_api._JOBS_LOCK:
                gen_api._JOBS.pop("t-cancel", None)


class RunTest(unittest.TestCase):
    """worker：提交链路走通 → 记账（成功/失败都记）。"""

    def setUp(self):
        self.c = main.app.test_client()
        try:
            os.remove(gen_api._CLEARED_AT)
        except OSError:
            pass

    def _wait_job(self, jid, state):
        return _wait(lambda: any(
            j["id"] == jid and j["state"] == state
            for j in self.c.get("/api/gen/status").get_json()["jobs"]))

    def test_success_writes_ledger_row(self):
        entry = {"status": {"messages": [
            ["execution_start", {"timestamp": 1793246804747}],
            ["execution_success", {"timestamp": 1793246872683}]]}}
        with mock.patch.object(comic, "_submit",
                               return_value=("Ani4K_00001_.png", entry)), \
             mock.patch.object(comic, "_submit_retry",
                               side_effect=lambda fn, what: fn()):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "silver",
                                    "prompt": "1girl, solo, white hair"}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))
            rows = gen_api._ledger_rows()
            row = next(r for r in rows if r["tag"] == jid)
            self.assertTrue(row["ok"])
            self.assertEqual(row["skill"], "silver")
            self.assertEqual(row["prompt"], "1girl, solo, white hair")
            self.assertEqual(row["file"], "Ani4K_00001_.png")
            self.assertIsInstance(row["seed"], int)
            # 2026-10-29：账本要记「这张跑了几步、ComfyUI 真跑多久」
            self.assertEqual(row["steps"], "8+12")      # silver 模板 8 + 12
            self.assertAlmostEqual(row["secs"], 67.94, places=2)

    def test_steps_override_is_applied_to_workflow(self):
        """填 50 步 → 提交给 ComfyUI 的工作流里采样步数必须是 50，
        账本和任务记录也要记下「这张是 50 步」。"""
        seen = {}

        def fake_build(skill, prompt, seed):
            return {"10": {"class_type": "KSampler",
                           "inputs": {"steps": 8, "cfg": 3.5}},
                    "11": {"class_type": "KSampler",
                           "inputs": {"steps": 12, "cfg": 3.5}}}

        def fake_submit(wf, skill, prompt, seed, **kw):
            seen["steps"] = [n["inputs"]["steps"] for n in wf.values()]
            seen["with_entry"] = kw.get("with_entry")
            return ("x.png", {"status": {"messages": []}})

        with mock.patch.object(gen_api, "generate_image_build", fake_build), \
             mock.patch.object(comic, "_submit", side_effect=fake_submit), \
             mock.patch.object(comic, "_submit_retry",
                               side_effect=lambda fn, what: fn()):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "silver", "prompt": "1girl",
                                    "steps": 50}).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))

        self.assertEqual(seen["steps"], [50, 50])
        self.assertTrue(seen["with_entry"])
        row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
        # 两段都改成 50 后取值相同，describe 折成 "50"（多段不同才写 "8+12"）
        self.assertEqual(row["steps"], "50")
        self.assertIsNone(row["secs"])      # entry 里没时间戳 → 未知，不编数

    def test_cfg_and_negative_override_are_applied_to_workflow(self):
        """填了 CFG 3.5 + 负向 → 提交给 ComfyUI 的工作流里两者都要落地，
        负向是追加（模板那段结构化池保留），账本也要记下来。"""
        seen = {}

        def fake_build(skill, prompt, seed):
            return {
                "10": {"class_type": "KSampler",
                       "inputs": {"steps": 25, "cfg": 3.0,
                                  "positive": ["50", 0], "negative": ["51", 0]}},
                "50": {"class_type": "CLIPTextEncode",
                       "inputs": {"text": "__MULTI_PROMPTS__"}},
                "51": {"class_type": "CLIPTextEncode",
                       "inputs": {"text": "<|pose_and_clothing_neg|>nude"
                                          "<|/pose_and_clothing_neg|>"}},
            }

        def fake_submit(wf, skill, prompt, seed, **kw):
            seen["cfg"] = wf["10"]["inputs"]["cfg"]
            seen["steps"] = wf["10"]["inputs"]["steps"]
            seen["neg"] = wf["51"]["inputs"]["text"]
            return ("x.png", {"status": {"messages": []}})

        with mock.patch.object(gen_api, "generate_image_build", fake_build), \
             mock.patch.object(comic, "_submit", side_effect=fake_submit), \
             mock.patch.object(comic, "_submit_retry",
                               side_effect=lambda fn, what: fn()):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "moss-qunyou", "prompt": "1girl",
                                    "cfg": 3.5, "negative": "bad hands"}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))

        self.assertEqual(seen["cfg"], 3.5)
        self.assertEqual(seen["steps"], 25)                  # 没填步数 → 模板不动
        self.assertIn("<|pose_and_clothing_neg|>", seen["neg"])
        self.assertTrue(seen["neg"].endswith(", bad hands"))
        row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
        self.assertEqual(row["cfg"], 3.5)
        self.assertEqual(row["negative"], "bad hands")

    def test_size_override_is_applied_to_workflow(self):
        """moss 填 1536×2048 → 提交给 ComfyUI 的底图节点必须是这个尺寸，
        账本里记下实际尺寸。"""
        seen = {}

        def fake_build(skill, prompt, seed):
            return {"60": {"class_type": "EmptyFlux2LatentImage",
                           "inputs": {"width": 1024, "height": 1536,
                                      "batch_size": 1}},
                    "70": {"class_type": "KSampler",
                           "inputs": {"steps": 25, "cfg": 3.0}}}

        def fake_submit(wf, skill, prompt, seed, **kw):
            seen["size"] = (wf["60"]["inputs"]["width"],
                            wf["60"]["inputs"]["height"])
            seen["batch"] = wf["60"]["inputs"]["batch_size"]
            return ("x.png", {"status": {"messages": []}})

        with mock.patch.object(gen_api, "generate_image_build", fake_build), \
             mock.patch.object(comic, "_submit", side_effect=fake_submit), \
             mock.patch.object(comic, "_submit_retry",
                               side_effect=lambda fn, what: fn()):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "moss-qunyou", "prompt": "1girl",
                                    "width": 1536, "height": 2048}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))

        self.assertEqual(seen["size"], (1536, 2048))
        self.assertEqual(seen["batch"], 1)      # 别的输入不动
        row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
        self.assertEqual(row["size"], "1536×2048")

    def test_default_steps_follow_the_template(self):
        """不填步数 = 按模板跑，账本记的就是模板值。"""
        def fake_build(skill, prompt, seed):
            return {"10": {"class_type": "KSampler",
                           "inputs": {"steps": 30}}}

        with mock.patch.object(gen_api, "generate_image_build", fake_build), \
             mock.patch.object(comic, "_submit",
                               return_value=("y.png", {"status": {"messages": []}})), \
             mock.patch.object(comic, "_submit_retry",
                               side_effect=lambda fn, what: fn()):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "moss-qunyou",
                                    "prompt": "1girl"}).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))
        row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
        self.assertEqual(row["steps"], "30")

    def test_failure_writes_ledger_row_with_error(self):
        with mock.patch.object(comic, "_submit_retry",
                               side_effect=RuntimeError("连不上 ComfyUI")):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "silver", "prompt": "1girl"}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "error"))
            row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
            self.assertFalse(row["ok"])
            self.assertIn("连不上", row["error"])

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_nai_success_uses_artist_prefixed_prompt(self):
        class FakeJob:
            def wait(self):
                return {"images": [r"C:\\Temp\\nai_prefixed.png"]}

        with mock.patch.object(image_jobs, "enqueue",
                               return_value=(FakeJob(), None)) as enqueue:
            jid = self.c.post("/api/gen/submit", json={
                "skill": "nai", "prompt": "1girl, solo",
                "artist_prefix": "@artist_a"
            }).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))
            args, kw = enqueue.call_args
            self.assertEqual(args[2], "@artist_a, 1girl, solo")
            self.assertEqual(kw["prompt"], "@artist_a, 1girl, solo")
            row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
            self.assertEqual(row["prompt"], "@artist_a, 1girl, solo")

    @unittest.skip("2026-12-06 NAI 封存：跑图台不再受理 nai；恢复 NAI_VISIBLE 后去掉本行")
    def test_nai_success_uses_cloud_queue_and_records_controlled_ref(self):
        class FakeJob:
            def wait(self):
                return {"images": [r"C:\\Temp\\nai_ab12.png"]}

        with mock.patch.object(image_jobs, "enqueue",
                               return_value=(FakeJob(), None)) as enqueue:
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "nai", "prompt": "1girl, solo"}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "done"))
            job = next(j for j in self.c.get("/api/gen/status").get_json()["jobs"]
                       if j["id"] == jid)
            self.assertEqual(job["file"], "nai:nai_ab12.png")
            self.assertIsNone(job["seed"])
            args, kw = enqueue.call_args
            self.assertIsNone(args[0])
            self.assertEqual(args[2], "1girl, solo")
            self.assertEqual(kw["skill"], "nai")
            row = next(r for r in gen_api._ledger_rows() if r["tag"] == jid)
            self.assertTrue(row["ok"])
            self.assertEqual(row["file"], "nai:nai_ab12.png")
            self.assertIsNone(row["seed"])

    def test_skill_without_workflow_errors_clearly(self):
        with mock.patch.object(gen_api, "generate_image_build",
                               return_value=None):
            jid = self.c.post("/api/gen/submit",
                              json={"skill": "silver", "prompt": "1girl"}
                              ).get_json()["job"]["id"]
            self.assertTrue(self._wait_job(jid, "error"))
            job = next(j for j in self.c.get("/api/gen/status")
                       .get_json()["jobs"] if j["id"] == jid)
            self.assertIn("没有文生图工作流", job["error"])


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.c = main.app.test_client()
        # 账本和截止戳在同进程的测试间共享（temp dir）：每个用例前把截止戳撤掉，
        # 并用「远在未来的时间戳」保证自己的行一定最新、一定过得了截止。
        try:
            os.remove(gen_api._CLEARED_AT)
        except OSError:
            pass
        self.base = time.time() + 10000

    def test_rows_newest_first_and_limited(self):
        tags = ["GP-a", "GP-b", "GP-c", "GP-d", "GP-e"]
        for i, tag in enumerate(tags):
            gen_api._ledger_append({"tag": tag, "skill": "silver",
                                    "prompt": "p%d" % i, "seed": i,
                                    "file": "f%d.png" % i,
                                    # 2026-11-28：`/api/gen/history` 只回跑图台
                                    # （`src=genpad`）的行，测试行必须标上。
                                    "src": "genpad",
                                    "ts": self.base - i * 10, "ok": True})
        rows = self.c.get("/api/gen/history").get_json()["rows"]
        mine = [r["tag"] for r in rows if r["tag"] in tags]
        self.assertEqual(mine, tags)                  # 新的在前
        two = self.c.get("/api/gen/history?limit=2").get_json()["rows"]
        self.assertEqual(len(two), 2)
        self.assertEqual([r["tag"] for r in two],
                         [r["tag"] for r in rows[:2]])   # limit 就是全表前 N 行

    def test_clear_hides_older_rows_but_keeps_new_ones(self):
        gen_api._ledger_append({"tag": "GP-old", "skill": "silver", "prompt": "p",
                                "seed": 1, "file": "a.png", "src": "genpad",
                                "ts": time.time() - 100, "ok": True})
        r = self.c.post("/api/gen/clear", json={})
        self.assertTrue(r.get_json()["ok"])
        rows = self.c.get("/api/gen/history").get_json()["rows"]
        self.assertNotIn("GP-old", [x["tag"] for x in rows])
        # 截止之后新记的照样出现（清空只挡显示，不挡记账）
        gen_api._ledger_append({"tag": "GP-new", "skill": "silver", "prompt": "p",
                                "seed": 2, "file": "b.png", "src": "genpad",
                                "ts": self.base + 100, "ok": True})
        rows = self.c.get("/api/gen/history").get_json()["rows"]
        self.assertIn("GP-new", [x["tag"] for x in rows])


class ImgTest(unittest.TestCase):
    def setUp(self):
        self.c = main.app.test_client()

    def _img(self, q, headers=None):
        """取图要带内部令牌（2026-11-24：`/api/gen/img` 收紧了校验）。

        以前这条路由不需要令牌；为了给「浏览器本地缓存」签发站点签名，它现在
        和画廊一样走 `_guard()`——不带令牌的请求一律 403。5175 转发时本来就带
        着这个头，线上行为不变。
        """
        from app.gateways import friend_auth
        h = {"X-Friend-Token": friend_auth.secret()}
        h.update(headers or {})
        return self.c.get(q, headers=h, base_url="http://localhost:5174")

    def test_path_traversal_and_junk_are_rejected(self):
        """相对路径是**允许**的（输出图按会话分目录），但 `..` 和怪名字一律不放。

        2026-10-18 之前这里连 `a/b.png` 都拒——那时 output 是平的。现在
        `f=web/生图页/silver/Anima_1_.png` 是正常形态，所以只有真越界才 400。
        """
        for bad in ("", "..", "../x.png", "a/../../x.png", "x.png;.js",
                    "..\\x.png", "a/..", "空名字?.png"):
            r = self._img("/api/gen/img?f=" + bad)
            self.assertEqual(r.status_code, 400, bad)

    def test_relative_path_passes_the_subfolder_through(self):
        resp = mock.Mock(status_code=200, content=b"\x89PNG-fake")
        with mock.patch.object(gen_api._session, "get",
                               return_value=resp) as g:
            r = self._img("/api/gen/img?f=web/生图页/silver/Anima_1_.png")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(g.call_args.kwargs["params"],
                             {"filename": "Anima_1_.png",
                              "subfolder": "web/生图页/silver"})

    def test_good_name_proxies_comfy_view(self):
        resp = mock.Mock(status_code=200, content=b"\x89PNG-fake")
        with mock.patch.object(gen_api._session, "get",
                               return_value=resp) as g:
            r = self._img("/api/gen/img?f=Ani4K_00001_.png")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, b"\x89PNG-fake")
            self.assertEqual(r.mimetype, "image/png")
            self.assertEqual(g.call_args.kwargs["params"],
                             {"filename": "Ani4K_00001_.png"})

    def test_nai_image_uses_controlled_temp_directory(self):
        sent = Response(b"png", mimetype="image/png")
        with mock.patch.object(gen_api.image_out, "_out_dir",
                               return_value="C:/safe/nai"), \
             mock.patch.object(gen_api, "send_from_directory",
                               return_value=sent) as send:
            r = self._img("/api/gen/img?f=nai:nai_ab12.png")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, b"png")
            # 2026-11-23 晚：出图不再 no-store，改成 conditional + 长缓存
            # （同一文件名内容不变，浏览器能直接拿缓存 / 回 304）
            send.assert_called_once_with("C:/safe/nai", "nai_ab12.png",
                                         mimetype="image/png", conditional=True,
                                         max_age=gen_api._IMG_MAX_AGE)
            self.assertIn("max-age=", sent.headers["Cache-Control"])

    def test_nai_absolute_path_is_rejected(self):
        r = self._img("/api/gen/img?f=nai:C:/Windows/win.ini")
        self.assertEqual(r.status_code, 400)

    def test_comfy_offline_is_502_with_reason(self):
        import requests
        with mock.patch.object(gen_api._session, "get",
                               side_effect=requests.ConnectionError("refused")):
            r = self._img("/api/gen/img?f=x.png")
            self.assertEqual(r.status_code, 502)
            self.assertIn("不在线", r.get_json()["error"])

    def test_missing_file_is_404(self):
        resp = mock.Mock(status_code=200, content=b"")
        with mock.patch.object(gen_api._session, "get", return_value=resp):
            r = self._img("/api/gen/img?f=gone.png")
            self.assertEqual(r.status_code, 404)


class PageTest(unittest.TestCase):
    def test_gen_page_served(self):
        r = main.app.test_client().get("/gen")
        self.assertEqual(r.status_code, 200)
        self.assertIn("跑图台", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
