"""Тесты портов core/ports.py (T3): 8 Protocols, runtime_checkable, чистые импорты (ADR-002)."""

from __future__ import annotations

import ast
import inspect
import typing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apps_platform.core import ports
from apps_platform.core.models import (
    BackupRow,
    CaddyRoute,
    ContainerFact,
    Deadline,
    DependencyStatus,
    ExecutionContext,
    FailedItem,
    FailureKind,
    HealthResult,
    HealthSnapshot,
    HealthState,
    MasterInfo,
    ObservationSource,
    OutcomeKind,
    ProbeTarget,
    ResourceRow,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    SourceOutcome,
    Visibility,
)

#: Закрытый список портов ADR-002 — ровно 8, новых быть не может.
EXPECTED_PORTS = frozenset(
    {
        "ServiceDiscovery",
        "DockerReader",
        "CaddyReader",
        "MasterGateway",
        "HealthProber",
        "LockManager",
        "CacheStore",
        "Journal",
    }
)

#: Внешние библиотеки, которые core/ не имеет права импортировать (§10.2).
FORBIDDEN_IMPORTS = {"typer", "rich", "docker", "requests", "aiohttp", "click"}

#: Разрешённые абсолютные импорты ports.py — только typing (+ __future__).
ALLOWED_IMPORTS = {"__future__", "typing"}


def _ctx() -> ExecutionContext:
    return ExecutionContext(deadline=Deadline.after(5.0))


class FakeServiceDiscovery:
    def list_services(self, ctx: ExecutionContext | None = None) -> list[ServiceRef]:
        return [
            ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC),
            ServiceRef(name="worker", path=Path("services/internal/worker"), visibility=Visibility.INTERNAL),
        ]

    def list_manifests(self, ctx: ExecutionContext | None = None) -> list[tuple[ServiceRef, ServiceManifest]]:
        ref = self.list_services(ctx)[0]
        return [(ref, ServiceManifest(name=ref.name, visibility=ref.visibility))]

    def manifest_issues(self) -> list[object]:
        return []

    def catalog(self, ctx: ExecutionContext | None = None) -> ServiceCatalog:
        return ServiceCatalog(observed_at=datetime.now(UTC))


class FakeDockerReader:
    def container_facts(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[ContainerFact]]:
        return SourceOutcome.empty(data=[], observed_at=datetime.now(UTC))

    def service_stats(
        self,
        matches: list[ServiceMatch],
        ctx: ExecutionContext | None = None,
    ) -> SourceOutcome[list[ResourceRow]]:
        return SourceOutcome.empty(data=[], observed_at=datetime.now(UTC))

    def engine_info(self) -> DependencyStatus:
        return DependencyStatus(name="docker", available=True)


class FakeCaddyReader:
    def routes(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[CaddyRoute]]:
        return SourceOutcome.empty(data=[], observed_at=datetime.now(UTC))


class FakeMasterGateway:
    def info(self, ctx: ExecutionContext | None = None) -> MasterInfo:
        return MasterInfo(available=True, version="1.0.0", api_version="1.0", compatible=True, http_status=200)

    def health_snapshot(self, ctx: ExecutionContext | None = None) -> SourceOutcome[HealthSnapshot]:
        return SourceOutcome.empty(data=None, observed_at=datetime.now(UTC))

    def last_backups(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[BackupRow]]:
        return SourceOutcome.empty(data=[], observed_at=datetime.now(UTC))


class FakeHealthProber:
    def probe(self, target: ProbeTarget, ctx: ExecutionContext | None = None) -> HealthResult:
        return HealthResult(
            state=HealthState.OK,
            source=ObservationSource.DIRECT_PROBE,
            observed_at=datetime.now(UTC),
        )


class FakeLockManager:
    def acquire(self, key: str) -> object:
        return key


class FakeCacheStore:
    def get(self, key: str) -> object:
        return key


class FakeJournal:
    def record(self, event: str) -> object:
        return event


FAKE_IMPLEMENTATIONS = [
    (FakeServiceDiscovery, ports.ServiceDiscovery),
    (FakeDockerReader, ports.DockerReader),
    (FakeCaddyReader, ports.CaddyReader),
    (FakeMasterGateway, ports.MasterGateway),
    (FakeHealthProber, ports.HealthProber),
    (FakeLockManager, ports.LockManager),
    (FakeCacheStore, ports.CacheStore),
    (FakeJournal, ports.Journal),
]


