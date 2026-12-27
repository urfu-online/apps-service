# ADR-004: Единая граница доступа Master — auth для HTTP/NiceGUI/Socket.IO, прикладной фасад и ID-only контракт

- **Статус**: accepted (2026-12-27, remediation-план ветки `platform-cli-v2`)
- **Связанные**: [ADR-005](ADR-005-service-backup-source-of-truth-and-retention.md),
  [ADR-006](ADR-006-kopia-integration-boundary.md), [ADR-007](ADR-007-cli-v2-port-contracts.md),
  [ADR-009](ADR-009-cli-v2-output-argv-exit-codes.md)
- **Findings**: H2, H5, X7 (частично H3/H4 — экспозиция опасных операций)
- **Источник**: [`docs/reviews/2026-12-27-platform-cli-v2-consolidated-report.md`](../reviews/2026-12-27-platform-cli-v2-consolidated-report.md)

## Контекст

Master имеет две поверхности входа в одно изменяемое состояние:

1. **FastAPI HTTP API** — роуты защищены `Depends(get_current_user)` из
   `_core/master/app/core/security.py`; middleware в `_core/master/app/main.py` —
   только CORS.
2. **NiceGUI UI (in-process) + Socket.IO/event callbacks** — страницы
   `@ui.page` (`_core/master/app/main.py:516-548`) и обработчики событий
   вызывают `app.state.discovery`, `app.state.backup`, `app.state.log_manager`
   напрямую (`_core/master/app/ui/backups_page.py:31-33,345,390-542`,
   `_core/master/app/ui/logs_page.py:148-186`). FastAPI-dependency на них не
   распространяется; Socket.IO-события не проходят через auth.

Следствия:

- опасные операции (create/restore/delete/retention/export) доступны через UI
  без аутентификации;
- Master опубликован как `8001:8000` (`_core/master/docker-compose.yml:10-11`) —
  API/UI обходят Caddy;
- UI доверяет клиентским данным: таблица передаёт `props.row.backup_data` из
  браузера (`backups_page.py:209,247-261`), callback берёт `service_name` из
  payload (`backups_page.py:390-425`) → cross-service подмена при restore (H5);
- нет principal и следа аудита привилегированных мутаций (X7).

Решение нужно до P0-правок: H2/H5 — блокеры релиза, а изменение границы
затрагивает `main.py`, API-роуты, все UI-страницы и compose.

## Решение

### 1. Единая точка принуждения доступа

Вводится один слой доступа `app/core/access.py` (или `app/security/access.py`)
с двумя объектами:

- **`Principal`** — frozen dataclass: `user_id`, `username`, `auth_provider`,
  `roles: tuple[str, ...]`. Резолвится один раз на запрос/соединение из
  существующего `AuthProvider` (`BuiltInAuthProvider` /
  `KeycloakAuthProvider`); обработчики получают `Principal`, а не сырой `dict`.
- **`AccessGuard`** — единственное место проверки прав:
  - `require_principal(request)` — для HTTP/ASGI;
  - `require_session(client)` — для NiceGUI-страницы и каждого callback;
  - `require_mutation(principal)` — для любой мутирующей операции.

Принуждение покрывает **все три поверхности**:

1. **HTTP API.** `MasterAccessMiddleware` (ASGI) проверяет запрос до роутинга:
   публичный allowlist строго фиксирован — `/healthz`, `/readyz`, `/metrics`,
   `/api/tls/validate` (вызывается Caddy on_demand_tls), маршруты логина/статики
   страницы логина. Всё остальное (`/api/*`, UI-страницы, `/socket.io`) требует
   аутентифицированного principal; для API сохраняется Bearer-контракт
   `get_current_user` (401 без/с невалидным токеном). Отказ — до выполнения
   обработчика.
2. **NiceGUI-страницы и event callbacks.** Все страницы регистрируются через
   обёртку `authorized_page(...)`; все `on_click`, `on_change`,
   `table.on(...)`, `ui.on(...)` — через `authorized_callback(...)`.
   Необёрнутый callback в UI-коде — ошибка ревью/линта; негативные тесты
   вызывают callback без сессии и получают отказ (403/ошибка события), а не
   выполнение. Скрытие/disable кнопок — только UX, не принуждение.
