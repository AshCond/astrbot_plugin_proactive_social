"""v4.3.11：主动消息记录要能看到念头、来源和证据。"""

from __future__ import annotations

import contextlib
import inspect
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

from social.engine import SocialEngine  # noqa: E402


class _FakeState:
    def __init__(self):
        self.users = {
            "b1": {
                "u1": {
                    "name": "小A",
                    "proactive_log": [
                        {
                            "ts": 100.0,
                            "text": "你今天面试怎么样",
                            "why": "模拟用户消息触发（说好的事）：问她面试",
                            "thought": {
                                "summary": "问她面试",
                                "source": "说好的事",
                                "evidence": {
                                    "facts": ["她说今天面试"],
                                    "sources": ["cue"],
                                },
                            },
                        }
                    ],
                }
            }
        }

    def recent_proactive(self, bid, uid, now):
        return list(self.users[bid][uid].get("proactive_log") or [])

    def bot(self, bid):
        return {"users": self.users.get(bid, {})}

    def user(self, bid, uid):
        return self.users[bid][uid]


class _FakeEngine:
    proactive_log_text = SocialEngine.proactive_log_text

    def __init__(self):
        self.state = _FakeState()

    def _time(self):
        return 10000.0

    def _account_scopes(self):
        return [("b1", "plat")]

    def _account_scope(self, *a, **k):
        return contextlib.nullcontext()

    def _stamp_text(self, ts, bid):
        return "2026-01-01 12:00"

    def _bot_label(self, bid):
        return "测试角色"


class PreviewWiringTest(unittest.TestCase):
    def test_simulated_preview_stays_in_preview_not_speak(self):
        self.assertIn("模拟主动消息预览", inspect.getsource(SocialEngine._preview_one))
        self.assertNotIn("模拟主动消息预览", inspect.getsource(SocialEngine._speak_inner))


class ThoughtDisplayTest(unittest.TestCase):
    def test_log_shows_thought_source_and_evidence(self):
        text = _FakeEngine().proactive_log_text("", bid="b1", platform="plat")
        self.assertIn("你今天面试怎么样", text)
        self.assertIn("念头：问她面试", text)
        self.assertIn("来源：说好的事", text)
        self.assertIn("证据：她说今天面试", text)


if __name__ == "__main__":
    unittest.main()
