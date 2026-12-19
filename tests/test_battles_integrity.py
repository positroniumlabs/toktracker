"""
F-04/D-12/D-03: Battle-Integrität.

- F-04: atomarer Schreibpfad (INSERT ... ON DUPLICATE KEY UPDATE) auf dem
  Unique-Key (streamer_id, battle_id); leere battle_id wird zu NULL.
- D-12: Alle Battle-Kennzahlen auf derselben deduplizierten Menge.
- D-03: Gifts werden stabil einem Battle zugeordnet (keine Doppelzählung bei
  überlappenden Zeitfenstern); Revenue-Snapshot ab Battle-Start.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared.db._base import get_db
from shared.db.battles import (
    get_battle_stats,
    get_battles_list,
    record_battle_finish,
    record_battle_start,
)
from shared.db.gifts import record_gift_event
from shared.db.revenue import (
    get_default_revenue_profile,
    update_revenue_profile,
)
from shared.db.streamers import upsert_streamer
from shared.revenue import compute_gift_revenue


class TestBattleAtomicUpsert(unittest.TestCase):
    """F-04: atomarer Upsert + NULL-Normalisierung + Unique-Index."""

    def setUp(self):
        self.streamer = upsert_streamer("battle_upsert_probe")
        self.sid = int(self.streamer["id"])

    def test_duplicate_start_returns_same_id_and_single_row(self):
        id1 = record_battle_start(
            streamer_id=self.sid,
            battle_id="battle-upsert-001",
            opponent_username="opp_a",
            started_at="2026-12-19T10:00:00",
        )
        id2 = record_battle_start(
            streamer_id=self.sid,
            battle_id="battle-upsert-001",
            opponent_username="opp_a",
            opponent_user_id="42",
            started_at="2026-12-19T10:00:00",
        )
        self.assertEqual(id1, id2)
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, opponent_user_id FROM tiktok_battles WHERE streamer_id = ? AND battle_id = ?",
                (self.sid, "battle-upsert-001"),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        # Metadaten-Merge: bisher leeres Feld wird nachgezogen.
        self.assertEqual(str(rows[0]["opponent_user_id"]), "42")

    def test_empty_battle_id_normalized_to_null_and_not_deduplicated(self):
        id1 = record_battle_start(streamer_id=self.sid, battle_id="", started_at="2026-12-19T10:00:00")
        id2 = record_battle_start(streamer_id=self.sid, battle_id="  ", started_at="2026-12-19T11:00:00")
        self.assertNotEqual(id1, id2)
        with get_db() as conn:
            rows = conn.execute(
                "SELECT battle_id FROM tiktok_battles WHERE id IN (?, ?)", (id1, id2)
            ).fetchall()
        self.assertTrue(all(r["battle_id"] is None for r in rows))

    def test_unique_index_exists(self):
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT NON_UNIQUE FROM INFORMATION_SCHEMA.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'tiktok_battles'
                  AND INDEX_NAME = 'uq_battles_streamer_battle'
                LIMIT 1
                """
            ).fetchone()
        self.assertIsNotNone(row, "Unique-Index uq_battles_streamer_battle fehlt")
        self.assertEqual(int(row[0]), 0, "Index muss UNIQUE sein")

    def test_finished_battle_status_not_reset_by_late_start_event(self):
        bid = record_battle_start(
            streamer_id=self.sid, battle_id="battle-finish-001", started_at="2026-12-19T10:00:00"
        )
        record_battle_finish(
            battle_db_id=bid, streamer_score=10, opponent_score=5, result="WIN",
            ended_at="2026-12-19T10:05:00",
        )
        # Spätes START-Event für dasselbe Battle darf den Status nicht zurücksetzen.
        again = record_battle_start(
            streamer_id=self.sid, battle_id="battle-finish-001", started_at="2026-12-19T10:00:00"
        )
        self.assertEqual(again, bid)
        with get_db() as conn:
            row = conn.execute(
                "SELECT status, result FROM tiktok_battles WHERE id = ?", (bid,)
            ).fetchone()
        self.assertEqual(str(row["status"]), "finished")
        self.assertEqual(str(row["result"]), "WIN")


