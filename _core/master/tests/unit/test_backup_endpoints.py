"""Тесты HTTP API бэкапов через фасад ``BackupOperations`` (T1.5/T2.4).

Регрессия существующих endpoint-тестов + негативные сценарии ID-only
контракта: ``snapshot_not_found``, ``snapshot_deleted``,
``snapshot_service_mismatch`` (409), path traversal (400) — backend Kopia не
вызывается; успешные restore/delete/list с fake backend; аудит с principal.

T2.4: typed-маппинг всех ``OperationError.kind``/``KopiaOutcome.kind`` в
HTTP-коды (§4.4), lock-contention → 409, create не пишет запись при
невалидном ID, API не использует ``app.state.backup``.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.api.routes.backups import ERROR_HTTP_STATUS, _raise_for_error
from app.application.backup_operations import (
    OPERATION_ERROR_KINDS,
    BackupOperations,
    KopiaOutcome,
    KopiaOutcomeKind,
    OperationError,
    RestoreResult,
    SnapshotInfo,
)
from app.core.access import AccessGuard, AuthMode, Principal
from app.core.audit import AuditAction, AuditOutcome
from app.models.backup import BackupRecord
from app.services.kopia.locks import OperationLocks, service_key
from app.services.kopia.paths import ServicePathResolver

from .test_backup_operations import (
    PRINCIPAL,
    _FakeDiscovery,
    _FakeGateway,
    _MemoryRepository,
    _RecordingAuditSink,
    _Service,
    _record,
)


class _StubAuthProvider:
    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True
        self.tokens: list[str] = []

    async def authenticate(self, username: str, password: str):
        return None

    async def get_current_user(self, token: str):
        self.tokens.append(token)
        if token != "valid-token":
            return None
        return {
            "sub": "42",
            "username": "alice",
            "is_active": True,
            "roles": ["user"],
        }

    async def create_user(self, username: str, password: str, roles: list):
        return None


@pytest.fixture
def services_root(tmp_path, monkeypatch):
    from app.config import settings

    root = tmp_path / "services"
    root.mkdir()
    for visibility in ("public", "internal"):
        for name in ("demo", "other"):
            service_dir = root / visibility / name
            service_dir.mkdir(parents=True, exist_ok=True)
            (service_dir / "data.txt").write_text("payload", encoding="utf-8")
    monkeypatch.setattr(settings, "SERVICES_PATH", root)
    return root


@pytest.fixture
def api_context(services_root):
    """Реальный FastAPI app с изолированными state/guard/facade."""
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
        "backup",
        "backup_operations",
        "caddy",
    )
    saved_state = {
        key: (hasattr(app.state, key), getattr(app.state, key, None))
        for key in state_keys
    }

    provider = _StubAuthProvider()
    discovery = _FakeDiscovery(
        {
            "demo": _Service("demo"),
            "other": _Service("other"),
            "disabled": _Service("disabled", enabled=False),
        }
    )
    repository = _MemoryRepository(
        [
            _record("k123", service_name="demo"),
            _record("kdel", service_name="demo", status="deleted"),
        ]
    )
    gateway = _FakeGateway()
    audit_sink = _RecordingAuditSink()
    locks = OperationLocks(default_timeout_s=0.05)
    operations = BackupOperations(
        repository=repository,
        gateway=gateway,
        catalog=discovery,
        audit_sink=audit_sink,
        resolver=ServicePathResolver(services_root, services_root.parent / "_core"),
        locks=locks,
        lock_timeout_s=0.05,
    )
    legacy_backup = AsyncMock()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)

    security_module.auth_provider = provider
    app.state.auth_provider = provider
    app.state.access_guard = guard
    app.state.ui_auth_mode = AuthMode.REQUIRED
    app.state.discovery = discovery
    app.state.audit_sink = audit_sink
    app.state.backup = legacy_backup
    app.state.backup_operations = operations
    app.state.caddy = object()

    try:
        yield {
            "app": app,
            "provider": provider,
            "discovery": discovery,
            "repository": repository,
            "gateway": gateway,
            "audit_sink": audit_sink,
            "operations": operations,
            "locks": locks,
            "legacy_backup": legacy_backup,
            "guard": guard,
            "services_root": services_root,
        }
    finally:
        security_module.auth_provider = saved_provider
        for key, (existed, value) in saved_state.items():
            if existed:
                setattr(app.state, key, value)
            elif hasattr(app.state, key):
                delattr(app.state, key)


AUTH = {"Authorization": "Bearer valid-token"}


def _client(api_context):
    transport = httpx.ASGITransport(app=api_context["app"])
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


class TestBackupEndpoints:
    """Регрессия и новые проверки endpoint'ов бэкапов."""

    @pytest.mark.asyncio
    async def test_backup_endpoint_dry_run(self, api_context):
        """POST /api/backups/{svc}/backup с dry_run=true → 200, backend не создаёт снапшот."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/backup",
                headers=AUTH,
                json={"dry_run": True},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["dry_run"] is True
        assert data["snapshot_id"] == "dry-run"
        gateway = api_context["gateway"]
        assert ("dry_run_snapshot", "demo") in gateway.calls
        assert not any(call[0] == "create_snapshot" for call in gateway.calls)
        assert api_context["repository"].insert_calls == []
        assert api_context["legacy_backup"].method_calls == []

    @pytest.mark.asyncio
    async def test_backup_endpoint_backup_disabled(self, api_context):
        """POST /api/backups/{svc}/backup → 400, backup disabled (проверка сервером)."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/disabled/backup",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 400
        assert "disabled" in response.json()["detail"].lower()
        assert api_context["gateway"].calls == []
        assert api_context["legacy_backup"].method_calls == []

    @pytest.mark.asyncio
    async def test_backup_endpoint_service_not_found(self, api_context):
        """POST /api/backups/{svc}/backup → 404, сервис не найден."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/nonexistent/backup",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()
        assert api_context["gateway"].calls == []

    @pytest.mark.asyncio
    async def test_list_backups_success(self, api_context):
        """GET /api/backups/{svc} → 200, список записей без deleted."""
        async with _client(api_context) as client:
            response = await client.get("/api/backups/demo", headers=AUTH)

        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["snapshot_id"] == "k123"
        assert data[0]["service_name"] == "demo"
        assert data[0]["status"] == "created"
        assert data[0]["retention_days"] == 7

    @pytest.mark.asyncio
    async def test_list_backups_empty(self, api_context):
        """GET /api/backups/{svc} → 200, пустой список."""
        api_context["repository"].records.clear()
        async with _client(api_context) as client:
            response = await client.get("/api/backups/demo", headers=AUTH)

        assert response.status_code == 200
        assert response.json() == []

    @pytest.mark.asyncio
    async def test_list_backups_service_not_found(self, api_context):
        """GET /api/backups/{svc} → 404, сервис не найден."""
        async with _client(api_context) as client:
            response = await client.get("/api/backups/nonexistent", headers=AUTH)

        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()
        assert api_context["discovery"].get_service_calls == ["nonexistent"]

    @pytest.mark.asyncio
    async def test_restore_backup_with_force(self, api_context):
        """POST /api/backups/{svc}/restore/{id} {force:true} → 200, аудит principal."""
        expected_target = str(
            (api_context["services_root"] / "public" / "demo").resolve()
        )
        api_context["gateway"].restore_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RestoreResult(
                snapshot_id="k123",
                service="demo",
                target=expected_target,
                used_db_restore=True,
            ),
        )
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/restore/k123",
                headers=AUTH,
                json={"force": True},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["snapshot_id"] == "k123"
        assert data["target"] == expected_target
        gateway = api_context["gateway"]
        assert gateway.calls == [
            ("restore_snapshot", "k123", expected_target, "demo", True)
        ]
        event = api_context["audit_sink"].events[-1]
        assert event.action == AuditAction.BACKUP_RESTORE
        assert event.principal == PRINCIPAL
        assert event.object_id == "k123"
        assert event.service == "demo"
        assert event.outcome == AuditOutcome.OK

    @pytest.mark.asyncio
    async def test_restore_backup_snapshot_not_found(self, api_context):
        """POST /api/backups/{svc}/restore/{id} → 404, snapshot not found, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/restore/k404",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 404
        detail = response.json()["detail"].lower()
        assert "snapshot" in detail and "not found" in detail
        assert api_context["gateway"].calls == []
        assert api_context["audit_sink"].events[-1].outcome == AuditOutcome.NOT_FOUND

    @pytest.mark.asyncio
    async def test_restore_service_mismatch_returns_409_without_backend(self, api_context):
        """svc в пути не совпал с authoritative записью → 409, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/other/restore/k123",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 409
        assert "demo" in response.json()["detail"]
        assert api_context["gateway"].calls == []
        event = api_context["audit_sink"].events[-1]
        assert event.action == AuditAction.BACKUP_RESTORE
        assert event.outcome == AuditOutcome.DENIED
        assert event.error_code == "snapshot_service_mismatch"
        assert event.service == "demo"

    @pytest.mark.asyncio
    async def test_restore_deleted_returns_409_without_backend(self, api_context):
        """Restore по удалённой записи → 409 snapshot_deleted, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/restore/kdel",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 409
        assert api_context["gateway"].calls == []
        assert api_context["audit_sink"].events[-1].outcome == AuditOutcome.CONFLICT

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target", ["/etc/passwd", "/etc", "/projects/apps-service-opus/services/../etc"])
    async def test_restore_path_traversal_returns_400_without_backend(
        self, api_context, target
    ):
        """target вне SERVICES_PATH → 400, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/restore/k123",
                headers=AUTH,
                json={"target": target},
            )

        assert response.status_code == 400
        assert "target" in response.json()["detail"].lower()
        assert api_context["gateway"].calls == []

    @pytest.mark.asyncio
    async def test_restore_invalid_snapshot_id_returns_400(self, api_context):
        """Невалидный snapshot_id отклоняется до фасада/backend."""
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/restore/bad-id",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 400
        assert api_context["gateway"].calls == []

    @pytest.mark.asyncio
    async def test_delete_backup_success(self, api_context):
        """DELETE /api/backups/snapshot/{id} → 200, soft-delete + аудит."""
        async with _client(api_context) as client:
            response = await client.delete(
                "/api/backups/snapshot/k123",
                headers=AUTH,
            )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert data["snapshot_id"] == "k123"
        assert api_context["gateway"].calls == [("delete_snapshot", "k123")]
        record = api_context["repository"].records["k123"]
        assert record.status == "deleted"
        event = api_context["audit_sink"].events[-1]
        assert event.action == AuditAction.BACKUP_DELETE
        assert event.principal == PRINCIPAL
        assert event.object_id == "k123"
        assert event.outcome == AuditOutcome.OK

    @pytest.mark.asyncio
    async def test_delete_backup_not_found(self, api_context):
        """DELETE /api/backups/snapshot/{id} → 404, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.delete(
                "/api/backups/snapshot/k404",
                headers=AUTH,
            )

        assert response.status_code == 404
        detail = response.json()["detail"].lower()
        assert "snapshot" in detail and "not found" in detail
        assert api_context["gateway"].calls == []

    @pytest.mark.asyncio
    async def test_delete_deleted_returns_409_without_backend(self, api_context):
        """DELETE по уже удалённой записи → 409 snapshot_deleted, Kopia не вызван."""
        async with _client(api_context) as client:
            response = await client.delete(
                "/api/backups/snapshot/kdel",
                headers=AUTH,
            )

        assert response.status_code == 409
        assert api_context["gateway"].calls == []

    @pytest.mark.asyncio
    async def test_create_invalid_snapshot_id_returns_502_without_record(
        self, api_context
    ):
        """Невалидный ID от Kopia → 502 kopia_failed, BackupRecord не создаётся."""
        api_context["gateway"].create_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id="unknown",
                service="demo",
                timestamp=datetime.now(timezone.utc),
            ),
        )
        async with _client(api_context) as client:
            response = await client.post(
                "/api/backups/demo/backup",
                headers=AUTH,
                json={},
            )

        assert response.status_code == 502
        assert api_context["repository"].insert_calls == []
        assert api_context["legacy_backup"].method_calls == []
        event = api_context["audit_sink"].events[-1]
        assert event.action == AuditAction.BACKUP_CREATE
        assert event.outcome == AuditOutcome.FAILED
        assert event.error_code == "kopia_failed"

    @pytest.mark.asyncio
    async def test_lock_busy_returns_409_for_all_mutations(self, api_context):
        """Занятый lock сервиса → 409 operation_in_progress для create/restore/delete."""
        locks = api_context["locks"]
        async with locks.acquire([service_key("demo")], timeout_s=0):
            async with _client(api_context) as client:
                create_resp = await client.post(
                    "/api/backups/demo/backup",
                    headers=AUTH,
                    json={},
                )
                restore_resp = await client.post(
                    "/api/backups/demo/restore/k123",
                    headers=AUTH,
                    json={},
                )
                delete_resp = await client.delete(
                    "/api/backups/snapshot/k123",
                    headers=AUTH,
                )

        assert create_resp.status_code == 409
        assert restore_resp.status_code == 409
        assert delete_resp.status_code == 409
        assert api_context["gateway"].calls == []
        assert api_context["repository"].insert_calls == []
        events = api_context["audit_sink"].events
        assert [event.action for event in events] == [
            AuditAction.BACKUP_CREATE,
            AuditAction.BACKUP_RESTORE,
            AuditAction.BACKUP_DELETE,
        ]
        assert all(event.error_code == "operation_in_progress" for event in events)
        assert all(event.outcome == AuditOutcome.CONFLICT for event in events)


