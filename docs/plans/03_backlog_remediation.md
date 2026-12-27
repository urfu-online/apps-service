# Бэклог remediation-плана `platform-cli-v2`

**Спецификация:** [`03_tech_spec_remediation.md`](03_tech_spec_remediation.md).
**Входы:** принятые ADR-004…009; сводный отчёт ревью; завершённое X9-расследование
[`docs/reviews/2026-12-27-backup-scheduler-investigation.md`](../reviews/2026-12-27-backup-scheduler-investigation.md)
(дефекты B1–B7 включены в задачи Фазы 2).

## Легенда

| Обозначение | Значение |
|---|---|
| `TФ.Н` | Задача фазы Ф, номер Н |
| 🔒 | Задача-владелец горячего файла в текущей последовательности |
| ∥ | Параллельная группа (WIP ≤ 3–4 задач на точку синхронизации) |
| ⛓️ Зависимости | Задачи, которые должны быть завершены до старта |
| 📄 Файлы | Новые/изменяемые файлы (пути от корня репозитория) |
| ✅ Критерии приёмки | Проверяемые условия готовности |
| 🚫 Границы | Что не входит в задачу |
| 🧪 Тесты | Обязательное покрытие |
| 📝 Документация | Что обновить в рамках задачи |
| `investigator`/`reviewer`/`infra` | Роль-исполнитель задачи (назначается человеком) |

**Фазы:** 0 — рамки и CI-gate → 1 — P0 security/integrity → 2 — P0 backups E2E (включая X9/B1–B7)
→ 3 — P1 CLI-контракты и CI-hardening → 4 — повторный review и rollout.

**Правила работы с горячими файлами (один владелец в момент времени):**

| Горячий файл | Последовательность владельцев |
|---|---|
| `_core/master/app/services/discovery.py` | T1.1 → T2.1 → T3.2 |
| `_core/master/app/main.py` | T1.3 → T1.4 → T1.5 → T2.1 → T2.4 → T2.6 |
| `_core/master/app/ui/backups_page.py` | T1.4 → T1.5 → T2.4 → T2.8 (только фиксы приёмки) |
| `_core/master/app/api/routes/backups.py` | T1.5 → T2.4 → T2.8 (только фиксы приёмки) |
| `_core/master/app/services/kopia_backup_manager.py` | T2.2 → T2.3 |
| `_core/master/app/services/backup_models.py` | T2.1 (T2.3/T2.6 только читают) |
| `_core/master/app/core/events.py` | T2.6 |
| `_core/master/app/services/backup_scheduler.py` (new) | T2.6 |
| `docs/user-guide/backup.md` | T2.1 → T2.3 → T2.6 |
| `_core/master/app/application/backup_operations.py` | T1.5 → T2.4 |
| `_core/master/app/application/log_operations.py` | T1.4 → T2.5 |
| `_core/master/app/services/log_manager.py` / `docker_manager.py` | T2.5 (T3.4 — только `docker.py` CLI-проекта) |
| `_core/platform-cli/apps_platform/cli.py` | T3.1 → T3.5 → T3.6 |
| `_core/platform-cli/apps_platform/sources/filesystem.py` | T3.1 → T3.2 → T3.3 |
| `_core/platform-cli/apps_platform/sources/caddy.py` | T3.1 → T3.3 |
| `_core/platform-cli/apps_platform/sources/master.py` | T3.1 → T3.3 |
| `_core/platform-cli/apps_platform/sources/docker.py` | T3.1 → T3.3 → T3.4 → T3.8 |
| `_core/platform-cli/apps_platform/sources/probe.py` | T3.1 → T3.3 |
| `_core/platform-cli/apps_platform/core/models.py` | T3.2 → T3.3 → T3.4 |
| `_core/platform-cli/apps_platform/commands/status.py` | T3.3 → T3.4 → T3.5 |
| `_core/platform-cli/apps_platform/ui/renderers/*` | T3.4 → T3.5 |
| `.github/workflows/master-ci.yml` | T0.1 → T2.7 → T3.10 |
| `.github/workflows/platform-cli-ci.yml` | T3.9 (T3.2 добавляет path-trigger `_core/contracts/**` вместе с T3.9, если ещё не добавлен) |

**Вход X9 (выполнено investigator, не задача бэклога):** отчёт подтвердил B1–B7;
требования отчёта распределены в T2.1 (B5/B7 `test_backup_config`, каталог), T2.2–T2.4
(gateway/фасад/сессия на операцию), T2.6 (B1–B4/B6/B7 планировщик), T2.8 (staging scheduled).

## Граф зависимостей

```text
Фаза 0 (параллельно): T0.1 (CI gate)   T0.2 (staging harness)
                         │                   │
Фаза 1:                  │      ┌────────────┼────────────┐
                         │      ▼            ▼            ▼
                         │    T1.1         T1.2         T1.3
                         │    (H1+M2)      (X4)         (H2a)
                         │                               │
                         │                               ▼
                         │                             T1.4 (H2b)
                         │                               │
                         │                               ▼
                         │                             T1.5 (H5)
                         │                               │
Фаза 2:                  │      ┌────────────┬───────────┼──────────────┐
                         │      ▼            ▼           ▼              ▼
                         │    T2.1         T2.2        T2.5           T0.2
                         │   (catalog)   (Kopia GW)   (TailSpec)      │
                         │      │            │                         │
                         │      ├──────┬─────┘                         │
                         │      ▼      ▼                               │
                         │    T2.3 ◄───┘ (retention)                   │
                         │      │                                      │
                         │      ├──────────────┐                       │
                         │      ▼              ▼                       │
                         │    T2.4 ◄── T2.1   T2.7 (contract, T0.1)    │
                         │      │              │                       │
                         │      ▼              │                       │
                         │    T2.6 (scheduler B1–B7)                  │
                         │      │              │                       │
                         │      └──────┬───────┴───────────────────────┘
                         │             ▼
                         │           T2.8 (staging E2E + scheduled)
                         │
Фаза 3 (параллельно Фазе 2, где нет общих файлов/зависимостей):
  T3.1 (H6) ──┐
  T3.7 (M9b)  │ независимо
  T3.9 (CI)   │ (зависит T0.1)
              ▼
  T3.2 (H7/M3/M7) ◄── T1.1, T2.1, T3.1
              │
              ▼
  T3.3 (H8/H9/H10) ──► T3.4 (M4–M7 provenance) ──► T3.5 (M8) ──► T3.6 (M9a)
              │                    │
              └──────────────┬─────┴────────────► T3.8 (M9c)
                             ▼
  T3.9 ──► T3.10 (Low/docs, также T3.2)
                             │
Фаза 4:                      ▼ (все Phase 1–3)
                         T4.1 (regression/gates) ──► T4.2 (re-review/rollout)
```

## Задачи

### Фаза 0 — рамки и приёмка

#### T0.1 — Master/Caddy CI-gate с baseline-политикой 5 падений

**Что сделать.** Поднять рабочий CI-job для `_core/master/**` и `_core/caddy/**`,
который запускает unit-тесты Master и допускает только явно перечисленные 25
известных падений (baseline-файл); любое новое падение и любое устаревшее
исправленное падение (оставшееся в baseline) валит job.

**Детали.**
- Workflow `.github/workflows/master-ci.yml`: триггеры `push`/`pull_request` на
  `main`, paths: `_core/master/**`, `_core/caddy/**`, `_core/backup/scripts/**`,
  `.github/workflows/master-ci.yml`, (после T3.2) `_core/contracts/**`.
- Python 3.12, установка зависимостей Master штатным для проекта способом
  (`poetry`/requirements по `_core/master/pyproject.toml` и lock-файлу, если есть).
- Job запускает `pytest tests/unit --junitxml=...` из `_core/master`; скрипт
  `.github/scripts/compare_master_baseline.py` сравнивает множество failed node ID
  с `.github/ci/master-test-baseline.txt`: `failed_new = failed - baseline` →
  exit 1; `failed_fixed = baseline - failed` → exit 1 с подсказкой удалить
  исправленные ID из baseline; skipped/collection errors — отдельная ошибка.
- Baseline-файл создаётся снимком текущих pre-existing failed node ID (сейчас 5 записей в `.github/ci/master-test-baseline.txt`)
  (идентичны по сводному отчёту); в файле — только node ID, без комментариев с
  пересказом причин; формат один ID на строку.
- Тот же job запускает Caddy-тесты (`tests/unit/test_caddy_path_routes.py`,
  `test_routing_path.py` входят в общий unit-прогон) при изменении `_core/caddy/**`.
- Integration-тесты Master в гейт не входят до T3.9 (нужен Docker-сокет/относительные пути).

**⛓️ Зависимости.** Нет.

**📄 Файлы.** `.github/workflows/master-ci.yml` (новый),
`.github/scripts/compare_master_baseline.py` (новый),
`.github/ci/master-test-baseline.txt` (новый).

**✅ Критерии приёмки.**
- CI-job зелёный на текущем HEAD при ровно 25 разрешённых падениях.
- Искусственно добавленный/падающий тест валит job; исправление одного из 25
  без обновления baseline валит job с подсказкой.
- Изменение файла в `_core/caddy/**` или `_core/master/**` запускает job.
- Baseline содержит ровно 25 node ID, совпадающих с реальными падениями.

**🚫 Границы.** Не исправлять 25 существующих тестов; не добавлять ruff в Master;
не менять прикладной код; не включать Docker-интеграционные тесты.

**🧪 Тесты.** Локальный прогон `compare_master_baseline.py` на fake JUnit XML
(все baseline / новое падение / исправленное падение); проверка YAML workflow.

**📝 Документация.** README/комментарий workflow: как обновлять baseline (только
удалением исправленных ID); обновление `AGENTS.md` — ссылка на новый job и политику.

---

#### T0.2 — Staging-харнесс с живой Kopia: каркас и smoke

**Что сделать.** Подготовить staging-харнесс для Фазы 2: compose с реальным
Kopia-сервером и репозиторием, Master на `platform_network`, фикстурный сервис
с `backup.enabled=true`, два режима БД (fresh / existing), исполняемый сценарий
`run_e2e.py` и smoke-проверка связности.

**Детали.**
- `_core/master/tests/staging/docker-compose.staging.yml`: сервисы `kopia`
  (живой Kopia server + repository volume), `master` (сборка текущего Master,
  `SERVICES_PATH=/services`, `BACKUP_PATH=/backups`, Kopia env из `.env`/переменных
  окружения), volume для `master.db`; сеть `platform_network`.
- `kopia/` — entrypoint/конфиг репозитория для реального Kopia; пароли только из
  env, не коммитятся.
- `fixtures/service.yml` (или каталог фикстуры) — сервис с `visibility`, `routing`,
  `backup.enabled: true`, `schedule`, `retention_days`, файлы сервиса для
  непустого снапшота; `service.local.yml` не требуется.
- `run_e2e.py` (не `test_*.py`, чтобы не собирался обычным pytest): подкоманды
  `smoke` (поднять стек, дождаться `/readyz`, проверить `kopia server status`),
  `fresh-db`, `existing-db`, `scheduled` — заглушки/скелеты с понятными
  сообщениями; наполнение сценариев выполняют T2.8 и T2.6.
- `README.md`: переменные окружения (`STAGING_KOPIA_*`), как поднять/остановить,
  как пересоздать fresh DB и existing DB fixture, где смотреть логи.

**⛓️ Зависимости.** Нет.

**📄 Файлы.** `_core/master/tests/staging/docker-compose.staging.yml`,
`_core/master/tests/staging/run_e2e.py`,
`_core/kopia/entrypoint.sh` (общий prod/staging entrypoint Kopia),
`_core/master/tests/staging/fixtures/*`,
`_core/master/tests/staging/README.md` (все новые).

**✅ Критерии приёмки.**
- `run_e2e.py smoke` поднимает живой Kopia и Master, получает 200 от `/readyz`,
  успешно выполняет `kopia server status` с учётными данными из env.
- Fresh и existing DB режимы воспроизводятся отдельными томами/командами.
- Секреты не попадают в репозиторий; teardown удаляет контейнеры/тома.
- Обычный `pytest tests/unit` не запускает staging-сценарии.

**🚫 Границы.** Не production-деплой; не тестировать destructive-операции на
реальных данных; не менять прикладной код (кроме фикстур/скриптов харнесса).

**🧪 Тесты.** Ручной/CI-опциональный прогон `smoke`; проверка, что
`pytest --collect-only` не подхватывает `run_e2e.py`; валидация compose
(`docker compose config`).

**📝 Документация.** `_core/master/tests/staging/README.md`; ссылка из
`docs/development/testing.md` (основная правка docs debt — T3.10).

---

### Фаза 1 — P0 security / integrity

#### T1.1 — H1 + M2: effective visibility до валидации, legacy/unknown-type в Master discovery

**Что сделать.** Перестроить конвейер загрузки манифеста Master: эффективная
видимость из раскладки каталога попадает в модель до валидации; legacy-нормализация
`auto_subdomain` применяется только к записи без `type`; неизвестный `type` всегда
даёт warning+skip, а не падение манифеста; невалидная routing-запись отбрасывается
с диагностикой, остальные записи и сервис сохраняются.

**Детали.**
- `ServiceDiscovery._load_service`/`scan_all`: вычислить `layout_visibility`
  (`services/public`→`public`, `services/internal`→`internal`, `_core`→`internal`/core-equivalent)
  до `ServiceManifest(**data)`; передать effective visibility в нормализатор и
  валидацию; `manifest.visibility = effective_visibility`.
- Нормализатор до Pydantic-модели: запись без `type` + `auto_subdomain: true` →
  `type: auto_subdomain`; `auto_subdomain_base` → `base_domain`; запись без `type`
  + `auto_subdomain: false` → warning+skip; запись с явным `type` — legacy-поля
  игнорируются (для `type: auto_subdomain` без `base_domain` допустим alias
  `auto_subdomain_base`); `type: future` + `auto_subdomain: true` → warning+skip.
- Убрать bypass `if item.get("auto_subdomain") is True` из `filter_unknown_route_types`;
  неизвестный `type` всегда warning+skip.
