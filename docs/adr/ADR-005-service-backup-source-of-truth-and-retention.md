# ADR-005: Источник истины service/backup-конфигурации — FS-манифест, SQL-проекция и семантика retention

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: [ADR-004](ADR-004-master-access-boundary.md),
  [ADR-006](ADR-006-kopia-integration-boundary.md),
  [ADR-008](ADR-008-manifest-routing-contract.md)
- **Findings**: H3 (часть 1 — fresh DB/конфиг), H4 (семантика policy), M13, X8
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

Декларативная конфигурация сервиса и бэкапа существует в двух местах:

- **ФС**: `services/{public,internal}/<name>/service.yml` (+
  `service.local.yml` deep-merge) и `_core/<name>/service.yml`; читает
  `ServiceDiscovery` (`_core/master/app/services/discovery.py`), на его основе
  работают Caddy-генерация, health, UI-списки.
- **SQLite**: таблицы `services`, `routing_configs`, `health_configs`,
  `backup_configs` (`_core/master/app/models/service.py`,
  `backup_models.py`); их читает `KopiaBackupManager` (`Service`/`BackupConfig`,
  `kopia_backup_manager.py:77-85`) и планировщик (`app/core/events.py`).

`ServiceDiscovery.sync_with_database()` (`discovery.py:394-439`) существует, но
**не вызывается нигде** и не синхронизирует `backup_config`/routing/health. На
fresh DB таблица `services` пуста → `run_backup` падает «Service not found»
даже при валидном `service.yml` (H3.1). Есть и обратная ситуация: SQL может
содержать устаревшие/ручные строки, расходящиеся с ФС.

Отдельная проблема retention (M13):

- `BackupConfig.retention_days` (`backup_models.py:19`) используется runtime:
  планировщик передаёт его в `enforce_retention` (`events.py`), значение
  сохраняется в `BackupRecord.retention_days`, показывается в UI как «Хранение
  N дн.»;
- `BackupConfig.kopia_policy` (`backup_models.py:22-29`) объявлен в модели и
  документации (`docs/user-guide/backup.md:63-70,213-228`), но **не имеет
  runtime-потребителя**; документация утверждает, что фактическое хранение
  управляется `kopia_policy`, что противоречит коду;
- `BackupRecord` (`app/models/backup.py:64-76`) — операционная история
  снапшотов (snapshot_id, статус, размер, retention_days на момент создания).

SQLite используется без миграций (схема создаётся при старте), поэтому переход
к FS-источнику истины обязан включать backfill/согласование существующего
`master.db` (X8).

## Решение

### 1. Владелец данных (контракт владения)

| Данные | Владелец (authority) | Хранение/использование |
|---|---|---|
| `Service` (name, display_name, version, description, type, visibility, tags) | FS-манифест (`service.yml` + `service.local.yml`) + раскладка каталога | SQL-проекция для запросов/UI/API |
| `RoutingConfig` (routing-записи) | FS-манифест | SQL-проекция |
| `HealthConfig` (health.*) | FS-манифест | SQL-проекция |
| `BackupConfig` (enabled, schedule, retention_days, paths, databases, storage_*) | FS-манифест | SQL-проекция |
| `BackupRecord` (snapshot_id, status, created_at, size_bytes, retention_days) | Master (операционная история) | SQL, не перезаписывается синхронизацией конфигурации |
| Статус/состояние выполнения | runtime Master | не является декларативной конфигурацией |

Правило: **декларативную конфигурацию нельзя изменить через API/UI/SQL** — она
меняется только правкой `service.yml`/`service.local.yml`. `BackupRecord`
остаётся операционной историей: не удаляется при удалении сервиса из каталога и
не пересоздаётся при синхронизации конфигурации.

### 2. `ServiceConfigCatalog` и идемпотентная синхронизация

Вводится прикладной компонент `ServiceConfigCatalog`
(`app/services/config_catalog.py`) и порт/репозиторий `ConfigProjection`:

