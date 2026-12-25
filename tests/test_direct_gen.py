#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直达生图管道（app/direct_gen.py）测试。

核心契约（2026-10-05 渠道收归代码版 + 同日「AI 必须参与决策」版）：
- /菜单、裸 @、裸名字 → 菜单常量，零 LLM
- **提示词一律由 AI 产出**：代码里没有任何「英文提示词原样入队」「引用抽英文
  段直通」「成品串原样透传」的零转译旁路（用户原话：「ai 必须参与决策，绝对
  不能绕过 ai」）。
- 代码只做关键词匹配 → 渠道词打头（档位/画风/固定渠道词）→ **代码正则**定
  渠道（档位最核心：画风打错/没打 → 该档默认 clear），LLM 写提示词；正文
  一个字不碰（全文乱搜画风词会把 `1girl, soft lighting` 的 soft 删掉）。
- 带 NAI 权号 `::` 的**成品串** → 也过一次 AI，权号/画师串规则写在唯一模板里；
  渠道「点名词优先 → AI 判 → 代码只校验合法性」，两边都判不出就回问，
  **绝不静默落默认档**。
- **唯一模板 `_MASTER_TEMPLATE`**（2026-10-05 23:xx 用户拍板）：人设 + 两个工具
  （generate_image / recall_image）+ 渠道清单 + 最近对话 + 用户原话。四条按渠道
  分家的模板已全删。`_translate` 返回三态：生图 / `{reply}` 聊天 / None。
- 转译轮的渠道优先级：代码点名的 > 模型给的（开头说了 nai 就 nai）
- 裸 @ + 描述 / 画图动词 / 私聊裸英文 → 一次转译（LLM 判渠道 + 写提示词）
- 引用正文 + 只打渠道词 → 引用内容当描述，锁定渠道交给 AI
- 引用回执 +「再来一张」→ 同提示词换种子重跑，零转译
- 引用图 + 意见 → 改图管道（**一律真识图**）；明说机制词时必出图，没点名
  机制词且模型判「不是修改请求」→ @ 轮回反推文本、关键词轮闭嘴吞轮（""）
- @ 轮和关键词轮兜底 = 菜单——没引用/没图的轮要么生图要么菜单，
  绝不掉回 agent 接话（233 粉丝群 02:06 实录教训）
