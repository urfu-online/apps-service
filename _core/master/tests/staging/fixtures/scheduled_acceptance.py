#!/usr/bin/env python3
"""Scheduled-path acceptance helpers для staging (T2.8).

Запускается внутри контейнера Master:
  python /fixtures/scheduled_acceptance.py seed-old --service staging-sample ...
  python /fixtures/scheduled_acceptance.py state --service staging-sample ...
  python /fixtures/scheduled_acceptance.py driver --service staging-sample ...
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if "/app" not in sys.path:
    sys.path.insert(0, "/app")

UTC = timezone.utc
MANIFEST_ID_RE = __import__("re").compile(r"^(?:k[0-9a-zA-Z]+|[0-9a-f]{32})$")


class Failure(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def kopia_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOPIA_PASSWORD"] = (
        os.environ.get("KOPIA_SERVER_PASSWORD")
        or os.environ.get("KOPIA_REPOSITORY_PASSWORD", "")
    )
    return env


def kopia_cli(args: list[str], *, check_return: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["kopia", *args],
        env=kopia_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if check_return and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[-1000:]
        raise Failure(f"kopia {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def kopia_snapshots() -> list[dict[str, Any]]:
    proc = kopia_cli(["snapshot", "list", "--all", "--json"])
    text = (proc.stdout or "").strip()
    if not text:
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else []


def db_query(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def insert_backup_record(
    service: str,
    snapshot_id: str,
    created_at: datetime,
    *,
    retention_days: int = 14,
    status: str = "created",
) -> None:
    from app.core.database import SessionLocal
    from app.models.backup import BackupRecord

    with SessionLocal() as session:
        existing = (
            session.query(BackupRecord)
            .filter(BackupRecord.snapshot_id == snapshot_id)
            .first()
        )
        if existing is not None:
            return
        session.add(
            BackupRecord(
                service_name=service,
                snapshot_id=snapshot_id,
                status=status,
                created_at=created_at,
                size_bytes=1234,
                retention_days=retention_days,
            )
        )
        session.commit()


def create_old_kopia_snapshot(service: str, source_dir: Path, when: datetime) -> str:
    user = os.environ.get("KOPIA_USER", "admin")
    stamp = when.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    proc = kopia_cli(
        [
            "snapshot",
            "create",
            str(source_dir),
            f"--override-source={user}@{service}:{source_dir}",
            "--start-time",
            stamp,
            "--end-time",
            stamp,
            "--json",
        ]
    )
    data = json.loads(proc.stdout)
    snapshot_id = data.get("id")
    check(
        isinstance(snapshot_id, str) and bool(MANIFEST_ID_RE.fullmatch(snapshot_id)),
        f"old snapshot invalid id: {snapshot_id!r}",
    )
    return snapshot_id


def action_seed_old(args: argparse.Namespace) -> int:
    service_dir = Path(args.services_path) / "public" / args.service
    now = datetime.now(UTC)
    created: list[dict[str, str | int]] = []
    for raw_days in args.days_ago.split(","):
        days = int(raw_days.strip())
        when = now - timedelta(days=days)
        snapshot_id = create_old_kopia_snapshot(args.service, service_dir, when)
        insert_backup_record(
            args.service, snapshot_id, when, retention_days=args.retention_days
        )
        created.append({"snapshot_id": snapshot_id, "days_ago": days})
    print(json.dumps({"service": args.service, "old": created}, ensure_ascii=False))
    return 0


def action_state(args: argparse.Namespace) -> int:
    snapshots = []
    for item in kopia_snapshots():
        source = item.get("source") or {}
        host = source.get("host") or item.get("host") or ""
        if host != args.service:
            continue
        summ = (item.get("rootEntry") or {}).get("summ") or {}
        snapshots.append(
            {
                "id": item.get("id"),
                "start_time": item.get("startTime"),
                "files": int(summ.get("files") or 0),
                "size": int(summ.get("size") or 0),
            }
        )
    records = [
        {
            "snapshot_id": row["snapshot_id"],
            "status": row["status"],
            "retention_days": int(row["retention_days"]),
            "created_at": row["created_at"],
        }
        for row in db_query(
            args.db,
            "SELECT snapshot_id, status, retention_days, created_at "
            "FROM backup_records WHERE service_name = ? ORDER BY created_at",
            (args.service,),
        )
    ]
    print(json.dumps({"kopia": snapshots, "records": records}, ensure_ascii=False))
    return 0


# ──────────────────────────────────────────────
# Controlled-time scheduled acceptance driver
# ──────────────────────────────────────────────


class _RecordingAuditLogger:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def info(self, message: str) -> None:
        try:
            self.events.append(json.loads(message))
        except ValueError:
            self.events.append({"raw": str(message)})


class _RecordingOperations:
    """Прозрачная обёртка над реальным BackupOperations: пишет аргументы вызова."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[dict[str, Any]] = []

    @staticmethod
    def _principal_name(principal: Any) -> str | None:
        if principal is None:
            return None
        if isinstance(principal, str):
            return principal
        return getattr(principal, "username", None)

    async def create(
        self,
        service_name: str,
        principal: Any = None,
        dry_run: bool = False,
        lock_timeout_s: float | None = None,
        *,
        ctx: Any = None,
    ) -> Any:
        self.calls.append(
            {
                "op": "create",
                "service": service_name,
                "principal": self._principal_name(principal),
                "dry_run": dry_run,
                "lock_timeout_s": lock_timeout_s,
            }
        )
        return await self.inner.create(
            service_name,
            principal=principal,
            dry_run=dry_run,
            lock_timeout_s=lock_timeout_s,
            ctx=ctx,
        )

    async def retention(
        self,
        service_name: str,
        retention_days: int,
        principal: Any = None,
        lock_timeout_s: float | None = None,
        *,
        ctx: Any = None,
    ) -> Any:
        self.calls.append(
            {
                "op": "retention",
                "service": service_name,
                "retention_days": retention_days,
                "principal": self._principal_name(principal),
                "lock_timeout_s": lock_timeout_s,
            }
        )
        return await self.inner.retention(
            service_name,
            retention_days,
            principal=principal,
            lock_timeout_s=lock_timeout_s,
            ctx=ctx,
        )


