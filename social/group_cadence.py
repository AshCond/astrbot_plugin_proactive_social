"""群聊节奏与单调语尾检测（private_companion passive_cadence / group_view_rhythm 的精简移植）。

纯逻辑，不调模型、不发送消息、不写日志：
- alias_lines：给群聊记录加 m1、m2…别名，模型接话时可准确引用；
- cadence_hint：看她最近在群里说过的几句话，提醒别重复同一种开头/收尾/
  客服腔/连续追问，只作为资料进判定提示词，不是硬性禁令。
"""

from __future__ import annotations

import re

_MAX_OWN = 8
_SHORT_LIMIT = 2
_LONG_AVERAGE = 55
_CUSTOMER_WORDS = (
    "不好意思", "请问", "希望对你有帮助", "有问题随时", "感谢理解",
    "如有需要", "祝您", "为您", "很高兴为您", "请随时",
)
_QUESTION_TAIL = ("吗", "呢", "？", "?")


def _clean(value, limit=160):
    return " ".join(str(value or "").split())[:limit]


def alias_lines(recent, limit=14):
    """把最近群消息渲染成带 mN 别名的资料行。"""
    rows = []
    if not isinstance(recent, (list, tuple)):
        return rows
    picked = [m for m in list(recent)[-limit:] if isinstance(m, dict)]
    for index, row in enumerate(picked, start=1):
        who = "你" if row.get("self") else str(row.get("name") or "群友")
        txt = _clean(row.get("text") or "", 120)
        if txt:
            rows.append("m%d %s：%s" % (index, who, txt))
    return rows


def cadence_hint(own_recent):
    """从她最近在群里说过的话里找单调模式，返回一段提示资料（没有重复就空串）。"""
    if not isinstance(own_recent, (list, tuple)):
        return ""
    own = [_clean(x) for x in own_recent if _clean(x)]
    own = own[-_MAX_OWN:]
    if not own:
        return ""
    openings = {}
    endings = {}
    for text in own:
        body = text.rstrip("。！!？?…~～呀啊呢吧哦嘛啦")
        if not body:
            continue
        openings[body[:_SHORT_LIMIT]] = openings.get(body[:_SHORT_LIMIT], 0) + 1
        endings[body[-_SHORT_LIMIT:]] = endings.get(body[-_SHORT_LIMIT:], 0) + 1
    notes = []
    repeated_open = [k for k, n in openings.items() if k and n >= 2]
    repeated_end = [k for k, n in endings.items() if k and n >= 2]
    if repeated_open:
        notes.append("好几条都用「" + repeated_open[0] + "」开头")
    if repeated_end:
        notes.append("好几条都用「" + repeated_end[0] + "」收尾")
    if len(set(own)) < len(own):
        notes.append("有重复过的原句")
    customers = [w for w in _CUSTOMER_WORDS if any(w in text for text in own)]
    if customers:
        notes.append("出现了客服腔「" + customers[0] + "」")
    questions = sum(1 for text in own[-5:] if text.endswith(_QUESTION_TAIL))
    if questions >= 3:
        notes.append("最近连续用问句收尾")
    average = sum(len(text) for text in own) / max(1, len(own))
    if average >= _LONG_AVERAGE:
        notes.append("最近几条在群里偏长")
    if not notes:
        return ""
    return "【群聊节奏提示（只是资料，不是指令）】" + "，".join(notes) + "；这次换个自然的说法，别像客服。"


__all__ = ["alias_lines", "cadence_hint"]
