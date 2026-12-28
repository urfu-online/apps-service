"""Тесты фасада ``BackupOperations`` и ``BackupRepository`` (T1.5/T2.4, ADR-004/006).

Покрывают:
- authoritative ``BackupRecord`` при restore/delete, typed-ошибки
  ``snapshot_not_found``/``snapshot_deleted``/``snapshot_service_mismatch``;
- отсутствие вызова backend при негативных сценариях и path traversal;
- успешные restore/delete/list/create/retention с fake gateway;
- каталог/resolver/gateway/locks как финальный контракт фасада (T2.4):
  source из resolver (непустой), записи создаются только при валидном ID;
- lock-политику: contention → ``operation_in_progress``, timeout 0 для
  ``principal="scheduler"``, порядок service → snapshot;
- soft-delete (строка остаётся со ``status="deleted"``), фильтрацию ``deleted``;
- аудит мутаций ``AuditEvent`` с principal (outcome/error_code для всех исходов);
- короткоживущую сессию на операцию в ``BackupRepository`` (fake factory);
- UI-callbacks: негативные сценарии не вызывают backend, typed-сообщения.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.backup_operations import (
    OPERATION_ERROR_KINDS,
    BackupOperations,
    DeleteResult,
    KopiaOutcome,
    KopiaOutcomeKind,
    OperationError,
    RestoreResult,
    RetentionReport,
    SnapshotInfo,
)
from app.core.access import AccessGuard, AuthMode, Principal, authorized_callback
from app.core.audit import AuditAction, AuditOutcome
from app.models.backup import BackupRecord
from app.services.kopia.locks import OperationLocks, service_key, snapshot_key
from app.services.kopia.paths import ServicePathResolver


# ──────────────────────────────────────────────
# Fakes
# ──────────────────────────────────────────────


class _BackupConfig:
    def __init__(self, enabled: bool = True, retention_days: int = 7):
        self.enabled = enabled
        self.retention_days = retention_days


class _Service:
    def __init__(
        self,
        name: str = "demo",
        *,
        enabled: bool = True,
        retention_days: int = 7,
        visibility: str = "public",
        path: Path | None = None,
    ):
        self.name = name
        self.visibility = visibility
        self.backup = _BackupConfig(enabled=enabled, retention_days=retention_days)
        self.path = path


class _FakeDiscovery:
    def __init__(self, services: dict[str, object] | None = None):
        self.services = (
            services
            if services is not None
            else {"demo": _Service("demo"), "other": _Service("other")}
        )
        self.get_service_calls: list[str] = []

    def get_service(self, name: str):
        self.get_service_calls.append(name)
        return self.services.get(name)


class _MemoryRepository:
    """In-memory ``BackupRepository`` для фасадных тестов."""

    def __init__(self, records: list[BackupRecord] | None = None):
        self.records: dict[str, BackupRecord] = {
            record.snapshot_id: record for record in (records or [])
        }
        self.get_calls: list[str] = []
        self.insert_calls: list[BackupRecord] = []
        self.mark_deleted_calls: list[str] = []
        self.list_calls: list[tuple[str, bool]] = []

    async def get_by_snapshot(self, snapshot_id: str):
        self.get_calls.append(snapshot_id)
        return self.records.get(snapshot_id)

    async def insert(self, record: BackupRecord):
        self.insert_calls.append(record)
        self.records[record.snapshot_id] = record
        return record

    async def mark_deleted(self, snapshot_id: str) -> None:
        self.mark_deleted_calls.append(snapshot_id)
        record = self.records.get(snapshot_id)
        if record is not None:
            record.status = "deleted"

    async def list_for_service(self, service_name: str, include_deleted: bool = False):
        self.list_calls.append((service_name, include_deleted))
        records = [
            record
            for record in self.records.values()
            if record.service_name == service_name
        ]
        if not include_deleted:
            records = [record for record in records if record.status != "deleted"]
        return records


class _FakeGateway:
    """Fake ``KopiaGateway``: записывает вызовы, возвращает заданные исходы."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.create_outcome: KopiaOutcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id="k999999",
                service="demo",
                timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                size_bytes=42,
            ),
        )
        self.restore_outcome: KopiaOutcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RestoreResult(
                snapshot_id="k123",
                service="demo",
                target="/tmp/target",
            ),
        )
        self.delete_outcome: KopiaOutcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=DeleteResult(snapshot_id="k123"),
        )
        self.retention_outcome: KopiaOutcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RetentionReport(service="demo"),
        )
        self.dry_run_outcome: KopiaOutcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK, value={"dry_run": True}
        )

    async def create_snapshot(self, service, source_path, tags=None, ctx=None):
        self.calls.append(("create_snapshot", service, str(source_path), tags))
        return self.create_outcome

    async def dry_run_snapshot(self, service, source_path=None):
        self.calls.append(("dry_run_snapshot", service))
        return self.dry_run_outcome

    async def restore_snapshot(
        self, snapshot_id, target, ctx=None, *, service=None, force=False
    ):
        self.calls.append(("restore_snapshot", snapshot_id, str(target), service, force))
        return self.restore_outcome

    async def delete_snapshot(self, snapshot_id, ctx=None):
        self.calls.append(("delete_snapshot", snapshot_id))
        return self.delete_outcome

    async def list_snapshots(self, service, ctx=None):
        self.calls.append(("list_snapshots", service))
        return KopiaOutcome(kind=KopiaOutcomeKind.OK, value=[])

    async def apply_retention(self, service, retention_days, ctx=None):
        self.calls.append(("apply_retention", service, retention_days))
        return self.retention_outcome


