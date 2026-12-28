"""Тесты ``KopiaConnectionConfig``/``KopiaTimeouts`` (T2.2, §7.1 спеки).

Проверяют приоритеты host/port/user/паролей, fallback на ``KOPIA_SERVER_URL``,
дефолтные таймауты, frozen-контракт, dry_run с пустым паролем и отсутствие
чтения ``os.environ`` для ``KOPIA_*`` вне конфига (AST-проверка).
"""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.services.kopia.connection import (
    KopiaConnectionConfig,
    KopiaTimeouts,
)
from app.services.kopia.env_builder import build_kopia_env


_KOPIA_ENV_KEYS = (
    "KOPIA_HOST",
    "KOPIA_PORT",
    "KOPIA_USER",
    "KOPIA_SERVER_PASSWORD",
    "KOPIA_REPOSITORY_PASSWORD",
    "KOPIA_REPOSITORY",
    "KOPIA_CONFIG_PATH",
    "KOPIA_SERVER_URL",
    "KOPIA_TIMEOUT_CREATE_S",
    "KOPIA_TIMEOUT_RESTORE_S",
    "KOPIA_TIMEOUT_DELETE_S",
    "KOPIA_TIMEOUT_RETENTION_S",
    "KOPIA_LOCK_TIMEOUT_S",
)


def _make_settings(monkeypatch, **env):
    for key in _KOPIA_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    return Settings(_env_file=None)


def test_defaults_when_env_absent(monkeypatch):
    settings = _make_settings(monkeypatch)
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.host == "kopia"
    assert config.port == 51515
    assert config.user == "admin"
    assert config.server_password == ""
    assert config.repository_password == ""
    assert config.repository is None
    assert config.dry_run is False
    assert config.is_configured is False
    assert config.missing_config_reason() == "KOPIA_REPOSITORY_PASSWORD is not set"
    assert config.timeouts == KopiaTimeouts(
        create_s=1800,
        restore_s=1800,
        delete_s=300,
        retention_s=300,
        lock_timeout_s=5,
    )


def test_host_port_explicit_win_over_server_url(monkeypatch):
    settings = _make_settings(
        monkeypatch,
        KOPIA_HOST="explicit-host",
        KOPIA_PORT="6000",
        KOPIA_SERVER_URL="http://url-host:7000",
        KOPIA_REPOSITORY_PASSWORD="secret",
    )
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.host == "explicit-host"
    assert config.port == 6000
    assert config.server_url == "http://explicit-host:6000"


def test_server_url_fallback_for_host_and_port(monkeypatch):
    settings = _make_settings(
        monkeypatch,
        KOPIA_SERVER_URL="http://kopia-internal:51599",
    )
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.host == "kopia-internal"
    assert config.port == 51599


def test_server_url_without_scheme_and_port(monkeypatch):
    settings = _make_settings(monkeypatch, KOPIA_SERVER_URL="kopia-legacy")
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.host == "kopia-legacy"
    assert config.port == 51515


def test_user_server_password_fallback_and_repository_password(monkeypatch):
    settings = _make_settings(
        monkeypatch,
        KOPIA_USER="backup-user",
        KOPIA_REPOSITORY_PASSWORD="repo-secret",
        KOPIA_REPOSITORY="fs:/var/lib/kopia",
    )
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.user == "backup-user"
    assert config.repository_password == "repo-secret"
    assert config.server_password == "repo-secret"
    assert config.repository == "fs:/var/lib/kopia"
    assert config.is_configured is True

    explicit = _make_settings(
        monkeypatch,
        KOPIA_REPOSITORY_PASSWORD="repo-secret",
        KOPIA_SERVER_PASSWORD="server-secret",
    )
    explicit_config = KopiaConnectionConfig.from_settings(explicit)
    assert explicit_config.server_password == "server-secret"


