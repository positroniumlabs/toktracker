"""Server-seitige Invalidierung signierter Sessions über persistente Epochen."""

from __future__ import annotations

import logging

from shared.bus import get_bus
from shared.config import config
from shared.db._base import get_db

logger = logging.getLogger("toktracker.auth")

SESSION_EPOCH_KEY = "auth_session_epoch"
SESSION_EPOCH_REDIS_KEY = "tt:auth:session_epoch"
USER_SESSION_EPOCH_PREFIX = "auth_session_epoch:"
USER_SESSION_EPOCH_REDIS_PREFIX = "tt:auth:session_epoch:"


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


def _get_epoch(db_key: str, redis_key: str) -> int:
    if config.has_redis:
        try:
            raw = get_bus().get_kv_sync(redis_key)
            if raw is not None:
                return max(0, int(raw))
        except (TypeError, ValueError):
            logger.warning("Ungültiger Session-Epoch im Redis; lese MariaDB.")
        except Exception as exc:
            logger.debug("Session-Epoch nicht aus Redis lesbar: %s", exc)

    epoch = _read_db_epoch(db_key)
    if config.has_redis:
        try:
            bus = get_bus()
            # Nur einen fehlenden Cache-Eintrag initialisieren. Ein paralleler
            # Epoch-Bump darf nicht durch einen älteren DB-Read überschrieben werden.
            if bus.cas_kv_sync(redis_key, "", str(epoch)):
                return epoch
            raw = bus.get_kv_sync(redis_key)
            if raw is not None:
                return max(0, int(raw))
        except Exception as exc:
            logger.debug("Session-Epoch nicht in Redis initialisierbar: %s", exc)
    return epoch


def _bump_epoch(db_key: str, redis_key: str) -> int:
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
    epoch = max(1, int(str(row["value"])))
    if config.has_redis:
        try:
            get_bus().set_kv_sync(redis_key, str(epoch))
        except Exception as exc:
            # Kein alter, weiterhin lesbarer Cache-Stand liegen lassen. Ein
            # späterer Lesezugriff fällt dadurch auf den persistenten Stand zurück.
            try:
                get_bus().delete_kv_sync(redis_key)
            except Exception:
                logger.warning("Session-Epoch-Cache nach Schreibfehler nicht invalidierbar: %s", exc)
            else:
                logger.debug("Session-Epoch nicht in Redis aktualisierbar: %s", exc)
    return epoch


def get_session_epoch() -> int:
    """Globaler Epoch für delegierte OTP-, Poll- und Passwort-Sessions."""
    return _get_epoch(SESSION_EPOCH_KEY, SESSION_EPOCH_REDIS_KEY)


def bump_session_epoch() -> int:
    """Invalidiert alle bisherigen delegierten Admin-Sessions."""
    return _bump_epoch(SESSION_EPOCH_KEY, SESSION_EPOCH_REDIS_KEY)


def _user_epoch_keys(telegram_id: int) -> tuple[str, str]:
    clean_id = int(telegram_id)
    return (
        f"{USER_SESSION_EPOCH_PREFIX}{clean_id}",
        f"{USER_SESSION_EPOCH_REDIS_PREFIX}{clean_id}",
    )


def get_user_session_epoch(telegram_id: int) -> int:
    db_key, redis_key = _user_epoch_keys(telegram_id)
    return _get_epoch(db_key, redis_key)


def bump_user_session_epoch(telegram_id: int) -> int:
    db_key, redis_key = _user_epoch_keys(telegram_id)
    return _bump_epoch(db_key, redis_key)
