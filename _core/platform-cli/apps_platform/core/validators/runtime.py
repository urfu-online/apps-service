"""Проверки ``runtime/*`` и ``platform/labels`` (§3.4, §15.2 tech spec P2).

Чистые функции: вход — уже собранный ``ServiceMatch`` (пакетные факты docker,
T2/T4), I/O запрещён (§14 п.7 tech spec P2). Проверяются фактические
контейнеры сервиса; «заявленный в routing, но отсутствующий» контейнер здесь
не детектируется — routing-имена контейнеров появятся в каталоге отдельно
(P5 ``diag validate``).

Check-id и уровни — реестр :mod:`apps_platform.core.validators` (§3.4).
"""

from __future__ import annotations

from collections.abc import Mapping

from apps_platform.core.models import Finding, FixSuggestion, ServiceMatch
from apps_platform.core.validators import make_finding

#: Сырое состояние Docker «запущен».
_RUNNING_STATE = "running"

#: Сырое health-состояние Docker «unhealthy».
_UNHEALTHY = "unhealthy"

#: Префикс меток платформы (§11.6.2 спеки: platform.service/visibility/version/managed).
_PLATFORM_LABEL_PREFIX = "platform."


def check(match: ServiceMatch) -> list[Finding]:
    """Проверить контейнеры сервиса → ``Finding[]`` (§15.2 tech spec P2).

    Проверки (уровни — реестр §3.4):

    - ``runtime/running`` (error): контейнер сервиса не в состоянии ``running``
      (exited/created/restarting/…); fix — ``docker compose -f … up -d``
      (argv от project root). Сервис без контейнеров не даёт finding'ов
      (не развёрнут — факт секции services, а не runtime-ошибка).
    - ``runtime/unhealthy`` (warning, НЕ в problems): health контейнера
      ``unhealthy``; fix — подсказка ``platform2 service logs <svc>``.
    - ``platform/labels`` (note, НЕ в problems, §11.6.2): ни у одного контейнера
      сервиса нет меток ``platform.*`` (частичное заполнение — норма, не
      finding); fix — проставить метки текстом, без команд.

    Args:
        match: сопоставление сервиса с контейнерами (§11.6.1).
    """
    service = match.service
    compose_file = service.path / "docker-compose.yml"
    start_fix = FixSuggestion(
        description=f"запустите сервис: docker compose -f {compose_file} up -d",
        commands=(("docker", "compose", "-f", str(compose_file), "up", "-d"),),
    )
    logs_fix = FixSuggestion(
        description=f"посмотрите логи сервиса: platform2 service logs {service.name}",
        commands=(("platform2", "service", "logs", service.name),),
    )

    findings: list[Finding] = []
    for container in match.containers:
        if container.state != _RUNNING_STATE:
            findings.append(
                make_finding(
                    "runtime/running",
                    object=container.name,
                    message=f"контейнер {container.name!r} не запущен (состояние: {container.state})",
                    service=service,
                    fix=start_fix,
                )
            )
        if container.health == _UNHEALTHY:
            findings.append(
                make_finding(
                    "runtime/unhealthy",
                    object=container.name,
                    message=f"контейнер {container.name!r} unhealthy",
                    service=service,
                    fix=logs_fix,
                )
            )
    findings.extend(_label_findings(match))
    return findings


def _label_findings(match: ServiceMatch) -> list[Finding]:
    """``platform/labels``: метки ``platform.*`` отсутствуют у всех контейнеров (§11.6.2)."""
    containers = match.containers
    if not containers or any(_has_platform_label(container.labels) for container in containers):
        return []
    return [
        make_finding(
            "platform/labels",
            object="containers",
            message="метки platform.* отсутствуют: сопоставление опирается на эвристику имён (§11.6.2)",
            service=match.service,
            fix=FixSuggestion(
                description=(
                    "проставьте метки platform.service/platform.visibility/platform.managed "
                    "в docker-compose.yml (service create проставляет их автоматически)"
                )
            ),
        )
    ]


def _has_platform_label(labels: Mapping[str, str]) -> bool:
    """Есть ли среди меток контейнера хотя бы одна ``platform.*``."""
    return any(key.startswith(_PLATFORM_LABEL_PREFIX) for key in labels)
