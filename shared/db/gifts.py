"""
TokTracker - Erfassung einzelner Geschenk-Events inkl. Währungsumrechnung.
"""

import time
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

try:
    import pymysql
    import pymysql.cursors

    PYMYSQL_AVAILABLE = True
except ImportError:  # pragma: no cover - pymysql ist in Produktion installiert
    pymysql = None  # type: ignore
    PYMYSQL_AVAILABLE = False


from shared.db._base import get_db, is_transient_db_error
from shared.db.errors import SessionMismatchError
from shared.db.leases import assert_streamer_lease
from shared.db.revenue import get_revenue_profile_for_streamer
from shared.revenue import compute_gift_revenue, normalize_profile


def _update_gift_rollups(
    conn: Any,
    *,
    streamer_id: int,
    session_id: Optional[int],
    day: str,
    hour_start: str,
    sender_username: str,
    sender_nickname: str,
    is_super_fan: int,
    gift_id: int,
    gift_name: str,
    diamond_count: int,
    repeat_count: int,
    total_coins: int,
    usd_net: float,
    eur_net: float,
    usd_gross: float,
    eur_gross: float,
    usd_net_low: float,
    usd_net_high: float,
    eur_net_low: float,
    eur_net_high: float,
) -> None:
    """Inkrementiert die voraggregierten Gift-Tabellen (gleiche Transaktion)."""
    conn.execute(
        """
        INSERT INTO gift_daily (
            day, streamer_id, events_count, total_gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            events_count = events_count + VALUES(events_count),
            total_gifts_sent = total_gifts_sent + VALUES(total_gifts_sent),
            total_coins = total_coins + VALUES(total_coins),
            usd_net = usd_net + VALUES(usd_net),
            eur_net = eur_net + VALUES(eur_net),
            usd_gross = usd_gross + VALUES(usd_gross),
            eur_gross = eur_gross + VALUES(eur_gross),
            usd_net_low = usd_net_low + VALUES(usd_net_low),
            usd_net_high = usd_net_high + VALUES(usd_net_high),
            eur_net_low = eur_net_low + VALUES(eur_net_low),
            eur_net_high = eur_net_high + VALUES(eur_net_high)
        """,
        (
            day, streamer_id, repeat_count, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high,
        ),
    )
    conn.execute(
        """
        INSERT INTO gift_daily_sender (
            day, streamer_id, sender_username, events_count, gifts_sent,
            total_coins, usd_net, eur_net,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high,
            sender_nickname, is_super_fan
        ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            events_count = events_count + VALUES(events_count),
            gifts_sent = gifts_sent + VALUES(gifts_sent),
            total_coins = total_coins + VALUES(total_coins),
            usd_net = usd_net + VALUES(usd_net),
            eur_net = eur_net + VALUES(eur_net),
            usd_net_low = usd_net_low + VALUES(usd_net_low),
            usd_net_high = usd_net_high + VALUES(usd_net_high),
            eur_net_low = eur_net_low + VALUES(eur_net_low),
            eur_net_high = eur_net_high + VALUES(eur_net_high),
            sender_nickname = IF(VALUES(sender_nickname) <> '', VALUES(sender_nickname), sender_nickname),
            is_super_fan = GREATEST(is_super_fan, VALUES(is_super_fan))
        """,
        (
            day, streamer_id, sender_username, repeat_count, total_coins,
            usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high,
            sender_nickname, is_super_fan,
        ),
    )
    conn.execute(
        """
        INSERT INTO gift_daily_gift (
            day, streamer_id, gift_name, diamond_count, gift_id,
            events_count, gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            events_count = events_count + VALUES(events_count),
            gifts_sent = gifts_sent + VALUES(gifts_sent),
            total_coins = total_coins + VALUES(total_coins),
            usd_net = usd_net + VALUES(usd_net),
            eur_net = eur_net + VALUES(eur_net),
            usd_gross = usd_gross + VALUES(usd_gross),
            eur_gross = eur_gross + VALUES(eur_gross),
            usd_net_low = usd_net_low + VALUES(usd_net_low),
            usd_net_high = usd_net_high + VALUES(usd_net_high),
            eur_net_low = eur_net_low + VALUES(eur_net_low),
            eur_net_high = eur_net_high + VALUES(eur_net_high),
            gift_id = GREATEST(gift_id, VALUES(gift_id))
        """,
        (
            day, streamer_id, gift_name, diamond_count, gift_id,
            repeat_count, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high,
        ),
    )
    conn.execute(
        """
        INSERT INTO gift_hourly (
            hour_start, streamer_id, events_count, total_gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            events_count = events_count + VALUES(events_count),
            total_gifts_sent = total_gifts_sent + VALUES(total_gifts_sent),
            total_coins = total_coins + VALUES(total_coins),
            usd_net = usd_net + VALUES(usd_net),
            eur_net = eur_net + VALUES(eur_net),
            usd_gross = usd_gross + VALUES(usd_gross),
            eur_gross = eur_gross + VALUES(eur_gross),
            usd_net_low = usd_net_low + VALUES(usd_net_low),
            usd_net_high = usd_net_high + VALUES(usd_net_high),
            eur_net_low = eur_net_low + VALUES(eur_net_low),
            eur_net_high = eur_net_high + VALUES(eur_net_high)
        """,
        (
            hour_start, streamer_id, repeat_count, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high,
        ),
    )
    if session_id:
        conn.execute(
            """
            INSERT INTO gift_session (
                session_id, streamer_id, events_count, total_gifts_sent, total_coins,
                usd_net, eur_net,
                usd_net_low, usd_net_high, eur_net_low, eur_net_high
            ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                events_count = events_count + VALUES(events_count),
                total_gifts_sent = total_gifts_sent + VALUES(total_gifts_sent),
                total_coins = total_coins + VALUES(total_coins),
                usd_net = usd_net + VALUES(usd_net),
                eur_net = eur_net + VALUES(eur_net),
                usd_net_low = usd_net_low + VALUES(usd_net_low),
                usd_net_high = usd_net_high + VALUES(usd_net_high),
                eur_net_low = eur_net_low + VALUES(eur_net_low),
                eur_net_high = eur_net_high + VALUES(eur_net_high)
            """,
            (
                int(session_id), streamer_id, repeat_count, total_coins,
                usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high,
            ),
        )


