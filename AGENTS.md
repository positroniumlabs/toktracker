# AGENTS.md – Codebasis-Leitfaden & Architekturübersicht

Dieses Dokument dient KI-Agenten und Entwicklern als schneller, präziser Leitfaden zum Verständnis der Codebasis, der Systemarchitektur, der Datenflüsse und der Entwicklungsrichtlinien.

---

## 1. Zweck des Projekts

**TT-INTELLIGENCE (TikTok Live Earnings Tracker)** ist eine asynchrone Python-Anwendung (FastAPI), die TikTok-Livestreams in Echtzeit überwacht.

### Kernaufgaben
- **Live-Event-Tracking**: Erfassen von Geschenken (Coins, Diamonds), Zuschauerzahlen und Stream-Status via `TikTokLive`.
- **Finanzmetriken**: Präzise Berechnung von Brutto-Kaufwerten (Viewer-Ausgaben) und Netto-Creator-Auszahlungen in **USD ($)** und **EUR (€)**.
- **Web-Dashboard**: Modernes Web-Interface (Jinja2, CSS, Vanilla JS) für Admins und eine schlanke öffentliche Ansicht (`/public`).
- **Telegram-Bot Integration**: Automatisierte 24h-Reports, Streamer-Statistiken, Live-Status-Checks, Live-Alerts für einzelne Streamer in Privat- und Gruppenchats sowie Account-Anträge mit Einmal-Setup. Das Web-Admin-Panel nutzt lokalen Passwort-Login; Telegram-OAuth, OTP/1-Click und die Mini-App sind vollständig entfernt.
- **Eine Datenbank-Engine**: **MariaDB / MySQL** für Dev, Tests und Produktion (kein SQLite-Laufzeitpfad, kein Dialekt-Übersetzer).

---

## 2. Architektur & Komponenten (Microservices + Redis Bus)

```
                              ┌─────────────────────────┐
                              │    TikTok Livestreams   │
                              └────────────┬────────────┘
                                           │ WebSocket / Protobuf
                                           ▼
┌──────────────────────┐      ┌─────────────────────────┐      ┌──────────────────────┐
│     Telegram-Bot     │      │   TikTok Ingest Worker  │      │ TokTracker Scheduler │
│   (services/bot)     │      │   (services/ingest)     │      │ (services/scheduler) │
└──────────┬───────────┘      └────────────┬────────────┘      └──────────┬───────────┘
           │                               │                              │
           │                               │                              │
           ▼                               ▼                              ▼
    ┌────────────────────────────────────────────────────────────────────────────┐
    │                 Redis 7 (Message-Bus, Leases & Shared State)               │
    │  - tt:events (Streams)     - tt:cmd:* (PubSub)        - tt:rpc:bot (RPC)   │
    │  - tt:lease:* (Sharding)   - tt:diag:* (Telemetrie)   - tt:alert:* (Links) │
    └────────────────────────────────────────────────────────────────────────────┘
                                           ▲
                                           │
┌──────────────────────┐      ┌────────────┴────────────┐
│      Nginx & SSL     │◄────►│   TokTracker Web & API  │
│  (Reverse Proxy/ACME)│      │     (services/api)      │
└──────────────────────┘      └────────────┬────────────┘
                                           │
                                           ▼
                              ┌─────────────────────────┐
                              │  MariaDB / MySQL Engine │
                              │   (shared/database.py)  │
                              └─────────────────────────┘
```

---

## 3. Datei- & Modulübersicht

