"""Типизированные исходы и модели Kopia-интеграции (ADR-006, T2.2).

Закрытый набор ``KopiaOutcomeKind`` и ``KopiaOutcome[T]`` — единственный
контракт границы Kopia-порта: gateway не бросает исключений на внешних сбоях,
а возвращает типизированный исход с причиной и очищенным ``stderr_tail``.

Модели намеренно не зависят от ``backup_operations``; фасад
``BackupOperations`` импортирует и реэкспортирует их из этого модуля (T2.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Generic, TypeVar

T = TypeVar("T")


class KopiaOutcomeKind(str, Enum):
    """Закрытый набор исходов ``KopiaGateway`` (ADR-006 §3).

    Верхние имена — канонические; строчные псевдонимы сохранены для
    совместимости с переходным фасадом T1.5.
    """

    OK = "ok"
    NOT_CONFIGURED = "not_configured"
    SOURCE_NOT_FOUND = "source_not_found"
    SOURCE_EMPTY = "source_empty"
    SNAPSHOT_NOT_FOUND = "snapshot_not_found"
    SNAPSHOT_DELETED = "snapshot_deleted"
    OPERATION_IN_PROGRESS = "operation_in_progress"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    PATH_TRAVERSAL = "path_traversal"
    KOPIA_UNAVAILABLE = "kopia_unavailable"
    KOPIA_FAILED = "kopia_failed"

    ok = "ok"
    not_configured = "not_configured"
    source_not_found = "source_not_found"
    source_empty = "source_empty"
    snapshot_not_found = "snapshot_not_found"
    snapshot_deleted = "snapshot_deleted"
    operation_in_progress = "operation_in_progress"
    timeout = "timeout"
    cancelled = "cancelled"
    path_traversal = "path_traversal"
    kopia_unavailable = "kopia_unavailable"
    kopia_failed = "kopia_failed"


def kind_value(kind: KopiaOutcomeKind | str) -> str:
    """Вернуть строковое значение ``kind`` (enum или строка)."""
    return kind.value if isinstance(kind, Enum) else str(kind)


@dataclass(frozen=True)
class KopiaOutcome(Generic[T]):
    """Типизированный исход операции Kopia.

    Attributes:
        kind: закрытый набор ``KopiaOutcomeKind``.
        value: полезная нагрузка при успехе (``ok`` / ``snapshot_deleted``).
        reason: причина отказа или пояснение (без секретов).
        stderr_tail: хвост stderr, обрезанный и очищенный от секретов.
        returncode: код возврата процесса (если запускался).
        duration_s: длительность операции в секундах.
    """

    kind: KopiaOutcomeKind | str
    value: T | None = None
    reason: str | None = None
    stderr_tail: str | None = None
    returncode: int | None = None
    duration_s: float = 0.0

    @property
    def is_ok(self) -> bool:
        """Успешен ли исход (``kind == ok``)."""
        return kind_value(self.kind) == KopiaOutcomeKind.OK.value


@dataclass(frozen=True)
class SnapshotInfo:
    """Информация о снапшоте Kopia."""

    snapshot_id: str
    service: str
    timestamp: datetime
    size_bytes: int | None = None
    deleted: bool = False


@dataclass(frozen=True)
class RestoreResult:
    """Результат успешного восстановления снапшота."""

    snapshot_id: str
    service: str
    target: str
    used_db_restore: bool = False


@dataclass(frozen=True)
class DeleteResult:
    """Результат удаления снапшота (идемпотентный)."""

    snapshot_id: str
    already_deleted: bool = False


@dataclass(frozen=True)
class RetentionReport:
    """Отчёт применения retention (идемпотентный)."""

    service: str
    deleted_ids: tuple[str, ...] = ()
    kept_ids: tuple[str, ...] = ()
    cutoff: datetime | None = None
    failed_ids: tuple[str, ...] = ()


class ServicePathError(str, Enum):
    """Типы ошибок путей сервиса (маппятся в ``KopiaOutcome.kind``)."""

    SOURCE_NOT_FOUND = "source_not_found"
    SOURCE_EMPTY = "source_empty"
    PATH_TRAVERSAL = "path_traversal"

    source_not_found = "source_not_found"
    source_empty = "source_empty"
    path_traversal = "path_traversal"


__all__ = [
    "DeleteResult",
    "KopiaOutcome",
    "KopiaOutcomeKind",
    "RestoreResult",
    "RetentionReport",
    "ServicePathError",
    "SnapshotInfo",
    "kind_value",
]
