# Сводный отчёт по ревью ветки `platform-cli-v2` — 2026-12-27

**Ветка:** `platform-cli-v2` (`878a676`, ahead 43)
**Итоговый вердикт:** **REQUEST CHANGES** — подтверждён ревьюером, tech-lead и двумя независимыми архитектурными разборами.
**Источники:**
- [`2026-12-27-platform-cli-v2-review.md`](2026-12-27-platform-cli-v2-review.md) — исходный отчёт ревьюера (H1–H10, M1–M13, Low, фактические проверки)
- [`2026-12-27-platform-cli-v2-tech-lead-assessment.md`](2026-12-27-platform-cli-v2-tech-lead-assessment.md) — оценка tech-lead, уточнения, два пропущенных Kopia-дефекта
- [`2026-12-27-platform-cli-v2-architect-review.md`](2026-12-27-platform-cli-v2-architect-review.md) — архитектурный разбор A
- [`2026-12-27-platform-cli-v2-architect-review-parallel-deepseek.md`](2026-12-27-platform-cli-v2-architect-review-parallel-deepseek.md) — независимый архитектурный разбор B
- [`2026-12-27-platform-cli-v2-architect-comparison.md`](2026-12-27-platform-cli-v2-architect-comparison.md) — сравнение разборов

**Статус документа:** сводка для принятия ADR и декомпозиции remediation-плана. Детали воспроизведений и фактические прогоны — в исходном отчёте ревьюера.

---

## 1. Краткий итог

- **Critical не подтверждено**, но P0-блокеры есть: безопасность UI/API и целостность restore, нерабочие end-to-end backups/retention/export, нарушение контрактов CLI v2.
- Зелёные unit-сьюты (CLI: 921 passed, 87.76% coverage; master: 190 passed / 25 failed, падения идентичны `main` 173/25) не покрывают эти сценарии.
- Оба независимых архитектурных разбора сошлись в вердикте, системных причинах и ключевых решениях.
- Ключевые архитектурные решения до кода: **auth/UI boundary**, **источник истины service/backup-конфига + Kopia boundary**, **контракты портов/routing CLI v2**.

---

## 2. Подтверждённые Findings ревьюера

### High — блокирующие

| ID | Суть | Где | Требуемый результат |
|---|---|---|---|
| **H1** | Internal `path` валидируется до установки effective visibility из каталога | `_core/master/app/services/discovery.py:188,311-313`; `_core/caddy/templates/domain.caddy.j2:9-20` | Effective visibility — вход модели до валидации; тесты на оба рассогласования YAML↔каталог |
| **H2** | Опасные UI-операции (create/restore/delete/retention/export) доступны без auth; Master опубликован `8001:8000` | `_core/master/app/main.py:275-281,516-548`; `ui/backups_page.py`, `ui/logs_page.py`; `docker-compose.yml:10-11` | Единая точка принуждения auth для страниц и каждого event callback; 8001 не наружу; негативные HTTP/event-тесты |
| **H3** | Backups не работают end-to-end: fresh DB без sync Service/BackupConfig; restore без `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD`; delete без repo config; плюс хардкод путей к сервисам (см. §3) | `kopia_backup_manager.py:77-85,104-111,268-276,279,305,436-445,488-495,559-577`; `main.py:128-130`; `discovery.py:394-439` | Единый source of truth service/backup config; единый Kopia connection/config; staging fresh-DB E2E |
| **H4** | `enforce_retention` вызывает `kopia_policy.sh --prune --keep-within` — скрипт не принимает эти флаги и не умеет prune; плюс не передаются Kopia env | `kopia_backup_manager.py:209-214`; `_core/backup/scripts/kopia_policy.sh:52-86,113-135`; `backups_page.py:542` | Реальная prune-семантика или поддерживаемый эквивалент; env/host; contract-тест manager↔script |
| **H5** | Restore ищет snapshot только по ID и берёт target service из клиентского `service_name` — cross-service подмена | `kopia_backup_manager.py:429-455`; `ui/backups_page.py:390-425`; также API-маршрут | Authoritative `BackupRecord` по ID; service из записи или строгое совпадение; UI/API передают только ID; негативный тест |
| **H6** | `--project-dir` не авторитетен: адаптеры независимо резолвят конфиг/root; discovery через legacy | `cli.py:232-240`; `sources/filesystem.py:257-274`; `sources/caddy.py:71-79`; `sources/master.py:282-291` | Один `AppConfig`/root из composition root во все адаптеры; удалить lazy-resolver |
| **H7** | CLI отвергает `type: auto_subdomain` и legacy `auto_subdomain: true`/`auto_subdomain_base` | `core/models.py:26-38`; `sources/filesystem.py:124-147`; спека Appendix B | Каноническая routing-модель + legacy-нормализация + обновление spec/ADR |
| **H8** | Отказ источников маскируется под успех: Caddy без `conf.d` → `[]`; Master backups пропускает failed per-service; отсутствующий обязательный `SERVICES_ROOT` → пустой список/exit 0 | `sources/caddy.py:56-77`; `commands/status.py:600-607,844-857,868-880`; `sources/master.py:247-278`; `sources/filesystem.py:237-245` | Типизированные исходы `success/empty/partial/unavailable`; missing mandatory root → `config_not_found`/exit 3 |
| **H9** | HTTP 500 на primary скрывается успешным fallback (fallback для transport-недоступности) | `commands/status.py:710-719`; `sources/probe.py` | Fallback только для классифицированной transport/non-reachability ошибки |
| **H10** | Deadline не сквозной: создаётся после FS-операций; completed future принимается после истечения; shutdown не отменяет running calls | `commands/status.py:245-260,354,397-398,634-646` | Deadline в начале `run`; проверка перед принятием result; остаток бюджета в порты/адаптеры; остановка циклов |

