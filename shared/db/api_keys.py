"""
TokTracker - Scoped API-Key-Speicher (DB-Schicht).

Vorbereitung für feingranulare API-Keys: Die Tabelle `api_keys` speichert
benannte Keys mit SHA-256-Hash (niemals das Secret im Klartext), einem
Hint zur Wiedererkennung, optionalen Scopes und einem enabled-Flag.

- `scopes = ''` bedeutet Legacy-Vollzugriff (wie die bisherigen Env-/Settings-Keys).
- Sonst enthält `scopes` eine Komma-Liste von Capabilities (z.B. "analytics.view,export.download").

Diese Schicht enthält bewusst KEINE HTTP-/Auth-Logik: Das Prüfen eines
präsentierten Secrets gegen `get_api_key_by_hash()` und das Durchsetzen der
Scopes erfolgt in der API-Schicht (shared/api_deps.py / app.py).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Union

from shared.db._base import get_db, is_duplicate_entry_error
from shared.db.errors import ApiKeyConflictError

logger = logging.getLogger("toktracker.db.api_keys")

_SECRET_HINT_LENGTH = 4


def hash_api_key_secret(secret: str) -> str:
    """SHA-256-Hexdigest (64 Zeichen) eines API-Keys für den Speicher."""
    return hashlib.sha256((secret or "").encode("utf-8")).hexdigest()


def _secret_hint(secret: str) -> str:
    """Unkritischer Wiedererkennungs-Hint (letzte Zeichen), nie das volle Secret."""
    raw = (secret or "").strip()
    if not raw:
        return ""
    return "…" + raw[-_SECRET_HINT_LENGTH:]


def normalize_scopes(scopes: Union[str, Iterable[str], None]) -> str:
    """Normalisiert Scopes zu einer sortierten, deduplizierten Komma-Liste.

    '' (leer) bleibt '' und bedeutet Legacy-Vollzugriff.
    """
    if scopes is None:
        return ""
    parts = scopes.split(",") if isinstance(scopes, str) else [str(s) for s in scopes]
    cleaned = sorted({p.strip() for p in parts if p and p.strip()})
    return ",".join(cleaned)


def _row_to_dict(row: Any, *, include_hash: bool = False) -> Dict[str, Any]:
    data = dict(row)
    if not include_hash:
        data.pop("secret_hash", None)
    return data


def create_api_key(
    name: str,
    secret: str,
    scopes: Union[str, Iterable[str], None] = "",
    created_by: str = "",
) -> Dict[str, Any]:
    """Legt einen API-Key an und liefert die Speicherzeile (ohne Hash).

    Das Secret wird nur als Hash + Hint gespeichert. Bei Namens-/Hash-Konflikt
    wird ApiKeyConflictError geworfen (-> HTTP 409 in der API-Schicht).
    """
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("API-Key-Name darf nicht leer sein.")
    if not (secret or "").strip():
        raise ValueError("API-Key-Secret darf nicht leer sein.")
    secret_hash = hash_api_key_secret(secret.strip())
    now = datetime.now().isoformat(timespec="seconds")
    try:
        with get_db() as conn:
            cur = conn.execute(
                """
                INSERT INTO api_keys (
                    name, secret_hash, secret_hint, scopes,
                    created_by, created_at, last_used_at, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, 1)
                """,
                (
                    clean_name,
                    secret_hash,
                    _secret_hint(secret),
                    normalize_scopes(scopes),
                    str(created_by or ""),
                    now,
                ),
            )
            key_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM api_keys WHERE id = ?", (key_id,)
            ).fetchone()
    except Exception as exc:
        if is_duplicate_entry_error(exc):
            raise ApiKeyConflictError(
                f"API-Key mit Name '{clean_name}' oder identischem Secret existiert bereits."
            ) from exc
        raise
    return _row_to_dict(row) if row else {}


def list_api_keys(
    include_disabled: bool = True,
    include_hash: bool = False,
) -> List[Dict[str, Any]]:
    """Listet Keys; der Hash wird nur für die serverseitige Auth freigegeben."""
    where = "" if include_disabled else "WHERE enabled = 1"
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM api_keys {where} ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [_row_to_dict(r, include_hash=include_hash) for r in rows]


def get_api_key(key_id: int) -> Optional[Dict[str, Any]]:
    """Liefert einen Key anhand der ID (ohne secret_hash)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = ?", (int(key_id),)
        ).fetchone()
        return _row_to_dict(row) if row else None


