# -*- coding: utf-8 -*-
"""漫画 API 测试：编剧改异步后的 job 轮询、参数透传与失败上报。

2026-10-11 加。背景：编剧从「单次 API 同步等待」换成「Agent 查库 + 后台线程」，
`POST /api/comic/script` 不再直接返回剧本，而是返回 job 让前端轮询
`/api/comic/script_status`。这份测试钉死：

  1. 立刻返回 job（不阻塞请求线程——Flask 是单线程跑的，同步等待会把
    同一个页面的槽位轮询一起堵死）;
  2. 完成后 job 里带 task 名与剧本文本，且 script.md 真落盘;
  3. provider / model 从前端透传到编剧 Agent（漫画页的模型下拉就靠这条）;
  4. 编剧抛异常时状态是 error 而不是永远 running。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.features.comic import portrait as comic_portrait
from app.features.comic import quota as comic_quota
from app.features.comic import render_opts as comic_render_opts
from app.features.comic import routes as comic_api
from app.features.comic import comic
from app.features.comic import agent as comic_agent
from app.features.image import jobs as image_jobs
from app import (main)

GOOD_SCRIPT = "# 标题：测试\n\n## 01\n画面: 1girl, solo, pov\n气泡: 一\n标签1: 她站在门口\n"

# silver 自由路线的返回：固定部分 + 逐格动态部分 + 转好的 script.md。
SILVER_DETAIL = {
    "title": "测试",
    "fixed": "1girl, girl with black hair, brown eyes",
    "panels": [{"scene": "a room, girl standing, medium shot",
                "bubble": "", "bubble2": ""}],
    "script": GOOD_SCRIPT,
}


class ComicScriptApiTest(unittest.TestCase):

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_api_")
        self.last_title = None
        with comic_api._SCRIPT_LOCK:
            comic_api._SCRIPT_JOBS.clear()
        # 任务目录钉到临时目录：绝不能让测试往真实 comics/ 里写东西
        self._patch = mock.patch.object(comic, "_next_task_dir",
                                        side_effect=self._mk_dir)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        with comic_api._SCRIPT_LOCK:
            comic_api._SCRIPT_JOBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk_dir(self, root=None, title=""):
        # 2026-10-18 起 `_next_task_dir` 多收一个 title（目录名带标题），
        # mock 的签名必须跟着长，否则 kwarg 对不上直接 TypeError。
        self.last_title = title
        return os.path.join(self.tmp, "C20261011-01")

    def _wait(self, job, timeout=5.0):
        """轮询到任务结束（测试里 write_script 是 mock 的，所以很快）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            d = self.c.get("/api/comic/script_status?job=" + job).get_json()
            if d.get("state") != "running":
                return d
            time.sleep(0.05)
        self.fail("编剧任务超时未完成")

    def _post(self, **body):
        body.setdefault("brief", "公交站被抓包")
        r = self.c.post("/api/comic/script", json=body)
        return r.get_json()

    def test_missing_brief_is_400(self):
        r = self.c.post("/api/comic/script", json={"brief": "  "})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    def test_unknown_job_is_404(self):
        r = self.c.get("/api/comic/script_status?job=nope")
        self.assertEqual(r.status_code, 404)

    def test_returns_job_and_finishes_with_script(self):
        fake = {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT), \
                mock.patch.object(comic_agent, "fix_script", return_value=fake):
            d = self._post(panels=1)
            self.assertTrue(d["ok"])
            self.assertTrue(d["job"])
            out = self._wait(d["job"])
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["script"], GOOD_SCRIPT)
        self.assertEqual(out["task"], "C20261011-01")
        # 剧本必须真落盘（后面的渲染阶段读的就是这个文件）
        with open(os.path.join(self.tmp, "C20261011-01", "script.md"),
                  encoding="utf-8") as f:
            self.assertIn("画面: 1girl", f.read())

    def test_provider_and_model_forwarded(self):
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(provider="deepseek", model="deepseek-v4-flash")
            self._wait(d["job"])
        kw = m.call_args.kwargs
        self.assertEqual(kw.get("provider"), "deepseek")
        self.assertEqual(kw.get("model"), "deepseek-v4-flash")

    def test_skip_search_defaults_on(self):
        """不传 no_search 就是跳过查库（2026-10-22 用户要的默认）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1)
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("no_search"), True)

    def test_friend_cannot_turn_search_back_on(self):
        """群友版写死不查库（2026-12-05 用户拍板）：前端传 false 也不算数。"""
        fake = {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_api, "_qq", return_value="546587874"), \
                mock.patch.object(comic_quota, "limits",
                                  return_value={"script": 99, "max_panels": 30}), \
                mock.patch.object(comic_agent, "write_script",
                                  return_value=GOOD_SCRIPT) as m, \
                mock.patch.object(comic_agent, "fix_script", return_value=fake):
            d = self._post(panels=1, no_search=False)
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("no_search"), True)

    def test_skip_search_can_be_turned_off(self):
        """显式传 false 才走原来的查库流程（站主页面取消勾选）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1, no_search=False)
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("no_search"), False)

    def test_skip_search_string_false(self):
        """字符串 "false" 不能被 bool() 当成真（老坑，这里钉一下）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1, no_search="false")
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("no_search"), False)

    def test_pov_mode_defaults_to_v2(self):
        """不传视角模式 = V2（2026-12-05 用户拍板换的默认档；V1 仍可显式选）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1)
            self._wait(d["job"])
        self.assertEqual(m.call_args.kwargs.get("pov_mode"), "pov_v3")

    def test_pov_v1_can_still_be_chosen(self):
        """原版 POV 只是不再是默认，显式选它必须原样传下去。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1, pov_mode="pov")
            self._wait(d["job"])
        self.assertEqual(m.call_args.kwargs.get("pov_mode"), "pov")

    def test_free_uses_silver_once_without_fix(self):
        """free 走 silver 一次 API，不能再调用旧编剧或补正。"""
        with mock.patch("app.features.comic.silver_comic.write_script_detail",
                        return_value=SILVER_DETAIL) as s, \
                mock.patch.object(comic_agent, "write_script") as w, \
                mock.patch.object(comic_agent, "fix_script") as f:
            d = self._post(panels=1, pov_mode="free", silver_mode="bubble")
            out = self._wait(d["job"])
        self.assertEqual(s.call_args.kwargs.get("mode"), "bubble")
        self.assertEqual(s.call_args.kwargs.get("panels"), 1)
        w.assert_not_called()
        f.assert_not_called()
        self.assertEqual(out.get("pov_mode"), "free")
        self.assertEqual(out.get("fix", {}).get("status"), "silver")
        # 固定部分 / 逐格动态部分要单独带出来给界面分栏
        self.assertEqual(out.get("silver", {}).get("fixed"),
                         SILVER_DETAIL["fixed"])

    def test_third_is_same_silver_route(self):
        """third 只是旧名称，实际与 free 共用 silver 路线。"""
        with mock.patch("app.features.comic.silver_comic.write_script_detail",
                        return_value=SILVER_DETAIL) as s, \
                mock.patch.object(comic_agent, "fix_script") as f:
            d = self._post(panels=1, pov_mode="third")
            out = self._wait(d["job"])
        self.assertEqual(s.call_args.kwargs.get("mode"), "no_bubble")
        f.assert_not_called()
        self.assertEqual(out.get("pov_mode"), "third")

    def test_fifty_panels_reach_silver_without_being_clamped_to_30(self):
        """50 格要能真的传下去（2026-10-22 用户实报「要 50 页根本没法生成」）。

        这里原来写死 `min(30, panels)`，界面填 50 也会被悄悄截成 30 格剧本——
        格数对不上，后面每一格都会跟剧本错位。
        """
        with mock.patch("app.features.comic.silver_comic.write_script_detail",
                        return_value=SILVER_DETAIL) as s:
            d = self._post(panels=50, pov_mode="free")
            self._wait(d["job"])
        self.assertEqual(s.call_args.kwargs.get("panels"), 50)

    def test_pov_still_uses_writer_and_fixer(self):
        """POV 保持原有编剧 + 补正链路。"""
        fake = {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as w, \
                mock.patch.object(comic_agent, "fix_script", return_value=fake) as f:
            d = self._post(panels=1, pov_mode="pov")
            self._wait(d["job"])
        self.assertEqual(w.call_args.kwargs.get("pov_mode"), "pov")
        self.assertEqual(f.call_args.kwargs.get("pov_mode"), "pov")

    def test_pov_mode_persisted_to_task_dir(self):
        """模式必须落盘：之后单独触发的「重新补正」「修订助手」要读它。"""
        fake = {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT), \
                mock.patch.object(comic_agent, "fix_script", return_value=fake):
            d = self._post(panels=1, pov_mode="pov")
            self._wait(d["job"])
        fp = os.path.join(self.tmp, "C20261011-01", "mode.json")
        self.assertTrue(os.path.isfile(fp))
        import json as _json
        with open(fp, encoding="utf-8") as fh:
            self.assertEqual(_json.load(fh)["pov_mode"], "pov")

    def test_third_mode_is_persisted(self):
        """third 使用 silver 后仍要把模式落盘，供后续任务 UI 识别。"""
        with mock.patch("app.features.comic.silver_comic.write_script_detail",
                        return_value=SILVER_DETAIL):
            d = self._post(panels=1, pov_mode="third")
            self._wait(d["job"])
        import json as _json
        with open(os.path.join(self.tmp, "C20261011-01", "mode.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(_json.load(fh)["pov_mode"], "third")

    def test_pov_v3_is_a_valid_mode(self):
        """V3 是合并后的默认档：要原样传给编剧 / 补正，并落盘（不能被退回 pov）。"""
        fake = {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as w, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=fake) as f:
            d = self._post(panels=1, pov_mode="pov_v3")
            self._wait(d["job"])
        self.assertEqual(w.call_args.kwargs.get("pov_mode"), "pov_v3")
        self.assertEqual(f.call_args.kwargs.get("pov_mode"), "pov_v3")
        import json as _json
        with open(os.path.join(self.tmp, "C20261011-01", "mode.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(_json.load(fh)["pov_mode"], "pov_v3")

    def test_unknown_pov_mode_falls_back_to_v3(self):
        """认不出来的值一律退回默认档（2026-12-08 起默认是 pov_v3）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1, pov_mode="乱写")
            self._wait(d["job"])
        self.assertEqual(m.call_args.kwargs.get("pov_mode"), "pov_v3")

    def test_legacy_pov_ids_are_aliased_to_v3(self):
        """合并前的旧 id（pov_v2 / pov_switch）要映射成 v3，不能退回默认或原版。

        历史 mode.json 里还留着这两个值；不映射的话「重新补正」「修订助手」会
        拿错规则段去改旧稿（这是 2026-12-08 合并时最容易漏的一处）。
        """
        for old in ("pov_v2", "pov_switch"):
            with mock.patch.object(comic_agent, "write_script",
                                   return_value=GOOD_SCRIPT) as m:
                d = self._post(panels=1, pov_mode=old)
                self._wait(d["job"])
            self.assertEqual(m.call_args.kwargs.get("pov_mode"), "pov_v3")

    def _fake_fix(self):
        return {"text": GOOD_SCRIPT, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "warnings": [], "audit": [],
                "skipped": False, "model": ""}

    def test_safe_mode_defaults_off(self):
        """不传 safe_mode = 关：编剧 / 补正都收到 False，行为与现状一致。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as w, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=self._fake_fix()) as f:
            d = self._post(panels=1)
            self._wait(d["job"])
        self.assertIs(w.call_args.kwargs.get("safe_mode"), False)
        self.assertIs(f.call_args.kwargs.get("safe_mode"), False)

    def test_safe_mode_forwarded_and_persisted(self):
        """开了安全模式：编剧 / 补正都收到 True，且落进 mode.json 供重跑 / 修订回读。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as w, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=self._fake_fix()) as f:
            d = self._post(panels=1, safe_mode=True)
            self._wait(d["job"])
        self.assertIs(w.call_args.kwargs.get("safe_mode"), True)
        self.assertIs(f.call_args.kwargs.get("safe_mode"), True)
        with open(os.path.join(self.tmp, "C20261011-01", "mode.json"),
                  encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["safe_mode"])

    def test_safe_mode_string_false(self):
        """字符串 "false" 不能被 bool() 当成真（与 no_search 同一个老坑）。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(panels=1, safe_mode="false")
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("safe_mode"), False)

    def test_friend_cannot_turn_safe_mode_on(self):
        """安全模式是站主自用开关：群友请求传 True 也被后端闸成 False。"""
        with mock.patch.object(comic_api, "_qq", return_value="546587874"), \
                mock.patch.object(comic_quota, "limits",
                                  return_value={"script": 99, "max_panels": 30}), \
                mock.patch.object(comic_agent, "write_script",
                                  return_value=GOOD_SCRIPT) as m, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=self._fake_fix()):
            d = self._post(panels=1, safe_mode=True)
            self._wait(d["job"])
        self.assertIs(m.call_args.kwargs.get("safe_mode"), False)

    def test_prev_story_forwarded(self):
        """接上一集：后端抽它的气泡+旁白当前情，画面行不许带进去。

        画面行是发色/服饰/景别/灯光，给生图用的；带进前情既费字数，还会让
        编剧把上一集的衣服照抄到这一集（换了场景就该换装）。
        """
        prev_dir = os.path.join(self.tmp, "C20261011-00")
        os.makedirs(prev_dir)
        with open(os.path.join(prev_dir, "script.md"), "w", encoding="utf-8") as f:
            f.write("# 标题：上集\n\n## 01\n画面: 1girl, solo, navy skirt, close-up\n"
                    "气泡: （女）前情台词\n标签1: 前情旁白\n")
        with mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp), \
             mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(prev="C20261011-00")
            self._wait(d["job"])
        prev = m.call_args.kwargs.get("prev")
        self.assertIn("前情台词", prev)
        self.assertIn("前情旁白", prev)
        self.assertNotIn("navy skirt", prev)
        # 链条也记一笔，下一集的下拉里看得出来
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "C20261011-01",
                                                    "prev.txt")))

    def _mk_ep(self, name, said, parent=""):
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "script.md"), "w", encoding="utf-8") as f:
            f.write("# 标题：%s\n\n## 01\n画面: 1girl, solo\n气泡: （女）%s\n标签1: 旁白\n"
                    % (name, said))
        if parent:
            with open(os.path.join(d, "prev.txt"), "w", encoding="utf-8") as f:
                f.write(parent + "\n")
        return d

    def test_prev_chain_walks_parents(self):
        """接整条线（2026-12-13）：顺着 prev.txt 往上追，更早几集的前情也要在。

        原来只读直接上一集，第三集看不到第一集讲什么；连载需求下这是硬伤。
        """
        self._mk_ep("C20261101-01", "第一集台词")
        self._mk_ep("C20261101-02", "第二集台词", "C20261101-01")
        self._mk_ep("C20261101-03", "第三集台词", "C20261101-02")
        with mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp), \
             mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(prev="C20261101-03")
            self._wait(d["job"])
        prev = m.call_args.kwargs.get("prev")
        for said in ("第一集台词", "第二集台词", "第三集台词"):
            self.assertIn(said, prev)
        # 时间顺序：最早那集排在前面，并带集号锚
        self.assertIn("### 第 1 集", prev)
        self.assertLess(prev.index("第一集台词"), prev.index("第三集台词"))
        # 画面行同样不能因为上溯而漏进来
        self.assertNotIn("1girl, solo", prev)

    def test_prev_chain_survives_cycle(self):
        """prev.txt 被手改成环时不能死循环：每个任务只看一次，读完就停。"""
        self._mk_ep("C20261102-01", "环甲", "C20261102-02")
        self._mk_ep("C20261102-02", "环乙", "C20261102-01")
        with mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp), \
             mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(prev="C20261102-02")
            self._wait(d["job"])
        prev = m.call_args.kwargs.get("prev") or ""
        self.assertIn("环乙", prev)
        self.assertIn("环甲", prev)
        self.assertEqual(1, prev.count("环甲"))

    def test_unknown_prev_falls_back_to_plain_episode(self):
        with mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp), \
             mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(prev="C20990101-99")
            self._wait(d["job"])
        self.assertEqual("", m.call_args.kwargs.get("prev"))

    def test_empty_provider_stays_none(self):
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT) as m:
            d = self._post(provider="", model="")
            self._wait(d["job"])
        kw = m.call_args.kwargs
        self.assertIsNone(kw.get("provider"))
        self.assertIsNone(kw.get("model"))

    def test_task_dir_named_with_script_title(self):
        """建目录时把剧本标题传下去（2026-10-18 用户要的「编号后面加标题」）。

        用户是在资源管理器里翻 `漫画_C20261018-0X` 认不出是哪一集才提的这个需求，
        所以标题必须真的传进 `_next_task_dir`，不是只在界面上显示。
        """
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT):
            d = self._post(panels=1)
            self._wait(d["job"])
        self.assertEqual("测试", self.last_title)

    def test_title_taken_from_fixed_script_not_original(self):
        """标题取**补正后**的稿子：补正员有权改标题，目录该跟着最终稿走。"""
        fixed = "# 标题：改过的标题\n\n## 01\n画面: 1girl, solo, pov\n气泡: 一\n标签1: x\n"
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT), \
             mock.patch.object(comic_agent, "fix_script",
                               return_value={"text": fixed, "issues": [],
                                             "diff": [], "adopted": True,
                                             "status": "ok", "warnings": [],
                                             "audit": [], "skipped": False,
                                             "model": ""}):
            d = self._post(panels=1)
            self._wait(d["job"])
        self.assertEqual("改过的标题", self.last_title)

    def test_failure_reported_as_error(self):
        with mock.patch.object(comic_agent, "write_script",
                               side_effect=RuntimeError("连写 2 次都不合格")):
            d = self._post()
            out = self._wait(d["job"])
        self.assertEqual(out["state"], "error")
        self.assertIn("不合格", out["error"])

    def test_progress_log_surfaces(self):
        def fake(brief, panels=3, character="", provider=None, model=None,
                 progress=None, **kw):
            if progress:
                progress("search_tags(手)")
                progress("search_tags(眼泪)")
            return GOOD_SCRIPT

        with mock.patch.object(comic_agent, "write_script", side_effect=fake):
            d = self._post()
            out = self._wait(d["job"])
        self.assertEqual(out["state"], "done")
        self.assertIn("search_tags(眼泪)", out["log"])

    def test_job_carries_fix_report_and_keeps_original_draft(self):
        """补正是编剧之后的**独立一步**：采纳的补正稿成为 script.md，
        编剧原稿另存 script_original.md，job 里带补正报告给页面显示。

        没有原稿就没法回退、也没法幂等重跑补正（重跑要从原稿重来）。
        """
        fixed = GOOD_SCRIPT.replace("画面: 1girl, solo",
                                    "画面: 1girl, solo, black hair, twintails")
        fake_fix = {"text": fixed, "issues": [], "adopted": True,
                    "diff": [{"no": "01", "changed": ["scene"],
                              "before": {"scene": "1girl, solo"},
                              "after": {"scene": "1girl, solo, black hair"}}],
                    "status": "ok", "audit": [],
                    "warnings": [], "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT), \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=fake_fix) as fm:
            d = self._post()
            out = self._wait(d["job"])
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["script"], fixed)
        self.assertEqual(out["original"], GOOD_SCRIPT)
        self.assertTrue(out["fix"]["adopted"])
        self.assertEqual(out["fix"]["diff"][0]["no"], "01")
        # 补正报告要落盘（页面靠 status 读 fix.json，重启 Flask 也得还在）
        self.assertTrue(os.path.isfile(
            os.path.join(self.tmp, "C20261011-01", "fix.json")))
        # brief 也要落盘：手动重跑补正要拿它当「原始需求」
        with open(os.path.join(self.tmp, "C20261011-01", "brief.txt"),
                  encoding="utf-8") as f:
            self.assertIn("公交站被抓包", f.read())
        # 补正要拿到 brief（凭空人名判据靠它当白名单）
        self.assertEqual(fm.call_args.args[0], "公交站被抓包")

    def test_fix_failure_does_not_kill_the_script_job(self):
        """补正炸了不能让编剧任务失败——补正是加分项，剧本还在就该交出来。"""
        with mock.patch.object(comic_agent, "write_script",
                               return_value=GOOD_SCRIPT), \
                mock.patch.object(comic_agent, "fix_script",
                                  side_effect=RuntimeError("补正模型全挂了")):
            d = self._post()
            out = self._wait(d["job"])
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["script"], GOOD_SCRIPT)
        self.assertFalse(out["fix"]["adopted"])
        self.assertEqual(out["fix"]["status"], "error")
        self.assertTrue(any("补正异常" in x for x in out["fix"]["warnings"]))


class ComicFixApiTest(unittest.TestCase):
    """内容补正的 HTTP 面：重跑（/fix）与取正文（/script_text）。

    2026-10-11 十轮加。两条都是踩出来的：
      - /fix 的底稿必须是 **script_original.md**，不是当前 script.md——重跑要
        幂等：拿补正过的稿再补一次，会把上一轮的改动当成「原稿」来比对，diff
        越滚越乱。
      - /script_text 存在的唯一理由是堵一个数据事故：补正就地改 script.md，
        而页面 textarea 里还是旧文本，用户接着点「确认开跑」会把旧文本存回去，
        补正结果整个作废。

    ⚠️ 2026-10-12 用户拍板取消补正的准入闸门（代码判据只做检测），所以补正稿
    无论还剩几条问题都**照常落地**；fix.json 里也不再是 `rejects`，而是
    `status`（ok / empty / unparseable / structure / nochange / error）+ `audit`。
    """

    DRAFT = "# 标题：t\n\n## 01\n画面: 1girl, twintails\n气泡: 一\n标签1: 甲\n"
    FIXED = "# 标题：t\n\n## 01\n画面: 1girl, black hair, twintails\n气泡: 一\n标签1: 甲\n"
    NAME = "C20261011-01"

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_fix_api_")
        self.patch_root = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self.patch_root.start()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        self.dir = os.path.join(self.tmp, self.NAME)
        os.makedirs(self.dir, exist_ok=True)
        self._write("script.md", self.FIXED)          # 当前稿＝补正过的
        self._write("script_original.md", self.DRAFT)  # 编剧原稿
        self._write("brief.txt", "妹妹离家出走\n")

    def tearDown(self):
        self.patch_root.stop()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return f.read()

    def _idle(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with comic_api._JOBS_LOCK:
                j = dict(comic_api._JOBS.get(self.dir) or {})
            if not j.get("phase"):
                return j
            time.sleep(0.02)
        self.fail("补正后台任务超时未结束")

    def test_unknown_task_is_404(self):
        r = self.c.post("/api/comic/fix", json={"task": "nope"})
        self.assertEqual(r.status_code, 404)

    def test_missing_brief_is_400(self):
        """老目录没 brief.txt，也不带 brief → 明确报错，别拿空需求去问模型。"""
        os.remove(os.path.join(self.dir, "brief.txt"))
        r = self.c.post("/api/comic/fix", json={"task": self.NAME})
        self.assertEqual(r.status_code, 400)
        self.assertIn("brief", r.get_json()["error"])

    def test_refix_reads_mode_from_task_dir(self):
        """「重新补正」是之后单独触发的：模式只能从任务目录读，读不到就退回 pov。

        不读 mode.json 的后果很具体：作者用自由视角写好的双人剧本，点一下
        「重新补正」就被 POV 规则改回单人（画面里那第二个人整个消失）。
        """
        import json as _json
        self._write("mode.json", _json.dumps({"pov_mode": "free"}))
        fake = {"text": self.FIXED, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script",
                               return_value=fake) as m:
            self.c.post("/api/comic/fix", json={"task": self.NAME})
            self._idle()
        self.assertEqual(m.call_args.kwargs.get("pov_mode"), "free")

    def test_refix_without_mode_file_uses_pov(self):
        fake = {"text": self.FIXED, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script",
                               return_value=fake) as m:
            self.c.post("/api/comic/fix", json={"task": self.NAME})
            self._idle()
        self.assertEqual(m.call_args.kwargs.get("pov_mode"), "pov")

    def test_refix_reads_safe_mode_from_task_dir(self):
        """「重新补正」回读任务目录的安全模式开关（与视角模式同一份 mode.json）。"""
        import json as _json
        self._write("mode.json", _json.dumps({"pov_mode": "free",
                                              "safe_mode": True}))
        fake = {"text": self.FIXED, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script",
                               return_value=fake) as m:
            self.c.post("/api/comic/fix", json={"task": self.NAME})
            self._idle()
        self.assertIs(m.call_args.kwargs.get("safe_mode"), True)

    def test_refix_without_safe_mode_is_off(self):
        """老任务 / 没写过安全模式：重跑补正退回关闭。"""
        fake = {"text": self.FIXED, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script",
                               return_value=fake) as m:
            self.c.post("/api/comic/fix", json={"task": self.NAME})
            self._idle()
        self.assertIs(m.call_args.kwargs.get("safe_mode"), False)

    def test_uses_original_draft_as_base(self):
        fake = {"text": self.FIXED, "issues": [], "diff": [], "adopted": False,
                "status": "nochange", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script",
                               return_value=fake) as m:
            r = self.c.post("/api/comic/fix", json={"task": self.NAME})
            self.assertTrue(r.get_json()["ok"])
            self._idle()
        # 底稿必须是编剧原稿，不是已经补正过的当前稿
        self.assertEqual(m.call_args.args[1], self.DRAFT)

    def test_rewrites_script_and_writes_report(self):
        fake = {"text": self.FIXED, "issues": [{"no": "01",
                                                "kind": "missing_hair_color",
                                                "detail": "缺发色"}],
                "diff": [{"no": "01", "changed": ["scene"],
                          "before": {"scene": "1girl, twintails"},
                          "after": {"scene": "1girl, black hair, twintails"}}],
                "adopted": True, "status": "ok", "audit": [], "warnings": [],
                "skipped": False, "model": ""}
        with mock.patch.object(comic_agent, "fix_script", return_value=fake):
            self.c.post("/api/comic/fix", json={"task": self.NAME})
            self._idle()
        # 落盘时统一补一个结尾换行，比对前先 strip
        self.assertEqual(self._read("script.md").strip(), self.FIXED.strip())
        # fix.json 不能带全文（只放清单与 diff，页面每 2 秒读一次）
        import json
        report = json.loads(self._read("fix.json"))
        self.assertTrue(report["adopted"])
        self.assertNotIn("text", report)
        self.assertTrue(report["at"])

    def test_status_exposes_the_fix_report(self):
        import json
        self._write("fix.json", json.dumps({"adopted": True, "diff": []},
                                           ensure_ascii=False))
        d = self.c.get("/api/comic/status?task=" + self.NAME).get_json()
        self.assertTrue(d["fix"]["adopted"])

    def test_status_fix_is_null_for_old_tasks(self):
        d = self.c.get("/api/comic/status?task=" + self.NAME).get_json()
        self.assertIsNone(d["fix"])

    def test_script_text_returns_current_and_original(self):
        d = self.c.get("/api/comic/script_text?task=" + self.NAME).get_json()
        self.assertEqual(d["script"], self.FIXED)
        self.assertEqual(d["original"], self.DRAFT)

    def test_conflicts_with_a_running_job(self):
        with comic_api._JOBS_LOCK:
            comic_api._JOBS[self.dir] = {"phase": "bubble", "error": None}
        r = self.c.post("/api/comic/fix", json={"task": self.NAME})
        self.assertEqual(r.status_code, 409)


class ComicManualApiTest(unittest.TestCase):
    """手动修复入口：/manual（手输指令跑 qwen）、/upload（顶替底图）、
    以及 /bubble 对**已完成**格开放（从底图重画＝改坏后的回退路）。

    2026-10-11 加。用户的原始诉求：「手动输入我的要求，然后手动进行 qwen 的
    调用来修复问题，不然现在结束了我也无法解决问题；以及手动添加原始的底图」。
    """

    # 02 特意带 `气泡2`：/prompt 的 split 跟随要拿「有第二句台词」的格才看得出
    # 差别（没有气泡2 的格，两套模板拼出来是同一段）。
    SCRIPT = ("# 标题：t\n\n## 01\n画面: 1girl, solo\n气泡: 一\n标签1: 甲\n"
              "\n## 02\n画面: 1girl, solo\n气泡: 二\n气泡2: 二之二\n标签1: 乙\n")
    NAME = "C20261011-01"

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_manual_api_")
        # _task_dir 是拿 _COMICS_ROOT 拼的，不钉到临时目录就会去动真实 comics/
        self.patch_root = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self.patch_root.start()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        self.dir = os.path.join(self.tmp, self.NAME)
        os.makedirs(os.path.join(self.dir, "raw"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "final"), exist_ok=True)
        with open(os.path.join(self.dir, "script.md"), "w", encoding="utf-8") as f:
            f.write(self.SCRIPT)
        meta, panels = comic.parse_script(os.path.join(self.dir, "script.md"))
        task = comic.Task(os.path.join(self.dir, "script.md"), meta, panels)
        task.panels[0].state = "done"           # 已完成是这次要打通的场景
        task.save_state()

    def tearDown(self):
        self.patch_root.stop()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _idle(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with comic_api._JOBS_LOCK:
                j = dict(comic_api._JOBS.get(self.dir) or {})
            if not j.get("phase"):
                return j
            time.sleep(0.02)
        self.fail("后台任务超时未结束")

    def test_download_falls_back_to_the_scene_image(self):
        """无气泡模式没有 final/：成品就是 raw/ 的场景图，不能给个空 zip。

        2026-10-22 用户跑完 50 格点「下载成品 zip」，拿到 0 字节文件——后端原来
        只打 final/，而无气泡压根不生成 final/。
        """
        with open(os.path.join(self.dir, "raw", "01_raw.png"), "wb") as f:
            f.write(b"\x89PNG fake body")
        r = self.c.get("/api/comic/download?task=" + self.NAME)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("Content-Type"), "application/zip")
        z = zipfile.ZipFile(io.BytesIO(r.data))
        self.assertEqual(z.namelist(), ["01_final.png"])

    def test_final_wins_over_the_scene_image(self):
        """已经加过气泡的格，打包必须用 final/，不能用回底图。"""
        with open(os.path.join(self.dir, "raw", "01_raw.png"), "wb") as f:
            f.write(b"raw")
        with open(os.path.join(self.dir, "final", "01_final.png"), "wb") as f:
            f.write(b"final")
        r = self.c.get("/api/comic/download?task=" + self.NAME)
        z = zipfile.ZipFile(io.BytesIO(r.data))
        self.assertEqual(z.read("01_final.png"), b"final")

    def test_download_without_any_image_is_404_not_an_empty_zip(self):
        """空 zip 也有 22 字节，拿 nbytes 判空是失效的——必须数文件。"""
        r = self.c.get("/api/comic/download?task=" + self.NAME)
        self.assertEqual(r.status_code, 404)
        self.assertIn("还没有任何图", r.get_json()["error"])

    def test_save_persists_silver_parts_so_edits_survive_a_refresh(self):
        """手改的固定/动态部分要跟着 script.md 一起存进 fix.json。

        界面分栏是从 fix.json 的 silver 段还原的：只写 script.md 的话，改完保存、
        一刷新分栏就退回**生成时**的原稿，再点保存直接把改动覆盖掉（2026-10-22）。
        """
        r = self.c.post("/api/comic/save", json={
            "task": self.NAME, "script": self.SCRIPT,
            "silver": {"title": "改过的标题",
                       "fixed": "1girl, 1boy, edited girl, edited boy",
                       "dynamics": ["a room", "a street"],
                       "bubbles": [{"bubble": "", "bubble2": ""},
                                   {"bubble": "二", "bubble2": ""}]}})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        with open(os.path.join(self.dir, "fix.json"), encoding="utf-8") as f:
            fix = json.load(f)
        self.assertEqual(fix["silver"]["fixed"],
                         "1girl, 1boy, edited girl, edited boy")
        self.assertEqual(fix["silver"]["dynamics"], ["a room", "a street"])
        self.assertEqual(fix["silver"]["title"], "改过的标题")

    def test_save_without_silver_keeps_fix_json_untouched(self):
        """pov 路线（或老界面）不传 silver 时，别把已有 fix.json 搅坏。"""
        fp = os.path.join(self.dir, "fix.json")
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"status": "nochange", "adopted": False}, f)
        r = self.c.post("/api/comic/save",
                        json={"task": self.NAME, "script": self.SCRIPT})
        self.assertEqual(r.status_code, 200)
        with open(fp, encoding="utf-8") as f:
            fix = json.load(f)
        self.assertNotIn("silver", fix)
        self.assertEqual(fix["status"], "nochange")

    def _load(self):
        return comic_api._load_task(self.dir)

    # ── /manual ────────────────────────────────────────

    def test_manual_rejects_empty_prompt(self):
        r = self.c.post("/api/comic/manual",
                        json={"task": self.NAME, "no": "01", "prompt": "   "})
        self.assertEqual(r.status_code, 400)
        self.assertIn("改什么", r.get_json()["error"])

    def test_manual_unknown_panel_is_404(self):
        r = self.c.post("/api/comic/manual",
                        json={"task": self.NAME, "no": "09", "prompt": "改"})
        self.assertEqual(r.status_code, 404)

    def test_manual_passes_prompt_and_denoise(self):
        with mock.patch.object(comic, "render_manual") as m:
            r = self.c.post("/api/comic/manual",
                            json={"task": self.NAME, "no": "1", "prompt": "把字改清楚",
                                  "denoise": "0.35"})
            self.assertTrue(r.get_json()["ok"])
            self._idle()
        args = m.call_args.args
        self.assertEqual(args[1].no, "01")          # no 补零成两位
        self.assertEqual(args[2], "把字改清楚")
        self.assertEqual(args[3], "0.35")

    def test_manual_denoise_defaults_to_pipeline_value(self):
        with mock.patch.object(comic, "render_manual") as m:
            self.c.post("/api/comic/manual",
                        json={"task": self.NAME, "no": "01", "prompt": "改"})
            self._idle()
        self.assertEqual(m.call_args.args[3], comic.I2I_DENOISE)

    def test_manual_conflicts_with_a_running_job(self):
        with comic_api._JOBS_LOCK:
            comic_api._JOBS[self.dir] = {"phase": "bubble", "error": None}
        r = self.c.post("/api/comic/manual",
                        json={"task": self.NAME, "no": "01", "prompt": "改"})
        self.assertEqual(r.status_code, 409)

    def test_manual_error_lands_in_job_status(self):
        with mock.patch.object(comic, "render_manual",
                               side_effect=RuntimeError("ComfyUI 没在线")):
            self.c.post("/api/comic/manual",
                        json={"task": self.NAME, "no": "01", "prompt": "改"})
            j = self._idle()
        self.assertIn("ComfyUI", j.get("error") or "")

    # ── /bubble 对完成格开放 ────────────────────────────

    def test_bubble_accepts_done_panel_with_redo(self):
        with mock.patch.object(comic, "run") as m:
            r = self.c.post("/api/comic/bubble",
                            json={"task": self.NAME, "no": "01"})
            d = r.get_json()
            self.assertTrue(d["ok"])
            self.assertTrue(d["redo"])          # done 的格必须走 redo 才进得了阶段二
            self._idle()
        self.assertTrue(m.call_args.kwargs.get("redo"))

    def test_bubble_still_rejects_pending_panel(self):
        r = self.c.post("/api/comic/bubble",
                        json={"task": self.NAME, "no": "02"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("还没有场景图", r.get_json()["error"])

    def test_bubble_split_flag_is_passed_through(self):
        """`split` 决定这一格走一遍还是两遍——画崩了才切两遍。

        默认必须是一遍（2026-10-11 合并掉的第二次 i2i 就是靠这个默认值省下来的）。
        """
        with mock.patch.object(comic, "run") as m:
            r = self.c.post("/api/comic/bubble",
                            json={"task": self.NAME, "no": "01", "split": True})
            self.assertTrue(r.get_json()["split"])
            self._idle()
        self.assertTrue(m.call_args.kwargs.get("split_bubbles"))

    def test_bubble_split_defaults_to_one_pass(self):
        with mock.patch.object(comic, "run") as m:
            r = self.c.post("/api/comic/bubble",
                            json={"task": self.NAME, "no": "01"})
            self.assertFalse(r.get_json()["split"])
            self._idle()
        self.assertFalse(m.call_args.kwargs.get("split_bubbles"))

    # ── /prompt（看清并手改发给 qwen 的文字）────────────

    def test_prompt_endpoint_returns_the_exact_text_sent_to_qwen(self):
        """取出来的必须**一字不差**就是 bubble_prompt() 的输出。

        用户 2026-10-11：「我需要看到完整的发给 qwen 的文字的内容是什么，我可以
        进行修改」。所以这条链上不许有任何二次包装——一旦这里加工过，界面上看到
        的是 A、真正跑出去的是 B，用户改了半天改的是个影子。
        """
        d = self.c.get("/api/comic/prompt?task=%s&no=1" % self.NAME).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["no"], "01")             # no 补零成两位
        panel = next(p for p in self._load().panels if p.no == "01")
        self.assertEqual(d["prompt"], panel.bubble_prompt(split=False))

    def test_prompt_endpoint_follows_the_split_switch(self):
        """split 跟着界面上的画法下拉走。

        一格有没有第二句台词，拼出来的是**两套模板**；不跟随的话用户看着一遍画完
        的文字、实际按分开画跑，改的字落不到该落的地方。
        """
        a = self.c.get("/api/comic/prompt?task=%s&no=02&split=0" % self.NAME).get_json()
        b = self.c.get("/api/comic/prompt?task=%s&no=02&split=1" % self.NAME).get_json()
        self.assertFalse(a["split"])
        self.assertTrue(b["split"])
        self.assertNotEqual(a["prompt"], b["prompt"])

    def test_prompt_unknown_panel_is_404(self):
        r = self.c.get("/api/comic/prompt?task=%s&no=09" % self.NAME)
        self.assertEqual(r.status_code, 404)

    def test_bubble_prompt_override_goes_straight_to_render_bubble(self):
        """手改的提示词走**单格直跑**，且原样交给 render_bubble。

        不能走 comic.run——那是「按剧本逐格跑」的批处理，提示词由它自己按模板拼，
        没有「这一格换一段文字」的入口。
        """
        mine = '在画面左上角添加一个对话框，里面写 "我改过的"。'
        with mock.patch.object(comic, "render_bubble") as m, \
                mock.patch.object(comic, "run") as run:
            d = self.c.post("/api/comic/bubble",
                            json={"task": self.NAME, "no": "01",
                                  "prompt": mine}).get_json()
            self.assertTrue(d["ok"])
            self.assertTrue(d.get("override"))
            self._idle()
        self.assertFalse(run.called, "手改提示词不该走 comic.run")
        self.assertEqual(m.call_args.kwargs.get("prompt"), mine)

    def test_bubble_prompt_override_keeps_the_split_flag(self):
        # 用 01（setUp 里置成 done）——02 还是 pending，没有场景图，压根到不了
        # render_bubble（那条 400 由 test_bubble_still_rejects_pending_panel 管）。
        with mock.patch.object(comic, "render_bubble") as m:
            self.c.post("/api/comic/bubble",
                        json={"task": self.NAME, "no": "01", "prompt": "改",
                              "split": True})
            self._idle()
        self.assertTrue(m.call_args.kwargs.get("split"))

    def test_bubble_rejects_override_for_all_panels(self):
        """no=all 时把同一段手改文字套到每一格上是灾难，直接拒。

        「全部」是批处理，每一格的台词都不一样——用户改的那段只对某一格有意义。
        """
        r = self.c.post("/api/comic/bubble",
                        json={"task": self.NAME, "no": "all", "prompt": "改"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("单格", r.get_json()["error"])

    def test_bubble_prompt_override_conflicts_with_a_running_job(self):
        with comic_api._JOBS_LOCK:
            comic_api._JOBS[self.dir] = {"phase": "bubble", "error": None}
        r = self.c.post("/api/comic/bubble",
                        json={"task": self.NAME, "no": "01", "prompt": "改"})
        self.assertEqual(r.status_code, 409)

    # ── /upload ────────────────────────────────────────

    def test_upload_replaces_raw_and_drops_stale_final(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, "JPEG")   # 故意给 jpg
        buf.seek(0)
        task = self._load()
        with open(task.final_path(task.panels[0]), "wb") as f:
            f.write(b"OLDFINAL")
        r = self.c.post("/api/comic/upload",
                        data={"task": self.NAME, "no": "01",
                              "file": (buf, "base.jpg")},
                        content_type="multipart/form-data")
        self.assertTrue(r.get_json()["ok"], r.get_json())
        task = self._load()
        p = task.panels[0]
        # 统一转成真 PNG：.png 后缀配 jpg 字节会让 img 端点的 content-type 撒谎
        with open(task.raw_path(p), "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        self.assertEqual(p.state, "rendered")       # 换底图 → 旧的成品作废
        self.assertFalse(os.path.isfile(task.final_path(p)))

    def test_upload_rejects_non_image(self):
        r = self.c.post("/api/comic/upload",
                        data={"task": self.NAME, "no": "01",
                              "file": (io.BytesIO(b"not an image"), "x.png")},
                        content_type="multipart/form-data")
        self.assertEqual(r.status_code, 400)
        self.assertIn("读不出来", r.get_json()["error"])

    def test_upload_unknown_panel_is_404(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buf, "PNG")
        buf.seek(0)
        r = self.c.post("/api/comic/upload",
                        data={"task": self.NAME, "no": "09", "file": (buf, "x.png")},
                        content_type="multipart/form-data")
        self.assertEqual(r.status_code, 404)

    # ── status 的 rev（图片指纹）────────────────────────

    def test_status_exposes_a_rev_per_panel(self):
        """每格要带 `rev`：前端逐格 diff 靠它发现「图被就地重写」。
        手动跑 Qwen 覆盖成品时 state/seed/url 全都不变，没 rev 就永远刷不出来
        （2026-10-11 用户报「重跑的结果没有给到界面」）。"""
        task = self._load()
        p = task.panels[0]
        os.makedirs(task.raw_dir, exist_ok=True)
        with open(task.raw_path(p), "wb") as f:
            f.write(b"raw")
        with open(task.final_path(p), "wb") as f:
            f.write(b"a")
        d = self.c.get("/api/comic/status?task=" + self.NAME).get_json()
        item = d["panels"][0]
        self.assertIn("rev", item)
        self.assertNotEqual(item["rev"], "0/0")     # 两张图都在，不该是空指纹

    def test_rev_changes_when_the_final_is_overwritten_in_place(self):
        """就地覆盖成品（字节数还一样）后 rev 必须变。

        同一秒内连跑两次是最常见的情形，所以指纹用毫秒 mtime——只比秒级时间
        或只比大小都可能判成「没变」，界面就会一直显示旧图。
        """
        task = self._load()
        p = task.panels[0]

        def rev():
            d = self.c.get("/api/comic/status?task=" + self.NAME).get_json()
            return d["panels"][0]["rev"]

        with open(task.final_path(p), "wb") as f:
            f.write(b"a")
        first = rev()
        time.sleep(0.01)
        with open(task.final_path(p), "wb") as f:
            f.write(b"b")                            # 同长度，只有时间戳变了
        self.assertNotEqual(first, rev())


class ComicRenderOptsApiTest(unittest.TestCase):
    """渲染参数覆盖 API（2026-10-13）：GET 回显模板默认值 / POST 存 render.json /
    reset 删掉 / 越界 400。资源清单 mock 成固定值——不依赖 ComfyUI 在不在线
    （在线时名单是真的，这里要测的是「名单里的收、名单外的拒」这条判据）。"""

    NAME = "C20261013-01"

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_render_api_")
        self.patch_root = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self.patch_root.start()
        # 清单必须盖住模板自带的 6 个 LoRA + 测试用的假角色名——不然默认值里
        # 的 star cat / cowani / reina 会被「名单校验」挡下，测的就跑偏了。
        names = [s["name"] for s in
                 comic_render_opts.defaults("anima-line")["loras"]]
        self.res = {"loras": sorted(set(names + ["char_x.safetensors"])),
                    "samplers": ["er_sde", "euler", "dpmpp_2m"],
                    "schedulers": ["simple", "karras"],
                    "upscales": ["2x_Ani4Kv2_G6i2_Compact_107500.pth",
                                 "4x_NMKD-Siax_200k.pth"],
                    "online": True}
        self.patch_res = mock.patch.object(comic_api, "_render_resources",
                                           return_value=self.res)
        self.patch_res.start()
        self.dir = os.path.join(self.tmp, self.NAME)
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, "script.md"), "w", encoding="utf-8") as f:
            f.write("# 标题：t\n\n## 01\n画面: 1girl, solo\n气泡: 一\n标签1: 甲\n")

    def tearDown(self):
        self.patch_res.stop()
        self.patch_root.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _opts(self, **kw):
        o = comic_render_opts.defaults("anima-line")
        o.update(kw)
        return o

    def test_get_returns_template_defaults_when_never_saved(self):
        r = self.c.get("/api/comic/render_opts?task=" + self.NAME)
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertFalse(d["saved"])
        # anima-line 模板 2026-12-13 改成 4 条（删 star cat/reina、双 detailer 拆成一条 0.15）
        self.assertEqual(len(d["opts"]["loras"]), 4)
        self.assertEqual(d["opts"]["base"]["sampler_name"], "er_sde")
        self.assertEqual(d["resources"]["loras"], self.res["loras"])

    def test_character_lora_is_listed_and_roundtrips(self):
        """角色 LoRA：render_opts 带候选 + 本任务当前值；保存后 GET 能读回。"""
        with open(os.path.join(self.dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"scene_skill": "anima-line", "panels": {}}, f)
        d = self.c.get("/api/comic/render_opts?task=" + self.NAME).get_json()
        self.assertGreater(len(d["characters"]), 0)
        self.assertIn("chinatsu", [c["key"] for c in d["characters"]])

        r = self.c.post("/api/comic/character", json={
            "task": self.NAME, "skill": "anima-line",
            "character_lora": "chinatsu"})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        d = self.c.get("/api/comic/render_opts?task=" + self.NAME).get_json()
        self.assertEqual(d["character_lora"], "chinatsu")

    def test_unknown_character_lora_is_400(self):
        with open(os.path.join(self.dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"scene_skill": "anima-line", "panels": {}}, f)
        r = self.c.post("/api/comic/character", json={
            "task": self.NAME, "skill": "anima-line",
            "character_lora": "no_such_character"})
        self.assertEqual(r.status_code, 400)

    def test_start_persists_character_lora_for_the_run(self):
        """确认开跑时把角色 LoRA 一起写进 state.json，后台线程才会用到。"""
        with open(os.path.join(self.dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"scene_skill": "anima-line", "panels": {}}, f)
        with mock.patch.object(comic_api, "_spawn", return_value=True):
            r = self.c.post("/api/comic/start", json={
                "task": self.NAME, "scene_skill": "anima-line",
                "exclusive": False, "character_lora": "chinatsu"})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        with open(os.path.join(self.dir, "state.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data.get("character_lora"), "chinatsu")

    def test_get_unknown_task_is_404(self):
        r = self.c.get("/api/comic/render_opts?task=C99990101-99")
        self.assertEqual(r.status_code, 404)

    def test_save_then_get_reflects_it(self):
        opts = self._opts()
        opts["loras"][0] = {"name": "char_x.safetensors", "strength": 0.75}
        opts["base"]["steps"] = 24
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        d = self.c.get("/api/comic/render_opts?task=" + self.NAME).get_json()
        self.assertTrue(d["saved"])
        self.assertEqual(d["opts"]["loras"][0]["name"], "char_x.safetensors")
        self.assertEqual(d["opts"]["base"]["steps"], 24)

    def test_lora_outside_the_list_is_400(self):
        opts = self._opts()
        opts["loras"][0] = {"name": "no_such.safetensors", "strength": 0.8}
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 400)
        self.assertIn("没有 LoRA", r.get_json()["error"])
        self.assertFalse(os.path.isfile(
            os.path.join(self.dir, "render.json")))

    def test_odd_width_is_aligned_with_a_warning(self):
        """不是 8 的倍数按 //8 对齐存下来（2026-10-18 起，ComfyUI 本来就这么截）。

        改前这里是 400 + 不落盘；用户要填 812（实际渲染就是 808），拒掉只会
        让人觉得表坏了，所以改成「对齐 + warning」，存进去的是真会跑的尺寸。
        """
        opts = self._opts(width=1001)
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["opts"]["width"], 1000)
        self.assertTrue(any("8 的倍数" in w for w in body["warnings"]))
        with open(os.path.join(self.dir, "render.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["width"], 1000)

    def test_clamped_values_come_back_with_warnings(self):
        opts = self._opts()
        opts["base"]["steps"] = 999
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["warnings"])
        self.assertEqual(r.get_json()["opts"]["base"]["steps"], 150)

    def test_reset_deletes_render_json(self):
        self.c.post("/api/comic/render_opts",
                    json={"task": self.NAME, "opts": self._opts(base={"steps": 24})})
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "reset": True})
        self.assertTrue(r.get_json()["reset"])
        self.assertFalse(os.path.isfile(
            os.path.join(self.dir, "render.json")))
        d = self.c.get("/api/comic/render_opts?task=" + self.NAME).get_json()
        self.assertFalse(d["saved"])
        self.assertEqual(d["opts"]["base"]["steps"], 20)   # 回模板默认值

    def test_upscale_save_roundtrip_and_unknown_model_400(self):
        opts = self._opts()
        opts["upscale"] = {"scale_by": 1.5,
                           "final_model": "4x_NMKD-Siax_200k.pth",
                           "final_skip": False}
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 200)
        d = self.c.get("/api/comic/render_opts?task=" + self.NAME).get_json()
        self.assertEqual(d["opts"]["upscale"]["scale_by"], 1.5)
        self.assertEqual(d["opts"]["upscale"]["final_model"],
                         "4x_NMKD-Siax_200k.pth")
        # 名单外的放大模型 → 400（事实问题，拒）
        opts["upscale"]["final_model"] = "nope.pth"
        r = self.c.post("/api/comic/render_opts",
                        json={"task": self.NAME, "opts": opts})
        self.assertEqual(r.status_code, 400)
        self.assertIn("放大模型", r.get_json()["error"])


class ComicPortraitApiTest(unittest.TestCase):
    """生图模式 API（2026-10-13）：建任务跑批次 / 轮询 / 单张换种子 / 图服务。

    comic_portrait.run 被 mock 成同步假跑——这里测的是路由层的行为（任务目录
    怎么建、409 互斥、账本怎么回给前端），不真连 ComfyUI。
    """

    NAME = "C20261013-02"

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_portrait_api_")
        self.patch_root = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self.patch_root.start()
        self.addCleanup(self.patch_root.stop)
        self.dir = os.path.join(self.tmp, self.NAME)
        os.makedirs(self.dir, exist_ok=True)

    def _fake_run(self, task_dir, brief, heroine, n, **kw):
        """假跑一批：账本 + 图落盘，和真的 run 一个形状。"""
        comic_portrait.save_meta(task_dir, brief, heroine, n)
        shots = []
        os.makedirs(comic_portrait.shots_dir(task_dir), exist_ok=True)
        for i in range(1, n + 1):
            no = "%02d" % i
            with open(comic_portrait.shot_path(task_dir, no), "wb") as f:
                f.write(b"png")
            shots.append({"no": no, "prompt": "1girl, scene %s" % no,
                          "seed": 1000 + i, "state": "rendered", "error": None})
        comic_portrait.save_prompts(task_dir, shots)
        return shots

    def test_start_creates_task_when_none_given(self):
        with mock.patch.object(comic_portrait, "run", side_effect=self._fake_run):
            r = self.c.post("/api/comic/portrait",
                            json={"brief": "花田写真", "n": 3})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["task"].startswith("C"))
        # 后台线程跑完再断言（轮询到 done）
        s = self._wait_done(d["job"])
        # 新目录真的建出来了，账本在里面
        path = os.path.join(self.tmp, d["task"])
        self.assertTrue(os.path.isfile(comic_portrait.prompts_path(path)))
        self.assertEqual(len(comic_portrait.load_prompts(path)), 3)
        # 轮询拿到 done + shots（带 URL 和指纹）
        self.assertEqual(s["state"], "done")
        self.assertEqual(len(s["shots"]), 3)
        self.assertIn("f=portraits/01.png", s["shots"][0]["url"])

    def _wait_done(self, job, tries=50):
        """轮询到批次结束（后台线程是异步的，不能 POST 完就断言）。"""
        for _ in range(tries):
            s = self.c.get("/api/comic/portrait_status?job=" + job).get_json()
            if s.get("state") != "running":
                return s
            time.sleep(0.1)
        self.fail("写真批次迟迟不结束")

    def test_existing_task_is_reused(self):
        with mock.patch.object(comic_portrait, "run", side_effect=self._fake_run):
            r = self.c.post("/api/comic/portrait",
                            json={"task": self.NAME, "brief": "天台", "n": 2})
        self.assertEqual(r.get_json()["task"], self.NAME)

    def test_missing_brief_is_400(self):
        r = self.c.post("/api/comic/portrait", json={"n": 3})
        self.assertEqual(r.status_code, 400)

    def test_second_batch_while_running_is_409(self):
        gate = threading.Event()

        def _slow_run(task_dir, brief, heroine, n, **kw):
            gate.wait(5)
            return self._fake_run(task_dir, brief, heroine, n, **kw)

        with mock.patch.object(comic_portrait, "run", side_effect=_slow_run):
            self.c.post("/api/comic/portrait",
                        json={"task": self.NAME, "brief": "a", "n": 2})
            r = self.c.post("/api/comic/portrait",
                            json={"task": self.NAME, "brief": "b", "n": 2})
            self.assertEqual(r.status_code, 409)
            gate.set()

    def test_shot_reseed_updates_ledger(self):
        comic_portrait.save_prompts(self.dir, [
            {"no": "01", "prompt": "1girl, wheat field", "seed": 111,
             "state": "error", "error": "上次炸了"}])
        with mock.patch.object(comic_portrait, "reseed_shot",
                               return_value={"no": "01", "prompt": "1girl, wheat field",
                                             "seed": 999, "state": "rendered",
                                             "error": None}):
            r = self.c.post("/api/comic/portrait_shot",
                            json={"task": self.NAME, "no": "1"})
        self.assertEqual(r.status_code, 200)
        shot = r.get_json()["shot"]
        self.assertEqual(shot["seed"], 999)
        self.assertEqual(shot["no"], "01")

    def test_shot_reseed_unknown_no_is_400(self):
        comic_portrait.save_prompts(self.dir, [
            {"no": "01", "prompt": "x", "seed": 1,
             "state": "rendered", "error": None}])
        r = self.c.post("/api/comic/portrait_shot",
                        json={"task": self.NAME, "no": "07"})
        self.assertEqual(r.status_code, 400)

    def test_img_serves_portraits_and_rejects_junk(self):
        os.makedirs(comic_portrait.shots_dir(self.dir), exist_ok=True)
        with open(comic_portrait.shot_path(self.dir, "01"), "wb") as f:
            f.write(b"png")
        ok = self.c.get("/api/comic/img?task=%s&f=portraits/01.png" % self.NAME)
        self.assertEqual(ok.status_code, 200)
        bad = self.c.get("/api/comic/img?task=%s&f=portraits/1.png" % self.NAME)
        self.assertEqual(bad.status_code, 404)
        evil = self.c.get("/api/comic/img?task=%s&f=../script.md" % self.NAME)
        self.assertEqual(evil.status_code, 404)

    def test_status_tolerates_pure_portrait_task(self):
        """没有 script.md 的纯写真任务：status 不 404，panels 空 + portraits 照返。"""
        comic_portrait.save_prompts(self.dir, [
            {"no": "01", "prompt": "1girl, wheat field", "seed": 111,
             "state": "rendered", "error": None}])
        os.makedirs(comic_portrait.shots_dir(self.dir), exist_ok=True)
        with open(comic_portrait.shot_path(self.dir, "01"), "wb") as f:
            f.write(b"png")
        r = self.c.get("/api/comic/status?task=" + self.NAME)
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["panels"], [])
        self.assertEqual(len(d["portraits"]), 1)


class TasksApiTest(unittest.TestCase):
    """历史任务列表（2026-10-18 连续剧需求）。

    剧本一直在存（每个任务目录的 script.md），但页面以前只记得 localStorage
    里那一个任务名——新建一集之后就翻不回去了。这个接口是那个下拉的数据源。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="comic_tasks_")
        self._p = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.c = main.app.test_client()
        self._mk("C20261018-9", "# 标题：第九集\n\n## 01\n画面: 1girl, solo, pov\n"
                                "气泡: （女）一\n标签1: a\n", done=1)
        self._mk("C20261018-10", "# 标题：第十集\n\n## 01\n画面: 1girl, solo, pov\n"
                                 "气泡: （女）一\n标签1: a\n\n## 02\n画面: 1girl, solo, pov\n"
                                 "气泡: （女）二\n标签1: b\n", prev="C20261018-9")
        os.makedirs(os.path.join(self.tmp, "C20261018-11"))   # 纯写真：没剧本

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, name, script, done=0, prev=""):
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        with open(os.path.join(path, "script.md"), "w", encoding="utf-8") as f:
            f.write(script)
        _, panels = comic.parse_script_text(script)
        st = {"task_id": name, "title": "", "script": "script.md",
              "updated": "2026-10-18T19:00:00",
              "panels": {p["no"]: {"state": "done" if i < done else "pending"}
                         for i, p in enumerate(panels)}}
        with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        if prev:
            with open(os.path.join(path, "prev.txt"), "w", encoding="utf-8") as f:
                f.write(prev + "\n")

    def test_lists_newest_first_numerically(self):
        d = self.c.get("/api/comic/tasks").get_json()
        self.assertTrue(d["ok"])
        names = [t["task"] for t in d["tasks"]]
        # -10 必须在 -9 前面：直接比字符串会反过来
        self.assertEqual(["C20261018-10", "C20261018-9"], names)

    def test_carries_title_panels_done_prev(self):
        t = self.c.get("/api/comic/tasks").get_json()["tasks"][0]
        self.assertEqual("第十集", t["title"])
        self.assertEqual(2, t["panels"])
        self.assertEqual(0, t["done"])
        self.assertEqual("C20261018-9", t["prev"])

    def test_done_counts_rendered_as_drawn(self):
        """「已画」= 有图就算，不是「加完气泡才算」。

        两阶段流水线里底图出来是 `rendered`、加完气泡才是 `done`。只数
        `done` 的话，一本底图全画完、气泡还没加的，列表会写「已画 0 / N 页」，
        点进去却满屏都是图（2026-11-26 用户报的就是这个）。
        """
        path = os.path.join(self.tmp, "C20261018-20")
        os.makedirs(path)
        script = ("# 标题：底图全出\n\n## 01\n画面: 1girl, solo, pov\n"
                  "气泡: （女）一\n标签1: a\n\n## 02\n画面: 1girl, solo, pov\n"
                  "气泡: （女）二\n标签1: b\n")
        with open(os.path.join(path, "script.md"), "w", encoding="utf-8") as f:
            f.write(script)
        with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"panels": {"01": {"state": "rendered"},
                                  "02": {"state": "done"}}}, f)
        rows = self.c.get("/api/comic/tasks").get_json()["tasks"]
        t = [x for x in rows if x["task"] == "C20261018-20"][0]
        self.assertEqual(2, t["done"], "rendered 的格也算已画")

    def test_dir_without_script_skipped(self):
        names = [t["task"] for t in self.c.get("/api/comic/tasks").get_json()["tasks"]]
        self.assertNotIn("C20261018-11", names)

    def test_suffixed_title_dir_sorts_by_number(self):
        """带标题的目录（`C20261018-12_加了料的饮料`）也要按 12 参与排序。

        排序正则锚了 `$` 的话，它们全解析不出来、一律掉到最后，而且是**静默**
        的——下拉看着只是"顺序怪怪的"，没人会想到是正则问题。
        """
        self._mk("C20261018-12_加了料的饮料",
                 "# 标题：加了料的饮料\n\n## 01\n画面: 1girl, solo, pov\n"
                 "气泡: （女）一\n标签1: a\n")
        names = [t["task"] for t in self.c.get("/api/comic/tasks").get_json()["tasks"]]
        self.assertEqual("C20261018-12_加了料的饮料", names[0])
        self.assertEqual("C20261018-10", names[1])

    def _shell(self, name, brief="公交站被抓包", state=False, final=False):
        """造一个「只跑过编剧」的测试空壳目录（默认固定测试 brief）。"""
        d = os.path.join(self.tmp, name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "script.md"), "w", encoding="utf-8") as f:
            f.write("# 标题：测试\n\n## 01\n画面: 1girl, solo, pov\n气泡: 一\n")
        with open(os.path.join(d, "brief.txt"), "w", encoding="utf-8") as f:
            f.write(brief)
        if state:
            with open(os.path.join(d, "state.json"), "w", encoding="utf-8") as f:
                json.dump({"panels": {}}, f)
        if final:
            os.makedirs(os.path.join(d, "final"), exist_ok=True)
        return d

    def test_测试空壳默认不进历史下拉(self):
        # 75 个 _测试 + 1 个漏网的「公交站被抓包」名字，按内容指纹都该藏
        self._shell("C20261109-67_测试")
        self._shell("C20261109-55_公交站被抓包")
        names = [t["task"] for t in self.c.get("/api/comic/tasks").get_json()["tasks"]]
        self.assertNotIn("C20261109-67_测试", names)
        self.assertNotIn("C20261109-55_公交站被抓包", names)
        # 已有的两个真实任务（_mk 写了 state.json）不受影响
        self.assertIn("C20261018-10", names)

    def test_include_test能看到空壳(self):
        self._shell("C20261109-67_测试")
        names = [t["task"] for t in self.c.get(
            "/api/comic/tasks?include_test=1").get_json()["tasks"]]
        self.assertIn("C20261109-67_测试", names)

    def test_有出图或真实brief的目录即使叫测试也不藏(self):
        # 真任务：brief 撞了固定测试语，但已开过跑（state/final），绝不能误藏
        self._shell("C20261109-70_测试", state=True)
        self._shell("C20261109-71_测试", final=True)
        # 用户自己写的 brief（非固定测试语）、还没开跑的真实新剧本，也不能藏
        self._shell("C20261109-72_我自己的新故事", brief="一个真实需求")
        names = [t["task"] for t in self.c.get("/api/comic/tasks").get_json()["tasks"]]
        self.assertIn("C20261109-70_测试", names)
        self.assertIn("C20261109-71_测试", names)
        self.assertIn("C20261109-72_我自己的新故事", names)


