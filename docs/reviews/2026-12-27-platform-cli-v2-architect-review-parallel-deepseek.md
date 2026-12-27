# Независимый архитектурный разбор (parallel) — 2026-12-27

**Модель:** `openrouter/deepseek/deepseek-v4.1-flash-1214#max`
**Вход:**
- [`2026-12-27-platform-cli-v2-review.md`](2026-12-27-platform-cli-v2-review.md)
- [`2026-12-27-platform-cli-v2-tech-lead-assessment.md`](2026-12-27-platform-cli-v2-tech-lead-assessment.md)

**Условие:** независимый разбор; первый архитектурный разбор не открывался. Анализ статический, без запуска тестов/стенда.

**Вердикт:** REQUEST CHANGES поддерживаю; последовательность tech-lead'а — как направление, с корректировкой порядка и состава решений.

---

## 1. Системные архитектурные причины

### 1.1. Граница auth ↔ in-process UI

**Симптомы:** H2, H5 (частично), косвенно H3/H4.

- Два входа в одно изменяемое состояние: FastAPI-роуты с `Depends(get_current_user)` и NiceGUI-страницы/event-callbacks, которые через `from app.main import app` ходят в `app.state.*`. Проверка доступа — FastAPI dependency, а не инвариант прикладного слоя; NiceGUI её не наследует.
- Event-callbacks — клиентские события: `backups_page.py:244-261` принимает `props.row.backup_data` из браузера как авторитетный. Дефект границы доверия: UI не имеет модели «клиент передаёт только ID, сервер загружает запись».
- `platform-master` опубликован как `8001:8000`; Caddy internal использует только IP-ограничение; CORS — не auth; `storage_secret` не задаёт login-политику.
- Обратная зависимость UI → composition root (`app.state.*`) — presentation-слой обходит прикладной фасад.

**Вывод:** H2 — не забытая проверка на странице, а отсутствие единой точки принуждения доступа и прикладного фасада UI/API. H5 — следствие той же границы доверия.

### 1.2. Источник истины конфигурации сервисов и бэкапов

**Симптомы:** H3 (fresh DB), H4, M13, пропущенные Kopia-дефекты, частично H1/H7/M3.

- Сервис представлен в трёх местах: YAML-манифест → `ServiceManifest` в discovery; SQLite `Service`/`BackupConfig`/`BackupRecord`; раскладка `services/{public,internal}` и `SERVICES_PATH`.
- `scan_all()` вызывается на старте и watchdog, но `sync_with_database()` не вызывается нигде; он переносит только `Service`, не `BackupConfig`/routing/health.
- Менеджер ищет сервис в SQL, планировщик перебирает `discovery.services`; путь к файлам размазан между `SERVICES_PATH`, compose `/services` и хардкодом `/projects/apps-service-opus/services/...`.
- Две модели retention: `retention_days` и `kopia_policy`; runtime читает первую, документация назначает удаление второй.
- SQLite без миграций: решение об источнике истины требует backfill/согласования существующих установок.

**Вывод:** нет контракта «декларативная конфигурация (FS) → проекция в SQL → операционные записи» и синхронизации/backfill.

### 1.3. Слой интеграции Kopia

**Симптомы:** H3 (restore/delete), H4, H5, M13 + пропущенные дефекты.

- `KopiaBackupManager` — god-object: SQL, копирование файлов, env/argv, парсинг, path-policy, уведомления, dry-run. Каждая операция собирает подключение по-своему:
  - `run_backup` задаёт repo/host/server password;
  - `restore_snapshot` — только repo password;
  - `delete_snapshot` — прямой `kopia snapshot delete` без connect/config;
  - `enforce_retention` — без host/server password и timeout, с неподдерживаемыми `--prune --keep-within <N>d <service>`.
- Три слоя владеют настройками подключения: compose-env (включая неиспользуемый `KOPIA_SERVER_URL`), менеджер (дефолт `kopia`) и bash-скрипты (дефолт `localhost`). Нет `KopiaConnectionConfig`/порта.
- Контракт Python ↔ shell неявный; тесты мокают subprocess; нет contract-теста реального скрипта.
- H5 — нарушение инварианта домена: `restore_snapshot` ищет `BackupRecord` по `snapshot_id`, но игнорирует `record.service_name`.
- Нет таймаутов у restore/delete/retention (`communicate()` без `wait_for`), нет lock/идемпотентности при одновременных вызовах UI/планировщика.

