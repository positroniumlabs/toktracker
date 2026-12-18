import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import random
import re
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from config import config
from database import (
    authenticate_web_user,
    build_streamer_bot_report,
    check_telegram_user_access,
    create_streamer_group,
    delete_streamer,
    delete_streamer_group,
    get_account_setup_context,
    get_analytics_data,
    get_api_analytics_overview,
    get_battle_details,
    get_battle_stats,
    get_battles_list,
    get_chat_analysis,
    get_chat_export_data,
    get_chat_messages,
    get_dashboard_overview,
    get_db,
    get_donor_details,
    get_donor_radar_data,
    get_live_streamers,
    get_network_loyalty_and_overlap,
    get_recent_whale_gifts,
    get_settings,
    get_site_analytics_overview,
    get_stream_sessions,
    get_streamer_by_id_or_username,
    get_streamer_detail,
    get_streamer_group,
    get_telegram_access_mode,
    init_db,
    list_revenue_profiles,
    list_streamer_groups,
    record_api_call,
    record_bot_session,
    record_gift_event,
    record_page_view,
    revenue_profile_summary,
    save_donor_crm,
    seed_demo_data,
    set_streamer_group_members,
    toggle_donor_vip,
    update_streamer_group,
    upsert_streamer,
)
from routers.access import router as access_router
from routers.account_requests import router as account_requests_router
from routers.alerts import router as alerts_router
from routers.api_keys import router as api_keys_router
from routers.collages import router as collages_router
from routers.exports import router as exports_router
from routers.revenue import router as revenue_router
from routers.system import router as system_router
from schemas import (
    DailyBotReportResponse,
    DonorCRMUpdateRequest,
    GiftCreateRequest,
    MiniAppAuthRequest,
    MiniAppVerifyCodeRequest,
    PasswordLoginPayload,
    StreamerCreateRequest,
    StreamerGroupCreateRequest,
    StreamerGroupMembersRequest,
    StreamerGroupUpdateRequest,
    StreamerReportCard,
    TrackActionRequest,
)
from shared.access_gate import is_exempt_path, session_grants_access, wants_json
from shared.api_deps import (
    extract_session_token,
    match_configured_api_key,
    provided_api_key,
    require_permission,
    resolve_access_payload,
    session_payload_from_request,
    verify_admin_or_api_key,  # noqa: F401 - Re-Export für Abwärtskompatibilität
    verify_session_token,
)
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.bot_client import bot_client as telegram_bot_service
from shared.branding import brand_context
from shared.bus import get_bus
from shared.contracts import CHANNEL_SETTINGS_CHANGED
from shared.database import invalidate_settings_cache
from shared.monitor_client import monitor_client as monitor_manager
from shared.permissions import (
    ALL_PERMISSIONS,
    BOT_COMMAND_LABELS,
    BOT_COMMAND_PERMISSIONS,
    PERM_ANALYTICS_VIEW,
    PERM_API_KEYS_MANAGE,
    PERM_CHATINTEL_VIEW,
    PERM_CRM_EDIT,
    PERM_EXPORT_DOWNLOAD,
    PERM_GIFTS_BOOK,
    PERM_PUBLIC_VIEW,
    PERM_RADAR_VIEW,
    PERM_REPORTS_SEND,
    PERM_SETTINGS_MANAGE,
    PERM_STREAMERS_MANAGE,
    PERM_SYSTEM_VIEW,
    PERM_USERS_MANAGE,
    PERMISSION_LABELS,
    ROLE_ADMIN,
    ROLE_LABELS,
    ROLE_MODERATOR,
    ROLE_PERMISSIONS,
    ROLE_USER,
    ROLE_VIEWER,
    ROLES,
    has_permission,
    is_blocked,
    normalize_role,
    role_label,
    session_permissions,
)
from shared.privacy import apply_public_privacy, mask_donor_rows
from shared.ratelimit import check_rate_limit, reset_rate_limit
from shared.version import __version__
from system_service import get_system_health
from telegram_service import (
    generate_full_report_data,
)
from telegram_service import (
    telegram_bot_service as _raw_telegram_bot_service,
)
from tiktok_service import (
    TIKTOKLIVE_AVAILABLE,
    UVLOOP_AVAILABLE,
    fetch_tiktok_user_info,
)
from tiktok_service import (
    monitor_manager as _raw_monitor_manager,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Einheitliches Logging: ohne Handler verschluckt Python INFO/WARNING aus eigenen
# Modulen (uvicorn konfiguriert nur seine eigenen Logger).
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    )

# httpx/httpcore loggen jede Request-URL auf INFO. Die Telegram-Bot-API-URL
# enthält den Bot-Token – der landet damit im Klartext in den Container-Logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("toktracker.api")

TIKTOK_GIFT_CATALOG = [
    {"id": 5655, "name": "Rose", "diamonds": 1},
    {"id": 5487, "name": "Finger Heart", "diamonds": 5},
    {"id": 5879, "name": "Doughnut", "diamonds": 30},
    {"id": 6104, "name": "Cap", "diamonds": 99},
    {"id": 5658, "name": "Corgi", "diamonds": 299},
    {"id": 5585, "name": "Money Gun", "diamonds": 500},
    {"id": 5827, "name": "Galaxy", "diamonds": 1000},
    {"id": 6267, "name": "Whale Diving", "diamonds": 2150},
    {"id": 5660, "name": "Sports Car", "diamonds": 7000},
    {"id": 6427, "name": "Sunset Speedway", "diamonds": 10000},
    {"id": 6369, "name": "Falcon", "diamonds": 10999},
    {"id": 7123, "name": "Dragon Flame", "diamonds": 26999},
    {"id": 5997, "name": "Lion", "diamonds": 29999},
    {"id": 9999, "name": "TikTok Universe", "diamonds": 44999},
]


class TelegramLoginRequestPayload(BaseModel):
    identifier: Optional[str] = None


class TelegramLoginVerifyPayload(BaseModel):
    code: str = Field(..., min_length=4, max_length=64)
    challenge_id: str = Field(..., min_length=8, max_length=64)
    client_token: str = Field(..., min_length=16, max_length=128)


class TelegramWidgetAuthPayload(BaseModel):
    id: int = Field(..., description="Telegram User ID")
    first_name: str = Field("", description="Vorname")
    last_name: Optional[str] = Field(None, description="Nachname")
    username: Optional[str] = Field(None, description="Telegram @username")
    photo_url: Optional[str] = Field(None, description="Profilbild URL")
    auth_date: int = Field(..., description="Unix Timestamp der Authentifizierung")
    hash: str = Field(..., description="Kryptografische Signatur von Telegram")


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    """
    FastAPI Lifespan:
    1. Initialisiert die Datenbank (MariaDB/MySQL)
    2. Startet oder benachrichtigt Ingest-Worker für markierte Streamer
    3. Startet lokalen Bot (Monolith) oder verbindet Remote-Bus (Microservices)
    """
    _loop = asyncio.get_running_loop()
    logger.info(
        "TokTracker Event-Loop: %s (uvloop verfügbar: %s, Role: %s, Redis: %s, Session-Secret: %s)",
        type(_loop).__name__, UVLOOP_AVAILABLE, config.service_role, config.has_redis,
        config.session_secret_source,
    )

    if config.api_only:
        if not config.api_key_entries:
            logger.warning(
                "API_ONLY=1, aber kein API-Key konfiguriert – die API ist nur dann geschützt, "
                "wenn ACCESS_GATE=whitelist greift."
            )
        if not config.has_access_gate:
            logger.warning(
                "API_ONLY=1 und ACCESS_GATE=off – die API ist ohne API-Key öffentlich erreichbar."
            )

    init_db()
    with get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM streamers").fetchone()[0]
        if count == 0:
            seed_demo_data()

    if config.service_role in ("all", "monolith"):
        monitor_manager.set_local_manager(_raw_monitor_manager)
        telegram_bot_service.set_local_bot(_raw_telegram_bot_service)
        await asyncio.to_thread(monitor_manager.autostart_from_db)
        await telegram_bot_service.start()
    else:
        monitor_manager.set_local_manager(None)
        telegram_bot_service.set_local_bot(None)
        await asyncio.to_thread(monitor_manager.autostart_from_db)

    if config.has_redis:
        try:
            await get_bus().subscribe(CHANNEL_SETTINGS_CHANGED, lambda msg: invalidate_settings_cache())
        except Exception:
            pass

    yield

    if config.service_role in ("all", "monolith"):
        await telegram_bot_service.stop()
        monitor_manager.stop_all()


app = FastAPI(
    title="toktracker – Streamer Earnings & Bot API",
    description=(
        "toktracker Backend-Service zur Echtzeit-Erfassung von TikTokLive-Geschenken (Coins/Diamonds) "
        "mit öffentlichem User-Panel (/), Telegram-geschütztem Admin-Panel (/admin) und integriertem Telegram-Bot."
    ),
    version=__version__,
    lifespan=lifespan,
    # API-Doku nur bei expliziter Freigabe (ENABLE_API_DOCS=1) – reduziert die Angriffsfläche.
    docs_url="/docs" if config.enable_api_docs else None,
    redoc_url="/redoc" if config.enable_api_docs else None,
    openapi_url="/openapi.json" if config.enable_api_docs else None,
)

if not config.api_only:
    app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
    if os.path.isdir(os.path.join(BASE_DIR, "pictures")):
        app.mount("/pictures", StaticFiles(directory=os.path.join(BASE_DIR, "pictures")), name="pictures")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# Marken-Konstanten zentral in allen Templates verfügbar machen.
templates.env.globals.update(brand_context())
# Feature-Flags live aus der Config lesen (ermöglicht Tests/Umconfig ohne Neustart).
templates.env.globals["miniapp_enabled"] = lambda: config.miniapp_enabled


def _extract_client_ip(request: Request) -> str:
    """Ermittelt die Client-IP. Proxy-Header werden nur bei TRUST_PROXY_HEADERS=1 ausgewertet."""
    if config.trust_proxy_headers:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[-1].strip()
        x_real = request.headers.get("x-real-ip")
        if x_real:
            return x_real.strip()
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def _request_is_https(request: Optional[Request]) -> bool:
    """Erkennt HTTPS auch hinter dem Nginx-Reverse-Proxy (X-Forwarded-Proto)."""
    if request is None:
        return False
    if request.url.scheme == "https":
        return True
    if not config.trust_proxy_headers:
        return False
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[-1].strip().lower() == "https"


def _cookie_secure_flag(request: Optional[Request]) -> bool:
    setting = config.session_cookie_secure
    if setting in ("1", "true", "yes", "on", "always"):
        return True
    if setting in ("0", "false", "no", "off"):
        return False
    return _request_is_https(request)


# Starke Referenzen auf Hintergrund-Tasks: verhindert, dass der GC laufende
# Analytics-Writes (record_page_view/record_api_call) vorzeitig einsammelt.
_BACKGROUND_TASKS: set = set()
_RECENT_ANALYTICS: Dict[str, float] = {}
_RECENT_ANALYTICS_LOCK = threading.Lock()
_ANALYTICS_DEDUPE_SECONDS = 60.0