class MarkPendingFailedTest(unittest.TestCase):
    """后台线程挂掉时把「还在 pending 的格」标成出错并落盘（2026-10-18）。

    不落盘的后果是现场实测的那种：rerender 进门先写 pending，线程在
    `_require_comfy`（ComfyUI 正在重启）处 SystemExit，没人回写 →
    state.json 里永远 pending → 前端 badge 显示「排队」、格子下面没有错误，
    用户以为在等前面那张，其实根本没人会来跑它。
    """

    NAME = "C20261018-99"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="comic_mark_")
        self.path = os.path.join(self.tmp, self.NAME)
        os.makedirs(self.path)
        with open(os.path.join(self.path, "script.md"), "w", encoding="utf-8") as f:
            f.write("# 标题：测试\n\n"
                    "## 01\n画面: 1girl, solo, pov\n气泡: 一\n标签1: a\n\n"
                    "## 02\n画面: 1girl, solo, pov\n气泡: 二\n标签1: b\n\n"
                    "## 03\n画面: 1girl, solo, pov\n气泡: 三\n标签1: c\n")
        self._save({"01": "pending", "02": "rendered", "03": "pending"})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _save(self, states):
        panels = {}
        for no, st in states.items():
            panels[no] = {"scene": "1girl, solo, pov", "bubble": "", "bubble2": "",
                          "label": "", "speaker": "女", "speaker2": "",
                          "state": st, "seed": 1, "error": None,
                          "raw": "", "final": ""}
        with open(os.path.join(self.path, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"task_id": self.NAME, "title": "测试", "script": "script.md",
                       "updated": "", "panels": panels}, f, ensure_ascii=False)

    def _panels(self):
        with open(os.path.join(self.path, "state.json"), encoding="utf-8") as f:
            return json.load(f)["panels"]

    def test_only_target_panel_marked(self):
        """重跑单格：只标那一格，同批别的 pending 是排在它后面的，别误伤。"""
        comic_api._mark_pending_failed(self.path, "03")(SystemExit("ComfyUI 没在线"))
        ps = self._panels()
        self.assertIn("没在线", ps["03"]["error"])
        self.assertIsNone(ps["01"]["error"])
        self.assertEqual("pending", ps["01"]["state"])

    def test_all_pending_marked_for_batch(self):
        """整批开跑：所有没跑完的格都不会有人再来跑，全部标出错。"""
        comic_api._mark_pending_failed(self.path)(SystemExit("炸了"))
        ps = self._panels()
        self.assertIn("炸了", ps["01"]["error"])
        self.assertIn("炸了", ps["03"]["error"])

    def test_rendered_panel_untouched(self):
        """已经渲染好的格不该被这次失败牵连。"""
        comic_api._mark_pending_failed(self.path)(SystemExit("炸了"))
        ps = self._panels()
        self.assertIsNone(ps["02"]["error"])
        self.assertEqual("rendered", ps["02"]["state"])

    def test_bubble_failure_marks_only_rendered_panels(self):
        """加气泡阶段崩掉：待加气泡的格要落错误，别让页面一直显示「待加气泡」。"""
        comic_api._mark_stage_failed(self.path, "rendered")(SystemExit("炸了"))
        ps = self._panels()
        self.assertIn("炸了", ps["02"]["error"])
        self.assertIsNone(ps["01"]["error"])
        self.assertIsNone(ps["03"]["error"])


