# -*- coding: utf-8 -*-
"""krea2 自然语言档（pov_v3_k2，2026-12-12）。

这一档的整个卖点就是「`画面:` 写成整段英文句子」，所以测试重点只有三条：
  ① 模板真的被切到自然语言版（标签条款不残留）；
  ② 标签类判据真的被跳过（否则模型为了过判据会把句子拆回标签）；
  ③ **V3 一个字都不许被带脏**（它是默认档，站主每天在用）。
"""
import json
import os
import unittest

from app.features.comic import agent as comic_agent
from app.features.comic import routes as comic_routes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 一段合格的 krea2 画面词（五段式：画风 → 角色 → 场景 → 机位 → 动作/光影）
NL_SCENE = (
    "Anime-style illustration, highly saturated colors, cel shading blended with "
    "soft airbrush, glossy skin, no text and no watermark. A cute high school girl "
    "has long straight silver-white hair with two ice-blue candy-shaped hair clips "
    "above her left ear, pale blue eyes and light pink blush, and wears a white "
    "sailor blouse with a navy collar edged by two thin white stripes, a red "
    "neckerchief tied in a single knot with two short tails and a navy pleated "
    "skirt ending above the knee. She sits at the white desk in her small bedroom "
    "in the evening, and on the desk from left to right there are a black desk lamp, "
    "a glass mug, a small webcam, a silver laptop and a computer mouse. The camera "
    "sits on the desk exactly where her webcam is, at her eye level, straight-on, "
    "framing her from the waist up. She leans toward the lens with her left hand "
    "raised and waving shyly, and the warm desk lamp from the left edge rims her "
    "hair while the cool screen glow lights her chin from below."
)

NL_SCRIPT = """# 标题：深夜开播

## 01
画面: %s
气泡: （女）大家好……我是第一次开播。
标签1: 她第一次开播，手指抖得厉害。
""" % NL_SCENE

TAG_SCRIPT = """# 标题：深夜开播

## 01
画面: 1girl, solo, silver hair, blue eyes, sailor collar, navy skirt, classroom
气泡: （女）大家好……我是第一次开播。
标签1: 她第一次开播，手指抖得厉害。
"""


class K2ModeRegisteredTest(unittest.TestCase):
    def test_mode_is_valid(self):
        self.assertIn("pov_v3_k2", comic_routes._POV_MODES)
        self.assertEqual(comic_routes._norm_pov_mode("pov_v3_k2"), "pov_v3_k2")

    def test_unknown_falls_back_to_v3(self):
        """没传 / 认不出仍旧回 V3——默认档不许被这一档带偏。"""
        self.assertEqual(comic_routes._norm_pov_mode(""), "pov_v3")
        self.assertEqual(comic_routes._norm_pov_mode("krea2"), "pov_v3")

    def test_bundle_reuses_v3_tuple(self):
        """八段表的映射值仍是 V3 那一元组；句子化的规则段/声明段由
        `_system_prompt` 在 k2 档单独替换（见下一条用例）。"""
        self.assertEqual(comic_agent._MODE_BUNDLE["pov_v3_k2"],
                         comic_agent._MODE_BUNDLE["pov_v3"])

    def test_prompt_uses_prose_rules(self):
        """k2 档不许把 V3 那套标签硬规则整块塞进去（会把模型拽回标签写法）。"""
        p = comic_agent._system_prompt(3, pov_mode="pov_v3_k2")
        self.assertIn("【krea2 机位硬规则（句划版", p)
        self.assertNotIn("【POV 第一人称 · 逐格换人硬规则", p)
        v3 = comic_agent._system_prompt(3, pov_mode="pov_v3")
        self.assertIn("【POV 第一人称 · 逐格换人硬规则", v3)
        self.assertNotIn("【krea2 机位硬规则（句划版", v3)


