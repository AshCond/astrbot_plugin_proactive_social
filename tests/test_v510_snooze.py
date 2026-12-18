"""v5.1.0：临时免打扰（暂停自动主动）与配置热更新。"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = _HERE.parent if (_HERE.parent / "_conf_schema.json").is_file() else _HERE.parent / "astrbot_plugin_proactive_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("proactive_social_v510_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import engine as engine_mod  # noqa: E402
from social import group_air_integration  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine, parse_snooze_duration  # noqa: E402

NOW = 1_800_000_000.0


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _engine(clock: _Clock | None = None, **cfg) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    clock = clock or _Clock()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=clock,
    )
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


class ParseDurationTest(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(parse_snooze_duration("30分钟"), 1800.0)
        self.assertEqual(parse_snooze_duration("2小时"), 7200.0)
        self.assertEqual(parse_snooze_duration("1天"), 86400.0)
        self.assertEqual(parse_snooze_duration("90m"), 5400.0)
        self.assertEqual(parse_snooze_duration("2h"), 7200.0)
        self.assertEqual(parse_snooze_duration("30"), 1800.0)
        self.assertEqual(parse_snooze_duration(" 45 秒 "), 45.0)
        self.assertEqual(parse_snooze_duration("abc"), 0.0)
        self.assertEqual(parse_snooze_duration(""), 0.0)


class SnoozeStateTest(unittest.TestCase):
    def test_set_remaining_expire_clear(self) -> None:
        clock = _Clock()
        eng = _engine(clock)
        self.assertEqual(eng.snooze_remaining(), 0.0)
        self.assertEqual(eng.snooze_text(), "")
        until = eng.set_snooze(3600, reason="test")
        self.assertEqual(until, NOW + 3600)
        self.assertAlmostEqual(eng.snooze_remaining(), 3600.0)
        self.assertIn("临时免打扰", eng.snooze_text())
        clock.advance(3601)
        self.assertEqual(eng.snooze_remaining(), 0.0)
        self.assertEqual(eng.snooze_text(), "")
        eng.set_snooze(600)
        eng.clear_snooze()
        self.assertEqual(eng.snooze_remaining(), 0.0)
        self.assertEqual(eng.state.data.get("snooze_until"), 0.0)

    def test_persisted_to_state_file(self) -> None:
        clock = _Clock()
        eng = _engine(clock)
        eng.set_snooze(1800)
        data = json.loads(Path(eng.state.path).read_text(encoding="utf-8"))
        self.assertAlmostEqual(float(data.get("snooze_until", 0)), NOW + 1800, places=1)


class SnoozeGatesTest(unittest.TestCase):
    def test_try_once_skips_settlement_while_snoozed(self) -> None:
        eng = _engine(enabled=True)
        eng.set_snooze(600)
        called = {"settle": 0}

        def fake_settle(*a, **k):
            called["settle"] += 1
            return []

        eng.settle_minds = fake_settle  # type: ignore[method-assign]
        asyncio.run(eng.try_once())
        self.assertEqual(called["settle"], 0)
        self.assertIn("临时免打扰", str(eng._m.get("last_failure", "")))

    def test_try_once_settles_after_snooze_expires(self) -> None:
        clock = _Clock()
        eng = _engine(clock, enabled=True)
        user = eng.state.user("b1", "u1")
        user["umo"] = "aiocqhttp:private:u1"
        eng.set_snooze(60)
        called = {"settle": 0}

        def fake_settle(*a, **k):
            called["settle"] += 1
            return []

        eng.settle_minds = fake_settle  # type: ignore[method-assign]
        clock.advance(61)
        asyncio.run(eng.try_once())
        self.assertGreaterEqual(called["settle"], 1)

    def test_group_air_turn_returns_false_while_snoozed(self) -> None:
        eng = _engine(group_air_enabled=True)
        eng.set_snooze(600)
        with mock.patch.object(group_air_integration.group_air, "maybe_interject", side_effect=AssertionError("should not call")):
            self.assertFalse(asyncio.run(eng.group_air_turn(object())))

    def test_legacy_flow_reply_skips_inner_while_snoozed(self) -> None:
        eng = _engine()
        eng.set_snooze(600)
        called = {"inner": 0}

        async def fake_inner(*a, **k):
            called["inner"] += 1

        eng._flow_reply_inner = fake_inner  # type: ignore[method-assign]
        with mock.patch.object(engine_mod, "_group_gate", return_value=True):
            asyncio.run(eng._flow_reply("b1", "g1", NOW))
        self.assertEqual(called["inner"], 0)


class ApplyConfigTest(unittest.TestCase):
    def test_apply_config_updates_cfg_in_place(self) -> None:
        eng = _engine()
        raw = {
            "enabled": False,
            "activity_level": 30,
            "quiet_start": 22,
            "quiet_end": 6,
            "recent_talk_minutes": 15,
            "proactive_provider_ids": ["p1", "p2"],
        }
        old_cfg = eng.cfg
        old_scale = eng.cfg.mood_scale
        eng.apply_config(raw)
        self.assertIs(eng.cfg, old_cfg)
        self.assertIs(eng.generator.cfg, eng.cfg)
        self.assertFalse(eng.cfg.enabled)
        self.assertEqual(eng.cfg.activity_level, 30)
        self.assertEqual(eng.cfg.quiet_start, 22)
        self.assertEqual(eng.cfg.quiet_end, 6)
        self.assertEqual(eng.cfg.recent_talk_minutes, 15)
        self.assertEqual(list(eng.cfg.proactive_provider_ids), ["p1", "p2"])
        self.assertNotEqual(eng.cfg.mood_scale, old_scale)


if __name__ == "__main__":
    unittest.main()
