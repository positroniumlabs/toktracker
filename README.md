# TT-INTELLIGENCE

**Live Earnings Intelligence** – erfasst TikTok-Livestreams in Echtzeit, berechnet Brutto-/Netto-Einnahmen in USD und EUR, visualisiert sie in einem Web-Dashboard und liefert Reports über einen Telegram-Bot.

> Markenhinweis: Die sichtbare Oberfläche heißt **TT-INTELLIGENCE**. Technische
> Bezeichner (Cookies, localStorage-Keys, Redis-Prefixe, Docker-Services,
> Datenbank-Namen) bleiben aus Kompatibilitätsgründen unter `toktracker`.
> Die Marken-Konstanten liegen zentral in [`shared/branding.py`](./shared/branding.py).

![Version](https://img.shields.io/badge/version-3.0.0-2ea043)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.162-009688?logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![MariaDB](https://img.shields.io/badge/MariaDB-11-003545?logo=mariadb&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

---

## Funktionsumfang

| Bereich | Funktionen |
| :--- | :--- |
| **Live-Tracking** | Geschenke (Coins/Diamonds) in Echtzeit, Combo-/Streak-Aggregation, Zuschauerzahlen, Stream-Sessions, Battle-Erkennung (1v1, 2v2, 1v1v1, 1v1v1v1) |
| **Finanzen** | Brutto-Kaufwert (Zuschauer) und Netto-Auszahlung (Creator) in USD und EUR, konfigurierbare Kurse, Periodenfilter (today/24h/7d/30d/all) |
| **Web-Oberfläche** | Öffentliche Infoseite (`/`), Öffentliches Read-Only-Panel (`/public`), Admin-Dashboard (`/admin`), Moderator-Statistiken (`/stats`), Analytics (`/site-analytics`), Spender-Radar (`/donor-radar`), Chat-Intelligence (`/chat-intelligence`) |
| **Telegram-Bot** | 24h-Reports, Streamer-Statistiken, Live-Status (`/live`), Live-Alerts für einzelne Streamer in Privat- und Gruppenchats (`/alert`), Whitelist-Verwaltung, Kontoanträge mit Einmal-Setup im Privatchat |
| **Sicherheit** | HMAC-signierte Sessions, Argon2id-Passwort-Hashes, Whitelist/Rollen, Rate-Limiting auf Auth-Endpunkten, Datenschutz-Maskierung auf öffentlichen Flächen |
| **Betrieb** | Microservices mit Redis-Bus, horizontales Ingest-Sharding über Leases, Leader-Locks, Healthchecks, Docker-Compose mit Nginx + Let's Encrypt |

### Live-Alerts im Telegram-Bot

In Privat- und Gruppenchats können berechtigte Nutzer Live-Benachrichtigungen für einzelne Streamer abonnieren:

- `/alert @streamer` – Alert in diesem Chat aktivieren
- `/alert off @streamer` – Alert deaktivieren
- `/alert list` – aktive Alerts anzeigen

Der Streamer muss für das Auto-Monitoring markiert sein (z.B. per `/track @streamer`), damit TT-INTELLIGENCE den Live-Gang erkennt. Der Bot verschickt den Alert an alle abonnierten Chats.

---

## Architektur

```
TikTok Live ──WebSocket──▶ ingest (Worker + Lease-Sharding) ─┐
                                                             ├─▶ Redis 7 (Bus, Leases, Rate-Limits)
api (FastAPI, Web + REST) ◀──PubSub/Streams──────────────────┤
bot (Telegram, Leader-Lock) ◀────────RPC─────────────────────┤
scheduler (Reports, Cleanup, Disk-Monitoring) ◀──────────────┘
                                                             │
                                                       MariaDB / MySQL
```

| Pfad | Rolle |
| :--- | :--- |
| `app.py` | FastAPI-App: Web-Routen, REST-API, Auth, Exports |
| `shared/` | Config, DB-Schicht (MariaDB/MySQL), Schemas, Bus, Auth, Clients |
| `services/api`, `services/ingest`, `services/bot`, `services/scheduler` | Service-Einstiegspunkte |
| `tiktok_service.py` | TikTokLive-Worker, Event-Handler, Reconnect-Supervisor |
| `telegram_service.py` | Bot-Befehle, Menüs, Report-Formatter |
| `templates/`, `static/` | Jinja2-Templates und Frontend-Assets |
| `tests/` | Testsuite (isolierte MariaDB-DB pro Lauf, optional Redis) |

Details für Entwicklung und Betrieb: [`AGENTS.md`](./AGENTS.md).

---

## Quickstart

```bash
# 1. Konfiguration anlegen
cp .env.example .env
#    Pflicht: DOMAIN_NAME, SSL_EMAIL, MYSQL_ROOT_PASSWORD, MYSQL_PASSWORD,
#             TIKTOK_API_KEY, TELEGRAM_BOT_TOKEN, SESSION_SECRET,
#             REDIS_PASSWORD und TIKLIVE_SHARED_SECRET (jeweils eigene Werte)

python -c "import secrets; print(secrets.token_hex(32))"   # SESSION_SECRET
python -c "import secrets; print(secrets.token_hex(24))"   # REDIS_PASSWORD (hex)
python -c "import secrets; print(secrets.token_hex(32))"   # TIKLIVE_SHARED_SECRET

# 2. Stack starten
docker compose up -d --build

# 3. Healthcheck prüfen (DNS und SSL müssen auf DOMAIN_NAME zeigen)
docker compose ps
curl -f "https://${DOMAIN_NAME}/api/health"
```

Ohne Docker (nur API/UI gegen die Compose-Datenbank):

```bash
docker compose up -d db
pip install -r requirements.txt
MYSQL_HOST=127.0.0.1 python -m uvicorn app:app --host 0.0.0.0 --port 5000
```

MariaDB/MySQL ist die einzige Engine – es gibt keinen SQLite-Laufzeitpfad mehr.
Bestehende SQLite-Installationen migrieren mit `migrate_sqlite_to_mysql.py` aus
der letzten Release-Version (siehe Git-History).

---

## Konfiguration

Alle Variablen liegen in `.env` (siehe [`.env.example`](./.env.example)). Die wichtigsten:

| Variable | Zweck |
| :--- | :--- |
| `SESSION_SECRET` | Signatur der Admin-Sessions (min. 32 Zeichen, Pflicht in Produktion) |
| `TIKTOK_API_KEY` | Einzelner API-Key (Legacy) für externe Skripte (`X-API-Key`-Header) |
| `TIKTOK_API_KEYS` | Mehrere benannte API-Keys (`name:key,name2:key2`); bestimmt den primären Service-Key, ein davon verschiedenes `TIKTOK_API_KEY` bleibt zusätzlich gültig (siehe [docs/api-keys.md](./docs/api-keys.md)) |
| `ADMIN_PASSWORD` | Deprecated Migration-Fallback ohne Benutzername; nach der Migration entfernen |
| `TELEGRAM_BOT_USERNAME` | Username desselben Bots ohne `@` für öffentliche Bot-Links (z.B. Deep Link aus `/account/request`) |
| `MYSQL_*` | Verbindung zur MariaDB/MySQL-Datenbank (einzige Engine) |
| `REDIS_PASSWORD` | Pflicht in Compose für Redis `requirepass`; nur `A-Z`, `a-z`, `0-9`, `_` und `-` (empfohlen: hex), nicht percent-encodieren |
| `REDIS_URL` | Aktiviert Bus, Leases und verteilte Rate-Limits; in Compose wird die interne URL aus `REDIS_PASSWORD` gebaut |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_ALLOWED_USERS` | Bot und Whitelist |
| `SESSION_COOKIE_SECURE` | `auto` (nur HTTPS), `1` oder `0` |
| `ENABLE_API_DOCS` | `/docs`, `/redoc`, `/openapi.json` freischalten (Default: `0`) |
| `API_ANALYTICS_ENABLED` | API-Call-Logging in `api_calls` (Default: `1`). Ausschalten für maximale API-Performance |
| `API_ANALYTICS_SAMPLE_RATE` | Stichprobe für API-Call-Logging zwischen `0.0` und `1.0` (Default: `1.0` = 100 %) |
| `API_CALLS_RETENTION_DAYS` | Aufbewahrung der API-Call-Logs in Tagen (Default: `30`, `0` = unbegrenzt) |
| `CHAT_RETENTION_DAYS` | Aufbewahrung der Chat-Nachrichten in Tagen (Default: `7`, `0` = unbegrenzt) |
| `ANALYTICS_SWR_ENABLED` | Stale-While-Revalidate für Analytics (Default: `1`) |
| `ANALYTICS_STALE_TTL_SECONDS` | Max. Alter, das ein abgelaufener Analytics-Cachewert noch sofort ausgeliefert wird (Default: `300`) |
| `ANALYTICS_REDIS_CACHE_ENABLED` | Analytics-Ergebnisse zusätzlich in Redis teilen (Default: `1`, nur mit `REDIS_URL`) |
| `ACCESS_GATE` | `whitelist` (Default): nur per Telegram freigeschaltete Nutzer/API-Key kommen an die App, alle anderen landen auf `/login`. `off` = öffentlicher Betrieb |
| `API_ONLY` | `1`: nur API-Routen; Weboberfläche und statische Assets werden nicht ausgeliefert (404). Default: `0` (siehe [docs/api-only.md](./docs/api-only.md)) |
| `LANDING_PAGE_ENABLED` | `1` (Default): `/` zeigt die öffentliche Infoseite. `0`: `/` zeigt wieder das öffentliche Live-Panel (und unterliegt dem Gate) |
| `APP_BASE_PATH` | Optionaler URL-Prefix, z.B. `/track` für `https://domain/track`. Leer = Root-Betrieb. Setzt einen passenden Proxy mit `X-Forwarded-Prefix` voraus |
| `APP_PUBLIC_URL` | Öffentliche Basis-URL inkl. Prefix für die Einmal-Setup-Links aus dem Kontoantrags-Flow, z.B. `https://domain/track`. Leer = Ableitung aus `TELEGRAM_WEBAPP_URL` oder Request-Origin |
| `TELEGRAM_WEBAPP_URL` | Trotz historischem Namen nur noch Basis-URL für normale Web-Panel-Buttons im Bot und für Konto-Setup-Links; aktiviert kein OAuth und keine Mini-App |
| `APP_TIMEZONE` | IANA-Zeitzone für alle Zeitstempel (DB, Dashboard, Reports). Default: `Europe/Berlin`. Wird beim Start per `TZ`/`tzset()` gesetzt |
| `TIKTOK_TRANSPORT_MODE` | Webcast-Transport: `hybrid` (Default: `tiklive` primär, `TikTokLive` als Fallback), `tiklive` oder `tiktoklive` |
| `TIKLIVE_BRIDGE_URL` | Interne WebSocket-URL der Node-22-`tiklive`-Bridge (Default: `ws://tiklive:8090/ws`) |
| `TIKLIVE_SHARED_SECRET` | Pflicht in Compose; gemeinsames HMAC-Secret für Bridge und Ingest, ohne gültige Signatur akzeptiert `/ws` keine Verbindung |
| `TIKTOK_SIGN_API_KEY` | Optionaler Euler-Stream-Sign-Key für den `TikTokLive`-Fallback |
| `TIKTOK_WS_PROXY` | Optionaler Proxy nur für die TikTok-WebSocket-Verbindung. Leer = Fallback auf `TIKTOK_WEB_PROXY` |
| `TIKTOK_STALL_TIMEOUT_SECONDS` | Zeit ohne WebSocket-Frame, nach der der Worker die Verbindung zwangsweise neu aufbaut (Default: `120`) |
| `TIKTOK_RECONNECT_*` | Basis, Maximum und Jitter des Reconnect-Backoffs (`5`, `120`, `0.25`) |
| `TIKTOK_SIGN_COOLDOWN_SECONDS` | Mindest-Cooldown nach einem Sign-API-429, global über Redis (Default: `60`) |
| `TIKTOK_SESSION_GRACE_SECONDS` | Kurze Offline-Meldungen beenden die Stream-Session erst nach dieser Grace-Period (Default: `90`) |
| `LIVE_ALERT_MIN_OFFLINE_MINUTES` | Mindest-Offline-Zeit, bevor ein neuer Stream einen Telegram-Live-Alert auslöst (Code-Default: `5`; `.env.example` setzt `30`) |

### Web-Login

Lokale Konten werden in `web_users` gespeichert; Passwörter werden ausschließlich
als Argon2id-Hash abgelegt. Den ersten Administrator legst du interaktiv an:

```bash
python3 bootstrap_web_user.py --username admin
```

Für die einmalige Übernahme des bisherigen ENV-Passworts:

```bash
python3 bootstrap_web_user.py --username admin --migrate-admin-password
```

Verwaltung ohne direktem SQL-Zugriff:

```bash
python3 bootstrap_web_user.py --list
python3 bootstrap_web_user.py --username admin --block
python3 bootstrap_web_user.py --username admin --unblock
python3 bootstrap_web_user.py --username admin --role viewer --update-role
python3 bootstrap_web_user.py --username admin --delete
```

Solange `ADMIN_PASSWORD` gesetzt ist, bleibt zusätzlich ein getrennter
Notfall-Login auf `/login` sichtbar. Nach der Migration sollte die Variable
entfernt werden.

Der Web-Login erfolgt ausschließlich über lokale Konten (Endpunkt
`POST /api/auth/password`, HMAC-signiertes Session-Cookie). Die früheren
Telegram-Web-Logins (Login-Widget, OTP/1-Click) und die Telegram Mini-App
sind vollständig entfernt; ihre bisherigen Pfade (`/app`, `/miniapp`,
`/webapp`, `/api/miniapp/*`, `/api/auth/telegram/*`) antworten bewusst mit
`404`. `TELEGRAM_BOT_TOKEN` und `TELEGRAM_BOT_USERNAME` beschreiben
weiterhin denselben Bot – für Bot-Befehle, die Whitelist und den
Kontoantrags-Flow unten, nicht für einen Web-Login. Die Whitelist
autorisiert weiterhin nur numerische Telegram-IDs, keine Benutzernamen.
Unter `/access` angelegte oder freigeschaltete `telegram_users` behalten ihre
Bot-Rechte in Privat- und Gruppenchats; entfernt wurde ausschließlich die
Verwendung des Telegram-Kontos als Web-Login.

### Kontoanträge mit Einmal-Setup

Über `/account/request` können Besucher einen lokalen Web-Zugang beantragen.
Der Flow ist bewusst vom Telegram-Whitelist getrennt:

1. Der Antrag enthält Wunsch-Benutzername, Telegram-Username und optional eine
   Nachricht – **kein Passwort** und keine Rollenauswahl.
2. Ein Deep Link öffnet den Bot im Privatchat. Dort werden die unveränderliche
   Telegram-ID, der aktuelle Username und die private Chat-ID verifiziert.
   Dabei entsteht kein `telegram_users`-Eintrag und keine Bot-Berechtigung.
3. Administratoren prüfen den Antrag unter `/access` (`users.manage`) und wählen
   bei der Freigabe die lokale Web-Rolle.
4. Erst danach sendet der Bot einen kurzlebigen Einmal-Link in den verifizierten
   Privatchat. Das Passwort wird erst auf dieser Setup-Seite mit Argon2id
   gehasht; erst dann entsteht das aktive `web_users`-Konto.

Telegram-Link und Setup-Link laufen nach 24 bzw. 48 Stunden ab und sind nach
Verwendung ungültig. Bei einem Versandfehler zeigt `/access` den Status und
erlaubt einen Retry mit einem neuen Link. Für die externe Setup-URL sollte
`APP_PUBLIC_URL` gesetzt sein; alternativ wird `TELEGRAM_WEBAPP_URL` ausgewertet.

### Produktionsdomain & optionaler Unterpfad

Die Produktion läuft unter `https://track.positronium.dev` ohne URL-Prefix:

```dotenv
DOMAIN_NAME=track.positronium.dev
APP_BASE_PATH=
APP_PUBLIC_URL=https://track.positronium.dev
TELEGRAM_WEBAPP_URL=https://track.positronium.dev/public
```

`DOMAIN_NAME` steuert in Compose auch `VIRTUAL_HOST` und `LETSENCRYPT_HOST`.
DNS für die Subdomain muss auf den Server zeigen; Ports 80/443 werden für
Let's Encrypt benötigt. `TELEGRAM_WEBAPP_URL` ist trotz des historischen
Namens nur noch die Basis-URL für normale Web-Panel-Buttons im Bot und für
Konto-Setup-Links; es aktiviert kein OAuth und keine Mini-App.

Der bisherige Dienst `positronium-track` ist nur noch ein Legacy-Redirect:
`https://positronium.dev/track/...` wird per HTTP 308 auf die neue Subdomain
umgeleitet, einschließlich Pfad und Querystring. Die Datei liegt unter
[`nginx/positronium-track.conf`](./nginx/positronium-track.conf).

Für eine andere Installation unter einem Unterpfad bleibt `APP_BASE_PATH`
über `.env` konfigurierbar. Der Reverse-Proxy muss dann denselben Prefix als
`X-Forwarded-Prefix` senden; die Compose-Datei überschreibt den Wert nicht
mehr fest.

### Ingest-Robustheit & Runbook

Der Ingest-Worker erkennt drei Fehlerklassen selbstständig:

1. **Stall:** `state=connected`, aber seit `TIKTOK_STALL_TIMEOUT_SECONDS` kein
   WebSocket-Frame. Der Worker trennt die Verbindung, zählt
   `stall_reconnects` hoch und verbindet mit Backoff neu.
2. **Offline / Stream-Ende:** `state=polling_offline`. Kurze Offline-Meldungen
   behalten die Session für `TIKTOK_SESSION_GRACE_SECONDS` aktiv, damit ein
   TikTok-Aussetzer keinen neuen Stream anlegt.
3. **Sign-API-Rate-Limit:** Der Worker setzt einen globalen Redis-Cooldown
   (`tt:ratelimit:sign`). Alle Ingest-Instanzen warten, statt die Quote weiter
   zu belasten.

**Live-Alerts:** Ein neuer Stream löst nur dann einen Telegram-Alert aus, wenn
der Streamer zuvor mindestens `LIVE_ALERT_MIN_OFFLINE_MINUTES` (Code-Default: 5;
`.env.example`: 30) offline war. Kurze Stream-Neustarts und Reconnects werden
übersprungen. Zustellungen werden pro Abo und Session persistent gespeichert,
bei Fehlern alle 15 Sekunden wiederholt und beim Bot-Start nachgeholt. Bei
einem geordneten Ingest-Stopp bleibt die aktive Session offen und wird beim
nächsten Start wiederverwendet.

Sichtbare Diagnose pro Streamer im Dashboard und unter `/api/system`:

- `Frame Xs` – Alter des letzten WebSocket-Frames
- `Reconnects`, `Stalls`, `Rate-Limits`
- `last_disconnect_reason`, `close_code`
- `Retry HH:MM:SS` – nächster geplanter Verbindungsversuch

**Wenn alle verbundenen Worker im Stack keine Frames mehr liefern**, meldet der
Docker-Healthcheck den Ingest unhealthy. Docker Compose startet unhealthy
Container nicht automatisch neu; dann `docker compose restart ingest` ausführen.
Bei zwei Ingest-Replicas übernimmt die andere Instanz die Leases nach Ablauf
der 60-Sekunden-TTL; Renews laufen alle 20 Sekunden unabhängig von Worker-Stopps.
Zusätzlich zum Redis-Owner schützt `streamers.lease_owner` alle Event-, Chat-,
Session-, Runtime- und Battle-Schreibtransaktionen per `SELECT ... FOR UPDATE`
(Details: [AGENTS.md](./AGENTS.md)). Ein alter Owner kann nach einem Failover
daher nicht mehr committen. Freigaben erfolgen nur nach bestätigtem Thread-Ende;
bei einem Stop-Timeout oder Fehler bleiben DB-Owner und Lease bestehen beziehungsweise
laufen beim Shutdown kontrolliert über die TTL aus.

**Wenn ein einzelner Streamer hängt:** zuerst `Frame`-Alter und
`last_disconnect_reason` prüfen. Der Watchdog sollte innerhalb von
`TIKTOK_STALL_TIMEOUT_SECONDS` selbst neu verbinden. Bleibt der Worker trotzdem
stehen, den Worker über das Dashboard stoppen/starten oder den Ingest-Container
neu starten.

### Revenue-Modell & Bandbreiten

Die Einnahmen werden über konfigurierbare **Revenue-Profile** geschätzt:

- `coin_price_usd` – effektiver Brutto-Coinpreis (App-Store/Web/Bundle/Land)
- `creator_share_pct` – Creator-Anteil
- `agency_share_pct`, `payout_fee_pct`, `tax_pct` – weitere Abzüge
- `fx_rate` – USD → EUR
- Unsicherheitswerte für Coinpreis, Creator-Anteil, Agency, Steuern und FX

Jedes Gift-Event speichert die verwendeten Faktoren als **Snapshot**. Spätere
Profiländerungen verändern die Vergangenheit daher nicht. Das Dashboard zeigt
neben der exakten Schätzung eine Bandbreite.

Im Admin-Panel unter **System, Kurse & Logs → Revenue-Modell** lassen sich
Profile bearbeiten und Streamern zuordnen. Für den Pakistan-Streamer ist das
Profil **„Pakistan (DE-Zuschauer)“** vorbereitet (Brutto-Region DE,
Creator-Region PK).

Die einmalige Migration für den Cutoff `2026-11-01`:

```bash
# Dry-Run
docker exec toktracker_app python migrate_revenue_model.py

# anwenden (Gift-Events und Battles ab 2026-11-01)
docker exec toktracker_app python migrate_revenue_model.py --apply
```

Events vor dem Cutoff bleiben als Legacy-Snapshots unverändert.

---

## Sicherheit & Datenschutz

- **Zugriffssperre:** Mit `ACCESS_GATE=whitelist` (Default) erfordern `/public`,
  `/panel`, das Admin-Dashboard und die Daten-APIs eine aktive lokale Session
  oder einen gültigen API-Key. Öffentlich bleiben `/login`, `/logout`,
  `/account/request`, `/account/setup` samt zugehöriger APIs, statische Assets,
  `/api/health`, `/robots.txt` sowie `/go/`-Links; `/` ist zusätzlich öffentlich,
  solange `LANDING_PAGE_ENABLED=1` gesetzt ist.
  Nicht freigeschaltete Besucher werden auf `/login` umgeleitet, API-Aufrufe
  erhalten `401`. Zusätzlich sendet der Server `X-Robots-Tag: noindex` und
  `robots.txt` verbietet Crawler, solange die Sperre aktiv ist.
  Deaktivieren: `ACCESS_GATE=off` in der `.env` (danach Neustart).
- Sessions dauern während der Sperre **24 Stunden** (sonst 7 Tage), damit
  entzogene Freigaben schnell wirken.
- Admin-Zugriff nur über den lokalen Passwort-Login oder API-Key; Sessions sind HMAC-signiert und `HttpOnly`/`Secure` (hinter HTTPS).
- Auth-Endpunkte sind rate-limitiert; der Passwort-Login sperrt nach 5 Fehlversuchen pro IP bzw. 10 pro Konto für 15 Minuten.
- Rollen: `viewer` (nur öffentliche Inhalte), `user` (Whitelist: Radar und
  Chat-Intelligence), `moderator` (Statistiken, Exporte und Systemstatus lesen,
  keine Schreibrechte) und `admin` (voller Zugriff). Die Rechte-Matrix liegt
  zentral in `shared/permissions.py`; ungescopte Legacy-API-Keys gelten als
  `admin`, scoped Keys besitzen genau ihre gespeicherten Scopes (Details:
  [docs/api-keys.md](./docs/api-keys.md)).
- Bot-Befehle verwenden eigene `bot.*`-Capabilities (zentral in
  `BOT_COMMAND_PERMISSIONS`), damit Web- und Telegram-Rechte getrennt bleiben.
  Whitelist, Anfragen, Sperren und die Rechte-Matrix verwaltest du unter `/access`.
- Env-Admins aus `TELEGRAM_ALLOWED_USERS` werden nur einmalig provisioniert;
  spätere Revokes/Löschungen bleiben auch bei Login und operativen Warnungen
  wirksam. Der explizite One-Shot-Break-Glass ist in [AGENTS.md](./AGENTS.md)
  dokumentiert.
- Spender-Namen sind auf öffentlichen Flächen standardmäßig **maskiert** (`public_show_donors=0`, im Admin-Panel umschaltbar).
- Interne Rohdaten (`raw_data_json`) werden nie über öffentliche Endpunkte ausgeliefert.
- Besucher-IPs werden ausschließlich als salted Hash gespeichert.

---

## Entwicklung

```bash
pip install -r requirements.txt -r requirements-dev.txt

ruff check .     # Lint
mypy             # Typen (kuratierter Scope)
pytest -q        # vollständige Testsuite (eigene MariaDB-Test-DB pro Lauf)
./run_tests.sh   # Testsuite im laufenden Container (inkl. Redis-Pfade)
```

Die Tests laufen gegen eine eigene MariaDB-Datenbank pro Lauf (`tests/_bootstrap.py`, Präfix `toktracker_test_`) und berühren niemals Produktionsdaten. CI: `.github/workflows/ci.yml` (Ruff, Mypy, Pytest mit MariaDB- und Redis-Service, JS-Syntaxcheck).

**Datenbank-Migrationen**

Vor produktiven Migrationen ein Backup erstellen. Alle Skripte sind standardmäßig
Dry-Run; `--apply` ist ein expliziter Schreibzugriff. Die Dedup-Skripte protokollieren
den Plan: Battle-Duplikate werden nach den dokumentierten Merge-Regeln zusammengeführt,
ältere mehrfach aktive Sessions werden beendet (nicht gelöscht).

```bash
docker exec toktracker_app python migrate_money_to_decimal.py
docker exec toktracker_app python migrate_money_to_decimal.py --apply

docker exec toktracker_app python migrate_battles_dedup.py
docker exec toktracker_app python migrate_battles_dedup.py --apply

docker exec toktracker_app python migrate_sessions_dedup.py
docker exec toktracker_app python migrate_sessions_dedup.py --apply
```

Geldspalten sind in MariaDB/MySQL `DECIMAL(14,4)`. Die Revenue-Berechnung nutzt
intern `Decimal` mit `ROUND_HALF_UP` auf vier Nachkommastellen; an der JSON-Grenze
bleiben die Werte aus Kompatibilitätsgründen `float`. Monetäre Anzeigen und
Reports verwenden denselben Half-up-Helper statt Python-`round()`.

---

## Rechtliche Hinweise

Dieses Projekt ist **nicht mit TikTok, ByteDance oder verbundenen Unternehmen
verbunden** und wird von diesen nicht unterstützt oder genehmigt. „TikTok" ist
eine Marke der jeweiligen Inhaber.

- Die Anwendung greift auf öffentliche Live-Streams über eine **inoffizielle
  Schnittstelle** (`TikTokLive`) zu. Die Nutzung erfolgt auf eigenes Risiko;
  die TikTok-Nutzungsbedingungen können automatisierte Zugriffe untersagen.
- Alle Einnahmen- und Währungsangaben sind **Schätzungen** auf Basis
  konfigurierbarer Kurse. Sie sind keine Finanz-, Steuer- oder Rechtsberatung
  und keine Grundlage für Buchhaltung oder Auszahlungen.
- Wer die Anwendung öffentlich betreibt, ist selbst **Verantwortlicher im Sinne der
  DSGVO** für die verarbeiteten Daten (u. a. Telegram-IDs, Chat-Nachrichten,
  Spender-Namen) und muss Impressum, Datenschutzerklärung und
  Löschkonzept bereitstellen.

## Lizenz

Der eigene Quellcode steht unter der **MIT-Lizenz** – siehe [LICENSE](./LICENSE).
Sie erlaubt Nutzung, Veränderung, Weitergabe und kommerziellen Einsatz ohne
Gegenleistung; die Software wird ohne Gewährleistung bereitgestellt.

**Ausnahme:** Die Kernabhängigkeit `TikTokLive` steht unter **AGPL-3.0**. Wer ein
daraus gebautes Gesamtpaket (z. B. ein Docker-Image) weitergibt, muss die
Bedingungen dieser Abhängigkeit einhalten. Details und die Lizenzen aller
weiteren Komponenten: [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).
