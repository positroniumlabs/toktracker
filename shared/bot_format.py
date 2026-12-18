"""
Einheitliche Textbausteine für Telegram-Nachrichten im Industrial-Stil
der TT-INTELLIGENCE-Oberfläche.

Telegram erlaubt kein CSS. „Design“ entsteht hier deshalb über:
- Mono-Eyebrows in ``<code>`` (// TT-INTELLIGENCE · 01 / TITEL)
- ausgerichtete Kennzahlen in ``<pre>``-Blöcken
- ``<blockquote>`` als linke Führungslinie
- Emojis als Kategorie-Icons in Menüs und Buttons
- farbige Status-Emojis (🟢 ⚪ 🟡 🔴 ✅ ⏳ 🚫) für maximale Sichtbarkeit

Verbindliche Nachrichten-Anatomie (gilt für ALLE Bot-Ausgaben):

    1. Eyebrow-Header   header(SEC_*, "TITEL")   → // TT-INTELLIGENCE · NN / TITEL
    2. Lead-Zeile       blockquote(...)          (optional, bei Alerts/Status)
    3. Kennzahlen       kv_table([...])          (monospace, mobil-tauglich)
    4. Entries          ▪-Zeilen / Rank-Zeilen
    5. Trennlinie       rule()                   (zwischen Blöcken)
    6. Footer           footer()                 (auf jeder eigenständigen Nachricht)

Kurznachrichten (Nutzungshinweise, Fehler, Bestätigungen) laufen über
``notice()`` bzw. ``usage()`` und folgen demselben Raster:
Eyebrow → Statuszeile (Glyphe + fett) → Body → Footer.

Die Abschnittsnummern (SEC_*) sind zentral hier definiert und spiegeln die
Bereiche des Hilfemenüs (/start, /help), damit jede Ausgabe eindeutig
zuordenbar bleibt. Neue Ausgaben müssen eine vorhandene SEC_* verwenden.
"""

import html
from datetime import datetime
from typing import Iterable, List, Optional, Sequence, Tuple

BRAND = "TT-INTELLIGENCE"
BRAND_SHORT = "TT-I"
RULE = "────────────────────────"
TELEGRAM_LIMIT = 4096

# Erlaubte Status-Glyphen
LIVE = "🟢 LIVE"
OFFLINE = "⚪ OFFLINE"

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

# Bereichs-Titel für den Eyebrow von Kurznachrichten (notice/usage)
AREA_ALERT = "🔔 ALERTS"
AREA_PUBLIC = "🌐 ÖFFENTLICH"
AREA_STATS = "📊 STATISTIK"
AREA_RADAR = "🎯 RADAR"
AREA_ADMIN = "🔐 VERWALTUNG"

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
    """Abschnitts-Eyebrow im Stil der Startseite."""
    return f"<code>// {BRAND} · {index:02d} / {esc(title).upper()}</code>"


def eyebrow(label: str) -> str:
    return f"<code>// {esc(label).upper()}</code>"


def rule() -> str:
    return RULE


def kv_table(rows: Iterable[Tuple[str, str]], width: int = 34) -> str:
    """
    Monospace-Tabelle für ausgerichtete Kennzahlen.

    ``rows`` enthält (Label, Wert)-Paare. Der Block bleibt bewusst schmal,
    damit er auf Mobilgeräten ohne horizontales Scrollen lesbar ist.
    """
    lines: List[str] = []
    for label, value in rows:
        lab = str(label).upper()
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
        return "🔴 ERROR"
    if value in ("connecting", "backoff", "polling", "polling_offline"):
        return f"🟡 {value.upper()}"
    if not value:
        return "⚪ UNKNOWN"
    return f"⚪ {value.upper()}"


def rank(index: int) -> str:
    return f"{index:02d}"


def footer(timestamp: Optional[datetime] = None) -> str:
    ts = timestamp or datetime.now()
    return f"<code>{BRAND_SHORT} · {ts.strftime('%d.%m.%Y %H:%M')}</code>"


def notice(section: int, area: str, kind: str, title: str, body: str = "") -> str:
    """
    Einheitliche Kurznachricht für Nutzungshinweise, Fehler und Bestätigungen.

    Aufbau (verbindliches Raster für alle Nicht-Listen-Ausgaben)::

        // TT-INTELLIGENCE · NN / BEREICH     Eyebrow via header(section, area)
        GLYPHE <b>TITEL</b>                   Statuszeile (Glyphe aus NOTICE_GLYPHS)
        Body                                   optional, mehrere Zeilen möglich
        TT-I · DD.MM.YYYY HH:MM               Footer

    ``kind`` ist einer der Schlüssel aus ``NOTICE_GLYPHS`` (info/ok/warn/error).
    ``body`` wird unverändert übernommen und muss vom Aufrufer bereits
    HTML-escaped übergeben werden (gleicher Vertrag wie bei den anderen
    Bausteinen: nur ``esc()``-geprüfte Nutzerdaten einsetzen).
    """
    glyph = NOTICE_GLYPHS.get(kind, "▪")
    lines = [header(section, area), f"{glyph} <b>{esc(title.upper())}</b>"]
    if body.strip():
        lines.append(body.strip("\n"))
    lines.append(footer())
    return "\n".join(lines)


def usage(section: int, area: str, rows: Sequence[str]) -> str:
    """
    Verwendungs-Hinweis im Einheitsstil (Info-Notice mit ▪-Aufzählung).

    ``rows`` enthält die Befehlszeilen bereits HTML-sicher, z.B.
    ``"<code>/allow &lt;id|@user&gt; [rolle]</code> — Nutzer freischalten"``.
    """
    body = "\n".join(f"▪ {row}" for row in rows)
    return notice(section, area, "info", "Verwendung", body)


def case_title(title: str) -> str:
    """Überschriften bleiben im industriellen Look uppercase."""
    return f"<b>{esc(title).upper()}</b>"


def bullet(label: str, value: str) -> str:
    return f"▪ {esc(label)}: <b>{value}</b>"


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
