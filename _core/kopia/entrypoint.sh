#!/bin/sh
# Entrypoint контейнера Kopia (prod + staging, T2.8/T4.2).
#
# Пароли приходят только из окружения (не из argv и не из репозитория):
# - KOPIA_REPOSITORY_PASSWORD (или KOPIA_PASSWORD) — пароль репозитория;
# - KOPIA_SERVER_PASSWORD — пароль Kopia server/control API и repository user
#   (fallback на пароль репозитория, как было в prod);
# - KOPIA_SERVER_CONTROL_USER/KOPIA_SERVER_CONTROL_PASSWORD — control API
#   (fallback на KOPIA_SERVER_USERNAME/KOPIA_SERVER_PASSWORD).
#
# Kopia 0.23 repository API (gRPC) требует TLS, а snapshot-команды работают
# через client config (repository.config). Поэтому entrypoint:
#   1) идемпотентно инициализирует repository (filesystem/s3/sftp);
#   2) создаёт TLS cert/key в общем каталоге config (если ещё нет);
#   3) создаёт repository user <user>@<hostname> + ACL (FULL) для Master;
#   4) поднимает `kopia server start` с TLS;
#   5) генерирует client config для Master в общем каталоге
#      (<config_dir>/client.config), который Master монтирует read-only и
#      передаёт через KOPIA_CONFIG_PATH.
set -eu

REPO_PASSWORD="${KOPIA_REPOSITORY_PASSWORD:-${KOPIA_PASSWORD:-}}"
: "${REPO_PASSWORD:?KOPIA_REPOSITORY_PASSWORD (or KOPIA_PASSWORD) is required — заполните _core/kopia/.env}"
export KOPIA_PASSWORD="$REPO_PASSWORD"

CONFIG_FILE="${KOPIA_CONFIG_PATH:-${KOPIA_CONFIG_FILE:-/kopia/config/repository.config}}"
CONFIG_DIR="$(dirname "$CONFIG_FILE")"
STORAGE_TYPE="${KOPIA_STORAGE_TYPE:-filesystem}"
REPOSITORY_PATH="${KOPIA_REPOSITORY_PATH:-${KOPIA_REPOSITORY:-/repository}}"
SERVER_ADDRESS="${KOPIA_SERVER_ADDRESS:-0.0.0.0:51515}"
SERVER_USERNAME="${KOPIA_SERVER_USERNAME:-admin}"
SERVER_PASSWORD="${KOPIA_SERVER_PASSWORD:-$REPO_PASSWORD}"
CONTROL_USER="${KOPIA_SERVER_CONTROL_USER:-$SERVER_USERNAME}"
CONTROL_PASSWORD="${KOPIA_SERVER_CONTROL_PASSWORD:-$SERVER_PASSWORD}"
TLS_CERT_FILE="${KOPIA_TLS_CERT_FILE:-$CONFIG_DIR/tls.cert}"
TLS_KEY_FILE="${KOPIA_TLS_KEY_FILE:-$CONFIG_DIR/tls.key}"
TLS_FINGERPRINT_FILE="${KOPIA_TLS_FINGERPRINT_FILE:-$CONFIG_DIR/tls.fingerprint}"
CLIENT_CONFIG_FILE="${KOPIA_CLIENT_CONFIG_FILE:-$CONFIG_DIR/client.config}"
CLIENT_USERNAME="${SERVER_USERNAME}"
CLIENT_HOSTNAME="${KOPIA_CLIENT_HOSTNAME:-master}"
CLIENT_CACHE_DIR="${KOPIA_CLIENT_CACHE_DIR:-/tmp/kopia-client-cache}"
CLIENT_SERVER_URL="${KOPIA_CLIENT_SERVER_URL:-https://kopia:51515}"

mkdir -p "$CONFIG_DIR"

