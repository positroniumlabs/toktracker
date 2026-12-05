"""
Regressionstest für das Zeitstempel-Format der Perioden-Cutoffs.

Hintergrund: `gift_events`/`tiktok_battles` speichern ISO-Trenner
(`2026-12-04T15:30:00`), `chat_messages`/`api_calls`/`page_views` Leerzeichen
(`2026-12-04 15:30:00`). Die Queries vergleichen die Werte lexikographisch
als String. Ein Cutoff im falschen Format verfälschte die Zeiträume:
weil `'T' > ' '` zählten alle Events des Cutoff-Tages mit, obwohl sie vor
der Cutoff-Uhrzeit lagen ("24h"-Summen produktiv um ~24 % zu hoch).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from datetime import datetime, timedelta

import shared.db._base as db_base
from shared.db._base import _get_period_cutoff


class TestPeriodCutoffFormat(unittest.TestCase):
    def test_money_tables_use_iso_separator_by_default(self):
        # gift_events/tiktok_battles sind T-formatiert -> Default muss T sein.
        for period in ("today", "24h", "7d", "30d"):
            with self.subTest(period=period):
                cutoff = _get_period_cutoff(period)
                self.assertIsNotNone(cutoff)
                self.assertEqual(len(cutoff), 19)
                self.assertEqual(cutoff[10], "T", f"{period}-Cutoff muss ISO-T sein: {cutoff}")

    def test_space_tables_get_explicit_space_cutoff(self):
        for period in ("today", "24h", "7d", "30d"):
            with self.subTest(period=period):
                cutoff = _get_period_cutoff(period, iso=False)
                self.assertIsNotNone(cutoff)
                self.assertEqual(len(cutoff), 19)
                self.assertEqual(cutoff[10], " ", f"{period}-Cutoff muss Space sein: {cutoff}")

    def test_unknown_period_returns_none(self):
        self.assertIsNone(_get_period_cutoff("all"))
        self.assertIsNone(_get_period_cutoff("gibtsnicht", iso=False))

    def test_cutoff_values_match_expected_datetimes(self):
        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ARG003 - Test-Determinismus
                return cls(2026, 12, 5, 15, 30, 0)

        original = db_base.datetime
        db_base.datetime = _FixedDatetime
        try:
            self.assertEqual(_get_period_cutoff("today"), "2026-12-05T00:00:00")
            self.assertEqual(_get_period_cutoff("24h"), "2026-12-04T15:30:00")
            self.assertEqual(_get_period_cutoff("7d"), "2026-11-28T15:30:00")
            self.assertEqual(_get_period_cutoff("30d"), "2026-11-05T15:30:00")
            self.assertEqual(_get_period_cutoff("24h", iso=False), "2026-12-04 15:30:00")
        finally:
            db_base.datetime = original

    def test_iso_cutoff_excludes_events_before_cutoff_on_cutoff_day(self):
        # Der Kernfehler: Event am Cutoff-Tag, aber VOR der Cutoff-Uhrzeit.
        # Mit altem Space-Cutoff waere "2026-12-04T05:00:00" >= "2026-12-04 15:30:00"
        # wahr ('T' > ' ') und faelschlich im "24h"-Zeitraum enthalten.
        cutoff = "2026-12-04T15:30:00"
        self.assertLess("2026-12-04T05:00:00", cutoff)
        self.assertGreaterEqual("2026-12-04T23:00:00", cutoff)
        self.assertLess("2026-12-03T23:59:59", cutoff)

    def test_space_cutoff_orders_space_rows_correctly(self):
        # Spiegelbild fuer die Space-Tabellen (chat_messages/api_calls/page_views).
        cutoff = "2026-12-04 15:30:00"
        self.assertLess("2026-12-04 05:00:00", cutoff)
        self.assertGreaterEqual("2026-12-04 23:00:00", cutoff)
        self.assertLess("2026-12-03 23:59:59", cutoff)


class TestPeriodFiltersOnRealData(unittest.TestCase):
    """End-to-End: Eintrag außerhalb des 24h-Fensters darf nicht mehr zählen."""

    def _insert_streamer_and_gift(self, created_at: str, diamonds: int) -> None:
        from shared.db.gifts import record_gift_event
        from shared.db.streamers import upsert_streamer

        upsert_streamer("cutoff_probe", display_name="Cutoff Probe")
        with db_base.get_db() as conn:
            streamer_id = int(
                conn.execute(
                    "SELECT id FROM streamers WHERE username = ?", ("cutoff_probe",)
                ).fetchone()["id"]
            )
        record_gift_event(
            streamer_id=streamer_id,
            sender_username="prober",
            gift_name="probe",
            diamond_count=diamonds,
            repeat_count=1,
            session_id=None,
            source="test",
            created_at=created_at,
        )

    def test_24h_window_excludes_older_gift(self):
        from shared.db.analytics import get_dashboard_overview

        now = datetime.now()
        self._insert_streamer_and_gift(
            (now - timedelta(hours=23)).isoformat(timespec="seconds"), diamonds=100
        )
        # Falle: älter als 24h und (je nach Tageszeit) am selben Kalendertag wie
        # der Cutoff -> mit altem Space-Cutoff fälschlich im "24h"-Zeitraum.
        self._insert_streamer_and_gift(
            (now - timedelta(hours=25, minutes=5)).isoformat(timespec="seconds"), diamonds=500
        )

        overview = get_dashboard_overview(period="24h", force_refresh=True)
        probe = next(
            (s for s in overview.get("streamers", []) if s.get("username") == "cutoff_probe"),
            None,
        )
        self.assertIsNotNone(probe, "cutoff_probe fehlt im Overview")
        self.assertEqual(int(probe.get("total_coins", -1)), 100)
        self.assertEqual(int(probe.get("gift_events_count", -1)), 1)


if __name__ == "__main__":
    unittest.main()
