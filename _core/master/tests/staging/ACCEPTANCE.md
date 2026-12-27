# Staging acceptance — живая Kopia (T2.8 / финальный re-run T4.2)

**Дата прогона:** 2026-12-27 (UTC ~18:51–18:56), код после исправлений B1–B5.
**Задача:** T2.8 (ADR-006 §8 staging acceptance: fresh/existing DB + scheduled) +
повторный прогон T4.2 на финальном коде.
**Секреты:** в документ не включены; пароли задавались только через `.env`
(gitignored) / env контейнеров.

## Окружение

| Компонент | Значение |
|---|---|
| Docker Engine | 27.1.1 |
| Docker Compose | v2.29.1 |
| Kopia | `kopia/kopia:0.23.1` (TLS server + client config) |
| Master | образ `platform-master-staging:local`, sha256 `71d4ddacda3f95a7fcd82a74097b5bc3c3f90a3848d649457a11843b900c1206` (пересобран после B1–B5) |
| Сеть | `platform_network` (compose `platform-staging`) |
| Фикстура сервиса | `fixtures/services/public/staging-sample` (`backup.enabled: true`, `retention_days: 14`) |

Харнесс: `run_e2e.py` + `docker-compose.staging.yml` + `fixtures/e2e_cycle.py`
+ `fixtures/scheduled_acceptance.py`. Kopia server поднят по TLS с
repository user `admin@master` и client config, смонтированным в Master
(`KOPIA_CONFIG_PATH=/kopia-client/client.config`). Staging использует тот же
общий `_core/kopia/entrypoint.sh`, что и production (TLS, repository user/ACL,
генерация `client.config`); prod `_core/kopia/docker-compose.yml` и
`_core/master/docker-compose.yml` после B5 переведены на этот же
entrypoint/client-config (см. раздел ниже).

## Команды прогона

```bash
cd _core/master/tests/staging
python run_e2e.py smoke --no-build
python run_e2e.py fresh-db --no-build
python run_e2e.py existing-db --no-build
python run_e2e.py scheduled --no-build
```

## Результаты

### smoke — PASS

- `/readyz` → 200 (`database=ok`, `discovery=ok`, `caddy=ok`, `config_sync=ok`).
- `kopia server status` (HTTPS + cert fingerprint) → rc=0.
- Teardown выполнен, staging-тома удалены.

### fresh-db — PASS

- Startup sync каталога: `services`/`backup_configs` для `staging-sample`
  заполнены из FS (`retention=14`, `enabled=true`).
- create через `POST /api/backups/staging-sample/backup` (Bearer):
  snapshot `168c7e66763a20be9db98af549886a96`, в Kopia
  `rootEntry.summ: files=3, size=892` (снапшот непустой).
- list (`GET /api/backups/staging-sample`): запись `status=created`,
  `retention_days=14`; `backup_records.status=created`, `retention_days=14`.
- restore (`POST .../restore/{id}`): файлы реально возвращены — содержимое
  `data/records.json` и `service.yml` совпало с исходной фикстурой.
- delete (`DELETE /api/backups/snapshot/{id}`): снапшот удалён из Kopia,
  `BackupRecord.status=deleted`, API list его больше не показывает, повторный
  restore → 409.
- retention (фасад `BackupOperations.retention`, реальный gateway, аудит):
  удалены старые снапшоты `c8e521e0bed169dcdb739b8a052b9f3b`,
  `61be0af4366d5efbb31fc128b51143af`; сохранён самый свежий
  `dd01045d00b7c2d33a3d4360d6eecec4`; old `BackupRecord` → `deleted`,
  fresh — `created/14`; аудит `backup.retention` с principal записан.
- export (`GET /api/logs/service/staging-sample/export`): непустой ответ
  (182 байта, содержит логи `staging-sample`).
- `ALL CHECKS PASSED`; teardown выполнен.

### existing-db — PASS

- Seed existing-DB fixture применён до старта Master.
- После startup sync: `staging-stale` удалён из проекции; `staging-sample`
  перезаписан FS-значениями (`enabled=true`, `schedule=0 2 * * *`,
  `retention=14`); исторический `backup_records` (`kStagingExistingRecord0001`)
  сохранён (FS wins).
- Полный цикл create → list → restore → delete → retention → export прошёл:
  snapshot `eb22b6458b617ccf38b48a0befdf010f` (непустой: `files=3, size=892`);
  restore вернул файлы; delete → `status=deleted` + удаление из Kopia;
  retention удалил старые `f51d66f2ea48016a07608a8e46b88472`,
  `937cfe8968aaf1699998313160b4f8a3` и сохранил свежий
  `01b9e6e410d9d8e70c8e606111e43241`; export — 182 байта.
- После цикла исторический `backup_records` по-прежнему на месте.
- `ALL CHECKS PASSED`; teardown выполнен.

### scheduled — PASS

- Стек запущен с `service.local.yml` (`backup.schedule: "* * * * *"`),
  poll interval планировщика `2s`; перед ожиданием созданы старые Kopia
  снапшоты 20 и 15 дней (`82decae20b92d68d750dda8636f9fc52`,
  `f2c43ed46823494bc7a2ce09594dbad3`) и `BackupRecord` для них.