| Datei / Verzeichnis | Rolle & Hauptaufgaben |
| :--- | :--- |
| [`shared/`](./shared) | **Monorepo Shared Package**: Beinhaltet `config.py`, `schemas.py`, `contracts.py`, `auth_store.py`, `api_deps.py` (FastAPI-Auth-Dependencies), `api_keys.py` (Parser/Scopes/Hash-Matching), `access_policy.py`, `client_ip.py`, `csv_sanitize.py`, `stream_links.py`, `monitor_client.py`, `bot_client.py`, `privacy.py`, `ratelimit.py`, die Chart-Renderer (`widget_chart.py`, `chart_image.py`, `chart_views.py`), die Produktversion (`version.py`, Single Source of Truth) sowie die Bus-Abstraktionen (`shared/bus/redis_bus.py`, `memory_bus.py`). |
| [`shared/db/`](./shared/db) | **Datenbank-Paket**: `_base` (Pool, MariaDB-Verbindung, `get_db`), `schema`, `settings`, `users`, `streamers`, `groups`, `gifts`, `battles`, `donors`, `analytics`, `chat`, `web_analytics`, `api_keys` (Hash-CRUD), `alerts` (Abos + persistente Deliveries), `leases` (DB-Fencing) und `errors`. [`shared/database.py`](./shared/database.py) ist nur noch Re-Export-Fassade. |
| [`services/api/`](./services/api) / [`app.py`](./app.py) | **Web-Dashboard & REST-API Service (FastAPI)**. Verwaltet Web-Routen (`/`, `/panel`, `/public`, `/login`, `/admin`), REST-API (`/api/*`), Auth und CSV-Exporte. Läuft in Produktion mit 1 Uvicorn-Worker und `uvloop` (siehe `command:` in `docker-compose.yml`). |
| [`routers/`](./routers) | **Ausgelagerte FastAPI-Router**: `revenue`, `exports`, `system`, `access`, `api_keys`, `alerts`, `collages` und `account_requests`. Sie werden in `app.py` per `include_router` registriert; Pfade und Berechtigungen bleiben unverändert. Neue fachliche Schnitte gehören hierher, nicht in `app.py`. |
| [`services/ingest/`](./services/ingest) | **TikTokLive Ingest Worker**. Beinhaltet `coordinator.py`, `main.py` und `tiklive_client.py` (Bridge-Client). Überwacht TikTokLive-Streams horizontal skalierbar über Redis-Leases (`tt:lease:*`) mit automatischem Reconcile & Failover. |
| [`services/tiklive/`](./services/tiklive) | **tiklive Webcast Bridge (Node.js 22+)**. Direkter, sign-server-freier TikTok-Webcast-Transport über `tiklive/core` (mit Cookie-Forwarding für 18+-Streams). |
| [`services/bot/`](./services/bot) | **Telegram-Bot Service**. Läuft als geschütztes Singleton mit Leader-Lock (`tt:lock:bot:leader`). Reagiert auf Bot-Befehle und verarbeitet RPC-Anfragen (z.B. Reports und Account-Setup-Nachrichten) via Redis. |
| [`services/scheduler/`](./services/scheduler) | **TokTracker Scheduler Service**. Verwaltet wiederkehrende Aufgaben: automatischen 24h-Report, periodisches Speicherplatz-Monitoring (alle 15 Min) sowie Chat-/API-Call-/Alert-Delivery-Cleanup und Cache-Refresh. |
| [`tiktok_service.py`](./tiktok_service.py) | **TikTok-Monitoring-Engine**. Definiert `StreamerWorker` mit WebSocket-Eventhandlern (`ConnectEvent`, `GiftEvent`, etc.), Streak-Aggregation und uvloop-Unterstützung. |
| [`telegram_service.py`](./telegram_service.py) | **Telegram-Bot-Implementierung**. Befehlshandler, Menüs, Inline-Keyboards und Report-Formatter. |
| [`shared/bot_format.py`](./shared/bot_format.py) | **Bot-Textsystem**. Einheitliche Eyebrows, `<pre>`-Kennzahlen, Status-Glyphen und Message-Chunking im Industrial-Stil. |
| [`docker-compose.yml`](./docker-compose.yml) | **Produktions-Orchestrierung**. Definiert `redis`, `app` (Web/API), `tiklive` (Node-22-Bridge), `ingest` (TikTok Worker), `bot` (Telegram), `scheduler`, `db` (MariaDB), `docker-socket-proxy` (nur lesende Docker-API), `nginx-proxy`, `acme-companion` (SSL) und `nginx-cert-reloader` (Zertifikats-Reload ohne Docker-Schreib-API). |
| [`templates/`](./templates) | **Jinja2-HTML-Templates**: `landing.html` (öffentliche Infoseite unter `/`), `index.html` (Admin-Dashboard inkl. Streamer-Gruppen), `stats.html` (read-only Moderator-Statistiken), `access.html` (Whitelist, Anfragen, Rollen & Scoped API-Keys), `login.html` (lokaler Passwort-Login und Account-Zugang), `public.html` (Öffentliche Streamer-Übersicht). |
| [`static/`](./static) | **Frontend-Assets**: `brand.css` (Industrial-Design-System, Tokens, Dark/Light, lokale Fonts unter `static/fonts/`), `style.css` (gemeinsame App-Komponenten), `landing.css` (öffentliche Infoseite), `dashboard.js` (Dashboard-Logik, Polling, Charts), `stats.js` (read-only Statistik-Seite), `access.js`/`access.css` (Zugriffsverwaltung), `public.js` (öffentliche Tabelle). |

