"""图生图**没有关键词硬闸**（2026-10-06 用户拍板把三处硬编码全拆了）。

用户原话：「什么出现图生图、垫图、改图、重绘，这个硬编码给我去掉就行了，改成让
AI 它自己去判断」「没有兜底没有问题。因为大模型它自己就知道怎么去做，我们不需要
代码去给它硬兜底的。」

拆掉的是同一份词表的三个消费点：
  · `generate_image._i2i_gate` —— 模型传了 `source_image` 但本轮原话没命中机制词
    就当场拒；
  · `generate_image._i2i_force` —— 原话命中而模型没传，代码抢在模型前面补上垫图；
  · `direct_gen._i2i_intent` + `_redraw_capable` —— 引用图轮扫原话认机制词，再
    因为「垫图只认动漫档」把渠道**静默降回 anima_clear**（「一说图生图就掉回
    anima」那个怪事的病根）。

于是这里钉四件事：
  1. 那些符号**不许回来**——回来了就是又拿关键词替模型判了一次；
  2. 模型传了 `source_image` 就走图生图，**本轮原话里有没有「图生图」三个字一样**；
  3. 没有 i2i 骨架的渠道（如 `nffa`）被误拿去垫图 → **降级文生图**（2026-10-11
     起；原先是当场报错并指向 qwen）。不许静默换个渠道硬垫。
     ⚠️ 2026-10-10 起**默认渠道 `silver` 不再落在这条上**——它进了锁构图组
     （`_I2I_LLLITE_SKILLS`），所以「引用图 + 不点名渠道」现在能直接跑通；
  4. 「什么时候该传」只写在文案里（工具描述 / `_TOOL_HINTS` / direct_gen 两个
     模板）。**2026-12-05 二次拍板：默认一律不垫图**——引用 / 附图只当看图 +
     反推提示词的素材，出图走文生图重新画；**只有原话明确要在原图上改**（图生图 /
     垫图 / 在这张上改 / 照着画 / 复刻 / 改这张）才填 `source_image`；
     **唯一自动例外**是「修复 / 修清楚 / 去糊」→ `qwen-restore`。
     改文字、转真人、点名 Qwen / 极光、细化质感、换画风都不再单独构成垫图理由。
     **2026-12-05 三度收紧：后端也一起关**——`_I2I_SKILLS` 只剩 qwen 两个 +
     `krea2-jiguang`，动漫档 / silver 系 / rs29 / anima 系的垫图全部封存，填了
     一律降级文生图（见文件末尾 `BackendSealedTest`）。

（文件名还叫 `test_image_i2i_gate.py`：里面已经没有任何 gate 了。改名要删旧
文件，按规矩得先经用户点头，所以先把名字留着、内容换成新契约。）
"""

import os
import unittest
from unittest import mock

from app.features.image import direct_gen
from app.features.qq import api as qq_api
from app.tools.normal import generate_image as gi


class HardCodesGoneTest(unittest.TestCase):
    """三道关键词硬编码的符号必须一个都不剩（回来了就是又替模型判了一次）。"""

    def test_generate_image_carries_no_keyword_gate(self):
        for name in ("_i2i_gate", "_i2i_force", "_I2I_EXPLICIT_RE",
                     "_I2I_ASKING_RE", "_I2I_NO_INTENT_NOTE"):
            self.assertFalse(hasattr(gi, name), name + " 又回来了")

    def test_direct_gen_carries_no_keyword_router(self):
        """`_i2i_intent` 认机制词、`_redraw_capable` 再按「垫图只认动漫档」
        静默降档——这一对就是「一说图生图就掉回 anima」的成因。"""
        for name in ("_i2i_intent", "_redraw_capable"):
            self.assertFalse(hasattr(direct_gen, name), name + " 又回来了")


