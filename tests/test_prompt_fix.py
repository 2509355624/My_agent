"""prompt_fix：出图前 AI 补正的边界。

只测「它有没有守住边界」：补正可以改，但改坏了、改长了、回了中文、
上游挂了，都必须原样放行——补正是保险，不能变成出图的闸门。
"""
import os
import unittest
from unittest import mock

from app.features.image import prompt_fix

SRC = ("1girl, pointing forward, looking back over shoulder, backpack on back, "
       "holding bag in hand, full body, close-up face")


class RefineTest(unittest.TestCase):
    def _call(self, reply, src=SRC, **kw):
        with mock.patch("app.integrations.llm.call_llm", return_value=reply) as m:
            out = prompt_fix.refine(src, **kw)
        return out, m

    def test_good_reply_is_adopted(self):
        good = ("1girl, right hand pointing forward, head turned back over "
                "shoulder, one backpack on back, left hand empty, full body shot")
        out, m = self._call(good)
        self.assertEqual(out, good)
        self.assertTrue(m.called)

    def test_upstream_error_falls_back_to_source(self):
        with mock.patch("app.integrations.llm.call_llm",
                        side_effect=RuntimeError("boom")):
            self.assertEqual(prompt_fix.refine(SRC), SRC)

    def test_chinese_reply_is_rejected(self):
        out, _ = self._call("改好了：一个人物，手指向前方。")
        self.assertEqual(out, SRC)

    def test_explanation_reply_is_rejected(self):
        out, _ = self._call("Sure, here is the corrected prompt: " + SRC)
        self.assertEqual(out, SRC)

    def test_too_long_reply_is_rejected(self):
        out, _ = self._call(SRC + ", " + "extra detail, " * 40)
        self.assertEqual(out, SRC)

    def test_too_short_reply_is_rejected(self):
        out, _ = self._call("1girl")
        self.assertEqual(out, SRC)

    def test_switch_off_skips_llm(self):
        with mock.patch.dict(os.environ, {"PROMPT_FIX": "0"}):
            with mock.patch("app.integrations.llm.call_llm") as m:
                out = prompt_fix.refine(SRC)
        self.assertEqual(out, SRC)
        self.assertFalse(m.called)

    def test_empty_prompt_is_noop(self):
        self.assertEqual(prompt_fix.refine(""), "")


class CleanTest(unittest.TestCase):
    def test_strips_code_fence_and_quotes(self):
        good, why = prompt_fix._clean('```\n1girl, long hair, standing\n```',
                                      "1girl, long hair, standing")
        self.assertEqual(why, "")
        self.assertEqual(good, "1girl, long hair, standing")

    def test_multiline_keeps_longest_line(self):
        good, _ = prompt_fix._clean(
            "Here you go:\n1girl, right hand up, left hand down, standing\n"
            "Done.", "1girl, standing")
        self.assertEqual(good, "1girl, right hand up, left hand down, standing")


class HookScopeTest(unittest.TestCase):
    """补正只准从跑图台抽卡直达进来，QQ 那条链路一个字节都不许变。

    用户 2026-12-02 第二次拍板：「只有随机抽卡跑图台那个地方需要修改，
    QQ 机器人不需要动，也千万不要改动已有的 AI 辅助生图渠道。」
    所以这里锁死的是**签名默认值**和**谁显式开了它**。
    """

    def test_generate_image_defaults_to_no_fix(self):
        import inspect
        from app.tools.normal import generate_image as gi
        sig = inspect.signature(gi._generate_image)
        self.assertIs(sig.parameters["prompt_fix"].default, False)

    def test_enqueue_defaults_to_no_fix(self):
        import inspect
        from app.features.image import direct_gen as dg
        sig = inspect.signature(dg._enqueue)
        self.assertIs(sig.parameters["prompt_fix"].default, False)

    def test_enqueue_forwards_flag_only_when_asked(self):
        from unittest import mock
        from app.features.image import direct_gen as dg
        with mock.patch.object(dg, "log"), \
                mock.patch("app.tools.normal.generate_image._generate_image",
                           return_value="已排上队") as m:
            dg._enqueue("sty-bowhead", "1girl, standing", "画个女生",
                        prompt_fix=True)
            self.assertTrue(m.call_args.kwargs.get("prompt_fix"))
        with mock.patch.object(dg, "log"), \
                mock.patch("app.tools.normal.generate_image._generate_image",
                           return_value="已排上队") as m:
            dg._enqueue("sty-bowhead", "1girl, standing", "画个女生")
            self.assertNotIn("prompt_fix", m.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