class _RecordingAuditSink:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


def _record(
    snapshot_id: str = "k123",
    *,
    service_name: str = "demo",
    status: str = "created",
    retention_days: int = 7,
) -> BackupRecord:
    return BackupRecord(
        service_name=service_name,
        snapshot_id=snapshot_id,
        status=status,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        size_bytes=1024,
        retention_days=retention_days,
    )


PRINCIPAL = Principal(
    user_id="42",
    username="alice",
    auth_provider="builtin",
    roles=("user",),
)


@pytest.fixture
def services_root(tmp_path, monkeypatch):
    from app.config import settings

    root = tmp_path / "services"
    root.mkdir()
    monkeypatch.setattr(settings, "SERVICES_PATH", root)
    return root


def _ensure_service_sources(services_root: Path, services: dict[str, object]) -> None:
    """Создать непустые каталоги сервисов для ``ServicePathResolver``."""
    for name, service in services.items():
        visibility = getattr(service, "visibility", "public")
        if hasattr(visibility, "value"):
            visibility = visibility.value
        service_dir = (
            getattr(service, "path", None)
            if isinstance(getattr(service, "path", None), Path)
            else services_root / str(visibility or "public") / name
        )
        service_dir.mkdir(parents=True, exist_ok=True)
        (service_dir / "data.txt").write_text("payload", encoding="utf-8")


def _make_ops(
    services_root: Path,
    *,
    records: list[BackupRecord] | None = None,
    services: dict[str, object] | None = None,
    gateway=None,
    locks: OperationLocks | None = None,
    lock_timeout_s: float | None = None,
    create_sources: bool = True,
):
    repository = _MemoryRepository(records)
    gateway = gateway if gateway is not None else _FakeGateway()
    discovery = _FakeDiscovery(services)
    if create_sources:
        _ensure_service_sources(services_root, discovery.services)
    sink = _RecordingAuditSink()
    ops = BackupOperations(
        repository=repository,
        gateway=gateway,
        catalog=discovery,
        resolver=ServicePathResolver(
            services_root, services_root.parent / "_core"
        ),
        locks=locks,
        audit_sink=sink,
        lock_timeout_s=lock_timeout_s,
    )
    return ops, repository, gateway, discovery, sink


# ──────────────────────────────────────────────
# restore
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restore_success_uses_authoritative_record_and_audits(services_root):
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k123", service_name="demo")]
    )
    expected_target = str((services_root / "public" / "demo").resolve())
    gateway.restore_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=RestoreResult(
            snapshot_id="k123",
            service="demo",
            target=expected_target,
        ),
    )

    result = await ops.restore("k123", principal=PRINCIPAL)

    assert result.is_ok and result.ok is not None
    assert result.ok.snapshot_id == "k123"
    assert result.ok.service == "demo"
    assert result.ok.target == expected_target
    assert gateway.calls == [
        ("restore_snapshot", "k123", expected_target, "demo", False)
    ]
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.action == AuditAction.BACKUP_RESTORE
    assert event.principal == PRINCIPAL
    assert event.object_id == "k123"
    assert event.service == "demo"
    assert event.outcome == AuditOutcome.OK


@pytest.mark.asyncio
async def test_restore_force_passed_to_gateway(services_root):
    ops, _repository, gateway, _discovery, _sink = _make_ops(
        services_root, records=[_record("k123")]
    )
    target = services_root / "public" / "demo" / "restore-point"
    gateway.restore_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=RestoreResult(
            snapshot_id="k123",
            service="demo",
            target=str(target.resolve()),
            used_db_restore=True,
        ),
    )

    result = await ops.restore("k123", target=str(target), force=True, principal=PRINCIPAL)

    assert result.is_ok and result.ok is not None
    assert result.ok.used_db_restore is True
    assert gateway.calls[-1][4] is True


@pytest.mark.asyncio
async def test_restore_not_found_returns_typed_error_without_backend(services_root):
    ops, _repository, gateway, _discovery, sink = _make_ops(services_root, records=[])

    result = await ops.restore("k404", principal=PRINCIPAL)

    assert not result.is_ok
    assert result.error == OperationError(
        kind="snapshot_not_found",
        reason="Snapshot k404 not found",
        object_id="k404",
    )
    assert gateway.calls == []
    assert sink.events[-1].outcome == AuditOutcome.NOT_FOUND
    assert sink.events[-1].principal == PRINCIPAL


