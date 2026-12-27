# Бэкапы и восстановление

> ⚠️ **Статус реализации**
>
> **✅ Работает:**
> - Бэкапы файлов и баз данных через Kopia с дедупликацией и шифрованием
> - Автоматическое создание бэкапов по расписанию (cron)
> - Ручное создание бэкапов через веб-интерфейс и API
> - Восстановление из бэкапов через веб-интерфейс и API
> - Уведомления о статусе через ntfy.sh/Apprise (Telegram, Email, Slack и др.)
> - Единая семантика хранения — `backup.retention_days` (`1..3650` дней)
> - Поддержка локального хранилища (filesystem) и S3/SFTP
>
> **❌ Не реализовано:**
> - Миграция старых бэкапов из Restic (чистый старт с Kopia)
> - Автоматическое восстановление при сбое сервиса
>
> **Примечание:** Все бэкапы хранятся в центральном Kopia-репозитории с шифрованием. Локальные копии в `backups/` больше не создаются.

## Общее описание

Система резервного копирования в платформе предоставляет автоматизированный и централизованный подход к созданию и управлению бэкапами сервисов с использованием **Kopia** — современного инструмента для резервного копирования с дедупликацией, шифрованием и поддержкой множества бэкендов. Основные возможности системы:

- Автоматическое создание бэкапов по расписанию (cron)
- Ручное создание бэкапов через веб-интерфейс и API
- Поддержка бэкапов файлов и баз данных (PostgreSQL, MySQL)
- Интеграция с Kopia для надежного хранения бэкапов
- Единое управление сроком хранения по `backup.retention_days`
- Уведомления о статусе бэкапов через ntfy.sh/Apprise (поддерживаются Telegram, Email, Slack, Discord и др.)
- Поддержка локального хранилища (filesystem), S3, SFTP и других бэкендов Kopia

**Источник истины — FS-манифест.** Декларативная конфигурация сервисов и бэкапов
хранится только в `service.yml` (+ `service.local.yml`). SQL-таблицы
`services`/`routing_configs`/`health_configs`/`backup_configs` — производная
проекция: Master синхронизирует её из FS на старте, при изменении файлов
(watch) и явном rescan; расходящиеся строки перезаписываются значениями из FS,
сервисы, удалённые с FS, удаляются из проекции. Операционная история бэкапов
(`backup_records`) синхронизацией не затрагивается и сохраняется при удалении
сервиса из каталога. Декларативную конфигурацию нельзя изменить через UI/API —
только правкой манифеста.

!!! warning "Deprecated"
    **Устаревшая информация:** В предыдущих версиях платформы использовались Restic для хранения бэкапов и Telegram для уведомлений. Начиная с версии 2.0, система перешла на Kopia и ntfy.sh/Apprise. Старые бэкапы в формате Restic не мигрируются автоматически — требуется ручной экспорт при необходимости.

## 2. Конфигурация бэкапов в манифесте service.yml

Конфигурация бэкапов определяется в файле `service.yml` каждого сервиса в разделе `backup`. Пример конфигурации:

```yaml
backup:
  enabled: true
  schedule: "0 2 * * *"        # Ежедневно в 02:00
  retention_days: 30           # Единственная семантика хранения: 1..3650 дней
  paths:
    - ./data
    - ./uploads
  databases:
    - postgresql://localhost/myservice
  storage_type: filesystem      # или "s3", "sftp"
  s3_endpoint: null             # требуется если storage_type=s3
  s3_bucket: null               # требуется если storage_type=s3
```

Параметры конфигурации:

- `enabled` - включение/выключение бэкапов для сервиса
- `schedule` - расписание бэкапов в формате cron (например, `"0 2 * * *"` для ежедневного бэкапа в 02:00)
- `retention_days` - **единственная семантика хранения** (целое `1..3650` дней): снапшоты старше `now_utc - retention_days` удаляются, минимум один самый свежий сохраняется; значение проецируется в `backup_configs.retention` и фиксируется в `BackupRecord.retention_days` на момент создания
- `paths` - список путей к данным, которые нужно бэкапить (относительно корня сервиса)
- `databases` - список баз данных для бэкапа
- `storage_type` - тип хранилища: `filesystem` (локально), `s3`, `sftp` (должен соответствовать настройкам KOPIA_STORAGE_TYPE)
- `s3_endpoint`, `s3_bucket` - обязательны при `storage_type: s3`