- Live-планировщик: scheduled create `178b205e7f44b3db75227697a68e0717`
  (непустой: `files=4, size=924`, `retention_days=14`), scheduled retention
  удалил оба старых снапшота и перевёл их `BackupRecord` в `deleted`.
- Аудит `master.audit`: 2 события с principal `scheduler`
  (`backup.create` ok, `backup.retention` ok, object_id/service заполнены).
- Повторные тики в том же окне: дублей `BackupRecord`/снапшотов нет.
- Рестарт: Master остановлен на пересечении cron-границы и запущен снова —
  catch-up отсутствует (число записей не изменилось).
- Controlled-time driver (`fixtures/scheduled_acceptance.py driver`,
  управляемая инъекция `now`):
  - `principal=scheduler`, `lock_timeout_s=0.0`, `dry_run=False` в вызовах
    `create`/`retention`;
  - занятый lock → `skipped_lock_busy` за `0.0094s` (без ожидания), аудит
    `backup.create` outcome `conflict`;
  - успешный тик: `retention_days=14` из манифеста, запись
    `BackupRecord(status=created, retention_days=14)`, снапшот
    `cf58608c2e8725f0f0d7cfb6f0847363` непустой, аудит `backup.create`/`backup.retention` ok;
  - повторный тик (тот же момент и тот же cron-fire) — вызовов/дублей нет;
  - новый runner после «рестарта» с пропущенными срабатываниями — catch-up
    отсутствует;
  - disabled-сервис не планируется; сервис с невалидным cron отсутствует в
    каталоге/плане; удалённый из FS сервис удаляется из плана/состояния.
- `scheduled OK`; teardown выполнен.

## Найденные и исправленные дефекты приёмки (T2.8, сохраняются после B1–B5)

1. **Kopia 0.23 repository API не работает по HTTP/insecure:** gRPC-клиент
   требует TLS, а `kopia server start --insecure` не годится для
   `snapshot create/list/delete/restore`. Entrypoint переведён на TLS
   (self-signed cert + fingerprint), repository user `admin@master` + ACL FULL
   и генерацию client config; в `KopiaConnectionConfig`/env builder добавлены
   `KOPIA_CONFIG_PATH` и `KOPIA_PASSWORD` (env-only).
2. **Скрипты использовали несуществующие/неподдерживаемые контракты Kopia:**
   `kopia server status --username`, `snapshot create --host` и разбор
   `rootEntry.manifestID`. Исправлено: проверка `kopia repository status`,
   `--override-source=<user>@<service>:<source>`, разбор поля `id` (manifest ID
   hex) с legacy-fallback; снапшот создаётся из `$STAGING_DIR/fs`, чтобы
   restore возвращал файлы сервиса непосредственно в каталог цели.
3. **Gateway list/delete передавали неподдерживаемые флаги:** `--address`,
   `--username` у `snapshot delete/list` и `--host` у `snapshot list`. Исправлено
   на подключение через client config/KOPIA_PASSWORD, `snapshot list --all
   --json` с локальной фильтрацией по `source.host == service`,
   `stats.totalSize`; теги форматируются как `key:value`.
4. **Реальный snapshot/manifest ID Kopia — 32 hex-символа, а не `k...`:**
   валидация snapshot_id (gateway, API validators, фасад, скрипты) расширена
   на оба формата (manifest ID 32 hex + legacy `k[alphanumeric]`); обновлены
   contract-тесты/fake `kopia` под реальный ответ Kopia 0.23.
5. **Аудит `master.audit` терялся в runtime:** uvicorn настраивает только свои
   логгеры, root-logger без handler'а отбрасывал INFO. В `startup_tasks`
   добавлен `logging.basicConfig(level=INFO, ...)`; audit-события видны в логах
   контейнера.
6. **Staging-обвязка:** фикстура монтировалась read-only (restore невозможен) —
   `run_e2e` создаёт временную writable-копию и отдельный target под
   `/services/.staging-restore-*`; для export логов добавлен контейнер
   `staging-sample` с label `platform.service=staging-sample` и docker.sock;
   healthcheck Kopia и smoke обновлены на HTTPS+fingerprint.

## Проверки на финальном коде (после B1–B5)

- `pytest tests/unit -W error::RuntimeWarning`: 649 passed, 5 failed — ровно
  pre-existing baseline (`.github/ci/master-test-baseline.txt`: 4 ×
  `test_apprise_notifier`, `test_service_endpoints.py::TestSharedModelTests::test_backup_response_model_shared`);
  новых падений нет, baseline не расширялся и не изменялся.
- `pytest tests/contract`: 19 passed.
- `pytest tests/unit/test_manifest_parity.py`: 3 passed.
- `pytest tests/integration`: 30 тестов в 5 файлах.
- CLI: 1213 passed, coverage 88.48% при gate 60%.

## Ограничения / следующий шаг (T4.2)

- Production и staging используют общий `_core/kopia/entrypoint.sh`:
  TLS на Kopia server, repository user/ACL и client config в общем каталоге
  `config`, монтируемом в Master read-only с `KOPIA_CONFIG_PATH`. Prod
  `_core/kopia/docker-compose.yml` и `_core/master/docker-compose.yml`
  переведены на этот entrypoint после B5; устаревшее утверждение «production-
  скрипты не менялись» больше не актуально.
- Caddy в staging-стеке не поднимается (вне scope бэкапов); предупреждения
  Master о недоступности Caddy API/reload в логах staging безвредны.
