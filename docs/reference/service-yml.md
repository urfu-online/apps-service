# Справочник по service.yml

Манифест `service.yml` — это основной конфигурационный файл сервиса в платформе apps-service-opus. Он описывает метаданные сервиса, маршрутизацию, проверки здоровья, настройки бэкапов и другие параметры.

## Общая структура

```yaml
name: string                    # обязательное; ^[a-z0-9][a-z0-9_-]{0,62}$
display_name: string            # опционально
version: string                 # опционально, по умолчанию "1.0.0"
description: string             # опционально, по умолчанию ""
type: string                    # опционально, по умолчанию "docker-compose"
visibility: string              # обязательное: public | internal (core для _core)
routing: array | "none"         # опционально; список записей или строка none (см. раздел routing)
health: object                  # опционально; Master: enabled=true, endpoint=/health; CLI без health.endpoint — not_configured
backup: object                  # опционально, по умолчанию отключено
tags: array                     # опционально, по умолчанию []
```

## Обязательные поля

### `name` (строка, **обязательное**)
Уникальное имя сервиса. Должно проходить regex `^[a-z0-9][a-z0-9_-]{0,62}$`
и совпадать с именем директории сервиса. Используется как идентификатор в API и UI.
Невалидное/отсутствующее имя — фатальный issue `invalid-name`
(`manifest/invalid-name`): манифест не публикуется discovery/каталогом.
Расхождение `name` с именем каталога — finding `manifest/name-mismatch`.

**Пример:**
```yaml
name: my-web-app
```

## Основные поля

### `display_name` (строка, опционально)
Человекочитаемое название сервиса для отображения в интерфейсе. Если не указано, генерируется из `name` (заменяет дефисы на пробелы и применяет title case).

**Пример:**
```yaml
display_name: "Мой Веб-Приложение"
```

### `version` (строка, опционально)
Версия сервиса. По умолчанию `"1.0.0"`. Используется для отслеживания версий в UI и API.

**Пример:**
```yaml
version: "2.1.0"
```

### `description` (строка, опционально)
Краткое описание сервиса. По умолчанию пустая строка.

**Пример:**
```yaml
description: "Сервис для управления пользовательскими данными с REST API"
```

### `type` (строка, опционально)
Тип сервиса. В текущей реализации поддерживается только `"docker-compose"`. По умолчанию `"docker-compose"`.

**Пример:**
```yaml
type: docker-compose
```

### `visibility` (строка, **обязательное**)
Видимость сервиса — обязательная декларация из закрытого набора
`public | internal` (для `_core` допустима `internal` как internal-эквивалент;
схема также принимает `core`). Определяет, как к сервису можно обращаться
и какой раскладке каталога он соответствует:
- `"public"` — сервис доступен извне через прокси Caddy.
- `"internal"` — сервис доступен только внутри сети master-сервиса.

Значения по умолчанию нет: отсутствующее или невалидное значение — фатальный
issue `invalid-visibility` (`manifest/invalid-visibility`), манифест не
публикуется discovery/каталогом.

**Effective visibility (ADR-008 §3).** В рантайме действует видимость,
вычисленная по раскладке каталога, а не значение из `service.yml`:

| Раскладка каталога | Effective visibility |
|---|---|
| `services/public/<name>` | `public` |
| `services/internal/<name>` | `internal` |
| `_core/<name>` | internal-эквивалент (`core`/`internal`) |

`visibility` в манифесте — декларация. Если она расходится с раскладкой
(например, каталог `internal`, а в YAML `visibility: public`), discovery
фиксирует finding `manifest/visibility-dir` с указанием обоих значений.
Effective visibility записывается в манифест **до** валидации cross-field
правил: например, `path`-маршрут в сервисе из `services/internal/`, даже с
`visibility: public` в YAML, отбрасывается. Обратный случай (каталог
`public`, YAML `visibility: internal`, `path`) — `path` допустим, но
расхождение всё равно фиксируется finding'ом. Для `_core` + `internal`
расхождения нет.

**Пример:**
```yaml
visibility: public
```

### `tags` (массив строк, опционально)
Произвольные теги для категоризации и фильтрации сервисов. По умолчанию пустой массив.

**Пример:**
```yaml
tags:
  - api
  - backend
  - production
```

## Раздел `routing`

