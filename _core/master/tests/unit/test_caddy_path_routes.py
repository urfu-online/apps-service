"""Тесты генерации Caddy-конфигов для path-маршрутов (type: path).

T2: path-маршруты рендерятся как `handle <path>/*` внутри site-блока
domain-маршрута того же домена, до fallback reverse_proxy.
Проверки структурные (по содержимому сгенерированных файлов).
"""
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services.caddy_manager import CaddyManager
from app.services.discovery import ServiceManifest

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


def _mock_caddy_api():
    """Патч aiohttp.ClientSession (как в integration/test_routing_scenarios)."""
    mock_session = AsyncMock()
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.text = AsyncMock(return_value='{"result":"ok"}')
    mock_session.post.return_value.__aenter__ = AsyncMock(return_value=mock_response)
    mock_session.post.return_value.__aexit__ = AsyncMock(return_value=None)
    return patch("aiohttp.ClientSession", return_value=mock_session)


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


async def test_path_routes_rendered_in_domain_site(caddy_config_dir):
    """Мосты рендерятся handle-блоками в site домена, до fallback (сценарий support)."""
    with _mock_caddy_api():
        caddy = CaddyManager(str(caddy_config_dir))
        await caddy.regenerate_all({"support": _support_manifest()})

        content = (caddy.conf_d / "support_help_openedu_urfu_ru.caddy").read_text()
        assert "handle /bridges/vk/* {" in content
        assert "reverse_proxy http://support-vk-bridge:8080" in content
        assert "handle /bridges/telegram/* {" in content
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
