"""v5.5.4：主动消息先接最近真实对话，不让日程「正在做」盖过刚发生的事。"""

from __future__ import annotations

import types
import unittest
from datetime import datetime

from social import thoughts


class _Engine:
    def _moment_of(self, bid, now):
        return datetime.fromtimestamp(now)

    def log(self, message):
        pass


class SimulatedContextPriorityTest(unittest.TestCase):
    def _compose(self, conversation):
        thought = types.SimpleNamespace(
            summary="那就捏捏奶子 明天给好不好？", source="说好的事", kind="promise"
        )
        u_copy = {
            "name": "阿明",
            "conversation": conversation,
            "_brief": {"day": {"doing": "从床上起来走到窗边"}},
        }
        return thoughts.compose_simulated_message(
            _Engine(), thought=thought, u_copy=u_copy, u={}, now=1_000_000.0,
            bid="b", uid="u",
        )

    def test_recent_conversation_wins_over_schedule_activity(self):
        prompt = self._compose([
            {"dir": "in", "text": "好啦~眼闭上~"},
            {"dir": "out", "text": "（眼皮乖乖合上）好啦…真困了"},
        ])
        self.assertNotIn("正在 从床上起来走到窗边", prompt)
        self.assertIn("先接最近真实对话里停下的地方", prompt)
        self.assertNotIn("优先结合你此刻真实的日程/状态", prompt)
        self.assertIn("不要因为日程里写了别的活动就突然换场景", prompt)
        self.assertIn("不要为了变化编造新经历", prompt)
        self.assertIn("起念依据", prompt)

    def test_schedule_activity_still_available_without_recent_conversation(self):
        prompt = self._compose([])
        self.assertIn("正在 从床上起来走到窗边", prompt)


if __name__ == "__main__":
    unittest.main()