3. **Socket.IO.** Анонимное подключение к `/socket.io` отклоняется на
   handshake (middleware); principal соединения сохраняется на клиенте; каждое
   мутирующее событие повторно проверяется `require_mutation(principal)` на
   сервере (защита от подмены/устаревшей сессии).

### 2. Прикладной фасад вместо `app.state.*` из UI/API

Вводится прикладной слой `app/application/`:

- `BackupOperations` — create/list/restore/delete/retention/export-метаданные;
- `LogOperations` — получение/поиск/экспорт логов;
- при необходимости `ServiceOperations` для мутаций сервисов.

Правило: **ни UI, ни HTTP-роуты не обращаются к `app.state.discovery`,
`app.state.backup`, `app.state.log_manager`, `app.state.docker` напрямую.**
И UI, и API вызывают один и тот же метод фасада с одним `Principal`.
Зависимости фасада (`ServiceConfigCatalog` из ADR-005, `KopiaGateway` из
ADR-006, `BackupRepository`, `LogExporter`, `AuditSink`) инжектируются в
composition root (`startup_tasks`), а не берутся через `from app.main import app`.

### 3. Правило «клиент передаёт только ID, сервер загружает авторитетную запись»

- UI/API для restore/delete принимают только `snapshot_id` (после валидации
  формата) и необязательные параметры операции (`target`, `force`).
  `service_name` из клиентского payload не является авторитетным.
- `BackupOperations.restore(snapshot_id, ...)` загружает `BackupRecord` по
  `snapshot_id`, берёт `service_name` и `status` из записи; если клиент передал
  `service_name`/`svc` и он не совпадает с записью — отказ
  `snapshot_service_mismatch` (400/409), без выполнения restore.
- `delete(snapshot_id)` аналогично работает только с authoritative записью;
  `retention(service_name, retention_days)` проверяет сервис по каталогу
  конфигурации, а не по данным формы.
- Таблица UI хранит только `snapshot_id` в строке/событии; полные данные строки
  перечитываются фасадом на сервере.
- Целевой путь restore: по умолчанию — каталог сервиса из authoritative
  каталога; явный `target` обязан резолвиться внутри разрешённых корней
  (`SERVICES_PATH` и корень `_core`, см. ADR-006), иначе
  `PathTraversalError` → 400.

### 4. Сетевая политика

- В production-конфигурации (`_core/master/docker-compose.yml`) публикация
  `8001:8000` удаляется; используется `expose: ["8000"]` (доступ только внутри
  `platform_network`). Наружу Master доступен только через Caddy-маршрут
  (`_core/caddy`, существующий internal subfolder `/admin`) и только с
  прохождением `AccessGuard`.
- В dev-compose (`docker-compose.dev.yml`) порт допускается только как
  `127.0.0.1:8001:8000`, не `0.0.0.0`.
- Тест на compose-манифест фиксирует отсутствие `8001:*`/`8000:*` в
  production-сервисе master.

### 5. Bounded-вариант до полноценного login / read-only

Для этого релиза фиксируется минимальный рабочий вариант:

- **UI-сессия**: страница/форма логина проверяет `username`/`password` через
  существующий `AuthProvider.authenticate()`; результат (`Principal`) хранится
  в подписанной NiceGUI-сессии (`app.storage.user`, подпись — `SECRET_KEY`).
  Без сессии UI-страницы показывают форму логина; мутирующие callbacks
  отклоняются.
- **Read-only fallback**: режим `MASTER_UI_AUTH_MODE=read_only` (только для
  ограниченного rollout/dev) рендерит страницы без логина, но **все** мутации
  UI отклоняются `require_mutation` (403), а HTTP API мутации по-прежнему
  требуют Bearer. Значение по умолчанию — `required` (логин обязателен).
  Если auth-провайдер не сконфигурирован/недоступен — UI ведёт себя как
  `read_only` (fail-closed), а не открывает мутации.
