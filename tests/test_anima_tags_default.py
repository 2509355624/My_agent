# -*- coding: utf-8 -*-
"""「小小怪默认走 anima-tags」这套规矩的守门测试（2026-10-25）。

## 背景

用户 2026-10-25 明确要求三件事，这里逐条钉住：

1. **anima-tags 是默认工作流**，不是可选项——每次生图前先用 `search_tags`
   查库，把中文画面词换成库内真实标签再拼串。
   动机很具体：`search_tags` 工具一直白名单里有、工具提示里也写了「先查库」，
   但**人设全文一个字都没提**，模型看得到工具、看不到规矩 → 实际几乎不用。

2. **分级默认 B 模式**（nsfw / explicit）。本部署是私聊私有化、只有用户自己用。

3. **多人场景要有规范**（原文档只有「1girl/人数」一笔带过）。

## 断言口径：只钉标识符，不钉措辞

`agents/` 与 `skills/` 都在 .gitignore 里，而且**用户会自己重写人设**
（2026-10-09、10-10 各发生过一次）。所以这里一律只断言**稳定标识符**：
工具名（`search_tags`）、渠道名（`anime_general` 这种不存在的名字不许回来）、
工作流里真实的画师串（`@kibro`）、标签名（`2girls` / `nsfw`）。
**不要**在这里断言任何一句话的措辞——那会让用户每次改人设都得来修测试。
"""

import io
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PERSONA = os.path.join(ROOT, "agents", "qq", "prompt.md")
SKILL_MD = os.path.join(ROOT, "skills", "anima-tags", "SKILL.md")


def _read(path):
    with io.open(path, encoding="utf-8") as f:
        return f.read()


class _NeedsFiles(unittest.TestCase):
    """人设 / skill 都在 .gitignore 内，别的机器上可能不存在。"""

    @classmethod
    def setUpClass(cls):
        for p in (PERSONA, SKILL_MD):
            if not os.path.exists(p):
                raise unittest.SkipTest("缺 %s（在 .gitignore 内）" % p)


