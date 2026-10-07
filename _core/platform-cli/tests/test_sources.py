"""Тесты адаптеров ``apps_platform/sources`` (T6, T4).

Критерии приёмки T6:

- каждый из 8 адаптеров реализует свой порт (``isinstance`` по
  ``runtime_checkable``-протоколам ``core/ports.py``) — сборка fake-``Ctx``;
- ``FilesystemDiscovery.list_services()`` возвращает ``ServiceRef`` с
  visibility по пути на tmp-структуре ``services/{public,internal}`` + ``_core``;
- обёртки конвертируют ``typer.Exit``/``FileNotFoundError`` v1 → ``PlatformError``;
- скелеты и заготовки бросают ``NotImplementedError``;
- AST-гигиена ``sources/*.py``: без импортов Typer/Rich/click, без ``print(``,
  без ``apps_platform.cli``/``commands``, ``legacy_cli`` — только в модулях-обёртках.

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
import re
import subprocess
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest
import typer

from apps_platform import legacy_cli
from apps_platform.core import docker_parse, ports
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    DependencyStatus,
    ResourceRow,
    ServiceMatch,
    ServiceRef,
    Visibility,
)
from apps_platform.sources import compose as compose_source
from apps_platform.sources import docker as docker_source
from apps_platform.sources.cache import CacheAdapter
from apps_platform.sources.caddy import CaddyAdapter
from apps_platform.sources.docker import DockerAdapter
from apps_platform.sources.filesystem import FilesystemDiscovery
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
#: ``DockerAdapter`` исключён: порт ``DockerReader`` наполнен в P2 (T4).
STUB_CALLS = [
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
    """``list_services()`` — 3 ``ServiceRef``: visibility по пути, routing пока None (P2)."""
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

    monkeypatch.setattr(legacy_cli, "get_services", _boom)
    with pytest.raises(PlatformError) as excinfo:
        FilesystemDiscovery().list_services()

    assert excinfo.value.code == "config_not_found"
    assert excinfo.value.exit_code == 3


def test_list_services_converts_unexpected_typer_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прочий typer.Exit из v1 → PlatformError(internal_error), exit 1."""

    def _boom() -> dict[str, dict[str, object]]:
        raise typer.Exit(1)

    monkeypatch.setattr(legacy_cli, "get_services", _boom)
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
    """Docstring каждого скелета указывает фазу наполнения «наполняется(ются) в Pn» (DockerAdapter — T4, не скелет)."""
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

    def __init__(self, outputs: Mapping[str, str], *, error: BaseException | None = None) -> None:
        self.outputs = dict(outputs)
        self.error = error
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if self.error is not None:
            raise self.error
        subcommand = argv[1] if len(argv) > 1 else ""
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
    """Сбор фактов: ровно 3 вызова docker (ps, один inspect по всем id, один stats) — без N запросов."""
    runner = _prod_runner()
    facts = DockerAdapter(runner=runner).container_facts()

    assert len(facts) == 14
    assert [call[1] for call in runner.calls] == ["ps", "inspect", "stats"]
    assert runner.calls[0] == ["docker", "ps", "-a", "--format", "json"]
    inspect_argv = runner.calls[1]
    assert inspect_argv[:2] == ["docker", "inspect"]
    assert len(inspect_argv) == 2 + 14
    assert set(inspect_argv[2:]) == {fact.id[:12] for fact in facts}
    assert all(len(fact.id) == 64 for fact in facts)
    assert runner.calls[2] == ["docker", "stats", "--no-stream", "--format", "{{json .}}"]


def test_container_facts_merges_stats_and_log_sizes() -> None:
    """Факты адаптера несут mem из stats и log_size по LogPath (регрессия ⁵: память есть у всех контейнеров)."""
    runner = _prod_runner()
    facts = DockerAdapter(runner=runner, log_size_of=lambda path: len(path)).container_facts()

    assert all(fact.mem_usage is not None for fact in facts)
    assert all(fact.log_size is not None and fact.log_size > 0 for fact in facts)
    assert {fact.compose_project for fact in facts} == {
        "caddy",
        "master",
        "support",
        "urfu-forms",
        "course-archive-explorer",
        "imap-proxy",
    }


