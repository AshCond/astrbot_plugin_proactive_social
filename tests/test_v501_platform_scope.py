"""v5.0.1：候选生成只对当前已连接平台与有效账号发生。

复现面（本机 state.json）：
- 换号前的旧账号桶仍挂着 180 个用户，每轮照常生成候选，发送失败；
- 已停用的平台实例（enable=false）还在生成候选；
- 旧扁平记录里的 umo 指向 default 等已不存在的平台，注入模拟消息时
  直接报「找不到平台适配器（default）」。

修复后，候选作用域必须同时满足：平台是 AstrBot 当前加载的实例；
OneBot 反向 WS 适配器连着的账号就是该作用域的 bid（适配器不暴露连接
明细时用最近观察到的 self_id）。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PLUGIN_ROOT = _HERE.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

if "astrbot" not in sys.modules:
    _astrbot = types.ModuleType("astrbot")
    _api = types.ModuleType("astrbot.api")
    _api.logger = logging.getLogger("autonomous_social_v501_platform_scope_test")
    _astrbot.api = _api
    sys.modules.update({"astrbot": _astrbot, "astrbot.api": _api})

from social import platform_scope  # noqa: E402
from social import engine as engine_mod  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402
from social.state import SocialState  # noqa: E402


class _FakeBot:
    def __init__(self, ids):
        self._wsr_api_clients = {str(i): object() for i in ids}


class _FakeAdapter:
    def __init__(self, pid, ids=None, status="running", wildcard=False):
        self._pid = pid
        self.status = status
        if ids is not None:
            self.bot = _FakeBot(ids)
            if wildcard:
                self.bot._wsr_api_clients["*"] = object()

    def meta(self):
        return types.SimpleNamespace(id=self._pid, name="aiocqhttp")


class _FakeManager:
    def __init__(self, insts):
        self.platform_insts = list(insts)


class _FakeContext:
    def __init__(self, insts):
        self.platform_manager = _FakeManager(insts)


def _bucket_scope(platform, uid):
    return {
        "users": {},
        "_user_platforms": {
            platform: {
                "users": {uid: {"umo": f"{platform}:FriendMessage:{uid}"}},
                "personas": {},
            }
        },
    }


def _flat_scope(umos):
    return {"users": {f"u{i}": {"umo": umo} for i, umo in enumerate(umos)}}


class _EngineFactory:
    def __init__(self):
        self._tmp = tempfile.mkdtemp(prefix="aso_v501_")

    def build(self, insts, bots, live=None):
        eng = SocialEngine(
            context=_FakeContext(insts),
            config=SocialConfig(),
            state_path=str(Path(self._tmp) / "state.json"),
            data_dir=self._tmp,
            time_source=lambda: 1_800_000_000.0,
        )
        eng.state.data["bots"] = bots
        if live is not None:
            eng.state.data["_live_accounts"] = live
        return eng


class PlatformScopeUnitTest(unittest.TestCase):
    def test_unloaded_platform_is_not_live(self):
        ctx = _FakeContext([_FakeAdapter("露娜", ["2625379556"])])
        self.assertFalse(
            platform_scope.scope_is_live(ctx, "茉心", "3951331639")
        )

    def test_webchat_is_always_skipped(self):
        ctx = _FakeContext([_FakeAdapter("webchat", ["u1"])])
        self.assertFalse(platform_scope.scope_is_live(ctx, "webchat", "u1"))

    def test_connected_self_id_is_required(self):
        ctx = _FakeContext([_FakeAdapter("露娜", ["2625379556"])])
        self.assertTrue(platform_scope.scope_is_live(ctx, "露娜", "2625379556"))
        self.assertFalse(platform_scope.scope_is_live(ctx, "露娜", "3632823490"))

    def test_adapter_without_connected_client_is_not_live(self):
        ctx = _FakeContext([_FakeAdapter("露娜", [])])
        self.assertFalse(platform_scope.scope_is_live(ctx, "露娜", "2625379556"))

    def test_stopped_or_errored_adapter_is_not_live(self):
        for status in ("pending", "stopped", "error"):
            ctx = _FakeContext([_FakeAdapter("露娜", ["2625379556"], status=status)])
            self.assertFalse(platform_scope.scope_is_live(ctx, "露娜", "2625379556"))

    def test_observed_account_used_when_adapter_has_no_client_view(self):
        ctx = _FakeContext([_FakeAdapter("露娜", ids=None)])
        observed = {"露娜": "2625379556"}
        self.assertTrue(
            platform_scope.scope_is_live(ctx, "露娜", "2625379556", observed=observed)
        )
        self.assertFalse(
            platform_scope.scope_is_live(ctx, "露娜", "3632823490", observed=observed)
        )

    def test_wildcard_client_falls_back_to_observed(self):
        ctx = _FakeContext([_FakeAdapter("露娜", ids=[], wildcard=True)])
        observed = {"露娜": "2625379556"}
        self.assertTrue(
            platform_scope.scope_is_live(ctx, "露娜", "2625379556", observed=observed)
        )
        self.assertFalse(
            platform_scope.scope_is_live(ctx, "露娜", "3632823490", observed=observed)
        )

    def test_no_host_information_stays_permissive(self):
        self.assertTrue(platform_scope.scope_is_live(None, "露娜", "2625379556"))


class LiveAccountMemoryTest(unittest.TestCase):
    def test_live_account_is_persisted(self):
        tmp = tempfile.mkdtemp(prefix="aso_v501_state_")
        path = str(Path(tmp) / "state.json")
        st = SocialState(path)
        st.note_live_account("露娜", "2625379556")
        self.assertEqual(st.live_accounts(), {"露娜": "2625379556"})
        st.flush()
        st2 = SocialState(path)
        st2.load()
        self.assertEqual(st2.live_accounts(), {"露娜": "2625379556"})

    def test_empty_values_are_ignored(self):
        st = SocialState(str(Path(tempfile.mkdtemp(prefix="aso_v501_state2_")) / "s.json"))
        st.note_live_account("", "2625379556")
        st.note_live_account("露娜", "")
        self.assertEqual(st.live_accounts(), {})


class CandidateScopeTest(unittest.TestCase):
    def test_dead_account_and_disabled_platform_are_excluded(self):
        insts = [
            _FakeAdapter("露娜", ["2625379556"]),
            _FakeAdapter("阿莉娜", ["3887128092"]),
            _FakeAdapter("娜莉灵", ["3989477337"]),
        ]
        bots = {
            "2625379556": _bucket_scope("露娜", "u_live1"),
            "3887128092": _bucket_scope("阿莉娜", "u_live2"),
            "3989477337": _bucket_scope("娜莉灵", "u_live3"),
            "3632823490": {
                "users": {},
                "_user_platforms": {
                    "露娜": {"users": {"u_dead": {"umo": "露娜:FriendMessage:u_dead"}}, "personas": {}},
                    "娜莉灵": {"users": {"u_dead2": {"umo": "娜莉灵:FriendMessage:u_dead2"}}, "personas": {}},
                },
            },
            "3951331639": _bucket_scope("茉心", "u_offline"),
            "default": _flat_scope(["default:FriendMessage:u_legacy"]),
        }
        eng = _EngineFactory().build(insts, bots)
        self.assertEqual(
            set(eng._candidate_scopes()),
            {
                ("2625379556", "露娜"),
                ("3887128092", "阿莉娜"),
                ("3989477337", "娜莉灵"),
            },
        )

    def test_observed_account_filters_without_client_view(self):
        insts = [_FakeAdapter("露娜", ids=None)]
        bots = {
            "2625379556": _bucket_scope("露娜", "u_live"),
            "3632823490": _bucket_scope("露娜", "u_dead"),
        }
        eng = _EngineFactory().build(insts, bots, live={"露娜": "2625379556"})
        self.assertEqual(set(eng._candidate_scopes()), {("2625379556", "露娜")})

    def test_legacy_single_platform_flat_user_can_be_adopted(self):
        insts = [_FakeAdapter("露娜", ["999"])]
        bots = {"999": _flat_scope(["露娜:FriendMessage:u1"])}
        eng = _EngineFactory().build(insts, bots)
        self.assertEqual(set(eng._candidate_scopes()), {("999", "露娜")})

    def test_legacy_mixed_platform_flat_user_is_not_a_candidate(self):
        insts = [
            _FakeAdapter("露娜", ["888"]),
            _FakeAdapter("娜莉灵", ["888"]),
        ]
        bots = {
            "888": _flat_scope(
                ["露娜:FriendMessage:u1", "娜莉灵:FriendMessage:u2"]
            )
        }
        eng = _EngineFactory().build(insts, bots)
        self.assertEqual(eng._candidate_scopes(), [])

    def test_group_scope_uses_group_umo_platform(self):
        insts = [_FakeAdapter("露娜", ["2625379556"])]
        bots = {"2625379556": _bucket_scope("露娜", "u_live")}
        eng = _EngineFactory().build(insts, bots)
        live_group = {"umo": "露娜:GroupMessage:g1"}
        offline_group = {"umo": "茉心:GroupMessage:g2"}
        self.assertTrue(eng._group_scope_live("2625379556", live_group))
        self.assertFalse(eng._group_scope_live("3632823490", live_group))
        self.assertFalse(eng._group_scope_live("2625379556", offline_group))
        self.assertFalse(eng._group_scope_live("2625379556", {}))


class ObserveRecordsLiveAccountTest(unittest.TestCase):
    def test_observe_records_platform_self_id(self):
        insts = [
            _FakeAdapter("露娜", ["2625379556"]),
            _FakeAdapter("阿莉娜", ["3887128092"]),
        ]
        bots = {
            "2625379556": _bucket_scope("露娜", "u_live1"),
            "3887128092": _bucket_scope("阿莉娜", "u_live2"),
        }
        eng = _EngineFactory().build(insts, bots)
        eng.cfg.enabled = True

        class _Event:
            message_str = "在吗"
            unified_msg_origin = "露娜:FriendMessage:u_x"
            message_obj = types.SimpleNamespace(raw_message=None)

            def get_self_id(self):
                return "2625379556"

            def get_group_id(self):
                return ""

        eng._detect_is_group = lambda event: False
        eng._looks_like_command = lambda *a, **k: False

        async def _noop_private(*a, **k):
            return None

        eng._observe_private = _noop_private
        old_global = engine_mod._looks_like_command
        old_resolve = engine_mod.resolve_persona_id

        async def _no_persona(*a, **k):
            return ""

        engine_mod.resolve_persona_id = _no_persona
        try:
            asyncio.run(eng.observe(_Event()))
        finally:
            engine_mod.resolve_persona_id = old_resolve
            engine_mod._looks_like_command = old_global
        self.assertEqual(
            eng.state.live_accounts().get("露娜"), "2625379556",
            "observe 应该记下该平台实例当前真实的 bot 账号",
        )


if __name__ == "__main__":
    unittest.main()
