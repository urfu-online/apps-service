# ADR-007: Контракты портов platform-cli v2 — AppConfig из composition root, SourceOutcome, health failure taxonomy и сквозной ExecutionContext

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: уточняет [ADR-001](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-001-runtime-model.md),
  [ADR-002](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-002-composition-and-ports.md),
  [ADR-003](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-003-results-presenters-errors.md);
  [ADR-008](ADR-008-manifest-routing-contract.md),
  [ADR-009](ADR-009-cli-v2-output-argv-exit-codes.md)
- **Findings**: H6, H8, H9, H10, M4–M7, X11, X12 (M8/M9 — в ADR-009)
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

ADR-002 вводит `Ctx` и закрытый список из 8 портов, но реализация обходит
собственный контракт:

- `_default_adapters()` создаёт адаптеры без `AppConfig`
  (`apps_platform/cli.py:232-240`); `CaddyAdapter` и `MasterAdapter` лениво
  вызывают `make_app_config()` (`sources/caddy.py:71-79`,
  `sources/master.py:282-291`), а `FilesystemDiscovery` делегирует в
  `legacy_cli.get_config()`/`get_project_root()` и отдельно читает
  `SERVICES_ROOT` (`sources/filesystem.py:230-274`). Один запуск резолвит
  корень несколько раз; `--project-dir /good` может дать данные из `/bad`
  (H6). Импорт `legacy_cli` из адаптеров тянет v1-печать и `typer.Exit` в
  JSON-канал.
- Порты возвращают голые значения/`None`/`[]`, и use case угадывает исход по
  truthiness: `CaddyAdapter.routes()` при отсутствии `conf.d` возвращает `[]`
  (`sources/caddy.py:56-77`); `MasterAdapter.last_backups()` молча пропускает
  failed per-service (`sources/master.py:247-278`); отсутствие обязательного
  `SERVICES_ROOT` даёт пустой список/exit 0 (H8).
- Нет классификации отказа health-пробы: `HealthResult.reason` — свободная
  строка, `_run_probe` переключает fallback на любой `FAILING`
  (`commands/status.py:710-719`), включая HTTP 500 (H9).
- Deadline создаётся после обязательных FS-операций (`status.py:354`);
  `_await_one` может принять уже завершившийся future после истечения бюджета
  (`status.py:634-646`); `shutdown(wait=False)` не отменяет running calls
  (H10).
- M4: отказ `stats` внутри `container_facts` (`sources/docker.py:110-125`)
  уничтожает уже собранные ps/inspect-факты; M5: `single = len(scope) == 1`
  вместо `explicit_service`, пустой `--sections` даёт `complete: true`; M6:
  404/transport/HTTP схлопываются в `None`, history остаётся
  `direct_probe`/`stale=false`; X11: нужны поля причины/provenance
  (`failure_kind` у `HealthResult`, `origin` у `CaddyRoute`, `reason` у
  `ServiceStatusRow`, отдельный источник истории Master).

## Решение

### 1. Composition root владеет `AppConfig`, адаптеры получают его обязательно

- `AppConfig` резолвится **один раз** в `cli.build_ctx()` через
  `make_app_config(opts.project_dir, ...)` и передаётся во все адаптеры
  конструктором (обязательный параметр, без `Optional[AppConfig]`):
  `FilesystemDiscovery(config)`, `CaddyAdapter(config)`, `MasterAdapter(config)`,
  `DockerAdapter(config)`, `ProbeAdapter(config)`, `LocksManager(config)`,
  `CacheAdapter(config)`, `JournalAdapter(config)`. Тестам разрешено явно
  переопределять путь/`conf_d` через именованный параметр, но не отсутствие
  конфига.
- Из адаптеров удаляются: lazy `make_app_config()`, `_resolve_config()`,
  импорт `legacy_cli` (включая `_Exit = legacy_cli.typer.Exit`), чтение
  `SERVICES_ROOT`/`OPS_PROJECT_ROOT` из `os.environ`. Для `legacy_cli`
  остаётся единственная граница — v1 entrypoint; v2-адаптеры его не
  импортируют (архитектурный тест по AST/импортам).
- В `AppConfig` добавляются резолвленные пути/параметры, которыми пользуются
  адаптеры:
  - `services_root: Path` — `SERVICES_ROOT` (env, tests/dev), иначе
    `root / ops_config.get("services_path", "services")`;
  - `core_root: Path` — `root / ops_config.get("core_path", "_core")`;
  - `caddy_conf_d: Path` — `core_root / "caddy" / "conf.d"`;
  - `locks_dir`, `cache_dir`, `user_config_path` (если используются
    адаптерами) — тоже из `AppConfig`.
  Приоритет `--project-dir` остаётся авторитарным (§11.1); `SERVICES_ROOT`
  больше не читается адаптером в обход конфига.
