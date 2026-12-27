"""Тесты слойа вывода ``apps_platform/ui`` (задача T5).

Критерии приёмки T5:
- ``render()`` чистые: не пишут в ``sys.stdout``/``sys.stderr`` (capsys пуст),
  возвращают ``RenderedOut``;
- текст ошибки — только в поле ``stderr``, JSON — только в поле ``stdout``;
- JSON валиден: ``schema_version == 1``, ``error.code``/``error.hint``;
- политика цвета: ``NO_COLOR`` / ``TERM=dumb`` / non-TTY, каналы независимы;
- реестр: регистрация/получение, ``AssertionError`` для незарегистрированного
  типа (с именем типа), регистрация по типу ``PlatformError``;
- golden-текст text-рендера фиксированной ошибки ``command_moved`` (§7.5);
- текст не зависит от ширины терминала (таблиц — в P2).
"""

from __future__ import annotations

import json
import sys
from dataclasses import FrozenInstanceError

import pytest

from apps_platform.core.errors import PlatformError
from apps_platform.ui import console, renderers
from apps_platform.ui.renderers import RenderedOut, RendererRegistry
from apps_platform.ui.renderers import json as json_renderer
from apps_platform.ui.renderers import text as text_renderer

#: Фиксированное сообщение заглушки §7.5 (мультистрочное — как его соберёт T7).
GOLDEN_MESSAGE = "Команда изменена в platform v2.\nБыло:     platform deploy api\nСтало:    platform service deploy api"

GOLDEN_EXPECTED_STDERR = (
    "✘ Команда изменена в platform v2.\n"
    "  Было:     platform deploy api\n"
    "  Стало:    platform service deploy api\n"
    "  Подсказка: platform --help; заглушки будут удалены в v2.1\n"
)


@pytest.fixture
def error() -> PlatformError:
    """Фиксированная ошибка command_moved: hint приходит из реестра §12.4."""
    return PlatformError(code="command_moved", message=GOLDEN_MESSAGE)


@pytest.fixture
def registry() -> RendererRegistry:
    """Свежий экземплярный реестр: глобального ``RENDERERS`` нет (ADR-009 §1)."""
    return RendererRegistry()


class FakeStream:
    """Канал-заглушка: ``isatty()`` возвращает значение или падает."""

    def __init__(self, tty: bool, *, fail: bool = False) -> None:
        self._tty = tty
        self._fail = fail

    def isatty(self) -> bool:
        if self._fail:
            raise OSError("stream closed")
        return self._tty


