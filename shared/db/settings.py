"""
TokTracker - Key-Value-Settings inkl. 30s-Cache (Kurse, Zugriffsmodus, Banner).
"""

import threading
import time
from typing import Any, Callable, Dict, Optional

try:
    import pymysql
    import pymysql.cursors

    PYMYSQL_AVAILABLE = True
except ImportError:  # pragma: no cover - pymysql ist in Produktion installiert
    pymysql = None  # type: ignore
    PYMYSQL_AVAILABLE = False

from shared.api_keys import parse_api_key_entries
from shared.config import config
from shared.db._base import DEFAULT_SETTINGS, get_db

_settings_cache: Optional[Dict[str, Any]] = None


_settings_cache_time: float = 0.0


_settings_cache_lock = threading.Lock()


_SETTINGS_TTL = 30.0  # Sekunden Cache gegen DB-Spamming


def invalidate_settings_cache() -> None:
    global _settings_cache_time
    _settings_cache_time = 0.0


def get_settings(force_refresh: bool = False) -> Dict[str, Any]:
    global _settings_cache, _settings_cache_time
    now = time.monotonic()
    if not force_refresh and _settings_cache is not None and (now - _settings_cache_time) < _SETTINGS_TTL:
        return _settings_cache.copy()

    with _settings_cache_lock:
        if not force_refresh and _settings_cache is not None and (now - _settings_cache_time) < _SETTINGS_TTL:
            return _settings_cache.copy()

        with get_db() as conn:
            rows = conn.execute("SELECT `key`, `value` FROM settings").fetchall()
            data = {r["key"]: r["value"] for r in rows}
        mode = str(data.get("telegram_access_mode", config.telegram_access_mode or "whitelist")).lower()
        if mode not in ("whitelist", "public"):
            mode = "whitelist"

        banner_enabled_raw = str(data.get("public_banner_enabled", DEFAULT_SETTINGS["public_banner_enabled"])).strip().lower()
        banner_style = str(data.get("public_banner_style", DEFAULT_SETTINGS["public_banner_style"])).strip().lower()
        if banner_style not in ("highlight", "info", "success", "warning"):
            banner_style = "highlight"

        res = {
            "usd_per_diamond": float(data.get("usd_per_diamond", 0.005)),
            "gross_usd_per_coin": float(data.get("gross_usd_per_coin", 0.0106)),
            "usd_to_eur_rate": float(data.get("usd_to_eur_rate", 0.92)),
            "currency_primary": data.get("currency_primary", "EUR"),
            "poll_interval_seconds": int(float(data.get("poll_interval_seconds", 45))),
            "api_key": str(data.get("api_key", "")),
            "api_keys": str(data.get("api_keys", "")),
            "gift_rollups_ready": str(data.get("gift_rollups_ready", "0")).strip().lower()
            in ("1", "true", "yes", "on"),
            "telegram_access_mode": mode,
            "public_banner_enabled": banner_enabled_raw in ("1", "true", "yes", "on"),
            "public_banner_title": str(data.get("public_banner_title", DEFAULT_SETTINGS["public_banner_title"])),
            "public_banner_text": str(data.get("public_banner_text", DEFAULT_SETTINGS["public_banner_text"])),
            "public_banner_style": banner_style,
            "public_banner_btn_text": str(data.get("public_banner_btn_text", DEFAULT_SETTINGS["public_banner_btn_text"])),
            "public_banner_btn_url": str(data.get("public_banner_btn_url", DEFAULT_SETTINGS["public_banner_btn_url"])),
            "public_show_donors": str(
                data.get("public_show_donors", DEFAULT_SETTINGS["public_show_donors"])
            ).strip().lower() in ("1", "true", "yes", "on"),
        }
        _settings_cache = res
        _settings_cache_time = now
        return res.copy()


