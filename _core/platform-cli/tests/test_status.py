"""T9: ``StatusUseCase`` на fake-портах через ``Ctx`` (§10.6 — подмена через конструктор).

Покрытие по backlog T9 и матрице §11.2: полный сбор всех секций; отказ каждого
опционального источника (docker/caddy/master/probe) → partial/unavailable с
``Observation``-причиной и ``complete: false``; истечение общего дедлайна
(`partial`` + «дедлайн исчерпан»); формула attention (§4.2); scope одного
сервиса; exit-коды 0/2/3 (``exit_code`` + ``PlatformError.section_unknown`` /
``service_not_found`` / ``config_not_found``); канонический порядок секций;
подмножество problems (§15.1); цель пробы из манифеста + фактов Docker (§4.6).

Патчей внутренних имён нет: адаптеры подменяются только через
``build_ctx(adapters=…)`` (принцип P1 №6).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from apps_platform.cli import Ctx, GlobalOpts, build_ctx
from apps_platform.commands.status import CANONICAL_SECTIONS, StatusUseCase, exit_code
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CatalogEntry,
    ContainerFact,
    HealthResult,
    HealthState,
    ObservationSource,
    ProbeKind,
    ProbeTarget,
    ResourceRow,
    Routing,
    RoutingEntry,
    ServiceCatalog,
    ServiceManifest,
    ServiceRef,
    ServiceState,
    Visibility,
)

#: Фиксированное «сейчас» для наблюдений fake-адаптеров (детерминизм).
NOW = datetime(2026, 10, 7, 12, 0, 0, tzinfo=UTC)

#: Переменные окружения, изолируемые тестами (как в test_ctx).
_ISOLATE_VARS: tuple[str, ...] = (
    "OPS_PROJECT_ROOT",
    "OPS_CONFIG_PATH",
    "PLATFORM_API_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _ISOLATE_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Валидный ops-проект + изолированный XDG (user config не мешает)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ops-config.yml").write_text("master_url: http://master.test\n", encoding="utf-8")
    return root


# --- fake-порты (реализуют Protocols core/ports.py; сбои — через конструктор) ---


class FakeDiscovery:
    """Файловый источник каталога: набор сервисов/манифестов/маркеров/URL."""

    def __init__(
        self,
        services: Sequence[ServiceRef],
        *,
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]] | None = None,
        issues: Sequence[tuple[ServiceRef, str]] | None = None,
        catalog: Sequence[CatalogEntry] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._services = list(services)
        self._manifests = list(manifests or [])
        self._issues = list(issues or [])
        self._catalog = list(catalog or [])
        self._error = error

    def _maybe_fail(self) -> None:
        if self._error is not None:
            raise self._error

    def list_services(self) -> list[ServiceRef]:
        self._maybe_fail()
        return list(self._services)

    def list_manifests(self) -> list[tuple[ServiceRef, ServiceManifest]]:
        self._maybe_fail()
        return list(self._manifests)

    def manifest_issues(self) -> list[tuple[ServiceRef, str]]:
        self._maybe_fail()
        return list(self._issues)

    def catalog(self) -> ServiceCatalog:
        self._maybe_fail()
        return ServiceCatalog(observed_at=NOW, entries=list(self._catalog))


class FakeDocker:
    """Docker-источник: факты контейнеров и stats с управляемым сбоем."""

    def __init__(
        self,
        facts: Sequence[Any] | None = None,
        *,
        error: BaseException | None = None,
        stats: Sequence[ResourceRow] | None = None,
        stats_error: BaseException | None = None,
    ) -> None:
        self._facts = list(facts or [])
        self._error = error
        self._stats = list(stats or [])
        self._stats_error = stats_error
        self.facts_calls = 0
        self.stats_calls = 0

    def container_facts(self) -> list[Any]:
        self.facts_calls += 1
        if self._error is not None:
            raise self._error
        return list(self._facts)

    def service_stats(self, matches: Sequence[Any]) -> list[ResourceRow]:
        self.stats_calls += 1
        if self._stats_error is not None:
            raise self._stats_error
        return list(self._stats)

    def engine_info(self) -> Any:
        raise AssertionError("engine_info в status не используется")


class FakeCaddy:
    """Caddy-источник: маршруты conf.d с управляемым сбоем."""

    def __init__(self, routes: Sequence[Any] | None = None, *, error: BaseException | None = None) -> None:
        self._routes = list(routes or [])
        self._error = error
        self.calls = 0

    def routes(self) -> list[Any]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return list(self._routes)


class FakeMaster:
    """Master-источник: обогащение health и снапшоты backup с управляемым сбоем."""

    def __init__(
        self,
        *,
        snapshot: Any = None,
        snapshot_error: BaseException | None = None,
        backups: Sequence[BackupRow] | None = None,
        backups_error: BaseException | None = None,
    ) -> None:
        self._snapshot = snapshot
        self._snapshot_error = snapshot_error
        self._backups = list(backups or [])
        self._backups_error = backups_error
        self.snapshot_calls = 0
        self.backups_calls = 0

    def info(self) -> Any:
        raise AssertionError("info в status не используется")

    def health_snapshot(self) -> Any:
        self.snapshot_calls += 1
        if self._snapshot_error is not None:
            raise self._snapshot_error
        return self._snapshot

    def last_backups(self) -> list[BackupRow]:
        self.backups_calls += 1
        if self._backups_error is not None:
            raise self._backups_error
        return list(self._backups)


class FakeProber:
    """Прямая проба: записывает цели, отдаёт настраиваемые результаты."""

    def __init__(
        self,
        *,
        state: HealthState = HealthState.OK,
        error: BaseException | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self._state = state
        self._error = error
        self._delay_s = delay_s
        self.targets: list[ProbeTarget] = []
        self._lock = threading.Lock()

    def probe(self, target: ProbeTarget) -> HealthResult:
        if self._delay_s:
            time.sleep(self._delay_s)
        with self._lock:
            self.targets.append(target)
        if self._error is not None:
            raise self._error
        return HealthResult(state=self._state, source=ObservationSource.DIRECT_PROBE, observed_at=NOW, stale=False)


# --- фикстуры данных ---


def ref(name: str, *, visibility: Visibility = Visibility.PUBLIC, parent: str = "public") -> ServiceRef:
    return ServiceRef(name=name, path=Path(f"services/{parent}/{name}"), visibility=visibility)


def manifest(
    name: str,
    *,
    routing: list[RoutingEntry] | None = None,
    routing_none: bool = False,
    health_endpoint: str | None = None,
) -> ServiceManifest:
    return ServiceManifest(
        name=name,
        visibility=Visibility.PUBLIC,
        routing=routing,
        routing_none=routing_none,
        health_endpoint=health_endpoint,
    )


def route_entry(
    *,
    route_type: Routing = Routing.DOMAIN,
    internal_port: int | None = 8000,
    container_name: str | None = "api-web",
) -> RoutingEntry:
    return RoutingEntry(
        type=route_type,
        domain="api.example.test",
        port=443 if route_type is Routing.PORT else None,
        internal_port=internal_port,
        container_name=container_name,
    )


def container(
    name: str = "api-web",
    *,
    service: str = "api",
    state: str = "running",
    health: str | None = None,
    networks: dict[str, str] | None = None,
    published: list[tuple[int, int]] | None = None,
    restart_count: int = 0,
) -> ContainerFact:
    return ContainerFact(
        id=f"id-{name}",
        name=name,
        compose_project=service,
        labels={},
        state=state,
        health=health,
        exit_code=None if state == "running" else 1,
        restart_count=restart_count,
        networks=networks if networks is not None else {"platform_network": "172.18.0.5"},
        published_ports=list(published or []),
    )


def entry(
    name: str, *, routing_label: str = "https://api.example.test", url: str | None = "https://api.example.test"
) -> CatalogEntry:
    return CatalogEntry(
        name=name,
        visibility=Visibility.PUBLIC,
        routing_label=routing_label,
        path=Path(f"services/public/{name}"),
        manifest_path=Path(f"services/public/{name}/service.yml"),
        url=url,
        routes=[route_entry()],
    )


def make_ctx(project: Path, **adapters: Any) -> Ctx:
    """``Ctx`` со всеми подменёнными портами (реальные адаптеры не трогаются)."""
    return build_ctx(GlobalOpts(project_dir=project), adapters=adapters, system_config_paths=())


def full_env(
    project: Path,
    *,
    docker: FakeDocker | None = None,
    caddy: FakeCaddy | None = None,
    master: FakeMaster | None = None,
    prober: FakeProber | None = None,
) -> tuple[Ctx, FakeDocker, FakeProber]:
    """Окружение «платформа здорова»: api (проба) + web (health не настроен)."""
    api, web = ref("api"), ref("web")
    discovery = FakeDiscovery(
        [api, web],
        manifests=[
            (api, manifest("api", routing=[route_entry()], health_endpoint="/healthz")),
            (web, manifest("web", routing=[route_entry(container_name="web-1")], routing_none=True)),
        ],
        catalog=[entry("api"), entry("web", routing_label="(порт-сервис, HTTP-роутинга нет)", url=None)],
    )
    docker = docker or FakeDocker([container()])
    caddy = caddy or FakeCaddy()
    master = master or FakeMaster()
    prober = prober or FakeProber()
    ctx = make_ctx(project, discovery=discovery, docker=docker, caddy=caddy, master=master, prober=prober)
    return ctx, docker, prober


# --- полный сбор, provenance, канонический порядок ---------------------------


class TestFullCollection:
    def test_default_sections_complete_with_provenance(self, project: Path) -> None:
        ctx, _docker, prober = full_env(project)
        report = StatusUseCase(ctx).run()

        assert list(report.sections) == ["services", "health", "problems"]
        assert report.complete is True
        assert report.scope is None
        services = report.sections["services"]
        assert services.state.value == "complete"
        rows = services.data
        assert [row.service.name for row in rows] == ["api", "web"]
        assert rows[0].state is ServiceState.RUNNING
        assert rows[0].url == "https://api.example.test"
        assert rows[1].state is ServiceState.NOT_DEPLOYED

        health = report.sections["health"]
        assert health.state.value == "complete"
        by_name = {row.service.name: row.result for row in health.data}
        assert by_name["api"].state is HealthState.OK
        assert by_name["api"].source is ObservationSource.DIRECT_PROBE
        assert by_name["web"].state is HealthState.NOT_CONFIGURED
        assert by_name["web"].source is ObservationSource.FILESYSTEM
        assert prober.targets == [ProbeTarget(host="172.18.0.5", port=8000, kind=ProbeKind.HTTP, path="/healthz")]

        assert exit_code(report, strict=True) == 0

    def test_every_queried_source_has_observation(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run()

        services_sources = {obs.source for obs in report.sections["services"].observations}
        assert services_sources == {ObservationSource.FILESYSTEM, ObservationSource.DOCKER}
        health_sources = {obs.source for obs in report.sections["health"].observations}
        assert health_sources == {ObservationSource.DIRECT_PROBE, ObservationSource.MASTER}
        master_obs = next(
            obs for obs in report.sections["health"].observations if obs.source is ObservationSource.MASTER
        )
        assert master_obs.note == "health-snapshot недоступен, обогащения нет"
        problems_sources = {obs.source for obs in report.sections["problems"].observations}
        assert problems_sources == {ObservationSource.FILESYSTEM, ObservationSource.DOCKER, ObservationSource.CADDY}

    def test_sources_and_summary_fields(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run()

        assert report.sources == [
            ObservationSource.FILESYSTEM,
            ObservationSource.DOCKER,
            ObservationSource.CADDY,
            ObservationSource.DIRECT_PROBE,
        ]
        assert report.summary.services_total == 2
        assert report.summary.services_running == 1
        assert report.elapsed_s >= 0.0

    def test_resources_collected_only_when_explicitly_requested(self, project: Path) -> None:
        ctx, docker, _prober = full_env(project)

        StatusUseCase(ctx).run()
        assert docker.stats_calls == 0

        report = StatusUseCase(ctx).run(sections="resources")
        assert list(report.sections) == ["resources"]
        assert docker.stats_calls == 1
        assert report.sections["resources"].state.value == "complete"

    def test_sections_canonical_order_and_selection(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run(sections="backups,health")

        assert list(report.sections) == ["health", "backups"]
        assert set(report.sections) <= set(CANONICAL_SECTIONS)


# --- аргументы: exit 2 -------------------------------------------------------


class TestArgumentErrors:
    def test_unknown_section_exit_2_with_hint(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        with pytest.raises(PlatformError) as excinfo:
            StatusUseCase(ctx).run(sections="servises,health")
        error = excinfo.value
        assert error.code == "section_unknown"
        assert error.exit_code == 2
        assert "services" in (error.hint or "")

    def test_service_not_found_exit_2_with_hint(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        with pytest.raises(PlatformError) as excinfo:
            StatusUseCase(ctx).run(service="nope")
        error = excinfo.value
        assert error.code == "service_not_found"
        assert error.exit_code == 2
        assert error.hint == "platform2 service list --json"

    def test_scope_single_service(self, project: Path) -> None:
        ctx, _docker, prober = full_env(project)
        report = StatusUseCase(ctx).run(service="api")

        assert report.scope is not None
        assert [item.name for item in report.scope] == ["api"]
        assert [row.service.name for row in report.sections["services"].data] == ["api"]
        assert [row.service.name for row in report.sections["health"].data] == ["api"]
        assert len(prober.targets) == 1

    def test_filesystem_failure_is_config_not_found_exit_3(self, project: Path) -> None:
        discovery = FakeDiscovery([], error=RuntimeError("fs is down"))
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        with pytest.raises(PlatformError) as excinfo:
            StatusUseCase(ctx).run()
        assert excinfo.value.code == "config_not_found"
        assert excinfo.value.exit_code == 3


# --- матрица деградации §11.2 -----------------------------------------------


class TestDegradationMatrix:
    def test_docker_unavailable_partial_unavailable_and_strict_exit_3(self, project: Path) -> None:
        docker = FakeDocker(
            error=PlatformError(code="docker_unavailable", message="Docker недоступен: демон не отвечает")
        )
        ctx, _docker, _prober = full_env(project, docker=docker)
        report = StatusUseCase(ctx).run()

        assert report.complete is False
        services = report.sections["services"]
        assert services.state.value == "partial"
        assert all(row.state is ServiceState.UNKNOWN for row in services.data)
        assert any(obs.note and "Docker недоступен" in obs.note for obs in services.observations)

        health = report.sections["health"]
        assert health.state.value == "unavailable"
        assert health.data is None
        assert any(obs.note and "Docker недоступен" in obs.note for obs in health.observations)

        problems = report.sections["problems"]
        assert problems.state.value == "partial"

        assert exit_code(report, strict=False) == 0
        assert exit_code(report, strict=True) == 3

    def test_partial_is_exit_0_even_with_strict(self, project: Path) -> None:
        caddy = FakeCaddy(error=OSError("conf.d недоступен"))
        ctx, _docker, _prober = full_env(project, caddy=caddy)
        report = StatusUseCase(ctx).run()

        assert report.complete is False
        assert report.sections["problems"].state.value == "partial"
        assert report.sections["services"].state.value == "complete"
        assert report.sections["health"].state.value == "complete"
        assert exit_code(report, strict=True) == 0

    def test_master_unavailable_backups_unavailable_but_services_problems_complete(self, project: Path) -> None:
        master = FakeMaster(backups_error=ConnectionError("connection refused"))
        ctx, _docker, _prober = full_env(project, master=master)
        report = StatusUseCase(ctx).run(sections="services,problems,health,backups")

        assert report.sections["backups"].state.value == "unavailable"
        backups_obs = report.sections["backups"].observations
        assert backups_obs[0].source is ObservationSource.MASTER
        assert backups_obs[0].note and "connection refused" in backups_obs[0].note
        assert report.sections["services"].state.value == "complete"
        assert report.sections["problems"].state.value == "complete"
        assert report.sections["health"].state.value == "complete"
        assert report.complete is False
        assert exit_code(report, strict=True) == 3

    def test_master_empty_backups_is_unavailable(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project, master=FakeMaster(backups=[]))
        report = StatusUseCase(ctx).run(sections="backups")

        assert report.sections["backups"].state.value == "unavailable"
        assert report.sections["backups"].observations[0].note is not None

    def test_master_backups_rows_complete_and_scope_filtered(self, project: Path) -> None:
        rows = [
            BackupRow(service=ref("api"), snapshot_id="snap-1", age_s=60.0),
            BackupRow(service=ref("web"), snapshot_id="snap-2", age_s=120.0),
        ]
        ctx, _docker, _prober = full_env(project, master=FakeMaster(backups=rows))
        report = StatusUseCase(ctx).run(service="api", sections="backups")

        backups = report.sections["backups"]
        assert backups.state.value == "complete"
        assert [row.service.name for row in backups.data] == ["api"]

    def test_deadline_expiry_is_partial_with_reason(self, project: Path, tmp_path: Path) -> None:
        (tmp_path / "xdg" / "platform").mkdir(parents=True, exist_ok=True)
        (tmp_path / "xdg" / "platform" / "config.yml").write_text("status:\n  deadline: 0.05s\n", encoding="utf-8")
        ctx, _docker, _prober = full_env(project, prober=FakeProber(delay_s=0.5))
        report = StatusUseCase(ctx).run()

        health = report.sections["health"]
        assert health.state.value == "partial"
        rows = health.data
        assert rows[0].result.state is HealthState.UNKNOWN
        assert rows[0].result.reason == "дедлайн исчерпан"
        assert any(obs.note == "дедлайн исчерпан" for obs in health.observations)
        assert report.complete is False
        assert exit_code(report, strict=True) == 0

    def test_probe_error_degrades_to_unknown_with_reason(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project, prober=FakeProber(error=ValueError("transport")))
        report = StatusUseCase(ctx).run()

        health = report.sections["health"]
        assert health.state.value == "unavailable"
        assert health.observations[0].note and "проба не удалась" in health.observations[0].note

    def test_not_deployed_and_config_facts_are_complete(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project, docker=FakeDocker([]))
        report = StatusUseCase(ctx).run()

        health = report.sections["health"]
        assert health.state.value == "complete"
        by_name = {row.service.name: row.result for row in health.data}
        assert by_name["api"].state is HealthState.UNKNOWN
        assert by_name["api"].reason == "сервис не задеплоен"
        assert by_name["web"].state is HealthState.NOT_CONFIGURED


# --- пробы §4.6 -------------------------------------------------------------


class TestProbePipeline:
    def test_http_fallback_target_when_no_container_ip(self, project: Path) -> None:
        facts = [container(networks={}, published=[(18080, 8000)])]
        ctx, _docker, prober = full_env(project, docker=FakeDocker(facts))
        report = StatusUseCase(ctx).run(sections="health")

        assert prober.targets == [ProbeTarget(host="127.0.0.1", port=18080, kind=ProbeKind.HTTP, path="/healthz")]
        assert report.sections["health"].state.value == "complete"

    def test_port_service_gets_tcp_probe(self, project: Path) -> None:
        svc = ref("caddy", visibility=Visibility.INTERNAL, parent="internal")
        m = manifest("caddy", routing=[route_entry(route_type=Routing.PORT, internal_port=80, container_name="caddy")])
        discovery = FakeDiscovery([svc], manifests=[(svc, m)])
        prober = FakeProber(state=HealthState.NOT_APPLICABLE)
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker([container("caddy", service="caddy")]),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=prober,
        )
        report = StatusUseCase(ctx).run(sections="health")

        assert prober.targets == [ProbeTarget(host="172.18.0.5", port=80, kind=ProbeKind.TCP, path=None)]
        assert report.sections["health"].data[0].result.state is HealthState.NOT_APPLICABLE

    def test_routing_none_has_no_probe(self, project: Path) -> None:
        ctx, _docker, prober = full_env(project)
        report = StatusUseCase(ctx).run(service="web", sections="health")

        assert prober.targets == []
        assert report.sections["health"].data[0].result.state is HealthState.NOT_CONFIGURED

    def test_missing_manifest_is_unknown_with_reason(self, project: Path) -> None:
        svc = ref("broken")
        discovery = FakeDiscovery([svc], issues=[(svc, "invalid-yaml")])
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        report = StatusUseCase(ctx).run(sections="health")

        result = report.sections["health"].data[0].result
        assert result.state is HealthState.UNKNOWN
        assert result.reason and "не разобран" in result.reason

    def test_master_history_enriches_single_scope_only(self, project: Path) -> None:
        snapshot = HealthSnapshotStub()
        ctx, _docker, _prober = full_env(project, master=FakeMaster(snapshot=snapshot))
        single = StatusUseCase(ctx).run(service="api", sections="health")
        rows = single.sections["health"].data
        assert rows[0].result.history == "падает 12 мин"

        every = StatusUseCase(ctx).run(sections="health")
        by_name = {row.service.name: row.result for row in every.sections["health"].data}
        assert by_name["api"].history is None


class HealthSnapshotStub:
    """``HealthSnapshot``-заглушка T7 (state=None, только история)."""

    history = "падает 12 мин"
    state = None
    observed_at = NOW
    probe_match = None
    note = None


# --- problems: подмножество T8 ----------------------------------------------


class TestProblemsSubset:
    def test_problems_contain_only_in_problems_checks(self, project: Path) -> None:
        facts = [container(health="unhealthy", networks={"default": "10.0.0.7"})]
        ctx, _docker, _prober = full_env(project, docker=FakeDocker(facts))
        report = StatusUseCase(ctx).run(sections="problems")

        checks = [finding.check for finding in report.sections["problems"].data]
        assert "network/membership" in checks
        assert "runtime/unhealthy" not in checks
        assert "network/external" not in checks

    def test_manifest_issue_becomes_manifest_finding(self, project: Path) -> None:
        svc = ref("broken")
        discovery = FakeDiscovery([svc], issues=[(svc, "missing")])
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        report = StatusUseCase(ctx).run(sections="problems")

        findings = report.sections["problems"].data
        assert [finding.check for finding in findings] == ["manifest/missing"]

    def test_single_scope_keeps_only_service_findings(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run(service="api", sections="problems")
        assert all(
            finding.service is None or finding.service.name == "api" for finding in report.sections["problems"].data
        )


# --- формула attention §4.2 --------------------------------------------------


class TestAttentionFormula:
    def test_attention_counts_failing_exited_and_error_findings(self, project: Path) -> None:
        clean = ref("clean")
        stopped = ref("stopped")
        failing = ref("failing")
        noisy = ref("noisy", visibility=Visibility.INTERNAL, parent="internal")
        manifests = [
            (clean, manifest("clean", routing=[route_entry(container_name="clean-1")])),
            (
                stopped,
                manifest("stopped", routing=[route_entry(container_name="stopped-1")], health_endpoint="/healthz"),
            ),
            (
                failing,
                manifest("failing", routing=[route_entry(container_name="failing-1")], health_endpoint="/healthz"),
            ),
            (noisy, manifest("noisy", routing=[route_entry(container_name="noisy-1")])),
        ]
        discovery = FakeDiscovery(
            [clean, stopped, failing, noisy],
            manifests=manifests,
            catalog=[
                entry("clean"),
                entry("stopped"),
                entry("failing"),
                entry("noisy", routing_label="https://api.example.test", url=None),
            ],
        )
        facts = [
            container("clean-1", service="clean"),
            container("stopped-1", service="stopped", state="exited", networks={}),
            container("failing-1", service="failing"),
        ]
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(facts),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(state=HealthState.FAILING),
        )
        report = StatusUseCase(ctx).run()

        assert report.summary.services_total == 4
        assert report.summary.services_running == 2
        assert report.summary.attention == 3
        assert report.summary.problems >= 1
        assert exit_code(report, strict=True) == 0


# --- URL-колонка §4.4 -------------------------------------------------------


class TestUrlRule:
    def test_urls_only_from_manifest_catalog(self, project: Path) -> None:
        orphan = ref("orphan")
        discovery = FakeDiscovery(
            [orphan],
            issues=[(orphan, "invalid-routing")],
            catalog=[],
        )
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        report = StatusUseCase(ctx).run(sections="services")

        row = report.sections["services"].data[0]
        assert row.routing_label == "URL отсутствует"
        assert row.url is None
