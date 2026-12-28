"""Тесты path-роутинга (type: path) и cross-field валидации ServiceManifest.

T1.1 (ADR-008): effective visibility и нормализация routing до Pydantic;
``validate_path_routes`` проверяет effective visibility, а невалидная
path-запись отбрасывается с warning/кодом — остальные маршруты и сервис
сохраняются. Unknown-type всегда warning+skip (legacy-bypass удалён).
"""
import pytest

from app.services.discovery import ServiceManifest, normalize_manifest_data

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


def _manifest(routing, visibility="public"):
    return ServiceManifest(name="support", visibility=visibility, routing=routing)


def _messages(caplog):
    return [rec.message for rec in caplog.records]


def test_path_routes_valid():
    """Домены + мосты: парсится, значения полей сохраняются (сценарий support)."""
    m = _manifest(SUPPORT_ROUTING + BRIDGES)
    paths = [r for r in m.routing if r.type == "path"]
    assert len(paths) == 3
    vk = next(r for r in paths if r.path == "/bridges/vk")
    assert vk.domain == "help.openedu.urfu.ru"
    assert vk.container_name == "support-vk-bridge"
    assert vk.internal_port == 8080


def test_path_route_without_domain_dropped(caplog):
    """Path без domain отбрасывается с диагностикой; домены остаются."""
    m = _manifest(SUPPORT_ROUTING + [
        {"type": "path", "path": "/bridges/vk", "container_name": "support-vk-bridge"},
    ])
    assert [r.type for r in m.routing] == ["domain", "domain"]
    assert any(
        "manifest/routing-entry" in msg and "должен указывать domain" in msg
        for msg in _messages(caplog)
    )


def test_path_route_without_path_dropped(caplog):
    """Path без path отбрасывается; остальные маршруты сохраняются."""
    m = _manifest(SUPPORT_ROUTING + [
        {"type": "path", "domain": "help.openedu.urfu.ru",
         "container_name": "support-vk-bridge"},
    ])
    assert [r.type for r in m.routing] == ["domain", "domain"]
    assert any(
        "manifest/routing-entry" in msg and "начинаться с /" in msg
        for msg in _messages(caplog)
    )


@pytest.mark.parametrize("bad_path", ["bridges/vk", "/bridges/vk/", ""])
def test_path_route_bad_format_dropped(bad_path, caplog):
    m = _manifest(SUPPORT_ROUTING + [
        {"type": "path", "domain": "help.openedu.urfu.ru", "path": bad_path,
         "container_name": "support-vk-bridge"},
    ])
    assert [r.type for r in m.routing] == ["domain", "domain"]
    assert any(
        "manifest/routing-entry" in msg and "начинаться с /" in msg
        for msg in _messages(caplog)
    )


def test_path_route_orphan_domain_dropped(caplog):
    """Path без domain-маршрута на тот же домен отбрасывается."""
    m = _manifest([
        {"type": "auto_subdomain", "base_domain": "apps.urfu.online",
         "container_name": "urfu-forms-frontend"},
        {"type": "path", "domain": "urfu-forms.apps.urfu.online", "path": "/bridges/vk",
         "container_name": "support-vk-bridge"},
    ])
    assert [r.type for r in m.routing] == ["auto_subdomain"]
    assert any(
        "manifest/routing-entry" in msg and "не имеет domain-маршрута" in msg
        for msg in _messages(caplog)
    )


def test_path_route_duplicate_dropped(caplog):
    """Первый path сохраняется, дубль (domain, path) отбрасывается."""
    m = _manifest(SUPPORT_ROUTING + [
        {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
         "container_name": "support-vk-bridge"},
        {"type": "path", "domain": "help.openedu.urfu.ru", "path": "/bridges/vk",
         "container_name": "other-bridge"},
    ])
    paths = [r for r in m.routing if r.type == "path"]
    assert len(paths) == 1
    assert paths[0].container_name == "support-vk-bridge"
    assert any(
        "manifest/routing-entry" in msg and "дублирующийся path" in msg
        for msg in _messages(caplog)
    )


def test_unknown_routing_type_skipped_with_warning(caplog):
    """T3: неизвестный type — warning + skip маршрута, манифест живёт.

    Страховка rollout'а: тип, закоммиченный в манифест до деплоя кода,
    не выбрасывает сервис из discovery целиком."""
    manifest = _manifest(
        SUPPORT_ROUTING + [{"type": "bridges-v2", "domain": "help.openedu.urfu.ru",
                            "path": "/bridges/vk", "container_name": "support-vk-bridge"}]
    )
    assert {r.type for r in manifest.routing} == {"domain"}
    warnings = [msg for msg in _messages(caplog) if "bridges-v2" in msg]
    assert warnings
    # M6: в warning должно быть имя сервиса и код диагностики
    assert all("support" in msg for msg in warnings)
    assert any("manifest/unknown-route-type" in msg for msg in warnings)


