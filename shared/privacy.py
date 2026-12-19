"""Datenschutz-Helfer für öffentliche API-Antworten.

Spender-Identitäten werden bei ``public_show_donors=0`` rekursiv maskiert.
Das umfasst Gift-Listen ebenso wie verschachtelte Battle-, Partner- und
MVP-Strukturen. Streamer-Namen werden nicht pauschal als Spender behandelt.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

DONOR_NAME_FIELDS = (
    "sender_username",
    "sender_nickname",
    "username",
    "nickname",
)

_DONOR_COLLECTION_KEYS = frozenset({
    "recent_gifts",
    "top_gifters",
    "gifts",
    "donors",
    "gifters",
    "top_donors",
})
_GENERIC_DONOR_NAME_FIELDS = frozenset({"username", "nickname", "display_name"})
_GENERIC_DONOR_ID_FIELDS = frozenset({"user_id", "sender_id", "telegram_id"})
_GENERIC_DONOR_AVATAR_FIELDS = frozenset({"avatar", "avatar_url", "profile_photo", "photo_url"})


def mask_name(value: Optional[str]) -> str:
    """Maskiert einen Namen deterministisch: 'maxmuster' -> 'm********r'."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) == 1:
        return "*"
    if len(raw) == 2:
        return f"{raw[0]}*"
    if len(raw) <= 4:
        return f"{raw[0]}{'*' * (len(raw) - 1)}"
    return f"{raw[0]}{'*' * (len(raw) - 2)}{raw[-1]}"


def mask_donor_rows(
    rows: Optional[Iterable[Any]],
    fields: Iterable[str] = DONOR_NAME_FIELDS,
) -> List[Dict[str, Any]]:
    """Gibt Kopien flacher Spenderzeilen mit maskierten Namen zurück."""
    masked: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            masked.append(row)
            continue
        copy = dict(row)
        for field in fields:
            if field in copy and copy[field]:
                copy[field] = mask_name(copy[field])
        masked.append(copy)
    return masked


def _is_donor_context(parent_key: str) -> bool:
    parent = parent_key.lower()
    # Felder wie streamer_mvp_name machen nicht die gesamte Battle-Zeile zu
    # einer Spenderzeile; sonst würde auch der Streamer-Username maskiert.
    return parent in _DONOR_COLLECTION_KEYS or any(
        marker in parent for marker in ("donor", "gifter", "mvp")
    )


def _identity_kind(key: str, parent_key: str) -> Optional[str]:
    """Klassifiziert ein Feld als Spendername, ID oder Avatar."""
    clean = key.lower()
    donor_context = _is_donor_context(parent_key)

    if clean.startswith("sender_") or "mvp" in clean:
        if clean.endswith(("_name", "_username", "_nickname")) or clean in {
            "sender_username",
            "sender_nickname",
            "mvp_name",
        }:
            return "name"
        if clean.endswith(("_user_id", "_id")):
            return "id"
        if "avatar" in clean or clean.endswith(("_photo", "_photo_url")):
            return "avatar"

    if donor_context:
        if clean in _GENERIC_DONOR_NAME_FIELDS or clean in {
            "sender_username",
            "sender_nickname",
        }:
            return "name"
        if clean in _GENERIC_DONOR_ID_FIELDS:
            return "id"
        if clean in _GENERIC_DONOR_AVATAR_FIELDS:
            return "avatar"
    return None


def _mask_recursive(value: Any, parent_key: str = "") -> Any:
    if isinstance(value, list):
        return [_mask_recursive(item, parent_key) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_recursive(item, parent_key) for item in value)
    if not isinstance(value, dict):
        return value

    result: Dict[str, Any] = {}
    for key, item in value.items():
        clean_key = str(key)
        kind = _identity_kind(clean_key, parent_key)
        if kind == "name" and item:
            result[key] = mask_name(str(item))
        elif kind in ("id", "avatar") and item:
            # IDs und Avatare werden entfernt statt nur optisch verändert.
            result[key] = ""
        else:
            result[key] = _mask_recursive(item, clean_key)
    return result


def apply_public_privacy(payload: Any, show_donors: bool) -> Any:
    """Maskiert Spenderdaten rekursiv, wenn ``show_donors`` deaktiviert ist."""
    if show_donors:
        return payload
    return _mask_recursive(payload)
