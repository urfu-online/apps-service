# Выкатка платформы на прод (apps-service)

**Коротко:** зайти на сервер → сделать бэкап → `git pull` в `/apps` → обновить `.env` для Kopia → пересобрать и перезапустить core → проверить health, `/admin`, API и логи → передать support, что платформа обновлена.

**Что нужно:** SSH-доступ к серверу, `sudo`; на сервере ветка `main`; изменения платформы уже влиты в `main` и проверены на стенде. Docker на проде 29.8.2 — с ним всё работает, ничего в Docker менять не нужно. Простой на время пересборки — несколько минут.

**Что не делаем:** не трогаем `services/public/support` (его обновляет команда support по своей инструкции), не правим файлы в `_core/caddy/conf.d/` руками — они генерируются master'ом.

Все команды ниже выполняются на сервере в `/apps`.

---

## Шаг 1. Зафиксировать, что сейчас на сервере

```bash
ssh <server>
cd /apps
git branch --show-current
git log --oneline -3
git status --short
```

Ожидаем: ветка `main`, локальных изменений в tracked-файлах нет. Если `git status` показывает изменения или вы не на `main` — **остановитесь** и разберитесь до обновления.

Сохраните текущий коммит — он понадобится для отката:

```bash
PREV_SHA=$(git rev-parse HEAD)
echo "$PREV_SHA"
```

---

## Шаг 2. Бэкап (обязательно)

Останавливаем master, чтобы база скопировалась консистентно; Caddy и сервисы продолжают работать.

```bash
sudo docker compose --env-file /apps/.env -f /apps/_core/master/docker-compose.yml stop master
```

Создаём каталог бэкапа и копируем всё нужное:

```bash
cd /apps
BK=/root/apps-release-$(date +%Y%m%d-%H%M%S)
sudo mkdir -p "$BK"
echo "$PREV_SHA" | sudo tee "$BK/prev_sha.txt" >/dev/null

sudo cp -a _core/master/master.db "$BK/master.db"
sudo tar --exclude='services/public/support/data' --exclude='services/public/support/logs' \
  --exclude='*/node_modules' --exclude='*/.git' \
  -czf "$BK/services.tgz" services
sudo tar -czf "$BK/caddy.tgz" \
  _core/caddy/Caddyfile _core/caddy/conf.d _core/caddy/templates _core/caddy/snippets

sudo cp -a .env .ops-config.yml "$BK/" 2>/dev/null || true
sudo cp -a .ops-config.local.yml .platform-credentials "$BK/" 2>/dev/null || true
sudo cp -a _core/kopia/.env "$BK/kopia.env" 2>/dev/null || true
sudo cp -a _core/kopia/config "$BK/kopia-config" 2>/dev/null || true

sudo chmod -R go-rwx "$BK"
sudo ls -lh "$BK"
```

Ожидаем: `master.db`, `services.tgz`, `caddy.tgz`, `prev_sha.txt` на месте, размеры не нулевые. Запомните путь `$BK` (он выведется в `ls`; в следующих шагах используется та же переменная — выполняйте шаги в одной сессии SSH).

---

## Шаг 3. Обновить код платформы

```bash
cd /apps
git fetch origin main
git pull --ff-only origin main
git log --oneline -1
```

Ожидаем: `git pull` прошёл fast-forward, последний коммит — релизный. Если pull ругается на локальные изменения — **не делайте** `reset --hard`/`checkout`; остановитесь и покажите вывод.

---

## Шаг 4. Подготовить и запустить Kopia

Новая версия Kopia поднимает TLS-сервер и генерирует client config для master в `_core/kopia/config/client.config`.

Проверьте, что в `/apps/.env` есть нужные переменные (значения должны совпадать с `_core/kopia/.env`):

