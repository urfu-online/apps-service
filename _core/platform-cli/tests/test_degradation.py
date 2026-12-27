"""Матрица деградации §11.2 для команд P2 (T12).

Каждая команда P2 × источник (ФС / Docker / Caddy / Master): «источник
падает → поведение секции/exit». Отказ опционального источника — это
``Observation`` с причиной и ``partial``/``unavailable``, а не отказ команды
(§11.2 tech spec P2). Обязательный источник — ФС: его отказ даёт ``exit 3``
(``config_not_found``); ``info`` — всегда ``exit 0`` (отчёт).

Docker-отказ имитируется фейком (``FAKE_DOCKER_FAIL``); Caddy — удалением
``conf.d``; Master недоступен по фикстуре (``master_url`` недостижим).

Отказ **обязательного** источника (ФС → ``config_not_found``, exit 3) проверяется
на уровне use case (``FakeDiscovery`` бросает): ``status`` — tests/test_status.py
(``test_filesystem_failure_is_config_not_found_exit_3``), ``service list`` —
tests/test_catalog.py (``test_missing_config_raises_config_not_found``); ``info``
там же — всегда exit 0. Subprocess здесь закрывает опциональные источники и
поведение ``--strict``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from tests.fixtures.support import build_prod_project, prod_env, run_platform2

PKG_ROOT: Path = Path(__file__).resolve().parent.parent


def _run(root: Path, *args: str, overrides: Mapping[str, str | None] | None = None) -> CompletedProcess:
    env_overrides: dict[str, str | None] = {"PYTHONPATH": str(PKG_ROOT)}
    env_overrides.update(overrides or {})
    return run_platform2(args, cwd=root, env=prod_env(root, env_overrides))


@pytest.fixture
def prod(tmp_path: Path) -> Path:
    return build_prod_project(tmp_path)


# --- Docker (опциональный) --------------------------------------------------------------------


def test_status_docker_unavailable_partial_exit0(prod: Path) -> None:
    result = _run(prod, "status", "--json", overrides={"FAKE_DOCKER_FAIL": "1"})
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["complete"] is False
    # Причина отказа docker — в provenance хотя бы одной секции (§11.2).
    observations = [obs for section in data["sections"].values() for obs in section.get("observations", [])]
    assert any(obs.get("source") == "docker" for obs in observations)
    assert any(obs.get("note") for obs in observations)


def test_status_docker_unavailable_strict_exit3(prod: Path) -> None:
    result = _run(prod, "status", "--strict", overrides={"FAKE_DOCKER_FAIL": "1"})
    assert result.returncode == 3


def test_info_docker_unavailable_exit0(prod: Path) -> None:
    result = _run(prod, "info", "--json", overrides={"FAKE_DOCKER_FAIL": "1"})
    assert result.returncode == 0
    data = json.loads(result.stdout)
    docker = next(dep for dep in data["dependencies"] if dep["name"] == "docker")
    assert docker["available"] is False
    assert docker.get("note")


# --- Caddy (опциональный) ---------------------------------------------------------------------


def test_status_caddy_missing_partial_exit0(prod: Path) -> None:
    shutil.rmtree(prod / "_core" / "caddy" / "conf.d")
    result = _run(prod, "status", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["complete"] is False
    observations = [obs for section in data["sections"].values() for obs in section.get("observations", [])]
    caddy_obs = [obs for obs in observations if obs.get("source") == "caddy"]
    assert caddy_obs and any("conf.d" in (obs.get("note") or "") for obs in caddy_obs)
    assert data["sections"]["problems"]["state"] == "partial"


def test_status_caddy_empty_conf_d_is_complete(prod: Path) -> None:
    """H8/X13: существующий пустой conf.d → ``empty`` (complete + note «маршрутов нет»)."""
    conf_d = prod / "_core" / "caddy" / "conf.d"
    for caddy_file in conf_d.glob("*.caddy"):
        caddy_file.unlink()
    result = _run(prod, "status", "--sections", "problems", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    problems = data["sections"]["problems"]
    assert problems["state"] == "complete"
    assert data["complete"] is True
    caddy_obs = [obs for obs in problems.get("observations", []) if obs.get("source") == "caddy"]
    assert caddy_obs and any(obs.get("note") == "маршрутов нет" for obs in caddy_obs)


def test_status_caddy_unreadable_file_is_partial(prod: Path) -> None:
    """H8: нечитаемый отдельный файл conf.d при читаемом каталоге → ``partial``."""
    conf_d = prod / "_core" / "caddy" / "conf.d"
    (conf_d / "broken.caddy").write_bytes(b"\xff\xfe\x00")
    result = _run(prod, "status", "--sections", "problems", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    problems = data["sections"]["problems"]
    assert problems["state"] == "partial"
    assert data["complete"] is False
    caddy_obs = [obs for obs in problems.get("observations", []) if obs.get("source") == "caddy"]
    assert caddy_obs and any("broken.caddy" in (obs.get("note") or "") for obs in caddy_obs)


# --- Файловая система (обязательный источник, H8) ---------------------------------------------


def test_status_missing_services_root_is_config_not_found_exit3(prod: Path) -> None:
    """H8: отсутствие обязательного ``services_root`` → ``config_not_found`` / exit 3."""
    shutil.rmtree(prod / "services")
    result = _run(prod, "status", "--json")
    assert result.returncode == 3
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "config_not_found"


def test_service_list_missing_services_root_is_config_not_found_exit3(prod: Path) -> None:
    """H8: ``service list`` при отсутствующем ``services_root`` → exit 3, не пустой каталог."""
    shutil.rmtree(prod / "services")
    result = _run(prod, "service", "list", "--json")
    assert result.returncode == 3
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "config_not_found"


def test_info_missing_services_root_stays_exit0(prod: Path) -> None:
    """H8: ``info`` остаётся lenient (exit 0) при отсутствующем ``services_root``."""
    shutil.rmtree(prod / "services")
    result = _run(prod, "info", "--json")
    assert result.returncode == 0
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert "sources" not in payload  # info не выдаёт успешный пустой источник


# --- Master (опциональный) --------------------------------------------------------------------


def test_status_master_unavailable_backups_partial_exit0(prod: Path) -> None:
    result = _run(prod, "status", "--sections", "backups", "--json")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["complete"] is False
    backups = data["sections"].get("backups")
    assert backups is not None
    assert backups["state"] in {"partial", "unavailable"}
    assert any(obs.get("source") == "master" for obs in backups.get("observations", []))
