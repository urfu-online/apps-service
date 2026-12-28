"""Тесты T10: subprocess-контур ``platform2`` — критерии выхода фазы P1 (§18.1).

Запускают установленный entry ``platform2`` **отдельным процессом**
(``subprocess.run`` через ``tests/fixtures/support.py``) из временных
директорий: без docker/сети/глобальных путей, окружение изолировано
(``make_env``: конфиг-env снят, ``XDG_CONFIG_HOME``/CWD в ``tmp_path``,
``NO_COLOR=1``/``PYTHONUTF8=1`` дефолтом, ``TERM``/``COLUMNS`` задаются явно),
таймаут 30 s — CI не виснет.

Соответствие критериев §18.1-P1 тестам:

=====================================  ========================================
Критерий                               Тесты
=====================================  ========================================
(а) help: exit 0, без заглушек, -h     ``TestHelp.*``
(б) exit codes 0/1/2/3/130             ``TestExitCodes.*``, ``TestSignals.*``
(в) текст → stderr, JSON → stdout,     ``TestChannels.*``
    ровно одна «Подсказка:»
(г) TTY / non-TTY, цвета               ``tests/test_tty.py``
(д) ``--json``-ошибки: объект,         ``TestJsonErrors.*``
    не массив
(е) опции в любой позиции (§7.4)       ``TestPositionInvariance.*``
(ж) golden 60/80/120 + ``NO_COLOR``    ``TestGolden.*``
=====================================  ========================================

Достижимость сценариев через ``platform2`` в P1: заглушки §7.5 ленивы
(``build_ctx`` не вызывают), поэтому настоящие ``invalid_value``/
``config_not_found``/``internal_error`` гоняются харнессом
``fixtures/boundary_cli.py`` тем же boundary ``run_app``; in-process-контур —
``test_boundary.py``/``test_ctx.py``/``test_config_v2.py``.

Известные отклонения приложения (зафиксированы в T10, исправлены в T11):

- ``platform2 -h`` был exit 2 «No such option: -h» — исправлено в T11
  (``create_app``: ``context_settings={"help_option_names": ["-h",
  "--help"]}``, §7.4);
- help (rich-рамка) адаптируется к ``COLUMNS`` (§12.1): сырые байты help при
  60/80/120 различаются; равенство по ширинам проверяется для
  width-независимого контракта (текст ошибки — ``TestGolden``) и в
  нормализованном виде для help.
"""

from __future__ import annotations

import json
import os
import signal
import site
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from tests.fixtures.support import (
    FIXTURES_DIR,
    make_env,
    make_ops_project,
    normalize_help,
    run_fixture,
    run_platform2,
)

#: Заглушки §7.5 — не должны появляться в ``platform2 --help``. ``status``
#: исключён: в P2 (T9) он стал настоящей видимой командой, а не заглушкой.
STUB_NAMES: tuple[str, ...] = ("deploy", "stop", "restart", "logs", "backup", "new", "list", "reload")

#: Корень пакета этой рабочей копии: ``PYTHONPATH`` для subprocess-прогонов,
#: чтобы установленный entry ``platform2`` брал код именно worktree (T10).
PKG_ROOT: Path = Path(__file__).resolve().parent.parent

#: Golden-снапшоты (сгенерированы этим же контуром, см. ``tests/README.md``).
GOLDEN_DIR: Path = FIXTURES_DIR / "golden"

#: Ширины терминала для golden/детерминизма (§12.1, §18.2 п.4).
WIDTHS: tuple[str, ...] = ("60", "80", "120")


