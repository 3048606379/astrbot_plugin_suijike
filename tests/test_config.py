"""配置优先级、状态持久化、结构与生命周期的单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from _support import make_plugin, plugin_main


UMO = "芙熙（napcat）:FriendMessage:3048606379"


class ConfigPriorityTests(unittest.TestCase):
    def test_framework_config_wins(self):
        plugin = make_plugin(probability=15)
        self.assertEqual(plugin._cfg_int("probability", 0), 15)

    def test_legacy_state_overrides_are_ignored(self):
        # 指令已移除；旧 state.json 里的 overrides 不应再遮挡 WebUI 配置。
        plugin = make_plugin(probability=15)
        plugin.state["overrides"] = {"probability": 40}
        self.assertEqual(plugin._cfg_int("probability", 0), 15)

    def test_default_last(self):
        plugin = make_plugin()
        self.assertEqual(plugin._cfg_int("probability", 7), 7)
        self.assertEqual(plugin._cfg_str("user_name", "哥哥"), "哥哥")

    def test_bool_and_int_parsing(self):
        plugin = make_plugin(flag="on", number="3.9")
        self.assertTrue(plugin._cfg_bool("flag", False))
        self.assertEqual(plugin._cfg_int("number", 0), 3)


class StatePersistenceTests(unittest.TestCase):
    @staticmethod
    def _load_state(path):
        plugin = make_plugin()
        plugin.state_file = Path(path)
        return plugin._load_state()

    def test_roundtrip_drops_legacy_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            plugin = make_plugin()
            plugin.data_dir = Path(tmp)
            plugin.state_file = path
            plugin.state = {
                "last_intents": {"s": ["续聊：A", "分享：B"]},
                "daily_count": {
                    "s": {"date": "2026-12-10", "count": 2, "periods": [1, 1, 0]}
                },
                "overrides": {"probability": 42},  # 旧版本遗留，应被忽略
            }
            plugin._save_state(force=True)

            loaded = self._load_state(path)
            self.assertEqual(loaded["last_intents"], {"s": ["续聊：A", "分享：B"]})
            self.assertEqual(loaded["daily_count"]["s"]["count"], 2)
            self.assertEqual(loaded["last_talk_ts"], {})
            self.assertNotIn("overrides", loaded)

    def test_corrupt_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            loaded = self._load_state(path)
            self.assertEqual(loaded["last_intents"], {})


class IntentHistoryTextTests(unittest.TestCase):
    def test_last_intents_text(self):
        plugin = make_plugin()
        plugin.state["last_intents"] = {"s": ["a", "b", "c", "d"]}
        self.assertEqual(plugin._last_intents_text("s"), "b；c；d")
        self.assertEqual(plugin._last_intents_text("missing"), "无")

    def test_last_intents_text_survives_bad_state(self):
        plugin = make_plugin()
        plugin.state["last_intents"] = ["not-a-dict"]
        self.assertEqual(plugin._last_intents_text("s"), "无")


class StructureTests(unittest.TestCase):
    def test_mro_contains_all_mixins(self):
        names = [c.__name__ for c in plugin_main.SuijikeActiveReply.__mro__]
        for expected in (
            "SchedulerMixin",
            "IntentMixin",
            "SenderMixin",
            "TextMixin",
            "Star",
        ):
            self.assertIn(expected, names)

    def test_decorated_handlers_stay_on_entry_class(self):
        for name in ("_on_message", "_tune_active_chat_request"):
            self.assertTrue(hasattr(plugin_main.SuijikeActiveReply, name))

    def test_chat_command_was_removed(self):
        self.assertFalse(hasattr(plugin_main.SuijikeActiveReply, "cmd_talk"))
        self.assertFalse(hasattr(plugin_main.SuijikeActiveReply, "_status_text"))


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_init_starts_scheduler_and_terminate_stops_it(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            plugin = plugin_main.SuijikeActiveReply.__new__(plugin_main.SuijikeActiveReply)
            plugin._resolve_data_dir = lambda: Path(tmp)
            plugin.__init__(context=None, config={})
            self.assertIsNotNone(plugin._task)
            await asyncio.sleep(0)
            await plugin.terminate()
            self.assertIsNone(plugin._task)
            self.assertTrue((Path(tmp) / "state.json").exists())


class EventHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_message_caches_and_resets_unanswered(self):
        plugin = make_plugin()
        plugin._last_events = {}
        plugin._platform_cache = {}
        plugin.state["unanswered_count"] = {UMO: 2}

        class FakeEvent:
            unified_msg_origin = UMO
            platform_meta = SimpleNamespace(name="aiocqhttp")
            message_obj = SimpleNamespace(self_id="10000")

            def get_extra(self, key, default=None):
                return default

        event = FakeEvent()
        await plugin._on_message(event)
        self.assertIs(plugin._last_events[UMO], event)
        self.assertIn(UMO, plugin.state["last_user_ts"])
        self.assertEqual(plugin.state["unanswered_count"][UMO], 0)

    async def test_on_message_ignores_synthetic(self):
        plugin = make_plugin()
        plugin._last_events = {}

        class FakeEvent:
            unified_msg_origin = UMO

            def get_extra(self, key, default=None):
                return True if key == "_suijike_active_synthetic" else default

        await plugin._on_message(FakeEvent())
        self.assertEqual(plugin._last_events, {})

    async def test_disable_tools_only_for_synthetic(self):
        plugin = make_plugin(disable_tools=True)

        class Req:
            func_tool = "tools"

        class FakeEvent:
            def __init__(self, synthetic):
                self.synthetic = synthetic

            def get_extra(self, key, default=None):
                return self.synthetic if key == "_suijike_active_synthetic" else default

        req = Req()
        await plugin._tune_active_chat_request(FakeEvent(True), req)
        self.assertIsNone(req.func_tool)

        req2 = Req()
        await plugin._tune_active_chat_request(FakeEvent(False), req2)
        self.assertEqual(req2.func_tool, "tools")


if __name__ == "__main__":
    unittest.main()
