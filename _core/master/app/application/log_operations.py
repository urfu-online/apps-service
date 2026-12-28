"""Прикладной фасад операций с логами сервисов (T1.4, ADR-004 §2).

``LogOperations`` — единственный вход UI/API к ``LogManager``/service lookup:
роуты и страницы не обращаются к ``app.state.log_manager`` напрямую.
Методы возвращают ``OperationResult[T]`` с типизированной ошибкой
``OperationError(kind, reason, object_id)``; фасад не бросает на внешних сбоях.

Экспорт логов — привилегированная операция: пишет ``AuditEvent(logs.export)``
в ``AuditSink`` с ``Principal`` (outcome ok/not_found/...). Количество строк
задаётся ``TailSpec`` (T2.5, ADR-006 §9): ``TailSpec.All`` — все строки
(экспорт по умолчанию), ``TailSpec.Lines(n)`` — последние ``n`` строк
(``n >= 1``); сентинел ``tail=0`` не используется.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, Mapping, TypeVar

from app.core.access import Principal
from app.core.audit import AuditAction, AuditEvent, AuditOutcome, AuditSink
from app.services.tail_spec import TailSpec

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Закрытый набор kind ошибок фасада (T1.4 использует подмножество Kopia-набора).
KIND_SERVICE_NOT_FOUND = "service_not_found"
KIND_INVALID_VALUE = "invalid_value"
KIND_UNAVAILABLE = "unavailable"
KIND_FAILED = "failed"


@dataclass(frozen=True)
class OperationError:
    """Типизированная ошибка прикладной операции фасада."""

    kind: str
    reason: str | None = None
    object_id: str | None = None


@dataclass(frozen=True)
class OperationResult(Generic[T]):
    """Результат прикладной операции: либо ``ok``, либо ``error``."""

    ok: T | None = None
    error: OperationError | None = None

    @property
    def is_ok(self) -> bool:
        """Успешна ли операция (нет ошибки)."""
        return self.error is None


def _audit_outcome_for_kind(kind: str) -> AuditOutcome:
    mapping = {
        KIND_SERVICE_NOT_FOUND: AuditOutcome.NOT_FOUND,
        KIND_INVALID_VALUE: AuditOutcome.INVALID,
        KIND_UNAVAILABLE: AuditOutcome.UNAVAILABLE,
        KIND_FAILED: AuditOutcome.FAILED,
    }
    return mapping.get(kind, AuditOutcome.FAILED)


class LogOperations:
    """Фасад чтения/поиска/статистики/экспорта логов сервисов.

    Parameters
    ----------
    log_manager:
        ``LogManager`` (Docker logs + кэш).
    discovery:
        Источник сервисов (``ServiceDiscovery``/будущий каталог) с методом
        ``get_service(name)`` и ``services``.
    audit_sink:
        Приёмник аудита; экспорт пишет ``AuditAction.LOGS_EXPORT``.
    """

    def __init__(
        self,
        log_manager: Any,
        discovery: Any,
        audit_sink: AuditSink | None = None,
    ) -> None:
        self._log_manager = log_manager
        self._discovery = discovery
        self._audit_sink = audit_sink

    # ── чтение (read-only) ──────────────────────────────────────────────

    def list_service_names(self) -> list[str]:
        """Имена сервисов, известных каталогу/discovery."""
        services = getattr(self._discovery, "services", None)
        if isinstance(services, Mapping):
            return list(services.keys())
        return []

    def _resolve_service(self, service_name: str) -> tuple[Any | None, OperationError | None]:
        if not service_name or not isinstance(service_name, str):
            return None, OperationError(
                kind=KIND_INVALID_VALUE,
                reason="Некорректное имя сервиса",
                object_id=str(service_name),
            )
        try:
            service = self._discovery.get_service(service_name)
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

    async def get_logs(
        self,
        service_name: str,
        tail: TailSpec = TailSpec.Lines(100),
        since: str | None = None,
        principal: Principal | str | Mapping[str, Any] | None = None,
        *,
        full_scan: bool = False,
    ) -> OperationResult[list[str]]:
        """Получить последние строки логов сервиса (read-only операция).

        ``tail`` — ``TailSpec`` (``TailSpec.All`` или ``TailSpec.Lines(n>=1)``);
        иные значения отклоняются типизированной ошибкой ``invalid_value``.
        """
        del principal  # чтение не мутация; параметр сохранён для единого контракта
        if not isinstance(tail, TailSpec):
            return OperationResult(
                error=OperationError(
                    kind=KIND_INVALID_VALUE,
                    reason="tail должен быть TailSpec",
                    object_id=service_name,
                )
            )
        service, error = self._resolve_service(service_name)
        if error is not None:
            return OperationResult(error=error)
        if self._log_manager is None:
            return OperationResult(
                error=OperationError(
                    kind=KIND_UNAVAILABLE,
                    reason="Log manager недоступен",
                    object_id=service_name,
                )
            )
        try:
            logs = await self._log_manager.get_service_logs(
                service,
                tail=tail,
                since=since,
                skip_cache=full_scan,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to read logs for %s: %s", service_name, type(exc).__name__)
            return OperationResult(
                error=OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось получить логи",
                    object_id=service_name,
                )
            )
        return OperationResult(ok=list(logs or []))

    async def search_logs(
        self,
        service_name: str,
        query: str,
        limit: int = 50,
        case_sensitive: bool = False,
        full_scan: bool = False,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[list[str]]:
        """Поиск по логам сервиса (read-only операция)."""
        del principal
        service, error = self._resolve_service(service_name)
        if error is not None:
            return OperationResult(error=error)
        if not isinstance(query, str) or not query:
            return OperationResult(
                error=OperationError(
                    kind=KIND_INVALID_VALUE,
                    reason="Пустой поисковый запрос",
                    object_id=service_name,
                )
            )
        if self._log_manager is None:
            return OperationResult(
                error=OperationError(
                    kind=KIND_UNAVAILABLE,
                    reason="Log manager недоступен",
                    object_id=service_name,
                )
            )
        try:
            results = await self._log_manager.search_logs(
                service,
                query=query,
                limit=limit,
                case_sensitive=case_sensitive,
                full_scan=full_scan,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to search logs for %s: %s", service_name, type(exc).__name__)
            return OperationResult(
                error=OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось выполнить поиск по логам",
                    object_id=service_name,
                )
            )
        return OperationResult(ok=list(results or []))

    async def get_log_stats(
        self,
        service_name: str,
        full_scan: bool = False,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[dict[str, Any]]:
        """Статистика логов сервиса (read-only операция)."""
        del principal
        service, error = self._resolve_service(service_name)
        if error is not None:
            return OperationResult(error=error)
        if self._log_manager is None:
            return OperationResult(
                error=OperationError(
                    kind=KIND_UNAVAILABLE,
                    reason="Log manager недоступен",
                    object_id=service_name,
                )
            )
        try:
            stats = await self._log_manager.get_log_stats(service, full_scan=full_scan)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to read log stats for %s: %s", service_name, type(exc).__name__)
            return OperationResult(
                error=OperationError(
                    kind=KIND_FAILED,
                    reason="Не удалось получить статистику логов",
                    object_id=service_name,
                )
            )
        return OperationResult(ok=dict(stats or {}))

    # ── экспорт (мутация с аудитом) ─────────────────────────────────────

    async def export_logs(
        self,
        service_name: str,
        tail: TailSpec | Principal | str | Mapping[str, Any] = TailSpec.All,
        principal: Principal | str | Mapping[str, Any] | None = None,
    ) -> OperationResult[Path]:
        """Экспортировать логи сервиса в файл и записать аудит ``logs.export``.

        По умолчанию ``tail=TailSpec.All`` (все логи). Поддерживается и
        legacy-вызов ``export_logs(service_name, principal)`` (позиционный
        principal): тогда ``tail`` считается ``TailSpec.All``.
        """
        if not isinstance(tail, TailSpec):
            if principal is None:
                # Совместимость T1.4: второй позиционный аргумент — principal.
                principal = tail
                tail = TailSpec.All
            else:
                invalid = OperationError(
                    kind=KIND_INVALID_VALUE,
                    reason="tail должен быть TailSpec",
                    object_id=service_name,
                )
                self._audit_export(service_name, principal, invalid.kind)
                return OperationResult(error=invalid)
        service, error = self._resolve_service(service_name)
        if error is not None:
            self._audit_export(service_name, principal, error.kind)
            return OperationResult(error=error)
        if self._log_manager is None:
            unavailable = OperationError(
                kind=KIND_UNAVAILABLE,
                reason="Log manager недоступен",
                object_id=service_name,
            )
            self._audit_export(service_name, principal, unavailable.kind)
            return OperationResult(error=unavailable)
        try:
            export_path = await self._log_manager.export_logs(service, tail=tail)
        except ValueError as exc:
            invalid = OperationError(
                kind=KIND_INVALID_VALUE,
                reason=str(exc),
                object_id=service_name,
            )
            self._audit_export(service_name, principal, invalid.kind)
            return OperationResult(error=invalid)
        except Exception as exc:  # noqa: BLE001
            logger.error("Log export failed for %s: %s", service_name, type(exc).__name__)
            failed = OperationError(
                kind=KIND_FAILED,
                reason="Failed to export logs",
                object_id=service_name,
            )
            self._audit_export(service_name, principal, failed.kind)
            return OperationResult(error=failed)
        self._audit_export(service_name, principal, None)
        return OperationResult(ok=Path(export_path))

    def _audit_export(
        self,
        service_name: str | None,
        principal: Principal | str | Mapping[str, Any] | None,
        error_kind: str | None,
    ) -> None:
        """Best-effort запись ``AuditEvent(logs.export)`` с principal."""
        if self._audit_sink is None:
            return
        outcome = AuditOutcome.OK if error_kind is None else _audit_outcome_for_kind(error_kind)
        event = AuditEvent(
            principal=principal,
            action=AuditAction.LOGS_EXPORT,
            object_id=service_name,
            service=service_name,
            outcome=outcome,
            error_code=error_kind,
        )
        try:
            self._audit_sink.record(event)
        except Exception:  # noqa: BLE001 — аудит best-effort
            logger.debug("Audit record failed for logs.export", exc_info=True)


__all__ = [
    "KIND_FAILED",
    "KIND_INVALID_VALUE",
    "KIND_SERVICE_NOT_FOUND",
    "KIND_UNAVAILABLE",
    "LogOperations",
    "OperationError",
    "OperationResult",
]
