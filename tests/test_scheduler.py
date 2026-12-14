"""调度器门控逻辑的单元测试（标准库 unittest）。"""

from __future__ import annotations

import unittest
from datetime import datetime

from _support import make_plugin, plugin_main


UMO = "aiocqhttp:FriendMessage:123456789"


class TimeWindowTests(unittest.TestCase):
    def test_default_is_all_day(self):
        plugin = make_plugin()
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 3, 0)))
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 23, 59)))
        self.assertEqual(plugin._time_window_minutes(), (0, 24 * 60))

    def test_inside_and_outside(self):
        plugin = make_plugin(time_mode="custom", time_start="09:00", time_end="23:30")
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 9, 0)))
        self.assertTrue(plugin._in_time_window(datetime(2026, 12, 10, 23, 29)))
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 23, 31)))
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 8, 59)))

    def test_invalid_format(self):
        plugin = make_plugin(time_mode="custom", time_start="bad", time_end="23:30")
        self.assertFalse(plugin._in_time_window(datetime(2026, 12, 10, 12, 0)))

    def test_period_index_splits_window(self):
        plugin = make_plugin(time_mode="custom", time_start="09:00", time_end="21:00")
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 9, 0)), 0)
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 15, 0)), 1)
        self.assertEqual(plugin._period_index(datetime(2026, 12, 10, 20, 59)), 2)


class SessionMatchTests(unittest.TestCase):
    def test_matches_full_umo_suffix_and_prefix(self):
        match = plugin_main.SuijikeActiveReply._match_session
        self.assertTrue(match(UMO, [UMO]))
        self.assertTrue(match(UMO, ["123456789"]))
        self.assertTrue(match(UMO, ["aiocqhttp"]))
        self.assertFalse(match(UMO, ["999999"]))

    def test_blocked_wins_over_allowed(self):
        plugin = make_plugin(
            allowed_sessions=["123456789"], blocked_sessions=[UMO]
        )
        self.assertFalse(plugin._session_allowed(UMO))

    def test_allowed_list_limits_scope(self):
        plugin = make_plugin(allowed_sessions=["123456789"])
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
            time_mode="custom",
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


class SchedulerModeTests(unittest.TestCase):
    def test_default_is_poisson(self):
        self.assertEqual(make_plugin()._scheduler_mode(), "poisson")

    def test_interval_is_respected(self):
        self.assertEqual(make_plugin(scheduler_mode="interval")._scheduler_mode(), "interval")

    def test_invalid_falls_back_to_poisson(self):
        self.assertEqual(make_plugin(scheduler_mode="weird")._scheduler_mode(), "poisson")


class HeatTests(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 12, 0)

    def test_disabled_returns_one(self):
        plugin = make_plugin(heat_enabled=False)
        self.assertEqual(plugin._heat("s", self.NOW), 1.0)

    def test_recent_beats_stale(self):
        plugin = make_plugin(heat_enabled=True, heat_half_life_hours=6)
        plugin.state = {"last_user_ts": {"s": self.NOW.timestamp() - 600}}
        recent = plugin._heat("s", self.NOW)
        plugin.state = {"last_user_ts": {"s": self.NOW.timestamp() - 6 * 3600}}
        stale = plugin._heat("s", self.NOW)
        self.assertGreater(recent, stale)
        self.assertGreaterEqual(stale, 0.25)

    def test_unanswered_backoff_and_clamp(self):
        plugin = make_plugin(heat_enabled=True, heat_half_life_hours=6)
        plugin.state = {
            "last_user_ts": {"s": self.NOW.timestamp()},
            "unanswered_count": {"s": 0},
        }
        base = plugin._heat("s", self.NOW)
        plugin.state["unanswered_count"]["s"] = 3
        cooled = plugin._heat("s", self.NOW)
        self.assertLess(cooled, base)
        self.assertGreaterEqual(cooled, 0.25)

    def test_never_exceeds_cap(self):
        plugin = make_plugin(heat_enabled=True, heat_half_life_hours=6)
        plugin.state = {"last_user_ts": {"s": self.NOW.timestamp()}}
        self.assertLessEqual(plugin._heat("s", self.NOW), 3.0)


