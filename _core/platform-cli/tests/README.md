# Тесты platform-cli

## Запуск

Как в CI (T3.9, `uv.lock`, Python 3.12):

```bash
cd _core/platform-cli
uv sync --locked --extra dev
uv run --frozen --extra dev pytest --cov=apps_platform --cov-report=xml --cov-fail-under=60
uv run --frozen --extra dev pytest tests/test_cli_v2.py -q    # subprocess: help/exit/каналы/golden
uv run --frozen --extra dev pytest tests/test_tty.py -q       # TTY/non-TTY через pty
uv run --frozen --extra dev pytest tests/test_regressions_v1.py -q
uv run --frozen --extra dev pytest tests/test_env_isolation.py -q  # sentinel-изоляция окружения (M10)
uv run --frozen --extra dev ruff check apps_platform/ tests/
uv run --frozen --extra dev ruff format --check apps_platform/ tests/
```

Локально без uv: `python -m pip install -e ".[dev]"` и
`python -m pytest tests/ -q` (нужен установленный entry point `platform2` в
`PATH`). `uv sync` ставит проект в `.venv`, а `uv run --frozen` добавляет
`.venv/bin` первым в `PATH`; при ручном запуске `.venv/bin/pytest` добавьте
`.venv/bin` в `PATH` сами.

Strict audit (как в CI, без `--skip-editable`):

```bash
uv export --locked --no-emit-project --no-hashes --extra dev \
  --output-file /tmp/platform-cli-audit-requirements.txt
uv run --frozen --extra dev --with pip-audit pip-audit --strict \
  --requirement /tmp/platform-cli-audit-requirements.txt
```

### Текущее состояние полного прогона

Полный `pytest tests/ -q` — **1213 passed, 0 failed** (coverage 88.48% при
gate 60%, декабрь 2026).
Бывший 25-тестовый «известный долг v1» закрыт; v1-контракт exit-кодов
сохранён compat-адаптером `legacy_exit_code` (ADR-009 §3): `platform` (v1) —
`0/1/2/130`, `platform2` (v2) — `0/1/2/3/4/130` и `--json` (см.
`_core/platform-cli/README.md`). Тесты v1-команд остаются контрактными.

## Subprocess-контур (T10)

`tests/test_cli_v2.py`, `tests/test_tty.py`, `tests/test_regressions_v1.py` и
`tests/test_env_isolation.py` гоняют `platform2` **отдельными процессами**
(`subprocess.run`, таймаут 30 s) из `tmp_path` — реальный контур
`[project.scripts]`, без docker/сети/глобальных путей.

Всё, что нужно для запуска, — в `tests/fixtures/`:

| Файл | Назначение |
|---|---|
| `support.py` | `make_env` (изолированное детерминированное окружение (M10): сняты `SERVICES_ROOT`, конфиг-env `OPS_*`/`PLATFORM_*` и proxy `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY` в обоих регистрах; `HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_RUNTIME_DIR`, `XDG_DATA_HOME`/`XDG_STATE_HOME` перенаправлены в tmp-каталог прогона; `COLUMNS`/`LINES`/`TERM` контролируются, `NO_COLOR=1`/`PYTHONUTF8=1` дефолтом; `None` в overrides удаляет ключ), `run_platform2`/`run_fixture` (запуск с `capture_output`+таймаутом), `run_platform2_tty` (два pty: stdout и stderr — разные slave-пары, каналы различимы, `isatty()` истинно), `make_ops_project` (tmp-проект: `.ops-root` + `.ops-config.yml` + `services/public/demo/docker-compose.yml`), `build_prod_project`/`prod_env` (прод-срез 2026-10-06 с fake `docker` в `PATH`), `normalize_help`/`strip_ansi` |
| `test_env_isolation.py` | sentinel-тесты M10: выставленные в окружении тестового процесса `SERVICES_ROOT`, `HOME`/XDG и proxy-переменные не влияют на `platform2` (`service list`/`info`/`status`: не читаются чужой каталог сервисов, user config, кэш и прокси) |
| `prod-2026-10-06/` | прод-срез (manifests, docker-срезы, `bin/docker`); `test_regressions_v1.py` покрывает 6 регрессий §11.6.3 и JSON-схемы, включая `domain + path` |
| `boundary_cli.py` | харнесс boundary `run_app`: команды `ctx` (сборка `Ctx` → exit 3 `config_not_found` / exit 2 `invalid_value` / exit 0) и `boom` (exit 1) — эти сценарии через `platform2` в P1 недостижимы, заглушки §7.5 ленивы |
| `hang_cli.py` | харнесс висящей команды `hang`: пишет маркер готовности → спит; тест шлёт SIGINT после маркера → exit 130 без traceback |
| `golden/` | точные снапшоты: `help.txt` (дефолтная ширина 80; перегенерирован в T11 после добавления опции `-h`), `stub_error.txt` (текст ошибки заглушки; они же сверяются с прогонами при `COLUMNS=60/80/120`) |
| `caddy-conf.d/` | Caddy-фикстуры с мусорными строками (`https://tls`, `@sentry`), копируются в tmp-проект |

