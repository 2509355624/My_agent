# -*- coding: utf-8 -*-
"""MOSS 自然语言档（moss_nl，2026-12-13）。

这一档的卖点只有三条，测试也只看这三条：
  ① 下拉/模式表真的认这个 id，默认档不被它带偏；
  ② system 是独立的「一页一段英文」提示词（标签版条款一条都不许漏进来）；
  ③ 判据只看结构（页数 / 长度 / 引号外中文），标签判据一条不开火。
"""
import unittest

from app.features.comic import agent as comic_agent
from app.features.comic import comic
from app.features.comic import routes as comic_routes

PAGE = (
    "A full-color manga page, one single panel filling the whole page. "
    "Global character design: a petite girl with long straight black hair tied "
    "in a low ponytail, a plain wide cream cloth headband with no bow, dark brown "
    "eyes and light pink blush, wearing a white cotton blouse with a small lace "
    "collar and a knee-length navy blue pleated skirt, white socks and brown "
    "leather shoes. Panel 1: a medium shot of her standing in the small apartment "
    "entrance in the late afternoon, one hand still on the door handle and the "
    "other holding a school bag, her eyes wide and her mouth slightly open, with a "
    "wooden shoe cabinet on the left and a round mirror-free wall hook on the "
    "right. A small round speech bubble next to her says \"我回来啦…\". Only these "
    "speech bubbles: \"我回来啦…\". No other text, no narration boxes, no sound "
    "effects. Warm golden light comes in from the window on the right and wraps "
    "around her hair."
)

SCRIPT = """# 标题：放学回家

## 第 1 页
画面: %s

## 第 2 页
画面: %s
""" % (PAGE, PAGE.replace("\"我回来啦…\"", "\"今天好累…\""))

TAG_SCRIPT = """# 标题：放学回家

## 第 1 页
画面: 1girl, solo, black hair, school uniform, entrance
"""


class MossModeRegisteredTest(unittest.TestCase):
    def test_mode_is_valid(self):
        self.assertIn("moss_nl", comic_routes._POV_MODES)
        self.assertEqual(comic_routes._norm_pov_mode("moss_nl"), "moss_nl")

    def test_default_untouched(self):
        self.assertEqual(comic_routes._norm_pov_mode(""), "pov_v3")
        self.assertEqual(comic_routes._norm_pov_mode("moss"), "pov_v3")


class MossSystemPromptTest(unittest.TestCase):
    def test_pages_are_filled_in(self):
        p = comic_agent._system_prompt(5, pov_mode="moss_nl")
        self.assertIn("共 5 页", p)

    def test_own_prompt_not_tag_template(self):
        p = comic_agent._system_prompt(3, pov_mode="moss_nl")
        for gone in ("【画面字段的硬规则】",
                     "【Anima 提示词规范（全文，必须遵守）】",
                     "同时是 Anima 提示词工程师",
                     "======== 规范全文开始 ========"):
            self.assertNotIn(gone, p)

    def test_page_rules_are_in(self):
        p = comic_agent._system_prompt(3, pov_mode="moss_nl")
        for kw in ("一页 = 一张图",
                   "Global character design",
                   "Only these speech bubbles",
                   "No text anywhere on this page",
                   "## 第 1 页",
                   "禁 mirror / reflection"):
            self.assertIn(kw, p)

    def test_safe_mode_appends(self):
        p = comic_agent._system_prompt(3, pov_mode="moss_nl", safe_mode=True)
        self.assertIn("安全模式", p)

    def test_v3_prompt_untouched(self):
        p = comic_agent._system_prompt(3, pov_mode="pov_v3")
        self.assertNotIn("一页 = 一张图", p)
        self.assertNotIn("Global character design", p)


class MossCheckTest(unittest.TestCase):
    def test_accepts_page_script(self):
        ok, why = comic_agent.check(SCRIPT, 2, pov_mode="moss_nl")
        self.assertTrue(ok, why)

    def test_rejects_tag_string(self):
        ok, why = comic_agent.check(TAG_SCRIPT, 1, pov_mode="moss_nl")
        self.assertFalse(ok)
        self.assertIn("太短", why)

    def test_rejects_page_count_mismatch(self):
        ok, why = comic_agent.check(SCRIPT, 3, pov_mode="moss_nl")
        self.assertFalse(ok)
        self.assertIn("2 页", why)

    def test_rejects_chinese_outside_quotes(self):
        bad = SCRIPT.replace("Panel 1:", "Panel 1: 她站在玄关，")
        ok, why = comic_agent.check(bad, 2, pov_mode="moss_nl")
        self.assertFalse(ok)
        self.assertIn("引号外", why)

    def test_rejects_inline_field(self):
        # 把 `气泡:` 写进画面里，本质上就是「引号外的中文」，同一条判据拦。
        bad = SCRIPT.replace("Panel 1:", "气泡: hi there. Panel 1:", 1)
        ok, why = comic_agent.check(bad, 2, pov_mode="moss_nl")
        self.assertFalse(ok)
        self.assertIn("引号外", why)


class MossWriteScriptTest(unittest.TestCase):
    def test_uses_moss_prompt_and_page_wording(self):
        from unittest import mock
        captured = {}

        def fake_run(messages, **kw):
            captured["msgs"] = messages
            return SCRIPT

        with mock.patch.object(comic_agent, "run_rounds", fake_run):
            out = comic_agent.write_script("妹妹放学回家", panels=2,
                                           pov_mode="moss_nl", no_search=True)
        self.assertIn("## 第 1 页", out)
        sysmsg = captured["msgs"][0]["content"]
        self.assertIn("一页 = 一张图", sysmsg)
        self.assertNotIn("Anima 提示词工程师", sysmsg)
        # 需求那行写「页数」，免得模型把页再拆成格
        self.assertIn("页数：2", captured["msgs"][1]["content"])


class MossModeFileTest(unittest.TestCase):
    def test_mode_json_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            comic_routes._write_pov_mode(d, "moss_nl", False)
            self.assertEqual(comic_routes._read_pov_mode(d), "moss_nl")


class PanelHeadingTest(unittest.TestCase):
    def test_page_heading_parses(self):
        meta, panels = comic.parse_script_text(SCRIPT)
        self.assertEqual(meta.get("title"), "放学回家")
        self.assertEqual([p["no"] for p in panels], ["01", "02"])

    def test_old_heading_still_parses(self):
        _, panels = comic.parse_script_text("## 03\n画面: x\n")
        self.assertEqual(panels[0]["no"], "03")


if __name__ == "__main__":
    unittest.main()