def test_error_kind_http_mapping_complete():
    """Таблица §4.4 покрывает все OperationError.kind и все KopiaOutcome.kind."""
    expected = {
        "invalid_value": 400,
        "path_traversal": 400,
        "backup_disabled": 400,
        "source_not_found": 400,
        "source_empty": 400,
        "service_not_found": 404,
        "snapshot_not_found": 404,
        "snapshot_deleted": 409,
        "snapshot_service_mismatch": 409,
        "operation_in_progress": 409,
        "cancelled": 409,
        "kopia_failed": 502,
        "not_configured": 503,
        "kopia_unavailable": 503,
        "timeout": 504,
        "failed": 500,
    }
    assert ERROR_HTTP_STATUS == expected

    outcome_kinds = {kind.value for kind in KopiaOutcomeKind} - {"ok"}
    assert outcome_kinds <= set(ERROR_HTTP_STATUS)
    assert set(OPERATION_ERROR_KINDS) <= set(ERROR_HTTP_STATUS)
    assert set(OPERATION_ERROR_KINDS) <= outcome_kinds | {
        "service_not_found",
        "backup_disabled",
        "snapshot_service_mismatch",
        "invalid_value",
        "failed",
    }

    for kind in set(OPERATION_ERROR_KINDS) | outcome_kinds:
        with pytest.raises(HTTPException) as exc:
            _raise_for_error(OperationError(kind=kind, reason="boom"))
        assert exc.value.status_code == ERROR_HTTP_STATUS[kind]

    with pytest.raises(HTTPException) as exc:
        _raise_for_error(OperationError(kind="something_unknown", reason="x"))
    assert exc.value.status_code == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [kind for kind in KopiaOutcomeKind if kind.value != "ok"],
    ids=lambda kind: kind.value,
)
async def test_create_gateway_outcome_kinds_map_to_http(api_context, kind):
    """Любой типизированный отказ gateway мапится в HTTP-код §4.4."""
    api_context["gateway"].create_outcome = KopiaOutcome(
        kind=kind,
        reason=f"{kind.value} failure",
    )
    async with _client(api_context) as client:
        response = await client.post(
            "/api/backups/demo/backup",
            headers=AUTH,
            json={},
        )

    assert response.status_code == ERROR_HTTP_STATUS[kind.value]
    assert api_context["repository"].insert_calls == []
    event = api_context["audit_sink"].events[-1]
    assert event.error_code == kind.value


def test_backup_route_does_not_access_manager_or_discovery_directly():
    root = Path(__file__).resolve().parents[2]
    for rel in ("app/api/routes/backups.py", "app/ui/backups_page.py"):
        source = (root / rel).read_text(encoding="utf-8")
        assert "backup_manager" not in source, rel
        assert "backup_data" not in source, rel
        assert "discovery" not in source, rel
        assert re.search(r"state\.backup(?!_operations)", source) is None, rel
        assert "backup_operations" in source, rel