```bash
sudo grep -q '^KOPIA_REPOSITORY=' /apps/.env && echo "KOPIA_REPOSITORY: ok" || echo "KOPIA_REPOSITORY: НЕТ"
sudo grep -q '^KOPIA_REPOSITORY_PASSWORD=' /apps/.env && echo "KOPIA_REPOSITORY_PASSWORD: ok" || echo "KOPIA_REPOSITORY_PASSWORD: НЕТ"
```

Если чего-то нет — добавьте значения из `_core/kopia/.env` (команда ниже не печатает пароль в терминал):

```bash
sudo bash -c '
  set -a; . /apps/_core/kopia/.env; set +a
  grep -q "^KOPIA_REPOSITORY=" /apps/.env || echo "KOPIA_REPOSITORY=${KOPIA_REPOSITORY:-/repository}" >> /apps/.env
  grep -q "^KOPIA_REPOSITORY_PASSWORD=" /apps/.env || echo "KOPIA_REPOSITORY_PASSWORD=${KOPIA_REPOSITORY_PASSWORD}" >> /apps/.env
'
```

Если в `_core/kopia/.env` задан отдельный `KOPIA_SERVER_PASSWORD`, добавьте его и в `/apps/.env` таким же образом (иначе master использует пароль репозитория).

Запустите/пересоздайте Kopia и дождитесь `healthy`:

```bash
cd /apps/_core/kopia
sudo docker compose up -d --force-recreate
for i in $(seq 1 30); do
  h=$(sudo docker inspect -f '{{.State.Health.Status}}' kopia 2>/dev/null || true)
  echo "kopia: $h"
  [ "$h" = "healthy" ] && break
  sleep 3
done
```

Ожидаем: `kopia: healthy`. Проверьте, что client config появился:

```bash
sudo ls -la /apps/_core/kopia/config/
```

Ожидаем файлы `client.config`, `tls.cert`, `tls.key` (старый `config/config/repository.config`, если был, entrypoint переносит сам). Если Kopia не стала healthy — смотрите `sudo docker logs kopia --tail 50` и остановитесь до выяснения (core ещё не пересобран; при необходимости откатите бэкапом из шага 2).

---

## Шаг 5. Пересобрать и запустить core

```bash
cd /apps
sudo ./restart_core.sh --build
```

Дождитесь готовности master:

```bash
for i in $(seq 1 60); do
  code=$(sudo docker exec platform-master curl -s --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz || true)
  echo "healthz: $code"
  [ "$code" = "200" ] && break
  sleep 3
done
```

Ожидаем: `healthz: 200`. Проверьте `/readyz`:

```bash
sudo docker exec platform-master curl -s --noproxy '*' http://127.0.0.1:8000/readyz
```

Ожидаем JSON с `"status":"ok"` и `ok` во всех проверках (`database`, `discovery`, `caddy`, `config_sync`).

---

## Шаг 6. Проверить платформу

### 6.1. Контейнеры и логи

```bash
sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
sudo docker logs platform-master --tail 80
sudo docker logs kopia --tail 30
```

Ожидаем: `platform-master`, `caddy`, `kopia` — Up/healthy; в логах master нет `ERROR` про manifest/discovery и нет `KOPIA_REPOSITORY_PASSWORD is not set`; планировщик бэкапов запущен.

### 6.2. Маршрут `/admin`

```bash
DOMAIN=$(sudo grep '^PLATFORM_DOMAIN=' /apps/.env | cut -d= -f2-)
curl -sk -o /dev/null -w 'admin: %{http_code}\n' "https://${DOMAIN}/admin/"
```

Ожидаем `200` или редирект на форму входа (не `404` и не `403`; `403` возможен только с публичного IP — запускайте проверку на сервере). Убедитесь, что в браузере с приватного адреса открывается форма входа и логин работает.

### 6.3. API: без токена закрыт, с токеном открыт

```bash
TOKEN=$(sudo awk -F= '/^API_TOKEN=/{print $2}' /apps/.platform-credentials)

sudo docker exec platform-master curl -s -o /dev/null -w 'no_auth: %{http_code}\n' \
  http://127.0.0.1:8000/api/services/
# ожидаем 401

sudo docker exec platform-master curl -s -o /dev/null -w 'auth: %{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/services/
# ожидаем 200
```

