"""Тесты защиты от path traversal в restore (шаг 3 плана исправлений)."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _make_manager():
    from app.services.kopia_backup_manager import KopiaBackupManager

    mgr = MagicMock(spec=KopiaBackupManager)
    # используем реальный метод restore_snapshot
    mgr.restore_snapshot = KopiaBackupManager.restore_snapshot.__get__(mgr, KopiaBackupManager)
    mgr.db = AsyncMock()
    mgr.dry_run = False
    mgr.scripts_path = Path("/tmp/kopia-scripts")
    mgr.kopia_password = ""
    return mgr


async def _setup_existing_snapshot(mgr, service_name="myapp"):
    """Настраивает моки БД так, что снапшот и сервис существуют."""
    record = MagicMock()
    record.snapshot_id = "kabc123"
    record.service_name = service_name
    record.status = "created"
    service = MagicMock()
    service.name = service_name
    service.visibility.value = "public"
    service.backup_config.enabled = True

    async def fake_execute(stmt):
        res = MagicMock()
        s = str(stmt)
        if "backup_records" in s:
            res.scalar_one_or_none = MagicMock(return_value=record)
        else:
            res.scalar_one_or_none = MagicMock(return_value=service)
        return res

    mgr.db.execute = fake_execute
    return service


@pytest.mark.parametrize(
    "target",
    [
        "/etc",
        "/etc/passwd",
        "../../etc/passwd",
        "/projects/apps-service-opus/services/../etc",
    ],
)
async def test_restore_rejects_path_traversal(target):
    mgr = _make_manager()
    await _setup_existing_snapshot(mgr)

    with pytest.raises(ValueError, match="target must be under"):
        await mgr.restore_snapshot("myapp", "kabc123", target=target, force=True)


async def test_restore_accepts_valid_target():
    mgr = _make_manager()
    service = await _setup_existing_snapshot(mgr)

    valid = f"/projects/apps-service-opus/services/{service.visibility.value}/{service.name}"

    with patch("app.config.settings") as cfg, patch(
        "asyncio.create_subprocess_exec"
    ) as mock_exec, patch("os.path.exists", return_value=True):
        cfg.SERVICES_PATH = "/projects/apps-service-opus/services"
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"ok", b""))
        mock_exec.return_value = proc
        # скрипт должен существовать
        with patch.object(Path, "exists", return_value=True):
            result = await mgr.restore_snapshot(
                "myapp", "kabc123", target=valid, force=True
            )
    assert result["success"] is True


# ──────────────────────────────────────────────
# T1.5: path traversal на границе фасада BackupOperations
# ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "/etc",
        "/etc/passwd",
        "../../etc/passwd",
        "/projects/apps-service-opus/services/../etc",
    ],
)
async def test_backup_operations_restore_rejects_path_traversal_without_backend(
    target, tmp_path, monkeypatch
):
    """Фасад отклоняет target вне SERVICES_PATH до вызова gateway."""
    from app.application.backup_operations import BackupOperations
    from app.config import settings

    from .test_backup_operations import (
        PRINCIPAL,
        _FakeDiscovery,
        _FakeGateway,
        _MemoryRepository,
        _RecordingAuditSink,
        _record,
    )

    services_root = tmp_path / "services"
    services_root.mkdir()
    monkeypatch.setattr(settings, "SERVICES_PATH", services_root)

    repository = _MemoryRepository([_record("k123", service_name="demo")])
    gateway = _FakeGateway()
    audit_sink = _RecordingAuditSink()
    ops = BackupOperations(
        repository=repository,
        gateway=gateway,
        discovery=_FakeDiscovery(),
        audit_sink=audit_sink,
    )

    result = await ops.restore("k123", target=target, principal=PRINCIPAL)

    assert not result.is_ok
    assert result.error is not None
    assert result.error.kind == "path_traversal"
    assert gateway.calls == []
    assert audit_sink.events[-1].error_code == "path_traversal"
    # строка BackupRecord не изменена
    assert repository.records["k123"].status == "created"


@pytest.mark.asyncio
async def test_backup_operations_restore_accepts_target_under_services_root(
    tmp_path, monkeypatch
):
    """Явный target внутри SERVICES_PATH допускается и передаётся в gateway."""
    from app.application.backup_operations import BackupOperations
    from app.config import settings

    from .test_backup_operations import (
        PRINCIPAL,
        _FakeDiscovery,
        _FakeGateway,
        _MemoryRepository,
        _RecordingAuditSink,
        _record,
    )

    services_root = tmp_path / "services"
    services_root.mkdir()
    monkeypatch.setattr(settings, "SERVICES_PATH", services_root)
    valid_target = services_root / "public" / "demo" / "restore"

    repository = _MemoryRepository([_record("k123", service_name="demo")])
    gateway = _FakeGateway()
    ops = BackupOperations(
        repository=repository,
        gateway=gateway,
        discovery=_FakeDiscovery(),
        audit_sink=_RecordingAuditSink(),
    )

    result = await ops.restore("k123", target=str(valid_target), principal=PRINCIPAL)

    assert result.is_ok
    assert gateway.calls[0][0] == "restore_snapshot"
    assert gateway.calls[0][2] == str(valid_target.resolve())
