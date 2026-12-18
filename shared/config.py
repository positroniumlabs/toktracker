import hashlib
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import List, Optional, Set
from urllib.parse import urlparse

from dotenv import load_dotenv

from shared.api_keys import ApiKeyEntry, parse_api_key_entries

logger = logging.getLogger("toktracker.config")

# Projekt-Wurzelverzeichnis (/app bzw. Repo-Root)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT_ROOT = BASE_DIR
ENV_PATH = os.path.join(BASE_DIR, ".env")

# Lädt lokal die .env-Datei (sofern vorhanden).
# In Produktion (Docker / Systemd / Cloud) gesetzte echte Umgebungsvariablen haben Vorrang (override=False).
# Nicht lesbare Dateien dürfen den Start nicht verhindern: In Containern kommen die
# Werte ohnehin aus der Prozess-Umgebung (compose env_file), die Datei ist dort optional.
try:
    load_dotenv(dotenv_path=ENV_PATH, override=False)
except OSError as _env_err:  # z.B. PermissionError bei falschen File-Rechten
    logger.warning(".env konnte nicht gelesen werden (%s): %s", ENV_PATH, _env_err)


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    return f"{value[:3]}...{value[-3:]}"


def _parse_csv_list(raw: str) -> List[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_bool(name: str, default: bool) -> bool:
    """Liest ein Boolean aus der Umgebung (1/true/yes/on bzw. 0/false/no/off)."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def apply_timezone(tz_name: str) -> str:
    """
    Setzt die Prozess-Zeitzone für alle `datetime.now()`-Aufrufe.

    Alle Zeitstempel (DB, Reports, Dashboard) werden als lokale, naive Zeit
    gespeichert. Ohne TZ laufen Docker-Container in UTC – dann sind alle
    Anzeigen eine Stunde hinter der deutschen Zeit. `TZ` + `tzset()` sorgt
    dafür, dass unabhängig von der Container-Konfiguration dieselbe Zone gilt.
    """
    name = (tz_name or "").strip() or "Europe/Berlin"
    os.environ["TZ"] = name
    if hasattr(time, "tzset"):
        try:
            time.tzset()
        except Exception:  # pragma: no cover - nur auf exotischen Plattformen
            logger.warning("Zeitzone %r konnte nicht angewendet werden", name)
    return name


@dataclass
class AppConfig:
    # Server
    app_host: str = os.getenv("APP_HOST", "0.0.0.0")
    app_port: int = int(os.getenv("APP_PORT", "5000"))

    # Optionaler URL-Prefix, unter dem die App hinter einem Reverse-Proxy läuft
    # (z.B. "/track" für https://example.com/track). Leer = Root-Deployment.
    # Der Proxy muss denselben Wert als X-Forwarded-Prefix senden.
    app_base_path: str = os.getenv("APP_BASE_PATH", "").strip()

    # Zeitzone für alle Zeitstempel (DB, Reports, Dashboard).
    # Muss eine IANA-Zone aus /usr/share/zoneinfo sein, z.B. "Europe/Berlin".
    app_timezone: str = os.getenv("APP_TIMEZONE", "Europe/Berlin").strip() or "Europe/Berlin"

    # Service Role ("all", "api", "ingest", "bot", "scheduler")
    service_role: str = os.getenv("SERVICE_ROLE", "all").strip().lower()

    # Interne API-Basis-URL für Service-zu-Service-Aufrufe (z.B. Bot -> App).
    # In Docker: http://app:5000. Leer = direkter DB-Fallback.
    internal_api_url: str = os.getenv("INTERNAL_API_URL", "").strip()

    # Redis URL für Message-Bus & Shared State (z.B. redis://redis:6379/0)
    redis_url: str = os.getenv("REDIS_URL", "").strip()

    # MariaDB/MySQL ist die einzige Datenbank-Engine (Dev, Tests, Produktion).
    # `DATABASE_URL=mysql://…` wird zusätzlich unterstützt.
    database_url: str = os.getenv("DATABASE_URL", "").strip()

    # Externer MariaDB/MySQL-Server
    mysql_host: str = os.getenv("MYSQL_HOST", "127.0.0.1").strip()
    mysql_port: int = int(os.getenv("MYSQL_PORT", "3306"))
    mysql_user: str = os.getenv("MYSQL_USER", "root").strip()
    mysql_password: str = os.getenv("MYSQL_PASSWORD", "")
    mysql_database: str = os.getenv("MYSQL_DATABASE", "toktracker").strip()
    # Connection-Pool pro Prozess. Jede gepoolte Verbindung zählt serverseitig
    # gegen max_connections (App 1-2 Worker + Ingest + Bot + Scheduler).
    db_pool_max_size: int = int(os.getenv("DB_POOL_MAX_SIZE", "12"))
    db_pool_timeout: float = float(os.getenv("DB_POOL_TIMEOUT", "15.0"))

    # API-Sicherheit & Admin-Session-Signierung
    api_key: str = os.getenv("TIKTOK_API_KEY", "").strip()
    # Mehrere benannte API-Keys: "name:key,name2:key2" (hat Vorrang vor api_key).
    api_keys_raw: str = os.getenv("TIKTOK_API_KEYS", "").strip()
    session_secret: str = os.getenv("SESSION_SECRET", "").strip()
    admin_password: str = os.getenv("ADMIN_PASSWORD", "").strip()

    # Zugriffssperre: "whitelist" = nur per Telegram freigeschaltete Nutzer (oder API-Key)
    # kommen an die App; "off" = öffentlicher Betrieb wie zuvor.
    access_gate: str = os.getenv("ACCESS_GATE", "whitelist").strip().lower()

    # API-Only-Modus: Es werden nur API-Routen registriert, keine Weboberfläche
    # (HTML-Seiten, Templates, /static, /pictures).
    api_only: bool = _env_bool("API_ONLY", False)

    # Öffentliche Infoseite unter "/". Wenn deaktiviert, zeigt "/" wieder das
    # öffentliche Live-Panel (und unterliegt dann der Zugriffssperre).
    landing_page_enabled: bool = _env_bool("LANDING_PAGE_ENABLED", True)

    # Sicherheits-Härtung (WP 1): Cookie-Flags, Proxy-Vertrauen, API-Doku, API-Key per Query
    session_cookie_secure: str = os.getenv("SESSION_COOKIE_SECURE", "auto").strip().lower()
    trust_proxy_headers: bool = _env_bool("TRUST_PROXY_HEADERS", False)
    # Fail-closed: Keys in URLs landen in Proxy-/Access-Logs, Browser-Historie
    # und Referrern. Header (X-API-Key) ist der Standardweg; Query-Keys sind
    # bewusster Opt-in.
    allow_api_key_query: bool = _env_bool("ALLOW_API_KEY_QUERY", False)
    enable_api_docs: bool = _env_bool("ENABLE_API_DOCS", False)

    # API-Call-Analytics (Tabelle api_calls): Batching ist immer aktiv,
    # die Stichprobe reduziert Schreiblast bei hohem API-Traffic (1.0 = 100 %).
    api_analytics_enabled: bool = _env_bool("API_ANALYTICS_ENABLED", True)
    api_analytics_sample_rate: float = float(os.getenv("API_ANALYTICS_SAMPLE_RATE", "1.0"))

    # Analytics-Cache: Stale-While-Revalidate liefert abgelaufene Ergebnisse
    # sofort aus und berechnet sie im Hintergrund neu. 0 deaktiviert das.
    analytics_swr_enabled: bool = _env_bool("ANALYTICS_SWR_ENABLED", True)
    analytics_stale_ttl_seconds: int = int(os.getenv("ANALYTICS_STALE_TTL_SECONDS", "300"))
    analytics_redis_cache_enabled: bool = _env_bool("ANALYTICS_REDIS_CACHE_ENABLED", True)

    # Retention für hochvolumige Analytik-/Chat-Tabellen (0 = unbegrenzt).
    api_calls_retention_days: int = int(os.getenv("API_CALLS_RETENTION_DAYS", "30"))
    chat_retention_days: int = int(os.getenv("CHAT_RETENTION_DAYS", "7"))

    # TikTokLive Session & Authentifizierung (für altersbeschränkte Streams / höhere Rate-Limits)
    tiktok_session_id: str = os.getenv("TIKTOK_SESSION_ID", "").strip()
    tiktok_target_idc: str = os.getenv("TIKTOK_TARGET_IDC", "eu-ttp2").strip()

    # Transport-Modus: "hybrid" (tiklive primär, TikTokLive als Fallback), "tiklive", "tiktoklive"
    tiktok_transport_mode: str = (
        os.getenv("TIKTOK_TRANSPORT_MODE", "hybrid").strip().lower() or "hybrid"
    )
    # Interne URL des Node.js tiklive-Bridge-Services
    tiklive_bridge_url: str = os.getenv("TIKLIVE_BRIDGE_URL", "ws://tiklive:8090/ws").strip()

    # EulerStream Sign-API-Key (nur noch für TikTokLive-Fallback / Legacy-Modus nötig)
    tiktok_sign_api_key: str = os.getenv("TIKTOK_SIGN_API_KEY", "").strip()
    # Optionaler lokaler Fallback-Signer (z.B. http://signer:8080), wenn EulerStream 429 meldet
    tiktok_fallback_sign_url: str = os.getenv("TIKTOK_FALLBACK_SIGN_URL", "").strip().rstrip("/")
    tiktok_euler_cooldown_seconds: int = int(os.getenv("TIKTOK_EULER_COOLDOWN_SECONDS", "1800"))

    # Optionale Proxies
    tiktok_web_proxy: Optional[str] = os.getenv("TIKTOK_WEB_PROXY", "").strip() or None
    tiktok_ws_proxy: Optional[str] = os.getenv("TIKTOK_WS_PROXY", "").strip() or None

    # Härtung des TikTokLive-Workers: Stall-Erkennung, Reconnect-Dämpfung & Sign-Cooldown
    tiktok_stall_timeout: float = float(os.getenv("TIKTOK_STALL_TIMEOUT_SECONDS", "120"))
    tiktok_reconnect_base: float = float(os.getenv("TIKTOK_RECONNECT_BASE_SECONDS", "5"))
    tiktok_reconnect_max: float = float(os.getenv("TIKTOK_RECONNECT_MAX_SECONDS", "120"))
    tiktok_reconnect_jitter: float = float(os.getenv("TIKTOK_RECONNECT_JITTER", "0.25"))
    tiktok_stable_reset: float = float(os.getenv("TIKTOK_STABLE_RESET_SECONDS", "60"))
    tiktok_ws_ping_interval: float = float(os.getenv("TIKTOK_WS_PING_INTERVAL", "20"))
    tiktok_ws_ping_timeout: float = float(os.getenv("TIKTOK_WS_PING_TIMEOUT", "20"))
    tiktok_sign_cooldown: int = int(os.getenv("TIKTOK_SIGN_COOLDOWN_SECONDS", "60"))
    # Obergrenze für den wachsenden Cooldown nach wiederholten Sign-API-429.
    tiktok_sign_cooldown_max: int = int(os.getenv("TIKTOK_SIGN_COOLDOWN_MAX_SECONDS", "900"))
    # Jitter-Anteil des globalen Sign-Cooldowns (0.25 = +/-25%).
    tiktok_sign_cooldown_jitter: float = float(
        os.getenv("TIKTOK_SIGN_COOLDOWN_JITTER", "0.25")
    )
    # Mehrere Worker warten nicht gleichzeitig; Abstand zwischen Sign-Requests.
    tiktok_sign_min_interval: float = float(
        os.getenv("TIKTOK_SIGN_MIN_INTERVAL_SECONDS", "2")
    )
    # Untergrenze für das Offline-Polling – schützt das Sign-API-Kontingent.
    tiktok_poll_min_interval: float = float(
        os.getenv("TIKTOK_POLL_MIN_INTERVAL_SECONDS", "120")
    )
    tiktok_gift_cache_ttl: int = int(os.getenv("TIKTOK_GIFT_CACHE_TTL_SECONDS", "21600"))
    tiktok_session_grace: int = int(os.getenv("TIKTOK_SESSION_GRACE_SECONDS", "90"))

    # Live-Alerts: Mindest-Offline-Zeit, bevor ein neuer Stream als Alert gilt.
    # Verhindert Spam bei kurzen Stream-Neustarts/Reconnects.
    live_alert_min_offline_minutes: int = int(
        os.getenv("LIVE_ALERT_MIN_OFFLINE_MINUTES", "5")
    )

    # Telegram Bot Konfiguration & Zugriffskontrolle
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    # Expliziter Username fuer das Login-Widget. Echte Bot-Telemetrie darf
    # weiterhin als Fallback dienen, aber niemals ein hartcodierter Platzhalter.
    telegram_bot_username: str = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    # Zugriffsmodus: "whitelist" oder "public"
    telegram_access_mode: str = os.getenv("TELEGRAM_ACCESS_MODE", "whitelist").strip().lower()
    # Kommagetrennte Telegram-IDs aus der .env; Usernamen sind nur noch Legacy-Metadaten.
    telegram_allowed_users_raw: str = os.getenv("TELEGRAM_ALLOWED_USERS", "").strip()
    # Optionale externe WebApp / Mini-App URL für Telegram
    telegram_webapp_url: str = os.getenv("TELEGRAM_WEBAPP_URL", os.getenv("WEBAPP_URL", "")).strip()
    # Optionale öffentliche Basis-URL (inkl. ggf. APP_BASE_PATH) für externe Links (z.B. .m3u / Live-Redirect)
    app_public_url: str = os.getenv("APP_PUBLIC_URL", os.getenv("PUBLIC_BASE_URL", "")).strip()
    # HTML-Widget-Charts (Bot API 10.4). In Produktion funktionieren Widgets
    # ausschliesslich im Privatchat mit dem Bot; Gruppen/Inline/Forwards sind
    # noch Testserver-only. Der Bot faellt sonst automatisch auf Text zurueck.
    telegram_widget_charts: bool = os.getenv(
        "TELEGRAM_WIDGET_CHARTS", "1"
    ).strip().lower() in ("1", "true", "yes", "on")
    # Chart-Renderer: "image" (PNG via Pillow, überall verfügbar) oder
    # "widget" (Bot API 10.4, derzeit nur Privatchat).
    telegram_chart_renderer: str = os.getenv(
        "TELEGRAM_CHART_RENDERER", "image"
    ).strip().lower()
    # Schutz vor Missbrauch der ressourcenintensiven Bilderkollagen:
    # Mindestabstand pro Nutzer in Sekunden und maximale Kachelanzahl (1-9).
    telegram_collage_cooldown_seconds: int = int(
        os.getenv("TELEGRAM_COLLAGE_COOLDOWN_SECONDS", "10")
    )
    telegram_collage_max_tiles: int = int(
        os.getenv("TELEGRAM_COLLAGE_MAX_TILES", "9")
    )
    # Mini-App ist eingefroren (Legacy). Bei 0 werden /miniapp, /app und /webapp
    # auf das responsive Web-Panel umgeleitet und alle UI-/Bot-Einstiege ausgeblendet.
    miniapp_enabled: bool = os.getenv("MINIAPP_ENABLED", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # Wird in __post_init__ gesetzt: "env" | "derived" | "ephemeral"
    session_secret_source: str = ""

    def __post_init__(self) -> None:
        legacy_engine = os.getenv("DB_ENGINE", "").strip().lower()
        if legacy_engine and legacy_engine not in ("mysql", "mariadb"):
            raise RuntimeError(
                f"DB_ENGINE={legacy_engine!r} wird nicht mehr unterstützt: MariaDB/MySQL ist die "
                "einzige Datenbank-Engine. Entferne DB_ENGINE oder setze 'mysql'. "
                "Bestehende SQLite-Installationen migrieren mit dem Script der letzten "
                "Version (migrate_sqlite_to_mysql.py, siehe Git-History)."
            )
        if self.database_url.lower().startswith("sqlite"):
            raise RuntimeError(
                "DATABASE_URL=sqlite://… wird nicht mehr unterstützt: MariaDB/MySQL ist die "
                "einzige Datenbank-Engine."
            )

        self.api_analytics_sample_rate = max(0.0, min(1.0, self.api_analytics_sample_rate))
        self.analytics_stale_ttl_seconds = max(0, self.analytics_stale_ttl_seconds)
        self.api_calls_retention_days = max(0, self.api_calls_retention_days)
        self.chat_retention_days = max(0, self.chat_retention_days)

        if self.database_url.lower().startswith(("mysql://", "mysql+pymysql://", "mariadb://")):
            parsed = urlparse(self.database_url)
            if parsed.hostname:
                self.mysql_host = parsed.hostname
            if parsed.port:
                self.mysql_port = int(parsed.port)
            if parsed.username:
                self.mysql_user = parsed.username
            if parsed.password is not None:
                self.mysql_password = parsed.password
            if parsed.path and parsed.path.strip("/"):
                self.mysql_database = parsed.path.strip("/")

        self._init_session_secret()
        if self.access_gate not in ("off", "whitelist"):
            logger.warning(
                "Ungültiger ACCESS_GATE-Wert '%s' – verwende 'whitelist' (fail-closed).", self.access_gate
            )
            self.access_gate = "whitelist"
        if self.session_cookie_secure not in ("auto", "1", "0", "true", "false", "yes", "no", "on", "off", "always"):
            logger.warning(
                "Ungültiger SESSION_COOKIE_SECURE-Wert '%s' – verwende 'auto'.", self.session_cookie_secure
            )
            self.session_cookie_secure = "auto"
        if self.telegram_chart_renderer not in ("image", "widget"):
            logger.warning(
                "Ungültiger TELEGRAM_CHART_RENDERER-Wert '%s' – verwende 'image'.",
                self.telegram_chart_renderer,
            )
            self.telegram_chart_renderer = "image"
        self.telegram_collage_cooldown_seconds = max(
            0, int(self.telegram_collage_cooldown_seconds or 0)
        )
        self.telegram_collage_max_tiles = min(
            9, max(1, int(self.telegram_collage_max_tiles or 9))
        )

    def _init_session_secret(self) -> None:
        """
        Härtet die Session-Signierung:
        1. Explizit gesetztes SESSION_SECRET wird validiert (min. 32 Zeichen).
        2. Ohne SESSION_SECRET, aber mit Bot-Token und API-Key: deterministische Ableitung
           (bisheriges Verhalten, damit Sessions Neustarts überleben) + Warnung.
        3. Sonst: zufälliges Secret zur Laufzeit (sicher, aber Sessions überleben keinen Neustart).
        """
        if self.session_secret:
            if len(self.session_secret) < 32:
                raise ValueError(
                    "SESSION_SECRET ist zu kurz (min. 32 Zeichen). "
                    'Erzeugen mit: python -c "import secrets; print(secrets.token_hex(32))"'
                )
            self.session_secret_source = "env"
            return

        if self.telegram_bot_token and self.primary_api_key:
            seed = f"toktracker-session-{self.telegram_bot_token}-{self.primary_api_key}-{BASE_DIR}"
            self.session_secret = hashlib.sha256(seed.encode("utf-8")).hexdigest()
            self.session_secret_source = "derived"
            logger.warning(
                "SESSION_SECRET nicht gesetzt – Secret wird aus TELEGRAM_BOT_TOKEN + TIKTOK_API_KEY abgeleitet. "
                "Bitte ein eigenes SESSION_SECRET (32+ Zeichen) in der .env setzen."
            )
            return

        self.session_secret = secrets.token_hex(32)
        self.session_secret_source = "ephemeral"
        logger.warning(
            "SESSION_SECRET nicht gesetzt und keine Ableitungsquelle vorhanden – es wird ein zufälliges "
            "Laufzeit-Secret erzeugt. Alle Admin-Sessions werden bei jedem Neustart ungültig!"
        )

    @property
    def api_key_entries(self) -> List[ApiKeyEntry]:
        """Aktive API-Keys aus der Umgebung (Liste vor Legacy-Einzelkey)."""
        raw = (self.api_keys_raw or "").strip()
        if raw:
            return parse_api_key_entries(raw)
        return parse_api_key_entries(self.api_key)

    @property
    def primary_api_key(self) -> str:
        """Erster konfigurierter Key (Session-Ableitung & Service-zu-Service)."""
        entries = self.api_key_entries
        if entries:
            return entries[0].secret
        return (self.api_key or "").strip()

    @property
    def has_access_gate(self) -> bool:
        return self.access_gate == "whitelist"

    @property
    def has_redis(self) -> bool:
        return bool(self.redis_url)

    @property
    def has_tiktok_session(self) -> bool:
        return bool(self.tiktok_session_id)

    @property
    def has_tiklive_bridge(self) -> bool:
        return bool(self.tiklive_bridge_url)

    @property
    def effective_transport_mode(self) -> str:
        mode = (self.tiktok_transport_mode or "hybrid").strip().lower()
        return mode if mode in ("hybrid", "tiklive", "tiktoklive") else "hybrid"

    @property
    def has_sign_api_key(self) -> bool:
        return bool(self.tiktok_sign_api_key)

    @property
    def has_fallback_sign_url(self) -> bool:
        return bool(self.tiktok_fallback_sign_url)

    @property
    def effective_ws_proxy(self) -> Optional[str]:
        """WS-Proxy mit Fallback auf den HTTP-Proxy (falls nur einer konfiguriert ist)."""
        return self.tiktok_ws_proxy or self.tiktok_web_proxy

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key_entries)

    @property
    def env_allowed_telegram_ids(self) -> Set[int]:
        ids: Set[int] = set()
        for item in _parse_csv_list(self.telegram_allowed_users_raw):
            clean = item.lstrip("@").strip()
            if clean.lstrip("-").isdigit():
                ids.add(int(clean))
        if self.telegram_chat_id and self.telegram_chat_id.lstrip("-").isdigit():
            cid = int(self.telegram_chat_id)
            if cid > 0:
                ids.add(cid)
        return ids

    @property
    def env_allowed_telegram_usernames(self) -> Set[str]:
        names: Set[str] = set()
        for item in _parse_csv_list(self.telegram_allowed_users_raw):
            clean = item.lstrip("@").strip().lower()
            if clean and not clean.lstrip("-").isdigit():
                names.add(clean)
        return names

    def public_summary(self) -> dict:
        """Gibt eine sichere, maskierte Übersicht für das Dashboard/Diagnose-JSON zurück."""
        return {
            "env_file_loaded": os.path.exists(ENV_PATH),
            "service_role": self.service_role,
            "app_timezone": self.app_timezone,
            "has_redis": self.has_redis,
            # "db_engine" bleibt als stabiler Diagnose-Schlüssel erhalten
            # (Mini-App/Health-Output lesen ihn), liefert aber immer "mariadb".
            "db_engine": "mariadb",
            "db_target": f"{self.mysql_user}@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}",
            "has_tiktok_session": self.has_tiktok_session,
            "tiktok_session_masked": _mask_secret(self.tiktok_session_id),
            "tiktok_target_idc": self.tiktok_target_idc if self.has_tiktok_session else "",
            "has_sign_api_key": self.has_sign_api_key,
            "has_fallback_sign_url": self.has_fallback_sign_url,
            "tiktok_transport_mode": self.effective_transport_mode,
            "has_tiklive_bridge": self.has_tiklive_bridge,
            "sign_api_key_masked": _mask_secret(self.tiktok_sign_api_key),
            "access_gate": self.access_gate,
            "landing_page_enabled": self.landing_page_enabled,
            "api_only": self.api_only,
            "has_api_key_protection": self.has_api_key,
            "api_key_count": len(self.api_key_entries),
            "api_key_query_allowed": self.allow_api_key_query,
            "api_docs_enabled": self.enable_api_docs,
            "api_analytics_enabled": self.api_analytics_enabled,
            "api_analytics_sample_rate": self.api_analytics_sample_rate,
            "session_secret_source": self.session_secret_source,
            "session_cookie_secure": self.session_cookie_secure,
            "trust_proxy_headers": self.trust_proxy_headers,
            "has_web_proxy": bool(self.tiktok_web_proxy),
            "has_ws_proxy": bool(self.effective_ws_proxy),
            "ws_proxy_source": (
                "TIKTOK_WS_PROXY"
                if self.tiktok_ws_proxy
                else ("TIKTOK_WEB_PROXY" if self.tiktok_web_proxy else "")
            ),
            "tiktok_stall_timeout": self.tiktok_stall_timeout,
            "tiktok_reconnect_base": self.tiktok_reconnect_base,
            "tiktok_reconnect_max": self.tiktok_reconnect_max,
            "tiktok_session_grace": self.tiktok_session_grace,
            "tiktok_sign_cooldown": self.tiktok_sign_cooldown,
            "tiktok_sign_cooldown_max": self.tiktok_sign_cooldown_max,
            "tiktok_sign_min_interval": self.tiktok_sign_min_interval,
            "tiktok_poll_min_interval": self.tiktok_poll_min_interval,
            "live_alert_min_offline_minutes": self.live_alert_min_offline_minutes,
            "has_telegram_config": bool(self.telegram_bot_token),
            "telegram_access_mode": self.telegram_access_mode,
            "telegram_webapp_url": self.telegram_webapp_url,
            "miniapp_enabled": self.miniapp_enabled,
        }

    def resolve_public_base_url(self) -> str:
        """Ermittelt die öffentliche Basis-URL (inkl. APP_BASE_PATH), falls konfiguriert."""
        from urllib.parse import urlparse

        explicit = (self.app_public_url or "").strip().rstrip("/")
        if explicit.startswith(("http://", "https://")):
            return explicit

        webapp = (self.telegram_webapp_url or "").strip()
        if webapp.startswith(("http://", "https://")):
            parsed = urlparse(webapp)
            if parsed.scheme and parsed.netloc:
                prefix = (self.app_base_path or "").strip()
                if not prefix and parsed.path:
                    path_clean = parsed.path.rstrip("/")
                    for suffix in ("/public", "/panel", "/miniapp", "/app", "/webapp"):
                        if path_clean.endswith(suffix):
                            path_clean = path_clean[: -len(suffix)]
                            break
                    prefix = path_clean
                if prefix and not prefix.startswith("/"):
                    prefix = "/" + prefix
                prefix = prefix.rstrip("/")
                return f"{parsed.scheme}://{parsed.netloc}{prefix}"
        return ""


config = AppConfig()
# Muss vor dem ersten datetime.now() laufen – shared.config wird von allen
# Services (App, Ingest, Bot, Scheduler) zuerst importiert.
apply_timezone(config.app_timezone)
