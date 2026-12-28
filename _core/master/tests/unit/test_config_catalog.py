"""T2.1: ``ServiceConfigCatalog``, ``ConfigProjection`` и синхронизация проекции.

Покрывает ADR-005 / спеку §3.2, §6.2:
- fresh DB → upsert ``Service``/``RoutingConfig``/``HealthConfig``/``BackupConfig``
  из FS-манифестов; ``retention_days`` → ``backup_configs.retention``;
- существующая DB с расходящейся строкой → перезапись FS + warning;
- сервис, удалённый с FS → удаление из проекции, ``backup_records`` и
  legacy-таблицы сохраняются;
- повторный sync → ``unchanged``;
- ошибка транзакции → rollback, прежняя проекция сохраняется, ошибка в
  ``last_sync_error``;
- ``kopia_policy`` принимается/игнорируется с warning, legacy ``retention``
  мигрируется с warning; ``retention_days`` валидируется ``1..3650``;
- пути сервисов вычисляются из ``services_root``/``core_root`` + visibility.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.backup import Backup, BackupRecord
from app.models.service import (
    BackupConfig as BackupConfigRow,
    HealthConfig as HealthConfigRow,
    RoutingConfig as RoutingConfigRow,
    RoutingType,
    Service,
    ServiceStatus,
    ServiceType,
    ServiceVisibility,
)
from app.repositories.config_projection import ConfigProjection
from app.services.config_catalog import ServiceConfigCatalog, SyncReport
from app.services.discovery import ServiceManifest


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
def db(tmp_path):
    """Реальная SQLite-БД (файл) со схемой текущей модели (без миграций)."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'master.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    projection = ConfigProjection(session_factory)
    catalog = ServiceConfigCatalog(
        projection,
        services_root=tmp_path / "services",
        core_root=tmp_path / "core",
    )
    yield {
        "engine": engine,
        "session_factory": session_factory,
        "projection": projection,
        "catalog": catalog,
        "tmp_path": tmp_path,
    }
    engine.dispose()


def _manifest(
    name: str = "demo",
    *,
    visibility: str = "public",
    backup: dict | None = None,
    routing: list[dict] | None = None,
    health: dict | None = None,
) -> ServiceManifest:
    data = {
        "name": name,
        "display_name": f"Service {name}",
        "version": "1.2.3",
        "description": "desc",
        "visibility": visibility,
        "tags": ["t1", "t2"],
        "routing": routing
        if routing is not None
        else [
            {
                "type": "domain",
                "domain": f"{name}.example.com",
                "internal_port": 3000,
                "container_name": f"{name}-web",
            }
        ],
        "health": health
        if health is not None
        else {
            "enabled": True,
            "endpoint": "/healthz",
            "interval": "15s",
            "timeout": "5s",
            "retries": 2,
        },
        "backup": backup
        if backup is not None
        else {
            "enabled": True,
            "schedule": "0 3 * * *",
            "retention_days": 14,
            "paths": ["/data", "/uploads"],
            "databases": ["postgresql://localhost/db"],
        },
    }
    return ServiceManifest(**data)


# ──────────────────────────────────────────────
# fresh DB / idempotency / чтение каталога
# ──────────────────────────────────────────────


def test_sync_fresh_db_populates_projection_and_catalog(db, env_kopia):
    catalog = db["catalog"]
    manifest = _manifest("demo")

    report = catalog.sync({"demo": manifest})

    assert report == SyncReport(created=1, updated=0, deleted=0, unchanged=0)
    assert report.ok
    assert catalog.last_sync_error is None

    with db["session_factory"]() as session:
        svc = session.execute(select(Service)).scalar_one()
        assert svc.name == "demo"
        assert svc.display_name == "Service demo"
        assert svc.version == "1.2.3"
        assert svc.description == "desc"
        assert svc.type == ServiceType.DOCKER_COMPOSE
        assert svc.visibility == ServiceVisibility.PUBLIC
        assert svc.tags == ["t1", "t2"]

        routes = session.execute(select(RoutingConfigRow)).scalars().all()
        assert len(routes) == 1
        assert routes[0].type == RoutingType.DOMAIN
        assert routes[0].domain == "demo.example.com"
        assert routes[0].internal_port == 3000

        health = session.execute(select(HealthConfigRow)).scalar_one()
        assert (health.enabled, health.endpoint, health.interval, health.timeout, health.retries) == (
            True,
            "/healthz",
            "15s",
            "5s",
            2,
        )

        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.enabled is True
        assert backup.schedule == "0 3 * * *"
        # retention_days → backup_configs.retention (маппинг переименования).
        assert backup.retention == 14
        assert backup.paths == ["/data", "/uploads"]
        assert backup.databases == ["postgresql://localhost/db"]

    config = catalog.get_service("demo")
    assert config is not None
    assert config.name == "demo"
    assert config.visibility == "public"
    assert config.backup is not None
    assert config.backup.enabled is True
    assert config.backup.retention_days == 14
    assert config.backup.schedule == "0 3 * * *"
    assert config.backup.paths == ("/data", "/uploads")
    assert config.routing[0].type == "domain"
    assert config.routing[0].domain == "demo.example.com"
    assert config.health is not None
    assert config.health.endpoint == "/healthz"
    assert config.path == db["tmp_path"] / "services" / "public" / "demo"
    assert [s.name for s in catalog.list_services()] == ["demo"]
    assert catalog.services["demo"].name == "demo"
    assert catalog.get_service("missing") is None