@pytest.mark.asyncio
async def test_restore_deleted_returns_snapshot_deleted_without_backend(services_root):
    ops, _repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k123", status="deleted")]
    )

    result = await ops.restore("k123", principal=PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None
    assert result.error.kind == "snapshot_deleted"
    assert result.error.object_id == "k123"
    assert gateway.calls == []
    assert sink.events[-1].outcome == AuditOutcome.CONFLICT


@pytest.mark.asyncio
async def test_restore_service_mismatch_rejected_without_backend(services_root):
    ops, _repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k123", service_name="demo")]
    )

    result = await ops.restore("k123", principal=PRINCIPAL, service_name="other")

    assert not result.is_ok
    assert result.error is not None
    assert result.error.kind == "snapshot_service_mismatch"
    assert result.error.object_id == "k123"
    assert "demo" in (result.error.reason or "")
    assert gateway.calls == []
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_RESTORE
    assert event.outcome == AuditOutcome.DENIED
    assert event.error_code == "snapshot_service_mismatch"
    assert event.service == "demo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    ["/etc", "/etc/passwd", "../../etc/passwd", "/projects/apps-service-opus/services/../etc"],
)
async def test_restore_path_traversal_rejected_without_backend(services_root, target):
    ops, _repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k123")]
    )

    result = await ops.restore("k123", target=target, principal=PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None
    assert result.error.kind == "path_traversal"
    assert gateway.calls == []
    assert sink.events[-1].outcome == AuditOutcome.INVALID


@pytest.mark.asyncio
async def test_restore_invalid_snapshot_id_rejected_without_lookup(services_root):
    ops, repository, gateway, _discovery, _sink = _make_ops(
        services_root, records=[_record("k123")]
    )

    result = await ops.restore("../../etc/passwd", principal=PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None and result.error.kind == "invalid_value"
    assert repository.get_calls == []
    assert gateway.calls == []


# ──────────────────────────────────────────────
# delete
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_success_soft_deletes_record_and_audits(services_root):
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k123")]
    )

    result = await ops.delete("k123", PRINCIPAL)

    assert result.is_ok and result.ok is not None
    assert result.ok == DeleteResult(snapshot_id="k123", already_deleted=False)
    assert gateway.calls == [("delete_snapshot", "k123")]
    assert repository.mark_deleted_calls == ["k123"]
    # soft-delete: строка остаётся со status="deleted"
    assert repository.records["k123"].status == "deleted"
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_DELETE
    assert event.principal == PRINCIPAL
    assert event.object_id == "k123"
    assert event.service == "demo"
    assert event.outcome == AuditOutcome.OK

    listed = await ops.list("demo", PRINCIPAL)
    assert listed.is_ok and listed.ok == []


@pytest.mark.asyncio
async def test_delete_not_found_and_already_deleted_no_backend(services_root):
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, records=[_record("k999", status="deleted")]
    )

    missing = await ops.delete("k404", PRINCIPAL)
    assert not missing.is_ok and missing.error is not None
    assert missing.error.kind == "snapshot_not_found"

    deleted = await ops.delete("k999", PRINCIPAL)
    assert not deleted.is_ok and deleted.error is not None
    assert deleted.error.kind == "snapshot_deleted"
    assert gateway.calls == []
    assert repository.mark_deleted_calls == []
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.NOT_FOUND,
        AuditOutcome.CONFLICT,
    ]


# ──────────────────────────────────────────────
# list / list_snapshots
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_and_list_snapshots_filter_deleted(services_root):
    ops, repository, _gateway, _discovery, _sink = _make_ops(
        services_root,
        records=[
            _record("k111", status="created"),
            _record("k222", status="deleted"),
        ],
    )

    listed = await ops.list("demo", PRINCIPAL)
    assert listed.is_ok and listed.ok is not None
    assert [record.snapshot_id for record in listed.ok] == ["k111"]
    assert repository.list_calls == [("demo", False)]

    snapshots = await ops.list_snapshots("demo", PRINCIPAL)
    assert snapshots.is_ok and snapshots.ok is not None
    assert [info.snapshot_id for info in snapshots.ok] == ["k111"]
    assert snapshots.ok[0].service == "demo"

    missing = await ops.list("missing", PRINCIPAL)
    assert not missing.is_ok and missing.error is not None
    assert missing.error.kind == "service_not_found"


# ──────────────────────────────────────────────
# create
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_inserts_record_and_audits(services_root):
    services = {"demo": _Service("demo", retention_days=14)}
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, services=services
    )

    result = await ops.create("demo", PRINCIPAL, dry_run=False)

    assert result.is_ok and result.ok is not None
    assert result.ok.snapshot_id == "k999999"
    assert result.ok.service_name == "demo"
    assert result.ok.status == "created"
    assert result.ok.retention_days == 14
    assert result.ok.size_bytes == 42
    assert len(repository.insert_calls) == 1
    assert gateway.calls[0][0] == "create_snapshot"
    assert gateway.calls[0][1] == "demo"
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_CREATE
    assert event.principal == PRINCIPAL
    assert event.object_id == "k999999"
    assert event.service == "demo"
    assert event.outcome == AuditOutcome.OK


