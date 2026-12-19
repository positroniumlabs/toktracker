# Coverage-Baseline

Stand: 2026-12-05, nach dem Branch-Überholbau (Auth-/Async-Härtung in `app.py`,
Bot-Korrektheits-Fixes, Loyalty-Snapshots, atomare Alerts-Upserts) inklusive
der neuen Router `routers/alerts.py` und `routers/api_keys.py` sowie
`shared/db/alerts.py`.

> **Historische Baseline, keine aktuelle Coverage-Messung:** Die Prozentwerte
> beziehen sich ausschließlich auf den Stand 2026-12-05. Beim Audit-Fix am
> 2026-12-19 wurden zahlreiche Regressionstests ergänzt (finale Suite: 875
> passed, 4 skipped, 550 Subtests), aber keine neue Coverage-Prozentmessung
> durchgeführt. Die Zahlen unten dürfen nicht als aktuelle Abdeckung des
> erweiterten Working Tree gelesen werden.

## Aufruf

```bash
pip install -r requirements-dev.txt
pytest --cov=shared --cov=app --cov=routers \
       --cov=telegram_service --cov=tiktok_service --cov-report=term
```

`pytest-cov` ist seit diesem Stand Teil von `requirements-dev.txt`. Coverage ist
**kein CI-Gate**: Die Zahlen dienen als Entscheidungshilfe, wo Tests fehlen.

## Kennzahlen

| Modul | Statements | Coverage | Einordnung |
| :--- | ---: | ---: | :--- |
| `shared/db/alerts.py` | 33 | 100 % | Atomares Upsert inklusive getestet |
| `routers/alerts.py` | 35 | 100 % | komplett |
| `routers/api_keys.py` | 105 | 91 % | Schreib-Lock-/Mask-Pfade getestet |
| `shared/permissions.py` | 133 | 84 % | Matrix + Overrides getestet |
| `shared/api_deps.py` | 67 | 94 % | Session-Revocation-Refresh getestet |
| `shared/auth_store.py` | 251 | 56 % | Stand 2026-12-05: OTP-Zählpfade getestet (OTP-/Telegram-Web-Login inzwischen entfernt), Rest-Handler offen |
| `shared/db/analytics.py` | 587 | 87 % | Kernaggregate + Rollup-Gate getestet |
| `shared/db/schema.py` | 175 | 84 % | DDL über Test-Bootstrap mit drin |
| `shared/db/_base.py` | 158 | 77 % | Cutoff-/Paramstyle-Pfade getestet |
| `app.py` | 1251 | 57 % | Legacy-Shell, sinkt mit jedem Router |
| `routers/exports.py` | 75 | 85 % | CSV-Limits/-Header getestet |
| `routers/access.py` | 81 | 78 % | Rechte-Endpunkte getestet |
| `routers/system.py` | 39 | 64 % | Demo-Endpunkte ungetestet |
| `routers/revenue.py` | 43 | 44 % | Zuordnung/Bearbeitung ungetestet |
| `shared/db/battles.py` | 283 | 43 % | Detail-/Timeline-Abfragen offen |
| `shared/db/donors.py` | 386 | 25 % | CRM, Whale-Alerts, Loyalty-Compute offen |
| `shared/db/chat.py` | 229 | 19 % | Chat-Intelligence-Abfragen |
| `telegram_service.py` | 1998 | 25 % | **größte Lücke** |
| `tiktok_service.py` | 1641 | 33 % | **zweitgrößte Lücke** |
| **Gesamt** | **11351** | **58 %** | |

Die Vermutung aus der Codebasis-Prüfung bestätigt sich: Die beiden
Monolith-Dateien mit dem meisten Code haben die niedrigste Abdeckung.

## Nächste sinnvolle Testziele

1. **`telegram_service.py` – Formatierung & Befehle** (rein, ohne Netzwerk):
   `bot_format`-Ausgaben, Report-Formatter, Berechtigungs-Auflösung pro Befehl.
   Die Handler sind über `BOT_COMMAND_PERMISSIONS` bereits strukturell geprüft;
   fehlt nur die Ausgabe-/Randfall-Abdeckung.
2. **`tiktok_service.py` – Streak-Aggregation**: `on_gift`/`_streak_watchdog_loop`
   mit Fake-Events, ohne echte WebSocket-Verbindung.
3. **`routers/revenue.py` + `routers/system.py`**: ein Test je Endpunkt
   (Zuordnung, ungültige IDs, Demo-Seed/-Clear).
4. **`shared/db/_base.py`**: MySQL-Pool mit gestubbtem `pymysql`, damit
   Timeout-/Reconnect-Pfade nicht nur in Produktion laufen.
5. **`shared/db/_base.py`**: Verbindungsaufbau/Paramstyle-Bindung als Unit-Test.

Nicht sinnvoll ist es, die Coverage-Zahl um ihrer selbst willen zu heben:
Die 58 % enthalten viele Admin-/Legacy-Pfade, die nur mit erhöhtem
Fixture-Aufwand erreichbar wären.
