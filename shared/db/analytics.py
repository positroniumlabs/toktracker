"""
TokTracker - Dashboard-, Streamer- und Gesamtanalytics (mit Kurzzeit-Cache).
"""

import copy
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

try:
    import pymysql
    import pymysql.cursors

    PYMYSQL_AVAILABLE = True
except ImportError:  # pragma: no cover - pymysql ist in Produktion installiert
    pymysql = None  # type: ignore
    PYMYSQL_AVAILABLE = False


from shared.bus import get_bus
from shared.config import config
from shared.db._base import _get_period_cutoff, get_db
from shared.db.groups import get_group_streamer_ids, get_streamer_group
from shared.db.settings import get_settings, mask_secret_settings
from shared.db.users import list_telegram_users
from shared.revenue import round_half_up

_MIN_HOURLY_BUCKET_MINUTES = 5.0


def _coerce_naive_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _compute_bucket_stream_minutes(
    timeline: List[Dict[str, Any]],
    session_rows: List[Any],
    is_hourly: bool,
) -> None:
    """Schneidet Stream-Sessions auf Timeline-Buckets und berechnet €/h & Coins/h."""
    if not timeline:
        return

    delta = timedelta(hours=1) if is_hourly else timedelta(days=1)
    fmt = "%Y-%m-%d %H" if is_hourly else "%Y-%m-%d"
    buckets: List[Tuple[Dict[str, Any], datetime, datetime]] = []
    for item in timeline:
        b_raw = str(item.get("bucket") or "").replace("T", " ").strip()
        try:
            b_start = datetime.strptime(b_raw[:13] if is_hourly else b_raw[:10], fmt)
        except ValueError:
            b_start = None
        if b_start is not None:
            buckets.append((item, b_start, b_start + delta))
        else:
            item["stream_minutes"] = 0.0
            item["eur_per_hour"] = 0.0
            item["coins_per_hour"] = 0.0

    intervals: List[Tuple[datetime, datetime]] = []
    for sr in session_rows:
        s_start = _coerce_naive_datetime(sr["started_at"])
        s_end = _coerce_naive_datetime(sr["effective_end"])
        if s_start is not None and s_end is not None and s_end > s_start:
            intervals.append((s_start, s_end))

    for item, b_start, b_end in buckets:
        mins = 0.0
        for s_start, s_end in intervals:
            if s_end <= b_start or s_start >= b_end:
                continue
            ov_start = s_start if s_start > b_start else b_start
            ov_end = s_end if s_end < b_end else b_end
            if ov_end > ov_start:
                mins += (ov_end - ov_start).total_seconds() / 60.0
        item["stream_minutes"] = round(mins, 1)
        if mins >= _MIN_HOURLY_BUCKET_MINUTES:
            hours = mins / 60.0
            item["eur_per_hour"] = round_half_up(float(item.get("eur_net") or 0.0) / hours, 2)
            item["coins_per_hour"] = round(float(item.get("coins") or 0) / hours, 1)
        else:
            item["eur_per_hour"] = 0.0
            item["coins_per_hour"] = 0.0


_overview_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


_overview_cache_lock = threading.Lock()


_OVERVIEW_CACHE_TTL = 6.0  # verhindert Doppel-Berechnungen bei raschen/parallelen Polls

# Leichtgewichtiger Cache nur für Chart-Zeitreihen. Die normale Analytics-
# Aggregation ist mit 20-55 s zu teuer für interaktive Bot-Charts.
_chart_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_chart_cache_lock = threading.Lock()
_CHART_CACHE_TTL = {"today": 30.0, "24h": 30.0, "7d": 120.0, "30d": 300.0, "all": 600.0}

# Ergebnis-Cache für die teure Analytics-Aggregation. Ein Kaltlauf dauert bei
# ~300k Gift-Events 20-40 s; das Dashboard pollt aber alle 30 s. Ohne Cache
# läuft die Aggregation praktisch dauerhaft. Kurze TTLs halten die Daten
# aktuell genug, ohne die DB unter Dauerlast zu setzen.
logger = logging.getLogger("toktracker.analytics")

_analytics_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_analytics_cache_lock = threading.Lock()
_analytics_refreshing: set = set()
_REDIS_ANALYTICS_PREFIX = "tt:cache:analytics:v1:"
_ANALYTICS_CACHE_TTL = {
    "today": 15.0,
    "24h": 15.0,
    "7d": 60.0,
    "30d": 120.0,
    "all": 120.0,
}


def _scope_streamer_ids(
    streamer_id: Optional[int], group_id: Optional[int]
) -> Optional[List[int]]:
    """
    Löst einen Analyse-Scope in Streamer-IDs auf.

    ``None`` bedeutet "kein Filter" (alle Streamer). Eine leere Liste bedeutet
    "Gruppe ohne Mitglieder" und muss in den Queries zu null Treffern führen.
    Ein einzelner Streamer hat Vorrang vor einer Gruppe.
    """
    if streamer_id:
        return [int(streamer_id)]
    if group_id:
        return get_group_streamer_ids(int(group_id))
    return None


def _scope_sql(column: str, streamer_ids: Optional[List[int]]) -> Tuple[str, List[Any]]:
    """Baut eine IN-Bedingung für einen optionalen Streamer-Scope."""
    if streamer_ids is None:
        return "1 = 1", []
    if not streamer_ids:
        return "1 = 0", []
    placeholders = ",".join("?" for _ in streamer_ids)
    return f"{column} IN ({placeholders})", list(streamer_ids)


def _cutoff_clause(column: str, cutoff: Optional[str]) -> Tuple[str, List[Any]]:
    """Optionaler Zeitfilter als dynamisches SQL (statt `? IS NULL OR ...`)."""
    if cutoff:
        return f" AND {column} >= ?", [cutoff]
    return "", []


def invalidate_overview_cache() -> None:
    with _overview_cache_lock:
        _overview_cache.clear()
    with _chart_cache_lock:
        _chart_cache.clear()
    with _analytics_cache_lock:
        _analytics_cache.clear()


def _rollups_ready() -> bool:
    """True, wenn die Gift-Rollups befüllt und für Analytics freigeschaltet sind."""
    try:
        return bool(get_settings().get("gift_rollups_ready"))
    except Exception:
        return False


def _redis_analytics_get(cache_key: str) -> Optional[Dict[str, Any]]:
    """Liest ein Analytics-Ergebnis aus Redis (gemeinsam für alle Worker)."""
    if not (config.has_redis and config.analytics_redis_cache_enabled):
        return None
    try:
        raw = get_bus().get_kv_sync(_REDIS_ANALYTICS_PREFIX + cache_key)
        if not raw:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except Exception as exc:  # pragma: no cover - Redis-Ausfall darf Analytics nicht blockieren
        logger.debug("Redis-Analytics-Cache lesen fehlgeschlagen: %s", exc)
        return None


def _redis_analytics_set(cache_key: str, value: Dict[str, Any], ttl: int) -> None:
    """Schreibt ein Analytics-Ergebnis in Redis (gemeinsam für alle Worker)."""
    if not (config.has_redis and config.analytics_redis_cache_enabled):
        return
    try:
        get_bus().set_kv_sync(
            _REDIS_ANALYTICS_PREFIX + cache_key,
            json.dumps(value, separators=(",", ":")),
            ttl=max(1, int(ttl)),
        )
    except Exception as exc:  # pragma: no cover - Redis-Ausfall darf Analytics nicht blockieren
        logger.debug("Redis-Analytics-Cache schreiben fehlgeschlagen: %s", exc)


def _schedule_analytics_refresh(
    cache_key: str,
    streamer_id: Optional[int],
    period: str,
    group_id: Optional[int],
) -> None:
    """Berechnet einen abgelaufenen Cache-Eintrag im Hintergrund neu (SWR)."""
    if not config.analytics_swr_enabled:
        return
    with _analytics_cache_lock:
        if cache_key in _analytics_refreshing:
            return
        _analytics_refreshing.add(cache_key)

    def worker() -> None:
        try:
            get_analytics_data(
                streamer_id=streamer_id,
                period=period,
                group_id=group_id,
                force_refresh=True,
            )
        except Exception:
            pass
        finally:
            with _analytics_cache_lock:
                _analytics_refreshing.discard(cache_key)

    threading.Thread(
        target=worker,
        name=f"analytics-refresh-{cache_key}",
        daemon=True,
    ).start()


