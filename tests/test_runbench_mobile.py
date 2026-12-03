# -*- coding: utf-8 -*-
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "web", "runbench.html")


def _html():
    with open(PAGE, encoding="utf-8") as f:
        return f.read()


class RunbenchSimpleTest(unittest.TestCase):
    def test_buttons_use_accent_gradient(self):
        # 2026-12-02 用户要求跑图台按「随机抽卡原型」改视觉：主色换成紫，
        # 按钮改成紫→青渐变。原来「按钮只许纯色 var(--accent)」的断言作废。
        html = _html()
        self.assertIn("--accent:#c084fc;", html)
        self.assertIn(
            "linear-gradient(135deg,rgba(192,132,252,.92),rgba(56,189,248,.86))", html)

    def test_head_is_short_and_links_home(self):
        html = _html()
        self.assertIn('<a class="back" href="/">← 回首页</a>', html)
        self.assertIn("点卡片，写一句需求，出图发回 QQ。", html)

    def test_mobile_dialog_input_is_16px(self):
        html = _html()
        self.assertIn(".dlg textarea { font-size: 16px; }", html)

    def test_ids_are_kept(self):
        html = _html()
        # cntPreset / presetGrid 已随「我的预设」一起下线（2026-11-25），
        # 不再要求存在；批量面板的 id 补进来。
        for element_id in ("cntChannel", "channelGrid",
                            "status", "mask", "dTitle", "dSub", "upBox",
                            "upPreview", "upTxt", "upRm", "btnPaste", "dPrompt",
                            "okBar", "dCancel", "dGo", "upFile",
                            "batchPanel", "modeSeg", "slots", "bPrompt",
                            "btnSame", "btnBatchGo", "bStatus", "bFile"):
            self.assertIn('id="%s"' % element_id, html)


if __name__ == "__main__":
    unittest.main()