- Матрица обязательности ФС (§11.2): `ServiceDiscovery` при отсутствующем/
  нечитаемом `services_root` (или нечитаемом корне) выбрасывает
  `PlatformError(code="config_not_found")` (exit 3), а не возвращает пустой
  список. Для `info` сохраняется `lenient`-режим отчёта (exit 0), но он не
  маскирует отсутствие root под «успешный пустой источник».
- Тесты: конфликтующие `--project-dir` и `OPS_PROJECT_ROOT`/`SERVICES_ROOT`
  дают одинаковый корень во всех адаптерах; ни один адаптер не вызывает
  `make_app_config`/`legacy_cli`; отсутствие root → exit 3.

### 2. `SourceOutcome<T>` на границе портов

В `core/models.py` вводится неизменяемый обобщённый outcome (или
`core/outcome.py`, реэкспорт из `models`):

```
OutcomeKind = NOT_QUERIED | SUCCESS | EMPTY | PARTIAL | UNAVAILABLE
SourceOutcome[T]:
    kind: OutcomeKind
    data: T | None
    reason: str | None            # человекочитаемая причина деградации
    failure_kind: FailureKind | None
    observed_at: datetime
    stale: bool = False
    failed_items: tuple[FailedItem, ...] = ()   # частичные отказы (например, сервисы Master)
```

Правила:

- `NOT_QUERIED` — источник не запрашивался (не путать с успешным пустым);
  на уровне секции это означает отсутствие секции/наблюдения;
- `SUCCESS` — успешный непустой результат (`data`);
- `EMPTY` — успешный пустой результат (например, каталог существует, но
  `.caddy`-файлов нет; у сервиса нет бэкапов) — **не** `unavailable`;
- `PARTIAL` — часть данных получена (`data`), часть нет (`failed_items`,
  `reason`) — секция `partial`;
- `UNAVAILABLE` — источник недоступен/не сконфигурирован (`reason`,
  `failure_kind`) — секция `unavailable`.

Сигнатуры портов (закрытый список 8 сохраняется; ADR-002 уточняется):

| Порт | Методы и outcome |
|---|---|
| `ServiceDiscovery` | без изменения списка методов; `list_services()`/`list_manifests()` возвращают данные либо `PlatformError(config_not_found)`; `manifest_issues()` возвращает структурированные `ManifestIssue(ref, code, detail)` (см. ADR-008); остальные чтения — `success/empty/partial` при пропуске битых манифестов |
| `DockerReader` | `container_facts(ctx) -> SourceOutcome[list[ContainerFact]]` (ps+inspect, без stats); `service_stats(matches, ctx) -> SourceOutcome[list[ResourceRow]]`; `engine_info() -> DependencyStatus` (расширяется `failure_kind`/`http_status` при необходимости) |
| `CaddyReader` | `routes(ctx) -> SourceOutcome[list[CaddyRoute]]` (missing/unreadable `conf.d` → `unavailable`, пустой существующий каталог → `empty`, нечитаемый отдельный файл → `partial`) — закреплено в ADR-008 |
| `MasterGateway` | `health_snapshot(ctx) -> SourceOutcome[HealthSnapshot]` (404/отсутствие роута — `unavailable` с `failure_kind=unknown/http_non_2xx` и reason «404»; transport → `transport_unreachable`/`timeout`); `last_backups(ctx) -> SourceOutcome[list[BackupRow]]` (отказ перечисления/транспорта → `unavailable`; отказ по отдельным сервисам → `partial` с `failed_items`); `info(ctx) -> MasterInfo`, расширенный полями `failure_kind: FailureKind | None`, `http_status: int | None` (report-модель, всегда exit 0) |
| `HealthProber` | `probe(target, ctx) -> HealthResult` с `failure_kind` (см. п.3) |

Маппинг outcome → секция в `commands/status.py`:

- `success`/`empty` → `SectionState.COMPLETE`; для `empty` в `Observation.note`
  фиксируется «источник пуст» (например, «снапшотов нет», «маршрутов нет»);
- `partial` → `SectionState.PARTIAL`, `data` сохраняется, `Observation` с
  причиной/`failed_items`;
- `unavailable` → `SectionState.UNAVAILABLE`, `data=None`, `Observation` с
  `reason`/`failure_kind`;
- `not_queried` → секция не строится/источник не попадает в `sources`.

`complete` отчёта = все запрошенные секции `COMPLETE`; `sources` включает
только реально запрошенные источники (outcome ≠ `not_queried`), с устойчивым
порядком. Ошибка обязательного источника (ФС) → `config_not_found` exit 3, а
не outcome. Partial Master по сервисам больше не маскируется под `complete`.

### 3. Health failure taxonomy; fallback только для transport

