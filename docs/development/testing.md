# Тестирование платформы

Актуальное состояние — декабрь 2026 (ветка `platform-cli-v2`, remediation Фаз
T0–T3). Тесты живут в двух независимых Python-проектах: `_core/master`
(Poetry) и `_core/platform-cli` (uv/hatchling); общие golden-кейсы
manifest/routing — в `_core/contracts/manifest/`. В корне репозитория тестов
нет.

## Актуальные статусы и гейты

| Контур | Команда (из директории проекта) | Статус / gate |
|---|---|---|
| Master unit | `cd _core/master && poetry run pytest tests/unit -W error::RuntimeWarning` | 649 passed / 5 baseline failed (`test_apprise_notifier.py` ×4, `test_service_endpoints.py::TestSharedModelTests::test_backup_response_model_shared`); baseline — `.github/ci/master-test-baseline.txt` (не расширять) |
| Master contract (Kopia) | `cd _core/master && poetry run pytest tests/contract` | 19 passed: реальные bash-скрипты + fake `kopia` в PATH (T2.7) |
| Master parity | `cd _core/master && poetry run pytest tests/unit/test_manifest_parity.py` | 3 passed: общие golden `_core/contracts/manifest/` (T3.2) |
| Master integration | `cd _core/master && poetry run pytest tests/integration` | 30 тестов в 5 файлах (routing scenarios, full deploy cycle, api integration, config sync backfill, scheduled); `test_full_deploy_cycle.py` требует Docker-сокет |
| Staging (живая Kopia) | `cd _core/master/tests/staging && python run_e2e.py smoke\|fresh-db\|existing-db\|scheduled` | PASS: smoke, fresh-db, existing-db, scheduled (2026-12-27); см. `tests/staging/README.md`, результаты — `tests/staging/ACCEPTANCE.md` |
| CLI lint/format | `cd _core/platform-cli && uv run --frozen --extra dev ruff check apps_platform/ tests/ && uv run --frozen --extra dev ruff format --check apps_platform/ tests/` | green |
| CLI tests | `cd _core/platform-cli && uv run --frozen --extra dev pytest --cov=apps_platform --cov-fail-under=60` | 1213 passed, coverage 88.48% при gate 60% |
| CLI audit | см. «CI/CD» ниже | strict `pip-audit --strict` по non-editable зависимостям из `uv.lock` |

> **Устаревшее:** разделы про Playwright/`test_nicegui_ui.py`, апрельские
> цифры покрытия и статусы `104 passed / 9 failed` больше не актуальны.
> Отдельного браузерного Playwright-набора в репозитории нет; NiceGUI
> покрывается unit-тестами (`test_ui_auth.py`, `test_socket_auth.py`,
> `test_access_boundary.py`). DinD-стенд `infra/test-env/` — исторический
> legacy, не текущий гейт (актуальная приёмка — staging-харнесс ниже).

## Master: unit и baseline-политика

CI-гейт Master/Caddy — `.github/workflows/master-ci.yml` (push/PR в `main`):
`pytest tests/unit -W error::RuntimeWarning` плюс сверка упавших node ID с
`.github/ci/master-test-baseline.txt` скриптом
`.github/scripts/compare_master_baseline.py`.

- Baseline сейчас содержит 5 записей: 4 падения
  `tests/unit/test_apprise_notifier.py` и
  `tests/unit/test_service_endpoints.py::TestSharedModelTests::test_backup_response_model_shared`
  (pre-existing, не регресс). Фактический прогон: 649 passed, 5 failed —
  новых падений нет.
- Baseline **не расширяется**: новое падение, `skipped`/collection error или
  исправленное падение (ID остался в baseline) валит job; исправленный ID
  удаляется из файла.
- `-W error::RuntimeWarning` — незавершённые корутины (например, неверный
  `AsyncMock` в тесте) становятся ошибками. В unit-сьюте таких предупреждений
  нет; Caddy reload-тесты проверяют реальный `POST /load` через корректный
  async-контекст (`tests/unit/test_caddy_path_routes.py`).

