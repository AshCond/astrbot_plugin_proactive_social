"""微行为库：发送前 20 条、发送后 20 条、未回 20 条。

每条行为有触发窗口、基础权重、对情绪（紧张/唤醒/愉悦）的增量、对下一步的影响
和冷却。它们由状态机按人设/关系/情境挑选并真正执行（改写、延迟、记录、抑制），
不是写进提示词让模型「演」。
"""

from __future__ import annotations

import random
from typing import Any, Dict, Iterable, List, Optional

# 字段说明：
# id / phase / stage / label / window(秒,相对发送时刻) / weight / affect / action / cooldown
# action: "" 纯内部；"delay" 拖延发送；"rewrite" 触发改写；"followup" 允许生成追问候选；
#         "suppress" 抑制主动；"reply" 仅由收到回复触发。

PRE_BEHAVIORS: List[Dict[str, Any]] = [
    {"id": "pre.hesitate", "stage": "hesitate", "label": "犹豫要不要发", "weight": 0.9, "affect": {"tension": 0.05}},
    {"id": "pre.organize", "stage": "draft", "label": "反复组织语言", "weight": 0.8, "affect": {"tension": 0.03}},
    {"id": "pre.rewrite", "stage": "revise", "label": "删除重写措辞", "weight": 0.7, "affect": {"tension": 0.02}, "action": "rewrite"},
    {"id": "pre.typo_check", "stage": "check", "label": "检查错别字和标点", "weight": 0.8, "affect": {}},
    {"id": "pre.guess_peer", "stage": "hesitate", "label": "猜测对方当前状态", "weight": 0.7, "affect": {}},
    {"id": "pre.worry_disturb", "stage": "hesitate", "label": "担心打扰对方", "weight": 0.6, "affect": {"tension": 0.04}},
    {"id": "pre.weigh_tone", "stage": "hesitate", "label": "权衡语气轻重", "weight": 0.6, "affect": {}},
    {"id": "pre.consider_emoji", "stage": "revise", "label": "考虑是否用表情", "weight": 0.4, "affect": {}},
    {"id": "pre.choose_address", "stage": "revise", "label": "斟酌称呼和敬语", "weight": 0.5, "affect": {}},
    {"id": "pre.predict_reaction", "stage": "hesitate", "label": "预想对方可能的反应", "weight": 0.6, "affect": {"tension": 0.03}},
    {"id": "pre.sweat", "stage": "body", "label": "因紧张手心出汗", "weight": 0.3, "affect": {"tension": 0.05, "arousal": 0.04}},
    {"id": "pre.breathe", "stage": "body", "label": "深呼吸准备发送", "weight": 0.4, "affect": {"tension": -0.03}},
    {"id": "pre.reread_history", "stage": "hesitate", "label": "反复看聊天记录", "weight": 0.6, "affect": {}},
    {"id": "pre.confirm_target", "stage": "hesitate", "label": "确认发送对象", "weight": 0.3, "affect": {}},
    {"id": "pre.timing", "stage": "hesitate", "label": "纠结发送时机", "weight": 0.5, "affect": {"tension": 0.03}},
    {"id": "pre.memo_edit", "stage": "draft", "label": "把内容复制到备忘录修改", "weight": 0.35, "affect": {}, "action": "rewrite"},
    {"id": "pre.ask_friend", "stage": "draft", "label": "向朋友求助措辞", "weight": 0.2, "affect": {}},
    {"id": "pre.decide_short", "stage": "draft", "label": "决定简短一点", "weight": 0.5, "affect": {}, "action": "shorten"},
    {"id": "pre.decide_formal", "stage": "draft", "label": "决定正式一点", "weight": 0.3, "affect": {}},
    {"id": "pre.decide_relaxed", "stage": "draft", "label": "决定轻松一点", "weight": 0.4, "affect": {}},
]

