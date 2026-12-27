"""Тесты T8: ``apps_platform/cli.py`` — общие опции, Ctx/build_ctx, boundary.

Критерии приёмки T8 (бэклог, tech spec §3/§5/§6/§10):

- :func:`extract_global_opts` — позиционная инвариантность общих опций §7.4,
  ``--project-dir`` в двух формах, ``--json`` → ``no_input``, остаток argv
  не трогается; чистая функция, без Typer;
- :func:`build_ctx` — composition root: fake-адаптеры через конструктор
  (не патчи), ``Ctx`` frozen, поля — runtime_checkable-порты ``core.ports``;
  отсутствие ops-конфига → ``PlatformError(config_not_found)`` exit 3;
  отсутствие рендерера → ``AssertionError`` при сборке;
- boundary :func:`run_app`/:func:`main` — ``--help`` exit 0 без конфига,
  заглушки скрыты, ``PlatformError`` → exit 2 (не 1: frozen-обход больше
  не нужен после фикса ``core/errors.py``), неожиданное → exit 1
  (traceback только при ``--verbose``), ``--json`` ошибки в stdout.

Только конструкторы/параметры — патчи внутренних имён v2 запрещены (§10.6).
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest
import typer
from typer.core import TyperGroup
from typer.testing import CliRunner

from apps_platform.cli import (
    Ctx,
    GlobalOpts,
    build_ctx,
    create_app,
    extract_global_opts,
    main,
    run_app,
)
from apps_platform.commands import platform_ops as platform_ops_commands
from apps_platform.commands import service as service_commands
from apps_platform.commands import status as status_commands
from apps_platform.commands.legacy import LEGACY_MOVES
from apps_platform.config import AppConfig
from apps_platform.core import ports
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    DeadlinePolicy,
    ExecutionContext,
    InfoReport,
    ObservationSource,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceRef,
    ServiceState,
    ServiceStatusRow,
    SourceOutcome,
    StatusReport,
    StatusSummary,
    Visibility,
)
from apps_platform.ui.renderers import RendererRegistry
from apps_platform.ui.renderers import text as text_renderer


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Чистое окружение конфига (как в test_config_v2): env снят, user config в tmp."""
    for var in (
        "OPS_PROJECT_ROOT",
        "OPS_CONFIG_PATH",
        "SERVICES_ROOT",
        "PLATFORM_ENV",
        "PLATFORM_SSL_VERIFY",
        "PLATFORM_API_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Валидный проект: ``--project-dir`` указывает сюда, ops-конфиг есть."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".ops-config.yml").write_text("master_url: http://master.test\n", encoding="utf-8")
    return root


# --- fake-адаптеры (подмена портов через конструктор Ctx, принцип §10.6) ------


class FakeDiscovery:
    def list_services(self, ctx: ExecutionContext | None = None) -> list[object]:
        return []

    def list_manifests(self, ctx: ExecutionContext | None = None) -> list[object]:
        return []

    def manifest_issues(self) -> list[object]:
        return []

    def catalog(self, ctx: ExecutionContext | None = None) -> object:
        return None


class FakeDocker:
    def container_facts(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[object]]:
        return SourceOutcome.empty(data=[])

    def service_stats(
        self,
        matches: list[object],
        ctx: ExecutionContext | None = None,
    ) -> SourceOutcome[list[object]]:
        return SourceOutcome.empty(data=[])

    def engine_info(self) -> object:
        return None


class FakeCaddy:
    def routes(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[object]]:
        return SourceOutcome.empty(data=[])


class FakeMaster:
    def info(self, ctx: ExecutionContext | None = None) -> object:
        return None

    def health_snapshot(self, ctx: ExecutionContext | None = None) -> SourceOutcome[object]:
        return SourceOutcome.empty(data=None)

    def last_backups(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[object]]:
        return SourceOutcome.empty(data=[])


class FakeProber:
    def probe(self, target: object, ctx: ExecutionContext | None = None) -> object:
        return None