```bash
cd _core/master
poetry run pytest tests/unit -W error::RuntimeWarning
poetry run pytest tests/unit --junitxml=/tmp/master-junit.xml
python ../../.github/scripts/compare_master_baseline.py \
  --junit-xml /tmp/master-junit.xml \
  --baseline ../../.github/ci/master-test-baseline.txt \
  --rootdir .
```

Покрытие в CI Master сейчас не является отдельным gate (в `Makefile` есть
`make test-cov` для локального отчёта).

## Master: contract, parity и integration

### Contract-тесты Kopia (T2.7, ADR-006 §8)

```bash
cd _core/master
poetry run pytest tests/contract
```

Запускают **реальные** `_core/backup/scripts/kopia_backup.sh`,
`kopia_restore.sh` и `KopiaCliGateway` с фейковым `kopia` впереди `PATH`
(патча `subprocess` нет; fake пишет argv/env в JSONL). Проверяют env/argv,
секреты, manifest ID, exit/timeout/connection, cleanup и отсутствие
`kopia_policy.sh` (скрипт deprecated и вне runtime). В CI — отдельный шаг
`Run contract tests`, в baseline-файл contract-тесты не входят. Подробности —
`tests/contract/README.md`.

### Parity Master↔CLI (T3.2)

```bash
cd _core/master
poetry run pytest tests/unit/test_manifest_parity.py
```

Общие golden-кейсы и JSON-схема нормализации routing — `_core/contracts/manifest/`.
Их же проверяет CLI-тест `_core/platform-cli/tests/test_manifest_contract.py`.
Изменение enum/правил routing требует обновления контракта и обеих сторон.

### Integration (Master)

```bash
cd _core/master
poetry run pytest tests/integration/test_routing_scenarios.py
pytest tests/integration/test_full_deploy_cycle.py -v --asyncio-mode=auto  # нужен Docker-сокет
```

- `test_routing_scenarios.py` не требует Docker: discovery и Caddy Admin API
  замоканы; пути к шаблонам/фикстурам вычисляются от `Path(__file__)` и
  падают fail-fast при их отсутствии (без абсолютных путей).
- `test_full_deploy_cycle.py` требует доступный Docker-сокет.
- `test_api_integration.py`, `test_config_sync_backfill.py` и
  `test_scheduled_backups.py` — API-интеграция, свежая/существующая
  SQLite-БД, config sync и scheduled path через фасады. Всего в integration —
  30 тестов в 5 файлах (`test_example.py` — демо-заглушка, в набор не входит).

## Staging-приёмка (живая Kopia, T2.8)

Харнесс `_core/master/tests/staging/` поднимает реальный Kopia 0.23.1 (TLS) +
текущий Master на `platform_network` + фикстурный сервис и прогоняет
fresh/existing DB и scheduled-сценарии. Секреты задаются только через
`.env`/env: `STAGING_KOPIA_SERVER_PASSWORD` и
`STAGING_KOPIA_REPOSITORY_PASSWORD` обязательны.

```bash
cd _core/master/tests/staging
cp .env.example .env   # заполнить пароли Kopia
python run_e2e.py smoke         # стек + /readyz + kopia server status (TLS)
python run_e2e.py fresh-db      # свежая master.db: create→list→restore→delete→retention→export
python run_e2e.py existing-db   # backfill существующей БД (FS wins) + полный цикл
python run_e2e.py scheduled     # live-планировщик + controlled-time driver
python run_e2e.py down          # явный teardown
```

Полезные флаги: `--keep` (оставить стек/тома для разбора), `--no-build`,
`--timeout N`. Каждый режим destructive только для staging-томов и в `finally`
делает teardown; фикстуры в репозитории не изменяются. Полное описание
сценариев и переменных — `tests/staging/README.md`; фактические результаты
прогонов — `tests/staging/ACCEPTANCE.md`.

## CLI: команды и контур тестов

