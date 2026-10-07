"""Проверки ``network/*`` (§3.4, §15.2 tech spec P2).

Чистые функции: вход — ``ServiceMatch`` (факты контейнеров) и ``ComposeFacts``
(факты docker-compose сервиса), I/O запрещён (§14 п.7 tech spec P2).

Fix обеих проверок указывает корневую причину — правку ``docker-compose.yml``
(``networks: platform_network: external: true`` и подключение контейнеров
``services.<svc>.networks: [platform_network]``), а команда
``docker network connect`` даётся как временное средство с ``risky: true``
(не переживёт пересоздание контейнера, §9.4).

Check-id и уровни — реестр :mod:`apps_platform.core.validators` (§3.4).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from apps_platform.core.models import ComposeFacts, ContainerFact, Finding, FixSuggestion, ServiceMatch
from apps_platform.core.validators import make_finding

#: Имя платформенной сети (Приложение B спеки, wizard ``service create``).
PLATFORM_NETWORK: Final[str] = "platform_network"


def check(match: ServiceMatch, compose: ComposeFacts) -> list[Finding]:
    """Проверить сеть сервиса → ``Finding[]`` (§15.2 tech spec P2).

    Проверки (уровни — реестр §3.4):

    - ``network/external`` (error, НЕ в problems): compose-файл сервиса есть, но
      ``platform_network`` не объявлена как ``external: true``; fix — объявление
      в compose (корневая причина) + временный ``docker network connect``.
    - ``network/membership`` (error): контейнер сервиса (с известным списком
      сетей) не в ``platform_network``; fix — та же корневая причина в compose
      + временный ``docker network connect`` для этого контейнера.

    Контейнеры без данных о сетях (пустая карта) не проверяются: отсутствие
    факта — не доказательство отсутствия членства (§5.2). Отсутствие
    compose-файла не порождает ``network/external`` (v1 в этом случае давал
    note, не error — check-id для note в §3.4 нет).

    Args:
        match: сопоставление сервиса с контейнерами (§11.6.1).
        compose: факты docker-compose сервиса (§3.2 tech spec P2).
    """
    findings: list[Finding] = []
    service = match.service
    offenders = [container for container in match.containers if _outside_platform_network(container)]

    if compose.present and not compose.platform_network_external:
        findings.append(
            make_finding(
                "network/external",
                object="docker-compose.yml",
                message=(
                    f"в docker-compose.yml проекта {compose.project!r} нет "
                    f"'networks: {PLATFORM_NETWORK}: external: true'"
                ),
                service=service,
                fix=_compose_fix(offenders),
            )
        )

    for container in offenders:
        networks = ", ".join(sorted(container.networks))
        findings.append(
            make_finding(
                "network/membership",
                object=container.name,
                message=f"контейнер {container.name!r} не в {PLATFORM_NETWORK} (сети: {networks})",
                service=service,
                fix=_compose_fix([container]),
            )
        )
    return findings


def _outside_platform_network(container: ContainerFact) -> bool:
    """Контейнер имеет факт сетей и не состоит в ``platform_network``."""
    return bool(container.networks) and PLATFORM_NETWORK not in container.networks


def _compose_fix(containers: Sequence[ContainerFact]) -> FixSuggestion:
    """Fix network-проверок: корневая причина в compose + временный connect (§9.4).

    ``commands`` — argv-массивы, пути не требуются (имена контейнеров); команды
    никогда не исполняются валидатором. ``risky`` — временное средство входит в
    предложение (``docker network connect``), иначе правка только в compose.
    """
    commands = tuple(("docker", "network", "connect", PLATFORM_NETWORK, container.name) for container in containers)
    return FixSuggestion(
        description=(
            f"добавьте в docker-compose.yml: networks: {PLATFORM_NETWORK}: external: true "
            f"и services.<svc>.networks: [{PLATFORM_NETWORK}]"
        ),
        root_cause=(
            f"корневая причина в docker-compose.yml: {PLATFORM_NETWORK} не объявлена external: true "
            f"и/или контейнеры сервиса не подключены к ней; docker network connect — временное средство, "
            f"не переживёт пересоздание контейнера"
        ),
        commands=commands,
        risky=bool(commands),
    )