def record_gift_event(
    streamer_id: int,
    sender_username: str,
    gift_name: str,
    diamond_count: int,
    repeat_count: int = 1,
    sender_nickname: Optional[str] = None,
    sender_user_id: str = "",
    is_super_fan: bool = False,
    gift_id: int = 0,
    gift_icon_url: str = "",
    combo_count: int = 1,
    group_id: str = "",
    room_fan_tickets: int = 0,
    event_uid: Optional[str] = None,
    session_id: Optional[int] = None,
    source: str = "tiktoklive",
    created_at: Optional[str] = None,
    revenue_profile: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    validate_session: bool = False,
    battle_id: Optional[int] = None,
    lease_owner: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Persistiert ein Geschenk; wiederholt transient fehlgeschlagene Versuche.

    Parallele Commits desselben Workers koennen auf InnoDB-Seite mit 1020
    ("Record has changed") oder 1205/1213 abbrechen - ein frischer
    Transaktionsversuch loest das. Ohne Retry gingen Live-Geschenke verloren.

    D-11: `idempotency_key` (z.B. für manuelle Gifts aus der API) wird auf den
    vorhandenen UNIQUE(event_uid) abgebildet ("manual:<key>"), damit ein
    Double-Submit dedupliziert wird; das Ergebnis zeigt das über `created`.
    `validate_session=True` prüft, dass `session_id` zum Streamer gehört,
    und wirft sonst SessionMismatchError. D-03: `battle_id` ordnet das Gift
    stabil einem Battle zu. F-10: `lease_owner` aktiviert den Fencing-Guard
    (assert_streamer_lease) in derselben Transaktion; ohne Owner unguarded.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            return _record_gift_event_once(
                streamer_id=streamer_id,
                sender_username=sender_username,
                gift_name=gift_name,
                diamond_count=diamond_count,
                repeat_count=repeat_count,
                sender_nickname=sender_nickname,
                sender_user_id=sender_user_id,
                is_super_fan=is_super_fan,
                gift_id=gift_id,
                gift_icon_url=gift_icon_url,
                combo_count=combo_count,
                group_id=group_id,
                room_fan_tickets=room_fan_tickets,
                event_uid=event_uid,
                session_id=session_id,
                source=source,
                created_at=created_at,
                revenue_profile=revenue_profile,
                idempotency_key=idempotency_key,
                validate_session=validate_session,
                battle_id=battle_id,
                lease_owner=lease_owner,
            )
        except Exception as exc:
            last_exc = exc
            if not is_transient_db_error(exc) or attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _record_gift_event_once(
    streamer_id: int,
    sender_username: str,
    gift_name: str,
    diamond_count: int,
    repeat_count: int = 1,
    sender_nickname: Optional[str] = None,
    sender_user_id: str = "",
    is_super_fan: bool = False,
    gift_id: int = 0,
    gift_icon_url: str = "",
    combo_count: int = 1,
    group_id: str = "",
    room_fan_tickets: int = 0,
    event_uid: Optional[str] = None,
    session_id: Optional[int] = None,
    source: str = "tiktoklive",
    created_at: Optional[str] = None,
    revenue_profile: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    validate_session: bool = False,
    battle_id: Optional[int] = None,
    lease_owner: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    diamond_count = max(0, int(diamond_count))
    repeat_count = max(1, int(repeat_count))
    total_coins = diamond_count * repeat_count

    # D-11: optionaler Idempotency-Key für manuelle Gifts -> event_uid.
    if not event_uid and idempotency_key:
        event_uid = f"manual:{str(idempotency_key).strip()}"[:191]

    profile = revenue_profile or get_revenue_profile_for_streamer(streamer_id)
    revenue = compute_gift_revenue(total_coins, profile)
    snapshot = normalize_profile(profile)
    profile_id = int(profile["id"]) if profile and profile.get("id") else None
    usd_net = revenue["usd_net"]
    eur_net = revenue["eur_net"]
    usd_gross = revenue["usd_gross"]
    eur_gross = revenue["eur_gross"]

    ts = created_at or datetime.now().isoformat(timespec="seconds")
    normalized_ts = str(ts).replace("T", " ")[:19]
    if len(normalized_ts) < 19:
        normalized_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rollup_day = normalized_ts[:10]
    rollup_hour = f"{normalized_ts[:13]}:00:00"

    with get_db() as conn:
        # F-10 Fencing-Guard: Owner-Prüfung per SELECT ... FOR UPDATE in
        # DERSELBEN Transaktion, VOR dem ersten Schreibzugriff. Der Row-Lock
        # hält bis zum Commit und serialisiert gegen Owner-Wechsel (Claim).
        # LeaseMismatchError ist nicht transient -> kein Retry, Rollback.
        assert_streamer_lease(conn, streamer_id, lease_owner)

        # D-11: Session-Zuordnung validieren (Session muss zum Streamer gehören).
        if validate_session and session_id:
            sess = conn.execute(
                "SELECT streamer_id FROM stream_sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
            if not sess or int(sess["streamer_id"]) != int(streamer_id):
                raise SessionMismatchError(
                    f"session_id={session_id} gehört nicht zu streamer_id={streamer_id}."
                )

        cur = conn.execute(
            """
            INSERT INTO gift_events (
                streamer_id, session_id, event_uid,
                sender_user_id, sender_username, sender_nickname, is_super_fan,
                gift_id, gift_name, gift_icon_url,
                diamond_count, repeat_count, combo_count, group_id, room_fan_tickets,
                total_coins, usd_net, eur_net, usd_gross, eur_gross,
                revenue_profile_id, revenue_model, coin_price_usd,
                creator_share_pct, agency_share_pct, payout_fee_pct, tax_pct,
                fx_rate, usd_net_low, usd_net_high, eur_net_low, eur_net_high,
                battle_id, source, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE id = id
            """,
            (
                streamer_id,
                session_id,
                event_uid or None,
                str(sender_user_id or ""),
                sender_username,
                sender_nickname or sender_username,
                int(bool(is_super_fan)),
                gift_id,
                gift_name,
                gift_icon_url,
                diamond_count,
                repeat_count,
                combo_count,
                str(group_id or ""),
                int(room_fan_tickets or 0),
                total_coins,
                usd_net,
                eur_net,
                usd_gross,
                eur_gross,
                profile_id,
                "v2-profile" if profile_id else "legacy-settings",
                snapshot["coin_price_usd"],
                snapshot["creator_share_pct"],
                snapshot["agency_share_pct"],
                snapshot["payout_fee_pct"],
                snapshot["tax_pct"],
                snapshot["fx_rate"],
                revenue["usd_net_low"],
                revenue["usd_net_high"],
                revenue["eur_net_low"],
                revenue["eur_net_high"],
                int(battle_id) if battle_id else None,
                source,
                ts,
            ),
        )
        if event_uid and cur.rowcount == 0:
            return None, False

        _update_gift_rollups(
            conn,
            streamer_id=int(streamer_id),
            session_id=session_id,
            day=rollup_day,
            hour_start=rollup_hour,
            sender_username=str(sender_username),
            sender_nickname=str(sender_nickname or sender_username),
            is_super_fan=int(bool(is_super_fan)),
            gift_id=int(gift_id or 0),
            gift_name=str(gift_name),
            diamond_count=diamond_count,
            repeat_count=repeat_count,
            total_coins=total_coins,
            usd_net=usd_net,
            eur_net=eur_net,
            usd_gross=usd_gross,
            eur_gross=eur_gross,
            usd_net_low=revenue["usd_net_low"],
            usd_net_high=revenue["usd_net_high"],
            eur_net_low=revenue["eur_net_low"],
            eur_net_high=revenue["eur_net_high"],
        )
        conn.execute(
            "UPDATE streamers SET last_seen_at = ? WHERE id = ?",
            (ts, streamer_id),
        )
        if session_id and room_fan_tickets > 0:
            conn.execute(
                """
                UPDATE stream_sessions
                SET last_fan_tickets = GREATEST(last_fan_tickets, ?)
                WHERE id = ?
                """,
                (int(room_fan_tickets), session_id),
            )

        row = conn.execute(
            """
            SELECT g.*, s.username AS streamer_username, s.display_name AS streamer_display_name
            FROM gift_events g
            JOIN streamers s ON s.id = g.streamer_id
            WHERE g.id = ?
            """,
            (cur.lastrowid,),
        ).fetchone()
        return (dict(row) if row else None), True