!!! warning "Deprecated: `kopia_policy`"
    Поле `backup.kopia_policy` устарело и **игнорируется**: при наличии в
    `service.yml` оно принимается без ошибки (совместимость существующих
    манифестов), но не записывается в SQL-проекцию, не влияет на runtime и не
    передаётся в Kopia; в лог пишется warning
    `backup.kopia_policy is deprecated and ignored`. Удалите его из манифеста
    и используйте `retention_days`.

    Legacy-ключ `backup.retention` (старое имя; канонический ключ —
    `retention_days`) продолжает приниматься с warning и мигрирует в
    `retention_days`.

## 3. Переменные окружения Kopia

Для работы системы бэкапов необходимо настроить следующие переменные окружения в Master Service.
Все Kopia-операции (create/restore/delete/list/retention) получают один и тот же
набор `KOPIA_*` через единый connection-конфиг; пароли передаются только через
env и не попадают в argv/логи/сообщения об ошибках:

```bash
# Обязательные переменные
KOPIA_REPOSITORY_PASSWORD=secure_password_123   # Пароль для шифрования репозитория

# Подключение к Kopia server (KOPIA_HOST/KOPIA_PORT имеют приоритет над KOPIA_SERVER_URL)
KOPIA_HOST=kopia                                # Адрес Kopia-сервера (дефолт: host из KOPIA_SERVER_URL, иначе kopia)
KOPIA_PORT=51515                                # Порт Kopia-сервера (дефолт: port из KOPIA_SERVER_URL, иначе 51515)
KOPIA_USER=admin                                # Пользователь Kopia-сервера
KOPIA_SERVER_PASSWORD=server_password_123       # Пароль Kopia-сервера (fallback: KOPIA_REPOSITORY_PASSWORD)
KOPIA_SERVER_URL=https://kopia:51515            # Legacy/fallback источник host/port
KOPIA_REPOSITORY=/repository                    # Путь к репозиторию Kopia (или s3://...), инфо/диагностика
KOPIA_CONFIG_PATH=/kopia-client/client.config   # Kopia client config (TLS/repository user) для CLI; для Kopia 0.23 обязателен

# Таймауты операций (секунды)
KOPIA_TIMEOUT_CREATE_S=1800
KOPIA_TIMEOUT_RESTORE_S=1800
KOPIA_TIMEOUT_DELETE_S=300
KOPIA_TIMEOUT_RETENTION_S=300                   # Timeout retention (list + delete)
KOPIA_LOCK_TIMEOUT_S=5                          # Ожидание lock UI/API; планировщик ждёт 0

# Планировщик бэкапов (T2.6)
BACKUP_SCHEDULER_POLL_INTERVAL_S=60             # Интервал опроса планировщика (секунды)
BACKUP_SCHEDULER_MAX_CONCURRENCY=2              # Максимум одновременно выполняемых scheduled-сервисов
BACKUP_SCHEDULER_BACKOFF_BASE_S=60              # Базовый backoff цикла при ошибке каталога/цикла
BACKUP_SCHEDULER_BACKOFF_MAX_S=300              # Потолок backoff цикла (секунды)

# Для S3 хранилища
# KOPIA_STORAGE_TYPE=s3
# KOPIA_REPOSITORY=s3://bucket-name/path
# AWS_ACCESS_KEY_ID=your_access_key
# AWS_SECRET_ACCESS_KEY=your_secret_key
# AWS_REGION=us-east-1
# KOPIA_S3_ENDPOINT=https://s3.amazonaws.com

# Для SFTP хранилища
# KOPIA_STORAGE_TYPE=sftp
# KOPIA_REPOSITORY=sftp://user@host:port/path
# KOPIA_SFTP_PASSWORD=password
# KOPIA_SFTP_KEYFILE=/path/to/private_key
```

