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

    def test_private_channel_favorites_are_wired(self):
        # 2026-12-21：私聊跑图台加画风收藏。收藏存 localStorage（按稳定
        # private.QQ 键），与抽卡提示词卡收藏和分组/抽卡渠道键分开，不互相覆盖。
        html = _html()
        self.assertIn("runbench.chanfav.v1:", html)
        self.assertIn("♥ 我的收藏", html)
        self.assertIn("function toggleChanFav", html)
        self.assertIn("if(!isPrivate) return \"\";", html)
        self.assertIn('var CHANKEY = "runbench.gacha.chan:" + KID;', html)
        self.assertNotIn('var GKEY = "runbench.gacha.chan:"', html)

    def test_private_token_persistence_is_wired(self):
        # 2026-12-21：私聊本机长期令牌。device_k 存 localStorage，URL 失效时
        # 换候选重试；群聊/非 private 键不读写。
        html = _html()
        self.assertIn("runbench.device.v1:", html)
        self.assertIn("runbench.device.last", html)
        self.assertIn("device_k", html)
        self.assertIn("function loadDeviceToken", html)
        self.assertIn("function loadCheck", html)
        self.assertIn('kid.indexOf("private.") !== 0', html)

    def test_prompt_clear_buttons_are_wired(self):
        # 2026-12-22：提示词框加一键清空（单图弹窗 + 批量面板）。
        html = _html()
        self.assertIn('id="btnClear"', html)
        self.assertIn('id="btnClearB"', html)
        self.assertIn('$("btnClear").addEventListener("click"', html)
        self.assertIn('$("btnClearB").addEventListener("click"', html)
        self.assertIn('ta.value = "";', html)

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
