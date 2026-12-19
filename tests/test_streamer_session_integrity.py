"""
D-04/D-05/D-10/D-11/F-10: Streamer-, Session- und Gift-Integrität.

- D-04: atomare GREATEST()-Updates für Session-Peakwerte (kein Lost Update).
- D-05: Streamer-Delete räumt auch globale Perioden-Aggregate + Caches auf.
- D-10: ungültige streamer_id wird typisiert abgelehnt (nicht still global).
- D-11: Idempotency-Key für manuelle Gifts + Session-Validierung.
- F-10: genau eine aktive Session pro Streamer (generierte Spalte + Unique).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import inspect
import unittest
from unittest import mock

import pymysql

import shared.db.streamers as streamers_module
from shared.db._base import get_db
from shared.db.analytics import get_analytics_data, invalidate_overview_cache
from shared.db.errors import (
    InvalidStreamerIdError,
    SessionMismatchError,
    StreamerNotFoundError,
)
from shared.db.gifts import record_gift_event
from shared.db.rollups import rebuild_gift_rollups, rebuild_period_caches
from shared.db.settings import update_settings
from shared.db.streamers import (
    delete_streamer,
    start_stream_session,
    update_stream_session_metrics,
    upsert_streamer,
)


class TestAtomicSessionMetrics(unittest.TestCase):
    """D-04: GREATEST()-Updates statt Read-Modify-Write."""

    def setUp(self):
        self.streamer = upsert_streamer("metrics_probe")
        self.sid = int(self.streamer["id"])
        self.session_id = start_stream_session(self.sid, room_id="room-1")

    def tearDown(self):
        with get_db() as conn:
            conn.execute(
                "UPDATE stream_sessions SET status='ended', ended_at=NOW() WHERE streamer_id = ? AND status='active'",
                (self.sid,),
            )

    def _peaks(self):
        with get_db() as conn:
            row = conn.execute(
                "SELECT peak_viewers, last_fan_tickets FROM stream_sessions WHERE id = ?",
                (self.session_id,),
            ).fetchone()
        return int(row["peak_viewers"]), int(row["last_fan_tickets"])

    def test_lower_values_never_decrease_peaks(self):
        update_stream_session_metrics(self.session_id, viewer_count=100, room_fan_tickets=500)
        self.assertEqual(self._peaks(), (100, 500))
        update_stream_session_metrics(self.session_id, viewer_count=50, room_fan_tickets=100)
        self.assertEqual(self._peaks(), (100, 500))
        update_stream_session_metrics(self.session_id, viewer_count=150, room_fan_tickets=50)
        self.assertEqual(self._peaks(), (150, 500))

    def test_none_params_leave_values_unchanged(self):
        update_stream_session_metrics(self.session_id, viewer_count=80, room_fan_tickets=400)
        update_stream_session_metrics(self.session_id, viewer_count=None, room_fan_tickets=None)
        self.assertEqual(self._peaks(), (80, 400))
        update_stream_session_metrics(self.session_id, viewer_count=None, room_fan_tickets=900)
        self.assertEqual(self._peaks(), (80, 900))

    def test_no_read_modify_write_pattern(self):
        # Regression-Guard: die Funktion darf nicht mehr erst SELECTen und
        # dann in Python maximieren (Lost-Update-Anti-Pattern).
        source = inspect.getsource(streamers_module.update_stream_session_metrics)
        self.assertIn("GREATEST", source)
        self.assertNotIn("SELECT peak_viewers", source)


class TestStreamerDeleteCleanup(unittest.TestCase):
    """D-05: Delete räumt Rollups, Perioden-Aggregate und Caches auf."""

    def setUp(self):
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()

    def tearDown(self):
        update_settings({"gift_rollups_ready": 0})
        invalidate_overview_cache()

    def test_delete_cleans_period_caches_and_rollups(self):
        streamer = upsert_streamer("delete_probe")
        sid = int(streamer["id"])
        record_gift_event(
            streamer_id=sid,
            sender_username="delete_fan",
            gift_name="Rose",
            diamond_count=500,
            repeat_count=1,
            event_uid="delete-probe-1",
            source="test",
            created_at="2026-12-19T10:00:00",
        )
        rebuild_gift_rollups(activate=True)

        with get_db() as conn:
            before = conn.execute(
                "SELECT COUNT(*) AS c FROM gift_sender_top WHERE sender_username = 'delete_fan'"
            ).fetchone()
            self.assertGreater(int(before["c"]), 0, "Sender muss vor dem Delete im Perioden-Cache sein")

        self.assertTrue(delete_streamer(sid))

        with get_db() as conn:
            for table in ("gift_daily", "gift_daily_sender", "gift_daily_gift", "gift_hourly", "gift_session"):
                row = conn.execute(
                    f"SELECT COUNT(*) AS c FROM {table} WHERE streamer_id = ?", (sid,)
                ).fetchone()
                self.assertEqual(int(row["c"]), 0, f"{table} nicht bereinigt")
            # Globale Perioden-Caches wurden neu aufgebaut: Sender ist raus.
            after = conn.execute(
                "SELECT COUNT(*) AS c FROM gift_sender_top WHERE sender_username = 'delete_fan'"
            ).fetchone()
            self.assertEqual(int(after["c"]), 0, "gift_sender_top nicht bereinigt (D-05)")
            stats = conn.execute(
                "SELECT unique_gifters FROM gift_period_stats WHERE period = 'all'"
            ).fetchone()
            raw = conn.execute(
                "SELECT COUNT(DISTINCT sender_username) AS u FROM gift_events"
            ).fetchone()
            if stats is not None:
                self.assertEqual(int(stats["unique_gifters"]), int(raw["u"]))
        self.assertFalse(delete_streamer(sid))  # bereits gelöscht


class TestAnalyticsStreamerValidation(unittest.TestCase):
    """D-10: ungültige streamer_id -> typisierter Fehler statt Global-Scope."""

    def test_unknown_id_raises_not_found(self):
        with self.assertRaises(StreamerNotFoundError):
            get_analytics_data(streamer_id=99999999, period="all", force_refresh=True)

    def test_invalid_id_raises_invalid(self):
        for bad in (0, -5):
            with self.subTest(bad=bad), self.assertRaises(InvalidStreamerIdError):
                get_analytics_data(streamer_id=bad, period="all", force_refresh=True)

    def test_valid_id_still_works(self):
        streamer = upsert_streamer("analytics_valid_probe")
        data = get_analytics_data(
            streamer_id=int(streamer["id"]), period="all", force_refresh=True
        )
        self.assertEqual(int(data["selected_streamer_id"]), int(streamer["id"]))
        self.assertIsNotNone(data["selected_streamer"])

    def test_none_still_means_global(self):
        data = get_analytics_data(streamer_id=None, period="all", force_refresh=True)
        self.assertIsNone(data["selected_streamer_id"])


class TestManualGiftIdempotency(unittest.TestCase):
    """D-11: Idempotency-Key + Session-Validierung für manuelle Gifts."""

    def setUp(self):
        self.streamer = upsert_streamer("manual_gift_probe")
        self.sid = int(self.streamer["id"])
        self.other = upsert_streamer("manual_gift_other")
        self.other_sid = int(self.other["id"])

    def tearDown(self):
        with get_db() as conn:
            conn.execute(
                "UPDATE stream_sessions SET status='ended', ended_at=NOW() WHERE status='active' AND streamer_id IN (?, ?)",
                (self.sid, self.other_sid),
            )

    def test_idempotency_key_deduplicates_double_submit(self):
        event1, created1 = record_gift_event(
            streamer_id=self.sid,
            sender_username="manual_fan",
            gift_name="Rose",
            diamond_count=100,
            idempotency_key="req-abc-123",
            source="manual",
            created_at="2026-12-19T10:00:00",
        )
        event2, created2 = record_gift_event(
            streamer_id=self.sid,
            sender_username="manual_fan",
            gift_name="Rose",
            diamond_count=100,
            idempotency_key="req-abc-123",
            source="manual",
            created_at="2026-12-19T10:00:00",
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertIsNone(event2)
        with get_db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, MAX(event_uid) AS uid FROM gift_events WHERE event_uid = ?",
                ("manual:req-abc-123",),
            ).fetchone()
        self.assertEqual(int(row["c"]), 1)
        self.assertEqual(str(row["uid"]), "manual:req-abc-123")

    def test_session_validation_rejects_foreign_session(self):
        foreign_session = start_stream_session(self.other_sid, room_id="other-room")
        with self.assertRaises(SessionMismatchError):
            record_gift_event(
                streamer_id=self.sid,
                sender_username="foreign_fan",
                gift_name="Rose",
                diamond_count=100,
                session_id=foreign_session,
                validate_session=True,
                source="manual",
                created_at="2026-12-19T10:00:00",
            )
        with get_db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM gift_events WHERE sender_username = 'foreign_fan'"
            ).fetchone()
        self.assertEqual(int(row["c"]), 0, "Gift mit fremder Session darf nicht gespeichert werden")

    def test_session_validation_accepts_own_session(self):
        own_session = start_stream_session(self.sid, room_id="own-room")
        event, created = record_gift_event(
            streamer_id=self.sid,
            sender_username="manual_fan",
            gift_name="Rose",
            diamond_count=100,
            session_id=own_session,
            validate_session=True,
            source="manual",
            created_at="2026-12-19T10:00:00",
        )
        self.assertTrue(created)
        self.assertEqual(int(event["session_id"]), own_session)

    def test_battle_id_assignment_stored(self):
        event, created = record_gift_event(
            streamer_id=self.sid,
            sender_username="manual_fan",
            gift_name="Rose",
            diamond_count=100,
            battle_id=4242,
            source="manual",
            created_at="2026-12-19T10:00:00",
        )
        self.assertTrue(created)
        self.assertEqual(int(event["battle_id"]), 4242)


class TestSingleActiveSession(unittest.TestCase):
    """F-10: genau eine aktive Session pro Streamer."""

    def setUp(self):
        self.streamer = upsert_streamer("session_unique_probe")
        self.sid = int(self.streamer["id"])

    def tearDown(self):
        with get_db() as conn:
            conn.execute(
                "UPDATE stream_sessions SET status='ended', ended_at=NOW() WHERE streamer_id = ? AND status='active'",
                (self.sid,),
            )

    def test_generated_column_and_unique_index_exist(self):
        with get_db() as conn:
            col = conn.execute(
                """
                SELECT EXTRA FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'stream_sessions' AND COLUMN_NAME = 'active_streamer_id'
                """
            ).fetchone()
            self.assertIsNotNone(col, "generierte Spalte active_streamer_id fehlt")
            self.assertIn("GENERATED", str(col["EXTRA"]).upper())
            idx = conn.execute(
                """
                SELECT NON_UNIQUE FROM INFORMATION_SCHEMA.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'stream_sessions'
                  AND INDEX_NAME = 'uq_stream_sessions_active'
                LIMIT 1
                """
            ).fetchone()
            self.assertIsNotNone(idx, "Unique-Index uq_stream_sessions_active fehlt")
            self.assertEqual(int(idx[0]), 0)

    def test_second_active_session_rejected_by_database(self):
        start_stream_session(self.sid, room_id="room-a")
        with get_db() as conn, self.assertRaises(pymysql.err.IntegrityError):
            conn.execute(
                """
                    INSERT INTO stream_sessions (streamer_id, room_id, title, started_at, status)
                    VALUES (?, 'room-b', '', NOW(), 'active')
                    """,
                (self.sid,),
            )

    def test_start_with_new_room_ends_previous_session(self):
        s1 = start_stream_session(self.sid, room_id="room-a")
        s2 = start_stream_session(self.sid, room_id="room-b")
        self.assertNotEqual(s1, s2)
        with get_db() as conn:
            rows = conn.execute(
                "SELECT id, status FROM stream_sessions WHERE streamer_id = ? ORDER BY id",
                (self.sid,),
            ).fetchall()
        statuses = {int(r["id"]): str(r["status"]) for r in rows}
        self.assertEqual(statuses[s1], "ended")
        self.assertEqual(statuses[s2], "active")

    def test_start_same_room_returns_existing_session(self):
        s1 = start_stream_session(self.sid, room_id="room-a")
        s2 = start_stream_session(self.sid, room_id="room-a")
        self.assertEqual(s1, s2)

    def test_duplicate_race_falls_back_to_winning_session(self):
        # Simuliert den Unique-Race: der eigene Insert verliert (1062), die
        # zwischenzeitlich aktive Session des Gewinners wird zurückgegeben.
        winner_session = start_stream_session(self.sid, room_id="room-a")
        duplicate_error = pymysql.err.IntegrityError(1062, "Duplicate entry '1' for key 'uq_stream_sessions_active'")
        with mock.patch.object(
            streamers_module, "_start_stream_session_once", side_effect=duplicate_error
        ):
            result = start_stream_session(self.sid, room_id="room-b")
        self.assertEqual(result, winner_session)


if __name__ == "__main__":
    unittest.main()
