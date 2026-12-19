"""
F-10 Fencing-Token-Tests gegen die ECHTE MariaDB-Testdatenbank
(tests/_bootstrap mit Wegwerf-DB).

Geprüft wird der zentrale Mechanismus aus shared/db/leases.py:

- `streamers.lease_owner` existiert (Schema-Migration).
- Claim A, Claim B (überschreibt verwaiste ID), alter Owner A wird bei
  `assert_streamer_lease` UND bei `record_gift_event` abgelehnt und
  schreibt keine Row; B darf schreiben.
- `release_streamer_lease` ist conditional: Release A löscht B nicht,
  Release B räumt auf.
- Row-Lock-Atomicity mit zwei Verbindungen/Threads: Ein laufender Commit
  des alten Owners A (Guard hält SELECT ... FOR UPDATE bis zum Commit)
  wird gegen den Claim von B serialisiert – der Claim blockiert, bis A
  committed; danach ist A ungültig.
- Alle guarded Schreibpfade (Gift, Chat-Batch, Session start/metrics/end,
  Runtime-State, Battle start/scores/finish) lehnen einen veralteten Owner
  ab, bevor eine Zeile geschrieben wird; der aktuelle Owner darf schreiben.
- Aufrufe OHNE Owner (Monolith/Bestand) bleiben unguarded und grün.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import threading
import time
import unittest
from typing import Any, Dict, List, Optional

from shared.config import config
from shared.database import (
    LeaseMismatchError,
    assert_streamer_lease,
    batch_record_chat_messages,
    claim_streamer_lease,
    end_stream_session,
    get_db,
    record_battle_finish,
    record_battle_start,
    record_gift_event,
    release_streamer_lease,
    start_stream_session,
    update_battle_scores,
    update_stream_session_metrics,
    update_streamer_runtime_state,
    upsert_streamer,
)

OWNER_A = "ingest-testhost-a-001"
OWNER_B = "ingest-testhost-b-002"


class LeaseFencingTestCase(unittest.TestCase):
    def setUp(self):
        # Eigener Streamer je Testmethode (Test-DB wird pro Prozess geteilt).
        username = f"lease_fence_{self._testMethodName}"[:64]
        self.username = username
        self.streamer = upsert_streamer(username, display_name="Lease Fence Test")
        self.streamer_id = int(self.streamer["id"])
        with get_db() as conn:
            conn.execute(
                "UPDATE streamers SET lease_owner = NULL WHERE id = ?",
                (self.streamer_id,),
            )

    # --- Helfer --------------------------------------------------------------

    def _lease_owner(self) -> Optional[str]:
        with get_db() as conn:
            row = conn.execute(
                "SELECT lease_owner FROM streamers WHERE id = ?", (self.streamer_id,)
            ).fetchone()
            return row["lease_owner"] if row else None

    def _count(self, sql: str, params: tuple) -> int:
        with get_db() as conn:
            row = conn.execute(sql, params).fetchone()
            return int(row[0]) if row else 0

    def _gift_count(self) -> int:
        return self._count(
            "SELECT COUNT(*) FROM gift_events WHERE streamer_id = ?", (self.streamer_id,)
        )

    def _chat_count(self) -> int:
        return self._count(
            "SELECT COUNT(*) FROM chat_messages WHERE streamer_id = ?", (self.streamer_id,)
        )

    def _record_gift(self, owner: Optional[str], event_uid: str):
        return record_gift_event(
            streamer_id=self.streamer_id,
            sender_username="fence_sender",
            gift_name="Rose",
            diamond_count=1,
            repeat_count=1,
            event_uid=event_uid,
            lease_owner=owner,
        )


class TestSchemaAndClaimAssert(LeaseFencingTestCase):
    def test_lease_owner_spalte_existiert(self):
        with get_db() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'streamers' AND COLUMN_NAME = 'lease_owner'
                """,
                (config.mysql_database,),
            ).fetchone()
            self.assertEqual(int(row[0]), 1, "streamers.lease_owner fehlt (Migration nicht gelaufen?)")

    def test_claim_überschreibt_und_assert_prueft_owner(self):
        # Ohne Claim: kein Owner.
        self.assertIsNone(self._lease_owner())

        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_A))
        self.assertEqual(self._lease_owner(), OWNER_A)

        # Assert mit passendem Owner: ok (Row-Lock in derselben Transaktion).
        with get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, OWNER_A)
        # Assert ohne Owner: No-op (Monolith/Bestand).
        with get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, None)
        # Assert mit fremdem Owner: LeaseMismatchError.
        with self.assertRaises(LeaseMismatchError), get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, OWNER_B)
        # Assert auf nicht existierenden Streamer: ebenfalls LeaseMismatchError.
        with self.assertRaises(LeaseMismatchError), get_db() as conn:
            assert_streamer_lease(conn, 99999999, OWNER_A)

        # Neuer Owner B darf die (verwaiste) ID von A überschreiben.
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_B))
        self.assertEqual(self._lease_owner(), OWNER_B)
        with self.assertRaises(LeaseMismatchError), get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, OWNER_A)
        with get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, OWNER_B)

        # Claim auf nicht existierenden Streamer: False.
        self.assertFalse(claim_streamer_lease(99999999, OWNER_A))

    def test_release_ist_conditional(self):
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_A))
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_B))

        # Alter Owner A darf den Eintrag von B NICHT löschen.
        self.assertFalse(release_streamer_lease(self.streamer_id, OWNER_A))
        self.assertEqual(self._lease_owner(), OWNER_B)

        # Owner B räumt auf; danach ist der Eintrag NULL.
        self.assertTrue(release_streamer_lease(self.streamer_id, OWNER_B))
        self.assertIsNone(self._lease_owner())
        # Zweimaliges Release ist ein No-op.
        self.assertFalse(release_streamer_lease(self.streamer_id, OWNER_B))
        # Release ohne Owner: No-op.
        self.assertFalse(release_streamer_lease(self.streamer_id, None))


