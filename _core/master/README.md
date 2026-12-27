# Apps Core Master Service

Core master service for managing applications and services.

## Установка и настройка Poetry

Для управления зависимостями в этом проекте используется Poetry. Следуйте этим шагам для настройки окружения:

### 1. Установка Poetry

Для установки Poetry следуйте официальной документации: https://python-poetry.org/docs/#installation

Для Linux/macOS можно использовать следующую команду:

```bash
curl -sSL https://install.python-poetry.org | python3 -
```

Убедитесь, что Poetry добавлена в PATH:

```bash
poetry --version
```

### 2. Клонирование репозитория и переход в директорию проекта:

```bash
cd apps/_core/master
```

### 3. Установка зависимостей проекта:

```bash
poetry install
```

Для разработки (включая зависимости для тестирования):

```bash
poetry install --with dev
```

## Запуск приложения

### Режим разработки

Для запуска приложения в режиме разработки с автоматической перезагрузкой при изменении кода:

```bash
poetry run dev
```

или

```bash
poetry run uvicorn app.main:app --reload
```

### Продакшн режим

Для запуска приложения в продакшн режиме:

```bash
poetry run start
```

или

```bash
poetry run uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Тестирование

### Запуск тестов

Для запуска тестов выполните:

```bash
poetry run test
```

или

```bash
poetry run pytest
```

### Запуск тестов с покрытием

Для запуска тестов с анализом покрытия кода:

```bash
poetry run test-cov
```

или

```bash
poetry run pytest --cov=app
```

## Использование Docker

### Сборка образа

Для сборки Docker-образа приложения выполните:

```bash
docker build -t apps-core-master .
```

Для сборки образа для разработки:

```bash
docker build --build-arg BUILD_ENV=dev -t apps-core-master:dev .
```

### Запуск с помощью Docker

Для локального запуска приложения в контейнере Docker (порт публикуется только для отладки):

```bash
docker run -p 127.0.0.1:8000:8000 apps-core-master
```

### Запуск с помощью Docker Compose

Production-профиль не публикует порт Master на хост — сервис доступен только
внутри `platform_network` (`expose: ["8000"]`) через Caddy (`/admin`):

```bash
docker compose up -d
```

Для запуска в режиме разработки (порт только на loopback — `127.0.0.1:8001:8000`):

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

## Доступ и сетевая политика

- **HTTP API**: все не-allowlist `/api/*` требуют `Authorization: Bearer <token>` (401 без/с невалидным токеном до обработчика). Публичный allowlist: `/healthz`, `/readyz`, `/metrics`, `/api/tls/validate`, маршруты входа/статики логина (`/login`, `/login/logout`, статика).
- **UI-логин (NiceGUI)**: форма `/login` проверяет `username`/`password` через `AuthProvider.authenticate()` и сохраняет `Principal` в подписанной сессии `app.storage.user` (подпись — `SECRET_KEY`). Все `@ui.page` зарегистрированы через `authorized_page`: без сессии в `required` показывается форма входа вместо страницы. Все `on_click`/`on_change`/`table.on`/`ui.on` обёрнуты в `authorized_callback`: мутации требуют сессию и `require_mutation`, иначе отклоняются (`403`) до выполнения. Выход — `POST /login/logout` (кнопка «Выход»). Socket.IO handshake без валидной сессии отклоняется; каждое мутирующее событие повторно проверяет `require_mutation(principal)`.
- **`MASTER_UI_AUTH_MODE`**: `required` (по умолчанию) — логин обязателен; `read_only` — страницы открываются без логина, но все мутации (UI/event/Socket.IO и мутирующие HTTP API) отклоняются `403`. При недоступном или не сконфигурированном auth-провайдере фактический режим принудительно `read_only` (fail-closed). В `read_only` маршрут `/login` также не открывает сессию.
- **Сетевая политика**: `docker-compose.yml` использует `expose: ["8000"]` без `ports`; `docker-compose.dev.yml` — только `127.0.0.1:8001:8000`. Доступ к `:8001` на хосте в production отсутствует (нужен Caddy `/admin` или port-forward).
- **Логи**: UI и API читают/ищут/экспортируют логи через прикладной фасад `LogOperations` (`app/application/log_operations.py`), а не через `app.state.log_manager`; экспорт — привилегированная операция с аудитом `logs.export`.
- **Аудит**: унифицированные события операций (`backup.create/restore/delete/retention`, `logs.export`, `service.mutation`) пишутся структурным JSON в логгер `master.audit` (без паролей/токенов, best-effort).
