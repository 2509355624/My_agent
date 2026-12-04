"""连续小漫画（app/features/comic/story.py + tools/normal/generate_comic.py）的契约测试。

覆盖：解析（固定块 + `---` 动态块）、组装、格数收敛、编剧校验/回炉、
后台**整批**渲染的提交形态、漫画渠道的内部性、工具参数形态。LLM 与队列
全部 mock，不碰真机 ComfyUI。
"""

import sys
import os
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.features.comic import story as comic_story


VALID = """hatsune_miku, blue_hair, twintails, aqua_eyes, hair_ribbon

concert_stage, blue_dress, singing, excited, from_side, stage_spotlight
---
bedroom, white_pajamas, sitting, sleepy, from_above, warm_lamp_light
"""


class ParseTest(unittest.TestCase):
    def test_parse_basic(self):
        fixed, dyns = comic_story.parse_story(VALID)
        self.assertEqual(fixed, "hatsune_miku, blue_hair, twintails, aqua_eyes, hair_ribbon")
        self.assertEqual(len(dyns), 2)
        self.assertTrue(dyns[0].startswith("concert_stage"))
        self.assertTrue(dyns[1].startswith("bedroom"))

    def test_parse_strips_fences(self):
        fixed, dyns = comic_story.parse_story("```\n" + VALID + "\n```")
        self.assertEqual(len(dyns), 2)

    def test_parse_tolerates_extra_blank_lines(self):
        text = "fixed_tag\n\n\ndyn_a\n\n---\n\ndyn_b\n"
        fixed, dyns = comic_story.parse_story(text)
        self.assertEqual(fixed, "fixed_tag")
        self.assertEqual(dyns, ["dyn_a", "dyn_b"])

    def test_parse_empty(self):
        self.assertEqual(comic_story.parse_story(""), ("", []))


class AssembleTest(unittest.TestCase):
    def test_assemble_joins_fixed_and_dynamic(self):
        fixed, dyns = comic_story.parse_story(VALID)
        prompts = comic_story.assemble(fixed, dyns)
        self.assertEqual(len(prompts), 2)
        self.assertIn("hatsune_miku", prompts[0])
        self.assertIn("concert_stage", prompts[0])
        self.assertIn("bedroom", prompts[1])

    def test_assemble_trims_trailing_commas(self):
        prompts = comic_story.assemble("a, b,", ["c, d,"])
        self.assertEqual(prompts, ["a, b, c, d"])


class ClampTest(unittest.TestCase):
    def test_clamp(self):
        self.assertEqual(comic_story.clamp_panels(None), 10)
        self.assertEqual(comic_story.clamp_panels("abc"), 10)
        self.assertEqual(comic_story.clamp_panels(0), 10)
        self.assertEqual(comic_story.clamp_panels(-3), 10)
        self.assertEqual(comic_story.clamp_panels(5), 5)
        self.assertEqual(comic_story.clamp_panels("7"), 7)
        self.assertEqual(comic_story.clamp_panels(99), comic_story.MAX_PANELS)


class WriteStoryTest(unittest.TestCase):
    def test_ok(self):
        with mock.patch.object(comic_story.llm, "call_llm", return_value=VALID):
            fixed, dyns = comic_story.write_story("演唱会", panels=2)
        self.assertEqual(len(dyns), 2)
        self.assertTrue(fixed.startswith("hatsune_miku"))

    def test_retry_then_ok(self):
        bad = "fixed_tag\n\nonly_one\n"          # 只 1 段，要求 2 段
        with mock.patch.object(comic_story.llm, "call_llm",
                               side_effect=[bad, VALID]) as m:
            fixed, dyns = comic_story.write_story("演唱会", panels=2)
        self.assertEqual(len(dyns), 2)
        self.assertEqual(m.call_count, 2)        # 第一次不合格，回炉一次

    def test_cjk_rejected(self):
        bad = "固定块, 蓝发\n\n中文动作, 中文场景\n---\n又一段中文\n"
        with mock.patch.object(comic_story.llm, "call_llm", return_value=bad):
            with self.assertRaises(RuntimeError):
                comic_story.write_story("x", panels=2)

    def test_empty_brief_raises(self):
        with self.assertRaises(ValueError):
            comic_story.write_story("   ")

    def test_single_user_message(self):
        """本项目约定：LLM 调用只发单条 user 消息，不用 system 角色。"""
        with mock.patch.object(comic_story.llm, "call_llm", return_value=VALID) as m:
            comic_story.write_story("演唱会", panels=2)
        msgs = m.call_args[0][0]
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["role"], "user")