class TestGiftFencing(LeaseFencingTestCase):
    def test_alter_owner_wird_abgelehnt_und_schreibt_nichts(self):
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_A))

        # Owner A darf zunächst schreiben.
        _record, created = self._record_gift(OWNER_A, "fence-gift-1")
        self.assertTrue(created)
        self.assertEqual(self._gift_count(), 1)

        # Failover: B claimt (überschreibt A).
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_B))

        # Alter Owner A wird abgelehnt – und es wird KEINE Row geschrieben.
        with self.assertRaises(LeaseMismatchError):
            self._record_gift(OWNER_A, "fence-gift-2")
        self.assertEqual(self._gift_count(), 1, "Gefenceter Owner hat trotzdem geschrieben!")

        # Neuer Owner B darf schreiben.
        _record, created = self._record_gift(OWNER_B, "fence-gift-3")
        self.assertTrue(created)
        self.assertEqual(self._gift_count(), 2)

        # Aufrufe ohne Owner bleiben unguarded (Bestand/Manuell).
        _record, created = self._record_gift(None, "fence-gift-4")
        self.assertTrue(created)
        self.assertEqual(self._gift_count(), 3)

    def test_release_danach_ist_eigener_owner_ungueltig(self):
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_A))
        self.assertTrue(release_streamer_lease(self.streamer_id, OWNER_A))
        # Nach dem Release ist lease_owner NULL -> auch der bisherige Owner
        # darf nicht mehr committen (Fencing greift sofort).
        with self.assertRaises(LeaseMismatchError):
            self._record_gift(OWNER_A, "fence-gift-after-release")
        self.assertEqual(self._gift_count(), 0)


