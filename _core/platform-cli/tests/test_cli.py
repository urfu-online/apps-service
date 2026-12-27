"""
Тесты для CLI модуля apps_platform.legacy_cli
"""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import typer
import yaml
from typer.testing import CliRunner

from apps_platform import legacy_cli as legacy_cli_module
from apps_platform.api_client import APIClientError
from apps_platform.caddy_parser import parse_caddy_config
from apps_platform.core.errors import ERROR_REGISTRY, PlatformError

# Импортируем функции для тестирования
from apps_platform.legacy_cli import (
    AVAILABILITY_TIMEOUT,
    CADDY_DEFAULT_CONTAINER_NAME,
    DOCKER_TIMEOUT,
    MAX_URLS_DISPLAY,
    REQUEST_TIMEOUT,
    _expand_env_vars,
    _get_ssl_verify,
    _matches_service,
    _parse_caddy_config,
    _parse_compose_port_mapping,
    app,
    legacy_exit_code,
    validate_service_name,
)

# typer.Exit (v2: ``typer.exceptions.Exit``, не ``click.exceptions.Exit``)
Exit = typer.Exit

runner = CliRunner()

#: Корень пакета — ``PYTHONPATH`` subprocess-прогонов v1 entrypoint.
PKG_ROOT: Path = Path(__file__).resolve().parent.parent

#: Мини-драйвер v1 entrypoint: импорт как у console-script ``platform`` +
#: изоляция от системных кандидатов ops-конфига (patch до вызова ``main``).
_LEGACY_ENTRY = (
    "from apps_platform import legacy_cli; legacy_cli._SYSTEM_CONFIG_PATHS = (); raise SystemExit(legacy_cli.main())"
)

#: Переменные окружения конфига, которые изолируются в subprocess-прогонах.
_ENV_ISOLATE = (
    "OPS_PROJECT_ROOT",
    "OPS_CONFIG_PATH",
    "SERVICES_ROOT",
    "PLATFORM_ENV",
    "PLATFORM_SSL_VERIFY",
    "PLATFORM_API_TOKEN",
    "PLATFORM_INSECURE",
)