# Совместимость с прежней раскладкой prod-compose (volume ./config:/kopia,
# конфиг лежал в /kopia/config/repository.config -> host ./config/config/...):
# переносим его в новый CONFIG_DIR, не пересоздавая репозиторий.
LEGACY_CONFIG_FILE="$CONFIG_DIR/config/repository.config"
if [ ! -f "$CONFIG_FILE" ] && [ -f "$LEGACY_CONFIG_FILE" ]; then
    echo "[kopia] migrating legacy repository config $LEGACY_CONFIG_FILE -> $CONFIG_FILE" >&2
    cp "$LEGACY_CONFIG_FILE" "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"
fi

if [ ! -f "$CONFIG_FILE" ]; then
    echo "[kopia] initializing repository (storage type: $STORAGE_TYPE)" >&2
    case "$STORAGE_TYPE" in
        filesystem)
            mkdir -p "$REPOSITORY_PATH"
            if [ -f "$REPOSITORY_PATH/kopia.repository.f" ] || [ -f "$REPOSITORY_PATH/kopia.repository" ]; then
                echo "[kopia] connecting to existing repository at $REPOSITORY_PATH" >&2
                kopia repository connect filesystem \
                    --path="$REPOSITORY_PATH" \
                    --config-file="$CONFIG_FILE"
            else
                echo "[kopia] creating repository at $REPOSITORY_PATH" >&2
                kopia repository create filesystem \
                    --path="$REPOSITORY_PATH" \
                    --config-file="$CONFIG_FILE"
            fi
            ;;
        s3)
            : "${KOPIA_S3_BUCKET:?KOPIA_S3_BUCKET is required for storage type s3}"
            set -- --bucket "$KOPIA_S3_BUCKET" --config-file="$CONFIG_FILE"
            [ -n "${AWS_REGION:-}" ] && set -- "$@" --region "$AWS_REGION"
            [ -n "${KOPIA_S3_ENDPOINT:-}" ] && set -- "$@" --endpoint "$KOPIA_S3_ENDPOINT"
            # AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY Kopia читает из env.
            kopia repository create s3 "$@"
            ;;
        sftp)
            : "${KOPIA_SFTP_HOST:?KOPIA_SFTP_HOST is required for storage type sftp}"
            : "${KOPIA_SFTP_USER:?KOPIA_SFTP_USER is required for storage type sftp}"
            : "${KOPIA_SFTP_PATH:?KOPIA_SFTP_PATH is required for storage type sftp}"
            set -- --host "$KOPIA_SFTP_HOST" --port "${KOPIA_SFTP_PORT:-22}" \
                --username "$KOPIA_SFTP_USER" --path "$KOPIA_SFTP_PATH" \
                --config-file="$CONFIG_FILE"
            [ -n "${KOPIA_SFTP_KEYFILE:-}" ] && set -- "$@" --keyfile "$KOPIA_SFTP_KEYFILE"
            kopia repository create sftp "$@"
            ;;
        *)
            echo "[kopia] unsupported storage type: $STORAGE_TYPE" >&2
            exit 1
            ;;
    esac
    echo "[kopia] repository ready" >&2
else
    echo "[kopia] repository config exists: $CONFIG_FILE" >&2
fi

# TLS cert/key (persistent in config dir/volume).
if [ ! -f "$TLS_CERT_FILE" ] || [ ! -f "$TLS_KEY_FILE" ]; then
    echo "[kopia] generating self-signed TLS certificate" >&2
    rm -f "$TLS_CERT_FILE" "$TLS_KEY_FILE"
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$TLS_KEY_FILE" \
        -out "$TLS_CERT_FILE" \
        -days 3650 \
        -subj "/CN=kopia" \
        -addext "subjectAltName=DNS:kopia,DNS:localhost,IP:127.0.0.1" \
        >/dev/null 2>&1
    chmod 600 "$TLS_KEY_FILE"
fi
# Kopia server-cert-fingerprint = sha256 hex от DER сертификата.
openssl x509 -in "$TLS_CERT_FILE" -outform DER | sha256sum \
    | awk '{print $1}' > "$TLS_FINGERPRINT_FILE"
TLS_FINGERPRINT="$(cat "$TLS_FINGERPRINT_FILE")"