- `validate_path_routes` и прочие cross-field проверки читают effective visibility;
  при нарушении отбрасывается проблемная запись с warning, остальные записи
  остаются; манифест не теряет сервис целиком.
- Расхождение YAML↔каталог: каталог `internal`, YAML `public`, есть `path` →
  effective `internal` → `path` отброшен + warning/finding; каталог `public`, YAML
  `internal`, есть `path` → effective `public` → `path` допустим, фиксируется
  mismatch-finding.

**⛓️ Зависимости.** Нет.

**📄 Файлы.** `_core/master/app/services/discovery.py`;
`_core/master/tests/unit/test_routing_path.py`;
`_core/master/tests/unit/test_discovery_normalization.py` (новый);
`docs/reference/service-yml.md` (раздел visibility/effective visibility).

**✅ Критерии приёмки.**
- Внутренний каталог + `visibility: public` + `path` не публикует path-запись;
  внешний каталог + `visibility: internal` + `path` публикует path и фиксирует
  расхождение.
- `type: future` + `auto_subdomain: true` не роняет манифест: запись пропущена
  с warning, остальные маршруты/сервис на месте.
- Legacy `auto_subdomain: true` без `type` по-прежнему нормализуется в
  `type: auto_subdomain`; с явным `type` legacy-поля не меняют тип.
- Диагностика содержит причину/код, а не только общий warning.

**🚫 Границы.** Не реализовывать здесь полный golden-контракт Master↔CLI (T3.2),
не менять Caddy-генератор/шаблоны (T1.2), не трогать CLI.

**🧪 Тесты.** Unit: оба рассогласования YAML↔каталог (Master), `internal + path`,
`public + path` при mismatch, `type: future` + legacy, legacy без `type`,
`auto_subdomain: false` без `type`, invalid path-запись отбрасывается без потери
сервиса. Тесты должны падать на исходном коде.

**📝 Документация.** Docstring `discovery.py`; правило effective visibility в
`docs/reference/service-yml.md`.

---

#### T1.2 — X4: владелец path-маршрута и fail-closed internal guard в Caddy

**Что сделать.** Сохранить владельца path-маршрута в модели генерации Caddy,
запретить рендер path для `internal`/`core` на уровне генератора и добавить
внутренний guard в шаблон, чтобы защита не зависела от порядка директив.

**Детали.**
- В `caddy_manager.py` ввести модель генерации `DomainSite(domain, primary_route,
  owner_service, owner_visibility, path_routes)` и `OwnedPathRoute(owner_service,
  owner_visibility, route)`; группировка path по домену сохраняет владельца.
- Генератор при `owner_visibility in {internal, core}` пропускает path-маршрут
  с warning/finding; не создаёт `handle`-блок для internal/core.
- `_core/caddy/templates/domain.caddy.j2`: path-`handle`-блок получает внутренний
  guard (`import internal_only`/эквивалент) при не-public владельце.
- Golden-тест: для internal-сервиса с path-записью в сгенерированном конфиге нет
  ни одного `handle`-блока этого сервиса.

**⛓️ Зависимости.** Нет (может идти параллельно T1.1).

**📄 Файлы.** `_core/master/app/services/caddy_manager.py`;
`_core/caddy/templates/domain.caddy.j2`;
`_core/caddy/snippets/internal_only.caddy` (при необходимости);
`_core/master/tests/unit/test_caddy_path_routes.py`;
`_core/master/tests/unit/test_routing_path.py`.

**✅ Критерии приёмки.**
- `DomainSite`/`OwnedPathRoute` несут сервис и effective visibility до шаблона.
- Internal/core path не рендерится; public path рендерится с guard/без регрессии
  существующих support-мостов.
- Golden-тест на отсутствие `handle` для internal path проходит.

**🚫 Границы.** Не менять TLS/ACME, не переписывать Caddy-менеджер в декларативный
renderer, не решать policy-engine вложенных путей.

**🧪 Тесты.** Unit golden для public path, internal path и core path; проверка
порядка/guard в шаблоне; regression существующих path-сценариев.

**📝 Документация.** Docstring `caddy_manager.py`; обновить описание защиты
internal path в `docs/reference/service-yml.md`/Caddy-документации (если есть
раздел о path-routing).

---

#### T1.3 — H2a + X7: единая граница доступа, HTTP middleware, principal/audit, сетевая политика

**Что сделать.** Ввести `Principal`, `AccessGuard`, ASGI-middleware с allowlist и
`AuditSink`; закрыть неаутентифицированный доступ к `/api/*`; убрать публикацию
порта Master в production compose и ограничить dev-compose loopback-адресом.

**Детали.**
- `app/core/access.py`: frozen `Principal(user_id, username, auth_provider, roles)`,
  `AuthMode` (`required`/`read_only`), `AccessGuard` с `require_principal(request)`,
  `require_session(client)`, `require_mutation(principal)`; резолв из
  `AuthProvider`/`get_current_user` без изменения Bearer-контракта.
- `app/core/audit.py`: `AuditEvent`, `AuditAction`, `AuditOutcome`, `AuditSink`
  (структурный JSON в логгер `master.audit`, без секретов, best-effort).
- `app/core/middleware.py`: `MasterAccessMiddleware` (ASGI) с публичным allowlist:
  `/healthz`, `/readyz`, `/metrics`, `/api/tls/validate`, маршруты логина/статики
  логина; остальные `/api/*` → 401 без/невалидного Bearer; UI-страницы и
  `/socket.io` — проверка/передача principal (детали страниц/событий — T1.4).
- `app/config.py`: `MASTER_UI_AUTH_MODE` (`required` default, `read_only`).
  Fail-closed: если auth-провайдер не сконфигурирован/недоступен — фактический
  UI-режим `read_only`, мутации запрещены.
- `app/main.py`: подключить middleware до роутов; инициализировать `AuditSink`
  и `AccessGuard`; не ломать `/healthz`, `/readyz`, `/api/tls/validate`.
- `_core/master/docker-compose.yml`: убрать `ports: "8001:8000"`; `expose: ["8000"]`.
  `docker-compose.dev.yml`: `127.0.0.1:8001:8000` (не `0.0.0.0`).

**⛓️ Зависимости.** Нет.

**📄 Файлы.** `_core/master/app/core/access.py` (новый),
`_core/master/app/core/audit.py` (новый),
`_core/master/app/core/middleware.py` (новый),
`_core/master/app/config.py`, `_core/master/app/main.py`,
`_core/master/app/core/security.py` (при необходимости резолва principal),
`_core/master/docker-compose.yml`, `_core/master/docker-compose.dev.yml`,
`_core/master/tests/unit/test_access_boundary.py` (новый),
`_core/master/tests/unit/test_compose_network_policy.py` (новый).

**✅ Критерии приёмки.**
- Запрос без/с невалидным Bearer к любому не-allowlist `/api/*` → 401 до
  обработчика; allowlist-маршруты доступны без токена.
- В `read_only`/при недоступном провайдере любая мутация через `require_mutation`
  отклоняется (403), UI не открывает мутации.
- Production compose не содержит публикации 8001/8000; dev — только `127.0.0.1`.
- `AuditSink` пишет JSON с principal/action/object/outcome без секретов.

**🚫 Границы.** Не реализовывать UI-обёртки/callbacks/Socket.IO (T1.4);
не добавлять OIDC browser-flow/RBAC/SIEM/rate limit; не менять Caddy-маршруты.

**🧪 Тесты.** Негативные HTTP: без токена/битый токен → 401 на `/api/backups/*`,
`/api/services/*`, `/api/logs/*`; allowlist → 200/ожидаемый код; `read_only`
→ мутация 403; тест парсинга production/dev compose (нет `8001:8000`/`8000:*`
в prod, loopback в dev); тест `AuditSink` (секреты отсутствуют в строке).

**📝 Документация.** Docstrings; документация переменной `MASTER_UI_AUTH_MODE`
и сетевой политики (README/Master docs); отметить изменение доступа к `:8001`.

---

#### T1.4 — H2b: авторизация NiceGUI-страниц, callbacks, Socket.IO, логин/сессия; `LogOperations`

**Что сделать.** Закрыть все UI-поверхности той же проверкой `AccessGuard`:
обёртки страниц/callbacks, минимальная форма логина и подписанная сессия,
read-only fail-closed, проверка Socket.IO handshake и каждого мутирующего
события; перевести UI/API логов на прикладной `LogOperations`.

**Детали.**
- В `access.py`: `authorized_page(...)` (проверка сессии, иначе форма логина),
  `authorized_callback(...)` (проверка сессии + `require_mutation` для мутаций;
  отказ — ошибка события/403, не выполнение).
- `app/ui/login_page.py`: форма логина через `AuthProvider.authenticate()`,
  сохранение `Principal` в подписанной `app.storage.user` (подпись `SECRET_KEY`);
  logout; при `read_only`/недоступном провайдере страницы рендерятся, мутации
  запрещены.
- `app/main.py`: все `@ui.page` регистрируются через `authorized_page`.
- Все UI-страницы: каждый `on_click`, `on_change`, `table.on`, `ui.on` обёрнут
  через `authorized_callback`; статический тест/линт-проверка, что в `app/ui/`
  нет необёрнутых `ui.on`/`on_click`/`table.on`/`on_change` (кроме форм логина/
  безопасных read-only элементов, явно перечисленных в allowlist).
- Socket.IO: анонимный handshake отклоняется; principal соединения сохраняется;
  каждое мутирующее событие повторно проверяет `require_mutation(principal)`.
- `app/application/log_operations.py` + `Database`/`LogManager` DI: `LogOperations`
  с методами чтения/поиска/экспорта (пока без `TailSpec` — T2.5 расширит);
  `api/routes/logs.py` и `ui/logs_page.py` вызывают фасад, а не
  `app.state.log_manager` напрямую; экспорт пишет `AuditEvent(logs.export)`
  с principal.

**⛓️ Зависимости.** T1.3.

**📄 Файлы.** `_core/master/app/core/access.py`;
`_core/master/app/ui/login_page.py` (новый);
`_core/master/app/application/log_operations.py` (новый);
`_core/master/app/main.py`;
`_core/master/app/ui/{main,services,service_detail,backups,logs}_page.py`;
`_core/master/app/api/routes/logs.py`;
`_core/master/tests/unit/test_ui_auth.py` (новый);
`_core/master/tests/unit/test_socket_auth.py` (новый);
`_core/master/tests/unit/test_log_endpoints.py`.

**✅ Критерии приёмки.**
- Каждая страница без сессии показывает логин; каждый мутирующий callback без
  сессии/в `read_only` отклоняется (не вызывает фасад/менеджер).
- Негативные event/WS-тесты: create/restore/delete/retention/export без сессии →
  отказ; с сессией обычного пользователя мутация разрешена в `required`.
- Анонимный Socket.IO handshake отклонён; событие с устаревшим/чужим principal
  отклоняется повторной проверкой.
- `api/routes/logs.py` и `ui/logs_page.py` не обращаются к `app.state.log_manager`
  напрямую.

**🚫 Границы.** Не менять ID-only контракт restore/delete и `BackupOperations`
(T1.5); не внедрять SPA/SSO/RBAC; не реализовывать `TailSpec` (T2.5);
не менять формат страниц сверх логина/защиты.

**🧪 Тесты.** Негативные HTTP/event/WS-тесты на все опасные операции; тест
`read_only`; тест статической обёрнутости callbacks; тест экспорта логов через
`LogOperations` (контракт вызова/аудит).

**📝 Документация.** Docstrings `access.py`/`LogOperations`; раздел о UI-логине
и `MASTER_UI_AUTH_MODE` в документации Master; обновить `docs/api.md` по
логам/аудиту при необходимости.

---

#### T1.5 — H5: authoritative `BackupRecord` по ID, ID-only UI/API, фасад `BackupOperations`

**Что сделать.** Ввести прикладной фасад `BackupOperations` и `BackupRepository`
(сессия на операцию); restore/delete/list работают только с authoritative
`BackupRecord` по `snapshot_id`; UI/API передают только ID и не доверяют
клиентскому `service_name`/`backup_data`; мутации получают `Principal` и аудит.

**Детали.**
- `app/repositories/backup_repository.py`: `BackupRepository(session_factory)`
  с методами `get_by_snapshot`, `insert`, `mark_deleted`, `list_for_service`;
  каждая операция открывает короткоживущую `AsyncSession` (без общего
  `AsyncSession` из `app.state`).
- `app/application/backup_operations.py`: `OperationResult`/`OperationError`,
  методы `create`, `list`, `restore`, `delete`, `retention`, `list_snapshots`.
  В этой задаче backend — адаптер над текущим `KopiaBackupManager` (интерфейс
  `KopiaGateway` Protocol уже фиксируется; реализация gateway — T2.2), чтобы
  P0-security закрылся до переработки Kopia.
- `restore(snapshot_id, target=None, force=False, principal, service_name=None)`:
  загрузить запись; нет → `snapshot_not_found`; `status=="deleted"` →
  `snapshot_deleted`; при переданном `service_name`/`svc` и несовпадении с
  `record.service_name` → `snapshot_service_mismatch` (409), Kopia/скрипт не
  вызывается; target-валидация сохраняется до T2.2.
- `delete(snapshot_id, principal)`: только по authoritative записи; после
  успешного удаления `status="deleted"` (soft-delete, строка сохраняется);
  `list`/`list_snapshots` фильтруют `deleted`.
- `retention(service_name, retention_days, principal)`: сервис из discovery/
  каталога (до T2.1 — discovery), `1..3650`; значение не меняет конфиг.
- UI: таблица хранит в строке/событии только `snapshot_id` (и отображаемые
  поля), не передаёт `backup_data`; restore callback принимает только
  `snapshot_id` (+ target/force), delete — только `snapshot_id`; create/
  retention — сервис проверяется сервером.
- API: `api/routes/backups.py` вызывает фасад; путь restore `{svc}` проверяется
  против записи (несовпадение → 409); add/mutation audit с `Principal`.
- `main.py`: DI `app.state.backup_operations`; UI/API не используют
  `app.state.backup` напрямую (совместимый алиас допустим только для старого
  кода вне UI/API).

