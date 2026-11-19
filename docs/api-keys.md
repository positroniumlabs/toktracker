# Mehrere API-Keys

Die App unterstützt mehrere benannte API-Keys parallel. Ein Key wird wie bisher
über den Header `X-API-Key` (oder bei `ALLOW_API_KEY_QUERY=1` über
`?api_key=...`) übergeben.

## Format

```text
name:key,name2:key2,...
```

- Der Name ist optional. Fehlt er in einer Liste, werden `key-1`, `key-2`, …
  vergeben.
- Ein einzelner Key ohne Namen (Legacy) heißt intern `configured`; bestehende
  Analytics-Auswertungen bleiben damit unverändert.
- Namen werden auf `[A-Za-z0-9_-]` bereinigt und auf 32 Zeichen gekürzt.
- Keys dürfen kein Komma enthalten. Ein Doppelpunkt wird nur am ersten
  Vorkommen als Trenner interpretiert (der Rest ist der Key).
- Empfehlung: zufällige Hex-/Base64-Werte verwenden.

## Quellen und Vorrang

| Quelle | Beispiel | Vorrang |
| :--- | :--- | :--- |
| Env `TIKTOK_API_KEYS` | `bot:k1,monitor:k2` | 1 |
| Env `TIKTOK_API_KEY` (Legacy) | `k1` | 2 (nur wenn `TIKTOK_API_KEYS` leer ist) |
| Settings `api_keys` (DB) | `bot:k1,monitor:k2` | 3 (nur wenn beide Env-Quellen leer sind) |
| Settings `api_key` (DB, Legacy) | `k1` | 4 (nur wenn `api_keys` leer ist) |

Die Settings-Werte lassen sich über `POST /api/settings` (Recht
`settings.manage`) pflegen:

```json
{ "api_keys": "bot:neuer-key,monitor:anderer-key" }
```

Änderungen wirken ohne Neustart (Settings-Cache wird invalidiert).

## Rotation

1. Neuen Key ergänzen: `TIKTOK_API_KEYS=alter-key,neuer-key` bzw. in der DB.
2. Consumer auf den neuen Key umstellen.
3. Alten Key entfernen.

Alle Keys haben dieselben Rechte (intern `admin`); eine Rechte-Trennung pro Key
gibt es derzeit nicht.

## Analytics

`api_calls.api_key_name` zeigt den Namen des verwendeten Keys (z. B. `bot`,
`monitor`, `configured`). Ein übergebener, aber unbekannter Key erscheint als
`custom` (und wird mit 401 abgewiesen).

## Sicherheit

- Vergleich erfolgt pro Eintrag in konstanter Zeit (`hmac.compare_digest`),
  ohne frühen Abbruch.
- Query-Parameter-Keys werden in Analytics maskiert
  (`api_key=abc***`); in Logs sollten Keys generell nicht im Klartext stehen.
- `GET /api/settings` liefert die konfigurierten Werte im Klartext und ist
  daher nur für `settings.manage` erreichbar.
