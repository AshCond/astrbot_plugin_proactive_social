"""v4.3.13：群聊 mN 别名与语尾单调检测回归。"""

from __future__ import annotations

import unittest

from social import group_cadence as cadence


class AliasTest(unittest.TestCase):
    def test_alias_lines_keep_order_and_roles(self):
        rows = cadence.alias_lines([
            {"name": "小A", "text": "周末去爬山吗"},
            {"self": True, "text": "我看天气不错"},
            {"name": "小B", "text": "去啊"},
        ])
        self.assertEqual(rows[0], "m1 小A：周末去爬山吗")
        self.assertEqual(rows[1], "m2 你：我看天气不错")
        self.assertEqual(rows[2], "m3 小B：去啊")

    def test_alias_lines_ignore_bad_input(self):
        self.assertEqual(cadence.alias_lines(None), [])
        self.assertEqual(cadence.alias_lines([None, {"text": "  "}]), [])


class CadenceTest(unittest.TestCase):
    def test_repeated_opening_and_ending(self):
        opening = cadence.cadence_hint(["确实不错呀", "确实挺好", "确实可以"])
        self.assertIn("确实", opening)
        self.assertIn("开头", opening)
        ending = cadence.cadence_hint(["今天真不错", "天气很不错", "你也挺不错"])
        self.assertIn("收尾", ending)

    def test_customer_tone_and_question_tail(self):
        hint = cadence.cadence_hint([
            "不好意思，请问需要什么？",
            "希望对你有帮助吗",
            "有问题随时问我？",
            "欢迎继续问？",
        ])
        self.assertIn("客服腔", hint)
        self.assertIn("问句", hint)

    def test_diverse_short_lines_have_no_hint(self):
        hint = cadence.cadence_hint(["我去买杯奶茶", "刚看完电影", "明天要加班"])
        self.assertEqual(hint, "")


if __name__ == "__main__":
    unittest.main()
