"""
TokTracker - Live-Alert-Abonnements für Telegram-Chats.

Ein Eintrag verbindet einen Streamer mit einem Telegram-Chat (Gruppe oder
Privatchat). Der Bot verschickt beim Wechsel des Streamers auf "live" eine
Nachricht an alle abonnierten Chats.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from shared.db._base import get_db


def add_streamer_alert(
    streamer_id: int,
    chat_id: int,
    chat_title: str = "",
    created_by_telegram_id: Optional[int] = None,
    created_by_username: str = "",
) -> Dict[str, Any]:
    """Legt ein Alert-Abo an oder reaktiviert ein bestehendes (atomar)."""
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        # Atomarer Upsert: SELECT-then-INSERT hätte eine Race zwischen zwei
        # gleichzeitigen Anfragen (Duplicate-Key-Fehler). Ein leerer neuer
        # chat_title/Ersteller ueberschreibt keine bestehenden Werte.
        conn.execute(
            """
            INSERT INTO streamer_alerts (
                streamer_id, chat_id, chat_title, created_by_telegram_id,
                created_by_username, enabled, created_at
            )
            VALUES (?, ?, ?, ?, ?, 1, ?)
            ON DUPLICATE KEY UPDATE
                chat_title = COALESCE(NULLIF(VALUES(chat_title), ''), streamer_alerts.chat_title),
                created_by_telegram_id = COALESCE(
                    VALUES(created_by_telegram_id), streamer_alerts.created_by_telegram_id
                ),
                created_by_username = COALESCE(
                    NULLIF(VALUES(created_by_username), ''), streamer_alerts.created_by_username
                ),
                enabled = 1
            """,
            (
                int(streamer_id),
                int(chat_id),
                chat_title or "",
                created_by_telegram_id,
                created_by_username or "",
                now,
            ),
        )

        row = conn.execute(
            "SELECT * FROM streamer_alerts WHERE streamer_id = ? AND chat_id = ?",
            (int(streamer_id), int(chat_id)),
        ).fetchone()
        return dict(row)


def remove_streamer_alert(streamer_id: int, chat_id: int) -> bool:
    """Entfernt das Alert-Abo eines Streamers für einen Chat."""
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM streamer_alerts WHERE streamer_id = ? AND chat_id = ?",
            (int(streamer_id), int(chat_id)),
        )
        return cur.rowcount > 0


def list_streamer_alert_subscriptions(
    streamer_id: Optional[int] = None,
    chat_id: Optional[int] = None,
    enabled_only: bool = True,
) -> List[Dict[str, Any]]:
    """
    Liefert Alert-Abos inkl. Streamer-Metadaten.

    Ohne Filter werden alle Abos zurückgegeben (z.B. für Diagnose). Mit
    `streamer_id` erhält der Bot alle Ziel-Chats für ein Live-Event.
    """
    where = []
    params: List[Any] = []
    if streamer_id is not None:
        where.append("a.streamer_id = ?")
        params.append(int(streamer_id))
    if chat_id is not None:
        where.append("a.chat_id = ?")
        params.append(int(chat_id))
    if enabled_only:
        where.append("a.enabled = 1")

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT
                a.*,
                s.username AS streamer_username,
                s.display_name AS streamer_display_name,
                s.avatar_url AS streamer_avatar_url,
                s.is_live AS streamer_is_live
            FROM streamer_alerts a
            JOIN streamers s ON s.id = a.streamer_id
            {where_sql}
            ORDER BY s.username ASC, a.chat_id ASC
            """,
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_streamer_alert_notified(alert_id: int, session_id: int) -> bool:
    """
    Markiert eine Session als für dieses Abo benachrichtigt.

    Gibt True zurück, wenn die Session neu war. So werden doppelte Alerts
    bei Reconnects oder mehrfach zugestellten Events vermieden.
    """
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE streamer_alerts
            SET last_notified_session_id = ?, last_notified_at = ?
            WHERE id = ?
              AND (last_notified_session_id IS NULL OR last_notified_session_id != ?)
            """,
            (int(session_id), now, int(alert_id), int(session_id)),
        )
        return cur.rowcount > 0


def enqueue_live_alert_deliveries(payload: Dict[str, Any]) -> int:
    """Legt je aktivem Abo eine zustellbare Live-Session persistent an.

    Der Unique-Key ``(alert_id, session_id)`` macht den Aufruf idempotent:
    Ingest und Bot duerfen denselben PubSub-Payload beide enqueuen, ohne eine
    bereits versandte oder fehlgeschlagene Delivery zurueckzusetzen. FLV-/HLS-
    URLs werden bewusst nicht gespeichert; der Bot laedt sie fuer Retries bei
    Bedarf aus dem kurzlebigen Redis-Stream-Metadateneintrag nach.

    Rückgabe: Anzahl neu angelegter Deliveries (nicht die Zahl der Abos).
    """
    try:
        streamer_id = int(payload.get("streamer_id") or 0)
        session_id = int(payload.get("session_id") or 0)
    except (TypeError, ValueError):
        return 0
    if streamer_id <= 0 or session_id <= 0:
        return 0

    now = datetime.now()
    event_timestamp = str(payload.get("timestamp") or now.isoformat(timespec="seconds"))[:64]
    username = str(payload.get("username") or "").strip()[:191]
    display_name = str(payload.get("display_name") or "")[:255]
    avatar_url = str(payload.get("avatar_url") or "")
    title = str(payload.get("title") or "")[:512]
    room_id = str(payload.get("room_id") or "")[:128]

    created = 0
    with get_db() as conn:
        alerts = conn.execute(
            """
            SELECT a.id AS alert_id, s.username, s.display_name, s.avatar_url
            FROM streamer_alerts a
            JOIN streamers s ON s.id = a.streamer_id
            WHERE a.streamer_id = ? AND a.enabled = 1
            ORDER BY a.id
            """,
            (streamer_id,),
        ).fetchall()
        for alert in alerts:
            row_username = username or str(alert.get("username") or "")[:191]
            row_display_name = (
                display_name
                or str(alert.get("display_name") or "")
                or row_username
            )[:255]
            row_avatar_url = avatar_url or str(alert.get("avatar_url") or "")
            cur = conn.execute(
                """
                INSERT INTO live_alert_deliveries (
                    alert_id, session_id, streamer_id,
                    username, display_name, avatar_url, title, room_id,
                    event_timestamp, status, attempts, last_error,
                    available_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?, ?)
                ON DUPLICATE KEY UPDATE id = id
                """,
                (
                    int(alert["alert_id"]),
                    session_id,
                    streamer_id,
                    row_username,
                    row_display_name,
                    row_avatar_url,
                    title,
                    room_id,
                    event_timestamp,
                    now,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 1:
                created += 1
        return created


def list_pending_live_alert_deliveries(
    limit: int = 50,
    session_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Liest sofort faellige, noch nicht terminal quittierte Deliveries.

    ``failed`` bleibt bewusst auswaehlbar: Der Retry-Job verarbeitet diese Rows
    nach ``available_at`` erneut. Die Abos werden gejoint, damit Dedup- und
    Chat-Daten immer dem aktuellen Stand entsprechen. Deaktivierte Abos werden
    mit ``alert_enabled=0`` geliefert und vom Bot als ``skipped`` quittiert,
    statt noch einmal zu senden oder endlos pending zu bleiben.
    """
    try:
        bounded_limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        bounded_limit = 50
    where = [
        "d.status IN ('pending', 'failed')",
        "d.available_at <= NOW()",
    ]
    params: List[Any] = []
    if session_id is not None:
        where.append("d.session_id = ?")
        params.append(int(session_id))
    params.append(bounded_limit)

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT
                d.id AS delivery_id,
                d.alert_id,
                d.streamer_id,
                d.session_id,
                a.chat_id,
                a.chat_title,
                a.last_notified_session_id,
                a.last_notified_at,
                a.enabled AS alert_enabled,
                d.username,
                d.display_name,
                d.avatar_url,
                d.title,
                d.room_id,
                d.event_timestamp AS timestamp,
                d.status,
                d.attempts,
                d.last_error,
                d.available_at
            FROM live_alert_deliveries d
            JOIN streamer_alerts a ON a.id = d.alert_id
            WHERE {' AND '.join(where)}
            ORDER BY d.created_at ASC, d.id ASC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        return [dict(row) for row in rows]