def _isolated_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Детерминированное окружение v1 subprocess-прогона."""
    env = {key: value for key, value in os.environ.items() if key not in _ENV_ISOLATE}
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
            "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
            "XDG_RUNTIME_DIR": str(tmp_path / "xdg-runtime"),
            "NO_COLOR": "1",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(PKG_ROOT),
        }
    )
    env.update(overrides)
    return env


def _run_legacy(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Запуск v1 entrypoint ``platform`` отдельным процессом (как console-script)."""
    return subprocess.run(  # noqa: S603 — свой процесс, без shell
        [sys.executable, "-c", _LEGACY_ENTRY, *args],
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestConstants:
    """Тесты констант."""

    def test_max_urls_display(self):
        """Проверка константы MAX_URLS_DISPLAY."""
        assert MAX_URLS_DISPLAY == 3

    def test_availability_timeout(self):
        """Проверка константы AVAILABILITY_TIMEOUT."""
        assert AVAILABILITY_TIMEOUT == 3

    def test_caddy_default_container_name(self):
        """Проверка константы CADDY_DEFAULT_CONTAINER_NAME."""
        assert CADDY_DEFAULT_CONTAINER_NAME == "caddy"

    def test_docker_timeout(self):
        """Проверка константы DOCKER_TIMEOUT."""
        assert DOCKER_TIMEOUT == 10

    def test_request_timeout(self):
        """Проверка константы REQUEST_TIMEOUT."""
        assert REQUEST_TIMEOUT == 10


class TestExpandEnvVars:
    """Тесты функции раскрытия переменных окружения."""

    def test_simple_variable(self):
        """Раскрытие простой переменной без значения по умолчанию."""
        with patch.dict(os.environ, {"TEST_VAR": "value"}):
            result = _expand_env_vars("${TEST_VAR}")
            assert result == "value"

    def test_variable_with_default_used(self):
        """Использование значения по умолчанию когда переменная не задана."""
        with patch.dict(os.environ, {}, clear=False):
            # Удаляем переменную если она есть
            env_copy = {k: v for k, v in os.environ.items() if k != "MISSING_VAR"}
            with patch.dict(os.environ, env_copy, clear=True):
                result = _expand_env_vars("${MISSING_VAR:-fallback}")
                assert result == "fallback"

    def test_variable_with_default_not_used(self):
        """Значение по умолчанию не используется когда переменная задана."""
        with patch.dict(os.environ, {"EXISTING_VAR": "actual_value"}):
            result = _expand_env_vars("${EXISTING_VAR:-fallback}")
            assert result == "actual_value"

    def test_no_variables(self):
        """Строка без переменных возвращается как есть."""
        result = _expand_env_vars("plain text without variables")
        assert result == "plain text without variables"

    def test_empty_string(self):
        """Пустая строка возвращается как есть."""
        result = _expand_env_vars("")
        assert result == ""

    def test_multiple_variables(self):
        """Несколько переменных в одной строке."""
        with patch.dict(os.environ, {"VAR1": "first", "VAR2": "second"}):
            result = _expand_env_vars("${VAR1} and ${VAR2}")
            assert result == "first and second"

    def test_mixed_variables_and_defaults(self):
        """Смесь заданных переменных и значений по умолчанию."""
        with patch.dict(os.environ, {"VAR1": "exists"}):
            env_copy = {k: v for k, v in os.environ.items() if k != "VAR2"}
            with patch.dict(os.environ, env_copy, clear=True):
                os.environ["VAR1"] = "exists"
                result = _expand_env_vars("${VAR1} and ${VAR2:-default}")
                assert result == "exists and default"


class TestMatchesService:
    """Тесты функции сопоставления имён контейнеров и сервисов."""

    def test_exact_match(self):
        """Точное совпадение имён."""
        assert _matches_service("caddy", "caddy") is True

    def test_prefix_with_dash(self):
        """Совпадение по префиксу с дефисом."""
        assert _matches_service("caddy-frontend-1", "caddy") is True

    def test_prefix_with_underscore(self):
        """Совпадение по префиксу с подчёркиванием."""
        assert _matches_service("caddy_db_1", "caddy") is True

    def test_suffix_with_dash(self):
        """Совпадение по суффиксу с дефисом."""
        assert _matches_service("platform-caddy", "caddy") is True

    def test_suffix_with_underscore(self):
        """Совпадение по суффиксу с подчёркиванием."""
        assert _matches_service("backup_support_1", "support") is True

    def test_contains_service_name(self):
        """Сервис содержится в имени контейнера."""
        assert _matches_service("course-archive-explorer-backend-1", "course-archive-explorer") is True

    def test_no_match(self):
        """Нет совпадений."""
        assert _matches_service("unrelated-container", "caddy") is False


class TestParseCaddyConfig:
    """Тесты парсинга Caddy конфигурации."""

    def test_empty_conf_d(self, tmp_path):
        """Пустая директория conf.d возвращает пустой список."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        result = parse_caddy_config("test_service", caddy_path)
        assert result == []

    def test_nonexistent_conf_d(self, tmp_path):
        """Несуществующая директория conf.d возвращает пустой список."""
        caddy_path = tmp_path / "caddy"

        result = parse_caddy_config("test_service", caddy_path)
        assert result == []

    def test_parse_domain_route(self, tmp_path):
        """Парсинг доменного маршрута."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        caddy_file = conf_d / "test.caddy"
        caddy_file.write_text("""example.com {
    reverse_proxy http://localhost:8000
}""")

        result = parse_caddy_config("test", caddy_path)
        assert len(result) == 1
        assert result[0]["type"] == "domain"
        assert result[0]["domain"] == "example.com"

    def test_parse_subfolder_route(self, tmp_path):
        """Парсинг маршрута с подпапкой."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        caddy_file = conf_d / "test.caddy"
        caddy_file.write_text("""example.com {
    handle /api/* {
        reverse_proxy http://localhost:8000
    }
}""")

        result = parse_caddy_config("test", caddy_path)
        # Должен быть домен и subfolder
        domains = [r for r in result if r["type"] == "domain"]
        subfolders = [r for r in result if r["type"] == "subfolder"]
        assert len(domains) >= 1
        assert len(subfolders) >= 1
        assert subfolders[0]["path"] == "/api/*"

    def test_backend_extraction(self, tmp_path):
        """Извлечение бэкэнда из reverse_proxy."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        caddy_file = conf_d / "test.caddy"
        caddy_file.write_text("""api.example.com {
    reverse_proxy http://backend-service:8080
}""")

        result = parse_caddy_config("test", caddy_path)
        assert len(result) == 1
        assert result[0].get("backend") == "backend-service:8080"

    def test_skip_import_blocks(self, tmp_path):
        """Пропуск блоков import."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        caddy_file = conf_d / "test.caddy"
        caddy_file.write_text("""import sites/*

example.com {
    reverse_proxy http://localhost:8000
}""")

        result = parse_caddy_config("test", caddy_path)
        # Должен быть только example.com, без import
        domains = [r for r in result if r["domain"] != "{"]
        assert len(domains) >= 1

    def test_backward_compat_wrapper(self, tmp_path):
        """Проверяем, что старый импорт `_parse_caddy_config` не сломан."""
        caddy_path = tmp_path / "caddy"
        conf_d = caddy_path / "conf.d"
        conf_d.mkdir(parents=True)

        caddy_file = conf_d / "test.caddy"
        caddy_file.write_text(
            """example.com {
    reverse_proxy http://localhost:8000
}"""
        )

        result = _parse_caddy_config("test", caddy_path)
        assert len(result) == 1


class TestParseComposePortMapping:
    """Тесты парсинга порт-маппинга docker-compose с поддержкой IPv6."""

    @pytest.mark.parametrize(
        "mapping,expected",
        [
            ("8080:80", 8080),
            ("0.0.0.0:8080:80", 8080),
            ("[::1]:8080:80", 8080),
            ("[2001:db8::1]:12345:80", 12345),
            ("8080:80/tcp", 8080),
            ("::1:8080:80", 8080),
        ],
    )
    def test_parse_supported_formats(self, mapping, expected):
        assert _parse_compose_port_mapping(mapping) == expected


class TestValidateServiceName:
    def test_accepts_128_chars(self):
        name = "a" * 128
        assert validate_service_name(name) == name

    def test_rejects_129_chars(self):
        name = "a" * 129
        with pytest.raises(Exit):
            validate_service_name(name)


class TestSslVerifyLogic:
    def test_production_forces_verify_true(self):
        with patch.dict(os.environ, {"PLATFORM_ENV": "production", "PLATFORM_SSL_VERIFY": "false"}, clear=False):
            assert _get_ssl_verify(insecure=False) is True

    def test_production_ignores_insecure_flag(self):
        with patch.dict(os.environ, {"PLATFORM_ENV": "production"}, clear=False):
            assert _get_ssl_verify(insecure=True) is True

    def test_non_production_allows_insecure(self):
        with patch.dict(os.environ, {"PLATFORM_ENV": "development"}, clear=False):
            assert _get_ssl_verify(insecure=True) is False


class TestListAvailabilityIntegration:
    def test_list_check_insecure_ignored_in_production(self):
        with (
            patch.dict(os.environ, {"PLATFORM_ENV": "production"}, clear=False),
            patch("apps_platform.legacy_cli.get_services") as get_services_mock,
            patch("apps_platform.legacy_cli._get_all_container_statuses") as statuses_mock,
            patch("apps_platform.legacy_cli._get_actual_service_urls") as urls_mock,
            patch("apps_platform.legacy_cli.requests.get") as get_mock,
        ):
            get_services_mock.return_value = {"demo": {"path": Path("/tmp/demo"), "type": "public"}}
            statuses_mock.return_value = {"demo": "Up 10 seconds"}
            urls_mock.return_value = ["https://example.com"]
            get_mock.return_value.status_code = 200

            result = runner.invoke(app, ["list", "--check", "--insecure"])
            assert result.exit_code == 0

            _args, kwargs = get_mock.call_args
            assert kwargs["verify"] is True

    def test_list_check_insecure_disables_verify_in_dev(self):
        with (
            patch.dict(os.environ, {"PLATFORM_ENV": "development"}, clear=False),
            patch("apps_platform.legacy_cli.get_services") as get_services_mock,
            patch("apps_platform.legacy_cli._get_all_container_statuses") as statuses_mock,
            patch("apps_platform.legacy_cli._get_actual_service_urls") as urls_mock,
            patch("apps_platform.legacy_cli.requests.get") as get_mock,
        ):
            get_services_mock.return_value = {"demo": {"path": Path("/tmp/demo"), "type": "public"}}
            statuses_mock.return_value = {"demo": "Up 10 seconds"}
            urls_mock.return_value = ["https://example.com"]
            get_mock.return_value.status_code = 200

            result = runner.invoke(app, ["list", "--check", "--insecure"])
            assert result.exit_code == 0

            _args, kwargs = get_mock.call_args
            assert kwargs["verify"] is False

    @pytest.mark.parametrize(
        "mapping",
        [
            "",  # пусто
            "80",  # только container_port
            "[::1]",  # не похоже на mapping
            "bad:format",
            "127.0.0.1:abc:80",
            "[::1]:abc:80",
            "[::1]:8080",  # нет container_port
        ],
    )
    def test_parse_unsupported_formats(self, mapping):
        assert _parse_compose_port_mapping(mapping) is None


class TestBackupCommands:
    """Тесты команд управления бэкапами Kopia (``commands/backups.py``).

    Контракт v2:

    - диспетч группы: подкоманды ``create``/``list``/``restore``/``delete``
      + устаревший синтаксис ``backup <service>`` (скрытая команда
      ``__legacy__``; первый токен больше не съедается позиционным
      аргументом callback'а — см. ``_BackupGroup.resolve_command``);
    - клиент берётся через ``commands.backups.get_api_client`` (async-CM),
      ответы — dict; ``create_backup`` без ``dry_run``;
    - ``_ensure_backup_enabled`` читает реальный ``service.yml``
      (патятся ``legacy_cli.get_services``/``get_service_or_fail``);
    - exit-коды: успех 0; бэкап не включён 1; API-ошибка 1; пустой список 0
      (предупреждение + return, не Exit); ``delete`` без ``--force``
      спрашивает подтверждение.
    """

    @pytest.fixture
    def runner(self):
        """CliRunner для тестов."""
        return CliRunner()

    @pytest.fixture
    def mock_backup_api_client(self) -> AsyncMock:
        """Мок v2-клиента бэкапов."""
        return AsyncMock()

    @pytest.fixture
    def patch_backup_client(self, mock_backup_api_client: AsyncMock) -> None:
        """Патч ``commands.backups.get_api_client`` (async-CM → мок-клиент)."""
        with patch("apps_platform.commands.backups.get_api_client") as mock_get_client:
            mock_get_client.return_value.__aenter__.return_value = mock_backup_api_client
            yield

    @staticmethod
    def _write_service_project(tmp_path: Path, *, enabled: bool) -> Path:
        """Каталог ``test-service`` с ``service.yml`` (секция backup)."""
        svc_dir = tmp_path / "services" / "public" / "test-service"
        svc_dir.mkdir(parents=True)
        (svc_dir / "service.yml").write_text(
            yaml.safe_dump({"backup": {"enabled": enabled}}),
            encoding="utf-8",
        )
        return svc_dir

    @pytest.fixture
    def backup_project_enabled(self, tmp_path: Path):
        """Сервис с включённым бэкапом (реальный ``service.yml``)."""
        svc_dir = self._write_service_project(tmp_path, enabled=True)
        with (
            patch(
                "apps_platform.legacy_cli.get_services",
                return_value={"test-service": {"path": svc_dir, "type": "public"}},
            ),
            patch("apps_platform.legacy_cli.get_service_or_fail", return_value=svc_dir),
        ):
            yield svc_dir

    @pytest.fixture
    def backup_project_disabled(self, tmp_path: Path):
        """Сервис с выключенным бэкапом (реальный ``service.yml``)."""
        svc_dir = self._write_service_project(tmp_path, enabled=False)
        with (
            patch(
                "apps_platform.legacy_cli.get_services",
                return_value={"test-service": {"path": svc_dir, "type": "public"}},
            ),
            patch("apps_platform.legacy_cli.get_service_or_fail", return_value=svc_dir),
        ):
            yield svc_dir

    def test_backup_create_success(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup create <svc> → stdout с ✅ и snapshot_id, код 0."""
        mock_backup_api_client.create_backup.return_value = {
            "snapshot_id": "k123456789",
            "status": "success",
            "message": "Backup created successfully",
        }

        result = runner.invoke(app, ["backup", "create", "test-service"])

        assert result.exit_code == 0
        assert "✅" in result.output
        assert "k123456789" in result.output
        # v2: dry_run убран — вызов без тела/флагов
        mock_backup_api_client.create_backup.assert_called_once_with("test-service")

    def test_backup_create_disabled(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_disabled: Path,
    ) -> None:
        """backup create <svc> → «не включены», код 1."""
        result = runner.invoke(app, ["backup", "create", "test-service"])

        assert result.exit_code == 1
        assert "не включены" in result.output.lower()

    def test_backup_create_api_error(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup create <svc> → ❌ ошибка API, код 1."""
        mock_backup_api_client.create_backup.side_effect = APIClientError("Connection failed")

        result = runner.invoke(app, ["backup", "create", "test-service"])

        assert result.exit_code == 1
        assert "❌" in result.output
        assert "Connection failed" in result.output

    @pytest.mark.parametrize(
        ("code", "expected_exit"),
        [("master_unavailable", 1), ("cancelled", 130)],
    )
    def test_backup_create_platform_error_v1_exit(
        self,
        runner: CliRunner,
        backup_project_enabled: Path,
        code: str,
        expected_exit: int,
    ) -> None:
        """PlatformError из v1-команды → текст v1, exit по legacy_exit_code, без JSON."""
        with patch(
            "apps_platform.commands.backups.get_api_client",
            side_effect=PlatformError(code=code, message=f"Сбой: {code}"),
        ):
            result = runner.invoke(app, ["backup", "create", "test-service"])

        assert result.exit_code == expected_exit
        assert f"Сбой: {code}" in result.output
        assert "schema_version" not in result.output
        assert not result.output.lstrip().startswith("{")

    def test_backup_list_success(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup list <svc> → таблица с данными, код 0."""
        mock_backup_api_client.list_backups.return_value = [
            {
                "snapshot_id": "k123456789",
                "created_at": "2024-01-01T12:00:00+00:00",
                "size_bytes": 1024 * 1024,
                "retention_days": 7,
                "status": "completed",
            },
            {
                "snapshot_id": "k987654321",
                "created_at": "2024-01-02T12:00:00+00:00",
                "size_bytes": 2048 * 1024,
                "retention_days": 14,
                "status": "completed",
            },
        ]

        result = runner.invoke(app, ["backup", "list", "test-service"])

        assert result.exit_code == 0
        assert "k123456789" in result.output
        assert "k987654321" in result.output
        assert "1.00 MB" in result.output
        mock_backup_api_client.list_backups.assert_called_once_with("test-service")

    def test_backup_list_empty(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup list <svc> → «не найдено», код 0 (v2: предупреждение + return)."""
        mock_backup_api_client.list_backups.return_value = []

        result = runner.invoke(app, ["backup", "list", "test-service"])

        assert result.exit_code == 0
        assert "не найдено" in result.output.lower()
        mock_backup_api_client.list_backups.assert_called_once_with("test-service")

    def test_backup_list_api_error(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup list <svc> → ❌ ошибка API, код 1."""
        mock_backup_api_client.list_backups.side_effect = APIClientError("Service unavailable")

        result = runner.invoke(app, ["backup", "list", "test-service"])

        assert result.exit_code == 1
        assert "❌" in result.output
        assert "Service unavailable" in result.output

    def test_backup_restore_with_force(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup restore <svc> <id> --force --target → API с target/force, код 0."""
        mock_backup_api_client.restore_backup.return_value = {
            "success": True,
            "message": "Restoration started",
            "operation_id": "restore-op-123",
        }

        result = runner.invoke(
            app,
            ["backup", "restore", "test-service", "k123456789", "--force", "--target", "/tmp/restore"],
        )

        assert result.exit_code == 0
        assert "restore-op-123" in result.output
        # v2: команда передаёт аргументы позиционно (service, snapshot, target, force)
        mock_backup_api_client.restore_backup.assert_called_once_with(
            "test-service",
            "k123456789",
            "/tmp/restore",
            True,
        )

    def test_backup_restore_without_force(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup restore <svc> <id> (без --force) → force=False."""
        mock_backup_api_client.restore_backup.return_value = {
            "success": True,
            "message": "Restoration started",
        }

        result = runner.invoke(
            app,
            ["backup", "restore", "test-service", "k123456789", "--target", "/tmp/restore"],
        )

        assert result.exit_code == 0
        mock_backup_api_client.restore_backup.assert_called_once_with(
            "test-service",
            "k123456789",
            "/tmp/restore",
            False,
        )

    def test_backup_delete_success(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """Удаление снапшота с --force (без подтверждения), код 0."""
        mock_backup_api_client.delete_backup.return_value = {
            "success": True,
            "message": "Snapshot deleted",
        }

        result = runner.invoke(app, ["backup", "delete", "k123456789", "--force"])

        assert result.exit_code == 0
        assert "Snapshot deleted" in result.output
        mock_backup_api_client.delete_backup.assert_called_once_with("k123456789")

    def test_backup_delete_not_found(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """Удаление несуществующего снапшота → ❌, код 1."""
        mock_backup_api_client.delete_backup.side_effect = APIClientError("Snapshot not found")

        result = runner.invoke(app, ["backup", "delete", "invalid-id", "--force"])

        assert result.exit_code == 1
        assert "❌" in result.output
        assert "Snapshot not found" in result.output
        mock_backup_api_client.delete_backup.assert_called_once_with("invalid-id")

    def test_backup_delete_confirm_yes(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """backup delete <id> без --force + ввод «y» → подтверждение, код 0."""
        mock_backup_api_client.delete_backup.return_value = {
            "success": True,
            "message": "Snapshot deleted",
        }

        result = runner.invoke(app, ["backup", "delete", "k123456789"], input="y\n")

        assert result.exit_code == 0
        assert "Вы уверены" in result.output
        mock_backup_api_client.delete_backup.assert_called_once_with("k123456789")

    def test_backup_legacy_syntax_creates_backup(
        self,
        runner: CliRunner,
        patch_backup_client: None,
        backup_project_enabled: Path,
        mock_backup_api_client: AsyncMock,
    ) -> None:
        """Устаревший синтаксис ``backup <service>`` → предупреждение + create."""
        mock_backup_api_client.create_backup.return_value = {"snapshot_id": "k123456789"}

        result = runner.invoke(app, ["backup", "test-service"])

        assert result.exit_code == 0
        assert "устарела" in result.output
        assert "k123456789" in result.output
        mock_backup_api_client.create_backup.assert_called_once_with("test-service")

    def test_backup_bare_shows_group_help(
        self,
        runner: CliRunner,
    ) -> None:
        """Голый ``platform backup`` → help группы, код 0."""
        result = runner.invoke(app, ["backup"])

        assert result.exit_code == 0
        assert "Usage" in result.output
        assert "create" in result.output


class TestDryRun:
    """Тесты ``--dry-run`` для ``deploy`` и ``new`` (Шаг 10)."""

    def test_deploy_dry_run_does_not_call_subprocess(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``platform deploy mysvc --dry-run`` не вызывает ``subprocess.run``."""
        project_root = tmp_path / "project"
        project_root.mkdir()
        services_path = project_root / "services" / "public" / "mysvc"
        services_path.mkdir(parents=True)
        (services_path / "docker-compose.yml").write_text("version: '3.8'\n")

        cfg = project_root / ".ops-config.yml"
        cfg.write_text(yaml.safe_dump({"services_path": "services"}))

        monkeypatch.setenv("OPS_PROJECT_ROOT", str(project_root))
        from apps_platform.legacy_cli import get_config, get_project_root

        get_project_root.cache_clear()
        get_config.cache_clear()

        with patch("apps_platform.legacy_cli.subprocess.run") as mock_run:
            result = runner.invoke(app, ["deploy", "mysvc", "--dry-run"])

        assert result.exit_code == 0
        assert "DRY-RUN" in result.output
        assert "mysvc" in result.output
        mock_run.assert_not_called()

    def test_new_dry_run_does_not_create_files(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``platform new mysvc --dry-run`` не создаёт файлы и каталоги."""
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / "services").mkdir()
        (project_root / ".ops-config.yml").write_text(
            yaml.safe_dump({"services_path": "services"}),
        )

        monkeypatch.setenv("OPS_PROJECT_ROOT", str(project_root))
        from apps_platform.legacy_cli import get_config, get_project_root

        get_project_root.cache_clear()
        get_config.cache_clear()

        result = runner.invoke(app, ["new", "mysvc", "public", "--dry-run"])

        assert result.exit_code == 0
        assert "DRY-RUN" in result.output
        target = project_root / "services" / "public" / "mysvc"
        assert not target.exists()


class TestPlatformLock:
    """Тесты ``platform_lock`` (Шаг 17)."""

    def test_lock_acquired_and_released(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``platform_lock`` захватывает и освобождает блокировку."""
        from apps_platform.legacy_cli import platform_lock

        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        with platform_lock():
            lock_file = tmp_path / "platform-cli.lock"
            assert lock_file.exists()
            # Файл-блокировка создаётся с правами 0600
            mode = lock_file.stat().st_mode & 0o777
            assert mode == 0o600

        # После выхода блокировка снята — можем захватить снова
        with platform_lock():
            pass

    def test_concurrent_lock_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Второй non-blocking ``platform_lock`` → ``typer.Exit(1)``."""
        from apps_platform import legacy_cli as _cli
        from apps_platform.legacy_cli import platform_lock

        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

        with platform_lock(), pytest.raises(_cli.typer.Exit), platform_lock():
            pass  # pragma: no cover

    def test_blocking_lock_waits_until_released(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``blocking=True`` с ``timeout > 0`` ожидает освобождения."""
        import threading
        import time

        from apps_platform.legacy_cli import platform_lock

        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

        holder_entered = threading.Event()
        holder_release = threading.Event()
        second_acquired = threading.Event()

        def hold_lock() -> None:
            with platform_lock():
                holder_entered.set()
                holder_release.wait(timeout=2.0)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        try:
            assert holder_entered.wait(timeout=2.0), "holder thread did not enter lock"

            # Второй вызов с blocking=True и timeout=2.0 — должен захватить после release
            def wait_lock() -> None:
                with platform_lock(blocking=True, timeout=2.0):
                    second_acquired.set()

            t2 = threading.Thread(target=wait_lock, daemon=True)
            t2.start()
            time.sleep(0.2)
            assert not second_acquired.is_set(), "second acquired too early"

            holder_release.set()
            t2.join(timeout=2.0)
            assert second_acquired.is_set(), "second lock did not acquire after release"
        finally:
            holder_release.set()
            t.join(timeout=2.0)

    def test_blocking_lock_times_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``blocking=True`` с малым ``timeout`` → ``typer.Exit(1)`` при таймауте."""
        import threading

        from apps_platform import legacy_cli as _cli
        from apps_platform.legacy_cli import platform_lock

        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

        holder_entered = threading.Event()
        holder_release = threading.Event()

        def hold_lock() -> None:
            with platform_lock():
                holder_entered.set()
                holder_release.wait(timeout=3.0)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        try:
            assert holder_entered.wait(timeout=2.0)

            with pytest.raises(_cli.typer.Exit), platform_lock(blocking=True, timeout=0.2):
                pass  # pragma: no cover
        finally:
            holder_release.set()
            t.join(timeout=3.0)


class TestLegacyExitCode:
    """Unit-тесты compat-адаптера exit-кодов v1 (ADR-009 §3, T3.7)."""

    def test_success_is_zero(self) -> None:
        """Успех (нет исключения) → 0."""
        assert legacy_exit_code(None) == 0

    @pytest.mark.parametrize("code", sorted(code for code in ERROR_REGISTRY if code != "cancelled"))
    def test_all_other_platform_errors_map_to_1(self, code: str) -> None:
        """Любой PlatformError кроме cancelled → 1 (v1-контракт, не реестр §12.4)."""
        assert legacy_exit_code(PlatformError(code=code, message="m")) == 1

    def test_config_not_found_v1_1_vs_v2_3(self) -> None:
        """config_not_found: v1 → 1, при этом v2 exit_code из реестра остаётся 3."""
        err = PlatformError(code="config_not_found", message="m")
        assert err.exit_code == 3
        assert legacy_exit_code(err) == 1

    def test_cancelled_platform_error_is_130(self) -> None:
        """PlatformError(cancelled) → 130."""
        err = PlatformError(code="cancelled", message="m")
        assert err.exit_code == 130
        assert legacy_exit_code(err) == 130

    def test_keyboard_interrupt_and_abort_are_130(self) -> None:
        """Ctrl-C (KeyboardInterrupt) и Abort → 130."""
        assert legacy_exit_code(KeyboardInterrupt()) == 130
        assert legacy_exit_code(typer.Abort()) == 130

    def test_usage_and_click_errors_are_2(self) -> None:
        """Ошибки разбора argv/usage Click/Typer → 2."""
        from typer._click.exceptions import ClickException, UsageError

        assert legacy_exit_code(UsageError("bad")) == 2
        assert legacy_exit_code(ClickException("bad")) == 2
        assert legacy_exit_code(typer.BadParameter("bad")) == 2

        click = pytest.importorskip("click")
        assert legacy_exit_code(click.UsageError("bad")) == 2

    def test_typer_exit_and_system_exit_keep_own_code(self) -> None:
        """typer.Exit/SystemExit сохраняют собственный код."""
        assert legacy_exit_code(typer.Exit(0)) == 0
        assert legacy_exit_code(typer.Exit(1)) == 1
        assert legacy_exit_code(typer.Exit(2)) == 2
        assert legacy_exit_code(SystemExit(0)) == 0
        assert legacy_exit_code(SystemExit(None)) == 0
        assert legacy_exit_code(SystemExit(2)) == 2

    def test_unknown_exception_is_1(self) -> None:
        """Прочие неожиданные исключения на v1-границе → 1."""
        assert legacy_exit_code(ValueError("boom")) == 1


class TestLegacyCliBoundary:
    """Compat-граница entrypoint ``platform`` (v1): текстовый вывод без JSON."""

    def test_usage_error_exit_2_subprocess(self, tmp_path: Path) -> None:
        """Ошибка argv (нет аргумента) → exit 2, вывод Click, без JSON."""
        result = _run_legacy(["deploy"], cwd=tmp_path, env=_isolated_env(tmp_path))
        combined = result.stdout + result.stderr
        assert result.returncode == 2
        assert "Missing argument" in combined
        assert "schema_version" not in combined
        assert not combined.lstrip().startswith("{")

    def test_config_not_found_exit_1_subprocess(self, tmp_path: Path) -> None:
        """Отсутствие ops-конфига → exit 1 (v1), текст «❌ …», без JSON."""
        work = tmp_path / "work"
        work.mkdir()
        result = _run_legacy(["info"], cwd=work, env=_isolated_env(tmp_path))
        combined = result.stdout + result.stderr
        assert result.returncode == 1
        assert "❌" in result.stdout
        assert "Конфиг не найден" in result.stdout
        assert "schema_version" not in combined
        assert not result.stdout.lstrip().startswith("{")

    def test_backup_disabled_exit_1_subprocess(self, tmp_path: Path) -> None:
        """Бэкап выключен в service.yml → exit 1, v1-сообщение, без JSON."""
        project = tmp_path / "project"
        svc = project / "services" / "public" / "test-service"
        svc.mkdir(parents=True)
        (project / ".ops-root").write_text("", encoding="utf-8")
        (project / ".ops-config.yml").write_text("master_url: http://master.test\n", encoding="utf-8")
        (svc / "service.yml").write_text(yaml.safe_dump({"backup": {"enabled": False}}), encoding="utf-8")
        (svc / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

        env = _isolated_env(tmp_path, OPS_PROJECT_ROOT=str(project))
        result = _run_legacy(["backup", "create", "test-service"], cwd=project, env=env)
        combined = result.stdout + result.stderr
        assert result.returncode == 1
        assert "не включены" in result.stdout.lower()
        assert "schema_version" not in combined
        assert not result.stdout.lstrip().startswith("{")

    def test_platform_error_caught_by_boundary_exit_1(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """PlatformError из v1-команды ловится границей: текст v1, exit 1, без JSON."""

        def boom() -> dict[str, object]:
            raise PlatformError(code="docker_unavailable", message="Docker недоступен")

        monkeypatch.setattr(legacy_cli_module, "get_services", boom)
        code = legacy_cli_module.main(["list"])
        captured = capsys.readouterr()
        assert code == 1
        assert "❌ Docker недоступен" in captured.out
        assert "schema_version" not in captured.out + captured.err
        assert not captured.out.lstrip().startswith("{")

    def test_config_not_found_in_process_exit_1(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """get_config → PlatformError(config_not_found) → v1 exit 1 через main."""
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        monkeypatch.setenv("OPS_PROJECT_ROOT", str(work))
        monkeypatch.delenv("OPS_CONFIG_PATH", raising=False)
        legacy_cli_module.get_project_root.cache_clear()
        legacy_cli_module.get_config.cache_clear()
        try:
            with patch.object(legacy_cli_module, "_SYSTEM_CONFIG_PATHS", ()):
                code = legacy_cli_module.main(["info"])
        finally:
            legacy_cli_module.get_project_root.cache_clear()
            legacy_cli_module.get_config.cache_clear()

        captured = capsys.readouterr()
        assert code == 1
        assert "❌ Конфиг не найден" in captured.out
        assert "schema_version" not in captured.out + captured.err

    def test_cancelled_platform_error_exit_130(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """PlatformError(cancelled) → 130 без JSON."""

        def boom() -> dict[str, object]:
            raise PlatformError(code="cancelled", message="Операция прервана по Ctrl-C; ничего не изменено.")

        monkeypatch.setattr(legacy_cli_module, "get_services", boom)
        code = legacy_cli_module.main(["list"])
        captured = capsys.readouterr()
        assert code == 130
        assert "прервана" in captured.out
        assert "schema_version" not in captured.out + captured.err

    def test_keyboard_interrupt_exit_130(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Ctrl-C внутри команды → exit 130, v1-сообщение, без traceback/JSON."""
        interrupt_app = typer.Typer(add_completion=False)

        @interrupt_app.command()
        def boom() -> None:
            raise KeyboardInterrupt

        @interrupt_app.command()
        def noop() -> None:
            pass

        monkeypatch.setattr(legacy_cli_module, "app", interrupt_app)
        code = legacy_cli_module.main(["boom"])
        captured = capsys.readouterr()
        assert code == 130
        assert "Ctrl-C" in captured.out
        assert "Traceback" not in captured.out + captured.err
        assert "schema_version" not in captured.out + captured.err

    def test_sigint_subprocess_exit_130(self, tmp_path: Path) -> None:
        """Реальный SIGINT висящей v1-команде → exit 130 без traceback/JSON."""
        driver = tmp_path / "hang_v1.py"
        driver.write_text(
            (
                "import sys\n"
                "import time\n"
                "from pathlib import Path\n"
                "import typer\n"
                "from apps_platform import legacy_cli\n"
                "marker = Path(sys.argv[1])\n"
                "app = typer.Typer(add_completion=False)\n"
                "@app.command()\n"
                "def hang() -> None:\n"
                "    marker.write_text('ready', encoding='utf-8')\n"
                "    time.sleep(60)\n"
                "@app.command()\n"
                "def noop() -> None:\n"
                "    pass\n"
                "legacy_cli.app = app\n"
                "raise SystemExit(legacy_cli.main(['hang']))\n"
            ),
            encoding="utf-8",
        )
        marker = tmp_path / "ready"
        proc = subprocess.Popen(  # noqa: S603 — собственный драйвер, без shell
            [sys.executable, str(driver), str(marker)],
            cwd=tmp_path,
            env=_isolated_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
                out, err = proc.communicate(timeout=5)
                pytest.fail(f"драйвер не добрался до висящей команды (exit={proc.returncode}): {out!r} {err!r}")

            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=15.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

        assert proc.returncode == 130
        assert "Ctrl-C" in stdout
        assert "Traceback" not in stdout + stderr
        assert "schema_version" not in stdout + stderr


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