def _spawn_bg(coro: Any) -> None:
    """Startet einen Hintergrund-Task mit Fehler-Logging und ohne GC-Risiko."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)

    def _done(finished: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is not None:
            logger.warning("Hintergrund-Task fehlgeschlagen: %s", exc)

    task.add_done_callback(_done)


def _should_track_analytics(key: str) -> bool:
    """
    Dedupliziert identische Analytics-Events innerhalb eines kurzen Fensters.
    Verhindert, dass Polling/Reloads die DB mit identischen Zeilen fluten.
    """
    now = time.monotonic()
    with _RECENT_ANALYTICS_LOCK:
        last = _RECENT_ANALYTICS.get(key)
        if last is not None and (now - last) < _ANALYTICS_DEDUPE_SECONDS:
            return False
        _RECENT_ANALYTICS[key] = now
        if len(_RECENT_ANALYTICS) > 4096:
            cutoff = now - _ANALYTICS_DEDUPE_SECONDS
            for k in [k for k, ts in _RECENT_ANALYTICS.items() if ts < cutoff]:
                _RECENT_ANALYTICS.pop(k, None)
        return True


def _rate_limited(bucket: str, limit: int, window_seconds: int):
    """
    FastAPI-Dependency für Brute-Force-Schutz auf Auth-Endpunkten.
    Zähler liegen im Bus (Redis/Memory), Schlüssel enthalten nur einen IP-Hash.
    """

    async def _guard(request: Request) -> None:
        result = await check_rate_limit(
            bucket,
            _extract_client_ip(request),
            limit,
            window_seconds,
            fail_closed=True,
        )
        if not result.allowed:
            logger.warning("Rate-Limit ausgelöst: bucket=%s hits=%s ip=%s", bucket, result.hits, _extract_client_ip(request))
            raise HTTPException(
                status_code=429,
                detail="Zu viele Anfragen. Bitte in einigen Minuten erneut versuchen.",
                headers={"Retry-After": str(result.retry_after or window_seconds)},
            )

    return _guard


AUTH_LIMIT_WINDOW = 15 * 60  # 15 Minuten


def _detect_device_type(user_agent: str) -> str:
    ua = (user_agent or "").lower()
    if any(b in ua for b in ["bot", "spider", "crawler", "crawl", "slurp", "googlebot", "bingbot", "yandex"]):
        return "bot"
    if "ipad" in ua or "tablet" in ua:
        return "tablet"
    if any(m in ua for m in ["mobile", "android", "iphone", "ipod", "windows phone"]):
        return "mobile"
    return "desktop"


@app.middleware("http")
async def track_page_views_middleware(request: Request, call_next):
    start_time = time.time()
    response = await call_next(request)
    duration_ms = (time.time() - start_time) * 1000.0

    path = request.url.path
    # Kontoanträge und Einmal-Links sind sicherheitsrelevant und werden
    # bewusst weder als Page-View noch als API-Call mit Query/Referrer gespeichert.
    if path.startswith(("/account/", "/api/account", "/api/v1/account")):
        return response
    if request.method == "GET" and not path.startswith((
        "/static", "/pictures", "/api", "/docs", "/openapi", "/redoc", "/favicon.ico"
    )):
        try:
            client_ip = _extract_client_ip(request)
            salt = config.session_secret or "toktracker_salt_2026"
            visitor_hash = hashlib.sha256(f"{client_ip}:{salt}".encode("utf-8")).hexdigest()[:20]
            ua = request.headers.get("user-agent", "")
            dev_type = _detect_device_type(ua)
            ref = request.headers.get("referer", "")

            if _should_track_analytics(f"pv:{visitor_hash}:{path}:{response.status_code}"):
                _spawn_bg(
                    asyncio.to_thread(
                        record_page_view,
                        path=path,
                        visitor_hash=visitor_hash,
                        user_agent=ua,
                        device_type=dev_type,
                        referrer=ref,
                        status_code=response.status_code,
                        response_time_ms=duration_ms,
                    )
                )
        except Exception:
            pass
    elif path.startswith(("/api", "/api/v1")):
        if not config.api_analytics_enabled:
            return response
        try:
            ref = request.headers.get("referer", "")
            host = request.headers.get("host", "").lower()
            ua = request.headers.get("user-agent", "")
            ua_lower = ua.lower()
            sec_site = request.headers.get("sec-fetch-site", "").lower()

            x_api_key = request.headers.get("x-api-key", "").strip()
            query_api_key = request.query_params.get("api_key", "").strip()
            auth_header = request.headers.get("authorization", "").strip()
            session_cookie = request.cookies.get("toktracker_admin_session", "")
            x_admin_sess = request.headers.get("x-admin-session", "")

            # 1. Auth-Klassifikation
            if x_api_key or query_api_key:
                auth_type = "api_key"
                provided_k = x_api_key or query_api_key
                api_key_name = match_configured_api_key(provided_k) or "custom"
            elif auth_header.lower().startswith("bearer "):
                auth_type = "bearer"
                api_key_name = ""
            elif session_cookie or x_admin_sess:
                auth_type = "session"
                api_key_name = ""
            else:
                auth_type = "none"
                api_key_name = ""

            # 2. Externe vs Interne Erkennung
            # Skripte/CLI-Tools, API-Keys oder Aufrufe von außerhalb (ohne App-Referer) gelten als extern.
            is_cli_or_script = any(tool in ua_lower for tool in (
                "curl", "wget", "python", "postman", "aiohttp", "httpx",
                "go-http-client", "node-fetch", "axios", "insomnia", "httpie", "powershell"
            ))

            is_external = 1
            if auth_type in ("api_key", "bearer") or is_cli_or_script:
                is_external = 1
            elif ref:
                try:
                    ref_netloc = urllib.parse.urlparse(ref).netloc.lower()
                    if ref_netloc and (ref_netloc == host or ref_netloc.split(":")[0] == host.split(":")[0]):
                        # Aufruf aus dem internen Browser-Frontend
                        is_external = 0
                except Exception:
                    pass
            elif not ref and not is_cli_or_script and "mozilla" in ua_lower and sec_site == "same-origin":
                is_external = 0

            # Internes Polling und UI-Updates überspringen, um DB und Event-Loop nicht mit Writes zu fluten
            is_internal_poll = (is_external == 0 and (
                path.startswith((
                    "/api/overview", "/api/v1/overview",
                    "/api/public/overview", "/api/v1/public/overview",
                    "/api/chat-logs", "/api/v1/chat-logs",
                    "/api/site-analytics", "/api/v1/site-analytics",
                    "/api/chat-intelligence", "/api/v1/chat-intelligence",
                    "/api/radar", "/api/v1/radar",
                    "/api/notifications", "/api/v1/notifications",
                ))
                or path in ("/api/health", "/api/v1/health", "/favicon.ico")
            ))

            if not is_internal_poll and random.random() < config.api_analytics_sample_rate:
                client_ip = _extract_client_ip(request)
                salt = config.session_secret or "toktracker_salt_2026"
                ip_hash = hashlib.sha256(f"{client_ip}:{salt}".encode("utf-8")).hexdigest()[:20]

                # Sensible Query-Parameter wie Passwörter/API-Keys im Log maskieren
                q_str = str(request.url.query)
                if q_str:
                    q_str = re.sub(r'(api_key=[^&]{3})[^&]+', r'\1***', q_str)
                    q_str = re.sub(r'(password=[^&]{2})[^&]+', r'\1***', q_str)
                    q_str = re.sub(r'(token=[^&]{3})[^&]+', r'\1***', q_str)

                # record_api_call puffert nur noch (Queue), der Hintergrund-
                # Writer schreibt die Einträge gebündelt in die DB.
                record_api_call(
                    endpoint=path,
                    method=request.method,
                    status_code=response.status_code,
                    response_time_ms=duration_ms,
                    client_ip=client_ip,
                    ip_hash=ip_hash,
                    user_agent=ua,
                    auth_type=auth_type,
                    api_key_name=api_key_name,
                    is_external=is_external,
                    query_params=q_str,
                )
        except Exception:
            pass

    return response


@app.middleware("http")
async def access_gate_middleware(request: Request, call_next):
    """
    Zugriffssperre (ACCESS_GATE=whitelist): Nur freigeschaltete Telegram-Nutzer
    bzw. Inhaber des API-Keys kommen an die App. Nicht freigeschaltete Besucher
    werden auf /login umgeleitet, API-Aufrufe erhalten 401.

    Als zuletzt registrierte Middleware liegt sie außerhalb der Analytics-Middleware:
    abgewiesene Anfragen erzeugen damit keine Page-View-/API-Log-Einträge.
    """
    if not config.has_access_gate:
        return await call_next(request)

    path = request.url.path
    # API-Only: Es existiert keine Weboberfläche. Nicht-API-Pfade antworten mit
    # 404 statt mit einem Login-Redirect (der dann selbst ins Leere liefe).
    if config.api_only and path != "/robots.txt" and not path.startswith("/api/"):
        return Response("Not Found", status_code=404)

    if not is_exempt_path(path):
        token = (
            request.cookies.get(AdminAuthManager.COOKIE_NAME)
            or request.headers.get("x-admin-session")
            or ""
        ).strip()
        if not token:
            authorization = request.headers.get("authorization", "")
            if authorization.lower().startswith("bearer "):
                token = authorization[7:].strip()

        allowed = session_grants_access(
            await asyncio.to_thread(verify_session_token, token)
        )

        if not allowed:
            provided_key = (
                request.headers.get("x-api-key")
                or (request.query_params.get("api_key") if config.allow_api_key_query else None)
                or ""
            ).strip()
            if provided_key:
                allowed = match_configured_api_key(provided_key) is not None

        if not allowed:
            if wants_json(path, request.headers.get("accept", "")):
                response = JSONResponse(
                    status_code=401,
                    content={
                        "detail": "Zugang nur für freigeschaltete Nutzer. Bitte über /login per Telegram anmelden.",
                        "access_gate": True,
                    },
                )
            else:
                target = path
                if request.url.query:
                    target = f"{path}?{request.url.query}"
                response = RedirectResponse(
                    url=_login_url(
                        error="Zugang nur für freigeschaltete Nutzer – bitte per Telegram anmelden.",
                        next_url=target,
                    ),
                    status_code=302,
                )
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            return response

    response = await call_next(request)
    # Solange die Sperre aktiv ist, soll nichts indexiert werden (Personendaten!).
    # Ausnahme: die öffentliche Infoseite unter "/" enthält keine Personendaten
    # und darf als Aushängeschild indexiert werden.
    if not (config.landing_page_enabled and request.url.path == "/"):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


def _normalize_base_path(value: Optional[str]) -> str:
    """Normalisiert einen URL-Prefix auf '/foo' bzw. '' für Root."""
    clean = (value or "").strip()
    if not clean or clean == "/":
        return ""
    return "/" + clean.strip("/")


@app.middleware("http")
async def base_path_middleware(request: Request, call_next):
    """
    Unterstützt Deployment unter einem Unterpfad (z.B. https://host/track).

    Der vorgeschaltete Proxy setzt dafür ``X-Forwarded-Prefix``. Aus
    Sicherheitsgründen wird nur der in ``APP_BASE_PATH`` konfigurierte Wert
    akzeptiert; fremde Präfixe werden ignoriert. Der Präfix wird vor der
    Zugriffssperre/Analytics aus dem Pfad entfernt, sodass alle bestehenden
    Routen unverändert funktionieren. Antwort-Redirects werden anschließend
    wieder mit dem Präfix versehen.

    ``scope["root_path"]`` bleibt bewusst leer: Starlette-Mounts (StaticFiles)
    berechnen ihren Unterpfad daraus und würden bei einem gesetzten root_path
    doppelte Pfadsegmente erhalten.
    """
    configured = _normalize_base_path(config.app_base_path)
    forwarded = _normalize_base_path(request.headers.get("x-forwarded-prefix", ""))
    prefix = configured if configured and forwarded == configured else ""

    request.state.base_path = prefix

    path = request.scope.get("path", "")
    new_path = path
    if prefix:
        if path == prefix:
            new_path = "/"
        elif path.startswith(prefix + "/"):
            new_path = path[len(prefix):]
        if new_path != path:
            request.scope["path"] = new_path
            request.scope["raw_path"] = new_path.encode("utf-8")

    if new_path.startswith("/api/miniapp") and not config.miniapp_enabled:
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    response = await call_next(request)

    if prefix:
        location = response.headers.get("location")
        if (
            location
            and location.startswith("/")
            and not location.startswith("//")
            and not location.startswith(prefix + "/")
            and location != prefix
        ):
            response.headers["location"] = prefix + location
    return response


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path.rstrip("/")
    is_miniapp = path == "/miniapp" or path.endswith("/miniapp")
    frame_ancestors = (
        "https://web.telegram.org https://webk.telegram.org https://*.telegram.org"
        if is_miniapp
        else "'none'"
    )

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if is_miniapp:
        # Telegram Web bindet die Mini-App als Cross-Origin-Frame ein.
        if "X-Frame-Options" in response.headers:
            del response.headers["X-Frame-Options"]
    else:
        response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "media-src 'self' https:; "
        "frame-src https://oauth.telegram.org https://telegram.org; "
        f"frame-ancestors {frame_ancestors}; "
        "base-uri 'self'; "
        "form-action 'self'",
    )
    if _request_is_https(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.url.path.startswith(
        ("/api/auth", "/api/miniapp/auth", "/api/account", "/api/v1/account", "/account/")
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Lesen und Schreiben beim Spender-Radar bewusst trennen.
verify_radar_access = require_permission(PERM_RADAR_VIEW)
verify_radar_write_access = require_permission(PERM_CRM_EDIT)
verify_chat_intelligence_access = require_permission(PERM_CHATINTEL_VIEW)


def _redirect_for_role(role: Optional[str]) -> str:
    clean_role = normalize_role(role)
    if clean_role == ROLE_ADMIN:
        return "/admin"
    if clean_role == ROLE_MODERATOR:
        return "/stats"
    return "/public"


def _safe_next_path(value: Optional[str]) -> Optional[str]:
    """
    Validiert einen ``next``-Parameter und liefert einen app-internen Pfad.

    Erlaubt werden ausschließlich absolute Pfade innerhalb der App (``/foo``).
    Protokoll-relative URLs (``//evil``), externe URLs, Backslashes und
    Steuerzeichen werden verworfen (Open-Redirect-Schutz). Ein bereits
    enthaltener ``APP_BASE_PATH`` (z.B. ``/track/chat-intelligence``) wird
    entfernt, damit der Pfad nicht doppelt präfigiert wird.
    """
    raw = (value or "").strip()
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return None
    if "\\" in raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return None

    path = parsed.path or "/"
    prefix = _normalize_base_path(config.app_base_path)
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        path = path[len(prefix):] or "/"

    result = path
    if parsed.query:
        result += f"?{parsed.query}"
    return result


def _resolve_post_login_redirect(next_value: Optional[str], role: Optional[str]) -> str:
    """Ziel nach erfolgreichem Login: validiertes ``next`` oder Rollen-Startseite."""
    return _safe_next_path(next_value) or _redirect_for_role(role)


def _identity_from_session(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Einheitliche Identitäts-/Rechte-Antwort für /api/auth/me und die Mini-App."""
    if not payload:
        return {
            "authenticated": False,
            "auth_type": None,
            "auth_provider": None,
            "is_admin": False,
            "is_whitelisted": False,
            "role": None,
            "permissions": [PERM_PUBLIC_VIEW],
            "admin_label": None,
            "exp": None,
        }

    role = normalize_role(payload.get("role"))
    blocked = is_blocked(payload.get("is_allowed", True))
    return {
        "authenticated": True,
        "auth_type": "session",
        "auth_provider": payload.get("auth_provider") or ("telegram" if payload.get("telegram_id") is not None else "delegated"),
        "is_admin": role == ROLE_ADMIN and not blocked,
        "is_whitelisted": role in (ROLE_USER, ROLE_MODERATOR, ROLE_ADMIN) and not blocked,
        "role": role,
        "permissions": sorted(session_permissions(payload)),
        "admin_label": payload.get("sub", "admin"),
        "exp": payload.get("exp"),
    }


def _telegram_bot_username(tg_diag: Dict[str, Any]) -> str:
    """Liefert einen echten konfigurierten bzw. von getMe gemeldeten Bot-Namen."""
    configured = str(config.telegram_bot_username or "").strip().lstrip("@")
    diagnostic = str(tg_diag.get("bot_username") or "").strip().lstrip("@")
    return configured or diagnostic


def _login_url(error: Optional[str] = None, next_url: Optional[str] = None) -> str:
    """Baut eine Login-URL mit optionaler Fehlermeldung und Rücksprungziel."""
    params: Dict[str, str] = {}
    safe_next = _safe_next_path(next_url)
    if safe_next:
        params["next"] = safe_next
    if error:
        params["error"] = error
    return "/login" + (f"?{urllib.parse.urlencode(params)}" if params else "")


def _set_admin_session_cookie(
    response: Response,
    admin_label: str,
    request: Optional[Request] = None,
    token: Optional[str] = None,
    role: str = ROLE_ADMIN,
    is_allowed: bool = True,
    telegram_id: Optional[int] = None,
    web_user_id: Optional[int] = None,
) -> None:
    session_token = token or admin_auth_manager.create_session_token(
        admin_label=admin_label,
        role=role,
        is_allowed=is_allowed,
        telegram_id=telegram_id,
        web_user_id=web_user_id,
    )
    response.set_cookie(
        key=AdminAuthManager.COOKIE_NAME,
        value=session_token,
        max_age=(
            admin_auth_manager.session_ttl_seconds()
            if telegram_id is not None or web_user_id is not None
            else AdminAuthManager.DELEGATED_SESSION_TTL_SECONDS
        ),
        httponly=True,
        secure=_cookie_secure_flag(request),
        samesite="lax",
        path="/",
    )


def _enrich_streamer_card(streamer_row: Dict[str, Any], hours: int) -> StreamerReportCard:
    uname = streamer_row["username"]
    is_tracking = monitor_manager.is_tracking(uname)
    diag = monitor_manager.get_worker_diagnostics(uname)
    worker_state = diag["state"] if diag else ("live" if streamer_row.get("is_live") else "stopped")
    card_dict = build_streamer_bot_report(
        streamer_row=streamer_row,
        hours=hours,
        is_tracking_active=is_tracking,
        worker_state=worker_state,
    )
    return StreamerReportCard(**card_dict)


# =====================================================================
# 1. TOKTRACKER WEB-INTERFACE: PUBLIC PANEL (/), LOGIN (/login) & ADMIN (/admin)
# =====================================================================

def ui_route(path: str, **kwargs: Any):
    """
    Registriert eine HTML-Seite nur außerhalb des API-Only-Modus.

    Im API-Only-Betrieb existiert die Route gar nicht – Requests laufen ins 404,
    statt eine UI zu rendern oder auf /login umzuleiten.
    """

    def decorator(func: Any) -> Any:
        if not config.api_only:
            app.add_api_route(path, func, **kwargs)
        return func

    return decorator


@ui_route("/", response_class=HTMLResponse, include_in_schema=False)
def start_page(request: Request):
    """
    Öffentliche Infoseite unter "/".

    Ist die Landingpage deaktiviert, wird wie zuvor das öffentliche Live-Panel
    ausgeliefert (und unterliegt dann wieder der Zugriffssperre).
    """
    if not config.landing_page_enabled:
        return public_panel(request)

    tg_diag = telegram_bot_service.get_diagnostics()
    bot_uname = _telegram_bot_username(tg_diag)
    return templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            "telegram_bot_username": bot_uname,
            "telegram_state": tg_diag.get("state") or "offline",
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "access_gate": config.access_gate,
        },
    )


