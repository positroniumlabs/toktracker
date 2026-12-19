"""Gemeinsamer Client-IP-Helper für Rate-Limits und Audit-Logs (Audit F-08).

Vorher lasen ``routers/account_requests.py`` und ``app.py`` den
``X-Forwarded-For``-Header mit unterschiedlicher Semantik aus (erstes vs.
letztes Element). Hinter einem Proxy, der die Client-IP anhängt
(``$proxy_add_x_forwarded_for``-Verhalten), kann ein Client den *ersten* Wert
rotieren und so Rate-Limit-Buckets wechseln.

Semantik dieses Helpers (von rechts nach links):

- ``TRUST_PROXY_HEADERS=0`` (Default): Proxy-Header werden ignoriert, es zählt
  allein die direkte Peer-Adresse (``request.client.host``).
- ``TRUST_PROXY_HEADERS=1``: Der ``X-Forwarded-For``-Kette wird **von rechts
  nach links** gelesen. ``TRUSTED_PROXY_HOPS`` (Default ``1``) gibt an, wie
  viele Proxies zwischen Client und App laufen und jeweils genau einen Eintrag
  anhängen. Die Client-IP ist der ``TRUSTED_PROXY_HOPS``-te Eintrag **von
  rechts**:

  ====================  ==========================  ====================
  X-Forwarded-For       TRUSTED_PROXY_HOPS          Ergebnis
  ====================  ==========================  ====================
  ``203.0.113.20``      1                           ``203.0.113.20``
  ``198.51.100.10, 203.0.113.20``  1                ``203.0.113.20``
  ``198.51.100.10, 203.0.113.20``  2                ``198.51.100.10``
  ``10.0.0.1, 198.51.100.10, 203.0.113.20``  2      ``198.51.100.10``
  ====================  ==========================  ====================

  Rotiert ein Client die *linken* (von ihm selbst gesetzten) Werte, ändert
  sich das Ergebnis bei korrekter Hop-Konfiguration nicht.
- Hat die Kette weniger Einträge als Hops, wird das linkeste Element
  verwendet (Best Effort für kürzere reale Ketten).
- Ohne ``X-Forwarded-For`` wird ``X-Real-IP`` ausgewertet, danach
  ``request.client.host``, zuletzt ``"unknown"``.

Wichtig: Der Helper kann spoofed Header nicht erkennen, wenn die App **direkt**
(ohne Proxy) erreichbar ist und ``TRUST_PROXY_HEADERS=1`` gesetzt ist. Direkten
Zugang zur App muss netzseitig ausgeschlossen werden (nur der Proxy erreicht
die App); bei direkter Erreichbarkeit ``TRUST_PROXY_HEADERS=0`` setzen.
"""

from __future__ import annotations

import os

from fastapi import Request

from shared.config import MAX_TRUSTED_PROXY_HOPS, config

# Env-Variable für die Zahl vertrauenswürdiger Proxy-Hops (Default 1).
TRUSTED_PROXY_HOPS_ENV = "TRUSTED_PROXY_HOPS"
DEFAULT_TRUSTED_PROXY_HOPS = 1

_UNKNOWN = "unknown"


def trusted_proxy_hops() -> int:
    """Liest ``TRUSTED_PROXY_HOPS`` aus der Umgebung (Default 1, geclamped)."""
    raw = os.environ.get(TRUSTED_PROXY_HOPS_ENV, "").strip()
    if not raw:
        return DEFAULT_TRUSTED_PROXY_HOPS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TRUSTED_PROXY_HOPS
    return max(1, min(value, MAX_TRUSTED_PROXY_HOPS))


def _forwarded_entries(request: Request) -> list[str]:
    """Zerlegt X-Forwarded-For in getrimmte, nicht-leere Einträge (links→rechts)."""
    forwarded = request.headers.get("x-forwarded-for") or ""
    return [part.strip() for part in forwarded.split(",") if part.strip()]


def get_client_ip(request: Request, *, hops: int | None = None) -> str:
    """Ermittelt die Client-IP einheitlich für alle Endpunkte.

    :param request: FastAPI/Starlette-Request.
    :param hops: Optionaler Override für ``TRUSTED_PROXY_HOPS`` (Tests).
    :return: Client-IP als String, niemals leer.
    """
    if not config.trust_proxy_headers:
        return request.client.host if request.client else _UNKNOWN

    entries = _forwarded_entries(request)
    if entries:
        trusted = (
            trusted_proxy_hops()
            if hops is None
            else max(1, min(int(hops), MAX_TRUSTED_PROXY_HOPS))
        )
        # Von rechts nach links: der `trusted`-te Eintrag von rechts ist die
        # Client-IP; bei kürzeren Ketten das linkeste Element.
        index = max(0, len(entries) - trusted)
        return entries[index]

    x_real = (request.headers.get("x-real-ip") or "").strip()
    if x_real:
        return x_real
    return request.client.host if request.client else _UNKNOWN
