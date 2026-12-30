"""v5.0.0 Stage 1 止血回归：确定性护栏、状态写回、tick 节流、模拟路由能力探测。

这些测试直接调用生产入口（MindPipeline.pre_send / tick、simulated_message.can_deliver），
默认配置，不关闭任何开关。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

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

from social import simulated_message  # noqa: E402
from social import open_items, private_turn, thoughts  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine, SIM_PENDING_TIMEOUT_SECONDS  # noqa: E402
from social.mind import behaviors, fsm  # noqa: E402
from social.mind import pipeline as pipeline_mod  # noqa: E402
from social.mind.pipeline import MindPipeline  # noqa: E402


class _Cfg:
    mind_pipeline_enabled = True


class _State:
    def __init__(self, users):
        self.users = users
        self.dirty_count = 0

    def iter_users(self):
        for bid, uid, user in self.users:
            yield bid, "aiocqhttp", uid, user

    def mark_dirty(self):
        self.dirty_count += 1


class _Engine:
    def __init__(self, users=None, now=1_000_000.0):
        self.cfg = _Cfg()
        self.state = _State(users or [])
        self._now = now
        self.logs = []

    def _time(self):
        return self._now

    def _moment_of(self, bid, now):
        return datetime.fromtimestamp(now)

    def log(self, message):
        self.logs.append(message)


class ComposeSimulatedMessageTest(unittest.TestCase):
    """Stage 3.5：起念依据是背景，不是待复述台词；复用 legacy 说话样本。"""

    def test_summary_is_background_and_style_samples_are_shared(self):
        engine = _Engine()
        thought = types.SimpleNamespace(
            summary="今天路过那家店，想起你说过喜欢", source="日常", kind="share"
        )
        u_copy = {
            "name": "阿明",
            "_own_style": ["那你早点休息吧", "路上慢点，到家跟我说一声"],
            "conversation": [
                {"dir": "in", "text": "今天路上好堵"},
                {"dir": "out", "text": "那你早点休息吧"},
            ],
            "_brief": {"day": {"doing": "在整理房间"}},
        }
        text = thoughts.compose_simulated_message(
            engine,
            thought=thought,
            u_copy=u_copy,
            u={},
            now=1_000_000.0,
            bid="b",
            uid="u",
        )
        self.assertNotIn("你此刻想到的", text, "摘要不能再被写成待复述台词")
        self.assertNotIn("直接对", text, "不能要求模型照念")
        self.assertIn("起念依据", text)
        self.assertIn("不是要照念的台词", text)
        self.assertIn("今天路过那家店，想起你说过喜欢", text)
        self.assertIn("路上慢点，到家跟我说一声", text, "默认路线应复用 legacy 的真实说话样本")
        self.assertIn("不要复述摘要", text)
        self.assertIn("自然地对", text)

    def test_missing_style_samples_falls_back_without_fabricating(self):
        engine = _Engine()
        thought = types.SimpleNamespace(summary="想问你到家没", source="关心", kind="care")
        text = thoughts.compose_simulated_message(
            engine,
            thought=thought,
            u_copy={"name": "阿明"},
            u={},
            now=1_000_000.0,
            bid="b",
            uid="u",
        )
        self.assertIn("起念依据", text)
        self.assertNotIn("你平时跟TA说话就是这样", text)
        self.assertIn("不要为了变化编造新经历", text)

    def test_memory_note_and_silent_option(self):
        engine = _Engine()
        thought = types.SimpleNamespace(summary="想问问今天面试", source="关心", kind="care")
        text = thoughts.compose_simulated_message(
            engine,
            thought=thought,
            u_copy={"name": "阿明"},
            u={},
            now=1_000_000.0,
            bid="b",
            uid="u",
            memory_note="她记得你上次说喜欢桂花。\n你们约定周末去看展。",
            allow_silent=True,
        )
        self.assertIn("长期记忆", text)
        self.assertIn("她记得你上次说喜欢桂花", text)
        self.assertIn(simulated_message.SIM_SILENT_MARKER, text)
        no_silent = thoughts.compose_simulated_message(
            engine,
            thought=thought,
            u_copy={"name": "阿明"},
            u={},
            now=1_000_000.0,
            bid="b",
            uid="u",
            allow_silent=False,
        )
        self.assertNotIn(simulated_message.SIM_SILENT_MARKER, no_silent)


class DeterministicGuardTest(unittest.TestCase):
    """ASO-S1：防复读/防重复时间追问不受随机微行为影响。"""

    def _now_without_rewrite(self):
        found = []
        for now in range(1_000_000, 1_003_000):
            picked = behaviors.pick(
                "pre", limit=4, rng=random.Random(f"b:u:{now}")
            )
            actions = {str(row.get("action") or "") for row in picked}
            if "rewrite" not in actions:
                found.append(float(now))
                if len(found) >= 10:
                    break
        self.assertTrue(found, "测试前提：需要找到未抽中 rewrite 的随机种子")
        return found

    def test_duplicate_is_removed_even_when_rewrite_not_picked(self):
        for now in self._now_without_rewrite():
            with self.subTest(now=now):
                engine = _Engine()
                pipe = MindPipeline(engine)
                user = {"_recent_proactive": ["你前头那四个小时到底去哪了还没说清呢"]}
                res = pipe.pre_send(
                    "b", "u", user,
                    ["你前头那四个小时到底去哪了还没说清呢"], now=now,
                )
                self.assertTrue(res.skipped, "重复草稿必须被拦截，不管抽没抽中 rewrite")

    def test_gap_question_is_removed_even_when_rewrite_not_picked(self):
        for now in self._now_without_rewrite():
            with self.subTest(now=now):
                engine = _Engine()
                pipe = MindPipeline(engine)
                user = {"_recent_proactive": ["你前头那四个小时到底去哪了还没说清呢"]}
                res = pipe.pre_send(
                    "b", "u", user, ["那四个小时你到底去哪了"], now=now,
                )
                self.assertTrue(res.skipped, "重复时间追问必须被拦截")

    def test_normal_draft_is_not_blocked(self):
        engine = _Engine()
        pipe = MindPipeline(engine)
        user = {"_recent_proactive": ["你前头那四个小时到底去哪了还没说清呢"]}
        res = pipe.pre_send("b", "u", user, ["今天路过那家店，想起你说过喜欢"], now=1_000_000.0)
        self.assertFalse(res.skipped)
        self.assertEqual(res.parts, ["今天路过那家店，想起你说过喜欢"])

    def test_unrelated_gap_phrase_is_not_blocked(self):
        engine = _Engine()
        pipe = MindPipeline(engine)
        user = {"_recent_proactive": ["你前头那四个小时到底去哪了还没说清呢"]}
        res = pipe.pre_send("b", "u", user, ["我这边雨下了两个小时"], now=1_000_000.0)
        self.assertFalse(res.skipped)


class StateWritebackTest(unittest.TestCase):
    """ASO-S2：pre_send 记录的 affect/behaviors 必须真实写回 user。"""

    def test_behaviors_and_affect_survive_subsequent_advance(self):
        engine = _Engine()
        pipe = MindPipeline(engine)
        user = {}
        now = 1_000_000.0
        row = {
            "id": "tension_sweat", "label": "因紧张手心出汗",
            "phase": "pre", "stage": "犹豫", "action": "",
            "affect": {"tension": 0.2},
        }
        with mock.patch.object(pipeline_mod.behaviors, "pick", lambda *a, **k: [row]):
            res = pipe.pre_send("b", "u", user, ["今天想跟你说件小事"], now=now)
        self.assertFalse(res.skipped)
        st = user.get(fsm.KEY)
        self.assertIsInstance(st, dict)
        self.assertTrue(st.get("behaviors"), "微行为记录被 advance 覆盖丢失")
        self.assertEqual(st["behaviors"][-1]["id"], "tension_sweat")
        self.assertEqual(st.get("last_behavior_at"), now)
        self.assertTrue(st.get("trace"), "trace 没有写入 user")
        self.assertEqual(st.get("affect", {}).get("tension"), 0.2,
                         "本轮 affect 增量没有写回 user")

    def test_empty_draft_aborts_without_half_state(self):
        engine = _Engine()
        pipe = MindPipeline(engine)
        user = {}
        res = pipe.pre_send("b", "u", user, ["   "], now=1_000_000.0)
        self.assertTrue(res.skipped)
        self.assertEqual(user.get(fsm.KEY), None, "空草稿不应留下半轮状态")

    def test_abort_path_records_abort_state_and_trace(self):
        engine = _Engine()
        pipe = MindPipeline(engine)
        user = {"_recent_proactive": ["你前头那四个小时到底去哪了还没说清呢"]}
        res = pipe.pre_send(
            "b", "u", user, ["你前头那四个小时到底去哪了还没说清呢"],
            now=1_000_000.0,
        )
        self.assertTrue(res.skipped)
        st = user.get(fsm.KEY)
        self.assertEqual(st.get("state"), fsm.IDLE)
        self.assertTrue(st.get("trace"), "abort 也要留下可解释的 trace")
        self.assertFalse(st.get("last_sent_text"), "abort 不能留下已发送痕迹")


class TickThrottleTest(unittest.TestCase):
    """ASO-S3：等待周期内微行为最小间隔生效，dirty 不空转。"""

    def test_twelve_ticks_in_sixty_seconds_fire_at_most_one_behavior(self):
        now = 1_000_000.0
        engine = _Engine(now=now)
        pipe = MindPipeline(engine)
        user = {}
        pipe.pre_send("b", "u", user, ["你好"], now=now)
        pipe.post_send("b", "u", user, ["你好"], now=now)
        engine.state.users = [("b", "u", user)]
        before = len(user[fsm.KEY]["behaviors"])
        for i in range(12):
            engine._now = now + 5.0 * (i + 1)
            pipe.tick(now=engine._now)
        st = user[fsm.KEY]
        self.assertLessEqual(len(st["behaviors"]) - before, 1,
                             "60 秒内同一等待周期最多一条微行为")
        self.assertLessEqual(engine.state.dirty_count, 1,
                             "没有新行为/状态转移时不应反复 mark_dirty")

    def test_state_transition_still_marks_dirty(self):
        now = 1_000_000.0
        engine = _Engine(now=now)
        pipe = MindPipeline(engine)
        user = {}
        pipe.pre_send("b", "u", user, ["你好"], now=now)
        pipe.post_send("b", "u", user, ["你好"], now=now)
        engine.state.users = [("b", "u", user)]
        engine._now = now + fsm.IGNORE_AFTER + 10
        pipe.tick(now=engine._now)
        self.assertEqual(user[fsm.KEY]["state"], fsm.IGNORED)
        self.assertGreaterEqual(engine.state.dirty_count, 1)


class _CapAdapter:
    def __init__(self, create=True, commit=True):
        self.create_event = (lambda *a, **k: object()) if create else None
        self.commit_event = (lambda *a, **k: None) if commit else None

    def meta(self):
        return types.SimpleNamespace(id="aiocqhttp", name="aiocqhttp")


class _Context:
    def __init__(self, adapter):
        self._adapter = adapter

    def get_platform_inst(self, platform_id):
        return self._adapter if platform_id == "aiocqhttp" else None


class AdapterCapabilityTest(unittest.TestCase):
    """ASO-S4：能力探测必须看当前 umo 对应 adapter 的 create/commit。"""

    def test_missing_adapter_methods_is_not_deliverable(self):
        ctx = _Context(_CapAdapter(create=True, commit=False))
        with mock.patch.object(simulated_message, "_classes", lambda: (object, object, object, object)):
            self.assertFalse(simulated_message.can_deliver(ctx, "aiocqhttp:FriendMessage:123"))

    def test_capable_adapter_is_deliverable(self):
        ctx = _Context(_CapAdapter(create=True, commit=True))
        with mock.patch.object(simulated_message, "_classes", lambda: (object, object, object, object)):
            self.assertTrue(simulated_message.can_deliver(ctx, "aiocqhttp:FriendMessage:123"))

    def test_unknown_platform_is_not_deliverable(self):
        ctx = _Context(_CapAdapter())
        with mock.patch.object(simulated_message, "_classes", lambda: (object, object, object, object)):
            self.assertFalse(simulated_message.can_deliver(ctx, "other:GroupMessage:9"))


class _Plain:
    def __init__(self, text):
        self.text = text


class _Member:
    def __init__(self, user_id, nickname=""):
        self.user_id = user_id
        self.nickname = nickname


class _Msg:
    def __init__(self):
        self.timestamp = 0


class _MType:
    GROUP_MESSAGE = "GroupMessage"
    FRIEND_MESSAGE = "FriendMessage"


class _SimEvent:
    def __init__(self):
        self._extras = {}
        self._has_send_oper = False
        self.is_wake = False
        self.is_at_or_wake_command = False

    def get_extra(self, name, default=None):
        return self._extras.get(name, default)

    def set_extra(self, name, value):
        self._extras[name] = value

    def get_self_id(self):
        return self._self_id

    def get_sender_id(self):
        return self._sender_id

    def get_result(self):
        return getattr(self, "_result", None)


class _Result:
    def is_model_result(self):
        return True

    def get_plain_text(self):
        return "今天路过那家店，想起你说过喜欢"


class _Adapter:
    def __init__(self, commit_raises=False):
        self.events = []
        self.commit_raises = commit_raises

    def meta(self):
        return types.SimpleNamespace(id="aiocqhttp", name="aiocqhttp")

    def create_event(self, abm):
        ev = _SimEvent()
        ev.abm = abm
        ev._self_id = abm.self_id
        ev._sender_id = abm.sender.user_id
        ev.unified_msg_origin = f"aiocqhttp:FriendMessage:{abm.sender.user_id}"
        return ev

    def commit_event(self, ev):
        if self.commit_raises:
            raise RuntimeError("queue rejected")
        self.events.append(ev)


class _Ctx:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_platform_inst(self, platform_id):
        return self.adapter if platform_id == "aiocqhttp" else None


class _Thought:
    thought_id = "t1"
    kind = "share"
    summary = "今天路过那家店"
    dedupe_key = "k1"
    source = "日常"
    opportunity = types.SimpleNamespace(opportunity_id="o1", expires_at=1_800_003_600.0)
    evidence = types.SimpleNamespace(to_dict=lambda: {})


class SimulatedRouteIntegrationTest(unittest.TestCase):
    """ASO-S4：默认 simulated 路线、能力探测、出站确认与幂等。"""

    NOW = 1_800_000_000.0

    def _engine(self, adapter):
        tmp = tempfile.mkdtemp()
        eng = SocialEngine(
            context=_Ctx(adapter),
            config=SocialConfig(),
            state_path=str(Path(tmp) / "state.json"),
            data_dir=tmp,
            time_source=lambda: self.NOW,
        )
        eng.cfg.simulated_message_enabled = True  # 本类专门验证模拟注入路线
        eng.cfg.quiet_start = 0
        eng.cfg.quiet_end = 0
        eng.cfg.quiet_clock = "local"
        eng.cfg.quiet_use_core_night = True
        eng.cfg.use_core_clock = True
        eng.cfg.special_care_ignore_quiet = False
        eng._night_windows = {}
        eng._city_offset = {}
        eng._refunds = []
        u = eng.state.user("bot1", "u1")
        u.update({
            "umo": "aiocqhttp:FriendMessage:u1",
            "last_seen": self.NOW - 7200,
            "last_spoken": self.NOW - 7200,
            "last_message": "今天路上好堵",
            "last_spoken_text": "那你早点休息吧",
            "conversation": [
                {"dir": "in", "text": "今天路上好堵", "ts": self.NOW - 7260},
                {"dir": "out", "text": "那你早点休息吧", "ts": self.NOW - 7200},
            ],
            "pending_result": "replied",
            "silent_sent": 0,
        })
        return eng, u

    @contextlib.contextmanager
    def _patches(self, eng, real_compose: bool = False):
        async def no_history(self, umo):
            return []

        async def persona(self, umo, bid):
            return ("她", "")

        async def review(self, umo, u, now):
            return 0

        async def persona_id(*a, **k):
            return ""

        permissive = {
            "_route_reason": lambda *a, **k: ("", ""),
            "_record_persona": lambda *a, **k: "",
            "_platform_circuit": lambda *a, **k: (False, ""),
            "_body_state": lambda *a, **k: {"energy": 100},
            "_special_care_now": lambda *a, **k: False,
            "_quiet_state": lambda *a, **k: (False, ""),
            "_quiet_send_block": lambda *a, **k: "",
            "_private_proactive_gate": lambda *a, **k: ("", ""),
            "_is_known_bot_peer": lambda *a, **k: False,
            "_read_core_root": lambda *a, **k: "",
            "_tier_of": lambda *a, **k: (1, 50.0, 0.5),
            "_avoidance_note": lambda *a, **k: "",
            "_gap_left": lambda *a, **k: 0.0,
            "_hard_gap_left": lambda *a, **k: 0.0,
            "_hourly_left": lambda *a, **k: 100,
            "_send_fail_left": lambda *a, **k: 0.0,
            "_core_brief": lambda *a, **k: None,
            "_apply_core_brief": lambda *a, **k: None,
            "_brief_context_lines": lambda *a, **k: "",
            "_generation_conversation": lambda *a, **k: [],
            "_own_style_texts": lambda *a, **k: [],
            "_clock_offset_for": lambda *a, **k: 0,
            "_rhythm_gate": lambda *a, **k: ("", ""),
            "_budget_gate": lambda *a, **k: (False, ""),
            "_hourly_reserve": lambda *a, **k: True,
            "_hourly_refund": lambda self, bid, uid: self._refunds.append((bid, uid)),
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(SocialEngine, **permissive))
            stack.enter_context(mock.patch.object(SocialEngine, "_load_session_history", no_history))
            stack.enter_context(mock.patch.object(SocialEngine, "_persona", persona))
            stack.enter_context(mock.patch.object(open_items, "review_pending", review))
            stack.enter_context(mock.patch.object(thoughts, "build_thought", lambda *a, **k: _Thought()))
            if not real_compose:
                stack.enter_context(mock.patch.object(
                    thoughts, "compose_simulated_message",
                    lambda *a, **k: "（模拟）想和你说今天路过那家店",
                ))
            stack.enter_context(mock.patch.object(
                simulated_message, "_classes", lambda: (_Msg, _Member, _MType, _Plain)
            ))
            stack.enter_context(mock.patch("social.engine.resolve_persona_id", new=persona_id))
            yield

    def _speak(self, eng, u, allow_veto=False):
        return asyncio.run(
            SocialEngine._speak_inner(
                eng, "bot1", "u1", u, 3.0, self.NOW, allow_veto=allow_veto
            )
        )

    def test_unanswered_proactive_blocks_automatic_send(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        u.update({
            "last_proactive_sent": self.NOW - 1800,
            "last_proactive_replied": False,
            "pending_result": "waiting",
            "last_seen": self.NOW - 7200,
        })
        with self._patches(eng):
            ok, why = self._speak(eng, u, allow_veto=True)
        self.assertFalse(ok)
        self.assertIn("还没被接", why)
        self.assertEqual(adapter.events, [])

    def test_user_said_goodbye_or_sleep_blocks_until_next_real_message(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        u.update({
            "last_message": "配置自检 宝宝",
            "last_seen": self.NOW - 3600,
            "last_proactive_sent": 0.0,
            "conversation": [
                {"dir": "in", "text": "好 宝宝睡", "ts": self.NOW - 3700},
                {"dir": "in", "text": "触发社交 恋人", "ts": self.NOW - 3600},
                {"dir": "in", "text": "配置自检 宝宝", "ts": self.NOW - 3500},
            ],
        })
        with self._patches(eng):
            ok, why = self._speak(eng, u, allow_veto=True)
        self.assertFalse(ok)
        self.assertIn("要走/要睡", why)
        self.assertEqual(adapter.events, [])

    def test_automatic_simulated_question_is_cleared_before_send(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u, allow_veto=True)
            self.assertTrue(ok, why)
            ev = adapter.events[0]

            class QuestionResult:
                def get_plain_text(self):
                    return "（伸了个懒腰）宝宝醒了没❤️"

            ev._result = QuestionResult()
            cleared = []

            def clear():
                ev._result = None
                cleared.append(1)

            ev.clear_result = clear
            handled = asyncio.run(eng.decorate_simulated_outgoing(ev))
        self.assertTrue(handled)
        self.assertEqual(cleared, [1])
        self.assertIsNone(ev.get_result())
        self.assertFalse(u.get("pending_simulated"))

    def test_default_simulated_route_does_not_fake_sent_and_commits_on_confirmed_outbound(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            self.assertEqual(len(adapter.events), 1, "默认配置应走模拟注入路线")
            self.assertTrue(u.get("pending_simulated"), "注入成功后应有待确认标记")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle",
                             "注入成功不等于助手已发送，不能提前进入 SENT")
            ev = adapter.events[0]
            self.assertTrue(ev.get_extra(simulated_message.SIM_EXTRA))
            # 钩子触发但宿主没有确认发送成功：不记账、不推进 FSM。
            ev._result = _Result()
            asyncio.run(eng.note_spoken(ev))
            self.assertTrue(u.get("pending_simulated"))
            self.assertNotEqual((u.get("mind_state") or {}).get("state"), "sent")
            # 真实确认发送成功后才记账并进入 SENT。
            ev._has_send_oper = True
            asyncio.run(eng.note_spoken(ev))
            self.assertFalse(u.get("pending_simulated"))
            self.assertEqual((u.get("mind_state") or {}).get("state"), "sent")
            self.assertEqual(u.get("last_proactive_sent"), self.NOW)

    def test_simulated_prompt_includes_memory_note(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)

        async def note(self, bid, umo, uid, query=""):
            return "她记得你喜欢桂花"

        with self._patches(eng, real_compose=True), \
                mock.patch.object(SocialEngine, "_fetch_memory_note", note):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            message = adapter.events[0].abm.message_str
            self.assertIn("长期记忆", message)
            self.assertIn("她记得你喜欢桂花", message)

    def test_simulated_outbound_writes_memory(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        calls = []

        def remember(self, umo, uid, text, ts, about="", *, bid=""):
            calls.append((umo, uid, text, ts, about, bid))

        with self._patches(eng), \
                mock.patch.object(SocialEngine, "_remember_proactive", remember):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            ev = adapter.events[0]
            ev._result = _Result()
            ev._has_send_oper = True
            asyncio.run(eng.note_spoken(ev))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "aiocqhttp:FriendMessage:u1")
        self.assertEqual(calls[0][2], "今天路过那家店，想起你说过喜欢")
        self.assertEqual(calls[0][5], "bot1")

    def test_silent_marker_is_cleared_and_refunded(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)

        async def no_cleanup(self, umo, text):
            return False

        with self._patches(eng), \
                mock.patch.object(SocialEngine, "_forget_simulated_trigger_message_later", no_cleanup):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            ev = adapter.events[0]

            class SilentResult:
                def get_plain_text(self):
                    return simulated_message.SIM_SILENT_MARKER

            ev._result = SilentResult()
            cleared = []

            def clear():
                ev._result = None
                cleared.append(1)

            ev.clear_result = clear
            handled = asyncio.run(eng.decorate_simulated_outgoing(ev))
            self.assertTrue(handled)
            self.assertEqual(cleared, [1])
            self.assertIsNone(ev.get_result())
            self.assertFalse(u.get("pending_simulated"))
            self.assertEqual(eng._refunds, [("bot1", "u1")])
            self.assertEqual(int(eng._m.get("sim_skipped_total", 0)), 1)
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")

    def test_duplicate_outbound_callback_does_not_double_commit(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            ev = adapter.events[0]
            ev._result = _Result()
            ev._has_send_oper = True
            asyncio.run(eng.note_spoken(ev))
            first_total = int(eng._m.get("sent_total", 0))
            asyncio.run(eng.note_spoken(ev))
            self.assertEqual(int(eng._m.get("sent_total", 0)), first_total,
                             "重复出站回调不能重复记账")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "sent")

    def test_unsupported_adapter_falls_back_before_any_simulated_side_effect(self):
        adapter = _Adapter()
        adapter.commit_event = None
        eng, u = self._engine(adapter)
        called = []

        async def sentinel(*a, **k):
            called.append(1)
            raise AssertionError("adapter 不支持时不应走模拟注入")

        category = next(iter(private_turn.THREADS))
        with self._patches(eng), \
                mock.patch.object(SocialEngine, "_speak_simulated", sentinel), \
                mock.patch.object(
                    SocialEngine, "_prepare_private_context",
                    lambda self, u_copy, u, reason_meta, now, recent_pro: (
                        {"category": category}, ""
                    ),
                ):
            ok, why = asyncio.run(
                SocialEngine._speak_inner(
                    eng, "bot1", "u1", u, 3.0, self.NOW,
                    allow_veto=False, preset=("想问你件事", {"about": "x"}),
                )
            )
            self.assertFalse(ok)
            self.assertIn("没有可核实的对方来话", why)
            self.assertEqual(called, [], "legacy 回退前不能先调用模拟注入")
            self.assertFalse(adapter.events)
            self.assertFalse(u.get("pending_simulated"))

    def test_default_simulated_path_uses_background_semantics(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng, real_compose=True):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            self.assertEqual(len(adapter.events), 1)
            message = adapter.events[0].abm.message_str
            self.assertIn("起念依据", message)
            self.assertIn("今天路过那家店", message)
            self.assertNotIn("你此刻想到的", message)
            self.assertNotIn("直接对", message)
            meta = adapter.events[0].get_extra(simulated_message.SIM_META) or {}
            self.assertEqual(meta.get("summary"), "今天路过那家店")

    def test_trigger_and_turn_ids_keep_generation_and_send_separate(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            pending = u.get("pending_simulated") or {}
            self.assertTrue(pending.get("trigger_id"))
            self.assertTrue(pending.get("turn_id"))
            self.assertEqual(pending.get("state"), "injected")
            self.assertEqual(pending.get("injection"), "ok")
            self.assertEqual(pending.get("generation"), "unknown")
            self.assertEqual(pending.get("send"), "unknown")
            ev = adapter.events[0]
            meta = ev.get_extra(simulated_message.SIM_META) or {}
            self.assertEqual(meta.get("trigger_id"), pending.get("trigger_id"))
            self.assertEqual(meta.get("turn_id"), pending.get("turn_id"))
            # 生成成功但宿主未确认发送：只到 generated，不能进 SENT。
            ev._result = _Result()
            ev._has_send_oper = False
            asyncio.run(eng.note_spoken(ev))
            pending = u.get("pending_simulated") or {}
            self.assertEqual(pending.get("generation"), "ok")
            self.assertEqual(pending.get("send"), "unknown")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")
            self.assertNotEqual(u.get("last_proactive_sent"), self.NOW)
            # 真实出站确认后才记账并推进 FSM。
            ev._has_send_oper = True
            asyncio.run(eng.note_spoken(ev))
            self.assertFalse(u.get("pending_simulated"))
            self.assertEqual((u.get("mind_state") or {}).get("state"), "sent")
            self.assertEqual(u.get("last_proactive_sent"), self.NOW)

    def test_empty_generation_is_not_sent(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            ev = adapter.events[0]
            eng.note_generation(ev, "")
            pending = u.get("pending_simulated") or {}
            self.assertEqual(pending.get("generation"), "empty")
            self.assertEqual(pending.get("state"), "generation_empty")
            self.assertEqual(pending.get("send"), "unknown")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")
            self.assertNotEqual(u.get("last_proactive_sent"), self.NOW)

    def test_reaper_reclaims_timeout_and_refunds(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            eng._reap_pending_simulated(self.NOW + SIM_PENDING_TIMEOUT_SECONDS + 1)
            self.assertFalse(u.get("pending_simulated"), "超时后不能继续占着 pending")
            timeout = u.get("last_simulated_timeout") or {}
            self.assertEqual(timeout.get("state"), "timeout")
            self.assertEqual(timeout.get("send"), "unknown")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")
            self.assertNotEqual(u.get("last_proactive_sent"), self.NOW)
            self.assertEqual(eng._refunds, [("bot1", "u1")])

    def test_second_trigger_does_not_overwrite_pending(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            first = dict(u.get("pending_simulated") or {})
            ok2, why2 = self._speak(eng, u)
            self.assertFalse(ok2)
            self.assertIn("上一条模拟触发", why2)
            self.assertEqual(len(adapter.events), 1)
            self.assertEqual(
                (u.get("pending_simulated") or {}).get("trigger_id"),
                first.get("trigger_id"),
            )

    def test_mismatched_turn_outbound_is_ignored(self):
        adapter = _Adapter()
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertTrue(ok, why)
            ev = adapter.events[0]
            meta = dict(ev.get_extra(simulated_message.SIM_META) or {})
            meta["turn_id"] = "other-turn"
            ev.set_extra(simulated_message.SIM_META, meta)
            ev._result = _Result()
            ev._has_send_oper = True
            asyncio.run(eng.note_spoken(ev))
            self.assertTrue(u.get("pending_simulated"))
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")
            self.assertNotEqual(u.get("last_proactive_sent"), self.NOW)

    def test_commit_exception_is_uncertain_not_retried_or_refunded(self):
        adapter = _Adapter(commit_raises=True)
        eng, u = self._engine(adapter)
        with self._patches(eng):
            ok, why = self._speak(eng, u)
            self.assertFalse(ok)
            self.assertIn("结果未知", why)
            self.assertTrue(u.get("pending_simulated"), "结果未知时保留待确认标记")
            self.assertEqual(eng._refunds, [], "结果未知时不能退款后重试，避免双发")
            self.assertEqual((u.get("mind_state") or {}).get("state"), "idle")


if __name__ == "__main__":
    unittest.main()
