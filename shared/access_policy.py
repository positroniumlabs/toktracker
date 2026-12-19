"""
TokTracker - frameworkunabhaengige Access-Policy fuer die Konto-Verwaltung.

Zentrale Guards fuer Web (``routers/access.py``) und Telegram-Bot
(``telegram_service.py``): Selbständerungen, Rollenhierarchie und kritische
Rechte werden genau einmal definiert und von beiden Oberflächen
durchgesetzt (Audit F-01: delegierte ``bot.users.manage``-Rechte dürfen
keine Selbst-Eskalation zum Admin ermoeglichen).

Die Datei ist frei von FastAPI-, Telegram- und Datenbankabhaengigkeiten.
Verstösse werden als :class:`AccessPolicyError` gemeldet; die Aufrufer
mappen den Fehler auf ihr Framework (HTTP 403 bzw. Bot-Ablehnungsnachricht).
"""

from __future__ import annotations

from typing import Any, FrozenSet, Iterable, Mapping, Optional

from shared.permissions import (
    PERM_API_KEYS_MANAGE,
    PERM_BOT_SETTINGS_MANAGE,
    PERM_BOT_USERS_MANAGE,
    PERM_SETTINGS_MANAGE,
    PERM_SYSTEM_MANAGE,
    PERM_USERS_MANAGE,
    ROLE_ADMIN,
    normalize_role,
    role_priority,
)

# Kritische Rechte duerfen nur von Administratoren vergeben oder entzogen
# werden. Neben den Web-Rechten gelten die sicherheitskritischen Bot-Rechte
# als kritisch: Wer ``bot.users.manage`` oder ``bot.settings.manage``
# delegiert bekommt, darf damit keine Admin-Rechte erlangen.
CRITICAL_PERMISSIONS: FrozenSet[str] = frozenset({
    PERM_USERS_MANAGE,
    PERM_SETTINGS_MANAGE,
    PERM_SYSTEM_MANAGE,
    PERM_API_KEYS_MANAGE,
    PERM_BOT_USERS_MANAGE,
    PERM_BOT_SETTINGS_MANAGE,
})


