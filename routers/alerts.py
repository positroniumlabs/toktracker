"""
Streamer-Live-Alerts: Abos pro Telegram-Chat.

Spiegelt die Bot-Befehle ``/alert <@username>`` und ``/alert off <@username>``
als HTTP-API, damit externe Systeme Alerts verwalten können.
"""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from shared.api_deps import require_permission
from shared.database import (
    add_streamer_alert,
    get_streamer_by_id_or_username,
    init_db,
    list_streamer_alert_subscriptions,
    remove_streamer_alert,
)
from shared.permissions import PERM_ANALYTICS_VIEW, PERM_STREAMERS_MANAGE
from shared.schemas import StreamerAlertCreateRequest

router = APIRouter()


def _resolve_streamer(streamer_id: Optional[int], username: Optional[str]) -> Dict[str, Any]:
    identifier = str(int(streamer_id)) if streamer_id is not None else (username or "").strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="streamer_id oder username erforderlich.")
    streamer = get_streamer_by_id_or_username(identifier)
    if not streamer:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden.")
    return dict(streamer)


@router.get(
    "/api/alerts",
    tags=["Streamer Alerts"],
    summary="Listet Live-Alert-Abos (optional nach Streamer oder Chat gefiltert)",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
@router.get(
    "/api/v1/alerts",
    tags=["Streamer Alerts"],
    summary="Listet Live-Alert-Abos (optional nach Streamer oder Chat gefiltert)",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
def api_list_streamer_alerts(
    streamer_id: Optional[int] = Query(None, description="Nur Abos dieses Streamers"),
    chat_id: Optional[int] = Query(None, description="Nur Abos dieses Telegram-Chats"),
    enabled_only: bool = Query(True, description="Nur aktive Abos (Standard)"),
) -> Dict[str, Any]:
    init_db()
    alerts = list_streamer_alert_subscriptions(
        streamer_id=streamer_id,
        chat_id=chat_id,
        enabled_only=enabled_only,
    )
    return {"alerts": alerts, "count": len(alerts)}


@router.post(
    "/api/alerts",
    tags=["Streamer Alerts"],
    summary="Legt ein Live-Alert-Abo an bzw. aktiviert es erneut",
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
)
@router.post(
    "/api/v1/alerts",
    tags=["Streamer Alerts"],
    summary="Legt ein Live-Alert-Abo an bzw. aktiviert es erneut",
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
)
def api_create_streamer_alert(payload: StreamerAlertCreateRequest) -> Dict[str, Any]:
    init_db()
    streamer = _resolve_streamer(payload.streamer_id, payload.username)
    alert = add_streamer_alert(
        int(streamer["id"]),
        payload.chat_id,
        chat_title=payload.chat_title,
        created_by_telegram_id=payload.created_by_telegram_id,
        created_by_username=payload.created_by_username,
    )
    return {"ok": True, "alert": alert}


@router.delete(
    "/api/alerts",
    tags=["Streamer Alerts"],
    summary="Entfernt ein Live-Alert-Abo (idempotent)",
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
)
@router.delete(
    "/api/v1/alerts",
    tags=["Streamer Alerts"],
    summary="Entfernt ein Live-Alert-Abo (idempotent)",
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
)
def api_delete_streamer_alert(
    chat_id: int = Query(..., description="Telegram-Chat-ID des Abos"),
    streamer_id: Optional[int] = Query(None, description="Interne Streamer-ID"),
    username: Optional[str] = Query(None, description="TikTok @username des Streamers"),
) -> Dict[str, Any]:
    init_db()
    streamer = _resolve_streamer(streamer_id, username)
    removed = remove_streamer_alert(int(streamer["id"]), chat_id)
    return {"ok": True, "removed": removed}