- `catalog.list_services()`, `catalog.get_service(name)` — чтение
  декларативной конфигурации (из проекции, обновлённой синхронизацией);
- `catalog.sync(manifests) -> SyncReport(created, updated, deleted, unchanged)` —
  идемпотентный upsert проекции.

Синхронизация выполняется:

1. **на startup** — после `discovery.scan_all()` и до старта фоновых задач
   (`backup_schedule_loop`, `health_check_loop`, watcher) и до приёма запросов;
2. **на rescan/watch** — после каждого `scan_all()` (watchdog/watchfiles),
   синхронно с перегенерацией Caddy; изменения debounce'ятся;
3. **на явный rescan** (существующий/будущий API/CLI-триггер).

Семантика `sync()`:

- одна транзакция: upsert по `Service.name`; для каждого сервиса дочерние
  записи (`RoutingConfig`, `HealthConfig`, `BackupConfig`) заменяются целиком
  (delete+insert или полная перезапись полей) — без частичных «полустарых»
  строк;
- сервисы, отсутствующие в FS-каталоге, удаляются из проекции
  (`services` и дочерние таблицы); `backup_records` сохраняются;
- повторный вызов с теми же манифестами не меняет строк (`unchanged`);
- ошибка синхронизации логируется, не приводит к удалению прежней проекции
  (транзакция откатывается) и отражается в readiness/логах; операции бэкапа
  для отсутствующего в каталоге сервиса завершаются типизированной ошибкой
  «сервис не найден», а не создают строку «на лету».

### 3. Backfill существующего `master.db` (X8)

На старте выполняется та же идемпотентная синхронизация (reconciliation):

- все FS-манифесты upsert'ятся в проекцию — fresh DB автоматически получает
  `Service`/`BackupConfig` (закрывает H3.1);
- существующие строки, конфликтующие с манифестом, перезаписываются значениями
  из FS (FS побеждает), с warning в лог;
- строки проекции без соответствующего каталога в FS удаляются с warning;
- `backup_records` и legacy-таблицы (`backups`, `backup_schedules`,
  `restore_jobs`) не трогаются;
- Alembic/ручные миграции в этом релизе не вводятся: схема создаётся при
  старте, backfill — данные, а не структура. Тесты: fresh DB; существующая DB
  с устаревшей строкой `Service`/`BackupConfig`; существующая DB с сервисом,
  удалённым с ФС.

### 4. Семантика `retention_days` и судьба `kopia_policy`

**Продуктовое решение (зафиксировано):**

- Единственный источник политики хранения — `backup.retention_days`
  (целое, `1..3650` дней). Его семантика: «снапшоты сервиса старше
  `now - retention_days` подлежат удалению; всегда сохраняется минимум один
  самый свежий снапшот». Значение фиксируется в `BackupRecord.retention_days`
  на момент создания записи (историческая метка) и используется планировщиком
  и ручным применением retention.
- `backup.kopia_policy` — **deprecated и игнорируется**:
  - поле удаляется из канонической схемы и пользовательской документации
    (`docs/user-guide/backup.md`, `docs/reference/service-yml.md`);
  - при наличии в `service.yml` принимается без ошибки (совместимость
    существующих манифестов) с warning
    `backup.kopia_policy is deprecated and ignored`;
  - runtime его не читает и не передаёт в Kopia; реализация prune — в
    ADR-006 (`apply_retention` через поддерживаемые операции Kopia).
- Legacy-ключ `retention` (переименование в `retention_days`) продолжает
  приниматься миграцией discovery с warning; канонический ключ —
  `retention_days`.
- Ручное применение retention из UI использует введённое значение только для
  текущего запуска и **не меняет** `service.yml`/`BackupConfig` (декларативная
  конфигурация меняется только через манифест).

### 5. Чтение конфигурации Master-рантаймом