def test_explicit_server_password_wins_over_repository_password(monkeypatch):
    settings = _make_settings(
        monkeypatch,
        KOPIA_REPOSITORY_PASSWORD="repo-secret",
        KOPIA_SERVER_PASSWORD="server-secret",
    )
    config = KopiaConnectionConfig.from_settings(settings)
    assert config.server_password == "server-secret"
    assert config.repository_password == "repo-secret"


def test_empty_repository_normalized_to_none(monkeypatch):
    settings = _make_settings(monkeypatch, KOPIA_REPOSITORY="")
    config = KopiaConnectionConfig.from_settings(settings)
    assert config.repository is None
    assert "KOPIA_REPOSITORY" not in build_kopia_env(config)


def test_config_path_from_settings_and_env_builder(monkeypatch, tmp_path):
    client_config = tmp_path / "client.config"
    settings = _make_settings(
        monkeypatch,
        KOPIA_CONFIG_PATH=str(client_config),
        KOPIA_REPOSITORY_PASSWORD="secret",
    )
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.config_path == client_config
    env = build_kopia_env(config)
    assert env["KOPIA_CONFIG_PATH"] == str(client_config)
    assert env["KOPIA_PASSWORD"] == "secret"

    default_config = KopiaConnectionConfig.from_settings(_make_settings(monkeypatch))
    assert default_config.config_path is None
    assert "KOPIA_CONFIG_PATH" not in build_kopia_env(default_config)


def test_timeouts_from_settings(monkeypatch):
    settings = _make_settings(
        monkeypatch,
        KOPIA_TIMEOUT_CREATE_S="120",
        KOPIA_TIMEOUT_RESTORE_S="240",
        KOPIA_TIMEOUT_DELETE_S="30",
        KOPIA_TIMEOUT_RETENTION_S="45",
        KOPIA_LOCK_TIMEOUT_S="2.5",
    )
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.timeouts.create_s == 120
    assert config.timeouts.restore_s == 240
    assert config.timeouts.delete_s == 30
    assert config.timeouts.retention_s == 45
    assert config.timeouts.lock_timeout_s == 2.5


def test_dry_run_allows_empty_password(monkeypatch):
    settings = _make_settings(monkeypatch)
    config = KopiaConnectionConfig.from_settings(settings, dry_run=True)

    assert config.dry_run is True
    assert config.repository_password == ""
    assert config.is_configured is True
    assert config.missing_config_reason() is None


def test_scripts_root_points_to_existing_scripts(monkeypatch):
    settings = _make_settings(monkeypatch)
    config = KopiaConnectionConfig.from_settings(settings)

    assert config.scripts_root.is_dir()
    assert (config.scripts_root / "kopia_backup.sh").is_file()
    assert (config.scripts_root / "kopia_restore.sh").is_file()


def test_config_is_frozen():
    config = KopiaConnectionConfig()
    with pytest.raises(FrozenInstanceError):
        config.host = "mutated"  # type: ignore[misc]


def test_repr_hides_passwords():
    """Пароли не печатаются в ``repr`` (утечка в логи/трейсбэки)."""
    config = KopiaConnectionConfig(
        server_password="server-secret-value",
        repository_password="repo-secret-value",
    )

    rendered = repr(config)

    assert "server-secret-value" not in rendered
    assert "repo-secret-value" not in rendered
    assert "server_password" not in rendered
    assert "repository_password" not in rendered
    assert "host='kopia'" in rendered


def test_invalid_port_rejected():
    with pytest.raises(ValueError):
        KopiaConnectionConfig(port=0)


def test_from_settings_accepts_plain_namespace():
    settings = SimpleNamespace(
        KOPIA_SERVER_URL="http://ns-host:51516",
        KOPIA_REPOSITORY_PASSWORD="pass",
        SERVICES_PATH="/services",
    )
    config = KopiaConnectionConfig.from_settings(settings, scripts_root="/scripts")
    assert config.host == "ns-host"
    assert config.port == 51516
    assert config.services_root == Path("/services")
    assert config.core_root == Path("/_core")
    assert config.scripts_root == Path("/scripts")


