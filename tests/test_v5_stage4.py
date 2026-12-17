"""v5.0.0 Stage 4：安全清理后的兼容与“已删除”证据。"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if "astrbot" not in sys.modules:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_stage4_test")
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api})

from social.mind import fsm  # noqa: E402
from social.mind.pipeline import MindPipeline  # noqa: E402


class Stage4CleanupTest(unittest.TestCase):
    def test_social2_package_removed(self):
        self.assertFalse((_ROOT / "social2").exists())
        self.assertIsNone(importlib.util.find_spec("social2"))

    def test_new_state_does_not_write_dead_mind_fields(self):
        st = fsm.default_state(now=100.0)
        for key in ("pending_followup", "pending_rewrite", "suppress_until"):
            self.assertNotIn(key, st)

    def test_old_state_with_dead_fields_still_reads(self):
        now = 1_000.0
        old_user = {"mind_state": {
            "state": fsm.WAITING,
            "since": now - 10,
            "pending_followup": True,
            "pending_rewrite": True,
            "suppress_until": now + 3600,
        }}
        st = fsm.read(old_user, now)
        self.assertEqual(st["state"], fsm.WAITING, "旧状态主字段仍可读")
        self.assertEqual(st["since"], now - 10)
        # 旧字段可留在旧数据里，不参与状态迁移/判定，也不应导致读取异常。
        self.assertIn(st.get("state"), (fsm.WAITING,))

    def test_panel_text_and_state_label_removed(self):
        self.assertFalse(hasattr(MindPipeline, "panel_text"))
        self.assertFalse(hasattr(fsm, "state_label"))


if __name__ == "__main__":
    unittest.main()
