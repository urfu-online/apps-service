"""Регрессии v1 (§11.6.3) на прод-срезе 2026-10-06 (Прил. F) — задача T12.

CLI-subprocess-тесты: реальный ``platform2`` запускается отдельным процессом
в tmp-проекте из фикстур (``build_prod_project``), Docker подменяется фейком
из ``tests/fixtures/prod-2026-10-06/bin`` через ``PATH`` (``prod_env``).

Покрываются 6 регрессий §11.6.3:

1. ``status`` без аргумента — непустой обзор всех сервисов (F.3¹);
2. URL-мусор caddy отсутствует, чужие URL не утекают (F.3²);
3. urfu-forms не «stopped» при живых контейнерах (F.3³);
4. imap-proxy без ``http://localhost:8000`` — «(порт-сервис, HTTP-роутинга нет)» (F.3⁴);
5. память/логи — по каждому контейнеру сервиса, не только первому (F.3⁵);
6. нет колонок вида ``Available: ?`` без данных (F.3⁶).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from apps_platform.sources.filesystem import NO_HTTP_LABEL
from tests.fixtures.support import build_prod_project, make_ops_project, prod_env, run_platform2

#: Корень пакета этой рабочей копии — ``PYTHONPATH`` subprocess-прогонов.
PKG_ROOT: Path = Path(__file__).resolve().parent.parent


def _run(root: Path, *args: str, overrides: Mapping[str, str | None] | None = None) -> CompletedProcess:
    """``platform2 <args>`` в tmp-проекте прод-среза с фейковым docker в PATH."""
    env_overrides: dict[str, str | None] = {"PYTHONPATH": str(PKG_ROOT)}
    env_overrides.update(overrides or {})
    return run_platform2(args, cwd=root, env=prod_env(root, env_overrides))


@pytest.fixture
def prod(tmp_path: Path) -> Path:
    """tmp-проект по инвентарю Прил. F (manifests + caddy conf.d)."""
    return build_prod_project(tmp_path)


def _status_json(root: Path) -> dict:
    result = _run(root, "status", "--json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# --- 1: status без аргумента — непустой обзор (F.3¹) -------------------------------------------


def test_status_without_argument_lists_all_services(prod: Path) -> None:
    data = _status_json(prod)
    assert data["schema_version"] == 1
    assert data["scope"] == "all"
    services = {row["service"] for row in data["sections"]["services"]["data"]}
    assert {"caddy", "master", "support", "urfu-forms", "course-archive-explorer", "imap-proxy"} <= services
    assert data["summary"]["services_total"] >= 8
    # Текстовая шапка непустая и содержит формулу «N из M».
    text = _run(prod, "status")
    assert "из" in text.stdout and "сервис" in text.stdout


# --- 2: URL-мусор caddy отсутствует (F.3²) ----------------------------------------------------


def test_no_caddy_url_junk_leaks(prod: Path) -> None:
    catalog = json.loads(_run(prod, "service", "list", "--json").stdout)
    urls = [entry["url"] for entry in catalog["services"] if entry["url"]]
    for junk in ("tls", "@sentry", "openedu.urfu.ru", "localhost"):
        assert all(junk not in url for url in urls), f"утечка URL-мусора: {junk!r} в {urls}"
    text = _run(prod, "service", "list").stdout + _run(prod, "status").stdout
    assert "https://tls" not in text
    assert "@sentry" not in text


# --- 3: urfu-forms не «stopped» при живых контейнерах (F.3³) ----------------------------------


def test_urfu_forms_running_not_stopped(prod: Path) -> None:
    rows = {row["service"]: row for row in _status_json(prod)["sections"]["services"]["data"]}
    assert rows["urfu-forms"]["state"] in {"running", "degraded"}
    assert rows["urfu-forms"]["state"] != "exited"
    assert rows["urfu-forms"]["containers"], "контейнеры urfu-forms сопоставлены"


# --- 4: imap-proxy — порт-сервис без URL (F.3⁴) -----------------------------------------------


def test_imap_proxy_has_no_url(prod: Path) -> None:
    catalog = json.loads(_run(prod, "service", "list", "--json").stdout)
    entry = next(item for item in catalog["services"] if item["name"] == "imap-proxy")
    assert entry["routing"] == "none"
    assert entry["url"] is None
    text = _run(prod, "service", "list").stdout
    assert "localhost:8000" not in text
    assert NO_HTTP_LABEL in text


# --- 5: память/логи по каждому контейнеру сервиса (F.3⁵) --------------------------------------


def test_resources_per_container_not_only_first(prod: Path) -> None:
    data = json.loads(_run(prod, "status", "--sections", "resources", "--json").stdout)
    resources = data["sections"]["resources"]["data"]
    support_rows = [row for row in resources if row["service"] == "support"]
    assert len(support_rows) == 6, "support: строка на каждый из 6 контейнеров"
    assert all(row.get("mem_usage") for row in support_rows), "память заполнена у всех контейнеров"
    # Не только первый: наборы контейнеров с памятью различаются.
    assert len({row["container"] for row in support_rows}) == 6


# --- 6: нет колонок «Available: ?» (F.3⁶) -----------------------------------------------------


@pytest.mark.parametrize("args", [("status",), ("service", "list"), ("info",)])
def test_no_available_question_marker(prod: Path, args: Sequence[str]) -> None:
    result = _run(prod, *args)
    assert result.returncode == 0, result.stderr
    assert "Available: ?" not in result.stdout
    assert "Available:?" not in result.stdout


# --- JSON-схемы §7 tech spec (schema_version 1, корень-объект) ---------------------------------


class TestJsonSchemas:
    """JSON-контур всех трёх команд P2 (§7 tech spec P2): корень-объект, схема, partial."""

    def test_service_list_schema(self, prod: Path) -> None:
        payload = json.loads(_run(prod, "service", "list", "--json").stdout)
        assert isinstance(payload, dict)
        assert payload["schema_version"] == 1
        assert payload["source"] == "filesystem"
        assert isinstance(payload["services"], list)
        known = {"name", "visibility", "routing", "url", "path", "routes"}
        for entry in payload["services"]:
            assert {"name", "visibility", "url", "path", "routes"} <= set(entry)
            assert set(entry) <= known  # неизвестных полей нет
            if "routing" in entry:  # «routing забыт» → поля нет (§5.8)
                assert entry["routing"] in {"domain", "subfolder", "port", "path", "none"}

    def test_service_list_domain_with_path_schema(self, tmp_path: Path) -> None:
        """``domain + path``: JSON содержит routing-запись ``path`` и её поля."""
        root = make_ops_project(tmp_path / "proj")
        (root / "services" / "public" / "demo" / "service.yml").write_text(
            "name: demo\n"
            "visibility: public\n"
            "routing:\n"
            "  - type: domain\n"
            "    domain: help.example.test\n"
            "    internal_port: 3000\n"
            "    container_name: demo-web\n"
            "  - type: path\n"
            "    domain: help.example.test\n"
            "    path: /bridges/vk\n"
            "    internal_port: 8080\n"
            "    container_name: demo-vk\n",
            encoding="utf-8",
        )
        result = _run(root, "service", "list", "--json")
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        entry = next(item for item in payload["services"] if item["name"] == "demo")
        assert entry["routing"] == "domain"
        assert entry["url"] == "https://help.example.test"
        routes = entry["routes"]
        by_type = {route["type"]: route for route in routes}
        assert set(by_type) == {"domain", "path"}
        assert by_type["domain"] == {
            "type": "domain",
            "domain": "help.example.test",
            "internal_port": 3000,
            "container_name": "demo-web",
        }
        assert by_type["path"] == {
            "type": "path",
            "domain": "help.example.test",
            "path": "/bridges/vk",
            "internal_port": 8080,
            "container_name": "demo-vk",
        }
        known_route_keys = {
            "type",
            "domain",
            "base_domain",
            "path",
            "port",
            "internal_port",
            "container_name",
            "strip_prefix",
            "auto_subdomain",
        }
        for route in routes:
            assert {"type"} <= set(route)
            assert set(route) <= known_route_keys  # неизвестных полей нет

    def test_status_schema(self, prod: Path) -> None:
        payload = _status_json(prod)
        assert set(payload) >= {"schema_version", "scope", "complete", "sources", "elapsed_s", "sections", "summary"}
        assert set(payload["summary"]) >= {"services_total", "services_running", "attention", "problems"}
        assert isinstance(payload["complete"], bool)

    def test_status_partial_schema(self, prod: Path) -> None:
        payload = json.loads(_run(prod, "status", "--sections", "backups", "--json").stdout)
        assert payload["complete"] is False
        assert "backups" in payload["sections"]
        assert "state" in payload["sections"]["backups"]

    def test_info_schema(self, prod: Path) -> None:
        payload = json.loads(_run(prod, "info", "--json").stdout)
        assert isinstance(payload, dict)
        assert payload["schema_version"] == 1
        assert set(payload) >= {
            "schema_version",
            "cli_version",
            "project_root",
            "project_root_source",
            "paths",
            "dependencies",
            "environment",
        }
        for dep in payload["dependencies"]:
            assert {"name", "available"} <= set(dep)
