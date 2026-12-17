"""未完话头（open items）：主动消息出去之后的 48 小时复核。

对照 private_companion 的 agenda.open_items_context：
- 追问/主动消息出去后，未结束的事挂在角色名下，最多 3 条；
- 48 小时内对方首次回复要交给模型判断 complete / edit / keep（不机械把「嗯嗯/知道了」当结束）；
- 同一件事 3 天冷却，一次最多带 1 条进上下文。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import uuid

FOLLOWUP_REVIEW_WINDOW = 48 * 3600.0
OPEN_ITEM_MAX = 3
OPEN_ITEM_SURFACE_COOLDOWN = 3 * 86400.0


def _num(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if out == out else 0.0


def items(u: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(u, dict):
        return []
    raw = u.get("open_items")
    if not isinstance(raw, list):
        raw = []
        u["open_items"] = raw
    return [row for row in raw if isinstance(row, dict)]


def add(
    u: Dict[str, Any],
    text: str,
    *,
    source: str = "",
    now: float = 0.0,
    thought_id: str = "",
    kind: str = "followup",
    expires_in: float = FOLLOWUP_REVIEW_WINDOW,
) -> Optional[Dict[str, Any]]:
    body = " ".join(str(text or "").split())[:160]
    if not body:
        return None
    rows = items(u)
    for row in rows:
        if str(row.get("text", "")) == body and str(row.get("status", "pending")) != "done":
            return row
    item = {
        "id": uuid.uuid4().hex[:12],
        "text": body,
        "source": str(source or ""),
        "thought_id": str(thought_id or ""),
        "kind": str(kind or "followup"),
        "created_at": float(now or 0.0),
        "expires_at": float(now or 0.0) + max(3600.0, float(expires_in or FOLLOWUP_REVIEW_WINDOW)),
        "status": "pending",
        "awaiting_review": False,
        "replied_at": 0.0,
        "last_surfaced_at": 0.0,
        "review_count": 0,
    }
    rows.append(item)
    rows.sort(key=lambda r: _num(r.get("created_at")))
    del rows[:-OPEN_ITEM_MAX]
    u["open_items"] = rows
    return item


def note_incoming(u: Dict[str, Any], text: str, now: float) -> bool:
    """对方来消息了：48 小时内未结束的追问挂起等待模型复核（不自动划掉）。"""
    body = " ".join(str(text or "").split())[:160]
    changed = False
    for row in items(u):
        if str(row.get("status", "pending")) == "done":
            continue
        created = _num(row.get("created_at"))
        expires = _num(row.get("expires_at")) or created + FOLLOWUP_REVIEW_WINDOW
        if now and created and now - created > FOLLOWUP_REVIEW_WINDOW:
            row["status"] = "expired"
            changed = True
            continue
        if now and now > expires:
            row["status"] = "expired"
            changed = True
            continue
        if not row.get("awaiting_review") and not _num(row.get("replied_at")):
            row["awaiting_review"] = True
            row["replied_at"] = float(now or 0.0)
            row["replied_text"] = body
            changed = True
    return changed


def select_for_prompt(u: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    """一次最多带 1 条进上下文；同一件事 3 天冷却。"""
    best = None
    for row in items(u):
        if str(row.get("status", "pending")) != "pending":
            continue
        expires = _num(row.get("expires_at"))
        if expires and now > expires:
            continue
        last = _num(row.get("last_surfaced_at"))
        if last and now - last < OPEN_ITEM_SURFACE_COOLDOWN:
            continue
        if best is None or _num(row.get("created_at")) > _num(best.get("created_at")):
            best = row
    return best


def mark_surfaced(u: Dict[str, Any], item_id: str, now: float) -> None:
    for row in items(u):
        if str(row.get("id", "")) == str(item_id or ""):
            row["last_surfaced_at"] = float(now or 0.0)
            return


def apply_review(
    u: Dict[str, Any],
    item_id: str,
    action: str,
    *,
    new_text: str = "",
    now: float = 0.0,
) -> bool:
    act = str(action or "").strip().lower()
    if act not in ("complete", "edit", "keep"):
        return False
    for row in items(u):
        if str(row.get("id", "")) != str(item_id or ""):
            continue
        row["review_count"] = int(row.get("review_count", 0) or 0) + 1
        row["awaiting_review"] = False
        if act == "complete":
            row["status"] = "done"
            row["reviewed_at"] = float(now or 0.0)
        elif act == "edit":
            text = " ".join(str(new_text or "").split())[:160]
            if text:
                row["text"] = text
            row["status"] = "pending"
            row["edited_at"] = float(now or 0.0)
        else:
            row["status"] = "pending"
            row["kept_at"] = float(now or 0.0)
        return True
    return False


async def review_pending(engine: Any, umo: str, u: Dict[str, Any], now: float) -> int:
    """把等待复核的条目交给模型判断；模型不可用时保持原样。"""
    pending = [
        row
        for row in items(u)
        if row.get("awaiting_review")
        and str(row.get("status", "pending")) == "pending"
    ]
    done = 0
    generator = getattr(engine, "generator", None)
    reviewer = getattr(generator, "review_open_item", None)
    if not callable(reviewer):
        return 0
    for row in pending[:1]:
        try:
            verdict = await reviewer(
                umo,
                str(row.get("text", "") or ""),
                str(row.get("replied_text", "") or ""),
            )
        except Exception:
            verdict = None
        if not isinstance(verdict, dict):
            continue
        action = str(verdict.get("action", "") or "").strip().lower()
        if action not in ("complete", "edit", "keep"):
            continue
        if apply_review(
            u,
            str(row.get("id", "")),
            action,
            new_text=str(verdict.get("text", "") or ""),
            now=now,
        ):
            done += 1
    return done


__all__ = [
    "FOLLOWUP_REVIEW_WINDOW",
    "OPEN_ITEM_MAX",
    "OPEN_ITEM_SURFACE_COOLDOWN",
    "items",
    "add",
    "note_incoming",
    "select_for_prompt",
    "mark_surfaced",
    "apply_review",
    "review_pending",
]
