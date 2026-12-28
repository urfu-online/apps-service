# ADR-008: Единый контракт манифеста и routing для Master↔CLI — effective visibility, канонический auto_subdomain, path-владелец и conf.d

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: [ADR-005](ADR-005-service-backup-source-of-truth-and-retention.md),
  [ADR-006](ADR-006-kopia-integration-boundary.md),
  [ADR-007](ADR-007-cli-v2-port-contracts.md)
- **Findings**: H1, H7, M2, M3, M7, X4, X13 (часть H8)
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

Routing/visibility описаны дважды и по-разному:

- **Master** (`_core/master/app/services/discovery.py`): Pydantic
  `RoutingConfigModel`/`ServiceManifest`; знает `type: auto_subdomain` и
  мигрирует legacy `auto_subdomain: true`/`auto_subdomain_base` через
  `root_validator(pre)`; валидирует `path`-маршруты (`validate_path_routes`,
  `:168-215`), но **effective visibility из каталога присваивается после**
  конструирования и валидации (`:311-313`) — cross-field правила читают
  YAML-значение, а не фактическое (H1). `filter_unknown_route_types`
  (`:158-165`) пропускает любую запись с `auto_subdomain: true`, даже с
  `type: future` → падение всего манифеста (M2).
- **CLI** (`_core/platform-cli/apps_platform/core/models.py:26-38`,
  `sources/filesystem.py:124-147`, `core/validators/manifest.py`):
  собственный enum `Routing` без `auto_subdomain` → отвергает
  `type: auto_subdomain` и legacy-формы (H7); валидатор проверяет лишь часть
  правил (M3); `manifest_issues` схлопывает причины в коды/строки без
  деталей (M7).
- **Спека** (Приложение B) описывает `auto_subdomain: bool` как поле записи, а
  не тип; расхождение spec ↔ runtime (H7).
- **Caddy-генерация** (`_core/master/app/services/caddy_manager.py:61-100`):
  `path_routes_by_domain` группирует path-маршруты по домену и теряет
  сервис-владельца/visibility; защита internal держится на порядке директив
  Caddy (`handle` до `respond @blocked 403` в `_core/caddy/snippets/internal_only.caddy`
  и `templates/domain.caddy.j2`), а не на инварианте модели (X4).
- **CLI-диагностика** (M7): placeholder `${VAR}` в URL показывается как URL;
  потеря reason `unknown`; synthetic site парсится как proxy-route и даёт
  ложный `orphan-route`; коды `manifest/*` теряют исходный issue code.

## Решение

### 1. Каноническая форма манифеста и routing

Единая нормативная схема (общая для Master и CLI; спека Приложение B
обновляется под неё):

- `routing` — одно из трёх состояний:
  - поле отсутствует/пусто → warning-finding `manifest/routing` (забытое
    поле ≠ осознанное), манифест валиден;
  - строка `none` → «HTTP-роутинга нет», валидно (порт-сервис);
  - список записей.
- Запись routing: `type` из закрытого enum
  `domain | subfolder | port | path | auto_subdomain` (**каноническая форма
  `auto_subdomain` — отдельный тип**; legacy-форма нормализуется, см. п.2).
- Поля по типу (общие: `internal_port` — int 1..65535, дефолт 8000;
  `strip_prefix` — bool, дефолт true):

| `type` | Обязательные/значимые поля | Правила |
|---|---|---|
| `domain` | `domain` (непустой, допускается `${VAR}`/`${VAR:-default}`), `container_name` | проксирует весь домен |
| `subfolder` | `base_domain` (непустой/placeholder), `path` (дефолт `/<name>`), `container_name` | `path` начинается с `/`, не заканчивается `/`; дубли `(base_domain,path)` в манифесте запрещены |
| `port` | `port` (1..65535), `container_name` опционален (fallback `host.docker.internal`, как в `port.caddy.j2`) | внешний порт |
| `path` | `domain`, `path`, `container_name`; `internal_port` | только дополнение к `domain`-маршруту на тот же домен в этом же манифесте; `path` — `/prefix` без хвостового `/`; дубли `(domain,path)` запрещены; **запрещён при effective visibility `internal`/`core`**; вложенные/перекрывающиеся префиксы → warning `manifest/path-shadow` (не блокирует, фиксирует first-match-wins) |
| `auto_subdomain` | `base_domain` (дефолт `apps.urfu.online`), `container_name` | домен вычисляется как `<service.name>.<base_domain>`; `domain`/`path` не используются (warning при наличии) |

