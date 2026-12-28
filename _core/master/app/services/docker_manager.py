import asyncio
import logging
from typing import Any, Dict, Optional


from app.services.discovery import ServiceManifest
from app.services.notifier import TelegramNotifier
from app.services.tail_spec import TailSpec
from app.utils.docker_client import docker_client

# Настройка логирования
logger = logging.getLogger(__name__)


class DockerManager:
    """Управление Docker контейнерами и compose проектами.

    Чтение логов принимает типизированный ``TailSpec`` (ADR-006 §9):
    ``TailSpec.All`` транслируется в Docker SDK ``tail="all"``,
    ``TailSpec.Lines(n)`` — в ``n``; ``tail=0`` не передаётся никогда.
    """

    def __init__(self, notifier: TelegramNotifier):
        self.notifier = notifier
    
    async def deploy_service(
        self,
        service: ServiceManifest,
        build: bool = True,
        pull: bool = False,
        dry_run: bool = False
    ) -> Dict[str, Any]:
        """Деплой сервиса

        Args:
            dry_run: Если True, команды не выполняются — только логируются.
                     Уведомления не отправляются.
        """
        result = {
            "success": False,
            "message": "",
            "logs": []
        }

        if dry_run:
            return await self._deploy_compose_dry_run(service, build, pull)

        try:
            if service.type == "docker-compose":
                result = await self._deploy_compose(service, build, pull)
            elif service.type == "docker":
                result = await self._deploy_single(service, build, pull)
            elif service.type == "static":
                result = await self._deploy_static(service)

            if result["success"]:
                await self.notifier.send(
                    f"✅ Service {service.name} deployed successfully\n"
                    f"Version: {service.version}"
                )
            else:
                await self.notifier.send(
                    f"❌ Service {service.name} deployment failed\n"
                    f"Error: {result['message']}"
                )

        except Exception as e:
            result["success"] = False
            result["message"] = str(e)
            await self.notifier.send(
                f"❌ Service {service.name} deployment error\n"
                f"Error: {e}"
            )

        return result

    async def _deploy_compose_dry_run(
        self,
        service: ServiceManifest,
        build: bool,
        pull: bool
    ) -> Dict[str, Any]:
        """Dry-run деплоя — логирует команды без выполнения."""
        compose_file = service.path / "docker-compose.yml"
        logs = []

        if not compose_file.exists():
            return {
                "success": False,
                "message": f"dry-run: docker-compose.yml not found at {compose_file}",
                "logs": []
            }

        cmd = ["docker", "compose", "-f", str(compose_file)]
        env_file = service.path / ".env"
        if env_file.exists():
            cmd.extend(["--env-file", str(env_file)])

        logs.append(f"[DRY-RUN] Would deploy service: {service.name}")
        logs.append(f"[DRY-RUN] Type: {service.type}")
        logs.append(f"[DRY-RUN] Compose file: {compose_file}")

        if pull:
            logs.append(f"[DRY-RUN] {' '.join(cmd + ['pull'])}")
        if build:
            logs.append(f"[DRY-RUN] {' '.join(cmd + ['build', '--no-cache'])}")
        logs.append(f"[DRY-RUN] {' '.join(cmd + ['up', '-d', '--remove-orphans'])}")

        logger.info(f"DRY-RUN deploy {service.name}:\n" + "\n".join(logs))

        return {
            "success": True,
            "message": f"dry-run: would execute docker compose up -d{' --build' if build else ''}",
            "logs": logs,
        }
    
    async def _deploy_compose(
        self,
        service: ServiceManifest,
        build: bool,
        pull: bool
    ) -> Dict[str, Any]:
        """Деплой docker-compose проекта с детекцией partial failures (Шаг 16)."""
        compose_file = service.path / "docker-compose.yml"

        if not compose_file.exists():
            return {
                "success": False,
                "message": "docker-compose.yml not found",
                "logs": []
            }

        cmd = ["docker", "compose", "-f", str(compose_file)]

        # Добавляем env файл если есть
        env_file = service.path / ".env"
        if env_file.exists():
            cmd.extend(["--env-file", str(env_file)])

        # Pull если нужно
        if pull:
            await self._run_command(
                cmd + ["pull"]
            )

        # Build если нужно
        if build:
            await self._run_command(
                cmd + ["build", "--no-cache"]
            )

        # Up
        up_result = await self._run_command(
            cmd + ["up", "-d", "--remove-orphans"]
        )

        if up_result["returncode"] != 0:
            return {
                "success": False,
                "message": up_result["stderr"],
                "logs": up_result["stdout"].split("\n"),
                "partial_success": False,
                "failed_containers": [],
            }

        # Шаг 16: проверяем состояние контейнеров после up.
        # docker compose up возвращает 0 даже если часть контейнеров
        # упала сразу после старта — нужна явная проверка ``ps``.
        ps_result = await self._run_command(
            cmd + ["ps", "--format", "{{.Service}}={{.State}}"]
        )

        failed_containers: list[str] = []
        all_containers: list[str] = []
        if ps_result["returncode"] == 0 and ps_result["stdout"].strip():
            for line in ps_result["stdout"].splitlines():
                line = line.strip()
                if not line or "=" not in line:
                    continue
                name, state = line.split("=", 1)
                all_containers.append(name)
                # "running" — успех, остальное (exited, dead, restarting) — провал
                if state.strip().lower() != "running":
                    failed_containers.append(name)

        partial_success = bool(failed_containers)
        return {
            "success": not partial_success,
            "partial_success": partial_success,
            "failed_containers": failed_containers,
            "total_containers": len(all_containers),
            "message": (
                f"Partial failure: {len(failed_containers)} of "
                f"{len(all_containers)} containers failed to start"
                if partial_success
                else "OK"
            ),
            "logs": up_result["stdout"].split("\n"),
        }
    
    async def stop_service(self, service: ServiceManifest) -> Dict[str, Any]:
        """Остановка сервиса"""
        if service.type == "docker-compose":
            compose_file = service.path / "docker-compose.yml"
            result = await self._run_command([
                "docker", "compose", "-f", str(compose_file), 
                "down"
            ])
        else:
            # Остановка по label
            with docker_client() as client:
                containers = client.containers.list(filters={"label": f"platform.service={service.name}"})
                for container in containers:
                    container.stop()
            result = {"returncode": 0, "stdout": "OK", "stderr": ""}
        
        return {
            "success": result["returncode"] == 0,
            "message": result["stderr"] if result["returncode"] != 0 else "OK"
        }
    
    async def restart_service(self, service: ServiceManifest) -> Dict[str, Any]:
        """Перезапуск сервиса"""
        if service.type == "docker-compose":
            compose_file = service.path / "docker-compose.yml"
            result = await self._run_command([
                "docker", "compose", "-f", str(compose_file), 
                "restart"
            ])
        else:
            with docker_client() as client:
                containers = client.containers.list(filters={"label": f"platform.service={service.name}"})
                for container in containers:
                    container.restart()
            result = {"returncode": 0, "stdout": "OK", "stderr": ""}
        
        return {
            "success": result["returncode"] == 0,
            "message": result["stderr"] if result["returncode"] != 0 else "OK"
        }
    
    def get_logs(
        self,
        service: ServiceManifest,
        tail: TailSpec,
        since: Optional[str] = None,
    ) -> str:
        """Получить логи контейнеров сервиса (синхронный метод для ``asyncio.to_thread``).

        Parameters
        ----------
        service:
            Манифест сервиса (контейнеры ищутся по label ``platform.service``).
        tail:
            ``TailSpec.All`` → Docker SDK ``tail="all"``; ``TailSpec.Lines(n)`` →
            ``tail=n`` (``n >= 1``). ``tail=0`` не передаётся никогда.
        since:
            Необязательное время начала выборки (ISO 8601) для Docker SDK.

        ⚠️ КРИТИЧНО: Docker SDK синхронный. Этот метод должен вызываться через
        ``await asyncio.to_thread()``, чтобы не блокировать event loop.
        """
        if not isinstance(tail, TailSpec):
            raise TypeError("tail must be a TailSpec (TailSpec.All or TailSpec.Lines(n))")

        docker_tail = tail.docker_tail()
        logs = []

        with docker_client() as client:
            containers = client.containers.list(all=True, filters={"label": f"platform.service={service.name}"})

            for container in containers:
                container_logs = container.logs(tail=docker_tail, since=since, timestamps=True).decode("utf-8")
                logs.append(f"=== {container.name} ===\n{container_logs}")

        return "\n\n".join(logs)
    
    async def get_stats(self, service: ServiceManifest) -> Dict[str, Any]:
        """Получение статистики использования ресурсов"""
        stats = {}

        with docker_client() as client:
            containers = client.containers.list(filters={"label": f"platform.service={service.name}"})

            for container in containers:
                try:
                    container_stats = container.stats(stream=False)

                    # CPU
                    cpu_delta = (
                        container_stats["cpu_stats"]["cpu_usage"]["total_usage"]
                        - container_stats["precpu_stats"]["cpu_usage"]["total_usage"]
                    )
                    system_delta = (
                        container_stats["cpu_stats"]["system_cpu_usage"]
                        - container_stats["precpu_stats"]["system_cpu_usage"]
                    )
                    cpu_percent = (cpu_delta / system_delta) * 100.0 if system_delta > 0 else 0

                    # Memory
                    memory_usage = container_stats["memory_stats"].get("usage", 0)
                    memory_limit = container_stats["memory_stats"].get("limit", 1)
                    memory_percent = (memory_usage / memory_limit) * 100.0

                    stats[container.name] = {
                        "cpu_percent": round(cpu_percent, 2),
                        "memory_usage_mb": round(memory_usage / 1024 / 1024, 2),
                        "memory_limit_mb": round(memory_limit / 1024 / 1024, 2),
                        "memory_percent": round(memory_percent, 2),
                        "status": container.status,
                    }
                except Exception as e:
                    logger.error(f"Error getting stats for container {container.name}: {e}")
                    stats[container.name] = {"error": str(e)}
        
        return stats
    
    async def _run_command(self, cmd: list) -> Dict[str, Any]:
        """Асинхронное выполнение команды"""
        logger.debug(f"Running command: {' '.join(cmd)}")
        
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        
        stdout, stderr = await process.communicate()
        
        result = {
            "returncode": process.returncode,
            "stdout": stdout.decode('utf-8'),
            "stderr": stderr.decode('utf-8')
        }
        
        logger.debug(f"Command result: {result}")
        return result