class RenderTest(unittest.TestCase):
    """批量语义：**一次**入队，多格提示词用 `---` 拼进同一个 job。

    2026-10-08 之前是逐格 enqueue + wait（10 格 = 10 个 ComfyUI 任务、每格重读
    一遍权重，实测 ≈48 秒/格）；现在整批一个任务，所以下面断言的是「只排了
    1 个 job」而不是「按顺序排了 N 个」。
    """

    def _fake_enqueue(self, seen):
        class FakeJob:
            def wait(self):
                return {}
        def fn(target, target_id, wf, skill=None, prompt=None, **kw):
            seen.append({"target": target, "skill": skill, "prompt": prompt,
                         "landscape": kw.get("landscape")})
            return FakeJob(), None
        return fn

    def test_render_submits_one_batch_job(self):
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_image as gi
        seen = []
        with mock.patch.object(gi, "build_t2i_workflow", return_value={"x": 1}) as bw, \
             mock.patch.object(image_jobs, "enqueue", side_effect=self._fake_enqueue(seen)), \
             mock.patch.object(gi, "_charge_quota", return_value=""):
            ok = comic_story.render("group", "123", "fixed_tag",
                                    ["d1", "d2", "d3"])
        self.assertEqual(ok, 3)
        self.assertEqual(len(seen), 1)              # 整批 = 一个任务
        self.assertEqual(seen[0]["skill"], comic_story.COMIC_SKILL)
        # 默认竖版：横屏由**调用方（会话线程）**快照后传进来，见下面那条用例。
        self.assertFalse(seen[0]["landscape"])
        # 多格拼成一份 `---` 分隔的文本，每格都带固定块。
        prompt = seen[0]["prompt"]
        self.assertEqual(prompt.split("\n---\n"),
                         ["fixed_tag, d1", "fixed_tag, d2", "fixed_tag, d3"])
        # 工作流拿到的是拼好的**多**提示词，不是某一格的单格提示词。
        self.assertEqual(bw.call_args[0][1], prompt)

    def test_render_forwards_the_landscape_snapshot(self):
        """2026-10-16：横屏不再被写死。

        用户原话「krea2 鬼针草，横屏，和泉纱雾」那次横屏被吃掉，根因是
        `render` 里硬编码 `landscape=False`。判据读的是 threading.local 的原话，
        而 `render` 跑在后台线程、读不到——所以必须由会话线程先快照、原样透传。
        `_comic_batch` 的尺寸节点是 `BatchPromptImageGenerator`，早就在
        `image_jobs._SIZE_NODE_TYPES` 里，对调开关本来就能生效。
        """
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_image as gi
        seen = []
        with mock.patch.object(gi, "build_t2i_workflow", return_value={"x": 1}), \
             mock.patch.object(image_jobs, "enqueue", side_effect=self._fake_enqueue(seen)), \
             mock.patch.object(gi, "_charge_quota", return_value=""):
            comic_story.render("group", "123", "fixed_tag", ["d1", "d2"],
                               landscape=True)
        self.assertTrue(seen[0]["landscape"])

    def test_render_returns_zero_when_rejected(self):
        """整批被拒（队列满 / ComfyUI 没在线）——一张都没画，返回 0。"""
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_image as gi
        with mock.patch.object(gi, "build_t2i_workflow", return_value={"x": 1}), \
             mock.patch.object(image_jobs, "enqueue",
                               return_value=(None, "这个会话已经排着 5 张了，画完这些再说。")), \
             mock.patch.object(gi, "_charge_quota", return_value=""):
            ok = comic_story.render("group", "123", "fixed_tag", ["d1", "d2"])
        self.assertEqual(ok, 0)

    def test_render_returns_zero_when_workflow_missing(self):
        from app.tools.normal import generate_image as gi
        with mock.patch.object(gi, "build_t2i_workflow", return_value=None):
            ok = comic_story.render("group", "123", "fixed_tag", ["d1"])
        self.assertEqual(ok, 0)

    def test_render_survives_job_error(self):
        """任务失败（超时 / ComfyUI 掉线）不能把后台线程炸出去。"""
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_image as gi

        class BoomJob:
            def wait(self):
                raise RuntimeError("画超时了")

        with mock.patch.object(gi, "build_t2i_workflow", return_value={"x": 1}), \
             mock.patch.object(image_jobs, "enqueue", return_value=(BoomJob(), None)), \
             mock.patch.object(gi, "_charge_quota", return_value=""):
            ok = comic_story.render("group", "123", "fixed_tag", ["d1", "d2"])
        self.assertEqual(ok, 0)

    def test_render_empty_dynamics(self):
        """一格都没有时直接返回，连工作流都不建。"""
        self.assertEqual(comic_story.render("group", "123", "fixed_tag", []), 0)


