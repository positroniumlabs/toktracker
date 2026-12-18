"""
Einheitliche Textbausteine für Telegram-Nachrichten im modernen, klaren UI-Stil
der TT-INTELLIGENCE-Oberfläche.

Telegram erlaubt kein CSS. Ein ruhiges, modernes Layout entsteht hier über:
- klare Überschriften (<b>TT-INTELLIGENCE</b> · <i>Bereich</i>)
- ``<blockquote>`` als dezente Hervorhebung
- ausgerichtete Kennzahlen in schmalen ``<pre>``-Blöcken
- runde Aufzählungszeichen (•) und Luft zwischen Abschnitten statt ASCII-Linien
- farbige Status-Indikatoren (🟢 ⚪ 🟡 🔴 ✅ ⏳ 🚫)
"""

import html
from datetime import datetime
from typing import Iterable, List, Optional, Sequence, Tuple

BRAND = "TT-INTELLIGENCE"
BRAND_SHORT = "TT-I"
RULE = ""
TELEGRAM_LIMIT = 4096

# Erlaubte Status-Glyphen
LIVE = "🟢 Live"
OFFLINE = "⚪ Offline"

# ---------------------------------------------------------------------------
# Abschnitts-Registry
#
# Jede Bot-Nachricht trägt im Eyebrow eine Abschnittsnummer (header(SEC_*, ...)).
# Die Nummern spiegeln die Bereiche des Hilfemenüs (/start, /help). Push-Nachrichten
# ohne Befehlskontext (Live-Alerts, Stream-URLs, System-Warnungen) laufen unter 00.
# ---------------------------------------------------------------------------
SEC_ALERT = 0    # 🔔 Ereignis-Pushs: Live-Alert, Stream-URLs, Speicher-Warnungen
SEC_PUBLIC = 1   # 🌐 Öffentlich: /live, /streamers, /gifts, /id, /app
SEC_STATS = 2    # 📊 Statistik: /overview, /chart, /report, /streamer, /status
SEC_RADAR = 3    # 🎯 Radar: /radar, /whales, /donor, /vip, /loyalty
SEC_ADMIN = 4    # 🔐 Verwaltung: /login, /collage, /add, /track, /stop, /alert,
                 #    /allow, /revoke, /users, /mode, /streamurl

# Bereichs-Titel für den Header von Kurznachrichten (notice/usage)
AREA_ALERT = "🔔 Alerts"
AREA_PUBLIC = "🌐 Öffentlich"
AREA_STATS = "📊 Statistik"
AREA_RADAR = "🎯 Radar"
AREA_ADMIN = "🔐 Verwaltung"

# Status-Glyphen für Kurznachrichten
NOTICE_GLYPHS = {
    "info": "ℹ️",
    "ok": "✅",
    "warn": "⚠️",
    "error": "⛔",
}


def esc(value: object) -> str:
    """HTML-Escaping für nutzergenerierte Werte."""
    return html.escape(str(value))


def handle(username: object) -> str:
    """Streamer-Handle als Inline-Code – konsistent zur Command-Darstellung."""
    clean = str(username or "").strip().lstrip("@")
    return f"<code>@{esc(clean)}</code>"


def header(index: int, title: str) -> str:
    """Moderner Nachrichten-Header mit Markenbezug und Bereichstitel."""
    return f"<b>{BRAND}</b> · <i>{esc(title)}</i>"


def eyebrow(label: str) -> str:
    return f"<b>{esc(label)}</b>"


def rule() -> str:
    return RULE


def kv_table(rows: Iterable[Tuple[str, str]], width: int = 28) -> str:
    """
    Monospace-Tabelle für ausgerichtete Kennzahlen.

    ``rows`` enthält (Label, Wert)-Paare. Der Block bleibt bewusst schmal,
    damit er auf Mobilgeräten ohne horizontales Scrollen lesbar ist.
    """
    lines: List[str] = []
    for label, value in rows:
        lab = str(label)
        val = str(value)
        gap = max(1, width - len(lab) - len(val))
        lines.append(f"{lab}{' ' * gap}{val}")
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def blockquote(body: str) -> str:
    return f"<blockquote>{body}</blockquote>"


def status(is_live: bool) -> str:
    return LIVE if is_live else OFFLINE


def worker_status(state: str) -> str:
    """Mappt Worker-Zustände auf gut sichtbare Status-Emojis."""
    value = (state or "").strip().lower()
    if value in ("live", "connected", "streaming"):
        return LIVE
    if value in ("error", "failed"):
        return "🔴 Error"
    if value in ("connecting", "backoff", "polling", "polling_offline"):
        return f"🟡 {value.capitalize()}"
    if not value:
        return "⚪ Unknown"
    return f"⚪ {value.capitalize()}"


def rank(index: int) -> str:
    return f"{index:02d}"


def footer(timestamp: Optional[datetime] = None) -> str:
    ts = timestamp or datetime.now()
    return f"<i>{BRAND} · {ts.strftime('%d.%m.%Y, %H:%M')}</i>"


def notice(section: int, area: str, kind: str, title: str, body: str = "") -> str:
    """
    Einheitliche Kurznachricht für Nutzungshinweise, Fehler und Bestätigungen.
    """
    glyph = NOTICE_GLYPHS.get(kind, "•")
    lines = [header(section, area), f"{glyph} <b>{esc(title)}</b>"]
    if body.strip():
        lines.append(body.strip("\n"))
    lines.append(footer())
    return "\n".join(lines)


def usage(section: int, area: str, rows: Sequence[str]) -> str:
    """
    Verwendungs-Hinweis im Einheitsstil.
    """
    body = "\n".join(f"• {row}" for row in rows)
    return notice(section, area, "info", "Verwendung", body)


def case_title(title: str) -> str:
    return f"<b>{esc(title)}</b>"


def bullet(label: str, value: str) -> str:
    return f"• {esc(label)}: <b>{value}</b>"


def chunk_message(text: str, limit: int = TELEGRAM_LIMIT) -> Sequence[str]:
    """
    Teilt lange Reports an Absatzgrenzen in Telegram-taugliche Häppchen.

    Einzelne Absätze, die selbst zu lang sind, werden zusätzlich an
    Zeilenumbrüchen getrennt. So bleibt HTML pro Nachricht intakt.
    """
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current.strip("\n"))
        current = ""

    for paragraph in text.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        flush()
        if len(paragraph) <= limit:
            current = paragraph
            continue
        # Sehr langer Einzelabsatz: zeilenweise aufteilen.
        for line in paragraph.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) <= limit:
                current = candidate
            else:
                flush()
                current = line
    flush()
    return chunks or [text[:limit]]
