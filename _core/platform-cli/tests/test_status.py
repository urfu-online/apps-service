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
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from apps_platform.cli import Ctx, GlobalOpts, build_ctx
from apps_platform.commands.status import (
    CANONICAL_SECTIONS,
    StatusUseCase,
    _await_one,
    exit_code,
)
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CaddyRoute,
    CaddyRouteKind,
    CaddyRouteOrigin,
    CatalogEntry,
    ContainerFact,
    Deadline,
    ExecutionContext,
    FailedItem,
    FailureKind,
    HealthResult,
    HealthSnapshot,
    HealthState,
    ManifestIssue,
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
    SourceOutcome,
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


_DEFAULT_SNAPSHOT_NOTE = "health-snapshot недоступен, обогащения нет"


class FakeDiscovery:
    """Файловый источник каталога: набор сервисов/манифестов/маркеров/URL."""

    def __init__(
        self,
        services: Sequence[ServiceRef],
        *,
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]] | None = None,
        issues: Sequence[ManifestIssue] | None = None,
        catalog: Sequence[CatalogEntry] | None = None,
        error: BaseException | None = None,
        on_list_services: Callable[[ExecutionContext], None] | None = None,
    ) -> None:
        self._services = list(services)
        self._manifests = list(manifests or [])
        self._issues = list(issues or [])
        self._catalog = list(catalog or [])
        self._error = error
        self._on_list_services = on_list_services
        self.ctxs: list[ExecutionContext] = []

    def _maybe_fail(self) -> None:
        if self._error is not None:
            raise self._error

    def list_services(self, ctx: ExecutionContext | None = None) -> list[ServiceRef]:
        self._maybe_fail()
        if ctx is not None:
            self.ctxs.append(ctx)
            if self._on_list_services is not None:
                self._on_list_services(ctx)
        return list(self._services)

    def list_manifests(self, ctx: ExecutionContext | None = None) -> list[tuple[ServiceRef, ServiceManifest]]:
        self._maybe_fail()
        if ctx is not None:
            self.ctxs.append(ctx)
        return list(self._manifests)

    def manifest_issues(self) -> list[ManifestIssue]:
        self._maybe_fail()
        return list(self._issues)

    def catalog(self, ctx: ExecutionContext | None = None) -> ServiceCatalog:
        self._maybe_fail()
        if ctx is not None:
            self.ctxs.append(ctx)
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
        facts_outcome: SourceOutcome[list[ContainerFact]] | None = None,
        stats_outcome: SourceOutcome[list[ResourceRow]] | None = None,
    ) -> None:
        self._facts = list(facts or [])
        self._error = error
        self._stats = list(stats or [])
        self._stats_error = stats_error
        self._facts_outcome = facts_outcome
        self._stats_outcome = stats_outcome
        self.facts_calls = 0
        self.stats_calls = 0
        self.ctxs: list[ExecutionContext | None] = []

    def container_facts(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[ContainerFact]]:
        self.facts_calls += 1
        self.ctxs.append(ctx)
        if self._error is not None:
            raise self._error
        if self._facts_outcome is not None:
            return self._facts_outcome
        if self._facts:
            return SourceOutcome.success(list(self._facts), observed_at=NOW)
        return SourceOutcome.empty(data=[], observed_at=NOW)

    def service_stats(
        self,
        matches: Sequence[Any],
        ctx: ExecutionContext | None = None,
    ) -> SourceOutcome[list[ResourceRow]]:
        self.stats_calls += 1
        self.ctxs.append(ctx)
        if self._stats_error is not None:
            raise self._stats_error
        if self._stats_outcome is not None:
            return self._stats_outcome
        if self._stats:
            return SourceOutcome.success(list(self._stats), observed_at=NOW)
        return SourceOutcome.empty(data=[], observed_at=NOW)

    def engine_info(self) -> Any:
        raise AssertionError("engine_info в status не используется")


