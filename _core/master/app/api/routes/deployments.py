from fastapi import APIRouter, Depends, HTTPException, Request
from typing import List, Optional
from pydantic import BaseModel
from datetime import datetime, timezone
import asyncio
import logging

from app.core.access import AccessDenied, Principal, get_active_guard
from app.core.security import get_current_user
from app.core.database import get_db
from app.models.deployment import Deployment, DeploymentLog

router = APIRouter()

logger = logging.getLogger(__name__)


def _get_service_operations():
    """Фасад сервисов из app.state (без прямого доступа к адаптерам/каталогу)."""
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
    """Проверить право на мутацию (в read_only → 403 до фоновой задачи)."""
    try:
        get_active_guard().require_mutation(principal)
    except AccessDenied as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc.detail)) from exc

# Хранилище фоновых задач — предотвращает GC
_background_tasks: list[asyncio.Task] = []


def _create_tracked_task(coro):
    """Создать asyncio.Task и сохранить ссылку для предотвращения GC."""
    task = asyncio.create_task(coro)
    _background_tasks.append(task)
    task.add_done_callback(lambda t: _background_tasks.remove(t) if t in _background_tasks else None)
    return task


class DeploymentResponse(BaseModel):
    id: int
    service_id: int
    version: str
    status: str
    started_at: datetime
    finished_at: Optional[datetime]
    success: bool
    rollback_available: bool


class DeploymentLogResponse(BaseModel):
    id: int
    deployment_id: int
    level: str
    message: str
    timestamp: datetime


class DeployRequest(BaseModel):
    version: str
    build: bool = True
    pull: bool = False


@router.get("/service/{service_id}", response_model=List[DeploymentResponse])
async def list_deployments(
    service_id: int,
    skip: int = 0,
    limit: int = 100,
    current_user = Depends(get_current_user),
    db = Depends(get_db)
):
    """Список деплоев для сервиса"""
    deployments = db.query(Deployment).filter(
        Deployment.service_id == service_id
    ).order_by(Deployment.started_at.desc()).offset(skip).limit(limit).all()
    
    return deployments


@router.get("/{deployment_id}", response_model=DeploymentResponse)
async def get_deployment(
    deployment_id: int,
    current_user = Depends(get_current_user),
    db = Depends(get_db)
):
    """Получение информации о деплое"""
    deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
    if not deployment:
        raise HTTPException(status_code=404, detail="Deployment not found")
    
    return deployment


@router.get("/{deployment_id}/logs", response_model=List[DeploymentLogResponse])
async def get_deployment_logs(
    deployment_id: int,
    level: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    current_user = Depends(get_current_user),
    db = Depends(get_db)
):
    """Получение логов деплоя"""
    query = db.query(DeploymentLog).filter(DeploymentLog.deployment_id == deployment_id)
    
    if level:
        query = query.filter(DeploymentLog.level == level)
    
    logs = query.order_by(DeploymentLog.timestamp).offset(skip).limit(limit).all()
    return logs


@router.post("/service/{service_id}/deploy", response_model=DeploymentResponse)
async def start_deployment(
    http_request: Request,
    service_id: int,
    request: DeployRequest,
    current_user = Depends(get_current_user),
    db = Depends(get_db)
):
    """Запуск нового деплоя через фасад сервисных операций."""
    operations = _get_service_operations()
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    # Проверяем существование сервиса через прикладной фасад
    service_manifest = operations.get_service_by_id(service_id)
    if not service_manifest:
        raise HTTPException(status_code=404, detail="Service not found")

    # Создаем запись о деплое
    deployment = Deployment(
        service_id=service_id,
        version=request.version,
        status="pending"
    )
    db.add(deployment)
    db.commit()
    db.refresh(deployment)

    # Запускаем деплой в фоне (principal передаётся для аудита/проверки мутации)
    _create_tracked_task(
        _execute_deployment(deployment.id, service_manifest, request, principal)
    )

    return deployment


@router.post("/{deployment_id}/rollback", response_model=DeploymentResponse)
async def rollback_deployment(
    http_request: Request,
    deployment_id: int,
    current_user = Depends(get_current_user),
    db = Depends(get_db)
):
    """Откат деплоя"""
    principal = _resolve_principal(http_request, current_user)
    _require_mutation(principal)

    deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
    if not deployment:
        raise HTTPException(status_code=404, detail="Deployment not found")

    if not deployment.rollback_available:
        raise HTTPException(status_code=400, detail="Rollback not available for this deployment")

    # Помечаем деплой как откатываемый
    deployment.status = "rolling_back"
    db.commit()

    # Запускаем откат в фоне
    _create_tracked_task(
        _execute_rollback(deployment.id, principal)
    )

    return deployment