Вводится закрытый enum `FailureKind`:

- `transport_unreachable` — connection refused, DNS, нет сети, socket error;
- `timeout` — истёк timeout/deadline;
- `http_non_2xx` — цель ответила HTTP-кодом вне 2xx;
- `not_configured` — health не настроен/цель не определима (факт конфигурации);
- `unknown` — прочие/неразобранные случаи.

`HealthResult` получает поле `failure_kind: FailureKind | None` (`None` для
`ok`/`not_applicable`; `not_configured` для соответствующего состояния).
`ProbeAdapter` классифицирует причину: `ConnectionRefusedError`/`OSError`/
`socket.gaierror` → `transport_unreachable`; `socket.timeout`/`TimeoutError` →
`timeout`; HTTP-ответ вне 2xx → `http_non_2xx` (код сохраняется в `reason`);
TCP-отказ → `transport_unreachable`; отсутствие `path` →
`not_configured`; прочее → `unknown`.

Правило fallback (`_run_probe`): переходить на fallback-цель (published port)
**только** если primary вернул `state=FAILING` и
`failure_kind in {transport_unreachable, timeout}`. Для `http_non_2xx` fallback
не выполняется: сервис ответил, он жив, но нездоров — сохраняются primary
`state/reason/failure_kind`. Если fallback тоже выполнен и упал — итоговый
`reason` содержит обе причины, `failure_kind` — итогового отказа; тест:
primary HTTP 500 + живой fallback → не `ok`; primary connection refused +
живой fallback → `ok`.

### 4. `ExecutionContext` и сквозной deadline

Вводится `ExecutionContext` (`core/models.py`):

```
@dataclass(frozen=True)
class ExecutionContext:
    deadline: Deadline
    cancel_event: threading.Event = field(default_factory=threading.Event)
    def remaining(self) -> float      # 0 при отмене
    def expired(self) -> bool
```

- Контекст создаётся **в начале** каждой команды/use case (`StatusUseCase.run`,
  `ValidateUseCase.run`, и т.д.) — **до** любых FS-операций, чтения манифестов и
  сетевых вызовов, из `ctx.deadline_policy.new_deadline()`.
- Контекст передаётся во все I/O-порты (уточнение сигнатур ADR-002):
  `DockerReader.container_facts(ctx)`, `service_stats(matches, ctx)`,
  `CaddyReader.routes(ctx)`, `MasterGateway.health_snapshot(ctx)`,
  `last_backups(ctx)`, `info(ctx)`, `HealthProber.probe(target, ctx)`,
  `ServiceDiscovery` принимает ctx для проверки бюджета между чтениями
  каталогов.
- Адаптеры вычисляют эффективный таймаут `min(свой_потолок, ctx.remaining())`;
  при `ctx.remaining() <= 0` сразу возвращают `SourceOutcome.unavailable`
  (`failure_kind=timeout`, reason «deadline expired») без I/O. HTTP-клиент
  получает `timeout=remaining`, subprocess — `timeout=remaining`, probe —
  socket timeout `remaining`.
- `_await_one`/`_await_all`:
  - до ожидания: `if ctx.deadline.expired()` или `ctx.cancel_event.is_set()`
    → немедленный `timed_out`/`cancelled` outcome **даже если future уже
    завершён**;
  - ожидание — с `timeout=max(0, remaining)`; успешный результат принимается
    только если он получен в пределах бюджета;
  - при таймауте/отмене — `future.cancel()`, `pool.shutdown(wait=False,
    cancel_futures=True)`, адаптеры ограничены тем же ctx, поэтому не
    продолжают I/O бесконечно; per-service циклы проб и watch-тики проверяют
    `expired()/cancel_event` перед каждой итерацией и прекращают набор новых
    задач.
- Тесты: deadline создаётся до FS-чтений; уже завершённый future при истёкшем
  deadline отклоняется; `--sections`/probe-цикл останавливается при истечении;
  адаптер не делает I/O при нулевом остатке.

### 5. M4–M6 и provenance-поля (X11)

- **M4 (деградация stats):** `container_facts()` не вызывает stats; `stats`
  собирается отдельным вызовом `service_stats()`. Отказ stats → `resources`
  `unavailable`/`partial` с `ResourceRow` полями `None`, при этом факты
  ps/inspect (`services`/`health`/`problems`) остаются полными; `resources`
  не может стать `complete` после отказа stats.
- **M5 (scope/sources/summary):** в `ScopeSelection`/use case явный флаг
  `explicit_service` (входной аргумент присутствует), а не `len(scope) == 1`;
  `--sections ''`/`,`/пробелы → `PlatformError(invalid_value)`/`section_unknown`
  (exit 2), без «успешного complete: true»; валидные секции дедуплицируются в
  каноническом порядке; `summary` считается только по собранным данным;
  `sources` отражает outcome'ы (не только успехи).
