"""Тесты адаптеров ``apps_platform/sources`` (T6 + T3).

Критерии приёмки T6:

- каждый из 8 адаптеров реализует свой порт (``isinstance`` по
  ``runtime_checkable``-протоколам ``core/ports.py``) — сборка fake-``Ctx``;
- ``FilesystemDiscovery.list_services()`` возвращает ``ServiceRef`` с
  visibility по пути на tmp-структуре ``services/{public,internal}`` + ``_core``;
- обёртки конвертируют ``typer.Exit``/``FileNotFoundError`` v1 → ``PlatformError``;
- скелеты и заготовки бросают ``NotImplementedError``;
- AST-гигиена ``sources/*.py``: без импортов Typer/Rich/click, без ``print(``,
  без ``apps_platform.cli``/``commands``, ``legacy_cli`` — только в модулях-обёртках.

Критерии приёмки T3 (``FilesystemDiscovery`` — манифесты, каталог, §4.4):

- каталог по фикстурам Прил. F: imap-proxy (``routing: none``) →
  «(порт-сервис, HTTP-роутинга нет)», никаких ``http://localhost:8000``;
- мусорные строки caddy не влияют на URL (caddy не читается);
- ``SERVICES_ROOT`` переключает корень сканирования ``services/``;
- битый манифест не роняет каталог (сервис пропускается, маркер для T8);
- URL-таблица §4.4, ``name``-regex (валидные/невалидные).
"""

from __future__ import annotations

import ast
import inspect
import re
from contextlib import contextmanager
from pathlib import Path

import pytest
import typer

from apps_platform import legacy_cli
from apps_platform.core import ports
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    ObservationSource,
    Routing,
    RoutingEntry,
    ServiceManifest,
    ServiceRef,
    Visibility,
)
from apps_platform.sources import compose as compose_source
from apps_platform.sources import docker as docker_source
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

#: Адаптер (реализация порта) для fake-сборки Ctx: поле Ctx → порт.
ADAPTER_CASES = [
    ("discovery", FilesystemDiscovery(), ports.ServiceDiscovery),
    ("docker", DockerAdapter(), ports.DockerReader),
    ("caddy", CaddyAdapter(), ports.CaddyReader),
    ("master", MasterAdapter(), ports.MasterGateway),
    ("prober", ProbeAdapter(), ports.HealthProber),
    ("locks", LocksManager(), ports.LockManager),
    ("cache", CacheAdapter(), ports.CacheStore),
    ("journal", JournalAdapter(), ports.Journal),
]

#: Модули ``sources/``, которым разрешён импорт ``legacy_cli`` (обёртки над v1).
WRAPPER_MODULES = frozenset({"filesystem.py", "compose.py", "docker.py", "locks.py"})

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
STUB_CALLS = [
    (DockerAdapter(), "inspect", ("svc",)),
    (CaddyAdapter(), "routes", ()),
    (MasterAdapter(), "info", ()),
    (ProbeAdapter(), "probe", ("svc",)),
    (CacheAdapter(), "get", ("key",)),
    (JournalAdapter(), "record", ("deployed svc",)),
    (LocksManager(), "acquire", ("global",)),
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
    """tmp-структура проекта: core + public + internal сервисы с compose-файлами."""
    for rel in ("services/public/svc1", "services/internal/svc2", "_core/master"):
        svc_dir = root / rel
        svc_dir.mkdir(parents=True)
        (svc_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Корень tmp-проекта, подставленный в v1-резолвинг (патчим legacy_cli, не internals sources)."""
    _make_project(tmp_path)
    monkeypatch.setattr(legacy_cli, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        legacy_cli,
        "get_config",
        lambda: {"core_path": "_core", "services_path": "services"},
    )
    return tmp_path


def test_list_services_returns_servicerefs_with_visibility_by_path(project_root: Path) -> None:
    """``list_services()`` — 3 ``ServiceRef``: visibility по пути; без манифестов routing=None."""
    refs = FilesystemDiscovery().list_services()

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


def test_list_services_converts_typer_exit_config_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ резолвинга конфига в v1 (typer.Exit(3)) → PlatformError(config_not_found), exit 3."""

    def _boom() -> dict[str, dict[str, object]]:
        raise typer.Exit(3)

    monkeypatch.setattr(legacy_cli, "get_config", _boom)
    with pytest.raises(PlatformError) as excinfo:
        FilesystemDiscovery().list_services()

    assert excinfo.value.code == "config_not_found"
    assert excinfo.value.exit_code == 3


def test_list_services_converts_unexpected_typer_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прочий typer.Exit из v1 → PlatformError(internal_error), exit 1."""

    def _boom() -> dict[str, dict[str, object]]:
        raise typer.Exit(1)

    monkeypatch.setattr(legacy_cli, "get_config", _boom)
    with pytest.raises(PlatformError) as excinfo:
        FilesystemDiscovery().list_services()

    assert excinfo.value.code == "internal_error"
    assert excinfo.value.exit_code == 1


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


def test_get_service_status_delegates_to_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_service_status`` — чистый делегат ``legacy_cli.get_service_status``."""
    monkeypatch.setattr(legacy_cli, "get_service_status", lambda _path: "running (2)")
    assert docker_source.get_service_status(Path("/srv/svc1")) == "running (2)"


def test_get_service_status_converts_typer_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """typer.Exit из ``get_service_status`` → PlatformError (тип ошибки конвертируется)."""

    def _boom(_path: Path) -> str:
        raise typer.Exit(1)

    monkeypatch.setattr(legacy_cli, "get_service_status", _boom)
    with pytest.raises(PlatformError) as excinfo:
        docker_source.get_service_status(Path("/srv/svc1"))

    assert excinfo.value.code == "internal_error"
    assert excinfo.value.exit_code == 1


def test_lock_hold_converts_typer_exit_to_lock_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Занятость lock'а (typer.Exit из platform_lock) → PlatformError(lock_busy), exit 3."""

    @contextmanager
    def _busy(*, blocking: bool = False, timeout: float = 0.0):
        raise typer.Exit(1)
        yield  # pragma: no cover — делает функцию-генератором для @contextmanager

    monkeypatch.setattr(legacy_cli, "platform_lock", _busy)
    with pytest.raises(PlatformError) as excinfo, LocksManager().hold():
        pass

    assert excinfo.value.code == "lock_busy"
    assert excinfo.value.exit_code == 3


def test_lock_hold_does_not_convert_body_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исключения тела ``with`` не конвертируются — конверсируется только захват lock'а."""

    @contextmanager
    def _ok(*, blocking: bool = False, timeout: float = 0.0):
        yield

    monkeypatch.setattr(legacy_cli, "platform_lock", _ok)
    with pytest.raises(ValueError, match="boom"), LocksManager().hold():
        raise ValueError("boom")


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
        DockerAdapter(),
        CaddyAdapter(),
        MasterAdapter(),
        ProbeAdapter(),
        CacheAdapter(),
        JournalAdapter(),
        LocksManager(),
    ],
    ids=lambda value: type(value).__name__,
)
def test_skeleton_docstrings_declare_phase(adapter: object) -> None:
    """Docstring каждого скелета указывает фазу наполнения «наполняется(ются) в Pn»."""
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