Эти переменные настраиваются в файле `_core/kopia/.env.example` и копируются в `.env` при развертывании.

В production контейнер `kopia` (`_core/kopia/entrypoint.sh`) автоматически поднимает
TLS-сервер, создаёт repository user `admin@master` с ACL и генерирует client config
в `_core/kopia/config/client.config`; Master монтирует этот каталог read-only как
`/kopia-client` и получает `KOPIA_CONFIG_PATH=/kopia-client/client.config`
(дефолт в `_core/master/docker-compose.yml`). Отдельно задавать `KOPIA_CONFIG_PATH`
в `.env` не требуется.

## 4. Переменные окружения для уведомлений (ntfy.sh/Apprise)

Для отправки уведомлений о статусе бэкапов используются переменные:

```bash
# Использование ntfy.sh (публичный или self-hosted)
NTFY_TOPIC=backups                              # Топик для уведомлений
NTFY_URL=https://ntfy.sh                        # URL ntfy сервера

# Или использование Apprise с поддержкой множества сервисов
APPRISE_URLS="ntfy://backup-bot:password@ntfy.example.com/backups,mailto://user:pass@smtp.example.com/?to=admin@example.com"
```

Уведомления отправляются при следующих событиях:
- `backup.completed` - бэкап успешно создан
- `backup.failed` - ошибка при создании бэкапа
- `restore.completed` - восстановление успешно завершено
- `restore.failed` - ошибка при восстановлении

## 5. Планирование бэкапов (cron schedules)

Планирование бэкапов осуществляется с помощью стандартных cron-выражений из
`backup.schedule` в `service.yml`. **Cron всегда интерпретируется в UTC** —
локальная таймзона Master/сервера не влияет на срабатывания. Платформа
предоставляет несколько стандартных расписаний:

- Ежедневно: `0 2 * * *` (каждый день в 02:00 UTC)
- Еженедельно: `0 2 * * 0` (каждое воскресенье в 02:00 UTC)
- Ежемесячно: `0 2 1 * *` (первого числа каждого месяца в 02:00 UTC)
- Каждые 6 часов: `0 */6 * * *` (в 00:00, 06:00, 12:00, 18:00 UTC)

Вы можете использовать эти стандартные расписания или определить собственные
в конфигурации сервиса.

### Модель due-логики, catch-up и повторы

Планировщик вычисляет срабатывания детерминированно от явного UTC-времени:
`last_fire(now)` — последнее cron-срабатывание `<= now` (точная граница
включена: `02:00:00.000` и `02:00:00.500` для `0 2 * * *` относятся к
`02:00:00` текущего дня). Сервис считается due, если
`last_fire(now) in (last_processed_at, now]`.

Политика пропущенных срабатываний и рестарта:

- **Catch-up не выполняется**: если Master был остановлен/перезапущен или тик
  пропущен, догоняющих бэкапов за пропущенный период нет. При первом
  наблюдении сервиса (старт процесса) и при смене расписания/включении
  baseline `last_processed_at` устанавливается в `now`;
- на сервис выполняется **не более одного запуска на тик**; если в интервале
  было несколько cron-срабатываний, выполняется одно (по последнему
  `last_fire`), после чего `last_processed_at` обновляется;
- состояние расписания (`last_processed_at`, `last_success_at`,
  `last_error_at`, `in_flight`, fingerprint `("cron", expression, "UTC")`) —
  in-process на одну реплику Master; кросс-репликовая координация не
  поддерживается. При удалении сервиса, `backup.enabled=false` или смене
  `schedule` состояние удаляется/сбрасывается;
- `last_success_at` обновляется только после успешного `create`;
  `last_processed_at` — после завершения попытки (успех/ошибка/пропуск
  лока). Неуспешная попытка **не ретраится в цикле опроса**, а повторяется на
  следующем cron-срабатывании.