---

## 4. Datenmodell & Datenbankarchitektur

MariaDB/MySQL ist die einzige Engine. [`shared/db/_base.py`](./shared/db/_base.py) stellt `MariaDBConnection`, `MariaDBCursor`, `MariaDBConnectionPool` und `DBRow` bereit. Alle Queries nutzen `?` als Platzhalter; `MariaDBConnection._bind_params()` setzt sie mechanisch auf `%s` um (reiner Paramstyle, keine Semantik-Übersetzung). Natives MariaDB-SQL ist Pflicht – SQLite-Konstrukte werden von [`tests/test_sql_hygiene.py`](./tests/test_sql_hygiene.py) abgewiesen.

**Geldbeträge:** `usd_net`, `eur_net`, `usd_gross`, `eur_gross` (Tabellen `gift_events`, `tiktok_battles`) sind in MariaDB/MySQL als `DECIMAL(14,4)` definiert; `DBRow` normalisiert `Decimal` beim Lesen zentral zu `float`. Die Revenue-Berechnung in `shared/revenue.py` rechnet intern mit `Decimal` und explizitem `ROUND_HALF_UP` auf vier Nachkommastellen; erst die Rückgabe/JSON-Grenze verwendet weiterhin `float`. Monetäre Display-/Report-Rundungen in Analytics, Donor-Radar, Battles, App und Telegram nutzen denselben `round_half_up()`-Helper statt Python-`round()`. Migration bestehender Installationen: `python migrate_money_to_decimal.py [--apply]`.

### Kern-Tabellen:
1. **`streamers`**:
   - `id`, `username`, `display_name`, `avatar_url`, `is_live`, `follower_count`, `current_viewers`, `peak_viewers`, `total_diamonds`, `is_tracking`, `auto_monitor`, `last_seen_live`, `lease_owner` (optionaler DB-Fencing-Owner der aktiven Ingest-Instanz).
2. **`stream_sessions`**:
   - `id`, `streamer_id`, `start_time`, `end_time`, `peak_viewers`, `diamonds_collected`, `status`.
3. **`gift_events`**:
   - `id`, `streamer_id`, `session_id`, `gift_name`, `diamond_count`, `repeat_count`, `total_diamonds`, `sender_username`, `sender_nickname`, `source`, `timestamp`.
4. **`settings`**:
   - Key-Value Store für Währungskurse (`usd_per_diamond`, `gross_usd_per_coin`, `usd_to_eur_rate`, `currency_primary`), Polling-Intervalle, API-Keys und Zugriffsmodi.
5. **`telegram_users`**:
   - Rollen- & Berechtigungstabelle (`user_id`, `username`, `role` [viewer/user/moderator/admin], `is_allowed` [1=erlaubt, 0=wartend, -1=gesperrt]).
6. **`streamer_alerts`**:
   - Live-Alert-Abos pro Streamer und Telegram-Chat (`streamer_id`, `chat_id`, `chat_title`, `created_by_*`, `enabled`, `last_notified_session_id`). Eindeutig pro Streamer/Chat.
7. **`streamer_groups` / `streamer_group_members`**:
   - Many-to-Many-Gruppierung von Streamern als gemeinsamer Analyse-Scope.
   - Felder: `name` (unique), `description`, `color`, `created_at`, `updated_at`;
     Mitglieder mit `UNIQUE(group_id, streamer_id)` und Cascade-Delete.
8. **`api_keys`**:
   - Verwaltete benannte API-Keys mit `secret_hash` (SHA-256, niemals neues Klartext-Secret), `secret_hint`, `scopes`, `enabled`, `created_by/at` und `last_used_at`. Leerer Scope bedeutet Legacy-Vollzugriff; eine explizite Liste begrenzt auf genau diese Web-Capabilities.
9. **`live_alert_deliveries`**:
   - Persistente Live-Alert-Zustellung pro Abo und Session (`UNIQUE(alert_id, session_id)`) mit Event-Metadaten, `status`, `attempts`, `available_at` und Fehlertext. FLV-/HLS-URLs werden nicht in der DB gespeichert; Retries laden kurzlebige Stream-Metadaten bei Bedarf aus Redis nach.

---

## 5. Typische Datenflüsse

