# Архитектурные решения платформы (`docs/adr/`)

Каталог содержит платформенные ADR (Master, Caddy, platform-cli, контракты
между ними). Решения ниже приняты 2026-12-27 в рамках remediation-плана ветки
`platform-cli-v2` по
[сводному отчёту ревью](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md);
статус `accepted` означает, что вариант выбран и является входом для ТЗ и
бэклога (повторный выбор варианта разработчиком не требуется).

## Индекс новых ADR

| ADR | Решение (кратко) | Findings | Статус |
|---|---|---|---|
| [ADR-004](ADR-004-master-access-boundary.md) | Единая граница доступа Master: auth для HTTP API, NiceGUI-страниц и каждого Socket.IO/event callback; прикладной фасад операций вместо `app.state.*`; «клиент передаёт только ID, сервер загружает авторитетную запись»; сетевая политика (8001 не наружу); bounded login/read-only; principal + audit | H2, H5, X7 | accepted |
| [ADR-005](ADR-005-service-backup-source-of-truth-and-retention.md) | FS-манифест — авторитет для декларативных `Service`/`BackupConfig`; SQL — идемпотентная проекция с sync на startup/rescan/watch и backfill; `BackupRecord` — операционная история; `retention_days` — единственная семантика retention; `kopia_policy` — deprecated/ignored | H3, H4, M13, X8 | accepted |
| [ADR-006](ADR-006-kopia-integration-boundary.md) | Единый `KopiaConnectionConfig`/`KopiaGateway`; владелец путей из каталога/`SERVICES_PATH`; единый argv/env-контракт create/restore/delete/retention; таймауты/отмена; per-service lock; typed `KopiaOutcome`; `BackupOperations` с authoritative записью; contract-тест manager↔скрипты; `TailSpec` для экспорта логов | H3, H4, H5, M1, M13, X1–X6 | accepted |
| [ADR-007](ADR-007-cli-v2-port-contracts.md) | Composition root владеет `AppConfig` и обязательно передаёт его во все 8 адаптеров; `SourceOutcome<T>` на границе портов; `FailureKind` и health-fallback только для transport; сквозной `ExecutionContext`/deadline; provenance-поля (M4–M6, X11) | H6, H8, H9, H10, M4–M7, X11, X12 | accepted |
| [ADR-008](ADR-008-manifest-routing-contract.md) | Effective visibility до валидации; канонический `type: auto_subdomain` + legacy-нормализация; полный cross-field набор; единый repo-level контракт/golden Master↔CLI (spec-gate); владелец path-маршрута и internal-защита в модели/генераторе/шаблоне; `conf.d` missing → `unavailable`, пустой → `empty`; M7-диагностика | H1, H7, M2, M3, M7, X4, X13 | accepted |
| [ADR-009](ADR-009-cli-v2-output-argv-exit-codes.md) | Composition-owned `RendererRegistry` + `UserPrefs`/compact/`IncrementalStatus`; argv-валидация `--project-dir`; политика exit-кодов v1 (compat-адаптер `0/1/2/130`) vs v2 (`0/1/2/3/4/130`); typed `PermissionError`/`DependencyStatus` | M8, M9, X14 | accepted |

## Существующие ADR platform-cli

Остаются в силе (не перезаписываются); новые ADR их уточняют в указанных частях:

- [ADR-001: Модель исполнения platform CLI v2](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-001-runtime-model.md)
  — синхронное ядро + потоки. **Уточняется ADR-007:** deadline создаётся в
  начале `run` и передаётся в порты/адаптеры как `ExecutionContext`; остальные
  положения (синхронность, ThreadPoolExecutor, `--watch`) без изменений.
- [ADR-002: Composition и порты](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-002-composition-and-ports.md)
  — `Ctx`, закрытый список 8 портов. **Уточняется ADR-007/ADR-009:**
  `AppConfig` обязателен в конструкторах адаптеров (lazy-resolver удаляется),
  сигнатуры портов получают `ExecutionContext`, результат-контракт —
  `SourceOutcome<T>`; реестр рендереров принадлежит composition root.
- [ADR-003: Результат → рендер → ошибки](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-003-results-presenters-errors.md)
  — результаты/рендереры/ошибки. **Уточняется ADR-009:** реестр рендереров —
  экземпляр в `Ctx` (без глобального `RENDERERS`), `UserPrefs`/`compact`
  передаются в рендеры; закрытый реестр ошибок §12.4 не меняется.

## Принятые продуктовые развилки (чтобы не переоткрывать)

- **`conf.d` отсутствует** → источник `unavailable` (не `empty`, не
  `complete`); **пустой существующий `conf.d`** → успешный `empty`
  ([ADR-008](ADR-008-manifest-routing-contract.md), §7).