class FakeCaddy:
    """Caddy-источник: маршруты conf.d с управляемым сбоем."""

    def __init__(
        self,
        routes: Sequence[Any] | None = None,
        *,
        error: BaseException | None = None,
        outcome: SourceOutcome[list[Any]] | None = None,
    ) -> None:
        self._routes = list(routes or [])
        self._error = error
        self._outcome = outcome
        self.calls = 0

    def routes(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[Any]]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        if self._outcome is not None:
            return self._outcome
        if self._routes:
            return SourceOutcome.success(list(self._routes), observed_at=NOW)
        return SourceOutcome.empty(data=[], observed_at=NOW)


class FakeMaster:
    """Master-источник: обогащение health и снапшоты backup с управляемым сбоем."""

    def __init__(
        self,
        *,
        snapshot: Any = None,
        snapshot_error: BaseException | None = None,
        snapshot_outcome: SourceOutcome[Any] | None = None,
        backups: Sequence[BackupRow] | None = None,
        backups_error: BaseException | None = None,
        backups_outcome: SourceOutcome[list[BackupRow]] | None = None,
    ) -> None:
        self._snapshot = snapshot
        self._snapshot_error = snapshot_error
        self._snapshot_outcome = snapshot_outcome
        self._backups = list(backups or [])
        self._backups_error = backups_error
        self._backups_outcome = backups_outcome
        self.snapshot_calls = 0
        self.backups_calls = 0
        self.snapshot_ctxs: list[ExecutionContext | None] = []
        self.backups_ctxs: list[ExecutionContext | None] = []

    def info(self, ctx: ExecutionContext | None = None) -> Any:
        raise AssertionError("info в status не используется")

    def health_snapshot(self, ctx: ExecutionContext | None = None) -> SourceOutcome[Any]:
        self.snapshot_calls += 1
        self.snapshot_ctxs.append(ctx)
        if self._snapshot_error is not None:
            raise self._snapshot_error
        if self._snapshot_outcome is not None:
            return self._snapshot_outcome
        if self._snapshot is not None:
            return SourceOutcome.success(self._snapshot, observed_at=NOW)
        return SourceOutcome.unavailable(
            reason=_DEFAULT_SNAPSHOT_NOTE,
            failure_kind=FailureKind.UNKNOWN,
            observed_at=NOW,
        )

    def last_backups(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[BackupRow]]:
        self.backups_calls += 1
        self.backups_ctxs.append(ctx)
        if self._backups_error is not None:
            raise self._backups_error
        if self._backups_outcome is not None:
            return self._backups_outcome
        if self._backups:
            return SourceOutcome.success(list(self._backups), observed_at=NOW)
        return SourceOutcome.empty(data=[], observed_at=NOW)