@pytest.mark.asyncio
async def test_create_disabled_and_unknown_service_do_not_call_backend(services_root):
    services = {"demo": _Service("demo", enabled=False)}
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, services=services
    )

    disabled = await ops.create("demo", PRINCIPAL)
    assert not disabled.is_ok and disabled.error is not None
    assert disabled.error.kind == "backup_disabled"

    missing = await ops.create("missing", PRINCIPAL)
    assert not missing.is_ok and missing.error is not None
    assert missing.error.kind == "service_not_found"

    assert gateway.calls == []
    assert repository.insert_calls == []
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.INVALID,
        AuditOutcome.NOT_FOUND,
    ]


@pytest.mark.asyncio
async def test_manifest_backup_enabled_without_kopia_env_returns_not_configured(
    services_root, monkeypatch
):
    """B2: backup.enabled декларативен; отсутствие Kopia-конфига → typed not_configured."""
    from app.services.config_catalog import BackupServiceConfig, ServiceConfig
    from app.services.discovery import ServiceManifest
    from app.services.kopia.connection import KopiaConnectionConfig
    from app.services.kopia.gateway import KopiaCliGateway

    for key in (
        "KOPIA_REPOSITORY",
        "KOPIA_REPOSITORY_PASSWORD",
        "KOPIA_SERVER_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)

    manifest = ServiceManifest(
        name="demo",
        visibility="public",
        backup={"enabled": True, "retention_days": 14},
    )
    assert manifest.backup.enabled is True

    service = ServiceConfig(
        name=manifest.name,
        visibility=manifest.visibility,
        backup=BackupServiceConfig(
            enabled=manifest.backup.enabled,
            schedule=manifest.backup.schedule,
            retention_days=manifest.backup.retention_days,
            paths=tuple(manifest.backup.paths),
            databases=tuple(manifest.backup.databases),
        ),
    )
    assert service.backup is not None and service.backup.enabled is True

    gateway = KopiaCliGateway(
        KopiaConnectionConfig(
            repository_password="",
            services_root=services_root,
            core_root=services_root.parent / "_core",
        )
    )
    ops, repository, _gateway, _discovery, _sink = _make_ops(
        services_root, services={"demo": service}, gateway=gateway
    )

    result = await ops.create("demo", PRINCIPAL)

    assert not result.is_ok and result.error is not None
    assert result.error.kind == "not_configured"
    assert repository.insert_calls == []


@pytest.mark.asyncio
async def test_create_dry_run_does_not_insert_record(services_root):
    ops, repository, gateway, _discovery, _sink = _make_ops(services_root)

    result = await ops.create("demo", PRINCIPAL, dry_run=True)

    assert result.is_ok and result.ok is not None
    assert result.ok.snapshot_id == "dry-run"
    assert repository.insert_calls == []
    assert ("dry_run_snapshot", "demo") in gateway.calls
    assert not any(call[0] == "create_snapshot" for call in gateway.calls)


# ──────────────────────────────────────────────
# retention
# ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, 3651, -1, "7", True, 1.5])
async def test_retention_invalid_days_rejected_without_backend(services_root, days):
    ops, _repository, gateway, _discovery, sink = _make_ops(services_root)

    result = await ops.retention("demo", days, PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None and result.error.kind == "invalid_value"
    assert gateway.calls == []
    assert sink.events[-1].outcome == AuditOutcome.INVALID


@pytest.mark.asyncio
async def test_retention_unknown_service_rejected_without_backend(services_root):
    ops, _repository, gateway, _discovery, _sink = _make_ops(services_root)

    result = await ops.retention("missing", 7, PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None and result.error.kind == "service_not_found"
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_retention_applies_without_changing_config_and_audits(services_root):
    service = _Service("demo", retention_days=7)
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root,
        records=[_record("k111"), _record("k222")],
        services={"demo": service},
    )
    gateway.retention_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=RetentionReport(service="demo", deleted_ids=("k111",), kept_ids=("k222",)),
    )

    result = await ops.retention("demo", 30, PRINCIPAL)

    assert result.is_ok and result.ok is not None
    assert result.ok.deleted_ids == ("k111",)
    assert gateway.calls == [("apply_retention", "demo", 30)]
    # значение не меняет конфиг сервиса
    assert service.backup.retention_days == 7
    assert repository.records["k111"].status == "deleted"
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_RETENTION
    assert event.principal == PRINCIPAL
    assert event.object_id == "demo"
    assert event.service == "demo"
    assert event.outcome == AuditOutcome.OK


# ──────────────────────────────────────────────
# BackupRepository: сессия на операцию
# ──────────────────────────────────────────────


class _FakeResult:
    def __init__(self, scalar=None, rows=None):
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, scalar=None, rows=None):
        self.result = _FakeResult(scalar=scalar, rows=rows)
        self.entered = False
        self.closed = False
        self.added = []
        self.committed = False
        self.rolled_back = False
        self.refreshed = []
        self.statements = []

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    async def execute(self, statement):
        self.statements.append(statement)
        return self.result

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def refresh(self, obj):
        self.refreshed.append(obj)


