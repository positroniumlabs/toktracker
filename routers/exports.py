"""
CSV-Exporte für Geschenke und Battles.

Aus ``app.py`` ausgelagert. Die Endpunkt-Pfade und Berechtigungen bleiben
unverändert; die DB-Abfragen laufen weiterhin über ``asyncio.to_thread``.
"""

import asyncio
import csv
import io
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from shared.api_deps import require_permission
from shared.csv_sanitize import csv_safe
from shared.database import get_db, get_group_streamer_ids, init_db
from shared.permissions import PERM_EXPORT_DOWNLOAD

router = APIRouter()


def _export_scope_clause(
    column: str, streamer_id: Optional[int], group_id: Optional[int]
) -> Tuple[str, Tuple[Any, ...]]:
    """Baut die optionale Scope-Bedingung für CSV-Exporte (Streamer oder Gruppe)."""
    if streamer_id:
        return f" WHERE {column} = ?", (int(streamer_id),)
    if group_id:
        ids = get_group_streamer_ids(int(group_id))
        if not ids:
            return " WHERE 1 = 0", ()
        placeholders = ",".join("?" for _ in ids)
        return f" WHERE {column} IN ({placeholders})", tuple(ids)
    return "", ()


def _fetch_gift_export_rows(
    streamer_id: Optional[int],
    group_id: Optional[int] = None,
    days: int = 0,
    limit: int = 100_000,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Synchroner DB-Zugriff für den CSV-Export (läuft via to_thread).

    Rückgabe: (Zeilen, truncated). Der Limit-Cap schützt RAM und Laufzeit
    (früher: ungebundenes fetchall über die komplette gift_events-Tabelle,
    zusätzlich gespiegelt in einen StringIO).
    """
    scope_sql, scope_params = _export_scope_clause("g.streamer_id", streamer_id, group_id)
    where_clauses = [clause for clause in scope_sql.replace("WHERE", "").strip().split(" AND ") if clause]
    params: List[Any] = list(scope_params)
    if days and days > 0:
        # gift_events.created_at ist ISO-T-Format; der Cutoff muss matchen.
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
        where_clauses.append("g.created_at >= ?")
        params.append(cutoff)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT g.*, s.username AS streamer_username
            FROM gift_events g
            JOIN streamers s ON s.id = g.streamer_id
            {where_sql}
            ORDER BY g.created_at DESC
            LIMIT ?
            """,
            tuple(params) + (max(1, int(limit)),),
        ).fetchall()
    result = [dict(r) for r in rows]
    return result, len(result) >= int(limit)


def _fetch_battle_export_rows(
    streamer_id: Optional[int],
    group_id: Optional[int] = None,
    days: int = 0,
    limit: int = 100_000,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Synchroner DB-Zugriff für den Battle-CSV-Export (läuft via to_thread)."""
    scope_sql, scope_params = _export_scope_clause("b.streamer_id", streamer_id, group_id)
    where_clauses = [clause for clause in scope_sql.replace("WHERE", "").strip().split(" AND ") if clause]
    params: List[Any] = list(scope_params)
    if days and days > 0:
        # tiktok_battles.started_at ist ISO-T-Format.
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
        where_clauses.append("b.started_at >= ?")
        params.append(cutoff)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT b.*, s.username AS streamer_username
            FROM tiktok_battles b
            JOIN streamers s ON s.id = b.streamer_id
            {where_sql}
            ORDER BY b.started_at DESC
            LIMIT ?
            """,
            tuple(params) + (max(1, int(limit)),),
        ).fetchall()
    result = [dict(r) for r in rows]
    return result, len(result) >= int(limit)


