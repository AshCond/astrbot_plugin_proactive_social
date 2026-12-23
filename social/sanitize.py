"""入口清洗：把框架注入的内容从「用户说的话」里摘出去。

为什么必须有这一步
----------------
`event.message_str` 不保证只有用户打的字。装了几个插件之后，一条消息里可能夹着：

* Humanoid Core 追加的**身体事实块**——`〔她的身体与生活 v10 uid=xxx〕` 开头，
  后面整段都是关于「她自己」的事实（Core 的 `main.py:126` 写得很清楚：
  「事实块走的是用户消息后面」）；
* AstrBot 或其它插件塞的 `<system_reminder>…</system_reminder>`。

而本插件把 `message_str` **原样**存进 state（`last_message`、`conversation`、
话题提取的输入、给生成器的「对方最后说的是」）。于是三件事同时出错：

1. 下一轮主动消息的提示词里会出现「TA 刚才说：……〔她的身体与生活 v10〕」，
   模型会把一份关于**她自己**的说明书当成对方说的话；
2. 话题与时间锚点提取会把块里的「今天是……」当成用户内容，凭空多出一条由头；
3. 旧块里的版本号与当前状态冲突（v10 的「她刚睡醒」和现在的实际状态同时成立）。

Core 自己清理历史时用的规则就一条：**从 `〔她的身体与生活` 这个标记处截断**
（`humanoid/prompt_builder.py` 的 `MARK_PREFIX`）。这里沿用同一条，不另造标准——
两边认的是同一个标记，改一处不会让另一处失效。

## 清洗强度
只认**已知的、明确的**框架标记，不做「看起来像系统提示就删」那种启发式判断：
删错了就是吞掉用户真说的话，那比留着噪音严重得多。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List

# Humanoid Core 的身体事实块标记。只认这个前缀（含版本号与 uid 变体），
# 与 Core 侧 MARK_PREFIX 同源。
# ── 通用「成对尖括号块」 ───────────────────────────────────────────
#
# 逐个记插件名是打地鼠：这个容器里 8 个插件往同一份 prompt 里塞东西，本版清理时
# 已经见过两种（Core 的〔〕块、system_reminder），下一次又冒出来第三个
# （`<MemoryCompanion-Context>`）。而它们都是**成对尖括号包起来的一整块**。
#
# 所以改成一条通吃：**带名字的尖括号块**一律去掉。只认「成对闭合」的——
# 半截尖括号（`<3`、`<=`）不匹配，照常留在正文里。
#
# 但不能连用户粘贴的 HTML/代码一起吞：`<div>…</div>`、`<pre>代码</pre>` 也是
# 成对闭合，旧实现无条件 sub 掉，用户发来的整段代码就没了（P2-08）。框架注入的
# 标签名有共同形状——带 `-`/`_`/`.`/`:` 的复合名，或含大写字母（插件名/类名，
# 如 `MemoryCompanion-Context`、`FooBarPluginContext`）；普通 HTML 标签全是
# 小写单词。判据落在标签名上，不落在「像不像 HTML」上。
_GENERIC_BLOCK = re.compile(
    r"<([A-Za-z][A-Za-z0-9_.:-]{2,40})\b[^>]*>.*?</\1\s*>", re.S | re.I
)
_FRAME_TAG_SHAPE = re.compile(r"[-_.:]|[A-Z]")


def _strip_framework_block(m: "re.Match[str]") -> str:
    """只删「框架形状」的成对块；普通小写 HTML 标签原样保留。"""
    if _FRAME_TAG_SHAPE.search(m.group(1)):
        return ""
    return m.group(0)
# 同理，方括号块。Core 的事实块是〔〕不是 []，但别的插件未必。
#
# ⚠️ **只在整行只有这一个块时才删。** `【】` 与 `〔〕` 在中文里是**正常的强调**
# （「我【真的】很累」「他说【明天】见」「我〔估计〕要迟到了」），无差别删除会把
# 用户真说的话改掉——而本模块自述「删错了就是吞掉用户真说的话，那比留着噪音严重
# 得多」。原来的正则还会跨类型配对（`【a〕` 也算一块）并把同一句里多处块全删。
# 框架注入的块总是**独占一行**（Core 的事实块就是「标记 + 换行 + 正文」），
# 所以判据落在「整行只有一个块」上，句中的强调一律保留。
_GENERIC_BRACKET_LINE = re.compile(
    r"(?m)^[ \t]*[\u3014\u3015\u3010\u3011][^\u3014\u3015\u3010\u3011\n]{1,40}"
    r"[\u3014\u3015\u3010\u3011][ \t]*$"
)

# 兜底：这些只可能出现在框架注入的文本里，正文里出现就是被污染了。
# 逐个记特征也是地鼠，但这条**很便宜**——只在清洗之后扫一遍正文，命中就截断。
# 只列**足够特异**的特征：像「uid=」「今天是20」这种真人也会写的子串不列，
# 否则用户一句「今天是2026年…」就会被从那里截断、甚至整条丢掉。
_FRAME_MARKERS = (
    "uid=webchat", "〔她的身体与生活",
    "你现在在想要不要", "这是一个[插件", "retrieval_intent",
)

CORE_BLOCK_MARK = "〔她的身体与生活"

# 框架/模型接口失败时吐出来的“回复”不是她说过的话；只认足够特异的固定文案。
ERROR_REPLY_MARKERS = (
    "全局联系错误",
    "稍后或等待",
    "error occurred while processing agent request",
    "all providers are unavailable",
    "no available provider",
    "llm 请求失败",
    "模型调用失败",
    "api 调用失败",
)
_PLACEHOLDER_MARKERS = (
    "model response will be rendered here",
    "response will be rendered here",
    "will be rendered here",
)
_CN_NUMBER = r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百半几]+)"
_SHORT_DURATION = re.compile(
    r"(?:(?:快|快有|将近|足足|整整|差不多|隔了|走了|离开了|消失|失踪|连着|连续)\s*)?"
    + _CN_NUMBER
    + r"\s*个?\s*(?:多\s*)?(?:小时|钟头|分钟)\s*(?:多|左右|以上)?(?:了)?"
)
_DAY_DURATION = re.compile(
    r"(?:隔了|走了|离开了|消失了|失踪了|没见|没聊|没回|整整|足足|连着|连续|快|将近|差不多)\s*"
    + _CN_NUMBER
    + r"\s*个?\s*天\s*(?:多|左右|了)?"
)
_DAY_BARE = re.compile(
    _CN_NUMBER + r"\s*个?\s*天(?=(?:没|才|都|还|多|左右|了))"
)
_GAP_CONTEXT_RE = re.compile(
    r"走|离开|出去|回来|隔|没见|没聊|没回|不在|消失|失踪|去哪|哪儿|哪了|哪去|"
    r"去向|交代|糊弄|不打自招|追问|空档|"
    r"那(?:[一二两三四五六七八九十\d]+)\s*个?\s*(?:小时|钟头)"
)
_GAP_CONTEXT_SPAN = 24
_DURATION_PATTERNS = (_SHORT_DURATION, _DAY_DURATION, _DAY_BARE)


def _is_gap_context(text: str, match: "re.Match[str]") -> bool:
    window = text[max(0, match.start() - _GAP_CONTEXT_SPAN): match.end() + _GAP_CONTEXT_SPAN]
    return bool(_GAP_CONTEXT_RE.search(window))


def is_error_reply(text: Any) -> bool:
    """Return whether text is a framework/provider failure notice, not speech."""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in ERROR_REPLY_MARKERS)


def is_unusable_reply(text: Any) -> bool:
    """渲染占位符、框架报错文案都不是她真正说出口的话。"""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return (
        any(marker in low for marker in ERROR_REPLY_MARKERS)
        or any(marker in low for marker in _PLACEHOLDER_MARKERS)
    )


def contains_gap_duration(text: Any) -> bool:
    """Whether text contains a concrete gap/time-span phrase."""
    out = str(text or "")
    if not out:
        return False
    return bool(
        _SHORT_DURATION.search(out)
        or _DAY_DURATION.search(out)
        or _DAY_BARE.search(out)
    )


def has_stale_gap_mention(text: Any) -> bool:
    """Only absence/return duration phrases, not normal sleep/work durations."""
    out = str(text or "")
    if not out:
        return False
    for pattern in _DURATION_PATTERNS:
        for match in pattern.finditer(out):
            if _is_gap_context(out, match):
                return True
    return False


def neutralize_stale_gap_mentions(text: Any) -> str:
    """Replace only absence/return duration phrases with 「很久」. Idempotent."""
    out = str(text or "")
    if not out:
        return out
    for pattern in _DURATION_PATTERNS:
        out = pattern.sub(
            lambda match: "很久" if _is_gap_context(out, match) else match.group(0),
            out,
        )
    return out


def sanitize_her_prompt_text(text: Any) -> str:
    """Prepare her past speech for prompt injection; empty means unusable."""
    raw = str(text or "").strip()
    if not raw or is_unusable_reply(raw):
        return ""
    return neutralize_stale_gap_mentions(raw)


def sanitize_prompt_target(u_copy: Dict[str, Any]) -> None:
    """Neutralize her old-ish prompt fields on a generation copy in place."""
    if not isinstance(u_copy, dict):
        return
    if "last_spoken_text" in u_copy:
        u_copy["last_spoken_text"] = sanitize_her_prompt_text(
            u_copy.get("last_spoken_text")
        )
    recent = u_copy.get("_recent_proactive")
    if isinstance(recent, list):
        u_copy["_recent_proactive"] = [
            cleaned
            for cleaned in (sanitize_her_prompt_text(x) for x in recent)
            if cleaned
        ]


def _is_outgoing_row(item: Dict[str, Any]) -> bool:
    role = str(item.get("dir") or item.get("role") or "").strip().lower()
    return role in ("out", "assistant", "bot")

# 事实块的**块头**：`〔她的身体与生活 v10 uid=xxx〕`。Core 的块是「块头 + 换行 + 事实」。
_CORE_BLOCK_HEAD = re.compile(r"〔她的身体与生活[^〕\n]{0,40}〕")

# 整块剥掉的标签。必须成对闭合才算，不闭合的留着（可能是用户在聊这段文字本身）。
_TAG_BLOCKS = (
    re.compile(r"<system_reminder\b[^>]*>.*?</system_reminder\s*>", re.S | re.I),
    re.compile(r"<system_reminder\b[^>]*/>", re.I),
    # AstrBot 的 @ 提及标记：不是用户打的字
    re.compile(r"\[At:[^\]]{0,64}\]", re.I),
)

# 清洗后残留的连续空行压成一行
_BLANK_RUN = re.compile(r"\n{3,}")

# 主动社交插件自己注入的「模拟用户消息」标记。这类文本不是对方说的话，
# 不能作为对话证据或上下文再次喂给模型（否则旧处境会被当成新来话层层嵌套）。
_SIMULATED_TRIGGER_MARKERS = (
    "【角色自己的起念背景",
    "【起念依据｜内部背景",
)


def is_simulated_trigger_text(text: Any) -> bool:
    raw = str(text or "")
    return any(marker in raw for marker in _SIMULATED_TRIGGER_MARKERS)


def sanitize_incoming(text: Any) -> str:
    """把一条「用户发来的消息」洗成真正的用户正文。

    Args:
        text: 原始 message_str / 会话库里的历史正文

    Returns:
        清洗后的正文；清洗后为空则返回空串（调用方据此认为这条没有实质内容）
    """
    if not isinstance(text, str):
        return ""
    out = text

    # 1) 身体事实块：从标记处**截断**，后面整段都是框架内容。
    #    Core 也是这么清的（`main.py:126` 的 find + rstrip）。
    #
    #    ⚠️ 只在**块头后面就是换行**（或块头就是这条的结尾）时才向后全切。
    #    用户在正文里引用这个标记时（`〔她的身体与生活 v10〕我很好`）只摘掉块头本身，
    #    否则一条正常消息会被整条吞掉：清洗后为空 → `looks_like_framework_only` 为真
    #    → 这条消息**根本不会被建档**，下一轮主动消息里「对方最后说的是」还停在上一句。
    idx = out.find(CORE_BLOCK_MARK)
    if idx >= 0:
        head = _CORE_BLOCK_HEAD.match(out, idx)
        after = out[head.end():] if head else ""
        at_line_start = idx == 0 or out[idx - 1] == "\n"
        if at_line_start and (not after or after.startswith("\n")):
            out = out[:idx]
        elif head:
            out = out[:idx] + after

    # 2) 成对的框架标签：整块删掉
    for pat in _TAG_BLOCKS:
        out = pat.sub("", out)

    # 3) 任何带名字的尖括号块。这一步是**兜底**，不是逐个记插件名：逐个记是打地鼠，
    #    这个容器里 8 个插件抢同一份 prompt，上一版清理时已经见过
    #    `<system_reminder>`，又冒出来 `<MemoryCompanion-Context>`。成对闭合是它们的
    #    共同形状。半截尖括号（<3、<=）不匹配，照常留在正文里；普通小写 HTML 标签
    #    （div/pre/code）也不匹配「框架形状」，用户粘贴的代码不会被吞（P2-08）。
    out = _GENERIC_BLOCK.sub(_strip_framework_block, out)
    out = _GENERIC_BRACKET_LINE.sub("", out)

    out = out.replace("\r\n", "\n").replace("\r", "\n")
    out = _BLANK_RUN.sub("\n\n", out)

    # 4) 最后一层：正文里还留着只可能来自框架的特征，就从这里截断。
    #    上面几步都是「按块剥」，这一道是**认内容**——万一下一个插件用了我们没见过的
    #    块形状，只要它带着这些特征之一，正文就不会带着它进下一轮。
    #
    #    ⚠️ 只在标记**前面已经有正文**时截断（`i > 0`）。这个不对称是刻意的：
    #      · `这句还行 uid=webchat 后面是框架` -> `这句还行`
    #        典型的泄漏形状：框架内容被**追加**在真实消息之后，从这里往后都是垃圾。
    #      · `uid=webchat 是什么` / `retrieval_intent 是什么意思`
    #        消息**本身以标记开头**，更可能是用户在问/引用这个词。
    #        无条件 `find` + 向后全切会把这类消息整条吞成 `''`，而清洗后为空会让
    #        `looks_like_framework_only` 为真 → 这条消息**根本不被建档**，
    #        下一轮主动消息里「对方最后说的是」还停在上一句。
    #    两种代价不对称：留下一个框架词只是让提示词脏一点；吞掉用户一句话是记忆出错。
    for marker in _FRAME_MARKERS:
        i = out.find(marker)
        if i > 0:
            out = out[:i]
    out = _BLANK_RUN.sub("\n\n", out)
    return out.strip()


def looks_like_framework_only(text: Any) -> bool:
    """整条消息清洗完就没了 —— 说明这条其实只有框架内容，不该建档。

    这种情况在开了 Core 又发生消息合并时很常见：合并进来的可能只有事实块。
    """
    original = text if isinstance(text, str) else ""
    return bool(original.strip()) and not sanitize_incoming(original)


def sanitize_user_record(u: Dict[str, Any]) -> bool:
    """就地洗一个用户记录里的所有正文。返回是否改动了什么。

    迁移用：盘上已经存着的那些是清洗规则上线之前录进去的。
    """
    changed = False

    text = sanitize_incoming(u.get("last_message"))
    if text != u.get("last_message"):
        u["last_message"] = text
        changed = True

    if "pending_proactive_context" in u:
        u.pop("pending_proactive_context", None)
        changed = True

    conv = u.get("conversation")
    if isinstance(conv, list):
        kept: List[Dict[str, Any]] = []
        for item in conv:
            if not isinstance(item, dict):
                changed = True
                continue
            text = sanitize_incoming(item.get("text"))
            if text != item.get("text"):
                item["text"] = text
                changed = True
            # 清洗后变空的条目直接去掉；她自己那条是框架报错/占位符也去掉，
            # 别让接口错误在下一轮当成“她说过的话”喂回模型。
            if not str(item.get("text", "") or "").strip():
                changed = True
                continue
            if _is_outgoing_row(item) and is_unusable_reply(item.get("text")):
                changed = True
                continue
            if _is_outgoing_row(item):
                old_gap = neutralize_stale_gap_mentions(item.get("text"))
                if old_gap != item.get("text"):
                    item["text"] = old_gap
                    changed = True
            kept.append(item)
        if len(kept) != len(conv):
            u["conversation"] = kept
            changed = True

    log = u.get("proactive_log")
    if isinstance(log, list):
        kept_log = []
        for item in log:
            if not isinstance(item, dict):
                kept_log.append(item)
                continue
            text = sanitize_incoming(item.get("text"))
            if text != item.get("text"):
                item["text"] = text
                changed = True
            if is_unusable_reply(text):
                changed = True
                continue
            cleaned_log = neutralize_stale_gap_mentions(text)
            if cleaned_log != text:
                item["text"] = cleaned_log
                changed = True
            kept_log.append(item)
        if len(kept_log) != len(log):
            u["proactive_log"] = kept_log
            changed = True

    for key in ("last_spoken_text",):
        value = u.get(key)
        if not isinstance(value, str):
            continue
        if is_unusable_reply(value):
            u[key] = ""
            changed = True
            continue
        cleaned_value = neutralize_stale_gap_mentions(value)
        if cleaned_value != value:
            u[key] = cleaned_value
            changed = True
    mind_state = u.get("mind_state")
    if isinstance(mind_state, dict):
        value = mind_state.get("last_sent_text")
        if isinstance(value, str):
            if is_unusable_reply(value):
                mind_state["last_sent_text"] = ""
                changed = True
            else:
                cleaned_value = neutralize_stale_gap_mentions(value)
                if cleaned_value != value:
                    mind_state["last_sent_text"] = cleaned_value
                    changed = True

    # 话题是从正文里提的，污染过的正文提出来的话题同样该清一遍
    topics = u.get("topics")
    if isinstance(topics, list):
        cleaned_topics = []
        for t in topics:
            t = sanitize_incoming(t) if isinstance(t, str) else t
            if (isinstance(t, str) and t.strip()
                    and not is_unusable_reply(t) and t not in cleaned_topics):
                cleaned_topics.append(t)
        if cleaned_topics != topics:
            u["topics"] = cleaned_topics
            changed = True
        # `topic_seen_at`（v1.28.7）跟着清：不清的话，被洗掉的话题在这里留一个
        # 孤儿时间戳，而由头派生只从 `topics` 取话题——孤儿永远用不上，
        # 却让这个 dict 按「曾经见过的所有话题」增长。
        seen = u.get("topic_seen_at")
        if isinstance(seen, dict) and seen:
            live = {t for t in cleaned_topics if isinstance(t, str)}
            kept = {k: v for k, v in seen.items() if k in live}
            if kept != seen:
                u["topic_seen_at"] = kept
                changed = True

    return changed


def sanitize_state(state: Dict[str, Any]) -> int:
    """就地洗整个 state。返回被清洗的用户条数。"""
    bots = state.get("bots")
    if not isinstance(bots, dict):
        return 0
    touched = 0
    for bot in bots.values():
        if not isinstance(bot, dict):
            continue
        users = bot.get("users")
        if not isinstance(users, dict):
            continue
        for u in users.values():
            if isinstance(u, dict) and sanitize_user_record(u):
                touched += 1
    return touched
