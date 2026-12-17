"""ASO 只读决策诊断。

只读取已有状态、最近裁决记录和模拟触发 pending，不推进状态机、不保存、不调用模型。
返回一行摘要，不输出用户原文。
"""

from __future__ import annotations

from typing import Any, Dict

from . import intent_record


def _peek_user(engine: Any, bid: str, uid: str) -> Dict[str, Any]:
    """只读查找已有用户记录；找不到就返回空字典，不创建。"""
    try:
        state = getattr(engine, "state", None)
        finder = getattr(state, "find_user", None)
        if callable(finder):
            row = finder(bid, uid)
            if isinstance(row, dict):
                return row
    except Exception:
        pass
    return {}


def debug_last_decision(engine: Any, bid: str, uid: str) -> str:
    """返回最近一次主动消息决策的单行摘要。"""
    try:
        user = _peek_user(engine, bid, uid)
        pending = user.get("pending_simulated")
        pending = pending if isinstance(pending, dict) else {}
        mind = user.get("mind_state")
        mind = mind if isinstance(mind, dict) else {}
        rows = intent_record.rows(
            getattr(engine, "state", None), limit=1, bid=bid, uid=uid
        )
        last = rows[0] if rows else None
    except Exception:
        return "轨道=未知 | 暂无记录"

    if not pending and not mind and not last:
        return "轨道=未知 | 暂无记录"

    route = "simulated" if pending else "legacy"
    turn = str(pending.get("turn_id") or "") or "-"
    action = str((last or {}).get("action") or "")
    code = str((last or {}).get("code") or "")
    if action == "sent":
        guard = "通过"
    elif action in ("blocked", "vetoed", "empty"):
        guard = "拦截(" + (code or action) + ")"
    else:
        guard = "未知"
    injection = "[simulated]" if route == "simulated" else "[legacy]"
    state = str(
        mind.get("state")
        or pending.get("state")
        or ""
    ) or "-"
    stage = (action + (":" + code if code else "")) if action else (state if state != "-" else "-")
    return (
        f"轨道={route} | turn_id={turn} | 护栏={guard} | "
        f"注入块={injection} | 状态机={state} | 最后阶段={stage}"
    )


__all__ = ["debug_last_decision"]