class TestPurity:
    """render() — чистые функции: без print, без записи в потоки."""

    def test_text_render_is_pure(self, error: PlatformError, capsys: pytest.CaptureFixture[str]) -> None:
        out = text_renderer.render_error(error)
        assert isinstance(out, RenderedOut)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_json_render_is_pure(self, error: PlatformError, capsys: pytest.CaptureFixture[str]) -> None:
        out = json_renderer.render_error(error)
        assert isinstance(out, RenderedOut)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_registry_dispatch_is_pure(
        self,
        error: PlatformError,
        registry: RendererRegistry,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        renderers.register_defaults(registry, fmt="text")
        out = registry.get(PlatformError).render(error)
        assert isinstance(out, RenderedOut)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_rendered_out_frozen_and_defaults(self) -> None:
        assert RenderedOut() == RenderedOut(stdout="", stderr="")
        out = RenderedOut(stdout="x")
        with pytest.raises(FrozenInstanceError):
            out.stdout = "y"  # type: ignore[misc]


class TestChannels:
    """Маршрутизация каналов: текст → stderr, JSON → stdout (§12.1, §12.2)."""

    def test_text_error_only_stderr(self, error: PlatformError) -> None:
        out = text_renderer.render_error(error)
        assert out.stdout == ""
        assert out.stderr != ""

    def test_json_error_only_stdout(self, error: PlatformError) -> None:
        out = json_renderer.render_error(error)
        assert out.stderr == ""
        assert out.stdout != ""
        assert out.stdout.endswith("\n")


class TestJsonContract:
    """JSON-ошибка: валидный объект со schema_version в stdout (§12.2)."""

    def test_json_valid_with_schema_version(self, error: PlatformError) -> None:
        payload = json.loads(json_renderer.render_error(error).stdout)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "command_moved"
        assert payload["error"]["hint"] == "platform --help; заглушки будут удалены в v2.1"
        assert payload["error"]["object"] is None
        assert payload["error"]["message"] == GOLDEN_MESSAGE

    def test_json_fields_are_english_machine_keys(self, error: PlatformError) -> None:
        payload = json.loads(json_renderer.render_error(error).stdout)
        assert set(payload) == {"schema_version", "error"}
        assert set(payload["error"]) == {"code", "message", "object", "hint"}

    def test_json_unicode_not_escaped(self) -> None:
        err = PlatformError(code="internal_error", message="Непредвиденная ошибка")
        out = json_renderer.render_error(err)
        assert "Непредвиденная ошибка" in out.stdout

    def test_json_rejects_non_platform_error(self) -> None:
        with pytest.raises(TypeError):
            json_renderer.render_error(object())

    def test_json_never_contains_ansi(self, error: PlatformError) -> None:
        assert "\x1b[" not in json_renderer.render_error(error).stdout


class TestColorPolicy:
    """Политика цвета §12.1: NO_COLOR / TERM=dumb / non-TTY, каналы независимы."""

    def test_no_color_presence_disables_even_on_tty(self) -> None:
        # Присутствие NO_COLOR важнее TTY; значение может быть пустым.
        assert console.colors_enabled(FakeStream(True), env={"NO_COLOR": ""}) is False
        assert console.colors_enabled(FakeStream(True), env={"NO_COLOR": "1"}) is False

    def test_term_dumb_disables(self) -> None:
        assert console.colors_enabled(FakeStream(True), env={"TERM": "dumb"}) is False

    def test_non_tty_disables(self) -> None:
        assert console.colors_enabled(FakeStream(False), env={}) is False

    def test_tty_with_clean_env_enables(self) -> None:
        assert console.colors_enabled(FakeStream(True), env={}) is True

    def test_explicit_no_color_flag_disables(self) -> None:
        assert console.colors_enabled(FakeStream(True), no_color=True, env={}) is False

    def test_broken_isatty_disables(self) -> None:
        assert console.colors_enabled(FakeStream(True, fail=True), env={}) is False

    def test_no_color_read_from_live_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NO_COLOR", "1")
        policy = console.ColorPolicy(stdout=FakeStream(True), stderr=FakeStream(True))
        assert policy.stdout_colors() is False
        assert policy.stderr_colors() is False

    def test_term_dumb_read_from_live_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("TERM", "dumb")
        policy = console.ColorPolicy(stdout=FakeStream(True), stderr=FakeStream(True))
        assert policy.stdout_colors() is False
        assert policy.stderr_colors() is False

    def test_channels_decided_independently(self) -> None:
        policy = console.ColorPolicy(env={}, stdout=FakeStream(True), stderr=FakeStream(False))
        assert policy.stdout_colors() is True
        assert policy.stderr_colors() is False
        mirrored = console.ColorPolicy(env={}, stdout=FakeStream(False), stderr=FakeStream(True))
        assert mirrored.stdout_colors() is False
        assert mirrored.stderr_colors() is True

    def test_policy_defaults_to_live_sys_streams(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setattr(sys, "stdout", FakeStream(True))
        monkeypatch.setattr(sys, "stderr", FakeStream(False))
        policy = console.ColorPolicy(env={})
        assert policy.stdout_colors() is True
        assert policy.stderr_colors() is False

    def test_build_console_respects_policy(self) -> None:
        off = console.build_console("stdout", policy=console.ColorPolicy(no_color=True, env={}))
        assert off.no_color is True
        on = console.build_console(
            "stdout",
            policy=console.ColorPolicy(env={}, stdout=FakeStream(True)),
        )
        assert on.no_color is False

    def test_build_console_rejects_unknown_channel(self) -> None:
        with pytest.raises(ValueError):
            console.build_console("stdin")  # type: ignore[arg-type]


class TestRegistry:
    """Экземплярный реестр: register/get, AssertionError для незарегистрированного типа."""

    def test_global_mutable_registry_removed(self) -> None:
        """T3.5/M8: глобального ``RENDERERS``/функций регистрации в модуле нет."""
        assert not hasattr(renderers, "RENDERERS")
        assert not hasattr(renderers, "register")
        assert not hasattr(renderers, "get")

    def test_register_and_get_by_type(self, registry: RendererRegistry) -> None:
        def fake_renderer(result: object) -> RenderedOut:
            return RenderedOut(stderr=f"handled {type(result).__name__}")

        class CustomResult:
            pass

        registry.register(CustomResult, fake_renderer)
        renderer = registry.get(CustomResult)
        assert isinstance(renderer, renderers.Renderer)
        assert renderer.render(CustomResult()) == RenderedOut(stderr="handled CustomResult")

    def test_register_accepts_object_with_render_method(self, error: PlatformError, registry: RendererRegistry) -> None:
        class ObjRenderer:
            def render(self, result: object) -> RenderedOut:
                return RenderedOut(stdout="via-method")

        registry.register(PlatformError, ObjRenderer())
        assert registry.get(PlatformError).render(error) == RenderedOut(stdout="via-method")

    def test_get_unregistered_type_raises_assertion_with_name(self, registry: RendererRegistry) -> None:
        class UnregisteredResult:
            pass

        with pytest.raises(AssertionError) as excinfo:
            registry.get(UnregisteredResult)
        assert "UnregisteredResult" in str(excinfo.value)

    def test_register_by_platform_error_type(self, error: PlatformError, registry: RendererRegistry) -> None:
        registry.register(PlatformError, lambda result: RenderedOut(stderr="by-type"))
        assert registry.get(PlatformError).render(error) == RenderedOut(stderr="by-type")

    def test_register_rejects_non_type_key(self, registry: RendererRegistry) -> None:
        with pytest.raises(TypeError):
            registry.register("PlatformError", lambda result: RenderedOut())  # type: ignore[arg-type]

    def test_register_defaults_text_goes_to_stderr(self, error: PlatformError, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry, fmt="text")
        out = registry.get(PlatformError).render(error)
        assert out.stdout == ""
        assert out.stderr == GOLDEN_EXPECTED_STDERR

    def test_register_defaults_json_goes_to_stdout(self, error: PlatformError, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry, fmt="json")
        out = registry.get(PlatformError).render(error)
        assert out.stderr == ""
        assert json.loads(out.stdout)["schema_version"] == 1

    def test_register_defaults_default_format_is_text(self, error: PlatformError, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry)
        out = registry.get(PlatformError).render(error)
        assert out.stderr != "" and out.stdout == ""

    def test_register_defaults_rejects_unknown_format(self, registry: RendererRegistry) -> None:
        with pytest.raises(ValueError):
            renderers.register_defaults(registry, fmt="ndjson")  # type: ignore[arg-type]

    def test_register_defaults_binds_color_policy(self, error: PlatformError, registry: RendererRegistry) -> None:
        policy = console.ColorPolicy(env={}, stderr=FakeStream(True))
        renderers.register_defaults(registry, fmt="text", color_policy=policy)
        out = registry.get(PlatformError).render(error)
        assert "\x1b[31m" in out.stderr

    def test_register_defaults_text_color_off_for_non_tty(
        self, error: PlatformError, registry: RendererRegistry
    ) -> None:
        policy = console.ColorPolicy(env={}, stderr=FakeStream(False))
        renderers.register_defaults(registry, fmt="text", color_policy=policy)
        out = registry.get(PlatformError).render(error)
        assert "\x1b[" not in out.stderr

    def test_two_registries_are_independent(self, error: PlatformError) -> None:
        """T3.5: экземпляры реестра не влияют друг на друга (разные форматы/compact)."""
        text_registry = RendererRegistry()
        json_registry = RendererRegistry()
        renderers.register_defaults(text_registry, fmt="text")
        renderers.register_defaults(json_registry, fmt="json")

        text_out = text_registry.get(PlatformError).render(error)
        json_out = json_registry.get(PlatformError).render(error)
        assert text_out.stderr != "" and text_out.stdout == ""
        assert json_out.stdout != "" and json_out.stderr == ""

        class OnlyText:
            pass

        text_registry.register(OnlyText, lambda result: RenderedOut(stdout="text-only"))
        assert OnlyText in text_registry
        assert OnlyText not in json_registry
        with pytest.raises(AssertionError, match="OnlyText"):
            json_registry.get(OnlyText)


class TestTextRendering:
    """Текстовый рендерер: 4 вопроса §12.3, цвета опциональны."""

    def test_text_rejects_non_platform_error(self) -> None:
        with pytest.raises(TypeError):
            text_renderer.render_error(object())

    def test_object_line_rendered(self) -> None:
        err = PlatformError(code="service_not_found", message="Сервис не найден.", object="api")
        out = text_renderer.render_error(err)
        assert out.stderr == ("✘ Сервис не найден.\n  Объект: api\n  Подсказка: platform service list --json\n")

    def test_no_hint_no_object_single_line(self) -> None:
        err = PlatformError(code="cancelled", message="Операция прервана по Ctrl-C; ничего не изменено.")
        out = text_renderer.render_error(err)
        assert out.stderr == "✘ Операция прервана по Ctrl-C; ничего не изменено.\n"

    def test_color_disabled_by_default(self, error: PlatformError) -> None:
        assert "\x1b[" not in text_renderer.render_error(error).stderr

    def test_color_enabled_via_policy(self, error: PlatformError) -> None:
        policy = console.ColorPolicy(env={}, stderr=FakeStream(True))
        out = text_renderer.render_error(error, policy)
        assert "\x1b[31m" in out.stderr
        assert out.stderr.endswith("\x1b[0m\n") or "\x1b[0m\n  Подсказка" in out.stderr

    def test_color_disabled_by_no_color_env(self, error: PlatformError, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NO_COLOR", "")
        policy = console.ColorPolicy(stderr=FakeStream(True))
        assert "\x1b[" not in text_renderer.render_error(error, policy).stderr

    def test_output_independent_of_width(self, error: PlatformError, monkeypatch: pytest.MonkeyPatch) -> None:
        outputs = []
        for columns in ("60", "80", "120"):
            monkeypatch.setenv("COLUMNS", columns)
            outputs.append(text_renderer.render_error(error).stderr)
        assert outputs[0] == outputs[1] == outputs[2]


class TestGolden:
    """Golden-снапшот текстового рендера (в снапшоте внутри теста, без файлов)."""

    def test_command_moved_golden(self, error: PlatformError) -> None:
        out = text_renderer.render_error(error)
        assert out.stderr == GOLDEN_EXPECTED_STDERR
        assert out.stdout == ""

    def test_command_moved_matches_section_7_5(self, error: PlatformError) -> None:
        # Образец §7.5: маркер, «Было/Стало» через message, подсказка в конце.
        stderr = text_renderer.render_error(error).stderr
        assert stderr.startswith("✘ Команда изменена в platform v2.\n")
        assert "  Было:     platform deploy api\n" in stderr
        assert "  Стало:    platform service deploy api\n" in stderr
        assert stderr.endswith("  Подсказка: platform --help; заглушки будут удалены в v2.1\n")


# ---------------------------------------------------------------------------
# T11: рендереры StatusReport / ServiceCatalog / InfoReport (text + json),
# виджеты (таблицы, маркеры Прил. D, компакт), golden 60/80/120 + NO_COLOR.
# ---------------------------------------------------------------------------

from datetime import UTC, datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402

from apps_platform.core.models import (  # noqa: E402
    BackupRow,
    CatalogEntry,
    ContainerRef,
    DependencyStatus,
    EnvironmentFacts,
    FailureKind,
    Finding,
    FindingLevel,
    FixSuggestion,
    HealthResult,
    HealthRow,
    HealthState,
    InfoPaths,
    InfoReport,
    Observation,
    ObservationSource,
    ProjectRootSource,
    ResourceRow,
    Routing,
    RoutingEntry,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceRef,
    ServiceState,
    ServiceStatusRow,
    StatusReport,
    StatusSummary,
    Visibility,
)
from apps_platform.core.validators import CHECKS  # noqa: E402
from apps_platform.ui import widgets  # noqa: E402
from apps_platform.ui.renderers.text import IncrementalStatus  # noqa: E402

#: Фиксированный момент «сейчас» и база наблюдений — детерминизм golden (§2 п.3).
NOW = datetime(2026, 10, 7, 12, 0, 10, tzinfo=UTC)
BASE = datetime(2026, 10, 7, 12, 0, 0, tzinfo=UTC)

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "golden"


def _ref(name: str, visibility: Visibility, routing: Routing | None = None) -> ServiceRef:
    return ServiceRef(
        name=name, path=Path(f"services/{visibility.value}/{name}"), visibility=visibility, routing=routing
    )


#: Имена/URL фикстур (фиксируют, какие колонки и ширины видны в golden).
API = _ref("api", Visibility.PUBLIC, Routing.DOMAIN)
WEB = _ref("web", Visibility.PUBLIC, Routing.SUBFOLDER)
IMAP = _ref("imap-proxy", Visibility.INTERNAL, Routing.NONE)
LEGACY = _ref("legacy", Visibility.PUBLIC, Routing.DOMAIN)


def _full_report() -> StatusReport:
    """Полный status в духе §9.1: 4 сервиса, health, 2 problems, backups недоступны."""
    services = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            ServiceStatusRow(
                service=API,
                visibility=Visibility.PUBLIC,
                state=ServiceState.RUNNING,
                routing_label="https://api.example.test",
                url="https://api.example.test",
                containers=[ContainerRef(name="api-web", state="running", health="healthy")],
            ),
            ServiceStatusRow(
                service=WEB,
                visibility=Visibility.PUBLIC,
                state=ServiceState.RUNNING,
                routing_label="https://example.test/web",
                url="https://example.test/web",
            ),
            ServiceStatusRow(
                service=IMAP,
                visibility=Visibility.INTERNAL,
                state=ServiceState.RUNNING,
                routing_label=widgets.NO_HTTP_LABEL,
                url=None,
            ),
            ServiceStatusRow(
                service=LEGACY,
                visibility=Visibility.PUBLIC,
                state=ServiceState.EXITED,
                routing_label="https://legacy.example.test",
                url="https://legacy.example.test",
            ),
        ],
        observations=[
            Observation(source=ObservationSource.FILESYSTEM, observed_at=BASE),
            Observation(source=ObservationSource.DOCKER, observed_at=BASE),
        ],
    )
    health = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            HealthRow(
                service=API,
                result=HealthResult(
                    state=HealthState.FAILING,
                    source=ObservationSource.DIRECT_PROBE,
                    observed_at=BASE,
                    history="падает 12 мин",
                    history_source=ObservationSource.MASTER,
                    history_observed_at=BASE,
                ),
            ),
            HealthRow(
                service=WEB,
                result=HealthResult(state=HealthState.OK, source=ObservationSource.DIRECT_PROBE, observed_at=BASE),
            ),
            HealthRow(
                service=IMAP,
                result=HealthResult(
                    state=HealthState.NOT_CONFIGURED, source=ObservationSource.FILESYSTEM, observed_at=BASE
                ),
            ),
        ],
        observations=[
            Observation(source=ObservationSource.DIRECT_PROBE, observed_at=BASE),
            Observation(source=ObservationSource.MASTER, observed_at=BASE),
        ],
    )
    problems = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            Finding(
                level=FindingLevel.ERROR,
                check="manifest/visibility-dir",
                object="services/internal/legacy",
                message="visibility=public, но сервис лежит в services/internal/",
                service=LEGACY,
                fix=FixSuggestion(
                    description="переместить каталог в services/public/",
                    commands=(("mv", "services/internal/legacy", "services/public/legacy"),),
                    risky=True,
                ),
            ),
            Finding(
                level=FindingLevel.ERROR,
                check="network/membership",
                object="api-web",
                message="контейнер 'api-web' не в platform_network (сети: default)",
                service=API,
            ),
        ],
    )
    backups = SectionResult(
        state=SectionState.UNAVAILABLE,
        observations=[Observation(source=ObservationSource.MASTER, observed_at=BASE, note="Master API недоступен")],
    )
    return StatusReport(
        scope=None,
        complete=False,
        sections={"services": services, "health": health, "problems": problems, "backups": backups},
        summary=StatusSummary(services_total=4, services_running=2, attention=2, problems=2),
        sources=[
            ObservationSource.FILESYSTEM,
            ObservationSource.DOCKER,
            ObservationSource.CADDY,
            ObservationSource.DIRECT_PROBE,
        ],
        elapsed_s=1.4,
    )