`BackupOperations` (ADR-006), планировщик, UI и API читают декларативную
конфигурацию через `ServiceConfigCatalog` (или репозиторий, возвращающий её
проекцию), а не через произвольные SQL-запросы к `Service`/`BackupConfig`.
SQLAlchemy-модели остаются деталью реализации `ConfigProjection` в этом
релизе; полный отказ от SQL — редизайн вне scope.

## Альтернативы

1. **Убрать SQL-зависимость менеджера и хранить только ФС + operational
   журнал (без проекции).** Отклонено в рамках релиза: затрагивает API-схемы
   `Service`/`BackupConfig`, UI-списки и существующие запросы; риск/дифф
   несоизмеримо больше, чем bounded-синхронизация, при том же результате для
   P0.
2. **SQL — источник истины, а `service.yml` импортируется/сохраняется в SQL.**
   Отклонено: ломает fresh-DB сценарий и самодостаточность манифестов как
   deploy-артефакта; два writer'а конфигурации без владельца.
3. **Оставить две модели retention: `kopia_policy` — фактическая политика
   (keep-daily/weekly/…), `retention_days` — только UI-метка.** Отклонено:
   противоречит runtime/планировщику/UX, создаёт два несогласованных
   «дня/количества» и не даёт однозначной семантики prune; M13 остаётся.
4. **Удалить `kopia_policy` из парсера с ошибкой манифеста.** Отклонено:
   сломает существующие манифесты, где поле уже присутствует; достаточно
   warning + deprecated.

## Последствия

**Положительные**: один владелец декларативной конфигурации — ФС; fresh DB и
существующая установка работают после startup-синхронизации; H3.1 и M13
закрываются одним решением; retention имеет одну понятную семантику и
реализуется в gateway.

**Отрицательные**: синхронизация добавляет запись в SQL при каждом рескнере
(объём мал, но требуется тест идемпотентности); runtime-правки через
UI/API/SQL перестают (или перестают быть) способом изменить конфигурацию;
предупреждения о backed-in manifest drift; backfill удаляет устаревшие
проекционные строки — нужен аккуратный warning/аудит в логе.

**Нейтральные**: `BackupRecord` теперь не удаляется навсегда при delete, а
помечается статусом `deleted` (история сохраняется, см. ADR-006); `kopia_policy`
ещё принимается на входе, но не влияет на поведение.

## Границы

**Минимальный bounded-фикс этого релиза:**

- `ServiceConfigCatalog` + идемпотентный `sync()` с транзакционным upsert
  `Service`/`RoutingConfig`/`HealthConfig`/`BackupConfig`;
- запуск синхронизации на startup, после каждого `scan_all()`/watch и по
  rescan;
- backfill/reconciliation существующего `master.db` на старте (FS wins,
  backup_records сохраняются);
- `retention_days` как единственная семантика retention; `kopia_policy` —
  deprecated/ignored + правка документации;
- чтение декларативной конфигурации операциями через каталог/репозиторий;
- тесты: fresh DB, существующая DB (backfill), повторный sync, watch-trigger,
  удаление сервиса, warning `kopia_policy`.

**Редизайн вне scope:**

- полный отказ от SQLite/SQLAlchemy для декларативного конфига;
- Alembic-миграции и версионированная история конфигурации;
- редактирование `service.yml` через UI/API (writer с блокировками) и
  hot-reload-протокол редактирования;
- multi-tenant/пользовательские конфигурации, policy-engine для квот.

## Ссылки

- Findings: H3 (часть 1), H4 (retention), M13, X8; сводный отчёт §2, §3, §5.2.
- Код: `_core/master/app/services/discovery.py:188,311-313,394-439`,
  `_core/master/app/services/kopia_backup_manager.py:77-85`,
  `_core/master/app/services/backup_models.py:14-29`,
  `_core/master/app/models/service.py:67-76`,
  `_core/master/app/models/backup.py:64-76`,
  `_core/master/app/core/events.py:104-191`,
  `docs/user-guide/backup.md:63-70,213-228`.
