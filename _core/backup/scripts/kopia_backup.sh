#!/bin/bash
set -euo pipefail

# Source common functions
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/common.sh"

# Connection settings приходят только из env (контракт §4.2: без секретов в argv).
KOPIA_HOST="${KOPIA_HOST:-kopia}"
KOPIA_PORT="${KOPIA_PORT:-51515}"
KOPIA_USER="${KOPIA_USER:-admin}"
KOPIA_REPOSITORY_PASSWORD="${KOPIA_REPOSITORY_PASSWORD:-}"
KOPIA_SERVER_PASSWORD="${KOPIA_SERVER_PASSWORD:-}"
BACKUP_SOURCE=""
BACKUP_SERVICE="${BACKUP_SERVICE:-}"
BACKUP_TAGS=""
STAGING_DIR=""

# Usage
usage() {
    cat <<EOF
Usage: $0 [OPTIONS]

Backup a service using Kopia.

Options:
  --source DIR          Source directory to backup (required)
  --service NAME        Service name (required)
  --tags TAGS           Comma-separated tags for the snapshot
  --help                Show this help

Environment variables:
  KOPIA_HOST                 Kopia server host (default: kopia)
  KOPIA_PORT                 Kopia server port (default: 51515)
  KOPIA_USER                 Kopia server username (default: admin)
  KOPIA_SERVER_PASSWORD      Server password (fallback: KOPIA_REPOSITORY_PASSWORD)
  KOPIA_REPOSITORY_PASSWORD  Repository password (required)
  KOPIA_REPOSITORY           Repository path/URL (optional, info)
  NTFY_ENABLED               Enable notifications (true/false)
  NTFY_SERVER                ntfy server URL
  NTFY_TOPIC                 ntfy topic

Output:
  The last line of stdout is the snapshot manifest ID (32 hex, or legacy k...).
  Logs and errors are written to stderr. Exit code 0 only on success.

Example:
  $0 --source /services/public/myapp --service myapp --tags env:prod,tier:1
EOF
}