def _partial_report() -> StatusReport:
    """Частичный status: health partial, resources/backups недоступны, одна warning-проблема."""
    services = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            ServiceStatusRow(
                service=API,
                visibility=Visibility.PUBLIC,
                state=ServiceState.RUNNING,
                routing_label="https://api.example.test",
                url="https://api.example.test",
            ),
            ServiceStatusRow(
                service=IMAP,
                visibility=Visibility.INTERNAL,
                state=ServiceState.DEGRADED,
                routing_label=widgets.NO_HTTP_LABEL,
                url=None,
                containers=[
                    ContainerRef(name="imap-proxy-1", state="running", health="healthy"),
                    ContainerRef(name="imap-proxy-2", state="exited"),
                ],
            ),
        ],
        observations=[Observation(source=ObservationSource.FILESYSTEM, observed_at=BASE)],
    )
    health = SectionResult(
        state=SectionState.PARTIAL,
        data=[
            HealthRow(
                service=API,
                result=HealthResult(state=HealthState.UNKNOWN, source=ObservationSource.DIRECT_PROBE, observed_at=BASE),
            )
        ],
        observations=[
            Observation(source=ObservationSource.DIRECT_PROBE, observed_at=BASE),
            Observation(
                source=ObservationSource.MASTER,
                observed_at=BASE,
                stale=True,
                note="health-snapshot недоступен, обогащения нет",
            ),
        ],
    )
    problems = SectionResult(
        state=SectionState.COMPLETE,
        findings=[
            Finding(
                level=FindingLevel.WARNING,
                check="manifest/routing",
                object="services/public/web/service.yml",
                message="поле routing отсутствует; задайте routing: none, если сервис без HTTP-роутинга",
                service=WEB,
            )
        ],
    )
    resources = SectionResult(
        state=SectionState.UNAVAILABLE,
        observations=[Observation(source=ObservationSource.DOCKER, observed_at=BASE, note="docker stats недоступен")],
    )
    backups = SectionResult(
        state=SectionState.UNAVAILABLE,
        observations=[Observation(source=ObservationSource.MASTER, observed_at=BASE, note="connection refused")],
    )
    return StatusReport(
        scope=None,
        complete=False,
        sections={
            "services": services,
            "health": health,
            "problems": problems,
            "resources": resources,
            "backups": backups,
        },
        summary=StatusSummary(services_total=2, services_running=1, attention=1, problems=1),
        sources=[ObservationSource.FILESYSTEM, ObservationSource.DOCKER],
        elapsed_s=0.9,
    )


