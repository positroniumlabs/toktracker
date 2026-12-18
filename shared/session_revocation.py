"""Server-seitige Invalidierung signierter Sessions über persistente Epochen.

MariaDB ist absichtlich die einzige autoritative Quelle. Ein zusätzlicher
Redis-Cache würde bei parallelen Bumps und Initialisierung eine eigene
Kohärenz- und Fail-open-Problematik einführen.
"""

from __future__ import annotations

from shared.db._base import get_db

SESSION_EPOCH_KEY = "auth_session_epoch"
USER_SESSION_EPOCH_PREFIX = "auth_session_epoch:"
WEB_USER_SESSION_EPOCH_PREFIX = "auth_session_epoch:web:"


def _read_db_epoch(key: str) -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT `value` FROM settings WHERE `key` = ?",
            (key,),
        ).fetchone()
    try:
        return max(0, int(str(row["value"]) if row else "0"))
    except (TypeError, ValueError):
        return 0


def _bump_epoch(db_key: str) -> int:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO settings (`key`, `value`) VALUES (?, '1')
            ON DUPLICATE KEY UPDATE `value` = CAST(COALESCE(`value`, '0') AS UNSIGNED) + 1
            """,
            (db_key,),
        )
        row = conn.execute(
            "SELECT `value` FROM settings WHERE `key` = ?",
            (db_key,),
        ).fetchone()

    if row is None:
        raise RuntimeError("Session-Epoch wurde nicht persistiert.")
    return max(1, int(str(row["value"])))


def get_session_epoch() -> int:
    """Globaler Epoch für delegierte OTP-, Poll- und Passwort-Sessions."""
    return _read_db_epoch(SESSION_EPOCH_KEY)


def bump_session_epoch() -> int:
    """Invalidiert alle bisherigen delegierten Admin-Sessions."""
    return _bump_epoch(SESSION_EPOCH_KEY)


def _user_epoch_key(telegram_id: int) -> str:
    return f"{USER_SESSION_EPOCH_PREFIX}{int(telegram_id)}"


def get_user_session_epoch(telegram_id: int) -> int:
    return _read_db_epoch(_user_epoch_key(telegram_id))


def bump_user_session_epoch(telegram_id: int) -> int:
    return _bump_epoch(_user_epoch_key(telegram_id))


def _web_user_epoch_key(web_user_id: int) -> str:
    return f"{WEB_USER_SESSION_EPOCH_PREFIX}{int(web_user_id)}"


def get_web_user_session_epoch(web_user_id: int) -> int:
    """Liest die eigene Revocation-Epoche eines lokalen Web-Kontos."""
    return _read_db_epoch(_web_user_epoch_key(web_user_id))


def bump_web_user_session_epoch(web_user_id: int) -> int:
    """Invalidiert ausschliesslich die Sessions eines lokalen Web-Kontos."""
    return _bump_epoch(_web_user_epoch_key(web_user_id))