class TestBattleStatsDedup(unittest.TestCase):
    """D-12: Stats auf derselben deduplizierten Menge – auch mit Altduplikaten."""

    def setUp(self):
        self.streamer_a = upsert_streamer("battle_dedup_a")
        self.streamer_b = upsert_streamer("battle_dedup_b")
        self.sid_a = int(self.streamer_a["id"])
        self.sid_b = int(self.streamer_b["id"])
        # Isolierung: die Test-DB wird pro Lauf geteilt; für die globalen
        # Stats-Assertions startet diese Klasse mit leerer Battle-Tabelle.
        with get_db() as conn:
            conn.execute("DELETE FROM tiktok_battles")

    def _insert_battle_row(self, streamer_id: int, battle_id, result: str, coins: int) -> int:
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO tiktok_battles (
                    streamer_id, battle_id, opponent_username, started_at, created_at,
                    result, status, coins_earned
                ) VALUES (?, ?, 'rival_x', '2026-12-19T10:00:00', '2026-12-19T10:00:00', ?, 'finished', ?)
                """,
                (streamer_id, battle_id, result, coins),
            )
            return int(cur.lastrowid)

    def test_stats_consistent_with_legacy_duplicates(self):
        # Unique-Index temporär entfernen, um Altbestand-Duplikate zu simulieren.
        with get_db() as conn:
            conn.execute("DROP INDEX uq_battles_streamer_battle ON tiktok_battles")
        inserted_ids = []
        try:
            # Zwei identische Zeilen für A (echtes Duplikat) + Partnerzeile für B
            # (internes Duell, gleiche battle_id) + eine NULL-battle_id Zeile.
            inserted_ids.append(self._insert_battle_row(self.sid_a, "dup-battle-1", "WIN", 100))
            inserted_ids.append(self._insert_battle_row(self.sid_a, "dup-battle-1", "WIN", 100))
            inserted_ids.append(self._insert_battle_row(self.sid_b, "dup-battle-1", "LOSE", 60))
            inserted_ids.append(self._insert_battle_row(self.sid_a, None, "DRAW", 5))

            stats_a = get_battle_stats(streamer_id=self.sid_a, period="all")
            # A: 'dup-battle-1' zählt einmal (MIN(id)), NULL-Zeile einzeln.
            self.assertEqual(stats_a["total_battles"], 2)
            self.assertEqual(stats_a["wins"], 1)
            self.assertEqual(stats_a["draws"], 1)
            self.assertEqual(stats_a["total_coins"], 105)

            stats_global = get_battle_stats(period="all")
            # Global: battle_id über alle Streamer dedupliziert (wie Listenansicht).
            self.assertEqual(stats_global["total_battles"], 2)
            self.assertEqual(stats_global["wins"], 1)
            self.assertEqual(stats_global["draws"], 1)
            # Konsistenz: Total = Wins + Losses + Draws + Ongoing (hier ohne Ongoing).
            self.assertEqual(
                stats_global["total_battles"],
                stats_global["wins"] + stats_global["losses"] + stats_global["draws"] + stats_global["ongoing"],
            )

            # Listenansicht nutzt dieselbe Deduplikationslogik und bleibt NULL-sicher.
            listing = get_battles_list(period="all", limit=100)
            listed_ids = {int(b["id"]) for b in listing["battles"] if int(b.get("streamer_id") or 0) in (self.sid_a, self.sid_b)}
            self.assertIn(inserted_ids[0], listed_ids)
            self.assertNotIn(inserted_ids[1], listed_ids)  # Duplikat konsolidiert
            self.assertIn(inserted_ids[3], listed_ids)     # NULL-Zeile sichtbar
        finally:
            with get_db() as conn:
                if inserted_ids:
                    placeholders = ",".join("?" for _ in inserted_ids)
                    conn.execute(
                        f"DELETE FROM tiktok_battles WHERE id IN ({placeholders})",
                        tuple(inserted_ids),
                    )
                conn.execute(
                    "CREATE UNIQUE INDEX uq_battles_streamer_battle "
                    "ON tiktok_battles (streamer_id, battle_id)"
                )


class TestBattleRevenueAssignment(unittest.TestCase):
    """D-03: stabile Gift-Zuordnung + Revenue-Snapshot."""

    def setUp(self):
        self.streamer = upsert_streamer("battle_revenue_probe")
        self.sid = int(self.streamer["id"])

    def _gift(self, ts: str, coins: int, uid: str) -> None:
        record_gift_event(
            streamer_id=self.sid,
            sender_username="fan_x",
            gift_name="Rose",
            diamond_count=coins,
            repeat_count=1,
            event_uid=uid,
            source="test",
            created_at=ts,
        )

    def test_overlapping_battles_do_not_double_count(self):
        b1 = record_battle_start(
            streamer_id=self.sid, battle_id="overlap-b1-001", started_at="2026-12-19T10:00:00"
        )
        b2 = record_battle_start(
            streamer_id=self.sid, battle_id="overlap-b2-001", started_at="2026-12-19T10:30:00"
        )
        self._gift("2026-12-19T10:15:00", 100, "ov-g1")
        self._gift("2026-12-19T10:45:00", 200, "ov-g2")
        self._gift("2026-12-19T11:15:00", 300, "ov-g3")

        res1 = record_battle_finish(
            battle_db_id=b1, streamer_score=1, opponent_score=0, result="WIN",
            ended_at="2026-12-19T11:00:00",
        )
        res2 = record_battle_finish(
            battle_db_id=b2, streamer_score=1, opponent_score=0, result="WIN",
            ended_at="2026-12-19T11:30:00",
        )

        # Battle 1 (Fenster 10:00-11:00) erhält g1+g2 = 300 Coins.
        self.assertEqual(int(res1["coins_earned"]), 300)
        # Battle 2 (Fenster 10:30-11:30) erhält nur noch g3 = 300 Coins;
        # g2 ist bereits Battle 1 zugeordnet und wird nicht doppelt gezählt.
        self.assertEqual(int(res2["coins_earned"]), 300)

        with get_db() as conn:
            assignments = {
                str(r["event_uid"]): r["battle_id"]
                for r in conn.execute(
                    "SELECT event_uid, battle_id FROM gift_events WHERE event_uid IN ('ov-g1','ov-g2','ov-g3')"
                ).fetchall()
            }
        self.assertEqual(assignments["ov-g1"], b1)
        self.assertEqual(assignments["ov-g2"], b1)
        self.assertEqual(assignments["ov-g3"], b2)

    def test_revenue_uses_start_snapshot(self):
        default_profile = get_default_revenue_profile()
        self.assertIsNotNone(default_profile)
        profile_id = int(default_profile["id"])
        original_price = float(default_profile["coin_price_usd"])

        bid = record_battle_start(
            streamer_id=self.sid, battle_id="snapshot-b1-001", started_at="2026-12-19T10:00:00"
        )
        with get_db() as conn:
            row = conn.execute(
                "SELECT coin_price_usd, revenue_profile_id FROM tiktok_battles WHERE id = ?", (bid,)
            ).fetchone()
        # D-03: Snapshot wurde bei Start gespeichert.
        self.assertIsNotNone(row["coin_price_usd"])
        self.assertAlmostEqual(float(row["coin_price_usd"]), original_price, places=6)
        self.assertEqual(int(row["revenue_profile_id"]), profile_id)

        self._gift("2026-12-19T10:10:00", 1000, "snap-g1")

        # Profilpreis NACH Battle-Start massiv ändern.
        update_revenue_profile(profile_id, {"coin_price_usd": 0.09})
        try:
            res = record_battle_finish(
                battle_db_id=bid, streamer_score=1, opponent_score=0, result="WIN",
                ended_at="2026-12-19T11:00:00",
            )
            # Erwertet mit dem START-Snapshot (alter Preis), nicht mit 0.09.
            expected = compute_gift_revenue(1000, {**default_profile, "coin_price_usd": original_price})
            self.assertAlmostEqual(float(res["usd_gross"]), expected["usd_gross"], places=4)
            self.assertNotAlmostEqual(float(res["usd_gross"]), 1000 * 0.09, places=4)
        finally:
            update_revenue_profile(profile_id, {"coin_price_usd": original_price})

    def test_revenue_keeps_four_decimal_places(self):
        bid = record_battle_start(
            streamer_id=self.sid,
            battle_id="decimal-b1-001",
            started_at="2026-12-19T10:00:00",
        )
        with get_db() as conn:
            conn.execute(
                """
                UPDATE tiktok_battles
                SET coin_price_usd = 0.012345, creator_share_pct = 1,
                    agency_share_pct = 0, payout_fee_pct = 0,
                    tax_pct = 0, fx_rate = 1
                WHERE id = ?
                """,
                (bid,),
            )
        self._gift("2026-12-19T10:10:00", 1000, "decimal-g1")

        res = record_battle_finish(
            battle_db_id=bid,
            streamer_score=1,
            opponent_score=0,
            result="WIN",
            ended_at="2026-12-19T11:00:00",
        )

        self.assertAlmostEqual(float(res["usd_gross"]), 12.345, places=4)
        self.assertAlmostEqual(float(res["usd_net"]), 12.345, places=4)
        self.assertNotAlmostEqual(float(res["usd_gross"]), 12.35, places=4)


if __name__ == "__main__":
    unittest.main()