def _single_report() -> StatusReport:
    """`platform2 status api` (§4): компактная строка одного сервиса."""
    services = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            ServiceStatusRow(
                service=API,
                visibility=Visibility.PUBLIC,
                state=ServiceState.RUNNING,
                routing_label="https://api.example.test",
                url="https://api.example.test",
            )
        ],
        observations=[Observation(source=ObservationSource.FILESYSTEM, observed_at=BASE)],
    )
    health = SectionResult(
        state=SectionState.COMPLETE,
        data=[
            HealthRow(
                service=API,
                result=HealthResult(
                    state=HealthState.OK, source=ObservationSource.DIRECT_PROBE, observed_at=NOW - timedelta(seconds=3)
                ),
            )
        ],
        observations=[Observation(source=ObservationSource.DIRECT_PROBE, observed_at=BASE)],
    )
    return StatusReport(
        scope=[API],
        complete=True,
        sections={"services": services, "health": health},
        summary=StatusSummary(services_total=1, services_running=1, attention=0, problems=0),
        sources=[ObservationSource.DIRECT_PROBE],
        elapsed_s=0.2,
    )


def _catalog() -> ServiceCatalog:
    """Каталог §7/§4.4: domain, subfolder, `routing: none`, забытое поле routing."""
    return ServiceCatalog(
        observed_at=BASE,
        entries=[
            CatalogEntry(
                name="api",
                visibility=Visibility.PUBLIC,
                routing_label="https://api.example.test",
                path=Path("services/public/api"),
                manifest_path=Path("services/public/api/service.yml"),
                url="https://api.example.test",
                routes=[
                    RoutingEntry(
                        type=Routing.DOMAIN, domain="api.example.test", internal_port=8000, container_name="api-web"
                    )
                ],
            ),
            CatalogEntry(
                name="web",
                visibility=Visibility.PUBLIC,
                routing_label="https://example.test/web",
                path=Path("services/public/web"),
                manifest_path=Path("services/public/web/service.yml"),
                url="https://example.test/web",
                routes=[
                    RoutingEntry(
                        type=Routing.SUBFOLDER,
                        base_domain="example.test",
                        path="/web",
                        internal_port=8080,
                        container_name="web",
                    )
                ],
            ),
            CatalogEntry(
                name="imap-proxy",
                visibility=Visibility.INTERNAL,
                routing_label=widgets.NO_HTTP_LABEL,
                path=Path("services/internal/imap-proxy"),
                manifest_path=Path("services/internal/imap-proxy/service.yml"),
                url=None,
            ),
            CatalogEntry(
                name="legacy",
                visibility=Visibility.PUBLIC,
                routing_label=widgets.NO_URL_LABEL,
                path=Path("services/public/legacy"),
                manifest_path=Path("services/public/legacy/service.yml"),
                url=None,
            ),
        ],
    )


def _info() -> InfoReport:
    """`platform2 info` (§7): master недоступен — version null, note заполнен."""
    return InfoReport(
        cli_version="2.0.0.dev",
        project_root=Path("/apps"),
        project_root_source=ProjectRootSource.MARKER,
        paths=InfoPaths(
            ops_config=Path("/apps/.ops-config.yml"),
            user_config=Path("~/.config/platform/config.yml"),
            cache_dir=Path("~/.cache/platform"),
            locks_dir=Path("/apps/.platform-locks"),
            services_root=Path("/apps/services"),
            core_root=Path("/apps/_core"),
            caddy_conf_d=Path("/apps/_core/caddy/conf.d"),
        ),
        dependencies=[
            DependencyStatus(name="docker", available=True, version="5.0.0"),
            DependencyStatus(name="caddy", available=True, version="2.11.2"),
            DependencyStatus(
                name="master",
                available=False,
                version=None,
                note="connection refused",
                failure_kind=FailureKind.TRANSPORT_UNREACHABLE,
            ),
        ],
        environment=EnvironmentFacts(
            no_color=False, term="xterm", platform_env=None, ssl_verify=True, containerized=False
        ),
    )


#: Таблица маркеров §3.1 дословно: значение → (маркер, текст-дубль, цвет).
MARKERS_3_1 = {
    ServiceState.RUNNING: ("●", "running", "green"),
    ServiceState.DEGRADED: ("◐", "degraded", "yellow"),
    ServiceState.STARTING: ("◔", "starting", "yellow"),
    ServiceState.RESTARTING: ("◔", "restarting", "yellow"),
    ServiceState.NOT_DEPLOYED: ("◇", "not deployed", "dim"),
    ServiceState.EXITED: ("○", "exited", "red"),
    ServiceState.UNHEALTHY: ("✳", "unhealthy", "red"),
    ServiceState.CRASH_LOOP: ("✳", "crash-loop", "red"),
    ServiceState.UNKNOWN: ("?", "unknown", "dim"),
}