# ──────────────────────────────────────────────
# AST: отсутствие чтения os.environ для Kopia вне config
# ──────────────────────────────────────────────


def _master_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _python_files():
    root = _master_root() / "app" / "services"
    files = list((root / "kopia").glob("*.py"))
    files.append(root / "kopia_backup_manager.py")
    return files


def _kopia_env_scope_files():
    """Сервисы/модели, работающие с Kopia (env — только в connection.py/config.py)."""
    app_root = _master_root() / "app"
    services_root = app_root / "services"
    files = [
        path
        for path in (services_root / "kopia").glob("*.py")
        if path.name != "connection.py"
    ]
    files.extend(
        [
            services_root / "backup_models.py",
            services_root / "kopia_backup_manager.py",
            services_root / "config_catalog.py",
            services_root / "backup_scheduler.py",
            app_root / "application" / "backup_operations.py",
            app_root / "models" / "service.py",
            app_root / "models" / "backup.py",
        ]
    )
    return files


def test_no_kopia_os_environ_reads_outside_connection():
    """Kopia-модули не читают os.environ/OS env в обход KopiaConnectionConfig."""
    files = _kopia_env_scope_files()
    assert any(path.name == "backup_models.py" for path in files)
    violations: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(_master_root()).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute):
                    # os.getenv("KOPIA_...") / os.environ.get("KOPIA_...")
                    owner = func.value
                    is_os_env = (
                        isinstance(owner, ast.Attribute)
                        and owner.attr == "environ"
                        and isinstance(owner.value, ast.Name)
                        and owner.value.id == "os"
                    )
                    is_os_getenv = (
                        isinstance(owner, ast.Name)
                        and owner.id == "os"
                        and func.attr == "getenv"
                    )
                    if is_os_env and node.args:
                        key = node.args[0]
                        if isinstance(key, ast.Constant) and str(key.value).startswith("KOPIA_"):
                            violations.append(f"{rel}: os.environ.{func.attr}(KOPIA_*)")
                    if is_os_getenv:
                        violations.append(f"{rel}: os.getenv(...)")
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "environ"
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id == "os"
            ):
                violations.append(f"{rel}: os.environ[...]")
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "environ"
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            ):
                # Разрешено только runner.py (базовый env процесса без KOPIA_*).
                if path.name != "runner.py":
                    violations.append(f"{rel}: os.environ reference")
    assert violations == []
    # В runner.py os.environ используется только для копирования базового env.
    runner_source = (_master_root() / "app" / "services" / "kopia" / "runner.py").read_text(
        encoding="utf-8"
    )
    assert "os.environ.items()" in runner_source
    assert "os.environ.get" not in runner_source
    assert "os.getenv" not in runner_source


def test_subprocess_only_in_kopia_runner():
    """В Kopia-слое процесс создаёт только SubprocessRunner."""
    violations: list[str] = []
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                if name in {"create_subprocess_exec", "create_subprocess_shell"}:
                    if path.name != "runner.py":
                        violations.append(f"{path.name}: {name}")
    assert violations == []


def test_manager_and_gateway_have_no_unknown_manifest_fallback():
    root = _master_root() / "app" / "services"
    for name in ("kopia_backup_manager.py", "kopia/gateway.py"):
        source = (root / name).read_text(encoding="utf-8")
        assert '"unknown"' not in source
        assert "return \"unknown\"" not in source
    # Строгий парсер не подставляет "unknown".
    from app.services.kopia.gateway import parse_manifest_id

    assert parse_manifest_id("Created snapshot with manifest ID: k123") is None
    assert parse_manifest_id("unknown") is None
    assert parse_manifest_id("garbage\n") is None
    assert parse_manifest_id("log line\nkAbC123\n") == "kAbC123"