def test_legacy_cli_imported_only_in_wrapper_modules() -> None:
    """``legacy_cli`` импортируют только обёртки (filesystem, compose, docker, locks) — не скелеты."""
    for path in _sources_files():
        _roots, modules, from_apps_platform, _prints = _import_facts(path)
        has_legacy = "apps_platform.legacy_cli" in modules or "legacy_cli" in from_apps_platform
        assert has_legacy == (
            path.name in WRAPPER_MODULES
        ), f"{path.name}: legacy_cli импортирован={has_legacy}, разрешено={path.name in WRAPPER_MODULES}"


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
    """tmp-проект по инвентарю Прил. F + мусорные строки caddy."""
    _write_service(root, "_core/caddy", PROD_MANIFESTS["caddy"])
    _write_service(root, "_core/master", PROD_MANIFESTS["master"])
    _write_service(root, "services/public/support", PROD_MANIFESTS["support"])
    _write_service(root, "services/public/urfu-forms", PROD_MANIFESTS["urfu-forms"])
    _write_service(root, "services/public/course-archive-explorer", PROD_MANIFESTS["course-archive-explorer"])
    _write_service(root, "services/internal/imap-proxy", PROD_MANIFESTS["imap-proxy"])
    junk_dir = root / "_core" / "caddy" / "conf.d"
    junk_dir.mkdir()
    (junk_dir / "garbage.caddy").write_text(_CADDY_JUNK, encoding="utf-8")


def _patch_project(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Резолвинг корня/ops-конфига v1 → tmp-проект (патчим делегаты legacy_cli)."""
    monkeypatch.setattr(legacy_cli, "get_project_root", lambda: root)
    monkeypatch.setattr(
        legacy_cli,
        "get_config",
        lambda: {"core_path": "_core", "services_path": "services"},
    )


@pytest.fixture
def prod_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Корень tmp-проекта по фикстурам Прил. F (манифесты всех routing-типов + мусор caddy)."""
    _make_prod_project(tmp_path)
    _patch_project(monkeypatch, tmp_path)
    return tmp_path


def test_catalog_prod_fixture_url_table(prod_project: Path) -> None:
    """Каталог по фикстурам Прил. F: URL-таблица §4.4; imap-proxy без http://localhost:8000."""
    catalog = FilesystemDiscovery().catalog()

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
    catalog = FilesystemDiscovery().catalog()
    rendered = [(entry.url or "") + entry.routing_label for entry in catalog.entries]
    assert not any("https://tls" in item or "@sentry" in item or "localhost:8000" in item for item in rendered)


def test_prod_project_manifests_have_no_issues(prod_project: Path) -> None:
    """Фикстуры Прил. F разбираются целиком — маркеров для T8 нет."""
    discovery = FilesystemDiscovery()
    assert discovery.manifest_issues() == []
    assert len(discovery.list_manifests()) == len(PROD_ORDER)


def test_list_services_order_and_routing_from_manifest(prod_project: Path) -> None:
    """``list_services()``: порядок v1 (core, public, internal), routing из манифеста."""
    refs = FilesystemDiscovery().list_services()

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
    manifests = {ref.name: manifest for ref, manifest in FilesystemDiscovery().list_manifests()}

    assert len(manifests) == 6
    assert manifests["master"].name == "platform-master"
    assert manifests["master"].visibility is Visibility.INTERNAL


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
        [{"type": "none"}],
        [{"type": "domain", "domain": 7}],
        [{"type": "port", "port": "abc"}],
        [{"type": "port", "port": True}],
        [42],
    ],
)
def test_parse_manifest_routing_invalid_structures(routing: object) -> None:
    """Структурно битый ``routing`` — маркер ``invalid-routing``."""
    with pytest.raises(ManifestError) as excinfo:
        parse_manifest({"name": "api", "visibility": "public", "routing": routing})
    assert excinfo.value.code == ISSUE_INVALID_ROUTING