class MeanWaitTests(unittest.TestCase):
    def test_probability_is_folded_into_mean(self):
        plugin = make_plugin(interval_hours=2, probability=15, heat_enabled=False)
        self.assertAlmostEqual(
            plugin._mean_wait_seconds("s", datetime.now()), 2 * 3600 / 0.15, places=3
        )

    def test_heat_shortens_wait(self):
        plugin = make_plugin(interval_hours=2, probability=15, heat_half_life_hours=6)
        now = datetime.now()
        plugin.state = {"last_user_ts": {"s": now.timestamp()}}
        hot = plugin._mean_wait_seconds("s", now)
        plugin.state = {"last_user_ts": {"s": now.timestamp() - 24 * 3600}}
        cold = plugin._mean_wait_seconds("s", now)
        self.assertLess(hot, cold)

    def test_zero_probability_is_infinite(self):
        plugin = make_plugin(probability=0)
        self.assertEqual(plugin._mean_wait_seconds("s", datetime.now()), float("inf"))

    def test_draw_is_bounded_and_varies(self):
        import random

        plugin = make_plugin(interval_hours=2, probability=15, heat_enabled=False)
        now = datetime.now()
        random.seed(7)
        draws = [plugin._draw_wait_seconds("s", now) for _ in range(6)]
        self.assertTrue(all(d >= 60 for d in draws))
        self.assertGreater(len(set(draws)), 1)


class WindowStartTests(unittest.TestCase):
    def test_before_start(self):
        plugin = make_plugin(time_mode="custom", time_start="09:00", time_end="23:00")
        wait = plugin._seconds_until_window_start(datetime(2026, 12, 10, 8, 0))
        self.assertAlmostEqual(wait, 3600, delta=1)

    def test_after_end_rolls_to_tomorrow(self):
        plugin = make_plugin(time_mode="custom", time_start="09:00", time_end="23:00")
        wait = plugin._seconds_until_window_start(datetime(2026, 12, 10, 23, 30))
        self.assertAlmostEqual(wait, 9.5 * 3600, delta=1)


class DirtyCheckTests(unittest.TestCase):
    def test_same_context_is_skipped(self):
        import time

        plugin = make_plugin(stale_intent_cooldown_hours=6)
        plugin.state = {
            "last_user_ts": {"s": 100.0},
            "intent_seen": {"s": {"user_ts": 100.0, "at": time.time()}},
        }
        self.assertFalse(plugin._director_should_run("s"))

    def test_new_message_allows(self):
        import time

        plugin = make_plugin(stale_intent_cooldown_hours=6)
        plugin.state = {
            "last_user_ts": {"s": 200.0},
            "intent_seen": {"s": {"user_ts": 100.0, "at": time.time()}},
        }
        self.assertTrue(plugin._director_should_run("s"))

    def test_expired_cooldown_allows(self):
        import time

        plugin = make_plugin(stale_intent_cooldown_hours=6)
        plugin.state = {
            "last_user_ts": {"s": 100.0},
            "intent_seen": {"s": {"user_ts": 100.0, "at": time.time() - 7 * 3600}},
        }
        self.assertTrue(plugin._director_should_run("s"))

    def test_zero_cooldown_disables_check(self):
        plugin = make_plugin(stale_intent_cooldown_hours=0)
        self.assertTrue(plugin._director_should_run("s"))

    def test_mark_seen_records_context(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            plugin = make_plugin()
            plugin.data_dir = Path(tmp)
            plugin.state = {"last_user_ts": {"s": 123.0}}
            plugin._mark_director_seen("s")
            entry = plugin.state["intent_seen"]["s"]
            self.assertEqual(entry["user_ts"], 123.0)
            self.assertIn("at", entry)


if __name__ == "__main__":
    unittest.main()
