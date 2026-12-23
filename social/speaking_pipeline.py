"""发言主链路：模拟投递、生成前闸门、模型生成、验收与重写。

从 social/engine.py 提取，SocialEngine 上的同名方法保留为转发入口；
本模块只改变代码组织，不改变业务行为。
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

from . import mind_integration, open_items, simulated_message, thoughts
from .sanitize import sanitize_prompt_target
from .engine import (
    ACTIVE_CHAT_GUARD_SECONDS,
    AFFECTION_FAMILIAR_WEIGHT,
    AFFECTION_INTEREST_WEIGHT,
    COLD_SILENCE_SENT,
    DEFAULT_CLOSING_WINDOW,
    FINAL_CHECK_GAP_SECONDS,
    HOT_CHAT_THRESHOLD,
    SEND_BLOCK_HOURS,
    SIM_PENDING_TIMEOUT_SECONDS,
    SocialEngine,
    UNFINISHED_WAIT_SECONDS,
    _PERMANENT_DEAD_SECONDS,
    _VETO_OVERRIDE_CATEGORIES,
    _brief_text,
    _closing_dialogue,
    _gate_blocked,
    _gate_note,
    _is_local_skip,
    _num,
    _opt_module,
    _platform_skipped,
    _private_gate,
    _species_safe,
    _split_oversize_segments,
    anchor_mod,
    anchors,
    closing_decision,
    closing_instruction,
    desire,
    drop_anchor,
    generate_reason,
    history_ingest,
    live_cue,
    mark_followup_sent,
    note_bot_peer_sent,
    pacing,
    private_turn,
    promise_entries,
    throttle,
    verify_hard_safety,
)


def _log_suppressed(stage: str, exc: Exception, *, bid: str = "", uid: str = "") -> None:
    """闸门/诊断失败被兜底放行时留下具名 debug 线索，不改变判定结果。"""
    logger.debug(
        f"[proactive_social][speak:{stage}] {type(exc).__name__}: {exc}"
        f" bid={bid} uid={uid}"
    )


async def _speak_simulated(
    self,
    bid: str,
    uid: str,
    u: Dict[str, Any],
    u_copy: Dict[str, Any],
    umo: str,
    now: float,
    *,
    allow_veto: bool = True,
    preset: Any = None,
    core_context: str = "",
    user_core: Any = None,
    brief: Any = None,
) -> Tuple[bool, str]:
    """v4.4.0：主动消息新发言方式。

    插件只保留触发机制：选一个有真实证据的 Thought，把处境写成一段模拟用户消息，
    注入 AstrBot 正常回复链路；角色真正说什么、怎么说由主模型决定。
    消息真正发出去后由 note_spoken 出站钩子记账。
    """
    now = self._time()
    # 同一用户一次只允许一条未确认的模拟触发：覆盖 pending 会让上一条
    # 出站因 turn_id 不匹配而被跳过，出现“已发出但没记账”。
    try:
        _prev = u.get("pending_simulated")
        if isinstance(_prev, dict):
            _prev_state = str(_prev.get("state") or "")
            _prev_at = float(_prev.get("at") or 0.0)
            if _prev_state not in ("timeout", "abandoned") and 0 <= now - _prev_at < SIM_PENDING_TIMEOUT_SECONDS:
                return _gate_blocked(
                    self, "simulated_pending",
                    "上一条模拟触发还在等待真实出站确认，先不覆盖",
                )
    except Exception as exc:
        _log_suppressed("simulated_pending_check", exc, bid=bid, uid=uid)
    trigger_id = uuid.uuid4().hex
    turn_id = uuid.uuid4().hex
    quiet = SocialEngine._quiet_send_block(self, bid, umo)
    if quiet:
        return _gate_blocked(self, "quiet_hours", quiet)
    code, text = SocialEngine._private_proactive_gate(self, now, bid=bid, uid=uid, u=u)
    if text:
        return _gate_blocked(self, code or "private_gap", text)
    try:
        _seen_at = _num(u.get("last_seen", 0) or 0)
    except Exception:
        _seen_at = 0.0
    if _seen_at > 0 and now - _seen_at < ACTIVE_CHAT_GUARD_SECONDS:
        return _gate_blocked(self, "hot_chat", "刚聊上，不插话")
    try:
        recent = self.state.recent_proactive(bid, uid, now)
    except Exception as exc:
        _log_suppressed("recent_proactive", exc, bid=bid, uid=uid)
        recent = []
    stamps = [
        _num(row.get("ts", 0) or 0)
        for row in recent
        if isinstance(row, dict)
    ]
    last_ts = max(stamps) if stamps else 0.0
    # 同一分钟硬上限：连发 2-3 条是线上最刺眼的毛病，不管哪条路径都要停。
    if last_ts and 0 <= now - last_ts < 60:
        return _gate_blocked(self, "same_minute", "同一个会话同一分钟只发一条，连发也停掉")
    try:
        min_gap = float(getattr(self.cfg, "proactive_min_gap_minutes", 5) or 0) * 60.0
    except (TypeError, ValueError):
        min_gap = 0.0
    if min_gap and last_ts and now - last_ts < min_gap:
        return _gate_blocked(
            self, "proactive_gap",
            f"距上一条主动消息不到 {max(1, int(min_gap // 60))} 分钟，先不重复打扰",
        )
    # 旧闸门「上一条没回就一直不许说」太密，线上挡住 49 个候选；这里只做软缓冲：
    # 刚发出去一小时内先等等，超过一小时有新由头仍然可以开口。
    try:
        last_sent = float(u.get("last_proactive_sent", 0) or 0)
    except (TypeError, ValueError):
        last_sent = 0.0
    if u.get("last_proactive_sent") and not u.get("last_proactive_replied", True):
        if last_sent and 0 <= now - last_sent < 3600:
            return _gate_blocked(self, "awaiting_reply_soft", "上一条主动消息刚发出去还没被接，先缓一小时")
    try:
        rc, rt = SocialEngine._rhythm_gate(self, bid, uid, now=now)
    except Exception as exc:
        _log_suppressed("rhythm_gate", exc, bid=bid, uid=uid)
        rc, rt = "", ""
    if rc:
        return _gate_blocked(self, rc, rt)
    try:
        full, ft = SocialEngine._budget_gate(self, bid, uid, now=now)
    except Exception as exc:
        _log_suppressed("budget_gate", exc, bid=bid, uid=uid)
        full, ft = False, ""
    if full:
        return _gate_blocked(self, "delivery_budget_full", ft)
    # 48 小时复核：对方回复后交给模型判断 complete / edit / keep
    try:
        await open_items.review_pending(self, umo, u, now)
    except Exception as exc:
        logger.debug(f"[proactive_social] 未完话头复核失败: {exc}")
    thought = thoughts.build_thought(
        self, bid=bid, uid=uid, u=u, u_copy=u_copy, brief=brief,
        core_context=core_context, now=now, preset=preset,
    )
    if thought is None:
        return _gate_blocked(self, "no_fresh_thought", "此刻没有新的真实由头（重复话题已安静，不硬找话）")
    open_row = None
    try:
        open_row = open_items.select_for_prompt(u, now)
    except Exception as exc:
        _log_suppressed("open_item_select", exc, bid=bid, uid=uid)
        open_row = None
    message_text = thoughts.compose_simulated_message(
        self, thought=thought, u_copy=u_copy, u=u, now=now, bid=bid, uid=uid,
        core_context=core_context, open_item=open_row,
    )
    if not str(message_text or "").strip():
        return _gate_blocked(self, "empty_simulated_message", "模拟上下文太薄，这一轮不触发")
    # 模拟路线拿不到助手最终台词，但 ASO 自己控制的 Thought/触发内容必须过确定性硬护栏。
    try:
        _sim_violations = self.mind.check_text(bid, uid, u, message_text, now=now)
    except Exception as exc:
        logger.warning(f"[proactive_social] 模拟触发内容确定性检查失败: {type(exc).__name__}: {exc}")
        _sim_violations = []
    if _sim_violations:
        return _gate_blocked(
            self, "simulated_repeat",
            "模拟触发内容与最近说过的话重复：" + "；".join(str(v) for v in _sim_violations),
        )
    try:
        reserved = getattr(self, "_hourly_reserve")(bid, uid)
    except Exception as exc:
        _log_suppressed("hourly_reserve", exc, bid=bid, uid=uid)
        reserved = True
    if not reserved:
        return _gate_blocked(self, "hourly_reserve_exhausted", "这一小时已经发够了，先歇着")
    meta = {
        "trigger_id": trigger_id,
        "turn_id": turn_id,
        "thought_id": thought.thought_id,
        "kind": thought.kind,
        "summary": thought.summary,
        "key": thought.dedupe_key,
        "source": thought.source,
        "opportunity_id": thought.opportunity.opportunity_id,
        "expires_at": thought.opportunity.expires_at,
        "open_item_id": str((open_row or {}).get("id") or ""),
        "evidence": thought.evidence.to_dict(),
    }
    sender_name = ""
    try:
        sender_name = str(u.get("name") or "")
    except Exception as exc:
        _log_suppressed("sender_name", exc, bid=bid, uid=uid)
        sender_name = ""
    # 触发前先落下待确认标记：出站钩子可能先于 deliver() 返回执行，
    # 没有它就无法区分「本次触发的真实出站」与重复/无主回调。
    try:
        u["pending_simulated"] = {
            "trigger_id": trigger_id,
            "turn_id": turn_id,
            "thought_id": thought.thought_id,
            "summary": thought.summary,
            "key": thought.dedupe_key,
            "umo": umo,
            # 出站确认后据此从 AstrBot 会话历史里撤掉这条模拟用户消息，
            # 只保留角色真正说出的回复。
            "message_text": str(message_text or "")[:4000],
            "at": now,
            "injected_at": 0.0,
            "generation_at": 0.0,
            "sent_at": 0.0,
            "expires_at": now + SIM_PENDING_TIMEOUT_SECONDS,
            "state": "injecting",
            "injection": "pending",
            "generation": "unknown",
            "send": "unknown",
        }
        self.state.mark_dirty()
    except Exception as exc:
        logger.warning(f"[proactive_social] 模拟触发待确认标记写入失败: {type(exc).__name__}: {exc}")
    ok, err = await simulated_message.deliver(
        getattr(self, "context", None),
        umo=umo, text=message_text, bot_id=bid, uid=uid,
        sender_name=sender_name, meta=meta,
    )
    if not ok:
        uncertain = "结果未知" in str(err or "")
        try:
            _pending = u.get("pending_simulated")
            if isinstance(_pending, dict):
                if uncertain:
                    _pending["injection"] = "unknown"
                    _pending["state"] = "injection_unknown"
                    self.state.mark_dirty()
                else:
                    u.pop("pending_simulated", None)
                    self._hourly_refund(bid, uid)
                    self.state.mark_dirty()
        except Exception as exc:
            logger.warning(f"[proactive_social] 模拟投递失败回滚异常: {type(exc).__name__}: {exc}")
        return _gate_blocked(
            self,
            "simulated_delivery_uncertain" if uncertain else "simulated_delivery_failed",
            ("模拟用户消息注入结果未知（可能已排队，不重试、不退款）：" if uncertain
             else "模拟用户消息注入失败：") + str(err),
        )
    try:
        _pending = u.get("pending_simulated")
        if isinstance(_pending, dict):
            _pending["injection"] = "ok"
            _pending["state"] = "injected"
            _pending["injected_at"] = now
            _pending["expires_at"] = now + SIM_PENDING_TIMEOUT_SECONDS
    except Exception as exc:
        logger.warning(f"[proactive_social] 模拟触发状态写入失败: {type(exc).__name__}: {exc}")
    # 触发已进队列；真正发出去由出站钩子记账（正文是模型真正说的那句）。
    try:
        if open_row:
            open_items.mark_surfaced(u, str(open_row.get("id") or ""), now)
        self.state.mark_dirty()
    except Exception as exc:
        logger.warning(f"[proactive_social] 模拟触发落盘失败: {type(exc).__name__}: {exc}")
    self._m["sim_triggered_total"] = int(self._m.get("sim_triggered_total", 0)) + 1
    self._m["last_sim_trigger"] = now
    self._note_decision(str(uid), f"已触发正常回复链路（模拟用户消息）：{thought.summary}")
    self.log(f"模拟用户消息已注入 → {uid}：{thought.summary}")
    return True, f"已触发角色回复（模拟用户消息）：{thought.summary}"


async def _speak(
    self,
    bid: str,
    uid: str,
    u: Dict[str, Any],
    urge: float,
    now: float,
    *,
    allow_veto: bool = True,
    preset: Optional[Tuple[str, Dict[str, Any]]] = None,
    require_about_peer: bool = False,
) -> Tuple[bool, str]:
    """把念头变成一条消息。返回 (是否发出, 说明文本)。

    只做一件事：把「正在输入」的收尾包住——开始生成时点亮，不管是从哪条路
    退出（发出、模型否决、验收拦下、发送失败、抛异常）都停掉。
    真正的逻辑在 `_speak_inner`。
    """
    # v2.2.10：私聊总开关。关掉就整条路不生成（不是发出去再拦）。
    if not _private_gate(self):
        return False, "私聊主动已关闭（allow_private_chat=false）"
    umo = str(u.get("umo", "") or "")
    try:
        return await self._speak_inner(
            bid, uid, u, urge, now,
            allow_veto=allow_veto, preset=preset, require_about_peer=require_about_peer,
        )
    finally:
        if umo:
            try:
                await self.input_state.stop(umo)
            except Exception as exc:  # pragma: no cover - 纯装饰
                logger.debug(f"[proactive_social] 停输入状态失败: {exc}")


async def _speak_inner(
    self,
    bid: str,
    uid: str,
    u: Dict[str, Any],
    urge: float,
    now: float,
    *,
    allow_veto: bool = True,
    preset: Optional[Tuple[str, Dict[str, Any]]] = None,
    require_about_peer: bool = False,
) -> Tuple[bool, str]:
    """（实现）把念头变成一条消息。返回 (是否发出, 说明文本)。

    allow_veto=True 时模型可以回答「现在不该说」，这是自动循环的默认；手动触发
    传 False —— 主人明确要看效果，就别再替他否决了。

    preset 用于「跟进断掉的话」：那条的动机不是从念头里长出来的，不能交给
    generate_reason 重新找一个开口的理由。
    """
    # `now` 是这一**轮**心跳开始时刻，而一轮里前面的人各跑了两次 LLM，
    # 轮到这个人时它可能已经是几十秒到几分钟前。下面的闸门与记账
    # （`_track_aggression` 写 `aggr_note_at`、`_note_giveup` 写 `quiesced_at`）
    # 都当它是「现在」用，与同一函数里其它 `self._time()` 的口径分裂。
    # 这里重取一次，全函数统一；轮次指标仍用 `try_once` 那个 now。
    now = self._time()
    umo = str(u.get("umo", "") or "")
    # v4.1.0：这次裁决的上下文。闸门与发送分支都会被 _record_gate / _intent_trace
    # 顺手读它，把「对谁、因为什么」写进中文记录（/asc 为什么 读的就是这个）。
    # 只存四个标量，不进 prompt、不参与判定。
    self._intent_ctx = {"bid": bid, "uid": uid, "umo": umo, "intent": "", "category": "", "score": None}
    # v4.4.0：AstrBot 能注入事件时，主动消息改由主模型读模拟用户上下文后走正常回复链路，
    # 插件只保留触发机制。老宿主/离线测试环境没有这个 API，仍退回旧生成路径。
    _sim_mode = bool(getattr(self.cfg, "simulated_message_enabled", False)) and simulated_message.can_deliver(
        getattr(self, "context", None), umo
    )
    route_code, route_text = SocialEngine._route_reason(self, bid, uid, u)
    if route_code:
        return _gate_blocked(self, route_code, route_text)
    # 基线从 state.user 取，与末尾复查同一来源（测试桩里传入的 u 可能是副本）。
    # 轻量桩没有 state 时退回传入的 u，保持 fail-open。
    try:
        _base_user = self.state.user(bid, uid)
    except Exception as exc:
        _log_suppressed("state_user", exc, bid=bid, uid=uid)
        _base_user = u
    peer_revision = private_turn.peer_revision(_base_user)
    persona_at_start = SocialEngine._record_persona(self, bid, uid, _base_user)
    if allow_veto and private_turn.awaiting_reply(_base_user, now):
        return _gate_blocked(
            self, "awaiting_reply",
            "上一条主动消息仍在等待对方回复，收到真实新消息前不再自动联系",
        )
    if not umo:
        return _gate_blocked(self, "no_session", "没有可用的会话来源（umo），发不出去")
    # v2.2.4：WebChat 不主动发消息（面板里本来就会说话，主动敲他没意义）。
    if _platform_skipped(umo):
        return _gate_blocked(self, "platform_skipped", "这个平台不主动发消息")

    # 发送侧熔断：平台发不出去的时候，先把消息写好再失败是纯浪费。
    # 这道闸必须开在调 LLM 之前，否则它根本挡不住任何开销。
    breaker = self.send_breaker_left(bid)
    if breaker > 0:
        return _gate_blocked(self, 
            "breaker_open",
            f"发送侧熔断中（还剩 {int(breaker / 60)} 分钟），本轮不生成任何内容",
            left_seconds=round(breaker, 1),
        )

    # v2.1.5 平台熔断：账号级拒发连续两次就停两小时。与上面那道「按角色熔断」
    # 同理，必须开在 LLM 之前——先写一遍再失败是最贵的失败方式。
    _plat_open, _plat_text = SocialEngine._platform_circuit(self, now)
    if _plat_open:
        return _gate_blocked(self, "platform_circuit", _plat_text)

    # 累到没力气说话：这里才是**唯一**收口。
    # 原来把这条闸加在 `gate_reason` 里，只挡住了有由头的那一路（实测 61 条里
    # 过了 57 条）——问候/追问/回访/收场各自走自己的检查，根本不经过它。
    # 判据得落在所有开口都要经过的地方。
    # P2-12：on 模式改由门面 brief 提供自身状态；auto/off 仍读状态文件。
    body = SocialEngine._body_state(self, bid, uid=uid)
    # 读不出来时按 100.0（满精力）而不是 0：Core 没接上、或契约里没这个字段是
    # 常态，把它当「累到不能说话」会让整个插件在没接 Core 的机器上永久静默。
    # nan/inf 也走这条：一个坏字段不该让她一整天不开口。
    energy = _num((body or {}).get("energy"), 100.0)
    # 特别关心（v1.28.17）：名单/自动认定的人不吃「太累就不开口」这道闸。
    # 用户的原话是「就算凌晨给我发也不会有事」——她困不困是她的状态，但
    # 不能拿它当「不许找这个人」的理由；内容层仍由生成器按身体状态收着写。
    _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
    # P2-01：`special_care_ignore_quiet=False` 时，特别关心也不再豁免「她太累」
    # 这道硬闸（能量与睡眠/安静同属「她现在不适合开口」）。
    _sc_waive_energy = _sc and SocialEngine._special_care_ignore_quiet_on(self)
    if energy < self.cfg.gate_energy_floor and not _sc_waive_energy:
        logger.debug(f"[proactive_social] 没发（{uid}）：她太累了（精力 {energy:.0f}）")
        return _gate_blocked(self, 
            "too_tired",
            f"她太累了（精力 {energy:.0f}，坐不住也不想说话）",
            energy=round(energy, 1),
        )

    # v2.0.6（issue #3）：安静时段在「唯一收口」上必须是硬闸。
    #
    # 文档一直把这里写成所有主动发送的唯一收口，v2.0.5 里它却压根没查安静时段：
    # 全部依赖压在各通道 pick 上，而 pick 到真正发信之间还隔着两次 LLM（几十秒
    # 到几分钟）。与能量那道闸并列放在最前面：被拦下时一个 token 都不花。
    if not _sc_waive_energy:
        _q_here, _q_why = SocialEngine._quiet_state(self, bid, now)
        if _q_here:
            logger.debug(f"[proactive_social] 没发（{uid}）：{_q_why}")
            return _gate_blocked(self, 
                "quiet_hours",
                f"现在是安静时段（{_q_why}），不打扰",
                why=str(_q_why or ""),
            )

    # v3.0.8：私聊面的主动间隔，按「目标 + 角色 + 会话面」拆开（和安静时段
    # 一样挡在 LLM 之前，零 token）。顺序上先看权限矩阵：blocked/quiet 的
    # 角色连间隔都不用比；冲突也不静默，直接把冲突原文报出来。
    #
    # 群聊面不走这里（群侧本来就按同一个群记账）。
    _private_gap_code, _private_gap_text = SocialEngine._private_proactive_gate(
        self, now, bid=bid, uid=uid, u=u
    )
    if _private_gap_text:
        # v3.1.0：把目标 uid 一并记进闸门 trace，状态页才能显示「同目标撞车」
        # 撞的是谁。只多加记账字段，判定与返回值不变。
        return _gate_blocked(
            self, _private_gap_code, _private_gap_text, uid=uid, bid=bid
        )

    # 对方刚还在说话（15 分钟内）：任何主动开口都先等一等，包括问候、接话、
    # 模拟触发。以前这条只写在 gate_reason 里，模拟路径根本不经过它，
    # 线上就出现了聊天中途被塞进一条早安。
    try:
        _seen_at = _num(u.get("last_seen", 0) or 0)
    except Exception:
        _seen_at = 0.0
    if _seen_at > 0 and now - _seen_at < ACTIVE_CHAT_GUARD_SECONDS:
        return _gate_blocked(self, "hot_chat", "刚聊上，不插话")

    # **兄弟 bot 的第二道闸**（v1.28.16）。
    #
    # 私聊观察不再把同进程的兄弟 bot 整个挡在门外（见 `observe`），它们现在也
    # 可能成为候选；但主动找它们必须极克制：从没聊过不开口、6 小时内不重复、
    # 一天最多一条（`bot_peer_block_reason`）。放在电闸/能量之后、LLM 之前：
    # 被拦下一次 token 都不花，而且真人用户在这里恒为 ""，行为与旧版逐字一致。
    # Core 侧还有「同机 bot 互聊最多连续 3 轮」，那是另一道闸，两边不互相依赖。
    is_bot_peer = SocialEngine._is_known_bot_peer(self, uid)
    if is_bot_peer:
        _peer_block = SocialEngine._bot_peer_gate_reason(self, bid, uid, u, now)
        if _peer_block:
            return _gate_blocked(self, "bot_peer_blocked", _peer_block, uid=uid)

    # 特别关心也**不打断正在进行的对话**（v1.28.17）：放宽的是「对方没动静 /
    # 她在睡 / 安静时段」，不是「人还在聊她插一句」。线上反馈的「接不上话、
    # 纯瞎发」有一半是这条——对方刚回完，新话题就顶上来了。
    if _sc:
        _cat = ""
        try:
            _cat = str((preset[1] or {}).get("category") or "") if preset else ""
        except Exception as exc:
            _log_suppressed("special_care_category", exc, bid=bid, uid=uid)
            _cat = ""
        if _cat not in ("greet", "closer", "cue"):
            try:
                _seen = _num(u.get("last_seen", 0) or 0)
                _recent = max(
                    HOT_CHAT_THRESHOLD,
                    float(self.cfg.recent_talk_minutes) * 60.0,
                )
                if _seen > 0 and now - _seen < _recent:
                    return _gate_blocked(self, 
                        "just_talked",
                        "刚聊上，这会儿不插话",
                        seen_ago=round(now - _seen, 1),
                    )
            except (TypeError, ValueError):
                pass

    # 最小间隔：不管哪一种主动开口（问候/追问/回访/另起话题/收场），两条之间至少
    # 隔这么久。以前只有「另起话题」查 30 分钟护栏，其余四条全都绕过了它，
    # 早安 08:00、追问 08:12 这种扎堆从来没被挡过。
    #
    # 两条豁免：到点的由头（她想起一件具体的事，不该被间隔压住），以及「很想说」
    # （念头远超门槛——真人急着说某件事时不会先看上次几点发的）。
    # 关系档位决定这次离上一条得多近才合适。
    #
    # 以前是所有人一个 min_gap_minutes（默认 2 小时）一刀切，而她常聊的那个人本来
    # 就该被多找一点——结果是他一周只收到 2 条。现在按档位：高档 30 分钟，低档
    # 隔一两天试试就好。**没有日上限**——一天能发几次，取决于她当天有几件事发生。
    # P2-12：on 模式只走门面，这里不再读 state.json（`_read_core_root` 统一收口）。
    core_root = SocialEngine._read_core_root(self)
    _tier, _aff, _warmth = self._tier_of(bid, uid, u, core_root, self._time())
    if self._quiesced(u):
        return _gate_blocked(self, "given_up", "已经决定不再主动找 TA 了（等 TA 先开口）")

    # 真回避：对方连着几天没开口、她这期间还在主动发 → **全面**停发，等对方先开口。
    #
    # 为什么必须放在这个唯一收口上：问候走 `expect_reply=False`，不进 pending /
    # `no_reply_streak`，而 `COLD_SILENCE_SENT` 只挡非 greet 类——于是「一句不回的人
    # 每天照样收早安」（线上真实记录：某人 10-18 后没再开口，10-19/21/22/23/25 各收到
    # 一条问候）。每一条主动消息都要经过这里，所以闸落在这儿，对所有 category 生效，
    # 包括 greet / cue / closer。
    _avoid = SocialEngine._avoidance_note(self, u, now)
    if _avoid and not _sc:
        return _gate_blocked(self, "peer_silent_avoid", _avoid)

    # 上一条主动消息还悬着（发出去了、还没回）：别追着说。
    #
    # 这道闸以前只在 `gate_reason`（另起话题）与 `loop_gate`（回访）里查，
    # **问候、念想、分享全绕过了它**——用户完全不回时，她会每 30 分钟换一种
    # 由头接着发（实测 2 天 7 条，其中 2 条「想你」）。判据得落在所有开口的
    # 唯一收口上。
    #
    # 两类豁免：问候（早/晚安本来不指望回）、到点的由头（她想起一件具体的事）。
    # 「很想说」不豁免——连着两三次都没回应时，再“想说”也该等对方先开口。
    requested_meta = (preset[1] or {}) if preset else {}
    category = str(requested_meta.get("category") or "")
    is_greet = category == "greet"
    # v2.2.50：到点由头只给「真的去说那件事」的候选放行，不再整体绕过等待闸。
    # 否则挂着一个无关 cue 时，问候/念想/分享都跟着免疫，用户看到的就是没话找话。
    has_cue = ""
    if self.cfg.cue_followup:
        has_cue = (private_turn.selected_due_cue(u, requested_meta, now) if preset
                   else (live_cue(u, now) or ""))
    waiting_for_peer = private_turn.unanswered(u)
    # 接续类消息必须有新的对方来话；拿旧话题当「刚才那句」接着说就是答非所问。
    # 到点 cue 不算接续（它有明确的新事件由头），不受这道限制。
    if (waiting_for_peer and category in private_turn.THREADS
            and not has_cue):
        return _gate_blocked(self, "awaiting_user", "对方没有新来话，不接上一段对话")
    if not (is_greet or has_cue):
        # TA 的话还没说完（「我今天去面试，那个…」）：这时候开口就是抢话。
        _wait = str(u.get("await_unfinished", "") or "")
        _wait_at = _num(u.get("await_unfinished_at", 0) or 0)
        if (
            _wait
            and _wait_at > 0
            and self._time() - _wait_at <= UNFINISHED_WAIT_SECONDS
            and not _sc
        ):
            return _gate_blocked(
                self,
                "await_unfinished",
                "TA 上一句还没说完，这会儿先不插话，等 TA 把话讲完",
                wait=_wait,
                age_seconds=round(self._time() - _wait_at, 1),
            )
        try:
            silent_sent = int(_num(u.get("silent_sent", 0) or 0))
        except (TypeError, ValueError):
            silent_sent = 0
        # 特别关心可以放宽间隔，但不能把「一直不回」变成「可以继续自说自话」。
        if silent_sent >= COLD_SILENCE_SENT:
            return _gate_blocked(self, 
                "pending_unanswered",
                f"TA 一直没回、她已经主动发了 {silent_sent} 条，先等 TA 开口",
                silent_sent=silent_sent,
            )
        if str(u.get("pending_result", "") or "") == "waiting" and (
            waiting_for_peer or not private_turn.last_proactive(u)
        ):
            return _gate_blocked(self, 
                "awaiting_user", "上一条主动发的还没回，现在再发就是追着说"
            )

    # 轻量测试桩只挂了 `_gap_left` 的旧签名（没有 special_care 关键字），
    # 这里退回旧调用——桩里本来就没有特别关心，行为与旧版一致。
    try:
        gap_left = self._gap_left(u, _tier, self._time(), special_care=_sc)
    except TypeError:
        gap_left = self._gap_left(u, _tier, self._time())
    if gap_left > 0 and not (self._urge_is_eager(u) or has_cue):
        return _gate_blocked(self, 
            "cooldown",
            f"离上一条才过 {int(gap_left / 60)} 分钟，这次先不开口",
            gap_seconds=round(gap_left, 1),
        )
    # v2.2.6：上面那条冷却会被「到点由头 / 很想说」整条豁免，实测同一人
    # 7 秒内收到两条。这里补一道**不豁免**的硬下限：刚发过就得等，不管什么由头。
    _hard_left = SocialEngine._hard_gap_left(self, u, self._time())
    if _hard_left > 0:
        return _gate_blocked(self, 
            "proactive_min_gap",
            f"离上一条才过 {int(_hard_left / 60)} 分钟（最短间隔），这次先不开口",
            gap_seconds=round(_hard_left, 1),
        )

    # 特别关心的日上限（v1.28.17）：放宽不等于无限发。默认 8 条/天/人，
    # 计数落在用户状态里，重启不丢。
    if _sc:
        try:
            _cap = int(getattr(self.cfg, "special_care_daily_cap", 8))
        except (TypeError, ValueError):
            _cap = 8
        _today = self._moment_of(bid, now).strftime("%Y-%m-%d")
        if str(u.get("special_care_sent_day", "") or "") == _today:
            try:
                _sent_today = int(_num(u.get("special_care_sent_count", 0) or 0))
            except (TypeError, ValueError):
                _sent_today = 0
        else:
            _sent_today = 0
        if _cap > 0 and _sent_today >= _cap:
            return _gate_blocked(self, 
                "special_care_cap",
                f"特别关心今天已经找过 TA {_sent_today} 次，剩下的明天再说",
                sent_today=_sent_today,
                cap=_cap,
            )

    # 每小时总预算（安全闸）。**念头不清零**——挡住这一轮，下一轮它还在，
    # 所以这只是「别一次涌出」，不是「今天到此为止」。
    #
    # v2.1.2：特别关心有自己的一份小时额度（`special_care_hourly_cap`）。
    # 但那一版是**把角色总闸直接换成这个小额度**（`_hour_cap = _sc_hour_cap`），
    # 于是名单用户和整个角色共用同一个 6 条窗口：角色这一小时已经给别人发了
    # 7 条，TA 就再也发不出去——这不是「最多找 TA 6 次」，是「全角色只许 6 次」。
    # v2.1.7 拆成两层：角色窗口照旧由 hourly_sends_cap 管（防封号总闸），
    # 名单用户再加一层按 (角色, 人) 的窗口，只由 special_care_hourly_cap 约束，
    # 两层都过才允许发（见 `_hourly_left` / `_hourly_reserve`）。
    try:
        _hour_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
    except (TypeError, ValueError):
        _hour_cap = 0
    _sc_hour_cap = 0
    if _sc:
        try:
            _sc_hour_cap = int(getattr(self.cfg, "special_care_hourly_cap", 0) or 0)
        except (TypeError, ValueError):
            _sc_hour_cap = 0
    if _hour_cap > 0 or _sc_hour_cap > 0:
        if _sc_hour_cap > 0:
            _hour_left = self._hourly_left(
                bid, self._time(), uid=uid, special_care=True
            )
        else:
            _hour_left = self._hourly_left(bid, self._time())
        if _hour_left <= 0:
            return _gate_blocked(self, 
                "hourly_cap",
                f"这一小时已经发够了（角色 {_hour_cap} 条、"
                f"特别关心 {_sc_hour_cap} 条），先歇着（念头保留，下一轮继续）",
                cap=_hour_cap,
                special_care_cap=_sc_hour_cap,
            )

    # 这个人的上一次发送失败过：这会儿写好了也送不到。
    # 以前只有 cue/loop 两条路有重试节奏，收场/问候/追问发不出去时下一轮心跳
    # 照旧各写一遍完整 LLM——收场那条能空烧 8 小时。
    # P2-03：统一走 `_send_fail_left`，所有发送入口（含连发补发）读同一笔账。
    fail_left = SocialEngine._send_fail_left(self, u)
    if fail_left > 0:
        return _gate_blocked(self, 
            "send_failed_recently",
            f"上次发给 TA 没发出去，{int(fail_left / 60)} 分钟内不再试",
            left_seconds=round(fail_left, 1),
        )

    # 私聊主动内容（可能很亲密，如「我好想你」）绝不能发进群：群会话只走群聊心
    # 流，那边用群感知的口吻生成。一个群 umo 出现在 1:1 用户池里必是幽灵（观察
    # 链路从不给群建 per-user 记录，只有旧版导入/群判定失误才会混进来），顺手清
    # 掉，别每个心跳都撞。
    if history_ingest.umo_kind(umo) == "group":
        self.state.bot(bid).get("users", {}).pop(uid, None)
        self.state.mark_dirty()
        return _gate_blocked(self, 
            "group_target",
            f"目标 {umo} 是群会话，不在这里发 1:1 主动消息（已清掉这条群幽灵）",
            umo=umo,
        )
    user_core = None
    core_context = ""
    try:
        if core_root:
            user_core = SocialEngine._core_snapshot(self, bid, uid, root=core_root)
    except Exception as e:
        logger.debug(f"[proactive_social] 加载用户 {uid} Core 快照失败: {e}")

    u_copy = dict(u)
    affection = user_core.get("affection") if user_core else None
    if affection is None:
        # 没接 Core 时好感度是空的，关系档位会永远停在「未知」；用在意程度估一个，
        # 它本来就由熟悉度与回复情况合成，比一律按陌生人写要准。
        #
        # 再加一道熟络度地板：在意程度里「TA 回不回我」占了一半，而回不回是**近期**
        # 状态。所以连着几次没回，一个认识两年的人会被整段拉回「刚认识不久」——
        # 落差大到不像人。这里保证相处时长不会被近期热度抹掉：聊得越多，
        # 地板越高。接了 Core 时好感度由 Core 自己管，这里不插手。
        #
        # 但在意程度本身还带着刻度错位：它实际落在 0.05~0.8 之间，硬乘 100 之后
        # 一个挺熟的人永远到不了「朋友」档（60），而连着几次没回又会被整段拉回
        # 「刚认识不久」（<20）——那种落差大到不像人。所以按熟络度加权混合成
        # 连续的滑动，而不是加一道会把它钉死的地板。
        try:
            msgs = int(_num(u.get("message_count", 0) or 0))
        except (TypeError, ValueError):
            msgs = 0
        blended = (
            AFFECTION_INTEREST_WEIGHT * _num(u.get("interest", 0.35) or 0.35)
            + AFFECTION_FAMILIAR_WEIGHT * desire.familiarity(msgs)
        )
        affection = round(blended * 100, 1)
    u_copy["_affection"] = affection
    # 关系档位（高/中/低）：模型得知道现在这个人跟她什么关系，否则它没法判断
    # 该不该开口。给的是一句人话，不是一堆数字。
    u_copy["_tier"] = _tier
    u_copy["_tier_note"] = anchors.tier_note(_tier, _aff, _warmth)
    u_copy["_proactive_growth_context"] = True
    u_copy["_last_interaction"] = user_core.get("last_interaction") if user_core else None
    # Core 替她记着的对方信息：称呼、对方说过什么、对方此刻的状态。
    # 以前这些只躺在 Core 的状态文件里，主动消息一条也用不上。
    if user_core:
        u_copy["_nickname"] = str(user_core.get("nickname") or "")
        u_copy["_said"] = list(user_core.get("said") or [])
        u_copy["_mood_tag"] = str(user_core.get("mood_tag") or "")
        u_copy["_attention"] = user_core.get("attention")
    # 门面 brief（v1.28.9 起真正接上）：主动消息的上下文不再只有落盘的 state.json。
    # 没门面 / 门面报错 / 老 Core 时 `brief` 为 None，下面只做 state.json 兜底，
    # 行为与 v1.28.8 一致；拿到时门面值优先（现算的），文件值兜底。
    #
    # 显式写成 `SocialEngine._core_brief(self, ...)`：本方法会被只挂了少数依赖的
    # 轻量引擎桩直接调用（测试里的 SimpleNamespace），桩上没有这个新方法；
    # `_core_brief` 自己会把「没有 `_core_facade`」当失败吞掉并返回 None。
    brief = SocialEngine._core_brief(
        self, bid, uid, user_name=_brief_text(u.get("name"))
    )
    SocialEngine._apply_core_brief(
        u_copy, brief, user_core, u, cfg=getattr(self, "cfg", None), uid=uid
    )
    # 关系字段仍作为独立元信息。
    #
    # v4.3.0：门面 brief 里「她是谁 / 今天穿什么 / 节日 / 作息 / 人格框架」一直是
    # 死数据——`_brief_context_lines` 早在 P2-13 就写好了，却从来没有人调用它，
    # 于是主动消息只知道称呼、好感与关系档位：普通聊天里那个有身体、有日程的她，
    # 在主动消息里根本不存在，两条链路读起来像两个人。
    # 这里只补身份/穿着/作息/框架；日程、身体感觉、自我认知与目标由生成侧的
    # `_day_line` / `_body_line_from_brief` / `_self_line` 各给一行，不重复列。
    try:
        _brief_lines = SocialEngine._brief_context_lines(brief)
    except Exception as e:
        logger.debug(f"[proactive_social] 组装 brief 背景行失败: {e}")
        _brief_lines = ""
    if _brief_lines:
        core_context = _brief_lines
    # 社交运行时：把当前等待/犹豫状态与紧张度作为背景给生成侧，只影响语气。
    try:
        _mind_line = self.mind.prompt_line(bid, uid, u, now=now)
        if _mind_line:
            core_context = f"{core_context}\n{_mind_line}" if core_context else _mind_line
    except Exception as _mind_exc:
        logger.debug(f"[proactive_social] 心智背景行生成失败: {_mind_exc}")


    # 会话库只提供用户与正常聊天历史；主动消息留在插件账本里，合并后
    # 一起作为本次主动消息生成的上下文，避免 bot 自己的话被覆盖掉。
    session_history = await self._load_session_history(umo)
    u_copy["conversation"] = self._generation_conversation(u, session_history)

    # 7 天主动消息日志（按 bid,uid 隔离）喂给生成侧防重复：比从会话史里扫 out 更准，
    # 不会把对方的话或别人的话混进来
    recent_pro = self.state.recent_proactive(bid, uid, now)
    u_copy["_recent_proactive"] = [
        str(e.get("text", "") or "").strip()
        for e in recent_pro
        if str(e.get("text", "") or "").strip()
    ]
    # 真实历史（含 AstrBot 会话库）里的过期离开时长不能原样进生成提示。
    sanitize_prompt_target(u_copy)
    # v2.1.8：把「她平时怎么说话」也带上。人格设定是「她是谁」，真正决定像不像
    # 她的是最近几条真实回复的句长、语气词、标点。主动消息与正常聊天常串味，
    # 这里给她 4 条最近的出站原话当锚（见 _own_style_texts 的排除规则）。
    u_copy["_own_style"] = SocialEngine._own_style_texts(self, bid, uid, now)

    # **上一条主动消息有没有被接住**（v1.28.1）。
    #
    # 用户原话：「模型在下一次主动消息会把上一次的主动消息参考用户最晚的消息
    # 直接跨天问 结果就是没有上下文回复的很假！不知道说过啥就只会一个劲的问」。
    #
    # 根因有两半，这一半是「没有告诉模型对方压根没回」：
    # `last_spoken_text` 一直是她自己那句主动消息，而 `last_message` 是空的
    # （对方从那天起就没再开口）。生成侧只看到「你上一句说的是 X」，看不到
    # 「这句话没人接」，于是它照常写下一句——用户看到的就是「她明明问过了，
    # 又当没问过一样再问一遍」。
    #
    # `last_proactive_replied` 是 state 里早有的字段（回复窗口内对方开口就置 True），
    # 只是从来没有任何一处把它读进 prompt。这里补上，并同时给出「悬了多久」，
    # 因为「昨晚问的没人回」和「三分钟前问的还没回」是两件事。
    u_copy["_proactive_unanswered"] = bool(
        _num(u.get("last_proactive_sent", 0) or 0) > 0
        and not u.get("last_proactive_replied", True)
    )
    u_copy["_proactive_unanswered_hours"] = (
        round(max(0.0, now - _num(u.get("last_proactive_sent", 0) or 0)) / 3600.0, 1)
        if u_copy["_proactive_unanswered"]
        else 0.0
    )

    if _sim_mode:
        return await SocialEngine._speak_simulated(
            self, bid=bid, uid=uid, u=u, u_copy=u_copy, umo=umo, now=now,
            allow_veto=allow_veto, preset=preset, core_context=core_context,
            user_core=user_core, brief=brief,
        )

    if preset is not None:
        reason, reason_meta = preset
    else:
        reason, reason_meta = generate_reason(
            u_copy,
            now,
            self._moment_of(bid, now).hour,
            intent_layer=self.cfg.intent_layer,
        )
    # v4.1.0：由头一定就先记「她打算说什么」。之后不管被哪道闸拦下，
    # 记录里都能把「拦的理由」和「本来要说的事」对上号——用户要的就是这个。
    try:
        _meta_now = reason_meta if isinstance(reason_meta, dict) else {}
        _about_now = str(_meta_now.get("about") or "").strip()
        _ctx_now = getattr(self, "_intent_ctx", None)
        if isinstance(_ctx_now, dict):
            _ctx_now["intent"] = _about_now or str(reason or "").strip()
            _ctx_now["category"] = str(_meta_now.get("category") or "")
            SocialEngine._intent_trace(
                self, "considered",
                intent=_ctx_now["intent"], category=_ctx_now["category"],
            )
    except Exception as exc:
        _log_suppressed("intent_trace_considered", exc, bid=bid, uid=uid)

    # v2.2.50：把「这轮真正能当当前对话看的素材」收口到一处。旧的 last_message /
    # last_spoken_text / topics / 长期记忆引文不带时间戳，会被模型当成刚发生的事来接，
    # 这是「隔几小时还在答『不冷呀』」的根因。没有真实来话的续话类在这里直接拦掉。
    recent_pro = self.state.recent_proactive(bid, uid, now)
    reason_meta, peer_line = SocialEngine._prepare_private_context(
        self, u_copy, u, reason_meta, now, recent_pro,
    )
    if reason_meta.get("category") in private_turn.THREADS and not peer_line:
        return _gate_blocked(self, "no_live_dialogue", "没有可核实的对方来话，不延续旧对话")
    if has_cue:
        reason_meta["_selected_due_cue"] = has_cue

    # 人格按该用户的会话来源解析，不同角色/会话各用各自的人设
    try:
        _persona_name, persona_prompt = await self._persona(umo, bid)
    except Exception as e:
        self.log(f"解析人格失败: {e}")
        persona_prompt = ""

    mind = self._mind(bid, u, now, urge)


    def defer_cue() -> None:
        """这次因由头或挂着的事开口但没说成：往后推重试，别每个心跳都试同一件事。

        推的是 retry_at 而不是 due：due 是锚点、expire_at 是寿命，推它们等于
        每次都把「这件事已经凉了多久」清零，于是同一个由头可以每 6 小时重试一次、
        永不作废，而且每次重试都要跑一遍完整 LLM。
        """
        self._defer_cue_only(u, reason_meta)

    def fail_anchor() -> None:
        """这条由头这次没能说成（后续段验收不过 / 后续段撞车）：记一次失败。

        `defer_cue()` 只推 cue/loop 的重试节奏，对普通由头
        （`category=="anchor"` 且 `kind != KIND_CUE`）是**空操作**：少了这一步，
        同一条由头下一轮心跳会被重新挑中、再跑一遍完整 LLM，模型持续产出坏尾段
        时每轮复发，直到 14 天 TTL —— 一条都发不出去却持续烧 token。
        """
        _ra = (reason_meta or {}).get("anchor")
        if isinstance(_ra, dict) and _ra.get("about"):
            anchor_mod.mark_failed(u, str(_ra.get("about")), self._time())

    thread_anchor = self._last_said(u)
    # 从现在起她开始写话了：报「正在输入」。放到这一行而不是函数开头——前面
    # 全是本地的闸门与准备，没过闸门就返回的话不该点灯。
    try:
        await self.input_state.start(umo, uid)
    except Exception as exc:  # pragma: no cover - 纯装饰
        logger.debug(f"[proactive_social] 启动输入状态失败: {exc}")
    parts: Optional[List[str]] = None
    veto_note = ""
    # 承诺只从 decide 的结构化输出里取（generate 路径没有那行 >），所以两条分支
    # 都得有这个变量——原来只在 llm_gate 分支里定义，关掉闸门时下面读它会 NameError。
    decision = None
    # 清洗前的原始模型输出。**必须是局部变量**：原来存在 `self._raw_generated`
    # 这个实例级单字段上，`batch_send_concurrency=3` 时 A 的验收失败日志与
    # `last_rejected` 可能是 B 的原文，跨用户内容串台、还会经状态页显示给主人。
    raw_generated = ""
    # ── 收尾沉默守卫（social/closing.py）──
    # 判定只算一次：提示词（closing_instruction）与「这条不发」的闸门必须同源，
    # 否则会出现「提示模型别再道别、转头又把这条静默掉」这种自相矛盾。
    # 放在生成之前算，是因为提示词生成时就要用；真正的拦截在生成之后。
    _closing: Dict[str, Any] = {}
    # 这一轮用过的证据卡。规划路径填、generate 路径留空；证据闸两种路径都读。
    _cards: List[Dict[str, Any]] = []
    # 用 getattr 兜底：老测试/第三方构造的 cfg 可能根本没有这几个字段，
    # 缺字段就当「没开这个守卫」——少回一句是优化，不能因为它把正常回话打断。
    if getattr(self.cfg, "closing_guard_enabled", False):
        try:
            _dialogue, _current_text = _closing_dialogue(u.get("conversation"))
            _closing = closing_decision(
                current_text=_current_text,
                dialogue=_dialogue,
                at=now,
                has_media=bool(u.get("last_in_media")),
                window_seconds=getattr(
                    self.cfg, "closing_guard_window_seconds", DEFAULT_CLOSING_WINDOW
                ),
                enabled=True,
            )
        except Exception as exc:
            # 守卫的价值是「少回一句」，不是「保证回话」：任何意外都照常发。
            self.log(f"收尾守卫判定失败（照常回）: {exc}")
            _closing = {}
    # 记忆联动：装了记忆插件就先把这个人的长期记忆拉出来，揉进这次生成。
    # 检索跟着**这次的由头**走，不是空串。
    memory_note = await SocialEngine._fetch_memory_note(self, bid, umo, uid, query=reason)
    # 工具循环拿的是「检索原始结果」：下面可能把收尾提示追加进 memory_note，
    # 那条提示是给写作层看的临时指令，不是长期记忆。回灌给工具会让模型以为
    # 记忆里真有这么一条，所以先留一份追加前的原始值给工具快照。
    _memory_raw = memory_note
    if (
        _closing
        and getattr(self.cfg, "closing_guard_prompt_enabled", False)
        and not _closing.get("suppress_reply")
    ):
        try:
            _closing_note = closing_instruction(_closing)
        except Exception as exc:
            _log_suppressed("closing_instruction", exc, bid=bid, uid=uid)
            _closing_note = ""
        if _closing_note:
            # 只追加一次；memory_note 可能是空串，别留个开头的空行。
            memory_note = f"{memory_note}\n{_closing_note}" if memory_note else _closing_note
    # ── 沉默回访（v4.0.0）──────────────────────────────────────
    # 对方连着 SILENT_CHECKIN_DAYS 天没开口，她发一句「我在，你忙你的」。
    # 这句话走预置文本、不经过模型：模型在这种局面下最爱写「你是不是不想理我」，
    # 或者干脆答 NO——用户要的只是「她还在，没走」，不是一句讨要回应的质问。
    # 预置在 llm_gate 之前落地，所以下面两个生成分支都要让路（parts is None 守卫）。
    if allow_veto:
        try:
            _checkin = SocialEngine._silence_checkin_text(self, u, now)
        except Exception as exc:
            _checkin = ""
            logger.debug(f"[proactive_social] 沉默回访判定失败: {exc}")
        if _checkin:
            parts = [_checkin]
            try:
                _u_live = self.state.user(bid, uid)
                if isinstance(_u_live, dict):
                    _u_live["silence_checkin_at"] = now
                u["silence_checkin_at"] = now
                self.state.mark_dirty()
            except Exception as exc:
                logger.debug(f"[proactive_social] 沉默回访落盘失败: {exc}")
            self._m["silence_checkin"] = int(self._m.get("silence_checkin", 0)) + 1
            # v4.3.7：全局节流记账（下一次固定句要等 GLOBAL_GAP_DAYS 天）
            self._m["silence_checkin_global_at"] = now
            self.log("对方沉默已满阈值，发一句「我在，你忙你的」")
    # v4.0.0：规划层（Plan→Draft）与「一票否决」解耦。
    #
    # 旧写法把这整段（_decide_proactive：先规划、带卡片、判收尾）关在
    # self.cfg.llm_gate 里面。llm_gate 的默认值一改成 False，整条表达层就
    # 跟着被跳过，只剩下面那条老 prompt 直写——这不是「降权」，是把
    # 「先想再说」这一层砍了。开关该管的是「模型说 NO 时要不要真丢」，
    # 不该管「要不要先规划」。
    if parts is None and allow_veto:
        # v2.1.4：先规划后写作。规划路径不可用（没开、模型退避、输出解析不了、
        # 或者老版本 generator 根本没有 decide_with_plan）时原样退回 decide()，
        # 行为与 2.1.3 一致；退路写在 _decide_proactive 里，只留一处。
        try:
            decision, _cards = await SocialEngine._decide_proactive(
                self,
                umo=umo, u_copy=u_copy, core_context=core_context, reason=reason,
                reason_meta=reason_meta, persona_prompt=persona_prompt, mind=mind,
                now=now, bid=bid, uid=uid, memory_note=memory_note,
            )
        except Exception as e:
            decision, _cards = None, []
            if throttle.allow(f"speak.decide.{bid}"):
                logger.warning(
                    f"[proactive_social] LLM 调用失败（provider 取到了但请求挂了）: {type(e).__name__}: {e}"
                    + throttle.summary(f"speak.decide.{bid}")
                )
        raw_generated = str(getattr(decision, "raw_text", "") or "")
        if decision is None:
            # LLM 不可用/退避中/超时：这是基础设施故障，不是「模型觉得不该说」。
            # 两者走同一条 defer_cue 会把一个真实的由头（如「明天面试」）静默作废：
            # 一次持续十几小时的 key 失效就够把 3 次重试预算全烧光。
            note = self._llm_unavailable_note(bid)
            self._last_llm_error[bid] = note
            # v3.0.8：这是基础设施故障，不是「这句话驾驭不了」。记一笔保留，
            # 下一轮把这个候选排到前面优先补；由头一点都不动。
            try:
                self.state.note_infra_hold(
                    u, "llm_unavailable", note, now=self._time()
                )
            except Exception as exc:
                logger.debug(f"[proactive_social] 基础设施保留写入失败: {exc}")
            return _gate_blocked(self, "llm_unavailable", note)
        if not decision.send:
            self._m["last_failure"] = f"[{bid}] 模型说现在不该说：{decision.why_not[:40]}"
            self._m["veto_total"] = int(self._m.get("veto_total", 0)) + 1
            # v4.1.0：模型否决也留一条。用户问「为什么没发」时，
            # 「模型说别说」和「被闸门拦」是两件完全不同的事，不能混成一句
            # 「本轮无人可发」。
            SocialEngine._intent_trace(
                self, "vetoed", code="model_veto",
                detail=f"模型说现在不该说：{str(decision.why_not or '')[:80]}",
            )
            # **否决不消耗由头。**
            #
            # 模型说「现在不该说」，说的是**这个人此刻不该被找**，不是「这件由头她
            # 驾驭不了」。所以由头留着，下一次状态变了还可以再说。
            #
            # 但也不能完全当无事发生：念头轻退避（降一点、门槛抬一点）免得每轮都
            # 同一个念头再来一次。真正消耗由头的是下面那道验收——那是「她驾驭不了
            # 这句话」，再给机会也只是浪费。两者必须分开算。
            desire.after_skip(u, now)
            u["last_skip_reason"] = decision.why_not
            # 轻退避：`desire.after_skip` 已经把「多久之后可以再试」落在
            # last_skip_at / last_skip_reason 上（由头不消耗，只是别每轮都问同一句）。
            # 这里不再另写一个没人读的 retry_at——那是 defer_cue 时代的残留。
            self.state.mark_dirty()
            await self._persist_state()
            # 规划说 skip 是规划层的结论，码要与「模型写完觉得不该说」分开：
            # 前者是「这件事现在不值得开口」，后者是「这句话不合适」；排障时
            # 一个该去看证据卡/时间，一个该去看措辞。
            # ── 否决不再等于「这条没了」（v4.0.0）────────────────
            # llm_gate 默认已经关掉，但用户打开它时，原来的行为是「模型说 NO
            # 就整条丢」——而模型最容易对「早安 / 约定 / 续聊 / 回访」答 NO：
            # 它看到的是「对方没回你」，看不到「今天早上她说过要打招呼」。
            # 这几类恰恰是用户点名「条件满足就必然要有候选」的。
            # 所以这里带着否决理由**再写一次**：改判成「说」，只换措辞。
            # 其余由头保持原样——模型觉得不合适就不发，这是它的裁量权。
            if not self.cfg.llm_gate:
                # llm_gate 关着（v4.0.0 的默认）：模型说 NO 只降权，不否决。
                # 不丢这条，也不按类别区别对待——它只是「不太想说」，
                # 把这句话原样交给写作侧，由她在措辞上决定说得轻一点还是绕开。
                _soft = (
                    "【降权】上一步判定「现在不太该说」，理由："
                    f"{str(decision.why_not or '')[:60]}。"
                    "这一条不因此作废：请照上面的由头写，语气比平时轻一点就好，"
                    "不要解释这个判定、不要道歉、不要提问式试探。"
                )
                memory_note = f"{memory_note}\n{_soft}" if memory_note else _soft
                _cat = ""
            else:
                _cat = str((reason_meta or {}).get("category") or "")
            if _cat and _cat in _VETO_OVERRIDE_CATEGORIES:
                _veto_note = (
                    "【改判】上一步判定「现在不该说」，理由："
                    f"{str(decision.why_not or '')[:60]}。"
                    f"但这条属于「她自己想开口」的一类（{_cat}：早安/约定/续聊/回访），"
                    "请直接按上面的由头写一句话发出去。只改措辞，不要解释这个判定、"
                    "不要道歉、不要提问式试探。"
                )
                try:
                    _ov_parts = await SocialEngine._generate_parts(
                        self,
                        umo=umo,
                        target=u_copy,
                        core_context=core_context,
                        reason=reason,
                        reason_meta=reason_meta,
                        persona_prompt=persona_prompt,
                        mind=mind,
                        at=now,
                        clock_offset=self._clock_offset_for(bid),
                        memory_note=(
                            f"{memory_note}\n{_veto_note}" if memory_note else _veto_note
                        ),
                        memory_raw=_memory_raw,
                        bid=bid,
                    )
                except Exception as exc:
                    _ov_parts = None
                    logger.warning(f"[proactive_social] 否决后重写失败: {exc}")
                if _ov_parts:
                    parts = list(_ov_parts)
                    self._m["veto_overridden"] = int(self._m.get("veto_overridden", 0)) + 1
                    self.log(f"模型否决但属于 {_cat} 类由头，带理由重写后发出")
            if parts is None and self.cfg.llm_gate:
                # 只有显式打开 llm_gate（一票否决）时才在这里收口。
                # 默认关闭时上面已经写了「降权」提示，往下走去写这句话。
                _plan_obj = getattr(decision, "plan", None)
                if _plan_obj is not None and str(getattr(_plan_obj, "decision", "") or "") == "skip":
                    return _gate_blocked(self, 
                        "plan_skipped",
                        f"想过，但觉得现在不该说：{decision.why_not}",
                        skip_reason=str(
                            getattr(_plan_obj, "skip_reason", "") or decision.why_not or "other"
                        )[:40],
                    )
                return _gate_blocked(self, 
                    "model_declined",
                    f"想过，但觉得现在不该说：{decision.why_not}",
                    why=str(decision.why_not or "")[:80],
                )
        if parts is None:
            # 用 getattr 兜底：规划对象是外部实现（generator 侧）给的，
            # 老实现可能只有 send/why_not 而没有 parts。
            parts = list(getattr(decision, "parts", None) or [])
    if not parts:
        # 走到这里只有两种来源：一是 allow_veto 为假的兜底调用方，
        # 二是规划层判了 skip 而 llm_gate 关着（v4.0.0 默认）——后者
        # 只降权不否决，所以照旧写一句话发出去，仍然要过下面全部验收。
        try:
            # 生成前先确认生成器还在：开关关时 _generate_parts 内部仍走
            # self.generator.generate(...) 这条老路；连 generate 都没有的生成器，
            # 在这里失败比在内部再抛一次更好定位（下面 except 记 warning 并 defer）。
            if not callable(getattr(self.generator, "generate", None)):
                raise RuntimeError("生成器缺少 generate 方法")
            parts = await SocialEngine._generate_parts(
                self,
                umo=umo,
                target=u_copy,
                core_context=core_context,
                reason=reason,
                reason_meta=reason_meta,
                persona_prompt=persona_prompt,
                mind=mind,
                at=now,
                clock_offset=self._clock_offset_for(bid),
                memory_note=memory_note,
                memory_raw=_memory_raw,
                bid=bid,
            )
        except Exception as e:
            if throttle.allow(f"speak.generate.{bid}"):
                logger.warning(
                    f"[proactive_social] 生成消息失败: {e}"
                    + throttle.summary(f"speak.generate.{bid}")
                )
        if not parts:
            note = "LLM 生成为空（provider 不可用或调用失败）"
            self._last_llm_error[bid] = note
            return _gate_blocked(self, "generation_empty", note)

    # 收尾守卫：她上一轮已经收过尾、对方这一轮也只是道别 → 这条不发。
    # 放在生成之后：模型已经想过一遍，这里只做「要不要发」的最后裁量，
    # 不改变生成侧任何东西（提示词那一半在上面已经用同一个 decision 加过了）。
    if _closing.get("suppress_reply"):
        self.log(f"收尾守卫：这一轮只是道别，静默（{_closing.get('reason')}）")
        defer_cue()
        return _gate_blocked(
            self,
            "closing_guard",
            "这一轮只是收尾/道别，她上一条已经收过尾了，不必再补一句",
            action=str(_closing.get("action") or "silent"),
            reason=str(_closing.get("reason") or ""),
        )



    # 生成期间对方可能发了新消息：对方刚开口就别插话（保持原有 2 分钟窗口语义）。
    latest = self.state.user(bid, uid)
    if self._time() - _num(latest.get("last_seen", 0)) < FINAL_CHECK_GAP_SECONDS:
        defer_cue()
        return _gate_blocked(self, "peer_just_replied", "对方刚发了新消息，不插话")

    # ── 验收层 ──────────────────────────────────────────────
    # SEND/NO 协议只保证**格式**（首行是不是 SEND、有没有正文），完全不保证内容。
    # 真实记录里这些直接进了用户手机：约 40 条整条是「想表达…」这种描述说话的话、
    # 约 10 条括号不配平、9 条只剩括号动作没有正文、某一晚 23 条同一件事复读。
    # 判不过就**不发**（不重生成、不退回）——宁可少发一条，不可发一条废话。
    # ── 被拦后带原因重写（v3.0.8）────────────────────────────
    # 用户的真问题不是「没显示原因」，是「拦了以后永远补不上」：软内容闸一拦
    # 就把由头记一次失败（三次就作废），下一轮再挑这个由头还是同一句话。
    # 这里给软拦截一次有限的补救：带着拦截原因让模型重写 1-2 次（默认 2 次，
    # 上限 2 次，可在面板关掉）。硬安全拒绝（refusal/编造/隔离）不重写。
    def _too_long_text(why: str) -> bool:
        _w = str(why or "")
        return any(_k in _w for _k in ("字数", "太长", "超过上限", "字数上限"))

    _remedy_max = 0
    if getattr(self.cfg, "remedy_retry_enabled", False):
        try:
            _remedy_max = max(
                0, min(2, int(getattr(self.cfg, "remedy_retry_attempts", 0) or 0))
            )
        except Exception as exc:
            _log_suppressed("remedy_config", exc, bid=bid, uid=uid)
            _remedy_max = 0
    _remedy_used = 0
    _remedy_codes: List[str] = []

    async def _remedy(
        code: str, detail: str = "", *, actual: int = 0, limit: int = 0
    ) -> bool:
        """带着拦截原因重写一版；成功换掉 parts/decision/_cards 并返回 True。

        False 表示「没换成」——要么次数用完了，要么模型这轮不可用，要么模型
        自己决定不发。调用方此时照旧走原来的拦截记账（记失败、defer_cue），
        所以关掉开关或模型抽风时，行为和 3.0.7 逐字一致。
        """
        nonlocal parts, decision, _cards, _remedy_used
        if _remedy_used >= _remedy_max:
            return False
        _remedy_used += 1
        _remedy_codes.append(code)
        try:
            _new_decision, _new_cards = await SocialEngine._decide_proactive(
                self,
                umo=umo,
                u_copy=u_copy,
                core_context=core_context,
                reason=reason,
                reason_meta=reason_meta,
                persona_prompt=persona_prompt,
                mind=mind,
                now=now,
                bid=bid,
                uid=uid,
                memory_note=memory_note,
                repair={
                    "code": code,
                    "detail": str(detail or "")[:160],
                    "actual": int(actual or 0),
                    "limit": int(limit or 0),
                    "attempt": _remedy_used,
                },
            )
        except Exception as exc:
            logger.warning(
                f"[proactive_social][{bid}] 重写抛错（{code}）: "
                f"{type(exc).__name__}: {exc}"
            )
            return False
        if _new_decision is None:
            logger.info(f"[proactive_social][{bid}] 重写时模型不可用（{code}）")
            return False
        if not getattr(_new_decision, "send", False):
            logger.debug(f"[proactive_social][{bid}] 重写后模型自己决定不发（{code}）")
            return False
        _new_parts = [
            str(_p) for _p in (getattr(_new_decision, "parts", None) or [])
            if str(_p).strip()
        ]
        if not _new_parts:
            return False
        parts = _new_parts
        decision = _new_decision
        _cards = list(_new_cards or [])
        self._m["remedy_total"] = int(self._m.get("remedy_total", 0)) + 1
        try:
            self._m.setdefault("remedy_by_user", {})[f"{bid}:{uid}"] = {
                "attempts": int(_remedy_used),
                "code": str(code or ""),
            }
        except Exception as exc:
            logger.debug(f"[proactive_social] 本轮重写计数失败: {exc}")
        try:
            self.state.note_remedy(
                u, attempts=_remedy_used, code=code,
                detail=str(detail or ""), now=self._time(),
            )
        except Exception as exc:
            logger.debug(f"[proactive_social] 重写记录写入失败: {exc}")
        logger.info(
            f"[proactive_social][{bid}] 被拦后重写第 {_remedy_used} 次（{code}）"
        )
        return True

    # 社交运行时：发送前心理流水线（犹豫 → 起草 → 改写 → 检查 → 预想反应）。
    try:
        _pre = self.mind.pre_send(bid, uid, u, parts, now=self._time())
        _pre_revisions = list((_pre.trace or {}).get("revisions") or [])
        if _pre.skipped or _pre_revisions:
            # 复读/空稿时真正再生成一版：复用带原因重写的既有链路，而不是只在本地删段。
            _why = "；".join(str(r) for r in _pre_revisions) or str(_pre.reason or "发送前斟酌")
            if await _remedy("mind_rewrite", _why):
                _pre = self.mind.pre_send(bid, uid, u, parts, now=self._time())
        if _pre.skipped:
            self.log(f"发送前斟酌后没有发：{_pre.reason}")
            defer_cue()
            return _gate_blocked(
                self, "mind_pre_send", f"发送前斟酌后没有发：{_pre.reason}"
            )
        parts = _pre.parts
    except Exception as _mind_exc:
        logger.debug(f"[proactive_social] 发送前心理流水线失败（按原稿）: {_mind_exc}")

    while True:
        ok, why = verify_hard_safety(parts[0])

        # Same-user anchor cooldown only; shared candidates may be used for different recipients.

        _about = str((reason_meta or {}).get("about") or "")
        _a2 = (reason_meta or {}).get("anchor")
        if not _about and isinstance(_a2, dict):
            _about = str(_a2.get("about") or "")
        if ok and _about and self.cfg.anchor_repeat_cooldown_hours > 0:
            try:
                _said_to_them = bool(self.state.anchor_used_for(
                    bid, uid, _about, self._time(),
                    hours=self.cfg.anchor_repeat_cooldown_hours,
                ))
            except Exception as exc:
                _log_suppressed("anchor_cooldown", exc, bid=bid, uid=uid)
                _said_to_them = False
            if _said_to_them:
                self._m["anchor_same_user_total"] = int(
                    self._m.get("anchor_same_user_total", 0)) + 1
                ok = False
                why = f"「{_about[:16]}」刚跟 TA 说过了，换一个"
                drop_anchor(u, _about, self._time())

        if not ok:
            if await _remedy("verify_rejected", why):
                continue
            self._m["last_failure"] = f"[{bid}] 验收不过：{why}"
            self._m["last_rejected"] = (raw_generated or parts[0])[:200]
            self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
            self._m["rule_total"] = int(self._m.get("rule_total", 0)) + 1
            if throttle.allow("verify.rejected", window=1800.0):
                logger.info(
                    f"[proactive_social][{bid}] 验收不过，未发送：{why}｜"
                    f"原文：{(raw_generated or parts[0])[:120]!r}"
                    + throttle.summary("verify.rejected")
                )
            # 记下来，主人能在状态页/主动消息记录里看到「本来要发什么、被哪条拦下」
            u["last_rejected"] = why
            _ra = (reason_meta or {}).get("anchor")
            if isinstance(_ra, dict) and _ra.get("about"):
                anchor_mod.mark_failed(u, str(_ra.get("about")), self._time())
            self.state.mark_dirty()
            defer_cue()
            return _gate_blocked(self, 
                "verify_rejected", f"验收不过：{why}", why=str(why or "")[:120]
            )

        # 由头在**真的发出去**这一刻才消费。前面任何一步失败都不算——
        # 一次模型抽风不该让这个话题冷掉 7 天。
        #
        # 拆段与间隔不在这里猜：交给该 Bot 在 AstrBot 里的「分段回复」设置。
        # 没开分段的 Bot：多段合并为整条发；开了的：按它的拆分法与间隔逐段发。
        segments, waits = pacing.plan_segments(
            parts, umo, self.context,
            allow_burst=bool(getattr(self.cfg, "allow_burst", False)),
        )
        if not segments:
            return _gate_blocked(self, "no_segments", "拆段规划为空")
        # 长段按句末切开，而不是整条拒发（v4.0.0）。
        # 放在验收之前：验收对超长是「整条不发」，而超长恰恰是她这次话多、
        # 有话想说的样子。切完内容一个字都不删；切不开的（单句就超限）
        # 原样交给下面拒发——宁可丢，也不把句子拦腰截断凑长度。
        segments, waits = _split_oversize_segments(
            segments, waits, int(getattr(self.cfg, "max_message_length", 0) or 0)
        )
        # Respect the platform segmentation plan; never merge or reshape generated text.
        # Validate the complete draft while preserving every generated segment.
        _recent = [e.get("text", "") for e in self.state.recent_proactive(bid, uid, self._time())]
        _called = str(self._last_persona.get(bid, "") or "")
        _sp_priv = _species_safe(self, bid)
        bad_seg, seg_why = self._verify_all_segments(
            segments, recent=_recent, called=_called, species=_sp_priv,
            max_length=int(getattr(self.cfg, "max_message_length", 0) or 0),
            peer_context=u.get("conversation") or (),
            peer_context_kind="private",
            now=self._time(),
        )
        if seg_why and not bad_seg:
            bad_seg = "[empty segment]"
        if bad_seg:
            _seg_code = "too_long" if _too_long_text(seg_why) else "segment_rejected"
            _seg_actual = max([len(str(_s or "")) for _s in (segments or [])] or [0])
            if await _remedy(
                _seg_code, seg_why, actual=_seg_actual,
                limit=int(getattr(self.cfg, "max_message_length", 0) or 0),
            ):
                continue
            self._m["last_failure"] = f"[{bid}] 后续段验收不过：{seg_why}"
            self._m["last_rejected"] = str(bad_seg)[:200]
            self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
            self._m["rule_total"] = int(self._m.get("rule_total", 0)) + 1
            if throttle.allow("verify.rejected", window=1800.0):
                logger.info(
                    f"[proactive_social][{bid}] 后续段验收不过，未发送：{seg_why}｜"
                    f"原文：{str(bad_seg)[:120]!r}" + throttle.summary("verify.rejected")
                )
            u["last_rejected"] = seg_why
            self.state.mark_dirty()
            # 这条由头这次是「她驾驭不了这句话」，得记一次失败——否则 `defer_cue()`
            # 对普通由头是空操作，下一轮会被重新挑中，每轮复发。
            fail_anchor()
            defer_cue()
            return _gate_blocked(self, 
                "segment_rejected", f"后续段验收不过：{seg_why}", why=str(seg_why or "")[:120]
            )

        # ── 发送前四道闸（v2.1.4）────────────────────────────────
        # 位置：拆段与验收都过了、配额还没占。放在更早会拿半截正文判（拆段前
        # parts 与最终发出的 segments 可能不是同一份），放在发送之后就没有意义。
        # 拦下不消费由头：这几道说的是「这一条不能这么发」，不是「这件事不值得说」，
        # 与 verify 失败（她驾驭不了这句话）要分开算。
        _gate_text = "\n".join(str(s or "") for s in segments)
        _gate_inflight: List[Dict[str, Any]] = []
        _gate_now = now
        try:
            _gate_now = self._time()
            for _row in self.state.recent_proactive(bid, uid, _gate_now):
                if not isinstance(_row, dict):
                    continue
                _ts = _num(_row.get("ts", 0) or 0)
                if _ts and 0 <= _gate_now - _ts <= 1800.0:
                    # social 没有投递回执账本：最近发出去的主动消息就是「可能还在路上」
                    # 的那批（发送成功即算 accepted），这里按 accepted 喂给闸。
                    _gate_inflight.append(
                        {"state": "accepted", "text": str(_row.get("text") or ""), "ts": _ts}
                    )
        except Exception as exc:
            logger.warning(f"[proactive_social] 在途消息收集失败，停止发送: {exc}")
            return _gate_blocked(self, "duplicate_gate_unavailable", "无法确认是否会重复发送")
        if not _cards:
            try:
                _cards = await SocialEngine._evidence_cards(self, bid, uid=uid, at=now)
            except Exception as exc:
                logger.debug(f"[proactive_social] 最终事实闸取卡失败（按空卡核验）: {exc}")
                _cards = []
        # v3.0.6：过期卡只当背景，不能当证据。证据闸与「她声称做过、
        # 但没有出处的事」的核对都只认未过期的卡——否则模型引用一句
        # 上回对话里的旧事，就能让编出来的细节混过去。
        _cards_live = [
            _c
            for _c in _cards
            if not (isinstance(_c, dict) and _c.get("background"))
        ]
        _gate_code, _gate_detail = "", ""
        try:
            _gate_code, _gate_detail = SocialEngine._pre_send_gate(
                self,
                _gate_text,
                inflight=_gate_inflight,
                plan=getattr(decision, "plan", None) if decision is not None else None,
                cards=_cards_live,
                at=_gate_now,
            )
        except Exception as exc:
            logger.warning(f"[proactive_social] 发前闸判定失败，停止发送: {exc}")
            _gate_code, _gate_detail = "send_gate_unavailable", "发送安全检查暂时不可用"
        if _gate_code:
            _gate_cn = {
                "refusal_detected": "这条是模型/平台的拒答话术，不是她的话，不发",
                "duplicate_inflight": "和在途未确认的那条太像，可能重复，不发",
                "evidence_missing": "这条引用了证据卡里没有的事（编的），不发",
            }.get(_gate_code, "发送前闸拦下")
            self.log(f"发前闸拦下：{_gate_code}（{_gate_detail}）")
            if _gate_code in ("evidence_missing", "duplicate_inflight", "refusal_detected"):
                if await _remedy(_gate_code, str(_gate_detail or "")):
                    continue
            return _gate_blocked(self, _gate_code, _gate_cn, detail=str(_gate_detail or "")[:120])
        missing_activity = private_turn.unsupported_activity(
            _gate_text, private_turn.event_facts(_cards_live, reason_meta),
        )
        if missing_activity:
            if await _remedy("unsupported_activity", str(missing_activity or "")):
                continue
            fail_anchor()
            defer_cue()
            return _gate_blocked(self, "unsupported_activity", "正文声称做过一件没有出处的事，不发",
                                 detail=missing_activity[:100])
        break

    live_user = SocialEngine._live_private_user(self, bid, uid)
    if (live_user is None or str(live_user.get("umo") or "") != umo
            or SocialEngine._record_persona(self, bid, uid, live_user) != persona_at_start
            or private_turn.peer_revision(live_user) != peer_revision):
        return _gate_blocked(self, "peer_just_replied", "对话已有新消息或会话已变化，不发送旧草稿")
    route_code, route_text = SocialEngine._route_reason(self, bid, uid, live_user)
    if route_code:
        return _gate_blocked(self, route_code, route_text)
    if allow_veto and waiting_for_peer and private_turn.reply_without_turn(_gate_text):
        return _gate_blocked(
            self, "awaiting_user", "上一条主动消息仍待回应，本轮草稿呈现为回答不存在的提问"
        )
    # ── v2.1.5 发信链路三件：熔断 → 收口 → 预算 ─────────────
    # 都放在配额之前：它们拦的是「这一轮根本不该占用发送额度」的情况，
    # 先占配额再退，会把这一小时的名额白白烧掉。
    _plat_open, _plat_text = SocialEngine._platform_circuit(self, _gate_now)
    if _plat_open:
        return _gate_blocked(
            self, "platform_circuit", _plat_text, detail=str(_plat_text or "")[:120]
        )
    _rhythm_code, _rhythm_text = SocialEngine._rhythm_gate(self, bid, uid, now=_gate_now)
    if _rhythm_code:
        _gate_note(self, _rhythm_code, _rhythm_text, uid=str(uid or "")[:64])
        return False, _rhythm_text
    _budget_full, _budget_text = SocialEngine._budget_gate(self, bid, uid, now=_gate_now)
    if _budget_full:
        return _gate_blocked(
            self, "delivery_budget_full", _budget_text, detail=str(_budget_text or "")[:120]
        )
    # 配额在**发送之前**占掉，且与发送之间不留 await（见 `_hourly_reserve`）。
    # 上面那道早退只是省一次 LLM，真正的闸门在这里。
    # v2.1.7：名单用户要同时占角色窗口和 TA 的按人窗口，所以只在真有按人额度时
    # 传 uid；普通路径保持单参调用——既有测试桩把 `_hourly_reserve` 绑成一参
    # lambda，没必要为了一个用不到的层去改它们的形状。
    if _sc_hour_cap > 0:
        _hour_reserved = self._hourly_reserve(bid, uid, special_care=True)
    else:
        _hour_reserved = self._hourly_reserve(bid)
    if not _hour_reserved:
        return _gate_blocked(self, 
            "hourly_reserve_exhausted",
            "这一小时已经发够了，先歇着（念头保留，下一轮继续）",
        )
    _send_res = await self._send_with_retry(umo, segments[0], bid)
    sent_ok, err, peer_unreachable = _send_res
    if not sent_ok:
        if _sc_hour_cap > 0:
            self._hourly_refund(bid, uid, special_care=True)
        else:
            self._hourly_refund(bid)
        if _is_local_skip(_send_res):
            # 本地主动跳过（安静时段/按人冷却/坏 umo/平台熔断）：这次根本就没试，
            # 不是「TA 收不到」。所以投递账本、发送失败退避、giveup、last_failed
            # 一律不记——那几笔账的语义都是「这个人/这个平台出问题了」，照记会让
            # 一个健康的人在安静时段过后背着「发不出去」的账，平台恢复了她反而
            # 不再找他。
            #
            # 念头也**不**推 retry_at：`_defer_cue_only` 会把 cue 的 retry 往后推
            # 6 小时（CUE_RETRY_DELAY_SECONDS），而安静时段/按人冷却几十分钟就过去
            # 了，推 6 小时等于把一条马上能发的念头压死。下一轮心跳自然会再走到
            # 这里，代价只是一次 LLM——比压死念头便宜。
            if throttle.allow(f"send.local_skip.{bid or '-'}"):
                logger.debug(
                    f"[proactive_social] 本轮不发送（本地闸，不算失败）：{err}"
                    + throttle.summary(f"send.local_skip.{bid or '-'}")
                )
            return _gate_blocked(self, 
                "send_local_skip",
                f"这一轮没发（{err}），念头保留",
                err=str(err or "")[:120],
            )
        # 投递账本：失败也要记。平台明确拒发=确定没出去（not_sent）；
        # 其余（超时/未知）按 unknown——可能已经送到，不能当成没发。
        _delivery_state = "unknown"
        try:
            _ob = _opt_module("outbound")
            if _ob is not None:
                _cls = _ob.classify_send_error(str(err or ""))
                _delivery_state = str((_cls or {}).get("state") or "unknown")
            elif peer_unreachable:
                _delivery_state = "not_sent"
        except Exception as exc:
            _log_suppressed("delivery_classify", exc, bid=bid, uid=uid)
            _delivery_state = "unknown"
        SocialEngine._delivery_record(self, bid, uid, _delivery_state)
        # 发送失败是可以重试的（换一轮心跳、换个时间再来），但不该拿掉这件事
        # 本身——所以推的是 retry_at，寿命 expire_at 不动。
        self._defer_cue_only(u, reason_meta)
        # 「目标已经不存在了」（非好友 / 已被移出群聊）：这不是「他不回话」，
        # 是**他压根收不到**。所以既不记 giveup（那账只由「对方先开口」解除，
        # 而这个人永远不会先开口），也不记发送失败退避（那只会让健康的人在
        # 下一次心跳前多等一会儿）——直接永久隔离，见下面。
        permanent_dead = peer_unreachable and self._is_permanent_dead_error(err)
        platform_side = self._platform_problem(err or "")
        # P2-03：**平台侧失败也要落冷却**。原来这里写成
        # `if not (permanent_dead or platform_side): _mark_send_failed(...)`，
        # 于是 platform_side=True 时整个调用被跳过——「未找到匹配的会话平台」这类
        # 不会自愈的失败没有任何冷却，下一轮心跳照样花一次完整 LLM 再撞同一面墙
        # （线上同一 uid 15.7 小时 46 次）。平台侧由 `_mark_send_failed` 自己按
        # 30 分钟 → ×4 → 12 小时封顶升档；永久死目标直接走下面的 block_send。
        if not permanent_dead:
            self._mark_send_failed(u, platform_side=platform_side, reason=err or "")
        # 平台侧的问题（适配器没就绪/不支持主动消息/抖动）与「他」无关：
        # 无条件计 giveup 时，两次这样的失败就把**低档**用户写 `quiesced_at`，
        # 而它只由「对方先开口」解除 —— 平台恢复后她再也不主动找这个人。
        # 永久死目标同理不计：下面会把 giveup/quiesced 一并清掉。
        if not (permanent_dead or platform_side):
            self._note_giveup(u, bid, self._time())
        self._m["last_failed"] = self._time()
        self._m["last_failure"] = f"[{bid}] 发送失败：{(err or '原因未知')[:70]}"
        # 只在平台明确说「这个人发不了」（非好友/已注销）时才隔离。平台没就绪、
        # 不支持主动消息、结果未知这些都不是他的错，隔离只会让一个健康的人
        # 凭空消失 24 小时，而且被当成「TA 不想理我」写进关系账本。
        #
        # 「请添加对方为好友」是**永久**的：好友删了不会自己回来，24h 隔离
        # 只是让下一轮心跳再写一遍完整 LLM、再撞一次同一面墙（线上就是这样
        # 把每轮的「尝试配额」吃光的）。用户原话：
        # 「关于报错 出现 请添加对方为好友/你已被移除群聊的报错就该对目标永久丢弃」。
        # 永久隔离**不删状态**——对方哪天回来发消息，`observe` 会清掉它，
        # 认识多久、聊过多少一分不丢。
        if peer_unreachable:
            if permanent_dead:
                self.state.block_send(
                    bid, uid, self._time() + _PERMANENT_DEAD_SECONDS, err
                )
                if throttle.allow(f"send.dead.{bid}.{uid}"):
                    logger.warning(
                        f"[proactive_social] {uid}（bid={bid}, umo={umo}）平台报告"
                        f"目标已不存在（非好友/已被移出群聊），**永久丢弃**"
                        f"（对方先说话才恢复）：{err}"
                        + throttle.summary(f"send.dead.{bid}.{uid}")
                    )
                # 永久目标不进「连着发不出去」的 giveup 账：那账是给
                # 「一直不回话的人」的，而这个人压根收不到。
                u["giveup_count"] = 0
                u["quiesced_at"] = 0.0
                self.state.mark_dirty()
                return _gate_blocked(self, 
                    "peer_gone_permanent",
                    f"目标已不存在（非好友/已被移出群聊），已永久丢弃：{err}",
                    err=str(err or "")[:120],
                )
            self.state.block_send(
                bid, uid, self._time() + SEND_BLOCK_HOURS * 3600.0, err
            )
            if throttle.allow(f"send.blocked.{bid}.{uid}"):
                logger.warning(
                    f"[proactive_social] {uid}（bid={bid}, umo={umo}）平台报告发不到这个人，"
                    f"隔离 {SEND_BLOCK_HOURS}h：{err}" + throttle.summary(f"send.blocked.{bid}.{uid}")
                )
        elif self._platform_problem(err) and throttle.allow(f"send.platform.{bid}"):
            logger.warning(
                f"[proactive_social] {uid} 发送失败但原因在平台侧（不隔离该用户）：{err}"
                + throttle.summary(f"send.platform.{bid}")
            )
        return _gate_blocked(self, 
            "send_failed", f"消息写好了但发送失败：{err}", err=str(err or "")[:120]
        )

    sent_ts = self._time()
    # P2-13：发送已经成功，后面的记账再出事也不能把「已送达」变成「发送失败」。
    # 原来这一整段裸奔，任何一步抛异常都会冒到 speak() 的 `except BaseException`，
    # 那里按「没发出去」退额度、写 last_failed —— 用户收到消息，插件却以为没发。
    # 记账失败只告警（限流），返回值仍是「发成功」。
    try:
        msg_type = reason_meta.get("msg_type") if reason_meta else None
        category = str((reason_meta or {}).get("category") or "")
        # 投递账本：这条发出去了。收口/预算/熔断三件都靠它判断「上一轮到底到没到」。
        SocialEngine._delivery_record(self, bid, uid, "delivered", sent_ts)
        # v3.0.8：这条真发出去了，上一轮的基础设施保留可以撤了。
        try:
            self.state.clear_infra_hold(u)
        except Exception as exc:
            logger.debug(f"[proactive_social] 基础设施保留清除失败: {exc}")
        # 「你有多长时间没回我」——记下来，写进运行指标，主人一眼能看到
        try:
            u["reply_gap_hours"] = round(
                max(0.0, sent_ts - _num(u.get("last_seen", 0) or 0)) / 3600.0, 1
            )
        except (TypeError, ValueError) as exc:
            _log_suppressed("reply_gap_hours", exc, bid=bid, uid=uid)
        _a = (reason_meta or {}).get("anchor")
        if isinstance(_a, dict) and _a.get("about"):
            anchor_mod.consume(u, str(_a.get("about")), sent_ts)
        # 配额已经在发送前占掉了（见上面的 `_hourly_reserve`），这里不再记一次。
        self._m["last_sent"] = sent_ts
        self._m["sent_total"] = int(self._m.get("sent_total", 0)) + 1
        # 本次运行单独记一条：`sent_total` 跨重启累计，面板上光看它分不清
        # 「这台机器刚发了 900 条」和「历史上发过 900 条、今天一条没发」。
        self._m["sent_run"] = int(self._m.get("sent_run", 0)) + 1
        # v4.1.0：真发出去也留一条，和「进候选 / 被拦 / 模型否决」串成完整链路。
        # 这是唯一能回答「她刚刚是不是真的说了」的地方——日志默认是关的。
        try:
            _meta_sent = reason_meta if isinstance(reason_meta, dict) else {}
            SocialEngine._intent_trace(
                self, "sent",
                code=str(category or ""),
                text=(segments[0] if segments else ""),
                intent=str(_meta_sent.get("about") or "") or str(reason or ""),
                category=str(category or ""),
            )
        except Exception as exc:
            _log_suppressed("intent_trace_sent", exc, bid=bid, uid=uid)
        # 她在这条里又许了新诺？记下来，到点她会自己兑现
        promise = str(getattr(decision, "promise", "") or "")
        if promise:
            self.state.note_promise(u, promise, sent_ts)
            # v2.1.6：承诺里说了时间（「下周三」）就按那个时刻到期，否则保持 20 小时
            self._note_promise_deadline(u, promise, sent_ts)
        if category == "promise":
            # 这件已经做了，别再提醒自己
            _done_about = str((reason_meta or {}).get("about") or "").strip()
            kept = [
                i for i in promise_entries(u)
                if str(i.get("about", "")).strip() != _done_about
            ]
            u["promises"] = kept
            # 兑现了 → 落一条长期记忆。中间层不再管它，但这件事真的发生过。
            if _done_about:
                self._remember_open_closed(
                    umo, uid, _done_about, segments[0], kind="promise", bid=bid
                )
        # 问候与收场本来就不要求对方回：它们不进「等一句回话」的计时器，
        # 否则「从来没回过早安」会被当成「连着被冷落」，念头天花板永久压死，
        # 而衰减的锚点（last_sent）又每天被问候刷新，永远等不到。
        _sent_about = str((reason_meta or {}).get("about") or "")
        if not _sent_about:
            _a = (reason_meta or {}).get("anchor")
            if isinstance(_a, dict):
                _sent_about = str(_a.get("about") or "")
        self.state.record_outgoing(
            bid, uid, segments[0], msg_type,
            about=_sent_about,
            expect_reply=category not in ("greet", "closer"),
            why=self._why_now(bid, u, category, reason, reason_meta, sent_ts),
            store_text=self.cfg.store_message_text,
        )
        # 记忆联动：把这条主动消息写回记忆库（后台任务，失败不影响主链路）。
        # 带上由头：将来按由头检索时，它就是「这件事她开过口」的证据。
        self._remember_proactive(
            umo, uid, segments[0], sent_ts, about=_sent_about, bid=bid
        )
        # 会话历史：主动消息不经过 respond，框架不会自己记；补一条 assistant 条目
        self._persist_proactive_to_history(bid, uid, umo, segments[0])
        # 发成功了，之前那次失败就不再约束他（四个字段一起清，见 `_clear_send_failure`）
        SocialEngine._clear_send_failure(u)
        # 发成了 → 不再是「连着发不出去」
        u["giveup_count"] = 0
        u["quiesced_at"] = 0.0
        if category in ("probe", "presence", "continue"):
            # 记的是「这次追问发出去的时刻」。thread_reason 用它判断：
            # **追过一次之后对方有没有说过新话**——说过就是新断点，可以说；
            # 没说就还是那个断点，不再追第二遍。
            #
            # 以前记的是断点时间戳并拿它跟 last_said 比相等，而 last_said 每次都
            # 会被她自己这条消息推进，等式第二次就必然不成立，守卫等于没有。
            # 真实表现：一个每小时回一句的用户，7 天被追问 44 次。
            #
            # continue 走同一笔账：一段沉默只接一次话，接完等对方开口才算新的一段。
            u["thread_asked_at"] = sent_ts
            # v4.3.9：连问次数。awaiting_reply 用它做上限——问满 AWAY_MAX_ASKS 次
            # 对方仍没开口，就不再永久静音，交给间隔/上限/静默这几道闸管节奏。
            u["thread_asked_count"] = int(u.get("thread_asked_count") or 0) + 1
            u["thread_for"] = thread_anchor
            u["thread_at"] = sent_ts
        elif category == "loop":
            # 问过这一件就不再挂着，否则每次心跳都会把它捡回来问一遍；
            # 其余几件留着——一次只问一件，不是把整叠清空
            self._drop_loop(u, str((reason_meta or {}).get("about") or ""))
            u["loop_at"] = sent_ts
            # 追问回执：**只在这里写**（上面发送失败的分支已经 return）。没送到
            # 不能算「问过了」，否则 48 小时内对方没回音时会被当成「复核」而不是
            # 「第一次问」，语气与预期全错。
            try:
                mark_followup_sent(u, str((reason_meta or {}).get("about") or ""), sent_ts)
            except Exception as e:
                self.log(f"记追问回执失败（忽略）: {e}")
        elif (category == "cue"
              or str((_a or {}).get("kind") or "") == anchors.KIND_CUE):
            # 时间锚点被当成由头说出口了：消费掉它，别让「你们说好的：…」在提示词里
            # 挂到 36 小时寿命结束。问候/收场不会走到这里（它们的 meta 没有这条由头），
            # 所以「一句早安把『TA 说明天面试』吃掉」那条老问题不会回来。
            u["cue"] = ""
            u["cue_due"] = 0.0
            u["cue_expire_at"] = 0.0
            u["cue_retry_at"] = 0.0
            u["cue_tries"] = 0
        elif category == "closer":
            u["closer_for"] = self._closer_marker(u, sent_ts)
            u["closer_at"] = sent_ts
        elif category == "greet":
            # 今天这个窗口已经问候过：记下日期与种类，同一窗口不再发第二遍
            u["greet_kind"] = str((reason_meta or {}).get("kind") or "")
            u["greet_day"] = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
            u["greet_at"] = sent_ts
            # 问候本来就是「不用回」的话（晚安没人理很正常）：预先记成已收场，
            # 别让收场路径 8 小时后给一句没被回的早安补「没事 我就是随口一说」。
            # 与 closer 分支走同一个标记助手，免得写成 sent_ts 与 last_sent 不等值，
            # 让 closer_reason 的等值守卫失效（等于预告收场没生效）。
            u["closer_for"] = self._closer_marker(u, sent_ts)
        # 兄弟 bot 的防刷屏账（v1.28.16）：**真的发成功了**才记，失败/被否决不占额度。
        # 记完 `bot_peer_block_reason` 下次就能算出 6 小时/每天一条两道闸。
        if is_bot_peer:
            try:
                _peer_day = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
            except Exception as exc:
                # 日期取不出来就只记「多久前」，日上限这条失效（6 小时闸仍在）。
                _log_suppressed("peer_day", exc, bid=bid, uid=uid)
                _peer_day = ""
            note_bot_peer_sent(u, sent_ts, _peer_day)
        # 特别关心（v1.28.17）：记今天找过 TA 几次（日上限用），顺手把标记落盘。
        if _sc:
            _sc_day = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
            if str(u.get("special_care_sent_day", "") or "") == _sc_day:
                try:
                    u["special_care_sent_count"] = (
                        int(_num(u.get("special_care_sent_count", 0) or 0)) + 1
                    )
                except (TypeError, ValueError):
                    u["special_care_sent_count"] = 1
            else:
                u["special_care_sent_day"] = _sc_day
                u["special_care_sent_count"] = 1
            u["special_care"] = True
            if not u.get("special_care_source"):
                u["special_care_source"] = "manual"
        bot = self.state.bot(bid)
        bot["last_global_send"] = sent_ts
        # v2.2.52：让其它角色看到「刚有人主动开口过」，全局错峰令牌
        # v3.0.0：连发送者一起记，全局闸才能区分「同账号」与「别的角色」
        self.state.note_any_bot_proactive(
            sent_ts,
            bid=bid,
            uid=uid,
            platform=SocialEngine._account_platform(self, bid),
        )
        SocialEngine._note_cross_role_release(self, bid, uid, sent_ts)
        await self._persist_state()
    except Exception as _acct_exc:
        if throttle.allow(f"speak.account.{bid}"):
            logger.warning(
                f"[proactive_social] 发送成功但记账失败（消息已送达，不回退额度）: {_acct_exc}"
                + throttle.summary(f"speak.account.{bid}")
            )
    self.signals.note_proactive(uid, sent_ts, bid, text=segments[0])
    # 社交运行时：进入等待状态，由定时 tick 推进发送后/未回微行为。
    mind_integration.post_send(self, bid, uid, u, segments, sent_ts)
    if len(segments) > 1:
        self._schedule_burst(bid, uid, segments[1:], waits, sent_ts)
        veto_note = f"\n（按这个 Bot 的分段设置，稍后还会补 {len(segments) - 1} 条）"
    self._last_llm_error.pop(bid, None)
    return True, (
        f"已主动联系 {uid}（类型={msg_type}，念头={urge:.2f}）：\n{segments[0]}{veto_note}"
    )
