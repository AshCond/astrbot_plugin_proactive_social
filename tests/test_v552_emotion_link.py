"""v5.5.2：她自己的情绪接入主动消息发言。"""

import logging
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if (_HERE.parent / "_conf_schema.json").is_file():
    PLUGIN_ROOT = _HERE.parent
else:
    PLUGIN_ROOT = _HERE.parent / "astrbot_plugin_proactive_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("proactive_social_v552_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.engine import SocialEngine  # noqa: E402
from social.generator import _bond_line, _emotion_state_line  # noqa: E402

EMOTION = {
    "available": True,
    "dominant": {"word": "愤怒", "intensity": 0.8, "cause": "TA的话"},
    "mixed": {"word": "失落", "intensity": 0.4, "cause": ""},
    "slight": {"word": "期待", "intensity": 0.2, "cause": ""},
    "tone": "冲、句子短",
    "pad_label": "烦躁不安",
    "summary": "此刻心里明显愤怒（因为TA的话），夹杂失落，微带期待；语气倾向：冲、句子短；这只是底色，不要把它当台词念出来",
}


class EmotionLinkTest(unittest.TestCase):
    def test_brief_emotion_block_is_copied(self):
        u_copy = {}
        SocialEngine._apply_core_brief(u_copy, {"emotion": EMOTION}, None, {})
        self.assertEqual(u_copy["_emotion_state"]["dominant"]["word"], "愤怒")
        self.assertEqual(u_copy["_emotion_state"]["tone"], "冲、句子短")

    def test_emotion_line_uses_her_own_state(self):
        text = _emotion_state_line({"_emotion_state": EMOTION})
        self.assertIn("主导是愤怒", text)
        self.assertIn("夹杂失落", text)
        self.assertIn("微带期待", text)
        self.assertIn("语气倾向：冲、句子短", text)
        self.assertIn("底色：烦躁不安", text)
        self.assertIn("不要报出情绪词", text)

    def test_missing_emotion_block_is_silent(self):
        self.assertEqual(_emotion_state_line({}), "")
        self.assertEqual(_emotion_state_line({"_emotion_state": {"available": False}}), "")
        self.assertEqual(_emotion_state_line({"_emotion_state": {"available": True, "dominant": {}}}), "")

    def test_mood_tag_is_her_own_state_not_peer_state(self):
        text = _bond_line({"_mood_tag": "有点厌烦", "_label": "眷恋"})
        self.assertIn("你这会儿的状态是有点厌烦", text)
        self.assertNotIn("TA这会儿的状态", text)

    def test_emotion_block_takes_precedence_over_mood_tag(self):
        text = _bond_line({"_mood_tag": "心情很好", "_emotion_state": EMOTION, "_label": "眷恋"})
        self.assertNotIn("你这会儿的状态是心情很好", text)
        self.assertIn("眷恋", text)


if __name__ == "__main__":
    unittest.main()
