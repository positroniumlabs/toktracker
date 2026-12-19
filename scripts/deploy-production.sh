#!/usr/bin/env bash
# Produktions-Deployment und MariaDB-Migrationen für TokTracker.
#
# Der Default ist ein Plan-Lauf ohne produktive Änderungen. Erst --apply
# aktiviert Backup, Stop der Writer, Migrationen und Compose-Rollout.
# Root ist nur nötig, wenn der Docker-Daemon nicht ohne sudo erreichbar ist
# oder ein nicht beschreibbares BACKUP_DIR verwendet wird.
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"
COMPOSE_FILE="$ROOT_DIR/docker-compose.yml"
BACKUP_DIR="${BACKUP_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/toktracker/deploy-backups}"
CUTOFF="2026-11-01"
APPLY=0
GENERATE_SECRETS=0
APPLY_DATA=0
APPLY_REVENUE=0
REMOVE_ORPHANS=0
FORCE_SUDO=0
RUN_DIR=""
MIGRATION_STARTED=0
ROLLOUT_STARTED=0
DOCKER=(docker)
STOPPED_NAMES=()

usage() {
    cat <<'EOF'
Usage:
  scripts/deploy-production.sh [--plan]
  scripts/deploy-production.sh --apply [Optionen]

Optionen:
  --apply              Produktiv ausführen: Backup, Migrationen und Rollout.
  --plan               Nur Preflight und Ablauf anzeigen (Default).
  --generate-secrets   Fehlende REDIS_PASSWORD/TIKLIVE_SHARED_SECRET neu erzeugen.
  --apply-data         Money-, Battle- und Session-Migrationen mit --apply ausführen.
  --apply-revenue      Revenue ab Cutoff mit --apply --rebuild-rollups ausführen;
                       impliziert --apply-data.
  --cutoff YYYY-MM-DD  Revenue-Cutoff (Default: 2026-11-01).
  --remove-orphans     Verwaiste Compose-Container beim Rollout entfernen.
                       Bei vorhandenem Autoheal ist dies vor dem Stop Pflicht.
  --backup-dir PFAD    Ablage für Env-Backup, DB-Dump und Log.
  --sudo               Docker über sudo -n aufrufen, falls nötig.
  -h, --help           Diese Hilfe anzeigen.

Beispiele:
  scripts/deploy-production.sh --plan
  scripts/deploy-production.sh --apply --generate-secrets --apply-revenue \
    --cutoff 2026-11-01 --remove-orphans

Wichtig:
  - Vor --apply wird .env sowie ein transaktionskonsistenter MariaDB-Dump
    unter BACKUP_DIR gesichert. Die Writer werden dafür gestoppt.
  - Nach Beginn der Migrationen werden alte Container bei einem Fehler nicht
    automatisch gegen ein bereits verändertes Schema gestartet. Der Dump und
    das Log bleiben zur Wiederherstellung erhalten.
  - Secrets werden niemals ausgegeben. .env bleibt außerhalb von Git.
EOF
}

log() {
    printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    log "FEHLER: $*" >&2
    exit 1
}