class TestRowLockSerialization(LeaseFencingTestCase):
    def test_laufender_alter_commit_wird_vor_claim_serialisiert(self):
        """Zwei Verbindungen/Threads: A-Commit hält den Row-Lock, B-Claim blockiert.

        Beweiskette:
        1. Die Transaktion von Owner A hält durch den Guard (SELECT ... FOR
           UPDATE) den Row-Lock auf der Streamers-Zeile.
        2. Der Claim von Owner B kann währenddessen NICHT abschließen
           (claim_done erst nach der Freigabe des alten Commits).
        3. Nach dem Commit von A läuft der Claim durch; danach ist A
           ungültig (LeaseMismatchError) und B darf schreiben.
        """
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_A))

        lock_held = threading.Event()
        allow_commit = threading.Event()
        a_committed = threading.Event()
        errors: List[BaseException] = []
        timestamps: Dict[str, float] = {}

        def old_owner_transaction() -> None:
            """Laufender Commit des alten Owners: Guard hält den Row-Lock."""
            try:
                with get_db() as conn:
                    assert_streamer_lease(conn, self.streamer_id, OWNER_A)
                    lock_held.set()
                    if not allow_commit.wait(timeout=20):
                        raise RuntimeError("Test-Timeout: Commit-Freigabe fehlt")
                    conn.execute(
                        "UPDATE streamers SET last_seen_at = ? WHERE id = ?",
                        ("2000-01-01T00:00:00", self.streamer_id),
                    )
                a_committed.set()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                lock_held.set()

        t_old = threading.Thread(target=old_owner_transaction, daemon=True)
        t_old.start()
        self.assertTrue(
            lock_held.wait(timeout=10), "Old-Owner-Transaktion hat den Row-Lock nicht gehalten"
        )

        claim_done = threading.Event()
        claim_started = threading.Event()
        claim_result: List[bool] = []

        def new_owner_claim() -> None:
            claim_started.set()
            claim_result.append(claim_streamer_lease(self.streamer_id, OWNER_B))
            timestamps["claim_done"] = time.monotonic()
            claim_done.set()

        t_claim = threading.Thread(target=new_owner_claim, daemon=True)
        t_claim.start()
        self.assertTrue(claim_started.wait(timeout=10))

        # Während die alte Transaktion offen ist, darf der Claim nicht
        # abschließen (der Row-Lock serialisiert).
        time.sleep(1.5)
        self.assertFalse(
            claim_done.is_set(),
            "Claim von B wurde nicht durch den Row-Lock des laufenden A-Commits blockiert",
        )

        # Alten Commit freigeben -> Claim muss jetzt durchlaufen.
        timestamps["allow_commit"] = time.monotonic()
        allow_commit.set()
        self.assertTrue(a_committed.wait(timeout=10), "Alter Commit wurde nicht abgeschlossen")
        self.assertTrue(claim_done.wait(timeout=10), "Claim von B wurde nach dem Commit nicht ausgeführt")
        t_old.join(timeout=10)
        t_claim.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(claim_result, [True])
        # Beweis der Blockade: Der Claim endete erst NACH der Commit-Freigabe.
        self.assertGreaterEqual(timestamps["claim_done"], timestamps["allow_commit"])

        # Der alte Commit wurde VOR dem Owner-Wechsel fertig geschrieben.
        with get_db() as conn:
            row = conn.execute(
                "SELECT last_seen_at, lease_owner FROM streamers WHERE id = ?",
                (self.streamer_id,),
            ).fetchone()
        self.assertEqual(str(row["last_seen_at"]), "2000-01-01T00:00:00")
        self.assertEqual(row["lease_owner"], OWNER_B)

        # Danach ist Owner A ungültig, Owner B darf schreiben.
        with self.assertRaises(LeaseMismatchError), get_db() as conn:
            assert_streamer_lease(conn, self.streamer_id, OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            self._record_gift(OWNER_A, "fence-gift-stale-after-claim")
        self.assertEqual(self._gift_count(), 0)
        _record, created = self._record_gift(OWNER_B, "fence-gift-new-owner")
        self.assertTrue(created)
        self.assertEqual(self._gift_count(), 1)


class TestGuardedWritePaths(LeaseFencingTestCase):
    """Alle guarded Commit-Pfade: stale Owner wird VOR dem Schreiben abgelehnt."""

    def _chat_batch(self) -> List[Dict[str, Any]]:
        return [
            {
                "streamer_id": self.streamer_id,
                "session_id": None,
                "user_id": "u1",
                "username": "viewer1",
                "nickname": "Viewer 1",
                "comment": "hallo welt",
                "created_at": "2026-01-01 12:00:00",
            }
        ]

    def test_stale_owner_wird_auf_allen_pfaden_abgelehnt(self):
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_B))
        # Referenzdaten als aktueller Owner B anlegen.
        session_id = start_stream_session(self.streamer_id, room_id="room-1", lease_owner=OWNER_B)
        battle_db_id = record_battle_start(
            self.streamer_id, battle_id="fence-battle-1", lease_owner=OWNER_B
        )

        with self.assertRaises(LeaseMismatchError):
            batch_record_chat_messages(self._chat_batch(), lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            update_streamer_runtime_state(self.username, current_viewers=42, lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            start_stream_session(self.streamer_id, room_id="room-2", lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            update_stream_session_metrics(session_id, viewer_count=99, lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            end_stream_session(self.streamer_id, session_id, lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            record_battle_start(self.streamer_id, battle_id="fence-battle-2", lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            update_battle_scores(battle_db_id, 5, 3, lease_owner=OWNER_A)
        with self.assertRaises(LeaseMismatchError):
            record_battle_finish(battle_db_id, 5, 3, lease_owner=OWNER_A)

        # Es wurde nichts geschrieben:
        self.assertEqual(self._chat_count(), 0)
        with get_db() as conn:
            row = conn.execute(
                "SELECT current_viewers FROM streamers WHERE id = ?", (self.streamer_id,)
            ).fetchone()
            self.assertEqual(int(row["current_viewers"] or 0), 0)
            srow = conn.execute(
                "SELECT peak_viewers, status FROM stream_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            self.assertEqual(int(srow["peak_viewers"] or 0), 0)
            self.assertEqual(srow["status"], "active", "Stale Owner hat die Session beendet!")
            self.assertEqual(
                self._count(
                    "SELECT COUNT(*) FROM tiktok_battles WHERE streamer_id = ? AND battle_id = ?",
                    (self.streamer_id, "fence-battle-2"),
                ),
                0,
            )
            brow = conn.execute(
                "SELECT streamer_score, opponent_score, status FROM tiktok_battles WHERE id = ?",
                (battle_db_id,),
            ).fetchone()
            self.assertEqual(int(brow["streamer_score"] or 0), 0)
            self.assertEqual(brow["status"], "active", "Stale Owner hat das Battle beendet!")

    def test_aktueller_owner_darf_auf_allen_pfaden_schreiben(self):
        self.assertTrue(claim_streamer_lease(self.streamer_id, OWNER_B))

        n = batch_record_chat_messages(self._chat_batch(), lease_owner=OWNER_B)
        self.assertEqual(n, 1)
        self.assertEqual(self._chat_count(), 1)

        update_streamer_runtime_state(self.username, current_viewers=42, lease_owner=OWNER_B)
        with get_db() as conn:
            row = conn.execute(
                "SELECT current_viewers FROM streamers WHERE id = ?", (self.streamer_id,)
            ).fetchone()
            self.assertEqual(int(row["current_viewers"]), 42)

        session_id = start_stream_session(self.streamer_id, room_id="room-1", lease_owner=OWNER_B)
        update_stream_session_metrics(session_id, viewer_count=99, lease_owner=OWNER_B)
        with get_db() as conn:
            srow = conn.execute(
                "SELECT peak_viewers FROM stream_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            self.assertEqual(int(srow["peak_viewers"]), 99)

        battle_db_id = record_battle_start(
            self.streamer_id, battle_id="fence-battle-1", lease_owner=OWNER_B
        )
        update_battle_scores(battle_db_id, 5, 3, lease_owner=OWNER_B)
        result = record_battle_finish(battle_db_id, 5, 3, lease_owner=OWNER_B)
        self.assertTrue(result)
        with get_db() as conn:
            brow = conn.execute(
                "SELECT status, streamer_score FROM tiktok_battles WHERE id = ?", (battle_db_id,)
            ).fetchone()
            self.assertEqual(brow["status"], "finished")
            self.assertEqual(int(brow["streamer_score"]), 5)

        end_stream_session(self.streamer_id, session_id, lease_owner=OWNER_B)
        with get_db() as conn:
            srow = conn.execute(
                "SELECT status FROM stream_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            self.assertEqual(srow["status"], "ended")

    def test_aufrufe_ohne_owner_bleiben_unguarded(self):
        """Bestand/Monolith: ohne lease_owner unverändert grün (kein Claim nötig)."""
        _record, created = self._record_gift(None, "fence-unguarded-1")
        self.assertTrue(created)

        n = batch_record_chat_messages(self._chat_batch())
        self.assertEqual(n, 1)

        update_streamer_runtime_state(self.username, current_viewers=7)
        session_id = start_stream_session(self.streamer_id, room_id="room-1")
        update_stream_session_metrics(session_id, viewer_count=5)
        battle_db_id = record_battle_start(self.streamer_id, battle_id="fence-battle-unguarded")
        update_battle_scores(battle_db_id, 1, 0)
        record_battle_finish(battle_db_id, 1, 0)
        end_stream_session(self.streamer_id, session_id)

        self.assertEqual(self._gift_count(), 1)
        self.assertEqual(self._chat_count(), 1)


if __name__ == "__main__":
    unittest.main()
