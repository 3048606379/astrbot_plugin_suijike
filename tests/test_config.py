"""配置优先级、状态持久化与状态文本的单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from _support import make_plugin, plugin_main


UMO = "芙熙（napcat）:FriendMessage:3048606379"


class ConfigPriorityTests(unittest.TestCase):
    def test_override_wins(self):
        plugin = make_plugin(probability=15)
        plugin.state["overrides"] = {"probability": 40}
        self.assertEqual(plugin._cfg_int("probability", 0), 40)

    def test_framework_next(self):
        plugin = make_plugin(probability=15)
        self.assertEqual(plugin._cfg_int("probability", 0), 15)

    def test_default_last(self):
        plugin = make_plugin()
        self.assertEqual(plugin._cfg_int("probability", 7), 7)
        self.assertEqual(plugin._cfg_str("user_name", "哥哥"), "哥哥")

    def test_none_override_falls_through(self):
        plugin = make_plugin(probability=15)
        plugin.state["overrides"] = {"probability": None}
        self.assertEqual(plugin._cfg_int("probability", 0), 15)

    def test_bool_and_int_parsing(self):
        plugin = make_plugin(flag="on", number="3.9")
        self.assertTrue(plugin._cfg_bool("flag", False))
        self.assertEqual(plugin._cfg_int("number", 0), 3)

    def test_set_override_without_persistent_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = make_plugin()
            plugin.data_dir = Path(tmp)
            plugin.state_file = plugin.data_dir / "state.json"
            plugin._set_override("probability", 55)
            self.assertEqual(plugin.state["overrides"]["probability"], 55)
            self.assertTrue(plugin.state_file.exists())


class StatePersistenceTests(unittest.TestCase):
    @staticmethod
    def _load_state(path):
        plugin = make_plugin()
        plugin.state_file = Path(path)
        return plugin._load_state()

    def test_roundtrip(self):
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
                "overrides": {"probability": 42},
            }
            plugin._save_state(force=True)

            loaded = self._load_state(path)
            self.assertEqual(loaded["last_intents"], {"s": ["续聊：A", "分享：B"]})
            self.assertEqual(loaded["overrides"], {"probability": 42})
            self.assertEqual(loaded["daily_count"]["s"]["count"], 2)
            self.assertEqual(loaded["last_talk_ts"], {})

    def test_corrupt_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json", encoding="utf-8")
            loaded = self._load_state(path)
            self.assertEqual(loaded["last_intents"], {})


class StatusTextTests(unittest.TestCase):
    def test_status_contains_intent_fields(self):
        plugin = make_plugin(intent_provider_id="", intent_memory_limit=20)
        text = plugin._status_text(UMO)
        self.assertIn("意图模型：当前会话主模型", text)
        self.assertIn("最近意图：无", text)
        self.assertIn("意图 预览", text)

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
        names = [c.__name__ for c in plugin_main.FuxiActiveChat.__mro__]
        for expected in (
            "SchedulerMixin",
            "IntentMixin",
            "SenderMixin",
            "TextMixin",
            "Star",
        ):
            self.assertIn(expected, names)

    def test_decorated_handlers_stay_on_entry_class(self):
        for name in ("_on_message", "_tune_active_chat_request", "cmd_talk"):
            self.assertTrue(hasattr(plugin_main.FuxiActiveChat, name))


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_init_starts_scheduler_and_terminate_stops_it(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            plugin = plugin_main.FuxiActiveChat.__new__(plugin_main.FuxiActiveChat)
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
                return True if key == "_fuxi_active_synthetic" else default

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
                return self.synthetic if key == "_fuxi_active_synthetic" else default

        req = Req()
        await plugin._tune_active_chat_request(FakeEvent(True), req)
        self.assertIsNone(req.func_tool)

        req2 = Req()
        await plugin._tune_active_chat_request(FakeEvent(False), req2)
        self.assertEqual(req2.func_tool, "tools")


if __name__ == "__main__":
    unittest.main()
