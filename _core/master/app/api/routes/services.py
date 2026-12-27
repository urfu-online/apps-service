"""HTTP API сервисов (ADR-004 §2/§6, T4.2).

Роуты вызывают прикладной фасад ``app.state.service_operations``
(``ServiceOperations``) и не обращаются к адаптерам/каталогу напрямую.
Мутации (deploy/stop/restart) требуют ``Principal``, проходят
``require_mutation`` (в ``read_only`` → 403) и пишут
``AuditEvent(action=service.mutation)`` через фасад.
"""
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from typing import List, Optional
from pydantic import BaseModel, field_validator

from app.core.access import AccessDenied, Principal, get_active_guard
from app.core.security import get_current_user
from app.core.validators import (
    SERVICE_NAME_HINT,
    validate_service_name_field,
    raise_400,
)

router = APIRouter()

# TODO(arch): добавить endpoint `GET /api/services/{service_name}/urls`.
# Цель: единый источник правды по URL сервисов (вместо чтения compose/Caddyfile эвристиками в CLI).


class ServiceResponse(BaseModel):
    name: str
    display_name: Optional[str]
    version: str
    status: str
    visibility: str
    type: str


class DeployRequest(BaseModel):
    build: bool = True
    pull: bool = False


# Валидатор для ``service_name``-параметра в path (Шаг 15)
ServiceNamePath = Path(
    ...,
    min_length=1,
    max_length=128,
    pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
    description=f"Имя сервиса. {SERVICE_NAME_HINT}",
)

# Типизированный маппинг OperationError.kind фасада сервисов → HTTP.
ERROR_HTTP_STATUS: dict[str, int] = {
    "service_not_found": 404,
    "invalid_value": 400,
    "denied": 403,
    "unavailable": 503,
    "failed": 500,
}


def _get_service_operations():
    """Фасад сервисов из app.state (без прямого доступа к менеджерам)."""
    from app.application.service_operations import get_service_operations

    operations = get_service_operations()
    if operations is None:
        raise HTTPException(status_code=503, detail="Service operations unavailable")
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


def _raise_for_error(error) -> None:
    """Смапить typed-ошибку фасада в HTTP-код."""
    if error is None:
        return
    kind = getattr(error, "kind", "failed")
    detail = getattr(error, "reason", None) or str(kind)
    raise HTTPException(
        status_code=ERROR_HTTP_STATUS.get(str(kind), 500),
        detail=detail,
    )


@router.get("/", response_model=List[ServiceResponse])
async def list_services(
    visibility: Optional[str] = None,
    status: Optional[str] = None,
    current_user = Depends(get_current_user)
):
    """Список всех сервисов"""
    operations = _get_service_operations()
    services = list(operations.list_services())

    if visibility and visibility not in ("public", "internal", "core"):
        raise_400(f"Invalid visibility '{visibility}'. Allowed: public, internal, core.")

    if visibility:
        services = [s for s in services if s.visibility == visibility]
    if status:
        services = [s for s in services if s.status == status]

    return [ServiceResponse(
        name=s.name,
        display_name=s.display_name,
        version=s.version,
        status=s.status,
        visibility=s.visibility,
        type=s.type
    ) for s in services]


@router.get("/{service_name}")
async def get_service(
    service_name: str = ServiceNamePath,
    current_user = Depends(get_current_user)
):
    """Детали сервиса"""
    try:
        service_name = validate_service_name_field(service_name)
    except ValueError as exc:
        raise_400(str(exc))

    operations = _get_service_operations()
    service = operations.get_service(service_name)
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")

    # Добавляем runtime информацию через фасад (без прямого доступа к адаптеру).
    stats_result = await operations.get_stats(service_name)
    if not stats_result.is_ok:
        _raise_for_error(stats_result.error)
    stats = stats_result.ok or {}

    manifest = (
        service.model_dump()
        if hasattr(service, "model_dump")
        else getattr(service, "__dict__", {})
    )
    return {
        "manifest": manifest,
        "stats": stats
    }


@router.post("/{service_name}/deploy")
async def deploy_service(
    http_request: Request,
    service_name: str = ServiceNamePath,
    request: DeployRequest = ...,
    current_user = Depends(get_current_user)
):
    """Деплой/редеплой сервиса. Возвращает 207 при partial success (Шаг 16)."""
    from fastapi.responses import JSONResponse

    try:
        service_name = validate_service_name_field(service_name)
    except ValueError as exc:
        raise_400(str(exc))

    operations = _get_service_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.deploy(
        service_name,
        principal=principal,
        build=request.build,
        pull=request.pull,
    )
    if not result.is_ok:
        _raise_for_error(result.error)

    payload = result.ok or {}

    # Шаг 13/16: метрики выполняются только при успешном (или частично
    # успешном) деплое. Регенерация Caddy уже выполнена фасадом.
    deploy_ok = bool(payload.get("success")) or bool(payload.get("partial_success"))
    if deploy_ok:
        from app.main import incr_metric
        incr_metric("deploy_total")

    # Шаг 16: 207 Multi-Status при частичном успехе
    if payload.get("partial_success"):
        return JSONResponse(
            status_code=207,
            content=payload,
        )
    return payload


@router.post("/{service_name}/stop")
async def stop_service(
    http_request: Request,
    service_name: str = ServiceNamePath,
    current_user = Depends(get_current_user)
):
    """Остановка сервиса"""
    try:
        service_name = validate_service_name_field(service_name)
    except ValueError as exc:
        raise_400(str(exc))

    operations = _get_service_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.stop(service_name, principal=principal)
    if not result.is_ok:
        _raise_for_error(result.error)
    return result.ok or {}


@router.post("/{service_name}/restart")
async def restart_service(
    http_request: Request,
    service_name: str = ServiceNamePath,
    current_user = Depends(get_current_user)
):
    """Перезапуск сервиса"""
    try:
        service_name = validate_service_name_field(service_name)
    except ValueError as exc:
        raise_400(str(exc))

    operations = _get_service_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    result = await operations.restart(service_name, principal=principal)
    if not result.is_ok:
        _raise_for_error(result.error)
    return result.ok or {}
