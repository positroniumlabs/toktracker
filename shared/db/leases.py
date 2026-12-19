"""
TokTracker - F-10 Fencing-Token (Owner-ID) für den Multi-Ingest-Betrieb.

Die Redis-Lease allein ist kein atomares Fencing: Ein Worker, dessen Lease
abgelaufen ist, kann trotzdem noch in der DB committen, während eine andere
Instanz denselben Stream bereits übernommen hat. Der zentrale Mechanismus ist
deshalb die Spalte `streamers.lease_owner` zusammen mit einem Row-Lock:

- Jeder guarded Schreibpfad ruft VOR dem ersten Schreibzugriff
  `assert_streamer_lease(conn, streamer_id, owner_id)` in DERSELBEN
  get_db()-Transaktion auf. Das `SELECT ... FOR UPDATE` auf der Streamers-Zeile
  hält den InnoDB-Row-Lock bis zum Commit/Rollback dieser Transaktion.
- `claim_streamer_lease` setzt die Owner-ID ebenfalls unter `SELECT ... FOR
  UPDATE`. Dadurch serialisiert der Row-Lock Owner-Wechsel und Commits:
  * Ein laufender Commit des ALTEN Owners hält den Lock bereits -> der Claim
    wartet, bis dieser Commit fertig ist (alter Commit wird vor dem
    Owner-Wechsel fertig).
  * Ist der Claim erst committed, scheitert jede weitere Prüfung des alten
    Owners an der Owner-ID (LeaseMismatchError) -> sein Commit wird vor dem
    ersten Schreiben zurückgerollt.
- `release_streamer_lease` löscht NUR conditional (`WHERE lease_owner = ?`),
  damit ein alter Owner niemals den Claim eines neuen Owners überschreibt.

Wichtig: Das ist bewusst KEIN Redis-GET vor dem Commit (nicht atomar), sondern
der Row-Lock auf derselben Zeile, die die Owner-ID trägt. Aufrufe ohne
`owner_id` (App/Monolith/Bestandstests/manuelle API-Schreibzugriffe) bleiben
unguarded und verhalten sich exakt wie bisher.
"""

from __future__ import annotations

from typing import Any, Optional

from shared.db._base import get_db
from shared.db.errors import LeaseMismatchError


def assert_streamer_lease(conn: Any, streamer_id: int, owner_id: Optional[str]) -> None:
    """Prüft den Lease-Owner in der laufenden Transaktion (F-10 Fencing-Guard).

    - Ohne `owner_id`: No-op (Monolith/Bestand/manuelle API-Schreibzugriffe).
    - Mit `owner_id`: `SELECT lease_owner ... FOR UPDATE` auf der Streamers-
      Zeile. Der Row-Lock wird bis zum Commit/Rollback DERSELBEN Transaktion
      gehalten und serialisiert so gegen parallele Claims anderer Owner.
      Bei fehlender Zeile oder abweichender Owner-ID wird LeaseMismatchError
      geworfen -> get_db() rollt zurück, es wird nichts geschrieben.

    `conn` MUSS die Verbindung der umgebenden Schreibtransaktion sein (nicht
    eine eigene), damit Prüfung und Schreibcommit atomar sind.
    """
    if not owner_id:
        return
    row = conn.execute(
        "SELECT lease_owner FROM streamers WHERE id = ? FOR UPDATE",
        (int(streamer_id),),
    ).fetchone()
    current = row["lease_owner"] if row else None
    if current != owner_id:
        raise LeaseMismatchError(
            f"Fencing: Owner {owner_id!r} besitzt die Lease für streamer_id="
            f"{int(streamer_id)} nicht (DB-Owner: {current!r}). Commit verworfen."
        )


def claim_streamer_lease(streamer_id: int, owner_id: str) -> bool:
    """Setzt die Owner-ID nach erfolgreichem Redis-Acquire (F-10).

    Läuft in einer eigenen kurzen Transaktion: `SELECT ... FOR UPDATE`
    serialisiert gegen laufende Commits des alten Owners (deren Guards denselben
    Row-Lock halten) - ein alter Commit wird vor dem Owner-Wechsel fertig, nach
    dem Claim scheitert der alte Owner an der Prüfung. Eine verwaiste/veraltete
    Owner-ID wird überschrieben; die gegenseitige Ausschließung stellt die
    Redis-Lease (nur ein Acquire zur Zeit), der Row-Lock macht den Wechsel
    atomar. Rückgabe False, wenn der Streamer nicht existiert.
    """
    if not owner_id:
        raise ValueError("claim_streamer_lease benötigt eine owner_id.")
    with get_db() as conn:
        row = conn.execute(
            "SELECT lease_owner FROM streamers WHERE id = ? FOR UPDATE",
            (int(streamer_id),),
        ).fetchone()
        if not row:
            return False
        conn.execute(
            "UPDATE streamers SET lease_owner = ? WHERE id = ?",
            (str(owner_id), int(streamer_id)),
        )
        return True


def release_streamer_lease(streamer_id: int, owner_id: Optional[str]) -> bool:
    """Löst die DB-Owner-ID NUR conditional auf (F-10).

    `WHERE lease_owner = owner_id` stellt sicher, dass ein alter Owner niemals
    den Claim eines neuen Owners löscht (z.B. beim späten Cleanup nach einem
    Failover). Rückgabe True, wenn die eigene Owner-ID tatsächlich entfernt
    wurde. Ohne `owner_id` ist die Funktion ein No-op (False).
    """
    if not owner_id:
        return False
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE streamers SET lease_owner = NULL WHERE id = ? AND lease_owner = ?",
            (int(streamer_id), str(owner_id)),
        )
        return int(cur.rowcount or 0) > 0
