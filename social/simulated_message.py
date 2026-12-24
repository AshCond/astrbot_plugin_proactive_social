"""主动消息的模拟用户消息投递通道。

机制留在 ASO：何时触发、给模型什么处境由插件决定。
角色台词不再由插件生成/直发，而是把一段「模拟用户消息」注入 AstrBot 主对话链路，
主模型带着角色人格与 Humanoid Core 注入，走正常回复链路说出第一句话。

实现对照 AngelHeart（SatenShiroya/astrbot_plugin_angel_heart）的事件注入做法：
  adapter.create_event(abm) -> 打标记 -> adapter.commit_event(event)
不调用插件自己的 send_message 绕过正常回复链路。
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional, Tuple

from astrbot.api import logger

SIM_EXTRA = "_aso_simulated"
SIM_META = "_aso_sim_meta"
GROUP_AIR_EXTRA = "_aso_group_air"
# 主模型在模拟主动链路里判断「此刻不打扰」时只回这个标记；
# 发送前钩子看到它就清空结果，不把任何内容发给用户。
SIM_SILENT_MARKER = "[[ASO_SILENT]]"


def is_silent_text(text: Any) -> bool:
    """判断模型回复是不是「这次不打扰」标记（容忍首尾空白和常见标点）。"""
    body = str(text or "").strip()
    if not body:
        return False
    if body == SIM_SILENT_MARKER:
        return True
    # 有的模型会把标记包在引号/反引号或句号里；只接受标记本身，避免误伤正常台词。
    compact = body.strip(" \t\r\n\x60\"'“”‘’。.!！?？")
    return compact == SIM_SILENT_MARKER


def _classes():
    """返回 (AstrBotMessage, MessageMember, MessageType, Plain)。"""
    try:
        from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType
    except Exception:
        from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
        from astrbot.core.platform.message_type import MessageType
    try:
        from astrbot.api.message_components import Plain
    except Exception:
        from astrbot.core.message.components import Plain
    return AstrBotMessage, MessageMember, MessageType, Plain


def can_deliver(context: Any, umo: str = "") -> bool:
    """当前宿主是否具备把模拟消息注入指定会话正常回复链路的能力。

    必须按当前 umo 找到对应 adapter，并确认 create_event()/commit_event() 可调用；
    只检查 AstrBot 类可导入会在不支持注入的平台上误判为可投递。
    """
    if context is None:
        return False
    try:
        _classes()
    except Exception:
        return False
    target = str(umo or "")
    parts = target.split(":")
    if len(parts) < 2 or not parts[0]:
        return False
    adapter = _platform_inst(context, parts[0])
    if adapter is None:
        return False
    make = getattr(adapter, "create_event", None)
    commit = getattr(adapter, "commit_event", None)
    return callable(make) and callable(commit)


def outbound_confirmed(event: Any) -> bool:
    """出站钩子是否发生在可确认的成功发送之后。

    证据（AstrBot 源码）：aiocqhttp_message_event.send() 先真正 send_message，
    成功后才调用基类 AstrMessageEvent.send()，由基类把 `_has_send_oper` 置 True；
    respond/stage.py 的发送异常只记日志不抛出，随后仍会触发 after_message_sent。
    因此不能只看钩子是否触发；这里要求 `_has_send_oper` 为 True。属性缺失
    （旧宿主/未知 adapter）一律按「结果未确认」处理，不伪造 SENT。
    """
    return bool(getattr(event, "_has_send_oper", False))


def event_extra(event: Any, name: str, default: Any = None) -> Any:
    """兼容读取 AstrMessageEvent 的 extra。"""
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            return getter(name, default)
        except TypeError:
            try:
                value = getter(name)
            except Exception:
                return default
            return default if value is None else value
        except Exception:
            pass
    extras = getattr(event, "_extras", None)
    if isinstance(extras, dict):
        return extras.get(name, default)
    return default


def _platform_inst(context: Any, platform_id: str) -> Any:
    """按 umo 第一段（平台 id）找到平台适配器。"""
    try:
        getter = getattr(context, "get_platform_inst", None)
        if callable(getter):
            inst = getter(platform_id)
            if inst is not None:
                return inst
    except Exception:
        pass
    pm = getattr(context, "platform_manager", None)
    insts = None
    if pm is not None:
        getter = getattr(pm, "get_insts", None)
        if callable(getter):
            try:
                insts = getter()
            except Exception:
                insts = None
        if insts is None:
            try:
                insts = getattr(pm, "platform_insts", None)
            except Exception:
                insts = None
    for inst in insts or []:
        try:
            meta = inst.meta()
            if (
                str(getattr(meta, "id", "") or "") == platform_id
                or str(getattr(meta, "name", "") or "") == platform_id
            ):
                return inst
        except Exception:
            continue
    return None


async def deliver(
    context: Any,
    *,
    umo: str,
    text: str,
    bot_id: str,
    uid: str,
    sender_name: str = "",
    group_id: str = "",
    is_group: bool = False,
    meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """把一段模拟用户消息注入指定会话的正常回复链路。

    这条事件会进入正常 pipeline：其他插件（Humanoid Core、记忆插件）照常注入，
    主模型正常说话。事件带 _aso_simulated 标记，ASO 的入站观察会跳过它，
    出站钩子会把它当成一次主动消息来记账。
    """
    if context is None:
        return False, "没有 AstrBot 上下文"
    target = str(umo or "")
    parts = target.split(":")
    if len(parts) < 2:
        return False, "会话来源不合法"
    platform_id = parts[0]
    adapter = _platform_inst(context, platform_id)
    if adapter is None:
        return False, f"找不到平台适配器（{platform_id}）"
    make = getattr(adapter, "create_event", None)
    commit = getattr(adapter, "commit_event", None)
    if not callable(make) or not callable(commit):
        return False, "这个平台适配器不支持注入事件"
    try:
        AstrBotMessage, MessageMember, MessageType, Plain = _classes()
    except Exception as exc:
        return False, f"当前 AstrBot 没有事件构造 API：{exc}"
    try:
        abm = AstrBotMessage()
        abm.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
        abm.self_id = str(bot_id or "")
        abm.session_id = str(group_id if is_group else (parts[-1] or uid) or "")
        abm.message_id = uuid.uuid4().hex
        abm.sender = MessageMember(
            user_id=str(uid or ""), nickname=str(sender_name or uid or "")
        )
        abm.message = [Plain(str(text or ""))]
        abm.message_str = str(text or "")
        abm.raw_message = None
        abm.group_id = str(group_id or "")
        abm.timestamp = int(time.time())
        event = make(abm)
        try:
            event.is_wake = True
        except Exception as exc:
            logger.debug(f"[proactive_social][simulated:set_wake] {type(exc).__name__}: {exc}")
        try:
            event.is_at_or_wake_command = True
        except Exception as exc:
            logger.debug(f"[proactive_social][simulated:set_at_wake] {type(exc).__name__}: {exc}")
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            try:
                setter(SIM_EXTRA, True)
            except Exception as exc:
                logger.debug(f"[proactive_social][simulated:set_extra] {type(exc).__name__}: {exc}")
            if meta:
                try:
                    setter(SIM_META, dict(meta))
                except Exception as exc:
                    logger.debug(f"[proactive_social][simulated:set_meta] {type(exc).__name__}: {exc}")
        else:
            extras = getattr(event, "_extras", None)
            if isinstance(extras, dict):
                extras[SIM_EXTRA] = True
                if meta:
                    extras[SIM_META] = dict(meta)
    except Exception as exc:
        return False, f"注入模拟用户消息失败：{exc}"
    try:
        commit(event)
    except Exception as exc:
        return False, f"注入结果未知（commit_event 抛错，可能已排队）：{exc}"
    return True, ""


__all__ = [
    "SIM_EXTRA",
    "SIM_META",
    "GROUP_AIR_EXTRA",
    "SIM_SILENT_MARKER",
    "is_silent_text",
    "can_deliver",
    "deliver",
    "event_extra",
    "outbound_confirmed",
]
