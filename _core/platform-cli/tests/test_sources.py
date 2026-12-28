"""Тесты адаптеров ``apps_platform/sources`` (T6 + T3 + T4).

Критерии приёмки T6:

- каждый из 8 адаптеров реализует свой порт (``isinstance`` по
  ``runtime_checkable``-протоколам ``core/ports.py``) — сборка fake-``Ctx``;
- ``FilesystemDiscovery.list_services()`` возвращает ``ServiceRef`` с
  visibility по пути на tmp-структуре ``services/{public,internal}`` + ``_core``;
- обёртки конвертируют ``typer.Exit``/``FileNotFoundError`` v1 → ``PlatformError``;
- скелеты и заготовки бросают ``NotImplementedError``;
- AST-гигиена ``sources/*.py``: без импортов Typer/Rich/click, без ``print(``,
  без ``apps_platform.cli``/``commands``; ``legacy_cli`` — только в v1-обёртке ``compose.py``
  (8 v2-адаптеров получают ``AppConfig`` из composition root, см. ``test_architecture_imports.py``).

Критерии приёмки T3 (``FilesystemDiscovery`` — манифесты, каталог, §4.4):

- каталог по фикстурам Прил. F: imap-proxy (``routing: none``) →
  «(порт-сервис, HTTP-роутинга нет)», никаких ``http://localhost:8000``;
- мусорные строки caddy не влияют на URL (caddy не читается);
- ``SERVICES_ROOT`` переключает корень сканирования ``services/``;
- битый манифест не роняет каталог (сервис пропускается, маркер для T8);
- URL-таблица §4.4, ``name``-regex (валидные/невалидные).

Критерии приёмки T4 (DockerReader):

- чистые парсеры ``core/docker_parse.py`` на фикстурах прод-среза
  (``tests/fixtures/prod-2026-10-06/``, Прил. F.2): compose-метки, метки
  ``platform.*``, сети→IP, published-порты, restart_count, health, mem/log;
- один батч-инвокация на сбор (ps → один inspect → один stats, без N запросов);
- ``service_stats`` — строка на каждый контейнер каждого сопоставления
  (регрессия §11.6.3⁵: память не «первого» контейнера);
- недоступность docker — типизированный отказ ``docker_unavailable`` без
  traceback; ``engine_info()`` возвращает ``DependencyStatus``, не бросает.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests
import typer

from apps_platform import legacy_cli
from apps_platform.config import AppConfig, UserPrefs, make_app_config
from apps_platform.core import docker_parse, ports
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    Deadline,
    DependencyStatus,
    ExecutionContext,
    FailedItem,
    FailureKind,
    HealthResult,
    HealthState,
    ManifestIssue,
    ObservationSource,
    OutcomeKind,
    ProbeKind,
    ProbeTarget,
    ResourceRow,
    Routing,
    RoutingEntry,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    Visibility,
)
from apps_platform.sources import compose as compose_source
from apps_platform.sources.cache import CacheAdapter
from apps_platform.sources.caddy import CaddyAdapter
from apps_platform.sources.docker import DockerAdapter
from apps_platform.sources.filesystem import (
    ISSUE_INVALID_NAME,
    ISSUE_INVALID_ROUTING,
    ISSUE_INVALID_VISIBILITY,
    ISSUE_INVALID_YAML,
    ISSUE_MISSING,
    NO_HTTP_LABEL,
    NO_URL_LABEL,
    FilesystemDiscovery,
    ManifestError,
    parse_manifest,
    url_columns,
)
from apps_platform.sources.journal import JournalAdapter
from apps_platform.sources.locks import LocksManager
from apps_platform.sources.master import MasterAdapter
from apps_platform.sources.probe import ProbeAdapter


def _config(root: Path, *, services_root: Path | None = None, core_root: Path | None = None) -> AppConfig:
    """Тестовый ``AppConfig`` с явными путями (без чтения env ``SERVICES_ROOT``)."""
    return AppConfig(
        root=root,
        ops_config={"core_path": "_core", "services_path": "services"},
        master_url="http://localhost:8001",
        ssl_verify=True,
        api_token=None,
        user_prefs=UserPrefs(),
        services_root=services_root,
        core_root=core_root,
    )


#: Конфиг по умолчанию для адаптеров, которым пути не нужны (docker/probe/locks/cache/journal).
_DUMMY_CONFIG = _config(Path("/tmp/apps-platform-test"))


def _ctx(seconds: float = 30.0) -> ExecutionContext:
    """Живой ``ExecutionContext`` для вызовов адаптеров в тестах."""
    return ExecutionContext(deadline=Deadline.after(seconds))


def _expired_ctx() -> ExecutionContext:
    """Истёкший ``ExecutionContext`` (нулевой остаток, без I/O)."""
    return ExecutionContext(deadline=Deadline(0.0))


#: Адаптер (реализация порта) для fake-сборки Ctx: поле Ctx → порт.
ADAPTER_CASES = [
    ("discovery", FilesystemDiscovery(_DUMMY_CONFIG), ports.ServiceDiscovery),
    ("docker", DockerAdapter(_DUMMY_CONFIG), ports.DockerReader),
    ("caddy", CaddyAdapter(_DUMMY_CONFIG), ports.CaddyReader),
    ("master", MasterAdapter(_DUMMY_CONFIG), ports.MasterGateway),
    ("prober", ProbeAdapter(_DUMMY_CONFIG), ports.HealthProber),
    ("locks", LocksManager(_DUMMY_CONFIG), ports.LockManager),
    ("cache", CacheAdapter(_DUMMY_CONFIG), ports.CacheStore),
    ("journal", JournalAdapter(_DUMMY_CONFIG), ports.Journal),
]

#: Модули ``sources/``, которым разрешён импорт ``legacy_cli`` (только v1-обёртка compose).
WRAPPER_MODULES = frozenset({"compose.py"})

#: Ровно 10 модулей пакета (T6: __init__ + 9 адаптеров/обёрток).
EXPECTED_MODULES = frozenset(
    {
        "__init__.py",
        "filesystem.py",
        "compose.py",
        "docker.py",
        "locks.py",
        "master.py",
        "caddy.py",
        "probe.py",
        "cache.py",
        "journal.py",
    }
)

#: Внешние библиотеки, запрещённые в ``sources/*`` (вывод/CLI — только cli.py и ui/).
FORBIDDEN_IMPORT_ROOTS = frozenset({"typer", "rich", "click"})

#: Заготовки портов: тело метода → ``NotImplementedError``, docstring — фаза наполнения.
#: ``DockerAdapter`` (T4), ``CaddyAdapter`` (T5), ``ProbeAdapter`` (T6) и
#: ``MasterAdapter`` (T7) исключены: их порты наполнены в P2.
STUB_CALLS = [
    (CacheAdapter(_DUMMY_CONFIG), "get", ("key",)),
    (JournalAdapter(_DUMMY_CONFIG), "record", ("deployed svc",)),
    (LocksManager(_DUMMY_CONFIG), "acquire", ("global",)),
]


def _sources_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "apps_platform" / "sources"


def _sources_files() -> list[Path]:
    return sorted(_sources_dir().glob("*.py"))


def test_sources_package_contains_exactly_ten_modules() -> None:
    """Пакет sources/ ровно из 10 файлов — состав фиксирован бэклогом T6."""
    assert {path.name for path in _sources_files()} == EXPECTED_MODULES


@pytest.mark.parametrize(
    ("field", "adapter", "port"),
    ADAPTER_CASES,
    ids=[f"{field}-{port.__name__}" for field, _adapter, port in ADAPTER_CASES],
)
def test_adapter_satisfies_its_port(field: str, adapter: object, port: type) -> None:
    """Каждый адаптер проходит isinstance-проверку своего runtime_checkable-порта (fake-Ctx)."""
    assert isinstance(adapter, port), f"{field}: {type(adapter).__name__} не реализует {port.__name__}"


def test_fake_ctx_assembles_all_eight_adapters() -> None:
    """Словарь адаптеров в стиле Ctx содержит все 8 и каждое значение — реализация порта."""
    fake_ctx = {field: adapter for field, adapter, _port in ADAPTER_CASES}
    assert set(fake_ctx) == {"discovery", "docker", "caddy", "master", "prober", "locks", "cache", "journal"}
    assert isinstance(fake_ctx["discovery"], ports.ServiceDiscovery)
    assert isinstance(fake_ctx["docker"], ports.DockerReader)
    assert isinstance(fake_ctx["caddy"], ports.CaddyReader)
    assert isinstance(fake_ctx["master"], ports.MasterGateway)
    assert isinstance(fake_ctx["prober"], ports.HealthProber)
    assert isinstance(fake_ctx["locks"], ports.LockManager)
    assert isinstance(fake_ctx["cache"], ports.CacheStore)
    assert isinstance(fake_ctx["journal"], ports.Journal)


def _make_project(root: Path) -> None:
    """tmp-структура проекта: core + public + internal сервисы.

    Признак сервиса: core — ``service.yml`` (паритет Master discovery),
    public/internal — ``docker-compose.yml`` (правило v1).
    """
    for rel in ("services/public/svc1", "services/internal/svc2", "_core/master"):
        svc_dir = root / rel
        svc_dir.mkdir(parents=True)
        (svc_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (root / "_core" / "master" / "service.yml").write_text("name: master\nvisibility: core\n", encoding="utf-8")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    """Корень tmp-проекта; путь передаётся адаптеру явным ``AppConfig``."""
    _make_project(tmp_path)
    return tmp_path


def test_list_services_returns_servicerefs_with_visibility_by_path(project_root: Path) -> None:
    """``list_services(ctx)`` — 3 ``ServiceRef``: visibility по пути; без манифестов routing=None."""
    refs = FilesystemDiscovery(_config(project_root)).list_services(_ctx())

    assert len(refs) == 3
    assert all(isinstance(ref, ServiceRef) for ref in refs)
    by_name = {ref.name: ref for ref in refs}
    assert set(by_name) == {"svc1", "svc2", "master"}
    assert by_name["svc1"].visibility is Visibility.PUBLIC
    assert by_name["svc1"].path == project_root / "services" / "public" / "svc1"
    assert by_name["svc2"].visibility is Visibility.INTERNAL
    assert by_name["svc2"].path == project_root / "services" / "internal" / "svc2"
    assert by_name["master"].visibility is Visibility.CORE
    assert by_name["master"].path == project_root / "_core" / "master"

    assert all(ref.routing is None for ref in refs)
    assert all(ref.path.is_dir() for ref in refs)


def test_missing_services_root_raises_config_not_found(tmp_path: Path) -> None:
    """H8: отсутствие обязательного ``services_root`` → ``config_not_found`` (exit 3), не пустой список."""
    config = _config(tmp_path)
    assert not config.services_root.exists()
    discovery = FilesystemDiscovery(config)

    calls = (
        lambda: discovery.list_services(_ctx()),
        lambda: discovery.list_manifests(_ctx()),
        lambda: discovery.manifest_issues(),
        lambda: discovery.catalog(_ctx()),
    )
    for call in calls:
        with pytest.raises(PlatformError) as excinfo:
            call()
        assert excinfo.value.code == "config_not_found"
        assert excinfo.value.exit_code == 3


def test_services_root_not_directory_raises_config_not_found(tmp_path: Path) -> None:
    """``services_root`` — файл, а не каталог → ``config_not_found`` (exit 3)."""
    (tmp_path / "services").write_text("not a dir", encoding="utf-8")
    discovery = FilesystemDiscovery(_config(tmp_path))

    with pytest.raises(PlatformError) as excinfo:
        discovery.catalog(_ctx())
    assert excinfo.value.code == "config_not_found"
    assert excinfo.value.exit_code == 3


def test_unreadable_services_root_raises_config_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Нечитаемый ``services_root`` (OSError при scandir) → ``config_not_found`` (exit 3)."""
    _make_project(tmp_path)
    real_scandir = os.scandir

    def _fake_scandir(path: object, *args: object, **kwargs: object) -> object:
        if Path(str(path)) == tmp_path / "services":
            raise PermissionError("нет доступа")
        return real_scandir(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("apps_platform.sources.filesystem.os.scandir", _fake_scandir)
    discovery = FilesystemDiscovery(_config(tmp_path))

    with pytest.raises(PlatformError) as excinfo:
        discovery.list_services(_ctx())
    assert excinfo.value.code == "config_not_found"
    assert excinfo.value.exit_code == 3


def test_list_services_checks_budget_between_reads(tmp_path: Path) -> None:
    """``ExecutionContext`` с нулевым остатком не мешает проверить root, но останавливает чтение каталогов."""
    _make_project(tmp_path)
    refs = FilesystemDiscovery(_config(tmp_path)).list_services(_expired_ctx())
    assert refs == []


def test_all_adapters_require_app_config() -> None:
    """Каждый из 8 адаптеров требует обязательный ``AppConfig`` в конструкторе (ADR-007 §1)."""
    for adapter_cls in (
        FilesystemDiscovery,
        DockerAdapter,
        CaddyAdapter,
        MasterAdapter,
        ProbeAdapter,
        LocksManager,
        CacheAdapter,
        JournalAdapter,
    ):
        with pytest.raises(TypeError):
            adapter_cls()  # type: ignore[call-arg]


def test_filesystem_discovery_explicit_path_overrides(tmp_path: Path) -> None:
    """Именованные ``services_root``/``core_root`` переопределяют пути из ``AppConfig``."""
    _write_service(tmp_path / "alt-services", "public/custom", "name: custom\nvisibility: public\nrouting: none\n")
    _write_service(tmp_path / "alt-core", "core-svc", "name: core-svc\nvisibility: core\nrouting: none\n")

    discovery = FilesystemDiscovery(
        _config(tmp_path),
        services_root=tmp_path / "alt-services",
        core_root=tmp_path / "alt-core",
    )
    refs = discovery.list_services()

    assert {ref.name for ref in refs} == {"custom", "core-svc"}
    assert next(ref for ref in refs if ref.name == "custom").visibility is Visibility.PUBLIC
    assert next(ref for ref in refs if ref.name == "core-svc").visibility is Visibility.CORE


def test_run_compose_delegates_to_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run_compose`` делигирует аргументы и dry_run в ``legacy_cli.compose_cmd`` без переписывания."""
    captured: list[tuple[Path, tuple[str, ...], bool]] = []

    def _fake(service_path: Path, *args: str, dry_run: bool = False) -> object:
        captured.append((service_path, args, dry_run))
        return "sentinel"

    monkeypatch.setattr(legacy_cli, "compose_cmd", _fake)
    result = compose_source.run_compose(Path("/srv/svc1"), "up", "-d", dry_run=True)

    assert result == "sentinel"
    assert captured == [(Path("/srv/svc1"), ("up", "-d"), True)]


def test_run_compose_converts_typer_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """typer.Exit(3) из ``compose_cmd`` → PlatformError(config_not_found), exit 3."""

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise typer.Exit(3)

    monkeypatch.setattr(legacy_cli, "compose_cmd", _boom)
    with pytest.raises(PlatformError) as excinfo:
        compose_source.run_compose(Path("/srv/svc1"), "up")

    assert excinfo.value.code == "config_not_found"
    assert excinfo.value.exit_code == 3


def test_run_compose_converts_filedirectory_error_to_docker_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отсутствие бинаря docker (FileNotFoundError) → PlatformError(docker_unavailable), exit 3."""

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(legacy_cli, "compose_cmd", _boom)
    with pytest.raises(PlatformError) as excinfo:
        compose_source.run_compose(Path("/srv/svc1"), "up", "-d")

    assert excinfo.value.code == "docker_unavailable"
    assert excinfo.value.exit_code == 3


def test_run_compose_converts_permission_error_to_docker_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """T3.8: PermissionError на docker.sock/CLI → docker_unavailable (exit 3), не internal_error."""

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise PermissionError(13, "Permission denied", "/var/run/docker.sock")

    monkeypatch.setattr(legacy_cli, "compose_cmd", _boom)
    with pytest.raises(PlatformError) as excinfo:
        compose_source.run_compose(Path("/srv/svc1"), "up", "-d")

    assert excinfo.value.code == "docker_unavailable"
    assert excinfo.value.exit_code == 3
    assert "permission denied" in excinfo.value.message.lower()
    assert "/var/run/docker.sock" not in excinfo.value.message


def test_lock_hold_busy_raises_lock_busy(tmp_path: Path) -> None:
    """Занятый lock (второй ``hold``) → PlatformError(lock_busy), exit 3."""
    config = _config(tmp_path)

    with LocksManager(config).hold(), pytest.raises(PlatformError) as excinfo, LocksManager(config).hold():
        pass

    assert excinfo.value.code == "lock_busy"
    assert excinfo.value.exit_code == 3


def test_lock_hold_blocking_timeout_raises_lock_busy(tmp_path: Path) -> None:
    """``blocking=True`` с истёкшим timeout → PlatformError(lock_busy), exit 3."""
    config = _config(tmp_path)

    with (
        LocksManager(config).hold(),
        pytest.raises(PlatformError) as excinfo,
        LocksManager(config).hold(blocking=True, timeout=0.05),
    ):
        pass

    assert excinfo.value.code == "lock_busy"
    assert excinfo.value.exit_code == 3


def test_lock_hold_does_not_convert_body_exceptions(tmp_path: Path) -> None:
    """Исключения тела ``with`` не конвертируются — конверсируется только захват lock'а."""
    config = _config(tmp_path)
    with pytest.raises(ValueError, match="boom"), LocksManager(config).hold():
        raise ValueError("boom")


def test_lock_hold_creates_locks_dir_and_releases(tmp_path: Path) -> None:
    """``hold`` создаёт ``config.locks_dir`` и освобождает lock после выхода."""
    config = make_app_config(root=tmp_path, ops_config={}, user_prefs=UserPrefs())
    manager = LocksManager(config)

    with manager.hold():
        assert (config.locks_dir / "platform-cli.lock").exists()
    with manager.hold():
        pass


@pytest.mark.parametrize(
    ("adapter", "method", "args"),
    STUB_CALLS,
    ids=[f"{type(adapter).__name__}.{method}" for adapter, method, _args in STUB_CALLS],
)
def test_skeleton_methods_raise_not_implemented(adapter: object, method: str, args: tuple[str, ...]) -> None:
    """Заготовки портов (docker.inspect, master.info, locks.acquire, …) — NotImplementedError."""
    with pytest.raises(NotImplementedError):
        getattr(adapter, method)(*args)


@pytest.mark.parametrize(
    "adapter",
    [
        CacheAdapter(_DUMMY_CONFIG),
        JournalAdapter(_DUMMY_CONFIG),
        LocksManager(_DUMMY_CONFIG),
    ],
    ids=lambda value: type(value).__name__,
)
def test_skeleton_docstrings_declare_phase(adapter: object) -> None:
    """Скелет указывает фазу наполнения «наполняется в Pn» (адаптеры T4/T5/T7 исключены)."""
    doc = inspect.getdoc(adapter) or ""
    assert re.search(r"наполн\w* в P\d", doc), f"{type(adapter).__name__}: в docstring нет фазы наполнения"


def _import_facts(path: Path) -> tuple[set[str], set[str], set[str], list[ast.Call]]:
    """AST-факты файла: корневые имена, полные имена, имена из ``from apps_platform import`` и вызовы print."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    modules: set[str] = set()
    from_apps_platform: set[str] = set()
    print_calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
            modules.add(node.module)
            if node.module == "apps_platform":
                from_apps_platform.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            is_name_print = isinstance(node.func, ast.Name) and node.func.id == "print"
            is_attr_print = isinstance(node.func, ast.Attribute) and node.func.attr == "print"
            if is_name_print or is_attr_print:
                print_calls.append(node)
    return roots, modules, from_apps_platform, print_calls


def test_sources_have_no_typer_rich_imports_and_no_print() -> None:
    """Ни один ``sources/*.py`` не импортирует Typer/Rich/click и не делает print/console.print."""
    for path in _sources_files():
        roots, _modules, _from_apps, print_calls = _import_facts(path)
        forbidden = roots & FORBIDDEN_IMPORT_ROOTS
        assert not forbidden, f"{path.name}: запрещённые импорты {sorted(forbidden)}"
        assert not print_calls, f"{path.name}: запрещён вызов print/print-атрибута"


def test_sources_do_not_import_v2_cli_or_commands() -> None:
    """Ни один ``sources/*.py`` не импортирует ``apps_platform.cli`` (v2) и ``apps_platform.commands``."""
    for path in _sources_files():
        _roots, modules, from_apps_platform, _prints = _import_facts(path)
        assert "apps_platform.cli" not in modules, f"{path.name}: импорт apps_platform.cli запрещён"
        assert not any(name.startswith("apps_platform.commands") for name in modules), path.name
        assert "cli" not in from_apps_platform, f"{path.name}: 'from apps_platform import cli' запрещён"
        assert "commands" not in from_apps_platform, f"{path.name}: 'from apps_platform import commands' запрещён"


def test_legacy_cli_imported_only_in_v1_compose_wrapper() -> None:
    """``legacy_cli`` импортирует только v1-обёртка ``compose.py``; v2-адаптеры — никогда."""
    for path in _sources_files():
        _roots, modules, from_apps_platform, _prints = _import_facts(path)
        has_legacy = "apps_platform.legacy_cli" in modules or "legacy_cli" in from_apps_platform
        assert has_legacy == (path.name in WRAPPER_MODULES), (
            f"{path.name}: legacy_cli импортирован={has_legacy}, разрешено={path.name in WRAPPER_MODULES}"
        )


# --- T3: манифесты, каталог, URL-правило §4.4, SERVICES_ROOT ---

#: Мусорные строки caddy (регрессия ² §11.6.3): из них URL не вычисляются никогда.
_CADDY_JUNK = """\
https://tls
https://@sentry
https://apps.openedu.urfu.ru@sentry
example.test {
    reverse_proxy http://localhost:8000
}
"""

#: Манифесты фикстур по инвентарю Прил. F (все routing-типы + `none`).
PROD_MANIFESTS = {
    "caddy": (
        "name: caddy\n"
        "visibility: core\n"
        "routing:\n"
        "  - type: port\n"
        "    port: 443\n"
        "    internal_port: 80\n"
        "    container_name: caddy\n"
    ),
    "master": (
        "name: platform-master\n"
        "display_name: Platform Master\n"
        "type: docker-compose\n"
        "visibility: internal\n"
        "routing:\n"
        "  - type: subfolder\n"
        "    base_domain: apps.example.test\n"
        "    path: /admin\n"
        "    internal_port: 8001\n"
        "    container_name: platform-master\n"
        "    strip_prefix: true\n"
        "health:\n"
        "  enabled: true\n"
        "  endpoint: /healthz\n"
        "backup:\n"
        "  enabled: true\n"
        '  schedule: "0 2 * * *"\n'
    ),
    "course-archive-explorer": (
        "name: course-archive-explorer\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: subfolder\n"
        "    base_domain: apps.example.test\n"
        "    internal_port: 8080\n"
        "    container_name: course-archive-explorer-frontend-1\n"
    ),
    "support": (
        "name: support\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: domain\n"
        "    domain: support.example.test\n"
        "    internal_port: 80\n"
        "    container_name: support-zammad-web\n"
        "health:\n"
        "  endpoint: /healthz\n"
        "backup:\n"
        "  enabled: false\n"
    ),
    "urfu-forms": (
        "name: urfu-forms\n"
        "visibility: public\n"
        "routing:\n"
        "  - type: domain\n"
        "    domain: forms.example.test\n"
        "    internal_port: 8000\n"
        "    container_name: urfu_forms_backend\n"
    ),
    "imap-proxy": "name: imap-proxy\nvisibility: internal\nrouting: none\n",
}

#: Порядок каталога (v1): core, public, internal; внутри группы — по имени.
PROD_ORDER = ["caddy", "master", "course-archive-explorer", "support", "urfu-forms", "imap-proxy"]


def _write_service(root: Path, rel: str, manifest: str | None = None) -> Path:
    """Один сервис проекта: каталог + docker-compose.yml (+ service.yml, если задан)."""
    svc_dir = root / rel
    svc_dir.mkdir(parents=True, exist_ok=True)
    (svc_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    if manifest is not None:
        (svc_dir / "service.yml").write_text(manifest, encoding="utf-8")
    return svc_dir


def _make_prod_project(root: Path) -> None:
    """tmp-проект по инвентарю Прил. F + мусорные строки caddy + core-каталоги без манифеста."""
    _write_service(root, "_core/caddy", PROD_MANIFESTS["caddy"])
    _write_service(root, "_core/master", PROD_MANIFESTS["master"])
    # Core-раскладка без service.yml (находка приёмки yoga): не сервисы.
    for junk in ("_core/backup", "_core/kopia", "_core/caddy.backup"):
        _write_service(root, junk)
    _write_service(root, "services/public/support", PROD_MANIFESTS["support"])
    _write_service(root, "services/public/urfu-forms", PROD_MANIFESTS["urfu-forms"])
    _write_service(root, "services/public/course-archive-explorer", PROD_MANIFESTS["course-archive-explorer"])
    _write_service(root, "services/internal/imap-proxy", PROD_MANIFESTS["imap-proxy"])
    junk_dir = root / "_core" / "caddy" / "conf.d"
    junk_dir.mkdir()
    (junk_dir / "garbage.caddy").write_text(_CADDY_JUNK, encoding="utf-8")


@pytest.fixture
def prod_project(tmp_path: Path) -> Path:
    """Корень tmp-проекта по фикстурам Прил. F (манифесты всех routing-типов + мусор caddy)."""
    _make_prod_project(tmp_path)
    return tmp_path


def test_catalog_prod_fixture_url_table(prod_project: Path) -> None:
    """Каталог по фикстурам Прил. F: URL-таблица §4.4; imap-proxy без http://localhost:8000."""
    catalog = FilesystemDiscovery(_config(prod_project)).catalog()

    assert catalog.source is ObservationSource.FILESYSTEM
    assert [entry.name for entry in catalog.entries] == PROD_ORDER
    entries = {entry.name: entry for entry in catalog.entries}
    assert entries["support"].url == "https://support.example.test"
    assert entries["support"].routing_label == "https://support.example.test"
    assert entries["urfu-forms"].url == "https://forms.example.test"
    assert entries["course-archive-explorer"].url == "https://apps.example.test/course-archive-explorer"
    assert entries["master"].url == "https://apps.example.test/admin"
    assert entries["caddy"].url is None
    assert entries["caddy"].routing_label == "порт 443"
    imap = entries["imap-proxy"]
    assert imap.url is None
    assert imap.routing_label == NO_HTTP_LABEL
    for entry in catalog.entries:
        rendered = (entry.url or "") + entry.routing_label
        assert "localhost" not in rendered
        assert "http://" not in rendered


def test_caddy_garbage_never_becomes_urls(prod_project: Path) -> None:
    """Мусорные строки caddy не влияют на URL: caddy вообще не читается (регрессия ²)."""
    catalog = FilesystemDiscovery(_config(prod_project)).catalog()
    rendered = [(entry.url or "") + entry.routing_label for entry in catalog.entries]
    assert not any("https://tls" in item or "@sentry" in item or "localhost:8000" in item for item in rendered)


def test_prod_project_manifests_have_no_issues(prod_project: Path) -> None:
    """Фикстуры Прил. F разбираются целиком — маркеров для T8 нет."""
    discovery = FilesystemDiscovery(_config(prod_project))
    assert discovery.manifest_issues() == []
    assert len(discovery.list_manifests()) == len(PROD_ORDER)


def test_list_services_order_and_routing_from_manifest(prod_project: Path) -> None:
    """``list_services()``: порядок v1 (core, public, internal), routing из манифеста."""
    refs = FilesystemDiscovery(_config(prod_project)).list_services()

    assert [ref.name for ref in refs] == PROD_ORDER
    by_name = {ref.name: ref for ref in refs}
    assert by_name["caddy"].routing is Routing.PORT
    assert by_name["master"].routing is Routing.SUBFOLDER
    assert by_name["support"].routing is Routing.DOMAIN
    assert by_name["imap-proxy"].routing is Routing.NONE
    # visibility — по каталогу; расхождение с манифестом не парсится (finding T8)
    assert by_name["master"].visibility is Visibility.CORE
    assert by_name["imap-proxy"].visibility is Visibility.INTERNAL


def test_name_and_visibility_mismatch_are_not_rejected(prod_project: Path) -> None:
    """name≠каталог и visibility≠каталог проходят разбор — finding'и ``manifest/*`` в T8."""
    manifests = {ref.name: manifest for ref, manifest in FilesystemDiscovery(_config(prod_project)).list_manifests()}

    assert len(manifests) == 6
    assert manifests["master"].name == "platform-master"
    # T3.2/H1: effective visibility из раскладки (core) — в манифесте; объявленная
    # visibility сохраняется в declared_visibility для finding manifest/visibility-dir.
    assert manifests["master"].visibility is Visibility.CORE
    assert manifests["master"].declared_visibility is Visibility.INTERNAL


URL_TABLE = [
    (
        "domain",
        ServiceManifest(
            name="api",
            visibility=Visibility.PUBLIC,
            routing=[RoutingEntry(type=Routing.DOMAIN, domain="api.example.test")],
        ),
        "api",
        "https://api.example.test",
        "https://api.example.test",
    ),
    (
        "subfolder-with-path",
        ServiceManifest(
            name="web",
            visibility=Visibility.PUBLIC,
            routing=[RoutingEntry(type=Routing.SUBFOLDER, base_domain="example.test", path="/web")],
        ),
        "web",
        "https://example.test/web",
        "https://example.test/web",
    ),
    (
        "subfolder-default-path",
        ServiceManifest(
            name="web",
            visibility=Visibility.PUBLIC,
            routing=[RoutingEntry(type=Routing.SUBFOLDER, base_domain="example.test")],
        ),
        "web",
        "https://example.test/web",
        "https://example.test/web",
    ),
    (
        "subfolder-path-without-slash",
        ServiceManifest(
            name="web",
            visibility=Visibility.PUBLIC,
            routing=[RoutingEntry(type=Routing.SUBFOLDER, base_domain="example.test", path="web")],
        ),
        "web",
        "https://example.test/web",
        "https://example.test/web",
    ),
    (
        "port",
        ServiceManifest(
            name="imap-proxy",
            visibility=Visibility.INTERNAL,
            routing=[RoutingEntry(type=Routing.PORT, port=8080)],
        ),
        "imap-proxy",
        "порт 8080",
        None,
    ),
    (
        "none",
        ServiceManifest(name="imap-proxy", visibility=Visibility.INTERNAL, routing=[], routing_none=True),
        "imap-proxy",
        NO_HTTP_LABEL,
        None,
    ),
    (
        "forgotten",
        ServiceManifest(name="legacy", visibility=Visibility.PUBLIC),
        "legacy",
        NO_URL_LABEL,
        None,
    ),
    (
        "empty-list",
        ServiceManifest(name="legacy", visibility=Visibility.PUBLIC, routing=[]),
        "legacy",
        NO_URL_LABEL,
        None,
    ),
    (
        "first-entry-wins",
        ServiceManifest(
            name="web",
            visibility=Visibility.PUBLIC,
            routing=[
                RoutingEntry(type=Routing.PORT, port=8080),
                RoutingEntry(type=Routing.DOMAIN, domain="web.example.test"),
            ],
        ),
        "web",
        "порт 8080",
        None,
    ),
    (
        "domain-entry-without-domain",
        ServiceManifest(name="web", visibility=Visibility.PUBLIC, routing=[RoutingEntry(type=Routing.DOMAIN)]),
        "web",
        NO_URL_LABEL,
        None,
    ),
    (
        "subfolder-entry-without-base-domain",
        ServiceManifest(
            name="web",
            visibility=Visibility.PUBLIC,
            routing=[RoutingEntry(type=Routing.SUBFOLDER, path="/web")],
        ),
        "web",
        NO_URL_LABEL,
        None,
    ),
    (
        "path-entry-has-no-url",
        ServiceManifest(
            name="support",
            visibility=Visibility.PUBLIC,
            routing=[
                RoutingEntry(
                    type=Routing.PATH,
                    domain="help.example.test",
                    path="/bridges/vk",
                    internal_port=8080,
                    container_name="support-vk-bridge",
                )
            ],
        ),
        "support",
        NO_URL_LABEL,
        None,
    ),
]


@pytest.mark.parametrize(
    ("manifest", "service_name", "label", "url"),
    [case[1:] for case in URL_TABLE],
    ids=[case[0] for case in URL_TABLE],
)
def test_url_rule_matches_table_44(manifest: ServiceManifest, service_name: str, label: str, url: str | None) -> None:
    """URL-таблица §4.4: колонка URL строго из манифеста; URL — только для domain/subfolder."""
    assert url_columns(manifest, service_name=service_name) == (label, url)


def test_parse_manifest_full_contract() -> None:
    """Разбор Прил. B: все поля; лишние ключи манифеста игнорируются; цифровая строка → int."""
    manifest = parse_manifest(
        {
            "name": "platform-master",
            "display_name": "Platform Master",
            "type": "docker-compose",
            "visibility": "internal",
            "routing": [
                {
                    "type": "subfolder",
                    "base_domain": "apps.example.test",
                    "path": "/admin",
                    "internal_port": "8001",
                    "container_name": "platform-master",
                    "strip_prefix": True,
                }
            ],
            "health": {"enabled": True, "endpoint": "/healthz", "interval": "30s"},
            "backup": {"enabled": True, "schedule": "0 2 * * *", "retention": 7},
            "tags": ["core"],
        }
    )

    assert manifest.name == "platform-master"
    assert manifest.visibility is Visibility.INTERNAL
    assert manifest.routing is not None and len(manifest.routing) == 1
    entry = manifest.routing[0]
    assert entry.type is Routing.SUBFOLDER
    assert entry.base_domain == "apps.example.test"
    assert entry.path == "/admin"
    assert entry.internal_port == 8001
    assert entry.container_name == "platform-master"
    assert entry.auto_subdomain is False
    assert manifest.routing_none is False
    assert manifest.health_endpoint == "/healthz"
    assert manifest.backup_enabled is True


def test_parse_manifest_routing_three_states() -> None:
    """Три состояния routing: забытое поле / ``none`` / список записей (§3.2, Приложение B)."""
    explicit_none = parse_manifest({"name": "imap-proxy", "visibility": "internal", "routing": "none"})
    assert explicit_none.routing == []
    assert explicit_none.routing_none is True

    forgotten = parse_manifest({"name": "legacy", "visibility": "public"})
    assert forgotten.routing is None
    assert forgotten.routing_none is False

    entries = parse_manifest(
        {"name": "api", "visibility": "public", "routing": [{"type": "domain", "domain": "api.example.test"}]}
    )
    assert entries.routing_none is False
    assert entries.routing is not None and entries.routing[0].type is Routing.DOMAIN


def test_parse_manifest_path_routing_entry() -> None:
    """T5: type: path парсится (мосты /bridges/*); поля domain/path/container_name."""
    manifest = parse_manifest(
        {
            "name": "support",
            "visibility": "public",
            "routing": [
                {
                    "type": "domain",
                    "domain": "help.example.test",
                    "internal_port": 3000,
                    "container_name": "support-zammad-web",
                },
                {
                    "type": "path",
                    "domain": "help.example.test",
                    "path": "/bridges/vk",
                    "internal_port": 8080,
                    "container_name": "support-vk-bridge",
                },
            ],
        }
    )
    assert len(manifest.routing) == 2
    path_entry = manifest.routing[1]
    assert path_entry.type is Routing.PATH
    assert path_entry.domain == "help.example.test"
    assert path_entry.path == "/bridges/vk"
    assert path_entry.container_name == "support-vk-bridge"
    assert path_entry.internal_port == 8080


def test_parse_manifest_optional_sections() -> None:
    """``health.endpoint``/``backup.enabled`` опциональны; отсутствие секций → None."""
    bare = parse_manifest({"name": "api", "visibility": "public"})
    assert bare.health_endpoint is None
    assert bare.backup_enabled is None

    partial = parse_manifest({"name": "api", "visibility": "public", "backup": {"schedule": "0 2 * * *"}})
    assert partial.backup_enabled is None


def test_parse_manifest_rejects_non_mapping() -> None:
    """Не-объект в манифесте — маркер ``invalid-yaml``."""
    with pytest.raises(ManifestError) as excinfo:
        parse_manifest("just a string")
    assert excinfo.value.code == ISSUE_INVALID_YAML


@pytest.mark.parametrize("name", ["a", "0", "9", "svc-1", "my_svc", "a-b_c123", "x" * 63])
def test_manifest_name_regex_accepts_valid(name: str) -> None:
    """Валидные имена (``[a-z0-9][a-z0-9_-]{0,62}``, Приложение B) разбираются."""
    assert parse_manifest({"name": name, "visibility": "public"}).name == name


@pytest.mark.parametrize("name", ["", "A", "-x", "_x", "x y", "имя", ".x", "x" * 64, None, 7, True])
def test_manifest_name_regex_rejects_invalid(name: object) -> None:
    """Невалидное имя — битый манифест, маркер ``invalid-name``."""
    with pytest.raises(ManifestError) as excinfo:
        parse_manifest({"name": name, "visibility": "public"})
    assert excinfo.value.code == ISSUE_INVALID_NAME


def test_parse_manifest_visibility_closed_values() -> None:
    """``visibility`` — закрытый набор; расхождение с каталогом здесь не проверяется."""
    with pytest.raises(ManifestError) as excinfo:
        parse_manifest({"name": "api", "visibility": "everywhere"})
    assert excinfo.value.code == ISSUE_INVALID_VISIBILITY

    with pytest.raises(ManifestError) as excinfo:
        parse_manifest({"name": "api"})
    assert excinfo.value.code == ISSUE_INVALID_VISIBILITY

    assert parse_manifest({"name": "api", "visibility": "core"}).visibility is Visibility.CORE


@pytest.mark.parametrize(
    "routing",
    [
        "banana",
        "None",
        42,
        {"type": "domain"},
    ],
)
def test_parse_manifest_routing_invalid_structures(routing: object) -> None:
    """Структурно битый ``routing`` (не список/не ``none``) — маркер ``invalid-routing``."""
    with pytest.raises(ManifestError) as excinfo:
        parse_manifest({"name": "api", "visibility": "public", "routing": routing})
    assert excinfo.value.code == ISSUE_INVALID_ROUTING


@pytest.mark.parametrize(
    "routing",
    [
        [{"type": "none"}],
        [42],
        [{"type": "domain", "domain": 7}],
        [{"type": "port", "port": "abc"}],
        [{"type": "port", "port": True}],
    ],
)
def test_parse_manifest_invalid_routing_entry_skipped_with_diagnostics(routing: object) -> None:
    """T3.2: невалидная запись отбрасывается с диагностикой, манифест не падает."""
    manifest = parse_manifest({"name": "api", "visibility": "public", "routing": routing})
    assert manifest.routing == []
    codes = {diag.code for diag in manifest.diagnostics}
    assert codes & {"manifest/routing-entry", "manifest/unknown-route-type"}


def test_broken_manifests_skipped_with_markers_for_t8(tmp_path: Path) -> None:
    """Битый манифест не роняет каталог: сервис пропускается, причина — маркер для T8."""
    _write_service(tmp_path, "services/public/good", "name: good\nvisibility: public\nrouting: none\n")
    _write_service(tmp_path, "services/public/broken-yaml", "routing: [\n")
    _write_service(tmp_path, "services/public/bad-name", "name: Bad_Name\nvisibility: public\n")
    _write_service(tmp_path, "services/public/bad-visibility", "name: bad-visibility\nvisibility: everywhere\n")
    _write_service(tmp_path, "services/public/bad-routing", "name: bad-routing\nvisibility: public\nrouting: banana\n")
    discovery = FilesystemDiscovery(_config(tmp_path))

    refs = discovery.list_services()
    assert {ref.name for ref in refs} == {"good", "broken-yaml", "bad-name", "bad-visibility", "bad-routing"}

    assert [entry.name for entry in discovery.catalog().entries] == ["good"]
    assert [ref.name for ref, _manifest in discovery.list_manifests()] == ["good"]
    issues = {issue.ref.name: issue for issue in discovery.manifest_issues()}
    assert {name: issue.code for name, issue in issues.items()} == {
        "broken-yaml": ISSUE_INVALID_YAML,
        "bad-name": ISSUE_INVALID_NAME,
        "bad-visibility": ISSUE_INVALID_VISIBILITY,
        "bad-routing": ISSUE_INVALID_ROUTING,
    }
    # M7: detail различает YAML syntax / not-mapping / no-access; коды не схлопываются.
    assert isinstance(discovery.manifest_issues()[0], ManifestIssue)
    assert "YAML syntax" in issues["broken-yaml"].detail
    assert "name" in issues["bad-name"].detail
    assert "visibility" in issues["bad-visibility"].detail
    assert "routing" in issues["bad-routing"].detail


def test_missing_manifest_keeps_service_with_marker(tmp_path: Path) -> None:
    """Нет ``service.yml`` — не «битый»: сервис в каталоге с «URL отсутствует», маркер ``missing``."""
    _write_service(tmp_path, "services/public/lonely")
    discovery = FilesystemDiscovery(_config(tmp_path))

    entries = discovery.catalog().entries
    assert [entry.name for entry in entries] == ["lonely"]
    assert entries[0].url is None
    assert entries[0].routing_label == NO_URL_LABEL
    assert entries[0].routes == []
    assert entries[0].manifest_path == tmp_path / "services" / "public" / "lonely" / "service.yml"
    issues = discovery.manifest_issues()
    assert [(issue.ref.name, issue.code) for issue in issues] == [("lonely", ISSUE_MISSING)]
    assert issues[0].detail
    assert discovery.list_manifests() == []


def test_forgotten_routing_field_has_no_url(tmp_path: Path) -> None:
    """Забытое поле ``routing`` ≠ ``routing: none``: URL отсутствует, ``ServiceRef.routing is None``."""
    _write_service(tmp_path, "services/public/legacy-app", "name: legacy-app\nvisibility: public\n")
    discovery = FilesystemDiscovery(_config(tmp_path))

    entry = discovery.catalog().entries[0]
    assert entry.url is None
    assert entry.routing_label == NO_URL_LABEL
    assert discovery.list_services()[0].routing is None


def test_services_root_env_switches_scan_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SERVICES_ROOT`` (config-слой) переопределяет корень ``services/``; ядро — как обычно (§18.2)."""
    _write_service(tmp_path, "_core/master", "name: master\nvisibility: core\nrouting: none\n")
    _write_service(tmp_path, "services/public/legacy", "name: legacy\nvisibility: public\nrouting: none\n")
    alt = tmp_path / "alt-services"
    _write_service(alt, "public/newsvc", "name: newsvc\nvisibility: public\nrouting: none\n")
    _write_service(alt, "internal/hidden", "name: hidden\nvisibility: internal\nrouting: none\n")
    monkeypatch.setenv("SERVICES_ROOT", str(alt))
    config = make_app_config(root=tmp_path, ops_config={}, user_prefs=UserPrefs())

    names = [entry.name for entry in FilesystemDiscovery(config).catalog().entries]
    assert names == ["master", "newsvc", "hidden"]
    assert "legacy" not in names


def test_core_dirs_without_manifest_are_not_services(tmp_path: Path) -> None:
    """Core-раскладка: сервисом считается каталог только с ``service.yml`` (паритет Master discovery).

    ``_core/backup``, ``_core/caddy`` без манифеста, ``_core/kopia`` и
    ``caddy.backup.*`` с одним ``docker-compose.yml`` не попадают ни в сервисы,
    ни в Problems/manifest issues.
    """
    _write_service(tmp_path, "_core/master", "name: master\nvisibility: core\nrouting: none\n")
    for junk in ("_core/backup", "_core/caddy", "_core/kopia", "_core/caddy.backup"):
        _write_service(tmp_path, junk)
    (tmp_path / "services").mkdir()  # H8: services_root существует (пустой)

    discovery = FilesystemDiscovery(_config(tmp_path))

    assert [ref.name for ref in discovery.list_services(_ctx())] == ["master"]
    assert [entry.name for entry in discovery.catalog(_ctx()).entries] == ["master"]
    assert discovery.manifest_issues() == []


def test_core_dir_with_manifest_without_compose_is_service(tmp_path: Path) -> None:
    """Core: ``service.yml`` — достаточный признак сервиса; ``docker-compose.yml`` не обязателен."""
    svc_dir = tmp_path / "_core" / "contracts"
    svc_dir.mkdir(parents=True)
    (svc_dir / "service.yml").write_text("name: contracts\nvisibility: core\nrouting: none\n", encoding="utf-8")
    (tmp_path / "services").mkdir()  # H8: services_root существует (пустой)

    discovery = FilesystemDiscovery(_config(tmp_path))

    refs = discovery.list_services(_ctx())
    assert [(ref.name, ref.visibility) for ref in refs] == [("contracts", Visibility.CORE)]
    assert discovery.manifest_issues() == []


def test_public_internal_keep_compose_only_marker(tmp_path: Path) -> None:
    """Public/internal не меняются: docker-compose-only каталог остаётся сервисом (минимальный манифест)."""
    _write_service(tmp_path, "services/public/compose-only")

    discovery = FilesystemDiscovery(_config(tmp_path))

    refs = discovery.list_services(_ctx())
    assert [ref.name for ref in refs] == ["compose-only"]
    assert [(issue.ref.name, issue.code) for issue in discovery.manifest_issues()] == [("compose-only", ISSUE_MISSING)]


def test_missing_core_root_does_not_break_scan(tmp_path: Path) -> None:
    """Отсутствующий ``_core`` — не ошибка: H8 обязателен только для ``services_root``."""
    _write_service(tmp_path, "services/public/web", "name: web\nvisibility: public\nrouting: none\n")

    discovery = FilesystemDiscovery(_config(tmp_path))
    assert not (tmp_path / "_core").exists()

    assert [ref.name for ref in discovery.list_services(_ctx())] == ["web"]
    assert [entry.name for entry in discovery.catalog(_ctx()).entries] == ["web"]
    assert discovery.manifest_issues() == []


# --- T4: DockerReader (facts, stats, engine-инфо) -------------------------------------------


_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "prod-2026-10-06"

#: Срез прод-базы Прил. F.2: 14 контейнеров / 6 compose-проектов (таблица F.2;
#: заголовок «15/8» арифметически не согласуется с таблицей — см. отчёт T4).
PROD_PS = "docker-ps.jsonl"
PROD_INSPECT = "docker-inspect.json"
PROD_STATS = "docker-stats.jsonl"
PROD_VERSION = "docker-version.json"


def _fixture(name: str) -> str:
    return (_FIXTURES_DIR / name).read_text(encoding="utf-8")


class FakeRunner:
    """Подмена ``subprocess.run``: stdout docker-подкоманды из фикстур, вызовы записываются."""

    def __init__(
        self,
        outputs: Mapping[str, str],
        *,
        error: BaseException | None = None,
        errors: Mapping[str, BaseException] | None = None,
    ) -> None:
        self.outputs = dict(outputs)
        self.error = error
        self.errors = dict(errors or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        subcommand = argv[1] if len(argv) > 1 else ""
        if subcommand in self.errors:
            raise self.errors[subcommand]
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(argv, 0, stdout=self.outputs.get(subcommand, ""), stderr="")


def _prod_runner() -> FakeRunner:
    return FakeRunner(
        {
            "ps": _fixture(PROD_PS),
            "inspect": _fixture(PROD_INSPECT),
            "stats": _fixture(PROD_STATS),
            "version": _fixture(PROD_VERSION),
        }
    )


def _prod_facts(**kwargs: object) -> list:
    """Факты среза через чистый парсер (``log_size_of`` по имени файла логов)."""
    return docker_parse.parse_inspect(
        _fixture(PROD_INSPECT),
        stats=docker_parse.parse_stats(_fixture(PROD_STATS)),
        **kwargs,
    )


def _support_match(facts: list) -> ServiceMatch:
    ref = ServiceRef(name="support", path=Path("services/public/support"), visibility=Visibility.PUBLIC)
    return ServiceMatch(service=ref, containers=[f for f in facts if f.compose_project == "support"])


def test_parse_ps_prod_slice() -> None:
    """``docker ps`` прод-среза: 14 записей, имена с подчёркиваниями/суффиксами сохранены (Прил. F.2)."""
    entries = docker_parse.parse_ps(_fixture(PROD_PS))

    assert len(entries) == 14
    names = {entry.name for entry in entries}
    assert "urfu_forms_backend" in names
    assert "course-archive-explorer-frontend-1" in names
    assert "support-zammad-web" in names
    assert all(len(entry.id) == 12 for entry in entries)
    assert all(entry.state == "running" for entry in entries)


def test_parse_ps_missing_optional_fields() -> None:
    """Отсутствие ``Names``/``State`` в записи ps не ломает разбор: ``""``/``None`` (обработка отсутствия полей)."""
    entries = docker_parse.parse_ps('{"ID": "abc123def456"}\n')

    assert entries == [docker_parse.PsEntry(id="abc123def456", name="", state=None)]


def test_parse_ps_rejects_missing_id_and_corrupt_output() -> None:
    """Запись без ``ID`` или не-JSON — ``ValueError`` (испорченный вывод не маскируется)."""
    with pytest.raises(ValueError):
        docker_parse.parse_ps('{"Names": "x"}\n')
    with pytest.raises(ValueError):
        docker_parse.parse_ps("not json\n")


def test_parse_ps_ids_short_and_full_hex() -> None:
    """``docker ps -a -q``: короткие (12) и полные (64) hex-ID по строкам; пустые строки пропускаются."""
    full_id = "a" * 64
    text = f"abc123def456\n\n  {full_id}  \n"
    assert docker_parse.parse_ps_ids(text) == ["abc123def456", full_id]
    assert docker_parse.parse_ps_ids("") == []
    assert docker_parse.parse_ps_ids("\n\n") == []


@pytest.mark.parametrize(
    "garbage",
    ["json", "oops", "abc123", "g" * 12, "a" * 13, "a" * 63, "abc123def45!"],
    ids=["legacy-literal", "word", "too-short", "non-hex", "13-chars", "63-chars", "punctuation"],
)
def test_parse_ps_ids_rejects_garbage(garbage: str) -> None:
    """Мусор в ``docker ps -a -q`` (в т.ч. литерал ``json`` CLI 20.10) — строгий ``ValueError``."""
    with pytest.raises(ValueError):
        docker_parse.parse_ps_ids(f"{garbage}\n")


def test_parse_inspect_prod_slice() -> None:
    """``docker inspect`` прод-среза: compose-метки, ``platform.*``, сети→IP, порты, restart, health, mem."""
    facts = _prod_facts()

    assert len(facts) == 14
    by_name = {fact.name: fact for fact in facts}

    assert by_name["support-zammad-web"].compose_project == "support"
    assert by_name["urfu_forms_backend"].compose_project == "urfu-forms"
    assert by_name["imap-proxy"].labels["platform.service"] == "imap-proxy"
    assert by_name["urfu_forms_backend"].labels["platform.visibility"] == "public"
    assert "platform.service" not in by_name["support-zammad-worker"].labels

    assert by_name["urfu_forms_backend"].networks == {"urfu-forms_internal": "172.20.0.2"}
    assert by_name["urfu-forms-frontend-1"].networks == {
        "platform_network": "172.18.0.10",
        "urfu-forms_internal": "172.20.0.3",
    }

    assert by_name["master-master-1"].published_ports == [(8001, 8000)]
    assert by_name["course-archive-explorer-backend-1"].published_ports == [(32768, 8080)]
    assert by_name["caddy-caddy-1"].published_ports == [(80, 80), (443, 443)]
    assert by_name["imap-proxy"].published_ports == []

    assert by_name["support-elasticsearch"].restart_count == 2
    assert by_name["support-redis"].restart_count == 1
    assert by_name["support-zammad-web"].restart_count == 0

    assert by_name["support-zammad-web"].health == "healthy"
    assert by_name["imap-proxy"].health is None
    assert by_name["support-zammad-web"].state == "running"
    assert by_name["support-zammad-web"].exit_code is None

    assert by_name["support-elasticsearch"].mem_usage == int(1.2 * 1024**3)
    assert by_name["support-elasticsearch"].mem_limit == 2 * 1024**3


def test_parse_inspect_merges_log_size_via_callback() -> None:
    """``log_size`` — размер файла логов по ``LogPath`` через ``log_size_of``; без пути — ``None``."""
    sizes = {
        f"/var/lib/docker/containers/{cid}/{cid}-json.log": 1000 + i for i in range(1, 15) for cid in [f"{i:02x}" * 32]
    }

    def log_size_of(path: str) -> int | None:
        return sizes.get(path)

    facts = _prod_facts(log_size_of=log_size_of)

    assert sorted(fact.log_size for fact in facts) == list(range(1001, 1015))


def test_parse_inspect_optional_fields_absent() -> None:
    """Минимальная инспекция: без меток/health/сетей/портов/LogPath — пустые коллекции и ``None``."""
    entry = {"Id": "a" * 64, "Name": "/solo", "State": {"Status": "created"}}
    fact = docker_parse.parse_inspect(json.dumps([entry]))[0]

    assert fact.name == "solo"
    assert fact.labels == {}
    assert fact.compose_project is None
    assert fact.health is None
    assert fact.networks == {}
    assert fact.published_ports == []
    assert fact.restart_count == 0
    assert fact.exit_code is None
    assert fact.mem_usage is None
    assert fact.mem_limit is None
    assert fact.log_size is None


def test_parse_inspect_exited_container_has_exit_code() -> None:
    """Код выхода: ``None`` для running (§3.2) и ``State.ExitCode`` для остановленного."""
    entry = {"Id": "b" * 64, "Name": "/dead", "State": {"Status": "exited", "ExitCode": 137}}
    fact = docker_parse.parse_inspect(json.dumps([entry]))[0]

    assert fact.exit_code == 137
    assert fact.state == "exited"


def test_parse_inspect_rejects_corrupt_output() -> None:
    """Не-массив, инспекция без ``Id``/``Name``/``State.Status`` — ``ValueError``."""
    with pytest.raises(ValueError):
        docker_parse.parse_inspect("{}")
    with pytest.raises(ValueError):
        docker_parse.parse_inspect(json.dumps([{"Name": "/x", "State": {"Status": "running"}}]))
    with pytest.raises(ValueError):
        docker_parse.parse_inspect(json.dumps([{"Id": "a" * 64, "Name": "/x"}]))


def test_parse_stats_prod_slice() -> None:
    """``docker stats`` прод-среза: ключ — имя контейнера, память/лимит/CPU разобраны."""
    samples = docker_parse.parse_stats(_fixture(PROD_STATS))

    assert len(samples) == 14
    assert samples["support-zammad-web"].mem_usage == 512 * 1024**2
    assert samples["support-zammad-web"].mem_limit == 2 * 1024**3
    assert samples["support-zammad-web"].cpu_pct == 1.2
    assert samples["imap-proxy"].mem_usage == int(25.8 * 1024**2)


def test_parse_stats_missing_and_garbage_fields() -> None:
    """Отсутствующие/испорченные ``MemUsage``/``CPUPerc`` → ``None`` (поле без источника не выдумывается)."""
    samples = docker_parse.parse_stats(
        '{"Name": "a", "MemUsage": "10MiB / 20MiB"}\n'
        '{"Name": "b", "MemUsage": "garbage", "CPUPerc": "N/A"}\n'
        '{"ID": "c0ffee"}\n'
    )

    assert samples["a"] == docker_parse.ContainerStats(mem_usage=10 * 1024**2, mem_limit=20 * 1024**2, cpu_pct=None)
    assert samples["b"] == docker_parse.ContainerStats(mem_usage=None, mem_limit=None, cpu_pct=None)
    assert samples["c0ffee"] == docker_parse.ContainerStats(mem_usage=None, mem_limit=None, cpu_pct=None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("128B", 128),
        ("1.5KiB", 1536),
        ("50MiB", 50 * 1024**2),
        ("1.5GiB", int(1.5 * 1024**3)),
        ("2TiB", 2 * 1024**4),
        ("12kB", 12000),
        ("3MB", 3_000_000),
        ("7", 7),
        ("", None),
        (None, None),
        ("N/A", None),
        ("50 XB", None),
    ],
)
def test_parse_size(text: str | None, expected: int | None) -> None:
    """Размеры docker: SI/IEC/байты; отсутствие и мусор — ``None``."""
    assert docker_parse.parse_size(text) == expected


def test_parse_cpu_pct() -> None:
    """CPU: ``0.03%`` → 0.03; отсутствие/мусор — ``None``."""
    assert docker_parse.parse_cpu_pct("0.03%") == 0.03
    assert docker_parse.parse_cpu_pct("2.10%") == 2.1
    assert docker_parse.parse_cpu_pct("") is None
    assert docker_parse.parse_cpu_pct("N/A") is None


def test_parse_server_version() -> None:
    """``docker version --format json``: версия сервера; без ``Server`` — ``None``; мусор — ``ValueError``."""
    assert docker_parse.parse_server_version(_fixture(PROD_VERSION)) == "5.0.0"
    assert docker_parse.parse_server_version('{"Client": {"Version": "5.0.0"}, "Server": null}') is None
    assert docker_parse.parse_server_version('{"Server": {"Version": ""}}') is None
    with pytest.raises(ValueError):
        docker_parse.parse_server_version("Cannot connect to the Docker daemon")


def test_container_facts_uses_one_batch_invocation_per_command() -> None:
    """Сбор фактов: ровно 2 вызова docker (ps + один inspect по всем id), без stats (M4/T3.3)."""
    runner = _prod_runner()
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.SUCCESS
    facts = outcome.data
    assert facts is not None and len(facts) == 14
    assert [call[1] for call in runner.calls] == ["ps", "inspect"]
    assert runner.calls[0] == ["docker", "ps", "-a", "--format", "json"]
    inspect_argv = runner.calls[1]
    assert inspect_argv[:2] == ["docker", "inspect"]
    assert len(inspect_argv) == 2 + 14
    assert set(inspect_argv[2:]) == {fact.id[:12] for fact in facts}
    assert all(len(fact.id) == 64 for fact in facts)
    assert all(fact.mem_usage is None and fact.mem_limit is None for fact in facts)


def test_container_facts_reads_log_sizes_without_stats() -> None:
    """``container_facts`` не запрашивает stats; log_size — по LogPath, память — ``None`` до ``service_stats``."""
    runner = _prod_runner()
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner, log_size_of=lambda path: len(path)).container_facts(_ctx())
    facts = outcome.data
    assert facts is not None

    assert all(fact.mem_usage is None for fact in facts)
    assert all(fact.log_size is not None and fact.log_size > 0 for fact in facts)
    assert {fact.compose_project for fact in facts} == {
        "caddy",
        "master",
        "support",
        "urfu-forms",
        "course-archive-explorer",
        "imap-proxy",
    }


def test_container_facts_without_containers_is_empty_outcome() -> None:
    """Пустой ``docker ps`` → ``empty`` outcome и без лишних вызовов docker."""
    runner = FakeRunner({"ps": ""})
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.EMPTY
    assert outcome.data == []
    assert [call[1] for call in runner.calls] == ["ps"]


def test_service_stats_one_row_per_container_of_every_match() -> None:
    """Регрессия §11.6.3⁵: строка ресурсов на каждый контейнер сервиса (support = 6 строк), не на первый."""
    facts = _prod_facts()
    match = _support_match(facts)
    assert len(match.containers) == 6

    outcome = DockerAdapter(_DUMMY_CONFIG, runner=_prod_runner()).service_stats([match], _ctx())

    assert outcome.kind is OutcomeKind.SUCCESS
    rows = outcome.data
    assert rows is not None
    assert len(rows) == 6
    assert all(isinstance(row, ResourceRow) for row in rows)
    assert {row.service.name for row in rows} == {"support"}
    assert {row.container for row in rows} == {fact.name for fact in match.containers}
    assert len({row.container for row in rows}) == 6


def test_service_stats_merges_mem_cpu_log_and_leaves_disk_without_source() -> None:
    """Строки: память/CPU из свежего stats, логи из фактов; ``disk`` без источника — ``None`` (§5.8, §15.3)."""
    facts = _prod_facts(log_size_of=lambda path: 4096)
    match = _support_match(facts)
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=_prod_runner()).service_stats([match], _ctx())
    rows = outcome.data
    assert rows is not None
    by_name = {row.container: row for row in rows}

    assert by_name["support-zammad-web"].mem_usage == 512 * 1024**2
    assert by_name["support-zammad-web"].mem_limit == 2 * 1024**3
    assert by_name["support-zammad-web"].cpu_pct == 1.2
    assert by_name["support-zammad-web"].log_size == 4096
    assert all(row.disk is None for row in rows)


@pytest.mark.parametrize(
    ("error", "expected_kind"),
    [
        (FileNotFoundError(2, "No such file or directory", "docker"), FailureKind.UNKNOWN),
        (PermissionError(13, "Permission denied", "docker"), FailureKind.UNKNOWN),
        (subprocess.TimeoutExpired(["docker", "ps"], 10.0), FailureKind.TIMEOUT),
        (
            subprocess.CalledProcessError(1, ["docker", "ps"], stderr="Cannot connect to the Docker daemon"),
            FailureKind.UNKNOWN,
        ),
    ],
    ids=["missing-binary", "permission-denied", "timeout", "daemon-down"],
)
def test_container_facts_and_service_stats_unavailable_outcome(
    error: BaseException,
    expected_kind: FailureKind,
) -> None:
    """Недоступность docker → ``SourceOutcome.unavailable`` с причиной/failure_kind, без traceback (§11.2)."""
    adapter = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({}, error=error))
    match = ServiceMatch(
        service=ServiceRef(name="support", path=Path("services/public/support"), visibility=Visibility.PUBLIC),
        containers=[],
    )

    for outcome in (adapter.container_facts(_ctx()), adapter.service_stats([match], _ctx())):
        assert outcome.kind is OutcomeKind.UNAVAILABLE
        assert outcome.data is None
        assert outcome.reason
        assert outcome.failure_kind is expected_kind


@pytest.mark.parametrize(
    ("error", "expected_kind"),
    [
        (FileNotFoundError(2, "No such file or directory", "docker"), FailureKind.UNKNOWN),
        (PermissionError(13, "Permission denied", "docker"), FailureKind.UNKNOWN),
        (subprocess.TimeoutExpired(["docker", "version"], 10.0), FailureKind.TIMEOUT),
    ],
    ids=["missing-binary", "permission-denied", "timeout"],
)
def test_engine_info_never_raises_when_docker_unavailable(error: BaseException, expected_kind: FailureKind) -> None:
    """``engine_info()`` при недоступном docker — отчёт ``DependencyStatus(available=False)``, не исключение."""
    status = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({}, error=error)).engine_info()

    assert isinstance(status, DependencyStatus)
    assert status.name == "docker"
    assert status.available is False
    assert status.version is None
    assert status.note
    assert status.failure_kind is expected_kind


def test_permission_error_is_unavailable_with_permission_denied_reason() -> None:
    """T3.8: ``PermissionError`` на сокете/CLI → ``unavailable`` с ``permission denied``, без путей/секретов."""
    error = PermissionError(13, "Permission denied", "/var/run/docker.sock")
    adapter = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({}, error=error))
    match = ServiceMatch(
        service=ServiceRef(name="support", path=Path("services/public/support"), visibility=Visibility.PUBLIC),
        containers=[],
    )

    for outcome in (adapter.container_facts(_ctx()), adapter.service_stats([match], _ctx())):
        assert outcome.kind is OutcomeKind.UNAVAILABLE
        assert outcome.data is None
        assert outcome.failure_kind is FailureKind.UNKNOWN
        assert outcome.reason is not None
        assert "permission denied" in outcome.reason.lower()
        assert "/var/run/docker.sock" not in outcome.reason
        assert "PermissionError" not in outcome.reason


def test_container_facts_permission_error_on_inspect_is_unavailable() -> None:
    """T3.8: ``PermissionError`` на втором вызове (inspect) — тоже typed ``unavailable``."""
    error = PermissionError(13, "Permission denied", "docker")
    runner = FakeRunner({"ps": _fixture(PROD_PS)}, errors={"inspect": error})
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.reason is not None and "permission denied" in outcome.reason.lower()
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert [call[1] for call in runner.calls] == ["ps", "inspect"]


def test_service_stats_permission_error_keeps_partial_rows_m4() -> None:
    """T3.8 + M4: ``PermissionError`` в stats при непустых сопоставлениях → ``partial`` со строками."""
    match = _support_match(_prod_facts())
    error = PermissionError(13, "Permission denied", "docker")
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({}, error=error)).service_stats([match], _ctx())

    assert outcome.kind is OutcomeKind.PARTIAL
    assert outcome.reason is not None and "permission denied" in outcome.reason.lower()
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.failed_items
    assert outcome.failed_items[0].failure_kind is FailureKind.UNKNOWN
    assert outcome.failed_items[0].reason == outcome.reason
    rows = outcome.data
    assert rows is not None and len(rows) == len(match.containers) == 6
    assert all(row.mem_usage is None and row.cpu_pct is None for row in rows)


def test_engine_info_permission_error_note_contains_permission_denied() -> None:
    """T3.8: ``engine_info()`` при ``PermissionError`` → ``DependencyStatus(note='permission denied ...')``."""
    error = PermissionError(13, "Permission denied", "/var/run/docker.sock")
    status = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({}, error=error)).engine_info()

    assert isinstance(status, DependencyStatus)
    assert status.name == "docker"
    assert status.available is False
    assert status.version is None
    assert status.failure_kind is FailureKind.UNKNOWN
    assert status.note is not None
    assert "permission denied" in status.note.lower()
    assert "/var/run/docker.sock" not in status.note
    assert "PermissionError" not in status.note


def test_service_stats_failure_returns_partial_rows_with_none_fields() -> None:
    """M4: отказ stats сохраняет ps/inspect-факты; ``ResourceRow`` поля ``None``, outcome partial."""
    outputs = {"ps": _fixture(PROD_PS), "inspect": _fixture(PROD_INSPECT)}
    runner = FakeRunner(
        outputs,
        errors={"stats": subprocess.CalledProcessError(1, ["docker", "stats"], stderr="denied")},
    )
    adapter = DockerAdapter(_DUMMY_CONFIG, runner=runner)

    facts_outcome = adapter.container_facts(_ctx())
    assert facts_outcome.kind is OutcomeKind.SUCCESS
    facts = facts_outcome.data
    assert facts and len(facts) == 14

    match = _support_match(facts)
    outcome = adapter.service_stats([match], _ctx())

    assert outcome.kind is OutcomeKind.PARTIAL
    assert outcome.reason and "denied" in outcome.reason
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.failed_items and outcome.failed_items[0].failure_kind is FailureKind.UNKNOWN
    rows = outcome.data
    assert rows is not None and len(rows) == len(match.containers) == 6
    assert {row.container for row in rows} == {fact.name for fact in match.containers}
    for row in rows:
        assert row.service.name == "support"
        assert row.mem_usage is None
        assert row.mem_limit is None
        assert row.log_size is None
        assert row.cpu_pct is None
        assert row.disk is None


def test_engine_info_reports_server_version() -> None:
    """``engine_info()``: доступный движок → ``available=True`` с версией сервера."""
    status = DockerAdapter(_DUMMY_CONFIG, runner=_prod_runner()).engine_info()

    assert status == DependencyStatus(name="docker", available=True, version="5.0.0", note=None)


def test_engine_info_when_server_down() -> None:
    """``docker version`` без ``Server`` (демон мёртв) → ``available=False`` с причиной."""
    runner = FakeRunner({"version": '{"Client": {"Version": "5.0.0"}, "Server": null}'})
    status = DockerAdapter(_DUMMY_CONFIG, runner=runner).engine_info()

    assert status.available is False
    assert status.version is None
    assert status.note
    assert status.failure_kind is FailureKind.UNKNOWN


def test_corrupt_docker_output_is_unavailable_outcome() -> None:
    """Испорченный вывод docker → ``unavailable`` (не сырой ``ValueError``/traceback)."""
    adapter = DockerAdapter(_DUMMY_CONFIG, runner=FakeRunner({"ps": "oops"}))

    outcome = adapter.container_facts(_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.reason and "разобрать" in outcome.reason


class _FormatRunner:
    """FakeRunner по ключу «(подкоманда, ``--format``)» — сценарии legacy Docker CLI 20.10.

    CLI 20.10 на ``--format json`` печатает литерал ``json``. Для ``ps``
    fallback — быстрый ``docker ps -a -q`` (ключ ``("ps", "")``, без
    ``--format``): ``{{json .}}`` на стенде занимает 20–31 с. Для
    ``version`` остаётся универсальный ``--format '{{json .}}'``.
    """

    def __init__(
        self,
        outputs: Mapping[tuple[str, str], str],
        *,
        errors: Mapping[tuple[str, str], BaseException] | None = None,
    ) -> None:
        self._outputs = dict(outputs)
        self._errors = dict(errors or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        subcommand = argv[1] if len(argv) > 1 else ""
        fmt = argv[argv.index("--format") + 1] if "--format" in argv else ""
        key = (subcommand, fmt)
        if key in self._errors:
            raise self._errors[key]
        return subprocess.CompletedProcess(argv, 0, stdout=self._outputs.get(key, ""), stderr="")


#: Вывод Docker CLI 20.10 на ``--format json``: литерал вместо разбора.
_LEGACY_JSON_LITERAL = "json\n"


def _prod_ps_ids_text() -> str:
    """Строки ``docker ps -a -q`` для прод-среза (ID из JSONL-вывода ps)."""
    return "".join(f"{entry.id}\n" for entry in docker_parse.parse_ps(_fixture(PROD_PS)))


def test_container_facts_legacy_cli_falls_back_to_ps_q_ids() -> None:
    """Приёмка yoga: CLI 20.10 печатает ``json`` → быстрый ``ps -a -q`` → ``inspect`` по ID."""
    runner = _FormatRunner(
        {
            ("ps", "json"): _LEGACY_JSON_LITERAL,
            ("ps", ""): _prod_ps_ids_text(),
            ("inspect", ""): _fixture(PROD_INSPECT),
        }
    )
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.SUCCESS
    facts = outcome.data
    assert facts is not None and len(facts) == 14
    assert runner.calls[0] == ["docker", "ps", "-a", "--format", "json"]
    assert runner.calls[1] == ["docker", "ps", "-a", "-q"]
    assert [call[1] for call in runner.calls] == ["ps", "ps", "inspect"]
    assert set(runner.calls[2][2:]) == {entry.id for entry in docker_parse.parse_ps(_fixture(PROD_PS))}


def test_engine_info_legacy_cli_falls_back_to_universal_format() -> None:
    """``docker version`` на CLI 20.10 печатает ``json`` → fallback, версия сервера получена."""
    runner = _FormatRunner(
        {
            ("version", "json"): _LEGACY_JSON_LITERAL,
            ("version", "{{json .}}"): '{"Server": {"Version": "26.1.4"}}\n',
        }
    )
    status = DockerAdapter(_DUMMY_CONFIG, runner=runner).engine_info()

    assert status == DependencyStatus(name="docker", available=True, version="26.1.4", note=None)
    assert [call[-1] for call in runner.calls] == ["json", "{{json .}}"]


def test_container_facts_both_ps_outputs_invalid_is_typed_unavailable() -> None:
    """Primary и ``-q`` fallback невалидны → typed ``unavailable`` (не сырой ``ValueError``)."""
    runner = _FormatRunner({("ps", "json"): _LEGACY_JSON_LITERAL, ("ps", ""): "oops\n"})
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.reason and "разобрать" in outcome.reason
    assert runner.calls[0] == ["docker", "ps", "-a", "--format", "json"]
    assert runner.calls[1] == ["docker", "ps", "-a", "-q"]
    assert len(runner.calls) == 2


def test_engine_info_both_formats_invalid_is_report_not_exception() -> None:
    """``engine_info()`` при невалидном выводе обоих форматов — отчёт, не исключение."""
    runner = _FormatRunner(
        {
            ("version", "json"): _LEGACY_JSON_LITERAL,
            ("version", "{{json .}}"): _LEGACY_JSON_LITERAL,
        }
    )
    status = DockerAdapter(_DUMMY_CONFIG, runner=runner).engine_info()

    assert status.available is False
    assert status.version is None
    assert status.failure_kind is FailureKind.UNKNOWN
    assert status.note and "разобрать" in status.note


def test_container_facts_fallback_timeout_is_typed_unavailable() -> None:
    """Испорченный primary-вывод + timeout на ``-q`` fallback → typed ``unavailable(timeout)``."""
    runner = _FormatRunner(
        {("ps", "json"): _LEGACY_JSON_LITERAL},
        errors={("ps", ""): subprocess.TimeoutExpired(["docker", "ps"], 10.0)},
    )
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.failure_kind is FailureKind.TIMEOUT
    assert outcome.reason and "таймаут" in outcome.reason
    assert runner.calls[0] == ["docker", "ps", "-a", "--format", "json"]
    assert runner.calls[1] == ["docker", "ps", "-a", "-q"]
    assert len(runner.calls) == 2


def test_container_facts_primary_transport_error_is_not_retried() -> None:
    """Транспортный отказ primary ``ps`` не дублируется fallback-вызовом."""
    runner = _FormatRunner(
        {},
        errors={("ps", "json"): subprocess.TimeoutExpired(["docker", "ps"], 10.0)},
    )
    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.TIMEOUT
    assert runner.calls == [["docker", "ps", "-a", "--format", "json"]]


def test_container_facts_fallback_respects_context_budget() -> None:
    """Fallback уважает ``ctx``: нулевой остаток — ни одного вызова subprocess, typed timeout."""
    runner = _FormatRunner({("ps", "json"): _LEGACY_JSON_LITERAL, ("ps", ""): _prod_ps_ids_text()})

    expired = DockerAdapter(_DUMMY_CONFIG, runner=runner).container_facts(_expired_ctx())

    assert runner.calls == []
    assert expired.kind is OutcomeKind.UNAVAILABLE
    assert expired.failure_kind is FailureKind.TIMEOUT
    assert expired.reason == "deadline expired"


def test_service_stats_keeps_universal_format_call() -> None:
    """Регрессия: ``docker stats`` остаётся на ``{{json .}}`` — один вызов, без fallback-цикла."""
    match = _support_match(_prod_facts())
    runner = FakeRunner({"stats": _fixture(PROD_STATS)})

    outcome = DockerAdapter(_DUMMY_CONFIG, runner=runner).service_stats([match], _ctx())

    assert outcome.kind is OutcomeKind.SUCCESS
    assert runner.calls == [["docker", "stats", "--no-stream", "--format", "{{json .}}"]]


def test_zero_remaining_context_skips_docker_io() -> None:
    """Адаптер с нулевым остатком возвращает ``unavailable(timeout)`` без вызова subprocess."""
    runner = FakeRunner({"ps": _fixture(PROD_PS)})
    adapter = DockerAdapter(_DUMMY_CONFIG, runner=runner)
    match = ServiceMatch(
        service=ServiceRef(name="support", path=Path("services/public/support"), visibility=Visibility.PUBLIC),
        containers=[],
    )

    facts_outcome = adapter.container_facts(_expired_ctx())
    stats_outcome = adapter.service_stats([match], _expired_ctx())

    for outcome in (facts_outcome, stats_outcome):
        assert outcome.kind is OutcomeKind.UNAVAILABLE
        assert outcome.failure_kind is FailureKind.TIMEOUT
        assert outcome.reason == "deadline expired"
    assert runner.calls == []


def test_docker_parse_module_is_pure() -> None:
    """``core/docker_parse.py`` — чистый домен: без I/O/процессов/docker SDK (§14.7)."""
    path = Path(__file__).resolve().parents[1] / "apps_platform" / "core" / "docker_parse.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    forbidden = {"os", "subprocess", "socket", "pathlib", "typer", "rich", "click", "docker", "requests", "aiohttp"}
    assert roots.isdisjoint(forbidden), f"запрещённые импорты в docker_parse.py: {sorted(roots & forbidden)}"


# --- T6: HealthProber — прямая проба (Q6, §4.3) ---------------------------------------------
#
# Тесты используют только loopback-сокеты и подменяемые сетевые границы
# (конструктор ``ProbeAdapter``) — без реальной сети. Primary/fallback-цели
# строит use case (§4.6, T9); здесь проверяются правила §4.3 для одной цели.


def _t6_raiser(exc: BaseException) -> Callable[..., None]:
    """Подменяемая сетевая граница, всегда бросающая заданное исключение."""

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise exc

    return _raise


@contextmanager
def _t6_http_server(status: int):
    """Локальный HTTP-сервер на loopback, отвечающий заданным кодом."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _t6_tcp_listener():
    """Локальный TCP-листенер на loopback (успешный TCP-connect)."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        yield "127.0.0.1", listener.getsockname()[1]
    finally:
        listener.close()


@contextmanager
def _t6_hanging_http_server():
    """Принимает соединение, но не отвечает — проверка уважения таймаута."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    stop = threading.Event()
    held: list[socket.socket] = []

    def _serve() -> None:
        conn, _addr = listener.accept()
        held.append(conn)
        stop.wait(5.0)
        conn.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", listener.getsockname()[1]
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=5)


def _t6_closed_port() -> int:
    """Свободный loopback-порт: занять и сразу освободить (отказ соединения)."""
    probe_socket = socket.socket()
    probe_socket.bind(("127.0.0.1", 0))
    port = probe_socket.getsockname()[1]
    probe_socket.close()
    return port


def _t6_http_target(host: str, port: int, path: str | None = "/healthz") -> ProbeTarget:
    return ProbeTarget(host=host, port=port, kind=ProbeKind.HTTP, path=path)


def _t6_tcp_target(host: str, port: int) -> ProbeTarget:
    return ProbeTarget(host=host, port=port, kind=ProbeKind.TCP)


def test_t6_probe_http_2xx_is_ok() -> None:
    """HTTP 2xx → ``ok`` без причины; ``path`` без ведущего слэша нормализуется."""
    with _t6_http_server(200) as (host, port):
        ok = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port))
        assert ok.state is HealthState.OK
        assert ok.failure_kind is None
        assert ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port, path="healthz")).state is HealthState.OK


def test_t6_probe_http_5xx_is_failing() -> None:
    """HTTP не-2xx → ``failing`` с причиной-кодом (правило §4.3 п.4)."""
    with _t6_http_server(503) as (host, port):
        result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port))

    assert result.state is HealthState.FAILING
    assert result.reason == "HTTP 503"
    assert result.failure_kind is FailureKind.HTTP_NON_2XX


def test_t6_probe_http_refused_is_failing() -> None:
    """Отказ соединения (closed loopback-порт) → ``failing`` с причиной ``connection refused``."""
    result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target("127.0.0.1", _t6_closed_port()))

    assert result.state is HealthState.FAILING
    assert result.reason == "connection refused"
    assert result.failure_kind is FailureKind.TRANSPORT_UNREACHABLE


def test_t6_probe_http_timeout_is_failing_and_respects_budget() -> None:
    """Молчащий сервер: проба не зависает — ``failing``/``timeout`` в пределах бюджета."""
    adapter = ProbeAdapter(_DUMMY_CONFIG, timeout_s=0.2)
    with _t6_hanging_http_server() as (host, port):
        started = time.monotonic()
        result = adapter.probe(_t6_http_target(host, port))
        elapsed = time.monotonic() - started

    assert result.state is HealthState.FAILING
    assert result.reason == "timeout"
    assert result.failure_kind is FailureKind.TIMEOUT
    assert elapsed < 1.0


@pytest.mark.parametrize(
    ("exc", "expected_reason", "expected_kind"),
    [
        (ConnectionRefusedError(111, "Connection refused"), "connection refused", FailureKind.TRANSPORT_UNREACHABLE),
        (TimeoutError("timed out"), "timeout", FailureKind.TIMEOUT),
        (
            OSError(113, "No route to host"),
            "connection error: No route to host",
            FailureKind.TRANSPORT_UNREACHABLE,
        ),
    ],
    ids=["refused", "timeout", "unreachable"],
)
def test_t6_probe_http_transport_failures_map_to_failing(
    exc: BaseException, expected_reason: str, expected_kind: FailureKind
) -> None:
    """Отказ HTTP-транспорта → ``failing`` с причиной и ``failure_kind`` (код/отказ/timeout, §4.3 п.4)."""
    result = ProbeAdapter(_DUMMY_CONFIG, http_get=_t6_raiser(exc)).probe(_t6_http_target("172.20.0.2", 8080))

    assert result.state is HealthState.FAILING
    assert result.reason == expected_reason
    assert result.failure_kind is expected_kind


def test_t6_probe_http_without_endpoint_is_not_configured() -> None:
    """HTTP-цель без ``path`` (``health.endpoint`` не задан) → ``not_configured``, пробы нет."""
    adapter = ProbeAdapter(_DUMMY_CONFIG, http_get=_t6_raiser(AssertionError("транспорт не должен вызываться")))
    result = adapter.probe(_t6_http_target("127.0.0.1", 8080, path=None))

    assert result.state is HealthState.NOT_CONFIGURED
    assert result.reason == "health endpoint not configured"
    assert result.failure_kind is FailureKind.NOT_CONFIGURED


def test_t6_probe_tcp_success_is_not_applicable() -> None:
    """TCP-connect порт-сервиса прошёл → ``not_applicable`` (HTTP-роутинга нет, но порт жив)."""
    with _t6_tcp_listener() as (host, port):
        result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_tcp_target(host, port))

    assert result.state is HealthState.NOT_APPLICABLE
    assert result.reason is None
    assert result.failure_kind is None


def test_t6_probe_tcp_refused_is_failing() -> None:
    """TCP-connect к закрытому порту → ``failing`` (правило §4.3 п.5)."""
    result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_tcp_target("127.0.0.1", _t6_closed_port()))

    assert result.state is HealthState.FAILING
    assert result.reason == "connection refused"
    assert result.failure_kind is FailureKind.TRANSPORT_UNREACHABLE


@pytest.mark.parametrize(
    ("exc", "expected_reason", "expected_kind"),
    [
        (TimeoutError("timed out"), "timeout", FailureKind.TIMEOUT),
        (
            OSError(101, "Network is unreachable"),
            "connection error: Network is unreachable",
            FailureKind.TRANSPORT_UNREACHABLE,
        ),
    ],
    ids=["timeout", "unreachable"],
)
def test_t6_probe_tcp_transport_failures_map_to_failing(
    exc: BaseException, expected_reason: str, expected_kind: FailureKind
) -> None:
    """Отказ TCP-транспорта → ``failing`` с причиной и ``failure_kind`` (§4.3 п.5)."""
    result = ProbeAdapter(_DUMMY_CONFIG, tcp_connect=_t6_raiser(exc)).probe(_t6_tcp_target("172.20.0.2", 5432))

    assert result.state is HealthState.FAILING
    assert result.reason == expected_reason
    assert result.failure_kind is expected_kind


def test_t6_probe_unexpected_transport_error_is_unknown_with_reason() -> None:
    """Неожиданный сбой транспорта → ``unknown`` с причиной (unknown всегда с причиной, §5.2)."""
    result = ProbeAdapter(_DUMMY_CONFIG, http_get=_t6_raiser(ValueError("boom"))).probe(_t6_http_target("127.0.0.1", 1))

    assert result.state is HealthState.UNKNOWN
    assert result.reason == "probe error: ValueError"
    assert result.failure_kind is FailureKind.UNKNOWN


def test_t6_probe_zero_remaining_context_skips_io() -> None:
    """Истёкший ``ExecutionContext`` → ``failing``/``timeout`` без вызова сетевой границы."""
    called: list[object] = []

    def _raise(*args: object) -> None:
        called.append(args)
        raise AssertionError("I/O при нулевом остатке недопустимо")

    result = ProbeAdapter(_DUMMY_CONFIG, http_get=_raise).probe(
        _t6_http_target("172.20.0.2", 8080),
        _expired_ctx(),
    )

    assert called == []
    assert result.state is HealthState.FAILING
    assert result.failure_kind is FailureKind.TIMEOUT
    assert result.reason == "deadline expired"


def test_t6_probe_uses_remaining_context_as_timeout() -> None:
    """Эффективный timeout пробы — ``min(потолок, ctx.remaining())``."""
    adapter = ProbeAdapter(_DUMMY_CONFIG, timeout_s=5.0)
    exec_ctx = ExecutionContext(deadline=Deadline.after(0.15))
    with _t6_hanging_http_server() as (host, port):
        started = time.monotonic()
        result = adapter.probe(_t6_http_target(host, port), exec_ctx)
        elapsed = time.monotonic() - started

    assert result.state is HealthState.FAILING
    assert result.failure_kind is FailureKind.TIMEOUT
    assert elapsed < 1.5


def test_t6_probe_result_always_carries_provenance() -> None:
    """Любой результат несёт ``source=direct_probe``, timezone-aware ``observed_at`` и ``stale=false``."""
    with _t6_http_server(200) as (host, port):
        result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port))

    assert result.source is ObservationSource.DIRECT_PROBE
    assert result.stale is False
    assert result.observed_at.tzinfo is not None


def test_t6_fallback_to_loopback_published_port_when_primary_ip_unreachable() -> None:
    """Fallback-логика §4.6: недостижимый IP (primary) → ``failing``, затем published-цель → ``ok``.

    Выбор целей делает use case (T9); адаптер достоверно пробует каждую из них.
    """
    with _t6_http_server(200) as (host, port):
        primary = _t6_http_target("172.20.0.2", 8080)
        primary_result = ProbeAdapter(_DUMMY_CONFIG, http_get=_t6_raiser(OSError(113, "No route to host"))).probe(
            primary
        )
        fallback_result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port))

    assert host == "127.0.0.1"
    assert primary_result.state is HealthState.FAILING
    assert fallback_result.state is HealthState.OK


def test_t6_probe_is_read_only_and_carries_no_master_history() -> None:
    """Прямая проба не несёт историю Master (обогащение — T7): ``history`` всегда ``None``."""
    with _t6_http_server(200) as (host, port):
        result = ProbeAdapter(_DUMMY_CONFIG).probe(_t6_http_target(host, port))

    assert isinstance(result, HealthResult)
    assert result.history is None


# --- T7: MasterGateway (requests, деградация §11.2, заглушка §11.6.4) -------------------------

_T7_TOKEN = "t7-secret-token"


class T7FakeResponse:
    """Минимальный ответ ``requests`` для fake HTTP: status/headers/json."""

    def __init__(self, status_code: int = 200, payload: object = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class T7FakeHTTP:
    """Подмена ``requests.get``: суффикс пути → ответ; вызовы записываются, ретраи видны."""

    def __init__(self, routes: dict[str, T7FakeResponse] | None = None, *, error: BaseException | None = None) -> None:
        self.routes = routes or {}
        self.error = error
        self.calls: list[tuple[str, dict[str, object]]] = []

    def __call__(self, url: str, **kwargs: object) -> T7FakeResponse:
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        for suffix, response in self.routes.items():
            if url.endswith(suffix):
                return response
        return T7FakeResponse(404, {"detail": "not found"})


def _t7_config(*, token: str | None = _T7_TOKEN, url: str = "http://master.test:8001", ssl_verify: bool = True):
    """``AppConfig`` Master для тестов адаптера (токен — только поле, repr=False)."""
    from apps_platform.config import AppConfig

    return AppConfig(root=Path("/apps"), ops_config={}, master_url=url, ssl_verify=ssl_verify, api_token=token)


def _t7_adapter(
    routes: dict[str, T7FakeResponse] | None = None, *, error: BaseException | None = None, token=_T7_TOKEN
):
    """``MasterAdapter`` с fake HTTP-границей (без реальной сети)."""
    return MasterAdapter(_t7_config(token=token), http_get=T7FakeHTTP(routes, error=error))


def test_t7_info_reports_version_and_api_compatibility() -> None:
    """``info()``: доступный Master → версия/API-версия; major API 1 → ``compatible=True``."""
    from apps_platform.core.models import MasterInfo

    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok", "version": "1.4.2", "api_version": "1.3.0"})})
    info = MasterAdapter(_t7_config(), http_get=http).info()

    assert isinstance(info, MasterInfo)
    assert info.available is True
    assert info.version == "1.4.2"
    assert info.api_version == "1.3.0"
    assert info.compatible is True
    assert info.note is None
    assert info.http_status == 200
    assert info.failure_kind is None
    assert len(http.calls) == 1


@pytest.mark.parametrize(
    ("api_version", "compatible"),
    [("1.0.0", True), ("1", True), ("1.9.7", True), ("2.0.0", False), ("0.9.0", False)],
)
def test_t7_info_compatible_compares_api_major(api_version: str, compatible: bool) -> None:
    """``compatible`` — сравнение major ``api_version`` с поддерживаемой (§15 tech spec P2)."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"version": "9.9.9", "api_version": api_version})})
    info = MasterAdapter(_t7_config(), http_get=http).info()

    assert info.available is True
    assert info.compatible is compatible


def test_t7_info_without_api_version_is_unknown_not_invented() -> None:
    """Master не сообщает версии → честные ``None``, ``compatible=None``, без fake-данных."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok"})})
    info = MasterAdapter(_t7_config(), http_get=http).info()

    assert info.available is True
    assert info.version is None
    assert info.api_version is None
    assert info.compatible is None
    assert info.note


def test_t7_info_malformed_json_body_degrades_without_raising() -> None:
    """Не-JSON тело ``/healthz`` → ``available=True`` без версий (ничего не выдумываем)."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, None)})
    info = MasterAdapter(_t7_config(), http_get=http).info()

    assert info.available is True
    assert info.version is None
    assert info.api_version is None


@pytest.mark.parametrize(
    ("error", "expected_kind"),
    [
        (requests.ConnectionError("connection refused"), FailureKind.TRANSPORT_UNREACHABLE),
        (requests.Timeout("timed out"), FailureKind.TIMEOUT),
        (requests.exceptions.ConnectTimeout("connect timed out"), FailureKind.TIMEOUT),
    ],
    ids=["refused", "timeout", "connect-timeout"],
)
def test_t7_info_network_failure_typed_degradation(error: BaseException, expected_kind: FailureKind) -> None:
    """Сеть/DNS/таймаут → ``MasterInfo(available=False, note=…)`` + ``failure_kind``, без traceback/токена."""
    info = _t7_adapter(error=error).info()

    assert info.available is False
    assert info.note
    assert info.http_status is None
    assert info.failure_kind is expected_kind
    assert _T7_TOKEN not in info.note


def test_t7_info_http_error_is_degraded() -> None:
    """HTTP 5xx от Master → ``available=False`` с кодом в причине и ``http_status``/``failure_kind``."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(503, {"status": "fail"})})
    info = MasterAdapter(_t7_config(), http_get=http).info()

    assert info.available is False
    assert "503" in (info.note or "")
    assert info.http_status == 503
    assert info.failure_kind is FailureKind.HTTP_NON_2XX


def test_t7_info_expired_context_skips_http_and_reports_timeout() -> None:
    """Нулевой остаток ``ExecutionContext`` → ``info`` не делает HTTP-вызовов."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok"})})
    info = MasterAdapter(_t7_config(), http_get=http).info(_expired_ctx())

    assert http.calls == []
    assert info.available is False
    assert info.http_status is None
    assert info.failure_kind is FailureKind.TIMEOUT


def test_t7_info_makes_single_attempt_without_retries() -> None:
    """Ретраев нет: сетевой отказ на ``/healthz`` — ровно один вызов (спека T7)."""
    http = T7FakeHTTP(error=requests.ConnectionError("refused"))
    MasterAdapter(_t7_config(), http_get=http).info()

    assert len(http.calls) == 1


def test_t7_health_snapshot_404_is_unavailable_with_reason() -> None:
    """Роут обогащения отсутствует (404) → ``unavailable`` с reason «404», не ошибка команды."""
    http = T7FakeHTTP({"/api/health/snapshot": T7FakeResponse(404, {"detail": "not found"})})

    outcome = MasterAdapter(_t7_config(), http_get=http).health_snapshot()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.reason and "404" in outcome.reason
    assert outcome.failure_kind is FailureKind.HTTP_NON_2XX


@pytest.mark.parametrize("status", [500, 401, 403])
def test_t7_health_snapshot_error_status_is_unavailable(status: int) -> None:
    """Прочие HTTP-ошибки обогащения → ``unavailable`` с кодом и ``http_non_2xx``."""
    http = T7FakeHTTP({"/api/health/snapshot": T7FakeResponse(status, {"detail": "err"})})

    outcome = MasterAdapter(_t7_config(), http_get=http).health_snapshot()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.reason and str(status) in outcome.reason
    assert outcome.failure_kind is FailureKind.HTTP_NON_2XX


def test_t7_health_snapshot_parses_enrichment() -> None:
    """Успешный снапшот: state/history/observed_at/probe_match → ``SourceOutcome.success``."""
    from apps_platform.core.models import HealthSnapshot, HealthState

    payload = {
        "state": "failing",
        "history": "падает 12 мин",
        "observed_at": "2026-10-07T12:00:00Z",
        "probe_match": False,
    }
    http = T7FakeHTTP({"/api/health/snapshot": T7FakeResponse(200, payload)})
    outcome = MasterAdapter(_t7_config(), http_get=http).health_snapshot()

    assert outcome.kind is OutcomeKind.SUCCESS
    snapshot = outcome.data
    assert isinstance(snapshot, HealthSnapshot)
    assert snapshot.state is HealthState.FAILING
    assert snapshot.history == "падает 12 мин"
    assert snapshot.observed_at == datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    assert snapshot.probe_match is False


def test_t7_health_snapshot_empty_payload_is_empty_outcome() -> None:
    """Пустой объект без известных полей → ``empty`` (истории без источника нет, §5.8)."""
    http = T7FakeHTTP({"/api/health/snapshot": T7FakeResponse(200, {})})

    outcome = MasterAdapter(_t7_config(), http_get=http).health_snapshot()

    assert outcome.kind is OutcomeKind.EMPTY
    assert outcome.data is None
    assert outcome.reason


@pytest.mark.parametrize(
    ("error", "expected_kind"),
    [
        (requests.ConnectionError("refused"), FailureKind.TRANSPORT_UNREACHABLE),
        (requests.Timeout("timed out"), FailureKind.TIMEOUT),
    ],
    ids=["transport", "timeout"],
)
def test_t7_health_snapshot_network_failure_is_unavailable(error: BaseException, expected_kind: FailureKind) -> None:
    """Сетевая ошибка обогащения → ``unavailable`` с transport/timeout failure_kind."""
    adapter = _t7_adapter(error=error)

    outcome = adapter.health_snapshot()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.reason
    assert outcome.failure_kind is expected_kind


def test_t7_health_snapshot_expired_context_skips_http() -> None:
    """Нулевой остаток ``ExecutionContext`` → ``unavailable(timeout)`` без HTTP-вызовов."""
    http = T7FakeHTTP({"/api/health/snapshot": T7FakeResponse(200, {"history": "x"})})

    outcome = MasterAdapter(_t7_config(), http_get=http).health_snapshot(_expired_ctx())

    assert http.calls == []
    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.TIMEOUT
    assert outcome.reason == "Master недоступен: deadline expired."


def test_t7_last_backups_picks_latest_snapshot_per_service() -> None:
    """``last_backups()``: последний снапшот на сервис, где он есть; возраст/размер разобраны."""
    from apps_platform.core.models import BackupRow

    routes = {
        "/api/services": T7FakeResponse(
            200,
            [
                {"name": "support", "visibility": "public", "version": "1.0", "status": "running"},
                {"name": "imap-proxy", "visibility": "internal", "version": "1.0", "status": "running"},
            ],
        ),
        "/api/backups/support": T7FakeResponse(
            200,
            [
                {
                    "snapshot_id": "k-old",
                    "service_name": "support",
                    "created_at": "2026-10-01T00:00:00Z",
                    "size_bytes": 10,
                },
                {
                    "snapshot_id": "k-new",
                    "service_name": "support",
                    "created_at": "2026-10-06T00:00:00Z",
                    "size_bytes": 20,
                },
            ],
        ),
        "/api/backups/imap-proxy": T7FakeResponse(200, []),
    }
    outcome = MasterAdapter(_t7_config(), http_get=T7FakeHTTP(routes)).last_backups()

    assert outcome.kind is OutcomeKind.SUCCESS
    rows = outcome.data
    assert rows is not None
    assert [row.service.name for row in rows] == ["support"]
    row = rows[0]
    assert isinstance(row, BackupRow)
    assert row.snapshot_id == "k-new"
    assert row.size == 20
    assert row.created_at == datetime(2026, 10, 6, tzinfo=UTC)
    assert row.age_s is not None and row.age_s >= 0
    assert row.service.visibility is Visibility.PUBLIC


def test_t7_last_backups_unavailable_is_unavailable_outcome() -> None:
    """Недоступный Master → ``unavailable`` (секция backups станет unavailable у use case)."""
    adapter = _t7_adapter(error=requests.ConnectionError("refused"))

    outcome = adapter.last_backups()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.reason
    assert outcome.failure_kind is FailureKind.TRANSPORT_UNREACHABLE


def test_t7_last_backups_per_service_failure_is_partial_with_failed_items() -> None:
    """Отказ по одному сервису (404) → ``partial`` с ``failed_items`` и успешными ``data`` (X10)."""
    routes = {
        "/api/services": T7FakeResponse(
            200,
            [
                {"name": "good", "visibility": "public", "version": "1.0", "status": "running"},
                {"name": "gone", "visibility": "public", "version": "1.0", "status": "running"},
            ],
        ),
        "/api/backups/good": T7FakeResponse(
            200,
            [{"snapshot_id": "k1", "service_name": "good", "created_at": "2026-10-06T00:00:00Z", "size_bytes": 5}],
        ),
    }
    outcome = MasterAdapter(_t7_config(), http_get=T7FakeHTTP(routes)).last_backups()

    assert outcome.kind is OutcomeKind.PARTIAL
    assert outcome.data is not None
    assert [row.service.name for row in outcome.data] == ["good"]
    assert outcome.failed_items == (
        FailedItem(item_id="gone", reason="HTTP 404", failure_kind=FailureKind.HTTP_NON_2XX),
    )
    assert outcome.failure_kind is FailureKind.HTTP_NON_2XX
    assert outcome.reason and "gone" in outcome.reason


def test_t7_last_backups_unparseable_services_is_unavailable() -> None:
    """Ответ ``/api/services`` не список → ``unavailable`` (испорченный ответ не маскируется)."""
    http = T7FakeHTTP({"/api/services": T7FakeResponse(200, {"detail": "nope"})})

    outcome = MasterAdapter(_t7_config(), http_get=http).last_backups()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.failure_kind is FailureKind.UNKNOWN


def test_t7_last_backups_empty_services_list_is_empty_outcome() -> None:
    """Пустой список сервисов → успешный ``empty`` (не unavailable)."""
    http = T7FakeHTTP({"/api/services": T7FakeResponse(200, [])})

    outcome = MasterAdapter(_t7_config(), http_get=http).last_backups()

    assert outcome.kind is OutcomeKind.EMPTY
    assert outcome.data == []


def test_t7_last_backups_expired_context_skips_http() -> None:
    """Нулевой остаток ``ExecutionContext`` → ``unavailable(timeout)`` без HTTP-вызовов."""
    http = T7FakeHTTP({"/api/services": T7FakeResponse(200, [])})

    outcome = MasterAdapter(_t7_config(), http_get=http).last_backups(_expired_ctx())

    assert http.calls == []
    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.TIMEOUT


def test_t7_last_backups_context_expiry_between_services_is_partial() -> None:
    """Истечение бюджета в per-service цикле прекращает новые запросы (partial с данными)."""
    exec_ctx = ExecutionContext(deadline=Deadline.after(5.0))

    class _CancelAfterServices(T7FakeHTTP):
        def __call__(self, url: str, **kwargs: object) -> T7FakeResponse:
            response = super().__call__(url, **kwargs)
            if url.endswith("/api/services"):
                exec_ctx.cancel_event.set()
            return response

    routes = {
        "/api/services": T7FakeResponse(
            200,
            [
                {"name": "one", "visibility": "public", "version": "1.0", "status": "running"},
                {"name": "two", "visibility": "public", "version": "1.0", "status": "running"},
            ],
        ),
    }
    http = _CancelAfterServices(routes)
    outcome = MasterAdapter(_t7_config(), http_get=http).last_backups(exec_ctx)

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.TIMEOUT
    assert all(not url.endswith("/api/backups/one") for url, _ in http.calls)


def test_t7_token_is_sent_but_never_leaks() -> None:
    """Токен уходит только в ``Authorization``; в repr/note/выводах его нет (§16)."""
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok"})})
    adapter = MasterAdapter(_t7_config(token="t7-secret-token"), http_get=http)
    info = adapter.info()

    _url, kwargs = http.calls[0]
    headers = kwargs["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer t7-secret-token"
    assert "t7-secret-token" not in repr(info)


def test_t7_token_absent_from_config_repr() -> None:
    """``AppConfig.api_token`` не попадает в repr (§16)."""
    assert "t7-secret-token" not in repr(_t7_config(token="t7-secret-token"))


def test_t7_request_uses_timeout_and_tls_policy() -> None:
    """Бюджет времени и TLS-политика из ``AppConfig`` передаются в каждый запрос."""
    from apps_platform.sources import master as master_source

    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok"})})
    MasterAdapter(_t7_config(ssl_verify=False), http_get=http).info()

    _url, kwargs = http.calls[0]
    assert kwargs["timeout"] == master_source.MASTER_TIMEOUT
    assert kwargs["verify"] is False


def _warning_http_get() -> Callable[..., T7FakeResponse]:
    """Fake ``requests.get``, эмулирующий urllib3 ``InsecureRequestWarning``."""
    import warnings as _warnings

    from urllib3.exceptions import InsecureRequestWarning

    def _get(url: str, **kwargs: object) -> T7FakeResponse:
        _warnings.warn(InsecureRequestWarning("unverified HTTPS request"), stacklevel=2)
        return T7FakeResponse(200, {"status": "ok"})

    return _get


def test_t7_insecure_warning_suppressed_when_ssl_verify_off() -> None:
    """``PLATFORM_SSL_VERIFY=false``: urllib3 warning не печатается наружу."""
    import warnings

    adapter = MasterAdapter(_t7_config(ssl_verify=False), http_get=_warning_http_get())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        info = adapter.info()

    assert info.available is True


def test_t7_insecure_warning_not_suppressed_when_ssl_verify_on() -> None:
    """При включённой проверке warning не скрывается (только узкое подавление)."""
    import warnings

    from urllib3.exceptions import InsecureRequestWarning

    adapter = MasterAdapter(_t7_config(ssl_verify=True), http_get=_warning_http_get())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        info = adapter.info()

    assert info.available is True
    assert any(issubclass(item.category, InsecureRequestWarning) for item in caught)


def test_t7_default_http_getter_is_requests_get(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без инъекции адаптер ходит через ``requests.get`` (fake-monkeypatch, без сети)."""
    from apps_platform.sources import master as master_source

    captured: list[str] = []

    def _fake_get(url: str, **_kwargs: object) -> T7FakeResponse:
        captured.append(url)
        return T7FakeResponse(200, {"status": "ok"})

    monkeypatch.setattr(master_source.requests, "get", _fake_get)
    info = MasterAdapter(_t7_config()).info()

    assert info.available is True
    assert captured == ["http://master.test:8001/healthz"]


def test_t7_master_module_avoids_v1_and_aiohttp() -> None:
    """``sources/master.py`` не импортирует ``api_client``/``aiohttp``/``legacy_cli`` (T7)."""
    path = Path(__file__).resolve().parents[1] / "apps_platform" / "sources" / "master.py"
    roots, modules, from_apps_platform, print_calls = _import_facts(path)

    assert "requests" in roots
    assert "aiohttp" not in roots
    assert "api_client" not in modules
    assert "apps_platform.api_client" not in modules
    assert "apps_platform.legacy_cli" not in modules
    assert "legacy_cli" not in from_apps_platform
    assert not print_calls


def test_t7_master_adapter_uses_config_from_constructor() -> None:
    """``MasterAdapter`` использует ``AppConfig`` из конструктора (без lazy-resolver)."""
    config = _t7_config()
    http = T7FakeHTTP({"/healthz": T7FakeResponse(200, {"status": "ok", "version": "1.0.0"})})
    adapter = MasterAdapter(config, http_get=http)

    info = adapter.info()
    assert info.available is True
    assert info.version == "1.0.0"
    assert http.calls[0][0] == "http://master.test:8001/healthz"


# --- T5: CaddyReader — маршруты conf.d (core/caddy_parse + sources/caddy) --------------------

#: Фикстуры прод-среза conf.d (шаблоны master + мусор регрессии §11.6.3²).
_T5_CADDY_CONF_D = Path(__file__).resolve().parent / "fixtures" / "caddy-conf.d"

#: Мини-конфиг сайта для адаптерных тестов.
_T5_API_SITE = "api.example.test {\n    reverse_proxy http://api-web:8000\n}\n"


def _t5_fixture(name: str) -> str:
    return (_T5_CADDY_CONF_D / name).read_text(encoding="utf-8")


def _t5_parse(text: str) -> list:
    """Чистый парсер T5 (импорт в функции — общий import-блок не меняем: параллельные T10/T11)."""
    from apps_platform.core import caddy_parse

    return caddy_parse.parse_caddy_text(text)


def _t5_keys(routes: list) -> set[tuple[str, str, str]]:
    return {(route.domain, route.path, route.upstream) for route in routes}


def test_t5_parse_domain_site_extracts_domain_and_upstream() -> None:
    """Site-блок прод-шаблона domain: домен + upstream, path у корня пустой (§5.1)."""
    routes = _t5_parse(_t5_fixture("support.caddy"))

    assert _t5_keys(routes) == {("support.example.test", "", "support-zammad-web:80")}


def test_t5_parse_named_matchers_resolve_handle_paths() -> None:
    """``handle @matcher`` берёт путь из ``path``-директивы матчера (subfolder-шаблон master)."""
    routes = _t5_parse(_t5_fixture("_subfolder_apps.example.test.caddy"))

    assert _t5_keys(routes) == {
        ("apps.example.test", "", ""),
        ("apps.example.test", "/course-archive-explorer/*", "course-archive-explorer-frontend-1:8080"),
        ("apps.example.test", "/admin/*", "platform-master:8001"),
    }


def test_t5_parse_literal_handle_path_v1_parity() -> None:
    """``handle /api/*`` — путь как есть (паритет с v1 ``parse_caddy_config``)."""
    routes = _t5_parse("example.com {\n    handle /api/* {\n        reverse_proxy http://localhost:8000\n    }\n}\n")

    assert ("example.com", "/api/*", "localhost:8000") in _t5_keys(routes)


def test_t5_parse_upstream_strips_http_prefix_only() -> None:
    """Upstream перенесён из v1: ``http://``-префикс отбрасывается, ``host:port`` без схемы — как есть."""
    routes = _t5_parse(
        "api.example.com {\n    reverse_proxy http://backend-service:8080\n}\n"
        "tcp.example.com {\n    reverse_proxy host.docker.internal:9000\n}\n"
    )

    keys = _t5_keys(routes)
    assert ("api.example.com", "", "backend-service:8080") in keys
    assert ("tcp.example.com", "", "host.docker.internal:9000") in keys


def test_t5_parse_junk_lines_and_blocks_never_become_routes() -> None:
    """Мусор §11.6.3² (``https://tls``, ``https://@sentry`` и блоки ``tls {``/``@sentry {``) — не маршруты."""
    text = (
        "https://tls\n"
        "https://@sentry\n"
        "https://apps.openedu.urfu.ru@sentry\n"
        "tls {\n    protocols tls1.2 tls1.3\n}\n"
        "@sentry {\n    path /sentry/*\n}\n"
        "route {\n    uri /api/*\n}\n"
        "example.test {\n    reverse_proxy http://localhost:8000\n}\n"
    )
    routes = _t5_parse(text)

    assert _t5_keys(routes) == {("example.test", "", "localhost:8000")}
    for domain, path, _upstream in _t5_keys(routes):
        assert "://" not in domain and "@" not in domain, domain
        assert "@" not in path, path


def test_t5_parse_sentry_fixture_has_no_url_junk() -> None:
    """Прод-мусор sentry: ``handle @sentry`` получает путь ``/sentry/*``, а не ``@sentry`` (URL-мусор ²)."""
    routes = _t5_parse(_t5_fixture("sentry.caddy"))

    assert _t5_keys(routes) == {
        ("apps.example.test", "", ""),
        ("apps.example.test", "/sentry/*", "sentry-web:9000"),
    }
    assert all(not route.path.startswith("@") for route in routes)
    assert all("://" not in route.domain for route in routes)


def test_t5_parse_unresolvable_handle_matcher_does_not_invent_path() -> None:
    """``handle @ghost`` без matcher-блока: путь не выдумывается (не ``@ghost``), upstream — корню сайта."""
    routes = _t5_parse("example.test {\n    handle @ghost {\n        reverse_proxy http://ghost:9000\n    }\n}\n")

    assert _t5_keys(routes) == {("example.test", "", "ghost:9000")}


def test_t5_parse_anonymous_handle_binds_upstream_to_site() -> None:
    """Анонимный ``handle {`` маршрут не создаёт (как в v1) — ``reverse_proxy`` достаётся корню сайта."""
    routes = _t5_parse("example.test {\n    handle {\n        reverse_proxy http://fallback:80\n    }\n}\n")

    assert _t5_keys(routes) == {("example.test", "", "fallback:80")}


def test_t5_parse_duplicate_domains_preserved_for_t8() -> None:
    """Дубли домена не схлопываются: их видит ``caddy/duplicate-domain`` (T8), парсер только честен."""
    routes = _t5_parse(
        "example.test {\n    reverse_proxy http://one:80\n}\nexample.test {\n    reverse_proxy http://two:80\n}\n"
    )

    assert [route.upstream for route in routes] == ["one:80", "two:80"]
    assert len(routes) == 2


def test_t5_parse_port_site_address() -> None:
    """Порт-сайт ``:443 {`` (шаблон port) — маршрут с меткой ``:443``, не мусор и не домен."""
    routes = _t5_parse(_t5_fixture("caddy_port.caddy"))

    assert _t5_keys(routes) == {(":443", "", "caddy:80")}


def test_t5_parse_orphan_route_keeps_empty_upstream() -> None:
    """Site без ``reverse_proxy`` — маршрут с пустым upstream (вход ``caddy/orphan-route``, T8)."""
    routes = _t5_parse('example.test {\n    respond "hello" 200\n}\n')

    assert _t5_keys(routes) == {("example.test", "", "")}


def test_t5_parse_returns_frozen_routes_without_source_file() -> None:
    """Чистый парсер отдаёт frozen ``CaddyRoute`` c ``source_file=None`` (заполняет адаптер)."""
    from apps_platform.core.models import CaddyRoute

    routes = _t5_parse("example.test {\n    reverse_proxy http://web:80\n}\n")

    assert routes and all(isinstance(route, CaddyRoute) for route in routes)
    assert all(route.source_file is None for route in routes)


def test_t5_caddy_parse_module_is_pure() -> None:
    """``core/caddy_parse.py`` — чистый домен: без I/O/процессов/внешних библиотек (§14.7)."""
    path = Path(__file__).resolve().parents[1] / "apps_platform" / "core" / "caddy_parse.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    calls: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.add(node.func.id)
    forbidden = {"os", "subprocess", "socket", "pathlib", "typer", "rich", "click", "docker", "requests", "aiohttp"}
    assert roots.isdisjoint(forbidden), f"запрещённые импорты в caddy_parse.py: {sorted(roots & forbidden)}"
    io_calls = {"print", "open"} & calls
    assert not io_calls, f"запрещённые вызовы (I/O/вывод) в caddy_parse.py: {sorted(io_calls)}"


def test_t5_routes_reads_prod_slice_conf_d() -> None:
    """Адаптер читает прод-срез conf.d: ``SourceOutcome.success`` с маршрутами (§5.1)."""
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=_T5_CADDY_CONF_D).routes(_ctx())

    assert outcome.kind is OutcomeKind.SUCCESS
    routes = outcome.data
    assert routes is not None
    assert _t5_keys(routes) == {
        ("apps.example.test", "", ""),
        ("apps.example.test", "/course-archive-explorer/*", "course-archive-explorer-frontend-1:8080"),
        ("apps.example.test", "/admin/*", "platform-master:8001"),
        (":443", "", "caddy:80"),
        ("apps.example.test", "/sentry/*", "sentry-web:9000"),
        ("support.example.test", "", "support-zammad-web:80"),
        ("urfu-forms.apps.example.test", "", "urfu_forms_backend:8000"),
    }
    assert len(routes) == 8


def test_t5_routes_set_source_file_and_keep_cross_file_duplicates() -> None:
    """У каждого маршрута ``source_file`` — его ``.caddy``-файл; дубли между файлами сохраняются (T8)."""
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=_T5_CADDY_CONF_D).routes()
    routes = outcome.data
    assert routes is not None

    assert [route.source_file.name for route in routes] == [
        "_subfolder_apps.example.test.caddy",
        "_subfolder_apps.example.test.caddy",
        "_subfolder_apps.example.test.caddy",
        "caddy_port.caddy",
        "sentry.caddy",
        "sentry.caddy",
        "support.caddy",
        "urfu-forms.caddy",
    ]
    roots = [route for route in routes if (route.domain, route.path) == ("apps.example.test", "")]
    assert len(roots) == 2
    assert {route.source_file.name for route in roots} == {"_subfolder_apps.example.test.caddy", "sentry.caddy"}


def test_t5_routes_missing_conf_d_is_unavailable() -> None:
    """H8/X13: отсутствующий conf.d → ``unavailable`` (failure_kind=unknown, reason с путём)."""
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=Path("нет-такого-каталога")).routes()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.data is None
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.reason and "conf.d" in outcome.reason


def test_t5_routes_empty_existing_conf_d_is_empty(tmp_path: Path) -> None:
    """X13: существующий пустой conf.d → ``empty`` (успешный пустой результат)."""
    conf_d = tmp_path / "conf.d"
    conf_d.mkdir()
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=conf_d).routes()

    assert outcome.kind is OutcomeKind.EMPTY
    assert outcome.data == []


def test_t5_routes_unreadable_conf_d_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Нечитаемый срок conf.d (OSError на glob) → ``unavailable`` (unknown)."""
    conf_d = tmp_path / "conf.d"
    conf_d.mkdir()

    def _fake_glob(self: Path, pattern: str) -> object:
        if self == conf_d:
            raise PermissionError("нет доступа")
        raise AssertionError("неожиданный glob")

    monkeypatch.setattr(Path, "glob", _fake_glob)
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=conf_d).routes()

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.UNKNOWN
    assert outcome.reason and "conf.d" in outcome.reason


def test_t5_routes_zero_remaining_context_skips_fs_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Нулевой остаток ``ExecutionContext`` → ``unavailable(timeout)`` без чтения conf.d."""
    conf_d = tmp_path / "conf.d"
    conf_d.mkdir()
    (conf_d / "api.caddy").write_text(_T5_API_SITE, encoding="utf-8")

    def _forbidden_read(self: Path, *args: object, **kwargs: object) -> str:
        raise AssertionError("I/O при нулевом остатке недопустимо")

    monkeypatch.setattr(Path, "read_text", _forbidden_read)
    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=conf_d).routes(_expired_ctx())

    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.TIMEOUT
    assert outcome.reason == "deadline expired"


def test_t5_routes_resolves_conf_d_from_app_config(tmp_path: Path) -> None:
    """Каталог резолвится в ``AppConfig.caddy_conf_d``: ``<root>/<core_path>/caddy/conf.d``."""
    conf_d = tmp_path / "_core" / "caddy" / "conf.d"
    conf_d.mkdir(parents=True)
    (conf_d / "api.caddy").write_text(_T5_API_SITE, encoding="utf-8")

    config = make_app_config(root=tmp_path, ops_config={"core_path": "_core"}, user_prefs=UserPrefs())
    adapter = CaddyAdapter(config)

    assert config.caddy_conf_d == conf_d
    outcome = adapter.routes()
    assert outcome.data is not None
    assert _t5_keys(outcome.data) == {("api.example.test", "", "api-web:8000")}


def test_t5_routes_respects_core_path_override(tmp_path: Path) -> None:
    """``core_path`` из ops-конфига переносит ``AppConfig.caddy_conf_d`` (не только ``_core``)."""
    conf_d = tmp_path / "corex" / "caddy" / "conf.d"
    conf_d.mkdir(parents=True)
    (conf_d / "api.caddy").write_text(_T5_API_SITE, encoding="utf-8")

    config = make_app_config(root=tmp_path, ops_config={"core_path": "corex"}, user_prefs=UserPrefs())
    adapter = CaddyAdapter(config)

    assert config.caddy_conf_d == conf_d
    outcome = adapter.routes()
    assert outcome.data is not None
    assert _t5_keys(outcome.data) == {("api.example.test", "", "api-web:8000")}


def test_t5_routes_missing_config_path_in_appconfig_is_unavailable(tmp_path: Path) -> None:
    """Отсутствующий ``caddy_conf_d`` из ``AppConfig`` → ``unavailable``, не traceback (матрица §11.2)."""
    outcome = CaddyAdapter(_config(tmp_path)).routes()
    assert outcome.kind is OutcomeKind.UNAVAILABLE
    assert outcome.failure_kind is FailureKind.UNKNOWN


def test_t5_routes_unreadable_file_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    """H8: нечитаемый отдельный файл при читаемом каталоге → ``partial`` с ``failed_items``."""
    real_read_text = Path.read_text

    def _fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "sentry.caddy":
            raise OSError("битый файл")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fake_read_text)

    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=_T5_CADDY_CONF_D).routes()
    assert outcome.kind is OutcomeKind.PARTIAL
    assert outcome.data is not None
    names = {route.source_file.name for route in outcome.data}
    assert "sentry.caddy" not in names
    assert "support.caddy" in names
    assert [item.item_id for item in outcome.failed_items] == ["sentry.caddy"]
    assert outcome.reason and "sentry.caddy" in outcome.reason


def test_t5_routes_ignores_non_caddy_and_inc_files(tmp_path: Path) -> None:
    """Читаются только ``*.caddy``: ``.caddy.inc`` (ручные include) и посторонние файлы — нет."""
    conf_d = tmp_path / "conf.d"
    conf_d.mkdir()
    (conf_d / "site.caddy").write_text("site.example.test {\n    reverse_proxy http://web:80\n}\n", encoding="utf-8")
    (conf_d / "manual.caddy.inc").write_text("inc.example.test {\n}\n", encoding="utf-8")
    (conf_d / "notes.txt").write_text("мусор\n", encoding="utf-8")

    outcome = CaddyAdapter(_DUMMY_CONFIG, conf_d=conf_d).routes()

    assert outcome.data is not None
    assert _t5_keys(outcome.data) == {("site.example.test", "", "web:80")}


# --- T3.2/M7: канонический routing, env-placeholder, synthetic/origin ---------------


def test_parse_manifest_accepts_canonical_auto_subdomain_and_legacy(tmp_path: Path) -> None:
    """H7: CLI принимает type: auto_subdomain и legacy-форму; canonical — type auto_subdomain."""
    canonical = parse_manifest(
        {
            "name": "auto-svc",
            "visibility": "public",
            "routing": [{"type": "auto_subdomain", "base_domain": "apps.example.test", "container_name": "auto-web"}],
        }
    )
    assert canonical.routing[0].type is Routing.AUTO_SUBDOMAIN
    assert canonical.routing[0].base_domain == "apps.example.test"

    legacy = parse_manifest(
        {
            "name": "auto-svc",
            "visibility": "public",
            "routing": [{"auto_subdomain": True, "auto_subdomain_base": "legacy.example.test"}],
        }
    )
    assert legacy.routing[0].type is Routing.AUTO_SUBDOMAIN
    assert legacy.routing[0].base_domain == "legacy.example.test"


def test_parse_manifest_unknown_type_with_legacy_flag_not_fatal(caplog) -> None:
    """M2: type: future + auto_subdomain: true → warning+skip, манифест живёт."""
    manifest = parse_manifest(
        {
            "name": "future-svc",
            "visibility": "public",
            "routing": [
                {"type": "domain", "domain": "f.example.test", "container_name": "f-web"},
                {"type": "future", "auto_subdomain": True, "base_domain": "apps.example.test"},
            ],
        }
    )
    assert [entry.type for entry in manifest.routing] == [Routing.DOMAIN]
    assert any(diag.code == "manifest/unknown-route-type" for diag in manifest.diagnostics)


def test_manifest_issues_distinguish_no_access_and_not_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """M7: no-access и not-mapping различаются detail при сохранении кода invalid-yaml."""
    _write_service(tmp_path, "services/public/not-mapping", "- just\n- a list\n")
    _write_service(tmp_path, "services/public/no-access", "name: no-access\nvisibility: public\n")
    real_read_text = Path.read_text

    def _fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.parent.name == "no-access":
            raise PermissionError("нет доступа")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fake_read_text)
    discovery = FilesystemDiscovery(_config(tmp_path))
    issues = {issue.ref.name: issue for issue in discovery.manifest_issues()}

    assert issues["not-mapping"].code == ISSUE_INVALID_YAML
    assert "not-mapping" in issues["not-mapping"].detail
    assert issues["no-access"].code == ISSUE_INVALID_YAML
    assert "no-access" in issues["no-access"].detail


def test_env_placeholder_resolution_and_unresolved_hidden(tmp_path: Path) -> None:
    """M7: ${VAR}/${VAR:-default} разрешается через env; неразрешённый → URL None + finding."""
    _write_service(
        tmp_path,
        "services/public/envok",
        "name: envok\nvisibility: public\nrouting:\n  - type: domain\n    domain: ${PUB_HOST}\n"
        "    container_name: envok-web\n",
    )
    _write_service(
        tmp_path,
        "services/public/envdefault",
        "name: envdefault\nvisibility: public\nrouting:\n  - type: domain\n"
        "    domain: ${MISSING_HOST:-fallback.example.test}\n    container_name: envdefault-web\n",
    )
    _write_service(
        tmp_path,
        "services/public/envbad",
        "name: envbad\nvisibility: public\nrouting:\n  - type: domain\n    domain: ${UNSET_HOST}\n"
        "    container_name: envbad-web\n",
    )
    config = _config(tmp_path)
    discovery = FilesystemDiscovery(config, env={"PUB_HOST": "pub.example.test"})

    entries = {entry.name: entry for entry in discovery.catalog().entries}
    assert entries["envok"].url == "https://pub.example.test"
    assert entries["envdefault"].url == "https://fallback.example.test"
    assert entries["envbad"].url is None
    assert entries["envbad"].routing_label == NO_URL_LABEL
    assert all("${" not in (entry.url or "") for entry in entries.values())
    assert all("${" not in str(route.domain) for entry in entries.values() for route in entry.routes)

    manifests = {ref.name: manifest for ref, manifest in discovery.list_manifests()}
    assert "UNSET_HOST" in manifests["envbad"].unresolved_env
    assert any(diag.code == "manifest/unresolved-env" for diag in manifests["envbad"].diagnostics)
    assert all("${" not in diag.detail for diag in manifests["envbad"].diagnostics)


def test_caddy_parse_origin_and_synthetic_site(tmp_path: Path) -> None:
    """M7: CaddyRoute.origin/kind — synthetic site не считается proxy-маршрутом."""
    from apps_platform.core import caddy_parse

    generated = (
        "# Generated: 2026-10-06 04:12:03\n"
        "apps.example.test {\n"
        "    handle /admin/* {\n        reverse_proxy http://master:8001\n    }\n"
        '    handle {\n        respond "Service not found" 404\n    }\n'
        "}\n"
    )
    routes = caddy_parse.parse_caddy_text(generated)
    site = next(route for route in routes if route.path == "")
    handle = next(route for route in routes if route.path == "/admin/*")
    assert site.kind.value == "synthetic_site"
    assert site.origin.value == "synthetic"
    assert handle.kind.value == "proxy_route"
    assert handle.origin.value == "generated"

    manual = caddy_parse.parse_caddy_text("manual.example.test {\n    reverse_proxy http://web:80\n}\n")
    assert manual[0].origin.value == "manual"
    assert manual[0].kind.value == "proxy_route"