def get_dashboard_overview(
    period: str = "all",
    force_refresh: bool = False,
    group_id: Optional[int] = None,
) -> Dict[str, Any]:
    now = time.monotonic()
    scope_ids = _scope_streamer_ids(None, group_id)
    cache_key = f"{period}:g{int(group_id)}" if group_id else period
    # 7d/30d sind teure Aggregationen und ändern sich langsam; seltener cachen.
    cache_ttl = 60.0 if period in ("7d", "30d") else _OVERVIEW_CACHE_TTL
    if not force_refresh:
        with _overview_cache_lock:
            cached = _overview_cache.get(cache_key)
            if cached and (now - cached[0]) < cache_ttl:
                return cached[1].copy()

    cutoff = _get_period_cutoff(period)
    cfg = get_settings()
    scope_condition, scope_params = _scope_sql("streamer_id", scope_ids)

    with get_db() as conn:
        # Getrennte, index-freundliche Aggregationen: Die frühere JOIN-Abfrage
        # mit COUNT(DISTINCT ...) + acht SUMmen fiel bei ~190k Events auf >7s.
        all_streamer_rows = conn.execute("SELECT * FROM streamers").fetchall()
        if scope_ids is not None:
            allowed = set(scope_ids)
            streamer_rows = [r for r in all_streamer_rows if int(r["id"]) in allowed]
        else:
            streamer_rows = all_streamer_rows
        where_clauses = [scope_condition]
        where_params: List[Any] = list(scope_params)
        if cutoff:
            where_clauses.append("created_at >= ?")
            where_params.append(cutoff)
        where_sql = "WHERE " + " AND ".join(where_clauses)
        where_params_t: Tuple[Any, ...] = tuple(where_params)

        # Rollup-Gate für die teuren Zeiträume: gift_daily/gift_daily_sender
        # sind voraggregiert (gemessen: ~0,6s statt ~14s für 'all' auf
        # 550k Events) und werden inkrementell im Schreibpfad gepflegt.
        # F-03: Rollups werden NUR bei bucket-exaktem Cutoff verwendet:
        # 'all' (kein Cutoff) und 'today' (Mitternacht = Tagesgrenze). Die
        # exakt rollierenden Fenster 24h/7d/30d laufen immer über den
        # Rohpfad – Tagesrollups würden den Cutoff-Tag vollständig mitzählen,
        # Stundenrollups die Cutoff-Stunde vollständig verwerfen.
        use_rollups = _rollups_ready() and period in ("today", "all")
        day_cutoff = cutoff[:10] if cutoff else None

        if use_rollups:
            rollup_where = scope_condition
            rollup_params: List[Any] = list(scope_params)
            if day_cutoff:
                rollup_where += " AND day >= ?"
                rollup_params.append(day_cutoff)
            revenue_rows = conn.execute(
                f"""
                SELECT streamer_id,
                       COALESCE(SUM(total_coins), 0) AS total_coins,
                       COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                       COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                       COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                       COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                       COALESCE(SUM(usd_net_low), 0) AS usd_net_low_sum,
                       COALESCE(SUM(usd_net_high), 0) AS usd_net_high_sum,
                       COALESCE(SUM(eur_net_low), 0) AS eur_net_low_sum,
                       COALESCE(SUM(eur_net_high), 0) AS eur_net_high_sum,
                       COALESCE(SUM(events_count), 0) AS gift_events_count,
                       COALESCE(SUM(total_gifts_sent), 0) AS total_gifts_sent
                FROM gift_daily
                WHERE {rollup_where}
                GROUP BY streamer_id
                """,
                tuple(rollup_params),
            ).fetchall()
            revenue_by_streamer = {int(r["streamer_id"]): dict(r) for r in revenue_rows}
            counts_by_streamer = {
                int(r["streamer_id"]): dict(r) for r in revenue_rows
            }
            gifter_rows = conn.execute(
                f"""
                SELECT streamer_id, COUNT(DISTINCT sender_username) AS unique_gifters
                FROM gift_daily_sender
                WHERE {rollup_where}
                GROUP BY streamer_id
                """,
                tuple(rollup_params),
            ).fetchall()
            gifters_by_streamer = {
                int(r["streamer_id"]): int(r["unique_gifters"] or 0) for r in gifter_rows
            }
        else:
            revenue_rows = conn.execute(
                f"""
                SELECT streamer_id,
                       COALESCE(SUM(total_coins), 0) AS total_coins,
                       COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                       COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                       COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                       COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                       COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                       COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                       COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                       COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum
                FROM gift_events
                {where_sql}
                GROUP BY streamer_id
                """,
                where_params_t,
            ).fetchall()
            revenue_by_streamer = {int(r["streamer_id"]): dict(r) for r in revenue_rows}

            count_rows = conn.execute(
                f"""
                SELECT streamer_id,
                       COUNT(*) AS gift_events_count,
                       COALESCE(SUM(repeat_count), 0) AS total_gifts_sent
                FROM gift_events
                {where_sql}
                GROUP BY streamer_id
                """,
                where_params_t,
            ).fetchall()
            counts_by_streamer = {int(r["streamer_id"]): dict(r) for r in count_rows}

            gifter_rows = conn.execute(
                f"""
                SELECT streamer_id, COUNT(DISTINCT sender_username) AS unique_gifters
                FROM gift_events
                {where_sql}
                GROUP BY streamer_id
                """,
                where_params_t,
            ).fetchall()
            gifters_by_streamer = {
                int(r["streamer_id"]): int(r["unique_gifters"] or 0) for r in gifter_rows
            }

        # Batch 1: Alle aktiven Sessions in einer einzigen Abfrage erfassen
        active_sess_rows = conn.execute(
            """
            SELECT id, streamer_id, room_id, started_at, peak_viewers, last_fan_tickets
            FROM stream_sessions
            WHERE status = 'active'
            ORDER BY id DESC
            """
        ).fetchall()
        active_sess_by_streamer: Dict[int, Dict[str, Any]] = {}
        for as_row in active_sess_rows:
            sid = as_row["streamer_id"]
            if sid not in active_sess_by_streamer:
                active_sess_by_streamer[sid] = dict(as_row)

        # Batch 2: Top-Gifts pro Streamer in einem aggregierten Durchlauf erfassen
        gift_sum_rows = conn.execute(
            f"""
            SELECT streamer_id, gift_name, coins, gift_count
            FROM (
                SELECT streamer_id, gift_name,
                       SUM(total_coins) AS coins,
                       SUM(repeat_count) AS gift_count,
                       ROW_NUMBER() OVER (
                           PARTITION BY streamer_id ORDER BY SUM(total_coins) DESC
                       ) AS rn
                FROM gift_events
                {where_sql}
                GROUP BY streamer_id, gift_name
            ) ranked
            WHERE rn = 1
            """,
            where_params_t,
        ).fetchall()

        top_gift_by_streamer: Dict[int, Dict[str, Any]] = {}
        for grow in gift_sum_rows:
            sid = grow["streamer_id"]
            if sid not in top_gift_by_streamer:
                top_gift_by_streamer[sid] = {
                    "gift_name": grow["gift_name"],
                    "coins": int(grow["coins"] or 0),
                    "count": int(grow["gift_count"] or 0),
                }

        # Batch 3: Top-Gifter pro Streamer in einem aggregierten Durchlauf erfassen
        gifter_sum_rows = conn.execute(
            f"""
            SELECT streamer_id, sender_username, coins
            FROM (
                SELECT streamer_id, sender_username,
                       SUM(total_coins) AS coins,
                       ROW_NUMBER() OVER (
                           PARTITION BY streamer_id ORDER BY SUM(total_coins) DESC
                       ) AS rn
                FROM gift_events
                {where_sql}
                GROUP BY streamer_id, sender_username
            ) ranked
            WHERE rn = 1
            """,
            where_params_t,
        ).fetchall()

        top_gifter_by_streamer: Dict[int, Dict[str, Any]] = {}
        for grow in gifter_sum_rows:
            sid = grow["streamer_id"]
            if sid not in top_gifter_by_streamer:
                top_gifter_by_streamer[sid] = {
                    "sender_username": grow["sender_username"],
                    # Nickname wird für die Übersicht nicht benötigt; die
                    # schlanke, index-only Query spart mehrere Sekunden.
                    "sender_nickname": grow["sender_username"],
                    "coins": int(grow["coins"] or 0),
                }

        streamers: List[Dict[str, Any]] = []
        totals = {
            "streamer_count": len(streamer_rows),
            "live_count": 0,
            "tracking_count": 0,
            "total_coins": 0,
            "usd_net": 0.0,
            "eur_net": 0.0,
            "usd_gross": 0.0,
            "eur_gross": 0.0,
            "usd_net_low": 0.0,
            "usd_net_high": 0.0,
            "eur_net_low": 0.0,
            "eur_net_high": 0.0,
            "total_gifts_sent": 0,
            "gift_events_count": 0,
        }

        for r in streamer_rows:
            d = dict(r)
            sid = int(d["id"])
            rev = revenue_by_streamer.get(sid, {})
            cnt = counts_by_streamer.get(sid, {})
            d["total_coins"] = int(rev.get("total_coins") or 0)
            d["usd_net"] = round_half_up(float(rev.get("usd_net_sum") or 0.0), 2)
            d["eur_net"] = round_half_up(float(rev.get("eur_net_sum") or 0.0), 2)
            d["usd_gross"] = round_half_up(float(rev.get("usd_gross_sum") or 0.0), 2)
            d["eur_gross"] = round_half_up(float(rev.get("eur_gross_sum") or 0.0), 2)
            d["usd_net_low"] = round_half_up(float(rev.get("usd_net_low_sum") or 0.0), 2)
            d["usd_net_high"] = round_half_up(float(rev.get("usd_net_high_sum") or 0.0), 2)
            d["eur_net_low"] = round_half_up(float(rev.get("eur_net_low_sum") or 0.0), 2)
            d["eur_net_high"] = round_half_up(float(rev.get("eur_net_high_sum") or 0.0), 2)
            d["gift_events_count"] = int(cnt.get("gift_events_count") or 0)
            d["total_gifts_sent"] = int(cnt.get("total_gifts_sent") or 0)
            d["unique_gifters"] = int(gifters_by_streamer.get(sid, 0))
            d["top_gift"] = top_gift_by_streamer.get(sid)
            d["top_gifter"] = top_gifter_by_streamer.get(sid)
            d["active_session"] = active_sess_by_streamer.get(sid)
            streamers.append(d)

        streamers.sort(key=lambda x: (-int(x.get("total_coins") or 0), str(x.get("username") or "")))

        for d in streamers:
            totals["live_count"] += int(bool(d["is_live"]))
            totals["tracking_count"] += int(bool(d["is_tracking"]))
            totals["total_coins"] += int(d["total_coins"] or 0)
            totals["usd_net"] = round_half_up(totals["usd_net"] + d["usd_net"], 2)
            totals["eur_net"] = round_half_up(totals["eur_net"] + d["eur_net"], 2)
            totals["usd_gross"] = round_half_up(totals["usd_gross"] + d["usd_gross"], 2)
            totals["eur_gross"] = round_half_up(totals["eur_gross"] + d["eur_gross"], 2)
            totals["usd_net_low"] = round_half_up(totals["usd_net_low"] + d.get("usd_net_low", 0.0), 2)
            totals["usd_net_high"] = round_half_up(totals["usd_net_high"] + d.get("usd_net_high", 0.0), 2)
            totals["eur_net_low"] = round_half_up(totals["eur_net_low"] + d.get("eur_net_low", 0.0), 2)
            totals["eur_net_high"] = round_half_up(totals["eur_net_high"] + d.get("eur_net_high", 0.0), 2)
            totals["total_gifts_sent"] += int(d["total_gifts_sent"] or 0)
            totals["gift_events_count"] += int(d["gift_events_count"] or 0)

        recent_scope, recent_scope_params = _scope_sql("g.streamer_id", scope_ids)
        recent_clauses = [recent_scope]
        recent_params: List[Any] = list(recent_scope_params)
        if cutoff:
            recent_clauses.append("g.created_at >= ?")
            recent_params.append(cutoff)
        recent_rows = conn.execute(
            f"""
            SELECT g.*, s.username AS streamer_username, s.display_name AS streamer_display_name
            FROM gift_events g FORCE INDEX (idx_gift_events_created)
            JOIN streamers s ON s.id = g.streamer_id
            WHERE {' AND '.join(recent_clauses)}
            ORDER BY g.created_at DESC, g.id DESC
            LIMIT 50
            """,
            tuple(recent_params),
        ).fetchall()

        recent_gifts = []
        for r in recent_rows:
            gd = dict(r)
            gd["usd_net"] = round_half_up(float(gd.get("usd_net") or 0.0), 2)
            gd["eur_net"] = round_half_up(float(gd.get("eur_net") or 0.0), 2)
            gd["usd_gross"] = round_half_up(float(gd.get("usd_gross") or 0.0), 2)
            gd["eur_gross"] = round_half_up(float(gd.get("eur_gross") or 0.0), 2)
            recent_gifts.append(gd)

    res = {
        "settings": mask_secret_settings(cfg),
        "period": period,
        "group_id": group_id,
        "selected_group": get_streamer_group(group_id) if group_id else None,
        "totals": totals,
        "streamers": streamers,
        "recent_gifts": recent_gifts,
        "telegram_users": list_telegram_users(),
    }
    with _overview_cache_lock:
        _overview_cache[cache_key] = (now, res)
    return res


