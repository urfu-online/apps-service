#!/bin/bash
set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[$(date +'%Y-%m-%d %H:%M:%S')]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; }

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$SCRIPT_DIR"
ENV_FILE="$PROJECT_ROOT/.env"

# Важно: используем `--env-file` с абсолютным путём (если .env существует), чтобы интерполяция
# ${VAR:-default} работала стабильно независимо от текущей директории запуска.
COMPOSE_ARGS=()
if [[ -f "$ENV_FILE" ]]; then
    COMPOSE_ARGS+=(--env-file "$ENV_FILE")
else
    warn ".env not found at $ENV_FILE; continuing without --env-file"
fi

# PLATFORM_DOMAIN из .env (для master_url в .ops-config.local.yml); по умолчанию localhost.
PLATFORM_DOMAIN=$(grep '^PLATFORM_DOMAIN=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "' || true)
PLATFORM_DOMAIN="${PLATFORM_DOMAIN:-localhost}"
APP_ENV_VALUE=$(grep '^APP_ENV=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "' || true)
APP_ENV_VALUE="${APP_ENV_VALUE:-prod}"
BRANCH=""

check_directory() {
    if [[ ! -d "$PROJECT_ROOT/_core" ]] || [[ ! -d "$PROJECT_ROOT/services" ]]; then
        error "This script must be run from the project root where _core and services directories exist."
        exit 1
    fi
}

# master_url для CLI в gitignored .ops-config.local.yml (deep-merge поверх
# .ops-config.yml): production не публикует порт Master на хост, дефолт CLI
# http://localhost:8001 не работает — CLI ходит в Master через Caddy /admin.
# Идемпотентно: существующий ключ обновляется, остальное содержимое файла
# сохраняется. Та же логика, что в install-server.sh (ensure_ops_master_url).
ensure_ops_master_url() { # $1 = путь к .ops-config.local.yml, $2 = master_url
    local file="$1" url="$2"
    if [[ -f "$file" ]] && grep -q '^master_url:' "$file"; then
        sed -i "s|^master_url:.*|master_url: ${url}|" "$file"
    elif [[ -f "$file" ]]; then
        printf '\n# master_url для CLI: доступ к Master через Caddy (порт на хост не публикуется)\nmaster_url: %s\n' "$url" >> "$file"
    else
        printf '# Local override .ops-config.yml (gitignored; CLI deep-merge поверх)\nmaster_url: %s\n' "$url" > "$file"
    fi
}

ensure_cli_master_url() {
    local domain="${PLATFORM_DOMAIN:-localhost}"
    local local_cfg="$PROJECT_ROOT/.ops-config.local.yml"
    ensure_ops_master_url "$local_cfg" "https://${domain}/admin"
    log "CLI master_url: $local_cfg -> https://${domain}/admin"
}