class ComicChannelTest(unittest.TestCase):
    """漫画渠道的形态约束——这三条塌一条，漫画就会退回到慢路子或漏成可点名渠道。"""

    def test_channel_is_internal(self):
        """目录名必须以 `_` 开头：`list_skills()` 跳过它 → AI 点不到它。"""
        self.assertTrue(comic_story.COMIC_SKILL.startswith("_"))
        from app.core.skills import list_skills
        self.assertNotIn(comic_story.COMIC_SKILL, list_skills())

    def test_channel_is_still_loadable(self):
        """不对外 ≠ 加载不了：`load_skill` 走纯文件系统路径，工作流要读得到。"""
        from app.core.skills import load_skill
        sd = load_skill(comic_story.COMIC_SKILL)
        self.assertTrue(sd and sd.get("workflow"))

    def test_channel_is_a_batch_workflow(self):
        """必须真的是批量节点，否则一次只出一张、整批拼提示词就白拼了。"""
        from app.core.skills import load_skill
        wf = load_skill(comic_story.COMIC_SKILL)["workflow"]
        batch = [n for n in wf.values()
                 if n["class_type"] == "BatchPromptImageGenerator"]
        self.assertEqual(len(batch), 1)
        ins = batch[0]["inputs"]
        # 分隔符必须和 comic_story 的契约同一个符号，否则只会当一段提示词。
        self.assertEqual(ins["delimiter"], "---")
        # 每格一个种子：关掉的话 N 格会画成同一张。
        self.assertTrue(ins["random_seed_per_prompt"])
        # 出图即落盘，批量多大都不爆内存。
        self.assertTrue(ins["save_inline"])


class ToolTest(unittest.TestCase):
    def test_tool_shape(self):
        from app.tools.normal.generate_comic import tool
        self.assertEqual(tool["name"], "generate_comic")
        props = tool["parameters"]["properties"]
        self.assertIn("brief", props)
        self.assertIn("panels", props)
        self.assertEqual(tool["parameters"]["required"], ["brief"])

    def test_tool_style_knob_is_a_closed_enum(self):
        """2026-10-16 起漫画有两条渲染路（silver / anima），模型只能在这两个里选。

        用户拍板加「anima多图」渠道（anima 配方、默认 3 张）；除此之外的画风名
        （qwen / jank 等）仍然一律忽略——`enum` 把它焊死，模型编不出第三个值。
        """
        from app.tools.normal.generate_comic import tool
        props = tool["parameters"]["properties"]
        self.assertEqual(props["style"]["enum"], ["silver", "anima"])
        self.assertIn("anima多图", tool["description"])


