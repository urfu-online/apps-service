# Master Service — руководство разработчика

Документация для разработки **Master Service** (`_core/master/`) — центрального сервиса платформы на FastAPI + NiceGUI.

## Структура сервиса

```
_core/master/
├── app/
│   ├── api/                # REST API endpoints
│   │   └── routes/         # services, deployments, logs, backups, health, users
│   ├── application/        # Прикладные фасады для UI/API
│   │   └── log_operations.py # LogOperations: чтение/поиск/экспорт логов + аудит
│   ├── core/               # Ядро: БД, события, безопасность
│   │   ├── database.py     # SQLAlchemy, создание таблиц
│   │   ├── events.py       # EventBus (pub/sub)
│   │   ├── security.py     # Keycloak + Builtin auth
│   │   ├── access.py       # Principal, AuthMode, AccessGuard, authorized_page/callback, Socket.IO auth
│   │   ├── audit.py        # AuditEvent/AuditSink → логгер master.audit
│   │   └── middleware.py   # MasterAccessMiddleware (allowlist, 401 на /api/*, read_only 403, socket handshake)
│   ├── models/             # SQLAlchemy модели
│   ├── services/           # Бизнес-логика
│   │   ├── discovery.py    # ServiceDiscovery (сканирование сервисов)
│   │   ├── caddy_manager.py# Генерация Caddy конфигов
│   │   ├── docker_manager.py# Deploy/stop/restart
│   │   ├── health_checker.py# HTTP health checks
│   │   ├── backup_manager.py# Бэкапы (rsync, pg_dump)
│   │   ├── log_manager.py  # Логи Docker (кэш/экспорт; UI/API — через LogOperations)
│   │   └── notifier.py     # Telegram уведомления
│   ├── ui/                 # NiceGUI интерфейс
│   │   └── login_page.py   # Форма /login, подписанная сессия, logout
│   ├── config.py           # Настройки (pydantic-settings)
│   └── main.py             # Точка входа, lifespan, background tasks
├── tests/
│   ├── unit/               # Модульные тесты
│   └── integration/        # Интеграционные тесты
├── test-fixtures/          # Фикстуры для тестов
├── docker-compose.yml      # Production
├── docker-compose.dev.yml  # Dev (hot reload)
├── docker-compose.test.yml # Test (pytest в контейнере)
├── Dockerfile
├── Makefile
├── pyproject.toml          # Poetry
└── pytest.ini
```

## Зависимости

### Установка Poetry

https://python-poetry.org/docs/#installation

### Установка зависимостей

```bash
cd _core/master
poetry install             # основные
poetry install --with dev  # + тесты
```

### Виртуальное окружение

```bash
poetry shell               # активировать
poetry run pytest          # или запуск без активации
```

## Тесты

```bash
poetry run test                       # все тесты
poetry run pytest tests/unit/         # юнит-тесты
poetry run pytest tests/integration/  # интеграционные
poetry run pytest --cov=app           # с покрытием
poetry run pytest --cov=app --cov-report=html  # HTML-отчёт → htmlcov/
```

## Docker

### Сборка

```bash
docker build -t apps-core-master .                    # production
docker build --build-arg BUILD_ENV=dev -t master:dev .  # dev
```

### Запуск

```bash
docker compose up -d                                            # production
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d  # dev
docker compose -f docker-compose.yml -f docker-compose.test.yml up --build  # test
```

## Makefile

```bash
make test       # pytest
make test-cov   # pytest --cov=app
make test-html  # pytest --cov + открыть HTML-отчёт
```

## API

После запуска:
- API → `http://localhost:8000/api/`
- Swagger → `http://localhost:8000/docs`
- ReDoc → `http://localhost:8000/redoc`

### Доступ и сетевая политика

- В production (`docker-compose.yml`) порт Master не публикуется на хост: только `expose: ["8000"]` внутри `platform_network`, наружу — через Caddy (subfolder `/admin`). Прямой доступ к `http://localhost:8001` в production отсутствует; для отладки используйте `docker compose exec`/port-forward.
- В dev-профиле (`docker-compose.dev.yml`) порт публикуется только на loopback: `127.0.0.1:8001:8000` (было `8001:8000` на всех интерфейсах).
- **`/admin` через Caddy (remediation yoga, дек 2026):** subfolder-роут снимает префикс — `uri @strip_path strip_prefix /admin` (matcher исключает assets-пути), точный `/admin` матвится явно; Master получает `/`, `/login`, `/api/...` и заголовок `X-Forwarded-Prefix: /admin`, из которого `login_page` строит action формы (`/admin/login`); редиректы префиксуются NiceGUI `RedirectWithPrefixMiddleware`. CLI-адрес Master — `master_url: https://<PLATFORM_DOMAIN>/admin` в `.ops-config.local.yml` (пишет `install-server.sh`).
- **Core-манифест** (`_core/master/service.yml`): `name: master` — совпадает с именем каталога (иначе discovery/CLI логируют `manifest/name-mismatch`); `display_name: Platform Master`, контейнер — `platform-master`.
- **UI-логин и сессия**: публичный `GET/POST /login` проверяет credentials через `AuthProvider.authenticate()` и сохраняет `Principal` в подписанной сессии `app.storage.user` (`storage_secret=SECRET_KEY`) и подписанной Starlette session-cookie. `POST /login/logout` (и кнопка «Выход») очищает сессию. Все `@ui.page` обёрнуты `authorized_page` (без сессии в `required` — форма логина), все `on_click`/`on_change`/`table.on`/`ui.on` — `authorized_callback` (мутации требуют `require_mutation`). Socket.IO handshake анонимного соединения отклоняется; principal соединения сохраняется, каждое мутирующее событие повторно проверяет `require_mutation(principal)`/актуальность сессии.
- `MASTER_UI_AUTH_MODE` (`required` по умолчанию | `read_only`): в `read_only` страницы рендерятся без логина, но все мутации (UI/event/Socket.IO и мутирующие HTTP API) отклоняются (`403`); `/login` в `read_only` сессию не открывает. Если auth-провайдер не сконфигурирован/недоступен — фактический режим `read_only` (fail-closed).
- HTTP API сохраняет Bearer-контракт: не-allowlist `/api/*` без валидного `Authorization: Bearer <token>` получают `401` до обработчика. Публичный allowlist: `/healthz`, `/readyz`, `/metrics`, `/api/tls/validate`, маршруты входа/статики логина (`/login`, `/login/logout`, статика).
- **Логи**: `api/routes/logs.py` и `ui/logs_page.py` работают через `LogOperations` (`app.state.log_operations`) — чтение/поиск/статистика/экспорт; экспорт пишет `AuditEvent(logs.export)` с `Principal` и в `read_only` отклоняется (`403`). Прямой доступ UI/API к `app.state.log_manager` не используется. `TailSpec` — T2.5.
- События аудита пишутся структурным JSON в логгер `master.audit` (без секретов, best-effort).

## БД

SQLite по умолчанию (`master.db`). При старте `create_all()` создаёт таблицы.

Миграций пока нет — см. [issue #21](https://github.com/urfu-online/apps-service/issues/21).

Сброс: `rm master.db`

## Отладка

```bash
DEBUG=true  # переменная окружения
```

Логи — в stdout контейнера:
```bash
docker logs platform-master --tail 50 -f
```

## Настройка Caddy

Caddy используется как reverse proxy. Подробная документация: [caddy-configuration.md](caddy-configuration.md)