# Parse arguments (контракт §4.2: только --source/--service/--tags/--help)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --source)
            if [[ $# -lt 2 ]]; then
                log "ERROR" "--source requires a value"
                usage >&2
                exit 1
            fi
            BACKUP_SOURCE="$2"
            shift 2
            ;;
        --service)
            if [[ $# -lt 2 ]]; then
                log "ERROR" "--service requires a value"
                usage >&2
                exit 1
            fi
            BACKUP_SERVICE="$2"
            shift 2
            ;;
        --tags)
            if [[ $# -lt 2 ]]; then
                log "ERROR" "--tags requires a value"
                usage >&2
                exit 1
            fi
            BACKUP_TAGS="$2"
            shift 2
            ;;
        --help)
            usage
            exit 0
            ;;
        *)
            log "ERROR" "Unknown option: $1"
            usage >&2
            exit 1
            ;;
    esac
done

# Validate inputs
require_env "KOPIA_REPOSITORY_PASSWORD"
if [[ -z "$BACKUP_SOURCE" ]]; then
    log "ERROR" "Backup source (--source) is required"
    usage >&2
    exit 1
fi
if [[ -z "$BACKUP_SERVICE" ]]; then
    log "ERROR" "Service name (--service) is required"
    usage >&2
    exit 1
fi
if [[ ! -d "$BACKUP_SOURCE" ]]; then
    log "ERROR" "Source directory '$BACKUP_SOURCE' does not exist"
    exit 1
fi
if [[ -z "$(find "$BACKUP_SOURCE" -type f -print -quit)" ]]; then
    log "ERROR" "Source directory '$BACKUP_SOURCE' is empty"
    exit 1
fi

# Server password fallback на пароль репозитория (entrypoint Kopia).
if [[ -z "$KOPIA_SERVER_PASSWORD" ]]; then
    KOPIA_SERVER_PASSWORD="$KOPIA_REPOSITORY_PASSWORD"
fi

# Единый экспорт connection-переменных для всех дочерних kopia-вызовов.
export KOPIA_HOST KOPIA_PORT KOPIA_USER
export KOPIA_SERVER_PASSWORD KOPIA_REPOSITORY_PASSWORD
if [[ -n "${KOPIA_REPOSITORY:-}" ]]; then
    export KOPIA_REPOSITORY
fi
# kopia CLI читает пароль из KOPIA_PASSWORD; в server-режиме это пароль сервера.
export KOPIA_PASSWORD="$KOPIA_SERVER_PASSWORD"

# Create staging directory; trap в основной оболочке (subshell-трап из
# common.sh не переживает command substitution при kill/timeout).
STAGING_DIR=$(create_tempdir)
cleanup_staging() {
    if [[ -n "${STAGING_DIR:-}" ]]; then
        rm -rf "$STAGING_DIR"
    fi
}
trap cleanup_staging EXIT
trap 'cleanup_staging; exit 143' INT TERM
log "INFO" "Staging directory: $STAGING_DIR"

# Database dump (if applicable)
# Use environment variables for passwords to avoid exposing in process list
if command -v pg_dump >/dev/null 2>&1 && [[ -n "${PGHOST:-}" ]]; then
    log "INFO" "Creating PostgreSQL dump"
    mkdir -p "$STAGING_DIR/db"
    export PGPASSWORD="${PGPASSWORD:-}"
    pg_dump --clean --if-exists --no-owner --no-privileges \
        -h "${PGHOST:-localhost}" -p "${PGPORT:-5432}" \
        -U "${PGUSER:-postgres}" -d "${PGDATABASE:-postgres}" \
        > "$STAGING_DIR/db/postgres.sql" 2>/dev/null || {
        log "WARN" "PostgreSQL dump failed, skipping"
        rm -f "$STAGING_DIR/db/postgres.sql"
    }
    unset PGPASSWORD
fi

if command -v mysqldump >/dev/null 2>&1 && [[ -n "${MYSQL_HOST:-}" ]]; then
    log "INFO" "Creating MySQL dump"
    mkdir -p "$STAGING_DIR/db"
    # MySQL reads MYSQL_PWD automatically
    export MYSQL_PWD="${MYSQL_PASSWORD:-}"
    mysqldump -h "${MYSQL_HOST:-localhost}" -P "${MYSQL_PORT:-3306}" \
        -u "${MYSQL_USER:-root}" \
        --all-databases --single-transaction --routines --triggers \
        > "$STAGING_DIR/db/mysql.sql" 2>/dev/null || {
        log "WARN" "MySQL dump failed, skipping"
        rm -f "$STAGING_DIR/db/mysql.sql"
    }
    unset MYSQL_PWD
fi

# Filesystem copy using rsync (preserve permissions, exclude .git, node_modules, etc.)
log "INFO" "Copying files from $BACKUP_SOURCE to staging"
mkdir -p "$STAGING_DIR/fs"
if ! rsync -a --delete \
    --exclude='.git' \
    --exclude='node_modules' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.venv' \
    --exclude='venv' \
    --exclude='.env' \
    --exclude='*.log' \
    --exclude='*.tmp' \
    --exclude='*.temp' \
    "$BACKUP_SOURCE/" "$STAGING_DIR/fs/" >/dev/null; then
    log "ERROR" "Failed to copy files from $BACKUP_SOURCE"
    rm -rf "$STAGING_DIR"
    exit 1
fi

# Подключение к репозиторию Kopia берётся из KOPIA_CONFIG_PATH (client config,
# созданный provisioning'ом/entrypoint'ом) и KOPIA_PASSWORD (env).
log "INFO" "Checking Kopia repository connection for service $BACKUP_SERVICE"
if ! kopia repository status >/dev/null 2>&1; then
    log "ERROR" "Cannot connect to Kopia repository"
    notify "Backup Failed" "Cannot connect to Kopia repository for service $BACKUP_SERVICE" "high"
    rm -rf "$STAGING_DIR"
    exit 1
fi

# Create snapshot
log "INFO" "Creating snapshot for service $BACKUP_SERVICE"
# Снапшот содержит содержимое каталога сервиса (без обёртки staging-каталога);
# source host в манифесте — имя сервиса (через --override-source).
CREATE_ARGS=("$STAGING_DIR/fs" --override-source="${KOPIA_USER}@${BACKUP_SERVICE}:${BACKUP_SOURCE}")
if [[ -n "$BACKUP_TAGS" ]]; then
    IFS=',' read -ra TAGS <<< "$BACKUP_TAGS"
    for tag in "${TAGS[@]}"; do
        if [[ -n "$tag" ]]; then
            CREATE_ARGS+=(--tag "$tag")
        fi
    done
fi

if ! CREATE_OUTPUT=$(kopia snapshot create "${CREATE_ARGS[@]}" --json); then
    log "ERROR" "Failed to create snapshot"
    notify "Backup Failed" "Snapshot creation failed for service $BACKUP_SERVICE" "high"
    rm -rf "$STAGING_DIR"
    exit 1
fi

# Извлекаем manifest ID из JSON: Kopia snapshot create --json возвращает его в
# поле "id" (16 байт hex = 32 hex-символа); legacy rootEntry.manifestID оставлен
# для совместимости со старыми/fake-ответами.
ID_REGEX='^(k[0-9a-zA-Z]+|[0-9a-f]{32})$'
MANIFEST_ID=""
if command -v python3 >/dev/null 2>&1; then
    MANIFEST_ID=$(printf '%s' "$CREATE_OUTPUT" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
    root = data.get("rootEntry") or {}
    print(data.get("id") or root.get("manifestID") or "")
except Exception:
    pass
' 2>/dev/null || true)
fi
if [[ -z "$MANIFEST_ID" ]] && command -v jq >/dev/null 2>&1; then
    MANIFEST_ID=$(printf '%s' "$CREATE_OUTPUT" | jq -r '.id // .rootEntry.manifestID // empty' 2>/dev/null || true)
fi
if [[ -z "$MANIFEST_ID" ]]; then
    PLAIN_ID="$(printf '%s' "$CREATE_OUTPUT" | tr -d '[:space:]')"
    if [[ "$PLAIN_ID" =~ $ID_REGEX ]]; then
        MANIFEST_ID="$PLAIN_ID"
    fi
fi

if [[ ! "$MANIFEST_ID" =~ $ID_REGEX ]]; then
    log "ERROR" "Failed to create snapshot: invalid or missing manifest ID"
    notify "Backup Failed" "Snapshot creation failed for service $BACKUP_SERVICE" "high"
    rm -rf "$STAGING_DIR"
    exit 1
fi

log "INFO" "Snapshot created with manifest ID: $MANIFEST_ID"

# Send success notification
notify "Backup Completed" "Service $BACKUP_SERVICE backed up successfully" "low"

log "INFO" "Backup completed successfully"
rm -rf "$STAGING_DIR"

# Контракт §4.2: последняя строка stdout — manifest ID (логи — в stderr).
echo "$MANIFEST_ID"