def test_broken_manifests_skipped_with_markers_for_t8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Битый манифест не роняет каталог: сервис пропускается, причина — маркер для T8."""
    _write_service(tmp_path, "services/public/good", "name: good\nvisibility: public\nrouting: none\n")
    _write_service(tmp_path, "services/public/broken-yaml", "routing: [\n")
    _write_service(tmp_path, "services/public/bad-name", "name: Bad_Name\nvisibility: public\n")
    _write_service(tmp_path, "services/public/bad-visibility", "name: bad-visibility\nvisibility: everywhere\n")
    _write_service(
        tmp_path, "services/public/bad-routing", "name: bad-routing\nvisibility: public\nrouting: [{type: banana}]\n"
    )
    _patch_project(monkeypatch, tmp_path)
    discovery = FilesystemDiscovery()

    refs = discovery.list_services()
    assert {ref.name for ref in refs} == {"good", "broken-yaml", "bad-name", "bad-visibility", "bad-routing"}

    assert [entry.name for entry in discovery.catalog().entries] == ["good"]
    assert [ref.name for ref, _manifest in discovery.list_manifests()] == ["good"]
    assert {ref.name: code for ref, code in discovery.manifest_issues()} == {
        "broken-yaml": ISSUE_INVALID_YAML,
        "bad-name": ISSUE_INVALID_NAME,
        "bad-visibility": ISSUE_INVALID_VISIBILITY,
        "bad-routing": ISSUE_INVALID_ROUTING,
    }


def test_missing_manifest_keeps_service_with_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Нет ``service.yml`` — не «битый»: сервис в каталоге с «URL отсутствует», маркер ``missing``."""
    _write_service(tmp_path, "services/public/lonely")
    _patch_project(monkeypatch, tmp_path)
    discovery = FilesystemDiscovery()

    entries = discovery.catalog().entries
    assert [entry.name for entry in entries] == ["lonely"]
    assert entries[0].url is None
    assert entries[0].routing_label == NO_URL_LABEL
    assert entries[0].routes == []
    assert entries[0].manifest_path == tmp_path / "services" / "public" / "lonely" / "service.yml"
    assert [(ref.name, code) for ref, code in discovery.manifest_issues()] == [("lonely", ISSUE_MISSING)]
    assert discovery.list_manifests() == []


def test_forgotten_routing_field_has_no_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Забытое поле ``routing`` ≠ ``routing: none``: URL отсутствует, ``ServiceRef.routing is None``."""
    _write_service(tmp_path, "services/public/legacy-app", "name: legacy-app\nvisibility: public\n")
    _patch_project(monkeypatch, tmp_path)
    discovery = FilesystemDiscovery()

    entry = discovery.catalog().entries[0]
    assert entry.url is None
    assert entry.routing_label == NO_URL_LABEL
    assert discovery.list_services()[0].routing is None


def test_services_root_env_switches_scan_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``SERVICES_ROOT`` переопределяет корень ``services/``; ядро сканируется как обычно (§18.2)."""
    _write_service(tmp_path, "_core/master", "name: master\nvisibility: core\nrouting: none\n")
    _write_service(tmp_path, "services/public/legacy", "name: legacy\nvisibility: public\nrouting: none\n")
    alt = tmp_path / "alt-services"
    _write_service(alt, "public/newsvc", "name: newsvc\nvisibility: public\nrouting: none\n")
    _write_service(alt, "internal/hidden", "name: hidden\nvisibility: internal\nrouting: none\n")
    _patch_project(monkeypatch, tmp_path)
    monkeypatch.setenv("SERVICES_ROOT", str(alt))

    names = [entry.name for entry in FilesystemDiscovery().catalog().entries]
    assert names == ["master", "newsvc", "hidden"]
    assert "legacy" not in names
