#!/usr/bin/env python3
"""Staging E2E-цикл бэкапов через API/фасад с живой Kopia (T2.8).

Запускается внутри контейнера Master (там доступны app-модули, /data/master.db,
/services и Kopia client config):

    python /fixtures/e2e_cycle.py --mode fresh \
        --base-url http://127.0.0.1:8000 --token <bearer-id> \
        --service staging-sample --services-path /services \
        --db /data/master.db

Проверяет сценарий fresh-db/existing-db:
  create -> list -> restore -> delete -> retention -> export;
- снапшот в Kopia непустой (files/size в rootEntry.summ), restore реально
  возвращает файлы сервиса;
- delete переводит BackupRecord в deleted и удаляет снапшот из Kopia;
- retention (через фасад BackupOperations с реальным gateway/аудитом) удаляет
  старые снапшоты и сохраняет самый свежий;
- export логов возвращает непустой файл;
- existing-DB: FS-проекция победила устаревшие строки, backup_records сохранены.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Запуск из /fixtures: рабочий каталог /app не попадает в sys.path скрипта.
if "/app" not in sys.path:
    sys.path.insert(0, "/app")

UTC = timezone.utc
MANIFEST_ID_RE = re.compile(r"^(?:k[0-9a-zA-Z]+|[0-9a-f]{32})$")
LEGACY_EXISTING_SNAPSHOT = "kStagingExistingRecord0001"


class Failure(AssertionError):
    """Проверка E2E не прошла."""


def check(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def log_step(message: str) -> None:
    print(f"[e2e-cycle] {message}", flush=True)


class ApiClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        expect_status: int | tuple[int, ...] = 200,
        raw: bool = False,
    ) -> Any:
        body = None
        headers = {"Authorization": f"Bearer {self.token}"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=body, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                status = resp.status
                data = resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            data = exc.read()
            if not isinstance(expect_status, tuple):
                expected = (expect_status,)
            else:
                expected = expect_status
            if status not in expected:
                raise Failure(
                    f"{method} {path}: HTTP {status}, body={data[:500]!r}"
                ) from exc
            return raw and data or self._decode(data)

        expected = (
            expect_status if isinstance(expect_status, tuple) else (expect_status,)
        )
        if status not in expected:
            raise Failure(
                f"{method} {path}: expected HTTP {expected}, got {status}, "
                f"body={data[:500]!r}"
            )
        return raw and data or self._decode(data)

    @staticmethod
    def _decode(data: bytes) -> Any:
        if not data:
            return None
        text = data.decode("utf-8", errors="replace")
        try:
            return json.loads(text)
        except ValueError:
            return text


def kopia_env() -> dict[str, str]:
    env = dict(os.environ)
    # Kopia CLI читает пароль из KOPIA_PASSWORD; в staging repo user password
    # равен KOPIA_SERVER_PASSWORD.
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


def snapshots_for_service(service: str) -> list[dict[str, Any]]:
    result = []
    for item in kopia_snapshots():
        source = item.get("source") or {}
        host = source.get("host") or item.get("host") or ""
        if host == service:
            result.append(item)
    return result


def find_snapshot(snapshot_id: str) -> dict[str, Any] | None:
    for item in kopia_snapshots():
        if item.get("id") == snapshot_id:
            return item
    return None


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
    size_bytes: int = 1234,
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
                size_bytes=size_bytes,
                retention_days=retention_days,
            )
        )
        session.commit()


def create_old_kopia_snapshot(
    service: str, source_dir: Path, when: datetime
) -> str:
    """Создать снапшот Kopia с timestamp в прошлом (для retention)."""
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
        f"old snapshot returned invalid id: {snapshot_id!r}",
    )
    return snapshot_id


async def apply_retention_via_facade(
    service: str, retention_days: int, principal_username: str
) -> tuple[Any, list[str]]:
    """Вызвать BackupOperations.retention с реальными gateway/каталогом/аудитом."""
    from app.application.backup_operations import BackupOperations
    from app.config import settings
    from app.core.access import Principal
    from app.core.audit import AuditAction, AuditEvent, AuditOutcome, AuditSink
    from app.core.database import AsyncSessionLocal, SessionLocal
    from app.repositories.backup_repository import BackupRepository
    from app.repositories.config_projection import ConfigProjection
    from app.services.config_catalog import ServiceConfigCatalog
    from app.services.kopia import (
        KopiaCliGateway,
        KopiaConnectionConfig,
        OperationLocks,
        ServicePathResolver,
    )

    recorded: list[dict[str, Any]] = []

    class _RecordingLogger:
        def info(self, message: str) -> None:
            recorded.append(json.loads(message))

    class _RecordingAuditSink(AuditSink):
        def __init__(self) -> None:
            super().__init__(logger=_RecordingLogger())  # type: ignore[arg-type]

    config = KopiaConnectionConfig.from_settings(settings)
    resolver = ServicePathResolver.from_config(config)
    gateway = KopiaCliGateway(config, path_resolver=resolver)
    operations = BackupOperations(
        repository=BackupRepository(AsyncSessionLocal),
        gateway=gateway,
        catalog=ServiceConfigCatalog(ConfigProjection(SessionLocal)),
        resolver=resolver,
        locks=OperationLocks(default_timeout_s=config.timeouts.lock_timeout_s),
        audit_sink=_RecordingAuditSink(),
        lock_timeout_s=config.timeouts.lock_timeout_s,
    )
    principal = Principal(
        user_id=principal_username,
        username=principal_username,
        auth_provider="api",
        roles=("admin",),
    )
    result = await operations.retention(
        service, retention_days, principal=principal
    )
    audit_lines = [json.dumps(event, ensure_ascii=False) for event in recorded]
    return result, audit_lines


def check_existing_db_invariants(db_path: str, service: str) -> None:
    stale = db_query(db_path, "SELECT name FROM services WHERE name = ?", ("staging-stale",))
    check(not stale, "existing-db: stale service staging-stale still in projection")
    rows = db_query(
        db_path,
        "SELECT s.name, b.enabled, b.schedule, b.retention "
        "FROM services s JOIN backup_configs b ON b.service_id = s.id "
        "WHERE s.name = ?",
        (service,),
    )
    check(len(rows) == 1, f"existing-db: service {service} missing backup_config")
    row = rows[0]
    check(bool(row["enabled"]), "existing-db: backup_config.enabled should be FS value")
    check(row["schedule"] == "0 2 * * *", f"existing-db: schedule={row['schedule']!r}")
    check(int(row["retention"]) == 14, f"existing-db: retention={row['retention']} != 14")
    old = db_query(
        db_path,
        "SELECT snapshot_id, status, retention_days FROM backup_records WHERE snapshot_id = ?",
        (LEGACY_EXISTING_SNAPSHOT,),
    )
    check(len(old) == 1, "existing-db: historical backup_record lost after startup sync")
    check(old[0]["status"] == "created", "existing-db: historical record changed")


def check_fresh_db_invariants(db_path: str, service: str) -> None:
    rows = db_query(
        db_path,
        "SELECT s.name, b.enabled, b.schedule, b.retention "
        "FROM services s JOIN backup_configs b ON b.service_id = s.id "
        "WHERE s.name = ?",
        (service,),
    )
    check(len(rows) == 1, f"fresh-db: service {service} absent from projection")
    row = rows[0]
    check(bool(row["enabled"]), "fresh-db: backup_config.enabled false")
    check(int(row["retention"]) == 14, f"fresh-db: retention={row['retention']} != 14")


def run_cycle(args: argparse.Namespace) -> None:
    service = args.service
    service_dir = Path(args.services_path) / "public" / service
    db_path = args.db
    api = ApiClient(args.base_url, args.token)
    retention_days = 14

    if args.mode == "existing":
        check_existing_db_invariants(db_path, service)
        log_step("existing-db startup invariants OK (FS wins, backup_records kept)")
    else:
        check_fresh_db_invariants(db_path, service)
        log_step("fresh-db startup projection OK")

    # 1. create через API
    created = api.request(
        "POST", f"/api/backups/{service}/backup", {"dry_run": False, "reason": "staging-e2e"}
    )
    check(isinstance(created, dict) and created.get("success") is True, f"create response: {created!r}")
    snapshot_id = created.get("snapshot_id")
    check(
        isinstance(snapshot_id, str) and bool(MANIFEST_ID_RE.fullmatch(snapshot_id)),
        f"create returned invalid snapshot_id: {snapshot_id!r}",
    )
    log_step(f"create OK snapshot_id={snapshot_id}")

    # Снапшот реально есть в Kopia и непустой.
    snap = find_snapshot(snapshot_id)
    check(snap is not None, f"snapshot {snapshot_id} not found in Kopia")
    source = snap.get("source") or {}
    check(source.get("host") == service, f"snapshot host mismatch: {source.get('host')!r}")
    summ = (snap.get("rootEntry") or {}).get("summ") or {}
    files = int(summ.get("files") or 0)
    size = int(summ.get("size") or 0)
    check(files >= 1 and size > 0, f"snapshot is empty: summ={summ!r}")
    log_step(f"kopia snapshot non-empty: files={files} size={size}")

    # 2. list через API + БД
    listed = api.request("GET", f"/api/backups/{service}")
    check(isinstance(listed, list), f"list response: {listed!r}")
    match = [item for item in listed if item.get("snapshot_id") == snapshot_id]
    check(len(match) == 1, f"list does not contain created snapshot: {listed!r}")
    check(match[0].get("status") == "created", f"list status={match[0].get('status')!r}")
    check(
        int(match[0].get("retention_days")) == retention_days,
        f"list retention_days={match[0].get('retention_days')!r}",
    )
    db_record = db_query(
        db_path,
        "SELECT service_name, status, retention_days FROM backup_records WHERE snapshot_id = ?",
        (snapshot_id,),
    )
    check(len(db_record) == 1, "BackupRecord not persisted")
    check(db_record[0]["status"] == "created", f"DB status={db_record[0]['status']!r}")
    check(
        int(db_record[0]["retention_days"]) == retention_days,
        f"DB retention_days={db_record[0]['retention_days']!r}",
    )
    log_step("list OK (API + BackupRecord)")

    # 3. restore через API: файлы реально возвращаются
    expected_records = (service_dir / "data" / "records.json").read_text(encoding="utf-8")
    expected_service_yml = (service_dir / "service.yml").read_text(encoding="utf-8")
    restore_target = f"/services/.staging-restore-{snapshot_id}"
    restore_result = api.request(
        "POST",
        f"/api/backups/{service}/restore/{snapshot_id}",
        {"target": restore_target, "force": False},
    )
    check(
        isinstance(restore_result, dict) and restore_result.get("success") is True,
        f"restore response: {restore_result!r}",
    )
    restored_dir = Path(restore_target)
    try:
        restored_records = restored_dir / "data" / "records.json"
        restored_yml = restored_dir / "service.yml"
        check(restored_records.is_file(), "restore did not return data/records.json")
        check(
            restored_records.read_text(encoding="utf-8") == expected_records,
            "restored data/records.json content mismatch",
        )
        check(restored_yml.is_file(), "restore did not return service.yml")
        check(
            restored_yml.read_text(encoding="utf-8") == expected_service_yml,
            "restored service.yml content mismatch",
        )
    finally:
        shutil.rmtree(restored_dir, ignore_errors=True)
    log_step("restore OK (files returned and contents match)")

    # 4. delete через API: BackupRecord -> deleted, снапшот удалён из Kopia
    deleted = api.request("DELETE", f"/api/backups/snapshot/{snapshot_id}")
    check(
        isinstance(deleted, dict) and deleted.get("success") is True,
        f"delete response: {deleted!r}",
    )
    check(find_snapshot(snapshot_id) is None, "snapshot still present in Kopia after delete")
    after_delete = api.request("GET", f"/api/backups/{service}")
    check(
        all(item.get("snapshot_id") != snapshot_id for item in after_delete),
        "deleted snapshot still listed by API",
    )
    db_after_delete = db_query(
        db_path,
        "SELECT status FROM backup_records WHERE snapshot_id = ?",
        (snapshot_id,),
    )
    check(
        len(db_after_delete) == 1 and db_after_delete[0]["status"] == "deleted",
        f"BackupRecord after delete: {db_after_delete!r}",
    )
    stale_restore = api.request(
        "POST",
        f"/api/backups/{service}/restore/{snapshot_id}",
        {"target": restore_target, "force": False},
        expect_status=409,
    )
    check(isinstance(stale_restore, dict), "restore deleted snapshot should return 409")
    log_step("delete OK (status=deleted, snapshot removed from Kopia)")

    # 5. retention: старые снапшоты удаляются, самый свежий сохраняется
    now = datetime.now(UTC)
    old_snapshots = []
    for days_ago in (20, 15):
        when = now - timedelta(days=days_ago)
        old_id = create_old_kopia_snapshot(service, service_dir, when)
        insert_backup_record(service, old_id, when, retention_days=retention_days)
        old_snapshots.append(old_id)
    # Свежий снапшот через API (первый удалён в шаге delete).
    fresh_created = api.request(
        "POST", f"/api/backups/{service}/backup", {"dry_run": False, "reason": "staging-e2e-retention"}
    )
    fresh_id = fresh_created.get("snapshot_id")
    check(
        isinstance(fresh_id, str) and bool(MANIFEST_ID_RE.fullmatch(fresh_id)),
        f"fresh snapshot invalid id: {fresh_id!r}",
    )
    log_step(f"retention setup: old={old_snapshots} fresh={fresh_id}")

    result, audit_lines = asyncio.run(
        apply_retention_via_facade(service, retention_days, "staging-e2e")
    )
    check(result.is_ok, f"facade retention failed: {result.error!r}")
    report = result.ok
    check(report is not None, "facade retention returned no report")
    check(
        set(old_snapshots).issubset(set(report.deleted_ids)),
        f"retention did not delete old snapshots: report={report!r}",
    )
    check(
        fresh_id in report.kept_ids,
        f"retention did not keep newest: report={report!r}",
    )
    for old_id in old_snapshots:
        check(find_snapshot(old_id) is None, f"old snapshot {old_id} still in Kopia")
    check(find_snapshot(fresh_id) is not None, "newest snapshot missing after retention")

    db_old = db_query(
        db_path,
        "SELECT snapshot_id, status FROM backup_records WHERE snapshot_id IN (?, ?)",
        tuple(old_snapshots),
    )
    check(len(db_old) == 2 and all(row["status"] == "deleted" for row in db_old), f"old records: {db_old!r}")
    db_fresh = db_query(
        db_path,
        "SELECT status, retention_days FROM backup_records WHERE snapshot_id = ?",
        (fresh_id,),
    )
    check(
        len(db_fresh) == 1
        and db_fresh[0]["status"] == "created"
        and int(db_fresh[0]["retention_days"]) == retention_days,
        f"fresh record: {db_fresh!r}",
    )
    check(
        any('"action": "backup.retention"' in line and '"username": "staging-e2e"' in line for line in audit_lines),
        f"retention audit missing: {audit_lines!r}",
    )
    log_step("retention OK (old deleted, newest kept, audit recorded)")

    # existing-db: историческая запись backup_records сохранена после цикла
    if args.mode == "existing":
        check_existing_db_invariants(db_path, service)
        log_step("existing-db historical backup_record preserved after cycle")

    # 6. export логов через API (непустой файл)
    raw_export = api.request(
        "GET", f"/api/logs/service/{service}/export", raw=True
    )
    check(isinstance(raw_export, (bytes, bytearray)), "export returned non-bytes body")
    text_export = bytes(raw_export).decode("utf-8", errors="replace")
    check(len(raw_export) > 0 and "staging-sample" in text_export, f"export is empty: {text_export[:200]!r}")
    log_step(f"export OK ({len(raw_export)} bytes)")

    print(
        json.dumps(
            {
                "mode": args.mode,
                "service": service,
                "deleted_snapshot": snapshot_id,
                "retention_deleted": list(report.deleted_ids),
                "retention_kept": list(report.kept_ids),
                "fresh_snapshot": fresh_id,
                "export_bytes": len(raw_export),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("fresh", "existing"), required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", required=True)
    parser.add_argument("--service", default="staging-sample")
    parser.add_argument("--services-path", default="/services")
    parser.add_argument("--db", default="/data/master.db")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s %(message)s")
    try:
        run_cycle(args)
    except Failure as exc:
        print(f"[e2e-cycle] FAIL: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[e2e-cycle] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise
    print("[e2e-cycle] ALL CHECKS PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
