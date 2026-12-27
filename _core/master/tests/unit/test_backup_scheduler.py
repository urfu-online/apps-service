"""Тесты планировщика бэкапов (T2.6, X9/B1–B7, ADR-005/ADR-006).

Покрывают:
- детерминированную due-логику ``CronSchedule``/``ScheduledBackupRunner`` по
  явному UTC времени и реальному ``croniter`` (без патча bound-import):
  daily не due в 14:00, due на точной границе ``02:00:00.000``/``02:00:00.500``,
  отсутствие дубля на повторном тике, следующий день, every-minute ровно раз
  в минуту, смена schedule/enabled/удаление/невалидный cron, рестарт и
  пропущенный тик без catch-up, UTC-граница;
- ``SchedulerStateStore``: fingerprint ``(cron, expression, UTC)``,
  ``last_processed_at``/``last_success_at``/``last_error_at``/``in_flight``,
  обновление состояния только после завершения операции;
- scheduler-cycle: create+retention ровно один раз, principal scheduler,
  lock timeout 0 → skip с аудитом, ошибка одного сервиса не мешает следующему,
  retention не маскирует успех create, notifier изолирован, отсутствие
  fallback ``schedule_loop``, startup/отмена/kill, typed not_configured;
- цикл: poll 60, один sleep в конце итерации, backoff 60→120→240→300 (cap) и
  сброс на успехе, ошибки сервисов backoff не запускают, отмена вызывает
  ``cancel_all``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from app.application.backup_operations import (
    BackupOperations,
    OperationError,
    OperationResult,
    RetentionReport,
)
from app.core.access import Principal
from app.core.audit import AuditAction, AuditOutcome
from app.models.backup import BackupRecord
from app.services.backup_scheduler import (
    ACTION_CREATED,
    ACTION_CREATE_FAILED,
    ACTION_SKIPPED_IN_FLIGHT,
    ACTION_SKIPPED_LOCK_BUSY,
    ACTION_SKIPPED_NOT_CONFIGURED,
    SCHEDULER_PRINCIPAL,
    CronSchedule,
    DueDecision,
    SchedulerOutcome,
    SchedulerStateStore,
    SchedulerTick,
    ScheduledBackupRunner,
    backup_scheduler,
)
from app.services.config_catalog import BackupServiceConfig, ServiceConfig
from app.services.kopia.locks import OperationLocks, service_key
from app.services.kopia.models import (
    KopiaOutcome,
    KopiaOutcomeKind,
    RetentionReport as KopiaRetentionReport,
    SnapshotInfo,
)
from app.services.kopia.paths import ServicePathResolver

UTC = timezone.utc


def utc(
    year: int = 2026,
    month: int = 12,
    day: int = 27,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
    microsecond: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=UTC)


# ──────────────────────────────────────────────
# Fixtures/fakes
# ──────────────────────────────────────────────


def _service(
    name: str,
    *,
    enabled: bool = True,
    schedule: str = "0 2 * * *",
    retention_days: int = 7,
    visibility: str = "public",
    path: Path | None = None,
) -> ServiceConfig:
    return ServiceConfig(
        name=name,
        visibility=visibility,
        backup=BackupServiceConfig(
            enabled=enabled,
            schedule=schedule,
            retention_days=retention_days,
        ),
        path=path,
    )


class _Catalog:
    """In-memory каталог на декларативных ``ServiceConfig`` (без env/SQL)."""

    def __init__(self, services: list[ServiceConfig] | dict[str, ServiceConfig] | None = None):
        if isinstance(services, dict):
            self._services = dict(services)
        else:
            self._services = {service.name: service for service in (services or [])}

    def list_services(self) -> list[ServiceConfig]:
        return sorted(self._services.values(), key=lambda service: service.name)

    def get_service(self, name: str) -> ServiceConfig | None:
        return self._services.get(name)

    @property
    def services(self) -> dict[str, ServiceConfig]:
        return dict(self._services)

    def replace(self, service: ServiceConfig | None, name: str | None = None) -> None:
        if service is None:
            if name is not None:
                self._services.pop(name, None)
            return
        self._services[service.name] = service


class _BrokenCatalog:
    def list_services(self):
        raise RuntimeError("catalog unavailable")


class _FakeOperations:
    """Fake ``BackupOperations``: записывает вызовы и возвращает typed-результаты."""

    def __init__(self) -> None:
        self.create_calls: list[dict[str, Any]] = []
        self.retention_calls: list[dict[str, Any]] = []
        self.create_errors: dict[str, OperationError] = {}
        self.retention_errors: dict[str, OperationError] = {}
        self.create_raises: dict[str, Exception] = {}
        self.create_hook: Callable[..., Any] | None = None
        self.retention_hook: Callable[..., Any] | None = None
        self._counter = 0

    async def create(
        self,
        service_name: str,
        principal=None,
        dry_run=False,
        lock_timeout_s=None,
        *,
        ctx=None,
    ):
        self.create_calls.append(
            {
                "service": service_name,
                "principal": principal,
                "dry_run": dry_run,
                "lock_timeout_s": lock_timeout_s,
                "ctx": ctx,
            }
        )
        if self.create_hook is not None:
            return await self.create_hook(service_name, ctx)
        if service_name in self.create_raises:
            raise self.create_raises[service_name]
        error = self.create_errors.get(service_name)
        if error is not None:
            return OperationResult(error=error)
        self._counter += 1
        record = BackupRecord(
            service_name=service_name,
            snapshot_id=f"k{self._counter:04d}abc",
            status="created",
            created_at=datetime.now(UTC),
            size_bytes=100 + self._counter,
            retention_days=7,
        )
        return OperationResult(ok=record)

    async def retention(
        self,
        service_name: str,
        retention_days: int,
        principal=None,
        lock_timeout_s=None,
        *,
        ctx=None,
    ):
        self.retention_calls.append(
            {
                "service": service_name,
                "retention_days": retention_days,
                "principal": principal,
                "lock_timeout_s": lock_timeout_s,
                "ctx": ctx,
            }
        )
        if self.retention_hook is not None:
            return await self.retention_hook(service_name, retention_days, ctx)
        error = self.retention_errors.get(service_name)
        if error is not None:
            return OperationResult(error=error)
        return OperationResult(ok=RetentionReport(service=service_name))


class _FakeNotifier:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.completed: list[tuple] = []
        self.failed: list[tuple] = []

    async def send_backup_completed(self, service_name, manifest_id, size):
        if self.fail:
            raise RuntimeError("notifier unavailable")
        self.completed.append((service_name, manifest_id, size))

    async def send_backup_failed(self, service_name, error):
        if self.fail:
            raise RuntimeError("notifier unavailable")
        self.failed.append((service_name, error))


class _RecordingAuditSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def record(self, event) -> None:
        self.events.append(event)


class _NoopRepository:
    async def get_by_snapshot(self, snapshot_id):
        return None

    async def insert(self, record):
        return record

    async def mark_deleted(self, snapshot_id):
        return None


def _make_runner(
    services: list[ServiceConfig] | dict[str, ServiceConfig] | None = None,
    *,
    operations: _FakeOperations | None = None,
    notifier: Any | None = None,
    catalog: Any | None = None,
    **kwargs,
):
    catalog_obj = catalog if catalog is not None else _Catalog(services)
    ops = operations if operations is not None else _FakeOperations()
    runner = ScheduledBackupRunner(
        catalog=catalog_obj,
        operations=ops,
        notifier=notifier,
        **kwargs,
    )
    return runner, ops, catalog_obj


async def _baseline_tick(runner: ScheduledBackupRunner, now: datetime):
    """Первый тик: устанавливает baseline ``now`` (без запуска бэкапов)."""
    immediate = runner.run_tick(now)
    await runner.wait_for_tasks(timeout=1.0)
    return immediate


# ──────────────────────────────────────────────
# B1: CronSchedule / due-матрица
# ──────────────────────────────────────────────


def test_cron_schedule_fingerprint_and_boundary_last_fire():
    schedule = CronSchedule("0 2 * * *")
    assert schedule.timezone == "UTC"
    assert schedule.fingerprint == ("cron", "0 2 * * *", "UTC")

    exact = utc(hour=2, minute=0, second=0, microsecond=0)
    slightly_after = utc(hour=2, minute=0, second=0, microsecond=500_000)
    later_same_day = utc(hour=14)
    assert schedule.last_fire(exact) == exact
    assert schedule.last_fire(slightly_after) == exact
    assert schedule.last_fire(later_same_day) == exact
    assert schedule.last_fire(utc(day=28, hour=1, minute=59)) == exact


def test_cron_schedule_rejects_naive_now_and_invalid_expression():
    schedule = CronSchedule("0 2 * * *")
    with pytest.raises(ValueError, match="timezone-aware"):
        schedule.last_fire(datetime(2026, 12, 27, 2, 0, 0))
    with pytest.raises(ValueError, match="Invalid cron expression"):
        CronSchedule("invalid-cron")
    with pytest.raises(ValueError, match="UTC"):
        CronSchedule("0 2 * * *", timezone="Europe/Moscow")


@pytest.mark.asyncio
async def test_daily_service_not_due_at_14_00():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    # Baseline после утреннего срабатывания (03:00) — в 14:00 сервис не due.
    await _baseline_tick(runner, utc(hour=3))

    assert runner.due_services(utc(hour=14)) == []
    assert ops.create_calls == []
    decisions = runner.evaluate(utc(hour=14, minute=30))
    assert [d.due for d in decisions] == [False]
    assert decisions[0].reason == "not_due"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "now",
    [
        utc(day=27, hour=2, minute=0, second=0, microsecond=0),
        utc(day=27, hour=2, minute=0, second=0, microsecond=500_000),
        utc(day=27, hour=2, minute=0, second=30),
    ],
)
async def test_daily_service_due_on_exact_boundary_and_window(now):
    runner, _ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    await _baseline_tick(runner, utc(day=27, hour=1))

    due = runner.due_services(now)
    assert [d.service_name for d in due] == ["demo"]
    assert due[0].fire_time == utc(day=27, hour=2)
    assert due[0].reason == "due"


@pytest.mark.asyncio
async def test_repeated_tick_does_not_duplicate_run_and_updates_state_after_completion():
    runner, ops, _catalog = _make_runner(
        [_service("demo", schedule="0 2 * * *", retention_days=14)]
    )
    await _baseline_tick(runner, utc(hour=1))

    fire = utc(hour=2)
    runner.run_tick(fire)
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1
    assert len(ops.retention_calls) == 1
    assert outcomes[0].action == ACTION_CREATED
    assert outcomes[0].retention_outcome == "ok"

    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == fire
    assert state.last_success_at == fire
    assert state.last_error_at is None
    assert state.in_flight is False

    # Повторный тик на том же срабатывании/через 30с — дубля нет.
    runner.run_tick(utc(hour=2, second=30))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1
    assert runner.due_services(utc(hour=2, minute=59)) == []


@pytest.mark.asyncio
async def test_daily_service_due_again_next_day():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    await _baseline_tick(runner, utc(day=27, hour=1))

    runner.run_tick(utc(day=27, hour=2))
    await runner.wait_for_tasks(timeout=1.0)
    runner.run_tick(utc(day=28, hour=2))
    await runner.wait_for_tasks(timeout=1.0)

    assert [call["service"] for call in ops.create_calls] == ["demo", "demo"]
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_success_at == utc(day=28, hour=2)


@pytest.mark.asyncio
async def test_every_minute_service_runs_exactly_once_per_minute():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="* * * * *")])
    await _baseline_tick(runner, utc(hour=2, minute=0, second=0))

    # Та же минута — не due (baseline уже 02:00:00).
    assert runner.due_services(utc(hour=2, minute=0, second=30)) == []

    runner.run_tick(utc(hour=2, minute=1, second=0))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1

    # В пределах той же минуты повторно не запускается.
    runner.run_tick(utc(hour=2, minute=1, second=30))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1

    runner.run_tick(utc(hour=2, minute=2, second=0))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 2
    assert runner.state_store.get("demo").last_success_at == utc(hour=2, minute=2)


@pytest.mark.asyncio
async def test_schedule_change_resets_state_with_baseline_now():
    demo = _service("demo", schedule="0 2 * * *")
    runner, ops, catalog = _make_runner([demo])
    await _baseline_tick(runner, utc(hour=1))
    runner.run_tick(utc(hour=2))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1

    # Смена расписания: старое срабатывание 02:00 не должно дать ложный due.
    catalog.replace(_service("demo", schedule="0 3 * * *"))
    changed_at = utc(hour=2, minute=0, second=0, microsecond=500_000)
    assert runner.due_services(changed_at) == []
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.fingerprint == ("cron", "0 3 * * *", "UTC")
    assert state.last_processed_at == changed_at
    assert state.last_outcome == "baseline"

    due = runner.due_services(utc(hour=3))
    assert [d.service_name for d in due] == ["demo"]
    assert due[0].fire_time == utc(hour=3)


@pytest.mark.asyncio
async def test_enabled_false_removes_state_and_reenable_baselines_now():
    runner, ops, catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    await _baseline_tick(runner, utc(hour=1))
    assert runner.state_store.get("demo") is not None

    catalog.replace(_service("demo", enabled=False))
    assert runner.due_services(utc(hour=2)) == []
    assert runner.state_store.get("demo") is None
    runner.run_tick(utc(hour=2))
    await runner.wait_for_tasks(timeout=1.0)
    assert ops.create_calls == []

    # Повторное включение — baseline = now, без немедленного запуска старого fire.
    catalog.replace(_service("demo", enabled=True, schedule="0 2 * * *"))
    assert runner.due_services(utc(hour=2, second=30)) == []
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=2, second=30)


@pytest.mark.asyncio
async def test_removed_service_state_cleared_and_not_scheduled():
    runner, ops, catalog = _make_runner(
        [
            _service("demo", schedule="0 2 * * *"),
            _service("gone", schedule="0 2 * * *"),
        ]
    )
    await _baseline_tick(runner, utc(hour=1))
    assert runner.state_store.get("gone") is not None

    catalog.replace(None, name="gone")
    assert [d.service_name for d in runner.due_services(utc(hour=2))] == ["demo"]
    assert runner.state_store.get("gone") is None

    runner.run_tick(utc(hour=2))
    await runner.wait_for_tasks(timeout=1.0)
    assert [call["service"] for call in ops.create_calls] == ["demo"]


@pytest.mark.asyncio
async def test_invalid_cron_is_skipped_with_warning_and_other_services_work(caplog):
    runner, ops, _catalog = _make_runner(
        [
            _service("bad", schedule="invalid-cron"),
            _service("good", schedule="0 2 * * *"),
        ]
    )
    with caplog.at_level("WARNING"):
        decisions = runner.evaluate(utc(hour=1))
    assert [d.service_name for d in decisions] == ["good"]
    assert any("Invalid cron schedule" in record.message for record in caplog.records)
    assert runner.state_store.get("bad") is None

    await _baseline_tick(runner, utc(hour=1))
    runner.run_tick(utc(hour=2))
    await runner.wait_for_tasks(timeout=1.0)
    assert [call["service"] for call in ops.create_calls] == ["good"]


@pytest.mark.asyncio
async def test_restart_does_not_catch_up_missed_fire():
    # Новый процесс = новый пустой state store; первый тик в 14:00 — baseline 14:00.
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    assert runner.due_services(utc(hour=14)) == []
    runner.run_tick(utc(hour=14))
    await runner.wait_for_tasks(timeout=1.0)
    assert ops.create_calls == []
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=14)
    assert state.last_outcome == "baseline"


@pytest.mark.asyncio
async def test_missed_ticks_in_process_run_once_without_catch_up():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="* * * * *")])
    await _baseline_tick(runner, utc(hour=2, minute=0, second=0))

    # Тик задержался на ~5 минут: multiple fires, но запуск ровно один (последний fire).
    due = runner.due_services(utc(hour=2, minute=5, second=30))
    assert [d.fire_time for d in due] == [utc(hour=2, minute=5, second=0)]

    runner.run_tick(utc(hour=2, minute=5, second=30))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=2, minute=5, second=30)


@pytest.mark.asyncio
async def test_utc_boundary_with_aware_non_utc_now():
    runner, _ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    await _baseline_tick(runner, utc(hour=1))

    # 05:00+03:00 == 02:00 UTC → due на 02:00 UTC.
    msk = timezone(timedelta(hours=3))
    due = runner.due_services(datetime(2026, 12, 27, 5, 0, 0, tzinfo=msk))
    assert [d.service_name for d in due] == ["demo"]
    assert due[0].fire_time == utc(hour=2)

    with pytest.raises(ValueError, match="timezone-aware"):
        runner.due_services(datetime(2026, 12, 27, 2, 0, 0))


# ──────────────────────────────────────────────
# B2 / SchedulerStateStore
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_attempt_not_success_and_retries_on_next_cron_fire_only():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    ops.create_errors["demo"] = OperationError(kind="kopia_failed", reason="boom")
    await _baseline_tick(runner, utc(day=27, hour=1))

    fire = utc(day=27, hour=2)
    runner.run_tick(fire)
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    assert outcomes[0].action == ACTION_CREATE_FAILED
    assert len(ops.create_calls) == 1
    assert ops.retention_calls == []

    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == fire
    assert state.last_success_at is None
    assert state.last_error_at == fire
    assert state.last_outcome == ACTION_CREATE_FAILED

    # Немедленного retry-цикла нет: в пределах того же fire not due.
    runner.run_tick(utc(day=27, hour=2, minute=1))
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 1

    # Следующее cron-срабатывание (следующий день) — повтор.
    ops.create_errors.pop("demo")
    runner.run_tick(utc(day=28, hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    assert outcomes[0].action == ACTION_CREATED
    assert len(ops.create_calls) == 2
    state = runner.state_store.get("demo")
    assert state.last_success_at == utc(day=28, hour=2)
    assert state.last_error_at == fire  # успех не перетирает историю ошибки


def test_state_store_reconcile_removes_and_resets_without_shared_state():
    store = SchedulerStateStore()
    changed_at_baseline = store.reconcile(
        {
            "a": ("cron", "0 2 * * *", "UTC"),
            "b": ("cron", "0 3 * * *", "UTC"),
        },
        utc(hour=1),
    )
    assert changed_at_baseline == ["a", "b"]
    store.mark_in_flight("a", ("cron", "0 2 * * *", "UTC"))
    assert store.get("a").in_flight is True

    # Удаление b и смена расписания a → baseline now, in_flight сброшен.
    changed = store.reconcile({"a": ("cron", "0 4 * * *", "UTC")}, utc(hour=2))
    assert set(changed) == {"a", "b"}
    assert store.get("b") is None
    state_a = store.get("a")
    assert state_a.fingerprint == ("cron", "0 4 * * *", "UTC")
    assert state_a.last_processed_at == utc(hour=2)
    assert state_a.in_flight is False

    # Второй store изолирован (нет глобального состояния между тестами/рунерами).
    other = SchedulerStateStore()
    assert other.names() == []


@pytest.mark.asyncio
async def test_runner_with_real_service_manifest_and_config_catalog(tmp_path, monkeypatch):
    for key in (
        "KOPIA_REPOSITORY",
        "KOPIA_REPOSITORY_PASSWORD",
        "KOPIA_SERVER_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.database import Base
    from app.models.service import Service as _ServiceRow  # noqa: F401 — регистрирует таблицы
    from app.repositories.config_projection import ConfigProjection
    from app.services.config_catalog import ServiceConfigCatalog
    from app.services.discovery import ServiceManifest

    engine = create_engine(
        f"sqlite:///{tmp_path / 'scheduler-unit.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    try:
        catalog = ServiceConfigCatalog(
            ConfigProjection(sessionmaker(bind=engine)),
            services_root=tmp_path / "services",
            core_root=tmp_path / "_core",
        )
        manifest = ServiceManifest(
            name="demo",
            visibility="public",
            backup={
                "enabled": True,
                "schedule": "0 2 * * *",
                "retention_days": 17,
            },
        )
        report = catalog.sync([manifest])
        assert report.ok and report.created == 1
        assert catalog.get_service("demo").backup.retention_days == 17

        runner, ops, _catalog = _make_runner(catalog=catalog)
        await _baseline_tick(runner, utc(hour=1))
        runner.run_tick(utc(hour=2))
        outcomes = await runner.wait_for_tasks(timeout=1.0)

        assert outcomes[0].action == ACTION_CREATED
        assert outcomes[0].retention_outcome == "ok"
        assert ops.create_calls[0]["service"] == "demo"
        assert ops.retention_calls[0]["retention_days"] == 17
    finally:
        engine.dispose()


# ──────────────────────────────────────────────
# B3/B5/B6: scheduler-cycle
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_and_retention_once_with_scheduler_principal_and_catalog_retention():
    runner, ops, _catalog = _make_runner(
        [_service("demo", schedule="0 2 * * *", retention_days=21)]
    )
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert len(ops.create_calls) == 1
    assert len(ops.retention_calls) == 1
    create_call = ops.create_calls[0]
    retention_call = ops.retention_calls[0]
    assert create_call["service"] == "demo"
    assert create_call["principal"] == SCHEDULER_PRINCIPAL
    assert create_call["principal"].user_id == "scheduler"
    assert create_call["principal"].username == "scheduler"
    assert create_call["principal"].auth_provider == "internal"
    assert create_call["principal"].roles == ("scheduler",)
    assert create_call["dry_run"] is False
    assert create_call["lock_timeout_s"] == 0.0
    assert create_call["ctx"].cancel_event is runner.cancel_event
    assert retention_call["retention_days"] == 21
    assert retention_call["principal"] == SCHEDULER_PRINCIPAL
    assert retention_call["lock_timeout_s"] == 0.0
    assert retention_call["ctx"].cancel_event is runner.cancel_event

    assert outcomes[0].action == ACTION_CREATED
    assert outcomes[0].retention_outcome == "ok"
    assert outcomes[0].snapshot_id == "k0001abc"


@pytest.mark.asyncio
async def test_lock_busy_from_real_facade_skips_with_audit_and_no_retention(tmp_path):
    services_root = tmp_path / "services"
    service_dir = services_root / "public" / "demo"
    service_dir.mkdir(parents=True)
    (service_dir / "data.txt").write_text("payload", encoding="utf-8")

    service = _service(
        "demo",
        retention_days=5,
        path=service_dir,
    )
    catalog = _Catalog([service])
    gateway = SimpleNamespace(create_calls=[], retention_calls=[])

    async def create_snapshot(service, source_path, tags=None, ctx=None):
        gateway.create_calls.append((service, str(source_path)))
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id="k999abc",
                service=service,
                timestamp=utc(),
            ),
        )

    async def apply_retention(service, retention_days, ctx=None):
        gateway.retention_calls.append((service, retention_days))
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=KopiaRetentionReport(service=service),
        )

    gateway.create_snapshot = create_snapshot
    gateway.apply_retention = apply_retention
    audit = _RecordingAuditSink()
    locks = OperationLocks(default_timeout_s=5.0)
    ops = BackupOperations(
        repository=_NoopRepository(),
        gateway=gateway,
        catalog=catalog,
        resolver=ServicePathResolver(services_root, tmp_path / "_core"),
        locks=locks,
        audit_sink=audit,
        lock_timeout_s=5.0,
    )
    runner = ScheduledBackupRunner(catalog=catalog, operations=ops)
    await _baseline_tick(runner, utc(hour=1))

    async with locks.acquire(service_key("demo"), timeout_s=0) as acquired:
        assert acquired
        runner.run_tick(utc(hour=2))
        outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert outcomes[0].action == ACTION_SKIPPED_LOCK_BUSY
    assert outcomes[0].retention_outcome == "skipped"
    assert gateway.create_calls == []
    assert gateway.retention_calls == []
    assert audit.events, "facade must audit lock contention"
    event = audit.events[-1]
    assert event.principal == SCHEDULER_PRINCIPAL
    assert event.action == AuditAction.BACKUP_CREATE
    assert event.outcome == AuditOutcome.CONFLICT
    assert event.error_code == "operation_in_progress"

    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=2)
    assert state.last_success_at is None
    assert state.last_outcome == ACTION_SKIPPED_LOCK_BUSY


@pytest.mark.asyncio
async def test_error_of_one_service_does_not_block_next():
    notifier = _FakeNotifier()
    runner, ops, _catalog = _make_runner(
        [
            _service("bad", schedule="0 2 * * *"),
            _service("good", schedule="0 2 * * *"),
        ],
        notifier=notifier,
    )
    ops.create_errors["bad"] = OperationError(kind="kopia_failed", reason="disk full")
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    by_service = {outcome.service_name: outcome for outcome in outcomes}

    assert set(by_service) == {"bad", "good"}
    assert by_service["bad"].action == ACTION_CREATE_FAILED
    assert by_service["good"].action == ACTION_CREATED
    assert set(call["service"] for call in ops.create_calls) == {"bad", "good"}
    assert [call["service"] for call in ops.retention_calls] == ["good"]
    assert notifier.failed and notifier.failed[0][0] == "bad"
    assert notifier.completed and notifier.completed[0][0] == "good"

    assert runner.state_store.get("bad").last_error_at == utc(hour=2)
    assert runner.state_store.get("bad").last_success_at is None
    assert runner.state_store.get("good").last_success_at == utc(hour=2)


@pytest.mark.asyncio
async def test_create_exception_is_isolated_from_other_service():
    runner, ops, _catalog = _make_runner(
        [
            _service("raises", schedule="0 2 * * *"),
            _service("good", schedule="0 2 * * *"),
        ]
    )
    ops.create_raises["raises"] = RuntimeError("unexpected crash")
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    by_service = {outcome.service_name: outcome for outcome in outcomes}
    assert by_service["raises"].action == ACTION_CREATE_FAILED
    assert by_service["good"].action == ACTION_CREATED
    assert runner.state_store.get("raises").last_outcome == ACTION_CREATE_FAILED


@pytest.mark.asyncio
async def test_retention_failure_does_not_mask_create_success_and_exception_isolated():
    runner, ops, _catalog = _make_runner(
        [_service("demo", schedule="0 2 * * *", retention_days=10)]
    )
    ops.retention_errors["demo"] = OperationError(
        kind="kopia_failed", reason="list failed"
    )
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert outcomes[0].action == ACTION_CREATED
    assert outcomes[0].retention_outcome == "failed"
    assert "list failed" in (outcomes[0].reason or "")
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_success_at == utc(hour=2)
    assert state.last_error_at is None
    assert state.last_outcome == ACTION_CREATED
    assert ops.retention_calls[0]["retention_days"] == 10

    # Исключение из retention-вызова тоже не маскирует успех create.
    runner2, ops2, _catalog2 = _make_runner(
        [_service("demo", schedule="0 2 * * *", retention_days=10)]
    )

    async def raise_retention(service_name, retention_days, ctx):
        raise RuntimeError("retention crash")

    ops2.retention_hook = raise_retention
    await _baseline_tick(runner2, utc(hour=1))
    runner2.run_tick(utc(hour=2))
    outcomes2 = await runner2.wait_for_tasks(timeout=1.0)
    assert outcomes2[0].action == ACTION_CREATED
    assert outcomes2[0].retention_outcome == "failed"
    assert runner2.state_store.get("demo").last_success_at == utc(hour=2)


@pytest.mark.asyncio
async def test_notifier_failure_is_isolated(caplog):
    notifier = _FakeNotifier(fail=True)
    runner, ops, _catalog = _make_runner(
        [_service("demo", schedule="0 2 * * *")],
        notifier=notifier,
    )
    await _baseline_tick(runner, utc(hour=1))

    with caplog.at_level("WARNING"):
        runner.run_tick(utc(hour=2))
        outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert outcomes[0].action == ACTION_CREATED
    assert len(ops.create_calls) == 1
    assert len(ops.retention_calls) == 1
    assert any("notifier" in record.message.lower() for record in caplog.records)

    # Ошибка notifier на пути ошибки создания тоже изолирована.
    runner2, ops2, _catalog2 = _make_runner(
        [_service("demo", schedule="0 2 * * *")],
        notifier=_FakeNotifier(fail=True),
    )
    ops2.create_errors["demo"] = OperationError(kind="kopia_failed", reason="boom")
    await _baseline_tick(runner2, utc(hour=1))
    with caplog.at_level("WARNING"):
        runner2.run_tick(utc(hour=2))
        outcomes2 = await runner2.wait_for_tasks(timeout=1.0)
    assert outcomes2[0].action == ACTION_CREATE_FAILED
    assert runner2.state_store.get("demo").last_error_at == utc(hour=2)


@pytest.mark.asyncio
async def test_in_flight_service_is_skipped_on_second_tick():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="* * * * *")])
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_create(service_name, ctx):
        started.set()
        await release.wait()
        return OperationResult(
            ok=BackupRecord(
                service_name=service_name,
                snapshot_id="kslow1",
                status="created",
                created_at=utc(),
                size_bytes=1,
                retention_days=7,
            )
        )

    ops.create_hook = slow_create
    await _baseline_tick(runner, utc(hour=2, minute=0))
    runner.run_tick(utc(hour=2, minute=1))
    await started.wait()

    # Долгий бэкап не блокирует тик; повторный тик в следующую минуту видит in-flight.
    immediate = runner.run_tick(utc(hour=2, minute=2))
    assert [outcome.action for outcome in immediate] == [ACTION_SKIPPED_IN_FLIGHT]
    assert len(ops.create_calls) == 1

    # Пока операция выполняется, last_processed_at ещё старый, last_success_at пуст.
    mid_state = runner.state_store.get("demo")
    assert mid_state is not None
    assert mid_state.in_flight is True
    assert mid_state.last_processed_at == utc(hour=2, minute=0)
    assert mid_state.last_success_at is None

    release.set()
    outcomes = await runner.wait_for_tasks(timeout=1.0)
    assert outcomes[0].action == ACTION_CREATED
    assert runner.state_store.get("demo").in_flight is False
    assert runner.state_store.get("demo").last_success_at == utc(hour=2, minute=1)
    assert runner.state_store.get("demo").last_processed_at == utc(hour=2, minute=1)


@pytest.mark.asyncio
async def test_long_backup_does_not_block_tick_or_other_service():
    runner, ops, _catalog = _make_runner(
        [
            _service("slow", schedule="0 2 * * *"),
            _service("fast", schedule="0 2 * * *"),
        ]
    )
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def create_hook(service_name, ctx):
        if service_name == "slow":
            slow_started.set()
            await release_slow.wait()
        return OperationResult(
            ok=BackupRecord(
                service_name=service_name,
                snapshot_id=f"k{service_name}1",
                status="created",
                created_at=utc(),
                size_bytes=1,
                retention_days=7,
            )
        )

    ops.create_hook = create_hook
    await _baseline_tick(runner, utc(hour=1))

    # run_tick возвращается сразу, не дожидаясь slow-операции.
    runner.run_tick(utc(hour=2))
    await slow_started.wait()
    for _ in range(20):
        if any(call["service"] == "fast" for call in ops.create_calls):
            break
        await asyncio.sleep(0)
    assert any(call["service"] == "fast" for call in ops.create_calls)
    assert len(runner.active_tasks()) == 1

    release_slow.set()
    await runner.wait_for_tasks(timeout=1.0)
    assert len(ops.create_calls) == 2


@pytest.mark.asyncio
async def test_max_concurrency_limits_parallel_service_tasks():
    runner, ops, _catalog = _make_runner(
        [
            _service("a", schedule="0 2 * * *"),
            _service("b", schedule="0 2 * * *"),
        ],
        max_concurrency=1,
    )
    started: list[str] = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def hook(service_name, ctx):
        started.append(service_name)
        if len(started) == 1:
            first_started.set()
        await release.wait()
        return OperationResult(
            ok=BackupRecord(
                service_name=service_name,
                snapshot_id=f"k{service_name}0001",
                status="created",
                created_at=utc(),
                size_bytes=1,
                retention_days=7,
            )
        )

    ops.create_hook = hook
    await _baseline_tick(runner, utc(hour=1))
    runner.run_tick(utc(hour=2))
    await first_started.wait()
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(started) == 1

    release.set()
    await runner.wait_for_tasks(timeout=1.0)
    assert set(started) == {"a", "b"}


@pytest.mark.asyncio
async def test_not_configured_is_typed_skip_without_failing_cycle():
    # Fake-фасад возвращает typed not_configured (как gateway без KOPIA config).
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    ops.create_errors["demo"] = OperationError(
        kind="not_configured", reason="KOPIA_REPOSITORY_PASSWORD is not set"
    )
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert outcomes[0].action == ACTION_SKIPPED_NOT_CONFIGURED
    assert outcomes[0].retention_outcome == "skipped"
    assert ops.retention_calls == []
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=2)
    assert state.last_success_at is None
    assert state.last_error_at is None


@pytest.mark.asyncio
async def test_not_configured_with_real_facade_and_unconfigured_gateway(tmp_path):
    from app.services.kopia import KopiaCliGateway, KopiaConnectionConfig

    services_root = tmp_path / "services"
    service_dir = services_root / "public" / "demo"
    service_dir.mkdir(parents=True)
    (service_dir / "data.txt").write_text("payload", encoding="utf-8")
    catalog = _Catalog([_service("demo", path=service_dir, retention_days=5)])
    audit = _RecordingAuditSink()
    gateway = KopiaCliGateway(
        KopiaConnectionConfig(repository_password=""),
        path_resolver=ServicePathResolver(services_root, tmp_path / "_core"),
    )
    ops = BackupOperations(
        repository=_NoopRepository(),
        gateway=gateway,
        catalog=catalog,
        resolver=ServicePathResolver(services_root, tmp_path / "_core"),
        locks=OperationLocks(),
        audit_sink=audit,
    )
    runner = ScheduledBackupRunner(catalog=catalog, operations=ops)
    await _baseline_tick(runner, utc(hour=1))

    runner.run_tick(utc(hour=2))
    outcomes = await runner.wait_for_tasks(timeout=1.0)

    assert outcomes[0].action == ACTION_SKIPPED_NOT_CONFIGURED
    assert outcomes[0].retention_outcome == "skipped"
    assert audit.events
    assert audit.events[-1].action == AuditAction.BACKUP_CREATE
    assert audit.events[-1].outcome == AuditOutcome.UNAVAILABLE
    assert audit.events[-1].error_code == "not_configured"
    assert audit.events[-1].principal == SCHEDULER_PRINCIPAL
    state = runner.state_store.get("demo")
    assert state is not None
    assert state.last_processed_at == utc(hour=2)
    assert state.last_success_at is None


@pytest.mark.asyncio
async def test_cancel_all_propagates_cancel_event_to_gateway_and_stops_task(tmp_path):
    services_root = tmp_path / "services"
    service_dir = services_root / "public" / "demo"
    service_dir.mkdir(parents=True)
    (service_dir / "data.txt").write_text("payload", encoding="utf-8")
    catalog = _Catalog([_service("demo", path=service_dir, retention_days=3)])

    started = asyncio.Event()
    seen_ctx: dict[str, Any] = {}

    class _CancelGateway:
        def __init__(self):
            self.retention_calls = []

        async def create_snapshot(self, service, source_path, tags=None, ctx=None):
            seen_ctx["ctx"] = ctx
            seen_ctx["event"] = getattr(ctx, "cancel_event", None)
            started.set()
            await ctx.cancel_event.wait()
            return KopiaOutcome(
                kind=KopiaOutcomeKind.CANCELLED, reason="kopia create cancelled"
            )

        async def apply_retention(self, service, retention_days, ctx=None):
            self.retention_calls.append((service, retention_days))
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=KopiaRetentionReport(service=service),
            )

    gateway = _CancelGateway()
    ops = BackupOperations(
        repository=_NoopRepository(),
        gateway=gateway,
        catalog=catalog,
        resolver=ServicePathResolver(services_root, tmp_path / "_core"),
        audit_sink=_RecordingAuditSink(),
    )
    runner = ScheduledBackupRunner(
        catalog=catalog,
        operations=ops,
        cancel_timeout_s=2.0,
    )
    await _baseline_tick(runner, utc(hour=1))
    runner.run_tick(utc(hour=2))
    await started.wait()

    assert seen_ctx["event"] is runner.cancel_event
    assert seen_ctx["event"].is_set() is False

    await runner.cancel_all(timeout_s=2.0)

    assert runner.cancel_event.is_set() is True
    assert runner.active_tasks() == {}
    assert gateway.retention_calls == []
    assert runner.state_store.get("demo").in_flight is False
    outcomes = runner.outcomes
    assert outcomes
    assert outcomes[-1].action == ACTION_CREATE_FAILED
    assert outcomes[-1].reason == "cancelled"


@pytest.mark.asyncio
async def test_cancel_all_has_bounded_wait_for_stubborn_task():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    forever = asyncio.Event()

    async def stubborn_create(service_name, ctx):
        await forever.wait()
        return OperationResult(ok=None)

    ops.create_hook = stubborn_create
    await _baseline_tick(runner, utc(hour=1))
    runner.run_tick(utc(hour=2))
    await asyncio.sleep(0)

    await asyncio.wait_for(runner.cancel_all(timeout_s=0.05), timeout=1.0)
    assert runner.active_tasks() == {}
    assert runner.state_store.get("demo").in_flight is False


# ──────────────────────────────────────────────
# B3: цикл/backoff/отмена
# ──────────────────────────────────────────────


class _LoopRunner:
    """Мини-раннер для детерминированных тестов цикла (без реальных задач)."""

    def __init__(self, results: list[Any], *, fail_on_tick: Exception | None = None):
        self.results = list(results)
        self.fail_on_tick = fail_on_tick
        self.poll_interval_s = 60.0
        self.backoff_base_s = 60.0
        self.backoff_max_s = 300.0
        self.cancel_timeout_s = 1.0
        self.ticks: list[datetime] = []
        self.cancel_all_calls: list[float] = []
        self.started = asyncio.Event()
        self.block_event: asyncio.Event | None = None

    def current_time(self) -> datetime:
        return utc(hour=2)

    async def run_tick(self, now: datetime) -> list[SchedulerOutcome]:
        self.ticks.append(now)
        if self.block_event is not None:
            self.started.set()
            await self.block_event.wait()
        if self.fail_on_tick is not None:
            raise self.fail_on_tick
        result = self.results.pop(0) if self.results else None
        if isinstance(result, BaseException):
            raise result
        return []

    async def cancel_all(self, timeout_s: float | None = None) -> None:
        self.cancel_all_calls.append(float(timeout_s or 0.0))
        if self.block_event is not None:
            self.block_event.set()


@pytest.mark.asyncio
async def test_backoff_sequence_single_sleep_cap():
    runner = _LoopRunner([], fail_on_tick=RuntimeError("catalog down"))
    delays: list[float] = []
    stop = asyncio.Event()

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 5:
            stop.set()

    await backup_scheduler(
        runner,
        sleep=fake_sleep,
        clock=runner.current_time,
        poll_interval_s=60.0,
        backoff_base_s=60.0,
        backoff_max_s=300.0,
        stop_event=stop,
    )
    assert delays == [60.0, 120.0, 240.0, 300.0, 300.0]
    assert len(runner.ticks) == 5


@pytest.mark.asyncio
async def test_successful_cycle_resets_backoff_to_zero():
    runner = _LoopRunner(
        [
            RuntimeError("err1"),
            RuntimeError("err2"),
            None,
            RuntimeError("err3"),
        ]
    )
    delays: list[float] = []
    stop = asyncio.Event()

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 4:
            stop.set()

    await backup_scheduler(
        runner,
        sleep=fake_sleep,
        clock=runner.current_time,
        poll_interval_s=60.0,
        backoff_base_s=60.0,
        backoff_max_s=300.0,
        stop_event=stop,
    )
    assert delays == [60.0, 120.0, 60.0, 60.0]


@pytest.mark.asyncio
async def test_service_errors_do_not_trigger_cycle_backoff():
    runner, ops, _catalog = _make_runner([_service("demo", schedule="0 2 * * *")])
    ops.create_errors["demo"] = OperationError(kind="kopia_failed", reason="boom")
    delays: list[float] = []
    stop = asyncio.Event()
    current = {"now": utc(hour=1)}

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await runner.wait_for_tasks(timeout=1.0)
        current["now"] = current["now"] + timedelta(days=1)
        if len(delays) >= 2:
            stop.set()

    await backup_scheduler(
        runner,
        sleep=fake_sleep,
        clock=lambda: current["now"],
        poll_interval_s=60.0,
        backoff_base_s=60.0,
        backoff_max_s=300.0,
        stop_event=stop,
    )
    # Baseline-тик + fire-тик: ошибка сервиса не увеличивает backoff цикла.
    assert delays == [60.0, 60.0]
    assert len(ops.create_calls) >= 1


@pytest.mark.asyncio
async def test_background_loop_cancellation_calls_cancel_all():
    block = asyncio.Event()
    runner = _LoopRunner([])
    runner.block_event = block

    task = asyncio.create_task(
        backup_scheduler(runner, sleep=lambda delay: asyncio.sleep(0), clock=runner.current_time)
    )
    await runner.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runner.cancel_all_calls == [1.0]
    assert block.is_set()


# ──────────────────────────────────────────────
# B4: startup/fallback/static checks
# ──────────────────────────────────────────────


def test_main_has_no_legacy_schedule_loop_fallback_and_scheduler_after_sync():
    root = Path(__file__).resolve().parents[2]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")

    assert "state.backup.schedule_loop" not in source
    assert "kopia_backup" not in source
    assert "KopiaBackupManager" not in source
    assert "ScheduledBackupRunner" in source

    scan_idx = source.index("await app.state.discovery.scan_all()")
    sync_idx = source.index("app.state.config_catalog.sync(", scan_idx)
    runner_idx = source.index("app.state.backup_scheduler = ScheduledBackupRunner(")
    tasks_idx = source.index("backup_schedule_loop(app)")
    assert scan_idx < sync_idx < runner_idx < tasks_idx


@pytest.mark.asyncio
async def test_backup_schedule_loop_without_scheduler_returns_cleanly():
    import app.main as main_module

    fake_app = SimpleNamespace(state=SimpleNamespace())
    await main_module.backup_schedule_loop(fake_app)


@pytest.mark.asyncio
async def test_events_reexports_new_scheduler_without_old_last_run_state():
    import app.core.events as events

    assert not hasattr(events, "get_due_backup_services")
    from app.services.backup_scheduler import backup_scheduler as new_loop

    assert events.backup_scheduler is new_loop
    assert not hasattr(new_loop, "_last_run")


def test_settings_scheduler_defaults():
    from app.config import Settings

    fields = Settings.model_fields
    assert fields["BACKUP_SCHEDULER_POLL_INTERVAL_S"].default == 60
    assert fields["BACKUP_SCHEDULER_MAX_CONCURRENCY"].default == 2
    assert fields["BACKUP_SCHEDULER_BACKOFF_BASE_S"].default == 60
    assert fields["BACKUP_SCHEDULER_BACKOFF_MAX_S"].default == 300


def test_scheduler_tick_and_due_decision_types():
    tick = SchedulerTick(now=utc(hour=2))
    assert tick.poll_interval_s == 60
    assert tick.max_concurrency == 2
    decision = DueDecision(
        service_name="demo",
        schedule=CronSchedule("0 2 * * *"),
        due=True,
        fire_time=utc(hour=2),
        reason="due",
    )
    assert decision.due is True
    assert decision.service_name == "demo"
