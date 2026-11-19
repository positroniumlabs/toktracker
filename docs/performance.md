# API-Performance

Messungen gegen die Produktionsdaten (4 CPUs, MariaDB 11, ~300k Gift-Events,
~460k Chat-Nachrichten, ~250k API-Calls).

## Baseline (vor den P0-Maßnahmen)

| Endpoint | warm | kalt | Größe |
| :--- | :--- | :--- | :--- |
| `/api/overview?period=today` | 330–530 ms | 1,1 s | 426 KB |
| `/api/overview?period=7d` | 226–250 ms (Cache) | 10,5 s | 429 KB |
| `/api/analytics?period=7d` | 24–39 s | 24–39 s | 54 KB |
| `/api/site-analytics` | 290–840 ms | – | 91 KB |
| `/api/battles?limit=50` | 260–700 ms | 3,8 s | 146 KB |

`get_analytics_data()` führte 13 Queries aus; die teuersten:

| Query | Zeit |
| :--- | :--- |
| Streamer-Ranking (`LEFT JOIN` + `COUNT(DISTINCT)`) | 7,9 s |
| Gesamt-Aggregat über 7 d | 3,6 s |
| Timeline (`GROUP BY SUBSTR(created_at,1,10)`) | 3,4 s |
| Top-Gifter | 1,8 s |
| Gift-Verteilung | 1,0 s |

## P0 – umgesetzt

1. **Analytics-Cache** (`shared/db/analytics.py`):
   - Ergebnis-Cache pro `(streamer_id, period, group_id)`.
   - TTL: 15 s (today/24h), 60 s (7d), 120 s (30d/all).
   - `?force_refresh=true` umgeht den Cache.
   - `invalidate_overview_cache()` leert auch den Analytics-Cache.
2. **API-Call-Batching** (`shared/db/web_analytics.py`):
   - `record_api_call()` schreibt nur noch in eine Queue (< 1 ms).
   - Hintergrund-Writer schreibt alle 1 s bzw. ab 100 Einträgen per
     `executemany`; `flush_api_calls()` für Shutdown/Tests.
3. **Stichprobe & Abschalter**:
   - `API_ANALYTICS_SAMPLE_RATE` (0.0–1.0, Default 1.0).
   - `API_ANALYTICS_ENABLED=0` deaktiviert API-Call-Logging komplett.
4. **Nginx-Gzip** (`nginx/gzip.conf`): JSON/Text ab 1 KB; CSV bleibt
   unkomprimiert. Gemessen: 88.872 → 1.257 Bytes (−98,6 %) bei
   `/api/public/overview`.
5. **DB-Buffer-Pool** (`docker/mariadb-conf.d/performance.cnf`): 128 MB → 1 GB.
   Ergebnis bei `/api/analytics?period=7d&force_refresh=true` (kalt, ohne
   App-Cache): **29 s → 3,6–8,2 s**. `/api/overview?period=7d` kalt:
   10,5 s → 3,7 s.

## P1 – umgesetzt (Query-Rewrites)

- **Ranking-Pre-Aggregation:** `gift_events` wird zuerst pro Streamer
  aggregiert, danach auf `streamers` gejoint. Kalt: ~1,0 s → 0,6–0,8 s
  (Standalone-Messung der reinen Aggregation: 0,32 s).
- **Tages-Timeline mit `DATE(created_at)`** statt `SUBSTR(created_at, 1, 10)`,
  auch in der Bot-Chart-Timeline. Standalone: 0,44 s → 0,21 s.
- **Dynamisches SQL** nur dort, wo es messbar hilft (Streamer-Detail:
  135 ms → 59 ms; Sessions neutral). Das globale `(? IS NULL OR …)` wurde
  bewusst nicht überall ersetzt: MariaDB faltet den konstanten Vergleich, und
  in Messungen war die dynamische Variante für Aggregat, Top-Gifter und
  Stundenprofil gleich schnell oder langsamer.