def test_sync_is_idempotent_returns_unchanged(db, env_kopia):
    catalog = db["catalog"]
    manifest = _manifest("demo")
    first = catalog.sync([manifest])
    assert first.created == 1

    second = catalog.sync([manifest])
    third = catalog.sync({"demo": manifest})

    assert second == SyncReport(created=0, updated=0, deleted=0, unchanged=1)
    assert third == SyncReport(created=0, updated=0, deleted=0, unchanged=1)


def test_service_paths_for_core_and_internal_visibility(db):
    catalog = db["catalog"]
    manifests = [
        _manifest("core-svc", visibility="core"),
        _manifest("internal-svc", visibility="internal"),
        _manifest("public-svc", visibility="public"),
    ]

    report = catalog.sync(manifests)
    assert report.created == 3

    tmp = db["tmp_path"]
    assert catalog.get_service("core-svc").path == tmp / "core" / "core-svc"
    assert catalog.get_service("internal-svc").path == tmp / "services" / "internal" / "internal-svc"
    assert catalog.get_service("public-svc").path == tmp / "services" / "public" / "public-svc"
    assert [s.name for s in catalog.list_services()] == [
        "core-svc",
        "internal-svc",
        "public-svc",
    ]


# ──────────────────────────────────────────────
# existing DB: stale row, deleted service, backup_records
# ──────────────────────────────────────────────


def test_existing_db_stale_row_overwritten_with_warning(db, env_kopia, caplog):
    catalog = db["catalog"]
    SessionLocal = db["session_factory"]
    with SessionLocal() as session:
        stale = Service(
            name="demo",
            display_name="Old name",
            version="0.0.1",
            description="old",
            type=ServiceType.DOCKER,
            visibility=ServiceVisibility.INTERNAL,
            status=ServiceStatus.RUNNING,
            tags=["old"],
        )
        session.add(stale)
        session.flush()
        session.add(
            RoutingConfigRow(
                service_id=stale.id,
                type=RoutingType.PORT,
                port=9999,
                internal_port=9999,
            )
        )
        session.add(
            HealthConfigRow(
                service_id=stale.id,
                enabled=False,
                endpoint="/old",
                interval="99s",
                timeout="99s",
                retries=0,
            )
        )
        session.add(
            BackupConfigRow(
                service_id=stale.id,
                enabled=False,
                schedule="0 0 * * *",
                retention=1,
                paths=["/old"],
                databases=[],
            )
        )
        session.commit()

    with caplog.at_level("WARNING"):
        report = catalog.sync([_manifest("demo")])

    assert report.updated == 1
    assert any(
        "demo" in rec.message and "differ" in rec.message
        for rec in caplog.records
    )

    with SessionLocal() as session:
        svc = session.execute(select(Service)).scalar_one()
        assert svc.display_name == "Service demo"
        assert svc.version == "1.2.3"
        assert svc.type == ServiceType.DOCKER_COMPOSE
        assert svc.visibility == ServiceVisibility.PUBLIC
        assert svc.tags == ["t1", "t2"]
        # status — runtime-состояние, не декларативный конфиг.
        assert svc.status == ServiceStatus.RUNNING

        routes = session.execute(select(RoutingConfigRow)).scalars().all()
        assert [(r.type, r.domain) for r in routes] == [
            (RoutingType.DOMAIN, "demo.example.com")
        ]
        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.retention == 14
        assert backup.enabled is True
        health = session.execute(select(HealthConfigRow)).scalar_one()
        assert health.endpoint == "/healthz"

    # Повторный sync после перезаписи — unchanged.
    assert catalog.sync([_manifest("demo")]).unchanged == 1


def test_service_removed_from_fs_deleted_but_backup_records_kept(db, env_kopia, caplog):
    catalog = db["catalog"]
    SessionLocal = db["session_factory"]
    catalog.sync([_manifest("keep"), _manifest("ghost")])

    with SessionLocal() as session:
        ghost = session.execute(
            select(Service).where(Service.name == "ghost")
        ).scalar_one()
        legacy_backup = Backup(
            service_id=ghost.id,
            name="legacy-backup-1",
            status="created",
        )
        session.add(legacy_backup)
        session.add(
            BackupRecord(
                service_name="ghost",
                snapshot_id="kghost123",
                status="created",
                created_at=datetime.now(timezone.utc),
                size_bytes=42,
                retention_days=14,
            )
        )
        session.commit()

    with caplog.at_level("WARNING"):
        report = catalog.sync([_manifest("keep")])

    assert report.deleted == 1
    assert report.unchanged == 1
    assert any(
        "ghost" in rec.message and "удаляется из проекции" in rec.message
        for rec in caplog.records
    )

    assert catalog.get_service("ghost") is None
    assert catalog.get_service("keep") is not None
    with SessionLocal() as session:
        services = session.execute(select(Service)).scalars().all()
        assert [s.name for s in services] == ["keep"]
        keep_id = services[0].id

        # Дочерние строки удалённого сервиса удалены (остались только у keep).
        for model in (RoutingConfigRow, HealthConfigRow, BackupConfigRow):
            rows = session.execute(select(model)).scalars().all()
            assert [row.service_id for row in rows] == [keep_id]

        # backup_records и legacy-таблицы синхронизацией не затронуты.
        assert (
            session.execute(
                select(BackupRecord).where(BackupRecord.snapshot_id == "kghost123")
            ).scalar_one_or_none()
            is not None
        )
        assert (
            session.execute(
                select(Backup).where(Backup.name == "legacy-backup-1")
            ).scalar_one_or_none()
            is not None
        )


