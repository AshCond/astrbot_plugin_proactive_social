"""v4.3.10：模拟用户消息、Thought、未完话头与群读空气的基础回归。"""

from __future__ import annotations

import asyncio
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

from social import group_air, open_items, simulated_message, thoughts  # noqa: E402


class _FakeEvent:
    def __init__(self):
        self.is_wake = False
        self.is_at_or_wake_command = False
        self._extras = {}
        self.message_str = "群里在聊什么"
        self.unified_msg_origin = "plat:GroupMessage:g1"

    def get_extra(self, name, default=None):
        return self._extras.get(name, default)

    def set_extra(self, name, value):
        self._extras[name] = value

    def get_sender_name(self):
        return "群友"


class SimulatedDeliveryTest(unittest.TestCase):
    def _patch_classes(self):
        class Plain:
            def __init__(self, text):
                self.text = text

        class Member:
            def __init__(self, user_id, nickname=""):
                self.user_id = user_id
                self.nickname = nickname

        class Msg:
            def __init__(self):
                self.timestamp = 0

        class MType:
            GROUP_MESSAGE = "GroupMessage"
            FRIEND_MESSAGE = "FriendMessage"

        return Msg, Member, MType, Plain

    def test_deliver_creates_event_with_flags_and_meta(self):
        Msg, Member, MType, Plain = self._patch_classes()
        events = []

        class Adapter:
            def create_event(self, abm):
                ev = _FakeEvent()
                ev.abm = abm
                return ev

            def commit_event(self, ev):
                ev.committed = True
                events.append(ev)

        class Ctx:
            def get_platform_inst(self, pid):
                return Adapter()

        old = simulated_message._classes
        simulated_message._classes = lambda: (Msg, Member, MType, Plain)
        try:
            ok, err = asyncio.run(
                simulated_message.deliver(
                    Ctx(), umo="plat:FriendMessage:10001", text="模拟消息",
                    bot_id="bot1", uid="10001", sender_name="小A",
                    meta={"summary": "测试"},
                )
            )
        finally:
            simulated_message._classes = old
        self.assertTrue(ok, err)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(ev.get_extra(simulated_message.SIM_EXTRA))
        self.assertEqual(ev.get_extra(simulated_message.SIM_META), {"summary": "测试"})
        self.assertEqual(ev.abm.sender.user_id, "10001")
        self.assertEqual(ev.abm.message[0].text, "模拟消息")
        self.assertTrue(ev.committed)


class OpenItemsTest(unittest.TestCase):
    def test_add_note_select_and_review(self):
        u = {}
        item = open_items.add(u, "问她面试怎么样", source="cue", now=100.0)
        self.assertIsNotNone(item)
        self.assertTrue(open_items.note_incoming(u, "嗯嗯", 200.0))
        self.assertTrue(item["awaiting_review"])
        self.assertEqual(open_items.select_for_prompt(u, 300.0)["id"], item["id"])

        class Gen:
            async def review_open_item(self, umo, text, reply):
                return {"action": "complete"}

        class Engine:
            generator = Gen()

        changed = asyncio.run(open_items.review_pending(Engine(), "u", u, 400.0))
        self.assertEqual(changed, 1)
        self.assertEqual(item["status"], "done")
        self.assertFalse(item["awaiting_review"])

    def test_add_dedupes_and_caps(self):
        u = {}
        open_items.add(u, "同一件事", now=1.0)
        open_items.add(u, "同一件事", now=2.0)
        self.assertEqual(len(open_items.items(u)), 1)
        for i in range(5):
            open_items.add(u, "不同的事" + str(i), now=10.0 + i)
        self.assertEqual(len(open_items.items(u)), open_items.OPEN_ITEM_MAX)


class ThoughtTest(unittest.TestCase):
    def test_cue_becomes_thought_and_dedupes(self):
        engine = types.SimpleNamespace()
        u = {"cue": "问她今天面试的结果", "cue_due": 50.0, "umo": "plat:FriendMessage:10001"}
        u_copy = {"name": "小A", "umo": "plat:FriendMessage:10001", "conversation": []}
        thought = thoughts.build_thought(engine, bid="b", uid="u", u=u, u_copy=u_copy, now=100.0)
        self.assertIsNotNone(thought)
        self.assertEqual(thought.source, "说好的事")
        self.assertIn("面试", thought.summary)

        u["thought_history"] = [{"key": thought.dedupe_key, "at": 100.0}]
        second = thoughts.build_thought(engine, bid="b", uid="u", u=u, u_copy=u_copy, now=101.0)
        self.assertIsNone(second, "同一件事 7 天内不说第二次；没有新证据就不硬找话")

        prompt = thoughts.compose_simulated_message(
            engine, thought=thought, u_copy=u_copy, u=u, now=100.0, bid="b", uid="u"
        )
        self.assertIn("起念依据", prompt)
        self.assertIn("不是要照念的台词", prompt)
        self.assertIn("不要复述摘要", prompt)