@router.get("/api/export/gifts.csv", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_EXPORT_DOWNLOAD))])
@router.get("/api/v1/export/gifts.csv", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_EXPORT_DOWNLOAD))])
async def api_export_gifts_csv(
    streamer_id: Optional[int] = Query(None),
    group_id: Optional[int] = Query(None, description="Optionale Streamer-Gruppe als Scope"),
    days: int = Query(0, ge=0, le=3650, description="Optionales Zeitfenster in Tagen (0 = alles)"),
    limit: int = Query(100_000, ge=1, le=500_000, description="Zeilen-Cap gegen RAM-/Laufzeitexplosion"),
):
    await asyncio.to_thread(init_db)
    rows, truncated = await asyncio.to_thread(
        _fetch_gift_export_rows, streamer_id, group_id, days, limit
    )

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(
        [
            "id",
            "created_at",
            "streamer_username",
            "session_id",
            "sender_username",
            "sender_nickname",
            "is_super_fan",
            "gift_id",
            "gift_name",
            "diamond_count",
            "repeat_count",
            "total_coins",
            "usd_net",
            "eur_net",
            "usd_gross",
            "eur_gross",
            "source",
        ]
    )
    for r in rows:
        row = [
            r["id"],
            r["created_at"],
            r["streamer_username"],
            r["session_id"],
            r["sender_username"],
            r["sender_nickname"],
            r["is_super_fan"],
            r["gift_id"],
            r["gift_name"],
            r["diamond_count"],
            r["repeat_count"],
            r["total_coins"],
            r["usd_net"],
            r["eur_net"],
            r["usd_gross"],
            r["eur_gross"],
            r["source"],
        ]
        # F-07: Jede Zelle gegen Spreadsheet-Formel-Injection entschärfen.
        writer.writerow([csv_safe(cell) for cell in row])

    headers = {
        "Content-Disposition": "attachment; filename=toktracker_gifts_export.csv",
        "X-Export-Rows": str(len(rows)),
    }
    if truncated:
        headers["X-Export-Truncated"] = "true"
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


@router.get("/api/export/battles.csv", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_EXPORT_DOWNLOAD))])
@router.get("/api/v1/export/battles.csv", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_EXPORT_DOWNLOAD))])
async def api_export_battles_csv(
    streamer_id: Optional[int] = Query(None),
    group_id: Optional[int] = Query(None, description="Optionale Streamer-Gruppe als Scope"),
    days: int = Query(0, ge=0, le=3650, description="Optionales Zeitfenster in Tagen (0 = alles)"),
    limit: int = Query(100_000, ge=1, le=500_000, description="Zeilen-Cap gegen RAM-/Laufzeitexplosion"),
):
    await asyncio.to_thread(init_db)
    b_rows, truncated = await asyncio.to_thread(
        _fetch_battle_export_rows, streamer_id, group_id, days, limit
    )

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(
        [
            "id",
            "battle_id",
            "battle_mode",
            "streamer_username",
            "streamer_score",
            "teammate_username",
            "teammate_score",
            "opponent_username",
            "opponent_display_name",
            "opponent_score",
            "opponent2_username",
            "opponent2_score",
            "opponent3_username",
            "opponent3_score",
            "streamer_rank",
            "started_at",
            "ended_at",
            "duration_seconds",
            "result",
            "streamer_mvp_name",
            "streamer_mvp_score",
            "opponent_mvp_name",
            "opponent_mvp_score",
            "coins_earned",
            "eur_net",
            "usd_net",
            "status",
        ]
    )
    for r in b_rows:
        row = [
            r["id"],
            r["battle_id"],
            r["battle_mode"] or "1v1",
            r["streamer_username"],
            r["streamer_score"],
            r["teammate_username"] or "",
            r["teammate_score"] or 0,
            r["opponent_username"],
            r["opponent_display_name"],
            r["opponent_score"],
            r["opponent2_username"] or "",
            r["opponent2_score"] or 0,
            r["opponent3_username"] or "",
            r["opponent3_score"] or 0,
            r["streamer_rank"] or 0,
            r["started_at"],
            r["ended_at"] or "",
            r["duration_seconds"],
            r["result"],
            r["streamer_mvp_name"] or "",
            r["streamer_mvp_score"] or 0,
            r["opponent_mvp_name"] or "",
            r["opponent_mvp_score"] or 0,
            r["coins_earned"] or 0,
            r["eur_net"] or 0.0,
            r["usd_net"] or 0.0,
            r["status"],
        ]
        # F-07: Jede Zelle gegen Spreadsheet-Formel-Injection entschärfen.
        writer.writerow([csv_safe(cell) for cell in row])

    headers = {
        "Content-Disposition": "attachment; filename=tiktok_battles_export.csv",
        "X-Export-Rows": str(len(b_rows)),
    }
    if truncated:
        headers["X-Export-Truncated"] = "true"
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
