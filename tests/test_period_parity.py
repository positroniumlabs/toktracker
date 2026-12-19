"""
F-03: Paritätstests für die einheitliche, exakte rollierende Perioden-Semantik.

Alle Pfade (Raw/Overview/Analytics/Unique-Gifters/Period-Caches) müssen für
denselben Zeitraum dieselben Werte liefern. Tagesrollups dürfen für exakte
7d/30d-Cutoffs nicht verwendet werden; die Perioden-Caches werden aus den
Rohdaten mit dem exakten Cutoff aufgebaut.

Die Tests setzen die Uhr auf einen festen Zeitpunkt (via db_base.datetime),
legen Events VOR, INNERHALB und NACH der Cutoff-Stunde an und vergleichen
Raw-Pfad (Rollup-Gate aus) mit Rollup-Gate an sowie die Perioden-Caches mit
einer direkten Rohdaten-Abfrage.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from datetime import datetime

import shared.db._base as db_base
from shared.db._base import _get_period_cutoff, get_db
from shared.db.analytics import (
    get_analytics_data,
    get_dashboard_overview,
    invalidate_overview_cache,
)
from shared.db.gifts import record_gift_event
from shared.db.rollups import rebuild_gift_rollups, rebuild_period_caches
from shared.db.settings import update_settings
from shared.db.streamers import upsert_streamer

# Fester "Jetzt"-Zeitpunkt: 7d-Cutoff = 2026-12-12T15:30:00,
# 30d-Cutoff = 2026-11-19T15:30:00.
FIXED_NOW = datetime(2026, 12, 19, 15, 30, 0)


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # noqa: ARG003 - Test-Determinismus
        return cls(2026, 12, 19, 15, 30, 0)


class _PatchedNow:
    """Kontextmanager: friert db_base.datetime für _get_period_cutoff ein."""

    def __enter__(self):
        self._original = db_base.datetime
        db_base.datetime = _FixedDatetime
        return self

    def __exit__(self, *exc):
        db_base.datetime = self._original
        return False


class TestPeriodParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.streamer = upsert_streamer("parity_probe", display_name="Parity Probe")
        cls.streamer_id = int(cls.streamer["id"])
        # Events relativ zum 7d-Cutoff 2026-12-12T15:30:00:
        events = [
            # vor der Cutoff-Stunde -> außerhalb 7d
            ("2026-12-12T14:59:59", 100, "before_hour"),
            # in der Cutoff-Stunde, aber VOR der Cutoff-Zeit -> außerhalb 7d
            ("2026-12-12T15:00:00", 100, "before_cutoff"),
            # in der Cutoff-Stunde, NACH der Cutoff-Zeit -> innerhalb 7d
            ("2026-12-12T15:45:00", 200, "edge"),
            # nach der Cutoff-Stunde -> innerhalb 7d (gleicher Sender wie E3)
            ("2026-12-12T16:15:00", 50, "edge"),
            # aktuelles Event -> innerhalb 7d
            ("2026-12-19T12:00:00", 30, "recent"),
            # vor dem 30d-Cutoff (2026-11-19T15:30) -> außerhalb 30d
            ("2026-11-19T15:00:00", 70, "old30"),
            # innerhalb 30d, außerhalb 7d
            ("2026-11-20T10:00:00", 40, "mid30"),
        ]
        for idx, (ts, diamonds, sender) in enumerate(events):
            record_gift_event(
                streamer_id=cls.streamer_id,
                sender_username=sender,
                gift_name="Rose",
                diamond_count=diamonds,
                repeat_count=1,
                event_uid=f"parity-{idx}",
                source="test",
                created_at=ts,
            )

    def setUp(self):
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()

    def tearDown(self):
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()

    def _overview_streamer(self, period: str) -> dict:
        overview = get_dashboard_overview(period=period, force_refresh=True)
        probe = next(
            (s for s in overview.get("streamers", []) if int(s.get("id") or 0) == self.streamer_id),
            None,
        )
        self.assertIsNotNone(probe, "parity_probe fehlt im Overview")
        return probe

    def test_7d_exact_cutoff_raw_path(self):
        with _PatchedNow():
            probe = self._overview_streamer("7d")
            # Nur E3+E4+E5 zählen: 200+50+30 = 280 Coins, 3 Events, 2 Gifter.
            self.assertEqual(int(probe["total_coins"]), 280)
            self.assertEqual(int(probe["gift_events_count"]), 3)
            self.assertEqual(int(probe["unique_gifters"]), 2)

            analytics = get_analytics_data(
                streamer_id=self.streamer_id, period="7d", force_refresh=True
            )
            self.assertEqual(int(analytics["totals"]["total_coins"]), 280)
            self.assertEqual(int(analytics["totals"]["gift_events_count"]), 3)
            self.assertEqual(int(analytics["totals"]["unique_gifters"]), 2)

    def test_30d_exact_cutoff_raw_path(self):
        with _PatchedNow():
            probe = self._overview_streamer("30d")
            # 30d-Fenster ab 2026-11-19T15:30: E1+E2 (je 100, nur außerhalb 7d),
            # E3+E4+E5 (280) und E7 (40) = 520; E6 (15:00 vor Cutoff) zählt nicht.
            self.assertEqual(int(probe["total_coins"]), 520)
            self.assertEqual(int(probe["gift_events_count"]), 6)
            self.assertEqual(int(probe["unique_gifters"]), 5)

            analytics = get_analytics_data(
                streamer_id=self.streamer_id, period="30d", force_refresh=True
            )
            self.assertEqual(int(analytics["totals"]["total_coins"]), 520)
            self.assertEqual(int(analytics["totals"]["unique_gifters"]), 5)

    def test_rollup_gate_does_not_change_7d_30d_values(self):
        """Kern-Parität: Gate aus vs. Gate an muss für 7d/30d identisch sein."""
        with _PatchedNow():
            raw_overview = self._overview_streamer("7d")
            raw_analytics = get_analytics_data(
                streamer_id=self.streamer_id, period="7d", force_refresh=True
            )

            rebuild_gift_rollups(activate=True)
            invalidate_overview_cache()

            rollup_overview = self._overview_streamer("7d")
            rollup_analytics = get_analytics_data(
                streamer_id=self.streamer_id, period="7d", force_refresh=True
            )

            for key in ("total_coins", "gift_events_count", "unique_gifters", "eur_net", "usd_net"):
                self.assertEqual(
                    raw_overview[key],
                    rollup_overview[key],
                    f"Overview 7d divergiert bei {key}: raw={raw_overview[key]} rollup={rollup_overview[key]}",
                )
            for key in ("total_coins", "gift_events_count", "unique_gifters", "eur_net", "usd_net"):
                self.assertEqual(
                    raw_analytics["totals"][key],
                    rollup_analytics["totals"][key],
                    f"Analytics 7d divergiert bei {key}",
                )

            # Auch 30d muss unter aktivem Gate exakt bleiben.
            probe_30d = self._overview_streamer("30d")
            self.assertEqual(int(probe_30d["total_coins"]), 520)
            self.assertEqual(int(probe_30d["unique_gifters"]), 5)

    def test_period_caches_use_exact_rolling_cutoff(self):
        """gift_period_stats/gift_sender_top müssen dem Raw-Cutoff entsprechen."""
        with _PatchedNow():
            cutoff_7d = _get_period_cutoff("7d")
            self.assertEqual(cutoff_7d, "2026-12-12T15:30:00")

            rebuild_period_caches()

            with get_db() as conn:
                stats_row = conn.execute(
                    "SELECT unique_gifters FROM gift_period_stats WHERE period = '7d'"
                ).fetchone()
                self.assertIsNotNone(stats_row)
                # Direkte Rohdaten-Referenz mit demselben exakten Cutoff.
                raw_row = conn.execute(
                    "SELECT COUNT(DISTINCT sender_username) AS u FROM gift_events WHERE created_at >= ?",
                    (cutoff_7d,),
                ).fetchone()
                self.assertEqual(int(stats_row["unique_gifters"]), int(raw_row["u"]))

                # Der Sender 'before_cutoff' (Event 15:00, vor Cutoff 15:30) darf
                # in None der Perioden-Caches auftauchen, 'edge' schon.
                senders_7d = {
                    str(r["sender_username"])
                    for r in conn.execute(
                        "SELECT sender_username FROM gift_sender_top WHERE period = '7d'"
                    ).fetchall()
                }
                raw_senders_7d = {
                    str(r["sender_username"])
                    for r in conn.execute(
                        "SELECT DISTINCT sender_username FROM gift_events WHERE created_at >= ?",
                        (cutoff_7d,),
                    ).fetchall()
                }
                self.assertEqual(senders_7d, raw_senders_7d)
                self.assertNotIn("before_cutoff", senders_7d)
                self.assertNotIn("before_hour", senders_7d)

    def test_cutoff_boundaries_unified(self):
        """Der kanonische Cutoff ist für alle Pfade derselbe exakte Zeitstempel."""
        with _PatchedNow():
            self.assertEqual(_get_period_cutoff("7d"), "2026-12-12T15:30:00")
            self.assertEqual(_get_period_cutoff("30d"), "2026-11-19T15:30:00")
            self.assertEqual(_get_period_cutoff("24h"), "2026-12-18T15:30:00")
            self.assertEqual(_get_period_cutoff("today"), "2026-12-19T00:00:00")
            self.assertIsNone(_get_period_cutoff("all"))


if __name__ == "__main__":
    unittest.main()
