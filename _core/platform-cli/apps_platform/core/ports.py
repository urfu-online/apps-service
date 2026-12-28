"""Закрытый список из 8 портов platform-cli v2 (ADR-002; §10.2–§10.3 спеки).

Порты — единственная граница между доменом (``core/``) и I/O-адаптерами
(``sources/``): тесты подменяют порты через ``Ctx``, а не имена helper'ов
(§10.2). Список портов **закрыт**: новый порт добавляется только через
ADR-ревью; новые методы появляются в существующих портах по мере появления
реального use case (§10.2 — порт только на реальной границе).

Список (таблица §4 tech spec P1):

1. ``ServiceDiscovery``  — полный контракт P2 (манифесты/каталог), адаптер ``sources/filesystem.py``;
2. ``DockerReader``      — контракт P2 (T4), адаптер ``sources/docker.py``;
3. ``CaddyReader``       — контракт P2 (T5), адаптер ``sources/caddy.py``;
4. ``MasterGateway``     — заготовка, адаптер ``sources/master.py``;
5. ``HealthProber``      — контракт P2 (T6), адаптер ``sources/probe.py``;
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
    BackupRow,
    CaddyRoute,
    ContainerFact,
    DependencyStatus,
    ExecutionContext,
    HealthResult,
    HealthSnapshot,
    ManifestIssue,
    MasterInfo,
    ProbeTarget,
    ResourceRow,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    SourceOutcome,
)


@runtime_checkable
class ServiceDiscovery(Protocol):
    """Порт discovery сервисов: адаптер ``sources/filesystem.py`` (манифесты + каталог, T3).

    Контракт §4.3/ADR-007 §2: I/O-методы получают ``ExecutionContext`` и
    проверяют бюджет между чтениями каталогов; ``list_services()``/``list_manifests()``/
    ``catalog()`` при отсутствии/нечитаемости обязательного ``services_root``
    бросают ``PlatformError(config_not_found)`` (exit 3), а не возвращают
    пустой успешный список. ``manifest_issues()`` — структурированные
    ``ManifestIssue(ref, code, detail)`` (M7, T8). Никакого вывода наружу порт
    не делает.
    """

    def list_services(self, ctx: ExecutionContext) -> list[ServiceRef]:
        """Все сервисы проекта (``services/{public,internal}`` + ядро) как ``ServiceRef``."""
        ...

    def list_manifests(self, ctx: ExecutionContext) -> list[tuple[ServiceRef, ServiceManifest]]:
        """Разобранные манифесты сервисов: пара ``ServiceRef`` + ``ServiceManifest``."""
        ...

    def manifest_issues(self) -> list[ManifestIssue]:
        """Структурированные issue битых/отсутствующих манифестов (M7, T8)."""
        ...

    def catalog(self, ctx: ExecutionContext) -> ServiceCatalog:
        """Офлайн-каталог сервисов с URL/меткой роутинга (правило §4.4, только манифест)."""
        ...


@runtime_checkable
class DockerReader(Protocol):
    """Порт чтения состояния Docker: адаптер ``sources/docker.py`` (T4, P2; §4.3).

    Контракт §4.3/ADR-007 §2: ``container_facts(ctx)`` — ps+inspect без stats,
    возвращает ``SourceOutcome[list[ContainerFact]]`` (отказ stats не уничтожает
    факты); ``service_stats(matches, ctx)`` — отдельный вызов stats с
    ``SourceOutcome[list[ResourceRow]]``; ``engine_info()`` — ``DependencyStatus``.
    Сопоставление «сервис ↔ контейнеры» (§11.6.1) — домен ``core/matching`` (T2),
    не порт: ``service_stats`` получает готовые ``ServiceMatch``, а
    ``ResourceRow.service`` адаптер не выдумывает (§14.1 «ничего не выдумывать»).
    Мутации (up/down/logs) — P3/P4, в порт не входят.
    """

    def container_facts(self, ctx: ExecutionContext) -> SourceOutcome[list[ContainerFact]]:
        """Факты всех контейнеров одним батчем (``docker ps`` + один ``inspect`` без stats)."""
        ...

    def service_stats(self, matches: list[ServiceMatch], ctx: ExecutionContext) -> SourceOutcome[list[ResourceRow]]:
        """Строка ресурсов на каждый контейнер каждого сопоставления (регрессия §11.6.3⁵)."""
        ...

    def engine_info(self) -> DependencyStatus:
        """Статус Docker Engine для ``info``: недоступность — в отчёте, не исключением."""
        ...


@runtime_checkable
class CaddyReader(Protocol):
    """Порт чтения конфигурации Caddy: адаптер ``sources/caddy.py`` (T5, P2; §4.3).

    Контракт §4.3/ADR-007 §2/ADR-008 §7: ``routes(ctx)`` →
    ``SourceOutcome[list[CaddyRoute]]``. ``conf.d`` отсутствует/нечитаем →
    ``unavailable`` (``failure_kind=unknown``, reason); существует и читаем, но
    ``.caddy``-файлов нет → ``empty``; нечитаемый отдельный файл при читаемом
    каталоге → ``partial`` (данные остальных файлов + ``failed_items``).
    Чистый разбор — ``core/caddy_parse`` (перенос логики ``caddy_parser``,
    §10.5). URL из маршрутов не вычисляются никогда (правило §4.4). Admin API
    Caddy — P6, в порт не входит.
    """

    def routes(self, ctx: ExecutionContext) -> SourceOutcome[list[CaddyRoute]]: ...


@runtime_checkable
class MasterGateway(Protocol):
    """Порт Master API: адаптер ``sources/master.py`` на ``requests`` (T7, P2; §4.3).

    Наполнен в P2: синхронный клиент (ADR-001, без aiohttp), токен только из
    env. Master — **опциональный** источник для ``status``/``info`` (матрица
    §11.2): отказ не бросает наружу и не маскируется под успех.

    Контракт §4.3/ADR-007 §2:

    - ``info(ctx)`` — report-модель ``MasterInfo`` с ``http_status``/``failure_kind``
      (всегда exit 0);
    - ``health_snapshot(ctx)`` — ``SourceOutcome[HealthSnapshot]``: 404/не-2xx →
      ``unavailable`` с reason и ``failure_kind``; transport →
      ``transport_unreachable``/``timeout``;
    - ``last_backups(ctx)`` — ``SourceOutcome[list[BackupRow]]``: отказ
      перечисления/транспорта → ``unavailable``; отказ по отдельным сервисам →
      ``partial`` с ``failed_items`` и успешными ``data``.
    """

    def info(self, ctx: ExecutionContext) -> MasterInfo: ...

    def health_snapshot(self, ctx: ExecutionContext) -> SourceOutcome[HealthSnapshot]: ...

    def last_backups(self, ctx: ExecutionContext) -> SourceOutcome[list[BackupRow]]: ...


@runtime_checkable
class HealthProber(Protocol):
    """Порт прямой health-пробы: адаптер ``sources/probe.py`` (T6, P2; §4.3).

    Контракт §4.3/ADR-007 §3: ``probe(target, ctx)`` пробует одну
    ``ProbeTarget`` в рамках ``ExecutionContext`` (эффективный timeout
    ``min(потолок, ctx.remaining())``; нулевой остаток — без I/O) и возвращает
    ``HealthResult`` с ``source=direct_probe``, ``observed_at`` и ``failure_kind``.
    HTTP 2xx → ``ok``, иначе (код/отказ/timeout) → ``failing``; TCP-connect
    порт-сервиса: успех → ``not_applicable``, отказ → ``failing``; HTTP-цель
    без ``path`` → ``not_configured``. Решение primary/fallback — в use case:
    fallback только при ``state=failing`` и
    ``failure_kind in {transport_unreachable, timeout}``. Обогащение Master
    (история, §11.6.4) — не в этом порту; результат прямой пробы никогда не
    выдаётся за кэш Master и ``stale`` всегда ``false`` (§11.3).
    """

    def probe(self, target: ProbeTarget, ctx: ExecutionContext) -> HealthResult: ...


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
