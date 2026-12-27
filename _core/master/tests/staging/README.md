# Staging-харнесс бэкапов с живой Kopia (T0.2/T2.8)

Приёмка Фазы 2 на живом Kopia: поднимает реальный Kopia server 0.23.1 (TLS) +
repository, текущий Master на `platform_network`, фикстурный сервис с
`backup.enabled: true` и сценарии БД (fresh / existing) и scheduled path.
Результаты фактических прогонов — в [`ACCEPTANCE.md`](ACCEPTANCE.md).

## Состав

| Файл | Назначение |
|---|---|
| `docker-compose.staging.yml` | `kopia` (TLS server + repository volume + client config), `master` (сборка `_core/master`, `/services`, `/backups`, Kopia env, `master.db`, docker.sock для export логов), `staging-sample` (контейнер-источник логов с label `platform.service=staging-sample`), сеть `platform_network` |
| `../../../kopia/entrypoint.sh` (общий prod-скрипт) | entrypoint Kopia: repository create/connect, self-signed TLS cert, repository user `admin@master` + ACL, `kopia server start` с TLS, генерация client config `/app/config/client.config` для Master |
| `fixtures/services/public/staging-sample/` | фикстура сервиса: `visibility: public`, `routing`, `backup.enabled: true`, `schedule: "0 2 * * *"`, `retention_days: 14` + файлы для непустого снапшота |
| `fixtures/seed_existing_db.py` | seed existing-DB fixture (устаревший сервис/BackupConfig + исторический `backup_records`) |
| `fixtures/e2e_cycle.py` | fresh/existing цикл внутри Master: API create/list/restore/delete, retention через фасад, export логов, проверки Kopia/ФС/БД |
| `fixtures/scheduled_acceptance.py` | seed старых снапшотов, state для polling, controlled-time driver scheduled path |
| `run_e2e.py` | исполняемый сценарий: `smoke`, `fresh-db`, `existing-db`, `scheduled`, `down` |
| `.env.example` | шаблон env (без секретов) |

## Переменные окружения (`STAGING_*`)

`run_e2e.py` автоматически читает `.env` из этой директории (значения процессов
имеют приоритет), `docker compose` — тоже при запуске из этой директории.

| Переменная | Дефолт | Назначение |
|---|---|---|
| `STAGING_KOPIA_USER` | `admin` | Пользователь Kopia (UI basic auth, control API и repository user `admin@master`) |
| `STAGING_KOPIA_SERVER_PASSWORD` | **обязательна** | Пароль Kopia server/control API и repository user; не коммитится |
| `STAGING_KOPIA_REPOSITORY_PASSWORD` | **обязательна** | Пароль Kopia repository; не коммитится |
| `STAGING_KOPIA_REPOSITORY` | `filesystem:/repository` | `KOPIA_REPOSITORY` для Master (инфо/валидация BackupConfig) |
| `STAGING_KOPIA_IMAGE` | `kopia/kopia:0.23.1` | Образ Kopia |
| `STAGING_KOPIA_REPOSITORY_VOLUME` | `platform-staging-kopia-repository` | Том repository |
| `STAGING_KOPIA_CONFIG_VOLUME` | `platform-staging-kopia-config` | Том с TLS cert/key и `client.config` |
| `STAGING_MASTER_IMAGE` | `platform-master-staging:local` | Тег собираемого образа Master |
| `STAGING_MASTER_SECRET_KEY` | пусто | `SECRET_KEY` Master (в `staging` допустим пустой) |
| `STAGING_MASTER_DB_VOLUME` | `platform-staging-master-db` | Том с `master.db` (режимы подставляют свой) |
| `STAGING_SERVICES_DIR` | `./fixtures/services` | Writable-каталог сервисов; `run_e2e` подставляет временную копию фикстуры |
| `STAGING_BACKUP_SCHEDULER_POLL_INTERVAL_S` | `60` | Poll interval планировщика; `scheduled` выставляет `2` |
| `STAGING_WAIT_TIMEOUT_S` | `180` | Таймаут ожидания `/readyz` |

Секреты задаются только через env/`.env`; `.env` в `.gitignore`. Пароли не
передаются в argv приложения и не выводятся харнессом.

Важно (Kopia 0.23): repository API (gRPC) работает только по TLS, а
snapshot-команды CLI используют client config. Entrypoint Kopia генерирует
TLS-сертификат и `client.config` в общем томе; Master монтирует его read-only в
`/kopia-client` и получает `KOPIA_CONFIG_PATH=/kopia-client/client.config`.
Скрипты/`KopiaCliGateway` работают через этот config и `KOPIA_PASSWORD` в env.

