"""UI-представление маршрутов: env-placeholder не утекает сырым в таблицах.

Регрессия повторной приёмки yoga (находка A): ``format_routing`` показывал
``📁 ${PLATFORM_DOMAIN:-localhost}/admin`` для platform-master вместо
resolved URL. Резолв — общий ``app.core.env_resolver`` (как HealthChecker).
"""

from app.services.discovery import ServiceManifest
from app.ui.components.base import format_routing

VAR = "PLATFORM_DOMAIN"


def _service(routing, *, name="master", visibility="internal"):
    return ServiceManifest(
        name=name,
        visibility=visibility,
        routing=routing,
        health={"enabled": True, "endpoint": "/healthz"},
    )


class TestFormatRoutingResolved:
    def test_subfolder_default_when_env_absent(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        service = _service(
            [
                {
                    "type": "subfolder",
                    "base_domain": "${PLATFORM_DOMAIN:-localhost}",
                    "path": "/admin",
                    "internal_port": 8000,
                    "container_name": "platform-master",
                }
            ]
        )
        assert format_routing(service) == "📁 https://localhost/admin"

    def test_subfolder_env_wins_over_default(self, monkeypatch):
        monkeypatch.setenv(VAR, "example.test")
        service = _service(
            [
                {
                    "type": "subfolder",
                    "base_domain": "${PLATFORM_DOMAIN:-localhost}",
                    "path": "/admin",
                }
            ]
        )
        assert format_routing(service) == "📁 https://example.test/admin"

    def test_domain_resolved_from_env_mapping(self):
        service = _service(
            [{"type": "domain", "domain": "${PLATFORM_DOMAIN}"}],
            name="demo",
            visibility="public",
        )
        result = format_routing(service, env={VAR: "demo.example.test"})
        assert result == "🌐 https://demo.example.test"

    def test_auto_subdomain_resolved_base(self):
        service = _service(
            [
                {
                    "type": "auto_subdomain",
                    "base_domain": "${PLATFORM_DOMAIN:-apps.example.test}",
                }
            ],
            name="demo",
            visibility="public",
        )
        result = format_routing(service, env={})
        assert result == "🤖 https://demo.apps.example.test"

    def test_path_route_resolved_domain(self):
        from app.services.discovery import RoutingConfigModel

        service = _service(
            [{"type": "domain", "domain": "help.example.test", "container_name": "support-web"}],
            name="support",
            visibility="public",
        )
        # Напрямую в routing: нормализация манифеста отфильтровала бы
        # path-маршрут с placeholder-доменом (нет дословного domain-маршрута).
        service.routing.append(
            RoutingConfigModel(
                type="path",
                domain="${PLATFORM_DOMAIN:-help.example.test}",
                path="/bridges",
            )
        )
        result = format_routing(service, env={})
        assert "https://help.example.test/bridges/*" in result

    def test_plain_routes_unchanged_shape(self):
        service = _service(
            [
                {"type": "domain", "domain": "demo.example.test"},
                {"type": "port", "port": 9100},
            ],
            name="demo",
            visibility="public",
        )
        result = format_routing(service, env={})
        assert result == "🌐 https://demo.example.test • 🔌 :9100"


class TestFormatRoutingUnresolved:
    def test_unresolved_domain_never_shows_raw_placeholder(self):
        # public и internal одинаково: сырого ${...} нет, вместо него — —
        for visibility in ("public", "internal"):
            service = _service(
                [{"type": "domain", "domain": "${PLATFORM_DOMAIN}"}],
                name="demo",
                visibility=visibility,
            )
            result = format_routing(service, env={})
            assert "${" not in result
            assert "—" in result

    def test_unresolved_subfolder_never_shows_raw_placeholder(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        service = _service(
            [{"type": "subfolder", "base_domain": "${PLATFORM_DOMAIN}", "path": "/admin"}]
        )
        result = format_routing(service)
        assert "${" not in result
        assert "PLATFORM_DOMAIN" not in result
        assert result == "⚠️ —"

    def test_unresolved_auto_subdomain_never_shows_raw_placeholder(self):
        service = _service(
            [{"type": "auto_subdomain", "base_domain": "${PLATFORM_DOMAIN}"}],
            name="demo",
            visibility="public",
        )
        result = format_routing(service, env={})
        assert "${" not in result
        assert "—" in result

    def test_no_routing_is_dash(self):
        assert format_routing(_service([]), env={}) == "—"
