"""
CLI утилита для управления платформой Platform Master Service (entrypoint ``platform``, v1).

Совместимость exit-кодов (ADR-009 §3): v1 сохраняет исторический контракт
``0/1/2/130`` через compat-адаптер :func:`legacy_exit_code`; v2 entrypoint
``platform2`` (``apps_platform.cli``) использует закрытый реестр §12.4
(``0/1/2/3/4/130``) без изменений. Legacy-команды печатают ошибки в
текстовом v1-формате и не выводят JSON-ошибки.
"""

import fcntl
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import Any

import docker
import requests  # noqa: F401  # re-exported for ``patch("apps_platform.legacy_cli.requests.get")`` в тестах
import typer
import yaml
from rich.console import Console
from rich.table import Table  # noqa: F401  # re-exported для команд из ``commands.*``

from apps_platform import config as _config
from apps_platform.api_client import APIClient as BackupAPIClient  # noqa: F401
from apps_platform.core.errors import PlatformError

# Ре-экспорт хелперов из ``service_inspection`` для обратной совместимости
# (тесты патчат их как ``apps_platform.legacy_cli._<helper>``). Тяжёлые функции вынесены
# из cli.py в Шаге 8, чтобы удержать файл в пределах 500 строк.
from apps_platform.service_inspection import (  # noqa: F401
    DOCKER_TIMEOUT,
    _expand_env_vars,
    _get_actual_service_urls,
    _get_all_container_statuses,
    _matches_service,
    _parse_caddy_config,
    _parse_compose_port_mapping,
)

try:  # typer >= 0.16 вендорит click (typer._click); исключения Typer — свои.
    from typer._click.exceptions import ClickException, UsageError
except ImportError:  # pragma: no cover — старый typer использует внешний click
    from click.exceptions import ClickException, UsageError

try:  # внешний click может быть установлен отдельно: те же ошибки разбора argv.
    from click.exceptions import ClickException as _ExternalClickException
    from click.exceptions import UsageError as _ExternalUsageError
except ImportError:  # pragma: no cover — click не установлен отдельно
    _ExternalClickException = None  # type: ignore[assignment,misc]
    _ExternalUsageError = None  # type: ignore[assignment,misc]

try:  # click.Abort (EOF/отмена prompt) — аналог typer.Abort.
    from click.exceptions import Abort as _ClickAbort
except ImportError:  # pragma: no cover — click не установлен отдельно
    _ClickAbort = None  # type: ignore[assignment,misc]

#: Типы ошибок разбора argv/usage Click/Typer (exit 2 по поведению Click) — ADR-009 §3.
_USAGE_ERROR_TYPES: tuple[type[BaseException], ...] = tuple(
    exc_type
    for exc_type in (UsageError, ClickException, _ExternalUsageError, _ExternalClickException)
    if isinstance(exc_type, type)
)
#: Типы отмены (Ctrl-C/abort) → exit 130 в compat-адаптере.
_ABORT_ERROR_TYPES: tuple[type[BaseException], ...] = tuple(
    exc_type for exc_type in (typer.Abort, _ClickAbort) if isinstance(exc_type, type)
)

app = typer.Typer(
    name="platform",
    help="CLI утилита для управления платформой Platform Master Service",
    add_completion=False,
)
console = Console()
logger = logging.getLogger(__name__)

# Константы
MAX_URLS_DISPLAY = 3
AVAILABILITY_TIMEOUT = 3
CADDY_DEFAULT_CONTAINER_NAME = "caddy"
REQUEST_TIMEOUT = 10

SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")

# Маркер корня проекта и кандидаты системного конфига перенесены в
# ``apps_platform.config`` (T4). Имя ``_SYSTEM_CONFIG_PATHS`` здесь сохранено:
# v1-тесты патчат ``apps_platform.legacy_cli._SYSTEM_CONFIG_PATHS``, а делегаты
# ниже читают его при каждом вызове.
_SYSTEM_CONFIG_PATHS = _config._SYSTEM_CONFIG_PATHS


