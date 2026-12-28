"""Прикладной фасад операций с бэкапами Kopia (T1.5/T2.4, ADR-004/ADR-006).

``BackupOperations`` — единственный вход UI/API/планировщика к бэкапам:
- декларативный конфиг (сервис, ``backup.enabled``, ``retention_days``)
  читается из ``ServiceConfigCatalog``;
- источник/цель восстановления резолвятся через ``ServicePathResolver``
  (непустой источник, guard path traversal, без хардкода путей);
- операции Kopia выполняются через ``KopiaGateway`` (``KopiaCliGateway``),
  ошибки приходят типизированным ``KopiaOutcome`` и мапятся в
  ``OperationError.kind``;
- restore/delete работают только с authoritative ``BackupRecord`` по
  ``snapshot_id``; клиентский ``service_name``/``backup_data`` не является
  источником истины (несовпадение сервиса → ``snapshot_service_mismatch``);
- ``delete``/``retention`` — soft-delete (``status="deleted"``, строка
  сохраняется); ``list``/``list_snapshots`` фильтруют ``deleted``;
- конкурентные операции сериализуются ``OperationLocks`` (create/retention —
  по сервису; restore/delete — service → snapshot); UI/API ждут
  ``lock_timeout_s`` (по умолчанию ``KOPIA_LOCK_TIMEOUT_S``), планировщик
  (``principal="scheduler"``) — ``timeout_s=0``; при занятости возвращается
  ``operation_in_progress`` с записью в аудит;
- каждая мутация пишет ``AuditEvent`` с ``Principal`` в ``AuditSink``
  (best-effort, без секретов);
- фасад не бросает на внешних сбоях и возвращает ``OperationResult[T]``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generic, Mapping, TypeVar

from app.core.access import Principal
from app.core.audit import AuditAction, AuditEvent, AuditOutcome, AuditSink
from app.models.backup import BackupRecord
from app.services.kopia.gateway import KopiaGateway, is_valid_snapshot_id
from app.services.kopia.locks import (
    LockKey,
    OperationLocks,
    service_key,
    snapshot_key,
)
from app.services.kopia.models import (
    DeleteResult,
    KopiaOutcome,
    KopiaOutcomeKind,
    RestoreResult,
    RetentionReport,
    SnapshotInfo,
    kind_value,
)
from app.services.kopia.paths import ServicePathResolver

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Закрытый набор kind ошибок фасада (маппинг KopiaOutcome.kind + доменные).
KIND_SERVICE_NOT_FOUND = "service_not_found"
KIND_BACKUP_DISABLED = "backup_disabled"
KIND_SNAPSHOT_SERVICE_MISMATCH = "snapshot_service_mismatch"
KIND_INVALID_VALUE = "invalid_value"
KIND_SNAPSHOT_NOT_FOUND = "snapshot_not_found"
KIND_SNAPSHOT_DELETED = "snapshot_deleted"
KIND_NOT_CONFIGURED = "not_configured"
KIND_SOURCE_NOT_FOUND = "source_not_found"
KIND_SOURCE_EMPTY = "source_empty"
KIND_OPERATION_IN_PROGRESS = "operation_in_progress"
KIND_TIMEOUT = "timeout"
KIND_CANCELLED = "cancelled"
KIND_PATH_TRAVERSAL = "path_traversal"
KIND_KOPIA_UNAVAILABLE = "kopia_unavailable"
KIND_KOPIA_FAILED = "kopia_failed"
KIND_FAILED = "failed"

RETENTION_MIN_DAYS = 1
RETENTION_MAX_DAYS = 3650
DEFAULT_RETENTION_DAYS = 7

# Все допустимые kind ошибок фасада (для typed-маппинга HTTP/UI/тестов).
OPERATION_ERROR_KINDS = frozenset(
    {
        KIND_SERVICE_NOT_FOUND,
        KIND_BACKUP_DISABLED,
        KIND_SNAPSHOT_SERVICE_MISMATCH,
        KIND_INVALID_VALUE,
        KIND_SNAPSHOT_NOT_FOUND,
        KIND_SNAPSHOT_DELETED,
        KIND_NOT_CONFIGURED,
        KIND_SOURCE_NOT_FOUND,
        KIND_SOURCE_EMPTY,
        KIND_OPERATION_IN_PROGRESS,
        KIND_TIMEOUT,
        KIND_CANCELLED,
        KIND_PATH_TRAVERSAL,
        KIND_KOPIA_UNAVAILABLE,
        KIND_KOPIA_FAILED,
        KIND_FAILED,
    }
)

_OUTCOME_ERROR_KINDS = {
    kind.value for kind in KopiaOutcomeKind if kind.value != KopiaOutcomeKind.OK.value
}


# ──────────────────────────────────────────────
# Доменные типы результата/ошибок фасада
# ──────────────────────────────────────────────


@dataclass(frozen=True)
class OperationError:
    """Типизированная ошибка прикладной операции бэкапов."""

    kind: str
    reason: str | None = None
    object_id: str | None = None


@dataclass(frozen=True)
class OperationResult(Generic[T]):
    """Результат операции фасада: либо ``ok``, либо ``error``."""

    ok: T | None = None
    error: OperationError | None = None

    @property
    def is_ok(self) -> bool:
        """Успешна ли операция (нет типизированной ошибки)."""
        return self.error is None


# ──────────────────────────────────────────────
# Вспомогательные маппинги
# ──────────────────────────────────────────────

_AUDIT_OUTCOME_BY_KIND: Mapping[str, AuditOutcome] = {
    KIND_SERVICE_NOT_FOUND: AuditOutcome.NOT_FOUND,
    KIND_SNAPSHOT_NOT_FOUND: AuditOutcome.NOT_FOUND,
    KIND_SOURCE_NOT_FOUND: AuditOutcome.NOT_FOUND,
    KIND_SNAPSHOT_DELETED: AuditOutcome.CONFLICT,
    KIND_OPERATION_IN_PROGRESS: AuditOutcome.CONFLICT,
    KIND_SNAPSHOT_SERVICE_MISMATCH: AuditOutcome.DENIED,
    KIND_INVALID_VALUE: AuditOutcome.INVALID,
    KIND_PATH_TRAVERSAL: AuditOutcome.INVALID,
    KIND_SOURCE_EMPTY: AuditOutcome.INVALID,
    KIND_BACKUP_DISABLED: AuditOutcome.INVALID,
    KIND_TIMEOUT: AuditOutcome.TIMEOUT,
    KIND_NOT_CONFIGURED: AuditOutcome.UNAVAILABLE,
    KIND_KOPIA_UNAVAILABLE: AuditOutcome.UNAVAILABLE,
    KIND_CANCELLED: AuditOutcome.FAILED,
    KIND_KOPIA_FAILED: AuditOutcome.FAILED,
    KIND_FAILED: AuditOutcome.FAILED,
}


def _audit_outcome_for_kind(kind: str | None) -> AuditOutcome:
    if kind is None:
        return AuditOutcome.OK
    return _AUDIT_OUTCOME_BY_KIND.get(kind, AuditOutcome.FAILED)


def _is_scheduler_principal(principal: Any) -> bool:
    """True для планировщика: ``principal="scheduler"`` (timeout lock 0)."""
    if isinstance(principal, str):
        return principal == "scheduler"
    if isinstance(principal, Principal):
        return principal.username == "scheduler"
    return False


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


def _visibility_value(service: Any) -> str:
    visibility = getattr(service, "visibility", "internal")
    if hasattr(visibility, "value"):
        visibility = visibility.value
    return str(visibility or "internal")


def _retention_days(service: Any) -> int:
    """``retention_days`` из каталога/манифеста (не из SQL-кэша/UI)."""
    config = _backup_config(service)
    if config is None:
        return DEFAULT_RETENTION_DAYS
    if isinstance(config, Mapping):
        value = config.get("retention_days", DEFAULT_RETENTION_DAYS)
    else:
        value = getattr(config, "retention_days", DEFAULT_RETENTION_DAYS)
        if value is None:
            value = getattr(config, "retention", DEFAULT_RETENTION_DAYS)
    if isinstance(value, bool):
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    if not (RETENTION_MIN_DAYS <= days <= RETENTION_MAX_DAYS):
        return DEFAULT_RETENTION_DAYS
    return days


def _outcome_error_kind(outcome: KopiaOutcome[Any]) -> str:
    raw = kind_value(outcome.kind)
    if raw in _OUTCOME_ERROR_KINDS:
        return raw
    # ok в ошибку или неизвестный kind — закрытый fallback.
    return KIND_KOPIA_FAILED


# ──────────────────────────────────────────────
# BackupOperations
# ──────────────────────────────────────────────


class BackupOperations:
    """Прикладной фасад create/list/restore/delete/retention/list_snapshots.

    Parameters
    ----------
    repository:
        ``BackupRepository`` (короткоживущая сессия на операцию).
    gateway:
        ``KopiaGateway`` (``KopiaCliGateway``); ``None`` → typed
        ``not_configured``.
    catalog:
        ``ServiceConfigCatalog`` (или совместимый объект с
        ``get_service``/``services``): сервис, ``backup.enabled`` и
        ``retention_days`` читаются отсюда.
    audit_sink:
        Приёмник ``AuditEvent`` для мутаций (best-effort).
    resolver:
        ``ServicePathResolver`` (authoritative пути источника/restore);
        по умолчанию строится из корней каталога или настроек.
    locks:
        ``OperationLocks`` (общий экземпляр для UI/API/планировщика);
        по умолчанию создаётся новый.
    lock_timeout_s:
        Таймаут ожидания lock по умолчанию для UI/API; ``None`` —
        ``KOPIA_LOCK_TIMEOUT_S`` (5с). Для ``principal="scheduler"`` всегда
        используется ``0`` (без ожидания).
    discovery:
        Совместимый alias для ``catalog`` (deprecated, T1.5-вызовы).
    """

    def __init__(
        self,
        repository: Any | None,
        gateway: KopiaGateway | Any | None,
        catalog: Any | None = None,
        audit_sink: AuditSink | None = None,
        *,
        resolver: ServicePathResolver | Any | None = None,
        locks: OperationLocks | None = None,
        lock_timeout_s: float | None = None,
        discovery: Any | None = None,
    ) -> None:
        self._repository = repository
        self._gateway = gateway
        self._catalog = catalog if catalog is not None else discovery
        self._audit_sink = audit_sink
        if lock_timeout_s is not None and float(lock_timeout_s) < 0:
            raise ValueError("lock_timeout_s must be non-negative")
        self._lock_timeout_s = (
            float(lock_timeout_s) if lock_timeout_s is not None else None
        )
        self._locks = locks if locks is not None else OperationLocks()
        self._resolver = (
            resolver if resolver is not None else self._default_resolver()
        )

    def _default_resolver(self) -> ServicePathResolver:
        services_root = getattr(self._catalog, "services_root", None)
        core_root = getattr(self._catalog, "core_root", None)
        if services_root is not None and core_root is not None:
            return ServicePathResolver(services_root, core_root)
        try:
            return ServicePathResolver.from_settings()
        except Exception:  # noqa: BLE001 — fallback для изолированных объектов
            return ServicePathResolver()

    # ── общие помощники ─────────────────────────────────────────────────

    def list_service_names(self) -> list[str]:
        """Имена сервисов из каталога (для UI-селекторов)."""
        services = getattr(self._catalog, "services", None)
        if isinstance(services, Mapping):
            return list(services.keys())
        lister = getattr(self._catalog, "list_services", None)
        if callable(lister):
            try:
                return [str(service.name) for service in lister()]
            except Exception:  # noqa: BLE001 — фасад не бросает
                return []
        return []

    def _resolve_service(
        self,
        service_name: str,
    ) -> tuple[Any | None, OperationError | None]:
        if not isinstance(service_name, str) or not service_name:
            return None, OperationError(
                kind=KIND_INVALID_VALUE,
                reason="Некорректное имя сервиса",
                object_id=str(service_name),
            )
        if self._catalog is None:
            return None, OperationError(
                kind=KIND_SERVICE_NOT_FOUND,
                reason="Service not found",
                object_id=service_name,
            )
        try:
            service = self._catalog.get_service(service_name)
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Service lookup failed: %s", type(exc).__name__)
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Не удалось получить сервис",
                object_id=service_name,
            )
        if service is None:
            return None, OperationError(
                kind=KIND_SERVICE_NOT_FOUND,
                reason="Service not found",
                object_id=service_name,
            )
        return service, None

    def _require_repository(self) -> tuple[Any | None, OperationError | None]:
        if self._repository is None:
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Backup repository недоступен",
            )
        return self._repository, None

    def _audit(
        self,
        action: AuditAction,
        principal: Principal | str | Mapping[str, Any] | None,
        *,
        object_id: str | None,
        service: str | None,
        kind: str | None,
    ) -> None:
        sink = self._audit_sink
        if sink is None:
            return
        event = AuditEvent(
            principal=principal,
            action=action,
            object_id=object_id,
            service=service,
            outcome=_audit_outcome_for_kind(kind),
            error_code=kind,
        )
        try:
            sink.record(event)
        except Exception:  # noqa: BLE001 — аудит best-effort
            logger.debug("Audit record failed for %s", action, exc_info=True)

    def _error_from_outcome(
        self,
        outcome: KopiaOutcome[Any],
        object_id: str | None,
    ) -> OperationError:
        return OperationError(
            kind=_outcome_error_kind(outcome),
            reason=outcome.reason or "Kopia operation failed",
            object_id=object_id,
        )

    def _error_from_path_outcome(
        self,
        outcome: KopiaOutcome[Any],
        object_id: str,
    ) -> OperationError:
        kind = kind_value(outcome.kind)
        if kind == KopiaOutcomeKind.OK.value or kind not in _OUTCOME_ERROR_KINDS:
            kind = KIND_FAILED
        return OperationError(
            kind=kind,
            reason=outcome.reason or "Invalid service path",
            object_id=object_id,
        )

    async def _call_gateway(
        self,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> KopiaOutcome[Any]:
        if self._gateway is None:
            return KopiaOutcome(
                kind=KopiaOutcomeKind.NOT_CONFIGURED,
                reason="Kopia не настроена",
            )
        method = getattr(self._gateway, method_name, None)
        if not callable(method):
            return KopiaOutcome(
                kind=KopiaOutcomeKind.KOPIA_UNAVAILABLE,
                reason=f"Gateway method {method_name} unavailable",
            )
        try:
            outcome = await method(*args, **kwargs)
        except asyncio.CancelledError:
            return KopiaOutcome(
                kind=KopiaOutcomeKind.CANCELLED,
                reason="cancelled",
            )
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Gateway %s failed: %s", method_name, type(exc).__name__)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.KOPIA_FAILED,
                reason=str(exc) or type(exc).__name__,
            )
        if not isinstance(outcome, KopiaOutcome):
            logger.error("Gateway %s returned invalid outcome", method_name)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.KOPIA_FAILED,
                reason="Invalid gateway outcome",
            )
        return outcome

    def _resolve_source(
        self,
        service: Any,
        service_name: str,
    ) -> tuple[Path | None, OperationError | None]:
        try:
            outcome = self._resolver.resolve_source(service)
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error("Source resolve failed for %s: %s", service_name, type(exc).__name__)
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Не удалось проверить источник сервиса",
                object_id=service_name,
            )
        if outcome.is_ok and isinstance(outcome.value, Path):
            return outcome.value, None
        if outcome.is_ok:
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Service path resolver returned no path",
                object_id=service_name,
            )
        return None, self._error_from_path_outcome(outcome, service_name)

    def _resolve_restore_target(
        self,
        service: Any,
        target: str | None,
        snapshot_id: str,
    ) -> tuple[Path | None, OperationError | None]:
        try:
            outcome = self._resolver.resolve_restore_target(service, target)
        except Exception as exc:  # noqa: BLE001 — фасад не бросает
            logger.error(
                "Restore target resolve failed for %s: %s",
                snapshot_id,
                type(exc).__name__,
            )
            return None, OperationError(
                kind=KIND_PATH_TRAVERSAL,
                reason=f"target resolve failed: {exc}",
                object_id=snapshot_id,
            )
        if outcome.is_ok and isinstance(outcome.value, Path):
            return outcome.value, None
        if outcome.is_ok:
            return None, OperationError(
                kind=KIND_FAILED,
                reason="Restore path resolver returned no path",
                object_id=snapshot_id,
            )
        return None, self._error_from_path_outcome(outcome, snapshot_id)

    def _preview_source_path(
        self,
        service: Any,
        service_name: str,
    ) -> Path:
        """Путь источника для dry-run preview (без требования непустоты).

        Реальный ``create`` требует непустой источник через resolver;
        dry-run только строит команду тем же argv-builder'ом и может
        показать её даже при ещё не заполненном каталоге сервиса (guard
        path traversal при этом сохраняется).
        """
        raw_path = getattr(service, "path", None)
        if isinstance(raw_path, Path):
            return raw_path
        if isinstance(raw_path, str) and raw_path:
            return Path(raw_path)
        visibility = _visibility_value(service)
        resolve_dir = getattr(self._resolver, "resolve_service_dir", None)
        if callable(resolve_dir):
            return resolve_dir(service_name, visibility)
        return Path("services") / visibility / service_name

    def _lock_timeout(
        self,
        principal: Principal | str | Mapping[str, Any] | None,
        lock_timeout_s: float | None,
    ) -> float | None:
        if lock_timeout_s is not None:
            value = float(lock_timeout_s)
            if value < 0:
                raise ValueError("lock_timeout_s must be non-negative")
            return value
        if _is_scheduler_principal(principal):
            return 0.0
        return self._lock_timeout_s

    def _lock_busy_error(
        self,
        action: AuditAction,
        principal: Principal | str | Mapping[str, Any] | None,
        *,
        object_id: str,
        service: str | None,
        keys: list[LockKey] | tuple[LockKey, ...],
    ) -> OperationError:
        error = OperationError(
            kind=KIND_OPERATION_IN_PROGRESS,
            reason="Операция уже выполняется для указанного сервиса/снапшота",
            object_id=object_id,
        )
        logger.warning(
            "Operation %s skipped: lock busy (keys=%s, principal=%s, service=%s)",
            getattr(action, "value", action),
            list(keys),
            principal if isinstance(principal, str) else getattr(principal, "username", principal),
            service,
        )
        self._audit(
            action,
            principal,
            object_id=object_id,
            service=service,
            kind=error.kind,
        )
        return error

    # ── create ──────────────────────────────────────────────────────────

    async def create(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
        dry_run: bool = False,
        lock_timeout_s: float | None = None,
        *,
        ctx: Any = None,
    ) -> OperationResult[BackupRecord]:
        """Создать бэкап сервиса по каталогу/resolver/gateway.

        Порядок: сервис и ``backup.enabled`` из каталога → источник из
        ``ServicePathResolver`` (непустой) → lock сервиса → gateway create →
        ``BackupRecord(status="created", retention_days=...)`` только при
        ``ok`` и валидном ``snapshot_id`` → аудит.

        ``ctx`` (опционально) пробрасывается в gateway для отмены
        (``cancel_event``) scheduled-операций (T2.6).
        """
        service, error = self._resolve_service(service_name)
        if error is not None:
            self._audit(
                AuditAction.BACKUP_CREATE,
                principal,
                object_id=error.object_id,
                service=service_name,
                kind=error.kind,
            )
            return OperationResult(error=error)
        if not _backup_enabled(service):
            disabled = OperationError(
                kind=KIND_BACKUP_DISABLED,
                reason=f"Backup disabled for service '{service_name}'",
                object_id=service_name,
            )
            self._audit(
                AuditAction.BACKUP_CREATE,
                principal,
                object_id=service_name,
                service=service_name,
                kind=disabled.kind,
            )
            return OperationResult(error=disabled)

        source_path, source_error = self._resolve_source(service, service_name)
        if source_error is not None:
            preview_allowed = dry_run and source_error.kind in {
                KIND_SOURCE_NOT_FOUND,
                KIND_SOURCE_EMPTY,
            }
            if not preview_allowed:
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=source_error.kind,
                )
                return OperationResult(error=source_error)
            try:
                source_path = self._preview_source_path(service, service_name)
            except Exception as exc:  # noqa: BLE001 — guard path traversal
                path_error = OperationError(
                    kind=KIND_PATH_TRAVERSAL,
                    reason=str(exc),
                    object_id=service_name,
                )
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=path_error.kind,
                )
                return OperationResult(error=path_error)
        assert source_path is not None

        if dry_run:
            return await self._create_dry_run(
                service, service_name, source_path, principal
            )

        repository, repo_error = self._require_repository()
        if repo_error is not None:
            repo_error = OperationError(
                kind=repo_error.kind,
                reason=repo_error.reason,
                object_id=service_name,
            )
            self._audit(
                AuditAction.BACKUP_CREATE,
                principal,
                object_id=service_name,
                service=service_name,
                kind=repo_error.kind,
            )
            return OperationResult(error=repo_error)

        timeout = self._lock_timeout(principal, lock_timeout_s)
        keys = [service_key(service_name)]
        async with self._locks.acquire(keys, timeout) as acquired:
            if not acquired:
                return OperationResult(
                    error=self._lock_busy_error(
                        AuditAction.BACKUP_CREATE,
                        principal,
                        object_id=service_name,
                        service=service_name,
                        keys=keys,
                    )
                )
            outcome = await self._call_gateway(
                "create_snapshot",
                service_name,
                source_path,
                None,
                **({"ctx": ctx} if ctx is not None else {}),
            )
            if not outcome.is_ok:
                op_error = self._error_from_outcome(outcome, service_name)
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=op_error.kind,
                )
                return OperationResult(error=op_error)
            info = outcome.value
            snapshot_id = (
                getattr(info, "snapshot_id", None) if info is not None else None
            )
            if not is_valid_snapshot_id(snapshot_id):
                invalid = OperationError(
                    kind=KIND_KOPIA_FAILED,
                    reason="Invalid or missing snapshot_id from Kopia",
                    object_id=service_name,
                )
                logger.error(
                    "Backup create for %s returned invalid snapshot_id: %r",
                    service_name,
                    snapshot_id,
                )
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=invalid.kind,
                )
                return OperationResult(error=invalid)
            try:
                record = await self._insert_created_record(
                    repository, service_name, service, info, str(snapshot_id)
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to insert backup record: %s", type(exc).__name__)
                failed = OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось сохранить BackupRecord",
                    object_id=str(snapshot_id),
                )
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=str(snapshot_id),
                    service=service_name,
                    kind=failed.kind,
                )
                return OperationResult(error=failed)
            self._audit(
                AuditAction.BACKUP_CREATE,
                principal,
                object_id=str(snapshot_id),
                service=service_name,
                kind=None,
            )
            return OperationResult(ok=record)

    async def _create_dry_run(
        self,
        service: Any,
        service_name: str,
        source_path: Path,
        principal: Principal | str | Mapping[str, Any] | None,
    ) -> OperationResult[BackupRecord]:
        dry_method = getattr(self._gateway, "dry_run_snapshot", None)
        if self._gateway is not None and callable(dry_method):
            outcome = await self._call_gateway(
                "dry_run_snapshot", service_name, source_path
            )
            if not outcome.is_ok:
                op_error = self._error_from_outcome(outcome, service_name)
                self._audit(
                    AuditAction.BACKUP_CREATE,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=op_error.kind,
                )
                return OperationResult(error=op_error)
        record = BackupRecord(
            service_name=service_name,
            snapshot_id="dry-run",
            status="created",
            created_at=datetime.now(timezone.utc),
            size_bytes=0,
            retention_days=_retention_days(service),
        )
        self._audit(
            AuditAction.BACKUP_CREATE,
            principal,
            object_id="dry-run",
            service=service_name,
            kind=None,
        )
        return OperationResult(ok=record)

    async def _insert_created_record(
        self,
        repository: Any,
        service_name: str,
        service: Any,
        info: Any,
        snapshot_id: str,
    ) -> BackupRecord:
        existing = await repository.get_by_snapshot(snapshot_id)
        if existing is not None:
            return existing
        created_at = getattr(info, "timestamp", None) or datetime.now(timezone.utc)
        record = BackupRecord(
            service_name=service_name,
            snapshot_id=snapshot_id,
            status="created",
            created_at=created_at,
            size_bytes=getattr(info, "size_bytes", None),
            retention_days=_retention_days(service),
        )
        return await repository.insert(record)

    # ── list / list_snapshots ───────────────────────────────────────────

    async def list(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[list[BackupRecord]]:
        """Список активных записей сервиса (``deleted`` отфильтрованы)."""
        del principal  # чтение не мутация
        service, error = self._resolve_service(service_name)
        if error is not None:
            return OperationResult(error=error)
        del service
        repository, repo_error = self._require_repository()
        if repo_error is not None:
            return OperationResult(error=repo_error)
        try:
            records = await repository.list_for_service(service_name, False)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to list backups for %s: %s", service_name, type(exc).__name__)
            return OperationResult(
                error=OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось получить список бэкапов",
                    object_id=service_name,
                )
            )
        active = [
            record
            for record in (records or [])
            if getattr(record, "status", None) != "deleted"
        ]
        return OperationResult(ok=active)

    async def list_snapshots(
        self,
        service_name: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[list[SnapshotInfo]]:
        """Список ``SnapshotInfo`` сервиса по ``BackupRecord`` без ``deleted``."""
        del principal
        result = await self.list(service_name)
        if not result.is_ok:
            return OperationResult(error=result.error)
        infos = [
            SnapshotInfo(
                snapshot_id=record.snapshot_id,
                service=getattr(record, "service_name", service_name) or service_name,
                timestamp=getattr(record, "created_at", None) or datetime.now(timezone.utc),
                size_bytes=getattr(record, "size_bytes", None),
                deleted=False,
            )
            for record in (result.ok or [])
        ]
        return OperationResult(ok=infos)

    # ── restore ─────────────────────────────────────────────────────────

    async def restore(
        self,
        snapshot_id: str,
        target: str | None = None,
        force: bool = False,
        principal: Principal | str | Mapping[str, Any] | None = None,
        service_name: str | None = None,
        lock_timeout_s: float | None = None,
    ) -> OperationResult[RestoreResult]:
        """Восстановить снапшот по authoritative ``BackupRecord`` (только по ID)."""
        if not is_valid_snapshot_id(snapshot_id):
            error = OperationError(
                kind=KIND_INVALID_VALUE,
                reason=(
                    "Invalid snapshot_id format. Expected: Kopia manifest ID "
                    "(32 hex) or k[alphanumeric]"
                ),
                object_id=str(snapshot_id),
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=str(snapshot_id),
                service=service_name,
                kind=error.kind,
            )
            return OperationResult(error=error)
        repository, repo_error = self._require_repository()
        if repo_error is not None:
            repo_error = OperationError(
                kind=repo_error.kind,
                reason=repo_error.reason,
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=repo_error.kind,
            )
            return OperationResult(error=repo_error)
        try:
            record = await repository.get_by_snapshot(snapshot_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("Backup lookup failed for %s: %s", snapshot_id, type(exc).__name__)
            failed = OperationError(
                kind=KIND_FAILED,
                reason="Не удалось загрузить BackupRecord",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=failed.kind,
            )
            return OperationResult(error=failed)
        if record is None:
            not_found = OperationError(
                kind=KIND_SNAPSHOT_NOT_FOUND,
                reason=f"Snapshot {snapshot_id} not found",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=not_found.kind,
            )
            return OperationResult(error=not_found)
        authoritative_service = str(record.service_name)
        if getattr(record, "status", None) == "deleted":
            deleted = OperationError(
                kind=KIND_SNAPSHOT_DELETED,
                reason=f"Snapshot {snapshot_id} is deleted",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=authoritative_service,
                kind=deleted.kind,
            )
            return OperationResult(error=deleted)
        if service_name is not None and service_name != authoritative_service:
            mismatch = OperationError(
                kind=KIND_SNAPSHOT_SERVICE_MISMATCH,
                reason=(
                    f"Snapshot {snapshot_id} belongs to service "
                    f"'{authoritative_service}', not '{service_name}'"
                ),
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=authoritative_service,
                kind=mismatch.kind,
            )
            return OperationResult(error=mismatch)
        return await self._restore_authoritative(
            record,
            snapshot_id,
            target,
            force,
            principal,
            authoritative_service,
            lock_timeout_s,
        )

    async def _restore_authoritative(
        self,
        record: BackupRecord,
        snapshot_id: str,
        target: str | None,
        force: bool,
        principal: Principal | str | Mapping[str, Any] | None,
        service_name: str,
        lock_timeout_s: float | None,
    ) -> OperationResult[RestoreResult]:
        del record  # authoritative-поля уже извлечены вызывающим кодом
        service, service_error = self._resolve_service(service_name)
        if service_error is not None:
            service_error = OperationError(
                kind=service_error.kind,
                reason=service_error.reason,
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=service_error.kind,
            )
            return OperationResult(error=service_error)
        if not _backup_enabled(service) and not force:
            disabled = OperationError(
                kind=KIND_BACKUP_DISABLED,
                reason=f"Backup disabled for service '{service_name}'",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=disabled.kind,
            )
            return OperationResult(error=disabled)
        target_path, target_error = self._resolve_restore_target(
            service, target, snapshot_id
        )
        if target_error is not None:
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=target_error.kind,
            )
            return OperationResult(error=target_error)
        assert target_path is not None

        timeout = self._lock_timeout(principal, lock_timeout_s)
        keys = [service_key(service_name), snapshot_key(snapshot_id)]
        async with self._locks.acquire(keys, timeout) as acquired:
            if not acquired:
                return OperationResult(
                    error=self._lock_busy_error(
                        AuditAction.BACKUP_RESTORE,
                        principal,
                        object_id=snapshot_id,
                        service=service_name,
                        keys=keys,
                    )
                )
            outcome = await self._call_gateway(
                "restore_snapshot",
                snapshot_id,
                target_path,
                service=service_name,
                force=bool(force),
            )
            if not outcome.is_ok:
                op_error = self._error_from_outcome(outcome, snapshot_id)
                self._audit(
                    AuditAction.BACKUP_RESTORE,
                    principal,
                    object_id=snapshot_id,
                    service=service_name,
                    kind=op_error.kind,
                )
                return OperationResult(error=op_error)
            value = outcome.value
            result = RestoreResult(
                snapshot_id=snapshot_id,
                service=service_name,
                target=str(getattr(value, "target", None) or target_path),
                used_db_restore=bool(getattr(value, "used_db_restore", force)),
            )
            self._audit(
                AuditAction.BACKUP_RESTORE,
                principal,
                object_id=snapshot_id,
                service=service_name,
                kind=None,
            )
            return OperationResult(ok=result)

    # ── delete ──────────────────────────────────────────────────────────

    async def delete(
        self,
        snapshot_id: str,
        principal: Principal | str | Mapping[str, Any] | None = None,
        lock_timeout_s: float | None = None,
    ) -> OperationResult[DeleteResult]:
        """Удалить снапшот по authoritative записи (soft-delete ``status=deleted``)."""
        if not is_valid_snapshot_id(snapshot_id):
            error = OperationError(
                kind=KIND_INVALID_VALUE,
                reason=(
                    "Invalid snapshot_id format. Expected: Kopia manifest ID "
                    "(32 hex) or k[alphanumeric]"
                ),
                object_id=str(snapshot_id),
            )
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=str(snapshot_id),
                service=None,
                kind=error.kind,
            )
            return OperationResult(error=error)
        repository, repo_error = self._require_repository()
        if repo_error is not None:
            repo_error = OperationError(
                kind=repo_error.kind,
                reason=repo_error.reason,
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=snapshot_id,
                service=None,
                kind=repo_error.kind,
            )
            return OperationResult(error=repo_error)
        try:
            record = await repository.get_by_snapshot(snapshot_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("Backup lookup failed for %s: %s", snapshot_id, type(exc).__name__)
            failed = OperationError(
                kind=KIND_FAILED,
                reason="Не удалось загрузить BackupRecord",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=snapshot_id,
                service=None,
                kind=failed.kind,
            )
            return OperationResult(error=failed)
        if record is None:
            not_found = OperationError(
                kind=KIND_SNAPSHOT_NOT_FOUND,
                reason=f"Snapshot {snapshot_id} not found",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=snapshot_id,
                service=None,
                kind=not_found.kind,
            )
            return OperationResult(error=not_found)
        authoritative_service = str(record.service_name)
        if getattr(record, "status", None) == "deleted":
            deleted = OperationError(
                kind=KIND_SNAPSHOT_DELETED,
                reason=f"Snapshot {snapshot_id} is already deleted",
                object_id=snapshot_id,
            )
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=snapshot_id,
                service=authoritative_service,
                kind=deleted.kind,
            )
            return OperationResult(error=deleted)

        timeout = self._lock_timeout(principal, lock_timeout_s)
        keys = [service_key(authoritative_service), snapshot_key(snapshot_id)]
        async with self._locks.acquire(keys, timeout) as acquired:
            if not acquired:
                return OperationResult(
                    error=self._lock_busy_error(
                        AuditAction.BACKUP_DELETE,
                        principal,
                        object_id=snapshot_id,
                        service=authoritative_service,
                        keys=keys,
                    )
                )
            outcome = await self._call_gateway("delete_snapshot", snapshot_id)
            kind = kind_value(outcome.kind)
            already_deleted = kind == KopiaOutcomeKind.SNAPSHOT_DELETED.value
            success_kinds = {
                KopiaOutcomeKind.OK.value,
                KopiaOutcomeKind.SNAPSHOT_DELETED.value,
            }
            if kind not in success_kinds:
                op_error = self._error_from_outcome(outcome, snapshot_id)
                self._audit(
                    AuditAction.BACKUP_DELETE,
                    principal,
                    object_id=snapshot_id,
                    service=authoritative_service,
                    kind=op_error.kind,
                )
                return OperationResult(error=op_error)
            if isinstance(outcome.value, DeleteResult) and outcome.value.already_deleted:
                already_deleted = True
            try:
                await repository.mark_deleted(snapshot_id)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to soft-delete %s: %s", snapshot_id, type(exc).__name__)
                failed = OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось пометить BackupRecord удалённым",
                    object_id=snapshot_id,
                )
                self._audit(
                    AuditAction.BACKUP_DELETE,
                    principal,
                    object_id=snapshot_id,
                    service=authoritative_service,
                    kind=failed.kind,
                )
                return OperationResult(error=failed)
            self._audit(
                AuditAction.BACKUP_DELETE,
                principal,
                object_id=snapshot_id,
                service=authoritative_service,
                kind=None,
            )
            return OperationResult(
                ok=DeleteResult(
                    snapshot_id=snapshot_id,
                    already_deleted=already_deleted,
                )
            )

    # ── retention ───────────────────────────────────────────────────────

    async def retention(
        self,
        service_name: str,
        retention_days: int,
        principal: Principal | str | Mapping[str, Any] | None = None,
        lock_timeout_s: float | None = None,
        *,
        ctx: Any = None,
    ) -> OperationResult[RetentionReport]:
        """Применить retention к сервису (конфиг не меняется, 1..3650 дней).

        ``ctx`` (опционально) пробрасывается в gateway для отмены
        (``cancel_event``) scheduled-операций (T2.6).
        """
        service, error = self._resolve_service(service_name)
        if error is not None:
            self._audit(
                AuditAction.BACKUP_RETENTION,
                principal,
                object_id=service_name,
                service=service_name,
                kind=error.kind,
            )
            return OperationResult(error=error)
        del service
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or not (RETENTION_MIN_DAYS <= retention_days <= RETENTION_MAX_DAYS)
        ):
            invalid = OperationError(
                kind=KIND_INVALID_VALUE,
                reason=(
                    f"retention_days must be between {RETENTION_MIN_DAYS} "
                    f"and {RETENTION_MAX_DAYS}"
                ),
                object_id=service_name,
            )
            self._audit(
                AuditAction.BACKUP_RETENTION,
                principal,
                object_id=service_name,
                service=service_name,
                kind=invalid.kind,
            )
            return OperationResult(error=invalid)

        timeout = self._lock_timeout(principal, lock_timeout_s)
        keys = [service_key(service_name)]
        async with self._locks.acquire(keys, timeout) as acquired:
            if not acquired:
                return OperationResult(
                    error=self._lock_busy_error(
                        AuditAction.BACKUP_RETENTION,
                        principal,
                        object_id=service_name,
                        service=service_name,
                        keys=keys,
                    )
                )
            outcome = await self._call_gateway(
                "apply_retention",
                service_name,
                retention_days,
                **({"ctx": ctx} if ctx is not None else {}),
            )
            report = (
                outcome.value
                if isinstance(outcome.value, RetentionReport)
                else None
            )
            if report is not None:
                await self._mark_retention_deleted(report)
            if not outcome.is_ok:
                op_error = self._error_from_outcome(outcome, service_name)
                self._audit(
                    AuditAction.BACKUP_RETENTION,
                    principal,
                    object_id=service_name,
                    service=service_name,
                    kind=op_error.kind,
                )
                return OperationResult(error=op_error)
            if report is None:
                report = RetentionReport(
                    service=service_name,
                    cutoff=datetime.now(timezone.utc)
                    - timedelta(days=retention_days),
                )
            self._audit(
                AuditAction.BACKUP_RETENTION,
                principal,
                object_id=service_name,
                service=service_name,
                kind=None,
            )
            return OperationResult(ok=report)

    async def _mark_retention_deleted(self, report: RetentionReport) -> None:
        repository = self._repository
        if repository is None:
            return
        for snapshot_id in report.deleted_ids or ():
            try:
                await repository.mark_deleted(str(snapshot_id))
            except Exception as exc:  # noqa: BLE001 — частичный отказ не роняет отчёт
                logger.warning(
                    "Retention mark_deleted failed for %s: %s",
                    snapshot_id,
                    type(exc).__name__,
                )


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "DeleteResult",
    "KIND_BACKUP_DISABLED",
    "KIND_CANCELLED",
    "KIND_FAILED",
    "KIND_INVALID_VALUE",
    "KIND_KOPIA_FAILED",
    "KIND_KOPIA_UNAVAILABLE",
    "KIND_NOT_CONFIGURED",
    "KIND_OPERATION_IN_PROGRESS",
    "KIND_PATH_TRAVERSAL",
    "KIND_SERVICE_NOT_FOUND",
    "KIND_SNAPSHOT_DELETED",
    "KIND_SNAPSHOT_NOT_FOUND",
    "KIND_SNAPSHOT_SERVICE_MISMATCH",
    "KIND_SOURCE_EMPTY",
    "KIND_SOURCE_NOT_FOUND",
    "KIND_TIMEOUT",
    "KopiaGateway",
    "KopiaOutcome",
    "KopiaOutcomeKind",
    "BackupOperations",
    "OPERATION_ERROR_KINDS",
    "OperationError",
    "OperationResult",
    "RestoreResult",
    "RetentionReport",
    "RETENTION_MAX_DAYS",
    "RETENTION_MIN_DAYS",
    "SnapshotInfo",
]