- **`kopia_policy`** → deprecated и игнорируется; единственная семантика
  retention — `retention_days` (снапшоты старше N дней удаляются, минимум один
  свежий хранится) ([ADR-005](ADR-005-service-backup-source-of-truth-and-retention.md),
  §4; исполнение — [ADR-006](ADR-006-kopia-integration-boundary.md), §7).
- **v1 exit-коды** → сохраняются через compat-адаптер для entrypoint
  `platform` (`0/1/2/130`); `platform2` использует §12.4 без изменений
  ([ADR-009](ADR-009-cli-v2-output-argv-exit-codes.md), §3).

## Риски реализации (из сводного отчёта, оценены)

| Риск | Влияние | Митигация в ADR/плане |
|---|---|---|
| Scope creep H2/H3 (bounded-фикс превращается в редизайн) | Срыв сроков P0 | Явные секции «Границы» в ADR-004/006; редизайн-пункты вынесены за scope |
| Пересечение горячих файлов (`discovery.py`, `kopia_backup_manager.py`, `commands/status.py`, `cli.py`) | Конфликтные диффы | Порядок фаз ниже; один владелец на файл; коммиты/stacked PR по фазам |
| Staging с живой Kopia — внешняя зависимость приёмки | Нельзя подтвердить E2E | Владелец харнесса назначается до Фазы 2; contract-тест с фейковым `kopia` покрывает дрейф контракта, staging — обязательный gate |
| Нет CI-gate для `_core/master/**` и `_core/caddy/**` | Регрессии ловятся вручную | Поднять gate с baseline-политикой 25 падений до P0-правок (Фаза 0/1) |
| Расхождение Master↔CLI повторится | H7/M3 рецидив | Repo-level golden-кейсы + parity-тест + spec-gate (ADR-008) |
| H7-enum/новые поля ломают существующие манифесты | Сервис пропадает из discovery | Нормализация legacy до валидации; невалидная запись отбрасывается, манифест не теряется целиком; rollout-тесты |
| `--project-dir`/env-конфликты и разные корни | Данные из чужого каталога | Один `AppConfig` в composition root; тесты конфликтующих источников (ADR-007) |
| Анонимные UI-события/WS остаются обходом | P0-безопасность | Единый `AccessGuard`, обёртки callbacks, негативные HTTP/WS-тесты (ADR-004) |
| Пустой снапшот/потеря данных при restore | P0-целостность | `ServicePathResolver`, проверка непустого источника, authoritative `BackupRecord`, staging E2E (ADR-006) |

## Порядок реализации (декомпозиция remediation-плана)

1. **Фаза 0 — рамки:** принять ADR-004…009; поднять CI-gate master/Caddy с
   baseline-политикой 25 падений; назначить владельца staging-харнесса с живой
   Kopia; investigator проверяет планировщик `app/core/events.py`
   (`get_due_backup_services`, X9).
2. **Фаза 1 — P0 security/integrity:** H1 + M2 одним проходом discovery
   (ADR-008); H2 (ADR-004); H5 в фасаде/менеджере (ADR-004/006); негативные
   HTTP/event-тесты.
3. **Фаза 2 — P0 backups E2E:** ADR-005 (каталог/синхронизация/backfill,
   `retention_days`, deprecated `kopia_policy`) + ADR-006 (connection/gateway,
   пути, timeout/lock, typed outcomes, retention, TailSpec, contract-тест);
   staging fresh/existing DB: create → list → restore → delete → retention →
   export + scheduled path.
4. **Фаза 3 — P1 контракты CLI:** ADR-007 (AppConfig, SourceOutcome, health
   taxonomy, ExecutionContext, M4–M7) + ADR-009 (registry, argv, v1 exit,
   PermissionError); H7/M3 golden-тесты Master↔CLI (ADR-008); CI-hardening
   M10–M12.
5. **Фаза 4 — повторный review и rollout:** regression-тесты на каждый High,
   CLI gates, master без новых падений относительно `main`, staging Kopia,
   Caddy adapt для public/internal/port; обновить baseline/docs; затем
   T7/rollout.

## Правила ведения

- Один ADR = одно архитектурное решение; старые ADR не удаляются — при замене
  меняется статус (`superseded`/`deprecated`) со ссылкой.
- Нумерация `docs/adr/` — платформенный уровень и независима от локальных ADR
  сервисов (например, `services/public/support/docs/adr/ADR-004-bridge-deployment-model.md`).
- Изменение закрытых enum/контрактов (типы routing, коды ошибок, exit-коды
  v2, схема манифеста) допускается только через обновление соответствующего
  ADR/спеки и контрактных golden-кейсов.
- Реализация решений — в ТЗ/бэклоге remediation-плана; этот каталог не
  содержит кода и не заменяет постановку задач.
