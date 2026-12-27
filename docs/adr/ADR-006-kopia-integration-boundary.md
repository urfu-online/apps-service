# ADR-006: Граница интеграции Kopia — единый connection/gateway, владелец путей, таймауты, lock, typed outcomes и TailSpec

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: [ADR-004](ADR-004-master-access-boundary.md),
  [ADR-005](ADR-005-service-backup-source-of-truth-and-retention.md),
  [ADR-007](ADR-007-cli-v2-port-contracts.md)
- **Findings**: H3, H4, H5, M1, M13, X1–X6 (также acceptance планировщика X9)
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

`KopiaBackupManager` (`_core/master/app/services/kopia_backup_manager.py`) —
god-object: SQL, копирование файлов, сборка окружения/argv, парсинг,
path-policy, уведомления, dry-run. Каждая операция собирает подключение
по-своему:

- `run_backup()` задаёт `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD` (`:104-111`);
- `restore_snapshot()` — только `KOPIA_REPOSITORY_PASSWORD` (`:436-445`);
- `delete_snapshot()` — прямой `kopia snapshot delete` без server/repository
  config (`:488-495`);
- `enforce_retention()` — без host/server password и timeout, с
  неподдерживаемыми `kopia_policy.sh --prune --keep-within` (`:209-214`).

Дополнительно:

- **X1/X3**: `_copy_service_files()` и `dry_run_backup()` хардкодят
  `/projects/apps-service-opus/services/{visibility}/{name}`, а в compose
  сервисы смонтированы в `/services` → staging-каталог пуст, снапшот пустой;
  dry-run возвращает устаревшую команду с позиционными аргументами.
- **X2**: `enforce_retention()` не передаёт `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD`.
- **X5**: `wait_for`/timeout есть только у `run_backup`; restore/delete/
  retention вызывают `communicate()` без таймаута.
- **X6**: нет блокировки/очереди операций между UI, планировщиком и API.
- **H5**: restore ищет `BackupRecord` по `snapshot_id`, но берёт
  `service_name` из клиента, игнорируя `record.service_name`.
- **X12**: `KOPIA_SERVER_URL` из compose не используется менеджером; скрипты
  имеют собственный дефолт `localhost`.
- **M1**: экспорт логов вызывает Docker SDK `tail=0` (0 строк), а не «все
  строки» (`ui/logs_page.py:186`, `log_manager.py:180-185`,
  `docker_manager.py:253`).
- **Контракт Python↔bash** неявный, тесты мокают subprocess; contract-теста
  с реальным скриптом и фейковым `kopia` нет.

## Решение

### 1. `KopiaConnectionConfig` и единый владелец окружения

Вводится frozen `KopiaConnectionConfig` (строится один раз в composition root
из `settings`/env, передаётся в gateway):

| Поле | Источник / правило |
|---|---|
| `host` | `KOPIA_HOST`; иначе host из `KOPIA_SERVER_URL`; иначе `kopia` |
| `port` | `KOPIA_PORT`; иначе port из `KOPIA_SERVER_URL`; иначе `51515` |
| `user` | `KOPIA_USER`, дефолт `admin` |
| `server_password` | `KOPIA_SERVER_PASSWORD`; если пусто — fallback на repository password (текущий режим entrypoint Kopia) |
| `repository_password` | `KOPIA_REPOSITORY_PASSWORD` (обязателен для реальных операций; при `dry_run` допускается пустой) |
| `repository` | `KOPIA_REPOSITORY` (для info/diagnostки) |
| `scripts_root` | явный корень скриптов `_core/backup/scripts` (контейнер/репозиторий), резолвится один раз |
| `services_root` | `AppConfig`/`SERVICES_PATH` (см. ADR-007) |
| `core_root` | корень `_core` для сервисов ядра |
| `dry_run` | существующий флаг |
| `timeouts` | per-operation: `create=1800s`, `restore=1800s`, `delete=300s`, `retention=300s` (переопределяемо через конструктор/settings) |

Правила:

- **Ни один метод/адаптер не читает `os.environ` для Kopia** — только поля
  конфига. Пароль не попадает в argv, логи, сообщения об ошибках.
- `KopiaConnectionConfig.from_settings()` (или фабрика в composition root)
  валидирует конфигурацию; отсутствие пароля/репозитория при попытке реальной
  операции — типизированный `kopia_not_configured`, а не падение master на
  старте (backup мог быть выключен).
- **Единый env-контракт** для всех операций и скриптов:
  `KOPIA_HOST`, `KOPIA_PORT`, `KOPIA_USER`, `KOPIA_SERVER_PASSWORD`,
  `KOPIA_REPOSITORY_PASSWORD` (+ `KOPIA_REPOSITORY` при наличии). Один builder
  (`build_kopia_env(config)`) используется для `create`, `restore`, `delete`,
  `retention` и direct-CLI вызовов; расхождения между операциями запрещены и
  проверяются тестом.

