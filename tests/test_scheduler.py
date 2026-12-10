"""调度器门控逻辑的单元测试（标准库 unittest）。"""

from __future__ import annotations

import unittest
from datetime import datetime

from _support import make_plugin, plugin_main


UMO = "芙熙（napcat）:FriendMessage:3048606379"


class TimeWindowTests(unittest.TestCase):
    def test_inside_and_outside(self):
        plugin = make_plugin(time_start="09:00", time_end="23:30")
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 9, 0)))
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 23, 29)))
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 23, 31)))
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 8, 59)))

    def test_invalid_format(self):
        plugin = make_plugin(time_start="bad", time_end="23:30")
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 12, 0)))

    def test_period_index_splits_window(self):
        plugin = make_plugin(time_start="09:00", time_end="21:00")
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 9, 0)), 0)
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 15, 0)), 1)
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 20, 59)), 2)


class SessionMatchTests(unittest.TestCase):
    def test_matches_full_umo_suffix_and_prefix(self):
        match = plugin_main.SuijikeActiveReply._match_session
        self.assertTrue(match(UMO, [UMO]))
        self.assertTrue(match(UMO, ["3048606379"]))
        self.assertTrue(match(UMO, ["芙熙（napcat）"]))
        self.assertFalse(match(UMO, ["999999"]))

    def test_blocked_wins_over_allowed(self):
        plugin = make_plugin(
            allowed_sessions=["3048606379"], blocked_sessions=[UMO]
        )
        self.assertFalse(plugin._session_allowed(UMO))

    def test_allowed_list_limits_scope(self):
        plugin = make_plugin(allowed_sessions=["3048606379"])
        self.assertTrue(plugin._session_allowed(UMO))
        plugin = make_plugin(allowed_sessions=["other-session"])
        self.assertFalse(plugin._session_allowed(UMO))

    def test_empty_allowed_means_all(self):
        plugin = make_plugin(allowed_sessions=[], blocked_sessions=[])
        self.assertTrue(plugin._session_allowed(UMO))


class SilenceAndCooldownTests(unittest.TestCase):
    def test_silence(self):
        now = datetime(2026, 12, 10, 12, 0)
        plugin = make_plugin(min_silence_minutes=30)
        plugin.state["last_user_ts"] = {UMO: now.timestamp() - 10 * 60}
        self.assertFalse(plugin._silence_ok(UMO, now))
        plugin.state["last_user_ts"] = {UMO: now.timestamp() - 31 * 60}
        self.assertTrue(plugin._silence_ok(UMO, now))

    def test_talk_gap(self):
        now = datetime(2026, 12, 10, 12, 0)
        plugin = make_plugin(min_talk_interval_minutes=120)
        plugin.state["last_talk_ts"] = {UMO: now.timestamp() - 30 * 60}
        self.assertFalse(plugin._talk_gap_ok(UMO, now))
        plugin.state["last_talk_ts"] = {UMO: now.timestamp() - 121 * 60}
        self.assertTrue(plugin._talk_gap_ok(UMO, now))

    def test_unanswered_cap(self):
        plugin = make_plugin(max_unanswered=2)
        plugin.state["unanswered_count"] = {UMO: 2}
        self.assertFalse(plugin._unanswered_ok(UMO))
        plugin.state["unanswered_count"] = {UMO: 1}
        self.assertTrue(plugin._unanswered_ok(UMO))


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 10, 10, 0)  # 早段
        self.plugin = make_plugin(
            max_per_day=3,
            period_balance=True,
            time_start="09:00",
            time_end="21:00",
        )

    def test_daily_cap(self):
        self.assertTrue(self.plugin._under_daily_cap(UMO, self.now))
        self.plugin.state["daily_count"] = {
            UMO: {"date": "2026-12-10", "count": 3, "periods": [1, 1, 1]}
        }
        self.assertFalse(self.plugin._under_daily_cap(UMO, self.now))

    def test_new_day_resets_cap(self):
        self.plugin.state["daily_count"] = {
            UMO: {"date": "2026-12-09", "count": 3, "periods": [1, 1, 1]}
        }
        self.assertTrue(self.plugin._under_daily_cap(UMO, self.now))

    def test_period_quota_blocks_overuse(self):
        self.plugin.state["daily_count"] = {
            UMO: {"date": "2026-12-10", "count": 1, "periods": [1, 0, 0]}
        }
        self.assertFalse(self.plugin._period_quota_ok(UMO, self.now))

    def test_period_quota_allows_first(self):
        self.assertTrue(self.plugin._period_quota_ok(UMO, self.now))

    def test_bump_daily(self):
        self.plugin._bump_daily(UMO, self.now)
        entry = self.plugin.state["daily_count"][UMO]
        self.assertEqual(entry["count"], 1)
        self.assertEqual(entry["periods"], [1, 0, 0])
        self.plugin._bump_daily(UMO, self.now)
        self.assertEqual(entry["count"], 2)
        self.assertEqual(entry["periods"], [2, 0, 0])

    def test_normalize_periods(self):
        normalize = plugin_main.SuijikeActiveReply._normalize_periods
        self.assertEqual(normalize(None), [0, 0, 0])
        self.assertEqual(normalize({"periods": [1, "2", 3]}), [1, 2, 3])
        self.assertEqual(normalize({"periods": [1]}), [0, 0, 0])


class PlatformTests(unittest.TestCase):
    def test_supported(self):
        self.assertTrue(
            plugin_main.SuijikeActiveReply._platform_supports_proactive(UMO, "aiocqhttp")
        )

    def test_weixin_unsupported(self):
        self.assertFalse(
            plugin_main.SuijikeActiveReply._platform_supports_proactive(
                "weixin:x:y", "weixin_official_account"
            )
        )

    def test_adapter_name_uses_platform_meta(self):
        class Meta:
            name = "aiocqhttp"

        class Event:
            platform_meta = Meta

        self.assertEqual(
            plugin_main.SuijikeActiveReply._adapter_name(Event(), {}), "aiocqhttp"
        )


if __name__ == "__main__":
    unittest.main()
