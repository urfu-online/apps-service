"""Аудит привилегированных операций Master (ADR-004, T1.3).

Bounded-реализация: структурная JSON-строка в логгер ``master.audit``.
Запись best-effort — сбой аудита не отменяет уже выполненную операцию.
Секреты (пароли/токены/заголовки авторизации) в события не попадают.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from app.core.access import Principal

logger = logging.getLogger(__name__)

AUDIT_LOGGER_NAME = "master.audit"

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|authorization)\b"
    r"(\s*[=:]\s*)(\S+)"
)


class AuditAction(str, Enum):
    """Закрытый набор действий аудита."""

    BACKUP_CREATE = "backup.create"
    BACKUP_RESTORE = "backup.restore"
    BACKUP_DELETE = "backup.delete"
    BACKUP_RETENTION = "backup.retention"
    LOGS_EXPORT = "logs.export"
    SERVICE_MUTATION = "service.mutation"

    # lower-case алиасы для удобства вызова
    backup_create = "backup.create"
    backup_restore = "backup.restore"
    backup_delete = "backup.delete"
    backup_retention = "backup.retention"
    logs_export = "logs.export"
    service_mutation = "service.mutation"


class AuditOutcome(str, Enum):
    """Закрытый набор исходов операции для аудита."""

    OK = "ok"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID = "invalid"
    FAILED = "failed"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"

    # lower-case алиасы для удобства вызова
    ok = "ok"
    denied = "denied"
    not_found = "not_found"
    conflict = "conflict"
    invalid = "invalid"
    failed = "failed"
    timeout = "timeout"
    unavailable = "unavailable"


def redact_secrets(value: str) -> str:
    """Замаскировать Bearer-токены и присваивания секретов в строке."""
    result = _BEARER_RE.sub("Bearer ***", value)
    result = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}***",
        result,
    )
    return result


def _redact_optional(value: str | None) -> str | None:
    if value is None:
        return None
    return redact_secrets(str(value))


def _serialize_principal(principal: Principal | str | Mapping[str, Any] | None) -> Any:
    if principal is None:
        return None
    if isinstance(principal, Principal):
        return {
            "user_id": redact_secrets(str(principal.user_id)),
            "username": redact_secrets(str(principal.username)),
            "auth_provider": principal.auth_provider,
            "roles": list(principal.roles),
        }
    if isinstance(principal, Mapping):
        # В словаре могут оказаться пароль/токен из «сырого» payload —
        # сериализуем только безопасные поля Principal.
        converted = Principal.from_session_dict(principal)
        if converted is not None:
            return _serialize_principal(converted)
        return None
    return redact_secrets(str(principal))


@dataclass(frozen=True)
class AuditEvent:
    """Событие аудита мутации/попытки доступа.

    Порядок полей соответствует контракту спеки:
    ``ts, principal, action, object_id, service, outcome, error_code``.
    """

    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    principal: Principal | str | Mapping[str, Any] | None = None
    action: AuditAction | str = AuditAction.SERVICE_MUTATION
    object_id: str | None = None
    service: str | None = None
    outcome: AuditOutcome | str = AuditOutcome.OK
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-совместимое представление события (без секретов)."""
        if isinstance(self.ts, datetime):
            ts = self.ts if self.ts.tzinfo is not None else self.ts.replace(tzinfo=timezone.utc)
            ts_value = ts.astimezone(timezone.utc).isoformat()
        else:
            ts_value = redact_secrets(str(self.ts))

        action = (
            self.action.value
            if isinstance(self.action, AuditAction)
            else redact_secrets(str(self.action))
        )
        outcome = (
            self.outcome.value
            if isinstance(self.outcome, AuditOutcome)
            else redact_secrets(str(self.outcome))
        )
        return {
            "ts": ts_value,
            "principal": _serialize_principal(self.principal),
            "action": action,
            "object_id": _redact_optional(self.object_id),
            "service": _redact_optional(self.service),
            "outcome": outcome,
            "error_code": _redact_optional(self.error_code),
        }

    def to_json(self) -> str:
        """Сериализовать событие в одну JSON-строку."""
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, default=str)


class AuditSink:
    """Best-effort приёмник аудита: структурный JSON в логгер ``master.audit``."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(AUDIT_LOGGER_NAME)

    def record(self, event: AuditEvent) -> None:
        """Записать событие аудита; любые сбои подавляются (best-effort)."""
        try:
            payload = event.to_dict()
            line = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
            self.logger.info(line)
        except Exception:  # noqa: BLE001 — аудит не должен ломать операцию
            logger.debug("audit record failed", exc_info=True)