Общие правила валидации:

- запись, нарушающая cross-field правило (например, `path` без `domain` или
  без парного `domain`-маршрута, дубль, internal+path), **отбрасывается с
  диагностикой** (в Master — warning + skip, в CLI `diag validate` — error
  finding); манифест сервиса при этом не теряет остальные валидные записи и
  не пропадает из каталога целиком. Security-инварианты (internal+path) не
  зависят от того, попала ли запись в каноническую модель;
- неизвестный `type` → всегда warning + skip записи (M2); legacy-bypass
  применяется **только** к записи без `type` (см. п.2);
- `name`/`visibility` валидируются как раньше (regex имени, закрытый набор);
  `visibility` в манифесте обязательна (значения `public|internal`; для
  `_core`-сервисов допустима `internal` как internal-equivalent).

### 2. Legacy-нормализация `auto_subdomain` и unknown-type

Нормализующий слой выполняется **до** модели/валидации и одинаково в Master
и CLI:

- запись **без `type`** и с `auto_subdomain: true` → каноническая запись
  `type: auto_subdomain`; `auto_subdomain_base` → `base_domain` (если
  `base_domain` не задан);
- запись **без `type`** с `auto_subdomain: false` → запись отбрасывается с
  warning (неизвестный/неполный тип);
- запись **с явным `type`**: legacy-поля `auto_subdomain`/`auto_subdomain_base`
  не участвуют в выборе типа; для `type: auto_subdomain` без `base_domain`
  `auto_subdomain_base` допускается как legacy-alias; для остальных типов —
  игнорируются с warning;
- `type: future` + `auto_subdomain: true` → `type` неизвестен → warning + skip
  (не падение манифеста) — regression-тест M2;
- `auto_subdomain: true` + `type: auto_subdomain` — валидная каноническая
  запись (legacy-поле игнорируется).

### 3. Effective visibility — вход модели до валидации (H1)

Конвейер для Master и CLI:

```
raw YAML (+ service.local.yml deep-merge)
  → layout visibility из каталога
  → normalize(effective visibility, raw routing)
  → canonical ServiceManifest (visibility = effective)
  → validate (все cross-field правила против effective visibility)
  → публикация/каталог только валидированного манифеста
```

- effective visibility определяется **только раскладкой**:
  `services/public/<name>` → `public`; `services/internal/<name>` → `internal`;
  `_core/<name>` → `core` (internal-equivalent; в CLI сохраняется метка
  `core`, доступ = internal).
- `visibility` из `service.yml` — декларация; расхождение с раскладкой →
  finding `manifest/visibility-dir` (для `_core` + `internal` расхождения
  нет); в рантайме действует effective visibility (safe-by-default):
  - каталог `internal`, манифест `public`, `path` → effective internal →
    `path` запрещён;
  - каталог `public`, манифест `internal`, `path` → effective public → `path`
    допустим, но остаётся error-finding о mismatch.
- Тесты на оба рассогласования YAML↔каталог (включая `internal + path`),
  для Master и CLI; discovery не публикует манифест с невалидным
  effective-состоянием.

### 4. Единый нормативный набор и spec-gate Master↔CLI

- Создаётся repo-level контрактный набор (машинночитаемый):
  `_core/contracts/manifest/`:
  - `manifest-routing.schema.json` — нормативная схема `service.yml`
    (включая legacy-нормализацию и cross-field правила, описанные декларативно
    или таблицей кейсов);
  - `manifest-routing-cases.json` — golden-кейсы: вход (YAML + путь/раскладка)
    → ожидаемые canonical entries, effective visibility, коды findings
    (valid/invalid/legacy/unknown-type/path/internal).
- Оба проекта (`_core/master` и `_core/platform-cli`) в тестах читают **один и
  тот же** набор кейсов; parity-тест «Master↔CLI golden» требует одинакового
  результата (принятые записи + коды диагностик) на каждом кейсе. Расхождение
  — красный CI в обоих проектах.
