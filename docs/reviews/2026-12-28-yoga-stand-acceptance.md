# Приёмка платформы на стенде yoga (stand247) — 2026-12-28

**Ветка/версия платформы:** `platform-cli-v2` @ `3f6e3b46d6f5a10a6951e2a17c601d5d8f59d16d` (PR #62), зафиксирована пользователем.
**Ветка/версия support:** `feat/bridges-path-routing` @ `51c906a4ac5d6b2bb29b554541ff6c13a675b1d7` (PR #5), развёрнута командой support.
**Стенд:** yoga / stand247, `192.168.0.247`, `/home/gowen/stand/apps`, Docker 20.10.24, Docker Compose v5.7.1, Caddy 2.10.2.
**Бэкап перед обновлением:** `/home/gowen/stand/backups/20261228-pre-remediation` (master.db, services.tgz, caddy.tgz, .env, ops-config, локальный патч, HEAD, docker ps/images).

## 1. Ход обновления платформы

- Исходное состояние стенда: `878a676` + локальные патчи `tls internal`; support `953fa69`, без `service.local.yml`.
- Сделаны backup, `git reset --hard`, fast-forward `878a676..3f6e3b4` (HTTPS fetch), `./restart_core.sh --build`.
- Для HTTPS-проверок на вымышленных доменах стенда повторно наложен **локальный стендовый** патч `tls internal` (Caddyfile + 3 шаблона; в git/PR не входит).
- Сборка `master-master:latest` прошла успешно; контейнер `platform-master` поднят, порт `8001` на хост больше не публикуется (`expose 8000`).
- Новые маунты `../../_core:/_core:ro` и `../kopia/config:/kopia-client:ro` присутствуют; `/kopia-client` пуст, т.к. Kopia на стенде не развёрнута.
- `/healthz` = 200, `/readyz` = 200 (`database/discovery/caddy/config_sync` — ok).
- Тестовые сервисы `test-api`, `test-auto-sub`, `test-multi-route` были остановлены — подняты; для `test-auto-sub` добавлен `/health` в контейнер (фикстура не содержала health-файла).

## 2. Результаты проверок платформы

### PASS

- Генерация Caddy из манифестов: 8 конфигов в `conf.d`, включая `_subfolder_localhost.caddy` (`/admin` → `platform-master:8000`, `internal_only`).
- Маршруты всех типов через Caddy (HTTPS, `--resolve`):
  - `multi-route.example.com/` → 200, `/health` → 200, `/bridge/x` → 502 (нет `test-bridge` — ожидаемо), `/test-multi-route-assets/x` → 200;
  - `apps.example.com/multi-route/health` → 200;
  - `test-auto-sub.apps.example.com/health` → 200 (после health-файла фикстуры);
  - порт-маршрут `caddy:9100/health` из `platform-master` → 200.
- Регенерация Caddy после `docker restart platform-master`: 8 файлов перегенерированы (отличаются только `Generated` timestamp), 3 `handle /bridges` сохранены, `vk health` после рестарта 200.
- Auth boundary API: без Bearer `/api/services/`, `/api/users/`, `/api/backups/` → 401; с `Authorization: Bearer 1` `/api/services/` → 200; мутация без auth (restart test-multi-route) → 401.
- UI-auth напрямую внутри контейнера: `GET /` и `/login` → 200 (форма логина), `POST /login` → 303 + cookie, `GET /` с cookie → 200; анонимный Socket.IO handshake → 401.
- Backup без Kopia: `POST /api/backups/support/backup` с Bearer → 503 `{"detail":"KOPIA_REPOSITORY_PASSWORD is not set"}`; в `master.audit` записано `backup.create` outcome `unavailable`, `error_code=not_configured`.
- Конфиг нового prod Kopia (`_core/kopia/docker-compose.yml`) валиден (`docker compose config --quiet` → OK).
- **Kopia/staging-приёмка на стенде (живая Kopia 0.23.1, TLS, client config):**
  - `smoke` — PASS (`/readyz` 200, `kopia server status` 0);
  - `fresh-db` — PASS (create → list → restore → delete → retention → export; снапшот непустой `files=3 size=892`);
  - `existing-db` — PASS (FS wins, исторический `backup_records` сохранён, полный цикл);
  - `scheduled` — PASS (scheduled create+retention, `retention_days=14`, аудит scheduler, дедупликация, нет catch-up после рестарта, lock busy без ожидания).
  - Секреты для harness лежат в `tests/staging/.env` (gitignored), в отчёт не выносятся.

### FAIL / находки

#### 1. HIGH: `/admin` через Caddy не работает (404)

- В `_subfolder_localhost.caddy` сгенерировано:
  - `@platform-master { path /admin/* ... }` → `reverse_proxy http://platform-master:8000` с `header_up X-Forwarded-Prefix /admin`; префикс не снимается (`handle`, не `handle_path`).
- Master получает запрос как `GET /admin/ HTTP/1.1`; NiceGUI отвечает `404` (`WARNING nicegui: http://localhost/admin/ not found`).
- Проверено: `https://localhost/admin/` → **404** (HTML Platform Manager); `/admin/login` → **404**; `/admin` без слэша → **404 Service not found** от Caddy fallback.
- Напрямую внутри контейнера: `GET /` → 200 (форма логина), `/login` → 200, логин работает.
- Причина: Master не обрабатывает `X-Forwarded-Prefix`/`root_path` и не принимает путь `/admin/...`; шаблон `subfolder.caddy.j2` не делает strip/rewrite.
- Дополнительно: проверка `install-server.sh` (9.4b) считает успехом любой HTTP-код, кроме `Service not found`; поэтому 404 от NiceGUI прошёл бы как PASS.

#### 2. HIGH/MEDIUM: CLI v2 несовместим с Docker CLI 20.10.24 стенда

- CLI вызывает `docker ps -a --format json` и `docker version --format json`; Docker 20.10.24 не поддерживает ключевое слово `json` в `--format` и печатает литерал `json`.
- Факт на стенде:
  - `platform2 info` → `Docker Expecting value: line 1 column 1 (char 0) [unknown]`;
  - `platform2 status` → `0 из 10 сервисов работают`, все `unknown: Docker недоступен`; `complete=false`;
  - `platform2 service list` (FS-каталог) работает.
- На стенде остальные команды `docker` работают; проблема именно в формате вывода CLI. На проде Docker CLI 29.8.2 — там команда должна работать; на стенде нужно либо поддержать старый CLI (`--format '{{json .}}'`), либо обновить Docker CLI. Не блокер прода, но стенд/CLI-тест на нём деградирует.

#### 3. MEDIUM: ошибка `manifest/name-mismatch` для core-манифеста

- При каждом старте master в логах: `ERROR app.services.discovery: manifest/name-mismatch service=platform-master: name: 'platform-master' не совпадает с именем каталога 'master'`.
- Маршрут `/admin` при этом всё же генерируется; CLI также выводит `master: name 'platform-master' не совпадает с именем каталога 'master'` в Problems.
- Unit-тест `test_real_master_core_layout_discovers_admin_and_renders_caddy` не проверяет отсутствие этой диагностики.

#### 4. MEDIUM: health-check core-сервиса использует неразрешённый placeholder

- `GET /api/health/` → `overall_status=unhealthy`; для `platform-master`:
  `error: "https://${PLATFORM_DOMAIN:-localhost}/admin/healthz"`.
- Placeholder `${PLATFORM_DOMAIN:-localhost}` из core-манифеста не раскрыт health-checker'ом; core-сервис всегда нездоров. Остальные тестовые сервисы падают по DNS (`multi-route.example.com`) — ожидаемо для стенда.

#### 5. MEDIUM: CLI master_url после удаления порта 8001

- `.ops-config.yml` на стенде не содержит `master_url`; дефолт CLI — `http://localhost:8001`.
- Порт 8001 в prod compose удалён; `platform2 info` → `Master недоступен ... localhost:8001 connection refused`, `status` — master source unavailable.
- `install-server.sh` пишет `MASTER_URL=http://platform-master:8000` только в `.platform-credentials`, но не в `.ops-config.yml`; CLI его не читает. Вместе с багом `/admin` (п.1) CLI→Master по сети на хосте сейчас недоступен без дополнительной настройки/фикса.

#### 6. MEDIUM: лог-спам `watchfiles.main` при изменениях в `/services`

- `master` пишет `INFO watchfiles.main: N change detected` каждые ~100 мс, пока support пишет data/log-файлы под `/services`; `awatch(settings.SERVICES_PATH)` смотрит всё дерево, включая `services/public/support/data`/`logs`.
- Функционально scan/regenerate запускается только при изменении `service.yml`/`docker-compose.yml`, но логи засоряются (на стенде — сотни строк за минуты).

#### 7. LOW / наблюдения

- CLI `status` считает сервисами core-каталоги с `docker-compose.yml` без `service.yml` (`_core/backup`, `_core/caddy`, `_core/kopia`, а также старые `_core/caddy.backup.*` на стенде) и выводит 6 Problems; `status` при этом exit 0. На чистом проде стоит проверить ожидаемость вывода (и удалить/игнорировать `caddy.backup.*`).
- `/api/logs/service/test-multi-route` и export вернули пустой результат, хотя `docker logs test-multi-route` непустой: `DockerManager` ищет контейнеры по label `platform.service=<name>`, у тестовых сервисов/stacks label нет (известный backlog S-14, не регресс PR #62; в staging фикстура label имеет и export проходит).
- `POST /api/backups/support/backup` без Kopia вернул 503 с текстовым `detail`, а не structured not_configured (в аудите `error_code=not_configured` есть) — проверить ожидания API-контракта.
- CI PR #62 на GitHub **красный**: `platform-cli CI / Test` — 6 failed/1207 passed (ANSI в `platform2 --help` в CI); `Master unit tests (baseline)` — collection error (`AttributeError: 'Package' object has no attribute 'obj'` в pytest-asyncio, 0 collected); `check-docs` — не установлен плагин `mermaid2`. Lint и audit — pass. Для merge PR нужен зелёный CI.

## 3. Интеграция с support (фиксированный PR support #5 @ 51c906a)

- Support обновлён командой support до `51c906a` (PR #5); `service.local.yml` на стенде нет; `docker-compose.override.yml` (ES 8.17) остался.
- Master-логи: sync каталога прошёл, `retention`-warning исчез, manifest-warning/ошибок по support нет.
- Матрица через платформенный Caddy (TLS internal):
  - `help.openedu.urfu.ru/` → 200 (Zammad);
  - `GET /bridges/vk/health` → 200 `{"ok":true,"channel":"vk"}`;
  - `GET /bridges/max/health` → 503 `not_configured` (missing `MAX_BOT_TOKEN` — ожидаемо);
  - `POST /bridges/examurfu/tickets` `{}` → 400 `{}`;
  - `POST /bridges/vk/internal/zammad-outbound` снаружи → 404;
  - голый `GET /bridges/vk` → 404 (fallback Zammad), зафиксировано;
  - `help.urfu.online/` → 200; `help.urfu.online/bridges/vk/health` → 404 (D3, path-маршрутов нет);
  - внутренний `POST http://support-vk-bridge:8080/internal/zammad-outbound` из `platform-master`: без секрета → 401, с секретом из support `.env` → 200 `{"skipped":true,"reason":"not_agent_public_article"}` (нет внешнего mapping — ожидаемо для пустого payload);
  - `support-max-bridge` internal: 503 `not_configured` (без `MAX_BOT_TOKEN`, graceful-режим); `support-examurfu-bridge` internal outbound не предусмотрен (email-сценарий, 404 ожидаем).
- Caddy-конфиг support: 3 `handle /bridges/{max,vk,examurfu}/*` до fallback Zammad; `support_help_urfu_online.caddy` — только domain. Регенерация после рестарта master сохраняет path-маршруты.
- Реальные токены/вебхуки Zammad не проверялись (на проде); на стенде использованы dummy-настройки.

## 4. Итог

Платформа `3f6e3b4` разворачивается на стенде и в целом работает: маршрутизация всех типов, path-роутинг support, auth boundary API/UI/Socket.IO, регенерация Caddy, Kopia staging (все 4 сценария) — PASS.

До merge/прода требуют решения:
1. `/admin` через Caddy (HIGH, блокирует UI и CLI→Master);
2. совместимость `platform2` с Docker CLI 20.10 (HIGH/MEDIUM);
3. `manifest/name-mismatch` core, health-placeholder, `master_url` CLI, watchfiles-спам (MEDIUM);
4. зелёный CI PR #62 (3 job'а).

---

## 5. Повторная приёмка после исправлений — `5d4a2ae` (2026-12-28)

**SHA:** `5d4a2ae713b1e3823d4d12d874a317a0021bc10f` (PR #62, CI: все 5 проверок SUCCESS).
**Стенд:** yoga, обновлён с `3f6e3b4` fast-forward; бэкап `20261228-pre-5d4a2ae`.

### Подтверждено PASS

- `/admin` через Caddy: `/admin` и `/admin/` → 200 (форма входа, `action="/admin/login"`); `POST /admin/login` → 303 на `https://localhost/admin/`; с cookie `/admin/`, `/admin/services`, `/admin/logs`, `/admin/backups` → 200; `/admin/_nicegui/...` → 200, корневой `/_nicegui/...` → 404; WebSocket upgrade `/admin/_nicegui_ws/socket.io/...` → 101; polling → 200; анонимный Socket.IO → 401.
- Визуальный осмотр: форма входа и главная страница отрисованы в headless Chrome (карточки, таблица сервисов). На скриншоте в headless был баннер «Connection lost» — артефакт virtual-time; через Caddy WebSocket upgrade 101 и polling 200 проверены отдельно.
- `manifest/name-mismatch` исчез; логи после рестарта без ошибок. При первом старте после переименования — один WARNING `config sync: service=platform-master отсутствует в FS-каталоге — удаляется из проекции` (миграция старой SQL-проекции), далее чисто.
- Health placeholder не утекает: ошибка core `Cannot connect to host localhost:443 ...` (на стенде `PLATFORM_DOMAIN=localhost`; ожидаемо, не `${...}`).
- `watchfiles`: 0 строк за 2 минуты при активных записях support.
- CLI: `service list` → 5 сервисов (master, support, test-*), core-каталоги без `service.yml` отфильтрованы; `master_url` из `.ops-config.local.yml` работает (`info`: master доступен при `PLATFORM_SSL_VERIFY=false`); Docker в `info` читается через fallback (20.10.24).
- Kopia staging на `5d4a2ae`: `smoke`, `fresh-db`, `existing-db`, `scheduled` — PASS.
- Support-интеграция после рестарта: `help.openedu.urfu.ru/` 200, `vk/health` 200, `max/health` 503 `not_configured`, `examurfu/tickets {}` 400, внешний `internal/zammad-outbound` 404, `help.urfu.online/` 200.

### Остаточные находки (не блокеры прода; передано ответственному за ревью)

1. **UI показывает сырой placeholder**: в колонке «Маршруты» Platform Master отображается `📁 ${PLATFORM_DOMAIN:-localhost}/admin` вместо `https://localhost/admin` (env-резолв добавлен в HealthChecker, но не в UI-представление routing). Воспроизводится в HTML таблицы (`&#36;{PLATFORM_DOMAIN:-localhost}/admin`).
2. **CLI `status` на Docker CLI 20.10.24**: fallback `docker ps -a --format "{{json .}}"` на стенде занимает 20–31 сек (обычный `docker ps -a` — 0.05 сек), deadline CLI 10 сек истёк → `Docker недоступен`, health «дедлайн исчерпан», 0 из 5; `info` (fallback version) и `service list` работают. На проде Docker 29.8.2 (`--format json`) проблемы нет; если fallback для старого CLI нужен — заменить команду ps; мелочь: `InsecureRequestWarning` при `PLATFORM_SSL_VERIFY=false`.
3. LOW: `platform2 status` дергает `/api/health/snapshot` (заглушка, эндпоинта нет) → в логе master WARNING `nicegui: http://localhost/api/health/snapshot not found`; CLI обрабатывает как unavailable.
4. LOW (pre-existing): при рестарте master `shutdown step health_checker.close failed: 'coroutine' object is not callable`.
5. UI-статусы сервисов `unknown`, карточки «Запущено 0 / Остановлено 0» — контейнеры без label `platform.service` (известный S-14 backlog, вне текущего набора).
