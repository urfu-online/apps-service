# AGENTS.md – Инструкция для агентов

## Текущее состояние (актуально на окт 2026)
- Активная разработка platform-cli — ветка `platform-cli-v2`; `main` отстаёт на ~24 коммита.
- CI `platform-cli-ci.yml` срабатывает только на `main` (push/PR с путями `_core/platform-cli/**`) — PR целевать в `main`.
- CI документации (check-docs/deploy-docs) срабатывает на ветке `master`.

## Структура
- Монорепозиторий из двух изолированных Python-проектов: `_core/master` (FastAPI + NiceGUI, poetry, **Makefile**) и `_core/platform-cli` (CLI, hatchling, uv.lock). **В корне Makefile нет.**
- `_core/caddy` — reverse proxy + Jinja2-шаблоны маршрутов (`auto_subdomain/domain/port/subfolder .caddy.j2`); конфиг генерируется при старте и пушится через API Caddy.
- Сервис = `services/{public,internal}/<name>/` с `service.yml` + `docker-compose.yml`; watchdog-наблюдение (`discovery.py`). `internal` — не проксируется наружу, только для master.
- **Сервисы осознанно не часть репозитория**: `services/*` в `.gitignore`, в git есть только `.gitkeep`. То, что лежит в папке (support, instructor и др.) — примеры/локальные артефакты, не коммитится.
- SQLite `master.db` без миграций (схема создаётся при старте).
- Локальные переопределения (gitignored): `service.local.yml`, `.ops-config.local.yml`, `.env`.
- Аутентификация master: Keycloak и built-in (`app/core/security.py`, `app/config.py`).

## Команды

### platform-cli (работать из `_core/platform-cli/`)
- Установка (как в CI, Python 3.12): `pip install -e ".[dev]"` (есть uv.lock)
- Lint/format — гейты CI: `ruff check apps_platform/ tests/` и `ruff format --check apps_platform/ tests/`
- Тесты — гейт CI: `pytest --cov=apps_platform --cov-fail-under=60`, плюс `pip-audit --strict`
- Один тест: `pytest tests/test_cli_v2.py -k name -q`
- **Два entrypoint, не путать**: `platform` = v1 (`apps_platform/legacy_cli.py`), `platform2` = v2 (`apps_platform/cli.py`)
- pytest-asyncio здесь **STRICT** (нет ini-конфига): async-тесты требуют явного `@pytest.mark.asyncio` (в master — auto)

### master (работать из `_core/master/`)
- `make test` — pytest с покрытием (pytest.ini: `--asyncio-mode=auto`); `make dev` / `make start` — `poetry run` (uvicorn, dev с reload)
- Интеграционные тесты требуют Docker-соккет: `pytest tests/integration/test_full_deploy_cycle.py -v --asyncio-mode=auto`
- ruff здесь не настроен; придерживайтесь line-length 120 и тех же правил, что в platform-cli

### Уровень репозитория
- `./install.sh` — установка, генерирует `.ops-config.yml`
- `./restart_core.sh [--build]` — запуск core-сервисов (master + caddy), читает `.env` из корня
- `ops` — устаревшее нейминг platform-cli на сервере (постепенно выводится); локально это `platform` / `platform2`

## Прода-сервер
- Деплой: `/apps` — git-клон `main`, core под docker compose (`platform-master` :8001, `caddy` :80/443); установка/обновление — `install-server.sh`, перезапуск — `restart_core.sh`.
- **`_core/caddy/conf.d` генерируется master'ом при старте**: ручные правки сгенерированных `.caddy`-файлов теряются при любом рестарте (происходило в проде — маршруты мостов support правили вручную).
- Манифесты сервисов и `service.local.yml` живут только на сервере — diff'ы по ним git-статус не покажет.

## Известные проблемы (ветка platform-cli-v2, 2026-10-08)
- 25 legacy-тестов в `_core/platform-cli` падают: `tests/test_api_client.py::TestBackupAPIClient` (14 — в коде v2 убран `dry_run` у `create_backup`), `tests/test_cli.py::TestBackupCommands` (10 — изменились exit-коды), `test_rejects_129_chars` (1 — коллизия `click.Exit` vs `typer._click.Exit`). Тесты устарели относительно v2-рефактора — pre-existing failures, не регресс. Остальные ~887 проходят.
- Caddy **2.10 сменил дефолтный ACME-CA с Let's Encrypt на ZeroSSL** (авто-EAB, проверено на стенде: v2.10.2 без явного `ca` в Caddyfile шёл на acme.zerossl.com). Обновишь образ caddy в проде — дефолтный CA изменится, если не зафиксировать явно.
- Потенциальная дыра `discovery.validate_domain`: накрывает domain- и auto_subdomain-маршруты, но **standalone base_domain subfolder-маршрута** (без domain-маршрута на тот же домен) on_demand_tls отклонит (403).
- 25 устаревших unit-тестов в `_core/master` падают (`test_apprise_notifier`, `test_backup_config`, `test_backup_endpoints`, `test_backup_scheduler`, `test_kopia_backup_manager`, `test_service_endpoints` — ожидают поведение до auth-защиты/изменений API; pre-existing, не регресс). Остальные 167 проходят.

## Разработка сервисов
- `service.yml` должен иметь блок `health:` (enabled/endpoint), иначе health check не работает; проверки — только HTTP GET, таймауты захардкожены.
- Роутинг: **список** записей, каждая своего типа (`domain` / `subfolder` / `port` / `auto_subdomain` / `path`); один сервис может иметь несколько маршрутов (на проде есть `domain` + `auto_subdomain` в одном манифесте). `path` — только дополнение к существующему domain-маршруту, для internal запрещён. Legacy-формат `auto_subdomain: true` (без `type`) мигрируется в RoutingConfigModel (root_validator pre).
- UI master — только NiceGUI (`app/ui/`, страницы `/`, `/services`, `/services/{name}`, `/logs`, `/backups`); React-вариант `ui-v2` удалён (дек 2026). UI дотрагивается до бэкенда in-process (`app.state.*`), не через HTTP API.
- Бэкапы: Kopia (`kopia_backup_manager.py`), расписания croniter без валидации cron-синтаксиса.

## Правила команды
- **ЗАПРЕЩЕНО**: `gh issue close` — закрывает issues только пользователь.
- Разрешено: комментарии к issue (`gh issue comment`), статус "In Progress" (GitHub Project), labels после анализа.
- AI лишь предлагает закрыть issue.
