# Extensives Audit – TT-INTELLIGENCE / TokTracker

**Stand:** 19. Dezember 2026  
**Auditierter Stand:** Branch `stream`, HEAD `f9c381c`  
**Art des Audits:** Read-only Code-, Architektur- und Konfigurationsreview mit statischen Prüfungen und isolierten, synthetischen Reproduktionen **(historischer Ausgangsstand)**  
**Wichtig:** Dieser Bericht enthält keine Secrets und keine personenbezogenen Rohdaten aus dem Produktivbestand. Während der Audit-Phase wurden keine Anwendungsdateien verändert, kein Commit erstellt und kein Deployment durchgeführt. Die anschließende Umsetzung am selben Tag ist separat in **Abschnitt 11** dokumentiert.

> **Lesehinweis – Implementierungsnachtrag vom 19. Dezember 2026:** Die Abschnitte 1–10 bewahren den ursprünglichen Befundstand bei HEAD `f9c381c` einschließlich der damaligen Empfehlungen und Positivfeststellungen. Sie beschreiben nicht mehr durchgehend den aktuellen Working Tree. Der damalige Umsetzungs-, Test- und Migrationsstand steht in [Abschnitt 11](#11-implementierungsnachtrag--umsetzung-und-verifikation); der finale produktive Stand ist im [Endbericht](./ENDBERICHT.md) dokumentiert.

> **Finaler Produktivstand:** Die zwischenzeitlichen Aussagen zu noch ausstehendem Deployment und produktiven Migrationen sind durch den [Endbericht](./ENDBERICHT.md) überholt. Dort sind die tatsächlich angewendeten Migrationen, Deployment-Vorfälle, Backups und die abschließende produktive Verifikation dokumentiert.

---

## 1. Management Summary

Die Anwendung besitzt eine vergleichsweise starke Authentifizierungs- und Session-Basis: parametrisierte Datenbankzugriffe, Argon2id, HMAC-Sessions, Telegram-Replay-Schutz, Rollen- und Rechte-Overrides, Session-Epochen, Rate-Limits und ein fail-closed Access Gate sind vorhanden und teilweise gut getestet.

Der Stand ist trotzdem **nicht als audit-clean zu bewerten**. Die schwerwiegendsten Probleme liegen in vier Bereichen:

1. **Berechtigungseskalation im Telegram-Bot:** Ein delegierter Nicht-Admin mit `bot.users.manage` kann sich über `/allow` selbst die Rolle `admin` geben. Das wurde mit dem echten Handler und einer isolierten MariaDB reproduziert.
2. **Finanzielle Datenintegrität:** Der Gift-Dedup-Fallback ist zeitabhängig, Battles besitzen keine datenbankseitige Eindeutigkeit, und Raw-/Rollup-Pfade liefern für 7d/30d nachweislich unterschiedliche Werte.
3. **Datenschutz und Ausgabesicherheit:** Öffentliche Battle-Antworten umgehen die Spender-Maskierung bei MVP-Feldern; das Spender-Radar enthält inline-JavaScript-XSS-Senken; CSV-Exporte übernehmen Formelzellen ungefiltert.
4. **Betriebliche Resilienz:** Redis-RPC/PubSub, Live-Alerts, Ingest-Failover und die Tiklive-Bridge haben Fehlerpfade, die zu verlorenen Alerts, blockierten Logins, Doppel-Workern oder unnötiger Angriffsfläche führen können.

### Höchste Prioritäten

| Priorität | Befund | Nachweis | Hauptauswirkung |
| :--- | :--- | :--- | :--- |
| P0 | Bot-`/allow`/`/revoke` ohne Hierarchie- und Selbstschutz | **Reproduziert** | Volle Admin-Übernahme bzw. Sperrung von Admins durch ein delegiertes Bot-Recht |
| P0 | Zeitabhängiger Gift-Dedup-Fallback | **Reproduziert** | Doppelte oder fälschlich verworfene Geschenke und damit falsche Einnahmen |
| P0 | Unterschiedliche 7d/30d-Semantik in Raw- und Rollup-Pfaden | **Reproduziert** | Widersprüchliche Dashboard-, Analytics- und Finanzwerte |
| P0 | Fehlender Unique-Constraint für Battles | **Reproduziert + Codepfad** | Doppelte Battle-Zeilen und doppelte Summen/Winrates |
| P1 | MVP-/Spenderdaten in öffentlichen Battle-APIs | **Reproduziert** | Umgehung von `public_show_donors=0` |
| P1 | XSS-Senken im Spender-Radar und CSV-Formel-Injection | **Reproduziert** | Session-Angriffe bzw. Formel-Ausführung beim Öffnen des Exports |
| P1 | Failover-, RPC- und Alert-Verlustpfade | **Codebestätigt, teils konfigurationsabhängig** | Verlorene Events, blockierte Login-Challenges, Doppel-Worker |

**Empfehlung:** Vor einer weiteren produktiven Verwendung sollten mindestens die P0-Befunde und der öffentliche Privacy-Pfad behoben und mit Regressionstests abgesichert werden. Die vorhandenen 630 Tests sind eine gute Basis, decken diese Pfade aber nicht ab.

---

## 2. Scope, Methodik und Beweisführung

### Geprüfte Bereiche

- FastAPI-App, Router, Auth-/Session-/API-Key-Pfade und Access Gate
- Telegram-Bot, Rechte-Matrix, Login-Challenges und Live-Alerts
- MariaDB-Schema, Migrationspfade, Rollups, Revenue-Berechnung und Connection-Pool
- TikTokLive-Ingest, Streak-/Gift-Dedup, Leases, Scheduler und Redis-Bus
- Tiklive-Node-Bridge, Docker-/Compose-Deployment und CI
- Jinja2-Templates, Vanilla-JS-Frontend, CSV-Exporte und Security-Header
- Vorhandene Tests und dokumentierte Coverage-Baseline

Vier parallele Review-Stränge wurden für Auth, Daten, Laufzeit und Frontend ausgeführt und ihre Ergebnisse gegen den Code gegengeprüft. Der Datenstrang führte zusätzlich **ausschließlich lesende Aggregatabfragen** gegen die vorhandene MariaDB aus; es gab keine Schreibzugriffe auf Bestandsdaten. Alle als **reproduziert** bezeichneten Fehlerbilder wurden separat mit synthetischen Daten in wegwerfbaren Testdatenbanken, ASGI-Tests oder Node-Nachbildungen nachgewiesen.

### Beweislabels

| Label | Bedeutung |
| :--- | :--- |
| **R – reproduziert** | Mit synthetischem Input, isolierter Test-DB, ASGI oder einer lokalen Handler-/Parser-Ausführung nachvollzogen |
| **C – codebestätigt** | Der fehlerhafte oder riskante Pfad ist im Code eindeutig sichtbar, aber nicht live ausgenutzt worden |
| **K – konfigurationsabhängig** | Die Auswirkung hängt von Proxy, Access Gate, Feature-Flag oder Deployment ab |
| **O – offen** | Laufzeithäufigkeit oder tatsächliche Ausnutzbarkeit muss noch in einer Integrationsumgebung geprüft werden |

### Einschränkungen

- Es wurden keine echten TikTok-/Telegram-Angriffe, keine produktiven Schreibzugriffe und keine Destructive-Tests durchgeführt.
- Multi-Instance-Failover, echte Proxy-Ketten, Browser-Verhalten und Backup-Restores wurden nicht gegen ein produktives System getestet.
- Die Häufigkeit des Gift-Fallbacks ohne `group_id`/`msg_id` und die tatsächliche Feldbelegung beider TikTok-Transporte sind aus dem Repository allein nicht bestimmbar.
- Die lokale Mypy-Version war 1.20.2; das Projekt pinnt in `requirements-dev.txt` abweichend 2.4.1. Das Mypy-Ergebnis ist deshalb ein lokaler Check, nicht exakt der CI-Lauf.
- Die dokumentierte Coverage von 58 % ist ein Stand vom 05.12.2026 und wurde nicht frisch gemessen.

### Aktuelle Konfigurationsmetadaten

Ohne Geheimnisse auszugeben, wurde die vorhandene Laufzeitkonfiguration metadatenbasiert geprüft:

- `SESSION_SECRET` ist explizit gesetzt, Quelle `env`, Länge 64 Zeichen.
- `ACCESS_GATE=whitelist`.
- `MINIAPP_ENABLED=0`.
- `TRUST_PROXY_HEADERS=1`.
- `API_ANALYTICS_ENABLED=1`.
- `LANDING_PAGE_ENABLED=1`.

Dadurch sind das deterministische Session-Secret-Fallback und die Mini-App-Token-Speicherung **konfigurationsabhängige Risiken**, nicht als aktive Kompromittierung der geprüften Instanz zu lesen.

---

## 3. Ausgeführte Prüfungen und Ergebnisse

| Prüfung | Ergebnis | Einordnung |
| :--- | :--- | :--- |
| `ruff check . --no-cache` | **Bestanden**, keine Befunde | Ruff 0.17.5 |
| `mypy --cache-dir=/tmp/toktracker-audit-mypy-cache` | **Bestanden**, 34 Dateien ohne Fehler | Lokale Version weicht vom Pin ab, siehe Einschränkungen |
| `node --check static/*.js` | **Bestanden**, 11 Dateien | Nur Syntax, keine XSS-/Logikprüfung |
| `docker compose ... config -q` mit Dummy-Werten | **Bestanden**, Exit 0 | Keine Container neu gestartet |
| `./run_tests.sh` | **629/630 bestanden**, 1 Failure, 125,017 s | Failure im Reconnect-/Rate-Limit-Test, siehe unten |
| Wiederholung mit isoliertem Transport | **630/630 bestanden**, 130,382 s | `TIKTOK_TRANSPORT_MODE=tiktoklive`, leere Bridge-URL |
| Gezielter Reconnect-Test | **3/3 bestanden** mit Transport-Isolierung; **3/3 fehlgeschlagen** ohne sie | Umgebungsabhängiger Test, nicht als produktiver Rate-Limit-Defekt bewiesen |
| Tiklive `npm run build` in temporärer Kopie | **Bestanden** | Lokal mit Node 26; CI prüft diesen Build derzeit nicht |
| Synthetische Security-/Datenreproduktionen | **Mehrere Befunde bestätigt** | Details in den folgenden Findings |

### Erklärung des einen Test-Failures

`tests/test_tiktok_resilience.py:291-310` patcht die Sign-API-Keys, aber nicht den in der Container-Umgebung aktiven Hybrid-/Tiklive-Transport. Dadurch läuft der Test nicht zuverlässig in den erwarteten gemockten TikTokLive-Pfad und erreicht den Zustand `sign_rate_limited` nicht innerhalb des Zeitlimits. Mit explizit isoliertem Transport besteht derselbe Test drei von drei Wiederholungen; die komplette Suite besteht dann 630/630. Das ist ein **Testisolationsproblem**, das in CI und lokalen Läufen ebenfalls zu roten Builds führen kann. Es beweist keinen produktiven Rate-Limit-Fehler.

---

## 4. Priorisierte Befunde

## F-01 – Kritisch: Telegram-Rechteverwaltung erlaubt Selbst-Eskalation zum Admin

**Labels:** R, C  
**Betroffene Stellen:**

- `telegram_service.py:5109-5161` – `_cmd_allow_user`
- `telegram_service.py:5176-5218` – `_cmd_revoke_user`
- `shared/db/users.py:239-340` – `upsert_telegram_user_permission`
- `routers/access.py:70-106` – vorhandene Web-Guards und `_CRITICAL_PERMISSIONS`

### Befund

Der Bot prüft bei `/allow` und `/revoke` nur `PERM_BOT_USERS_MANAGE`. Danach wird die übergebene Ziel-ID bzw. der Benutzername ohne Prüfung von Aktor, Zielrolle oder Selbstbezug an `upsert_telegram_user_permission` weitergereicht. `/allow` akzeptiert ausdrücklich `admin` als Zielrolle; `/revoke` kann `is_allowed=-1` auf beliebige Konten setzen.

Die Web-API enthält dagegen in `routers/access.py` genau die fehlenden Kontrollen: Selbständerungsverbot, `_assert_can_manage_target` und `_assert_can_grant_role`. Diese Guards werden im Bot nicht wiederverwendet. Außerdem gehören `bot.*`-Rechte nicht zu `_CRITICAL_PERMISSIONS`, obwohl sie sicherheitskritische Bot-Funktionen freischalten.

### Reproduktion

In einer isolierten Testdatenbank wurde ein synthetischer Moderator angelegt. Der echte `_cmd_allow_user`-Handler wurde mit einem gemockten positiven `_authorize` und dem Argument `/allow <eigene_id> admin` aufgerufen; die Datenbankfunktion selbst war echt:

```text
vorher: role=moderator, is_allowed=1
nachher: role=admin,     is_allowed=1
```

Der Mock isoliert bewusst die fehlende fachliche Prüfung im Handler; es wurde keine echte Telegram-Nachricht versendet.

### Auswirkung

Ein Admin kann `bot.users.manage` an einen Moderator oder eine andere Person delegieren. Diese Person kann sich anschließend selbst `admin` geben und nach einem erneuten Login die volle Web-/Bot-Administration übernehmen. Alternativ können Admin-Konten gesperrt werden. Das ist eine vollständige Privilege-Escalation, kein bloßes UI-Problem.

### Empfehlung

1. Eine gemeinsame Policy-Funktion für Web und Bot verwenden: Aktorrolle, Zielrolle, Selbstbezug und kritische Rechte zentral prüfen.
2. `bot.users.manage`, `bot.settings.manage` und vergleichbare kritische Bot-Rechte in die Kritische-Rechte-Behandlung aufnehmen.
3. `/revoke` ebenfalls gegen Selbstsperrung und das Sperren höherprivilegierter Konten absichern.
4. Regressionstests für Selbst-Grant, Grant `admin` durch Moderator, Admin-Revoke und delegierte `bot.*`-Rechte ergänzen. Der vorhandene AST-Test `tests/test_bot_permissions.py` prüft nur die Capability-Zuordnung und reicht nicht aus.

---

## F-02 – Hoch: Gift-Dedup-Fallback enthält die Wanduhrzeit

**Labels:** R, O für die praktische Häufigkeit  
**Betroffene Stelle:** `tiktok_service.py:2859-2919`, insbesondere `:2914-2918`

### Befund

Wenn weder eine verwertbare `group_id` noch eine `msg_id` vorhanden ist, lautet der Fallback sinngemäß:

```python
raw_uid = f"tt:{streamer_id}:{sender_username}:{gift_id}:{repeat_count}:{int(time.time())}"
```

Die Datenbank-Deduplizierung über `event_uid UNIQUE` kann nur gleiche UIDs erkennen. Die Sekundenkomponente macht die UID bei ansonsten identischen Events instabil.

### Reproduktion

Dasselbe synthetische Gift-Event wurde zweimal mit identischen Feldern, aber mit `time.time()` auf zwei aufeinanderfolgende Sekunden gesetzt, verarbeitet:

```text
same_payload_same_uid = false
```

### Auswirkung

- **Doppelbuchung:** Eine Wiederzustellung nach Reconnect, Transportwechsel oder Split-Brain in einer anderen Sekunde erzeugt eine neue UID und kann Einnahmen doppelt speichern.
- **False-Dedup:** Zwei wirklich verschiedene Gifts desselben Senders mit gleicher Gift-ID und `repeat_count` in derselben Sekunde können kollidieren und fälschlich verworfen werden.

Die DB-seitige Deduplizierung selbst ist transaktional und positiv zu bewerten; das Problem liegt in der UID-Genese vor der Datenbank.

### Empfehlung

Eine deterministische Event-Identität aus stabilen Transportfeldern ableiten und zusätzlich ein kurzes, explizit definiertes Zeitfenster für semantisch identische Events vorsehen. Dabei Kollisionen echter Events vermeiden, nicht lediglich den Zeitstempel streichen. Tests müssen den Fallback mit Fake-Clock, Reconnect-Wiederzustellung und zwei echten Events in derselben Sekunde abdecken. `tests/test_gift_dedup.py` prüft derzeit vor allem bereits identische UIDs auf DB-Ebene.

---

## F-03 – Hoch: 7d/30d-Rollups und Rohdaten verwenden unterschiedliche Perioden

**Labels:** R, C  
**Betroffene Stellen:**

- `shared/db/analytics.py:262-294` – Overview-Cutoff und `gift_daily`
- `shared/db/analytics.py:770-802` – Analytics-Cutoff und `gift_hourly`
- `shared/db/analytics.py:827-844` – Unique-Gifters aus Perioden-Cache
- `shared/db/rollups.py:45-48` – `CURDATE()`-basierte Periodenfilter

### Befund

Der Raw-Pfad filtert mit einem exakten Zeitstempel (`created_at >= cutoff`). Der Overview-Rollup-Pfad schneidet den Cutoff auf einen Kalendertag zu (`day >= cutoff[:10]`). Der Analytics-Pfad verwendet für Summen Stunden-Buckets (`hour_start >= cutoff`), für Unique-Gifters aber Tages-/Perioden-Caches. `gift_period_stats` wird zusätzlich mit `CURDATE()` statt mit dem exakten rollierenden Cutoff gepflegt.

### Reproduktion

Synthetischer 7d-Cutoff: `2026-12-12T15:30:00`.

- Event außerhalb des Fensters: `15:00`, 100 Coins, Sender A
- Event innerhalb des Fensters: `15:45`, 200 Coins, Sender B

| Pfad | Coins | Unique Gifter |
| :--- | ---: | ---: |
| Raw Overview | 200 | – |
| Rollup Overview | **300** | – |
| Raw Analytics | 200 | 1 |
| Rollup Analytics | **0** | **2** |

Der Tages-Rollup zählt den ganzen Cutoff-Tag einschließlich 15:00. Der Stunden-Rollup verwirft dagegen die gesamte Cutoff-Stunde einschließlich des gültigen Events um 15:45. Der Perioden-Cache zählt beide Sender.

### Auswirkung

Dashboard, Detail-Analytics, Charts und Exporte können für denselben Zeitraum unterschiedliche Coins, Einnahmen und Spenderzahlen anzeigen. Das ist ein direktes Finanz-/Datenqualitätsrisiko, nicht nur eine kosmetische Abweichung.

### Empfehlung

Eine einzige Perioden-Semantik definieren: entweder exakte rollierende Fenster in allen Pfaden oder bewusst kalenderbasierte Fenster überall. Für exakte Fenster dürfen Tages-Rollups nicht ohne weitere Granularität verwendet werden. Raw-/Rollup-Paritätstests für 7d und 30d mit Events vor, innerhalb und nach der Cutoff-Stunde ergänzen. Nach Migrationen und Rebuilds müssen alle abhängigen Caches gemeinsam invalidiert beziehungsweise neu aufgebaut werden.

---

## F-04 – Hoch: Battles sind nicht eindeutig und Check-then-Insert ist race-anfällig

**Labels:** R, C  
**Betroffene Stellen:**

- `shared/db/battles.py:72-150` – SELECT vor UPDATE/INSERT in `record_battle_start`
- `shared/db/schema.py:477-510` – `tiktok_battles` ohne Unique auf `(streamer_id, battle_id)`
- `shared/db/schema.py:712` – `idx_battles_battle_id` ist nicht eindeutig
- `shared/db/battles.py:695-710` – aggregierende Stats über Zeilen

### Befund

`record_battle_start` sucht zuerst eine vorhandene Zeile und fügt andernfalls ein. Es gibt keinen datenbankseitigen Unique-Constraint, der zwei parallele Inserter serialisiert. Die synthetische Probe akzeptierte zwei Zeilen mit identischem `(streamer_id, battle_id)`; sämtliche sekundären Indizes waren `NON_UNIQUE=1`.

Der separate read-only Daten-Audit berichtete außerdem Bestandsduplikate in der vorhandenen MariaDB (84 Duplikatgruppen mit 172 Zeilen). Diese Fremdmessung wurde nicht erneut unabhängig reproduziert und muss vor einer Migration durch ein eigenes, protokolliertes Bestandsbackup und eine Duplikatprüfung verifiziert werden.

### Auswirkung

- `SUM(coins_earned)`, `SUM(eur_net)` und Win/Loss/Draw-Zahlen können doppelt zählen.
- Die Listenansicht kaschiert einen Teil der Duplikate über `MIN(id)`, die Stats und Detailpfade tun dies nicht konsistent.
- Bei einem Failover oder parallelen Workern können doppelte Live-/Battle-Events entstehen.

### Empfehlung

Zuerst Bestandsduplikate sichern und fachlich bereinigen. Leere `battle_id`-Werte für einen Unique-Constraint auf `NULL` normalisieren, dann einen passenden Unique-Key auf `(streamer_id, battle_id)` einführen und den Schreibpfad auf ein atomares `INSERT ... ON DUPLICATE KEY UPDATE` umstellen. Stats auf derselben deduplizierten Grundlage berechnen. Die Migration nur nach Backup und mit einem Rollback-Plan ausführen.

---

## F-05 – Hoch: Öffentliche Battle-APIs umgehen die Spender-Privacy

**Labels:** R, K für den anonymen Zugriff  
**Betroffene Stellen:**

- `app.py:2125-2160` – `/api/public/battles` ohne Privacy-Filter
- `app.py:2190-2269` – `/api/miniapp/data`, Battles werden nicht rekursiv bereinigt
- `app.py:2272-2283` – `/api/miniapp/battles/{battle_id}` ohne Privacy-Filter
- `shared/db/battles.py:416-488`, `:624-648`, `:783-850` – MVP-Felder und verschachtelte Battle-Daten
- `shared/privacy.py:17-23`, `:58-70` – nur ausgewählte Felder und oberste Listen

### Befund

`get_battles_list()` selektiert `b.*` und entfernt nur `raw_data_json`. Dadurch bleiben unter anderem `streamer_mvp_name`, `opponent_mvp_name`, MVP-Avatare und verschachtelte `streamer_a/b.mvp_name` in der Antwort. `apply_public_privacy()` maskiert nur `sender_username`, `sender_nickname`, `username` und `nickname` in den obersten Listen `recent_gifts`, `top_gifters` und `gifts`. Battle-Listen und verschachtelte Objekte werden nicht erreicht; `/api/public/battles` und der Mini-App-Detailpfad rufen den Helper teilweise gar nicht auf.

### Reproduktion

Mit einem synthetischen Donor-Namen und `public_show_donors=0`:

- `/api/public/battles` lieferte HTTP 200 und den unveränderten `streamer_mvp_name` sowie `opponent_mvp_name`.
- `/api/miniapp/battles/{id}` lieferte HTTP 200 und ebenfalls den unveränderten MVP-Namen.
- Der Privacy-Helper maskierte `recent_gifts`, ließ aber Battle-MVP-Felder und `streamer_a.mvp_name` roh.

Die Reproduktion lief mit `ACCESS_GATE=off`. In der geprüften Konfiguration ist `whitelist` aktiv: Dann ist die Route nicht anonym exempt, aber das Gate lässt **jede gültige, nicht gesperrte Session einschließlich `viewer`** durch, und die Route besitzt keine zusätzliche Permission-Dependency. Bei `ACCESS_GATE=off` ist der Zugriff anonym.

### Empfehlung

Öffentliche Antworten nicht über nachträgliches partielles Maskieren, sondern über explizite, rekursive Response-DTOs/Allowlists aufbauen. MVP-Namen, Avatare und IDs fachlich als personenbezogene Spenderdaten klassifizieren und in allen Public-/Mini-App-Routen einheitlich entfernen oder maskieren. Tests müssen Listen, Partner-Battles, Detailantworten, beide Gate-Modi und die Rolle `viewer` abdecken. `tests/test_public_api.py` prüft derzeit Raw-Payload und Gifts, aber keine MVP-Felder.

---

## F-06 – Hoch bei entsprechendem Schreibzugriff: Stored-XSS-Senken im Spender-Radar

**Labels:** R für die Handler-Transformation, K für die konkrete Input-Quelle  
**Betroffene Stellen:**

- `static/common.js:17-24` – `escapeHtml`
- `static/donor_radar.js:468`, `:489`, `:506`, `:631`, `:1163`, `:1204`, `:1285`, `:1318`, `:1362`, `:1416`
- `app.py:3392-3417` – manuelle Gift-Buchung ohne Zeichensatzvalidierung für `sender_username`
- `app.py:682-715` – CSP mit `'unsafe-inline'`
- `tests/test_dashboard_xss.py` – prüft nur `dashboard.js`

### Befund

`escapeHtml()` ist für HTML-Text und HTML-Attribute geeignet, aber nicht für einen JavaScript-String innerhalb eines inline Event-Handlers. Der Username wird zunächst HTML-escaped und danach beispielsweise so interpoliert:

```javascript
onclick="window.tokRadar.openDossier('${uname}')"
```

Der Browser decodiert HTML-Entities im Attribut, bevor der Handler als JavaScript kompiliert wird. Damit wird aus `&#39;` wieder ein ausführbares Anführungszeichen.

### Reproduktion

Ein synthetischer Payload der Form `x');globalThis.__auditXss=...;//` wurde mit der tatsächlichen Escape-Logik transformiert, die Entity-Decodierung des Attributs nachgebaut und der resultierende Handler mit Node kompiliert und ausgeführt. Der Ausführungsmarker wurde gesetzt (`executionMarker=1`). Das ist ein Nachweis der gefährlichen Senke, kein Anspruch, einen Produktivbrowser ferngesteuert zu haben.

### Einordnung der Ausnutzbarkeit

Normale TikTok-Benutzernamen sind vermutlich zeichenbeschränkt. Der manuelle Endpunkt `POST /api/gifts` akzeptiert `sender_username` jedoch als Freitext und ist mit `gifts.book` abgesichert (standardmäßig Admin, individuell delegierbar). Daher ist dies vor allem ein **privilegierter Stored-XSS-/Defense-in-Depth-Befund**; er darf nicht als anonymer Remote-Angriff dargestellt werden. Andere Schreibpfade müssen ebenfalls auf dieselbe Validierung geprüft werden.

### Empfehlung

Inline-Handler durch `data-*`-Attribute und `addEventListener` ersetzen, wie es in anderen Frontend-Pfaden bereits teilweise geschieht. Niemals HTML-Escaping als JavaScript-String-Escaping verwenden. `sender_username` serverseitig auf den tatsächlich erlaubten TikTok-Zeichensatz validieren. Die XSS-Regressionstests auf alle `static/*.js` ausweiten und mittelfristig `'unsafe-inline'` durch Nonces/Hashes ersetzen.

---

## F-07 – Mittel: CSV-Formel-Injection in Gift-, Battle- und Chat-Exporten

**Labels:** R, C  
**Betroffene Stellen:**

- `routers/exports.py:121-165` – `gifts.csv`
- `routers/exports.py:193-257` – `battles.csv`
- `app.py:3077-3092` – Chat-Intelligence-CSV

### Befund und Reproduktion

Die Exporte verwenden `csv.writer` ohne eine Prüfung auf Formelpräfixe. Ein synthetischer `sender_nickname` mit dem Wert `=1+2` wurde durch die echte Gift-Exportfunktion geschrieben und blieb in der erzeugten CSV exakt `=1+2` erhalten (`formula_cell_preserved=true`).

Betroffen sind unter anderem Spender-Namen, Nicknames, Gift-Namen, MVP-/Gegnernamen sowie Chat-Nicknames und Kommentare. Gerade Nicknames und Chat-Kommentare können von externen TikTok-Nutzern beeinflusst sein; das Öffnen der Datei erfolgt durch Moderatoren/Admins mit `export.download`.

### Auswirkung

Beim Öffnen in Excel oder LibreOffice können Zellen als Formeln interpretiert werden. Je nach Tabellenkalkulation und Sicherheitsdialog sind neben falschen Berechnungen auch DDE-/Hyperlink-/Exfiltrationsszenarien denkbar. Die tatsächliche Ausführung hängt vom Client und dessen Warnungen ab.

### Empfehlung

Vor dem Schreiben alle Zellen mit einem zentralen CSV-Sanitizer behandeln: Werte beginnend mit `=`, `+`, `-`, `@` sowie Tabulator-/Steuerzeichen mit einem Apostroph präfixen. Den Sanitizer in allen drei Exporten und sowohl CSV- als auch weitere tabellarische Formate konsequent anwenden. Regressionstests mit Formelpräfixen und mehrzeiligen Werten ergänzen.

---

## F-08 – Mittel: Inkonsistente Proxy-IP-Auswertung kann Rate-Limits unterlaufen

**Labels:** R für die Parser-Differenz, K für die Proxy-Kette  
**Betroffene Stellen:**

- `routers/account_requests.py:49-54` – erstes `X-Forwarded-For`-Element
- `routers/account_requests.py:196-207`, `:245-264` – öffentliche Rate-Limits
- `app.py:296-307` – letztes XFF-Element für andere Endpunkte
- `docker-compose.yml:77-85` – `TRUST_PROXY_HEADERS=1`

### Befund und Reproduktion

Für den Header `X-Forwarded-For: 198.51.100.10, 203.0.113.20` lieferten die beiden Funktionen unterschiedliche Werte:

```text
routers/account_requests._client_ip -> 198.51.100.10
app._extract_client_ip              -> 203.0.113.20
```

Die Kontoantrags- und Setup-Endpunkte verwenden den ersten Wert. Hinter einem Proxy, der die Client-IP anhängt (`$proxy_add_x_forwarded_for`-artiges Verhalten), kann ein Client den ersten Wert rotieren und so IP-Buckets wechseln. Der Setup-Endpunkt enthält zusätzlich teure Passwort-Hashing-Pfade; der separate Token-Bucket bleibt bestehen.

Die tatsächliche Nginx-/Proxy-Kette wurde nicht live verifiziert. Auch die Verwendung des letzten Elements ist nur sicher, wenn genau die vermutete vertrauenswürdige Proxy-Kette vorliegt und direkter Zugang die Header nicht unverändert durchreicht.

### Empfehlung

Einen gemeinsamen, dokumentierten Trusted-Proxy-Helper verwenden und die Anzahl vertrauenswürdiger Hops explizit konfigurieren. Direkten Zugang zur App einschränken. Tests mit rotierendem erstem XFF-Wert, mehreren Proxys und direktem Zugang ergänzen; nicht pauschal „erstes“ oder „letztes“ Element als universell sicher behandeln.

---

## F-09 – Hoch bei fehlender Konfiguration: Ableitbares Session-Secret

**Labels:** C, K; in der geprüften Instanz nicht aktiv  
**Betroffene Stelle:** `shared/config.py:310-340`

### Befund

Fehlt `SESSION_SECRET`, aber sind Bot-Token und API-Key vorhanden, wird das Session-Secret deterministisch aus Bot-Token, API-Key und `BASE_DIR` abgeleitet:

```python
seed = f"toktracker-session-{telegram_bot_token}-{primary_api_key}-{BASE_DIR}"
```

Wer diese Werte und den Basispfad kennt, kann denselben HMAC-Schlüssel berechnen. Das gefährdet Session-Cookies und andere vom gleichen Secret abhängige Tokens/HMACs.

### Aktuelle Einordnung

Die geprüfte Instanz hat ein explizites `SESSION_SECRET` mit Quelle `env` und 64 Zeichen. Es liegt daher **keine aktive Ausnutzung über diesen Fallback** vor. `.env.example` lässt das Feld jedoch leer, sodass Neuinstallationen in diesen Pfad geraten können.

### Empfehlung

Ohne explizites, ausreichend langes Secret fail-closed starten oder ausschließlich ein zufälliges ephemeres Secret verwenden. Niemals aus anderen Credentials ableiten. Beim Start eine klare Fehlermeldung statt nur einer Warnung ausgeben und einen Test für den fehlenden Secret-Fall ergänzen.

---

## F-10 – Hoch bei Skalierung/Failover: Ingest- und Session-Races

**Labels:** C, O  
**Betroffene Stellen:**

- `services/ingest/coordinator.py:121-180` – sequenzielle Stopps, Renews und Lease-Acquire
- `tiktok_service.py:934-977` – `stop()` mit `thread.join(timeout=15.0)`
- `shared/db/streamers.py:274-315` – `start_stream_session` als SELECT/UPDATE/INSERT
- `shared/db/schema.py:185-196` – kein Unique gegen mehrere aktive Sessions pro Streamer

### Befund

Beim Reconcile werden Worker-Stopps nacheinander über `asyncio.to_thread` ausgeführt; jeder Stopp kann bis zu 15 Sekunden joinen. Bei mehreren Stopps kann die 60-Sekunden-Lease-TTL während des Zyklus ablaufen. Eine andere Ingest-Instanz kann die Lease dann übernehmen, während der alte Worker noch aufräumt.

Unabhängig davon ist die Session-Anlage ein Check-then-Insert ohne DB-Constraint gegen mehrere `status='active'`-Sessions. Zwei parallele Worker können beide keine aktive Session sehen und jeweils eine anlegen.

### Auswirkung

Mögliche Folgen sind Doppel-Worker, zwei aktive Sessions, aufgeteilte Gift-Zuordnung, verfälschte Session-Statistiken und doppelte Live-Alerts. Die tatsächliche Frequenz wurde nicht mit zwei Produktiv-Replicas getestet; der Befund ist ein codebestätigtes Race-Risiko für den dokumentierten Skalierungspfad.

### Empfehlung

Lease-Renews von blockierenden Stopps entkoppeln, Stopps parallelisieren und für Multi-Instanz-Betrieb Fencing (Owner-ID/Fencing-Token bei Commits) einführen. Die Session-Anlage pro Streamer serialisieren oder einen geeigneten Unique-/Generated-Column-Ansatz für genau eine aktive Session verwenden. Integrationstests mit zwei Ingest-Replicas, Redis-Neustart und parallelem Connect durchführen.

---

## F-11 – Mittel bis hoch: Redis-PubSub-, RPC- und Live-Alert-Fehlerpfade

**Labels:** C, O  
**Betroffene Stellen:**

- `shared/bus/redis_bus.py:165-210` – PubSub-Reconnect-Backoff
- `shared/bus/redis_bus.py:342-399` – RPC-Client und sequenzieller Worker
- `tiktok_service.py:1621-1669` – Live-Status-Publish
- `telegram_service.py:598-615`, `:748-750` – Subscribe und Dedup

### Teilbefunde

1. **Backoff wird zurückgesetzt:** `backoff = 1.0` steht innerhalb der Try-Schleife in `redis_bus.py:176`. Die Verdopplung in `:210` wird bei der nächsten Iteration überschrieben. Ein Redis-Ausfall kann daher einen Reconnect-Sturm im Ein-Sekunden-Takt statt exponentieller Backoff verursachen.
2. **RPC ist sequenziell und antwortet nicht bei Handler-Fehlern:** `_worker` awaited den Handler inline. Ein langer Report blockiert andere RPCs; eine Exception erzeugt nur einen Log-Eintrag und keine Fehlerantwort. Der Caller sieht anschließend einen Timeout statt des eigentlichen Fehlers. Login-Challenges haben kurze Timeouts und können hinter einem Report hängen bleiben.
3. **Live-Alerts sind Fire-and-forget:** Der Ingest veröffentlicht über Redis PubSub; der Bot abonniert ohne persistentes Replay. Ist der Bot beim Publish nicht verbunden oder scheitert der Versand, gibt es keinen Retry für dieselbe Session. `last_notified_session_id` dedupliziert, erzeugt aber keine verlorene Nachricht nachträglich.

### Empfehlung

Backoff nur initial und nach erfolgreichem Listen zurücksetzen. RPC-Requests mit begrenzter Parallelität und immer einer Fehlerantwort verarbeiten; schwere Reports von Login-RPCs entkoppeln. Live-Status zusätzlich in einen Redis-Stream mit Consumer-Group oder eine DB-Outbox schreiben und beim Bot-Start verpasste Events nachholen. Fehlerhafte Zustellungen mit Backoff wiederholen.

---

## F-12 – Mittel: Tiklive-Bridge ohne Authentifizierung und mit Cookie-Query-Fallback

**Labels:** C, K  
**Betroffene Stellen:**

- `services/tiklive/src/server.ts:84-122` – `/ws`-Upgrade, Cookie-Query, `activeFibers`
- `services/tiklive/src/server.ts:133-189` – Verbindungsaufbau ohne Limit
- `services/ingest/tiklive_client.py:217-230` – First-Party-Client nutzt den Header
- `docker-compose.yml:114-130` – Bridge ist nur intern `expose`d

### Befund

Der WebSocket-Endpunkt `/ws` besitzt keine Authentifizierung. Zusätzlich akzeptiert die Bridge ein TikTok-Session-Cookie entweder über `x-tiktok-cookie` oder über den Query-Parameter `cookie`. Bei Nutzung des Query-Pfads kann das Cookie in Proxy-/Container-Logs landen. `activeFibers` hat kein verbindliches Limit.

Der mitgelieferte Python-Client verwendet korrekt den Header. Der Port ist in Compose nicht öffentlich publiziert, wodurch das Risiko auf das interne Container-Netz und fehlerhafte Netzwerkfreigaben begrenzt ist.

### Empfehlung

Query-Cookie-Variante entfernen, einen Shared-Secret-/HMAC-Header für die Bridge erzwingen, Connections pro Bridge und pro Client begrenzen und die Netzsegmentierung testen. Protokollieren, dass Cookies niemals in URLs landen.

---

## 5. Weitere Daten-, Laufzeit- und Betriebsbefunde

Die folgenden Punkte sind codebestätigt, sofern nicht ausdrücklich anders gekennzeichnet. Sie sind nach Wahrscheinlichkeit und Auswirkung priorisiert, aber nicht alle wurden live ausgenutzt.

| ID | Schwere | Befund und Stelle | Auswirkung / Empfehlung |
| :--- | :--- | :--- | :--- |
| D-01 | Hoch (Migration) | `migrate_revenue_model.py:31-50`, `:169-181` aktualisiert `gift_events` und `tiktok_battles`, aber nicht die Rollup-Tabellen; nur `invalidate_overview_cache()` | Nach `--apply` können Dashboards alte und Raw-Pfade neue Revenue-Werte zeigen. Verpflichtend `rebuild_gift_rollups()` oder Migration bei aktivem Rollup-Gate verweigern; Test auf einer Kopie |
| D-02 | Mittel | `shared/db/rollups.py:52-55` verwendet `TRUNCATE TABLE` im Full-Rebuild, obwohl `rebuild_period_caches` in `:136-139` die implizite Commit-Gefahr ausdrücklich beschreibt | Crash/Fehler kann leere oder inkonsistente Rollups hinterlassen; parallele Schreiber können verloren gehen. `DELETE`+Insert in einer Transaktion oder Staging-Tabellen mit atomarem Swap |
| D-03 | Mittel/hoch | `shared/db/battles.py:327-345` berechnet Battle-Einnahmen über ein Zeitfenster, nicht über eine `battle_id`-Zuordnung, und nutzt das Revenue-Profil zum Finish-Zeitpunkt | Überlappende Battles können dieselben Gifts mehrfach zählen; Profiländerungen verfälschen rückwirkend Werte. Battle-/Session-Bezug und Start-Snapshot speichern, einheitlich 4 Nachkommastellen |
| D-04 | Mittel | `shared/db/streamers.py:317-338` liest `peak_viewers`/`last_fan_tickets`, maximiert in Python und aktualisiert anschließend | Parallele Worker können neuere Maxima durch ältere Stände überschreiben (Lost Update). Atomares `GREATEST()` wie in anderen Schreibpfaden verwenden |
| D-05 | Mittel | `shared/db/streamers.py:360-371` löscht fünf Rollup-Tabellen, aber nicht `gift_sender_top`/`gift_period_stats` | Nach Streamer-Löschung können globale Spender-/Periodenaggregate veraltet bleiben. Cache-Rebuild oder Löschung der abhängigen Aggregate in derselben fachlichen Transaktion |
| D-06 | Mittel | `shared/db/_base.py:53-67` konvertiert `Decimal` zentral zu `float`; `shared/revenue.py:40-134` rechnet und rundet mit Binär-Floats | Trotz `DECIMAL(14,4)` sind Rundungs- und Summationsabweichungen strukturell möglich; Python-`round()` und MariaDB-Rundung sind nicht identisch. `Decimal` mit explizitem `ROUND_HALF_UP` durchreichen und Summen in SQL bilden. Es wurde kein konkreter Cent-Fehler nachgewiesen |
| D-07 | Mittel | `shared/db/_base.py:184-195` – **reproduziert**: Im blockierenden Stale-Pfad wird `_created` dekrementiert, die Ersatzverbindung aber ohne erneutes Inkrement zurückgegeben | Synthetischer Pool mit `max_size=1` endete nach Replacement mit `_created=0` statt 1. Der Pool kann die tatsächliche Verbindungszahl unterschätzen und `max_size` unterlaufen. Zähler bei jedem Open/Close paarig führen und Stale-/Timeout-Tests ergänzen |
| D-08 | Mittel | `shared/db/schema.py:792-810` berechnet `GET_LOCK(...)`, ruft `_init_schema()` aber auch bei `acquired=False` auf | Nach Lock-Timeout können parallele Container trotzdem gleichzeitig DDL/Migrationen ausführen. Bei fehlendem Lock abbrechen oder kontrolliert wiederholen; erst dann `_db_initialized=True` setzen |
| D-09 | Mittel | Mehrere `async def`-Endpunkte rufen `init_db()` synchron auf, z. B. `app.py:2139`, `:2762`, `:3395`; `tests/test_async_db_guard.py` ignoriert `init_db` ausdrücklich | Beim ersten Aufruf oder nach fehlgeschlagener Initialisierung kann Schema-DDL/Locks den Event-Loop blockieren. Initialisierung nur in Lifespan oder via `asyncio.to_thread`; Guard auf Router und Submodul-Importe ausweiten |
| D-10 | Niedrig/mittel | `shared/db/analytics.py:776-784` setzt eine ungültige `streamer_id` still auf `None` | Eine ungültige Filterangabe liefert globale statt leere/404-Analytics und kann Scope-Erwartungen unterlaufen. Ungültige IDs mit 404/400 ablehnen und Cache-Key erst nach Validierung bilden |
| D-11 | Niedrig/mittel | `app.py:3392-3417` und `shared/db/gifts.py:301` – manuelle Gifts ohne `event_uid`; mehrfache `NULL`-UIDs sind nicht deduplizierbar | Double-Submit erzeugt Doppelbuchungen und fehlende Session-Zuordnung. Optionalen Idempotency-Key verlangen und Session-Zuordnung validieren |
| D-12 | Niedrig | `shared/db/battles.py:695-720` dedupliziert `total_battles`, aber nicht Wins/Losses/Draws/Summen | Bei Duplikaten oder internen Duellen ist die Winrate inkonsistent. Alle Kennzahlen auf derselben deduplizierten Menge berechnen |

---

## 6. Weitere Security-, Frontend- und Deployment-Befunde

| ID | Schwere | Befund und Stelle | Einordnung / Empfehlung |
| :--- | :--- | :--- | :--- |
| S-01 | Mittel | Automatischer Demo-Seed in `app.py:241-245`, wenn `COUNT(streamers)=0`; `shared/db/streamers.py:374-410` legt drei Demo-Streamer und sechs finanzielle Demo-Gifts an | Eine frische Produktivinstallation kann falsche Einnahmen und öffentliche Demo-Inhalte erhalten. Seed nur bei explizitem `DEMO_MODE=1` oder über den bereits vorhandenen Admin-Endpunkt `routers/system.py:51-56` |
| S-02 | Mittel | Mini-App gibt Session-Tokens im JSON zurück (`app.py:2361-2374`, `:2510-2519`); `static/miniapp.js:3319-3323` speichert sie in `localStorage` | HttpOnly-Cookie-Schutz wird durch ein zusätzlich JavaScript-lesbares Bearer-Token geschwächt; XSS kann den Token persistent auslesen. Nur Cookie verwenden oder Token flüchtig im Speicher halten. In der geprüften Instanz ist die Mini-App deaktiviert |
| S-03 | Mittel (Privacy) | Analytics-Middleware `app.py:412-541` speichert rohe IP, User-Agent, Referrer und Query-Strings; Maskierung in `:520-525` erfasst nur `api_key`/`password`/`token` | Der GET-Telegram-Callback `app.py:1549-1593` enthält `hash` und Personendaten in der Query und ist nicht von der Account-Path-Ausnahme erfasst. `shared/db/web_analytics.py:413-453` gibt `query_params` an `analytics.view` zurück. Auth-Pfade ausschließen, `hash`/`init_data`/Codes maskieren, nur IP-Hash statt Roh-IP speichern und Retention datenschutzrechtlich prüfen |
| S-04 | Mittel (Verfügbarkeit) | `routers/collages.py:107-132` erlaubt Web-Rendering mit `analytics.view` inklusive `force_refresh`; Bot-Collagen sind Admin-only und besitzen Cooldown/Lock | Moderatoren/delegierte Analytics-Nutzer können ressourcenintensive PNG-Renderings ohne erkennbare Web-Serialisierung auslösen. Admin-only-Recht oder Cooldown/Lock/Rate-Limit und Berechtigungstest |
| S-05 | Niedrig/mittel | `routers/alerts.py:44-67` erlaubt `GET /api/alerts` mit `analytics.view`, Schreibzugriffe ab `:70-105` mit `streamers.manage` | Moderatoren können Alert-Abos inklusive Telegram-Chat-IDs/-Titeln lesen. Leserecht anheben oder eigenes `alerts.view` mit dokumentiertem Scope einführen |
| S-06 | Niedrig | `telegram_service.py:927-938` vergleicht die Rolle roh mit `"admin"` statt `normalize_role()` | Legacy-Aliase können beim Login als Admin gelten, aber keine OTP-/1-Klick-Nachricht erhalten. Fail-closed, aber inkonsistent; normalisieren und Test ergänzen |
| S-07 | Niedrig/mittel | `shared/stream_links.py:14-26` signiert nur `stream:<session_id>` ohne eigenen Ablauf; `routers/alerts.py:171-212` akzeptiert das Token in der Query, solange Redis-Metadaten existieren | Die sechsstündige Metadaten-TTL begrenzt die praktische Nutzungsdauer, aber es gibt keine unabhängige Token-Ablaufzeit und Query-URLs können in Logs/Referrern landen. Ablaufzeit in den HMAC aufnehmen und Token möglichst nicht in URLs protokollieren |
| S-08 | Niedrig (Login-CSRF, offen) | `app.py:1549-1593` setzt per GET ein Session-Cookie ohne `state`/Same-Origin-Prüfung; `/logout` hat dagegen eine Origin-Prüfung | Ein Angreifer kann einen noch unverbrauchten eigenen Telegram-Auth-Datensatz einem Opfer-Browser unterschieben; Replay-Schutz begrenzt jeden Datensatz auf eine Verwendung. Impact typischerweise Arbeiten im Angreifer-Konto. `state` und Same-Origin-/Fetch-Metadata-Prüfung ergänzen |
| S-09 | Niedrig (Härtung) | `static/public.js:125-154` und `templates/public.html:80-82` übernehmen `public_banner.btn_url` ohne Scheme-Allowlist | Ein administrativ gesetzter `javascript:`-Link wäre ein Klick-XSS-Kandidat; der Wert ist mit `settings.manage` geschützt, daher kein anonymer Pfad. Nur `https:` zulassen und `rel="noopener noreferrer"` verwenden |
| S-10 | Niedrig/betriebsrisiko | `shared/db/schema.py:818-836` setzt Env-Admins bei jedem `init_db()` erneut auf `role='admin', is_allowed=1` | UI-/Bot-Revoke kann für diese IDs wirkungslos sein. Als Break-Glass-Mechanismus dokumentieren oder nur beim ersten Provisionieren anwenden; Test und Audit-Log ergänzen |
| S-11 | Mittel (Deployment) | `docker-compose.yml:75-76`, `:158-159`, `:199-200` verteilt `.env` pauschal an mehrere Services; Redis `:12-16` ohne Auth/Persistenz | Ein kompromittierter Ingest-/Scheduler-Container erhält unnötig alle Secrets; jeder Container im Netz kann Redis inklusive Auth-/RPC-Schlüsseln lesen/schreiben. Pro Service nur benötigte Env-Werte und Redis-ACL/requirepass verwenden |
| S-12 | Mittel (Host-Risiko) | `docker-compose.yml:330-342` mountet den Docker-Socket für Autoheal rw; Nginx/ACME `:348-401` nutzen ebenfalls direkte Socket-Mounts statt des vorhandenen Read-only-Proxys | Docker-API ist root-äquivalent; `:ro` beschränkt nur das Dateisystem, nicht zwingend schreibende API-Methoden. Socket-Proxy konsistent verwenden und Autoheal-Notwendigkeit/Image-Herkunft prüfen |
| S-13 | Niedrig/mittel (Lieferkette) | `.github/workflows/ci.yml:69-78` nutzt Node 20 und prüft nur `static/*.js`; `services/tiklive/Dockerfile:4-19` verwendet Node 22 und baut TypeScript, aber CI `:90-105` baut nur das Root-Image | Die Tiklive-Bridge wird in CI nicht kompiliert/getestet. Node-Version angleichen, `npm ci` + `npm run build` und Image-Build für Tiklive in CI aufnehmen. Base-Images/Digests und Build-Tools reproduzierbarer pinnen |
| S-14 | Qualität | `docs/coverage-baseline.md:19-42` dokumentiert 58 % Gesamtcoverage, `telegram_service.py` 25 %, `tiktok_service.py` 33 %, `shared/db/donors.py` 25 %, `shared/db/chat.py` 19 %; Coverage ist kein CI-Gate | Das ist ein dokumentierter Stand, keine frisch gemessene Zahl. Gezielt Tests für die in diesem Bericht genannten Pfade ergänzen statt nur die Prozentzahl zu erhöhen |

---

## 7. Positiv festgestellte Kontrollen

Die folgenden Kontrollen wurden im Code und/oder durch die vorhandene Testsuite positiv wahrgenommen:

- **Parametrisierte DB-Zugriffe:** In den geprüften Pfaden keine SQL-Injection gefunden; dynamische SQL-Bestandteile sind überwiegend Whitelists oder feste Tabellen-/Sortiernamen.
- **Passwort- und Session-Schutz:** Argon2id, Dummy-Hash gegen Timing-Enumeration, HMAC-SHA256-Sessions, `compare_digest`, Ablaufzeiten und DB-authoritative Session-Epochen.
- **Telegram-Auth:** Signaturprüfung, `auth_date`-Fenster, Replay-Schutz mit fail-closed-Verhalten bei Bus-Ausfall; OTP-Codes werden als Hash gespeichert und Fehlversuche werden begrenzt.
- **API-Keys:** konstanter Zeitvergleich, standardmäßig kein Query-Key, maskierte Ausgabe und Row-Locks bei der Verwaltung.
- **Access Gate und Rechte:** Default `whitelist`, fail-closed bei ungültiger Konfiguration, Rollenmatrix plus persönliche Grants/Denies; Web-Userverwaltung besitzt Hierarchie- und Selbstschutz.
- **Gift-Schreibpfad:** `event_uid UNIQUE`, atomarer Insert vor Rollup-Updates, Transaktion und Retry nur für definierte transiente InnoDB-Fehler.
- **Leases/Locks:** Atomare Redis-Lua-Renew-/Release-Pfade mit Owner-Check und Leader-Locks für Bot/Scheduler.
- **Frontend-Grundschutz:** Jinja-Autoescape, überwiegend konsequentes `escapeHtml`/`textContent`, Security-Header, `frame-ancestors`, HSTS bei HTTPS und `no-store` für Auth-Pfade.
- **Container-Grundschutz:** Non-root-User in den Anwendungs-Images, `.env` in `.gitignore` und `.dockerignore`, DB-Port nur an `127.0.0.1`, Healthchecks und Log-Rotation.
- **Tests:** Vorhandene Regressionstests für Auth-Härtung, Session-Revocation, API-Keys, Access Gate, Gift-Dedup, Leases, Streaks und Resilience sind wertvoll; das Problem ist vor allem die Abdeckung der hier gefundenen fachlichen Randfälle.

---

## 8. Warum die vorhandene Testsuite diese Befunde nicht findet

| Test-/Prüfbereich | Bestehende Abdeckung | Fehlender Fall |
| :--- | :--- | :--- |
| `tests/test_bot_permissions.py` | Strukturelle Capability-Zuordnung per AST | Fachliche Hierarchie-, Selbst- und Zielrollen-Guards im Handler |
| `tests/test_access_hardening.py` | Web-API-Hierarchie und Selbstschutz | Gleiche Angriffe über Bot `/allow` und `/revoke` |
| `tests/test_public_api.py` | Raw-Payload und Gift-Maskierung | MVP-Felder, Partner-Battles, rekursive Privacy und Viewer-Zugriff |
| `tests/test_dashboard_xss.py` | Forbidden Patterns für `dashboard.js` | `donor_radar.js`, `public.js`, `miniapp.js` und weitere JS-Dateien |
| `tests/test_gift_dedup.py` | Gleiche UID auf DB-Ebene | UID-Genese ohne `group_id`/`msg_id`, Fake-Clock und Transportwechsel |
| `tests/test_gift_rollups.py` / Periodentests | Vor allem `all` beziehungsweise 24h/Rohpfade | 7d/30d mit Events an Cutoff-Tag und Cutoff-Stunde, Raw-/Rollup-Parität |
| `tests/test_async_db_guard.py` | Bestimmte direkte DB-Aufrufe in `app.py` | `init_db`, Router und Importe aus `shared.db.*`-Submodulen |
| Export-Tests | Zeilenlimits/Header | Formelpräfixe und Spreadsheet-Sanitizing |

---

## 9. Priorisierte Maßnahmenplanung

### Sofort (0–48 Stunden)

1. **F-01 schließen:** gemeinsame Web-/Bot-Policy, Selbst- und Hierarchieschutz, kritische `bot.*`-Rechte; Regressionstests vor dem Rollout.
2. **F-05 schließen:** öffentliche Battle-/Mini-App-Antworten auf explizite DTOs umstellen und Privacy-Tests für `viewer` sowie `ACCESS_GATE=off` ergänzen.
3. **F-02/F-03/F-04 behandeln:** Gift-UID-Design korrigieren, Perioden-Semantik vereinheitlichen, Battle-Bestandsduplikate nach Backup bereinigen und Unique-Constraint migrieren.
4. **F-06/F-07 entschärfen:** Inline-Handler entfernen, Input validieren und zentralen CSV-Sanitizer einführen.
5. **F-08 prüfen:** tatsächliche Proxy-Kette dokumentieren und gemeinsamen Client-IP-Helper einführen.

### Kurzfristig (3–14 Tage)

- Session-Secret-Fallback abschalten; Mini-App-Token nicht in `localStorage` speichern.
- Redis-Backoff, RPC-Parallelität/Fehlerantworten und persistenten Live-Alert-Kanal implementieren.
- Ingest-Renews/Stops und Session-Anlage gegen Doppel-Worker härten; Zwei-Replica-Integrationstest.
- Tiklive-Auth, Cookie-Query-Entfernung und Connection-Limits.
- Pool-Zähler, `GET_LOCK`-Ergebnis und synchrone `init_db`-Aufrufe korrigieren.
- Analytics-Logging und Alert-/Collage-Berechtigungen überprüfen.

### Mittelfristig (30 Tage)

- Geldbeträge durchgängig auf `Decimal` mit definierter Rundung umstellen.
- Migrationen und Rollup-Rebuilds transaktional/atomar gestalten; Restore-Test mit dokumentiertem RPO/RTO.
- Scheduler-Jobs mutual-exklusiv machen und schwere Aggregationen staffeln.
- Tiklive-Build und Node-Version in CI aufnehmen; Base-Images und Build-Tools reproduzierbarer pinnen.
- Secrets pro Service minimieren, Redis-Auth und Docker-Socket-Proxy konsistent umsetzen.
- Coverage gezielt in den niedrigen, sicherheitsrelevanten Modulen erhöhen und als informatives Gate mit definierten Pflichtpfaden führen.

---

## 10. Abschlussbewertung

Die Anwendung hat solide Grundlagen: Auth, DB-Parametrisierung, Transaktionen und viele Härtungsmaßnahmen sind sichtbar und teilweise gut getestet. Die grünen Lint-/Typ-/Syntaxchecks und die 630 erfolgreichen Tests im isolierten Wiederholungslauf ändern nichts daran, dass die wichtigsten gefundenen Pfade von der Suite nicht abgedeckt werden.

Die dringendste Sicherheitskorrektur ist **F-01**. Die dringendste Datenkorrektur ist die Kombination aus **F-02, F-03 und F-04**, weil sie die Glaubwürdigkeit der ausgewiesenen Einnahmen unmittelbar betrifft. **F-05** sollte ebenfalls vor jeder öffentlichen Freigabe behoben werden. Erst danach sollten die betrieblichen Resilienz- und Deployment-Punkte in der vorgeschlagenen Reihenfolge abgearbeitet werden.

**Audit-Ende des historischen Ausgangsberichts.**

---

## 11. Implementierungsnachtrag – Umsetzung und Verifikation

> **Historischer Zwischenstand:** Die folgenden Angaben zu uncommitteten Änderungen, fehlendem Deployment und fehlender produktiver Migration beschreiben den Stand vor den Implementierungs- und Deployment-Commits. Der verbindliche Abschlussstand steht im [Endbericht](./ENDBERICHT.md).

**Stand:** 19. Dezember 2026  
**Basis:** Branch `stream`, Ausgangs-HEAD `f9c381c`, aktueller Working Tree weiterhin **uncommitted**  
**Wichtig:** Es wurde kein Commit erstellt, kein Deployment durchgeführt und keine produktive Migration angewendet.

### 11.1 Gesamtergebnis

Alle 38 Findings (`F-01..F-12`, `D-01..D-12`, `S-01..S-14`) sowie die vier Zusatzanforderungen wurden bearbeitet. Ein unabhängiger Read-only-Review prüfte anschließend jede ID gegen den aktuellen Code statt nur die grüne Suite zu zitieren. Der erste Review fand zwei teilweise geschlossene Punkte (`S-10`, `D-06`) und eine inkonsistente Proxy-Hop-Grenze; diese wurden mit Regressionstests nachgezogen. Der Follow-up-Review bestätigte alle drei Fixes als geschlossen. Ein dabei entdeckter zweiter Env-Admin-Umgehungspfad bei operativen Telegram-Warnungen wurde ebenfalls entfernt.

Nach diesem Stand sind **keine unerledigten Code-Fixes aus dem Audit bekannt**. Bewusst verbleibende technische Grenzen und noch durchzuführende Produktionsvalidierungen sind in Abschnitt 11.5 von den erledigten Code-Änderungen getrennt.

### 11.2 Zusatzanforderungen

| Anforderung | Status | Umsetzung |
| :--- | :--- | :--- |
| Mini-App vollständig entfernen, normales Web-Dashboard behalten | **Umgesetzt** | `templates/miniapp.html`, `static/miniapp.js` und `static/miniapp.css` gelöscht; `/app`, `/miniapp`, `/webapp` und `/api/miniapp/*` liefern vor dem Access Gate bewusst 404. Dashboard, `/public`, `/panel`, `/admin` und lokale Kontoseiten bleiben. |
| Telegram-OAuth/OTP/1-Click/Mini-App-Auth entfernen | **Umgesetzt** | Widget-, Challenge-, OTP- und Mini-App-Auth-Pfade entfernt beziehungsweise als 404 retired. Lokaler Argon2id-Passwort-Login, Session-Cookie, Account-Request und Einmal-Setup bleiben bestehen. |
| Bot in Privat- und Gruppenchats sowie per Web verwaltete `telegram_users` erhalten | **Umgesetzt** | Command-/Group-Handler und Live-Alerts bleiben registriert. Unter `/access` angelegte oder freigeschaltete Telegram-Konten behalten Rollen und Capabilities; entfernt wurde nur ihr Web-Login. |
| Scoped API Keys | **Umgesetzt** | Fehlender/leerer Scope bleibt Legacy-Vollzugriff; eine explizite nicht-leere Web-Capability-Liste begrenzt exakt auf diese Rechte. `bot.*`, leere und unbekannte Scopes sind ungültig. Env-Keys bleiben read-only und ungescopte Legacy-Keys. Verwaltete Secrets werden nur als SHA-256-Hash gespeichert. Env-, DB- und Legacy-Settings-Keys werden kombiniert; Legacy-Keys können migriert/rotiert/gelöscht werden. |

### 11.3 Statusmatrix der Functional Findings

| ID | Status | Zentrale Umsetzung |
| :--- | :--- | :--- |
| F-01 | **Geschlossen** | Gemeinsame Web-/Bot-Policy mit Selbst-, Hierarchie- und Zielrollenschutz; kritische `bot.*`-Rechte; `/allow` und `/revoke` verwenden dieselben Guards wie die Web-API. |
| F-02 | **Geschlossen mit dokumentierter Grenze** | Gift-UID aus stabilen Transportfeldern (`group_id`, `msg_id`, `create_time`); nur als letzter Fallback ein konfigurierbares Tumbling-Fenster statt Sekunden-Wanduhr. Fenstergrenzen und Reconnects sind getestet. |
| F-03 | **Geschlossen** | Einheitliche exakte Cutoffs; Bucket-Rollups nur noch für bucket-exakte Perioden, Perioden-Caches aus Rohdaten. Raw-/Rollup-Parität für 7d/30d getestet. |
| F-04 | **Geschlossen mit Migrationsvoraussetzung** | Unique-Key und atomarer Battle-Upsert; leere IDs zu `NULL`. Bestandsduplikate werden nicht still gelöscht, sondern über Dry-run/`--apply`-Migration mit Merge-Plan bereinigt. |
| F-05 | **Geschlossen** | Rekursive Public-Privacy für Battle-/MVP-Felder; IDs, Avatare und Spenderdaten werden je nach Öffentlichkeitsregel maskiert oder entfernt. |
| F-06 | **Geschlossen** | Gefährliche Inline-Handler und String-Senken im Spender-Radar entfernt, serverseitige Username-Validierung und XSS-Regressionstests ergänzt. |
| F-07 | **Geschlossen** | Zentraler CSV-Sanitizer für Gift-, Battle- und Chat-Exporte; Formelpräfixe auch nach führendem Whitespace entschärft. |
| F-08 | **Geschlossen** | Gemeinsamer Client-IP-Helper mit Rechts-nach-links-Auswertung und gemeinsamer `MAX_TRUSTED_PROXY_HOPS=10` für Config, Env und Overrides. |
| F-09 | **Geschlossen** | Kein aus Token/API-Keys ableitbares Session-Secret mehr. Leerer Wert erzeugt ein ephemeres Zufallssecret; ungültige konfigurierte Werte werden fail-closed abgelehnt. |
| F-10 | **Geschlossen** | Redis-Renews entkoppelt, parallele Stopps mit bestätigtem Thread-Ende, `streamers.lease_owner` und Row-Lock-Fencing in derselben Transaktion für Gifts/Chat/Sessions/Runtime/Battles. Conditional Release und Unique-Index für aktive Sessions. |
| F-11 | **Geschlossen mit At-least-once-Grenze** | Redis-Backoff und garantierte RPC-Fehlerantworten; persistente, idempotente Alert-Deliveries mit Start-Catch-up und 15-s-Retry statt flüchtigem PubSub allein. |
| F-12 | **Geschlossen** | Tiklive-HMAC mit Replay-Fenster, Cookie-Query-Ablehnung, globale/pro-Client-Limits und passender Python-Signatur; Compose erzwingt das Shared Secret. |

### 11.4 Statusmatrix der Daten- und Security-Findings

| ID | Status | Zentrale Umsetzung |
| :--- | :--- | :--- |
| D-01 | **Geschlossen** | Revenue-Migration verweigert bei aktivem Rollup-Gate ohne expressen Rebuild; transaktionaler Rebuild und Cache-Invalidierung vorhanden. |
| D-02 | **Geschlossen** | `TRUNCATE` im Full-Rebuild durch transaktionales `DELETE` + `INSERT` ersetzt. |
| D-03 | **Geschlossen** | Gifts werden über `battle_id` statt erneut über ein frei summiertes Zeitfenster zugeordnet; Revenue-Start-Snapshot und vier Nachkommastellen. |
| D-04 | **Geschlossen** | Peak-/Ticket-Maxima atomar mit `GREATEST()` statt Read-Modify-Write in Python. |
| D-05 | **Geschlossen** | Streamer-Löschung räumt abhängige Aggregate auf, baut globale Perioden-Caches bei aktivem Gate neu auf und invalidiert Prozess-Caches. |
| D-06 | **Geschlossen mit Kompatibilitätsgrenze** | Revenue intern mit `Decimal` und `ROUND_HALF_UP`; sämtliche monetären Python-`round()`-Pfade in Analytics, Donors, Battles, App, Telegram und Grid auf `round_half_up()` umgestellt. `DBRow`/JSON bleiben bewusst `float`. |
| D-07 | **Geschlossen** | Pool-Zähler beim Stale-Replacement paarig; auch Open-Fehler geben den Slot korrekt frei. |
| D-08 | **Geschlossen** | Fehlender MariaDB-`GET_LOCK` bricht `init_db()` fail-closed ab, bevor Schema-DDL läuft. |
| D-09 | **Geschlossen** | Schema-Initialisierung in Lifespan oder `asyncio.to_thread`; Async-DB-Guard einschließlich `init_db` verschärft. |
| D-10 | **Geschlossen** | Ungültige `streamer_id` wird vor Cache-Key validiert und als 400/404 statt still globaler Analytics beantwortet. |
| D-11 | **Geschlossen** | Manuelle Gifts benötigen `idempotency_key`, werden auf `manual:<key>` gemappt und mit Session-Validierung idempotent eingefügt. |
| D-12 | **Geschlossen** | Total/Wins/Losses/Draws/Summen/Rivalen verwenden dieselbe deduplizierte Battle-Menge. |
| S-01 | **Geschlossen** | Demo-Seed nur noch bei explizitem `DEMO_MODE=1`. |
| S-02 | **Durch Entfernung erledigt** | Mini-App samt JSON-Token-/`localStorage`-Pfad vollständig entfernt. |
| S-03 | **Geschlossen** | Besucher-IP nur als gesalzener Hash; Query-Masking erweitert, Auth-Pfade von Analytics ausgenommen. |
| S-04 | **Geschlossen** | Web-Collage-Rendering verwendet `reports.send` statt allgemeinem `analytics.view`. |
| S-05 | **Geschlossen** | Alert-Abos lesen und schreiben durchgehend mit `streamers.manage` geschützt. |
| S-06 | **Geschlossen** | Admin-Rollen werden mit `normalize_role()` aufgelöst. |
| S-07 | **Geschlossen** | Stream-Token enthalten einen eigenen HMAC-geschützten Ablauf; Verify prüft Ablauf und Signatur konstant. |
| S-08 | **Durch Entfernung erledigt** | Telegram-GET-Login und damit der beschriebene Login-CSRF-Pfad entfernt; `/logout` besitzt Origin-Prüfung. |
| S-09 | **Geschlossen** | Öffentliche Banner-URLs auf `https:` beschränkt und Links mit `noopener noreferrer` abgesichert. |
| S-10 | **Geschlossen** | One-Time-Flag `env_admin_provisioned`, expliziter One-Shot-Break-Glass, keine Env-Reaktivierung mehr im Access-Check; Revokes/Löschungen, persönliche Denies und operative Warnungsempfänger respektieren den DB-Stand. |
| S-11 | **Geschlossen mit bewusster Grenze** | Redis mit Pflicht-`requirepass` und Persistenz; Ingest/Bot/Scheduler mit minimierten Env-Sets. Der App-Service behält aus Kompatibilitätsgründen ein breiteres `env_file`. |
| S-12 | **Geschlossen** | Docker-API nur noch über read-only Socket-Proxy; Autoheal mit rw-Socket entfernt; Zertifikats-Reload ohne Docker-Schreib-API. |
| S-13 | **Geschlossen** | CI auf Node 22 angeglichen und um Tiklive-`npm ci`, TypeScript-Build und Image-Build erweitert. |
| S-14 | **Adressiert mit Messgrenze** | Zahlreiche gezielte Regressionstests ergänzt und Coverage-Doku ausdrücklich als historische Baseline markiert; es wurde keine neue Coverage-Prozentzahl gemessen. |

### 11.5 Verifikation und verbleibende Grenzen

#### Ausgeführte Abschlussprüfungen

| Prüfung | Ergebnis |
| :--- | :--- |
| Vollständige Pytest-Suite, finaler Lauf | **875 passed, 4 skipped, 550 subtests passed** in 53,87 s |
| Fencing-Fokus inkl. echter MariaDB-Row-Lock-Tests | Bestand; zusätzlich Stop-/Command-Pfade und Claim-Reihenfolge abgesichert |
| Review-Fix-Fokussuites | Revenue/Battles/Perioden/Analytics/Client-IP, Finanz-/Public-/Security-Pfade sowie Bot-/DB-/Rollup-Pfade bestanden |
| `ruff check --no-cache` über das Repository | **All checks passed** |
| Mypy im kuratierten Projekt-Scope | **37 Source-Dateien ohne Befund**; lokal 1.20.2, abweichend vom Dev-Pin |
| `node --check static/*.js` | Bestanden |
| `sh -n docker/nginx-cert-reloader/reload-certs.sh` | Bestanden |
| Tiklive `npm run build` | Bestanden; lokal Node 26.13.0, Projekt/CI Node 22 |
| `docker compose config -q` mit Dummy-Secrets | Bestanden |
| `git diff --check` | Bestanden |
| Unabhängiger Review aller Finding-IDs plus Follow-up | Restpunkte S-10/D-06/Proxy nach Fixes bestätigt geschlossen |

#### Bewusst verbleibende technische Grenzen

- **F-02:** Ein Event ohne stabile Transport-ID kann an einer Tumbling-Fenster-Grenze eine neue Fallback-UID erhalten. Das Fenster ist konfigurierbar und getestet; stabile Transport-IDs bleiben der bevorzugte Pfad.
- **F-04/F-10:** Bei Bestandsduplikaten fehlt der Unique-Index bis zur ausdrücklichen Bereinigung. Die Initialisierung macht darauf aufmerksam, löscht aber nichts still.
- **F-11:** Alert-Zustellung ist At-least-once. Schlägt die Sent-Markierung nach einem tatsächlichen Versand fehl, ist ein Doppelalert möglich. Retry ist fest 15 Sekunden; Deliveries werden nach 30 Tagen aufgeräumt.
- **F-10:** Es gibt kein separates Replay-Log; Reconnect-Dedup beruht auf `UNIQUE(event_uid)`. Ein echter Zwei-Replica-Failover mit TikTok wurde nicht produktiv getestet.
- **D-06:** `DBRow` und JSON verwenden aus Kompatibilitätsgründen weiterhin `float`. Die monetären Berechnungs- und Display-Rundungen sind vereinheitlicht, ein durchgehend decimaler JSON-/ORM-Stack wäre ein separates Refactoring.
- **S-11/S-13:** Der App-Service besitzt weiterhin ein breiteres `env_file`; eine weitere Secret-Minimierung und reproduzierbare Base-Image-Digests sind mögliche zusätzliche Härtung, keine behauptete abgeschlossene Änderung.
- **S-14:** Die alten Coverage-Prozentwerte sind historisch und wurden nicht frisch gemessen.

#### Noch ausstehende operative Validierung

- Echter Sidecar-`SIGHUP` gegen einen Staging-Nginx, echter Zwei-Replica-Failover und ein Backup-Restore mit dokumentiertem RPO/RTO sind noch durchzuführen.
- Autoheal wurde entfernt; ein Ersatz durch Host-Monitoring ist eine separate Betriebsentscheidung.
- Es wurden keine echten TikTok-/Telegram-Angriffe, produktiven Schreibzugriffe oder destruktiven Produktivtests ausgeführt.

### 11.6 Migrations- und Deployment-Hinweise

1. **Vor jeder produktiven Anwendung ein Backup erstellen und die Migration zuerst in Staging proben.** Im Rahmen dieser Arbeit wurde keine produktive Migration ausgeführt.
2. `migrate_battles_dedup.py` und `migrate_sessions_dedup.py` zuerst ohne Flag als Dry-run prüfen, danach explizit mit `--apply` ausführen. Battle-Duplikate werden nach dem protokollierten Plan gemerged und Duplikatzeilen entfernt; ältere Mehrfach-Sessions werden beendet, nicht gelöscht. Anschließend wird der jeweilige Unique-Index ensured.
3. `migrate_money_to_decimal.py` ebenfalls zuerst als Dry-run ausführen. `migrate_revenue_model.py` benötigt bei aktivem Rollup-Gate den vorgesehenen Rebuild-Pfad (`--rebuild-rollups`); danach Caches und Raw-/Rollup-Parität prüfen.
4. Vor einem Compose-Deployment eigene Werte für `REDIS_PASSWORD`, `TIKLIVE_SHARED_SECRET` und `SESSION_SECRET` setzen. Das verwaiste Autoheal-Service-Angebot beim tatsächlich freigegebenen Deployment mit `--remove-orphans` entfernen und Host-Monitoring separat festlegen.
5. In Staging mindestens prüfen: retired Mini-App-/Telegram-Routen 404, lokaler Passwort-Login und Account-Setup, Bot in Privat-/Gruppenchats, Scoped-Key-Allow/Deny, Env-Admin-Revoke/Break-Glass, Alert-Retry, Zwei-Replica-Fencing und Zertifikats-Reload.

### 11.7 Abschließende Bewertung des Implementierungsstands

Die schwerwiegenden Ausgangsbefunde zu Privilege-Escalation, Finanzintegrität, Public-Privacy, XSS/CSV, Ingest-Failover, Alert-Verlusten und Deployment-Secrets wurden im Working Tree adressiert und mit Regressionstests abgesichert. Die zusätzliche unabhängige Prüfung hat zwei nicht von der Suite erfasste Restpfade sichtbar gemacht und deren Schließung anschließend bestätigt.

Der Code-Stand ist damit **implementiert und lokal verifiziert**, aber nicht allein aufgrund dieses Berichts als produktiv ausgerollt zu betrachten. Migrationswahl, Backup, Staging-Failover, Zertifikats-Reload und das eigentliche Deployment bleiben kontrollierte operative Schritte.

**Ende des Audit-Berichts einschließlich Implementierungsnachtrag.**
