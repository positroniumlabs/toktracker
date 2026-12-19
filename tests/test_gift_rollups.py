"""
Tests für die voraggregierten Gift-Rollups (Raw- vs. Rollup-Pfad).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared.database import (
    get_analytics_data,
    invalidate_overview_cache,
    rebuild_period_caches,
    record_gift_event,
    update_settings,
    upsert_streamer,
)


class TestGiftRollups(unittest.TestCase):
    def setUp(self):
        self.streamer = upsert_streamer(
            "rollup_test_streamer",
            display_name="Rollup Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        self.streamer_id = int(self.streamer["id"])
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()
        record_gift_event(
            self.streamer_id,
            "fan_a",
            "Rose",
            1,
            repeat_count=10,
            created_at="2026-01-15T12:00:00",
        )
        record_gift_event(
            self.streamer_id,
            "fan_b",
            "Lion",
            299,
            repeat_count=2,
            created_at="2026-01-16T18:30:00",
        )

    def tearDown(self):
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()

    def _analytics(self) -> dict:
        return get_analytics_data(
            streamer_id=self.streamer_id, period="all", force_refresh=True
        )

    def test_rollup_matches_raw_path(self):
        raw = self._analytics()

        update_settings({"gift_rollups_ready": 1})
        invalidate_overview_cache()
        rollup = self._analytics()

        for key in (
            "total_coins",
            "total_gifts_sent",
            "gift_events_count",
            "unique_gifters",
            "eur_net",
            "usd_net",
            "eur_gross",
            "usd_gross",
        ):
            self.assertEqual(raw["totals"][key], rollup["totals"][key], key)

        self.assertEqual(
            [(g["sender_username"], g["total_coins"]) for g in raw["top_gifters"]],
            [(g["sender_username"], g["total_coins"]) for g in rollup["top_gifters"]],
        )
        self.assertEqual(
            [(g["gift_name"], g["total_coins"]) for g in raw["top_gifts"]],
            [(g["gift_name"], g["total_coins"]) for g in rollup["top_gifts"]],
        )
        self.assertEqual(
            [(t["bucket"], t["coins"]) for t in raw["timeline"]],
            [(t["bucket"], t["coins"]) for t in rollup["timeline"]],
        )
        self.assertEqual(
            [(t["hour"], t["coins"]) for t in raw["time_of_day"]],
            [(t["hour"], t["coins"]) for t in rollup["time_of_day"]],
        )
        self.assertEqual(
            [(s["id"], s["total_coins"]) for s in raw["streamers_ranking"]],
            [(s["id"], s["total_coins"]) for s in rollup["streamers_ranking"]],
        )

    def test_period_caches_match_raw_for_all_scope(self):
        raw = get_analytics_data(period="all", force_refresh=True)
        raw_scoped = get_analytics_data(
            streamer_id=self.streamer_id, period="all", force_refresh=True
        )

        rebuild_period_caches()
        update_settings({"gift_rollups_ready": 1})
        invalidate_overview_cache()
        rollup = get_analytics_data(period="all", force_refresh=True)
        rollup_scoped = get_analytics_data(
            streamer_id=self.streamer_id, period="all", force_refresh=True
        )

        self.assertEqual(
            raw["totals"]["unique_gifters"], rollup["totals"]["unique_gifters"]
        )
        # Die Liste nur im eigenen Scope vergleichen: Globale Top-5-Grenzen
        # sind durch andere Testdaten und Gleichstand nicht deterministisch.
        self.assertEqual(
            [(g["sender_username"], g["total_coins"]) for g in raw_scoped["top_gifters"]],
            [(g["sender_username"], g["total_coins"]) for g in rollup_scoped["top_gifters"]],
        )

    def test_rollup_tracks_new_gifts(self):
        update_settings({"gift_rollups_ready": 1})
        invalidate_overview_cache()
        before = self._analytics()["totals"]["total_coins"]

        record_gift_event(
            self.streamer_id,
            "fan_a",
            "Rose",
            1,
            repeat_count=5,
            created_at="2026-01-15T13:00:00",
        )
        invalidate_overview_cache()
        after = self._analytics()["totals"]["total_coins"]

        self.assertEqual(after - before, 5)


if __name__ == "__main__":
    unittest.main()