## Быстрый старт

```bash
cd _core/master/tests/staging
cp .env.example .env
# заполнить STAGING_KOPIA_SERVER_PASSWORD и STAGING_KOPIA_REPOSITORY_PASSWORD

python run_e2e.py smoke         # стек + /readyz + kopia server status (TLS)
python run_e2e.py fresh-db      # свежий master.db: полный цикл create→...→export
python run_e2e.py existing-db   # existing-DB fixture: backfill FS wins + цикл
python run_e2e.py scheduled     # live scheduler (частый cron) + controlled driver
```

Полезные флаги режимов: `--keep` (оставить стек/тома и временный каталог
сервисов для разбора), `--no-build` (не пересобирать Master), `--timeout N`
(таймаут ожидания `/readyz`/сценария).

Каждый режим перед стартом очищает staging-тома, а в `finally` (если не
`--keep`) выполняет teardown (`down -v --remove-orphans` + удаление
`platform-staging-*` томов) и удаляет временную копию сервисов. Поэтому
харнесс destructive только для staging-данных; `fixtures/services` в
репозитории не изменяется (restore идёт в writable-копию/отдельный target).

Проверка compose-файла без запуска:

```bash
STAGING_KOPIA_SERVER_PASSWORD=dummy STAGING_KOPIA_REPOSITORY_PASSWORD=dummy \
  docker compose -f docker-compose.staging.yml config
```

## Сценарии

### Fresh DB

- Том `platform-staging-master-db-fresh` создаётся заново; Master создаёт схему
  и синхронизирует FS-каталог на старте.
- `fixtures/e2e_cycle.py` (внутри Master, API с Bearer) выполняет:
  create → list → restore (целевой каталог под `/services`, проверка
  содержимого файлов) → delete (Kopia delete + `BackupRecord.status=deleted`)
  → retention (через `BackupOperations` с реальным gateway/аудитом: старые
  снапшоты 15/20 дней удалены, самый свежий сохранён) → export логов
  (непустой ответ API).
- Дополнительно проверяются: непустой снапшот в Kopia (`rootEntry.summ`),
  `BackupRecord.retention_days=14`, аудит фасада.

### Existing DB fixture

- Схема создаётся, затем `fixtures/seed_existing_db.py` добавляет устаревший
  сервис `staging-stale`, устаревшую `BackupConfig` (`retention=1` для
  `staging-sample`) и исторический `backup_records` (`kStagingExistingRecord0001`).
- После старта проверяется: `staging-stale` удалён проекцией, `staging-sample`
  получил FS-значения (`enabled=true`, `schedule=0 2 * * *`, `retention=14`),
  исторический `backup_records` сохранён; затем тот же полный цикл.

### Scheduled

- Фикстура копируется с `service.local.yml` (`backup.schedule: "* * * * *"`),
  poll interval планировщика `2s`; в БД/ Kopia предварительно создаются старые
  снапшоты (20 и 15 дней).
- Проверяется live-планировщик: scheduled create + retention с
  `principal=scheduler`, `retention_days=14`, удаление старых снапшотов, аудит
  `master.audit` (backup.create/backup.retention), отсутствие дублей на
  повторных тиках, отсутствие catch-up после остановки Master через
  cron-границу.
- Затем `fixtures/scheduled_acceptance.py driver` с управляемой инъекцией времени
  проверяет: `principal=scheduler`, `lock_timeout_s=0` (занятый lock →
  `skipped_lock_busy` без ожидания, аудит conflict), `retention_days` из
  манифеста, дедупликацию повторного тика, catch-up/restart политику,
  исключение disabled/invalid cron/удалённого сервиса.

## Где смотреть логи

```bash
cd _core/master/tests/staging
docker compose -f docker-compose.staging.yml logs -f master kopia
docker compose -f docker-compose.staging.yml logs --tail=100 master
```

Master на `platform_network` ходит в Kopia по `https://kopia:51515`; фикстура
смонтирована в `/services` (копия), `master.db` лежит в томе `/data`.

## Teardown

`python run_e2e.py smoke`/`fresh-db`/`existing-db`/`scheduled` выполняют teardown
в `finally` (если не передан `--keep`). Явный teardown:
`python run_e2e.py down`.
