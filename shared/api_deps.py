"""
FastAPI-Auth-Dependencies: Session-Cookie, API-Key und Capability-Prüfung.

Liegt bewusst unter ``shared``, damit ausgelagerte Router (``routers/*``) die
Dependencies verwenden können, ohne ``app`` zu importieren. Ein Import aus
``app`` wäre zirkulär, weil ``app`` die Router registriert.
"""

import hmac
import logging
from typing import Any, Dict, List, Optional

from fastapi import Cookie, Header, HTTPException, Query, Request

from shared.api_keys import ApiKeyEntry, match_api_key, parse_api_key_entries
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.config import config
from shared.database import (
    get_settings,
    get_telegram_user_by_identifier,
    get_telegram_user_permission_overrides,
    get_web_user_by_id,
)
from shared.permissions import (
    ALL_PERMISSIONS,
    ROLE_ADMIN,
    ROLE_VIEWER,
    has_permission,
    is_blocked,
    normalize_role,
)

logger = logging.getLogger("toktracker.auth")


def api_key_matches(provided: str, configured: str) -> bool:
    """Vergleicht API-Keys in konstanter Zeit (Timing-Angriffe vermeiden)."""
    if not provided or not configured:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), configured.encode("utf-8"))


def provided_api_key(x_api_key: Optional[str], query_api_key: Optional[str]) -> str:
    """Header hat Vorrang; Query-Parameter nur bei ALLOW_API_KEY_QUERY=1."""
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if query_api_key and config.allow_api_key_query:
        return query_api_key.strip()
    return ""


def extract_session_token(
    toktracker_admin_session: Optional[str],
    x_admin_session: Optional[str],
    authorization: Optional[str],
) -> Optional[str]:
    token = toktracker_admin_session or x_admin_session
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    return token


