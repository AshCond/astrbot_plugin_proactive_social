"""群聊读空气 + 插话：AngelHeart 事件唤醒机制。

对照 astrbot_plugin_angel_heart 的群插话机制：
- 消息进入群事件时先由插件观察上下文，轻量判断「接不接」；
- 不接：什么都不做，让正常流程继续（不抢话）；
- 接：只设置 event.is_at_or_wake_command / is_wake，把发话权交给 AstrBot 正常回复链路，
  角色的话由主模型带着人格与 Humanoid 注入生成，不再由插件写台词发送。
- 被 @ / 被点名：走正常唤醒，这里不重复参与。
"""

from __future__ import annotations

from astrbot.api import logger


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def maybe_interject(engine, event) -> bool:
    """群消息进入后，判断要不要把这次回复交给正常链路。"""
    from . import simulated_message as sim

    cfg = getattr(engine, "cfg", None)
    if cfg is None or not getattr(cfg, "group_air_enabled", True):
        return False
    if sim.event_extra(event, sim.SIM_EXTRA):
        return False
    try:
        if not engine._detect_is_group(event):
            return False
    except Exception:
        return False
    # 被 @ / wake prefix 叫到的消息：正常链路本来就会正经回，不掺和。
    try:
        # is_wake 在 AstrBot 里只要有任何插件 handler 命中就会被置 True（包括只观察的
        # ASO 自己），不能拿来判断有没有被 @/唤醒前缀；真正决定走普通回复的是
        # is_at_or_wake_command。
        if bool(getattr(event, "is_at_or_wake_command", False)):
            return False
    except Exception:
        pass
    try:
        if not getattr(cfg, "allow_group_chat", True):
            return False
        if not engine._group_allowed():
            return False
    except Exception:
        pass
    bid = engine._get_bot_id(event)
    gid = engine._get_group_id(event)
    if not bid or not gid:
        return False
    uid = engine._get_sender_id(event)
    if not uid or str(uid) == str(bid):
        return False
    try:
        if uid in engine.state.known_bot_ids():
            return False
    except Exception:
        pass
    try:
        raw = str(getattr(event, "message_str", "") or "").strip()
    except Exception:
        raw = ""
    if not raw or raw.startswith("/"):
        return False
    now = engine._time()
    try:
        if engine.state.is_group_blocked(bid, gid, now):
            return False
    except Exception:
        pass
    today = engine._moment_of(bid, now).strftime("%Y-%m-%d")
    try:
        if engine._group_daily_exhausted(bid, today):
            return False
    except Exception:
        pass
    try:
        group = engine.state.group(bid, gid)
    except Exception:
        return False
    if not isinstance(group, dict):
        return False
    # 群绑定优先于读空气：group_targets 配了但没绑给本角色的群，不参与插话，
    # 也不先花一次模型判定；空表仍保持旧行为（谁都能主动）。
    try:
        binding_block = await engine._group_binding_block(bid, gid)
    except Exception:
        binding_block = ""
    if binding_block:
        try:
            engine._m["group_air_skip_total"] = int(engine._m.get("group_air_skip_total", 0)) + 1
            engine._note_decision(str(uid), "群读空气：不接（" + str(binding_block)[:40] + "）")
        except Exception:
            pass
        return False
    try:
        sender_name = str(event.get_sender_name() or uid)
    except Exception:
        sender_name = str(uid)
    from . import group_observation as obs_mod
    obs = obs_mod.observe(
        group.get("group_air_obs"),
        sender_id=uid,
        sender_name=sender_name,
        text=raw,
        now=now,
        bot_id=bid,
    )
    group["group_air_obs"] = obs
    try:
        engine.state.mark_dirty()
    except Exception:
        pass
    # 错峰：同一个角色刚主动说过话，先缓一缓；默认按 60 秒最小间隔。
    gap = _num(getattr(cfg, "group_air_gap_seconds", 60), 60.0)
    last_spoke = max(
        _num(group.get("last_bot_spoke")),
        _num(group.get("last_flow_reply_at")),
    )
    try:
        bot_row = engine.state.bot(bid)
        last_spoke = max(last_spoke, _num(bot_row.get("last_group_proactive_ts")))
    except Exception:
        pass
    if gap > 0 and last_spoke > 0 and now - last_spoke < gap:
        return False
    allowed, why_not = obs_mod.should_consider(obs, group, now, cfg)
    if not allowed:
        group["group_air_obs"] = obs_mod.note_skip(obs, why_not, now)
        try:
            engine.state.mark_dirty()
        except Exception:
            pass
        try:
            engine._m["group_air_skip_total"] = int(engine._m.get("group_air_skip_total", 0)) + 1
            engine._note_decision(str(uid), "群读空气：不接（" + str(why_not)[:40] + "）")
        except Exception:
            pass
        return False
    # 上下文：现有群样本 + 本群参考库
    try:
        group_ctx = engine._build_group_ctx(bid, gid, group)
    except Exception as exc:
        logger.debug(f"[proactive_social] 群插话上下文构建失败: {exc}")
        return False
    try:
        group_ctx = dict(group_ctx or {})
        group_ctx["current"] = {
            "sender": str(event.get_sender_name() or uid),
            "text": raw[:300],
        }
        group_ctx["now"] = now
        group_ctx["air_obs"] = obs_mod.prompt_context(obs)
        from . import group_cadence
        group_ctx["cadence"] = group_cadence.cadence_hint(group_ctx.get("own_recent") or [])
    except Exception:
        pass
    try:
        _name, persona_prompt = await engine._persona(event.unified_msg_origin, bid)
    except Exception:
        persona_prompt = ""
    decision_fn = getattr(getattr(engine, "generator", None), "group_interject_decision", None)
    if not callable(decision_fn):
        return False
    try:
        decision = await decision_fn(
            umo=str(getattr(event, "unified_msg_origin", "") or ""),
            group_ctx=group_ctx,
            persona_prompt=persona_prompt,
            at=now,
            clock_offset=engine._clock_offset_for(bid),
        )
    except Exception as exc:
        logger.debug(f"[proactive_social] 群插话判定失败: {exc}")
        return False
    if not isinstance(decision, dict) or not decision.get("reply"):
        group["group_air_obs"] = obs_mod.note_skip(obs, str((decision or {}).get("why") or "安静听着"), now)
        try:
            engine.state.mark_dirty()
        except Exception:
            pass
        try:
            engine._m["group_air_skip_total"] = int(engine._m.get("group_air_skip_total", 0)) + 1
            engine._note_decision(str(uid), "群读空气：不接（" + str((decision or {}).get("why") or "安静听着")[:40] + "）")
        except Exception:
            pass
        return False
    try:
        event.set_extra(sim.GROUP_AIR_EXTRA, dict(decision))
    except Exception:
        pass
    try:
        event.is_wake = True
        event.is_at_or_wake_command = True
    except Exception:
        pass
    try:
        group["group_air_obs"] = obs_mod.note_reply(obs, group, now)
        engine.state.mark_dirty()
    except Exception:
        pass
    try:
        engine._m["group_air_reply_total"] = int(engine._m.get("group_air_reply_total", 0)) + 1
        engine._note_decision(str(uid), "群读空气：接一句（" + str(decision.get("why") or "自然接话")[:40] + "）")
        engine.log(
            f"群 {gid} 读空气接话：{str(decision.get('why') or '自然接话')[:60]}"
        )
    except Exception:
        pass
    return True


__all__ = ["maybe_interject"]
