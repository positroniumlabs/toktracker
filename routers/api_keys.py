"""Verwaltung benannter und optional scoped API-Keys über /access."""

import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException

from shared.access_policy import CRITICAL_PERMISSIONS
from shared.api_deps import configured_api_key_entries, require_permission
from shared.api_keys import (
    ApiKeyEntry,
    normalize_api_key_scopes,
    parse_api_key_entries,
)
from shared.bus import get_bus
from shared.config import config
from shared.contracts import CHANNEL_SETTINGS_CHANGED
from shared.database import get_settings, init_db, remove_legacy_api_key
from shared.db.api_keys import (
    create_api_key as create_api_key_record,
)
from shared.db.api_keys import (
    delete_api_key as delete_api_key_record,
)
from shared.db.api_keys import (
    get_api_key as get_api_key_record,
)
from shared.db.api_keys import (
    list_api_keys as list_api_key_records,
)
from shared.db.api_keys import (
    rotate_api_key as rotate_api_key_record,
)
from shared.db.api_keys import (
    set_api_key_scopes as set_api_key_scopes_record,
)
from shared.db.errors import ApiKeyConflictError
from shared.permissions import (
    PERM_API_KEYS_MANAGE,
    ROLE_ADMIN,
    normalize_role,
    session_permissions,
)
from shared.schemas import ApiKeyCreateRequest, ApiKeyScopesUpdateRequest

router = APIRouter()

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _mask(secret: str) -> str:
    clean = str(secret or "")
    if len(clean) <= 8:
        return "*" * len(clean)
    return f"{clean[:4]}…{clean[-4:]}"


def _mask_stored(row: Dict[str, Any]) -> str:
    hint = str(row.get("secret_hint") or "")
    if "…" in hint:
        return hint
    suffix = hint[-4:] if hint else ""
    return f"****…{suffix}" if suffix else "****"


def _legacy_entries() -> List[ApiKeyEntry]:
    settings = get_settings()
    entries = parse_api_key_entries(
        str(settings.get("api_keys") or ""), default_name="key"
    )
    for entry in parse_api_key_entries(
        str(settings.get("api_key") or ""), default_name="configured"
    ):
        if all(entry.secret != existing.secret for existing in entries):
            entries.append(entry)
    return entries


def _publish_settings_changed() -> None:
    if config.has_redis:
        try:
            get_bus().publish_sync(CHANNEL_SETTINGS_CHANGED, {"action": "api_keys_changed"})
        except Exception:
            pass


class _KeyConflict(Exception):
    pass


class _KeyNotFound(Exception):
    pass


def _env_names() -> set:
    return {entry.name for entry in config.api_key_entries}


def _validate_name(name: str) -> str:
    clean = (name or "").strip()
    if not _NAME_RE.fullmatch(clean):
        raise HTTPException(
            status_code=400,
            detail="Name ungültig: 1–32 Zeichen, erlaubt sind A-Z, a-z, 0-9, _ und -.",
        )
    return clean


def _validated_scopes(scopes: Optional[List[str]]) -> Optional[Tuple[str, ...]]:
    try:
        return normalize_api_key_scopes(scopes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _row_scopes(row: Dict[str, Any]) -> Optional[List[str]]:
    raw = str(row.get("scopes") or "").strip()
    return [part.strip() for part in raw.split(",") if part.strip()] if raw else None


def _serialize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "masked": _mask_stored(row),
        "scopes": _row_scopes(row),
        "source": "managed",
        "enabled": bool(row.get("enabled", 1)),
    }


def _serialize_legacy_entry(entry: ApiKeyEntry) -> Dict[str, Any]:
    return {
        "name": entry.name,
        "masked": _mask(entry.secret),
        "scopes": None,
        "source": "legacy_settings",
        "enabled": True,
    }


def _hash_row(name: str) -> Optional[Dict[str, Any]]:
    return next(
        (row for row in list_api_key_records(include_disabled=True) if row.get("name") == name),
        None,
    )


def _legacy_entry(name: str) -> Optional[ApiKeyEntry]:
    matches = [entry for entry in _legacy_entries() if entry.name == name]
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="Doppelte Legacy-Namen in api_keys/api_key; bitte zuerst die Settings bereinigen.",
        )
    return matches[0] if matches else None


def _assert_create_name_available(name: str) -> None:
    if name in _env_names() or _hash_row(name) is not None or _legacy_entry(name) is not None:
        raise HTTPException(status_code=409, detail="Ein Key mit diesem Namen existiert bereits.")