on_error() {
    local rc=$?
    trap - ERR
    log "Abbruch mit Exitcode $rc." >&2
    if (( APPLY && MIGRATION_STARTED == 0 && ${#STOPPED_NAMES[@]} > 0 )); then
        log "Migration noch nicht begonnen; alte Container werden wieder gestartet."
        local name
        for name in "${STOPPED_NAMES[@]}"; do
            "${DOCKER[@]}" start "$name" >/dev/null 2>&1 || true
        done
    elif (( APPLY && MIGRATION_STARTED )); then
        if (( ROLLOUT_STARTED )); then
            log "Rollout wurde gestartet, ist aber nicht erfolgreich verifiziert. Container-Status und Log prüfen; nicht blind alte Images starten." >&2
        else
            log "Writer bleiben nach Migrationsbeginn gestoppt. Nicht alte Images gegen das neue Schema starten." >&2
        fi
    fi
    if [[ -n "$RUN_DIR" ]]; then
        log "Backup-/Log-Verzeichnis: $RUN_DIR" >&2
    fi
    exit "$rc"
}
trap on_error ERR

while (( $# > 0 )); do
    case "$1" in
        --apply) APPLY=1 ;;
        --plan) APPLY=0 ;;
        --generate-secrets) GENERATE_SECRETS=1 ;;
        --apply-data) APPLY_DATA=1 ;;
        --apply-revenue) APPLY_REVENUE=1; APPLY_DATA=1 ;;
        --remove-orphans) REMOVE_ORPHANS=1 ;;
        --sudo) FORCE_SUDO=1 ;;
        --cutoff)
            (( $# >= 2 )) || die "--cutoff benötigt ein Datum"
            CUTOFF="$2"
            shift
            ;;
        --backup-dir)
            (( $# >= 2 )) || die "--backup-dir benötigt einen Pfad"
            BACKUP_DIR="$2"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *) die "Unbekannte Option: $1" ;;
    esac
    shift
done

if (( ! APPLY && (GENERATE_SECRETS || APPLY_DATA || APPLY_REVENUE || REMOVE_ORPHANS) )); then
    die "Schreiboptionen benötigen --apply"
fi
if (( APPLY_DATA && ! APPLY )); then
    die "--apply-data benötigt --apply"
fi
python3 - "$CUTOFF" <<'PY'
from datetime import datetime
import sys
try:
    datetime.strptime(sys.argv[1], "%Y-%m-%d")
except ValueError as exc:
    raise SystemExit(f"Ungültiger Cutoff: {sys.argv[1]!r}") from exc
PY

[[ -f "$ENV_FILE" ]] || die ".env fehlt: $ENV_FILE"
[[ -f "$COMPOSE_FILE" ]] || die "Compose-Datei fehlt: $COMPOSE_FILE"
command -v python3 >/dev/null || die "python3 wird benötigt"
command -v gzip >/dev/null || die "gzip wird benötigt"

if (( FORCE_SUDO && EUID != 0 )); then
    DOCKER=(sudo -n docker)
fi
if ! "${DOCKER[@]}" info >/dev/null 2>&1; then
    if (( EUID != 0 )) && sudo -n true >/dev/null 2>&1; then
        DOCKER=(sudo -n docker)
    else
        die "Docker-Daemon nicht erreichbar. User in die docker-Gruppe aufnehmen oder mit ausreichenden sudo-Rechten ausführen."
    fi
fi
"${DOCKER[@]}" info >/dev/null

compose() {
    "${DOCKER[@]}" compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

env_get() {
    python3 - "$ENV_FILE" "$1" <<'PY'
from pathlib import Path
import sys
path, wanted = Path(sys.argv[1]), sys.argv[2]
value = ""
for raw in path.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, current = line.split("=", 1)
    key = key.strip().removeprefix("export ").strip()
    if key == wanted:
        value = current.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
print(value)
PY
}

require_env() {
    python3 - "$ENV_FILE" <<'PY'
from pathlib import Path
import sys
required = (
    "DOMAIN_NAME", "SSL_EMAIL", "MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD",
    "SESSION_SECRET", "REDIS_PASSWORD", "TIKLIVE_SHARED_SECRET",
)
values = {}
for raw in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    key = key.strip().removeprefix("export ").strip()
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    values[key] = value
missing = [key for key in required if not values.get(key, "").strip()]
if missing:
    print("Fehlende Pflichtvariablen: " + ", ".join(missing), file=sys.stderr)
    raise SystemExit(1)
PY
}

generate_missing_secrets() {
    python3 - "$ENV_FILE" <<'PY'
from pathlib import Path
import os
import secrets
import stat
import sys
import tempfile

path = Path(sys.argv[1])
targets = {"REDIS_PASSWORD": 32, "TIKLIVE_SHARED_SECRET": 32}
lines = path.read_text(encoding="utf-8").splitlines()

def entry(line):
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None, None
    key, value = stripped.split("=", 1)
    key = key.strip().removeprefix("export ").strip()
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return key, value

generated = []
for key, nbytes in targets.items():
    indices = [i for i, line in enumerate(lines) if entry(line)[0] == key]
    if any((entry(lines[i])[1] or "").strip() for i in indices):
        continue
    value = secrets.token_hex(nbytes)
    if indices:
        lines[indices[0]] = f"{key}={value}"
        for i in reversed(indices[1:]):
            del lines[i]
    else:
        lines.append(f"{key}={value}")
    generated.append(key)

if generated:
    old = path.stat()
    fd, temporary = tempfile.mkstemp(prefix=".env.deploy-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(temporary, stat.S_IMODE(old.st_mode))
        try:
            os.chown(temporary, old.st_uid, old.st_gid)
        except PermissionError:
            pass
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    print("Neu erzeugte Secrets: " + ", ".join(generated))
else:
    print("Keine fehlenden Secrets zu erzeugen.")
PY
    chmod 600 "$ENV_FILE"
}

db_query() {
    local sql="$1"
    compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mariadb --host=127.0.0.1 --user=root --database="$MYSQL_DATABASE" --batch --raw --skip-column-names -e "$1"' _ "$sql"
}

db_scalar() {
    db_query "$1" | tail -n 1 | tr -d '[:space:]'
}

run_python() {
    local label="$1"
    shift
    log "Migration: $label"
    compose run --rm --no-deps -e REDIS_URL= -e SERVICE_ROLE=migration app python "$@"
}

backup_database() {
    local db_name dump tmp
    db_name="$(env_get MYSQL_DATABASE)"
    db_name="${db_name:-toktracker}"
    dump="$RUN_DIR/toktracker_${db_name}_${TIMESTAMP}.sql.gz"
    tmp="$dump.tmp"
    log "Erstelle transaktionskonsistenten DB-Dump: $dump"
    compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mariadb-dump --host=127.0.0.1 --user=root --single-transaction --quick --lock-tables=false --routines --triggers --events "$MYSQL_DATABASE"' | gzip -6 > "$tmp"
    gzip -t "$tmp"
    [[ -s "$tmp" ]] || die "DB-Dump ist leer"
    mv "$tmp" "$dump"
    chmod 600 "$dump"
    printf '%s\n' "$dump" > "$RUN_DIR/backup.path"
    log "DB-Backup erfolgreich: $(du -h "$dump" | cut -f1)"
}

wait_healthy() {
    local service="$1"
    local attempts="${2:-120}"
    local i id status
    for ((i = 0; i < attempts; i++)); do
        id="$(compose ps -q "$service" | head -n 1)"
        if [[ -n "$id" ]]; then
            status="$("${DOCKER[@]}" inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id" 2>/dev/null || true)"
            if [[ "$status" == "healthy" ]]; then
                log "Health OK: $service"
                return 0
            fi
            if [[ "$status" == "unhealthy" ]]; then
                log "Health noch unhealthy: $service (Versuch $((i + 1))/$attempts)" >&2
            fi
        fi
        sleep 5
    done
    log "Health-Timeout: $service" >&2
    return 1
}

assert_db_value() {
    local expected="$1"
    local label="$2"
    local sql="$3"
    local actual
    actual="$(db_scalar "$sql")"
    [[ "$actual" == "$expected" ]] || die "$label: erwartet $expected, erhalten $actual"
    log "DB-Check OK: $label=$actual"
}

verify_schema() {
    assert_db_value 1 "api_keys-Tabelle" "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='api_keys'"
    assert_db_value 1 "streamers.lease_owner" "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='streamers' AND column_name='lease_owner'"
    assert_db_value 8 "DECIMAL-Geldspalten" "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name IN ('gift_events','tiktok_battles') AND column_name IN ('usd_net','eur_net','usd_gross','eur_gross') AND data_type='decimal'"
    if (( APPLY_DATA )); then
        assert_db_value 0 "Battle-Duplikate" "SELECT COUNT(*) FROM (SELECT streamer_id,battle_id FROM tiktok_battles WHERE battle_id IS NOT NULL AND battle_id<>'' GROUP BY streamer_id,battle_id HAVING COUNT(*)>1) d"
        assert_db_value 0 "Mehrfach aktive Sessions" "SELECT COUNT(*) FROM (SELECT streamer_id FROM stream_sessions WHERE status='active' GROUP BY streamer_id HAVING COUNT(*)>1) d"
        assert_db_value 2 "Unique-Indizes" "SELECT COUNT(DISTINCT index_name) FROM information_schema.statistics WHERE table_schema=DATABASE() AND ((table_name='tiktok_battles' AND index_name='uq_battles_streamer_battle') OR (table_name='stream_sessions' AND index_name='uq_stream_sessions_active'))"
    fi
    if (( APPLY_REVENUE )); then
        assert_db_value 1 "Rollup-Gate" "SELECT COALESCE(MAX(CAST(value AS UNSIGNED)),0) FROM settings WHERE \`key\`='gift_rollups_ready'"
        assert_db_value 1 "Raw/Rollup-Paritaet" "SELECT CASE WHEN ABS(COALESCE((SELECT SUM(usd_net) FROM gift_events),0)-COALESCE((SELECT SUM(usd_net) FROM gift_daily),0)) <= 0.10 THEN 1 ELSE 0 END"
    fi
    assert_db_value "$GIFT_COUNT_BEFORE" "Gift-Events unveraendert" "SELECT COUNT(*) FROM gift_events"
    assert_db_value "$SESSION_COUNT_BEFORE" "Session-Zeilen unveraendert" "SELECT COUNT(*) FROM stream_sessions"
}

# Apply vorbereitet Backup- und Log-Verzeichnis, bevor .env verändert wird.
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
if (( APPLY )); then
    mkdir -p "$BACKUP_DIR" || die "BACKUP_DIR nicht beschreibbar: $BACKUP_DIR (root/sudo oder anderen Pfad verwenden)"
    RUN_DIR="$BACKUP_DIR/$TIMESTAMP"
    mkdir -p "$RUN_DIR"
    chmod 700 "$BACKUP_DIR" "$RUN_DIR"
    cp -p "$ENV_FILE" "$RUN_DIR/env.before"
    chmod 600 "$RUN_DIR/env.before"
    exec > >(tee -a "$RUN_DIR/deploy.log") 2>&1
    log "Deployment-Lauf: $RUN_DIR"
fi

if (( GENERATE_SECRETS )); then
    generate_missing_secrets
fi
require_env
compose config -q

if [[ -n "$(git -C "$ROOT_DIR" status --porcelain)" ]]; then
    die "Git-Working-Tree ist nicht sauber. Deployment nur aus einem committen Stand ausführen."
fi
GIT_HEAD="$(git -C "$ROOT_DIR" rev-parse HEAD)"
log "Git-Stand: $GIT_HEAD"
log "Modus: APPLY=$APPLY DATA=$APPLY_DATA REVENUE=$APPLY_REVENUE CUTOFF=$CUTOFF"

DB_ID="$(compose ps -q db | head -n 1)"
[[ -n "$DB_ID" ]] || die "Kein DB-Container gefunden; zuerst docker compose up -d db ausführen"
db_query "SELECT 1" >/dev/null
BATTLE_DUPES="$(db_scalar "SELECT COUNT(*) FROM (SELECT streamer_id,battle_id FROM tiktok_battles WHERE battle_id IS NOT NULL AND battle_id<>'' GROUP BY streamer_id,battle_id HAVING COUNT(*)>1) d")"
SESSION_DUPES="$(db_scalar "SELECT COUNT(*) FROM (SELECT streamer_id FROM stream_sessions WHERE status='active' GROUP BY streamer_id HAVING COUNT(*)>1) d")"
GIFT_COUNT_BEFORE="$(db_scalar "SELECT COUNT(*) FROM gift_events")"
SESSION_COUNT_BEFORE="$(db_scalar "SELECT COUNT(*) FROM stream_sessions")"
log "Preflight: Battle-Duplikatgruppen=$BATTLE_DUPES, mehrfach aktive Streamer=$SESSION_DUPES, Gift-Events=$GIFT_COUNT_BEFORE"
if (( (BATTLE_DUPES > 0 || SESSION_DUPES > 0) && ! APPLY_DATA )); then
    die "Bestandsduplikate vorhanden; --apply-data ist für dieses Deployment erforderlich"
fi

if (( ! APPLY )); then
    log "Plan-Lauf beendet; keine produktiven Änderungen vorgenommen."
    exit 0
fi

PROJECT_NAME="$(env_get COMPOSE_PROJECT_NAME)"
PROJECT_NAME="${PROJECT_NAME:-$(basename "$ROOT_DIR")}"
mapfile -t AUTOHEAL_NAMES < <("${DOCKER[@]}" ps -a --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=autoheal" --format '{{.Names}}')
if (( ${#AUTOHEAL_NAMES[@]} > 0 && ! REMOVE_ORPHANS )); then
    die "Autoheal ist noch vorhanden und kann Writer während der Migration neu starten. --remove-orphans verwenden."
fi
for name in "${AUTOHEAL_NAMES[@]}"; do
    STOPPED_NAMES+=("$name")
    "${DOCKER[@]}" stop "$name" >/dev/null
    log "Autoheal gestoppt: $name"
done

mapfile -t SERVICE_IDS < <(compose ps -q app ingest bot scheduler tiklive)
for id in "${SERVICE_IDS[@]}"; do
    [[ -n "$id" ]] || continue
    name="$("${DOCKER[@]}" inspect -f '{{.Name}}' "$id" | sed 's#^/##')"
    STOPPED_NAMES+=("$name")
done
log "Stoppe Writer und Tiklive für Backup/Migration"
compose stop app ingest bot scheduler tiklive

# Erst nach dem Stop ist die Baseline stabil; zwischen Preflight und Stop
# können sonst neue Events die spätere Unveraendert-Prüfung falsch ausloesen.
BATTLE_DUPES="$(db_scalar "SELECT COUNT(*) FROM (SELECT streamer_id,battle_id FROM tiktok_battles WHERE battle_id IS NOT NULL AND battle_id<>'' GROUP BY streamer_id,battle_id HAVING COUNT(*)>1) d")"
SESSION_DUPES="$(db_scalar "SELECT COUNT(*) FROM (SELECT streamer_id FROM stream_sessions WHERE status='active' GROUP BY streamer_id HAVING COUNT(*)>1) d")"
GIFT_COUNT_BEFORE="$(db_scalar "SELECT COUNT(*) FROM gift_events")"
SESSION_COUNT_BEFORE="$(db_scalar "SELECT COUNT(*) FROM stream_sessions")"
log "Stabile Backup-Baseline: Battle-Duplikatgruppen=$BATTLE_DUPES, mehrfach aktive Streamer=$SESSION_DUPES, Gift-Events=$GIFT_COUNT_BEFORE"

backup_database
{
    printf 'git_head=%s\n' "$GIT_HEAD"
    printf 'cutoff=%s\n' "$CUTOFF"
    printf 'gift_events_before=%s\n' "$GIFT_COUNT_BEFORE"
    printf 'sessions_before=%s\n' "$SESSION_COUNT_BEFORE"
    printf 'battle_duplicate_groups_before=%s\n' "$BATTLE_DUPES"
    printf 'multi_active_streamers_before=%s\n' "$SESSION_DUPES"
} > "$RUN_DIR/metadata.txt"
chmod 600 "$RUN_DIR/metadata.txt"

log "Baue neue Images bei gestoppten Writern"
compose build app ingest bot scheduler tiklive acme-companion

MIGRATION_STARTED=1
run_python "Schema-Initialisierung" -c 'from shared.database import init_db; init_db()'

if (( APPLY_DATA )); then
    run_python "Money Dry-run" migrate_money_to_decimal.py
    run_python "Money Apply" migrate_money_to_decimal.py --apply
    run_python "Battle-Dedup Dry-run" migrate_battles_dedup.py
    run_python "Battle-Dedup Apply" migrate_battles_dedup.py --apply
    run_python "Session-Dedup Dry-run" migrate_sessions_dedup.py
    run_python "Session-Dedup Apply" migrate_sessions_dedup.py --apply
fi

if (( APPLY_REVENUE )); then
    run_python "Revenue Dry-run" migrate_revenue_model.py --cutoff "$CUTOFF"
    run_python "Revenue Apply mit Rollup-Rebuild" migrate_revenue_model.py --cutoff "$CUTOFF" --apply --rebuild-rollups
fi

verify_schema
log "Schema- und Migrationsverifikation erfolgreich"

UP_ARGS=(up -d)
if (( REMOVE_ORPHANS )); then
    UP_ARGS+=(--remove-orphans)
fi
log "Starte Compose-Stack: ${UP_ARGS[*]}"
ROLLOUT_STARTED=1
compose "${UP_ARGS[@]}"

for service in db redis tiklive app ingest bot scheduler; do
    wait_healthy "$service"
done

for ((i = 0; i < 30; i++)); do
    if compose exec -T app curl -fsS http://127.0.0.1:5000/api/health >/dev/null 2>&1; then
        break
    fi
    sleep 5
done
compose exec -T app curl -fsS http://127.0.0.1:5000/api/health >/dev/null
RETIRED_STATUS="$(compose exec -T app curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:5000/miniapp)"
[[ "$RETIRED_STATUS" == "404" ]] || die "/miniapp liefert $RETIRED_STATUS statt 404"
log "HTTP-Checks OK: /api/health=200, /miniapp=404"

PUBLIC_URL="$(env_get APP_PUBLIC_URL)"
if [[ -n "$PUBLIC_URL" ]]; then
    if curl -fsS --max-time 20 "${PUBLIC_URL%/}/api/health" >/dev/null 2>&1; then
        log "Öffentlicher Health-Check OK"
    else
        log "WARNUNG: öffentlicher Health-Check unter ${PUBLIC_URL%/}/api/health nicht erfolgreich" >&2
    fi
fi

compose ps
log "Deployment und Migrationen erfolgreich abgeschlossen. Backup: $RUN_DIR"
trap - ERR