def enrich_session_permissions(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Ergänzt die Session um aktuelle Kontodaten und Rechte-Overrides."""
    if not payload:
        return payload

    grants: List[str] = []
    denies: List[str] = []
    telegram_id = payload.get("telegram_id")
    web_user_id = payload.get("web_user_id")

    if web_user_id is not None:
        # Lokale Konten haben bewusst keine Telegram-Identität und keine
        # telegram_user_permissions-FK. Ihre Rolle und Sperre kommen aus web_users.
        if telegram_id is not None:
            payload["role"] = ROLE_VIEWER
            payload["is_allowed"] = 0
        else:
            try:
                user_row = get_web_user_by_id(int(web_user_id))
                if user_row:
                    payload["role"] = normalize_role(user_row.get("role"))
                    payload["is_allowed"] = int(user_row.get("is_allowed") or 0)
                    payload["sub"] = user_row.get("username") or payload.get("sub")
                    payload["auth_provider"] = "local"
                else:
                    payload["role"] = ROLE_VIEWER
                    payload["is_allowed"] = 0
            except Exception as exc:
                logger.warning("Web-Kontodaten konnten nicht geladen werden; Session wird abgelehnt: %s", exc)
                payload["role"] = ROLE_VIEWER
                payload["is_allowed"] = 0
    elif telegram_id is not None:
        try:
            # Nur die unveränderliche Telegram-ID verknüpft eine Session mit
            # DB-Rechten. Das Sub-Label delegierter OTP-Sessions wird niemals
            # als Benutzername nachgeladen.
            user_row = get_telegram_user_by_identifier(int(telegram_id))
            if user_row:
                overrides = get_telegram_user_permission_overrides(int(user_row["id"]))
                grants = list(overrides.get("grants") or [])
                denies = list(overrides.get("denies") or [])
                payload["role"] = normalize_role(user_row.get("role"))
                payload["is_allowed"] = int(user_row.get("is_allowed") or 0)
            else:
                payload["role"] = ROLE_VIEWER
                payload["is_allowed"] = 0
        except Exception as exc:
            logger.warning("Rechte konnten nicht geladen werden; Session wird abgelehnt: %s", exc)
            payload["role"] = ROLE_VIEWER
            payload["is_allowed"] = 0

    payload["permission_grants"] = grants
    payload["permission_denies"] = denies
    return payload


def verify_session_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    """Verifiziert ein Session-Token und reichert es mit effektiven Rechten an."""
    return enrich_session_permissions(admin_auth_manager.verify_session_token(token))


def session_payload_from_request(request: Request) -> Optional[Dict[str, Any]]:
    """Liest die Session aus Cookie/Header einer normalen Browser-Anfrage."""
    token = extract_session_token(
        request.cookies.get(AdminAuthManager.COOKIE_NAME),
        request.headers.get("x-admin-session"),
        request.headers.get("authorization"),
    )
    return verify_session_token(token)


def _api_key_payload(api_key_name: Optional[str] = None) -> Dict[str, Any]:
    return {
        "sub": "api_key",
        "role": ROLE_ADMIN,
        "is_allowed": True,
        "permissions": sorted(ALL_PERMISSIONS),
        "api_key_name": api_key_name,
    }


def configured_api_key_entries() -> List[ApiKeyEntry]:
    """
    Aktive API-Keys: Env-Keys plus verwaltete Settings-Keys.

    Env-Keys (``TIKTOK_API_KEYS``/``TIKTOK_API_KEY``) bleiben immer aktiv und
    sind schreibgeschützt. Über die UI verwaltete Keys liegen in
    ``settings.api_keys`` und werden ergänzt, damit neue Keys auch dann
    funktionieren, wenn noch ein Legacy-Env-Key gesetzt ist.
    """
    entries = list(config.api_key_entries)
    seen = {entry.secret for entry in entries}

    settings = get_settings()
    raw = settings.get("api_keys") or settings.get("api_key") or ""
    for entry in parse_api_key_entries(str(raw)):
        if entry.secret not in seen:
            entries.append(entry)
            seen.add(entry.secret)
    return entries


def match_configured_api_key(provided: str) -> Optional[str]:
    """Liefert den Namen des passenden API-Keys oder ``None``."""
    clean = (provided or "").strip()
    if not clean:
        return None
    return match_api_key(clean, configured_api_key_entries())


def resolve_access_payload(
    toktracker_admin_session: Optional[str],
    x_admin_session: Optional[str],
    authorization: Optional[str],
    x_api_key: Optional[str],
    api_key: Optional[str],
    permission: Optional[str] = None,
) -> Dict[str, Any]:
    token = extract_session_token(toktracker_admin_session, x_admin_session, authorization)
    session_payload = verify_session_token(token)
    if session_payload:
        if permission and not has_permission(session_payload, permission):
            raise HTTPException(
                status_code=403,
                detail=f"Zugriff verweigert: Das Recht '{permission}' fehlt für diese Rolle.",
            )
        return session_payload

    provided = provided_api_key(x_api_key, api_key)
    matched_name = match_configured_api_key(provided)
    if matched_name:
        return _api_key_payload(matched_name)

    raise HTTPException(
        status_code=401,
        detail="Nicht autorisiert. Bitte unter /login per Telegram authentifizieren oder gültigen X-API-Key übergeben.",
    )


def require_permission(permission: str):
    """FastAPI-Dependency-Factory: verlangt eine bestimmte Capability."""

    def dependency(
        toktracker_admin_session: Optional[str] = Cookie(default=None),
        x_admin_session: Optional[str] = Header(default=None, alias="X-Admin-Session"),
        authorization: Optional[str] = Header(default=None, alias="Authorization"),
        x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
        api_key: Optional[str] = Query(default=None, description="Optionaler API-Key per Query-Parameter"),
    ) -> Dict[str, Any]:
        return resolve_access_payload(
            toktracker_admin_session,
            x_admin_session,
            authorization,
            x_api_key,
            api_key,
            permission=permission,
        )

    return dependency


def verify_admin_or_api_key(
    toktracker_admin_session: Optional[str] = Cookie(default=None),
    x_admin_session: Optional[str] = Header(default=None, alias="X-Admin-Session"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None, description="Optionaler API-Key per Query-Parameter"),
) -> Dict[str, Any]:
    """
    Schützt alle reinen Admin-Endpunkte (Einstellungen, Nutzerverwaltung,
    Demo-Daten, destruktive Streamer-Aktionen).
    """
    payload = resolve_access_payload(
        toktracker_admin_session,
        x_admin_session,
        authorization,
        x_api_key,
        api_key,
    )
    if normalize_role(payload.get("role")) != ROLE_ADMIN or is_blocked(payload.get("is_allowed", True)):
        raise HTTPException(
            status_code=403,
            detail="Zugriff verweigert: Dieser Bereich ist Administratoren vorbehalten.",
        )
    return payload