class TestWidgetsMarkers:
    """Маркеры/текст-дубли/цвета §3.1 и Прил. D — дословно."""

    @pytest.mark.parametrize(("state", "expected"), sorted(MARKERS_3_1.items(), key=lambda item: item[0].value))
    def test_service_state_marker_text_color(self, state: ServiceState, expected: tuple[str, str, str]) -> None:
        marker, text, color = expected
        assert widgets.SERVICE_STATE_MARKER[state] == marker
        assert widgets.SERVICE_STATE_TEXT[state] == text
        assert widgets.SERVICE_STATE_COLOR[state] == color
        assert widgets.status_cell(state) == f"{marker} {text}"

    def test_unknown_always_carries_reason(self) -> None:
        cell = widgets.status_cell(ServiceState.UNKNOWN, reason="неизвестное состояние контейнеров: paused")
        assert cell == "? unknown: неизвестное состояние контейнеров: paused"

    def test_health_cells_appendix_d(self) -> None:
        assert widgets.health_cell(HealthState.OK) == "✔ ok"
        assert widgets.health_cell(HealthState.FAILING) == "✘ failing"
        unknown = widgets.health_cell(HealthState.UNKNOWN, reason="Master API недоступен")
        assert unknown == "? unknown: Master API недоступен"
        assert widgets.health_cell(HealthState.NOT_CONFIGURED) == "не настроен"
        assert "порт-сервис" in widgets.health_cell(HealthState.NOT_APPLICABLE)

    def test_colors_follow_3_1(self) -> None:
        assert widgets.status_cell(ServiceState.RUNNING, colors=True) == "\x1b[32m● running\x1b[0m"
        assert widgets.status_cell(ServiceState.CRASH_LOOP, colors=True) == "\x1b[31m✳ crash-loop\x1b[0m"
        assert widgets.status_cell(ServiceState.NOT_DEPLOYED, colors=True) == "\x1b[2m◇ not deployed\x1b[0m"

    def test_canonical_section_order(self) -> None:
        assert widgets.CANONICAL_SECTIONS == ("services", "health", "problems", "resources", "backups")

    def test_url_labels_match_filesystem_rule(self) -> None:
        # §4.4: тексты колонки URL фиксированы спекой; ui и sources обязаны совпадать.
        from apps_platform.sources import filesystem

        assert widgets.NO_HTTP_LABEL == filesystem.NO_HTTP_LABEL == "(порт-сервис, HTTP-роутинга нет)"
        assert widgets.NO_URL_LABEL == filesystem.NO_URL_LABEL == "URL отсутствует"


class TestStatusTextGolden:
    """Golden-снапшоты status: полный/частичный/один сервис × 60/80/120 (batch, без цвета)."""

    @pytest.mark.parametrize("width", [60, 80, 120])
    @pytest.mark.parametrize(
        "report_factory,name", [(_full_report, "full"), (_partial_report, "partial"), (_single_report, "single")]
    )
    def test_golden(self, report_factory, name: str, width: int) -> None:
        out = text_renderer.render_status(report_factory(), width=width, now=NOW)
        expected = (GOLDEN_DIR / f"status_{name}_w{width}.txt").read_text(encoding="utf-8")
        assert out.stdout == expected
        assert out.stderr == ""

    def test_screen_structure_section_9_1(self) -> None:
        screen = text_renderer.render_status(_full_report(), width=80, now=NOW).stdout
        expected_header = "Платформа: 2 из 4 сервисов работают, 2 требуют внимания   [fs+docker+caddy+probe, 1.4s]"
        assert screen.startswith(expected_header)
        assert "  SERVICE     VIS       STATUS     ROUTING / URL" in screen
        assert "Health (прямая проба, кэш Master; проверено 10s назад)" in screen
        assert "  (imap-proxy: health не настроен)" in screen
        assert "Problems (2)" in screen
        assert "Несобрано: backups (Master API недоступен)" in screen
        assert screen.rstrip().endswith("Сводка: 2 проблемы у 2 сервисов → platform2 diag validate")

    def test_markers_and_text_duplicates_in_screen(self) -> None:
        screen = text_renderer.render_status(_full_report(), width=80, now=NOW).stdout
        assert "● running" in screen
        assert "○ exited" in screen
        assert "✘ failing" in screen
        assert "✔ ok" in screen
        assert "(порт-сервис, HTTP-роутинга нет)" in screen
        assert "→ platform2 service logs api --since 10m" in screen

    def test_single_service_compact_line_section_4(self) -> None:
        screen = text_renderer.render_status(_single_report(), width=80, now=NOW).stdout
        assert screen.splitlines()[0] == "api: ● running, health ✔ ok, проверено только что"

    def test_narrow_terminal_switches_to_compact_not_truncation(self) -> None:
        wide = text_renderer.render_status(_full_report(), width=120, now=NOW).stdout
        narrow = text_renderer.render_status(_full_report(), width=60, now=NOW).stdout
        assert "ROUTING / URL" in wide and "ROUTING / URL" not in narrow
        assert "NAME" in narrow and "HEALTH" in narrow
        for line in narrow.splitlines():
            assert not line.endswith("…")

    def test_compact_flag_uses_compact_even_on_wide_terminal(self) -> None:
        screen = text_renderer.render_status(_full_report(), width=120, compact=True, now=NOW).stdout
        assert "ROUTING / URL" not in screen
        assert "Следующий шаг: platform2 service logs api --since 10m" in screen

    def test_render_is_pure(self, capsys: pytest.CaptureFixture[str]) -> None:
        text_renderer.render_status(_full_report(), width=80, now=NOW)
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""

    def test_rejects_wrong_type(self) -> None:
        with pytest.raises(TypeError):
            text_renderer.render_status(object())

    def test_section_order_is_canonical(self) -> None:
        # Порядок сбора (partial) не меняет канонический порядок печати.
        shuffled = _partial_report()
        report = StatusReport(
            scope=None,
            complete=False,
            sections={
                "backups": shuffled.sections["backups"],
                "problems": shuffled.sections["problems"],
                "health": shuffled.sections["health"],
                "services": shuffled.sections["services"],
                "resources": shuffled.sections["resources"],
            },
            summary=shuffled.summary,
            sources=shuffled.sources,
            elapsed_s=shuffled.elapsed_s,
        )
        screen = text_renderer.render_status(report, width=80, now=NOW).stdout
        positions = [
            screen.index("SERVICE"),
            screen.index("Health ("),
            screen.index("Problems ("),
            screen.index("Несобрано: resources"),
            screen.index("Несобрано: backups"),
        ]
        assert positions == sorted(positions)


class TestCatalogTextGolden:
    """Golden-снапшоты `service list` (§8: имя, VIS, роутинг, URL) × 60/80/120."""

    @pytest.mark.parametrize("width", [60, 80, 120])
    def test_golden(self, width: int) -> None:
        out = text_renderer.render_catalog(_catalog(), width=width)
        expected = (GOLDEN_DIR / f"list_w{width}.txt").read_text(encoding="utf-8")
        assert out.stdout == expected

    def test_url_column_rule_section_4_4(self) -> None:
        screen = text_renderer.render_catalog(_catalog(), width=120).stdout
        assert "https://api.example.test" in screen
        assert "https://example.test/web" in screen
        assert "(порт-сервис, HTTP-роутинга нет)" in screen
        assert "URL отсутствует" in screen
        assert "localhost:8000" not in screen

    def test_empty_catalog(self) -> None:
        empty = ServiceCatalog(observed_at=BASE, entries=[])
        assert text_renderer.render_catalog(empty, width=80).stdout == "Сервисы не найдены.\n"

    def test_rejects_wrong_type(self) -> None:
        with pytest.raises(TypeError):
            text_renderer.render_catalog(object())


