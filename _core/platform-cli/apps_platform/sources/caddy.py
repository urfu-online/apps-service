"""Адаптер порта ``CaddyReader``: маршруты из ``conf.d/*.caddy`` (T5, P2; ADR-008 §7).

Чистый разбор текста — :mod:`apps_platform.core.caddy_parse` (перенос логики
``caddy_parser``, §10.5); этот модуль только читает файлы и проставляет
``source_file`` — разделение pure/IO (§10.5). Каталог маршрутов —
``AppConfig.caddy_conf_d`` (``core_root/caddy/conf.d``, резолвится в
composition root); тесты передают каталог явно (``conf_d``). URL из маршрутов
не вычисляются никогда (правило §4.4: колонка URL только из манифеста).

Контракт §4.3/ADR-007 §2/ADR-008 §7: ``routes(ctx)`` возвращает
``SourceOutcome[list[CaddyRoute]]``:

- отсутствующий/нечитаемый ``conf.d`` → ``unavailable``
  (``failure_kind=unknown``, reason с путём);
- существующий и читаемый ``conf.d`` без ``.caddy``-файлов → ``empty``
  (успешный пустой результат, не ошибка свежего стенда);
- нечитаемый отдельный файл при читаемом каталоге → ``partial``
  (``data`` из остальных файлов, ``failed_items`` с именем файла);
- нулевой остаток ``ExecutionContext`` → ``unavailable``
  (``failure_kind=timeout``, reason «deadline expired») без I/O.

Порядок файлов — по имени (детерминизм).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from apps_platform.config import AppConfig
from apps_platform.core import caddy_parse
from apps_platform.core.models import (
    CaddyRoute,
    ExecutionContext,
    FailedItem,
    FailureKind,
    SourceOutcome,
)

logger = logging.getLogger(__name__)

#: Причина отказа при нулевом остатке бюджета (ADR-007 §4).
_REASON_DEADLINE: str = "deadline expired"


class CaddyAdapter:
    """Адаптер порта ``CaddyReader`` (T5): маршруты ``conf.d/*.caddy``.

    Контракт §4.3: ``routes(ctx)`` → ``SourceOutcome[list[CaddyRoute]]`` с
    ``source_file``. ``config`` обязателен (``AppConfig`` из composition root,
    ADR-007 §1): каталог берётся из ``config.caddy_conf_d``; ``conf_d`` — явное
    переопределение пути для тестов. Матрица ``conf.d`` — ADR-008 §7.
    """

    def __init__(self, config: AppConfig, *, conf_d: Path | None = None) -> None:
        """Адаптер с обязательным ``AppConfig`` и/или явным каталогом ``conf.d`` (тесты)."""
        self._config = config
        self._conf_d = conf_d

    def routes(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[CaddyRoute]]:
        """Все маршруты ``conf.d/*.caddy`` как ``SourceOutcome[list[CaddyRoute]]``.

        ``conf.d`` отсутствует/нечитаем → ``unavailable`` (``unknown``);
        существующий пустой → ``empty``; нечитаемый файл → ``partial`` с
        ``failed_items``; остальные маршруты не теряются. Мусорные строки
        конфигов маршрутами не становятся (``core/caddy_parse``, §4.4).
        """
        now = datetime.now(UTC)
        if ctx is not None and ctx.remaining() <= 0:
            return SourceOutcome.unavailable(
                reason=_REASON_DEADLINE,
                failure_kind=FailureKind.TIMEOUT,
                observed_at=now,
            )
        conf_d = self._conf_d if self._conf_d is not None else self._config.caddy_conf_d
        try:
            exists = conf_d.exists()
        except OSError as exc:
            return SourceOutcome.unavailable(
                reason=f"conf.d нечитаем: {conf_d}: {exc}",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )
        if not exists:
            return SourceOutcome.unavailable(
                reason=f"conf.d не найден: {conf_d}",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )
        if not conf_d.is_dir():
            return SourceOutcome.unavailable(
                reason=f"conf.d не является каталогом: {conf_d}",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )
        try:
            caddy_files = sorted(conf_d.glob("*.caddy"))
        except OSError as exc:
            return SourceOutcome.unavailable(
                reason=f"conf.d нечитаем: {conf_d}: {exc}",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )
        if not caddy_files:
            return SourceOutcome.empty(data=[], observed_at=now)

        routes: list[CaddyRoute] = []
        failed: list[FailedItem] = []
        for caddy_file in caddy_files:
            if ctx is not None and ctx.expired():
                if routes or failed:
                    return SourceOutcome.partial(
                        data=routes,
                        reason=_REASON_DEADLINE,
                        failure_kind=FailureKind.TIMEOUT,
                        failed_items=tuple(failed),
                        observed_at=now,
                    )
                return SourceOutcome.unavailable(
                    reason=_REASON_DEADLINE,
                    failure_kind=FailureKind.TIMEOUT,
                    observed_at=now,
                )
            if not caddy_file.is_file():
                continue
            try:
                text = caddy_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                logger.debug("caddy parse skip %s: %s", caddy_file.name, exc)
                failed.append(
                    FailedItem(
                        item_id=caddy_file.name,
                        reason=f"{type(exc).__name__}: {exc}",
                        failure_kind=FailureKind.UNKNOWN,
                    )
                )
                continue
            routes.extend(replace(route, source_file=caddy_file) for route in caddy_parse.parse_caddy_text(text))

        if failed:
            names = ", ".join(item.item_id for item in failed)
            return SourceOutcome.partial(
                data=routes,
                reason=f"нечитаемые файлы conf.d: {names}",
                failure_kind=FailureKind.UNKNOWN,
                failed_items=tuple(failed),
                observed_at=now,
            )
        if not routes:
            return SourceOutcome.empty(data=[], observed_at=now)
        return SourceOutcome.success(routes, observed_at=now)
