"""v5.3.0：关系温度/心理念头接入，表达与历史边界。

钉住规则本身，不依赖 AstrBot 运行时：
* Core psyche 只在有浮上来的心事时给念头有限推力；
* 关系阶段/短期 affect 只影响冲动候选的准入与权重，不改配额/冷却；
* 门面 psyche 失败即空；
* 模拟触发的假用户消息只能在真实出站确认后从会话历史撤掉。
"""
import asyncio
import json
import logging
import random
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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
    api.logger = logging.getLogger("proactive_social_v530_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import anchors, core_facade, desire, generator, impulse  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_700_000_000.0
HOUR = 3600.0


class PsychePushTest(unittest.TestCase):
    def test_no_psyche_or_no_rumination_is_zero(self):
        self.assertEqual(desire.inner_push_from_psyche({}), 0.0)
        self.assertEqual(desire.inner_push_from_psyche({"available": False, "pressure": 1.0}), 0.0)
        self.assertEqual(
            desire.inner_push_from_psyche(
                {"available": True, "pressure": 1.0, "concerns": [{"text": "x", "ruminating": False}], "rumination": []}
            ),
            0.0,
        )

    def test_active_concern_is_bounded(self):
        push = desire.inner_push_from_psyche(
            {"available": True, "pressure": 1.0, "concerns": [{"text": "担心面试", "ruminating": True}], "rumination": ["k"]}
        )
        self.assertGreater(push, 0.0)
        self.assertLessEqual(push, 0.25)
        self.assertEqual(
            desire.inner_push_from_psyche({"available": True, "pressure": 99.0, "rumination": ["k"]}),
            0.25,
        )

    def test_settle_only_raises_when_push_passed(self):
        t0 = 1_000.0
        base = {"urge": 0.0, "urge_at": t0}
        pushed = {"urge": 0.0, "urge_at": t0}
        a = desire.settle(base, t0 + HOUR, refill_hours=4.0, recent_talk_seconds=60.0)
        b = desire.settle(
            pushed, t0 + HOUR, refill_hours=4.0, recent_talk_seconds=60.0, inner_push=0.25
        )
        self.assertGreater(b, a)
        self.assertLessEqual(b, a * 1.25 + 1e-6)


class RelationAwareImpulseTest(unittest.TestCase):
    def _u(self):
        return {"last_seen": NOW - 7 * HOUR, "no_reply_streak": 3}

    def test_low_stage_and_negative_affect_suppress_needy_kinds(self):
        low = impulse.candidates(
            self._u(), NOW, tier=anchors.TIER_MID, affection=60.0, hour=15, relation_stage=0
        )
        self.assertNotIn(impulse.KIND_MISS, low)
        self.assertNotIn(impulse.KIND_ATTENTION, low)
        neg = impulse.candidates(
            self._u(), NOW, tier=anchors.TIER_MID, affection=60.0, hour=15,
            relation_stage=2, affect_stage="hurt",
        )
        self.assertNotIn(impulse.KIND_MISS, neg)
        self.assertNotIn(impulse.KIND_ATTENTION, neg)
        self.assertIn(impulse.KIND_SUDDEN, neg)

    def test_familiar_positive_still_allows_miss_and_adds_psyche(self):
        kinds = impulse.candidates(
            self._u(), NOW, tier=anchors.TIER_MID, affection=60.0, hour=15,
            relation_stage=2, affect_stage="warm", psyche_concern="心里惦记 TA 的面试",
        )
        self.assertIn(impulse.KIND_MISS, kinds)
        self.assertIn(impulse.KIND_ATTENTION, kinds)
        self.assertIn(impulse.KIND_PSYCHE, kinds)

    def test_psyche_is_not_for_low_or_negative(self):
        self.assertNotIn(
            impulse.KIND_PSYCHE,
            impulse.candidates(
                {}, NOW, tier=anchors.TIER_LOW, hour=15, psyche_concern="担心 TA"
            ),
        )
        self.assertNotIn(
            impulse.KIND_PSYCHE,
            impulse.candidates(
                {}, NOW, tier=anchors.TIER_MID, hour=15,
                relation_stage=2, affect_stage="avoidant", psyche_concern="担心 TA",
            ),
        )

    def test_pick_stays_within_candidates_with_context(self):
        cfg = SimpleNamespace(impulse_enabled=True, impulse_daily_max=2, impulse_cooldown_minutes=180)
        got = impulse.pick(
            cfg, {}, self._u(), NOW, tier=anchors.TIER_MID, affection=60.0, hour=15,
            relation_stage=2, affect_stage="warm", rng=random.Random(7),
        )
        self.assertIsNotNone(got)
        self.assertIn(got["kind"], impulse.KIND_LABELS)
        self.assertTrue(got["text"])


class RelationBridgeHelpersTest(unittest.TestCase):
    def test_psyche_wrapper_is_fail_open(self):
        class F:
            def psyche(self, role_id, user_id):
                return {"available": True, "pressure": 0.4, "rumination": ["k"]}

        self.assertEqual(core_facade.psyche(F(), "r", "u")["pressure"], 0.4)
        self.assertEqual(core_facade.psyche(object(), "r", "u"), {})
        self.assertEqual(core_facade.psyche(None, "r", "u"), {})

    def test_relation_view_reads_only_available(self):
        view = SocialEngine._relation_view(
            {
                "long_term": {"available": True, "stage_id": 2, "stage_name": "熟悉", "turns": 12, "days": 30.5},
                "affect": {"available": True, "stage": "warm", "label": "亲近", "affinity": 60, "milestone": ""},
            }
        )
        self.assertEqual(view["stage"], 2)
        self.assertEqual(view["affect"], "warm")
        self.assertEqual(view["turns"], 12)
        self.assertEqual(SocialEngine._relation_view({"long_term": {"available": False}}), {})

    def test_psyche_concern_extracts_only_ruminating(self):
        text = SocialEngine._psyche_concern(
            {
                "available": True,
                "pressure": 0.5,
                "concerns": [
                    {"key": "a", "text": "旧事", "ruminating": False},
                    {"key": "b", "text": "担心面试", "ruminating": True},
                ],
                "rumination": ["b"],
            }
        )
        self.assertEqual(text, "担心面试")
        self.assertEqual(SocialEngine._psyche_concern({"available": True, "concerns": []}), "")

    def test_apply_core_brief_stores_relationship_fields(self):
        u_copy = {}
        brief = {
            "user": {"known": True},
            "relationship": {
                "schema_version": 1,
                "long_term": {"available": True, "stage_id": 2, "stage_name": "熟悉"},
                "affect": {"available": True, "stage": "warm", "label": "亲近"},
            },
        }
        SocialEngine._apply_core_brief(u_copy, brief, {}, {}, cfg=None, uid="u")
        self.assertEqual(u_copy["_relation_stage"], 2)
        self.assertEqual(u_copy["_relation_affect"], "warm")
        self.assertEqual(u_copy["_relationship_context"], brief["relationship"])

    def test_generator_wording_allows_natural_feeling_and_affect(self):
        line = generator._relationship_line(
            {"_affection": 78, "_relation_affect": "hurt", "no_reply_streak": 0}
        )
        self.assertIn("不要报出数值", line)
        self.assertNotIn("绝不要在消息里说出这些感受", line)
        self.assertIn("不责怪", line)


class ConversationHistoryCleanupTest(unittest.IsolatedAsyncioTestCase):
    class _CM:
        def __init__(self, history):
            self.history = history
            self.updates = 0

        async def get_curr_conversation_id(self, umo):
            return "c1"

        async def get_conversation(self, umo, cid):
            return SimpleNamespace(history=json.dumps(self.history, ensure_ascii=False))

        async def update_conversation(self, umo, cid, history=None):
            self.history = history
            self.updates += 1

    def _engine(self, cm):
        eng = object.__new__(SocialEngine)
        eng.context = SimpleNamespace(conversation_manager=cm)
        return eng

    async def test_removes_only_trigger_user_message_keeps_real_and_reply(self):
        cm = self._CM(
            [
                {"role": "user", "content": "真实旧话"},
                {"role": "user", "content": [{"type": "text", "text": "模拟触发"}]},
                {"role": "assistant", "content": "她真正说出的回复"},
                {"role": "user", "content": "真实新话"},
            ]
        )
        eng = self._engine(cm)
        ok = await SocialEngine._forget_simulated_trigger_message(eng, "umo", "模拟触发")
        self.assertTrue(ok)
        self.assertEqual(cm.updates, 1)
        self.assertEqual([m["content"] for m in cm.history], ["真实旧话", "她真正说出的回复", "真实新话"])

    async def test_does_not_remove_when_no_assistant_reply_or_mismatch(self):
        cm = self._CM([{"role": "user", "content": "模拟触发"}])
        eng = self._engine(cm)
        self.assertFalse(await SocialEngine._forget_simulated_trigger_message(eng, "umo", "模拟触发"))
        self.assertEqual(len(cm.history), 1)
        cm2 = self._CM([{"role": "user", "content": "真实话"}, {"role": "assistant", "content": "回复"}])
        eng2 = self._engine(cm2)
        self.assertFalse(await SocialEngine._forget_simulated_trigger_message(eng2, "umo", "模拟触发"))
        self.assertEqual(len(cm2.history), 2)

    async def test_missing_conversation_manager_is_quiet(self):
        eng = object.__new__(SocialEngine)
        eng.context = SimpleNamespace()
        self.assertFalse(await SocialEngine._forget_simulated_trigger_message(eng, "umo", "x"))


class DelayedHistoryCleanupTest(unittest.IsolatedAsyncioTestCase):
    class _CM:
        """模拟 AstrBot 4.30.x：after_message_sent 初始时历史还没落库。"""

        def __init__(self):
            self.history = [
                {"role": "user", "content": "真实旧话"},
                {"role": "assistant", "content": "真实旧回复"},
            ]
            self.reads = 0
            self.updates = 0

        async def get_curr_conversation_id(self, umo):
            return "c1"

        async def get_conversation(self, umo, cid):
            self.reads += 1
            if self.reads >= 2:
                self.history = list(self.history) + [
                    {"role": "user", "content": "模拟触发"},
                    {"role": "assistant", "content": "她真正说出的回复"},
                ]
            return SimpleNamespace(history=json.dumps(self.history, ensure_ascii=False))

        async def update_conversation(self, umo, cid, history=None):
            self.history = history
            self.updates += 1

    async def test_history_arriving_after_hook_is_cleaned_on_retry(self):
        cm = self._CM()
        eng = object.__new__(SocialEngine)
        eng.context = SimpleNamespace(conversation_manager=cm)
        ok = await SocialEngine._forget_simulated_trigger_message_later(eng, "umo", "模拟触发")
        self.assertTrue(ok)
        self.assertGreaterEqual(cm.reads, 2)
        self.assertEqual(cm.updates, 1)
        self.assertEqual(
            [m["content"] for m in cm.history],
            ["真实旧话", "真实旧回复", "她真正说出的回复"],
        )

    async def test_empty_trigger_or_umo_returns_without_sleeping(self):
        cm = self._CM()
        eng = object.__new__(SocialEngine)
        eng.context = SimpleNamespace(conversation_manager=cm)
        self.assertFalse(await SocialEngine._forget_simulated_trigger_message_later(eng, "umo", "  "))
        self.assertFalse(await SocialEngine._forget_simulated_trigger_message_later(eng, "", "模拟触发"))
        self.assertEqual(cm.reads, 0)


if __name__ == "__main__":
    unittest.main()