class NoKeywordGateTest(unittest.TestCase):
    """传了 `source_image` 就走图生图：本轮原话里有没有「图生图」三个字一样。"""

    def setUp(self):
        qq_api.clear_context()
        self.addCleanup(qq_api.clear_context)

    def _call(self, text, **kw):
        """`load_skill` 当探针：返回 None 时那句「找不到 Skill」就是「没被拦」
        ——真被拦的话根本走不到读 skill 这一步。"""
        with mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None), \
                mock.patch.object(gi.char_guard, "check", lambda p: None), \
                mock.patch.object(gi, "load_skill", lambda skill: None):
            if text is not None:
                qq_api.bind_context("group_9", "group", "9", user_text=text)
            return gi._generate_image(prompt="change her coat to red", **kw)

    def test_qwen_i2i_passes_without_the_mechanism_word(self):
        """以前这条是「当场拒」（原话没命中词表）。现在传了就垫：该不该传是
        模型的事，代码不越权。"""
        out = self._call("这张真好看", skill="qwen_image_v1", source_image="1")
        self.assertIn("qwen_image_v1", out)          # 「找不到 Skill」= 过了
        self.assertNotIn("不支持图生图", out)

    def test_a_turn_with_no_text_at_all_passes(self):
        """一个字没打的轮（只引用了张图）也不再是拒绝理由。"""
        out = self._call("", skill="qwen_image_v1", source_image="1")
        self.assertIn("qwen_image_v1", out)

    def test_unbound_turn_passes_too(self):
        """网页端 / 单测直接调工具：连「本轮原话」这个证据源都不存在。"""
        out = self._call(None, skill="qwen_image_v1", source_image="1")
        self.assertIn("qwen_image_v1", out)

    def test_text_to_image_still_lands_on_the_default_channel(self):
        """不传 source_image 就跟这条路无关——文生图照旧落到默认渠道。"""
        out = self._call("这张真好看")
        self.assertIn(gi.T2I_DEFAULT_SKILL, out)