class FakeProber:
    """Прямая проба: записывает цели, отдаёт настраиваемые результаты."""

    def __init__(
        self,
        *,
        state: HealthState = HealthState.OK,
        failure_kind: FailureKind | None = None,
        error: BaseException | None = None,
        delay_s: float = 0.0,
        respond: Callable[[ProbeTarget], HealthResult] | None = None,
    ) -> None:
        self._state = state
        self._failure_kind = failure_kind
        self._error = error
        self._delay_s = delay_s
        self._respond = respond
        self.targets: list[ProbeTarget] = []
        self.ctxs: list[ExecutionContext | None] = []
        self._lock = threading.Lock()

    def probe(self, target: ProbeTarget, ctx: ExecutionContext | None = None) -> HealthResult:
        if self._delay_s:
            time.sleep(self._delay_s)
        with self._lock:
            self.targets.append(target)
            self.ctxs.append(ctx)
        if self._error is not None:
            raise self._error
        if self._respond is not None:
            return self._respond(target)
        return HealthResult(
            state=self._state,
            source=ObservationSource.DIRECT_PROBE,
            observed_at=NOW,
            stale=False,
            failure_kind=self._failure_kind,
        )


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
            ObservationSource.MASTER,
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

    def test_sections_deduplicated_in_canonical_order(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run(sections=" health , services , health ")

        assert list(report.sections) == ["services", "health"]

    @pytest.mark.parametrize("value", ["", ",", "  ", " , , "])
    def test_empty_sections_is_argument_error_exit_2(self, project: Path, value: str) -> None:
        """M5: ``--sections ''``/``,``/пробелы → PlatformError exit 2, не complete:true."""
        ctx, _docker, _prober = full_env(project)
        with pytest.raises(PlatformError) as excinfo:
            StatusUseCase(ctx).run(sections=value)
        error = excinfo.value
        assert error.code in {"invalid_value", "section_unknown"}
        assert error.exit_code == 2
        assert error.hint and "services" in error.hint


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

    def test_explicit_service_flag_is_argument_not_single_scope(self, project: Path) -> None:
        """M5: глобальные findings сохраняются на платформе из 1 сервиса без аргумента."""
        api = ref("api")
        duplicate = [
            CaddyRoute(
                domain="shared.example.test",
                path="",
                upstream="api-web:8000",
                source_file=Path("_subfolder_shared.example.test.caddy"),
            ),
            CaddyRoute(
                domain="shared.example.test",
                path="",
                upstream="api-web:8000",
                source_file=Path("_subfolder_shared.example.test.caddy"),
            ),
        ]
        discovery = FakeDiscovery(
            [api],
            manifests=[(api, manifest("api", routing=[route_entry()]))],
            catalog=[entry("api")],
        )
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker([container()]),
            caddy=FakeCaddy(duplicate),
            master=FakeMaster(),
            prober=FakeProber(),
        )

        every = StatusUseCase(ctx).run(sections="problems")
        assert every.scope is None
        assert any(
            finding.check == "caddy/duplicate-domain" and finding.service is None
            for finding in every.sections["problems"].data
        )

        explicit = StatusUseCase(ctx).run(service="api", sections="problems")
        assert explicit.scope is not None and [item.name for item in explicit.scope] == ["api"]
        assert all(
            finding.service is not None and finding.service.name == "api"
            for finding in explicit.sections["problems"].data
        )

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

    def test_master_empty_backups_is_complete_empty_source(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project, master=FakeMaster(backups=[]))
        report = StatusUseCase(ctx).run(sections="backups")

        backups = report.sections["backups"]
        assert backups.state.value == "complete"
        assert backups.data == []
        assert backups.observations[0].note == "снапшотов нет"
        assert report.complete is True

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
        discovery = FakeDiscovery(
            [svc], issues=[ManifestIssue(ref=svc, code="invalid-yaml", detail="YAML syntax: bad")]
        )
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
        discovery = FakeDiscovery([svc], issues=[ManifestIssue(ref=svc, code="missing", detail="отсутствует")])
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

    def test_invalid_routing_issue_is_not_collapsed_to_invalid_yaml(self, project: Path) -> None:
        """M7: исходный issue code invalid-routing сохраняется (manifest/routing-entry + detail)."""
        svc = ref("broken-routing")
        discovery = FakeDiscovery(
            [svc],
            issues=[ManifestIssue(ref=svc, code="invalid-routing", detail="routing должен быть списком")],
        )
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
        assert [finding.check for finding in findings] == ["manifest/routing-entry"]
        assert "routing должен быть списком" in findings[0].message


# --- outcome-маппинг: partial/unavailable/empty/not_queried (§3.3.3) -----------