class AnimaChannelTest(unittest.TestCase):
    """2026-10-16 加的「anima多图」渠道（`skills/_anima_multi_batch`）。

    silver / anima 两条路都得是**内部批量渠道**；anima 必须走 anima 配方
    （底模 + 6 条 LoRA + 画师串前缀 + 快跑参数），不能不小心退化成 silver。
    """

    def test_style_map(self):
        self.assertEqual(comic_story.COMIC_SKILLS,
                         {"silver": "_comic_batch",
                          "anima": "_anima_multi_batch"})

    def test_default_panels_per_style(self):
        self.assertEqual(comic_story.default_panels("silver"), 10)
        self.assertEqual(comic_story.default_panels("anima"), 3)

    def test_anima_channel_is_internal_and_loadable(self):
        from app.core.skills import list_skills, load_skill
        skill = comic_story.COMIC_SKILLS["anima"]
        self.assertTrue(skill.startswith("_"))
        self.assertNotIn(skill, list_skills())
        sd = load_skill(skill)
        self.assertTrue(sd and sd.get("workflow"))

    def test_anima_workflow_is_anima_recipe(self):
        from app.core.skills import load_skill
        wf = load_skill(comic_story.COMIC_SKILLS["anima"])["workflow"]
        self.assertEqual(wf["5"]["inputs"]["unet_name"],
                         "miaomiaoRealskin_anima13.safetensors")
        # 6 条 LoRA（detailer 挂两次），链尾是 reina。
        loras = [n for n in wf.values()
                 if n["class_type"] == "LoraLoaderModelOnly"]
        self.assertEqual(len(loras), 6)
        self.assertEqual(wf["30"]["inputs"]["lora_name"],
                         "anima_context_detailer_base10.safetensors")
        self.assertEqual(wf["30"]["inputs"]["strength_model"], 0.8)
        # 双模型两段采样：用自建节点 DualModelBatchPromptImageGenerator，
        # 一段 anima13+6LoRA（er_sde），二段 silvermoonmix 裸接（euler/0.25）。
        batch = [n for n in wf.values()
                 if n["class_type"] == "DualModelBatchPromptImageGenerator"][0]["inputs"]
        # 画布与步数 2026-10-19 按 anima-line 渲染参数卡对齐（808×1024 / 两段各 10 步）。
        self.assertEqual((batch["width"], batch["height"]), (808, 1024))
        self.assertEqual(batch["steps"], 10)
        self.assertEqual(batch["sampler_name"], "er_sde")
        self.assertEqual(batch["stage2_steps"], 10)
        self.assertEqual(batch["stage2_cfg"], 1)
        self.assertEqual(batch["stage2_sampler_name"], "euler")     # 二段换采样器
        self.assertEqual(batch["stage2_denoise"], 0.25)
        self.assertEqual(batch["stage2_latent_scale"], 1.2)         # 两段间 latent 放大
        self.assertEqual(batch["delimiter"], "---")
        self.assertTrue(batch["base_prompt"].strip())   # 画师串逐格拼
        # 一段 model 接在 LoRA 链尾（31），二段 model_2 接 silvermoonmix 裸载（36）。
        self.assertEqual(batch["model"], ["31", 0])
        self.assertEqual(batch["model_2"], ["36", 0])
        self.assertEqual(wf["36"]["inputs"]["unet_name"],
                         "silvermoonmixAnimaEvolved_v2329BTurbo.safetensors")
        # 末尾 2x 像素放大。
        ups = [n for n in wf.values()
               if n["class_type"] == "UpscaleModelLoader"]
        self.assertEqual(len(ups), 1)

    def test_render_uses_anima_skill(self):
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_image as gi

        class FakeJob:
            def wait(self):
                return None

        seen = []

        def fake_enqueue(target, target_id, wf, skill=None, prompt=None, **kw):
            seen.append(skill)
            return FakeJob(), None

        with mock.patch.object(gi, "build_t2i_workflow",
                               return_value={"x": 1}) as bw, \
             mock.patch.object(image_jobs, "enqueue", side_effect=fake_enqueue), \
             mock.patch.object(gi, "_charge_quota", return_value=""):
            ok = comic_story.render("group", "123", "fixed_tag",
                                    ["d1", "d2"], style="anima")
        self.assertEqual(ok, 2)
        self.assertEqual(seen[0], "_anima_multi_batch")
        self.assertEqual(bw.call_args[0][0], "_anima_multi_batch")


class LandscapeSnapshotTest(unittest.TestCase):
    """横屏判据必须在**会话线程**快照后一路透传（2026-10-16）。

    用户原话（私聊 2509355624 22:02）「krea2 鬼针草，横屏，和泉纱雾」→ 出
    816×1024 竖版，用户报「我要横屏不给横屏」。根因：`comic_story.render`
    里写死 `landscape=False`，注释理由是「漫画是竖版 + 后台线程读不到原话」。
    前者是偏好，后者是事实——但事实可以靠**在会话线程先拍板**绕过：
    `_generate_comic`（会话线程）→ `comic_story.start` → `render` → `enqueue`。
    `_comic_batch` 的尺寸节点是 `BatchPromptImageGenerator`，本来就在
    `image_jobs._SIZE_NODE_TYPES` 里，对调开关天生支持漫画。

    2026-10-20：群聊禁了 silver 漫画（见 `GroupComicBlockTest`），所以这两条
    改用**私聊**身份跑——否则会先被群聊闸拦掉，横屏快照根本测不到。
    """

    def test_generate_comic_snapshots_the_landscape_word(self):
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_comic as gc

        with mock.patch.object(image_jobs, "turn_is_landscape",
                               return_value=True) as m_ls, \
             mock.patch.object(gc.gi, "_qq_gate", return_value=None), \
             mock.patch("app.features.qq.api.current_context",
                        return_value=("private", "123")), \
             mock.patch("app.features.qq.api.current_turn_text",
                        return_value="画个漫画：少女在河边散步"), \
             mock.patch.object(comic_story, "write_story",
                               return_value=("fixed_tag", ["d1", "d2"])), \
             mock.patch.object(comic_story, "start") as m_start, \
             mock.patch.object(gc.gi, "_send_receipt", return_value=True):
            gc._generate_comic("少女在河边散步", panels=2)

        m_ls.assert_called_once()                       # 判据只在会话线程读一次
        self.assertTrue(m_start.call_args.kwargs["landscape"])

    def test_explicit_false_is_not_re_read(self):
        """调用方已经拍过板（含 False）就别再读原话——确认闸重入队时原话已经
        不是那一轮了（同 `image_jobs.enqueue` 的 `landscape` 语义）。"""
        from app.features.image import jobs as image_jobs
        from app.tools.normal import generate_comic as gc

        with mock.patch.object(image_jobs, "turn_is_landscape",
                               return_value=True) as m_ls, \
             mock.patch.object(gc.gi, "_qq_gate", return_value=None), \
             mock.patch("app.features.qq.api.current_context",
                        return_value=("private", "123")), \
             mock.patch("app.features.qq.api.current_turn_text",
                        return_value="画个漫画：少女在河边散步"), \
             mock.patch.object(comic_story, "write_story",
                               return_value=("fixed_tag", ["d1"])), \
             mock.patch.object(comic_story, "start") as m_start, \
             mock.patch.object(gc.gi, "_send_receipt", return_value=True):
            gc._generate_comic("少女在河边散步", panels=1, landscape=False)

        m_ls.assert_not_called()
        self.assertFalse(m_start.call_args.kwargs["landscape"])


