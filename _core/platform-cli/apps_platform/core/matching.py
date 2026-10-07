"""Сопоставление контейнеров сервисам и агрегация ``ServiceState`` (T2).

Владелец правила сопоставления — §11.6.1 спеки; владелец правила агрегации —
§4.2 tech spec P2 (таблица Прил. D). Шаги сопоставления (приоритет убывает,
контейнер принадлежит максимум одному сервису, переназначение запрещено):

1. ``com.docker.compose.project == <имя сервиса>`` (primary);
2. метка ``platform.service == <имя сервиса>`` (secondary);
3. эвристика имён v1 ``_matches_service`` (fallback, чистый перенос из
   ``service_inspection.py`` + нормализация дефисов/подчёркиваний, отбрасывание
   суффикса индекса ``-1``, префиксов compose ``support-zammad-web``).

Несопоставленные контейнеры возвращаются отдельным списком: не порождают
сервисы и не попадают в ``ServiceMatch``. Слой: домен (``core/``) — без I/O,
процессов, Typer/Rich/docker и без вывода.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Final

from apps_platform.core.models import ContainerFact, ServiceMatch, ServiceRef, ServiceState

#: Порог рестартов контейнера для агрегации ``crash_loop``: ``restart_count``
#: >= 5 — «падает в цикле» (§4.2 tech spec P2, строка таблицы crash_loop).
CRASH_LOOP_RESTARTS: Final[int] = 5

#: Метка платформы для шага 2 сопоставления (§11.6.1, §11.6.2).
PLATFORM_SERVICE_LABEL: Final[str] = "platform.service"

#: Сырые состояния Docker, агрегируемые как остановленные (§4.2: exited/created).
_STOPPED_STATES: Final[frozenset[str]] = frozenset({"exited", "created"})

#: Суффикс compose-индекса в имени контейнера (``-1``, ``-2``, …).
_INDEX_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"-\d+$")


def _normalize_name(name: str) -> str:
    """Нормализация имени: дефисы и подчёркивания эквивалентны (§11.6.1)."""
    return name.replace("_", "-")


def matches_service_name(container_name: str, service_name: str) -> bool:
    """Эвристика имён: подходит ли контейнер сервису по имени (шаг 3, §11.6.1).

    Чистый перенос v1 ``_matches_service`` (``service_inspection.py``, файл v1
    не изменялся) с покрытием регрессии §11.6.3³: нормализация дефисов/
    подчёркиваний (``urfu_forms_backend`` → ``urfu-forms``), отбрасывание
    суффикса индекса (``course-archive-explorer-frontend-1``), префиксы compose
    (``support-zammad-web`` → ``support``).
    """
    container = _normalize_name(container_name)
    service = _normalize_name(service_name)
    if container == service:
        return True
    container = _INDEX_SUFFIX_RE.sub("", container)
    if container == service:
        return True
    if container.startswith(f"{service}-") or container.endswith(f"-{service}"):
        return True
    return service in container


def match_containers(
    containers: Sequence[ContainerFact],
    services: Sequence[ServiceRef],
) -> tuple[list[ServiceMatch], list[ContainerFact]]:
    """Сопоставить контейнеры сервисам по шагам §11.6.1 (T2, §4.1 tech spec).

    Возвращает ``(matches, unmatched)``: по одному ``ServiceMatch`` на каждый
    входной сервис в порядке ``services`` (контейнеры — в порядке ``containers``,
    сервис без контейнеров получает пустой список → агрегация ``not_deployed``)
    и список несопоставленных контейнеров в порядке ``containers``.

    Правила: контейнер принадлежит максимум одному сервису; шаг 1 приоритетнее
    шага 2, шаг 2 — шага 3; сопоставленный на более раннем шаге контейнер не
    переназначается. Внутри шага контейнер достаётся первому сервису, под
    который он подходит, в порядке ``services``. Несопоставленные контейнеры не
    порождают сервисы и в ``matches`` не попадают.
    """
    slots: list[list[ContainerFact]] = [[] for _ in services]
    assigned: set[int] = set()

    def run_step(predicate: Callable[[ContainerFact, ServiceRef], bool]) -> None:
        for container_index, container in enumerate(containers):
            if container_index in assigned:
                continue
            for service_index, service in enumerate(services):
                if predicate(container, service):
                    slots[service_index].append(container)
                    assigned.add(container_index)
                    break

    run_step(lambda container, service: container.compose_project == service.name)
    run_step(lambda container, service: container.labels.get(PLATFORM_SERVICE_LABEL) == service.name)
    run_step(lambda container, service: matches_service_name(container.name, service.name))

    matches = [
        ServiceMatch(service=service, containers=list(slot)) for service, slot in zip(services, slots, strict=True)
    ]
    unmatched = [container for index, container in enumerate(containers) if index not in assigned]
    return matches, unmatched


def aggregate_service_state(containers: Sequence[ContainerFact]) -> tuple[ServiceState, str | None]:
    """Агрегировать состояние сервиса по его контейнерам (§4.2 tech spec P2).

    Таблица §4.2, первое совпадение: нет контейнеров → ``not_deployed``;
    любой ``restart_count`` >= :data:`CRASH_LOOP_RESTARTS` → ``crash_loop``;
    любой health ``unhealthy`` → ``unhealthy``; любой state ``restarting`` →
    ``restarting``; любой health ``starting`` → ``starting``; все state
    ``exited``/``created`` → ``exited``; часть запущена, часть нет →
    ``degraded``; все ``running`` → ``running``; иначе → ``unknown``.

    Возвращает ``(состояние, причина)``: причина заполнена только для
    ``unknown`` (``unknown`` всегда несёт причину, §5.2).
    """
    if not containers:
        return ServiceState.NOT_DEPLOYED, None
    if any(container.restart_count >= CRASH_LOOP_RESTARTS for container in containers):
        return ServiceState.CRASH_LOOP, None
    if any(container.health == "unhealthy" for container in containers):
        return ServiceState.UNHEALTHY, None
    if any(container.state == "restarting" for container in containers):
        return ServiceState.RESTARTING, None
    if any(container.health == "starting" for container in containers):
        return ServiceState.STARTING, None
    if all(container.state in _STOPPED_STATES for container in containers):
        return ServiceState.EXITED, None
    if any(container.state == "running" for container in containers):
        if all(container.state == "running" for container in containers):
            return ServiceState.RUNNING, None
        return ServiceState.DEGRADED, None
    states = ", ".join(sorted({container.state for container in containers}))
    return ServiceState.UNKNOWN, f"неизвестное состояние контейнеров: {states}"
