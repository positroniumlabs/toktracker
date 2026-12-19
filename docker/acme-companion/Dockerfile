# ============================================================================
# TokTracker - ACME-Companion-Layer (S-12)
#
# Basis: nginxproxy/acme-companion:2.8.0. reload_nginx() wird am Ende von
# /app/functions.sh als No-op neu definiert (in Bash ueberschreibt die letzte
# Definition beim Sourcen). Grund: Der Sidecar nginx-cert-reloader uebernimmt
# das Nginx-Reload per SIGHUP auf den Nginx-Master-Prozess (geteilter PID-
# Namespace) – ganz ohne Docker-Schreib-API. acme-companion schreibt
# Zertifikate weiterhin ins gemeinsame certs-Volume.
#
# Geprueft am Basis-Image 2.8.0 (/app/functions.sh, entrypoint.sh,
# letsencrypt_service): Die einzigen POST-Pfade im Normalbetrieb sind
# reload_nginx() (docker_kill/docker_exec) sowie docker_restart() – letzteres
# nur bei explizit gesetztem ACME_*_RESTART_CONTAINER bzw.
# LETSENCRYPT_*_RESTART_CONTAINER (im TokTracker-Setup nicht gesetzt).
# deploy/docker.sh ist ein optionaler acme.sh-Deploy-Hook und wird im
# Standardpfad nicht verwendet. Alle uebrigen Docker-API-Aufrufe sind GET
# (/containers/json, /containers/{id}/json) und laufen ueber den read-only
# docker-socket-proxy (CONTAINERS=1, EVENTS=1 fuer docker-gen -watch).
# ============================================================================
FROM nginxproxy/acme-companion:2.8.0

RUN printf '%s\n' \
    '' \
    '# --- TokTracker S-12: Reload entkoppelt an Sidecar nginx-cert-reloader ---' \
    '# Der Sidecar sendet bei Cert-Aenderung SIGHUP an den Nginx-Master-Prozess' \
    '# (geteilter PID-Namespace). Diese Funktion darf keine Docker-Schreib-API' \
    '# mehr aufrufen (Socket-Proxy laeuft mit POST=0/EXEC=0).' \
    'reload_nginx() {' \
    '  echo "[toktracker] reload_nginx() als No-op ueberschrieben: Reload erfolgt durch den Sidecar nginx-cert-reloader (SIGHUP auf Nginx-Master, kein Docker-API-Zugriff)."' \
    '  return 0' \
    '}' \
    >> /app/functions.sh
