"""主动社交网页面板后端。

AstrBot 4.30 的插件页面通过 `views/<name>/index.html` 提供，页面里的
`/api/plugin/page/bridge-sdk.js` 用 `bridge.apiGet/apiPost("panel/...")` 调用这里
注册的路由。路由必须带插件名前缀（宿主 dashboard/api/plugins.py 的
_match_registered_web_api 用 "/" + subpath 全匹配注册路由），所以这里统一用
`astrbot_plugin_proactive_social/panel/<sub>`。

所有接口只读或调用引擎已有入口（自检/预览/手动触发/配置自检），不在面板里
另造一套判定逻辑。设置写入只接受 `_conf_schema.json` 里存在的键，按 schema
做类型与范围校验，写盘后调用 `engine.apply_config` 原地生效。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

try:  # 4.27.5 起提供；旧宿主没有时面板退化为只读静态页
    from astrbot.api.web import json_response as _json_response
    from astrbot.api.web import request as _web_request
except Exception:  # pragma: no cover - 老宿主
    _json_response = None  # type: ignore[assignment]
    _web_request = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_proactive_social"
ROUTE_PREFIX = f"{PLUGIN_NAME}/panel/"
SCHEMA_NAME = "_conf_schema.json"
LOG_WINDOW_SECONDS = 7 * 24 * 3600
MAX_LIST = 200
SNOOZE_MAX_SECONDS = 30 * 24 * 3600

# 常用设置分组：只描述怎么分组，不复制默认值/范围（永远从 schema 现读）。
QUICK_GROUPS: Tuple[Tuple[str, str, str, Tuple[str, ...]], ...] = (
    (
        "rhythm",
        "节奏",
        "最常用的几项：整体活跃度、念头攒多快、刚聊完的静默期、心跳间隔。",
        (
            "enabled", "activity_level", "urge_refill_hours", "recent_talk_minutes",
            "user_cooldown_minutes", "heartbeat_min_minutes", "heartbeat_max_minutes",
        ),
    ),
    (
        "quiet",
        "安静与范围",
        "什么时候不打扰、允许在哪些地方主动开口。",
        (
            "quiet_start", "quiet_end", "timezone_offset", "allow_private_chat",
            "allow_group_chat", "llm_gate", "strict_proactive_provider",
            "max_message_length",
        ),
    ),
    (
        "group",
        "群聊",
        "群聊接话、破冰、起话头与限额。",
        (
            "group_flow_enabled", "group_air_enabled", "group_air_gap_seconds",
            "group_icebreak_enabled", "group_topic_enabled", "group_daily_total_cap",
            "group_proactive_gap_seconds",
        ),
    ),
    (
        "model",
        "模型与模式",
        "主动消息专用模型、运行模式与人格回退。",
        (
            "mode", "proactive_provider_ids", "use_core_facade", "quiet_clock",
            "persona_platform_fallback",
        ),
    ),
    (
        "care",
        "定向与权限",
        "特别关心、联系权限矩阵、指令权限。",
        (
            "special_care_enabled", "special_care_targets", "care_policy",
            "owner_only_commands", "allowed_trigger_uids",
        ),
    ),
)


def _json_safe(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, depth + 1) for v in value]
    return str(value)


def _fmt_ago(seconds: float) -> str:
    try:
        s = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "未知"
    if s < 60:
        return "刚刚" if s < 10 else f"{int(s)} 秒前"
    if s < 3600:
        return f"{int(s // 60)} 分钟前"
    if s < 86400:
        return f"{int(s // 3600)} 小时前"
    return f"{int(s // 86400)} 天前"


def _matches_q(q: str, *values: Any) -> bool:
    if not q:
        return True
    for value in values:
        if isinstance(value, (dict, list, tuple)):
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except Exception:
                text = str(value)
        else:
            text = str(value or "")
        if q in text.lower():
            return True
    return False


def _status_level(text: str) -> str:
    s = str(text or "").strip()
    if s.startswith("✅"):
        return "ok"
    if s.startswith("❌"):
        return "bad"
    if s.startswith("⚠"):
        return "warn"
    return "info"


class PanelApi:
    """插件面板接口。每个插件实例一个。"""

    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin
        self._log = logger
        self._schema = self._load_schema()

    # ─── 基础工具 ───────────────────────────────────────

    def _engine(self) -> Any:
        return getattr(self._plugin, "_engine", None)

    def _raw_config(self) -> Any:
        raw = getattr(self._plugin, "_raw_config", None)
        if isinstance(raw, dict):
            return raw
        eng = self._engine()
        raw = getattr(eng, "raw_config", None) if eng is not None else None
        return raw if isinstance(raw, dict) else {}

    def _load_schema(self) -> Dict[str, Any]:
        try:
            path = Path(__file__).resolve().parent.parent / SCHEMA_NAME
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            self._log.warning(f"[proactive_social] 读取配置 schema 失败: {exc}")
            return {}
        if not isinstance(data, dict):
            return {}
        # 兼容包装形态：{"plugin_config_schema": {"items": {...}}} / {"items": {...}}
        if "plugin_config_schema" in data and isinstance(data["plugin_config_schema"], dict):
            data = data["plugin_config_schema"]
        if "items" in data and isinstance(data["items"], dict):
            data = data["items"]
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}

    def _respond(self, payload: Dict[str, Any], status_code: int = 200) -> Any:
        if _json_response is None:
            return payload
        return _json_response(payload, status_code=status_code)

    def _ok(self, data: Any = None, **extra: Any) -> Any:
        body: Dict[str, Any] = {"status": "ok", "data": data}
        body.update(extra)
        return self._respond(body)

    def _fail(self, message: str, code: str = "error", **extra: Any) -> Any:
        body: Dict[str, Any] = {"status": "error", "code": code, "message": str(message)}
        body.update(extra)
        return self._respond(body)

    async def _json(self) -> Dict[str, Any]:
        if _web_request is None:
            return {}
        try:
            data = await _web_request.json(default={})
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    def _q(self, key: str, default: str = "") -> str:
        if _web_request is None:
            return default
        try:
            value = _web_request.query.get(key)
        except Exception:
            value = None
        if value is None:
            return default
        return str(value)

    def _q_int(self, key: str, default: int, lo: int = 0, hi: int = MAX_LIST) -> int:
        try:
            value = int(float(self._q(key, str(default))))
        except (TypeError, ValueError):
            value = default
        return max(lo, min(hi, value))

    # ─── 账号与作用域 ───────────────────────────────────

    def _accounts(self) -> List[Dict[str, Any]]:
        eng = self._engine()
        if eng is None:
            return []
        rows: List[Dict[str, Any]] = []
        seen = set()
        try:
            scopes = list(eng._account_scopes())
        except Exception:
            scopes = []
        for bid, platform in scopes:
            bid = str(bid or "")
            platform = str(platform or "")
            if not bid or (bid, platform) in seen:
                continue
            seen.add((bid, platform))
            live = False
            try:
                live = bool(eng._candidate_scope_live(bid, platform))
            except Exception:
                live = False
            try:
                label = str(eng._bot_label(bid) or bid)
            except Exception:
                label = bid
            rows.append({
                "bid": bid,
                "platform": platform,
                "label": label,
                "live": live,
            })
        rows.sort(key=lambda r: (not r["live"], r["bid"], r["platform"]))
        return rows

    def _resolve_account(self, bid: str = "", platform: str = "") -> Tuple[str, str]:
        eng = self._engine()
        accounts = self._accounts()
        bid = str(bid or "").strip()
        platform = str(platform or "").strip()
        if bid:
            if platform:
                return bid, platform
            for row in accounts:
                if row["bid"] == bid:
                    return bid, row["platform"]
            try:
                return bid, str(eng._account_platform(bid) or "") if eng is not None else ""
            except Exception:
                return bid, ""
        for row in accounts:
            if row["live"]:
                return row["bid"], row["platform"]
        if accounts:
            return accounts[0]["bid"], accounts[0]["platform"]
        return "", ""

    def _user_name(self, eng: Any, bid: str, uid: str, platform: str = "") -> str:
        if not uid:
            return ""
        try:
            finder = getattr(getattr(eng, "state", None), "find_user", None)
            if callable(finder):
                rec = finder(bid, uid, platform=platform or None)
                if isinstance(rec, dict):
                    name = str(rec.get("name") or rec.get("nickname") or "").strip()
                    if name:
                        return name
        except Exception:
            pass
        try:
            bots = eng.state.data.get("bots") or {}
            bot = bots.get(bid) or {}
            tables = [bot.get("users") or {}]
            for bucket in (bot.get("_user_platforms") or {}).values():
                if isinstance(bucket, dict):
                    tables.append(bucket.get("users") or bucket)
            for table in tables:
                if isinstance(table, dict) and isinstance(table.get(uid), dict):
                    name = str(table[uid].get("name") or table[uid].get("nickname") or "").strip()
                    if name:
                        return name
        except Exception:
            pass
        return ""

    # ─── 路由注册 ───────────────────────────────────────

    def routes(self) -> List[Tuple[str, str, List[str]]]:
        return [
            ("h_overview", "overview", ["GET"]),
            ("h_why", "why", ["GET"]),
            ("h_log", "log", ["GET"]),
            ("h_groups", "groups", ["GET"]),
            ("h_selfcheck", "selfcheck", ["POST"]),
            ("h_preview", "preview", ["POST"]),
            ("h_trigger", "trigger", ["POST"]),
            ("h_trigger_group", "trigger_group", ["POST"]),
            ("h_config_check", "config_check", ["GET"]),
            ("h_memory_check", "memory_check", ["GET"]),
            ("h_group_check", "group_check", ["GET"]),
            ("h_status", "status", ["GET"]),
            ("h_integrations", "integrations", ["GET"]),
            ("h_settings", "settings", ["GET"]),
            ("h_settings_set", "settings/set", ["POST"]),
            ("h_snooze_get", "snooze", ["GET"]),
            ("h_snooze_set", "snooze/set", ["POST"]),
        ]

    def register(self) -> List[str]:
        context = getattr(self._plugin, "context", None)
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            return []
        done: List[str] = []
        for handler_name, sub, methods in self.routes():
            handler = getattr(self, handler_name, None)
            if handler is None:
                continue
            try:
                register(f"{ROUTE_PREFIX}{sub}", handler, methods, f"主动社交面板: {sub}")
                done.append(sub)
            except Exception as exc:
                self._log.warning(f"[proactive_social] 注册面板接口 {sub} 失败: {exc}")
        return done

    def unregister(self) -> int:
        context = getattr(self._plugin, "context", None)
        apis = getattr(context, "registered_web_apis", None)
        if not isinstance(apis, list):
            return 0
        removed = 0
        keep: List[Any] = []
        for item in apis:
            route = item[0] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            handler = item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else None
            owner = getattr(handler, "__self__", None)
            if isinstance(route, str) and route.startswith(ROUTE_PREFIX) and owner is self:
                removed += 1
                continue
            keep.append(item)
        if removed:
            apis[:] = keep
        return removed

    # ─── 读取接口 ───────────────────────────────────────

    def _bot_cards(self, eng: Any, now: float) -> List[Dict[str, Any]]:
        """按角色给出结构化状态卡，供概览页逐个渲染；口径与 _per_bot_status_text 同源。"""
        out: List[Dict[str, Any]] = []
        try:
            bot_rows = list(eng._bot_items())
        except Exception:
            return out
        try:
            from . import desire
            fire = float(desire.FIRE_THRESHOLD)
        except Exception:
            fire = 2.0
        num = getattr(eng, "_num", lambda v, d=0.0: float(v or d))
        rows_by_bid: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {}
        try:
            for rb, rp, ru, rec in eng._user_rows():
                rows_by_bid.setdefault(str(rb), []).append((str(rp), str(ru), rec))
        except Exception:
            pass
        for bid, bot in bot_rows[:12]:
            bid = str(bid)
            if not isinstance(bot, dict):
                continue
            user_rows = rows_by_bid.get(bid, [])
            groups = bot.get("groups") if isinstance(bot.get("groups"), dict) else {}
            hot = 0
            last_send = 0.0
            streak = 0
            gap_left = 0.0
            sent_total = 0
            replied_total = 0
            for platform, uid, u in user_rows:
                if not isinstance(u, dict):
                    continue
                try:
                    if num(u.get("urge", 0.0)) >= fire:
                        hot += 1
                    last_send = max(last_send, num(u.get("last_sent", 0)))
                    streak = max(streak, int(num(u.get("no_reply_streak", 0))))
                    sent_total += int(num(u.get("proactive_sent", 0)))
                    replied_total += int(num(u.get("proactive_replied", 0)))
                except Exception:
                    pass
                try:
                    tier = eng._tier_of(bid, uid, u, None, now)[0]
                    sc = None
                    try:
                        sc = type(eng)._special_care_now(eng, uid, u)
                    except Exception:
                        pass
                    gap_left = max(gap_left, eng._gap_left(u, tier, now, special_care=sc))
                except Exception:
                    pass
            platform = ""
            try:
                platform = str(eng._account_platform(bid) or "")
            except Exception:
                pass
            if not platform and user_rows:
                platform = user_rows[0][0]
            live = False
            try:
                live = bool(eng._candidate_scope_live(bid, platform)) if platform else False
            except Exception:
                live = False
            breaker = {"active": False, "left_min": 0, "streak": 0, "err": ""}
            try:
                slot = eng._breaker_slot(bid) or {}
                left = max(0.0, float(slot.get("until", 0.0) or 0.0) - now)
                breaker = {
                    "active": left > 0,
                    "left_min": int(left / 60),
                    "streak": int(slot.get("streak", 0) or 0),
                    "err": str(slot.get("err", "") or ""),
                }
            except Exception:
                pass
            try:
                label = str(eng._bot_label(bid) or bid)
            except Exception:
                label = bid
            last_persona = getattr(eng, "_last_persona", None)
            persona = ""
            if isinstance(last_persona, dict):
                persona = str(last_persona.get(bid, "") or "")
            out.append({
                "bid": bid,
                "label": label,
                "platform": platform,
                "live": live,
                "users": len(user_rows),
                "groups": len(groups),
                "persona": persona,
                "urge_ready": hot,
                "no_reply_max": streak,
                "last_send": last_send,
                "last_send_ago": _fmt_ago(now - last_send) if last_send else "还没发过",
                "cooldown_left": int(max(0.0, gap_left) / 60),
                "breaker": breaker,
                "sent_total": sent_total,
                "replied_total": replied_total,
            })
        out.sort(key=lambda r: (not r["live"], -r["users"]))
        return out

    async def h_overview(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            from . import __version__
            bid = self._q("bid")
            platform = self._q("platform")
            bid, platform = self._resolve_account(bid, platform)
            now = eng._time()
            cfg = eng.cfg
            bots = eng.state.data.get("bots") if isinstance(eng.state.data, dict) else {}
            bots = bots if isinstance(bots, dict) else {}
            users_count = 0
            try:
                users_count = sum(1 for _ in eng.state.iter_users())
            except Exception:
                users_count = 0
            groups_count = sum(
                len(b.get("groups") or {}) for b in bots.values() if isinstance(b, dict)
            )
            metrics = _json_safe(dict(getattr(eng, "_m", {}) or {}))
            status_text = ""
            try:
                status_text = await eng.status_text(bid=bid, uid="")
            except Exception as exc:
                status_text = f"获取状态失败: {exc}"
            snooze_left = eng.snooze_remaining(now)
            data = {
                "version": __version__,
                "now": now,
                "running": bool(getattr(eng, "running", False)),
                "enabled": bool(cfg.enabled),
                "mode": str(cfg.mode),
                "activity_level": cfg.activity_level,
                "quiet_start": cfg.quiet_start,
                "quiet_end": cfg.quiet_end,
                "allow_private_chat": bool(cfg.allow_private_chat),
                "allow_group_chat": bool(cfg.allow_group_chat),
                "accounts": self._accounts(),
                "bots": self._bot_cards(eng, now),
                "selected": {"bid": bid, "platform": platform},
                "snooze": {
                    "active": snooze_left > 0,
                    "remaining": int(snooze_left),
                    "until": eng.snooze_until(),
                    "text": eng.snooze_text(now),
                },
                "counts": {
                    "users": users_count,
                    "groups": groups_count,
                    "sent_total": metrics.get("sent_total", 0),
                    "sent_run": metrics.get("sent_run", 0),
                    "rounds": metrics.get("rounds", 0),
                    "rounds_run": metrics.get("rounds_run", 0),
                    "last_heartbeat": metrics.get("last_heartbeat", 0),
                    "last_settled": metrics.get("last_settled", 0),
                    "last_ready": metrics.get("last_ready", 0),
                    "last_failure": metrics.get("last_failure", ""),
                },
                "metrics": metrics,
                "status_text": status_text,
            }
            return self._ok(data)
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 overview 失败")
            return self._fail(str(exc))

    async def h_why(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            limit = self._q_int("limit", 60, 1, MAX_LIST)
            action = self._q("action")
            uid_f = self._q("uid")
            bid_f = self._q("bid")
            q = self._q("q").strip().lower()
            rows = eng.state.data.get("intent_records") if isinstance(eng.state.data, dict) else []
            rows = rows if isinstance(rows, list) else []
            try:
                from .intent_record import ACTION_LABELS
            except Exception:
                ACTION_LABELS = {}
            out: List[Dict[str, Any]] = []
            total = 0
            for row in reversed(rows):
                if not isinstance(row, dict):
                    continue
                if action and str(row.get("action") or "") != action:
                    continue
                if uid_f and str(row.get("uid") or "") != uid_f:
                    continue
                if bid_f and str(row.get("bid") or "") != bid_f:
                    continue
                item = dict(row)
                item["action_label"] = ACTION_LABELS.get(str(row.get("action") or ""), str(row.get("action") or ""))
                item["name"] = self._user_name(eng, str(row.get("bid") or ""), str(row.get("uid") or ""))
                if q and not _matches_q(
                    q,
                    row.get("uid"), row.get("bid"), row.get("intent"), row.get("detail"),
                    row.get("text"), row.get("code"), row.get("action"),
                    row.get("why"), item["action_label"], item["name"],
                ):
                    continue
                total += 1
                if len(out) < limit:
                    out.append(item)
            return self._ok({
                "records": _json_safe(out),
                "actions": _json_safe(ACTION_LABELS),
                "total": total,
            })
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 why 失败")
            return self._fail(str(exc))

    async def h_log(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            now = eng._time()
            limit = self._q_int("limit", 80, 1, MAX_LIST)
            uid_f = self._q("uid").strip()
            bid_f = self._q("bid").strip()
            q = self._q("q").strip().lower()
            rows: List[Dict[str, Any]] = []
            try:
                scopes = list(eng._account_scopes())
            except Exception:
                scopes = []
            for row_bid, row_platform in scopes:
                if bid_f and str(row_bid) != bid_f:
                    continue
                try:
                    with eng._account_scope(row_bid, row_platform):
                        visible = list((eng.state.bot(row_bid).get("users") or {}).items())
                        for uid, _u in visible:
                            if uid_f and str(uid) != uid_f:
                                continue
                            log = eng.state.recent_proactive(row_bid, uid, now)
                            if not log:
                                continue
                            name = self._user_name(eng, row_bid, str(uid), row_platform) or str(uid)
                            for e in log:
                                if not isinstance(e, dict):
                                    continue
                                ts = float(e.get("ts", 0) or 0)
                                if ts and now - ts > LOG_WINDOW_SECONDS:
                                    continue
                                rows.append({
                                    "ts": ts,
                                    "ago": _fmt_ago(now - ts) if ts else "",
                                    "bid": str(row_bid),
                                    "platform": str(row_platform),
                                    "uid": str(uid),
                                    "name": name,
                                    "text": str(e.get("text", "") or ""),
                                    "why": str(e.get("why", "") or ""),
                                    "thought": _json_safe(e.get("thought")),
                                })
                except Exception as exc:
                    self._log.debug(f"[proactive_social] 面板读取记录失败 {row_bid}: {exc}")
            rows.sort(key=lambda r: -float(r.get("ts") or 0))
            if q:
                rows = [
                    r for r in rows
                    if _matches_q(
                        q, r.get("uid"), r.get("name"), r.get("text"),
                        r.get("why"), r.get("thought"),
                    )
                ]
            return self._ok({"records": rows[:limit], "total": len(rows)})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 log 失败")
            return self._fail(str(exc))

    async def h_groups(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            now = eng._time()
            bots = eng.state.data.get("bots") if isinstance(eng.state.data, dict) else {}
            bots = bots if isinstance(bots, dict) else {}
            out: List[Dict[str, Any]] = []
            for bid, bot in bots.items():
                if not isinstance(bot, dict):
                    continue
                for gid, g in (bot.get("groups") or {}).items():
                    if not isinstance(g, dict):
                        continue
                    used = 0
                    try:
                        day = eng._moment_of(str(bid), now).strftime("%Y-%m-%d")
                        used = int(eng.state.group_send_count(str(bid), day) or 0)
                    except Exception:
                        used = 0
                    last_block = {}
                    try:
                        last_block = eng.state.last_group_block(str(bid), str(gid))
                    except Exception:
                        last_block = {}
                    out.append({
                        "bid": str(bid),
                        "gid": str(gid),
                        "name": str(g.get("name") or gid),
                        "last_seen": g.get("last_seen", 0),
                        "last_seen_ago": _fmt_ago(now - float(g.get("last_seen", 0) or 0)) if g.get("last_seen") else "",
                        "flow_open": bool(float(g.get("flow_open_until", 0) or 0) > now),
                        "blocked": bool(float(g.get("blocked_until", 0) or 0) > now),
                        "blocked_until": g.get("blocked_until", 0),
                        "blocked_reason": str(g.get("blocked_reason", "") or ""),
                        "last_block": _json_safe(last_block),
                        "used_today": used,
                        "last_bot_spoke": g.get("last_bot_spoke", 0),
                    })
            out.sort(key=lambda r: -float(r.get("last_seen") or 0))
            text = ""
            try:
                text = eng.group_status_text()
            except Exception as exc:
                text = f"获取群状态失败: {exc}"
            return self._ok({"groups": out, "status_text": text})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 groups 失败")
            return self._fail(str(exc))

    async def h_status(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            bid, platform = self._resolve_account(self._q("bid"), self._q("platform"))
            uid = self._q("uid").strip()
            text = await eng.status_text(bid=bid, uid=uid)
            return self._ok({"text": text, "bid": bid, "platform": platform})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 status 失败")
            return self._fail(str(exc))

    async def h_integrations(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            bid, platform = self._resolve_account(self._q("bid"), self._q("platform"))
            # 刷新存活探测，面板显示的是这次探测后的状态，不是缓存里的旧结论。
            facade_fn = getattr(eng, "_facade_status_text", None)
            if callable(facade_fn):
                try:
                    facade_fn()
                except Exception as exc:
                    self._log.debug(f"[proactive_social] 面板刷新门面状态失败: {exc}")
            specs = (
                ("core", "Core 状态", "_core_status_text"),
                ("facade", "门面", "_facade_status_text"),
                ("signals", "信号写回", "_signals_status_text"),
                ("memory", "记忆联动", "_memory_status_text"),
                ("llm", "LLM", "_llm_status_text"),
                ("provider", "模型", "_provider_status_text"),
                ("send", "发送通道", "_send_status_text"),
            )
            items: List[Dict[str, Any]] = []
            for key, label, attr in specs:
                fn = getattr(eng, attr, None)
                if callable(fn):
                    try:
                        text = str(fn() or "")
                    except Exception as exc:
                        text = f"读取失败：{exc}"
                        self._log.debug(f"[proactive_social] 面板联动读取 {attr} 失败: {exc}")
                else:
                    text = "当前版本没有提供这项诊断"
                items.append({
                    "key": key,
                    "label": label,
                    "text": text,
                    "level": _status_level(text),
                })
            facade: Dict[str, Any] = {}
            try:
                from . import core_facade
                facade = core_facade.status()
            except Exception as exc:
                facade = {"connected": False, "reason": f"读取门面状态失败：{exc}"}
            from . import __version__
            cfg = eng.cfg
            return self._ok({
                "version": __version__,
                "mode": str(getattr(cfg, "mode", "") or ""),
                "use_core_facade": str(getattr(cfg, "use_core_facade", "") or ""),
                "memory_bridge_enabled": bool(getattr(cfg, "memory_bridge_enabled", False)),
                "bid": bid,
                "platform": platform,
                "items": items,
                "facade": _json_safe(facade),
            })
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 integrations 失败")
            return self._fail(str(exc))

    # ─── 操作接口 ───────────────────────────────────────

    async def h_selfcheck(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            m = await eng.dry_run()
            settled = m.get("last_settled") or 0
            prev = m.get("prev_settled") or 0
            now = eng._time()
            if settled <= 0:
                settle_text = "还没跑过"
            else:
                settle_text = f"{_fmt_ago(now - settled)}（这次自检刚结算完）"
                if prev > 0:
                    settle_text += f"；自检前那次心跳结算：{_fmt_ago(now - prev)}"
                else:
                    settle_text += "；自检前这次启动还没跑过心跳结算"
            text = (
                "自检完成（没有发送任何消息，也没有调用模型）：\n"
                f"  已认识的人：{m.get('last_settled_users', 0)}\n"
                f"  念头已攒够、闸门也放行的：{m.get('last_ready', 0)}\n"
                f"  上次结算：{settle_text}\n"
                f"  说明：{m.get('last_failure') or '链路正常，等下一个心跳就会尝试主动联系'}"
            )
            return self._ok({"text": text, "metrics": _json_safe(dict(m))})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 selfcheck 失败")
            return self._fail(str(exc))

    async def h_preview(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            body = await self._json()
            bid, platform = self._resolve_account(str(body.get("bid") or ""), str(body.get("platform") or ""))
            if not bid:
                return self._fail("没有可用的 bot 账号：先在聊天里让 bot 收到一条消息")
            uid = str(body.get("uid") or "").strip()
            with eng._account_scope(bid, platform):
                text = await eng.preview_once(bid, uid)
            return self._ok({"text": text, "bid": bid, "platform": platform})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 preview 失败")
            return self._fail(str(exc))

    async def h_trigger(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            body = await self._json()
            bid, platform = self._resolve_account(str(body.get("bid") or ""), str(body.get("platform") or ""))
            if not bid:
                return self._fail("没有可用的 bot 账号")
            with eng._account_scope(bid, platform):
                text = await eng.trigger_once(bid)
            return self._ok({"text": text, "bid": bid, "platform": platform})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 trigger 失败")
            return self._fail(str(exc))

    async def h_trigger_group(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            body = await self._json()
            bid, platform = self._resolve_account(str(body.get("bid") or ""), str(body.get("platform") or ""))
            gid = str(body.get("gid") or "").strip()
            mode = str(body.get("mode") or "icebreak").strip().lower()
            if mode not in ("icebreak", "topic"):
                mode = "icebreak"
            if not bid:
                return self._fail("没有可用的 bot 账号")
            if not gid:
                return self._fail("缺少群号")
            with eng._account_scope(bid, platform):
                text = await eng.trigger_group_once(bid, gid, mode=mode)
            return self._ok({"text": text, "bid": bid, "platform": platform, "gid": gid, "mode": mode})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 trigger_group 失败")
            return self._fail(str(exc))

    async def h_config_check(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            bid, _platform = self._resolve_account(self._q("bid"), self._q("platform"))
            if not bid:
                return self._fail("没有可用的 bot 账号")
            return self._ok({"text": eng.config_selfcheck(bid)})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 config_check 失败")
            return self._fail(str(exc))

    async def h_memory_check(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            bid, _platform = self._resolve_account(self._q("bid"), self._q("platform"))
            uid = self._q("uid").strip()
            if not bid:
                return self._fail("没有可用的 bot 账号")
            return self._ok({"text": eng.memory_selfcheck(bid, uid)})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 memory_check 失败")
            return self._fail(str(exc))

    async def h_group_check(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            bid, platform = self._resolve_account(self._q("bid"), self._q("platform"))
            gid = self._q("gid").strip()
            if not bid:
                return self._fail("没有可用的 bot 账号")
            if not gid:
                return self._fail("缺少群号")
            with eng._account_scope(bid, platform):
                text = await eng.group_gate_selfcheck(bid, gid)
            return self._ok({"text": text})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 group_check 失败")
            return self._fail(str(exc))

    # ─── 设置读写 ───────────────────────────────────────

    def _schema_entry(self, key: str, raw: Dict[str, Any]) -> Dict[str, Any]:
        meta = self._schema.get(key) or {}
        value = raw.get(key, meta.get("default"))
        return {
            "key": key,
            "type": str(meta.get("type") or "string"),
            "description": str(meta.get("description") or key),
            "hint": str(meta.get("hint") or ""),
            "default": meta.get("default"),
            "min": meta.get("min"),
            "max": meta.get("max"),
            "options": meta.get("options"),
            "value": value,
        }

    async def h_settings(self, **_kw: Any) -> Any:
        try:
            raw = self._raw_config()
            if not isinstance(raw, dict):
                return self._fail("配置对象不可读")
            entries = [self._schema_entry(k, raw) for k in self._schema]
            groups = []
            used = set()
            for gid, title, note, keys in QUICK_GROUPS:
                gkeys = [k for k in keys if k in self._schema]
                used.update(gkeys)
                groups.append({"id": gid, "title": title, "note": note, "keys": gkeys})
            groups.append({
                "id": "all",
                "title": "全部配置",
                "note": "其余全部配置项（共 %d 项）。按描述搜索，改完即时生效。" % len(self._schema),
                "keys": list(self._schema),
            })
            return self._ok({"entries": _json_safe(entries), "groups": groups})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 settings 失败")
            return self._fail(str(exc))

    def _coerce_value(self, key: str, meta: Dict[str, Any], value: Any) -> Any:
        typ = str(meta.get("type") or "string")
        label = str(meta.get("description") or key)
        if typ == "bool":
            if isinstance(value, bool):
                out = value
            elif isinstance(value, (int, float)) and value in (0, 1):
                out = bool(value)
            elif isinstance(value, str) and value.strip().lower() in ("true", "1", "on", "yes", "开", "启用"):
                out = True
            elif isinstance(value, str) and value.strip().lower() in ("false", "0", "off", "no", "关", "停用"):
                out = False
            else:
                raise ValueError(f"「{label}」需要开/关（布尔值）")
            return out
        if typ in ("int", "float"):
            if isinstance(value, bool):
                raise ValueError(f"「{label}」需要数字")
            try:
                num = float(str(value).strip()) if isinstance(value, str) else float(value)
            except (TypeError, ValueError):
                raise ValueError(f"「{label}」需要数字")
            if typ == "int":
                if num != int(num):
                    raise ValueError(f"「{label}」需要整数")
                out = int(num)
            else:
                out = num
            lo, hi = meta.get("min"), meta.get("max")
            try:
                lo_num = float(lo) if lo is not None else None
            except (TypeError, ValueError):
                lo_num = None
            try:
                hi_num = float(hi) if hi is not None else None
            except (TypeError, ValueError):
                hi_num = None
            if lo_num is not None and out < lo_num:
                raise ValueError(f"「{label}」不能小于 {lo}")
            if hi_num is not None and out > hi_num:
                raise ValueError(f"「{label}」不能大于 {hi}")
            return out
        if typ == "list":
            if isinstance(value, str):
                parts = re.split(r"[\n,;]+", value)
                out = [p.strip() for p in parts if p.strip()]
            elif isinstance(value, (list, tuple)):
                out = [str(x).strip() for x in value if str(x).strip()]
            else:
                raise ValueError(f"「{label}」需要列表（一行一项或逗号分隔）")
            return out
        # string
        out = "" if value is None else str(value)
        options = meta.get("options")
        if isinstance(options, list) and options:
            allowed = [str(o) for o in options]
            if out not in allowed:
                raise ValueError(f"「{label}」只能选：" + "、".join(allowed))
        return out

    async def h_settings_set(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            raw = self._raw_config()
            if eng is None:
                return self._fail("引擎未初始化")
            if not isinstance(raw, dict):
                return self._fail("配置对象不可写")
            body = await self._json()
            updates: Dict[str, Any] = {}
            if isinstance(body.get("updates"), dict):
                updates.update(body["updates"])
            if "key" in body:
                updates[str(body.get("key") or "")] = body.get("value")
            if not updates:
                return self._fail("没有要保存的配置项")
            coerced: Dict[str, Any] = {}
            for key, value in updates.items():
                key = str(key or "")
                meta = self._schema.get(key)
                if not meta:
                    return self._fail(f"不认识配置项 {key}", code="unknown_key")
                try:
                    coerced[key] = self._coerce_value(key, meta, value)
                except ValueError as exc:
                    return self._fail(str(exc), code="bad_value", key=key)
            previous = {key: raw.get(key) for key in coerced}
            for key, value in coerced.items():
                raw[key] = value
            save = getattr(raw, "save_config", None)
            saved = False
            if callable(save):
                try:
                    save()
                    saved = True
                except Exception as exc:
                    for key, old in previous.items():
                        if old is None:
                            raw.pop(key, None)
                        else:
                            raw[key] = old
                    return self._fail(f"写配置文件失败: {exc}", code="save_failed")
            else:
                saved = True
            try:
                eng.apply_config(raw)
            except Exception as exc:
                self._log.warning(f"[proactive_social] 面板设置热生效失败: {exc}")
                return self._fail(f"配置已写入，但热生效失败: {exc}", code="apply_failed")
            effective = {}
            for key in coerced:
                effective[key] = _json_safe(getattr(eng.cfg, key, raw.get(key)))
            return self._ok({"saved": saved, "effective": effective})
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 settings/set 失败")
            return self._fail(str(exc))

    # ─── 临时免打扰 ─────────────────────────────────────

    async def h_snooze_get(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            now = eng._time()
            left = eng.snooze_remaining(now)
            return self._ok({
                "active": left > 0,
                "remaining": int(left),
                "until": eng.snooze_until(),
                "text": eng.snooze_text(now),
            })
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 snooze 读取失败")
            return self._fail(str(exc))

    async def h_snooze_set(self, **_kw: Any) -> Any:
        try:
            eng = self._engine()
            if eng is None:
                return self._fail("引擎未初始化")
            body = await self._json()
            action = str(body.get("action") or "").strip().lower()
            if action in ("clear", "off", "cancel", "取消", "恢复"):
                eng.clear_snooze()
            else:
                seconds = 0.0
                if body.get("seconds") is not None:
                    try:
                        seconds = float(body.get("seconds"))
                    except (TypeError, ValueError):
                        seconds = 0.0
                elif body.get("minutes") is not None:
                    try:
                        seconds = float(body.get("minutes")) * 60.0
                    except (TypeError, ValueError):
                        seconds = 0.0
                elif body.get("until") is not None:
                    try:
                        seconds = float(body.get("until")) - eng._time()
                    except (TypeError, ValueError):
                        seconds = 0.0
                else:
                    return self._fail("缺少时长（minutes / seconds）", code="bad_value")
                if seconds <= 0:
                    eng.clear_snooze()
                else:
                    seconds = min(seconds, SNOOZE_MAX_SECONDS)
                    eng.set_snooze(seconds, reason="panel")
            now = eng._time()
            left = eng.snooze_remaining(now)
            return self._ok({
                "active": left > 0,
                "remaining": int(left),
                "until": eng.snooze_until(),
                "text": eng.snooze_text(now),
            })
        except Exception as exc:
            self._log.exception("[proactive_social] 面板 snooze 设置失败")
            return self._fail(str(exc))