### Medium

| ID | Суть | Где | Требуемый результат |
|---|---|---|---|
| **M1** | Export логов создаёт пустой файл: `tail=0` в Docker SDK = 0 строк | `ui/logs_page.py:186`; `log_manager.py:180-185`; `docker_manager.py:253` | `TailSpec`/`"all"` без `tail=0`; тест непустого export |
| **M2** | `type: future` + `auto_subdomain: true` роняет весь manifest | `discovery.py:79-84,158-165` | Legacy bypass только без `type`; неизвестный type всегда warning+skip |
| **M3** | CLI validator пропускает запрещённые routing-конфигурации | `core/validators/manifest.py:213-233` | Полная cross-field валидация по типу, единая с Master |
| **M4** | Ошибка Docker stats уничтожает уже собранные ps/inspect facts; resources может стать complete после refusal | `sources/docker.py:110-125`; `status.py:381-395,860-865` | Stats деградирует отдельно; ресурсные поля `None`; учёт обоих результатов |
| **M5** | Status строит misleading scope/sources/summary; `--sections ''`/`,` дают `complete:true`; `single` вместо `explicit_service` | `status.py:177-180,264-280,354-415,534,608-610` | Разделить not-queried и успешный пустой результат; валидировать непустой selection; explicit_service |
| **M6** | Master errors и history теряют provenance: 404/transport/HTTP → `None`; history остаётся `direct_probe`/`stale=false` | `sources/master.py:219-278`; `status.py:722-732,830-841`; `ui/renderers/text.py:341-343` | Различать no-data/ошибку/partial; отдельные `history_source/observed_at/stale` |
| **M7** | Диагностика показывает ложные/неправдивые данные: placeholder URL; потеря reason `unknown`; synthetic site → ложный `orphan-route`; issue codes схлопываются в `invalid-yaml` | `sources/filesystem.py:197-226`; `status.py:591-600,735-763`; `core/caddy_parse.py:154-165`; `core/validators/caddy.py:63-75`; `core/validators/manifest.py:84-103` | Безопасный env-resolver/warning; сохранять reason/issue code; различать synthetic site и proxy route |
| **M8** | Composition root обходит канонические renderers и prefs; `compact` не передаётся; `IncrementalStatus` не подключён | `cli.py:244-260`; `commands/service.py:174-180`; `commands/platform_ops.py:243-249`; `commands/status.py:936-945` | Один composition-owned registry и output boundary; передавать prefs; подключить incremental TTY |
| **M9** | Ошибки аргументов/зависимостей нарушают контракт: `--project-dir=` → `.`; `--project-dir --json` съедает `--json`; v1 exit-коды 1→2/1→3; Docker `PermissionError` не типизирован | `cli.py:167-176`; `legacy_cli.py:101-124`; `sources/docker.py:156-207` | Валидация argv; сохранить v1 mapping или явно утвердить изменение; typed dependency status (три отдельных корня) |
| **M10** | Subprocess-тесты CLI наследуют `SERVICES_ROOT`, `HOME`, proxy — читают реальный каталог | `tests/fixtures/support.py:40-46,75-87` | Удалять эти переменные; изолировать HOME/XDG/runtime/config paths |
| **M11** | CI не использует `uv.lock`; integration-тесты содержат абсолютный `/projects/apps-service-opus/...` и неверный fallback | `.github/workflows/platform-cli-ci.yml:29,44,57`; `tests/integration/test_routing_scenarios.py:113-122`; `test_full_deploy_cycle.py:288-296` | `uv sync --locked`/`uv run --frozen`; пути через `Path(__file__)`; fail fast |
| **M12** | `pip-audit --skip-editable` без `--strict` ослаблен шире утверждённого skip | `.github/workflows/platform-cli-ci.yml:61-68` | Strict audit non-editable requirements: `pip freeze --exclude-editable` → `pip-audit --strict --requirement` |
| **M13** | `kopia_policy` принят моделью/документацией, но не существует в runtime; docs противоречат `retention_days` | `backup_models.py:22-29`; `docs/user-guide/backup.md:63-70,213-228` | Решение: deprecated + docs или реализация; единая семантика retention |

