"""v5.2.2：主动社交生成提示里的旧间隔来源全部封口。"""

from __future__ import annotations

import json
import logging
import sys
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if "astrbot" not in sys.modules:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("proactive_social_test")
    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.MessageChain = type("MessageChain", (), {})
    api.event = event_mod
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event_mod})

from social import generator, sanitize  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

ERROR_TEXT = "全局联系错误，稍后或等待"


class _Cfg:
    context_inject_count = 8


class _GenerationStub:
    cfg = _Cfg()


class SanitizeSourceTest(unittest.TestCase):
    def test_stale_gap_is_neutralized_but_sleep_is_kept(self):
        self.assertTrue(sanitize.has_stale_gap_mention("你这一走就是四个钟头"))
        self.assertFalse(sanitize.has_stale_gap_mention("昨晚只睡了四个钟头"))
        self.assertEqual(
            sanitize.sanitize_her_prompt_text("你这一走就是四个钟头"),
            "你这一走就是很久",
        )
        self.assertEqual(
            sanitize.sanitize_her_prompt_text("昨晚只睡了四个钟头"),
            "昨晚只睡了四个钟头",
        )
        self.assertEqual(sanitize.sanitize_her_prompt_text(ERROR_TEXT), "")

    def test_user_record_migration_neutralizes_her_old_gap(self):
        user = {
            "conversation": [
                {"dir": "in", "text": "我回来了"},
                {"dir": "out", "text": "你这一走就是四个钟头"},
                {"dir": "out", "text": "昨晚只睡了四个钟头"},
            ],
            "proactive_log": [
                {"text": "出去了四个钟头"},
                {"text": "晚上好"},
            ],
            "last_spoken_text": "出去了四个钟头",
            "mind_state": {"last_sent_text": "你这一走就是四个钟头"},
        }
        self.assertTrue(sanitize.sanitize_user_record(user))
        texts = [row["text"] for row in user["conversation"]]
        self.assertEqual(texts, ["我回来了", "你这一走就是很久", "昨晚只睡了四个钟头"])
        self.assertEqual(
            [row["text"] for row in user["proactive_log"]],
            ["出去了很久", "晚上好"],
        )
        self.assertEqual(user["last_spoken_text"], "出去了很久")
        self.assertEqual(user["mind_state"]["last_sent_text"], "你这一走就是很久")

    def test_prompt_target_fields_are_sanitized(self):
        u_copy = {
            "last_spoken_text": "你这一走就是四个钟头",
            "_recent_proactive": [
                "出去了四个钟头",
                "昨晚只睡了四个钟头",
                ERROR_TEXT,
            ],
        }
        sanitize.sanitize_prompt_target(u_copy)
        self.assertEqual(u_copy["last_spoken_text"], "你这一走就是很久")
        self.assertEqual(
            u_copy["_recent_proactive"],
            ["出去了很久", "昨晚只睡了四个钟头"],
        )


class GenerationPromptSourceTest(unittest.TestCase):
    def test_generation_conversation_sanitizes_both_sources(self):
        ledger = {
            "conversation": [
                {"dir": "out", "text": "你这一走就是四个钟头", "ts": 2},
                {"dir": "out", "text": "昨晚只睡了四个钟头", "ts": 3},
                {"dir": "in", "text": "我回来了", "ts": 4},
            ],
        }
        session = [
            {"dir": "out", "text": "出去了四个钟头"},
            {"dir": "in", "text": "还在吗"},
        ]
        out = SocialEngine._generation_conversation(_GenerationStub(), ledger, session)
        joined = "\n".join(str(row.get("text", "")) for row in out)
        self.assertNotIn("你这一走就是四个钟头", joined)
        self.assertNotIn("出去了四个钟头", joined)
        self.assertIn("出去了很久", joined)
        self.assertIn("昨晚只睡了四个钟头", joined)

    def test_format_conversation_and_dialogue_lines_sanitize_her_lines(self):
        lines = generator.MessageGenerator._format_conversation(
            [
                {"dir": "out", "text": "你这一走就是四个钟头"},
                {"dir": "out", "text": ERROR_TEXT},
                {"dir": "in", "text": "我回来了"},
                {"dir": "out", "text": "昨晚只睡了四个钟头"},
            ],
            10,
        )
        self.assertNotIn("四个钟头", lines.replace("只睡了四个钟头", ""))
        self.assertIn("你这一走就是很久", lines)
        self.assertIn("只睡了四个钟头", lines)
        self.assertNotIn("全局联系错误", lines)

    def test_own_style_block_skips_gap_but_keeps_normal_sleep_line(self):
        block = generator._own_style_block({
            "_own_style": ["路上慢点", "出去了四个钟头", "只睡了四个钟头"],
        })
        self.assertIn("路上慢点", block)
        self.assertIn("只睡了四个钟头", block)
        self.assertNotIn("出去了四个钟头", block)


class SessionHistoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_load_session_history_neutralizes_assistant_gap(self):
        class _Conv:
            history = json.dumps([
                {"role": "assistant", "content": "你这一走就是四个钟头"},
                {"role": "assistant", "content": ERROR_TEXT},
                {"role": "user", "content": "我回来了"},
            ], ensure_ascii=False)

        class _CM:
            async def get_curr_conversation_id(self, umo):
                return "c1"

            async def get_conversation(self, umo, cid):
                return _Conv()

        stub = types.SimpleNamespace(
            cfg=_Cfg(),
            context=types.SimpleNamespace(conversation_manager=_CM()),
        )
        rows = await SocialEngine._load_session_history(stub, "umo")
        texts = [row["text"] for row in rows]
        self.assertEqual(texts, ["你这一走就是很久", "我回来了"])


if __name__ == "__main__":
    unittest.main()
