"""Порт ``KopiaGateway`` и CLI-реализация ``KopiaCliGateway`` (ADR-006 §3, T2.2).

``KopiaCliGateway`` — единственный адаптер, знающий про bash-скрипты и
``kopia`` CLI; процессы запускаются только через ``SubprocessRunner`` с
обязательным timeout, единым env из ``build_kopia_env`` и argv из
``build_argv``. Gateway не бросает на внешних сбоях — возвращает
типизированный ``KopiaOutcome``.

``apply_retention`` (T2.3, ADR-006 §7) реализован через поддерживаемые
операции ``list_snapshots`` (``kopia snapshot list --json``) и
``delete_snapshot`` (``kopia snapshot delete``) с тем же connection env:
cutoff = ``now_utc - retention_days``; удаляются снапшоты с timestamp
строго ``< cutoff``, кроме самого свежего (правило «минимум один хранится»).
Legacy policy-скрипт и его неподдерживаемые флаги из runtime-пути выведены.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from app.services.kopia.connection import KopiaConnectionConfig
from app.services.kopia.env_builder import (
    CREATE,
    DELETE,
    LIST,
    RESTORE,
    KopiaEnvBuilder,
    redact_text,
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
from app.services.kopia.paths import (
    ServicePathResolver,
    source_validation_error,
)
from app.services.kopia.runner import RunResult, SubprocessRunner

logger = logging.getLogger(__name__)

# Kopia manifest ID — 16 random bytes в hex (32 hex-символа); legacy-формат
# k[alphanumeric] (root/object ID) оставлен для совместимости существующих
# BackupRecord и dry-run/тестовых контрактов.
SNAPSHOT_ID_PATTERN = re.compile(r"^(?:k[0-9a-zA-Z]+|[0-9a-f]{32})$")
STDERR_TAIL_LIMIT = 2000

_CONNECTIVITY_MARKERS = (
    "cannot connect",
    "connection refused",
    "connection reset",
    "no route to host",
    "name or service not known",
    "no such host",
    "dial tcp",
    "i/o timeout",
    "server is not running",
    "not connected to a repository",
    "repository is not connected",
    "failed to connect",
)

_NOT_FOUND_MARKERS = (
    "not found",
    "does not exist",
    "no such manifest",
    "no such object",
    "no such snapshot",
)


def is_valid_snapshot_id(value: Any) -> bool:
    """Строгая проверка snapshot ID: Kopia manifest ID (32 hex) или ``k...``."""
    return isinstance(value, str) and SNAPSHOT_ID_PATTERN.fullmatch(value) is not None


def parse_manifest_id(stdout: str) -> str | None:
    """Извлечь manifest ID из последней непустой строки stdout.

    Контракт §4.2: последняя строка stdout — manifest ID, строго
    ``^k[0-9a-zA-Z]+$``. Никаких фиктивных ID/эвристик: невалидный вывод
    возвращает ``None`` (gateway → ``kopia_failed``).
    """
    if not stdout:
        return None
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    candidate = lines[-1]
    return candidate if SNAPSHOT_ID_PATTERN.fullmatch(candidate) else None


def _as_utc(value: datetime) -> datetime:
    """Привести datetime к UTC (naive трактуется как UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def plan_retention(
    snapshots: Sequence[SnapshotInfo],
    cutoff: datetime,
) -> tuple[list[SnapshotInfo], list[SnapshotInfo]]:
    """Разделить снапшоты на удаляемые и сохраняемые (ADR-006 §7).

    Правило: удаляются активные снапшоты с ``timestamp < cutoff``, кроме
    самого свежего (он сохраняется даже если старше cutoff) — «минимум один
    хранится». Снапшоты с ``timestamp == cutoff`` не удаляются (строгое
    ``<``). Уже удалённые (``SnapshotInfo.deleted``) в активный список не
    входят.

    Args:
        snapshots: снапшоты сервиса.
        cutoff: граница хранения (UTC-aware).

    Returns:
        Кортеж ``(to_delete, kept)``; оба списка упорядочены по возрастанию
        ``(timestamp, snapshot_id)`` для детерминированного отчёта.
    """
    threshold = _as_utc(cutoff)
    active = [snap for snap in snapshots if not getattr(snap, "deleted", False)]
    if not active:
        return [], []
    ordered = sorted(
        active,
        key=lambda snap: (_as_utc(snap.timestamp), snap.snapshot_id),
    )
    newest = ordered[-1]
    to_delete: list[SnapshotInfo] = []
    kept: list[SnapshotInfo] = []
    for snap in ordered:
        if snap is newest or _as_utc(snap.timestamp) >= threshold:
            kept.append(snap)
        else:
            to_delete.append(snap)
    return to_delete, kept


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return datetime.now(timezone.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _extract_id(item: Mapping[str, Any]) -> str | None:
    for key in ("id", "snapshot_id", "manifest_id", "manifestID"):
        value = item.get(key)
        if is_valid_snapshot_id(value):
            return str(value)
    root_entry = item.get("rootEntry")
    if isinstance(root_entry, Mapping):
        value = root_entry.get("manifestID") or root_entry.get("id")
        if is_valid_snapshot_id(value):
            return str(value)
    return None


def _extract_service(item: Mapping[str, Any], default: str) -> str:
    for key in ("host", "hostname", "service", "service_name"):
        value = item.get(key)
        if value:
            return str(value)
    source = item.get("source")
    if isinstance(source, Mapping) and source.get("host"):
        return str(source["host"])
    return default


def _extract_size(item: Mapping[str, Any]) -> int | None:
    for key in ("size_bytes", "size"):
        value = item.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    stats = item.get("stats")
    if isinstance(stats, Mapping):
        value = (
            stats.get("totalSize")
            or stats.get("totalFileSize")
            or stats.get("totalBytes")
        )
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


def _parse_snapshot_items(payload: Any, service: str) -> list[SnapshotInfo]:
    if isinstance(payload, Mapping):
        if isinstance(payload.get("snapshots"), list):
            raw_items = payload["snapshots"]
        else:
            raw_items = [payload]
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ValueError("expected JSON array of snapshots")
    infos: list[SnapshotInfo] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        snapshot_id = _extract_id(item)
        if snapshot_id is None:
            continue
        timestamp_raw = (
            item.get("timestamp")
            or item.get("startTime")
            or item.get("created_at")
            or item.get("time")
        )
        infos.append(
            SnapshotInfo(
                snapshot_id=snapshot_id,
                service=_extract_service(item, service),
                timestamp=_parse_datetime(timestamp_raw),
                size_bytes=_extract_size(item),
                deleted=bool(item.get("deleted", False)),
            )
        )
    return infos


@runtime_checkable
class KopiaGateway(Protocol):
    """Порт операций Kopia (ADR-006 §3)."""

    async def create_snapshot(
        self,
        service: str,
        source_path: Path,
        tags: Mapping[str, str] | None = None,
        ctx: Any = None,
    ) -> KopiaOutcome[SnapshotInfo]:
        """Создать снапшот сервиса из ``source_path``."""
        ...

    async def restore_snapshot(
        self,
        snapshot_id: str,
        target: Path,
        ctx: Any = None,
        *,
        service: str | None = None,
        force: bool = False,
    ) -> KopiaOutcome[RestoreResult]:
        """Восстановить снапшот ``snapshot_id`` в ``target``."""
        ...

    async def delete_snapshot(
        self,
        snapshot_id: str,
        ctx: Any = None,
    ) -> KopiaOutcome[DeleteResult]:
        """Удалить снапшот Kopia (идемпотентно)."""
        ...

    async def list_snapshots(
        self,
        service: str,
        ctx: Any = None,
    ) -> KopiaOutcome[list[SnapshotInfo]]:
        """Список снапшотов сервиса из Kopia."""
        ...

    async def apply_retention(
        self,
        service: str,
        retention_days: int,
        ctx: Any = None,
    ) -> KopiaOutcome[RetentionReport]:
        """Применить retention: list → cutoff → delete старых, кроме свежего."""
        ...


class KopiaCliGateway:
    """CLI-реализация ``KopiaGateway`` поверх bash-скриптов и ``kopia`` CLI."""

    def __init__(
        self,
        config: KopiaConnectionConfig,
        env_builder: KopiaEnvBuilder | None = None,
        runner: SubprocessRunner | Any | None = None,
        path_resolver: ServicePathResolver | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.env_builder = env_builder or KopiaEnvBuilder(config)
        self.runner = runner if runner is not None else SubprocessRunner()
        self.path_resolver = path_resolver or ServicePathResolver(
            config.services_root, config.core_root
        )
        self._clock: Callable[[], datetime] = clock or (
            lambda: datetime.now(timezone.utc)
        )

    # ── helpers ─────────────────────────────────────────────────────────

    @staticmethod
    def _duration(start: float) -> float:
        return round(time.monotonic() - start, 4)

    def _redact(self, text: str | None) -> str:
        return redact_text(text, self.config)

    def _stderr_tail(self, value: str | None) -> str | None:
        if not value:
            return None
        redacted = self._redact(value)
        return redacted[-STDERR_TAIL_LIMIT:]

    def _not_configured(self, start: float) -> KopiaOutcome[Any]:
        reason = self.config.missing_config_reason() or "Kopia не настроена"
        return KopiaOutcome(
            kind=KopiaOutcomeKind.NOT_CONFIGURED,
            reason=reason,
            duration_s=self._duration(start),
        )

    def _fail(
        self,
        start: float,
        kind: KopiaOutcomeKind,
        reason: str,
        *,
        stderr_tail: str | None = None,
        returncode: int | None = None,
        value: Any = None,
    ) -> KopiaOutcome[Any]:
        return KopiaOutcome(
            kind=kind,
            value=value,
            reason=self._redact(reason),
            stderr_tail=self._stderr_tail(stderr_tail),
            returncode=returncode,
            duration_s=self._duration(start),
        )

    @staticmethod
    def _cancel_event(ctx: Any) -> Any:
        if ctx is None:
            return None
        inner = getattr(ctx, "cancel_event", None)
        if inner is not None and (
            hasattr(inner, "is_set") or hasattr(inner, "wait")
        ):
            return inner
        if hasattr(ctx, "is_set") or hasattr(ctx, "wait"):
            return ctx
        return None

    @staticmethod
    def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
        lower = (text or "").lower()
        return any(marker in lower for marker in markers)

    def _failure_reason(
        self, operation: str, result: RunResult
    ) -> tuple[KopiaOutcomeKind, str]:
        rc = result.returncode
        stderr = result.stderr_tail or ""
        if result.error:
            return KopiaOutcomeKind.KOPIA_UNAVAILABLE, result.error
        if rc in (126, 127) or self._contains_any(stderr, _CONNECTIVITY_MARKERS):
            return (
                KopiaOutcomeKind.KOPIA_UNAVAILABLE,
                f"kopia {operation} unavailable (exit {rc}): {stderr}".strip(),
            )
        return (
            KopiaOutcomeKind.KOPIA_FAILED,
            f"kopia {operation} failed (exit {rc}): {stderr}".strip(),
        )

    async def _execute(
        self,
        operation: str,
        argv: list[str],
        timeout_s: float,
        ctx: Any,
        start: float,
    ) -> tuple[KopiaOutcome[Any] | None, RunResult | None]:
        """Запустить argv через общий runner и обработать timeout/cancel/exit."""
        env = self.env_builder.build_env(self.config)
        logger.info("Kopia %s starting: argv=%s", operation, argv)
        try:
            result: RunResult = await self.runner.run(
                argv,
                env,
                timeout_s=float(timeout_s),
                cancel_event=self._cancel_event(ctx),
            )
        except asyncio.CancelledError:
            return (
                self._fail(
                    start,
                    KopiaOutcomeKind.CANCELLED,
                    f"kopia {operation} cancelled",
                ),
                None,
            )
        except Exception as exc:  # noqa: BLE001 — gateway не бросает
            return (
                self._fail(
                    start,
                    KopiaOutcomeKind.KOPIA_FAILED,
                    f"kopia {operation} runner error: {exc}",
                ),
                None,
            )
        logger.info(
            "Kopia %s finished: duration=%.3fs rc=%s",
            operation,
            result.duration_s,
            result.returncode,
        )
        if result.timed_out:
            return (
                self._fail(
                    start,
                    KopiaOutcomeKind.TIMEOUT,
                    f"kopia {operation} timed out after {timeout_s}s",
                    stderr_tail=result.stderr_tail,
                    returncode=result.returncode,
                ),
                result,
            )
        if result.cancelled:
            return (
                self._fail(
                    start,
                    KopiaOutcomeKind.CANCELLED,
                    f"kopia {operation} cancelled",
                    stderr_tail=result.stderr_tail,
                    returncode=result.returncode,
                ),
                result,
            )
        if result.error is not None or result.returncode != 0:
            kind, reason = self._failure_reason(operation, result)
            logger.error(
                "Kopia %s failed: rc=%s stderr=%s",
                operation,
                result.returncode,
                self._redact(result.stderr_tail),
            )
            return (
                self._fail(
                    start,
                    kind,
                    reason,
                    stderr_tail=result.stderr_tail,
                    returncode=result.returncode,
                ),
                result,
            )
        return None, result

    def _guard_config(self, start: float) -> KopiaOutcome[Any] | None:
        if not self.config.is_configured:
            return self._not_configured(start)
        return None

    def _guard_script(self, start: float, script_name: str) -> KopiaOutcome[Any] | None:
        script = Path(self.config.scripts_root) / script_name
        if not script.exists():
            return self._fail(
                start,
                KopiaOutcomeKind.KOPIA_UNAVAILABLE,
                f"Script not found: {script}",
            )
        return None

    # ── create ──────────────────────────────────────────────────────────

    async def create_snapshot(
        self,
        service: str,
        source_path: Path,
        tags: Mapping[str, str] | None = None,
        ctx: Any = None,
    ) -> KopiaOutcome[SnapshotInfo]:
        """Создать снапшот сервиса (manifest ID строго из последней строки stdout)."""
        start = time.monotonic()
        guard = self._guard_config(start)
        if guard is not None:
            return guard
        if not self.config.dry_run:
            kind, reason = source_validation_error(Path(source_path))
            if kind is not None:
                return self._fail(start, kind, reason or "invalid source")
        try:
            argv = self.env_builder.build_argv(
                CREATE,
                source=source_path,
                service=service,
                tags=tags,
            )
        except ValueError as exc:
            return self._fail(start, KopiaOutcomeKind.KOPIA_FAILED, str(exc))
        if self.config.dry_run:
            logger.info("Kopia create dry-run: argv=%s", argv)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=SnapshotInfo(
                    snapshot_id="dry-run",
                    service=service,
                    timestamp=datetime.now(timezone.utc),
                    size_bytes=0,
                ),
                duration_s=self._duration(start),
            )
        guard = self._guard_script(start, "kopia_backup.sh")
        if guard is not None:
            return guard
        outcome, result = await self._execute(
            CREATE, argv, self.config.timeouts.create_s, ctx, start
        )
        if outcome is not None:
            return outcome
        assert result is not None
        manifest_id = parse_manifest_id(result.stdout)
        if manifest_id is None:
            return self._fail(
                start,
                KopiaOutcomeKind.KOPIA_FAILED,
                "Invalid or missing manifest ID in backup script output",
                stderr_tail=result.stderr_tail,
                returncode=result.returncode,
            )
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=SnapshotInfo(
                snapshot_id=manifest_id,
                service=service,
                timestamp=datetime.now(timezone.utc),
                size_bytes=0,
            ),
            stderr_tail=self._stderr_tail(result.stderr_tail),
            returncode=result.returncode,
            duration_s=self._duration(start),
        )

    # ── restore ─────────────────────────────────────────────────────────

    async def restore_snapshot(
        self,
        snapshot_id: str,
        target: Path,
        ctx: Any = None,
        *,
        service: str | None = None,
        force: bool = False,
    ) -> KopiaOutcome[RestoreResult]:
        """Восстановить снапшот в ``target`` (``--no-db`` при ``force=False``)."""
        start = time.monotonic()
        guard = self._guard_config(start)
        if guard is not None:
            return guard
        if not is_valid_snapshot_id(snapshot_id):
            return self._fail(
                start,
                KopiaOutcomeKind.KOPIA_FAILED,
                f"Invalid snapshot_id format: {snapshot_id!r}",
            )
        service_name = str(service or "")
        target_str = str(target)
        argv = self.env_builder.build_argv(
            RESTORE,
            snapshot_id=snapshot_id,
            target=target_str,
            no_db=not force,
        )
        if self.config.dry_run:
            logger.info("Kopia restore dry-run: argv=%s", argv)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=RestoreResult(
                    snapshot_id=snapshot_id,
                    service=service_name,
                    target=target_str,
                    used_db_restore=bool(force),
                ),
                duration_s=self._duration(start),
            )
        guard = self._guard_script(start, "kopia_restore.sh")
        if guard is not None:
            return guard
        outcome, result = await self._execute(
            RESTORE, argv, self.config.timeouts.restore_s, ctx, start
        )
        if outcome is not None:
            return outcome
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=RestoreResult(
                snapshot_id=snapshot_id,
                service=service_name,
                target=target_str,
                used_db_restore=bool(force),
            ),
            stderr_tail=self._stderr_tail(result.stderr_tail if result else None),
            returncode=result.returncode if result else 0,
            duration_s=self._duration(start),
        )

    # ── delete ──────────────────────────────────────────────────────────

    async def _delete_snapshot(
        self,
        snapshot_id: str,
        ctx: Any,
        *,
        timeout_s: float,
    ) -> KopiaOutcome[DeleteResult]:
        """Удалить снапшот с заданным timeout (общий для public/retention)."""
        start = time.monotonic()
        guard = self._guard_config(start)
        if guard is not None:
            return guard
        if not is_valid_snapshot_id(snapshot_id):
            return self._fail(
                start,
                KopiaOutcomeKind.KOPIA_FAILED,
                f"Invalid snapshot_id format: {snapshot_id!r}",
            )
        argv = self.env_builder.build_argv(DELETE, snapshot_id=snapshot_id)
        if self.config.dry_run:
            logger.info("Kopia delete dry-run: argv=%s", argv)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=DeleteResult(snapshot_id=snapshot_id, already_deleted=False),
                duration_s=self._duration(start),
            )
        outcome, result = await self._execute(
            DELETE, argv, timeout_s, ctx, start
        )
        if outcome is not None:
            if (
                outcome.kind == KopiaOutcomeKind.KOPIA_FAILED
                and result is not None
                and self._contains_any(result.stderr_tail or "", _NOT_FOUND_MARKERS)
            ):
                return self._fail(
                    start,
                    KopiaOutcomeKind.SNAPSHOT_DELETED,
                    f"Snapshot {snapshot_id} already absent in Kopia",
                    stderr_tail=result.stderr_tail,
                    returncode=result.returncode,
                    value=DeleteResult(
                        snapshot_id=snapshot_id, already_deleted=True
                    ),
                )
            return outcome
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=DeleteResult(snapshot_id=snapshot_id, already_deleted=False),
            stderr_tail=self._stderr_tail(result.stderr_tail if result else None),
            returncode=result.returncode if result else 0,
            duration_s=self._duration(start),
        )

    async def delete_snapshot(
        self,
        snapshot_id: str,
        ctx: Any = None,
    ) -> KopiaOutcome[DeleteResult]:
        """Удалить снапшот Kopia; уже отсутствующий → ``snapshot_deleted``."""
        return await self._delete_snapshot(
            snapshot_id, ctx, timeout_s=self.config.timeouts.delete_s
        )

    # ── list ────────────────────────────────────────────────────────────

    async def _list_snapshots(
        self,
        service: str,
        ctx: Any,
        *,
        timeout_s: float,
    ) -> KopiaOutcome[list[SnapshotInfo]]:
        """Список снапшотов с заданным timeout (общий для public/retention)."""
        start = time.monotonic()
        guard = self._guard_config(start)
        if guard is not None:
            return guard
        if not service:
            return self._fail(
                start, KopiaOutcomeKind.KOPIA_FAILED, "service is required"
            )
        argv = self.env_builder.build_argv(LIST, service=service)
        if self.config.dry_run:
            logger.info("Kopia list dry-run: argv=%s", argv)
            return KopiaOutcome(
                kind=KopiaOutcomeKind.OK,
                value=[],
                duration_s=self._duration(start),
            )
        outcome, result = await self._execute(
            LIST, argv, timeout_s, ctx, start
        )
        if outcome is not None:
            return outcome
        assert result is not None
        payload_text = result.stdout.strip()
        if not payload_text:
            snapshots: list[SnapshotInfo] = []
        else:
            try:
                payload = json.loads(payload_text)
                # `kopia snapshot list --all` возвращает снапшоты всех host'ов:
                # оставляем только принадлежащие запрошенному сервису.
                snapshots = [
                    snapshot
                    for snapshot in _parse_snapshot_items(payload, service)
                    if snapshot.service == service
                ]
            except (ValueError, TypeError) as exc:
                return self._fail(
                    start,
                    KopiaOutcomeKind.KOPIA_FAILED,
                    f"Invalid JSON from kopia snapshot list: {exc}",
                    stderr_tail=result.stderr_tail,
                    returncode=result.returncode,
                )
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=snapshots,
            stderr_tail=self._stderr_tail(result.stderr_tail),
            returncode=result.returncode,
            duration_s=self._duration(start),
        )

    async def list_snapshots(
        self,
        service: str,
        ctx: Any = None,
    ) -> KopiaOutcome[list[SnapshotInfo]]:
        """Список снапшотов сервиса через ``kopia snapshot list --json``."""
        return await self._list_snapshots(
            service, ctx, timeout_s=self.config.timeouts.delete_s
        )

    # ── retention (T2.3, ADR-006 §7) ────────────────────────────────────

    async def apply_retention(
        self,
        service: str,
        retention_days: int,
        ctx: Any = None,
    ) -> KopiaOutcome[RetentionReport]:
        """Применить retention сервиса через list/delete Kopia (идемпотентно).

        Алгоритм (ADR-006 §7):
        1. ``list_snapshots(service)`` через ``kopia snapshot list --json``;
        2. ``cutoff = now_utc - retention_days``;
        3. удалить снапшоты с ``timestamp < cutoff``, кроме самого свежего
           (даже если он старше cutoff — «минимум один хранится»);
        4. удаление — через ``delete_snapshot`` тем же connection env.

        Timeout list/delete берётся из ``KopiaTimeouts.retention_s``.
        Ошибка list возвращается как типизированный ``KopiaOutcome``; частичный
        отказ удаления виден в ``RetentionReport.failed_ids`` и в
        ``KopiaOutcome.kind = kopia_failed`` (value содержит отчёт). Повторный
        запуск идемпотентен: уже удалённые/оставшиеся снапшоты не удаляются
        повторно, лишние не затрагиваются.
        """
        start = time.monotonic()
        guard = self._guard_config(start)
        if guard is not None:
            return guard
        if not isinstance(service, str) or not service:
            return self._fail(
                start, KopiaOutcomeKind.KOPIA_FAILED, "service is required"
            )
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days < 1
        ):
            return self._fail(
                start,
                KopiaOutcomeKind.KOPIA_FAILED,
                f"retention_days must be a positive integer, got {retention_days!r}",
            )

        retention_s = self.config.timeouts.retention_s
        now_utc = _as_utc(self._clock())
        cutoff = now_utc - timedelta(days=retention_days)

        list_outcome = await self._list_snapshots(
            service, ctx, timeout_s=retention_s
        )
        if not list_outcome.is_ok:
            return KopiaOutcome(
                kind=list_outcome.kind,
                reason=list_outcome.reason,
                stderr_tail=list_outcome.stderr_tail,
                returncode=list_outcome.returncode,
                duration_s=self._duration(start),
            )

        snapshots = list(list_outcome.value or [])
        to_delete, policy_kept = plan_retention(snapshots, cutoff)

        deleted_ids: list[str] = []
        failed_ids: list[str] = []
        first_failure: KopiaOutcome[Any] | None = None

        for index, snap in enumerate(to_delete):
            try:
                outcome = await self._delete_snapshot(
                    snap.snapshot_id, ctx, timeout_s=retention_s
                )
            except Exception as exc:  # noqa: BLE001 — gateway не бросает
                outcome = self._fail(
                    start,
                    KopiaOutcomeKind.KOPIA_FAILED,
                    f"kopia delete runner error: {exc}",
                )
            kind = kind_value(outcome.kind)
            if outcome.is_ok or kind == KopiaOutcomeKind.SNAPSHOT_DELETED.value:
                deleted_ids.append(snap.snapshot_id)
                continue
            failed_ids.append(snap.snapshot_id)
            if first_failure is None:
                first_failure = outcome
            if kind == KopiaOutcomeKind.CANCELLED.value:
                # отмена: оставшиеся кандидаты не запускаем, фиксируем как failed
                failed_ids.extend(
                    candidate.snapshot_id for candidate in to_delete[index + 1 :]
                )
                break

        # deleted/failed/policy-kept — взаимоисключающие категории:
        # failed попал в кандидаты на удаление, но остался в Kopia из-за ошибки.
        report = RetentionReport(
            service=service,
            deleted_ids=tuple(deleted_ids),
            kept_ids=tuple(s.snapshot_id for s in policy_kept),
            cutoff=cutoff,
            failed_ids=tuple(failed_ids),
        )

        if failed_ids and first_failure is not None:
            if deleted_ids:
                failure_kind: KopiaOutcomeKind | str = KopiaOutcomeKind.KOPIA_FAILED
                reason = (
                    f"retention partially failed for {len(failed_ids)} snapshot(s): "
                    f"{first_failure.reason or kind_value(first_failure.kind)}"
                )
            else:
                failure_kind = first_failure.kind
                reason = first_failure.reason or (
                    f"retention failed: {kind_value(first_failure.kind)}"
                )
            return KopiaOutcome(
                kind=failure_kind,
                value=report,
                reason=self._redact(reason),
                stderr_tail=first_failure.stderr_tail,
                returncode=first_failure.returncode,
                duration_s=self._duration(start),
            )

        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=report,
            duration_s=self._duration(start),
        )

    # ── dry-run preview ─────────────────────────────────────────────────

    async def dry_run_snapshot(
        self,
        service: str,
        source_path: Path | None = None,
        *,
        visibility: str | None = None,
        tags: Mapping[str, str] | None = None,
    ) -> KopiaOutcome[dict[str, Any]]:
        """Вернуть актуальную команду create через тот же argv-builder.

        Ничего не запускает; пароли в результат не попадают.
        """
        start = time.monotonic()
        service_name = (
            service if isinstance(service, str) else getattr(service, "name", str(service))
        )
        if source_path is None:
            resolved = self.path_resolver.resolve_source(
                service, visibility=visibility
            )
            if not resolved.is_ok or resolved.value is None:
                return resolved  # type: ignore[return-value]
            source_path = resolved.value
        try:
            argv = self.env_builder.build_argv(
                CREATE,
                source=source_path,
                service=str(service_name),
                tags=tags,
            )
        except ValueError as exc:
            return self._fail(start, KopiaOutcomeKind.KOPIA_FAILED, str(exc))
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value={
                "service_name": str(service_name),
                "command": " ".join(argv),
                "argv": list(argv),
                "dry_run": True,
                "kopia_repository": self.config.repository or "not set",
            },
            duration_s=self._duration(start),
        )


__all__ = [
    "KopiaCliGateway",
    "KopiaGateway",
    "SNAPSHOT_ID_PATTERN",
    "is_valid_snapshot_id",
    "parse_manifest_id",
    "plan_retention",
]
