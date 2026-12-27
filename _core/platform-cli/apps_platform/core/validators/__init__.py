"""Реестр проверок ``core/validators`` (§3.4 tech spec P2) и сборка ``Finding``.

Реестр — единственный владелец уровня и стоимости каждой проверки:
``check-id → CheckSpec(level, cost, in_problems)``. Стоимость не растёт в
модели ``Finding``: в JSON она подставляется рядом с ``check`` из этого реестра
(§3.4, §7 tech spec P2).

Таблица §3.4 (14 базовых check-id + 8 расширений T3.2/M7 для полного
manifest/routing-контракта; ``manifest/routing`` имеет две строки-случая:
поле отсутствует → warning, ``routing: none`` → note — реестр хранит уровень
срабатывания warning, note эмитируется тем же check-id):

| check-id | Уровень | cost | in_problems |
|---|---|---|---|
| ``manifest/missing`` | error | cheap | да |
| ``manifest/invalid-yaml`` | error | cheap | да |
| ``manifest/name-mismatch`` | error | cheap | да |
| ``manifest/visibility-dir`` | error | cheap | да |
| ``manifest/routing`` | warning | cheap | да |
| ``manifest/routing-entry`` | error | cheap | да |
| ``manifest/health-endpoint`` | warning | cheap | да |
| ``manifest/invalid-name`` | error | cheap | да |
| ``manifest/invalid-visibility`` | error | cheap | да |
| ``manifest/unknown-route-type`` | warning | cheap | да |
| ``manifest/legacy-auto-subdomain-false`` | warning | cheap | да |
| ``manifest/legacy-field-ignored`` | warning | cheap | да |
| ``manifest/path-for-internal`` | error | cheap | да |
| ``manifest/path-shadow`` | warning | cheap | да |
| ``manifest/unresolved-env`` | warning | cheap | да |
| ``runtime/running`` | error | cheap | да |
| ``runtime/unhealthy`` | warning | cheap | нет (health/P5) |
| ``network/external`` | error | cheap | нет |
| ``network/membership`` | error | cheap | да |
| ``caddy/duplicate-domain`` | error | cheap | да |
| ``caddy/orphan-route`` | warning | cheap | да |
| ``platform/labels`` | note | cheap | нет (§11.6.2) |

Подмножество секции ``problems`` (§15.1) — строго флаг ``in_problems``:
``manifest/*`` (все), ``caddy/duplicate-domain``, ``caddy/orphan-route``,
``network/membership``, ``runtime/running``. Не входят ``runtime/unhealthy``,
``network/external``, ``platform/labels``.

Слой: домен (``core/``) — без I/O, процессов, Typer/Rich/docker и вывода
(§14 tech spec P2). Валидаторы не исполняют fix: ``FixSuggestion.commands`` —
argv-текст для копирования (§9.4).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from apps_platform.core.models import Finding, FindingLevel, FixSuggestion, ServiceRef


class Cost(StrEnum):
    """Стоимость проверки (§3.4 tech spec P2; машинные значения — §15.1)."""

    CHEAP = "cheap"
    MEDIUM = "medium"
    EXPENSIVE = "expensive"


@dataclass(frozen=True)
class CheckSpec:
    """Спецификация проверки: уровень срабатывания, стоимость, участие в ``problems``.

    Поля:
        level — уровень Finding, с которым проверка срабатывает (§3.4).
        cost — стоимость проверки; подставляется в JSON рядом с ``check``.
        in_problems — входит ли проверка в подмножество секции ``problems``
            (§15.1). У ``manifest/routing`` флаг один для обоих случаев
            (warning-срабатывание и note ``routing: none``).
    """

    level: FindingLevel
    cost: Cost
    in_problems: bool


#: Реестр проверок §3.4: check-id → спецификация. Закрыт для изменения
#: (MappingProxyType); ревизия состава — через ADR-ревью (как коды ошибок, §12.4).
CHECKS: Final[Mapping[str, CheckSpec]] = MappingProxyType(
    {
        "manifest/missing": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/invalid-yaml": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/name-mismatch": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/visibility-dir": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/routing": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/routing-entry": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/health-endpoint": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/invalid-name": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/invalid-visibility": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/unknown-route-type": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/legacy-auto-subdomain-false": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/legacy-field-ignored": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/path-for-internal": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "manifest/path-shadow": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "manifest/unresolved-env": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "runtime/running": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "runtime/unhealthy": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, False),
        "network/external": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, False),
        "network/membership": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "caddy/duplicate-domain": CheckSpec(FindingLevel.ERROR, Cost.CHEAP, True),
        "caddy/orphan-route": CheckSpec(FindingLevel.WARNING, Cost.CHEAP, True),
        "platform/labels": CheckSpec(FindingLevel.NOTE, Cost.CHEAP, False),
    }
)


def make_finding(
    check: str,
    *,
    object: str,
    message: str,
    service: ServiceRef | None = None,
    level: FindingLevel | None = None,
    fix: FixSuggestion | None = None,
) -> Finding:
    """Собрать ``Finding`` с уровнем из реестра (§3.4).

    ``level`` передаётся явно только для особых случаев, когда проверка
    эмитирует другой уровень, чем хранит реестр (``manifest/routing`` при
    ``routing: none`` — note, §15.2).

    Args:
        check: стабильный check-id из :data:`CHECKS`.
        object: затронутый объект (манифест, контейнер, сеть, маршрут).
        message: человекочитаемый текст (§7.6).
        service: сервис, к которому относится finding; иначе None.
        level: явный уровень; None — уровень из реестра.
        fix: предложенное исправление; иначе None.
    """
    spec = CHECKS[check]
    return Finding(
        level=level if level is not None else spec.level,
        check=check,
        object=object,
        message=message,
        service=service,
        fix=fix,
    )