Golden-снапшоты сгенерированы этим же контуром (`make_env` + `run_platform2`);
при намеренном изменении вывода перегенерируйте их тем же способом и покажите
дифф в ревью.

Цвет/TTY проверяются только в `test_tty.py`: пять условий §12.1
(`NO_COLOR`, `TERM=dumb`, `--no-color`, non-TTY, TTY+`TERM=xterm`) — каждое
по отдельности; патчи внутренних имён v2 запрещены (§10.6) — тесты идут через
entry/hарнессы, без `monkeypatch("apps_platform.cli.<helper>")`.
Браузерного/Playwright-контура в CLI нет.

## Контракт fake-адаптеров (T3.3, ADR-007 §2–4)

Тестовые подмены портов (через `build_ctx(adapters=…)`/конструкторы, без
monkeypatch внутренних имён) обязаны соблюдать новый контракт границы:

- I/O-методы получают `ExecutionContext` (`ServiceDiscovery.list_services(ctx)`/
  `list_manifests(ctx)`/`catalog(ctx)`, `DockerReader.container_facts(ctx)`/
  `service_stats(matches, ctx)`, `CaddyReader.routes(ctx)`,
  `MasterGateway.info(ctx)`/`health_snapshot(ctx)`/`last_backups(ctx)`,
  `HealthProber.probe(target, ctx)`);
- outcome-порты возвращают `SourceOutcome<T>` (`not_queried` / `success` /
  `empty` / `partial` / `unavailable` с `reason`, `failure_kind`,
  `observed_at`, `failed_items`), а не «сырые» `None`/`[]`/исключения;
  `engine_info()` — `DependencyStatus` с `failure_kind`/`http_status`;
- `CaddyReader.routes(ctx)` различает `conf.d`: отсутствующий/нечитаемый →
  `unavailable`, существующий пустой → `empty`, ошибка чтения файла →
  `partial` (ADR-008 §7);
- `StatusUseCase` проверяет deadline/cancel до принятия даже завершённого
  future, ждёт `max(0, remaining)`, отменяет future и прекращает per-service
  набор проб; fake, пишущий в `ctx.cancel_event` или возвращающий истёкший
  `ctx`, позволяет тестировать H10 без реального времени.

## Изоляция окружения (M10, T3.9)

Subprocess-тесты не зависят от реального окружения разработчика/CI:
`make_env` удаляет `SERVICES_ROOT`, конфиг-env CLI (`OPS_PROJECT_ROOT`,
`OPS_CONFIG_PATH`, `PLATFORM_*`) и proxy-переменные (`HTTP_PROXY`,
`HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` и lowercase-варианты), а `HOME` и
`XDG_CONFIG_HOME`/`XDG_CACHE_HOME`/`XDG_RUNTIME_DIR`/`XDG_DATA_HOME`/
`XDG_STATE_HOME` создаёт и направляет внутрь `tmp_path` прогона. Реальные
каталог сервисов, пользовательский конфиг и кэш не читаются.
`tests/test_env_isolation.py` — sentinel-доказательство: значения этих
переменных, выставленные в тестовом процессе, не меняют результат `platform2`.

## Contract/parity и CI (M11–M12, T3.9)

- Общие golden-кейсы manifest/routing Master↔CLI живут в `_core/contracts/`
  (`_core/contracts/manifest/`); parity-тесты сторон (T3.2) —
  `tests/test_manifest_contract.py` (CLI) и
  `_core/master/tests/unit/test_manifest_parity.py` (Master). Изменение
  контракта/кейсов триггерит CI platform-cli (`paths: _core/contracts/**`
  вместе с `_core/platform-cli/**` и файлом workflow).
- `.github/workflows/platform-cli-ci.yml`: установка строго по `uv.lock`
  (`uv sync --locked --extra dev`), lint/test/audit — через
  `uv run --frozen --extra dev`; coverage gate 60% не меняется; ruff check и
  `ruff format --check` — отдельные шаги lint-job.
- Audit строгий: non-editable требования экспортируются из lock
  (`uv export --locked --no-emit-project --no-hashes --extra dev`), затем
  `pip-audit --strict --requirement <file>` — без `--skip-editable`; сам
  проект в audit-вход не попадает.