"""
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from app.features.image import random_tags
from app.features.image import direct_gen
from app.features.image import jobs as image_jobs
from app.features.image import log as image_log
from app import (qq_bot)
from app.features.image.direct_gen import MENU_TEXT
from app.tools.normal import generate_comic as gc
from app.tools.normal import generate_image as gi

RECEIPT = image_jobs.RECEIPT_SENT_MARK + "回执"

# 前置搜索（`_translate` 里的 search_agent）默认关掉。
#
# 为什么必须显式关：这些用例测的是**转译本身**，而搜索会给每次转译多打一次
# LLM。更麻烦的是 search_agent 用的是同一个 `app.integrations.llm` 模块对象——用例里
# `mock.patch.object(direct_gen.llm, "call_llm")` 会**连带把搜索那一路也
# mock 掉**，返回 MagicMock 而不是字符串，parse_tool_calls 拿到它行为未定义。
# 与其让每个用例各自处理，不如模块级统一关掉；要测搜索这一层的看
# `SearchHookTest`（它自己开）。
_search_off = None


def setUpModule():
    global _search_off
    _search_off = mock.patch.object(direct_gen, "SEARCH_ENABLED", False)
    _search_off.start()


def tearDownModule():
    if _search_off:
        _search_off.stop()


def _pc(text):
    """`_parse_channel` 的返回值 (skill, desc)。

    2026-10-07 起它回到两元组（原先那个 `alt` 第二渠道词上报已删——用户拍板
    「严格从左到右取第一个命中的」，不再上报）。保留这个小包装只为老用例
    少改字。
    """
    return direct_gen._parse_channel(text)


class ChannelParseTest(unittest.TestCase):
    """渠道解析收归代码：判据必须确定性，用群聊实录出题。"""

    def test_tier_and_style(self):
        for text, skill, desc in (
                ("三档 clear 初音未来", "hd_3_clear", "初音未来"),
                ("三档 soft 初音未来", "hd_3_soft", "初音未来"),
                ("二档 gloss 女骑士", "hd_3_gloss", "女骑士"),
                ("快档 一只柴犬在草地上", "hd_3_clear", "一只柴犬在草地上"),
                ("默认初音未来", "silver", "初音未来"),   # 无分隔符（2026-10-06 默认渠道 = silver）
                ("默认，纳西妲", "silver", "纳西妲"),
                ("默认 gloss 一个女孩", "hd_3_gloss", "一个女孩"),
                ("gloss 一个女孩", "hd_3_gloss", "一个女孩"),  # 只打画风
                ("三档 猫", "hd_3_clear", "猫"),               # 画风没打
                ("一档curvy 初音未来", "hd_3_curvy", "初音未来"),  # 连写
                ("nai 1girl, masterpiece", "nai", "1girl, masterpiece")):
            with self.subTest(text=text):
                got_skill, got_desc = _pc(text)
                self.assertEqual((got_skill, got_desc), (skill, desc))

    def test_fixed_channel_words(self):
        # 用户点名的固定渠道也要代码直判，不劳 LLM（2026-10-05）
        for text, skill, desc in (
                ("sd 一只猫", "image_gen_v1", "一只猫"),
                ("krea2米山舞 一个女孩", "krea2-yoneyama", "一个女孩"),
                ("krea2 亚洲真人 一个女孩", "krea2-asianmix", "一个女孩"),
                ("qwen 写实街拍", "qwen_image_v1", "写实街拍"),
                # 2026-11-18 用户拍板：qwen30 / qwen真人 已下架，旧点名词仍要
                # **吃掉**（不能漏进提示词），但渠道统一落默认 qwen_image_v1。
                ("qwen30步，图生图，白衣上写孔雀东南飞",
                 "qwen_image_v1", "图生图，白衣上写孔雀东南飞"),
                ("qwen 30 步 一只猫", "qwen_image_v1", "一只猫"),   # 中间夹空格也认
                ("qwen30 一只猫", "qwen_image_v1", "一只猫"),       # 不带「步」也认
                ("qwen真人，亚洲女孩", "qwen_image_v1", "亚洲女孩"),
                ("qwen 真人 亚洲女孩", "qwen_image_v1", "亚洲女孩"),
                ("，qwen真人，竖屏，jk日本女孩",
                 "qwen_image_v1", "竖屏，jk日本女孩"),
                ("qwen，亚洲女孩", "qwen_image_v1", "亚洲女孩"),  # 裸 qwen 不受影响
                ("nffa 插画少女", "nffa", "插画少女"),
                ("cunny 一个女孩", "cunny", "一个女孩"),   # 2026-10-05 新渠道
                ("miao 一个女孩", "miao", "一个女孩"),     # 2026-10-05 新渠道
                ("跑个cunny 白发兽耳", "cunny", "跑个  白发兽耳"),  # 动词残渣同 nai
                ("这个猪 跑 nai", "nai", "这个猪"),   # 渠道词不限位置+动词残渣
                ("nai 伊藤润二画风", "nai", "伊藤润二画风")):
            with self.subTest(text=text):
                self.assertEqual(_pc(text),
                                 (skill, desc))

    def test_anima_new_channels_parseable(self):
        """2026-12-11 留下的 ae/mh + 既有 q/guangrun：原话点名必须锁住，
        不能被裸 `anima` 当三档兜底吃成 hd_3_clear（群 233 实录：点 AE 跑了
        HD3-Clear）。id 原名 / 空格写法 / 中文点名词都要认。
        """
        for text, skill, desc in (
                ("anima-ae 少女", "anima-ae", "少女"),
                ("anima ae 少女", "anima-ae", "少女"),
                ("anima-mh 少女", "anima-mh", "少女"),
                ("anima mh 少女", "anima-mh", "少女"),
                ("anima-q 少女", "anima-q", "少女"),
                ("q版 少女", "anima-q", "少女"),
                ("anima q版 少女", "anima-q", "少女"),
                ("anima-guangrun 少女", "anima-guangrun", "少女"),
                ("anima光润 少女", "anima-guangrun", "少女"),
                ("光润 少女", "anima-guangrun", "少女")):
            with self.subTest(text=text):
                self.assertEqual(_pc(text), (skill, desc))

    def test_all_ten_krea2_channels_are_parseable(self):
        """krea2 系 10 条（2026-10-08 拆 5 条 → 10-09 加 3 条 → 10-10 加 写实/通用）：
        全名和夹空格两种写法都要认。

        中文长名是渠道词，`_FIXED_CHAN_RE` 的边界是 `[0-9A-Za-z_]`——CJK 不算
        边界，所以 `krea2米山舞` 能整体命中；同族长短名共存时**长名必须排在前面**
        （正则同起点左优先），否则会被短名吃掉。
        """
        for name, cid in (("krea2米山舞", "krea2-yoneyama"),
                          ("krea2日系", "krea2-rella"),
                          ("krea2亚洲真人", "krea2-asianmix"),
                          ("krea2动漫真人", "krea2-anime2real"),
                          ("krea2真人cos", "krea2-coscandid"),
                          ("krea2宝可梦", "krea2-pokemon"),
                          ("krea2柔光", "krea2-softlight"),
                          ("krea2奶油", "krea2-creamy"),
                          ("krea2写实", "krea2-real"),
                          ("krea2通用", "krea2-general"),
                          # 2026-11-04 新增：极光（用户挪进 loras 目录的那条）
                          ("krea2极光", "krea2-jiguang"),
                          # 2026-11-17 新增：极光单次采样版（同 LoRA、1024×1536、
                          # 不放大）。长名必须排在「krea2极光」前面，见下一个测试。
                          ("krea2极光单次", "krea2-jiguang-1x")):
            with self.subTest(name=name):
                self.assertEqual(_pc("%s 1girl" % name), (cid, "1girl"))
                # 名字里夹空格也认（`krea2 米山舞` / `krea2 真人 cos`）
                spaced = name.replace("krea2", "krea2 ", 1).replace("真人cos", "真人 cos")
                self.assertEqual(_pc("%s 1girl" % spaced), (cid, "1girl"))

    def test_bare_krea2_now_falls_back_to_general(self):
        """光说「krea2」→ krea2 系最中性的那条（**2026-10-16 用户拍板改口径**）。

        旧口径（已推翻）：通用 `krea2` 渠道 2026-10-08 下架后，光说「krea2」
        不算点名，整句原样交给模型。用户原话：「也放开吧，让 ai 自己选个
        krea2 的，不然老是跑偏」——现在落 `krea2-general`，**不是**把下架的
        那条渠道请回来（`skills/krea2` 仍是 `ARCHIVED_SKILLS`），只是给「没
        指定具体变体」一个落点。
        """
        for text, want in (("krea2 一个女孩", ("krea2-general", "一个女孩")),
                           ("krea2 1girl, masterpiece",
                            ("krea2-general", "1girl, masterpiece"))):
            with self.subTest(text=text):
                self.assertEqual(_pc(text), want)
        # ⚠️ 尾巴挡住 `-`：带连字符的 id 不许被裸词吃成 krea2-general
        self.assertEqual(_pc("krea2-coscandid 1girl")[0], "krea2-coscandid")

    def test_fixed_word_inside_english_prompt_is_ignored(self):
        # 档位在场时固定渠道词不参与（英文提示词里撞词不误判）
        self.assertEqual(
            _pc("三档 1girl, solo, sd style"),
            ("hd_3_clear", "1girl, solo, sd style"))

    def test_typo_style_falls_back(self):
        # 画风词打错：贴得回来（glss→gloss）就修正；贴不回来按档位默认 clear，
        # 原词留在描述里不丢。
        self.assertEqual(_pc("三档,glss,初音未来"),
                         ("hd_3_gloss", "初音未来"))
        skill, desc = _pc("三档,miku,初音未来")
        self.assertEqual(skill, "hd_3_clear")
        self.assertIn("miku", desc)

    def test_head_channel_word_beats_style_word(self):
        # 2026-10-05 私聊 2509355624 实录：「nai，真人 Cos 阿米娅…柔和…」被
        # 「柔和」抢走画风 → hd_3_soft。用户原话「我写了 nai 了！前缀已经是
        # nai 了！」：**开头的渠道词最高优先**，画风词只是画面内容留在描述里。
        for text, skill, desc in (
                ("nai，真人 Cos 阿米娅，蓝白制服，柔和光线",
                 "nai", "真人 Cos 阿米娅，蓝白制服，柔和光线"),
                ("nai 凯尔西 柔和", "nai", "凯尔西 柔和"),
                ("qwen 柔和光线的少女", "qwen_image_v1", "柔和光线的少女"),
                ("nffa curvy 少女", "nffa", "curvy 少女")):
            with self.subTest(text=text):
                self.assertEqual(_pc(text),
                                 (skill, desc))
        # 不在开头的渠道词照旧让位档位（英文 tag 撞词不误判）
        self.assertEqual(_pc("三档 1girl, solo, sd style"),
                         ("hd_3_clear", "1girl, solo, sd style"))

    def test_style_words_inside_the_body_are_not_channel_words(self):
        # 2026-10-05 实录（用户原话「英文提示词直接绕过 ai 结果导致一大堆的
        # 问题」）：画风词以前是 `_STYLE_RE.search(text)` **全文乱搜**，于是
        # `1girl, soft lighting` 的 soft 被当画风词——渠道抢成 hd_3_soft，
        # 那个词还被从正文里删掉（→ `1girl,   lighting`）。现在只在开头
        # 命令区认画风词，正文原样返回。
        for text in ("1girl, soft lighting, blue hair, best quality",
                     "masterpiece, gloss finish, portrait",
                     "1girl, curvy, swimsuit",
                     "nurse, clear eyes, 1girl",
                     "soft lighting, 1girl"):
            with self.subTest(text=text):
                self.assertEqual(_pc(text), (None, text))

    def test_danbooru_tag_with_underscores_is_not_a_channel_word(self):
        # `anime_nffa_1` 里的 nffa 前后都挨着下划线 → 不是点名词，不能从
        # 中间把提示词剪断。
        text = "solo, anime_nffa_1"
        self.assertEqual(_pc(text), (None, text))

    def test_reported_private_log_nai_case_locks_nai(self):
        # 2026-10-05 私聊 2831674699 实录（用户报「明明都已经说了 nai 和中文
        # 需求了，还是调用 anima」）：日志里第 28、34 行两条都是
        # `nai，真人 Cos 阿米娅…柔和室内光…`，被「柔和」抢成 hd_3_soft。
        # 现在开头的 nai 锁死渠道，正文整段原样交给 AI。
        text = ("nai，真人 Cos 阿米娅，角色服装以蓝白色为主，保留阿米娅的标志性"
                "配色与耳部装饰，人物站在书房落地镜前自拍，柔和室内光，低饱和"
                "色调，自然肤色，整体干净、文艺、安静。")
        skill, desc = _pc(text)
        self.assertEqual(skill, "nai")
        self.assertTrue(desc.startswith("真人 Cos 阿米娅"))
        self.assertIn("柔和室内光", desc)

    def test_positional_priority_first_keyword_wins(self):
        # 2026-10-05 用户拍板原话：「从开头开始匹配，第一个匹配到的是谁…
        # 谁靠前，谁的优先级最高」。固定渠道词和档位词**不按类型排序**，
        # 只看位置——「nai 只有 nai，没有档位；档位/画风是 anima 那一家的事」。
        for text, skill in (
                # 日志 #24/#26 实录：NAI 和 三档 同时出现 → NAI 靠前 → nai
                ("NAI，COSER，真人，亚洲少女，凯尔希，1girl，三档", "nai"),
                ("三档 nai 猫", "hd_3_clear"),      # 三档在位置 0
                ("猫 三档 nai", "hd_3_clear"),      # 三档@2 比 nai@5 靠前
                ("猫 nai 三档", "nai"),             # nai@2 比 三档@6 靠前
                ("sd 三档 猫", "image_gen_v1"),
                ("三档 sd 猫", "hd_3_clear"),
                # 档位词落在句子中间也要认（旧代码认，别退化）
                ("画个女孩 三档", "hd_3_clear"),
                ("画个女孩 三档 gloss", "hd_3_gloss"),
                # 档位和画风同族，谁前谁后都组合（「二档 gloss」的老用法反过来）
                ("gloss 三档 猫", "hd_3_gloss")):
            with self.subTest(text=text):
                self.assertEqual(_pc(text)[0], skill)

    def test_no_channel_word_returns_none(self):
        text = "初音未来，全身照，anime，正身平齐视角"
        self.assertEqual(_pc(text), (None, text))

    def test_own_name_expansion_is_stripped(self):
        # 群实录 2026-10-05 01:07：文字 @ 的昵称带括号扩展，顶着名字渠道词
        # 永远匹配不上。
        stripped = direct_gen._strip_own_names(
            "@大大怪（生图机器人，贼拉快，种类多） 三档 soft 初音未来")
        self.assertEqual(_pc(stripped),
                         ("hd_3_soft", "初音未来"))


class LeftmostChannelTest(unittest.TestCase):
    """两个渠道词并存时，**严格取从左到右第一个命中的**（2026-10-07 用户拍板）。

    用户原话：「他打 Six 三档，那就走 Six；如果是三档 Six，那就走三档——就看
    哪一个排在第一」。原先那套「上报第二个词让 AI 判」的 alt 机制已删。
    """

    def test_leftmost_channel_word_wins(self):
        for text, skill in (
                ("silver 三档", "hd_3_clear"),
                ("三档 silver", "hd_3_clear"),
                ("jank 二档", "hd_3_clear"),
                ("二档 jank", "hd_3_clear"),
                ("silver 快档", "hd_3_clear"),
                ("silver 三档 gloss", "hd_3_gloss"),
                ("silver 三档 女骑士", "hd_3_clear"),
                # 固定渠道词排在档位词前面 → 固定词赢
                ("nai 三档", "nai"),
                # 档位词排在固定词前面 → 档位词赢
                ("三档 qwen", "hd_3_clear"),
                ("画个女孩 三档 qwen", "hd_3_clear")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text)[0], skill)

    def test_no_alt_pollution_in_desc(self):
        # 认不出的自定义渠道词（silver / jank）留在正文里，等 AI 判——代码
        # 不上报、不裁决。
        self.assertEqual(direct_gen._parse_channel("silver 三档"),
                         ("hd_3_clear", "silver"))
        self.assertEqual(direct_gen._parse_channel("silver 三档 女骑士"),
                         ("hd_3_clear", "silver  女骑士"))

    def test_chan_hint_stays_a_command_when_unambiguous(self):
        """只有一个渠道词时维持老口径（「就用它」），别把 AI 搞犹豫。"""
        captured = {}

        def fake_ask(content):
            captured["content"] = content
            return {"reply": "好的"}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask):
            direct_gen._translate("三档 女骑士", [], skill="hd_3_clear")
        self.assertIn("就用它", captured["content"])


class GroupSingleImageHintTest(unittest.TestCase):
    """群聊里给模型的附加说明（2026-10-30 用户拍板：「群聊一律单图」）。

    `_translate` 没有 target 形参（四个调用点都不带会话身份），所以判据走
    `qq_api.current_context()` 的线程本地绑定——本函数恒在会话线程里跑。
    网页端 / 测试没有绑定 → `(None, None)` → 不加这段，行为不变。

    这段 hint 和模板正文是**两处都要写**：模板说明「这条路只在私聊成立」，
    hint 说明「本轮就是群聊」。只写模板的话，模型还得自己去猜此刻在哪儿。
    """

    def _content(self, ctx, text="画 5 张 女骑士"):
        captured = {}

        def fake_ask(content):
            captured["content"] = content
            return {"reply": "好的"}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=ctx):
            direct_gen._translate(text, [])
        return captured.get("content", "")

    def test_group_turn_is_told_to_draw_one(self):
        c = self._content(("group", "9"))
        self.assertIn("本轮在", c)
        self.assertIn("群聊", c)
        self.assertIn("只出一张", c)

    def test_private_turn_gets_no_group_hint(self):
        self.assertNotIn("本轮在", self._content(("private", "42")) or "")

    def test_no_binding_means_no_hint(self):
        """网页端 / 测试没有会话绑定，不该被塞进一段「本轮在群聊」。"""
        self.assertNotIn("本轮在", self._content((None, None)) or "")


class SkillIdChannelTest(unittest.TestCase):
    """用户直接给**渠道 id 原名**时也要认（2026-10-16 用户报）。

    实录：用户把机器人回执里那句
    `[直达生图] krea2-coscandid：realistic cosplay photo, 1girl, …`
    整行复制回来当指令发（同一句试了三次，23:01 / 23:05 / 23:06），三次都判
    「没点名渠道」→ 走默认 anima多图。病根：`_FIXED_CHAN_RE` 里登记的**全是
    中文名**（`krea2真人cos` 等）——38 个渠道里 **29 个用 id 喊它都认不出**
    （silver / silver-hd / hd_3_* / jank / qwen_image_v1 / krea2-* 全系…）。

    **只收含 `-` / `_` 的复合 id**：`silver` / `jank` 这类单词 id 不收——
    「silver 三档」→ hd_3_clear 是既有行为（见 `LeftmostChannelTest`），而且
    `silver hair, 1girl` 这种英文 tag 开头会被误判成渠道。
    """

    def test_the_incident_line(self):
        """事故原话：整行复制回来的「id：英文提示词」。"""
        text = ("krea2-coscandid：realistic cosplay photo, 1girl, "
                "yae_miko_(genshin impact), pink hair")
        self.assertEqual(
            direct_gen._parse_channel(text),
            ("krea2-coscandid", "realistic cosplay photo, 1girl, "
                                "yae_miko_(genshin impact), pink hair"))

    def test_compound_ids_are_recognized(self):
        for text, skill in (("krea2-coscandid 一只猫", "krea2-coscandid"),
                            ("krea2-coscandid", "krea2-coscandid"),
                            ("silver-hd 一只猫", "silver-hd"),
                            ("hd_3_gloss 一只猫", "hd_3_gloss"),
                            ("image_gen_v1 一只猫", "image_gen_v1"),
                            ("用 krea2-anime2real 跑一版", "krea2-anime2real"),
                            ("qwen_image_v1 一只猫", "qwen_image_v1")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text)[0], skill)

    def test_rs29_belongs_to_anima_not_moss_rs_29(self):
        """anima 的 rs29 不能被 MOSS 画风库的 rs-29 抢走（归一化都变 rs29）。"""
        self.assertEqual(direct_gen._parse_channel("rs29 一个女孩"),
                         ("rs29", "一个女孩"))
        self.assertEqual(direct_gen._parse_channel("rs-29 一个女孩"),
                         ("rs-29", "一个女孩"))
        self.assertEqual(direct_gen._fixed_chan("rs29", ""), "rs29")
        self.assertEqual(direct_gen._fixed_chan("rs-29", ""), "rs-29")
        self.assertEqual(direct_gen._fixed_chan("rs_29", ""), "rs29")
        self.assertEqual(direct_gen._fixed_chan("rs 29", ""), "rs29")

    def test_unknown_compound_word_is_not_a_channel(self):
        """带下划线的英文 tag 一大堆（yae_miko_ / pink_hair），没命中白名单
        就不是渠道——这道闸保证它只是正文。"""
        text = "1girl, yae_miko_(genshin impact), pink_hair, blue eyes"
        self.assertEqual(direct_gen._parse_channel(text), (None, text))

    def test_single_word_ids_still_fall_through(self):
        """单词 id 维持老口径（有测试钉着，别顺手放开）。"""
        # 「silver 三档」→ 档位词接手，silver 留在正文里由 AI 判
        self.assertEqual(direct_gen._parse_channel("silver 三档"),
                         ("hd_3_clear", "silver"))
        self.assertEqual(direct_gen._parse_channel("jank 二档")[0], "hd_3_clear")
        # 英文 tag 开头的 silver 是画面内容（银发），不是渠道
        text = "silver hair, 1girl, blue eyes"
        self.assertEqual(direct_gen._parse_channel(text), (None, text))


class BareKrea2WordTest(unittest.TestCase):
    """krea2 系的中文点名词**不带 `krea2` 前缀也认**（2026-10-16 用户拍板）。

    原话：「也放开吧，让 ai 自己选个 krea2 的，不然老是跑偏」。实录：私聊
    `亚洲真人 不穿衣服 高抬腿 腿部特写` 认不出渠道 → 落默认 anima多图
    （10 格漫画）。**这不是 bug 修，是用户主动扩了识别的口子。**

    分两档，判据不同：

    - **独特词**（亚洲真人 / 动漫真人 / 宝可梦 / 米山舞 / 铭音 / 鬼针草）：
      当正文形容词用几乎不可能，**全句可认**（跟既有中文点名词同待遇）。
    - **通用词**（写实 / 通用 / 奶油 / 柔光 / 日系）：日常就是形容词，**只认
      开头**那一次、且后跟分隔符——`写实点的猫` 必须留在正文里给 AI。
    """

    def test_the_incident_line(self):
        """事故原话：句首一个风格词，后面全是画面内容。"""
        self.assertEqual(
            direct_gen._parse_channel("亚洲真人 不穿衣服 高抬腿 腿部特写"),
            ("krea2-asianmix", "不穿衣服 高抬腿 腿部特写"))

    def test_unique_words_are_recognized_anywhere(self):
        for text, skill in (("动漫真人 一只猫", "krea2-anime2real"),
                            ("宝可梦 皮卡丘", "krea2-pokemon"),
                            ("米山舞 初音未来", "krea2-yoneyama"),
                            ("铭音 初音未来", "krea2-mingyin"),
                            ("画个亚洲真人", "krea2-asianmix")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text)[0], skill)

    def test_guizhencao_without_prefix_lands_on_krea2(self):
        """两边同名的词，无前缀时按用户拍板落 krea2 那条；带前缀各走各的。"""
        self.assertEqual(direct_gen._parse_channel("鬼针草 初音未来"),
                         ("krea2-guizhencao", "初音未来"))
        self.assertEqual(direct_gen._parse_channel("anima鬼针草 初音")[0],
                         "anima-guizhencao")
        self.assertEqual(direct_gen._parse_channel("krea2鬼针草 初音")[0],
                         "krea2-guizhencao")
        # 2026-11-04：极光是独特词，裸名也认，照样落 krea2-jiguang
        self.assertEqual(direct_gen._parse_channel("极光 初音")[0],
                         "krea2-jiguang")

    def test_jiguang_single_is_not_eaten_by_jiguang(self):
        """「极光单次」必须整串吃掉，不能落成「极光」+ 正文里剩「单次」。

        2026-11-17 加 `krea2-jiguang-1x`（单次采样版，和完整版挂同一个 LoRA）。
        `krea2极光` 是它的前缀——正则同起点左优先、裸词分支也是 `极光` 在前，
        两处都要把长名排前面，否则「单次」两个字会被当画面内容喂进提示词，
        渠道还会静默落回完整版（同 2026-10-08 `krea2米山舞` 被吃成 `krea2`）。
        """
        for text, desc in (("krea2极光单次 1girl", "1girl"),
                           ("krea2 极光 单次 海边", "海边"),
                           ("krea2极光单次，少女", "少女"),
                           ("极光单次 少女", "少女"),
                           ("krea2-jiguang-1x 1girl solo", "1girl solo")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text),
                                 ("krea2-jiguang-1x", desc))
        # 完整版两个写法一个都不能被抢走（长名在前不等于短名失效）
        self.assertEqual(direct_gen._parse_channel("krea2极光 1girl"),
                         ("krea2-jiguang", "1girl"))
        self.assertEqual(direct_gen._parse_channel("极光 1girl"),
                         ("krea2-jiguang", "1girl"))

    def test_flesh_needs_anima_prefix(self):
        """2026-10-23 新增 `anima-flesh`：带 `anima` 前缀才点名。

        裸「肉感」在 `_STYLE_ALIASES` 里是活的画风词（curvy = `hd_3_curvy`），
        所以固定表**只登记带前缀的写法**——不然后缀成天挂在嘴边的「再肉感一点」
        会被抢成渠道。这就是 2026-10-11「anima柔和」改名那次踩过的双关，
        现在用测试钉住两边各走各的。
        """
        self.assertEqual(direct_gen._parse_channel("anima肉感 女仆"),
                         ("anima-flesh", "女仆"))
        self.assertEqual(direct_gen._parse_channel("anima-flesh 女仆")[0],
                         "anima-flesh")
        # 裸「肉感」照旧是画风词，不能被新渠道抢走
        self.assertEqual(direct_gen._parse_channel("肉感 女仆")[0],
                         "hd_3_curvy")

    def test_bare_krea2_falls_back_to_general(self):
        """光打「krea2」两个字 → 族里最中性的那条。"""
        self.assertEqual(direct_gen._parse_channel("krea2 一只猫"),
                         ("krea2-general", "一只猫"))

    def test_bare_krea2_does_not_eat_compound_ids(self):
        """⚠️ 裸 `krea2` 的尾巴必须挡住 `-`：机器人回执里那句
        `krea2-coscandid：…` 不许被吃成 `krea2`（渠道锁成 general）。"""
        text = "krea2-coscandid：realistic cosplay photo, 1girl"
        self.assertEqual(direct_gen._parse_channel(text)[0], "krea2-coscandid")

    def test_moss_has_a_single_twenty_five_step_channel(self):
        """2026-10-28 晚用户拍板：**MOSS 只留一条 25 步渠道**。

        原话「改成 25 步长吧，25 步长的效果可以了，不需要 50 步长了，然后我们 moss
        默认跑 25 步长即可…比 8 步长的快速版本好用，8 步长效果很差，我们 moss 以后
        就一个 25 步长的渠道即可」。

        所以 `moss8` / `moss50` / `moss_page` / 4 步 `moss` 全部进
        `app/skills.ARCHIVED_SKILLS`，唯一活着的是 `skills/moss-qunyou/`（25 步）。
        这里钉住两件事：
        ① 所有老喊法都落到 `moss-qunyou`，**不许报错、不许降级到默认渠道**；
        ② 新词「moss25 / moss 25步」也认，而且「步」要被一起吃掉。

        ⚠️ 关键在尾巴：裸 `moss` 的 `(?![0-9A-Za-z_])` 会把 `moss50` 里的数字挡住，
        所以长名必须显式登记、且排在裸词前面。`mossy` 这种真单词仍留在正文里。
        """
        CH = "moss-qunyou"
        for text, want in (("moss 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss25 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss 25步 招牌", ("moss-qunyou", "招牌")),
                           # 已下架的三个步数档：老说法不报错，但一律回 25 步这条
                           ("moss8 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss 8步 招牌", ("moss-qunyou", "招牌")),
                           ("moss8步 招牌", ("moss-qunyou", "招牌")),
                           ("moss8v 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss50 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss50步 招牌", ("moss-qunyou", "招牌")),
                           ("moss4 一只猫", ("moss-qunyou", "一只猫")),
                           ("moss 4步 招牌", ("moss-qunyou", "招牌"))):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text), want)
        # 渠道 id 本身也要能直接点名（AI 填 skill 字段走的就是这条路）
        self.assertEqual(direct_gen._parse_channel("moss-qunyou 一只猫")[0], CH)
        self.assertIsNone(direct_gen._parse_channel("mossy stone wall")[0])
        # 旧名 `moss45` 早在 10-20 就停用了：不能被认成渠道
        self.assertIsNone(direct_gen._parse_channel("moss45 一只猫")[0])

    def test_plain_words_only_at_the_head(self):
        for text, skill in (("写实 一只猫", "krea2-real"),
                            ("通用 一只猫", "krea2-general"),
                            ("奶油 一只猫", "krea2-creamy"),
                            ("柔光 一只猫", "krea2-softlight"),
                            ("日系 一只猫", "krea2-rella"),
                            ("写实", "krea2-real")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text)[0], skill)

    def test_plain_words_need_a_separator(self):
        """后不跟分隔符的（`写实点的猫`）是描述，留在正文里给 AI。"""
        for text in ("写实点的猫", "日系风格的少女", "奶油色调的房间",
                     "光线柔和一点"):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._parse_channel(text), (None, text))

    def test_named_channel_still_wins_over_plain_words(self):
        """位置优先：前面点了名 / 打了档位的一律按那个来。"""
        self.assertEqual(direct_gen._parse_channel("nai 写实 一只猫"),
                         ("nai", "写实 一只猫"))
        self.assertEqual(direct_gen._parse_channel("三档 写实 一只猫"),
                         ("hd_3_clear", "写实 一只猫"))

    def test_prefixed_long_names_still_win(self):
        """带前缀的长名不许被裸词抢（同起点左优先，短名不许排前面）。"""
        self.assertEqual(direct_gen._parse_channel("krea2米山舞 1girl"),
                         ("krea2-yoneyama", "1girl"))
        self.assertEqual(direct_gen._parse_channel("krea2亚洲真人 一只猫"),
                         ("krea2-asianmix", "一只猫"))


class AttributionStripTest(unittest.TestCase):
    """署名剥离不许吃掉渠道名（2026-10-16 用户报）。

    事故链：`_ATTRIBUTION_RE`（行首 1~20 字 + 全角冒号，本来是用剥群聊署名
    「胡桃桃：好」的）把 `krea2-coscandid：realistic cosplay photo…` 的前缀
    当**署名**整段剥掉 → `_parse_channel` 拿到的是剥完的纯英文（认不出渠道）
    → 静默走默认 anima多图。23:01 / 23:05 / 23:06 三次原话全中。

    ⚠️ **群聊署名照剥**（这是它存在的理由），只对「前缀本身是渠道词」放行。
    """

    def test_channel_prefix_is_not_an_attribution(self):
        for text in ("krea2-coscandid：realistic cosplay photo, 1girl",
                     "silver-hd：1girl", "hd_3_gloss：1girl",
                     "anima-real：1girl", "三档：女骑士",
                     "nai：1girl, blue hair",
                     # 2026-10-16 放开的裸后缀词同样不许当署名剥
                     "亚洲真人：一只猫", "宝可梦：皮卡丘"):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._strip_attribution(text), text)

    def test_real_attribution_is_still_stripped(self):
        for text, want in (("胡桃桃：好", "好"),
                           ("月笙如歌：画一只猫", "画一只猫"),
                           ("大大怪：你好", "你好")):
            with self.subTest(text=text):
                self.assertEqual(direct_gen._strip_attribution(text), want)

    def test_strip_is_per_line(self):
        self.assertEqual(
            direct_gen._strip_attribution("胡桃桃：好\nkrea2-coscandid：一只猫"),
            "好\nkrea2-coscandid：一只猫")

    def test_the_incident_line_survives_into_channel_parsing(self):
        """端到端：剥完署名还能认出渠道（修之前这里拿到纯英文 → None）。"""
        text = ("krea2-coscandid：realistic cosplay photo, 1girl, "
                "yae_miko_(genshin impact)")
        self.assertEqual(
            direct_gen._parse_channel(direct_gen._strip_attribution(text))[0],
            "krea2-coscandid")


class MenuAndGateTest(unittest.TestCase):
    def test_menu_keywords_return_constant(self):
        # 2026-10-05 23:xx 用户拍板：**只有用户明确要菜单**才回常量。
        for t in ("菜单", "！菜单", "help", "帮助", "指令"):
            with self.subTest(t=t):
                with mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
                    out = direct_gen.decide(t, [], False)
                self.assertEqual(out, direct_gen.MENU_TEXT)
                m_llm.assert_not_called()

    def test_bare_at_is_not_taken_over(self):
        # 裸 @ / 裸名字（剥完啥都不剩）→ 没内容可判，不接管（交回上层），
        # **不再回菜单**（2026-10-05 用户拍板：删掉菜单触发）。
        with mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
            self.assertIsNone(direct_gen.decide("", [], False))
        m_llm.assert_not_called()

    def test_guide_keywords_return_detailed_constant(self):
        # 2026-10-05 用户拍板：/菜单 和「使用指南」= 详细版；裸「菜单」
        # 维持短菜单。全部零 LLM。
        for t in ("/菜单", "／菜单", "使用指南", "详细使用指南",
                  "使用说明", "胡桃桃：使用指南"):
            with self.subTest(t=t):
                with mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
                    out = direct_gen.decide(t, [], False)
                self.assertEqual(out, direct_gen.GUIDE_TEXT)
                m_llm.assert_not_called()
        # 短菜单里要指路到详细版
        self.assertIn("使用指南", direct_gen.MENU_TEXT)

    def test_menu_mentions_the_hd_channel(self):
        """短菜单给 silver-hd 一行曝光（2026-10-07 用户拍板）——短菜单本身
        不列渠道，但「超清」这条得让用户看得见。"""
        self.assertIn("silver-hd", direct_gen.MENU_TEXT)

    def test_attribution_prefix_is_stripped_before_menu_match(self):
        self.assertEqual(
            direct_gen.decide("胡桃桃：菜单", [], False),
            direct_gen.MENU_TEXT)

    def test_voluntary_turns_never_taken_over(self):
        self.assertIsNone(direct_gen.decide("画一只猫", [], True))

    def test_at_chatter_goes_to_ai_and_replies(self):
        # @ 轮闲聊 → 过一次 AI；AI 判「是聊天」→ 把 reply 发出去（不回菜单）
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "", "prompt": "", '
                                            '"reply": "哈哈，今天确实不错"}'
                               ) as m_llm:
            out = direct_gen.decide("今天天气不错", [], False, at_me=True)
        self.assertEqual(out, "哈哈，今天确实不错")
        self.assertEqual(m_llm.call_count, 1)

    def test_keyword_chatter_now_goes_to_ai(self):
        # 2026-10-05 23:xx 用户拍板：命中触发词不再回菜单——一律交给 AI 判
        # 意图（是画图就画，是聊天就回话）。关键词轮（at_me=False）也一样。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "", "prompt": "", '
                                            '"reply": "我在"}') as m_llm:
            out = direct_gen.decide("进黑名单你都喊不出大大怪",
                                    [], False, at_me=False)
        self.assertEqual(out, "我在")
        self.assertEqual(m_llm.call_count, 1)


class AgentModelSelectionTest(unittest.TestCase):
    """管理页给 QQ agent 选的模型必须作用到直达生图这条轻量调用。

    2026-11-18 现场：管理页已选 DeepSeek 官方，日志却先打中转站
    `cx_a1b2c3d4`，再降级到 `deepseek/deepseek-flash`。根因是 `direct_gen._ask`
    恒走全局降级链，没读 agent.json。
    """

    def test_agent_provider_becomes_strict_head(self):
        with mock.patch("app.core.agents.agent_config",
                        return_value={"provider": "deepseek", "model": ""}):
            self.assertEqual(direct_gen._llm_target("qq"),
                             ("deepseek", None, True))

    def test_decide_passes_agent_model_to_llm(self):
        reply = '{"skill": "", "prompt": "", "reply": "在的"}'
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=reply) as m_llm, \
             mock.patch("app.core.agents.agent_config",
                        return_value={"provider": "deepseek", "model": ""}):
            out = direct_gen.decide("今天天气不错", [], False, agent_id="qq")
        self.assertEqual(out, "在的")
        kwargs = m_llm.call_args.kwargs
        self.assertEqual(kwargs.get("provider"), "deepseek")
        self.assertIsNone(kwargs.get("model"))
        self.assertTrue(kwargs.get("strict"))


class DirectEnqueueTest(unittest.TestCase):
    def _decide(self, llm_reply, text="画一只戴帽子的橘猫", history=None,
                at_me=True, quoted=""):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen, \
             mock.patch.object(gc, "_generate_comic",
                               return_value=RECEIPT) as m_comic:
            out = direct_gen.decide(text, history or [], False, at_me=at_me)
        # 没点名渠道的那几个用例会落默认的 anima多图，走的是 m_comic 这条
        self.m_comic = m_comic
        return out, m_llm, m_gen

    def test_translated_json_enqueues_directly(self):
        out, m_llm, m_gen = self._decide(
            '{"skill": "hd_3_gloss", "prompt": "1girl, hat"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, hat", skill="hd_3_gloss",
                                      _skip_confirm=True)
        self.assertEqual(m_llm.call_count, 1)
        self.assertEqual(m_llm.call_args[0][0][0]["role"], "user")

    def test_landscape_word_is_not_fed_to_the_ai(self):
        """「横屏 / 横版 / 横图」是**出图方向指令**，不是画面内容 → 给 AI 看之前
        抠掉，免得被当成描述写进提示词（中文写进英文 tag 串就是垃圾）。

        判据**不在这儿**——`image_jobs.turn_is_landscape()` 读的是本轮**原话**，
        所以这儿抠掉不影响横屏生效。这条只钉「别把方向词当描述喂进去」。
        """
        out, m_llm, m_gen = self._decide(
            '{"skill": "silver", "prompt": "1girl"}',
            text="silver 横屏 一个女孩")
        seen = str(m_llm.call_args[0][0][0]["content"])
        self.assertNotIn("横屏", seen)
        self.assertIn("silver", seen)
        self.assertIn("一个女孩", seen)

    def test_recent_history_filters_menu_and_receipts(self):
        # 最近10条上下文要滤掉菜单和回执（2026-10-05 用户点名），指令本身留着
        hist = [{"role": "assistant", "content": MENU_TEXT},
                {"role": "assistant", "content": "任务已提交，正在画了。"},
                {"role": "user", "content": "三档 clear 初音未来"},
                {"role": "assistant",
                 "content": "[直达生图] hd_3_clear：miku"},
                {"role": "user", "content": "那只猫真可爱"}]
        out, m_llm, _ = self._decide(
            '{"skill": "hd_3_clear", "prompt": "cat"}',
            text="把它画出来", history=hist)
        self.assertEqual(out, "")
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("那只猫真可爱", sent)
        self.assertIn("三档 clear 初音未来", sent)
        self.assertNotIn("🎨", sent)
        self.assertNotIn("任务已提交", sent)

    def test_unknown_skill_falls_back_to_the_default_channel(self):
        """模型填了个不存在的渠道、用户又没点名 → 走**默认渠道 silver**。

        2026-10-17 用户拍板换回银（原话：「帮我把 silver 作为默认渠道吧，现在
        这个 anima多图效果太差了」）。2026-10-16 那天曾把默认设成 anima多图
        3 张，实测画质不行，又翻回来了。anima多图 仍在，明说才走。
        """
        out, _, m_gen = self._decide(
            '{"skill": "gpt4o-image", "prompt": "cat"}')
        self.assertEqual(out, "")
        # 不许把用户的话交给瞎填的渠道，但要落默认银出一张
        m_gen.assert_called_once_with("cat", skill="silver",
                                      _skip_confirm=True)
        self.m_comic.assert_not_called()

    def test_named_silver_is_still_a_single_image(self):
        """silver 是**保留**的单张渠道：明说它就走单图，不被默认的多图顶掉。

        用户 2026-10-16 原话：「silver 本身就是一个生图渠道，这个得保留的」。
        """
        out, _, m_gen = self._decide('{"skill": "silver", "prompt": "1girl"}',
                                     text="silver 女骑士")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl", skill="silver",
                                      _skip_confirm=True)
        self.m_comic.assert_not_called()

    def test_command_word_skill_is_mapped_to_its_id(self):
        """模型有时填**命令词**而不是渠道 id（模板里写着「sd = image_gen_v1」，
        它就直接填 `sd`），而白名单里只有 id → 会静默降级成默认档。

        2026-10-08 实录：用户要 10 张漫画，模型填 skill="sd"，回落 silver，
        回执写「当前渠道：silver」。过一遍命令词映射。
        """
        # 米山舞 / 宝可梦 的目录已不在（前者 2026-12-10 封存），点名会落默认档，
        # 不再能映射入队；这里只留还在卖的两条验「命令词 → id」这层映射。
        for word, cid in (("sd", "image_gen_v1"), ("qwen", "qwen_image_v1"),
                          ("nai", "nai"),
                          ("krea2真人cos", "krea2-coscandid"),
                          ("krea2奶油", "krea2-creamy")):
            with self.subTest(word=word):
                out, _, m_gen = self._decide(
                    '{"skill": "%s", "prompt": "cat"}' % word)
                self.assertEqual(out, "")
                self.assertEqual(m_gen.call_args.kwargs["skill"], cid)

    def test_bare_at_description_runs_default(self):
        # 群实录 2026-10-05 01:07：裸 @ + 描述没有动词，之前被回菜单，
        # 现在默认档直跑
        out, m_llm, m_gen = self._decide(
            '{"skill": "hd_3_clear", "prompt": "hatsune miku"}',
            text="初音未来，全身照，anime，正身平齐视角")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("hatsune miku", skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_channel_lead_locks_skill_and_skips_channel_judgement(self):
        # 渠道词打头 → 代码定渠道，LLM 只扩写
        out, m_llm, m_gen = self._decide(
            '{"skill": "hd_3_clear", "prompt": "hatsune miku"}',
            text="三档 clear 初音未来")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("hatsune miku", skill="hd_3_clear",
                                      _skip_confirm=True)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("本轮开头点名了渠道：hd_3_clear", sent)
        self.assertIn("初音未来", sent)

    def test_typo_style_resolves_in_full_pipeline(self):
        out, _, m_gen = self._decide(
            '{"skill": "hd_3_gloss", "prompt": "miku"}',
            text="三档,glss,初音未来")
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_gloss")

    def test_head_channel_word_survives_translation(self):
        # 全链路：开头点名 nai + 描述里有画风词 → 代码锁 nai，模型回 hd_3_soft
        # 也不许顶掉（2026-10-05 私聊实录的那一条）。
        out, _m, m_gen = self._decide(
            '{"skill": "hd_3_soft", "prompt": "1girl, cosplay, soft light"}',
            text="nai，真人 Cos 阿米娅，柔和光线")
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "nai")

    def test_non_image_verdict_not_taken_over(self):
        # 模型既没判出图、也没给话 → 不接管（交回上层），**不回菜单**
        # （2026-10-05 用户拍板：删掉菜单触发）。
        out, m_llm, m_gen = self._decide('{"skill": "", "prompt": ""}')
        self.assertIsNone(out)
        m_gen.assert_not_called()

    def test_broken_json_not_taken_over(self):
        for bad in ("我不是 JSON", '{"skill": "hd_3_clear"',
                    '前置废话 {"skill": ok}'):
            with self.subTest(bad=bad):
                out, m_llm, m_gen = self._decide(bad)
                self.assertIsNone(out)
                m_gen.assert_not_called()

    def test_llm_failure_not_taken_over(self):
        # 转译调用失败 → 不接管（交回上层），不回菜单。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               side_effect=RuntimeError("429")), \
             mock.patch.object(gi, "_generate_image") as m_gen:
            out_at = direct_gen.decide("画一只猫", [], False, at_me=True)
            out_kw = direct_gen.decide("画一只猫", [], False, at_me=False)
        self.assertIsNone(out_at)
        self.assertIsNone(out_kw)
        m_gen.assert_not_called()

    def test_tool_error_is_humanized(self):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "nai", "prompt": "x"}'), \
             mock.patch.object(gi, "_generate_image",
                               return_value="错误：NAI 仅支持 QQ。"
                                            "直接告诉对方现在用不了。"):
            out = direct_gen.decide("nai 画一只猫", [], False)
        self.assertEqual(out, "错误：NAI 仅支持 QQ。")


class QuotedPromptTest(unittest.TestCase):
    """引用正文当提示词：引用一条带描述的消息 + 只发渠道词。"""

    def _decide(self, text, llm_reply, quoted, last_job=None, history=None):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            if last_job:
                direct_gen._remember_job("group_1", last_job["skill"],
                                         last_job["prompt"])
            out = direct_gen.decide(text, history or [], False, at_me=False)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_llm, m_gen

    def test_quoted_english_prompt_goes_through_ai(self):
        # 2026-10-05 用户拍板（「ai 必须参与决策，绝对不能绕过 ai」）：引用
        # 正文也不再抽英文段直通，锁定渠道过一次 AI。
        out, m_llm, m_gen = self._decide(
            "快档 gloss",
            '{"skill": "hd_3_gloss", "prompt": "1girl, solo, white dress"}',
            quoted="1girl, solo, white dress, standing in a garden")
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("本轮开头点名了渠道：hd_3_gloss", sent)
        self.assertIn("1girl, solo, white dress, standing in a garden", sent)
        m_gen.assert_called_once_with("1girl, solo, white dress",
                                      skill="hd_3_gloss",
                                      _skip_confirm=True)

    def test_quoted_chinese_prompt_goes_through_translate(self):
        # 中文引用照旧走锁定渠道扩写
        out, m_llm, m_gen = self._decide(
            "三档",
            '{"skill": "hd_3_clear", "prompt": "1girl, hat"}',
            quoted="一个女孩在花园里")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, hat", skill="hd_3_clear",
                                      _skip_confirm=True)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("花园", sent)
        self.assertIn("本轮开头点名了渠道：hd_3_clear", sent)

    def test_quoted_reverse_reply_goes_through_ai(self):
        # 引用机器人的反推回复 + 渠道词 → 正文照样交给 AI（不再剥头直用 tag）
        out, m_llm, m_gen = self._decide(
            "三档",
            '{"skill": "hd_3_clear", "prompt": "1girl, twintails, aqua hair"}',
            quoted=direct_gen._REVERSE_HEADER + "\n1girl, twintails, aqua hair")
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_called_once_with("1girl, twintails, aqua hair",
                                      skill="hd_3_clear", _skip_confirm=True)

    def test_quoted_menu_is_rejected(self):
        out, m_llm, m_gen = self._decide("三档", "x", quoted=MENU_TEXT)
        self.assertIn("引用", out)
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_quoted_receipt_goes_through_the_model(self):
        """引用生图回执 + 需求 → **必须过模型**（2026-12-06 用户拍板）。

        原来这里是零 LLM 直出：引用回执 + 本会话有上一单 → 原样重跑上一张。
        判据没看原话里有没有新需求，用户「阿黑颜、粉心瞳孔、双手比耶、地上水渍」
        被整段丢掉，账本逐字相同可查（怀远 1486431795 22:41）。现在回执只当
        事实给模型，原样重跑还是改词由模型自己判。
        """
        out, m_llm, m_gen = self._decide(
            "三档",
            '{"skill": "hd_3_clear", "prompt": "miku, old"}',
            quoted="生图完成已发回：1/1 张（编号 HT-20261005-010329-595，"
                   "渠道 hd_3_curvy，seed 3357761196，耗时 62.3 秒）",
            last_job={"skill": "hd_3_curvy", "prompt": "miku, old"})
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)      # 不再零调用直出
        # 走 `_enqueue` → 下游还会带 user_text / skip_dup，只断言提示词和渠道。
        self.assertEqual(m_gen.call_args[0][0], "miku, old")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_clear")

    def test_quoted_placeholder_is_rejected_not_translated(self):
        # 2026-10-05 02:59 实录：引用机器人自己发的回执时 get_msg 拉不到，
        # 占位符被当提示词喂转译，9B 把历史里的旧 tag 抄出来，生成与引用
        # 毫无关系。现在占位符引用一律拒绝并提示重发，零 LLM。
        for quoted in ("[引用的消息无法读取]", "[图片]", "（图片）",
                       "（没有可读内容）"):
            with self.subTest(quoted=quoted):
                out, m_llm, m_gen = self._decide("sd", "x", quoted=quoted)
                self.assertIn("没能取到", out)
                m_llm.assert_not_called()
                m_gen.assert_not_called()

    def test_quoted_translate_never_sees_history(self):
        # 引用 + 渠道词的转译调用不带最近历史：历史里有旧 tag 时 9B 照抄
        #（02:59 实录，连「krea2,」前缀都是从历史拼的）。引用正文是唯一
        # 描述来源，历史直接断掉。
        old_tags = "1girl, solo, red hair, drill hair, twin drills"
        out, m_llm, m_gen = self._decide(
            "sd",
            '{"skill": "image_gen_v1", "prompt": "1girl, hat"}',
            quoted="一个女孩在花园里",
            history=[{"role": "assistant",
                      "content": "[直达生图] krea2：%s" % old_tags}])
        self.assertEqual(out, "")
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertNotIn("red hair", sent)
        self.assertNotIn("krea2：", sent)

    def test_doubao_wrapped_english_goes_through_ai(self):
        # 豆包包装（客套话 + 英文段）整段引用 → 原样喂 AI，由它自己挑出提示词
        # （以前是代码正则抽英文段直通，属于「代码替 AI 做解析」）。
        quoted = ("好的，那么我给你的提示词是下面的，你可以直接去复制粘贴"
                  "进行使用：\n1girl, solo, long hair, blue eyes, white "
                  "dress, standing in a garden")
        out, m_llm, m_gen = self._decide(
            "三档",
            '{"skill": "hd_3_clear", "prompt": "1girl, solo, long hair"}',
            quoted=quoted)
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("1girl, solo, long hair, blue eyes, white dress", sent)
        m_gen.assert_called_once_with("1girl, solo, long hair",
                                      skill="hd_3_clear", _skip_confirm=True)

    def test_quoted_plus_extra_words_merges_into_translate(self):
        # 引用 + 渠道词 + 额外话（「三档 帮我加个帽子」）→ 引用正文和补充
        # 合并进转译，引用不再被丢掉。
        out, m_llm, m_gen = self._decide(
            "三档 帮我加个帽子",
            '{"skill": "hd_3_clear", "prompt": "1girl, hat"}',
            quoted="1girl in a garden")
        self.assertEqual(out, "")
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("1girl in a garden", sent)     # 引用正文进来了
        self.assertIn("帮我加个帽子", sent)           # 补充话进来了
        m_gen.assert_called_once_with("1girl, hat",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_quote_with_only_bot_name_still_generates(self):
        """引用一段提示词 + 只喊「大大怪」→ 引用正文就是描述，默认档直接出图。

        2026-11-19 群 1041079621 实录：引用提示词后只发「大大怪」，直达管道
        剥掉名字后当成空消息放走，agent 把历史里的 `[直达生图] krea2-jiguang：…`
        抄回来，看着像已下单，实际一张图都没出。空消息闸只该拦**没有引用**的轮。
        """
        quoted = ("1girl, solo, white dress, long dress, long sleeves, "
                  "high collar, holding cloth, indoors, spotlight")
        out, m_llm, m_gen = self._decide(
            "大大怪",
            '{"skill": "krea2-jiguang", "prompt": "1girl, solo, white dress"}',
            quoted=quoted)
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn(quoted, sent)
        m_gen.assert_called_once()
        self.assertEqual(m_gen.call_args[0][0], "1girl, solo, white dress")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "krea2-jiguang")
        self.assertTrue(m_gen.call_args.kwargs["_skip_confirm"])

    def test_bare_at_without_quote_is_still_not_taken_over(self):
        """没有引用的裸 @ / 只喊名字维持原样：不接管，交回 agent。"""
        out, m_llm, m_gen = self._decide("大大怪", "x", quoted="")
        self.assertIsNone(out)
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_quote_without_channel_word_now_goes_to_ai(self):
        # 2026-10-05 23:xx 用户拍板：删掉「引用 + 没渠道词 → 零 API 固定
        # 指路」那条硬编码兜底——现在引用正文和用户原话合并成一条描述喂
        # `_translate`，AI 自己决定是照着画还是答话。
        for text in ("生图", "这个词是什么意思", "能不能给我改"):
            with self.subTest(text=text):
                out, m_llm, m_gen = self._decide(
                    text, '{"skill": "hd_3_clear", "prompt": "x"}',
                    quoted="1girl, solo, red hair")
                self.assertEqual(out, "")
                self.assertEqual(m_llm.call_count, 1)
                sent = m_llm.call_args[0][0][0]["content"]
                self.assertIn("1girl, solo, red hair", sent)   # 引用正文进来了
                m_gen.assert_called_once()


class QuoteImageIntentTest(unittest.TestCase):
    """引用图的生成/图生图意图（2026-10-05 拍板 + 2026-10-07 全交 AI）。

    2026-10-07 用户拍板：发图 + 指令**默认走 AI**，代码不再认死话术
    （`_GENERIC_I2I_RE` / `_RUN_THIS_RE` / `_IMG_GEN_INTENT_RE` 全删）。所以
    「帮我生成这个 / 跑这张」这类**当成普通意见交给 AI**，由模型判渠道+垫图。
    """

    def _decide(self, text, llm_reply='{"skill": "hd_3_clear", "prompt": "x"}',
                seen="1girl, solo, blue hair", quoted="", at_me=False,
                lookup_row=None):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe", return_value=seen), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=["data:image/jpeg;base64,A"],
                                    at_me=at_me)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_gen

    def test_gen_intent_goes_through_ai(self):
        # 2026-10-07：这些「帮我生成这个」的原话不再由代码认死话术，整句交给
        # AI；没有账本 → 识图一次，模型出提示词入队。
        for text in ("帮我生成这个", "跑一下这张图片", "处理一下这张图"):
            with self.subTest(text=text):
                out, m_gen = self._decide(
                    text, seen='{"skill": "silver", "prompt": "1girl, solo, '
                               'blue hair"}')
                self.assertEqual(out, "")
                m_gen.assert_called_once_with("1girl, solo, blue hair",
                                              skill="silver",
                                              _skip_confirm=True)

    def test_the_model_decides_whether_to_pad(self):
        """垫不垫图 = 那一次调用里模型输出的 `source_image`（2026-10-06 拆闸）。

        以前是代码扫原话：命中「图生图」就**强行** `source_image=1`。现在原话
        照旧送给模型，它说垫才垫——它说「改提示词重画」就重画，一个字节都不垫。
        """
        out, m_gen = self._decide(
            "图生图 把头发换成银色",
            seen='{"skill": "qwen_image_v1", "prompt": "1girl, silver hair",'
                 ' "source_image": 1}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, silver hair",
                                      skill="qwen_image_v1",
                                      _skip_confirm=True, source_image="1")

    def test_no_source_image_from_the_model_means_no_pad(self):
        """同一条原话，模型没填 `source_image` → 就是文生图，代码不补。"""
        out, m_gen = self._decide(
            "图生图 把头发换成银色",
            seen='{"skill": "silver", "prompt": "1girl, silver hair"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, silver hair", skill="silver",
                                      _skip_confirm=True)

    def test_i2i_with_hd3_is_not_silently_downgraded(self):
        """「三档 图生图」不再被代码悄悄降回动漫档。

        旧的 `_redraw_capable` 会把渠道换成 `hd_3_clear`——出图风味全变，对方
        要的是 hd_3，拿到的却是 728×1024。现在渠道照模型/渠道词说的走，
        **能不能垫图由 generate_image 报错说话**（那里只剩能力判断）。
        """
        out, m_gen = self._decide(
            "三档 图生图 把头发修一下",
            seen='{"skill": "hd_3_clear", "prompt": "1girl, fixed",'
                 ' "source_image": 1}')
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_clear")
        self.assertEqual(m_gen.call_args.kwargs["source_image"], "1")

    def test_qwen_i2i_locks_the_channel_but_the_model_pads(self):
        """点名 qwen 图生图：渠道词由代码认出并锁定，垫图与否仍听模型。

        2026-10-06 拆的是「扫原话认机制词 → 零调用直接入队垫图」那条路由；
        现在这一轮照样进改图管道（一次带图调用），模型 JSON 里给
        `source_image: 1` 才真的垫。
        """
        out, m_gen = self._decide(
            "qwen 图生图 把外套换成红色",
            seen='{"prompt": "change her coat to red, keep everything else'
                 ' exactly the same", "source_image": 1}', at_me=True)
        self.assertEqual(out, "")
        m_gen.assert_called_once_with(
            "change her coat to red, keep everything else exactly the same",
            skill="qwen_image_v1", _skip_confirm=True, source_image="1")

    def test_channel_with_image_still_generates_from_reverse(self):
        # 原有行为不回归：引用图 +「三档」→ 反推后直接生成（不垫图）。
        out, m_gen = self._decide("三档", at_me=True)
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, solo, blue hair",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_run_this_phrase_with_channel_goes_to_ai(self):
        # 2026-10-07：「跑这张 / 跑这个」这类空话不再由代码认死（`_RUN_THIS_RE`
        # 已删），整句交给 AI 判。没有账本 → 识图一次。
        for t in ("cunny跑这张", "cunny 跑这个", "cunny 跑一下"):
            with self.subTest(t=t):
                out, m_gen = self._decide(
                    t, seen='{"skill": "cunny", "prompt": "1girl, solo, '
                            'blue hair"}')
                self.assertEqual(out, "")
                m_gen.assert_called_once_with("1girl, solo, blue hair",
                                              skill="cunny", _skip_confirm=True)

    def test_bare_at_with_image_is_not_taken_over(self):
        # 2026-12-04 口径：纯图 / 只 @ 一个字都不回，接管权交回上层
        # （拦截在 qq_bot._should_reply，这里只保证管道不擅自反推）。
        out, m_gen = self._decide("", at_me=True)
        self.assertIsNone(out)
        m_gen.assert_not_called()


class AgainTest(unittest.TestCase):
    """「再来一张」：2026-10-17 起**代码不再零调用直出**，交回 AI 判。

    原先有个 `_AGAIN_RE` 关键词早退：命中 + 内存 `_LAST_JOB` 有值就把上次的
    提示词原样再跑一遍。用户拍板删掉（原话「让 AI 自己去判断如何做」）——它
    替用户决定「这是重跑、不是改」，而且判据依赖进程内字典，bot 一重启就空。
    现在 AI 要的**事实**来自最近对话里的 `[直达生图] <渠道>：<提示词>` 记账行。
    """

    def test_again_goes_through_the_ai_with_the_last_receipt_in_context(self):
        history = [{"role": "assistant",
                    "content": "[直达生图] hd_3_clear：miku, old"}]
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "hd_3_clear", '
                                            '"prompt": "miku, old"}') as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            self.addCleanup(direct_gen._LAST_JOB.pop, "group_1", None)
            direct_gen._remember_job("group_1", "hd_3_clear", "miku, old")
            out = direct_gen.decide("再来一张", history, False, at_me=True)
        self.assertEqual(out, "")
        m_llm.assert_called_once()      # 走 AI（+1~2 秒，用户接受这个代价）
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("[直达生图] hd_3_clear：miku, old", sent)
        m_gen.assert_called_once_with("miku, old", skill="hd_3_clear",
                                      _skip_confirm=True)


class NamedChannelReplyRetryTest(unittest.TestCase):
    """点名渠道 + 给了正文，模型却只回了话 → 重问一次要它出图（2026-10-17）。

    现场：私聊「moss渠道 + 一大段 JSON 提示词」→ 模型回「收到，按你给的分镜
    描述直接出图…」，图一张没出。同一句话在群里 21:05 / 21:11 都正常，说明
    渠道识别没问题，是模型这一轮的意图判断摇摆了。用户原话：「都说了 moss
    渠道和提示词了，直接生图即可了呀」。

    修法守住一条线：**只重问一次**。真在问问题的那种（「moss 能画中文吗」）
    重问后还是会回话，不许被硬掰成出图。
    """

    def _decide(self, replies):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               side_effect=replies) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="p1"), \
             mock.patch.object(direct_gen, "_prefetch_search",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            self.addCleanup(direct_gen._LAST_JOB.pop, "p1", None)
            out = direct_gen.decide('moss渠道 {"summary": {}}', [], False,
                                    at_me=True)
        return out, m_llm, m_gen

    def test_a_chat_reply_is_retried_into_an_image(self):
        out, m_llm, m_gen = self._decide([
            '{"reply": "收到，按你给的分镜描述直接出图。"}',
            '{"tool": "generate_image", "prompt": "1girl, writing a poem", '
            '"skill": "moss"}'])
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 2)
        # 模型填的是老喊法 `moss`，`_fixed_chan` 会归一成那唯一一条 25 步渠道
        # （2026-10-28 晚起 8 步 / 50 步档全下架，喊 moss 只可能是它）。
        self.assertEqual(m_gen.call_args.kwargs["skill"], "moss-qunyou")
        # 重问那一次必须把「点名渠道 = 下单」说明白，否则问了也白问
        self.assertIn("点名了渠道", m_llm.call_args[0][0][0]["content"])

    def test_a_real_question_still_gets_an_answer(self):
        says = '{"reply": "moss 是本地那个 5B 模型，画面出字最准。"}'
        out, m_llm, m_gen = self._decide([says, says])
        self.assertIn("5B", out)
        self.assertEqual(m_llm.call_count, 2)   # 只多问一次，不反复纠缠
        m_gen.assert_not_called()


class ReviseWildPhrasesTest(unittest.TestCase):
    """带图轮里「用户不按格式说」的三条缺口（2026-10-17 补）。

    当天日志：5 次「改图请求没解析出来」全是**带图但没说要改哪里**（「anima
    跑一版，<需求>」「qwen，图生图」「图生图 不用做其它改变」），另有裸「修复」
    不认、重启后「重跑一版」查不到记录。修法只有一处：**把模板缺的路补上**，
    判断权仍在模型手里——代码不加词表、不替它兜底。
    """

    @staticmethod
    def _flat(t):
        return t.replace("**", "")

    def test_no_instruction_branch_exists(self):
        t = self._flat(direct_gen._REVISE_TEMPLATE)
        self.assertIn("带图但什么都没说要改哪", t)
        self.assertIn("不许留空、不许反问", t)

    def test_bare_repair_maps_to_qwen_restore(self):
        t = self._flat(direct_gen._REVISE_TEMPLATE)
        self.assertIn("qwen-restore", t)
        # 带 qwen 的走代码专路，裸「修复」得模型自己填
        self.assertIn("只打「修复」两个字时得你自己填", t)

    def test_again_reads_the_facts_not_a_keyword(self):
        t = self._flat(direct_gen._REVISE_TEMPLATE)
        self.assertIn("再来一张", t)
        self.assertIn("不反问、不留空", t)
        # 关键词早退删干净了，别再加回来（用户拍板「让 AI 自己去判断」）
        self.assertFalse(hasattr(direct_gen, "_AGAIN_RE"))


class RevisionPipelineTest(unittest.TestCase):
    """改图管道：引用图 + 意见 → 一次调用（2026-10-07 起分两条）。

    引用带图改图**自家图走纯文本**（账本优先、不预先识图——2026-10-07 用户
    拍板：「没必要每一次引用我的生成结果就一直在识图」）；**别人的图走真识图**
    （没有账本可依）。逃逸口（「不是修改请求 → 输出 reverse」）常开。
    """

    def _decide(self, text, seen='{"skill": "hd_3_clear", '
                                '"prompt": "1girl, fixed"}',
                quoted="", at_me=False, last_job=None, lookup_row=None,
                describe_side_effect=None, llm_reply=None):
        with mock.patch.object(direct_gen, "llm") as m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe",
                        side_effect=describe_side_effect,
                        return_value=seen) as m_describe, \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch("app.integrations.llm.call_llm",
                        side_effect=describe_side_effect,
                        return_value=llm_reply or seen) as m_text, \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            if llm_reply is not None:
                m_llm_mod.call_llm.return_value = llm_reply
            if last_job:
                direct_gen._remember_job("group_1", last_job["skill"],
                                         last_job["prompt"])
            out = direct_gen.decide(text, [{"role": "user",
                                            "content": "画个女孩"}],
                                    False, data_urls=["data:image/jpeg;base64,A"],
                                    at_me=at_me)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_describe, m_llm_mod.call_llm, m_gen, m_text

    def test_revision_single_call_sees_image_and_opinion(self):
        # 别人的图 +「手改成插兜」→ 真识图一次，修正后重画（不垫图）。
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "手改成插兜",
            '{"skill": "hd_3_clear", "prompt": "1girl, hands in pockets"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, hands in pockets",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)
        m_describe.assert_called_once()          # 别人的图：一次带图调用
        self.assertNotIn("provider",
                         m_describe.call_args.kwargs)  # 跟识图配置走
        sent = m_describe.call_args.kwargs["prompt"]
        self.assertIn("手改成插兜", sent)        # 用户意见进来了
        self.assertIn("忽略此项", sent)          # 没有账本就不给原提示词
        m_llm.assert_not_called()                # 转译链路完全不参与

    def test_edit_opinion_without_verbs_regenerates_t2i(self):
        # 「手怎么多了一根」没有改图动词 → 不垫图，反推修正后重画一张
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "手怎么多了一根",
            '{"skill": "hd_3_clear", "prompt": "1girl, five fingers"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, five fingers",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)
        self.assertNotIn("source_image", m_gen.call_args.kwargs)
        sent = m_describe.call_args.kwargs["prompt"]
        self.assertIn("手怎么多了一根", sent)     # 用户意见进来了
        self.assertIn("忽略此项", sent)          # 没有账本就不给原提示词
        m_llm.assert_not_called()                # 转译链路完全不参与
        m_describe.assert_called_once()          # 只有一次带图调用
        self.assertNotIn("provider",
                         m_describe.call_args.kwargs)  # 跟识图配置走

    def test_quoted_image_without_i2i_lands_on_the_default_channel(self):
        """引用图 + 没说图生图 = 「反推提示词再跑一张」→ 落**默认渠道 silver**。

        默认在 2026-10-17 又翻回了银（用户：「现在这个 anima多图效果太差了」），
        所以带图轮和纯文本轮的兜底重新合流：都不垫图、都出单张。
        2026-10-16 那天这里曾走过 anima多图 批量。
        """
        with mock.patch.object(gc, "_generate_comic") as m_comic:
            out, _, _, m_gen, _ = self._decide(
                "大大怪，跑这个", '{"prompt": "chibi, sticker style, 1girl"}')
        self.assertEqual(out, "")
        m_comic.assert_not_called()              # 不走批量
        m_gen.assert_called_once()
        self.assertEqual(m_gen.call_args.kwargs["skill"],
                         direct_gen._FALLBACK_SKILL)
        self.assertNotIn("source_image", m_gen.call_args.kwargs)   # 不垫图

    def test_i2i_falls_back_to_qwen(self):
        """明说图生图 + 判不出渠道 → 落 `qwen_image_v1`（2026-10-17 用户拍板）。

        用户 10-06 的口径：「Anima 的图生图没有 Qwen 好用，图生图只需要一个
        Qwen 的途径」。2026-10-16 把默认渠道换成 silver 时顺手把这条 i2i 兜底
        也带成了 silver，现在改回来：**只有垫图落 qwen**，改词重画（不垫图）
        仍落 `_FALLBACK_SKILL`，见上一个用例。
        """
        with mock.patch.object(gc, "_generate_comic") as m_comic:
            out, _, _, m_gen, _ = self._decide(
                "图生图，手改成插兜",
                '{"prompt": "1girl, hands in pockets", "source_image": 1}')
        self.assertEqual(out, "")
        m_comic.assert_not_called()
        self.assertEqual(m_gen.call_args.kwargs["skill"],
                         direct_gen._I2I_FALLBACK_SKILL)
        self.assertEqual(m_gen.call_args.kwargs["source_image"], "1")

    def test_restore_allows_an_empty_prompt(self):
        """qwen-restore 的 prompt 天生可空（修复指令内置在工作流里）。

        2026-10-17 之前的坑：模板写着「没提就空着」，模型照做交了空串，代码
        那句 `if not prompt: return "改图请求没解析出来"` 把它当格式错 → 用户
        「引用图 + 修复」永远走不通（当天 3 次）。判据 = 模型自己填的渠道能不能
        空 prompt，不是代码拿词表猜。
        """
        out, _, _, m_gen, _ = self._decide(
            "修复", '{"skill": "qwen-restore", "source_image": 1, "prompt": ""}')
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "qwen-restore")
        self.assertEqual(m_gen.call_args.kwargs["source_image"], "1")
        self.assertEqual(m_gen.call_args[0][0], "")

    def test_empty_prompt_still_fails_without_a_repair_channel(self):
        # 没有 qwen-restore 兜着时，空 prompt 仍旧是真失败——别把这条放行放宽。
        out, _, _, m_gen, _ = self._decide("手改成插兜", '{"prompt": ""}')
        self.assertIn("没解析出来", out)
        m_gen.assert_not_called()

    def test_own_image_uses_ledger_without_vision(self):
        # 2026-10-07 用户拍板：引用**自家 HT 图**改图**不预先识图**——账本里
        # 就是当时真跑的提示词，画面同源；改「发色」这类直接在那段文字上改。
        # 走纯文本调用（`call_llm`），`describe` 一次都不调（省钱）。
        out, m_describe, m_llm, m_gen, m_text = self._decide(
            "手改成插兜",
            seen='{"skill": "hd_3_curvy", "prompt": "miku, hands in pockets"}',
            quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertEqual(out, "")
        m_describe.assert_not_called()           # 自家图不预先识图
        m_text.assert_called_once()              # 纯文本改提示词
        m_llm.assert_not_called()                # 不走 _translate 转译链路
        # 2026-11-29 起改图走多模态 call_llm，content 是分段 list。
        msg = m_text.call_args[0][0][0]
        content = msg["content"]
        sent = content if isinstance(content, str) else "".join(
            p.get("text", "") for p in content)
        self.assertIn("logged, miku", sent)      # 账本提示词当旁证进场
        self.assertIn("手改成插兜", sent)        # 用户意见进来了
        self.assertEqual(m_gen.call_args[0][0], "miku, hands in pockets")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_curvy")

    def test_own_image_praise_on_at_round_returns_reverse(self):
        # 自家图 + 夸奖（没点名机制词）+ @ 轮 → 纯文本调用后模型判「不是修改
        # 请求」→ 把 reverse 反推给他
        out, m_describe, m_llm, m_gen, m_text = self._decide(
            "画得真好", at_me=True,
            seen='{"reverse": "miku, blue hair, smiling"}',
            quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("blue hair", out)
        m_describe.assert_not_called()           # 自家图不预先识图
        m_text.assert_called_once()
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_own_image_praise_on_keyword_round_still_replies(self):
        # 自家图 + 夸奖 + 关键词轮 → **照旧把反推发回去**（2026-10-07 改）。
        # 旧行为是「关键词轮闭嘴吞轮」，但群 1103174141 12:02:58 实录证明
        # 那会把一段已生成好的反推整段丢掉（用户报的"后台有日志群里没回复"）。
        out, _, _, m_gen, _ = self._decide(
            "画得真好",
            seen='{"reverse": "miku, blue hair"}',
            quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("miku, blue hair", out)
        m_gen.assert_not_called()

    def test_vision_ask_overrides_ledger(self):
        # 别人的图（账本没中）→ 照旧真识图一次
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "识图 帮我改一下手")
        self.assertEqual(out, "")
        m_describe.assert_called_once()
        m_llm.assert_not_called()                # 不走文本修正
        m_gen.assert_called_once()

    def test_escape_hatch_is_always_open(self):
        """「不是修改请求 → 输出 reverse」这条逃逸口**常开**（2026-10-06）。

        以前代码扫原话：明说「图生图」就把这句从模板里抹掉，等于拿关键词替
        模型判过一次。那套条件拼接（`_ESCAPE_ALLOWED` / `_ESCAPE_FORBIDDEN`）
        已删，两种轮次拿到的模板都带 reverse 说明。
        """
        for text in ("图生图 把头发换成银色", "画得真好"):
            with self.subTest(text=text):
                _, m_describe, _, _, _ = self._decide(
                    text, seen='{"skill": "silver", "prompt": "x"}')
                sent = m_describe.call_args.kwargs["prompt"]
                self.assertIn("reverse 字段", sent)
        for gone in ("_ESCAPE_ALLOWED", "_ESCAPE_FORBIDDEN"):
            self.assertFalse(hasattr(direct_gen, gone), gone + " 又回来了")

    def test_vague_opinion_keeps_escape_hatch(self):
        # 没点名机制词（真闲聊）→ 逃逸口照旧保留，模板里给 reverse 说明
        _, m_describe, _, _, _ = self._decide(
            "画得真好",
            seen='{"reverse": "1girl, solo, blue hair"}')
        sent = m_describe.call_args.kwargs["prompt"]
        self.assertIn("reverse 字段", sent)

    def test_model_reverse_answer_is_believed_even_for_an_i2i_sentence(self):
        """模型判「这轮不是修改请求」就照它：**@ 轮和关键词轮都回反推**。

        2026-10-05 那条「明说图生图就不许回反推文本」是代码否决模型最典型的
        一处——原话命中机制词，就把模型输出的 reverse 硬说成「没解析出来」。
        10-06 拆闸之后它不再有豁免权：判据只写在模板里，结论听模型的。
        10-07 再改：关键词轮不再静默吞掉——能走到这里说明用户确实给了图、
        模型确实读了图，没有理由不发（群实录的反推丢失就是这么来的）。
        """
        out, m_describe, _, m_gen, _ = self._decide(
            "图生图 改动部分异常肢体",
            seen='{"reverse": "这张图的英文tag反推"}', at_me=True)
        m_describe.assert_called_once()
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("这张图的英文tag反推", out)
        m_gen.assert_not_called()

        # 同一条回复在关键词轮里照样发（不刷屏 ≠ 丢回复），也不入队
        out, _, _, m_gen, _ = self._decide(
            "图生图 改动部分异常肢体",
            seen='{"reverse": "这张图的英文tag反推"}', at_me=False)
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("这张图的英文tag反推", out)
        m_gen.assert_not_called()
        m_gen.assert_not_called()

    def test_own_image_bare_at_is_not_taken_over(self):
        # 2026-12-04 口径：只 @ 加个自家图，也算纯图轮，一个字都不回
        out, m_describe, m_llm, m_gen, m_text = self._decide(
            "", quoted="编号 HT-20261005-010329-595", at_me=True,
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertIsNone(out)
        m_describe.assert_not_called()
        m_text.assert_not_called()
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_own_image_with_channel_word_goes_through_the_model(self):
        # 引用自家图 +「三档」= 用户点名渠道 → 点名优先（2026-12-06 起不再有
        # 零 LLM 直出：重跑还是改词交模型判）。没点名时的硬沿用在下面
        # `test_own_image_quote_keeps_the_quoted_channel`。
        out, m_describe, m_llm, m_gen, m_text = self._decide(
            "三档",
            seen='{"skill": "hd_3_clear", "prompt": "logged, miku, changed"}',
            quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertEqual(out, "")
        self.assertEqual(m_text.call_count, 1)       # 过模型
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_clear")

    def test_own_image_quote_keeps_the_quoted_channel(self):
        """引用自家图 + 没点名渠道：模型填 qwen 也不采信，沿用被引用那张。

        2026-12-06 用户拍板：「引用大大怪的生图回执，回执是什么渠道就什么渠道，
        不要随便给他切渠道，除非用户指定要用什么样的渠道」——qwen 除了用户点名
        之外缺点很明显。怀远 1486431795 22:23 / 22:31 两单就是被模型切到 qwen 的。
        """
        out, _d, _m, m_gen, _ = self._decide(
            "阿黑颜，粉心瞳孔，双手比耶，地上加一滩水渍",
            '{"skill": "qwen_image_v1", "prompt": "1girl, ahegao, peace sign"}',
            quoted="编号 HT-20261206-221946-631",
            lookup_row={"prompt": "1girl, old", "skill": "krea2-jiguang"})
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "krea2-jiguang")

    def test_own_image_quote_honours_a_named_channel(self):
        # 同上但用户点名了 → 点名赢，不硬沿用。
        out, _d, _m, m_gen, _ = self._decide(
            "换 qwen 再跑，表情再夸张一点",
            '{"skill": "qwen_image_v1", "prompt": "1girl, ahegao"}',
            quoted="编号 HT-20261206-221946-631",
            lookup_row={"prompt": "1girl, old", "skill": "krea2-jiguang"})
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "qwen_image_v1")

    def test_own_image_tier_change_goes_through_the_model(self):
        # 换档复刻原来走零 LLM 直出（账本提示词 + 账本种子一起入队）。
        # 2026-12-06 删掉直出闸后，「引用回执重跑还是改词」由模型自己判；
        # 账本 seed 不再由代码硬塞（模型给不出 seed），点名渠道照旧生效。
        out, m_describe, m_llm, m_gen, m_text = self._decide(
            "三档", quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_clear",
                        "seed": "414004422"})
        self.assertEqual(out, "")
        self.assertGreaterEqual(m_text.call_count, 1)
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_clear")
        self.assertNotIn("seed", m_gen.call_args.kwargs)

    def test_own_image_named_nai_channel_keeps_no_seed(self):
        # NAI 不认 seed（传了直接报错）：走模型后同样不带种子。
        out, _d, _m, m_gen, _m_text = self._decide(
            "nai", quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_clear",
                        "seed": "414004422"})
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "nai")
        self.assertNotIn("seed", m_gen.call_args.kwargs)

    def test_own_image_without_seed_stays_random(self):
        # 老账本记录没有 seed（空串）→ 照旧随机，不传 seed 参数。
        out, _d, _m, m_gen, _m_text = self._decide(
            "三档", quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_clear",
                        "seed": ""})
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "hd_3_clear")
        self.assertNotIn("seed", m_gen.call_args.kwargs)

    def test_model_filled_seed_is_passed_to_generation(self):
        # 引用自家图 + 模型在 JSON 里填了 seed → 原样传给生成，模板里看得到原种子。
        out, _d, _m, m_gen, m_text = self._decide(
            "同种子跑",
            '{"skill": "hd_3_clear", "prompt": "logged, miku", "seed": 414004422}',
            quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_clear",
                        "seed": "414004422"})
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["seed"], 414004422)
        msg = m_text.call_args[0][0][0]
        content = msg["content"]
        sent = content if isinstance(content, str) else "".join(
            p.get("text", "") for p in content)
        self.assertIn("414004422", sent)
        self.assertIn("原种子", sent)

    def test_foreign_image_ignores_last_job(self):
        # 引用别人的图 / 自己发的图：上一轮任务的原提示词**绝不冒充这张图的
        # 提示词**，也不再当旁证（2026-12-06 用户拍板：「只要有图就不给上一单」）。
        # 来路：怀远 1486431795 引用自己发的图 + 说需求，模型抓了
        # 「本会话最近一次生图」那段当原词，只在上面追加几个词组，
        # 连跑四张上一单的翻版（账本 00317 → 00318 可查）。
        out, _d, _m, m_gen, m_text = self._decide(
            "手改成插兜",
            '{"skill": "hd_3_clear", "prompt": "1girl, fixed"}',
            last_job={"skill": "hd_3_clear", "prompt": "1girl, old"})
        self.assertEqual(out, "")
        # 改图管道 2026-11-29 起走 `call_llm` 多模态（不走 `vision.describe`），
        # 所以这里从 call_llm 的入参里取模板。
        msgs = m_text.call_args[0][0]
        sent = "".join(p.get("text", "") for p in msgs[0]["content"]
                       if isinstance(p, dict))
        # 「原提示词」那一格必须还是空的，没被 `_LAST_JOB` 顶上
        self.assertIn("原提示词（渠道 （无））：\n（无）", sent)
        # 上一单的词一个都不许出现——连旁证都不给
        self.assertNotIn("本会话最近一次生图", sent)
        self.assertNotIn("1girl, old", sent)
        # 并且明确要求照画面重写
        self.assertIn("不许把本会话最近任何一单的词当成这张的", sent)
        m_gen.assert_called_once()

    def test_bare_at_with_image_is_not_taken_over(self):
        # 2026-12-04 口径：引用图 + 只 @（没别的说）也是纯图轮 → 不接管
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "", seen="1girl, solo, blue hair", at_me=True)
        self.assertIsNone(out)
        m_describe.assert_not_called()
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_channel_with_image_generates_from_reverse_zero_llm(self):
        # 引用图 + 只打档位（「三档」）→ 反推后直接生成，零 LLM
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "三档", seen="1girl, solo, blue hair", at_me=True)
        self.assertEqual(out, "")
        m_llm.assert_not_called()
        m_gen.assert_called_once_with("1girl, solo, blue hair",
                                      skill="hd_3_clear", _skip_confirm=True)

    def test_channel_plus_filler_goes_to_ai(self):
        # 2026-10-07：「快档 基于图片帮我生成」这种带渠道词+空话的轮，不再由
        # 代码认死话术（`_GENERIC_I2I_RE` 已删），整句交给 AI 判。
        out, m_describe, m_llm, m_gen, _ = self._decide(
            "快档 基于图片帮我生成",
            seen='{"skill": "hd_3_clear", "prompt": "1girl, solo, blue hair"}',
            at_me=True)
        self.assertEqual(out, "")
        m_describe.assert_called_once()          # 别人的图 → 识图一次
        sent = m_describe.call_args.kwargs["prompt"]
        self.assertIn("基于图片帮我生成", sent)  # 原话交给 AI
        m_gen.assert_called_once_with("1girl, solo, blue hair",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_praise_on_at_round_returns_reverse_text(self):
        # @ 轮意见不是修改请求 → 一次调用里直接给出反推（不刷菜单、不二调）
        out, m_describe, _, m_gen, _ = self._decide(
            "画得真好", seen='{"reverse": "1girl, solo, blue hair"}',
            at_me=True)
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("blue hair", out)
        m_describe.assert_called_once()
        m_gen.assert_not_called()

    def test_reverse_is_returned_on_keyword_round(self):
        # 关键词轮引用图 + 夸奖（reverse）→ **照样回反推**（2026-10-07 改）。
        # 旧行为是吞成 ""，但那会把已生成的整段反推丢掉（群实录）。关键词轮
        # 也是"用户在叫我"，丢回复不是止刷屏。
        out, _, _, m_gen, _ = self._decide(
            "比大大怪快五秒左右",
            seen='{"reverse": "1girl, solo, blue hair"}')
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("blue hair", out)
        m_gen.assert_not_called()

    def test_revision_unparseable_falls_back_to_terse_tags(self):
        # 模型没吐 JSON 但回的就是一段 tag（≥4 字符纯 ASCII）→ 当成反推发，
        # 不再报「没解析出来」。2026-10-07 群 1103174141 12:02:01 实录：
        # 识图模型回了散文，旧代码直接回错误话术，用户什么都没有。
        out, _, _, m_gen, _ = self._decide("手改成插兜", seen="1girl, blue hair")
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("blue hair", out)
        m_gen.assert_not_called()

    def test_revision_unparseable_non_english_still_errors(self):
        # 又没 JSON、又不像英文 tag（中文散文）→ 仍按"没解析出来"处理，
        # 不许把一段中文散文当提示词发回去。
        out, _, _, m_gen, _ = self._decide(
            "手改成插兜", seen="不是 JSON",
            describe_side_effect=[("不是 JSON"), RuntimeError("429")])
        self.assertIn("没解析出来", out)
        m_gen.assert_not_called()

    def test_revision_call_failure_returns_error(self):
        out, m_describe, _, m_gen, _ = self._decide(
            "手改成插兜", describe_side_effect=RuntimeError("429"))
        self.assertIn("没发出去", out)
        m_describe.assert_called_once()
        m_gen.assert_not_called()


class EnglishDirectTest(unittest.TestCase):
    """英文提示词也过一次 AI（2026-10-05 用户拍板：绝不能绕过 ai）。

    以前「档位 + 英文提示词」和「私聊裸英文」都是零转译直通，副作用是代码
    全文乱搜画风词——`1girl, soft lighting` 被判成 hd_3_soft，soft 还被从
    正文里删掉。现在一律走 `_translate`。
    """

    def _decide(self, text, llm_reply, at_me=True):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False, at_me=at_me)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_llm, m_gen

    def test_tier_plus_english_goes_through_ai(self):
        text = "快档 gloss 1girl, solo, blue hair, classroom"
        out, m_llm, m_gen = self._decide(
            text, '{"skill": "hd_3_gloss", "prompt": '
                  '"1girl, solo, blue hair, classroom"}')
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("本轮开头点名了渠道：hd_3_gloss", sent)
        self.assertIn("1girl, solo, blue hair, classroom", sent)
        m_gen.assert_called_once_with("1girl, solo, blue hair, classroom",
                                      skill="hd_3_gloss",
                                      _skip_confirm=True)

    def test_chinese_desc_still_translated(self):
        # 中文描述照旧走扩写
        out, m_llm, m_gen = self._decide(
            "快档 一只柴犬在草地上",
            '{"skill": "hd_3_clear", "prompt": "shiba"}')
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_called_once_with("shiba", skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_bare_english_private_goes_through_ai(self):
        # 私聊裸发英文提示词（没打渠道词）→ 不再零调用直通，交 AI 判渠道 +
        # 写提示词。
        out, m_llm, m_gen = self._decide(
            "1girl, solo, silver hair, moonlight",
            '{"skill": "hd_3_clear", "prompt": '
            '"1girl, solo, silver hair, moonlight"}')
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_called_once_with("1girl, solo, silver hair, moonlight",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_bare_english_keyword_round_now_goes_to_ai(self):
        # 2026-10-05 23:xx：关键词轮不再零调用短路——过一次 AI，AI 判「在
        # 闲聊」就回话（不回菜单）。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "", "prompt": "", '
                                            '"reply": "哈哈"}') as m_llm, \
             mock.patch.object(gi, "_generate_image") as m_gen:
            out = direct_gen.decide("just chatting about anime stuff",
                                    [], False, at_me=False)
        self.assertEqual(out, "哈哈")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_not_called()


class MasterPromptTest(unittest.TestCase):
    """唯一模板 `_MASTER_TEMPLATE`：人设 + 工具列表 + 历史 + 用户原话。

    2026-10-05 晚用户拍板重做，原话：「提示词的构成就是：人设是什么？你是一个
    绘图 AI；第二段就是这是你的工具列表，500~600 字，简单写清楚它有什么工具；
    第三段是用户的历史对话；最后一个就是最近的用户需求，就这么简单。」「我
    一直想通过硬编码指令的方式去调用生图工具，但我错了——AI 本身就能胜任整个
    工作。」

    所以这里钉的是**那一条模板里必须有哪几样东西**：
    - 三个工具（generate_image / recall_image / generate_comic）+ 一行 JSON 输出格式
    - 「不用动手就回 {"reply": ...}」——AI 得能聊天，不是只会画图
    - 渠道清单（渠道名是我们自己起的，模型猜不出来的本地事实，必须给）
    - 中文翻英文 / 画师串原样保留 / 新请求不许抄上一轮
    以及**钉死它别再长回去**：模板本身不许超过 2100 字。
    （2026-10-07 从 1600 提到 1700：新增 `silver-hd` 渠道必须在渠道清单里
    占一行——这是模型猜不出来的本地事实，属于合法增长，不是「给渠道写专属规则」。）
    （2026-10-07 再提到 1800：新增【别反问】段——用户明确下单时不许反问确认，
    这是行为规则、不是给某个渠道写专属规则，同样是合法增长。）
    （2026-10-08 提到 2100：新增第三个工具 `generate_comic`。**这不是「给
    渠道写专属规则」**——QQ 的 @ 轮不跑主 Agent 循环，这条 JSON 契约是连续
    漫画唯一能进来的路（见 `ComicRoutingTest`），属于工具列表的合法增长。）
    """

    def _rendered(self, text="t", chan_hint="", recent="", search="",
                  last_job="（无）", role_block=""):
        return direct_gen._MASTER_TEMPLATE.format(
            recent=recent, text=text, chan_hint=chan_hint, search=search,
            last_job=last_job, role_block=role_block)

    def test_template_has_the_four_sections(self):
        """2026-10-23 起模板改成 markdown 三节（原【工具】【渠道 skill】
        【图生图】【提示词怎么写】四个方括号标题已并进三节）。

        2026-12-14：第二节标题由「怎么设计提示词」改为「怎么写提示词」，
        正文换成骨架句 + 属性锚四段（示例全删）。"""
        t = self._rendered()
        for part in ("生图 AI", "## 一、怎么用工具", "## 二、怎么写提示词",
                     "## 三、渠道对照表", "【上一张】", "【最近对话】", "【用户】"):
            with self.subTest(part=part):
                self.assertIn(part, t)

    def test_tool_list_has_exactly_the_three_tools(self):
        t = self._rendered()
        self.assertIn("generate_image", t)
        self.assertIn("recall_image", t)
        self.assertIn("generate_comic", t)
        # 模板本身要短：一句话一个工具，不给每个渠道写专属规则。
        # 2026-10-09：2100 → 7000（**用户拍板**：「提示词长度我最多允许你 7000 字」）。
        # 同批把【图生图】段从「默认不做、只认点名」翻成「引用图就填」。
        # 2026-11-18：用户拍板把 Qwen/Krea2 渠道规则常驻公共块，8.1k → 9.4k；
        # 前缀每轮全命中，增量几乎免费，所以上限放到 10500。
        # 2026-12-04：再抬到 12000（用户明确「允许最大 12000 字」），补 Qwen 能力表。
        self.assertLess(len(t), 12000, "模板超长了，工具列表应该一句话一个")

    def test_comic_tool_is_offered_to_the_ai(self):
        """第三个工具 `generate_comic` 必须在模板里——QQ 的 @ 轮**不跑主
        Agent 循环**，这条 JSON 契约是连续漫画唯一能进来的路（见
        `ComicRoutingTest`）。brief 是中文剧情，模板要写清它。
        """
        t = self._rendered()
        self.assertIn("generate_comic", t)
        self.assertIn("连续漫画", t)
        self.assertIn("brief", t)
        self.assertIn("panels", t)

    def test_comic_tool_is_private_only(self):
        """群聊只出单图（2026-10-30 用户拍板）。

        病根：模板正文原先无条件写着「要好几张只有这一条路」，而
        `generate_comic` 自己开头有一道「群聊禁 silver 漫画」的硬闸（2026-10-20
        用户要求，防刷屏）。于是群里读到「画 5 张」时模型先答应、再撞闸、再改口
        道歉——群友看到的就是「被拦下了」。模板必须写明这条路只在私聊成立，
        并且给出群里的替代做法（直接用 generate_image 出一张）。
        """
        t = self._rendered()
        self.assertIn("仅私聊", t)
        self.assertIn("群聊里没有这条路", t)
        self.assertIn("群里一次只出一张", t)

    def test_template_no_longer_teaches_the_dash_batch(self):
        """2026-10-09 用户拍板：sd 保留，但**提示词不再告诉 AI「--- 可以批量」**。

        病根是渠道清单里那一行「sd = image_gen_v1，一次出多张（prompt 里用
        --- 分段）」——模型据此把「生成 10 张 XX」写成 `---` 分段交给 sd。
        而 sd 的骨架是 720×1280 / 30 步 + 高清 20 步 @1440×2560（每张 50 步），
        10 张在 180 秒里**结构性跑不完**：10-09 当天 sd 出现 9 次、
        **0 成功 / 3 次超时**（14:14 / 14:21 / 14:29，原话都是「生成10张…」）。

        用户的判断：「提示词不告诉 AI 就不会 --- 跑这个了」。
        """
        t = self._rendered()
        # 2026-10-23：模板改用 markdown 表格，「|---|---|---|」里必然含 `---`，
        # 所以判据从「出现 ---」收窄成「单独成行的 ---」——那才是会被读成
        # 批量分段的那种写法，表格分隔行不会。
        self.assertIsNone(re.search(r"^\s*---\s*$", t, re.M),
                          "模板里不许有单独成行的 ---（会诱导模型走 sd 批量）")
        self.assertNotIn("一次出多张", t)
        self.assertNotIn("一次多张", t)

    def test_multi_image_requests_are_routed_to_comic(self):
        """「要 N 张」必须有明确出口，否则模型只能继续用 sd 那套。

        出口只有 `generate_comic`——它走 `_comic_batch`（silver 的模型栈，
        816×1024 / 10 步、一次提交出全部 N 张）。10-08 实测：4 格 61 秒、
        10 格 120~190 秒，是唯一跑得完的多张路径。
        只说「漫画 / 连环画」不够——用户原话是「生成 10 张申鹤的图片」。
        """
        t = self._rendered()
        seg = t[t.index("generate_comic"):]
        seg = seg[:seg.index("不需要动手")] if "不需要动手" in seg else seg
        self.assertRegex(seg, r"[NnＮ]\s*张",
                         "generate_comic 的契约行里要写清「要 N 张也用它」")

    def test_custom_channels_are_listed_for_the_ai(self):
        """自定义渠道（silver / silver-hd / jank）是本地事实，模型猜不出来，
        必须写进渠道清单，否则 AI 拿到 skill=silver-hd 也不知道那是什么。
        """
        t = self._rendered()
        for ch in ("silver", "silver-hd", "jank"):
            with self.subTest(ch=ch):
                self.assertIn(ch, t)
        # silver-hd 只能点名触发，模板要给出触发词与「否则走 silver」的口径
        self.assertIn("silver 超清", t)

    def test_template_forbids_asking_back(self):
        """模板里必须有一条「明确下单就直接出图、不许反问确认」的硬规则。

        2026-10-07 用户拍板：私聊 2509355624 实录 5 轮「我都说了生成，他还
        反问」（引用反推回复 +「silver 生成」→ 回「三档？还是默认最小档？
        需要我用它直接生成一张吗？」）；全量扫 sessions/*.jsonl，680 条 LLM
        回复里 137 条带问句，收紧到「原话有 生成/跑/画 却只回问句」约 10 条、
        跨 6 个会话。病根是模板允许 `{"reply": …}` 却没关门——钉住这句，
        别让它被删。
        """
        t = self._rendered()
        self.assertIn("### 直接出图", t)
        self.assertIn("就是下单", t)
        self.assertIn("直接出图", t)
        # 2026-10-23：从「禁止反问」改成正向陈述（粉色大象：说「不许问 A/B/C」
        # 等于把 A/B/C 反复喂进注意力）。所以三个问句本身也不该再出现。
        for bad in ("要不要画", "哪个档位", "这样可以吗"):
            with self.subTest(bad=bad):
                self.assertNotIn(bad, t, "反向写法回流了：%s" % bad)

    def test_channel_ids_are_spelled_out_in_words_the_ai_can_map(self):
        """渠道 id 是我们自己起的，用户说的是中文口语，模板必须把两边对上。

        2026-10-05 用户点名：「AI 知道 clear / soft / gloss / curvy 吗？知道。
        但下面这行什么 hd_2_*，AI 它知道这个是什么意思吗？用户说快档、二档、
        三档，AI 知道它说的是什么吗？它知道快档是 hd_fast 吗？用户说用千问去
        跑图，AI 肯定能理解呀。」

        2026-10-07 只剩三档，所以映射从「三档口语 → 三个 id」塌成一条：
        `anima` / `三档` / `高清` → `hd_3_<画风>`。旧档位词（快档 / 二档）
        仍然必须**明写「已取消」**——不然模型还照着老印象映射到
        `hd_fast_*` / `hd_2_*` 这两个已经不存在的 id。
        """
        t = self._rendered()
        # 四种画风要有中文对照
        for pair in ("clear 清晰", "soft 柔和", "gloss 油亮", "curvy 肉感"):
            with self.subTest(pair=pair):
                self.assertIn(pair, t)
        # 档位口语 → id 的映射要写死（只剩三档，所以只映射到 hd_3_*）
        self.assertIn("anima", t)
        self.assertIn("三档", t)
        self.assertIn("hd_3_", t)
        # 旧档位词要明说「已取消」，且那两个 id 一个都不许再出现
        for gone in ("快档", "二档"):
            with self.subTest(gone=gone):
                self.assertIn(gone, t)
        for gone_id in ("hd_fast_", "hd_2_"):
            with self.subTest(gone_id=gone_id):
                self.assertNotIn(gone_id, t)
        # 固定渠道的中文叫法也要给
        self.assertIn("千问", t)
        self.assertIn("qwen_image_v1", t)
        self.assertIn("通义", t)

    def test_full_prompt_stays_within_budget(self):
        # 用户口径：「2000、3000、4000 字，就这么点」。最坏情况（10 条满长历史）
        # 也不许越过预算。
        # 2026-10-08：3000 → 3300（用户拍板）。模板新增第三个工具
        # `generate_comic`（约 240 字）；旧的 3000 上限在加之前就已经是 3026
        # ——早就红了 26 字，不是这次撑破的。
        hist = [{"role": "user", "content": "描" * 300},
                {"role": "assistant", "content": "[直达生图] nai：" + "x" * 300}] * 5
        t = self._rendered(text="画一只猫", recent=direct_gen._recent_lines(hist))
        # 2026-10-08：3300 → 3320。同上：krea2 拆 5 条，渠道清单那行变长。
        # 2026-10-09：3320 → 3340。krea2 再加 3 条（宝可梦 / 柔光 / 奶油），
        # 清单那行 +31 字（实测渲染 3329）。同样是渠道名，不是散文。
        # 2026-10-09：3340 → 7000（**用户拍板**：「提示词长度我最多允许你 7000 字」）。
        # 这次不是渠道名，是【图生图】段的**口径翻转**：从「默认不做、只认点名」
        # 改成「引用图 + 要画 → 传 source_image、渠道不用改」（silver / silver-hd /
        # 高清三档都接了锁构图骨架）。实测渲染 3619。
        # 2026-10-23：7000 → 8000。写实人像规范从「点名 qwen 才附加」提升成
        # 正文通用一节（`_REAL_PORTRAIT_RULES`，805 字），同名删掉了 qwen 专用
        # 的 1014 字和 moss 的 541 字。实测最坏渲染 7168。
        # 口径依据（用户 2026-10-23）：「我期望单次请求在 1 万 token 以内」——
        # 7000 字符 ≈ 4000 token，抬到 8000 仍只占四成；且模板是单条 user
        # message、前缀固定，加长的钱可以忽略（见记忆里的缓存结构实测）。
        # 2026-10-23：8000 → 8700。模板按 booru 社群规范重排（用户拍板 B 方案）：
        # 八位顺序 + 3 个完整对照示例，实测静态 7103 / 最坏渲染 8300、
        # 带 chan_hint 时 8463。
        # 口径：用户说「单次请求在 1 万 token 以内」——8700 字符 ≈ 5200 token，
        # 占一半。模板是单条 user message、前缀固定 99%，加长的钱可忽略
        # （见记忆里的缓存结构实测），真正的约束是注意力而不是成本。
        # 2026-10-26：8700 → 8900。渠道表长到 36 条（rs29 等），实测最坏渲染
        # 8708；同时把 rs29 那段冗长说明压短了（-44 字）。8900 字符 ≈ 5300
        # token，仍远低于用户给的 1 万 token 预算。**下次再加渠道若逼近 8900，
        # 该动结构**（渠道表拆出去按需 load）**而不是继续抬数字**。
        # 2026-11-18：上限 8900 → 10500。用户拍板把 Qwen / Krea2 渠道写法
        # 常驻公共固定块（约 +1.3k 字），换前缀缓存全量命中、单轮增量几乎为零；
        # 固定块 8.1k → 9.4k。最坏渲染（5 条 300 字用户消息）实测 10080，
        # 仍在「单次请求 1 万 token 以内」的口径里。
        # 2026-12-04：10500 → 12000（**用户拍板**：「我现在允许你最大字数为 12000
        # 字」）。补的是 Qwen 能力表（动漫转真人 / 风格迁移 / 多图 / 文字，约
        # 500 字）+ 两条管道的「转真人」路由。用户判断：字数大头本来就在工具
        # 列表，模板再涨一点换「模型知道渠道能干什么」是值的。
        # 2026-12-14：12000 → 13000（用户改口：「上限是一万三来着」）。此前为压回
        # 12000 删了渔网织物示例、网页入口六行列表、抽象气质段部分措辞；实测
        # 模板本体 11274 / 空槽 11215 / 最坏 11834 / 点名渠道 11992。
        self.assertLess(len(t), 13000, "整条提示词越过 13000 字预算了")

    def test_prompt_budget_with_a_named_channel(self):
        """点名渠道会额外拼一段「本轮用这个渠道」的话，这一支以前从没测过。

        2026-10-23 查出来的漏洞：原用例只测 `chan_hint` 为空的情况，
        `_MOSS_TEXT_GUIDE` 那 541 字附加曾在最坏历史下把整条推到约 7900，
        而测试一直是绿的。附加已删，但这条分支本身该钉住。
        """
        hist = [{"role": "user", "content": "描" * 300},
                {"role": "assistant", "content": "[直达生图] nai：" + "x" * 300}] * 5
        seen = {}

        def fake_ask(content):
            seen["c"] = content
            return {"tool": "generate_image", "prompt": "x", "skill": "silver"}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask):
            direct_gen._translate("moss 画个招牌", hist, skill="moss")
        # 2026-12-14 同上：预算 12000 → 13000（用户改口）。
        self.assertLess(len(seen["c"]), 13000, "点名渠道后越过预算")
    def test_ai_may_reply_instead_of_drawing(self):
        self.assertIn('{"reply"', self._rendered())

    def test_template_carries_the_hard_rules(self):
        t = self._rendered()
        self.assertIn("翻成英文", t)                     # 中文需求要翻译
        self.assertIn("画师串", t)                       # 画师串要原样用上
        self.assertIn("每一轮都是新请求", t)               # 新请求=全新提示词

    def test_hands_rule_is_general_and_positive(self):
        """2026-12-14：qwen 单出过「左臂后拉握拳冲镜头 + 右手指按墙」的手崩。
        手这一路原只有「两只手各自干什么写明」一句，反而鼓励双手各干一件事；
        改成通用四条（一只手动另一只定住 / 手势落到接触面 / 手侧着放 /
        手部特写只手），放第二节，所有渠道都吃。"""
        t = self._rendered()
        self.assertIn("### 手怎么写", t)
        self.assertIn("一只手动，另一只定住", t)
        self.assertIn("手势落到接触面", t)
        self.assertIn("手侧着放", t)
        self.assertIn("手部特写只手", t)
        # 主动作给一只手，不再是「两只手各自干什么写明」
        self.assertIn("主动作给一只手", t)
        self.assertNotIn("两只手各自干什么写明", t)
        # 通用性：不进渠道专属段；网页简版另有一句，同一套口径
        self.assertNotIn("### 手怎么写", direct_gen._QWEN_RULES)
        self.assertNotIn("### 手怎么写", direct_gen._KREA2_RULES)
        self.assertIn("另一只手写静止接触", direct_gen._WEB_TEMPLATE)

    def test_template_warns_about_extra_legs(self):
        """2026-12-07：moss光影出过「三条腿」。模板只讲过手（动作配额），
        腿这一路缺规则，补三条：别配侧面机位、写摆好的状态、一格一个姿势。"""
        t = self._rendered()
        self.assertIn("腿比手更容易长多", t)
        self.assertIn("别配侧面机位", t)
        self.assertIn("her legs already crossed at the knee", t)
        self.assertIn("一格只放一个姿势", t)
    def test_channel_list_is_given(self):
        # 渠道名是本地事实，模型猜不出来，必须给。
        t = self._rendered()
        for s in ("hd_3_clear", "hd_3_", "nai", "qwen_image_v1", "krea2"):
            with self.subTest(skill=s):
                self.assertIn(s, t)

    def test_chan_hint_only_renders_when_code_parsed_a_channel(self):
        self.assertNotIn("本轮开头点名了渠道", self._rendered())
        self.assertIn("本轮开头点名了渠道：nai",
                      self._rendered(chan_hint="\n本轮开头点名了渠道：nai，"
                                               "就用它。\n"))

    def test_prompt_lang_still_splits_by_channel_for_revise(self):
        # `_prompt_lang` 现在只服务改图模板 `_REVISE_TEMPLATE`，别再删。
        self.assertIn("句子", direct_gen._prompt_lang("qwen_image_v1"))
        for s in ("hd_3_clear", "hd_3_clear", "nai", "miao"):
            with self.subTest(skill=s):
                self.assertIn("danbooru", direct_gen._prompt_lang(s))

    def test_translate_call_carries_the_master_prompt(self):
        # 端到端：`nai 凯尔希 <逗号画师串>` → 发出去的正文里有画师串规则、
        # 有渠道提示、有用户原话，而且那串英文一个字没丢。
        reply = ('{"tool": "generate_image", "skill": "nai", '
                 '"prompt": "kelthuzad, masterpiece"}')
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image", return_value=RECEIPT):
            direct_gen.decide(
                "nai 凯尔希 tianliang_duohe_fangdongye, ciloranko",
                [], False, at_me=True)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("画师串", sent)
        self.assertIn("本轮开头点名了渠道：nai", sent)
        self.assertIn("tianliang_duohe_fangdongye", sent)
        self.assertIn("ciloranko", sent)

    def test_reply_output_is_sent_as_a_message(self):
        # 模型选择不动手（聊天 / 问画师串）→ 那句话原样发出去，**一张图都不入队**。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"reply": "我现在没存画师串。"}'
                               ) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image") as m_gen:
            out = direct_gen.decide("你知道我们应该用哪些画师串吗", [],
                                    False, at_me=True)
        self.assertEqual(out, "我现在没存画师串。")
        m_gen.assert_not_called()


class RecentLinesTest(unittest.TestCase):
    """【最近对话】的过滤口径（2026-11-18 用户拍板）。

    **只留最近 5 条用户消息**，AI 侧一条都不喂——包括 `[直达生图]` 记账行。
    它只是生图机器人，不需要看自己前面回了什么；上一张的事实改由独立的
    【上一张】（`_last_job` + 账本兜底）提供。
    """

    def _lines(self, msgs):
        return direct_gen._recent_lines(msgs)

    def test_ai_plain_reply_is_dropped(self):
        t = self._lines([{"role": "user", "content": "来张雷姆的图"},
                         {"role": "assistant",
                          "content": "色情内容做不了，这个真不行。"}])
        self.assertIn("用户：来张雷姆的图", t)
        self.assertNotIn("色情内容做不了", t)

    def test_ai_refusal_never_round_trips(self):
        """它自己的回话——无论什么措辞——都不许回喂。"""
        for reply in ("这个真做不了", "我不碰这个", "换个方向吧",
                      "抱歉，我不能生成这个", "咱别试这个了哈"):
            with self.subTest(reply=reply):
                self.assertEqual(self._lines(
                    [{"role": "assistant", "content": reply}]), "")

    def test_direct_image_note_no_longer_enters_recent(self):
        """`[直达生图]` 也不进【最近对话】；上一张由【上一张】单独提供。"""
        t = self._lines([{"role": "assistant",
                          "content": "[直达生图] hd_3_clear：rem (re:zero), "
                                     "1girl, blue hair, nude, bathing"}])
        self.assertEqual(t, "")

    def test_only_the_last_five_user_messages(self):
        msgs = [{"role": "user", "content": "u%d" % i} for i in range(8)]
        t = self._lines(msgs)
        self.assertIn("用户：u3", t)
        self.assertNotIn("用户：u2", t)
        self.assertIn("用户：u7", t)

    def test_direct_comic_note_is_dropped(self):
        """`[直达漫画]` 的中文 brief 会被逐字抄成下一轮的 brief（22:02 实录）。"""
        t = self._lines([{"role": "assistant",
                          "content": "[直达漫画] 20 格：和泉纱雾的日常漫画："
                                     "银白发少女在房间里画画、害羞捂脸"}])
        self.assertEqual(t, "")

    def test_menu_and_receipts_still_filtered(self):
        t = self._lines([{"role": "assistant", "content": "🎨 生图直达：…"},
                         {"role": "assistant",
                          "content": "任务已提交，编号 HT-20261016-224658-942"},
                         {"role": "user", "content": "画一只猫"}])
        self.assertNotIn("🎨", t)
        self.assertNotIn("HT-", t)
        self.assertIn("用户：画一只猫", t)

    def test_system_rows_are_skipped(self):
        t = self._lines([{"role": "system", "content": "你是大大怪"},
                         {"role": "user", "content": "画猫"}])
        self.assertEqual(t, "用户：画猫")


class LastJobLedgerTest(unittest.TestCase):
    """2026-11-18：「再来一张」跨 bot 重启也要拿到上一张的渠道和提示词。

    内存 `_LAST_JOB` 重启即空，`_last_job` 用 `state/image_log.jsonl` 按
    会话兜底；但**只兜当前会话**，别的会话的记录不能串过来。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = image_log.PATH
        image_log.PATH = os.path.join(self.tmp.name, "image_log.jsonl")
        self.addCleanup(setattr, image_log, "PATH", self._old)
        direct_gen._LAST_JOB.clear()
        self.addCleanup(direct_gen._LAST_JOB.clear)

    def test_ledger_is_used_after_memory_is_empty(self):
        image_log.save("HT-1", prompt="miku, old", skill="hd_3_clear",
                       target="group", target_id=123, seed="424242")
        with mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("group", 123)):
            job = direct_gen._last_job("group_1")
        self.assertEqual(job["skill"], "hd_3_clear")
        self.assertEqual(job["prompt"], "miku, old")
        self.assertEqual(job["seed"], "424242")
        self.assertEqual(direct_gen._last_job_line(job),
                         "[直达生图] hd_3_clear：miku, old\nseed：424242")

    def test_memory_job_gets_seed_from_matching_ledger_row(self):
        direct_gen._remember_job("group_1", "hd_3_clear", "miku, old")
        image_log.save("HT-1", prompt="miku, old", skill="hd_3_clear",
                       target="group", target_id=123, seed="424242")
        with mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("group", 123)):
            job = direct_gen._last_job("group_1")
        self.assertEqual(job["seed"], "424242")
        self.assertIn("seed：424242", direct_gen._last_job_line(job))

    def test_other_session_is_not_reused(self):
        image_log.save("HT-1", prompt="miku, old", skill="hd_3_clear",
                       target="group", target_id=123)
        with mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("group", 123)):
            self.assertIsNone(direct_gen._last_job("group_2"))
        self.assertEqual(direct_gen._last_job_line(None), "（无）")


class QuotedComicTest(unittest.TestCase):
    """**带引用图的轮次也能出漫画**（2026-10-16）。

    原先 `_REVISE_TEMPLATE` 里**没有** `generate_comic` 这条路，而「带引用图
    一律走 `_revise`」（见 `decide` 的「引用图轮」）——两件事叠起来，凡是带图
    就再也吐不出漫画。实录：2026-10-16 19:44 私聊 455242826「silver 10张 漫画」
    + 引用一张图 → `[direct] 直达入队：silver-hd`（4928×7360 单图，106 秒），
    用户报「ai 无法理解需求」。同一个坑 19:41 也踩过（「anima 10张 不同姿态」
    + 引用 → hd_3_clear 单图）。

    渠道仍不进 JSON：`_enqueue_comic` → `_comic_style` 从原话判。
    """

    TEXT = "silver 10张 漫画"

    def setUp(self):
        direct_gen._LAST_JOB.clear()
        direct_gen._LAST_DESC.clear()

    def _decide(self, text=None, seen=None, quoted=""):
        seen = seen if seen is not None else (
            '{"tool": "generate_comic", "brief": "银发少女的日常", "panels": 10}')
        with mock.patch.object(direct_gen, "llm"), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_455242826"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe", return_value=seen), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=None), \
             mock.patch("app.integrations.llm.call_llm", return_value=seen), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen, \
             mock.patch.object(gc, "_generate_comic",
                               return_value=RECEIPT) as m_comic:
            out = direct_gen.decide(text or self.TEXT, [], False,
                                    data_urls=["data:image/jpeg;base64,A"],
                                    at_me=True)
        return out, m_gen, m_comic

    def test_quoted_image_plus_n_panels_goes_to_the_comic_pipeline(self):
        out, m_gen, m_comic = self._decide()
        self.assertEqual(out, "")                 # 回执已直发 → 本轮闭嘴
        m_gen.assert_not_called()                 # **不再**落成单图
        m_comic.assert_called_once_with("银发少女的日常", panels=10, style="")

    def test_quoted_image_plain_edit_is_still_one_image(self):
        # 回归护栏：模板补了漫画不能把「改一下发色」也带跑偏。
        out, m_gen, m_comic = self._decide(
            "改一下发色",
            '{"skill": "silver", "prompt": "1girl, silver hair"}')
        m_comic.assert_not_called()
        m_gen.assert_called_once_with("1girl, silver hair", skill="silver",
                                      _skip_confirm=True)

    def test_comic_with_empty_brief_is_asked_back(self):
        out, m_gen, m_comic = self._decide(
            self.TEXT, '{"tool": "generate_comic", "brief": "  "}')
        self.assertIn("没看清", out)
        m_comic.assert_not_called()
        m_gen.assert_not_called()

    # ── 识图 tag 绝不许被当成「剧情」（2026-10-16）──────────────────────
    # 实录：引用一张小猪图 +「anima 多图」，原话里的「anima 多图」被专路剥掉后
    # `body` 为空，代码拿 `_recall_tags` 的识图反推 tag 当了 brief。编剧拿到一段
    # 没有剧情、没有中文的 tag，无从下笔就去**照抄规范示例里的角色名**
    # → 出图是「和泉纱雾 + 和泉正宗（1boy）+ 猪」。用户拍板：引用图 + 多图 =
    # 把引用图里的内容当主角画成多格。
    def test_anima_multi_quote_tags_are_wrapped_not_used_as_brief(self):
        # 走 `_ANIMA_MULTI_RE` 专路：原话只剩「anima 多图」，body 空 → 反推兜底。
        _out, m_gen, m_comic = self._decide(
            "anima 多图",
            '{"tool": "generate_comic", "prompt": "no humans, animal focus, pink pig"}')
        m_gen.assert_not_called()
        m_comic.assert_called_once()
        brief = m_comic.call_args[0][0]
        self.assertIn("引用图", brief)          # 包成一句中文说明
        self.assertIn("pink pig", brief)        # 图里是什么照实带上
        self.assertTrue(brief.startswith("主角就是引用图里的这个东西："))

    def test_revise_english_tag_brief_is_wrapped_too(self):
        # 走改图管道 `_revise`：模型把 tag 填进了 brief（而不是 prompt），一样拦。
        _out, _m_gen, m_comic = self._decide(
            self.TEXT,
            '{"tool": "generate_comic", "brief": "no humans, animal focus, pink pig"}')
        m_comic.assert_called_once()
        brief = m_comic.call_args[0][0]
        self.assertIn("引用图", brief)
        self.assertNotEqual(brief, "no humans, animal focus, pink pig")

    def test_revise_quote_prompt_is_wrapped_too(self):
        # 走改图管道：模型没给 brief、只给了识图反推的 `prompt`。
        _out, _m_gen, m_comic = self._decide(
            self.TEXT,
            '{"tool": "generate_comic", "prompt": "no humans, animal focus, pink pig"}')
        m_comic.assert_called_once()
        self.assertIn("引用图", m_comic.call_args[0][0])

    def test_chinese_brief_passes_through_untouched(self):
        # 正常轮：模型按契约给了中文剧情 → 原样交给编剧，一个字都不许改写。
        _out, _m_gen, m_comic = self._decide(
            self.TEXT,
            '{"tool": "generate_comic", "brief": "银发少女在草地上打滚", "panels": 10}')
        m_comic.assert_called_once_with("银发少女在草地上打滚", panels=10, style="")


class NamedChannelBeatsComicTest(unittest.TestCase):
    """**点名渠道最高优先级**（2026-10-16 用户拍板）。

    用户原话：「ai 必须以用户当前的点名的渠道为主，用户明确点名渠道，必须使用
    该渠道去跑，出现冲突的时候，比如点名 nffa，然后又点多图，nffa 没有多图，
    我们默认以最开始的渠道来进行生图，点名渠道必须是最高优先级的」。

    现场（私聊 2509355624 22:02，原话「krea2 鬼针草，横屏，和泉纱雾」）：代码
    明明从原话认出了 krea2-guizhencao 并写进 `chan_hint`，模型却照抄上一轮
    「[直达漫画] 20 格：和泉纱雾…」的格式吐了 `generate_comic`；而 comic 契约
    原先排在「渠道优先级」那行**之前**、且无条件接受 → 出 silver 漫画 10 格，
    点名的 krea2 被整个丢掉。

    口径：代码从原话认出渠道时，comic 契约一律不认——补一次「别用
    generate_comic」的重问；重问仍是漫画，就拿它给的 brief 按点名渠道出一张
    （宁可提示词差点，也不能把点名的渠道丢掉）。**没点名渠道时行为一个字不变**
    （默认 anima多图 那条路照旧）。
    """

    TEXT = "krea2 鬼针草，和泉纱雾"
    COMIC = {"tool": "generate_comic", "brief": "和泉纱雾的日常小剧情",
             "panels": 10}
    SINGLE = {"tool": "generate_image", "skill": "krea2-guizhencao",
              "prompt": "izumi_sagiri, 1girl, silver hair"}

    def setUp(self):
        direct_gen._LAST_JOB.clear()
        direct_gen._LAST_DESC.clear()

    def _translate(self, replies, text=None, skill="krea2-guizhencao"):
        with mock.patch.object(direct_gen, "_ask",
                               side_effect=replies) as m_ask:
            out = direct_gen._translate(text or self.TEXT, [], skill=skill)
        return out, m_ask

    def test_code_really_parses_that_channel(self):
        # 前置事实：这条原话代码认得出渠道（认不出就没有今天这场讨论）。
        self.assertEqual(direct_gen._parse_channel(self.TEXT),
                         ("krea2-guizhencao", "和泉纱雾"))

    def test_named_channel_drops_the_comic_contract(self):
        out, m_ask = self._translate([self.COMIC, self.SINGLE])
        self.assertEqual(out, {"skill": "krea2-guizhencao",
                               "prompt": "izumi_sagiri, 1girl, silver hair"})
        self.assertEqual(m_ask.call_count, 2)            # 补了一次重问
        self.assertIn("不要用 generate_comic", m_ask.call_args[0][0])

    def test_model_filled_seed_survives_translate(self):
        reply = dict(self.SINGLE, seed=414004422)
        out, _ = self._translate([reply])
        self.assertEqual(out.get("seed"), 414004422)

    def test_second_miss_still_uses_the_named_channel(self):
        # 重问还是漫画 → 兜底：按点名渠道出一张（brief 当提示词），渠道不丢。
        out, m_ask = self._translate([self.COMIC, self.COMIC])
        self.assertEqual(m_ask.call_count, 2)
        self.assertEqual(out["skill"], "krea2-guizhencao")
        self.assertEqual(out["prompt"], "和泉纱雾的日常小剧情")

    def test_hint_says_the_named_channel_wins(self):
        """提示层先行：绝大多数轮次模型看一眼就不吐漫画了（重问是兜底）。"""
        _out, m_ask = self._translate([self.SINGLE])
        content = m_ask.call_args[0][0]
        self.assertIn("优先级最高", content)
        self.assertIn("不用 generate_comic", content)

    def test_no_named_channel_leaves_comic_untouched(self):
        """回归护栏：没点名渠道（「silver 漫画 10 格」这类）行为不变。"""
        out, m_ask = self._translate([self.COMIC], text="silver 漫画 10 格",
                                     skill=None)
        self.assertEqual(m_ask.call_count, 1)            # 不重问
        self.assertEqual(out, {"comic": {"brief": "和泉纱雾的日常小剧情",
                                         "panels": 10}})

    def test_revise_with_a_named_channel_also_yields_one_image(self):
        """带引用图的改图路（`_revise`）同样绕过了渠道优先级，一起收口。"""
        with mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=None), \
             mock.patch("app.integrations.vision.describe",
                        side_effect=[json.dumps(self.COMIC),
                                     json.dumps(self.SINGLE)]) as m_desc, \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen, \
             mock.patch.object(gc, "_generate_comic",
                               return_value=RECEIPT) as m_comic:
            out = direct_gen._revise(self.TEXT, ["data:image/jpeg;base64,A"],
                                     [], channel="krea2-coscandid")
        self.assertEqual(out, "")                        # 回执已直发 → 闭嘴
        m_comic.assert_not_called()
        self.assertEqual(m_desc.call_count, 2)
        # 2026-12-10：鬼针草已封存（挪进 `skills/_off/`），点名会落默认档，
        # 这里改用还在卖的 coscandid 验「点名渠道不许被漫画覆盖」这条规则。
        self.assertEqual(m_gen.call_args.kwargs["skill"], "krea2-coscandid")


class NamedChannelBeatsModelGuessTest(unittest.TestCase):
    """原话点名渠道压过模型猜的渠道（2026-12-06）。

    实录：私聊 1294417693 原话 `anima-line` + 引用图，链路模型把 `-line` 当
    后缀漏掉、按「anima = 三档」那条换算成 `hd_3_clear`，白名单校验直接放行，
    最后出一张完全换个画风的图（HT-20261206-194000-851）。模板已把独立配方
    排到三档前面并写死「整串照填、不许拆」，代码这里再兜一道：**原话里完整
    出现白名单渠道 id 就以原话为准**。
    """

    def setUp(self):
        direct_gen._LAST_JOB.clear()
        direct_gen._LAST_DESC.clear()

    def _run(self, text, llm_reply):
        with mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1294417693"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=None), \
             mock.patch("app.integrations.vision.describe",
                        return_value="1girl, solo"), \
             mock.patch("app.integrations.llm.call_llm",
                        return_value=llm_reply), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=["data:image/jpeg;base64,A"],
                                    at_me=True)
        return out, m_gen

    def test_anima_line_in_text_beats_models_hd_3_clear(self):
        out, m_gen = self._run(
            "anima-line", '{"skill": "hd_3_clear", "prompt": "1girl, solo"}')
        self.assertEqual(out, "")                        # 回执已直发 → 闭嘴
        self.assertEqual(m_gen.call_args.kwargs["skill"], "anima-line")

    def test_text_without_a_channel_keeps_the_models_choice(self):
        """回归护栏：原话没点渠道时，模型判的渠道一个字都不动。"""
        _out, m_gen = self._run(
            "改成蓝色头发",
            '{"skill": "anima-real", "prompt": "1girl, blue hair"}')
        self.assertEqual(m_gen.call_args.kwargs["skill"], "anima-real")

    def test_composite_id_next_to_a_sentence_still_parses(self):
        """「anima-line 原图动作不变仅改变画风」这种整串后面跟正文的也认。"""
        _out, m_gen = self._run(
            "anima-line原图动作不变仅改变画风",
            '{"skill": "hd_3_clear", "prompt": "1girl, solo"}')
        self.assertEqual(m_gen.call_args.kwargs["skill"], "anima-line")


class ComicRoutingTest(unittest.TestCase):
    """连续漫画（2026-10-08）：走 `direct_gen` 的 JSON 契约，不走主 Agent 循环。

    为什么必须在这儿：QQ 的 @ 轮**根本不跑主 Agent 循环**（见 `qq_bot` 的调度
    注释：「agent 循环只留给总开关关闭和主动接话轮」），所以注册在工具表里的
    `generate_comic` 在 QQ 里永远调不到。漫画只能从 `_translate` 的 JSON 契约
    进来，由 `decide` 交给 `generate_comic._generate_comic` 执行。

    实录（2026-10-08 13:04，群 1103174141）：用户发「silver 漫画，10 张，原神的
    空陪胡桃去挑衣服，胡桃换衣服的全过程」，模型其实读懂了漫画（写了 `dynamic
    comic book cover illustration`），但契约里没有漫画这一条，只出了一张单图，
    回执写「当前渠道：silver」。
    """

    TEXT = "silver 漫画，10 张，原神的空陪胡桃去挑衣服，胡桃换衣服的全过程"

    def _decide(self, llm_reply, result=None, text=None):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_turn_text",
                               side_effect=lambda: text or self.TEXT), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen, \
             mock.patch.object(gc, "_generate_comic",
                               return_value=(result or RECEIPT)) as m_comic:
            out = direct_gen.decide(text or self.TEXT, [], False, at_me=True)
        self.m_gen = m_gen
        return out, m_comic

    def setUp(self):
        # 这两个是模块级 dict，用例之间会串味。
        direct_gen._LAST_JOB.clear()
        direct_gen._LAST_DESC.clear()

    def test_comic_json_routes_to_the_comic_pipeline(self):
        out, m_comic = self._decide(
            '{"tool": "generate_comic", "brief": "胡桃去挑衣服", '
            '"panels": 10}')
        self.assertEqual(out, "")          # 回执已直发 → 本轮闭嘴
        m_comic.assert_called_once_with("胡桃去挑衣服", panels=10, style="")

    def test_anima_duotu_routes_to_the_anima_channel(self):
        """「anima多图」→ style=anima（**代码**判定，模型复议不了）。

        2026-10-16 用户拍板的新渠道名。单字「anima」**不放行**——那是单张生图
        渠道（anima线条 / anima写实 / anima鬼针草）的点名词，单看「anima」会把
        两者搅在一起（见 `_comic_style`）。

        这是**代码专路**（不是一个 JSON 契约分支）：原话点名就直接走，brief 取
        用户原话（`write_story` 那层再扩写），连 `llm.call_llm` 都不经过——
        所以下面那条 mock 出来的契约回复在用例里根本用不上。
        """
        out, m_comic = self._decide(
            '{"tool": "generate_comic", "brief": "银发精灵在森林", "panels": 5}',
            text="anima多图，银发精灵在森林射箭")
        self.assertEqual(out, "")
        m_comic.assert_called_once_with("银发精灵在森林射箭", panels=None,
                                        style="anima")

    def test_no_channel_falls_back_to_the_default_silver(self):
        """**没点名渠道 = 默认渠道 silver 单图**（2026-10-17 用户拍板）。

        原话：「帮我把 silver 作为默认渠道吧，现在这个 anima多图效果太差了」
        —— 2026-10-16 那版把默认设成 anima多图 3 张，实测画质不行，现在翻回来。
        anima多图 **没下架**，原话点名它照样走批量（见上面那条用例）。

        这里断言的是「模型没给渠道」的回落：`_translate` 末尾直接把 skill
        顶成 `_FALLBACK_SKILL`，提示词用模型写好的那份英文 tag，走单图管道。
        """
        out, m_comic = self._decide('{"prompt": "1girl, knight"}',
                                    text="画个女骑士")
        self.assertEqual(out, "")
        m_comic.assert_not_called()
        self.m_gen.assert_called_once_with("1girl, knight", skill="silver",
                                           _skip_confirm=True)

    def test_anima_duotu_beats_the_anima_tier_word(self):
        """`anima` 在 `_TIER_RE` 里 ≡ 三档，不加专路会被吃成 `hd_3_clear`。

        2026-10-16 群 1104825153 实录：原话「anima 多图」→ 直达入队
        hd_3_clear，用户原话「我都明确是多图了，还是走的 clear」。
        """
        self.assertEqual(direct_gen._parse_channel("anima 多图"),
                         (None, "anima 多图"))
        self.assertEqual(direct_gen._parse_channel("anima多图"), (None, "anima多图"))
        out, m_comic = self._decide(
            '{"tool": "generate_comic", "brief": "x"}',
            text="anima多图，银发精灵在森林射箭，3张")
        self.assertEqual(out, "")
        m_comic.assert_called_once_with("银发精灵在森林射箭，3张", panels=3,
                                        style="anima")

    def test_anima_duotu_without_a_brief_asks_back(self):
        """只发「anima多图」、没给需求 → 回一句要需求，**不入队**（不烧默认图）。"""
        out, m_comic = self._decide('{"tool": "generate_comic", "brief": "x"}',
                                    text="anima多图")
        m_comic.assert_not_called()
        self.assertIn("anima多图", out)

    def test_comic_ignores_a_stray_skill_field(self):
        """模板里已经没有 `skill` / `style` 了（渠道由代码从原话判定），但模型
        习惯难改，多吐一个字段不许影响路由——`_generate_comic` 收不到它。
        """
        out, m_comic = self._decide(
            '{"tool": "generate_comic", "brief": "胡桃去挑衣服", '
            '"panels": 6, "skill": "qwen"}')
        self.assertEqual(out, "")
        m_comic.assert_called_once_with("胡桃去挑衣服", panels=6, style="")

    def test_comic_receipt_silences_the_round(self):
        # 回执是工具直发的，`decide` 必须返回 ""（不是那句话本身），
        # 否则同一句回执会被 qq_bot 再发一遍。
        out, _ = self._decide(
            '{"tool": "generate_comic", "brief": "胡桃去挑衣服"}')
        self.assertEqual(out, "")

    def test_comic_error_is_relayed_in_plain_words(self):
        """工具的错误文案是写给**模型**看的，尾巴带指示语句（「直接告诉对方
        这次没成、别重试」）。直达管道直接发真人，`_humanize_error` 只留第一句。
        """
        out, _ = self._decide(
            '{"tool": "generate_comic", "brief": "胡桃去挑衣服"}',
            result="错误：漫画剧本没写出来（x），这一单一张都没画。"
                   "直接告诉对方这次没成、别重试。")
        self.assertEqual(out, "错误：漫画剧本没写出来（x），这一单一张都没画。")
        self.assertNotIn("别重试", out)

    def test_empty_brief_is_not_enqueued(self):
        out, m_comic = self._decide('{"tool": "generate_comic", "brief": "  "}')
        m_comic.assert_not_called()
        self.assertIsNone(out)              # 转译失败 → 不接管，交回上层

    def test_comic_is_not_recorded_as_a_single_image_job(self):
        """漫画**不许**进 `_LAST_JOB`——「再来一张」会拿它当单张提示词重跑
        一张垃圾图（brief 是中文剧情，不是 tag 串）。落史走 `_LAST_DESC`。
        """
        self._decide(
            '{"tool": "generate_comic", "brief": "胡桃去挑衣服"}')
        self.assertIsNone(direct_gen._last_job("group_1"))
        self.assertIn("[直达漫画]", direct_gen.last_direct_desc("group_1"))


class VerbatimWeightedPromptTest(unittest.TestCase):
    """成品串轮（NAI 权号 `::`）：过一次 AI + 渠道「点名词优先 / AI 判 / 代码校验」。

    2026-10-05 私聊 2509355624 实录立下的契约：半角冒号不是署名分隔符、
    权重 tag 里的 `soft_focus` 不算画风词、开头点名的渠道不许被模型复议。
    当晚用户加码「ai 必须参与决策，绝对不能绕过 ai」→ 成品串不再零转译直通，
    改成过一次 AI；再往后（当晚 23:xx）四条模板合并成唯一一条
    `_MASTER_TEMPLATE`，权号规则写在它的「提示词怎么写」段里。
    """

    SAMPLE = ("nai 9:16 1.05::light_rays::, 0.8::soft_focus::, "
              "0.8::_depth_of_field::\n\nmasterpiece, best_quality, "
              "1girl, izumi_konata, pov\n\n| girl,")
    BODY = SAMPLE[len("nai "):]

    def _decide(self, text, llm_reply=None, boom=False, at_me=True):
        patched = ({"side_effect": RuntimeError("429")} if boom
                   else {"return_value": llm_reply})
        with mock.patch.object(direct_gen.llm, "call_llm", **patched) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False, at_me=at_me)
            direct_gen._LAST_JOB.pop("private_1", None)
        return out, m_llm, m_gen

    def _echo(self, skill, body):
        """模型「听话」时的回复：渠道照抄、正文原样保留。"""
        return json.dumps({"skill": skill, "prompt": body})

    def test_named_channel_locks_channel_and_keeps_weights(self):
        # 开头点了 nai → 渠道锁死交给 AI；模板里写着权号/画师串「原样保留，
        # 别翻译、别删、别改成平铺 tag」，正文（含换行、结尾逗号）原样带过去。
        out, m_llm, m_gen = self._decide(self.SAMPLE,
                                         llm_reply=self._echo("nai", self.BODY))
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("本轮开头点名了渠道：nai", sent)
        self.assertIn("原样保留", sent)
        self.assertIn("::", sent)
        m_gen.assert_called_once_with(self.BODY, skill="nai",
                                      _skip_confirm=True)
        self.assertIn("\n\n", m_gen.call_args[0][0])

    def test_group_signature_does_not_eat_the_prompt(self):
        # 根因回归：署名正则以前认半角 `:`，把 `nai 9:16 1.05::…` 从第一个
        # 冒号切了一刀，渠道词连同开头一起被吃掉。
        self.assertEqual(direct_gen._strip_attribution(self.SAMPLE),
                         self.SAMPLE)
        out, _m, m_gen = self._decide("胡桃桃：" + self.SAMPLE,
                                      llm_reply=self._echo("nai", self.BODY))
        self.assertEqual(out, "")
        m_gen.assert_called_once_with(self.BODY, skill="nai",
                                      _skip_confirm=True)

    def test_weight_tag_words_are_not_style_words(self):
        # `0.8::soft_focus::` 里的 soft 不是画风词（下划线也得挡）。
        skill, _desc = _pc("三档 0.8::soft_focus:: 猫")
        self.assertEqual(skill, "hd_3_clear")

    def test_unprefixed_prompt_lets_ai_judge(self):
        # 没点渠道词 → 交给模型判；判出来就入队。
        out, m_llm, m_gen = self._decide(
            self.BODY, llm_reply=self._echo("nai", self.BODY))
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_called_once_with(self.BODY, skill="nai",
                                      _skip_confirm=True)

    def test_ai_cannot_overrule_the_named_channel(self):
        # 点名词在场 → 代码锁死；模型就算回别的渠道也不采纳。
        out, m_llm, m_gen = self._decide(
            self.SAMPLE, llm_reply=self._echo("hd_3_clear", self.BODY))
        self.assertEqual(out, "")
        self.assertEqual(m_llm.call_count, 1)
        self.assertEqual(m_gen.call_args.kwargs["skill"], "nai")

    def test_unjudgeable_channel_asks_and_never_enqueues(self):
        for reply in ('{"skill": "", "prompt": "x"}',
                      '{"skill": "midjourney", "prompt": "x"}'):
            with self.subTest(reply=reply):
                out, _m, m_gen = self._decide(self.BODY, llm_reply=reply)
                self.assertEqual(out, direct_gen._FINAL_PROMPT_NO_CHAN_TEXT)
                self.assertIn("渠道", out)
                m_gen.assert_not_called()

    def test_llm_failure_never_falls_back_to_default_channel(self):
        # 模型挂了也不静默换默认档烧一张错风味的图——回问，零入队。
        out, _m, m_gen = self._decide(self.BODY, boom=True)
        self.assertEqual(out, direct_gen._FINAL_PROMPT_NO_CHAN_TEXT)
        m_gen.assert_not_called()

    def test_tier_prefix_stripped_weights_kept(self):
        # 「三档 1.1::x::」：档位词是指令（代码认出来 → hd_3_clear），抠掉；
        # 权号正文原样交给 AI。
        out, m_llm, m_gen = self._decide(
            "三档 1.1::x::, -1::y::",
            llm_reply=self._echo("hd_3_clear", "1.1::x::, -1::y::"))
        self.assertEqual(out, "")
        sent = m_llm.call_args[0][0][0]["content"]
        self.assertIn("本轮开头点名了渠道：hd_3_clear", sent)
        self.assertIn("1.1::x::, -1::y::", sent)
        m_gen.assert_called_once_with("1.1::x::, -1::y::",
                                      skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_channel_word_inside_the_body_is_not_a_command(self):
        # 串正文里的 `nai`/`nffa` 是 tag，不是点名词——不能从中间把提示词剪断。
        self.assertEqual(
            direct_gen._named_channel("1.1::artist:okonogi_nai:: , 1girl"),
            (None, "1.1::artist:okonogi_nai:: , 1girl"))
        self.assertEqual(direct_gen._named_channel("solo, anime_nffa_1")[0],
                         None)

    def test_negative_weights_keep_their_minus(self):
        skill, body = direct_gen._named_channel("nai -1::bad_hand::, 1girl")
        self.assertEqual(skill, "nai")
        self.assertEqual(body, "-1::bad_hand::, 1girl")

    def test_channel_word_with_no_body_asks_for_the_prompt(self):
        out, _m, m_gen = self._decide("nai ::")
        self.assertIn("正文是空的", out)
        m_gen.assert_not_called()

    def test_keyword_round_goes_to_ai_and_ai_decides(self):
        # 2026-10-05 23:xx：群里别人贴一段串讨论（没 @、没点渠道词）也交给
        # AI 判——AI 判「不是下单」就回话，不再由代码按「有没有点名渠道词」
        # 一刀切回菜单。
        out, m_llm, m_gen = self._decide(
            self.BODY,
            llm_reply='{"skill": "", "prompt": "", '
                      '"reply": "这段串看着像 NAI 的写法"}',
            at_me=False)
        self.assertEqual(out, "这段串看着像 NAI 的写法")
        self.assertEqual(m_llm.call_count, 1)
        m_gen.assert_not_called()
        # 他自己写了渠道词 → 走成品串分支，照样过一次 AI 出图
        out, m_llm, m_gen = self._decide(
            self.SAMPLE, llm_reply=self._echo("nai", self.BODY), at_me=False)
        self.assertEqual(out, "")
        m_gen.assert_called_once_with(self.BODY, skill="nai",
                                      _skip_confirm=True)

    def test_translate_never_lets_the_model_veto_a_named_channel(self):
        # 转译轮同一套优先级：代码点名 > 模型判的（以前是「模型值 or 代码值」,
        # 等于把用户点名的渠道交给模型复议）。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "hd_3_clear", '
                                            '"prompt": "cat"}'):
            got = direct_gen._translate("画猫", [], skill="nai")
        self.assertEqual(got["skill"], "nai")
        # 代码没点名、模型又乱填 → 不给那个瞎填的渠道，落**默认渠道 silver**
        # （2026-10-17 用户拍板：「把 silver 作为默认渠道吧」）。
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "gpt-image", '
                                            '"prompt": "cat"}'):
            got = direct_gen._translate("画猫", [])
        self.assertEqual(got, {"skill": "silver", "prompt": "cat"})


class SkipConfirmTest(unittest.TestCase):
    def test_intercept_skips_when_told(self):
        from app.features.chat import confirm_gate
        from app.features.qq import api as qq_api
        with mock.patch.object(qq_api, "current_context",
                               return_value=("group", "123")), \
             mock.patch.object(qq_api, "current_turn_text",
                               return_value="画一只猫"):
            self.assertIsNone(
                confirm_gate.intercept("comfy", skill="hd_3_clear",
                                       prompt="cat", skip_confirm=True))
            # 不带 skip_confirm 的 agent 路径照旧拦
            self.assertIsNotNone(
                confirm_gate.intercept("comfy", skill="hd_3_clear",
                                       prompt="cat"))


class DescribeImageTest(unittest.TestCase):
    """看图说话：@ 轮 + 引用图 + 描述类问题 → 2026-10-07 起交给**改图管道**。

    原先代码认死「画的什么 / 什么画风」这类话术直调识图（`_DESCRIBE_RE`），
    已删。现在所有「引用图 + 有话说」统一进 `_revise`：模型判这轮不是修改
    请求就回一段反推文本（`reverse`），判是改图就出提示词。别人的图走识图。

    这里钉住两件事：① 「这画的是什么」仍能得到一句中文/文本回答（不再由
    代码直调识图，而是走 AI）；② 渠道词在场时照样进改图管道，不能因为
    「提问」就把渠道词丢了。
    """

    def _decide(self, text, urls=("img1",), at_me=True,
                describe_reply='{"reverse": "红色的正方形。"}', quoted="",
                lookup_row=None, describe_side_effect=None):
        with mock.patch.object(direct_gen, "llm") as m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe",
                        side_effect=describe_side_effect,
                        return_value=describe_reply) as m_describe, \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False, data_urls=list(urls),
                                    at_me=at_me)
        return out, m_describe, m_gen, m_llm_mod

    def test_describe_question_goes_through_revise(self):
        # 没渠道词 + 描述类问题 → 改图管道，模型判不是修改请求 → 回反推文本
        out, m_describe, m_gen, _ = self._decide("这画的是什么？")
        self.assertIn(direct_gen._REVERSE_HEADER, out)
        self.assertIn("红色的正方形", out)
        m_describe.assert_called_once()          # 别人的图仍识图一次
        m_gen.assert_not_called()

    def test_describe_with_channel_falls_back_to_tags(self):
        # 渠道词在场 → 走改图管道（模型在这一次调用里判）。模型没吐 JSON、
        # 又不是英文 tag → 用识图模型自己的提示词兜一次反推（2026-10-07
        # 新增的兜底）。这里让兜底那次返回真实英文 tag。
        out, m_describe, m_gen, _ = self._decide(
            "sd 这画的是什么",
            describe_side_effect=["不是 JSON", "1girl, solo, blue hair"])
        self.assertIn("blue hair", out)
        self.assertEqual(m_describe.call_count, 2)   # 主调用 + 反推兜底
        m_gen.assert_not_called()


class FetchFailureReceiptTest(unittest.TestCase):
    r"""取图失败不许冒充「已入队」（2026-12-04）。

    现场：`generate_image` 的垫图分支取图失败时 `return str(e)`，**不带**
    `错误：` 前缀，于是 `_enqueue` 判成成功、日志打「直达入队」，再把
    requests 的原文发进群：
    `图片下载失败：No connection adapters were found for 'C:\Users\…'`。
    现在按「取图类失败」兜一道，回一句人话。
    """

    def _enqueue(self, result):
        with mock.patch.object(gi, "_generate_image", return_value=result), \
             mock.patch.object(direct_gen, "_note_desc"):
            return direct_gen._enqueue("qwen_image_v1", "1girl, solo", "原话",
                                       source_image=True)

    def test_schema_error_is_not_a_receipt(self):
        out = self._enqueue(
            "图片下载失败：No connection adapters were found for "
            "'C:\\Users\\gjl\\AppData\\Local\\Temp\\wb_qq_img\\x.png'")
        self.assertEqual(out, "这张图我没取到，让对方把图再发一次就好。")

    def test_regular_error_still_humanized(self):
        out = self._enqueue("错误：这个渠道没装好。后面还有一堆给模型看的话")
        self.assertEqual(out, "错误：这个渠道没装好。")

    def test_success_is_untouched(self):
        out = self._enqueue(RECEIPT)
        self.assertEqual(out, "")


class ReverseTriggerTest(unittest.TestCase):
    """「反推提示词」硬触发（2026-10-07 用户拍板，零 AI 调用）。

    背景（群 1103174141 实测两条 bug）：带图 +「反推提示词」以前被塞进改图
    管道 `_revise` 的 JSON 模板（主人设），结果 ① 模型回散文 → 报「改图请求
    没解析出来」；② 关键词轮 JSON 解析成功也被 `at_me=False` 静默丢掉。
    现在明确命中就直走识图模型自己的提示词，出**英文混合式**（标签打底 +
    短语补空间关系，2026-10-26 从纯 tag 放开）、原样发。
    """

    def _decide(self, text, urls=("img1",), at_me=False, quoted="",
                describe_reply="1girl, solo, blue hair",
                lookup_row=None):
        with mock.patch.object(direct_gen, "llm") as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe",
                        return_value=describe_reply) as m_describe, \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch.object(direct_gen, "_prefetch_search",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            # AI 那条路桩成"不接管"：没带图时 decide 会落到 _translate。
            m_llm.call_llm.return_value = "{}"
            out = direct_gen.decide(text, [], False, data_urls=list(urls),
                                    at_me=at_me)
        return out, m_describe, m_gen, m_llm

    def test_trigger_returns_english_tags_verbatim(self):
        out, m_describe, m_gen, m_llm = self._decide("反推提示词")
        self.assertEqual(out, "反推的是：\n1girl, solo, blue hair")
        m_describe.assert_called_once()
        m_llm.assert_not_called()          # 零 AI 调用
        m_gen.assert_not_called()

    def test_trigger_uses_vision_own_prompt_not_persona(self):
        # 发给识图模型的是 _TAGS_PROMPT（识图专用），不是主人设模板。
        _, m_describe, _, _ = self._decide("反推提示词")
        sent = m_describe.call_args.kwargs["prompt"]
        self.assertEqual(sent, direct_gen._TAGS_PROMPT)
        self.assertNotIn("reverse 字段", sent)

    def test_tags_prompt_uses_the_unified_vision_spec(self):
        """反推提示词 = 全站统一那份看图规范 + 一段英文描述。

        2026-12-03 用户拍板：他实测有效的那份识图模板当唯一标准，正文照用。
        2026-12-04 改口径：**不再强制短 tag 串**——用户原话「tags 算是有问题的，
        我要求 AI 识别到什么就输出一段」；强制一行标签会把左右位置、谁扶哪、
        光从哪来这些**关系**整条压掉，反推回去必然对不上原图。
        """
        t = direct_gen._TAGS_PROMPT
        self.assertTrue(t.startswith(direct_gen._VISION_SPEC))
        for word in ("最有辨识度的 3 个特征", "主体与外观", "构图与镜头",
                     "画面左侧／右侧", "只输出一段英文描述",
                     "位置和关系必须写成句子", "不写中文"):
            with self.subTest(word=word):
                self.assertIn(word, t)

    def test_keyword_round_reverse_is_sent(self):
        # 关键词轮（at_me=False）**照样**把反推发出去——这正是 bug ② 的修复点。
        out, _, _, _ = self._decide("大大怪 ，反推提示词", at_me=False)
        self.assertIn("blue hair", out)

    def test_upstream_refusal_is_not_sent_as_reverse_text(self):
        """上游拒答**不许**当反推结果发出去（2026-10-07 修）。

        小米 MiMo 碰到 NSFW 回一句英文散文，实测一天 7 次被加了「反推的是：」
        前缀发给了用户；会话记录里实锤：
        {"x": "反推的是： The request was rejected because it was considered high risk"}
        """
        out, _, _, _ = self._decide(
            "反推提示词",
            describe_reply="The request was rejected because it was considered high risk")
        self.assertEqual(out, direct_gen._REVERSE_REFUSED_TEXT)
        self.assertNotIn("rejected", out)
        self.assertNotIn(direct_gen._REVERSE_HEADER, out)

    def test_chinese_policy_refusal_is_not_sent_as_reverse_text(self):
        out, _, _, _ = self._decide(
            "反推提示词",
            describe_reply="该内容涉及色情低俗信息，不符合公序良俗和相关规范，"
                           "我不能按照你的要求进行描述。")
        self.assertEqual(out, direct_gen._REVERSE_REFUSED_TEXT)
        self.assertNotIn("公序良俗", out)

    def test_real_world_phrasings_hit(self):
        for text in ("反推提示词", "大大怪，反推提示词，然后生成",
                     "识别图片，反推提示词", "反推一下这张图", "反推"):
            with self.subTest(text=text):
                out, _, _, _ = self._decide(text)
                self.assertIn(direct_gen._REVERSE_HEADER, out)

    def test_ledger_wins_when_own_image(self):
        # 引用自家图（账本命中）→ 直接发当时的真实提示词，不劳识图模型。
        out, m_describe, _, _ = self._decide(
            "反推提示词", quoted="编号 HT-20261005-010329-595",
            lookup_row={"prompt": "logged, miku", "skill": "hd_3_curvy"})
        self.assertIn("logged, miku", out)
        m_describe.assert_not_called()

    def test_no_image_asks_for_the_source_image(self):
        """没带图 + 要反推 → 回一句「把图发我」，零 AI、零出图（2026-12-04）。

        老口径是「不劫这轮，交回 AI（它会问哪张图）」。实测这条不可靠：AI 见到
        「提示词」三个字经常直接返回 `{"prompt": …}` 入队，用户收到的是一张没
        要的图。用户原话：「他现在很倾向于去出图，但有时候用户其实只是要提示词
        而已」。所以这里钉死：没图也要拦下，只回话。
        """
        out, m_describe, m_gen, m_llm = self._decide("反推提示词", urls=())
        self.assertEqual(out, direct_gen._NEED_IMAGE_FOR_PROMPT)
        m_describe.assert_not_called()
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_plain_chatter_is_not_hijacked(self):
        for text in ("识别图片", "这画的是什么", "反推的不对", "提取提示词"):
            with self.subTest(text=text):
                self.assertIsNone(direct_gen._REVERSE_RE.match(text), text)

    def test_fandao_phrasing_hits(self):
        """「反导」= 反推（2026-12-04 用户口径）。

        群里真实出现过「阿梦：反导提示词」（12-04 13:34 日志），带昵称前缀，
        整句锚定的 `_REVERSE_RE` 按不住，所以单补一条只认「反导/反推 + 提示词」
        的窄匹配。同时确认「反推的不对」这类闲聊不被它劫走。
        """
        for text in ("反导提示词", "阿梦：反导提示词", "大大怪，反导提示词"):
            with self.subTest(text=text):
                out, _, m_gen, _ = self._decide(text)
                self.assertIn(direct_gen._REVERSE_HEADER, out)
                m_gen.assert_not_called()
        for text in ("反推的不对", "反导的不对", "这画的是什么"):
            with self.subTest(text=text):
                self.assertIsNone(direct_gen._REVERSE_ALIAS_RE.search(text), text)


class PromptOnlyGateTest(unittest.TestCase):
    """「只要提示词」的判据（2026-12-04 用户报的 bug）。

    真事：用户连着说「反推提示词 / 反馈提示词 / 给我提示词 / 提示词是什么」，
    大大怪直接下了一单图。判据取保守侧——**整句提到提示词、且不带任何出图
    动作**才算要词；带「画 / 生成 / 出图 / 重绘」的一律交 AI，因为那才是真下单，
    拦错的代价比漏拦大。
    """

    def test_asks_for_prompt_only(self):
        hits = ("反推提示词", "反馈提示词", "反导提示词", "提取提示词",
                "提取一下提示词", "给我提示词", "发我提示词", "我要提示词",
                "提示词给我", "词条发我一份", "提示词是什么",
                "这张图的提示词", "这图提示词是什么", "提示词。",
                "大大怪，反推提示词")
        for t in hits:
            with self.subTest(text=t):
                self.assertTrue(direct_gen._asks_prompt_only(t), t)

    def test_drawing_or_editing_words_are_not_caught(self):
        misses = ("用这段提示词画一张", "反推提示词然后生成", "按这个提示词出图",
                  "把提示词重绘一版", "帮我改提示词", "优化一下提示词",
                  "这个提示词好用吗", "提示词翻译成中文",
                  "反推的不对", "这画的是什么", "")
        for t in misses:
            with self.subTest(text=t):
                self.assertFalse(direct_gen._asks_prompt_only(t), t)


class MultiImageReverseTest(unittest.TestCase):
    """多图反推：渠道+档位分支放开到 3 张合并；生成路径不带中文序号。"""

    def _decide(self, text, urls, describe_side):
        with mock.patch.object(direct_gen, "llm") as _m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch("app.integrations.vision.describe",
                        side_effect=describe_side), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False, data_urls=list(urls),
                                    at_me=True)
        return out, m_gen

    def test_tier_branch_merges_three_images_unnumbered(self):
        out, m_gen = self._decide(
            "三档", ["a", "b", "c"],
            ["1girl", "2girls", "3girls"])
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_count, 1)
        self.assertEqual(m_gen.call_args.args[0],
                         "1girl, 2girls, 3girls")
        self.assertNotIn("（第", m_gen.call_args.args[0])

    def test_bare_at_with_images_is_not_taken_over(self):
        # 2026-12-04 口径：多张纯图 + 裸 @ 同样不接管，连反推都不做
        out, m_gen = self._decide(
            "", ["a", "b"], ["tags one", "tags two"])
        self.assertIsNone(out)
        m_gen.assert_not_called()


class BareImageTest(unittest.TestCase):
    """裸图（只发图、一个字没说）绝不跑图（2026-10-05 用户拍板）。

    纯图消息的正文不是空串而是「[图片]」占位符——16:33 私聊实录：占位符
    被当成真话掉进改图管道，识图完直接入队生图了。归一成空文本走「空文本
    +图 → 反推」分支；占位符后面带真实意见的不受影响。
    """

    def _decide(self, text, at_me=True, seen="1girl, smile"):
        with mock.patch.object(direct_gen, "llm") as _m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_9"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch("app.integrations.vision.describe",
                        return_value=seen) as m_describe, \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=["data:image/jpeg;base64,A"],
                                    at_me=at_me)
        return out, m_describe, m_gen

    def test_placeholder_only_image_is_not_taken_over(self):
        # 2026-12-04 口径：纯图连反推都不做，识图都不调、绝不入队
        out, m_describe, m_gen = self._decide("[图片]")
        self.assertIsNone(out)
        m_gen.assert_not_called()
        m_describe.assert_not_called()

    def test_multiple_placeholders_still_not_taken_over(self):
        out, m_describe, m_gen = self._decide("[图片] [图片] ")
        self.assertIsNone(out)
        m_gen.assert_not_called()
        m_describe.assert_not_called()

    def test_image_plus_real_opinion_still_generates(self):
        # 图 + 真实意见（「[图片] 手改成插兜」是带图消息的正文形态）→
        # 照旧走改图管道，归一规则不能把真话一起吞掉
        out, m_describe, m_gen = self._decide(
            "[图片] 手改成插兜",
            seen='{"skill": "hd_3_clear", "prompt": "1girl, fixed"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once()
        m_describe.assert_called_once()


class UnifiedIntentTest(unittest.TestCase):
    """私聊/群聊统一：一次 `_translate` 判意图（2026-10-05 23:xx 用户拍板）。

    用户原话：「用户问大大怪你好，那大大怪就给他回复…我让它生图，那 AI 它
    肯定能够理解的呀，工具我都已经给它了」「正常交流就行了，问一次回一次」。
    → 不再有独立的私聊问答模板/分支，群聊也不再回菜单。
    """

    def _decide(self, text, history=None, key="private_9", at_me=True,
                llm_reply='{"skill": "", "prompt": "", "reply": "大大怪在呢"}'):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value=key), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, list(history or []), False,
                                    at_me=at_me)
            self.addCleanup(direct_gen.pop_qa, key)
        return out, m_llm, m_gen

    def test_ask_uses_60s_timeout(self):
        """提示词转译/直达生图统一给 60s，与全局 LLM_REQUEST_TIMEOUT 对齐。"""
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "silver", "prompt": "cat"}') as m:
            direct_gen._ask("hello")
        self.assertEqual(m.call_args.kwargs.get("timeout"), 60)

    def test_nai_drops_model_auto_seed(self):
        """模型没被告知要种子、却抄了上一张 seed → NAI 直接忽略，不能报错。"""
        out, _m_llm, m_gen = self._decide(
            "画一张白毛少女",
            llm_reply='{"skill": "nai", "prompt": "1girl, white hair", "seed": 123456789}')
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "nai")
        self.assertNotIn("seed", m_gen.call_args.kwargs)

    def test_nai_seed_guard_only_keeps_explicit_requests(self):
        self.assertIsNone(direct_gen._drop_unasked_nai_seed(
            "nai", "画一张白毛少女", 123456789))
        self.assertIsNone(direct_gen._drop_unasked_nai_seed(
            "nai_wide", "画一张白毛少女", 123456789))
        for text in ("同种子再来一张", "原种子重跑", "用 123456789 跑一张",
                     "seed: 123456789"):
            self.assertEqual(direct_gen._drop_unasked_nai_seed(
                "nai", text, 123456789), 123456789, text)
        # 非 NAI 渠道不动
        self.assertEqual(direct_gen._drop_unasked_nai_seed(
            "silver", "画一张", 123456789), 123456789)

    def test_private_question_gets_single_llm_answer(self):
        out, m_llm, m_gen = self._decide("你知道NovelAI是什么吗？")
        self.assertEqual(out, "大大怪在呢")
        m_llm.assert_called_once()              # 单次调用，无循环
        m_gen.assert_not_called()
        msgs = m_llm.call_args.args[0]
        # 唯一模板：单条 user 消息（人设 + 工具 + 历史 + 原话都在里面），
        # 不再有独立的 system 问答人设。
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertIn("你知道NovelAI是什么吗？", msgs[0]["content"])
        # 回复进了落史暂存，qq_bot 送出后 pop 落史
        self.assertEqual(direct_gen.pop_qa("private_9"),
                         ("你知道NovelAI是什么吗？", "大大怪在呢"))

    def test_greeting_gets_reply(self):
        # 「大大怪你好」→ 回话（用户点名的例子）
        out, m_llm, m_gen = self._decide("大大怪你好", at_me=False)
        self.assertEqual(out, "大大怪在呢")
        m_gen.assert_not_called()

    def test_group_question_now_replies_not_menu(self):
        # 2026-10-05 23:xx：群聊不再有「生图或菜单」铁律——问句照样回话。
        out, m_llm, m_gen = self._decide("你知道NovelAI是什么吗？",
                                         key="group_1", at_me=False)
        self.assertEqual(out, "大大怪在呢")
        m_llm.assert_called_once()
        m_gen.assert_not_called()

    def test_english_question_not_treated_as_prompt(self):
        # 「who are you?」是英文问句 → AI 回话，不该被拿去生图
        out, m_llm, m_gen = self._decide("who are you?")
        self.assertEqual(out, "大大怪在呢")
        m_gen.assert_not_called()
        m_llm.assert_called_once()

    def test_drawing_intent_still_generates(self):
        # 「大大怪 画一只猫」→ AI 判「要画图」→ 走生图
        out, m_llm, m_gen = self._decide(
            "大大怪 画一只猫",
            llm_reply='{"skill": "hd_3_clear", "prompt": "cat"}')
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("cat", skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_named_channel_drawing_still_generates(self):
        # 「大大怪帮我用 qwen 画一个图」→ 点名渠道 → 走生图（用户点名的例子）
        out, m_llm, m_gen = self._decide(
            "大大怪帮我用 qwen 画一个图",
            llm_reply='{"skill": "qwen_image_v1", "prompt": "a cat"}')
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.kwargs["skill"], "qwen_image_v1")

    def test_history_passed_into_master_template(self):
        hist = [{"role": "system", "content": "head"},
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"}]
        out, m_llm, _m_gen = self._decide("还在吗？", history=hist)
        self.assertEqual(out, "大大怪在呢")
        sent = m_llm.call_args.args[0][0]["content"]
        self.assertIn("q1", sent)               # 历史进了模板
        self.assertNotIn("head", sent)          # system 头被滤掉

    def test_llm_failure_not_taken_over(self):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               side_effect=RuntimeError("down")), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_9"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""):
            out = direct_gen.decide("在吗？", [], False, at_me=True)
            self.addCleanup(direct_gen.pop_qa, "private_9")
        self.assertIsNone(out)


class RandomCommandTest(unittest.TestCase):
    """随机口令（2026-10-05）：/随机萝莉 /随机兽耳 /随机女仆 /今日老婆。

    策展词池直拼提示词 → 零 LLM，默认档入队；关键词轮也认（@ 不 @ 都行），
    主动接话轮绝不触发。
    """

    def _decide(self, text, voluntary=False, at_me=True):
        with mock.patch.object(direct_gen, "llm") as m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], voluntary, at_me=at_me)
            self.addCleanup(direct_gen._LAST_JOB.pop, "group_1", None)
        return out, m_gen, m_llm_mod

    def test_random_loli_enqueues_zero_llm(self):
        """随机口令走**单图兜底渠道**，不跟默认的多图。

        2026-10-16 换默认时**故意没动这条**：静默重抽（`resample_fn`）只挂在
        单图那条 worker 上，批量路没有这个钩子，改过去等于把重抽丢掉。
        """
        out, m_gen, m_llm = self._decide("/随机萝莉")
        self.assertEqual(out, "")
        m_llm.call_llm.assert_not_called()
        m_gen.assert_called_once()
        self.assertIn("loli", m_gen.call_args.args[0])
        self.assertEqual(m_gen.call_args.kwargs["skill"],
                         direct_gen._FALLBACK_SKILL)

    def test_random_kemono_without_slash_in_keyword_round(self):
        # 关键词轮（不 @）也认纯口令
        out, m_gen, m_llm = self._decide("随机兽耳", at_me=False)
        self.assertEqual(out, "")
        m_llm.call_llm.assert_not_called()
        self.assertIn("animal_ears", m_gen.call_args.args[0])

    def test_random_maid(self):
        out, m_gen, _m_llm = self._decide("随机女仆")
        self.assertEqual(out, "")
        self.assertIn("maid", m_gen.call_args.args[0])

    def test_waifu_uses_pool_character(self):
        out, m_gen, m_llm = self._decide("/今日老婆")
        self.assertEqual(out, "")
        m_llm.call_llm.assert_not_called()
        first_tag = m_gen.call_args.args[0].split(",")[0].strip()
        self.assertIn(first_tag,
                      {e["tag"] for e in random_tags.DEFAULT_WAIFU_POOL})

    def test_voluntary_round_never_triggers(self):
        # 主动接话轮（没人喊它）绝不出图
        out, m_gen, _m_llm = self._decide("随机萝莉", voluntary=True)
        self.assertIsNone(out)
        m_gen.assert_not_called()

    def test_command_with_extra_text_not_matched(self):
        # 口令后跟别的话 → 不是口令，走正常管道（画图动词 → 转译）
        with mock.patch.object(direct_gen, "llm") as m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            m_llm_mod.call_llm.return_value = (
                '{"skill": "hd_3_clear", "prompt": "random girl"}')
            out = direct_gen.decide("随机萝莉 来一张", [], False, at_me=True)
            self.addCleanup(direct_gen._LAST_JOB.pop, "group_1", None)
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.args[0], "random girl")

    def test_more_channels_text(self):
        # 2026-10-05 用户口径：按**关键词**识别——带全角冒号、夹在别的话里都算，
        # 不再要求整条精确匹配（用户实际发过「：更多渠道」掉进了兜底）。
        # 2026-12-22：不再回旧渠道清单，直接回跑图台链接（渠道完整）。
        for t in ("/更多渠道", "更多渠道", "：更多渠道", "／更多渠道",
                  "大大怪 更多渠道", "还有更多渠道吗"):
            with self.subTest(t=t), \
                    mock.patch.object(direct_gen, "_runbench_text",
                                      return_value="RUNBENCH-LINK") as m_rb:
                out, m_gen, _m_llm = self._decide(t)
                self.assertEqual(out, "RUNBENCH-LINK")
                m_rb.assert_called_once()
                m_gen.assert_not_called()

    def _quiet(self, text, at_me=False):
        """跑一遍 decide，但让后面的 AI 转译返回空（只关心闸门有没有放行）。"""
        with mock.patch.object(direct_gen.llm, "call_llm", return_value=""), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""):
            return direct_gen.decide(text, [], False, at_me=at_me)

    def test_keyword_lists_need_the_robot_to_be_called(self):
        """**2026-10-31 用户报的误触发**：回执本身把这些词印在群聊里。

        菜单最后一行写着「/更多渠道 ｜ 使用指南」，谁复述一句就直回整篇。
        现在群里必须 @ 或喊「大大怪」才认（判据见 `app/trigger.py`）。
        """
        consts = (direct_gen.MORE_CHAN_TEXT, direct_gen.GUIDE_TEXT,
                  direct_gen.MENU_TEXT)
        for t in ("更多渠道", "使用指南", "预设网页", "自定义预设", "菜单"):
            with self.subTest(t=t):
                self.assertNotIn(self._quiet(t), consts, t)

    def test_saying_the_name_still_gets_the_list(self):
        """喊了名字就照旧直回——门槛只挡「没在跟我说话」的消息。"""
        with mock.patch.object(direct_gen, "_runbench_text",
                               return_value="RUNBENCH-LINK"):
            self.assertEqual(self._quiet("大大怪 更多渠道"), "RUNBENCH-LINK")
        self.assertEqual(self._quiet("大大怪 使用指南"),
                         direct_gen.GUIDE_TEXT)

    def test_cunny_listed_in_both_menus(self):
        # 2026-10-05：cunny 渠道要同时出现在「使用指南」和「/更多渠道」里。
        self.assertIn("cunny", direct_gen.GUIDE_TEXT)
        self.assertIn("cunny", direct_gen.MORE_CHAN_TEXT)

    def test_miao_listed_in_both_menus(self):
        # 2026-10-05：miao 渠道同样要两个菜单都有。
        self.assertIn("miao", direct_gen.GUIDE_TEXT)
        self.assertIn("miao", direct_gen.MORE_CHAN_TEXT)

    def test_rs29_listed_in_both_menus(self):
        # 2026-10-26：rs29（= clear 换 realskin 2.9 底模）是新渠道，
        # 必须两个菜单都能查到，否则群友根本不知道有这回事。
        self.assertIn("rs29", direct_gen.GUIDE_TEXT)
        self.assertIn("rs29", direct_gen.MORE_CHAN_TEXT)

    def test_moss_two_channels_listed_in_both_menus(self):
        """2026-10-29 用户拍板：moss 只留 2 条渠道，两张菜单都要查得到。

        - 裸 `moss`（默认，只挂 nai5）
        - `moss光影`（多 LoRA 组合）
        下架的横版 / 光影 1、2 不许再出现在菜单里——留着就是骗群友去打。
        """
        for menu in (direct_gen.GUIDE_TEXT, direct_gen.MORE_CHAN_TEXT):
            self.assertIn("moss", menu)
            self.assertIn("moss光影", menu)
            for gone in ("moss光影1", "moss光影2", "moss单挂", "moss-wide"):
                self.assertNotIn(gone, menu)

    def test_direct_prefix_documented_in_menus(self):
        # 2026-10-11 反转：直通没人用，从所有展示面撤下（功能保留、
        # 只是不再写进菜单）。钉死「两个菜单都不许再出现直通介绍」。
        for menu in (direct_gen.MORE_CHAN_TEXT, direct_gen.GUIDE_TEXT):
            self.assertNotIn("/直通-", menu)

    # ── 被拦静默重抽（2026-10-05）：图是机器人推的服务，不回「未过审」──

    def test_random_commands_pass_resample_fn(self):
        out, m_gen, _m_llm = self._decide("/随机萝莉")
        fn = m_gen.call_args.kwargs.get("resample_fn")
        self.assertTrue(callable(fn))
        self.assertIn("loli", fn())          # 重抽还是同主题
        self.assertIn("solo", fn())

    def test_waifu_resample_redraws_from_pool(self):
        out, m_gen, _m_llm = self._decide("/今日老婆")
        fn = m_gen.call_args.kwargs.get("resample_fn")
        pool = {e["tag"] for e in random_tags.DEFAULT_WAIFU_POOL}
        self.assertIn(m_gen.call_args.args[0].split(",")[0].strip(), pool)
        self.assertIn(fn().split(",")[0].strip(), pool)   # 重抽换角色、仍出自池

    def test_user_requested_prompt_has_no_resample(self):
        # 用户点的单被拦 → 照旧回「未过审」，绝不静默换图
        with mock.patch.object(direct_gen, "llm") as m_llm_mod, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            m_llm_mod.call_llm.return_value = (
                '{"skill": "hd_3_clear", "prompt": "a cat"}')
            out = direct_gen.decide("画一只猫", [], False, at_me=True)
            self.addCleanup(direct_gen._LAST_JOB.pop, "group_1", None)
        self.assertEqual(out, "")
        self.assertIsNone(m_gen.call_args.kwargs.get("resample_fn"))


class DirectPrefixTest(unittest.TestCase):
    """/直通- 前缀：严格匹配、零 token 直出（2026-10-07 用户拍板）。

    格式 `/直通-渠道|英文提示词`；渠道认不出 → 落回原管道（交 AI），不猜。
    """

    def _decide(self, text, llm_reply='{"skill": "hd_3_clear", "prompt": "x"}',
                quoted="", data_urls=None):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False, at_me=True,
                                    data_urls=data_urls)
            self.addCleanup(direct_gen._LAST_JOB.pop, "group_1", None)
        return out, m_llm, m_gen

    def test_silver_prefix_direct(self):
        out, m_llm, m_gen = self._decide("/直通-silver|1girl, blue hair")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, blue hair", skill="silver",
                                      _skip_confirm=True)
        m_llm.assert_not_called()           # 零 LLM

    def test_tier_style_prefix_direct(self):
        out, m_llm, m_gen = self._decide("/直通-三档 gloss|1girl, blue hair")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, blue hair", skill="hd_3_gloss",
                                      _skip_confirm=True)
        m_llm.assert_not_called()

    def test_named_channel_prefix_direct(self):
        out, m_llm, m_gen = self._decide("/直通-qwen|1girl, blue hair")
        self.assertEqual(out, "")
        m_gen.assert_called_once_with("1girl, blue hair",
                                      skill="qwen_image_v1", _skip_confirm=True)
        m_llm.assert_not_called()

    def test_prompt_verbatim_with_dash_and_weight(self):
        # 提示词里的 `-`、`::` 权号一律不碰（这就是不用 `-` 当分隔符的理由）。
        prompt = "1girl-blue hair, -1::lowres::"
        out, m_llm, m_gen = self._decide("/直通-silver|" + prompt)
        self.assertEqual(out, "")
        self.assertEqual(m_gen.call_args.args[0], prompt)

    def test_fullwidth_slash_works(self):
        out, _m_llm, m_gen = self._decide("／直通-silver|1girl")
        self.assertEqual(out, "")
        m_gen.assert_called_once()

    def test_unknown_channel_falls_back_to_ai(self):
        # 渠道认不出 → 不直通，落回原管道（m_llm 被调用，m_gen 用 AI 给的 skill）。
        out, m_llm, m_gen = self._decide("/直通-xyz|1girl",
                                         llm_reply='{"skill": "hd_3_clear",'
                                                   ' "prompt": "1girl"}')
        m_llm.assert_called()
        m_gen.assert_called_once_with("1girl", skill="hd_3_clear",
                                      _skip_confirm=True)

    def test_missing_bar_returns_hint(self):
        out, m_llm, m_gen = self._decide("/直通-silver-1girl, blue hair")
        self.assertIn("/直通-", out)
        m_gen.assert_not_called()
        m_llm.assert_not_called()

    def test_empty_after_head_returns_hint(self):
        out, m_llm, m_gen = self._decide("/直通-")
        self.assertIn("直通", out)
        m_gen.assert_not_called()
        m_llm.assert_not_called()

    def test_empty_prompt_returns_hint(self):
        out, m_llm, m_gen = self._decide("/直通-silver|")
        self.assertIn("提示词", out)
        m_gen.assert_not_called()
        m_llm.assert_not_called()

    def test_no_prefix_not_affected(self):
        # 不带前缀的普通消息照旧走 AI（前缀是唯一开关）。
        out, m_llm, m_gen = self._decide("silver 1girl, blue hair",
                                         llm_reply='{"skill": "silver",'
                                                   ' "prompt": "1girl"}')
        m_llm.assert_called()

    def test_gate_treats_prefix_as_at_me(self):
        ok, why = qq_bot._should_reply({"user_id": "1"}, "group", "9",
                                       "/直通-silver|1girl", at_me=False)
        self.assertTrue(ok)
        self.assertEqual(why, "直通前缀")

    def test_prefix_with_image_passes_source_image(self):
        # 引用图 + /直通-qwen → 垫这张图（qwen 图生图靠它绕过去）。
        _out, _m_llm, m_gen = self._decide("/直通-qwen|change hair to silver")
        self.assertNotIn("source_image", m_gen.call_args.kwargs)  # 无图轮
        _out2, _m_llm2, m_gen2 = self._decide(
            "/直通-qwen|change hair to silver", data_urls=["img1"])
        self.assertEqual(m_gen2.call_args.kwargs.get("source_image"), "1")


class PromptAskNarrowTest(unittest.TestCase):
    """「提取提示词」直通**只认这 5 个字**（2026-10-07 用户拍板）。

    历史：原先是两条正则（`_PROMPT_ASK_RE` 动词+提示词/词条、`_PROMPT_BARE_RE`
    只认裸「提示词」）。用户 2026-10-07 拍板全删：「我就只需要这一句话就行了…
    提取提示词…它只需要这 5 个字，其他的全部给我删掉，其他的全部都给我跑 AI」。
    理由是正则永远盖不全用户的说法（「我要这个图片的提示词」「这个提示词是
    什么」…），而大模型能覆盖 99%。

    所以这个类钉：**只有裸「提取提示词」命中账本直通**，其余一律走 AI。
    """

    def _decide(self, text, quoted="", data_urls=None, lookup_row=None,
                describe_reply="1girl, reversed, tags",
                llm_reply='{"skill": "hd_3_clear", "prompt": "1girl, cat"}'):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe",
                        return_value=describe_reply) as m_describe, \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=data_urls, at_me=False)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_describe, m_llm, m_gen

    def test_only_extract_prompt_hits(self):
        """只认裸「提取提示词」（可带标点/空格）；别的说法一律不中。"""
        hits = ("提取提示词", "提取提示词。", " 提取提示词！")
        for text in hits:
            self.assertTrue(direct_gen._PROMPT_BARE_RE.match(text), text)
        misses = ("提示词不变，角色换成花火，手势改成抓手",
                  "把提示词里的衣服改成红色", "不要提示词，直接画",
                  "这个提示词是什么", "silver 生成", "提示词", "给我提示词",
                  "查看提示词", "词条发我一份", "我要这个图片的提示词")
        for text in misses:
            self.assertIsNone(direct_gen._PROMPT_BARE_RE.match(text), text)
        self.assertFalse(hasattr(direct_gen, "_PROMPT_ASK_RE"),
                         "_PROMPT_ASK_RE 又回来了（用户明确要求删掉）")

    def test_quote_with_edit_instruction_reaches_the_revise_pipeline(self):
        """233 群那条原话：带「提示词」但其实是改图请求 → 不被吞。

        账本中的是自家图 → 走纯文本改图（`_revise` 不预先识图），原话照样交给
        AI 判；这里钉住「没被直通劫走」（不返回账本原文）。
        """
        out, m_describe, m_llm, m_gen = self._decide(
            "提示词不变，角色换成花火，手势改成抓手",
            quoted="HT-20261004-155628-040 · 728×1024 · hd_3_clear · "
                   "seed 2226632694",
            data_urls=["data:image/jpeg;base64,A"],
            lookup_row={"prompt": "1girl, purple twin drills",
                        "skill": "hd_3_clear"})
        m_gen.assert_called_once()                       # 走 AI 判 → 生图
        self.assertNotIn("这张图当初用的提示词", out)   # 没被直通劫走

    def test_ledger_prompt_is_returned_without_llm(self):
        """「这个提示词是什么」+ 自家图 → 直接回账本那串，AI 一次都不调。

        2026-10-07 版是「账本原文作为旁证送进 AI 调用」；2026-12-04 收回闸门：
        这类问法交给 AI 会真的下一单图。账本原文照样到用户手上，还更省。
        """
        out, _d, m_llm, _gen = self._decide(
            "这个提示词是什么",
            quoted="HT-20261004-155628-040 · hd_3_clear · seed 1",
            data_urls=["data:image/jpeg;base64,A"],
            lookup_row={"prompt": "1girl, purple twin drills",
                        "skill": "hd_3_clear"})
        self.assertIn("1girl, purple twin drills", out)
        m_llm.assert_not_called()

    def test_without_quote_not_hijacked(self):
        # 没引用 +「帮我写提示词 画一只猫」→ 照旧走转译生图，不被劫走
        out, m_describe, m_llm, m_gen = self._decide("帮我写提示词 画一只猫")
        self.assertEqual(out, "")
        m_gen.assert_called_once()
        self.assertEqual(m_gen.call_args.args[0], "1girl, cat")  # 转译结果


class ViewPromptKeywordTest(unittest.TestCase):
    """「提取提示词」直通（2026-10-07 收窄）：命中 → 直接发账本提示词，零 LLM。

    只认裸「提取提示词」5 个字。查哪张图靠 `_ledger_hit`（从引用正文+原话抽
    HT 编号查账本）；账本没中就不劫这轮（交回下面的流程）。
    """

    def _decide(self, text, quoted="", data_urls=None, lookup_row=None,
                describe_reply="1girl, reversed, tags",
                llm_reply='{"skill": "hd_3_clear", "prompt": "1girl, cat"}'):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value=llm_reply) as m_llm, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch("app.integrations.vision.describe",
                        return_value=describe_reply) as m_describe, \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=lookup_row), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=data_urls, at_me=False)
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_describe, m_llm, m_gen

    def test_keyword_returns_ledger_prompt_without_llm(self):
        """引用带 HT 编号的图 +「提取提示词」→ 直接回账本提示词，零 LLM。"""
        out, m_describe, m_llm, m_gen = self._decide(
            "提取提示词",
            quoted="HT-20261004-155628-040 · 728×1024 · hd_3_clear · "
                   "seed 2226632694",
            lookup_row={"prompt": "1girl, purple twin drills",
                        "skill": "hd_3_clear", "seed": "2226632694"})
        self.assertIn("1girl, purple twin drills", out)
        m_llm.assert_not_called()
        m_describe.assert_not_called()
        m_gen.assert_not_called()

    def test_keyword_in_text_also_works(self):
        """HT 编号直接写在引用正文里（没引用）也能查到。"""
        out, _d, _l, _g = self._decide(
            "提取提示词",
            quoted="HT-20261004-155628-040 · hd_3_clear · seed 1",
            lookup_row={"prompt": "1girl, test", "skill": "hd_3_clear"})
        self.assertIn("1girl, test", out)

    def test_plain_prompt_question_returns_ledger_prompt(self):
        """「这个提示词是什么」+ 自家图 → 直接回账本那串，不出图。

        2026-10-07 这批是「交回 AI」；2026-12-04 用户改口径：AI 交回去常直接
        下单，所以收回到代码闸门——账本命中就发原词，一个调用都不烧。
        """
        out, m_describe, m_llm, m_gen = self._decide(
            "这个提示词是什么",
            quoted="HT-20261004-155628-040 · hd_3_clear · seed 1",
            data_urls=["data:image/jpeg;base64,A"],
            lookup_row={"prompt": "1girl, purple twin drills",
                        "skill": "hd_3_clear"})
        self.assertIn("1girl, purple twin drills", out)
        m_describe.assert_not_called()
        m_llm.assert_not_called()
        m_gen.assert_not_called()

    def test_bare_keyword_without_ledger_hit_is_not_hijacked(self):
        """「提取提示词」但引用的不是自家图（账本没中）→ 不劫这轮，照常看图反推。"""
        out, m_describe, _l, m_gen = self._decide(
            "提取提示词", quoted="随便一张别人发的图",
            data_urls=["data:image/jpeg;base64,A"], lookup_row=None)
        m_describe.assert_called_once()

    def test_extract_keyword_returns_ledger_prompt(self):
        """实打「提取提示词」+ 引用带编号 → 回账本提示词，一个调用都不烧。"""
        out, m_describe, m_llm, m_gen = self._decide(
            "提取提示词",
            quoted="HT-20261006-191917-458 · 2048×3072 · jank · seed 4119332997",
            data_urls=["data:image/jpeg;base64,A"],
            lookup_row={"prompt": "izumi_sagiri, 1girl, solo",
                        "skill": "jank", "seed": "4119332997"})
        self.assertIn("izumi_sagiri, 1girl, solo", out)
        self.assertIn("jank", out)
        m_describe.assert_not_called()      # 绝不重新识图跑图
        m_gen.assert_not_called()
        m_llm.assert_not_called()

    def test_other_wordings_also_return_the_prompt(self):
        """「给我提示词 / 我要提示词 / 词条发我一份」→ 同样只回词、不出图。

        2026-10-07 用户拍板这批「全部交 AI」；2026-12-04 改口径（原话：
        「他现在很倾向于去出图，但有时候用户其实只是要提示词而已」）：交回去
        会真的下一单图，所以收回到代码闸门——账本命中发原词，没图就要图，
        **两条都不入队**。
        """
        for text in ("给我提示词", "提取一下提示词", "我要提示词",
                     "发我提示词", "提示词给我", "词条发我一份", "提示词。"):
            with self.subTest(text=text):
                out, m_describe, m_llm, m_gen = self._decide(
                    text,
                    quoted="HT-20261006-191917-458 · jank · seed 1",
                    data_urls=["data:image/jpeg;base64,A"],
                    lookup_row={"prompt": "1girl, kept", "skill": "jank"})
                self.assertIn("1girl, kept", out)
                m_gen.assert_not_called()
                m_llm.assert_not_called()

    def test_bare_keyword_without_ledger_hit_is_not_hijacked(self):
        """「提取提示词」但引用的不是自家图（账本没中）→ 不劫这轮，照常看图反推。"""
        out, m_describe, _l, m_gen = self._decide(
            "提取提示词", quoted="随便一张别人发的图",
            data_urls=["data:image/jpeg;base64,A"], lookup_row=None)
        self.assertNotIn("没识别到图片编号", out)
        m_describe.assert_called_once()


class ReviseChannelListTest(unittest.TestCase):
    """改图管道的模板必须自带渠道 id 清单（2026-10-06 19:22 实录的修复）。

    引用图 +「silver 生成」那次跑成了 jank：`_parse_channel` 认不出 silver
    （3bc54e8 起自定义渠道只走 AI 判），整轮落到 `_revise`，而它的模板只写着
    「skill 沿用原渠道，除非用户点名要换」——**一个渠道 id 都没列**，模型无从
    知道 silver 是渠道，于是沿用了账本里的 jank。改图管道不走 `_MASTER_TEMPLATE`，
    那份模板里的 silver/jank 说明它看不到。
    """

    def test_template_lists_the_custom_channels(self):
        t = direct_gen._REVISE_TEMPLATE
        for name in ("silver", "jank"):
            self.assertIn(name, t, "改图模板里没提渠道 %s" % name)

    def test_template_lists_the_fixed_and_tier_channels(self):
        t = direct_gen._REVISE_TEMPLATE
        for name in ("nai", "qwen_image_v1", "image_gen_v1", "krea2", "nffa",
                     "cunny", "miao", "hd_3_clear", "hd_3_"):
            self.assertIn(name, t, "改图模板里没提渠道 %s" % name)

    def test_template_warns_custom_channels_have_no_i2i(self):
        """jank 没有垫图骨架、silver 有——两条模板都得把这个差别说清楚。

        不写这句的后果：用户说「jank 图生图」，模型填 jank + source_image，
        代码那头当场拒收（没有骨架），白跑一轮。反过来，silver 现在**能**接参考图
        （锁构图那条），模板要是不提，模型会一直绕开它。
        """
        for name, t in (("_MASTER_TEMPLATE", direct_gen._MASTER_TEMPLATE),
                        ("_REVISE_TEMPLATE", direct_gen._REVISE_TEMPLATE)):
            with self.subTest(template=name):
                self.assertIn("文生图专用", t, name + " 没说明 jank 是文生图专用")
                self.assertIn("锁构图骨架", t, name + " 没说明 silver 有锁构图骨架")

    def test_template_still_formats(self):
        """加了清单别把 `.format` 的花括号写坏（模板里 JSON 示例是转义过的）。"""
        out = direct_gen._REVISE_TEMPLATE.format(
            escape="", search="", anchor_note="n", last_skill="jank",
            last_prompt="p", recent="", lang="l",
            text="silver 生成")
        self.assertIn("silver", out)

    def test_real_portrait_rules_live_in_both_templates(self):
        """写实人像写法 2026-10-23 起是**通用方法**，不再按渠道附加。

        用户判定：「qwen的人像规范其实完全可以直接加到我们的怎么写提示词
        里面，这个本身就是一个通用的方法」。所以它从 `_QWEN_REAL_GUIDE`
        （点名 qwen 才拼进 `chan_hint`）改成正文的一节，主模板与改图模板
        共用同一份 `_REAL_PORTRAIT_RULES`。

        写实本来就与渠道无关：silver / nai / hd_3 系同样出真人，那套渠道原先
        一个字都读不到，只有点名 qwen 才给——这才是要提升成通用规则的原因。
        """
        for name in ("_MASTER_TEMPLATE", "_REVISE_TEMPLATE"):
            with self.subTest(template=name):
                t = getattr(direct_gen, name)
                for word in ("照片感从哪来", "soft key light from the window",
                             "sheer white stockings", "fabric texture"):
                    self.assertIn(word, t)

    def test_qwen_only_guide_is_cleaned_out(self):
        """旧三件套必须清干净，留着就是双份维护 + 点名 qwen 多读 1000 字。"""
        for name in ("_QWEN_REAL_GUIDE", "_QWEN_WORD_RE", "_qwen_real_guide"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(direct_gen, name))

    def test_quoted_image_keeps_its_own_channel(self):
        """2026-11-25 用户拍板：引用图 + 没点名渠道 = 用那张图自己的渠道。

        旧文案「没点名就别填 skill，系统自己挑默认」会让模型一律留空，
        代码随即回落到 silver（_FALLBACK_SKILL）——引用 anima 线条的图改
        衣服也跑成 silver。这条铁律把口径翻过来。
        """
        t = direct_gen._REVISE_TEMPLATE
        for word in ("引用图 = 用那张图自己的渠道",
                     "必须填原渠道",
                     "不许换成 qwen",
                     "只有用户原话真的点名了别家渠道才换"):
            with self.subTest(word=word):
                self.assertIn(word, t)
        self.assertNotIn("用户没点名渠道时就别填 skill", t)

    def test_single_image_edit_is_not_comic(self):
        """「继续出图 / 换衣服」只改一张，绝不落 silver 漫画。

        漫画分支原先只写「要漫画 / 多图 / N 张才走」，模型看到「出图」
        就往那条路上跑，`_comic_style` 没点名 anima多图就落 silver 漫画。
        """
        t = direct_gen._REVISE_TEMPLATE
        for word in ("只有用户原话明说「漫画 / 连环画 / 四格 / 多格 / 条漫 / 分镜」",
                     "「继续出图 / 再出一张 / 接着画 / 换成白色毛衣 / 改个衣服」都不是漫画指令",
                     "没明说漫画就绝不走 generate_comic"):
            with self.subTest(word=word):
                self.assertIn(word, t)

    def test_no_i2i_skeleton_keeps_original_channel(self):
        """原渠道没有 i2i 骨架时不垫图、按原渠道改词重画，不换 qwen。

        2026-10-17 定的「图生图就走 qwen」被 2026-11-25 的「原渠道优先」
        取代：用户引用 anima 线条的图说「换白色毛衣」， expects anima-line
        改词重画，而不是 qwen 垫图。2026-12-06 起再收紧一层：渠道是被引用
        那张的原渠道（硬规矩），代码兜底也一并硬沿用。
        """
        t = direct_gen._REVISE_TEMPLATE
        for word in ("渠道一律是被引用那张的原渠道",
                     "不许换成 qwen",
                     "原渠道查不到（不是自家图）才留空走默认",
                     "`skill` 沿用原渠道"):
            with self.subTest(word=word):
                self.assertIn(word, t)
        self.assertNotIn("原渠道没有 i2i 骨架或查不到原渠道时填", t)


class Qwen30ChannelTest(unittest.TestCase):
    """`qwen30` 已于 2026-11-18 对外下架（能力并进默认 qwen_image_v1）。

    ⚠️ 只读文件，不出图。下面三条钉的是「下架后的兼容口径」：旧点名词仍要
    被代码吃掉、不能漏进提示词，但渠道统一落 `qwen_image_v1`，且不再出现在
    可出图清单 / 图生图白名单里。
    """

    def _load(self, name):
        with open("skills/qwen30/" + name, encoding="utf-8") as f:
            return json.loads(f.read().replace("__SEED__", "1"))

    def _steps(self, wf):
        return [n["inputs"]["steps"] for n in wf.values()
                if "steps" in (n.get("inputs") or {})]

    def test_both_workflows_are_30_steps(self):
        for name in ("workflow.json", "workflow_i2i.json"):
            with self.subTest(workflow=name):
                self.assertEqual(self._steps(self._load(name)), [30])

    def test_i2i_keeps_the_qwen_edit_shape(self):
        """图生图骨架是 qwen 那条**手写**编辑路：denoise 写死 1、resolution 1024。

        `denoise` 一旦可调就不是「只改一处、其余原样」了，别顺手改成 0.6
        （那是动漫档那 12 份垫图重绘的参数）。
        """
        wf = self._load("workflow_i2i.json")
        ks = [n["inputs"] for n in wf.values() if n["class_type"] == "KSampler"]
        self.assertEqual([(k["denoise"], k["cfg"], k["sampler_name"],
                           k["scheduler"]) for k in ks],
                         [(1, 1.0, "euler", "simple")])
        enc = [n["inputs"] for n in wf.values()
               if n["class_type"] == "TextEncodeQwenImage21"]
        self.assertEqual([e["resolution"] for e in enc], [1024])
        self.assertTrue(enc[0]["images.image_1"], "缺源图输入，不是图生图骨架")

    def test_base_model_is_uc(self):
        # 2026-10-24 用户拍板「全部换成 UC」→ 跟其余 qwen 系统一（不是官方版）。
        for name in ("workflow.json", "workflow_i2i.json"):
            wf = self._load(name)
            unet = [n["inputs"]["unet_name"] for n in wf.values()
                    if n["class_type"] == "UnetLoaderGGUF"]
            self.assertEqual(unet, ["qwen-image-2.1-UC-Q4_K_M.gguf"])

    def test_i2i_is_not_whitelisted(self):
        """2026-11-18 qwen30 下架：不在 `_I2I_SKILLS`，旧词映射到默认 qwen。"""
        self.assertNotIn("qwen30", gi._I2I_SKILLS)
        self.assertEqual(direct_gen._FIXED_CHAN_MAP.get("qwen30步"),
                         "qwen_image_v1")

    def test_channel_is_no_longer_allowed(self):
        self.assertNotIn("qwen30", direct_gen._allowed_skills())
        # 旧点名词仍要能被吃掉（不然「qwen30步」会漏进提示词），但落默认渠道。
        self.assertEqual(_pc("qwen30步 一只猫")[0], "qwen_image_v1")

    def test_both_templates_mention_the_delisting(self):
        """两份模板都写明「qwen30 已下架」——模型才不会把它当可用渠道。"""
        for name in ("_MASTER_TEMPLATE", "_REVISE_TEMPLATE"):
            with self.subTest(template=name):
                self.assertIn("qwen30", getattr(direct_gen, name))


class MossPlainChannelTest(unittest.TestCase):
    """2026-10-23 用户拍板：moss 不再附刻字规范，走**普通生图路线**。

    原话：「moss的刻字规范去掉吧，moss走普通的生图路线即可，我要跑moss的漫画，
    我会自己单独走漫画台的。」——跑 moss 漫画走 `/moss` 页面（`moss_bot` 那条
    独立流程），跟 QQ 这条直达管道不是一回事，不该为它在这份共享模板里养 541 字。

    原来那份规范（逐列编号 / Column N / 字号层级 / 贴纸面透视）的正本留在
    `skills/moss50/skill.md` 里，走 skill 的路径照样读得到。
    """

    GONE = ("文字布局是最高优先级", "Column 1", "逐条列出每一列", "楷书")

    def _content(self, skill, text="画个女孩"):
        seen = {}

        def fake_ask(content):
            seen["c"] = content
            return {"tool": "generate_image", "prompt": "x", "skill": "silver"}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask):
            direct_gen._translate(text, [], skill=skill)
        return seen["c"]

    def test_moss_turns_get_the_plain_prompt(self):
        """moss 走普通模板：点名只加「本轮用这个渠道」那一句。

        2026-10-28 晚起只剩 `moss-qunyou` 一条（25 步）；`moss` 是老喊法（归一后
        也是它），一起钉住，避免哪天有人又把排版规范塞回模板。
        """
        for skill in ("moss", "moss50"):
            content = self._content(skill, "moss 画个招牌")
            for word in self.GONE:
                with self.subTest(skill=skill, word=word):
                    self.assertNotIn(word, content)

    def test_old_guide_constant_is_gone(self):
        """留着常量就是双份维护，而且哪天又会被谁接回 hint 里。"""
        self.assertFalse(hasattr(direct_gen, "_MOSS_TEXT_GUIDE"))

    def test_skill_md_keeps_the_column_layout(self):
        """代码里那份 2026-10-23 已删，skill.md 成了这套写法的**唯一正本**。

        2026-10-18 起 moss 分两条，正本在慢速档 `skills/moss50/`
        （4 步那条只写了「同这套」并指过去）。2026-10-20 慢速档由 45 步提到
        50 步并改名 `moss50`。
        """
        with open("skills/moss50/skill.md", encoding="utf-8") as f:
            md = f.read()
        for word in ("逐列编号", "Column 1", "楷书", "透视", "1024×1024"):
            with self.subTest(word=word):
                self.assertIn(word, md)

    def test_tool_prompt_param_no_longer_carries_moss_rules(self):
        """2026-12-03 用户拍板：moss 的专属说明从工具描述里整段删除。

        原话「moss 系列不需要额外强调，多此一举，用户有什么需求会自己说的」。
        moss 渠道本身仍在 Available Skills 里，AI 知道有这个渠道；排版细则
        （气泡 / Layout JSON）由漫画台 `moss_comic.py` 自动注入 `SKILL.comic.md`，
        不靠这份共享模板。这里钉住「别再塞回来」。
        """
        desc = gi.tool["parameters"]["properties"]["prompt"]["description"]
        for word in ("Layout JSON", "双引号", "招牌"):
            with self.subTest(word=word):
                self.assertNotIn(word, desc)


class WorkflowParamsTest(unittest.TestCase):
    """钉死 sd 新参数与 cunny 工作流结构（2026-10-05 用户拍板）。"""

    def test_sd_adopted_mimoi_series_params(self):
        # sd（image_gen_v1）换成截图（妹妹系列）那套：cfg3 / euler+karras /
        # hires 开；LoRA 三连原本就有，不动。
        #
        # 2026-10-09：底图 544×960 → 720×1280、hires 1080×1920 → 1440×2560
        # （hires_denoise 0.4 → 0.55）、末尾放大 4x → 2x。理由见
        # skills/image_gen_v1/skill.md 的「2026-10-09：底图 / hires / 放大一起改」。
        import json
        with open("skills/image_gen_v1/workflow.json", encoding="utf-8") as f:
            wf = json.loads(f.read().replace("__SEED__", "1"))
        bp = wf["53"]["inputs"]
        self.assertEqual((bp["width"], bp["height"]), (720, 1280))
        self.assertEqual(bp["cfg"], 3)
        self.assertEqual(bp["scheduler"], "karras")
        self.assertTrue(bp["enable_hires"])
        self.assertEqual((bp["hires_width"], bp["hires_height"]), (1440, 2560))
        self.assertEqual(bp["hires_denoise"], 0.55)
        # 底图与 hires 的宽高比必须一致：节点内部是
        # common_upscale(samples, width, height, "lanczos", "disabled")，
        # 直接拉伸到指定尺寸、不裁切 —— 比例不一致画面就会被压扁。
        self.assertAlmostEqual(bp["width"] / bp["height"],
                               bp["hires_width"] / bp["hires_height"], places=3)
        # 末尾放大 2026-10-09 从 4x 降回 2x：4x 会把最终尺寸顶到
        # 腾讯 32 MiB 上传上限附近，真实细节反而被锁死。
        self.assertEqual(wf["200"]["inputs"]["model_name"],
                         "2x_Ani4Kv2_G6i2_Compact_107500.pth")
        self.assertEqual(bp["upscale_model"], ["200", 0])
        # LoRA 三连还在（contrast/saturation/outline，负强度）
        loras = [wf[k]["inputs"] for k in ("101", "102", "103")]
        self.assertTrue(all(x["strength_model"] < 0 for x in loras))

    def test_cunny_workflow_structure(self):
        # cunny = cunnyfuncky 的 API 化：两段 KSampler + 分块超分链，
        # 两个采样器都要有 __SEED__（全局替换后同种子，两段确定成对）。
        import json
        with open("skills/cunny/workflow.json", encoding="utf-8") as f:
            wf = json.load(f)
        types = [n["class_type"] for n in wf.values()]
        for t in ("ImageTile+", "easy hiresFix", "ImageUntile+",
                  "VAEEncodeTiled", "VAEDecodeTiled"):
            self.assertIn(t, types)
        loras = [n["inputs"] for n in wf.values()
                 if n["class_type"] == "LoraLoader"]
        self.assertEqual(len(loras), 3)
        self.assertTrue(all(x["strength_model"] < 0 for x in loras))
        ks = [n["inputs"] for n in wf.values() if n["class_type"] == "KSampler"]
        self.assertEqual(len(ks), 2)
        self.assertTrue(all(k["seed"] == "__SEED__" for k in ks))
        self.assertEqual((ks[0]["steps"], ks[0]["cfg"], ks[0]["denoise"]),
                         (45, 4.97, 1.0))
        self.assertEqual((ks[1]["steps"], ks[1]["denoise"]), (20, 0.35))

    def test_cunny_build_t2i_fills_placeholders(self):
        # 占位符机制对 cunny 生效：提示词进得去、种子替换成裸数字
        import json
        out = gi.build_t2i_workflow("cunny", "1girl, test", 424242)
        self.assertIsNotNone(out)
        text = out if isinstance(out, str) else json.dumps(out)
        self.assertIn("1girl, test", text)
        self.assertNotIn("__SEED__", text)
        self.assertNotIn("__MULTI_PROMPTS__", text)
        wf = out if isinstance(out, dict) else json.loads(out)
        self.assertTrue(all(k["seed"] == 424242 for k in
                            [n["inputs"] for n in wf.values()
                             if n["class_type"] == "KSampler"]))

    def test_miao_workflow_structure(self):
        # miao = miao.json 的 API 化：**没有 KSampler**，采样在自定义节点
        # BatchPromptImageGenerator 里 —— 提示词从它的 multi_prompts 槽进，
        # 上游是 PrimitiveStringMultiline 的 value（**不是** CLIPTextEncode.text）。
        # 画布上那个死节点 EnvString（读 DEEPSEEK_API_KEY）按用户拍板剔掉了。
        import json
        with open("skills/miao/workflow.json", encoding="utf-8") as f:
            raw = f.read()
        wf = json.loads(raw.replace("__SEED__", "1"))
        types = [n["class_type"] for n in wf.values()]
        self.assertNotIn("KSampler", types)          # 这份骨架本来就没有
        self.assertNotIn("EnvString", types)         # 死节点已剔
        self.assertIn("BatchPromptImageGenerator", types)
        self.assertIn("ImageUpscaleWithModel", types)   # 2x 超分

        gen = [n["inputs"] for n in wf.values()
               if n["class_type"] == "BatchPromptImageGenerator"][0]
        self.assertEqual((gen["width"], gen["height"]), (1024, 1536))
        self.assertEqual((gen["steps"], gen["cfg"]), (45, 6))
        self.assertEqual((gen["sampler_name"], gen["scheduler"]),
                         ("dpmpp_2m", "karras"))
        self.assertEqual(gen["seed"], 1)
        # 种子在文件里是**裸占位符**（不是合法 JSON），靠替换才成立
        self.assertIn('"seed": __SEED__', raw)

        src = wf[str(gen["multi_prompts"][0])]
        self.assertEqual(src["class_type"], "PrimitiveStringMultiline")
        self.assertEqual(src["inputs"]["value"], "__MULTI_PROMPTS__")

        ckpt = [n["inputs"]["ckpt_name"] for n in wf.values()
                if n["class_type"] == "CheckpointLoaderSimple"][0]
        self.assertEqual(ckpt, "miaomiaoRealskin_epsV13.safetensors")
        loras = {n["inputs"]["lora_name"]: n["inputs"]["strength_model"]
                 for n in wf.values() if n["class_type"] == "LoraLoader"}
        self.assertEqual(len(loras), 3)
        self.assertEqual(loras["add_contrast_XL.safetensors"], -1)
        self.assertEqual(loras["add_saturation_XL.safetensors"], 0.2)
        self.assertEqual(loras["facial expression style v2.1.safetensors"], 0.8)

    def test_miao_build_t2i_fills_placeholders(self):
        # 占位符机制对 miao 也生效（钉的是「没有 KSampler 的渠道照样能跑」）：
        # 提示词进 PrimitiveStringMultiline.value，种子替换成裸数字。
        import json
        out = gi.build_t2i_workflow("miao", "1girl, test", 424242)
        self.assertIsNotNone(out)
        text = out if isinstance(out, str) else json.dumps(out)
        self.assertIn("1girl, test", text)
        self.assertNotIn("__SEED__", text)
        self.assertNotIn("__MULTI_PROMPTS__", text)
        wf = out if isinstance(out, dict) else json.loads(out)
        gen = [n["inputs"] for n in wf.values()
               if n["class_type"] == "BatchPromptImageGenerator"][0]
        self.assertEqual(gen["seed"], 424242)


class SearchHookTest(unittest.TestCase):
    """前置搜索钩子（`.env DIRECT_SEARCH`）。

    契约：搜索 Agent **只负责查资料**，拿回来的资料塞进转译 prompt；
    查不到 / 炸了 / 关掉了 → 模板里那一格留空，**照老路走，不连累生图**。

    用户对这块的定位说得极死：「唯一任务就是搜索」。所以这里同时钉住
    **传给搜索 Agent 的只有用户这一轮的原话**——不许夹带历史、不许夹带渠道词。

    2026-10-06 用户拍板「全部流程默认先走一遍搜索 Agent」之后，搜索从
    `_translate` 内部提到了 `decide()` 入口（`_prefetch_search`）。所以这里
    分两段钉：① `_prefetch_search` 本身的行为；② `_translate` / `_revise`
    拿到 doc 后有没有正确塞进模板。

    2026-11-02 用户拍板拆掉「代码定点抽取作前置」——`extract()` 不再参与，
    完整原话直接交给搜索 Agent。所以这一类用例现在还要钉一条**反向守卫**：
    代码不许在交给模型之前先替它查一遍、也不许把结论塞给它。
    """

    def setUp(self):
        p = mock.patch.object(direct_gen, "SEARCH_ENABLED", True)
        p.start()
        self.addCleanup(p.stop)

    def _prefetch(self, doc="", boom=False, text="画个胡桃"):
        """跑一次 `_prefetch_search`，返回 (返回的资料包, 搜索 mock)。

        ⚠️ `search_agent.search` 必须 mock —— 它走 LLM，用例里绝不出网。
        """
        from app.features.chat import search_agent

        def fake(need):
            if boom:
                raise RuntimeError("搜索炸了")
            return doc

        sp = mock.patch.object(search_agent, "search", side_effect=fake)
        m_search = sp.start()
        self.addCleanup(sp.stop)
        return direct_gen._prefetch_search(text), m_search

    def _translate(self, doc="", text="画个胡桃"):
        """跑一次 _translate，返回喂给转译 LLM 的 prompt。"""
        with mock.patch.object(
                direct_gen.llm, "call_llm",
                return_value='{"skill": "hd_3_clear", "prompt": "hu tao"}') as m_llm:
            direct_gen._translate(text, [], doc=doc)
        return m_llm.call_args[0][0][0]["content"]

    def test_doc_is_injected_into_the_prompt(self):
        doc, m_search = self._prefetch("角色：胡桃 → hu_tao_(genshin_impact)（原神）")
        m_search.assert_called_once()
        prompt = self._translate(doc=doc)
        self.assertIn("【标签库资料】", prompt)
        self.assertIn("hu_tao_(genshin_impact)", prompt)

    def test_empty_doc_leaves_no_section(self):
        self.assertNotIn("【标签库资料】", self._translate(doc=""))

    def test_search_failure_does_not_break_translation(self):
        doc, _ = self._prefetch(boom=True)
        self.assertEqual(doc, "")
        prompt = self._translate(doc=doc)
        self.assertNotIn("【标签库资料】", prompt)
        self.assertIn("【用户】", prompt)      # 模板照常渲染

    def test_only_the_raw_need_is_passed(self):
        """搜索 Agent 不吃历史、不吃渠道词——只拿用户原话。"""
        _, m_search = self._prefetch("资料", text="画个胡桃")
        self.assertEqual(m_search.call_args[0][0], "画个胡桃")

    def test_full_question_is_passed_verbatim(self):
        """2026-11-02：**整句原话**进，不裁剪、不改写、不摘要。"""
        need = "画个原神里的绫华，左眼有泪痣，穿白色连衣裙在雨里撑黑伞，站街边"
        _, m_search = self._prefetch("资料", text=need)
        self.assertEqual(m_search.call_args[0][0], need)

    def test_code_extraction_does_not_run_before_the_agent(self):
        """反向守卫：交给模型之前，代码不许先替它扫一遍库。

        用户 2026-11-02 原话「人工干预没有意义」——代码扫漏的词，模型看到
        「已查过」就不会补，反而比不查更差。所以 `extract()` 在这一层必须
        一次都不被调用。
        """
        from app.tools.normal import search_tags

        with mock.patch.object(search_tags, "extract",
                               side_effect=AssertionError("代码又抢着查了")) as m_ext:
            doc, _ = self._prefetch("资料", text="画个胡桃")
        m_ext.assert_not_called()
        self.assertEqual(doc, "资料")

    def test_agent_answer_is_trimmed_on_both_ends(self):
        doc, _ = self._prefetch("  资料X \n")
        self.assertEqual(doc, "资料X")

    def test_disabled_flag_skips_search_entirely(self):
        with mock.patch.object(direct_gen, "SEARCH_ENABLED", False):
            from app.features.chat import search_agent
            with mock.patch.object(search_agent, "search") as m_search:
                out = direct_gen._prefetch_search("画个胡桃")
        m_search.assert_not_called()
        self.assertEqual(out, "")

    def test_empty_text_skips_search(self):
        _, m_search = self._prefetch("资料", text="   ")
        m_search.assert_not_called()

    def test_doc_is_capped_at_two_thousand(self):
        out, _ = self._prefetch("甲" * 5000)
        self.assertLessEqual(len(out), direct_gen.DOC_MAX_CHARS + 1)
        self.assertEqual(direct_gen.DOC_MAX_CHARS, 2000)
        self.assertTrue(out.endswith("…"))

    def test_short_doc_is_not_touched(self):
        out, _ = self._prefetch("乙" * 1999)
        self.assertEqual(len(out), 1999)
        self.assertNotIn("…", out)

    def test_template_still_renders_without_search(self):
        """老路必须原样能跑：没有 search 槽的调用方不该炸。"""
        out = direct_gen._MASTER_TEMPLATE.format(
            recent="", text="t", chan_hint="", search="",
            last_job="（无）", role_block="")
        self.assertIn("【用户】", out)


class DocSingleSourceTest(unittest.TestCase):
    """资料只有**一个来源**：搜索 Agent。

    2026-11-02 之前是「代码定点抽取 + Agent 补漏」两段拼接，那天整段拆掉了
    （用户原话「人工干预没有意义」）。这里钉住拼接逻辑确实没了：`extract()`
    的结果不会再出现在资料里，也不可能再抢在 Agent 前面。
    """

    def setUp(self):
        p = mock.patch.object(direct_gen, "SEARCH_ENABLED", True)
        p.start()
        self.addCleanup(p.stop)

    def test_extract_output_never_reaches_the_doc(self):
        from app.features.chat import search_agent
        from app.tools.normal import search_tags

        with mock.patch.object(
                search_tags, "extract",
                return_value={"doc": "【定点】连衣裙 → dress", "hint": "h",
                              "confirmed": [], "ambiguous": []}):
            with mock.patch.object(search_agent, "search",
                                   return_value="【Agent】泳装 → swimsuit"):
                out = direct_gen._prefetch_search("画个胡桃")
        self.assertEqual(out, "【Agent】泳装 → swimsuit")
        self.assertNotIn("连衣裙", out)

    def test_empty_agent_answer_gives_empty_doc(self):
        from app.features.chat import search_agent
        with mock.patch.object(search_agent, "search", return_value=""):
            self.assertEqual(direct_gen._prefetch_search("画个胡桃"), "")

    def test_total_length_is_capped(self):
        from app.features.chat import search_agent
        with mock.patch.object(search_agent, "search",
                               return_value="乙" * 5000):
            out = direct_gen._prefetch_search("画个胡桃")
        self.assertLessEqual(len(out), direct_gen.DOC_MAX_CHARS + 1)


class DecidePrefetchTest(unittest.TestCase):
    """`decide()` 入口统一算一次搜索，并把 doc 传给下游（2026-10-06 拍板）。

    这一条钉的是**「全部流程默认走」到底有没有落到代码上**：搜索不再是
    `_translate` 的私事，而是 decide 算好往下发。
    """

    def test_decide_prefetches_once_and_passes_doc_down(self):
        with mock.patch.object(direct_gen, "_prefetch_search",
                               return_value="资料X") as m_pre:
            with mock.patch.object(direct_gen, "_translate",
                                   return_value={"skill": "hd_3_clear",
                                                 "prompt": "p"}) as m_tr:
                with mock.patch.object(direct_gen, "_enqueue",
                                       return_value="ok"):
                    with mock.patch.object(direct_gen, "_remember_job"):
                        direct_gen.decide("大大怪 画个胡桃", [], False,
                                          at_me=True)
        m_pre.assert_called_once()
        self.assertEqual(m_tr.call_args[1].get("doc"), "资料X")


class ReviseSearchTest(unittest.TestCase):
    """改图管道 `_revise` 也要吃前置搜索的资料。

    2026-10-06 查真机日志发现的缺口：`_revise` 走 `app.integrations.vision.describe()`，
    **根本不经过 `_translate`**，所以群里最常见的「图生图，角色换XX」
    从来没走过搜索（芽衣 / 琪亚娜 / 伊洛玛丽三轮日志里零文本 LLM 调用）。
    """

    def _run_revise(self, **kw):
        """跑一次 _revise，返回它喂给识图模型的 prompt。"""
        seen = {}

        def fake_describe(url, prompt=None):
            seen["prompt"] = prompt or ""
            return '{"skill": "hd_3_clear", "prompt": "raiden mei, 1girl"}'

        with mock.patch("app.integrations.vision.describe", side_effect=fake_describe):
            with mock.patch.object(direct_gen, "_enqueue", return_value="ok"):
                with mock.patch.object(direct_gen, "_remember_job"):
                    direct_gen._revise("角色换芽衣", ["http://x/1.png"], [],
                                       channel="hd_3_clear", **kw)
        return seen.get("prompt", "")

    def test_revise_injects_doc(self):
        prompt = self._run_revise(doc="角色：芽衣 → raiden_mei（崩坏3）")
        self.assertIn("【标签库资料】", prompt)
        self.assertIn("raiden_mei", prompt)

    def test_revise_without_doc_leaves_no_section(self):
        prompt = self._run_revise()
        self.assertNotIn("【标签库资料】", prompt)


class ReviseQuoteOwnerTest(unittest.TestCase):
    """改图基底判据只有一条：被引消息是不是机器人自己发的（2026-12-06）。

    怀远 1486431795 实录两单：引用**自己发的图** + 需求，被引正文只剩
    「（图片）」、账本查不到，旧判据（私聊 + 占位）把它误认成「自家回执」，
    于是拿本会话上一单的提示词顶上 → 模型照上一单（吃汉堡）加词重跑。
    现在只认 QQ 层按被引消息 sender QQ 号判好的事实（`quoted_from_bot`）。
    """

    LAST = {"skill": "anima-real", "prompt": "burger, 1girl, eating"}

    def _revise_prompt(self, quoted="（图片）", from_bot=False, own_images=()):
        seen = {}

        def fake_llm(messages, **kw):
            seen["prompt"] = messages[0]["content"][0]["text"]
            return '{"skill": "anima-real", "prompt": "1girl, new"}'

        with mock.patch("app.integrations.llm.call_llm", side_effect=fake_llm), \
             mock.patch("app.config.provider_vision", return_value=True), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="private_1486431795"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=quoted), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_from_bot",
                               return_value=from_bot), \
             mock.patch.object(direct_gen.qq_api, "current_own_images",
                               return_value=list(own_images)), \
             mock.patch.object(direct_gen, "_last_job",
                               return_value=dict(self.LAST)), \
             mock.patch.object(direct_gen.image_log, "find_tags",
                               return_value=[]), \
             mock.patch.object(direct_gen, "_enqueue",
                               return_value="ok") as m_gen, \
             mock.patch.object(direct_gen, "_remember_job"):
            direct_gen._revise("krea2 闪亮，画这张", ["http://x/1.png"], [])
        return seen.get("prompt", ""), m_gen

    def test_own_image_quote_never_borrows_last_job(self):
        # 引用的是用户自己的图（sender 不是机器人）→ 照画面重写，上一单的词
        # 一个字都不许进模板。
        prompt, m_gen = self._revise_prompt(quoted="（图片）", from_bot=False)
        self.assertNotIn("burger", prompt)
        m_gen.assert_called_once()

    def test_bot_image_quote_still_falls_back_to_last_job(self):
        # 引用的确实是机器人发的图，只是编号没读回来 → 仍允许拿上一张顶。
        prompt, _ = self._revise_prompt(quoted="（图片）", from_bot=True)
        self.assertIn("burger", prompt)

    def test_own_image_wins_even_if_quote_is_from_bot(self):
        # 引用机器人一条文字、另发一张自己的图：图是他的，就按他的图走。
        prompt, _ = self._revise_prompt(
            quoted="（图片）", from_bot=True, own_images=["http://x/2.png"])
        self.assertNotIn("burger", prompt)


class DirectRatioTest(unittest.TestCase):
    """QQ 直达生图自然语言比例（2026-12-22）：横屏/16:9 要透传给生成器。"""

    def _decide_ratio(self, text):
        seen = {}

        def fake_enqueue(*args, **kw):
            seen.update(kw)
            return "ok"

        with mock.patch.object(direct_gen, "_prefetch_search", return_value=""), \
                mock.patch.object(direct_gen, "_translate",
                                  return_value={"skill": "silver",
                                                "prompt": "a cat"}), \
                mock.patch.object(direct_gen, "_enqueue",
                                  side_effect=fake_enqueue), \
                mock.patch.object(direct_gen, "_remember_job"):
            direct_gen.decide(text, [], False, at_me=True)
        return seen.get("ratio")

    def test_landscape_word_sets_16_9(self):
        self.assertEqual(self._decide_ratio("横屏画只猫"), "16:9")

    def test_explicit_ratio_wins(self):
        self.assertEqual(self._decide_ratio("画只猫 4:5"), "4:5")

    def test_no_ratio_stays_none(self):
        self.assertIsNone(self._decide_ratio("画只猫"))

    def test_revise_carries_ratio_to_enqueue(self):
        seen = {}
        with mock.patch("app.integrations.vision.describe",
                        return_value='{"skill": "silver", "prompt": "a cat"}'), \
                mock.patch.object(direct_gen, "_enqueue",
                                  side_effect=lambda *a, **k: seen.update(k) or "ok"), \
                mock.patch.object(direct_gen, "_remember_job"):
            direct_gen._revise("横屏改红", ["http://x/1.png"], [], ratio="16:9")
        self.assertEqual(seen.get("ratio"), "16:9")


if __name__ == "__main__":
    unittest.main()



class BooruOrderTest(unittest.TestCase):
    """2026-10-23 按 booru 社群规范重排（用户拍板：「我们按照社区的来吧」）。

    旧版「画面六层」是画风 → 角色 → 服饰 → 动作 → 光线 → 场景，和 booru 系
    模型的通行读取顺序冲突：画师串占了第 1 位（最贵的位置），而且**完全没有
    质量词位和人数位**。人数尤其致命——两张图只差一个 `2girls`，漏写就画成
    一个人。这份用例钉住重排后的四件东西，别再退回去。
    """

    @staticmethod
    def _t():
        return direct_gen._MASTER_TEMPLATE

    def test_four_segments_are_all_present(self):
        """2026-12-14：八位 tag 顺序表换成四段（骨架句 / 属性锚 / 镜头与光）。

        用户拍板原话：「我们给了这么多的例子其实效果不大，反而因为白熊效应
        污染大模型」。同日三渠道实测（krea2-asianmix / anima-real /
        image_gen_v1）都是 tag 堆在关系上崩、自然语言锁不住属性，混合式两头都占。
        """
        t = self._t()
        for seg in ("骨架句", "属性锚", "镜头与光", "顺序就是权重"):
            with self.subTest(seg=seg):
                self.assertIn(seg, t)

    def test_quality_tags_are_gone_and_left_to_the_workflow(self):
        """质量词不再由模型写。

        实测：`masterpiece, best quality, score_7, absurdres` 全部去掉后画质不掉，
        J 组（image_gen_v1 清空 base_prompt）与 H/I 同档，所以这串只留给渠道
        工作流内置，模板里不再教模型去写。
        """
        t = self._t()
        self.assertNotIn("score_7", t)
        # masterpiece 只以「负面词」身份出现在照片感规则里（别写它），
        # 不允许以成品串形式出现，那才是教模型开头堆质量词。
        self.assertNotIn("masterpiece, best quality", t)
        # 这句口径留在网页端轻模板里；QQ 主模板整段不提质量词。
        self.assertIn("质量词和负面词由渠道工作流内置",
                      direct_gen._WEB_TEMPLATE)
        # 旧八位表的表头必须消失，否则模型又按 tag 顺序写
        self.assertNotIn("| 位 | 放什么 |", t)

    def test_population_slot_is_mandatory(self):
        t = self._t()
        self.assertIn("每轮必写", t)
        self.assertIn("1girl, solo", t)
        self.assertIn("2girls", t)

    def test_no_mosaic_words_in_positive_prompt(self):
        """2026-11-22：正向里不写打码/审查类词，否则模型真画出马赛克。

        写法是陈述后果 + 给替代动作，不列具体英文 tag——列了等于把词喂给模型照抄
        （粉色大象）。agents/qq/prompt.md 那份人设也要同步，别两处打架。
        """
        t = self._t()
        self.assertIn("打码、审查遮挡、马赛克化", t)
        self.assertIn("模型会真在图上糊一块或加遮挡条", t)
        self.assertIn("这类词和它们的否定式一个都不写", t)
        # 不列举英文 tag：列出来模型反而照抄进正向
        for tag in ("no mosaic", "no censoring", "uncensored", "pixelated"):
            self.assertNotIn(tag, t)
        # 人设那份同步（agents/ 被 .gitignore，换机器可能没有这份文件，
        # 存在才查；真正生效的是上面的 _MASTER_TEMPLATE）
        import os
        persona = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "agents", "qq", "prompt.md")
        if os.path.isfile(persona):
            with open(persona, encoding="utf-8") as f:
                body = f.read()
            self.assertIn("打码", body)
            self.assertIn("马赛克", body)
            self.assertIn("否定式", body)

    def test_no_worked_examples(self):
        """2026-12-14 用户拍板：示例全删。

        原话「我们给了这么多的例子其实效果不大，反而因为白熊效应污染大模型」。
        现在只留「骨架句 / 属性锚 / 镜头与光」三段规则加一句混合原则，
        不再给成品串——给了模型就照着抄那几句词。
        """
        t = self._t()
        self.assertNotIn("### 三个完整例子", t)
        self.assertNotIn("用户：画个银发女高中生", t)
        self.assertNotIn("score_7", t)

    def test_web_entry_directions_are_listed_and_never_invented(self):
        """2026-12-14 用户拍板：告诉用户「发什么指令能触发」就够，链接仍由代码填。

        `friend_site.url()` 读 `state/friend_url.txt`，Cloudflare Quick
        Tunnel 每次重启换地址——模型自己拼域名等于发死链，所以模板只教
        指令、明令禁止编链接，六条入口一条不许漏。
        """
        t = self._t()
        for page in ("预设网页", "/画廊", "/漫画台", "/工作台",
                     "/跑图台", "/换装"):
            with self.subTest(page=page):
                self.assertIn(page, t)
        self.assertIn("不许自己编域名", t)

    def test_qwen_narrowed_to_editing_or_real_photo(self):
        """2026-12-14 用户报「qwen 老是往真人方向走」：把渠道定位收窄。

        三条硬主张：① 只有「原图上编辑」或「明确要真人照片感」才选 qwen，
        二次元需求回 anima 系；② qwen 底模挂真人 LoRA 是事实，写进模板；
        ③ 照片感规则改成条件段，画风需求那一轮一条都不套。
        """
        t = self._t()
        self.assertIn("什么时候才走 Qwen", t)
        self.assertIn("底模挂的是真人 LoRA", t)
        self.assertIn("别选 qwen，回 anima 系", t)
        self.assertIn("只在这轮要真人照片感时才套", t)
        self.assertIn("先判一件事", t)

    def test_chan_hint_moved_to_the_tail(self):
        """`{chan_hint}` 原来在正文正中（2574 字处）。

        它是模板里唯一一个「点名渠道才非空」的变量，一插进去后面 2500 字全部
        掉出缓存前缀。挪到末尾后前缀到渠道表结束都能命中。
        """
        t = self._t()
        pos = t.index("{chan_hint}")
        self.assertGreater(pos, len(t) * 0.9,
                           "chan_hint 又跑到正文中间去了，缓存前缀会被它截断")

    def test_old_six_layer_and_symbols_are_gone(self):
        """旧写法与符号噪声都不许回流。"""
        t = self._t()
        self.assertNotIn("【画面六层】", t)
        self.assertNotIn("【动作别打架】", t)
        self.assertNotIn("【别反问】", t)
        self.assertEqual(t.count("**"), 0, "模板里不该再有 markdown 加粗")
        self.assertEqual(t.count("⚠"), 0, "模板里不该再有 ⚠ 标记")
        # 反向指令：只允许「别写」这类极少数（现在是 0）
        import re
        neg = re.findall(r"(不许|不要|别把|别用|别给|别写|别改|别编|不能|禁止|切勿)",
                         t)
        self.assertEqual(neg, [], "反向指令回流了：%s" % neg)

    def test_moss_text_guide_is_not_in_the_template(self):
        """moss 刻字规范 2026-10-23 用户拍板删除（刻字走漫画台）。"""
        t = self._t()
        self.assertNotIn("刻字规范", t)
        self.assertNotIn("Column 1", t)
        self.assertFalse(hasattr(direct_gen, "_MOSS_TEXT_GUIDE"))

    def test_real_portrait_rules_are_shared_not_channel_bound(self):
        """照片感规则是通用的：silver / nai 出真人也该读到，不是 qwen 专用。"""
        rules = direct_gen._REAL_PORTRAIT_RULES
        self.assertIn("照片感从哪来", rules)
        # 主模板内嵌一份（走 `+ _REAL_PORTRAIT_RULES +`），只出现一次
        self.assertEqual(direct_gen._MASTER_TEMPLATE.count("【照片感从哪来】"), 1)
        # qwen 专有的 cfg=1.0 那条不混进通用规则，收在渠道表 qwen 行
        self.assertNotIn("cfg=1.0", rules)
        self.assertIn("cfg=1.0", direct_gen._MASTER_TEMPLATE)


class PresetChannelTest(unittest.TestCase):
    """预设自带渠道（2026-10-30）。

    预设是一套**槽位号**，槽号只对当初那个模板有意义。调用方没点名渠道时
    传下来的 `skill` 是**兜底默认档**（silver，代码填的、不是用户选的）——
    拿它套 moss 的槽位，3 个 moss LoRA 会被按顺序塞进 silver 的 2 个槽，
    出一张风格全错的图（私聊 zdy-233 实录）。所以要改传 None，交给
    generate_image 用预设自己记的渠道；用户真点名了就照点名的跑。
    """

    def _run(self, skill, text):
        from unittest import mock
        seen = {}

        def fake(prompt, skill=None, **kw):
            seen["skill"] = skill
            seen["preset"] = kw.get("preset")
            return "任务已收到，开始画了"

        with mock.patch("app.tools.normal.generate_image._generate_image",
                        side_effect=fake):
            direct_gen._enqueue(skill, "1girl, solo", text)
        return seen

    def test_default_skill_yields_to_preset(self):
        got = self._run("silver", "，zdy-233，画一个双马尾黑发妹妹")
        self.assertIsNone(got["skill"])          # None = 让下游用预设渠道
        self.assertEqual(got["preset"], "zdy-233")

    def test_named_channel_wins(self):
        got = self._run("moss-qunyou", "moss zdy-233 画个妹妹")
        self.assertEqual(got["skill"], "moss-qunyou")

    def test_model_guessed_channel_yields_to_preset(self):
        """模型自己填的渠道也算「没点名」——它跟兜底档一样不是用户的选择。

        实录：`zdy-233跑一版` 模型填了 `silver-hd`，moss 的槽位被拖到 silver
        上跑。判据只看原话里有没有渠道词，不看模型填了什么。
        """
        got = self._run("silver-hd", "zdy-233跑一版")
        self.assertIsNone(got["skill"])

    def test_literal_channel_id_in_text_wins(self):
        """`silver` / `krea2-*` 是后加渠道，不在 `_named_channel` 的固定词表里。

        原话里字面出现了那个 id，同样算点名——补这条是为了不把「用 silver
        画 zdy-233」也顶成预设渠道。
        """
        got = self._run("silver", "silver zdy-233 画个妹妹")
        self.assertEqual(got["skill"], "silver")

    def test_no_preset_keeps_default(self):
        got = self._run("silver", "画一个双马尾黑发妹妹")
        self.assertEqual(got["skill"], "silver")
        self.assertIsNone(got["preset"])


class PresetWebCmdTest(unittest.TestCase):
    """`/预设网页`（2026-10-30）：群聊只给一句，私聊才给地址。

    地址是 Cloudflare Quick Tunnel 的随机域名，重启就换，所以只能是「读文件」
    而不是「记在模板里」。文件没有 = 隧道没开，照实说，绝不拿旧地址顶上。
    """

    URL = "https://calm-otter-1234.trycloudflare.com"

    def test_keyword_without_slash(self):
        # 2026-10-30 二修：关键词命中即可，不再要求斜杠 + 整句（用户口径
        # 「群友有时候会打错字，只要有预设网页即可」）。
        for t in ("/预设网页", "预设网页", "预设网页打不开", "群友页在哪",
                  "／画图网页", "这个群友网址多少"):
            self.assertTrue(direct_gen._PRESET_WEB_RE.search(t), t)

    def test_plain_chat_does_not_fire(self):
        for t in ("画个妹妹", "帮我看看这张图", "更多渠道"):
            self.assertIsNone(direct_gen._PRESET_WEB_RE.search(t), t)

    def test_private_chat_gets_the_url(self):
        from app.features.qq import friend_site
        from unittest import mock
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=("private", "2509355624")):
            text = direct_gen._preset_web_text()
        self.assertIn(self.URL, text)
        self.assertIn("验证码", text)

    def test_group_chat_withholds_the_url(self):
        from app.features.qq import friend_site
        from unittest import mock
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=("group", "1103174141")):
            text = direct_gen._preset_web_text()
        self.assertNotIn(self.URL, text)
        self.assertIn("私聊", text)

    def test_tunnel_down_says_so(self):
        from app.features.qq import friend_site
        from unittest import mock
        with mock.patch.object(friend_site, "url", return_value=""):
            text = direct_gen._preset_web_text()
        self.assertIn("没开", text)
        self.assertNotIn("https://", text)

    def test_reader_rejects_junk(self):
        """文件被手改坏时不能把垃圾地址发出去——对方只会以为页面挂了。"""
        import os
        from app.features.qq import friend_site
        p = friend_site.state_path("friend_url.txt")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        try:
            for junk in ("", "http://127.0.0.1:5175", "file:///C:/x",
                         "not a url"):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(junk)
                self.assertEqual(friend_site.url(), "", junk)
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.URL + "/\n")
            self.assertEqual(friend_site.url(), self.URL)
        finally:
            try:
                os.remove(p)
            except OSError:
                pass


class GalleryCmdTest(unittest.TestCase):
    """`/画廊`（2026-11-01）：**这条正则**必须带斜杠且顶在句首。

    和 `/预设网页` 的关键差别是触发词。那一条放宽到「关键词命中即可」，
    是因为「预设网页」是个生造组合词、日常对话撞不上；「画廊」不是——
    「这个画廊不错」「P站画廊」都会出现在群聊里，纯关键词等于每聊一次就甩
    一次链接。

    2026-11-15 补：私聊里「不打斜杠也认」是**另一条路**（`_private_entry_kw`，
    见 PrivateKeywordEntryTest），群聊仍只走这条斜杠正则——所以本类断言
    不变，只是理由从「纯关键词一律不认」收窄成「群聊不认」。
    """

    URL = "https://calm-otter-1234.trycloudflare.com"

    def _text(self, where="private"):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=(where, "2509355624")):
            return direct_gen._gallery_text()

    def test_slash_forms_hit(self):
        for t in ("/画廊", "／画廊", "/ 画廊", "/画廊 怎么进", "  /画廊"):
            self.assertTrue(direct_gen._GALLERY_RE.match(t), t)

    def test_bare_word_does_not_fire(self):
        """这条**正则**不认裸词（群聊口径）；私聊的裸词由
        `_private_entry_kw` 单独认，别混在一起测。"""
        for t in ("画廊", "这个画廊不错", "P站画廊", "画廊在哪"):
            self.assertIsNone(direct_gen._GALLERY_RE.match(t), t)

    def test_slash_must_start_the_line(self):
        """句中出现的斜杠不算指令：转发别人一句话不该触发。"""
        for t in ("你看 /画廊", "去发/画廊"):
            self.assertIsNone(direct_gen._GALLERY_RE.match(t), t)

    def test_private_chat_gets_the_gallery_url(self):
        text = self._text("private")
        # 2026-11-25 用户纠正指向：/画廊 发给**画廊**，不是新界面工作台。
        # 画廊那一侧才是预设 / 工坊 / 扮演 / 漫画台 / 小说的集合地。
        self.assertIn(self.URL + "/gallery?from=qq", text)
        self.assertNotIn("/workspace/", text, "画廊不该再指到工作台")
        self.assertIn("验证码", text)

    def test_group_chat_withholds_the_url(self):
        text = self._text("group")
        self.assertNotIn(self.URL, text)
        self.assertIn("私聊", text)

    def test_tunnel_down_says_so(self):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=""):
            text = direct_gen._gallery_text()
        self.assertIn("没开", text)
        self.assertNotIn("https://", text)

    def test_group_turn_needs_no_mention(self):
        """群里没 @ 也没喊名字，照样直出——斜杠即命令。"""
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=("group", "1103174141")), \
                mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
            out = direct_gen.decide("/画廊", [], False)
        # 群里的这句就是「教学」：2026-11-15 起不再教斜杠（群友以为 / 是可选的，
        # 五个人里没一个打对），直接告诉他私聊说「画廊」。
        self.assertEqual(out, "画廊在群友页里，网址我私聊发你——先加我好友，"
                              "私聊发「画廊」就行（不用加斜杠）。")
        m_llm.assert_not_called()

    def test_bare_word_still_goes_to_ai(self):
        """群里单说「画廊」不能被当成指令吞掉。"""
        from unittest import mock
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "", "prompt": "", '
                                            '"reply": "那个画廊啊"}'):
            out = direct_gen.decide("这个画廊不错", [], False)
        self.assertEqual(out, "那个画廊啊")

    def test_both_menus_mention_it(self):
        """不给入口就没人知道有这功能——两条说明书都得提到。"""
        self.assertIn("/画廊", direct_gen.MENU_TEXT)
        self.assertIn("/画廊", direct_gen.GUIDE_TEXT)

    def test_qq_bot_gate_lets_slash_through(self):
        """群聊闸门：带斜杠直接放行，不带就得走关键词/@。"""
        from app import qq_bot
        ev = {"user_id": "1"}
        ok, why = qq_bot._should_reply(ev, "group", "9", "/画廊", False)
        self.assertTrue(ok)
        self.assertIn("画廊", why)


class ComicStudioCmdTest(unittest.TestCase):
    """`/漫画台`（2026-11-11）：与 `/画廊` 一字不差的同口径。

    必须带斜杠且顶在句首（「漫画台」三个字日常对话撞得上）；斜杠已是门槛，
    不过 `trigger.called` 那道闸，群里也不用 @。正文 = 隧道地址 + /comic?from=qq。
    """

    URL = "https://calm-otter-1234.trycloudflare.com"

    def _text(self, where="private"):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=(where, "2509355624")):
            return direct_gen._comic_studio_text()

    def test_slash_forms_hit(self):
        for t in ("/漫画台", "／漫画台", "/ 漫画台", "/漫画台 怎么进", "  /漫画台"):
            self.assertTrue(direct_gen._COMIC_STUDIO_RE.match(t), t)

    def test_bare_word_does_not_fire(self):
        """纯「漫画台」交给 AI 正常聊天，不被吞成指令。"""
        for t in ("漫画台", "这个漫画台不错", "漫画台在哪"):
            self.assertIsNone(direct_gen._COMIC_STUDIO_RE.match(t), t)

    def test_slash_must_start_the_line(self):
        for t in ("你看 /漫画台", "去发/漫画台"):
            self.assertIsNone(direct_gen._COMIC_STUDIO_RE.match(t), t)

    def test_private_chat_gets_the_comic_url(self):
        text = self._text("private")
        # 2026-11-25 用户纠正指向：/漫画台 发给群友版漫画台，不是工作台。
        self.assertIn(self.URL + "/comic?from=qq", text)
        self.assertNotIn("/workspace/", text, "漫画台不该再指到工作台")
        self.assertIn("验证码", text)

    def test_group_chat_withholds_the_url(self):
        text = self._text("group")
        self.assertNotIn(self.URL, text)
        self.assertIn("私聊", text)

    def test_tunnel_down_says_so(self):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=""):
            text = direct_gen._comic_studio_text()
        self.assertIn("没开", text)
        self.assertNotIn("https://", text)

    def test_group_turn_needs_no_mention(self):
        """群里没 @ 也没喊名字，照样直出——斜杠即命令。"""
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=("group", "1103174141")), \
                mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
            out = direct_gen.decide("/漫画台", [], False)
        self.assertEqual(out, "漫画台在群友页里，网址我私聊发你——先加我好友，"
                              "私聊发「/漫画台」就行。")
        m_llm.assert_not_called()

    def test_both_menus_mention_it(self):
        self.assertIn("/漫画台", direct_gen.MENU_TEXT)
        self.assertIn("/漫画台", direct_gen.GUIDE_TEXT)

    def test_qq_bot_gate_lets_slash_through(self):
        """群聊闸门：带斜杠直接放行，不带就得走关键词/@。"""
        from app import qq_bot
        ev = {"user_id": "1"}
        ok, why = qq_bot._should_reply(ev, "group", "9", "/漫画台", False)
        self.assertTrue(ok)
        self.assertIn("漫画台", why)


class WorkbenchCmdTest(unittest.TestCase):
    """`/工作台`（2026-11-25 用户要求）：三个入口各指各的。

    来历：用户发现 `/画廊` 和 `/漫画台` 都被甩到 `/workspace/`（新界面），
    于是三个不同的东西指向了同一个页面。他的原话：「画廊它依旧是画廊，然后
    我们这应该是叫做斜杠工作台」——画廊是作品墙 + 各功能集合地，漫画台是
    群友版漫画台，工作台才是新界面聊天。
    """

    URL = "https://calm-otter-1234.trycloudflare.com"

    def _text(self, where="private"):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=(where, "2509355624")):
            return direct_gen._workbench_text()

    def test_slash_forms_hit(self):
        for t in ("/工作台", "／工作台", "/ 工作台", "/工作台 怎么进", "  /工作台"):
            self.assertTrue(direct_gen._WORKBENCH_RE.match(t), t)

    def test_does_not_collide_with_gallery_or_comic(self):
        """三条指令互不串台——这是本次修改的核心。"""
        for t in ("/画廊", "/漫画台"):
            self.assertIsNone(direct_gen._WORKBENCH_RE.match(t), t)
        for t in ("/工作台",):
            self.assertIsNone(direct_gen._GALLERY_RE.match(t), t)
            self.assertIsNone(direct_gen._COMIC_STUDIO_RE.match(t), t)

    def test_bare_word_does_not_fire_in_group(self):
        """群聊里「工作台」可能出现在闲话里，纯正则不认。"""
        for t in ("工作台", "这个工作台不错", "工作台在哪"):
            self.assertIsNone(direct_gen._WORKBENCH_RE.match(t), t)

    def test_private_chat_gets_the_workspace_url(self):
        text = self._text("private")
        self.assertIn(self.URL + "/workspace/?from=qq", text)
        self.assertIn("验证码", text)

    def test_group_chat_withholds_the_url(self):
        text = self._text("group")
        self.assertNotIn(self.URL, text)
        self.assertIn("私聊", text)

    def test_tunnel_down_says_so(self):
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=""):
            text = direct_gen._workbench_text()
        self.assertIn("没开", text)
        self.assertNotIn("https://", text)

    def test_private_bare_word_triggers(self):
        """私聊直接说「工作台」也认（用户 2026-11-25 明确要求）。"""
        from unittest import mock
        with mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("private", "2509355624")):
            self.assertEqual(direct_gen._private_entry_kw("工作台"), "workbench")
            self.assertEqual(direct_gen._private_entry_kw("发工作台"), "workbench")
            # 群聊仍旧不认裸词
        with mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("group", "1103174141")):
            self.assertIsNone(direct_gen._private_entry_kw("工作台"))

    def test_three_entries_point_elsewhere(self):
        """端到端：同一句话分别进 decide，拿到的是三个不同地址。"""
        from unittest import mock
        from app.features.qq import friend_site
        with mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.qq_api, "current_context",
                                  return_value=("private", "2509355624")):
            gal = direct_gen.decide("/画廊", [], False)
            com = direct_gen.decide("/漫画台", [], False)
            wrk = direct_gen.decide("/工作台", [], False)
        self.assertIn(self.URL + "/gallery?from=qq", gal)
        self.assertIn(self.URL + "/comic?from=qq", com)
        self.assertIn(self.URL + "/workspace/?from=qq", wrk)

    def test_both_menus_mention_it(self):
        self.assertIn("/工作台", direct_gen.MENU_TEXT)
        self.assertIn("/工作台", direct_gen.GUIDE_TEXT)

    def test_qq_bot_gate_lets_slash_through(self):
        from app import qq_bot
        ev = {"user_id": "1"}
        ok, why = qq_bot._should_reply(ev, "group", "9", "/工作台", False)
        self.assertTrue(ok)
        self.assertIn("工作台", why)


class QuotedPresetTest(unittest.TestCase):
    """引用图 + `zdy-` 预设 = 照这张的味道、用这套 LoRA 画一张新的（2026-10-30）。

    233 粉丝群实录：引用一张图 + 「zdy-233」，机器人只回了一段反推提示词，
    一张图没出。原因是这一轮落进了改图管道 `_revise`——那边把「图 + 一句话」
    当修改请求交给模型，而 `zdy-233` 对模型只是个陌生词，它就只读图回文本。
    判据是**去掉令牌后剩下的字数**：≤4 个字算「只说预设」，直接按预设出图；
    带明确改图要求（「把衣服改成红色」）的仍旧交给 `_revise`。
    """

    def setUp(self):
        from app.features.image import lora_presets as lp
        lp.save("10000001", "233",
                [{"slot": 1, "on": True, "strength": 1.0,
                  "name": "a.safetensors"}], public=True)

    def _decide(self, text, seen="1girl, solo, blue hair"):
        with mock.patch.object(direct_gen.llm, "call_llm",
                               return_value='{"skill": "silver", "prompt": "x"}'), \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch("app.integrations.vision.describe", return_value=seen), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=None), \
             mock.patch.object(gi, "_generate_image",
                               return_value=RECEIPT) as m_gen:
            out = direct_gen.decide(text, [], False,
                                    data_urls=["data:image/jpeg;base64,A"])
            direct_gen._LAST_JOB.pop("group_1", None)
        return out, m_gen

    def test_preset_plus_image_queues_instead_of_reversing(self):
        out, m_gen = self._decide("zdy-233")
        self.assertEqual(out, "")           # 不是一段反推文本
        self.assertEqual(m_gen.call_args[0][0], "1girl, solo, blue hair")
        # 渠道交给预设自己定——传下去的 skill 必须是 None
        self.assertIsNone(m_gen.call_args.kwargs["skill"])
        self.assertEqual(m_gen.call_args.kwargs["preset"], "zdy-233")

    def test_short_tail_after_preset_still_queues(self):
        # 「跑一版」是语气不是要求，别把它当成改图请求丢给模型
        out, m_gen = self._decide("zdy-233 跑一版")
        self.assertEqual(out, "")
        m_gen.assert_called_once()

    def test_real_edit_request_still_goes_to_revise(self):
        with mock.patch.object(direct_gen, "_revise",
                               return_value="改图去了") as m_rev, \
             mock.patch.object(direct_gen.qq_api, "current_session_key",
                               return_value="group_1"), \
             mock.patch.object(direct_gen.qq_api, "current_quoted_text",
                               return_value=""), \
             mock.patch.object(direct_gen.image_log, "lookup",
                               return_value=None):
            out = direct_gen.decide("zdy-233 把衣服改成红色", [], False,
                                    data_urls=["data:image/jpeg;base64,A"])
        m_rev.assert_called_once()
        self.assertEqual(out, "改图去了")


class SilverHdUpscaleTest(unittest.TestCase):
    """silver-hd 的放大链必须是 3x（4x 模型 + 缩 0.75）。

    2026-11-01 从 4x 降到 3x：4x 出 4928×7360，PNG 实测 29~33 MB，
    正好卡在腾讯图片上传硬限 32 MiB 边上，画面一碎就 `highway upload
    error_code=323` 发不出去（连续两张 34368771 / 34397645 字节被拒）。
    3x 是 3696×5520、PNG 约 18 MB，留足余量。
    """

    def _load(self, name):
        with open("skills/silver-hd/" + name, encoding="utf-8") as f:
            s = (f.read().replace("__SEED__", "1")
                 .replace("__MULTI_PROMPTS__", "a cat")
                 .replace("__SOURCE_IMAGE__", "x.png"))
        return json.loads(s)

    def test_both_workflows_upscale_3x(self):
        for name in ("workflow.json", "workflow_i2i.json"):
            with self.subTest(workflow=name):
                wf = self._load(name)
                up = [k for k, v in wf.items()
                      if v["class_type"] == "ImageUpscaleWithModel"]
                sc = [v["inputs"] for v in wf.values()
                      if v["class_type"] == "ImageScaleBy"]
                self.assertEqual(len(up), 1, "缺 4x 放大节点")
                self.assertEqual(len(sc), 1, "缺缩小节点")
                # 4x × 0.75 = 3x，接在放大后面
                self.assertAlmostEqual(sc[0]["scale_by"], 0.75)
                self.assertEqual(sc[0]["image"][0], up[0])

    def test_save_takes_the_scaled_output_not_the_4x(self):
        """SaveImage 必须接 ImageScaleBy，接回 4x 就等于没改。"""
        for name in ("workflow.json", "workflow_i2i.json"):
            with self.subTest(workflow=name):
                wf = self._load(name)
                saves = [v["inputs"]["images"][0] for v in wf.values()
                         if v["class_type"] == "SaveImage"]
                self.assertEqual(len(saves), 1)
                self.assertEqual(wf[saves[0]]["class_type"], "ImageScaleBy")


class PrivateKeywordEntryTest(unittest.TestCase):
    """私聊不打斜杠也认画廊 / 跑图台 / 换装（2026-11-15 用户要求）。

    来历：当天五次私聊（07:17「画廊」、14:58「跑图台」、17:31「发画廊」、
    17:33「画廊 指令」、18:53「大大怪发  画廊」）全都没生效，机器人要么回
    「我这边没有这个功能」、要么模型空回复，群友绕了六分钟才在 17:34:31
    打对「/画廊」。用户原话：「他们以为/不是必须的，这个是操作习惯的问题」。

    边界（同日用户拍板）：
    - 只认私聊，群聊仍要斜杠（「画廊」在群里太常见）；
    - 本轮带图不劫（带图说「换装」是要改图，不是要网页）；
    - 去标点后 ≤10 字，且关键词落在前 5 个字内。
    """

    URL = "https://calm-otter-1234.trycloudflare.com"

    def _kw(self, text, where="private", has_image=False):
        with mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=(where, "2509355624")):
            return direct_gen._private_entry_kw(text, has_image=has_image)

    def _decide(self, text):
        from app.features.qq import friend_site
        with mock.patch.object(direct_gen.qq_api, "current_context",
                               return_value=("private", "2509355624")), \
                mock.patch.object(friend_site, "url", return_value=self.URL), \
                mock.patch.object(direct_gen.llm, "call_llm") as m_llm:
            out = direct_gen.decide(text, [], False, at_me=True)
        m_llm.assert_not_called()      # 零 LLM：不能为了个链接烧一次调用
        return out

    def test_real_private_messages_hit(self):
        """群里那五条真实私聊原话，加上各自的变体。"""
        cases = {
            "画廊": "gallery",
            "发画廊": "gallery",
            "画廊 指令": "gallery",
            "大大怪发  画廊": "gallery",
            "画廊在哪": "gallery",
            "我要画廊链接": "gallery",
            "跑图台": "runbench",
            "跑图台链接": "runbench",
            "换装": "outfit",
            "换装网页": "outfit",
        }
        for t, want in cases.items():
            self.assertEqual(self._kw(t), want, t)

    def test_long_sentence_is_left_to_the_ai(self):
        """整段话里顺带提到不算——不然每聊一句就甩一次链接。"""
        for t in ("这个画廊不错我上次去过", "帮我把这张图换装一下",
                  "说说这个画廊到底是什么东西吧"):
            self.assertIsNone(self._kw(t), t)

    def test_keyword_must_sit_in_the_head(self):
        """9 个字、关键词落在第 6 个字：这是改图需求，不是要网页。"""
        self.assertIsNone(self._kw("帮我把这个图换装"))
        # 同一句话但关键词靠前 → 命中（确认不是被长度卡掉的）
        self.assertEqual(self._kw("换装这个图帮我"), "outfit")

    def test_image_turn_goes_to_the_image_pipeline(self):
        """带图说「换装」= 把这件衣服换上去，照旧走改图。"""
        self.assertIsNone(self._kw("换装", has_image=True))

    def test_group_never_fires(self):
        """群里恒不认——`_GALLERY_RE` 那三条斜杠正则才是群聊的唯一入口。"""
        for t in ("画廊", "跑图台", "换装", "发画廊"):
            self.assertIsNone(self._kw(t, where="group"), t)

    def test_decide_returns_the_gallery_url(self):
        out = self._decide("画廊")
        # 2026-11-25 起「画廊」发画廊页，不再发工作台（见 WorkbenchCmdTest）
        self.assertIn(self.URL + "/gallery?from=qq", out)

    def test_decide_returns_the_outfit_url(self):
        out = self._decide("换装")
        self.assertIn("/outfit?k=", out)

    def test_decide_returns_the_runbench_url(self):
        out = self._decide("跑图台")
        self.assertIn("/runbench?k=", out)
        out = self._decide("/更多渠道")
        self.assertIn("/runbench?k=", out)

    def test_decide_returns_the_workbench_url(self):
        """私聊直接说「工作台」也认（2026-11-25 用户要求）。"""
        out = self._decide("工作台")
        self.assertIn(self.URL + "/workspace/?from=qq", out)

    def test_slash_forms_still_work(self):
        """斜杠没废：老用户和群聊照旧。"""
        for t in ("/画廊", "／画廊", "/ 画廊"):
            self.assertIn(self.URL + "/gallery?from=qq", self._decide(t))


class StyleChannelExposureTest(unittest.TestCase):
    """sty 风格渠道族必须对模型可见（2026-12-04）。

    病根：36 条 `sty-*` 渠道落进 skills/ 与白名单后**只走了代码层**，
    `_MASTER_TEMPLATE` 的《渠道对照表》里 `sty-` 一个字都没有。拆闸后由模型
    自己填 skill，它翻不到 id，于是「来一张外国小萝莉的图片sty-caramel」被画成
    `hd_3_curvy`（群 1103174141 实录）。

    两条锁：
    - 模板常驻一句族说明（模型知道有这一族）；
    - 原话点名时（英文 id 贴句尾没空格也算）把确切 id 当事实补进提示。
    """

    def test_template_mentions_the_sty_family(self):
        self.assertIn("sty-*", direct_gen._MASTER_TEMPLATE)

    def test_hint_gives_the_exact_id_when_the_id_is_typed(self):
        hint = direct_gen._style_channel_hint("来一张外国小萝莉的图片sty-caramel")
        self.assertIn("sty-caramel", hint)
        self.assertIn("焦糖", hint)

    def test_hint_understands_the_chinese_name(self):
        self.assertIn("sty-caramel", direct_gen._style_channel_hint("焦糖来一张"))

    def test_hint_is_silent_when_no_channel_is_named(self):
        self.assertEqual(direct_gen._style_channel_hint("画一个女孩"), "")

    def test_hint_reaches_the_prompt(self):
        seen = {}

        def fake_ask(content):
            seen["c"] = content
            return {"tool": "generate_image", "prompt": "x",
                    "skill": "sty-caramel"}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask):
            out = direct_gen._translate("来一张外国小萝莉的图片sty-caramel", [])
        self.assertEqual(out["skill"], "sty-caramel")   # 模型填的值原样放行
        self.assertIn("原话点了风格渠道：sty-caramel", seen["c"])


class AnimeToRealRoutingTest(unittest.TestCase):
    """「动漫转真人」必须走 qwen 垫图（2026-12-04）。

    病根：Qwen 规则里写着「`realistic` / `photo-realistic` 别写」，路由表里
    又只有「更精致 → krea2-jiguang」，于是「引用图 + 变真人版」被当成精修，
    一路出二次元（image_log 实录：真人类请求全落 krea2-jiguang / anima-line，
    无一走 qwen）。Qwen-Image-Edit 官方能力清单里本来就有「动漫转真人」。
    """

    def test_qwen_rules_carry_the_capability(self):
        t = direct_gen._QWEN_RULES
        self.assertIn("动漫转真人", t)
        self.assertIn("真实照片", t)
        # 负面词禁令必须留出口子，否则模型不敢写 real photograph
        self.assertIn("除外", t)

    def test_both_pipelines_route_it_to_qwen(self):
        for tpl in (direct_gen._MASTER_TEMPLATE, direct_gen._REVISE_TEMPLATE):
            self.assertIn("动漫转真人", tpl)
            self.assertIn("source_image` 填 1 + `skill=qwen_image_v1", tpl)

    def test_translate_returns_qwen_for_a_real_version_request(self):
        seen = {}

        def fake_ask(content):
            seen["c"] = content
            return {"tool": "generate_image", "prompt": "x",
                    "skill": "qwen_image_v1", "source_image": 1}

        with mock.patch.object(direct_gen, "_ask", side_effect=fake_ask):
            out = direct_gen._translate("Qwen 变成真人版", [])
        self.assertEqual(out["skill"], "qwen_image_v1")
        self.assertIn("动漫转真人", seen["c"])


class KeepIdentityTest(unittest.TestCase):
    """身份词回填（2026-12-07 双保险）。

    实录：私聊 1294417693「换成至冬女皇吧」，旧角色名 nicole demara 被
    `_keep_identity` 回填，和新名 tsaritsa 叠在一条提示词里，画面还是旧角色。
    """

    def test_switch_character_phrases_skip_backfill(self):
        anchor = "nicole demara (genshin impact), long pink hair, blue eyes"
        new = "tsaritsa (genshin impact), blue eyes"
        for text in ("换成至冬女皇吧", "改成尼可", "变成另一个角色", "换个角色"):
            with self.subTest(text=text):
                out, filled = direct_gen._keep_identity(anchor, new, text)
                self.assertNotIn("nicole demara", out)
                self.assertNotIn("long pink hair", out)
                self.assertEqual(filled, [])

    def test_new_name_present_old_name_not_backfilled(self):
        # 没说跳过词，但新词已经写了新角色名 → 旧名不补，防双角色叠加。
        anchor = "nicole demara (genshin impact), long pink hair, blue eyes"
        new = "tsaritsa (genshin impact), long pink hair, blue eyes"
        out, filled = direct_gen._keep_identity(anchor, new, "重画一张")
        self.assertNotIn("nicole demara", out)
        self.assertIn("tsaritsa", out)

    def test_no_new_name_old_name_still_filled(self):
        # 新词没写角色名（模型漏了）→ 旧角色名照旧补回，保持原行为。
        anchor = "nicole demara (genshin impact), long pink hair"
        new = "1girl, long pink hair, spread legs"
        out, _ = direct_gen._keep_identity(anchor, new, "重画一张")
        self.assertIn("nicole demara", out)

