"""
Aufbau und Pflege der voraggregierten Gift-Rollup-Tabellen.

Die Rollups werden im normalen Schreibpfad (`record_gift_event`) inkrementell
aktualisiert. Ein vollständiger Neuaufbau ist nur für historische Daten
(Backfill) oder nach dem Löschen von Demo-/Streamer-Daten nötig.
"""

from typing import Any

from shared.db._base import get_db
from shared.db.settings import update_settings

_MONEY_SUMS = """
    COALESCE(SUM(usd_net), 0),
    COALESCE(SUM(eur_net), 0),
    COALESCE(SUM(usd_gross), 0),
    COALESCE(SUM(eur_gross), 0),
    COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0),
    COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0),
    COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0),
    COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0)
"""

_MONEY_SUMS_NO_GROSS = """
    COALESCE(SUM(usd_net), 0),
    COALESCE(SUM(eur_net), 0),
    COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0),
    COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0),
    COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0),
    COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0)
"""

_DAY_EXPR = "DATE(REPLACE(created_at, 'T', ' '))"
_HOUR_EXPR = "DATE_FORMAT(REPLACE(created_at, 'T', ' '), '%Y-%m-%d %H:00:00')"

_ROLLUP_TABLES = (
    "gift_daily",
    "gift_daily_sender",
    "gift_daily_gift",
    "gift_hourly",
    "gift_session",
)

_PERIOD_FILTERS = (
    ("7d", "WHERE day >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)"),
    ("30d", "WHERE day >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)"),
    ("all", ""),
)


def _rebuild_with_connection(conn: Any, full: bool = True) -> None:
    if full:
        for table in _ROLLUP_TABLES:
            conn.execute(f"TRUNCATE TABLE {table}")

    conn.execute(
        f"""
        INSERT INTO gift_daily (
            day, streamer_id, events_count, total_gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        )
        SELECT {_DAY_EXPR}, streamer_id, COUNT(*), SUM(repeat_count), SUM(total_coins),
               {_MONEY_SUMS}
        FROM gift_events
        GROUP BY {_DAY_EXPR}, streamer_id
        """
    )
    conn.execute(
        f"""
        INSERT INTO gift_daily_sender (
            day, streamer_id, sender_username, events_count, gifts_sent,
            total_coins, usd_net, eur_net,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high,
            sender_nickname, is_super_fan
        )
        SELECT {_DAY_EXPR}, streamer_id, sender_username, COUNT(*), SUM(repeat_count),
               SUM(total_coins), {_MONEY_SUMS_NO_GROSS},
               COALESCE(MAX(sender_nickname), ''), MAX(is_super_fan)
        FROM gift_events
        GROUP BY {_DAY_EXPR}, streamer_id, sender_username
        """
    )
    conn.execute(
        f"""
        INSERT INTO gift_daily_gift (
            day, streamer_id, gift_name, diamond_count, gift_id,
            events_count, gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        )
        SELECT {_DAY_EXPR}, streamer_id, gift_name, diamond_count, MAX(gift_id),
               COUNT(*), SUM(repeat_count), SUM(total_coins),
               {_MONEY_SUMS}
        FROM gift_events
        GROUP BY {_DAY_EXPR}, streamer_id, gift_name, diamond_count
        """
    )
    conn.execute(
        f"""
        INSERT INTO gift_hourly (
            hour_start, streamer_id, events_count, total_gifts_sent, total_coins,
            usd_net, eur_net, usd_gross, eur_gross,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        )
        SELECT {_HOUR_EXPR}, streamer_id, COUNT(*), SUM(repeat_count), SUM(total_coins),
               {_MONEY_SUMS}
        FROM gift_events
        GROUP BY {_HOUR_EXPR}, streamer_id
        """
    )
    conn.execute(
        f"""
        INSERT INTO gift_session (
            session_id, streamer_id, events_count, total_gifts_sent, total_coins,
            usd_net, eur_net,
            usd_net_low, usd_net_high, eur_net_low, eur_net_high
        )
        SELECT session_id, streamer_id, COUNT(*), SUM(repeat_count), SUM(total_coins),
               {_MONEY_SUMS_NO_GROSS}
        FROM gift_events
        WHERE session_id IS NOT NULL
        GROUP BY session_id, streamer_id
        """
    )


def rebuild_period_caches() -> None:
    """
    Baut die periodenweiten Top-Sender- und KPI-Caches neu auf.

    Diese kleinen Tabellen machen die Top-Gifter- und Unique-Gifter-Abfragen
    für die Gesamtansicht (<100 ms) unabhängig von der Anzahl der Sender-Tage.

    atomarität: DELETE+INSERT statt TRUNCATE — TRUNCATE committet in MariaDB
    implizit und ließ bei einem Absturz mittendrin halbgefüllte Caches mit
    aktivem Rollup-Gate zurück. Ein fehlgeschlagener Rebuild rollt jetzt
    komplett zurück; Leser sehen bis zum Commit den alten Stand (MVCC).
    """
    with get_db() as conn:
        conn.execute("DELETE FROM gift_sender_top")
        conn.execute("DELETE FROM gift_period_stats")
        for period, where_sql in _PERIOD_FILTERS:
            conn.execute(
                f"""
                INSERT INTO gift_sender_top (
                    period, sender_username, events_count, gifts_sent, total_coins,
                    usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high,
                    sender_nickname, is_super_fan, updated_at
                )
                SELECT ?, sender_username,
                       SUM(events_count), SUM(gifts_sent), SUM(total_coins),
                       COALESCE(SUM(usd_net), 0), COALESCE(SUM(eur_net), 0),
                       COALESCE(SUM(usd_net_low), 0), COALESCE(SUM(usd_net_high), 0),
                       COALESCE(SUM(eur_net_low), 0), COALESCE(SUM(eur_net_high), 0),
                       COALESCE(MAX(sender_nickname), ''), MAX(is_super_fan), NOW()
                FROM gift_daily_sender
                {where_sql}
                GROUP BY sender_username
                """,
                (period,),
            )
            conn.execute(
                f"""
                INSERT INTO gift_period_stats (period, unique_gifters, updated_at)
                SELECT ?, COUNT(DISTINCT sender_username), NOW()
                FROM gift_daily_sender
                {where_sql}
                """,
                (period,),
            )


def rebuild_gift_rollups(activate: bool = True) -> None:
    """Baut alle Rollup-Tabellen aus `gift_events` neu auf (idempotent)."""
    with get_db() as conn:
        _rebuild_with_connection(conn, full=True)
    rebuild_period_caches()
    if activate:
        update_settings({"gift_rollups_ready": "1"})