- **Keine Generated Column** `created_date`: `DATE(created_at)` bringt den
  Gruppierungsgewinn ohne Schema-Migration. Der verbleibende Engpass ist der
  Scan/Summen über viele Geldspalten (Kandidat für P2-Rollups).

Live-Messung (7 d, `force_refresh`, unter paralleler Ingest-/Browser-Last):
**3,6–5,1 s** kalt, **16–33 ms** aus dem Cache. Die Streuung ist lastbedingt;
der Kaltpfad bleibt der Kandidat für P2.

## P2 – umgesetzt (Rollups)

- Neue Tabellen: `gift_daily`, `gift_daily_sender`, `gift_daily_gift`,
  `gift_hourly`, `gift_session` (Schema in `shared/db/schema.py`).
- `record_gift_event()` aktualisiert die Rollups in derselben Transaktion
  (Upserts); `delete_streamer()` und `clear_demo_data()` halten sie sauber.
- Analytics nutzt die Rollups für `7d`/`30d`/`all`, sobald
  `settings.gift_rollups_ready=1`; `today`/`24h` bleiben auf den Rohdaten.
- Backfill: `docker compose stop ingest`, dann
  `docker exec -it toktracker_app python backfill_gift_rollups.py`, danach
  `docker compose start ingest`.
- Konsistenz nach Backfill geprüft: 312.352 Events / 11.209.288 Coins in
  `gift_events` und `gift_daily` identisch; spätere Live-Events werden
  inkrementell mitgeschrieben.
- Covering-Index `idx_gift_daily_sender_cover` plus getrennter Detail-Query für
  die Top-Gifter.

Messergebnis (7 d, `force_refresh`):

| Pfad | Zeit |
| :--- | :--- |
| kalt, P1 (Rohdaten) | ~4,5 s |
| kalt, P2 (Rollups) | **1,3–2,0 s** |
| API aus dem Cache | **13–39 ms** |
| Top-Gifter-Query (verbleibender Hotspot) | ~0,8 s |

## P3 – umgesetzt (SWR & Retention)

- **Stale-While-Revalidate** im Analytics-Cache: Abgelaufene Einträge werden
  sofort ausgeliefert und im Hintergrund neu berechnet, solange sie jünger als
  `ANALYTICS_STALE_TTL_SECONDS` (Default 300) sind. Messung: nach TTL
  **106 ms** statt 1,3–2,0 s; nach dem Hintergrund-Refresh **3 ms**.
- **Retention**: Der Scheduler löscht API-Calls älter als
  `API_CALLS_RETENTION_DAYS` (Default 30) und Chat-Nachrichten älter als
  `CHAT_RETENTION_DAYS` (Default 7). `0` deaktiviert die jeweilige Retention.
- Beide Schalter stehen in der README-Konfigurationstabelle.

## P4 – umgesetzt (Perioden-Caches & Redis-Shared-Cache)

- **`gift_sender_top` / `gift_period_stats`**: periodenweite Top-Sender- und
  Unique-Gifter-KPIs für `7d`/`30d`/`all`; der Scheduler baut sie alle
  5 Minuten neu auf. Die Top-Gifter-Abfrage der Gesamtansicht liegt damit
  unter 100 ms (statt ~0,8 s).
- **Redis-Shared-Cache**: Analytics-Ergebnisse werden zusätzlich als JSON
  unter `tt:cache:analytics:v1:*` (TTL 300 s) abgelegt
  (`ANALYTICS_REDIS_CACHE_ENABLED`, Default `1`). Ein frischer Worker liest
  den Cache des anderen; der erste API-Call lag bei **31 ms**, warm bei
  **12–13 ms**.
- Analytics ohne Scope (7 d, `force_refresh`): **1,08 s** kalt, **0,47 s**
  warm im Prozess; über Redis für Clients ~30 ms.

## Noch offen

- Optional: Read-Replica/Read-only-DB-Pfad für Analytics.
- Optional: weitere Heatmaps/Zeitreihen aus zusätzlichen Rollups.