### Low / cosmetic

- **Caddy reload tests:** `tests/unit/test_caddy_path_routes.py:31-39` — AsyncMock `RuntimeWarning: never awaited`; reload не проверен. Патчить `reload_caddy`, включить `RuntimeWarning` в ошибки.
- **JSON schema test:** `tests/test_regressions_v1.py:143-144` — нет `path` в закрытом наборе, нет JSON-покрытия `domain + path`.
- **Docs debt:** `AGENTS.md`, `tests/README.md`, `docs/development/testing.md` — устаревшие baseline/audit/Playwright.
- **Whitespace:** `tests/integration/test_routing_scenarios.py:169`.

## 3. Дополнения, добавленные tech-lead и архитекторами

### Пропущенные Kopia-дефекты (подтверждены tech-lead по коду)

| ID | Суть | Где | Влияние |
|---|---|---|---|
| **X1** | `_copy_service_files()` и `dry_run_backup()` хардкодят `/projects/apps-service-opus/services/...` вместо `SERVICES_PATH`/`/services` | `kopia_backup_manager.py:279,305` | В default compose временная директория пуста → снапшот пустой даже после решения fresh-DB |
| **X2** | `enforce_retention()` не передаёт `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD` | `kopia_backup_manager.py:224-225` | Retention упадёт даже после реализации prune |
| **X3** | `dry_run_backup()` возвращает устаревшую команду с позиционными аргументами | `kopia_backup_manager.py:287` | Low, вводит в заблуждение |

### Дополнительные архитектурные находки разбора B

- **X4 — владелец path-маршрутов:** Caddy группирует path по domain (`path_routes_by_domain`), теряя сервис/visibility; защита internal держится на порядке директив Caddy (`handle` до `respond`), а не на инварианте модели/шаблона.
- **X5 — таймауты/отмена:** restore/delete/retention вызывают `communicate()` без timeout; `wait_for` есть только у `run_backup`.
- **X6 — конкурентность:** нет lock/очереди backup-операций между UI, планировщиком и API.
- **X7 — principal/audit:** auth закрывает доступ, но не фиксирует, кто выполнил привилегированную операцию.
- **X8 — backfill existing DB:** SQLite без миграций; переход к FS-источнику истины требует идемпотентной синхронизации/backfill существующих `Service`/`BackupConfig`.
- **X9 — планировщик:** `app/core/events.py:104-191` вызывает те же `run_backup`/`enforce_retention`; `get_due_backup_services` подозрителен по логике `now/next_run/last_run` — гипотеза для investigator; scheduled path должен входить в acceptance.
- **X10 — N+1/частичность Master API:** `last_backups` делает запрос на сервис и маскирует частичный отказ; влияет на H8/H10; контракт API (батч/partial) зафиксировать.
- **X11 — модель provenance/причины:** нужны поля `failure_kind` у `HealthResult`, origin у `CaddyRoute`, reason у `ServiceStatusRow`, отдельный источник истории Master, сохраняемый issue code; решение по env-placeholder URL.
- **X12 — конфигурация путей/переменных:** `SERVICES_ROOT` читается адаптером, а должен уйти в `AppConfig`; `KOPIA_SERVER_URL` из compose не используется менеджером.
- **X13 — продуктовое решение H8:** отсутствие `conf.d` — явное состояние `empty` vs `unavailable` (не маскировать под `complete`); зафиксировать в ADR/плане.
- **X14 — M9 — три разных корня:** (1) argv-валидация; (2) v1 exit-коды; (3) `PermissionError` в Docker-адаптере. Решение по v1 exit-кодам — отдельное продуктовое, не блокирует два других.

## 4. Системные архитектурные причины (сводно)

