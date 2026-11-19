"""
TokTracker - Parser und Matching für benannte API-Keys.

Format (Env `TIKTOK_API_KEYS` oder Settings-Wert `api_keys`):

    name:key,name2:key2

* Der Name ist optional (`key-1`, `key-2`, … als Fallback).
* Ein einzelner Key ohne Namen (Legacy `TIKTOK_API_KEY`) heißt `configured`,
  damit bestehende Analytics-Auswertungen unverändert bleiben.
* Namen werden auf `[A-Za-z0-9_-]` bereinigt und auf 32 Zeichen gekürzt.
* Der Parser ist bewusst fehlertolerant: ungültige/leere Einträge werden
  übersprungen bzw. bereinigt, damit ein Tippfehler nicht den Start verhindert.

Das Modul ist absichtlich frei von DB-/Config-Importen, damit es überall
(inkl. `shared/config.py`) ohne Import-Zyklus genutzt werden kann.
"""

from __future__ import annotations

import hmac
import logging
import re
from typing import Iterable, List, NamedTuple, Optional

logger = logging.getLogger("toktracker.api_keys")

_NAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_NAME_LENGTH = 32


class ApiKeyEntry(NamedTuple):
    """Ein benannter API-Key. `secret` ist der eigentliche Schlüsselwert."""

    name: str
    secret: str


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
    """
    Zerlegt eine Key-Liste in benannte Einträge.

    Ein einzelner namenloser Key erhält `default_name` (Legacy: `configured`),
    eine Liste namenloser Keys `key-1`, `key-2`, usw.
    """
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


def match_api_key(provided: str, entries: Iterable[ApiKeyEntry]) -> Optional[str]:
    """
    Prüft einen übergebenen Key gegen alle Einträge und liefert den Namen des
    ersten Treffers (oder `None`).

    Alle Einträge werden verglichen (kein früher Abbruch), damit das Timing
    nicht von der Position des passenden Keys abhängt.
    """
    candidate = (provided or "").strip()
    if not candidate:
        return None

    candidate_bytes = candidate.encode("utf-8")
    matched_name: Optional[str] = None
    for entry in entries:
        if not entry.secret:
            continue
        if hmac.compare_digest(candidate_bytes, entry.secret.encode("utf-8")) and matched_name is None:
            matched_name = entry.name
    return matched_name
