"""跨插件指令识别：区分「用户真在聊天」和「用户发了一条指令」。

主动社交把用户消息写进对话账本，供「最近真实对话」使用。别的插件注册的
指令（例如关系插件的「设置关系 恋人」）如果不拦，就会混进对话上下文，
模型会把指令当对方刚说的话来接。框架自己判断一条消息是不是指令时，看的是
`event.is_at_or_wake_command` + 已注册 CommandFilter 的指令名，这里沿用同一
口径：从 `star_handlers_registry` 收集所有已注册指令名，取不到时退回本插件
自己的指令名，保证旧宿主/测试替身也能工作。
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Tuple

# 本插件自己的指令名（兜底；正常情况下注册表会给出完整名单）。
_FALLBACK_COMMANDS = (
    "自主社交状态", "为什么", "asc", "社交自检", "触发社交", "主动消息预览",
    "主动消息记录", "群社交状态", "触发群发言", "群闸自检", "记忆联动自检",
    "配置自检", "暂停主动",
    # 关系插件的指令：注册表不可用（离线测试/探针）时也要能识别，
    # 否则「设置关系 恋人」会被当成最后一条真实消息，掩盖对方已说「好 宝宝睡」。
    "设置关系", "清除关系", "关系备注", "我的关系", "关系列表", "关系帮助", "关系",
)

# (monotonic 时间, 指令名, 注册表 handler 数)
_cache: Tuple[float, Tuple[str, ...], int] = (0.0, (), 0)
_CACHE_TTL = 30.0


def _registry_snapshot() -> Tuple[Tuple[str, ...], int]:
    """读取 AstrBot 已注册的全部指令名；导入/环境不可用时返回空。"""
    try:
        from astrbot.core.star.star_handler import star_handlers_registry
        from astrbot.core.star.filter.command import CommandFilter
    except Exception:
        return (), 0
    try:
        from astrbot.core.star.filter.command_group import CommandGroupFilter
        filter_types: Tuple[type, ...] = (CommandFilter, CommandGroupFilter)
    except Exception:
        filter_types = (CommandFilter,)
    try:
        handlers = list(star_handlers_registry)
    except Exception:
        return (), 0
    names = []
    for handler in handlers:
        for event_filter in getattr(handler, "event_filters", ()) or ():
            if not isinstance(event_filter, filter_types):
                continue
            try:
                candidates = event_filter.get_complete_command_names()
            except Exception:
                candidates = ()
            for name in candidates or ():
                text = str(name or "").strip()
                if text and text not in names:
                    names.append(text)
    return tuple(names), len(handlers)


def registered_command_names(extra: Iterable[str] = ()) -> Tuple[str, ...]:
    """当前宿主已注册的指令名（含本插件兜底名单）。"""
    global _cache
    now = time.monotonic()
    cached_at, cached_names, _count = _cache
    if now - cached_at >= _CACHE_TTL:
        names, handler_count = _registry_snapshot()
        _cache = (now, names, handler_count)
        cached_names = names
    merged = list(cached_names) if cached_names else list(_FALLBACK_COMMANDS)
    for name in extra or ():
        text = str(name or "").strip()
        if text and text not in merged:
            merged.append(text)
    return tuple(merged)


def is_command_text(text: Any, *, extra: Iterable[str] = ()) -> bool:
    """一段已落账的文本是不是指令（用于过滤历史残留和会话库旧记录）。"""
    body = str(text or "").strip()
    if not body:
        return False
    if body.startswith("/"):
        body = body.lstrip("/").strip()
    if not body:
        return False
    for name in registered_command_names(extra):
        if body == name or body.startswith(f"{name} "):
            return True
    return False


def looks_like_command(
    event: Any,
    raw: str,
    msg: str,
    *,
    extra: Iterable[str] = (),
) -> bool:
    """这条消息是不是一次真的要执行的指令（含被框架剪掉 `/` 的情况）。

    与框架 CommandFilter 同口径：消息链或文本里带 `/`，或者这是一条唤醒消息
    且正文等于/空格接续某个已注册指令名。
    """
    try:
        chain = getattr(getattr(event, "message_obj", None), "message", None)
        if chain:
            head = "".join(str(getattr(comp, "text", "")) for comp in chain).lstrip()
            if head.startswith("/"):
                return True
    except Exception:
        pass
    if str(raw or "").lstrip().startswith("/") or str(msg or "").lstrip().startswith("/"):
        return True
    try:
        wake = bool(getattr(event, "is_at_or_wake_command", False))
    except Exception:
        wake = True
    if wake:
        return is_command_text(msg, extra=extra)
    return False


__all__ = [
    "is_command_text",
    "looks_like_command",
    "registered_command_names",
]
