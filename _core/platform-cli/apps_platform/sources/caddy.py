"""Адаптер порта ``CaddyReader``: маршруты из ``conf.d/*.caddy`` (T5, P2).

Чистый разбор текста — :mod:`apps_platform.core.caddy_parse` (перенос логики
``caddy_parser``, §10.5); этот модуль только читает файлы и проставляет
``source_file`` — разделение pure/IO (§10.5). Каталог маршрутов —
``<root>/<core_path>/caddy/conf.d`` по ops-конфигу (``core_path``, дефолт
``_core``); тесты передают каталог явно (``conf_d``). URL из маршрутов не
вычисляются никогда (правило §4.4: колонка URL только из манифеста).

Деградация (матрица §11.2): недоступность источника не бросается наружу —
отсутствие каталога ``conf.d``, отказ резолвинга конфига или нечитаемый файл
дают пустой/частичный список; причина оформляется ``Observation`` на уровне
use case («причина — не здесь»). Порядок файлов — по имени (детерминизм).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from apps_platform.config import AppConfig, make_app_config
from apps_platform.core import caddy_parse
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import CaddyRoute

logger = logging.getLogger(__name__)

#: Каталог Caddy внутри core-каталога проекта (ops-конфиг ``core_path``).
CADDY_DIRNAME = "caddy"
#: Подкаталог сгенерированных маршрутов (пишет master, читает Caddy).
CONF_D_DIRNAME = "conf.d"


class CaddyAdapter:
    """Адаптер порта ``CaddyReader`` (T5): маршруты ``conf.d/*.caddy``.

    Контракт §5.1: ``routes()`` → ``list[CaddyRoute]`` с ``source_file``.
    ``config``/``conf_d`` можно не передавать (``isinstance``-проверки порта):
    тогда ``AppConfig`` резолвится лениво при первом вызове (``make_app_config()``),
    а его отказ деградирует в пустой список — как и отсутствие ``conf.d``.
    """

    def __init__(self, config: AppConfig | None = None, *, conf_d: Path | None = None) -> None:
        """Адаптер с явным ``AppConfig`` и/или каталогом ``conf.d`` (тесты подменяют обе границы)."""
        self._config = config
        self._conf_d = conf_d

    def routes(self) -> list[CaddyRoute]:
        """Все маршруты ``conf.d/*.caddy`` как ``CaddyRoute`` с ``source_file``.

        Каталог отсутствует или источник недоступен → ``[]``; нечитаемый файл
        пропускается (как в v1) — остальные маршруты не теряются. Мусорные
        строки конфигов маршрутами не становятся (``core/caddy_parse``, §4.4).
        """
        conf_d = self._conf_d if self._conf_d is not None else self._resolve_conf_d()
        if conf_d is None or not conf_d.is_dir():
            return []
        routes: list[CaddyRoute] = []
        for caddy_file in sorted(conf_d.glob("*.caddy")):
            if not caddy_file.is_file():
                continue
            try:
                text = caddy_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                logger.debug("caddy parse skip %s: %s", caddy_file.name, exc)
                continue
            routes.extend(replace(route, source_file=caddy_file) for route in caddy_parse.parse_caddy_text(text))
        return routes

    def _resolve_conf_d(self) -> Path | None:
        """Каталог ``conf.d`` по ops-конфигу; отказ конфига — как отсутствие источника."""
        try:
            config = self._config if self._config is not None else make_app_config()
        except PlatformError as exc:
            logger.debug("caddy routes unavailable: %s", exc)
            return None
        core_path = str(config.ops_config.get("core_path", "_core"))
        return config.root / core_path / CADDY_DIRNAME / CONF_D_DIRNAME
