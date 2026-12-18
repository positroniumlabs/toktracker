# Changelog

## v3.1.1 (2026-12-18)

### Features
- feat: add automated versioning, release scripts, and conventional commit hooks (`38b635c`)
- feat: add hourly timeline chart view for hourly rates and earnings (`d4b23d1`)
- feat: add tiklive service and ingest client with docker configuration (`1bdd9b7`)
- feat: add web API router and UI for collage studio (`94bf52c`)
- feat: add hourly rate chart view and analytics metrics (`825a235`)
- feat: enhance chart rendering and collage with timestamps and metrics (`c07ddac`)
- feat: add streamurl telegram command for fetching live stream URLs (`d86cb4b`)
- feat: add public live stream redirect endpoints and m3u playlist generation (`5e54e6d`)
- feat: add self-hosted Playwright signer microservice for TikTokLive fallback (`cb11763`)
- feat: add automated database backup service, health checks, and docker log rotation (`94d161b`)

### Fixes
- fix: security hardening and permission management improvements across authentication and api layers (`8db3d7e`)
- fix: security hardening for authentication, session management, and proxy headers (`bf7df62`)
- fix: add type hint to current_pubsub in redis_bus listen loop (`8c6e9b9`)
- fix: improve live alert deduplication logic and redis pubsub robustness (`71e0e9c`)
- fix: retrieve cached stream urls and metadata earlier in telegram service (`37608d9`)
- fix: fallback to TikTokLiveClient for fetching room info when standard web fetch fails (`48b4cfc`)
- fix: extract base path from webapp url when app_base_path is empty (`3dab7d8`)
- fix: handle dict results in db lock check and improve test resilience patches (`5402f40`)
- fix(db): retry transient InnoDB errors in gift and streamer writes (`2e4b324`)
- fix(db): restore created_at indexes and pin gift feed to index (`be6cbe6`)
- fix: improve leader-lock handling, atomic alert upserts, and login challenge reuse (`ecb0381`)

### Weitere Änderungen
- test: restore global and user epochs correctly in session revocation tests (`a4acb75`)
- test: add deterministic Redis-mode tests and bus cache cleanup for session revocation (`7ba6f7a`)
- docs: update third party notices for tiklive integration and fallback status (`b5377cc`)
- refactor: add hourly_timeline to CHART_VIEWS tuple (`72cc235`)
- refactor: update chart collage and image styling with industrial design system (`42ce679`)
- refactor: migrate timestamp columns to native datetime and remove resource limits (`c3e824d`)
- refactor: remove unused signer service (`25724e7`)
- refactor: remove self-hosted signer service and update TikTok client fallback logic (`53fe862`)
- refactor: replace fetch with XMLHttpRequest for resource fetching in signer service (`6cf6cf8`)
- deps: update dependencies in signer service requirements.txt (`2517e5d`)
- docs: update GitHub issue link in telegram widget charts doc (`208d7e5`)
- chore: update documentation, CI pipeline, and configuration defaults (`188cd9f`)
- refactor: offload blocking operations to async threads in app endpoints (`6334916`)
- refactor: implement robust session revocation, async blocking calls, and DB row-locking for API keys (`c22ac3a`)
