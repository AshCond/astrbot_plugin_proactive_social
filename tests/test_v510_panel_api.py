"""v5.1.0：主动社交面板后端接口（views/panel 配套）。"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = _HERE.parent if (_HERE.parent / "_conf_schema.json").is_file() else _HERE.parent / "astrbot_plugin_proactive_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("proactive_social_panel_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import panel_api as panel_api_mod  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _Query:
    def __init__(self, data):
        self.data = data or {}

    def get(self, key, default=None):
        return self.data.get(key, default)


class _Req:
    def __init__(self, query=None, body=None):
        self.query = _Query(query)
        self._body = body if body is not None else {}

    async def json(self, default=None):
        return self._body


class _Cfg(dict):
    def __init__(self, data):
        super().__init__(data)
        self.saved = 0

    def save_config(self, *a, **k):
        self.saved += 1


class _Context:
    def __init__(self):
        self.registered_web_apis = []

    def register_web_api(self, route, handler, methods, desc):
        self.registered_web_apis.append((route, handler, methods, desc))


class _Plugin:
    def __init__(self, eng, raw):
        self._engine = eng
        self._raw_config = raw
        self.context = _Context()


def _schema() -> dict:
    return json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))


def _raw_defaults() -> _Cfg:
    return _Cfg({k: v.get("default") for k, v in _schema().items()})


def _make():
    tmp = tempfile.mkdtemp()
    clock = _Clock()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=clock,
    )
    raw = _raw_defaults()
    plugin = _Plugin(eng, raw)
    api = panel_api_mod.PanelApi(plugin)
    return eng, raw, plugin, api, clock


def _req(query=None, body=None):
    panel_api_mod._web_request = _Req(query, body)


class PanelApiTest(unittest.TestCase):
    def setUp(self):
        panel_api_mod._json_response = lambda payload, status_code=200: payload
        self.eng, self.raw, self.plugin, self.api, self.clock = _make()

    def test_register_and_unregister_routes(self):
        done = self.api.register()
        self.assertEqual(len(done), len(self.api.routes()))
        routes = [r[0] for r in self.plugin.context.registered_web_apis]
        self.assertTrue(all(r.startswith("astrbot_plugin_proactive_social/panel/") for r in routes))
        self.assertIn("astrbot_plugin_proactive_social/panel/overview", routes)
        removed = self.api.unregister()
        self.assertEqual(removed, len(routes))
        self.assertEqual(self.plugin.context.registered_web_apis, [])

    def test_overview_ok(self):
        _req()
        out = asyncio.run(self.api.h_overview())
        self.assertEqual(out["status"], "ok")
        data = out["data"]
        for key in ("version", "running", "enabled", "accounts", "bots", "counts", "snooze", "status_text"):
            self.assertIn(key, data)
        self.assertEqual(data["version"], "5.5.0")
        self.assertIsInstance(data["bots"], list)

    def test_why_and_log(self):
        self.eng.state.data["intent_records"] = [
            {"at": NOW - 30, "bid": "b1", "uid": "u1", "intent": "想问问猫", "action": "blocked", "detail": "安静时段", "code": "quiet"},
            {"at": NOW - 10, "bid": "b1", "uid": "u1", "intent": "早安", "action": "sent", "text": "早呀"},
        ]
        user = self.eng.state.user("b1", "u1")
        user["name"] = "小明"
        user["proactive_log"] = [
            {"ts": NOW - 100, "text": "早呀", "why": "早安窗口", "thought": {"summary": "早安", "source": "greet"}},
            {"ts": NOW - 40, "text": "猫今天怎样", "why": "回访"},
        ]
        _req({"limit": "10"})
        why = asyncio.run(self.api.h_why())
        self.assertEqual(why["status"], "ok")
        recs = why["data"]["records"]
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["action_label"], "发了")
        self.assertEqual(recs[1]["action_label"], "没发")
        _req({"limit": "10"})
        log = asyncio.run(self.api.h_log())
        self.assertEqual(log["status"], "ok")
        rows = log["data"]["records"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["text"], "猫今天怎样")
        self.assertEqual(rows[0]["name"], "小明")
        self.assertEqual(rows[0]["why"], "回访")

    def test_overview_bots_are_structured(self):
        bot = self.eng.state.bot("b1")
        bot.setdefault("groups", {})["g1"] = {"name": "测试群"}
        user = self.eng.state.user("b1", "u1")
        user["umo"] = "aiocqhttp:private:u1"
        user["urge"] = 3.0
        user["proactive_sent"] = 5
        user["proactive_replied"] = 2
        _req()
        out = asyncio.run(self.api.h_overview())
        self.assertEqual(out["status"], "ok")
        bots = out["data"]["bots"]
        self.assertTrue(any(b["bid"] == "b1" for b in bots))
        b1 = next(b for b in bots if b["bid"] == "b1")
        for key in ("label", "live", "users", "groups", "persona", "urge_ready",
                    "last_send_ago", "cooldown_left", "breaker", "sent_total", "replied_total"):
            self.assertIn(key, b1)
        self.assertEqual(b1["groups"], 1)
        self.assertEqual(b1["sent_total"], 5)
        self.assertEqual(b1["replied_total"], 2)
        self.assertIsInstance(b1["breaker"], dict)
        self.assertIn("active", b1["breaker"])

    def test_settings_get_and_set(self):
        _req()
        got = asyncio.run(self.api.h_settings())
        self.assertEqual(got["status"], "ok")
        entries = got["data"]["entries"]
        self.assertEqual(len(entries), len(_schema()))
        self.assertTrue(any(g["id"] == "rhythm" for g in got["data"]["groups"]))
        # 正常写入 + 热生效 + 写盘
        _req(body={"key": "activity_level", "value": 30})
        res = asyncio.run(self.api.h_settings_set())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.raw["activity_level"], 30)
        self.assertEqual(self.eng.cfg.activity_level, 30)
        self.assertEqual(self.raw.saved, 1)
        # 越界拒绝且不落盘
        _req(body={"key": "activity_level", "value": 999})
        bad = asyncio.run(self.api.h_settings_set())
        self.assertEqual(bad["status"], "error")
        self.assertEqual(self.eng.cfg.activity_level, 30)
        self.assertEqual(self.raw.saved, 1)
        # 未知键拒绝
        _req(body={"key": "no_such_key", "value": 1})
        bad2 = asyncio.run(self.api.h_settings_set())
        self.assertEqual(bad2["status"], "error")
        # 布尔字符串归一
        _req(body={"key": "enabled", "value": "false"})
        res2 = asyncio.run(self.api.h_settings_set())
        self.assertEqual(res2["status"], "ok")
        self.assertIs(self.raw["enabled"], False)
        self.assertIs(self.eng.cfg.enabled, False)
        # 列表文本归一
        _req(body={"key": "proactive_provider_ids", "value": "p1\np2, p3"})
        res3 = asyncio.run(self.api.h_settings_set())
        self.assertEqual(res3["status"], "ok")
        self.assertEqual(list(self.eng.cfg.proactive_provider_ids), ["p1", "p2", "p3"])
        # 批量原子：一项非法则整批不生效
        before = self.raw.saved
        _req(body={"updates": {"activity_level": 25, "quiet_start": 99}})
        bad3 = asyncio.run(self.api.h_settings_set())
        self.assertEqual(bad3["status"], "error")
        self.assertEqual(self.raw["activity_level"], 30)
        self.assertEqual(self.raw.saved, before)

    def test_snooze_endpoints(self):
        _req(body={"minutes": 30})
        res = asyncio.run(self.api.h_snooze_set())
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["data"]["active"])
        self.assertAlmostEqual(self.eng.snooze_remaining(), 1800.0, places=3)
        _req()
        got = asyncio.run(self.api.h_snooze_get())
        self.assertTrue(got["data"]["active"])
        _req(body={"action": "clear"})
        res2 = asyncio.run(self.api.h_snooze_set())
        self.assertFalse(res2["data"]["active"])
        self.assertEqual(self.eng.snooze_remaining(), 0.0)

    def test_preview_and_trigger_require_running_engine(self):
        user = self.eng.state.user("b1", "u1")
        user["umo"] = "aiocqhttp:private:u1"
        _req(body={"bid": "b1", "uid": "u1"})
        prev = asyncio.run(self.api.h_preview())
        self.assertEqual(prev["status"], "ok")
        self.assertIn("没有在运行", prev["data"]["text"])
        _req(body={"bid": "b1"})
        trig = asyncio.run(self.api.h_trigger())
        self.assertEqual(trig["status"], "ok")
        self.assertIn("没有在运行", trig["data"]["text"])

    def test_groups_lists_state(self):
        bot = self.eng.state.bot("b1")
        bot.setdefault("groups", {})["g1"] = {
            "name": "测试群", "last_seen": NOW - 120, "flow_open_until": NOW + 60,
        }
        _req()
        out = asyncio.run(self.api.h_groups())
        self.assertEqual(out["status"], "ok")
        groups = out["data"]["groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["gid"], "g1")
        self.assertTrue(groups[0]["flow_open"])
        self.assertIn("status_text", out["data"])

    def test_panel_page_and_metadata_exist(self):
        meta = (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("name: panel", meta)
        self.assertIn("target: plugin_page", meta)
        page = PLUGIN_ROOT / "views" / "panel" / "index.html"
        self.assertTrue(page.is_file())
        text = page.read_text(encoding="utf-8")
        self.assertIn("bridge-sdk.js", text)
        self.assertIn("panel/", text)


class PanelUpgradeTest(unittest.TestCase):
    """v5.2.0：联动诊断、关键词筛选与面板工具。"""

    def setUp(self):
        panel_api_mod._json_response = lambda payload, status_code=200: payload
        self.eng, self.raw, self.plugin, self.api, self.clock = _make()

    def test_version_and_metadata(self):
        meta = (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn('version: "5.5.0"', meta)
        self.assertIn("    version: 2", meta)
        changelog = (PLUGIN_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertRegex(changelog, r"(?m)^## v5\.2\.1\b")

    def test_integrations_routes_and_payload(self):
        subs = [r[1] for r in self.api.routes()]
        self.assertIn("integrations", subs)
        _req()
        out = asyncio.run(self.api.h_integrations())
        self.assertEqual(out["status"], "ok")
        data = out["data"]
        self.assertEqual(data["version"], "5.5.0")
        self.assertIn("facade", data)
        self.assertIsInstance(data["facade"], dict)
        self.assertIn("connected", data["facade"])
        items = data["items"]
        self.assertEqual([i["key"] for i in items], ["core", "facade", "signals", "memory", "llm", "provider", "send"])
        for item in items:
            self.assertIn(item["level"], ("ok", "warn", "bad", "info"))
            self.assertTrue(item["label"])
            self.assertIsInstance(item["text"], str)

    def test_status_level_helpers(self):
        self.assertEqual(panel_api_mod._status_level("✅ 联动正常"), "ok")
        self.assertEqual(panel_api_mod._status_level("⚠️ 降级"), "warn")
        self.assertEqual(panel_api_mod._status_level("❌ 未连接"), "bad")
        self.assertEqual(panel_api_mod._status_level("独立模式"), "info")
        self.assertTrue(panel_api_mod._matches_q("猫", "想问问猫"))
        self.assertFalse(panel_api_mod._matches_q("猫", "早安"))

    def test_why_keyword_search_and_total(self):
        self.eng.state.data["intent_records"] = [
            {"at": NOW - 30, "bid": "b1", "uid": "u1", "intent": "想问问猫", "action": "blocked", "detail": "安静时段", "code": "quiet"},
            {"at": NOW - 20, "bid": "b1", "uid": "u1", "intent": "早安", "action": "sent", "text": "早呀"},
            {"at": NOW - 10, "bid": "b1", "uid": "u1", "intent": "猫今天怎样", "action": "sent", "text": "猫回来了"},
            {"at": NOW - 5, "bid": "b1", "uid": "u2", "intent": "天气", "action": "blocked", "detail": "猫毛过敏"},
        ]
        _req({"q": "猫", "limit": "10"})
        out = asyncio.run(self.api.h_why())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["data"]["total"], 3)
        self.assertEqual(len(out["data"]["records"]), 3)
        _req({"q": "猫", "action": "blocked", "limit": "10"})
        out2 = asyncio.run(self.api.h_why())
        self.assertEqual(out2["data"]["total"], 2)
        self.assertTrue(all(r["action"] == "blocked" for r in out2["data"]["records"]))
        _req({"q": "猫", "limit": "1"})
        out3 = asyncio.run(self.api.h_why())
        self.assertEqual(out3["data"]["total"], 3)
        self.assertEqual(len(out3["data"]["records"]), 1)

    def test_log_keyword_search_and_total(self):
        user = self.eng.state.user("b1", "u1")
        user["name"] = "小明"
        user["proactive_log"] = [
            {"ts": NOW - 100, "text": "早呀", "why": "早安窗口", "thought": {"summary": "早安"}},
            {"ts": NOW - 40, "text": "猫今天怎样", "why": "回访", "thought": {"summary": "问到猫"}},
        ]
        _req({"q": "猫", "limit": "10"})
        out = asyncio.run(self.api.h_log())
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["data"]["total"], 1)
        self.assertEqual(len(out["data"]["records"]), 1)
        self.assertEqual(out["data"]["records"][0]["text"], "猫今天怎样")
        _req({"q": "不存在", "limit": "10"})
        out2 = asyncio.run(self.api.h_log())
        self.assertEqual(out2["data"]["total"], 0)
        self.assertEqual(out2["data"]["records"], [])

    def test_panel_page_has_upgraded_tabs_and_controls(self):
        page = (PLUGIN_ROOT / "views" / "panel" / "index.html").read_text(encoding="utf-8")
        for marker in (
            'data-tab="link"', 'id="tab-link"', "integrations?",
            'id="whyQ"', 'id="logQ"', 'id="linkRefresh"', 'id="linkCopy"',
            'id="actAllCheck"', 'id="copyResult"',
            'id="settingsOnlyChanged"', 'id="settingsResetAll"',
            "applySettingsFilter", "resetAllSettings", "syncSettingDom",
        ):
            self.assertIn(marker, page, f"面板缺少升级标记：{marker}")


class ConfigMergeSaveTest(unittest.TestCase):
    """外部进程改过的配置键不能被插件整份写回覆盖。"""

    def test_save_config_updates_merges_disk_keys(self):
        from social.config import save_config_updates

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(
                json.dumps({"external_key": "keep", "activity_level": 10}),
                encoding="utf-8",
            )

            class _Cfg(dict):
                config_path = str(path)

            cfg = _Cfg({"activity_level": 10})
            save_config_updates(cfg, {"activity_level": 30})
            disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(disk["external_key"], "keep")
            self.assertEqual(disk["activity_level"], 30)
            self.assertEqual(cfg["activity_level"], 30)


if __name__ == "__main__":
    unittest.main()