**Вывод:** H3–H5/M13 — один узел: отсутствует единый порт/адаптер Kopia с одним подключением, контрактом операций, владельцем путей и типизированными исходами.

### 1.4. Единый composition root CLI и владение конфигурацией

**Симптомы:** H6, M8, M9 (частично), косвенно M10 и H8 (Caddy/FS).

- ADR-002 объявляет `Ctx` с `config`, `root` и 8 портами, но `_default_adapters()` создаёт адаптеры без `AppConfig`; `CaddyAdapter`/`MasterAdapter` лениво вызывают `make_app_config()`, `FilesystemDiscovery` — `legacy_cli.get_config()` и отдельно читает `SERVICES_ROOT`.
- Один запуск резолвит корень несколько раз; воспроизведённый H6 — следствие отсутствия инъекции `--project-dir`.
- Нарушен принцип ADR-002: `legacy_cli` использует `lru_cache`; адаптеры v2 импортируют legacy, который печатает human-текст и бросает `typer.Exit` → порча JSON-канала.
- M8 — та же болезнь на выводе: глобальный `RENDERERS`, команды перезаписывают канонические рендереры, `UserPrefs` и `IncrementalStatus` не подключены.
- M9 объединяет три разных корня: preprocessing argv, изменение v1 exit-кодов, `PermissionError` в Docker-адаптере.

**Вывод:** composition root должен быть единственным местом сборки `AppConfig` и адаптеров; адаптеры не должны резолвить корень/env/legacy-конфиг самостоятельно.

### 1.5. Контракты деградации источников и deadline

**Симптомы:** H8, H9, H10, M4, M5, M6, M7 (частично).

- Порты возвращают голые значения (`list[...]`, `... | None`), поэтому use case угадывает состояние по truthiness/исключению: Caddy `[]` = success; Master пропускает failed per-service; FS missing root = `[]`; `_Call.empty()` имеет `ok=True` → «не запрашивался» неотличим от успеха.
- `single = len(scope) == 1` вместо `explicit_service`, пустой `--sections` не ошибка, sources/summary по косвенным признакам.
- Нет классификации отказа у `HealthResult`: `failing` + свободная строка `reason`; `_run_probe` переключает fallback по любому `FAILING`.
- M4: stats внутри batch `container_facts` уничтожает ps/inspect; M6: 404/transport/HTTP схлопываются в `None`, history не меняет provenance; M7: нехватка полей модели (`ServiceStatusRow` без reason, `CaddyRoute` без origin, manifest issue code теряется, env placeholder в URL).
- H10: deadline создаётся после FS, адаптеры не получают остаток бюджета; `_await_one` принимает completed future после истечения; `shutdown(wait=False)` не отменяет running calls.

**Вывод:** H8–H10 + M4–M7 — один класс: контракт «источник → наблюдение» не выражает причину/полноту/бюджет; нужны изменения контрактов портов и ADR/спеки.

### 1.6. Модель routing/visibility и дублирование схемы манифеста

**Симптомы:** H1, H7, M2, M3, часть M7.

- Две модели манифеста и две системы валидации: Pydantic Master и dataclass/enum + ручной парсер CLI. Master знает `auto_subdomain` как тип и мигрирует legacy; CLI не имеет `AUTO_SUBDOMAIN`; Appendix B описывает bool-поле; нет решения о канонической форме.
- Master валидирует path-маршруты, CLI-validator — лишь часть полей (M3); pre-filter legacy пропускает запись с неизвестным `type` (M2).
- H1: effective visibility из каталога присваивается после валидации; cross-field валидатор смотрит YAML-значение.
- Дополнительно: Caddy-генератор группирует path-маршруты по domain (`path_routes_by_domain`), теряя сервис-владельца и его visibility; защита internal держится на порядке директив Caddy (`handle` до `internal_only`), а не на инварианте модели/шаблона.

**Вывод:** нет единой нормативной схемы манифеста + нормализации/валидации для Master и CLI; путь владельца path-маршрута и internal-инвариант должны быть выражены в модели и шаблоне.

### 1.7. Процесс и тестовый контур