def get_streamer_detail(streamer_id: int, period: str = "all") -> Optional[Dict[str, Any]]:
    cutoff = _get_period_cutoff(period)

    with get_db() as conn:
        streamer = conn.execute(
            "SELECT * FROM streamers WHERE id = ?", (streamer_id,)
        ).fetchone()
        if not streamer:
            return None

        s_dict = dict(streamer)
        cutoff_sql, cutoff_params = _cutoff_clause("created_at", cutoff)

        gift_breakdown = conn.execute(
            f"""
            SELECT
                MAX(gift_id) AS gift_id,
                gift_name,
                diamond_count,
                SUM(repeat_count) AS total_quantity,
                SUM(total_coins) AS total_coins,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum,
                COUNT(id) AS events_count
            FROM gift_events
            WHERE streamer_id = ?{cutoff_sql}
            GROUP BY gift_name, diamond_count
            ORDER BY total_coins DESC
            """,
            (streamer_id, *cutoff_params),
        ).fetchall()

        gifts_list = []
        total_coins = 0
        for g in gift_breakdown:
            gd = dict(g)
            c = int(gd["total_coins"] or 0)
            total_coins += c
            gd["usd_net"] = round_half_up(float(gd.pop("usd_net_sum", 0.0) or 0.0), 2)
            gd["eur_net"] = round_half_up(float(gd.pop("eur_net_sum", 0.0) or 0.0), 2)
            gd["usd_gross"] = round_half_up(float(gd.pop("usd_gross_sum", 0.0) or 0.0), 2)
            gd["eur_gross"] = round_half_up(float(gd.pop("eur_gross_sum", 0.0) or 0.0), 2)
            gd["usd_net_low"] = round_half_up(float(gd.pop("usd_net_low_sum", 0.0) or 0.0), 2)
            gd["usd_net_high"] = round_half_up(float(gd.pop("usd_net_high_sum", 0.0) or 0.0), 2)
            gd["eur_net_low"] = round_half_up(float(gd.pop("eur_net_low_sum", 0.0) or 0.0), 2)
            gd["eur_net_high"] = round_half_up(float(gd.pop("eur_net_high_sum", 0.0) or 0.0), 2)
            gifts_list.append(gd)

        top_gifters_rows = conn.execute(
            f"""
            SELECT
                sender_username,
                MAX(sender_nickname) AS sender_nickname,
                MAX(is_super_fan) AS is_super_fan,
                SUM(total_coins) AS total_coins,
                SUM(repeat_count) AS gifts_sent,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum,
                COUNT(id) AS transactions
            FROM gift_events
            WHERE streamer_id = ?{cutoff_sql}
            GROUP BY sender_username
            ORDER BY total_coins DESC
            LIMIT 15
            """,
            (streamer_id, *cutoff_params),
        ).fetchall()

        top_gifters = []
        for tg in top_gifters_rows:
            tgd = dict(tg)
            tgd["usd_net"] = round_half_up(float(tgd.pop("usd_net_sum", 0.0) or 0.0), 2)
            tgd["eur_net"] = round_half_up(float(tgd.pop("eur_net_sum", 0.0) or 0.0), 2)
            tgd["usd_net_low"] = round_half_up(float(tgd.pop("usd_net_low_sum", 0.0) or 0.0), 2)
            tgd["usd_net_high"] = round_half_up(float(tgd.pop("usd_net_high_sum", 0.0) or 0.0), 2)
            tgd["eur_net_low"] = round_half_up(float(tgd.pop("eur_net_low_sum", 0.0) or 0.0), 2)
            tgd["eur_net_high"] = round_half_up(float(tgd.pop("eur_net_high_sum", 0.0) or 0.0), 2)
            top_gifters.append(tgd)

        sessions_rows = conn.execute(
            """
            SELECT
                ss.*,
                COALESCE(SUM(g.total_coins), 0) AS session_coins,
                COALESCE(SUM(g.usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(g.eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(COALESCE(g.usd_net_low, g.usd_net)), 0) AS usd_net_low_sum,
                COALESCE(SUM(COALESCE(g.usd_net_high, g.usd_net)), 0) AS usd_net_high_sum,
                COALESCE(SUM(COALESCE(g.eur_net_low, g.eur_net)), 0) AS eur_net_low_sum,
                COALESCE(SUM(COALESCE(g.eur_net_high, g.eur_net)), 0) AS eur_net_high_sum,
                COUNT(g.id) AS gift_events
            FROM stream_sessions ss
            LEFT JOIN gift_events g ON g.session_id = ss.id
            WHERE ss.streamer_id = ?
            GROUP BY ss.id
            ORDER BY ss.id DESC
            LIMIT 20
            """,
            (streamer_id,),
        ).fetchall()

        sessions = []
        for sr in sessions_rows:
            sd = dict(sr)
            sd["usd_net"] = round_half_up(float(sd.pop("usd_net_sum", 0.0) or 0.0), 2)
            sd["eur_net"] = round_half_up(float(sd.pop("eur_net_sum", 0.0) or 0.0), 2)
            sd["usd_net_low"] = round_half_up(float(sd.pop("usd_net_low_sum", 0.0) or 0.0), 2)
            sd["usd_net_high"] = round_half_up(float(sd.pop("usd_net_high_sum", 0.0) or 0.0), 2)
            sd["eur_net_low"] = round_half_up(float(sd.pop("eur_net_low_sum", 0.0) or 0.0), 2)
            sd["eur_net_high"] = round_half_up(float(sd.pop("eur_net_high_sum", 0.0) or 0.0), 2)
            sessions.append(sd)

        recent_rows = conn.execute(
            f"""
            SELECT *
            FROM gift_events
            WHERE streamer_id = ?{cutoff_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT 50
            """,
            (streamer_id, *cutoff_params),
        ).fetchall()

        recent_events = []
        for r in recent_rows:
            rd = dict(r)
            rd["usd_net"] = round_half_up(float(rd.get("usd_net") or 0.0), 2)
            rd["eur_net"] = round_half_up(float(rd.get("eur_net") or 0.0), 2)
            rd["usd_gross"] = round_half_up(float(rd.get("usd_gross") or 0.0), 2)
            rd["eur_gross"] = round_half_up(float(rd.get("eur_gross") or 0.0), 2)
            recent_events.append(rd)

        usd_net = round_half_up(sum(float(g.get("usd_net") or 0.0) for g in gifts_list), 2)
        eur_net = round_half_up(sum(float(g.get("eur_net") or 0.0) for g in gifts_list), 2)
        usd_gross = round_half_up(sum(float(g.get("usd_gross") or 0.0) for g in gifts_list), 2)
        eur_gross = round_half_up(sum(float(g.get("eur_gross") or 0.0) for g in gifts_list), 2)

        return {
            "streamer": s_dict,
            "summary": {
                "total_coins": total_coins,
                "usd_net": usd_net,
                "eur_net": eur_net,
                "usd_gross": usd_gross,
                "eur_gross": eur_gross,
                "usd_net_low": round_half_up(sum(float(g.get("usd_net_low") or 0.0) for g in gifts_list), 2),
                "usd_net_high": round_half_up(sum(float(g.get("usd_net_high") or 0.0) for g in gifts_list), 2),
                "eur_net_low": round_half_up(sum(float(g.get("eur_net_low") or 0.0) for g in gifts_list), 2),
                "eur_net_high": round_half_up(sum(float(g.get("eur_net_high") or 0.0) for g in gifts_list), 2),
            },
            "gift_breakdown": gifts_list,
            "top_gifters": top_gifters,
            "sessions": sessions,
            "recent_events": recent_events,
        }


