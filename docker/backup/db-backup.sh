#!/bin/bash
# =============================================================================
# TokTracker DB-Backup
# Laeuft als Container-Loop (docker-compose service `db-backup`) und erzeugt
# periodische, transaktionskonsistente Dumps der MariaDB in das `db_backups`-
# Volume. Konsistenz bei laufendem Ingress via --single-transaction (InnoDB).
# =============================================================================
set -euo pipefail

DB_HOST="${MYSQL_HOST:-db}"
DB_PORT="${MYSQL_PORT:-3306}"
DB_USER="${MYSQL_USER:-root}"
DB_NAME="${MYSQL_DATABASE:-toktracker}"
INTERVAL_H="${BACKUP_INTERVAL_HOURS:-24}"
RETENTION_D="${BACKUP_RETENTION_DAYS:-14}"

if [ -z "${MYSQL_PWD:-}" ]; then
  echo "[db-backup] FEHLER: MYSQL_PWD ist nicht gesetzt (Root-Passwort fehlt)." >&2
  exit 1
fi

mkdir -p /backup
echo "[db-backup] Aktiv: DB=${DB_NAME}@${DB_HOST}:${DB_PORT}, alle ${INTERVAL_H}h, Retention ${RETENTION_D} Tage."

while true; do
  ts="$(date +%Y%m%d_%H%M%S)"
  tmp="/backup/toktracker_${DB_NAME}_${ts}.sql.tmp"
  dst="/backup/toktracker_${DB_NAME}_${ts}.sql.gz"

  # pipefail + gzip in eigenem Prozess: Ein mariadb-dump-Fehler darf kein
  # scheinbar gueltiges, abgeschnittenes .gz hinterlassen.
  if mariadb-dump \
      --host="$DB_HOST" --port="$DB_PORT" --user="$DB_USER" \
      --single-transaction --quick --lock-tables=false \
      --routines --triggers --events \
      "$DB_NAME" | gzip -6 > "$tmp"; then
    mv "$tmp" "$dst"
    size="$(du -h "$dst" | cut -f1)"
    echo "[db-backup] Dump OK: ${dst} (${size})"
  else
    rc=$?
    echo "[db-backup] FEHLER beim Dump (rc=${rc}) - Naechster Versuch nach ${INTERVAL_H}h." >&2
    rm -f "$tmp"
  fi

  # Retention: Nur eigene Dump-Dateien anfassen.
  find /backup -maxdepth 1 -type f -name "toktracker_${DB_NAME}_*.sql.gz" -mtime "+${RETENTION_D}" -delete

  sleep "$((INTERVAL_H * 3600))"
done