- CI ставит зависимости по lower bounds, не используя `uv.lock` (M11); `pip-audit --skip-editable` без strict (M12); `make_env()` наследует `SERVICES_ROOT`/`HOME`/proxy (M10).
- Нет CI-gate для `_core/master/**` и `_core/caddy/**`; 25 падений приняты как baseline без triage-политики. P0-правки в master идут без регрессионного контура.

## 2. Оценка порядка действий tech-lead

### 2.1. Что корректно

- REQUEST CHANGES поддерживаю; заморозка merge/T7/rollout до P0 — правильно.
- Три пакета (`master: security + backup integrity`, `platform-cli: contract`, `CI/docs`) осмысленны.
- Объединение H3/H4/H5/M1/M13 в один workstream Kopia + два пропущенных дефекта + staging E2E + contract-тест manager↔script — ключевое правильное решение.
- Выделение решений до кода (H2, M9) верно.

### 2.2. Параллелизм и зависимости

| Поток | Когда | Зависит от | Комментарий |
|---|---|---|---|
| CI-контур: master/Caddy gate, изоляция тестов, lock-install | Параллельно, **до** P0-правок в master | Baseline-политика 25 падений | Tech-lead относит в фазу 4, но тогда master меняется без gate |
| H1 (visibility/path) | Сразу | Согласование правил с CLI-validator (M3) и template-hardening | Независим от Kopia/auth |
| H2 (auth/UI) | После решения по auth-границе | Решение по единой точке принуждения и UI login/read-only | Пересекается с H5 по `backups_page.py`; callbacks — отдельная точка входа |
| H3/H4/H5/M1/M13 + missed Kopia | После ADR по источнику истины и Kopia | Общий контракт; пересечение с H2 по UI | H5 — инвариант менеджера; делить без общего контракта рискованно |
| CLI H6 + M8 + M9 | Параллельно с master | Решение по v1 exit-кодам | M9 разбить на три подпункта |
| CLI H7/M3 | После обновления spec/ADR по routing | Согласование с Master/fixtures | Иначе закрепим неверную модель |
| CLI H8/H9/H10 | После ADR по контрактам портов | H6 желательно раньше | Изменение сигнатур 8 портов; одним пакетом |
| Staging E2E backup | Подготовка сразу | H3/H4 + sync | Включает существующую БД/backfill и scheduled path |

### 2.3. ADR/контрактные решения до реализации

Tech-lead называет два решения; архитектурно нужны как минимум:

1. **ADR auth/access boundary Master** (H2/H5): единая точка принуждения для API и NiceGUI + сессия/login или read-only; правило «клиент передаёт только ID»; аудит; сетевой контур (убрать 8001 наружу).
2. **ADR источник истины service/backup config** (H3/M13): FS-манифест авторитетен; синхронизация SQL-проекции (`Service` + `BackupConfig`) на startup/rescan/watch; backfill существующего `master.db`; судьба `kopia_policy`.
3. **ADR/контракт Kopia integration boundary** (H3/H4 + missed): `KopiaConnectionConfig`, владелец путей, фасад create/restore/delete/retention, контракт argv/env, таймауты, typed outcomes, prune-семантика `retention_days`.
4. **ADR/контракт портов CLI v2** (H6/H8/H9/H10): `AppConfig` обязателен всем адаптерам; typed outcomes источников (`success/empty/partial/unavailable` + причина + `not_queried`); классификация отказа health-пробы; остаток deadline; обновление ADR-001/002/спеки.
5. **Обновление контракта манифеста/routing** (H7/M2/M3/H1): каноническая форма, legacy-нормализация, полный набор cross-field правил, единый источник правил Master/CLI, обновление Appendix B/закрытого enum.
6. **M9/v1 exit-коды** — продуктово-совместимостное решение, можно принять параллельно, не блокируя архитектуру H6/H8.

### 2.4. Точечные фиксы vs перестройка границ

| Уровень | Findings |
|---|---|
| Точечный фикс | H1 (порядок effective visibility + тесты + защита в шаблоне), M1 (`TailSpec`), M2, M11, M12, M4, M5, M9-аргументы |
| Точечный, но контрактный | H7, H9 (после failure-kind), M7-части, M1 как контракт `LogManager`↔`DockerManager` |
| Перестройка границы/модуля | H2, H3/H4/H5/M13/Kopia, H6, H8, H10, M8, M6, H9-taxonomy |

### 2.5. Минимальный безопасный фикс vs редизайн

