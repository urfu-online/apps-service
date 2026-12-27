"""Тесты ``KopiaBackupManager`` как shim над ``KopiaGateway`` (T2.2).

Менеджер больше не собирает env/argv и не знает про скрипты/абсолютные пути:
create/restore/delete/retention делегируются gateway, источник и target
резолвит ``ServicePathResolver``. Проверяются legacy-ответы/исключения,
typing исходов и отсутствие собственного ``os.environ``/subprocess.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.backup import BackupRecord
from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.env_builder import build_argv
from app.services.kopia.gateway import KopiaCliGateway
from app.services.kopia.models import (
    DeleteResult,
    KopiaOutcome,
    KopiaOutcomeKind,
    RestoreResult,
    RetentionReport,
    SnapshotInfo,
)
from app.services.kopia.paths import PathTraversalError
from app.services.kopia.runner import RunResult
from app.services.kopia_backup_manager import KopiaBackupManager


class MockService:
    def __init__(
        self,
        name: str = "test-service",
        visibility: str = "public",
        enabled: bool = True,
        retention_days: int = 7,
    ):
        self.id = 1
        self.name = name
        self.visibility = SimpleNamespace(value=visibility)
        self.backup_config = SimpleNamespace(
            enabled=enabled, retention_days=retention_days
        )


class _RecordingRunner:
    def __init__(self, *results: RunResult):
        self.calls = []
        self._results = list(results)

    async def run(self, argv, env, timeout_s, cancel_event=None):
        self.calls.append(
            {
                "argv": [str(a) for a in argv],
                "env": dict(env) if env else {},
                "timeout_s": float(timeout_s),
                "cancel_event": cancel_event,
            }
        )
        if self._results:
            return self._results.pop(0)
        return RunResult(
            argv=tuple(str(a) for a in argv),
            returncode=0,
            stdout="",
            stderr_tail="",
            duration_s=0.01,
        )


class _FakeGateway:
    def __init__(self):
        self.calls = []
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.create_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id="k123456789",
                service="test-service",
                timestamp=now,
                size_bytes=1024,
            ),
        )
        self.restore_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RestoreResult(
                snapshot_id="k123",
                service="test-service",
                target="/tmp/target",
                used_db_restore=False,
            ),
        )
        self.delete_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=DeleteResult(snapshot_id="k123"),
        )
        self.retention_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RetentionReport(service="test-service"),
        )

    async def create_snapshot(self, service, source_path, tags=None, ctx=None):
        self.calls.append(("create_snapshot", service, Path(source_path), tags))
        return self.create_outcome

    async def restore_snapshot(
        self, snapshot_id, target, ctx=None, *, service=None, force=False
    ):
        self.calls.append(
            ("restore_snapshot", snapshot_id, Path(target), service, force)
        )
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

    async def dry_run_snapshot(self, service, source_path=None, **_kwargs):
        self.calls.append(("dry_run_snapshot", service, source_path))
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value={
                "command": "bash kopia_backup.sh --source src --service test-service",
                "argv": ["bash", "kopia_backup.sh"],
                "dry_run": True,
                "kopia_repository": "not set",
            },
        )


@pytest.fixture
def mock_db() -> MagicMock:
    db = MagicMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=mock_result)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


@pytest.fixture
def mock_notifier() -> MagicMock:
    n = MagicMock()
    n.send = AsyncMock()
    n.send_backup_completed = AsyncMock()
    n.send_backup_failed = AsyncMock()
    n.send_retention_pruned = AsyncMock()
    return n


@pytest.fixture
def layout(tmp_path):
    services_root = tmp_path / "services"
    core_root = tmp_path / "_core"
    scripts_root = tmp_path / "scripts"
    (services_root / "public" / "test-service").mkdir(parents=True)
    core_root.mkdir()
    scripts_root.mkdir()
    for name in ("kopia_backup.sh", "kopia_restore.sh"):
        (scripts_root / name).write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    service_dir = services_root / "public" / "test-service"
    (service_dir / "app.py").write_text("print('x')\n", encoding="utf-8")
    config = KopiaConnectionConfig(
        host="kopia-test",
        port=51516,
        user="admin",
        server_password="server-secret",
        repository_password="test-password",
        repository="filesystem:/repo",
        scripts_root=scripts_root,
        services_root=services_root,
        core_root=core_root,
        timeouts=KopiaTimeouts(
            create_s=10,
            restore_s=10,
            delete_s=10,
            retention_s=10,
            lock_timeout_s=2,
        ),
    )
    return SimpleNamespace(
        services_root=services_root,
        core_root=core_root,
        scripts_root=scripts_root,
        service_dir=service_dir,
        config=config,
    )


def _manager(mock_db, mock_notifier, config, gateway=None):
    return KopiaBackupManager(
        db=mock_db,
        notifier=mock_notifier,
        dry_run=bool(config.dry_run),
        config=config,
        gateway=gateway,
    )


def _service_result(service):
    result = MagicMock()
    result.scalar_one_or_none.return_value = service
    return result


def _record_result(record):
    result = MagicMock()
    result.scalar_one_or_none.return_value = record
    return result


# ── run_backup ─────────────────────────────────────────────────────────


class TestRunBackup:
    @pytest.mark.asyncio
    async def test_success_uses_gateway_and_saves_record(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService(retention_days=14)
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        result = await manager.run_backup("test-service")

        assert isinstance(result, BackupRecord)
        assert result.snapshot_id == "k123456789"
        assert result.service_name == "test-service"
        assert result.status == "created"
        assert result.size_bytes == 1024
        assert result.retention_days == 14
        assert gateway.calls == [
            ("create_snapshot", "test-service", layout.service_dir.resolve(), None)
        ]
        mock_db.add.assert_called_once_with(result)
        mock_db.commit.assert_awaited_once()
        mock_db.refresh.assert_awaited_once_with(result)
        mock_notifier.send_backup_completed.assert_awaited_once_with(
            "test-service", "k123456789", 1024
        )

    @pytest.mark.asyncio
    async def test_service_not_found(self, mock_db, mock_notifier, layout):
        mock_db.execute = AsyncMock(return_value=_service_result(None))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError, match="not found"):
            await manager.run_backup("bad")
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_backup_disabled(self, mock_db, mock_notifier, layout):
        service = MockService(enabled=False)
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError, match="disabled"):
            await manager.run_backup("test-service")
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_source_missing_and_empty_do_not_call_gateway(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService(name="missing")
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError):
            await manager.run_backup("missing")

        empty_dir = layout.services_root / "public" / "empty"
        empty_dir.mkdir(parents=True)
        service_empty = MockService(name="empty")
        mock_db.execute = AsyncMock(return_value=_service_result(service_empty))
        with pytest.raises(ValueError):
            await manager.run_backup("empty")
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_invalid_manifest_id_creates_no_record(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        gateway = _FakeGateway()
        gateway.create_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id="unknown",
                service="test-service",
                timestamp=datetime.now(timezone.utc),
                size_bytes=0,
            ),
        )
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(RuntimeError, match="manifest ID"):
            await manager.run_backup("test-service")
        mock_db.add.assert_not_called()
        mock_db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gateway_invalid_manifest_stdout_creates_no_record(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        runner = _RecordingRunner(
            RunResult(
                argv=("bash",),
                returncode=0,
                stdout="unknown\n",
                stderr_tail="",
                duration_s=0.01,
            )
        )
        gateway = KopiaCliGateway(layout.config, runner=runner)
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(RuntimeError):
            await manager.run_backup("test-service")
        mock_db.add.assert_not_called()
        assert len(runner.calls) == 1

    @pytest.mark.asyncio
    async def test_timeout_raises_runtime_error_and_no_record(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        gateway = _FakeGateway()
        gateway.create_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.TIMEOUT,
            reason="kopia create timed out after 10s",
            returncode=-15,
        )
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(RuntimeError, match="timed out"):
            await manager.run_backup("test-service")
        mock_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_dry_run_allows_empty_password_and_skips_subprocess(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        dry_config = KopiaConnectionConfig(
            host="kopia-test",
            port=51516,
            repository_password="",
            server_password="",
            scripts_root=layout.scripts_root,
            services_root=layout.services_root,
            core_root=layout.core_root,
            dry_run=True,
        )
        runner = _RecordingRunner()
        gateway = KopiaCliGateway(dry_config, runner=runner)
        manager = _manager(mock_db, mock_notifier, dry_config, gateway)

        result = await manager.run_backup("test-service")

        assert result.snapshot_id == "dry-run"
        assert runner.calls == []
        mock_db.add.assert_called_once()

    @pytest.mark.asyncio
    async def test_not_configured_does_not_crash_constructor(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        no_password = KopiaConnectionConfig(
            host="kopia-test",
            port=51516,
            repository_password="",
            server_password="",
            scripts_root=layout.scripts_root,
            services_root=layout.services_root,
            core_root=layout.core_root,
        )
        runner = _RecordingRunner()
        gateway = KopiaCliGateway(no_password, runner=runner)
        manager = _manager(mock_db, mock_notifier, no_password, gateway)

        with pytest.raises(RuntimeError, match="KOPIA_REPOSITORY_PASSWORD"):
            await manager.run_backup("test-service")
        assert runner.calls == []
        mock_db.add.assert_not_called()


# ── dry_run_backup ─────────────────────────────────────────────────────


class TestDryRunBackup:
    @pytest.mark.asyncio
    async def test_returns_dict_with_builder_command(
        self, mock_db, mock_notifier, layout
    ):
        service = MockService()
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        manager = _manager(mock_db, mock_notifier, layout.config)

        result = await manager.dry_run_backup("test-service")

        expected_argv = build_argv(
            "create",
            layout.config,
            source=layout.service_dir.resolve(),
            service="test-service",
        )
        assert result["dry_run"] is True
        assert result["backup_enabled"] is True
        assert result["file_count"] == 1
        assert result["command"] == " ".join(expected_argv)
        assert "--source" in result["command"]
        assert "--service" in result["command"]
        assert "test-password" not in result["command"]
        assert "/projects/apps-service-opus" not in result["command"]
        assert result["kopia_repository"] == "filesystem:/repo"

    @pytest.mark.asyncio
    async def test_not_found_and_disabled(self, mock_db, mock_notifier, layout):
        mock_db.execute = AsyncMock(return_value=_service_result(None))
        manager = _manager(mock_db, mock_notifier, layout.config)
        missing = await manager.dry_run_backup("bad")
        assert "error" in missing

        service = MockService(enabled=False)
        mock_db.execute = AsyncMock(return_value=_service_result(service))
        disabled = await manager.dry_run_backup("test-service")
        assert "error" in disabled


# ── enforce_retention ──────────────────────────────────────────────────


class TestEnforceRetention:
    @pytest.mark.asyncio
    async def test_dry_run_delegates_and_does_not_fail(
        self, mock_db, mock_notifier, layout
    ):
        dry_config = KopiaConnectionConfig(
            repository_password="x",
            scripts_root=layout.scripts_root,
            services_root=layout.services_root,
            core_root=layout.core_root,
            dry_run=True,
        )
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, dry_config, gateway)

        outcome = await manager.enforce_retention("test-service", 7)
        assert outcome.is_ok
        assert ("apply_retention", "test-service", 7) in gateway.calls

    @pytest.mark.asyncio
    async def test_delegates_to_gateway_and_returns_typed_report(
        self, mock_db, mock_notifier, layout
    ):
        snapshots_json = json.dumps(
            [
                {"id": "kOld1", "host": "test-service", "startTime": "2020-01-01T00:00:00Z"},
                {"id": "kNew1", "host": "test-service", "startTime": "2020-01-02T00:00:00Z"},
            ]
        )
        runner = _RecordingRunner(
            RunResult(
                argv=("kopia",),
                returncode=0,
                stdout=snapshots_json,
                stderr_tail="",
                duration_s=0.01,
            ),
            RunResult(
                argv=("kopia",),
                returncode=0,
                stdout="",
                stderr_tail="",
                duration_s=0.01,
            ),
        )
        gateway = KopiaCliGateway(layout.config, runner=runner)
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        outcome = await manager.enforce_retention("test-service", 7)

        assert outcome.is_ok
        report = outcome.value
        assert isinstance(report, RetentionReport)
        assert report.deleted_ids == ("kOld1",)
        assert report.kept_ids == ("kNew1",)
        assert report.failed_ids == ()
        # list + delete идут через gateway с connection env; policy-скрипт не вызывается
        assert len(runner.calls) == 2
        assert runner.calls[0]["argv"][:3] == ["kopia", "snapshot", "list"]
        assert runner.calls[1]["argv"][:4] == [
            "kopia",
            "snapshot",
            "delete",
            "kOld1",
        ]
        for call in runner.calls:
            assert call["env"]["KOPIA_HOST"] == "kopia-test"
            assert call["env"]["KOPIA_SERVER_PASSWORD"] == "server-secret"
            assert "server-secret" not in " ".join(call["argv"])
            assert "kopia_policy" not in " ".join(call["argv"])
        mock_notifier.send_retention_pruned.assert_awaited_once_with(
            "test-service", 7
        )

    @pytest.mark.asyncio
    async def test_gateway_failure_returns_typed_error_without_raising(
        self, mock_db, mock_notifier, layout
    ):
        runner = _RecordingRunner(
            RunResult(
                argv=("kopia",),
                returncode=1,
                stdout="",
                stderr_tail="Cannot connect to Kopia server",
                duration_s=0.01,
            )
        )
        gateway = KopiaCliGateway(layout.config, runner=runner)
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        outcome = await manager.enforce_retention("test-service", 7)

        assert not outcome.is_ok
        assert outcome.kind == KopiaOutcomeKind.KOPIA_UNAVAILABLE
        assert len(runner.calls) == 1
        mock_notifier.send.assert_awaited_once()


# ── list_snapshots ─────────────────────────────────────────────────────


class TestListSnapshots:
    @pytest.mark.asyncio
    async def test_returns_list(self, mock_db, mock_notifier, layout):
        record = MagicMock()
        record.snapshot_id = "k123"
        record.service_name = "test-service"
        record.status = "created"
        record.created_at = datetime.now(timezone.utc)
        record.size_bytes = 1024
        record.retention_days = 7
        result = MagicMock()
        result.scalars.return_value.all.return_value = [record]
        mock_db.execute = AsyncMock(return_value=result)
        manager = _manager(mock_db, mock_notifier, layout.config)

        rows = await manager.list_snapshots("test-service")

        assert isinstance(rows, list)
        assert len(rows) == 1
        assert rows[0]["snapshot_id"] == "k123"

    @pytest.mark.asyncio
    async def test_empty(self, mock_db, mock_notifier, layout):
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        mock_db.execute = AsyncMock(return_value=result)
        manager = _manager(mock_db, mock_notifier, layout.config)
        assert await manager.list_snapshots("test-service") == []


# ── restore_snapshot ───────────────────────────────────────────────────


class TestRestoreSnapshot:
    @pytest.mark.asyncio
    async def test_success_uses_resolved_default_target(
        self, mock_db, mock_notifier, layout
    ):
        record = MagicMock()
        record.snapshot_id = "k123"
        record.service_name = "test-service"
        record.status = "created"
        service = MockService()
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [record, service]
        mock_db.execute = AsyncMock(return_value=result)
        gateway = _FakeGateway()
        gateway.restore_outcome = KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RestoreResult(
                snapshot_id="k123",
                service="test-service",
                target=str(layout.service_dir.resolve()),
                used_db_restore=False,
            ),
        )
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        response = await manager.restore_snapshot("test-service", "k123")

        assert response["success"] is True
        assert response["target"] == str(layout.service_dir.resolve())
        assert gateway.calls == [
            (
                "restore_snapshot",
                "k123",
                layout.service_dir.resolve(),
                "test-service",
                False,
            )
        ]

    @pytest.mark.asyncio
    async def test_service_name_mismatch_rejected_without_gateway(
        self, mock_db, mock_notifier, layout
    ):
        record = MagicMock()
        record.snapshot_id = "k123"
        record.service_name = "other-service"
        record.status = "created"
        mock_db.execute = AsyncMock(return_value=_record_result(record))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError, match="belongs to service 'other-service'"):
            await manager.restore_snapshot("test-service", "k123")
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_deleted_record_rejected_without_gateway(
        self, mock_db, mock_notifier, layout
    ):
        record = MagicMock()
        record.snapshot_id = "k123"
        record.service_name = "test-service"
        record.status = "deleted"
        mock_db.execute = AsyncMock(return_value=_record_result(record))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError, match="is deleted"):
            await manager.restore_snapshot("test-service", "k123")
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_path_traversal_raises_without_gateway(
        self, mock_db, mock_notifier, layout
    ):
        record = MagicMock()
        record.snapshot_id = "k123"
        record.service_name = "test-service"
        record.status = "created"
        service = MockService()
        result = MagicMock()
        result.scalar_one_or_none.side_effect = [record, service]
        mock_db.execute = AsyncMock(return_value=result)
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(PathTraversalError, match="target must be under"):
            await manager.restore_snapshot(
                "test-service", "k123", target="/etc"
            )
        assert gateway.calls == []

    @pytest.mark.asyncio
    async def test_not_found(self, mock_db, mock_notifier, layout):
        mock_db.execute = AsyncMock(return_value=_record_result(None))
        manager = _manager(mock_db, mock_notifier, layout.config, _FakeGateway())

        with pytest.raises(ValueError, match="not found"):
            await manager.restore_snapshot("test-service", "k999")


# ── delete_snapshot ────────────────────────────────────────────────────


class TestDeleteSnapshot:
    @pytest.mark.asyncio
    async def test_success_uses_gateway(self, mock_db, mock_notifier, layout):
        record = MagicMock()
        record.snapshot_id = "k123"
        mock_db.execute = AsyncMock(return_value=_record_result(record))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        response = await manager.delete_snapshot("k123")

        assert response["success"] is True
        assert response["snapshot_id"] == "k123"
        assert gateway.calls == [("delete_snapshot", "k123")]
        mock_db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_not_found(self, mock_db, mock_notifier, layout):
        mock_db.execute = AsyncMock(return_value=_record_result(None))
        gateway = _FakeGateway()
        manager = _manager(mock_db, mock_notifier, layout.config, gateway)

        with pytest.raises(ValueError, match="not found"):
            await manager.delete_snapshot("k999")
        assert gateway.calls == []


# ── отсутствие собственной Kopia-логики ───────────────────────────────


def test_manager_has_no_os_environ_argv_subprocess_or_hardcoded_paths():
    source = (
        Path(__file__).resolve().parents[2]
        / "app"
        / "services"
        / "kopia_backup_manager.py"
    ).read_text(encoding="utf-8")
    for forbidden in (
        "os.environ",
        "os.getenv",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "import subprocess",
        "kopia_backup.sh",
        "kopia_restore.sh",
        "kopia_policy.sh",
        "--prune",
        "--keep-within",
        "/projects/apps-service-opus",
    ):
        assert forbidden not in source