POST_BEHAVIORS: List[Dict[str, Any]] = [
    {"id": "post.stare", "label": "立即盯着屏幕", "window": (0, 60), "weight": 0.8, "affect": {"tension": 0.05}},
    {"id": "post.check_sent", "label": "马上检查是否发出", "window": (0, 30), "weight": 0.7, "affect": {"tension": 0.03}},
    {"id": "post.recheck_typo", "label": "反复确认有没有错字", "window": (0, 120), "weight": 0.6, "affect": {"tension": 0.04}},
    {"id": "post.expect_instant", "label": "期待对方秒回", "window": (0, 300), "weight": 0.7, "affect": {"valence": 0.03, "arousal": 0.05}},
    {"id": "post.heartbeat", "label": "心跳加快", "window": (0, 180), "weight": 0.6, "affect": {"arousal": 0.07}},
    {"id": "post.light_screen", "label": "频繁点亮屏幕", "window": (30, 1800), "weight": 0.6, "affect": {"tension": 0.03}},
    {"id": "post.check_online", "label": "查看对方是否在线", "window": (60, 1800), "weight": 0.5, "affect": {}},
    {"id": "post.check_social", "label": "查看对方社交动态", "window": (300, 7200), "weight": 0.3, "affect": {}},
    {"id": "post.refresh_chat", "label": "反复下拉刷新聊天框", "window": (60, 1800), "weight": 0.5, "affect": {"tension": 0.03}},
    {"id": "post.distracted", "label": "开始做别的事但分心", "window": (300, 7200), "weight": 0.5, "affect": {}},
    {"id": "post.estimate_reply", "label": "计算对方可能回复时间", "window": (300, 3600), "weight": 0.4, "affect": {}},
    {"id": "post.imagine_face", "label": "脑补对方看到消息的表情", "window": (60, 3600), "weight": 0.4, "affect": {"valence": 0.02}},
    {"id": "post.worry_misread", "label": "担心语气被误解", "window": (300, 7200), "weight": 0.5, "affect": {"tension": 0.05}},
    {"id": "post.regret_unclear", "label": "后悔没有说得更清楚", "window": (600, 14400), "weight": 0.4, "affect": {"tension": 0.04, "valence": -0.03}},
    {"id": "post.want_add_hold", "label": "想补充一句又忍住", "window": (600, 7200), "weight": 0.4, "affect": {"tension": 0.04}},
    {"id": "post.recall_late", "label": "想撤回但已超时", "window": (120, 600), "weight": 0.25, "affect": {"tension": 0.06}},
    {"id": "post.ring_mode", "label": "把手机调成响铃", "window": (300, 7200), "weight": 0.3, "affect": {}},
    {"id": "post.phone_away_back", "label": "把手机放远又拿回来", "window": (600, 7200), "weight": 0.3, "affect": {"tension": 0.03}},
    {"id": "post.check_read", "label": "反复看消息已读状态", "window": (300, 14400), "weight": 0.4, "affect": {"tension": 0.03}},
    {"id": "post.guess_silence", "label": "猜测对方为什么不回", "window": (1800, 43200), "weight": 0.5, "affect": {"tension": 0.04, "valence": -0.03}},
]

