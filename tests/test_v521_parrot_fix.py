"""v5.2.1：复读证据与报错文案污染的回归测试。"""

from __future__ import annotations

import logging
import sys
import tempfile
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

from social import generator, sanitize, thoughts  # noqa: E402
from social.mind.pipeline import MindPipeline  # noqa: E402
from social.state import SocialState  # noqa: E402

ERROR_TEXT = "全局联系错误，稍后或等待"


class _Thought:
    thought_id = "t1"
    kind = "share"
    summary = "今天路过那家店"
    dedupe_key = "k1"
    source = "日常"
    opportunity = types.SimpleNamespace(opportunity_id="o1", expires_at=1_800_003_600.0)
    evidence = types.SimpleNamespace(to_dict=lambda: {})


class _Engine:
    def _moment_of(self, bid, now):
        import datetime
        return datetime.datetime.fromtimestamp(now)


class SanitizeTest(unittest.TestCase):
    def test_predicates(self):
        self.assertTrue(sanitize.is_error_reply(ERROR_TEXT))
        self.assertTrue(sanitize.is_unusable_reply(
            "(Model response will be rendered here)",
        ))
        self.assertFalse(sanitize.is_error_reply("我今天有点累"))
        self.assertTrue(sanitize.contains_gap_duration("出去了四个钟头"))
        self.assertTrue(sanitize.contains_gap_duration("他一天没回我"))
        self.assertFalse(sanitize.contains_gap_duration("昨天聊到很晚"))

    def test_outbound_error_rows_are_removed_on_sanitize(self):
        user = {
            "last_message": "我回来了",
            "conversation": [
                {"dir": "in", "text": "我回来了"},
                {"dir": "out", "text": ERROR_TEXT},
                {"dir": "out", "text": "出去了四个钟头"},
            ],
            "proactive_log": [
                {"text": ERROR_TEXT},
                {"text": "晚上好"},
            ],
            "last_spoken_text": ERROR_TEXT,
            "mind_state": {"last_sent_text": ERROR_TEXT},
            "topics": [ERROR_TEXT, "面试"],
        }
        self.assertTrue(sanitize.sanitize_user_record(user))
        texts = [row["text"] for row in user["conversation"]]
        self.assertEqual(texts, ["我回来了", "出去了很久"])
        self.assertEqual([row["text"] for row in user["proactive_log"]], ["晚上好"])
        self.assertEqual(user["last_spoken_text"], "")
        self.assertEqual(user["mind_state"]["last_sent_text"], "")
        self.assertEqual(user["topics"], ["面试"])


class StateWriteTest(unittest.TestCase):
    def test_record_spoken_ignores_error_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = SocialState(str(Path(tmp) / "state.json"))
            u = st.user("b", "u")
            u["conversation"] = []
            st.record_spoken("b", "u", ERROR_TEXT)
            self.assertEqual(u["conversation"], [])
            self.assertFalse(u.get("last_spoken_text"))

    def test_record_outgoing_does_not_persist_error_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = SocialState(str(Path(tmp) / "state.json"))
            u = st.record_outgoing("b", "u", ERROR_TEXT, "share")
            self.assertEqual(u.get("last_spoken_text"), "")
            for row in u.get("conversation") or []:
                self.assertNotIn("全局联系错误", row.get("text", ""))
            for row in u.get("proactive_log") or []:
                self.assertNotIn("全局联系错误", row.get("text", ""))

    def test_mind_last_sent_text_filters_error(self):
        pipe = MindPipeline(types.SimpleNamespace(
            cfg=types.SimpleNamespace(mind_pipeline_enabled=True),
            _time=lambda: 1_000_000.0,
        ))
        user = {}
        pipe.post_send("b", "u", user, [ERROR_TEXT])
        state = user.get("mind_state") or {}
        self.assertEqual(state.get("last_sent_text"), "")


class PromptEvidenceTest(unittest.TestCase):
    def test_conversation_evidence_excludes_her_stale_gap_words(self):
        u_copy = {
            "name": "阿明",
            "_own_style": ["路上慢点", "出去了四个钟头", ERROR_TEXT],
            "conversation": [
                {"dir": "in", "text": "今天路上好堵"},
                {"dir": "out", "text": "出去了四个钟头"},
                {"dir": "out", "text": ERROR_TEXT},
                {"dir": "out", "text": "那你早点休息吧"},
            ],
            "_brief": {"day": {"doing": "在整理房间"}},
        }
        prompt = thoughts.compose_simulated_message(
            _Engine(), thought=_Thought(), u_copy=u_copy, u={},
            now=1_000_000.0, bid="b", uid="u",
        )
        self.assertIn("那你早点休息吧", prompt)
        self.assertIn("今天路上好堵", prompt)
        self.assertIn("路上慢点", prompt)
        self.assertNotIn("四个钟头", prompt)
        self.assertNotIn("全局联系错误", prompt)

    def test_own_style_block_skips_polluted_samples(self):
        block = generator._own_style_block({
            "_own_style": ["路上慢点", "出去了四个钟头", ERROR_TEXT],
        })
        self.assertIn("路上慢点", block)
        self.assertNotIn("四个钟头", block)
        self.assertNotIn("全局联系错误", block)


if __name__ == "__main__":
    unittest.main()
