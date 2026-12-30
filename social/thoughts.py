"""Thought / Opportunity / EvidenceSnapshot / DeliveryPlan。

对照 private_companion 的 proactive/models.py：主动消息不再靠「念头攒到 X」
或 16 种意图随机抽，而是先有真实机会与证据，再决定要不要说、怎么说。

证据只从真实存在的东西来：
- 对方真的说过的话（ASO 账本 / 会话历史）
- 她正在做的事（Humanoid Core brief 的 day.doing / next）
- 说好要问的事（cue）、没问完的话头（loop）、未完话头（open_items）
- 已经过期的由头不会再被拿来复读（7 天去重）
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from astrbot.api import logger

from .sanitize import (
    has_stale_gap_mention,
    is_simulated_trigger_text,
    is_unusable_reply,
    neutralize_stale_gap_mentions,
    sanitize_her_prompt_text,
)
from .commands import is_command_text

THOUGHT_REPEAT_DAYS = 7.0
THOUGHT_OPPORTUNITY_TTL = 6 * 3600.0
THOUGHT_HISTORY_MAX = 30


def _num(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if out == out else 0.0


def _clean(text: Any, limit: int = 120) -> str:
    return " ".join(str(text or "").split())[: max(1, int(limit))]


def _norm(text: Any) -> str:
    lowered = str(text or "").lower()
    return re.sub(r"[\s\W_]+", "", lowered, flags=re.UNICODE)[:80]


def _key(text: Any) -> str:
    raw = _norm(text)
    if not raw:
        return ""
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class EvidenceSnapshot:
    scope: str = ""
    captured_at: float = 0.0
    sources: List[str] = field(default_factory=list)
    facts: List[str] = field(default_factory=list)
    assets: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Opportunity:
    opportunity_id: str
    scope: str
    opened_at: float
    expires_at: float
    source: str
    summary: str
    evidence: EvidenceSnapshot

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        out["evidence"] = self.evidence.to_dict()
        return out


@dataclass
class Thought:
    thought_id: str
    opportunity: Opportunity
    kind: str
    summary: str
    evidence: EvidenceSnapshot
    weight: float = 1.0
    share_candidate: bool = True
    dedupe_key: str = ""
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        out["opportunity"] = self.opportunity.to_dict()
        out["evidence"] = self.evidence.to_dict()
        return out


@dataclass
class DeliveryPlan:
    thought_id: str
    target: str
    channel: str
    created_at: float
    expires_at: float
    simulated_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _conversation_rows(u_copy: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = u_copy.get("conversation")
    if not isinstance(raw, list):
        return []
    rows: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = _clean(item.get("text") or item.get("content") or "", 300)
        if not text or is_simulated_trigger_text(text):
            continue
        direction = (
            "out" if str(item.get("dir") or item.get("role") or "") in ("out", "assistant", "bot")
            else "in"
        )
        # 指令不是聊天：别的插件的「设置关系 恋人」这类指令会被框架剪掉 `/` 后
        # 当普通消息落账，混进「最近真实对话」只会让模型把指令当成对方刚说的话。
        if direction == "in" and is_command_text(text):
            continue
        # 「最近真实的对话」不能把她自己带旧间隔数字的话再当成证据喂回模型；
        # 接口报错文案同理，都不是她真正说过的内容。
        if direction == "out" and (
            is_unusable_reply(text) or has_stale_gap_mention(text)
        ):
            continue
        rows.append(
            {
                "dir": direction,
                "text": text,
                "ts": _num(item.get("ts")),
            }
        )
    return rows


def _recent_thought_keys(u: Dict[str, Any], now: float) -> set:
    hist = u.get("thought_history")
    if not isinstance(hist, list):
        return set()
    cutoff = now - THOUGHT_REPEAT_DAYS * 86400.0
    keys = set()
    for row in hist:
        if not isinstance(row, dict):
            continue
        if _num(row.get("at")) >= cutoff:
            key = str(row.get("key") or "")
            if key:
                keys.add(key)
    return keys


def _brief_day_lines(
    engine: Any,
    u_copy: Dict[str, Any],
    brief: Any,
    *,
    include_day: bool = True,
) -> List[str]:
    """把 Core brief 里的身份/作息/日程拼成背景行。

    include_day=False 时不返回日程（刚做过/正在/接下来），只保留身份、穿着、
    作息与人格框架。`_brief_context_lines` 在生产里会把日程拼成「今天: 刚做过…；
    正在…」一整行，所以不能靠调用方按行首过滤，必须在这里决定要不要它。
    """
    if not isinstance(brief, dict):
        brief = u_copy.get("_brief")
    if not isinstance(brief, dict):
        return []
    try:
        fn = getattr(engine, "_brief_context_lines", None)
        if callable(fn):
            text = fn(brief, include_day=include_day)
            if text:
                return [line.strip() for line in str(text).splitlines() if line.strip()]
    except Exception:
        pass
    if not include_day:
        return []
    day = brief.get("day") if isinstance(brief.get("day"), dict) else {}
    lines: List[str] = []
    if day.get("doing"):
        lines.append("正在 " + _clean(day.get("doing"), 80))
    if day.get("next"):
        nxt = day.get("next")
        if isinstance(nxt, (list, tuple)):
            nxt = "、".join(str(x) for x in nxt[:1])
        lines.append("接下来 " + _clean(nxt, 80))
    return lines


def build_thought(
    engine: Any,
    *,
    bid: str,
    uid: str,
    u: Dict[str, Any],
    u_copy: Optional[Dict[str, Any]] = None,
    brief: Any = None,
    core_context: str = "",
    now: float = 0.0,
    preset: Any = None,
) -> Optional[Thought]:
    """从真实证据里选一个此刻值得说的 Thought。没有就返回 None（不硬编由头）。"""
    u_copy = u_copy if isinstance(u_copy, dict) else {}
    now = float(now or time.time())
    scope = str(u_copy.get("umo") or u.get("umo") or "")
    target_name = _clean(
        u_copy.get("_call_name")
        or u_copy.get("_nickname")
        or u_copy.get("name")
        or uid,
        24,
    ) or str(uid)
    rows = _conversation_rows(u_copy)
    last_in = next((r["text"] for r in reversed(rows) if r["dir"] == "in"), "")
    last_out = next((r["text"] for r in reversed(rows) if r["dir"] == "out"), "")
    day_lines = _brief_day_lines(engine, u_copy, brief)
    candidates: List[Dict[str, Any]] = []

    def add_candidate(source: str, summary: str, fact: str, kind: str, weight: float, key_text: str = "") -> None:
        summary = _clean(summary, 110)
        if not summary or is_unusable_reply(summary) or is_unusable_reply(fact):
            return
        key = _key(key_text or summary)
        if not key:
            return
        candidates.append(
            {
                "source": source,
                "summary": summary,
                "fact": _clean(fact or summary, 180),
                "kind": kind,
                "weight": float(weight),
                "key": key,
            }
        )

    # 1. 还没接完的话头
    try:
        from . import open_items  # late import, avoids import cycles

        open_row = open_items.select_for_prompt(u, now)
    except Exception:
        open_row = None
    if isinstance(open_row, dict):
        add_candidate(
            "未完话头",
            "接着之前没问完的话：" + str(open_row.get("text", "")),
            str(open_row.get("text", "")),
            "conversation",
            2.4,
            "open:" + str(open_row.get("text", "")),
        )

    # 2. 说好要问/到点的 cue
    try:
        cue = _clean(u.get("cue") or "", 100)
        cue_due = _num(u.get("cue_due"))
        cue_expire = _num(u.get("cue_expire_at"))
        if cue and (cue_due <= 0 or cue_due <= now) and (cue_expire <= 0 or now <= cue_expire):
            add_candidate("说好的事", cue, cue, "conversation", 2.3, "cue:" + cue)
    except Exception:
        pass

    # 3. 没问完结果的 loop
    try:
        loops = u.get("loops")
        if not isinstance(loops, list):
            loops = []
            flat = _clean(u.get("loop") or "", 100)
            if flat:
                loops = [{"about": flat, "due": _num(u.get("loop_due")), "expire_at": _num(u.get("loop_expire_at"))}]
        for row in loops:
            if not isinstance(row, dict):
                continue
            about = _clean(row.get("about") or "", 100)
            due = _num(row.get("due"))
            expire = _num(row.get("expire_at"))
            if not about or (due > 0 and due > now) or (expire > 0 and now > expire):
                continue
            add_candidate("未完话题", about, about, "conversation", 2.2, "loop:" + about)
            break
    except Exception:
        pass

    # 4. 她此刻正在做的事（Humanoid Core 的 day）
    # 有最近真实对话时让位给对话：否则「正在 从床上起来走到窗边」这种日程会盖过
    # 刚说完的「我这就睡」，主动消息又变成按时间表演。
    if not rows:
        for line in day_lines:
            if "正在" in line or "接下来" in line:
                text = line.split(":", 1)[-1].strip() if ":" in line else line
                add_candidate("她正在过自己的生活", "想跟" + target_name + "说说：" + _clean(text, 90), line, "share", 1.6, "day:" + text)

    # 5. 对方最近真的说过的话
    if last_in:
        add_candidate(
            "对方最近说的话",
            "对方之前说：" + _clean(last_in, 70),
            last_in,
            "conversation",
            1.5,
            "in:" + _clean(last_in, 70),
        )

    # 6. 外部传入的 preset（由头/问候/报备/冲动/收场等自动通道）
    if preset:
        try:
            p_meta = preset[1] if isinstance(preset, (tuple, list)) and len(preset) > 1 else {}
            p_meta = p_meta if isinstance(p_meta, dict) else {}
            about = _clean(p_meta.get("about") or "", 100)
            if about:
                # preset 不是「手动触发」：自动通道（由头/问候/报备/冲动/收场）
                # 都走这里。原来一律写成「手动触发」，记录与起念依据都会误导人。
                _source = {
                    "anchor": "由头",
                    "greet": "问候",
                    "report": "日程报备",
                    "impulse": "她自己想说话",
                    "closer": "收场",
                    "promise": "兑现承诺",
                    "thread": "续话",
                }.get(str(p_meta.get("category") or ""), "由头")
                add_candidate(_source, about, about, "conversation", 2.0, "preset:" + about)
        except Exception:
            pass

    # 7. 状态里的 said（她记着的对方的话）
    try:
        said = u_copy.get("_said") or []
        for row in reversed(list(said)):
            if isinstance(row, dict):
                text = _clean(row.get("said") or row.get("text") or "", 70)
            else:
                text = _clean(row, 70)
            if text:
                add_candidate("她记得对方说过的话", text, text, "conversation", 1.2, "said:" + text)
                break
    except Exception:
        pass

    # 没有真实证据就不硬找话：旧的「隔了一阵想起对方」兜底会让每个没素材的人
    # 都成为候选，线上表现为高频率的「想你/在吗」式空消息。由头必须来自真实证据。
    used = _recent_thought_keys(u, now)
    fresh = [c for c in candidates if c["key"] not in used]
    if not fresh:
        return None
    fresh.sort(key=lambda c: (-c["weight"], c["summary"]))
    pick = fresh[0]

    evidence = EvidenceSnapshot(
        scope=scope,
        captured_at=now,
        sources=[pick["source"]],
        facts=[pick["fact"]],
    )
    opportunity = Opportunity(
        opportunity_id=uuid.uuid4().hex[:12],
        scope=scope,
        opened_at=now,
        expires_at=now + THOUGHT_OPPORTUNITY_TTL,
        source=pick["source"],
        summary=pick["summary"],
        evidence=evidence,
    )
    thought = Thought(
        thought_id=uuid.uuid4().hex[:12],
        opportunity=opportunity,
        kind=pick["kind"],
        summary=pick["summary"],
        evidence=evidence,
        weight=pick["weight"],
        share_candidate=True,
        dedupe_key=pick["key"],
        source=pick["source"],
    )
    return thought


def compose_simulated_message(
    engine: Any,
    *,
    thought: Thought,
    u_copy: Dict[str, Any],
    u: Dict[str, Any],
    now: float,
    bid: str,
    uid: str,
    core_context: str = "",
    open_item: Optional[Dict[str, Any]] = None,
    memory_note: str = "",
    allow_silent: bool = True,
) -> str:
    """把 Thought 写成一段「模拟用户消息」交给主模型读。

    它不是角色台词，也不是要发出去的消息；主模型顺着正常回复链路自己说话。
    memory_note 是这次由头检索到的长期记忆；allow_silent=True 时主模型可以只回
    不打扰标记，由发送前钩子拦下，不强行开口。
    """
    u_copy = u_copy if isinstance(u_copy, dict) else {}
    target = _clean(
        u_copy.get("_call_name")
        or u_copy.get("_nickname")
        or u_copy.get("name")
        or uid,
        24,
    ) or str(uid)
    her = _clean(u_copy.get("_her_name") or "", 24)
    try:
        moment = engine._moment_of(bid, now)
        when = moment.strftime("%Y-%m-%d %H:%M")
    except Exception:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    conv_rows = _conversation_rows(u_copy)[-4:]
    day_lines = _brief_day_lines(
        engine, u_copy, u_copy.get("_brief"), include_day=not conv_rows
    )
    lines: List[str] = []
    lines.append("【角色自己的起念背景，不是对方消息，也不是要照念的台词。】")
    lines.append("现在是 " + when + "。")
    if u_copy.get("_proactive_unanswered"):
        _hours = _num(u_copy.get("_proactive_unanswered_hours"))
        lines.append(
            f"你上一条主动消息发出后对方还没回复（约 {_hours:g} 小时前）；"
            "不要把它当成对方刚说的话，也不要重复追问。"
        )
    if day_lines:
        lines.append("你这边：" + "；".join(day_lines))
    else:
        lines.append("你这边：过着自己的日常，没有被对方指挥。")
    if conv_rows:
        lines.append("你们最近真实的对话（括号里是她那边的本地时间）：")
        for row in conv_rows:
            who = "你" if row["dir"] == "out" else "对方"
            stamp = ""
            ts = _num(row.get("ts"))
            if ts > 0:
                try:
                    stamp = engine._moment_of(bid, ts).strftime("%m-%d %H:%M")
                except Exception:
                    stamp = ""
            prefix = "  " + who + (f"（{stamp}）" if stamp else "") + "："
            lines.append(prefix + _clean(row["text"], 70))
    if core_context:
        cleaned = "\n".join(
            _clean(neutralize_stale_gap_mentions(x), 160)
            for x in str(core_context).splitlines()[:4]
            if x.strip() and not is_unusable_reply(x)
        )
        if cleaned:
            lines.append(cleaned)
    memory_lines = []
    for raw in str(memory_note or "").splitlines():
        cleaned = _clean(sanitize_her_prompt_text(raw), 180)
        if cleaned and not is_unusable_reply(cleaned):
            memory_lines.append(cleaned)
        if len(memory_lines) >= 6:
            break
    if memory_lines:
        lines.append("【长期记忆｜仅作背景，不是台词】")
        lines.extend(memory_lines)
    lines.append("【起念依据｜内部背景，不是台词】")
    lines.append(_clean(thought.summary, 120))
    if thought.source:
        lines.append("来源：" + _clean(thought.source, 20))
    if isinstance(open_item, dict) and open_item.get("text"):
        lines.append("还没接完的话：" + _clean(open_item.get("text"), 100))
    # 与 legacy 主动生成共用同一份“她真实说过的话”样本；不复制第二套风格算法。
    try:
        from .generator import _own_style_block

        style_block = _own_style_block(u_copy)
    except Exception:
        style_block = ""
    if style_block:
        lines.append(style_block)
    recent_pro = [
        _clean(sanitize_her_prompt_text(x), 60)
        for x in (u_copy.get("_recent_proactive") or [" ".join(str(e.get("text", "")).split()) for e in (u.get("proactive_log") or [])[-3:] if isinstance(e, dict)])
        if _clean(sanitize_her_prompt_text(x), 60)
        and not is_unusable_reply(x)
        and not has_stale_gap_mention(x)
    ]
    if recent_pro:
        lines.append("你最近已经主动说过：" + " / ".join(recent_pro[-2:]) + "。别重复同样的话。")
    lines.append("旧时长可能已过期，不要报具体间隔数字。")
    lines.append(
        "请以" + (her or "你自己") + "平时的样子，先接最近真实对话里停下的地方，"
        "自然地对" + target + "开口。"
        "如果最近对话还在某个场景或某件事里（比如还躺着、刚睡下、正说到一半），"
        "就顺着那个场景和话题说，不要因为日程里写了别的活动就突然换场景、换动作，"
        "也不要为了推进剧情自己编新动作或新场景。"
        "起念依据只是背景，可以自然转述、联想、只提其中一部分；"
        "起念依据里如果是约定或旧事，不要把它说成刚发生。"
        "不要复述摘要、证据或来源，不要解释这条上下文，不要提「模拟」两个字。"
        "日程/状态只作背景；只有最近对话已经自然结束、或起念依据确实引出新话题时，"
        "才提你现在在做什么，不要报备式汇报日程。"
        "这次是你主动开口，不是对方来找你：不要用问句收尾，"
        "不要问对方醒没醒/在干嘛/在不在/忙不忙，也不要索取回应"
        "（陪我/别让我一个人/你理理我）。"
        "只说你自己的当下，或顺着对话自然说一句，说完就放下。"
        "不要为了变化编造新经历，也不要要求对方必须回复。"
    )
    if allow_silent:
        lines.append(
            "如果你判断此刻不适合打扰对方，只回复 [[ASO_SILENT]]，不要发任何消息，也不要解释。"
        )
    return "\n".join(lines)


__all__ = [
    "EvidenceSnapshot",
    "Opportunity",
    "Thought",
    "DeliveryPlan",
    "THOUGHT_REPEAT_DAYS",
    "build_thought",
    "compose_simulated_message",
]
