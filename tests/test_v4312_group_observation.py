"""v4.3.12：群观察 / 插话预算 / 读空气闸门回归。"""

from __future__ import annotations

import unittest

from social import group_observation as obs_mod


class ObserveTest(unittest.TestCase):
    def test_short_media_question_and_addressed_other(self):
        now = 1000.0
        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="哈哈", now=now)
        self.assertTrue(obs["short"])
        allowed, why = obs_mod.should_consider(obs, {}, now)
        self.assertFalse(allowed)
        self.assertIn("语气词", why)

        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="[图片]", now=now)
        self.assertTrue(obs["media_only"])
        self.assertFalse(obs_mod.should_consider(obs, {}, now)[0])

        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="这个怎么弄？", now=now)
        self.assertTrue(obs["question"])
        self.assertTrue(obs_mod.should_consider(obs, {}, now)[0])

        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="@小B 你来看看", now=now)
        self.assertTrue(obs["addressed_other"])
        allowed, why = obs_mod.should_consider(obs, {}, now)
        self.assertFalse(allowed)
        self.assertIn("别人", why)

    def test_repeat_signature_and_high_intensity(self):
        obs = None
        for i in range(3):
            obs = obs_mod.observe(obs, sender_id="u1", sender_name="小A", text="哈哈哈", now=100.0 + i)
        obs = obs_mod.observe(obs, sender_id="u1", sender_name="小A", text="哈哈哈", now=103.0)
        self.assertTrue(obs["repeat_signal"])

        obs = None
        for i in range(8):
            obs = obs_mod.observe(obs, sender_id="u%d" % i, sender_name="群友%d" % i,
                                  text="今天这事真烦%d" % i, now=200.0 + i)
        self.assertTrue(obs["high_intensity"])
        allowed, why = obs_mod.should_consider(obs, {}, 210.0)
        self.assertFalse(allowed)
        self.assertTrue("热" in why or "对立" in why)

    def test_budget_ignored_and_pacing(self):
        now = 1000.0
        group = {}
        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="你们吃饭了吗", now=now)
        obs = obs_mod.note_reply(obs, group, now)
        self.assertEqual(group["air_hour_count"], 1)
        self.assertEqual(obs["ignored"], 1)

        # 刚说过一句，下一条非问句先等群友接
        obs = obs_mod.observe(obs, sender_id="u2", sender_name="小B", text="我吃了饭", now=now + 5)
        self.assertEqual(obs["ignored"], 0)
        allowed, why = obs_mod.should_consider(obs, group, now + 5)
        self.assertFalse(allowed)
        self.assertIn("刚说过", why)

        # 连续三次没人接 -> 冷却
        obs2 = dict(obs)
        obs2.update({"ignored": 3, "last_bot_reply_at": now + 10, "bot_spoke_at": 0})
        obs2["recent"] = []
        allowed, why = obs_mod.should_consider(obs2, {}, now + 20)
        self.assertFalse(allowed)
        self.assertIn("没人接", why)

        # 预算用完
        group2 = {"air_hour_bucket": str(int(now // 3600)), "air_hour_count": obs_mod.GROUP_AIR_MAX_PER_HOUR}
        fresh = obs_mod.observe(None, sender_id="u3", sender_name="小C", text="周末去哪玩", now=now)
        allowed, why = obs_mod.should_consider(fresh, group2, now)
        self.assertFalse(allowed)
        self.assertIn("够了", why)

    def test_prompt_context_flags(self):
        obs = obs_mod.observe(None, sender_id="u1", sender_name="小A", text="开玩笑的，别生气", now=100.0)
        text = obs_mod.prompt_context(obs)
        self.assertIn("群观察", text)
        self.assertIn("玩笑", text)


if __name__ == "__main__":
    unittest.main()