Определяет правила маршрутизации трафика к контейнерам сервиса. Каждое правило — объект со следующими полями.

### Состояния поля `routing`

| Значение | Поведение |
|---|---|
| поле отсутствует / пусто | warning `manifest/routing` («забытое поле ≠ осознанное»), манифест валиден |
| `routing: none` | валидный порт-сервис без HTTP-роутинга (note `manifest/routing`) |
| список записей | нормализация `manifest_contract` + полный cross-field набор |

### Общая структура объекта маршрутизации

```yaml
routing:
  - type: string               # обязательное: "domain", "subfolder", "port", "auto_subdomain", "path"
    domain: string             # для domain/path (непустой; допускается ${VAR}/${VAR:-default})
    base_domain: string        # для subfolder/auto_subdomain (default apps.urfu.online для auto_subdomain)
    path: string               # для subfolder (default /<name>) / path (/prefix без хвостового /)
    port: integer              # для port: 1..65535
    strip_prefix: boolean      # опционально, по умолчанию true
    internal_port: integer     # опционально, 1..65535, по умолчанию 8000
    container_name: string     # имя контейнера-бэкенда (обязателен для не-port записей)
```

### Поля маршрутизации

#### `type` (строка, **обязательное**)
Закрытый enum типов маршрута:
- `"domain"` — прямое сопоставление домена (например, `app.example.com`).
- `"subfolder"` — подпапка на базовом домене (например, `apps.example.com/my-app`).
- `"port"` — проброс порта (редко используется).
- `"auto_subdomain"` — автоматический поддомен вида `{service-name}.{base_domain}` (например, `myapp.apps.urfu.online`).
- `"path"` — дополнительный путь на существующем домене: `handle <path>/*`
  внутри site-блока `domain` (например, мосты `/bridges/*`). Требует
  `domain`-маршрута на тот же домен в этом же манифесте; `path` — `/prefix`
  без хвостового `/`; дубли `(domain, path)` запрещены; **запрещён при
  effective visibility `internal`/`core`**.

**Cross-field правила (одинаковы в Master и CLI, см. `_core/contracts/manifest/`):**

| `type` | Правила |
|---|---|
| `domain` | непустой `domain`, `container_name`; дубли `domain` в манифесте запрещены |
| `subfolder` | непустой `base_domain`, `path` (default `/<name>`), `container_name`; `path` начинается с `/` и не заканчивается `/`; дубли `(base_domain, path)` запрещены |
| `port` | `port` `1..65535`; дубли `port` запрещены; `container_name` опционален (fallback `host.docker.internal`) |
| `path` | только при наличии `domain`-маршрута на тот же домен в этом же манифесте; `/prefix` без хвостового `/`; дубли `(domain, path)` запрещены; **запрещён при effective visibility `internal`/`core`**; вложенные/перекрывающиеся префиксы → warning `manifest/path-shadow` (запись не отбрасывается, first-match-wins) |
| `auto_subdomain` | `base_domain` default `apps.urfu.online`, `container_name`; `domain`/`path` не используются (warning `manifest/routing-entry`, поля очищаются); дубли `base_domain` запрещены |

**Неизвестный `type`** (в том числе `type: future` + `auto_subdomain: true`)
всегда даёт warning с кодом `manifest/unknown-route-type` и пропускается;
манифест и остальные маршруты сохраняются. Невалидная cross-field запись
(например, `path` без `domain`, без парного `domain`-маршрута, с плохим
форматом `path`, дубль, `path` для `internal`/`core`, отсутствие обязательного
поля) отбрасывается с диагностикой (`manifest/routing-entry`,
`manifest/path-for-internal`); остальные записи и сервис сохраняются.
Отсутствие `container_name` у `domain`/`subfolder`/`path`/`auto_subdomain` —
error-диагностика `manifest/routing-entry` (запись сохраняется, для `port`
`container_name` по-прежнему опционален).

**Env-placeholder'ы:** в `domain`/`base_domain` допускаются `${VAR}` и
`${VAR:-default}`. CLI разрешает их безопасно (env, иначе default); если
placeholder не разрешён — URL не выводится (`None`), создаётся finding
`manifest/unresolved-env`, сырой `${...}` в выводе не появляется.

