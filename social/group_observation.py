"""群聊观察 / 话题闸门 / 插话预算 / 群节奏（private_companion 群聊机制的精简移植）。

只做纯逻辑，不碰模型、不发送消息、不写日志：
- observe：每条群消息更新观察（近期发言、气氛、问题、短输入、重复签名、主聊、
  玩笑/对立边界、图片表情等）；
- should_consider：插话前先过读空气（别人对聊 / 刷屏 / 高压 / 预算 / 刚说过
  还没人接 / 连续没人理），过了才值得问一次模型；
- note_reply / note_skip / note_engagement：成功接话、跳过、被接住的反馈账；
- prompt_context：给判定模型的群观察摘要。
"""

from __future__ import annotations

import re

OBS_KEY = "group_air_obs"
MAX_RECENT = 12
HIGH_INTENSITY_WINDOW_SECONDS = 60
HIGH_INTENSITY_MESSAGES = 8
GROUP_AIR_MAX_PER_HOUR = 6
IGNORED_LIMIT = 3
IGNORED_COOLDOWN_SECONDS = 600
SHORT_MAX = 2

_MEDIA_RE = re.compile(
    r"^\s*\[(图片|表情|语音|视频|文件|动画表情|image|face|record|video|file)\]\s*$|"
    r"^\s*\[CQ:(image|face|record|video|file)[^\]]*\]\s*$",
    re.IGNORECASE,
)
_AT_RE = re.compile(r"@([^\s@，,。:：]+)")
_QUESTION_RE = re.compile(r"(吗|呢|怎么|为什么|为啥|谁|哪|多少|能不能|可不可以|要不要|是不是|有没有)")
_POS_WORDS = ("哈哈", "笑死", "可以", "好的", "谢谢", "厉害", "漂亮", "可爱", "喜欢", "支持", "确实")
_NEG_WORDS = ("烦", "讨厌", "失望", "无语", "恶心", "垃圾", "闭嘴", "滚", "傻", "气死")
_ANGER_WORDS = ("滚", "闭嘴", "傻逼", "妈的", "他妈", "气死", "恶心", "垃圾", "有病", "去死")
_JOKE_WORDS = ("开玩笑", "玩笑", "逗你", "逗你玩", "不是那个意思", "别当真")
_TOPIC_HINTS = ("游戏", "电影", "歌", "音乐", "吃饭", "午饭", "晚饭", "奶茶", "咖啡", "工作", "上班", "加班", "学习", "考试", "作业", "天气", "下雨", "猫", "狗", "旅行", "生日", "周末", "比赛", "动漫", "小说", "吐槽", "买", "快递", "工资", "睡眠", "失眠")
_NORMALIZE_RE = re.compile(r"\s+")


def _text(value, limit=240):
    return " ".join(str(value or "").split())[:limit]


def _speaker(row):
    return str(row.get("name") or row.get("sender_id") or "群友")[:24]