def _assert_scope_change_allowed(
    session_payload: Dict[str, Any],
    scopes: Optional[Tuple[str, ...]],
) -> None:
    actor_role = normalize_role(session_payload.get("role"))
    actor_permissions = session_permissions(session_payload)
    scoped_actor = (
        session_payload.get("auth_type") == "api_key"
        and session_payload.get("permissions_override") is not None
    )
    requested = set(scopes or ())

    if (scopes is None or bool(requested & CRITICAL_PERMISSIONS)) and (
        actor_role != ROLE_ADMIN or scoped_actor
    ):
        raise HTTPException(
            status_code=403,
            detail="Vollzugriff und kritische Scopes sind Administratoren bzw. ungescopten Legacy-Keys vorbehalten.",
        )
    if actor_role != ROLE_ADMIN and not requested.issubset(actor_permissions):
        raise HTTPException(
            status_code=403,
            detail="Ein API-Key kann nur Rechte vergeben, die das handelnde Konto selbst besitzt.",
        )


def _remove_legacy_name(name: str) -> None:
    if not remove_legacy_api_key(name):
        raise _KeyNotFound()


def _migrate_legacy_to_hash(
    entry: ApiKeyEntry,
    scopes: Optional[Tuple[str, ...]],
    actor: Dict[str, Any],
    *,
    new_secret: Optional[str] = None,
) -> Dict[str, Any]:
    """Überführt einen Legacy-Key; bei Fehler wird der neue Hash-Eintrag zurückgerollt."""
    secret = new_secret or entry.secret
    row = create_api_key_record(
        entry.name,
        secret,
        scopes=scopes,
        created_by=str(actor.get("sub") or ""),
    )
    try:
        _remove_legacy_name(entry.name)
    except Exception:
        delete_api_key_record(int(row["id"]))
        raise
    return row


@router.get("/api/api-keys", tags=["API Keys"], summary="Listet Env-, Hash- und Legacy-Keys (maskiert)")
@router.get("/api/v1/api-keys", tags=["API Keys"], summary="Listet Env-, Hash- und Legacy-Keys (maskiert)")
def api_list_api_keys(
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_API_KEYS_MANAGE)),
) -> Dict[str, Any]:
    init_db()
    env_entries = config.api_key_entries
    managed = [_serialize_row(row) for row in list_api_key_records(include_disabled=True)]
    managed.extend(_serialize_legacy_entry(entry) for entry in _legacy_entries())
    legacy_db = str(get_settings().get("api_key") or "").strip()
    return {
        "env": [
            {"name": entry.name, "masked": _mask(entry.secret), "scopes": None, "source": "env"}
            for entry in env_entries
        ],
        "managed": managed,
        "legacy_db": ({"masked": _mask(legacy_db), "scopes": None} if legacy_db else None),
        "effective_count": len(configured_api_key_entries()),
    }


@router.post("/api/api-keys", tags=["API Keys"], summary="Erzeugt einen API-Key mit optionalen Scopes")
@router.post("/api/v1/api-keys", tags=["API Keys"], summary="Erzeugt einen API-Key mit optionalen Scopes")
def api_create_api_key(
    payload: ApiKeyCreateRequest,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_API_KEYS_MANAGE)),
) -> Dict[str, Any]:
    init_db()
    name = _validate_name(payload.name)
    scopes = _validated_scopes(payload.scopes)
    _assert_scope_change_allowed(session_payload, scopes)
    _assert_create_name_available(name)
    secret = secrets.token_urlsafe(32)
    try:
        row = create_api_key_record(
            name,
            secret,
            scopes=scopes,
            created_by=str(session_payload.get("sub") or ""),
        )
    except ApiKeyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _publish_settings_changed()
    return {
        "ok": True,
        "name": name,
        "secret": secret,
        "masked": _mask(secret),
        "scopes": list(scopes) if scopes is not None else None,
        "source": "managed",
        "id": int(row["id"]),
    }


