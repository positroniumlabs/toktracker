"""
TokTracker - Verbindungs-Handling: DBRow, MariaDB-Verbindung, Connection-Pool, get_db().

MariaDB/MySQL ist die einzige Datenbank-Engine (Dev, Tests, Produktion). Es gibt
deshalb keinen Dialekt-Zweig mehr; der Wrapper übersetzt nur noch den Paramstyle.
"""

import queue
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, Generator, List, Optional, Sequence

try:
    import pymysql
    import pymysql.cursors

    PYMYSQL_AVAILABLE = True
except ImportError:  # pragma: no cover - pymysql ist in Produktion installiert
    pymysql = None  # type: ignore
    PYMYSQL_AVAILABLE = False

from shared.config import config

DEFAULT_SETTINGS: Dict[str, str] = {
    "usd_per_diamond": "0.005",        # Netto-Auszahlung an Streamer pro Coin/Diamond in USD
    "gross_usd_per_coin": "0.0106",    # Brutto-Kaufpreis für Zuschauer pro Coin in USD
    "usd_to_eur_rate": "0.92",         # Wechselkurs USD -> EUR
    "currency_primary": "EUR",         # Primäre Anzeige-Währung (EUR oder USD)
    "poll_interval_seconds": "45",     # Intervall für Auto-Live-Check wenn Streamer offline ist
    "api_key": "",                     # Optionaler Einzel-API-Key (Legacy) für externe Bot-Abfragen
    "api_keys": "",                    # Mehrere benannte API-Keys: "name:key,name2:key2"
    "gift_rollups_ready": "0",         # 1 = Analytics liest die voraggregierten gift_*-Tabellen
    "env_admin_break_glass": "0",      # 1 = einmalig Env-Admins reaktivieren (Break-Glass, S-10); wird nach init_db auf 0 zurückgesetzt
    "env_admin_provisioned": "0",      # 1 = initiale Env-Admin-Provisionierung bereits erfolgt; verhindert stille Re-Provisionierung (S-10)
    "telegram_access_mode": config.telegram_access_mode if config.telegram_access_mode in ("whitelist", "public") else "whitelist",
    "public_banner_enabled": "1",      # 1 = Aktiv, 0 = Deaktiviert
    "public_banner_title": "Exklusive Whitelist-Features & Chat-Intelligence",
    "public_banner_text": "Schalte erweiterte Analysen wie Chat-Intelligence, Streamer-Vergleiche und das Spender-Radar frei. Kontaktiere unseren Telegram-Bot für eine Freischaltung!",
    "public_banner_style": "highlight", # highlight | info | success | warning
    "public_banner_btn_text": "Whitelist anfragen ↗",
    "public_banner_btn_url": "",       # Leer = autom. Telegram-Bot Link
    "public_show_donors": "0",         # 0 = Spender-Namen auf öffentlichen Flächen maskieren
}


