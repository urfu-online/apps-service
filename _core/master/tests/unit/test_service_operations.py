"""Тесты прикладного фасада сервисных операций (T4.2, ADR-004 §2/§6).

Покрывают:
- ``ServiceOperations``: deploy/restart/stop через Docker-адаптер с ``Principal``,
  ``require_mutation``, typed ``OperationResult``/``OperationError`` и
  ``AuditEvent(action=service.mutation)`` (без секретов);
- негативы: без principal/в ``read_only`` backend не вызывается; неизвестный
  сервис → ``service_not_found``; сбой адаптера → ``failed``;
- HTTP API ``/api/services/{name}/{deploy,stop,restart}`` и
  ``/api/deployments/...``: 401 без Bearer, 403 в ``read_only``, позитив с
  аудитом и principal;
- NiceGUI callbacks (``services_page``, ``main_page``, ``service_detail_page``):
  мутации без сессии/в ``read_only`` отклоняются до backend, с сессией идут
  через фасад и пишут аудит; ``_handle_toggle`` корректно await-ится
  (без ``RuntimeWarning: coroutine was never awaited``);
- статическая проверка: UI/API сервисов не обращаются к
  ``app.state.docker``/``app.state.discovery`` напрямую.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import app.core.access as access_module
from app.application.service_operations import (
    KIND_DENIED,
    KIND_FAILED,
    KIND_SERVICE_NOT_FOUND,
    OperationError,
    ServiceOperations,
)
from app.core.access import AccessDenied, AccessGuard, AuthMode, Principal, authorized_callback
from app.core.audit import AuditAction, AuditOutcome


# ──────────────────────────────────────────────
# Fakes
# ──────────────────────────────────────────────


class _FakeService:
    def __init__(self, name: str = "demo", service_id: int = 1):
        self.id = service_id
        self.name = name
        self.display_name = name.title()
        self.version = "1.0.0"
        self.description = "Demo service"
        self.type = "docker-compose"
        self.visibility = "public"
        self.status = "stopped"
        self.path = Path("/tmp") / name
        self.routing = []
        self.health = None
        self.backup = None
        self.last_deployed = None
        self.container_ids = []

    def model_dump(self) -> dict:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "version": self.version,
            "description": self.description,
            "type": self.type,
            "visibility": self.visibility,
            "status": self.status,
        }


class _FakeDiscovery:
    def __init__(self, services: list[_FakeService] | None = None):
        self.services = {s.name: s for s in (services or [_FakeService()])}
        self.get_service_calls: list[str] = []
        self.get_by_id_calls: list[object] = []
        self.scan_all_calls = 0

    def get_service(self, name: str):
        self.get_service_calls.append(name)
        return self.services.get(name)

    def get_service_by_id(self, service_id):
        self.get_by_id_calls.append(service_id)
        for service in self.services.values():
            if service.id == service_id:
                return service
        return None

    async def scan_all(self):
        self.scan_all_calls += 1
        return self.services


class _FakeDocker:
    def __init__(self):
        self.calls: list[tuple] = []
        self.fail = False
        self.stats = {"demo-1": {"status": "running"}}

    async def deploy_service(self, service, build=True, pull=False):
        self.calls.append(("deploy", service.name, build, pull))
        if self.fail:
            raise RuntimeError("docker unavailable")
        return {"success": True, "message": "OK", "logs": ["up -d"]}

    async def restart_service(self, service):
        self.calls.append(("restart", service.name))
        if self.fail:
            raise RuntimeError("restart failed")
        return {"success": True, "message": "OK"}

    async def stop_service(self, service):
        self.calls.append(("stop", service.name))
        if self.fail:
            raise RuntimeError("stop failed")
        return {"success": True, "message": "OK"}

    async def get_stats(self, service):
        self.calls.append(("stats", service.name))
        return dict(self.stats)


class _FakeCaddy:
    def __init__(self):
        self.regenerate_calls: list[object] = []

    async def regenerate_all(self, services):
        self.regenerate_calls.append(services)


class _RecordingAuditSink:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


class _StubAuthProvider:
    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True
        self.user = {
            "sub": "42",
            "username": "alice",
            "is_active": True,
            "roles": ["user"],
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


def _principal() -> Principal:
    return Principal(
        user_id="42",
        username="alice",
        auth_provider="builtin",
        roles=("user",),
    )


def _principal_dict() -> dict:
    return _principal().to_session_dict()


def _make_client(principal: dict | None, path: str = "/services"):
    session: dict = {}
    if principal is not None:
        session["principal"] = principal
    request = SimpleNamespace(
        session=session,
        url=SimpleNamespace(path=path),
        state=SimpleNamespace(),
    )
    return SimpleNamespace(request=request)


# ──────────────────────────────────────────────
# Facade: ServiceOperations
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_service_operations_deploy_restart_stop_audit_with_principal():
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    discovery = _FakeDiscovery()
    docker = _FakeDocker()
    caddy = _FakeCaddy()
    sink = _RecordingAuditSink()
    ops = ServiceOperations(
        discovery=discovery,
        docker=docker,
        audit_sink=sink,
        guard=guard,
        caddy=caddy,
    )
    principal = _principal()

    deployed = await ops.deploy("demo", principal=principal, build=False, pull=True)
    restarted = await ops.restart("demo", principal=principal)
    stopped = await ops.stop("demo", principal=principal)

    assert deployed.is_ok and deployed.ok == {"success": True, "message": "OK", "logs": ["up -d"]}
    assert restarted.is_ok and restarted.ok["success"] is True
    assert stopped.is_ok and stopped.ok["success"] is True
    assert docker.calls == [
        ("deploy", "demo", False, True),
        ("restart", "demo"),
        ("stop", "demo"),
    ]
    # Post-deploy reconcile (scan + Caddy regenerate) только после успешного deploy
    assert discovery.scan_all_calls == 1
    assert len(caddy.regenerate_calls) == 1

    assert len(sink.events) == 3
    for event in sink.events:
        assert event.action == AuditAction.SERVICE_MUTATION
        assert event.action.value == "service.mutation"
        assert event.principal == principal
        assert event.object_id == "demo"
        assert event.service == "demo"
        assert event.outcome == AuditOutcome.OK
        payload = json.loads(event.to_json())
        assert payload["action"] == "service.mutation"
        assert payload["principal"]["username"] == "alice"
        assert "password" not in json.dumps(payload)
        assert "token" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_service_operations_denied_without_principal_or_read_only_does_not_call_backend():
    provider = _StubAuthProvider()
    discovery = _FakeDiscovery()
    docker = _FakeDocker()
    sink = _RecordingAuditSink()
    principal = _principal()

    required_ops = ServiceOperations(
        discovery=discovery,
        docker=docker,
        audit_sink=sink,
        guard=AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED),
    )
    result = await required_ops.deploy("demo", principal=None)
    assert not result.is_ok
    assert result.error == OperationError(
        kind=KIND_DENIED,
        reason=result.error.reason,
        object_id="demo",
    )
    assert docker.calls == []
    assert sink.events[-1].action == AuditAction.SERVICE_MUTATION
    assert sink.events[-1].outcome == AuditOutcome.DENIED

    read_only_guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)
    read_only_ops = ServiceOperations(
        discovery=discovery,
        docker=docker,
        audit_sink=sink,
        guard=read_only_guard,
    )
    for method in (read_only_ops.deploy, read_only_ops.restart, read_only_ops.stop):
        denied = await method("demo", principal=principal)
        assert not denied.is_ok
        assert denied.error.kind == KIND_DENIED
    assert docker.calls == []

    # Недоступный провайдер — fail-closed read_only
    provider.available = False
    fail_closed_ops = ServiceOperations(
        discovery=discovery,
        docker=docker,
        audit_sink=sink,
        guard=AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED),
    )
    denied = await fail_closed_ops.stop("demo", principal=principal)
    assert not denied.is_ok and denied.error.kind == KIND_DENIED
    assert docker.calls == []


@pytest.mark.asyncio
async def test_service_operations_not_found_and_docker_failure_are_typed():
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    discovery = _FakeDiscovery()
    docker = _FakeDocker()
    sink = _RecordingAuditSink()
    ops = ServiceOperations(discovery=discovery, docker=docker, audit_sink=sink, guard=guard)
    principal = _principal()

    missing = await ops.restart("missing", principal=principal)
    assert not missing.is_ok
    assert missing.error.kind == KIND_SERVICE_NOT_FOUND
    assert docker.calls == []
    assert sink.events[-1].outcome == AuditOutcome.NOT_FOUND
    assert sink.events[-1].principal == principal

    docker.fail = True
    failed = await ops.stop("demo", principal=principal)
    assert not failed.is_ok
    assert failed.error.kind == KIND_FAILED
    assert failed.error.reason == "stop failed"
    assert sink.events[-1].outcome == AuditOutcome.FAILED
    assert sink.events[-1].error_code == KIND_FAILED


@pytest.mark.asyncio
async def test_service_operations_read_helpers_do_not_audit():
    discovery = _FakeDiscovery([_FakeService("demo", 1), _FakeService("other", 2)])
    docker = _FakeDocker()
    sink = _RecordingAuditSink()
    ops = ServiceOperations(discovery=discovery, docker=docker, audit_sink=sink)

    assert [s.name for s in ops.list_services()] == ["demo", "other"]
    assert ops.get_service("demo").name == "demo"
    assert ops.get_service("missing") is None
    assert ops.get_service_by_id(2).name == "other"

    stats = await ops.get_stats("demo")
    assert stats.is_ok
    assert stats.ok == {"demo-1": {"status": "running"}}
    assert sink.events == []


# ──────────────────────────────────────────────
# HTTP API: /api/services + /api/deployments
# ──────────────────────────────────────────────


@pytest.fixture
def configured_service_api(monkeypatch):
    """Реальный FastAPI app с изолированными state/guard/service_operations."""
    from app.main import app
    import app.core.security as security_module

    saved_provider = security_module.auth_provider
    state_keys = (
        "auth_provider",
        "access_guard",
        "audit_sink",
        "ui_auth_mode",
        "discovery",
        "docker",
        "service_operations",
        "caddy",
        "notifier",
    )
    saved_state = {
        key: (hasattr(app.state, key), getattr(app.state, key, None))
        for key in state_keys
    }

    provider = _StubAuthProvider()
    discovery = _FakeDiscovery()
    docker = _FakeDocker()
    caddy = _FakeCaddy()
    audit_sink = _RecordingAuditSink()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    operations = ServiceOperations(
        discovery=discovery,
        docker=docker,
        audit_sink=audit_sink,
        guard=guard,
        caddy=caddy,
    )

    security_module.auth_provider = provider
    app.state.auth_provider = provider
    app.state.access_guard = guard
    app.state.ui_auth_mode = AuthMode.REQUIRED
    app.state.discovery = discovery
    app.state.docker = docker
    app.state.audit_sink = audit_sink
    app.state.service_operations = operations
    app.state.caddy = caddy

    try:
        yield {
            "app": app,
            "provider": provider,
            "guard": guard,
            "discovery": discovery,
            "docker": docker,
            "caddy": caddy,
            "audit_sink": audit_sink,
            "operations": operations,
        }
    finally:
        security_module.auth_provider = saved_provider
        for key, (existed, value) in saved_state.items():
            if existed:
                setattr(app.state, key, value)
            elif hasattr(app.state, key):
                delattr(app.state, key)


@pytest.mark.asyncio
async def test_service_api_mutations_require_bearer_and_do_not_call_backend(configured_service_api):
    app = configured_service_api["app"]
    docker = configured_service_api["docker"]
    discovery = configured_service_api["discovery"]
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        requests = [
            ("POST", "/api/services/demo/deploy", {"json": {"build": True, "pull": False}}),
            ("POST", "/api/services/demo/stop", None),
            ("POST", "/api/services/demo/restart", None),
            ("POST", "/api/deployments/service/1/deploy", {"json": {"version": "1.0.0"}}),
        ]
        for method, path, kwargs in requests:
            for headers in ({}, {"Authorization": "Bearer broken-token"}):
                response = await client.request(method, path, headers=headers, **(kwargs or {}))
                assert response.status_code == 401, (method, path, headers)

    assert docker.calls == []
    assert discovery.get_service_calls == []
    assert configured_service_api["audit_sink"].events == []


@pytest.mark.asyncio
async def test_service_api_mutations_read_only_forbidden_without_backend(configured_service_api):
    app = configured_service_api["app"]
    provider = configured_service_api["provider"]
    docker = configured_service_api["docker"]
    discovery = configured_service_api["discovery"]
    app.state.access_guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        requests = [
            ("POST", "/api/services/demo/deploy", {"json": {"build": True}}),
            ("POST", "/api/services/demo/stop", None),
            ("POST", "/api/services/demo/restart", None),
            ("POST", "/api/deployments/service/1/deploy", {"json": {"version": "1.0.0"}}),
        ]
        for method, path, kwargs in requests:
            response = await client.request(method, path, headers=headers, **(kwargs or {}))
            assert response.status_code == 403, (method, path, response.text)

    assert docker.calls == []
    assert discovery.get_service_calls == []
    assert configured_service_api["audit_sink"].events == []


@pytest.mark.asyncio
async def test_service_api_deploy_restart_stop_use_facade_and_audit(configured_service_api):
    app = configured_service_api["app"]
    discovery = configured_service_api["discovery"]
    docker = configured_service_api["docker"]
    caddy = configured_service_api["caddy"]
    audit_sink = configured_service_api["audit_sink"]
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}
    principal = Principal(
        user_id="42",
        username="alice",
        auth_provider="builtin",
        roles=("user",),
    )

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        deployed = await client.post(
            "/api/services/demo/deploy",
            headers=headers,
            json={"build": False, "pull": True},
        )
        assert deployed.status_code == 200, deployed.text
        assert deployed.json()["success"] is True

        restarted = await client.post("/api/services/demo/restart", headers=headers)
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["success"] is True

        stopped = await client.post("/api/services/demo/stop", headers=headers)
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["success"] is True

    assert docker.calls == [
        ("deploy", "demo", False, True),
        ("restart", "demo"),
        ("stop", "demo"),
    ]
    assert discovery.scan_all_calls == 1
    assert len(caddy.regenerate_calls) == 1
    assert len(audit_sink.events) == 3
    for event in audit_sink.events:
        assert event.action == AuditAction.SERVICE_MUTATION
        assert event.principal == principal
        assert event.object_id == "demo"
        assert event.service == "demo"
        assert event.outcome == AuditOutcome.OK


@pytest.mark.asyncio
async def test_service_api_reads_use_facade_and_unknown_mutation_returns_404(configured_service_api):
    app = configured_service_api["app"]
    docker = configured_service_api["docker"]
    audit_sink = configured_service_api["audit_sink"]
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        listed = await client.get("/api/services/", headers=headers)
        assert listed.status_code == 200, listed.text
        assert [item["name"] for item in listed.json()] == ["demo"]

        detail = await client.get("/api/services/demo", headers=headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["manifest"]["name"] == "demo"
        assert detail.json()["stats"] == {"demo-1": {"status": "running"}}

        missing = await client.post("/api/services/missing/stop", headers=headers)
        assert missing.status_code == 404
        assert docker.calls == [("stats", "demo")]

    assert len(audit_sink.events) == 1
    assert audit_sink.events[0].action == AuditAction.SERVICE_MUTATION
    assert audit_sink.events[0].outcome == AuditOutcome.NOT_FOUND
    assert audit_sink.events[0].object_id == "missing"


@pytest.mark.asyncio
async def test_deployments_background_execution_uses_facade_with_principal(configured_service_api, monkeypatch):
    from app.api.routes import deployments as deployments_module
    from app.models.deployment import Deployment

    docker = configured_service_api["docker"]
    audit_sink = configured_service_api["audit_sink"]
    discovery = configured_service_api["discovery"]
    principal = _principal()

    class _FakeDb:
        def __init__(self):
            self.deployment = Deployment(
                id=7,
                service_id=1,
                version="1.0.0",
                status="pending",
            )
            self.added = []
            self.committed = 0
            self.closed = False

        def query(self, model):
            return self

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self.deployment

        def add(self, obj):
            self.added.append(obj)

        def commit(self):
            self.committed += 1

        def refresh(self, obj):
            return obj

        def close(self):
            self.closed = True

    notifications: list[tuple] = []

    class _FakeNotifier:
        async def send_deployment_notification(self, *args, **kwargs):
            notifications.append(args)

    configured_service_api["app"].state.notifier = _FakeNotifier()
    fake_db = _FakeDb()
    monkeypatch.setattr(deployments_module, "get_db", lambda: iter([fake_db]))

    service = discovery.services["demo"]
    request = deployments_module.DeployRequest(version="1.0.0", build=True, pull=False)
    await deployments_module._execute_deployment(7, service, request, principal)

    assert docker.calls == [("deploy", "demo", True, False)]
    assert fake_db.deployment.status == "completed"
    assert fake_db.deployment.success is True
    assert notifications
    assert len(audit_sink.events) == 1
    event = audit_sink.events[0]
    assert event.action == AuditAction.SERVICE_MUTATION
    assert event.principal == principal
    assert event.object_id == "demo"


# ──────────────────────────────────────────────
# UI callbacks: services_page / main_page / service_detail_page
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_services_page_toggle_and_actions_use_facade_and_audit(
    configured_service_api,
    monkeypatch,
):
    from app.ui import services_page as services_page_module

    guard = configured_service_api["guard"]
    docker = configured_service_api["docker"]
    audit_sink = configured_service_api["audit_sink"]
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))
    notifications: list[tuple] = []
    reloads: list[int] = []
    monkeypatch.setattr(
        services_page_module,
        "ui",
        SimpleNamespace(
            notify=lambda *a, **kw: notifications.append((a, kw)),
            navigate=SimpleNamespace(reload=lambda: reloads.append(1)),
        ),
    )

    page = services_page_module.ServicesPage()

    toggle = authorized_callback(page._handle_toggle, mutation=True, guard=guard)
    # stopped → deploy
    await toggle({"service_name": "demo", "status": "stopped"})
    # running → stop
    await toggle({"service_name": "demo", "status": "running"})

    restart = authorized_callback(page._handle_action, mutation=True, guard=guard)
    await restart("demo", "restart")

    assert docker.calls == [
        ("deploy", "demo", True, False),
        ("stop", "demo"),
        ("restart", "demo"),
    ]
    assert len(reloads) == 3
    assert len(audit_sink.events) == 3
    for event in audit_sink.events:
        assert event.action == AuditAction.SERVICE_MUTATION
        assert event.principal == _principal()
        assert event.outcome == AuditOutcome.OK


@pytest.mark.asyncio
async def test_main_page_and_detail_actions_use_facade_and_audit(
    configured_service_api,
    monkeypatch,
):
    from app.ui import main_page as main_page_module
    from app.ui import service_detail_page as detail_module

    guard = configured_service_api["guard"]
    docker = configured_service_api["docker"]
    audit_sink = configured_service_api["audit_sink"]
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))

    for module in (main_page_module, detail_module):
        monkeypatch.setattr(
            module,
            "ui",
            SimpleNamespace(
                notify=lambda *a, **kw: None,
                navigate=SimpleNamespace(reload=lambda: None),
            ),
        )

    toggle = authorized_callback(main_page_module._handle_toggle, mutation=True, guard=guard)
    await toggle({"service_name": "demo", "status": "stopped"})

    detail_action = authorized_callback(detail_module._run_action, mutation=True, guard=guard)
    await detail_action("demo", "restart")

    assert docker.calls == [
        ("deploy", "demo", True, False),
        ("restart", "demo"),
    ]
    assert len(audit_sink.events) == 2
    for event in audit_sink.events:
        assert event.action == AuditAction.SERVICE_MUTATION
        assert event.principal == _principal()
        assert event.object_id == "demo"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no_session", "read_only"])
async def test_ui_service_mutations_denied_do_not_call_backend(
    configured_service_api,
    monkeypatch,
    mode,
):
    from app.ui import services_page as services_page_module

    provider = configured_service_api["provider"]
    docker = configured_service_api["docker"]
    audit_sink = configured_service_api["audit_sink"]

    if mode == "no_session":
        guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
        monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    else:
        guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)
        monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))

    monkeypatch.setattr(
        services_page_module,
        "ui",
        SimpleNamespace(
            notify=lambda *a, **kw: None,
            navigate=SimpleNamespace(reload=lambda: None),
        ),
    )
    page = services_page_module.ServicesPage()
    wrapped = authorized_callback(page._handle_toggle, mutation=True, guard=guard)

    with pytest.raises(AccessDenied) as exc_info:
        await wrapped({"service_name": "demo", "status": "stopped"})
    assert exc_info.value.status_code == 403
    assert docker.calls == []
    assert audit_sink.events == []


# ──────────────────────────────────────────────
# Статическая проверка: нет прямого Docker/discovery в UI/API сервисов
# ──────────────────────────────────────────────


def test_service_ui_and_api_do_not_access_docker_or_discovery_directly():
    root = Path(__file__).resolve().parents[2]
    files = (
        "app/ui/main_page.py",
        "app/ui/services_page.py",
        "app/ui/service_detail_page.py",
        "app/api/routes/services.py",
        "app/api/routes/deployments.py",
    )
    for rel in files:
        source = (root / rel).read_text(encoding="utf-8")
        assert "app.state.docker" not in source, rel
        assert "app.state.discovery" not in source, rel
        assert "service_operations" in source or "get_service_operations" in source, rel
