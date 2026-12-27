# Документация API

!!! warning "Аутентификация"
    Все REST-эндпоинты `/api/*` (кроме публичного allowlist: `/healthz`, `/readyz`, `/metrics`, `/api/tls/validate`) требуют `Authorization: Bearer <token>`.
    **Login endpoint в REST API отсутствует.** Токен получается через внешний Keycloak или напрямую через builtin auth (SQLite user ID).
    Для NiceGUI UI используется отдельный минимальный логин `GET/POST /login` (не `/api/*`): `Principal` сохраняется в подписанной сессии `app.storage.user` (`SECRET_KEY`), выход — `POST /login/logout`. В `MASTER_UI_AUTH_MODE=read_only` страницы доступны без логина, но мутирующие операции UI/API отклоняются `403`.

## Общее описание

API Master Service предоставляет интерфейс для управления сервисами платформы, включая развертывание, мониторинг, управление логами и резервными копиями. API следует RESTful принципам и возвращает данные в формате JSON.

### Базовый URL
```
http://localhost:8000/api
```

### Форматы данных
- **Запросы**: JSON
- **Ответы**: JSON
- **Кодировка**: UTF-8

## 2. Аутентификация и авторизация

API использует Keycloak для аутентификации и авторизации. Для доступа к защищенным эндпоинтам необходимо предоставить действующий JWT токен в заголовке Authorization.

### Получение токена

Для получения токена необходимо выполнить запрос к Keycloak серверу:

```http
POST /auth/realms/{realm}/protocol/openid-connect/token
Content-Type: application/x-www-form-urlencoded

grant_type=password&client_id={client_id}&username={username}&password={password}
```

### Использование токена

После получения токена, его необходимо передавать в заголовке всех запросов к API:

```http
Authorization: Bearer {access_token}
```

Не-allowlist `/api/*` без валидного Bearer-токена получают `401` от `MasterAccessMiddleware` до выполнения обработчика. В режиме `MASTER_UI_AUTH_MODE=read_only` мутирующие HTTP-методы API (`POST/PUT/PATCH/DELETE`, кроме read-only поиска логов) отклоняются `403`.

## 3. Эндпоинты для управления сервисами

### Получение списка сервисов

```http
GET /services
```

**Параметры запроса:**
- `visibility` (опционально): фильтр по видимости (`public`, `internal`)
- `status` (опционально): фильтр по статусу (`running`, `stopped`, `error`)

**Пример ответа:**
```json
[
  {
    "name": "my-service",
    "display_name": "My Service",
    "version": "1.0.0",
    "status": "running",
    "visibility": "public",
    "type": "docker-compose"
  }
]
```

### Получение детальной информации о сервисе

```http
GET /services/{service_name}
```

**Пример ответа:**
```json
{
  "manifest": {
    "name": "my-service",
    "display_name": "My Service",
    "version": "1.0.0",
    "description": "Service description",
    "type": "docker-compose",
    "visibility": "public",
    "status": "running"
  },
  "stats": {
    "container_name": {
      "cpu_percent": 12.5,
      "memory_usage_mb": 128.5,
      "memory_limit_mb": 512,
      "memory_percent": 25.1,
      "status": "running"
    }
  }
}
```

### Деплой/редеплой сервиса

```http
POST /services/{service_name}/deploy
```

**Тело запроса:**
```json
{
  "build": true,
  "pull": false
}
```

**Пример ответа:**
```json
{
  "success": true,
  "message": "Service deployed successfully",
  "logs": [
    "Building image...",
    "Starting containers...",
    "Service is running"
  ]
}
```

### Остановка сервиса

```http
POST /services/{service_name}/stop
```

**Пример ответа:**
```json
{
  "success": true,
  "message": "Service stopped"
}
```

### Перезапуск сервиса

```http
POST /services/{service_name}/restart
```

**Пример ответа:**
```json
{
  "success": true,
  "message": "Service restarted"
}
```

## 4. Эндпоинты для работы с логами

### Получение логов сервиса

```http
GET /logs/service/{service_name}
```

**Параметры запроса:**
- `tail` (опционально): количество последних строк или `all` (все строки).
  - отсутствует или `all` → все доступные строки (`TailSpec.All`);
  - целое `n >= 1` → последние `n` строк (`TailSpec.Lines(n)`);
  - `0`, отрицательное число или не число → `400 Bad Request`.
- `since` (опционально): время начала выборки (ISO 8601)

**Ошибки:**
- `400` — некорректное значение `tail`;
- `404` — сервис не найден.

**Пример ответа:**
```json
[
  "2023-01-01T10:00:00Z [INFO] Service started",
  "2023-01-01T10:01:00Z [INFO] Processing request",
  "2023-01-01T10:02:00Z [ERROR] Connection timeout"
]
```

### Поиск по логам сервиса

```http
POST /logs/service/{service_name}/search
```