### Цикл, параллельность и backoff

- Опрос выполняется раз в `BACKUP_SCHEDULER_POLL_INTERVAL_S` (по умолчанию
  60с); due-сервисы запускаются отдельными per-service задачами с
  ограничением `BACKUP_SCHEDULER_MAX_CONCURRENCY` (по умолчанию 2), поэтому
  долгий бэкап одного сервиса не блокирует тик и остальные сервисы; повторный
  тик для уже выполняющегося сервиса пропускается (`skipped_in_flight`);
- ошибка одного сервиса не обрывает обработку остальных; ошибка notifier
  только логируется и не влияет на исход операции;
- backoff применяется только к ошибкам уровня цикла/каталога (например,
  недоступность каталога): один `sleep` в конце итерации, экспонента
  `base=60 → 120 → 240 → 300` (cap, `BACKUP_SCHEDULER_BACKOFF_BASE_S`/
  `BACKUP_SCHEDULER_BACKOFF_MAX_S`); успешный цикл сбрасывает backoff в 0;
  ошибки отдельных сервисов/notifier backoff цикла не запускают;
- при остановке Master отменяются per-service задачи с ограниченным timeout:
  выставляется `cancel_event`, через который `KopiaGateway` завершает
  дочерние процессы Kopia (kill process group), затем задачи дожидаются
  завершения.

### Взаимодействие с фасадом и блокировками

Scheduled path не обращается к `KopiaBackupManager` и SQL-кэшу напрямую:

- конфигурация (`enabled`, `schedule`, `retention_days`) читается только из
  `ServiceConfigCatalog` (FS-манифест → SQL-проекция после startup
  sync/watch); `kopia_policy` не читается;
- операции выполняются через `BackupOperations` с
  `principal="scheduler"` (`user_id="scheduler"`, `username="scheduler"`,
  `auth_provider="internal"`, `roles=("scheduler",)`) и аудитом;
- `create` и `retention` — раздельные вызовы фасада/аудита: провал retention
  не маскирует успех созданного снапшота;
- lock-политика планировщика — `timeout_s=0`: если сервис уже занят ручной
  операцией из UI/API или другим запуском, тик для сервиса пропускается с
  логом/аудитом (`operation_in_progress`), без ожидания; UI/API при
  занятости ждут до `KOPIA_LOCK_TIMEOUT_S`;
- при отсутствии Kopia-конфигурации Master не падает: операция возвращает
  типизированную ошибку `not_configured`, тик логирует пропуск и продолжает
  работу.

## 6. Ручное создание бэкапов через веб-интерфейс

Для создания ручного бэкапа через веб-интерфейс:

1. Перейдите на страницу "Backups" в веб-интерфейсе
2. Выберите сервис из списка
3. Нажмите кнопку "Create Backup"
4. Дождитесь завершения операции (прогресс отображается в реальном времени)

Статус создания бэкапа будет отображаться в уведомлениях интерфейса и отправлен через настроенный канал уведомлений (ntfy/Apprise).

## 7. Ручное создание бэкапов через API

Для создания ручного бэкапа через API, отправьте POST-запрос:

```bash
curl -X POST "https://platform.example.com/api/backups/service/{service_name}/backup" \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason": "manual"}'
```

Ответ содержит идентификатор созданного снапшота Kopia:
```json
{
  "snapshot_id": "k1234567890abcdef",
  "service_name": "my-service",
  "status": "completed",
  "created_at": "2026-04-23T22:10:00Z",
  "size_bytes": 10485760
}
```

## 8. Просмотр списка бэкапов

### Через веб-интерфейс

1. Перейдите на страницу "Backups"
2. Выберите сервис из списка
3. Нажмите "Show Backups" для отображения списка бэкапов

Таблица отображает:
- ID снапшота Kopia
- Дата создания
- Статус (🟢 Успешно, 🟡 В процессе, 🔴 Ошибка)
- Размер
- Действия (Restore, Delete)

### Через API