**⛓️ Зависимости.** T1.3, T1.4.

**📄 Файлы.** `_core/master/app/repositories/backup_repository.py` (новый);
`_core/master/app/application/backup_operations.py` (новый);
`_core/master/app/models/backup.py` (при необходимости docstring статусов);
`_core/master/app/api/routes/backups.py`;
`_core/master/app/ui/backups_page.py`;
`_core/master/app/main.py`;
`_core/master/tests/unit/test_backup_operations.py` (новый);
`_core/master/tests/unit/test_backup_endpoints.py`;
`_core/master/tests/unit/test_path_traversal.py` (обновить/дополнить).

**✅ Критерии приёмки.**
- Cross-service restore через UI callback и HTTP API невозможен: при
  несовпадении `svc`/payload с записью — 409/ошибка, Kopia не вызывается.
- Restore/delete без записи/по `deleted` возвращают typed ошибку; клиент не
  может указать чужой сервис; `BackupRecord` после delete остаётся строкой со
  `status="deleted"`.
- Каждая мутация пишет `AuditEvent` с principal, action, object_id, outcome.
- UI/API не читают/не передают `backup_data` как авторитетный источник;
  `api/routes/backups.py` и `ui/backups_page.py` вызывают `BackupOperations`.
- Repository не использует общий `AsyncSession` процесса.

**🚫 Границы.** Не переписывать Kopia connection/argv/paths/timeout (T2.2); не
реализовывать retention prune (T2.3); не добавлять lock-очередь (T2.4);
не менять планировщик (T2.6).

**🧪 Тесты.** Негативные: snapshot not found, deleted, service mismatch (UI и
API, проверка отсутствия вызова backend), path traversal; успешный restore/
delete/list с fake backend; аудит-запись; сессия на операцию (fake session
factory); regression существующих backup endpoint-тестов.

**📝 Документация.** Docstrings `BackupOperations`/`BackupRepository`;
обновить `docs/api.md` (restore/delete только по ID/проверка сервиса).

---

### Фаза 2 — P0 backups end-to-end (ADR-005/006, X9/B1–B7)

#### T2.1 — ADR-005: `ServiceConfigCatalog`, синхронизация/backfill SQL-проекции, M13-модель и документация

**Что сделать.** Ввести `ServiceConfigCatalog` и SQL-проекцию declarative-конфига
с идемпотентной транзакционной синхронизацией на startup/rescan/watch и backfill
существующего `master.db`; FS-манифест — authority, `BackupRecord` сохраняется;
`kopia_policy` deprecated/ignored с warning; обновить 2 устаревших теста
`test_backup_config.py` (B7).

**Детали.**
- `app/services/config_catalog.py`: `ServiceConfigCatalog` с `list_services()`,
  `get_service(name)`, `sync(manifests) -> SyncReport(created, updated, deleted,
  unchanged)`; чтение декларативного конфига через `ConfigProjection`.
- `app/repositories/config_projection.py`: маппинг §3.2 спеки (Service/
  RoutingConfig/HealthConfig/BackupConfig; `retention_days` → `backup_configs.retention`;
  `kopia_policy` не пишется); одна транзакция: upsert `Service` по `name`,
  дочерние конфиги заменяются целиком, отсутствующие в FS сервисы удаляются;
  `backup_records` и legacy-таблицы не трогаются; ошибка → rollback, прежняя
  проекция сохраняется, ошибка логируется/отражается в readiness.
- Схема SQLite не расширяется (без Alembic/ALTER); пути сервисов вычисляются из
  `settings.SERVICES_PATH`/`_core` + visibility/name.
- Startup `main.py`: `scan_all()` → `catalog.sync(manifests)` → `caddy.regenerate_all`
  → фоновые задачи; watcher после каждого `scan_all()` вызывает sync синхронно
  с перегенерацией Caddy (debounce); явный rescan (если есть API/CLI-триггер)
  также вызывает sync.
- `backup_models.py`: `retention_days` — единственная семантика (`1..3650`);
  `kopia_policy` принимается без ошибки, но игнорируется и логирует warning
  `backup.kopia_policy is deprecated and ignored`; обновить/убрать его из
  канонической документации; legacy-ключ `retention` продолжает приниматься с
  warning (переименование в `retention_days`).
- `test_backup_config.py`: привести 2 устаревших теста (ожидания `enabled=True`
  без env и `extra="ignore"`/`kopia_policy`) к текущей модели; добавить тесты
  warning/deprecation.
- `main.py` DI: фасад/планировщик читают конфиг через каталог (T2.4/T2.6).

**⛓️ Зависимости.** T1.1, T1.5.

**📄 Файлы.** `_core/master/app/services/config_catalog.py` (новый);
`_core/master/app/repositories/config_projection.py` (новый);
`_core/master/app/services/discovery.py` (хук sync/watch);
`_core/master/app/main.py`;
`_core/master/app/services/backup_models.py`;
`_core/master/tests/unit/test_config_catalog.py` (новый);
`_core/master/tests/unit/test_backup_config.py`;
`_core/master/tests/integration/test_config_sync_backfill.py` (новый);
`docs/user-guide/backup.md`;
`docs/reference/service-yml.md`.

**✅ Критерии приёмки.**
- Fresh DB после startup sync: `services`/`backup_configs` заполнены из FS;
  `run_backup`/операции фасада находят сервис без ручных SQL-строк.
- Existing DB: расходящиеся строки перезаписаны FS с warning; сервисы,
  удалённые с FS, удалены из проекции; `backup_records` сохранены; повторный sync
  → `unchanged`; ошибка транзакции откатывает изменения.
- Watch/rescan запускает sync; удалённый сервис не попадает в каталог.
- `kopia_policy` не влияет на runtime и не передаётся в Kopia; warning логируется;
  `retention_days` валидируется `1..3650`; `test_backup_config.py` зелёный.
- `backup_records` не удаляются при удалении сервиса из FS.

**🚫 Границы.** Не вводить Alembic/миграции и новые SQL-колонки; не убирать SQL
целиком; не добавлять редактирование `service.yml` через UI/API; не
переписывать планировщик (T2.6).

**🧪 Тесты.** Fresh DB; existing DB с устаревшей строкой `Service`/`BackupConfig`;
existing DB с сервисом, удалённым с FS; повторный sync/idempotent; rollback при
ошибке; watch-trigger; `kopia_policy` warning; legacy `retention`; 2 обновлённых
теста `test_backup_config.py`.

**📝 Документация.** `docs/user-guide/backup.md` (FS — источник истины,
`retention_days`, `kopia_policy` deprecated); `docs/reference/service-yml.md`;
docstrings `config_catalog.py`.

---

#### T2.2 — ADR-006 §§1–4: `KopiaConnectionConfig`, единый env/argv, `KopiaCliGateway`, `ServicePathResolver`, timeouts

**Что сделать.** Вынести Kopia-интеграцию в единый порт: frozen
`KopiaConnectionConfig`, один env-builder/argv-builder, `KopiaCliGateway` с typed
`KopiaOutcome`; `ServicePathResolver` без хардкода путей и с проверкой непустого
источника; обязательные timeout/отмена/очистка temp для всех операций.

**Детали.**
- `app/services/kopia/connection.py`: `KopiaConnectionConfig.from_settings()`,
  `KopiaTimeouts`; приоритеты host/port/user/server_password/repository как в §7.1
  спеки; отсутствие пароля/репозитория при реальной операции → typed
  `not_configured` (не падение master на старте); `dry_run` допускает пустой
  пароль.
- `app/services/kopia/env_builder.py`: единственный `build_kopia_env(config)` и
  `build_argv(operation, ...)`; секреты только в env, не в argv/логах; redact
  stderr/сообщений.
- `app/services/kopia/runner.py`: `SubprocessRunner` с обязательным `timeout_s`,
  `cancel_event`, kill/terminate process group, duration/returncode/stderr_tail;
  `communicate()` без timeout запрещён.
- `app/services/kopia/gateway.py`: `KopiaGateway` Protocol и `KopiaCliGateway`
  (create/restore/delete/list; `apply_retention` — T2.3) — единственное место
  вызова `subprocess`; парсинг manifest ID строго `^k[0-9a-zA-Z]+$` (никакого
  `"unknown"`); невалидный ID → `kopia_failed`, запись не создаётся; dry-run
  использует тот же builder argv/команды.
- `app/services/kopia/paths.py`: `ServicePathResolver` с `services_root`/
  `core_root` из `settings.SERVICES_PATH`/конфига; `resolve_source` проверяет
  существование/директорию/≥1 регулярный файл (`source_not_found`/`source_empty`);
  `resolve_restore_target` — default authoritative каталог сервиса, явный target
  внутри разрешённых корней (symlink-побег → `path_traversal`); никаких
  `/projects/apps-service-opus/...`.
- Убрать из `KopiaBackupManager` самостоятельные `os.environ`/argv/пути:
  сделать его тонким shim/адаптером к gateway (или удалить методы после
  перевода фасада T2.4); `run_backup`/`restore`/`delete` используют gateway.
- Скрипты `kopia_backup.sh`/`kopia_restore.sh`: привести к контракту §4.2 спеки
  (env/argv, manifest ID в stdout, ошибки в stderr, без секретов в argv);
  `KOPIA_HOST/PORT/USER/SERVER_PASSWORD/REPOSITORY_PASSWORD` доходят единообразно.
- Конфиг `app/config.py`: настройки `KOPIA_*` и timeouts (значения из §7.1).

**⛓️ Зависимости.** T1.5.

**📄 Файлы.** `_core/master/app/services/kopia/{__init__,connection,env_builder,
runner,gateway,paths,models}.py` (новые);
`_core/master/app/services/kopia_backup_manager.py`;
`_core/master/app/config.py`;
`_core/backup/scripts/kopia_backup.sh`, `_core/backup/scripts/kopia_restore.sh`;
`_core/master/tests/unit/test_kopia_connection.py` (новый);
`_core/master/tests/unit/test_service_path_resolver.py` (новый);
`_core/master/tests/unit/test_kopia_gateway.py` (новый);
`_core/master/tests/unit/test_kopia_backup_manager.py`.

**✅ Критерии приёмки.**
- Ни один Kopia-метод не читает `os.environ` для Kopia в обход config; все
  операции create/restore/delete/list используют один env-builder; секретов нет
  в argv/логах.
- Пустой источник/отсутствующий каталог → `source_empty`/`source_not_found`,
  снапшот не создаётся; restore с выходом за корни → `path_traversal`.
- Timeout/cancel убивает процесс, удаляет temp, возвращает `timeout`/`cancelled`;
  `communicate()` без timeout отсутствует.
- Manifest ID парсится строго; невалидный ID → `kopia_failed` без записи.
- Dry-run возвращает актуальную команду через тот же builder; хардкода
  `/projects/apps-service-opus` нет.
- Config с другим host/port реально доходит до скрипта (unit с fake subprocess
  или fake kopia до T2.7).

**🚫 Границы.** Не реализовывать retention prune (T2.3); не менять lock/фасад
API (T2.4); не писать staging E2E (T2.8); не переходить на нативный Kopia SDK;
не переписывать оркестрацию БД.

**🧪 Тесты.** Unit: precedence env/config; единый env для всех операций; redaction;
timeout kill/temp cleanup; strict manifest ID; source empty/not found; path
traversal/symlink; dry-run argv; отсутствие `os.environ`-чтения (AST/тест с
другим env); regression `test_kopia_backup_manager.py`.

**📝 Документация.** Docstrings модулей `kopia/`; таблица Kopia env в
`docs/user-guide/backup.md` (основная правка — T2.1/T2.3, здесь синхронизировать
раздел env, если нужно; соблюдать владельца файла).

---

#### T2.3 — H4 + X2 + M13: реальный retention через list/delete, вывод `kopia_policy.sh` из runtime

**Что сделать.** Реализовать `KopiaGateway.apply_retention(service,
retention_days)` через поддерживаемые list/delete с тем же connection env;
удалять снапшоты старше `now_utc - retention_days`, сохраняя минимум один самый
свежий; убрать runtime-вызов `kopia_policy.sh --prune --keep-within`; закрепить
deprecated-статус скрипта в документации.

**Детали.**
- `apply_retention`: list_snapshots(service) → cutoff = `now_utc -
  retention_days` → выбрать timestamp `< cutoff`, исключив самый свежий (даже
  если он старше cutoff) → удалить выбранные через `delete_snapshot` с тем же
  env → вернуть `RetentionReport(service, deleted_ids, kept_ids, cutoff,
  failed_ids)`; идемпотентно; частичный отказ отражается в fail/results.
- Удалить из `KopiaBackupManager.enforce_retention` вызовы `kopia_policy.sh` и
  флаги `--prune --keep-within`; метод делегирует gateway; `kopia_policy.sh`
  не вызывается runtime (остаётся файлом, помечен deprecated в docs или
  удаляется только при подтверждении внешних пользователей — в этом релизе
  оставить deprecated).
- `KOPIA_HOST`/`KOPIA_SERVER_PASSWORD` и остальные env передаются через общий
  builder (X2); timeout retention из `KopiaTimeouts`.
- `docs/user-guide/backup.md`: убрать утверждения о `kopia_policy` как
  фактическом хранении; описать `retention_days`, правило «минимум один свежий»,
  идемпотентность, судьбу `kopia_policy.sh` (deprecated/вне runtime).

**⛓️ Зависимости.** T2.2, T2.1 (docs `backup.md` и модель retention).

**📄 Файлы.** `_core/master/app/services/kopia/gateway.py` (retention);
`_core/master/app/services/kopia_backup_manager.py` (shim/enforce);
`_core/backup/scripts/kopia_policy.sh` (deprecated-комментарий, без runtime);
`_core/master/tests/unit/test_kopia_retention.py` (новый);
`docs/user-guide/backup.md`;
`docs/reference/service-yml.md` (если требуется).

**✅ Критерии приёмки.**
- Retention удаляет старые снапшоты через list/delete с полным connection env;
  самый свежий всегда остаётся (тест: все старше cutoff → удаляются все, кроме
  самого свежего).
