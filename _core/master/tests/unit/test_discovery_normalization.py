"""T1.1: нормализация манифестов и effective visibility до Pydantic.

Покрывает H1/M2 (ADR-008):
- effective visibility из раскладки каталога до конструирования/валидации
  ServiceManifest (оба рассогласования YAML↔каталог);
- legacy-нормализация auto_subdomain только для записи без type;
- неизвестный type всегда warning+skip, манифест/сервис не теряется;
- невалидная routing-запись отбрасывается с диагностикой/кодом, остальные
  маршруты и сервис сохраняются.
"""
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.services.discovery import ServiceDiscovery


def _write_service(services_root: Path, layout: str, name: str, yaml_text: str) -> Path:
    service_dir = services_root / layout / name
    service_dir.mkdir(parents=True, exist_ok=True)
    (service_dir / "service.yml").write_text(yaml_text, encoding="utf-8")
    return service_dir


def _messages(caplog):
    return [rec.message for rec in caplog.records]


def _scan(services_root: Path):
    """Создаёт ServiceDiscovery без watchdog и сканирует services_root."""
    with patch.object(ServiceDiscovery, "_setup_watcher"):
        discovery = ServiceDiscovery(str(services_root))
    return discovery


async def _scan_all(services_root: Path):
    discovery = _scan(services_root)
    with patch.object(
        ServiceDiscovery, "_get_docker_status", new_callable=AsyncMock
    ) as mock_status:
        mock_status.return_value = "unknown"
        return await discovery.scan_all()


INTERNAL_PUBLIC_PATH_YAML = """
name: bridge-svc
visibility: public
routing:
  - type: domain
    domain: internal.example.com
    internal_port: 3000
    container_name: internal-web
  - type: path
    domain: internal.example.com
    path: /bridge
    internal_port: 8080
    container_name: internal-bridge
"""

PUBLIC_INTERNAL_PATH_YAML = """
name: bridge-svc
visibility: internal
routing:
  - type: domain
    domain: public.example.com
    internal_port: 3000
    container_name: public-web
  - type: path
    domain: public.example.com
    path: /bridge
    internal_port: 8080
    container_name: public-bridge
"""


async def test_internal_layout_public_yaml_path_dropped(tmp_path, caplog):
    """Каталог internal + YAML public + path → effective internal → path
    отбрасывается с диагностикой, domain-маршрут и сервис сохраняются."""
    services_root = tmp_path / "services"
    _write_service(services_root, "internal", "bridge-svc", INTERNAL_PUBLIC_PATH_YAML)

    services = await _scan_all(services_root)

    assert set(services) == {"bridge-svc"}
    manifest = services["bridge-svc"]
    assert manifest.visibility == "internal"
    assert [r.type for r in manifest.routing] == ["domain"]
    messages = _messages(caplog)
    assert any(
        "manifest/visibility-dir" in msg
        and "public" in msg and "internal" in msg
        for msg in messages
    )
    assert any(
        "manifest/path-for-internal" in msg and "internal" in msg
        for msg in messages
    )


async def test_public_layout_internal_yaml_path_kept_with_mismatch(tmp_path, caplog):
    """Каталог public + YAML internal + path → effective public → path
    допустим, фиксируется mismatch-finding."""
    services_root = tmp_path / "services"
    _write_service(services_root, "public", "bridge-svc", PUBLIC_INTERNAL_PATH_YAML)

    services = await _scan_all(services_root)

    assert set(services) == {"bridge-svc"}
    manifest = services["bridge-svc"]
    assert manifest.visibility == "public"
    path_routes = [r for r in manifest.routing if r.type == "path"]
    assert len(path_routes) == 1
    assert path_routes[0].path == "/bridge"
    messages = _messages(caplog)
    assert any(
        "manifest/visibility-dir" in msg
        and "bridge-svc" in msg
        and "internal" in msg and "public" in msg
        for msg in messages
    )
    assert not any("manifest/path-for-internal" in msg for msg in messages)


async def test_core_layout_is_internal_equivalent_for_path(tmp_path, caplog):
    """_core-раскладка (layout=core) — internal-эквивалент: path запрещён,
    расхождения с YAML visibility: internal нет."""
    service_dir = tmp_path / "core-svc"
    service_dir.mkdir(parents=True)
    (service_dir / "service.yml").write_text(
        """
name: core-svc
visibility: internal
routing:
  - type: domain
    domain: core.example.com
    internal_port: 3000
    container_name: core-web
  - type: path
    domain: core.example.com
    path: /bridge
    internal_port: 8080
    container_name: core-bridge
""",
        encoding="utf-8",
    )
    with patch.object(ServiceDiscovery, "_setup_watcher"):
        discovery = ServiceDiscovery(str(tmp_path / "services"))
    with patch.object(
        ServiceDiscovery, "_get_docker_status", new_callable=AsyncMock
    ) as mock_status:
        mock_status.return_value = "unknown"
        manifest = await discovery._load_service(service_dir, "core")

    assert manifest is not None
    assert manifest.visibility == "core"
    assert [r.type for r in manifest.routing] == ["domain"]
    messages = _messages(caplog)
    assert any("manifest/path-for-internal" in msg for msg in messages)
    assert not any("manifest/visibility-dir" in msg for msg in messages)


async def test_unknown_type_with_legacy_flag_does_not_drop_service(tmp_path, caplog):
    """M2: type: future + auto_subdomain: true не роняет манифест/сервис."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "future-svc",
        """
name: future-svc
visibility: public
routing:
  - type: domain
    domain: future.example.com
    internal_port: 3000
    container_name: future-web
  - type: future
    auto_subdomain: true
    base_domain: apps.urfu.online