```bash
curl -X GET "https://platform.example.com/api/backups/service/{service_name}" \
  -H "Authorization: Bearer YOUR_TOKEN"
```

## 9. Восстановление из бэкапа через веб-интерфейс

Для восстановления из бэкапа через веб-интерфейс:

1. Перейдите на страницу "Backups"
2. Выберите сервис и отобразите список бэкапов
3. Нажмите кнопку "Restore" напротив нужного бэкапа
4. Подтвердите операцию восстановления
5. Дождитесь завершения (прогресс отображается в реальном времени)

Внимание: восстановление из бэкапа может повлиять на текущие данные сервиса. Рекомендуется останавливать сервис перед восстановлением.

## 10. Восстановление из бэкапа через API

Для восстановления из бэкапа через API:

```bash
curl -X POST "https://platform.example.com/api/backups/service/{service_name}/restore" \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"snapshot_id": "k1234567890abcdef"}'
```

## 11. Управление политиками хранения бэкапов

Единственная семантика хранения — `backup.retention_days` (`1..3650` дней):

- снапшоты сервиса старше `now_utc - retention_days` подлежат удалению
  (граница строгая: `timestamp < cutoff`, где `cutoff = now_utc - retention_days`);
- всегда сохраняется минимум один самый свежий снапшот сервиса — даже если он
  тоже старше `cutoff`;
- значение из манифеста проецируется в `backup_configs.retention` и
  используется планировщиком/операциями retention;
- `BackupRecord.retention_days` хранит значение на момент создания записи
  (историческая метка) и синхронизацией конфигурации не перезаписывается.

### Как работает retention

Retention применяется через поддерживаемые операции Kopia (`KopiaGateway.apply_retention`):

1. `kopia snapshot list --all --json` — список снапшотов всех host'ов с
   локальной фильтрацией по `source.host == <service>`;
2. вычисляется `cutoff = now_utc - retention_days`;
3. удаляются снапшоты с timestamp строго раньше `cutoff`, кроме самого свежего;
4. каждый выбранный снапшот удаляется через `kopia snapshot delete <id> --delete`.

List и delete используют единый connection env (`KOPIA_HOST`, `KOPIA_PORT`,
`KOPIA_USER`, `KOPIA_SERVER_PASSWORD`, `KOPIA_REPOSITORY_PASSWORD`,
`KOPIA_PASSWORD`, при наличии `KOPIA_CONFIG_PATH` и `KOPIA_REPOSITORY`) и timeout
`KOPIA_TIMEOUT_RETENTION_S`; секреты не передаются в argv и не логируются.

Повторный запуск идемпотентен: уже удалённые/оставшиеся снапшоты не удаляются
повторно, лишние не затрагиваются. При частичном отказе (например, удаление
одного из снапшотов не удалось) остальные выбранные снапшоты всё равно
обрабатываются, а отчёт retention содержит `deleted_ids` (успешно удалённые),
`kept_ids` (сохранённые по правилу — в пределах срока и самый свежий),
`failed_ids` (кандидаты на удаление, удалить которые не удалось) и `cutoff`;
операция получает ошибку `kopia_failed` с этим отчётом. Следующий запуск
повторит удаление оставшихся старых снапшотов.

`backup.kopia_policy` — **deprecated и игнорируется**: принимается без ошибки
с warning `backup.kopia_policy is deprecated and ignored`, не пишется в
SQL-проекцию, не читается runtime и не передаётся в Kopia. Политики
`keep-daily`/`keep-weekly`/`keep-monthly`/`keep-annual` не применяются —
удалите `kopia_policy` из `service.yml`.

Legacy-ключ `backup.retention` принимается с warning как alias
`retention_days`.

Скрипт `_core/backup/scripts/kopia_policy.sh` **deprecated и выведен из
runtime-пути**: Master его не вызывает, возвращаемые им Kopia policy-флаги не
используются для хранения. Файл оставлен только для ручного использования до
подтверждения отсутствия внешних вызовов; фактическое хранение полностью
определяется `retention_days` и описанным выше list/delete.