Если `auth` вернул 401 — проверьте, что `API_TOKEN` в `/apps/.platform-credentials` соответствует реальному пользователю (в builtin-режиме это числовой id пользователя).

### 6.4. Caddy и CLI

```bash
sudo docker exec caddy caddy validate --config /etc/caddy/Caddyfile
ls /apps/_core/caddy/conf.d/
platform2 info
platform2 status
```

Ожидаем: `Valid configuration`; в `conf.d` есть конфиги сервисов и `_subfolder_<домен>.caddy`; `platform2 info` показывает Docker и Master доступными; `platform2 status` — сервисы в понятном состоянии, без неожиданных Problems.

### 6.5. Существующие сервисы

```bash
curl -sk -o /dev/null -w 'help.openedu.urfu.ru: %{http_code}\n' https://help.openedu.urfu.ru/
curl -sk -o /dev/null -w 'help.urfu.online: %{http_code}\n' https://help.urfu.online/
```

Ожидаем `200` (сервисы продолжают работать). Маршруты мостов `/bridges/*` после обновления support проверяет команда support по своему чеклисту.

---

## Шаг 7. Передать support

Сообщите команде support, что платформа обновлена и готова. Дальше они по своей инструкции обновляют support, поднимают мосты и обновляют URL вебхуков Zammad. Платформенный админ `services/public/support` не меняет.

---

## Откат (если что-то пошло не так)

```bash
cd /apps
BK=$(sudo ls -dt /root/apps-release-* | head -1)
PREV_SHA=$(sudo cat "$BK/prev_sha.txt")

sudo docker compose --env-file /apps/.env -f /apps/_core/master/docker-compose.yml down
sudo docker compose --env-file /apps/.env -f /apps/_core/caddy/docker-compose.yml down

sudo git reset --hard "$PREV_SHA"
sudo cp -a "$BK/master.db" _core/master/master.db
sudo tar -xzf "$BK/services.tgz" -C /apps
sudo tar -xzf "$BK/caddy.tgz" -C /apps
sudo cp -a "$BK/.env" /apps/.env
sudo cp -a "$BK/.ops-config.yml" /apps/.ops-config.yml 2>/dev/null || true
sudo cp -a "$BK/.ops-config.local.yml" /apps/.ops-config.local.yml 2>/dev/null || true
sudo cp -a "$BK/.platform-credentials" /apps/.platform-credentials 2>/dev/null || true

if [ -f "$BK/kopia.env" ]; then
  sudo cp -a "$BK/kopia.env" _core/kopia/.env
  sudo rm -rf _core/kopia/config
  [ -d "$BK/kopia-config" ] && sudo cp -a "$BK/kopia-config" _core/kopia/config
  cd /apps/_core/kopia && sudo docker compose up -d --force-recreate && cd /apps
fi

sudo ./restart_core.sh --build
sudo docker exec platform-master curl -s --noproxy '*' -o /dev/null -w 'healthz: %{http_code}\n' http://127.0.0.1:8000/healthz
```

Ожидаем `healthz: 200` и работающие сервисы. Если откат делается после обновления support — support откатывает свою часть по своей инструкции.

---

## Чек-лист (отметьте по ходу)

- [ ] Шаг 1: ветка `main`, локальных изменений нет, `PREV_SHA` сохранён
- [ ] Шаг 2: бэкап в `/root/apps-release-*` создан, файлы не пустые
- [ ] Шаг 3: `git pull --ff-only` прошёл, коммит релиза на месте
- [ ] Шаг 4: `kopia` healthy, `config/client.config` создан
- [ ] Шаг 5: `restart_core.sh --build` прошёл, `healthz=200`, `readyz` ok
- [ ] Шаг 6: `/admin` открывается, API 401/200, `platform2 info/status` в порядке, логи чистые, сервисы 200
- [ ] Шаг 7: support уведомлён
