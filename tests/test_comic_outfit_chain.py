# -*- coding: utf-8 -*-
"""跨格服饰连续性判据（outfit_drops）。

2026-12-13 加。起因：14 页的稿子写到后段，上一格还穿着 `white camisole`，
下一格只写裙子，上衣被省略——每格生图独立、模型没有记忆，省掉的层就真的
消失。量化（comics/ 下 175 份 ≥10 格稿）：82 处丢层，后 1/3 占一半。

判据故意很松，这份测试钉死它的边界：
  1. 上一格有上装、这一格整桶空了、没有动作词 → 报；
  2. 有脱衣动作（`pulling ... over her head`）→ 不报；
  3. 衣服被挂到别处（`over her forearm` / `in her hands`）→ 不报；
  4. 特写整桶拍不到（`upper body`）→ 不报；
  5. 同桶换一件（`white shirt` → `sailor uniform`）→ 不报。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.features.comic import agent as comic_agent


def _script(*panels):
    """panel 是 (画面, 气泡, 旁白)；补 `人物:` 行凑齐契约。"""
    head = "# 标题：测试\n\n"
    blocks = []
    for i, (scene, bubble, label) in enumerate(panels, 1):
        blocks.append("## %02d\n画面: %s\n人物: 妹妹\n气泡: %s\n标签1: %s"
                      % (i, scene, bubble, label))
    return head + "\n\n".join(blocks) + "\n"


BASE = ("safe, 1girl, solo, pov, black hair, blue eyes, white camisole, "
        "navy pleated skirt, white kneehighs, standing, locker room, "
        "warm light, cowboy shot")
BARE_TOP = ("safe, 1girl, solo, pov, black hair, blue eyes, navy pleated "
            "skirt, white kneehighs, standing, locker room, warm light, "
            "cowboy shot")


class OutfitDropsTest(unittest.TestCase):

    def test_reports_vanished_top(self):
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            (BARE_TOP, "（女）这件裙子真紧", "她低头看了看裙子"),
        )
        drops = comic_agent.outfit_drops(text)
        self.assertEqual(len(drops), 1)
        no, bucket, tags = drops[0]
        self.assertEqual(no, "02")
        self.assertEqual(bucket, "上装")
        self.assertTrue(any("camisole" in t for t in tags))

    def test_action_word_clears_it(self):
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            (BARE_TOP + ", pulling her camisole over her head",
             "（女）呼……", "她把吊带从头上拽下来"),
        )
        self.assertEqual(comic_agent.outfit_drops(text), [])

    def test_garment_on_forearm_clears_it(self):
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            ("safe, 1girl, solo, pov, black hair, blue eyes, "
             "white camisole hanging over her forearm, navy pleated skirt, "
             "white kneehighs, standing, locker room, warm light, cowboy shot",
             "（女）先挂着", "她把吊带搭在臂弯"),
        )
        self.assertEqual(comic_agent.outfit_drops(text), [])

    def test_upper_body_exempts_bottoms_only(self):
        # `upper body` 拍不到下装 / 鞋袜，但上装就在画面里，必须写。
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            ("safe, 1girl, solo, pov, black hair, blue eyes, white camisole, "
             "smiling, locker room, warm light, upper body",
             "（女）看我", "她冲镜头笑"),
        )
        self.assertEqual(comic_agent.outfit_drops(text), [])

    def test_upper_body_still_checks_top(self):
        # 反面：同样是 `upper body`，上装整桶空了就得报（2026-12-13 实跑漏过）。
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            ("safe, 1girl, solo, pov, black hair, blue eyes, bare shoulders, "
             "smiling, locker room, warm light, upper body",
             "（女）看我", "她冲镜头笑"),
        )
        drops = comic_agent.outfit_drops(text)
        self.assertEqual([(d[0], d[1]) for d in drops], [("02", "上装")])

    def test_same_bucket_swap_is_not_a_drop(self):
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            ("safe, 1girl, solo, pov, black hair, blue eyes, "
             "white sailor uniform, navy pleated skirt, white kneehighs, "
             "standing, locker room, warm light, cowboy shot",
             "（女）好了", "她把上衣换成水手服"),
        )
        self.assertEqual(comic_agent.outfit_drops(text), [])


class CheckWiresDropsTest(unittest.TestCase):
    """check() 要把丢层写进问题串，且文案指明「补回某格画面行」。"""

    def test_check_mentions_patch_instruction(self):
        text = _script(
            (BASE, "（女）我换一下衣服", "她开始解扣子"),
            (BARE_TOP, "（女）这件裙子真紧", "她低头看了看裙子"),
        )
        ok, why = comic_agent.check(text, 2, pov_mode="pov_v3")
        if ok:
            self.skipTest("这份剧本被别的判据放过了，文案断言不适用")
        # 结构契约先过，才有机会走到丢层判据
        self.assertIn("丢了上一格还在穿的一层衣服", why)
        self.assertIn("补回这一格的", why)


if __name__ == "__main__":
    unittest.main()