def test_container_facts_without_containers_makes_single_call() -> None:
    """Пустой ``docker ps`` → пустой список фактов и без лишних вызовов docker."""
    runner = FakeRunner({"ps": ""})
    assert DockerAdapter(runner=runner).container_facts() == []
    assert [call[1] for call in runner.calls] == ["ps"]


def test_service_stats_one_row_per_container_of_every_match() -> None:
    """Регрессия §11.6.3⁵: строка ресурсов на каждый контейнер сервиса (support = 6 строк), не на первый."""
    facts = _prod_facts()
    match = _support_match(facts)
    assert len(match.containers) == 6

    rows = DockerAdapter(runner=_prod_runner()).service_stats([match])

    assert len(rows) == 6
    assert all(isinstance(row, ResourceRow) for row in rows)
    assert {row.service.name for row in rows} == {"support"}
    assert {row.container for row in rows} == {fact.name for fact in match.containers}
    assert len({row.container for row in rows}) == 6


def test_service_stats_merges_mem_cpu_log_and_leaves_disk_without_source() -> None:
    """Строки: память/CPU из свежего stats, логи из фактов; ``disk`` без источника — ``None`` (§5.8, §15.3)."""
    facts = _prod_facts(log_size_of=lambda path: 4096)
    match = _support_match(facts)
    rows = DockerAdapter(runner=_prod_runner()).service_stats([match])
    by_name = {row.container: row for row in rows}

    assert by_name["support-zammad-web"].mem_usage == 512 * 1024**2
    assert by_name["support-zammad-web"].mem_limit == 2 * 1024**3
    assert by_name["support-zammad-web"].cpu_pct == 1.2
    assert by_name["support-zammad-web"].log_size == 4096
    assert all(row.disk is None for row in rows)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory", "docker"),
        subprocess.TimeoutExpired(["docker", "ps"], 10.0),
        subprocess.CalledProcessError(1, ["docker", "ps"], stderr="Cannot connect to the Docker daemon"),
    ],
    ids=["missing-binary", "timeout", "daemon-down"],
)
def test_container_facts_and_service_stats_typed_refusal_when_docker_unavailable(error: BaseException) -> None:
    """Недоступность docker → ``PlatformError(docker_unavailable)``, exit 3, без traceback (матрица §11.2)."""
    adapter = DockerAdapter(runner=FakeRunner({}, error=error))

    for call in (adapter.container_facts, lambda: adapter.service_stats([])):
        with pytest.raises(PlatformError) as excinfo:
            call()
        assert excinfo.value.code == "docker_unavailable"
        assert excinfo.value.exit_code == 3


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory", "docker"),
        subprocess.TimeoutExpired(["docker", "version"], 10.0),
    ],
    ids=["missing-binary", "timeout"],
)
def test_engine_info_never_raises_when_docker_unavailable(error: BaseException) -> None:
    """``engine_info()`` при недоступном docker — отчёт ``DependencyStatus(available=False)``, не исключение."""
    status = DockerAdapter(runner=FakeRunner({}, error=error)).engine_info()

    assert isinstance(status, DependencyStatus)
    assert status.name == "docker"
    assert status.available is False
    assert status.version is None
    assert status.note


def test_engine_info_reports_server_version() -> None:
    """``engine_info()``: доступный движок → ``available=True`` с версией сервера."""
    status = DockerAdapter(runner=_prod_runner()).engine_info()

    assert status == DependencyStatus(name="docker", available=True, version="5.0.0", note=None)


def test_engine_info_when_server_down() -> None:
    """``docker version`` без ``Server`` (демон мёртв) → ``available=False`` с причиной."""
    runner = FakeRunner({"version": '{"Client": {"Version": "5.0.0"}, "Server": null}'})
    status = DockerAdapter(runner=runner).engine_info()

    assert status.available is False
    assert status.version is None
    assert status.note


def test_corrupt_docker_output_is_typed_refusal() -> None:
    """Испорченный вывод docker — ``PlatformError(internal_error)``, не сырой ``ValueError``."""
    adapter = DockerAdapter(runner=FakeRunner({"ps": "oops"}))

    with pytest.raises(PlatformError) as excinfo:
        adapter.container_facts()

    assert excinfo.value.code == "internal_error"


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
