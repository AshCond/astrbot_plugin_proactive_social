"""联系人显式状态机。

状态：idle → impulse → hesitating → drafting → revising → ready → sent → waiting
      → replied / ignored → aftermath → cooling → idle

每个状态转移都有时间戳；等待/未回由 tick 按时间推进。状态存在 user 记录的
``mind_state`` 里，重启可恢复，面板可查。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from . import behaviors

KEY = "mind_state"

IDLE = "idle"
IMPULSE = "impulse"
HESITATING = "hesitating"
DRAFTING = "drafting"
REVISING = "revising"
READY = "ready"
SENT = "sent"
WAITING = "waiting"
REPLIED = "replied"
IGNORED = "ignored"
AFTERMATH = "aftermath"
COOLING = "cooling"

TRANSITIONS: Dict[str, Dict[str, str]] = {
    IDLE: {"impulse": IMPULSE},
    IMPULSE: {"hesitate": HESITATING, "abort": IDLE},
    HESITATING: {"draft": DRAFTING, "hesitate": HESITATING, "abort": IDLE},
    DRAFTING: {"revise": REVISING, "ready": READY, "abort": IDLE, "draft": DRAFTING},
    REVISING: {"revise": REVISING, "draft": DRAFTING, "ready": READY, "abort": IDLE},
    READY: {"send": SENT, "abort": IDLE},
    SENT: {"wait": WAITING},
    WAITING: {"reply": REPLIED, "ignore": IGNORED, "send": SENT, "impulse": IMPULSE},
    IGNORED: {"reply": REPLIED, "accept": AFTERMATH, "ignore": IGNORED, "impulse": IMPULSE},
    REPLIED: {"settle": AFTERMATH, "impulse": IMPULSE},
    AFTERMATH: {"cool": COOLING, "impulse": IMPULSE},
    COOLING: {"idle": IDLE, "impulse": IMPULSE},
}

# 等待多久算「未回」，未回多久后接受等待，冷却多久回到 idle。
IGNORE_AFTER = 1800.0          # 30 分钟
ACCEPT_AFTER = 86400.0         # 24 小时
AFTERMATH_SECONDS = 1800.0
COOL_SECONDS = 4 * 3600.0
# 同一等待周期内两次微行为的最小间隔（确定性，不受 tick 频率影响）。
BEHAVIOR_MIN_GAP_SECONDS = 300.0
MAX_TRACE = 12
MAX_BEHAVIORS = 80


def default_state(now: float = 0.0) -> Dict[str, Any]:
    return {
        "state": IDLE,
        "since": float(now or 0.0),
        "impulse_at": 0.0,
        "sent_at": 0.0,
        "waiting_since": 0.0,
        "ignored_at": 0.0,
        "replied_at": 0.0,
        "last_behavior_at": 0.0,
        "last_behavior_tick": 0.0,
        "affect": {"tension": 0.0, "arousal": 0.0, "valence": 0.0},
        "behaviors": [],
        "trace": [],
        "last_sent_text": "",
        "reply_count": 0,
    }


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def read(user: Dict[str, Any], now: float = 0.0) -> Dict[str, Any]:
    raw = user.get(KEY) if isinstance(user, dict) else None
    state = default_state(now)
    if isinstance(raw, dict):
        state.update(raw)
        affect = raw.get("affect") if isinstance(raw.get("affect"), dict) else {}
        state["affect"] = {
            "tension": _num(affect.get("tension"), 0.0),
            "arousal": _num(affect.get("arousal"), 0.0),
            "valence": _num(affect.get("valence"), 0.0),
        }
        if not isinstance(state.get("behaviors"), list):
            state["behaviors"] = []
        if not isinstance(state.get("trace"), list):
            state["trace"] = []
    if isinstance(user, dict):
        user[KEY] = state
    return state


def write(user: Dict[str, Any], state: Dict[str, Any]) -> None:
    if isinstance(user, dict):
        user[KEY] = state


def can(state: str, event: str) -> bool:
    return event in TRANSITIONS.get(state, {})


def advance(user: Dict[str, Any], event: str, now: float, **extra: Any) -> Dict[str, Any]:
    st = read(user, now)
    current = str(st.get("state") or IDLE)
    target = TRANSITIONS.get(current, {}).get(event)
    if target is None:
        return st
    st["state"] = target
    st["since"] = float(now)
    if event == "send":
        st["sent_at"] = float(now)
        st["waiting_since"] = float(now)
        st["ignored_at"] = 0.0
    for key, value in extra.items():
        st[key] = value
    write(user, st)
    return st


def decay_affect(affect: Dict[str, Any], dt: float) -> Dict[str, Any]:
    if dt <= 0:
        return affect
    out = dict(affect)
    # 紧张/唤醒半衰期 30 分钟；愉悦半衰期 2 小时。
    half_t = 0.5 ** (dt / 1800.0)
    half_v = 0.5 ** (dt / 7200.0)
    out["tension"] = round(_num(affect.get("tension")) * half_t, 4)
    out["arousal"] = round(_num(affect.get("arousal")) * half_t, 4)
    out["valence"] = round(_num(affect.get("valence")) * half_v, 4)
    return out


def tick(user: Dict[str, Any], now: float, *, rng: Any = None, limit: int = 1) -> Dict[str, Any]:
    """按时间推进状态并挑选微行为；返回本轮触发的事件列表。"""
    st = read(user, now)
    current = str(st.get("state") or IDLE)
    fired: List[Dict[str, Any]] = []
    last_tick = _num(st.get("last_behavior_tick"), 0.0)
    if last_tick and now > last_tick:
        st["affect"] = decay_affect(st.get("affect") or {}, now - last_tick)
    st["last_behavior_tick"] = now
    sent_at = _num(st.get("sent_at"), 0.0)
    elapsed = max(0.0, now - sent_at) if sent_at else 0.0

    if current == SENT:
        st["state"] = WAITING
        st["waiting_since"] = now
        st["since"] = now
        current = WAITING
    if current == WAITING and elapsed >= IGNORE_AFTER:
        st["state"] = IGNORED
        st["ignored_at"] = now
        st["since"] = now
        current = IGNORED
    elif current == IGNORED and elapsed >= ACCEPT_AFTER:
        st["state"] = AFTERMATH
        st["since"] = now
        current = AFTERMATH
    elif current == AFTERMATH and now - _num(st.get("since"), now) >= AFTERMATH_SECONDS:
        st["state"] = COOLING
        st["since"] = now
        current = COOLING
    elif current == COOLING and now - _num(st.get("since"), now) >= COOL_SECONDS:
        st["state"] = IDLE
        st["since"] = now
        current = IDLE

    if current in (WAITING, IGNORED) and sent_at:
        last_behavior_at = _num(st.get("last_behavior_at"), 0.0)
        if not last_behavior_at or now - last_behavior_at >= BEHAVIOR_MIN_GAP_SECONDS:
            phase = "post" if current == WAITING else "ignored"
            recent = [str(r.get("id")) for r in (st.get("behaviors") or [])[-8:] if isinstance(r, dict)]
            # 每个 tick 最多挑一条，避免一次刷出一堆。
            picked = behaviors.pick(
                phase, elapsed, affect=st.get("affect"), recent=recent,
                limit=max(1, int(limit)), rng=rng,
            )
            for row in picked:
                fired.append(record_behavior(st, row, now))
    write(user, st)
    return {"state": current, "fired": fired, "elapsed": elapsed}


def record_behavior(st: Dict[str, Any], behavior: Dict[str, Any], now: float) -> Dict[str, Any]:
    st["affect"] = behaviors.apply_affect(st.get("affect") or {}, behavior)
    entry = {
        "id": str(behavior.get("id") or ""),
        "label": str(behavior.get("label") or ""),
        "phase": str(behavior.get("phase") or ""),
        "at": float(now),
        "action": str(behavior.get("action") or ""),
    }
    rows = list(st.get("behaviors") or [])
    rows.append(entry)
    st["behaviors"] = rows[-MAX_BEHAVIORS:]
    st["last_behavior_at"] = float(now)
    action = entry["action"]
    # v5.0.0 Stage 4：pending_followup/pending_rewrite/suppress_until 已无任何读取者，
    # 不再写入；旧状态里遗留的同名字段按未知字段忽略，保持向前兼容。
    return entry


def record_trace(user: Dict[str, Any], trace: Dict[str, Any], now: float) -> None:
    st = read(user, now)
    rows = list(st.get("trace") or [])
    rows.append(trace)
    st["trace"] = rows[-MAX_TRACE:]
    write(user, st)


def on_reply(user: Dict[str, Any], now: float, text: str = "") -> Dict[str, Any]:
    """收到真实回复：等待/未回 → replied → 记录松一口气。"""
    st = read(user, now)
    current = str(st.get("state") or IDLE)
    if current in (SENT, WAITING, IGNORED, AFTERMATH, COOLING, REPLIED):
        st["state"] = REPLIED
        st["since"] = float(now)
        st["replied_at"] = float(now)
        st["reply_count"] = int(st.get("reply_count") or 0) + 1
        if current in (WAITING, IGNORED):
            entry = behaviors.BY_ID.get("ignored.relief_on_reply")
            if entry:
                record_behavior(st, {**entry, "phase": "ignored"}, now)
    write(user, st)
    return st



