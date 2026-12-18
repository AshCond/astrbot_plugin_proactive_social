"""ASO 群聊读空气、群观察与预算接线。

从 social/engine.py 提取；SocialEngine 上的同名方法保留为转发入口。
只改变代码组织，不改变群心流、读空气或小时预算规则。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from astrbot.api import logger

from . import group_air, groupflow
from .engine import (
    FLOW_DROWSY_ACTIVITY_MIN,
    FLOW_DROWSY_GAP_SECONDS,
    FLOW_UTTER_DONE_SECONDS,
    _num,
    _person_flow_state,
    _platform_skipped,
    _snooze_left_seconds,
    SocialEngine,
)
from .sanitize import sanitize_incoming


async def _observe_group(self, event: Any, msg: str) -> None:
    """观察一条群消息：进参考库、刷 last_seen；如果心流窗口开着且值得接，派一个后台任务去接。

    心流、破冰、参考库只要有一个开着就需要 last_seen/umo，所以只要不是全关就记录。
    """
    if not (
        self.cfg.group_flow_enabled
        or self.cfg.group_icebreak_enabled
        or self.cfg.group_ref_lib_enabled
        or self.cfg.group_silence_followup_enabled
        or getattr(self.cfg, "group_air_enabled", True)
    ):
        return
    # 群消息同样可能带框架块（进了群参考库就会一直被当「这个群怎么说话」的样本）
    msg = sanitize_incoming(msg)
    bid = self._get_bot_id(event)
    gid = self._get_group_id(event)
    if not bid or not gid:
        return
    # 本账号真实处理到了群消息 → 它是个真实 bot。记下来供 _sibling_bots 识别
    # （只混群、从不私聊的兄弟也会出现在顶层 bots 之外，靠这个名单补上）。
    try:
        self.state.note_bot_id(bid)
    except Exception:
        pass
    uid = self._get_sender_id(event)
    # bot 自己的群发言不进参考库（不学自己）；主链路回复另走 note_spoken 开窗
    is_bot = bool(uid) and uid == bid
    # 兄弟 bot（同一账本里见过的其它 bot）：也不是真人。它们的消息不进风格库、
    # 不触发心流——不然多 bot 同群时，一个 bot 说话，另一个 bot 把它当群友接一句，
    # 串台就是从这儿开始的。
    is_sibling = bool(uid) and uid in self._sibling_bots(bid)
    umo = ""
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
    except Exception:
        pass
    if _platform_skipped(umo):
        return
    group_name = ""
    try:
        group_name = str(getattr(event, "get_group_name", lambda: "")() or "")
    except Exception:
        group_name = ""
    sender_name = ""
    try:
        sender_name = str(event.get_sender_name() or "")
    except Exception:
        sender_name = ""

    store_text = self.cfg.group_ref_lib_enabled and self.cfg.group_store_message_text
    now = self._time()
    g = self.state.record_group_message(
        bid, gid, umo, group_name, sender_name, msg, is_bot or is_sibling, now,
        store_text=store_text and not is_sibling, sample_cap=self.cfg.group_ref_sample_size,
        # 只有「我自己」不算别人开口；兄弟 bot 说话要刷 last_human_at。
        is_self=is_bot,
    )
    # 群活跃度（v1.28.16）：只数**真人**发言。放在下面所有早退之前——活跃度
    # 要在任何时候都跟得上，否则「心流窗口刚打开时」永远没有历史、分数恒 0，
    # 这道抑制会把所有群都按「刚安静下来」处理。
    if not is_bot and not is_sibling:
        self._note_group_activity(bid, gid, now)
    # 有人 @ 了 bot 且心流窗口开着：算「接住了我刚插的话」，把连着插没人理的计数清零，
    # 允许继续接。不是 @ 的普通群聊不算接话（避免一有人说话就当受欢迎继续无脑插）。
    # P3-08：原来下面 `_mentions_bot` 和心流分支的 `_at_targets` 各解析一次
    # 消息链，同一条群消息解析两遍。这里算一次共用，两处结果还必然一致——
    # 分开算时一旦 at_targets 对分段消息的解析有细微差别，就会出现「算 @ 了
    # 本 bot、却又当作没 @」的自相矛盾。
    _at_ids = self._at_targets(event) if (not is_bot and not is_sibling) else []
    if (
        not is_bot
        and not is_sibling
        and bool(bid)
        and str(bid) in _at_ids
        and _num(g.get("flow_open_until", 0) or 0) > now
    ):
        self.state.note_flow_pickup(bid, gid)
    # v4.4.0：群心流/插话交给 group_air 的事件唤醒机制（AngelHeart 式：
    # 这里只记录消息与参考库，接不接由 main 的群读空气处理器判定，接就交给
    # AstrBot 正常回复链路生成，不再由插件写台词发送）。
    if getattr(self.cfg, "group_air_enabled", True):
        return
    # 临时免打扰期间不派旧版心流接话（消息照常记录，恢复后不受影响）。
    if _snooze_left_seconds(self, now) > 0:
        return
    # 心流：窗口开着、不是 bot（自己和兄弟都算）发的、**没有任何 @**、预筛过了，
    # 才去试着接一句。
    #
    # 「无艾特接话」的字面意思就是接没人点名的话：
    # - 消息 @ 了别人（哪怕不是本 bot）→ 那是对着某个具体的人说的，不掺和；
    # - 消息 @ 了本 bot → 主链路会正经回它，心流再插一句就是同一个人连说两遍；
    # - 多 bot 同群时，@ 还常常是「另一台 bot 在跟它说话」的信号，接了就串台。
    if not self.cfg.group_flow_enabled or is_bot or is_sibling:
        return
    if _at_ids:
        return
    # v3.1.0：记下这一波谁在说、说到哪了。只服务「对方说完没有」这一个判断，
    # 与 record_group_message（整群活跃度/参考库，含 bot 自己）分开。
    try:
        self.state.note_flow_turn(
            bid, gid, sender_name, msg, now,
            store_text=bool(self.cfg.group_store_message_text),
        )
    except Exception:
        pass
    if _num(g.get("flow_open_until", 0) or 0) <= now:
        return
    if not groupflow.flow_prefilter(msg, is_command=False):
        return
    is_quiet, asleep = _person_flow_state(self, bid, now)
    # v2.1.8：睡着不再直接拦（用户原话「谁说不能迷迷糊糊的」），但同一个群
    # 30 分钟只许接一条——否则活跃群里她会半梦半醒连刷。清醒后这条记录
    # 不影响正常接话（与 flow_last_reply_at 分开记）。
    if asleep and not self._flow_drowsy_gap_ok(g, now):
        self.log(f"群 {gid} 心流本轮不接：迷糊着，离上一条 drowsy 不到 {int(FLOW_DROWSY_GAP_SECONDS // 60)} 分钟")
        return
    # 上一波「插了没人理」的账要能随时间作废，否则这个群会被**永久**钉在退出阈值上：
    # 计数只由「新开窗」或「被 @」清零，而不再插话就永远不会新开窗。
    # 放在这里而不是闸门里 —— `flow_should_consider` 是纯函数，改状态得留在状态层。
    self.state.forgive_stale_flow_ignored(bid, gid, now)
    # 语境：她要看这个群**现在在干什么**，而不是只盯着这一条消息。
    # 近几条真人发言（去掉她自己）用来判断「是不是两个人在对聊」；本条消息开头
    # 如果叫了某个群友的名字，那它就是在叫那个人。S3（v1.28.0）：这两件事不再
    # 硬拦，而是写成 `context_note` 放进提示词交给模型判断——用户原话
    # 「不是必须，但是能不能插嘴看模型」。
    speakers = [
        str(s.get("name", "") or "").strip()
        for s in (g.get("samples") or [])
        if not s.get("self") and str(s.get("name", "") or "").strip()
    ]
    addressed = groupflow.addressed_to(msg, speakers)
    # v2.2.1：这句话开头如果叫了某个群友的名字，那它是在叫**那个人**，不是在叫她。
    # 以前这里只把这件事写成提示词里的一句「最后一句像是说给 X 的」，模型照样
    # 把它当提问接过去，群里就出现「别人没叫她，她却像被叫了一样」的插话
    # （用户原话：「别人没叫他搞得好像别人叫他了一样」）。
    # `speakers` 是从 samples 里剔掉她自己之后取的名字，所以 addressed 非空
    # 就一定是别人，不可能是她的名字——这里硬拦是安全的。
    if addressed:
        self.log(f"群 {gid} 心流本轮不接：这句话在叫 {addressed}，不是在叫她")
        return
    context_note = groupflow.flow_context_note(speakers, addressed)
    # v3.1.0：先看「对方这一句说完没有」——独立记录 + 8 秒短窗口，与 30 分钟的
    # alive 不是一回事（alive 只说上次接话的对象还在活跃窗口）。没说完不是
    # 「不接」：先挂起，排一次短延迟复查，别把这句话咽掉。
    try:
        _utter = self.state.flow_utter(bid, gid, now)
    except Exception:
        _utter = {}
    _fmode, _fmode_why = self._flow_mode(bid, gid, now)
    try:
        self.state.note_flow_mode(bid, gid, _fmode, now)
    except Exception:
        pass
    if (
        isinstance(_utter, dict)
        and bool(_utter.get("known", True))
        and not bool(_utter.get("done"))
    ):
        _wait_why = str(_utter.get("reason") or "对方好像还没说完")
        self.log(f"群 {gid} 心流本轮等一等（{_fmode}）：{_wait_why}")
        try:
            self.state.note_flow_skip(bid, gid, now, "还没说完：" + _wait_why)
        except Exception:
            pass
        try:
            _uage = float(_utter.get("age", 0.0) or 0.0)
        except (TypeError, ValueError):
            _uage = 0.0
        self._schedule_flow_recheck(
            bid, gid, max(1.0, FLOW_UTTER_DONE_SECONDS - _uage)
        )
        return
    if _fmode == "flow_thread":
        self.log(f"群 {gid} 心流本轮按接力判：{_fmode_why}")
    ok, why = groupflow.flow_should_consider(
        g, now,
        max_replies=self.cfg.flow_max_replies_per_window,
        min_gap_seconds=self.cfg.flow_min_gap_seconds,
        hourly_cap=self.cfg.flow_hourly_cap,
        hour_count=self.state.flow_hour_count(g, now),
        ignored_exit=self.cfg.flow_ignored_exit,
        is_quiet=is_quiet,
        asleep=asleep,
        interject_enabled=self.cfg.group_interject_others,
        context_note=context_note,
        # 别人对聊时，刚插过话就先缓一缓：至少是这个 Bot 自己的最小间隔，
        # 并且不短于 3 分钟——上一句刚落就再扎进两个人的对话里最招人烦。
        interject_gap_seconds=max(self.cfg.flow_min_gap_seconds, 180),
        # 同上：尝试也要节流，别让每条群消息都重打一次 LLM。
        attempt_gap_seconds=self._flow_attempt_gap(),
        # v1.28.16：群活跃度只做抑制（低于门槛就不硬接），不因高分放行任何东西。
        # v2.1.8：睡着时门槛抬到 0.6——迷糊着判断力差，群里不够热闹就别硬接。
        activity=self._group_activity(bid, gid, now),
        activity_min=FLOW_DROWSY_ACTIVITY_MIN if asleep else 0.0,
    )
    if not ok:
        self.log(f"群 {gid} 心流本轮不接：{why}")
        return
    if context_note:
        # 日志要能区分「两人对聊但交给模型判断」与「配置关闭不插话」——
        # 后者在 `why` 那条日志里已经写明了。
        self.log(f"群 {gid} 心流：{context_note}；交给模型判断要不要插")
    # 同一个群已有一条接话在生成中：先挣着。不然这条会抢在上一条落账前
    # 过闸（计数只在 note_flow_reply 里才 +1），两条同时发出就派了 min_gap。
    # 检查与标记都在同一个事件循环步里、create_task 前无 await → 原子。
    if (bid, gid) in self._flow_inflight:
        self.log(f"群 {gid} 心流本轮不接：上一条还在生成中")
        return
    self._flow_inflight.add((bid, gid))
    # 后台任务：不阻塞观察链路；生成前会再校一次闸
    task = asyncio.create_task(self._flow_reply(bid, gid, now))
    self._bg_tasks.add(task)
    task.add_done_callback(self._bg_tasks.discard)


async def group_air_turn(self, event: Any) -> bool:
    """v4.4.0：群聊读空气 + 插话。由 main 的群消息处理器调用。"""
    if not getattr(self.cfg, "group_air_enabled", True):
        return False
    # 临时免打扰期间不自动接话（普通回复仍由框架主链路处理）。
    if _snooze_left_seconds(self) > 0:
        return False
    try:
        return await group_air.maybe_interject(self, event)
    except Exception as exc:
        logger.debug(f"[proactive_social] 群读空气处理失败: {exc}")
        return False


def _special_care_hour_cap(
    self, bid: str, uid: str, special_care: Optional[bool] = None
) -> int:
    """这个人的「一小时最多找 TA 几次」额度；0 = 不是名单用户 / 没开 / 不限。

    `special_care` 由调用方显式传进来时直接用：调用方刚算过一次，既省状态查找，
    也避免生成期间名单被改动导致「查的时候是名单、占的时候不是」的口径漂移。
    """
    if not uid:
        return 0
    try:
        if special_care is None:
            users = (self.state.bot(bid) or {}).get("users", {}) or {}
            u = users.get(uid) or {}
            special_care = SocialEngine._special_care_now(self, uid, u, bid=bid)
        if not special_care:
            return 0
        return max(0, int(getattr(self.cfg, "special_care_hourly_cap", 0) or 0))
    except Exception:
        # 额度读不出来时按「没有这层限制」处理：宁可多发一条，也不要因为
        # 一次状态读取失败让名单用户整小时收不到消息（总闸仍在）。
        return 0


def _hourly_left(
    self,
    bid: str,
    now: float,
    cap: Optional[int] = None,
    uid: str = "",
    special_care: Optional[bool] = None,
) -> int:
    """这个角色（以及这个人）这一小时还能发几条。返回 0 表示已经用完。"""
    if cap is None:
        try:
            cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
        except (TypeError, ValueError):
            cap = 0
    else:
        try:
            cap = int(cap)
        except (TypeError, ValueError):
            cap = 0
    # 裁剪必须**先做**：原来 cap<=0 时提前 return 999999，跳过了唯一的裁剪行，
    # 而 `_hourly_take` 是无条件 append 的 —— 于是把每小时上限关掉（cap=0）
    # 之后这个列表只增不减，长跑进程里就是一条稳定泄漏。
    window = [ts for ts in self._hourly.get(bid, []) if now - ts < 3600.0]
    self._hourly[bid] = window
    left = 999999 if cap <= 0 else max(0, cap - len(window))
    if uid:
        user_cap = SocialEngine._special_care_hour_cap(
            self, bid, uid, special_care=special_care
        )
        if user_cap > 0:
            key = (bid, uid)
            uwin = [
                ts for ts in self._hourly_user.get(key, []) if now - ts < 3600.0
            ]
            self._hourly_user[key] = uwin
            left = min(left, max(0, user_cap - len(uwin)))
    return left


def _hourly_take(
    self,
    bid: str,
    now: float,
    uid: str = "",
    special_care: Optional[bool] = None,
) -> None:
    # 上限关掉时不记时间戳：记了也没人会去裁剪它（见 `_hourly_left`）。
    try:
        global_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
    except (TypeError, ValueError):
        global_cap = 0
    if global_cap > 0:
        try:
            self._hourly.setdefault(bid, []).append(now)
        except Exception as exc:
            # P3-14：每小时发送配额记账失败会让安全闸失效，至少留痕（罕见，不打节流）。
            logger.debug(f"[proactive_social] 记录发送配额失败: {exc}")
    if not uid:
        return
    user_cap = SocialEngine._special_care_hour_cap(
        self, bid, uid, special_care=special_care
    )
    if user_cap <= 0:
        return
    try:
        self._hourly_user.setdefault((bid, uid), []).append(now)
    except Exception as exc:
        # 同上：按人窗口记账失败只影响名单额度，不该挡住这次发送。
        logger.debug(f"[proactive_social] 记录特别关心配额失败: {exc}")


def _hourly_reserve(
    self, bid: str, uid: str = "", special_care: Optional[bool] = None
) -> bool:
    """发送**之前**占掉这一小时的一个名额。返回 False 表示已用满、没有占。

    检查与占位之间没有 await，所以同一角色下的并发发送不会一起挤过这道闸 ——
    原来「生成（秒级 await）→ 发送 → 记账」的顺序下，几个用户会同时通过
    「这一小时还剩几条」的检查，`hourly_sends_cap=12` 实际能发出 14 条。

    名单用户两层都要过：角色总闸 + 按人小闸；两个窗口一起占，退款也必须一起退，
    否则角色窗口会被白白吃掉一格。角色总闸关掉（cap=0）且没有按人额度时直接
    放行，不记账。
    """
    if not uid:
        try:
            if int(getattr(self.cfg, "hourly_sends_cap", 0) or 0) <= 0:
                return True
        except (TypeError, ValueError):
            return True
    now = self._time()
    if uid:
        left = self._hourly_left(bid, now, uid=uid, special_care=special_care)
    else:
        left = self._hourly_left(bid, now)
    if left <= 0:
        return False
    if uid:
        self._hourly_take(bid, now, uid=uid, special_care=special_care)
    else:
        self._hourly_take(bid, now)
    return True


def _hourly_refund(
    self, bid: str, uid: str = "", special_care: Optional[bool] = None
) -> None:
    """把刚占掉的名额退回去（消息没发出去时）。两层窗口各退最近占的那一条。

    退之前先按一小时窗口裁剪：v1.27.33 只做 pop()，如果列表末尾恰好是几小时前
    的老记录（限额刚被调大、进程连跑很久），退掉的是**别人的**名额，而这次刚占
    的那条还留着——退了个寂寞，还把总闸越退越松。
    只退一边会让另一层继续被占着：连发失败几次就把角色总闸吃光，所以传了 uid
    且该人有按人额度时，按人窗口也要退。
    """
    try:
        now = self._time()
    except Exception:
        now = 0.0
    try:
        global_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
    except (TypeError, ValueError):
        global_cap = 0
    if global_cap > 0:
        window = [ts for ts in self._hourly.get(bid, []) if now - ts < 3600.0]
        if window:
            window.pop()
        if window:
            self._hourly[bid] = window
        else:
            self._hourly.pop(bid, None)
    if not uid:
        return
    user_cap = SocialEngine._special_care_hour_cap(
        self, bid, uid, special_care=special_care
    )
    if user_cap <= 0:
        return
    key = (bid, uid)
    uwin = [ts for ts in self._hourly_user.get(key, []) if now - ts < 3600.0]
    if uwin:
        uwin.pop()
    if uwin:
        self._hourly_user[key] = uwin
    else:
        self._hourly_user.pop(key, None)
