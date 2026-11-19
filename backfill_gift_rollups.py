"""
Backfill der voraggregierten Gift-Tabellen aus ``gift_events``.

Vorher den Ingest pausieren, damit keine neuen Events während des Neuaufbaus
verloren gehen:

    docker compose stop ingest
    docker exec -it toktracker_app python backfill_gift_rollups.py
    docker compose start ingest

Das Skript ist idempotent (TRUNCATE + vollständiger Neuaufbau) und setzt am
Ende ``gift_rollups_ready=1``, damit Analytics die Rollups nutzt.
"""

import sys

from shared.database import rebuild_gift_rollups

if __name__ == "__main__":
    try:
        rebuild_gift_rollups()
        print("Gift-Rollups neu aufgebaut und aktiviert.")
    except Exception as exc:
        print(f"Backfill fehlgeschlagen: {exc}", file=sys.stderr)
        raise
