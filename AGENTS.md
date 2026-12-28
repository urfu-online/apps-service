# AGENTS.md – Инструкция для агентов

## Текущее состояние (актуально на дек 2026)
- Активная разработка — ветка `platform-cli-v2` (remediation Фаз T0–T3); PR целевать в `main`: оба CI (`platform-cli-ci.yml`, `master-ci.yml`) срабатывают на push/PR в `main`.
- CI `platform-cli-ci.yml` (push/PR в `main`; пути `_core/platform-cli/**`, `_core/contracts/**`, файл workflow): установка строго по `uv.lock` (`uv sync --locked --extra dev`), lint/format (`ruff check`, `ruff format --check`), тесты (`pytest --cov=apps_platform --cov-fail-under=60`) и strict audit — через `uv run --frozen --extra dev`. Audit идёт по non-editable зависимостям из lock (`uv export --locked --no-emit-project --no-hashes --extra dev` → `pip-audit --strict --requirement`, без `--skip-editable`).
- CI Master/Caddy — `.github/workflows/master-ci.yml` (push/PR в `main`, пути `_core/master/**`, `_core/caddy/**`, `_core/backup/scripts/**`, `_core/contracts/**`, workflow, scripts/baseline): unit-тесты Master с `-W error::RuntimeWarning` и сверкой падений с baseline (`.github/ci/master-test-baseline.txt`, сейчас 5 записей) + отдельный шаг contract-тестов Kopia (`tests/contract`).
- CI документации (check-docs/deploy-docs) срабатывает на ветке `master`.

## Структура
- Монорепозиторий из двух изолированных Python-проектов: `_core/master` (FastAPI + NiceGUI, poetry, **Makefile**) и `_core/platform-cli` (CLI, hatchling, uv.lock). **В корне Makefile нет.**
- `_core/caddy` — reverse proxy + Jinja2-шаблоны (`auto_subdomain/domain/port/subfolder .caddy.j2`; `domain.caddy.j2` рендерит и `handle`-блоки `type: path`); конфиг генерируется при старте и пушится через API Caddy.
- `_core/contracts/manifest/` — общие golden-кейсы и схема routing для Master и CLI (parity-тесты `_core/master/tests/unit/test_manifest_parity.py` и `_core/platform-cli/tests/test_manifest_contract.py`).
- Сервис = `services/{public,internal}/<name>/` с `service.yml` + `docker-compose.yml`; watchdog-наблюдение (`discovery.py`). `internal` — не проксируется наружу, только для master.
- **Сервисы осознанно не часть репозитория**: `services/*` в `.gitignore`, в git есть только `.gitkeep`. То, что лежит в папке (support, instructor и др.) — примеры/локальные артефакты, не коммитится.
- SQLite `master.db` без миграций (схема создаётся при старте).
- Локальные переопределения (gitignored): `service.local.yml`, `.ops-config.local.yml`, `.env`.
- Аутентификация master: Keycloak и built-in (`app/core/security.py`, `app/config.py`).

## Команды

### platform-cli (работать из `_core/platform-cli/`)
- Установка (как в CI, Python 3.12): `uv sync --locked --extra dev` (есть `uv.lock`; локально также `pip install -e ".[dev]"`)
- Lint/format — гейты CI: `ruff check apps_platform/ tests/` и `ruff format --check apps_platform/ tests/`
- Тесты — гейт CI: `pytest --cov=apps_platform --cov-fail-under=60`; strict audit — в CI (`pip-audit --strict` по non-editable requirements из `uv.lock`, без `--skip-editable`)
- Один тест: `pytest tests/test_cli_v2.py -k name -q`
- **Два entrypoint, не путать**: `platform` = v1 (`apps_platform/legacy_cli.py`, exit-коды `0/1/2/130`), `platform2` = v2 (`apps_platform/cli.py`, exit-коды `0/1/2/3/4/130` и `--json`); см. ADR-009 §3 и `_core/platform-cli/README.md`
- pytest-asyncio здесь **STRICT** (нет ini-конфига): async-тесты требуют явного `@pytest.mark.asyncio` (в master — auto)

