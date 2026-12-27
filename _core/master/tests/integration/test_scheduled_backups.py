"""Интеграционные тесты scheduled path бэкапов (T2.6, B5/B7, ADR-005/ADR-006).

Сценарии на реальной временной SQLite-БД, синхронизированном из FS каталоге
(``ServiceConfigCatalog``) и fake Kopia gateway:

- fresh DB: startup ``scan_all()`` → ``catalog.sync()`` → scheduled-тик создаёт
  ``BackupRecord`` с ``retention_days`` из манифеста, retention вызывается с тем
  же значением, аудит пишется с principal ``scheduler``;
- existing DB с устаревшей строкой проекции: FS побеждает (``retention_days``/
  ``enabled``/``schedule`` из манифеста), старые ``BackupRecord`` сохраняются;
- удалённый из FS сервис удаляется из проекции и не планируется планировщиком.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.application.backup_operations import BackupOperations
from app.core.database import Base
from app.models.backup import BackupRecord
from app.models.service import (
    BackupConfig as BackupConfigRow,
    Service,
    ServiceType,
    ServiceVisibility,
)
from app.repositories.backup_repository import BackupRepository
from app.repositories.config_projection import ConfigProjection
from app.services.backup_scheduler import (
    ACTION_CREATED,
    SCHEDULER_PRINCIPAL,
    ScheduledBackupRunner,
)
from app.services.config_catalog import ServiceConfigCatalog
from app.services.discovery import ServiceDiscovery
from app.services.kopia import (
    KopiaOutcome,
    KopiaOutcomeKind,
    OperationLocks,
    RetentionReport,
    ServicePathResolver,
    SnapshotInfo,
)

UTC = timezone.utc


def dt(year: int = 2026, month: int = 1, day: int = 1, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def env_kopia(monkeypatch):
    """KOPIA env не заданы: ``backup.enabled`` декларативен (ADR-005 §1)."""
    for key in (
        "KOPIA_REPOSITORY",
        "KOPIA_REPOSITORY_PASSWORD",
        "KOPIA_SERVER_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def services_root(tmp_path):
    """Раскладка как в проде: ``<root>/services/{public,internal}`` + ``<root>/_core``."""
    root = tmp_path / "services"
    (root / "public").mkdir(parents=True)
    (root / "internal").mkdir()
    (tmp_path / "_core").mkdir()
    return root


@pytest.fixture
def sync_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'master.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


@pytest.fixture
async def async_session_factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'master.db'}",
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def catalog(sync_session_factory, services_root):
    """Каталог с единым резолвером (B4): core_root = services_root.parent/_core."""
    return ServiceConfigCatalog(
        ConfigProjection(sync_session_factory),
        services_root=services_root,
    )


@pytest.fixture
async def discovery(services_root, catalog):
    from unittest.mock import patch

    with patch.object(ServiceDiscovery, "_setup_watcher"):
        instance = ServiceDiscovery(str(services_root))
    instance.set_config_sync(catalog.sync)
    yield instance


@pytest.fixture(autouse=True)
def stub_docker_status(monkeypatch):
    monkeypatch.setattr(
        ServiceDiscovery,
        "_get_docker_status",
        AsyncMock(return_value="unknown"),
    )


def _write_service(
    services_root: Path,
    layout: str,
    name: str,
    *,
    retention_days: int = 14,
    schedule: str = "0 2 * * *",
    enabled: bool = True,
) -> Path:
    service_dir = services_root / layout / name
    service_dir.mkdir(parents=True, exist_ok=True)
    (service_dir / "data.txt").write_text("payload", encoding="utf-8")
    data = {
        "name": name,
        "display_name": f"Service {name}",
        "version": "1.0.0",
        "description": "scheduled integration",
        "visibility": layout,
        "tags": ["scheduled"],
        "routing": [
            {
                "type": "domain",
                "domain": f"{name}.example.com",
                "internal_port": 3000,
                "container_name": f"{name}-web",
            }
        ],
        "health": {
            "enabled": True,
            "endpoint": "/health",
            "interval": "30s",
            "timeout": "10s",
            "retries": 3,
        },
        "backup": {
            "enabled": enabled,
            "schedule": schedule,
            "retention_days": retention_days,
            "paths": ["./data.txt"],
            "databases": [],
        },
    }
    (service_dir / "service.yml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    return service_dir


class _RecordingAuditSink:
    def __init__(self) -> None:
        self.events = []

    def record(self, event) -> None:
        self.events.append(event)


class _FakeGateway:
    """Fake ``KopiaGateway``: детерминированные SnapshotInfo/RetentionReport."""

    def __init__(self) -> None:
        self.create_calls: list[tuple[str, str]] = []
        self.retention_calls: list[tuple[str, int]] = []
        self._counter = 0

    async def create_snapshot(self, service, source_path, tags=None, ctx=None):
        self.create_calls.append((service, str(source_path)))
        self._counter += 1
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id=f"ksnap{self._counter:03d}",
                service=service,
                timestamp=datetime(2026, 1, 1, 2, 0, tzinfo=UTC),
                size_bytes=128,
            ),
        )

    async def apply_retention(self, service, retention_days, ctx=None):
        self.retention_calls.append((service, retention_days))
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RetentionReport(service=service),
        )


async def _make_runner(
    catalog: ServiceConfigCatalog,
    services_root: Path,
    tmp_path: Path,
    async_session_factory,
) -> tuple[ScheduledBackupRunner, _FakeGateway, _RecordingAuditSink]:
    gateway = _FakeGateway()
    sink = _RecordingAuditSink()
    operations = BackupOperations(
        repository=BackupRepository(async_session_factory),
        gateway=gateway,
        catalog=catalog,
        resolver=ServicePathResolver(services_root),
        locks=OperationLocks(),
        audit_sink=sink,
    )
    runner = ScheduledBackupRunner(
        catalog=catalog,
        operations=operations,
        notifier=None,
    )
    return runner, gateway, sink


@pytest.mark.asyncio
async def test_fresh_db_scheduled_path_uses_manifest_retention(
    services_root, catalog, discovery, sync_session_factory, async_session_factory, tmp_path, env_kopia
):
    service_dir = _write_service(
        services_root, "public", "demo", retention_days=21, schedule="0 2 * * *"
    )
    await discovery.scan_all()
    config = catalog.get_service("demo")
    assert config is not None and config.backup is not None
    assert config.backup.enabled is True
    assert config.backup.retention_days == 21

    runner, gateway, sink = await _make_runner(
        catalog, services_root, tmp_path, async_session_factory
    )

    runner.run_tick(dt(2026, 1, 1, 1))
    await runner.wait_for_tasks(timeout=1.0)
    assert gateway.create_calls == []

    runner.run_tick(dt(2026, 1, 1, 2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    assert [outcome.action for outcome in outcomes] == [ACTION_CREATED]
    assert outcomes[0].retention_outcome == "ok"

    assert [call[0] for call in gateway.create_calls] == ["demo"]
    assert Path(gateway.create_calls[0][1]) == service_dir.resolve()
    assert gateway.retention_calls == [("demo", 21)]

    with sync_session_factory() as session:
        records = session.execute(select(BackupRecord)).scalars().all()
    assert len(records) == 1
    record = records[0]
    assert record.service_name == "demo"
    assert record.snapshot_id == "ksnap001"
    assert record.status == "created"
    assert record.retention_days == 21

    # Аудит create/retention с principal scheduler (фасад, не прямой вызов gateway).
    assert [event.action.value for event in sink.events] == [
        "backup.create",
        "backup.retention",
    ]
    assert all(event.principal == SCHEDULER_PRINCIPAL for event in sink.events)
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_success_at == dt(2026, 1, 1, 2)


@pytest.mark.asyncio
async def test_existing_db_stale_row_fs_wins_for_scheduled_path(
    services_root, catalog, discovery, sync_session_factory, async_session_factory, tmp_path, env_kopia
):
    # Устаревшая строка проекции: backup выключен, retention=3, cron 00:00.
    with sync_session_factory() as session:
        stale = Service(
            name="demo",
            display_name="Stale name",
            version="0.1.0",
            description="stale",
            type=ServiceType.DOCKER,
            visibility=ServiceVisibility.INTERNAL,
            tags=[],
        )
        session.add(stale)
        session.flush()
        session.add(
            BackupConfigRow(
                service_id=stale.id,
                enabled=False,
                schedule="0 0 * * *",
                retention=3,
                paths=[],
                databases=[],
            )
        )
        session.add(
            BackupRecord(
                service_name="demo",
                snapshot_id="kold123",
                status="created",
                created_at=datetime(2025, 1, 1, tzinfo=UTC),
                size_bytes=7,
                retention_days=3,
            )
        )
        session.commit()

    _write_service(
        services_root, "public", "demo", retention_days=30, schedule="0 2 * * *"
    )
    await discovery.scan_all()

    # FS побеждает существующую строку в проекции.
    config = catalog.get_service("demo")
    assert config is not None and config.backup is not None
    assert config.backup.enabled is True
    assert config.backup.retention_days == 30
    assert config.backup.schedule == "0 2 * * *"
    with sync_session_factory() as session:
        row = session.execute(select(BackupConfigRow)).scalar_one()
        assert row.enabled is True
        assert row.retention == 30

    runner, gateway, _sink = await _make_runner(
        catalog, services_root, tmp_path, async_session_factory
    )
    runner.run_tick(dt(2026, 1, 1, 1))
    await runner.wait_for_tasks(timeout=1.0)
    runner.run_tick(dt(2026, 1, 1, 2))
    await runner.wait_for_tasks(timeout=1.0)

    assert gateway.retention_calls == [("demo", 30)]
    with sync_session_factory() as session:
        records = {
            record.snapshot_id: record
            for record in session.execute(select(BackupRecord)).scalars().all()
        }
    assert set(records) == {"kold123", "ksnap001"}
    # Историческая запись не тронута, новая — с retention из манифеста.
    assert records["kold123"].retention_days == 3
    assert records["kold123"].status == "created"
    assert records["ksnap001"].retention_days == 30
    assert records["ksnap001"].status == "created"


@pytest.mark.asyncio
async def test_removed_service_not_scheduled_after_catalog_sync(
    services_root, catalog, discovery, sync_session_factory, async_session_factory, tmp_path, env_kopia
):
    _write_service(services_root, "public", "demo", retention_days=14)
    _write_service(services_root, "internal", "other", retention_days=9)
    await discovery.scan_all()
    assert set(catalog.services) == {"demo", "other"}

    runner, gateway, _sink = await _make_runner(
        catalog, services_root, tmp_path, async_session_factory
    )
    runner.run_tick(dt(2026, 1, 1, 1))
    await runner.wait_for_tasks(timeout=1.0)
    assert set(runner.state_store.names()) == {"demo", "other"}

    # Удаляем сервис с FS → scan_all синхронизирует проекцию.
    shutil.rmtree(services_root / "internal" / "other")
    await discovery.scan_all()
    assert catalog.get_service("other") is None
    assert set(catalog.services) == {"demo"}

    runner.run_tick(dt(2026, 1, 1, 2))
    await runner.wait_for_tasks(timeout=1.0)

    assert [call[0] for call in gateway.create_calls] == ["demo"]
    assert gateway.retention_calls == [("demo", 14)]
    assert runner.state_store.get("other") is None
    assert runner.state_store.get("demo") is not None
    with sync_session_factory() as session:
        records = session.execute(select(BackupRecord)).scalars().all()
    assert [record.service_name for record in records] == ["demo"]
    assert records[0].retention_days == 14