def _write_manifest(
    services_path: Path,
    name: str,
    *,
    enabled: bool,
    schedule: str,
    retention_days: int = 14,
) -> Path:
    import yaml

    service_dir = services_path / "public" / name
    service_dir.mkdir(parents=True, exist_ok=True)
    (service_dir / "payload.txt").write_text("payload\n", encoding="utf-8")
    data = {
        "name": name,
        "display_name": f"Staging {name}",
        "version": "1.0.0",
        "description": "scheduled acceptance temp service",
        "type": "docker-compose",
        "visibility": "public",
        "routing": [
            {
                "type": "subfolder",
                "base_domain": "localhost",
                "path": f"/{name}",
                "internal_port": 8000,
                "container_name": name,
            }
        ],
        "health": {"enabled": False, "endpoint": "/health"},
        "backup": {
            "enabled": enabled,
            "schedule": schedule,
            "retention_days": retention_days,
            "paths": ["."],
            "databases": [],
        },
    }
    (service_dir / "service.yml").write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    return service_dir


async def _run_driver(args: argparse.Namespace) -> dict[str, Any]:
    from app.application.backup_operations import BackupOperations
    from app.config import settings
    from app.core.audit import AuditSink
    from app.core.database import AsyncSessionLocal, SessionLocal
    from app.repositories.backup_repository import BackupRepository
    from app.repositories.config_projection import ConfigProjection
    from app.services.backup_scheduler import (
        ACTION_CREATED,
        ACTION_SKIPPED_LOCK_BUSY,
        SCHEDULER_PRINCIPAL,
        SchedulerStateStore,
        ScheduledBackupRunner,
    )
    from app.services.config_catalog import ServiceConfigCatalog
    from app.services.discovery import ServiceDiscovery
    from app.services.kopia import (
        KopiaCliGateway,
        KopiaConnectionConfig,
        OperationLocks,
        ServicePathResolver,
    )
    from app.services.kopia.locks import service_key

    class _HeadlessDiscovery(ServiceDiscovery):
        """Discovery без watchdog-потока: driver сам контролирует scan_all()."""

        def _setup_watcher(self) -> None:  # noqa: D401
            return None

        def stop_watcher(self) -> None:  # noqa: D401
            return None

    service = args.service
    db_path = args.db
    services_path = Path(args.services_path)
    config = KopiaConnectionConfig.from_settings(settings)
    resolver = ServicePathResolver.from_config(config)
    catalog = ServiceConfigCatalog(
        ConfigProjection(SessionLocal),
        services_root=services_path,
    )
    audit_logger = _RecordingAuditLogger()
    operations = BackupOperations(
        repository=BackupRepository(AsyncSessionLocal),
        gateway=KopiaCliGateway(config, path_resolver=resolver),
        catalog=catalog,
        resolver=resolver,
        locks=OperationLocks(default_timeout_s=config.timeouts.lock_timeout_s),
        audit_sink=AuditSink(logger=audit_logger),  # type: ignore[arg-type]
        lock_timeout_s=config.timeouts.lock_timeout_s,
    )
    recording = _RecordingOperations(operations)

    service_cfg = catalog.get_service(service)
    check(service_cfg is not None, f"service {service} absent from catalog")
    check(
        service_cfg.backup is not None
        and service_cfg.backup.enabled is True
        and service_cfg.backup.retention_days == 14,
        f"manifest backup config mismatch: {service_cfg.backup!r}",
    )

    runner = ScheduledBackupRunner(
        catalog=catalog,
        operations=recording,
        notifier=None,
        state_store=SchedulerStateStore(),
    )

    baseline_records = {
        row["snapshot_id"]
        for row in db_query(
            db_path,
            "SELECT snapshot_id FROM backup_records WHERE service_name = ?",
            (service,),
        )
    }

    # 1. Baseline: первый тик только устанавливает baseline, не запускает catch-up.
    t0 = datetime(2026, 12, 27, 2, 0, 30, tzinfo=UTC)
    runner.run_tick(t0)
    await runner.wait_for_tasks(timeout=5)
    check(recording.calls == [], f"baseline tick made calls: {recording.calls!r}")

    # 2. Lock busy: scheduler использует lock_timeout_s=0 и не ждёт.
    t1 = datetime(2026, 12, 27, 2, 1, 5, tzinfo=UTC)
    async with operations._locks.acquire(service_key(service), 0) as acquired:  # noqa: SLF001
        check(acquired, "failed to acquire test lock")
        started = time.monotonic()
        runner.run_tick(t1)
        outcomes_lock = await runner.wait_for_tasks(timeout=5)
        elapsed = time.monotonic() - started
    check(
        len(outcomes_lock) == 1
        and outcomes_lock[0].action == ACTION_SKIPPED_LOCK_BUSY,
        f"expected skipped_lock_busy, got {outcomes_lock!r}",
    )
    check(elapsed < 1.0, f"lock-busy tick waited too long: {elapsed:.3f}s")
    create_lock_calls = [c for c in recording.calls if c["op"] == "create"]
    check(
        len(create_lock_calls) == 1
        and create_lock_calls[0]["principal"] == "scheduler"
        and float(create_lock_calls[0]["lock_timeout_s"]) == 0.0,
        f"lock-busy create call args: {create_lock_calls!r}",
    )
    lock_audit = [
        event
        for event in audit_logger.events
        if event.get("action") == "backup.create"
        and event.get("outcome") == "conflict"
        and (event.get("principal") or {}).get("username") == "scheduler"
    ]
    check(lock_audit, f"lock-busy audit missing: {audit_logger.events!r}")

    # 3. Успешный тик: create + retention через реальный фасад/gateway/каталог.
    t2 = datetime(2026, 12, 27, 2, 2, 5, tzinfo=UTC)
    runner.run_tick(t2)
    outcomes_ok = await runner.wait_for_tasks(timeout=30)
    check(
        len(outcomes_ok) == 1
        and outcomes_ok[0].action == ACTION_CREATED
        and outcomes_ok[0].retention_outcome == "ok",
        f"expected created+retention ok, got {outcomes_ok!r}",
    )
    create_calls = [c for c in recording.calls if c["op"] == "create"]
    retention_calls = [c for c in recording.calls if c["op"] == "retention"]
    check(
        len(create_calls) == 2
        and create_calls[-1]["principal"] == "scheduler"
        and create_calls[-1]["dry_run"] is False
        and float(create_calls[-1]["lock_timeout_s"]) == 0.0,
        f"create call args: {create_calls!r}",
    )
    check(
        len(retention_calls) == 1
        and retention_calls[-1]["principal"] == "scheduler"
        and retention_calls[-1]["retention_days"] == 14
        and float(retention_calls[-1]["lock_timeout_s"]) == 0.0,
        f"retention call args: {retention_calls!r}",
    )
    new_audit_actions = [
        (event.get("action"), (event.get("principal") or {}).get("username"), event.get("outcome"))
        for event in audit_logger.events
        if event.get("action") in ("backup.create", "backup.retention")
    ]
    check(
        ("backup.create", "scheduler", "ok") in new_audit_actions
        and ("backup.retention", "scheduler", "ok") in new_audit_actions
        and SCHEDULER_PRINCIPAL.username == "scheduler",
        f"success audit events mismatch: {new_audit_actions!r}",
    )

    records_after = db_query(
        db_path,
        "SELECT snapshot_id, status, retention_days FROM backup_records "
        "WHERE service_name = ?",
        (service,),
    )
    new_records = [
        row for row in records_after if row["snapshot_id"] not in baseline_records
    ]
    check(
        len(new_records) == 1
        and new_records[0]["status"] == "created"
        and int(new_records[0]["retention_days"]) == 14,
        f"new backup_records: {new_records!r}",
    )
    new_snapshot_id = str(new_records[0]["snapshot_id"])
    snapshot = next(
        (item for item in kopia_snapshots() if item.get("id") == new_snapshot_id),
        None,
    )
    check(snapshot is not None, "scheduled snapshot missing in Kopia")
    summ = (snapshot.get("rootEntry") or {}).get("summ") or {}
    check(int(summ.get("files") or 0) >= 1, f"scheduled snapshot empty: {summ!r}")

    # 4. Повторный тик (тот же момент и тот же cron-fire) — без дублей.
    calls_before = len(recording.calls)
    runner.run_tick(t2)
    await runner.wait_for_tasks(timeout=5)
    runner.run_tick(t2 + timedelta(seconds=30))
    await runner.wait_for_tasks(timeout=5)
    check(
        len(recording.calls) == calls_before,
        "repeated ticks produced duplicate scheduled calls",
    )
    records_after_repeat = db_query(
        db_path,
        "SELECT snapshot_id FROM backup_records WHERE service_name = ?",
        (service,),
    )
    check(
        len(records_after_repeat) == len(records_after),
        "repeated ticks produced duplicate BackupRecord",
    )

    # 5. Catch-up/restart политика: новый runner (состояние in-process
    # потеряно) при пропущенных срабатываниях не догоняет прошлое.
    restart_recording = _RecordingOperations(operations)
    restarted = ScheduledBackupRunner(
        catalog=catalog,
        operations=restart_recording,
        notifier=None,
        state_store=SchedulerStateStore(),
    )
    t3 = datetime(2026, 12, 28, 2, 10, 0, tzinfo=UTC)
    restarted.run_tick(t3)
    await restarted.wait_for_tasks(timeout=5)
    restarted.run_tick(t3 + timedelta(seconds=30))
    await restarted.wait_for_tasks(timeout=5)
    check(
        restart_recording.calls == [],
        f"restart/catch-up produced calls: {restart_recording.calls!r}",
    )

    # 6. Невалидный/disabled/удалённый сервис не планируется.
    probe_runner = ScheduledBackupRunner(
        catalog=catalog,
        operations=recording,
        notifier=None,
        state_store=SchedulerStateStore(),
    )
    now_probe = datetime(2026, 12, 27, 3, 0, 0, tzinfo=UTC)
    decisions_before = {d.service_name for d in probe_runner.evaluate(now_probe)}
    check(service in decisions_before, "staging-sample absent from scheduled decisions")

    temp_dirs: list[Path] = []
    discovery = None
    try:
        disabled_dir = _write_manifest(
            services_path,
            "staging-disabled",
            enabled=False,
            schedule="* * * * *",
        )
        temp_dirs.append(disabled_dir)
        ghost_dir = _write_manifest(
            services_path,
            "staging-ghost",
            enabled=True,
            schedule="* * * * *",
        )
        temp_dirs.append(ghost_dir)
        badcron_dir = _write_manifest(
            services_path,
            "staging-bad-cron",
            enabled=True,
            schedule="not-a-cron",
        )
        temp_dirs.append(badcron_dir)

        discovery = _HeadlessDiscovery(str(services_path))
        discovery.set_config_sync(catalog.sync)
        await discovery.scan_all()
        decisions = {d.service_name for d in probe_runner.evaluate(now_probe)}
        check("staging-disabled" not in decisions, "disabled service planned")
        check("staging-ghost" in decisions, "ghost service not seen before deletion")
        check(
            catalog.get_service("staging-bad-cron") is None,
            "invalid cron service should not be in catalog",
        )
        check("staging-bad-cron" not in decisions, "invalid cron service planned")

        shutil.rmtree(ghost_dir)
        await discovery.scan_all()
        decisions_after_delete = {
            d.service_name for d in probe_runner.evaluate(now_probe)
        }
        check(
            "staging-ghost" not in decisions_after_delete
            and probe_runner.state_store.get("staging-ghost") is None,
            "deleted service still planned/state present",
        )
    finally:
        if discovery is not None:
            discovery.stop_watcher()
        # Убрать временные сервисы и вернуть проекцию к исходному каталогу.
        for directory in temp_dirs:
            shutil.rmtree(directory, ignore_errors=True)
        if discovery is not None:
            discovery2 = _HeadlessDiscovery(str(services_path))
            discovery2.set_config_sync(catalog.sync)
            await discovery2.scan_all()
            discovery2.stop_watcher()

    audit_summary = [
        {
            "action": event.get("action"),
            "principal": (event.get("principal") or {}).get("username"),
            "outcome": event.get("outcome"),
            "service": event.get("service"),
            "object_id": event.get("object_id"),
        }
        for event in audit_logger.events
    ]
    return {
        "service": service,
        "scheduled_snapshot_id": new_snapshot_id,
        "scheduled_record_retention_days": 14,
        "lock_busy_elapsed_s": round(elapsed, 4),
        "recording_calls": recording.calls,
        "restart_catchup_calls": restart_recording.calls,
        "audit_events": audit_summary,
        "checks": [
            "principal=scheduler",
            "lock_timeout_s=0",
            "retention_days=14",
            "no_duplicates_repeated_tick",
            "no_catchup_after_restart",
            "disabled_invalid_deleted_not_planned",
        ],
    }


def action_driver(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    result = asyncio.run(_run_driver(args))
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)

    p_seed = sub.add_parser("seed-old")
    p_seed.add_argument("--service", default="staging-sample")
    p_seed.add_argument("--services-path", default="/services")
    p_seed.add_argument("--db", default="/data/master.db")
    p_seed.add_argument("--days-ago", default="20,15")
    p_seed.add_argument("--retention-days", type=int, default=14)
    p_seed.set_defaults(handler=action_seed_old)

    p_state = sub.add_parser("state")
    p_state.add_argument("--service", default="staging-sample")
    p_state.add_argument("--db", default="/data/master.db")
    p_state.set_defaults(handler=action_state)

    p_driver = sub.add_parser("driver")
    p_driver.add_argument("--service", default="staging-sample")
    p_driver.add_argument("--services-path", default="/services")
    p_driver.add_argument("--db", default="/data/master.db")
    p_driver.set_defaults(handler=action_driver)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except Failure as exc:
        print(f"[scheduled-acceptance] FAIL: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(
            f"[scheduled-acceptance] ERROR: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