class AccessPolicyError(ValueError):
    """Policy-Verstoss bei der Konto-Verwaltung (Web: 403, Bot: Ablehnung)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _as_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_same_account(
    actor_record_id: Any,
    actor_telegram_id: Any,
    target_record_id: Any,
    target_telegram_id: Any,
) -> bool:
    """True, wenn Aktor und Ziel dasselbe Konto bezeichnen.

    Verglichen werden die DB-Record-ID und/oder die immutable Telegram-ID.
    ``None``-Werte werden nie als Treffer gewertet.
    """
    actor_record = _as_int(actor_record_id)
    target_record = _as_int(target_record_id)
    if actor_record is not None and actor_record == target_record:
        return True
    actor_telegram = _as_int(actor_telegram_id)
    target_telegram = _as_int(target_telegram_id)
    return bool(actor_telegram is not None and actor_telegram == target_telegram)


def assert_not_self(
    actor_record_id: Any,
    actor_telegram_id: Any,
    target_record_id: Any,
    target_telegram_id: Any,
    message: str,
) -> None:
    """Verbietet jede Verwaltung des eigenen Kontos."""
    if is_same_account(actor_record_id, actor_telegram_id, target_record_id, target_telegram_id):
        raise AccessPolicyError("self_change", message)


def assert_no_self_role_or_status_change(
    actor_record_id: Any,
    actor_telegram_id: Any,
    target_row: Optional[Mapping[str, Any]],
    requested_role: Any,
    requested_is_allowed: Any,
    message: str,
) -> None:
    """Verbietet Selbst-Rollen-/Statuswechsel am eigenen Bestandskonto.

    Ein Aufruf ohne echte Änderung (gleiche Rolle, gleicher Status) bleibt
    erlaubt; sobald Rolle oder ``is_allowed`` abweichen, wird abgelehnt.
    """
    if not target_row:
        return
    if not is_same_account(
        actor_record_id,
        actor_telegram_id,
        target_row.get("id"),
        target_row.get("telegram_id"),
    ):
        return
    requested_status = _as_int(requested_is_allowed)
    current_status = _as_int(target_row.get("is_allowed") or 0)
    role_changed = normalize_role(requested_role) != normalize_role(target_row.get("role"))
    status_changed = requested_status is not None and requested_status != current_status
    if role_changed or status_changed:
        raise AccessPolicyError("self_role_status_change", message)


def assert_can_manage_target(actor_role: Any, target_role: Any) -> None:
    """Admin-Ziele nur durch Admins; keine Verwaltung höherprivilegierter Ziele."""
    actor = normalize_role(actor_role)
    target = normalize_role(target_role)
    if target == ROLE_ADMIN and actor != ROLE_ADMIN:
        raise AccessPolicyError(
            "admin_target_requires_admin",
            "Administratoren dürfen nur Administratoren verwalten.",
        )
    if role_priority(target) > role_priority(actor):
        raise AccessPolicyError(
            "higher_role_target",
            "Konten mit einer höheren Rolle können nicht verwaltet werden.",
        )


def assert_can_grant_role(actor_role: Any, requested_role: Any) -> None:
    """Rollenhierarchie beim Vergeben: admin nur durch admin, nie über eigener Rolle."""
    actor = normalize_role(actor_role)
    requested = normalize_role(requested_role)
    if requested == ROLE_ADMIN and actor != ROLE_ADMIN:
        raise AccessPolicyError(
            "admin_role_requires_admin",
            "Die Administrator-Rolle darf nur von Administratoren vergeben werden.",
        )
    if role_priority(requested) > role_priority(actor):
        raise AccessPolicyError(
            "higher_role_grant",
            "Es kann keine Rolle vergeben werden, die höher ist als die eigene.",
        )


def assert_can_delegate_permissions(
    actor_role: Any,
    actor_permissions: Iterable[str],
    requested_permissions: Iterable[str],
) -> None:
    """Delegation persönlicher Rechte: nur eigene Rechte, kritische nur durch Admins."""
    requested = {
        str(permission).strip()
        for permission in requested_permissions or ()
        if str(permission or "").strip()
    }
    if not requested:
        return
    owned = set(actor_permissions or ())
    if not requested.issubset(owned):
        raise AccessPolicyError(
            "permission_not_owned",
            "Es können nur Rechte vergeben oder entzogen werden, die das eigene Konto besitzt.",
        )
    if requested & CRITICAL_PERMISSIONS and normalize_role(actor_role) != ROLE_ADMIN:
        raise AccessPolicyError(
            "critical_permission_requires_admin",
            "Kritische Rechte dürfen nur Administratoren vergeben oder entziehen.",
        )


def assert_can_change_account(
    actor_role: Any,
    actor_record_id: Any,
    actor_telegram_id: Any,
    target_row: Optional[Mapping[str, Any]],
    target_telegram_id: Any,
    requested_role: Any,
    requested_is_allowed: Any,
) -> None:
    """Kombinierter Guard fuer Rollen-/Statusänderungen an einem Konto.

    Deckt Web-``POST /api/telegram/users`` sowie Bot-``/allow`` und
    ``/revoke`` ab: kein Selbst-Rollen-/Statuswechsel, keine Verwaltung
    höherprivilegierter Ziele, admin nur durch admin, keine Rolle über der
    eigenen. Bei noch nicht existierenden Zielen greift der Selbstschutz
    über die Telegram-ID.
    """
    if target_row:
        assert_no_self_role_or_status_change(
            actor_record_id,
            actor_telegram_id,
            target_row,
            requested_role,
            requested_is_allowed,
            "Eigene Rolle oder Status können nicht geändert werden. "
            "Bitte einen anderen Admin verwenden.",
        )
        assert_can_manage_target(actor_role, target_row.get("role"))
    else:
        assert_not_self(
            actor_record_id,
            actor_telegram_id,
            None,
            target_telegram_id,
            "Eigene Rolle oder Status können nicht geändert werden. "
            "Bitte einen anderen Admin verwenden.",
        )
    assert_can_grant_role(actor_role, requested_role)