def get_analytics_data(
    streamer_id: Optional[int] = None,
    period: str = "all",
    group_id: Optional[int] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """
    Liefert detaillierte Analytics und aggregierte Kennzahlen für Charts:
    - Gesamt-KPIs (Netto/Brutto, Coins, Gifts, Unique Gifters, Averages)
    - Whale-Konzentrationsmetriken (Top 1, Top 3, Top 5 Spenderanteil)
    - Chronologischer Einnahmen-Verlauf (stündlich bei 24h/today, täglich bei 7d/30d/all)
    - Multi-Streamer-Timeline-Vergleich für Top-Streamer (wenn kein Einzelstreamer gewählt)
    - Tageszeit-Aktivitätsmuster (00:00 - 23:00 Uhr)
    - Top Geschenke Verteilung (Doughnut/Pie & Tabelle)
    - Top Spender & Supporter Ranking (Bar-Chart & Tabelle)
    - Streamer-Vergleich (Ranking & Einnahmenverteilung)
    - Stream-Sessions Historie mit berechneter Dauer und Hourly Run-Rate (Coins/h)

    D-10: Eine übergebene, ungültige `streamer_id` wird NICHT still als
    globaler Scope interpretiert, sondern mit typisiertem Fehler abgelehnt
    (InvalidStreamerIdError / StreamerNotFoundError). Die formale Prüfung
    läuft vor der Cache-Key-Bildung; die Existenz-Prüfung läuft in derselben
    Connection wie die Aggregation (Cache-Hits bleiben ohne DB-Zugriff, und
    ungültige IDs werden nie in den Cache geschrieben).
    """
    from shared.db.errors import InvalidStreamerIdError, StreamerNotFoundError

    # D-10: formale Validierung vor der Cache-Key-Bildung (ohne DB-Zugriff).
    if streamer_id is not None:
        try:
            streamer_id = int(streamer_id)
        except (TypeError, ValueError) as exc:
            raise InvalidStreamerIdError(f"Ungültige streamer_id: {streamer_id!r}") from exc
        if streamer_id <= 0:
            raise InvalidStreamerIdError(f"Ungültige streamer_id: {streamer_id!r}")

    cache_key = (
        f"s{int(streamer_id) if streamer_id else 0}:"
        f"{period}:"
        f"g{int(group_id) if group_id else 0}"
    )
    cache_ttl = _ANALYTICS_CACHE_TTL.get(period, 60.0)
    if not force_refresh:
        stale_value: Optional[Dict[str, Any]] = None
        with _analytics_cache_lock:
            cached = _analytics_cache.get(cache_key)
            if cached:
                age = time.monotonic() - cached[0]
                if age < cache_ttl:
                    return copy.deepcopy(cached[1])
                if (
                    config.analytics_swr_enabled
                    and age < config.analytics_stale_ttl_seconds
                ):
                    stale_value = copy.deepcopy(cached[1])
        if stale_value is not None:
            _schedule_analytics_refresh(cache_key, streamer_id, period, group_id)
            return stale_value

        redis_value = _redis_analytics_get(cache_key)
        if redis_value is not None:
            with _analytics_cache_lock:
                _analytics_cache[cache_key] = (
                    time.monotonic(),
                    copy.deepcopy(redis_value),
                )
            return redis_value

    cutoff = _get_period_cutoff(period)
    cutoff_sql, cutoff_params = _cutoff_clause("created_at", cutoff)

    with get_db() as conn:
        # 1. Streamer-Details, falls ein spezifischer Streamer gewählt wurde.
        # D-10: Existenz wird hier (Cache-Miss-Pfad) geprüft und bei unbekannter
        # ID mit typisiertem Fehler abgebrochen – kein stiller Global-Fallback.
        selected_streamer: Optional[Dict[str, Any]] = None
        if streamer_id is not None:
            s_row = conn.execute(
                "SELECT * FROM streamers WHERE id = ?", (streamer_id,)
            ).fetchone()
            if not s_row:
                raise StreamerNotFoundError(f"Streamer mit id={streamer_id} nicht gefunden.")
            selected_streamer = dict(s_row)

        scope_ids = _scope_streamer_ids(streamer_id, group_id)
        gift_scope, gift_scope_params = _scope_sql("streamer_id", scope_ids)
        session_scope, session_scope_params = _scope_sql("ss.streamer_id", scope_ids)

        # Rollups werden nur für bucket-exakte Zeiträume genutzt (F-03):
        # 'all' (kein Cutoff) und 'today' (Mitternacht). 24h/7d/30d sind exakte
        # rollierende Fenster und laufen immer über die Rohdaten, damit Raw- und
        # Rollup-Pfad dieselbe Perioden-Semantik haben.
        use_rollups = _rollups_ready() and period in ("today", "all")
        day_cutoff = cutoff[:10] if cutoff else None
        rollup_where = gift_scope
        rollup_params = list(gift_scope_params)
        if day_cutoff:
            rollup_where += " AND day >= ?"
            rollup_params.append(day_cutoff)
        hourly_where = gift_scope
        hourly_params = list(gift_scope_params)
        if cutoff:
            hourly_where += " AND hour_start >= ?"
            hourly_params.append(cutoff)

        # 2. Aggregierte Gesamt-Metriken im gewählten Zeitraum & Scope
        if use_rollups:
            agg_row = conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(total_coins), 0) AS total_coins,
                    COALESCE(SUM(total_gifts_sent), 0) AS total_gifts_sent,
                    COALESCE(SUM(events_count), 0) AS gift_events_count,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                    COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                    COALESCE(SUM(usd_net_low), 0) AS usd_net_low_sum,
                    COALESCE(SUM(usd_net_high), 0) AS usd_net_high_sum,
                    COALESCE(SUM(eur_net_low), 0) AS eur_net_low_sum,
                    COALESCE(SUM(eur_net_high), 0) AS eur_net_high_sum
                FROM gift_hourly
                WHERE {hourly_where}
                """,
                tuple(hourly_params),
            ).fetchone()
            agg_row = dict(agg_row)
            unique_gifters_value: Optional[int] = None
            if scope_ids is None:
                stats_row = conn.execute(
                    "SELECT unique_gifters FROM gift_period_stats WHERE period = ?",
                    (period,),
                ).fetchone()
                if stats_row is not None:
                    unique_gifters_value = int(stats_row["unique_gifters"] or 0)
            if unique_gifters_value is None:
                gifters_row = conn.execute(
                    f"""
                    SELECT COUNT(DISTINCT sender_username) AS unique_gifters
                    FROM gift_daily_sender
                    WHERE {rollup_where}
                    """,
                    tuple(rollup_params),
                ).fetchone()
                unique_gifters_value = int(gifters_row["unique_gifters"] or 0)
            agg_row["unique_gifters"] = unique_gifters_value
        else:
            agg_row = conn.execute(
            f"""
            SELECT
                COALESCE(SUM(total_coins), 0) AS total_coins,
                COALESCE(SUM(repeat_count), 0) AS total_gifts_sent,
                COUNT(id) AS gift_events_count,
                COUNT(DISTINCT sender_username) AS unique_gifters,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum
            FROM gift_events
            WHERE {gift_scope}
              AND (? IS NULL OR created_at >= ?)
            """,
            tuple(gift_scope_params) + (cutoff, cutoff),
        ).fetchone()

        total_coins = int(agg_row["total_coins"] or 0)
        total_gifts = int(agg_row["total_gifts_sent"] or 0)
        gift_events_cnt = int(agg_row["gift_events_count"] or 0)
        unique_gifters = int(agg_row["unique_gifters"] or 0)

        usd_net = round_half_up(float(agg_row["usd_net_sum"] or 0.0), 2)
        eur_net = round_half_up(float(agg_row["eur_net_sum"] or 0.0), 2)
        usd_gross = round_half_up(float(agg_row["usd_gross_sum"] or 0.0), 2)
        eur_gross = round_half_up(float(agg_row["eur_gross_sum"] or 0.0), 2)
        usd_net_low = round_half_up(float(agg_row["usd_net_low_sum"] or 0.0), 2)
        usd_net_high = round_half_up(float(agg_row["usd_net_high_sum"] or 0.0), 2)
        eur_net_low = round_half_up(float(agg_row["eur_net_low_sum"] or 0.0), 2)
        eur_net_high = round_half_up(float(agg_row["eur_net_high_sum"] or 0.0), 2)

        avg_coins_per_gift = round(total_coins / total_gifts, 1) if total_gifts > 0 else 0.0
        avg_coins_per_gifter = round(total_coins / unique_gifters, 1) if unique_gifters > 0 else 0.0
        avg_eur_per_gifter = round_half_up(eur_net / unique_gifters, 2) if unique_gifters > 0 else 0.0

        # 3. Top Spender & Supporter-Ranking sowie Whale-Konzentration
        if use_rollups:
            top_gifters_rows = []
            if scope_ids is None:
                top_gifters_rows = conn.execute(
                    """
                    SELECT
                        sender_username,
                        events_count AS transactions,
                        gifts_sent,
                        total_coins,
                        usd_net AS usd_net_sum,
                        eur_net AS eur_net_sum,
                        usd_net_low AS usd_net_low_sum,
                        usd_net_high AS usd_net_high_sum,
                        eur_net_low AS eur_net_low_sum,
                        eur_net_high AS eur_net_high_sum,
                        sender_nickname,
                        is_super_fan
                    FROM gift_sender_top
                    WHERE period = ?
                    ORDER BY total_coins DESC
                    LIMIT 25
                    """,
                    (period,),
                ).fetchall()
            if not top_gifters_rows:
                top_gifters_rows = conn.execute(
                    f"""
                    SELECT
                        sender_username,
                        SUM(total_coins) AS total_coins,
                        SUM(gifts_sent) AS gifts_sent,
                        COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                        COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                        COALESCE(SUM(usd_net_low), 0) AS usd_net_low_sum,
                        COALESCE(SUM(usd_net_high), 0) AS usd_net_high_sum,
                        COALESCE(SUM(eur_net_low), 0) AS eur_net_low_sum,
                        COALESCE(SUM(eur_net_high), 0) AS eur_net_high_sum,
                        SUM(events_count) AS transactions
                    FROM gift_daily_sender
                    WHERE {rollup_where}
                    GROUP BY sender_username
                    ORDER BY total_coins DESC
                    LIMIT 25
                    """,
                    tuple(rollup_params),
                ).fetchall()
                names = [str(r["sender_username"]) for r in top_gifters_rows]
                if names:
                    placeholders = ",".join("?" for _ in names)
                    detail_rows = conn.execute(
                        f"""
                        SELECT sender_username,
                               MAX(sender_nickname) AS sender_nickname,
                               MAX(is_super_fan) AS is_super_fan
                        FROM gift_daily_sender
                        WHERE sender_username IN ({placeholders}) AND {rollup_where}
                        GROUP BY sender_username
                        """,
                        tuple(names) + tuple(rollup_params),
                    ).fetchall()
                    details = {str(d["sender_username"]): dict(d) for d in detail_rows}
                    top_gifters_rows = [
                        {**dict(r), **details.get(str(r["sender_username"]), {})}
                        for r in top_gifters_rows
                    ]
        else:
            top_gifters_rows = conn.execute(
                f"""
                SELECT
                    sender_username,
                    SUM(total_coins) AS total_coins,
                    SUM(repeat_count) AS gifts_sent,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                    COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                    COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                    COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum,
                    COUNT(id) AS transactions
                FROM gift_events
                WHERE {gift_scope}
                  AND (? IS NULL OR created_at >= ?)
                GROUP BY sender_username
                ORDER BY total_coins DESC
                LIMIT 25
                """,
                tuple(gift_scope_params) + (cutoff, cutoff),
            ).fetchall()

        top_gifter_details: Dict[str, Dict[str, Any]] = {}
        if not use_rollups and top_gifters_rows:
            names = [str(r["sender_username"]) for r in top_gifters_rows]
            placeholders = ",".join("?" for _ in names)
            detail_rows = conn.execute(
                f"""
                SELECT sender_username,
                       MAX(sender_nickname) AS sender_nickname,
                       MAX(is_super_fan) AS is_super_fan
                FROM gift_events
                WHERE sender_username IN ({placeholders})
                  AND {gift_scope}
                GROUP BY sender_username
                """,
                tuple(names) + tuple(gift_scope_params),
            ).fetchall()
            top_gifter_details = {str(r["sender_username"]): dict(r) for r in detail_rows}

        top_gifters = []
        top1_coins = 0
        top3_coins = 0
        top5_coins = 0
        for idx, tg in enumerate(top_gifters_rows):
            c = int(tg["total_coins"] or 0)
            u_net = round_half_up(float(tg["usd_net_sum"] or 0.0), 2)
            e_net = round_half_up(float(tg["eur_net_sum"] or 0.0), 2)
            pct = round((c / total_coins * 100), 1) if total_coins > 0 else 0.0
            if idx == 0:
                top1_coins += c
            if idx < 3:
                top3_coins += c
            if idx < 5:
                top5_coins += c
            detail = top_gifter_details.get(str(tg["sender_username"]), {})
            top_gifters.append({
                "rank": idx + 1,
                "sender_username": tg["sender_username"],
                "sender_nickname": detail.get("sender_nickname") or tg["sender_username"],
                "is_super_fan": bool(detail.get("is_super_fan")),
                "total_coins": c,
                "usd_net": u_net,
                "eur_net": e_net,
                "gifts_sent": int(tg["gifts_sent"] or 0),
                "transactions": int(tg["transactions"] or 0),
                "pct_of_total": pct,
            })

        whale_share_top1 = round((top1_coins / total_coins * 100), 1) if total_coins > 0 else 0.0
        whale_share_top3 = round((top3_coins / total_coins * 100), 1) if total_coins > 0 else 0.0
        whale_share_top5 = round((top5_coins / total_coins * 100), 1) if total_coins > 0 else 0.0

        # 4. Top Geschenke-Aufschlüsselung
        if use_rollups:
            top_gifts_rows = conn.execute(
                f"""
                SELECT
                    MAX(gift_id) AS gift_id,
                    gift_name,
                    diamond_count,
                    SUM(gifts_sent) AS total_quantity,
                    SUM(total_coins) AS total_coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(usd_net_low), 0) AS usd_net_low_sum,
                    COALESCE(SUM(usd_net_high), 0) AS usd_net_high_sum,
                    COALESCE(SUM(eur_net_low), 0) AS eur_net_low_sum,
                    COALESCE(SUM(eur_net_high), 0) AS eur_net_high_sum,
                    SUM(events_count) AS events_count
                FROM gift_daily_gift
                WHERE {rollup_where}
                GROUP BY gift_name, diamond_count
                ORDER BY total_coins DESC
                LIMIT 20
                """,
                tuple(rollup_params),
            ).fetchall()
        else:
            top_gifts_rows = conn.execute(
                f"""
                SELECT
                    MAX(gift_id) AS gift_id,
                    gift_name,
                    diamond_count,
                    SUM(repeat_count) AS total_quantity,
                    SUM(total_coins) AS total_coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                    COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                    COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                    COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum,
                    COUNT(id) AS events_count
                FROM gift_events
                WHERE {gift_scope}
                  AND (? IS NULL OR created_at >= ?)
                GROUP BY gift_name, diamond_count
                ORDER BY total_coins DESC
                LIMIT 20
                """,
                tuple(gift_scope_params) + (cutoff, cutoff),
            ).fetchall()

        top_gifts = []
        for g in top_gifts_rows:
            c = int(g["total_coins"] or 0)
            u_net = round_half_up(float(g["usd_net_sum"] or 0.0), 2)
            e_net = round_half_up(float(g["eur_net_sum"] or 0.0), 2)
            pct = round((c / total_coins * 100), 1) if total_coins > 0 else 0.0
            top_gifts.append({
                "gift_id": g["gift_id"],
                "gift_name": g["gift_name"],
                "diamond_count": int(g["diamond_count"] or 0),
                "total_quantity": int(g["total_quantity"] or 0),
                "total_coins": c,
                "usd_net": u_net,
                "eur_net": e_net,
                "events_count": int(g["events_count"] or 0),
                "pct_of_total": pct,
            })

        # 5. Tageszeit-Aktivitätsmuster (00:00 - 23:00 Uhr)
        if use_rollups:
            tod_rows = conn.execute(
                f"""
                SELECT
                    HOUR(hour_start) AS hour_of_day,
                    SUM(total_coins) AS coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    SUM(events_count) AS events_count
                FROM gift_hourly
                WHERE {hourly_where}
                GROUP BY HOUR(hour_start)
                ORDER BY hour_of_day ASC
                """,
                tuple(hourly_params),
            ).fetchall()
        else:
            tod_rows = conn.execute(
                f"""
                SELECT
                    CAST(SUBSTR(created_at, 12, 2) AS INTEGER) AS hour_of_day,
                    SUM(total_coins) AS coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COUNT(id) AS events_count
                FROM gift_events
                WHERE {gift_scope}
                  AND (? IS NULL OR created_at >= ?)
                GROUP BY CAST(SUBSTR(created_at, 12, 2) AS INTEGER)
                ORDER BY hour_of_day ASC
                """,
                tuple(gift_scope_params) + (cutoff, cutoff),
            ).fetchall()

        tod_map = {
            int(r["hour_of_day"]): (
                int(r["coins"] or 0),
                int(r["events_count"] or 0),
                float(r["usd_net_sum"] or 0.0),
                float(r["eur_net_sum"] or 0.0),
            )
            for r in tod_rows
        }
        time_of_day = []
        for h in range(24):
            c, ev, u_net, e_net = tod_map.get(h, (0, 0, 0.0, 0.0))
            time_of_day.append({
                "hour": h,
                "label": f"{h:02d}:00",
                "coins": c,
                "eur_net": round_half_up(e_net, 2),
                "usd_net": round_half_up(u_net, 2),
                "events_count": ev,
            })

        # 6. Chronologischer Einnahmen-Verlauf (Timeline)
        is_hourly = period in ("24h", "today")
        substr_len = 13 if is_hourly else 10
        bucket_expr = (
            f"SUBSTR(created_at, 1, {substr_len})" if is_hourly else "DATE(created_at)"
        )

        if use_rollups:
            timeline_rows = conn.execute(
                f"""
                SELECT
                    DATE(hour_start) AS bucket,
                    COALESCE(SUM(total_coins), 0) AS coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                    COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                    COALESCE(SUM(usd_net_low), 0) AS usd_net_low_sum,
                    COALESCE(SUM(usd_net_high), 0) AS usd_net_high_sum,
                    COALESCE(SUM(eur_net_low), 0) AS eur_net_low_sum,
                    COALESCE(SUM(eur_net_high), 0) AS eur_net_high_sum,
                    SUM(events_count) AS events_count
                FROM gift_hourly
                WHERE {hourly_where}
                GROUP BY DATE(hour_start)
                ORDER BY bucket ASC
                """,
                tuple(hourly_params),
            ).fetchall()
            bucket_gifters = {
                str(r["bucket"]): int(r["unique_gifters"] or 0)
                for r in conn.execute(
                    f"""
                    SELECT day AS bucket, COUNT(DISTINCT sender_username) AS unique_gifters
                    FROM gift_daily_sender
                    WHERE {rollup_where}
                    GROUP BY day
                    """,
                    tuple(rollup_params),
                ).fetchall()
            }
            timeline_rows = [
                {**dict(r), "unique_gifters": bucket_gifters.get(str(r["bucket"]), 0)}
                for r in timeline_rows
            ]
        else:
            timeline_rows = conn.execute(
                f"""
                SELECT
                    {bucket_expr} AS bucket,
                    COALESCE(SUM(total_coins), 0) AS coins,
                    COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                    COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                    COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                    COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                    COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                    COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum,
                    COUNT(id) AS events_count,
                    COUNT(DISTINCT sender_username) AS unique_gifters
                FROM gift_events
                WHERE {gift_scope}
                  AND (? IS NULL OR created_at >= ?)
                GROUP BY {bucket_expr}
                ORDER BY bucket ASC
                """,
                tuple(gift_scope_params) + (cutoff, cutoff),
            ).fetchall()

        timeline = []
        for tr in timeline_rows:
            b = str(tr["bucket"])
            c = int(tr["coins"] or 0)
            u_net = round_half_up(float(tr["usd_net_sum"] or 0.0), 2)
            e_net = round_half_up(float(tr["eur_net_sum"] or 0.0), 2)
            u_gross = round_half_up(float(tr["usd_gross_sum"] or 0.0), 2)
            e_gross = round_half_up(float(tr["eur_gross_sum"] or 0.0), 2)
            ev = int(tr["events_count"] or 0)
            ug = int(tr["unique_gifters"] or 0)
            avg_coins = round(c / ev, 1) if ev > 0 else 0.0
            avg_eur = round_half_up(e_net / ug, 2) if ug > 0 else 0.0

            if is_hourly:
                parts = b.replace("T", " ").split(" ")
                time_part = f"{parts[1]}:00" if len(parts) > 1 else b
                label = time_part if period == "today" else f"{parts[0][5:]} {time_part}"
            else:
                label = f"{b[8:10]}.{b[5:7]}." if len(b) >= 10 else b

            timeline.append({
                "bucket": b,
                "label": label,
                "coins": c,
                "eur_net": e_net,
                "usd_net": u_net,
                "eur_gross": e_gross,
                "usd_gross": u_gross,
                "events_count": ev,
                "unique_gifters": ug,
                "avg_coins_per_gift": avg_coins,
                "avg_eur_per_gifter": avg_eur,
            })

        # 7. Streamer Ranking & Vergleich: gift_events zuerst pro Streamer
        # aggregieren (ein Scan) und erst danach auf die schlanke
        # streamers-Tabelle joinen. Der frühere LEFT JOIN + GROUP BY s.id war
        # mit ~1 s der teuerste Einzelquery.
        ranking_scope, ranking_scope_params = _scope_sql("s.id", scope_ids)
        if use_rollups:
            streamer_ranking_rows = conn.execute(
                f"""
                SELECT
                    s.id,
                    s.username,
                    s.display_name,
                    s.avatar_url,
                    s.follower_count,
                    s.current_viewers,
                    s.is_live,
                    s.is_tracking,
                    COALESCE(a.total_coins, 0) AS total_coins,
                    COALESCE(a.gift_events_count, 0) AS gift_events_count,
                    COALESCE(a.total_gifts_sent, 0) AS total_gifts_sent,
                    COALESCE(u.unique_gifters, 0) AS unique_gifters,
                    COALESCE(a.usd_net_sum, 0) AS usd_net_sum,
                    COALESCE(a.eur_net_sum, 0) AS eur_net_sum,
                    COALESCE(a.usd_net_low_sum, 0) AS usd_net_low_sum,
                    COALESCE(a.usd_net_high_sum, 0) AS usd_net_high_sum,
                    COALESCE(a.eur_net_low_sum, 0) AS eur_net_low_sum,
                    COALESCE(a.eur_net_high_sum, 0) AS eur_net_high_sum
                FROM streamers s
                LEFT JOIN (
                    SELECT
                        streamer_id,
                        SUM(total_coins) AS total_coins,
                        SUM(events_count) AS gift_events_count,
                        SUM(total_gifts_sent) AS total_gifts_sent,
                        SUM(usd_net) AS usd_net_sum,
                        SUM(eur_net) AS eur_net_sum,
                        SUM(usd_net_low) AS usd_net_low_sum,
                        SUM(usd_net_high) AS usd_net_high_sum,
                        SUM(eur_net_low) AS eur_net_low_sum,
                        SUM(eur_net_high) AS eur_net_high_sum
                    FROM gift_hourly
                    WHERE {hourly_where}
                    GROUP BY streamer_id
                ) a ON a.streamer_id = s.id
                LEFT JOIN (
                    SELECT streamer_id, COUNT(DISTINCT sender_username) AS unique_gifters
                    FROM gift_daily_sender
                    WHERE {rollup_where}
                    GROUP BY streamer_id
                ) u ON u.streamer_id = s.id
                WHERE {ranking_scope}
                ORDER BY total_coins DESC, s.username ASC
                """,
                tuple(hourly_params) + tuple(rollup_params) + tuple(ranking_scope_params),
            ).fetchall()
        else:
            ranking_agg_where: List[str] = []
            ranking_agg_params: List[Any] = []
            if cutoff:
                ranking_agg_where.append("created_at >= ?")
                ranking_agg_params.append(cutoff)
            if scope_ids is not None:
                ranking_agg_where.append(gift_scope)
                ranking_agg_params.extend(gift_scope_params)
            ranking_agg_sql = (
                "WHERE " + " AND ".join(ranking_agg_where) if ranking_agg_where else ""
            )
            streamer_ranking_rows = conn.execute(
                f"""
                SELECT
                    s.id,
                    s.username,
                    s.display_name,
                    s.avatar_url,
                    s.follower_count,
                    s.current_viewers,
                    s.is_live,
                    s.is_tracking,
                    COALESCE(a.total_coins, 0) AS total_coins,
                    COALESCE(a.gift_events_count, 0) AS gift_events_count,
                    COALESCE(a.total_gifts_sent, 0) AS total_gifts_sent,
                    COALESCE(a.unique_gifters, 0) AS unique_gifters,
                    COALESCE(a.usd_net_sum, 0) AS usd_net_sum,
                    COALESCE(a.eur_net_sum, 0) AS eur_net_sum,
                    COALESCE(a.usd_net_low_sum, 0) AS usd_net_low_sum,
                    COALESCE(a.usd_net_high_sum, 0) AS usd_net_high_sum,
                    COALESCE(a.eur_net_low_sum, 0) AS eur_net_low_sum,
                    COALESCE(a.eur_net_high_sum, 0) AS eur_net_high_sum
                FROM streamers s
                LEFT JOIN (
                    SELECT
                        streamer_id,
                        SUM(total_coins) AS total_coins,
                        COUNT(id) AS gift_events_count,
                        SUM(repeat_count) AS total_gifts_sent,
                        COUNT(DISTINCT sender_username) AS unique_gifters,
                        SUM(usd_net) AS usd_net_sum,
                        SUM(eur_net) AS eur_net_sum,
                        SUM(COALESCE(usd_net_low, usd_net)) AS usd_net_low_sum,
                        SUM(COALESCE(usd_net_high, usd_net)) AS usd_net_high_sum,
                        SUM(COALESCE(eur_net_low, eur_net)) AS eur_net_low_sum,
                        SUM(COALESCE(eur_net_high, eur_net)) AS eur_net_high_sum
                    FROM gift_events
                    {ranking_agg_sql}
                    GROUP BY streamer_id
                ) a ON a.streamer_id = s.id
                WHERE {ranking_scope}
                ORDER BY total_coins DESC, s.username ASC
                """,
                tuple(ranking_agg_params) + tuple(ranking_scope_params),
            ).fetchall()

        # 7b. Gesamte Stream-Dauer im Scope & Zeitraum (ohne LIMIT 25)
        session_cutoff_sql, session_cutoff_params = _cutoff_clause("ss.started_at", cutoff)
        if timeline:
            bucket_session_rows = conn.execute(
                f"""
                SELECT
                    ss.started_at,
                    COALESCE(
                        ss.ended_at,
                        CASE WHEN ss.status = 'active' THEN NOW() ELSE ss.started_at END
                    ) AS effective_end
                FROM stream_sessions ss
                WHERE {session_scope}{session_cutoff_sql}
                """,
                tuple(session_scope_params) + tuple(session_cutoff_params),
            ).fetchall()
            _compute_bucket_stream_minutes(timeline, bucket_session_rows, is_hourly)
        duration_rows = conn.execute(
            f"""
            SELECT
                ss.streamer_id,
                COUNT(*) AS sessions_count,
                COALESCE(
                    SUM(
                        GREATEST(
                            60,
                            TIMESTAMPDIFF(
                                SECOND,
                                ss.started_at,
                                COALESCE(
                                    ss.ended_at,
                                    CASE WHEN ss.status = 'active' THEN NOW() ELSE ss.started_at END
                                )
                            )
                        )
                    ),
                    0
                ) AS total_seconds
            FROM stream_sessions ss
            WHERE {session_scope}{session_cutoff_sql}
            GROUP BY ss.streamer_id
            """,
            tuple(session_scope_params) + tuple(session_cutoff_params),
        ).fetchall()
        streamer_minutes_map: Dict[int, int] = {}
        streamer_sessions_map: Dict[int, int] = {}
        for dr in duration_rows:
            sid_key = int(dr["streamer_id"])
            mins = max(0, int(round(float(dr["total_seconds"] or 0) / 60.0)))
            streamer_minutes_map[sid_key] = mins
            streamer_sessions_map[sid_key] = int(dr["sessions_count"] or 0)

        # 7c. Chat-Aktivität & Super-Fan-Anteil im Zeitraum (Part A Metriken)
        chat_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS chat_messages_count,
                COUNT(DISTINCT username) AS active_chatters
            FROM chat_messages
            WHERE {gift_scope}{cutoff_sql}
            """,
            tuple(gift_scope_params) + tuple(cutoff_params),
        ).fetchone()
        chat_messages_count = int(chat_row["chat_messages_count"] or 0) if chat_row else 0
        active_chatters = int(chat_row["active_chatters"] or 0) if chat_row else 0

        sf_row = conn.execute(
            f"""
            SELECT COALESCE(SUM(total_coins), 0) AS super_fan_coins
            FROM gift_events
            WHERE {gift_scope}{cutoff_sql} AND is_super_fan = 1
            """,
            tuple(gift_scope_params) + tuple(cutoff_params),
        ).fetchone()
        super_fan_coins = int(sf_row["super_fan_coins"] or 0) if sf_row else 0

        streamers_ranking: List[Dict[str, Any]] = []
        top_streamer_ids: List[int] = []
        for sr in streamer_ranking_rows:
            c = int(sr["total_coins"] or 0)
            u_net = round_half_up(float(sr["usd_net_sum"] or 0.0), 2)
            e_net = round_half_up(float(sr["eur_net_sum"] or 0.0), 2)
            pct = round((c / total_coins * 100), 1) if (total_coins > 0 and not streamer_id) else (100.0 if c > 0 else 0.0)
            sid_val = int(sr["id"])
            s_mins = streamer_minutes_map.get(sid_val, 0)
            s_hours = s_mins / 60.0 if s_mins > 0 else 0.0
            streamers_ranking.append({
                "id": sr["id"],
                "username": sr["username"],
                "display_name": sr["display_name"] or sr["username"],
                "avatar_url": sr["avatar_url"] or "",
                "follower_count": int(sr["follower_count"] or 0),
                "current_viewers": int(sr["current_viewers"] or 0),
                "is_live": bool(sr["is_live"]),
                "is_tracking": bool(sr["is_tracking"]),
                "total_coins": c,
                "eur_net": e_net,
                "usd_net": u_net,
                "gift_events_count": int(sr["gift_events_count"] or 0),
                "total_gifts_sent": int(sr["total_gifts_sent"] or 0),
                "unique_gifters": int(sr["unique_gifters"] or 0),
                "pct_of_total": pct,
                "stream_minutes": s_mins,
                "sessions_count": streamer_sessions_map.get(sid_val, 0),
                "eur_per_hour": round_half_up(e_net / s_hours, 2) if s_hours > 0 else 0.0,
                "usd_per_hour": round_half_up(u_net / s_hours, 2) if s_hours > 0 else 0.0,
                "coins_per_hour": round(c / s_hours) if s_hours > 0 else 0,
            })
            if c > 0 and len(top_streamer_ids) < 5:
                top_streamer_ids.append(sr["id"])

        # 8. Multi-Streamer-Timeline-Vergleich für die Top 5 Streamer (wenn Gesamtansicht)
        multi_streamer_datasets = []
        if not streamer_id and top_streamer_ids and timeline:
            buckets = [t["bucket"] for t in timeline]
            for sid in top_streamer_ids:
                s_meta = next((s for s in streamers_ranking if s["id"] == sid), None)
                if not s_meta:
                    continue
                if use_rollups:
                    s_rows = conn.execute(
                        f"""
                        SELECT
                            DATE(hour_start) AS bucket,
                            COALESCE(SUM(total_coins), 0) AS coins
                        FROM gift_hourly
                        WHERE streamer_id = ?{" AND hour_start >= ?" if cutoff else ""}
                        GROUP BY DATE(hour_start)
                        """,
                        (sid, *([cutoff] if cutoff else [])),
                    ).fetchall()
                else:
                    s_rows = conn.execute(
                        f"""
                        SELECT
                            {bucket_expr} AS bucket,
                            COALESCE(SUM(total_coins), 0) AS coins
                        FROM gift_events
                        WHERE streamer_id = ?{cutoff_sql}
                        GROUP BY {bucket_expr}
                        """,
                        (sid, *cutoff_params),
                    ).fetchall()
                s_map = {str(r["bucket"]): int(r["coins"] or 0) for r in s_rows}
                series_data = [s_map.get(str(b), 0) for b in buckets]
                multi_streamer_datasets.append({
                    "streamer_id": sid,
                    "username": s_meta["username"],
                    "display_name": s_meta["display_name"],
                    "data": series_data,
                })

        # 9. Aufgezeichnete Sessions & Hourly Run-Rates
        if use_rollups:
            sessions_rows = conn.execute(
                f"""
                SELECT
                    ss.*,
                    s.username AS streamer_username,
                    s.display_name AS streamer_display_name,
                    COALESCE(gs.total_coins, 0) AS session_coins,
                    COALESCE(gs.usd_net, 0) AS usd_net_sum,
                    COALESCE(gs.eur_net, 0) AS eur_net_sum,
                    COALESCE(gs.usd_net_low, 0) AS usd_net_low_sum,
                    COALESCE(gs.usd_net_high, 0) AS usd_net_high_sum,
                    COALESCE(gs.eur_net_low, 0) AS eur_net_low_sum,
                    COALESCE(gs.eur_net_high, 0) AS eur_net_high_sum,
                    COALESCE(gs.events_count, 0) AS session_gifts
                FROM stream_sessions ss
                JOIN streamers s ON s.id = ss.streamer_id
                LEFT JOIN gift_session gs ON gs.session_id = ss.id
                WHERE {session_scope}{session_cutoff_sql}
                ORDER BY ss.started_at DESC, ss.id DESC
                LIMIT 25
                """,
                tuple(session_scope_params) + tuple(session_cutoff_params),
            ).fetchall()
        else:
            sessions_rows = conn.execute(
                f"""
                SELECT
                    ss.*,
                    s.username AS streamer_username,
                    s.display_name AS streamer_display_name,
                    COALESCE(SUM(g.total_coins), 0) AS session_coins,
                    COALESCE(SUM(g.usd_net), 0) AS usd_net_sum,
                    COALESCE(SUM(g.eur_net), 0) AS eur_net_sum,
                    COALESCE(SUM(COALESCE(g.usd_net_low, g.usd_net)), 0) AS usd_net_low_sum,
                    COALESCE(SUM(COALESCE(g.usd_net_high, g.usd_net)), 0) AS usd_net_high_sum,
                    COALESCE(SUM(COALESCE(g.eur_net_low, g.eur_net)), 0) AS eur_net_low_sum,
                    COALESCE(SUM(COALESCE(g.eur_net_high, g.eur_net)), 0) AS eur_net_high_sum,
                    COUNT(g.id) AS session_gifts
                FROM stream_sessions ss
                JOIN streamers s ON s.id = ss.streamer_id
                LEFT JOIN gift_events g ON g.session_id = ss.id
                WHERE {session_scope}{session_cutoff_sql}
                GROUP BY ss.id
                ORDER BY ss.started_at DESC, ss.id DESC
                LIMIT 25
                """,
                tuple(session_scope_params) + tuple(session_cutoff_params),
            ).fetchall()

        now_dt = datetime.now()
        sessions = []
        for sr in sessions_rows:
            c = int(sr["session_coins"] or 0)
            u_net = round_half_up(float(sr["usd_net_sum"] or 0.0), 2)
            e_net = round_half_up(float(sr["eur_net_sum"] or 0.0), 2)

            start_val = sr["started_at"]
            end_val = sr["ended_at"]
            duration_mins = 0
            try:
                s_dt = start_val if isinstance(start_val, datetime) else datetime.fromisoformat(str(start_val))
                if end_val:
                    e_dt = end_val if isinstance(end_val, datetime) else datetime.fromisoformat(str(end_val))
                else:
                    e_dt = now_dt if sr["status"] == "active" else s_dt
                duration_mins = max(1, int(round((e_dt - s_dt).total_seconds() / 60)))
            except Exception:
                duration_mins = 0

            hours = duration_mins / 60.0 if duration_mins > 0 else 0.0
            coins_per_hour = round(c / hours) if hours > 0 else c
            eur_per_hour = round_half_up(e_net / hours, 2) if hours > 0 else 0.0
            usd_per_hour = round_half_up(u_net / hours, 2) if hours > 0 else 0.0

            sessions.append({
                "id": sr["id"],
                "streamer_id": sr["streamer_id"],
                "streamer_username": sr["streamer_username"],
                "streamer_display_name": sr["streamer_display_name"] or sr["streamer_username"],
                "room_id": sr["room_id"],
                "title": sr["title"],
                "started_at": sr["started_at"],
                "ended_at": sr["ended_at"],
                "duration_minutes": duration_mins,
                "peak_viewers": int(sr["peak_viewers"] or 0),
                "status": sr["status"],
                "session_coins": c,
                "eur_net": e_net,
                "usd_net": u_net,
                "session_gifts": int(sr["session_gifts"] or 0),
                "coins_per_hour": coins_per_hour,
                "eur_per_hour": eur_per_hour,
                "usd_per_hour": usd_per_hour,
            })

    total_stream_minutes = sum(streamer_minutes_map.values())
    total_sessions_count = sum(streamer_sessions_map.values())
    total_stream_hours = total_stream_minutes / 60.0 if total_stream_minutes > 0 else 0.0
    selected_group = get_streamer_group(group_id) if group_id else None
    result = {
        "period": period,
        "group_id": group_id,
        "selected_group": selected_group,
        "selected_streamer_id": streamer_id,
        "selected_streamer": selected_streamer,
        "totals": {
            "total_coins": total_coins,
            "eur_net": eur_net,
            "usd_net": usd_net,
            "eur_gross": eur_gross,
            "usd_gross": usd_gross,
            "usd_net_low": usd_net_low,
            "usd_net_high": usd_net_high,
            "eur_net_low": eur_net_low,
            "eur_net_high": eur_net_high,
            "total_gifts_sent": total_gifts,
            "gift_events_count": gift_events_cnt,
            "unique_gifters": unique_gifters,
            "avg_coins_per_gift": avg_coins_per_gift,
            "avg_coins_per_gifter": avg_coins_per_gifter,
            "avg_eur_per_gifter": avg_eur_per_gifter,
            "whale_share_top1_pct": whale_share_top1,
            "whale_share_top3_pct": whale_share_top3,
            "whale_share_top5_pct": whale_share_top5,
            "sessions_count": total_sessions_count,
            "total_stream_minutes": total_stream_minutes,
            "eur_per_hour": round_half_up(eur_net / total_stream_hours, 2) if total_stream_hours > 0 else 0.0,
            "usd_per_hour": round_half_up(usd_net / total_stream_hours, 2) if total_stream_hours > 0 else 0.0,
            "coins_per_hour": round(total_coins / total_stream_hours) if total_stream_hours > 0 else 0,
            "gifts_per_hour": round(gift_events_cnt / total_stream_hours, 1) if total_stream_hours > 0 else 0.0,
            "super_fan_coins": super_fan_coins,
            "super_fan_pct": round(super_fan_coins / total_coins * 100.0, 1) if total_coins > 0 else 0.0,
            "chat_messages_count": chat_messages_count,
            "active_chatters": active_chatters,
            "chat_to_gift_pct": round(unique_gifters / active_chatters * 100.0, 1) if active_chatters > 0 else 0.0,
        },
        "timeline": timeline,
        "multi_streamer_datasets": multi_streamer_datasets,
        "time_of_day": time_of_day,
        "top_gifts": top_gifts,
        "top_gifters": top_gifters,
        "streamers_ranking": streamers_ranking,
        "sessions": sessions,
    }
    with _analytics_cache_lock:
        _analytics_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
    _redis_analytics_set(cache_key, result, max(int(cache_ttl), 300))
    return result