1. **Два источника истины и поздняя нормализация:** effective visibility присваивается после валидации (H1); FS-манифесты vs SQL `Service`/`BackupConfig` без владельца и sync (H3.1, M13); `kopia_policy` без runtime-потребителя.
2. **In-process UI — вторая точка входа вне auth:** FastAPI dependency не распространяется на NiceGUI; UI ходит в `app.state.*`; клиентские `e.args` принимаются как авторитетные (H2, H5); обратная зависимость presentation → composition root.
3. **Слой Kopia без порта:** каждый метод собирает connection/env/argv сам; разные таймауты; нет contract-теста; god-object; хардкод путей; нет lock/идемпотентности (H3.2–H3.3, H4, H5, M13, X1–X6).
4. **Composition root CLI не владеет конфигом и выводом:** адаптеры имеют lazy `make_app_config()`/legacy-делегаты; дублирование резолва root; глобальный `RENDERERS`; `legacy_cli` `lru_cache`/human-print/`typer.Exit` (H6, M8, M9, M10).
5. **Контракт деградации источников не типизирован:** порты возвращают `T | sentinel`, use case угадывает состояние по truthiness; нет failure taxonomy probe; deadline не является сквозным execution context (H8, H9, H10, M4–M7).
6. **Routing/visibility дублируется между Master и CLI без spec-gate:** две модели/валидатора, разные наборы правил, legacy-миграция конфликтует с unknown-type filter; спека расходится с runtime (H1, H7, M2, M3, M7, X4).
7. **Тестовый/CI контур:** master/Caddy не покрыты CI; baseline 25 падений без triage; CLI CI не locked и audit ослаблен; fixture env не изолирован (M10–M12).

## 5. Архитектурные решения (ADR до кода)

### Блокирующие решения

1. **Auth/UI boundary Master** (H2/H5, X7):
   - единая точка принуждения auth для HTTP API, NiceGUI-страниц и каждого Socket.IO/event callback;
   - UI вызывает прикладной фасад, а не `app.state.*`; клиент передаёт только ID, сервер загружает авторитетную запись;
   - Master не публикует 8001 наружу;
   - до готовности login — явный read-only/disable опасных операций, не открытый UI;
   - audit/principal для мутаций.

2. **Источник истины service/backup-конфига и Kopia boundary** (H3, H4, H5, M1, M13, X1–X6, X8):
   - FS-манифест (`service.yml` + local override) — источник декларативного `Service`/`BackupConfig`; SQL — идемпотентная проекция с sync при startup/rescan/watch и backfill; `BackupRecord` — операционная история;
   - `KopiaConnectionConfig`/порт: единые host/password/repository config/таймауты/пути из `SERVICES_PATH` для create/restore/delete/retention;
   - `BackupOperations` владеет инвариантами restore/delete/retention; lock/очередь на сервис;
   - retention: единая политика (`retention_days` → prune/keep-within); `kopia_policy` — deprecated + docs либо реализован;
   - contract-тест manager↔bash-скрипт без мока subprocess; M1 `TailSpec`.

3. **Контракты platform-cli v2 и routing** (H6–H10, H1, H7, M3–M9):
   - `AppConfig` резолвится один раз composition root и инжектится во все адаптеры; `SERVICES_ROOT` в AppConfig; адаптеры не импортируют legacy-резолверы;
   - `SourceOutcome` (`not_queried/success/empty/partial/unavailable` + причина + observed_at) на границе портов;
   - health failure taxonomy (`transport_unreachable`/`timeout` vs `http_non_2xx` vs `unknown`/`not_configured`), fallback только transport;
   - `ExecutionContext` с deadline создаётся в начале `run`, остаток передаётся в порты/HTTP/subprocess/probe;
   - единая нормативная routing-модель Master↔CLI: `auto_subdomain` + legacy-нормализация, полный cross-field набор; closed enum только через обновление spec/ADR;
   - один composition-owned output registry, prefs/compact и incremental TTY;
   - `conf.d` missing: явное `unavailable`/`partial` (не `complete`) либо зафиксированное `empty` по продуктовому решению;
   - v1 exit-коды: сохранить через compat-адаптер или явно утвердить изменение; `PermissionError` → typed dependency status.

### Дополнительные контрактные уточнения

- M9 разбить на три независимых пункта; v1 exit-коды — продуктовое решение, принимаемое параллельно.
- Проверить планировщик (`events.py`) до включения scheduled path в acceptance (investigator).
- Master API `last_backups`: зафиксировать частичность/батч-контракт в рамках H8/H10.
- Backfill существующего `master.db` и совместимость существующих установок — часть ADR по источнику истины.

## 6. План remediation (сводный)

