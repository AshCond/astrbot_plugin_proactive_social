"""v5.5.5：主动消息上下文链路的回归测试。

覆盖线上真实格式：
1. `_brief_context_lines(include_day=True)` 把日程拼成「今天: 刚做过…；正在…」一整行，
   有最近真实对话时必须整段日程都不进 prompt（5.5.4 只过滤以「正在 」开头的整行，
   在线上从未命中）。
2. 其他插件的指令（如关系插件的「设置关系 恋人」）被框架剪掉 `/` 后会被记进
   对话账本，不能当「最近真实对话」喂回模型。
3. 有最近真实对话时，念头构造不再拿日程活动当由头。
"""

from __future__ import annotations

import asyncio
import json
import time
import types
import unittest
from datetime import datetime

from social import commands as command_detect
from social import private_turn, reasoning, thoughts
from social.engine import SocialEngine, _looks_like_command
from social.sanitize import is_simulated_trigger_text, sanitize_incoming


class _ProdEngine:
    _brief_context_lines = staticmethod(SocialEngine._brief_context_lines)

    def _moment_of(self, bid, now):
        return datetime.fromtimestamp(now)

    def log(self, message):
        pass


def _brief():
    return {
        "her": {"char_name": "娜莉灵", "persona_label": "娜莉灵"},
        "routine": {"night_start_hour": 23, "night_end_hour": 6},
        "day": {
            "done": ["把冷粥热上"],
            "doing": "从床上起来走到窗边",
            "next": ["出门"],
        },
    }