### A. TikTok-Live Überwachung
1. User fügt Streamer hinzu oder Anwendung startet (`monitor_manager.autostart_from_db()`).
2. Pro Streamer läuft ein `StreamerWorker` in einem separaten Thread.
3. Der Worker verbindet sich mit dem TikTok-WebSocket.
4. Bei Geschenken fängt `on_gift` die Events ab, puffert Combo-/Streak-Geschenke kurz (`_streak_watchdog_loop`) und persistiert sie über `record_gift_event()` in die Datenbank.
5. Geht ein Streamer offline, schaltet der Supervisor in den Polling-Modus (`_supervisor_loop`), bis der Streamer wieder online geht.
6. Bei einer neuen Live-Session schreibt `on_connect` zuerst idempotente Deliveries in `live_alert_deliveries` und veröffentlicht zusätzlich ein `live_status`-Event auf `tt:event:live_status`. Der Bot sendet sofort und wiederholt offene Zustellungen alle 15 Sekunden sowie beim Start; `last_notified_session_id` und der Unique-Delivery-Key verhindern Doppelalerts.

**F-10 DB-Fencing:** Nach dem Redis-Acquire claimt der Coordinator die Lease vor dem Worker-Start über `claim_streamer_lease()` in `streamers.lease_owner`. Gifts, Chat, Sessions, Runtime-State und Battles prüfen mit `assert_streamer_lease()` per `SELECT ... FOR UPDATE` in **derselben DB-Transaktion** wie ihr Schreibzugriff. Der Row-Lock serialisiert den Owner-Wechsel gegen laufende Alt-Commits; nach einem fremden Claim rollt `LeaseMismatchError` den alten Schreibpfad zurück. `release_streamer_lease()` löscht nur den eigenen Owner (`WHERE lease_owner = ?`). Aufrufe ohne Owner (Monolith/Bestand/manuelle API) bleiben kompatibel und unguarded.

Leases werden erst nach bestätigtem Worker-Thread-Ende freigegeben. `StreamerWorker.stop()` liefert ein Bool, `stop_tracking()`/`pause_tracking()` ein Dict mit `stopped` und `stop_all()` eine Map `username -> stopped`. Bei Exception oder `stopped=False` bleiben DB-Owner und Redis-Lease erhalten; beim Shutdown läuft eine nicht bestätigte Lease kontrolliert über ihre TTL aus. Reconnect-Replays werden über `UNIQUE(event_uid)` dedupliziert; ein separates Replay-Log existiert nicht. Die Tests liegen in `tests/test_db_lease_fencing.py`, `tests/test_coordinator_fencing.py` und `tests/test_ingest_coordinator_stop.py`.

### B. Lokaler Web-Login & Account-Setup
1. Nutzer öffnet `/login` und meldet sich mit einem lokalen Konto über `POST /api/auth/password` an; das Backend setzt das HttpOnly-Cookie `toktracker_session`.
2. Neue Konten können stattdessen unter `/account/request` einen Antrag stellen. Der optionale Einmal-Setup-Link wird über den Telegram-Bot im Privatchat ausgegeben und über `/account/setup` eingelöst.
3. Telegram-OAuth-Widget, OTP/1-Click-Login, Login-Challenges und Mini-App-Auth sind entfernt. Deren frühere Routen liefern bewusst 404; der Bot selbst bleibt in Privat- und Gruppenchats nutzbar. Unter `/access` angelegte oder freigeschaltete `telegram_users` behalten dabei ihre bestehenden Bot-Rollen und Capabilities; entfernt wurde nur der Telegram-Web-Login.

### C. Streamer-Gruppen (Analyse-Scope)

Streamer lassen sich in `streamer_groups` / `streamer_group_members` beliebig
vielen Gruppen zuordnen. Eine Gruppe wirkt als Filter für Dashboard-Analytics,
Bot-Charts (`/chart gruppe:<name>`), `/overview`, `/report` und die
CSV-Exporte (`?group_id=`). Details: [`docs/streamer-groups.md`](./docs/streamer-groups.md).

### D. Dashboard & Reporting
- Das Dashboard pollt `/api/overview?period=today` (oder `24h`, `7d`, `all`).
- [`shared/db/analytics.py`](./shared/db/analytics.py) aggregiert Gesamteinnahmen, Rechner-Kurse (EUR/USD), Top-Spender und Streamer-Rankings.
- Ein automatischer Telegram-Job (`_scheduled_24h_report_job`) sendet alle 24h eine Zusammenfassung in den konfigurierten Chat.

