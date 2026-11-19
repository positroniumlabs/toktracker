"""
Verwaltung benannter API-Keys über die Weboberfläche (/access).

Env-Keys (``TIKTOK_API_KEYS``/``TIKTOK_API_KEY``) sind schreibgeschützt.
Verwaltete Keys liegen als ``name:key``-Liste in ``settings.api_keys`` und
werden für die Authentifizierung mit den Env-Keys kombiniert.
"""

import re
import secrets
import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException

from shared.api_deps import configured_api_key_entries, require_permission
from shared.api_keys import ApiKeyEntry, parse_api_key_entries
from shared.bus import get_bus
from shared.config import config
from shared.contracts import CHANNEL_SETTINGS_CHANGED
from shared.database import get_settings, init_db, update_settings
from shared.permissions import PERM_SETTINGS_MANAGE
from shared.schemas import ApiKeyCreateRequest

router = APIRouter()

_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_WRITE_LOCK = threading.Lock()


def _mask(secret: str) -> str:
    clean = str(secret or "")
    if len(clean) <= 8:
        return "*" * len(clean)
    return f"{clean[:4]}…{clean[-4:]}"


def _managed_entries() -> List[ApiKeyEntry]:
    raw = str(get_settings().get("api_keys") or "")
    return parse_api_key_entries(raw, default_name="key")


def _serialize_entries(entries: List[ApiKeyEntry]) -> str:
    return ",".join(f"{entry.name}:{entry.secret}" for entry in entries)


def _save_entries(entries: List[ApiKeyEntry]) -> None:
    update_settings({"api_keys": _serialize_entries(entries)})
    if config.has_redis:
        try:
            get_bus().publish_sync(CHANNEL_SETTINGS_CHANGED, {"action": "settings_changed"})
        except Exception:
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


@router.get(
    "/api/api-keys",
    tags=["API Keys"],
    summary="Listet Env- und verwaltete API-Keys (maskiert)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
@router.get(
    "/api/v1/api-keys",
    tags=["API Keys"],
    summary="Listet Env- und verwaltete API-Keys (maskiert)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
def api_list_api_keys() -> Dict[str, Any]:
    init_db()
    env_entries = config.api_key_entries
    managed_entries = _managed_entries()
    legacy_db = str(get_settings().get("api_key") or "").strip()

    return {
        "env": [
            {"name": entry.name, "masked": _mask(entry.secret)}
            for entry in env_entries
        ],
        "managed": [
            {"name": entry.name, "masked": _mask(entry.secret)}
            for entry in managed_entries
        ],
        "legacy_db": (
            {"masked": _mask(legacy_db)} if legacy_db else None
        ),
        "effective_count": len(configured_api_key_entries()),
    }


@router.post(
    "/api/api-keys",
    tags=["API Keys"],
    summary="Erzeugt einen neuen verwalteten API-Key (Secret wird einmal zurückgegeben)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
@router.post(
    "/api/v1/api-keys",
    tags=["API Keys"],
    summary="Erzeugt einen neuen verwalteten API-Key (Secret wird einmal zurückgegeben)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
def api_create_api_key(payload: ApiKeyCreateRequest) -> Dict[str, Any]:
    init_db()
    name = _validate_name(payload.name)

    with _WRITE_LOCK:
        if name in _env_names():
            raise HTTPException(
                status_code=409,
                detail="Dieser Name gehört zu einem Env-Key und kann hier nicht verwendet werden.",
            )
        entries = _managed_entries()
        if any(entry.name == name for entry in entries):
            raise HTTPException(status_code=409, detail="Ein Key mit diesem Namen existiert bereits.")

        secret = secrets.token_urlsafe(32)
        entries.append(ApiKeyEntry(name, secret))
        _save_entries(entries)

    return {"ok": True, "name": name, "secret": secret, "masked": _mask(secret)}


@router.put(
    "/api/api-keys/{name}",
    tags=["API Keys"],
    summary="Rotiert einen verwalteten API-Key (Secret wird einmal zurückgegeben)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
@router.put(
    "/api/v1/api-keys/{name}",
    tags=["API Keys"],
    summary="Rotiert einen verwalteten API-Key (Secret wird einmal zurückgegeben)",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
def api_rotate_api_key(name: str) -> Dict[str, Any]:
    init_db()
    clean_name = _validate_name(name)

    with _WRITE_LOCK:
        if clean_name in _env_names():
            raise HTTPException(
                status_code=400,
                detail="Env-Keys können nicht über die UI rotiert werden.",
            )
        entries = _managed_entries()
        updated: List[ApiKeyEntry] = []
        new_secret: Optional[str] = None
        for entry in entries:
            if entry.name == clean_name:
                new_secret = secrets.token_urlsafe(32)
                updated.append(ApiKeyEntry(clean_name, new_secret))
            else:
                updated.append(entry)

        if new_secret is None:
            raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
        _save_entries(updated)

    return {
        "ok": True,
        "name": clean_name,
        "secret": new_secret,
        "masked": _mask(new_secret),
    }


@router.delete(
    "/api/api-keys/{name}",
    tags=["API Keys"],
    summary="Löscht einen verwalteten API-Key",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
@router.delete(
    "/api/v1/api-keys/{name}",
    tags=["API Keys"],
    summary="Löscht einen verwalteten API-Key",
    dependencies=[Depends(require_permission(PERM_SETTINGS_MANAGE))],
)
def api_delete_api_key(name: str) -> Dict[str, Any]:
    init_db()
    clean_name = _validate_name(name)

    with _WRITE_LOCK:
        if clean_name in _env_names():
            raise HTTPException(
                status_code=400,
                detail="Env-Keys können nicht über die UI gelöscht werden.",
            )
        entries = _managed_entries()
        kept = [entry for entry in entries if entry.name != clean_name]
        if len(kept) == len(entries):
            raise HTTPException(status_code=404, detail="API-Key nicht gefunden.")
        _save_entries(kept)

    return {"ok": True, "name": clean_name}
