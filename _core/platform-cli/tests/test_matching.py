"""Тесты core/matching.py (T2): сопоставление §11.6.1 и агрегация ServiceState §4.2.

Кейсы имён/меток — из фикстур прода Прил. F.2 (urfu_forms_backend,
course-archive-explorer-frontend-1, support-zammad-web и др.).
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Mapping
from pathlib import Path

import pytest

from apps_platform.core import matching
from apps_platform.core.matching import (
    CRASH_LOOP_RESTARTS,
    aggregate_service_state,
    match_containers,
    matches_service_name,
)
from apps_platform.core.models import (
    ContainerFact,
    ServiceMatch,
    ServiceRef,
    ServiceState,
    Visibility,
)

FORBIDDEN_IMPORTS = {"typer", "rich", "docker", "requests", "subprocess", "aiohttp"}


def make_container(
    name: str,
    *,
    compose_project: str | None = None,
    labels: Mapping[str, str] | None = None,
    state: str = "running",
    health: str | None = None,
    restart_count: int = 0,
    exit_code: int | None = None,
) -> ContainerFact:
    return ContainerFact(
        id=f"id-{name}",
        name=name,
        compose_project=compose_project,
        labels=dict(labels or {}),
        state=state,
        health=health,
        exit_code=exit_code,
        restart_count=restart_count,
        networks={},
        published_ports=[],
    )


def make_service(name: str) -> ServiceRef:
    return ServiceRef(name=name, path=Path(f"services/public/{name}"), visibility=Visibility.PUBLIC)


PROD_SERVICE_NAMES = ("caddy", "master", "support", "urfu-forms", "course-archive-explorer", "imap-proxy")


class TestMatchesServiceName:
    """Эвристика имён v1 (шаг 3): нормализация, индекс, префиксы compose (§11.6.1)."""

    @pytest.mark.parametrize(
        ("container_name", "service_name"),
        [
            ("urfu_forms_backend", "urfu-forms"),
            ("course-archive-explorer-frontend-1", "course-archive-explorer"),
            ("support-zammad-web", "support"),
        ],
    )
    def test_spec_11_6_1_cases(self, container_name: str, service_name: str) -> None:
        assert matches_service_name(container_name, service_name) is True

    @pytest.mark.parametrize(
        ("container_name", "service_name"),
        [
            ("caddy", "caddy"),
            ("caddy-frontend-1", "caddy"),
            ("caddy_db_1", "caddy"),
            ("platform-caddy", "caddy"),
            ("backup_support_1", "support"),
            ("course-archive-explorer-backend-1", "course-archive-explorer"),
        ],
    )
    def test_v1_parity(self, container_name: str, service_name: str) -> None:
        assert matches_service_name(container_name, service_name) is True

    @pytest.mark.parametrize(
        ("container_name", "service_name"),
        [
            ("unrelated-container", "caddy"),
            ("unrelated-container", "support"),
            ("caddy", "master"),
            ("master", "caddy"),
        ],
    )
    def test_no_match(self, container_name: str, service_name: str) -> None:
        assert matches_service_name(container_name, service_name) is False

    def test_underscores_and_dashes_equivalent(self) -> None:
        assert matches_service_name("my_svc_web", "my-svc") is True
        assert matches_service_name("my-svc-web", "my_svc") is True

    def test_index_suffix_stripped(self) -> None:
        assert matches_service_name("support-1", "support") is True
        assert matches_service_name("course-archive-explorer-1", "course-archive-explorer") is True


class TestMatchContainers:
    """Сопоставление контейнер ↔ сервис: шаги 1–3, приоритеты, без переназначения."""

    def test_prod_inventory_f2_heuristic_only(self) -> None:
        services = [make_service(name) for name in PROD_SERVICE_NAMES]
        containers = [
            make_container("caddy"),
            make_container("master"),
            make_container("support-zammad-web"),
            make_container("support-zammad-worker-1"),
            make_container("support-vk-bridge-1"),
            make_container("support-postgres-1"),
            make_container("support-redis-1"),
            make_container("support-elasticsearch-1"),
            make_container("urfu_forms_backend"),
            make_container("urfu_forms_frontend"),
            make_container("urfu_forms_postgres"),
            make_container("course-archive-explorer-frontend-1"),
            make_container("course-archive-explorer-backend-1"),
            make_container("imap-proxy-1"),
        ]
        matches, unmatched = match_containers(containers, services)
        assert unmatched == []
        assert {match.service.name: [c.name for c in match.containers] for match in matches} == {
            "caddy": ["caddy"],
            "master": ["master"],
            "support": [
                "support-zammad-web",
                "support-zammad-worker-1",
                "support-vk-bridge-1",
                "support-postgres-1",
                "support-redis-1",
                "support-elasticsearch-1",
            ],
            "urfu-forms": ["urfu_forms_backend", "urfu_forms_frontend", "urfu_forms_postgres"],
            "course-archive-explorer": [
                "course-archive-explorer-frontend-1",
                "course-archive-explorer-backend-1",
            ],
            "imap-proxy": ["imap-proxy-1"],
        }

    @pytest.mark.parametrize(
        ("container_name", "expected_service"),
        [
            ("urfu_forms_backend", "urfu-forms"),
            ("course-archive-explorer-frontend-1", "course-archive-explorer"),
            ("support-zammad-web", "support"),
        ],
    )
    def test_heuristic_fixtures_without_labels(self, container_name: str, expected_service: str) -> None:
        services = [make_service(name) for name in PROD_SERVICE_NAMES]
        matches, unmatched = match_containers([make_container(container_name)], services)
        assert unmatched == []
        owners = [match.service.name for match in matches if match.containers]
        assert owners == [expected_service]

    def test_step1_compose_project(self) -> None:
        services = [make_service("imap-proxy")]
        matches, unmatched = match_containers([make_container("odd-name", compose_project="imap-proxy")], services)
        assert unmatched == []
        assert [c.name for c in matches[0].containers] == ["odd-name"]

    def test_step2_platform_service_label(self) -> None:
        services = [make_service("imap-proxy")]
        container = make_container("odd-name", labels={"platform.service": "imap-proxy"})
        matches, unmatched = match_containers([container], services)
        assert unmatched == []
        assert [c.name for c in matches[0].containers] == ["odd-name"]

    def test_compose_project_beats_label(self) -> None:
        services = [make_service("support"), make_service("urfu-forms")]
        container = make_container(
            "whatever-1",
            compose_project="urfu-forms",
            labels={"platform.service": "support"},
        )
        matches, _ = match_containers([container], services)
        by_name = {match.service.name: match for match in matches}
        assert [c.name for c in by_name["urfu-forms"].containers] == ["whatever-1"]
        assert by_name["support"].containers == []

    def test_label_beats_heuristic(self) -> None:
        services = [make_service("support"), make_service("imap-proxy")]
        container = make_container("support-zammad-web", labels={"platform.service": "imap-proxy"})
        matches, _ = match_containers([container], services)
        by_name = {match.service.name: match for match in matches}
        assert [c.name for c in by_name["imap-proxy"].containers] == ["support-zammad-web"]
        assert by_name["support"].containers == []

    def test_early_step_assignment_is_not_reassigned(self) -> None:
        services = [make_service("master"), make_service("support"), make_service("urfu-forms")]
        container = make_container(
            "master-backup",
            compose_project="support",
            labels={"platform.service": "urfu-forms"},
        )
        matches, unmatched = match_containers([container], services)
        assert unmatched == []
        by_name = {match.service.name: match for match in matches}
        assert [c.name for c in by_name["support"].containers] == ["master-backup"]
        assert by_name["master"].containers == []
        assert by_name["urfu-forms"].containers == []

    def test_container_fitting_two_services_not_split(self) -> None:
        services = [make_service("support"), make_service("support-zammad")]
        matches, unmatched = match_containers([make_container("support-zammad-web")], services)
        assert unmatched == []
        assert [match.service.name for match in matches] == ["support", "support-zammad"]
        assert [c.name for c in matches[0].containers] == ["support-zammad-web"]
        assert matches[1].containers == []
        assert sum(len(match.containers) for match in matches) == 1

    def test_unmatched_containers_do_not_create_services(self) -> None:
        services = [make_service(name) for name in PROD_SERVICE_NAMES]
        matches, unmatched = match_containers([make_container("unrelated-container")], services)
        assert [c.name for c in unmatched] == ["unrelated-container"]
        assert [match.service.name for match in matches] == list(PROD_SERVICE_NAMES)
        assert all(match.containers == [] for match in matches)

    def test_service_without_containers_kept_with_empty_list(self) -> None:
        services = [make_service("caddy"), make_service("sentry")]
        matches, unmatched = match_containers([make_container("caddy", compose_project="caddy")], services)
        assert unmatched == []
        assert [match.service.name for match in matches] == ["caddy", "sentry"]
        assert [c.name for c in matches[0].containers] == ["caddy"]
        assert matches[1].containers == []

    def test_multi_container_service_preserves_input_order(self) -> None:
        services = [make_service("support")]
        containers = [
            make_container("support-zammad-web", compose_project="support"),
            make_container("support-redis-1"),
            make_container("support-postgres-1"),
        ]
        matches, unmatched = match_containers(containers, services)
        assert unmatched == []
        assert [c.name for c in matches[0].containers] == [
            "support-zammad-web",
            "support-redis-1",
            "support-postgres-1",
        ]

    def test_returns_match_per_service_in_order(self) -> None:
        services = [make_service("master"), make_service("caddy")]
        matches, _ = match_containers([], services)
        assert all(isinstance(match, ServiceMatch) for match in matches)
        assert [match.service.name for match in matches] == ["master", "caddy"]


class TestAggregateServiceState:
    """Агрегация ServiceState по таблице §4.2: все переходы и приоритеты."""

    def test_no_containers_not_deployed(self) -> None:
        assert aggregate_service_state([]) == (ServiceState.NOT_DEPLOYED, None)

    def test_crash_loop_threshold(self) -> None:
        assert aggregate_service_state([make_container("a", restart_count=CRASH_LOOP_RESTARTS)]) == (
            ServiceState.CRASH_LOOP,
            None,
        )
        assert aggregate_service_state([make_container("a", restart_count=4), make_container("b")]) == (
            ServiceState.RUNNING,
            None,
        )

    def test_unhealthy(self) -> None:
        assert aggregate_service_state([make_container("a", health="unhealthy")]) == (ServiceState.UNHEALTHY, None)

    def test_restarting(self) -> None:
        assert aggregate_service_state([make_container("a", state="restarting")]) == (ServiceState.RESTARTING, None)

    def test_starting(self) -> None:
        assert aggregate_service_state([make_container("a", health="starting")]) == (ServiceState.STARTING, None)

    @pytest.mark.parametrize(
        "states",
        [
            ["exited"],
            ["exited", "exited"],
            ["exited", "created"],
            ["created"],
        ],
    )
    def test_exited(self, states: list[str]) -> None:
        containers = [make_container(f"c{i}", state=state, exit_code=0) for i, state in enumerate(states)]
        assert aggregate_service_state(containers) == (ServiceState.EXITED, None)

    def test_degraded(self) -> None:
        containers = [make_container("a"), make_container("b", state="exited", exit_code=1)]
        assert aggregate_service_state(containers) == (ServiceState.DEGRADED, None)

    def test_running(self) -> None:
        assert aggregate_service_state([make_container("a"), make_container("b", health="healthy")]) == (
            ServiceState.RUNNING,
            None,
        )

    @pytest.mark.parametrize(
        "containers",
        [
            [make_container("a", state="paused", health=None)],
            [make_container("a", state="exited", exit_code=0), make_container("b", state="paused")],
            [make_container("a", state="dead")],
        ],
    )
    def test_unknown_always_with_reason(self, containers: list[ContainerFact]) -> None:
        state, reason = aggregate_service_state(containers)
        assert state == ServiceState.UNKNOWN
        assert reason

    @pytest.mark.parametrize(
        "containers",
        [
            [make_container("a", restart_count=9)],
            [make_container("a", health="unhealthy")],
            [make_container("a", state="restarting")],
            [make_container("a", health="starting")],
            [make_container("a", state="exited", exit_code=0)],
            [make_container("a"), make_container("b", state="exited", exit_code=1)],
            [make_container("a")],
        ],
    )
    def test_reason_only_for_unknown(self, containers: list[ContainerFact]) -> None:
        state, reason = aggregate_service_state(containers)
        assert state is not ServiceState.UNKNOWN
        assert reason is None

    def test_priority_crash_loop_over_unhealthy(self) -> None:
        containers = [make_container("a", restart_count=5, health="unhealthy")]
        assert aggregate_service_state(containers) == (ServiceState.CRASH_LOOP, None)

    def test_priority_crash_loop_over_restarting(self) -> None:
        containers = [make_container("a", restart_count=5, state="restarting")]
        assert aggregate_service_state(containers) == (ServiceState.CRASH_LOOP, None)

    def test_priority_unhealthy_over_restarting(self) -> None:
        containers = [make_container("a", state="restarting", health="unhealthy")]
        assert aggregate_service_state(containers) == (ServiceState.UNHEALTHY, None)

    def test_priority_restarting_over_starting(self) -> None:
        containers = [make_container("a", state="restarting", health="starting")]
        assert aggregate_service_state(containers) == (ServiceState.RESTARTING, None)

    def test_priority_starting_over_exited(self) -> None:
        containers = [make_container("a", state="exited", exit_code=0, health="starting")]
        assert aggregate_service_state(containers) == (ServiceState.STARTING, None)

    def test_priority_starting_over_degraded(self) -> None:
        containers = [
            make_container("a"),
            make_container("b", state="exited", exit_code=0, health="starting"),
        ]
        assert aggregate_service_state(containers) == (ServiceState.STARTING, None)

    def test_prod_inventory_f2_states(self) -> None:
        services = [make_service(name) for name in PROD_SERVICE_NAMES]
        services += [make_service(name) for name in ("instructor", "sentry", "kopia", "backup")]
        containers = [
            make_container("caddy", compose_project="caddy", health="healthy"),
            make_container("master", compose_project="master", health="healthy"),
            make_container("support-zammad-web", compose_project="support", health="healthy"),
            make_container("support-zammad-worker-1", compose_project="support", health="healthy"),
            make_container("support-vk-bridge-1", compose_project="support", health="healthy"),
            make_container("support-postgres-1", compose_project="support", health="healthy"),
            make_container("support-redis-1", compose_project="support", health="healthy"),
            make_container("support-elasticsearch-1", compose_project="support", health="healthy"),
            make_container("urfu_forms_backend", compose_project="urfu-forms", health="healthy"),
            make_container("urfu_forms_frontend", compose_project="urfu-forms", health="healthy"),
            make_container("urfu_forms_postgres", compose_project="urfu-forms", health="healthy"),
            make_container("course-archive-explorer-frontend-1", compose_project="course-archive-explorer"),
            make_container("course-archive-explorer-backend-1", compose_project="course-archive-explorer"),
            make_container("imap-proxy-1", compose_project="imap-proxy", labels={"platform.service": "imap-proxy"}),
        ]
        matches, unmatched = match_containers(containers, services)
        assert unmatched == []
        states = {match.service.name: aggregate_service_state(match.containers)[0] for match in matches}
        assert states == {
            "caddy": ServiceState.RUNNING,
            "master": ServiceState.RUNNING,
            "support": ServiceState.RUNNING,
            "urfu-forms": ServiceState.RUNNING,
            "course-archive-explorer": ServiceState.RUNNING,
            "imap-proxy": ServiceState.RUNNING,
            "instructor": ServiceState.NOT_DEPLOYED,
            "sentry": ServiceState.NOT_DEPLOYED,
            "kopia": ServiceState.NOT_DEPLOYED,
            "backup": ServiceState.NOT_DEPLOYED,
        }


class TestModulePurity:
    """core/matching.py — чистый домен: без I/O, процессов и presentation."""

    def test_crash_loop_restarts_constant(self) -> None:
        assert CRASH_LOOP_RESTARTS == 5

    def test_matching_module_imports_are_clean(self) -> None:
        source_path = Path(inspect.getfile(matching))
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
