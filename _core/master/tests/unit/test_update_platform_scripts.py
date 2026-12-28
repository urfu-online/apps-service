"""Регрессии штатного ``update-platform.sh`` (приёмка стенда yoga, 2026-12-28).

Проверяем перенесённые со стенда исправления:
- обновление текущей ветки (или ``--branch NAME``), ``fetch``/``pull --ff-only``
  без hardcoded ``origin main``; ошибка pull останавливает обновление;
- локальные tracked-изменения уходят в ``git stash push -m``;
- после pull переустанавливается системный CLI (``/opt/pipx/bin/pipx`` с
  ``PIPX_HOME=/opt/pipx``/``PIPX_BIN_DIR=/usr/local/bin``, fallback
  ``install.sh --system``);
- проверка обновления: ``/healthz``, ``/readyz``, ``/admin``, ``platform2 info/status``;
- backup tar исключает root-данные ``data/redis`` и ``logs``;
- argv-парсер ``--branch``/``--help``/неизвестные аргументы.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

CORE_DIR = Path(__file__).resolve().parents[3]
REPO_ROOT = CORE_DIR.parent
UPDATE_PLATFORM = REPO_ROOT / "update-platform.sh"


@pytest.fixture(scope="module")
def script_text() -> str:
    return UPDATE_PLATFORM.read_text(encoding="utf-8")


def test_pull_uses_current_or_requested_branch_and_ff_only(script_text: str) -> None:
    assert "git rev-parse --abbrev-ref HEAD" in script_text
    assert 'git fetch origin "$target_branch"' in script_text
    assert 'git pull --ff-only origin "$target_branch"' in script_text
    assert "git fetch origin main" not in script_text
    assert "git pull origin main" not in script_text
    assert "git pull --ff-only origin $target_branch не удался" in script_text


def test_local_changes_stashed_with_message(script_text: str) -> None:
    assert "git status --porcelain --untracked-files=no" in script_text
    assert 'git stash push -m "update-platform $(date +%Y%m%d-%H%M%S)"' in script_text


def test_cli_is_reinstalled_after_pull(script_text: str) -> None:
    assert "update_cli()" in script_text
    assert "PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin" in script_text
    assert "/opt/pipx/bin/pipx" in script_text
    assert 'bash "$cli_dir/install.sh" --system' in script_text
    pull_at = script_text.index("    pull_latest_code\n")
    cli_call_at = script_text.index("    update_cli\n", pull_at)
    assert cli_call_at > pull_at


def test_verify_checks_health_ready_admin_and_cli(script_text: str) -> None:
    assert "wait_admin_route()" in script_text
    assert "http://127.0.0.1:8000/healthz" in script_text
    assert "http://127.0.0.1:8000/readyz" in script_text
    assert "https://localhost/admin/" in script_text
    assert "platform2 info" in script_text
    assert "platform2 status" in script_text
    assert "PLATFORM_SSL_VERIFY=false" in script_text


def test_backup_excludes_root_owned_redis_and_logs(script_text: str) -> None:
    assert "--exclude='*/data/redis'" in script_text
    assert "--exclude='*/logs'" in script_text


@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        (["--help"], 0),
        (["-h"], 0),
        (["--branch"], 2),
        (["--branch", "--help"], 2),
        (["--branch="], 2),
        (["--unknown"], 2),
    ],
)
def test_cli_argument_parser(args: list[str], expected_code: int) -> None:
    """Парсер аргументов отрабатывает до main (без интерактивного prompt/побочных эффектов)."""
    result = subprocess.run(
        ["bash", str(UPDATE_PLATFORM), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected_code, result.stderr
