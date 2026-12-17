"""社交运行时：状态机、微行为库与发送前后流水线。"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if "astrbot" not in sys.modules:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_test")
    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.MessageChain = type("MessageChain", (), {})
    api.event = event_mod
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event_mod})

from social.mind import behaviors, fsm  # noqa: E402
from social.mind.pipeline import MindPipeline  # noqa: E402


class _Cfg:
    mind_pipeline_enabled = True


class _State:
    def __init__(self, users):
        self.users = users
        self.dirty = False

    def iter_users(self):
        for bid, uid, user in self.users:
            yield bid, "aiocqhttp", uid, user

    def mark_dirty(self):
        self.dirty = True


class _Engine:
    def __init__(self, users=None, now=1_000_000.0):
        self.cfg = _Cfg()
        self.state = _State(users or [])
        self._now = now
        self.logs = []

    def _time(self):
        return self._now

    def _moment_of(self, bid, now):
        return datetime.fromtimestamp(now)

    def log(self, message):
        self.logs.append(message)


class BehaviorLibraryTest(unittest.TestCase):
    def test_all_required_labels_present(self):
        labels = {row["label"] for row in behaviors.BEHAVIORS}
        missing = [label for label in behaviors.REQUIRED_LABELS if label not in labels]
        self.assertEqual(missing, [])
        self.assertEqual(len(behaviors.REQUIRED_LABELS), 60)
        self.assertEqual(len(behaviors.PRE_BEHAVIORS), 20)
        self.assertEqual(len(behaviors.POST_BEHAVIORS), 20)
        self.assertEqual(len(behaviors.IGNORED_BEHAVIORS), 20)

    def test_window_filter(self):
        rows = behaviors.available("post", 10.0)
        ids = {row["id"] for row in rows}
        self.assertIn("post.stare", ids)
        self.assertNotIn("post.guess_silence", ids)

    def test_pick_respects_limit(self):
        import random

        rows = behaviors.pick("ignored", 8000.0, rng=random.Random(1), limit=2)
        self.assertEqual(len(rows), 2)


class FsmTest(unittest.TestCase):
    def test_waiting_progresses_to_ignored_and_aftermath(self):
        user = {}
        t0 = 1_000_000.0
        fsm.advance(user, "impulse", t0)
        fsm.advance(user, "hesitate", t0 + 1)
        fsm.advance(user, "draft", t0 + 2)
        fsm.advance(user, "ready", t0 + 3)
        fsm.advance(user, "send", t0 + 4)
        self.assertEqual(fsm.read(user)["state"], fsm.SENT)
        fsm.tick(user, t0 + 5)
        self.assertEqual(fsm.read(user)["state"], fsm.WAITING)
        fsm.tick(user, t0 + 4 + fsm.IGNORE_AFTER + 1)
        self.assertEqual(fsm.read(user)["state"], fsm.IGNORED)
        fsm.tick(user, t0 + 4 + fsm.ACCEPT_AFTER + 1)
        self.assertEqual(fsm.read(user)["state"], fsm.AFTERMATH)

    def test_reply_from_ignored(self):
        user = {}
        t0 = 1_000_000.0
        st = fsm.read(user, t0)
        st["state"] = fsm.IGNORED
        st["sent_at"] = t0 - 3600
        fsm.write(user, st)
        fsm.on_reply(user, t0, "在的")
        st = fsm.read(user)
        self.assertEqual(st["state"], fsm.REPLIED)
        labels = [row["label"] for row in st["behaviors"]]
        self.assertIn("突然收到回复松一口气", labels)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.engine = _Engine()
        self.pipe = MindPipeline(self.engine)
        self.t0 = 1_000_000.0
        self.user = {}

    def test_pre_send_records_stages_and_keeps_parts(self):
        res = self.pipe.pre_send("b", "u", self.user, ["在吗"], now=self.t0)
        self.assertFalse(res.skipped)
        self.assertEqual(res.parts, ["在吗"])
        self.assertTrue(res.trace["stages"])
        self.assertEqual(fsm.read(self.user)["state"], fsm.READY)

    def test_pre_send_removes_repeated_topic(self):
        self.user["_recent_proactive"] = ["你前头那四个小时到底去哪了还没说清呢"]
        res = self.pipe.pre_send(
            "b", "u", self.user, ["你前头那四个小时到底去哪了还没说清呢"], now=self.t0
        )
        self.assertTrue(res.skipped)
        self.assertEqual(res.parts, [])
        self.assertTrue(any("删掉" in r for r in res.trace["revisions"]))

    def test_pre_send_removes_gap_question_even_if_reworded(self):
        self.user["_recent_proactive"] = ["你前头那四个小时到底去哪了还没说清呢"]
        res = self.pipe.pre_send(
            "b", "u", self.user, ["那四个小时你到底去哪了"], now=self.t0
        )
        self.assertTrue(res.skipped)

    def test_post_send_and_tick(self):
        self.pipe.pre_send("b", "u", self.user, ["你好"], now=self.t0)
        self.pipe.post_send("b", "u", self.user, ["你好"], now=self.t0 + 1)
        st = fsm.read(self.user)
        self.assertEqual(st["state"], fsm.SENT)
        self.engine.state.users = [("b", "u", self.user)]
        # v5 Stage 1：微行为有 300 秒最小间隔；第一次 tick 只推进 SENT→WAITING。
        fired = self.pipe.tick(now=self.t0 + 5)
        self.assertFalse(fired)
        fired = self.pipe.tick(now=self.t0 + 305)
        self.assertTrue(fired)
        st = fsm.read(self.user)
        self.assertEqual(st["state"], fsm.WAITING)
        self.assertTrue(st["behaviors"])

    def test_ignored_branch_fires(self):
        self.pipe.pre_send("b", "u", self.user, ["你好"], now=self.t0)
        self.pipe.post_send("b", "u", self.user, ["你好"], now=self.t0)
        self.engine.state.users = [("b", "u", self.user)]
        self.pipe.tick(now=self.t0 + fsm.IGNORE_AFTER + 60)
        st = fsm.read(self.user)
        self.assertEqual(st["state"], fsm.IGNORED)
        self.assertTrue(st["behaviors"])

    def test_prompt_line_reflects_waiting(self):
        self.pipe.pre_send("b", "u", self.user, ["你好"], now=self.t0)
        self.pipe.post_send("b", "u", self.user, ["你好"], now=self.t0)
        line = self.pipe.prompt_line("b", "u", self.user, now=self.t0 + 600)
        self.assertIn("还没等到回复", line)

    def test_disabled_pipeline_is_noop(self):
        self.engine.cfg.mind_pipeline_enabled = False
        res = self.pipe.pre_send("b", "u", self.user, ["你好"], now=self.t0)
        self.assertEqual(res.parts, ["你好"])
        self.assertFalse(res.skipped)


if __name__ == "__main__":
    unittest.main()
