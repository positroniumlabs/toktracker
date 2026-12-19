#!/bin/sh
# ============================================================================
# TokTracker - nginx-cert-reloader (S-12 Sidecar)
#
# Ueberwacht das gemeinsame certs-Volume und loest bei jeder Aenderung der
# Zertifikate einen Nginx-Reload aus – ohne Docker-Socket und ohne Netzwerk:
#   - laeuft mit `pid: service:nginx-proxy` im geteilten PID-Namespace,
#   - findet den Nginx-Master-Prozess ueber /proc/<pid>/cmdline
#     ("nginx: master process ..."),
#   - sendet nur dann SIGHUP an genau diese PID (entspricht `nginx -s reload`).
#
# WICHTIG – warum NICHT `kill -HUP 1`:
# PID 1 des nginx-proxy-Containers ist nicht nginx, sondern forego
# (Entrypoint /app/docker-entrypoint.sh endet mit `exec "$@"` auf
# `forego start -r`; verifiziert per `docker top toktracker_nginx`).
# forego registriert SIGHUP in monitorInterrupt() und behandelt es im
# default-Zweig als TEARDOWN (Quelle: ddollar/forego start.go) – ein
# `kill -HUP 1` wuerde also docker-gen UND nginx beenden und den gesamten
# Proxy-Container neu starten statt nur zu reloaden. Das Skript adressiert
# deshalb ausschliesslich den Nginx-Master-Prozess.
#
# Hash ueber Dateinamen + SHA256-Inhalte aller $CERT_DIR/*.crt, Vergleich
# alle $CERT_RELOAD_INTERVAL_SECONDS (Default 15). Erster nicht-leerer
# Cert-Bestand loest genau einen initialen Reload aus; ohne Certs kein
# Signal. Schlaegt ein Reload fehl (z.B. Nginx noch nicht gestartet), wird
# im naechsten Intervall erneut versucht.
# ============================================================================

set -u

CERT_DIR="${CERT_DIR:-/etc/nginx/certs}"
INTERVAL="${CERT_RELOAD_INTERVAL_SECONDS:-15}"
# Test-Hook (von Compose nicht gesetzt): ueberschreibt das Signal-Kommando,
# damit die Wechsel-Erkennung lokal ohne echtes Signal tested werden kann.
SIGNAL_CMD="${CERT_RELOAD_SIGNAL_CMD:-}"

log() {
  echo "[nginx-cert-reloader] $*"
}

cert_hash() {
  # Dateinamen + SHA256 der Inhalte aller .crt-Dateien (stabil sortiert durch
  # die Glob-Reihenfolge). Rueckgabe 1, wenn keine Certs vorliegen.
  local hash_input=""
  local f
  for f in "$CERT_DIR"/*.crt; do
    [ -e "$f" ] || continue
    hash_input="${hash_input}$(basename "$f"):$(sha256sum "$f" | cut -d' ' -f1)
"
  done
  [ -n "$hash_input" ] || return 1
  printf '%s' "$hash_input" | sha256sum | cut -d' ' -f1
}

find_nginx_master() {
  # Nginx-Master im geteilten PID-Namespace finden: cmdline beginnt mit
  # "nginx: master process". Gibt die PID aus, sonst Rueckgabe 1.
  local p cmd
  for p in /proc/[0-9]*; do
    [ -r "$p/cmdline" ] || continue
    cmd=$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null)
    case "$cmd" in
      "nginx: master process"*)
        echo "${p#/proc/}"
        return 0
        ;;
    esac
  done
  return 1
}

reload_nginx() {
  if [ -n "$SIGNAL_CMD" ]; then
    log "Test-Hook aktiv, Signal-Kommando: $SIGNAL_CMD"
    sh -c "$SIGNAL_CMD"
    return $?
  fi
  local master
  if ! master=$(find_nginx_master); then
    log "Nginx-Master nicht gefunden (noch nicht gestartet?) – Reload uebersprungen."
    return 1
  fi
  log "Sende SIGHUP an Nginx-Master (PID $master)."
  kill -HUP "$master"
}

last_hash=""
log "Ueberwache $CERT_DIR (Intervall ${INTERVAL}s)."

while true; do
  current_hash=$(cert_hash 2>/dev/null || true)
  if [ -n "$current_hash" ] && [ "$current_hash" != "$last_hash" ]; then
    if reload_nginx; then
      last_hash="$current_hash"
    else
      log "Reload fehlgeschlagen – erneuter Versuch im naechsten Intervall."
    fi
  fi
  sleep "$INTERVAL"
done