- `kopia_policy.sh` и флаги `--prune --keep-within` не встречаются в runtime-коде
  менеджера/gateway; `enforce_retention` возвращает typed результат/ошибку.
- Идемпотентный повторный запуск не удаляет лишнего; частичный отказ виден в
  отчёте/аудите (T2.4).
- Документация не противоречит `retention_days`.

**🚫 Границы.** Не реализовывать count/policy-engine Kopia (`--keep-daily` и
т.п.); не переписывать дампы БД; не трогать фасад/UI (T2.4) и планировщик (T2.6).

**🧪 Тесты.** Unit с fake gateway/runner: cutoff-семантика (до/на/после),
keep-newest, пустой список, частичное удаление, отсутствие env-потери
(host/password доходят), идемпотентность, отсутствие вызова policy-скрипта.

**📝 Документация.** `docs/user-guide/backup.md` (retention-семантика и
deprecated `kopia_policy.sh`); docstrings gateway.

---

#### T2.4 — ADR-006 §§5–6: финализация `BackupOperations`, locks, session на операцию, typed-маппинг UI/API

**Что сделать.** Довести `BackupOperations` до конечного контракта: каталог +
resolver + `KopiaGateway` + `OperationLocks`; lock-политика UI/API/планировщика;
authoritative restore/delete/retention со статусом `deleted`; typed-маппинг
ошибок в HTTP/UI; аудит каждой мутации; короткоживущая сессия БД на операцию.

**Детали.**
- Подключить к фасаду `ServiceConfigCatalog`, `ServicePathResolver`,
  `KopiaCliGateway`, `OperationLocks`; убрать временный адаптер над legacy
  менеджером.
- `OperationLocks`: asyncio-локи по ключам `("service", name)` и
  `("snapshot", snapshot_id)`; фиксированный порядок захвата (service → snapshot);
  `lock_timeout_s` по умолчанию `KOPIA_LOCK_TIMEOUT_S` (5с) для UI/API,
  `timeout_s=0` для `principal="scheduler"`; при занятости — `operation_in_progress`
  (409) / skip (планировщик) с логом/аудитом.
- `create`: сервис/`backup.enabled` из каталога, source из resolver (непустой),
  lock с `lock_timeout_s`, gateway create, запись `BackupRecord(status="created",
  retention_days=catalog.backup.retention_days)` только при `ok` и валидном ID;
  аудит.
- `restore`: authoritative запись, mismatch, resolver target, lock service+
  snapshot, gateway restore, аудит.
- `delete`: authoritative запись; `deleted` → `snapshot_deleted`; lock; gateway
  delete; `mark_deleted`; аудит.
- `retention`: каталог + `1..3650`; lock service; gateway apply_retention;
  отметить `BackupRecord` удалённых ID как `deleted`; значение из UI не меняет
  конфиг; аудит.
- Typed-маппинг `OperationError.kind`/`KopiaOutcome.kind` → HTTP-коды по §4.4
  спеки и UI-сообщения; API `backups.py`/UI `backups_page.py` переводятся на
  финальный фасад без `app.state.backup`.
- `BackupRepository` получает `session_factory` из `AsyncSessionLocal`; убрать
  общий `AsyncSession` из `app.state` (совместимость старого кода — через
  фабрику на операцию).
- `AuditSink` пишет principal/action/object/outcome/error_code для create/
  restore/delete/retention; секреты/пароли не пишутся.

**⛓️ Зависимости.** T1.5, T2.1, T2.2, T2.3.

**📄 Файлы.** `_core/master/app/application/backup_operations.py`;
`_core/master/app/services/kopia/locks.py` (новый);
`_core/master/app/repositories/backup_repository.py`;
`_core/master/app/main.py`;
`_core/master/app/api/routes/backups.py`;
`_core/master/app/ui/backups_page.py`;
`_core/master/tests/unit/test_backup_operations.py`;
`_core/master/tests/unit/test_operation_locks.py` (новый);
`_core/master/tests/unit/test_backup_endpoints.py`.

**✅ Критерии приёмки.**
- Все входы (HTTP, UI, будущий scheduler) используют один фасад и один lock;
  конкурентный create/retention на сервис сериализуется; UI/API при занятости
  получают 409, scheduler-политика поддерживает timeout 0.
- Restore/delete/retention работают только по authoritative `BackupRecord`/
  каталогу; cross-service подмена невозможна; `deleted` сохраняет историю.
- `BackupRecord.retention_days` берётся из каталога/манифеста, а не SQL-кэша
  или UI-поля; UI retention не меняет конфиг.
- Ошибки Kopia мапятся в типизированные HTTP-коды/сообщения; секреты отсутствуют
  в ответах/логах/аудите.
- Операции не используют общий `AsyncSession` процесса.

**🚫 Границы.** Не реализовывать retention-алгоритм (T2.3) и gateway (T2.2);
не менять планировщик/его due-логику (T2.6); не добавлять распределённую
очередь/кросс-репликовые локи.

**🧪 Тесты.** Unit: lock contention/ordering/timeout 0; typed-маппинг всех
`OperationError`/`KopiaOutcome` в HTTP; create не пишет запись при невалидном
ID; restore/delete/retention инварианты; аудит всех мутаций; session factory
(новый session на операцию); regression endpoint/UI тестов.

**📝 Документация.** Docstrings фасада/locks; `docs/api.md` — таблица ошибок
backup-операций; `docs/user-guide/backup.md` — поведение lock/ошибок (в рамках
владельца файла после T2.3).

---

#### T2.5 — M1: `TailSpec` и непустой экспорт логов

**Что сделать.** Ввести `TailSpec` (`All` | `Lines(n>=1)`), убрать передачу
`tail=0` в Docker SDK, перевести просмотр/экспорт логов (UI, API, `LogManager`,
`DockerManager`, `LogOperations`) на `TailSpec`; экспорт по умолчанию — `All`.

**Детали.**
- `app/services/tail_spec.py`: frozen `TailSpec` с вариантами `All` и
  `Lines(n: int, n>=1)`; `Lines(0)`/отрицательное отклоняется при создании.
- `LogManager.get_service_logs(service, tail: TailSpec, since=None, ...)`,
  `export_logs(service, tail: TailSpec = TailSpec.All, export_path=None)`.
- `DockerManager.get_logs(service, tail: TailSpec, since=None)`: `All` →
  Docker SDK `tail="all"` (или отсутствие параметра), `Lines(n)` → `n`;
  `tail=0` не передаётся никогда.
- UI просмотр — `Lines(1000)`, экспорт — `All`; UI/API идут через
  `LogOperations` (T1.4), `LogOperations` принимает `TailSpec`, пишет аудит
  экспорта с principal.
- API `GET /api/logs/service/{name}`: `tail` отсутствует/`"all"` → `All`;
  целое `n>=1` → `Lines(n)`; `0`/отрицательное/не число → 400.
- `api/routes/logs.py`, `ui/logs_page.py` — обновить вызовы; экспорт возвращает
  непустой файл при наличии логов контейнера.

**⛓️ Зависимости.** T1.4.

**📄 Файлы.** `_core/master/app/services/tail_spec.py` (новый);
`_core/master/app/services/log_manager.py`;
`_core/master/app/services/docker_manager.py`;
`_core/master/app/application/log_operations.py`;
`_core/master/app/ui/logs_page.py`;
`_core/master/app/api/routes/logs.py`;
`_core/master/tests/unit/test_tail_spec.py` (новый);
`_core/master/tests/unit/test_log_endpoints.py`;
тест `LogManager`/`DockerManager` (новый/существующий).

**✅ Критерии приёмки.**
- `TailSpec` отклоняет `Lines(0)`/отрицательное; `All` транслируется в
  Docker SDK без `tail=0`; `Lines(n)` передаёт `n`.
- Экспорт логов контейнера с логами создаёт непустой файл; UI-экспорт и API
  экспорт работают через `LogOperations` и `TailSpec.All`.
- `tail=0` не встречается в вызовах Docker SDK (тест-перехват/фейковый клиент).
- API `tail=0` → 400; `"all"`/отсутствие → все строки.

**🚫 Границы.** Не реализовывать streaming follow/NDJSON-логи сверх текущего
контракта; не менять формат хранения кэша логов; не менять Docker-логику
deploy/stats.

**🧪 Тесты.** Unit `TailSpec` (валидные/невалидные значения); fake Docker SDK
(проверка аргумента `tail`); `export_logs` непустой файл; `tail=0` никогда не
передаётся; API-парсинг `tail`; UI-view `Lines(1000)`/export `All`; regression
`test_log_endpoints.py`.

**📝 Документация.** Docstrings `TailSpec`/`LogManager`/`DockerManager`;
обновить `docs/api.md` по параметру `tail`; при необходимости раздел
экспорта логов в пользовательской документации.

---

#### T2.6 — X9/B1–B7: переписать планировщик (due UTC, состояние, backoff, scheduler→фасад, без fallback) и тесты

**Что сделать.** Заменить сломанный планировщик детерминированным
`ScheduledBackupRunner` с явным UTC-временем и состоянием расписания; перевести
scheduled path на `ServiceConfigCatalog`/`BackupOperations`/`KopiaGateway` с
`principal="scheduler"` и аудитом; исправить backoff/notifier/раздельные
create-retention/отмену; удалить нерабочий legacy fallback в `main.py`; привести
`test_backup_scheduler.py` к новой модели и покрыть B1–B7.

**Детали.**
- B1: `backup_scheduler.py` — `CronSchedule` (UTC), `ScheduledBackupRunner.
  due_services(now, catalog)` принимает tz-aware UTC `now` явно;
  `last_fire(now)` вычисляется croniter от `now + 1µs` через `get_prev`
  (точная граница `02:00:00.000`/`02:00:00.500`); `due = last_fire(now) in
  (last_processed_at, now]`; никакого `get_next(now)`/окна 60s. Catch-up:
  пропущенные при рестарте/простое не догоняются, baseline `now` при первом
  наблюдении/смене fingerprint; максимум один запуск сервиса на тик.
- B2: удалить `get_due_backup_services._last_run`; `SchedulerStateStore`
  (in-process, одна реплика) хранит `fingerprint = (schedule, enabled, UTC)`,
  `last_processed_at`, `last_success_at`, `last_error_at`, `in_flight`;
  `reconcile` очищает/сбрасывает состояние при удалении/`enabled=false`/смене
  schedule; `last_processed_at` обновляется после завершения операции;
  `last_success_at` — только при успешном create; неуспех повторяется на
  следующем cron-срабатывании (без немедленного retry-цикла).
- B3: цикл: один `poll_interval_s=60`; due-сервисы запускаются per-service
  задачами с `max_concurrency` (2), не блокируя тик; in-flight/lock skip;
  ошибки одного сервиса не обрывают остальные; notifier в безопасной обёртке
  (ошибка notifier только логируется); backup и retention — раздельные вызовы
  фасада/аудита (провал retention не меняет успех create); backoff только для
  ошибок цикла/каталога: один sleep в конце итерации, экспонента base=60 →
  120 → 300 (cap), успешный цикл сбрасывает в 0; отмена/kill дочерних процессов
  через `KopiaGateway`/`cancel_event`, ожидание задач с ограниченным timeout.
- B4: в `main.py` удалить ветку `app.state.backup.schedule_loop(...)` (у
  `KopiaBackupManager` нет `schedule_loop`, legacy `BackupManager` не создаётся);
  планировщик запускается после `scan_all()` + `ServiceConfigCatalog.sync()` и
  DI фасада/gateway; корректная отмена/join фоновых задач при shutdown; при
  отсутствии Kopia-конфига цикл не падает, операции возвращают typed
  `not_configured` (лог/аудит skip).
- B5/B6: scheduled path читает конфиг только через `ServiceConfigCatalog`,
  операции только через `BackupOperations` с `Principal` `scheduler`
  (`user_id="scheduler"`, `username="scheduler"`, `auth_provider="internal"`,
  `roles=("scheduler",)`), аудит; `retention_days` из каталога (не SQL-кэш/не
  FS-обход), `kopia_policy` не читается; lock policy `timeout_s=0` → skip с
  логом/аудитом; `BackupOperations`/`BackupRepository` не используют общий
  `AsyncSession` (сессия на операцию — T2.4).
- Конфиг: `BACKUP_SCHEDULER_POLL_INTERVAL_S=60`,
  `BACKUP_SCHEDULER_MAX_CONCURRENCY=2`,
  `BACKUP_SCHEDULER_BACKOFF_BASE_S=60`,
  `BACKUP_SCHEDULER_BACKOFF_MAX_S=300`; инжектируемые часы/`sleep`/runner для
  тестов.
- B7: переписать `tests/unit/test_backup_scheduler.py`: конфигурация через
  `ServiceManifest`/`ServiceConfigCatalog`, фиксированный UTC clock, реальный
  croniter (без патча bound-import), без патча глобального `asyncio.sleep`,
  изоляция состояния между тестами, env-независимость. Матрица due: daily не
  due в 14:00; due в `02:00:00.000`, `02:00:00.500`; повторный тик — нет дубля;
  следующий день; every-minute ровно раз в минуту; смена schedule/enabled/
  удаление/невалидный cron; рестарт/пропущенный тик (нет catch-up); UTC-граница.
  Scheduler-cycle: create+retention один раз; lock timeout → skip; ошибка
  создания одного не мешает следующему; retention не маскирует успех; notifier
  изолирован; отсутствие `schedule_loop` fallback; startup/отмена/kill.
  Fresh/existing DB scheduled path (tmp SQLite + sync каталога + fake gateway):
  `BackupRecord.retention_days` из манифеста, удалённый сервис не планируется,
  FS побеждает существующую строку.

**⛓️ Зависимости.** T2.1, T2.2, T2.3, T2.4.

**📄 Файлы.** `_core/master/app/services/backup_scheduler.py` (новый);
`_core/master/app/core/events.py`;
`_core/master/app/main.py`;
`_core/master/app/config.py` (настройки планировщика);
`_core/master/tests/unit/test_backup_scheduler.py` (переписан);
`_core/master/tests/unit/test_events.py` (новый, если нужен для реэкспорта/
совместимости);
`_core/master/tests/integration/test_scheduled_backups.py` (новый);
`docs/user-guide/backup.md`.