- **H1:** минимум — нормализация effective visibility до валидации + `internal+path` в модели + защита в шаблоне; редизайн — общая схема манифеста/владелец path-маршрута.
- **H2:** минимум — одна точка auth для страниц и каждого callback, запрет доверять client payload, снятие публикации 8001, ограничение опасных операций до login, негативные HTTP/event-тесты; редизайн — тонкий клиент API + SSO/RBAC/аудит.
- **H3/H4/H5/M13:** минимум — FS как источник декларативного конфига, SQL-проекция + backfill, единый Kopia-фасад, authoritative `service_name`, `tail=None`, реальный prune или явное отображение `retention_days`; редизайн — замена bash-скриптов нативным клиентом, миграции БД, policy-engine и очередь.
- **CLI H6–H10:** минимум — один `AppConfig` в существующие 8 портов, outcome/классификация ошибок в тех же портах, deadline-бюджет, обновление ADR/спеки; редизайн — новый список портов, async/cancellation runtime, общий пакет схемы манифеста.

## 3. Целевые границы и контракты

### P0 — master

- **H1:** `ManifestNormalizer` перед `ServiceManifest`; вход YAML + visibility каталога → канонический манифест с effective visibility и диагностикой расхождения; все routing-инварианты проверяются против effective visibility; path-маршрут несёт владельца/visibility; защита в Caddy-шаблоне не зависит от порядка `handle`/`respond`; golden-тест `internal + path`; те же правила в CLI (M3).
- **H2:** прикладной фасад `BackupOperations`/`LogOperations` — единственный вход для API и NiceGUI; `Principal`/auth-context проверяется в одном месте для HTTP и NiceGUI page + каждого callback; мутации пишут audit; UI передаёт только ID; Master не публикует 8001 наружу; до login — явный read-only/disable опасных операций; негативные HTTP/event-тесты на create/restore/delete/retention/export.
- **H3–H5, M1, M13:** `ServiceConfigCatalog` (FS-манифест — источник декларативного конфига, SQL — идемпотентная проекция с backfill на startup/rescan/изменение; либо SQL только операционные `BackupRecord` — решение ADR); `BackupOperations` владеет инвариантами restore/delete/retention; `KopiaGateway` с одним `KopiaConnectionConfig`, resolver путей из `SERVICES_PATH`, единым argv/env, таймаутами и typed outcome; `RetentionPolicy` как доменное значение + решение по `kopia_policy`; scheduler использует тот же фасад и projection; lock/очередь на сервис; `TailSpec` для M1; тест непустого экспорта.

### P1 — CLI

- **H6:** composition root резолвит `AppConfig` один раз и инжектит во все адаптеры; `SERVICES_ROOT` переносится в конфиг; адаптеры не импортируют `legacy_cli` и не вызывают `make_app_config()`/`get_project_root()`; тест с конфликтующими `OPS_PROJECT_ROOT`/`--project-dir` по всем адаптерам.
- **H7+M2+M3:** routing-модель включает `auto_subdomain` и нормализацию legacy до enum; неизвестный `type` — всегда skip; полная cross-field валидация по типу; единый нормативный набор правил + golden Master↔CLI; обновление Appendix B/ADR.
- **H8/H9/H10:** `SourceOutcome` с `not_queried/success/partial/unavailable` + причина + время; матрица обязательности источников; отсутствие `SERVICES_ROOT` → `config_not_found`/exit 3; `conf.d` empty vs unavailable — продуктовое решение, но не маскировать под `complete`; partial Master → partial; `SectionResult`/`Observation`/`sources` из outcome. H9: failure kind (`transport_unreachable`/`timeout` vs `http_non_2xx` vs `unknown`/`not_configured`), fallback только transport; сохранять primary failure и reason. H10: deadline в начале `run`, остаток бюджета в порты/адаптеры, проверка expiry до принятия любого result, отмена per-service циклов; обновить ADR-001/002/спеку.
- **M4–M7:** отдельная деградация stats/inspect; provenance history (`history_source/observed_at/stale`); `ScopeSelection` с `explicit_service` и валидацией непустого выбора; различение source empty/unavailable/not-queried; `CaddyRoute` origin; сохранять issue code; env-placeholder URL — либо resolver в конфиг-слое, либо «URL отсутствует» + warning.
- **M8:** один реестр рендереров у composition root, `UserPrefs` в канонических рендерах, команды не перезаписывают рендереры.
- **M9:** три отдельных пункта (argv validation; v1 exit-коды через compat-адаптер или утверждённое изменение; OS/PermissionError → typed dependency status).