def build_streamer_bot_report(
    streamer_row: Dict[str, Any],
    hours: int = 24,
    is_tracking_active: bool = False,
    worker_state: str = "stopped",
) -> Dict[str, Any]:
    cutoff = (datetime.now() - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
    sid = int(streamer_row["id"])

    with get_db() as conn:
        period_agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(total_coins), 0) AS coins,
                COALESCE(SUM(repeat_count), 0) AS gifts_sent,
                COUNT(id) AS gift_events,
                COUNT(DISTINCT sender_username) AS unique_gifters,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(usd_gross), 0) AS usd_gross_sum,
                COALESCE(SUM(eur_gross), 0) AS eur_gross_sum,
                COALESCE(SUM(COALESCE(usd_net_low, usd_net)), 0) AS usd_net_low_sum,
                COALESCE(SUM(COALESCE(usd_net_high, usd_net)), 0) AS usd_net_high_sum,
                COALESCE(SUM(COALESCE(eur_net_low, eur_net)), 0) AS eur_net_low_sum,
                COALESCE(SUM(COALESCE(eur_net_high, eur_net)), 0) AS eur_net_high_sum
            FROM gift_events
            WHERE streamer_id = ? AND created_at >= ?
            """,
            (sid, cutoff),
        ).fetchone()

        alltime_agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(total_coins), 0) AS coins,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum
            FROM gift_events
            WHERE streamer_id = ?
            """,
            (sid,),
        ).fetchone()

        sess_agg = conn.execute(
            """
            SELECT
                COUNT(id) AS sessions_count,
                COALESCE(MAX(peak_viewers), 0) AS max_peak_viewers
            FROM stream_sessions
            WHERE streamer_id = ? AND (started_at >= ? OR status = 'active')
            """,
            (sid, cutoff),
        ).fetchone()

        top_gifts_rows = conn.execute(
            """
            SELECT
                gift_name,
                diamond_count,
                SUM(repeat_count) AS total_quantity,
                SUM(total_coins) AS total_coins,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COUNT(id) AS events_count
            FROM gift_events
            WHERE streamer_id = ? AND created_at >= ?
            GROUP BY gift_name, diamond_count
            ORDER BY total_coins DESC
            LIMIT 5
            """,
            (sid, cutoff),
        ).fetchall()

        top_gifters_rows = conn.execute(
            """
            SELECT
                sender_username,
                MAX(sender_nickname) AS sender_nickname,
                MAX(is_super_fan) AS is_super_fan,
                SUM(total_coins) AS total_coins,
                SUM(repeat_count) AS gifts_sent,
                COALESCE(SUM(usd_net), 0) AS usd_net_sum,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COUNT(id) AS transactions
            FROM gift_events
            WHERE streamer_id = ? AND created_at >= ?
            GROUP BY sender_username
            ORDER BY total_coins DESC
            LIMIT 5
            """,
            (sid, cutoff),
        ).fetchall()

    p_coins = int(period_agg["coins"] or 0)
    p_usd_net = round_half_up(float(period_agg["usd_net_sum"] or 0.0), 2)
    p_eur_net = round_half_up(float(period_agg["eur_net_sum"] or 0.0), 2)
    p_usd_gross = round_half_up(float(period_agg["usd_gross_sum"] or 0.0), 2)
    p_eur_gross = round_half_up(float(period_agg["eur_gross_sum"] or 0.0), 2)

    all_coins = int(alltime_agg["coins"] or 0)
    all_usd_net = round_half_up(float(alltime_agg["usd_net_sum"] or 0.0), 2)
    all_eur_net = round_half_up(float(alltime_agg["eur_net_sum"] or 0.0), 2)

    top_gifts = []
    for g in top_gifts_rows:
        c = int(g["total_coins"] or 0)
        u_net = round_half_up(float(g["usd_net_sum"] or 0.0), 2)
        e_net = round_half_up(float(g["eur_net_sum"] or 0.0), 2)
        top_gifts.append(
            {
                "gift_name": g["gift_name"],
                "diamond_count": int(g["diamond_count"] or 0),
                "total_quantity": int(g["total_quantity"] or 0),
                "total_coins": c,
                "events_count": int(g["events_count"] or 0),
                "usd_net": u_net,
                "eur_net": e_net,
            }
        )

    top_gifters = []
    for tg in top_gifters_rows:
        c = int(tg["total_coins"] or 0)
        u_net = round_half_up(float(tg["usd_net_sum"] or 0.0), 2)
        e_net = round_half_up(float(tg["eur_net_sum"] or 0.0), 2)
        top_gifters.append(
            {
                "sender_username": tg["sender_username"],
                "sender_nickname": tg["sender_nickname"] or tg["sender_username"],
                "is_super_fan": bool(tg["is_super_fan"]),
                "total_coins": c,
                "gifts_sent": int(tg["gifts_sent"] or 0),
                "transactions": int(tg["transactions"] or 0),
                "usd_net": u_net,
                "eur_net": e_net,
            }
        )

    uname = streamer_row["username"]
    dname = streamer_row["display_name"] or uname
    live_icon = "🟢 LIVE" if streamer_row.get("is_live") else "⚪ Offline"
    top_gift_str = (
        f"{top_gifts[0]['gift_name']} ({top_gifts[0]['total_coins']:,} Coins)"
        if top_gifts
        else "Keine"
    )
    top_gifter_str = (
        f"@{top_gifters[0]['sender_username']} ({top_gifters[0]['total_coins']:,} Coins)"
        if top_gifters
        else "Keine"
    )

    telegram_text = (
        f"📊 *{dname}* (@{uname}) [{live_icon}]\n"
        f"• Zeitraum ({hours}h): *{p_eur_net:,.2f} €* (${p_usd_net:,.2f}) | *{p_coins:,} Coins*\n"
        f"• Brutto-Kaufwert ({hours}h): {p_eur_gross:,.2f} € | Gifts: {int(period_agg['gifts_sent'] or 0)} ({int(period_agg['unique_gifters'] or 0)} Gifter)\n"
        f"• Top Gift: {top_gift_str}\n"
        f"• Top Spender: {top_gifter_str}\n"
        f"• Gesamt (All-Time): {all_eur_net:,.2f} € ({all_coins:,} Coins)"
    )

    return {
        "streamer_id": sid,
        "username": uname,
        "display_name": dname,
        "is_live": bool(streamer_row.get("is_live")),
        "is_tracking_active": is_tracking_active,
        "worker_state": worker_state,
        "current_viewers": int(streamer_row.get("current_viewers") or 0),
        "follower_count": int(streamer_row.get("follower_count") or 0),
        "period_hours": hours,
        "period_coins": p_coins,
        "period_gifts_sent": int(period_agg["gifts_sent"] or 0),
        "period_gift_events": int(period_agg["gift_events"] or 0),
        "period_unique_gifters": int(period_agg["unique_gifters"] or 0),
        "period_usd_net": p_usd_net,
        "period_eur_net": p_eur_net,
        "period_usd_gross": p_usd_gross,
        "period_eur_gross": p_eur_gross,
        "period_sessions_count": int(sess_agg["sessions_count"] or 0),
        "period_peak_viewers": max(
            int(sess_agg["max_peak_viewers"] or 0),
            int(streamer_row.get("current_viewers") or 0),
        ),
        "alltime_coins": all_coins,
        "alltime_usd_net": all_usd_net,
        "alltime_eur_net": all_eur_net,
        "top_gifts": top_gifts,
        "top_gifters": top_gifters,
        "telegram_text": telegram_text,
    }


