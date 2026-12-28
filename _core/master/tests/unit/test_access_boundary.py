"""Тесты единой границы доступа Master (T1.3, ADR-004).

Покрывают:
- Principal/AuthMode/AccessGuard (401/403, fail-closed read_only);
- MasterAccessMiddleware: 401 на защищённых /api/* без/с битым Bearer,
  доступность allowlist без токена;
- AuditSink: JSON в логгер, отсутствие секретов, best-effort.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.core.access import (
    AccessDenied,
    AccessGuard,
    AuthMode,
    Principal,
)
from app.core.audit import (
    AuditAction,
    AuditEvent,
    AuditOutcome,
    AuditSink,
)


class _StubAuthProvider:
    """AuthProvider-заглушка с Bearer-токеном ``valid-token``."""

    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True
        self.user = {
            "sub": "42",
            "username": "alice",
            "email": "alice@example.com",
            "is_active": True,
            "roles": ["admin"],
        }
        self.tokens: list[str] = []

    async def authenticate(self, username: str, password: str):
        return None

    async def get_current_user(self, token: str):
        self.tokens.append(token)
        if token != "valid-token":
            return None
        return dict(self.user)

    async def create_user(self, username: str, password: str, roles: list):
        return None


class _AliveObserver:
    def is_alive(self) -> bool:
        return True


class _DiscoveryStub:
    """Минимальная заглушка ServiceDiscovery для allowlist/API smoke-тестов."""

    def __init__(self) -> None:
        self.services: dict = {}
        self.observer = _AliveObserver()
        self.get_service_calls: list[str] = []
        self.validate_domain_calls: list[str] = []

    def get_service(self, name: str):
        self.get_service_calls.append(name)
        return None

    def validate_domain(self, domain: str):
        self.validate_domain_calls.append(domain)
        if domain == "allowed.example.com":
            return True, "demo"
        return False, None

    def get_allowed_domains(self) -> set[str]:
        return {"allowed.example.com"}


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/services/",
        "raw_path": b"/api/services/",
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.fixture
def configured_app():
    """Реальный app.main с изолированными state/guard/provider."""
    from app.main import app
    import app.core.security as security_module

    saved_provider = security_module.auth_provider
    state_keys = (
        "auth_provider",
        "access_guard",
        "audit_sink",
        "ui_auth_mode",
        "discovery",
        "caddy",
        "log_manager",
        "backup",
        "health_checker",
        "docker",
    )
    saved_state = {
        key: (hasattr(app.state, key), getattr(app.state, key, None))
        for key in state_keys
    }

    provider = _StubAuthProvider()
    discovery = _DiscoveryStub()
    security_module.auth_provider = provider
    app.state.auth_provider = provider
    app.state.access_guard = AccessGuard(
        auth_provider=provider,
        auth_mode=AuthMode.REQUIRED,
    )
    app.state.ui_auth_mode = AuthMode.REQUIRED
    app.state.discovery = discovery
    app.state.caddy = object()

    try:
        yield app, provider, discovery
    finally:
        security_module.auth_provider = saved_provider
        for key, (existed, value) in saved_state.items():
            if existed:
                setattr(app.state, key, value)
            elif hasattr(app.state, key):
                delattr(app.state, key)


# ──────────────────────────────────────────────
# Principal / AuthMode / AccessGuard
# ──────────────────────────────────────────────


def test_principal_is_frozen_and_from_user_dict_ignores_secrets():
    principal = Principal.from_user_dict(
        {
            "sub": "7",
            "username": "bob",
            "password": "hunter2",
            "token": "super-secret-token",
            "roles": ["admin", "operator"],
        },
        auth_provider="builtin",
    )

    assert principal == Principal(
        user_id="7",
        username="bob",
        auth_provider="builtin",
        roles=("admin", "operator"),
    )
    assert principal.to_session_dict()["roles"] == ["admin", "operator"]
    assert "password" not in principal.to_session_dict()
    assert "token" not in principal.to_session_dict()

    with pytest.raises(FrozenInstanceError):
        principal.username = "mallory"  # type: ignore[misc]


def test_auth_mode_parsing_and_fail_closed_for_unknown():
    assert AuthMode.from_value("required") is AuthMode.REQUIRED
    assert AuthMode.from_value("READ_ONLY") is AuthMode.READ_ONLY
    assert AuthMode.from_value(AuthMode.read_only) is AuthMode.READ_ONLY
    assert AuthMode.from_value("unexpected") is AuthMode.READ_ONLY


def test_settings_master_ui_auth_mode_default_and_validation():
    from app.config import Settings

    env = {"SECRET_KEY": "x" * 32, "ENV": "dev"}
    with patch.dict(os.environ, {**env, "MASTER_UI_AUTH_MODE": "read_only"}, clear=False):
        assert Settings(_env_file=None).MASTER_UI_AUTH_MODE == "read_only"

    with patch.dict(os.environ, env, clear=False):
        os.environ.pop("MASTER_UI_AUTH_MODE", None)
        assert Settings(_env_file=None).MASTER_UI_AUTH_MODE == "required"

    with patch.dict(os.environ, {**env, "MASTER_UI_AUTH_MODE": "unsafe"}, clear=False):
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.asyncio
async def test_require_principal_rejects_missing_or_invalid_bearer():
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)

    for headers in (
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer wrong-token"},
    ):
        with pytest.raises(AccessDenied) as exc_info:
            await guard.require_principal(_make_request(headers))
        assert exc_info.value.status_code == 401
        assert (exc_info.value.headers or {}).get("WWW-Authenticate") == "Bearer"


@pytest.mark.asyncio
async def test_require_principal_returns_principal_for_valid_bearer():
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    request = _make_request({"Authorization": "Bearer valid-token"})

    principal = await guard.require_principal(request)

    assert principal == Principal(
        user_id="42",
        username="alice",
        auth_provider="builtin",
        roles=("admin",),
    )
    assert request.state.principal is principal
    assert provider.tokens == ["valid-token"]


def test_require_mutation_allowed_only_in_required_with_principal():
    provider = _StubAuthProvider()
    principal = Principal(user_id="1", username="alice", auth_provider="builtin")
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)

    assert guard.effective_mode is AuthMode.REQUIRED
    assert guard.require_mutation(principal) is None

    with pytest.raises(AccessDenied) as exc_info:
        guard.require_mutation(None)
    assert exc_info.value.status_code == 403


def test_read_only_mode_forbids_mutations():
    provider = _StubAuthProvider()
    principal = Principal(user_id="1", username="alice", auth_provider="builtin")
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)

    assert guard.effective_mode is AuthMode.READ_ONLY
    with pytest.raises(AccessDenied) as exc_info:
        guard.require_mutation(principal)
    assert exc_info.value.status_code == 403


def test_unavailable_provider_forces_read_only_fail_closed():
    provider = _StubAuthProvider()
    provider.available = False
    principal = Principal(user_id="1", username="alice", auth_provider="builtin")

    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    assert guard.effective_mode is AuthMode.READ_ONLY
    with pytest.raises(AccessDenied) as exc_info:
        guard.require_mutation(principal)
    assert exc_info.value.status_code == 403

    missing_guard = AccessGuard(auth_provider=None, auth_mode=AuthMode.REQUIRED)
    assert missing_guard.effective_mode is AuthMode.READ_ONLY
    with pytest.raises(AccessDenied) as exc_info:
        missing_guard.require_mutation(principal)
    assert exc_info.value.status_code == 403


def test_require_session_reads_principal_and_rejects_anonymous():
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)

    client = SimpleNamespace(
        request=SimpleNamespace(
            session={
                "principal": {
                    "user_id": "5",
                    "username": "carol",
                    "auth_provider": "builtin",
                    "roles": ["operator"],
                }
            }
        )
    )
    principal = guard.require_session(client)
    assert principal == Principal(
        user_id="5",
        username="carol",
        auth_provider="builtin",
        roles=("operator",),
    )

    anonymous = SimpleNamespace(request=SimpleNamespace(session={}))
    with pytest.raises(AccessDenied) as exc_info:
        guard.require_session(anonymous)
    assert exc_info.value.status_code == 401


# ──────────────────────────────────────────────
# HTTP middleware
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_api_requires_bearer_before_handler(configured_app):
    app, _provider, discovery = configured_app
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        cases = [
            ("GET", "/api/services/"),
            ("GET", "/api/logs/service/demo"),
            ("POST", "/api/backups/demo/backup"),
            ("GET", "/api/tls/allowed"),
        ]
        for method, path in cases:
            for headers in (
                {},
                {"Authorization": "Bearer broken-token"},
                {"Authorization": "Basic YmFk"},
            ):
                kwargs = {"json": {}} if method == "POST" else {}
                response = await client.request(method, path, headers=headers, **kwargs)
                assert response.status_code == 401, (method, path, headers)
                assert response.headers.get("www-authenticate") == "Bearer"

    # Обработчик /api/backups/... не выполнялся: discovery.get_service не вызван.
    assert discovery.get_service_calls == []


@pytest.mark.asyncio
async def test_api_valid_bearer_reaches_handler(configured_app):
    app, provider, _discovery = configured_app
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/api/services/",
            headers={"Authorization": "Bearer valid-token"},
        )

    assert response.status_code == 200
    assert response.json() == []
    assert "valid-token" in provider.tokens


@pytest.mark.asyncio
async def test_allowlist_is_public_without_token(configured_app, monkeypatch):
    import app.main as main_module

    app, _provider, discovery = configured_app
    monkeypatch.setattr(main_module, "_check_db", lambda: (True, "ok"))
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path, expected_status in (
            ("/healthz", 200),
            ("/metrics", 200),
            ("/readyz", 200),
            ("/api/tls/validate?domain=allowed.example.com", 200),
        ):
            without_token = await client.get(path)
            assert without_token.status_code == expected_status, path

            with_broken_token = await client.get(
                path,
                headers={"Authorization": "Bearer broken-token"},
            )
            assert with_broken_token.status_code == expected_status, path

    assert discovery.validate_domain_calls == [
        "allowed.example.com",
        "allowed.example.com",
    ]


# ──────────────────────────────────────────────
# AuditSink
# ──────────────────────────────────────────────


def test_audit_event_and_sink_write_json_without_secrets():
    logger = logging.getLogger("master.audit.tests")
    logger.setLevel(logging.INFO)
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collector()
    logger.addHandler(handler)
    try:
        sink = AuditSink(logger=logger)
        principal = Principal.from_user_dict(
            {
                "sub": "7",
                "username": "bob",
                "password": "hunter2",
                "token": "super-secret-token",
                "roles": ["admin"],
            },
            auth_provider="builtin",
        )
        event = AuditEvent(
            principal=principal,
            action=AuditAction.BACKUP_CREATE,
            object_id="k123",
            service="demo",
            outcome=AuditOutcome.OK,
            error_code="token=super-secret-token",
        )
        sink.record(event)
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    line = records[0].getMessage()
    payload = json.loads(line)
    assert set(payload) == {
        "ts",
        "principal",
        "action",
        "object_id",
        "service",
        "outcome",
        "error_code",
    }
    assert payload["principal"] == {
        "user_id": "7",
        "username": "bob",
        "auth_provider": "builtin",
        "roles": ["admin"],
    }
    assert payload["action"] == "backup.create"
    assert payload["object_id"] == "k123"
    assert payload["service"] == "demo"
    assert payload["outcome"] == "ok"
    assert payload["error_code"] == "token=***"
    assert "hunter2" not in line
    assert "super-secret-token" not in line


def test_audit_sink_default_logger_name_and_best_effort():
    assert AuditSink().logger.name == "master.audit"

    class _BrokenLogger:
        def info(self, *args, **kwargs):
            raise RuntimeError("logger is broken")

    sink = AuditSink(logger=_BrokenLogger())  # type: ignore[arg-type]
    # Best-effort: ошибка логгера не должна ломать уже выполненную операцию.
    sink.record(
        AuditEvent(
            principal="scheduler",
            action=AuditAction.BACKUP_RETENTION,
            service="demo",
            outcome=AuditOutcome.OK,
        )
    )