```bash
cd _core/platform-cli
uv sync --locked --extra dev
uv run --frozen --extra dev ruff check apps_platform/ tests/
uv run --frozen --extra dev ruff format --check apps_platform/ tests/
uv run --frozen --extra dev pytest --cov=apps_platform --cov-fail-under=60
```

Локально без uv: `python -m pip install -e ".[dev]"` и `python -m pytest
tests/ -q` (entry point `platform2` должен быть в `PATH`; при запуске из
venv добавьте его `bin/` в `PATH`). `pytest-asyncio` в CLI **STRICT** —
async-тесты требуют явного `@pytest.mark.asyncio`.

- Subprocess-тесты (`test_cli_v2.py`, `test_tty.py`,
  `test_regressions_v1.py`, `test_env_isolation.py`) запускают реальный
  `platform2` отдельным процессом; окружение изолировано `make_env`
  (`SERVICES_ROOT`, `OPS_*`/`PLATFORM_*`, proxy сняты; `HOME`/XDG — в
  `tmp_path`). Подробности — `_core/platform-cli/tests/README.md`.
- Entrypoints и exit-коды (ADR-009 §3): `platform` (v1,
  `legacy_cli.py`) — `0/1/2/130` (compat-адаптер `legacy_exit_code`),
  `platform2` (v2, `cli.py`) — `0/1/2/3/4/130` и `--json`.
- `test_manifest_contract.py` — parity с Master; `_core/contracts/manifest/` —
  общие golden-кейсы.
- `CaddyReader`: отсутствующий/нечитаемый `conf.d` → `SourceOutcome.unavailable`,
  существующий пустой → `empty`, ошибка чтения файла → `partial` (ADR-008 §7).

## CI/CD

- `.github/workflows/platform-cli-ci.yml` (push/PR в `main`; пути
  `_core/platform-cli/**`, `_core/contracts/**`, workflow):
  - `uv sync --locked --extra dev` (расхождение `pyproject.toml`/`uv.lock`
    валит job), далее всё через `uv run --frozen --extra dev`;
  - lint: `ruff check` + `ruff format --check`; test: pytest с
    `--cov-fail-under=60`;
  - audit: `uv export --locked --no-emit-project --no-hashes --extra dev
    --output-file ...` (non-editable зависимости из lock, сам проект не
    входит) → `pip-audit --strict --requirement ...` (без `--skip-editable`).
- `.github/workflows/master-ci.yml` (push/PR в `main`; пути
  `_core/master/**`, `_core/caddy/**`, `_core/backup/scripts/**`,
  `_core/contracts/**`, workflow, scripts/baseline): unit-тесты с
  `-W error::RuntimeWarning`, сверка с baseline, затем contract-тесты Kopia.
- `.github/workflows/check-docs.yml` / `deploy-docs.yml` — ветка `master`.

## Структура тестов

```
_core/master/
  tests/
    conftest.py                       # общие фикстуры Master (auto asyncio)
    unit/                             # Level 0: модели, endpoints, сервисы
      test_caddy_path_routes.py       # path-маршруты Caddy + reload /load
      test_routing_path.py            # path routing в discovery
      test_manifest_parity.py         # parity с _core/contracts
      test_backup_operations.py       # фасад BackupOperations
      test_kopia_gateway.py / test_kopia_retention.py / test_kopia_connection.py
      test_access_boundary.py / test_ui_auth.py / test_socket_auth.py
    contract/                         # реальные Kopia-скрипты + fake_kopia
    integration/                      # routing scenarios, full deploy cycle, config sync, scheduled
    staging/                          # живая Kopia: docker-compose, run_e2e.py, fixtures, ACCEPTANCE.md
  test-fixtures/
    services/{public,internal}/        # сервисы с service.yml
    caddy/templates/                  # Caddy шаблоны (fallback)
_core/contracts/manifest/             # общие golden-кейсы/схема Master↔CLI
_core/platform-cli/
  tests/
    test_cli_v2.py / test_tty.py      # subprocess-контур platform2
    test_regressions_v1.py            # прод-срез 2026-10-06 + JSON-схемы
    test_env_isolation.py             # sentinel-изоляция окружения (M10)
    test_manifest_contract.py         # parity/контракт manifest (T3.2)
    fixtures/                         # support.py, golden/, prod-2026-10-06/, caddy-conf.d/
infra/test-env/                       # исторический DinD (legacy, не гейт)
```