class TestInfoTextGolden:
    """Golden-снапшоты `info` (§8: CLI / пути / зависимости / окружение) × 60/80/120."""

    @pytest.mark.parametrize("width", [60, 80, 120])
    def test_golden(self, width: int) -> None:
        out = text_renderer.render_info(_info(), width=width)
        expected = (GOLDEN_DIR / f"info_w{width}.txt").read_text(encoding="utf-8")
        assert out.stdout == expected

    def test_sections_present(self) -> None:
        screen = text_renderer.render_info(_info(), width=80).stdout
        for title in ("CLI", "Пути", "Зависимости", "Окружение"):
            assert title in screen
        assert "недоступен (connection refused)" in screen
        assert "корень проекта: /apps (marker)" in screen

    def test_values_without_source_are_omitted_not_question_marks(self) -> None:
        # Регрессия ⁶: нет колонок/строк вида `Available: ?`.
        screen = text_renderer.render_info(_info(), width=80).stdout
        assert "PLATFORM_ENV" not in screen
        assert "?" not in screen

    def test_rejects_wrong_type(self) -> None:
        with pytest.raises(TypeError):
            text_renderer.render_info(object())


class TestColorAndNoColor:
    """§12.1: NO_COLOR / TERM=dumb / --no-color / non-TTY — вывод без ANSI."""

    def test_color_on_matches_golden_when_no_color_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NO_COLOR", "1")
        policy = console.ColorPolicy(env=dict(**__import__("os").environ), stdout=FakeStream(True))
        out = text_renderer.render_status(_full_report(), width=80, color_policy=policy, now=NOW)
        expected = (GOLDEN_DIR / "status_full_w80.txt").read_text(encoding="utf-8")
        assert out.stdout == expected
        assert "\x1b[" not in out.stdout

    def test_term_dumb_matches_golden(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("TERM", "dumb")
        policy = console.ColorPolicy(env=dict(**__import__("os").environ), stdout=FakeStream(True))
        out = text_renderer.render_status(_full_report(), width=80, color_policy=policy, now=NOW)
        assert "\x1b[" not in out.stdout

    def test_non_tty_matches_golden(self) -> None:
        policy = console.ColorPolicy(env={}, stdout=FakeStream(False))
        out = text_renderer.render_status(_full_report(), width=80, color_policy=policy, now=NOW)
        expected = (GOLDEN_DIR / "status_full_w80.txt").read_text(encoding="utf-8")
        assert out.stdout == expected

    def test_tty_colors_add_ansi_but_keep_text(self) -> None:
        policy = console.ColorPolicy(env={}, stdout=FakeStream(True))
        colored = text_renderer.render_status(_full_report(), width=80, color_policy=policy, now=NOW).stdout
        expected = (GOLDEN_DIR / "status_full_w80.txt").read_text(encoding="utf-8")
        assert "\x1b[32m● running\x1b[0m" in colored
        assert "\x1b[31m○ exited\x1b[0m" in colored
        assert "\x1b[2m" in colored
        assert widgets._ANSI_RE.sub("", colored) == expected

    def test_json_never_contains_ansi(self) -> None:
        for render, result in (
            (json_renderer.render_status, _full_report()),
            (json_renderer.render_catalog, _catalog()),
            (json_renderer.render_info, _info()),
        ):
            assert "\x1b[" not in render(result).stdout


class TestJsonSchemas:
    """JSON-схемы §7: корень-объект, schema_version 1, ровно ключи §7, без human-текста."""

    def test_status_schema_section_7(self) -> None:
        out = json_renderer.render_status(_full_report())
        assert out.stderr == ""
        payload = json.loads(out.stdout)
        assert isinstance(payload, dict)
        assert payload["schema_version"] == 1
        assert set(payload) == {"schema_version", "scope", "complete", "sources", "elapsed_s", "sections", "summary"}
        assert payload["scope"] == "all"
        assert payload["complete"] is False
        assert payload["sources"] == ["filesystem", "docker", "caddy", "direct_probe"]
        assert payload["elapsed_s"] == 1.4
        assert set(payload["summary"]) == {"services_total", "services_running", "attention", "problems"}
        assert payload["summary"] == {"services_total": 4, "services_running": 2, "attention": 2, "problems": 2}

    def test_status_sections_state_and_observations(self) -> None:
        payload = json.loads(json_renderer.render_status(_full_report()).stdout)
        sections = payload["sections"]
        assert sections["services"]["state"] == "complete"
        assert isinstance(sections["services"]["data"], list)
        observation = sections["health"]["observations"][0]
        assert set(observation) == {"source", "stale", "note", "failure_kind"}
        assert observation["failure_kind"] is None
        backups = sections["backups"]
        assert backups["state"] == "unavailable"
        assert "data" not in backups
        assert backups["observations"][0]["note"] == "Master API недоступен"

    def test_status_scope_list_for_single_service(self) -> None:
        payload = json.loads(json_renderer.render_status(_single_report()).stdout)
        assert payload["scope"] == ["api"]
        assert payload["complete"] is True

    def test_service_row_machine_values(self) -> None:
        payload = json.loads(json_renderer.render_status(_full_report()).stdout)
        row = payload["sections"]["services"]["data"][0]
        assert set(row) == {"service", "visibility", "state", "routing", "url", "reason", "containers"}
        assert row["reason"] is None
        assert row["state"] == "running"
        assert row["routing"] == "domain"
        assert row["url"] == "https://api.example.test"
        assert row["containers"] == [{"name": "api-web", "state": "running", "health": "healthy", "restart_count": 0}]
        imap = payload["sections"]["services"]["data"][2]
        assert imap["routing"] == "none" and imap["url"] is None

    def test_finding_validation_view_with_cost(self) -> None:
        payload = json.loads(json_renderer.render_status(_full_report()).stdout)
        finding = payload["sections"]["problems"]["findings"][0]
        assert set(finding) == {"level", "check", "cost", "service", "object", "message", "fix"}
        assert finding["level"] == "error"
        assert finding["check"] == "manifest/visibility-dir"
        assert finding["cost"] == CHECKS["manifest/visibility-dir"].cost.value == "cheap"
        assert finding["service"] == "legacy"
        assert finding["fix"] == {
            "description": "переместить каталог в services/public/",
            "root_cause": None,
            "commands": [["mv", "services/internal/legacy", "services/public/legacy"]],
            "risky": True,
        }

    def test_catalog_schema_section_7(self) -> None:
        payload = json.loads(json_renderer.render_catalog(_catalog()).stdout)
        assert set(payload) == {"schema_version", "source", "observed_at", "services"}
        assert payload["schema_version"] == 1
        assert payload["source"] == "filesystem"
        assert payload["observed_at"] == "2026-10-07T12:00:00Z"
        assert isinstance(payload["services"], list)
        first = payload["services"][0]
        assert set(first) == {"name", "visibility", "routing", "url", "path", "routes"}
        assert first == {
            "name": "api",
            "visibility": "public",
            "routing": "domain",
            "url": "https://api.example.test",
            "path": "services/public/api",
            "routes": [
                {"type": "domain", "domain": "api.example.test", "internal_port": 8000, "container_name": "api-web"}
            ],
        }
        by_name = {service["name"]: service for service in payload["services"]}
        assert by_name["imap-proxy"]["routing"] == "none"
        assert by_name["imap-proxy"]["url"] is None
        assert by_name["legacy"]["routing"] is None

    def test_info_schema_section_7(self) -> None:
        payload = json.loads(json_renderer.render_info(_info()).stdout)
        assert set(payload) == {
            "schema_version",
            "cli_version",
            "project_root",
            "project_root_source",
            "paths",
            "dependencies",
            "environment",
        }
        assert payload["schema_version"] == 1
        assert payload["project_root"] == "/apps"
        assert payload["project_root_source"] == "marker"
        assert set(payload["paths"]) == {
            "ops_config",
            "user_config",
            "cache_dir",
            "locks_dir",
            "services_root",
            "core_root",
            "caddy_conf_d",
        }
        assert payload["paths"]["services_root"] == "/apps/services"
        assert payload["paths"]["core_root"] == "/apps/_core"
        assert payload["paths"]["caddy_conf_d"] == "/apps/_core/caddy/conf.d"
        docker, master = payload["dependencies"][0], payload["dependencies"][2]
        assert docker == {"name": "docker", "version": "5.0.0", "available": True}
        assert master == {
            "name": "master",
            "version": None,
            "available": False,
            "note": "connection refused",
            "failure_kind": "transport_unreachable",
        }
        assert set(payload["environment"]) == {"no_color", "term", "platform_env", "ssl_verify", "containerized"}

    def test_no_human_text_in_stdout(self) -> None:
        for render, result in (
            (json_renderer.render_status, _full_report()),
            (json_renderer.render_catalog, _catalog()),
            (json_renderer.render_info, _info()),
        ):
            out = render(result)
            assert out.stderr == ""
            json.loads(out.stdout)
            assert out.stdout.startswith("{")


class TestColumnOmission:
    """Регрессия ⁶: колонки без данных не рисуются (никаких `Available: ?`)."""

    def test_resources_columns_without_data_are_not_drawn(self) -> None:
        section = SectionResult(
            state=SectionState.COMPLETE,
            data=[ResourceRow(service=API, container="api-web", mem_usage=1048576, mem_limit=536870912)],
        )
        report = StatusReport(
            scope=None,
            complete=True,
            sections={"resources": section},
            summary=StatusSummary(),
            sources=[ObservationSource.DOCKER],
            elapsed_s=1.0,
        )
        screen = text_renderer.render_status(report, width=120, now=NOW).stdout
        assert "MEM" in screen
        for absent in ("LOGS", "CPU", "DISK"):
            assert absent not in screen
        assert "1.0 MiB / 512.0 MiB" in screen

    def test_backups_columns_without_data_are_not_drawn(self) -> None:
        section = SectionResult(
            state=SectionState.COMPLETE,
            data=[BackupRow(service=API, snapshot_id="snap-1", age_s=7200.0)],
        )
        report = StatusReport(
            scope=None,
            complete=True,
            sections={"backups": section},
            summary=StatusSummary(),
            sources=[ObservationSource.MASTER],
            elapsed_s=1.0,
        )
        screen = text_renderer.render_status(report, width=120, now=NOW).stdout
        assert "SNAPSHOT" in screen and "AGE" in screen
        assert "CREATED" not in screen and "SIZE" not in screen
        assert "2 ч назад" in screen

    def test_info_version_column_without_versions(self) -> None:
        report = InfoReport(
            cli_version="2.0.0.dev",
            project_root=Path("/apps"),
            project_root_source=ProjectRootSource.MARKER,
            dependencies=[DependencyStatus(name="master", available=False, note="connection refused")],
        )
        screen = text_renderer.render_info(report, width=80).stdout
        assert "VERSION" not in screen
        assert "недоступен (connection refused)" in screen


class TestIncrementalStatus:
    """Инкрементальный режим TTY (§2 п.3): секции по готовности в каноническом порядке."""

    def test_canonical_order_despite_arrival_order(self) -> None:
        report = _full_report()
        stream = IncrementalStatus(width=80, now=NOW, expected=tuple(report.sections))
        emitted: list[str] = []
        for name in ("backups", "problems", "health", "services"):
            for out in stream.push(name, report.sections[name]):
                emitted.append(out.stdout)
        order = [
            next(i for i, text in enumerate(emitted) if "SERVICE" in text),
            next(i for i, text in enumerate(emitted) if text.startswith("Health (")),
            next(i for i, text in enumerate(emitted) if text.startswith("Problems (")),
            next(i for i, text in enumerate(emitted) if text.startswith("Несобрано: backups")),
        ]
        assert order == sorted(order)

    def test_buffering_until_turn(self) -> None:
        report = _full_report()
        stream = IncrementalStatus(width=80, now=NOW, expected=tuple(report.sections))
        assert stream.push("health", report.sections["health"]) == ()
        ready = stream.push("services", report.sections["services"])
        assert len(ready) == 2
        assert "SERVICE" in ready[0].stdout
        assert ready[1].stdout.startswith("Health (")

    def test_final_page_has_header(self) -> None:
        report = _full_report()
        stream = IncrementalStatus(width=80, now=NOW, expected=tuple(report.sections))
        for name, section in report.sections.items():
            stream.push(name, section)
        final = stream.final(report)
        assert final.stdout == text_renderer.render_status(report, width=80, now=NOW).stdout
        assert final.stdout.startswith("Платформа:")

    def test_unavailable_section_emits_nesobrano(self) -> None:
        report = _full_report()
        stream = IncrementalStatus(width=80, now=NOW, expected=("backups",))
        outs = stream.push("backups", report.sections["backups"])
        assert len(outs) == 1
        assert outs[0].stdout == "Несобрано: backups (Master API недоступен)\n\n"

    def test_pure(self, capsys: pytest.CaptureFixture[str]) -> None:
        report = _full_report()
        stream = IncrementalStatus(width=80, now=NOW, expected=tuple(report.sections))
        stream.push("services", report.sections["services"])
        stream.final(report)
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""


class TestTextJsonDifferences:
    """Text и JSON смотрят на один результат: человеку маркеры/русский, машине — значения."""

    def test_text_has_markers_json_has_machine_values(self) -> None:
        report = _full_report()
        screen = text_renderer.render_status(report, width=80, now=NOW).stdout
        payload = json.loads(json_renderer.render_status(report).stdout)
        assert "● running" in screen
        assert "●" not in json_renderer.render_status(report).stdout
        assert payload["sections"]["services"]["data"][0]["state"] == "running"
        assert "crash-loop" not in json_renderer.render_status(report).stdout

    def test_catalog_text_has_url_rule_labels_json_has_null(self) -> None:
        catalog = _catalog()
        screen = text_renderer.render_catalog(catalog, width=120).stdout
        payload = json.loads(json_renderer.render_catalog(catalog).stdout)
        assert "(порт-сервис, HTTP-роутинга нет)" in screen
        by_name = {service["name"]: service for service in payload["services"]}
        assert by_name["imap-proxy"]["url"] is None
        assert by_name["imap-proxy"]["routing"] == "none"
        assert "URL отсутствует" not in json_renderer.render_catalog(catalog).stdout


class TestRegistryDefaultsAdditive:
    """`register_defaults` расширяется аддитивно: PlatformError + отчёты P2."""

    def test_text_registers_reports_and_keeps_error(self, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry, fmt="text")
        for result_type in (PlatformError, StatusReport, ServiceCatalog, InfoReport):
            assert registry.get(result_type) is not None

    def test_json_registers_reports_and_keeps_error(self, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry, fmt="json")
        out = registry.get(StatusReport).render(_full_report())
        json.loads(out.stdout)
        error_out = registry.get(PlatformError).render(PlatformError(code="cancelled", message="x"))
        assert error_out.stderr != "" or error_out.stdout != ""

    def test_text_reports_go_to_stdout(self, registry: RendererRegistry) -> None:
        renderers.register_defaults(registry, fmt="text")
        out = registry.get(StatusReport).render(_full_report())
        assert out.stdout != "" and out.stderr == ""

    def test_compact_from_register_defaults_changes_status_text(self, registry: RendererRegistry) -> None:
        """T3.5: ``compact`` (``UserPrefs.compact``) реально меняет текстовый status."""
        renderers.register_defaults(registry, fmt="text", width=120, compact=True)
        out = registry.get(StatusReport).render(_full_report())
        assert "ROUTING / URL" not in out.stdout
        assert "NAME" in out.stdout

    def test_incremental_status_renderer_renders_final_page(self) -> None:
        """T3.5: incremental-рендерер отдаёт ту же финальную страницу (TTY-путь)."""
        renderer = text_renderer.IncrementalStatusRenderer(width=80, now=NOW)
        out = renderer.render(_full_report())
        assert out == text_renderer.render_status(_full_report(), width=80, now=NOW)
        assert isinstance(renderer.stream(_full_report()), IncrementalStatus)
        with pytest.raises(TypeError):
            renderer.render(object())

    def test_incremental_status_renderer_respects_compact_and_color_policy(self) -> None:
        policy = console.ColorPolicy(env={}, stdout=FakeStream(True))
        renderer = text_renderer.IncrementalStatusRenderer(width=80, compact=True, color_policy=policy, now=NOW)
        out = renderer.render(_full_report())
        assert "ROUTING / URL" not in out.stdout
        assert "\x1b[" not in text_renderer.IncrementalStatusRenderer(width=80, now=NOW).render(_full_report()).stdout
        colored = text_renderer.IncrementalStatusRenderer(width=80, color_policy=policy, now=NOW).render(_full_report())
        assert "\x1b[" in colored.stdout


class TestAdditiveFieldsT34:
    """T3.4: аддитивные поля JSON и отображение reason/history provenance/stale."""

    def test_health_row_history_provenance_json_fields(self) -> None:
        section = SectionResult(
            state=SectionState.COMPLETE,
            data=[
                HealthRow(
                    service=API,
                    result=HealthResult(
                        state=HealthState.FAILING,
                        source=ObservationSource.DIRECT_PROBE,
                        observed_at=BASE,
                        reason="HTTP 500",
                        failure_kind=FailureKind.HTTP_NON_2XX,
                        history="падает 12 мин",
                        history_source=ObservationSource.MASTER,
                        history_observed_at=BASE,
                        history_stale=True,
                    ),
                )
            ],
            observations=[
                Observation(
                    source=ObservationSource.MASTER,
                    observed_at=BASE,
                    stale=True,
                    note="404",
                    failure_kind=FailureKind.HTTP_NON_2XX,
                )
            ],
        )
        report = StatusReport(
            scope=[API],
            complete=True,
            sections={"health": section},
            summary=StatusSummary(),
            sources=[ObservationSource.DIRECT_PROBE, ObservationSource.MASTER],
            elapsed_s=0.1,
        )

        payload = json.loads(json_renderer.render_status(report).stdout)
        row = payload["sections"]["health"]["data"][0]
        assert row["source"] == "direct_probe"
        assert row["failure_kind"] == "http_non_2xx"
        assert row["history"] == "падает 12 мин"
        assert row["history_source"] == "master"
        assert row["history_observed_at"] == "2026-10-07T12:00:00Z"
        assert row["history_stale"] is True
        observation = payload["sections"]["health"]["observations"][0]
        assert observation["failure_kind"] == "http_non_2xx"
        assert observation["note"] == "404"
        assert observation["stale"] is True

    def test_history_text_shows_master_provenance_and_stale(self) -> None:
        section = SectionResult(
            state=SectionState.COMPLETE,
            data=[
                HealthRow(
                    service=API,
                    result=HealthResult(
                        state=HealthState.FAILING,
                        source=ObservationSource.DIRECT_PROBE,
                        observed_at=BASE,
                        history="падает 12 мин",
                        history_source=ObservationSource.MASTER,
                        history_observed_at=BASE,
                        history_stale=True,
                    ),
                )
            ],
            observations=[Observation(source=ObservationSource.DIRECT_PROBE, observed_at=BASE)],
        )
        report = StatusReport(
            scope=None,
            complete=True,
            sections={"health": section},
            summary=StatusSummary(),
            sources=[ObservationSource.DIRECT_PROBE],
            elapsed_s=0.1,
        )

        screen = text_renderer.render_status(report, width=100, now=NOW).stdout

        assert "падает 12 мин (master)" in screen
        assert "устарело" in screen
        assert "(direct_probe)" not in screen

    def test_service_unknown_reason_in_text_and_json(self) -> None:
        section = SectionResult(
            state=SectionState.COMPLETE,
            data=[
                ServiceStatusRow(
                    service=API,
                    visibility=Visibility.PUBLIC,
                    state=ServiceState.UNKNOWN,
                    routing_label="https://api.example.test",
                    url="https://api.example.test",
                    reason="Docker недоступен",
                )
            ],
            observations=[Observation(source=ObservationSource.DOCKER, observed_at=BASE)],
        )
        report = StatusReport(
            scope=None,
            complete=True,
            sections={"services": section},
            summary=StatusSummary(),
            sources=[ObservationSource.DOCKER],
            elapsed_s=0.1,
        )

        screen = text_renderer.render_status(report, width=120, now=NOW).stdout
        payload = json.loads(json_renderer.render_status(report).stdout)

        assert "? unknown: Docker недоступен" in screen
        assert payload["sections"]["services"]["data"][0]["reason"] == "Docker недоступен"

    def test_info_text_shows_appconfig_paths_and_failure_kind(self) -> None:
        screen = text_renderer.render_info(_info(), width=80).stdout
        assert "/apps/services" in screen
        assert "/apps/_core" in screen
        assert "/apps/_core/caddy/conf.d" in screen
        assert "transport_unreachable" in screen