- **M6 (provenance Master):** `HealthResult` получает `failure_kind`, а также
  отдельные поля истории `history_source: ObservationSource | None`,
  `history_observed_at: datetime | None`, `history_stale: bool` (наличие
  `history` из Master не делает результат `source=direct_probe` историческим).
  `Observation` расширяется `failure_kind`; 404/transport/HTTP различаются в
  `note`/`failure_kind`; `MasterInfo` — `http_status`/`failure_kind`.
- **X11:** `ServiceStatusRow` получает `reason: str | None` (причина
  `unknown`), `CaddyRoute` — `origin`/`kind` (см. ADR-008, M7). Изменения
  JSON-схем аддитивны (новые опциональные поля); `schema_version` остаётся 1,
  спека §7/§12.2 синхронизируется.

## Альтернативы

1. **Оставить `T | sentinel` и классифицировать исход в use case.** Отклонено:
   это и есть причина H8/H9/M4–M6; каждый новый источник повторяет ошибку;
   причина деградации теряется на границе порта.
2. **Пускай адаптеры бросают исключения при деградации.** Отклонено:
   опциональный источник не должен превращаться в ошибку команды; исключения
   остаются для программных ошибок и обязательного FS-отказа; outcome нужен
   для различения `empty/partial/unavailable`.
3. **Создавать deadline в каждой секции/источнике отдельно.** Отклонено:
   двойное бюджетирование и отсутствие сквозного контроля; спека §17.1
   требует общий бюджет на команду.
4. **Продолжать лениво резолвить `AppConfig` в адаптерах для «удобства
   тестов».** Отклонено: воспроизводит H6 и скрывает зависимость; тесты
   передают готовый `AppConfig`/fake.
5. **Fallback при любом FAILING.** Отклонено: HTTP 500 маскируется под
   успешный результат fallback-порта (H9).

## Последствия

**Положительные**: один корень во всех адаптерах; контракт деградации
типизирован и проверяем; H8/H9/H10 закрываются в одном месте; provenance
причин и истории сохраняется; M4/M5/M6 исправляются без хаков; JSON-схемы
становятся самодостаточными.

**Отрицательные**: меняются сигнатуры портов и всех адаптеров/fake'ов
(объёмный, но механический рефакторинг); `status.py` переписывается под
outcome; тесты требуют нового `AppConfig`/`ExecutionContext`; часть
поведения (empty ≠ unavailable, strict exit) меняется.

**Нейтральные**: список 8 портов и синхронное ядро (ADR-001) сохраняются;
deadline-проверки становятся детерминированнее (тестируемыми через fake
deadline).

## Границы

**Минимальный bounded-фикс этого релиза:**

- обязательный `AppConfig` в конструкторах 8 адаптеров; `services_root`/
  `caddy_conf_d` в `AppConfig`; удаление lazy-resolver/legacy-импортов/
  чтения env из адаптеров;
- `SourceOutcome` и `FailureKind`; обновление сигнатур портов и маппинга
  секций; missing mandatory root → `config_not_found`/exit 3; `conf.d` и
  Master partial по ADR-008/outcome-правилам;
- health taxonomy и fallback только transport; `ExecutionContext` со сквозным
  deadline и отменой future/циклов;
- M4/M5/M6 + provenance-поля; обновление спеки §11.2–§11.3/§7 и уточнение
  ADR-001/ADR-002/ADR-003 (deadline/конфиг/реестр — см. ADR-009);
- негативные/regression-тесты на H6/H8/H9/H10/M4/M5/M6.

**Редизайн вне scope:**

- новый список портов/отдельный HTTP-client порт, async/cancellation runtime
  вместо потоко-синхронного ядра (ADR-001 остаётся в силе);
- полноценная отмена/убийство потоков Python и внешних процессов за пределами
  timeout;
- батч-эндпоинты Master API и перераспределение provenance-контракта API;
- Textual dashboard и интерактивные watch-режимы сверх текущего контракта.

## Ссылки

- Findings: H6, H8, H9, H10, M4–M7, X11, X12; сводный отчёт §2, §3, §4, §5.3.
- Код: `_core/platform-cli/apps_platform/cli.py:232-260`,
  `apps_platform/config.py`,
  `apps_platform/core/models.py`,
  `apps_platform/core/ports.py`,
  `apps_platform/sources/filesystem.py`,
  `apps_platform/sources/caddy.py`,
  `apps_platform/sources/master.py`,
  `apps_platform/sources/docker.py`,
  `apps_platform/sources/probe.py`,
  `apps_platform/commands/status.py:219-417,634-732,840-880`,
  `_core/platform-cli/docs/platform-cli-v2-spec.md` §11.2, §11.3, §17.1.
