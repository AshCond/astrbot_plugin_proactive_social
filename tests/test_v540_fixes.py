"""v5.4.0：称呼映射、模拟注入残留过滤、正在聊保护与整轮全局上限。"""
from __future__ import annotations

import asyncio
import datetime
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
_PLUGIN_ROOT = _HERE.parent
if "astrbot" not in sys.modules:
    _astrbot = types.ModuleType("astrbot")
    _api = types.ModuleType("astrbot.api")
    _api.logger = logging.getLogger("proactive_social_v540_test")
    _event = types.ModuleType("astrbot.api.event")
    _event.MessageChain = object
    _api.event = _event
    _astrbot.api = _api
    sys.modules.update({"astrbot": _astrbot, "astrbot.api": _api, "astrbot.api.event": _event})
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from social import thoughts  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402
from social.generator import _dialogue_lines  # noqa: E402
from social.sanitize import is_simulated_trigger_text  # noqa: E402
from social.state import SocialState  # noqa: E402


class _NullCore:
    def read_root(self):
        return None

    def bot_self_state(self, bid, root=None):
        return None


class _NullSignals:
    def set_ignored_streak(self, *a, **k):
        pass

    def note_ignored(self, *a, **k):
        pass

    def set_role_count(self, *a, **k):
        pass

    def beat(self):
        pass


class _MultiBotEngine:
    """两个角色各有一个候选：全局上限 1 时整轮只能发出 1 条。"""

    try_once = SocialEngine.try_once
    _user_lock = SocialEngine._user_lock
    _persist_metrics = SocialEngine._persist_metrics
    _candidate_sort_key = SocialEngine._candidate_sort_key

    def __init__(self, budget=1):
        self.cfg = SocialConfig.from_astrbot({})
        self.cfg.enabled = True
        self.cfg.group_icebreak_enabled = False
        self.cfg.group_topic_enabled = False
        self.cfg.max_sends_per_round = budget
        self.cfg.batch_send_concurrency = 2
        self.state = SocialState(os.path.join(tempfile.mkdtemp(), "state.json"))
        self.core = _NullCore()
        self.signals = _NullSignals()
        self._user_locks = {}
        self._last_flush = 1.0
        self._m = {}
        self.sent = []
        self._anchors = {}
        for bid in ("bot1", "bot2"):
            bot = self.state.bot(bid)
            bot.setdefault("users", {})
            uid = "u1" if bid == "bot1" else "u2"
            bot["users"][uid] = {"umo": f"aiocqhttp:FriendMessage:{uid}"}
            self._anchors[(bid, uid)] = (uid, bot["users"][uid], {"about": "x"})
        self.state.mark_dirty()

    def _promise_pick(self, *a, **k):
        return []

    def _intimacy_pick(self, *a, **k):
        return []

    def settle_minds(self, bid, *a, **k):
        return [(uid, u, 2.0) for (b, uid), (uid2, u, _a) in self._anchors.items() if b == bid]

    def _anchor_pick(self, user, *a, **k):
        for _bid, (uid, candidate, anchor) in self._anchors.items():
            if candidate is user:
                return [anchor]
        return []

    def _thread_pick(self, *a, **k):
        return None

    def _loop_pick(self, *a, **k):
        return None

    def _closer_pick(self, *a, **k):
        return None

    def _greet_pick(self, *a, **k):
        return []

    def _count_block(self, *a, **k):
        pass

    def _note_decision(self, *a, **k):
        pass

    def log(self, *a, **k):
        pass

    def _time(self):
        return 1_700_000_000.0

    def _moment_of(self, bid, now):
        return datetime.datetime(2023, 11, 15, 14, 0)

    def _core_last_interaction(self, root, bid, uid):
        return 0.0

    def gate_reason(self, bid, uid, user, now, body):
        return ""

    async def _speak(self, bid, uid, u, urge, now, *, allow_veto=True, preset=None,
                     require_about_peer=False):
        await asyncio.sleep(0)
        self.sent.append((bid, uid))
        return True, "ok"


class GlobalRoundCapTest(unittest.TestCase):
    def _run_round(self, engine):
        with patch("social.engine.random.uniform", return_value=0.0):
            asyncio.new_event_loop().run_until_complete(engine.try_once())

    def test_one_send_across_all_bots(self):
        engine = _MultiBotEngine(budget=1)
        self._run_round(engine)
        self.assertEqual(len(engine.sent), 1, engine.sent)

    def test_budget_two_is_total_not_per_bot(self):
        engine = _MultiBotEngine(budget=2)
        self._run_round(engine)
        self.assertLessEqual(len(engine.sent), 2, engine.sent)
        self.assertEqual(len({uid for _bid, uid in engine.sent}), len(engine.sent), engine.sent)


class SimulatedMarkerTest(unittest.TestCase):
    def test_marker_detection_and_dialogue_filter(self):
        fake = "【角色自己的起念背景，不是对方消息，也不是要照念的台词。】\n现在是 12:00"
        self.assertTrue(is_simulated_trigger_text(fake))
        rows = [
            {"dir": "in", "text": fake},
            {"dir": "in", "text": "真实的一句"},
        ]
        self.assertEqual(
            _dialogue_lines(rows, 8, 100, own="我", peer="对方"),
            ["  对方：真实的一句"],
        )
        self.assertEqual(thoughts._conversation_rows({"conversation": rows}), [
            {"dir": "in", "text": "真实的一句", "ts": 0.0}
        ])


class HotChatGuardTest(unittest.TestCase):
    def test_simulated_trigger_is_blocked_while_chat_is_active(self):
        class Stub:
            def _time(self):
                return 1000.0

        u = {"last_seen": 970.0, "umo": "aiocqhttp:FriendMessage:u1"}
        with patch.object(SocialEngine, "_quiet_send_block", lambda *a, **k: ""), \
                patch.object(SocialEngine, "_private_proactive_gate", lambda *a, **k: ("", "")):
            ok, why = asyncio.new_event_loop().run_until_complete(
                SocialEngine._speak_simulated(
                    Stub(), "b1", "u1", u, {}, "aiocqhttp:FriendMessage:u1", 1000.0
                )
            )
        self.assertFalse(ok)
        self.assertIn("刚聊上", why)


if __name__ == "__main__":
    unittest.main()