IGNORED_BEHAVIORS: List[Dict[str, Any]] = [
    {"id": "ignored.self_doubt", "label": "怀疑自己说错话", "window": (1800, 43200), "weight": 0.6, "affect": {"tension": 0.06, "valence": -0.05}},
    {"id": "ignored.reassure_busy", "label": "安慰自己在忙", "window": (1800, 43200), "weight": 0.5, "affect": {"tension": -0.03}},
    {"id": "ignored.excuse", "label": "替对方找理由", "window": (3600, 86400), "weight": 0.5, "affect": {"tension": -0.02}},
    {"id": "ignored.anxiety", "label": "感到焦虑不安", "window": (3600, 86400), "weight": 0.6, "affect": {"tension": 0.08, "arousal": 0.05, "valence": -0.04}},
    {"id": "ignored.loss", "label": "感到失落", "window": (7200, 172800), "weight": 0.5, "affect": {"valence": -0.07, "arousal": -0.04}},
    {"id": "ignored.anger", "label": "感到生气", "window": (7200, 86400), "weight": 0.35, "affect": {"tension": 0.06, "valence": -0.04}},
    {"id": "ignored.grievance", "label": "感到委屈", "window": (3600, 86400), "weight": 0.45, "affect": {"valence": -0.05}},
    {"id": "ignored.awkward", "label": "感到尴尬", "window": (7200, 86400), "weight": 0.35, "affect": {"valence": -0.03}},
    {"id": "ignored.regret_send", "label": "开始后悔发消息", "window": (7200, 86400), "weight": 0.4, "affect": {"valence": -0.05}},
    {"id": "ignored.want_followup", "label": "想再发一条追问", "window": (7200, 86400), "weight": 0.35, "affect": {"tension": 0.04}, "action": "followup"},
    {"id": "ignored.hold_followup", "label": "忍住不追问", "window": (7200, 86400), "weight": 0.5, "affect": {"tension": 0.03}},
    {"id": "ignored.delete_followup", "label": "删除输入框里的追问", "window": (7200, 86400), "weight": 0.4, "affect": {"tension": -0.02}},
    {"id": "ignored.check_signal", "label": "反复检查网络信号", "window": (1800, 7200), "weight": 0.4, "affect": {"tension": 0.03}},
    {"id": "ignored.confirm_sent", "label": "确认消息是否发送成功", "window": (300, 3600), "weight": 0.5, "affect": {"tension": 0.03}},
    {"id": "ignored.check_last_online", "label": "查看对方最后上线时间", "window": (1800, 43200), "weight": 0.5, "affect": {"tension": 0.03}},
    {"id": "ignored.worst_case", "label": "设想最坏结果", "window": (14400, 172800), "weight": 0.35, "affect": {"valence": -0.06, "tension": 0.05}},
    {"id": "ignored.no_more_initiative", "label": "决定不再主动", "window": (43200, 259200), "weight": 0.3, "affect": {"valence": -0.05}, "action": "suppress"},
    {"id": "ignored.distract", "label": "转移注意力做事", "window": (7200, 86400), "weight": 0.4, "affect": {"tension": -0.04}},
    {"id": "ignored.relief_on_reply", "label": "突然收到回复松一口气", "trigger": "reply", "weight": 0.8, "affect": {"tension": -0.10, "valence": 0.06}},
    {"id": "ignored.accept_wait", "label": "最终接受等待", "window": (86400, 604800), "weight": 0.5, "affect": {"tension": -0.06, "valence": -0.01}},
]

BEHAVIORS: List[Dict[str, Any]] = []
for _row in PRE_BEHAVIORS:
    _row = dict(_row)
    _row["phase"] = "pre"
    BEHAVIORS.append(_row)
for _row in POST_BEHAVIORS:
    _row = dict(_row)
    _row["phase"] = "post"
    BEHAVIORS.append(_row)
for _row in IGNORED_BEHAVIORS:
    _row = dict(_row)
    _row["phase"] = "ignored"
    BEHAVIORS.append(_row)

BY_ID: Dict[str, Dict[str, Any]] = {row["id"]: row for row in BEHAVIORS}
BY_PHASE: Dict[str, List[Dict[str, Any]]] = {"pre": [], "post": [], "ignored": []}
for _row in BEHAVIORS:
    BY_PHASE[_row["phase"]].append(_row)

