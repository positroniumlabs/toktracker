"""
Zentrale Versionsangabe der Anwendung.

Single Source of Truth ist die Datei ``VERSION`` im Repository-Root
(gepflegt über ``scripts/bump_version.py``). Sie wird im Footer, im
Healthcheck (`/api/health`) und in der Release-Tagging-Doku verwendet.
Asset-Cache-Token (`static/*.js?v=…`) sind davon unabhängig und zählen
pro Datei hoch.
"""

from pathlib import Path

_FALLBACK_VERSION = "3.1.1"
_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def _load_version() -> str:
    try:
        raw = _VERSION_FILE.read_text(encoding="utf-8").strip()
        if raw:
            return raw
    except OSError:
        pass
    return _FALLBACK_VERSION


__version__ = _load_version()

# Kurzform für Badges/Clients, z.B. "3.1.0".
VERSION = __version__