class PersonaDefaultsToAnimaTagsTest(_NeedsFiles):
    """人设必须把 anima-tags 写成默认动作。"""

    @classmethod
    def setUpClass(cls):
        super(PersonaDefaultsToAnimaTagsTest, cls).setUpClass()
        cls.text = _read(PERSONA)

    def test_mentions_search_tags(self):
        """工具名必须出现——人设不提，模型就不会去调。"""
        self.assertIn("search_tags", self.text,
                      "人设里没提 search_tags，模型不会主动查库")

    def test_mentions_anima_tags(self):
        self.assertIn("anima-tags", self.text,
                      "人设里没提 anima-tags，默认工作流没落地")

    def test_says_search_before_every_image(self):
        """「每次 / 先查库」这类先后关系要在，不能只列个工具名。"""
        self.assertRegex(self.text, r"先查库|先查.{0,4}再拼|查库再拼")

    def test_defaults_to_mode_b(self):
        """私聊私有化部署默认 B 模式：nsfw / explicit 两个标签都要提。"""
        self.assertIn("nsfw", self.text)
        self.assertIn("explicit", self.text)

    def test_stale_channel_names_are_gone(self):
        """`anime_general` / `nai` 这两个渠道**根本不存在**，不许再出现在人设里。

        2026-10-25 之前人设第十三节整节都是死指令（`default: anime_general`、
        `明确说 NAI → nai`），模型照着传 skill 只会被 generate_image 拒掉。
        真实渠道是 16 个 anima_* / hd_* + vivid + miao。
        """
        self.assertNotIn("anime_general", self.text,
                         "anime_general 不是渠道名，会骗模型传错 skill")
        self.assertNotIn("default: anime_general", self.text)

    def test_artist_prefix_is_not_asked_for(self):
        """画师串写死在渠道工作流里（anima 系是 `@kibro`），人设必须说清。

        说反了模型就会自己再堆 artist tag / masterpiece，画质反而掉。
        """
        self.assertIn("@kibro", self.text,
                      "人设没点明 anima 系自带 @kibro，模型会重复堆画师串")

    def test_multi_subject_is_specified(self):
        """多人必须有具体的人数标签示例，不能只写「人数」两个字。"""
        self.assertIn("2girls", self.text,
                      "人设没有多人的人数标签示例")

    def test_no_artist_name_placeholder_in_examples(self):
        """示例里不许出现 `artist_name` —— 那是占位符，模型会照抄成真标签。"""
        self.assertNotIn("artist_name", self.text,
                         "示例里的 artist_name 占位符会被模型当成真标签抄走")

    def test_uses_the_official_six_section_order(self):
        """官方 tag order 是 **6 段**，不是自造的「七块槽位」。

        2026-10-25 之前人设写的是「画师串 → 主体特征 → 服饰 → 动作 → 色彩 →
        氛围 → 场景」，那是自己编的，跟 Anima 官方 model card 的
        `[quality/meta/year/safety] [count] [character] [series] [artist] [general]`
        对不上：质量词和分级被漏掉、画师段位错、场景/氛围被抬成独立段。

        2026-11-03 人设重写为「专家提示词助手」，第 1 段写成
        「质量/年代/安全级」（把 year 归回官方第 1 段）、画师写成 `@画师`，
        并加了方括号。这里改成**在 tag order 那一行内按段名校验顺序**，
        不再钉死整句措辞 —— 否则每次润色人设都要来改测试。
        """
        m = re.search(
            r"质量[^\n]*?→[^\n]*?人数[^\n]*?→[^\n]*?角色[^\n]*?→"
            r"[^\n]*?系列[^\n]*?→[^\n]*?画师[^\n]*?→[^\n]*?一般标签",
            self.text)
        self.assertIsNotNone(m, "没找到按官方 6 段排列的 tag order 行")
        self.assertNotIn("七块", self.text)

    def test_says_quality_tags_are_the_models_job(self):
        """anima 系工作流只内置画师标签、没有质量词，所以人设必须让模型写。"""
        self.assertIn("质量词要你写", self.text)

    def test_says_the_negative_is_built_in(self):
        """负向词钉在渠道工作流里，`generate_image` 也没有 negative 参数。"""
        self.assertIn("负向词不用写", self.text)


