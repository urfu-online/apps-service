"""Тесты доменных типов core/models.py (T2): frozen-модели, enum, Deadline (§10.4, ADR-001)."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apps_platform.core import models
from apps_platform.core.models import (
    BackupRow,
    CaddyRoute,
    CatalogEntry,
    ContainerFact,
    ContainerRef,
    Deadline,
    DeadlinePolicy,
    DependencyStatus,
    EnvironmentFacts,
    Finding,
    FindingLevel,
    FixSuggestion,
    HealthResult,
    HealthRow,
    HealthSnapshot,
    HealthState,
    InfoPaths,
    InfoReport,
    MasterInfo,
    Observation,
    ObservationSource,
    ProbeKind,
    ProbeTarget,
    ProjectRootSource,
    ResourceRow,
    Routing,
    RoutingEntry,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    ServiceState,
    ServiceStatusRow,
    StatusReport,
    StatusSummary,
    ValidationReport,
    ValidationSummary,
    Visibility,
)

FORBIDDEN_IMPORTS = {"typer", "rich", "docker", "requests"}

FUTURE_RESULT_TYPES = ("DeploymentResult", "ListResult")

T1_RESULT_TYPES = (
    "ServiceState",
    "HealthState",
    "ProbeKind",
    "ProjectRootSource",
    "RoutingEntry",
    "ServiceManifest",
    "ContainerFact",
    "ProbeTarget",
    "HealthResult",
    "ServiceMatch",
    "ContainerRef",
    "SectionResult",
    "ValidationSummary",
    "ValidationReport",
    "StatusSummary",
    "StatusReport",
    "ServiceStatusRow",
    "HealthRow",
    "ResourceRow",
    "BackupRow",
    "CatalogEntry",
    "ServiceCatalog",
    "DependencyStatus",
    "InfoPaths",
    "EnvironmentFacts",
    "InfoReport",
    "CaddyRoute",
    "MasterInfo",
    "HealthSnapshot",
)


def test_serviceref_frozen() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.name = "other"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.visibility = Visibility.CORE  # type: ignore[misc]


def test_serviceref_fields_and_default_routing() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    assert ref.routing is None
    assert {f.name for f in dataclasses.fields(ServiceRef)} == {"name", "path", "visibility", "routing"}


def test_observation_frozen() -> None:
    obs = Observation(source=ObservationSource.MASTER, observed_at=datetime.now(UTC))
    with pytest.raises(dataclasses.FrozenInstanceError):
        obs.stale = True  # type: ignore[misc]
    assert {f.name for f in dataclasses.fields(Observation)} == {"source", "observed_at", "stale", "note"}
    assert obs.stale is False
    assert obs.note is None


def test_fixsuggestion_frozen() -> None:
    fix = FixSuggestion(description="перезапустить сервис", commands=(("platform", "service", "restart", "api"),))
    with pytest.raises(dataclasses.FrozenInstanceError):
        fix.risky = True  # type: ignore[misc]
    assert {f.name for f in dataclasses.fields(FixSuggestion)} == {"description", "root_cause", "commands", "risky"}


def test_fixsuggestion_commands_are_tuple_of_tuples() -> None:
    commands = (("platform", "service", "deploy", "api"), ("docker", "network", "inspect", "platform_network"))
    fix = FixSuggestion(description="задеплоить", commands=commands)
    assert isinstance(fix.commands, tuple)
    assert all(isinstance(argv, tuple) for argv in fix.commands)
    assert fix.commands == commands
    default_fix = FixSuggestion(description="ничего не делать")
    assert default_fix.commands == ()


def test_finding_frozen() -> None:
    finding = Finding(
        level=FindingLevel.WARNING,
        check="visibility-dir",
        object="services/public/legacy",
        message="сервис лежит не в том каталоге",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        finding.level = FindingLevel.ERROR  # type: ignore[misc]
    assert finding.service is None
    assert finding.fix is None


def test_finding_has_no_warnings_field() -> None:
    names = {f.name for f in dataclasses.fields(Finding)}
    assert names == {"level", "check", "object", "message", "service", "fix"}
    assert "warnings" not in names


def test_deadline_frozen() -> None:
    deadline = Deadline(2.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        deadline.budget_s = 10.0  # type: ignore[misc]


def test_deadline_policy_frozen() -> None:
    policy = DeadlinePolicy()
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.budget_s = 5.0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("enum_cls", "expected"),
    [
        (Visibility, {"public", "internal", "core"}),
        (Routing, {"domain", "subfolder", "port", "path", "none"}),
        (SectionState, {"complete", "partial", "unavailable"}),
        (FindingLevel, {"error", "warning", "note"}),
        (ObservationSource, {"filesystem", "docker", "caddy", "master", "direct_probe"}),
    ],
)
def test_enum_closed_value_set(enum_cls, expected) -> None:
    assert {member.value for member in enum_cls} == expected
    for value in expected:
        assert enum_cls(value).value == value


def test_enum_members_by_name() -> None:
    assert Visibility.PUBLIC.value == "public"
    assert Visibility.INTERNAL.value == "internal"
    assert Visibility.CORE.value == "core"
    assert Routing.DOMAIN.value == "domain"
    assert Routing.SUBFOLDER.value == "subfolder"
    assert Routing.PORT.value == "port"
    assert Routing.PATH.value == "path"
    assert Routing.NONE.value == "none"
    assert SectionState.COMPLETE.value == "complete"
    assert SectionState.PARTIAL.value == "partial"
    assert SectionState.UNAVAILABLE.value == "unavailable"
    assert FindingLevel.ERROR.value == "error"
    assert FindingLevel.WARNING.value == "warning"
    assert FindingLevel.NOTE.value == "note"
    assert ObservationSource.FILESYSTEM.value == "filesystem"
    assert ObservationSource.DOCKER.value == "docker"
    assert ObservationSource.CADDY.value == "caddy"
    assert ObservationSource.MASTER.value == "master"
    assert ObservationSource.DIRECT_PROBE.value == "direct_probe"


def test_str_enum_is_plain_str_for_json() -> None:
    assert Visibility.PUBLIC == "public"
    assert str(FindingLevel.WARNING) == "warning"
    assert Routing("domain") == Routing.DOMAIN
    assert json.dumps({"level": FindingLevel.NOTE}) == '{"level": "note"}'


def test_deadline_after_classmethod() -> None:
    deadline = Deadline.after(5.0)
    assert isinstance(deadline, Deadline)
    assert deadline.budget_s == 5.0
    assert not deadline.expired()
    assert 0.0 < deadline.remaining() <= 5.0


def test_deadline_remaining_decreases() -> None:
    deadline = Deadline.after(5.0)
    first = deadline.remaining()
    time.sleep(0.05)
    second = deadline.remaining()
    assert 0.0 < second < first <= 5.0


def test_deadline_remaining_never_below_zero() -> None:
    deadline = Deadline(0.001)
    time.sleep(0.05)
    assert deadline.remaining() == 0.0
    assert deadline.expired()


def test_deadline_expired_with_injected_now() -> None:
    past_deadline = Deadline(2.0, now=time.monotonic() - 100.0)
    assert past_deadline.remaining() == 0.0
    assert past_deadline.expired()
    fresh_deadline = Deadline(2.0, now=time.monotonic())
    assert not fresh_deadline.expired()
    assert fresh_deadline.remaining() <= 2.0


def test_deadline_default_budget_policy() -> None:
    policy = DeadlinePolicy()
    assert policy.budget_s == 2.0
    deadline = policy.new_deadline()
    assert isinstance(deadline, Deadline)
    assert deadline.budget_s == 2.0
    assert not deadline.expired()
    custom = DeadlinePolicy(budget_s=10.0).new_deadline()
    assert custom.budget_s == 10.0


def test_future_result_types_are_absent() -> None:
    for name in FUTURE_RESULT_TYPES:
        assert not hasattr(models, name)


def test_t1_result_types_are_present() -> None:
    for name in T1_RESULT_TYPES:
        assert hasattr(models, name), f"отсутствует тип T1: {name}"


@pytest.mark.parametrize(
    ("enum_cls", "expected"),
    [
        (
            ServiceState,
            {
                "running",
                "degraded",
                "starting",
                "restarting",
                "not_deployed",
                "exited",
                "unhealthy",
                "crash_loop",
                "unknown",
            },
        ),
        (HealthState, {"ok", "failing", "unknown", "not_configured", "not_applicable"}),
        (ProbeKind, {"http", "tcp"}),
        (ProjectRootSource, {"flag", "env", "marker", "config", "cwd"}),
    ],
)
def test_status_enum_closed_value_set(enum_cls, expected) -> None:
    assert {member.value for member in enum_cls} == expected
    for value in expected:
        assert enum_cls(value).value == value


def test_status_enum_members_by_name() -> None:
    assert ServiceState.RUNNING.value == "running"
    assert ServiceState.DEGRADED.value == "degraded"
    assert ServiceState.STARTING.value == "starting"
    assert ServiceState.RESTARTING.value == "restarting"
    assert ServiceState.NOT_DEPLOYED.value == "not_deployed"
    assert ServiceState.EXITED.value == "exited"
    assert ServiceState.UNHEALTHY.value == "unhealthy"
    assert ServiceState.CRASH_LOOP.value == "crash_loop"
    assert ServiceState.UNKNOWN.value == "unknown"
    assert HealthState.OK.value == "ok"
    assert HealthState.FAILING.value == "failing"
    assert HealthState.UNKNOWN.value == "unknown"
    assert HealthState.NOT_CONFIGURED.value == "not_configured"
    assert HealthState.NOT_APPLICABLE.value == "not_applicable"
    assert ProbeKind.HTTP.value == "http"
    assert ProbeKind.TCP.value == "tcp"
    assert ProjectRootSource.FLAG.value == "flag"
    assert ProjectRootSource.ENV.value == "env"
    assert ProjectRootSource.MARKER.value == "marker"
    assert ProjectRootSource.CONFIG.value == "config"
    assert ProjectRootSource.CWD.value == "cwd"


def test_status_enum_is_plain_str_for_json() -> None:
    assert json.dumps({"state": ServiceState.CRASH_LOOP}) == '{"state": "crash_loop"}'
    assert json.dumps({"health": HealthState.NOT_CONFIGURED}) == '{"health": "not_configured"}'
    assert ServiceState.NOT_DEPLOYED == "not_deployed"


def test_routingentry_frozen_and_defaults() -> None:
    entry = RoutingEntry(type=Routing.DOMAIN, domain="api.example.test", internal_port=8000)
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.domain = "other"  # type: ignore[misc]
    assert entry.container_name is None
    assert entry.auto_subdomain is False
    assert {f.name for f in dataclasses.fields(RoutingEntry)} == {
        "type",
        "domain",
        "base_domain",
        "path",
        "port",
        "internal_port",
        "container_name",
        "auto_subdomain",
    }


def test_servicemanifest_distinguishes_forgotten_and_none_routing() -> None:
    forgotten = ServiceManifest(name="api", visibility=Visibility.PUBLIC)
    assert forgotten.routing is None
    assert forgotten.routing_none is False
    explicit_none = ServiceManifest(name="imap-proxy", visibility=Visibility.INTERNAL, routing_none=True)
    assert explicit_none.routing is None
    assert explicit_none.routing_none is True
    entries = ServiceManifest(
        name="web",
        visibility=Visibility.PUBLIC,
        routing=[RoutingEntry(type=Routing.SUBFOLDER, base_domain="example.test", path="/web")],
    )
    assert entries.routing is not None
    assert entries.routing[0].type is Routing.SUBFOLDER
    assert entries.health_endpoint is None
    assert entries.backup_enabled is None


def test_servicemanifest_frozen() -> None:
    manifest = ServiceManifest(name="api", visibility=Visibility.PUBLIC)
    with pytest.raises(dataclasses.FrozenInstanceError):
        manifest.routing_none = True  # type: ignore[misc]


def test_containerfact_frozen_fields() -> None:
    fact = ContainerFact(
        id="abc",
        name="support-zammad-web-1",
        compose_project="support",
        labels={"platform.service": "support"},
        state="running",
        health="healthy",
        exit_code=None,
        restart_count=0,
        networks={"platform_network": "172.20.0.5"},
        published_ports=[(8000, 8000)],
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        fact.state = "exited"  # type: ignore[misc]
    assert fact.mem_usage is None
    assert fact.mem_limit is None
    assert fact.log_size is None
    assert {f.name for f in dataclasses.fields(ContainerFact)} == {
        "id",
        "name",
        "compose_project",
        "labels",
        "state",
        "health",
        "exit_code",
        "restart_count",
        "networks",
        "published_ports",
        "mem_usage",
        "mem_limit",
        "log_size",
    }


def test_probetarget_frozen() -> None:
    target = ProbeTarget(host="172.20.0.5", port=8000, kind=ProbeKind.HTTP, path="/health")
    with pytest.raises(dataclasses.FrozenInstanceError):
        target.port = 9000  # type: ignore[misc]
    assert target.path == "/health"
    tcp = ProbeTarget(host="127.0.0.1", port=5432, kind=ProbeKind.TCP)
    assert tcp.path is None


def test_healthresult_unknown_allows_reason() -> None:
    result = HealthResult(
        state=HealthState.UNKNOWN,
        source=ObservationSource.DIRECT_PROBE,
        observed_at=datetime.now(UTC),
        reason="Master API недоступен",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.reason = "other"  # type: ignore[misc]
    assert result.reason == "Master API недоступен"
    assert result.stale is False
    assert result.history is None
    assert {f.name for f in dataclasses.fields(HealthResult)} == {
        "state",
        "source",
        "observed_at",
        "reason",
        "stale",
        "history",
    }


def test_servicematch_frozen() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    match = ServiceMatch(service=ref, containers=[])
    with pytest.raises(dataclasses.FrozenInstanceError):
        match.containers = []  # type: ignore[misc]
    assert match.service is ref


def test_sectionresult_frozen_and_minimal() -> None:
    section = SectionResult(state=SectionState.COMPLETE)
    with pytest.raises(dataclasses.FrozenInstanceError):
        section.state = SectionState.PARTIAL  # type: ignore[misc]
    assert section.data is None
    assert section.observations == []
    assert section.findings == []


def test_sectionresult_has_no_warnings_field() -> None:
    names = {f.name for f in dataclasses.fields(SectionResult)}
    assert names == {"state", "data", "observations", "findings"}
    assert "warnings" not in names


def test_validationsummary_and_report_frozen() -> None:
    summary = ValidationSummary(errors=1, warnings=2, notes=3, services_ok=4, services_with_findings=1)
    report = ValidationReport(
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        summary=summary,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.schema_version = 2  # type: ignore[misc]
    assert report.schema_version == 1
    assert report.scope is None
    assert report.observations == []
    assert report.findings == []
    assert {f.name for f in dataclasses.fields(ValidationSummary)} == {
        "errors",
        "warnings",
        "notes",
        "services_ok",
        "services_with_findings",
    }


def test_statusreport_frozen_and_minimal() -> None:
    report = StatusReport()
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.complete = False  # type: ignore[misc]
    assert report.scope is None
    assert report.complete is True
    assert report.sections == {}
    assert report.sources == []
    assert report.elapsed_s == 0.0
    assert report.summary == StatusSummary()
    assert {f.name for f in dataclasses.fields(StatusSummary)} == {
        "services_total",
        "services_running",
        "attention",
        "problems",
    }


def test_statusreport_accepts_sections_mapping() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    report = StatusReport(
        scope=[ref],
        complete=False,
        sections={"services": SectionResult(state=SectionState.COMPLETE)},
        summary=StatusSummary(services_total=1, services_running=1),
        sources=[ObservationSource.FILESYSTEM, ObservationSource.DOCKER],
        elapsed_s=1.4,
    )
    assert report.sections["services"].state is SectionState.COMPLETE
    assert report.scope == [ref]
    assert report.elapsed_s == 1.4


def test_service_status_row_and_health_row_frozen() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    row = ServiceStatusRow(
        service=ref,
        visibility=Visibility.PUBLIC,
        state=ServiceState.RUNNING,
        routing_label="https://api.example.test",
        url="https://api.example.test",
        containers=[ContainerRef(name="api-web-1", state="running", health="healthy", restart_count=0)],
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        row.state = ServiceState.EXITED  # type: ignore[misc]
    assert row.containers[0].name == "api-web-1"
    health_row = HealthRow(
        service=ref,
        result=HealthResult(
            state=HealthState.OK,
            source=ObservationSource.DIRECT_PROBE,
            observed_at=datetime.now(UTC),
        ),
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        health_row.result = None  # type: ignore[assignment,misc]


def test_resource_and_backup_rows_frozen() -> None:
    ref = ServiceRef(name="api", path=Path("services/public/api"), visibility=Visibility.PUBLIC)
    resource = ResourceRow(service=ref, container="api-web-1", mem_usage=100, mem_limit=200)
    with pytest.raises(dataclasses.FrozenInstanceError):
        resource.mem_usage = 1  # type: ignore[misc]
    assert resource.log_size is None
    assert resource.cpu_pct is None
    assert resource.disk is None
    backup = BackupRow(service=ref, snapshot_id="snap-1", age_s=12.0, size=1024)
    with pytest.raises(dataclasses.FrozenInstanceError):
        backup.snapshot_id = "other"  # type: ignore[misc]
    assert backup.created_at is None


def test_catalog_entry_and_catalog_frozen() -> None:
    entry = CatalogEntry(
        name="api",
        visibility=Visibility.PUBLIC,
        routing_label="https://api.example.test",
        path=Path("services/public/api"),
        manifest_path=Path("services/public/api/service.yml"),
        url="https://api.example.test",
        routes=[RoutingEntry(type=Routing.DOMAIN, domain="api.example.test")],
    )
    catalog = ServiceCatalog(observed_at=datetime.now(UTC), entries=[entry])
    with pytest.raises(dataclasses.FrozenInstanceError):
        catalog.entries = []  # type: ignore[misc]
    assert catalog.source is ObservationSource.FILESYSTEM
    assert entry.routes[0].domain == "api.example.test"


def test_dependency_info_and_environment_frozen() -> None:
    dependency = DependencyStatus(name="docker", available=True, version="5.0.0")
    with pytest.raises(dataclasses.FrozenInstanceError):
        dependency.available = False  # type: ignore[misc]
    assert dependency.note is None
    report = InfoReport(
        cli_version="2.0.0.dev",
        project_root=Path("/apps"),
        project_root_source=ProjectRootSource.MARKER,
        paths=InfoPaths(ops_config=Path("/apps/.ops-config.yml")),
        dependencies=[dependency],
        environment=EnvironmentFacts(term="xterm", containerized=False),
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        report.cli_version = "9.9.9"  # type: ignore[misc]
    assert report.project_root_source is ProjectRootSource.MARKER
    assert report.paths.user_config is None
    assert report.environment.ssl_verify is True


def test_adapter_models_frozen() -> None:
    route = CaddyRoute(domain="api.example.test", path="/", upstream="api-web:8000")
    with pytest.raises(dataclasses.FrozenInstanceError):
        route.domain = "other"  # type: ignore[misc]
    assert route.source_file is None
    info = MasterInfo(available=False, note="connection refused")
    with pytest.raises(dataclasses.FrozenInstanceError):
        info.available = True  # type: ignore[misc]
    assert info.compatible is None
    snapshot = HealthSnapshot(state=HealthState.OK, history="падает 12 мин", probe_match=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.history = "other"  # type: ignore[misc]
    assert snapshot.observed_at is None


def test_domain_module_imports_are_clean() -> None:
    source_path = Path(inspect.getfile(models))
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    assert roots.isdisjoint(FORBIDDEN_IMPORTS), (
        f"запрещённые импорты в {source_path.name}: {sorted(roots & FORBIDDEN_IMPORTS)}"
    )
