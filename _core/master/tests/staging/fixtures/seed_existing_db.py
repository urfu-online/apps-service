#!/usr/bin/env python3
"""Seed existing-DB fixture для staging-харнесса (T0.2).

Запускается внутри контейнера Master (там уже создана схема и доступен python3):
    python /fixtures/seed_existing_db.py /data/master.db

Добавляет в существующую SQLite-БД:
  - устаревший сервис `staging-stale` (отсутствует в FS-каталоге) с BackupConfig;
  - устаревшую строку BackupConfig для `staging-sample` (retention=1 вместо 14 из
    манифеста) — T2.1 backfill/reconciliation должен перезаписать её FS-значением;
  - историческую запись `backup_records` для `staging-sample` — синхронизация
    конфигурации не должна её удалять.

Скрипт идемпотентен: повторный запуск не падает на дубликатах.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

STALE_SERVICE = "staging-stale"
FIXTURE_SERVICE = "staging-sample"
EXISTING_SNAPSHOT_ID = "kStagingExistingRecord0001"


def _ensure_schema_tables(conn: sqlite3.Connection) -> None:
    required = {"services", "backup_configs", "backup_records"}
    existing = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    missing = sorted(required - existing)
    if missing:
        raise SystemExit(
            "Missing tables in existing DB fixture: "
            f"{missing}. Initialize schema via Master first (see README)."
        )


def _insert_service(
    conn: sqlite3.Connection,
    name: str,
    display_name: str,
    version: str,
    visibility: str,
) -> int | None:
    row = conn.execute("SELECT id FROM services WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return int(row[0])
    cursor = conn.execute(
        """
        INSERT INTO services (name, display_name, version, description, type,
                              visibility, status, tags, is_active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            name,
            display_name,
            version,
            "staging existing-db seed",
            "DOCKER_COMPOSE",
            visibility,
            "UNKNOWN",
            "[]",
        ),
    )
    return int(cursor.lastrowid)


def _upsert_backup_config(
    conn: sqlite3.Connection,
    service_id: int,
    *,
    enabled: int,
    schedule: str,
    retention: int,
) -> None:
    row = conn.execute(
        "SELECT id FROM backup_configs WHERE service_id = ?", (service_id,)
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO backup_configs (service_id, enabled, schedule, retention,
                                        paths, databases)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (service_id, enabled, schedule, retention, "[]", "[]"),
        )
    else:
        conn.execute(
            """
            UPDATE backup_configs
               SET enabled = ?, schedule = ?, retention = ?
             WHERE service_id = ?
            """,
            (enabled, schedule, retention, service_id),
        )


def _insert_existing_backup_record(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT id FROM backup_records WHERE snapshot_id = ?",
        (EXISTING_SNAPSHOT_ID,),
    ).fetchone()
    if row is not None:
        return
    conn.execute(
        """
        INSERT INTO backup_records (service_name, snapshot_id, status, created_at,
                                    size_bytes, retention_days)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            FIXTURE_SERVICE,
            EXISTING_SNAPSHOT_ID,
            "created",
            "2026-01-01 00:00:00",
            4096,
            14,
        ),
    )


def seed(db_path: Path) -> None:
    if not db_path.exists():
        raise SystemExit(f"Existing DB fixture not found: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        _ensure_schema_tables(conn)

        stale_id = _insert_service(
            conn,
            STALE_SERVICE,
            "Stale Staging Service",
            "0.9.0",
            "PUBLIC",
        )
        if stale_id is not None:
            _upsert_backup_config(
                conn,
                stale_id,
                enabled=1,
                schedule="0 3 * * *",
                retention=1,
            )

        fixture_id = _insert_service(
            conn,
            FIXTURE_SERVICE,
            "Staging Backup Fixture (stale SQL)",
            "0.1.0",
            "PUBLIC",
        )
        if fixture_id is not None:
            _upsert_backup_config(
                conn,
                fixture_id,
                enabled=1,
                schedule="0 3 * * *",
                retention=1,
            )

        _insert_existing_backup_record(conn)
        conn.commit()
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} /path/to/master.db", file=sys.stderr)
        return 2
    seed(Path(argv[1]))
    print(f"Seeded existing DB fixture: {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