create_backups() {
    log "Creating backups..."
    
    # Stop master temporarily for consistent backup
    log "Stopping master service..."
    docker compose "${COMPOSE_ARGS[@]}" -f "$PROJECT_ROOT/_core/master/docker-compose.yml" down || warn "Failed to stop master service"

    # Backup database
    DB_PATH="$PROJECT_ROOT/_core/master/master.db"
    if [[ -f "$DB_PATH" ]]; then
        BACKUP_DB_NAME="/tmp/master.db.backup.$(date +%Y%m%d_%H%M%S)"
        log "Backing up database to $BACKUP_DB_NAME..."
        cp "$DB_PATH" "$BACKUP_DB_NAME" || warn "Failed to backup master.db"
    else
        warn "Database file not found at $DB_PATH, skipping backup"
    fi

    # Backup services (исключаем директории, требующие root)
    SERVICES_BACKUP="/tmp/services-backup.$(date +%Y%m%d_%H%M%S).tgz"
    log "Backing up services to $SERVICES_BACKUP..."
    tar --exclude='*/postgres/data' \
        --exclude='*/data/redis' \
        --exclude='*/logs' \
        --exclude='*/node_modules' \
        --exclude='*/.git' \
        --exclude='*/__pycache__' \
        czf "$SERVICES_BACKUP" services/ 2>/dev/null || warn "tar finished with warnings (some dirs skipped)"

    # Backup Caddy configuration
    CADDY_BACKUP="/tmp/caddy-backup.$(date +%Y%m%d_%H%M%S).tgz"
    log "Backing up Caddy config to $CADDY_BACKUP..."
    tar czf "$CADDY_BACKUP" -C "$PROJECT_ROOT" _core/caddy/ 2>/dev/null || warn "Caddy backup warning"

    log "Verifying backup files..."
    ls -lh /tmp/*.backup.* /tmp/*.tgz 2>/dev/null || true

    log "Restarting master service..."
    "$PROJECT_ROOT/restart_core.sh" || error "Failed to restart core services"
}

pull_latest_code() {
    log "Pulling latest code..."
    cd "$PROJECT_ROOT"
    local target_branch="${BRANCH:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)}"
    if [[ -z "$target_branch" || "$target_branch" == "HEAD" ]]; then
        error "Не удалось определить ветку для обновления (detached HEAD?) — используйте --branch NAME"
        exit 1
    fi
    log "Ветка обновления: $target_branch"
    if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
        warn "Есть локальные изменения tracked-файлов:"
        git status --short
        log "Сохраняю их в git stash (вернуть при необходимости: git stash pop)..."
        git stash push -m "update-platform $(date +%Y%m%d-%H%M%S)"
        log "Сохранено: $(git stash list | head -1)"
    else
        log "No local changes detected"
    fi
    if ! git fetch origin "$target_branch"; then
        error "git fetch origin $target_branch не удался — обновление остановлено"
        exit 1
    fi
    if ! git pull --ff-only origin "$target_branch"; then
        error "git pull --ff-only origin $target_branch не удался — обновление остановлено"
        exit 1
    fi
    log "Successfully pulled latest code"
    log "Last commits:"
    git log --oneline -5
}

update_cli() {
    log "Обновление platform CLI..."
    local cli_dir="$PROJECT_ROOT/_core/platform-cli"
    if [[ ! -f "$cli_dir/install.sh" ]]; then
        warn "platform-cli/install.sh не найден — пропускаю обновление CLI"
        return 0
    fi
    # Системный pipx из install-server (новый, понимает metadata 0.13) лежит
    # в /opt/pipx/bin/pipx; системный /usr/bin/pipx может быть старым.
    local pipx_bin="/opt/pipx/bin/pipx"
    if [[ -x "$pipx_bin" ]]; then
        if [[ $EUID -eq 0 ]]; then
            PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin "$pipx_bin" install --force "$cli_dir" || warn "Не удалось обновить системный platform CLI"
        elif sudo -n true 2>/dev/null || [[ -t 0 ]]; then
            sudo env PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin "$pipx_bin" install --force "$cli_dir" || warn "Не удалось обновить системный platform CLI"
        else
            warn "Нет sudo для обновления системного CLI — обновляю пользовательскую установку"
            bash "$cli_dir/install.sh" || warn "Не удалось обновить platform CLI"
        fi
    elif [[ $EUID -eq 0 ]]; then
        bash "$cli_dir/install.sh" --system || warn "Не удалось обновить системный platform CLI"
    elif sudo -n true 2>/dev/null || [[ -t 0 ]]; then
        sudo bash "$cli_dir/install.sh" --system || warn "Не удалось обновить системный platform CLI"
    else
        warn "Нет sudo для обновления системного CLI — обновляю пользовательскую установку"
        bash "$cli_dir/install.sh" || warn "Не удалось обновить platform CLI"
    fi
}

restart_core() {
    log "Restarting core services..."
    "$PROJECT_ROOT/restart_core.sh" --build
    log "Checking if services are running..."
    docker ps --filter "status=running" --format "table {{.Names}}\t{{.Status}}" | grep -E "(master|caddy)" || warn "Core services not detected"
}

wait_admin_route() {
    local domain="${PLATFORM_DOMAIN:-localhost}" code="000" i
    for i in $(seq 1 30); do
        if [[ "$domain" == "localhost" ]]; then
            code=$(curl -sk --noproxy '*' -m 5 -o /dev/null -w '%{http_code}' "https://localhost/admin/" 2>/dev/null || true)
        else
            code=$(curl -sk --noproxy '*' -m 5 --resolve "${domain}:443:127.0.0.1" \
                -o /dev/null -w '%{http_code}' "https://${domain}/admin/" 2>/dev/null || true)
        fi
        if [[ "$code" =~ ^(200|301|302|303|307|308)$ ]]; then
            log "/admin доступен (HTTP $code)"
            return 0
        fi
        sleep 2
    done
    warn "/admin не ответил 200/3xx (последний HTTP $code)"
    return 1
}

verify_update() {
    log "Verifying the update..."
    local master_status="000" ready_status="000" i
    for i in $(seq 1 60); do
        master_status=$(docker exec platform-master curl -s --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz 2>/dev/null || true)
        [[ "$master_status" == "200" ]] && break
        sleep 3
    done
    if [[ "$master_status" == "200" ]]; then
        log "Master /healthz OK (200)"
    else
        error "Master /healthz HTTP $master_status — обновление не прошло проверку"
        docker logs platform-master --tail 50 || true
        return 1
    fi
    ready_status=$(docker exec platform-master curl -s --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/readyz 2>/dev/null || true)
    if [[ "$ready_status" == "200" ]]; then
        log "Master /readyz OK (200)"
    else
        error "Master /readyz HTTP $ready_status — обновление не прошло проверку"
        docker logs platform-master --tail 50 || true
        return 1
    fi

    wait_admin_route || true

    if command -v platform2 >/dev/null 2>&1; then
        local cli_env=(NO_COLOR=1)
        if [[ "$APP_ENV_VALUE" == "dev" ]]; then
            cli_env+=(PLATFORM_SSL_VERIFY=false)
        fi
        log "platform2 info:"
        env "${cli_env[@]}" platform2 info || warn "platform2 info завершился с ошибкой"
        log "platform2 status:"
        env "${cli_env[@]}" platform2 status || warn "platform2 status завершился с ошибкой"
    else
        warn "platform2 не найден в PATH — проверьте установку CLI"
    fi
}

show_checklist() {
    log "Update completed. Remember to check:"
    echo "
- ${YELLOW}[ ]${NC} platform2 status / platform2 info — состояние платформы
- ${YELLOW}[ ]${NC} UI: https://${PLATFORM_DOMAIN}/admin
- ${YELLOW}[ ]${NC} Проверить ключевые сервисы и логи при необходимости
"
}

main() {
    log "Starting platform update process..."
    check_directory
    echo -e "${YELLOW}"
    read -p "This script will update the platform and take backups. Continue? [y/N]: " -n 1 -r REPLY
    echo -e "${NC}"
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then error "Update cancelled."; exit 1; fi

    create_backups
    pull_latest_code
    update_cli
    ensure_cli_master_url
    restart_core
    verify_update
    show_checklist
    log "Platform update process completed!"
}

usage() { echo "Usage: $0 [--branch NAME]"; exit 0; }
while [[ $# -gt 0 ]]; do
    case "$1" in
        --branch)
            if [[ $# -lt 2 || -z "${2:-}" || "$2" == -* ]]; then
                error "Опция --branch требует имя ветки"
                exit 2
            fi
            BRANCH="$2"
            shift 2
            ;;
        --branch=*)
            BRANCH="${1#*=}"
            if [[ -z "$BRANCH" ]]; then
                error "Опция --branch требует имя ветки"
                exit 2
            fi
            shift
            ;;
        -h|--help) usage ;;
        *) error "Unknown argument: $1"; exit 2 ;;
    esac
done
main
