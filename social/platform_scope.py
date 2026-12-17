"""Live platform/account checks for candidate generation.

`state.json` keeps every account bucket ever written: a platform that was
disabled or removed, a bot account that was replaced, and legacy flat users
whose umo names a dead platform all stay on disk.  Candidate generation must
only use scopes the host can actually send from.

The host's live platform registry is the first source of truth.  OneBot
reverse-WS adapters (aiocqhttp) also expose their connected clients, so the
currently connected `X-Self-ID` values settle which account is real on that
platform.  When an adapter does not expose its connections, the last self_id
this plugin observed on the platform is used.  With no evidence either way
the check stays permissive, which keeps minimal test stubs working.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Set, Tuple


def host_has_platform_info(context: Any) -> bool:
    """Whether the host exposes any way to tell which platforms are loaded."""
    if _instances(context) is not None:
        return True
    return callable(getattr(context, "get_platform_inst", None))


def _instances(context: Any) -> Optional[list]:
    """Loaded platform instances, or None when the host has no registry."""
    pm = getattr(context, "platform_manager", None)
    if pm is None:
        return None
    insts = getattr(pm, "platform_insts", None)
    if insts is None:
        getter = getattr(pm, "get_insts", None)
        if callable(getter):
            try:
                insts = getter()
            except Exception:
                insts = None
    if insts is None:
        return None
    try:
        return list(insts)
    except TypeError:
        return None


def _instance_id(inst: Any) -> str:
    try:
        meta = inst.meta()
        pid = str(getattr(meta, "id", "") or "").strip()
        if pid:
            return pid
    except Exception:
        pass
    cfg = getattr(inst, "config", None)
    if isinstance(cfg, dict):
        return str(cfg.get("id") or "").strip()
    return ""


def _find_instance(context: Any, platform_id: str) -> Tuple[bool, Any]:
    """Return (known, instance).  known=False means the host gave no answer."""
    insts = _instances(context)
    if insts is not None:
        for inst in insts:
            if _instance_id(inst) == platform_id:
                return True, inst
        return True, None
    getter = getattr(context, "get_platform_inst", None)
    if callable(getter):
        try:
            return True, getter(platform_id)
        except Exception:
            return False, None
    return False, None


def _status_value(inst: Any) -> str:
    try:
        status = getattr(inst, "status", None)
        if status is None:
            return ""
        value = getattr(status, "value", status)
        return str(value or "").strip().lower()
    except Exception:
        return ""


def _connected_self_ids(inst: Any) -> Optional[Set[str]]:
    """Concrete OneBot self ids for an adapter that can report connections.

    Returns an empty set when the adapter reports no connected client, and
    None when the adapter does not expose connection details (or only accepts
    wildcard self ids), in which case the caller falls back to observations.
    """
    bot = getattr(inst, "bot", None)
    clients = getattr(bot, "_wsr_api_clients", None)
    if not isinstance(clients, dict):
        return None
    ids: Set[str] = set()
    wildcard = False
    for key in clients:
        value = str(key or "").strip()
        if value == "*":
            wildcard = True
        elif value:
            ids.add(value)
    if ids:
        return ids
    if wildcard:
        return None
    return set()


def scope_is_live(
    context: Any,
    platform_id: str,
    bid: str,
    *,
    observed: Optional[Dict[str, str]] = None,
    skip_platforms: Iterable[str] = ("webchat",),
) -> bool:
    """Whether (platform instance, bot account) may generate/send candidates."""
    pid = str(platform_id or "").strip()
    bid = str(bid or "").strip()
    if not pid or not bid:
        return False
    skip = {str(item).strip().lower() for item in skip_platforms if str(item).strip()}
    if pid.lower() in skip:
        return False
    known, inst = _find_instance(context, pid)
    if known and inst is None:
        return False
    if inst is not None:
        if _status_value(inst) in ("pending", "stopped", "error"):
            return False
        connected = _connected_self_ids(inst)
        if connected is not None:
            return bool(connected) and bid in connected
    observed_bid = ""
    if isinstance(observed, dict):
        observed_bid = str(observed.get(pid) or "").strip()
    if observed_bid:
        return bid == observed_bid
    return True
