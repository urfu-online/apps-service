# Конфигурация Caddy

Руководство по настройке и управлению Caddy в качестве reverse proxy для платформы.

## Обзор

Caddy используется как reverse proxy для маршрутизации трафика к сервисам платформы. Конфигурация генерируется автоматически на основе манифестов сервисов (`service.yml`).

Платформа использует **автоматические поддомены** (`{service}.{base_domain}`) как основной механизм интеграции. При первом HTTPS-запросе Caddy автоматически выпускает SSL-сертификат через Let's Encrypt.

## Переменные окружения

### PLATFORM_DOMAIN

Основной домен платформы задаётся через переменную `PLATFORM_DOMAIN`. По умолчанию используется `localhost` для разработки.

```bash
# Продакшен
echo "PLATFORM_DOMAIN=apps.urfu.online" > .env

# Локальная разработка
echo "PLATFORM_DOMAIN=localhost" > .env
```

Переменная передаётся в контейнер Caddy через `docker-compose.yml`:

```yaml
environment:
  - PLATFORM_DOMAIN=${PLATFORM_DOMAIN:-localhost}
```

### APP_ENV

Для условного включения конфигураций разработки используется `APP_ENV`:

- `prod` (по умолчанию) — продакшен с автоматическим HTTPS
- `dev` — разработка с отключённым авто-HTTPS

```yaml
environment:
  - APP_ENV=${APP_ENV:-prod}
  - PLATFORM_DOMAIN=${PLATFORM_DOMAIN:-localhost}
```

## Конфигурационные файлы

| Файл                            | Описание                                    |
| ------------------------------- | ------------------------------------------- |
| `_core/caddy/Caddyfile`         | Глобальные настройки и импорт конфигураций  |
| `_core/caddy/conf.d/*.caddy`    | Автоматически генерируемые конфиги сервисов |
| `_core/caddy/development.caddy` | Конфигурации для локальной разработки       |
| `_core/caddy/templates/`        | Jinja2-шаблоны для генерации конфигов       |

## Автоматические поддомены

Платформа автоматически назначает сервисам поддомены вида `{service}.{base_domain}`.

### Как это работает

```
1. Деплой сервиса с auto_subdomain: true
2. CaddyManager генерирует {name}.{base_domain}.caddy
3. Caddy загружает конфиг через Admin API
4. Первый HTTPS-запрос → ACME challenge
5. Caddy вызывает /api/tls/validate?domain=...
6. Master проверяет: домен зарегистрирован? → 200/403
7. Если 200 → Caddy выпускает сертификат
```

### Модель маршрутизации

```python
class RoutingConfigModel(BaseModel):
    type: str  # domain, subfolder, port, auto_subdomain, path
    domain: Optional[str] = None
    base_domain: Optional[str] = None
    path: Optional[str] = None
    port: Optional[int] = None
    strip_prefix: bool = True
    internal_port: int = 8000
    container_name: Optional[str] = None
```

Канонический тип `auto_subdomain` — отдельный `type`; legacy-форма
(`auto_subdomain: true` без `type`, `auto_subdomain_base`) нормализуется до
валидации (см. [`docs/reference/service-yml.md`](../reference/service-yml.md)).

**Логика формирования домена:**

- `type: auto_subdomain` → домен = `{service_name}.{base_domain}` (по умолчанию `apps.urfu.online`); legacy `auto_subdomain: true` без `type` нормализуется в этот тип
- `type: domain` → домен = `domain` (явно заданный)
- `type: subfolder` → маршрут = `{base_domain}{path}`
- `type: port` → доступ по `:{port}` без домена
- `type: path` → `handle <path>/*` внутри site-блока домена `domain` (до fallback reverse_proxy того же site). Ограничения: `domain` обязателен, в манифесте сервиса должен быть `domain`-маршрут на тот же домен, формат `path` — `/prefix` без хвостового `/`, дубли (domain, path) запрещены. Effective visibility `internal`/`core` для path запрещена: handle-маршруты исполняются до IP-ограничений.

**Защита internal path (X4, fail-closed):**

- path-маршрут в модели генерации несёт владельца
  (`DomainSite`/`OwnedPathRoute`: `owner_service` + effective visibility);
- генератор **не рендерит** path-маршрут владельца `internal`/`core`:
  запись пропускается с warning `caddy/path-route-skipped` — в конфиге нет
  ни одного `handle`-блока этого сервиса;