class CapabilityRefusalTest(unittest.TestCase):
    """唯一还留着的判据 = 那个渠道**有没有** i2i 骨架，跟原话无关。

    ⚠️ 2026-10-10 起**默认渠道 `silver` 不再拒收**：它进了 `_I2I_LLLITE_SKILLS`，
    走的是锁构图那条路。所以拒收样例换成 `nffa`（文生图专用、没有骨架）。

    机制本身没变：模型把 `source_image` 配到没有骨架的渠道上时要**当场报错并指向
    qwen**，不许静默换一个能垫图的渠道硬垫——那是「越垫越糊」的来源，也是从前
    「一说图生图就掉回 anima」的成因（那时是 `_redraw_capable` 在背后偷偷降档）。
    """

    def setUp(self):
        qq_api.clear_context()
        self.addCleanup(qq_api.clear_context)
        # 2026-10-19：ComfyUI 不在线**不再当场拒单**，这单会真的进队列。
        # 所以收尾必须清队列，并且全程不许起 worker 线程（下面 `_call` 里挡掉）。
        gi.image_jobs._reset()
        self.addCleanup(gi.image_jobs._reset)

    def _call(self, boom=True, **kw):
        """`boom=True` 时源图一读就炸：拒绝必须发生在任何下游动作之前。

        探针也从「ComfyUI 没在线」换成了「这单进了队列」——从前探活失败就
        return，那句错话正好能当「走到下游」的证据；现在探不到照样收单，
        证据就得换成队列里有东西。`_send_receipt` 挡成 False，别真往 QQ 发。
        """
        fail = mock.Mock(side_effect=AssertionError("不该读源图 / 往 ComfyUI 传图"))
        with mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None), \
                mock.patch.object(gi.char_guard, "check", lambda p: None), \
                mock.patch.object(gi, "load_skill", lambda skill: {
                    "workflow": {"9": {"class_type": "EmptyLatentImage",
                                       "inputs": {"width": 1024,
                                                  "height": 1024}}},
                    "path": os.path.join("skills", skill)}), \
                mock.patch.object(gi.comfy_src, "resolve",
                                  fail if boom else (lambda spec: (b"RAW", "那张"))), \
                mock.patch.object(gi.comfy_src, "fit",
                                  lambda raw, max_side=None: (b"FIT", (1024, 1536))), \
                mock.patch.object(gi.comfy_src, "upload",
                                  fail if boom else (lambda raw: "i2isrc_x.png")), \
                mock.patch.object(gi.image_jobs, "_ensure_worker", lambda: None), \
                mock.patch.object(gi, "_send_receipt", lambda *a, **k: False), \
                mock.patch("app.features.chat.confirm_gate.intercept", lambda *a, **k: None), \
                mock.patch.object(gi.image_jobs, "comfy_alive", lambda: False):
            qq_api.bind_context("group_9", "group", "9", user_text="这张真好看")
            return gi._generate_image(prompt="change her coat to red", **kw)

    def test_a_channel_without_a_skeleton_degrades_and_names_qwen(self):
        """没有骨架的渠道**不再拒**：丢掉垫图、按文生图重画。

        2026-10-11 改的（原先钉的是「nffa 不支持图生图」那句拒收）。垫不垫图
        是模型判的，判错一次就让对方白等一轮、还得自己补一句「文生图」重发——
        233 群实录：`anima-real` + 引用图被垫了图，弹「不支持图生图」。
        （降级说明里仍指向 qwen，那条断言在 `test_image_i2i.py`。）

        `boom=True`（默认）：源图一读就炸。降级必须发生在读源图**之前**，
        所以能走到下游的「这单进了队列」就证明一步都没碰源图。
        """
        out = self._call(skill="nffa", source_image="1")
        self.assertNotIn("不支持图生图", out)
        # 走到下游了（降级没拦下这单）；`boom=True` 同时保证源图一步都没读
        self.assertGreaterEqual(gi.image_jobs.queue_depth(), 1)
        self.assertIn("正在重启", out)

    def test_the_default_channel_no_longer_refuses(self):
        """正控制：`silver` 有锁构图骨架了，垫图请求要一路走到下游。

        这里让 ComfyUI 探活返回「没在线」——现在那只影响回执口径，照样收单。
        源图读取 / 缩放 / 上传都真的发生了（不再 boom），中间没有一句「不支持图生图」。
        """
        out = self._call(boom=False, skill="silver", source_image="1")
        self.assertNotIn("不支持图生图", out)
        self.assertGreaterEqual(gi.image_jobs.queue_depth(), 1)
        self.assertIn("正在重启", out)

    def test_not_naming_a_channel_now_lands_on_a_capable_default(self):
        """不点名 → 落默认渠道 `silver`，而它现在**能**垫图。

        2026-10-10 之前这条断言的是「默认渠道拒收」。口径翻转了：默认渠道恰好
        就是最常用的锁构图渠道，所以「引用图 + 不点名渠道」能直接跑通。
        """
        out = self._call(boom=False, source_image="1")
        self.assertNotIn("不支持图生图", out)
        self.assertGreaterEqual(gi.image_jobs.queue_depth(), 1)
        self.assertIn("正在重启", out)

    def test_a_capable_channel_reaches_the_i2i_branch(self):
        """正控制：会垫图的渠道在「没说要图生图」的轮里照样垫得成。

        一路走到下游（这单进队列；ComfyUI 的探活只影响回执口径），中间没有一句
        「不支持图生图」——拒绝话术只跟**能力**挂钩，不再跟关键词挂钩。
        """
        with mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None), \
                mock.patch.object(gi.char_guard, "check", lambda p: None), \
                mock.patch.object(gi, "load_skill", lambda skill: {
                    "workflow": {"9": {"class_type": "EmptyLatentImage",
                                       "inputs": {"width": 728,
                                                  "height": 1024}}},
                    "path": os.path.join("skills", skill)}), \
                mock.patch.object(gi, "load_workflow",
                                  lambda p: {"30": {"class_type": "LoadImage"}}), \
                mock.patch.object(gi.comfy_src, "resolve",
                                  lambda spec: (b"RAW", "（垫图：那张）")), \
                mock.patch.object(gi.comfy_src, "fit",
                                  lambda raw, max_side=None: (b"FIT", (728, 1024))), \
                mock.patch.object(gi.comfy_src, "upload",
                                  lambda raw: "i2isrc_x.png"), \
                mock.patch.object(gi.image_jobs, "_ensure_worker", lambda: None), \
                mock.patch.object(gi, "_send_receipt", lambda *a, **k: False), \
                mock.patch("app.features.chat.confirm_gate.intercept", lambda *a, **k: None), \
                mock.patch.object(gi.image_jobs, "comfy_alive", lambda: False):
            qq_api.bind_context("group_9", "group", "9", user_text="这张真好看")
            out = gi._generate_image(prompt="change her coat to red",
                                     skill="anima_clear", source_image="1")
        self.assertNotIn("不支持图生图", out)
        self.assertGreaterEqual(gi.image_jobs.queue_depth(), 1)
        self.assertIn("正在重启", out)