**✅ Критерии приёмки.**
- `get_due_backup_services._last_run` отсутствует; due-функция детерминирована,
  принимает `now` UTC, покрывает точную границу croniter; daily-сервис не
  запускается каждом тике; повторный тик не дублирует запуск.
- Catch-up политика зафиксирована: при рестарте/пропуске не догоняет; baseline
  `now`; на сервис не более одного запуска на тик; смена/удаление/disable
  расписания сбрасывают состояние; успех отмечается только после завершения.
- Scheduler вызывает `BackupOperations` с `principal="scheduler"`, аудитом,
  lock `timeout_s=0`; retention вызывается отдельно и не маскирует успех create;
  ошибки типизированы.
- Backoff без двойного sleep, рост до cap и сброс; notifier-ошибка не прерывает
  цикл; долгий бэкап не блокирует остальные сервисы/тик; отмена убивает
  дочерние процессы.
- Legacy fallback `app.state.backup.schedule_loop` отсутствует; scheduler
  стартует после `scan_all()` + sync; отсутствие Kopia-конфига не роняет master.
- `pytest tests/unit/test_backup_scheduler.py` зелёный, покрывает B1–B7 и
  fresh/existing DB scheduled path.

**🚫 Границы.** Не вводить распределённую очередь/общее между репликами
состояние; не менять retention-алгоритм (T2.3); не менять UI планировщика;
не добавлять новые SQL-колонки/миграции.

**🧪 Тесты.** Unit-матрица due B1/B2 (фиксированный UTC, реальный croniter);
scheduler-cycle B3/B4/B6 с моками фасада/каталога и fake clock; backoff
последовательность sleep; notifier failure; cancel/kill; отсутствие fallback;
startup order; fresh/existing DB scheduled path (B5/B7).

**📝 Документация.** `docs/user-guide/backup.md`: cron в UTC, catch-up/retry
политика, поведение при рестарте, backoff/параллельность, что scheduler ходит
через фасад и lock; docstring `backup_scheduler.py`/`events.py`.

---

#### T2.7 — Contract-тест manager↔bash-скрипты с фейковым `kopia`

**Что сделать.** Добавить контрактные тесты, запускающие реальные
`kopia_backup.sh`, `kopia_restore.sh` и gateway-операции list/delete/retention с
фейковым `kopia` на `PATH` (без monkeypatch `subprocess`): точный env/argv,
отсутствие секретов в argv, парсинг manifest ID, typed-ошибки, timeout/kill,
очистка temp.

**Детали.**
- `tests/contract/fake_kopia` (исполняемый Python-скрипт/шелл): пишет argv/env
  каждого вызова в JSONL; возвращает канонический JSON/`rootEntry.manifestID`
  для create/list, успех для restore/delete, умеет режимы: nonzero exit,
  пустой/невалидный manifest ID, зависание (sleep дольше timeout), ошибка
  соединения.
- `tests/contract/test_kopia_scripts_contract.py`: реальные скрипты
  `kopia_backup.sh`/`kopia_restore.sh` и `KopiaCliGateway` (create/restore/
  delete/list/retention) с `PATH` впереди содержащим fake `kopia`; без
  monkeypatch `subprocess`. Проверки:
  - env содержит полный набор из `build_kopia_env` с ожидаемыми значениями
    (`KOPIA_HOST/PORT/USER/SERVER_PASSWORD/REPOSITORY_PASSWORD`, repository при
    наличии) для всех операций;
  - пароли отсутствуют в argv и в логах/ошибках; argv соответствует контракту
    §4.2 спеки;
  - manifest ID парсится из stdout; невалидный ID → `kopia_failed`;
  - ненулевой exit → typed `KopiaOutcome` (не голый `RuntimeError`);
  - режим зависания → срабатывает timeout, процесс убит, temp удалён,
    `KopiaOutcome.timeout`;
  - config с другим host/port реально доходит до скриптов (не читается env в
    обход config);
  - list/delete/retention используют тот же env/runner и не вызывают
    `kopia_policy.sh`.
- Включить запуск `tests/contract` в CI-job Master (обновить workflow T0.1).

**⛓️ Зависимости.** T2.2, T2.3, T0.1.

**📄 Файлы.** `_core/master/tests/contract/fake_kopia` (новый);
`_core/master/tests/contract/test_kopia_scripts_contract.py` (новый);
`.github/workflows/master-ci.yml` (шаг contract-тестов).

**✅ Критерии приёмки.**
- Тесты запускают реальные скрипты и gateway без mock `subprocess`; при
  подмене fake `kopia` все пять операций проходят контракт.
- Проверены все пункты env/argv/секретов/парсинга/ошибок/timeout/cleanup.
- Новый несовместимый argv/env ломает контрактный тест.
- CI-job Master запускает contract-тесты; они не входят в 5 baseline (новые
  тесты должны быть зелёными).

**🚫 Границы.** Не подменяют staging с живой Kopia (T2.8); не переходить на
нативный SDK; не менять алгоритм retention (T2.3).

**🧪 Тесты.** Сам контрактный набор: позитивные сценарии create/restore/delete/
list/retention; негативные: ненулевой exit, невалидный ID, timeout/hang,
отсутствие секретов, чужой host/port, cleanup temp.

**📝 Документация.** README/комментарий в `tests/contract` о запуске и
обновлении fake `kopia`; `tests/README.md` (если есть) — как запускать contract.

---

#### T2.8 — Staging E2E с живой Kopia (fresh/existing DB + scheduled) и исправление дефектов приёмки

**Что сделать.** Прогнать обязательную приёмку ADR-006 §8 на staging-харнессе
T0.2 с живой Kopia: fresh DB и existing DB — полный цикл create → list →
restore → delete → retention → export; проверить непустой снапшот, реальное
восстановление/удаление, scheduled path через тот же фасад/каталог/аудит;
исправить дефекты, выявленные приёмкой, в пределах задач-владельцев.

**Детали.**
- `run_e2e.py fresh-db`: поднять стек с пустым `master.db`, синхронизация
  каталога на старте, выполнить API/фасадные операции (с Bearer/сессией):
  create → list → restore → delete → retention → export; проверить в Kopia/
  файловой системе, что снапшот непустой (файлы сервиса реально попали) и
  restore вернул файлы; delete перевёл `BackupRecord` в `deleted` и удалил
  снапшот; retention удалил старые и сохранил самый свежий; export логов
  непустой.
- `run_e2e.py existing-db`: старт с fixture «старая» БД (устаревшие `Service`/
  `BackupConfig`), проверить backfill FS wins и тот же цикл; `backup_records`
  сохранены.
- `run_e2e.py scheduled`: включить фикстурный сервис с cron в пределах
  тестового окна/инъекции времени; дождаться scheduled create + retention через
  `ScheduledBackupRunner`/`BackupOperations` с `principal="scheduler"`;
  проверить аудит, lock `timeout_s=0`, `retention_days` из манифеста, отсутствие
  дублей при повторном тике, catch-up/рестарт политику; для ускорения допускается
  управляемая инъекция `now`/частый cron в staging-конфиге.
- Зафиксировать результаты в `_core/master/tests/staging/ACCEPTANCE.md`: дата,
  окружение (образ Kopia/Master), сценарии, фактические результаты; без секретов.
- Найденные дефекты исправить в профильных задачах-владельцах (T2.2/T2.3/
  T2.4/T2.5/T2.6) и повторить прогон.

**⛓️ Зависимости.** T0.2, T2.4, T2.5, T2.6, T2.7.

**📄 Файлы.** `_core/master/tests/staging/run_e2e.py`;
`_core/master/tests/staging/docker-compose.staging.yml` (при необходимости);
`_core/master/tests/staging/fixtures/*`;
`_core/master/tests/staging/ACCEPTANCE.md` (новый);
фиксы в файлах T2.2–T2.6 (по факту приёмки).

**✅ Критерии приёмки.**
- Fresh DB и existing DB: полный цикл проходит на живой Kopia; снапшот непустой
  и восстановление реально возвращает файлы; delete/retention реально удаляют
  снапшоты; export логов непустой; `BackupRecord.status/retention_days`
  корректны.
- Existing DB: FS-проекция победила устаревшие строки; `backup_records`
  сохранены.
- Scheduled path: создаёт запись и применяет retention с `principal=scheduler`,
  аудитом, lock skip; `retention_days` из манифеста; нет дублей; рестарт не
  запускает catch-up; невалидный/disabled/удалённый сервис не планируется.
- `ACCEPTANCE.md` заполнен фактами прогона; секретов нет.

**🚫 Границы.** Не production smoke/rollout (T4.2); не изменять архитектуру
ради прохождения приёмки; не выполнять destructive-операции на реальных
пользовательских данных.

**🧪 Тесты.** Прогон `run_e2e.py fresh-db`, `existing-db`, `scheduled`; проверки
непустоты/восстановления/удаления/экспорта; проверка записей БД/аудита.

**📝 Документация.** `_core/master/tests/staging/ACCEPTANCE.md`;
`docs/development/testing.md` — команда запуска staging (основная правка docs
debt — T3.10).

---

### Фаза 3 — P1 CLI-контракты и CI-hardening

#### T3.1 — H6 + X12: `AppConfig` из composition root во все 8 адаптеров, удаление lazy-resolver/legacy/env-чтения

**Что сделать.** Резолвить `AppConfig` один раз в `build_ctx()` и передавать
обязательным параметром во все 8 адаптеров; добавить в `AppConfig` пути
(`services_root`, `core_root`, `caddy_conf_d`, `locks_dir`, `cache_dir`,
`user_config_path`); удалить из адаптеров lazy `make_app_config()`,
`_resolve_config()`, импорты `legacy_cli` и чтение `SERVICES_ROOT`/
`OPS_PROJECT_ROOT` из env.

**Детали.**
- `config.py`: новые поля `AppConfig`; `services_root` = `SERVICES_ROOT` (env,
  читается только здесь) иначе `root / ops_config.services_path` (дефолт
  `services`); `core_root` = `root / ops_config.core_path` (дефолт `_core`);
  `caddy_conf_d = core_root/caddy/conf.d`; `locks_dir`, `cache_dir`,
  `user_config_path` — резолвленные существующие пути XDG/runtime.
- `cli.py`: `build_ctx`/`_default_adapters` создают каждый адаптер
  `FilesystemDiscovery(config)`, `CaddyAdapter(config)`, `MasterAdapter(config)`,
  `DockerAdapter(config)`, `ProbeAdapter(config)`, `LocksManager(config)`,
  `CacheAdapter(config)`, `JournalAdapter(config)` — без `Optional[AppConfig]`
  (тесты могут переопределять явные пути именованными параметрами).
- `sources/filesystem.py`: `_services_root` больше не читает env напрямую;
  использует `config.services_root`.
- `sources/caddy.py`, `sources/master.py`, `sources/docker.py`,
  `sources/probe.py`, `sources/{locks,cache,journal}.py` — конструктор с
  обязательным `AppConfig`; удалить lazy resolvers и импорт `legacy_cli` (включая
  `_Exit`/печать v1) из v2-адаптеров; `legacy_cli` остаётся только границей v1.
- Архитектурный тест: AST/импорты v2-адаптеров не содержат
  `legacy_cli`, `make_app_config`, `os.environ.get("SERVICES_ROOT"/"OPS_PROJECT_ROOT")`.

**⛓️ Зависимости.** Нет (CLI-трек может идти параллельно Фазе 2 после T1; хот-файлы
не пересекаются с Master-треком).

**📄 Файлы.** `_core/platform-cli/apps_platform/config.py`;
`_core/platform-cli/apps_platform/cli.py`;
`_core/platform-cli/apps_platform/sources/{filesystem,caddy,master,docker,probe,locks,cache,journal}.py`;
`_core/platform-cli/tests/test_config_v2.py`;
`_core/platform-cli/tests/test_ctx.py`;
`_core/platform-cli/tests/test_architecture_imports.py` (новый);
`_core/platform-cli/tests/test_sources.py`;
`_core/platform-cli/docs/platform-cli-v2-spec.md` (§11.1/§11.2).

**✅ Критерии приёмки.**
- Все 8 адаптеров получают один и тот же объект `AppConfig`; конфликтующие
  `--project-dir`/`OPS_PROJECT_ROOT`/`SERVICES_ROOT` дают один корень во всех
  адаптерах.
- Ни один v2-адаптер не вызывает `make_app_config`, не импортирует `legacy_cli`,
  не читает `SERVICES_ROOT`/`OPS_PROJECT_ROOT` из env (AST/импорт-тест).
- `info`/пути в `AppConfig` содержат резолвленные `services_root`, `core_root`,
  `caddy_conf_d`, `locks_dir`, `cache_dir`, `user_config_path`.
- Тесты с явным `AppConfig`/fake не требуют monkeypatch внутренних имён.

**🚫 Границы.** Не менять сигнатуры портов на `SourceOutcome`/`ExecutionContext`
(T3.3); не вводить missing-root exit 3 (T3.3); не менять legacy v1 entrypoint
(T3.7); не менять список 8 портов.