## 4. Риски и пробелы

### Риски

1. Архитектурные развилки (sync SQL vs убрать SQL) оставлены на фазу реализации — нужно ADR до кода.
2. Фазы 1 и 2 пересекаются по `backups_page.py`/callback-контракту и `kopia_backup_manager.py`; нужна явная последовательность, иначе большой конфликтный diff.
3. CI-gate для master/Caddy в фазе 4 — слишком поздно; поднять в фазу 0/1.
4. H2 «минимальный вариант» недостаточно определён: проверка только `ui.page` не закрывает callbacks; «ограничить 8001» не решает login, если UI должен работать.
5. Огромный общий diff одной ветки; нужны раздельные коммиты/stacked PR.
6. Staging E2E без описанного владельца/харнесса превратится в ручной smoke.

### Пробелы отчётов/оценки

- Не зафиксирован единый нормативный контракт манифеста Master ↔ CLI (H7/M2/M3/M7).
- Не учтена модель владения path-маршрутами в Caddy (группировка по domain теряет сервис/visibility; защита зависит от порядка директив).
- Не хватает полей модели provenance/причины: failure kind у `HealthResult`, origin у `CaddyRoute`, reason у `ServiceStatusRow`, отдельный источник истории, сохраняемый issue code.
- Не отражены таймауты/отмена restore/delete/retention (только `run_backup` имеет `wait_for`).
- Нет модели конкурентности/блокировок backup-операций между UI, планировщиком и API.
- Нет аудита привилегированных операций и principal.
- Не учтён backfill/миграция существующего `master.db`.
- Планировщик (`app/core/events.py:104-191`) не входит в acceptance; `get_due_backup_services` выглядит подозрительно по логике `now`/`next_run`/`last_run` — гипотеза для investigator.
- M9 объединён слишком грубо: три разных корня.
- Нет решения по env-placeholder URL (M7).
- Не отражён N+1/частичность Master API: `last_backups` делает запрос на сервис; частичный отказ маскируется; влияет на H8/H10.
- Не зафиксирована граница «что не входит в минимальный фикс».

## 5. Итоговый вердикт и решения до старта

**Вердикт:** REQUEST CHANGES и последовательность tech-lead'а как направление поддерживаю, с корректировкой порядка.

**Корректировки:**
1. Фаза 0: CI-gate master/Caddy с baseline-политикой, заморозка merge/T7/rollout.
2. P0-security: H1 и H2 параллельно; H5 — в одном контракте с Kopia-workstream и после/вместе с решением по auth/trust boundary UI.
3. P0-backup: H3/H4/H5/M1/M13 + missed Kopia — один workstream с ADR; staging E2E и contract-тест manager↔script — обязательный gate.
4. P1 CLI: H6/M8/M9 параллельно с master; H7/M3 — после spec/ADR по routing; H8/H9/H10 — одним пакетом после ADR по контрактам портов; CI-hardening M10–M12 параллельно.

**Три решения до старта:**
1. **Источник истины и политика хранения:** FS-манифест авторитетен для `Service`/`BackupConfig`, SQL — проекция с идемпотентной синхронизацией и backfill; `BackupRecord` — операционная история; судьба `kopia_policy` и семантика `retention_days`/prune.
2. **Граница auth/UI:** единая точка принуждения для API, NiceGUI-страниц и callbacks; UI передаёт только ID; убрать публикацию 8001; минимальный guard/read-only или полноценная UI-сессия через `AuthProvider`; audit/principal.
3. **Контракт портов и манифеста CLI v2:** один `AppConfig` во все адаптеры; typed outcomes + health failure taxonomy + deadline-бюджет (обновить ADR-001/002/спеку); единый нормативный routing-контракт (`auto_subdomain`, legacy, cross-field правила) + golden Master↔CLI.

**Вне блокирующих трёх:** продуктовое решение по v1 exit-кодам (M9) — параллельно; отдельно — investigator-проверка планировщика (`events.py:153-191`) и явное решение по `conf.d` «пусто vs недоступно» (H8).

**Границы анализа:** runtime-проверки и staging-прогоны не выполнялись; работа статическая.