### 2. Владелец путей

- Единственный источник пути сервиса — authoritative каталог из ADR-005
  (`ServiceRef.path` из FS-каталога: `services/{public,internal}/<name>`,
  `_core/<name>`), проверенный на принадлежность разрешённым корням
  (`services_root`, `core_root`).
- `ServicePathResolver`:
  - `resolve_source(service) -> Path`: каталог сервиса существует, является
    директорией, содержит ≥1 регулярный файл (иначе `source_not_found` /
    `source_empty` — снапшот не создаётся); никакого хардкода
    `/projects/apps-service-opus/...` (X1) и никакого dry-run-дубля команды
    (X3 — preview строится тем же builder'ом argv, что и реальный вызов);
  - `resolve_restore_target(service, target: str | None) -> Path`: по
    умолчанию — authoritative каталог сервиса; явный target обязан после
    `resolve()` находиться внутри `services_root` или `core_root`; выход за
    пределы/симлинк-побег → `path_traversal` (400), существующий
    `PathTraversalError` переносится в фасад.
- Все временные каталоги создаются под системным temp/`BACKUP_PATH` и
  удаляются в `finally` (включая ошибки/таймаут).

### 3. Порт `KopiaGateway` и typed outcomes

Вводится порт `KopiaGateway` (`app/services/kopia/gateway.py`) с реализацией
`KopiaCliGateway`:

- `create_snapshot(service, source_path, tags) -> KopiaOutcome[SnapshotInfo]`;
- `restore_snapshot(snapshot_id, target) -> KopiaOutcome[RestoreResult]`;
- `delete_snapshot(snapshot_id) -> KopiaOutcome[DeleteResult]`;
- `list_snapshots(service) -> KopiaOutcome[list[SnapshotInfo]]`;
- `apply_retention(service, retention_days) -> KopiaOutcome[RetentionReport]`.

Контракт:

- **Typed outcome** (не голый `dict`/`RuntimeError`):
  `KopiaOutcome[T]` с закрытым `kind`: `ok`, `not_configured`,
  `source_not_found`, `source_empty`, `snapshot_not_found`,
  `snapshot_deleted`, `operation_in_progress`, `timeout`, `cancelled`,
  `path_traversal`, `kopia_unavailable`, `kopia_failed`; поля
  `value: T | None`, `reason: str | None`, `stderr_tail: str | None` (без
  секретов, обрезан), `returncode: int | None`, `duration_s`. Gateway не
  бросает на внешних сбоях; фасад маппит `kind` в HTTP/UI-ответы и аудит.
- **Argv/env контракт**:
  - `kopia_backup.sh`: `--source <dir> --service <name> [--tags ...]`;
    stdout (последняя строка) — manifest ID, соответствующий `^k[0-9a-zA-Z]+$`;
    логи/ошибки — в stderr; exit 0 только при успехе. Парсер менеджера не
    подставляет `"unknown"` — невалидный ID → `kopia_failed`, запись
    `BackupRecord` не создаётся.
  - `kopia_restore.sh`: `--manifest <id> --target <dir> [--no-db]`.
  - `delete`/`retention`/`list`: выполняются тем же gateway-runner'ом с тем же
    connection env (через общий shell-helper с `kopia` или прямой вызов с
    `--address`/учётными данными из `KopiaConnectionConfig`); bare
    `kopia snapshot delete` без конфигурации запрещён.
  - Все секреты передаются только через env (не argv), не логируются.
- `KopiaCliGateway` — единственное место, знающее про `subprocess`.

### 4. Таймауты, отмена, очистка

- Общий runner `_run_kopia_argv(...)` с обязательным `timeout_s` и
  логированием (argv без секретов, duration, returncode, stderr_tail).
- Все операции (create/restore/delete/retention) имеют timeout из
  `KopiaConnectionConfig.timeouts` и поддержку отмены задачи:
  при `TimeoutError`/`CancelledError` процесс завершается (`kill`/terminate
  process group), временный каталог удаляется, возвращается
  `KopiaOutcome.timeout`/`cancelled`. `communicate()` без timeout запрещён.
- Проверка `source_empty` выполняется до запуска Kopia; пустой источник —
  ошибка, а не «успешный пустой снапшот».

### 5. Lock/очередь операций

- `OperationLocks` (в `BackupOperations`): `asyncio.Lock` на ключ
  `("service", name)` и `("snapshot", snapshot_id)`; create/retention
  блокируются на сервис, restore — на сервис и snapshot, delete — на snapshot
  и сервис владельца.
- Bounded-политика: `acquire(key, timeout_s)`; UI/API ждут до
  `lock_timeout_s` (дефолт 5с), затем `operation_in_progress` (409); планировщик
  не ждёт (timeout 0) и пропускает тик с логом. Дедлоков нет — фиксированный
  порядок захвата ключей.
- Все три входа (UI, API, планировщик `app/core/events.py`) идут через один
  `BackupOperations`; распределённая очередь/worker — редизайн вне scope.

### 6. `BackupOperations` — инварианты restore/delete/create/retention (H5)

Прикладной фасад (также вызывается UI/API через ADR-004):

- `create(service_name, principal, dry_run=False)`: сервис и `backup.enabled`
  из `ServiceConfigCatalog` (ADR-005); source path из `ServicePathResolver`;
  при успехе создаёт `BackupRecord(service_name, snapshot_id, status="created",
  size_bytes, retention_days=config.retention_days)`.
- `restore(snapshot_id, target=None, force=False, principal=...)`:
  1. загружает `BackupRecord` по `snapshot_id` — **authoritative**;
     отсутствует → `snapshot_not_found` (404), `status == "deleted"` →
     `snapshot_deleted` (404/409);
  2. `service_name` берёт из записи; если передан `service_name`/`svc` и он не
     совпадает — `snapshot_service_mismatch` (400/409), без вызова Kopia;
  3. сервис и `backup.enabled` — из каталога; target — из
     `ServicePathResolver`; `force` управляет только `--no-db`/подтверждением,
     но не правом на чужой сервис;
  4. пишет аудит-событие с principal и результатом.
- `delete(snapshot_id, principal=...)`: authoritative запись → gateway
  delete → запись переводится в `status="deleted"` (не hard-delete; история
  сохраняется для аудита и `list_snapshots` фильтрует `deleted`).
- `retention(service_name, retention_days, principal=...)`: валидирует сервис
  по каталогу и `1 <= retention_days <= 3650`; делегирует в
  `KopiaGateway.apply_retention`; значение из UI применяется только к запуску.
- `list(service_name)` — по `BackupRecord` (фильтр `status != deleted`).
- Планировщик `app/core/events.py` вызывает те же методы фасада (включая
  lock/audit) и использует `ServiceConfigCatalog`; корректность
  `get_due_backup_services` (now/next_run/last_run) — отдельная проверка
  investigator до включения scheduled path в acceptance (X9).

### 7. Retention: реальный prune вместо `--prune --keep-within`

- `KopiaGateway.apply_retention(service, retention_days)`:
  1. `list_snapshots(service)` через поддерживаемую Kopia-операцию (список
     снапшотов для host = имя сервиса);
  2. cutoff = `now_utc - retention_days`; выбираются снапшоты с timestamp
     `< cutoff`, **кроме самого свежего** (правило «минимум один хранится»);
  3. удаление выбранных через `delete_snapshot` (поддерживаемая операция
     Kopia, уже используемая в коде) с тем же connection env;
  4. возвращает `RetentionReport(deleted_ids, kept, cutoff)`; идемпотентно.
- `kopia_policy.sh` **выводится из runtime-пути**: менеджер его больше не
  вызывает; файл помечается deprecated в документации (или удаляется после
  подтверждения, что внешние пользователи не вызывают вручную). Флаги
  `--prune --keep-within` не используются — их нет в контракте скрипта (H4).
- Ошибка подключения/удаления → `KopiaOutcome`-ошибка; частичное удаление
  отражается в `RetentionReport`/аудите.

### 8. Contract-тесты manager ↔ скрипты и staging acceptance

- `tests/contract/test_kopia_scripts_contract.py`:
  - на `PATH` подставляется **фейковый `kopia`** (записывает argv/env в
    JSONL, возвращает канонический JSON/manifest ID; умеет имитировать
    ошибку/зависание);
  - тест запускает **реальные** `kopia_backup.sh`, `kopia_restore.sh` и
    gateway delete/retention без monkeypatch `subprocess`: проверяет точный
    набор env/argv для всех четырёх операций, отсутствие секретов в argv,
    парсинг manifest ID, ненулевой exit → typed error, timeout → kill +
    `timeout`, очистку temp;
  - отдельная проверка: Kopia-операции не читают env в обход
    `KopiaConnectionConfig` (конфиг с другим host/port реально доходит до
    скриптов).
- Staging acceptance (владелец харнесса назначается до Фазы 2, внешняя
  зависимость): fresh DB и existing DB → `create → list → restore → delete →
  retention → export`; проверка непустого снапшота (файлы сервиса реально
  попали), реального восстановления/удаления, scheduled path через тот же
  фасад; contract-тест является обязательным gate, моки subprocess его не
  заменяют.

### 9. Связанный контракт: `TailSpec` для логов и экспорта (M1)

Как часть того же принципа «типизированный вход операции вместо transport-
sentinel»:

- вводится `TailSpec` (frozen): `All` | `Lines(n: int, n >= 1)`;
  `Lines(0)` отклоняется при создании;
- `LogManager.get_service_logs(service, tail: TailSpec, ...)` и
  `export_logs(service, tail: TailSpec = TailSpec.All)`; `DockerManager.get_logs`
  принимает `TailSpec` и транслирует `All` в Docker SDK `tail="all"` (или
  отсутствие параметра), `Lines(n)` — в `n`; `tail=0` не передаётся никогда;
- UI-просмотр передаёт `Lines(1000)`, экспорт — `All`; тест экспорта
  проверяет непустой файл для контейнера с логами и отсутствие `tail=0` в
  вызове Docker SDK.

## Альтернативы

1. **Оставить `KopiaBackupManager` и точечно поправить env/пути в каждом
   методе.** Отклонено: воспроизводит класс дефектов (следующий метод снова
   забудет env/path/timeout); нет единого контракта и contract-теста.
2. **Переписать бэкапы на Kopia policy (`--keep-daily`/`--keep-weekly`/…),
   оставив `retention_days` только меткой.** Отклонено в ADR-005:
   продуктово закреплена семантика `retention_days`; count-политика не даёт
   ожидаемого «дни» без второго источника истины.
3. **Заменить bash-скрипты нативным Kopia-клиентом/библиотекой внутри
   Python.** Отклонено в рамках релиза: меняет deploy-контракт (репозиторий/
   пароли), требует переписывания staging-скриптов и выходит за P0; bounded —
   единый gateway поверх существующих скриптов + контрактный тест.
4. **Вызывать subprocess без таймаута, полагаясь на внешний supervisor.**
   Отклонено: X5, зависший restore/delete блокирует lock и воркер.

## Последствия

**Положительные**: один connection config и один env/argv-контракт для всех
операций; пути сервисов берутся из каталога/`SERVICES_PATH`; restore не может
подменить сервис; все операции имеют timeout/отмену/очистку; конкурентные
запуски сериализуются; ошибки типизированы; contract-тест ловит дрейф
manager↔script; экспорт логов перестаёт быть пустым.

**Отрицательные**: `KopiaBackupManager` распадается на gateway + фасад +
resolver (больше модулей); `kopia_policy.sh` выводится из runtime (нужна
правка документации); staging с живой Kopia — обязательная внешняя
зависимость приёмки; in-process lock не защищает от нескольких реплик master
(вне scope).

**Нейтральные**: `BackupRecord` при delete получает статус `deleted` вместо
удаления строки; формат ответов API операций переходит на typed-маппинг
ошибок; dry-run использует тот же argv-builder.

## Границы

**Минимальный bounded-фикс этого релиза:**

- `KopiaConnectionConfig` + единый env-builder + `KopiaCliGateway` с
  `KopiaOutcome`;
- `ServicePathResolver` (authoritative каталог, проверка непустого источника,
  guard восстановления; без хардкода путей);
- `BackupOperations` с authoritative `BackupRecord`/`service_name`,
  `deleted`-статусом, аудитом и `OperationLocks`;
- реализация retention через list/delete Kopia; отказ от `--prune
  --keep-within`/`kopia_policy.sh` в runtime;
- timeout/отмена/очистка temp для всех четырёх операций;
- `TailSpec` и непустой export логов;
- contract-тест manager↔скрипты с фейковым `kopia` (без мока subprocess) +
  staging-сценарий fresh/existing DB + scheduled path (после проверки
  планировщика investigator).

**Редизайн вне scope:**

- распределённая очередь/воркеры бэкапов, кросс-процессные/кросс-репликовые
  локи и персистентный lock-store;
- замена bash-скриптов нативным Kopia-клиентом/SDK, управление repository
  config в БД;
- redesign бэкапа БД (pg_dump/mysqldump оркестрация) и policy-engine;
- per-snapshot теги/категории, retention по count/иерархии, Kopia HA.

## Ссылки

- Findings: H3, H4, H5, M1, M13, X1–X6, X9; сводный отчёт §2, §3, §5.2.
- Код: `_core/master/app/services/kopia_backup_manager.py`,
  `_core/master/app/services/backup_models.py`,
  `_core/master/app/models/backup.py`,
  `_core/master/app/api/routes/backups.py`,
  `_core/master/app/ui/backups_page.py`,
  `_core/master/app/ui/logs_page.py`,
  `_core/master/app/services/log_manager.py:57-91,160-185`,
  `_core/master/app/services/docker_manager.py:239-253`,
  `_core/backup/scripts/kopia_backup.sh`,
  `_core/backup/scripts/kopia_restore.sh`,
  `_core/backup/scripts/kopia_policy.sh`,
  `_core/master/docker-compose.yml:41-45`,
  `_core/master/app/core/events.py:104-191`.
