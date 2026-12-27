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
MANIFEST_ID=""
TARGET_DIR=""
RESTORE_DB="${RESTORE_DB:-true}"

# Usage
usage() {
    cat <<EOF
Usage: $0 [OPTIONS]

Restore a snapshot using Kopia.

Options:
  --manifest ID         Manifest ID of snapshot to restore (required)
  --target DIR          Target directory for restoration (required)
  --no-db               Skip database restoration
  --help                Show this help

Environment variables:
  KOPIA_HOST                 Kopia server host (default: kopia)
  KOPIA_PORT                 Kopia server port (default: 51515)
  KOPIA_USER                 Kopia server username (default: admin)
  KOPIA_SERVER_PASSWORD      Server password (fallback: KOPIA_REPOSITORY_PASSWORD)
  KOPIA_REPOSITORY_PASSWORD  Repository password (required)
  KOPIA_REPOSITORY           Repository path/URL (optional, info)
  RESTORE_DB                 Restore databases (true/false, default true)
  NTFY_ENABLED               Enable notifications (true/false)
  NTFY_SERVER                ntfy server URL
  NTFY_TOPIC                 ntfy topic

Logs and errors are written to stderr. Exit code 0 only on success.

Example:
  $0 --manifest 0123456789abcdef0123456789abcdef --target /services/public/myapp
EOF
}

# Parse arguments (контракт §4.2: --manifest/--target/--no-db/--help)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --manifest)
            if [[ $# -lt 2 ]]; then
                log "ERROR" "--manifest requires a value"
                usage >&2
                exit 1
            fi
            MANIFEST_ID="$2"
            shift 2
            ;;
        --target)
            if [[ $# -lt 2 ]]; then
                log "ERROR" "--target requires a value"
                usage >&2
                exit 1
            fi
            TARGET_DIR="$2"
            shift 2
            ;;
        --no-db)
            RESTORE_DB="false"
            shift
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
if [[ -z "$MANIFEST_ID" ]]; then
    log "ERROR" "Manifest ID (--manifest) is required"
    usage >&2
    exit 1
fi
if [[ -z "$TARGET_DIR" ]]; then
    log "ERROR" "Target directory (--target) is required"
    usage >&2
    exit 1
fi
if [[ -e "$TARGET_DIR" && ! -d "$TARGET_DIR" ]]; then
    log "ERROR" "Target path '$TARGET_DIR' exists and is not a directory"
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
export KOPIA_PASSWORD="$KOPIA_SERVER_PASSWORD"

# Подключение к репозиторию Kopia берётся из KOPIA_CONFIG_PATH (client config,
# созданный provisioning'ом/entrypoint'ом) и KOPIA_PASSWORD (env).
log "INFO" "Checking Kopia repository connection for manifest $MANIFEST_ID"
if ! kopia repository status >/dev/null 2>&1; then
    log "ERROR" "Cannot connect to Kopia repository"
    notify "Restore Failed" "Cannot connect to Kopia repository for manifest $MANIFEST_ID" "high"
    exit 1
fi

# Create target directory
mkdir -p "$TARGET_DIR"

# Restore snapshot
log "INFO" "Restoring snapshot $MANIFEST_ID to $TARGET_DIR"
if ! kopia restore "$MANIFEST_ID" "$TARGET_DIR" >/dev/null; then
    log "ERROR" "Restore failed"
    notify "Restore Failed" "Restore of manifest $MANIFEST_ID failed" "high"
    exit 1
fi

# Database restoration (if applicable)
if [[ "$RESTORE_DB" == "true" ]]; then
    if [[ -f "$TARGET_DIR/db/postgres.sql" ]]; then
        log "INFO" "Restoring PostgreSQL database"
        if command -v psql >/dev/null 2>&1 && [[ -n "${PGHOST:-}" ]]; then
            export PGPASSWORD="${PGPASSWORD:-}"
            psql -h "${PGHOST:-localhost}" -p "${PGPORT:-5432}" \
                -U "${PGUSER:-postgres}" -d "${PGDATABASE:-postgres}" \
                -f "$TARGET_DIR/db/postgres.sql" >/dev/null 2>/dev/null || {
                log "WARN" "PostgreSQL restore failed"
            }
            unset PGPASSWORD
        else
            log "WARN" "PostgreSQL client not available or connection details missing"
        fi
    fi

    if [[ -f "$TARGET_DIR/db/mysql.sql" ]]; then
        log "INFO" "Restoring MySQL database"
        if command -v mysql >/dev/null 2>&1 && [[ -n "${MYSQL_HOST:-}" ]]; then
            # Пароль только через env (без -p в argv).
            export MYSQL_PWD="${MYSQL_PASSWORD:-}"
            mysql -h "${MYSQL_HOST:-localhost}" -P "${MYSQL_PORT:-3306}" \
                -u "${MYSQL_USER:-root}" \
                < "$TARGET_DIR/db/mysql.sql" >/dev/null 2>/dev/null || {
                log "WARN" "MySQL restore failed"
            }
            unset MYSQL_PWD
        else
            log "WARN" "MySQL client not available or connection details missing"
        fi
    fi
fi

log "INFO" "Restore completed successfully"
notify "Restore Completed" "Snapshot $MANIFEST_ID restored to $TARGET_DIR" "low"

# Output restored location
echo "$TARGET_DIR"
