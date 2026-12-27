"""Планировщик резервных копий Kopia (T2.6, X9/B1–B7, ADR-005/ADR-006).

Детерминированная модель расписания:

- ``CronSchedule`` всегда интерпретирует cron в UTC; ``last_fire(now)`` —
  последнее срабатывание ``<= now`` (якорь ``now + 1µs`` + ``get_prev``),
  поэтому точная граница (``02:00:00.000`` и ``02:00:00.500``) даёт одно и то
  же срабатывание ``02:00:00`` текущего дня;
- ``due = last_fire(now) in (last_processed_at, now]``; никаких окон 60с и
  ``get_next(now)``;
- catch-up политика: пропущенные во время рестарта/простоя срабатывания не
  догоняются — при первом наблюдении сервиса или смене fingerprint расписания
  baseline = ``now``; на сервис выполняется не более одного запуска на тик
  (если срабатываний было несколько, выполняется одно по последнему
  ``last_fire``);
- ``SchedulerStateStore`` (in-process, одна реплика Master) хранит
  fingerprint ``("cron", expression, "UTC")``, ``last_processed_at``,
  ``last_success_at``, ``last_error_at``, ``last_outcome`` и ``in_flight``;
  ``reconcile`` удаляет состояние удалённых/выключенных/невалидных сервисов и
  сбрасывает состояние при смене расписания;
- ``last_processed_at`` обновляется только после завершения попытки;
  ``last_success_at`` — только при успешном ``create``. Неуспешная попытка не
  ретраится немедленно, а повторяется на следующем cron-срабатывании.

Scheduled path ходит только через ``ServiceConfigCatalog`` и
``BackupOperations`` с ``Principal`` ``scheduler`` (``user_id="scheduler"``,
``username="scheduler"``, ``auth_provider="internal"``,
``roles=("scheduler",)``): lock-политика ``timeout_s=0``, аудит и типизированные
ошибки обеспечиваются фасадом. ``retention_days`` берётся из каталога,
``kopia_policy`` не читается. ``create`` и ``retention`` — раздельные вызовы
фасада: провал retention не маскирует успех create.

Цикл ``backup_scheduler``: один ``poll_interval_s=60``, per-service задачи с
``max_concurrency=2`` (долгий бэкап не блокирует тик/остальные сервисы),
in-flight/lock skip, изолированный notifier. Backoff применяется только к
ошибкам уровня цикла/каталога: один sleep в конце итерации, экспонента
``base=60 → 120 → 240 → 300 (cap)``, успешный цикл сбрасывает backoff в 0.
Отмена устанавливает ``cancel_event`` (gateway убивает дочерние процессы) и
ожидает завершения задач с ограниченным timeout.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, replace
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from croniter import croniter

from app.core.access import Principal

logger = logging.getLogger(__name__)

UTC = timezone.utc
CRON_TIMEZONE = "UTC"
DEFAULT_POLL_INTERVAL_S = 60.0
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_BACKOFF_BASE_S = 60.0
DEFAULT_BACKOFF_MAX_S = 300.0
DEFAULT_CANCEL_TIMEOUT_S = 10.0
DEFAULT_RETENTION_DAYS = 7
RETENTION_MIN_DAYS = 1
RETENTION_MAX_DAYS = 3650

#: Principal планировщика для фасада/аудита (ADR-004/ADR-006).
SCHEDULER_PRINCIPAL = Principal(
    user_id="scheduler",
    username="scheduler",
    auth_provider="internal",
    roles=("scheduler",),
)

ScheduleFingerprint = tuple[str, str, str]

# Закрытый набор действий SchedulerOutcome (спека §3.3.5).
ACTION_SKIPPED_NOT_DUE = "skipped_not_due"
ACTION_SKIPPED_DISABLED = "skipped_disabled"
ACTION_SKIPPED_DELETED = "skipped_deleted"
ACTION_SKIPPED_IN_FLIGHT = "skipped_in_flight"
ACTION_SKIPPED_LOCK_BUSY = "skipped_lock_busy"
ACTION_SKIPPED_NOT_CONFIGURED = "skipped_not_configured"
ACTION_CREATED = "created"
ACTION_CREATE_FAILED = "create_failed"


def _require_utc(value: datetime, *, label: str = "now") -> datetime:
    """Провалидировать tz-aware datetime и привести к UTC.

    Naive datetime отклоняется: планировщик работает только с явным UTC
    временем (никаких неявных локальных часов).
    """
    if not isinstance(value, datetime):
        raise ValueError(f"{label} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware (UTC)")
    return value.astimezone(UTC)


def _default_clock() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class CronSchedule:
    """Cron-расписание в UTC (``fingerprint = ("cron", expression, "UTC")``)."""

    expression: str
    timezone: str = CRON_TIMEZONE

    def __post_init__(self) -> None:
        expression = (self.expression or "").strip()
        if not expression:
            raise ValueError("cron expression is required")
        if self.timezone != CRON_TIMEZONE:
            raise ValueError("CronSchedule timezone must be UTC")
        try:
            croniter(expression, datetime(2000, 1, 1, tzinfo=UTC))
        except Exception as exc:  # noqa: BLE001 — croniter бросает разные типы
            raise ValueError(
                f"Invalid cron expression '{expression}': {exc}"
            ) from exc
        object.__setattr__(self, "expression", expression)

    @property
    def fingerprint(self) -> ScheduleFingerprint:
        """Fingerprint расписания для ``SchedulerStateStore.reconcile``."""
        return ("cron", self.expression, CRON_TIMEZONE)

    def last_fire(self, now: datetime) -> datetime:
        """Последнее cron-срабатывание ``<= now`` (точная граница включена).

        Якорь ``now + 1µs`` обходит особенность ``croniter.get_prev``:
        в ``02:00:00.000`` для ``0 2 * * *`` он вернул бы предыдущий день,
        а с якорем ``02:00:00.000000 + 1µs`` возвращает текущий ``02:00:00``.
        """
        now_utc = _require_utc(now)
        anchor = now_utc + timedelta(microseconds=1)
        previous = croniter(self.expression, anchor).get_prev(datetime)
        return _require_utc(previous, label="last_fire")

    def is_due(self, now: datetime, last_processed_at: datetime | None) -> bool:
        """Детерминированный due-предикат: ``last_fire in (last_processed, now]``."""
        now_utc = _require_utc(now)
        if last_processed_at is None:
            # Baseline не установлен — используется политика «не догонять».
            return False
        processed = _require_utc(last_processed_at, label="last_processed_at")
        fire_time = self.last_fire(now_utc)
        return processed < fire_time <= now_utc


@dataclass(frozen=True)
class ScheduleState:
    """Состояние расписания сервиса (in-process, одна реплика Master)."""

    fingerprint: ScheduleFingerprint
    last_processed_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error_at: datetime | None = None
    last_outcome: str | None = None
    in_flight: bool = False


def _normalize_fingerprint(fingerprint: Any) -> ScheduleFingerprint:
    if hasattr(fingerprint, "fingerprint"):
        fingerprint = fingerprint.fingerprint
    if isinstance(fingerprint, (tuple, list)) and len(fingerprint) == 3:
        return (str(fingerprint[0]), str(fingerprint[1]), str(fingerprint[2]))
    raise ValueError(f"invalid schedule fingerprint: {fingerprint!r}")


class SchedulerStateStore:
    """In-process хранилище состояния расписаний (одна реплика Master).

    Кросс-репликовая координация вне scope; при рестарте процесса состояние
    теряется и baseline для всех сервисов становится ``now`` первого тика.
    """

    def __init__(self) -> None:
        self._states: dict[str, ScheduleState] = {}

    def get(self, name: str) -> ScheduleState | None:
        """Вернуть состояние сервиса или ``None``."""
        return self._states.get(name)

    def set(self, name: str, state: ScheduleState) -> None:
        """Сохранить состояние сервиса."""
        self._states[str(name)] = state

    def delete(self, name: str) -> None:
        """Удалить состояние сервиса."""
        self._states.pop(str(name), None)

    def clear(self) -> None:
        """Очистить всё состояние (для тестов/перезапуска)."""
        self._states.clear()

    def names(self) -> list[str]:
        """Отсортированный список сервисов с состоянием."""
        return sorted(self._states)

    def all(self) -> dict[str, ScheduleState]:
        """Копия словаря состояний."""
        return dict(self._states)

    def reconcile(
        self,
        configured: Mapping[str, Any],
        now: datetime,
    ) -> list[str]:
        """Согласовать состояние с текущим каталогом.

        - сервисы, отсутствующие в ``configured`` (удалены/выключены/
          невалидный cron), удаляются из состояния;
        - новые сервисы и сервисы со сменённым fingerprint получают baseline
          ``last_processed_at = now`` (старое расписание не даёт ложный due);
        - неизменённые записи сохраняются как есть.

        Returns:
            Список имён, для которых состояние удалено или сброшено.
        """
        now_utc = _require_utc(now)
        changed: list[str] = []
        for name in list(self._states):
            if name not in configured:
                del self._states[name]
                changed.append(name)
        for name in sorted(configured):
            fingerprint = _normalize_fingerprint(configured[name])
            existing = self._states.get(name)
            if existing is None or existing.fingerprint != fingerprint:
                self._states[name] = ScheduleState(
                    fingerprint=fingerprint,
                    last_processed_at=now_utc,
                    last_outcome="baseline",
                )
                changed.append(name)
            elif existing.last_processed_at is None:
                self._states[name] = replace(
                    existing,
                    last_processed_at=now_utc,
                    last_outcome=existing.last_outcome or "baseline",
                )
                changed.append(name)
        return changed

    def mark_in_flight(self, name: str, fingerprint: Any) -> bool:
        """Пометить сервис как выполняющийся; ``False`` если уже in-flight."""
        state = self._states.get(str(name))
        fp = _normalize_fingerprint(fingerprint)
        if state is None or state.fingerprint != fp or state.in_flight:
            return False
        self._states[str(name)] = replace(state, in_flight=True)
        return True

    def clear_in_flight(self, name: str, fingerprint: Any | None = None) -> None:
        """Снять флаг in-flight (с проверкой fingerprint, если передан)."""
        state = self._states.get(str(name))
        if state is None or not state.in_flight:
            return
        if fingerprint is not None and state.fingerprint != _normalize_fingerprint(fingerprint):
            return
        self._states[str(name)] = replace(state, in_flight=False)

    def record_attempt(
        self,
        name: str,
        fingerprint: Any,
        processed_at: datetime,
        *,
        success: bool,
        outcome: str,
        error: bool = False,
    ) -> ScheduleState | None:
        """Зафиксировать завершение попытки (только для актуального fingerprint).

        ``last_processed_at`` обновляется после завершения операции;
        ``last_success_at`` — только при успешном ``create``; ``last_error_at``
        — при ошибке (не для lock skip/disabled/not_configured).
        """
        state = self._states.get(str(name))
        fp = _normalize_fingerprint(fingerprint)
        if state is None or state.fingerprint != fp:
            return None
        processed = _require_utc(processed_at, label="processed_at")
        updated = replace(
            state,
            last_processed_at=processed,
            last_outcome=outcome,
            in_flight=False,
            last_success_at=processed if success else state.last_success_at,
            last_error_at=processed if (error and not success) else state.last_error_at,
        )
        self._states[str(name)] = updated
        return updated


@dataclass(frozen=True)
class DueDecision:
    """Детерминированный результат вычисления due для сервиса."""

    service_name: str
    schedule: CronSchedule
    due: bool
    fire_time: datetime | None = None
    reason: str = "not_due"
    retention_days: int = DEFAULT_RETENTION_DAYS


@dataclass(frozen=True)
class SchedulerTick:
    """Параметры тика/цикла планировщика (время передаётся явно)."""

    now: datetime
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S
    backoff_max_s: float = DEFAULT_BACKOFF_MAX_S
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY


@dataclass(frozen=True)
class SchedulerOutcome:
    """Итог обработки сервиса/тика планировщика (лог/аудит)."""

    service_name: str
    action: str
    retention_outcome: str = "skipped"
    reason: str | None = None
    snapshot_id: str | None = None


@dataclass(frozen=True)
class _ResultView:
    ok: bool
    error_kind: str | None = None
    error_reason: str | None = None
    snapshot_id: str | None = None
    size_bytes: int | None = None


def _coerce_result_view(result: Any) -> _ResultView:
    """Извлечь typed-поля ``OperationResult`` без жёсткой зависимости от класса."""
    if result is None:
        return _ResultView(ok=False, error_kind="failed", error_reason="empty result")
    error = getattr(result, "error", None)
    is_ok = getattr(result, "is_ok", None)
    if isinstance(is_ok, bool):
        ok = is_ok
    else:
        ok = error is None
    if not ok:
        kind = getattr(error, "kind", None)
        reason = getattr(error, "reason", None)
        if isinstance(error, Mapping):
            kind = error.get("kind", kind)
            reason = error.get("reason", reason)
        return _ResultView(
            ok=False,
            error_kind=str(kind) if kind is not None else "failed",
            error_reason=str(reason) if reason is not None else None,
        )
    value = getattr(result, "ok", None)
    snapshot_id = getattr(value, "snapshot_id", None)
    size_bytes = getattr(value, "size_bytes", None)
    return _ResultView(
        ok=True,
        snapshot_id=str(snapshot_id) if snapshot_id is not None else None,
        size_bytes=size_bytes if isinstance(size_bytes, int) else None,
    )


def _backup_config(service: Any) -> Any:
    config = getattr(service, "backup", None)
    if config is None:
        config = getattr(service, "backup_config", None)
    return config


def _backup_enabled(service: Any) -> bool:
    config = _backup_config(service)
    if config is None:
        return False
    if isinstance(config, Mapping):
        return bool(config.get("enabled"))
    return bool(getattr(config, "enabled", False))


def _schedule_expression(service: Any) -> str:
    config = _backup_config(service)
    if config is None:
        return ""
    if isinstance(config, Mapping):
        value = config.get("schedule", "")
    else:
        value = getattr(config, "schedule", "")
    return str(value or "").strip()


def _retention_days(service: Any) -> int:
    config = _backup_config(service)
    if config is None:
        return DEFAULT_RETENTION_DAYS
    if isinstance(config, Mapping):
        value = config.get("retention_days", DEFAULT_RETENTION_DAYS)
    else:
        value = getattr(config, "retention_days", DEFAULT_RETENTION_DAYS)
    if isinstance(value, bool):
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    if not (RETENTION_MIN_DAYS <= days <= RETENTION_MAX_DAYS):
        return DEFAULT_RETENTION_DAYS
    return days


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class ScheduledBackupRunner:
    """Владелец due-логики и scheduled-операций бэкапов.

    Parameters
    ----------
    catalog:
        ``ServiceConfigCatalog`` (или совместимый объект с ``list_services``/
        ``get_service``/``services``); единственный источник конфигурации.
    operations:
        ``BackupOperations`` (или совместимый фасад с ``create``/``retention``).
    notifier:
        Опциональный notifier; вызовы оборачиваются в безопасную обёртку.
    state_store:
        In-process ``SchedulerStateStore``; по умолчанию новый.
    clock:
        Инжектируемые часы (tz-aware UTC datetime); по умолчанию
        ``datetime.now(timezone.utc)``.
    poll_interval_s / max_concurrency / backoff_base_s / backoff_max_s:
        Параметры цикла (обычно из ``BACKUP_SCHEDULER_*`` настроек).
    cancel_timeout_s:
        Ограниченный timeout ожидания задач при ``cancel_all``.
    principal:
        Principal scheduled-операций (по умолчанию ``SCHEDULER_PRINCIPAL``).
    """

    def __init__(
        self,
        *,
        catalog: Any | None = None,
        operations: Any | None = None,
        notifier: Any | None = None,
        state_store: SchedulerStateStore | None = None,
        clock: Callable[[], datetime] | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        backoff_max_s: float = DEFAULT_BACKOFF_MAX_S,
        cancel_timeout_s: float = DEFAULT_CANCEL_TIMEOUT_S,
        principal: Principal = SCHEDULER_PRINCIPAL,
    ) -> None:
        if float(poll_interval_s) <= 0:
            raise ValueError("poll_interval_s must be > 0")
        if int(max_concurrency) < 1:
            raise ValueError("max_concurrency must be >= 1")
        if float(backoff_base_s) <= 0:
            raise ValueError("backoff_base_s must be > 0")
        if float(backoff_max_s) < float(backoff_base_s):
            raise ValueError("backoff_max_s must be >= backoff_base_s")
        self._catalog = catalog
        self._operations = operations
        self._notifier = notifier
        self._clock = clock or _default_clock
        self._poll_interval_s = float(poll_interval_s)
        self._max_concurrency = int(max_concurrency)
        self._backoff_base_s = float(backoff_base_s)
        self._backoff_max_s = float(backoff_max_s)
        self._cancel_timeout_s = float(cancel_timeout_s)
        self._principal = principal
        self.state_store = state_store if state_store is not None else SchedulerStateStore()
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._cancel_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._outcomes: list[SchedulerOutcome] = []

    # ── свойства ────────────────────────────────────────────────────────

    @property
    def catalog(self) -> Any | None:
        return self._catalog

    @property
    def operations(self) -> Any | None:
        return self._operations

    @property
    def principal(self) -> Principal:
        return self._principal

    @property
    def poll_interval_s(self) -> float:
        return self._poll_interval_s

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def backoff_base_s(self) -> float:
        return self._backoff_base_s

    @property
    def backoff_max_s(self) -> float:
        return self._backoff_max_s

    @property
    def cancel_timeout_s(self) -> float:
        return self._cancel_timeout_s

    @property
    def cancel_event(self) -> asyncio.Event:
        return self._cancel_event

    @property
    def outcomes(self) -> list[SchedulerOutcome]:
        """Накопленные исходы (для диагностики/тестов)."""
        return list(self._outcomes)

    def current_time(self) -> datetime:
        """Текущее время из инжектируемых часов (UTC)."""
        return _require_utc(self._clock(), label="clock")

    def active_tasks(self) -> dict[str, asyncio.Task[Any]]:
        """Активные per-service задачи (незавершённые)."""
        return {name: task for name, task in self._tasks.items() if not task.done()}

    # ── каталог / due ───────────────────────────────────────────────────

    @staticmethod
    def _list_services(catalog: Any) -> list[Any]:
        lister = getattr(catalog, "list_services", None)
        if callable(lister):
            services = lister()
            if isinstance(services, Mapping):
                return list(services.values())
            return list(services or ())
        services = getattr(catalog, "services", None)
        if isinstance(services, Mapping):
            return list(services.values())
        if isinstance(services, Iterable):
            return list(services)
        raise RuntimeError("ServiceConfigCatalog is unavailable")

    def _lookup_service(self, name: str) -> tuple[Any | None, bool]:
        """Найти сервис в каталоге; второй элемент — поддерживает ли каталог lookup."""
        catalog = self._catalog
        if catalog is None:
            return None, False
        getter = getattr(catalog, "get_service", None)
        if callable(getter):
            return getter(name), True
        services = getattr(catalog, "services", None)
        if isinstance(services, Mapping):
            return services.get(name), True
        return None, False

    def evaluate(self, now: datetime, catalog: Any | None = None) -> list[DueDecision]:
        """Вычислить решения due для всех включённых сервисов каталога.

        Выполняет ``reconcile`` состояния по текущему каталогу и возвращает
        ``DueDecision`` для каждого сервиса с валидным расписанием (включая
        ``due=False``). Сервисы выключенные/удалённые/с невалидным cron в
        результат не входят; их состояние удаляется.
        """
        now_utc = _require_utc(now)
        catalog_obj = catalog if catalog is not None else self._catalog
        if catalog_obj is None:
            raise RuntimeError("ServiceConfigCatalog is not configured")
        services = self._list_services(catalog_obj)

        configured: dict[str, ScheduleFingerprint] = {}
        schedules: dict[str, CronSchedule] = {}
        retention_days: dict[str, int] = {}

        def _name(service: Any) -> str:
            return str(getattr(service, "name", "") or "").strip()

        for service in sorted(services, key=_name):
            name = _name(service)
            if not name or not _backup_enabled(service):
                continue
            expression = _schedule_expression(service)
            try:
                schedule = CronSchedule(expression)
            except ValueError as exc:
                logger.warning(
                    "Invalid cron schedule for service '%s': %r — skipping (%s)",
                    name,
                    expression,
                    exc,
                )
                continue
            configured[name] = schedule.fingerprint
            schedules[name] = schedule
            retention_days[name] = _retention_days(service)

        self.state_store.reconcile(configured, now_utc)

        decisions: list[DueDecision] = []
        for name in sorted(configured):
            schedule = schedules[name]
            state = self.state_store.get(name)
            last_processed = state.last_processed_at if state is not None else None
            try:
                fire_time = schedule.last_fire(now_utc)
                due = schedule.is_due(now_utc, last_processed)
            except Exception as exc:  # noqa: BLE001 — сбой одного расписания не валит тик
                logger.warning(
                    "Cron evaluation failed for service '%s': %s — skipping",
                    name,
                    exc,
                )
                continue
            decisions.append(
                DueDecision(
                    service_name=name,
                    schedule=schedule,
                    due=bool(due),
                    fire_time=fire_time,
                    reason="due" if due else "not_due",
                    retention_days=retention_days[name],
                )
            )
        return decisions

    def due_services(
        self,
        now: datetime,
        catalog: Any | None = None,
    ) -> list[DueDecision]:
        """Вернуть только due-сервисы (детерминированно, по явному UTC ``now``)."""
        return [decision for decision in self.evaluate(now, catalog) if decision.due]

    # ── тик / выполнение ────────────────────────────────────────────────

    def _cleanup_done_tasks(self) -> None:
        for name, task in list(self._tasks.items()):
            if not task.done():
                continue
            if not task.cancelled():
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    exc = None
                if exc is not None:
                    logger.error(
                        "Scheduled backup task for '%s' crashed: %s",
                        name,
                        exc,
                    )
            self._tasks.pop(name, None)

    def _record_outcome(self, outcome: SchedulerOutcome) -> None:
        self._outcomes.append(outcome)
        if len(self._outcomes) > 1000:
            del self._outcomes[:-1000]
        logger.info(
            "SchedulerOutcome service=%s action=%s retention=%s snapshot=%s reason=%s",
            outcome.service_name,
            outcome.action,
            outcome.retention_outcome,
            outcome.snapshot_id,
            outcome.reason,
        )

    def run_tick(self, now: datetime, catalog: Any | None = None) -> list[SchedulerOutcome]:
        """Один тик планировщика: reconcile → due → per-service задачи.

        Метод не блокирует тик ожиданием долгих бэкапов: due-сервисы
        запускаются отдельными задачами (``max_concurrency`` ограничивает
        одновременные операции семафором). Возвращает исходы синхронных
        пропусков (например, ``skipped_in_flight``); исходы задач доступны
        через ``wait_for_tasks()``/``outcomes``.
        """
        now_utc = _require_utc(now)
        self._cleanup_done_tasks()
        if self._cancel_event.is_set():
            logger.info("Backup scheduler tick skipped: cancelled")
            return []
        decisions = self.evaluate(now_utc, catalog)
        immediate: list[SchedulerOutcome] = []
        for decision in decisions:
            if not decision.due:
                continue
            name = decision.service_name
            fingerprint = decision.schedule.fingerprint
            state = self.state_store.get(name)
            if state is None or state.fingerprint != fingerprint:
                continue
            running = self._tasks.get(name)
            if state.in_flight or (running is not None and not running.done()):
                outcome = SchedulerOutcome(
                    service_name=name,
                    action=ACTION_SKIPPED_IN_FLIGHT,
                    reason="previous run is still in flight",
                )
                logger.info(
                    "Scheduled backup for '%s' skipped: previous run is still in flight",
                    name,
                )
                self._record_outcome(outcome)
                immediate.append(outcome)
                continue
            if not self.state_store.mark_in_flight(name, fingerprint):
                outcome = SchedulerOutcome(
                    service_name=name,
                    action=ACTION_SKIPPED_IN_FLIGHT,
                    reason="service already in flight",
                )
                self._record_outcome(outcome)
                immediate.append(outcome)
                continue
            task = asyncio.create_task(
                self._run_service_task(name, decision, now_utc)
            )
            self._tasks[name] = task
            logger.info(
                "Scheduled backup task started for '%s' (fire_time=%s)",
                name,
                decision.fire_time.isoformat() if decision.fire_time else None,
            )
        return immediate

    async def _run_service_task(
        self,
        service_name: str,
        decision: DueDecision,
        now: datetime,
    ) -> SchedulerOutcome:
        try:
            return await self.run_service(service_name, decision, now=now)
        except asyncio.CancelledError:
            self.state_store.clear_in_flight(
                service_name, decision.schedule.fingerprint
            )
            logger.info("Scheduled backup task for '%s' cancelled", service_name)
            raise
        except Exception as exc:  # noqa: BLE001 — ошибка сервиса не роняет цикл
            logger.error(
                "Unexpected error in scheduled backup for '%s': %s",
                service_name,
                exc,
                exc_info=True,
            )
            outcome = SchedulerOutcome(
                service_name=service_name,
                action=ACTION_CREATE_FAILED,
                reason=str(exc) or type(exc).__name__,
            )
            self.state_store.record_attempt(
                service_name,
                decision.schedule.fingerprint,
                now,
                success=False,
                outcome=ACTION_CREATE_FAILED,
                error=True,
            )
            self._record_outcome(outcome)
            return outcome

    async def _call_create(self, service_name: str, ctx: Any) -> _ResultView:
        operations = self._operations
        create = getattr(operations, "create", None)
        if not callable(create):
            return _ResultView(
                ok=False,
                error_kind="failed",
                error_reason="BackupOperations.create unavailable",
            )
        try:
            result = await create(
                service_name,
                principal=self._principal,
                dry_run=False,
                lock_timeout_s=0.0,
                ctx=ctx,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — фасад не должен бросать, но изолируем
            logger.error(
                "BackupOperations.create failed for '%s': %s",
                service_name,
                type(exc).__name__,
            )
            return _ResultView(
                ok=False,
                error_kind="failed",
                error_reason=str(exc) or type(exc).__name__,
            )
        return _coerce_result_view(result)

    async def _call_retention(
        self,
        service_name: str,
        retention_days: int,
        ctx: Any,
    ) -> _ResultView:
        operations = self._operations
        retention = getattr(operations, "retention", None)
        if not callable(retention):
            return _ResultView(
                ok=False,
                error_kind="failed",
                error_reason="BackupOperations.retention unavailable",
            )
        try:
            result = await retention(
                service_name,
                retention_days,
                principal=self._principal,
                lock_timeout_s=0.0,
                ctx=ctx,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — retention не маскирует create
            logger.warning(
                "BackupOperations.retention raised for '%s': %s",
                service_name,
                type(exc).__name__,
            )
            return _ResultView(
                ok=False,
                error_kind="failed",
                error_reason=str(exc) or type(exc).__name__,
            )
        return _coerce_result_view(result)

    async def _safe_notify_success(
        self,
        service_name: str,
        snapshot_id: str | None,
        size_bytes: int | None,
    ) -> None:
        notifier = self._notifier
        if notifier is None:
            return
        try:
            method = getattr(notifier, "send_backup_completed", None)
            if callable(method):
                await _maybe_await(
                    method(service_name, snapshot_id or "", int(size_bytes or 0))
                )
            else:
                send = getattr(notifier, "send", None)
                if callable(send):
                    await _maybe_await(
                        send(
                            f"✅ Scheduled backup completed for {service_name} "
                            f"(snapshot: {snapshot_id})"
                        )
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — ошибка notifier только логируется
            logger.warning(
                "Backup notifier failed on success for '%s': %s",
                service_name,
                exc,
            )

    async def _safe_notify_failure(self, service_name: str, reason: str) -> None:
        notifier = self._notifier
        if notifier is None:
            return
        try:
            method = getattr(notifier, "send_backup_failed", None)
            if callable(method):
                await _maybe_await(method(service_name, reason))
            else:
                send = getattr(notifier, "send", None)
                if callable(send):
                    await _maybe_await(
                        send(f"❌ Scheduled backup failed for {service_name}: {reason}")
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — ошибка notifier только логируется
            logger.warning(
                "Backup notifier failed on error for '%s': %s",
                service_name,
                exc,
            )

    def _finish(self, outcome: SchedulerOutcome) -> SchedulerOutcome:
        self._record_outcome(outcome)
        return outcome

    async def run_service(
        self,
        service_name: str,
        decision: DueDecision,
        *,
        now: datetime | None = None,
        ctx: Any | None = None,
    ) -> SchedulerOutcome:
        """Выполнить scheduled-попытку для сервиса (create → отдельно retention)."""
        now_utc = _require_utc(
            now if now is not None else (decision.fire_time or self.current_time()),
            label="now",
        )
        fingerprint = decision.schedule.fingerprint
        state = self.state_store.get(service_name)
        if state is None or state.fingerprint != fingerprint:
            return self._finish(
                SchedulerOutcome(
                    service_name=service_name,
                    action=ACTION_SKIPPED_DELETED,
                    reason="schedule state changed",
                )
            )
        if not state.in_flight:
            if not self.state_store.mark_in_flight(service_name, fingerprint):
                return self._finish(
                    SchedulerOutcome(
                        service_name=service_name,
                        action=ACTION_SKIPPED_IN_FLIGHT,
                        reason="service already in flight",
                    )
                )

        # Конфигурация — только через каталог; повторная проверка на момент старта.
        lookup_supported = False
        service: Any | None = None
        try:
            service, lookup_supported = self._lookup_service(service_name)
        except Exception as exc:  # noqa: BLE001 — ошибка сервиса не роняет цикл
            logger.error(
                "Service lookup failed for '%s' during scheduled backup: %s",
                service_name,
                type(exc).__name__,
            )
            self.state_store.record_attempt(
                service_name,
                fingerprint,
                now_utc,
                success=False,
                outcome=ACTION_CREATE_FAILED,
                error=True,
            )
            return self._finish(
                SchedulerOutcome(
                    service_name=service_name,
                    action=ACTION_CREATE_FAILED,
                    reason="service lookup failed",
                )
            )
        if lookup_supported and service is None:
            self.state_store.record_attempt(
                service_name,
                fingerprint,
                now_utc,
                success=False,
                outcome=ACTION_SKIPPED_DELETED,
                error=False,
            )
            return self._finish(
                SchedulerOutcome(
                    service_name=service_name,
                    action=ACTION_SKIPPED_DELETED,
                    reason="service not found in catalog",
                )
            )
        if service is not None and not _backup_enabled(service):
            self.state_store.record_attempt(
                service_name,
                fingerprint,
                now_utc,
                success=False,
                outcome=ACTION_SKIPPED_DISABLED,
                error=False,
            )
            return self._finish(
                SchedulerOutcome(
                    service_name=service_name,
                    action=ACTION_SKIPPED_DISABLED,
                    reason="backup disabled in catalog",
                )
            )
        retention_days = (
            _retention_days(service) if service is not None else decision.retention_days
        )
        op_ctx = ctx if ctx is not None else SimpleNamespace(cancel_event=self._cancel_event)

        if self._cancel_event.is_set():
            self.state_store.clear_in_flight(service_name, fingerprint)
            return self._finish(
                SchedulerOutcome(
                    service_name=service_name,
                    action=ACTION_CREATE_FAILED,
                    reason="cancelled",
                )
            )

        try:
            async with self._semaphore:
                if self._cancel_event.is_set():
                    self.state_store.clear_in_flight(service_name, fingerprint)
                    return self._finish(
                        SchedulerOutcome(
                            service_name=service_name,
                            action=ACTION_CREATE_FAILED,
                            reason="cancelled",
                        )
                    )
                create_view = await self._call_create(service_name, op_ctx)
                if not create_view.ok:
                    return await self._handle_create_error(
                        service_name,
                        fingerprint,
                        now_utc,
                        create_view,
                    )

                retention_outcome = "skipped"
                retention_reason = create_view.error_reason
                if self._cancel_event.is_set():
                    logger.info(
                        "Retention for '%s' skipped: scheduler cancellation requested",
                        service_name,
                    )
                else:
                    try:
                        retention_view = await self._call_retention(
                            service_name,
                            retention_days,
                            op_ctx,
                        )
                    except asyncio.CancelledError:
                        # create уже успешен — фиксируем успех и пробрасываем отмену.
                        self.state_store.record_attempt(
                            service_name,
                            fingerprint,
                            now_utc,
                            success=True,
                            outcome=ACTION_CREATED,
                            error=False,
                        )
                        raise
                    if retention_view.ok:
                        retention_outcome = "ok"
                        retention_reason = None
                    else:
                        retention_outcome = "failed"
                        retention_reason = (
                            retention_view.error_reason
                            or retention_view.error_kind
                            or "retention failed"
                        )
                        logger.warning(
                            "Retention failed for '%s' after successful create: "
                            "kind=%s reason=%s",
                            service_name,
                            retention_view.error_kind,
                            retention_reason,
                        )

                # Успех create фиксируется независимо от исхода retention.
                self.state_store.record_attempt(
                    service_name,
                    fingerprint,
                    now_utc,
                    success=True,
                    outcome=ACTION_CREATED,
                    error=False,
                )
                await self._safe_notify_success(
                    service_name,
                    create_view.snapshot_id,
                    create_view.size_bytes,
                )
                return self._finish(
                    SchedulerOutcome(
                        service_name=service_name,
                        action=ACTION_CREATED,
                        retention_outcome=retention_outcome,
                        reason=retention_reason,
                        snapshot_id=create_view.snapshot_id,
                    )
                )
        except asyncio.CancelledError:
            self.state_store.clear_in_flight(service_name, fingerprint)
            raise

    async def _handle_create_error(
        self,
        service_name: str,
        fingerprint: ScheduleFingerprint,
        now_utc: datetime,
        view: _ResultView,
    ) -> SchedulerOutcome:
        kind = view.error_kind or "failed"
        reason = view.error_reason or kind
        if kind == "operation_in_progress":
            action = ACTION_SKIPPED_LOCK_BUSY
            logger.warning(
                "Scheduled backup for '%s' skipped: lock busy (%s)",
                service_name,
                reason,
            )
            is_error = False
        elif kind == "service_not_found":
            action = ACTION_SKIPPED_DELETED
            is_error = False
            logger.info(
                "Scheduled backup for '%s' skipped: service not found in catalog",
                service_name,
            )
        elif kind == "backup_disabled":
            action = ACTION_SKIPPED_DISABLED
            is_error = False
            logger.info(
                "Scheduled backup for '%s' skipped: backup disabled",
                service_name,
            )
        elif kind == "not_configured":
            action = ACTION_SKIPPED_NOT_CONFIGURED
            is_error = False
            logger.warning(
                "Scheduled backup for '%s' skipped: Kopia not configured (%s)",
                service_name,
                reason,
            )
        elif kind == "cancelled":
            action = ACTION_CREATE_FAILED
            is_error = False
            reason = "cancelled"
            logger.info(
                "Scheduled backup for '%s' cancelled during create",
                service_name,
            )
        else:
            action = ACTION_CREATE_FAILED
            is_error = True
            logger.error(
                "Scheduled backup failed for '%s': kind=%s reason=%s",
                service_name,
                kind,
                reason,
            )
        self.state_store.record_attempt(
            service_name,
            fingerprint,
            now_utc,
            success=False,
            outcome=action,
            error=is_error,
        )
        if action == ACTION_CREATE_FAILED and reason != "cancelled":
            await self._safe_notify_failure(service_name, reason)
        return self._finish(
            SchedulerOutcome(
                service_name=service_name,
                action=action,
                retention_outcome="skipped",
                reason=reason,
            )
        )

    async def wait_for_tasks(
        self,
        timeout: float | None = None,
    ) -> list[SchedulerOutcome]:
        """Дождаться текущих per-service задач и вернуть их исходы.

        ``timeout`` ограничивает ожидание (``None`` — без ограничения).
        """
        tasks = list(self._tasks.values())
        if not tasks:
            return []
        try:
            if timeout is not None:
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=float(timeout),
                )
            else:
                results = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.TimeoutError:
            logger.warning(
                "Scheduled backup tasks did not finish within %.1fs",
                float(timeout or 0.0),
            )
            return []
        outcomes: list[SchedulerOutcome] = []
        for result in results:
            if isinstance(result, SchedulerOutcome):
                outcomes.append(result)
            elif isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                logger.error("Scheduled backup task failed: %s", result)
        self._cleanup_done_tasks()
        return outcomes

    async def cancel_all(self, timeout_s: float | None = None) -> None:
        """Отменить per-service задачи и убить дочерние процессы через ``cancel_event``.

        Сначала выставляется ``cancel_event`` (gateway/runner завершает process
        group), затем задачи ожидаются с ограниченным ``timeout_s``; не
        завершившиеся задачи отменяются (``Task.cancel``).
        """
        self._cancel_event.set()
        timeout = (
            self._cancel_timeout_s if timeout_s is None else float(timeout_s)
        )
        timeout = max(0.0, timeout)
        tasks = [task for task in self._tasks.values() if not task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
            pending = [task for task in tasks if not task.done()]
            if pending:
                logger.warning(
                    "Scheduled backup tasks did not stop within %.1fs; cancelling",
                    timeout,
                )
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending, timeout=1.0)
        for name, task in list(self._tasks.items()):
            if task.done():
                if not task.cancelled():
                    try:
                        task.exception()
                    except asyncio.CancelledError:
                        pass
                self._tasks.pop(name, None)
        for name, state in list(self.state_store.all().items()):
            if state.in_flight:
                self.state_store.clear_in_flight(name, state.fingerprint)


# ──────────────────────────────────────────────
# Фоновый цикл планировщика
# ──────────────────────────────────────────────


def _next_backoff(current: float, base: float, cap: float) -> float:
    """Экспоненциальный backoff: ``base → 2*base → ... → cap``."""
    if current <= 0:
        value = base
    else:
        value = current * 2
    return min(value, cap)


async def backup_scheduler(
    runner: ScheduledBackupRunner,
    *,
    sleep: Callable[[float], Awaitable[Any]] | None = None,
    clock: Callable[[], datetime] | None = None,
    poll_interval_s: float | None = None,
    backoff_base_s: float | None = None,
    backoff_max_s: float | None = None,
    stop_event: asyncio.Event | None = None,
    cancel_timeout_s: float | None = None,
) -> None:
    """Фоновый цикл планировщика бэкапов.

    - один ``sleep`` в конце каждой итерации: успешный цикл спит
      ``poll_interval_s`` и сбрасывает backoff в 0; ошибка цикла/каталога
      увеличивает backoff по экспоненте ``base → 2*base → ... → cap``;
    - ошибки отдельных сервисов/notifier обрабатываются внутри
      ``ScheduledBackupRunner`` и backoff цикла не запускают;
    - отмена (``CancelledError``) вызывает ``runner.cancel_all`` (kill
      дочерних процессов через ``cancel_event`` + ограниченный timeout
      ожидания задач) и пробрасывается дальше.

    ``sleep``/``clock`` инжектируются для детерминированных тестов; глобальный
    ``asyncio.sleep`` не патчится.
    """
    sleeper = sleep if sleep is not None else asyncio.sleep
    poll = float(
        poll_interval_s
        if poll_interval_s is not None
        else getattr(runner, "poll_interval_s", DEFAULT_POLL_INTERVAL_S)
    )
    base = float(
        backoff_base_s
        if backoff_base_s is not None
        else getattr(runner, "backoff_base_s", DEFAULT_BACKOFF_BASE_S)
    )
    cap = float(
        backoff_max_s
        if backoff_max_s is not None
        else getattr(runner, "backoff_max_s", DEFAULT_BACKOFF_MAX_S)
    )
    timeout = float(
        cancel_timeout_s
        if cancel_timeout_s is not None
        else getattr(runner, "cancel_timeout_s", DEFAULT_CANCEL_TIMEOUT_S)
    )
    backoff = 0.0
    while not (stop_event is not None and stop_event.is_set()):
        delay = poll
        try:
            now_value = (clock or runner.current_time)()
            now_utc = _require_utc(now_value)
            tick_result = runner.run_tick(now_utc)
            if inspect.isawaitable(tick_result):
                await tick_result
            backoff = 0.0
            delay = poll
        except asyncio.CancelledError:
            logger.info("Backup scheduler cancelled")
            await runner.cancel_all(timeout_s=timeout)
            raise
        except Exception as exc:  # noqa: BLE001 — ошибки цикла/каталога
            logger.error(
                "Backup scheduler cycle error: %s",
                exc,
                exc_info=True,
            )
            backoff = _next_backoff(backoff, base, cap)
            delay = backoff
        try:
            await sleeper(delay)
        except asyncio.CancelledError:
            logger.info("Backup scheduler cancelled during sleep")
            await runner.cancel_all(timeout_s=timeout)
            raise


__all__ = [
    "ACTION_CREATE_FAILED",
    "ACTION_CREATED",
    "ACTION_SKIPPED_DELETED",
    "ACTION_SKIPPED_DISABLED",
    "ACTION_SKIPPED_IN_FLIGHT",
    "ACTION_SKIPPED_LOCK_BUSY",
    "ACTION_SKIPPED_NOT_CONFIGURED",
    "ACTION_SKIPPED_NOT_DUE",
    "CRON_TIMEZONE",
    "CronSchedule",
    "DEFAULT_BACKOFF_BASE_S",
    "DEFAULT_BACKOFF_MAX_S",
    "DEFAULT_CANCEL_TIMEOUT_S",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_RETENTION_DAYS",
    "DueDecision",
    "SCHEDULER_PRINCIPAL",
    "ScheduleFingerprint",
    "ScheduleState",
    "SchedulerOutcome",
    "SchedulerStateStore",
    "SchedulerTick",
    "ScheduledBackupRunner",
    "backup_scheduler",
]