class SpawnOnErrorTest(unittest.TestCase):
    """`_spawn` 要在 SystemExit 上先记错误、再调收尾回调。"""

    def test_callback_runs_on_system_exit(self):
        seen = []

        def _boom():
            raise SystemExit("ComfyUI 没在线")

        path = os.path.join(tempfile.gettempdir(), "comic_spawn_probe")
        comic_api._JOBS.pop(path, None)
        ok = comic_api._spawn(path, "scene", _boom, on_error=seen.append)
        self.assertTrue(ok)
        deadline = time.time() + 2
        while time.time() < deadline and not seen:
            time.sleep(0.01)
        self.assertEqual(1, len(seen))
        self.assertIn("没在线", str(seen[0]))
        self.assertEqual("ComfyUI 没在线", comic_api._JOBS[path]["error"])
        self.assertIsNone(comic_api._JOBS[path]["phase"])


class ComfyStateCacheTest(unittest.TestCase):
    """ComfyUI 状态缓存：前端 2 秒一轮询，不能每次都真探活。"""

    def test_probe_cached_for_ttl(self):
        calls = []
        with mock.patch.object(comic_api.image_jobs, "comfy_up",
                               side_effect=lambda timeout=1: (calls.append(1), False)[1]):
            comic_api._COMFY_CACHE.update({"at": 0.0, "up": True})
            self.assertFalse(comic_api._comfy_state())
            self.assertFalse(comic_api._comfy_state())
        self.assertEqual(1, len(calls))

    def test_cache_expires(self):
        calls = []
        with mock.patch.object(comic_api.image_jobs, "comfy_up",
                               side_effect=lambda timeout=1: (calls.append(1), True)[1]):
            comic_api._COMFY_CACHE.update(
                {"at": time.time() - comic_api._COMFY_TTL - 1, "up": False})
            self.assertTrue(comic_api._comfy_state())
        self.assertEqual(1, len(calls))