**Тело запроса:**
```json
{
  "query": "error",
  "limit": 50
}
```

**Пример ответа:**
```json
[
  "2023-01-01T10:02:00Z [ERROR] Connection timeout",
  "2023-01-01T10:05:00Z [ERROR] Database connection failed"
]
```

### Экспорт логов сервиса

```http
GET /logs/service/{service_name}/export
```

Возвращает текстовый файл с логами сервиса (`text/plain`). Экспорт выполняется
через `LogOperations.export_logs(service, TailSpec.All, principal)` и по умолчанию
включает все логи контейнера (`tail="all"` в Docker SDK; `tail=0` не передаётся).
Чтение/поиск/экспорт выполняются через прикладной фасад `LogOperations`
(`app/application/log_operations.py`); прямой доступ роутов/UI к
`app.state.log_manager` не используется.

**Аудит и ограничения:**
- Экспорт — привилегированная операция: требуется Bearer-токен, в `read_only` возвращается `403`.
- Успешный/неуспешный экспорт пишет `AuditEvent(action="logs.export", service=<service_name>, outcome=ok|not_found|invalid|failed)` с `Principal` в логгер `master.audit` (JSON, без секретов).
- `404` — сервис не найден; `400` — недопустимый путь экспорта; `500` — ошибка экспорта.

## 5. Эндпоинты для работы с бэкапами

Все операции бэкапов выполняются через прикладной фасад `BackupOperations`
(`app/application/backup_operations.py`); роуты и UI не обращаются к
`KopiaBackupManager` напрямую, а restore/delete работают только по
authoritative `BackupRecord` (ID-only контракт, ADR-004/ADR-006).

### Создание бэкапа

```http
POST /backups/{svc}/backup
```

**Тело запроса:**
```json
{
  "dry_run": false,
  "reason": "manual"
}
```

**Пример ответа:**
```json
{
  "success": true,
  "message": "Backup created for service 'my-service'",
  "snapshot_id": "k1234567890abcdef",
  "dry_run": null,
  "target": null
}
```

**Ошибки:** `400` — некорректное значение/`backup_disabled`; `404` — сервис не найден;
`409` — операция уже выполняется; `502`/`503`/`504` — сбой/недоступность/timeout Kopia.

### Получение списка бэкапов

```http
GET /backups/{svc}
```

Список формируется из `BackupRecord` сервиса; записи со `status="deleted"`
(soft-delete) отфильтрованы.

**Пример ответа:**
```json
[
  {
    "snapshot_id": "k1234567890abcdef",
    "service_name": "my-service",
    "status": "created",
    "created_at": "2026-01-01T10:00:00Z",
    "size_bytes": 10485760,
    "retention_days": 7
  }
]
```

**Ошибки:** `404` — сервис не найден.

### Восстановление из бэкапа (только по ID)

```http
POST /backups/{svc}/restore/{snapshot_id}
```

**Тело запроса (опционально):**
```json
{
  "target": "/services/public/my-service",
  "force": false
}
```

`service_name` в body не принимается и не является авторитетным: сервер
загружает `BackupRecord` по `snapshot_id`, берёт сервис из записи и сверяет с
`{svc}` из пути. `target` обязан резолвиться внутри разрешённого
`SERVICES_PATH` (path traversal отклоняется до вызова Kopia).

**Пример ответа:**
```json
{
  "success": true,
  "message": "Restore completed for service 'my-service'",
  "snapshot_id": "k1234567890abcdef",
  "target": "/services/public/my-service"
}
```

**Ошибки:**
- `400` — невалидный `snapshot_id`/`target`, `path_traversal`, `invalid_value`;
- `404` — `snapshot_not_found` (записи нет) или сервис не найден;
- `409` — `snapshot_deleted` (запись помечена удалённой),
  `snapshot_service_mismatch` (`{svc}` не совпал с `record.service_name`),
  `operation_in_progress`;
- `502`/`503`/`504` — `kopia_failed`/`kopia_unavailable`/`timeout`.

При `snapshot_deleted`/`snapshot_service_mismatch` Kopia/скрипт restore не
вызывается.

### Удаление снапшота (только по ID)

```http
DELETE /backups/snapshot/{snapshot_id}
```

Удаление выполняется только по authoritative `BackupRecord`. После успешного
удаления в Kopia запись остаётся строкой со `status="deleted"` (soft-delete);
`list`/`list_snapshots` такие записи фильтруют.

**Пример ответа:**
```json
{
  "success": true,
  "message": "Snapshot k1234567890abcdef deleted",
  "snapshot_id": "k1234567890abcdef"
}
```

**Ошибки:** `400` — невалидный `snapshot_id`; `404` — `snapshot_not_found`;
`409` — `snapshot_deleted` (уже удалён) или `operation_in_progress`;
`502`/`503`/`504` — ошибки Kopia.

### Аудит

