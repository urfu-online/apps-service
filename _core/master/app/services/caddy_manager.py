from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Sequence
import re
import aiofiles
import aiohttp
from jinja2 import Environment, FileSystemLoader
from datetime import datetime, timezone
import logging

from app.services.discovery import (
    RoutingConfigModel,
    ServiceManifest,
    is_internal_visibility,
)

# Настройка логирования
logger = logging.getLogger(__name__)

#: Имя сервиса — regex контракта (Приложение B); используется в имени файла
#: conf.d, поэтому невалидное имя skip'ается (fail-closed, B3).
_SAFE_SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
#: Небезопасные символы имени файла (домен/компонент) заменяются на ``_``.
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")


@dataclass(frozen=True)
class OwnedPathRoute:
    """Path-маршрут вместе с сервисом-владельцем и effective visibility.

    Владелец сохраняется до шаблона: генератор не сплющивает path-маршруты
    в ``domain -> list[route]`` (ADR-008 §5, X4).
    """

    owner_service: str
    owner_visibility: str
    route: RoutingConfigModel


@dataclass
class DomainSite:
    """Модель генерации site-блока домена.

    ``primary_route`` — domain-маршрут сервиса-владельца сайта;
    ``path_routes`` — path-маршруты того же домена с владельцами и их
    effective visibility.
    """

    domain: Optional[str]
    primary_route: RoutingConfigModel
    owner_service: str
    owner_visibility: str
    path_routes: list[OwnedPathRoute] = field(default_factory=list)