class AbortApiTest(unittest.TestCase):
    """POST /api/comic/abort（2026-10-22）：中断整批渲染。

    这条接口本身很薄，但它串起三处状态，任何一处理解错了都是「点了没反应」：
    置位任务级 Event（逐格循环停）、摘掉队列里的漫画 job（不然重跑被名额劝退）、
    给正在跑的那张打中断标记（worker 才会定向 /interrupt）。
    """

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_abort_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "C20261022-01")
        os.makedirs(self.path)
        with open(os.path.join(self.path, "script.md"), "w",
                  encoding="utf-8") as f:
            f.write("## 01\n画面: 1girl, solo\n气泡: 一\n")
        for target, repl in (("_COMICS_ROOT", self.tmp),
                             # 队列里绝不能真起 worker 去碰 ComfyUI
                             ("_ensure_worker", lambda: None)):
            p = mock.patch.object(comic_api if target == "_COMICS_ROOT"
                                  else image_jobs, target, repl)
            p.start()
            self.addCleanup(p.stop)
        image_jobs._reset()
        self.addCleanup(image_jobs._reset)

    def test_abort_flags_the_run_and_clears_the_queue(self):
        ev = comic.new_abort_event(self.path)
        self.addCleanup(comic.clear_abort, self.path)
        job, _ = image_jobs.enqueue(None, None, {"1": {}}, skill="krea2",
                                    batch="comic")
        other, _ = image_jobs.enqueue("group", "9", {"1": {}}, skill="krea2")

        d = self.c.post("/api/comic/abort",
                        json={"task": "C20261022-01"}).get_json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["task_running"])
        self.assertEqual(d["dropped"], 1)
        self.assertTrue(ev.is_set())              # 逐格循环会停
        self.assertTrue(job.done.is_set())        # 等结果的那一头立刻醒
        self.assertFalse(other.done.is_set())     # 群里的图不受牵连

    def test_abort_without_a_running_thread_still_clears_leftovers(self):
        """线程早退了、队列里还躺着上次的残兵 —— 照清，不算失败。"""
        self.assertIsNone(comic.abort_event(self.path))
        image_jobs.enqueue(None, None, {"1": {}}, skill="krea2", batch="comic")
        d = self.c.post("/api/comic/abort",
                        json={"task": "C20261022-01"}).get_json()
        self.assertTrue(d["ok"])
        self.assertFalse(d["task_running"])
        self.assertEqual(d["dropped"], 1)
        self.assertEqual(image_jobs.queue_depth(), 0)

    def test_unknown_task_is_404(self):
        r = self.c.post("/api/comic/abort", json={"task": "nope"})
        self.assertEqual(r.status_code, 404)


