# ADR-009: Выходной registry, argv-валидация и совместимость exit-кодов platform-cli v2

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: уточняет [ADR-003](https://github.com/urfu-online/apps-service/blob/main/_core/platform-cli/docs/adr/ADR-003-results-presenters-errors.md);
  [ADR-007](ADR-007-cli-v2-port-contracts.md),
  [ADR-008](ADR-008-manifest-routing-contract.md)
- **Findings**: M8, M9 (три независимых корня, X14)
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

1. **M8 — output boundary вне composition root.** Глобальный
   `RENDERERS` (`apps_platform/ui/renderers/__init__.py`) мутируется
   командами (`cli.py:244-260`, `commands/service.py:174-180`,
   `commands/platform_ops.py:243-249`); локальные регистрации перезаписывают
   канонические рендереры. `UserPrefs.compact` не передаётся в рендереры
   (`status.py:936-945` / вызовы `register_defaults`), `IncrementalStatus`
   не подключён. Нарушается ADR-003 (реестр регистрируется в composition
   root) и ADR-002 (глобальный mutable state запрещён).
2. **M9 — три разных корня в одном Finding:**
   - **M9a — argv-валидация**: `extract_global_opts` (`cli.py:167-176`)
     принимает `--project-dir=` как `Path("")` → `.` и `--project-dir --json`
     поглощает `--json` как значение пути;
   - **M9b — v1 exit-коды**: `legacy_cli.py` (`:101-124`) теперь мапит ошибки
     через `PlatformError.exit_code` (§12.4 v2), из-за чего v1-контракт
     `0/1` (операционная ошибка → 1) превратился в `1→2/1→3`; 25 legacy-тестов
     ожидают v1-поведение;
   - **M9c — Docker `PermissionError`**: `DockerAdapter` (`sources/docker.py:156-207`)
     не типизирует `PermissionError` (нет доступа к docker.sock) как
     зависимость — он вылетает неожиданным исключением/`internal_error`
     вместо `DockerReader.engine_info()` / `docker_unavailable`.

Это продуктово-совместимостная развилка (v1 exit-коды), её нужно зафиксировать
до правок, чтобы не блокировать архитектурные изменения H6/H8.

## Решение

### 1. Единый composition-owned output registry (M8)

- Удаляется модульный глобальный `RENDERERS` как точка регистрации.
  Вводится `RendererRegistry` (экземпляр), создаваемый один раз в composition
  root (`build_ctx()`); `Ctx.renderers` хранит **этот** экземпляр.
- `register_defaults(...)` и рендереры команд вызываются **только** из
  composition root (в `cli._build_renderers`/`build_ctx`), не из команд и не
  из модулей при импорте. Команды получают реестр через `Ctx`, а не
  импортируют его.
- В рендереры передаются `UserPrefs` из `AppConfig` (`config.user_prefs`):
  `compact`, `sections` (дефолтные секции `status`), `deadline_s`,
  `stale_after_s`; `ColorPolicy`/`--no-color` и `--json` применяются в одном
  месте. `compact` реально влияет на текстовый рендер `StatusReport`.
- Подключается `IncrementalStatus` для интерактивного TTY-вывода `status`
  (в т.ч. `--watch`): рендерер/композиция выбирает incremental-путь по
  TTY-политике, а не команда «сама печатает».
- Тесты: два `Ctx` с разными форматами/`compact` не влияют друг на друга;
  команды не мутируют реестр; `--json`/`--no-color`/`compact` из prefs
  доходят до рендера; без рендерера типа — ошибка сборки `AssertionError`.

### 2. M9a — валидация argv общих опций

`extract_global_opts` (или его преемник) разбирает общие опции по явным
правилам:

- `--project-dir` требует следующее значение:
  - отсутствие значения (конец argv) → `PlatformError(code="arg_missing")`
    (exit 2);
  - следующее значение начинается с `-` (любая опция, включая `--json`) →
    `arg_missing`/`invalid_value` (exit 2), **никогда не поглощается** как
    путь;
  - `--project-dir=` с пустым значением → `invalid_value` (exit 2), не `.`;
  - несуществующий каталог → существующее `invalid_value` (exit 2) на
    резолве корня.
- Общие булевы флаги (`--json`, `--verbose`, `--no-input`, `--yes`,
  `--no-color`) работают в любой позиции; `--project-dir` не съедает
  последующий флаг. Покрывается табличными тестами argv (включая `--` и
  комбинации `--project-dir=...`, `--project-dir PATH`, конфликт с
  `OPS_PROJECT_ROOT` — см. ADR-007).

### 3. M9b — политика v1 exit-кодов (продуктовое решение)

**Выбрано: сохранить обратную совместимость v1 entrypoint `platform` через
compat-адаптер; v2 entrypoint `platform2` использует §12.4 без изменений.**

Конкретно:

- `platform2` (`apps_platform/cli.py`): exit-коды строго по закрытому реестру
  §12.4 (`0/1/2/3/4/130`, `code → exit` из `core/errors.py`), как сейчас.
- `platform` (v1, `apps_platform/legacy_cli.py` и вызываемые им v1-команды):
  добавляется граница совместимости `legacy_exit_code(exc: PlatformError)`:
  - `cancelled` → `130`;
  - ошибки разбора argv/usage от Click/Typer → `2` (поведение Click);
  - все остальные `PlatformError` (включая `config_not_found` (3),
    `service_not_found` (2), `docker_unavailable` (3), `snapshot_not_found`
    (2), `lock_busy` (3), `compose_failed`/`step_failed` (1), `invalid_value`
    (2), `internal_error` (1)) → **`1`**;
  - успех → `0`.
- Legacy-команды (`legacy_cli`, `commands/backups.py` в v1-вызовах) не
  печатают JSON-ошибки и не пробрасывают `PlatformError` в v2-boundary;
  compat-граница перехватывает и печатает сообщение в v1-формате.
- Следствия: существующие скрипты/cron/тесты v1 (`test_cli.py` ожидает
  `exit_code == 1` для ошибок API/выключенного бэкапа и т.п.) продолжают
  работать без смены контракта; 25 legacy-падений закрываются baseline-
  политикой без переписывания v1-семантики. Явное изменение v1-контракта
  (перевести v1 на §12.4) **не утверждается** в этом релизе.
- В документации фиксируется: v1 `platform` — `0/1/2/130` (совместимость);
  v2 `platform2` — `0/1/2/3/4/130` (§12.4).

### 4. M9c — `PermissionError` и typed dependency status

- `DockerAdapter` (и любой адаптер зависимости, работающий с сокетом/бинарём)
  перехватывает `PermissionError` при доступе к Docker (сокет/файл) и
  возвращает типизированный отказ:
  - в `DockerReader.engine_info()`/`container_facts()`/`service_stats()` —
    `SourceOutcome.unavailable`/`DependencyStatus(available=False,
    failure_kind=..., note="permission denied ...")` по контракту ADR-007;
  - в командах, требующих Docker как обязательную зависимость (`deploy`,
    `logs`, `diag server` и т.п.) — `PlatformError(code="docker_unavailable")`
    (exit 3) с причиной `permission denied`, без `internal_error`.
- `DependencyStatus` расширяется `failure_kind: FailureKind | None`
  (используется общий enum из ADR-007); `info` показывает причину
  (`note`) и остаётся exit 0 (отчёт).
- Тест: `PermissionError` на сокете/CLI → `docker_unavailable`/typed
  unavailable, не `internal_error`; для обязательной команды exit 3.

## Альтернативы

1. **Утвердить переход v1 на v2 exit-коды (§12.4) и обновить legacy-тесты.**
   Отклонено: ломает существующие скрипты/cron, завязанные на v1 `1`;
   violates принцип «Совместимость > Простота»; v1 и так выводится из
   эксплуатации, но compat-адаптер дешевле и обратим.
2. **Оставить v1-коды только для `backup`-команд, остальные перевести на v2.**
   Отклонено: дробный контракт труднее документировать и тестировать; v1
   entrypoint должен иметь единую семантику.
3. **Не валидировать argv вручную, отдать `--project-dir` Typer/Click.**
   Отклонено: общие опции должны работать в любой позиции (§7.4), а
   Click-обработка уже показала поглощение `--json` и `--project-dir=`;
   нужна явная preprocessing-валидация.
4. **Мапить `PermissionError` в `internal_error`.** Отклонено: это
   классифицированный отказ зависимости; `info`/`status` должны показывать
   причину, обязательные команды — exit 3 (`docker_unavailable`).
5. **Оставить глобальный `RENDERERS`, но чистить его между запусками/тестами.**
   Отклонено: глобальный mutable state запрещён ADR-002; конкурентные/
   вложенные контексты и тесты остаются хрупкими.

## Последствия

**Положительные**: output полностью принадлежит composition root; prefs и
compact реально применяются; argv-ошибки предсказуемы (exit 2, без случайного
`.`); v1-совместимость сохранена и зафиксирована; `PermissionError` даёт
понятный typed-отказ.

**Отрицательные**: появляется compat-адаптер в v1-слое (небольшая
дополнительная логика); v1 и v2 имеют разные таблицы exit-кодов — требуется
явная документация; команды лишаются права регистрировать рендереры (нужно
перенести регистрацию в composition root).

**Нейтральные**: `RENDERERS` как глобальный dict удаляется/становится
внутренним; `IncrementalStatus` подключается к TTY-пути; legacy-тесты остаются
валидными как контракт v1.

## Границы

**Минимальный bounded-фикс этого релиза:**

- `RendererRegistry` в `Ctx`/composition root, удаление глобальной
  регистрации из команд; проброс `UserPrefs`/`compact`/`sections`/цвета;
  подключение `IncrementalStatus` для TTY;
- argv-валидация `--project-dir`/`=`/пустого значения/следующего флага + тесты;
- v1 compat-адаптер exit-кодов (`legacy_exit_code`) и документация
  `platform` vs `platform2`; 25 legacy-тестов остаются контрактными;
- typed `PermissionError` в Docker-адаптере + `DependencyStatus.failure_kind`;
- обновление §7.4/§12.2/§12.4 спеки (уточнения, без изменения закрытого
  реестра).

**Редизайн вне scope:**

- унификация v1/v2 CLI и удаление legacy-слоя (P7);
- новые коды ошибок/изменение таблицы §12.4 без отдельного ADR;
- замена Typer/Click или переход на другой формат вывода;
- полноценный progress/UI-слой и интерактивный dashboard (Textual).

## Ссылки

- Findings: M8, M9, X14; сводный отчёт §2, §3, §5.4.
- Код: `_core/platform-cli/apps_platform/cli.py:150-240,244-260`,
  `apps_platform/ui/renderers/__init__.py`,
  `apps_platform/commands/service.py:174-180`,
  `apps_platform/commands/platform_ops.py:243-249`,
  `apps_platform/commands/status.py:936-945`,
  `apps_platform/legacy_cli.py:90-124`,
  `apps_platform/sources/docker.py:156-207`,
  `apps_platform/core/errors.py:34-61`,
  `apps_platform/config.py:323-403`,
  `tests/test_cli.py` (`TestBackupCommands` exit-контракт v1).
