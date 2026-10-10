"""内容尺度：场景标记 + 人设第十五节的一致性。

**为什么这个测试值得写**：人设里「私聊放成人向 / 群聊完全禁止」这条规则，
模型唯一能知道自己在哪种场景的途径就是 `scene_marker`。这个函数要是返回反了、
或者哪天被重构挪走，模型就会在**群聊里**照「私聊可以写」的那半截理解写正文——
该静音的场合出声，是这里最坏的一种错。所以它必须被钉住。
"""

import os
import re
import sys
import unittest

sys.path.insert(0, ".")

from app import qq_bot  # noqa: E402

PROMPT_PATH = os.path.join("agents", "qq", "prompt.md")


class SceneMarkerTest(unittest.TestCase):
    def test_private_says_private(self):
        m = qq_bot.scene_marker("private")
        self.assertIn("私聊", m)
        self.assertNotIn("群聊", m)

    def test_group_says_group(self):
        m = qq_bot.scene_marker("group")
        self.assertIn("群聊", m)
        self.assertNotIn("私聊", m)

    def test_group_marker_forbids_explicitly(self):
        """群聊标记必须**明说不许**——只写「这是群聊」不够，
        模型可能不把「有第三人」联系到「所以不能写」。"""
        m = qq_bot.scene_marker("group")
        self.assertTrue("不出" in m or "禁止" in m or "不写" in m)

    def test_private_marker_does_not_forbid(self):
        """私聊标记不能带禁令词，否则等于把私聊也堵上。"""
        m = qq_bot.scene_marker("private")
        for word in ("禁止", "不出", "不许", "严格拒绝"):
            self.assertNotIn(word, m)

    def test_both_point_to_section_15(self):
        """两个标记都要指向人设里的尺度节，模型才知道去哪读细则。"""
        self.assertIn("第十五节", qq_bot.scene_marker("private"))
        self.assertIn("第十五节", qq_bot.scene_marker("group"))


class PersonaSection15Test(unittest.TestCase):
    """人设内容尺度节 —— **2026-10-10 起放宽为「存在即可，不锁措辞」**。

    背景：2026-10-09 我写过一版「十五、内容尺度（私聊放 / 群聊禁）」，
    2026-10-10 用户**自己重写了整份人设**（压缩版 2470 字），把我那节删掉、
    改成「私人服务、无内容限制」。这属于**用户对人设的直接决定**，
    测试不该反过来锁死用户的措辞——否则用户每次改人设都要来修测试。

    所以这里只保留两条**结构**断言（节不撞号、不被清空），
    措辞与具体规则**交给人设文件自己**，不再钉死。
    场景规则的**代码**部分（scene_marker）仍被 SceneMarkerTest 严格钉住。
    """

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(PROMPT_PATH):
            raise unittest.SkipTest("人设在 gitignore 内，机器上可能不存在")
        with open(PROMPT_PATH, encoding="utf-8") as f:
            cls.text = f.read()

    def test_persona_not_empty(self):
        self.assertGreater(len(self.text.strip()), 200)

    def test_section_numbering_unique(self):
        """加新节时容易撞号（我 2026-10-09 就先撞过一次十六）。"""
        nums = re.findall(r"^## ([一二三四五六七八九十]+)、", self.text, re.M)
        self.assertEqual(len(nums), len(set(nums)), "章节编号有重复：%r" % nums)


class ImageBanScopedTest(unittest.TestCase):
    """旧的无作用域禁令不该复活。

    2026-10-09 之前那句「生成的内容严格限制，禁止色情内容」挂在生图段落下、
    却没写作用域，被模型当成了**写作**禁令。我改成「图的尺度 + 群聊」。
    2026-10-10 用户重写人设，整句都没了 → 这条只剩「别让它复活」的意义。

    这里**不再断言具体新措辞**（用户有权随时改人设），只钉住那条坏句子
    不回来。它一回来，写作就会被莫名堵死。
    """

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(PROMPT_PATH):
            raise unittest.SkipTest("人设不存在")
        with open(PROMPT_PATH, encoding="utf-8") as f:
            cls.text = f.read()

    def test_unscoped_ban_does_not_come_back(self):
        self.assertNotIn("生成的内容严格限制，禁止色情内容", self.text)


if __name__ == "__main__":
    unittest.main()