class DBRow(dict):
    """
    Zeilenobjekt für MariaDB-Ergebnisse mit stabilem Zugriffsvertrag:
    - Unterstützt Dictionary-Zugriff (`row["username"]`, `dict(row)`, `row.get(...)`)
    - Unterstützt numerischen Index-Zugriff (`row[0]` z.B. bei `SELECT COUNT(*) ... fetchone()[0]`)
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        # MariaDB liefert DECIMAL-Spalten als Decimal und DATETIME als datetime.
        # Für die restliche Anwendung (und für JSON-Ausgaben) wird zentral auf
        # float bzw. ISO-8601-String normalisiert.
        normalized = {
            key: (
                float(value)
                if isinstance(value, Decimal)
                else value.isoformat(timespec="seconds")
                if isinstance(value, datetime)
                else value
            )
            for key, value in data.items()
        }
        super().__init__(normalized)
        self._values = list(normalized.values())

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class MariaDBCursor:
    """Wrapper um den PyMySQL DictCursor mit Zeilen-Objekten (DBRow) und `lastrowid`."""

    def __init__(self, raw_cursor: Any) -> None:
        self._cur = raw_cursor

    @property
    def lastrowid(self) -> int:
        return int(self._cur.lastrowid or 0)

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount or 0)

    def fetchone(self) -> Optional[DBRow]:
        row = self._cur.fetchone()
        return DBRow(row) if row is not None else None

    def fetchall(self) -> List[DBRow]:
        rows = self._cur.fetchall()
        return [DBRow(r) for r in rows] if rows else []


class MariaDBConnection:
    """
    Verbindungs-Wrapper für den Query-Code.

    Der Code schreibt SQL mit `?`-Platzhaltern; PyMySQL erwartet `%s`. Diese
    Umsetzung ist reiner Paramstyle und ändert die Semantik des Statements nicht.
    Die früher hier sitzenden Dialekt-Umschreibungen (SQLite-Upserts,
    2-Argument-`MAX`) gibt es bewusst nicht mehr – die Query-Module schreiben
    natives MariaDB-SQL.
    """

    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    @staticmethod
    def _bind_params(sql: str) -> str:
        return sql.replace("?", "%s")

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> MariaDBCursor:
        cur = self._conn.cursor()
        cur.execute(self._bind_params(sql), tuple(params) if params is not None else None)
        return MariaDBCursor(cur)

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> MariaDBCursor:
        cur = self._conn.cursor()
        cur.executemany(self._bind_params(sql), [tuple(p) for p in seq_of_params])
        return MariaDBCursor(cur)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        # Verbindung wird vom MariaDBConnectionPool verwaltet
        pass


class MariaDBConnectionPool:
    """
    Thread-sicherer Connection-Pool für MariaDB/MySQL.
    Verhindert das ständige Neuaufbauen von TCP-Verbindungen (bis zu 8 Verb./Sekunde)
    und senkt CPU-Last von MariaDB und Python drastisch.
    """

    def __init__(self, max_size: int = 12, timeout: float = 15.0):
        self._pool: queue.Queue[Any] = queue.Queue(maxsize=max_size)
        self._max_size = max_size
        self._timeout = timeout
        self._created = 0
        self._lock = threading.Lock()

    def get_connection(self) -> Any:
        while True:
            try:
                conn = self._pool.get_nowait()
                try:
                    conn.ping(reconnect=True)
                    return conn
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    with self._lock:
                        self._created = max(0, self._created - 1)
            except queue.Empty:
                break

        with self._lock:
            if self._created < self._max_size:
                self._created += 1
                can_create = True
            else:
                can_create = False

        if can_create:
            try:
                return _open_connection(include_db=True)
            except Exception:
                with self._lock:
                    self._created = max(0, self._created - 1)
                raise

        conn = self._pool.get(timeout=self._timeout)
        try:
            conn.ping(reconnect=True)
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            # Stale-Replacement (D-07): Die defekte Verbindung wird 1:1 durch eine
            # frische ersetzt. Der Zaehler muss dabei paarig bleiben (close -1,
            # open +1 = netto 0); schlaegt das Oeffnen fehl, wird der Platz
            # wieder freigegeben. Der bisherige Code dekrementierte nur und
            # unterschaetzte so die tatsaechliche Verbindungszahl.
            try:
                return _open_connection(include_db=True)
            except Exception:
                with self._lock:
                    self._created = max(0, self._created - 1)
                raise

    def release_connection(self, conn: Any) -> None:
        if conn is None:
            return
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass
            with self._lock:
                self._created = max(0, self._created - 1)


_pool: Optional[MariaDBConnectionPool] = None


_pool_lock = threading.Lock()


def get_pool() -> MariaDBConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = MariaDBConnectionPool(
                    max_size=max(1, int(config.db_pool_max_size)),
                    timeout=max(1.0, float(config.db_pool_timeout)),
                )
    return _pool


def _open_connection(include_db: bool = True) -> Any:
    if not PYMYSQL_AVAILABLE:
        raise RuntimeError(
            "Für die Datenbank wird das Paket 'pymysql' benötigt (pip install pymysql)."
        )
    conn = pymysql.connect(
        host=config.mysql_host,
        port=config.mysql_port,
        user=config.mysql_user,
        password=config.mysql_password,
        database=config.mysql_database if include_db else None,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=10,
    )
    with conn.cursor() as cur:
        cur.execute("SET SESSION sql_mode = (SELECT REPLACE(@@sql_mode, 'ONLY_FULL_GROUP_BY', ''))")
    return conn


# InnoDB-Fehler, die durch einen Neustart der Transaktion aufloesbar sind:
# 1020 = "Record has changed since last read" (Optimistic Concurrency in
#        REPEATABLE READ, z.B. bei parallelen Worker-Threads auf denselben
#        Zeilen), 1205 = Lock-Wait-Timeout, 1213 = Deadlock. MariaDB fordert
#        bei 1020/1213 das Neustarten der Transaktion explizit an.
_TRANSIENT_DB_ERROR_CODES = frozenset({1020, 1205, 1213})


def is_transient_db_error(exc: Exception) -> bool:
    """True, wenn der DB-Fehler durch einen Transaktions-Neustart loesbar ist."""
    code = getattr(exc, "args", (None,))[0]
    return isinstance(code, int) and code in _TRANSIENT_DB_ERROR_CODES


def is_duplicate_entry_error(exc: Exception) -> bool:
    """True bei MariaDB/MySQL-Fehler 1062 (Duplicate entry for key ...).

    Wird z.B. verwendet, um Unique-Constraint-Races (F-04/F-10) von anderen
    DB-Fehlern zu unterscheiden.
    """
    code = getattr(exc, "args", (None,))[0]
    return code == 1062


@contextmanager
def get_db() -> Generator[Any, None, None]:
    """
    Datenbank-Context-Manager für `toktracker`:
    MariaDB/MySQL über den thread-sicheren Connection-Pool.
    Committet bei Erfolg, rollt bei Exceptions zurück.

    Rückgabetyp bewusst `Any`: Die Query-Module greifen nach `fetchone()`
    durchgängig ohne None-Check auf Spalten zu. Eine strikte Typisierung
    (`MariaDBConnection`) würde dort ~40 Fehler erzeugen und gehört in einen
    eigenen Härtungs-Pass.
    """
    pool = get_pool()
    raw_conn = pool.get_connection()
    wrapper = MariaDBConnection(raw_conn)
    try:
        yield wrapper
        wrapper.commit()
    except Exception:
        wrapper.rollback()
        raise
    finally:
        pool.release_connection(raw_conn)


def _get_period_cutoff(period: str, iso: bool = True) -> Optional[str]:
    """Cutoff-Zeitstempel für Perioden-Filter als String.

    Das Format MUSS zum Speicherformat der verglichenen Spalte passen, weil
    die Queries Zeitstempel lexikographisch als String vergleichen:
    - ``gift_events``/``tiktok_battles`` nutzen ISO-Trenner (``2026-12-04T15:30:00``)
    - ``chat_messages``/``api_calls``/``page_views`` nutzen Leerzeichen (``2026-12-04 15:30:00``)

    Ein falscher Separator verfälscht den Vergleich ('T' > ' ') und damit
    die Perioden-Ergebnisse (Events des Cutoff-Tages würden komplett zählen).
    """
    now = datetime.now()
    fmt = "%Y-%m-%dT%H:%M:%S" if iso else "%Y-%m-%d %H:%M:%S"
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0).strftime(fmt)
    if period == "24h":
        return (now - timedelta(hours=24)).strftime(fmt)
    if period == "7d":
        return (now - timedelta(days=7)).strftime(fmt)
    if period == "30d":
        return (now - timedelta(days=30)).strftime(fmt)
    return None