class CaddyManager:
    """Управление конфигурацией Caddy.

    Path-маршруты (``type: path``) рендерятся как ``handle <path>/*`` внутри
    site-блока domain-маршрута того же домена. Fail-closed инвариант (ADR-008
    §5, X4): path-маршрут с владельцем effective visibility ``internal``/
    ``core`` не рендерится (skip + warning), а шаблон ``domain.caddy.j2``
    дополнительно добавляет внутренний guard ``import internal_only`` в
    handle-блок не-public владельца, чтобы защита не зависела от порядка
    директив Caddy.
    """

    def __init__(self, config_path: str):
        self.config_path = Path(config_path)
        self.conf_d = self.config_path / "conf.d"
        self.conf_d.mkdir(parents=True, exist_ok=True)
        
        # Jinja2 для генерации конфигов
        self.jinja = Environment(
            loader=FileSystemLoader(
                str(self.config_path / "templates")
            )
        )
        
        self.caddy_api_url = "http://caddy:2019"

    def _safe_service_name(
        self,
        service: ServiceManifest,
        *,
        log: bool = True,
    ) -> Optional[str]:
        """Валидировать ``service.name`` перед использованием в пути conf.d.

        Невалидное имя (в т.ч. содержащее ``/``/``..``) — warning с кодом
        ``caddy/invalid-service-name`` и отказ от генерации (fail-closed).
        """
        name = getattr(service, "name", None)
        if isinstance(name, str) and _SAFE_SERVICE_NAME_RE.fullmatch(name):
            return name
        if log:
            logger.warning(
                "caddy/invalid-service-name: имя сервиса %r не проходит контракт "
                "[a-z0-9][a-z0-9_-]{0,62} — конфиг не генерируется",
                name,
            )
        return None

    def _sanitize_filename_component(
        self,
        value: Optional[str],
        fallback: str = "unknown",
    ) -> str:
        """Санитизировать компонент имени файла (домен и т.п.): только [A-Za-z0-9_-]."""
        text = value if isinstance(value, str) else ""
        sanitized = _UNSAFE_FILENAME_CHARS_RE.sub("_", text).strip("_")
        return sanitized or fallback

    def _conf_file(self, filename: str) -> Optional[Path]:
        """Безопасный путь файла внутри ``conf.d`` (защита от path traversal)."""
        if (
            not filename
            or "/" in filename
            or "\\" in filename
            or "\x00" in filename
            or ".." in filename
        ):
            logger.warning(
                "caddy/invalid-filename: недопустимое имя файла %r — конфиг не записан",
                filename,
            )
            return None
        target = self.conf_d / filename
        try:
            target.resolve().relative_to(self.conf_d.resolve())
        except (ValueError, OSError):
            logger.warning(
                "caddy/invalid-filename: %r вне conf.d — конфиг не записан",
                filename,
            )
            return None
        return target

    def _replace_env_vars(self, text: str) -> str:
        """Замена переменных окружения в строке вида ${VAR:-default}."""
        import re
        import os
        
        def replace(match):
            var_name = match.group(1)
            default = match.group(2) if match.group(2) else ''
            value = os.getenv(var_name, default)
            return value
        
        pattern = r'\$\{([A-Za-z0-9_]+)(?:\:-([^}]*))?\}'
        return re.sub(pattern, replace, text)

    async def regenerate_all(self, services: Dict[str, ServiceManifest]):
        """Перегенерация всех конфигов сервисов"""
        # Удаляем старые конфиги (все .caddy кроме _subfolder_*.caddy.inc — ручных)
        for old_conf in self.conf_d.glob("*.caddy"):
            if not old_conf.name.startswith("_"):
                old_conf.unlink()
            # Также удаляем старые _subfolder если они были сгенерированы (не .inc)
            elif old_conf.name.startswith("_subfolder_") and not old_conf.name.endswith(".caddy.inc"):
                old_conf.unlink()

        # Группируем сервисы по типу routing
        domain_services = []
        subfolder_services = {}  # base_domain -> list of services
        port_services = []
        auto_subdomain_services = []  # сервисы с автоматическими поддоменами
        # domain -> list of OwnedPathRoute (handle <path>/*) с владельцем
        path_routes_by_domain: Dict[str, list[OwnedPathRoute]] = {}

        for service in services.values():
            if self._safe_service_name(service) is None:
                continue
            for route in service.routing:
                # Обработка auto_subdomain
                if route.type == "auto_subdomain":
                    auto_subdomain_services.append((service, route))
                elif route.type == "domain":
                    domain_services.append((service, route))
                elif route.type == "subfolder":
                    base = self._replace_env_vars(route.base_domain)
                    if base not in subfolder_services:
                        subfolder_services[base] = []
                    subfolder_services[base].append((service, route))
                elif route.type == "port":
                    port_services.append((service, route))
                elif route.type == "path":
                    # Path-маршруты группируются по домену и рендерятся как
                    # handle <path>/* внутри site-блока domain-маршрута;
                    # владелец (сервис + effective visibility) сохраняется.
                    d = self._replace_env_vars(route.domain) if route.domain else None
                    if not d:
                        logger.warning(
                            "caddy/path-route-skipped: path-маршрут %r сервиса %s "
                            "без domain — пропуск",
                            route.path, service.name,
                        )
                        continue
                    owned = OwnedPathRoute(
                        owner_service=service.name,
                        owner_visibility=service.visibility,
                        route=route,
                    )
                    if self._skip_internal_path_route(owned, d):
                        continue
                    path_routes_by_domain.setdefault(d, []).append(owned)

        resolved_domain_routes = {
            self._replace_env_vars(route.domain) for _, route in domain_services if route.domain
        }
        for d in path_routes_by_domain:
            if d not in resolved_domain_routes:
                logger.warning(
                    f"Path-маршруты для домена {d} без domain-маршрута в манифестах — пропуск"
                )

        # Генерируем конфиги для auto_subdomain
        for service, route in auto_subdomain_services:
            await self._generate_auto_subdomain_config(service, route)

        # Генерируем конфиги для отдельных доменов (с path-маршрутами того же домена)
        for service, route in domain_services:
            domain = self._replace_env_vars(route.domain) if route.domain else None
            path_routes = path_routes_by_domain.get(domain, [])
            site = DomainSite(
                domain=domain,
                primary_route=route,
                owner_service=service.name,
                owner_visibility=service.visibility,
                path_routes=list(path_routes),
            )
            await self._generate_domain_config(site, service)

        # Генерируем конфиги для подпапок (группируем по base_domain)
        for base_domain, svc_routes in subfolder_services.items():
            await self._generate_subfolder_config(base_domain, svc_routes)

        # Генерируем конфиги для портов
        for service, route in port_services:
            await self._generate_port_config(service, route)

        # Перезагружаем Caddy
        await self.reload_caddy()

    async def _generate_auto_subdomain_config(
        self,
        service: ServiceManifest,
        route
    ):
        """Генерация конфига для автоматического поддомена"""
        try:
            template = self.jinja.get_template("auto_subdomain.caddy.j2")
        except Exception as e:
            logger.error(f"Template auto_subdomain.caddy.j2 not found: {e}")
            return

        base_domain = route.base_domain
        full_domain = f"{service.name}.{base_domain}"

        content = template.render(
            service=service,
            route=route,
            base_domain=base_domain,
            domain=full_domain,
            generated_at=datetime.now(timezone.utc).isoformat()
        )

        safe_name = self._safe_service_name(service, log=False)
        if safe_name is None:
            return
        config_file = self._conf_file(f"{safe_name}_auto.caddy")
        if config_file is None:
            return
        async with aiofiles.open(config_file, 'w') as f:
            await f.write(content)

        logger.info(f"Generated auto_subdomain config for {service.name} -> {full_domain}")

    def _skip_internal_path_route(
        self,
        owned: OwnedPathRoute,
        domain: Optional[str] = None,
    ) -> bool:
        """Fail-closed: пропустить path-маршрут не-public владельца (X4).

        Возвращает True, если маршрут нельзя рендерить (internal/core), и
        логирует warning с кодом и владельцем.
        """
        if not is_internal_visibility(owned.owner_visibility):
            return False
        resolved_domain = (
            domain
            or (self._replace_env_vars(owned.route.domain) if owned.route.domain else None)
        )
        logger.warning(
            "caddy/path-route-skipped: path %r domain %s сервиса %s не рендерится "
            "(effective visibility %r; path запрещён для internal/core) — пропуск",
            owned.route.path,
            resolved_domain,
            owned.owner_service,
            owned.owner_visibility,
        )
        return True

    def _renderable_path_routes(
        self,
        path_routes: Sequence[OwnedPathRoute],
    ) -> list[OwnedPathRoute]:
        """Отфильтровать path-маршруты, запрещённые для рендера (fail-closed)."""
        renderable = []
        for owned in path_routes:
            if self._skip_internal_path_route(owned):
                continue
            renderable.append(owned)
        return renderable

    async def _generate_domain_config(
        self,
        site: DomainSite,
        service: ServiceManifest,
    ):
        """Генерация конфига для отдельного домена.

        ``site.path_routes`` — OwnedPathRoute того же домена; рендерятся
        handle-блоками <path>/* с владельцем и visibility. Path-маршруты
        internal/core пропускаются (fail-closed) даже если попали в DomainSite
        в обход группировки. Приоритет handle над fallback reverse_proxy даёт
        канонический порядок директив Caddy (handle раньше reverse_proxy), а не
        порядок блоков в файле — позиция в шаблоне косметическая.
        """
        try:
            template = self.jinja.get_template("domain.caddy.j2")
        except Exception as e:
            logger.error(f"Template domain.caddy.j2 not found: {e}")
            return

        # Заменяем переменные окружения в домене
        domain = site.domain or (
            self._replace_env_vars(site.primary_route.domain)
            if site.primary_route.domain
            else None
        )
        path_routes = self._renderable_path_routes(site.path_routes)

        content = template.render(
            service=service,
            route=site.primary_route,
            domain=domain,
            path_routes=path_routes,
            owner_service=site.owner_service,
            owner_visibility=site.owner_visibility,
            generated_at=datetime.now(timezone.utc).isoformat()
        )

        safe_name = self._safe_service_name(service, log=False)
        if safe_name is None:
            return
        # Если у сервиса несколько доменов — добавляем домен в имя файла
        domain_routes = [r for r in service.routing if r.type == "domain"]
        if len(domain_routes) > 1:
            # Несколько доменов: support_help.openedu.urfu.ru.caddy
            safe_domain = self._sanitize_filename_component(domain, "unknown")
            config_file = self._conf_file(f"{safe_name}_{safe_domain}.caddy")
        else:
            config_file = self._conf_file(f"{safe_name}.caddy")
        if config_file is None:
            return

        async with aiofiles.open(config_file, 'w') as f:
            await f.write(content)

        logger.info(f"Generated domain config for {service.name} -> {domain}")
    
    async def _generate_subfolder_config(
        self,
        base_domain: str,
        svc_routes: list
    ):
        """Генерация конфига для подпапок одного домена"""
        try:
            template = self.jinja.get_template("subfolder.caddy.j2")
        except Exception as e:
            logger.error(f"Template subfolder.caddy.j2 not found: {e}")
            return
        
        # Заменяем переменные окружения в base_domain
        resolved_base_domain = self._replace_env_vars(base_domain)
        
        content = template.render(
            base_domain=resolved_base_domain,
            services=svc_routes,
            generated_at=datetime.now(timezone.utc).isoformat()
        )
        
        # Санитизация имени файла (только [A-Za-z0-9_-]) + guard conf.d
        safe_domain = self._sanitize_filename_component(resolved_base_domain)
        config_file = self._conf_file(f"_subfolder_{safe_domain}.caddy")
        if config_file is None:
            return
        async with aiofiles.open(config_file, 'w') as f:
            await f.write(content)
        
        logger.info(f"Generated subfolder config for {resolved_base_domain}")
    
    async def _generate_port_config(self, service: ServiceManifest, route):
        """Генерация конфига для порта"""
        try:
            template = self.jinja.get_template("port.caddy.j2")
        except Exception as e:
            logger.error(f"Template port.caddy.j2 not found: {e}")
            return
        
        content = template.render(
            service=service,
            route=route,
            generated_at=datetime.now(timezone.utc).isoformat()
        )
        
        safe_name = self._safe_service_name(service, log=False)
        if safe_name is None:
            return
        config_file = self._conf_file(f"{safe_name}_port.caddy")
        if config_file is None:
            return
        async with aiofiles.open(config_file, 'w') as f:
            await f.write(content)
        
        logger.info(f"Generated port config for {service.name}")
    
    async def reload_caddy(self):
        """Перезагрузка конфигурации Caddy через API"""
        try:
            async with aiohttp.ClientSession() as session:
                # Загрузка нового конфига
                main_caddyfile_content = await self._read_main_caddyfile()
                
                async with session.post(
                    f"{self.caddy_api_url}/load",
                    headers={"Content-Type": "text/caddyfile"},
                    data=main_caddyfile_content
                ) as response:
                    if response.status != 200:
                        error = await response.text()
                        logger.error(f"Caddy reload failed: {error}")
                        raise Exception(f"Caddy reload failed: {error}")
                    else:
                        logger.info("Caddy configuration reloaded successfully")
                    
        except aiohttp.ClientError as e:
            logger.error(f"Error connecting to Caddy API: {e}")
            # Fallback: reload через Docker
            try:
                from app.utils.docker_client import docker_client

                # Важно: закрываем docker client, чтобы не протекали ресурсы при ошибках API.
                with docker_client() as client:
                    container = client.containers.get("caddy")
                    container.kill(signal="SIGUSR1")
                    logger.info("Caddy reloaded via SIGUSR1 signal")
            except Exception as docker_error:
                logger.error(f"Failed to reload Caddy via Docker: {docker_error}")
        except Exception as e:
            logger.error(f"Unexpected error during Caddy reload: {e}")
    
    async def _read_main_caddyfile(self) -> str:
        """Чтение главного Caddyfile"""
        caddyfile_path = self.config_path / "Caddyfile"
        if not caddyfile_path.exists():
            # Создаем минимальный Caddyfile если его нет
            # Важно: сниппеты нужны до импортов conf.d, иначе `import common_headers` в сгенерированных
            # конфигурациях будет восприниматься как импорт файла и падать с `File to import not found`.
            default_content = (
                "{\n"
                "    admin 0.0.0.0:2019\n"
                "}\n\n"
                "import /etc/caddy/snippets/*.caddy\n"
                "import /etc/caddy/conf.d/*.caddy\n"
            )
            async with aiofiles.open(caddyfile_path, 'w') as f:
                await f.write(default_content)
            return default_content
        
        async with aiofiles.open(caddyfile_path, 'r') as f:
            return await f.read()
