"""Lokale Web-Konten mit Argon2id-Passwort-Hashes.

Diese Konten sind bewusst von ``telegram_users`` getrennt. Telegram-IDs,
Bot-Whitelist und deren Rechte bleiben dadurch unverändert. Sicherheitsrelevante
Änderungen an einem lokalen Konto invalidieren nur dessen eigene Sessions.
"""

from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache
from typing import Any, Dict, Optional

from argon2 import PasswordHasher, Type
from argon2.exceptions import Argon2Error

from shared.db._base import get_db
from shared.permissions import (
    ROLE_USER,
    is_valid_role,
    normalize_role,
)
from shared.session_revocation import WEB_USER_SESSION_EPOCH_PREFIX

_WEB_USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
_PASSWORD_MIN_LENGTH = 12
_PASSWORD_MAX_LENGTH = 256

# Die Parameter sind bewusst zentral, damit Hashes bei einer späteren
# Parametererhöhung über check_needs_rehash transparent migriert werden können.
PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=64 * 1024,
    parallelism=2,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _bump_web_user_epoch_in_transaction(conn: Any, web_user_id: int) -> None:
    """Erhöht die Web-Epoche im selben Commit wie die Kontenänderung."""
    key = f"{WEB_USER_SESSION_EPOCH_PREFIX}{int(web_user_id)}"
    conn.execute(
        """
        INSERT INTO settings (`key`, `value`) VALUES (?, '1')
        ON DUPLICATE KEY UPDATE `value` = CAST(COALESCE(`value`, '0') AS UNSIGNED) + 1
        """,
        (key,),
    )


def normalize_web_username(value: str) -> str:
    """Normalisiert einen lokalen Benutzernamen für eindeutige Lookups."""
    normalized = str(value or "").strip().casefold()
    if not _WEB_USERNAME_PATTERN.fullmatch(normalized):
        raise ValueError(
            "Benutzername muss 3-64 Zeichen lang sein und darf nur "
            "Buchstaben, Ziffern, '.', '_' und '-' enthalten."
        )
    return normalized


def validate_web_password(password: str) -> None:
    if not isinstance(password, str) or not (_PASSWORD_MIN_LENGTH <= len(password) <= _PASSWORD_MAX_LENGTH):
        raise ValueError(
            f"Passwort muss zwischen {_PASSWORD_MIN_LENGTH} und {_PASSWORD_MAX_LENGTH} Zeichen lang sein."
        )


def hash_web_password(password: str) -> str:
    validate_web_password(password)
    return PASSWORD_HASHER.hash(password)


def verify_web_password(password: str, encoded_hash: str) -> bool:
    """Prüft einen Argon2-Hash und behandelt fehlerhafte Hashes fail-closed."""
    if not isinstance(password, str) or not encoded_hash:
        return False
    try:
        return bool(PASSWORD_HASHER.verify(encoded_hash, password))
    except (Argon2Error, TypeError, ValueError):
        return False


def web_password_needs_rehash(encoded_hash: str) -> bool:
    try:
        return bool(PASSWORD_HASHER.check_needs_rehash(encoded_hash))
    except (Argon2Error, TypeError, ValueError):
        return False


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    # Unknown-user Logins sollen nicht allein anhand der fehlenden DB-Zeile
    # zeitlich von einem falschen Passwort unterscheidbar sein.
    return PASSWORD_HASHER.hash("dummy-user-password")


def _verify_dummy_password(password: str) -> None:
    verify_web_password(password, _dummy_password_hash())


def _public_user(row: Any) -> Dict[str, Any]:
    user = dict(row)
    user.pop("password_hash", None)
    return user


def _find_by_username(conn: Any, normalized_username: str) -> Any:
    return conn.execute(
        "SELECT * FROM web_users WHERE username_normalized = ?",
        (normalized_username,),
    ).fetchone()


def _find_by_id(conn: Any, web_user_id: int) -> Any:
    return conn.execute(
        "SELECT * FROM web_users WHERE id = ?",
        (int(web_user_id),),
    ).fetchone()