def legacy_exit_code(exc: BaseException | None) -> int:
    """Compat-адаптер exit-кодов entrypoint ``platform`` (v1) — ADR-009 §3.

    v1 сохраняет исторический контракт ``0/1/2/130``, тогда как ``platform2``
    (``apps_platform.cli``) использует закрытый реестр §12.4
    (``0/1/2/3/4/130``) без переопределений:

    - успех (``exc is None``) → ``0``;
    - отмена: ``PlatformError(code="cancelled")``, ``KeyboardInterrupt`` и
      ``Abort`` → ``130``;
    - ошибки разбора argv/usage Click/Typer (``UsageError``/``ClickException``)
      → ``2`` (поведение Click);
    - ``typer.Exit``/``SystemExit`` → их собственный код;
    - все остальные ``PlatformError`` (``config_not_found``,
      ``docker_unavailable``, ``snapshot_not_found``, ``lock_busy``,
      ``invalid_value``, ``internal_error`` и т.п.) и прочие ошибки → ``1``.

    Граница совместимости v1: вызывать только на v1-entrypoint/в legacy-обёртках;
    v2 exit-коды из ``PlatformError.exit_code`` не меняются.
    """
    if exc is None:
        return 0
    if isinstance(exc, PlatformError):
        return 130 if exc.code == "cancelled" else 1
    if isinstance(exc, (KeyboardInterrupt, *_ABORT_ERROR_TYPES)):
        return 130
    if isinstance(exc, typer.Exit):
        code = exc.exit_code
        return code if isinstance(code, int) and not isinstance(code, bool) else 1
    if isinstance(exc, SystemExit):
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) and not isinstance(code, bool) else 1
    if _USAGE_ERROR_TYPES and isinstance(exc, _USAGE_ERROR_TYPES):
        return 2
    return 1


def _print_platform_error(exc: PlatformError) -> int:
    """Печать ``PlatformError`` в v1-формате (без JSON) + compat exit-код."""
    console.print(f"[red]❌ {exc.message}[/red]")
    return legacy_exit_code(exc)


def _configure_logging(*, verbose: bool) -> None:
    """Настраивает логирование для CLI.

    По умолчанию выводим только WARNING/ERROR, чтобы не мешать обычному использованию.
    Флаг `--verbose` включает DEBUG для диагностики.
    """

    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")

    # Сторонние библиотеки не должны спамить при --verbose.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


@app.callback()
def _main_callback(
    verbose: bool = typer.Option(
        False,
        "--verbose",
        help="Включить отладочную информацию (logging DEBUG).",
    ),
) -> None:
    _configure_logging(verbose=verbose)


@lru_cache(maxsize=1)
def get_project_root() -> Path:
    """Резолвинг корня проекта — делегат к ``apps_platform.config`` (T4).

    Логика (5 уровней §11.1) живёт в ``config.resolve_project_root``; здесь
    только кэш на время процесса, печать текста ошибки в v1-формате и
    ``typer.Exit`` с compat exit-кодом :func:`legacy_exit_code` (v1: ``1``;
    ADR-009 §3).

    Результат кэшируется на время процесса. CLI корректно работает из любой
    директории и для любого пользователя без изменения настроек.
    """
    try:
        return _config.resolve_project_root(system_config_paths=_SYSTEM_CONFIG_PATHS)
    except PlatformError as exc:
        raise typer.Exit(_print_platform_error(exc)) from None


@lru_cache(maxsize=1)
def get_config() -> dict[str, Any]:
    """Загрузка конфигурации — делегат к ``apps_platform.config`` (T4).

    Порядок поиска конфига (``config.load_ops_config``):
      1. `OPS_CONFIG_PATH` env — явное переопределение;
      2. `.ops-config.yml` относительно резолвленного корня проекта;
      3. системные кандидаты (`/etc/ops-manager`, `/apps`, per-user).

    Кэш — на время процесса (семантика v1); отсутствие конфига — печать
    текста v1 и ``typer.Exit`` с compat exit-кодом (``config_not_found`` в v1
    → exit 1 через :func:`legacy_exit_code`, не 3 из реестра v2).
    """
    try:
        return _config.load_ops_config(get_project_root(), system_config_paths=_SYSTEM_CONFIG_PATHS)
    except PlatformError as exc:
        raise typer.Exit(_print_platform_error(exc)) from None


@contextmanager
def docker_client() -> Iterator[Any]:
    """Контекстный менеджер для Docker client."""
    client = docker.from_env()
    try:
        yield client
    finally:
        client.close()