def test_unknown_type_with_legacy_flag_skipped_without_crash(caplog):
    """M2: type: future + auto_subdomain: true не роняет манифест."""
    manifest = _manifest(
        SUPPORT_ROUTING + [{"type": "future", "auto_subdomain": True,
                            "base_domain": "apps.urfu.online"}]
    )
    assert {r.type for r in manifest.routing} == {"domain"}
    assert any(
        "manifest/unknown-route-type" in msg and "future" in msg
        for msg in _messages(caplog)
    )


def test_legacy_auto_subdomain_flag_migrated(caplog):
    """Legacy-item (auto_subdomain: true без type) мигрируется в
    type: auto_subdomain (issue #50).

    Нормализация выполняется до Pydantic (normalize_routing_entries),
    legacy-флаг не должен давать warning об неизвестном type."""
    manifest = _manifest(
        SUPPORT_ROUTING + [{"auto_subdomain": True, "base_domain": "apps.urfu.online",
                            "container_name": "x"}]
    )
    auto = [r for r in manifest.routing if r.type == "auto_subdomain"]
    assert len(auto) == 1
    assert auto[0].base_domain == "apps.urfu.online"
    # legacy-флаг не должен давать warning об «неизвестном type»
    assert not [msg for msg in _messages(caplog) if "auto_subdomain" in msg]


def test_legacy_auto_subdomain_base_migrated_to_base_domain():
    """Legacy auto_subdomain_base переносится в base_domain при миграции."""
    m = _manifest([{"auto_subdomain": True, "auto_subdomain_base": "legacy.example.com"}])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "legacy.example.com"


def test_legacy_flag_defaults_base_domain():
    """Legacy-flag без base_domain получает дефолт apps.urfu.online."""
    m = _manifest([{"auto_subdomain": True}])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "apps.urfu.online"


def test_legacy_auto_subdomain_false_without_type_skipped(caplog):
    """Запись без type + auto_subdomain: false — warning + skip."""
    m = _manifest(SUPPORT_ROUTING + [{"auto_subdomain": False, "base_domain": "x"}])
    assert {r.type for r in m.routing} == {"domain"}
    assert any(
        "manifest/legacy-auto-subdomain-false" in msg
        for msg in _messages(caplog)
    )


def test_explicit_type_ignores_legacy_flags(caplog):
    """Явный type не меняется legacy-флагами; legacy-поля игнорируются."""
    m = _manifest([{
        "type": "domain",
        "domain": "example.com",
        "auto_subdomain": True,
        "auto_subdomain_base": "legacy.example.com",
    }])
    assert len(m.routing) == 1
    assert m.routing[0].type == "domain"
    assert m.routing[0].domain == "example.com"
    assert m.routing[0].base_domain is None
    assert any(
        "manifest/legacy-field-ignored" in msg
        for msg in _messages(caplog)
    )


def test_auto_subdomain_base_alias_for_canonical_type():
    """type: auto_subdomain без base_domain: auto_subdomain_base — alias."""
    m = _manifest([
        {"type": "auto_subdomain", "auto_subdomain_base": "alias.example.com"},
    ])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "alias.example.com"


def test_canonical_auto_subdomain_with_legacy_flag_valid():
    """type: auto_subdomain + auto_subdomain: true — валидная каноническая запись."""
    m = _manifest([{
        "type": "auto_subdomain",
        "auto_subdomain": True,
        "base_domain": "canonical.example.com",
    }])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].base_domain == "canonical.example.com"


def test_path_route_for_internal_service_dropped(caplog):
    """H1: path для effective visibility internal отбрасывается с warning,
    сервис и domain-маршрут сохраняются (handle обходит IP-ограничения)."""
    m = ServiceManifest(
        name="internal-bridge",
        visibility="internal",
        routing=[
            {"type": "domain", "domain": "internal.example.com",
             "internal_port": 3000, "container_name": "internal-web"},
            {"type": "path", "domain": "internal.example.com", "path": "/bridge",
             "internal_port": 8080, "container_name": "internal-bridge"},
        ],
    )
    assert [r.type for r in m.routing] == ["domain"]
    assert any(
        "manifest/path-for-internal" in msg and "internal" in msg
        for msg in _messages(caplog)
    )


def test_path_route_for_core_visibility_dropped(caplog):
    """core — internal-эквивалент: path-запись также запрещена."""
    m = ServiceManifest(
        name="core-bridge",
        visibility="core",
        routing=[
            {"type": "domain", "domain": "core.example.com",
             "internal_port": 3000, "container_name": "core-web"},
            {"type": "path", "domain": "core.example.com", "path": "/bridge",
             "internal_port": 8080, "container_name": "core-bridge"},
        ],
    )
    assert [r.type for r in m.routing] == ["domain"]
    assert any(
        "manifest/path-for-internal" in msg and "core" in msg
        for msg in _messages(caplog)
    )