def get_web_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    try:
        normalized = normalize_web_username(username)
    except ValueError:
        return None
    with get_db() as conn:
        row = _find_by_username(conn, normalized)
        return _public_user(row) if row else None


def get_web_user_by_id(web_user_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = _find_by_id(conn, web_user_id)
        return _public_user(row) if row else None


def list_web_users() -> list[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM web_users
            ORDER BY is_allowed DESC, id ASC
            """
        ).fetchall()
        return [_public_user(row) for row in rows]


def _clean_role(role: str) -> str:
    clean_role = str(role or "").strip().lower()
    if not is_valid_role(clean_role):
        raise ValueError("Ungültige Rolle für lokales Web-Konto.")
    return normalize_role(clean_role)


def _clean_allowed(is_allowed: int | bool) -> int:
    value = int(is_allowed)
    if value not in (-1, 0, 1):
        raise ValueError("is_allowed muss -1, 0 oder 1 sein.")
    return value


def _clean_display_name(display_name: Optional[str]) -> str:
    clean = str(display_name or "").strip()
    if len(clean) > 255:
        raise ValueError("Anzeigename darf höchstens 255 Zeichen lang sein.")
    return clean


def create_web_user(
    username: str,
    password: str,
    role: str = ROLE_USER,
    is_allowed: int | bool = 0,
    display_name: Optional[str] = None,
) -> Dict[str, Any]:
    normalized = normalize_web_username(username)
    clean_username = str(username).strip()
    clean_role = _clean_role(role)
    allowed = _clean_allowed(is_allowed)
    clean_display_name = _clean_display_name(display_name)
    password_hash = hash_web_password(password)
    now = _now()

    try:
        with get_db() as conn:
            if _find_by_username(conn, normalized):
                raise ValueError("Dieser Benutzername ist bereits vergeben.")
            cur = conn.execute(
                """
                INSERT INTO web_users (
                    username, username_normalized, display_name, password_hash,
                    role, is_allowed, created_at, updated_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    clean_username,
                    normalized,
                    clean_display_name,
                    password_hash,
                    clean_role,
                    allowed,
                    now,
                    now,
                ),
            )
            row = _find_by_id(conn, int(cur.lastrowid))
    except Exception as exc:
        if getattr(exc, "args", (None,))[0] == 1062:
            raise ValueError("Dieser Benutzername ist bereits vergeben.") from exc
        raise

    if row is None:  # pragma: no cover - INSERT ohne Zeile wäre ein DB-Fehler
        raise RuntimeError("Lokales Web-Konto wurde nicht angelegt.")
    return _public_user(row)


def insert_web_user_with_hash(
    conn: Any,
    *,
    username: str,
    password_hash: str,
    role: str = ROLE_USER,
    is_allowed: int | bool = 1,
    display_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Fügt ein Konto mit vorhandenem Argon2id-Hash in einer fremden Transaktion ein."""
    normalized = normalize_web_username(username)
    clean_username = str(username or "").strip()
    clean_role = _clean_role(role)
    allowed = _clean_allowed(is_allowed)
    clean_display_name = _clean_display_name(display_name)
    if (
        not isinstance(password_hash, str)
        or not password_hash.startswith("$argon2id$")
        or len(password_hash) > 255
    ):
        raise ValueError("Ungültiger Passwort-Hash für das Web-Konto.")
    if _find_by_username(conn, normalized):
        raise ValueError("Dieser Benutzername ist bereits vergeben.")

    now = _now()
    try:
        cur = conn.execute(
            """
            INSERT INTO web_users (
                username, username_normalized, display_name, password_hash,
                role, is_allowed, created_at, updated_at, last_login_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                clean_username,
                normalized,
                clean_display_name,
                password_hash,
                clean_role,
                allowed,
                now,
                now,
            ),
        )
    except Exception as exc:
        if getattr(exc, "args", (None,))[0] == 1062:
            raise ValueError("Dieser Benutzername ist bereits vergeben.") from exc
        raise
    row = _find_by_id(conn, int(cur.lastrowid))
    if row is None:  # pragma: no cover - INSERT ohne Zeile wäre ein DB-Fehler
        raise RuntimeError("Lokales Web-Konto wurde nicht angelegt.")
    return _public_user(row)


def update_web_user(
    web_user_id: int,
    *,
    username: Optional[str] = None,
    display_name: Optional[str] = None,
    password: Optional[str] = None,
    role: Optional[str] = None,
    is_allowed: Optional[int | bool] = None,
) -> Dict[str, Any]:
    """Aktualisiert ein Konto und revokt bei Bedarf nur seine eigenen Sessions."""
    user_id = int(web_user_id)
    with get_db() as conn:
        existing = _find_by_id(conn, user_id)
        if existing is None:
            raise ValueError("Lokales Web-Konto nicht gefunden.")

        updates: Dict[str, Any] = {}
        revoke_sessions = False

        if username is not None:
            normalized = normalize_web_username(username)
            clean_username = str(username).strip()
            if normalized != str(existing.get("username_normalized") or ""):
                revoke_sessions = True
            updates["username"] = clean_username
            updates["username_normalized"] = normalized

        if display_name is not None:
            updates["display_name"] = _clean_display_name(display_name)

        if password is not None:
            updates["password_hash"] = hash_web_password(password)
            revoke_sessions = True

        if role is not None:
            clean_role = _clean_role(role)
            if clean_role != normalize_role(existing.get("role")):
                revoke_sessions = True
            updates["role"] = clean_role

        if is_allowed is not None:
            allowed = _clean_allowed(is_allowed)
            if allowed != int(existing.get("is_allowed") or 0):
                revoke_sessions = True
            updates["is_allowed"] = allowed

        if updates:
            updates["updated_at"] = _now()
            assignments = ", ".join(f"`{column}` = ?" for column in updates)
            values = list(updates.values()) + [user_id]
            try:
                conn.execute(f"UPDATE web_users SET {assignments} WHERE id = ?", values)
            except Exception as exc:
                if getattr(exc, "args", (None,))[0] == 1062:
                    raise ValueError("Dieser Benutzername ist bereits vergeben.") from exc
                raise

        if revoke_sessions:
            _bump_web_user_epoch_in_transaction(conn, user_id)
        row = _find_by_id(conn, user_id)

    if row is None:  # pragma: no cover - Schutz vor unerwartetem DB-Verhalten
        raise RuntimeError("Lokales Web-Konto wurde nicht gelesen.")
    return _public_user(row)


def delete_web_user(web_user_id: int) -> bool:
    user_id = int(web_user_id)
    with get_db() as conn:
        existing = _find_by_id(conn, user_id)
        if existing is None:
            return False
        conn.execute("DELETE FROM web_users WHERE id = ?", (user_id,))
        _bump_web_user_epoch_in_transaction(conn, user_id)

    return True


def authenticate_web_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Liefert bei korrektem Passwort das Konto, auch wenn es gesperrt ist.

    Die Sperrung wird bewusst erst vom Endpoint nach der Passwortprüfung
    ausgewertet. Unbekannte und ungültige Benutzernamen durchlaufen eine
    Dummy-Hash-Prüfung und liefern dasselbe ``None`` wie ein falsches Passwort.
    """
    try:
        normalized = normalize_web_username(username)
    except ValueError:
        _verify_dummy_password(password)
        return None

    with get_db() as conn:
        row = _find_by_username(conn, normalized)

    if row is None:
        _verify_dummy_password(password)
        return None

    encoded_hash = str(row.get("password_hash") or "")
    if not verify_web_password(password, encoded_hash):
        return None

    now = _now()
    with get_db() as conn:
        if web_password_needs_rehash(encoded_hash):
            conn.execute(
                "UPDATE web_users SET password_hash = ? WHERE id = ?",
                (hash_web_password(password), int(row["id"])),
            )
        conn.execute(
            "UPDATE web_users SET last_login_at = ? WHERE id = ?",
            (now, int(row["id"])),
        )
        fresh_row = _find_by_id(conn, int(row["id"]))

    return _public_user(fresh_row or row)
