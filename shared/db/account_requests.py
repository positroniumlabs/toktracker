"""Lokale Web-Kontoanträge mit verifizierter Telegram-Identität.

Die Tabelle ist bewusst von ``telegram_users`` getrennt. Ein Antrag erzeugt
weder eine Session noch Bot-Rechte. Erst ``activate_account_setup`` legt nach
erfolgreicher Passwort-Eingabe ein aktives ``web_users``-Konto an.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from shared.db._base import get_db
from shared.db.web_users import (
    hash_web_password,
    insert_web_user_with_hash,
    normalize_web_username,
)
from shared.permissions import is_valid_role, normalize_role

STATUS_AWAITING_TELEGRAM = "awaiting_telegram"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_COMPLETED = "completed"
STATUS_REJECTED = "rejected"

TELEGRAM_TOKEN_TTL = timedelta(hours=24)
SETUP_TOKEN_TTL = timedelta(hours=48)
_TELEGRAM_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_SECRET_COLUMNS = (
    "telegram_token_hash",
    "setup_token_hash",
    "active_username_normalized",
    "active_telegram_id",
)


def _now() -> datetime:
    return datetime.now()


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _clean_token(token: str) -> str:
    clean = str(token or "").strip()
    if not 16 <= len(clean) <= 128:
        raise ValueError("Der Einmal-Link ist ungültig oder abgelaufen.")
    return clean


def _clean_telegram_username(value: str) -> str:
    clean = str(value or "").strip().lstrip("@")
    if not _TELEGRAM_USERNAME_RE.fullmatch(clean):
        raise ValueError(
            "Bitte einen gültigen Telegram-Benutzernamen angeben (5-32 Zeichen, "
            "Buchstaben, Ziffern und '_')."
        )
    return clean


def _clean_verified_username(value: Optional[str]) -> str:
    clean = str(value or "").strip().lstrip("@")
    if len(clean) > 191:
        raise ValueError("Telegram-Benutzername ist zu lang.")
    return clean


def _clean_message(value: Optional[str]) -> str:
    clean = str(value or "").strip()
    if len(clean) > 2000:
        raise ValueError("Die Nachricht darf höchstens 2000 Zeichen lang sein.")
    return clean


def _clean_actor(value: Optional[str]) -> str:
    clean = str(value or "").strip()
    if len(clean) > 191:
        raise ValueError("Admin-Kennung ist zu lang.")
    return clean


def _clean_role(value: str) -> str:
    clean = str(value or "").strip().lower()
    if not is_valid_role(clean):
        raise ValueError("Ungültige Rolle für das Web-Konto.")
    return normalize_role(clean)


def _is_duplicate(exc: Exception) -> bool:
    return getattr(exc, "args", (None,))[0] == 1062


def _serialize(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    data = dict(row)
    for column in _SECRET_COLUMNS:
        data.pop(column, None)
    return data


def _find_by_id(conn: Any, request_id: int, for_update: bool = False) -> Any:
    suffix = " FOR UPDATE" if for_update else ""
    return conn.execute(
        f"SELECT * FROM account_requests WHERE id = ?{suffix}",
        (int(request_id),),
    ).fetchone()


def _find_by_telegram_token(conn: Any, token_hash: str, for_update: bool = False) -> Any:
    suffix = " FOR UPDATE" if for_update else ""
    return conn.execute(
        f"SELECT * FROM account_requests WHERE telegram_token_hash = ?{suffix}",
        (token_hash,),
    ).fetchone()


def _find_by_setup_token(conn: Any, token_hash: str, for_update: bool = False) -> Any:
    suffix = " FOR UPDATE" if for_update else ""
    return conn.execute(
        f"SELECT * FROM account_requests WHERE setup_token_hash = ?{suffix}",
        (token_hash,),
    ).fetchone()


def _expired(value: Any, now: Optional[datetime] = None) -> bool:
    if not value:
        return True
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return True
    return parsed <= (now or _now())


def _require_verified(row: Any) -> None:
    if not row.get("telegram_id") or not row.get("telegram_chat_id"):
        raise ValueError("Die Telegram-Identität wurde noch nicht verifiziert.")


def create_account_request(
    username: str,
    telegram_username: str,
    message: Optional[str] = None,
) -> Dict[str, Any]:
    """Legt einen Antrag ohne Web-Konto an und gibt den Telegram-Token einmal zurück."""
    normalized = normalize_web_username(username)
    clean_username = str(username or "").strip()
    submitted_telegram = _clean_telegram_username(telegram_username)
    clean_message = _clean_message(message)
    token = _new_token()
    now = _now()

    try:
        with get_db() as conn:
            existing_user = conn.execute(
                "SELECT id FROM web_users WHERE username_normalized = ?",
                (normalized,),
            ).fetchone()
            if existing_user:
                raise ValueError("Dieser Benutzername ist bereits vergeben.")
            cur = conn.execute(
                """
                INSERT INTO account_requests (
                    username, username_normalized, active_username_normalized,
                    telegram_username_submitted, message, status,
                    telegram_token_hash, telegram_token_expires_at,
                    notification_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'not_required', ?, ?)
                """,
                (
                    clean_username,
                    normalized,
                    normalized,
                    submitted_telegram,
                    clean_message or None,
                    STATUS_AWAITING_TELEGRAM,
                    _token_hash(token),
                    now + TELEGRAM_TOKEN_TTL,
                    now,
                    now,
                ),
            )
            row = _find_by_id(conn, int(cur.lastrowid))
    except Exception as exc:
        if _is_duplicate(exc):
            raise ValueError(
                "Für diesen Benutzernamen besteht bereits ein offener Antrag."
            ) from exc
        raise

    return {"request": _serialize(row), "telegram_token": token}


def verify_telegram_identity(
    token: str,
    telegram_id: int,
    telegram_username: Optional[str],
    telegram_chat_id: int,
    first_name: Optional[str] = None,
    is_private: bool = True,
) -> Dict[str, Any]:
    """Verknüpft einen Antrag ausschließlich im Privatchat mit der Telegram-ID."""
    clean_token = _clean_token(token)
    if not is_private:
        raise ValueError("Bitte öffne den Link und starte den Bot im Privatchat.")
    try:
        user_id = int(telegram_id)
        chat_id = int(telegram_chat_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Ungültige Telegram-Identität.") from exc
    if user_id <= 0 or chat_id <= 0:
        raise ValueError("Ungültige Telegram-Identität.")

    verified_username = _clean_verified_username(telegram_username)
    clean_first_name = str(first_name or "").strip()
    if len(clean_first_name) > 255:
        raise ValueError("Telegram-Name ist zu lang.")
    token_hash = _token_hash(clean_token)

    try:
        with get_db() as conn:
            row = _find_by_telegram_token(conn, token_hash, for_update=True)
            if not row or row.get("status") != STATUS_AWAITING_TELEGRAM:
                raise ValueError("Der Telegram-Link ist ungültig oder wurde bereits verwendet.")
            if _expired(row.get("telegram_token_expires_at")):
                raise ValueError("Der Telegram-Link ist abgelaufen. Bitte stelle einen neuen Antrag.")

            conflict = conn.execute(
                """
                SELECT id FROM account_requests
                WHERE active_telegram_id = ? AND id <> ?
                LIMIT 1
                """,
                (user_id, int(row["id"])),
            ).fetchone()
            if conflict:
                raise ValueError(
                    "Diese Telegram-ID ist bereits mit einem anderen offenen Antrag verknüpft."
                )

            submitted = str(row.get("telegram_username_submitted") or "").casefold()
            mismatch = int(verified_username.casefold() != submitted)
            now = _now()
            conn.execute(
                """
                UPDATE account_requests SET
                    telegram_id = ?, telegram_username = ?, telegram_chat_id = ?,
                    telegram_first_name = ?, identity_mismatch = ?,
                    active_telegram_id = ?, telegram_token_hash = NULL,
                    telegram_token_expires_at = NULL, status = ?,
                    telegram_verified_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    user_id,
                    verified_username,
                    chat_id,
                    clean_first_name,
                    mismatch,
                    user_id,
                    STATUS_PENDING,
                    now,
                    now,
                    int(row["id"]),
                ),
            )
            fresh = _find_by_id(conn, int(row["id"]))
    except Exception as exc:
        if _is_duplicate(exc):
            raise ValueError(
                "Diese Telegram-ID ist bereits mit einem anderen offenen Antrag verknüpft."
            ) from exc
        raise

    result = _serialize(fresh)
    if result is None:  # pragma: no cover - Schutz vor unerwartetem DB-Verhalten
        raise RuntimeError("Antrag wurde nach der Verknüpfung nicht gelesen.")
    return result