---

## 5b. Zugriffssperre (ACCESS_GATE)

Standard ist `ACCESS_GATE=whitelist`: Die Zugriffssperre in `app.py`
(`access_gate_middleware`, Logik in `shared/access_gate.py`) lässt jede gültige,
nicht gesperrte Session bzw. Inhaber des API-Keys durch. Öffentlich bleiben nur
die lokale Login-/Account-Strecke, `/static`, `/pictures`, `/api/health` und
`/robots.txt`. Entfernte Mini-App-/Telegram-Login-Pfade werden vor dem Gate mit
404 beantwortet und nicht auf `/login` umgeleitet. Abgewiesene Aufrufe erzeugen
keine Analytics-Einträge (Gate liegt außerhalb der Analytics-Middleware) und
tragen `X-Robots-Tag: noindex`.

Die **feingranulare Rechte-Matrix** liegt in [`shared/permissions.py`](./shared/permissions.py):

| Rolle | Rechte (Kurzform) |
| :--- | :--- |
| `viewer` | Nur öffentliche Seiten/APIs (`public.view`) |
| `user` | Zusätzlich Spender-Radar, Chatlogs & Chat-Intelligence (`radar.view`, `chatintel.view`) |
| `moderator` | Zusätzlich interne Statistiken, Exporte & Systemstatus (`analytics.view`, `export.download`, `system.view`) – **keine Schreibrechte** |
| `admin` | Alle Rechte inkl. CRM, Streamer-Verwaltung, Geschenk-Buchung, Einstellungen, Nutzerverwaltung und System-Management |

Ungescopte Legacy-API-Keys werden intern als `admin` behandelt; scoped Keys
erhalten ausschließlich ihre explizit gespeicherten Web-Capabilities und nie
zusätzliche Rollenrechte. Endpunkte sichern sich über
`require_permission(<capability>)` ab; `verify_admin_or_api_key` bleibt der
Admin-only-Fallback. Neue geschützte Endpunkte müssen ein passendes Recht
verwenden, statt pauschal `verify_admin_or_api_key` zu nehmen.

### Multi-API-Keys

Mehrere benannte API-Keys laufen über `TIKTOK_API_KEYS` (Env) bzw. das
Settings-Feld `api_keys` im Format `name:key,name2:key2`; der Legacy-Key
`TIKTOK_API_KEY`/`api_key` bleibt gültig. Env- und DB-Keys werden **kombiniert**
(nicht überschrieben), damit über die UI angelegte Keys auch bei gesetztem
Legacy-Env-Key wirken. Parser und konstantes Matching liegen in
[`shared/api_keys.py`](./shared/api_keys.py), die Auflösung in
`configured_api_key_entries()` / `match_configured_api_key()` in
[`shared/api_deps.py`](./shared/api_deps.py). Neue Prüfstellen müssen diese
Helfer nutzen, nicht `config.api_key` direkt. Die Verwaltung liegt unter
`/access` (Recht `api_keys.manage`) über
[`routers/api_keys.py`](./routers/api_keys.py). Neu angelegte verwaltete Keys
liegen ausschließlich als SHA-256-Hash in `api_keys`; Legacy-Settings-Keys
bleiben per Dual-Read gültig und migrieren beim Scopings/Rotieren in die
Hash-Tabelle. `scopes=null`/leer bedeutet Vollzugriff, ein nicht-leeres Array
vergibt genau diese Capabilities. `bot.*`, leere und unbekannte Scopes sind
ungültig; kritische Scopes und Vollzugriff bleiben Admins beziehungsweise
ungescopten Legacy-Keys vorbehalten.
Details: [`docs/api-keys.md`](./docs/api-keys.md).

### Identität & zusätzliche APIs

- `GET /api/auth/me` liefert die Identität der aktuellen Session bzw. des
  API-Keys (Rolle, effektive Rechte, `api_key_name`) und ist bewusst auch
  anonym erreichbar (`authenticated: false`).
- Live-Alert-Abos (`streamer_alerts`) sind unter `GET/POST/DELETE /api/alerts`
  (plus `/api/v1/alerts`) verfügbar und spiegeln die Bot-Befehle `/alert`.

### Bot-Rechte (`bot.*`)