class K2SystemPromptTest(unittest.TestCase):
    def test_tag_clauses_are_cut(self):
        p = comic_agent._system_prompt(3, pov_mode="pov_v3_k2")
        for gone in ("【画面字段的硬规则】",
                     "【Anima 提示词规范（全文，必须遵守）】",
                     "同时是 Anima 提示词工程师"):
            self.assertNotIn(gone, p)
        # 标签库全文（__SPEC__）也不该被塞进来
        self.assertNotIn("======== 规范全文开始 ========", p)

    def test_natural_language_rules_are_in(self):
        p = comic_agent._system_prompt(3, pov_mode="pov_v3_k2")
        self.assertIn("【krea2 自然语言通道", p)
        self.assertIn("画面: <英文自然语言段落>", p)
        for kw in ("四张卡", "same", "krea2 没有跨格记忆", "六项自检"):
            self.assertIn(kw, p)

    def test_v3_prompt_untouched(self):
        p = comic_agent._system_prompt(3, pov_mode="pov_v3")
        self.assertIn("【画面字段的硬规则】", p)
        self.assertIn("同时是 Anima 提示词工程师", p)
        self.assertNotIn("krea2 自然语言通道", p)
        self.assertNotIn("画面: <英文自然语言段落>", p)

    def test_spec_chapter(self):
        spec = comic_agent._story_spec_text("pov_v3_k2")
        self.assertIn("十一·K", spec)
        self.assertIn("四张卡（同一话内逐字复用）", spec)
        # POV 那几章是标签指令，必须裁掉；V3 对照仍保留
        self.assertNotIn("十一、镜头人称", spec)
        self.assertIn("十一、镜头人称", comic_agent._story_spec_text("pov_v3"))

    def test_fix_and_chat_prompts(self):
        # 两句措辞不同是有意的：补正员是「照规则改」，措辞要硬；修订助手是
        # 「按作者要求改」，只提醒别主动标签化。
        pairs = ((comic_agent._fix_system_prompt, "绝对不许改成逗号标签串"),
                 (comic_agent._chat_system_prompt, "不要把它改成标签串"))
        for fn, warn in pairs:
            got = fn("pov_v3_k2")
            self.assertIn("krea2 自然语言写法", got)
            self.assertIn(warn, got)
            self.assertIn("【krea2 自然语言通道", got)


class K2CheckTest(unittest.TestCase):
    def test_accepts_natural_language(self):
        ok, why = comic_agent.check(NL_SCRIPT, 1, pov_mode="pov_v3_k2")
        self.assertTrue(ok, why)

    def test_rejects_tag_string(self):
        ok, why = comic_agent.check(TAG_SCRIPT, 1, pov_mode="pov_v3_k2")
        self.assertFalse(ok)
        self.assertIn("标签串", why)

    def test_tag_judges_are_skipped(self):
        """句子提到 `1boy` / `pov` 这类词，标签判据不许开火（它们只看标签语法）。"""
        script = NL_SCRIPT.replace(
            "She sits at the white desk", "1boy, pov, solo focus. She sits at the white desk")
        ok, why = comic_agent.check(script, 1, pov_mode="pov_v3_k2")
        self.assertTrue(ok, why)

    def test_v3_still_uses_tag_judges(self):
        ok, why = comic_agent.check(TAG_SCRIPT, 1, pov_mode="pov_v3")
        kinds = {i["kind"] for i in
                 comic_agent.collect_issues(TAG_SCRIPT, pov_mode="pov_v3")}
        self.assertNotIn("k2_short_scene", kinds)
        self.assertFalse(ok)


class K2WorkflowStepsTest(unittest.TestCase):
    def test_steps_are_eight(self):
        fp = os.path.join(ROOT, "skills", "k2-dongman", "workflow.json")
        with open(fp, encoding="utf-8") as f:
            wf = json.load(f)
        samplers = [n for n in wf.values()
                    if isinstance(n, dict) and n.get("class_type") == "KSampler"]
        self.assertEqual(len(samplers), 2)
        for n in samplers:
            self.assertEqual(n["inputs"]["steps"], 8)


if __name__ == "__main__":
    unittest.main()
