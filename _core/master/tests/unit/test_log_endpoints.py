"""Тесты логов: модели, LogOperations-фасад, API/UI авторизация (T1.4).

Включает:
- существующие проверки Pydantic-моделей логов;
- ``LogOperations``: чтение/поиск/экспорт, typed-ошибки, аудит ``logs.export``
  с ``Principal``;
- негативные HTTP-тесты без Bearer и в ``read_only`` на опасные операции
  (create/restore/delete/export), позитивный сценарий с обычным пользователем;
- статическую проверку, что ``api/routes/logs.py`` и ``ui/logs_page.py`` не
  обращаются к ``app.state.log_manager`` напрямую.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.log_operations import LogOperations, OperationError
from app.core.access import AccessDenied, AccessGuard, AuthMode, Principal, authorized_callback
from app.core.audit import AuditAction, AuditOutcome
from app.services.tail_spec import TailSpec


class TestSharedLogModels:
    """Тесты Pydantic моделей для логов, объединенные из других файлов."""

    def test_log_entry_response(self, base_log_entry_response_data):
        """Тест модели LogEntryResponse."""
        from app.api.routes.logs import LogEntryResponse

        required_fields = {
            "timestamp": base_log_entry_response_data["timestamp"],
            "level": base_log_entry_response_data["level"],
            "message": base_log_entry_response_data["message"]
        }
        
        from .test_model_utils import ModelTestFixture
        model_fixture = ModelTestFixture(LogEntryResponse, required_fields)
        entry = model_fixture.create_instance()
        
        assert model_fixture.validate_required_fields(entry)
        assert entry.timestamp == "2024-01-01T12:00:00+00:00"
        assert entry.level == "info"
        assert entry.message == "Test log message"

    def test_log_search_request(self):
        """Тест модели LogSearchRequest."""
        from app.api.routes.logs import LogSearchRequest

        request = LogSearchRequest(query="error", limit=100)
        assert request.query == "error"
        assert request.limit == 100

    def test_log_search_request_default_limit(self):
        """Тест дефолтного лимита LogSearchRequest."""
        from app.api.routes.logs import LogSearchRequest

        request = LogSearchRequest(query="test")
        assert request.limit == 50


# ──────────────────────────────────────────────
# LogOperations (contract/audit)
# ──────────────────────────────────────────────


class _FakeDiscovery:
    def __init__(self, services: dict[str, object] | None = None):
        self.services = services if services is not None else {"demo": SimpleNamespace(name="demo")}
        self.get_service_calls: list[str] = []

    def get_service(self, name: str):
        self.get_service_calls.append(name)
        return self.services.get(name)


class _FakeLogManager:
    def __init__(self, export_dir: Path):
        self.export_dir = export_dir
        self.calls: list[tuple] = []
        self.export_fail: Exception | None = None

    async def get_service_logs(self, service, tail=TailSpec.Lines(100), since=None, skip_cache=False):
        self.calls.append(("get_service_logs", service.name, tail, since, skip_cache))
        return ["line-1", "line-2"]

    async def search_logs(self, service, query, limit=50, case_sensitive=False, full_scan=False):
        self.calls.append(("search_logs", service.name, query, limit, case_sensitive, full_scan))
        return ["line-error"]

    async def get_log_stats(self, service, full_scan=False):
        self.calls.append(("get_log_stats", service.name, full_scan))
        return {"total_entries": 2}

    async def export_logs(self, service, tail=TailSpec.All, export_path=None):
        self.calls.append(("export_logs", service.name, tail))
        if self.export_fail is not None:
            raise self.export_fail
        path = self.export_dir / f"{service.name}_logs.txt"
        path.write_text("line-1\nline-2\n", encoding="utf-8")
        return path


class _RecordingAuditSink:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


@pytest.mark.asyncio
async def test_log_operations_get_search_stats_use_manager(tmp_path):
    discovery = _FakeDiscovery()
    manager = _FakeLogManager(tmp_path)
    ops = LogOperations(log_manager=manager, discovery=discovery, audit_sink=_RecordingAuditSink())

    result = await ops.get_logs(
        "demo",
        tail=TailSpec.Lines(10),
        since="2026-01-01T00:00:00+00:00",
    )
    assert result.is_ok
    assert result.ok == ["line-1", "line-2"]
    assert manager.calls[0] == (
        "get_service_logs",
        "demo",
        TailSpec.Lines(10),
        "2026-01-01T00:00:00+00:00",
        False,
    )

    default_tail = await ops.get_logs("demo")
    assert default_tail.is_ok
    assert manager.calls[-1][2] == TailSpec.Lines(100)

    all_tail = await ops.get_logs("demo", tail=TailSpec.All)
    assert all_tail.is_ok
    assert manager.calls[-1][2] == TailSpec.All

    invalid_tail = await ops.get_logs("demo", tail=0)  # type: ignore[arg-type]
    assert not invalid_tail.is_ok
    assert invalid_tail.error is not None
    assert invalid_tail.error.kind == "invalid_value"

    search = await ops.search_logs("demo", "error", limit=5)
    assert search.is_ok and search.ok == ["line-error"]

    stats = await ops.get_log_stats("demo")
    assert stats.is_ok and stats.ok == {"total_entries": 2}

    missing = await ops.get_logs("nope")
    assert not missing.is_ok
    assert missing.error == OperationError(
        kind="service_not_found",
        reason="Service not found",
        object_id="nope",
    )


@pytest.mark.asyncio
async def test_log_operations_export_writes_audit_with_principal(tmp_path):
    discovery = _FakeDiscovery()
    manager = _FakeLogManager(tmp_path)
    sink = _RecordingAuditSink()
    ops = LogOperations(log_manager=manager, discovery=discovery, audit_sink=sink)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin", roles=("user",))

    result = await ops.export_logs("demo", principal=principal)

    assert result.is_ok and result.ok is not None
    assert result.ok.read_text(encoding="utf-8") == "line-1\nline-2\n"
    assert ("export_logs", "demo", TailSpec.All) in manager.calls
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.action == AuditAction.LOGS_EXPORT
    assert event.principal == principal
    assert event.service == "demo"
    assert event.outcome == AuditOutcome.OK
    payload = json.loads(event.to_json())
    assert payload["action"] == "logs.export"
    assert payload["principal"]["username"] == "alice"
    assert payload["outcome"] == "ok"
    assert payload["service"] == "demo"


@pytest.mark.asyncio
async def test_log_operations_export_audits_failures_without_calling_manager_on_not_found(tmp_path):
    discovery = _FakeDiscovery()
    manager = _FakeLogManager(tmp_path)
    sink = _RecordingAuditSink()
    ops = LogOperations(log_manager=manager, discovery=discovery, audit_sink=sink)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin")

    missing = await ops.export_logs("nope", principal=principal)

    assert not missing.is_ok
    assert missing.error is not None and missing.error.kind == "service_not_found"
    assert manager.calls == []
    assert len(sink.events) == 1
    assert sink.events[0].action == AuditAction.LOGS_EXPORT
    assert sink.events[0].outcome == AuditOutcome.NOT_FOUND
    assert sink.events[0].principal == principal

    manager.export_fail = ValueError("Export path is not allowed")
    failed = await ops.export_logs("demo", principal=principal)
    assert not failed.is_ok
    assert failed.error is not None and failed.error.kind == "invalid_value"
    assert sink.events[-1].outcome == AuditOutcome.INVALID


@pytest.mark.asyncio
async def test_log_operations_export_accepts_positional_principal_compat(tmp_path):
    discovery = _FakeDiscovery()
    manager = _FakeLogManager(tmp_path)
    sink = _RecordingAuditSink()
    ops = LogOperations(log_manager=manager, discovery=discovery, audit_sink=sink)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin")

    result = await ops.export_logs("demo", principal)

    assert result.is_ok
    assert sink.events[-1].principal == principal
    assert manager.calls[-1] == ("export_logs", "demo", TailSpec.All)


@pytest.mark.asyncio
async def test_log_operations_export_passes_tail_spec(tmp_path):
    discovery = _FakeDiscovery()
    manager = _FakeLogManager(tmp_path)
    ops = LogOperations(log_manager=manager, discovery=discovery, audit_sink=_RecordingAuditSink())
    principal = Principal(user_id="42", username="alice", auth_provider="builtin")

    result = await ops.export_logs("demo", tail=TailSpec.Lines(50), principal=principal)

    assert result.is_ok
    assert manager.calls[-1] == ("export_logs", "demo", TailSpec.Lines(50))


# ──────────────────────────────────────────────
# HTTP API: негативные/позитивные сценарии
# ──────────────────────────────────────────────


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


class _ApiDiscovery(_FakeDiscovery):
    def validate_domain(self, domain: str):
        return False, None

    def get_allowed_domains(self) -> set[str]:
        return set()


@pytest.fixture
def configured_api(monkeypatch, tmp_path):
    """Реальный FastAPI app с изолированными state/guard/log_operations."""
    from app.main import app
    import app.core.security as security_module

    saved_provider = security_module.auth_provider
    state_keys = (
        "auth_provider",
        "access_guard",
        "audit_sink",
        "ui_auth_mode",
        "discovery",
        "log_manager",
        "log_operations",
        "backup",
        "caddy",
    )
    saved_state = {
        key: (hasattr(app.state, key), getattr(app.state, key, None))
        for key in state_keys
    }

    provider = _StubAuthProvider()
    discovery = _ApiDiscovery()
    log_manager = _FakeLogManager(tmp_path)
    audit_sink = _RecordingAuditSink()
    operations = LogOperations(
        log_manager=log_manager,
        discovery=discovery,
        audit_sink=audit_sink,
    )
    backup_manager = AsyncMock()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)

    security_module.auth_provider = provider
    app.state.auth_provider = provider
    app.state.access_guard = guard
    app.state.ui_auth_mode = AuthMode.REQUIRED
    app.state.discovery = discovery
    app.state.log_manager = log_manager
    app.state.log_operations = operations
    app.state.audit_sink = audit_sink
    app.state.backup = backup_manager
    app.state.caddy = object()

    try:
        yield {
            "app": app,
            "provider": provider,
            "discovery": discovery,
            "log_manager": log_manager,
            "audit_sink": audit_sink,
            "operations": operations,
            "backup": backup_manager,
            "guard": guard,
        }
    finally:
        security_module.auth_provider = saved_provider
        for key, (existed, value) in saved_state.items():
            if existed:
                setattr(app.state, key, value)
            elif hasattr(app.state, key):
                delattr(app.state, key)


@pytest.mark.asyncio
async def test_negative_http_mutations_require_bearer(configured_api):
    app = configured_api["app"]
    discovery = configured_api["discovery"]
    backup = configured_api["backup"]
    log_manager = configured_api["log_manager"]
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        requests = [
            ("POST", "/api/backups/demo/backup", {"json": {"dry_run": True}}),
            ("POST", "/api/backups/demo/restore/k123456789", None),
            ("DELETE", "/api/backups/snapshot/k123456789", None),
            ("GET", "/api/logs/service/demo/export", None),
        ]
        for method, path, kwargs in requests:
            response = await client.request(method, path, **(kwargs or {}))
            assert response.status_code == 401, (method, path)

    assert discovery.get_service_calls == []
    assert log_manager.calls == []
    assert backup.method_calls == []


@pytest.mark.asyncio
async def test_read_only_http_mutations_are_forbidden_with_valid_bearer(configured_api):
    app = configured_api["app"]
    provider = configured_api["provider"]
    discovery = configured_api["discovery"]
    backup = configured_api["backup"]
    log_manager = configured_api["log_manager"]
    app.state.access_guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        requests = [
            ("POST", "/api/backups/demo/backup", {"json": {"dry_run": True}}),
            ("POST", "/api/backups/demo/restore/k123456789", None),
            ("DELETE", "/api/backups/snapshot/k123456789", None),
            ("GET", "/api/logs/service/demo/export", None),
        ]
        for method, path, kwargs in requests:
            response = await client.request(method, path, headers=headers, **(kwargs or {}))
            assert response.status_code == 403, (method, path, response.text)

    assert discovery.get_service_calls == []
    assert log_manager.calls == []
    assert backup.method_calls == []
    assert configured_api["audit_sink"].events == []


@pytest.mark.asyncio
async def test_logs_api_uses_facade_and_export_audits_principal(configured_api):
    app = configured_api["app"]
    log_manager = configured_api["log_manager"]
    audit_sink = configured_api["audit_sink"]
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        logs = await client.get("/api/logs/service/demo", headers=headers)
        assert logs.status_code == 200
        assert logs.json() == ["line-1", "line-2"]

        searched = await client.post(
            "/api/logs/service/demo/search",
            headers=headers,
            json={"query": "error", "limit": 5},
        )
        assert searched.status_code == 200
        assert searched.json() == ["line-error"]

        exported = await client.get("/api/logs/service/demo/export", headers=headers)
        assert exported.status_code == 200
        assert "line-1" in exported.text

    assert ("get_service_logs", "demo", TailSpec.All, None, False) in log_manager.calls
    assert ("search_logs", "demo", "error", 5, False, False) in log_manager.calls
    assert ("export_logs", "demo", TailSpec.All) in log_manager.calls
    assert len(audit_sink.events) == 1
    event = audit_sink.events[0]
    assert event.action == AuditAction.LOGS_EXPORT
    assert event.principal == Principal(
        user_id="42",
        username="alice",
        auth_provider="builtin",
        roles=("user",),
    )
    assert event.outcome == AuditOutcome.OK
    assert event.service == "demo"


@pytest.mark.asyncio
async def test_logs_api_parses_tail_into_tail_spec(configured_api):
    app = configured_api["app"]
    log_manager = configured_api["log_manager"]
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        cases = [
            ("/api/logs/service/demo", TailSpec.All),
            ("/api/logs/service/demo?tail=all", TailSpec.All),
            ("/api/logs/service/demo?tail=1", TailSpec.Lines(1)),
            ("/api/logs/service/demo?tail=250", TailSpec.Lines(250)),
            ("/api/logs/service/demo?tail=250&since=2026-01-01T00:00:00%2B00:00", TailSpec.Lines(250)),
        ]
        for url, expected_tail in cases:
            response = await client.get(url, headers=headers)
            assert response.status_code == 200, (url, response.text)
            assert log_manager.calls[-1][0] == "get_service_logs"
            assert log_manager.calls[-1][1] == "demo"
            assert log_manager.calls[-1][2] == expected_tail

        calls_before = len(log_manager.calls)
        for raw_tail in ("0", "-1", "-100", "abc", "1.5", ""):
            response = await client.get(
                f"/api/logs/service/demo?tail={raw_tail}",
                headers=headers,
            )
            assert response.status_code == 400, (raw_tail, response.text)
        assert len(log_manager.calls) == calls_before


@pytest.mark.asyncio
async def test_logs_api_unknown_service_returns_404(configured_api):
    app = configured_api["app"]
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer valid-token"}

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/logs/service/missing", headers=headers)
        assert response.status_code == 404
        export_response = await client.get("/api/logs/service/missing/export", headers=headers)
        assert export_response.status_code == 404


# ──────────────────────────────────────────────
# UI logs_page: вызов фасада и аудит
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_logs_page_export_uses_facade_and_audits(configured_api, monkeypatch):
    from app.ui import logs_page as logs_page_module
    import app.core.access as access_module

    provider = configured_api["provider"]
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin", roles=("user",))
    client = SimpleNamespace(
        request=SimpleNamespace(
            session={"principal": principal.to_session_dict()},
            url=SimpleNamespace(path="/logs"),
        )
    )
    monkeypatch.setattr(access_module, "get_active_guard", lambda: guard)
    monkeypatch.setattr(access_module, "get_active_client", lambda: client)

    page = logs_page_module.LogsPage()
    page.service_select = SimpleNamespace(value="demo")
    downloaded: list[Path] = []
    notifications: list[tuple] = []
    monkeypatch.setattr(logs_page_module.ui, "download", lambda path: downloaded.append(path))
    monkeypatch.setattr(logs_page_module.ui, "notify", lambda *a, **kw: notifications.append((a, kw)))

    wrapped = authorized_callback(page._export_logs, mutation=True, guard=guard)
    await wrapped()

    audit_sink = configured_api["audit_sink"]
    assert len(audit_sink.events) == 1
    event = audit_sink.events[0]
    assert event.action == AuditAction.LOGS_EXPORT
    assert event.principal == principal
    assert event.outcome == AuditOutcome.OK
    assert ("export_logs", "demo", TailSpec.All) in configured_api["log_manager"].calls
    assert downloaded and downloaded[0].name == "demo_logs.txt"
    assert any("Экспорт завершён" in str(args) for args, _kw in notifications)


@pytest.mark.asyncio
async def test_logs_page_view_uses_tail_spec_lines_1000(configured_api, monkeypatch):
    from app.ui import logs_page as logs_page_module
    import app.core.access as access_module

    provider = configured_api["provider"]
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin", roles=("user",))
    client = SimpleNamespace(
        request=SimpleNamespace(
            session={"principal": principal.to_session_dict()},
            url=SimpleNamespace(path="/logs"),
        )
    )
    monkeypatch.setattr(access_module, "get_active_guard", lambda: guard)
    monkeypatch.setattr(access_module, "get_active_client", lambda: client)
    monkeypatch.setattr(logs_page_module.ui, "notify", lambda *a, **kw: None)

    page = logs_page_module.LogsPage()
    page.service_select = SimpleNamespace(value="demo")
    page.time_range_select = SimpleNamespace(value="1h")
    page.log_area = SimpleNamespace()
    page.loading_spinner = None
    page.export_button = None
    page.status_label = SimpleNamespace(set_text=lambda *_: None)
    page.period_label = SimpleNamespace(set_text=lambda *_: None)
    page._display_logs = lambda: None

    wrapped = authorized_callback(page._load_logs, mutation=False, guard=guard)
    await wrapped()

    calls = [
        call for call in configured_api["log_manager"].calls
        if call[0] == "get_service_logs"
    ]
    assert calls
    assert calls[-1][1] == "demo"
    assert calls[-1][2] == TailSpec.Lines(1000)
    assert calls[-1][3] is not None
    assert calls[-1][4] is False


@pytest.mark.asyncio
async def test_logs_page_export_callback_denied_in_read_only(configured_api, monkeypatch):
    from app.ui import logs_page as logs_page_module
    import app.core.access as access_module

    provider = configured_api["provider"]
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.READ_ONLY)
    principal = Principal(user_id="42", username="alice", auth_provider="builtin", roles=("user",))
    client = SimpleNamespace(
        request=SimpleNamespace(
            session={"principal": principal.to_session_dict()},
            url=SimpleNamespace(path="/logs"),
        )
    )
    monkeypatch.setattr(access_module, "get_active_guard", lambda: guard)
    monkeypatch.setattr(access_module, "get_active_client", lambda: client)
    page = logs_page_module.LogsPage()
    page.service_select = SimpleNamespace(value="demo")
    wrapped = authorized_callback(page._export_logs, mutation=True, guard=guard)

    with pytest.raises(AccessDenied) as exc_info:
        await wrapped()
    assert exc_info.value.status_code == 403
    assert configured_api["log_manager"].calls == []
    assert configured_api["audit_sink"].events == []


# ──────────────────────────────────────────────
# Статическая проверка: нет прямого log_manager в UI/API логов
# ──────────────────────────────────────────────


def test_logs_route_and_page_do_not_access_log_manager_directly():
    root = Path(__file__).resolve().parents[2]
    for rel in ("app/api/routes/logs.py", "app/ui/logs_page.py"):
        source = (root / rel).read_text(encoding="utf-8")
        assert "log_manager" not in source, rel

    page_source = (root / "app/ui/logs_page.py").read_text(encoding="utf-8")
    assert "log_operations" in page_source
    route_source = (root / "app/api/routes/logs.py").read_text(encoding="utf-8")
    assert "log_operations" in route_source