Для изменения срока хранения:
1. Отредактируйте `retention_days` в `service.yml`
2. Master синхронизирует проекцию на старте, по watch или после rescan
   (перезапуск Master не обязателен при работающем watcher)
3. Новое значение увидят планировщик и ручное применение retention

Ручное применение retention из UI использует введённое значение только для
текущего запуска и не меняет `service.yml`/`BackupConfig`.

## 11.1 Блокировки операций, ошибки и аудит

Все входы (UI, HTTP API, планировщик) идут через единый фасад
`BackupOperations`; конкурентные операции сериализуются in-process локами
`OperationLocks`:

- `create` и `retention` захватывают лок `("service", name)`;
- `restore` и `delete` захватывают лок сервиса и `("snapshot", snapshot_id)`
  в фиксированном порядке `service → snapshot` (дедлоков нет);
- UI/API ждут освобождения до `KOPIA_LOCK_TIMEOUT_S` (по умолчанию 5с);
  если лок занят — возвращается типизированная ошибка
  `operation_in_progress` (HTTP 409 / сообщение в UI) с записью в аудит
  (`outcome=conflict`, `error_code=operation_in_progress`) и логом;
- планировщик использует `timeout_s=0` (`principal="scheduler"`): при
  занятости тик для сервиса пропускается с логом/аудитом, без ожидания;
- локи действуют в пределах одного процесса Master; кросс-репликовая
  координация вне scope.

Инварианты операций:

- `restore` и `delete` работают только по authoritative `BackupRecord` по
  `snapshot_id`; сервис берётся из записи, несовпадение `{svc}` → 409
  `snapshot_service_mismatch` без вызова Kopia; `status="deleted"` → 409
  `snapshot_deleted`;
- `create` проверяет сервис и `backup.enabled` по каталогу, источник — через
  `ServicePathResolver` (непустой каталог с хотя бы одним регулярным файлом);
  запись `BackupRecord(status="created", retention_days=...)` создаётся
  только при успешном ответе Kopia и валидном manifest ID;
- `delete`/`retention` помечают запись `status="deleted"` (soft-delete,
  история сохраняется); `list`/`list_snapshots` такие записи фильтруют;
- значение `retention_days` из UI применяется только к текущему запуску и не
  меняет `service.yml`/`BackupConfig`;
- каждая операция открывает короткоживущую сессию БД через
  `BackupRepository(session_factory)`; общий `AsyncSession` процесса не
  используется.

Типизированные ошибки Kopia/фасада мапятся в HTTP-коды и сообщения UI:
`invalid_value`/`backup_disabled`/`source_not_found`/`source_empty`/
`path_traversal` → 400, `service_not_found`/`snapshot_not_found` → 404,
`snapshot_deleted`/`snapshot_service_mismatch`/`operation_in_progress`/
`cancelled` → 409, `kopia_failed` → 502, `not_configured`/`kopia_unavailable`
→ 503, `timeout` → 504, `failed` → 500. Полная таблица — в
[`docs/api.md`](../api.md). Причины ошибок и `stderr_tail` очищаются gateway
от паролей; секреты не попадают в ответы, логи и аудит (`AuditEvent` пишет
`principal`, `action`, `object_id`, `service`, `outcome`, `error_code` в
логгер `master.audit`).

## 12. Бэкапы баз данных (PostgreSQL, MySQL)

Система поддерживает бэкапы следующих типов баз данных:

### PostgreSQL

```yaml
databases:
  - type: postgres
    container: db          # Имя контейнера с PostgreSQL
    database: myservice    # Имя базы данных
    # Опционально: username, password, host, port
```

### MySQL

```yaml
databases:
  - type: mysql
    container: db          # Имя контейнера с MySQL
    database: myservice    # Имя базы данных
    # Опционально: username, password, host, port
```

Бэкапы баз данных создаются с помощью соответствующих утилит (`pg_dump` для PostgreSQL и `mysqldump` для MySQL) внутри контейнеров сервисов. Дампы сохраняются во временную staging-директорию, а затем загружаются в Kopia репозиторий.

