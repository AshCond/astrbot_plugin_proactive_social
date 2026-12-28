"""v5.5.3：群聊读空气接话的触发提示与配置读取。"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = _HERE.parent

if "astrbot" not in sys.modules:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("proactive_social_v553_group_air_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})

sys.path.insert(0, str(PLUGIN_ROOT))

from social.config import SocialConfig  # noqa: E402
from social.generator import MessageGenerator  # noqa: E402


class GroupAirPromptTest(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_allows_common_events_and_teasing(self):
        gen = MessageGenerator(None, None)
        captured = {}

        async def provider(umo):
            return object()

        async def call_llm(p, prompt, max_tokens=None, **kwargs):
            captured["prompt"] = prompt
            return '{"reply": false, "why": "测试"}'

        gen._generation_provider = provider
        gen._call_llm = call_llm
        result = await gen.group_interject_decision(
            "plat:GroupMessage:g1",
            {
                "recent": ["甲：大家好"],
                "current": {"sender": "乙", "text": "有人吗"},
            },
            "人设",
        )
        self.assertFalse(result["reply"])
        prompt = captured["prompt"]
        self.assertIn("群里的共同事件", prompt)
        self.assertIn("好几个 bot 同时刷类似的话", prompt)
        self.assertIn("可以接梗", prompt)

    def test_group_air_and_simulated_message_config_are_read(self):
        cfg = SocialConfig.from_astrbot(
            {"group_air_enabled": True, "simulated_message_enabled": True}
        )
        self.assertTrue(cfg.group_air_enabled)
        self.assertTrue(cfg.simulated_message_enabled)


if __name__ == "__main__":
    unittest.main()