class AnimaTagsSkillTest(_NeedsFiles):
    """SKILL.md 自身不能跟「默认使用」打架。"""

    @classmethod
    def setUpClass(cls):
        super(AnimaTagsSkillTest, cls).setUpClass()
        cls.text = _read(SKILL_MD)

    def test_no_longer_says_do_not_bring_it_up(self):
        """旧规则「不要在普通聊天中主动引入」会把默认流程顶回去。"""
        self.assertNotIn("不要在普通聊天中主动引入", self.text)

    def test_frontmatter_does_not_disown_general_image_work(self):
        """frontmatter 的 description 里也挂着旧口径：`仅当用户明确要求` /
        `不用于一般绘图或图像任务`。模型读到这句就会在普通生图请求时绕开本
        skill，等于把默认流程又关掉。"""
        self.assertNotIn("不用于一般绘图", self.text)
        self.assertNotIn("仅当用户明确要求", self.text)

    def test_query_goes_through_search_tags_first(self):
        """QQ 侧没有 shell，查库主路径必须是 search_tags 而不是 grep。"""
        self.assertIn("search_tags", self.text)
        i_tag = self.text.find("search_tags")
        i_grep = self.text.find("grep -P")
        self.assertGreater(i_tag, -1)
        if i_grep > -1:
            self.assertLess(i_tag, i_grep,
                            "search_tags 必须排在 grep 前面（QQ 侧没有 shell）")

    def test_defaults_to_mode_b(self):
        self.assertIn("默认 B 模式", self.text)

    def test_default_rating_tag_is_nsfw(self):
        """B 模式下「未指定时」的默认评级标签要是 nsfw，不是 safe。"""
        self.assertIn("本部署默认 `nsfw`", self.text)

    def test_has_a_multi_subject_section(self):
        self.assertIn("人数与多人场景", self.text)
        for tag in ("1girl", "2girls", "1girl, 1boy"):
            self.assertIn(tag, self.text, tag)

    def test_warns_about_the_4_plus_ceiling(self):
        """4 人以上会糊脸——这是 anima 系（SD1.5）的真实天花板，要写明。"""
        self.assertRegex(self.text, r"4 人以上|四人以上")

    def test_does_not_ban_multicolored_hair_for_two_people(self):
        """`multicolored hair` 是「同一个人两种发色」，不能拿来表达两人不同色。"""
        self.assertIn("multicolored hair", self.text)

    def test_channel_choice_is_not_parameter_advice(self):
        """铁律 6「永不输出参数建议」不能让模型连 skill 都不敢传。"""
        self.assertRegex(self.text, r"skill.{0,20}渠道名|渠道名.{0,30}不算参数建议")

    def test_cites_the_official_model_card(self):
        """规范必须标出处——不然下次谁都能凭感觉改。

        2026-10-25 用户要求「按互联网官方公认的来」，所以这里钉住来源链接，
        防止以后又被改回「我印象里应该是这样」。
        """
        self.assertIn("circlestone-labs/Anima", self.text)

    def test_has_the_official_six_section_tag_order(self):
        for seg in ("[quality / meta / year / safety]", "[1girl/1boy/1other]",
                    "[character]", "[series]", "[artist]", "[general tags]"):
            self.assertIn(seg, self.text, "缺段：%s" % seg)

    def test_no_longer_demands_a_negative_block(self):
        """旧模板要求输出「正向/负向」两个代码块 —— 负向是白给的，会误导用户。"""
        self.assertNotIn("默认输出只有以下两个代码块", self.text)
        self.assertNotIn("The default output is exactly these two blocks", self.text)

    def test_says_the_negative_is_baked_into_the_channel(self):
        self.assertIn("负向：不用你写", self.text)

    def test_keeps_the_artist_at_sign_rule(self):
        """官方强调：artist 不加 @ 效果很弱。"""
        self.assertIn("You must put @ in front of the artist", self.text)

    def test_keeps_the_tag_dropout_rule(self):
        """官方说不用写满所有标签——堆标签只会互相稀释。"""
        self.assertIn("tag dropout", self.text)


class GenerateImageDescriptionTest(unittest.TestCase):
    """工具描述也要跟上——模型是照着它写参数的。"""

    @classmethod
    def setUpClass(cls):
        from app.tools.normal.generate_image import tool
        cls.desc = tool["description"]
        cls.prompt_desc = tool["parameters"]["properties"]["prompt"]["description"]

    def test_description_asks_for_a_tag_lookup_first(self):
        self.assertIn("search_tags", self.desc)

    def test_description_requires_a_count_tag(self):
        self.assertIn("人数标签", self.desc)
        self.assertIn("2girls", self.desc)

    def test_description_warns_about_crowds(self):
        self.assertRegex(self.desc, r"4 人以上")

    def test_description_forbids_stacking_artist_tags(self):
        self.assertIn("画师标签不要写", self.desc)

    def test_description_asks_for_quality_tags(self):
        """anima 系工作流只内置了 `@kibro`，**没有质量词** —— 得模型自己写。

        2026-10-25 我一度写成「质量词已写死在渠道里、别再加 masterpiece」，
        那对 anima 系是错的：模型照做就会丢掉质量词，出图变素。
        """
        self.assertIn("质量词要自己写", self.desc)
        self.assertIn("masterpiece, best quality", self.desc)

    def test_description_says_no_negative_needed(self):
        self.assertIn("负向词不用写", self.desc)

    def test_prompt_param_mentions_count(self):
        self.assertIn("人数标签", self.prompt_desc)


class ToolHintTest(unittest.TestCase):
    """`Available Tools` 段里那条提示也要强调「每次」。"""

    def test_search_tags_hint_says_every_time(self):
        from app.agent_prompt import _build_tool_hints
        hints = _build_tool_hints("qq")
        m = re.search(r"- \*\*每次生图前都要先查库\*\*.{0,40}", hints)
        self.assertIsNotNone(m, "search_tags 的提示没强调「每次生图前」")


if __name__ == "__main__":
    unittest.main()
