import asyncio
import os
import re
from collections.abc import Mapping
import aiohttp
from typing import Dict, Optional
import logging
from datetime import datetime, timezone

from app.services.discovery import ServiceManifest

# Настройка логирования
logger = logging.getLogger(__name__)

# Env-placeholder вида ${VAR} / ${VAR:-default} в routing.domain/base_domain
# (как в CaddyManager._replace_env_vars / platform-cli manifest_contract).
_ENV_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}")


def resolve_env_placeholder(
    value: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Безопасно разрешить ``${VAR}``/``${VAR:-default}`` в строке.

    Семантика ``:-`` (shell): непустое значение переменной окружения;
    иначе непустой ``default``; иначе placeholder неразрешён — возвращается
    ``None``, и сырой ``${...}`` вызывающему отдавать нельзя.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    unresolved = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal unresolved
        var_name = match.group(1)
        default = match.group(2)
        current = environ.get(var_name)
        if current:
            return current
        if default:
            return default
        unresolved = True
        return ""

    resolved = _ENV_PLACEHOLDER_RE.sub(_replace, value)
    return None if unresolved else resolved


def _unresolved_placeholder_names(value: str) -> list[str]:
    """Имена переменных placeholder'ов (без сырого ``${...}``) для сообщений."""
    return [match.group(1) for match in _ENV_PLACEHOLDER_RE.finditer(value)]


def _parse_timeout(timeout_str: str) -> float:
    """Парсит строку таймаута вида '10s', '30s' в число секунд."""
    if isinstance(timeout_str, (int, float)):
        return float(timeout_str)
    timeout_str = str(timeout_str).strip().lower()
    if timeout_str.endswith('s'):
        return float(timeout_str[:-1])
    if timeout_str.endswith('m'):
        return float(timeout_str[:-1]) * 60
    return float(timeout_str)


class HealthStatus:
    """Статус здоровья сервиса"""

    def __init__(self, is_healthy: bool, response_time: float = 0, error: Optional[str] = None):
        self.is_healthy = is_healthy
        self.response_time = response_time
        self.error = error
        self.checked_at = datetime.now(timezone.utc)
        self.changed = False  # Флаг изменения статуса

    def __repr__(self):
        return f"<HealthStatus is_healthy={self.is_healthy} response_time={self.response_time}>"


class HealthChecker:
    """Проверка здоровья сервисов"""

    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None
        self.previous_status: Dict[str, bool] = {}  # Предыдущий статус сервисов

    async def _ensure_session(self):
        """Ленивая инициализация сессии."""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()

    async def check(self, service: ServiceManifest) -> HealthStatus:
        """Проверка здоровья сервиса"""
        if not service.health.enabled:
            return HealthStatus(is_healthy=True, error="Health check disabled")

        # Определяем URL для проверки (до создания сессии: неразрешённый
        # env-placeholder в домене — понятная причина без HTTP-попытки)
        url, url_error = self._resolve_health_url(service)
        if not url:
            return HealthStatus(
                is_healthy=False,
                error=url_error or "Could not determine health check URL",
            )

        await self._ensure_session()

        # Выполняем проверку
        timeout_seconds = _parse_timeout(service.health.timeout)
        start_time = datetime.now(timezone.utc)
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds)
            ) as response:
                response_time = (datetime.now(timezone.utc) - start_time).total_seconds()

                if response.status == 200:
                    status = HealthStatus(is_healthy=True, response_time=response_time)
                else:
                    status = HealthStatus(
                        is_healthy=False,
                        response_time=response_time,
                        error=f"HTTP {response.status}"
                    )
        except asyncio.TimeoutError:
            response_time = (datetime.now(timezone.utc) - start_time).total_seconds()
            status = HealthStatus(
                is_healthy=False,
                response_time=response_time,
                error="Timeout"
            )
        except Exception as e:
            response_time = (datetime.now(timezone.utc) - start_time).total_seconds()
            status = HealthStatus(
                is_healthy=False,
                response_time=response_time,
                error=str(e)
            )

        # Проверяем изменение статуса
        previous_healthy = self.previous_status.get(service.name, True)
        status.changed = (previous_healthy != status.is_healthy)
        self.previous_status[service.name] = status.is_healthy

        return status
    
    async def _get_health_url(self, service: ServiceManifest) -> Optional[str]:
        """Получение URL для проверки здоровья (None — URL не выводится)."""
        url, _error = self._resolve_health_url(service)
        return url

    def _resolve_health_url(
        self, service: ServiceManifest
    ) -> tuple[Optional[str], Optional[str]]:
        """URL health-эндпоинта по маршрутам сервиса; ``(url, error)``.

        ``route.domain``/``route.base_domain`` проходят безопасный
        env-резолвер ``${VAR}``/``${VAR:-default}`` (как CaddyManager):
        неразрешённый placeholder не попадает в URL, а даёт причину
        ошибки без сырого ``${...}``.
        """
        unresolved_error: Optional[str] = None
        for route in service.routing or []:
            if route.type == "domain" and route.domain:
                host = resolve_env_placeholder(route.domain)
                if host:
                    return f"https://{host}{service.health.endpoint}", None
                unresolved_error = self._unresolved_env_error(service, route.domain)
            elif route.type == "subfolder" and route.base_domain and route.path:
                host = resolve_env_placeholder(route.base_domain)
                if host:
                    return f"https://{host}{route.path}{service.health.endpoint}", None
                unresolved_error = self._unresolved_env_error(
                    service, route.base_domain
                )
            elif route.type == "port" and route.port:
                return (
                    f"http://localhost:{route.port}{service.health.endpoint}",
                    None,
                )
        return None, unresolved_error

    @staticmethod
    def _unresolved_env_error(service: ServiceManifest, raw_value: str) -> str:
        """Понятная причина неразрешённого placeholder'а (без ``${...}``)."""
        names = ", ".join(sorted(set(_unresolved_placeholder_names(raw_value))))
        detail = f" (variables: {names})" if names else ""
        return (
            f"Unresolved env placeholder in health-check domain "
            f"for service {service.name}{detail}"
        )
    
    async def close(self):
        """Закрытие сессии"""
        if self.session is not None:
            await self.session.close()