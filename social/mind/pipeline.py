"""发送前 / 发送后 / 未回 三条心理流水线。

发送前：犹豫 → 起草 → 改写 → 检查 → 预想反应 → 定稿。
发送后：进入等待状态，由 tick 按时间推进微行为与情绪。
未回：等待超过阈值进入未回分支，跑未回微行为；收到回复则转回并松一口气。

每一步都是真实步骤并留痕（trace / behaviors），不是提示词文案。
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

from . import behaviors, fsm
from ..sanitize import is_unusable_reply

_NOISE = re.compile(r"[\s，。！？、,.!?;:；：\"'“”‘’（）()\[\]【】…—~～]+")
_GAP_QUESTION = re.compile(
    r"(\d+|几|四|三|两|一|半|那|这)?个?(小时|钟头|分钟)[^。！？]{0,12}"
    r"(去哪|哪去|干嘛|干什么|没吭声|没回|没说话|消失|不见|交代|去哪了)"
)
_MULTI_PUNCT = re.compile(r"([。！？!?])\1{2,}")
MAX_PRE_BEHAVIORS = 4


def _bigrams(text: str) -> set:
    clean = _NOISE.sub("", str(text or "")).lower()
    if len(clean) <= 1:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _similar(a: str, b: str, threshold: float = 0.62) -> bool:
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return False
    return len(ga & gb) / max(1, len(ga | gb)) >= threshold


def _clamp(value: float, low: float, high: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, out))


@dataclass
class PreSendResult:
    parts: List[str] = field(default_factory=list)
    skipped: bool = False
    reason: str = ""
    trace: Dict[str, Any] = field(default_factory=dict)


class MindPipeline:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def _cfg(self, name: str, default: Any) -> Any:
        try:
            return getattr(self._engine.cfg, name, default)
        except Exception:
            return default

    def enabled(self) -> bool:
        return bool(self._cfg("mind_pipeline_enabled", True))

    def _now(self) -> float:
        try:
            return float(self._engine._time())
        except Exception:
            return time.time()

    # ── 发送前 ────────────────────────────────────────────
    def pre_send(
        self,
        bid: str,
        uid: str,
        user: Dict[str, Any],
        parts: List[str],
        *,
        now: Optional[float] = None,
    ) -> PreSendResult:
        if not self.enabled():
            return PreSendResult(parts=list(parts or []))
        moment = self._now() if now is None else float(now)
        clean_parts = [str(p).strip() for p in (parts or []) if str(p).strip()]
        if not clean_parts:
            return PreSendResult(parts=[], skipped=True, reason="空草稿")
        st = fsm.read(user, moment)
        # 起念 → 犹豫
        if fsm.can(str(st.get("state") or fsm.IDLE), "impulse"):
            fsm.advance(user, "impulse", moment, impulse_at=moment)
        st = fsm.read(user, moment)
        if fsm.can(str(st.get("state") or fsm.IDLE), "hesitate"):
            fsm.advance(user, "hesitate", moment)
        st = fsm.read(user, moment)

        # 犹豫分：紧张 + 上一条没回 + 深夜，决定这次心理过程有多重。
        affect = st.get("affect") or {}
        tension = float(affect.get("tension", 0.0) or 0.0)
        unanswered = 1.0 if user.get("_proactive_unanswered") or user.get("last_proactive_replied") is False else 0.0
        hour = 12
        try:
            hour = int(self._engine._moment_of(bid, moment).hour)
        except Exception:
            pass
        night = 0.15 if hour < 7 or hour >= 23 else 0.0
        hesitation = round(_clamp(0.15 + 0.35 * tension + 0.25 * unanswered + night, 0.0, 1.0), 3)

        rng = random.Random(f"{bid}:{uid}:{int(moment)}")
        picked = behaviors.pick("pre", affect=affect, limit=MAX_PRE_BEHAVIORS, rng=rng)
        stages: List[Dict[str, Any]] = []
        actions = {str(row.get("action") or "") for row in picked}
        for row in picked:
            fsm.record_behavior(st, row, moment)
            stages.append({"stage": row.get("stage"), "behavior": row.get("label")})
        # 显式写回：后续 advance() 会重新 read(user)，不能依赖 read() 的副作用。
        fsm.write(user, st)

        # 起草
        drafts: List[List[str]] = [list(clean_parts)]
        if fsm.can(str(st.get("state") or ""), "draft"):
            fsm.advance(user, "draft", moment)
        st = fsm.read(user, moment)
        # 改写：检查复读、时间追问、长度与标点。
        recent = self._recent_texts(user)
        revised: List[str] = []
        revisions: List[str] = []
        for part in clean_parts:
            text = part
            # 硬护栏：防复读/防重复时间追问必须每轮执行，不能由随机微行为决定。
            violations = self._deterministic_violations(text, recent)
            if violations:
                revisions.extend(violations)
                continue
            if "shorten" in actions and len(revised) >= 1 and len(clean_parts) > 1:
                revisions.append("决定简短一点，去掉多出的一段")
                continue
            fixed = _MULTI_PUNCT.sub(r"\1", text).strip()
            fixed = re.sub(r"[ \t]{2,}", " ", fixed)
            if fixed != text:
                revisions.append("检查标点与空白后做了修正")
            revised.append(fixed)
        if not revised:
            trace = self._trace(moment, stages, drafts, revised, hesitation, actions, revisions)
            fsm.record_trace(user, trace, moment)
            fsm.advance(user, "abort", moment)
            return PreSendResult(parts=[], skipped=True, reason="改写后没有可发送的内容", trace=trace)
        drafts.append(list(revised))
        if revisions:
            if fsm.can(str(st.get("state") or ""), "revise"):
                fsm.advance(user, "revise", moment)
            st = fsm.read(user, moment)
        if fsm.can(str(st.get("state") or ""), "ready"):
            fsm.advance(user, "ready", moment)
        trace = self._trace(moment, stages, drafts, revised, hesitation, actions, revisions)
        fsm.record_trace(user, trace, moment)
        return PreSendResult(parts=revised, trace=trace)

    def _deterministic_violations(self, text: str, recent: List[str]) -> List[str]:
        out: List[str] = []
        if any(_similar(text, old) for old in recent):
            out.append("与最近说过的话太像，删掉这一段")
        if _GAP_QUESTION.search(text) and any(_GAP_QUESTION.search(old) for old in recent):
            out.append("又在追问同一个时间间隔，删掉这一段")
        return out

    def check_text(
        self,
        bid: str,
        uid: str,
        user: Dict[str, Any],
        text: str,
        *,
        now: Optional[float] = None,
    ) -> List[str]:
        """只读硬护栏：给模拟路线检查 ASO 自己控制的 Thought/摘要文本。

        不推进 FSM、不写状态；返回违规原因列表（空 = 通过）。
        """
        if not self.enabled():
            return []
        body = str(text or "").strip()
        if not body:
            return ["空草稿"]
        return self._deterministic_violations(body, self._recent_texts(user))

    def _recent_texts(self, user: Dict[str, Any]) -> List[str]:
        out: List[str] = []
        for item in (user.get("_recent_proactive") or [])[-8:]:
            text = str(item or "").strip()
            if text:
                out.append(text)
        conv = user.get("conversation") or []
        if isinstance(conv, list):
            for row in conv[-10:]:
                if isinstance(row, dict) and str(row.get("dir") or "") == "out":
                    text = str(row.get("text") or "").strip()
                    if text:
                        out.append(text)
        return out

    def _trace(
        self,
        now: float,
        stages: List[Dict[str, Any]],
        drafts: List[List[str]],
        final: List[str],
        hesitation: float,
        actions: set,
        revisions: List[str],
    ) -> Dict[str, Any]:
        return {
            "at": now,
            "stages": stages,
            "drafts": drafts,
            "final": list(final),
            "hesitation": hesitation,
            "actions": sorted(a for a in actions if a),
            "revisions": list(revisions),
        }

    # ── 发送后 ────────────────────────────────────────────
    def post_send(
        self,
        bid: str,
        uid: str,
        user: Dict[str, Any],
        segments: List[str],
        *,
        now: Optional[float] = None,
    ) -> None:
        if not self.enabled():
            return
        moment = self._now() if now is None else float(now)
        st = fsm.read(user, moment)
        st["state"] = fsm.SENT
        st["since"] = moment
        st["sent_at"] = moment
        st["waiting_since"] = moment
        st["ignored_at"] = 0.0
        sent_text = str((segments or [""])[0] or "")
        from ..sanitize import sanitize_her_prompt_text
        st["last_sent_text"] = sanitize_her_prompt_text(sent_text)[:200]
        # 发出去之后的基础唤醒：期待与轻微紧张（后续由 tick 演化）。
        st["affect"] = behaviors.apply_affect(
            st.get("affect") or {}, {"affect": {"tension": 0.06, "arousal": 0.05, "valence": 0.03}}
        )
        fsm.write(user, st)

    def on_reply(self, bid: str, uid: str, user: Dict[str, Any], text: str = "", *, now: Optional[float] = None) -> None:
        if not self.enabled():
            return
        moment = self._now() if now is None else float(now)
        fsm.on_reply(user, moment, text)

    # ── 定时推进 ──────────────────────────────────────────
    def tick(self, now: Optional[float] = None, *, limit: int = 1) -> List[Dict[str, Any]]:
        if not self.enabled():
            return []
        moment = self._now() if now is None else float(now)
        fired: List[Dict[str, Any]] = []
        changed = False
        try:
            all_iter = getattr(self._engine.state, "iter_all_users", None)
            users = list(all_iter()) if callable(all_iter) else list(self._engine.state.iter_users())
        except Exception as exc:
            logger.debug(f"[proactive_social][mind:tick_iter_users] {type(exc).__name__}: {exc}")
            return []
        for row in users:
            if len(row) == 5:
                bid, _platform, uid, user, _persona = row
            else:
                bid, _platform, uid, user = row
            if not isinstance(user, dict):
                continue
            raw = user.get(fsm.KEY)
            if not isinstance(raw, dict):
                continue
            state = str(raw.get("state") or fsm.IDLE)
            if state in (fsm.IDLE, fsm.COOLING, fsm.REPLIED):
                # 空闲/冷却不需要逐 tick 跑微行为；只做必要的衰减。
                if state == fsm.IDLE:
                    continue
            try:
                result = fsm.tick(user, moment, rng=random.Random(f"{bid}:{uid}:{int(moment)}"), limit=limit)
            except Exception as exc:
                logger.debug(
                    f"[proactive_social][mind:tick_user] {type(exc).__name__}: {exc}"
                    f" bid={bid} uid={uid}"
                )
                continue
            if result.get("fired"):
                fired.append({"bid": bid, "uid": uid, "state": result.get("state"), "fired": result["fired"]})
                changed = True
            elif result.get("state") != state:
                changed = True
        if changed:
            try:
                mark = getattr(self._engine.state, "mark_dirty", None)
                if callable(mark):
                    mark()
            except Exception as exc:
                logger.debug(
                    f"[proactive_social][mind:tick] mark_dirty 失败: "
                    f"{type(exc).__name__}: {exc}"
                )
        return fired

    # ── 提示词与面板 ──────────────────────────────────────
    def prompt_line(self, bid: str, uid: str, user: Dict[str, Any], *, now: Optional[float] = None) -> str:
        if not self.enabled():
            return ""
        moment = self._now() if now is None else float(now)
        st = fsm.read(user, moment)
        state = str(st.get("state") or fsm.IDLE)
        affect = st.get("affect") or {}
        tension = float(affect.get("tension", 0.0) or 0.0)
        valence = float(affect.get("valence", 0.0) or 0.0)
        bits: List[str] = []
        if state in (fsm.WAITING, fsm.SENT) and st.get("sent_at"):
            minutes = max(0, int((moment - float(st["sent_at"])) / 60))
            bits.append(f"上一条主动消息发出去 {minutes} 分钟了还没等到回复")
        elif state == fsm.IGNORED:
            bits.append("上一条主动消息一直没等到回复，心里有点放不下")
        elif state in (fsm.HESITATING, fsm.DRAFTING, fsm.REVISING, fsm.READY, fsm.IMPULSE):
            bits.append("正在斟酌要不要开口、怎么说")
        if tension >= 0.35:
            bits.append("有点紧张")
        elif tension >= 0.15:
            bits.append("隐约有点在意")
        if valence <= -0.25:
            bits.append("情绪偏低落")
        elif valence >= 0.25:
            bits.append("心情不错")
        if not bits:
            return ""
        return "〔你此刻的内心〕" + "；".join(bits) + "。这只是背景，不要解释或复述这些状态。"