class TestOutcomeMapping:
    def test_caddy_unavailable_marks_problems_partial_with_failure_kind(self, project: Path) -> None:
        caddy = FakeCaddy(
            outcome=SourceOutcome.unavailable(
                reason="conf.d не найден",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=NOW,
            )
        )
        ctx, _docker, _prober = full_env(project, caddy=caddy)
        report = StatusUseCase(ctx).run(sections="problems")

        problems = report.sections["problems"]
        assert problems.state.value == "partial"
        assert report.complete is False
        caddy_obs = next(obs for obs in problems.observations if obs.source is ObservationSource.CADDY)
        assert caddy_obs.failure_kind is FailureKind.UNKNOWN
        assert caddy_obs.note and "conf.d" in caddy_obs.note
        assert ObservationSource.CADDY in report.sources

    def test_caddy_empty_is_complete_with_note(self, project: Path) -> None:
        caddy = FakeCaddy(outcome=SourceOutcome.empty(data=[], observed_at=NOW))
        ctx, _docker, _prober = full_env(project, caddy=caddy)
        report = StatusUseCase(ctx).run(sections="problems")

        problems = report.sections["problems"]
        assert problems.state.value == "complete"
        caddy_obs = next(obs for obs in problems.observations if obs.source is ObservationSource.CADDY)
        assert caddy_obs.note == "маршрутов нет"
        assert report.complete is True

    def test_master_partial_backups_is_not_masked_as_complete(self, project: Path) -> None:
        failed = FailedItem(item_id="web", reason="HTTP 404", failure_kind=FailureKind.HTTP_NON_2XX)
        outcome = SourceOutcome.partial(
            data=[BackupRow(service=ref("api"), snapshot_id="snap-1", age_s=60.0)],
            reason="web: HTTP 404",
            failure_kind=FailureKind.HTTP_NON_2XX,
            failed_items=(failed,),
            observed_at=NOW,
        )
        ctx, _docker, _prober = full_env(project, master=FakeMaster(backups_outcome=outcome))
        report = StatusUseCase(ctx).run(sections="backups")

        backups = report.sections["backups"]
        assert backups.state.value == "partial"
        assert [row.service.name for row in backups.data] == ["api"]
        assert backups.observations[0].failure_kind is FailureKind.HTTP_NON_2XX
        assert backups.observations[0].note and "web" in backups.observations[0].note
        assert report.complete is False

    def test_sources_only_queried_and_stable_order(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        services_report = StatusUseCase(ctx).run(sections="services")
        assert services_report.sources == [ObservationSource.FILESYSTEM, ObservationSource.DOCKER]

        backups_report = StatusUseCase(ctx).run(sections="backups")
        assert backups_report.sources == [ObservationSource.FILESYSTEM, ObservationSource.MASTER]

    def test_health_without_probes_does_not_list_direct_probe_source(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project)
        report = StatusUseCase(ctx).run(service="web", sections="health")
        assert ObservationSource.DIRECT_PROBE not in report.sources
        assert ObservationSource.MASTER in report.sources


# --- H9: fallback только для transport/timeout (ADR-007 §3) -----------------


def _probe_result(state: HealthState, reason: str | None, failure_kind: FailureKind | None) -> HealthResult:
    return HealthResult(
        state=state,
        source=ObservationSource.DIRECT_PROBE,
        observed_at=NOW,
        reason=reason,
        stale=False,
        failure_kind=failure_kind,
    )


class TestFallbackRule:
    @staticmethod
    def _env_with_fallback(project: Path, respond: Callable[[ProbeTarget], HealthResult]) -> tuple[Ctx, FakeProber]:
        facts = [container(networks={"platform_network": "172.18.0.5"}, published=[(18080, 8000)])]
        prober = FakeProber(respond=respond)
        ctx, _docker, prober = full_env(project, docker=FakeDocker(facts), prober=prober)
        return ctx, prober

    def test_primary_http_500_does_not_trigger_fallback(self, project: Path) -> None:
        def respond(target: ProbeTarget) -> HealthResult:
            if target.host == "172.18.0.5":
                return _probe_result(HealthState.FAILING, "HTTP 500", FailureKind.HTTP_NON_2XX)
            return _probe_result(HealthState.OK, None, None)

        ctx, prober = self._env_with_fallback(project, respond)
        report = StatusUseCase(ctx).run(service="api", sections="health")

        assert prober.targets == [ProbeTarget(host="172.18.0.5", port=8000, kind=ProbeKind.HTTP, path="/healthz")]
        row = report.sections["health"].data[0].result
        assert row.state is HealthState.FAILING
        assert row.reason == "HTTP 500"
        assert row.failure_kind is FailureKind.HTTP_NON_2XX

    def test_primary_transport_failure_triggers_live_fallback(self, project: Path) -> None:
        def respond(target: ProbeTarget) -> HealthResult:
            if target.host == "172.18.0.5":
                return _probe_result(HealthState.FAILING, "connection refused", FailureKind.TRANSPORT_UNREACHABLE)
            return _probe_result(HealthState.OK, None, None)

        ctx, prober = self._env_with_fallback(project, respond)
        report = StatusUseCase(ctx).run(service="api", sections="health")

        assert [target.host for target in prober.targets] == ["172.18.0.5", "127.0.0.1"]
        row = report.sections["health"].data[0].result
        assert row.state is HealthState.OK
        assert row.failure_kind is None

    def test_both_refused_combines_reasons_and_keeps_fallback_failure_kind(self, project: Path) -> None:
        def respond(target: ProbeTarget) -> HealthResult:
            return _probe_result(HealthState.FAILING, "connection refused", FailureKind.TRANSPORT_UNREACHABLE)

        ctx, prober = self._env_with_fallback(project, respond)
        report = StatusUseCase(ctx).run(service="api", sections="health")

        assert len(prober.targets) == 2
        row = report.sections["health"].data[0].result
        assert row.state is HealthState.FAILING
        assert row.failure_kind is FailureKind.TRANSPORT_UNREACHABLE
        assert row.reason and row.reason.count("connection refused") == 2
        assert "fallback" in row.reason


# --- H10: deadline/cancel (ADR-007 §4) ---------------------------------------


class TestExecutionContextDeadline:
    def test_context_created_before_fs_and_shared_with_all_ports(self, project: Path) -> None:
        seen: list[float] = []

        def on_list_services(exec_ctx: ExecutionContext) -> None:
            seen.append(exec_ctx.remaining())
            time.sleep(0.05)
            seen.append(exec_ctx.remaining())

        api = ref("api")
        discovery = FakeDiscovery(
            [api],
            manifests=[(api, manifest("api", routing_none=True))],
            catalog=[entry("api")],
            on_list_services=on_list_services,
        )
        docker = FakeDocker([container()])
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=docker,
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        StatusUseCase(ctx).run(sections="services")

        assert len(seen) == 2
        assert seen[1] < seen[0]  # deadline уже идёт во время FS-операции
        assert seen[0] <= 2.0
        assert discovery.ctxs and all(item is discovery.ctxs[0] for item in discovery.ctxs)
        assert docker.ctxs and all(item is discovery.ctxs[0] for item in docker.ctxs)

    def test_completed_future_rejected_when_deadline_expired(self) -> None:
        future: Future[str] = Future()
        future.set_result("ready")
        expired = ExecutionContext(deadline=Deadline(0.0))

        call = _await_one(future, expired)

        assert call.ok is False
        assert call.timed_out is True
        assert call.value is None

    def test_completed_future_rejected_when_cancelled(self) -> None:
        future: Future[str] = Future()
        future.set_result("ready")
        exec_ctx = ExecutionContext(deadline=Deadline.after(5.0))
        exec_ctx.cancel_event.set()

        call = _await_one(future, exec_ctx)

        assert call.ok is False
        assert call.cancelled is True
        assert call.value is None

    def test_cancel_before_probe_wave_submits_no_probe_tasks(self, project: Path) -> None:
        api = ref("api")
        discovery = FakeDiscovery(
            [api],
            manifests=[(api, manifest("api", routing=[route_entry()], health_endpoint="/healthz"))],
            catalog=[entry("api")],
            on_list_services=lambda exec_ctx: exec_ctx.cancel_event.set(),
        )
        prober = FakeProber()
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker([container()]),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=prober,
        )
        report = StatusUseCase(ctx).run(sections="health")

        assert prober.targets == []
        health = report.sections["health"]
        assert health.state.value == "partial"
        assert health.data[0].result.reason == "сбор отменён"
        assert ObservationSource.DIRECT_PROBE not in report.sources
        assert report.complete is False

    def test_expired_deadline_before_probe_wave_submits_no_probe_tasks(self, project: Path, tmp_path: Path) -> None:
        xdg = tmp_path / "xdg"
        (xdg / "platform").mkdir(parents=True, exist_ok=True)
        (xdg / "platform" / "config.yml").write_text("status:\n  deadline: 0s\n", encoding="utf-8")
        api = ref("api")
        discovery = FakeDiscovery(
            [api],
            manifests=[(api, manifest("api", routing=[route_entry()], health_endpoint="/healthz"))],
            catalog=[entry("api")],
        )
        prober = FakeProber()
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker([container()]),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=prober,
        )
        report = StatusUseCase(ctx).run(sections="health")

        assert prober.targets == []
        health = report.sections["health"]
        assert health.state.value == "partial"
        assert health.data[0].result.reason == "дедлайн исчерпан"
        assert health.data[0].result.failure_kind is FailureKind.TIMEOUT

    def test_zero_remaining_adapters_skip_io_during_status(self, project: Path, tmp_path: Path) -> None:
        xdg = tmp_path / "xdg"
        (xdg / "platform").mkdir(parents=True, exist_ok=True)
        (xdg / "platform" / "config.yml").write_text("status:\n  deadline: 0s\n", encoding="utf-8")
        api = ref("api")
        discovery = FakeDiscovery([api], manifests=[(api, manifest("api", routing_none=True))], catalog=[entry("api")])
        docker = FakeDocker([container()])
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=docker,
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )
        StatusUseCase(ctx).run(sections="services")

        # Адаптеры получили уже истёкший контекст; контракт — вернуть timeout без I/O.
        assert docker.ctxs and all(item is not None and item.expired() for item in docker.ctxs)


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
            issues=[ManifestIssue(ref=orphan, code="invalid-routing", detail="routing не список")],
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

    def test_env_placeholder_url_not_raw_in_status_row(self, project: Path) -> None:
        """M7: неразрешённый ``${VAR}`` не выводится сырым в строке status."""
        svc_dir = project / "services" / "public" / "envbad"
        svc_dir.mkdir(parents=True, exist_ok=True)
        (svc_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (svc_dir / "service.yml").write_text(
            "name: envbad\n"
            "visibility: public\n"
            "routing:\n"
            "  - type: domain\n"
            "    domain: ${UNSET_HOST_T34}\n"
            "    container_name: envbad-web\n",
            encoding="utf-8",
        )
        ctx = make_ctx(
            project,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )

        report = StatusUseCase(ctx).run(sections="services")

        row = report.sections["services"].data[0]
        assert row.service.name == "envbad"
        assert row.url is None
        assert row.routing_label == "URL отсутствует"
        assert "${" not in (row.url or "") and "${" not in row.routing_label


# --- T3.4: M4 — деградация stats сохраняет факты ----------------------------


class TestStatsDegradation:
    def test_stats_partial_keeps_rows_none_and_facts_complete(self, project: Path) -> None:
        """M4: отказ stats → resources partial с полями None; services/health/problems полные."""
        api = ref("api")
        rows = [ResourceRow(service=api, container="api-web")]
        docker = FakeDocker(
            [container()],
            stats_outcome=SourceOutcome.partial(
                data=rows,
                reason="docker stats недоступен",
                failure_kind=FailureKind.UNKNOWN,
                failed_items=(FailedItem(item_id="docker stats", reason="denied", failure_kind=FailureKind.UNKNOWN),),
                observed_at=NOW,
            ),
        )
        ctx, _docker, _prober = full_env(project, docker=docker)
        report = StatusUseCase(ctx).run(sections="services,health,problems,resources")

        assert report.complete is False
        assert report.sections["services"].state.value == "complete"
        assert report.sections["services"].data[0].state is ServiceState.RUNNING
        assert report.sections["health"].state.value == "complete"
        assert report.sections["problems"].state.value == "complete"

        resources = report.sections["resources"]
        assert resources.state.value == "partial"
        assert len(resources.data) == 1
        row = resources.data[0]
        assert row.container == "api-web"
        assert row.mem_usage is None
        assert row.mem_limit is None
        assert row.log_size is None
        assert row.cpu_pct is None
        assert row.disk is None
        obs = resources.observations[0]
        assert obs.failure_kind is FailureKind.UNKNOWN
        assert obs.note and "docker stats" in obs.note
        assert exit_code(report, strict=False) == 0

    def test_stats_exception_does_not_destroy_collected_facts(self, project: Path) -> None:
        """M4: ``service_stats`` упал исключением → resources unavailable, остальные секции целы."""
        docker = FakeDocker([container()], stats_error=RuntimeError("stats boom"))
        ctx, _docker, _prober = full_env(project, docker=docker)
        report = StatusUseCase(ctx).run(sections="services,health,problems,resources")

        assert report.complete is False
        assert report.sections["services"].state.value == "complete"
        assert report.sections["services"].data[0].state is ServiceState.RUNNING
        assert report.sections["health"].state.value == "complete"
        assert report.sections["problems"].state.value == "complete"
        resources = report.sections["resources"]
        assert resources.state.value == "unavailable"
        assert resources.data is None
        assert resources.observations[0].note and "stats boom" in resources.observations[0].note


# --- T3.4: M5 — summary/sources по собранным данным -------------------------


class TestSummaryCollectedOnly:
    def test_backups_only_does_not_report_problems_or_services(self, project: Path) -> None:
        api = ref("api")
        discovery = FakeDiscovery(
            [api],
            issues=[ManifestIssue(ref=api, code="missing", detail="отсутствует service.yml")],
            catalog=[],
        )
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker(),
            caddy=FakeCaddy(),
            master=FakeMaster(backups=[]),
            prober=FakeProber(),
        )
        report = StatusUseCase(ctx).run(sections="backups")

        assert list(report.sections) == ["backups"]
        assert report.sources == [ObservationSource.FILESYSTEM, ObservationSource.MASTER]
        assert report.summary.problems == 0
        assert report.summary.services_total == 0
        assert report.summary.services_running == 0
        assert report.summary.attention == 0


