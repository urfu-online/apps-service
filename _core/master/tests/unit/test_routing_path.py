"""Тесты path-роутинга (type: path) в манифестах сервисов.

Покрывает валидацию ServiceManifest.validate_path_routes:
path-маршруты — только дополнение к существующему domain-маршруту,
формат path, запрет дублей, регрессия для остальных типов.
"""
import logging

import pytest
from pydantic import ValidationError

from app.services.discovery import ServiceManifest

SUPPORT_ROUTING = [
    {"type": "domain", "domain": "help.openedu.urfu.ru", "internal_port": 3000,
     "container_name": "support-zammad-web"},
    {"type": "domain", "domain": "help.urfu.online", "internal_port": 3000,
     "container_name": "support-zammad-web"},
]

BRIDGES = [
    {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/max",
     "internal_port": 8080, "container_name": "support-max-bridge"},
    {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
     "internal_port": 8080, "container_name": "support-vk-bridge"},
    {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/telegram",
     "internal_port": 8080, "container_name": "support-telegram-bridge"},
]


def _manifest(routing):
    return ServiceManifest(name="support", visibility="public", routing=routing)


def test_path_routes_valid():
    """Домены + мосты: парсится, значения полей сохраняются (сценарий support)."""
    m = _manifest(SUPPORT_ROUTING + BRIDGES)
    paths = [r for r in m.routing if r.type == "path"]
    assert len(paths) == 3
    vk = next(r for r in paths if r.path == "/bridges/vk")
    assert vk.domain == "help.openedu.urfu.ru"
    assert vk.container_name == "support-vk-bridge"
    assert vk.internal_port == 8080


def test_path_route_without_domain_rejected():
    with pytest.raises(ValidationError, match="должен указывать domain"):
        _manifest(SUPPORT_ROUTING + [
            {"type": "path", "path": "/bridges/vk", "container_name": "support-vk-bridge"},
        ])


def test_path_route_without_path_rejected():
    with pytest.raises(ValidationError, match="должен начинаться с /"):
        _manifest(SUPPORT_ROUTING + [
            {"type": "path", "domain": "help.openedu.urfu.ru",
             "container_name": "support-vk-bridge"},
        ])


@pytest.mark.parametrize("bad_path", ["bridges/vk", "/bridges/vk/", ""])
def test_path_route_bad_format_rejected(bad_path):
    with pytest.raises(ValidationError, match="начинаться с /"):
        _manifest(SUPPORT_ROUTING + [
            {"type": "path", "domain": "help.openedu.urfu.ru", "path": bad_path,
             "container_name": "support-vk-bridge"},
        ])


def test_path_route_orphan_domain_rejected():
    """Path-маршрут без domain-маршрута на тот же домен (например, у auto_subdomain-сервиса)."""
    with pytest.raises(ValidationError, match="не имеет domain-маршрута"):
        _manifest([
            {"type": "auto_subdomain", "base_domain": "apps.urfu.online",
             "container_name": "urfu-forms-frontend"},
            {"type": "path", "domain": "urfu-forms.apps.urfu.online", "path": "/bridges/vk",
             "container_name": "support-vk-bridge"},
        ])


def test_path_route_duplicate_rejected():
    with pytest.raises(ValidationError, match="дублирующийся path-маршрут"):
        _manifest(SUPPORT_ROUTING + [
            {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
             "container_name": "support-vk-bridge"},
            {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
             "container_name": "other-bridge"},
        ])


def test_unknown_routing_type_skipped_with_warning(caplog):
    """T3: неизвестный type — warning + skip маршрута, манифест живёт.

    Страховка rollout'а: тип, закоммиченный в манифест до деплоя кода,
    не выбрасывает сервис из discovery целиком."""
    manifest = _manifest(
        SUPPORT_ROUTING + [{"type": "bridges-v2", "domain": "help.openedu.urfu.ru",
                            "path": "/bridges/vk", "container_name": "support-vk-bridge"}]
    )
    assert {r.type for r in manifest.routing} == {"domain"}
    warnings = [rec.message for rec in caplog.records if "bridges-v2" in rec.message]
    assert warnings
    # M6: в warning должно быть имя сервиса
    assert all("support" in m for m in warnings)


def test_legacy_auto_subdomain_flag_migrated(caplog):
    """Legacy-item (auto_subdomain: true без type) мигрируется в
    type: auto_subdomain (issue #50). Раньше field-валидатор миграции
    был мёртвым кодом (extra-поля невидимы), маршрут отбрасывался —
    сервис терял auto_subdomain-маршрут в discovery и Caddy.
    Миграция перенесена в RoutingConfigModel.migrate_legacy_auto_subdomain
    (root_validator pre), filter_unknown_route_types legacy-item пропускает."""
    manifest = _manifest(
        SUPPORT_ROUTING + [{"auto_subdomain": True, "base_domain": "apps.urfu.online",
                            "container_name": "x"}]
    )
    auto = [r for r in manifest.routing if r.type == "auto_subdomain"]
    assert len(auto) == 1
    assert auto[0].base_domain == "apps.urfu.online"
    # legacy-флаг не должен давать warning об «неизвестном type»
    assert not [rec for rec in caplog.records if "auto_subdomain" in rec.message]


def test_legacy_auto_subdomain_base_migrated_to_base_domain():
    """Legacy auto_subdomain_base переносится в base_domain при миграции."""
    m = _manifest([{"auto_subdomain": True, "auto_subdomain_base": "legacy.example.com"}])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "legacy.example.com"


def test_legacy_flag_defaults_base_domain():
    """Legacy-flag без base_domain получает дефолт apps.urfu.online
    (set_default_base_domain продолжает работать после миграции)."""
    m = _manifest([{"auto_subdomain": True}])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "apps.urfu.online"


def test_path_route_for_internal_service_rejected():
    """H1: path для internal-сервисов запрещён — handle-маршруты Caddy
    исполняются до IP-ограничений (respond @blocked 403), бэкенд моста
    был бы доступен извне."""
    with pytest.raises(ValidationError, match="internal"):
        ServiceManifest(
            name="internal-bridge",
            visibility="internal",
            routing=[
                {"type": "domain", "domain": "internal.example.com",
                 "internal_port": 3000, "container_name": "internal-web"},
                {"type": "path", "domain": "internal.example.com", "path": "/bridge",
                 "internal_port": 8080, "container_name": "internal-bridge"},
            ],
        )


def test_subfolder_path_field_unchanged():
    """Регрессия: path у subfolder не подпадает под проверки path-маршрутов."""
    m = _manifest([
        {"type": "subfolder", "base_domain": "apps.openedu.urfu.ru", "path": "/sentry",
         "strip_prefix": True, "internal_port": 8000},
    ])
    assert m.routing[0].type == "subfolder"
    assert m.routing[0].path == "/sentry"
