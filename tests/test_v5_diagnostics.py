"""v5.0.0 Stage 6 只读诊断回归。

诊断方法不得推进状态机、不得 mark_dirty、不得调用 LLM；不输出用户原文。
"""

from __future__ import annotations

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
    api.logger = logging.getLogger("autonomous_social_test")
    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.MessageChain = type("MessageChain", (), {})
    api.event = event_mod
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event_mod})

from social import diagnostics, intent_record  # noqa: E402
from social.engine import SocialEngine  # noqa: E402
from social.speaking_pipeline import _log_suppressed  # noqa: E402


class _State:
    def __init__(self, user=None):
        self.data = {}
        self._user = user or {}
        self.dirty = 0

    def find_user(self, bid, uid):
        return self._user if (bid, uid) == ("b1", "u1") else None

    def mark_dirty(self):
        self.dirty += 1


class _Engine:
    def __init__(self, state):
        self.state = state
        self.calls = []

    def _time(self):
        self.calls.append("time")
        return 1_700_000_000.0


class DebugLastDecisionTest(unittest.TestCase):
    def test_simulated_track_shows_pending_and_guard(self):
        intent_record.record(
            _State(), action="sent", bid="b1", uid="u1",
            intent="由头原文", text="用户原文", code="sent",
        )
        state = _State({"pending_simulated": {"turn_id": "turn-9"}, "mind_state": {"state": "drafting"}})
        state.data = {"intent_records": [{
            "at": 1_700_000_000.0, "bid": "b1", "uid": "u1",
            "intent": "由头原文", "text": "用户原文", "action": "sent", "code": "sent",
        }]}
        line = diagnostics.debug_last_decision(_Engine(state), "b1", "u1")
        self.assertIn("轨道=simulated", line)
        self.assertIn("turn_id=turn-9", line)
        self.assertIn("护栏=通过", line)
        self.assertIn("注入块=[simulated]", line)
        self.assertNotIn("用户原文", line)
        self.assertNotIn("由头原文", line)

    def test_legacy_track_shows_block_code(self):
        state = _State({})
        state.data = {"intent_records": [{
            "at": 1_700_000_000.0, "bid": "b1", "uid": "u1",
            "action": "blocked", "code": "quiet_hours", "detail": "quiet",
        }]}
        line = diagnostics.debug_last_decision(_Engine(state), "b1", "u1")
        self.assertIn("轨道=legacy", line)
        self.assertIn("护栏=拦截(quiet_hours)", line)
        self.assertIn("注入块=[legacy]", line)

    def test_diagnostic_is_read_only(self):
        state = _State({"pending_simulated": {"turn_id": "t1"}})
        engine = _Engine(state)
        diagnostics.debug_last_decision(engine, "b1", "u1")
        self.assertEqual(state.dirty, 0, "诊断不得写脏状态")
        before = dict(state.data)
        diagnostics.debug_last_decision(engine, "missing", "nobody")
        self.assertEqual(state.data, before, "诊断不得向状态写入记录")
        self.assertEqual(engine.calls, [], "诊断不得推进时钟或状态机")

    def test_empty_unknown_returns_unknown(self):
        line = diagnostics.debug_last_decision(_Engine(_State()), "b1", "u1")
        self.assertIn("轨道=未知", line)
        self.assertIn("暂无记录", line)


class LoggingGovernanceTest(unittest.TestCase):
    def test_suppressed_gate_names_stage_exception_and_ids(self):
        with self.assertLogs(level="DEBUG") as caught:
            _log_suppressed("rhythm_gate", ValueError("boom"), bid="b1", uid="u1")
        joined = "\n".join(caught.output)
        self.assertIn("[autonomous_social][speak:rhythm_gate]", joined)
        self.assertIn("ValueError: boom", joined)
        self.assertIn("bid=b1 uid=u1", joined)

    def test_engine_exposes_read_only_debug_method(self):
        self.assertTrue(callable(getattr(SocialEngine, "debug_last_decision", None)))


if __name__ == "__main__":
    unittest.main()