Telegram-Befehle sind ebenfalls an die Rechte-Matrix gekoppelt, nutzen aber
eigene `bot.*`-Capabilities. Dadurch lässt sich die Bot-Oberfläche unabhängig
von den Web-Modulen steuern. Die zentrale Zuordnung liegt in
[`shared/permissions.py`](./shared/permissions.py) in
`BOT_COMMAND_PERMISSIONS` / `BOT_COMMAND_ALIASES`.

Jeder neue Bot-Befehl muss dort eingetragen und im Handler über
`_authorize(..., require_permission=PERM_BOT_*)` geprüft werden. Die Tests in
[`tests/test_bot_permissions.py`](./tests/test_bot_permissions.py) erzwingen,
dass jeder registrierte `CommandHandler` eine Capability besitzt und der
Handler sie tatsächlich prüft. `/id` bleibt bewusst ohne Prüfung, weil der
Befehl nur den eigenen Status anzeigt.

### Persönliche Rechte (Overrides)

Zusätzlich zur Rolle kann jedes Konto einzelne Capabilities persönlich
erhalten oder verlieren. Die Auflösung erfolgt zentral in
[`shared/permissions.py`](./shared/permissions.py):

```text
Effektive Rechte = Rollenrechte + persönliche Grants - persönliche Denies
```

- **Deny gewinnt** immer, danach Grant, danach Rolle.
- Gesperrte Konten (`is_allowed <= 0`) haben weiterhin keine Rechte.
- Es zählen nur Capabilities aus `ALL_PERMISSIONS`; `bot.*` ist inklusive.
- Die Overrides liegen in `telegram_user_permissions` und werden pro Request
  in die Session aufgelöst (`_verify_session_token` in `app.py`), damit
  Änderungen ohne erneuten Login wirken.
- Verwaltet wird die Schicht unter `/access` über **Rechte** pro Konto sowie
  `GET/PUT /api/telegram/users/{id}/permissions`.
- Niemand darf die eigenen Rechte ändern. Es können nur Rechte vergeben oder
  entzogen werden, die das handelnde Konto selbst besitzt. Kritische Rechte
  (`users.manage`, `settings.manage`, `system.manage`) bleiben Admins
  vorbehalten.

Die dedizierte Verwaltungsoberfläche unter `/access` bündelt Whitelist, offene
Anfragen, Sperren und die Rollen-/Rechte-Matrix. Sie erfordert
`users.manage`; Änderungen laufen über die bestehenden Telegram-Nutzer-APIs.

### Env-Admins & Break-Glass (S-10)

- `TELEGRAM_ALLOWED_USERS` provisioniert numerische Env-IDs beim ersten
  `init_db()` mit `env_admin_provisioned=0` einmalig als Admin und setzt das Flag
  danach auf `1`. Der Telegram-Access-Check provisioniert niemals selbst Admins.
- Danach sind Revokes und Löschungen autoritativ: weder `init_db()` noch der
  Access-Check reaktivieren das Konto. Auch operative Warnungen verwenden nur
  aktive Admin-Konten aus der DB, nicht mehr die rohe Env-Liste. Neue Env-IDs
  nach der Initialprovisionierung bleiben ebenfalls pending und benötigen
  `/allow` oder Break-Glass. Persönliche Grants/Denies gelten auch für Env-IDs.
- Für einen dokumentierten Notfall setzt ein Operator in `settings` den Wert
  `env_admin_break_glass` auf `1` und führt `init_db()` erneut aus (etwa über
  einen kontrollierten Service-Neustart). Dabei werden die konfigurierten Env-IDs
  reaktiviert oder neu angelegt, der Vorgang
  geloggt und der Schalter anschließend wieder auf `0` gesetzt. Break-Glass ist
  bewusst kein dauerhafter Env-Admin-Automatismus.

Die öffentliche Infoseite unter `/` wird über `LANDING_PAGE_ENABLED=1`
(Default) aktiviert und ist bewusst für alle erreichbar. Bei `0` liefert `/`
wieder das öffentliche Live-Panel und unterliegt dem Gate. `/public` und
`/panel` bleiben in beiden Fällen eigenständige Live-Panel-Routen.

Neue öffentliche Endpunkte müssen bewusst in `shared/access_gate.py`
(`EXEMPT_PATHS`) eingetragen werden — sonst sind sie automatisch gesperrt.

### Produktionsdomain & optionaler Unterpfad (`APP_BASE_PATH`)