class RerenderChannelTest(unittest.TestCase):
    """单格重跑必须用**界面上选中的渠道**（2026-10-22 修）。

    用户实报：下拉显示「宝可梦」（krea2-pokemon），点一格「换种子重跑」，画出来
    是 anima-line 的线条。原因是那条路不传渠道，只认 state.json 里记的——任务刚
    生成剧本、还没存过 state 时会静默回落到全局默认 anima-line。生成剧本那一步
    换了 TASK 却没重拉下拉，于是「显示 A、实际跑 B」。
    """

    NAME = "C20261022-07"

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_ch_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, self.NAME)
        os.makedirs(self.path)
        with open(os.path.join(self.path, "script.md"), "w",
                  encoding="utf-8") as f:
            f.write("## 01\n画面: 1girl, solo\n气泡: 一\n\n"
                    "## 02\n画面: 1girl, solo\n气泡: 二\n")
        self.calls = []

        def _run(*a, **kw):
            self.calls.append(kw)

        def _spawn(path, phase, fn, on_error=None, finish=None, meta=None):
            fn()                       # 同步跑，测试里不真起线程
            return True

        for obj, name, repl in (
                (comic_api, "_COMICS_ROOT", self.tmp),
                (comic_api, "_spawn", _spawn),
                (comic, "run", _run)):
            p = mock.patch.object(obj, name, repl)
            p.start()
            self.addCleanup(p.stop)

    def _state(self):
        fp = os.path.join(self.path, "state.json")
        if not os.path.isfile(fp):
            return None
        with open(fp, encoding="utf-8") as f:
            return json.load(f)

    def test_rerender_uses_the_channel_from_the_request(self):
        """新任务还没有 state.json —— 请求里带的渠道就是准的。"""
        d = self.c.post("/api/comic/rerender",
                        json={"task": self.NAME, "no": "01",
                              "scene_skill": "krea2-pokemon"}).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["scene_skill"], "krea2-pokemon")
        self.assertEqual(self.calls[-1]["scene_skill"], "krea2-pokemon")
        self.assertEqual(self._state()["scene_skill"], "krea2-pokemon")

    def test_rerun_all_resets_every_panel_and_uses_the_channel(self):
        """换渠道重跑：已出图的格子也要重画（开跑会跳过它们，这里不能跳）。"""
        with open(os.path.join(self.path, "state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"task_id": self.NAME, "scene_skill": "anima-line",
                       "panels": {"01": {"state": "done", "seed": 11},
                                  "02": {"state": "rendered", "seed": 22}}}, f)
        d = self.c.post("/api/comic/rerun",
                        json={"task": self.NAME,
                              "scene_skill": "krea2-pokemon"}).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["panels"], 2)
        self.assertEqual(d["scene_skill"], "krea2-pokemon")
        self.assertEqual(self.calls[-1]["scene_skill"], "krea2-pokemon")
        self.assertTrue(self.calls[-1]["silver_only"])
        st = self._state()
        self.assertEqual(st["scene_skill"], "krea2-pokemon")
        self.assertEqual({p["state"] for p in st["panels"].values()},
                         {"pending"})
        self.assertEqual({p["seed"] for p in st["panels"].values()}, {None})

    def test_rerender_keeps_the_task_channel_when_request_omits_it(self):
        """老前端 / 脚本调用不传渠道时，还是接住任务自己的（不能退成默认）。"""
        with open(os.path.join(self.path, "state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"task_id": self.NAME, "scene_skill": "krea2-pokemon",
                       "panels": {}}, f)
        d = self.c.post("/api/comic/rerender",
                        json={"task": self.NAME, "no": "01"}).get_json()
        self.assertEqual(d["scene_skill"], "krea2-pokemon")
        self.assertEqual(self.calls[-1]["scene_skill"], "krea2-pokemon")
        self.assertEqual(self._state()["scene_skill"], "krea2-pokemon")

    def test_rerender_switches_the_task_channel(self):
        """界面上换过渠道：重跑要把它写回任务，后续整批也跟着走。"""
        with open(os.path.join(self.path, "state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"task_id": self.NAME, "scene_skill": "anima-line",
                       "panels": {}}, f)
        self.c.post("/api/comic/rerender",
                    json={"task": self.NAME, "no": "01",
                          "scene_skill": "krea2-pokemon"})
        self.assertEqual(self._state()["scene_skill"], "krea2-pokemon")

    def test_edit_scene_carries_the_channel_too(self):
        """「改画面词重画」是同一条链，漏了它一样会画错渠道。"""
        d = self.c.post("/api/comic/edit_scene",
                        json={"task": self.NAME, "no": "02",
                              "scene": "1girl, solo, running",
                              "scene_skill": "krea2-pokemon"}).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(self.calls[-1]["scene_skill"], "krea2-pokemon")


if __name__ == "__main__":
    unittest.main()