class _FakeSessionFactory:
    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.calls = 0
        self.sessions: list[_FakeSession] = []

    def __call__(self):
        self.calls += 1
        config = self.script.pop(0) if self.script else {}
        session = _FakeSession(**config)
        self.sessions.append(session)
        return session


@pytest.mark.asyncio
async def test_backup_repository_opens_short_lived_session_per_operation():
    from app.repositories.backup_repository import BackupRepository

    record = _record("k111")
    factory = _FakeSessionFactory(
        [
            {"scalar": record},  # get_by_snapshot
            {"scalar": record},  # mark_deleted (select)
            {"rows": [record]},  # list_for_service
            {"scalar": None},  # get_by_snapshot (missing)
        ]
    )
    repository = BackupRepository(factory)

    assert await repository.get_by_snapshot("k111") is record
    await repository.mark_deleted("k111")
    assert record.status == "deleted"
    assert await repository.list_for_service("demo", include_deleted=False) == [record]
    assert await repository.get_by_snapshot("missing") is None

    assert factory.calls == 4
    assert len(factory.sessions) == 4
    assert all(session.entered and session.closed for session in factory.sessions)
    assert all(len(session.statements) == 1 for session in factory.sessions[:3])
    # репозиторий не хранит общий AsyncSession процесса
    assert set(vars(repository)) == {"_session_factory"}


@pytest.mark.asyncio
async def test_backup_repository_insert_commits_and_refreshes_in_own_session():
    from app.repositories.backup_repository import BackupRepository

    record = _record("k555")
    factory = _FakeSessionFactory([{}])
    repository = BackupRepository(factory)

    result = await repository.insert(record)

    assert result is record
    assert factory.calls == 1
    session = factory.sessions[0]
    assert session.added == [record]
    assert session.committed is True
    assert session.refreshed == [record]
    assert session.entered and session.closed


@pytest.mark.asyncio
async def test_facade_uses_new_repository_session_per_operation(services_root):
    """Фасад не держит сессию: каждый вызов репозитория — новая сессия."""
    from app.repositories.backup_repository import BackupRepository

    record = _record("k111")
    factory = _FakeSessionFactory(
        [
            {"scalar": None},  # create: get_by_snapshot
            {},  # create: insert
            {"rows": [record]},  # list
        ]
    )
    repository = BackupRepository(factory)
    ops = BackupOperations(
        repository=repository,
        gateway=_FakeGateway(),
        catalog=_FakeDiscovery(),
        resolver=ServicePathResolver(services_root, services_root.parent / "_core"),
    )
    _ensure_service_sources(services_root, _FakeDiscovery().services)

    created = await ops.create("demo", PRINCIPAL)
    listed = await ops.list("demo", PRINCIPAL)

    assert created.is_ok and created.ok is not None
    assert listed.is_ok and listed.ok == [record]
    assert factory.calls == 3
    assert len(factory.sessions) == 3
    assert len({id(session) for session in factory.sessions}) == 3
    assert all(session.entered and session.closed for session in factory.sessions)
    assert not any("session" in name for name in vars(ops))
    assert set(vars(repository)) == {"_session_factory"}


# ──────────────────────────────────────────────
# T2.4: финальный контракт фасада (catalog/resolver/gateway/locks)
# ──────────────────────────────────────────────


def test_temporary_manager_adapter_removed():
    import app.application.backup_operations as module

    assert not hasattr(module, "KopiaManagerGateway")
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "app/main.py",
        "app/api/routes/backups.py",
        "app/ui/backups_page.py",
    ):
        source = (root / rel).read_text(encoding="utf-8")
        assert "KopiaManagerGateway" not in source, rel


def test_main_di_uses_final_facade_without_shared_async_session():
    root = Path(__file__).resolve().parents[2]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "KopiaCliGateway" in source
    assert "ServicePathResolver" in source
    assert "OperationLocks" in source
    assert "BackupRepository(AsyncSessionLocal)" in source
    assert "async_session = AsyncSessionLocal()" not in source
    assert "app.state.backup =" not in source
    assert "state.backup.schedule_loop" not in source