async def _execute_deployment(
    deployment_id: int,
    service,
    request: DeployRequest,
    principal: Principal | None = None,
):
    """Выполнение деплоя в фоне через ServiceOperations."""
    from app.main import app
    db = next(get_db())

    try:
        # Обновляем статус
        deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
        if not deployment:
            logger.error(f"Deployment {deployment_id} not found")
            return

        deployment.status = "in_progress"
        db.commit()

        # Выполняем деплой через прикладной фасад (Principal + audit)
        operations = _get_service_operations()
        result = await operations.deploy(
            service.name,
            principal=principal,
            build=request.build,
            pull=request.pull,
        )
        payload = result.ok if result.is_ok else None
        if payload is None:
            reason = (
                result.error.reason
                if result.error is not None and result.error.reason
                else "Service deploy failed"
            )
            payload = {"success": False, "message": reason, "logs": []}

        success = bool(payload.get("success", False))

        # Обновляем статус
        deployment.status = "completed" if success else "failed"
        deployment.success = success
        deployment.finished_at = datetime.now(timezone.utc)
        deployment.rollback_available = success

        # Сохраняем логи
        logs = payload.get("logs", "")
        if logs:
            for log_line in logs:
                if log_line.strip():  # Пропускаем пустые строки
                    log_entry = DeploymentLog(
                        deployment_id=deployment.id,
                        level="info",
                        message=log_line
                    )
                    db.add(log_entry)

        db.commit()

        # Отправляем уведомление
        await app.state.notifier.send_deployment_notification(
            service.name,
            request.version,
            "success" if success else "failed",
            "\n".join(logs[-10:]) if logs else None  # Последние 10 строк логов
        )

    except Exception as e:
        # Обновляем статус при ошибке
        deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
        if deployment:
            deployment.status = "failed"
            deployment.success = False
            deployment.finished_at = datetime.now(timezone.utc)

            # Сохраняем ошибку в логах
            log_entry = DeploymentLog(
                deployment_id=deployment.id,
                level="error",
                message=str(e)
            )
            db.add(log_entry)
            db.commit()

            # Отправляем уведомление об ошибке
            await app.state.notifier.send_deployment_notification(
                service.name,
                request.version,
                "failed",
                str(e)
            )
    finally:
        db.close()


async def _execute_rollback(deployment_id: int, principal: Principal | None = None):
    """Выполнение отката в фоне через ServiceOperations."""
    from app.main import app
    db = next(get_db())

    try:
        # Получаем деплой
        deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
        if not deployment:
            logger.error(f"Deployment {deployment_id} not found for rollback")
            return

        # Получаем сервис через прикладной фасад
        operations = _get_service_operations()
        service_manifest = operations.get_service_by_id(deployment.service_id)
        if not service_manifest:
            logger.error(f"Service {deployment.service_id} not found for rollback")
            deployment.status = "rollback_failed"
            deployment.finished_at = datetime.now(timezone.utc)
            db.commit()
            return

        # Обновляем статус
        deployment.status = "rolling_back"
        db.commit()

        # Здесь должна быть логика отката
        # В упрощенной реализации просто перезапускаем предыдущую версию
        # через фасад (require_mutation + audit service.mutation).
        result = await operations.restart(
            service_manifest.name,
            principal=principal,
        )
        payload = result.ok if result.is_ok else None
        success = bool(payload.get("success", False)) if payload else False

        # Обновляем статус
        deployment.status = "rollback_completed" if success else "rollback_failed"
        deployment.finished_at = datetime.now(timezone.utc)
        db.commit()

        # Отправляем уведомление
        await app.state.notifier.send(
            f"🔄 Rollback {'completed' if success else 'failed'} for {service_manifest.name}"
        )

    except Exception as e:
        # Обновляем статус при ошибке
        deployment = db.query(Deployment).filter(Deployment.id == deployment_id).first()
        if deployment:
            deployment.status = "rollback_failed"
            deployment.finished_at = datetime.now(timezone.utc)

            # Сохраняем ошибку в логах
            log_entry = DeploymentLog(
                deployment_id=deployment.id,
                level="error",
                message=str(e)
            )
            db.add(log_entry)
            db.commit()

            # Отправляем уведомление об ошибке
            await app.state.notifier.send(
                f"❌ Rollback failed: {e}"
            )
    finally:
        db.close()