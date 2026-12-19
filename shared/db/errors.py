"""
TokTracker - typisierte fachliche Fehler aus der DB-Schicht.

Die DB-Module melden ungültige fachliche Referenzen (z.B. eine unbekannte
`streamer_id`) als typisierte Exceptions, statt sie still als "kein Filter"
zu interpretieren. Die API-Schicht (app.py / Router) mappt diese Fehler auf
passende HTTP-Statuscodes (400/404/409); die DB-Schicht selbst kennt kein HTTP.
"""

from __future__ import annotations


class DbError(Exception):
    """Basisklasse für fachliche DB-Fehler."""


class InvalidStreamerIdError(DbError, ValueError):
    """Die übergebene streamer_id ist formal ungültig (z.B. <= 0). -> HTTP 400."""


class StreamerNotFoundError(DbError, LookupError):
    """Zur streamer_id existiert kein Streamer. -> HTTP 404."""


class SessionMismatchError(DbError, ValueError):
    """Die session_id gehört nicht zum angegebenen Streamer (oder existiert nicht). -> HTTP 400/409."""


class ApiKeyConflictError(DbError, ValueError):
    """Namens-/Hash-Konflikt beim Anlegen oder Rotieren eines API-Keys. -> HTTP 409."""


class LeaseMismatchError(DbError):
    """F-10 Fencing: Der aufrufende Owner besitzt die Streamer-Lease nicht (mehr).

    Wird von `assert_streamer_lease` geworfen, wenn `streamers.lease_owner`
    fehlt oder von der übergebenen Owner-ID abweicht. Der zugehörige
    Schreibcommit wird dadurch in DERSELBEN Transaktion verhindert (Rollback),
    bevor eine einzige Zeile geschrieben wurde. Kein HTTP-Mapping: Der Fehler
    betrifft nur Ingest-Worker mit Lease-Owner; Aufrufe ohne Owner sind
    unguarded und werfen ihn nie.
    """