class FakeLocks:
    def acquire(self, key: str) -> object:
        return None


class FakeCache:
    def get(self, key: str) -> object:
        return None


class FakeJournal:
    def record(self, event: str) -> object:
        return None


_Unregistered = type("_Unregistered", (), {})


def _minimal_status_report() -> StatusReport:
    """Минимальный ``StatusReport`` с одним сервисом — для проверки compact/prefs."""
    ref = ServiceRef(name="demo", path=Path("services/public/demo"), visibility=Visibility.PUBLIC)
    row = ServiceStatusRow(
        service=ref,
        visibility=Visibility.PUBLIC,
        state=ServiceState.RUNNING,
        routing_label="https://demo.example.test",
        url="https://demo.example.test",
    )
    return StatusReport(
        complete=True,
        sections={"services": SectionResult(state=SectionState.COMPLETE, data=[row])},
        summary=StatusSummary(services_total=1, services_running=1, attention=0, problems=0),
        sources=[ObservationSource.FILESYSTEM],
        elapsed_s=0.1,
    )


def _app_with(*, run: Callable[[], None]) -> typer.Typer:
    """Приложение для boundary-тестов: тестируемая команда ``run`` + ``noop``.

    Вторая команда обязательна: Typer сворачивает app с единственной командой
    в ``click.Command`` без подкоманд (тогда имя команды в argv не принимается).
    """
    app = typer.Typer(add_completion=False)
    app.command(name="run")(run)

    @app.command(name="noop")
    def noop() -> None:
        """Вторая команда — чтобы Typer собрал группу."""

    return app


class TestExtractGlobalOpts:
    """Чистая предобработка argv: общие опции §7.4 в любой позиции."""

    def test_defaults_and_remainder_is_input(self) -> None:
        opts, remainder = extract_global_opts(["deploy", "api"])
        assert opts == GlobalOpts()
        assert remainder == ["deploy", "api"]

    @pytest.mark.parametrize("position", [0, 1, 2])
    def test_flag_position_invariance(self, position: int) -> None:
        """``--json`` до/после подкоманды даёт одинаковый opts и остаток."""
        argv = ["deploy", "api"]
        argv.insert(position, "--json")
        opts, remainder = extract_global_opts(argv)
        assert opts.json is True
        assert opts.no_input is True
        assert remainder == ["deploy", "api"]

    def test_every_bool_flag_is_extracted(self) -> None:
        opts, remainder = extract_global_opts(["--verbose", "status", "--no-input", "--yes", "x", "--no-color"])
        assert opts.verbose is True
        assert opts.no_input is True
        assert opts.yes is True
        assert opts.no_color is True
        assert opts.json is False
        assert remainder == ["status", "x"]

    def test_json_implies_no_input(self) -> None:
        opts, _ = extract_global_opts(["--json"])
        assert opts.json is True
        assert opts.no_input is True

    def test_no_input_alone_does_not_set_json(self) -> None:
        opts, _ = extract_global_opts(["--no-input"])
        assert opts.no_input is True
        assert opts.json is False

    @pytest.mark.parametrize(
        "argv",
        [["--project-dir", "/srv/p"], ["deploy", "--project-dir", "/srv/p"], ["--project-dir=/srv/p"]],
        ids=["standalone", "after-subcommand", "equals-form"],
    )
    def test_project_dir_forms_value_consumed(self, argv: list[str]) -> None:
        opts, remainder = extract_global_opts(argv)
        assert opts.project_dir == Path("/srv/p")
        assert "/srv/p" not in remainder
        assert "--project-dir" not in remainder

    def test_unknown_options_and_positionals_untouched(self) -> None:
        argv = ["deploy", "--build", "--jsonx", "-x", "--project-dir-extra", "api"]
        opts, remainder = extract_global_opts(argv)
        assert opts == GlobalOpts()
        assert remainder == argv

    def test_remainder_preserves_relative_order(self) -> None:
        opts, remainder = extract_global_opts(["--verbose", "logs", "api", "--lines", "100", "--json"])
        assert opts.verbose is True and opts.json is True
        assert remainder == ["logs", "api", "--lines", "100"]

    @pytest.mark.parametrize(
        "argv",
        [["--project-dir"], ["deploy", "api", "--project-dir"], ["--project-dir", "--json"]],
        ids=["end", "end-after-subcommand", "next-flag"],
    )
    def test_project_dir_missing_value_raises_arg_missing(self, argv: list[str]) -> None:
        """``--project-dir`` без значения (конец argv или следующий флаг) → arg_missing/exit 2."""
        with pytest.raises(PlatformError) as excinfo:
            extract_global_opts(argv)
        assert excinfo.value.code == "arg_missing"
        assert excinfo.value.exit_code == 2

    @pytest.mark.parametrize(
        "argv",
        [["--project-dir="], ["deploy", "--project-dir="]],
        ids=["alone", "after-subcommand"],
    )
    def test_project_dir_empty_equals_raises_invalid_value(self, argv: list[str]) -> None:
        """``--project-dir=`` с пустым значением → invalid_value/exit 2, не ``.``."""
        with pytest.raises(PlatformError) as excinfo:
            extract_global_opts(argv)
        assert excinfo.value.code == "invalid_value"
        assert excinfo.value.exit_code == 2

    def test_double_dash_stops_global_option_parsing(self) -> None:
        """``--`` и всё после него — позиционные значения, не общие опции."""
        opts, remainder = extract_global_opts(["status", "--", "--json", "--project-dir", "/srv/p", "--verbose"])
        assert opts == GlobalOpts()
        assert remainder == ["status", "--", "--json", "--project-dir", "/srv/p", "--verbose"]

    def test_global_opts_is_frozen(self) -> None:
        opts = GlobalOpts()
        with pytest.raises(FrozenInstanceError):
            opts.json = True  # type: ignore[misc]


