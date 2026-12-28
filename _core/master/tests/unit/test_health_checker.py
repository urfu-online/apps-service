"""HealthChecker: env-placeholder'ы в routing.domain/base_domain.

Регрессия приёмки стенда yoga (п.4): ``GET /api/health/`` для
platform-master возвращал сырой ``${PLATFORM_DOMAIN:-localhost}`` —
``HealthChecker._get_health_url`` не раскрывал placeholder.
"""

from app.services.discovery import ServiceManifest
from app.services.health_checker import HealthChecker, resolve_env_placeholder

VAR = "PLATFORM_DOMAIN"


def _manifest(routing, *, name="master", visibility="internal", endpoint="/healthz"):
    return ServiceManifest(
        name=name,
        visibility=visibility,
        routing=routing,
        health={"enabled": True, "endpoint": endpoint},
    )


def _subfolder_manifest(base_domain):
    # Как в _core/master/service.yml (core placeholder стенда).
    return _manifest(
        [
            {
                "type": "subfolder",
                "base_domain": base_domain,
                "path": "/admin",
                "internal_port": 8000,
                "container_name": "platform-master",
            }
        ]
    )


def _domain_manifest(domain):
    return _manifest(
        [{"type": "domain", "domain": domain}],
        name="demo",
        visibility="public",
    )


class TestResolveEnvPlaceholder:
    def test_env_value_wins_over_default(self):
        assert (
            resolve_env_placeholder("${PLATFORM_DOMAIN:-localhost}", {VAR: "example.test"})
            == "example.test"
        )

    def test_default_used_when_env_absent(self):
        assert resolve_env_placeholder("${PLATFORM_DOMAIN:-localhost}", {}) == "localhost"

    def test_default_used_when_env_empty(self):
        # Семантика shell ``:-``: пустое значение == отсутствию.
        assert (
            resolve_env_placeholder("${PLATFORM_DOMAIN:-localhost}", {VAR: ""})
            == "localhost"
        )

    def test_unresolved_without_default(self):
        assert resolve_env_placeholder("${PLATFORM_DOMAIN}", {}) is None
        assert resolve_env_placeholder("${PLATFORM_DOMAIN}", {VAR: ""}) is None

    def test_no_placeholder_passthrough(self):
        assert resolve_env_placeholder("example.test", {}) == "example.test"


class TestGetHealthUrl:
    async def test_subfolder_env_set(self, monkeypatch):
        monkeypatch.setenv(VAR, "example.test")
        url = await HealthChecker()._get_health_url(
            _subfolder_manifest("${PLATFORM_DOMAIN:-localhost}")
        )
        assert url == "https://example.test/admin/healthz"

    async def test_subfolder_default_when_env_absent(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        url = await HealthChecker()._get_health_url(
            _subfolder_manifest("${PLATFORM_DOMAIN:-localhost}")
        )
        assert url == "https://localhost/admin/healthz"

    async def test_domain_env_set(self, monkeypatch):
        monkeypatch.setenv(VAR, "example.test")
        url = await HealthChecker()._get_health_url(_domain_manifest("${PLATFORM_DOMAIN}"))
        assert url == "https://example.test/healthz"

    async def test_unresolved_placeholder_yields_none(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        url = await HealthChecker()._get_health_url(_domain_manifest("${PLATFORM_DOMAIN}"))
        assert url is None

    async def test_plain_domain_unchanged(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        url = await HealthChecker()._get_health_url(_domain_manifest("demo.example.test"))
        assert url == "https://demo.example.test/healthz"


class _FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    closed = False

    def __init__(self):
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        return _FakeResponse()


class TestCheck:
    async def test_unresolved_gives_clear_error_without_raw_placeholder(self, monkeypatch):
        monkeypatch.delenv(VAR, raising=False)
        checker = HealthChecker()
        status = await checker.check(_domain_manifest("${PLATFORM_DOMAIN}"))
        assert status.is_healthy is False
        assert VAR in status.error
        assert "${" not in status.error
        # URL не определён — HTTP-попытка и сессия не создаются.
        assert checker.session is None

    async def test_resolved_url_is_fetched(self, monkeypatch):
        monkeypatch.setenv(VAR, "example.test")
        checker = HealthChecker()
        fake_session = _FakeSession()
        checker.session = fake_session
        status = await checker.check(
            _subfolder_manifest("${PLATFORM_DOMAIN:-localhost}")
        )
        assert status.is_healthy is True
        assert fake_session.urls == ["https://example.test/admin/healthz"]