def list_account_requests() -> list[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM account_requests
            ORDER BY created_at DESC, id DESC
            LIMIT 500
            """
        ).fetchall()
        result: list[Dict[str, Any]] = []
        for row in rows:
            serialized = _serialize(row)
            if serialized is not None:
                result.append(serialized)
        return result


def get_account_request(request_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        return _serialize(_find_by_id(conn, request_id))


def approve_account_request(
    request_id: int,
    role: str,
    reviewed_by: str,
) -> Dict[str, Any]:
    """Markiert den Antrag als freigegeben und erzeugt einen einmaligen Setup-Token."""
    clean_role = _clean_role(role)
    actor = _clean_actor(reviewed_by)
    token = _new_token()
    token_hash = _token_hash(token)

    with get_db() as conn:
        row = _find_by_id(conn, request_id, for_update=True)
        if not row:
            raise ValueError("Kontoantrag nicht gefunden.")
        if row.get("status") != STATUS_PENDING:
            raise ValueError("Nur ein verifizierter, offener Antrag kann freigegeben werden.")
        _require_verified(row)
        normalized = normalize_web_username(str(row.get("username") or ""))
        existing_user = conn.execute(
            "SELECT id FROM web_users WHERE username_normalized = ?",
            (normalized,),
        ).fetchone()
        if existing_user:
            raise ValueError("Dieser Benutzername ist bereits vergeben.")

        now = _now()
        conn.execute(
            """
            UPDATE account_requests SET
                status = ?, role = ?, reviewed_by = ?, reviewed_at = ?, approved_at = ?,
                setup_token_hash = ?, setup_token_expires_at = ?,
                notification_status = 'pending', notification_error = '',
                notification_attempts = notification_attempts + 1,
                last_notification_attempt_at = ?, notification_sent_at = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (
                STATUS_APPROVED,
                clean_role,
                actor,
                now,
                now,
                token_hash,
                now + SETUP_TOKEN_TTL,
                now,
                now,
                int(request_id),
            ),
        )
        fresh = _find_by_id(conn, int(request_id))

    result = _serialize(fresh)
    if result is None:  # pragma: no cover
        raise RuntimeError("Antrag wurde nach der Freigabe nicht gelesen.")
    return {
        "request": result,
        "setup_token": token,
        "setup_token_hash": token_hash,
    }