Каждая мутация (`create`, `restore`, `delete`, `retention`) пишет
`AuditEvent(principal, action, object_id, service, outcome, error_code)` в
логгер `master.audit` (структурный JSON, без секретов). В `read_only`-режиме
мутирующие запросы отклоняются `403` до выполнения фасада.

### Типизированные ошибки и HTTP-коды

`BackupOperations` возвращает `OperationResult[T]` с
`OperationError(kind, reason, object_id)`; `kind` — закрытый набор (маппинг
`KopiaOutcome.kind` + доменные ошибки). Роуты мапят `kind` в HTTP-код таблицей
`ERROR_HTTP_STATUS` (`app/api/routes/backups.py`, спека §4.4), UI показывает
локализованное сообщение по `kind`, а аудит фиксирует `outcome`/`error_code`.

| `kind` | HTTP | Когда | `audit.outcome` |
|---|---|---|---|
| `invalid_value` | 400 | невалидный `snapshot_id`, `retention_days` вне `1..3650`, некорректные параметры | `invalid` |
| `path_traversal` | 400 | `target` restore вне `SERVICES_PATH`/`CORE_PATH` (включая symlink-побег) | `invalid` |
| `backup_disabled` | 400 | `backup.enabled=false` у сервиса (`create`; `restore` без `force`) | `invalid` |
| `source_not_found` | 400 | каталог сервиса для `create` отсутствует | `not_found` |
| `source_empty` | 400 | в каталоге сервиса нет ни одного регулярного файла (снапшот не создаётся) | `invalid` |
| `service_not_found` | 404 | сервис отсутствует в `ServiceConfigCatalog` | `not_found` |
| `snapshot_not_found` | 404 | нет authoritative `BackupRecord` по `snapshot_id` | `not_found` |
| `snapshot_deleted` | 409 | запись помечена `status="deleted"` (или снапшот уже удалён) | `conflict` |
| `snapshot_service_mismatch` | 409 | `{svc}` не совпал с `record.service_name` (Kopia не вызывается) | `denied` |
| `operation_in_progress` | 409 | lock сервиса/снапшота занят другой операцией (UI/API ждут `KOPIA_LOCK_TIMEOUT_S`, планировщик — `0`) | `conflict` |
| `cancelled` | 409 | операция отменена | `failed` |
| `kopia_failed` | 502 | ненулевой exit Kopia, частичный отказ retention, невалидный manifest ID | `failed` |
| `not_configured` | 503 | не задан `KOPIA_REPOSITORY_PASSWORD` (реальная операция) | `unavailable` |
| `kopia_unavailable` | 503 | Kopia-сервер/скрипт недоступен | `unavailable` |
| `timeout` | 504 | превышен `KOPIA_TIMEOUT_*` операции | `timeout` |
| `failed` | 500 | внутренняя ошибка (БД/репозиторий/непредвиденный сбой) | `failed` |
| неизвестный `kind` | 500 | закрытый fallback | `failed` |

Успешная мутация пишет `audit.outcome=ok` и `error_code=null`. Секреты и
пароли в ответы, логи и аудит не попадают (`reason`/`stderr_tail` очищаются
gateway). Занятость lock (`operation_in_progress`) также пишется в аудит с
`outcome=conflict` и лог с ключами лока (без секретов).

## 6. Эндпоинты для проверки состояния

### Проверка состояния платформы

```http
GET /health
```

**Пример ответа:**
```json
{
  "overall_status": "healthy",
  "services": [
    {
      "service_name": "my-service",
      "is_healthy": true,
      "response_time": 0.123,
      "last_checked": "2023-01-01T10:00:00Z",
      "error": null
    }
  ],
  "timestamp": "2023-01-01T10:00:00Z"
}
```

### Получение состояния здоровья конкретного сервиса

```http
GET /health/service/{service_name}
```

**Пример ответа:**
```json
{
  "service_name": "my-service",
  "is_healthy": true,
  "response_time": 0.123,
  "last_checked": "2023-01-01T10:00:00Z",
  "error": null
}
```

## 7. Форматы запросов и ответов

### Общие принципы

- Все эндпоинты возвращают данные в формате JSON
- Даты и временные метки представлены в формате ISO 8601
- Все ответы содержат поля `success` и `message` для индикации результата операции

### Стандартные поля ответов

```json
{
  "success": true,
  "message": "Operation completed successfully",
  "data": {}
}
```

## 8. Коды ошибок

### HTTP статусы

- `200 OK` - Запрос успешно выполнен
- `201 Created` - Ресурс успешно создан
- `400 Bad Request` - Некорректный запрос
- `401 Unauthorized` - Неавторизованный доступ
- `403 Forbidden` - Доступ запрещен
- `404 Not Found` - Ресурс не найден
- `500 Internal Server Error` - Внутренняя ошибка сервера

### Стандартный формат ошибок

```json
{
  "detail": "Error description"
}