# Benannte und scoped API-Keys

API-Keys werden über den Header `X-API-Key` übergeben. `?api_key=...` ist nur bei
`ALLOW_API_KEY_QUERY=1` aktiv und wegen Logs/Historie/Referrern nicht der Standard.

## Quellen und Kompatibilität

| Quelle | Format | Rechte | Verwaltung |
| :--- | :--- | :--- | :--- |
| Env `TIKTOK_API_KEYS` | `name:key,name2:key2` | Legacy-Vollzugriff | schreibgeschützt |
| Env `TIKTOK_API_KEY` | einzelnes Secret | Legacy-Vollzugriff | schreibgeschützt |
| Tabelle `api_keys` | SHA-256-Hash + Hint + Scopes | voll oder exakt die gespeicherten Scopes | über `/access` und `/api/api-keys` |
| Settings `api_keys` / `api_key` | historische Klartext-Liste bzw. Einzelkey | Legacy-Vollzugriff | Dual-Read; beim Scopings/Rotieren Migration in die Tabelle |

`TIKTOK_API_KEYS` bestimmt innerhalb der Env-Konfiguration den primären
Service-Key; ein davon verschiedenes `TIKTOK_API_KEY` bleibt zusätzlich gültig.
Env-, Tabellen- und Legacy-DB-Keys werden kombiniert und identische Secrets
dedupliziert. Die Auflösung priorisiert Env vor Tabelle vor Legacy-Settings.
Bestehende Keys verlieren durch die Scope-Funktion keine Rechte.

Namen verwenden `[A-Za-z0-9_-]`, maximal 32 Zeichen. Ein Doppelpunkt trennt in
Legacy-Listen nur beim ersten Vorkommen; Secrets dürfen weitere Doppelpunkte,
aber kein Komma enthalten. Der einzelne Settings-Key heißt `configured`; bei
einer Namenskollision mit einem Env-Key oder einem zweiten Legacy-Eintrag ist
die Verwaltung fail-closed read-only beziehungsweise mit HTTP 409 gesperrt,
damit niemals der falsche Key rotiert oder gelöscht wird.

## Scope-Semantik

- `scopes = null` beziehungsweise in der DB ein leerer String: **Legacy-Vollzugriff**
  wie bisher (`role=admin`, alle Capabilities).
- Ein explizit nicht-leeres Array: Der Key besitzt **genau diese Capabilities**,
  nicht zusätzlich die Rechte einer Rolle.
- Vergebenbar sind bekannte Web-Capabilities aus `shared/permissions.py`.
  `bot.*`-Capabilities sind für HTTP-API-Keys nicht zulässig; eine leere Liste,
  unbekannte Namen und Bot-Scopes werden mit HTTP 400 abgelehnt.
- Kritische Scopes (`users.manage`, `settings.manage`, `system.manage`,
  `api_keys.manage`) und Vollzugriff dürfen nur von Administratoren beziehungsweise
  ungescopten Legacy-Keys vergeben werden.
- Ein scoped Key mit `api_keys.manage` kann nur nicht-kritische Scopes verwalten,
  die er selbst besitzt. Er kann insbesondere keinen Vollzugriffs-Key erzeugen,
  keinen kritischen Key rotieren oder löschen und sich keine fehlenden Rechte geben.

Die Durchsetzung erfolgt zentral in `resolve_access_payload()` und
`session_permissions()`: Ein scoped Payload trägt `auth_type=api_key` und einen
serverseitigen `permissions_override`. Session-Payloads können diesen Override
nicht injizieren. Der Access Gate authentifiziert weiterhin nur den Key; die
jeweilige Endpoint-Capability wird anschließend mit 403 abgelehnt, wenn sie fehlt.

## Verwaltung

Unter **`/access` → API-Keys** lassen sich Keys mit Scope-Auswahl anlegen,
rotieren, in ihren Scopes ändern und löschen. Das Secret wird nur beim Anlegen
und Rotieren einmal angezeigt. Neue verwaltete Keys werden ausschließlich als
SHA-256-Hash mit kurzem Wiedererkennungs-Hint gespeichert.

API-Endpunkte (jeweils auch mit `/api/v1`-Alias, Schutz: `api_keys.manage`):

```text
GET    /api/api-keys
POST   /api/api-keys                         {"name":"monitor","scopes":["analytics.view","public.view"]}
PUT    /api/api-keys/{name}                  Secret rotieren, Scopes bleiben erhalten
PUT    /api/api-keys/{name}/scopes           {"scopes":["system.view"]}
DELETE /api/api-keys/{name}
```

Für `PUT .../scopes` bedeutet `{"scopes":null}` ausdrücklich die Rückkehr zum
Legacy-Vollzugriff und ist entsprechend admin-kritisch. Beim Scopings oder
Rotieren eines historischen Settings-Keys wird er in die Hash-Tabelle überführt;
sein bestehendes Secret bleibt beim reinen Scope-Wechsel unverändert.

`GET /api/auth/me` meldet `api_key_name`, `api_key_source`, `api_key_scopes`,
die effektiven `permissions`, `role` und `is_admin`. Bei scoped Keys ist
`is_admin=false` und `role=viewer`; die tatsächlich gewährten Rechte stehen
explizit in `permissions`.

## Rotation

1. Neuen Key mit den benötigten Scopes anlegen.
2. Consumer auf den neuen Key umstellen und Allow/Deny testen.
3. Alten Key löschen. Änderungen werden über den Settings-Changed-Bus an andere
   Worker gemeldet; die Auth liest den Key-Stand nicht aus einem langlebigen
   Prozess-Cache.

## Analytics und Sicherheit

- `api_calls.api_key_name` enthält weiterhin den Key-Namen (`configured` für den
  einzelnen Legacy-Env-Key). Unbekannte Keys erscheinen als `custom` und werden
  mit 401 abgelehnt.
- Klartext- und Hash-Einträge werden ohne frühen Schleifenabbruch mit
  `hmac.compare_digest` verglichen. Bei Hash-Einträgen wird das präsentierte
  Secret einmal mit SHA-256 gehasht.
- Query-Parameter mit Schlüsseln, Tokens, Codes oder Telegram-Auth-Daten werden
  in Analytics maskiert; Auth-Pfade werden nicht protokolliert und neue
  API-Analytics speichern keine rohen Client-IPs mehr.
- `GET /api/settings` enthält keine API-Key-Verwaltung mehr. Key-Mutationen sind
  ausschließlich über die oben genannten Endpunkte mit `api_keys.manage` möglich.
