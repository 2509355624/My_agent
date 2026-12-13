# -*- coding: utf-8 -*-
"""黑白网点档 + 比例两档的回归（2026-12-12）。

钉死三件事，防止以后改彩页规则时把它们带回去：

  1. 比例锚点按年龄分两档：十岁出头用童向那一串（**绝不许**含 long legs /
     small head），十五岁以上才用 `slender teen proportions, long legs, small head`。
  2. 黑白网点档只在 SYSTEM 末尾追加覆写段，全彩段落原样保留。
  3. 出口清洗：模型抄回来的 `Clean flat anime coloring…` / `cel shading`
     必须被换成网点句，且不误伤别的句子。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.features.comic import moss_agent                       # noqa: E402

TWELVE_ANCHOR = "petite childlike proportions"
TEEN_ANCHOR = "slender teen proportions, long legs, small head"


def _minimal_js(spec):
    """够 audit 跑起来的最小稿：一页 + 一份 cast，别的东西不参与比例判据。"""
    return {
        "palette": "deep black hair, mid grey cotton dress, off-white headband",
        "cast": {"girl": spec},
        "pages": [{"layout": "L0",
                   "summary": {"canvas": "single", "caption": ""},
                   "items": []}],
    }


class ProportionTierTest(unittest.TestCase):
    def test_both_tiers_are_in_system(self):
        self.assertIn(TWELVE_ANCHOR, moss_agent.SYSTEM)
        self.assertIn(TEEN_ANCHOR, moss_agent.SYSTEM)

    def test_twelve_tier_forbids_adult_anchor(self):
        """十二岁那一档的句子本身要写明「绝不许出现 long legs」。"""
        self.assertIn("这一档**绝不许**出现", moss_agent.SYSTEM)
        self.assertIn("腿一长、头一小，出来就是成女", moss_agent.SYSTEM)

    def test_example_json_uses_twelve_tier(self):
        """SYSTEM 里的示例是十二岁角色，示例里不许再出现成人比例串。"""
        self.assertNotIn("a girl about twelve, " + TEEN_ANCHOR, moss_agent.SYSTEM)
        self.assertIn("a girl about twelve, " + TWELVE_ANCHOR, moss_agent.SYSTEM)


class BwOverrideTest(unittest.TestCase):
    def test_override_exists_and_is_appended_only_for_bw(self):
        self.assertEqual(moss_agent.BW_KEY, "bw_manga")
        self.assertIn("黑白网点漫画", moss_agent.BW_OVERRIDE)
        self.assertIn("screentone", moss_agent.BW_OVERRIDE)

    def test_cast_recipe_is_cute_twelve_girl(self):
        """moss-黑白档：角色设计口径要落进覆写段，且只认 `slender small frame`。"""
        self.assertIn("moss-黑白", moss_agent.BW_OVERRIDE)
        self.assertIn("slender small frame", moss_agent.BW_OVERRIDE)
        self.assertIn("large round dark eyes, round soft face, faint blush, soft blunt bangs",
                      moss_agent.BW_OVERRIDE)

    def test_audit_accepts_slender_small_frame_only_in_bw(self):
        spec = ("a girl about twelve, slender small frame, long straight dark hair with soft "
                "blunt bangs, a wide fluffy pale cloth headband, large round dark eyes, "
                "round soft face, faint blush, a dark fabric scrunchie on her left wrist")
        js = _minimal_js(spec)
        bw_issues, _ = moss_agent.audit(js, 1, bw=True)
        color_issues, _ = moss_agent.audit(js, 1, bw=False)
        self.assertNotIn("比例锚点", "".join(bw_issues))
        # 全彩档仍旧要「proportion」这个词，别的档位口径没被放宽
        self.assertIn("比例锚点", "".join(color_issues))

    def test_audit_rejects_two_age_anchors_in_bw(self):
        for bad in ("petite childlike proportions, about five heads tall",
                    "slender teen proportions, long legs, small head"):
            spec = ("a girl about twelve, %s, long straight dark hair, a wide fluffy pale cloth "
                    "headband, large round dark eyes, round soft face, faint blush" % bad)
            js = _minimal_js(spec)
            issues, _ = moss_agent.audit(js, 1, bw=True)
            self.assertIn("比例锚点只写", "".join(issues))

    def test_scrub_replaces_color_tails(self):
        pj = {
            "summary": {"canvas": "single", "caption": (
                "A black-and-white Japanese manga page. Clean flat anime coloring, clear "
                "Chinese text: the girl's words in sharp speech bubbles. keep this sentence.")},
            "items": [{"label": "character", "caption": (
                "Medium shot: the girl, clean cel shading, flat anime coloring, crisp black "
                "ink outlines, hard-edged cel shadows.")}],
        }
        moss_agent._bw_scrub(pj)                            # noqa: SLF001
        cap = pj["summary"]["caption"]
        item = pj["items"][0]["caption"]
        for gone in ("anime coloring", "cel shading", "cel shadows"):
            self.assertNotIn(gone, cap.lower())
            self.assertNotIn(gone, item.lower())
        # 别的句子一个字不动
        self.assertIn("keep this sentence.", cap)
        self.assertIn("Medium shot: the girl", item)
        self.assertIn("manga screentone shading", cap)


if __name__ == "__main__":
    unittest.main()
