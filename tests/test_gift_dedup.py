"""
Regressionstests für das atomare Gift-Dedup in shared/db/gifts.py.

record_gift_event() fügt gift_events jetzt atomar per
INSERT ... ON DUPLICATE KEY UPDATE id = id ein und bricht bei
event_uid + rowcount == 0 (Duplikat) VOR den Rollup-/Streamer-Updates
mit (None, False) ab. Diese Tests laufen gegen die isolierte
MariaDB-Testdatenbank (siehe tests/_bootstrap.py) und weisen nach:

- Ein Duplikat (gleiche event_uid) erzeugt weder einen zweiten
  gift_events-Datensatz noch Rollup- oder Streamer-Updates.
- Unterschiedliche event_uids werden alle gespeichert.
- Mehrfache NULL-/leere event_uids bleiben erlaubt ( UNIQUE laesst
  mehrere NULLs zu, "" wird zu NULL normalisiert).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import threading
import unittest
from typing import Any, Dict, List, Optional

from shared.database import get_db, record_gift_event, upsert_streamer


class TestGiftDedup(unittest.TestCase):
    def setUp(self):
        # Ein eigener Streamer je Testmethode: die Test-DB wird pro pytest-
        # Prozess geteilt, deshalb duerfen sich die Tests nicht in die
        # Zaehlungen der anderen Tests hineinspielen.
        username = f"gift_dedup_{self._testMethodName}"[:64]
        self.streamer = upsert_streamer(
            username,
            display_name="Gift Dedup Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        self.streamer_id = int(self.streamer["id"])

    # --- Helfer --------------------------------------------------------------

    def _fetchone(self, sql: str, params: tuple) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def _fetchall(self, sql: str, params: tuple) -> List[Dict[str, Any]]:
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _event_count(self, event_uid: Optional[str]) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS c FROM gift_events "
            "WHERE streamer_id = ? AND event_uid <=> ?",
            (self.streamer_id, event_uid),
        )
        return int(row["c"]) if row else 0

    def _total_event_count(self) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS c FROM gift_events WHERE streamer_id = ?",
            (self.streamer_id,),
        )
        return int(row["c"]) if row else 0

    def _rollup(self, table: str, key_column: str, key_value: str) -> Optional[Dict[str, Any]]:
        assert table in (
            "gift_daily",
            "gift_daily_sender",
            "gift_daily_gift",
            "gift_hourly",
        ), table
        return self._fetchone(
            f"SELECT * FROM {table} WHERE streamer_id = ? AND {key_column} = ?",
            (self.streamer_id, key_value),
        )

    def _record(self, **kwargs) -> tuple:
        kwargs.setdefault("streamer_id", self.streamer_id)
        kwargs.setdefault("sender_username", "dedup_fan")
        kwargs.setdefault("gift_name", "Rose")
        kwargs.setdefault("diamond_count", 2)
        return record_gift_event(**kwargs)

    # --- Tests ---------------------------------------------------------------

    def test_duplicate_event_uid_creates_no_second_row(self):
        row1, created1 = self._record(
            event_uid="dedup-uid-1",
            repeat_count=5,
            created_at="2026-02-01T10:00:00",
        )
        self.assertTrue(created1)
        self.assertIsNotNone(row1)

        # Gleiches event_uid, aber andere Nutzdaten und spaeterer Zeitpunkt:
        # darf keinen zweiten Datensatz erzeugen.
        row2, created2 = self._record(
            event_uid="dedup-uid-1",
            repeat_count=99,
            gift_name="Lion",
            created_at="2026-02-01T11:00:00",
        )
        self.assertFalse(created2)
        self.assertIsNone(row2)

        self.assertEqual(self._event_count("dedup-uid-1"), 1)
        self.assertEqual(self._total_event_count(), 1)

        # Die Originaldaten des ersten Events bleiben unveraendert.
        stored = self._fetchone(
            "SELECT * FROM gift_events WHERE streamer_id = ? AND event_uid = ?",
            (self.streamer_id, "dedup-uid-1"),
        )
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(int(stored["repeat_count"]), 5)
        self.assertEqual(str(stored["gift_name"]), "Rose")
        self.assertEqual(int(stored["total_coins"]), 10)

    def test_duplicate_event_uid_skips_rollups_and_streamer_update(self):
        self._record(
            event_uid="dedup-uid-2",
            repeat_count=5,
            created_at="2026-02-01T10:00:00",
        )
        # Duplikat mit anderen Rollup-relevanten Werten und neuer Stunde.
        row2, created2 = self._record(
            event_uid="dedup-uid-2",
            repeat_count=99,
            sender_username="other_fan",
            gift_name="Lion",
            created_at="2026-02-01T11:00:00",
        )
        self.assertFalse(created2)
        self.assertIsNone(row2)

        # gift_daily: genau ein Event, nur die Coins des Original-Events.
        daily = self._rollup("gift_daily", "day", "2026-02-01")
        self.assertIsNotNone(daily)
        assert daily is not None
        self.assertEqual(int(daily["events_count"]), 1)
        self.assertEqual(int(daily["total_gifts_sent"]), 5)
        self.assertEqual(int(daily["total_coins"]), 10)

        # gift_daily_sender: nur der originale Sender, ein Event.
        senders = self._fetchall(
            "SELECT * FROM gift_daily_sender WHERE streamer_id = ? AND day = ?",
            (self.streamer_id, "2026-02-01"),
        )
        self.assertEqual(len(senders), 1)
        self.assertEqual(str(senders[0]["sender_username"]), "dedup_fan")
        self.assertEqual(int(senders[0]["events_count"]), 1)
        self.assertEqual(int(senders[0]["total_coins"]), 10)

        # gift_daily_gift: nur das originale Gift, ein Event.
        gifts = self._fetchall(
            "SELECT * FROM gift_daily_gift WHERE streamer_id = ? AND day = ?",
            (self.streamer_id, "2026-02-01"),
        )
        self.assertEqual(len(gifts), 1)
        self.assertEqual(str(gifts[0]["gift_name"]), "Rose")
        self.assertEqual(int(gifts[0]["events_count"]), 1)
        self.assertEqual(int(gifts[0]["total_coins"]), 10)

        # gift_hourly: nur die Original-Stunde existiert mit einem Event,
        # fuer die Duplikat-Stunde wurde kein Rollup geschrieben.
        hour_original = self._rollup("gift_hourly", "hour_start", "2026-02-01 10:00:00")
        self.assertIsNotNone(hour_original)
        assert hour_original is not None
        self.assertEqual(int(hour_original["events_count"]), 1)
        self.assertEqual(int(hour_original["total_coins"]), 10)
        hour_duplicate = self._rollup("gift_hourly", "hour_start", "2026-02-01 11:00:00")
        self.assertIsNone(hour_duplicate)

        # Streamer-Update (last_seen_at) wird beim Duplikat uebersprungen.
        streamer = self._fetchone(
            "SELECT last_seen_at FROM streamers WHERE id = ?", (self.streamer_id,)
        )
        self.assertIsNotNone(streamer)
        assert streamer is not None
        self.assertEqual(str(streamer["last_seen_at"]), "2026-02-01T10:00:00")

    def test_distinct_event_uids_are_all_recorded(self):
        for idx, uid in enumerate(("uid-a", "uid-b", "uid-c")):
            row, created = self._record(
                event_uid=uid,
                repeat_count=idx + 1,
                created_at=f"2026-02-02T10:0{idx}:00",
            )
            self.assertTrue(created, uid)
            self.assertIsNotNone(row, uid)

        self.assertEqual(self._total_event_count(), 3)
        for uid in ("uid-a", "uid-b", "uid-c"):
            self.assertEqual(self._event_count(uid), 1)

        daily = self._rollup("gift_daily", "day", "2026-02-02")
        self.assertIsNotNone(daily)
        assert daily is not None
        self.assertEqual(int(daily["events_count"]), 3)
        # 2*(1+2+3) Coins ueber die drei Events.
        self.assertEqual(int(daily["total_coins"]), 12)

    def test_multiple_null_and_empty_event_uids_are_allowed(self):
        # NULL-UIDs: UNIQUE erlaubt mehrere NULLs in MariaDB.
        for idx in range(3):
            row, created = self._record(
                event_uid=None,
                repeat_count=1,
                created_at=f"2026-02-03T10:0{idx}:00",
            )
            self.assertTrue(created, f"NULL-Uid #{idx}")
            self.assertIsNotNone(row, f"NULL-Uid #{idx}")

        # Leerstring wird zu NULL normalisiert (event_uid or None) und darf
        # ebenfalls mehrfach vorkommen.
        for idx in range(2):
            row, created = self._record(
                event_uid="",
                repeat_count=1,
                created_at=f"2026-02-03T11:0{idx}:00",
            )
            self.assertTrue(created, f"Leer-Uid #{idx}")
            self.assertIsNotNone(row, f"Leer-Uid #{idx}")

        self.assertEqual(self._total_event_count(), 5)
        self.assertEqual(self._event_count(None), 5)

        daily = self._rollup("gift_daily", "day", "2026-02-03")
        self.assertIsNotNone(daily)
        assert daily is not None
        self.assertEqual(int(daily["events_count"]), 5)
        self.assertEqual(int(daily["total_coins"]), 10)

    def test_duplicate_after_null_uid_still_deduplicates(self):
        # Erst NULL (immer erlaubt), danach zweimal dieselbe UID:
        # nur das erste UID-Event zaehlt.
        self._record(event_uid=None, created_at="2026-02-04T10:00:00")
        _, created1 = self._record(
            event_uid="uid-x", repeat_count=3, created_at="2026-02-04T10:01:00"
        )
        self.assertTrue(created1)
        row2, created2 = self._record(
            event_uid="uid-x", repeat_count=3, created_at="2026-02-04T10:02:00"
        )
        self.assertFalse(created2)
        self.assertIsNone(row2)

        self.assertEqual(self._total_event_count(), 2)
        daily = self._rollup("gift_daily", "day", "2026-02-04")
        self.assertIsNotNone(daily)
        assert daily is not None
        self.assertEqual(int(daily["events_count"]), 2)
        self.assertEqual(int(daily["total_coins"]), 2 * 1 + 2 * 3)

    def test_concurrent_same_event_uid_is_atomic(self):
        """Parallele Insert-Versuche mit gleicher event_uid:

        Genau ein Aufruf darf das Event anlegen (created=True), alle anderen
        muessen (None, False) bekommen - ohne Exception und ohne doppelte
        Rollups. Das alte Vorgehen (SELECT ... dann INSERT) hatte hier ein
        Race-Fenster: Zwei Worker konnten beide den SELECT passiert lassen,
        worauf der zweite INSERT mit Duplicate-Entry (1062) scheiterte und das
        Gift verloren ging.
        """
        workers = 8
        barrier = threading.Barrier(workers)
        results: List[Any] = []
        errors: List[Exception] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=30)
                result = record_gift_event(
                    streamer_id=self.streamer_id,
                    sender_username="dedup_fan",
                    gift_name="Rose",
                    diamond_count=2,
                    repeat_count=5,
                    event_uid="concurrent-uid-1",
                    created_at="2026-02-05T10:00:00",
                )
                with lock:
                    results.append(result)
            except Exception as exc:  # noqa: BLE001 - wird unten assertet
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        self.assertEqual(errors, [], f"Unerwartete Exceptions: {errors!r}")
        self.assertEqual(len(results), workers)

        created = [r for r in results if r[1] is True]
        duplicates = [r for r in results if r[1] is False]
        self.assertEqual(len(created), 1, f"Results: {results!r}")
        self.assertEqual(len(duplicates), workers - 1, f"Results: {results!r}")
        self.assertIsNotNone(created[0][0])
        for row, _ in duplicates:
            self.assertIsNone(row)

        # Genau ein Datensatz und genau ein Rollup-Eintrag.
        self.assertEqual(self._event_count("concurrent-uid-1"), 1)
        self.assertEqual(self._total_event_count(), 1)
        daily = self._rollup("gift_daily", "day", "2026-02-05")
        self.assertIsNotNone(daily)
        assert daily is not None
        self.assertEqual(int(daily["events_count"]), 1)
        self.assertEqual(int(daily["total_coins"]), 10)


if __name__ == "__main__":
    unittest.main()
