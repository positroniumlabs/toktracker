"""Zentraler CSV-Sanitizer gegen Spreadsheet-Formel-Injection (Audit F-07).

CSV-Exporte (Geschenke, Battles, Chat) enthalten Werte, die teilweise von
externen TikTok-Nutzern kontrolliert werden (Nicknames, Gift-Namen, Chat-
Kommentare). Beim Öffnen in Excel/LibreOffice können Zellen, die mit ``=``,
``+``, ``-``, ``@`` oder einem Steuerzeichen beginnen, als Formel interpretiert
werden (DDE-/Exfiltrations-Szenarien).

``csv_safe()`` präfixiert solche Zellwerte mit einem Apostroph, sodass
Tabellenkalkulationen sie als Text behandeln. Der Helper ist bewusst klein und
frei von Seiteneffekten, damit ihn alle Exporte (``routers/exports.py`` und der
Chat-Export in ``app.py``) identisch anwenden können:

    writer.writerow([csv_safe(zelle) for zelle in zeile])

Regeln:
- ``None`` wird zu ``""`` (csv.writer würde es ohnehin leer schreiben).
- Nicht-String-Werte (int/float/Decimal/bool) bleiben unverändert – numerische
  Zellen werden von Tabellenkalkulationen als Zahl, nicht als Formel, gelesen.
- Strings, die mit ``=``, ``+``, ``-``, ``@``, Tab (``\\t``), CR (``\\r``) oder
  LF (``\\n``) beginnen, erhalten ein führendes Apostroph (``'``). Das gilt
  auch, wenn vor dem Formelzeichen noch Leerzeichen oder andere Whitespace-
  zeichen stehen (``"  =1+2"``).
- Mehrzeilige Werte bleiben erhalten; csv.writer quotet sie korrekt. Neben dem
  ersten Zeichen wird zusätzlich das erste Nicht-Whitespace-Zeichen geprüft.
"""

from __future__ import annotations

from typing import Any

# Zeichen, mit denen eine Zelle in Excel/LibreOffice als Formel oder
# Steueranweisung interpretiert werden kann (OWASP CSV-Injection-Präfixe).
FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")

# Präfix, der die Zelle als Text erzwingt.
TEXT_PREFIX = "'"


def csv_safe(value: Any) -> Any:
    """Gibt einen CSV-zell-sicheren Wert zurück (Formel-Injection entschärft).

    Beispiel: ``csv_safe("=1+2") == "'=1+2"``, ``csv_safe(42) == 42``,
    ``csv_safe(None) == ""``.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if value.startswith(FORMULA_PREFIXES) or value.lstrip().startswith(FORMULA_PREFIXES):
        return TEXT_PREFIX + value
    return value