## Фикстуры Master (`tests/conftest.py`)

| Фикстура | Назначение |
|----------|------------|
| `test_fixtures_path` | Путь к `test-fixtures/` |
| `temp_services_dir` | Копия фикстурных сервисов в `tmp_path` |
| `mock_docker_client` | Мок Docker SDK |
| `mock_docker_compose` | Мок команды `docker compose` |
| `mock_notifier` | Мок Telegram-нотификатора |
| `mock_aiohttp_session` | Мок aiohttp для Caddy API |
| `sample_service_manifest` / `mock_service_manifest` | Типичный `ServiceManifest` |
| `mock_discovery` | Преднастроенный `ServiceDiscovery` |
| `app_with_mock_discovery` | FastAPI app с моками |
| `sample_datetime`, `base_*_response_data` | Базовые модели ответов API |

## Стратегия тестирования

| Сценарий | Минимальный уровень | Обязательные тесты |
|----------|---------------------|-------------------|
| Bug fix | Unit | Затронутый модуль + регрессия на баг |
| New feature | Unit + Integration/Contract | Новые функции и границы |
| Изменение routing/manifest | Unit + parity | `_core/contracts` + обе стороны + Caddy golden |
| Изменение Kopia/runtime | Unit + contract | `tests/contract` + fake `kopia` |
| Release candidate | Все гейты + staging | CI gates + `run_e2e.py` smoke/fresh/existing/scheduled |

## API и авторизация

Актуальный перечень HTTP endpoints — `docs/api.md`. Тесты негативной
авторизации/доступа: `tests/unit/test_access_boundary.py`,
`test_ui_auth.py`, `test_socket_auth.py`.

## Добавление новых тестов

1. **Unit-тесты Master** → `_core/master/tests/unit/test_<component>.py`
2. **Contract Kopia** → `_core/master/tests/contract/` (fake `kopia`, без патча `subprocess`)
3. **Интеграционные Master** → `_core/master/tests/integration/test_<feature>.py`
4. **Staging-сценарии** → `_core/master/tests/staging/` (`run_e2e.py` + fixtures)
5. **CLI** → `_core/platform-cli/tests/` (subprocess через `platform2`/`make_env`;
   патчи внутренних имён v2 запрещены)

## Troubleshooting

| Проблема | Решение |
|----------|---------|
| `platform2 не найден в PATH` | `uv sync --locked --extra dev` и запуск через `uv run`, либо `pip install -e ".[dev]"` (venv `bin/` в `PATH`) |
| `asyncio_mode=STRICT` в CLI | Добавить `@pytest.mark.asyncio` (в Master `--asyncio-mode=auto`) |
| `RuntimeWarning: coroutine ... never awaited` | Неверный `AsyncMock`/корутина; в CI unit-прогон идёт с `-W error::RuntimeWarning` |
| Новое/исправленное падение в baseline | Сравнить JUnit с `.github/ci/master-test-baseline.txt` (`compare_master_baseline.py`); baseline не расширять, исправленный ID удалить |
| `docker_unavailable` / PermissionError | Проверить доступ к `/var/run/docker.sock`; для integration/full-deploy нужен Docker |
| Staging не стартует | Проверить `.env` (`STAGING_KOPIA_SERVER_PASSWORD`, `STAGING_KOPIA_REPOSITORY_PASSWORD`) и Docker Compose; см. `tests/staging/README.md` |
| `ModuleNotFoundError: playwright` | Устаревшая инструкция: Playwright-набора нет, зависимость не требуется |
