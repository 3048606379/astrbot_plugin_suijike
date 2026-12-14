"""意图导演相关逻辑的单元测试（标准库 unittest）。

运行：

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace

from _support import make_plugin, plugin_main


class _FakeContext:
    def __init__(self, outputs=(), service=None):
        self.outputs = list(outputs)
        self.calls = []
        self.service = service

    async def llm_generate(self, **kwargs):
        self.calls.append(kwargs)
        text = self.outputs.pop(0) if self.outputs else ""
        return SimpleNamespace(completion_text=text)


class _FakeServiceAPI:
    def __init__(self, service=None, error=None):
        self.service = service
        self.error = error
        self.calls = []

    async def require(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.service


class _FakeRecall:
    def __init__(self, hits=None, error=None):
        self.hits = hits or []
        self.error = error
        self.calls = []

    async def recent(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.hits


class ParseIntentTests(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin(intent_max_chars=30)

    def test_strips_label_and_quotes(self):
        self.assertEqual(
            self.plugin._parse_intent("意图：“续聊：问他实验跑完没”"),
            "续聊：问他实验跑完没",
        )

    def test_skip(self):
        self.assertEqual(self.plugin._parse_intent("SKIP"), "SKIP")
        self.assertEqual(self.plugin._parse_intent("跳过"), "SKIP")

    def test_empty(self):
        self.assertEqual(self.plugin._parse_intent("   "), "")

    def test_overlong_cut_to_limit(self):
        text = "续聊：先问他实验跑完没，然后再说自己刚吃上饭这件事"
        out = self.plugin._parse_intent(text)
        self.assertLessEqual(len(out), 30)
        self.assertTrue(out.startswith("续聊"))

    def test_first_line_only(self):
        self.assertEqual(
            self.plugin._parse_intent("分享：刚泡了茶\n解释：因为有点困"),
            "分享：刚泡了茶",
        )


class SimilarityTests(unittest.TestCase):
    def test_same_is_one(self):
        self.assertEqual(
            plugin_main.SuijikeActiveReply._intent_similar("关心：问腰疼", "关心：问腰疼"),
            1.0,
        )

    def test_different_is_low(self):
        self.assertLess(
            plugin_main.SuijikeActiveReply._intent_similar(
                "分享：刚泡了茶", "续聊：问他实验"
            ),
            0.6,
        )


class DirectorMaterialTests(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin()
        self.plugin.state["last_intents"] = {"s1": ["分享：上次的", "关心：上上次"]}

    def test_material_contains_sections(self):
        text = self.plugin._build_director_material(
            datetime(2026, 12, 9, 14, 30),
            0,
            "用户：在吗\n助手：在呀",
            ["- [12-01] 喜欢猫"],
            "上次问吃了吗",
            "s1",
        )
        self.assertIn("【现在】2026-12-09 14:30", text)
        self.assertIn("最近对话", text)
        self.assertIn("喜欢猫", text)
        self.assertIn("不要重复类似问法", text)
        self.assertIn("上上次", text)


class MemoryFormatTests(unittest.IsolatedAsyncioTestCase):
    async def test_formats_and_dedupes(self):
        plugin = make_plugin(intent_memory_limit=20, memory_grant="grant-1")
        recall = _FakeRecall(
            hits=[
                {"id": 1, "text": "喜欢喝乌龙茶", "score": None,
                 "metadata": {"create_time": 1700000000, "importance": 0.8}},
                {"id": 2, "text": "喜欢喝乌龙茶", "score": None,
                 "metadata": {"create_time": None, "importance": None}},
                {"id": 3, "text": "", "score": None, "metadata": {}},
            ]
        )
        api = _FakeServiceAPI(service=recall)
        plugin.context = _FakeContext(service=api)

        out = await plugin._get_memory_items("s1", limit=20)

        self.assertEqual(len(out), 1)
        self.assertIn("喜欢喝乌龙茶", out[0])
        self.assertEqual(
            api.calls,
            [
                {
                    "plugin_id": "lxfight/astrbot_plugin_livingmemory",
                    "service_id": "memory-recall",
                    "timeout": 0,
                }
            ],
        )
        self.assertEqual(
            recall.calls, [{"grant": "grant-1", "origin": "s1", "limit": 20}]
        )

    async def test_limit_is_clamped_to_service_range(self):
        plugin = make_plugin(memory_grant="grant-1")
        recall = _FakeRecall(hits=[])
        plugin.context = _FakeContext(service=_FakeServiceAPI(service=recall))

        await plugin._get_memory_items("s1", limit=99)
        self.assertEqual(recall.calls[-1]["limit"], 20)

    async def test_custom_memory_plugin_and_service(self):
        plugin = make_plugin(
            memory_grant="grant-1",
            memory_plugin_id="someone/astrbot_plugin_other_memory",
            memory_service_id="recall-v2",
        )
        recall = _FakeRecall(hits=[])
        api = _FakeServiceAPI(service=recall)
        plugin.context = _FakeContext(service=api)

        await plugin._get_memory_items("s1", limit=5)

        self.assertEqual(
            api.calls,
            [
                {
                    "plugin_id": "someone/astrbot_plugin_other_memory",
                    "service_id": "recall-v2",
                    "timeout": 0,
                }
            ],
        )

    async def test_missing_grant_skips_service(self):
        plugin = make_plugin()
        api = _FakeServiceAPI(service=_FakeRecall())
        plugin.context = _FakeContext(service=api)

        out = await plugin._get_memory_items("s1", limit=20)
        self.assertEqual(out, [])
        self.assertEqual(api.calls, [])

    async def test_zero_limit_skips_service(self):
        plugin = make_plugin(memory_grant="grant-1")
        api = _FakeServiceAPI(service=_FakeRecall())
        plugin.context = _FakeContext(service=api)

        out = await plugin._get_memory_items("s1", limit=0)
        self.assertEqual(out, [])
        self.assertEqual(api.calls, [])

    async def test_service_unavailable_is_swallowed(self):
        plugin = make_plugin(memory_grant="grant-1")
        plugin.context = _FakeContext(
            service=_FakeServiceAPI(error=RuntimeError("service unavailable"))
        )
        out = await plugin._get_memory_items("s1", limit=20)
        self.assertEqual(out, [])

    async def test_permission_error_is_swallowed(self):
        plugin = make_plugin(memory_grant="bad-grant")
        plugin.context = _FakeContext(
            service=_FakeServiceAPI(
                service=_FakeRecall(error=PermissionError("Conversation or persona is outside the grant"))
            )
        )
        out = await plugin._get_memory_items("s1", limit=20)
        self.assertEqual(out, [])


class GenerateIntentTests(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, outputs, last_intents=(), allow_skip=True):
        plugin = make_plugin(
            intent_max_chars=30,
            intent_allow_skip=allow_skip,
            intent_memory_limit=0,
            intent_timeout_seconds=5,
        )
        plugin.state["last_intents"] = {"s1": list(last_intents)}

        async def fake_resolve(session_id):
            return "fake-provider"

        async def fake_memories(session_id, limit=20):
            return []

        plugin._resolve_intent_provider_id = fake_resolve
        plugin._get_memory_items = fake_memories
        plugin.context = _FakeContext(outputs)
        return plugin

    async def test_ok(self):
        plugin = self._plugin(["续聊：问他实验跑完没"])
        kind, intent = await plugin._generate_intent("s1", "用户：实验好烦", "", datetime.now())
        self.assertEqual(kind, "ok")
        self.assertEqual(intent, "续聊：问他实验跑完没")

    async def test_skip_allowed(self):
        plugin = self._plugin(["SKIP"])
        kind, intent = await plugin._generate_intent("s1", "", "", datetime.now())
        self.assertEqual((kind, intent), ("skip", ""))

    async def test_skip_not_allowed_retries(self):
        plugin = self._plugin(["SKIP", "分享：刚泡了茶"], allow_skip=False)
        kind, intent = await plugin._generate_intent("s1", "", "", datetime.now())
        self.assertEqual(kind, "ok")
        self.assertEqual(intent, "分享：刚泡了茶")
        self.assertEqual(len(plugin.context.calls), 2)

    async def test_repeat_intent_retries_once(self):
        plugin = self._plugin(
            ["关心：问他腰疼好点没", "分享：刚泡的茶太苦"],
            last_intents=["关心：问他腰疼好点没"],
        )
        kind, intent = await plugin._generate_intent("s1", "", "", datetime.now())
        self.assertEqual(kind, "ok")
        self.assertEqual(intent, "分享：刚泡的茶太苦")

    async def test_two_empty_outputs_fail(self):
        plugin = self._plugin(["", ""])
        kind, intent = await plugin._generate_intent("s1", "", "", datetime.now())
        self.assertEqual((kind, intent), ("fail", ""))

    async def test_director_instruction_variables_replaced(self):
        plugin = self._plugin(["分享：刚泡了茶"])
        await plugin._generate_intent("s1", "", "", datetime.now())
        system = plugin.context.calls[0]["system_prompt"]
        self.assertIn("助手的“主动消息导演”", system)
        self.assertNotIn("{max_chars}", system)
        self.assertIn("30", system)

    async def test_no_provider_fails(self):
        plugin = make_plugin()

        async def no_provider(session_id):
            return ""

        plugin._resolve_intent_provider_id = no_provider
        kind, intent = await plugin._generate_intent("s1", "", "", datetime.now())
        self.assertEqual((kind, intent), ("fail", ""))


class BuildPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_intent_in_prompt_and_old_template_compatible(self):
        plugin = make_plugin(
            llm_prompt="旧模板：{motive_instruction}",
            intent_context_messages=4,
        )

        async def fake_dialog(session_id, max_messages=8):
            return "用户：在吗", 1, ""

        async def fake_intent(session_id, recent_dialog, unanswered_text, now):
            return "ok", "续聊：问他在吗"

        plugin._get_recent_dialog = fake_dialog
        plugin._generate_intent = fake_intent
        prompt, intent = await plugin._build_prompt("s1")
        self.assertEqual(intent, "续聊：问他在吗")
        self.assertIn("旧模板", prompt)
        self.assertIn("续聊：问他在吗", prompt)

    async def test_bot_name_and_user_name_variables(self):
        plugin = make_plugin(
            llm_prompt="我是{bot_name}，对{user_name}说：{intent}",
            bot_name="小芙",
            user_name="主人",
        )

        async def fake_dialog(session_id, max_messages=8):
            return "", 0, ""

        async def fake_intent(session_id, recent_dialog, unanswered_text, now):
            return "ok", "关心：早点睡"

        plugin._get_recent_dialog = fake_dialog
        plugin._generate_intent = fake_intent
        prompt, _ = await plugin._build_prompt("s1")
        self.assertIn("我是小芙，对主人说：关心：早点睡", prompt)

    async def test_skip_returns_empty_prompt(self):
        plugin = make_plugin()

        async def fake_dialog(session_id, max_messages=8):
            return "", 0, ""

        async def fake_intent(session_id, recent_dialog, unanswered_text, now):
            return "skip", ""

        plugin._get_recent_dialog = fake_dialog
        plugin._generate_intent = fake_intent
        prompt, intent = await plugin._build_prompt("s1")
        self.assertEqual((prompt, intent), ("", ""))


if __name__ == "__main__":
    unittest.main()