def _get_ssl_verify(*, insecure: bool) -> bool:
    """Политика TLS-верификации — делегат к ``apps_platform.config`` (T4).

    v1-имя сохранено: команды вызывают ``_cli._get_ssl_verify``.
    """
    return _config._get_ssl_verify(insecure=insecure)


def get_services() -> dict[str, dict[str, Any]]:
    """Сканирование сервисов в проекте."""
    config = get_config()
    project_root = get_project_root()
    services: dict[str, dict[str, Any]] = {}
    core_path = project_root / config.get("core_path", "_core")
    services_path = project_root / config.get("services_path", "services")

    if core_path.exists():
        for svc_dir in core_path.iterdir():
            if svc_dir.is_dir() and (svc_dir / "docker-compose.yml").exists():
                services[svc_dir.name] = {"path": svc_dir, "type": "core"}

    for subdir in ["public", "internal"]:
        type_dir = services_path / subdir
        if type_dir.exists():
            for svc_dir in type_dir.iterdir():
                if svc_dir.is_dir() and (svc_dir / "docker-compose.yml").exists():
                    services[svc_dir.name] = {"path": svc_dir, "type": subdir}

    return services


def _lock_path() -> Path:
    """Путь к файлу-блокировке CLI (Шаг 17).

    Приоритет: ``$XDG_RUNTIME_DIR`` → ``/var/lock`` → ``tempfile.gettempdir()``.
    Использование ``$XDG_RUNTIME_DIR`` предпочтительно, т.к. блокировка
    привязана к сессии пользователя и очищается при logout.
    """
    xdg = os.getenv("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "platform-cli.lock"
    if os.access("/var/lock", os.W_OK):
        return Path("/var/lock/platform-cli.lock")
    return Path(tempfile.gettempdir()) / "platform-cli.lock"


@contextmanager
def platform_lock(*, blocking: bool = False, timeout: float = 0.0) -> Iterator[None]:
    """Файл-блокировка для предотвращения race conditions между CLI-вызовами.

    Реализация через ``fcntl.flock(LOCK_EX | LOCK_NB)`` — освобождается ОС
    при завершении процесса. По умолчанию ``non-blocking`` — если другая
    команда ``platform`` уже выполняется, текущая команда завершается с
    ``typer.Exit(1)`` и понятным сообщением.

    Args:
        blocking: если True — ожидать освобождения блокировки до ``timeout`` сек.
        timeout: максимальное время ожидания (только при ``blocking=True``).
    """
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_NOFOLLOW refuses to open through a symlink. Lock paths live in shared
    # directories (/var/lock, /tmp) where untrusted local users can race us;
    # following a symlink would let them truncate arbitrary files we can write.
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if blocking:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        console.print(
                            f"[red]❌ Таймаут ожидания блокировки {path} "
                            f"({timeout}s). Другая команда platform "
                            "уже выполняется.[/red]"
                        )
                        raise typer.Exit(1) from None
                    time.sleep(0.1)
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                console.print(f"[red]❌ Другая команда platform уже выполняется (lock: {path}).[/red]")
                raise typer.Exit(1) from None
        yield
    finally:
        with suppress(Exception):  # best effort: снятие lock'а не должно ломать выход
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def compose_cmd(
    service_path: Path,
    *args: str,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Выполнение docker compose с явной передачей .env.

    Параметр ``dry_run=True`` возвращает фиктивный ``CompletedProcess`` с кодом
    0 и логирует команду, которую CLI выполнил бы в реальном режиме.
    Используется командами ``deploy``/``new`` для безопасного предпросмотра.
    """
    env_file = (get_project_root() / ".env").resolve()
    cmd = [
        "docker",
        "compose",
        "--project-directory",
        str(service_path),
        "-f",
        str(service_path / "docker-compose.yml"),
    ]
    if env_file.exists():
        cmd.extend(["--env-file", str(env_file)])
    cmd.extend(args)
    if dry_run:
        logger.info("[DRY-RUN] would execute: %s", " ".join(cmd))
        console.print(f"[yellow]DRY-RUN:[/yellow] {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
    return subprocess.run(cmd, capture_output=False)


def get_service_status(service_path: Path) -> str:
    try:
        result = subprocess.run(
            ["docker", "compose", "-f", str(service_path / "docker-compose.yml"), "ps", "-q"],
            capture_output=True,
            text=True,
            cwd=service_path,
            timeout=DOCKER_TIMEOUT,
        )
        if result.returncode != 0:
            return f"error: {result.stderr.strip()[:50]}"
        containers = [c for c in result.stdout.strip().split("\n") if c]
        return "stopped" if not containers else f"running ({len(containers)})"
    except subprocess.TimeoutExpired:
        return "timeout"
    except FileNotFoundError:
        return "docker-not-found"
    except Exception as e:
        return f"error: {type(e).__name__}"


def get_service_or_fail(services: dict[str, dict[str, Any]], service_name: str) -> Path:
    """Проверка существования сервиса и возврат пути."""
    if service_name not in services:
        console.print(f"[red]❌ Сервис '{service_name}' не найден[/red]")
        raise typer.Exit(1)
    return services[service_name]["path"]


def validate_service_name(name: str) -> str:
    """Валидация имени сервиса.

    Правила (совместимо с Docker naming convention):
    - 1..128 символов
    - ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$
    - дополнительно запрещаем path traversal/разделители путей
    """
    if not name:
        console.print("[red]❌ Некорректное имя сервиса[/red]")
        raise typer.Exit(1)

    if "/" in name or "\\" in name or ".." in name:
        console.print("[red]❌ Некорректное имя сервиса[/red]")
        raise typer.Exit(1)

    if not SERVICE_NAME_RE.fullmatch(name):
        console.print(
            "[red]❌ Некорректное имя сервиса. Допустимо: 1..128 символов, латиница/цифры/_.-; "
            "первый символ — буква или цифра.[/red]"
        )
        raise typer.Exit(1)
    return name.lower()


def _service_exists(service_name: str) -> bool:
    """Проверяет, существует ли сервис с указанным именем."""
    try:
        get_service_or_fail(get_services(), service_name)
        return True
    except typer.Exit:
        return False


def _get_backup_enabled(service_name: str) -> bool:
    """Возвращает True, если в service.yml сервиса включён раздел ``backup``."""
    try:
        service_path = get_service_or_fail(get_services(), service_name)
    except typer.Exit:
        return False

    service_yml_path = service_path / "service.yml"
    if not service_yml_path.exists():
        return False

    try:
        with open(service_yml_path) as f:
            service_config = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return False

    return bool(service_config.get("backup", {}).get("enabled", False))


# Регистрация v1-команд на legacy app: пакет ``commands`` пуст (субмодули
# регистрируются владельцем — см. его docstring), поэтому импортируем явно.
# ``services`` — под алиасом: имя ``services`` уже занято локальными
# переменными хелперов (ruff F811). Импорт нужен для @app.command-декораторов:
# без него ``platform list``, ``platform deploy``, ``platform backup ...`` и пр.
# будут отсутствовать в CLI.
from .commands import backups  # noqa: E402, F401
from .commands import services as _services  # noqa: E402, F401


def main(argv: list[str] | None = None) -> int:
    """Точка входа ``platform`` (v1) с compat-границей exit-кодов (ADR-009 §3).

    v1 сохраняет исторический контракт ``0/1/2/130``: доменные/операционные
    ошибки ``PlatformError`` (включая ``config_not_found``,
    ``docker_unavailable``, ``invalid_value``, ``lock_busy``,
    ``snapshot_not_found``, ``internal_error``) → ``1``; ошибки argv/usage
    Click/Typer → ``2``; Ctrl-C → ``130``; успех → ``0``.

    Ошибки печатаются в v1-текстовом формате (``❌ …``), без JSON; наружу
    ``PlatformError`` не пробрасывается. ``platform2``/``cli.py`` работает по
    закрытому реестру §12.4 и этим адаптером не затрагивается.

    Args:
        argv: аргументы без имени программы; ``None`` → ``sys.argv[1:]``.

    Returns:
        Exit-код процесса (console-script обёртка передаёт его в ``sys.exit``).
    """
    args = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        app(args=args)
    except PlatformError as exc:
        return _print_platform_error(exc)
    except typer.Exit as exc:
        return legacy_exit_code(exc)
    except (KeyboardInterrupt, *_ABORT_ERROR_TYPES):
        console.print("[red]❌ Операция прервана по Ctrl-C[/red]")
        return 130
    except SystemExit as exc:
        code = exc.code
        if isinstance(code, int) and not isinstance(code, bool):
            if code == 130:
                console.print("[red]❌ Операция прервана по Ctrl-C[/red]")
            return code
        return 0 if code is None else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
