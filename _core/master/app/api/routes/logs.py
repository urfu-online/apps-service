"""HTTP API логов сервисов (T1.4, TailSpec — T2.5).

Роуты вызывают прикладной фасад ``app.state.log_operations`` (``LogOperations``)
и не обращаются к менеджеру логов/discovery напрямую.
Экспорт — привилегированная операция: проверяет ``require_mutation`` (в
``read_only`` → 403) и пишет ``AuditEvent(logs.export)`` с ``Principal``.
Query-параметр ``tail`` парсится в ``TailSpec``: отсутствие/``"all"`` → ``All``,
целое ``n >= 1`` → ``Lines(n)``, ``0``/отрицательное/не число → 400.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException, Request
from typing import List, Optional
from pydantic import BaseModel

from app.core.access import AccessDenied, Principal, get_active_guard
from app.core.security import get_current_user
from app.services.tail_spec import TailSpec, parse_tail_spec

logger = logging.getLogger(__name__)
router = APIRouter()


class LogEntryResponse(BaseModel):
    timestamp: str
    level: str
    message: str


class LogSearchRequest(BaseModel):
    query: str
    limit: int = 50
    case_sensitive: bool = False
    full_scan: bool = False


def _get_log_operations():
    """Фасад логов из app.state (без прямого доступа к менеджеру)."""
    from app.main import app

    operations = getattr(app.state, "log_operations", None)
    if operations is None:
        raise HTTPException(status_code=503, detail="Log operations unavailable")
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
    return Principal(
        user_id=str(getattr(current_user, "username", "api")),
        username=str(getattr(current_user, "username", "api")),
        auth_provider="api",
    )


def _raise_for_error(error) -> None:
    """Смапить typed-ошибку фасада в HTTP-код."""
    if error is None:
        return
    if error.kind == "service_not_found":
        raise HTTPException(status_code=404, detail=error.reason or "Service not found")
    if error.kind == "invalid_value":
        raise HTTPException(status_code=400, detail=error.reason or "Invalid value")
    if error.kind == "unavailable":
        raise HTTPException(status_code=503, detail=error.reason or "Unavailable")
    raise HTTPException(status_code=500, detail=error.reason or "Log operation failed")


@router.get("/service/{service_name}", response_model=List[str])
async def get_service_logs(
    service_name: str,
    request: Request,
    tail: Optional[str] = None,
    since: Optional[str] = None,
    current_user = Depends(get_current_user),
):
    """Получение логов сервиса через прикладной фасад LogOperations.

    ``tail``: отсутствует или ``"all"`` → все строки (``TailSpec.All``);
    целое ``n >= 1`` → последние ``n`` строк (``TailSpec.Lines(n)``);
    ``0``/отрицательное/не число → ``400``.
    """
    try:
        tail_spec = parse_tail_spec(tail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    operations = _get_log_operations()
    principal = _resolve_principal(request, current_user)
    result = await operations.get_logs(
        service_name,
        tail=tail_spec,
        since=since,
        principal=principal,
    )
    if not result.is_ok:
        _raise_for_error(result.error)
    return result.ok or []


@router.post("/service/{service_name}/search", response_model=List[str])
async def search_service_logs(
    service_name: str,
    request: LogSearchRequest,
    http_request: Request,
    current_user = Depends(get_current_user),
):
    """Поиск по логам сервиса через прикладной фасад LogOperations."""
    operations = _get_log_operations()
    principal = _resolve_principal(http_request, current_user)
    result = await operations.search_logs(
        service_name,
        query=request.query,
        limit=request.limit,
        case_sensitive=request.case_sensitive,
        full_scan=request.full_scan,
        principal=principal,
    )
    if not result.is_ok:
        _raise_for_error(result.error)
    return result.ok or []


@router.get("/service/{service_name}/stats")
async def get_log_stats(
    service_name: str,
    request: Request,
    full_scan: bool = False,
    current_user = Depends(get_current_user),
):
    """Получение статистики по логам сервиса через LogOperations."""
    operations = _get_log_operations()
    principal = _resolve_principal(request, current_user)
    result = await operations.get_log_stats(
        service_name,
        full_scan=full_scan,
        principal=principal,
    )
    if not result.is_ok:
        _raise_for_error(result.error)
    return result.ok or {}


@router.get("/service/{service_name}/export")
async def export_service_logs(
    service_name: str,
    request: Request,
    current_user = Depends(get_current_user),
):
    """Экспорт логов сервиса в файл через LogOperations (аудит logs.export).

    ⚠️ Файл сохраняется в volume-mounted директорию,
    чтобы не удалиться при рестарте контейнера.
    """
    from fastapi.responses import FileResponse

    operations = _get_log_operations()
    principal = _resolve_principal(request, current_user)
    # Экспорт — мутация/привилегированная операция: в read_only → 403 до фасада.
    try:
        get_active_guard().require_mutation(principal)
    except AccessDenied as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc.detail)) from exc

    result = await operations.export_logs(
        service_name,
        tail=TailSpec.All,
        principal=principal,
    )
    if not result.is_ok or result.ok is None:
        error = result.error
        if error is not None and error.kind == "invalid_value":
            raise HTTPException(status_code=400, detail=error.reason or "Invalid value")
        if error is not None and error.kind == "service_not_found":
            raise HTTPException(status_code=404, detail=error.reason or "Service not found")
        logger.error(
            "Export failed for %s: %s",
            service_name,
            error.kind if error is not None else "unknown",
        )
        raise HTTPException(status_code=500, detail="Failed to export logs")

    export_path = result.ok
    return FileResponse(
        path=export_path,
        filename=export_path.name,
        media_type='text/plain',
    )
