"""Пакет Kopia-интеграции Master (ADR-006, T2.2).

Модули:
- ``connection`` — frozen ``KopiaConnectionConfig``/``KopiaTimeouts``;
- ``env_builder`` — единый ``build_kopia_env``/``build_argv``/redaction;
- ``runner`` — ``SubprocessRunner`` с обязательным timeout и kill process group;
- ``gateway`` — ``KopiaGateway`` Protocol и ``KopiaCliGateway``;
- ``paths`` — ``ServicePathResolver`` (authoritative пути, source/restore guard);
- ``locks`` — ``OperationLocks`` (in-process локи операций service → snapshot);
- ``models`` — ``KopiaOutcome``/``KopiaOutcomeKind`` и typed-модели.
"""

from app.services.kopia.connection import KopiaConnectionConfig, KopiaTimeouts
from app.services.kopia.env_builder import (
    KopiaEnvBuilder,
    build_argv,
    build_kopia_env,
    redact,
    redact_text,
)
from app.services.kopia.gateway import (
    KopiaCliGateway,
    KopiaGateway,
    is_valid_snapshot_id,
    parse_manifest_id,
    plan_retention,
)
from app.services.kopia.models import (
    DeleteResult,
    KopiaOutcome,
    KopiaOutcomeKind,
    RestoreResult,
    RetentionReport,
    ServicePathError,
    SnapshotInfo,
)
from app.services.kopia.locks import (
    OperationLocks,
    normalize_lock_keys,
    service_key,
    snapshot_key,
)
from app.services.kopia.paths import (
    PathTraversalError,
    ServicePathResolver,
    has_regular_file,
    source_validation_error,
)
from app.services.kopia.runner import RunResult, SubprocessRunner

__all__ = [
    "DeleteResult",
    "KopiaCliGateway",
    "KopiaConnectionConfig",
    "KopiaEnvBuilder",
    "KopiaGateway",
    "KopiaOutcome",
    "KopiaOutcomeKind",
    "KopiaTimeouts",
    "OperationLocks",
    "PathTraversalError",
    "RestoreResult",
    "RetentionReport",
    "RunResult",
    "ServicePathError",
    "ServicePathResolver",
    "SnapshotInfo",
    "SubprocessRunner",
    "build_argv",
    "build_kopia_env",
    "has_regular_file",
    "is_valid_snapshot_id",
    "normalize_lock_keys",
    "parse_manifest_id",
    "plan_retention",
    "redact",
    "redact_text",
    "service_key",
    "snapshot_key",
    "source_validation_error",
]