- Изменение закрытого enum типов, правил или схемы допускается только
  одновременным обновлением: `manifest-routing-cases.json`,
  `manifest-routing.schema.json`, Приложения B спеки и этого ADR (spec-gate).
  Полный общий Python-пакет для двух изолированных проектов — редизайн вне
  scope.

### 5. Владелец `path`-маршрута и внутренняя защита Caddy (X4)

- `path`-маршрут в модели всегда несёт владельца (`service` + effective
  visibility). Генерация Caddy не сплющивает path-маршруты в
  `domain → list[route]`: модель генерации —
  `DomainSite(domain, primary_route, path_routes: list[(owner_service, route)])`
  (или эквивалент), где владелец сохраняется до шаблона.
- Генератор **отказывается** рендерить path-маршрут, если effective visibility
  владельца `internal`/`core` (skip + warning/finding); это инвариант
  модели/генератора, а не порядок директив.
- Шаблон `_core/caddy/templates/domain.caddy.j2` дополнительно харденится:
  каждый path-`handle`-блок рендерится с внутренним guard'ом
  (`import internal_only`/эквивалент), если владелец не public; защита
  internal не должна зависеть от того, что `handle` «оказался раньше»
  `respond @blocked 403`. Golden-тест: для internal-сервиса с path-записью в
  выходе Caddy нет ни одного `handle`-блока этого сервиса (fail-closed).

### 6. Диагностика manifest/Caddy (M7)

- **Issue codes сохраняются end-to-end**: `manifest_issues`/discovery отдают
  структурированный `ManifestIssue(ref, code, detail)`; CLI не схлопывает
  разные причины в `invalid-yaml` (YAML-синтаксис, не-mapping, нет доступа —
  разные detail при сохранении кода/причины); `ServiceStatusRow.reason`
  заполняется из issue/reason.
- **Env-placeholder URL**: CLI применяет безопасный резолвер того же формата
  `${VAR}`/`${VAR:-default}`, что и Master (env, иначе default). Если
  placeholder не разрешён (нет переменной и default пуст) — URL не
  показывается (`None`/«URL отсутствует») + warning/finding
  `manifest/unresolved-env`; сырой `${...}` в URL не выводится.
- **Synthetic site vs proxy route**: `CaddyRoute` получает
  `origin`/`kind` (например, `proxy_route` vs `synthetic_site`); synthetic
  site-блок не участвует в проверке `caddy/orphan-route` и не считается
  proxy-маршрутом; парсер сохраняет различие.

### 7. `conf.d`: missing → `unavailable`, пустой каталог → `empty` (X13)

Продуктовое решение:

- `conf.d` **отсутствует или нечитаем** → `CaddyReader.routes()` возвращает
  `SourceOutcome.unavailable` (reason «conf.d не найден/нечитаем»,
  `failure_kind=unknown`); следствие: `problems`/секции с Caddy становятся
  `partial` (другие проверки выполнены) или `unavailable`, `status.complete =
  false`; `sources`/`Observation` фиксируют причину; `--strict` работает по
  существующему правилу (недоступная секция → exit 3). Маскировка под
  `complete: true` запрещена.
- `conf.d` **существует и читаем, но `.caddy`-файлов нет** → `SourceOutcome.empty`
  (успешный пустой результат): секция `complete` с `Observation.note`
  «маршрутов нет»; это не ошибка (свежий стенд без сервисов).
- Отдельный нечитаемый `.caddy`-файл при читаемом каталоге → `partial`
  (`data` из остальных файлов, reason с именем файла).

## Альтернативы

1. **Оставить две независимые реализации правил и синхронизировать вручную.**
   Отклонено: уже привело к H7/M3; расхождение неизбежно повторится. Нужен
   общий нормативный набор кейсов и parity-гейт (без слияния пакетов).
2. **Принимать legacy и каноническую формы «как есть», без нормализующего
   слоя.** Отклонено: именно смешение legacy-флагов с `type` дало M2 и
   неоднозначную валидацию; нормализация до модели обязательна.