Die Produktion läuft unter `https://track.positronium.dev` ohne Prefix. Dafür
sind `DOMAIN_NAME=track.positronium.dev`, ein leerer `APP_BASE_PATH`,
`APP_PUBLIC_URL=https://track.positronium.dev` und
`TELEGRAM_WEBAPP_URL=https://track.positronium.dev/public` vorgesehen.
`DOMAIN_NAME` steuert in Compose auch `VIRTUAL_HOST` und `LETSENCRYPT_HOST`.
`TELEGRAM_WEBAPP_URL` ist trotz des historischen Namens nur die Basis-URL für
normale Web-Panel-Buttons und Account-Setup-Links, kein OAuth-/Mini-App-Schalter.
Für den Compose-Start sind außerdem eigene, URL-sichere Werte für
`REDIS_PASSWORD` und `TIKLIVE_SHARED_SECRET` Pflicht. Redis-Passwort und
Tiklive-Secret nicht aus Standardwerten ableiten; das Redis-Passwort nicht
percent-encodieren, weil derselbe Wert in `requirepass` und `REDIS_URL` steht.
Der ACME-Reload erfolgt über `nginx-cert-reloader` im PID-Namespace des Nginx-
Containers; die Docker-API bleibt read-only.

Für eine andere Installation unter einem URL-Prefix wie `/track` sind weiterhin
nötig:

1. `APP_BASE_PATH=/track` in der App-Umgebung setzen; Compose überschreibt den
   Wert nicht mehr fest.
2. Der Reverse-Proxy sendet `X-Forwarded-Prefix: /track` und reicht den Pfad
   unverändert durch.
3. Der Proxy routet den Prefix auf die App. Der vorhandene Service
   `positronium-track` ist seit der Umstellung auf die Subdomain nur noch ein
   308-Legacy-Redirect, kein App-Gateway mehr.

Die Middleware `base_path_middleware` in `app.py` entfernt den Präfix vor dem
Routing, setzt `request.state.base_path` und ergänzt ihn wieder in
`Location`-Headern. Templates verwenden
`<base href="{{ request.state.base_path }}/">` und relative Asset-/API-Pfade;
JavaScript nutzt für serverseitige Redirect-Pfade `appUrl()`. Tests in
[`tests/test_base_path.py`](./tests/test_base_path.py) decken Root- und
Prefix-Betrieb ab.

## 6. Richtlinien für KI-Agenten bei Änderungen

Beachte bei Änderungen an der Codebasis zwingend folgende Regeln:

1. **Natives MariaDB-SQL schreiben**:
   - Kein SQLite-Dialekt (`INSERT OR IGNORE/REPLACE`, `PRAGMA`, `AUTOINCREMENT`, `MAX(a, b)` als 2-Arg-Funktion). Upserts laufen über `INSERT ... ON DUPLICATE KEY UPDATE`, Maxima über `GREATEST()`.
   - Schema-Änderungen gehören in `_init_schema()` in [`shared/db/schema.py`](./shared/db/schema.py) **plus** eine `_ensure_column`/`_ensure_index`-Migration für bestehende Installationen. Neue Spalten immer vor Indizes anlegen.
   - `tests/test_sql_hygiene.py` erzwingt, dass keine SQLite-Konstrukte zurückkehren.

2. **Threading & Asyncio Isolation**:
   - `tiktok_service.py` nutzt dedizierte Worker-Threads mit eigenen Event-Loops. Blockierende I/O-Operationen müssen vorsichtig gehandhabt werden.
   - Der Telegram-Bot läuft asynchron im Hauptprozess unter FastAPI. Niemals den Event-Loop mit synchronen Endlosschleifen blockieren.
   - DB-Zugriffe immer über den Kontextmanager `with get_db() as conn:` kapseln.
   - Endpunkte mit DB-Bedarf werden als `def` deklariert (FastAPI nutzt dann den
     Threadpool) oder kapseln den Zugriff in `asyncio.to_thread`. Ein synchroner
     DB-Aufruf in `async def` blockiert den Event-Loop;
     [`tests/test_async_db_guard.py`](./tests/test_async_db_guard.py) erzwingt das.
   - Neue DB-Funktionen im passenden Modul unter `shared/db/` ergänzen und in `shared/db/__init__.py` re-exportieren.