@router.put("/api/api-keys/{name}/scopes", tags=["API Keys"], summary="Ersetzt die Scopes eines verwalteten Keys")
@router.put("/api/v1/api-keys/{name}/scopes", tags=["API Keys"], summary="Ersetzt die Scopes eines verwalteten Keys")
def api_update_api_key_scopes(
    name: str,
    payload: ApiKeyScopesUpdateRequest,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_API_KEYS_MANAGE)),
) -> Dict[str, Any]:
    init_db()
    clean_name = _validate_name(name)
    if clean_name in _env_names():
        raise HTTPException(status_code=400, detail="Env-Keys können nicht über die UI verändert werden.")
    scopes = _validated_scopes(payload.scopes)
    _assert_scope_change_allowed(session_payload, scopes)
    row = _hash_row(clean_name)
    legacy = _legacy_entry(clean_name)
    if row is not None and legacy is not None:
        raise HTTPException(status_code=409, detail="Doppelte Key-Herkunft; bitte zunächst einen Eintrag löschen.")
    try:
        if row is not None:
            set_api_key_scopes_record(int(row["id"]), scopes)
            updated = get_api_key_record(int(row["id"]))
        elif legacy is not None:
            updated = _migrate_legacy_to_hash(legacy, scopes, session_payload)
        else:
            raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
    except ApiKeyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except _KeyNotFound:
        raise HTTPException(status_code=404, detail="API-Key nicht gefunden.") from None
    _publish_settings_changed()
    return {
        "ok": True,
        "name": clean_name,
        "scopes": list(scopes) if scopes is not None else None,
        "source": "managed",
        "key": _serialize_row(updated) if updated else None,
    }


@router.put("/api/api-keys/{name}", tags=["API Keys"], summary="Rotiert einen verwalteten Key und erhält seine Scopes")
@router.put("/api/v1/api-keys/{name}", tags=["API Keys"], summary="Rotiert einen verwalteten Key und erhält seine Scopes")
def api_rotate_api_key(
    name: str,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_API_KEYS_MANAGE)),
) -> Dict[str, Any]:
    init_db()
    clean_name = _validate_name(name)
    if clean_name in _env_names():
        raise HTTPException(status_code=400, detail="Env-Keys können nicht über die UI rotiert werden.")
    row = _hash_row(clean_name)
    legacy = _legacy_entry(clean_name)
    if row is not None and legacy is not None:
        raise HTTPException(status_code=409, detail="Doppelte Key-Herkunft; bitte zunächst einen Eintrag löschen.")
    if row is None and legacy is None:
        raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
    target_scopes = _row_scopes(row) if row is not None else None
    _assert_scope_change_allowed(
        session_payload,
        tuple(target_scopes) if target_scopes is not None else None,
    )

    new_secret = secrets.token_urlsafe(32)
    try:
        if row is not None:
            updated = rotate_api_key_record(int(row["id"]), new_secret)
            scopes = _row_scopes(row)
        else:
            assert legacy is not None
            updated = _migrate_legacy_to_hash(
                legacy,
                None,
                session_payload,
                new_secret=new_secret,
            )
            scopes = None
    except ApiKeyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except _KeyNotFound:
        raise HTTPException(status_code=404, detail="API-Key nicht gefunden.") from None
    if not updated:
        raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
    _publish_settings_changed()
    return {
        "ok": True,
        "name": clean_name,
        "secret": new_secret,
        "masked": _mask(new_secret),
        "scopes": scopes,
        "source": "managed",
    }


@router.delete("/api/api-keys/{name}", tags=["API Keys"], summary="Löscht einen verwalteten API-Key")
@router.delete("/api/v1/api-keys/{name}", tags=["API Keys"], summary="Löscht einen verwalteten API-Key")
def api_delete_api_key(
    name: str,
    session_payload: Dict[str, Any] = Depends(require_permission(PERM_API_KEYS_MANAGE)),
) -> Dict[str, Any]:
    init_db()
    clean_name = _validate_name(name)
    if clean_name in _env_names():
        raise HTTPException(status_code=400, detail="Env-Keys können nicht über die UI gelöscht werden.")
    row = _hash_row(clean_name)
    legacy = _legacy_entry(clean_name)
    if row is None and legacy is None:
        raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
    target_scopes = _row_scopes(row) if row is not None else None
    _assert_scope_change_allowed(
        session_payload,
        tuple(target_scopes) if target_scopes is not None else None,
    )
    if row is not None:
        delete_api_key_record(int(row["id"]))
    if legacy is not None:
        try:
            _remove_legacy_name(clean_name)
        except _KeyNotFound:
            raise HTTPException(status_code=404, detail="API-Key nicht gefunden.") from None
    _publish_settings_changed()
    return {"ok": True, "name": clean_name}