3. **Исправлять только Master (или только CLI), второй догонит позже.**
   Отклонено: спека/валидаторы разойдутся; golden-контракт должен
   поддерживаться обоими с первого дня.
4. **Считать отсутствие `conf.d` легальным `empty`.** Отклонено: маскирует
   недоступный/неинициализированный источник под полноту (H8). Считать
   существующий пустой каталог `unavailable` — тоже отклонено: это ложная
   тревога для легального состояния «маршрутов пока нет».
5. **Защищать internal-path только порядком директив Caddy/шаблоном.**
   Отклонено: хрупко (X4); нужен инвариант модели + генератора + guard в
   шаблоне.

## Последствия

**Положительные**: H1/H7/M2/M3 закрываются одним нормализующим конвейером;
Master и CLI дают одинаковый результат на общих goldens; path-маршруты
безопасны независимо от порядка директив Caddy; отсутствие `conf.d` больше не
выдаётся за полный status; диагностика сохраняет причины и не даёт ложных
orphan-route.

**Отрицательные**: требуется рефакторинг discovery/валидаторов/генератора в
двух проектах и обновление спеки Приложение B; ужесточение правил (например,
невалидная запись отбрасывается) выявит существующие проблемные манифесты —
нужен rollout-план; repo-level контрактный набор добавляет новый артефакт.

**Нейтральные**: legacy `auto_subdomain: true`/`auto_subdomain_base` и
`type: auto_subdomain` продолжают работать (через нормализацию); synthetic
site получает явный kind; в Redis/JSON-схемах добавляются опциональные поля
provenance.

## Границы

**Минимальный bounded-фикс этого релиза:**

- `Normalizer` (`raw YAML + layout → canonical ServiceManifest` с effective
  visibility) в Master и CLI; валидация после нормализации;
- канонический enum с `auto_subdomain`, legacy-нормализация только без
  `type`, unknown-type всегда skip (M2);
- полный cross-field набор правил (домен/subfolder/port/path/auto_subdomain,
  дубли, path-композиция, internal+path) с одинаковой диагностикой в обоих
  проектах; `routing: none` поддержан обоими;
- repo-level `_core/contracts/manifest/` schema + golden cases + parity-тесты
  Master↔CLI; spec-gate через ADR/Приложение B;
- path-маршрут с владельцем в модели/генераторе, fail-closed для internal,
  guard в `domain.caddy.j2`, golden-тест;
- M7: сохраняемые issue codes, safe env-resolver URL + warning, различие
  synthetic site/proxy route, `ServiceStatusRow.reason`;
- X13: `unavailable` для missing/нечитаемого `conf.d`, `empty`/`partial`
  по правилам выше; тесты обоих состояний.

**Редизайн вне scope:**

- общий Python-пакет схемы/валидатора для Master и CLI (вместо repo-level
  fixtures/schema);
- переписывание Caddy-менеджера в общий декларативный renderer и
  поддержка произвольных Caddy-директив;
- policy-engine вложенных path-маршрутов/приоритетов (кроме warning о
  затенении);
- изменение дефолтного `auto_subdomain`-домена (`apps.urfu.online`) и
  TLS/ACME-логики.

## Ссылки

- Findings: H1, H7, M2, M3, M7, X4, X13; сводный отчёт §2, §3, §5.3/§5.5.
- Код: `_core/master/app/services/discovery.py:45-215,260-330`,
  `_core/master/app/services/caddy_manager.py:59-105`,
  `_core/caddy/templates/domain.caddy.j2`,
  `_core/caddy/snippets/internal_only.caddy`,
  `_core/platform-cli/apps_platform/core/models.py:26-38,245-292`,
  `_core/platform-cli/apps_platform/sources/filesystem.py:100-226`,
  `_core/platform-cli/apps_platform/core/validators/manifest.py`,
  `_core/platform-cli/apps_platform/core/caddy_parse.py`,
  `_core/platform-cli/apps_platform/core/validators/caddy.py`,
  `_core/platform-cli/docs/platform-cli-v2-spec.md` Приложение B,
  `docs/plan/13-path-routing.md`, `docs/plan/12-auto-subdomain.md`,
  `docs/reference/service-yml.md`.
