"""
Aufbau und Pflege der voraggregierten Gift-Rollup-Tabellen.

Die Rollups werden im normalen Schreibpfad (`record_gift_event`) inkrementell
aktualisiert. Ein vollständiger Neuaufbau ist nur für historische Daten
(Backfill) oder nach dem Löschen von Demo-/Streamer-Daten nötig.

Perioden-Semantik (F-03): Alle Perioden folgen einem einzigen exakten
rollierenden Cutoff aus `_get_period_cutoff()` (24h/7d/30d = jetzt minus
Dauer; today = Mitternacht; all = kein Cutoff). Die Perioden-Caches
(`gift_sender_top`/`gift_period_stats`) werden deshalb aus den Rohdaten
(`gift_events`) mit exakt demselben Cutoff neu aufgebaut, den auch der
Raw-Analytics-Pfad verwendet – nicht mehr aus Tages-Rollups mit
`CURDATE()`-Filtern, die den Cutoff auf Kalendertage gerundet haben.

Atomarität (D-02): Full-Rebuilds laufen als DELETE + INSERT innerhalb EINER
Transaktion (kein TRUNCATE, das in MariaDB implizit committet). Leser sehen
dank MVCC bis zum Commit den alten, konsistenten Stand; ein Fehler rollt
alles zurück.
"""

from typing import Any

from shared.db._base import _get_period_cutoff, get_db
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

# Perioden für die globalen Caches. "all" hat keinen Cutoff; 7d/30d nutzen den
# exakten rollierenden Zeitstempel (F-03).
_PERIOD_CACHE_PERIODS = ("7d", "30d", "all")


def _rebuild_with_connection(conn: Any, full: bool = True) -> None:
    """Baut die Rollup-Tabellen auf der gegebenen Connection (Transaktion) neu auf.

    ``full=True`` leert die Tabellen mit DELETE (nicht TRUNCATE), damit der
    gesamte Rebuild in der Transaktion des Aufrufers atomar bleibt (D-02).
    """
    if full:
        for table in _ROLLUP_TABLES:
            conn.execute(f"DELETE FROM {table}")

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


def _rebuild_period_caches_with_connection(conn: Any) -> None:
    """Baut die periodenweiten Top-Sender- und KPI-Caches auf gegebener Connection neu auf.

    Die Caches werden aus `gift_events` mit dem exakten rollierenden Cutoff der
    jeweiligen Periode aufgebaut (F-03) – deckungsgleich mit dem Raw-Pfad.
    DELETE+INSERT läuft in der Transaktion des Aufrufers (D-02).
    """
    conn.execute("DELETE FROM gift_sender_top")
    conn.execute("DELETE FROM gift_period_stats")
    for period in _PERIOD_CACHE_PERIODS:
        cutoff = _get_period_cutoff(period)
        params: tuple = (period,)
        where_sql = ""
        if cutoff:
            where_sql = "WHERE created_at >= ?"
            params = (period, cutoff)
        conn.execute(
            f"""
            INSERT INTO gift_sender_top (
                period, sender_username, events_count, gifts_sent, total_coins,
                usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high,
                sender_nickname, is_super_fan, updated_at
            )
            SELECT ?, sender_username,
                   COUNT(*), SUM(repeat_count), SUM(total_coins),
                   COALESCE(SUM(usd_net), 0), COALESCE(SUM(eur_net), 0),
                   COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0),
                   COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0),
                   COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0),
                   COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0),
                   COALESCE(MAX(sender_nickname), ''), MAX(is_super_fan), NOW()
            FROM gift_events
            {where_sql}
            GROUP BY sender_username
            """,
            params,
        )
        conn.execute(
            f"""
            INSERT INTO gift_period_stats (period, unique_gifters, updated_at)
            SELECT ?, COUNT(DISTINCT sender_username), NOW()
            FROM gift_events
            {where_sql}
            """,
            params,
        )


def rebuild_period_caches() -> None:
    """
    Baut die periodenweiten Top-Sender- und KPI-Caches neu auf (eigene Transaktion).

    Diese kleinen Tabellen machen die Top-Gifter- und Unique-Gifter-Abfragen
    für die Gesamtansicht (<100 ms) unabhängig von der Anzahl der Sender-Tage.
    """
    with get_db() as conn:
        _rebuild_period_caches_with_connection(conn)


def rebuild_gift_rollups(activate: bool = True) -> None:
    """Baut alle Rollup-Tabellen inkl. Perioden-Caches aus `gift_events` neu auf.

    Rollups und Perioden-Caches werden in EINER Transaktion ersetzt (D-02),
    damit nach Migrationen/Rebuilds keine abhängigen Caches auf altem Stand
    stehen bleiben (F-03). Das Rollup-Gate wird erst nach erfolgreichem
    Commit aktiviert.
    """
    with get_db() as conn:
        _rebuild_with_connection(conn, full=True)
        _rebuild_period_caches_with_connection(conn)
    if activate:
        update_settings({"gift_rollups_ready": "1"})