**Диагностические коды:** `manifest/invalid-yaml`, `manifest/invalid-name`,
`manifest/invalid-visibility`, `manifest/name-mismatch`,
`manifest/health-endpoint`, `manifest/routing`, `manifest/routing-entry`,
`manifest/path-for-internal`, `manifest/path-shadow`,
`manifest/unknown-route-type`, `manifest/legacy-auto-subdomain-false`,
`manifest/legacy-field-ignored`, `manifest/visibility-dir`,
`manifest/unresolved-env`. Нормативная схема и golden-кейсы:
`_core/contracts/manifest/manifest-routing.schema.json` и
`manifest-routing-cases.json` (spec-gate: изменения enum/правил требуют
обновления контракта, Приложения B и ADR-008).

#### `domain` (строка, опционально)
Доменное имя для типа `domain`. Должно быть полным доменным именем (FQDN).

**Пример:**
```yaml
domain: myapp.example.com
```

#### `base_domain` (строка, опционально)
Базовый домен для типов `subfolder` и `auto_subdomain`. Для `subfolder` используется вместе с `path`. Для `auto_subdomain` определяет доменную зону, к которой будет добавлено имя сервиса (например, `apps.urfu.online`). По умолчанию `"apps.urfu.online"` для `auto_subdomain`.

**Пример:**
```yaml
base_domain: apps.urfu.online
```

#### `path` (строка, опционально)
Путь (подпапка) для типа `subfolder` или префикс для типа `path`. Должен
начинаться с `/`; для `type: path` — не заканчиваться `/`.

**Пример:**
```yaml
path: /my-app
```

#### `port` (целое число, опционально)
Номер порта для типа `port`. Внешний порт, на котором будет доступен сервис.

**Пример:**
```yaml
port: 8080
```

#### `strip_prefix` (логическое, опционально)
Удалять ли префикс пути при проксировании. По умолчанию `true`. Если `false`, путь передаётся в upstream как есть.

**Пример:**
```yaml
strip_prefix: false
```

#### `internal_port` (целое число, опционально)
Порт внутри контейнера, на который будет проксироваться трафик. По умолчанию `8000`.

**Пример:**
```yaml
internal_port: 3000
```

#### `container_name` (строка, обязательная для не-port маршрутов)
Имя контейнера-бэкенда для прямого проксирования. Обязателен для `domain`,
`subfolder`, `path`, `auto_subdomain` (отсутствие — error-диагностика
`manifest/routing-entry`). Для `type: port` опционален: без него используется
fallback `host.docker.internal`.

**Пример:**
```yaml
container_name: my-app-frontend
```


### Примеры конфигураций маршрутизации

**Доменный маршрут:**
```yaml
routing:
  - type: domain
    domain: api.example.com
    internal_port: 8000
```

**Подпапка на базовом домене:**
```yaml
routing:
  - type: subfolder
    base_domain: apps.urfu.online
    path: /myapp
    internal_port: 3000
```

**Автоматический поддомен:**
```yaml
routing:
  - type: auto_subdomain
    base_domain: "apps.urfu.online"
    internal_port: 8080
```

**Path-маршрут (мост на домене):**
```yaml
routing:
  - type: domain
    domain: help.example.com
    internal_port: 3000
    container_name: help-web
  - type: path
    domain: help.example.com
    path: /bridges/vk
    internal_port: 8080
    container_name: vk-bridge
```

Path-`handle`-блок рендерится в site-блоке домена. Для effective visibility
`internal`/`core` path не рендерится (генератор Caddy пропускает его с
warning и кодом `caddy/path-route-skipped`), а шаблон дополнительно добавляет
внутренний guard `import internal_only` в handle-блок не-public владельца,
чтобы защита не зависела от порядка директив Caddy.

### Legacy-форма `auto_subdomain` (нормализация до валидации)

Каноническая форма — отдельный тип `type: auto_subdomain`. Legacy-записи
нормализуются в Master и CLI одинаково **до** Pydantic/валидации (ADR-008 §2):