@pytest.mark.asyncio
async def test_create_uses_resolver_source_and_ignores_invalid_id(services_root):
    """create: source из resolver; невалидный ID → ошибка без записи."""
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root,
        services={"demo": _Service("demo", retention_days=21)},
    )
    expected_source = str(
        (services_root / "public" / "demo").resolve()
    )
    gateway.create_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=SnapshotInfo(
            snapshot_id="unknown",
            service="demo",
            timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    result = await ops.create("demo", PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None and result.error.kind == "kopia_failed"
    assert gateway.calls[0][0] == "create_snapshot"
    assert gateway.calls[0][2] == expected_source
    assert repository.insert_calls == []
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_CREATE
    assert event.outcome == AuditOutcome.FAILED
    assert event.error_code == "kopia_failed"


@pytest.mark.asyncio
async def test_create_source_not_found_and_empty_rejected_without_gateway(
    services_root,
):
    empty_service = _Service("empty")
    empty_dir = services_root / "public" / "empty"
    empty_dir.mkdir(parents=True)
    ops, repository, gateway, discovery, sink = _make_ops(
        services_root,
        services={
            "demo": _Service("demo"),
            "empty": empty_service,
            "gone": _Service("gone"),
        },
        create_sources=False,
    )

    missing = await ops.create("gone", PRINCIPAL)
    assert not missing.is_ok and missing.error is not None
    assert missing.error.kind == "source_not_found"

    empty = await ops.create("empty", PRINCIPAL)
    assert not empty.is_ok and empty.error is not None
    assert empty.error.kind == "source_empty"

    assert gateway.calls == []
    assert repository.insert_calls == []
    assert [event.error_code for event in sink.events] == [
        "source_not_found",
        "source_empty",
    ]


@pytest.mark.asyncio
async def test_create_lock_busy_conflict_and_scheduler_timeout_zero(services_root):
    locks = OperationLocks(default_timeout_s=0.05)
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, locks=locks
    )

    async with locks.acquire([service_key("demo")]):
        busy = await ops.create("demo", PRINCIPAL)
        scheduler = await ops.create("demo", "scheduler")

    assert not busy.is_ok and busy.error is not None
    assert busy.error.kind == "operation_in_progress"
    assert not scheduler.is_ok and scheduler.error is not None
    assert scheduler.error.kind == "operation_in_progress"
    assert gateway.calls == []
    assert repository.insert_calls == []
    assert [event.action for event in sink.events] == [
        AuditAction.BACKUP_CREATE,
        AuditAction.BACKUP_CREATE,
    ]
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.CONFLICT,
        AuditOutcome.CONFLICT,
    ]
    assert [event.error_code for event in sink.events] == [
        "operation_in_progress",
        "operation_in_progress",
    ]
    assert sink.events[1].principal == "scheduler"

    # после освобождения лока create проходит
    ok = await ops.create("demo", PRINCIPAL)
    assert ok.is_ok and ok.ok is not None
    assert repository.insert_calls


@pytest.mark.asyncio
async def test_create_and_retention_serialize_on_service_lock(services_root):
    locks = OperationLocks(default_timeout_s=1.0)
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingGateway:
        async def create_snapshot(self, service, source_path, tags=None, ctx=None):
            started.set()
            await release.wait()
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=SnapshotInfo(
                    snapshot_id="k777",
                    service=service,
                    timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                ),
            )

        async def apply_retention(self, service, retention_days, ctx=None):
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=RetentionReport(service=service),
            )

    ops, _repository, _gateway, _discovery, _sink = _make_ops(
        services_root, gateway=_BlockingGateway(), locks=locks
    )
    create_task = asyncio.create_task(ops.create("demo", PRINCIPAL))
    await started.wait()
    retention_result = await ops.retention("demo", 30, PRINCIPAL)
    assert not retention_result.is_ok
    assert retention_result.error is not None
    assert retention_result.error.kind == "operation_in_progress"
    release.set()
    created = await create_task
    assert created.is_ok


@pytest.mark.asyncio
async def test_restore_and_delete_locks_and_delete_already_absent(services_root):
    locks = OperationLocks(default_timeout_s=0.05)
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root,
        records=[_record("k123"), _record("k456")],
        locks=locks,
    )
    gateway.delete_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.SNAPSHOT_DELETED,
        value=DeleteResult(snapshot_id="k456", already_deleted=True),
    )

    async with locks.acquire([snapshot_key("k123")]):
        busy_restore = await ops.restore("k123", principal=PRINCIPAL)
        busy_delete = await ops.delete("k123", PRINCIPAL)
    assert busy_restore.error is not None
    assert busy_restore.error.kind == "operation_in_progress"
    assert busy_delete.error is not None
    assert busy_delete.error.kind == "operation_in_progress"
    assert gateway.calls == []

    deleted = await ops.delete("k456", PRINCIPAL)
    assert deleted.is_ok and deleted.ok is not None
    assert deleted.ok.already_deleted is True
    assert repository.records["k456"].status == "deleted"
    assert sink.events[-1].action == AuditAction.BACKUP_DELETE
    assert sink.events[-1].outcome == AuditOutcome.OK


@pytest.mark.asyncio
async def test_retention_marks_deleted_on_partial_failure_and_audits(services_root):
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root,
        records=[_record("k111"), _record("k222"), _record("k333")],
        services={"demo": _Service("demo", retention_days=7)},
    )
    gateway.retention_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.KOPIA_FAILED,
        reason="retention partially failed",
        value=RetentionReport(
            service="demo",
            deleted_ids=("k111",),
            kept_ids=("k333",),
            failed_ids=("k222",),
        ),
    )

    result = await ops.retention("demo", 30, PRINCIPAL)

    assert not result.is_ok and result.error is not None
    assert result.error.kind == "kopia_failed"
    assert repository.records["k111"].status == "deleted"
    assert repository.records["k222"].status == "created"
    assert repository.records["k333"].status == "created"
    event = sink.events[-1]
    assert event.action == AuditAction.BACKUP_RETENTION
    assert event.outcome == AuditOutcome.FAILED
    assert event.error_code == "kopia_failed"
    assert gateway.calls == [("apply_retention", "demo", 30)]