**🧪 Тесты.** Конфликт `--project-dir`/env; проверка конструкторов/`build_ctx`
с fake adapters; AST-тест импортов; regression config/ctx/sources; тест
отсутствия env-чтения в адаптерах.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md` §11.1–11.2;
docstrings `config.py`/`cli.py`; при необходимости README CLI о
`SERVICES_ROOT`/приоритетах.

---

#### T3.2 — H7 + M3 + M7 (parser): канонический routing/manifest-контракт, golden Master↔CLI, диагностика

**Что сделать.** Ввести единый repo-level контракт `_core/contracts/manifest/`
(schema + golden-кейсы); реализовать в Master и CLI одинаковую нормализацию
(канонический `type: auto_subdomain`, legacy только без `type`, unknown-type
skip, `routing: none`) и полный cross-field набор (M3); довести диагностику M7
(сохраняемые issue codes, безопасный env-placeholder URL, origin/kind CaddyRoute,
synthetic vs orphan).

**Детали.**
- `_core/contracts/manifest/manifest-routing.schema.json` и
  `manifest-routing-cases.json` по §3.3.4 спеки: кейсы valid/invalid/legacy/
  unknown-type/internal+path/visibility-mismatch/routing-none/path-shadow; оба
  проекта читают один файл; parity-тест «Master↔CLI golden» в каждом проекте.
- Master: выделить `routing_contract.py`/нормализатор+валидатор с полным
  cross-field набором (domain/subfolder/port/path/auto_subdomain, дубли,
  path-композиция, internal+path, routing:none, path-shadow warning); discovery
  использует его после effective visibility (T1.1); невалидная запись
  отбрасывается с диагностикой, остальные сохраняются.
- CLI: `Routing` enum добавляет `AUTO_SUBDOMAIN`; новый `core/manifest_contract.py`
  с `normalize(raw, layout_visibility, service_name) -> NormalizeResult`,
  `validate(manifest) -> list[Diagnostic]`, `resolve_env_placeholder(value, env)`;
  `sources/filesystem.py` использует его; `validators/manifest.py` выдаёт полный
  набор проверок/кодов, не только `routing-entry`; поддержать `routing: none`.
- CLI M7: `ManifestIssue(ref, code, detail)` (модель + discovery), сохранение
  исходных issue codes/деталей (YAML syntax/not-mapping/no-access различаются);
  env-placeholder `${VAR}`/`${VAR:-default}`: неразрешённый → URL `None` +
  finding `manifest/unresolved-env`, сырой placeholder не выводится;
  `CaddyRoute.origin` (`generated`/`synthetic`/`manual`) и `kind`
  (`proxy_route`/`synthetic_site`) в `core/caddy_parse.py`/`models.py`;
  `validators/caddy.py` не считает synthetic site proxy-маршрутом и не даёт
  ложный `caddy/orphan-route`.
- Обновить Приложение B спеки и `docs/reference/service-yml.md` под каноническую
  схему (включая `auto_subdomain` как тип и legacy-алиасы).

**⛓️ Зависимости.** T1.1, T1.2, T2.1, T3.1.

**📄 Файлы.** `_core/contracts/manifest/manifest-routing.schema.json`,
`_core/contracts/manifest/manifest-routing-cases.json` (новые);
`_core/master/app/services/routing_contract.py` (новый/выделенный);
`_core/master/app/services/discovery.py`;
`_core/platform-cli/apps_platform/core/models.py`;
`_core/platform-cli/apps_platform/core/manifest_contract.py` (новый);
`_core/platform-cli/apps_platform/core/validators/manifest.py`;
`_core/platform-cli/apps_platform/core/caddy_parse.py`;
`_core/platform-cli/apps_platform/core/validators/caddy.py`;
`_core/platform-cli/apps_platform/sources/filesystem.py`;
`_core/master/tests/unit/test_manifest_parity.py` (новый);
`_core/master/tests/unit/test_routing_path.py`;
`_core/platform-cli/tests/test_manifest_contract.py` (новый);
`_core/platform-cli/tests/test_validators.py`;
`_core/platform-cli/tests/test_sources.py`;
`_core/platform-cli/tests/test_catalog.py`;
`_core/platform-cli/docs/platform-cli-v2-spec.md` (Приложение B);
`docs/reference/service-yml.md`;
`.github/workflows/platform-cli-ci.yml` (path-trigger `_core/contracts/**` вместе с T3.9).

**✅ Критерии приёмки.**
- Оба проекта на каждом golden-кейсе дают одинаковые canonical entries,
  effective visibility и коды диагностик.
- CLI принимает `type: auto_subdomain` и legacy-формы (нормализация только без
  `type`), отвергает/отбрасывает невалидные cross-field конфигурации, как Master;
  `routing: none` поддержан обоими.
- `type: future` + `auto_subdomain: true` → warning+skip, не падение; path для
  internal отбрасывается; path-shadow — warning.
- M7: issue codes сохраняются; env-placeholder не выводится сырым; synthetic
  site не даёт orphan-route; `CaddyRoute.origin/kind` заполнены.
- Spec-gate: схема/кейсы/Приложение B согласованы.

**🚫 Границы.** Не создавать общий Python-пакет валидатора для двух проектов;
не переписывать Caddy в декларативный renderer; не решать policy-engine
вложенных путей; не менять генератор path-владельца (T1.2) и status-строки
(T3.4).

**🧪 Тесты.** Parity-тест обоих проектов на всех golden-кейсах; unit CLI/Master
на legacy/unknown/internal+path/visibility-mismatch/routing-none/path-shadow;
M7 env-placeholder/synthetic-origin/issue-code-detail; regression существующих
manifest/caddy-валидаторов.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md`
Приложение B; `docs/reference/service-yml.md`; docstrings `manifest_contract.py`.

---

#### T3.3 — H8 + H9 + H10 + X13 + X10: `SourceOutcome`, `FailureKind`, `ExecutionContext`, контракт деградации источника и fallback

**Что сделать.** Ввести `SourceOutcome<T>`, `OutcomeKind`, `FailedItem`,
`FailureKind` и сквозной `ExecutionContext`/deadline; перевести все I/O-порты и
адаптеры на outcome/ctx; закрыть H8/H9/H10: missing mandatory root → exit 3,
`conf.d` missing → `unavailable` / empty → `empty`, Master partial по сервисам,
fallback health только для transport, deadline в начале `run`, отклонение
завершённых future после истечения, отмена running calls/циклов.

**Детали.**
- `core/models.py`: типы из §3.3.3 спеки (`OutcomeKind`, `FailedItem`,
  `SourceOutcome`, `FailureKind`, `ExecutionContext`, `HealthResult.failure_kind`,
  `Observation.failure_kind`, `MasterInfo.http_status/failure_kind`,
  `DependencyStatus.failure_kind/http_status`).
- `core/ports.py`: обновить сигнатуры 8 портов по §4.3 (`ctx` в I/O-методах,
  `SourceOutcome` в Docker/Caddy/Master); `_ADAPTER_PORTS`/fakes/тесты обновить.
- `sources/filesystem.py`: missing/unreadable mandatory `services_root` →
  `PlatformError(config_not_found)` (exit 3), не пустой список; `info` сохраняет
  lenient-режим, но не маскирует отсутствие root успешным пустым источником;
  `manifest_issues()` возвращает `ManifestIssue`.
- `sources/caddy.py`: `routes(ctx)` → `SourceOutcome`: отсутствующий/нечитаемый
  `conf.d` → `unavailable` (`failure_kind=unknown`, reason); существующий пустой
  → `empty`; нечитаемый отдельный файл при читаемом каталоге → `partial`.
- `sources/master.py`: `health_snapshot(ctx)` → `SourceOutcome` (404 →
  `unavailable` с `failure_kind=unknown/http_non_2xx`, reason «404»; transport →
  `transport_unreachable`/`timeout`); `last_backups(ctx)` → `SourceOutcome`
  (отказ перечисления/транспорта → `unavailable`; отказ по отдельным сервисам →
  `partial` с `failed_items` и `data` по успешным); `info` — report-модель с
  `failure_kind/http_status`, exit 0.
- `sources/docker.py`: `container_facts(ctx)` → `SourceOutcome` (без stats);
  `service_stats(matches, ctx)` → `SourceOutcome`; `engine_info` — `DependencyStatus`.
- `sources/probe.py`: классификация `FailureKind` (§3.3.3), `ExecutionContext`
  timeout; `HealthResult.failure_kind`.
- `commands/status.py`: давно `ExecutionContext` создаётся в начале `run` до FS;
  секции маппятся по outcome-таблице (partial/unavailable/empty/not_queried),
  `complete` только при всех COMPLETE, `sources` только запрошенные;
  `_run_probe` fallback только при primary FAILING и
  `failure_kind in {transport_unreachable, timeout}` (HTTP 500 fallback не
  запускает); `_await_one/_await_all` проверяют deadline/cancel до принятия
  даже завершённого future, ждут `max(0, remaining)`, отменяют future,
  `shutdown(wait=False, cancel_futures=True)`; per-service циклы проб и watch
  проверяют `expired()/cancel_event` перед итерацией; адаптеры возвращают
  `unavailable(timeout)` без I/O при нулевом остатке.
- `commands/platform_ops.py` (`info`) и другие use cases: передавать ctx/использовать
  новые сигнатуры; `validate`/`catalog` при необходимости.
- X10: контракт `last_backups` фиксируется как частичный (`partial` +
  `failed_items`), без батч-эндпоинта Master (вне scope).

**⛓️ Зависимости.** T3.1, T3.2.

**📄 Файлы.** `_core/platform-cli/apps_platform/core/models.py`;
`_core/platform-cli/apps_platform/core/ports.py`;
`_core/platform-cli/apps_platform/sources/{filesystem,caddy,master,docker,probe,locks,cache,journal}.py`;
`_core/platform-cli/apps_platform/commands/status.py`;
`_core/platform-cli/apps_platform/commands/platform_ops.py` (info/ctx);
`_core/platform-cli/tests/test_models.py`;
`_core/platform-cli/tests/test_ports.py`;
`_core/platform-cli/tests/test_degradation.py`;
`_core/platform-cli/tests/test_status.py`;
`_core/platform-cli/tests/test_sources.py`;
`_core/platform-cli/tests/test_ctx.py`;
`_core/platform-cli/tests/test_cli_v2.py` (если затронуты fake adapters).

**✅ Критерии приёмки.**
- Отсутствие обязательного `SERVICES_ROOT`/каталога → `config_not_found`/exit 3
  (не пустой список/exit 0); `info` остаётся exit 0, но не сообщает успешный
  пустой источник.
- `conf.d` отсутствует → `unavailable`, пустой существующий → `empty`, битый
  файл → `partial`; `complete=false` при unavailable/partial.
- Primary HTTP 500 + живой fallback → НЕ `ok` (primary результат сохранён);
  primary connection refused + живой fallback → `ok`.
- Deadline создаётся до FS-операций; завершённый future при истёкшем deadline
  отклоняется; адаптер с нулевым остатком не делает I/O; per-service/watch
  циклы прекращают набор задач при отмене/истечении.
- Master partial `last_backups` не маскируется под complete/success.

**🚫 Границы.** Не менять закрытый список 8 портов; не переходить на async
runtime; не добавлять батч-эндпоинты Master API; не переписывать M4–M7
provenance/status-поля (T3.4), кроме необходимых outcome/ctx-полей.

**🧪 Тесты.** Негативные/regression H8 (root missing, conf.d unavailable vs
empty vs partial, Master partial), H9 (HTTP 500 без fallback, transport с
fallback, оба refused), H10 (deadline до FS, expired future, нулевой остаток,
отмена циклов); fake adapters для outcome-маппинга; обновление всех тестов
портов/fake-конфигураций.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md`
§11.2–11.3/§17.1; docstrings моделей/портов; README/тесты о новом контракте
fake-адаптеров.

---

#### T3.4 — M4–M7 + X11: provenance, деградация stats, scope/summary, diagnostic status

**Что сделать.** Довести правдивость `status`/`info`: stats деградирует отдельно
и не уничтожает факты; `ScopeSelection.explicit_service`, валидация секций,
корректные `scope/sources/summary`; отдельные provenance-поля истории Master;
`ServiceStatusRow.reason`, synthetic/orphan и сохранённые issue codes в
status/problems; аддитивные JSON-поля.

**Детали.**
- M4: `DockerReader.container_facts()` только ps+inspect; stats отдельным
  `service_stats(matches, ctx)`; отказ stats → `resources` `unavailable`/`partial`
  с `ResourceRow` полями `None`, факты `services`/`health`/`problems` остаются
  полными; `resources` не может стать `complete` после отказа stats.
- M5: `ScopeSelection.explicit_service` (факт наличия аргумента `service`, не
  `len(scope)==1`); `--sections ''`/`,`/пробелы → `PlatformError(invalid_value)`
  или `section_unknown` (exit 2), без `complete:true`; валидные секции
  дедуплицируются в каноническом порядке; `summary` — по собранным данным;
  `sources` — outcome ≠ not_queried.
- M6: `HealthResult.history_source/history_observed_at/history_stale` (или
  эквивалент по §4.3); наличие `history` из Master не меняет
  `source=direct_probe`; `Observation.failure_kind` + `note` различают 404/
  transport/HTTP; `MasterInfo.http_status/failure_kind`; рендер текста/JSON
  показывает причину и stale корректно.
- M7 (status-часть): `ServiceStatusRow.reason` заполняется из issue/reason при
  `unknown`/деградации; synthetic site не участвует в `caddy/orphan-route`;
  issue codes/детали сохраняются до `problems`/`Finding`; env-placeholder URL не
  выводится сырым (из T3.2).
- Аддитивные JSON-поля (`schema_version=1`) по §3.3.6; обновить text/json
  рендереры для новых полей (без изменения существующих ключей).
- `info` показывает `AppConfig`-пути (`services_root/core_root/caddy_conf_d/...`),
  `DependencyStatus.failure_kind/note`.

**⛓️ Зависимости.** T3.2, T3.3.

**📄 Файлы.** `_core/platform-cli/apps_platform/core/models.py`;
`_core/platform-cli/apps_platform/sources/docker.py`;
`_core/platform-cli/apps_platform/commands/status.py`;
`_core/platform-cli/apps_platform/commands/platform_ops.py`;
`_core/platform-cli/apps_platform/ui/renderers/text.py`;
`_core/platform-cli/apps_platform/ui/renderers/json.py`;
`_core/platform-cli/tests/test_status.py`;
`_core/platform-cli/tests/test_sources.py`;
`_core/platform-cli/tests/test_renderers.py`;
`_core/platform-cli/tests/fixtures/golden/*` (обновить при изменении текста,
если необходимо).

**✅ Критерии приёмки.**
- Отказ stats не теряет уже собранные ps/inspect-факты; `resources` не
  `complete` после отказа; `ResourceRow` поля `None`.
- `--sections ''`/`,` → exit 2; explicit_service отражается в отчёте корректно;
  `sources`/`summary` не показывают непроверенные источники.
- Master 404/transport/HTTP различимы в `failure_kind/note`; история помечена
  отдельным источником/временем/stale; `source` прямой пробы не подменяется.
- `ServiceStatusRow.reason` заполнен; synthetic site не даёт orphan-route;
  JSON-схема аддитивна (`schema_version=1`).

**🚫 Границы.** Не добавлять новые секции status; не менять закрытый реестр
ошибок/exit-коды; не переписывать `status` в async; не менять `CaddyRoute`-парсер
кроме уже сделанного T3.2 (кроме чтения полей).

**🧪 Тесты.** Negative/regression M4 (stats fail сохраняет факты), M5 (пустые
секции/`,`/explicit_service), M6 (404/transport/HTTP/история), M7 (ServiceStatusRow
reason, synthetic orphan, issue codes); JSON/text snapshot-тесты новых полей;
golden-фикстуры status (обновить ожидания).

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md`
§7/§11.2–11.3/§12.2; docstrings моделей/рендереров.

---

#### T3.5 — M8: composition-owned `RendererRegistry`, `UserPrefs`/compact, `IncrementalStatus`

**Что сделать.** Удалить глобальный mutable `RENDERERS` как точку регистрации;
создать `RendererRegistry` в `build_ctx()`/`Ctx`; регистрировать все рендереры
только в composition root; пробрасывать `UserPrefs` (`compact`, `sections`,
`deadline/stale_after`), `--json`/`--no-color` в одном месте; подключить
`IncrementalStatus` для интерактивного TTY-вывода `status` (`--watch`).

**Детали.**
- `ui/renderers/registry.py` (или `__init__.py`): класс `RendererRegistry` с
  `register`/`get`; `Ctx.renderers` хранит экземпляр, а не глобальный dict.
- `cli.py`: `build_ctx()` создаёт реестр и вызывает `register_defaults(...)` +
  регистраторы команд (`service`, `platform_ops`, `status`) только здесь;
  формат/цвет/ширина/compact берутся из `GlobalOpts`/`AppConfig.user_prefs`;
  команды не импортируют и не мутируют глобальный реестр.
- `commands/service.py`, `commands/platform_ops.py`, `commands/status.py`:
  убрать локальные `register(...)`-вызовы в глобальный `RENDERERS`; получать
  реестр/рендерер через `Ctx`; `compact` реально влияет на текстовый
  `StatusReport`; `sections` по умолчанию из `UserPrefs`.
- `IncrementalStatus`: выбор композицией по TTY-политике (интерактивный TTY,
  `--watch`), а не печатью из команды.
- `RendererRegistry.get` при отсутствии рендера → `AssertionError` (ошибка
  сборки); тесты двух `Ctx` с разными форматами/compact не влияют друг на друга.

**⛓️ Зависимости.** T3.1, T3.4.

**📄 Файлы.** `_core/platform-cli/apps_platform/ui/renderers/__init__.py`;
`_core/platform-cli/apps_platform/ui/renderers/registry.py` (новый при выделении);
`_core/platform-cli/apps_platform/ui/renderers/text.py`;
`_core/platform-cli/apps_platform/ui/renderers/json.py`;
`_core/platform-cli/apps_platform/cli.py`;
`_core/platform-cli/apps_platform/commands/status.py`;
`_core/platform-cli/apps_platform/commands/service.py`;
`_core/platform-cli/apps_platform/commands/platform_ops.py`;
`_core/platform-cli/tests/test_renderers.py`;
`_core/platform-cli/tests/test_tty.py`;
`_core/platform-cli/tests/test_cli_v2.py`;
`_core/platform-cli/tests/test_ctx.py`.

**✅ Критерии приёмки.**
- Глобального изменяемого `RENDERERS` как точки регистрации нет; команды не
  регистрируют рендеры; два `Ctx` независимы.
- `UserPrefs.compact/sections/deadline/stale_after` и `--json`/`--no-color`
  доходят до рендера в одном месте; `compact` меняет текстовый status.
- `IncrementalStatus` используется для интерактивного TTY `status`/`--watch`.
- Отсутствие рендера типа → `AssertionError` при сборке.

**🚫 Границы.** Не менять закрытый реестр ошибок/exit-коды (T3.7); не
переходить на Textual/dashboard; не менять макет текстовых экранов сверх
compact/prefs; не переписывать все команды в framework.

**🧪 Тесты.** Два `Ctx` с разными `--json`/compact; команды не мутируют реестр;
prefs доходят до рендера; missing renderer `AssertionError`; TTY/incremental
путь; regression renderer/tty/CLI-тесты.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md`
§7/§12; docstrings `RendererRegistry`/composition root.

---

#### T3.6 — M9a: валидация argv общих опций (`--project-dir`, булевы флаги)

**Что сделать.** Исправить preprocessing общих опций: `--project-dir`
требует значение, не поглощает следующий флаг (включая `--json`), отвергает
пустое `--project-dir=` и отсутствие значения (exit 2); общие булевы флаги
работают в любой позиции.

**Детали.**
- `cli.extract_global_opts` (или преемник): `--project-dir` в конце argv →
  `PlatformError(arg_missing)` exit 2; следующее значение начинается с `-`
  (любая опция, включая `--json`) → `arg_missing`/`invalid_value` exit 2, флаг
  не поглощается; `--project-dir=` с пустым значением → `invalid_value` exit 2
  (не `.`); несуществующий каталог → `invalid_value` exit 2 на резолве корня.
- `--json`/`--verbose`/`--no-input`/`--yes`/`--no-color` в любой позиции;
  `--json` ⇒ `no_input=true`; `--project-dir PATH` не ломает последующие флаги;
  обработка `--` не должна превращать значения в опции (покрыть табличными
  тестами).
- Не менять закрытый реестр ошибок §12.4; использовать существующие коды.

**⛓️ Зависимости.** T3.5 (тот же `cli.py`), T3.1.

**📄 Файлы.** `_core/platform-cli/apps_platform/cli.py`;
`_core/platform-cli/tests/test_cli_v2.py`;
`_core/platform-cli/tests/test_boundary.py` (при необходимости);
`_core/platform-cli/docs/platform-cli-v2-spec.md` (§7.4/§11.1).

**✅ Критерии приёмки.**
- Все формы `--project-dir` (валидная/без значения/`=` пустое/следующий флаг/
  несуществующий путь) дают предсказуемый exit 2 для ошибок и корректный
  корень для валидной формы.
- `--project-dir --json` не поглощает `--json` и не принимает `--json` за путь.
- Булевы общие флаги работают до/после подкоманды; `--json` выставляет
  `no_input`.

**🚫 Границы.** Не менять CLI grammar/команды; не менять v1 exit-коды (T3.7);
не заменять Typer/Click.

**🧪 Тесты.** Табличные argv-тесты: все формы `--project-dir`, комбинации с
`--json`/`--no-color`/`--verbose`/`--yes`/`--no-input`, позиции до/после
команды, `--`, конфликт с `OPS_PROJECT_ROOT`; subprocess-тест exit 2 и
отсутствия создания `.` как корня.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md` §7.4/§11.1;
docstring `extract_global_opts`/README CLI при необходимости.

---

#### T3.7 — M9b + X14: compat-адаптер v1 exit-кодов (`platform` ↔ `platform2`)

**Что сделать.** Сохранить обратную совместимость entrypoint `platform` (v1):
ввести compat-адаптер `legacy_exit_code(exc)` с кодами `0/1/2/130`; oставить
`platform2` на закрытом реестре §12.4 (`0/1/2/3/4/130`) без изменений; v1 не
печатает JSON-ошибки; обновить документацию различий.

**Детали.**
- `legacy_cli.py`: граница совместимости `legacy_exit_code(exc: PlatformError)`:
  `cancelled → 130`; ошибки разбора argv/usage Click/Typer → `2`; все остальные
  `PlatformError` (включая `config_not_found`, `docker_unavailable`,
  `snapshot_not_found`, `lock_busy`, `invalid_value`, `internal_error` и т.п.)
  → `1`; успех → `0`.
- Legacy-команды (`legacy_cli`, `commands/backups.py` в v1-вызовах) не печатают
  JSON-ошибки и не пробрасывают `PlatformError` в v2-boundary; compat-граница
  перехватывает, печатает сообщение в v1-формате, exit по адаптеру.
- `platform2` (`cli.py`) не меняется: строго §12.4.
- Убедиться, что существующие v1-контрактные тесты (`tests/test_cli.py`
  `TestBackupCommands`, `tests/test_api_client.py` `TestBackupAPIClient` с
  ожиданием exit 1) проходят; не менять v1-семантику на v2-коды.
- Документация: таблица `platform` (0/1/2/130) vs `platform2`
  (0/1/2/3/4/130) и причина сохранения compat.

**⛓️ Зависимости.** Нет (независим от остальных задач Фазы 3).

**📄 Файлы.** `_core/platform-cli/apps_platform/legacy_cli.py`;
`_core/platform-cli/apps_platform/commands/backups.py` (только если требуется
граница v1);
`_core/platform-cli/tests/test_cli.py`;
`_core/platform-cli/tests/test_api_client.py`;
`_core/platform-cli/tests/test_legacy.py`;
`_core/platform-cli/docs/platform-cli-v2-spec.md` (раздел entrypoints/exit-коды);
`_core/platform-cli/README.md` (при наличии).

**✅ Критерии приёмки.**
- `platform` возвращает 0 при успехе, 1 для операционных/доменных ошибок v1,
  2 для usage/Click, 130 при Ctrl-C; JSON-ошибки v1 не печатает.
- `platform2` exit-коды не изменились (0/1/2/3/4/130 по реестру).
- Legacy-тесты, ожидающие v1-поведение, зелёные.

**🚫 Границы.** Не переводить v1 на §12.4; не удалять legacy-слой/команды;
не менять закрытый реестр ошибок v2.

**🧪 Тесты.** Unit `legacy_exit_code` (все ветки маппинга); subprocess/CLI-тесты
`platform` на типовые ошибки (usage, config_not_found, backup disabled/API error,
cancelled); regression v2 boundary exit-кодов; проверка отсутствия JSON-ошибок
в v1-выводе.

**📝 Документация.** `_core/platform-cli/docs/platform-cli-v2-spec.md` — таблица
v1/v2 exit-кодов; docstring `legacy_exit_code`.

---

#### T3.8 — M9c: typed `PermissionError`/`DependencyStatus` в Docker-адаптере

**Что сделать.** Классифицировать `PermissionError` (доступ к docker.sock/CLI) в
`DockerAdapter` как typed отказ зависимости: в `engine_info()` →
`DependencyStatus(available=False, failure_kind=..., note="permission denied ...")`;
в `container_facts`/`service_stats` → `SourceOutcome.unavailable`; в командах,
требующих Docker как обязательную зависимость, — `PlatformError(code=
"docker_unavailable")` exit 3 без `internal_error`.

**Детали.**
- `sources/docker.py`: перехват `PermissionError` вокруг обращения к сокету/CLI
  в `_docker()`, `engine_info()`, `container_facts()`, `service_stats()`;
  `note` содержит «permission denied», без секретов; `failure_kind` из общего
  enum (`not_configured`/`unknown` по смыслу, согласовать с T3.3).
- `DependencyStatus` уже расширен `failure_kind/http_status` (T3.3); `info`
  показывает причину/`note` и остаётся exit 0.
- Обязательные команды, использующие Docker (если реализованы в v2 на момент
  задачи; для текущих — `engine_info`/статус), возвращают
  `PlatformError(code="docker_unavailable")` exit 3 с причиной, не
  `internal_error`. Не добавлять новые команды.
- `sources/docker.py` не выбрасывает необработанный `PermissionError` наружу.

**⛓️ Зависимости.** T3.3, T3.4.

**📄 Файлы.** `_core/platform-cli/apps_platform/sources/docker.py`;
`_core/platform-cli/tests/test_sources.py`;
`_core/platform-cli/tests/test_cli_v2.py` (при наличии обязательной команды);
`_core/platform-cli/docs/platform-cli-v2-spec.md` (§11.2/§12.4 — причина
`docker_unavailable`, без изменения реестра).

**✅ Критерии приёмки.**
- `PermissionError` на сокете/CLI → `DependencyStatus(available=False,
  failure_kind=..., note содержит permission denied)` в `info`; exit 0.
- `container_facts`/`service_stats` → `SourceOutcome.unavailable` с причиной,
  не исключение.
- Обязательная Docker-команда → `docker_unavailable` exit 3 с причиной, не
  `internal_error`/traceback.
- Отсутствие секретов/путей, ломающих контракт, в `note`.

**🚫 Границы.** Не менять engine/Docker SDK; не добавлять новые зависимости;
не менять статус Docker-команд, не требующих Docker; не вводить новые коды
ошибок.

**🧪 Тесты.** Fake docker client/subprocess, бросающий `PermissionError`, для
`engine_info`/`container_facts`/`service_stats`; CLI/info тест exit 0 и note;
обязательная команда → exit 3 `docker_unavailable`; regression Docker-адаптера.

**📝 Документация.** Docstring `DockerAdapter`; уточнение в спеке §11.2/§12.4
(без изменения реестра).

---

#### T3.9 — M10–M12: CI-hardening (env-изоляция, locked install, strict audit, относительные пути)

**Что сделать.** Изолировать subprocess-тесты CLI от реального окружения;
перевести CI `platform-cli` на `uv` с `uv.lock`; сделать audit строгим для
non-editable зависимостей; убрать абсолютные пути из integration-тестов и
добавить fail-fast.

**Детали.**
- M10: `_core/platform-cli/tests/fixtures/support.py` `make_env`: удалять
  `SERVICES_ROOT`, `HOME`, proxy-переменные (`HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, `NO_PROXY`), а также изолировать `HOME`, `XDG_CONFIG_HOME`,
  `XDG_CACHE_HOME`, `XDG_RUNTIME_DIR`, runtime/config paths в tmp; не читать
  реальный каталог сервисов/пользовательский конфиг/кэш.
- M11: `.github/workflows/platform-cli-ci.yml`: установка через `uv sync
  --locked` и запуски через `uv run --frozen` (для lint/test/audit); paths
  trigger включает `_core/platform-cli/**`, workflow, `_core/contracts/**`;
  integration тесты `_core/master/tests/integration/test_routing_scenarios.py`
  и `test_full_deploy_cycle.py`: пути к шаблонам/фикстурам через `Path(__file__)`,
  fail fast при отсутствии фикстуры/шаблона, без `/projects/apps-service-opus/...`.
- M12: audit job: получить non-editable requirements (`pip freeze --exclude-editable`
  / эквивалент из lock) и запустить `pip-audit --strict --requirement <file>` —
  без `--skip-editable`-ослабления; убедиться, что strict audit зелёный на
  текущих зависимостях; при падении — исправить только конфигурацию audit не
  ослабляя gate (не возвращать skip).
- Проверить, что существующие subprocess-тесты проходят с изолированным env;
  добавить sentinel-тест: выставленные в окружении `SERVICES_ROOT`/`HOME`/proxy
  не влияют на результат `platform2` в тестах.

**⛓️ Зависимости.** T0.1.

**📄 Файлы.** `.github/workflows/platform-cli-ci.yml`;
`_core/platform-cli/tests/fixtures/support.py`;
`_core/platform-cli/tests/test_cli_v2.py` / `test_tty.py` / `test_boundary.py`
(при необходимости);
`_core/platform-cli/tests/test_env_isolation.py` (новый);
`_core/master/tests/integration/test_routing_scenarios.py`;
`_core/master/tests/integration/test_full_deploy_cycle.py`;
`_core/platform-cli/tests/README.md` (частично; docs debt — T3.10).

**✅ Критерии приёмки.**
- CI использует `uv.lock` (`--locked`/`--frozen`); падение lock-файла валит job.
- Strict audit non-editable зависимостей проходит; editable-проект не попадает
  в audit-вход (без `--skip-editable`); новые уязвимости валят job.
- Subprocess-тесты не зависят от `SERVICES_ROOT`, `HOME`, proxy и реального
  каталога; sentinel-тест это доказывает.
- Integration-тесты не содержат абсолютных путей и падают сразу с понятной
  ошибкой при отсутствии шаблонов/фикстур.

**🚫 Границы.** Не менять прикладной код CLI/адаптеров; не переписывать
интеграционные сценарии Master; не ослаблять audit/coverage gates; не трогать
master CI gate (T0.1) кроме ссылки на контрактные тесты (T2.7).

**🧪 Тесты.** Тест `make_env`/изоляции (`SERVICES_ROOT`/`HOME`/proxy sentinel);
запуск CI-команд локально; `pytest` с существующими subprocess-тестами;
проверка относительных путей в integration-тестах (grep/тест); проверка
strict audit на requirements.

**📝 Документация.** `_core/platform-cli/tests/README.md` (изоляция env,
contract/parity тесты); комментарии workflow; полная синхронизация docs debt —
T3.10.

---

#### T3.10 — Low/cosmetic и docs debt

**Что сделать.** Устранить Low-замечания сводного отчёта: починить Caddy
reload-тесты и `RuntimeWarning`, дополнить JSON-схему/тест `path` +
`domain+path`, убрать whitespace; обновить устаревшую документацию
(`AGENTS.md`, `tests/README.md`, `docs/development/testing.md`).

**Детали.**
- `_core/master/tests/unit/test_caddy_path_routes.py`: заменить неверный
  `AsyncMock` так, чтобы `reload_caddy` патчился/проверялся корректно; не
  допускать `RuntimeWarning: coroutine ... never awaited`; включить
  `RuntimeWarning` в ошибки для unit-прогона/затронутых тестов в
  `.github/workflows/master-ci.yml` (устранить любые всплывшие предупреждения в
  unit-сьюте; не расширять baseline).
- `_core/platform-cli/tests/test_regressions_v1.py`: добавить `path` в закрытый
  набор ключей JSON-схемы и покрытие `domain + path` (JSON), обновить/добавить
  тест.
- `_core/master/tests/integration/test_routing_scenarios.py`: убрать
  whitespace-замечание (строка ~169), если ещё актуально.
- Документация: `AGENTS.md` — актуальные baseline/audit (master 5 baseline,
  CLI uv-lock/strict audit, staging/contract тесты), убрать устаревшие
  утверждения; `_core/platform-cli/tests/README.md` — команды, contract/parity,
  изоляция env; `docs/development/testing.md` — актуальные baseline/audit/
  Playwright (убрать/пометить устаревшее).
- Проверить, что документация не противоречит принятым развилкам (`kopia_policy`
  deprecated, v1/v2 exit-коды, `conf.d` empty/unavailable).

**⛓️ Зависимости.** T3.2, T3.9.

**📄 Файлы.** `_core/master/tests/unit/test_caddy_path_routes.py`;
`_core/platform-cli/tests/test_regressions_v1.py`;
`_core/master/tests/integration/test_routing_scenarios.py`;
`.github/workflows/master-ci.yml` (RuntimeWarning flag);
`AGENTS.md`;
`_core/platform-cli/tests/README.md`;
`docs/development/testing.md`.

**✅ Критерии приёмки.**
- В unit-тестах Master нет `RuntimeWarning: never awaited`; reload реально
  проверяется; `-W error::RuntimeWarning` (или эквивалентный фильтр) в CI не
  ломает baseline-политику (новых падений сверх 25 нет).
- JSON-схема/тест содержит `path` и `domain + path`.
- Whitespace-замечание устранено.
- `AGENTS.md`, `tests/README.md`, `docs/development/testing.md` отражают
  фактические команды/baseline/audit/тесты.

**🚫 Границы.** Не менять прикладную логику; не расширять baseline 5; не
переписывать исторические планы в `docs/plan/`; не трогать ADR/отчёты ревью.

**🧪 Тесты.** Прогон затронутых тестов с warnings-as-errors; JSON-schema тест;
проверка отсутствия warning в выводе CI-подобного прогона; review diff docs.

**📝 Документация.** `AGENTS.md`, `_core/platform-cli/tests/README.md`,
`docs/development/testing.md`.

---

### Фаза 4 — повторный review и rollout

#### T4.1 — Финальная regression/negative-матрица и прогон всех gates

**Что сделать.** Проверить наличие и зелёный статус негативных/regression-тестов
на каждый High (H1–H10) и подтвердить прохождение всех гейтов перед merge:
CLI lint/format/pytest/coverage/audit, Master unit baseline + contract +
parity + Caddy golden, отсутствие новых падений относительно `main`.

**Детали.**
- Составить и проверить матрицу «High → тест(ы)»: H1 (effective visibility/path),
  H2 (HTTP/UI/WS negative auth), H3 (fresh/existing DB + create), H4 (retention
  real + contract), H5 (authoritative restore/mismatch), H6 (AppConfig conflict/
  imports), H7 (auto_subdomain/legacy parity), H8 (missing root/conf.d/partial),
  H9 (HTTP 500 fallback), H10 (deadline/expired future/cancel); добавить
  недостающие тесты только в тестовых файлах.
- Прогнать: `ruff check apps_platform/ tests/`, `ruff format --check ...`,
  `pytest --cov=apps_platform --cov-fail-under=60` (и strict audit через CI);
  Master `pytest tests/unit` (ровно baseline 5, без новых), contract-тесты с
  fake `kopia`, parity Master↔CLI golden, Caddy unit/golden, staging smoke при
  доступности (полный staging — T2.8/T4.2).
- Проверить, что нет skip/xfail на тестах High и что baseline-файл не расширен;
  при обнаружении дефекта кода вернуть исправление в задачу-владелец (не
  маскировать тестом/ослаблением gate).

**⛓️ Зависимости.** T1.1–T1.5, T2.1–T2.8, T3.1–T3.10.

**📄 Файлы.** Только тестовые файлы обоих проектов (недостающие regression/
negative-тесты); `.github/ci/master-test-baseline.txt` — только удаление
исправленных ID (если применимо).

**✅ Критерии приёмки.**
- Для каждого H1–H10 есть минимум один негативный/regression-тест, падающий на
  исходном поведении и проходящий на текущем.
- CLI gates зелёные (ruff, pytest cov ≥ 60, strict audit).
- Master unit: ровно 5 baseline падений (или меньше с обновлённым baseline),
  новых падений 0; contract, parity и Caddy golden зелёные.
- Baseline не расширен; High-тесты не помечены skip/xfail.

**🚫 Границы.** Не исправлять прикладной код в этой задаче (дефекты — в
задачах-владельцах); не ослаблять coverage/audit/baseline; не менять ADR/отчёты.

**🧪 Тесты.** Все перечисленные suites/команды; сверка матрицы High→тест;
негативный прогон с проверкой, что gate ловит новое падение (по возможности).

**📝 Документация.** Обновить `AGENTS.md` (фактические результаты baseline/gates),
если требуется; ссылки на тестовые файлы в PR/задаче.

---

#### T4.2 — Повторный review и rollout (merge в `main`, staging re-run, T7 gate)

**Что сделать.** Пройти повторный review ветки после remediation, смержить
изменения в `main` (CI `platform-cli-ci` и `master-ci` срабатывают на `main`),
повторить staging-приёмку на смерженном коде, подтвердить Caddy-поведение
public/internal/port и подготовить/выполнить rollout-порядок T7 (сначала код
платформы, затем манифест сервиса).

**Детали.**
- Запустить `reviewer`-проверку итогового diff против ADR-004…009 и сводного
  отчёта; закрыть блокирующие замечания в задачах-владельцах (без изменения
  принятых ADR).
- После approval: merge в `main`; убедиться, что запустились и зелёные
  `platform-cli-ci.yml` и `master-ci.yml` (baseline 5 без новых падений);
  проверить, что CI Actually запускается на PR в `main` (пути/ветка).
- Staging re-run на code из `main`: `run_e2e.py smoke/fresh-db/existing-db/
  scheduled` + проверка non-empty snapshot/restore/delete/retention/export/
  аудита; обновить `_core/master/tests/staging/ACCEPTANCE.md` (дата/ревизия/
  результат).
- Caddy adapt: проверить генерацию/рендер для public/internal/port и path
  (internal path отсутствует; public path с guard; port/subfolder/domain без
  регрессии) на staging/фикстурах; не править сгенерированные `conf.d` вручную.
- Rollout-порядок: платформенный код (master/Caddy/CLI/скрипты) на `main` и
  поднят на сервере/стенде → затем T7 (раскомментирование path-маршрутов
  support/манифест), с проверкой `curl /bridges/vk/` и обновлением статуса
  T7 в `docs/plan/13-path-routing.md`; ручные правки `conf.d` не нужны.
- Обновить `AGENTS.md` (состояние после remediation, baseline, staging/contract
  команды) и `docs/development/testing.md`.

**⛓️ Зависимости.** T4.1.

**📄 Файлы.** `_core/master/tests/staging/ACCEPTANCE.md`;
`AGENTS.md`;
`docs/development/testing.md`;
`docs/plan/13-path-routing.md` (статус T7/rollout);
при необходимости тестовые/конфиг-файлы staging; приложение — только фиксы
блокирующих замечаний review в задачах-владельцах.

**✅ Критерии приёмки.**
- Reviewer подтверждает отсутствие блокирующих замечаний; ADR-004…009
  соблюдены, открытых архитектурных развилок нет.
- PR смержен в `main`; CI `platform-cli-ci` и `master-ci` зелёные на `main`
  (master: baseline 5 без новых; CLI: lint/test/audit/contract).
- Staging re-run на `main` проходит fresh/existing/scheduled; acceptance
  зафиксирован с ревизией и датой.
- Caddy public/internal/port проверены; internal path не рендерится.
- Rollout-порядок T7 задокументирован/выполнен: платформа до манифеста сервиса;
  статус T7 обновлён; `conf.d` не редактируется вручную.

**🚫 Границы.** Не переоткрывать ADR-варианты; не менять дизайн после review без
нового ADR; не выполнять destructive smoke на production-данных; не пушить
манифест сервиса раньше платформенного кода.

**🧪 Тесты.** CI-прогоны на `main`; staging `run_e2e.py` (fresh/existing/
scheduled) + Caddy-генерация/golden; проверка `curl /bridges/vk/` на стенде
(после T7-манифеста); smoke `/healthz`/`/readyz`.

**📝 Документация.** `AGENTS.md`, `docs/development/testing.md`,
`docs/plan/13-path-routing.md` (статус T7), `_core/master/tests/staging/ACCEPTANCE.md`;
при необходимости `docs/user-guide/backup.md` (финальные уточнения).

---

## Критический путь

**Основной (P0 security → backups E2E → review/rollout):**

`T1.3 → T1.4 → T1.5 → T2.2 → T2.3 → T2.4 → T2.6 → T2.8 → T4.1 → T4.2`

Параллельно на критический путь заходят: `T2.1` (каталог/backfill → `T2.3`/
`T2.4`), `T2.5` (TailSpec → `T2.8`), `T2.7` (contract → `T2.8`), `T0.2`
(staging harness → `T2.8`), `T0.1` (CI gate → `T2.7`/`T3.9`).

**CLI-трек (допустим параллельный старт с Фазой 2; сходится в T4.1):**

`T3.1 → T3.2 → T3.3 → T3.4 → T3.5 → T3.6 → T4.1 → T4.2`

(`T3.7` и `T3.9` — параллельные ветви; `T3.8` параллелен `T3.5` после `T3.4`;
`T3.10` после `T3.2`/`T3.9`.) Если Фаза 3 стартует только после завершения Фазы 2,
эта цепочка добавляется последовательно к критическому пути.

**Ключевые группы параллелизма:**
- Фаза 0: `T0.1 ∥ T0.2`.
- Фаза 1: `T1.1 ∥ T1.2 ∥ T1.3`; затем `T1.4`; затем `T1.5`.
- Фаза 2: `T2.1 ∥ T2.2 ∥ T2.5` → `T2.3` → `T2.4 ∥ T2.7` → `T2.6` → `T2.8`
  (с учётом `T0.2` и `T0.1`).
- Фаза 3: `T3.1 ∥ T3.7 ∥ T3.9` → `T3.2` → `T3.3` → `T3.4 ∥ T3.10` →
  `T3.5 ∥ T3.8` → `T3.6`.
- Фаза 4: `T4.1 → T4.2` (единственная последовательная точка сбора всех треков).