@ui_route("/public", response_class=HTMLResponse, include_in_schema=False)
@ui_route("/panel", response_class=HTMLResponse, include_in_schema=False)
def public_panel(request: Request):
    """
    Öffentliches User-Panel (/public, /panel) für Zuschauer (Read-Only).
    """
    init_db()
    tg_diag = telegram_bot_service.get_diagnostics()
    bot_uname = _telegram_bot_username(tg_diag)
    settings = get_settings()
    banner_btn_url = (settings.get("public_banner_btn_url") or "").strip()
    if not banner_btn_url and bot_uname:
        banner_btn_url = f"https://t.me/{bot_uname}"

    public_banner = {
        "enabled": bool(settings.get("public_banner_enabled")),
        "title": settings.get("public_banner_title") or "Exklusive Whitelist-Features & Chat-Intelligence",
        "text": settings.get("public_banner_text") or "",
        "style": settings.get("public_banner_style") or "highlight",
        "btn_text": settings.get("public_banner_btn_text") or "Whitelist anfragen ↗",
        "btn_url": banner_btn_url,
    }

    session_payload = session_payload_from_request(request)
    return templates.TemplateResponse(
        request=request,
        name="public.html",
        context={
            "telegram_bot_username": bot_uname,
            "telegram_state": tg_diag.get("state") or "offline",
            "public_banner": public_banner,
            "role": normalize_role(session_payload.get("role")) if session_payload else None,
            "can_view_stats": has_permission(session_payload, PERM_ANALYTICS_VIEW),
            "can_view_radar": has_permission(session_payload, PERM_RADAR_VIEW),
            "can_view_chatintel": has_permission(session_payload, PERM_CHATINTEL_VIEW),
            "is_admin": normalize_role(session_payload.get("role")) == ROLE_ADMIN if session_payload else False,
        },
    )


@ui_route("/miniapp", response_class=HTMLResponse, include_in_schema=False)
@ui_route("/webapp", response_class=HTMLResponse, include_in_schema=False)
@ui_route("/app", response_class=HTMLResponse, include_in_schema=False)
async def miniapp_page(request: Request):
    """
    Mobile-First Telegram Mini-App & WebApp (/miniapp).

    Die Mini-App ist eingefroren (Legacy). Bei ``MINIAPP_ENABLED=0`` (Default)
    leiten alle Einstiegspfade auf das responsive Web-Panel um. Der alte
    Telegram-WebApp-Link bleibt damit funktionsfähig, ohne die Mini-App weiter
    als Standardoberfläche zu bewerben.
    """
    if not config.miniapp_enabled:
        return RedirectResponse(url=_login_url(next_url="/public"), status_code=302)

    tg_diag = telegram_bot_service.get_diagnostics()
    bot_username = _telegram_bot_username(tg_diag)
    return templates.TemplateResponse(
        request=request,
        name="miniapp.html",
        context={
            "telegram_bot_username": f"@{bot_username}" if bot_username else "",
            "telegram_state": tg_diag.get("state") or "offline",
            "webapp_url": config.telegram_webapp_url or "",
        },
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    """Während der Sperre: alles verbieten. Sonst: Indexierung erlauben."""
    if config.api_only:
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")
    if config.has_access_gate:
        if config.landing_page_enabled:
            # Nur die exakte Startseite freigeben, den Rest der App sperren.
            return Response(
                "User-agent: *\nAllow: /$\nDisallow: /\n",
                media_type="text/plain",
            )
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")
    return Response("User-agent: *\nAllow: /\n", media_type="text/plain")


@ui_route("/login", response_class=HTMLResponse, include_in_schema=False)
async def admin_login_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """Login-Seite (/login) für Telegram- und lokale Web-Konten."""
    next_value = request.query_params.get("next")
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if session_payload:
        return RedirectResponse(
            url=_resolve_post_login_redirect(next_value, session_payload.get("role")),
            status_code=302,
        )

    tg_diag = telegram_bot_service.get_diagnostics()
    bot_username = _telegram_bot_username(tg_diag)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "telegram_bot_username": bot_username,
            "telegram_oauth_configured": bool(config.telegram_bot_token and bot_username),
            "telegram_state": tg_diag.get("state") or "offline",
            "has_admin_password": bool(config.admin_password),
            "local_login_enabled": True,
            "error_message": request.query_params.get("error", ""),
            "next_url": _safe_next_path(next_value) or "",
        },
    )


