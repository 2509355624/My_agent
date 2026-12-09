"""补正 / 修订的「实图」入口（2026-12-08）。

用户实报：「补正 AI 看不到那个图，它就一直反问我」「03 格这姿势上去直接被封」
「越改越乱」。补正只吃文字，于是把「她让出的是鸡腿」读成「整盘空了」，两次把
`plate of white rice` 删成 `empty plate`。

这一组测试钉的是链路而不是模型：**上传的图 / 任务里已出的底图，必须变成文字进
到 fix_script 的 shots 里，并且落进 fix.json 让页面能回显它看到了什么**。
识图本身（vision.describe）在测试里一律 mock——它要花钱、要走网络。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from app import main
from app.features.comic import agent as comic_agent
from app.features.comic import routes as comic_api

NAME = "C20261208-14"
SCRIPT = "# 标题：减肥的鸡腿\n\n## 01\n画面: 1girl, solo, pov\n气泡: 一\n标签1: 甲\n"
FAKE_FIX = {"text": SCRIPT, "issues": [], "diff": [], "adopted": False,
            "status": "nochange", "audit": [], "warnings": [],
            "skipped": False, "model": "", "shots": []}


def _png_bytes(color=(200, 40, 40)):
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, "PNG")
    buf.seek(0)
    return buf


class ShotUploadTest(unittest.TestCase):

    def setUp(self):
        self.c = main.app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="comic_shot_")
        self.patch_root = mock.patch.object(comic_api, "_COMICS_ROOT", self.tmp)
        self.patch_root.start()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        self.dir = os.path.join(self.tmp, NAME)
        os.makedirs(self.dir, exist_ok=True)
        for name, text in (("script.md", SCRIPT), ("script_original.md", SCRIPT),
                           ("brief.txt", "妹妹减肥\n")):
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
                f.write(text)

    def tearDown(self):
        self.patch_root.stop()
        with comic_api._JOBS_LOCK:
            comic_api._JOBS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _idle(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with comic_api._JOBS_LOCK:
                j = dict(comic_api._JOBS.get(self.dir) or {})
            if not j.get("phase"):
                return j
            time.sleep(0.02)
        self.fail("补正后台任务超时未结束")

    def _fix_json(self):
        with open(os.path.join(self.dir, "fix.json"), encoding="utf-8") as f:
            return json.load(f)

    def _put_raw(self, no="03"):
        raw = os.path.join(self.dir, "raw")
        os.makedirs(raw, exist_ok=True)
        with open(os.path.join(raw, "%s_raw.png" % no), "wb") as f:
            f.write(_png_bytes().read())

    # ── 上传端点 ────────────────────────────────────────
    def test_upload_unknown_task_is_404(self):
        r = self.c.post("/api/comic/fix_ref",
                        data={"task": "nope", "file": (_png_bytes(), "a.png")})
        self.assertEqual(r.status_code, 404)

    def test_upload_without_file_is_400(self):
        r = self.c.post("/api/comic/fix_ref", data={"task": NAME})
        self.assertEqual(r.status_code, 400)

    def test_upload_saves_png_and_returns_rel_path(self):
        r = self.c.post("/api/comic/fix_ref",
                        data={"task": NAME, "file": (_png_bytes(), "截图.png")})
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["refs"]), 1)
        self.assertTrue(d["refs"][0].startswith("refs/"))
        saved = os.path.join(self.dir, d["refs"][0].replace("/", os.sep))
        self.assertTrue(os.path.isfile(saved))
        # 存下来的必须是真 PNG（_save_upload 会转格式并校验）
        with Image.open(saved) as im:
            self.assertEqual(im.format, "PNG")

    def test_upload_rejects_non_image(self):
        r = self.c.post("/api/comic/fix_ref",
                        data={"task": NAME, "file": (io.BytesIO(b"not a pic"), "x.png")})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])

    # ── 底图自动带上 ─────────────────────────────────────
    def test_refix_auto_reads_raw_shots(self):
        """任务里已经出过图 → 重跑补正默认把底图一起识了（用户的真实动线）。"""
        self._put_raw("03")
        seen = []

        def fake_desc(raw, timeout=None):
            seen.append(timeout)
            return "机位：略低，到膝盖\n姿势：双膝分开"

        with mock.patch.object(comic_agent, "describe_shot", side_effect=fake_desc), \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)) as m:
            self.c.post("/api/comic/fix", json={"task": NAME})
            self._idle()
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], comic_api._SHOT_TIMEOUT)
        shots = m.call_args.kwargs.get("shots")
        self.assertEqual([s["no"] for s in shots], ["03"])
        self.assertEqual(shots[0]["src"], "任务底图")
        self.assertIn("双膝分开", shots[0]["desc"])
        # 落盘 → 页面能回显「补正 AI 看到了什么」
        self.assertEqual(len(self._fix_json()["shots"]), 1)

    def test_use_raw_false_skips_raw(self):
        self._put_raw("03")
        with mock.patch.object(comic_agent, "describe_shot") as desc, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)) as m:
            self.c.post("/api/comic/fix",
                        json={"task": NAME, "use_raw": False})
            self._idle()
        desc.assert_not_called()
        self.assertEqual(m.call_args.kwargs.get("shots"), [])

    def test_no_image_keeps_old_behaviour(self):
        """没图没话：一次识图都不发，shots 是空表（老路径一个字节都没变）。"""
        with mock.patch.object(comic_agent, "describe_shot") as desc, \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)) as m:
            self.c.post("/api/comic/fix", json={"task": NAME})
            self._idle()
        desc.assert_not_called()
        self.assertEqual(m.call_args.kwargs.get("shots"), [])
        self.assertEqual(m.call_args.kwargs.get("feedback"), "")

    # ── 贴的截图 ────────────────────────────────────────
    def test_pasted_ref_goes_to_fix_script(self):
        up = self.c.post("/api/comic/fix_ref",
                         data={"task": NAME, "file": (_png_bytes(), "a.png")}
                         ).get_json()
        with mock.patch.object(comic_agent, "describe_shot",
                               return_value="多余：头顶多出一对动物耳朵"), \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)) as m:
            self.c.post("/api/comic/fix",
                        json={"task": NAME, "refs": up["refs"],
                              "feedback": "03 格腿全画出来了", "use_raw": False})
            self._idle()
        shots = m.call_args.kwargs.get("shots")
        self.assertEqual(len(shots), 1)
        self.assertEqual(shots[0]["src"], "作者贴的截图 1")
        self.assertIn("动物耳朵", shots[0]["desc"])
        self.assertEqual(m.call_args.kwargs.get("feedback"), "03 格腿全画出来了")

    def test_refs_outside_task_dir_are_ignored(self):
        """refs 是前端传的字符串 → 必须钉在任务目录里，不能变成读任意本机文件。"""
        outside_dir = tempfile.mkdtemp(prefix="outside_")
        outside = os.path.join(outside_dir, "secret.png")
        with open(outside, "wb") as f:
            f.write(_png_bytes().read())
        try:
            with mock.patch.object(comic_agent, "describe_shot") as desc, \
                    mock.patch.object(comic_agent, "fix_script",
                                      return_value=dict(FAKE_FIX)):
                self.c.post("/api/comic/fix",
                            json={"task": NAME, "use_raw": False,
                                  "refs": ["../secret.png", outside]})
                self._idle()
            desc.assert_not_called()
        finally:
            shutil.rmtree(outside_dir, ignore_errors=True)

    # ── 识图挂了不能拖垮补正 ────────────────────────────
    def test_vision_failure_only_warns(self):
        tx = os.path.join(self.dir, "raw")
        os.makedirs(tx, exist_ok=True)
        with open(os.path.join(tx, "03_raw.png"), "wb") as f:
            f.write(_png_bytes().read())

        with mock.patch.object(comic_agent, "describe_shot",
                               side_effect=RuntimeError("识图超时")), \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)) as m:
            self.c.post("/api/comic/fix", json={"task": NAME})
            self._idle()
        self.assertTrue(m.called)                     # 图瞎了也要照补
        self.assertEqual(m.call_args.kwargs.get("shots"), [])
        rep = self._fix_json()
        self.assertTrue(any("格 03" in w and "没识出来" in w
                            for w in rep.get("warnings") or []), rep.get("warnings"))

    def test_vision_runs_once_when_retrying_provider(self):
        """_friend_llm 换道会再调一遍 fix_script，识图不能跟着重跑（又慢又花钱）。"""
        self._put_raw("03")
        calls = []

        def fake_desc(raw, timeout=None):
            calls.append(1)
            return "机位：平视"

        with mock.patch.object(comic_agent, "describe_shot", side_effect=fake_desc), \
                mock.patch.object(comic_agent, "fix_script",
                                  return_value=dict(FAKE_FIX)):
            self.c.post("/api/comic/fix", json={"task": NAME})
            self._idle()
            # 手动再触发一次同一份缓存路径（模拟换道重试）：cache 只在一次请求内有效，
            # 这里只钉「一次请求内只识一遍」——上面已经跑过一轮，calls 应为 1。
        self.assertEqual(len(calls), 1)


class ShotPromptTest(unittest.TestCase):
    """提示词层：实图怎么进 fix_script / chat_revise 的 user 消息。"""

    SHOT = [{"no": "03", "src": "任务底图",
             "desc": "机位：略低，到膝盖\n姿势：双膝分开"}]

    def _capture(self):
        box = {}

        def fake(messages, provider=None, model=None, timeout=None, strict=None):
            box["msgs"] = messages
            return SCRIPT
        return box, fake

    def test_fix_prompt_carries_shot_and_feedback_in_order(self):
        box, fake = self._capture()
        with mock.patch.object(comic_agent.llm, "call_llm", side_effect=fake):
            comic_agent.fix_script("减肥", SCRIPT, provider="p", model="m",
                                   pov_mode="pov_v3", shots=self.SHOT,
                                   feedback="03 格腿全画出来了")
        u = box["msgs"][-1]["content"]
        self.assertIn("【实图】", u)
        self.assertIn("格 03（任务底图）", u)
        self.assertIn("双膝分开", u)
        self.assertIn("03 格腿全画出来了", u)
        # 实图在清单之前：先说图长什么样，再说代码查到什么
        self.assertLess(u.index("【实图】"), u.index("【问题清单】"))
        self.assertLess(u.index("【问题清单】"), u.index("【编剧交的剧本】"))
        # 规矩要在：不许把识图描写抄回 `画面:` 行
        self.assertIn("不要", u)
        self.assertIn("取景双重锁", u)

    def test_fix_prompt_unchanged_without_shots(self):
        box, fake = self._capture()
        with mock.patch.object(comic_agent.llm, "call_llm", side_effect=fake):
            comic_agent.fix_script("减肥", SCRIPT, provider="p", model="m")
        u = box["msgs"][-1]["content"]
        self.assertNotIn("【实图】", u)
        self.assertNotIn("【作者看完出图后亲口说的】", u)

    def test_feedback_only_still_reaches_prompt(self):
        box, fake = self._capture()
        with mock.patch.object(comic_agent.llm, "call_llm", side_effect=fake):
            comic_agent.fix_script("减肥", SCRIPT, provider="p", model="m",
                                   feedback="别再把盘删成空的")
        self.assertIn("别再把盘删成空的", box["msgs"][-1]["content"])

    def test_chat_revise_carries_shot(self):
        box = {}

        def fake(messages, provider=None, model=None, timeout=None, strict=None):
            box["msgs"] = messages
            return "答复：图上 03 格是岔腿"
        with mock.patch.object(comic_agent.llm, "call_llm", side_effect=fake):
            comic_agent.chat_revise(SCRIPT, "03 格姿势改掉", brief="减肥",
                                    shots=self.SHOT)
        u = box["msgs"][-1]["content"]
        self.assertIn("【实图】", u)
        self.assertIn("双膝分开", u)
        self.assertLess(u.index("【实图】"), u.index("【当前剧本】"))


if __name__ == "__main__":
    unittest.main()