## 13. Уведомления о бэкапах через ntfy.sh/Apprise

Платформа отправляет уведомления о статусе бэкапов через ntfy.sh или Apprise (поддерживает 50+ сервисов):

- Успешное завершение бэкапа
- Ошибки при создании бэкапа
- Завершение восстановления
- Предупреждения о истечении срока хранения

### Настройка ntfy.sh

1. **Публичный ntfy.sh**: просто укажите топик
   ```bash
   NTFY_TOPIC=backups
   NTFY_URL=https://ntfy.sh
   ```

2. **Self-hosted ntfy**: укажите URL вашего сервера
   ```bash
   NTFY_TOPIC=backups
   NTFY_URL=https://ntfy.internal.example.com
   ```

### Настройка Apprise

Apprise поддерживает множество сервисов через единый URL-формат:

```bash
APPRISE_URLS="ntfy://backup-bot:password@ntfy.example.com/backups,mailto://user:pass@smtp.example.com/?to=admin@example.com,tgram://bottoken/ChatID,slack://token-a/token-b/token-c/#channel"
```

Примеры URL:
- Telegram: `tgram://{bot_token}/{chat_id}`
- Email: `mailto://{user}:{pass}@{smtp_host}/{to_email}`
- Slack: `slack://{token_a}/{token_b}/{token_c}/#{channel}`
- Discord: `discord://{webhook_id}/{webhook_token}`

## 14. Устранение неполадок бэкапов

### Распространенные проблемы

1. **Бэкап не создается**
   - Проверьте, включены ли бэкапы в конфигурации сервиса (`backup.enabled: true`)
   - Проверьте логи Master Service на наличие ошибок: `docker logs master`
   - Убедитесь, что Kopia настроена в окружении Master: задан `KOPIA_REPOSITORY_PASSWORD` (и для Kopia 0.23 — `KOPIA_CONFIG_PATH`/client config, `KOPIA_HOST`/`KOPIA_PORT`)
   - Проверьте доступ к данным для бэкапа (права на чтение путей)

2. **Ошибка при бэкапе базы данных**
   - Проверьте, запущен ли контейнер с базой данных
   - Убедитесь, что указаны правильные параметры подключения (container, database)
   - Проверьте логи контейнера базы данных
   - Убедитесь, что у пользователя базы данных есть права на чтение

3. **Проблемы с Kopia репозиторием**
   - Проверьте статус репозитория: `kopia repository status --password-file <(echo $KOPIA_REPOSITORY_PASSWORD)`
   - Просмотрите список снапшотов: `kopia snapshot list --manifest`
   - Проверьте доступность хранилища (диск, S3, SFTP)
   - Убедитесь, что пароль репозитория указан правильно

4. **Уведомления не приходят**
   - Проверьте настройки NTFY_TOPIC или APPRISE_URLS
   - Протестируйте отправку вручную: `curl -d "test" https://ntfy.sh/your-topic`
   - Проверьте логи AppriseNotifier в Master Service
   - Убедитесь, что сетевой доступ к сервису уведомлений есть

### Проверка логов

Для диагностики проблем с бэкапами проверьте логи:

- Логи Master Service: `docker logs master`
- Логи Kopia: `docker logs kopia`
- Логи скриптов бэкапа: `tail -f /var/log/kopia_backup.log`
- Логи контейнеров сервисов

### Ручной запуск бэкапа

Для тестирования можно запустить бэкап вручную через CLI:

```bash
# Внутри контейнера master
python -m app.services.kopia_backup_manager run_backup --service test-svc --dry-run

# Или через platform CLI
platform backup create test-svc --dry-run
```

### Команды Kopia для диагностики

```bash
# Просмотр всех снапшотов
kopia snapshot list --manifest

# Статус репозитория
kopia repository status

# Просмотр содержимого снапшота
kopia snapshot list k1234567890abcdef --details

# Запуск обслуживания репозитория
kopia maintenance run