def get_api_key_by_hash(secret_hash: str) -> Optional[Dict[str, Any]]:
    """Liefert den vollen Datensatz (inkl. scopes/enabled) zu einem Hash.

    Für den Auth-Pfad: Der Aufrufer hasht das präsentierte Secret und prüft
    anschließend `enabled` sowie die Scopes.
    """
    if not secret_hash:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE secret_hash = ?", (str(secret_hash),)
        ).fetchone()
        return _row_to_dict(row, include_hash=True) if row else None


def set_api_key_scopes(key_id: int, scopes: Union[str, Iterable[str], None]) -> bool:
    """Setzt die Scopes eines Keys ('' = Legacy-Vollzugriff)."""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE api_keys SET scopes = ? WHERE id = ?",
            (normalize_scopes(scopes), int(key_id)),
        )
        if int(cur.rowcount or 0) > 0:
            return True
        # rowcount=0 kann auch "Wert bereits identisch" bedeuten.
        return conn.execute(
            "SELECT id FROM api_keys WHERE id = ?", (int(key_id),)
        ).fetchone() is not None


def set_api_key_enabled(key_id: int, enabled: bool) -> bool:
    """Aktiviert/deaktiviert einen Key, ohne ihn zu löschen."""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE api_keys SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, int(key_id)),
        )
        return int(cur.rowcount or 0) > 0


def rotate_api_key(key_id: int, new_secret: str) -> Optional[Dict[str, Any]]:
    """Ersetzt das Secret (Hash + Hint); Name, Scopes und enabled bleiben."""
    if not (new_secret or "").strip():
        raise ValueError("Neues API-Key-Secret darf nicht leer sein.")
    secret_hash = hash_api_key_secret(new_secret.strip())
    try:
        with get_db() as conn:
            cur = conn.execute(
                """
                UPDATE api_keys
                SET secret_hash = ?, secret_hint = ?, last_used_at = NULL
                WHERE id = ?
                """,
                (secret_hash, _secret_hint(new_secret), int(key_id)),
            )
            if int(cur.rowcount or 0) == 0:
                exists = conn.execute(
                    "SELECT id FROM api_keys WHERE id = ?", (int(key_id),)
                ).fetchone()
                if not exists:
                    return None
            row = conn.execute(
                "SELECT * FROM api_keys WHERE id = ?", (int(key_id),)
            ).fetchone()
    except Exception as exc:
        if is_duplicate_entry_error(exc):
            raise ApiKeyConflictError(
                "Das neue Secret kollidiert mit einem bestehenden API-Key."
            ) from exc
        raise
    return _row_to_dict(row) if row else None


def touch_api_key_last_used(key_id: int) -> None:
    """Setzt last_used_at auf NOW() (für den Auth-Pfad; best effort)."""
    try:
        with get_db() as conn:
            conn.execute(
                "UPDATE api_keys SET last_used_at = NOW() WHERE id = ?",
                (int(key_id),),
            )
    except Exception as exc:  # noqa: BLE001 - Nutzungs-Tracking darf Auth nicht blockieren
        logger.debug("last_used_at für API-Key %s nicht gesetzt: %s", key_id, exc)


def delete_api_key(key_id: int) -> bool:
    """Löscht einen Key endgültig."""
    with get_db() as conn:
        cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (int(key_id),))
        return int(cur.rowcount or 0) > 0
