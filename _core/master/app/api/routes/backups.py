"""HTTP API бэкапов Kopia (T1.5/T2.4, ADR-004/ADR-006).

Роуты вызывают финальный прикладной фасад ``app.state.backup_operations``
(``BackupOperations``) и не обращаются к менеджеру бэкапов или каталогу
напрямую. Restore/delete работают только по
``snapshot_id``: сервер загружает authoritative ``BackupRecord``; путь
restore ``{svc}`` сверяется с записью (несовпадение → 409
``snapshot_service_mismatch``). Типизированные ошибки фасада
(``OperationError.kind``, унаследованный от ``KopiaOutcome.kind``) мапятся в
HTTP-коды таблицей ``ERROR_HTTP_STATUS`` (спека §4.4): 400 invalid/disabled/
source/path_traversal, 404 not found, 409 conflict/in_progress/deleted/mismatch,
502 kopia_failed, 503 not_configured/unavailable, 504 timeout. Мутации проходят
``require_mutation`` и пишут аудит через фасад.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.core.access import AccessDenied, Principal, get_active_guard
from app.core.security import get_current_user
from app.core.validators import validate_snapshot_id_field

router = APIRouter()


# Pydantic модели для запросов
class BackupRequest(BaseModel):
    """Запрос на создание бэкапа."""

    dry_run: bool = False
    reason: str = "manual"


class RestoreRequest(BaseModel):
    """Запрос на восстановление снапшота (только ID + параметры операции)."""

    target: Optional[str] = None
    force: bool = False


def validate_snapshot_id(snapshot_id: str) -> str:
    """Валидация snapshot_id (формат: k[alphanumeric])."""
    return validate_snapshot_id_field(snapshot_id)


class BackupSnapshotResponse(BaseModel):
    """Ответ со списком снапшотов."""

    snapshot_id: str
    service_name: str
    status: str
    created_at: datetime
    size_bytes: Optional[int]
    retention_days: int


class BackupOperationResponse(BaseModel):
    """Ответ на операцию бэкапа/восстановления."""

    success: bool
    message: str
    snapshot_id: Optional[str] = None
    dry_run: Optional[bool] = None
    target: Optional[str] = None


def _get_backup_operations():
    """Фасад бэкапов из app.state (без прямого доступа к менеджеру)."""
    from app.main import app

    operations = getattr(app.state, "backup_operations", None)
    if operations is None:
        raise HTTPException(status_code=503, detail="Backup operations unavailable")
    return operations


def _resolve_principal(request: Request, current_user) -> Principal:
    """Principal из middleware или из ответа get_current_user (без секретов)."""
    state_principal = getattr(getattr(request, "state", None), "principal", None)
    if isinstance(state_principal, Principal):
        return state_principal
    if isinstance(current_user, Principal):
        return current_user
    if isinstance(current_user, dict):
        try:
            return Principal.from_user_dict(current_user, auth_provider="api")
        except ValueError:
            pass
    username = str(getattr(current_user, "username", "api"))
    return Principal(user_id=username, username=username, auth_provider="api")


def _require_mutation(principal: Principal) -> None:
    """Проверить право на мутацию (в read_only → 403 до фасада)."""
    try:
        get_active_guard().require_mutation(principal)
    except AccessDenied as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc.detail)) from exc


# Типизированный маппинг OperationError.kind/KopiaOutcome.kind → HTTP (§4.4).
ERROR_HTTP_STATUS: dict[str, int] = {
    "service_not_found": 404,
    "snapshot_not_found": 404,
    "invalid_value": 400,
    "path_traversal": 400,
    "backup_disabled": 400,
    "source_not_found": 400,
    "source_empty": 400,
    "snapshot_deleted": 409,
    "snapshot_service_mismatch": 409,
    "operation_in_progress": 409,
    "cancelled": 409,
    "not_configured": 503,
    "kopia_unavailable": 503,
    "timeout": 504,
    "kopia_failed": 502,
    "failed": 500,
}


def _raise_for_error(error) -> None:
    """Смапить typed-ошибку фасада в HTTP-код (ADR-004/ADR-006, §4.4)."""
    if error is None:
        return
    kind = getattr(error, "kind", "failed")
    detail = getattr(error, "reason", None) or str(kind)
    raise HTTPException(
        status_code=ERROR_HTTP_STATUS.get(str(kind), 500),
        detail=detail,
    )


@router.post("/{svc}/backup", response_model=BackupOperationResponse)
async def create_backup(
    svc: str,
    http_request: Request,
    request: Optional[BackupRequest] = None,
    current_user=Depends(get_current_user),
):
    """Запуск бэкапа через ``BackupOperations`` (сервис проверяется сервером)."""
    payload = request or BackupRequest()
    operations = _get_backup_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.create(
        svc,
        principal=principal,
        dry_run=payload.dry_run,
    )
    if not result.is_ok:
        _raise_for_error(result.error)

    record = result.ok
    snapshot_id = getattr(record, "snapshot_id", None)
    if payload.dry_run:
        message = f"Dry-run backup for service '{svc}'"
    else:
        from app.main import incr_metric

        incr_metric("backup_total")
        message = f"Backup created for service '{svc}'"
    return BackupOperationResponse(
        success=True,
        message=message,
        snapshot_id=snapshot_id,
        dry_run=payload.dry_run if payload.dry_run else None,
    )


@router.get("/{svc}", response_model=List[BackupSnapshotResponse])
async def list_backups(
    svc: str,
    http_request: Request,
    current_user=Depends(get_current_user),
):
    """Список активных ``BackupRecord`` сервиса (``deleted`` отфильтрованы)."""
    operations = _get_backup_operations()
    principal = _resolve_principal(http_request, current_user)

    result = await operations.list(svc, principal)
    if not result.is_ok:
        _raise_for_error(result.error)
    records = result.ok or []
    return [
        BackupSnapshotResponse(
            snapshot_id=record.snapshot_id,
            service_name=record.service_name,
            status=record.status,
            created_at=record.created_at,
            size_bytes=getattr(record, "size_bytes", None),
            retention_days=getattr(record, "retention_days", 7) or 7,
        )
        for record in records
    ]


@router.post("/{svc}/restore/{snapshot_id}", response_model=BackupOperationResponse)
async def restore_backup(
    svc: str,
    snapshot_id: str,
    http_request: Request,
    request: Optional[RestoreRequest] = None,
    current_user=Depends(get_current_user),
):
    """Восстановление по ``snapshot_id``; ``{svc}`` сверяется с записью (409)."""
    try:
        snapshot_id = validate_snapshot_id(snapshot_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    payload = request or RestoreRequest()
    operations = _get_backup_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.restore(
        snapshot_id,
        target=payload.target,
        force=payload.force,
        principal=principal,
        service_name=svc,
    )
    if not result.is_ok:
        _raise_for_error(result.error)

    from app.main import incr_metric

    incr_metric("restore_total")
    restore_result = result.ok
    restored_target = getattr(restore_result, "target", None)
    return BackupOperationResponse(
        success=True,
        message=f"Restore completed for service '{svc}'",
        snapshot_id=snapshot_id,
        target=restored_target,
    )


@router.delete("/snapshot/{snapshot_id}", response_model=BackupOperationResponse)
async def delete_snapshot(
    snapshot_id: str,
    http_request: Request,
    current_user=Depends(get_current_user),
):
    """Удаление снапшота по ``snapshot_id`` (soft-delete authoritative записи)."""
    try:
        snapshot_id = validate_snapshot_id(snapshot_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    operations = _get_backup_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.delete(snapshot_id, principal)
    if not result.is_ok:
        _raise_for_error(result.error)
    return BackupOperationResponse(
        success=True,
        message=f"Snapshot {snapshot_id} deleted",
        snapshot_id=snapshot_id,
    )