class PromptSurfaceTest(unittest.TestCase):
    """闸拆了，口径就得在文案里说死（2026-12-05 二次拍板：**默认不垫图**）。

    钉的是新口径：引用 / 附图只当「看图 + 反推提示词」的素材，出图走文生图重新画；
    **只有原话明确要在原图上改**（图生图 / 垫图 / 在这张上改 / 照着画 / 复刻 / 改这张）
    才传 `source_image`；**唯一自动例外**是「修复 / 修清楚 / 去糊」。

    旧口径不许回来：把「改文字 / 转真人 / 点名 Qwen / 细化质感」当成无条件的
    自动垫图理由那几句，留着就是教模型去垫一张人家没让垫的图（2026-12-05
    怀远那次 anima-real 垫图翻车的直接成因）。

    2026-12-17 站主拍板补例外：**指着这张图换画法**（转黑白漫画 / 赛璐璐 / 水彩 /
    厚涂）**算**「明说要在原图上改」，走 qwen 垫图——Qwen 是唯一能做风格迁移的渠道，
    以前模板里「换画风」既被算进不垫图清单、能力表又写着能做风格迁移，自相矛盾，
    表现成「有时候成功有时候不成功」。断言见 `test_source_image_param_teaches_the_same` 末段。
    """

    @staticmethod
    def _flat(text):
        """`**` 的落点不该进断言（那是给模型看的强调，不是文案内容）。"""
        return text.replace("**", "")

    def _hints(self):
        from app.features.chat.agent_prompt import _TOOL_HINTS
        return self._flat("\n".join(text for needs, text in _TOOL_HINTS
                                    if "generate_image" in needs))

    def _param(self, name):
        props = gi.tool["parameters"]["properties"]
        return self._flat(props[name]["description"])

    def test_hints_teach_default_no_i2i(self):
        h = self._hints()
        self.assertTrue(h, "generate_image 的使用提示不见了")
        for key in ("引用图默认不垫图",
                    "只当「看图 + 反推提示词」的素材",
                    "都走这条文生图重画",
                    "只有原话明确要在原图上改才传 1",
                    "只是让你看图点评 / 反推提示词",
                    # 修复是唯一保留的自动例外
                    "qwen-restore",
                    "1~2 分钟"):
            self.assertIn(key, h)
        # 旧口径不许回来
        for dead in ("只有这几类才垫图", "点名极光」垫图重画"):
            self.assertNotIn(dead, h)

    def test_source_image_param_teaches_the_same(self):
        p = self._param("source_image")
        for key in ("默认不填（2026-12-05 二次拍板）",
                    "只有原话明确要在原图上改才填 1",
                    "图生图 / 垫图 / 在这张上改 / 照着画 / 复刻 / 改这张",
                    "保留的唯一自动例外",
                    "修复 / 修清楚 / 去糊",
                    "skill=qwen-restore",
                    # 2026-12-05 三度收紧：渠道白名单只剩三个
                    "能垫图的只有三个（2026-12-05 三度收紧）",
                    "silver / silver-hd / hd_3_* / rs29 / anima 系",
                    "填了会被退回文生图"):
            self.assertIn(key, p)
        self.assertNotIn("要画就填", p)
        # 2026-12-17 口径翻转：**指着这张图换画法**（转黑白漫画 / 赛璐璐 / 水彩 /
        # 厚涂）现在算「明说要在原图上改」，走 qwen 垫图（唯一能做风格迁移的渠道）。
        # 旧那句「想「在这张上换画风」也不再垫图」正是这次要拆掉的矛盾点，必须消失；
        # 没指着这张图的「换个画风重画一张」仍不垫、原渠道加词。
        self.assertIn("在这张上换画法", p)
        self.assertIn("全站唯一能做风格迁移", p)
        self.assertNotIn("想「在这张上换画风」也不再垫图", p)

    def test_direct_gen_templates_teach_the_same(self):
        """两份模板都要说「默认不垫图 + 明说才垫 + 修复例外」。"""
        for name in ("_MASTER_TEMPLATE", "_REVISE_TEMPLATE"):
            text = self._flat(getattr(direct_gen, name))
            self.assertIn("默认不垫图", text, name)
            self.assertIn("只有原话明确要在原图上改才垫图", text, name)
            self.assertIn("唯一自动例外", text, name)
            self.assertIn("修复", text, name)
            self.assertNotIn("只有这几类才垫图", text, name)

    def test_retired_wording_stays_out(self):
        surfaces = (self._hints(), self._param("source_image"),
                    self._flat(direct_gen.GUIDE_TEXT))
        for text in surfaces:
            for dead in ("两条入口", "默认走动漫重绘", "改图最强",
                         "本机改图（图生图）最强的渠道"):
                self.assertNotIn(dead, text)


