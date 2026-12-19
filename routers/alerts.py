"""
Streamer-Live-Alerts: Abos pro Telegram-Chat.

Spiegelt die Bot-Befehle ``/alert <@username>`` und ``/alert off <@username>``
als HTTP-API, damit externe Systeme Alerts verwalten können.
"""

import html
import json
import re
from typing import Any, Dict, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from shared.api_deps import require_permission
from shared.bus import get_bus
from shared.contracts import PREFIX_ALERT_STREAMS
from shared.database import (
    add_streamer_alert,
    get_streamer_by_id_or_username,
    init_db,
    list_streamer_alert_subscriptions,
    remove_streamer_alert,
)
from shared.permissions import PERM_STREAMERS_MANAGE
from shared.schemas import StreamerAlertCreateRequest
from shared.stream_links import build_m3u_playlist, verify_stream_token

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
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
)
@router.get(
    "/api/v1/alerts",
    tags=["Streamer Alerts"],
    summary="Listet Live-Alert-Abos (optional nach Streamer oder Chat gefiltert)",
    dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))],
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


@router.get("/go/live/{username}", include_in_schema=False)
def go_live_redirect(
    username: str,
    room_id: Optional[str] = Query(None, description="Optionale TikTok Room-ID für App-Deep-Link"),
) -> Response:
    """Öffentlicher Launcher: versucht die TikTok-App per Deep-Link zu öffnen und fällt auf Web zurück."""
    clean_user = username.strip().lstrip("@")
    if not clean_user:
        raise HTTPException(status_code=400, detail="Ungültiger Username.")
    safe_user = quote(clean_user, safe="")
    web_url = f"https://www.tiktok.com/@{safe_user}/live"
    clean_room = (room_id or "").strip()
    if not clean_room.isdigit():
        return RedirectResponse(url=web_url, status_code=302)

    deep_link = f"tiktok://live?room_id={clean_room}"
    escaped_web = html.escape(web_url, quote=True)
    escaped_deep = html.escape(deep_link, quote=True)
    escaped_user = html.escape(clean_user)
    body = f"""<!DOCTYPE html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="2;url={escaped_web}">
  <title>@{escaped_user} · TikTok Live</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #0f1115; color: #f1f5f9;
           display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
    .card {{ text-align: center; padding: 24px; max-width: 360px; }}
    .btn {{ display: inline-block; margin: 8px 6px; padding: 12px 18px; border-radius: 8px;
            text-decoration: none; font-weight: 600; background: #2563eb; color: #fff; }}
    .btn.alt {{ background: #334155; }}
  </style>
</head>
<body>
  <div class="card">
    <p>Öffne Live-Stream von <strong>@{escaped_user}</strong>…</p>
    <a class="btn" href="{escaped_deep}">In TikTok-App öffnen</a>
    <a class="btn alt" href="{escaped_web}">Im Browser öffnen</a>
  </div>
  <script>
    setTimeout(function () {{ window.location.href = {json.dumps(deep_link)}; }}, 50);
    setTimeout(function () {{ window.location.replace({json.dumps(web_url)}); }}, 900);
  </script>
</body>
</html>"""
    return HTMLResponse(
        content=body,
        headers={"X-Robots-Tag": "noindex", "Cache-Control": "no-store"},
    )


@router.get("/go/stream/{session_id}.m3u", include_in_schema=False)
async def go_stream_m3u(
    session_id: int,
    fmt: str = Query("all", description="Format: all, hls oder flv"),
    token: str = Query("", description="Ablaufende HMAC-Signatur für Mediaplayer"),
    x_stream_token: Optional[str] = Header(default=None, alias="X-Stream-Token"),
) -> Response:
    """Liefert eine .m3u-Playlist; Clients können das Token auch per Header senden."""
    if not verify_stream_token(session_id, x_stream_token or token):
        raise HTTPException(status_code=403, detail="Ungültiges Stream-Token.")

    raw = await get_bus().get_kv(f"{PREFIX_ALERT_STREAMS}{int(session_id)}")
    if not raw:
        raise HTTPException(status_code=404, detail="Stream-URLs nicht mehr verfügbar.")
    try:
        meta = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Ungültige Stream-Metadaten.") from exc

    flv_url = str(meta.get("flv_url") or "").strip()
    hls_url = str(meta.get("hls_url") or "").strip()
    if not flv_url and not hls_url:
        raise HTTPException(status_code=404, detail="Keine FLV/HLS-URLs für diese Session.")

    username = str(meta.get("username") or f"session-{session_id}").strip()
    display_name = str(meta.get("display_name") or username).strip()
    m3u_content = build_m3u_playlist(
        username=username,
        display_name=display_name,
        flv_url=flv_url,
        hls_url=hls_url,
        fmt=fmt,
    )
    safe_filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", username) or f"session-{session_id}"
    return Response(
        content=m3u_content,
        media_type="audio/x-mpegurl",
        headers={
            "Content-Disposition": f'inline; filename="live-{safe_filename}.m3u"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex",
        },
    )