@ui_route("/account/request", response_class=HTMLResponse, include_in_schema=False)
def account_request_page(request: Request):
    """Öffentlicher Antrag für ein lokales Web-Konto."""
    bot_username = str(config.telegram_bot_username or "").strip().lstrip("@")
    response = templates.TemplateResponse(
        request=request,
        name="account_request.html",
        context={
            "telegram_bot_username": bot_username,
            "telegram_configured": bool(config.telegram_bot_token and bot_username),
        },
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@ui_route("/account/setup", response_class=HTMLResponse, include_in_schema=False)
def account_setup_page(request: Request):
    """Passwort-Setup über einen einmaligen, kurzlebigen Link."""
    token = (request.query_params.get("token") or "").strip()
    setup_context: Optional[Dict[str, Any]] = None
    setup_error = ""
    if token:
        try:
            init_db()
            setup_context = get_account_setup_context(token)
        except ValueError as exc:
            setup_error = str(exc)
        except Exception as exc:
            logger.warning("Setup-Kontext konnte nicht geladen werden: %s", type(exc).__name__)
            setup_error = "Der Einmal-Link ist vorübergehend nicht verfügbar."
    else:
        setup_error = "Der Einmal-Link ist ungültig oder unvollständig."

    response = templates.TemplateResponse(
        request=request,
        name="account_setup.html",
        context={
            "setup_username": (setup_context or {}).get("username", ""),
            "setup_expires_at": (setup_context or {}).get("expires_at", ""),
            "setup_error": setup_error,
            "setup_valid": setup_context is not None,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _is_same_origin_request(request: Request) -> bool:
    """
    Grober CSRF-Schutz für zustandsändernde GET-Aufrufe (z.B. /logout):
    - `Sec-Fetch-Site` wird von allen modernen Browsern gesetzt.
    - Fehlt der Header (ältere Clients, CLI), wird der Referer geprüft.
    """
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site:
        return site in ("same-origin", "none")
    referer = (request.headers.get("referer") or "").strip()
    if not referer:
        return True  # direkte Navigation/Bookmark (kein Cross-Site-Kontext erkennbar)
    host = (request.headers.get("host") or "").strip().lower()
    ref_host = urllib.parse.urlparse(referer).netloc.lower()
    return bool(ref_host) and ref_host == host


@app.post("/logout", include_in_schema=False)
@app.post("/api/auth/logout", tags=["Admin Authentication"], summary="Meldet die Admin-Session ab")
async def admin_logout_post():
    response = JSONResponse({"ok": True})
    response.delete_cookie(key=AdminAuthManager.COOKIE_NAME, path="/")
    return response


@app.get("/logout", include_in_schema=False)
async def admin_logout(request: Request):
    if not _is_same_origin_request(request):
        # Cross-Site-Logout verhindern (CSRF), ohne die Session zu löschen.
        return RedirectResponse(url="/login", status_code=302)
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(key=AdminAuthManager.COOKIE_NAME, path="/")
    return response


@ui_route("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_console(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Geschütztes Admin-Panel (/admin). Leitet ohne gültige Telegram-Session auf /login weiter.
    """
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/admin"), status_code=302)
    if normalize_role(session_payload.get("role")) != ROLE_ADMIN or is_blocked(session_payload.get("is_allowed", True)):
        return RedirectResponse(url=_redirect_for_role(session_payload.get("role")), status_code=302)

    init_db()
    await asyncio.to_thread(monitor_manager.autostart_from_db)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "gift_catalog": TIKTOK_GIFT_CATALOG,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "TELEGRAM"),
            "role": normalize_role(session_payload.get("role")),
            "role_label": role_label(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": True,
            "docs_enabled": config.enable_api_docs,
        },
    )


@ui_route("/access", response_class=HTMLResponse, include_in_schema=False)
def access_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Dedizierte Verwaltung von Whitelist, offenen Anfragen und Rollen.

    Die Seite bündelt die bestehenden Telegram-Nutzer-Endpunkte und zeigt die
    zentrale Rechte-Matrix inklusive der bot.*-Capabilities an. Schreibzugriffe
    laufen weiterhin über die serverseitig geschützten APIs.
    """
    session_payload = verify_session_token(toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/access"), status_code=302)
    if not has_permission(session_payload, PERM_USERS_MANAGE):
        return RedirectResponse(url=_redirect_for_role(session_payload.get("role")), status_code=302)

    init_db()

    role_columns = [
        {
            "value": role,
            "label": ROLE_LABELS[role],
            "permissions": ROLE_PERMISSIONS[role],
        }
        for role in ROLES
    ]
    web_permissions = [
        {"key": permission, "label": PERMISSION_LABELS.get(permission, permission)}
        for permission in sorted(ALL_PERMISSIONS)
        if not permission.startswith("bot.")
    ]
    bot_permissions = [
        {"key": permission, "label": PERMISSION_LABELS.get(permission, permission)}
        for permission in sorted(ALL_PERMISSIONS)
        if permission.startswith("bot.")
    ]
    bot_commands = []
    for command, required in BOT_COMMAND_PERMISSIONS.items():
        allowed_roles = [
            role
            for role in ROLES
            if required is None or required in ROLE_PERMISSIONS[role]
        ]
        bot_commands.append(
            {
                "command": command,
                "label": BOT_COMMAND_LABELS.get(command, f"/{command}"),
                "permission": required,
                "roles": [ROLE_LABELS[role] for role in allowed_roles],
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="access.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "gift_catalog": TIKTOK_GIFT_CATALOG,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "TELEGRAM"),
            "role": normalize_role(session_payload.get("role")),
            "role_label": role_label(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": normalize_role(session_payload.get("role")) == ROLE_ADMIN,
            "docs_enabled": config.enable_api_docs,
            "access_mode": get_telegram_access_mode(),
            "role_columns": role_columns,
            "role_options": role_columns,
            "web_permissions": web_permissions,
            "bot_permissions": bot_permissions,
            "bot_commands": bot_commands,
            "can_manage_settings": has_permission(session_payload, PERM_SETTINGS_MANAGE),
            "can_manage_api_keys": has_permission(session_payload, PERM_API_KEYS_MANAGE),
        },
    )


@ui_route("/site-analytics", response_class=HTMLResponse, include_in_schema=False)
async def site_analytics_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Geschützte Analyse-Seite (/site-analytics). Leitet ohne gültige Telegram-Session auf /login weiter.
    """
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/site-analytics"), status_code=302)
    if not has_permission(session_payload, PERM_ANALYTICS_VIEW):
        return RedirectResponse(url=_redirect_for_role(session_payload.get("role")), status_code=302)

    init_db()
    return templates.TemplateResponse(
        request=request,
        name="site_analytics.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "gift_catalog": TIKTOK_GIFT_CATALOG,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "TELEGRAM"),
            "role": normalize_role(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": normalize_role(session_payload.get("role")) == ROLE_ADMIN,
            "docs_enabled": config.enable_api_docs,
        },
    )


@ui_route("/stats", response_class=HTMLResponse, include_in_schema=False)
async def stats_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Read-only Statistik-Dashboard fuer Moderatoren und Administratoren.
    Enthaelt bewusst keine Verwaltungs-, Loesch- oder Buchungsfunktionen.
    """
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/stats"), status_code=302)
    if not has_permission(session_payload, PERM_ANALYTICS_VIEW):
        return RedirectResponse(url=_redirect_for_role(session_payload.get("role")), status_code=302)

    init_db()
    return templates.TemplateResponse(
        request=request,
        name="stats.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "gift_catalog": TIKTOK_GIFT_CATALOG,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "TELEGRAM"),
            "role": normalize_role(session_payload.get("role")),
            "role_label": role_label(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": normalize_role(session_payload.get("role")) == ROLE_ADMIN,
            "can_export": has_permission(session_payload, PERM_EXPORT_DOWNLOAD),
            "can_view_radar": has_permission(session_payload, PERM_RADAR_VIEW),
            "can_view_chatintel": has_permission(session_payload, PERM_CHATINTEL_VIEW),
            "can_view_system": has_permission(session_payload, PERM_SYSTEM_VIEW),
            "can_manage_users": has_permission(session_payload, PERM_USERS_MANAGE),
            "docs_enabled": config.enable_api_docs,
        },
    )


@ui_route("/donor-radar", response_class=HTMLResponse, include_in_schema=False)
async def donor_radar_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Geschützte Spender-Radar & Chatlog-Seite (/donor-radar). Leitet ohne gültige Telegram-Session auf /login weiter.
    """
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/donor-radar"), status_code=302)
    if not has_permission(session_payload, PERM_RADAR_VIEW):
        return RedirectResponse(url=_redirect_for_role(session_payload.get("role")), status_code=302)

    init_db()
    return templates.TemplateResponse(
        request=request,
        name="donor_radar.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "gift_catalog": TIKTOK_GIFT_CATALOG,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "TELEGRAM"),
            "role": normalize_role(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": normalize_role(session_payload.get("role")) == ROLE_ADMIN,
            "can_edit_crm": has_permission(session_payload, PERM_CRM_EDIT),
            "docs_enabled": config.enable_api_docs,
        },
    )


@ui_route("/chat-intelligence", response_class=HTMLResponse, include_in_schema=False)
async def chat_intelligence_page(
    request: Request,
    toktracker_admin_session: Optional[str] = Cookie(default=None),
):
    """
    Chat-Intelligence & Wortwolken-Viewer (/chat-intelligence).
    Exklusiv hinter der Whitelist-Funktion geschützt.
    """
    session_payload = await asyncio.to_thread(verify_session_token, toktracker_admin_session)
    if not session_payload:
        return RedirectResponse(url=_login_url(next_url="/chat-intelligence"), status_code=302)

    is_admin = normalize_role(session_payload.get("role")) == ROLE_ADMIN
    if not has_permission(session_payload, PERM_CHATINTEL_VIEW):
        return templates.TemplateResponse(
            request=request,
            name="chat_intelligence_locked.html",
            status_code=403,
            context={
                "sub": session_payload.get("sub", "TELEGRAM"),
                "role": normalize_role(session_payload.get("role")),
                "env_summary": config.public_summary(),
                "telegram_diag": telegram_bot_service.get_diagnostics(),
            },
        )

    init_db()
    return templates.TemplateResponse(
        request=request,
        name="chat_intelligence.html",
        context={
            "tiktoklive_available": TIKTOKLIVE_AVAILABLE,
            "env_summary": config.public_summary(),
            "telegram_diag": telegram_bot_service.get_diagnostics(),
            "admin_sub": session_payload.get("sub", "WHITELIST"),
            "role": normalize_role(session_payload.get("role")),
            "permissions": sorted(session_permissions(session_payload)),
            "is_admin": is_admin,
            "is_whitelisted": True,
        },
    )


# =====================================================================
# 1b. TELEGRAM ADMIN-AUTH ENDPOINTS (/api/auth/telegram/*)
# =====================================================================

@app.post(
    "/api/auth/telegram/request",
    tags=["Admin Authentication"],
    summary="Fordert einen 6-stelligen Einmal-Code & 1-Klick-Freigabe über den Telegram-Bot an",
    dependencies=[Depends(_rate_limited("auth_telegram_request", 5, AUTH_LIMIT_WINDOW))],
)
async def api_auth_telegram_request(request: Request, payload: TelegramLoginRequestPayload):
    init_db()
    client_host = _extract_client_ip(request)
    ua = (request.headers.get("user-agent") or "")[:48]
    client_info = f"{client_host} ({ua})" if ua else client_host

    res = await telegram_bot_service.send_admin_login_challenge(
        identifier_hint=payload.identifier,
        client_info=client_info,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=503,
            detail=res.get("error") or "Der Login-Code konnte nicht zugestellt werden.",
        )
    if res.get("ok"):
        try:
            client_ip = _extract_client_ip(request)
            salt = config.session_secret or "toktracker_salt_2026"
            ip_hash = hashlib.sha256(f"{client_ip}:{salt}".encode("utf-8")).hexdigest()[:20]
            await asyncio.to_thread(
                record_bot_session,
                session_type="telegram_login_challenge",
                telegram_id=None,
                username=payload.identifier or "",
                first_name="",
                client_ip_hash=ip_hash,
                status="pending",
            )
        except Exception:
            pass
    return res


@app.get(
    "/api/auth/telegram/poll",
    tags=["Admin Authentication"],
    summary="Prüft, ob die Login-Anfrage in Telegram per 1-Klick-Button freigegeben wurde",
    dependencies=[Depends(_rate_limited("auth_telegram_poll", 120, AUTH_LIMIT_WINDOW))],
)
def api_auth_telegram_poll(
    request: Request,
    challenge_id: str = Query(..., min_length=8, max_length=64),
    client_token: str = Header(..., min_length=16, max_length=128, alias="X-Auth-Client-Token"),
    next_url: Optional[str] = Query(default=None, alias="next"),
):
    poll_res = admin_auth_manager.poll_challenge(challenge_id, client_token)
    if poll_res.get("status") == "unauthorized":
        raise HTTPException(status_code=403, detail="Ungültiges Browser-Token für diese Login-Challenge.")
    if poll_res.get("status") == "approved":
        try:
            record_bot_session(
                session_type="telegram_login_challenge",
                status="approved",
                details_json=json.dumps({"approved_by": poll_res.get("admin_label")}),
            )
        except Exception:
            pass
        resp = JSONResponse(
            content={
                "ok": True,
                "status": "approved",
                "redirect": _resolve_post_login_redirect(next_url, ROLE_ADMIN),
            }
        )
        _set_admin_session_cookie(resp, admin_label=poll_res.get("admin_label", "telegram_admin"), request=request)
        return resp
    return {"ok": True, "status": poll_res.get("status", "pending")}


@app.post(
    "/api/auth/telegram/verify",
    tags=["Admin Authentication"],
    summary="Prüft den 6-stelligen Telegram Einmal-Code und setzt das Admin-Session-Cookie",
    dependencies=[Depends(_rate_limited("auth_telegram_verify", 10, AUTH_LIMIT_WINDOW))],
)
async def api_auth_telegram_verify(
    request: Request,
    payload: TelegramLoginVerifyPayload,
    next_url: Optional[str] = Query(default=None, alias="next"),
):
    admin_label = await asyncio.to_thread(
        admin_auth_manager.verify_code,
        code=payload.code,
        challenge_id=payload.challenge_id,
        client_token=payload.client_token,
    )
    if not admin_label:
        raise HTTPException(
            status_code=401,
            detail="Ungültiger oder abgelaufener Einmal-Code. Bitte fordere einen neuen Code per Telegram (/login) an.",
        )

    await reset_rate_limit("auth_telegram_verify", _extract_client_ip(request))
    resp = JSONResponse(
        content={
            "ok": True,
            "admin": admin_label,
            "redirect": _resolve_post_login_redirect(next_url, ROLE_ADMIN),
        }
    )
    _set_admin_session_cookie(resp, admin_label=admin_label, request=request)
    return resp


@app.post(
    "/api/auth/telegram/widget",
    tags=["Admin Authentication"],
    summary="Verifiziert Authentifizierung über das offizielle Telegram Login Widget (OAuth Flow)",
    dependencies=[Depends(_rate_limited("auth_telegram_widget", 20, AUTH_LIMIT_WINDOW))],
)
def api_auth_telegram_widget(
    request: Request,
    payload: TelegramWidgetAuthPayload,
    next_url: Optional[str] = Query(default=None, alias="next"),
):
    init_db()
    auth_data = payload.model_dump(exclude_none=True)
    is_valid, err_msg, user_identifier = admin_auth_manager.verify_telegram_auth(auth_data)
    if not is_valid:
        raise HTTPException(
            status_code=401,
            detail=f"Telegram-Signatur ungültig: {err_msg or 'Verifikation fehlgeschlagen'}",
        )

    # Jede freigeschaltete Rolle darf sich per Telegram-Widget anmelden.
    access_info = check_telegram_user_access(
        telegram_id=payload.id,
        username=payload.username,
        first_name=payload.first_name,
    )

    if not access_info.get("allowed"):
        uname = f"@{payload.username}" if payload.username else f"ID {payload.id}"
        raise HTTPException(
            status_code=403,
            detail=f"Erfolgreich via Telegram verifiziert ({uname}), aber dein Account besitzt keine Freigabe für TokTracker.",
        )

    role = normalize_role(access_info.get("role"))
    admin_label = f"@{payload.username}" if payload.username else str(payload.id)
    resp = JSONResponse(
        content={
            "ok": True,
            "admin": admin_label,
            "role": role,
            "redirect": _resolve_post_login_redirect(next_url, role),
        }
    )
    _set_admin_session_cookie(
        resp,
        admin_label=admin_label,
        request=request,
        role=role,
        is_allowed=True,
        telegram_id=int(payload.id),
    )
    return resp


@app.get(
    "/api/auth/telegram/widget-callback",
    include_in_schema=False,
    dependencies=[Depends(_rate_limited("auth_telegram_widget", 20, AUTH_LIMIT_WINDOW))],
)
def api_auth_telegram_widget_callback(request: Request):
    init_db()
    auth_data = dict(request.query_params)
    # ``next`` ist kein Telegram-Auth-Feld und darf die Signaturprüfung nicht verfälschen.
    next_value = auth_data.pop("next", None)
    is_valid, err_msg, user_identifier = admin_auth_manager.verify_telegram_auth(auth_data)
    if not is_valid:
        return RedirectResponse(
            url=_login_url(error=err_msg or "Ungültige Telegram-Signatur", next_url=next_value),
            status_code=302,
        )

    try:
        tg_id = int(auth_data.get("id", 0))
    except (ValueError, TypeError):
        return RedirectResponse(url=_login_url(error="Ungueltige_ID", next_url=next_value), status_code=302)

    access_info = check_telegram_user_access(
        telegram_id=tg_id,
        username=auth_data.get("username"),
        first_name=auth_data.get("first_name"),
    )

    if not access_info.get("allowed"):
        uname = f"@{auth_data.get('username')}" if auth_data.get("username") else str(tg_id)
        msg = f"Account {uname} besitzt keine Freigabe fuer TokTracker."
        return RedirectResponse(url=_login_url(error=msg, next_url=next_value), status_code=302)

    role = normalize_role(access_info.get("role"))
    admin_label = f"@{auth_data.get('username')}" if auth_data.get("username") else str(tg_id)
    resp = RedirectResponse(url=_resolve_post_login_redirect(next_value, role), status_code=302)
    _set_admin_session_cookie(
        resp,
        admin_label=admin_label,
        request=request,
        role=role,
        is_allowed=True,
        telegram_id=tg_id,
    )
    return resp


def _record_web_login_audit(
    request: Request,
    username: str,
    status: str,
    web_user_id: Optional[int] = None,
) -> None:
    """Schreibt Login-Metadaten ohne Passwort in die vorhandene Audit-Tabelle."""
    try:
        client_ip = _extract_client_ip(request)
        ip_hash = hashlib.sha256(
            f"{client_ip}:{config.session_secret}".encode("utf-8")
        ).hexdigest()[:20]
        record_bot_session(
            session_type="web_login",
            username=username[:190],
            client_ip_hash=ip_hash,
            status=status,
            details_json=json.dumps({"provider": "local", "web_user_id": web_user_id}),
        )
    except Exception as exc:
        logger.warning("Web-Login-Audit konnte nicht geschrieben werden: %s", exc)


@app.post(
    "/api/auth/password",
    tags=["Admin Authentication"],
    summary="Login mit lokalem Benutzernamen und Passwort oder deprecated ENV-Fallback",
    dependencies=[Depends(_rate_limited("auth_password", 5, AUTH_LIMIT_WINDOW))],
)
async def api_auth_password(
    request: Request,
    payload: PasswordLoginPayload,
    next_url: Optional[str] = Query(default=None, alias="next"),
):
    clean_username = (payload.username or "").strip()
    clean_pwd = payload.password

    if clean_username:
        account_key = clean_username.casefold()
        account_limit = await check_rate_limit(
            "auth_password_account",
            account_key,
            10,
            AUTH_LIMIT_WINDOW,
            fail_closed=True,
        )
        if not account_limit.allowed:
            raise HTTPException(
                status_code=429,
                detail="Zu viele Login-Versuche für dieses Konto. Bitte später erneut versuchen.",
                headers={"Retry-After": str(account_limit.retry_after or AUTH_LIMIT_WINDOW)},
            )

        try:
            await asyncio.to_thread(init_db)
            user = await asyncio.to_thread(authenticate_web_user, clean_username, clean_pwd)
        except Exception as exc:
            logger.warning("Lokaler Login konnte nicht geprüft werden: %s", exc)
            raise HTTPException(status_code=503, detail="Login ist vorübergehend nicht verfügbar.") from exc

        if not user:
            await asyncio.to_thread(_record_web_login_audit, request, account_key, "failed")
            raise HTTPException(status_code=401, detail="Benutzername oder Passwort ungültig.")

        if is_blocked(user.get("is_allowed")):
            await asyncio.to_thread(
                _record_web_login_audit,
                request,
                account_key,
                "blocked",
                int(user["id"]),
            )
            raise HTTPException(status_code=403, detail="Dieses Konto ist nicht freigeschaltet.")

        role = normalize_role(user.get("role"))
        admin_label = str(user.get("username") or clean_username)
        web_user_id = int(user["id"])
        await reset_rate_limit("auth_password", _extract_client_ip(request))
        await reset_rate_limit("auth_password_account", account_key)
        await asyncio.to_thread(_record_web_login_audit, request, account_key, "success", web_user_id)
        resp = JSONResponse(
            content={
                "ok": True,
                "admin": admin_label,
                "role": role,
                "auth_provider": "local",
                "redirect": _resolve_post_login_redirect(next_url, role),
            }
        )
        _set_admin_session_cookie(
            resp,
            admin_label=admin_label,
            request=request,
            role=role,
            is_allowed=True,
            web_user_id=web_user_id,
        )
        return resp

    # Deprecated Migration-Fallback: Nur ohne Benutzername und nur mit
    # ausdrücklichem ADMIN_PASSWORD bleibt der alte Notfall-Login möglich.
    admin_label = await asyncio.to_thread(admin_auth_manager.verify_admin_password, clean_pwd)
    if not admin_label:
        raise HTTPException(status_code=401, detail="Benutzername oder Passwort ungültig.")
    await reset_rate_limit("auth_password", _extract_client_ip(request))
    resp = JSONResponse(
        content={
            "ok": True,
            "admin": admin_label,
            "role": ROLE_ADMIN,
            "auth_provider": "delegated",
            "redirect": _resolve_post_login_redirect(next_url, ROLE_ADMIN),
        }
    )
    _set_admin_session_cookie(resp, admin_label=admin_label, request=request)
    return resp


@app.get(
    "/api/auth/me",
    tags=["Admin Authentication"],
    summary="Identität und effektive Rechte der aktuellen Session bzw. des API-Keys",
)
def api_auth_me(
    toktracker_admin_session: Optional[str] = Cookie(default=None),
    x_admin_session: Optional[str] = Header(default=None, alias="X-Admin-Session"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None, description="Optionaler API-Key per Query-Parameter"),
):
    token = extract_session_token(toktracker_admin_session, x_admin_session, authorization)
    session_payload = verify_session_token(token)
    if session_payload:
        return _identity_from_session(session_payload)

    matched_name = match_configured_api_key(provided_api_key(x_api_key, api_key))
    if matched_name:
        return {
            "authenticated": True,
            "auth_type": "api_key",
            "api_key_name": matched_name,
            "is_admin": True,
            "is_whitelisted": True,
            "role": ROLE_ADMIN,
            "permissions": sorted(ALL_PERMISSIONS),
            "admin_label": "api_key",
            "exp": None,
        }

    return _identity_from_session(None)


# =====================================================================
# 1c. PUBLIC READ-ONLY API (FÜR DAS ÖFFENTLICHE USER-PANEL)
# =====================================================================

@app.get(
    "/api/public/overview",
    tags=["Public Panel API"],
    summary="Öffentliche Read-Only Übersicht für das User-Panel (ohne interne Logs/Whitelist)",
)
def api_public_overview(period: str = Query("24h", description="all | today | 24h | 7d | 30d")):
    raw = get_dashboard_overview(period=period)

    show_donors = bool(get_settings().get("public_show_donors"))
    public_streamers = []
    for s in raw.get("streamers", []):
        uname = s["username"]
        top_gifter = s.get("top_gifter")
        if not show_donors and isinstance(top_gifter, dict):
            top_gifter = mask_donor_rows([top_gifter])[0]
        public_streamers.append(
            {
                "id": s["id"],
                "username": uname,
                "display_name": s.get("display_name") or uname,
                "avatar_url": s.get("avatar_url") or "",
                "follower_count": s.get("follower_count") or 0,
                "current_viewers": s.get("current_viewers") or 0,
                "is_live": bool(s.get("is_live")),
                "is_tracking_active": monitor_manager.is_tracking(uname),
                "total_coins": s.get("total_coins") or 0,
                "gift_events_count": s.get("gift_events_count") or 0,
                "total_gifts_sent": s.get("total_gifts_sent") or 0,
                "unique_gifters": s.get("unique_gifters") or 0,
                "usd_net": s.get("usd_net") or 0.0,
                "eur_net": s.get("eur_net") or 0.0,
                "usd_gross": s.get("usd_gross") or 0.0,
                "eur_gross": s.get("eur_gross") or 0.0,
                "top_gift": s.get("top_gift"),
                "top_gifter": top_gifter,
                "last_seen_at": s.get("last_seen_at"),
            }
        )

    cfg = raw.get("settings") or {}
    tg_diag = telegram_bot_service.get_diagnostics()
    bot_uname = _telegram_bot_username(tg_diag)
    banner_btn_url = (cfg.get("public_banner_btn_url") or "").strip()
    if not banner_btn_url and bot_uname:
        banner_btn_url = f"https://t.me/{bot_uname}"

    return {
        "period": raw.get("period", period),
        "totals": raw.get("totals", {}),
        "streamers": public_streamers,
        "recent_gifts": mask_donor_rows(raw.get("recent_gifts", [])) if not show_donors else raw.get("recent_gifts", []),
        "rates": {
            "usd_per_diamond": cfg.get("usd_per_diamond", 0.005),
            "gross_usd_per_coin": cfg.get("gross_usd_per_coin", 0.0106),
            "usd_to_eur_rate": cfg.get("usd_to_eur_rate", 0.92),
        },
        "banner": {
            "enabled": bool(cfg.get("public_banner_enabled")),
            "title": cfg.get("public_banner_title") or "",
            "text": cfg.get("public_banner_text") or "",
            "style": cfg.get("public_banner_style") or "highlight",
            "btn_text": cfg.get("public_banner_btn_text") or "Whitelist anfragen ↗",
            "btn_url": banner_btn_url,
        },
    }


@app.get(
    "/api/public/streamers/{identifier}",
    tags=["Public Panel API"],
    summary="Öffentliche Read-Only Detail-Auswertung eines Streamers",
)
def api_public_streamer_detail(identifier: str, period: str = Query("24h")):
    init_db()
    s_row = get_streamer_by_id_or_username(identifier)
    if not s_row:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    detail = get_streamer_detail(s_row["id"], period=period)
    if not detail:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    s = detail["streamer"]
    uname = s["username"]
    show_donors = bool(get_settings().get("public_show_donors"))
    payload = {
        "streamer": {
            "id": s["id"],
            "username": uname,
            "display_name": s.get("display_name") or uname,
            "avatar_url": s.get("avatar_url") or "",
            "follower_count": s.get("follower_count") or 0,
            "current_viewers": s.get("current_viewers") or 0,
            "is_live": bool(s.get("is_live")),
            "is_tracking_active": monitor_manager.is_tracking(uname),
        },
        "summary": detail.get("summary", {}),
        "gift_breakdown": detail.get("gift_breakdown", []),
        "top_gifters": detail.get("top_gifters", []),
        "sessions": detail.get("sessions", []),
    }
    return apply_public_privacy(payload, show_donors)


# =====================================================================
# TELEGRAM MINI-APP API (MOBILE-FIRST)
# =====================================================================

def consolidate_live_battles(
    raw_workers: List[Dict[str, Any]],
    streamer_map: Dict[Any, Any],
    filter_streamer_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Konsolidiert aktive TikTok-Live-Battles aus den Workern.
    Erkennt 1v1, 2v2, 1v1v1 (3er-Matches) sowie 1v1v1v1 (4er-Einzel) und fasst
    mehrere getrackte Teilnehmer desselben Matches zu einer konsistenten Live-Karte zusammen.
    """
    active_items = []
    for w in raw_workers:
        ab = w.get("active_battle")
        if not ab:
            continue
        uname = str(w.get("username") or "")
        s_id = w.get("streamer_id")
        s_info = streamer_map.get(s_id) or streamer_map.get(uname.lower()) or {}
        active_items.append({
            "streamer_id": s_id,
            "username": uname,
            "display_name": s_info.get("display_name") or uname,
            "avatar_url": s_info.get("avatar_url") or "",
            "battle": dict(ab),
        })

    # Gruppierung nach battle_id (oder wechselseitigen Gegnern bei 1v1)
    groups: List[List[Dict[str, Any]]] = []
    used_indices = set()

    for i, item1 in enumerate(active_items):
        if i in used_indices:
            continue
        b1 = item1["battle"]
        b1_id = str(b1.get("battle_id") or "").strip()
        uname1 = item1["username"].lower()
        opp1 = str(b1.get("opponent_username") or "").lower()

        group = [item1]
        used_indices.add(i)

        for j, item2 in enumerate(active_items):
            if j in used_indices:
                continue
            b2 = item2["battle"]
            b2_id = str(b2.get("battle_id") or "").strip()
            uname2 = item2["username"].lower()
            opp2 = str(b2.get("opponent_username") or "").lower()

            matches = False
            if b1_id and b2_id and b1_id == b2_id or (uname1 and opp1 and uname1 == opp2 and uname2 == opp1):
                matches = True
            elif b1.get("battle_mode") in ("1v1v1", "1v1v1v1") and b2.get("battle_mode") in ("1v1v1", "1v1v1v1"):
                # Prüfen, ob Kontrahenten übereinstimmen
                b1_opps = {str(b1.get("opponent_username") or "").lower(), str(b1.get("opponent2_username") or "").lower(), str(b1.get("opponent3_username") or "").lower()}
                if uname2 in b1_opps:
                    matches = True

            if matches:
                group.append(item2)
                used_indices.add(j)

        groups.append(group)

    consolidated = []

    for group in groups:
        if filter_streamer_id and not any(it["streamer_id"] == filter_streamer_id for it in group):
            continue

        # Modus ermitteln
        b_mode = "1v1"
        for it in group:
            m = str(it["battle"].get("battle_mode") or "")
            if m in ("1v1v1", "1v1v1v1", "2v2"):
                b_mode = m
                break
        if len(group) == 3 and b_mode == "1v1":
            b_mode = "1v1v1"
        elif len(group) >= 4 and b_mode == "1v1":
            b_mode = "1v1v1v1"

        base_item = group[0]
        base_battle = dict(base_item["battle"])
        base_battle["battle_mode"] = b_mode

        # FALL A: 1v1v1 (3er-Match) oder 1v1v1v1 (4er-Einzel) -> FFA-Struktur
        if b_mode in ("1v1v1", "1v1v1v1") or len(group) >= 3:
            b_mode = "1v1v1" if (b_mode == "1v1v1" or len(group) == 3) else "1v1v1v1"
            base_battle["battle_mode"] = b_mode
            base_battle["is_ffa"] = True
            base_battle["is_internal"] = False

            # Alle Teilnehmer zusammentragen
            participants_map: Dict[str, Dict[str, Any]] = {}
            total_coins = 0
            total_eur = 0.0

            # 1. Getrackte Streamer der Gruppe erfassen
            for it in group:
                u = it["username"].lower()
                b = it["battle"]
                s_score = b.get("streamer_score", 0) or 0
                c_earned = b.get("coins_earned", 0) or 0
                e_net = float(b.get("eur_net", 0.0) or 0.0)
                total_coins += c_earned
                total_eur += e_net

                participants_map[u] = {
                    "streamer_id": it["streamer_id"],
                    "username": it["username"],
                    "display_name": it["display_name"],
                    "avatar_url": it["avatar_url"],
                    "score": s_score,
                    "coins_earned": c_earned,
                    "eur_net": round(e_net, 2),
                    "is_tracked": True,
                }

            # 2. Externe Gegner aus den Battles der Gruppe ergänzen
            for it in group:
                b = it["battle"]
                opp_specs = [
                    (b.get("opponent_username"), b.get("opponent_display_name"), b.get("opponent_avatar_url"), b.get("opponent_score", 0)),
                    (b.get("opponent2_username"), b.get("opponent2_display_name"), b.get("opponent2_avatar_url"), b.get("opponent2_score", 0)),
                    (b.get("opponent3_username"), b.get("opponent3_display_name"), b.get("opponent3_avatar_url"), b.get("opponent3_score", 0)),
                ]
                for o_u, o_d, o_a, o_s in opp_specs:
                    if not o_u:
                        continue
                    o_u_clean = str(o_u).lstrip("@").lower()
                    if o_u_clean and o_u_clean not in participants_map:
                        st_info = streamer_map.get(o_u_clean) or {}
                        participants_map[o_u_clean] = {
                            "streamer_id": st_info.get("id"),
                            "username": o_u,
                            "display_name": o_d or st_info.get("display_name") or o_u,
                            "avatar_url": o_a or st_info.get("avatar_url") or "",
                            "score": int(o_s or 0),
                            "coins_earned": 0,
                            "eur_net": 0.0,
                            "is_tracked": bool(st_info),
                        }

            participants = list(participants_map.values())
            participants.sort(key=lambda x: x["score"], reverse=True)
            for idx, p in enumerate(participants):
                p["rank"] = idx + 1

            base_battle["participants"] = participants
            base_battle["total_coins"] = total_coins
            base_battle["total_eur_net"] = round(total_eur, 2)
            base_battle["coins_earned"] = total_coins
            base_battle["eur_net"] = round(total_eur, 2)

            # Abwärtskompatible Felder für ältere Templates
            if len(participants) > 0:
                base_battle["streamer_username"] = participants[0]["username"]
                base_battle["streamer_score"] = participants[0]["score"]
            if len(participants) > 1:
                base_battle["opponent_username"] = participants[1]["username"]
                base_battle["opponent_display_name"] = participants[1]["display_name"]
                base_battle["opponent_avatar_url"] = participants[1]["avatar_url"]
                base_battle["opponent_score"] = participants[1]["score"]
            if len(participants) > 2:
                base_battle["opponent2_username"] = participants[2]["username"]
                base_battle["opponent2_display_name"] = participants[2]["display_name"]
                base_battle["opponent2_avatar_url"] = participants[2]["avatar_url"]
                base_battle["opponent2_score"] = participants[2]["score"]
            if len(participants) > 3:
                base_battle["opponent3_username"] = participants[3]["username"]
                base_battle["opponent3_display_name"] = participants[3]["display_name"]
                base_battle["opponent3_avatar_url"] = participants[3]["avatar_url"]
                base_battle["opponent3_score"] = participants[3]["score"]

            consolidated.append({
                "streamer_id": base_item["streamer_id"],
                "username": base_item["username"],
                "display_name": base_item["display_name"],
                "avatar_url": base_item["avatar_url"],
                "battle": base_battle,
                "is_internal": False,
            })

        # FALL B: 2 getrackte Streamer im 1v1 Derby
        elif len(group) == 2 and b_mode == "1v1":
            item1 = group[0]
            item2 = group[1]
            b1 = item1["battle"]
            b2 = item2["battle"]

            s1_coins = b1.get("coins_earned", 0) or 0
            s2_coins = b2.get("coins_earned", 0) or 0
            s1_eur = float(b1.get("eur_net", 0.0) or 0.0)
            s2_eur = float(b2.get("eur_net", 0.0) or 0.0)
            tot_coins = s1_coins + s2_coins
            tot_eur = round(s1_eur + s2_eur, 2)

            score1 = b1.get("streamer_score", 0) or 0
            score2 = b2.get("streamer_score", 0) or 0

            if filter_streamer_id and item2["streamer_id"] == filter_streamer_id or not filter_streamer_id and score2 > score1:
                left_item, right_item = item2, item1
                left_score, right_score = score2, score1
                left_coins, right_coins = s2_coins, s1_coins
                left_eur, right_eur = s2_eur, s1_eur
            else:
                left_item, right_item = item1, item2
                left_score, right_score = score1, score2
                left_coins, right_coins = s1_coins, s2_coins
                left_eur, right_eur = s1_eur, s2_eur

            streamer_a = {
                "id": left_item["streamer_id"],
                "username": left_item["username"],
                "display_name": left_item["display_name"],
                "avatar_url": left_item["avatar_url"],
                "score": left_score,
                "coins_earned": left_coins,
                "eur_net": left_eur,
            }
            streamer_b = {
                "id": right_item["streamer_id"],
                "username": right_item["username"],
                "display_name": right_item["display_name"],
                "avatar_url": right_item["avatar_url"],
                "score": right_score,
                "coins_earned": right_coins,
                "eur_net": right_eur,
            }

            merged_battle = dict(left_item["battle"])
            merged_battle["is_internal"] = True
            merged_battle["battle_mode"] = "1v1"
            merged_battle["streamer_a"] = streamer_a
            merged_battle["streamer_b"] = streamer_b
            merged_battle["total_coins"] = tot_coins
            merged_battle["total_eur_net"] = tot_eur
            merged_battle["streamer_score"] = left_score
            merged_battle["opponent_score"] = right_score
            merged_battle["opponent_username"] = right_item["username"]
            merged_battle["opponent_display_name"] = right_item["display_name"]
            merged_battle["opponent_avatar_url"] = right_item["avatar_url"]
            merged_battle["coins_earned"] = tot_coins
            merged_battle["eur_net"] = tot_eur

            consolidated.append({
                "streamer_id": left_item["streamer_id"],
                "username": left_item["username"],
                "display_name": left_item["display_name"],
                "avatar_url": left_item["avatar_url"],
                "battle": merged_battle,
                "is_internal": True,
            })

        # FALL C: Einzelner Streamer oder 2v2
        else:
            item1 = group[0]
            b1 = item1["battle"]
            b1["is_internal"] = False
            consolidated.append(item1)

    return consolidated


@app.get(
    "/api/public/battles",
    tags=["Public Panel API"],
    summary="Öffentliche Read-Only Liste von TikTok Battles inkl. aktiver Live-Battles",
)
async def api_public_battles(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    period: str = Query("24h", description="all | today | 24h | 7d | 30d"),
    result: Optional[str] = Query(None, description="WIN | LOSE | DRAW | ONGOING"),
    mode: Optional[str] = Query(None, description="1v1 | 2v2 | 1v1v1 | 1v1v1v1"),
    search: Optional[str] = Query(None, description="Suche nach Gegner-Name"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    init_db()
    data = await asyncio.to_thread(
        get_battles_list,
        streamer_id=streamer_id,
        period=period,
        result_filter=result,
        mode_filter=mode,
        search=search,
        limit=limit,
        offset=offset,
    )
    diag = await asyncio.to_thread(monitor_manager.get_all_diagnostics)
    overview = await asyncio.to_thread(get_dashboard_overview, period=period)
    streamer_map = {s["id"]: s for s in overview.get("streamers", [])}
    for s in overview.get("streamers", []):
        streamer_map[s["username"].lower()] = s
    data["live_active_battles"] = consolidate_live_battles(
        diag.get("workers", []),
        streamer_map,
        filter_streamer_id=streamer_id,
    )
    return data


@app.get(
    "/api/public/battles/stats",
    tags=["Public Panel API"],
    summary="Öffentliche Battle-Statistiken (Winrate, Einnahmen, Bestwerte)",
)
async def api_public_battle_stats(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    period: str = Query("24h", description="all | today | 24h | 7d | 30d"),
):
    init_db()
    return await asyncio.to_thread(get_battle_stats, streamer_id=streamer_id, period=period)


@app.get(
    "/api/public/analytics",
    tags=["Public Panel API"],
    summary="Öffentliche Einnahmen-Analytics, Zeitreihen & Verteilungen für interaktive Charts",
)
def api_public_analytics(
    streamer_id: Optional[int] = Query(None, description="Optionale Streamer-ID"),
    period: str = Query("24h", description="all | today | 24h | 7d | 30d"),
):
    init_db()
    data = get_analytics_data(streamer_id=streamer_id, period=period)
    return apply_public_privacy(data, bool(get_settings().get("public_show_donors")))


@app.get(
    "/api/miniapp/data",
    tags=["Telegram Mini-App"],
    summary="Kompakter Daten-Feed für die Telegram Mini-App (Live-Matches, Einnahmen, Streamer)",
)
def api_miniapp_data(period: str = Query("24h", description="today | 24h | 7d | 30d | all")):
    init_db()
    monitor_manager.autostart_from_db()

    # 1. Dashboard-Übersicht & Einnahmen
    overview = get_dashboard_overview(period=period)
    totals = overview.get("totals", {})
    totals["total_eur_net"] = totals.get("eur_net", 0.0)
    totals["total_usd_net"] = totals.get("usd_net", 0.0)
    cfg = overview.get("settings", {})

    # 2. Streamer-Liste
    streamers = []
    streamer_map = {}
    for s in overview.get("streamers", []):
        uname = s["username"]
        is_live = bool(s.get("is_live"))
        is_tracking = monitor_manager.is_tracking(uname)
        s_data = {
            "id": s["id"],
            "username": uname,
            "display_name": s.get("display_name") or uname,
            "avatar_url": s.get("avatar_url") or "",
            "is_live": is_live,
            "is_tracking": is_tracking,
            "current_viewers": s.get("current_viewers") or 0,
            "follower_count": s.get("follower_count") or 0,
            "total_coins": s.get("total_coins") or 0,
            "eur_net": s.get("eur_net") or 0.0,
            "usd_net": s.get("usd_net") or 0.0,
            "eur_gross": s.get("eur_gross") or 0.0,
            "gift_events_count": s.get("gift_events_count") or 0,
            "total_gifts_sent": s.get("total_gifts_sent") or 0,
            "last_seen_at": s.get("last_seen_at"),
        }
        streamers.append(s_data)
        streamer_map[s["id"]] = s_data
        streamer_map[uname.lower()] = s_data

    # Streamer sortieren: Erst LIVE, dann nach höchstem Umsatz
    streamers.sort(key=lambda x: (not x["is_live"], -x["eur_net"], -x["total_coins"]))

    # 3. Live aktive Battles aus den aktiven Workern (konsolidiert)
    diag = monitor_manager.get_all_diagnostics()
    live_battles = consolidate_live_battles(diag.get("workers", []), streamer_map)

    # 4. Kürzliche Battles
    battles_resp = get_battles_list(period=period, limit=25)
    recent_battles = battles_resp.get("battles", [])

    # 5. Battle Stats
    battle_stats = get_battle_stats(period=period)

    # 6. Telegram Bot Info
    tg_diag = telegram_bot_service.get_diagnostics()

    payload = {
        "period": period,
        "totals": totals,
        "live_battles": live_battles,
        "recent_battles": recent_battles,
        "streamers": streamers,
        "recent_gifts": overview.get("recent_gifts", [])[:15],
        "battle_stats": battle_stats,
        "rates": {
            "usd_per_diamond": cfg.get("usd_per_diamond", 0.005),
            "gross_usd_per_coin": cfg.get("gross_usd_per_coin", 0.0106),
            "usd_to_eur_rate": cfg.get("usd_to_eur_rate", 0.92),
        },
        "bot": {
            "username": tg_diag.get("bot_username") or "",
            "state": tg_diag.get("state") or "offline",
        },
    }
    return apply_public_privacy(payload, bool(get_settings().get("public_show_donors")))


@app.get(
    "/api/miniapp/battles/{battle_id}",
    tags=["Telegram Mini-App"],
    summary="Detail-Informationen zu einem einzelnen Battle für die Mini-App",
)
async def api_miniapp_battle_detail(battle_id: int):
    init_db()
    battle = await asyncio.to_thread(get_battle_details, battle_id, include_raw=False, include_gifts=False)
    if not battle:
        raise HTTPException(status_code=404, detail="Battle nicht gefunden")
    return battle


@app.post(
    "/api/miniapp/auth",
    tags=["Telegram Mini-App"],
    summary="Authentifiziert den Telegram-Nutzer anhand von WebApp initData (HMAC-SHA256)",
    dependencies=[Depends(_rate_limited("miniapp_auth", 20, AUTH_LIMIT_WINDOW))],
)
def api_miniapp_auth(request: Request, payload: MiniAppAuthRequest, response: Response):
    init_db()
    validated = admin_auth_manager.validate_webapp_init_data(payload.init_data)
    if not validated:
        raise HTTPException(status_code=400, detail="Ungültige Telegram WebApp-Signatur")

    user = validated.get("user") or {}
    tg_id = user.get("id")
    username = user.get("username")
    first_name = user.get("first_name", "")

    # DB-Prüfung auf Whitelist-Status und Admin-Rolle
    if tg_id:
        access_check = check_telegram_user_access(
            telegram_id=int(tg_id),
            username=username,
            first_name=first_name,
            chat_id=int(tg_id),
        )
    else:
        access_check = {"allowed": False, "is_admin": False, "role": ROLE_VIEWER}

    allowed = bool(access_check.get("allowed", False))
    is_admin = bool(access_check.get("is_admin", False))
    is_whitelisted = bool(access_check.get("is_whitelisted", False))
    role = normalize_role(access_check.get("role"))
    if not is_admin and admin_auth_manager.is_admin_user(telegram_id=tg_id, username=username):
        is_admin = True
        is_whitelisted = True
        role = ROLE_ADMIN

    token = None
    user_label = f"tg_{tg_id}" if tg_id else f"tg_{username or 'user'}"
    if allowed:
        token = admin_auth_manager.create_session_token(
            admin_label=user_label,
            role=role,
            is_allowed=True,
            telegram_id=int(tg_id) if tg_id else None,
        )
        # Auch Viewer und Whitelist-Nutzer erhalten ein Cookie, damit serverseitig
        # geschützte Seiten per Browser-Navigation funktionieren.
        _set_admin_session_cookie(
            response,
            admin_label=user_label,
            request=request,
            token=token,
            role=role,
            is_allowed=True,
            telegram_id=int(tg_id) if tg_id else None,
        )

    try:
        record_bot_session(
            session_type="miniapp",
            telegram_id=tg_id,
            username=username or "",
            first_name=first_name or "",
            status=role,
            details_json=json.dumps(
                {
                    "is_admin": is_admin,
                    "is_whitelisted": is_whitelisted,
                    "role": role,
                }
            ),
        )
    except Exception:
        pass

    return {
        "ok": True,
        "authenticated": allowed,
        "is_admin": is_admin,
        "is_whitelisted": is_whitelisted,
        "role": role,
        "permissions": sorted(session_permissions({"role": role, "is_allowed": True})) if allowed else [],
        "user": {
            "id": tg_id,
            "username": username,
            "first_name": first_name,
        },
        "token": token,
        "admin_label": user_label if allowed else None,
    }


@app.get(
    "/api/miniapp/auth/status",
    tags=["Telegram Mini-App"],
    summary="Prüft den aktuellen Authentifizierungsstatus der Mini-App Session",
)
async def api_miniapp_auth_status(
    toktracker_admin_session: Optional[str] = Cookie(default=None),
    x_admin_session: Optional[str] = Header(default=None, alias="X-Admin-Session"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    token = extract_session_token(toktracker_admin_session, x_admin_session, authorization)
    return _identity_from_session(await asyncio.to_thread(verify_session_token, token))


@app.get(
    "/api/miniapp/radar",
    tags=["Telegram Mini-App", "Spenderradar & Chatlog"],
    summary="Liefert aggregierte Daten für das Mini-App Spender-Radar (Whales, Sharks, Dolphins & Cross-Streamer)",
)
async def api_miniapp_radar(
    period: str = Query("24h", description="today | 24h | 7d | 30d | all"),
    min_tier: Optional[str] = Query(None, description="whale | shark | dolphin"),
    cross_only: bool = Query(False, description="Nur Cross-Streamer Spender"),
    vip_only: bool = Query(False, description="Nur VIP-Watchlist Spender"),
    streamer_id: Optional[int] = Query(None, description="Filter nach Streamer-ID"),
    search: Optional[str] = Query(None, description="Suchbegriff für Spender"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    toktracker_admin_session: Optional[str] = Cookie(default=None),
    x_admin_session: Optional[str] = Header(default=None, alias="X-Admin-Session"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None, description="Optionaler API-Key per Query-Parameter"),
):
    init_db()
    try:
        payload = resolve_access_payload(
            toktracker_admin_session,
            x_admin_session,
            authorization,
            x_api_key,
            api_key,
        )
    except HTTPException:
        payload = None

    is_authorized = bool(payload and has_permission(payload, PERM_RADAR_VIEW))
    is_admin = bool(payload and normalize_role(payload.get("role")) == ROLE_ADMIN)

    if not is_authorized:
        return {
            "ok": False,
            "authorized": False,
            "error": "unauthorized",
            "message": "Dieser Bereich ist exklusiv für freigeschaltete Telegram-Nutzer verfügbar.",
            "kpis": {},
            "donors": [],
            "streamers": [],
        }

    radar_data = await asyncio.to_thread(
        get_donor_radar_data,
        period=period,
        min_tier=min_tier,
        streamer_id=streamer_id,
        cross_streamer_only=cross_only,
        vip_only=vip_only,
        search=search,
        limit=limit,
        offset=offset,
    )

    return {
        "ok": True,
        "authorized": True,
        "is_admin": is_admin,
        "period": period,
        "kpis": radar_data.get("kpis", {}),
        "donors": radar_data.get("donors", []),
        "streamers": radar_data.get("streamers", []),
        "total_donors": len(radar_data.get("donors", [])),
    }


@app.post(
    "/api/miniapp/auth/request_otp",
    tags=["Telegram Mini-App"],
    summary="Fordert einen 6-stelligen Login-Code an (Fallback für Webbrowser)",
    dependencies=[Depends(_rate_limited("miniapp_request_otp", 5, AUTH_LIMIT_WINDOW))],
)
async def api_miniapp_auth_request_otp(request: Request):
    init_db()
    client_host = _extract_client_ip(request)
    res = await telegram_bot_service.send_admin_login_challenge(
        identifier_hint=None,
        client_info=f"Mini-App Web ({client_host})",
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=503,
            detail=res.get("error") or "Der Login-Code konnte nicht zugestellt werden.",
        )
    return res


@app.post(
    "/api/miniapp/auth/verify_otp",
    tags=["Telegram Mini-App"],
    summary="Verifiziert den 6-stelligen OTP-Code mit Challenge- und Browser-Token",
    dependencies=[Depends(_rate_limited("miniapp_verify_otp", 10, AUTH_LIMIT_WINDOW))],
)
async def api_miniapp_auth_verify_otp(request: Request, payload: MiniAppVerifyCodeRequest, response: Response):
    admin_label = await asyncio.to_thread(
        admin_auth_manager.verify_code,
        code=payload.code,
        challenge_id=payload.challenge_id,
        client_token=payload.client_token,
    )
    if not admin_label:
        raise HTTPException(
            status_code=401,
            detail="Ungültiger oder abgelaufener Einmal-Code.",
        )
    await reset_rate_limit("miniapp_verify_otp", _extract_client_ip(request))
    token = admin_auth_manager.create_session_token(admin_label=admin_label, role=ROLE_ADMIN)
    _set_admin_session_cookie(
        response,
        admin_label=admin_label,
        request=request,
        token=token,
        role=ROLE_ADMIN,
    )
    return {
        "ok": True,
        "authenticated": True,
        "is_admin": True,
        "is_whitelisted": True,
        "role": ROLE_ADMIN,
        "permissions": sorted(ALL_PERMISSIONS),
        "admin_label": admin_label,
        "token": token,
    }


@app.post(
    "/api/miniapp/auth/logout",
    tags=["Telegram Mini-App"],
    summary="Beendet die Admin-Session in der Mini-App",
)
async def api_miniapp_auth_logout(response: Response):
    response.delete_cookie(key=AdminAuthManager.COOKIE_NAME, path="/")
    return {"ok": True, "message": "Erfolgreich abgemeldet"}


@app.get(
    "/api/miniapp/analytics",
    tags=["Telegram Mini-App"],
    summary="Öffentliche Analytics- und Chart-Daten für die Mini-App",
)
def api_miniapp_analytics(
    period: str = Query("24h", description="all | today | 24h | 7d | 30d"),
    streamer_id: Optional[int] = Query(None, description="Optionaler Einzelfilter nach Streamer"),
):
    init_db()
    data = get_analytics_data(streamer_id=streamer_id, period=period)
    return apply_public_privacy(data, bool(get_settings().get("public_show_donors")))


# =====================================================================
# 2. TELEGRAM-BOT SPEZIAL-ENDPOINTS (v1) – GESCHÜTZT DURCH ADMIN-AUTH ODER API-KEY
# =====================================================================

@app.get(
    "/api/v1/reports/daily",
    response_model=DailyBotReportResponse,
    tags=["Telegram Bot API"],
    summary="24h-Gesamtbericht über alle Streamer (für täglichen Telegram-Cronjob)",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
async def api_v1_daily_report(
    hours: int = Query(24, ge=1, le=720, description="Auswertungszeitraum in Stunden (Standard: 24h)"),
    only_active: bool = Query(False, description="Wenn True, nur Streamer mit Einnahmen > 0 im Zeitraum"),
):
    init_db()
    # Report-Erzeugung aggregiert ALLE Streamer (DB) plus Redis-Diagnosen -
    # blockierend, gehoert vom Event-Loop weg.
    report_data = await asyncio.to_thread(generate_full_report_data, hours=hours, only_active=only_active)
    return DailyBotReportResponse(**report_data)


@app.post(
    "/api/v1/telegram/send-report",
    tags=["Telegram Bot API"],
    summary="Sendet den 24h-Bericht sofort über den integrierten Telegram-Bot",
    dependencies=[Depends(require_permission(PERM_REPORTS_SEND))],
)
async def api_v1_telegram_send_report(
    hours: int = Query(24, ge=1, le=720),
    chat_id: Optional[str] = Query(None, description="Optionale Ziel-Chat-ID (sonst TELEGRAM_CHAT_ID aus .env)"),
):
    init_db()
    res = await telegram_bot_service.send_report_now(chat_id=chat_id, hours=hours)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Senden fehlgeschlagen"))
    return res


@app.get(
    "/api/v1/streamers/{identifier}/report",
    response_model=StreamerReportCard,
    tags=["Telegram Bot API"],
    summary="Einzelabfrage für einen bestimmten Streamer per @username oder ID",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
def api_v1_streamer_single_report(
    identifier: str,
    hours: int = Query(24, ge=1, le=8760, description="Zeitraum in Stunden für die Auswertung (Standard: 24h)"),
):
    init_db()
    streamer = get_streamer_by_id_or_username(identifier)
    if not streamer:
        raise HTTPException(
            status_code=404,
            detail=f"Streamer '{identifier}' wurde nicht in der Datenbank gefunden.",
        )
    return _enrich_streamer_card(streamer, hours=hours)


# =====================================================================
# 3. ADMIN BACKEND- & MANAGEMENT-ENDPOINTS (GESCHÜTZT)
# =====================================================================

@app.get(
    "/api/live",
    tags=["Dashboard & Data"],
    dependencies=[Depends(require_permission(PERM_PUBLIC_VIEW))],
)
@app.get(
    "/api/v1/live",
    tags=["Telegram Bot API"],
    dependencies=[Depends(require_permission(PERM_PUBLIC_VIEW))],
)
async def api_live_streamers():
    """
    Aktuell live befindliche Streamer.

    Wird vom Telegram-Bot für ``/live`` genutzt. Der Bot fällt bei nicht
    erreichbarer API auf die lokale Datenbank zurück.
    """
    init_db()
    streamers = await asyncio.to_thread(get_live_streamers)
    return {
        "count": len(streamers),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "streamers": streamers,
    }


@app.get("/api/overview", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/overview", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
def api_overview(
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
    group_id: Optional[int] = Query(None, description="Optionale Streamer-Gruppe als Scope"),
):
    init_db()
    data = get_dashboard_overview(period=period, group_id=group_id)
    for s in data["streamers"]:
        uname = s["username"]
        s["is_tracking_active"] = monitor_manager.is_tracking(uname)
        s["monitor_status"] = monitor_manager.get_status(uname)
        s["worker_diagnostics"] = monitor_manager.get_worker_diagnostics(uname)
    sys_diag = monitor_manager.get_all_diagnostics()
    sys_diag["telegram_bot"] = telegram_bot_service.get_diagnostics()
    data["system"] = sys_diag
    data["gift_catalog"] = TIKTOK_GIFT_CATALOG
    data["revenue_profiles"] = [
        revenue_profile_summary(p) for p in list_revenue_profiles()
    ]
    return data


@app.get("/api/analytics", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/analytics", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
async def api_analytics(
    streamer_id: Optional[int] = Query(None, description="Optionale Streamer-ID für Einzelanalyse (sonst alle Streamer)"),
    group_id: Optional[int] = Query(None, description="Optionale Streamer-Gruppe als Scope"),
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
    force_refresh: bool = Query(False, description="Cache umgehen und neu berechnen"),
):
    return await asyncio.to_thread(
        get_analytics_data,
        streamer_id=streamer_id,
        period=period,
        group_id=group_id,
        force_refresh=force_refresh,
    )


@app.get(
    "/api/site-analytics",
    tags=["Site & Bot Analytics"],
    summary="Liefert aggregierte Daten zu Web-Traffic, Besuchern und Bot-Sessions",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
@app.get(
    "/api/v1/site-analytics",
    tags=["Site & Bot Analytics"],
    summary="Liefert aggregierte Daten zu Web-Traffic, Besuchern und Bot-Sessions",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
def api_site_analytics(
    period: str = Query("today", description="all | today | 24h | 7d | 30d"),
):
    init_db()
    data = get_site_analytics_overview(period=period)
    overview = get_dashboard_overview(period=period)
    workers_list = []
    for s in overview.get("streamers", []):
        uname = s["username"]
        diag = monitor_manager.get_worker_diagnostics(uname)
        status = monitor_manager.get_status(uname)
        workers_list.append({
            "id": s["id"],
            "username": uname,
            "display_name": s.get("display_name") or uname,
            "avatar_url": s.get("avatar_url"),
            "is_live": s.get("is_live", 0),
            "is_monitoring": monitor_manager.is_tracking(uname),
            "status": status,
            "connected_since": diag.get("connected_since") if diag else None,
            "total_diamonds": s.get("total_diamonds", 0),
            "gifts_received_session": diag.get("gifts_received_session", 0) if diag else 0,
            "reconnect_count": diag.get("reconnect_attempts", 0) if diag else 0,
            "last_seen_live": s.get("last_seen_live"),
            "last_error": diag.get("last_error") if diag else (s.get("last_error") or ""),
        })
    data["tiktok_workers"] = workers_list
    data["recent_challenges"] = admin_auth_manager.get_recent_challenges(limit=25)
    data["telegram_diagnostics"] = telegram_bot_service.get_diagnostics()
    return data


@app.get(
    "/api/site-analytics/api-calls",
    tags=["Site & Bot Analytics"],
    summary="Liefert detaillierte Statistiken und Logs zu externen API-Aufrufen",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
@app.get(
    "/api/v1/site-analytics/api-calls",
    tags=["Site & Bot Analytics"],
    summary="Liefert detaillierte Statistiken und Logs zu externen API-Aufrufen",
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
async def api_site_analytics_api_calls(
    period: str = Query("today", description="all | today | 24h | 7d | 30d"),
    only_external: bool = Query(True, description="Nur externe API-Calls oder alle protokollieren"),
):
    init_db()
    return await asyncio.to_thread(get_api_analytics_overview, period=period, only_external=only_external)


@app.get(
    "/api/donor-radar",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert aggregierte Daten für das Spender-Radar (Whales, Sharks, Dolphins & Cross-Streamer)",
    dependencies=[Depends(verify_radar_access)],
)
@app.get(
    "/api/v1/donor-radar",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert aggregierte Daten für das Spender-Radar (Whales, Sharks, Dolphins & Cross-Streamer)",
    dependencies=[Depends(verify_radar_access)],
)
async def api_donor_radar(
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
    min_tier: Optional[str] = Query(None, description="whale | shark | dolphin"),
    streamer_id: Optional[int] = Query(None, description="Filter nach Streamer-ID"),
    cross_streamer_only: bool = Query(False, description="Nur Spender mit >= 2 Streamern anzeigen"),
    vip_only: bool = Query(False, description="Nur Spender auf der VIP-Watchlist anzeigen"),
    search: Optional[str] = Query(None, description="Suchbegriff für Username / Nickname"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    init_db()
    data = await asyncio.to_thread(
        get_donor_radar_data,
        period=period,
        min_tier=min_tier,
        streamer_id=streamer_id,
        cross_streamer_only=cross_streamer_only,
        vip_only=vip_only,
        search=search,
        limit=limit,
        offset=offset,
    )
    return {"ok": True, "data": data}


@app.get(
    "/api/donor-radar/donors/{username}",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert ein detailliertes Spender-Dossier inkl. Streamer-Verteilung, Top-Gifts und Chat-Historie",
    dependencies=[Depends(verify_radar_access)],
)
@app.get(
    "/api/v1/donor-radar/donors/{username}",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert ein detailliertes Spender-Dossier inkl. Streamer-Verteilung, Top-Gifts und Chat-Historie",
    dependencies=[Depends(verify_radar_access)],
)
async def api_donor_detail(username: str):
    init_db()
    details = await asyncio.to_thread(get_donor_details, username)
    if not details:
        raise HTTPException(status_code=404, detail="Spender nicht gefunden")
    return {"ok": True, "data": details}


@app.post(
    "/api/donor-radar/donors/{username}/crm",
    tags=["Spenderradar & Chatlog"],
    summary="Aktualisiert VIP-Status, Tags und Notizen für einen Spender",
    dependencies=[Depends(verify_radar_write_access)],
)
@app.post(
    "/api/v1/donor-radar/donors/{username}/crm",
    tags=["Spenderradar & Chatlog"],
    summary="Aktualisiert VIP-Status, Tags und Notizen für einen Spender",
    dependencies=[Depends(verify_radar_write_access)],
)
async def api_update_donor_crm(username: str, req: DonorCRMUpdateRequest):
    init_db()
    res = await asyncio.to_thread(
        save_donor_crm,
        username=username,
        is_vip=req.is_vip,
        tags=req.tags,
        notes=req.notes,
    )
    return {"ok": True, "data": res}


@app.post(
    "/api/donor-radar/donors/{username}/toggle-vip",
    tags=["Spenderradar & Chatlog"],
    summary="Schaltet den VIP-Watchlist-Status eines Spenders um",
    dependencies=[Depends(verify_radar_write_access)],
)
@app.post(
    "/api/v1/donor-radar/donors/{username}/toggle-vip",
    tags=["Spenderradar & Chatlog"],
    summary="Schaltet den VIP-Watchlist-Status eines Spenders um",
    dependencies=[Depends(verify_radar_write_access)],
)
async def api_toggle_donor_vip(username: str):
    init_db()
    res = await asyncio.to_thread(toggle_donor_vip, username)
    return {"ok": True, "data": res}


@app.get(
    "/api/donor-radar/whale-alerts",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert Echtzeit-Großspenden (Whale- & Shark-Events) für Live-Ticker und Audio-Alerts",
    dependencies=[Depends(verify_radar_access)],
)
@app.get(
    "/api/v1/donor-radar/whale-alerts",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert Echtzeit-Großspenden (Whale- & Shark-Events) für Live-Ticker und Audio-Alerts",
    dependencies=[Depends(verify_radar_access)],
)
async def api_whale_alerts(
    min_coins: int = Query(1000, ge=50, le=100000, description="Mindestanzahl Coins für den Whale-Alert"),
    after_id: Optional[int] = Query(None, description="Nur Geschenke mit ID > after_id abrufen"),
    limit: int = Query(20, ge=1, le=100),
):
    init_db()
    alerts = await asyncio.to_thread(
        get_recent_whale_gifts,
        min_coins=min_coins,
        after_id=after_id,
        limit=limit,
    )
    return {"ok": True, "alerts": alerts}


@app.get(
    "/api/donor-radar/loyalty-and-overlap",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert netzwerkweite Frontenwechsler-Analyse und Streamer-Überschneidungsmatrix",
    dependencies=[Depends(verify_radar_access)],
)
@app.get(
    "/api/v1/donor-radar/loyalty-and-overlap",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert netzwerkweite Frontenwechsler-Analyse und Streamer-Überschneidungsmatrix",
    dependencies=[Depends(verify_radar_access)],
)
async def api_loyalty_and_overlap(
    min_coins: int = Query(50, ge=1, description="Mindestmünzen für Frontenwechsler"),
    days_recent: int = Query(14, ge=1, le=90, description="Zeitfenster für die aktuelle Periode in Tagen"),
):
    init_db()
    data = await asyncio.to_thread(
        get_network_loyalty_and_overlap,
        min_coins=min_coins,
        days_recent=days_recent,
    )
    return {"ok": True, "data": data}


@app.get(
    "/api/chat-logs",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert Live- und historische Chatlogs pro Streamer oder global",
    dependencies=[Depends(verify_radar_access)],
)
@app.get(
    "/api/v1/chat-logs",
    tags=["Spenderradar & Chatlog"],
    summary="Liefert Live- und historische Chatlogs pro Streamer oder global",
    dependencies=[Depends(verify_radar_access)],
)
async def api_chat_logs(
    streamer_id: Optional[int] = Query(None, description="Filter nach Streamer-ID"),
    session_id: Optional[int] = Query(None, description="Filter nach Stream-Session-ID"),
    search: Optional[str] = Query(None, description="Textsuche in Chat-Nachrichten"),
    username: Optional[str] = Query(None, description="Direkter Filter nach TikTok-Nutzernamen"),
    min_tier: Optional[str] = Query(None, description="whale | shark | dolphin"),
    only_whales: bool = Query(False, description="Nur Spender-Nachrichten anzeigen"),
    before_id: Optional[int] = Query(None, description="Ältere Nachrichten abrufen (Paginierung)"),
    after_id: Optional[int] = Query(None, description="Neuere Nachrichten abrufen (Live-Polling)"),
    order_dir: str = Query("DESC", description="ASC oder DESC"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    include_total: bool = Query(False, description="Gesamtzahl berechnen"),
):
    init_db()
    clean_uname = username if isinstance(username, str) else None
    clean_search = search if isinstance(search, str) else None
    clean_order = order_dir if isinstance(order_dir, str) else "DESC"
    clean_limit = limit if isinstance(limit, int) else 50
    clean_offset = offset if isinstance(offset, int) else 0
    # Gesamtzahl nur berechnen, wenn explizit gefordert und kein Cursor-Streaming (after_id/before_id) aktiv ist
    clean_total = bool(include_total) if (include_total and not after_id and not before_id) else False

    messages, total_count = await asyncio.to_thread(
        get_chat_messages,
        streamer_id=streamer_id if isinstance(streamer_id, int) else None,
        session_id=session_id if isinstance(session_id, int) else None,
        limit=clean_limit,
        offset=clean_offset,
        search=clean_search,
        username=clean_uname,
        min_tier=min_tier if isinstance(min_tier, str) else None,
        only_whales=only_whales if isinstance(only_whales, bool) else False,
        before_id=before_id if isinstance(before_id, int) else None,
        after_id=after_id if isinstance(after_id, int) else None,
        order_dir=clean_order,
        include_total=clean_total,
    )
    return {
        "ok": True,
        "messages": messages,
        "count": len(messages),
        "total": total_count,
        "limit": limit,
        "offset": offset,
    }


@app.get(
    "/api/chat-intelligence/sessions",
    tags=["Chat Intelligence"],
    summary="Liefert Stream-Sessions mit Chat-Anzahl für das Dropdown",
    dependencies=[Depends(verify_chat_intelligence_access)],
)
@app.get(
    "/api/v1/chat-intelligence/sessions",
    tags=["Chat Intelligence"],
    summary="Liefert Stream-Sessions mit Chat-Anzahl für das Dropdown",
    dependencies=[Depends(verify_chat_intelligence_access)],
)
async def api_chat_intelligence_sessions(
    streamer_id: Optional[int] = Query(None, description="Optionaler Streamer-ID Filter"),
    status: Optional[str] = Query(None, description="active | ended"),
    limit: int = Query(60, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    init_db()
    sessions = await asyncio.to_thread(
        get_stream_sessions,
        streamer_id=streamer_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return {"ok": True, "sessions": sessions, "count": len(sessions)}


@app.get(
    "/api/chat-intelligence/analysis",
    tags=["Chat Intelligence"],
    summary="Analysiert Chatnachrichten (Wortwolke, Top-Phrasen, Emojis, KPIs)",
    dependencies=[Depends(verify_chat_intelligence_access)],
)
@app.get(
    "/api/v1/chat-intelligence/analysis",
    tags=["Chat Intelligence"],
    summary="Analysiert Chatnachrichten (Wortwolke, Top-Phrasen, Emojis, KPIs)",
    dependencies=[Depends(verify_chat_intelligence_access)],
)
async def api_chat_intelligence_analysis(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    session_id: Optional[int] = Query(None, description="Stream-Session-ID"),
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
    min_word_len: int = Query(3, ge=2, le=10),
    limit_words: int = Query(80, ge=10, le=200),
    limit_phrases: int = Query(30, ge=5, le=100),
    limit_emojis: int = Query(25, ge=5, le=50),
):
    init_db()
    analysis = await asyncio.to_thread(
        get_chat_analysis,
        streamer_id=streamer_id,
        session_id=session_id,
        period=period,
        min_word_len=min_word_len,
        limit_words=limit_words,
        limit_phrases=limit_phrases,
        limit_emojis=limit_emojis,
    )
    return {"ok": True, "data": analysis}


@app.get(
    "/api/chat-intelligence/export",
    tags=["Chat Intelligence"],
    summary="Exportiert Chatnachrichten eines Streams als CSV, JSON oder Textdatei",
    dependencies=[
        Depends(verify_chat_intelligence_access),
        Depends(require_permission(PERM_EXPORT_DOWNLOAD)),
    ],
)
@app.get(
    "/api/v1/chat-intelligence/export",
    tags=["Chat Intelligence"],
    summary="Exportiert Chatnachrichten eines Streams als CSV, JSON oder Textdatei",
    dependencies=[
        Depends(verify_chat_intelligence_access),
        Depends(require_permission(PERM_EXPORT_DOWNLOAD)),
    ],
)
async def api_chat_intelligence_export(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    session_id: Optional[int] = Query(None, description="Stream-Session-ID"),
    search: Optional[str] = Query(None, description="Suchbegriff"),
    username: Optional[str] = Query(None, description="Optionaler Filter nach Username"),
    only_whales: bool = Query(False, description="Nur Wale/VIPs"),
    format: str = Query("csv", description="csv | txt | json"),
):
    init_db()
    rows = await asyncio.to_thread(
        get_chat_export_data,
        streamer_id=streamer_id,
        session_id=session_id,
        search=search,
        username=username,
        only_whales=only_whales,
    )

    filename_part = f"session_{session_id}" if session_id else (f"streamer_{streamer_id}" if streamer_id else "all")
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")

    if format.lower() == "json":
        import json as py_json
        content = py_json.dumps(rows, ensure_ascii=False, indent=2)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="toktracker_chat_{filename_part}_{timestamp_str}.json"'},
        )
    elif format.lower() == "txt":
        lines = []
        lines.append(f"# TokTracker Chatlog Export - {filename_part} - {timestamp_str}")
        lines.append(f"# Gesamt Nachrichten: {len(rows)}")
        lines.append("# " + "=" * 60)
        for r in rows:
            whale_tag = f"[{r['whale_tier'].upper()}] " if r.get("is_whale") and r.get("whale_tier") else ""
            lines.append(f"[{r.get('created_at', '')}] [@{r.get('streamer_username', '')}] {whale_tag}{r.get('nickname', '')} (@{r.get('username', '')}): {r.get('comment', '')}")
        content = "\n".join(lines)
        return Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="toktracker_chat_{filename_part}_{timestamp_str}.txt"'},
        )
    else:
        output = io.StringIO()
        writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["ID", "Timestamp", "Streamer", "SessionID", "UserID", "Username", "Nickname", "IsWhale", "WhaleTier", "Message"])
        for r in rows:
            writer.writerow([
                r.get("id"),
                r.get("created_at"),
                r.get("streamer_username"),
                r.get("session_id") or "",
                r.get("user_id") or "",
                r.get("username"),
                r.get("nickname"),
                1 if r.get("is_whale") else 0,
                r.get("whale_tier") or "",
                r.get("comment"),
            ])
        content = output.getvalue()
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="toktracker_chat_{filename_part}_{timestamp_str}.csv"'},
        )


@app.get("/api/battles", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/battles", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
async def api_get_battles(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
    result: Optional[str] = Query(None, description="WIN | LOSE | DRAW | ONGOING"),
    mode: Optional[str] = Query(None, description="1v1 | 2v2"),
    search: Optional[str] = Query(None, description="Suche nach Gegner-Name"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    init_db()
    await asyncio.to_thread(monitor_manager.autostart_from_db)
    data = await asyncio.to_thread(
        get_battles_list,
        streamer_id=streamer_id,
        period=period,
        result_filter=result,
        mode_filter=mode,
        search=search,
        limit=limit,
        offset=offset,
    )
    # Laufende Battles aus aktiven Workern erfassen (konsolidiert)
    diag = await asyncio.to_thread(monitor_manager.get_all_diagnostics)
    overview = await asyncio.to_thread(get_dashboard_overview, period=period)
    streamers_summary = {s["id"]: s for s in overview.get("streamers", [])}
    for s in overview.get("streamers", []):
        streamers_summary[s["username"].lower()] = s
    data["live_active_battles"] = consolidate_live_battles(
        diag.get("workers", []),
        streamers_summary,
        filter_streamer_id=streamer_id,
    )
    return data


@app.get("/api/battles/stats", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/battles/stats", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
async def api_get_battle_stats(
    streamer_id: Optional[int] = Query(None, description="Streamer-ID"),
    period: str = Query("all", description="all | today | 24h | 7d | 30d"),
):
    init_db()
    await asyncio.to_thread(monitor_manager.autostart_from_db)
    return await asyncio.to_thread(get_battle_stats, streamer_id=streamer_id, period=period)


@app.get("/api/battles/{battle_id}", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/battles/{battle_id}", tags=["TikTok Battles"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
async def api_get_battle_detail(battle_id: int):
    init_db()
    battle = await asyncio.to_thread(get_battle_details, battle_id, include_raw=True, include_gifts=True)
    if not battle:
        raise HTTPException(status_code=404, detail="Battle nicht gefunden")
    return battle


@app.get("/api/system/status", tags=["System & Workers"], dependencies=[Depends(require_permission(PERM_SYSTEM_VIEW))])
@app.get("/api/v1/system/status", tags=["System & Workers"], dependencies=[Depends(require_permission(PERM_SYSTEM_VIEW))])
async def api_system_status():
    diag = await asyncio.to_thread(monitor_manager.get_all_diagnostics)
    diag["telegram_bot"] = telegram_bot_service.get_diagnostics()
    diag["system_health"] = await asyncio.to_thread(get_system_health)
    return diag


def _db_ping_sync() -> None:
    with get_db() as conn:
        conn.execute("SELECT 1").fetchone()


@app.get(
    "/api/health",
    tags=["System & Workers"],
    summary="Liveness-/Readiness-Check für Docker-Healthchecks und Monitoring (ohne Auth)",
)
async def api_health():
    """
    Schlanker Healthcheck: prüft DB-Verbindung und (falls konfiguriert) den Bus.
    Liefert 200 bei OK und 503 bei Degradierung – ohne interne Details preiszugeben.
    """
    health = {"status": "ok", "database": "ok", "bus": "ok", "version": __version__}

    try:
        await asyncio.to_thread(_db_ping_sync)
    except Exception as exc:  # noqa: BLE001 - Healthcheck darf nie werfen
        logger.warning("Healthcheck: Datenbank nicht erreichbar (%s)", exc)
        health["database"] = "error"
        health["status"] = "degraded"

    if config.has_redis:
        try:
            await asyncio.wait_for(
                get_bus().set_kv("tt:hb:api-health", str(int(time.time())), ttl=30),
                timeout=2.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Healthcheck: Bus nicht erreichbar (%s)", exc)
            health["bus"] = "error"
            health["status"] = "degraded"

    return JSONResponse(status_code=200 if health["status"] == "ok" else 503, content=health)


@app.get("/api/system/health", tags=["System & Workers"], dependencies=[Depends(require_permission(PERM_SYSTEM_VIEW))])
@app.get("/api/v1/system/health", tags=["System & Workers"], dependencies=[Depends(require_permission(PERM_SYSTEM_VIEW))])
async def api_system_health(force_refresh: bool = False):
    return await asyncio.to_thread(get_system_health, force_refresh)


@app.get("/api/streamers/{identifier}", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/streamers/{identifier}", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
def api_streamer_detail(identifier: str, period: str = Query("all")):
    init_db()
    s_row = get_streamer_by_id_or_username(identifier)
    if not s_row:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    detail = get_streamer_detail(s_row["id"], period=period)
    if not detail:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    uname = detail["streamer"]["username"]
    detail["streamer"]["is_tracking_active"] = monitor_manager.is_tracking(uname)
    detail["streamer"]["monitor_status"] = monitor_manager.get_status(uname)
    detail["streamer"]["worker_diagnostics"] = monitor_manager.get_worker_diagnostics(uname)
    return detail


def _group_http_error(exc: ValueError) -> HTTPException:
    message = str(exc)
    status = 409 if "existiert bereits" in message else 400
    return HTTPException(status_code=status, detail=message)


@app.get("/api/streamer-groups", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
@app.get("/api/v1/streamer-groups", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))])
async def api_list_streamer_groups():
    init_db()
    groups = await asyncio.to_thread(list_streamer_groups)
    return {"ok": True, "count": len(groups), "groups": groups}


@app.post("/api/streamer-groups", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.post("/api/v1/streamer-groups", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
async def api_create_streamer_group(payload: StreamerGroupCreateRequest):
    init_db()
    try:
        group = await asyncio.to_thread(
            create_streamer_group,
            payload.name,
            payload.description or "",
            payload.color or "",
            payload.streamer_ids,
        )
    except ValueError as exc:
        raise _group_http_error(exc) from exc
    return {"ok": True, "group": group}


@app.put("/api/streamer-groups/{group_id}", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.put("/api/v1/streamer-groups/{group_id}", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
async def api_update_streamer_group(group_id: int, payload: StreamerGroupUpdateRequest):
    init_db()
    if not await asyncio.to_thread(get_streamer_group, group_id):
        raise HTTPException(status_code=404, detail="Gruppe nicht gefunden")
    try:
        group = await asyncio.to_thread(
            update_streamer_group,
            group_id,
            payload.name,
            payload.description,
            payload.color,
        )
    except ValueError as exc:
        raise _group_http_error(exc) from exc
    return {"ok": True, "group": group}


@app.delete("/api/streamer-groups/{group_id}", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.delete("/api/v1/streamer-groups/{group_id}", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
async def api_delete_streamer_group(group_id: int):
    init_db()
    deleted = await asyncio.to_thread(delete_streamer_group, group_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Gruppe nicht gefunden")
    return {"ok": True, "deleted": group_id}


@app.put("/api/streamer-groups/{group_id}/members", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.put("/api/v1/streamer-groups/{group_id}/members", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
async def api_set_streamer_group_members(group_id: int, payload: StreamerGroupMembersRequest):
    init_db()
    if not await asyncio.to_thread(get_streamer_group, group_id):
        raise HTTPException(status_code=404, detail="Gruppe nicht gefunden")
    streamer_ids = await asyncio.to_thread(
        set_streamer_group_members, group_id, payload.streamer_ids
    )
    group = await asyncio.to_thread(get_streamer_group, group_id)
    return {"ok": True, "streamer_ids": streamer_ids, "group": group}


@app.post("/api/streamers", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.post("/api/v1/streamers", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
async def api_add_streamer(payload: StreamerCreateRequest):
    init_db()
    username = payload.username.strip().lstrip("@").lower()
    if not username:
        raise HTTPException(status_code=400, detail="Bitte einen gültigen TikTok @username eingeben.")

    profile = await asyncio.to_thread(fetch_tiktok_user_info, username)
    display_name = payload.display_name or profile.get("display_name") or username

    streamer = await asyncio.to_thread(
        upsert_streamer,
        username=username,
        display_name=display_name,
        avatar_url=profile.get("avatar_url"),
        room_id=profile.get("room_id"),
        follower_count=profile.get("follower_count"),
        is_live=profile.get("is_live"),
        auto_monitor=payload.auto_track and payload.auto_reconnect,
    )

    track_info = None
    if payload.auto_track:
        track_info = monitor_manager.start_tracking(
            streamer["id"], streamer["username"], auto_reconnect=payload.auto_reconnect
        )

    return {
        "ok": True,
        "streamer": streamer,
        "profile_fetched": profile,
        "tracking": track_info,
    }


@app.post("/api/streamers/{identifier}/refresh", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.post("/api/v1/streamers/{identifier}/refresh", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
def api_refresh_streamer(identifier: str):
    init_db()
    row = get_streamer_by_id_or_username(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    profile = fetch_tiktok_user_info(row["username"])
    updated = upsert_streamer(
        username=row["username"],
        display_name=profile.get("display_name") or row["display_name"],
        avatar_url=profile.get("avatar_url") or row["avatar_url"],
        room_id=profile.get("room_id"),
        follower_count=profile.get("follower_count") or row["follower_count"],
        is_live=profile.get("is_live"),
    )
    return {"ok": True, "streamer": updated, "profile": profile}


@app.post("/api/streamers/{identifier}/track", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.post("/api/v1/streamers/{identifier}/track", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
def api_toggle_tracking(identifier: str, payload: Optional[TrackActionRequest] = None):
    init_db()
    req = payload or TrackActionRequest()
    row = get_streamer_by_id_or_username(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    username = row["username"]
    currently_tracking = monitor_manager.is_tracking(username)

    if req.action == "stop" or (req.action == "toggle" and currently_tracking):
        return monitor_manager.stop_tracking(username)
    return monitor_manager.start_tracking(
        row["id"], username, auto_reconnect=req.auto_reconnect
    )


@app.delete("/api/streamers/{identifier}", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
@app.delete("/api/v1/streamers/{identifier}", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_STREAMERS_MANAGE))])
def api_delete_streamer(identifier: str):
    init_db()
    row = get_streamer_by_id_or_username(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Streamer nicht gefunden")

    monitor_manager.stop_tracking(row["username"])
    delete_streamer(row["id"])
    return {"ok": True, "deleted_username": row["username"]}


@app.post("/api/gifts", tags=["Dashboard & Data"], dependencies=[Depends(require_permission(PERM_GIFTS_BOOK))])
@app.post("/api/v1/gifts", tags=["Telegram Bot API"], dependencies=[Depends(require_permission(PERM_GIFTS_BOOK))])
async def api_record_gift(payload: GiftCreateRequest):
    init_db()
    streamer_id = payload.streamer_id
    if not streamer_id and payload.username:
        s = await asyncio.to_thread(upsert_streamer, username=payload.username)
        streamer_id = s["id"]

    if not streamer_id:
        raise HTTPException(status_code=400, detail="streamer_id oder username erforderlich.")

    sender_username = payload.sender_username.strip().lstrip("@") or "live_viewer"
    sender_nickname = (payload.sender_nickname or sender_username).strip()

    event, created = await asyncio.to_thread(
        record_gift_event,
        streamer_id=int(streamer_id),
        sender_username=sender_username,
        sender_nickname=sender_nickname,
        gift_name=payload.gift_name.strip(),
        diamond_count=payload.diamond_count,
        repeat_count=payload.repeat_count,
        source=payload.source,
    )
    return {"ok": True, "created": created, "event": event}


# =====================================================================
# AUSGELAGERTE ROUTER (siehe routers/)
# =====================================================================
# Die Router werden erst hier registriert, damit die Reihenfolge der übrigen
# Routen unverändert bleibt und die Middlewares weiterhin global greifen.

app.include_router(account_requests_router)
app.include_router(revenue_router)
app.include_router(exports_router)
app.include_router(system_router)
app.include_router(access_router)
app.include_router(alerts_router)
app.include_router(api_keys_router)
app.include_router(collages_router)


if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host=config.app_host,
        port=config.app_port,
        reload=False,
        loop="uvloop" if UVLOOP_AVAILABLE else "asyncio",
    )