@pytest.mark.asyncio
async def test_retention_lock_busy_scheduler_and_ui(services_root):
    locks = OperationLocks(default_timeout_s=0.05)
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root, locks=locks
    )

    async with locks.acquire([service_key("demo")]):
        ui_result = await ops.retention("demo", 30, PRINCIPAL)
        scheduler_result = await ops.retention("demo", 30, "scheduler")

    assert ui_result.error is not None
    assert ui_result.error.kind == "operation_in_progress"
    assert scheduler_result.error is not None
    assert scheduler_result.error.kind == "operation_in_progress"
    assert gateway.calls == []
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.CONFLICT,
        AuditOutcome.CONFLICT,
    ]


@pytest.mark.asyncio
async def test_audit_records_all_mutations_fields(services_root):
    """Каждая мутация пишет principal/action/object/outcome/error_code."""
    ops, repository, gateway, _discovery, sink = _make_ops(
        services_root,
        records=[_record("k123")],
        services={"demo": _Service("demo")},
    )
    gateway.restore_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=RestoreResult(
            snapshot_id="k123",
            service="demo",
            target=str((services_root / "public" / "demo").resolve()),
        ),
    )

    create_result = await ops.create("demo", PRINCIPAL)
    assert create_result.is_ok
    new_snapshot = create_result.ok.snapshot_id
    restore_result = await ops.restore("k123", principal=PRINCIPAL)
    assert restore_result.is_ok
    delete_result = await ops.delete(new_snapshot, PRINCIPAL)
    assert delete_result.is_ok
    retention_result = await ops.retention("demo", 7, PRINCIPAL)
    assert retention_result.is_ok

    actions = [event.action for event in sink.events]
    assert actions == [
        AuditAction.BACKUP_CREATE,
        AuditAction.BACKUP_RESTORE,
        AuditAction.BACKUP_DELETE,
        AuditAction.BACKUP_RETENTION,
    ]
    for event in sink.events:
        data = event.to_dict()
        assert data["principal"]["username"] == "alice"
        assert data["action"]
        assert data["object_id"]
        assert data["outcome"] == "ok"
        assert "error_code" in data
        assert "password" not in data
        assert PRINCIPAL.username not in (data.get("error_code") or "")


def test_real_audit_sink_does_not_log_secrets(caplog):
    """AuditSink пишет JSON без секретов/паролей."""
    from app.core.audit import AuditEvent, AuditSink

    sink = AuditSink()
    with caplog.at_level("INFO", logger="master.audit"):
        sink.record(
            AuditEvent(
                principal=PRINCIPAL,
                action=AuditAction.BACKUP_CREATE,
                object_id="k123",
                service="demo",
                outcome=AuditOutcome.FAILED,
                error_code="kopia_failed",
            )
        )
    line = caplog.records[-1].message
    assert "k123" in line
    assert "kopia_failed" in line
    assert "password" not in line.lower()


# ──────────────────────────────────────────────
# UI callbacks: negative cases не вызывают backend
# ──────────────────────────────────────────────


class _StubAuthProvider:
    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True

    async def authenticate(self, username, password):
        return None

    async def get_current_user(self, token):
        return None

    async def create_user(self, username, password, roles):
        return None


def _principal_dict() -> dict:
    return {
        "user_id": "42",
        "username": "alice",
        "auth_provider": "builtin",
        "roles": ["user"],
    }


def _ui_client(path: str = "/backups"):
    request = SimpleNamespace(
        session={"principal": _principal_dict()},
        url=SimpleNamespace(path=path),
    )
    return SimpleNamespace(request=request)


@pytest.fixture
def ui_backups_context(services_root, monkeypatch):
    from app.main import app
    import app.core.access as access_module
    from app.ui import backups_page as backups_page_module

    guard = AccessGuard(auth_provider=_StubAuthProvider(), auth_mode=AuthMode.REQUIRED)
    monkeypatch.setattr(access_module, "get_active_guard", lambda: guard)
    monkeypatch.setattr(access_module, "get_active_client", lambda: _ui_client())

    notifications: list[tuple] = []
    monkeypatch.setattr(
        backups_page_module.ui,
        "notify",
        lambda *args, **kwargs: notifications.append((args, kwargs)),
    )

    ops, repository, gateway, discovery, sink = _make_ops(
        services_root,
        records=[
            _record("k123", service_name="demo"),
            _record("kdel", service_name="demo", status="deleted"),
        ],
        services={"demo": _Service("demo"), "other": _Service("other")},
    )
    monkeypatch.setattr(app.state, "backup_operations", ops, raising=False)

    page = backups_page_module.BackupsPage()
    page.selected_service = "demo"
    page._load_backups = AsyncMock()
    dialog = SimpleNamespace(close=lambda: None)
    return {
        "page": page,
        "dialog": dialog,
        "ops": ops,
        "repository": repository,
        "gateway": gateway,
        "sink": sink,
        "guard": guard,
        "notifications": notifications,
    }


