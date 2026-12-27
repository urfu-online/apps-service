"""Тесты генерации Caddy-конфигов для path-маршрутов (type: path).

T2: path-маршруты рендерятся как `handle <path>/*` внутри site-блока
domain-маршрута того же домена, до fallback reverse_proxy.
Проверки структурные (по содержимому сгенерированных файлов).
"""
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services.caddy_manager import CaddyManager, OwnedPathRoute
from app.services.discovery import RoutingConfigModel, ServiceManifest

# Реальные шаблоны из _core/caddy/templates (production), фикстуры — fallback
PROD_TEMPLATES = Path(__file__).parents[3] / "caddy" / "templates"
FIXTURE_TEMPLATES = Path(__file__).parents[2] / "test-fixtures" / "caddy" / "templates"


@pytest.fixture
def caddy_config_dir(tmp_path):
    """Каталог конфигов Caddy с шаблонами (conf.d + templates)."""
    config_dir = tmp_path / "caddy"
    (config_dir / "conf.d").mkdir(parents=True)
    src = PROD_TEMPLATES if PROD_TEMPLATES.exists() else FIXTURE_TEMPLATES
    shutil.copytree(src, config_dir / "templates", dirs_exist_ok=True)
    return config_dir


class _MockCaddyResponse:
    """Async-контекст ответа Caddy Admin API /load."""

    status = 200

    async def text(self):
        return '{"result":"ok"}'

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _MockCaddySession:
    """Async-контекст aiohttp.ClientSession без unawaited coroutine.

    Запоминает вызовы ``post`` — тесты проверяют, что ``reload_caddy`` реально
    отправляет Caddyfile в Admin API (``POST /load``), а не только не падает.
    """

    def __init__(self):
        self.post_calls: list[tuple[str, dict]] = []

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return _MockCaddyResponse()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _mock_caddy_api(session: _MockCaddySession | None = None):
    """Патч aiohttp.ClientSession корректным async-контекстом (без RuntimeWarning)."""
    return patch(
        "aiohttp.ClientSession",
        return_value=session if session is not None else _MockCaddySession(),
    )


def _handle_block(content: str, path: str) -> str:
    """Вырезать handle-блок для path из сгенерированного конфига."""
    start = content.index(f"handle {path}/* {{")
    end = content.index("\n    }", start)
    return content[start:end]


def _support_manifest(with_bridges: bool = True) -> ServiceManifest:
    routing = [
        {"type": "domain", "domain": "help.openedu.urfu.ru", "internal_port": 3000,
         "container_name": "support-zammad-web"},
        {"type": "domain", "domain": "help.urfu.online", "internal_port": 3000,
         "container_name": "support-zammad-web"},
    ]
    if with_bridges:
        routing += [
            {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
             "internal_port": 8080, "container_name": "support-vk-bridge"},
            {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/telegram",
             "internal_port": 8080, "container_name": "support-telegram-bridge"},
        ]
    return ServiceManifest(name="support", visibility="public", routing=routing)


async def test_regenerate_all_reloads_caddy_via_admin_api(caddy_config_dir):
    """reload_caddy реально проверяется: regenerate_all шлёт Caddyfile в /load."""
    session = _MockCaddySession()
    with _mock_caddy_api(session):
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": _support_manifest()})

    assert len(session.post_calls) == 1
    url, kwargs = session.post_calls[0]
    assert url == f"{caddy.caddy_api_url}/load"
    assert kwargs["headers"] == {"Content-Type": "text/caddyfile"}
    assert "import /etc/caddy/conf.d/*.caddy" in kwargs["data"]


async def test_regenerate_all_awaits_patched_reload_caddy(caddy_config_dir):
    """reload_caddy патчится корректным AsyncMock и дожидается await."""
    with patch.object(
        CaddyManager, "reload_caddy", new_callable=AsyncMock
    ) as mock_reload:
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": _support_manifest()})

    mock_reload.assert_awaited_once()


async def test_path_routes_rendered_in_domain_site(caddy_config_dir):
    """Мосты рендерятся handle-блоками в site домена, до fallback (сценарий support)."""
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": _support_manifest()})

        content = (caddy.conf_d / "support_help_openedu_urfu_ru.caddy").read_text()
        assert "handle /bridges/vk/* {" in content
        assert "reverse_proxy http://support-vk-bridge:8080" in content
        assert "handle /bridges/telegram/* {" in content
        # public-владелец path-маршрута не получает internal guard
        vk_block = _handle_block(content, "/bridges/vk")
        assert "import internal_only" not in vk_block
        # handle-блоки идут ДО fallback reverse_proxy
        assert content.index("handle /bridges/vk/*") < content.index(
            "reverse_proxy http://support-zammad-web:3000"
        )
        # Домен без мостов — без handle-блоков
        other = (caddy.conf_d / "support_help_urfu_online.caddy").read_text()
        assert "handle " not in other