| Входная запись | Результат |
|---|---|
| нет `type`, `auto_subdomain: true` | `type: auto_subdomain`; `auto_subdomain_base` → `base_domain` (если `base_domain` не задан) |
| нет `type`, `auto_subdomain: false` | запись отбрасывается с warning-кодом `manifest/legacy-auto-subdomain-false` |
| явный `type` + legacy-поля `auto_subdomain`/`auto_subdomain_base` | тип не меняется; legacy-поля игнорируются с warning `manifest/legacy-field-ignored`; для `type: auto_subdomain` без `base_domain` `auto_subdomain_base` — допустимый alias |
| `type: auto_subdomain` + `auto_subdomain: true` | валидная каноническая запись, legacy-флаг игнорируется |
| `type: future` + `auto_subdomain: true` | неизвестный `type` → warning `manifest/unknown-route-type` + skip записи, манифест не падает |

```yaml
# Legacy (поддерживается через нормализацию)
routing:
  - auto_subdomain: true
    auto_subdomain_base: "apps.urfu.online"
```

## Раздел `health`

Настройки проверки здоровья сервиса.

> **Особенность Master vs CLI.** В Master (`HealthConfigModel`) значения по
> умолчанию действуют, если секция `health` или отдельные поля отсутствуют:
> `enabled: true`, `endpoint: "/health"`, `interval: "30s"`, `timeout: "10s"`,
> `retries: 3`. CLI (`manifest_contract.py` / секция `health` в `status`) читает
> `health.endpoint` напрямую из манифеста: если ключ не задан, прямая
> health-проба не выполняется и состояние — `not_configured` («health не
> настроен»). Указывайте `health.endpoint` явно, если health-проба должна
> работать в обоих контурах.

### Структура

```yaml
health:
  enabled: boolean            # опционально, по умолчанию true
  endpoint: string            # опционально, по умолчанию "/health"
  interval: string            # опционально, по умолчанию "30s"
  timeout: string             # опционально, по умолчанию "10s"
  retries: integer            # опционально, по умолчанию 3
```

### Поля

#### `enabled` (логическое, опционально)
Включить ли проверку здоровья. По умолчанию `true`.

#### `endpoint` (строка, опционально)
HTTP-эндпоинт для проверки здоровья. Должен начинаться с `/` (иначе warning
`manifest/health-endpoint`) и возвращать `200 OK`. По умолчанию `"/health"`
(в Master; в CLI отсутствие `health.endpoint` в манифесте означает
`not_configured`, см. примечание выше).

#### `interval` (строка, опционально)
Интервал между проверками в формате Go duration (например, `"30s"`, `"1m"`). По умолчанию `"30s"`.

#### `timeout` (строка, опционально)
Таймаут HTTP-запроса в формате Go duration. По умолчанию `"10s"`.

#### `retries` (целое число, опционально)
Количество повторных попыток перед пометкой сервиса как нездорового. По умолчанию `3`.

### Пример

```yaml
health:
  enabled: true
  endpoint: /healthz
  interval: 15s
  timeout: 5s
  retries: 2
```

## Раздел `backup`

Настройки автоматического резервного копирования.

**Источник истины — FS-манифест.** `service.yml` (+ `service.local.yml`) —
единственный владелец декларативной конфигурации сервиса/бэкапа; Master
синхронизирует из него SQL-проекцию (`services`/`backup_configs`) на старте,
watch и rescan (ADR-005). Декларативный конфиг нельзя изменить через UI/API.

### Структура

```yaml
backup:
  enabled: boolean            # опционально, по умолчанию false
  schedule: string            # опционально, по умолчанию "0 2 * * *" (каждый день в 2:00)
  retention_days: integer     # опционально, по умолчанию 7, диапазон 1..3650
  paths: array                # опционально, по умолчанию []
  databases: array            # опционально, по умолчанию []
  storage_type: string        # опционально, по умолчанию "filesystem"
  s3_endpoint: string         # обязательно при storage_type: s3
  s3_bucket: string           # обязательно при storage_type: s3
```

### Поля

#### `enabled` (логическое, опционально)
Включить ли автоматическое резервное копирование. По умолчанию `false`.

#### `schedule` (строка, опционально)
Расписание в формате cron. По умолчанию `"0 2 * * *"` (каждый день в 2:00).

#### `retention_days` (целое число, опционально)
Срок хранения бэкапов в днях, диапазон `1..3650`, по умолчанию `7`.
Единственная семантика хранения (ADR-005 §4): снапшоты сервиса старше
`now_utc - retention_days` удаляются, минимум один самый свежий сохраняется.
Значение проецируется в `backup_configs.retention`.