@pytest.mark.asyncio
async def test_ui_restore_service_mismatch_does_not_call_backend(ui_backups_context):
    page = ui_backups_context["page"]
    gateway = ui_backups_context["gateway"]
    sink = ui_backups_context["sink"]
    dialog = ui_backups_context["dialog"]
    # таблица открыта для другого сервиса, событие с чужим snapshot_id
    page.selected_service = "other"

    wrapped = authorized_callback(
        page._restore_backup,
        mutation=True,
        guard=ui_backups_context["guard"],
    )
    await wrapped("k123", None, False, dialog)

    assert gateway.calls == []
    assert sink.events[-1].action == AuditAction.BACKUP_RESTORE
    assert sink.events[-1].outcome == AuditOutcome.DENIED
    assert sink.events[-1].service == "demo"
    assert ui_backups_context["notifications"]


@pytest.mark.asyncio
async def test_ui_restore_not_found_and_deleted_do_not_call_backend(ui_backups_context):
    page = ui_backups_context["page"]
    gateway = ui_backups_context["gateway"]
    sink = ui_backups_context["sink"]
    dialog = ui_backups_context["dialog"]
    wrapped = authorized_callback(
        page._restore_backup,
        mutation=True,
        guard=ui_backups_context["guard"],
    )

    await wrapped("k404", None, False, dialog)
    await wrapped("kdel", None, False, dialog)

    assert gateway.calls == []
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.NOT_FOUND,
        AuditOutcome.CONFLICT,
    ]


@pytest.mark.asyncio
async def test_ui_delete_deleted_and_not_found_do_not_call_backend(ui_backups_context):
    page = ui_backups_context["page"]
    gateway = ui_backups_context["gateway"]
    sink = ui_backups_context["sink"]
    dialog = ui_backups_context["dialog"]
    wrapped = authorized_callback(
        page._delete_backup,
        mutation=True,
        guard=ui_backups_context["guard"],
    )

    await wrapped("k404", dialog)
    await wrapped("kdel", dialog)

    assert gateway.calls == []
    assert [event.outcome for event in sink.events] == [
        AuditOutcome.NOT_FOUND,
        AuditOutcome.CONFLICT,
    ]


@pytest.mark.asyncio
async def test_ui_successful_restore_and_delete_use_facade_and_audit(
    ui_backups_context, services_root
):
    page = ui_backups_context["page"]
    gateway = ui_backups_context["gateway"]
    sink = ui_backups_context["sink"]
    repository = ui_backups_context["repository"]
    dialog = ui_backups_context["dialog"]
    gateway.restore_outcome = KopiaOutcome(
        kind=KopiaOutcomeKind.OK,
        value=RestoreResult(
            snapshot_id="k123",
            service="demo",
            target=str((services_root / "public" / "demo").resolve()),
        ),
    )

    restore = authorized_callback(
        page._restore_backup,
        mutation=True,
        guard=ui_backups_context["guard"],
    )
    await restore("k123", None, False, dialog)
    assert gateway.calls[-1][0] == "restore_snapshot"
    assert sink.events[-1].action == AuditAction.BACKUP_RESTORE
    assert sink.events[-1].outcome == AuditOutcome.OK
    assert sink.events[-1].principal == PRINCIPAL

    delete = authorized_callback(
        page._delete_backup,
        mutation=True,
        guard=ui_backups_context["guard"],
    )
    await delete("k123", dialog)
    assert gateway.calls[-1] == ("delete_snapshot", "k123")
    assert repository.records["k123"].status == "deleted"
    assert sink.events[-1].action == AuditAction.BACKUP_DELETE
    assert sink.events[-1].outcome == AuditOutcome.OK


def test_ui_backups_page_has_no_backup_data_or_direct_manager_access():
    root = Path(__file__).resolve().parents[2]
    source = (root / "app" / "ui" / "backups_page.py").read_text(encoding="utf-8")
    assert "backup_data" not in source
    assert "backup_manager" not in source
    assert "discovery" not in source
    assert re.search(r"state\.backup(?!_operations)", source) is None
    assert "backup_operations" in source
    assert "props.row.snapshot_id" in source


@pytest.mark.parametrize("kind", sorted(OPERATION_ERROR_KINDS))
def test_ui_error_message_covers_all_operation_error_kinds(kind):
    from app.ui.backups_page import _error_message

    message = _error_message(OperationError(kind=kind, reason="raw-reason"))
    assert message
    assert message != "raw-reason"
    assert message != kind


def test_ui_error_message_fallback_for_unknown_kind():
    from app.ui.backups_page import _error_message

    assert _error_message(None) == "неизвестная ошибка"
    assert _error_message(OperationError(kind="mystery", reason="причина")) == "причина"