async def test_path_route_without_container_falls_back_to_host(caddy_config_dir):
    """Без container_name — fallback host.docker.internal (как у domain-маршрутов)."""
    manifest = ServiceManifest(
        name="svc",
        visibility="public",
        routing=[
            {"type": "domain", "domain": "svc.example.com", "internal_port": 3000,
             "container_name": "svc-web"},
            {"type": "path", "domain": "svc.example.com", "path": "/bridge",
             "internal_port": 8080},
        ],
    )
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"svc": manifest})

    content = (caddy.conf_d / "svc.caddy").read_text()
    assert "handle /bridge/* {" in content
    assert "reverse_proxy host.docker.internal:8080" in content


async def test_path_route_with_env_var_domain(caddy_config_dir, monkeypatch):
    """${VAR} в домене: domain- и path-маршрут разрешаются к одной группе,
    handle-блок попадает в сгенерированный конфиг (имя файла — по
    разрешённому домену). Адрес site рендерится из route.domain как есть —
    пре-существующее поведение, вне T2."""
    monkeypatch.setenv("BRIDGE_DOMAIN", "bridge.example.com")
    manifest = ServiceManifest(
        name="bridge-host",
        visibility="public",
        routing=[
            {"type": "domain", "domain": "${BRIDGE_DOMAIN}", "internal_port": 3000,
             "container_name": "bridge-host-web"},
            {"type": "path", "domain": "${BRIDGE_DOMAIN}", "path": "/bridges/vk",
             "internal_port": 8080, "container_name": "support-vk-bridge"},
        ],
    )
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"bridge-host": manifest})

    # Один domain-маршрут → имя файла без доменного суффикса
    content = (caddy.conf_d / "bridge-host.caddy").read_text()
    assert "handle /bridges/vk/* {" in content
    assert "reverse_proxy http://support-vk-bridge:8080" in content


async def test_port_route_logging_import_inside_site_block(caddy_config_dir):
    """Регрессия (стенд, 2026-12): `import logging ... port` в
    port.caddy.j2 рендерился ВЫНЕ site-блока — Caddyfile-адаптер падал
    («parsed 'log' as a site address... directives must appear in a site
    block»), и весь конфиг Caddy откатывался: ни один port-маршрут не жил.
    Все import'ы должны идти ПОСЛЕ строки адреса site ``:{port} {``."""
    manifest = ServiceManifest(
        name="api",
        visibility="internal",
        routing=[{"type": "port", "port": 9100, "internal_port": 8000,
                  "container_name": "api"}],
    )
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"api": manifest})

    content = (caddy.conf_d / "api_port.caddy").read_text()
    assert ":9100 {" in content
    assert content.index(":9100 {") < content.index("import logging")
    assert content.index(":9100 {") < content.index("import internal_only")


async def test_stale_path_handles_removed_on_regeneration(caddy_config_dir):
    """Перегенерация без мостов убирает handle-блоки (живой прод-сценарий:
    ручные правки сгенерированных файлов не переживают рестарт master)."""
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": _support_manifest(with_bridges=True)})
        assert "handle /bridges/vk/*" in (
            caddy.conf_d / "support_help_openedu_urfu_ru.caddy"
        ).read_text()

        await caddy.regenerate_all({"support": _support_manifest(with_bridges=False)})
        content = (caddy.conf_d / "support_help_openedu_urfu_ru.caddy").read_text()
        assert "handle " not in content
        assert "reverse_proxy http://support-zammad-web:3000" in content


def test_owned_path_route_carries_owner_and_visibility():
    """X4: модель генерации сохраняет владельца и effective visibility."""
    route = RoutingConfigModel(
        type="path", domain="help.example.com", path="/bridge",
        internal_port=8080, container_name="bridge",
    )
    owned = OwnedPathRoute(
        owner_service="support", owner_visibility="public", route=route,
    )
    assert owned.owner_service == "support"
    assert owned.owner_visibility == "public"
    assert owned.route is route