def test_subfolder_path_field_unchanged():
    """Регрессия: path у subfolder не подпадает под проверки path-маршрутов."""
    m = _manifest([
        {"type": "subfolder", "base_domain": "apps.openedu.urfu.ru", "path": "/sentry",
         "strip_prefix": True, "internal_port": 8000},
    ])
    assert m.routing[0].type == "subfolder"
    assert m.routing[0].path == "/sentry"


# --- T3.2: полный cross-field набор и routing states ------------------------


def test_domain_subfolder_port_missing_required_dropped(caplog):
    """Невалидные domain/subfolder/port-записи отбрасываются, сервис жив."""
    m = _manifest([
        {"type": "domain", "container_name": "no-domain"},
        {"type": "subfolder", "path": "/m", "container_name": "no-base"},
        {"type": "port", "container_name": "no-port"},
        {"type": "domain", "domain": "ok.example.com", "container_name": "ok-web"},
    ])
    assert [r.type for r in m.routing] == ["domain"]
    assert m.routing[0].domain == "ok.example.com"
    messages = _messages(caplog)
    assert sum("manifest/routing-entry" in msg for msg in messages) == 3


def test_duplicate_domain_subfolder_port_dropped(caplog):
    """Дубли domain / (base_domain,path) / port отбрасываются с кодом."""
    m = _manifest([
        {"type": "domain", "domain": "dup.example.com", "container_name": "web-1"},
        {"type": "domain", "domain": "dup.example.com", "container_name": "web-2"},
        {"type": "subfolder", "base_domain": "apps.example.com", "path": "/x", "container_name": "sub-1"},
        {"type": "subfolder", "base_domain": "apps.example.com", "path": "/x", "container_name": "sub-2"},
        {"type": "port", "port": 9090, "container_name": "p-1"},
        {"type": "port", "port": 9090, "container_name": "p-2"},
    ])
    assert [r.container_name for r in m.routing] == ["web-1", "sub-1", "p-1"]
    messages = _messages(caplog)
    assert sum("manifest/routing-entry" in msg and "дублирующийся" in msg for msg in messages) == 3


def test_invalid_field_types_dropped_without_crashing(caplog):
    """Структурно невалидные поля записи отбрасываются, манифест не падает."""
    m = _manifest([
        {"type": "domain", "domain": 7},
        {"type": "port", "port": "abc"},
        {"type": "domain", "domain": "good.example.com", "container_name": "good-web"},
    ])
    assert [r.domain for r in m.routing] == ["good.example.com"]
    assert sum("manifest/routing-entry" in msg for msg in _messages(caplog)) == 2


def test_path_shadow_warning_keeps_both_routes(caplog):
    """Вложенные/перекрывающиеся path-префиксы → warning manifest/path-shadow, обе записи живы."""
    m = _manifest([
        {"type": "domain", "domain": "shadow.example.com", "container_name": "web"},
        {"type": "path", "domain": "shadow.example.com", "path": "/api", "container_name": "api"},
        {"type": "path", "domain": "shadow.example.com", "path": "/api/v2", "container_name": "api-v2"},
    ])
    paths = [r.path for r in m.routing if r.type == "path"]
    assert paths == ["/api", "/api/v2"]
    assert any(
        "manifest/path-shadow" in msg and "/api/v2" in msg and "first-match-wins" in msg
        for msg in _messages(caplog)
    )


def test_auto_subdomain_unused_fields_cleared_with_warning(caplog):
    """domain/path у auto_subdomain не используются: warning + очистка canonical-записи."""
    m = _manifest([
        {
            "type": "auto_subdomain",
            "base_domain": "apps.example.com",
            "domain": "ignored.example.com",
            "path": "/ignored",
            "container_name": "auto-web",
        },
    ])
    assert m.routing[0].type == "auto_subdomain"
    assert m.routing[0].domain is None
    assert m.routing[0].path is None
    assert any("manifest/routing-entry" in msg for msg in _messages(caplog))


def test_routing_none_and_forgotten_states(caplog):
    """routing: none валиден (note); забытое поле — warning manifest/routing."""
    caplog.set_level("INFO")
    none_data = normalize_manifest_data(
        {"name": "imap-proxy", "visibility": "internal", "routing": "none"},
        layout_visibility="internal",
    )
    assert none_data["routing"] == []
    assert any("manifest/routing" in msg for msg in _messages(caplog))

    caplog.clear()
    forgotten = normalize_manifest_data(
        {"name": "legacy", "visibility": "public"}, layout_visibility="public"
    )
    assert forgotten["routing"] == []
    assert any("manifest/routing" in msg and "отсутствует" in msg for msg in _messages(caplog))


def test_subfolder_path_default_and_port_fields():
    """subfolder без path получает /<name>; port без container_name допустим."""
    m = _manifest([
        {"type": "subfolder", "base_domain": "apps.example.com"},
        {"type": "port", "port": 9090},
    ])
    assert m.routing[0].path == "/support"
    assert m.routing[1].type == "port"