class ProactiveContextChainTest(unittest.TestCase):
    def _compose(self, conversation):
        thought = types.SimpleNamespace(
            summary="略显疲惫", source="手动触发", kind="conversation"
        )
        u_copy = {
            "name": "阿明",
            "conversation": conversation,
            "_brief": _brief(),
        }
        return thoughts.compose_simulated_message(
            _ProdEngine(), thought=thought, u_copy=u_copy, u={}, now=1_000_000.0,
            bid="b", uid="u",
        )

    def test_joined_brief_day_is_dropped_when_recent_conversation_exists(self):
        prompt = self._compose([
            {"dir": "in", "text": "好 宝宝睡"},
            {"dir": "out", "text": "嗯…我这就睡"},
        ])
        # 整段日程（刚做过/正在/接下来）都不该进 prompt。
        self.assertNotIn("今天:", prompt)
        self.assertNotIn("从床上起来走到窗边", prompt)
        self.assertNotIn("把冷粥热上", prompt)
        # 身份与作息仍保留，不是把整段 brief 都删掉。
        self.assertIn("我的名字: 娜莉灵", prompt)
        self.assertIn("23 点到 6 点休息", prompt)

    def test_joined_brief_day_still_available_without_conversation(self):
        prompt = self._compose([])
        self.assertIn("今天:", prompt)
        self.assertIn("正在 从床上起来走到窗边", prompt)

    def test_other_plugin_command_rows_are_not_recent_dialogue(self):
        old_cache = command_detect._cache
        command_detect._cache = (time.monotonic(), ("设置关系", "关系备注"), 2)
        try:
            rows = thoughts._conversation_rows({
                "conversation": [
                    {"dir": "in", "text": "好 宝宝睡"},
                    {"dir": "in", "text": "设置关系 恋人"},
                    {"dir": "in", "text": "关系备注 宝宝"},
                ]
            })
            self.assertEqual([r["text"] for r in rows], ["好 宝宝睡"])
            self.assertTrue(command_detect.is_command_text("设置关系 恋人"))
            self.assertFalse(command_detect.is_command_text("好 宝宝睡"))
        finally:
            command_detect._cache = old_cache

    def test_looks_like_command_uses_registered_plugin_commands(self):
        old_cache = command_detect._cache
        command_detect._cache = (time.monotonic(), ("设置关系",), 1)
        try:
            event = types.SimpleNamespace(is_at_or_wake_command=True)
            self.assertTrue(_looks_like_command(event, "设置关系 恋人", "设置关系 恋人"))
            self.assertFalse(_looks_like_command(event, "好 宝宝睡", "好 宝宝睡"))
        finally:
            command_detect._cache = old_cache

    def test_simulated_prompt_survives_sanitize_and_is_still_detected(self):
        prompt = (
            "【角色自己的起念背景，不是对方消息，也不是要照念的台词。】\n"
            "现在是 2026-12-30 06:04。\n"
            "你这边：我的名字: 娜莉灵。\n"
            "你们最近真实的对话（括号里是她那边的本地时间）：\n"
            "  对方：好 宝宝睡\n"
            "请以娜莉灵平时的样子，先接最近真实对话里停下的地方，自然地对宝宝开口。"
        )
        cleaned = sanitize_incoming(prompt)
        self.assertNotIn("【角色自己的起念背景", cleaned)
        self.assertTrue(is_simulated_trigger_text(cleaned))
        rows = thoughts._conversation_rows({
            "conversation": [{"dir": "in", "text": cleaned}]
        })
        self.assertEqual(rows, [])

    def test_cleanup_removes_simulated_user_message_with_injected_parts(self):
        class _Conv:
            history = json.dumps([
                {"role": "user", "content": [
                    {"type": "text", "text": "SIM PROMPT BODY"},
                    {"type": "text", "text": "injected memory/kb part"},
                ]},
                {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
                {"role": "user", "content": [{"type": "text", "text": "real user"}]},
            ], ensure_ascii=False)

        class _CM:
            updated = None

            async def get_curr_conversation_id(self, umo):
                return "c1"

            async def get_conversation(self, umo, cid):
                return _Conv()

            async def update_conversation(self, umo, cid, history=None):
                self.updated = history

        class _Eng:
            _history_content_text = staticmethod(SocialEngine._history_content_text)

            def __init__(self):
                self.context = types.SimpleNamespace(conversation_manager=_CM())

        eng = _Eng()
        ok = asyncio.run(
            SocialEngine._forget_simulated_trigger_message(eng, "u:1", "SIM PROMPT BODY")
        )
        self.assertTrue(ok)
        left = eng.context.conversation_manager.updated
        self.assertEqual([m["role"] for m in left], ["assistant", "user"])
        self.assertEqual(left[-1]["content"][0]["text"], "real user")

    def test_cleanup_by_marker_removes_old_simulated_prompt_rows(self):
        class _Conv:
            history = json.dumps([
                {"role": "user", "content": [
                    {"type": "text", "text": "【角色自己的起念背景，不是对方消息，也不是要照念的台词。】\n现在是 06:04。"},
                    {"type": "text", "text": "injected part"},
                ]},
                {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
                {"role": "user", "content": "真实用户消息"},
            ], ensure_ascii=False)

        class _CM:
            updated = None

            async def get_curr_conversation_id(self, umo):
                return "c1"

            async def get_conversation(self, umo, cid):
                return _Conv()

            async def update_conversation(self, umo, cid, history=None):
                self.updated = history

        class _Eng:
            _history_content_text = staticmethod(SocialEngine._history_content_text)

            def __init__(self):
                self.context = types.SimpleNamespace(conversation_manager=_CM())

        eng = _Eng()
        ok = asyncio.run(
            SocialEngine._forget_simulated_trigger_message(eng, "u:1", "")
        )
        self.assertTrue(ok)
        left = eng.context.conversation_manager.updated
        self.assertEqual([m["role"] for m in left], ["assistant", "user"])
        self.assertEqual(left[-1]["content"], "真实用户消息")

    def test_session_history_skips_raw_simulated_prompt(self):
        class _Conv:
            history = json.dumps([
                {"role": "user", "content": [
                    {"type": "text", "text": "【角色自己的起念背景，不是对方消息，也不是要照念的台词。】\n现在是 06:04。"},
                    {"type": "text", "text": "【起念依据｜内部背景，不是台词】\n略显疲惫"},
                ]},
                {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
                {"role": "user", "content": "真实用户消息"},
            ], ensure_ascii=False)

        class _CM:
            async def get_curr_conversation_id(self, umo):
                return "c1"

            async def get_conversation(self, umo, cid):
                return _Conv()

        eng = types.SimpleNamespace(
            cfg=types.SimpleNamespace(context_inject_count=8),
            context=types.SimpleNamespace(conversation_manager=_CM()),
        )
        rows = asyncio.run(SocialEngine._load_session_history(eng, "u:1"))
        self.assertEqual([r["text"] for r in rows], ["reply", "真实用户消息"])

    def test_user_sleep_or_leave_closes_conversation(self):
        self.assertTrue(reasoning.conversation_closed({
            "last_message": "配置自检 宝宝",
            "conversation": [
                {"dir": "in", "text": "好 宝宝睡", "ts": 100},
                {"dir": "in", "text": "触发社交 恋人", "ts": 101},
                {"dir": "in", "text": "配置自检 宝宝", "ts": 102},
            ],
        }))
        self.assertTrue(reasoning.conversation_closed({
            "last_message": "走啦 宝宝（亲你一口）",
        }))
        self.assertFalse(reasoning.conversation_closed({
            "last_message": "你睡了吗？",
        }))
        self.assertFalse(reasoning.conversation_closed({
            "last_message": "今天天气不错",
        }))

    def test_unanswered_proactive_is_detected_until_user_replies(self):
        self.assertTrue(private_turn.proactive_unanswered({
            "last_proactive_sent": 1000.0,
            "last_proactive_replied": False,
            "last_seen": 900.0,
        }))
        self.assertFalse(private_turn.proactive_unanswered({
            "last_proactive_sent": 1000.0,
            "last_proactive_replied": False,
            "last_seen": 1100.0,
        }))
        self.assertFalse(private_turn.proactive_unanswered({
            "last_proactive_sent": 1000.0,
            "last_proactive_replied": True,
            "last_seen": 900.0,
        }))

    def test_attention_question_detection(self):
        for text in (
            "（伸懒腰）宝宝醒了没❤️",
            "宝宝还醒着？",
            "宝宝那边暖着吗",
            "在干嘛呀",
            "陪我说会儿话嘛",
        ):
            with self.subTest(text=text):
                self.assertTrue(private_turn.is_attention_question(text))
        for text in (
            "（把碗推开）面吃完了，脑袋还晕乎乎的。",
            "窗外下雨了，我刚把粥热上。",
        ):
            with self.subTest(text=text):
                self.assertFalse(private_turn.is_attention_question(text))

    def test_preset_source_is_not_mislabeled_as_manual_trigger(self):
        thought = thoughts.build_thought(
            _ProdEngine(), bid="b", uid="u", u={},
            u_copy={"name": "阿明", "conversation": []},
            preset=("开口原因", {"category": "anchor", "about": "略显疲惫"}),
            now=1_000_000.0,
        )
        self.assertIsNotNone(thought)
        self.assertEqual(thought.source, "由头")
        self.assertNotEqual(thought.source, "手动触发")

    def test_thought_does_not_use_schedule_when_recent_conversation_exists(self):
        u_copy = {
            "name": "阿明",
            "conversation": [{"dir": "in", "text": "好 宝宝睡"}],
            "_brief": _brief(),
        }
        thought = thoughts.build_thought(
            _ProdEngine(), bid="b", uid="u", u={}, u_copy=u_copy, now=1_000_000.0,
        )
        self.assertIsNotNone(thought)
        self.assertNotEqual(thought.source, "她正在过自己的生活")
        self.assertNotIn("从床上起来走到窗边", thought.summary)


if __name__ == "__main__":
    unittest.main()