def get_streamer_grid_stats(period: str = "all") -> List[Dict[str, Any]]:
    """
    Leichtgewichtige Streamer-Aggregate für die Grid-Kollage.

    Anders als ``get_analytics_data`` berechnet diese Funktion nur die
    Kennzahlen pro Streamer. Das reicht für die Karten und vermeidet die
    teuren Timeline-, Gift- und Spender-Aggregationen.
    """
    norm = period if period in ("today", "24h", "7d", "30d", "all") else "all"
    cutoff = _get_period_cutoff(norm)

    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                s.id,
                s.username,
                s.display_name,
                s.is_live,
                s.current_viewers,
                s.follower_count,
                COALESCE(SUM(g.total_coins), 0) AS total_coins,
                COALESCE(SUM(g.eur_net), 0) AS eur_net,
                COUNT(g.id) AS gift_events_count
            FROM streamers s
            LEFT JOIN gift_events g
                ON g.streamer_id = s.id
               AND (? IS NULL OR g.created_at >= ?)
            GROUP BY
                s.id, s.username, s.display_name, s.is_live,
                s.current_viewers, s.follower_count
            """,
            (cutoff, cutoff),
        ).fetchall()

        dur_rows = conn.execute(
            """
            SELECT
                ss.streamer_id,
                COALESCE(
                    SUM(
                        GREATEST(
                            60,
                            TIMESTAMPDIFF(
                                SECOND,
                                ss.started_at,
                                COALESCE(
                                    ss.ended_at,
                                    CASE WHEN ss.status = 'active' THEN NOW() ELSE ss.started_at END
                                )
                            )
                        )
                    ),
                    0
                ) AS total_seconds
            FROM stream_sessions ss
            WHERE (? IS NULL OR ss.started_at >= ?)
            GROUP BY ss.streamer_id
            """,
            (cutoff, cutoff),
        ).fetchall()

    minutes_by_streamer = {
        int(r["streamer_id"]): max(0, int(round(float(r["total_seconds"] or 0) / 60.0)))
        for r in dur_rows
    }
    total_coins = sum(int(row["total_coins"] or 0) for row in rows)
    result: List[Dict[str, Any]] = []
    for row in rows:
        coins = int(row["total_coins"] or 0)
        eur_val = round_half_up(float(row["eur_net"] or 0.0), 2)
        s_mins = minutes_by_streamer.get(int(row["id"]), 0)
        s_hours = s_mins / 60.0 if s_mins > 0 else 0.0
        result.append(
            {
                "id": int(row["id"]),
                "username": str(row["username"] or ""),
                "display_name": str(row["display_name"] or row["username"] or ""),
                "is_live": bool(row["is_live"]),
                "current_viewers": int(row["current_viewers"] or 0),
                "follower_count": int(row["follower_count"] or 0),
                "total_coins": coins,
                "eur_net": eur_val,
                "gift_events_count": int(row["gift_events_count"] or 0),
                "pct_of_total": round(coins / total_coins * 100.0, 1)
                if total_coins > 0
                else 0.0,
                "stream_minutes": s_mins,
                "eur_per_hour": round_half_up(eur_val / s_hours, 2) if s_hours > 0 else 0.0,
                "coins_per_hour": round(coins / s_hours) if s_hours > 0 else 0,
            }
        )
    return result


def get_chart_timeline(
    period: str = "24h",
    streamer_id: Optional[int] = None,
    force_refresh: bool = False,
    group_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Leichtgewichtige Zeitreihe nur für Bot-Charts.

    Anders als ``get_analytics_data`` aggregiert diese Funktion ausschließlich
    ``gift_events`` und liefert Summen + Buckets in unter einer Sekunde.
    Optional lässt sich auf einen Streamer oder eine Streamer-Gruppe filtern.
    Ergebnisse werden pro Zeitraum/Scope kurz gecacht (30 s für Today/24h,
    2-5 Minuten für 7d/30d).
    """
    norm = period if period in ("today", "24h", "7d", "30d", "all") else "24h"
    sid = int(streamer_id) if streamer_id else None
    scope_ids = _scope_streamer_ids(sid, group_id)
    cache_key = f"{norm}:{('s' + str(sid)) if sid else ('g' + str(group_id) if group_id else 'all')}"
    ttl = _CHART_CACHE_TTL.get(norm, 60.0)
    now = time.monotonic()

    if not force_refresh:
        with _chart_cache_lock:
            cached = _chart_cache.get(cache_key)
            if cached and (now - cached[0]) < ttl:
                return dict(cached[1])

    cutoff = _get_period_cutoff(norm)
    hourly = norm in ("today", "24h")
    substr_len = 13 if hourly else 10
    bucket_expr = f"SUBSTR(created_at, 1, {substr_len})" if hourly else "DATE(created_at)"
    scope_condition, scope_params = _scope_sql("streamer_id", scope_ids)
    if cutoff is None:
        where_sql = scope_condition
        params: List[Any] = list(scope_params)
    else:
        where_sql = f"created_at >= ? AND {scope_condition}"
        params = [cutoff, *scope_params]

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT
                {bucket_expr} AS bucket,
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(total_coins), 0) AS coins_sum,
                COUNT(id) AS events_count
            FROM gift_events
            WHERE {where_sql}
            GROUP BY {bucket_expr}
            ORDER BY bucket ASC
            """,
            tuple(params),
        ).fetchall()
        total_row = conn.execute(
            f"""
            SELECT
                COALESCE(SUM(eur_net), 0) AS eur_net_sum,
                COALESCE(SUM(total_coins), 0) AS coins_sum,
                COUNT(id) AS events_count
            FROM gift_events
            WHERE {where_sql}
            """,
            tuple(params),
        ).fetchone()

    timeline: List[Dict[str, Any]] = []
    for row in rows:
        bucket = str(row["bucket"])
        if hourly:
            parts = bucket.replace("T", " ").split(" ")
            time_part = f"{parts[1]}:00" if len(parts) > 1 else bucket
            label = time_part if norm == "today" else f"{parts[0][5:]} {time_part}"
        else:
            label = f"{bucket[8:10]}.{bucket[5:7]}." if len(bucket) >= 10 else bucket
        timeline.append(
            {
                "bucket": bucket,
                "label": label,
                "eur_net": round_half_up(float(row["eur_net_sum"] or 0.0), 2),
                "coins": int(row["coins_sum"] or 0),
                "events_count": int(row["events_count"] or 0),
            }
        )

    result: Dict[str, Any] = {
        "period": norm,
        "streamer_id": sid,
        "group_id": group_id,
        "timeline": timeline,
        "totals": {
            "eur_net": round_half_up(float(total_row["eur_net_sum"] or 0.0), 2),
            "total_coins": int(total_row["coins_sum"] or 0),
            "gift_events_count": int(total_row["events_count"] or 0),
        },
    }
    with _chart_cache_lock:
        _chart_cache[cache_key] = (time.monotonic(), result)
    return dict(result)


def save_analytics_snapshot(snapshot_key: str, payload: Dict[str, Any]) -> None:
    """Speichert ein teures Analyse-Ergebnis als JSON-Snapshot (Scheduler-Pattern).

    Der Scheduler berechnet aufwändige Auswertungen (z.B. Loyalitäts-Hub)
    vor und legt das Ergebnis hier ab; der Request-Pfad liest es in <100 ms.
    """
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO analytics_snapshots (snapshot_key, payload, updated_at)
            VALUES (?, ?, NOW())
            ON DUPLICATE KEY UPDATE payload = VALUES(payload), updated_at = NOW()
            """,
            (snapshot_key, json.dumps(payload, default=str)),
        )


def get_analytics_snapshot(snapshot_key: str, max_age_seconds: int) -> Optional[Dict[str, Any]]:
    """Liest einen frischen JSON-Snapshot, falls vorhanden. Sonst None."""
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT payload, TIMESTAMPDIFF(SECOND, updated_at, NOW()) AS age
            FROM analytics_snapshots
            WHERE snapshot_key = ?
            """,
            (snapshot_key,),
        ).fetchone()
    if not row or row["payload"] is None:
        return None
    try:
        if int(row["age"] or 0) > max_age_seconds:
            return None
        return json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