""",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"future-svc"}
    manifest = services["future-svc"]
    assert [r.type for r in manifest.routing] == ["domain"]
    messages = _messages(caplog)
    assert any(
        "manifest/unknown-route-type" in msg
        and "future" in msg
        and "future-svc" in msg
        for msg in messages
    )


async def test_invalid_path_record_dropped_without_losing_service(tmp_path, caplog):
    """Невалидная path-запись отбрасывается с кодом; сервис и domain живы."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "bad-path-svc",
        """
name: bad-path-svc
visibility: public
routing:
  - type: domain
    domain: bad-path.example.com
    internal_port: 3000
    container_name: bad-path-web
  - type: path
    domain: bad-path.example.com
    path: /bridge/
    internal_port: 8080
    container_name: bad-path-bridge
""",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"bad-path-svc"}
    manifest = services["bad-path-svc"]
    assert [r.type for r in manifest.routing] == ["domain"]
    assert any(
        "manifest/routing-entry" in msg and "начинаться с /" in msg
        for msg in _messages(caplog)
    )


async def test_file_legacy_normalization_and_explicit_type_rules(tmp_path, caplog):
    """Legacy-нормализация из YAML: без type → canonical auto_subdomain;
    auto_subdomain: false → skip; явный type игнорирует legacy-флаги."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "legacy-svc",
        """
name: legacy-svc
visibility: public
routing:
  - auto_subdomain: true
    auto_subdomain_base: legacy.example.com
    container_name: legacy-auto
  - auto_subdomain: false
    base_domain: ignored.example.com
  - type: domain
    domain: explicit.example.com
    internal_port: 3000
    container_name: explicit-web
    auto_subdomain: true
    auto_subdomain_base: should-be-ignored.example.com
  - type: auto_subdomain
    auto_subdomain_base: alias.example.com
    container_name: alias-auto
""",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"legacy-svc"}
    manifest = services["legacy-svc"]
    assert [r.type for r in manifest.routing] == [
        "auto_subdomain", "domain", "auto_subdomain",
    ]
    legacy_auto, domain_route, alias_auto = manifest.routing
    assert legacy_auto.base_domain == "legacy.example.com"
    assert domain_route.domain == "explicit.example.com"
    assert domain_route.base_domain is None
    assert alias_auto.base_domain == "alias.example.com"

    messages = _messages(caplog)
    assert any("manifest/legacy-auto-subdomain-false" in msg for msg in messages)
    assert any("manifest/legacy-field-ignored" in msg for msg in messages)


async def test_non_dict_routing_entry_skipped_without_losing_service(tmp_path, caplog):
    """Non-dict routing-запись — warning + skip, сервис не теряется."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "mixed-svc",
        """
name: mixed-svc
visibility: public
routing:
  - type: domain
    domain: mixed.example.com
    internal_port: 3000
    container_name: mixed-web
  - just-a-string
""",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"mixed-svc"}
    manifest = services["mixed-svc"]
    assert [r.type for r in manifest.routing] == ["domain"]
    assert any(
        "manifest/routing-entry" in msg and "должна быть объектом" in msg
        for msg in _messages(caplog)
    )


async def test_invalid_name_rejected_by_regex(tmp_path, caplog):
    """B3: невалидное name — манифест не публикуется (issue invalid-name)."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "bad-name",
        "name: Bad/Name..x\nvisibility: public\nrouting: none\n",
    )

    services = await _scan_all(services_root)

    assert services == {}
    messages = _messages(caplog)
    assert any("manifest/invalid-name" in msg for msg in messages)


async def test_missing_visibility_rejected(tmp_path, caplog):
    """B3: visibility обязательна в service.yml (issue invalid-visibility)."""
    services_root = tmp_path / "services"
    _write_service(services_root, "public", "no-vis", "name: no-vis\nrouting: none\n")

    services = await _scan_all(services_root)

    assert services == {}
    assert any("manifest/invalid-visibility" in msg for msg in _messages(caplog))


async def test_name_catalog_mismatch_logged(tmp_path, caplog):
    """B3: name != имени каталога — diagnostic manifest/name-mismatch."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "catalog-name",
        "name: other-name\nvisibility: public\nrouting: none\n",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"other-name"}
    assert any(
        "manifest/name-mismatch" in msg
        and "other-name" in msg
        and "catalog-name" in msg
        for msg in _messages(caplog)
    )


async def test_sibling_core_root_discovers_core_service(tmp_path):
    """B4: core_root = services.parent/_core (sibling services/), не parent.parent."""
    services_root = tmp_path / "services"
    (services_root / "public").mkdir(parents=True)
    core_dir = tmp_path / "_core" / "core-svc"
    core_dir.mkdir(parents=True)
    (core_dir / "service.yml").write_text(
        "name: core-svc\nvisibility: internal\nrouting: none\n",
        encoding="utf-8",
    )

    services = await _scan_all(services_root)

    assert set(services) == {"core-svc"}
    manifest = services["core-svc"]
    assert manifest.visibility == "core"
    assert manifest.path == core_dir


async def test_health_endpoint_and_container_name_diagnostics(tmp_path, caplog):
    """B3: Master валидирует container_name (non-port) и health.endpoint."""
    services_root = tmp_path / "services"
    _write_service(
        services_root,
        "public",
        "diag-svc",
        """
name: diag-svc
visibility: public
routing:
  - type: subfolder
    base_domain: apps.example.com
    path: /diag-svc
health:
  endpoint: health
""",
    )

    services = await _scan_all(services_root)

    manifest = services["diag-svc"]
    assert len(manifest.routing) == 1
    messages = _messages(caplog)
    assert any("manifest/routing-entry" in msg and "container_name" in msg for msg in messages)
    assert any("manifest/health-endpoint" in msg for msg in messages)