def _ports_source_path() -> Path:
    return Path(inspect.getfile(ports))


def _ports_tree() -> ast.Module:
    return ast.parse(_ports_source_path().read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("fake_cls", "port"), FAKE_IMPLEMENTATIONS, ids=lambda value: getattr(value, "__name__", str(value))
)
def test_fake_implementation_satisfies_port(fake_cls: type, port: type) -> None:
    """Каждая fake-реализация проходит isinstance-проверку runtime_checkable-протокола."""
    fake = fake_cls()
    assert isinstance(fake, port)
    assert isinstance(port, type)


def test_non_implementation_does_not_satisfy_any_port() -> None:
    """runtime_checkable реально проверяет методы: пустой класс не проходит ни один порт."""

    class Empty:
        pass

    for _fake_cls, port in FAKE_IMPLEMENTATIONS:
        assert not isinstance(Empty(), port)


def test_every_port_is_runtime_checkable_protocol() -> None:
    """Все 8 портов — runtime_checkable-протоколы с минимум одним методом."""
    for name in EXPECTED_PORTS:
        proto = getattr(ports, name)
        assert getattr(proto, "_is_protocol", False) is True, name
        assert getattr(proto, "_is_runtime_protocol", False) is True, name
        assert getattr(proto, "__protocol_attrs__", set()), name


def test_exactly_eight_protocol_classes_declared() -> None:
    """В ports.py объявлено ровно 8 классов-протоколов (AST, классификация по базе Protocol)."""
    declared = {
        node.name
        for node in _ports_tree().body
        if isinstance(node, ast.ClassDef)
        and any(isinstance(base, ast.Name) and base.id == "Protocol" for base in node.bases)
    }
    assert declared == EXPECTED_PORTS
    assert len(declared) == 8


def test_exactly_eight_protocols_at_runtime() -> None:
    """Ровно 8 протоколов экспортируется модулем core.ports."""
    exported = {
        name
        for name, obj in vars(ports).items()
        if isinstance(obj, type) and getattr(obj, "_is_runtime_protocol", False)
    }
    assert exported == EXPECTED_PORTS
    assert len(exported) == 8


def test_ports_module_imports_are_clean() -> None:
    """AST-проверка импортов ports.py: только typing и core.models, без внешних библиотек (§10.2)."""
    tree = _ports_tree()
    roots: set[str] = set()
    relative: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    roots.add(node.module.split(".")[0])
            else:
                relative.append((node.level, node.module))
    source = _ports_source_path().name
    assert roots.isdisjoint(FORBIDDEN_IMPORTS), f"запрещённые импорты в {source}: {sorted(roots & FORBIDDEN_IMPORTS)}"
    assert roots <= ALLOWED_IMPORTS, f"неожиданные импорты в {source}: {sorted(roots - ALLOWED_IMPORTS)}"
    assert all(level == 1 and module == "models" for level, module in relative), (
        f"относительные импорты в {source} должны указывать только на .models: {relative}"
    )


def test_serviceref_discovery_contract_signature() -> None:
    """ServiceDiscovery — контракт §4.3: ctx в I/O-методах; list_services(ctx) -> list[ServiceRef]."""
    hints = typing.get_type_hints(ports.ServiceDiscovery.list_services)
    assert hints["ctx"] is ExecutionContext
    assert hints["return"] == list[ServiceRef]
    hints_manifests = typing.get_type_hints(ports.ServiceDiscovery.list_manifests)
    assert hints_manifests["ctx"] is ExecutionContext
    hints_catalog = typing.get_type_hints(ports.ServiceDiscovery.catalog)
    assert hints_catalog["ctx"] is ExecutionContext
    assert hints_catalog["return"] is ServiceCatalog
    refs = FakeServiceDiscovery().list_services(_ctx())
    assert refs and all(isinstance(ref, ServiceRef) for ref in refs)


