# API-Only-Modus

Mit `API_ONLY=1` liefert die App ausschließlich API-Routen aus. Die
Weboberfläche (HTML-Seiten, Templates, statische Assets) wird **nicht
registriert** und antwortet mit `404`.

Default: `API_ONLY=0` (bestehendes Verhalten).

## Verhalten

| Fläche | `API_ONLY=0` | `API_ONLY=1` |
| :--- | :--- | :--- |
| `/`, `/public`, `/panel`, `/admin`, `/login`, … | HTML | `404` |
| `/static/*`, `/pictures/*` | Assets | `404` |
| `/robots.txt` | je nach Gate | `Disallow: /` |
| `/api/health` | öffentlich | öffentlich (Healthcheck) |
| `/api/*`, `/api/v1/*` | API | unverändert |

Hinweise:

- Im `whitelist`-Modus antworten Nicht-API-Pfade direkt mit `404`, statt auf
  `/login` umzuleiten.
- HTML-Seiten wie `/login`, `/account/request` und `/account/setup` sind in
diesem Modus nicht registriert und antworten mit `404`. Der lokale
Passwort-Login bleibt als API-Endpunkt `POST /api/auth/password` erreichbar.
Die entfernten Telegram-Web-Login- und Mini-App-Pfade (`/app`, `/miniapp`,
`/webapp`, `/api/miniapp/*`, `/api/auth/telegram/*`) antworten unabhängig von
diesem Modus bewusst mit `404`.
- Die API-Absicherung bleibt unverändert: API-Keys oder Sessions, zusätzlich
  schützt `ACCESS_GATE=whitelist` alle nicht-öffentlichen Pfade.

## Deployment-Beispiel

```env
SERVICE_ROLE=api
API_ONLY=1
ACCESS_GATE=whitelist
TIKTOK_API_KEYS=monitoring:...,partner:...
```

- Healthcheck/Reverse-Proxy auf `/api/health` prüfen.
- Bei `API_ONLY=1` ohne konfigurierte Keys und `ACCESS_GATE=off` ist die API
  offen; die App loggt beim Start eine Warnung.

## Performance

Der Modus ist **keine Performance-Optimierung für API-Clients**: Templates und
statische Dateien werden ohnehin erst bei Bedarf geladen. Der Nutzen liegt in
einer kleineren Angriffsfläche und einer klareren Trennung von API und UI.

## Rollback

`API_ONLY` entfernen (oder auf `0` setzen) und den Service neu starten.