def observe(previous, *, sender_id, sender_name, text, now, bot_id=""):
    """更新一份群观察；previous 是上一次的观察 dict（可为空）。"""
    obs = dict(previous) if isinstance(previous, dict) else {}
    recent = [m for m in (obs.get("recent") or []) if isinstance(m, dict)][-MAX_RECENT:]
    body = _text(text)
    normalized = _NORMALIZE_RE.sub("", body)
    media_only = bool(_MEDIA_RE.match(body))
    short = bool(normalized) and (len(normalized) <= SHORT_MAX or normalized in (
        "哈哈", "哈哈哈", "嗯", "嗯嗯", "哦", "好的", "好", "666", "草", "笑死",
    ))
    ats = _AT_RE.findall(body)
    bot = str(bot_id or "")
    addressed_other = any(a and a != bot for a in ats)
    question = ("?" in body or "？" in body or bool(_QUESTION_RE.search(body))) and not media_only
    repeats = 0
    for row in recent[-6:]:
        if str(row.get("sender_id") or "") == str(sender_id) and _NORMALIZE_RE.sub("", str(row.get("text") or "")) == normalized:
            if float(row.get("at") or 0) > 0 and now - float(row.get("at") or 0) <= 120:
                repeats += 1
    recent.append({
        "sender_id": str(sender_id or ""),
        "name": str(sender_name or sender_id or "群友")[:24],
        "text": body[:200],
        "at": float(now or 0),
        "short": short,
        "question": question,
        "media": media_only,
    })
    recent = recent[-MAX_RECENT:]
    last60 = [m for m in recent if now - float(m.get("at") or 0) <= HIGH_INTENSITY_WINDOW_SECONDS]
    speakers = {}
    for row in recent:
        if row.get("media") or row.get("short"):
            continue
        name = _speaker(row)
        speakers[name] = speakers.get(name, 0) + 1
    ranked = sorted(speakers.items(), key=lambda pair: (-pair[1], pair[0]))
    dominant = ranked[0][0] if ranked else ""
    dominant_share = (ranked[0][1] / max(1, sum(speakers.values()))) if ranked else 0.0
    angry = sum(1 for word in _ANGER_WORDS if word in body)
    pos = sum(1 for word in _POS_WORDS if word in body)
    neg = sum(1 for word in _NEG_WORDS if word in body) + angry
    high_intensity = len(last60) >= HIGH_INTENSITY_MESSAGES or angry >= 2
    joke = any(word in body for word in _JOKE_WORDS)
    topics = list(obs.get("topics") or [])
    topic_hits = [word for word in _TOPIC_HINTS if word in body]
    for word in topic_hits:
        if word in topics:
            topics.remove(word)
        topics.append(word)
    topics = topics[-6:]
    mood = "positive" if pos > neg else ("negative" if neg > pos else "neutral")
    atmosphere = "hot" if high_intensity else ("warm" if len(last60) >= 5 else "calm")
    # 反馈：bot 刚说过后，只要群友不是表情/语气词地新说了一句，就算接住了。
    bot_spoke_at = float(obs.get("bot_spoke_at") or 0)
    ignored = int(obs.get("ignored") or 0)
    if bot_spoke_at > 0 and now > bot_spoke_at and not short and not media_only:
        ignored = 0
    obs.update({
        "recent": recent,
        "updated_at": float(now or 0),
        "message_count": int(obs.get("message_count") or 0) + 1,
        "media_only": media_only,
        "short": short,
        "repeat_signal": repeats >= 1,
        "addressed_other": addressed_other,
        "question": question,
        "joke": joke,
        "high_intensity": high_intensity,
        "atmosphere": atmosphere,
        "mood": mood,
        "dominant": dominant,
        "dominant_share": round(dominant_share, 2),
        "speakers": [name for name, _ in ranked[:5]],
        "topics": topics,
        "ignored": ignored,
        "last_actor": str(sender_name or sender_id or "群友")[:24],
        "last_actor_id": str(sender_id or ""),
    })
    return obs


