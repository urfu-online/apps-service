# Техническая спецификация remediation-плана `platform-cli-v2`

**Вход:** принятые ADR [`docs/adr/ADR-004`…`ADR-009`](../adr/README.md) и сводный отчёт
[`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md).
**Бэклог:** [`03_backlog_remediation.md`](03_backlog_remediation.md).
**Статус:** спецификация для developer; архитектурные варианты не переоткрываются.

---

## 1. Назначение и рамки

Документ фиксирует формальные модели, интерфейсы, контракты, миграцию и конфигурацию
для закрытия Findings H1–H10, M1–M13, X1–X14 и Low-замечаний сводного отчёта в рамках
принятых ADR.

### 1.1 Зафиксированный bounded-scope

| Область | Входит в релиз | Вынесено за scope (редизайн) |
|---|---|---|
| Доступ Master (ADR-004) | `Principal`/`AccessGuard`, ASGI-middleware с allowlist, `authorized_page`/`authorized_callback`, UI-сессия логина, `MASTER_UI_AUTH_MODE=required\|read_only` (fail-closed), удаление публикации 8001, `AuditSink` в лог `master.audit`, ID-only контракт мутаций | Отдельный SPA/фронтенд, OIDC/Keycloak browser SSO, RBAC/ABAC, персистентный аудит/SIEM/rate limit, WAF/mTLS |
| Источник истины service/backup (ADR-005) | FS-манифест — authority; `ServiceConfigCatalog` + транзакционная идемпотентная SQL-проекция; sync на startup/rescan/watch; backfill/reconciliation существующего `master.db`; `retention_days` — единственная семантика; `kopia_policy` deprecated/ignored + warning | Полный отказ от SQLite/SQLAlchemy для декларативного конфига, Alembic и версионирование схемы, редактирование `service.yml` через UI/API, policy-engine квот |
| Интеграция Kopia (ADR-006) | `KopiaConnectionConfig` + единый env/argv builder; `KopiaGateway`/`KopiaCliGateway` с `KopiaOutcome`; `ServicePathResolver` (authoritative каталог, non-empty source, restore guard); `BackupOperations` с authoritative `BackupRecord`, `deleted`-статусом, lock/очередью, timeout/отменой/очисткой temp; retention через list+delete; `TailSpec` для логов; contract-тест с фейковым `kopia`; staging с живой Kopia; **исправленный планировщик X9 (B1–B7: детерминированный due, состояние расписания, backoff, scheduler→фасад, без legacy fallback)** | Распределённая очередь/воркеры, кросс-репликовые локи и общее состояние расписания между репликами, нативный Kopia SDK вместо bash, оркестрация дампов БД/policy-engine, per-snapshot категории, Kopia HA |
| Контракты CLI v2 (ADR-007/008/009) | Обязательный `AppConfig` во всех 8 адаптерах; `SourceOutcome<T>`, `FailureKind`, сквозной `ExecutionContext`/deadline; provenance-поля; единый routing/manifest-контракт Master↔CLI с golden-набором; `conf.d` missing=`unavailable`, empty=`empty`; `RendererRegistry` в composition root, `UserPrefs`/compact/`IncrementalStatus`; argv-валидация `--project-dir`; v1 compat-адаптер exit-кодов; typed `PermissionError`; CI-hardening M10–M12 | Новый список портов, async-runtime вместо синхронного ядра (ADR-001), Textual dashboard, унификация v1/v2 и удаление legacy-слоя, новые коды ошибок/изменение таблицы §12.4, общий Python-пакет схемы для Master/CLI, декларативный Caddy-renderer, TLS/ACME-логика |
| Caddy (ADR-008) | Владелец path-маршрута в модели/генераторе; fail-closed рендер для `internal`/`core`; guard в `domain.caddy.j2`; golden-тест | Произвольные Caddy-директивы, policy-engine вложенных путей (кроме warning `manifest/path-shadow`) |
| Процесс | CI-gate `_core/master/**` + `_core/caddy/**` с baseline-политикой 5 падений; staging-харнесс с живой Kopia; regression/negative-тесты на каждый High. **X9-расследование завершено** (`docs/reviews/2026-12-27-backup-scheduler-investigation.md`), исправления B1–B7 входят в Фазу 2 | Заморозка merge/T7/rollout до Фазы 4 — организационное условие, не код; персистентное между репликами состояние расписания |

### 1.2 Принятые продуктовые развилки (не переоткрывать)

- `conf.d` отсутствует/нечитаем → `SourceOutcome.unavailable`; существующий пустой `conf.d` → `SourceOutcome.empty`.
- `kopia_policy` — deprecated и игнорируется; единственная семантика хранения — `retention_days` (снапшоты старше `now_utc - retention_days` удаляются, минимум один самый свежий сохраняется).
- v1 entrypoint `platform` сохраняет exit-коды `0/1/2/130` через compat-адаптер; `platform2` использует закрытый реестр §12.4 (`0/1/2/3/4/130`).
- При отсутствии/недоступности auth-провайдера UI работает в fail-closed `read_only` (мутации запрещены), а не открывает доступ.
- Планировщик: cron интерпретируется в UTC; пропущенные во время простоя/рестарта срабатывания **не догоняются** (baseline состояния = `now` при первом наблюдении/смене расписания); на сервис — не более одной операции на тик; неуспешная попытка не отмечается как успех и повторяется только на следующем cron-срабатывании; состояние расписания — in-process (одна реплика Master; кросс-репликовая координация вне scope).

---

## 2. Принципы, которые developer не должен нарушать

1. **ADR — вход, а не предмет выбора.** Варианты из ADR-004…009 не пересматриваются; закрытые enum/контракты меняются только через обновление спеки и golden-кейсов (spec-gate).
2. **FS-манифест — единственный владелец декларативной конфигурации.** UI/API/SQL не изменяют `Service`/`BackupConfig`; `BackupRecord` — только операционная история; синхронизация не удаляет `BackupRecord`.
3. **Одна граница доступа.** HTTP API, NiceGUI-страницы, каждый callback/Socket.IO-обработчик проходят `AccessGuard`. UI/API не обращаются к `app.state.discovery/backup/log_manager/docker` напрямую и не доверяют клиентскому `service_name`/`backup_data`.
4. **Один Kopia-порт.** Ни один адаптер/метод не читает `os.environ` для Kopia в обход `KopiaConnectionConfig`; один builder env/argv; секреты только в env; `subprocess` только в `KopiaCliGateway`; `communicate()` без timeout запрещён; временные каталоги удаляются в `finally`.
5. **Typed исходы на границах.** Порты CLI возвращают `SourceOutcome<T>`; Kopia — `KopiaOutcome<T>`; причина и `failure_kind` не теряются на границе; `empty` не маскируется под `unavailable` и наоборот; `complete` не выставляется при `partial`/`unavailable`.
6. **Deadline сквозной.** `ExecutionContext` создаётся в начале `run` до FS-операций; остаток бюджета передаётся во все I/O-порты; результат, полученный после истечения бюджета, не принимается.
7. **Нормализация до валидации.** Effective visibility берётся из раскладки до конструирования/валидации модели; legacy-форма `auto_subdomain` нормализуется только у записи без `type`; неизвестный `type` — всегда skip, не падение манифеста.
8. **Composition root CLI владеет конфигом и выводом.** `AppConfig` резолвится один раз и передаётся в 8 адаптеров; адаптеры не импортируют `legacy_cli` и не читают env корня; рендереры регистрируются только в composition root; use case не печатает.
9. **Тестовая дисциплина.** На каждый High — негативный/regression-тест; contract-тест manager↔script запускает реальный скрипт с фейковым `kopia` без monkeypatch `subprocess`; baseline 5 падений master не расширяется; `RuntimeWarning` в тестах — ошибка.
10. **Документация и ADR.** Задачи обновляют спеку/справочники/README в рамках задачи; ADR-файлы и отчёты ревью не переписываются.
11. **Планировщик не смеет дублировать запуски и маскировать ошибки.** due-предикат детерминирован и принимает `now` UTC явно; никакого `_last_run`-атрибута функции; состояние обновляется только после завершения операции; backup и retention обрабатываются раздельно; legacy-fallback `schedule_loop` удаляется; сессия БД — на операцию, не общая на процесс.

---

## 3. Модель данных и схемы

### 3.1 ERD Master SQL (проекция + операционная история)

```mermaid
erDiagram
    SERVICES ||--o{ ROUTING_CONFIGS : "routing_configs.service_id"
    SERVICES ||--o| HEALTH_CONFIGS : "health_configs.service_id"
    SERVICES ||--o| BACKUP_CONFIGS : "backup_configs.service_id"
    SERVICES ||..o{ BACKUP_RECORDS : "service_name (логическая связь, без FK)"

    SERVICES {
        int id PK
        string name UK
        string display_name
        string version
        text description
        string type
        string visibility
        string status
        json tags
    }
    ROUTING_CONFIGS {
        int id PK
        int service_id FK
        string type
        string domain
        string base_domain
        string path
        int port
        bool strip_prefix
        int internal_port
        json headers
    }
    HEALTH_CONFIGS {
        int id PK
        int service_id FK
        bool enabled
        string endpoint
        string interval
        string timeout
        int retries
    }
    BACKUP_CONFIGS {
        int id PK
        int service_id FK
        bool enabled
        string schedule
        int retention
        json paths
        json databases
    }
    BACKUP_RECORDS {
        int id PK
        string service_name
        string snapshot_id UK
        string status
        datetime created_at
        bigint size_bytes
        int retention_days
    }
    LEGACY_BACKUPS {
        int id PK
        int service_id FK
    }
```

**Правила схемы:** схема SQLite в этом релизе не расширяется (Alembic/миграции не
вводятся); `create_all` создаёт недостающие таблицы на fresh DB; изменение данных —
только идемпотентный backfill/sync (ADR-005). `BackupRecord.status` принимает значения
`created | uploaded | failed | deleted`; `deleted` — soft-удаление записи (строка не
удаляется). Legacy-таблицы `backups`, `backup_schedules`, `restore_jobs` не изменяются.
`RoutingConfig` SQL-проекция хранит поля таблицы; `container_name` в SQL не проецируется
(потребители этого релиза его не читают; полный маршрут при необходимости берётся из
нормализованного FS-каталога).

### 3.2 Маппинг FS-манифест → SQL-проекция

| Источник (нормализованный `ServiceManifest`) | SQL-таблица | Поле | Правило |
|---|---|---|---|
| `name` | `services` | `name` | PK-ключ upsert; уникален |
| `display_name`, `version`, `description`, `type`, `tags`, `visibility` (effective) | `services` | одноимённые | перезапись значением из FS |
| `routing[]` | `routing_configs` | `type`, `domain`, `base_domain`, `path`, `port`, `strip_prefix`, `internal_port` | дочерние строки заменяются целиком в транзакции |
| `health.*` | `health_configs` | `enabled`, `endpoint`, `interval`, `timeout`, `retries` | заменяется целиком |
| `backup.enabled`, `schedule`, `paths`, `databases` | `backup_configs` | одноимённые | заменяется целиком |
| `backup.retention_days` | `backup_configs` | `retention` | маппинг переименования; значение `1..3650` |
| `backup.kopia_policy` | — | — | принимается без ошибки, warning `backup.kopia_policy is deprecated and ignored`; в SQL не пишется |
| `backup.storage_type`, `s3_*` | — | — | не входят в текущую SQL-проекцию (остаются в манифесте) |
| `ServiceRef.path` | — | — | вычисляется из `services_root`/`core_root` + `visibility` + `name`; в SQL не хранится |
| `BackupRecord.*` | `backup_records` | все поля | синхронизацией конфигурации не трогается |

### 3.3 Модели домена и контрактные типы

#### 3.3.1 Доступ, principal, аудит (ADR-004)

| Тип | Поля / значения | Семантика |
|---|---|---|
| `Principal` (frozen) | `user_id: str`, `username: str`, `auth_provider: str`, `roles: tuple[str, ...]` | Резолвится один раз на HTTP-запрос/UI-сессию/Socket.IO-соединение из `AuthProvider` |
| `AccessGuard` | методы `require_principal(request)`, `require_session(client)`, `require_mutation(principal)` | Единственная точка проверки; отказ до выполнения обработчика |
| `AuthMode` (enum) | `required`, `read_only` | Из `MASTER_UI_AUTH_MODE`; при недоступном провайдере фактический режим — `read_only` |
| `UI session` | подписанная NiceGUI-сессия `app.storage.user` (`principal` + подпись `SECRET_KEY`) | Без сессии страница показывает форму логина; callbacks отклоняются |
| `AuditEvent` | `ts`, `principal`, `action`, `object_id`, `service`, `outcome`, `error_code` | JSON-строка в логгер `master.audit`; без секретов; best-effort |
| `AuditAction` (enum) | `backup.create`, `backup.restore`, `backup.delete`, `backup.retention`, `logs.export`, `service.mutation` | Пишется на каждую мутацию через фасад |
| `AuditOutcome` (enum) | `ok`, `denied`, `not_found`, `conflict`, `invalid`, `failed`, `timeout`, `unavailable` | Маппинг исходов фасада |

**Публичный allowlist middleware** (строго фиксирован): `/healthz`, `/readyz`, `/metrics`,
`/api/tls/validate`, маршруты входа/статики страницы логина. Всё остальное (`/api/*`,
UI-страницы, `/socket.io`) требует аутентифицированного principal. Для `/api/*`
сохраняется Bearer-контракт: без/невалидный токен → `401`.

#### 3.3.2 Backup, Kopia, пути, локи, логи (ADR-005/006)

| Тип | Поля / значения | Семантика |
|---|---|---|
| `BackupServiceConfig` | `enabled`, `schedule`, `retention_days` (`1..3650`), `paths`, `databases` | Читается из `ServiceConfigCatalog`; `kopia_policy` отсутствует в модели |
| `BackupRecord` | `service_name`, `snapshot_id`, `status`, `created_at`, `size_bytes`, `retention_days` | Authoritative источник для restore/delete; статус `deleted` сохраняет историю |
| `KopiaConnectionConfig` (frozen) | `host`, `port`, `user`, `server_password`, `repository_password`, `repository`, `scripts_root`, `services_root`, `core_root`, `dry_run`, `timeouts` | Строится один раз в composition root; поля и дефолты — §8 |
| `KopiaTimeouts` (frozen) | `create_s=1800`, `restore_s=1800`, `delete_s=300`, `retention_s=300`, `lock_timeout_s=5` | Переопределяются settings/конструктором |
| `KopiaOutcomeKind` (enum) | `ok`, `not_configured`, `source_not_found`, `source_empty`, `snapshot_not_found`, `snapshot_deleted`, `operation_in_progress`, `timeout`, `cancelled`, `path_traversal`, `kopia_unavailable`, `kopia_failed` | Закрытый набор; gateway не бросает на внешних сбоях |
| `KopiaOutcome[T]` (frozen) | `kind`, `value: T \| None`, `reason: str \| None`, `stderr_tail: str \| None`, `returncode: int \| None`, `duration_s: float` | `stderr_tail` обрезан и очищен от секретов |
| `SnapshotInfo` | `snapshot_id`, `service`, `timestamp`, `size_bytes`, `deleted` | Timestamp UTC; `deleted` — исключение из активного списка |
| `RestoreResult` | `snapshot_id`, `service`, `target`, `used_db_restore` | Возвращается при `ok` |
| `DeleteResult` | `snapshot_id`, `already_deleted` | Идемпотентное удаление |
| `RetentionReport` | `service`, `deleted_ids`, `kept_ids`, `cutoff`, `failed_ids` | Идемпотентный отчёт; `failed_ids` — частичный отказ |
| `OperationLockKey` | `("service", name)` \| `("snapshot", snapshot_id)` | Порядок захвата фиксирован: сначала `service`, затем `snapshot` (или только snapshot для delete/restore) |
| `TailSpec` (frozen) | `All` \| `Lines(n: int, n >= 1)` | `Lines(0)` отклоняется при создании; Docker SDK `tail=0` не передаётся никогда |
| `ServicePathError` (enum) | `source_not_found`, `source_empty`, `path_traversal` | Маппится в `KopiaOutcome.kind`/HTTP 400/409 |

**Переходы `BackupRecord.status`:**

| Событие | Из | В | Условие |
|---|---|---|---|
| Успешный `create` (валидный manifest ID) | — | `created` | Новая строка; при невалидном ID строка не создаётся |
| `delete` успешен | `created`/`uploaded`/`failed` | `deleted` | После успешного удаления в Kopia (или если уже удалён) |
| `delete` по уже удалённому | `deleted` | `deleted` | `snapshot_deleted` (идемпотентно) |
| `restore` | не меняется | не меняется | Факт restore фиксируется в аудите |
| `retention` | затронутые записи | `deleted` | Только по успешно удалённым snapshot ID |

#### 3.3.3 CLI: outcome, failure taxonomy, execution context (ADR-007)

| Тип | Поля / значения | Семантика |
|---|---|---|
| `OutcomeKind` (enum) | `not_queried`, `success`, `empty`, `partial`, `unavailable` | `not_queried` ≠ успешный пустой; `empty` — успешный пустой; `partial` — есть данные и `failed_items`; `unavailable` — данных нет |
| `FailedItem` (frozen) | `item_id: str`, `reason: str`, `failure_kind: FailureKind \| None` | Например, сервис/файл/цель пробы |
| `SourceOutcome[T]` (frozen) | `kind`, `data: T \| None`, `reason: str \| None`, `failure_kind: FailureKind \| None`, `observed_at: datetime`, `stale: bool = False`, `failed_items: tuple[FailedItem, ...] = ()` | Результат порта; маппинг в `SectionState` — §4.5 |
| `FailureKind` (enum) | `transport_unreachable`, `timeout`, `http_non_2xx`, `not_configured`, `unknown` | Закрытый; используется в health, `Observation`, `DependencyStatus`, `MasterInfo` |
| `ExecutionContext` (frozen) | `deadline: Deadline`, `cancel_event: threading.Event`; методы `remaining()`, `expired()` | Создаётся в начале `run`; `remaining()==0` при отмене; передаётся в I/O-порты |
| `Deadline` | существующий тип (`budget_s`, `remaining()`, `expired()`) | Бюджет из `UserPrefs.deadline_s`; `remaining()` не отрицателен |
| `HealthResult` (расширение) | `+ failure_kind: FailureKind \| None`, `+ history_source: ObservationSource \| None`, `+ history_observed_at: datetime \| None`, `+ history_stale: bool` | `None` для `ok`/`not_applicable`; история не меняет `source=direct_probe` |
| `Observation` (расширение) | `+ failure_kind: FailureKind \| None` | Причина деградации сохраняется в JSON/text |
| `CaddyRoute` (расширение) | `+ origin: CaddyRouteOrigin`, `+ kind: CaddyRouteKind` | `origin` — `generated`/`synthetic`/`manual`; `kind` — `proxy_route`/`synthetic_site`; synthetic не участвует в `caddy/orphan-route` |
| `ServiceStatusRow` (расширение) | `+ reason: str \| None` | Причина `unknown`/деградации |
| `MasterInfo` (расширение) | `+ http_status: int \| None`, `+ failure_kind: FailureKind \| None` | Отчёт всегда exit 0 |
| `DependencyStatus` (расширение) | `+ failure_kind: FailureKind \| None`, `+ http_status: int \| None` | `info` показывает причину в `note` |
| `ManifestIssue` (frozen) | `ref: ServiceRef`, `code: str`, `detail: str` | Структурированная диагностика; код не схлопывается в `invalid-yaml` |
| `ScopeSelection` | `services: tuple[ServiceRef, ...]`, `explicit_service: bool` | Флаг входа `service`, а не `len(scope)==1` |
| `RendererRegistry` | экземпляр в `Ctx`: `register(type, renderer)`, `get(type)` | Глобальный `RENDERERS` удаляется; отсутствие рендера → `AssertionError` при сборке |
| `UserPrefs` | `sections`, `deadline_s`, `compact`, `stale_after_s` | Передаётся в рендеры через `AppConfig` |

**Классификация `FailureKind` в `ProbeAdapter`:**

| Симптом | `failure_kind` |
|---|---|
| `ConnectionRefusedError`, `socket.gaierror`, прочие `OSError` сети | `transport_unreachable` |
| `TimeoutError` / `socket.timeout` / истёк `ExecutionContext` | `timeout` |
| HTTP-код вне 2xx | `http_non_2xx` (код сохраняется в `reason`) |
| HTTP-цель без `path`, health не настроен | `not_configured` |
| Прочее/неразобранное | `unknown` |

**Правило fallback пробы:** fallback-цель выполняется только если primary `state=FAILING`
и `failure_kind ∈ {transport_unreachable, timeout}`. При `http_non_2xx` primary-результат
сохраняется, fallback не вызывается. Если fallback выполнен и упал — итоговый `reason`
содержит обе причины, `failure_kind` — итогового отказа.

**Маппинг `SourceOutcome` → секция `status`:**

| `OutcomeKind` | `SectionState` / поведение |
|---|---|
| `success` | `COMPLETE`, `data` |
| `empty` | `COMPLETE`, `data` пустой, `Observation.note` «источник пуст» |
| `partial` | `PARTIAL`, `data` + `Observation(reason, failure_kind)` + `failed_items` |
| `unavailable` | `UNAVAILABLE`, `data=None`, `Observation(reason, failure_kind)` |
| `not_queried` | секция не строится; источник не попадает в `sources` |

`StatusReport.complete = true` только если все запрошенные секции `COMPLETE`.
`sources` — только запрошенные источники (outcome ≠ `not_queried`) в устойчивом порядке.

#### 3.3.4 Manifest/routing контракт (ADR-008)

**Каноническая схема `service.yml` (Приложение B спеки обновляется под неё):**

| Поле | Правило |
|---|---|
| `name` | regex имени сервиса; совпадает с каталогом (иначе finding) |
| `visibility` | `public \| internal` (для `_core` допустима `internal`); расхождение с раскладкой — finding `manifest/visibility-dir` |
| `routing` | отсутствует/пусто → warning `manifest/routing`; `"none"` → валидный порт-сервис; список записей |
| `health.endpoint` | путь, начинающийся с `/` (иначе warning) |
| `backup.*` | `enabled`, `schedule` (cron), `retention_days` (`1..3650`), `paths`, `databases`, `storage_type`, `s3_*`; `kopia_policy` — deprecated/ignored |

**Записи routing (закрытый enum `type`: `domain | subfolder | port | path | auto_subdomain`):**

| `type` | Обязательные/значимые поля | Cross-field правила |
|---|---|---|
| `domain` | `domain` (непустой; `${VAR}`/`${VAR:-default}`), `container_name` | проксирует весь домен |
| `subfolder` | `base_domain` (непустой/placeholder), `path` (дефолт `/<name>`), `container_name` | `path` начинается с `/`, не заканчивается `/`; дубли `(base_domain, path)` запрещены |
| `port` | `port` (`1..65535`), `container_name` опционален (`host.docker.internal`) | внешний порт |
| `path` | `domain`, `path`, `container_name`, `internal_port` | только при наличии `domain`-маршрута на тот же домен в этом же манифесте; `/prefix` без хвостового `/`; дубли `(domain, path)` запрещены; **запрещён при effective visibility `internal`/`core`**; вложенные/перекрывающиеся префиксы → warning `manifest/path-shadow` |
| `auto_subdomain` | `base_domain` (дефолт `apps.urfu.online`), `container_name` | домен = `<service.name>.<base_domain>`; `domain`/`path` не используются (warning при наличии) |

**Нормализация legacy `auto_subdomain` (до модели/валидации, одинаково Master и CLI):**

| Входная запись | Результат |
|---|---|
| нет `type`, `auto_subdomain: true` | canonical `type: auto_subdomain`; `auto_subdomain_base` → `base_domain` (если `base_domain` не задан) |
| нет `type`, `auto_subdomain: false` | запись отбрасывается с warning |
| явный `type`, legacy-поля `auto_subdomain`/`auto_subdomain_base` | игнорируются с warning; для `type: auto_subdomain` без `base_domain` `auto_subdomain_base` — допустимый alias |
| `type: future` + `auto_subdomain: true` | `type` неизвестен → warning + skip записи, манифест не падает |
| `type: auto_subdomain` + `auto_subdomain: true` | валидная каноническая запись, legacy-поле игнорируется |

**Конвейер effective visibility:** `raw YAML (+ service.local.yml deep-merge)` →
`layout visibility` (`services/public` → `public`, `services/internal` → `internal`,
`_core` → `core`/internal-equivalent) → `normalize(effective visibility, routing)` →
`canonical ServiceManifest (visibility=effective)` → `validate всех cross-field правил против effective` →
публикация в каталог только валидного манифеста. Невалидная запись отбрасывается с
диагностикой; остальные записи и сам сервис остаются.

**Модель генерации Caddy (X4):**

| Тип | Поля | Инвариант |
|---|---|---|
| `DomainSite` | `domain`, `primary_route`, `owner_service`, `owner_visibility`, `path_routes: list[OwnedPathRoute]` | `path_routes` несут владельца (`service`, effective visibility) |
| `OwnedPathRoute` | `owner_service`, `owner_visibility`, `route` | генератор отказывается рендерить маршрут при `owner_visibility ∈ {internal, core}` (skip + warning) |
| `domain.caddy.j2` | — | каждый path-`handle`-блок содержит внутренний guard (`import internal_only`/эквивалент) при не-public владельце; golden-тест: для internal-сервиса с path в выходе нет ни одного его `handle`-блока |

**Repo-level контрактный набор (spec-gate):**

| Артефакт | Содержимое |
|---|---|
| `_core/contracts/manifest/manifest-routing.schema.json` | Нормативная схема `service.yml`: поля, enum типов, правила/ограничения, legacy-нормализация (декларативно/таблицей кейсов) |
| `_core/contracts/manifest/manifest-routing-cases.json` | Golden-кейсы: `[id, layout_path, yaml, expected_canonical_entries, expected_visibility, expected_finding_codes, expected_decision]`; категории: valid, invalid-cross-field, legacy, unknown-type, internal+path, visibility-mismatch, routing-none, path-shadow |
| Потребители | Тесты `_core/master` и `_core/platform-cli` читают один файл; parity-тест требует одинаковых canonical entries и кодов диагностик на каждом кейсе |
| Spec-gate | Изменение enum/правил/схемы требует одновременного обновления schema, cases, Приложения B спеки и ADR-008 |

**Диагностика M7 (ADR-008 §6):**

| Аспект | Контракт |
|---|---|
| Issue codes | `ManifestIssue(ref, code, detail)`; коды (`manifest/invalid-yaml`, `manifest/missing`, `manifest/invalid-name`, `manifest/invalid-visibility`, `manifest/routing-entry`, `manifest/visibility-dir`, `manifest/path-shadow`, `manifest/unresolved-env`, ...) не схлопываются в один |
| Env-placeholder URL | Резолвер `${VAR}`/`${VAR:-default}` (env, иначе default); если не разрешён — URL `None` + finding `manifest/unresolved-env`; сырой `${...}` не выводится |
| Synthetic site vs proxy | `CaddyRoute.origin/kind`; synthetic site не участвует в `caddy/orphan-route` и не считается proxy-маршрутом |
| `ServiceStatusRow.reason` | Заполняется из issue/reason при `unknown`/проблеме |

#### 3.3.5 Планировщик бэкапов (X9; B1–B7)

| Тип | Поля / значения | Семантика |
|---|---|---|
| `CronSchedule` (frozen) | `expression: str`, `timezone = UTC` | Cron интерпретируется всегда в UTC; fingerprint = `("cron", expression, "UTC")` |
| `ScheduleState` (frozen) | `fingerprint`, `last_processed_at: datetime \| None`, `last_success_at: datetime \| None`, `last_error_at: datetime \| None`, `last_outcome: str \| None` | `last_processed_at` — конец последней обработанной попытки (после завершения); `last_success_at` — только после `ok` create |
| `SchedulerStateStore` | `get(name)`, `set(name, state)`, `reconcile(configured: Mapping[str, fingerprint], now)`; in-process | Хранит состояние по имени сервиса; удаляет записи для удалённых/выключенных сервисов; при смене fingerprint сбрасывает состояние (baseline `now`) |
| `DueDecision` (frozen) | `service_name`, `schedule`, `due: bool`, `fire_time: datetime \| None`, `reason` | Детерминированный результат вычисления due |
| `SchedulerTick` | `now: datetime` (UTC), `poll_interval_s`, `backoff_base_s`, `backoff_max_s`, `max_concurrency` | Параметры тика/цикла; время передаётся явно (инжектируемые часы) |
| `ScheduledBackupRunner` | `due_services(now, catalog) -> list[DueDecision]`, `run_tick(now)`, `run_service(name, decision)`, `cancel_all()` | Владелец due-логики и выполнения scheduled-операций; не использует `_last_run` |
| `SchedulerOutcome` | `action: skipped_not_due \| skipped_disabled \| skipped_deleted \| skipped_in_flight \| skipped_lock_busy \| created \| create_failed`, `retention_outcome: ok \| failed \| skipped`, `reason` | Пишется в лог/аудит с `principal="scheduler"`; retention не маскирует успех create |

**Детерминированный due-предикат (B1):**

- Вход: `schedule` (валидный cron), `now` (tz-aware UTC), `last_processed_at` (UTC; при
  отсутствии baseline = `now` при первом наблюдении/смене fingerprint/enable).
- `last_fire(now)` = последнее cron-срабатывание `<= now`, вычисляемое croniter с
  учётом точной границы: якорь `now + 1 µs` и `get_prev(datetime)` (Boundary-тест:
  `0 2 * * *` в `02:00:00.000` и `02:00:00.500` дают `02:00:00` текущего дня).
- `due = last_fire(now) exists AND last_fire(now) > last_processed_at AND last_fire(now) <= now`.
  Эквивалентно: последнее cron-срабатывание попало в интервал `(last_processed_at, now]`.
  Окно `60s` и вычисление `next_run` от `now` не используются.
- Catch-up политика: пропущенные тики не догоняются; на сервис — не более одного
  запуска на тик; если в интервале было несколько срабатываний, выполняется одно
  (по последнему `last_fire`), затем `last_processed_at = now` после завершения.
- `last_processed_at` обновляется **после** завершения операции (успех/ошибка/таймаут);
  `last_success_at` — только при успешном create. Ошибка не вызывает немедленный retry;
  повтор — на следующем cron-срабатывании. Невалидный cron → warning + skip записи
  (не общий `except Exception` на весь цикл).
- При удалении сервиса/`enabled=false`/изменении `schedule` запись состояния удаляется
  или сбрасывается (`reconcile`), baseline = `now`, чтобы старое расписание не дало
  ложный due.
- Несколько реплик Master не координируются (вне scope ADR-006); в процессе — один
  scheduler, состояние in-process; при рестарте baseline = `now` (без catch-up).

**Цикл и ошибки (B3/B4/B6):**

- `poll_interval_s=60` (по умолчанию); один цикл = reconcile состояния по каталогу →
  вычислить due → запустить per-service задачи с ограничением `max_concurrency` (дефолт
  2), не блокируя тик ожиданием долгого бэкапа; in-flight сервис пропускается
  (`skipped_in_flight`), lock берётся `acquire(("service", name), timeout_s=0)` →
  при занятости `skipped_lock_busy`.
- Ошибка одного сервиса не обрывает остальные; notifier вызывается в изолированной
  обёртке (ошибка notifier логируется, не роняет цикл/задачу).
- Backup и retention — раздельные вызовы фасада/аудита: успешный `create` остаётся
  успешным при провале `retention`; retention выполняется после успешного create
  (или отдельным тиком? — в этом релизе: после успешного create, отдельным вызовом
  `BackupOperations.retention` с `principal="scheduler"`).
- Backoff только для ошибок уровня цикла (например, недоступен каталог): экспонента
  `base=60s → 120s → 300s` (cap), один sleep в конце итерации; успешный цикл сбрасывает
  backoff в 0. Ошибки сервисов/notifier цикл-level backoff не запускают.
- Отмена: `cancel_event`/`asyncio.CancelledError` отменяет per-service задачи, ожидает
  их завершения с ограниченным timeout и убивает дочерние процессы через
  `KopiaGateway` (`cancel_event`/terminate process group).
- Startup: планировщик запускается после `scan_all()` + `ServiceConfigCatalog.sync()`
  (и после инициализации фасада/gateway); нерабочий fallback
  `app.state.backup.schedule_loop` удаляется. Если Kopia не сконфигурирован — цикл не
  падает: операции возвращают typed `not_configured`, тик логируется/аудитится как
  пропуск.
- БД: ни планировщик, ни API/UI не используют общий `AsyncSession` из `app.state`;
  `BackupRepository` открывает короткоживущую сессию на операцию (session factory).

#### 3.3.6 Аддитивные поля JSON-схем CLI (`schema_version = 1`)

| Модель | Новые поля (опциональные) |
|---|---|
| `StatusReport` / секции | `Observation.failure_kind`, `Observation.note` (причина); `ServiceStatusRow.reason`; `HealthResult.failure_kind`, `history_source`, `history_observed_at`, `history_stale`; `CaddyRoute.origin/kind`; `MasterInfo.http_status/failure_kind`; `DependencyStatus.failure_kind/http_status` |
| `ValidationReport` | `Finding.detail`/сохранённые issue codes (если применимо); `ManifestIssue` в наблюдениях/деталях |
| `InfoReport` | `paths.services_root`, `paths.core_root`, `paths.caddy_conf_d`, `paths.locks_dir`, `paths.cache_dir`, `paths.user_config` (резолвленные `AppConfig`) |

---

## 4. Интерфейсы модулей

### 4.1 Master: доступ, приложение и операции

```mermaid
classDiagram
    class Principal {
        +user_id: str
        +username: str
        +auth_provider: str
        +roles: tuple[str, ...]
    }
    class AccessGuard {
        +require_principal(request) Principal
        +require_session(client) Principal
        +require_mutation(principal) None
    }
    class MasterAccessMiddleware {
        +allowlist: frozenset[str]
        +dispatch(request, call_next)
    }
    class AuditSink {
        +record(event: AuditEvent) None
    }
    class ServiceConfigCatalog {
        +list_services() list[ServiceConfig]
        +get_service(name) ServiceConfig|None
        +sync(manifests) SyncReport
    }
    class ConfigProjection {
        +replace_manifest(manifest) None
        +delete_missing(names) None
        +list_services() list[ServiceConfig]
        +get_service(name) ServiceConfig|None
    }
    class BackupOperations {
        +create(service_name, principal, dry_run, lock_timeout_s=None) OperationResult[BackupRecord]
        +list(service_name, principal) OperationResult[list[BackupRecord]]
        +restore(snapshot_id, target, force, principal, service_name=None, lock_timeout_s=None) OperationResult[RestoreResult]
        +delete(snapshot_id, principal, lock_timeout_s=None) OperationResult[DeleteResult]
        +retention(service_name, retention_days, principal, lock_timeout_s=None) OperationResult[RetentionReport]
        +list_snapshots(service_name, principal) OperationResult[list[SnapshotInfo]]
    }
    class LogOperations {
        +get_logs(service_name, tail: TailSpec, since, principal) OperationResult[list[str]]
        +export_logs(service_name, tail: TailSpec, principal) OperationResult[Path]
    }
    class BackupRepository {
        +get_by_snapshot(snapshot_id) BackupRecord|None
        +insert(record) BackupRecord
        +mark_deleted(snapshot_id) None
        +list_for_service(service_name, include_deleted) list[BackupRecord]
    }
    MasterAccessMiddleware --> AccessGuard
    AccessGuard --> Principal
    BackupOperations --> ServiceConfigCatalog
    BackupOperations --> BackupRepository
    BackupOperations --> AuditSink
    BackupOperations --> OperationLocks
    BackupOperations --> KopiaGateway
    BackupOperations --> ServicePathResolver
    LogOperations --> LogManager
    LogOperations --> AuditSink
    ServiceConfigCatalog --> ConfigProjection
```

**Сигнатуры и алгоритмы фасада:**

| Метод | Вход | Выход | Алгоритм/инварианты |
|---|---|---|---|
| `AccessGuard.require_principal` | ASGI `Request` | `Principal` | Извлечь Bearer/сессию; резолв через `AuthProvider`; нет/невалиден → `401` (API) / редирект на логин (UI) |
| `AccessGuard.require_session` | NiceGUI `Client` | `Principal` | Principal из подписанной сессии; нет → форма логина (страница) / ошибка события (callback) |
| `AccessGuard.require_mutation` | `Principal` | `None` | В `required` — principal обязателен; в `read_only` — всегда `403`/ошибка события; вызывается в каждом мутирующем callback/роуте до работы |
| `BackupOperations.create` | `service_name`, `principal`, `dry_run`, `lock_timeout_s: float \| None = None` | `OperationResult[BackupRecord]` | Сервис и `backup.enabled` из каталога; source из `ServicePathResolver.resolve_source` (непустой); lock `("service", name)` с `lock_timeout_s` (дефолт `KOPIA_LOCK_TIMEOUT_S`; `0` для планировщика); `KopiaGateway.create_snapshot`; при `ok` вставить `BackupRecord(status="created", retention_days=config.retention_days)`; аудит |
| `BackupOperations.restore` | `snapshot_id`, `target=None`, `force=False`, `principal`, `service_name=None`, `lock_timeout_s: float \| None = None` | `OperationResult[RestoreResult]` | См. sequence §5.2; service только из записи; несовпадение `service_name` → `snapshot_service_mismatch`; target через `ServicePathResolver.resolve_restore_target`; lock `("service", svc)` + `("snapshot", id)`; аудит |
| `BackupOperations.delete` | `snapshot_id`, `principal`, `lock_timeout_s: float \| None = None` | `OperationResult[DeleteResult]` | Authoritative запись; `deleted` → `snapshot_deleted`; lock `("service", svc)` + `("snapshot", id)`; gateway delete; `mark_deleted`; аудит |
| `BackupOperations.retention` | `service_name`, `retention_days`, `principal`, `lock_timeout_s: float \| None = None` | `OperationResult[RetentionReport]` | Сервис из каталога; `1 <= retention_days <= 3650`; lock service; `KopiaGateway.apply_retention`; mark records deleted по `deleted_ids`; значение из UI не меняет конфиг; аудит |
| `BackupOperations.list_snapshots` | `service_name`, `principal` | `OperationResult[list[SnapshotInfo]]` | Из `BackupRecord` по сервису (исключая `deleted`) + опционально сверка с gateway; без мутаций |
| `ConfigProjection`/`catalog.sync` | список нормализованных `ServiceManifest` | `SyncReport(created, updated, deleted, unchanged)` | Одна транзакция; upsert `Service`; дочерние таблицы заменяются целиком; отсутствующие в FS удаляются; `backup_records` не трогаются; ошибка → rollback и сохранение прежней проекции |
| `LogOperations.export_logs` | `service_name`, `tail: TailSpec`, `principal` | `OperationResult[Path]` | Сервис из каталога; `tail=All` для экспорта; path traversal guard существующий; аудит |

**`OperationResult[T]`:** frozen-обёртка доменного фасада: `ok: T | None`,
`error: OperationError | None`; `OperationError` содержит закрытый `kind` (маппинг
`KopiaOutcome.kind` + `service_not_found`, `backup_disabled`, `snapshot_service_mismatch`,
`invalid_value`, `snapshot_not_found`, `snapshot_deleted`), `reason`, `object_id`.
Фасад не бросает на внешних сбоях; HTTP/UI мапят `kind`.

### 4.2 Kopia, пути и локи

```mermaid
classDiagram
    class KopiaConnectionConfig {
        +host: str
        +port: int
        +user: str
        +server_password: str
        +repository_password: str
        +repository: str|None
        +scripts_root: Path
        +services_root: Path
        +core_root: Path
        +dry_run: bool
        +timeouts: KopiaTimeouts
        +from_settings(settings) KopiaConnectionConfig
    }
    class KopiaEnvBuilder {
        +build_env(config) Mapping[str, str]
        +build_argv(operation, args) list[str]
        +redact(text) str
    }
    class KopiaGateway {
        <<Protocol>>
        +create_snapshot(service, source_path, tags, ctx) KopiaOutcome[SnapshotInfo]
        +restore_snapshot(snapshot_id, target, ctx) KopiaOutcome[RestoreResult]
        +delete_snapshot(snapshot_id, ctx) KopiaOutcome[DeleteResult]
        +list_snapshots(service, ctx) KopiaOutcome[list[SnapshotInfo]]
        +apply_retention(service, retention_days, ctx) KopiaOutcome[RetentionReport]
    }
    class KopiaCliGateway {
        -config: KopiaConnectionConfig
        -env_builder: KopiaEnvBuilder
        -runner: SubprocessRunner
        +create_snapshot(...)
        +restore_snapshot(...)
        +delete_snapshot(...)
        +list_snapshots(...)
        +apply_retention(...)
    }
    class ServicePathResolver {
        +resolve_source(service) KopiaOutcome[Path]
        +resolve_restore_target(service, target) KopiaOutcome[Path]
        +resolve_service_dir(service_name, visibility) Path
    }
    class OperationLocks {
        +acquire(keys, timeout_s) AsyncContextManager
        +try_acquire_no_wait(keys) bool
    }
    class SubprocessRunner {
        +run(argv, env, timeout_s, cancel_event) RunResult
    }
    KopiaCliGateway --> KopiaConnectionConfig
    KopiaCliGateway --> KopiaEnvBuilder
    KopiaCliGateway --> SubprocessRunner
    KopiaCliGateway ..|> KopiaGateway
    KopiaEnvBuilder --> KopiaConnectionConfig
```

**Контракт argv/env:**

| Операция | Скрипт/команда | Аргументы (без секретов) | stdout/результат | Ошибки |
|---|---|---|---|---|
| create | `bash <scripts_root>/kopia_backup.sh` | `--source <dir> --service <name> [--tags ...]` | последняя строка stdout — manifest ID `^k[0-9a-zA-Z]+$`; логи/ошибки — stderr; exit 0 только при успехе | невалидный/пустой ID → `kopia_failed`, запись не создаётся |
| restore | `bash <scripts_root>/kopia_restore.sh` | `--manifest <id> --target <dir> [--no-db]` | exit 0; целевой каталог восстановлен | ненулевой exit → `kopia_failed`; timeout → `timeout` |
| list | `kopia snapshot list --json` (через общий runner, env builder) | фильтр host/service; без секретов | JSON-массив снапшотов; нормализуется в `SnapshotInfo` | нет соединения → `kopia_unavailable` |
| delete | `kopia snapshot delete <id>` (через общий runner) | `--delete`-семантика; без секретов | exit 0 / snapshot уже отсутствует → `already_deleted` | отсутствует → `snapshot_not_found` |
| retention | `list_snapshots` + `delete_snapshot` (в gateway) | cutoff = `now_utc - retention_days`; удаляются timestamp `< cutoff`, кроме самого свежего | `RetentionReport(deleted_ids, kept_ids, cutoff, failed_ids)` | частичный отказ → `kopia_failed` с `failed_ids` в `value`/аудите |

**Единый env-контракт** (один builder для всех операций):
`KOPIA_HOST`, `KOPIA_PORT`, `KOPIA_USER`, `KOPIA_SERVER_PASSWORD`, `KOPIA_REPOSITORY_PASSWORD`,
`KOPIA_REPOSITORY` (при наличии). Пароли никогда не попадают в argv/логи/сообщения
об ошибках. `KopiaCliGateway` — единственное место, вызывающее `subprocess`.
`communicate()`/`wait_for` всегда с timeout из `KopiaConnectionConfig.timeouts`;
отмена/таймаут — завершение process group, удаление temp, `KopiaOutcome.timeout/cancelled`.

**Пути:** `resolve_service_dir` вычисляет `services_root/{visibility}/{name}` или
`core_root/{name}` и проверяет `is_relative_to` разрешённого корня. `resolve_source`
требует существующий каталог и ≥1 регулярный файл (`source_not_found`/`source_empty`).
`resolve_restore_target` по умолчанию — authoritative каталог сервиса; явный `target`
после `resolve()` обязан лежать внутри `services_root` или `core_root` (symlink-побег →
`path_traversal`).

**Локи:** `acquire` с `timeout_s`; ключи в фиксированном порядке; UI/API ждут до
`lock_timeout_s` (5с), затем `operation_in_progress` (409); планировщик — timeout 0 и
пропускает тик с логом.

**Планировщик (scheduled path):** `BackupScheduler`/`ScheduledBackupRunner` использует
только `ServiceConfigCatalog` (после startup sync/backfill) и `BackupOperations` c
`principal="scheduler"`; `retention_days` берётся из каталога; `kopia_policy` не
читается; lock-политика `timeout_s=0`; аудит каждой попытки/исхода; отдельные вызовы
create и retention; сессия БД — на операцию через `BackupRepository` (session factory),
не общий `AsyncSession`.

### 4.3 CLI: composition root, порты, адаптеры

```mermaid
classDiagram
    class Ctx {
        +config: AppConfig
        +root: Path
        +project_root_source: ProjectRootSource
        +deadline_policy: DeadlinePolicy
        +discovery: ServiceDiscovery
        +docker: DockerReader
        +caddy: CaddyReader
        +master: MasterGateway
        +prober: HealthProber
        +locks: LockManager
        +cache: CacheStore
        +journal: Journal
        +renderers: RendererRegistry
        +global_opts: GlobalOpts
    }
    class AppConfig {
        +root: Path
        +ops_config: Mapping
        +master_url: str
        +ssl_verify: bool
        +api_token: str|None
        +user_prefs: UserPrefs
        +services_root: Path
        +core_root: Path
        +caddy_conf_d: Path
        +locks_dir: Path
        +cache_dir: Path
        +user_config_path: Path
    }
    class RendererRegistry {
        +register(result_type, renderer) None
        +get(result_type) Renderer
    }
    class ManifestContract {
        +normalize(raw_yaml, layout_visibility, service_name) NormalizeResult
        +validate(manifest) list[Diagnostic]
        +resolve_env_placeholder(value, env) tuple[str|None, bool]
    }
    class StatusUseCase {
        +run(service, sections) StatusReport
    }
    class ExecutionContext {
        +deadline: Deadline
        +cancel_event: threading.Event
        +remaining() float
        +expired() bool
    }
    Ctx --> AppConfig
    Ctx --> RendererRegistry
    StatusUseCase --> Ctx
    StatusUseCase --> ExecutionContext
    ManifestContract --> ServiceManifest
```

**Матрица портов (уточнение ADR-002; закрытый список 8 сохраняется):**

| Порт | Метод (новая сигнатура) | Результат | Ключевое правило |
|---|---|---|---|
| `ServiceDiscovery` | `list_services(ctx) -> list[ServiceRef]` | `list[ServiceRef]` или `PlatformError(config_not_found)` | missing/unreadable mandatory root → `config_not_found` (exit 3), не пустой список |
| | `list_manifests(ctx) -> list[tuple[ServiceRef, ServiceManifest]]` | success/partial при пропуске битых | битый манифест не теряет остальные |
| | `manifest_issues() -> list[ManifestIssue]` | `ManifestIssue(ref, code, detail)` | коды/детали сохраняются |
| | `catalog(ctx) -> ServiceCatalog` | `ServiceCatalog` | URL/env-placeholder по M7 |
| `DockerReader` | `container_facts(ctx) -> SourceOutcome[list[ContainerFact]]` | ps+inspect без stats | отказ stats не уничтожает факты |
| | `service_stats(matches, ctx) -> SourceOutcome[list[ResourceRow]]` | stats отдельно | `ResourceRow` поля `None` при деградации |
| | `engine_info() -> DependencyStatus` | `failure_kind`, `http_status`, `note` | `PermissionError` → typed `docker_unavailable` |
| `CaddyReader` | `routes(ctx) -> SourceOutcome[list[CaddyRoute]]` | missing/unreadable conf.d → `unavailable`; пустой каталог → `empty`; нечитаемый файл → `partial` | `CaddyRoute.origin/kind` |
| `MasterGateway` | `info(ctx) -> MasterInfo` | `http_status`, `failure_kind` | report-модель, всегда exit 0 |
| | `health_snapshot(ctx) -> SourceOutcome[HealthSnapshot]` | 404 → `unavailable` (`unknown/http_non_2xx`, reason `404`); transport → `transport_unreachable`/`timeout` | нет маскировки под успех |
| | `last_backups(ctx) -> SourceOutcome[list[BackupRow]]` | per-service отказ → `partial` + `failed_items`; перечисление/транспорт → `unavailable` | частичность не превращается в complete |
| `HealthProber` | `probe(target, ctx) -> HealthResult` | `failure_kind` | fallback-решение — в use case |
| `LockManager` | существующий контракт + `ExecutionContext` при необходимости | — | без изменения закрытого списка |
| `CacheStore` / `Journal` | существующие контракты | — | без расширения |

**`AppConfig`:** `make_app_config(project_dir, ...)` резолвит один раз; `services_root`
(`SERVICES_ROOT` env или `root / ops_config.services_path`), `core_root`
(`root / ops_config.core_path`, дефолт `_core`), `caddy_conf_d`
(`core_root/caddy/conf.d`), `locks_dir`, `cache_dir`, `user_config_path`, `user_prefs`.
Адаптеры получают `AppConfig` обязательным аргументом конструктора (без
`Optional[AppConfig]`); тесты могут переопределять явные пути именованными параметрами,
но не отсутствие конфига. Адаптеры не импортируют `legacy_cli`, не вызывают
`make_app_config`/`_resolve_config`, не читают `SERVICES_ROOT`/`OPS_PROJECT_ROOT` из env.

**`ExecutionContext`:** создаётся в начале каждой команды/use case до любых FS-операций:
`StatusUseCase.run`, `ValidateUseCase.run`, `InfoUseCase` и т.д. Адаптеры вычисляют
эффективный timeout `min(свой потолок, ctx.remaining())`; при `remaining() <= 0` сразу
возвращают `SourceOutcome.unavailable(failure_kind=timeout, reason="deadline expired")`
без I/O. `_await_one/_await_all`: проверка `expired()/cancel_event` до принятия future
(даже завершённого); ожидание с `timeout=remaining`; при таймауте/отмене —
`future.cancel()`, `shutdown(wait=False, cancel_futures=True)`; per-service циклы
проверяют контекст перед каждой итерацией.

**`StatusUseCase` (M5):** `--sections ''`/`,`/пробелы → `PlatformError(invalid_value)`/
`section_unknown` (exit 2), без `complete:true`; валидные секции дедуплицируются в
каноническом порядке; `ScopeSelection.explicit_service` — из наличия аргумента `service`;
`summary` — только по собранным данным; `sources` — outcome ≠ `not_queried`.

**Output boundary (ADR-009):** `build_ctx()` создаёт `RendererRegistry` и вызывает
`register_defaults(fmt=..., color_policy=..., compact=config.user_prefs.compact, ...)` +
регистраторы команд только из composition root; команды получают реестр через `Ctx`.
`UserPrefs.sections/deadline_s/stale_after_s/compact` и `--json/--no-color` применяются
в одном месте. `IncrementalStatus` выбирается композицией по TTY-политике для `status`.

**Argv preprocessing (`--project-dir`):**

| Вход | Результат |
|---|---|
| `--project-dir` в конце argv | `PlatformError(arg_missing)` (exit 2) |
| `--project-dir --json` (следнее значение начинается с `-`) | `arg_missing`/`invalid_value` (exit 2), `--json` не поглощается |
| `--project-dir=` (пустое значение) | `invalid_value` (exit 2), не `.` |
| `--project-dir PATH` (несуществующий каталог) | `invalid_value` (exit 2) на резолве корня |
| `--json/--verbose/--no-input/--yes/--no-color` в любой позиции | булев флаг, работает; `--json` ⇒ `no_input=true` |

**Exit-коды CLI:**

| Entrypoint | Контракт |
|---|---|
| `platform2` (`cli.py`) | Закрытый реестр §12.4: `0/1/2/3/4/130` (`code → exit` из `core/errors.py`), без изменений |
| `platform` (v1, `legacy_cli.py`) | Compat-адаптер `legacy_exit_code(exc)`: `cancelled → 130`; Click/Typer usage → `2`; остальные `PlatformError` → `1`; успех → `0`. JSON-ошибки v1 не печатает |

### 4.4 Master HTTP API и UI-callbacks (контракт)

**Изменения HTTP-контрактов:**

| Маршрут | Метод | Вход | Поведение | Ошибки (HTTP) |
|---|---|---|---|---|
| `/api/backups/{svc}/backup` | POST | `svc` (path), `{dry_run, reason}` | `BackupOperations.create(svc, principal, dry_run)`; auth обязательна | 400 invalid/disabled; 404 service_not_found; 409 operation_in_progress; 503 kopia_not_configured/kopia_unavailable; 502 kopia_failed; 504 timeout |
| `/api/backups/{svc}` | GET | `svc` | `list_snapshots(svc, principal)`; фильтр `status != deleted` | 404 service_not_found |
| `/api/backups/{svc}/restore/{snapshot_id}` | POST | `svc`, valid `snapshot_id`, `{target?, force?}` | `restore(snapshot_id, target, force, principal, service_name=svc)`; `svc` обязан совпасть с записью; целевой путь только из resolver | 400 path_traversal/invalid; 404 snapshot_not_found; 409 snapshot_deleted/snapshot_service_mismatch/operation_in_progress; 502/503/504 как выше |
| `/api/backups/snapshot/{snapshot_id}` | DELETE | `snapshot_id` | `delete(snapshot_id, principal)`; soft-delete записи | 404 snapshot_not_found; 409 snapshot_deleted/operation_in_progress; 502/503/504 |
| `/api/logs/service/{service_name}` | GET | `tail: int \| "all"` (отсутствует или `"all"` → все строки, `parse_tail_spec(None)` → `TailSpec.All`), `since?` | Парсинг `TailSpec`: отсутствует/`"all"` → `All`; `n>=1` → `Lines(n)`; `0`/отрицательное → 400 | 400 invalid; 404 service_not_found |
| `/api/logs/service/{service_name}/export` | GET | — | `LogOperations.export_logs(service, TailSpec.All, principal)`; непустой файл | 400; 404; 500 |
| `/api/tls/validate` | GET | `domain` | Публичный allowlist; без изменений | — |

**Требования к UI (NiceGUI):**

- Все `@ui.page` регистрируются через `authorized_page(...)`; каждый `on_click`,
  `on_change`, `table.on(...)`, `ui.on(...)` — через `authorized_callback(...)`.
- Таблица бэкапов хранит в строке/событии только `snapshot_id` (и отображаемые поля);
  полные данные строки перечитываются фасадом на сервере. Callback restore/delete
  принимает только `snapshot_id` (+ `target`/`force` для restore); `service_name` из
  клиента не авторитетен.
- `retention` из UI: `service_name` проверяется каталогом, `retention_days` — `1..3650`;
  значение применяется только к текущему запуску.
- Скрытие/disable кнопок — только UX; принуждение — на сервере.
- В `read_only` UI рендерит страницы без логина, но все мутации отклоняются
  `require_mutation` (403/ошибка события).

**Аудит:** каждая мутация фасада (`create`, `restore`, `delete`, `retention`, `export`,
`service.mutation`) пишет `AuditEvent` в логгер `master.audit` (структурный JSON, без
секретов/паролей/токенов); запись best-effort и не отменяет уже выполненную операцию.

### 4.5 Внешние MCP-контракты

MCP-серверов в проекте нет. Интеграционная поверхность ограничена: HTTP API Master,
внутренние NiceGUI callbacks/Socket.IO (не публичный API) и CLI entrypoints
`platform`/`platform2`. Таблица «MCP инструменты» не применима; контракты этих
поверхностей зафиксированы в §4.4 и §4.3.

---

## 5. Sequence-диаграммы

### 5.1 Мутация Master через единую границу доступа

```mermaid
sequenceDiagram
    autonumber
    participant UI as NiceGUI/Callback или HTTP API
    participant MW as MasterAccessMiddleware
    participant AG as AccessGuard
    participant OP as BackupOperations
    participant CAT as ServiceConfigCatalog
    participant RES as ServicePathResolver
    participant LOCK as OperationLocks
    participant GW as KopiaGateway
    participant REPO as BackupRepository
    participant AUD as AuditSink

    UI->>MW: HTTP-запрос / Socket.IO / callback
    MW->>AG: require_principal/require_session
    alt нет principal или read_only для мутации
        AG-->>UI: 401/403 или ошибка события
    else доступ разрешён
        AG-->>OP: Principal
        OP->>CAT: get_service(name)
        CAT-->>OP: ServiceConfig + backup.enabled
        OP->>RES: resolve_source / resolve_restore_target
        RES-->>OP: Path или path_traversal/source_empty
        OP->>LOCK: acquire([service, snapshot], timeout)
        alt lock занят
            LOCK-->>OP: operation_in_progress
            OP->>AUD: record(outcome=conflict)
            OP-->>UI: 409
        else lock получен
            OP->>GW: create/restore/delete/retention
            GW-->>OP: KopiaOutcome
            OP->>REPO: insert / mark_deleted / list
            OP->>AUD: record(principal, action, object, outcome)
            OP-->>UI: OperationResult / typed error
        end
    end
```

### 5.2 Восстановление по authoritative `BackupRecord` (H5)

```mermaid
sequenceDiagram
    autonumber
    participant UI as UI/API (только snapshot_id)
    participant OP as BackupOperations
    participant REPO as BackupRepository
    participant CAT as ServiceConfigCatalog
    participant RES as ServicePathResolver
    participant GW as KopiaGateway
    participant AUD as AuditSink

    UI->>OP: restore(snapshot_id, target?, force?, principal, service_name?)
    OP->>REPO: get_by_snapshot(snapshot_id)
    alt записи нет
        REPO-->>OP: None
        OP->>AUD: record(outcome=not_found)
        OP-->>UI: snapshot_not_found (404)
    else status = deleted
        REPO-->>OP: record(deleted)
        OP-->>UI: snapshot_deleted (409)
    else запись есть
        REPO-->>OP: record(service_name)
        alt передан service_name и не совпал
            OP->>AUD: record(outcome=denied)
            OP-->>UI: snapshot_service_mismatch (409), Kopia не вызывается
        else совпал или не передан
            OP->>CAT: get_service(record.service_name)
            OP->>RES: resolve_restore_target(service, target)
            RES-->>OP: target Path или path_traversal
            OP->>GW: restore_snapshot(snapshot_id, target)
            GW-->>OP: KopiaOutcome
            OP->>AUD: record(principal, backup.restore, snapshot_id, outcome)
            OP-->>UI: RestoreResult или typed error
        end
    end
```

### 5.3 Create/retention с lock и gateway

```mermaid
sequenceDiagram
    autonumber
    participant SCH as Scheduler/UI/API
    participant OP as BackupOperations
    participant CAT as ServiceConfigCatalog
    participant RES as ServicePathResolver
    participant LOCK as OperationLocks
    participant GW as KopiaGateway
    participant SH as kopia_backup.sh / kopia_restore.sh
    participant K as kopia (реальный или fake)
    participant REPO as BackupRepository
    participant AUD as AuditSink

    SCH->>OP: create(service, principal, dry_run) / retention(service, days, principal)
    OP->>CAT: get_service(service)
    alt сервис отсутствует или backup.disabled
        CAT-->>OP: ошибка
        OP-->>SCH: service_not_found / backup_disabled
    else конфиг валиден
        OP->>RES: resolve_source(service)
        alt source_not_found / source_empty
            RES-->>OP: KopiaOutcome ошибки
            OP-->>SCH: typed error, снапшот не создаётся
        else source непустой
            OP->>LOCK: acquire(("service", service), timeout)
            LOCK-->>OP: lock
            OP->>GW: create_snapshot / apply_retention
            GW->>SH: реальный bash-скрипт с env из builder
            SH->>K: kopia ... (argv без секретов)
            K-->>SH: JSON/ID или ошибка/зависание
            SH-->>GW: stdout ID / exit code
            GW-->>OP: KopiaOutcome (ok/timeout/kopia_failed/...)
            OP->>REPO: insert(created) / mark_deleted(deleted_ids)
            OP->>AUD: record(outcome)
            OP-->>SCH: OperationResult
        end
    end
```

### 5.4 Startup/watch sync проекции конфигурации

```mermaid
sequenceDiagram
    autonumber
    participant MAIN as startup/watch
    participant DISC as ServiceDiscovery
    participant CAT as ServiceConfigCatalog
    participant PROJ as ConfigProjection (SQL)
    participant CAD as CaddyManager

    MAIN->>DISC: scan_all()
    DISC-->>MAIN: нормализованные манифесты + issues
    MAIN->>CAT: sync(manifests)
    CAT->>PROJ: BEGIN
    PROJ->>PROJ: upsert services (FS wins)
    PROJ->>PROJ: replace routing_configs / health_configs / backup_configs
    PROJ->>PROJ: delete services, отсутствующих в FS
    alt ошибка транзакции
        PROJ-->>CAT: rollback
        CAT-->>MAIN: SyncReport(error), прежняя проекция сохранена
    else успех
        PROJ-->>CAT: commit
        CAT-->>MAIN: SyncReport(created, updated, deleted, unchanged)
    end
    MAIN->>CAD: regenerate_all(manifests)
    Note over MAIN: backup_records и legacy-таблицы не изменяются
```

### 5.5 Scheduler tick: детерминированный due, раздельные create/retention

```mermaid
sequenceDiagram
    autonumber
    participant LOOP as backup_schedule_loop
    participant RUN as ScheduledBackupRunner
    participant ST as SchedulerStateStore
    participant CAT as ServiceConfigCatalog
    participant OP as BackupOperations
    participant LOCK as OperationLocks
    participant AUD as AuditSink
    participant NOT as Notifier

    LOOP->>RUN: run_tick(now_utc)
    RUN->>CAT: list_services()
    CAT-->>RUN: конфигурации backup (enabled, schedule, retention_days)
    RUN->>ST: reconcile(configured fingerprints, now_utc)
    ST-->>RUN: baseline для новых/изменённых сервисов = now_utc
    RUN->>RUN: due = last_fire(now_utc) in (last_processed_at, now_utc]
    loop каждый due-сервис (не более max_concurrency задач)
        RUN->>ST: skip, если in_flight
        RUN->>OP: create(service, principal="scheduler", dry_run=False)
        OP->>LOCK: acquire(("service", name), timeout_s=0)
        alt lock занят
            LOCK-->>OP: operation_in_progress
            OP-->>RUN: skipped_lock_busy + audit
        else операция завершена
            OP->>AUD: record(create, outcome)
            OP-->>RUN: OperationResult
            RUN->>ST: last_processed_at=now; last_success_at только при ok
            opt create успешен
                RUN->>OP: retention(service, catalog.retention_days, principal="scheduler")
                OP->>AUD: record(retention, outcome)
                OP-->>RUN: RetentionReport/ошибка (не меняет успех create)
            end
        end
        opt ошибка
            RUN->>NOT: safe_notify (ошибка notifier изолирована)
        end
    end
    RUN->>RUN: backoff цикла только при ошибке каталога/цикла; cancel_all → kill дочерних
```

### 5.6 CLI `status`: deadline, outcomes, fallback

```mermaid
sequenceDiagram
    autonumber
    participant CMD as StatusUseCase
    participant CTX as ExecutionContext
    participant FS as ServiceDiscovery
    participant DOCK as DockerReader
    participant CAD as CaddyReader
    participant MASTER as MasterGateway
    participant PROBE as HealthProber

    CMD->>CTX: new_deadline() в начале run (до FS)
    CMD->>FS: list_services(ctx) / list_manifests(ctx)
    alt mandatory root отсутствует
        FS-->>CMD: PlatformError(config_not_found, exit 3)
    else каталог прочитан
        par параллельные источники с остатком бюджета
            CMD->>DOCK: container_facts(ctx)
            DOCK-->>CMD: SourceOutcome[list[ContainerFact]]
        and
            CMD->>CAD: routes(ctx)
            CAD-->>CMD: SourceOutcome[list[CaddyRoute]] (unavailable/empty/partial/success)
        and
            CMD->>MASTER: health_snapshot(ctx) / last_backups(ctx)
            MASTER-->>CMD: SourceOutcome (partial с failed_items)
        and
            CMD->>PROBE: probe(target, ctx)
            PROBE-->>CMD: HealthResult(failure_kind)
        end
        alt primary FAILING и failure_kind in {transport_unreachable, timeout}
            CMD->>PROBE: probe(fallback, ctx)
            PROBE-->>CMD: HealthResult
        else primary http_non_2xx или истёк deadline
            CMD-->CMD: fallback не вызывается / результат отклонён
        end
        CMD->>DOCK: service_stats(matches, ctx) (отдельный вызов)
        DOCK-->>CMD: SourceOutcome[list[ResourceRow]]
        CMD-->>CMD: секции по маппингу outcome → SectionState
    end
```

---

## 6. План миграции и backfill

### 6.1 Порядок startup Master

1. `db_manager.create_tables()` — создать отсутствующие таблицы (схема не расширяется).
2. Инициализация auth-провайдера, `AccessGuard`/`AuditSink`, settings/`KopiaConnectionConfig`.
3. `ServiceDiscovery.scan_all()` — нормализация манифестов (effective visibility до валидации).
4. `ServiceConfigCatalog.sync(manifests)` — транзакционный upsert/backfill (одна транзакция).
   Ошибка → rollback, лог/readiness, прежняя проекция сохраняется; операции с
   отсутствующим сервисом завершаются typed «сервис не найден», без создания строки «на лету».
5. `KopiaGateway`/`BackupRepository`/`BackupOperations`/`LogOperations` — DI в `app.state`.
6. `CaddyManager.regenerate_all(manifests)` — после sync (и с fail-closed path guard).
7. Запуск фоновых задач `health_check_loop`, `watch_services_changes`,
   `backup_schedule_loop` (только после `scan_all()` + `Catalog.sync()` и DI фасада;
   нерабочий fallback `app.state.backup.schedule_loop` удаляется; при отсутствии
   Kopia-конфига цикл стартует, но операции возвращают typed `not_configured` без
   падения) и только затем приём запросов; watcher после каждого `scan_all()` вызывает
   sync синхронно с перегенерацией Caddy (debounce).
8. `BackupRepository` получает `session_factory` и открывает короткоживущую
   `AsyncSession` на операцию; общий `AsyncSession` из `app.state` не используется ни
   API/UI, ни планировщиком.

### 6.2 Таблица backfill/reconciliation (X8)

| Сценарий | Действие | Ожидаемый результат |
|---|---|---|
| Fresh DB, есть FS-манифесты | `upsert` всех сервисов и дочерних конфигов | `Service`/`BackupConfig` созданы; `run_backup` работает без ручных строк |
| Existing DB, строка совпадает с FS | `unchanged` | строки не изменяются |
| Existing DB, строка `Service`/`BackupConfig` расходится с FS | перезапись значениями FS + warning в лог | FS побеждает; `SyncReport.updated` |
| Existing DB, сервис есть в SQL, но удалён с FS | удалить `Service` и дочерние строки + warning | проекция без «призрака»; `BackupRecord` сохранены |
| Existing DB, у сервиса изменился `retention_days` | обновить `backup_configs.retention` из FS | планировщик/UI видят новое значение |
| Existing DB, в манифесте есть `kopia_policy` | принять без ошибки, warning `backup.kopia_policy is deprecated and ignored` | поведение не меняется; в SQL не пишется |
| Повторный `sync` с теми же манифестами | upsert без изменений | `SyncReport.unchanged`, строки не меняются |
| Ошибка транзакции sync | `rollback` | прежняя проекция сохранена; лог/readiness отражают ошибку |
| Сервис удалён, его `BackupRecord` есть | запись истории сохраняется | restore/delete по ID дают `snapshot_not_found`/`service_not_found` по правилам фасада |

### 6.3 Миграция семантики retention (M13)

| Было | Стало |
|---|---|
| `backup.retention_days` — UI-метка; `backup.kopia_policy` — «фактическое хранение» в docs | `backup.retention_days` — единственная семантика `1..3650`; `kopia_policy` deprecated/ignored + warning |
| `enforce_retention` вызывает `kopia_policy.sh --prune --keep-within` (неподдерживаемые флаги, без Kopia env) | `KopiaGateway.apply_retention`: list → cutoff `now_utc - retention_days` → удалить старые, кроме самого свежего → `RetentionReport` |
| `BackupRecord` хранит `retention_days` на момент создания | сохраняется историческая метка; значение из UI применяется только к текущему запуску и не меняет `service.yml`/`BackupConfig` |
| `kopia_policy.sh` вызывается в runtime | вне runtime-пути; deprecated в документации (файл не вызывается менеджером) |

### 6.4 Политика rollout/отката

- Правки Master/Caddy/CLI идут stacked PR/фазами; до Фазы 4 merge/T7/rollout заморожены.
- Staging-прогон (fresh DB и existing DB) является обязательным gate до merge/rollout;
  staging-харнесс с живой Kopia — внешняя зависимость, готовится в Фазе 0.
- Схема SQLite не меняется → откат кода не требует отката схемы; backfill идемпотентен
  и повторяется на старте. `BackupRecord` со статусом `deleted` совместим с текущими
  читателями (статус — строка).

---

## 7. Конфигурация и ENV

### 7.1 Master

| Переменная | Дефолт | Назначение / правило |
|---|---|---|
| `MASTER_UI_AUTH_MODE` | `required` | `required` — логин обязателен; `read_only` — страницы без логина, все мутации запрещены (fail-closed); при недоступном auth-провайдере фактически `read_only` |
| `KOPIA_HOST` | host из `KOPIA_SERVER_URL`, иначе `kopia` | Адрес Kopia-сервера |
| `KOPIA_PORT` | port из `KOPIA_SERVER_URL`, иначе `51515` | Порт Kopia-сервера |
| `KOPIA_USER` | `admin` | Пользователь Kopia-сервера |
| `KOPIA_SERVER_PASSWORD` | fallback на `KOPIA_REPOSITORY_PASSWORD` | Пароль Kopia-сервера; только env, не argv/логи |
| `KOPIA_REPOSITORY_PASSWORD` | — (обязателен для реальных операций) | Пароль репозитория; при `dry_run` допускается пустой |
| `KOPIA_REPOSITORY` | — | Путь/URL репозитория (инфо/диагностика) |
| `KOPIA_SERVER_URL` | — | Legacy/fallback источник host/port; менеджер больше не игнорирует |
| `KOPIA_TIMEOUT_CREATE_S` | `1800` | Timeout create; переопределяет `KopiaTimeouts.create_s` |
| `KOPIA_TIMEOUT_RESTORE_S` | `1800` | Timeout restore |
| `KOPIA_TIMEOUT_DELETE_S` | `300` | Timeout delete |
| `KOPIA_TIMEOUT_RETENTION_S` | `300` | Timeout retention (list+delete) |
| `KOPIA_LOCK_TIMEOUT_S` | `5` | Ожидание lock UI/API; планировщик ждёт 0 |
| `BACKUP_SCHEDULER_POLL_INTERVAL_S` | `60` | Интервал опроса планировщика (секунды) |
| `BACKUP_SCHEDULER_MAX_CONCURRENCY` | `2` | Максимум одновременно выполняемых scheduled-сервисов; долгий сервис не блокирует остальные/цикл |
| `BACKUP_SCHEDULER_BACKOFF_BASE_S` | `60` | Базовый backoff цикла при ошибке каталога/цикла (один sleep, экспонента) |
| `BACKUP_SCHEDULER_BACKOFF_MAX_S` | `300` | Потолок backoff цикла |
| `SERVICES_PATH` | `/services` (compose) | Корень сервисов; authoritative для путей бэкапа/restore |
| `BACKUP_PATH` | `/backups` | Системный temp/рабочие каталоги (при необходимости) |
| `SECRET_KEY` | — | Подпись UI-сессии (существующая валидация production) |
| `AUTH_PROVIDER` | `builtin`/`keycloak` | Существующий провайдер |

`KOPIA_*` читаются **только** при построении `KopiaConnectionConfig` в composition root;
методы/скрипты получают env из builder. `KOPIA_SERVER_PASSWORD` не должен попадать в
логи/argv.

### 7.2 platform-cli

| Источник | Ключ/переменная | Дефолт | Назначение |
|---|---|---|---|
| env | `SERVICES_ROOT` | — | Переопределение `services_root` (tests/dev); читается **только** в `make_app_config`, не адаптерами |
| env | `OPS_PROJECT_ROOT`, `OPS_CONFIG_PATH` | — | Существующий резолв корня/конфига; не читаются адаптерами |
| env | `PLATFORM_API_TOKEN` | — | Bearer-токен Master; только env |
| env | `PLATFORM_ENV`, `PLATFORM_SSL_VERIFY` | — | Существующие |
| ops-config | `services_path` | `services` | `AppConfig.services_root = root / services_path` (если env не задан) |
| ops-config | `core_path` | `_core` | `AppConfig.core_root`; `caddy_conf_d = core_root/caddy/conf.d` |
| user config | `status.sections`, `status.deadline`, `status.compact`, `health.stale_after` | `("services","health","problems")`, `2s`, `false`, `90s` | `UserPrefs` в `AppConfig`; передаются в рендеры |
| user config | пути XDG/runtime | существующие | Резолвятся в `AppConfig` (`locks_dir`, `cache_dir`, `user_config_path`) |

Новых обязательных ENV для CLI нет; поведение задаётся резолвленным `AppConfig`.

### 7.3 CI и staging

| Переменная/файл | Значение | Назначение |
|---|---|---|
| `.github/ci/master-test-baseline.txt` (или путь, зафиксированный в workflow) | 25 node ID известных падений | Baseline-политика: новые падения ломают CI; исправленные удаляются из baseline |
| `uv.lock` (`_core/platform-cli`) | — | CI: `uv sync --locked` / `uv run --frozen` |
| non-editable requirements | `pip freeze --exclude-editable` | `pip-audit --strict --requirement` |
| staging env (`STAGING_KOPIA_*`) | задаются харнессом | Адрес/пароли/репозиторий живой Kopia в staging; не коммитятся |
| staging volumes | fresh DB / existing DB fixture | Два прогона приёмки |

---

## 8. Файловая структура

### 8.1 Master / Caddy / скрипты

| Файл | Статус | Назначение |
|---|---|---|
| `_core/master/app/core/access.py` | новый | `Principal`, `AccessGuard`, `AuthMode`, обёртки страниц/callbacks |
| `_core/master/app/core/audit.py` | новый | `AuditEvent`, `AuditSink`, логгер `master.audit` |
| `_core/master/app/core/middleware.py` | новый | `MasterAccessMiddleware`, allowlist |
| `_core/master/app/application/backup_operations.py` | новый | `BackupOperations`, `OperationResult`/`OperationError` |
| `_core/master/app/application/log_operations.py` | новый | `LogOperations` |
| `_core/master/app/repositories/backup_repository.py` | новый | `BackupRepository`; session factory на операцию (без общего `AsyncSession`) |
| `_core/master/app/services/backup_scheduler.py` | новый | `ScheduledBackupRunner`, `SchedulerStateStore`, `DueDecision`, `SchedulerTick`, `CronSchedule`; детерминированный UTC due, catch-up, per-service задачи, backoff, cancel |
| `_core/master/app/services/config_catalog.py` | новый | `ServiceConfigCatalog`, `SyncReport` |
| `_core/master/app/repositories/config_projection.py` | новый | SQL-проекция/транзакционная замена |
| `_core/master/app/services/kopia/{connection,env_builder,gateway,runner,paths,locks,models}.py` | новые | `KopiaConnectionConfig`, builder, `KopiaGateway`/`KopiaCliGateway`, `SubprocessRunner`, `ServicePathResolver`, `OperationLocks`, `KopiaOutcome`/отчёты |
| `_core/master/app/services/tail_spec.py` | новый | `TailSpec` |
| `_core/master/app/services/routing_contract.py` | новый/выделенный | `Normalizer`/валидатор routing (совместно с golden-кейсами) |
| `_core/master/app/main.py` | изменён | middleware, authorized pages, DI фасада/каталога, startup sync; удаление legacy fallback `app.state.backup.schedule_loop`; scheduler после `scan_all()` + `Catalog.sync()`; корректная отмена/join фоновых задач |
| `_core/master/app/config.py` | изменён | `MASTER_UI_AUTH_MODE`, Kopia settings/таймауты, `KopiaConnectionConfig`-фабрика |
| `_core/master/app/core/security.py` | изменён | резолв `Principal` из `AuthProvider` (совместимый с существующим API) |
| `_core/master/app/core/events.py` | изменён | совместимый вход/реэкспорт scheduler; удаление `get_due_backup_services._last_run`, хрупкого окна 60s и прямых вызовов `KopiaBackupManager` |
| `_core/master/app/services/discovery.py` | изменён | нормализация/effective visibility до валидации, legacy/unknown-type, sync hook, issue details |
| `_core/master/app/services/caddy_manager.py` | изменён | `DomainSite`/`OwnedPathRoute`, fail-closed internal path |
| `_core/master/app/services/backup_models.py` | изменён | `kopia_policy` deprecated/ignored + warning; `retention_days` единственная семантика |
| `_core/master/app/services/kopia_backup_manager.py` | изменён | совместимый shim/перенос в gateway; без самостоятельного env/argv |
| `_core/master/app/services/log_manager.py` | изменён | `TailSpec` в `get_service_logs`/`export_logs` |
| `_core/master/app/services/docker_manager.py` | изменён | `get_logs(tail: TailSpec)` → Docker SDK `all`/`n` |
| `_core/master/app/api/routes/backups.py` | изменён | вызовы фасада, typed-маппинг, ID-only |
| `_core/master/app/api/routes/logs.py` | изменён | парсинг `TailSpec`, export через facade |
| `_core/master/app/api/routes/services.py` и др. | изменён при необходимости | чтение через каталог/фасад, без обхода |
| `_core/master/app/ui/backups_page.py` | изменён | authorized wrappers, ID-only события, retention через фасад, без `backup_data` |
| `_core/master/app/ui/logs_page.py` | изменён | authorized wrappers, `TailSpec` |
| `_core/master/app/ui/{main,services,service_detail}_page.py` | изменён | authorized_page/callback |
| `_core/master/app/ui/login_page.py` (или аналог) | новый | Минимальная форма логина/сессия |
| `_core/master/docker-compose.yml`, `docker-compose.dev.yml` | изменён | нет `8001:8000` в prod (`expose: ["8000"]`); dev `127.0.0.1:8001:8000` |
| `_core/caddy/templates/domain.caddy.j2` | изменён | guard для path-блоков |
| `_core/caddy/snippets/internal_only.caddy` | при необходимости | согласование guard-сниппета |
| `_core/backup/scripts/kopia_backup.sh`, `kopia_restore.sh` | изменён при необходимости | контракт env/argv; без секретов в argv; manifest ID в stdout |
| `_core/backup/scripts/kopia_policy.sh` | без runtime-использования | deprecated в документации |
| `_core/contracts/manifest/manifest-routing.schema.json`, `manifest-routing-cases.json` | новые | Repo-level контракт/golden |
| `_core/master/tests/...` | новые/изменённые | unit/integration/contract/staging-тесты; `tests/unit/test_backup_scheduler.py` переписан (B7: `ServiceManifest`/каталог, фиксированный UTC clock, реальный croniter, без патча глобального `asyncio.sleep`/bound-import, unit-матрица due, scheduler-cycle, fresh/existing DB); `tests/unit/test_backup_config.py` — 2 устаревших теста обновлены |
| `_core/master/tests/staging/{README.md,docker-compose.staging.yml,run_e2e.py,kopia/}` | новые | Staging-харнесс с живой Kopia |
| `_core/master/tests/contract/{fake-kopia,test_kopia_scripts_contract.py}` | новые | Contract-тест с фейковым `kopia` |
| `.github/workflows/master-ci.yml` | новый | CI-gate master/Caddy с baseline 5 |
| `.github/ci/master-test-baseline.txt` (или путь из workflow) | новый | Явный список 5 известных падений |

### 8.2 platform-cli

| Файл | Статус | Назначение |
|---|---|---|
| `_core/platform-cli/apps_platform/cli.py` | изменён | `build_ctx` с обязательным `AppConfig` во все адаптеры, registry, argv-валидация |
| `_core/platform-cli/apps_platform/config.py` | изменён | новые поля `AppConfig` (пути, `services_root`, `core_root`, `caddy_conf_d`, ...), `SERVICES_ROOT` только здесь |
| `_core/platform-cli/apps_platform/legacy_cli.py` | изменён | compat-адаптер `legacy_exit_code`; без JSON в v1 |
| `_core/platform-cli/apps_platform/core/models.py` | изменён | `SourceOutcome`, `OutcomeKind`, `FailureKind`, `ExecutionContext`, `ManifestIssue`, `CaddyRoute.origin/kind`, `Routing.AUTO_SUBDOMAIN`, provenance-поля |
| `_core/platform-cli/apps_platform/core/ports.py` | изменён | новые сигнатуры портов (outcome/ctx) |
| `_core/platform-cli/apps_platform/core/manifest_contract.py` | новый | `normalize`/`validate`/`resolve_env_placeholder` (общая логика с golden) |
| `_core/platform-cli/apps_platform/core/validators/manifest.py` | изменён | полный cross-field набор, issue codes/details |
| `_core/platform-cli/apps_platform/core/validators/caddy.py` | изменён | synthetic vs proxy, orphan-route |
| `_core/platform-cli/apps_platform/core/caddy_parse.py` | изменён | `origin`/`kind` |
| `_core/platform-cli/apps_platform/sources/filesystem.py` | изменён | `AppConfig`, нормализация/effective visibility, `ManifestIssue`, env resolver |
| `_core/platform-cli/apps_platform/sources/caddy.py` | изменён | `SourceOutcome`/`ctx`, conf.d матрица |
| `_core/platform-cli/apps_platform/sources/master.py` | изменён | `AppConfig`, outcome/partial/ctx, provenance |
| `_core/platform-cli/apps_platform/sources/docker.py` | изменён | `AppConfig`, outcome/ctx, stats отдельно, `PermissionError` typed |
| `_core/platform-cli/apps_platform/sources/probe.py` | изменён | `AppConfig`/`ctx`, `failure_kind` |
| `_core/platform-cli/apps_platform/sources/{locks,cache,journal}.py` | изменён | обязательный `AppConfig`, `ExecutionContext` при необходимости |
| `_core/platform-cli/apps_platform/commands/status.py` | изменён | deadline в начале, outcome-маппинг, provenance, M4–M7, explicit_service, renderer из Ctx |
| `_core/platform-cli/apps_platform/commands/service.py` | изменён | рендеры через registry, без глобальной мутации |
| `_core/platform-cli/apps_platform/commands/platform_ops.py` | изменён | info через Ctx/registry, `DependencyStatus`/paths |
| `_core/platform-cli/apps_platform/ui/renderers/{__init__,text,json}.py` | изменён | `RendererRegistry` вместо глобального `RENDERERS`, prefs/compact, новые поля |
| `_core/platform-cli/apps_platform/ui/renderers/registry.py` | новый (или в `__init__`) | Экземпляр реестра |
| `_core/platform-cli/docs/platform-cli-v2-spec.md` | изменён | Приложение B, §7.4, §11.2–§11.3, §12.2/§12.4 уточнения |
| `docs/reference/service-yml.md` | изменён | канонический routing, legacy, `kopia_policy`/`retention_days` |
| `docs/user-guide/backup.md` | изменён | retention-семантика, Kopia env, без `kopia_policy` как runtime; cron в UTC, catch-up политика, поведение при рестарте/нескольких сервисах |
| `.github/workflows/platform-cli-ci.yml` | изменён | `uv sync --locked`/`uv run --frozen`, strict non-editable audit, paths для contracts |
| `_core/platform-cli/tests/fixtures/support.py` | изменён | изоляция `SERVICES_ROOT`, `HOME`, proxy, XDG/runtime/config |
| `_core/platform-cli/tests/contract/...` (или `tests/contract_manifest.py`) | новые | Parity-тест golden Master↔CLI (может быть в `tests/`) |
| `_core/platform-cli/tests/...` | новые/изменённые | negative/regression, argv, outcomes, routing golden, registry, env isolation |
| `_core/master/tests/integration/test_routing_scenarios.py`, `test_full_deploy_cycle.py` | изменён | пути через `Path(__file__)`, fail fast (M11) |
| `_core/master/tests/unit/test_caddy_path_routes.py` | изменён | исправный mock reload, `RuntimeWarning` как ошибка |
| `AGENTS.md`, `_core/platform-cli/tests/README.md`, `docs/development/testing.md` | изменён | актуальные baseline/audit/тесты (docs debt) |

---

## 9. Верификационные контракты (вход для задач бэклога)

1. **Negative/regression на каждый High** (H1–H10): тест должен падать на исходном
   поведении и проходить после изменения; для security/integrity — обязательно
   негативный сценарий отказа (401/403/409, mismatch, пустой снапшот, отсутствие
   fallback при HTTP 500, истёкший deadline отклоняет завершённый future).
2. **Contract-тест Kopia:** реальные `kopia_backup.sh`/`kopia_restore.sh` и
   gateway-операции delete/list/retention запускаются с фейковым `kopia` на `PATH`
   (без monkeypatch `subprocess`): точный env/argv, отсутствие секретов в argv,
   парсинг manifest ID, ненулевой exit → typed error, timeout → kill + `timeout`,
   очистка temp, конфиг с другим host/port реально доходит до скриптов.
3. **Staging с живой Kopia:** fresh DB и existing DB → `create → list → restore →
   delete → retention → export`; непустой снапшот (файлы сервиса попали), реальное
   восстановление/удаление, scheduled path через тот же фасад; contract-тест не
   заменяет staging.
4. **Master↔CLI parity:** оба проекта читают `_core/contracts/manifest/manifest-routing-cases.json`;
   одинаковые canonical entries/коды диагностик на каждом кейсе; расхождение — красный CI.
5. **CI baseline:** master job допускает только 25 node ID из baseline-файла; любое
   новое падение — красный; исправленные записи удаляются из baseline.
6. **Планировщик (X9/B1–B7):** unit-матрица due на фиксированном UTC (daily не due в
   14:00; due в `02:00:00.000` и `02:00:00.500`; повторный тик — нет дубля; следующий
   день; every-minute ровно раз в минуту; смена schedule/enabled/удаление/невалидный
   cron; рестарт/пропущенный тик — без catch-up; UTC-граница); scheduler-cycle с
   моками `BackupOperations`/`ServiceConfigCatalog` (create+retention один раз; lock
   timeout → skip; ошибка одного сервиса не блокирует другие; retention не маскирует
   успех create; notifier изолирован; нет fallback `schedule_loop`; отмена/kill);
   fresh/existing DB scheduled path через фасад/каталог/`BackupRecord.retention_days`
   из манифеста; `test_backup_config.py` — 2 устаревших теста приведены к текущей
   модели (или классифицированы в baseline с обоснованием).
