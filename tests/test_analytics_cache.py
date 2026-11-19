"""
Tests für den Analytics-Ergebnis-Cache.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import time
import unittest
from contextlib import contextmanager

import shared.db.analytics as analytics
from shared.database import upsert_streamer


class TestAnalyticsCache(unittest.TestCase):
    def test_second_call_uses_cache_and_force_refresh_bypasses_it(self):
        streamer = upsert_streamer(
            "analytics_cache_test",
            display_name="Analytics Cache Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        streamer_id = int(streamer["id"])

        calls = {"count": 0}
        original_get_db = analytics.get_db

        @contextmanager
        def counting_get_db():
            calls["count"] += 1
            with original_get_db() as conn:
                yield conn

        analytics.get_db = counting_get_db
        try:
            analytics.get_analytics_data(
                streamer_id=streamer_id, period="all", force_refresh=True
            )
            after_forced = calls["count"]
            self.assertGreater(after_forced, 0)

            analytics.get_analytics_data(streamer_id=streamer_id, period="all")
            self.assertEqual(calls["count"], after_forced)

            analytics.get_analytics_data(
                streamer_id=streamer_id, period="all", force_refresh=True
            )
            self.assertGreater(calls["count"], after_forced)
        finally:
            analytics.get_db = original_get_db
            analytics.invalidate_overview_cache()

    def test_stale_entry_is_served_and_refresh_is_scheduled(self):
        streamer = upsert_streamer(
            "analytics_swr_test",
            display_name="Analytics SWR Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        streamer_id = int(streamer["id"])
        cache_key = f"s{streamer_id}:today:g0"
        sentinel = {"stale": True}

        analytics.invalidate_overview_cache()
        with analytics._analytics_cache_lock:
            analytics._analytics_cache[cache_key] = (time.monotonic() - 60, sentinel)

        scheduled = []
        original_schedule = analytics._schedule_analytics_refresh
        analytics._schedule_analytics_refresh = lambda *args: scheduled.append(args)
        try:
            result = analytics.get_analytics_data(streamer_id=streamer_id, period="today")
        finally:
            analytics._schedule_analytics_refresh = original_schedule
            analytics.invalidate_overview_cache()

        self.assertEqual(result, sentinel)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], cache_key)


if __name__ == "__main__":
    unittest.main()