def reject_account_request(request_id: int, reviewed_by: str) -> Dict[str, Any]:
    """Lehnt einen Antrag ab und invalidiert alle noch vorhandenen Einmal-Links."""
    actor = _clean_actor(reviewed_by)
    with get_db() as conn:
        row = _find_by_id(conn, request_id, for_update=True)
        if not row:
            raise ValueError("Kontoantrag nicht gefunden.")
        if row.get("status") not in (
            STATUS_AWAITING_TELEGRAM,
            STATUS_PENDING,
            STATUS_APPROVED,
        ):
            raise ValueError("Dieser Antrag kann nicht mehr abgelehnt werden.")
        now = _now()
        conn.execute(
            """
            UPDATE account_requests SET
                status = ?, reviewed_by = ?, reviewed_at = ?,
                telegram_token_hash = NULL, telegram_token_expires_at = NULL,
                setup_token_hash = NULL, setup_token_expires_at = NULL,
                active_username_normalized = NULL, active_telegram_id = NULL,
                notification_status = 'cancelled', notification_error = '',
                updated_at = ?
            WHERE id = ?
            """,
            (STATUS_REJECTED, actor, now, now, int(request_id)),
        )
        fresh = _find_by_id(conn, int(request_id))

    result = _serialize(fresh)
    if result is None:  # pragma: no cover
        raise RuntimeError("Antrag wurde nach der Ablehnung nicht gelesen.")
    return result


