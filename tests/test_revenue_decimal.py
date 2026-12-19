"""
D-06: Decimal + ROUND_HALF_UP in der Revenue-Berechnung.

compute_gift_revenue rechnet intern mit Decimal (aus String-Repräsentation,
ohne Binär-Float-Artefakte) und rundet mit explizitem ROUND_HALF_UP auf
4 Nachkommastellen – deckungsgleich mit MariaDB ROUND() auf DECIMAL(14,4).
Die Rückgabe bleibt float (DBRow-/JSON-Kompatibilität).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import json
import unittest
from decimal import Decimal

from shared.db._base import DBRow, get_db
from shared.db.analytics import (
    get_analytics_data,
    get_dashboard_overview,
    invalidate_overview_cache,
)
from shared.db.gifts import record_gift_event
from shared.db.settings import update_settings
from shared.db.streamers import upsert_streamer
from shared.revenue import compute_gift_revenue, round_half_up


class TestRoundHalfUp(unittest.TestCase):
    def test_half_cases_round_up_decimal_exact(self):
        # 0.12325 ist binär knapp UNTER dem Halb-Wert: Pythons round() würde
        # abrunden, dezimales ROUND_HALF_UP (wie MariaDB) rundet auf.
        self.assertEqual(round_half_up(0.12325, 4), 0.1233)
        self.assertEqual(round_half_up("0.12325", 4), 0.1233)
        self.assertEqual(round_half_up(Decimal("0.12325"), 4), 0.1233)
        self.assertEqual(round_half_up(2.5, 0), 3.0)
        self.assertEqual(round_half_up(0.125, 2), 0.13)

    def test_round_half_up_matches_sql_round(self):
        with get_db() as conn:
            row = conn.execute("SELECT ROUND(0.12325, 4) AS r, ROUND(2.5, 0) AS r0").fetchone()
        self.assertEqual(round_half_up(0.12325, 4), float(row["r"]))
        self.assertEqual(round_half_up(2.5, 0), float(row["r0"]))


class TestComputeGiftRevenueDecimal(unittest.TestCase):
    def test_default_profile_exact_values(self):
        revenue = compute_gift_revenue(100, None)
        self.assertEqual(revenue["usd_gross"], 1.05)
        self.assertEqual(revenue["usd_net"], 0.525)
        self.assertEqual(revenue["eur_net"], 0.483)
        for value in revenue.values():
            self.assertIsInstance(value, float)

    def test_returns_are_json_serializable_floats(self):
        revenue = compute_gift_revenue(12345, None)
        json.dumps(revenue)

    def test_no_binary_float_artifacts(self):
        # 0.1 + 0.2-Problematik: Decimal(str()) vermeidet Binär-Artefakte.
        profile = {
            "coin_price_usd": 0.1,
            "creator_share_pct": 1.0,
            "agency_share_pct": 0.0,
            "payout_fee_pct": 0.0,
            "tax_pct": 0.0,
            "fx_rate": 1.0,
            "coin_price_uncertainty_pct": 0.0,
            "creator_share_uncertainty_pct": 0.0,
            "agency_share_max_pct": 0.0,
            "tax_max_pct": 0.0,
            "fx_uncertainty_pct": 0.0,
        }
        revenue = compute_gift_revenue(3, profile)
        self.assertEqual(revenue["usd_gross"], 0.3)
        self.assertEqual(revenue["usd_net"], 0.3)

    def test_dbrow_compatibility_decimal_to_float(self):
        # DBRow normalisiert DECIMAL-Spalten weiterhin zentral zu float.
        row = DBRow({"usd_net": Decimal("1.2345"), "created_at": None})
        self.assertIsInstance(row["usd_net"], float)
        self.assertAlmostEqual(row["usd_net"], 1.2345)

    def test_written_gift_matches_compute_output_exactly(self):
        streamer = upsert_streamer("decimal_probe")
        sid = int(streamer["id"])
        event, created = record_gift_event(
            streamer_id=sid,
            sender_username="decimal_fan",
            gift_name="Rose",
            diamond_count=7,
            repeat_count=3,
            event_uid="decimal-probe-1",
            source="test",
            created_at="2026-12-19T10:00:00",
        )
        self.assertTrue(created)
        expected = compute_gift_revenue(21, None)
        with get_db() as conn:
            row = conn.execute(
                "SELECT usd_net, eur_net, usd_gross, eur_gross FROM gift_events WHERE event_uid = 'decimal-probe-1'"
            ).fetchone()
        # DECIMAL(14,4)-Spalte muss exakt dem gerundeten Compute-Wert entsprechen.
        self.assertAlmostEqual(float(row["usd_net"]), expected["usd_net"], places=4)
        self.assertAlmostEqual(float(row["usd_gross"]), expected["usd_gross"], places=4)
        self.assertIsNotNone(event)

    def test_analytics_display_uses_round_half_up(self):
        streamer = upsert_streamer("decimal_display_probe")
        sid = int(streamer["id"])
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO gift_events (
                    streamer_id, sender_username, gift_name, diamond_count,
                    repeat_count, total_coins, usd_net, eur_net, usd_gross,
                    eur_gross, event_uid, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    "decimal_display_fan",
                    "Rose",
                    1,
                    1,
                    1,
                    2.675,
                    2.675,
                    2.675,
                    2.675,
                    "decimal-display-1",
                    "2026-12-19T10:00:00",
                ),
            )

        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()
        try:
            analytics = get_analytics_data(
                streamer_id=sid, period="all", force_refresh=True
            )
            self.assertEqual(analytics["totals"]["usd_net"], 2.68)
            self.assertEqual(analytics["totals"]["eur_net"], 2.68)

            overview = get_dashboard_overview(period="all", force_refresh=True)
            probe = next(
                row for row in overview["streamers"] if int(row["id"]) == sid
            )
            self.assertEqual(probe["usd_net"], 2.68)
            self.assertEqual(probe["eur_gross"], 2.68)
        finally:
            update_settings({"gift_rollups_ready": 0})
            invalidate_overview_cache()


if __name__ == "__main__":
    unittest.main()