# --- T3.4: M6 — provenance истории Master и различение отказов ---------------


class TestHistoryProvenance:
    def test_master_history_keeps_direct_probe_source(self, project: Path) -> None:
        recent = datetime.now(UTC) - timedelta(seconds=5)
        snapshot = HealthSnapshot(history="падает 12 мин", observed_at=recent)
        ctx, _docker, _prober = full_env(project, master=FakeMaster(snapshot=snapshot))

        report = StatusUseCase(ctx).run(service="api", sections="health")

        result = report.sections["health"].data[0].result
        assert result.source is ObservationSource.DIRECT_PROBE
        assert result.history == "падает 12 мин"
        assert result.history_source is ObservationSource.MASTER
        assert result.history_observed_at == recent
        assert result.history_stale is False

    def test_master_history_stale_is_marked_separately(self, project: Path) -> None:
        old = datetime.now(UTC) - timedelta(hours=1)
        snapshot = HealthSnapshot(history="падает 12 мин", observed_at=old)
        ctx, _docker, _prober = full_env(project, master=FakeMaster(snapshot=snapshot))

        report = StatusUseCase(ctx).run(service="api", sections="health")

        result = report.sections["health"].data[0].result
        assert result.source is ObservationSource.DIRECT_PROBE
        assert result.history_stale is True
        assert result.history_observed_at == old

    @pytest.mark.parametrize(
        ("outcome", "expected_kind", "expected_note"),
        [
            (
                SourceOutcome.unavailable(reason="404", failure_kind=FailureKind.HTTP_NON_2XX, observed_at=NOW),
                FailureKind.HTTP_NON_2XX,
                "404",
            ),
            (
                SourceOutcome.unavailable(reason="HTTP 500", failure_kind=FailureKind.HTTP_NON_2XX, observed_at=NOW),
                FailureKind.HTTP_NON_2XX,
                "HTTP 500",
            ),
            (
                SourceOutcome.unavailable(
                    reason="Master недоступен: сетевая ошибка (ConnectionError: refused).",
                    failure_kind=FailureKind.TRANSPORT_UNREACHABLE,
                    observed_at=NOW,
                ),
                FailureKind.TRANSPORT_UNREACHABLE,
                "сетевая ошибка",
            ),
        ],
        ids=["404", "http-500", "transport"],
    )
    def test_master_snapshot_failure_kind_and_note_distinguish_causes(
        self,
        project: Path,
        outcome: SourceOutcome[Any],
        expected_kind: FailureKind,
        expected_note: str,
    ) -> None:
        ctx, _docker, _prober = full_env(project, master=FakeMaster(snapshot_outcome=outcome))

        report = StatusUseCase(ctx).run(service="api", sections="health")

        health = report.sections["health"]
        master_obs = next(obs for obs in health.observations if obs.source is ObservationSource.MASTER)
        assert master_obs.failure_kind is expected_kind
        assert master_obs.note and expected_note in master_obs.note
        assert ObservationSource.MASTER in report.sources