def test_domain_template_path_handle_guard_by_visibility(caddy_config_dir):
    """Guard в domain.caddy.j2 для path-handle не-public владельца.

    Защита не зависит от порядка директив Caddy: handle-блок сам импортирует
    internal_only при owner_visibility internal/core; public-владелец — нет.
    """
    caddy = CaddyManager(str(caddy_config_dir))
    template = caddy.jinja.get_template("domain.caddy.j2")
    service = ServiceManifest(
        name="bridge-host",
        visibility="public",
        routing=[
            {"type": "domain", "domain": "help.example.com",
             "internal_port": 3000, "container_name": "bridge-host-web"},
        ],
    )
    primary_route = service.routing[0]
    path_route = RoutingConfigModel(
        type="path", domain="help.example.com", path="/bridge",
        internal_port=8080, container_name="bridge",
    )

    def render(owner_visibility: str) -> str:
        return template.render(
            service=service,
            route=primary_route,
            domain="help.example.com",
            path_routes=[OwnedPathRoute(
                owner_service="bridge-host",
                owner_visibility=owner_visibility,
                route=path_route,
            )],
            owner_service="bridge-host",
            owner_visibility="public",
            generated_at="2026-12-27T00:00:00+00:00",
        )

    for visibility in ("internal", "core"):
        block = _handle_block(render(visibility), "/bridge")
        assert "import internal_only" in block
        assert "reverse_proxy http://bridge:8080" in block

    public_block = _handle_block(render("public"), "/bridge")
    assert "import internal_only" not in public_block
    assert "reverse_proxy http://bridge:8080" in public_block


async def test_internal_path_route_not_rendered_golden(caddy_config_dir, caplog):
    """Golden (X4): для internal-сервиса с path в конфиге нет ни одного его
    handle-блока; generator skip + warning, fallback domain живёт."""
    manifest = _support_manifest(with_bridges=True)
    # Эмулируем effective visibility, пришедшую в обход T1.1-фильтра.
    manifest.visibility = "internal"
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": manifest})

    content = (caddy.conf_d / "support_help_openedu_urfu_ru.caddy").read_text()
    assert "handle " not in content
    assert "handle /bridges/vk/*" not in content
    assert "reverse_proxy http://support-vk-bridge:8080" not in content
    assert "reverse_proxy http://support-zammad-web:3000" in content
    assert "import internal_only" in content
    assert any(
        "caddy/path-route-skipped" in rec.message
        and "internal" in rec.message
        and "support" in rec.message
        for rec in caplog.records
    )


async def test_core_path_route_not_rendered_golden(caddy_config_dir, caplog):
    """Golden (X4): core — internal-эквивалент, path не рендерится."""
    manifest = _support_manifest(with_bridges=True)
    manifest.visibility = "core"
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": manifest})

    content = (caddy.conf_d / "support_help_openedu_urfu_ru.caddy").read_text()
    assert "handle " not in content
    assert "reverse_proxy http://support-vk-bridge:8080" not in content
    assert "reverse_proxy http://support-zammad-web:3000" in content
    assert any(
        "caddy/path-route-skipped" in rec.message
        and "core" in rec.message
        and "support" in rec.message
        for rec in caplog.records
    )


async def test_unsafe_service_name_does_not_write_outside_conf_d(caddy_config_dir, caplog):
    """B3: service.name с path traversal не пишет файл вне conf.d (fail-closed)."""
    manifest = ServiceManifest(
        name="safe-name",
        visibility="public",
        routing=[
            {"type": "domain", "domain": "safe.example.com",
             "internal_port": 3000, "container_name": "safe-web"}
        ],
    )
    # Эмуляция имени в обход нормализации/валидации модели.
    manifest.name = "../../escaped"

    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"safe-name": manifest})

    assert list(caddy.conf_d.glob("*.caddy")) == []
    assert not (caddy_config_dir.parent / "escaped.caddy").exists()
    assert any(
        "caddy/invalid-service-name" in rec.message
        for rec in caplog.records
    )


async def test_unsafe_domain_is_sanitized_to_conf_d(caddy_config_dir):
    """B3: домен с '/..' санитизируется в компонент имени файла внутри conf.d."""
    manifest = ServiceManifest(
        name="bridge-host",
        visibility="public",
        routing=[
            {"type": "domain", "domain": "../../evil.example.com",
             "internal_port": 3000, "container_name": "bridge-host-web"},
            {"type": "domain", "domain": "second.example.com",
             "internal_port": 3000, "container_name": "bridge-host-web"},
        ],
    )
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"bridge-host": manifest})

    files = list(caddy.conf_d.glob("*.caddy"))
    assert files
    for file in files:
        assert file.resolve().parent == caddy.conf_d.resolve()
