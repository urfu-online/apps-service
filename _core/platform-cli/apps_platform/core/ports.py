"""Закрытый список из 8 портов platform-cli v2 (ADR-002; §10.2–§10.3 спеки).

Порты — единственная граница между доменом (``core/``) и I/O-адаптерами
(``sources/``): тесты подменяют порты через ``Ctx``, а не имена helper'ов
(§10.2). Список портов **закрыт**: новый порт добавляется только через
ADR-ревью; новые методы появляются в существующих портах по мере появления
реального use case (§10.2 — порт только на реальной границе).

Список (таблица §4 tech spec P1):

1. ``ServiceDiscovery``  — полный контракт P2 (манифесты/каталог), адаптер ``sources/filesystem.py``;
2. ``DockerReader``      — контракт P2 (T4), адаптер ``sources/docker.py``;
3. ``CaddyReader``       — заготовка, адаптер ``sources/caddy.py``;
4. ``MasterGateway``     — заготовка, адаптер ``sources/master.py``;
5. ``HealthProber``      — заготовка, адаптер ``sources/probe.py``;
6. ``LockManager``       — заготовка, адаптер ``sources/locks.py``;
7. ``CacheStore``        — заготовка, адаптер ``sources/cache.py``;
8. ``Journal``           — заготовка, адаптер ``sources/journal.py``.

Модуль зависит только от ``typing`` и ``core.models``: никаких Typer, Rich,
docker SDK, requests/aiohttp (доменный слой не знает об инфраструктуре,
§10.2). Выполняется тестом ``tests/test_ports.py``.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import (
    ContainerFact,
    DependencyStatus,
    ResourceRow,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
)


@runtime_checkable
class ServiceDiscovery(Protocol):
    """Порт discovery сервисов: адаптер ``sources/filesystem.py`` (манифесты + каталог, T3).

    Контракт P2 (§5.1 tech spec, наполнение T3): ``list_services()`` — по §5.1;
    ``list_manifests()``/``manifest_issues()``/``catalog()`` — разбор манифестов
    (Приложение B) и офлайн-каталог с URL-правилом §4.4; маркеры ``manifest_issues``
    — вход проверок ``manifest/*`` (T8). Никакого вывода наружу порт не делает.
    """

    def list_services(self) -> list[ServiceRef]:
        """Все сервисы проекта (``services/{public,internal}`` + ядро) как ``ServiceRef``."""
        ...

    def list_manifests(self) -> list[tuple[ServiceRef, ServiceManifest]]:
        """Разобранные манифесты сервисов: пара ``ServiceRef`` + ``ServiceManifest``."""
        ...

    def manifest_issues(self) -> list[tuple[ServiceRef, str]]:
        """Маркеры битых/отсутствующих манифестов ``(ref, code)`` — факты для T8."""
        ...

    def catalog(self) -> ServiceCatalog:
        """Офлайн-каталог сервисов с URL/меткой роутинга (правило §4.4, только манифест)."""
        ...


@runtime_checkable
class DockerReader(Protocol):
    """Порт чтения состояния Docker: адаптер ``sources/docker.py`` (T4, P2).

    Контракт §5.1 tech spec P2: пакетный сбор фактов контейнеров, stats
    секции ``resources``, статус движка для ``info``. Сопоставление
    «сервис ↔ контейнеры» (§11.6.1) — домен ``core/matching`` (T2), не порт:
    ``service_stats`` получает готовые ``ServiceMatch``, а ``ResourceRow.service``
    адаптер не выдумывает (§14.1 «ничего не выдумывать»). Мутации
    (up/down/logs) — P3/P4, в порт не входят.
    """

    def container_facts(self) -> list[ContainerFact]:
        """Факты всех контейнеров одним батчем (``docker ps`` + один ``inspect`` + ``stats``)."""
        ...

    def service_stats(self, matches: list[ServiceMatch]) -> list[ResourceRow]:
        """Строка ресурсов на каждый контейнер каждого сопоставления (регрессия §11.6.3⁵)."""
        ...

    def engine_info(self) -> DependencyStatus:
        """Статус Docker Engine для ``info``: недоступность — в отчёте, не исключением."""
        ...


@runtime_checkable
class CaddyReader(Protocol):
    """Порт чтения конфигурации Caddy: адаптер ``sources/caddy.py`` (обёртка над ``caddy_parser``).

    Заготовка: наполняется в P2.
    """

    def routes(self) -> object: ...


@runtime_checkable
class MasterGateway(Protocol):
    """Порт Master API: адаптер ``sources/master.py`` (обёртка над ``api_client``).

    Заготовка: наполняется в P2 (деградация, rewrite на requests, §18.1 P2).
    """

    def info(self) -> object: ...


@runtime_checkable
class HealthProber(Protocol):
    """Порт HTTP health-probe: адаптер ``sources/probe.py``.

    Заготовка: наполняется в P2 (стратегия Q6).
    """

    def probe(self, service: str) -> object: ...


@runtime_checkable
class LockManager(Protocol):
    """Порт файловых lock'ов: адаптер ``sources/locks.py`` (обёртка над v1 ``platform_lock()``).

    Заготовка: наполняется в P3 (scoped locks, §13.4).
    """

    def acquire(self, key: str) -> object: ...


@runtime_checkable
class CacheStore(Protocol):
    """Порт кэша снапшотов completion: адаптер ``sources/cache.py``.

    Заготовка: наполняется в P5 (completion snapshots, §14).
    """

    def get(self, key: str) -> object: ...


@runtime_checkable
class Journal(Protocol):
    """Порт журнала операций: адаптер ``sources/journal.py``.

    Заготовка: наполняется в P4 (журнал операций, §13.5).
    """

    def record(self, event: str) -> object: ...