def cli(
    tmp_path: Path,
    *args: str,
    cwd: Path | None = None,
    overrides: Mapping[str, str | None] | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    """``platform2 <args>`` отдельным процессом с изолированным окружением."""
    merged: dict[str, str | None] = {"PYTHONPATH": str(PKG_ROOT)}
    merged.update(overrides or {})
    return run_platform2(args, cwd=cwd or tmp_path, env=make_env(tmp_path, merged), binary=binary)


def harness(
    tmp_path: Path,
    script: str,
    *args: str,
    cwd: Path | None = None,
    overrides: Mapping[str, str | None] | None = None,
) -> subprocess.CompletedProcess:
    """Харнесс ``tests/fixtures/<script> <args>`` отдельным процессом."""
    merged: dict[str, str | None] = {"PYTHONPATH": str(PKG_ROOT)}
    merged.update(overrides or {})
    return run_fixture(script, args, cwd=cwd or tmp_path, env=make_env(tmp_path, merged))


class TestHelp:
    """(а) ``--help``: exit 0 без конфига, заглушки скрыты (§7.5, §18.1-P1)."""

    def test_help_exit_0_from_dir_without_config(self, tmp_path: Path) -> None:
        """Help работает в пустой директории без ``.ops-config.yml`` (Ctx ленив)."""
        result = cli(tmp_path, "--help")
        assert result.returncode == 0
        assert result.stderr == ""
        assert "Usage: platform2 [OPTIONS] COMMAND [ARGS]..." in result.stdout
        assert "Управление платформой" in result.stdout
        assert "\x1b" not in result.stdout  # NO_COLOR=1 в окружении прогона

    def test_help_does_not_list_legacy_stubs(self, tmp_path: Path) -> None:
        """Заглушки §7.5 не попадают в help; видимы только настоящие команды P2."""
        result = cli(tmp_path, "--help")
        assert result.returncode == 0
        assert "Commands" in result.stdout  # настоящие команды (service, info) видимы
        assert "info" in result.stdout
        assert "service" in result.stdout

        # «Первое читаемое слово» строки (рамки rich пропускаются) — как в
        # test_legacy/test_ctx: имена заглушек не должны быть командами.
        first_tokens = {
            next(token for token in line.split() if any(ch.isalnum() for ch in token))
            for line in result.stdout.splitlines()
            if any(ch.isalnum() for ch in line)
        }
        assert set(STUB_NAMES) & first_tokens == set()

    def test_h_flag_equivalent_to_help(self, tmp_path: Path) -> None:
        short = cli(tmp_path, "-h")
        long = cli(tmp_path, "--help")
        assert short.returncode == 0
        assert short.stderr == ""
        assert short.stdout == long.stdout


class TestExitCodes:
    """(б) Таблица exit-кодов §12.4 реальными запусками отдельных процессов.

    0 — help/успех; 1 — неожиданное; 2 — заглушка/неизвестная команда/
    ``invalid_value``; 3 — ``config_not_found``; 130 — SIGINT (``TestSignals``).
    """

    def test_exit_0_valid_project_via_boundary_harness(self, tmp_path: Path) -> None:
        """Сборка Ctx в валидном tmp-проекте (маркер по CWD) → exit 0, без вывода."""
        project = make_ops_project(tmp_path / "proj")
        result = harness(tmp_path, "boundary_cli.py", "ctx", cwd=project)
        assert result.returncode == 0
        assert result.stdout == ""
        assert result.stderr == ""

    def test_exit_2_stub_command(self, tmp_path: Path) -> None:
        """Заглушка §7.5 → exit 2 (``command_moved``)."""
        result = cli(tmp_path, "deploy", "api")
        assert result.returncode == 2

    def test_exit_2_unknown_command(self, tmp_path: Path) -> None:
        """Неизвестная команда → exit 2 (``invalid_value``), текст в stderr."""
        result = cli(tmp_path, "nosuch")
        assert result.returncode == 2
        assert result.stdout == ""
        assert "No such command" in result.stderr

    def test_exit_2_project_dir_nonexistent_current_behavior(self, tmp_path: Path) -> None:
        """Фактическое поведение P1: ``--project-dir=/nonexistent`` на заглушке.

        Заглушки ленивы (``build_ctx`` не вызывается), поэтому config-слой не
        достигается и exit 2 приходит от ``command_moved``, а не от
        ``invalid_value``. Настоящий ``invalid_value`` —
        ``test_exit_2_invalid_value_via_boundary_harness``; in-process —
        ``test_config_v2.test_level1_project_dir_nonexistent_is_invalid_value``.

        Зафиксировано как допустимое в P1: перепроверено в T11 (бэклог
        T11 «интеграционное ревью», ленивый ``build_ctx`` — контракт T8/T9);
        архитектура ленивости не пересматривается (tech spec §11, принцип
        «help/заглушки без конфига»).
        """
        text = cli(tmp_path, "--project-dir=/nonexistent", "deploy", "api")
        assert text.returncode == 2
        assert "Команда изменена" in text.stderr

        payload = json.loads(cli(tmp_path, "--project-dir=/nonexistent", "deploy", "api", "--json").stdout)
        assert payload["error"]["code"] == "command_moved"  # НЕ invalid_value (см. докстринг)

    def test_exit_2_invalid_value_via_boundary_harness(self, tmp_path: Path) -> None:
        """Настоящий ``invalid_value`` (config-слой) → exit 2, текст в stderr."""
        result = harness(tmp_path, "boundary_cli.py", "ctx", "--project-dir", "/nonexistent-proj")
        assert result.returncode == 2
        assert result.stdout == ""
        assert "не является существующей директорией" in result.stderr
        assert "Подсказка: допустимые значения" in result.stderr  # hint §12.4
        assert "Traceback" not in result.stderr

    def test_exit_3_config_not_found_via_boundary_harness(self, tmp_path: Path) -> None:
        """``config_not_found`` → exit 3, текст в stderr, stdout пуст."""
        empty = tmp_path / "empty"
        empty.mkdir()
        result = harness(tmp_path, "boundary_cli.py", "ctx", "--project-dir", str(empty))
        assert result.returncode == 3
        assert result.stdout == ""
        assert "Конфиг не найден" in result.stderr
        assert "Traceback" not in result.stderr

    def test_exit_1_unexpected_without_traceback_by_default(self, tmp_path: Path) -> None:
        """Неожиданное исключение → exit 1, traceback только при ``--verbose``."""
        result = harness(tmp_path, "boundary_cli.py", "boom")
        assert result.returncode == 1
        assert result.stdout == ""
        assert "Непредвиденная ошибка: ValueError: boom" in result.stderr
        assert "Traceback" not in result.stderr

    def test_exit_1_unexpected_traceback_with_verbose(self, tmp_path: Path) -> None:
        result = harness(tmp_path, "boundary_cli.py", "--verbose", "boom")
        assert result.returncode == 1
        assert result.stdout == ""
        assert "Traceback" in result.stderr
        assert "ValueError: boom" in result.stderr


class TestChannels:
    """(в) Разделение каналов §12.1/§12.2: текст → stderr, JSON → stdout."""

    def test_stub_text_error_to_stderr_stdout_empty(self, tmp_path: Path) -> None:
        result = cli(tmp_path, "deploy", "api")
        assert result.returncode == 2
        assert result.stdout == ""  # текст — только stderr
        assert "Команда изменена в platform v2." in result.stderr
        assert "Было: platform deploy api" in result.stderr
        assert "Стало: platform service deploy api" in result.stderr
        assert result.stderr.count("Подсказка:") == 1  # ровно одна подсказка
        assert "Traceback" not in result.stderr

    def test_stub_json_error_to_stdout_stderr_empty(self, tmp_path: Path) -> None:
        result = cli(tmp_path, "deploy", "api", "--json")
        assert result.returncode == 2
        assert result.stderr == ""  # JSON — только stdout
        payload = json.loads(result.stdout)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "command_moved"
        assert payload["error"]["object"] == "deploy api"
        assert payload["error"]["hint"] == "platform --help; заглушки будут удалены в v2.1"
        assert "Подсказка:" not in payload["error"]["message"]

    def test_unknown_command_text_error_to_stderr(self, tmp_path: Path) -> None:
        result = cli(tmp_path, "nosuch")
        assert result.returncode == 2
        assert result.stdout == ""
        assert "No such command 'nosuch'." in result.stderr
        assert result.stderr.count("Подсказка:") == 1
        assert "Traceback" not in result.stderr


class TestJsonErrors:
    """(д) ``--json``-ошибки: всегда объект ``schema_version`` в stdout (§12.2)."""

    @pytest.mark.parametrize(
        ("args", "code"),
        [(["deploy", "api"], "command_moved"), (["nosuch"], "invalid_value")],
        ids=["stub", "unknown-command"],
    )
    def test_json_error_is_object_in_stdout(self, tmp_path: Path, args: list[str], code: str) -> None:
        result = cli(tmp_path, *args, "--json")
        assert result.returncode == 2  # exit-код сохраняется
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert isinstance(payload, dict)  # никогда не массив и не смешанный поток
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == code
        for field in ("code", "message", "object", "hint"):
            assert field in payload["error"]

    def test_invalid_value_json_via_boundary_harness(self, tmp_path: Path) -> None:
        result = harness(tmp_path, "boundary_cli.py", "ctx", "--project-dir", "/nonexistent-proj", "--json")
        assert result.returncode == 2
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert isinstance(payload, dict)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "invalid_value"
        assert payload["error"]["hint"] is not None

    def test_config_not_found_json_via_boundary_harness(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        result = harness(tmp_path, "boundary_cli.py", "ctx", "--project-dir", str(empty), "--json")
        assert result.returncode == 3
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert isinstance(payload, dict)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == "config_not_found"


class TestPositionInvariance:
    """(е) Общие опции §7.4 в любой позиции — через реальный entry."""

    def test_json_forms_are_byte_identical(self, tmp_path: Path) -> None:
        """``deploy api --json`` ≡ ``--json deploy api`` ≡ ``--json deploy --verbose api``."""
        forms: Sequence[tuple[str, ...]] = (
            ("deploy", "api", "--json"),
            ("--json", "deploy", "api"),
            ("--json", "deploy", "--verbose", "api"),
        )
        results = [cli(tmp_path, *form, binary=True) for form in forms]
        assert {result.returncode for result in results} == {2}
        # stdout-JSON побайтово идентичен во всех трёх позициях опции.
        assert results[0].stdout == results[1].stdout == results[2].stdout
        # ``--verbose`` добавляет traceback — но только в stderr (§12.3):
        # JSON-контракт stdout при этом не меняется.
        assert results[0].stderr == b""
        assert results[1].stderr == b""
        assert b"Traceback" in results[2].stderr

    def test_project_dir_before_subcommand_accepted(self, tmp_path: Path) -> None:
        """``platform2 --project-dir <path> deploy api`` — заглушке всё равно (exit 2)."""
        project = make_ops_project(tmp_path / "proj")
        result = cli(tmp_path, "--project-dir", str(project), "deploy", "api")
        assert result.returncode == 2
        assert "Было: platform deploy api" in result.stderr


class TestArgvPreprocessingCli:
    """T3.6 (M9a): валидация argv общих опций через реальный entry ``platform2``."""

    @pytest.mark.parametrize(
        ("args", "code"),
        [
            (("--json", "info", "--project-dir"), "arg_missing"),
            (("--project-dir", "--json", "info"), "arg_missing"),
            (("--json", "--project-dir", "--no-color", "info"), "arg_missing"),
            (("--project-dir=", "--json", "info"), "invalid_value"),
            (("info", "--json", "--project-dir="), "invalid_value"),
        ],
        ids=["missing-at-end", "next-is-json", "next-is-flag", "empty-equals-before", "empty-equals-after"],
    )
    def test_malformed_project_dir_json_stdout_exit_2(self, tmp_path: Path, args: tuple[str, ...], code: str) -> None:
        result = cli(tmp_path, *args)
        assert result.returncode == 2
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["schema_version"] == 1
        assert payload["error"]["code"] == code
        assert payload["error"]["object"] == "--project-dir"

    def test_missing_project_dir_text_stderr_exit_2(self, tmp_path: Path) -> None:
        result = cli(tmp_path, "info", "--project-dir")
        assert result.returncode == 2
        assert result.stdout == ""
        assert "Опция --project-dir требует значение пути" in result.stderr
        assert "Traceback" not in result.stderr

    def test_empty_project_dir_does_not_use_cwd_as_root(self, tmp_path: Path) -> None:
        """``--project-dir=`` не превращается в ``.``: exit 2, cwd не становится корнем."""
        work = tmp_path / "work"
        work.mkdir()
        result = cli(tmp_path, "--project-dir=", "info", "--json", cwd=work)
        assert result.returncode == 2
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["error"]["code"] == "invalid_value"
        assert "project_root" not in payload
        assert list(work.iterdir()) == []
        assert not (work / ".platform-locks").exists()

    @pytest.mark.parametrize(
        "form",
        ["separate-before", "equals-before", "separate-after", "equals-after"],
        ids=["separate-before", "equals-before", "separate-after", "equals-after"],
    )
    def test_valid_project_dir_forms_resolve_root(self, tmp_path: Path, form: str) -> None:
        project = make_ops_project(tmp_path / "proj")
        args_by_form: dict[str, tuple[str, ...]] = {
            "separate-before": ("--project-dir", str(project), "info", "--json"),
            "equals-before": (f"--project-dir={project}", "info", "--json"),
            "separate-after": ("info", "--project-dir", str(project), "--json"),
            "equals-after": ("info", "--json", f"--project-dir={project}"),
        }
        result = cli(tmp_path, *args_by_form[form])
        assert result.returncode == 0
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["project_root"] == project.resolve().as_posix()
        assert payload["project_root_source"] == "flag"

    @pytest.mark.parametrize("position", ["before", "after"], ids=["flags-before-command", "flags-after-command"])
    def test_all_global_flags_any_position(self, tmp_path: Path, position: str) -> None:
        project = make_ops_project(tmp_path / "proj")
        flags = ["--verbose", "--json", "--no-input", "--yes", "--no-color"]
        if position == "before":
            args = [*flags, "--project-dir", str(project), "info"]
        else:
            args = ["info", *flags, "--project-dir", str(project)]
        result = cli(tmp_path, *args)
        assert result.returncode == 0
        assert "Traceback" not in result.stderr
        assert "DEBUG:" in result.stderr  # --verbose применён в любой позиции
        payload = json.loads(result.stdout)
        assert payload["project_root"] == project.resolve().as_posix()
        assert payload["project_root_source"] == "flag"

    def test_double_dash_values_are_not_global_options(self, tmp_path: Path) -> None:
        """``--json`` после ``--`` — позиционный аргумент, а не общий флаг."""
        result = cli(tmp_path, "info", "--", "--json")
        assert result.returncode == 2
        assert result.stdout == ""  # ошибка текстовая: --json не сработал
        assert result.stderr != ""

    def test_project_dir_flag_beats_env_root(self, tmp_path: Path) -> None:
        flag_project = make_ops_project(tmp_path / "flag-proj")
        env_project = make_ops_project(tmp_path / "env-proj")
        result = cli(
            tmp_path,
            "--project-dir",
            str(flag_project),
            "info",
            "--json",
            overrides={"OPS_PROJECT_ROOT": str(env_project)},
        )
        assert result.returncode == 0
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["project_root"] == flag_project.resolve().as_posix()
        assert payload["project_root_source"] == "flag"

    @pytest.mark.parametrize(
        ("args", "code"),
        [
            (("--project-dir", "--json", "info"), "arg_missing"),
            (("--project-dir=", "--json", "info"), "invalid_value"),
            (("--project-dir", "/nonexistent-proj", "--json", "info"), "invalid_value"),
        ],
        ids=["missing-value", "empty-equals", "nonexistent"],
    )
    def test_invalid_project_dir_does_not_fall_back_to_env(
        self, tmp_path: Path, args: tuple[str, ...], code: str
    ) -> None:
        env_project = make_ops_project(tmp_path / "env-proj")
        result = cli(tmp_path, *args, overrides={"OPS_PROJECT_ROOT": str(env_project)})
        assert result.returncode == 2
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["error"]["code"] == code


class TestGolden:
    """(ж) Golden-снапшоты: ширина 60/80/120, ``NO_COLOR``, детерминизм (§18.2)."""

    def test_stub_error_width_independent_and_matches_golden(self, tmp_path: Path) -> None:
        """Текст ошибки заглушки не зависит от ``COLUMNS`` и равен golden."""
        outputs = [cli(tmp_path, "deploy", "api", overrides={"COLUMNS": width}).stderr for width in WIDTHS]
        outputs.append(cli(tmp_path, "deploy", "api").stderr)  # дефолт subprocess (80)
        golden = (GOLDEN_DIR / "stub_error.txt").read_text(encoding="utf-8")
        assert outputs[0] == outputs[1] == outputs[2] == outputs[3] == golden
        assert "\x1b" not in outputs[0]  # NO_COLOR=1 во всех golden-прогонах

    def test_help_matches_golden_at_default_width(self, tmp_path: Path) -> None:
        """Точный снапшот help при дефолтной ширине (COLUMNS снят → 80)."""
        result = cli(tmp_path, "--help")
        assert result.stdout == (GOLDEN_DIR / "help.txt").read_text(encoding="utf-8")
        assert result.stderr == ""

    def test_help_deterministic_within_each_width(self, tmp_path: Path) -> None:
        """Детерминизм: два прогона при одной ширине дают идентичный help."""
        for width in WIDTHS:
            overrides = {"COLUMNS": width}
            assert (
                cli(tmp_path, "--help", overrides=overrides).stdout
                == cli(tmp_path, "--help", overrides=overrides).stdout
            )

    def test_help_normalized_content_independent_of_width(self, tmp_path: Path) -> None:
        """Содержимое help (без рамок rich) не зависит от ширины.

        Сырые байты help при 60/80/120 различаются — rich-рамка адаптируется
        к ``COLUMNS`` (§12.1, это поведение, а не баг); равенство фиксируется
        в нормализованном виде, сырая равность — на width-независимом
        контракте (текст ошибки, см. ``test_stub_error_width_independent…``).
        """
        normalized = {normalize_help(cli(tmp_path, "--help", overrides={"COLUMNS": width}).stdout) for width in WIDTHS}
        assert len(normalized) == 1


class TestServiceList:
    """(з) ``platform2 service list`` (T10): офлайн-каталог, фильтр VIS, JSON §7.

    Регрессии §11.6.3 (²/⁴): мусорные строки caddy в ``conf.d`` не становятся
    URL; imap-proxy показывает «(порт-сервис, HTTP-роутинга нет)», а не
    ``http://localhost:8000``. Docker/Caddy/Master не нужны (§4.7).
    """

    @staticmethod
    def _project(root: Path) -> Path:
        """tmp-проект: маркер, ops-конфиг, web (domain), imap-proxy (none), мусор caddy."""
        root.mkdir(parents=True, exist_ok=True)
        (root / ".ops-root").write_text("", encoding="utf-8")
        (root / ".ops-config.yml").write_text("master_url: http://master.test\n", encoding="utf-8")
        for rel, manifest in (
            (
                "services/public/web",
                "name: web\n"
                "visibility: public\n"
                "routing:\n"
                "  - type: domain\n"
                "    domain: web.example.test\n"
                "    internal_port: 8080\n"
                "    container_name: web-1\n",
            ),
            ("services/internal/imap-proxy", "name: imap-proxy\nvisibility: internal\nrouting: none\n"),
        ):
            svc = root / rel
            svc.mkdir(parents=True)
            (svc / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            (svc / "service.yml").write_text(manifest, encoding="utf-8")
        conf_d = root / "_core" / "caddy" / "conf.d"
        conf_d.mkdir(parents=True)
        (conf_d / "garbage.caddy").write_text(
            "https://tls\nhttps://@sentry\nexample.test {\n    reverse_proxy http://localhost:8000\n}\n",
            encoding="utf-8",
        )
        return root

    def test_list_text_no_docker_and_regressions(self, tmp_path: Path) -> None:
        project = self._project(tmp_path / "proj")
        started = time.monotonic()
        result = cli(tmp_path, "service", "list", cwd=project)
        elapsed = time.monotonic() - started

        assert result.returncode == 0
        assert result.stderr == ""
        assert elapsed < 10.0  # каталог офлайн (§4.7): без Docker-таймаутов
        assert "web" in result.stdout
        assert "https://web.example.test" in result.stdout
        assert "(порт-сервис, HTTP-роутинга нет)" in result.stdout
        assert "http://" not in result.stdout  # только https из манифеста
        assert "localhost" not in result.stdout
        assert "https://tls" not in result.stdout
        assert "@sentry" not in result.stdout

    def test_visibility_filter(self, tmp_path: Path) -> None:
        project = self._project(tmp_path / "proj")

        internal = cli(tmp_path, "service", "list", "--visibility", "internal", cwd=project)
        public = cli(tmp_path, "service", "list", "--visibility", "public", cwd=project)

        assert internal.returncode == 0
        assert "imap-proxy" in internal.stdout
        assert "web" not in internal.stdout
        assert public.returncode == 0
        assert "web" in public.stdout
        assert "imap-proxy" not in public.stdout

    def test_list_json_schema(self, tmp_path: Path) -> None:
        project = self._project(tmp_path / "proj")
        result = cli(tmp_path, "service", "list", "--json", cwd=project)

        assert result.returncode == 0
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["schema_version"] == 1
        assert payload["source"] == "filesystem"
        assert isinstance(payload["observed_at"], str)
        services = {item["name"]: item for item in payload["services"]}
        assert services["web"]["routing"] == "domain"
        assert services["web"]["url"] == "https://web.example.test"
        assert services["web"]["path"] == "services/public/web"
        imap = services["imap-proxy"]
        assert imap["routing"] == "none"
        assert imap["url"] is None
        assert imap["routes"] == []
        assert "cli_version" not in payload  # сводка версий — только info (F14)

    def test_list_requires_config_exit_3(self, tmp_path: Path) -> None:
        """ФС обязательна для list (матрица §9): пустой корень → exit 3.

        ``HOME`` изолируется от системных кандидатов конфига (user-site
        пакеты возвращаются в ``PYTHONPATH``); discovery сканирует через
        делегаты v1 (заморожены), ``--project-dir`` до сканирования не доходит
        (известный разрыв P2, см. отчёт T10).
        """
        empty = tmp_path / "empty"
        empty.mkdir()
        user_site = Path(site.getusersitepackages())
        result = cli(
            tmp_path,
            "service",
            "list",
            cwd=empty,
            overrides={
                "HOME": str(tmp_path / "home"),
                "PYTHONPATH": os.pathsep.join([str(PKG_ROOT), str(user_site)]),
            },
        )
        assert result.returncode == 3


class TestInfo:
    """(з) ``platform2 info`` (T10, F14): всегда exit 0, JSON §7, сводка версий."""

    def test_info_exit_0_in_dead_environment(self, tmp_path: Path) -> None:
        """Полностью мёртвое окружение (без конфига/маркера) → exit 0 + секции."""
        empty = tmp_path / "empty"
        empty.mkdir()
        result = cli(tmp_path, "info", "--project-dir", str(empty), cwd=empty)

        assert result.returncode == 0  # всегда 0 (§11.2): деградации — в отчёте
        assert result.stderr == ""
        for section in ("CLI", "Пути", "Зависимости", "Окружение"):
            assert section in result.stdout
        for name in ("docker", "caddy", "master"):
            assert name in result.stdout

    def test_info_docker_permission_denied_exit_0_with_note(self, tmp_path: Path) -> None:
        """T3.8: ``PermissionError`` на docker/сокете → ``info`` exit 0, ``note`` с ``permission denied``."""
        empty = tmp_path / "empty"
        empty.mkdir()
        denied_bin = tmp_path / "denied-bin"
        denied_bin.mkdir()
        fake_docker = denied_bin / "docker"
        fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_docker.chmod(0o644)  # без x-бита exec даёт PermissionError; PATH без других docker
        overrides = {"PATH": str(denied_bin)}

        text = cli(tmp_path, "info", "--project-dir", str(empty), cwd=empty, overrides=overrides)
        assert text.returncode == 0
        assert text.stderr == ""
        assert "permission denied" in text.stdout.lower()
        assert "Traceback" not in text.stdout

        result = cli(tmp_path, "info", "--json", "--project-dir", str(empty), cwd=empty, overrides=overrides)
        assert result.returncode == 0
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        docker = next(dep for dep in payload["dependencies"] if dep["name"] == "docker")
        assert docker["available"] is False
        assert "permission denied" in docker["note"].lower()
        assert docker["failure_kind"] == "unknown"

    def test_info_json_schema(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        result = cli(tmp_path, "info", "--json", "--project-dir", str(empty), cwd=empty)

        assert result.returncode == 0
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert payload["schema_version"] == 1
        assert set(payload) == {
            "schema_version",
            "cli_version",
            "project_root",
            "project_root_source",
            "paths",
            "dependencies",
            "environment",
        }
        assert isinstance(payload["cli_version"], str) and payload["cli_version"]
        assert payload["project_root"] == empty.resolve().as_posix()
        assert payload["project_root_source"] == "flag"
        assert set(payload["paths"]) == {
            "ops_config",
            "user_config",
            "cache_dir",
            "locks_dir",
            "services_root",
            "core_root",
            "caddy_conf_d",
        }
        assert payload["paths"]["locks_dir"].endswith(".platform-locks")
        assert payload["paths"]["services_root"] == (empty / "services").as_posix()
        assert payload["paths"]["core_root"] == (empty / "_core").as_posix()
        assert payload["paths"]["caddy_conf_d"] == (empty / "_core" / "caddy" / "conf.d").as_posix()
        assert set(payload["environment"]) == {"no_color", "term", "platform_env", "ssl_verify", "containerized"}

        deps = {item["name"]: item for item in payload["dependencies"]}
        assert set(deps) == {"docker", "caddy", "master"}
        for dep in deps.values():
            assert set(dep) <= {"name", "version", "available", "note", "failure_kind", "http_status"}
            assert isinstance(dep["available"], bool)
            assert dep["available"] or dep.get("note")  # причина деградации всегда есть
            if not dep["available"]:
                assert "failure_kind" in dep

    def test_info_is_the_only_version_summary(self, tmp_path: Path) -> None:
        """F14: сводка версий — единственная команда ``info``."""
        project = TestServiceList._project(tmp_path / "proj")
        listed = json.loads(cli(tmp_path, "service", "list", "--json", cwd=project).stdout)
        info = json.loads(cli(tmp_path, "info", "--json", cwd=project).stdout)

        assert "cli_version" not in listed
        assert "cli_version" in info


class TestSignals:
    """130: реальный SIGINT висящей команде через boundary (§12.4, §12.5)."""

    def test_sigint_during_command_exits_130_without_traceback(self, tmp_path: Path) -> None:
        """SIGINT после маркера готовности → exit 130, stderr без traceback.

        Детерминированность: харнесс пишет маркер **внутри** команды (уже в
        ``run_app``); сигнал шлётся только после маркера, таймауты везде.
        """
        marker = tmp_path / "ready"
        proc = subprocess.Popen(  # noqa: S603 — свой харнесс, без shell
            [sys.executable, str(FIXTURES_DIR / "hang_cli.py"), str(marker)],
            cwd=tmp_path,
            env=make_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
        try:
            deadline = time.monotonic() + 15.0
            ready = False
            while time.monotonic() < deadline:
                if marker.exists():
                    ready = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            if not ready:
                out, err = proc.communicate()
                pytest.fail(f"харнесс не дошёл до hang-команды (exit={proc.returncode}): {out!r} {err!r}")

            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=30.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        assert proc.returncode == 130
        assert stdout == ""
        assert "прервана по Ctrl-C" in stderr
        assert "Traceback" not in stderr


class TestT9StatusCli:
    """(T9) ``platform2 status``: in-process boundary + реальные адаптеры.

    In-process (``main(argv)``) вместо subprocess ``platform2``: установленный
    entry указывает на основной checkout, а не на worktree прогона. Окружение
    детерминировано: PATH без docker (``docker_unavailable``), прокси сняты
    (Master — мгновенный отказ), ``NO_COLOR=1``.
    """

    def t9_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        from apps_platform import legacy_cli

        for var in (
            "SERVICES_ROOT",
            "OPS_PROJECT_ROOT",
            "OPS_CONFIG_PATH",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "PLATFORM_API_TOKEN",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("NO_PROXY", "*")
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("PATH", str(tmp_path / "no-bin"))
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg-runtime"))
        root = make_ops_project(tmp_path)
        monkeypatch.chdir(root)
        legacy_cli.get_config.cache_clear()
        legacy_cli.get_project_root.cache_clear()
        return root

    def t9_run(self, args: list[str]) -> int:
        from apps_platform.cli import main

        return main(args)

    def t9_with_health_manifest(self, root: Path) -> None:
        manifest = (
            "name: demo\n"
            "visibility: public\n"
            "routing:\n"
            "  - type: domain\n"
            "    domain: demo.example.test\n"
            "    internal_port: 8000\n"
            "    container_name: demo-web\n"
            "health:\n"
            "  endpoint: /healthz\n"
        )
        (root / "services" / "public" / "demo" / "service.yml").write_text(manifest, encoding="utf-8")

    def test_t9_status_lists_services_without_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Регрессия §11.6.3¹: status без аргументов — непустой обзор всех сервисов."""
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "status"])
        out = capsys.readouterr().out
        assert code == 0
        assert "demo" in out
        assert "Платформа:" in out

    def test_t9_status_unknown_section_exit_2_with_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "status", "--sections", "servises"])
        captured = capsys.readouterr()
        assert code == 2
        assert "допустимые секции" in captured.err
        assert "services" in captured.err
        assert captured.out == ""

    @pytest.mark.parametrize("value", ["", ",", "   "])
    def test_t9_status_empty_sections_exit_2(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        value: str,
    ) -> None:
        """M5: ``--sections ''``/``,``/пробелы → exit 2, не ``complete: true``."""
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "--json", "status", "--sections", value])
        captured = capsys.readouterr()
        assert code == 2
        payload = json.loads(captured.out)
        assert payload["error"]["code"] == "invalid_value"
        assert "complete" not in payload

    def test_t9_status_json_additive_fields_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """M4/M7: JSON status содержит аддитивные поля reason/failure_kind при деградации."""
        root = self.t9_env(tmp_path, monkeypatch)
        self.t9_with_health_manifest(root)
        code = self.t9_run(["--project-dir", str(root), "--json", "status"])
        captured = capsys.readouterr()
        assert code == 0
        payload = json.loads(captured.out)
        assert payload["schema_version"] == 1
        rows = payload["sections"]["services"]["data"]
        assert rows and rows[0]["reason"] == "Docker недоступен"
        observations = [obs for section in payload["sections"].values() for obs in section.get("observations", [])]
        assert observations and all("failure_kind" in obs for obs in observations)

    def test_t9_status_service_not_found_exit_2_with_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "status", "nope"])
        captured = capsys.readouterr()
        assert code == 2
        assert "platform2 service list --json" in captured.err

    def test_t9_status_sections_json_contains_only_requested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "--json", "status", "--sections", "services,health"])
        captured = capsys.readouterr()
        assert code == 0
        payload = json.loads(captured.out)
        assert payload["schema_version"] == 1
        assert set(payload["sections"]) == {"services", "health"}

    def test_t9_status_no_prompt_without_yes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Статус никогда не prompt'ит: non-TTY без ``--yes`` завершается сам."""
        root = self.t9_env(tmp_path, monkeypatch)
        code = self.t9_run(["--project-dir", str(root), "--no-input", "status"])
        capsys.readouterr()
        assert code in (0, 3)

    def test_t9_status_strict_docker_unavailable_exit_3(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--strict`` при недоступном Docker → exit 3 (health unavailable)."""
        root = self.t9_env(tmp_path, monkeypatch)
        self.t9_with_health_manifest(root)
        code = self.t9_run(["--project-dir", str(root), "status", "--strict"])
        capsys.readouterr()
        assert code == 3

    def test_t9_status_without_strict_is_partial_exit_0_with_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self.t9_env(tmp_path, monkeypatch)
        self.t9_with_health_manifest(root)
        code = self.t9_run(["--project-dir", str(root), "--json", "status"])
        captured = capsys.readouterr()
        assert code == 0
        payload = json.loads(captured.out)
        assert payload["complete"] is False
        notes = [obs.get("note") for section in payload["sections"].values() for obs in section["observations"]]
        assert any(note and "Docker недоступен" in note for note in notes)

    def test_t9_status_missing_services_root_exit_3(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """H8: отсутствие обязательного ``services_root`` → ``config_not_found`` / exit 3."""
        root = self.t9_env(tmp_path, monkeypatch)
        (root / "services" / "public" / "demo" / "docker-compose.yml").unlink()
        (root / "services" / "public" / "demo").rmdir()
        (root / "services" / "public").rmdir()
        (root / "services").rmdir()
        code = self.t9_run(["--project-dir", str(root), "--json", "status"])
        captured = capsys.readouterr()
        assert code == 3
        payload = json.loads(captured.out)
        assert payload["error"]["code"] == "config_not_found"

    @staticmethod
    def _write_user_config(tmp_path: Path, text: str) -> None:
        user_cfg = tmp_path / "xdg" / "platform" / "config.yml"
        user_cfg.parent.mkdir(parents=True, exist_ok=True)
        user_cfg.write_text(text, encoding="utf-8")

    def test_t35_status_compact_prefs_changes_text_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """T3.5: ``status.compact`` из user config доходит до текстового рендера."""
        root = self.t9_env(tmp_path, monkeypatch)
        self.t9_with_health_manifest(root)
        monkeypatch.setenv("COLUMNS", "120")
        assert self.t9_run(["--project-dir", str(root), "status"]) == 0
        wide = capsys.readouterr().out
        assert "ROUTING / URL" in wide

        self._write_user_config(tmp_path, "status:\n  compact: true\n")
        assert self.t9_run(["--project-dir", str(root), "status"]) == 0
        compact = capsys.readouterr().out
        assert "ROUTING / URL" not in compact
        assert "NAME" in compact

    def test_t35_status_sections_default_from_user_prefs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """T3.5: ``sections`` по умолчанию берутся из ``UserPrefs``."""
        root = self.t9_env(tmp_path, monkeypatch)
        self._write_user_config(tmp_path, "status:\n  sections: [services]\n")
        code = self.t9_run(["--project-dir", str(root), "--json", "status"])
        captured = capsys.readouterr()
        assert code == 0
        payload = json.loads(captured.out)
        assert set(payload["sections"]) == {"services"}

    def test_t35_status_json_not_affected_by_compact_pref(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """T3.5: ``--json`` (GlobalOpts) выбирает JSON-рендер независимо от compact."""
        root = self.t9_env(tmp_path, monkeypatch)
        self.t9_with_health_manifest(root)
        self._write_user_config(tmp_path, "status:\n  compact: true\n")
        code = self.t9_run(["--project-dir", str(root), "--json", "status"])
        captured = capsys.readouterr()
        assert code == 0
        payload = json.loads(captured.out)
        assert payload["schema_version"] == 1
        assert "services" in payload["sections"]