# --- T3.4: M7 — reason строки, synthetic orphan, issue codes ----------------


class TestDiagnosticStatus:
    def test_service_row_reason_from_unknown_container_state(self, project: Path) -> None:
        ctx, _docker, _prober = full_env(project, docker=FakeDocker([container(state="paused")]))

        report = StatusUseCase(ctx).run(sections="services")

        row = next(item for item in report.sections["services"].data if item.service.name == "api")
        assert row.state is ServiceState.UNKNOWN
        assert row.reason == "неизвестное состояние контейнеров: paused"

    def test_service_row_reason_when_docker_unavailable(self, project: Path) -> None:
        docker = FakeDocker(
            error=PlatformError(code="docker_unavailable", message="Docker недоступен: демон не отвечает")
        )
        ctx, _docker, _prober = full_env(project, docker=docker)

        report = StatusUseCase(ctx).run(sections="services")

        row = report.sections["services"].data[0]
        assert row.state is ServiceState.UNKNOWN
        assert row.reason == "Docker недоступен"

    def test_service_row_reason_from_manifest_issue(self, project: Path) -> None:
        api = ref("api")
        discovery = FakeDiscovery(
            [api],
            issues=[ManifestIssue(ref=api, code="invalid-name", detail="name: bad name")],
            catalog=[],
        )
        ctx = make_ctx(
            project,
            discovery=discovery,
            docker=FakeDocker([]),
            caddy=FakeCaddy(),
            master=FakeMaster(),
            prober=FakeProber(),
        )

        report = StatusUseCase(ctx).run(sections="services")

        row = report.sections["services"].data[0]
        assert row.reason and "name: bad name" in row.reason

    @pytest.mark.parametrize(
        ("code", "expected_check", "detail"),
        [
            ("invalid-name", "manifest/invalid-name", "name: Bad Name"),
            ("invalid-visibility", "manifest/invalid-visibility", "visibility: secret"),
            ("invalid-yaml", "manifest/invalid-yaml", "YAML syntax: bad"),
        ],
    )
    def test_manifest_issue_codes_and_details_reach_problems(
        self,
        project: Path,
        code: str,
        expected_check: str,
        detail: str,
    ) -> None:
        svc = ref("broken")
        discovery = FakeDiscovery(
            [svc],
            issues=[ManifestIssue(ref=svc, code=code, detail=detail)],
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

        report = StatusUseCase(ctx).run(sections="problems")

        findings = report.sections["problems"].data
        assert [finding.check for finding in findings] == [expected_check]
        assert detail in findings[0].message

    def test_synthetic_caddy_site_is_not_orphan_route(self, project: Path) -> None:
        proxy = CaddyRoute(
            domain="api.example.test",
            path="",
            upstream="",
            source_file=Path("api.caddy"),
            origin=CaddyRouteOrigin.GENERATED,
            kind=CaddyRouteKind.PROXY_ROUTE,
        )
        synthetic = CaddyRoute(
            domain="sub.example.test",
            path="",
            upstream="",
            source_file=Path("_subfolder_sub.example.test.caddy"),
            origin=CaddyRouteOrigin.SYNTHETIC,
            kind=CaddyRouteKind.SYNTHETIC_SITE,
        )
        ctx, _docker, _prober = full_env(project, caddy=FakeCaddy([proxy, synthetic]))

        report = StatusUseCase(ctx).run(sections="problems")

        orphans = [f for f in report.sections["problems"].data if f.check == "caddy/orphan-route"]
        assert [finding.object for finding in orphans] == ["api.example.test"]
