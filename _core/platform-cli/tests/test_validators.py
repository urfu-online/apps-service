"""Тесты ``core/validators`` (T8): реестр §3.4, проверки manifest/runtime/network/caddy.

Кейсы фикстур — из спеки §3.4/§9.4/§15.1 tech spec P2 и Приложения F
(instructor/urfu-forms/sentry/imap-proxy). Подавление findings не
предусмотрено: ignore-list — P5 (§15.2).
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from apps_platform.core import validators
from apps_platform.core.models import (
    CaddyRoute,
    CaddyRouteKind,
    CaddyRouteOrigin,
    ComposeFacts,
    ContainerFact,
    Finding,
    FindingLevel,
    ManifestIssue,
    Routing,
    RoutingEntry,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    Visibility,
)
from apps_platform.core.validators import CHECKS, Cost, make_finding
from apps_platform.core.validators import caddy as caddy_validators
from apps_platform.core.validators import manifest as manifest_validators
from apps_platform.core.validators import network as network_validators
from apps_platform.core.validators import runtime as runtime_validators

FORBIDDEN_IMPORTS = {"typer", "rich", "docker", "requests", "subprocess", "aiohttp", "os", "shutil", "yaml"}

#: Таблица §3.4 tech spec P2: check-id → (level, cost, in_problems).
EXPECTED_CHECKS: dict[str, tuple[FindingLevel, Cost, bool]] = {
    "manifest/missing": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/invalid-yaml": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/name-mismatch": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/visibility-dir": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/routing": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/routing-entry": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/health-endpoint": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/invalid-name": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/invalid-visibility": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/unknown-route-type": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/legacy-auto-subdomain-false": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/legacy-field-ignored": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/path-for-internal": (FindingLevel.ERROR, Cost.CHEAP, True),
    "manifest/path-shadow": (FindingLevel.WARNING, Cost.CHEAP, True),
    "manifest/unresolved-env": (FindingLevel.WARNING, Cost.CHEAP, True),
    "runtime/running": (FindingLevel.ERROR, Cost.CHEAP, True),
    "runtime/unhealthy": (FindingLevel.WARNING, Cost.CHEAP, False),
    "network/external": (FindingLevel.ERROR, Cost.CHEAP, False),
    "network/membership": (FindingLevel.ERROR, Cost.CHEAP, True),
    "caddy/duplicate-domain": (FindingLevel.ERROR, Cost.CHEAP, True),
    "caddy/orphan-route": (FindingLevel.WARNING, Cost.CHEAP, True),
    "platform/labels": (FindingLevel.NOTE, Cost.CHEAP, False),
}

#: Строгое подмножество ``problems`` (§15.1): без unhealthy/external/labels.
PROBLEMS_SUBSET = {
    "manifest/missing",
    "manifest/invalid-yaml",
    "manifest/name-mismatch",
    "manifest/visibility-dir",
    "manifest/routing",
    "manifest/routing-entry",
    "manifest/health-endpoint",
    "manifest/invalid-name",
    "manifest/invalid-visibility",
    "manifest/unknown-route-type",
    "manifest/legacy-auto-subdomain-false",
    "manifest/legacy-field-ignored",
    "manifest/path-for-internal",
    "manifest/path-shadow",
    "manifest/unresolved-env",
    "runtime/running",
    "network/membership",
    "caddy/duplicate-domain",
    "caddy/orphan-route",
}


def make_service(
    name: str = "api", *, visibility: Visibility = Visibility.PUBLIC, parent: str = "public"
) -> ServiceRef:
    return ServiceRef(name=name, path=Path(f"services/{parent}/{name}"), visibility=visibility)


def make_manifest(
    name: str = "api",
    *,
    visibility: Visibility = Visibility.PUBLIC,
    routing: list[RoutingEntry] | None = None,
    routing_none: bool = False,
    health_endpoint: str | None = None,
    backup_enabled: bool | None = None,
) -> ServiceManifest:
    return ServiceManifest(
        name=name,
        visibility=visibility,
        routing=routing,
        routing_none=routing_none,
        health_endpoint=health_endpoint,
        backup_enabled=backup_enabled,
    )


def make_route_entry(
    *,
    container_name: str | None = "api-web",
    internal_port: int | None = 8000,
    route_type: Routing = Routing.DOMAIN,
    domain: str = "api.example.com",
) -> RoutingEntry:
    return RoutingEntry(type=route_type, domain=domain, container_name=container_name, internal_port=internal_port)


def make_container(
    name: str = "api-web",
    *,
    state: str = "running",
    health: str | None = None,
    networks: dict[str, str] | None = None,
    compose_project: str | None = None,
    labels: dict[str, str] | None = None,
) -> ContainerFact:
    return ContainerFact(
        id=f"id-{name}",
        name=name,
        compose_project=compose_project,
        labels=dict(labels or {}),
        state=state,
        health=health,
        exit_code=None,
        restart_count=0,
        networks=dict(networks or {}),
        published_ports=[],
    )


def make_match(service: ServiceRef, containers: list[ContainerFact] | None = None) -> ServiceMatch:
    return ServiceMatch(service=service, containers=list(containers or []))


def make_route(
    domain: str = "api.example.com",
    *,
    path: str = "",
    upstream: str = "http://api-web:8000",
    source_file: Path | None = Path("conf.d/api.caddy"),
) -> CaddyRoute:
    return CaddyRoute(domain=domain, path=path, upstream=upstream, source_file=source_file)


class TestComposeFacts:
    """``ComposeFacts`` — мини-дополнение T8 к ``core/models.py`` для network-проверок."""

    def test_fields_and_defaults(self) -> None:
        facts = ComposeFacts(project="api", platform_network_external=True)
        assert facts.project == "api"
        assert facts.platform_network_external is True
        assert facts.present is True

    def test_frozen(self) -> None:
        facts = ComposeFacts(project="api", platform_network_external=True)
        with pytest.raises(AttributeError):
            facts.project = "other"  # type: ignore[misc]


class TestRegistry:
    """Реестр §3.4: состав, уровни, стоимость, флаг problems."""

    def test_each_check_id_present_exactly_once(self) -> None:
        assert set(CHECKS) == set(EXPECTED_CHECKS)
        assert len(CHECKS) == len(EXPECTED_CHECKS) == 22

    @pytest.mark.parametrize(("check_id", "expected"), sorted(EXPECTED_CHECKS.items()))
    def test_level_and_cost_match_spec_3_4(self, check_id: str, expected: tuple[FindingLevel, Cost, bool]) -> None:
        spec = CHECKS[check_id]
        assert (spec.level, spec.cost, spec.in_problems) == expected

    def test_problems_subset_is_strict_15_1(self) -> None:
        assert {check_id for check_id, spec in CHECKS.items() if spec.in_problems} == PROBLEMS_SUBSET
        assert CHECKS["runtime/unhealthy"].in_problems is False
        assert CHECKS["network/external"].in_problems is False
        assert CHECKS["platform/labels"].in_problems is False

    def test_cost_values_are_machine_readable(self) -> None:
        assert [cost.value for cost in Cost] == ["cheap", "medium", "expensive"]
        assert all(spec.cost is Cost.CHEAP for spec in CHECKS.values())


class TestMakeFinding:
    """``make_finding``: уровень из реестра, явный override для особых случаев."""

    def test_level_comes_from_registry(self) -> None:
        finding = make_finding("runtime/running", object="api-web", message="не запущен")
        assert finding.level is FindingLevel.ERROR
        assert finding.check == "runtime/running"
        assert finding.service is None
        assert finding.fix is None

    def test_explicit_level_overrides_registry(self) -> None:
        finding = make_finding(
            "manifest/routing", level=FindingLevel.NOTE, object="service.yml", message="routing: none"
        )
        assert finding.level is FindingLevel.NOTE


class TestManifestCheck:
    """``manifest/*`` (§15.2): срабатывание и негативные кейсы каждого check-id."""

    def test_missing_manifest(self) -> None:
        service = make_service()
        findings = manifest_validators.check(service, None)
        assert len(findings) == 1
        finding = findings[0]
        assert finding.check == "manifest/missing"
        assert finding.level is FindingLevel.ERROR
        assert finding.fix is None
        assert finding.service == service
        assert finding.object.endswith("service.yml")

    def test_missing_negative(self) -> None:
        findings = manifest_validators.check(make_service(), make_manifest(routing=[make_route_entry()]))
        assert [finding.check for finding in findings] == []

    def test_invalid_yaml(self) -> None:
        findings = manifest_validators.check(
            make_service(), None, yaml_error="line 3: mapping values are not allowed\n  here"
        )
        assert len(findings) == 1
        finding = findings[0]
        assert finding.check == "manifest/invalid-yaml"
        assert finding.level is FindingLevel.ERROR
        assert finding.fix is None
        assert "mapping values" in finding.message
        assert "\n" not in finding.message

    def test_invalid_yaml_negative(self) -> None:
        findings = manifest_validators.check(
            make_service(), make_manifest(routing=[make_route_entry()]), yaml_error=None
        )
        assert [finding.check for finding in findings] == []

    def test_name_mismatch(self) -> None:
        findings = manifest_validators.check(make_service("api"), make_manifest("other", routing=[make_route_entry()]))
        assert [finding.check for finding in findings] == ["manifest/name-mismatch"]
        assert findings[0].level is FindingLevel.ERROR
        assert findings[0].fix is None

    def test_name_mismatch_negative(self) -> None:
        findings = manifest_validators.check(make_service("api"), make_manifest("api", routing=[make_route_entry()]))
        assert [finding.check for finding in findings] == []

    def test_visibility_dir_mismatch_has_two_variants_and_risky_mv(self) -> None:
        service = make_service("legacy", visibility=Visibility.INTERNAL, parent="internal")
        manifest = make_manifest("legacy", visibility=Visibility.PUBLIC, routing=[make_route_entry()])
        findings = manifest_validators.check(service, manifest)
        assert [finding.check for finding in findings] == ["manifest/visibility-dir"]
        finding = findings[0]
        assert finding.level is FindingLevel.ERROR
        fix = finding.fix
        assert fix is not None
        assert "переместить каталог" in fix.description
        assert "изменить visibility" in fix.description
        assert fix.commands == (("mv", "services/internal/legacy", "services/public/legacy"),)
        assert fix.risky is True

    def test_visibility_dir_mismatch_negative(self) -> None:
        findings = manifest_validators.check(make_service(), make_manifest(routing=[make_route_entry()]))
        assert [finding.check for finding in findings] == []

    def test_visibility_dir_core_and_internal_are_equivalent(self) -> None:
        """ADR-008 §3: для _core + internal расхождения нет."""
        service = ServiceRef(name="master", path=Path("_core/master"), visibility=Visibility.CORE)
        manifest = make_manifest("master", visibility=Visibility.INTERNAL, routing=[make_route_entry()])
        assert manifest_validators.check(service, manifest) == []

    def test_visibility_dir_core_to_services_target(self) -> None:
        service = ServiceRef(name="master", path=Path("_core/master"), visibility=Visibility.CORE)
        manifest = make_manifest("master", visibility=Visibility.PUBLIC, routing=[make_route_entry()])
        findings = manifest_validators.check(service, manifest)
        assert [finding.check for finding in findings] == ["manifest/visibility-dir"]
        fix = findings[0].fix
        assert fix is not None
        assert fix.commands == (("mv", "_core/master", "services/public/master"),)

    def test_routing_field_missing_is_warning_with_hint(self) -> None:
        findings = manifest_validators.check(make_service(), make_manifest(routing=None))
        routing_findings = [finding for finding in findings if finding.check == "manifest/routing"]
        assert len(routing_findings) == 1
        finding = routing_findings[0]
        assert finding.level is FindingLevel.WARNING
        assert finding.fix is not None
        assert finding.fix.description == "задайте routing: none, если сервис без HTTP-роутинга"
        assert finding.fix.commands == ()

    def test_routing_field_missing_negative(self) -> None:
        manifest = make_manifest(routing=[make_route_entry()])
        findings = manifest_validators.check(make_service(), manifest)
        assert [finding.check for finding in findings] == []

    def test_routing_empty_list_is_warning(self) -> None:
        findings = manifest_validators.check(make_service(), make_manifest(routing=[]))
        routing_findings = [finding for finding in findings if finding.check == "manifest/routing"]
        assert len(routing_findings) == 1
        assert routing_findings[0].level is FindingLevel.WARNING

    def test_routing_none_is_note(self) -> None:
        findings = manifest_validators.check(make_service("imap-proxy"), make_manifest("imap-proxy", routing_none=True))
        assert [finding.check for finding in findings] == ["manifest/routing"]
        finding = findings[0]
        assert finding.level is FindingLevel.NOTE
        assert finding.fix is None
        assert "routing: none" in finding.message

    def test_path_routing_entry_without_domain_is_finding(self) -> None:
        """T5: path-запись без domain → finding manifest/routing-entry."""
        entry = RoutingEntry(type=Routing.PATH, path="/bridges/vk", container_name="vk-bridge", internal_port=8080)
        findings = manifest_validators.check(make_service("support"), make_manifest("support", routing=[entry]))
        entry_findings = [finding for finding in findings if finding.check == "manifest/routing-entry"]
        assert len(entry_findings) == 1
        assert "domain" in entry_findings[0].message

    def test_path_routing_entry_valid(self) -> None:
        """T5: корректная path-запись (с domain) findings не даёт."""
        entry = RoutingEntry(
            type=Routing.PATH,
            domain="help.example.test",
            path="/bridges/vk",
            container_name="vk-bridge",
            internal_port=8080,
        )
        findings = manifest_validators.check(
            make_service("support"),
            make_manifest("support", routing=[make_route_entry(domain="help.example.test"), entry]),
        )
        assert [finding.check for finding in findings] == []

    def test_path_routing_entry_orphan_domain_is_finding(self) -> None:
        entry = RoutingEntry(
            type=Routing.PATH,
            domain="orphan.example.test",
            path="/bridges/vk",
            container_name="vk-bridge",
            internal_port=8080,
        )
        findings = manifest_validators.check(
            make_service("support"),
            make_manifest("support", routing=[make_route_entry(domain="help.example.test"), entry]),
        )
        entry_findings = [finding for finding in findings if finding.check == "manifest/routing-entry"]
        assert len(entry_findings) == 1
        assert "domain-маршрута" in entry_findings[0].message

    def test_path_routing_entry_for_internal_is_finding(self) -> None:
        path_entry = RoutingEntry(
            type=Routing.PATH,
            domain="api.example.com",
            path="/bridge",
            container_name="bridge",
            internal_port=8080,
        )
        findings = manifest_validators.check(
            make_service("bridge", visibility=Visibility.INTERNAL, parent="internal"),
            make_manifest(
                "bridge",
                visibility=Visibility.INTERNAL,
                routing=[make_route_entry(), path_entry],
            ),
        )
        assert [finding.check for finding in findings] == ["manifest/path-for-internal"]
        assert findings[0].level is FindingLevel.ERROR

    def test_path_shadow_is_warning_without_dropping(self) -> None:
        first = RoutingEntry(
            type=Routing.PATH,
            domain="api.example.com",
            path="/api",
            container_name="api-bridge",
            internal_port=8080,
        )
        nested = RoutingEntry(
            type=Routing.PATH,
            domain="api.example.com",
            path="/api/v2",
            container_name="api-bridge-v2",
            internal_port=8080,
        )
        findings = manifest_validators.check(
            make_service("api"),
            make_manifest("api", routing=[make_route_entry(), first, nested]),
        )
        assert [finding.check for finding in findings] == ["manifest/path-shadow"]
        assert findings[0].level is FindingLevel.WARNING

    def test_unresolved_env_is_warning_without_raw_placeholder(self) -> None:
        manifest = ServiceManifest(
            name="api",
            visibility=Visibility.PUBLIC,
            routing=[make_route_entry(domain="${API_HOST}")],
            unresolved_env=("API_HOST",),
        )
        findings = manifest_validators.check(make_service("api"), manifest)
        assert [finding.check for finding in findings] == ["manifest/unresolved-env"]
        assert findings[0].level is FindingLevel.WARNING
        assert "API_HOST" in findings[0].message
        assert "${" not in findings[0].message

    def test_issue_codes_are_preserved(self) -> None:
        service = make_service("api")
        invalid_name = ManifestIssue(ref=service, code="invalid-name", detail="поле name отсутствует")
        invalid_visibility = ManifestIssue(ref=service, code="invalid-visibility", detail="поле visibility вне набора")
        invalid_routing = ManifestIssue(ref=service, code="invalid-routing", detail="routing не список")

        name_findings = manifest_validators.check(service, None, issue=invalid_name)
        assert [finding.check for finding in name_findings] == ["manifest/invalid-name"]
        assert "name" in name_findings[0].message

        visibility_findings = manifest_validators.check(service, None, issue=invalid_visibility)
        assert [finding.check for finding in visibility_findings] == ["manifest/invalid-visibility"]

        routing_findings = manifest_validators.check(service, None, issue=invalid_routing)
        assert [finding.check for finding in routing_findings] == ["manifest/routing-entry"]
        assert "не список" in routing_findings[0].message

    def test_routing_none_negative(self) -> None:
        manifest = make_manifest(routing=[make_route_entry()])
        findings = manifest_validators.check(make_service(), manifest)
        assert [finding.check for finding in findings] == []

    def test_routing_entry_missing_container_name(self) -> None:
        manifest = make_manifest(routing=[make_route_entry(container_name=None)])
        findings = manifest_validators.check(make_service(), manifest)
        assert [finding.check for finding in findings] == ["manifest/routing-entry"]
        assert findings[0].level is FindingLevel.ERROR
        assert "container_name" in findings[0].message
        assert findings[0].object == "routing[0]"
        assert findings[0].fix is not None

    def test_routing_entry_missing_internal_port(self) -> None:
        manifest = make_manifest(routing=[make_route_entry(internal_port=None)])
        findings = manifest_validators.check(make_service(), manifest)
        assert [finding.check for finding in findings] == ["manifest/routing-entry"]
        assert "internal_port" in findings[0].message

    def test_routing_entry_reports_both_fields_once(self) -> None:
        manifest = make_manifest(routing=[make_route_entry(container_name=None, internal_port=None)])
        findings = manifest_validators.check(make_service(), manifest)
        assert len(findings) == 1
        assert "container_name" in findings[0].message
        assert "internal_port" in findings[0].message

    def test_routing_entry_negative(self) -> None:
        manifest = make_manifest(routing=[make_route_entry()])
        findings = manifest_validators.check(make_service(), manifest)
        assert [finding.check for finding in findings] == []

    def test_health_endpoint_not_a_path(self) -> None:
        findings = manifest_validators.check(
            make_service(), make_manifest(routing=[make_route_entry()], health_endpoint="health")
        )
        assert [finding.check for finding in findings] == ["manifest/health-endpoint"]
        finding = findings[0]
        assert finding.level is FindingLevel.WARNING
        assert finding.fix is not None
        assert "health.endpoint" in finding.fix.description

    def test_health_endpoint_negative(self) -> None:
        for endpoint in ("/health", "/healthz", None):
            findings = manifest_validators.check(
                make_service(), make_manifest(routing=[make_route_entry()], health_endpoint=endpoint)
            )
            assert [finding.check for finding in findings] == []

    def test_valid_manifest_gives_no_findings(self) -> None:
        service = make_service()
        manifest = make_manifest(routing=[make_route_entry()], health_endpoint="/health", backup_enabled=True)
        assert manifest_validators.check(service, manifest) == []


class TestRuntimeCheck:
    """``runtime/*`` (§15.2): контейнеры сервиса."""

    def test_stopped_container(self) -> None:
        match = make_match(
            make_service(), [make_container("api-web", state="exited", labels={"platform.service": "api"})]
        )
        findings = runtime_validators.check(match)
        assert [finding.check for finding in findings] == ["runtime/running"]
        finding = findings[0]
        assert finding.level is FindingLevel.ERROR
        assert finding.object == "api-web"
        fix = finding.fix
        assert fix is not None
        assert fix.commands == (("docker", "compose", "-f", "services/public/api/docker-compose.yml", "up", "-d"),)
        assert fix.risky is False
        assert fix.root_cause is None

    def test_restarting_container(self) -> None:
        match = make_match(
            make_service(), [make_container("api-web", state="restarting", labels={"platform.service": "api"})]
        )
        assert [finding.check for finding in runtime_validators.check(match)] == ["runtime/running"]

    def test_stopped_container_negative(self) -> None:
        match = make_match(
            make_service(), [make_container("api-web", state="running", labels={"platform.service": "api"})]
        )
        assert runtime_validators.check(match) == []

    def test_unhealthy_container(self) -> None:
        match = make_match(
            make_service(), [make_container("api-web", health="unhealthy", labels={"platform.service": "api"})]
        )
        findings = runtime_validators.check(match)
        assert [finding.check for finding in findings] == ["runtime/unhealthy"]
        finding = findings[0]
        assert finding.level is FindingLevel.WARNING
        fix = finding.fix
        assert fix is not None
        assert fix.commands == (("platform2", "service", "logs", "api"),)
        assert CHECKS["runtime/unhealthy"].in_problems is False

    def test_unhealthy_negative(self) -> None:
        for health in ("healthy", "starting", None):
            match = make_match(
                make_service(), [make_container("api-web", health=health, labels={"platform.service": "api"})]
            )
            assert runtime_validators.check(match) == []

    def test_service_without_containers_gives_no_findings(self) -> None:
        assert runtime_validators.check(make_match(make_service())) == []

    def test_stopped_and_unhealthy_are_separate_findings(self) -> None:
        match = make_match(
            make_service(),
            [
                make_container("api-web", state="exited", health="unhealthy", labels={"platform.service": "api"}),
                make_container("api-worker", state="running", health="unhealthy", labels={"platform.service": "api"}),
            ],
        )
        checks = [finding.check for finding in runtime_validators.check(match)]
        assert checks == ["runtime/running", "runtime/unhealthy", "runtime/unhealthy"]

    def test_missing_platform_labels_is_note(self) -> None:
        match = make_match(make_service(), [make_container("api-web", labels={})])
        findings = runtime_validators.check(match)
        assert [finding.check for finding in findings] == ["platform/labels"]
        finding = findings[0]
        assert finding.level is FindingLevel.NOTE
        assert "platform.*" in finding.message
        assert finding.fix is not None
        assert finding.fix.commands == ()
        assert CHECKS["platform/labels"].in_problems is False

    def test_missing_platform_labels_negative(self) -> None:
        match = make_match(make_service(), [make_container("api-web", labels={"platform.service": "api"})])
        assert runtime_validators.check(match) == []

    def test_partial_platform_labels_are_ok(self) -> None:
        match = make_match(
            make_service(),
            [
                make_container("api-web", labels={"platform.service": "api"}),
                make_container("api-worker", labels={}),
            ],
        )
        assert runtime_validators.check(match) == []

    def test_non_platform_labels_do_not_count(self) -> None:
        match = make_match(make_service(), [make_container("api-web", labels={"com.docker.compose.project": "api"})])
        assert [finding.check for finding in runtime_validators.check(match)] == ["platform/labels"]


class TestNetworkCheck:
    """``network/*`` (§15.2): compose-объявление и членство контейнеров."""

    def test_external_missing_with_offender(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"default": "172.18.0.5"})])
        compose = ComposeFacts(project="api", platform_network_external=False)
        findings = network_validators.check(match, compose)
        checks = [finding.check for finding in findings]
        assert checks == ["network/external", "network/membership"]
        external = findings[0]
        assert external.level is FindingLevel.ERROR
        assert external.object == "docker-compose.yml"
        assert external.fix is not None
        assert external.fix.root_cause is not None
        assert "platform_network" in external.fix.root_cause
        assert external.fix.commands == (("docker", "network", "connect", "platform_network", "api-web"),)
        assert external.fix.risky is True

    def test_external_missing_without_offenders_has_no_risky_command(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"platform_network": "172.19.0.2"})])
        compose = ComposeFacts(project="api", platform_network_external=False)
        findings = network_validators.check(match, compose)
        assert [finding.check for finding in findings] == ["network/external"]
        fix = findings[0].fix
        assert fix is not None
        assert fix.commands == ()
        assert fix.risky is False

    def test_external_negative(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"platform_network": "172.19.0.2"})])
        compose = ComposeFacts(project="api", platform_network_external=True)
        assert network_validators.check(match, compose) == []

    def test_external_absent_compose_gives_no_finding(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"default": "172.18.0.5"})])
        compose = ComposeFacts(project="api", platform_network_external=False, present=False)
        findings = network_validators.check(match, compose)
        assert [finding.check for finding in findings] == ["network/membership"]

    def test_membership_fix_contains_root_cause(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"default": "172.18.0.5"})])
        compose = ComposeFacts(project="api", platform_network_external=True)
        findings = network_validators.check(match, compose)
        assert [finding.check for finding in findings] == ["network/membership"]
        finding = findings[0]
        assert finding.level is FindingLevel.ERROR
        assert finding.object == "api-web"
        assert "не в platform_network" in finding.message
        fix = finding.fix
        assert fix is not None
        assert fix.root_cause is not None
        assert "docker-compose.yml" in fix.root_cause
        assert "временное средство" in fix.root_cause
        assert fix.commands == (("docker", "network", "connect", "platform_network", "api-web"),)
        assert fix.risky is True

    def test_membership_negative(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={"platform_network": "172.19.0.2"})])
        compose = ComposeFacts(project="api", platform_network_external=True)
        assert network_validators.check(match, compose) == []

    def test_membership_without_network_facts_is_skipped(self) -> None:
        match = make_match(make_service(), [make_container("api-web", networks={})])
        compose = ComposeFacts(project="api", platform_network_external=True)
        assert network_validators.check(match, compose) == []


class TestCaddyCheck:
    """``caddy/*`` (§15.2): дубли доменов, маршруты без бэкенда."""

    def test_duplicate_domain_same_path(self) -> None:
        routes = [
            make_route("api.example.com", source_file=Path("conf.d/api.caddy")),
            make_route("api.example.com", upstream="http://other:8000", source_file=Path("conf.d/other.caddy")),
        ]
        findings = caddy_validators.check(routes, [make_service("api"), make_service("other")])
        assert [finding.check for finding in findings] == ["caddy/duplicate-domain"]
        finding = findings[0]
        assert finding.level is FindingLevel.ERROR
        assert finding.object == "api.example.com"
        assert "2" in finding.message
        assert finding.fix is None
        assert finding.service is None

    def test_duplicate_domain_attributed_to_single_service(self) -> None:
        routes = [
            make_route("api.example.com", source_file=Path("conf.d/api.caddy")),
            make_route("api.example.com", upstream="http://api-worker:8000", source_file=Path("conf.d/api_port.caddy")),
        ]
        findings = caddy_validators.check(routes, [make_service("api")])
        assert findings[0].service == make_service("api")

    def test_duplicate_domain_negative_different_domains(self) -> None:
        routes = [make_route("api.example.com"), make_route("other.example.com")]
        assert caddy_validators.check(routes, []) == []

    def test_duplicate_domain_negative_different_paths(self) -> None:
        routes = [
            make_route("apps.example.com", path="/api", source_file=Path("conf.d/_subfolder_apps.caddy")),
            make_route("apps.example.com", path="/other", source_file=Path("conf.d/_subfolder_apps.caddy")),
        ]
        assert caddy_validators.check(routes, []) == []

    def test_duplicate_domain_empty_and_root_path_are_same(self) -> None:
        routes = [make_route("api.example.com", path=""), make_route("api.example.com", path="/")]
        checks = [finding.check for finding in caddy_validators.check(routes, [])]
        assert checks == ["caddy/duplicate-domain"]

    def test_orphan_route_without_upstream(self) -> None:
        routes = [make_route("api.example.com", upstream="")]
        findings = caddy_validators.check(routes, [make_service("api")])
        assert [finding.check for finding in findings] == ["caddy/orphan-route"]
        finding = findings[0]
        assert finding.level is FindingLevel.WARNING
        assert finding.object == "api.example.com"
        assert finding.fix is not None
        assert finding.fix.commands == ()
        assert finding.service == make_service("api")

    def test_orphan_route_blank_upstream(self) -> None:
        routes = [make_route("api.example.com", upstream="   ")]
        checks = [finding.check for finding in caddy_validators.check(routes, [])]
        assert checks == ["caddy/orphan-route"]

    def test_orphan_route_negative(self) -> None:
        routes = [make_route("api.example.com", upstream="http://api-web:8000")]
        assert caddy_validators.check(routes, [make_service("api")]) == []

    def test_orphan_route_shared_subfolder_file_is_not_attributed(self) -> None:
        routes = [
            make_route("apps.example.com", path="/x", upstream="", source_file=Path("conf.d/_subfolder_apps.caddy"))
        ]
        findings = caddy_validators.check(routes, [make_service("api")])
        assert findings[0].service is None

    def test_orphan_route_without_source_file_is_not_attributed(self) -> None:
        routes = [make_route("api.example.com", upstream="", source_file=None)]
        findings = caddy_validators.check(routes, [make_service("api")])
        assert findings[0].service is None

    def test_synthetic_site_is_not_orphan_route(self) -> None:
        """M7: synthetic site (обёртка handle-маршрутов) не даёт ложный orphan-route."""
        routes = [
            CaddyRoute(
                domain="apps.example.com",
                path="",
                upstream="",
                source_file=Path("conf.d/_subfolder_apps.example.com.caddy"),
                origin=CaddyRouteOrigin.SYNTHETIC,
                kind=CaddyRouteKind.SYNTHETIC_SITE,
            ),
            make_route(
                "apps.example.com",
                path="/admin/*",
                upstream="http://master:8001",
                source_file=Path("conf.d/_subfolder_apps.example.com.caddy"),
            ),
        ]
        assert caddy_validators.check(routes, [make_service("master")]) == []

    def test_synthetic_site_is_not_duplicate_domain(self) -> None:
        synthetic = [
            CaddyRoute(
                domain="apps.example.com",
                path="",
                upstream="",
                origin=CaddyRouteOrigin.SYNTHETIC,
                kind=CaddyRouteKind.SYNTHETIC_SITE,
            )
            for _ in range(2)
        ]
        assert caddy_validators.check(synthetic, []) == []


class TestDomainBoundary:
    """Принципы §14 tech spec P2: домен чистый, подавления нет."""

    @pytest.mark.parametrize(
        "module",
        [validators, manifest_validators, runtime_validators, network_validators, caddy_validators],
    )
    def test_validator_module_imports_are_clean(self, module: object) -> None:
        source_path = Path(inspect.getfile(module))
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
        assert not (roots & FORBIDDEN_IMPORTS), (
            f"запрещённые импорты в {source_path.name}: {sorted(roots & FORBIDDEN_IMPORTS)}"
        )

    @pytest.mark.parametrize(
        "module",
        [validators, manifest_validators, runtime_validators, network_validators, caddy_validators],
    )
    def test_validator_module_has_no_io_calls_or_output(self, module: object) -> None:
        source_path = Path(inspect.getfile(module))
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        calls = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"print", "open"}
        }
        assert not calls, f"запрещённые вызовы (I/O/вывод) в {source_path.name}: {sorted(calls)}"

    def test_no_suppression_mechanism(self) -> None:
        finding = make_finding("manifest/missing", object="service.yml", message="нет манифеста")
        assert not hasattr(finding, "suppressed")
        for check in (
            manifest_validators.check,
            runtime_validators.check,
            network_validators.check,
            caddy_validators.check,
        ):
            parameters = set(inspect.signature(check).parameters)
            assert not {name for name in parameters if "ignore" in name or "suppress" in name}

    def test_all_fixes_use_argv_arrays_never_shell_strings(self) -> None:
        manifest = make_manifest(
            "legacy",
            visibility=Visibility.PUBLIC,
            routing=[make_route_entry(container_name=None)],
            health_endpoint="health",
        )
        service = make_service("legacy", visibility=Visibility.INTERNAL, parent="internal")
        manifest_findings = manifest_validators.check(service, manifest)
        runtime_findings = runtime_validators.check(
            make_match(make_service(), [make_container("api-web", state="exited", health="unhealthy")])
        )
        network_findings = network_validators.check(
            make_match(make_service(), [make_container("api-web", networks={"default": "172.18.0.5"})]),
            ComposeFacts(project="api", platform_network_external=False),
        )
        caddy_findings = caddy_validators.check([make_route("api.example.com", upstream="")], [make_service()])

        findings: list[Finding] = [*manifest_findings, *runtime_findings, *network_findings, *caddy_findings]
        assert findings
        for finding in findings:
            if finding.fix is None:
                continue
            for command in finding.fix.commands:
                assert isinstance(command, tuple)
                assert command
                assert all(isinstance(part, str) and part for part in command)
                assert not (len(command) == 1 and " " in command[0]), (
                    "команда должна быть argv-массивом, не строкой shell"
                )