def issue_account_setup_token(request_id: int) -> Dict[str, Any]:
    """Erzeugt für einen Retry einen neuen Token und invalidiert den vorherigen."""
    token = _new_token()
    token_hash = _token_hash(token)
    with get_db() as conn:
        row = _find_by_id(conn, request_id, for_update=True)
        if not row:
            raise ValueError("Kontoantrag nicht gefunden.")
        if row.get("status") != STATUS_APPROVED:
            raise ValueError("Nur ein freigegebener, noch nicht aktivierter Antrag kann erneut senden.")
        _require_verified(row)
        now = _now()
        conn.execute(
            """
            UPDATE account_requests SET
                setup_token_hash = ?, setup_token_expires_at = ?,
                notification_status = 'pending', notification_error = '',
                notification_attempts = notification_attempts + 1,
                last_notification_attempt_at = ?, notification_sent_at = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (
                token_hash,
                now + SETUP_TOKEN_TTL,
                now,
                now,
                int(request_id),
            ),
        )
        fresh = _find_by_id(conn, int(request_id))

    result = _serialize(fresh)
    if result is None:  # pragma: no cover
        raise RuntimeError("Antrag wurde nach der Token-Erneuerung nicht gelesen.")
    return {
        "request": result,
        "setup_token": token,
        "setup_token_hash": token_hash,
    }


def mark_account_notification(
    request_id: int,
    setup_token_hash: str,
    sent: bool,
    error: str = "",
) -> bool:
    """Schreibt das Versandresultat nur für den noch aktuellen Token-Versuch."""
    clean_error = str(error or "").strip()[:512]
    now = _now()
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE account_requests SET
                notification_status = ?, notification_error = ?,
                notification_sent_at = ?, updated_at = ?
            WHERE id = ? AND setup_token_hash = ? AND notification_status = 'pending'
            """,
            (
                "sent" if sent else "failed",
                "" if sent else clean_error,
                now if sent else None,
                now,
                int(request_id),
                str(setup_token_hash or ""),
            ),
        )
        return int(cur.rowcount) > 0


def get_account_setup_context(token: str) -> Dict[str, Any]:
    """Liefert nur die für das Passwortformular nötigen, nicht sensitiven Daten."""
    clean_token = _clean_token(token)
    with get_db() as conn:
        row = _find_by_setup_token(conn, _token_hash(clean_token))
        if not row or row.get("status") != STATUS_APPROVED:
            raise ValueError("Der Einmal-Link ist ungültig oder wurde bereits verwendet.")
        if _expired(row.get("setup_token_expires_at")):
            raise ValueError("Der Einmal-Link ist abgelaufen. Bitte fordere einen neuen Link an.")
        return {
            "username": str(row.get("username") or ""),
            "expires_at": row.get("setup_token_expires_at"),
        }


def activate_account_setup(token: str, password: str) -> Dict[str, Any]:
    """Setzt das Passwort und aktiviert das Konto atomar mit dem Einmal-Token."""
    clean_token = _clean_token(token)
    # Erst die grundlegende Tokenprüfung, dann der bewusst teure Argon2id-Hash.
    get_account_setup_context(clean_token)
    password_hash = hash_web_password(password)
    token_hash = _token_hash(clean_token)

    try:
        with get_db() as conn:
            row = _find_by_setup_token(conn, token_hash, for_update=True)
            if not row or row.get("status") != STATUS_APPROVED:
                raise ValueError("Der Einmal-Link ist ungültig oder wurde bereits verwendet.")
            if _expired(row.get("setup_token_expires_at")):
                raise ValueError("Der Einmal-Link ist abgelaufen. Bitte fordere einen neuen Link an.")
            _require_verified(row)
            normalized = normalize_web_username(str(row.get("username") or ""))
            existing_user = conn.execute(
                "SELECT id FROM web_users WHERE username_normalized = ? FOR UPDATE",
                (normalized,),
            ).fetchone()
            if existing_user:
                raise ValueError("Dieser Benutzername ist bereits vergeben.")

            user = insert_web_user_with_hash(
                conn,
                username=str(row.get("username") or ""),
                password_hash=password_hash,
                role=_clean_role(str(row.get("role") or "user")),
                is_allowed=1,
                display_name=str(row.get("telegram_first_name") or ""),
            )
            now = _now()
            conn.execute(
                """
                UPDATE account_requests SET
                    status = ?, web_user_id = ?, completed_at = ?,
                    setup_token_hash = NULL, setup_token_expires_at = NULL,
                    active_username_normalized = NULL, active_telegram_id = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    STATUS_COMPLETED,
                    int(user["id"]),
                    now,
                    now,
                    int(row["id"]),
                ),
            )
            fresh = _find_by_id(conn, int(row["id"]))
    except Exception as exc:
        if _is_duplicate(exc):
            raise ValueError("Dieser Benutzername ist bereits vergeben.") from exc
        raise

    result = _serialize(fresh)
    if result is None:  # pragma: no cover
        raise RuntimeError("Antrag wurde nach der Aktivierung nicht gelesen.")
    return {"request": result, "user": user}