def update_settings(new_settings: Dict[str, Any]) -> Dict[str, Any]:
    with get_db() as conn:
        for key in DEFAULT_SETTINGS:
            if key in new_settings and new_settings[key] is not None:
                val = str(new_settings[key]).strip()
                if key == "telegram_access_mode":
                    val = val.lower()
                    if val not in ("whitelist", "public"):
                        continue
                elif key == "public_banner_enabled" or key == "public_show_donors":
                    val = "1" if str(new_settings[key]).strip().lower() in ("1", "true", "yes", "on") else "0"
                elif key == "public_banner_style":
                    val = val.lower()
                    if val not in ("highlight", "info", "success", "warning"):
                        val = "highlight"
                conn.execute(
                    """
                    INSERT INTO settings (`key`, `value`) VALUES (?, ?)
                    ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)
                    """,
                    (key, val),
                )
    invalidate_settings_cache()
    return get_settings(force_refresh=True)


def get_telegram_access_mode() -> str:
    return get_settings().get("telegram_access_mode", "whitelist")


def set_telegram_access_mode(mode: str) -> str:
    clean_mode = mode.strip().lower()
    if clean_mode not in ("whitelist", "public"):
        raise ValueError("Modus muss 'whitelist' oder 'public' sein.")
    update_settings({"telegram_access_mode": clean_mode})
    return clean_mode


def transform_api_keys_entries(transform: "Callable[[str], str]") -> str:
    """Ändert ``settings.api_keys`` atomar über alle Worker/Prozesse hinweg.

    SELECT ... FOR UPDATE + Update in EINER Transaktion: das alte Muster
    (Wert lesen, im Speicher ändern, zurückschreiben) war nur durch einen
    prozesslokalen Lock geschützt - bei mehr als einem Uvicorn-Worker konnten
    parallele Create/Rotate/Delete-Aufrufe sich gegenseitig Keys überschreiben
    (letzter UPDATE gewinnt). Der Row-Lock serialisiert über Prozesse hinweg.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT `value` FROM settings WHERE `key` = 'api_keys' FOR UPDATE"
        ).fetchone()
        current = str(row["value"]) if row and row["value"] else ""
        new_value = transform(current)
        conn.execute(
            """
            INSERT INTO settings (`key`, `value`) VALUES ('api_keys', ?)
            ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)
            """,
            (new_value,),
        )
    invalidate_settings_cache()
    return new_value


def remove_legacy_api_key(name: str) -> bool:
    """Entfernt einen Legacy-Namen atomar aus ``api_keys`` und ``api_key``.

    Beide Settings-Rows werden mit ``FOR UPDATE`` gesperrt, damit eine
    Hash-Migration nicht durch einen parallelen Schreibzugriff einen
    Klartext-Key überschreibt oder stehen lässt. Die Rückgabe zeigt, ob
    mindestens ein Eintrag entfernt wurde.
    """
    clean_name = (name or "").strip()
    if not clean_name:
        return False
    removed = False
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT `key`, `value` FROM settings
            WHERE `key` IN ('api_keys', 'api_key')
            ORDER BY `key`
            FOR UPDATE
            """,
        ).fetchall()
        current = {str(row["key"]): str(row["value"] or "") for row in rows}
        for key, default_name in (("api_keys", "key"), ("api_key", "configured")):
            entries = parse_api_key_entries(current.get(key, ""), default_name=default_name)
            kept = [entry for entry in entries if entry.name != clean_name]
            if len(kept) == len(entries):
                continue
            removed = True
            value = ",".join(f"{entry.name}:{entry.secret}" for entry in kept)
            conn.execute(
                """
                INSERT INTO settings (`key`, `value`) VALUES (?, ?)
                ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)
                """,
                (key, value),
            )
    if removed:
        invalidate_settings_cache()
    return removed


SECRET_SETTING_KEYS = ("api_key", "api_keys")


def mask_secret_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """Kopie ohne Klartext-API-Keys - fuer Antworten an Clients.

    API-Keys leben zwar in den Settings, duerfen aber nur ueber /api/api-keys
    (maskiert, Recht api_keys.manage) sichtbar sein - nicht ueber /api/settings
    oder Dashboard-Payloads mit schwacheren Rechten.
    """
    masked = dict(settings)
    for key in SECRET_SETTING_KEYS:
        value = masked.get(key)
        if value:
            masked[key] = f"*** ({len(str(value))} Zeichen, Verwaltung über /api/api-keys)"
    return masked