def test_sync_rollback_preserves_previous_projection(db, env_kopia, caplog):
    catalog = db["catalog"]
    SessionLocal = db["session_factory"]
    catalog.sync([_manifest("alpha")])

    # Вторая строка невалидна (retention_days вне 1..3650): первая в той же
    # транзакции уже применена, но должна откатиться.
    bad = _manifest("zeta-bad")
    bad.backup.retention_days = 0
    changed_alpha = _manifest("alpha", backup={"enabled": True, "retention_days": 30})

    with caplog.at_level("ERROR"):
        report = catalog.sync([changed_alpha, bad])

    assert report.ok is False
    assert "retention_days" in report.error
    assert catalog.last_sync_error == report.error
    assert any("previous projection preserved" in rec.message for rec in caplog.records)

    # Прежняя проекция сохранена: alpha с retention=14, zeta-bad отсутствует.
    with SessionLocal() as session:
        services = session.execute(select(Service)).scalars().all()
        assert [s.name for s in services] == ["alpha"]
        backup = session.execute(select(BackupConfigRow)).scalar_one()
        assert backup.retention == 14
    assert catalog.get_service("zeta-bad") is None

    # Успешный sync сбрасывает ошибку readiness.
    ok_report = catalog.sync([_manifest("alpha")])
    assert ok_report.ok
    assert catalog.last_sync_error is None


# ──────────────────────────────────────────────
# deprecated/legacy поля и валидация
# ──────────────────────────────────────────────


def test_kopia_policy_ignored_with_warning_and_legacy_retention_migrated(
    db, env_kopia, caplog
):
    catalog = db["catalog"]
    with caplog.at_level("WARNING"):
        manifest = ServiceManifest(
            name="legacy-svc",
            visibility="public",
            backup={
                "enabled": True,
                "schedule": "0 4 * * *",
                "retention": 21,
                "kopia_policy": {"keep-daily": 3},
            },
        )

    assert manifest.backup.retention_days == 21
    assert not hasattr(manifest.backup, "kopia_policy")
    messages = [rec.message for rec in caplog.records]
    assert "backup.kopia_policy is deprecated and ignored" in messages
    assert any("retention" in msg and "deprecated" in msg for msg in messages)

    report = catalog.sync([manifest])
    assert report.created == 1
    config = catalog.get_service("legacy-svc")
    assert config.backup.retention_days == 21
    assert not hasattr(config.backup, "kopia_policy")
    with db["session_factory"]() as session:
        assert session.execute(select(BackupConfigRow)).scalar_one().retention == 21


@pytest.mark.parametrize("bad_value", [0, 3651, -1])
def test_retention_days_out_of_range_rejected(db, env_kopia, bad_value):
    manifest = _manifest("bad")
    manifest.backup.retention_days = bad_value
    report = db["catalog"].sync([manifest])
    assert report.ok is False
    assert "retention_days" in report.error
    assert db["catalog"].get_service("bad") is None


def test_replace_manifest_and_delete_missing_helpers(db, env_kopia):
    projection = db["projection"]
    assert projection.replace_manifest(_manifest("a")) == "created"
    assert projection.replace_manifest(_manifest("b")) == "created"
    assert projection.replace_manifest(_manifest("a")) == "unchanged"

    deleted = projection.delete_missing(["b"])
    assert deleted == ["a"]
    assert [s.name for s in projection.list_services()] == ["b"]


# ──────────────────────────────────────────────
# фасад читает конфиг через каталог
# ──────────────────────────────────────────────


async def test_backup_operations_facade_resolves_service_via_catalog(db, env_kopia):
    from app.application.backup_operations import BackupOperations

    catalog = db["catalog"]
    catalog.sync([_manifest("demo", backup={"enabled": True, "retention_days": 30})])

    ops = BackupOperations(
        repository=None,
        gateway=None,
        discovery=catalog,
        audit_sink=None,
    )

    assert ops.list_service_names() == ["demo"]
    result = await ops.create("demo", principal=None, dry_run=True)
    assert result.is_ok
    assert result.ok.service_name == "demo"
    assert result.ok.retention_days == 30