#### `paths` (массив строк, опционально)
Список путей внутри контейнера для резервного копирования. По умолчанию пустой массив.

**Пример:**
```yaml
paths:
  - /var/lib/data
  - /etc/config
```

#### `databases` (массив строк, опционально)
Список описаний/URL баз данных для резервного копирования (PostgreSQL, MySQL). Канонический формат — массив строк; legacy-элементы `{type, url}` мигрируются discovery в строки. По умолчанию пустой массив.

**Пример:**
```yaml
databases:
  - postgresql://localhost/mydb
```

#### `storage_type`, `s3_endpoint`, `s3_bucket` (опционально)
Тип хранилища (`filesystem` или `s3`) и параметры S3. Остаются декларативными
полями манифеста и в текущую SQL-проекцию не входят.

### Deprecated: `kopia_policy`

Поле `backup.kopia_policy` **deprecated и игнорируется** (ADR-005 §4):

- принимается без ошибки для совместимости существующих манифестов;
- логирует warning `backup.kopia_policy is deprecated and ignored`;
- в SQL-проекцию (`backup_configs`) не пишется, runtime его не читает и в
  Kopia не передаёт;
- удалено из канонической схемы — используйте `retention_days`.

Legacy-ключ `backup.retention` (старое имя; канонический ключ —
`retention_days`) продолжает приниматься с warning и мигрирует в
`retention_days`.

### Пример

```yaml
backup:
  enabled: true
  schedule: "0 3 * * *"
  retention_days: 30
  paths:
    - /app/uploads
  databases:
    - postgresql://localhost/app_db
```

## Runtime-поля (генерируются автоматически)

Следующие поля добавляются автоматически при загрузке манифеста и не должны указываться в `service.yml`:

- `path` — абсолютный путь к директории сервиса.
- `status` — текущий статус (`"unknown"`, `"healthy"`, `"unhealthy"`, `"deploying"` и т.д.).
- `last_deployed` — дата и время последнего деплоя.
- `container_ids` — список идентификаторов Docker-контейнеров.

## Локальные переопределения (service.local.yml)

Для разработки можно создать файл `service.local.yml` в той же директории, что и `service.yml`. Его содержимое будет объединено с основным манифестом (приоритет у локального файла). Этот файл **не коммитится** в репозиторий.

**Пример `service.local.yml`:**
```yaml
routing:
  - type: subfolder
    base_domain: localhost
    path: /myapp
    internal_port: 3000
health:
  endpoint: /health
```

## Полный пример

```yaml
name: api-gateway
display_name: API Gateway
version: "1.2.0"
description: "Единая точка входа для всех микросервисов"
type: docker-compose
visibility: public
routing:
  - type: domain
    domain: api.company.com
    internal_port: 8080
    strip_prefix: true
  - type: subfolder
    base_domain: apps.company.com
    path: /gateway
    internal_port: 8080
health:
  enabled: true
  endpoint: /health
  interval: 30s
  timeout: 5s
  retries: 3
backup:
  enabled: false
tags:
  - api
  - gateway
  - production
```

## Примечания

<!-- КОММЕНТАРИЙ: В discovery.py есть поле `container_name` в RoutingConfigModel, но неясно, используется ли оно для прямого проксирования к конкретному контейнеру или для именования контейнера в docker-compose. В примерах тестовых фикстур используется `container_name: test-web-app`. Рекомендуется уточнить у разработчиков. -->

<!-- Каноническая форма auto_subdomain — отдельный `type: auto_subdomain` (домен `{name}.{base_domain}`); legacy-поле `auto_subdomain: true` без `type` поддерживается через нормализацию до валидации (см. раздел routing). -->

<!-- КОММЕНТАРИЙ: Поле `databases` в backup предполагает поддержку только PostgreSQL? В коде BackupConfigModel имеет тип `list[dict]` без валидации. Нужно уточнить поддерживаемые типы БД. -->

## Ссылки

- [Исходный код discovery.py](https://github.com/urfu-online/apps-service/blob/master/_core/master/app/services/discovery.py)
- Примеры service.yml в тестовых фикстурах (`_core/master/test-fixtures/services/`)
- [Документация по маршрутизации Caddy](../development/caddy-configuration.md)