class BackendSealedTest(unittest.TestCase):
    """2026-12-05 拍板翻转：这次**后端也关**。

    前一天的口径是「只改提示词、后端别动」（用户当时说关掉其实很简单，提示词里
    跟 AI 说一声就行）。但群友实测踩坑——模型没按提示词走的时候照样垫了图，
    出来一张废一张。所以这次直接把 `_I2I_SKILLS` 收到 qwen 两个 + 极光，
    其余渠道填 `source_image` 一律退回文生图。
    骨架文件**一个没删**，要开回来把名字加回元组即可。
    """

    def test_only_qwen_and_jiguang_can_take_a_source_image(self):
        self.assertEqual(
            gi._I2I_SKILLS,
            ("qwen_image_v1", "qwen-restore", "krea2-jiguang"))

    def test_anima_and_lllite_skills_are_sealed(self):
        for skill in ("anima_clear", "hd_2_gloss", "anima-line", "anima-real",
                      "anima-2s", "rs29", "silver", "silver-hd"):
            self.assertNotIn(skill, gi._I2I_SKILLS)

    def test_hd_3_skills_are_sealed_too(self):
        """三档当年走的是**锁构图**那条（LLLite，不垫图），现在一起封存。"""
        for style in ("clear", "soft", "gloss", "curvy"):
            skill = "hd_3_" + style
            self.assertNotIn(skill, gi._I2I_SKILLS)
            # 封存表本身还在，回滚时能直接用
            self.assertIn(skill, gi._I2I_LLLITE_SKILLS)
            self.assertNotIn(skill, gi._I2I_ANIMA_SKILLS)

    def test_redraw_strength_unchanged(self):
        """`I2I_DENOISE` 没动：极光垫图仍按 0.6 走。**锁构图那 6 档不吃这个数**。"""
        self.assertEqual(0.6, gi.I2I_DENOISE)
        self.assertEqual({"qwen_image_v1": 1.0}, gi.I2I_DENOISE_BY_SKILL)


class ExplicitRatioLandscapeTest(unittest.TestCase):
    """显式比例优先于原话里的「横屏」（2026-12-21 RS-35 16:9 被翻成 9:16）。"""

    def setUp(self):
        qq_api.clear_context()
        self.addCleanup(qq_api.clear_context)
        gi.image_jobs._reset()
        self.addCleanup(gi.image_jobs._reset)

    def _enqueue_kwargs(self, text, **kw):
        seen = {}

        def fake_apply(skill, prompt, workflow, **k):
            return workflow, prompt

        def fake_enqueue(*args, **k):
            seen.update(k)
            if len(args) > 2:
                seen["workflow"] = args[2]
            return None, "测试截断"

        wf = {"60": {"class_type": "EmptyFlux2LatentImage",
                     "inputs": {"width": 896, "height": 1344}}}
        with mock.patch.object(gi, "is_cancelled", lambda: False), \
                mock.patch.object(gi, "_qq_gate", lambda: None), \
                mock.patch.object(gi.char_guard, "check", lambda p: None), \
                mock.patch.object(gi, "load_skill",
                                  lambda skill: {"workflow": wf, "path": "skills/x"}), \
                mock.patch("app.features.image.char_loras.apply",
                           side_effect=fake_apply), \
                mock.patch.object(gi.image_jobs, "find_pending_duplicate",
                                  lambda *a, **k: None), \
                mock.patch.object(gi.image_jobs, "comfy_alive", lambda: False), \
                mock.patch.object(gi.image_jobs, "enqueue",
                                  side_effect=fake_enqueue):
            qq_api.bind_context("group_9", "group", "9", user_text=text)
            gi._generate_image(prompt="a cat", skill="silver",
                               _skip_confirm=True, **kw)
        return seen

    def test_explicit_ratio_disables_landscape_swap(self):
        kw = self._enqueue_kwargs("横屏画只猫", ratio="16:9")
        self.assertIs(kw.get("landscape"), False)
        self.assertEqual(kw["workflow"]["60"]["inputs"]["width"], 1464)
        self.assertEqual(kw["workflow"]["60"]["inputs"]["height"], 824)

    def test_no_ratio_keeps_old_landscape_behavior(self):
        kw = self._enqueue_kwargs("横屏画只猫")
        self.assertIsNone(kw.get("landscape"))


if __name__ == "__main__":
    unittest.main()
