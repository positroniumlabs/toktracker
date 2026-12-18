"""Öffentliche Kontoanträge und ihre administrativen Freigaben."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any, Dict
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from shared.api_deps import require_permission
from shared.bot_client import bot_client as telegram_bot_service
from shared.config import config
from shared.database import (
    activate_account_setup,
    approve_account_request,
    create_account_request,
    get_account_request,
    init_db,
    issue_account_setup_token,
    list_account_requests,
    mark_account_notification,
    reject_account_request,
)
from shared.permissions import (
    PERM_USERS_MANAGE,
    ROLE_ADMIN,
    normalize_role,
    role_priority,
)
from shared.ratelimit import check_rate_limit, reset_rate_limit
from shared.schemas import (
    AccountRequestApprovalPayload,
    AccountRequestCreatePayload,
    AccountSetupPayload,
)

logger = logging.getLogger("toktracker.account_requests")
router = APIRouter()

_BOT_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_PUBLIC_RATE_WINDOW = 3600
_SETUP_RATE_WINDOW = 900


def _client_ip(request: Request) -> str:
    if config.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for") or ""
        if forwarded.strip():
            return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


async def _enforce_rate_limit(
    request: Request,
    bucket: str,
    identifier: str,
    limit: int,
    window_seconds: int,
) -> None:
    result = await check_rate_limit(
        bucket,
        identifier,
        limit,
        window_seconds,
        fail_closed=True,
    )
    if not result.allowed:
        raise HTTPException(
            status_code=429,
            detail="Zu viele Anfragen. Bitte versuche es später erneut.",
            headers={"Retry-After": str(result.retry_after or window_seconds)},
        )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"


def _telegram_bot_username() -> str:
    username = str(config.telegram_bot_username or "").strip().lstrip("@")
    if not _BOT_USERNAME_RE.fullmatch(username) or not config.telegram_bot_token:
        raise HTTPException(
            status_code=503,
            detail="Der Telegram-Bot ist für Kontoanträge nicht vollständig konfiguriert.",
        )
    return username


def _setup_base_url(request: Request) -> str:
    configured = config.resolve_public_base_url().rstrip("/")
    if configured:
        return configured
    base = str(request.base_url).rstrip("/")
    prefix = str(getattr(request.state, "base_path", "") or "").rstrip("/")
    return f"{base}{prefix}"


def _setup_url(request: Request, token: str) -> str:
    return f"{_setup_base_url(request)}/account/setup?{urlencode({'token': token})}"


def _actor(session_payload: Dict[str, Any]) -> str:
    return str(
        session_payload.get("sub")
        or session_payload.get("admin_label")
        or session_payload.get("api_key_name")
        or "admin"
    )


def _assert_can_grant_role(session_payload: Dict[str, Any], requested_role: str) -> None:
    actor_role = normalize_role(session_payload.get("role"))
    clean_requested = normalize_role(requested_role)
    if clean_requested == ROLE_ADMIN and actor_role != ROLE_ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Die Administrator-Rolle darf nur von Administratoren vergeben werden.",
        )
    if role_priority(clean_requested) > role_priority(actor_role):
        raise HTTPException(
            status_code=403,
            detail="Es kann keine Rolle vergeben werden, die höher ist als die eigene.",
        )


def _safe_notification_error(error: Any, token: str, setup_url: str) -> str:
    text = str(error or "Telegram-Nachricht konnte nicht zugestellt werden.").strip()
    # Fehlertexte dürfen niemals den Einmal-Link in DB oder Logs übernehmen.
    text = text.replace(setup_url, "[setup-link]").replace(token, "[token]")
    return text[:512] or "Telegram-Nachricht konnte nicht zugestellt werden."


async def _deliver_setup_notification(
    request: Request,
    issued: Dict[str, Any],
) -> Dict[str, Any]:
    request_row = issued["request"]
    request_id = int(request_row["id"])
    token = str(issued["setup_token"])
    token_hash = str(issued["setup_token_hash"])
    setup_url = _setup_url(request, token)
    try:
        result = await telegram_bot_service.send_account_setup_message(
            chat_id=int(request_row["telegram_chat_id"]),
            username=str(request_row.get("username") or ""),
            setup_url=setup_url,
        )
    except Exception as exc:  # noqa: BLE001 - Versandfehler werden als Status sichtbar
        logger.warning("Telegram-Setup-Versand für Antrag %s nicht verfügbar: %s", request_id, type(exc).__name__)
        result = {"ok": False, "error": "Telegram-Bot ist nicht erreichbar."}

    sent = bool(isinstance(result, dict) and result.get("ok"))
    error = "" if sent else _safe_notification_error(
        result.get("error") if isinstance(result, dict) else None,
        token,
        setup_url,
    )
    try:
        await asyncio.to_thread(
            mark_account_notification,
            request_id,
            token_hash,
            sent,
            error,
        )
        fresh = await asyncio.to_thread(get_account_request, request_id)
    except Exception as exc:  # noqa: BLE001 - Freigabe darf nicht nachträglich kippen
        logger.warning("Versandstatus für Antrag %s konnte nicht gespeichert werden: %s", request_id, type(exc).__name__)
        fresh = request_row

    fresh = fresh or request_row
    return {
        "sent": sent,
        "status": fresh.get("notification_status") or ("sent" if sent else "failed"),
        "error": fresh.get("notification_error") or error,
        "request": fresh,
    }


@router.post(
    "/api/account-requests",
    tags=["Account Requests"],
    summary="Stellt einen lokalen Web-Kontoantrag ohne sofortigen Zugang",
)
@router.post(
    "/api/v1/account-requests",
    tags=["Account Requests"],
    summary="Stellt einen lokalen Web-Kontoantrag ohne sofortigen Zugang",
)
async def api_create_account_request(
    request: Request,
    payload: AccountRequestCreatePayload,
    response: Response,
) -> Dict[str, Any]:
    await _enforce_rate_limit(
        request,
        "account_request_ip",
        _client_ip(request),
        5,
        _PUBLIC_RATE_WINDOW,
    )
    if payload.website:
        raise HTTPException(status_code=400, detail="Der Antrag konnte nicht verarbeitet werden.")
    bot_username = _telegram_bot_username()
    try:
        await asyncio.to_thread(init_db)
        created = await asyncio.to_thread(
            create_account_request,
            payload.username,
            payload.telegram_username,
            payload.message,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Kontoantrag konnte nicht angelegt werden: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Der Antrag ist vorübergehend nicht verfügbar.") from exc

    token = str(created["telegram_token"])
    telegram_url = f"https://t.me/{quote(bot_username, safe='')}?start=account_{token}"
    _no_store(response)
    return {
        "ok": True,
        "request": created["request"],
        "telegram_url": telegram_url,
    }


@router.post(
    "/api/account/setup",
    tags=["Account Requests"],
    summary="Setzt das Passwort über einen Einmal-Link und aktiviert das Konto",
)
@router.post(
    "/api/v1/account/setup",
    tags=["Account Requests"],
    summary="Setzt das Passwort über einen Einmal-Link und aktiviert das Konto",
)
async def api_activate_account_setup(
    request: Request,
    payload: AccountSetupPayload,
    response: Response,
) -> Dict[str, Any]:
    await _enforce_rate_limit(
        request,
        "account_setup_ip",
        _client_ip(request),
        10,
        _SETUP_RATE_WINDOW,
    )
    token_identifier = hashlib.sha256(payload.token.encode("utf-8")).hexdigest()
    await _enforce_rate_limit(
        request,
        "account_setup_token",
        token_identifier,
        10,
        _SETUP_RATE_WINDOW,
    )
    if payload.password != payload.password_confirm:
        raise HTTPException(status_code=400, detail="Die Passwörter stimmen nicht überein.")
    try:
        await asyncio.to_thread(init_db)
        activated = await asyncio.to_thread(
            activate_account_setup,
            payload.token,
            payload.password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Kontoaktivierung fehlgeschlagen: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Die Aktivierung ist vorübergehend nicht verfügbar.") from exc

    await reset_rate_limit("account_setup_ip", _client_ip(request))
    await reset_rate_limit("account_setup_token", token_identifier)
    _no_store(response)
    return {
        "ok": True,
        "username": activated["user"]["username"],
        "login_url": "/login",
    }


@router.get(
    "/api/account-requests",
    tags=["Account Requests"],
    summary="Listet lokale Web-Kontoanträge für Administratoren",
    dependencies=[Depends(require_permission(PERM_USERS_MANAGE))],
)
@router.get(
    "/api/v1/account-requests",
    tags=["Account Requests"],
    summary="Listet lokale Web-Kontoanträge für Administratoren",
    dependencies=[Depends(require_permission(PERM_USERS_MANAGE))],
)
def api_list_account_requests() -> Dict[str, Any]:
    init_db()
    requests = list_account_requests()
    counts: Dict[str, int] = {}
    for row in requests:
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return {"requests": requests, "counts": counts}


@router.post(
    "/api/account-requests/{request_id}/approve",
    tags=["Account Requests"],
    summary="Gibt einen verifizierten Kontoantrag frei und sendet den Setup-Link",
)
@router.post(
    "/api/v1/account-requests/{request_id}/approve",
    tags=["Account Requests"],
    summary="Gibt einen verifizierten Kontoantrag frei und sendet den Setup-Link",
)
async def api_approve_account_request(
    request: Request,
    request_id: int,
    payload: AccountRequestApprovalPayload,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_USERS_MANAGE)),
) -> Dict[str, Any]:
    _assert_can_grant_role(session_payload, payload.role)
    try:
        await asyncio.to_thread(init_db)
        issued = await asyncio.to_thread(
            approve_account_request,
            request_id,
            payload.role,
            _actor(session_payload),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Kontoantrag %s konnte nicht freigegeben werden: %s", request_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Die Freigabe ist vorübergehend nicht verfügbar.") from exc

    delivery = await _deliver_setup_notification(request, issued)
    return {
        "ok": True,
        "request": delivery["request"],
        "notification": {
            "sent": delivery["sent"],
            "status": delivery["status"],
            "error": delivery["error"],
        },
    }


@router.post(
    "/api/account-requests/{request_id}/reject",
    tags=["Account Requests"],
    summary="Lehnt einen Kontoantrag ab und invalidiert seine Links",
)
@router.post(
    "/api/v1/account-requests/{request_id}/reject",
    tags=["Account Requests"],
    summary="Lehnt einen Kontoantrag ab und invalidiert seine Links",
)
def api_reject_account_request(
    request_id: int,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_USERS_MANAGE)),
) -> Dict[str, Any]:
    try:
        init_db()
        row = reject_account_request(request_id, _actor(session_payload))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "request": row}


@router.post(
    "/api/account-requests/{request_id}/notify",
    tags=["Account Requests"],
    summary="Erzeugt einen neuen Setup-Link und wiederholt den Telegram-Versand",
)
@router.post(
    "/api/v1/account-requests/{request_id}/notify",
    tags=["Account Requests"],
    summary="Erzeugt einen neuen Setup-Link und wiederholt den Telegram-Versand",
)
async def api_retry_account_notification(
    request: Request,
    request_id: int,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_USERS_MANAGE)),
) -> Dict[str, Any]:
    try:
        await asyncio.to_thread(init_db)
        issued = await asyncio.to_thread(issue_account_setup_token, request_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Setup-Link für Antrag %s konnte nicht erneuert werden: %s", request_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Der Versand ist vorübergehend nicht verfügbar.") from exc

    delivery = await _deliver_setup_notification(request, issued)
    return {
        "ok": True,
        "request": delivery["request"],
        "notification": {
            "sent": delivery["sent"],
            "status": delivery["status"],
            "error": delivery["error"],
        },
    }
