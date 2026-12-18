"""
Stored-XSS-Regressionstests für static/dashboard.js.

TikTok-/API-kontrollierte Werte (display_name, username, room_id, last_error,
sender_nickname, sender_username, gift_name, gift_icon_url, Worker-Logs sowie
Battle-/Detail-Werte) dürfen nicht unescaped in innerHTML-Templates oder in
Inline-Event-Handler-JavaScript interpoliert werden. HTML-Kontexte werden mit
escapeHtml (static/common.js) abgesichert, Inline-JS-String-Kontexte über
data-*-Attribute plus addEventListener ersetzt.

Die FORBIDDEN_PATTERNS bilden die historischen unescaped Senken ab: Sie
schlagen auf dem Stand vor dem Fix fehl und müssen auf dem aktuellen Stand
leer bleiben.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import os
import re
import unittest

ROOT = os.environ.get("TOKTRACKER_PROJECT_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)
DASHBOARD = os.path.join(ROOT, "static", "dashboard.js")


def _read() -> str:
    with open(DASHBOARD, encoding="utf-8") as handle:
        return handle.read()


# Historische unescaped Senken (matchten den Stand vor dem Fix).
FORBIDDEN_PATTERNS = {
    "Streamer-Tabelle: display_name/username unescaped im Detail-Link": re.compile(
        r"\$\{s\.display_name \|\| s\.username\}</a>"
    ),
    "Streamer-Tabelle/Simulator: username unescaped nach >@": re.compile(
        r">@\$\{s\.username\}"
    ),
    "Streamer-Tabelle: room_id unescaped": re.compile(r"Room \$\{s\.room_id\}"),
    "Streamer-Tabelle: last_error unescaped": re.compile(r"\$\{s\.last_error\}"),
    "Streamer-Tabelle: monitor_status unescaped": re.compile(r"\$\{s\.monitor_status"),
    "Streamer-Tabelle: top_gift.gift_name unescaped": re.compile(
        r"\$\{s\.top_gift\.gift_name\}"
    ),
    "Streamer-Tabelle: top_gifter.sender_username unescaped": re.compile(
        r"@\$\{s\.top_gifter\.sender_username\}"
    ),
    "Streamer-Tabelle: username in Inline-Handler-JS (deleteStreamer)": re.compile(
        r"onclick=\"deleteStreamer\(\$\{s\.id\}, "
    ),
    "Gift-Log: created_at unescaped": re.compile(r"const ts = \(g\.created_at"),
    "Gift-Log: streamer_username unescaped": re.compile(r"@\$\{g\.streamer_username\}"),
    "Gift-Log: sender_nickname/sender_username unescaped": re.compile(
        r"\$\{g\.sender_nickname \|\| g\.sender_username\}"
    ),
    "Gift-Log: sender_username in Klammern unescaped": re.compile(
        r"\(@\$\{g\.sender_username\}\)"
    ),
    "Gift-Log: gift_name unescaped": re.compile(
        r"\$\{g\.repeat_count\}x</strong> \$\{g\.gift_name\}"
    ),
    "Gift-Log: source unescaped": re.compile(r"\$\{g\.source\}</td>"),
    "Telegram-User: ident/role in Inline-Handler-JS (updateTgUser)": re.compile(
        r"on(?:click|change)=\"updateTgUser\('"
    ),
    "Telegram-User: Inline-Handler-JS (deleteTgUser)": re.compile(
        r"onclick=\"deleteTgUser\("
    ),
    "Telegram-User: note unescaped": re.compile(r"\$\{u\.note \|\| \"-\"\}"),
    "Telegram-User: username unescaped": re.compile(r"@\$\{u\.username\}"),
    "Telegram-User: first_name unescaped": re.compile(r"\(\$\{u\.first_name\}\)"),
    "Service-Logs: Worker-/Bot-Logzeilen unescaped in innerHTML": re.compile(
        r"slice\(0, 45\)\.join\(\"<br/>\"\)"
    ),
    "Worker-Health: last_disconnect_reason unescaped": re.compile(
        r"parts\.push\(String\(diag\.last_disconnect_reason\)\)"
    ),
    "Detail/Analytics: gift_name unescaped in <strong>": re.compile(
        r"<strong>\$\{g\.gift_name\}</strong>"
    ),
    "Streamer-Detail: sender_username unescaped": re.compile(
        r"@\$\{tg\.sender_username\}"
    ),
    "Streamer-Detail: Session-Status unescaped": re.compile(
        r"\[\$\{ss\.status\.toUpperCase\(\)\}\]"
    ),
    "Streamer-Detail: Session-Start unescaped": re.compile(r"Start: \$\{ss\.started_at\}"),
    "Analytics-Banner: display_name unescaped": re.compile(
        r"fokussiert auf: <strong>\$\{s\.display_name"
    ),
    "Analytics-Banner: room_id unescaped": re.compile(r"Raum-ID: \$\{s\.room_id"),
    "Analytics-Tabellen: sender_username unescaped": re.compile(
        r"<strong>@\$\{g\.sender_username\}</strong>"
    ),
    "Analytics-Tabellen: sender_nickname unescaped": re.compile(
        r"\$\{g\.sender_nickname\}</div>"
    ),
    "Analytics-Tabellen: streamer_display_name unescaped": re.compile(
        r"<strong>\$\{ss\.streamer_display_name\}</strong>"
    ),
    "Analytics-Tabellen: streamer_username unescaped": re.compile(
        r"@\$\{ss\.streamer_username\}"
    ),
    "Analytics-Tabellen: started_at unescaped": re.compile(
        r'\$\{\(ss\.started_at \|\| ""\)\.replace'
    ),
    "Battles: Avatar-src ohne escapeHtml (generisch)": re.compile(
        r"src=\"\$\{(?![^\"]*escapeHtml)[^}]*\}"
    ),
    "Battles: gift_icon_url unescaped in img-src": re.compile(
        r"src=\"\$\{g\.gift_icon_url\}\""
    ),
    "Battles: battle_mode unescaped in Klassenname": re.compile(r"mode-\$\{bMode\}"),
    "Battles-Feed: matchDate unescaped": re.compile(
        r"· \$\{matchDate\} · \$\{durStr\}</span>"
    ),
    "Battle-Modal: matchDate unescaped": re.compile(r"stylized-time\">\$\{matchDate\}"),
    "Inline-Handler mit JS-String-Interpolation ('${...})": re.compile(
        r"on(?:click|change)=\"[^\"]*'\$\{"
    ),
}

# Absicherungen, die nach dem Fix vorhanden sein müssen.
REQUIRED_PATTERNS = {
    "Delete-Streamer-Button nutzt data-*-Attribute": re.compile(
        r"data-delete-streamer-id=\""
    ),
    "Telegram-User-Aktionen nutzen data-*-Attribute": re.compile(r"data-tg-ident=\""),
    "Service-Logs escapen jede Zeile": re.compile(r"map\(\(line\) => escapeHtml\(line\)\)"),
    "Worker-Health escaped last_disconnect_reason": re.compile(
        r"escapeHtml\(String\(diag\.last_disconnect_reason\)\)"
    ),
    "Gift-Log escaped created_at": re.compile(
        r"const ts = escapeHtml\(\(g\.created_at"
    ),
}


def _line_number(source: str, position: int) -> int:
    return source.count("\n", 0, position) + 1


class TestDashboardStoredXss(unittest.TestCase):
    def test_no_unescaped_stored_xss_sinks(self):
        source = _read()
        offenders = []
        for label, pattern in FORBIDDEN_PATTERNS.items():
            for match in pattern.finditer(source):
                offenders.append(
                    f"{label} (Zeile {_line_number(source, match.start())})"
                )
        self.assertEqual(
            offenders,
            [],
            "Unescapte Stored-XSS-Senken in static/dashboard.js: "
            + "; ".join(offenders),
        )

    def test_safe_replacements_are_present(self):
        source = _read()
        missing = [
            label for label, pattern in REQUIRED_PATTERNS.items() if not pattern.search(source)
        ]
        self.assertEqual(
            missing,
            [],
            "Fehlende XSS-Absicherungen in static/dashboard.js: " + ", ".join(missing),
        )

    def test_escapeHtml_is_not_redefined(self):
        # escapeHtml kommt aus static/common.js und darf nicht lokal überschrieben
        # werden (deckungsgleich mit tests/test_frontend_assets.py).
        source = _read()
        self.assertIsNone(re.search(r"function\s+escapeHtml\s*\(", source))


if __name__ == "__main__":
    unittest.main()
