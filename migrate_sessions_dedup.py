#!/usr/bin/env python3
"""
Migration: Mehrfach aktive Stream-Sessions bereinigen (F-10).

Hintergrund:
    Vor dem Unique-Index `uq_stream_sessions_active` auf der generierten
    Spalte `active_streamer_id` konnte `start_stream_session` bei parallelen
    Workern mehrere Sessions mit status='active' für denselben Streamer
    anlegen. Das verfälscht Session-Statistiken und die Gift-Zuordnung.

    Diese Migration löscht nichts und reaktiviert nichts destruktiv ohne
    Dry-Run: Standardmäßig wird nur der Bestand gemeldet.

Bereinigungs-Strategie (pro Streamer mit mehreren aktiven Sessions):
    - Behalten wird die neueste aktive Session (MAX(id)).
    - Alle älteren aktiven Sessions werden auf status='ended' gesetzt;
      ended_at wird auf den Startzeitpunkt der behaltenen Session gesetzt
      (die ältere Session endete faktisch, als die neue begann).
    - Es werden keine Zeilen gelöscht.

Nutzung:
    python migrate_sessions_dedup.py            # Dry-Run (zeigt den Plan)
    python migrate_sessions_dedup.py --apply    # Bereinigung ausführen

Sicherheit:
    - VOR --apply ein Backup erstellen, z.B.:
      mysqldump -h <host> -u <user> -p <datenbank> stream_sessions > backup_stream_sessions.sql
    - Die Bereinigung läuft in einer Transaktion; danach wird der
      Unique-Index ensure'd (idempotent).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List

from shared.database import get_db, init_db
from shared.db.schema import _ensure_index


def _find_multi_active(conn) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT streamer_id, COUNT(*) AS cnt
        FROM stream_sessions
        WHERE status = 'active'
        GROUP BY streamer_id
        HAVING COUNT(*) > 1
        ORDER BY streamer_id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _build_plan(conn, group: Dict[str, Any]) -> Dict[str, Any]:
    rows = conn.execute(
        """
        SELECT id, started_at FROM stream_sessions
        WHERE streamer_id = ? AND status = 'active'
        ORDER BY id ASC
        """,
        (int(group["streamer_id"]),),
    ).fetchall()
    rows = [dict(r) for r in rows]
    keep = rows[-1]  # neueste aktive Session bleibt aktiv
    end_ids = [int(r["id"]) for r in rows[:-1]]
    return {
        "streamer_id": int(group["streamer_id"]),
        "keep_id": int(keep["id"]),
        "keep_started_at": str(keep["started_at"]),
        "end_ids": end_ids,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Mehrfach aktive Sessions bereinigen (F-10)")
    parser.add_argument("--apply", action="store_true", help="Bereinigung ausführen (Default: Dry-Run)")
    args = parser.parse_args()

    init_db()

    print("SICHERHEIT: Vor '--apply' ein Backup der Tabelle erstellen, z.B.:")
    print("  mysqldump -h <host> -u <user> -p <datenbank> stream_sessions > backup_stream_sessions.sql")

    with get_db() as conn:
        groups = _find_multi_active(conn)
        if not groups:
            print("Keine Streamer mit mehreren aktiven Sessions gefunden – nichts zu tun.")
        else:
            print(f"Streamer mit Mehrfach-aktiven Sessions: {len(groups)}")
            plans = [_build_plan(conn, g) for g in groups]
            for plan in plans:
                print(
                    f"streamer_id={plan['streamer_id']}: behalte aktive Session "
                    f"id={plan['keep_id']} (started_at={plan['keep_started_at']}), "
                    f"beende {plan['end_ids']}"
                )

            if not args.apply:
                print("\nDry-Run – nichts geschrieben. Mit '--apply' ausführen.")
                return 0

            # Bereinigung in EINER Transaktion; es wird nichts gelöscht.
            for plan in plans:
                if plan["end_ids"]:
                    placeholders = ",".join("?" for _ in plan["end_ids"])
                    conn.execute(
                        f"""
                        UPDATE stream_sessions
                        SET status = 'ended', ended_at = COALESCE(ended_at, ?)
                        WHERE id IN ({placeholders}) AND status = 'active'
                        """,
                        (plan["keep_started_at"], *plan["end_ids"]),
                    )
                print(f"angewendet: streamer_id={plan['streamer_id']} (keep id={plan['keep_id']})")

    if args.apply and groups:
        with get_db() as conn:
            remaining = _find_multi_active(conn)
            if remaining:
                print(f"FEHLER: {len(remaining)} Streamer haben weiterhin mehrere aktive Sessions.")
                return 1
            _ensure_index(
                conn,
                "stream_sessions",
                "uq_stream_sessions_active",
                "active_streamer_id",
                unique=True,
            )
        print("Bereinigung abgeschlossen, Unique-Index uq_stream_sessions_active ensured.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