### master (работать из `_core/master/`)
- `make test` — pytest с покрытием (pytest.ini: `--asyncio-mode=auto`); `make dev` / `make start` — `poetry run` (uvicorn, dev с reload)
- CI-гейт Master/Caddy: unit-прогон как в CI — `poetry run pytest tests/unit -W error::RuntimeWarning`, затем `.github/scripts/compare_master_baseline.py` сверяет падения с `.github/ci/master-test-baseline.txt`. Новое падение, `skipped`/collection error или исправленное падение (ID остался в baseline) валит job. Baseline не расширяется — только удалять исправленные node ID. Сейчас 5 baseline-падений: `test_apprise_notifier.py` ×4 + `test_service_endpoints.py::TestSharedModelTests::test_backup_response_model_shared`; остальные 649 проходят.
- Contract-тесты Kopia: `poetry run pytest tests/contract` (реальные bash-скрипты + fake `kopia` в PATH; не входят в baseline, 19 тестов)
- Parity Master↔CLI: `poetry run pytest tests/unit/test_manifest_parity.py` (общие golden в `_core/contracts/manifest/`)
- Staging-приёмка (живая Kopia): `cd _core/master/tests/staging && python run_e2e.py smoke|fresh-db|existing-db|scheduled|down` (секреты в `.env`, см. `tests/staging/README.md` и `ACCEPTANCE.md`)
- Интеграционные тесты требуют Docker-соккет: `pytest tests/integration/test_full_deploy_cycle.py -v --asyncio-mode=auto`; `tests/integration/test_routing_scenarios.py` идёт без Docker (моки discovery и Caddy API)
- ruff здесь не настроен; придерживайтесь line-length 120 и тех же правил, что в platform-cli

### Уровень репозитория
- `./install.sh` — установка, генерирует `.ops-config.yml`
- `./restart_core.sh [--build]` — запуск core-сервисов (master + caddy), читает `.env` из корня
- `ops` — устаревшее нейминг platform-cli на сервере (постепенно выводится); локально это `platform` / `platform2`

## Прода-сервер
- Деплой: `/apps` — git-клон `main`, core под docker compose (`platform-master` — внутренний :8000 в `platform_network`, наружу только через Caddy `/admin`; `caddy` :80/443); установка/обновление — `install-server.sh`, перезапуск — `restart_core.sh`.
- **`_core/caddy/conf.d` генерируется master'ом при старте**: ручные правки сгенерированных `.caddy`-файлов теряются при любом рестарте (происходило в проде — маршруты мостов support правили вручную).
- Манифесты сервисов и `service.local.yml` живут только на сервере — diff'ы по ним git-статус не покажет.

## Известные проблемы (ветка platform-cli-v2, дек 2026)
- CLI-сьют зелёный (полный прогон — 1213 passed, 0 failed, coverage 88.48% при gate 60%); бывшие 25 legacy-падений закрыты, v1-контракт exit-кодов (`0/1/2/130`) сохранён compat-адаптером `legacy_exit_code` (ADR-009 §3), v2 — `0/1/2/3/4/130`.
- Caddy **2.10 сменил дефолтный ACME-CA с Let's Encrypt на ZeroSSL** (авто-EAB, проверено на стенде: v2.10.2 без явного `ca` в Caddyfile шёл на acme.zerossl.com). Обновишь образ caddy в проде — дефолтный CA изменится, если не зафиксировать явно.
- Потенциальная дыра `discovery.validate_domain`: накрывает domain- и auto_subdomain-маршруты, но **standalone base_domain subfolder-маршрута** (без domain-маршрута на тот же домен) on_demand_tls отклонит (403).
- 5 baseline-падений unit-тестов в `_core/master` (`test_apprise_notifier.py` ×4 + `test_service_endpoints.py::TestSharedModelTests::test_backup_response_model_shared` — pre-existing, не регресс; зафиксированы в `.github/ci/master-test-baseline.txt`, CI `master-ci`). Остальные 649 проходят; contract-тесты (19) и parity (3) зелёные.

## Разработка сервисов
- `service.yml` должен иметь блок `health:` (enabled/endpoint), иначе health check не работает; проверки — только HTTP GET, таймауты захардкожены.
- Роутинг: **список** записей, каждая своего типа (`domain` / `subfolder` / `port` / `auto_subdomain` / `path`); один сервис может иметь несколько маршрутов (на проде есть `domain` + `auto_subdomain` в одном манифесте). `path` — только дополнение к существующему domain-маршруту, для internal запрещён. Legacy-формат `auto_subdomain: true` (без `type`) мигрируется в RoutingConfigModel (root_validator pre).
- UI master — только NiceGUI (`app/ui/`, страницы `/`, `/services`, `/services/{name}`, `/logs`, `/backups`); React-вариант `ui-v2` удалён (дек 2026). UI дотрагивается до бэкенда in-process (`app.state.*`), не через HTTP API.
- Бэкапы: Kopia (`app/services/kopia/`, `kopia_backup_manager.py`, фасад `BackupOperations`), планировщик `backup_scheduler.py`; источник истины — FS-манифест (`ServiceConfigCatalog`), `retention_days` (`1..3650`) — единственная семантика хранения, `backup.kopia_policy` deprecated/ignored с warning, `kopia_policy.sh` вне runtime.
- CLI-контракт `CaddyReader`: отсутствующий/нечитаемый `conf.d` → `SourceOutcome.unavailable`, существующий пустой → `empty`, ошибка чтения файла → `partial` (ADR-007/008).

## Правила команды
- **ЗАПРЕЩЕНО**: `gh issue close` — закрывает issues только пользователь.
- Разрешено: комментарии к issue (`gh issue comment`), статус "In Progress" (GitHub Project), labels после анализа.
- AI лишь предлагает закрыть issue.