- шаблон `templates/domain.caddy.j2` дополнительно добавляет
  `import internal_only` внутрь path-`handle`-блока для не-public владельца,
  поэтому защита не зависит от порядка директив Caddy (`handle` vs
  `respond @blocked 403`).

### Пример: мосты на домене (type: path)

```yaml
routing:
  - type: domain
    domain: help.openedu.urfu.ru
    internal_port: 3000
    container_name: support-zammad-web
  - type: path
    domain: help.openedu.urfu.ru
    path: /bridges/vk
    internal_port: 8080
    container_name: support-vk-bridge
```

Генерируется в `support_help_openedu_urfu_ru.caddy`: `handle /bridges/vk/*` → `support-vk-bridge:8080`, остальные запросы домена — fallback на `support-zammad-web:3000`.

### Эндпоинт валидации TLS

```python
@router.get("/api/tls/validate")
async def validate_tls_domain(domain: str, discovery: ServiceDiscovery):
    """
    Валидация домена для on_demand_tls.
    Возвращает 200 если домен разрешён, 403 если нет.
    """
    # Проверка формата: домен должен заканчиваться на .{base_domain}
    if not domain.endswith(f".{base_domain}"):
        raise HTTPException(403, "Domain not in allowed zone")

    # Извлечение имени сервиса: my-svc.apps.urfu.online → my-svc
    service_name = domain.rsplit(f".{base_domain}", 1)[0]

    # Проверка регистрации сервиса в реестре платформы
    if service_name not in discovery.services:
        raise HTTPException(403, "Service not registered")

    return {"status": "ok", "service": service_name}
```

### Caddyfile (on_demand_tls)

```caddy
{
    email admin@urfu.online
    admin 0.0.0.0:2019  # TODO: internal-only. 127.0.0.1

    on_demand_tls {
        ask http://master:8000/api/tls/validate
    }
}

# Wildcard-конфигурация для автоподдоменов
*.{$PLATFORM_DOMAIN} {
    tls { on_demand }

    log {
        output file /var/log/caddy/acme.log {
            roll_size 50mb
            roll_keep 5
        }
    }

    # Маршрутизация через импорт конфигов сервисов
    import /etc/caddy/conf.d/*.caddy
}
```

## Различия между окружениями

| Параметр             | Продакшен (`prod`) | Разработка (`dev`)            |
| -------------------- | ------------------ | ----------------------------- |
| HTTPS                | Автоматический SSL | Отключён                      |
| Редиректы HTTP→HTTPS | Включены           | Нет                           |
| Development routes   | Нет                | Да (localhost, instructor.\*) |

## Управление конфигурацией

### Перезагрузка через API

```bash
curl -X POST http://localhost:2019/load \
  -H "Content-Type: application/json" \
  -d @/path/to/new/Caddyfile
```

### Перезапуск контейнера

```bash
docker compose -f _core/caddy/docker-compose.yml restart caddy
```

### Проверка конфигурации

```bash
docker compose -f _core/caddy/docker-compose.yml exec caddy \
  caddy validate --config /etc/caddy/Caddyfile
```

## Требования к сервисам

- По умолчанию все сервисы получают автоматический поддомен (`{name}.{base_domain}`)
- Все сервисы должны иметь `service.yml` с полем `health.endpoint`
- Обязательно указывать `container_name` для правильной маршрутизации
- Внутренние сервисы (`services/internal/`) не проксируются наружу
- Генерация конфигов — через `CaddyManager` в Master Service

### TODO: Пререквизиты инфраструктуры

- [ ] Настройка DNS: wildcard A-record для `*.{PLATFORM_DOMAIN}` → IP Caddy
- [ ] Открытие портов 80/443 на внешнем интерфейсе для ACME HTTP-01 challenge
- [ ] Документирование процесса добавления новых базовых доменов

### Пример service.yml с автоподдоменом

```yaml
name: my-service
visibility: public

routing:
  - type: auto_subdomain
    base_domain: apps.urfu.online
    internal_port: 8000
    container_name: my-service

health:
  enabled: true
  endpoint: /health
```

### TODO: Поведение для базового домена

- [ ] Определить стратегию обработки запросов к `{base_domain}` (без поддомена): отдельный сервис-лендинг, редирект, или 404.

## См. также

- [Master Service](master-service.md) — основная документация по сервису
- [Архитектура Caddy](../architecture.md#caddy-proxy) — детали интеграции