class GroupAirTest(unittest.TestCase):
    def test_reply_decision_wakes_normal_reply_chain(self):
        class Engine:
            cfg = types.SimpleNamespace(
                group_air_enabled=True, allow_group_chat=True, group_air_gap_seconds=60
            )
            state = types.SimpleNamespace(
                known_bot_ids=lambda: set(),
                is_group_blocked=lambda *a: False,
                group=lambda *a: {},
                bot=lambda *a: {},
            )
            generator = types.SimpleNamespace()
            _m = {}
            def _detect_is_group(self, event): return True
            def _group_allowed(self): return True
            def _get_bot_id(self, event): return "bot1"
            def _get_group_id(self, event): return "g1"
            def _get_sender_id(self, event): return "u1"
            def _time(self): return 1000.0
            def _moment_of(self, bid, now):
                import datetime
                return datetime.datetime(2026, 1, 1, 12, 0)
            def _group_daily_exhausted(self, bid, today): return False
            def _build_group_ctx(self, bid, gid, group): return {}
            async def _persona(self, umo, bid): return ("她", "人格")
            def _clock_offset_for(self, bid): return 0.0
            def _note_decision(self, *a, **k): pass
            def log(self, *a, **k): pass

        async def decision(**kwargs):
            return {"reply": True, "why": "接得上", "strategy": "自然接话"}

        Engine.generator.group_interject_decision = decision
        ev = _FakeEvent()
        ok = asyncio.run(group_air.maybe_interject(Engine(), ev))
        self.assertTrue(ok)
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(ev.get_extra(simulated_message.GROUP_AIR_EXTRA))

    def test_group_binding_blocks_interjection_before_model(self):
        called = []

        class Engine:
            cfg = types.SimpleNamespace(
                group_air_enabled=True, allow_group_chat=True, group_air_gap_seconds=60
            )
            state = types.SimpleNamespace(
                known_bot_ids=lambda: set(),
                is_group_blocked=lambda *a: False,
                group=lambda *a: {},
                bot=lambda *a: {},
            )
            generator = types.SimpleNamespace()
            _m = {}

            def _detect_is_group(self, event): return True
            def _group_allowed(self): return True
            def _get_bot_id(self, event): return "bot1"
            def _get_group_id(self, event): return "g1"
            def _get_sender_id(self, event): return "u1"
            def _time(self): return 1000.0
            def _moment_of(self, bid, now):
                import datetime
                return datetime.datetime(2026, 1, 1, 12, 0)
            def _group_daily_exhausted(self, bid, today): return False
            async def _group_binding_block(self, bid, gid):
                return "群 g1 绑定给了别的角色，本角色在群里只回话不主动"
            async def group_interject_decision(self, **kwargs):
                called.append(kwargs)
                return {"reply": True, "why": "不应该走到模型"}

        ev = _FakeEvent()
        ok = asyncio.run(group_air.maybe_interject(Engine(), ev))
        self.assertFalse(ok)
        self.assertEqual(called, [], "绑定不匹配时不能先花一次模型判定")
        self.assertFalse(ev.is_wake)
        self.assertFalse(ev.is_at_or_wake_command)

    def test_no_decision_does_not_wake(self):
        class Engine:
            cfg = types.SimpleNamespace(
                group_air_enabled=True, allow_group_chat=True, group_air_gap_seconds=60
            )
            state = types.SimpleNamespace(
                known_bot_ids=lambda: set(),
                is_group_blocked=lambda *a: False,
                group=lambda *a: {},
                bot=lambda *a: {},
            )
            generator = types.SimpleNamespace()
            _m = {}
            def _detect_is_group(self, event): return True
            def _group_allowed(self): return True
            def _get_bot_id(self, event): return "bot1"
            def _get_group_id(self, event): return "g1"
            def _get_sender_id(self, event): return "u1"
            def _time(self): return 1000.0
            def _moment_of(self, bid, now):
                import datetime
                return datetime.datetime(2026, 1, 1, 12, 0)
            def _group_daily_exhausted(self, bid, today): return False
            def _build_group_ctx(self, bid, gid, group): return {}
            async def _persona(self, umo, bid): return ("她", "人格")
            def _clock_offset_for(self, bid): return 0.0
            def _note_decision(self, *a, **k): pass
            def log(self, *a, **k): pass

        async def decision(**kwargs):
            return {"reply": False, "why": "接不上"}

        Engine.generator.group_interject_decision = decision
        ev = _FakeEvent()
        ok = asyncio.run(group_air.maybe_interject(Engine(), ev))
        self.assertFalse(ok)
        self.assertFalse(ev.is_wake)
        self.assertFalse(ev.is_at_or_wake_command)


if __name__ == "__main__":
    unittest.main()