- Полноценный OIDC/Keycloak browser-flow, RBAC и тонкий SPA-клиент — вне scope.

### 6. Principal и audit привилегированных операций

- Каждая мутация через фасад (`create`, `restore`, `delete`, `retention`,
  `export`, изменение конфигурации) получает `Principal` и пишет
  `AuditEvent(ts, principal, action, object_id, service, outcome, error_code)`
  в `AuditSink`.
- Bounded-реализация `AuditSink`: структурная JSON-строка в логгер
  `master.audit` (без секретов/паролей/токенов); запись аудита best-effort и не
  отменяет уже выполненную операцию. Тесты проверяют, что для каждой операции
  зафиксированы principal, действие и объект.
- Персистентное хранилище аудита, retention и экспорт — редизайн вне scope.

## Альтернативы

1. **Защитить только FastAPI + скрыть опасные кнопки в UI.** Отклонено:
   event callbacks и Socket.IO остаются обходным путём; скрытие кнопок не
   является принуждением; H2/H5 сохраняются.
2. **Добавить `Depends(get_current_user)` только на `@ui.page`.** Отклонено:
   dependency не покрывает события/сокеты; внутристраничные callback'и и
   long-lived соединения остаются без проверки; не решает trust boundary
   клиентского payload.
3. **Вынести NiceGUI в отдельный сервис/тонкий SPA-клиент, работающий только
   через авторизованный API.** Отклонено в рамках релиза: большой редизайн
   (сборка, сессии, деплой нового компонента), не нужен для закрытия P0.
4. **Только сетевое ограничение (убрать 8001, оставить UI за Caddy).**
   Отклонено: Caddy публикует UI/API на платформенном домене; без прикладной
   проверки доступ остаётся открытым.

## Последствия

**Положительные**: одна точка проверки и один прикладной фасад для API и UI;
H5 закрывается на доменной границе (authoritative запись); опасные операции
недоступны анонимно; появляется principal и аудит; негативные тесты на обе
поверхности.

**Отрицательные**: требуется минимальный UI-логин и перенос логики страниц на
фасад; доступ к `localhost:8001` в проде меняется (нужен Caddy/локальный
port-forward); `MASTER_UI_AUTH_MODE=read_only` — временный компромисс для
rollout.

**Нейтральные**: DTO мутаций сужаются до ID/параметров операции; клиенты,
передававшие `service_name`/`backup_data`, переводятся на ID; внутренние
вызовы `app.state.*` заменяются инжектированным фасадом.

## Границы

**Минимальный bounded-фикс этого релиза:**

- `Principal`, `AccessGuard`, ASGI-middleware с allowlist, обёртки страниц и
  всех callbacks/событий;
- `BackupOperations`/`LogOperations` как единственный вход UI/API; ID-only
  контракт и загрузка authoritative `BackupRecord` в фасаде;
- удаление публикации `8001` в production compose;
- минимальная UI-сессия + fail-closed `read_only`;
- `AuditSink` (структурный лог) и фиксация principal во всех мутациях;
- негативные HTTP/event/WS-тесты на create/restore/delete/retention/export и
  cross-service restore.

**Редизайн вне scope:**

- отдельный фронтенд/SPA и отказ от in-process UI;
- полноценный OIDC/Keycloak browser SSO, RBAC/ABAC-матрица ролей;
- постоянное хранилище аудита, экспорт в SIEM, квоты/rate limiting;
- внешний периметр (WAF, mTLS между Caddy и Master) сверх сетевой политики
  compose.

## Ссылки

- Findings: H2, H5, X7; контекст — сводный отчёт §2, §3, §4, §5.1.
- Код: `_core/master/app/main.py:275-281,516-548`,
  `_core/master/app/core/security.py`,
  `_core/master/app/api/routes/backups.py`,
  `_core/master/app/api/routes/logs.py`,
  `_core/master/app/ui/backups_page.py`,
  `_core/master/app/ui/logs_page.py`,
  `_core/master/docker-compose.yml:10-11`.
