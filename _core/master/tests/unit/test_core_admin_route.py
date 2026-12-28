"""T4.2: core-раскладка platform-master (subfolder /admin) и guard internal_only.

Проверяет:
- шаблоны domain/subfolder/auto_subdomain/port рендерят ``import internal_only``
  для любой не-public visibility (``internal``/``core``) и не рендерят для
  ``public`` (единый fail-closed подход);
- discovery реальной раскладки ``_core/master/service.yml`` (name: master —
  имя совпадает с каталогом, без ``manifest/name-mismatch``) даёт subfolder
  ``/admin``, ``internal_port=8000`` и effective visibility ``core`` без
  диагностик несовместимости/legacy-retention;
- CaddyManager генерирует ``_subfolder_*.caddy`` с reverse_proxy на
  ``platform-master:8000`` и ``import internal_only``;
- production compose монтирует ``_core`` как ``/_core`` для discovery.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from app.services.caddy_manager import CaddyManager
from app.services.discovery import ServiceDiscovery, ServiceManifest

MASTER_DIR = Path(__file__).resolve().parents[2]
CORE_DIR = Path(__file__).resolve().parents[3]
PROD_TEMPLATES = CORE_DIR / "caddy" / "templates"
FIXTURE_TEMPLATES = MASTER_DIR / "test-fixtures" / "caddy" / "templates"
REAL_MASTER_MANIFEST = MASTER_DIR / "service.yml"


def _manager_with_templates(tmp_path: Path, templates_dir: Path) -> CaddyManager:
    config_dir = tmp_path / "caddy"
    (config_dir / "conf.d").mkdir(parents=True)
    shutil.copytree(templates_dir, config_dir / "templates", dirs_exist_ok=True)
    return CaddyManager(str(config_dir))


def _template_dirs() -> list[pytest.param]:
    return [
        pytest.param(PROD_TEMPLATES, id="prod"),
        pytest.param(FIXTURE_TEMPLATES, id="fixture"),
    ]


@pytest.mark.parametrize("templates_dir", _template_dirs())
@pytest.mark.parametrize(
    "visibility,expect_guard",
    [("internal", True), ("core", True), ("public", False)],
)
def test_domain_template_internal_only_by_visibility(
    tmp_path, templates_dir, visibility, expect_guard
):
    manager = _manager_with_templates(tmp_path, templates_dir)
    template = manager.jinja.get_template("domain.caddy.j2")
    service = ServiceManifest(
        name="svc",
        visibility=visibility,
        routing=[{
            "type": "domain",
            "domain": "svc.example.com",
            "internal_port": 8000,
            "container_name": "svc",
        }],
    )
    content = template.render(
        service=service,
        route=service.routing[0],
        domain="svc.example.com",
        path_routes=[],
        owner_service="svc",
        owner_visibility=visibility,
        generated_at="2026-12-27T00:00:00+00:00",
    )
    assert ("import internal_only" in content) is expect_guard
    assert "reverse_proxy http://svc:8000" in content


@pytest.mark.parametrize("templates_dir", _template_dirs())
@pytest.mark.parametrize(
    "visibility,expect_guard",
    [("internal", True), ("core", True), ("public", False)],
)
def test_subfolder_template_internal_only_by_visibility(
    tmp_path, templates_dir, visibility, expect_guard
):
    manager = _manager_with_templates(tmp_path, templates_dir)
    template = manager.jinja.get_template("subfolder.caddy.j2")
    service = ServiceManifest(
        name="platform-master",
        visibility=visibility,
        routing=[{
            "type": "subfolder",
            "base_domain": "apps.example.com",
            "path": "/admin",
            "internal_port": 8000,
            "container_name": "platform-master",
        }],
    )
    content = template.render(
        base_domain="apps.example.com",
        services=[(service, service.routing[0])],
        generated_at="2026-12-27T00:00:00+00:00",
    )
    assert ("import internal_only" in content) is expect_guard
    assert "reverse_proxy http://platform-master:8000" in content
    # Точный путь /admin матчится (иначе /admin без слэша → Caddy fallback 404)
    # и strip_prefix снимает префикс до бэкенда (регрессия стенда yoga, HIGH-1).
    assert "path /admin\n" in content
    assert "path /admin/*" in content
    assert "uri @strip_path strip_prefix /admin" in content
    assert "header_up X-Forwarded-Prefix /admin" in content


@pytest.mark.parametrize("templates_dir", _template_dirs())
@pytest.mark.parametrize(
    "strip_prefix,expect_strip",
    [(True, True), (False, False)],
)
def test_subfolder_template_strip_prefix_toggle(
    tmp_path, templates_dir, strip_prefix, expect_strip
):
    """strip_prefix: false — ни matcher @strip_path, ни uri strip_prefix."""
    manager = _manager_with_templates(tmp_path, templates_dir)
    template = manager.jinja.get_template("subfolder.caddy.j2")
    service = ServiceManifest(
        name="svc",
        visibility="public",
        routing=[{
            "type": "subfolder",
            "base_domain": "apps.example.com",
            "path": "/svc",
            "internal_port": 8080,
            "container_name": "svc",
            "strip_prefix": strip_prefix,
        }],
    )
    content = template.render(
        base_domain="apps.example.com",
        services=[(service, service.routing[0])],
        generated_at="2026-12-27T00:00:00+00:00",
    )
    assert ("uri @strip_path strip_prefix /svc" in content) is expect_strip
    assert ("@strip_path {" in content) is expect_strip
    assert ("header_up X-Forwarded-Prefix /svc" in content) is expect_strip
    # Матчер исключает уже переписанные assets-пути (order-independent strip)
    if expect_strip:
        assert "not path /svc/svc-assets/*" in content


@pytest.mark.parametrize(
    "visibility,expect_guard",
    [("internal", True), ("core", True), ("public", False)],
)
def test_auto_subdomain_template_internal_only_by_visibility(
    tmp_path, visibility, expect_guard
):
    manager = _manager_with_templates(tmp_path, PROD_TEMPLATES)
    template = manager.jinja.get_template("auto_subdomain.caddy.j2")
    service = ServiceManifest(
        name="svc",
        visibility=visibility,
        routing=[{
            "type": "auto_subdomain",
            "base_domain": "apps.example.com",
            "internal_port": 8000,
            "container_name": "svc",
        }],
    )
    content = template.render(
        service=service,
        route=service.routing[0],
        base_domain="apps.example.com",
        domain="svc.apps.example.com",
        generated_at="2026-12-27T00:00:00+00:00",
    )
    assert ("import internal_only" in content) is expect_guard
    assert "reverse_proxy http://svc:8000" in content


@pytest.mark.parametrize("templates_dir", _template_dirs())
@pytest.mark.parametrize(
    "visibility,expect_guard",
    [("internal", True), ("core", True), ("public", False)],
)
def test_port_template_internal_only_by_visibility(
    tmp_path, templates_dir, visibility, expect_guard
):
    manager = _manager_with_templates(tmp_path, templates_dir)
    template = manager.jinja.get_template("port.caddy.j2")
    service = ServiceManifest(
        name="svc",
        visibility=visibility,
        routing=[{
            "type": "port",
            "port": 9100,
            "internal_port": 8000,
            "container_name": "svc",
        }],
    )
    content = template.render(
        service=service,
        route=service.routing[0],
        generated_at="2026-12-27T00:00:00+00:00",
    )
    assert ("import internal_only" in content) is expect_guard
    assert "reverse_proxy http://svc:8000" in content


def test_production_compose_mounts_core_root_for_discovery():
    data = yaml.safe_load((MASTER_DIR / "docker-compose.yml").read_text(encoding="utf-8"))
    volumes = data["services"]["master"]["volumes"]
    assert "../../_core:/_core:ro" in volumes
    assert "../../_core/caddy:/caddy" in volumes
    assert "../../_core/backup/scripts:/app/_core/backup/scripts:ro" in volumes


async def test_real_master_core_layout_discovers_admin_and_renders_caddy(
    tmp_path, monkeypatch, caplog
):
    services_root = tmp_path / "services"
    (services_root / "public").mkdir(parents=True)
    (services_root / "internal").mkdir(parents=True)
    core_dir = tmp_path / "_core" / "master"
    core_dir.mkdir(parents=True)
    shutil.copy(REAL_MASTER_MANIFEST, core_dir / "service.yml")
    monkeypatch.setenv("PLATFORM_DOMAIN", "apps.example.test")

    with patch.object(ServiceDiscovery, "_setup_watcher"):
        discovery = ServiceDiscovery(str(services_root))
    with patch.object(
        ServiceDiscovery, "_get_docker_status", new_callable=AsyncMock
    ) as mock_status:
        mock_status.return_value = "unknown"
        services = await discovery.scan_all()

    assert set(services) == {"master"}
    manifest = services["master"]
    assert manifest.name == "master"
    assert manifest.visibility == "core"
    assert len(manifest.routing) == 1
    route = manifest.routing[0]
    assert route.type == "subfolder"
    assert route.base_domain == "${PLATFORM_DOMAIN:-localhost}"
    assert route.path == "/admin"
    assert route.internal_port == 8000
    assert route.container_name == "platform-master"
    assert route.strip_prefix is True
    assert manifest.backup.enabled is True
    assert manifest.backup.retention_days == 7

    messages = [rec.message for rec in caplog.records]
    assert not any("manifest/visibility-dir" in msg for msg in messages)
    # Реальная раскладка: name манифеста == имя каталога 'master' —
    # диагностика manifest/name-mismatch не допускается (находка yoga, п.3).
    assert not any("manifest/name-mismatch" in msg for msg in messages)
    assert not any(
        "retention" in msg and "deprecated" in msg for msg in messages
    )

    caddy = _manager_with_templates(tmp_path, PROD_TEMPLATES)
    with patch.object(CaddyManager, "reload_caddy", new_callable=AsyncMock):
        await caddy.regenerate_all(services)

    generated = caddy.conf_d / "_subfolder_apps_example_test.caddy"
    assert generated.exists()
    content = generated.read_text(encoding="utf-8")
    assert "apps.example.test {" in content
    assert "path /admin\n" in content
    assert "path /admin/*" in content
    assert "uri @strip_path strip_prefix /admin" in content
    assert "import internal_only" in content
    assert "reverse_proxy http://platform-master:8000" in content
    assert "header_up X-Forwarded-Prefix /admin" in content
    assert "platform-master:8001" not in content