# 用户点名的 60 条必须一条不少。
REQUIRED_LABELS = (
    "犹豫要不要发", "反复组织语言", "删除重写措辞", "检查错别字和标点", "猜测对方当前状态",
    "担心打扰对方", "权衡语气轻重", "考虑是否用表情", "斟酌称呼和敬语", "预想对方可能的反应",
    "因紧张手心出汗", "深呼吸准备发送", "反复看聊天记录", "确认发送对象", "纠结发送时机",
    "把内容复制到备忘录修改", "向朋友求助措辞", "决定简短一点", "决定正式一点", "决定轻松一点",
    "立即盯着屏幕", "马上检查是否发出", "反复确认有没有错字", "期待对方秒回", "心跳加快",
    "频繁点亮屏幕", "查看对方是否在线", "查看对方社交动态", "反复下拉刷新聊天框",
    "开始做别的事但分心", "计算对方可能回复时间", "脑补对方看到消息的表情", "担心语气被误解",
    "后悔没有说得更清楚", "想补充一句又忍住", "想撤回但已超时", "把手机调成响铃",
    "把手机放远又拿回来", "反复看消息已读状态", "猜测对方为什么不回", "怀疑自己说错话",
    "安慰自己在忙", "替对方找理由", "感到焦虑不安", "感到失落", "感到生气", "感到委屈",
    "感到尴尬", "开始后悔发消息", "想再发一条追问", "忍住不追问", "删除输入框里的追问",
    "反复检查网络信号", "确认消息是否发送成功", "查看对方最后上线时间", "设想最坏结果",
    "决定不再主动", "转移注意力做事", "突然收到回复松一口气", "最终接受等待",
)


def in_window(behavior: Dict[str, Any], elapsed: float) -> bool:
    window = behavior.get("window")
    if window is None:
        return True
    try:
        lo, hi = float(window[0]), float(window[1])
    except (TypeError, ValueError, IndexError):
        return True
    return lo <= elapsed <= hi


def available(
    phase: str,
    elapsed: float = 0.0,
    *,
    affect: Optional[Dict[str, Any]] = None,
    trigger: str = "",
    recent: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    seen = set(recent or ())
    rows: List[Dict[str, Any]] = []
    tension = float((affect or {}).get("tension", 0.0) or 0.0)
    for row in BY_PHASE.get(phase, ()):
        if row.get("trigger"):
            if row.get("trigger") != trigger:
                continue
        elif not in_window(row, elapsed):
            continue
        weight = float(row.get("weight", 0.5) or 0.5)
        label = str(row.get("label") or "")
        if any(k in label for k in ("焦虑", "紧张", "心跳", "怀疑", "担心", "最坏", "委屈", "失落", "生气")):
            weight *= 1.0 + max(-0.5, min(1.0, tension))
        if any(k in label for k in ("安慰", "转移注意力", "接受等待", "深呼吸", "替对方找理由")):
            weight *= 1.0 - max(0.0, min(0.8, tension)) * 0.5
        if str(row.get("id")) in seen:
            weight *= 0.15
        rows.append({**row, "_weight": round(max(0.01, weight), 4)})
    return rows


def pick(
    phase: str,
    elapsed: float = 0.0,
    *,
    affect: Optional[Dict[str, Any]] = None,
    trigger: str = "",
    recent: Optional[Iterable[str]] = None,
    limit: int = 1,
    rng: Optional[random.Random] = None,
) -> List[Dict[str, Any]]:
    rows = available(phase, elapsed, affect=affect, trigger=trigger, recent=recent)
    if not rows:
        return []
    rnd = rng or random.Random()
    picked: List[Dict[str, Any]] = []
    pool = list(rows)
    for _ in range(max(1, int(limit))):
        if not pool:
            break
        total = sum(row["_weight"] for row in pool)
        target = rnd.random() * total
        acc = 0.0
        chosen = pool[-1]
        for row in pool:
            acc += row["_weight"]
            if acc >= target:
                chosen = row
                break
        pool.remove(chosen)
        picked.append(chosen)
    return picked


def apply_affect(affect: Dict[str, Any], behavior: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "tension": float(affect.get("tension", 0.0) or 0.0),
        "arousal": float(affect.get("arousal", 0.0) or 0.0),
        "valence": float(affect.get("valence", 0.0) or 0.0),
    }
    for key, delta in (behavior.get("affect") or {}).items():
        if key in out:
            out[key] = round(max(-1.0, min(1.0, out[key] + float(delta or 0.0))), 4)
    return out
