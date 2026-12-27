"""T2.1 (интеграционные): backfill/reconciliation SQL-проекции из FS (ADR-005).

Сценарии спеки §6.2 на реальной раскладке ``services/{public,internal}`` и
реальной SQLite-БД:
- fresh DB: startup ``scan_all()`` → ``catalog.sync()`` заполняет проекцию;
  фасад находит сервис без ручных SQL-строк;
- existing DB с расходящейся строкой: перезапись FS + warning, idempotent;
- сервис, удалённый с FS: удалён из проекции, ``backup_records`` сохранены;
- ошибка транзакции: rollback, прежняя проекция сохранена, ошибка в readiness;
- watch-trigger: ``watch_services_changes`` → ``scan_all()`` → sync → Caddy.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.backup import BackupRecord
from app.models.service import (
    BackupConfig as BackupConfigRow,
    RoutingConfig as RoutingConfigRow,
    Service,
    ServiceType,
    ServiceVisibility,
)
from app.repositories.config_projection import ConfigProjection
from app.services.config_catalog import ServiceConfigCatalog, SyncReport
from app.services.discovery import ServiceDiscovery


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
def session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'master.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


@pytest.fixture
def catalog(session_factory, services_root):
    return ServiceConfigCatalog(
        ConfigProjection(session_factory),
        services_root=services_root,
    )


@pytest_asyncio.fixture
async def discovery(services_root, catalog):
    from unittest.mock import patch

    with patch.object(ServiceDiscovery, "_setup_watcher"):
        instance = ServiceDiscovery(str(services_root))
    instance.set_config_sync(catalog.sync)
    return instance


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
    enabled: bool = True,
) -> Path:
    service_dir = services_root / layout / name
    service_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "name": name,
        "display_name": f"Service {name}",
        "version": "1.0.0",
        "description": "integration",
        "visibility": layout,
        "tags": ["integration"],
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
            "schedule": "0 3 * * *",
            "retention_days": retention_days,
            "paths": ["/data"],
            "databases": [],
        },
    }
    (service_dir / "service.yml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    return service_dir


async def test_fresh_db_startup_scan_sync_populates_projection(
    services_root, catalog, discovery, session_factory, env_kopia
):
    _write_service(services_root, "public", "demo", retention_days=14)

    await discovery.scan_all()

    assert catalog.last_sync_error is None
    assert catalog.last_sync_report == SyncReport(
        created=1, updated=0, deleted=0, unchanged=0
    )
    config = catalog.get_service("demo")
    assert config is not None
    assert config.visibility == "public"
    assert config.path == services_root / "public" / "demo"
    assert config.backup.enabled is True
    assert config.backup.retention_days == 14
    assert [r.type for r in config.routing] == ["domain"]

    with session_factory() as session:
        svc = session.execute(select(Service)).scalar_one()
        assert svc.name == "demo"
        assert svc.visibility == ServiceVisibility.PUBLIC
        assert svc.type == ServiceType.DOCKER_COMPOSE
        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.retention == 14
        assert backup.enabled is True
        routes = session.execute(select(RoutingConfigRow)).scalars().all()
        assert len(routes) == 1

    # Операции фасада находят сервис через каталог без ручных SQL-строк.
    from app.application.backup_operations import BackupOperations

    ops = BackupOperations(
        repository=None, gateway=None, discovery=catalog, audit_sink=None
    )
    result = await ops.create("demo", principal=None, dry_run=True)
    assert result.is_ok
    assert result.ok.retention_days == 14


async def test_core_service_scanned_as_core_with_path_from_core_root(
    tmp_path, services_root, catalog, discovery, session_factory, env_kopia
):
    """B4: ``_core`` — sibling ``services/``; core-сервис синхронизируется и
    разрешён единым резолвером (backup enabled, source под core_root)."""
    from app.services.kopia import KopiaOutcomeKind, ServicePathResolver

    core_dir = tmp_path / "_core" / "core-svc"
    core_dir.mkdir(parents=True)
    (core_dir / "service.yml").write_text(
        yaml.safe_dump(
            {
                "name": "core-svc",
                "visibility": "internal",
                "routing": [
                    {
                        "type": "domain",
                        "domain": "core.example.com",
                        "internal_port": 3000,
                        "container_name": "core-svc-web",
                    }
                ],
                "backup": {
                    "enabled": True,
                    "schedule": "0 3 * * *",
                    "retention_days": 14,
                    "paths": ["."],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    await discovery.scan_all()

    assert catalog.core_root == tmp_path / "_core"
    assert discovery.core_root == tmp_path / "_core"
    config = catalog.get_service("core-svc")
    assert config is not None
    assert config.visibility == "core"
    assert config.path == tmp_path / "_core" / "core-svc"
    assert config.backup is not None and config.backup.enabled is True
    assert config.backup.retention_days == 14
    with session_factory() as session:
        svc = session.execute(
            select(Service).where(Service.name == "core-svc")
        ).scalar_one()
        assert svc.visibility == ServiceVisibility.CORE
        backup = session.execute(
            select(BackupConfigRow).where(BackupConfigRow.service_id == svc.id)
        ).scalar_one()
        assert backup.enabled is True

    # Единый резолвер (без явного core_root) разрешает core-путь как source/restore.
    resolver = ServicePathResolver(services_root)
    assert resolver.core_root == tmp_path / "_core"
    outcome = resolver.resolve_source(config)
    assert outcome.kind == KopiaOutcomeKind.OK
    assert outcome.value == core_dir.resolve()
    restore_target = tmp_path / "_core" / "core-svc" / "restore"
    restore_outcome = resolver.resolve_restore_target(config, str(restore_target))
    assert restore_outcome.kind == KopiaOutcomeKind.OK
    assert restore_outcome.value == restore_target.resolve()


async def test_existing_db_stale_row_backfilled_with_warning_and_idempotent(
    services_root, catalog, discovery, session_factory, env_kopia, caplog
):
    with session_factory() as session:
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
                retention=1,
                paths=[],
                databases=[],
            )
        )
        session.add(
            BackupRecord(
                service_name="demo",
                snapshot_id="kold123",
                status="created",
                created_at=datetime.now(timezone.utc),
                size_bytes=11,
                retention_days=1,
            )
        )
        session.commit()

    _write_service(services_root, "public", "demo", retention_days=30)

    with caplog.at_level("WARNING"):
        await discovery.scan_all()

    assert catalog.last_sync_report.updated == 1
    assert any(
        "demo" in rec.message and "differ" in rec.message
        for rec in caplog.records
    )

    with session_factory() as session:
        svc = session.execute(select(Service)).scalar_one()
        assert svc.display_name == "Service demo"
        assert svc.version == "1.0.0"
        assert svc.visibility == ServiceVisibility.PUBLIC
        assert svc.type == ServiceType.DOCKER_COMPOSE
        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.retention == 30
        assert backup.enabled is True
        # Операционная история не перезаписывается синхронизацией конфига.
        record = session.execute(select(BackupRecord)).scalar_one()
        assert record.snapshot_id == "kold123"
        assert record.retention_days == 1
        assert record.status == "created"

    # Повторный scan_all с теми же манифестами — unchanged.
    await discovery.scan_all()
    assert catalog.last_sync_report == SyncReport(
        created=0, updated=0, deleted=0, unchanged=1
    )


async def test_service_removed_from_fs_deleted_but_backup_records_kept(
    services_root, catalog, discovery, session_factory, env_kopia
):
    _write_service(services_root, "public", "keep")
    ghost_dir = _write_service(services_root, "public", "ghost")
    await discovery.scan_all()
    assert {s.name for s in catalog.list_services()} == {"keep", "ghost"}

    with session_factory() as session:
        session.add(
            BackupRecord(
                service_name="ghost",
                snapshot_id="kghost456",
                status="created",
                created_at=datetime.now(timezone.utc),
                size_bytes=7,
                retention_days=14,
            )
        )
        session.commit()

    shutil.rmtree(ghost_dir)
    await discovery.scan_all()

    assert catalog.last_sync_report.deleted == 1
    assert catalog.last_sync_report.unchanged == 1
    assert catalog.get_service("ghost") is None
    assert catalog.get_service("keep") is not None

    with session_factory() as session:
        services = session.execute(select(Service)).scalars().all()
        assert [s.name for s in services] == ["keep"]
        keep_id = services[0].id
        assert [r.service_id for r in session.execute(select(RoutingConfigRow)).scalars()] == [
            keep_id
        ]
        assert [b.service_id for b in session.execute(select(BackupConfigRow)).scalars()] == [
            keep_id
        ]
        record = session.execute(
            select(BackupRecord).where(BackupRecord.snapshot_id == "kghost456")
        ).scalar_one_or_none()
        assert record is not None
        assert record.service_name == "ghost"


async def test_sync_rollback_preserves_previous_projection_and_marks_readiness_error(
    services_root, catalog, discovery, session_factory, env_kopia, monkeypatch
):
    _write_service(services_root, "public", "demo", retention_days=14)
    await discovery.scan_all()
    assert catalog.last_sync_error is None

    _write_service(services_root, "public", "demo", retention_days=30)

    original_replace = ConfigProjection._replace_children
    fail_flag = {"fail": True}

    def _flaky_replace(self, session, service_id, desired):
        if fail_flag["fail"]:
            raise RuntimeError("disk full")
        return original_replace(self, session, service_id, desired)

    monkeypatch.setattr(ConfigProjection, "_replace_children", _flaky_replace)
    await discovery.scan_all()

    assert catalog.last_sync_error is not None
    assert "disk full" in catalog.last_sync_error
    with session_factory() as session:
        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.retention == 14  # прежняя проекция сохранена

    # Readiness отражает ошибку синхронизации.
    import app.main as main_module

    monkeypatch.setattr(main_module, "_check_db", lambda: (True, "ok"))
    state = SimpleNamespace(
        discovery=SimpleNamespace(observer=SimpleNamespace(is_alive=lambda: True)),
        caddy=object(),
        config_catalog=catalog,
    )
    response = main_module.readyz_handler(
        SimpleNamespace(app=SimpleNamespace(state=state))
    )
    assert response.status_code == 503
    assert b"config_sync" in response.body

    # После устранения ошибки проекция догоняется, readiness снова ok.
    fail_flag["fail"] = False
    await discovery.scan_all()
    assert catalog.last_sync_error is None
    with session_factory() as session:
        assert session.execute(select(BackupConfigRow)).scalar_one().retention == 30


async def test_watch_trigger_sync_with_caddy_regeneration(
    services_root, catalog, discovery, session_factory, env_kopia, monkeypatch
):
    import watchfiles

    import app.main as main_module
    from app.config import settings

    _write_service(services_root, "public", "demo", retention_days=7)
    await discovery.scan_all()
    assert catalog.get_service("demo").backup.retention_days == 7

    changed_file = services_root / "public" / "demo" / "service.yml"
    _write_service(services_root, "public", "demo", retention_days=21)

    async def fake_awatch(path, watch_filter=None):
        yield {("modified", str(changed_file))}

    monkeypatch.setattr(watchfiles, "awatch", fake_awatch)
    monkeypatch.setattr(settings, "SERVICES_PATH", services_root)

    seen_at_caddy: list[int] = []

    async def regenerate_all(manifests):
        seen_at_caddy.append(
            catalog.get_service("demo").backup.retention_days
        )

    caddy = SimpleNamespace(regenerate_all=AsyncMock(side_effect=regenerate_all))
    notifier = SimpleNamespace(send=AsyncMock())
    fake_app = SimpleNamespace(
        state=SimpleNamespace(
            discovery=discovery,
            caddy=caddy,
            telegram_notifier=notifier,
        )
    )

    await main_module.watch_services_changes(fake_app)

    # sync выполнен синхронно до перегенерации Caddy.
    assert seen_at_caddy == [21]
    caddy.regenerate_all.assert_awaited_once()
    notifier.send.assert_awaited_once()
    assert catalog.last_sync_report.updated == 1
    with session_factory() as session:
        assert session.execute(select(BackupConfigRow)).scalar_one().retention == 21