### Фаза 0 — рамки и решения
- Заморозить merge/T7/rollout до закрытия P0.
- Принять ADR: auth/UI, source of truth + Kopia, CLI contracts/routing.
- Поднять CI-gate для `_core/master/**` и `_core/caddy/**` с явной baseline-политикой 25 падений (в начале, не в конце).
- Зафиксировать bounded-объём для H2/H3 (минимальный безопасный фикс vs редизайн) и владельца staging-харнесса с живой Kopia.

### Фаза 1 — P0 security/целостность
- **H1 + M2** (один проход по discovery): нормализация effective visibility до валидации; legacy bypass только без `type`; тесты оба рассогласования, `internal + path`, unknown+legacy.
- **H2:** auth-точка для страниц и callbacks + прикладной фасад + ограничение 8001; негативные HTTP/event-тесты.
- **H5:** authoritative record по ID в менеджере/домене; UI/API — только ID; cross-service negative test.

### Фаза 2 — P0 backups end-to-end
- **H3 + X1 + X5 + X6 + X8:** source of truth/синхронизация/backfill; единый путь `SERVICES_PATH`; Kopia connection/config; таймауты; lock/очередь.
- **H4 + X2:** реальный prune/поддерживаемый эквивалент; env/host; решение по M13/`kopia_policy`; contract-тест manager↔script.
- **M1:** `TailSpec`/`tail='all'`; непустой export.
- **Acceptance:** staging fresh DB (и existing DB) → create → list → restore → delete → retention → export; scheduled path; проверка непустого снапшота.

### Фаза 3 — P1 контракт CLI
- **H6:** единый `AppConfig`/root во все адаптеры; удалить lazy-resolver; `SERVICES_ROOT` в конфиг; тесты конфликтующих `--project-dir`/env.
- **H7 + M3:** единая routing-модель/валидация, legacy-нормализация, golden Master↔CLI, обновление spec/ADR.
- **H8:** `SourceOutcome` на портах; отсутствие обязательного root → exit 3; `conf.d`/partial Master не маскируются.
- **H9:** failure taxonomy probe и fallback только transport.
- **H10:** сквозной `ExecutionContext`/deadline, отмена per-service циклов.
- **M4–M9:** деградация stats, scope/sources/summary, provenance, диагностические данные, единый output registry/prefs, argv validation, v1 exit mapping, typed dependency status.
- **M11–M12:** locked install, strict non-editable audit, относительные fixture paths, изоляция env, RuntimeWarning как ошибка, JSON path schema.

### Фаза 4 — повторный review и rollout
- Regression-тесты на каждый High (negative tests обязательны).
- CLI gates, master без новых падений относительно `main`, staging Kopia, Caddy adapt для public/internal/port, негативные auth-тесты.
- Обновить baseline/docs, затем T7/rollout.

**Критический путь:** `H1/H2/H5 → H3/H4/M1 staging E2E → повторный review/merge`; CLI-контракт и CI-гейты — параллельно, но до merge.

## 7. Риски и открытые вопросы плана

- **Scope creep H2/H3:** без явного разделения bounded-фикса и редизайна фазы расползаются.
- **Пересечения файлов:** `discovery.py` (H1+M2), `kopia_backup_manager.py` (H3–H5), `commands/status.py` (H8–H10, M4–M7), `cli.py`/adapters (H6, M8, M9).
- **Staging Kopia** — обязательная внешняя зависимость приёмки без contingency.
- **CI-gate master/Caddy** нужен до P0-правок, иначе регрессии ловятся вручную.
- **H7 без spec-gate** повторит расхождение; **H3 «убрать SQL»** — необратимое решение ADR-класса.
- Открытые вопросы: наличие staging с живой Kopia; владельцы/исполнители пакетов; кто утверждает ADR; продуктовое решение по v1 exit-кодам; судьба `kopia_policy`; `conf.d` empty vs unavailable.

## 8. Фактические проверки (из отчёта ревьюера)

| Проверка | Результат |
|---|---|
| CLI pytest, Python 3.12.7 | 921 passed, coverage 87.76% (gate 60%) |
| CLI Ruff | check/format green |
| `pip-audit --skip-editable` | green; skip только editable `platform-cli` |
| Strict audit non-editable | green |
| Master HEAD | 190 passed / 25 failed |
| Master `main` | 173 passed / 25 failed / 1 skipped |
| Сравнение падений | 25 ID идентичны, новых нет |
| Working tree | tracked-изменений нет; только untracked-журналы (на момент ревью) |

Online-документация NiceGUI/pip-audit через Context7 была недоступна (`ECONNRESET`); проверки выполнены по локальному коду, runtime-репродукциям и `pip-audit --help`. Destructive restore/delete против реальной Kopia, production smoke и browser Socket.IO-клики не выполнялись — соответствующие Findings помечены как статические/dry-run.
