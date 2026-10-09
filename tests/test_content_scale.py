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
    """人设第十五节的存在性与关键措辞（防止被误删/改味）。"""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(PROMPT_PATH):
            raise unittest.SkipTest("人设在 gitignore 内，CI 上可能不存在")
        with open(PROMPT_PATH, encoding="utf-8") as f:
            cls.text = f.read()

    def test_section_exists(self):
        self.assertIn("## 十五、内容尺度", self.text)

    def test_private_allows(self):
        sec = self._section15()
        self.assertIn("私聊", sec)
        self.assertIn("允许", sec)

    def test_group_forbidden(self):
        sec = self._section15()
        self.assertIn("群聊", sec)
        self.assertIn("完全禁止", sec)

    def test_hard_lines_cover_private_too(self):
        """未成年与非自愿必须写明「私聊也禁」——这是底线不是尺度。"""
        sec = self._section15()
        for word in ("未成年", "非自愿"):
            self.assertIn(word, sec)
        self.assertIn("私聊群聊都禁", sec)

    def test_section_numbering_unique(self):
        """加新节时容易撞号（我这一轮就先撞过一次十六）。"""
        nums = re.findall(r"^## ([一二三四五六七八九十]+)、", self.text, re.M)
        self.assertEqual(len(nums), len(set(nums)), "章节编号有重复：%r" % nums)

    def _section15(self):
        start = self.text.index("## 十五、内容尺度")
        nxt = self.text.find("\n## ", start + 1)
        return self.text[start:nxt if nxt > 0 else len(self.text)]


class ImageBanScopedTest(unittest.TestCase):
    """原来那句「禁止色情内容」必须限定回「图」，不能继续当写作禁令。"""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(PROMPT_PATH):
            raise unittest.SkipTest("人设不存在")
        with open(PROMPT_PATH, encoding="utf-8") as f:
            cls.text = f.read()

    def test_ban_is_scoped_to_images_and_group(self):
        """原句「生成的内容严格限制，禁止色情内容」没有作用域，
        被模型当成写作禁令。现在应改成只管图、且群聊。"""
        self.assertNotIn("生成的内容严格限制，禁止色情内容", self.text)
        self.assertIn("图的尺度", self.text)

    def test_ban_points_to_section_15(self):
        self.assertIn("见第十五节", self.text)


if __name__ == "__main__":
    unittest.main()