class TestBuildContext:
    """``build_ctx`` — composition root: адаптеры, порты, конфиг, реестр."""

    def test_builds_with_real_adapters_satisfying_ports(self, project: Path) -> None:
        opts = GlobalOpts(project_dir=project)
        ctx = build_ctx(opts, system_config_paths=())

        assert isinstance(ctx, Ctx)
        assert isinstance(ctx.config, AppConfig)
        assert ctx.root == project
        assert ctx.config.root == project
        assert ctx.global_opts == opts
        assert ctx.deadline_policy == DeadlinePolicy(budget_s=2.0)
        assert isinstance(ctx.discovery, ports.ServiceDiscovery)
        assert isinstance(ctx.docker, ports.DockerReader)
        assert isinstance(ctx.caddy, ports.CaddyReader)
        assert isinstance(ctx.master, ports.MasterGateway)
        assert isinstance(ctx.prober, ports.HealthProber)
        assert isinstance(ctx.locks, ports.LockManager)
        assert isinstance(ctx.cache, ports.CacheStore)
        assert isinstance(ctx.journal, ports.Journal)
        assert isinstance(ctx.renderers, RendererRegistry)
        assert PlatformError in ctx.renderers

    def test_ctx_is_frozen(self, project: Path) -> None:
        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        with pytest.raises(FrozenInstanceError):
            ctx.root = Path("/elsewhere")  # type: ignore[misc]

    def test_fake_adapters_override_via_constructor(self, project: Path) -> None:
        fake_discovery, fake_journal = FakeDiscovery(), FakeJournal()
        ctx = build_ctx(
            GlobalOpts(project_dir=project),
            adapters={"discovery": fake_discovery, "journal": fake_journal},
            system_config_paths=(),
        )
        assert ctx.discovery is fake_discovery
        assert ctx.journal is fake_journal
        assert isinstance(ctx.discovery, ports.ServiceDiscovery)
        assert isinstance(ctx.journal, ports.Journal)

    def test_unknown_adapter_name_is_assertion_error(self, project: Path) -> None:
        with pytest.raises(AssertionError, match="неизвестные адаптеры"):
            build_ctx(
                GlobalOpts(project_dir=project),
                adapters={"discovery": FakeDiscovery(), "disocery": FakeDiscovery()},
                system_config_paths=(),
            )

    def test_adapter_without_port_is_assertion_error(self, project: Path) -> None:
        with pytest.raises(AssertionError, match="не реализует порт"):
            build_ctx(
                GlobalOpts(project_dir=project),
                adapters={"discovery": object()},
                system_config_paths=(),
            )

    def test_config_not_found_raises_exit_3(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(PlatformError) as excinfo:
            build_ctx(GlobalOpts(project_dir=empty), system_config_paths=())
        assert excinfo.value.code == "config_not_found"
        assert excinfo.value.exit_code == 3

    def test_missing_renderer_assertion_at_build(self, project: Path) -> None:
        with pytest.raises(AssertionError, match="рендерера для PlatformError"):
            build_ctx(
                GlobalOpts(project_dir=project),
                renderers=RendererRegistry(),
                system_config_paths=(),
            )

    def test_renderers_override_must_be_registry_instance(self, project: Path) -> None:
        """Ctx.renderers — экземпляр ``RendererRegistry``, а не global dict (ADR-009 §1)."""
        with pytest.raises(AssertionError, match="RendererRegistry"):
            build_ctx(
                GlobalOpts(project_dir=project),
                renderers={PlatformError: object()},  # type: ignore[arg-type]
                system_config_paths=(),
            )

    def test_registry_get_unregistered_type_is_assertion_error(self) -> None:
        with pytest.raises(AssertionError, match="_Unregistered"):
            RendererRegistry().get(_Unregistered)

    def test_ctx_renderers_are_independent(self, project: Path) -> None:
        """T3.5: два ``Ctx`` с разными ``--json`` не влияют друг на друга."""
        ctx_text = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        ctx_json = build_ctx(GlobalOpts(project_dir=project, json=True), system_config_paths=())

        assert ctx_text.renderers is not ctx_json.renderers
        error = PlatformError(code="cancelled", message="x")
        text_out = ctx_text.renderers.get(PlatformError).render(error)
        json_out = ctx_json.renderers.get(PlatformError).render(error)
        assert text_out.stderr != "" and text_out.stdout == ""
        assert json_out.stdout != "" and json_out.stderr == ""
        # Повторно проверяем первый реестр после сборки второго: не перезаписан.
        assert ctx_text.renderers.get(PlatformError).render(error) == text_out

    def test_ctx_registry_independent_custom_type(self, project: Path) -> None:
        ctx_a = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        ctx_b = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())

        class OnlyA:
            pass

        ctx_a.renderers.register(OnlyA, lambda result: text_renderer.RenderedOut(stdout="a"))
        assert OnlyA in ctx_a.renderers
        assert OnlyA not in ctx_b.renderers
        with pytest.raises(AssertionError, match="OnlyA"):
            ctx_b.renderers.get(OnlyA)

    def test_user_prefs_compact_reaches_status_renderer(
        self,
        project: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """T3.5: ``UserPrefs.compact`` доходит до текстового рендера StatusReport."""
        ctx_default = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        wide_out = ctx_default.renderers.get(StatusReport).render(_minimal_status_report())
        assert "ROUTING / URL" in wide_out.stdout

        xdg = tmp_path / "xdg-compact"
        user_cfg = xdg / "platform" / "config.yml"
        user_cfg.parent.mkdir(parents=True)
        user_cfg.write_text("status:\n  compact: true\n", encoding="utf-8")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())

        compact_out = ctx.renderers.get(StatusReport).render(_minimal_status_report())
        assert "ROUTING / URL" not in compact_out.stdout
        assert "NAME" in compact_out.stdout

    def test_json_ctx_registers_json_renderers(self, project: Path) -> None:
        ctx = build_ctx(GlobalOpts(project_dir=project, json=True), system_config_paths=())
        catalog = ServiceCatalog(source=ObservationSource.FILESYSTEM, observed_at=datetime.now(UTC), entries=[])
        rendered = ctx.renderers.get(ServiceCatalog).render(catalog)
        assert json.loads(rendered.stdout)["schema_version"] == 1
        status_out = ctx.renderers.get(StatusReport).render(_minimal_status_report())
        assert json.loads(status_out.stdout)["schema_version"] == 1
        assert isinstance(ctx.renderers.get(InfoReport), object)

    def test_tty_text_ctx_selects_incremental_status(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """T3.5: интерактивный TTY → композиция выбирает ``IncrementalStatus``."""

        class _TtyStream:
            def isatty(self) -> bool:
                return True

        monkeypatch.setattr(sys, "stdout", _TtyStream())
        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        assert isinstance(ctx.renderers.get(StatusReport), text_renderer.IncrementalStatusRenderer)

    def test_non_tty_and_json_ctx_use_batch_status_renderer(
        self,
        project: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _PipeStream:
            def isatty(self) -> bool:
                return False

        class _TtyStream:
            def isatty(self) -> bool:
                return True

        monkeypatch.setattr(sys, "stdout", _PipeStream())
        ctx_text = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        assert not isinstance(ctx_text.renderers.get(StatusReport), text_renderer.IncrementalStatusRenderer)

        monkeypatch.setattr(sys, "stdout", _TtyStream())
        ctx_json = build_ctx(GlobalOpts(project_dir=project, json=True), system_config_paths=())
        status_out = ctx_json.renderers.get(StatusReport).render(_minimal_status_report())
        assert json.loads(status_out.stdout)["schema_version"] == 1

    def test_command_registrars_fill_only_given_registry(self) -> None:
        """T3.5: команды не мутируют глобальный/чужой реестр (регистрируем в переданный)."""
        service_registry, ops_registry, status_registry = (
            RendererRegistry(),
            RendererRegistry(),
            RendererRegistry(),
        )
        untouched = RendererRegistry()
        service_commands.register_renderers(service_registry, fmt="text")
        platform_ops_commands.register_renderers(ops_registry, fmt="text")
        status_commands.register_renderers(status_registry, fmt="text")

        assert ServiceCatalog in service_registry and ServiceCatalog not in untouched
        assert InfoReport in ops_registry and InfoReport not in untouched
        assert StatusReport in status_registry and StatusReport not in untouched
        assert len(untouched) == 0

    def test_deadline_policy_from_user_prefs(self, project: Path, tmp_path: Path) -> None:
        xdg = tmp_path / "xdg"
        (xdg / "platform").mkdir(parents=True)
        (xdg / "platform" / "config.yml").write_text("status:\n  deadline: 5s\n", encoding="utf-8")
        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        assert ctx.deadline_policy == DeadlinePolicy(budget_s=5.0)

    def test_all_eight_adapters_share_single_appconfig(self, project: Path) -> None:
        """Один и тот же ``AppConfig`` передаётся во все 8 адаптеров (ADR-007 §1)."""
        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())
        adapters = (
            ctx.discovery,
            ctx.docker,
            ctx.caddy,
            ctx.master,
            ctx.prober,
            ctx.locks,
            ctx.cache,
            ctx.journal,
        )
        assert all(adapter._config is ctx.config for adapter in adapters)  # type: ignore[attr-defined]

    def test_conflicting_project_dir_env_and_services_root_resolve_once(
        self,
        project: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Конфликт ``--project-dir`` / ``OPS_PROJECT_ROOT`` / ``SERVICES_ROOT`` даёт один конфиг адаптерам."""
        env_root = tmp_path / "env-root"
        env_root.mkdir()
        services_override = tmp_path / "alt-services"
        monkeypatch.setenv("OPS_PROJECT_ROOT", str(env_root))
        monkeypatch.setenv("SERVICES_ROOT", str(services_override))

        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())

        assert ctx.root == project
        assert ctx.config.root == project
        assert ctx.config.services_root == services_override
        assert ctx.config.core_root == project / "_core"
        assert ctx.config.caddy_conf_d == project / "_core" / "caddy" / "conf.d"
        adapters = (
            ctx.discovery,
            ctx.docker,
            ctx.caddy,
            ctx.master,
            ctx.prober,
            ctx.locks,
            ctx.cache,
            ctx.journal,
        )
        assert all(adapter._config is ctx.config for adapter in adapters)  # type: ignore[attr-defined]
        assert all(adapter._config.services_root == services_override for adapter in adapters)  # type: ignore[attr-defined]

    def test_project_dir_beats_env_project_root_for_paths(
        self,
        project: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``--project-dir`` авторитарен: ``OPS_PROJECT_ROOT`` не меняет пути адаптеров."""
        env_root = tmp_path / "env-root"
        env_root.mkdir()
        monkeypatch.setenv("OPS_PROJECT_ROOT", str(env_root))

        ctx = build_ctx(GlobalOpts(project_dir=project), system_config_paths=())

        assert ctx.config.root == project
        assert ctx.config.services_root == project / "services"
        assert ctx.config.core_root == project / "_core"
        assert ctx.config.caddy_conf_d == project / "_core" / "caddy" / "conf.d"


#: Заглушки §7.5, реализованные как настоящие команды в P2 (``status``, T9):
#: перезаписывают одноимённую скрытую заглушку и видны в ``platform2 --help``.
IMPLEMENTED_STUBS: frozenset[str] = frozenset({"status"})


class TestBoundary:
    """Exception boundary: каналы, exit-коды из реестра §12.4, скрытые заглушки."""

    def test_help_exit_0_without_ops_config(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """``--help`` работает без ``.ops-config.yml`` в CWD (Ctx не собирается)."""
        workdir = tmp_path / "no-config"
        workdir.mkdir()
        old_cwd = os.getcwd()
        try:
            os.chdir(workdir)
            code = main(["--help"])
        finally:
            os.chdir(old_cwd)
        captured = capsys.readouterr()
        assert code == 0
        assert "Заглушка" not in captured.out
        assert captured.err == ""

    def test_help_does_not_list_stubs(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--help"])
        output = capsys.readouterr().out
        assert code == 0

        # «Первое читаемое слово» строки (рамки rich пропускаются): имена
        # заглушек не должны встречаться как команды (как в test_legacy).
        first_tokens = {
            next(token for token in line.split() if any(ch.isalnum() for ch in token))
            for line in output.splitlines()
            if any(ch.isalnum() for ch in line)
        }
        assert (set(LEGACY_MOVES) - IMPLEMENTED_STUBS) & first_tokens == set()
        assert IMPLEMENTED_STUBS.issubset(first_tokens)

    def test_hidden_stubs_registered_hidden(self) -> None:
        group = typer.main.get_command(create_app())
        assert isinstance(group, TyperGroup)
        # Заглушки §7.5 регистрируются всегда; настоящие команды P2 добавляются
        # аддитивно. Реализованные (``status`` T9) перезаписывают свою заглушку
        # и видимы; оставшиеся восемь заглушек скрыты.
        assert set(LEGACY_MOVES) <= set(group.commands)
        for name in set(LEGACY_MOVES) - IMPLEMENTED_STUBS:
            assert group.commands[name].hidden is True
        for name in IMPLEMENTED_STUBS:
            assert group.commands[name].hidden is not True

    def test_stub_error_propagates_as_platform_error_not_frozen(self) -> None:
        """CliRunner: заглушка бросает PlatformError (не FrozenInstanceError, exit 2)."""
        result = CliRunner().invoke(create_app(), ["deploy", "api"], catch_exceptions=True)
        assert isinstance(result.exception, PlatformError)
        assert not isinstance(result.exception, FrozenInstanceError)
        assert result.exception.exit_code == 2

    def test_stub_text_error_to_stderr_exit_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["deploy", "api"])
        captured = capsys.readouterr()
        assert code == 2
        assert captured.out == ""
        assert "Команда изменена в platform v2." in captured.err
        assert "Было: platform deploy api" in captured.err
        assert "Стало: platform service deploy api" in captured.err
        assert "Traceback" not in captured.err

    def test_stub_json_error_to_stdout_exit_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["deploy", "api", "--json"])
        captured = capsys.readouterr()
        assert code == 2
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "command_moved"
        assert "Было: platform deploy api" in payload["error"]["message"]

    def test_global_option_position_equivalence_end_to_end(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``platform2 list --json`` и ``platform2 --json list`` эквивалентны."""
        code_before, out_before = main(["--json", "list"]), capsys.readouterr().out
        code_after, out_after = main(["list", "--json"]), capsys.readouterr().out
        assert code_before == code_after == 2
        assert out_before == out_after
        assert json.loads(out_before)["error"]["code"] == "command_moved"

    def test_platform_error_from_command_exit_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Платформенная ошибка из команды → exit 2 из реестра, не internal_error."""

        def boom() -> None:
            """Бросает PlatformError."""
            raise PlatformError(code="service_not_found", message="Сервис 'api' не найден", object="api")

        code = run_app(_app_with(run=boom), ["run"], GlobalOpts())
        captured = capsys.readouterr()
        assert code == 2
        assert "Сервис 'api' не найден" in captured.err
        assert "internal_error" not in captured.err
        assert "Traceback" not in captured.err
        assert captured.out == ""

    def test_config_not_found_from_command_exit_3(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()

        def go() -> None:
            """Лениво собирает Ctx без конфига."""
            build_ctx(GlobalOpts(project_dir=empty), system_config_paths=())

        code = run_app(_app_with(run=go), ["run"], GlobalOpts(project_dir=empty))
        captured = capsys.readouterr()
        assert code == 3
        assert "Конфиг не найден" in captured.err
        assert captured.out == ""
        assert "Traceback" not in captured.err

    def test_unexpected_exception_exit_1_without_traceback(self, capsys: pytest.CaptureFixture[str]) -> None:
        def kaboom() -> None:
            """Бросает неожиданное исключение."""
            raise ValueError("boom")

        code = run_app(_app_with(run=kaboom), ["run"], GlobalOpts())
        captured = capsys.readouterr()
        assert code == 1
        assert "Непредвиденная ошибка: ValueError: boom" in captured.err
        assert "Traceback" not in captured.err
        assert captured.out == ""

    def test_unexpected_exception_traceback_only_with_verbose(self, capsys: pytest.CaptureFixture[str]) -> None:
        def kaboom() -> None:
            """Бросает неожиданное исключение."""
            raise ValueError("boom")

        code = run_app(_app_with(run=kaboom), ["run"], GlobalOpts(verbose=True))
        captured = capsys.readouterr()
        assert code == 1
        assert "Traceback" in captured.err
        assert "ValueError: boom" in captured.err

    def test_usage_error_exit_2(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["no-such-command"])
        captured = capsys.readouterr()
        assert code == 2
        assert "No such command" in captured.err
        assert captured.out == ""

    def test_keyboard_interrupt_exit_130(self) -> None:
        def interrupted() -> None:
            """Имитирует Ctrl-C."""
            raise KeyboardInterrupt

        code = run_app(_app_with(run=interrupted), ["run"], GlobalOpts())
        assert code == 130

    def test_verbose_enables_debug_logging(self, capsys: pytest.CaptureFixture[str]) -> None:
        root = logging.getLogger()
        previous = root.level
        try:
            assert main(["--verbose", "--help"]) == 0
            assert root.level == logging.DEBUG
            assert main(["--help"]) == 0
            assert root.level == logging.WARNING
        finally:
            root.setLevel(previous)
        capsys.readouterr()

    def test_json_usage_error_is_object_in_stdout(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--json", "no-such-command"])
        captured = capsys.readouterr()
        assert code == 2
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "invalid_value"