# Repository user + ACL для Master (against local repo config, до старта server).
# Пароль пользователя репозитория = server password (его же скрипты/gateway
# передают через KOPIA_PASSWORD).
export KOPIA_CONFIG_PATH="$CONFIG_FILE"
export KOPIA_PASSWORD="$REPO_PASSWORD"
export KOPIA_SERVER_USERNAME="$SERVER_USERNAME"
export KOPIA_SERVER_PASSWORD="$SERVER_PASSWORD"
export KOPIA_SERVER_CONTROL_USER="$CONTROL_USER"
export KOPIA_SERVER_CONTROL_PASSWORD="$CONTROL_PASSWORD"

CLIENT_USER_ID="${CLIENT_USERNAME}@${CLIENT_HOSTNAME}"
case "$CLIENT_USER_ID" in
    *[!A-Za-z0-9._@-]*)
        echo "[kopia] invalid repository user id: $CLIENT_USER_ID" >&2
        exit 1
        ;;
esac
if ! kopia server users info "$CLIENT_USER_ID" >/dev/null 2>&1; then
    echo "[kopia] adding repository user $CLIENT_USER_ID" >&2
    # Пароль не передаём в argv: kopia читает его только из tty
    # (--ask-password), поэтому подаём через pty с отключённым echo и
    # подавляем вывод script (он может содержать эхо введённых строк).
    if ! { printf '%s\n%s\n' "$SERVER_PASSWORD" "$SERVER_PASSWORD"; } | \
        script -q -c "stty -echo; kopia server users add $CLIENT_USER_ID --ask-password" /dev/null >/dev/null 2>&1; then
        echo "[kopia] failed to set password for repository user $CLIENT_USER_ID" >&2
        exit 1
    fi
fi
for target_type in snapshot policy content user; do
    kopia server acl add \
        --user="$CLIENT_USER_ID" \
        --target="type=$target_type" \
        --access=FULL \
        --overwrite >/dev/null
done

# Start Kopia server (TLS + repository users + basic/control auth from env).
echo "[kopia] starting Kopia server on https://${SERVER_ADDRESS}" >&2
kopia server start \
    --config-file="$CONFIG_FILE" \
    --address="$SERVER_ADDRESS" \
    --server-username="$SERVER_USERNAME" \
    --tls-cert-file="$TLS_CERT_FILE" \
    --tls-key-file="$TLS_KEY_FILE" &
SERVER_PID=$!

cleanup_server() {
    if kill -0 "$SERVER_PID" 2>/dev/null; then
        kill -TERM "$SERVER_PID" 2>/dev/null || true
        wait "$SERVER_PID" 2>/dev/null || true
    fi
}
trap 'cleanup_server; exit 0' TERM INT

# Wait until control API отвечает (TLS cert pinning через fingerprint).
i=0
while [ "$i" -lt 120 ]; do
    if kopia server status \
        --address="https://127.0.0.1:${SERVER_ADDRESS##*:}" \
        --server-cert-fingerprint="$TLS_FINGERPRINT" >/dev/null 2>&1; then
        break
    fi
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        echo "[kopia] server exited before becoming ready" >&2
        wait "$SERVER_PID" || true
        exit 1
    fi
    i=$((i + 1))
    sleep 0.5
done
if [ "$i" -ge 120 ]; then
    echo "[kopia] server did not become ready in time" >&2
    cleanup_server
    exit 1
fi

# Client config для Master (repo user + TLS fingerprint + hostname=master).
rm -f "$CLIENT_CONFIG_FILE" "$CLIENT_CONFIG_FILE.mlock"
KOPIA_PASSWORD="$SERVER_PASSWORD" kopia repository connect server \
    --url="$CLIENT_SERVER_URL" \
    --server-cert-fingerprint="$TLS_FINGERPRINT" \
    --override-username="$CLIENT_USERNAME" \
    --override-hostname="$CLIENT_HOSTNAME" \
    --config-file="$CLIENT_CONFIG_FILE" \
    --cache-directory="$CLIENT_CACHE_DIR" \
    >/dev/null
chmod 600 "$CLIENT_CONFIG_FILE"
echo "[kopia] client config ready: $CLIENT_CONFIG_FILE" >&2

wait "$SERVER_PID"
