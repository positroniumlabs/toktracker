#!/usr/bin/env python3
"""
Migration: Bestandsduplikate in `tiktok_battles` bereinigen (F-04/D-12).

Hintergrund:
    Vor dem Unique-Key `uq_battles_streamer_battle (streamer_id, battle_id)`
    konnten parallele Schreibzugriffe doppelte Zeilen für dasselbe Battle
    erzeugen. Diese Duplikate verfälschen SUMmen, Win/Loss-Statistiken und
    Winrates. Die Bereinigung löscht NIEMALS still im Produktivbetrieb:
    dieses Skript ist reproduzierbar, ist standardmäßig ein Dry-Run und
    protokolliert jede Entscheidung.

Dedup-Strategie (pro Gruppe gleicher (streamer_id, battle_id), battle_id != NULL/''):
    - Kanonische Zeile: die mit der kleinsten id (MIN(id)) – sie bleibt erhalten.
    - Text-Metadaten (Gegnernamen, Avatare, Modi): leere Felder der kanonischen
      Zeile werden aus den Duplikaten befüllt (reihenfolge: aufsteigende id);
      vorhandene Werte bleiben erhalten.
    - Numerische Felder (Scores, coins_earned, Dauer, Rank) und Geldbeträge:
      MAX über die Gruppe – die Duplikate beschreiben dasselbe Battle, eine
      SUMME würde doppelt zählen.
    - status/result: 'finished' hat Vorrang vor 'active'; das Result stammt
      aus der jüngsten beendeten Zeile; ended_at = MAX(ended_at).
    - Alle übrigen Duplikat-Zeilen werden nach dem Merge gelöscht.
    Zeilen mit NULL/leerer battle_id werden NICHT als Duplikate behandelt
    (sie sind nicht eindeutig einem Battle zuordenbar).

Nutzung:
    python migrate_battles_dedup.py            # Dry-Run (zeigt den Plan)
    python migrate_battles_dedup.py --apply    # Bereinigung ausführen

Sicherheit:
    - VOR --apply ein Backup erstellen, z.B.:
      mysqldump -h <host> -u <user> -p <datenbank> tiktok_battles > backup_tiktok_battles.sql
    - Die Bereinigung läuft in einer Transaktion; schlägt sie fehl, wird
      vollständig zurückgerollt.
    - Danach wird der Unique-Index ensure'd (idempotent).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List

from shared.database import get_db, init_db
from shared.db.schema import _ensure_index

# Textfelder: leere Werte der kanonischen Zeile werden aus Duplikaten befüllt.
TEXT_META_FIELDS = (
    "opponent_user_id",
    "opponent_username",
    "opponent_display_name",
    "opponent_avatar_url",
    "teammate_user_id",
    "teammate_username",
    "teammate_display_name",
    "teammate_avatar_url",
    "opponent2_user_id",
    "opponent2_username",
    "opponent2_display_name",
    "opponent2_avatar_url",
    "opponent3_user_id",
    "opponent3_username",
    "opponent3_display_name",
    "opponent3_avatar_url",
    "streamer_mvp_name",
    "streamer_mvp_avatar",
    "opponent_mvp_name",
    "opponent_mvp_avatar",
)

# Numerische Felder und Geldbeträge: MAX statt SUMME (keine Doppelzählung).
NUMERIC_MAX_FIELDS = (
    "streamer_score",
    "opponent_score",
    "teammate_score",
    "opponent2_score",
    "opponent3_score",
    "streamer_mvp_score",
    "opponent_mvp_score",
    "coins_earned",
    "duration_seconds",
    "streamer_rank",
    "usd_net",
    "eur_net",
    "usd_gross",
    "eur_gross",
)


def _find_duplicate_groups(conn) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT streamer_id, battle_id, COUNT(*) AS cnt, MIN(id) AS keep_id
        FROM tiktok_battles
        WHERE battle_id IS NOT NULL AND battle_id <> ''
        GROUP BY streamer_id, battle_id
        HAVING COUNT(*) > 1
        ORDER BY streamer_id, battle_id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _build_merge_plan(conn, group: Dict[str, Any]) -> Dict[str, Any]:
    """Erstellt den Merge-Plan für eine Duplikatgruppe (nur lesend)."""
    rows = conn.execute(
        """
        SELECT * FROM tiktok_battles
        WHERE streamer_id = ? AND battle_id = ?
        ORDER BY id ASC
        """,
        (int(group["streamer_id"]), str(group["battle_id"])),
    ).fetchall()
    rows = [dict(r) for r in rows]
    canonical = rows[0]
    duplicates = rows[1:]

    merged: Dict[str, Any] = {}
    # Text-Metadaten: erste nicht-leere Belegung gewinnt (kanonische Zeile zuerst).
    for field in TEXT_META_FIELDS:
        value = canonical.get(field)
        if value is None or str(value) == "":
            for dup in duplicates:
                cand = dup.get(field)
                if cand is not None and str(cand) != "":
                    value = cand
                    break
        if (canonical.get(field) or "") != (value or ""):
            merged[field] = value
    # Numerik/Geld: MAX über alle Zeilen der Gruppe.
    for field in NUMERIC_MAX_FIELDS:
        values = [dup.get(field) for dup in rows if dup.get(field) is not None]
        if not values:
            continue
        best = max(float(v) for v in values)
        current = canonical.get(field)
        if current is None or float(current) != best:
            merged[field] = best
    # battle_mode: spezifischeren Modus bevorzugen ('1v1' ist der Default).
    modes = [str(r.get("battle_mode") or "1v1") for r in rows]
    best_mode = next((m for m in modes if m != "1v1"), modes[0])
    if str(canonical.get("battle_mode") or "1v1") != best_mode:
        merged["battle_mode"] = best_mode
    # Status/Result: finished hat Vorrang; Result der jüngsten finished-Zeile.
    finished_rows = [r for r in rows if str(r.get("status") or "") == "finished"]
    if finished_rows and str(canonical.get("status") or "") != "finished":
        merged["status"] = "finished"
    if finished_rows:
        latest_finished = finished_rows[-1]
        result = str(latest_finished.get("result") or "")
        if result and result != "ONGOING" and str(canonical.get("result") or "") != result:
            merged["result"] = result
        ended_values = [r.get("ended_at") for r in rows if r.get("ended_at")]
        if ended_values:
            max_ended = max(str(v) for v in ended_values)
            if str(canonical.get("ended_at") or "") != max_ended:
                merged["ended_at"] = max_ended

    return {
        "streamer_id": int(group["streamer_id"]),
        "battle_id": str(group["battle_id"]),
        "keep_id": int(canonical["id"]),
        "duplicate_ids": [int(r["id"]) for r in duplicates],
        "merged": merged,
    }


def _print_plan(plans: List[Dict[str, Any]]) -> None:
    for plan in plans:
        print(
            f"Gruppe streamer_id={plan['streamer_id']} battle_id={plan['battle_id']!r}: "
            f"behalte id={plan['keep_id']}, entferne {plan['duplicate_ids']}"
        )
        for field, value in sorted(plan["merged"].items()):
            print(f"    merge {field} -> {value!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Battle-Duplikate bereinigen (F-04)")
    parser.add_argument("--apply", action="store_true", help="Bereinigung ausführen (Default: Dry-Run)")
    args = parser.parse_args()

    init_db()

    print("SICHERHEIT: Vor '--apply' ein Backup der Tabelle erstellen, z.B.:")
    print("  mysqldump -h <host> -u <user> -p <datenbank> tiktok_battles > backup_tiktok_battles.sql")

    with get_db() as conn:
        groups = _find_duplicate_groups(conn)
        if not groups:
            print("Keine Duplikate in tiktok_battles gefunden – nichts zu tun.")
        else:
            print(f"Duplikatgruppen gefunden: {len(groups)}")
            plans = [_build_merge_plan(conn, g) for g in groups]
            _print_plan(plans)

            if not args.apply:
                print("\nDry-Run – nichts geschrieben. Mit '--apply' ausführen.")
                return 0

            # Bereinigung in EINER Transaktion (get_db committed erst am Ende).
            for plan in plans:
                merged = plan["merged"]
                if merged:
                    set_sql = ", ".join(f"`{field}` = ?" for field in sorted(merged))
                    conn.execute(
                        f"UPDATE tiktok_battles SET {set_sql} WHERE id = ?",
                        tuple(merged[f] for f in sorted(merged)) + (plan["keep_id"],),
                    )
                for dup_id in plan["duplicate_ids"]:
                    conn.execute("DELETE FROM tiktok_battles WHERE id = ?", (dup_id,))
                print(
                    f"angewendet: streamer_id={plan['streamer_id']} "
                    f"battle_id={plan['battle_id']!r} (keep id={plan['keep_id']})"
                )

    if args.apply and groups:
        # Nach dem Commit verifizieren und den Unique-Index sicherstellen.
        with get_db() as conn:
            remaining = _find_duplicate_groups(conn)
            if remaining:
                print(f"FEHLER: {len(remaining)} Duplikatgruppen verbleiben nach der Bereinigung.")
                return 1
            _ensure_index(
                conn,
                "tiktok_battles",
                "uq_battles_streamer_battle",
                "streamer_id, battle_id",
                unique=True,
            )
        print("Bereinigung abgeschlossen, Unique-Index uq_battles_streamer_battle ensured.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