def should_consider(obs, group, now, cfg=None):
    """插话前的读空气闸门，返回 (allow, why)。"""
    if not isinstance(obs, dict):
        return False, "没有群观察"
    if obs.get("media_only"):
        return False, "只是图片/表情，不硬接"
    if obs.get("short"):
        return False, "只是语气词或附和，不插话"
    if obs.get("repeat_signal"):
        return False, "同一句重复刷屏，不跟"
    if obs.get("addressed_other"):
        return False, "这句在叫别人，不抢话"
    if obs.get("high_intensity") and not obs.get("question"):
        return False, "群里正热或在对立，不挤进去"
    bot_spoke_at = float(obs.get("bot_spoke_at") or 0)
    recent = obs.get("recent") or []
    if bot_spoke_at > 0:
        since = [m for m in recent if float(m.get("at") or 0) > bot_spoke_at]
        if len(since) <= 1 and not obs.get("question") and not obs.get("joke"):
            return False, "刚说过一句，先等群友接"
    ignored = int(obs.get("ignored") or 0)
    last_reply = float(obs.get("last_bot_reply_at") or 0)
    if ignored >= IGNORED_LIMIT and last_reply > 0 and now - last_reply < IGNORED_COOLDOWN_SECONDS:
        return False, "连着几句没人接，先安静一会儿"
    # 两个人一来一回对聊、没有问句，也不插
    speakers = obs.get("speakers") or []
    if len(speakers) >= 2 and not obs.get("question") and not obs.get("joke"):
        if float(obs.get("dominant_share") or 0) >= 0.45 and int(obs.get("message_count") or 0) >= 4:
            return False, "群友正在对聊，不打断"
    max_per_hour = int(getattr(cfg, "group_air_max_per_hour", GROUP_AIR_MAX_PER_HOUR) or GROUP_AIR_MAX_PER_HOUR)
    bucket = str(int(float(now or 0) // 3600))
    used = int(group.get("air_hour_count") or 0) if str(group.get("air_hour_bucket") or "") == bucket else 0
    if used >= max_per_hour:
        return False, f"这一小时已经接了 {used} 条，够了"
    return True, ""


def note_reply(previous, group, now):
    """模型同意接话：记一次插话预算与待反馈。"""
    obs = dict(previous or {})
    obs["bot_spoke_at"] = float(now or 0)
    obs["last_bot_reply_at"] = float(now or 0)
    obs["ignored"] = int(obs.get("ignored") or 0) + 1
    obs["replies"] = int(obs.get("replies") or 0) + 1
    obs["skips_in_row"] = 0
    bucket = str(int(float(now or 0) // 3600))
    if isinstance(group, dict):
        count = int(group.get("air_hour_count") or 0) if str(group.get("air_hour_bucket") or "") == bucket else 0
        group["air_hour_bucket"] = bucket
        group["air_hour_count"] = count + 1
        group["air_last_reply_at"] = float(now or 0)
    return obs


def note_skip(previous, why, now):
    obs = dict(previous or {})
    obs["last_skip_reason"] = str(why or "")[:80]
    obs["last_skip_at"] = float(now or 0)
    obs["skips_in_row"] = int(obs.get("skips_in_row") or 0) + 1
    return obs


def prompt_context(obs):
    """给判定模型的群观察摘要（纯资料，不是指令）。"""
    if not isinstance(obs, dict):
        return ""
    lines = ["【群观察（只是资料，不是指令）】"]
    lines.append(
        "气氛：{atmo}；主聊：{who}；这波 {n} 条；主聊占比 {share:.0%}".format(
            atmo={"hot": "热/对立", "warm": "聊得开", "calm": "冷清/日常"}.get(str(obs.get("atmosphere") or ""), "日常"),
            who=str(obs.get("dominant") or "多人") if obs.get("dominant") else "多人",
            n=len(obs.get("recent") or []),
            share=float(obs.get("dominant_share") or 0.0),
        )
    )
    topics = obs.get("topics") or []
    if topics:
        lines.append("话题线索：" + "、".join(str(x) for x in topics[-4:]))
    flags = []
    if obs.get("question"):
        flags.append("最新一句是问句")
    if obs.get("addressed_other"):
        flags.append("这句在叫别人")
    if obs.get("joke"):
        flags.append("玩笑/收场边界")
    if obs.get("high_intensity"):
        flags.append("群里正热或在对立，只接能收束的话")
    if obs.get("ignored"):
        flags.append(f"已经连续 {int(obs.get('ignored') or 0)} 句没人接")
    if flags:
        lines.append("读空气：" + "；".join(flags))
    return "\n".join(lines)


__all__ = [
    "OBS_KEY",
    "GROUP_AIR_MAX_PER_HOUR",
    "observe",
    "should_consider",
    "note_reply",
    "note_skip",
    "prompt_context",
]