def test_docker_reader_contract_signatures() -> None:
    """DockerReader — контракт §4.3: outcome+ctx в I/O-методах, engine_info -> DependencyStatus.

    ``service_stats(matches, ctx)`` принимает готовые ``ServiceMatch``
    (сопоставление — домен T2): адаптер не вычисляет сопоставление и не
    выдумывает ``ResourceRow.service``.
    """
    hints_facts = typing.get_type_hints(ports.DockerReader.container_facts)
    assert hints_facts["ctx"] is ExecutionContext
    assert hints_facts["return"] == SourceOutcome[list[ContainerFact]]
    hints_stats = typing.get_type_hints(ports.DockerReader.service_stats)
    assert hints_stats["matches"] == list[ServiceMatch]
    assert hints_stats["ctx"] is ExecutionContext
    assert hints_stats["return"] == SourceOutcome[list[ResourceRow]]
    hints_info = typing.get_type_hints(ports.DockerReader.engine_info)
    assert hints_info["return"] is DependencyStatus


def test_docker_reader_stats_partial_outcome_uses_none_fields() -> None:
    """M4: ``service_stats`` может вернуть ``partial`` со строками без метрик (поля ``None``)."""
    service = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    row = ResourceRow(service=service, container="api-web")
    outcome: SourceOutcome[list[ResourceRow]] = SourceOutcome.partial(
        data=[row],
        reason="docker stats недоступен",
        failure_kind=FailureKind.UNKNOWN,
        failed_items=(FailedItem(item_id="docker stats", reason="denied", failure_kind=FailureKind.UNKNOWN),),
    )
    assert outcome.kind is OutcomeKind.PARTIAL
    assert outcome.data == [row]
    assert outcome.data[0].mem_usage is None
    assert outcome.data[0].mem_limit is None
    assert outcome.data[0].log_size is None
    assert outcome.data[0].cpu_pct is None
    assert outcome.data[0].disk is None
    assert outcome.failed_items[0].item_id == "docker stats"


def test_health_prober_contract_signature() -> None:
    """HealthProber — контракт §4.3: ``probe(target: ProbeTarget, ctx) -> HealthResult``."""
    hints = typing.get_type_hints(ports.HealthProber.probe)
    assert hints["target"] is ProbeTarget
    assert hints["ctx"] is ExecutionContext
    assert hints["return"] is HealthResult


def test_caddy_reader_contract_signature() -> None:
    """CaddyReader — контракт §4.3: ``routes(ctx) -> SourceOutcome[list[CaddyRoute]]``."""
    hints = typing.get_type_hints(ports.CaddyReader.routes)
    assert hints["ctx"] is ExecutionContext
    assert hints["return"] == SourceOutcome[list[CaddyRoute]]
    outcome = FakeCaddyReader().routes(_ctx())
    assert isinstance(outcome, SourceOutcome)
    assert outcome.kind is OutcomeKind.EMPTY
    assert outcome.data == []


def test_master_gateway_contract_signatures() -> None:
    """MasterGateway — контракт §4.3: ctx во всех I/O-методах; outcome в snapshot/backups."""
    hints_info = typing.get_type_hints(ports.MasterGateway.info)
    assert hints_info["ctx"] is ExecutionContext
    assert hints_info["return"] is MasterInfo
    hints_snapshot = typing.get_type_hints(ports.MasterGateway.health_snapshot)
    assert hints_snapshot["ctx"] is ExecutionContext
    assert hints_snapshot["return"] == SourceOutcome[HealthSnapshot]
    hints_backups = typing.get_type_hints(ports.MasterGateway.last_backups)
    assert hints_backups["ctx"] is ExecutionContext
    assert hints_backups["return"] == SourceOutcome[list[BackupRow]]


def test_stub_ports_docstrings_declare_phase() -> None:
    """Каждая заготовка порта в docstring указывает фазу наполнения «наполняется в Pn».

    ``DockerReader`` (T4), ``CaddyReader`` (T5), ``HealthProber`` (T6) и
    ``MasterGateway`` (T7) исключены: контракты §5.1 наполнены в P2.
    """
    stubs = EXPECTED_PORTS - {"ServiceDiscovery", "DockerReader", "CaddyReader", "HealthProber", "MasterGateway"}
    for name in stubs:
        doc = inspect.getdoc(getattr(ports, name)) or ""
        assert "наполняется в P" in doc, f"{name}: в docstring нет фазы наполнения"