class GroupComicBlockTest(unittest.TestCase):
    """群聊一律单图（2026-10-30 用户拍板；此前的 10-20 版本是「直接拒绝」）。

    收口在 `generate_comic._generate_comic()` —— 工具路径（模型调
    `generate_comic`）和直判路径（`direct_gen._enqueue_comic`）最终都汇到它，
    所以一处判就够。判据只有一条：**会话是群聊**（与 style 无关）。

    行为从「报错」改成「降级」：群里要 N 张就只画一格。用户原话「群聊调用
    工作流的时候，就默认调用单图的即可」——他要的是一张图，不是一段道歉。
    私聊不受影响（silver 默认 10 / anima 默认 3 照旧）。
    """

    def _run(self, target, style, text="画个漫画：少女在河边散步"):
        from app.tools.normal import generate_comic as gc

        with mock.patch.object(gc.gi, "_qq_gate", return_value=None), \
             mock.patch("app.features.qq.api.current_context",
                        return_value=(target, "123")), \
             mock.patch("app.features.qq.api.current_turn_text",
                        return_value=text), \
             mock.patch.object(comic_story, "write_story",
                               return_value=("fixed_tag", ["d1", "d2"])) as m_write, \
             mock.patch.object(comic_story, "start") as m_start, \
             mock.patch.object(gc.gi, "_send_receipt", return_value=True):
            out = gc._generate_comic("少女在河边散步", panels=3, style=style)
        return out, m_write, m_start

    def test_turn_without_the_word_comic_draws_nothing(self):
        """2026-12-04 用户拍板：原话没点漫画就一张都不画。

        原话「如果用户没有指明 silver 漫画或者是 anima 多图，那么就不要给它调用
        漫画渠道，写死限定死」。模型自己觉得「这像漫画」不算。
        """
        out, m_write, m_start = self._run("private", "silver", text="少女在河边散步")
        self.assertIn("一张都没画", out)
        m_write.assert_not_called()
        m_start.assert_not_called()

    def test_group_downgrades_the_silver_comic_to_one_panel(self):
        """2026-10-30 用户拍板：群聊**不再拒绝**，就地降成一格。

        原话：「群聊调用工作流的时候，就默认调用单图的即可」。原先（10-20）
        直接返回错误，实测观感是「AI 先答应画 5 张、再撞墙、再道歉」。
        """
        out, m_write, m_start = self._run("group", "silver")
        self.assertNotIn("错误", out)
        self.assertIn("群里一次只出一张", out)
        # 编剧只写一格（不是用户报的 3 格），渲染线程照常起
        m_write.assert_called_once_with("少女在河边散步", panels=1)
        m_start.assert_called_once()

    def test_private_still_draws_the_silver_comic(self):
        out, m_write, m_start = self._run("private", "silver")
        m_write.assert_called_once()
        m_start.assert_called_once()
        # 私聊按用户报的格数走，不被降级
        self.assertEqual(m_write.call_args.kwargs["panels"], 3)

    def test_group_downgrades_the_anima_batch_too(self):
        """「群里一律单图」不分渠道：anima多图 3 张在群里也只出一张。"""
        out, m_write, m_start = self._run("group", "anima")
        self.assertIn("群里一次只出一张", out)
        self.assertEqual(m_write.call_args.kwargs["panels"], 1)


if __name__ == "__main__":
    unittest.main()
