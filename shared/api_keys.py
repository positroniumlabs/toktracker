"""
TokTracker - Parser und Matching für benannte und optional scoped API-Keys.

Format (Env `TIKTOK_API_KEYS` oder Legacy-Settings-Wert `api_keys`):

    name:key,name2:key2

* Der Name ist optional (`key-1`, `key-2`, … als Fallback).
* Ein einzelner Key ohne Namen (Legacy `TIKTOK_API_KEY`) heißt `configured`.
* Namen werden auf `[A-Za-z0-9_-]` bereinigt und auf 32 Zeichen gekürzt.
* Ein Doppelpunkt trennt nur beim ersten Vorkommen; Secrets dürfen weitere
  Doppelpunkte enthalten, aber kein Komma.

Scopes sind bewusst optional: `None` bedeutet den historischen Vollzugriff,
ein nicht-leeres Tupel begrenzt den Key exakt auf diese Web-Capabilities.
Das Modul bleibt frei von DB-/Config-Importen, damit `shared/config.py` es
ohne Import-Zyklus nutzen kann.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Iterable, List, NamedTuple, Optional, Tuple

logger = logging.getLogger("toktracker.api_keys")

_NAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_NAME_LENGTH = 32


class ApiKeyEntry(NamedTuple):
    """Ein API-Key aus Env, Legacy-Settings oder der Hash-Tabelle."""

    name: str
    secret: str = ""
    scopes: Optional[Tuple[str, ...]] = None
    source: str = "legacy"
    secret_hash: str = ""
    secret_hint: str = ""
    enabled: bool = True


class ApiKeyMatch(NamedTuple):
    """Authentifizierter Key inklusive serverseitig abgeleiteter Scopes."""

    name: str
    scopes: Optional[Tuple[str, ...]]
    source: str


def _clean_name(raw: str, fallback: str) -> str:
    name = (raw or "").strip()
    if not name:
        return fallback
    cleaned = _NAME_CLEAN_RE.sub("-", name).strip("-_")
    if not cleaned:
        logger.warning("API-Key-Name %r ist ungültig – nutze %r", raw, fallback)
        return fallback
    if cleaned != name:
        logger.warning("API-Key-Name %r wurde zu %r bereinigt", name, cleaned)
    return cleaned[:_MAX_NAME_LENGTH]


def parse_api_key_entries(raw: str, default_name: str = "configured") -> List[ApiKeyEntry]:
    """Zerlegt eine Legacy-Key-Liste in benannte Einträge."""
    chunks = [chunk.strip() for chunk in (raw or "").split(",") if chunk.strip()]
    if not chunks:
        return []

    single = len(chunks) == 1
    entries: List[ApiKeyEntry] = []
    for index, chunk in enumerate(chunks, start=1):
        if ":" in chunk:
            name_raw, secret = chunk.split(":", 1)
        else:
            name_raw, secret = "", chunk

        secret = secret.strip()
        if not secret:
            logger.warning("API-Key-Eintrag ohne Schlüsselwert ignoriert")
            continue

        fallback = default_name if single else f"key-{index}"
        entries.append(ApiKeyEntry(_clean_name(name_raw, fallback), secret))
    return entries


def normalize_api_key_scopes(scopes: Optional[Iterable[str]]) -> Optional[Tuple[str, ...]]:
    """Validiert explizite Scopes; ``None`` bleibt aus Kompatibilität Vollzugriff."""
    if scopes is None:
        return None

    # Lokaler Import vermeidet einen Zyklus config -> api_keys -> config.
    from shared.permissions import ALL_PERMISSIONS

    raw_values = [scopes] if isinstance(scopes, str) else list(scopes)
    cleaned = {str(value or "").strip() for value in raw_values if str(value or "").strip()}
    if not cleaned:
        raise ValueError("Ein scoped API-Key benötigt mindestens eine Capability; für Vollzugriff scopes weglassen.")

    unknown = sorted(cleaned - set(ALL_PERMISSIONS))
    if unknown:
        raise ValueError(f"Unbekannte API-Key-Capability: {', '.join(unknown)}")
    bot_scopes = sorted(value for value in cleaned if value.startswith("bot."))
    if bot_scopes:
        raise ValueError(f"Bot-Capabilities sind für HTTP-API-Keys nicht vergebenbar: {', '.join(bot_scopes)}")
    return tuple(sorted(cleaned))


def match_api_key_entry(provided: str, entries: Iterable[ApiKeyEntry]) -> Optional[ApiKeyMatch]:
    """Prüft Klartext- und SHA-256-Hash-Einträge ohne frühen Schleifenabbruch."""
    candidate = (provided or "").strip()
    if not candidate:
        return None

    candidate_bytes = candidate.encode("utf-8")
    candidate_hash = hashlib.sha256(candidate_bytes).hexdigest()
    matched: Optional[ApiKeyMatch] = None
    for entry in entries:
        if not entry.enabled:
            continue
        is_match = False
        if entry.secret:
            is_match = hmac.compare_digest(candidate_bytes, entry.secret.encode("utf-8"))
        elif entry.secret_hash:
            is_match = hmac.compare_digest(candidate_hash, entry.secret_hash.lower())
        if is_match and matched is None:
            matched = ApiKeyMatch(entry.name, entry.scopes, entry.source)
    return matched


def match_api_key(provided: str, entries: Iterable[ApiKeyEntry]) -> Optional[str]:
    """Abwärtskompatible Namensrückgabe für bestehende Aufrufer."""
    matched = match_api_key_entry(provided, entries)
    return matched.name if matched else None