3. **API & Schemas**:
   - Neue Request/Response-Objekte in [`schemas.py`](./schemas.py) definieren.
   - API-Endpunkte in [`app.py`](./app.py) mit `require_permission(<capability>)` aus der Rechte-Matrix ([`shared/permissions.py`](./shared/permissions.py)) absichern, es sei denn, sie sind explizit öffentlich (wie `/public` oder `/api/auth/*`). `verify_admin_or_api_key` bleibt bewusster Admin-only-Fallback und ist kein Standard-Schutzmechanismus mehr.
   - Abwärtskompatibilität: Viele Endpunkte sind sowohl unter `/api/...` als auch `/api/v1/...` registriert. Neue fachliche Endpunkte erhalten ebenfalls einen `/api/v1`-Alias; Auth- und Public-Pfade bleiben unversioniert.

4. **Fehlertoleranz**:
   - Wenn der Telegram-Bot nicht erreichbar ist (z.B. falscher Token), darf FastAPI nicht abstürzen. Das System ist fehlertolerant aufgebaut (`telegram_bot_service.start()` fängt Fehler isoliert ab).

### Design-System & Frontend

Verbindlicher Styling-Guide: [`docs/design-system.md`](./docs/design-system.md).

Kurzregeln für neue Seiten:

- Von [`templates/base.html`](./templates/base.html) erben; `brand.css` wird dort global geladen.
- Header über `partials/app_header.html`, Footer über `partials/footer.html` einbinden – keinen eigenen Header-Markup duplizieren.
- Nur Tokens/Komponenten aus [`static/brand.css`](./static/brand.css) verwenden. Keine Inline-Styles, Gradients, Glows oder hardcodierten Farben.
- Dark **und** Light prüfen; alle vorhandenen Seiten unterstützen beide Themes.
- Sichtbare Marke ist `brand_name`/`brand_wordmark` (`TT-INTELLIGENCE`). Technische Identifier (`toktracker_session`, `toktracker_*`, Redis-/Docker-/DB-Namen) bleiben unverändert.
- Bei CSS-/JS-Änderungen die `?v=`-Version der betroffenen Datei in den Templates erhöhen.
  Diese Asset-Token sind Datei-Cache-Buster und **unabhängig** von der Produktversion
  (`shared/version.py`); die Produktversion wird im Footer und in `/api/health` angezeigt.
- [`tests/test_branding.py`](./tests/test_branding.py) und [`tests/test_frontend_assets.py`](./tests/test_frontend_assets.py) bei neuen Seiten/Assets mitpflegen.

### API-Only-Modus

- `API_ONLY=1` registriert nur API-Routen; UI-Seiten laufen über den
  `ui_route`-Helper in `app.py`. Neue HTML-Seiten **müssen** `@ui_route(...)`
  statt `@app.get(...)` verwenden, sonst erscheinen sie auch im API-Only-Modus.
- Statische Mounts (`/static`, `/pictures`) werden in diesem Modus nicht
  registriert; `/api/health` bleibt öffentlich.
- Details und Deployment-Beispiel: [`docs/api-only.md`](./docs/api-only.md).

---

## 7. Wichtige Befehle

### Anwendung starten
```bash
# Kompletter Stack (Produktion)
docker compose up -d --build

# Nur Web/API-Service neu bauen und starten
docker compose build app && docker compose up -d app

# Lokal ohne Docker (Port 5000)
python -m uvicorn app:app --host 0.0.0.0 --port 5000
```

### Migration von SQLite zu MariaDB
SQLite ist nur noch ein Importformat für Altinstallationen. Das Migrationsskript
(`migrate_sqlite_to_mysql.py`) wurde mit dem Umstieg auf MariaDB-only entfernt;
es liegt in der Git-History der letzten Release-Version:

```bash
git show <letzte-release>:migrate_sqlite_to_mysql.py > /tmp/migrate_sqlite_to_mysql.py
docker exec -i toktracker_app python /tmp/migrate_sqlite_to_mysql.py
```

`DB_ENGINE=sqlite` wird beim Start mit einer klaren Fehlermeldung abgewiesen.

### Qualitätssicherung
```bash
ruff check .          # Lint
mypy                  # Typen (kuratierter Scope, siehe pyproject.toml)
pytest -q             # Testsuite (eigene MariaDB-Test-DB pro Lauf)
./run_tests.sh        # Testsuite im laufenden Container (inkl. Redis-Pfade)
```

### Tests ausführen (Ressourcensparend, Quotenfrei & Rückstandslos)
```bash
# Führt alle Tests im Container aus und löscht die Testdateien danach automatisch:
./run_tests.sh

# Oder direkt in der lokalen Python-Umgebung:
python tests/run_tests.py
```