def mark_live_alert_delivery_sent(delivery_id: int) -> bool:
    """Quittiert einen erfolgreichen Versand genau einmal."""
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE live_alert_deliveries
            SET status = 'sent', attempts = attempts + 1,
                last_error = '', sent_at = NOW(), updated_at = NOW()
            WHERE id = ? AND status NOT IN ('sent', 'skipped')
            """,
            (int(delivery_id),),
        )
        return cur.rowcount > 0


def mark_live_alert_delivery_failed(delivery_id: int, error: str) -> bool:
    """Plant nach einem Versandfehler einen Retry in 15 Sekunden ein."""
    message = str(error or "unbekannter Fehler")[:1024]
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE live_alert_deliveries
            SET status = 'failed', attempts = attempts + 1,
                last_error = ?, available_at = DATE_ADD(NOW(), INTERVAL 15 SECOND),
                updated_at = NOW()
            WHERE id = ? AND status NOT IN ('sent', 'skipped')
            """,
            (message, int(delivery_id)),
        )
        return cur.rowcount > 0


def mark_live_alert_delivery_skipped(delivery_id: int, reason: str) -> bool:
    """Beendet eine Delivery ohne Versand (Dedup, deaktiviert, ungueltig)."""
    message = str(reason or "uebersprungen")[:1024]
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE live_alert_deliveries
            SET status = 'skipped', last_error = ?, updated_at = NOW()
            WHERE id = ? AND status NOT IN ('sent', 'skipped')
            """,
            (message, int(delivery_id)),
        )
        return cur.rowcount > 0


def cleanup_old_live_alert_deliveries(days: int = 30) -> int:
    """Entfernt alte Zustellrows nach der Retention (Standard: 30 Tage)."""
    try:
        retention_days = int(days)
    except (TypeError, ValueError):
        retention_days = 30
    if retention_days <= 0:
        return 0
    cutoff = datetime.now() - timedelta(days=retention_days)
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM live_alert_deliveries WHERE updated_at < ?",
            (cutoff,),
        )
        return max(0, int(cur.rowcount or 0))
