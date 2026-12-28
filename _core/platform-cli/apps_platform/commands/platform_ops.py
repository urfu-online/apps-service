"""Команда ``platform2 info`` — единственная сводка окружения (T10, P2; F14).

Пара «тонкий Typer-обработчик + use case» (§5.2 tech spec P2):

- :class:`InfoUseCase` — отчёт ``InfoReport``: версия CLI, project root с
  источником резолвинга (``flag|env|marker|config|cwd``), пути ops-config /
  user config / кэша / lock'ов, зависимости (Docker Engine — T4, Caddy —
  наличие/читаемость ``conf.d`` §4.7 без парсинга маршрутов (T5), Master — T7)
  и факты окружения. Это **единственное** место сводки версий (F14).
- ``info`` — **всегда exit 0** (матрица §9): недоступность/несовместимость
  зависимостей попадает в отчёт (``note``), но не в exit-код. Обязательных
  источников нет; ``Ctx`` собирается в lenient-режиме (без ops-конфига тоже).
- Рендер (text/json, схема §7) — чистые функции без печати, временно живут
  здесь до переноса в ``ui/renderers`` (T11); запись в потоки — только
  ``cli.py`` (ADR-003).

Ошибки аргументов (``--project-dir``/``OPS_PROJECT_ROOT`` не являются
директорией) остаются ``invalid_value`` (exit 2, §12.4) — это ошибки вызова,
а не деградация источников.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import typer

from apps_platform import __version__
from apps_platform.config import AppConfig, _user_config_path
from apps_platform.core.models import (
    DependencyStatus,
    EnvironmentFacts,
    ExecutionContext,
    FailureKind,
    InfoPaths,
    InfoReport,
    MasterInfo,
)
from apps_platform.ui.renderers import RenderedOut, RendererRegistry

if TYPE_CHECKING:
    from apps_platform.cli import Ctx
    from apps_platform.ui.console import ColorPolicy

#: Формат рендера info (см. ``ui.renderers.RenderFormat``).
InfoFormat = Literal["text", "json"]


def info_paths(root: Path, *, config: AppConfig | None = None) -> InfoPaths:
    """Пути окружения info (§3.3, §7): где лежат конфиги/кэш/lock'и.

    ``ops_config`` — первый кандидат поиска §11.1 (``OPS_CONFIG_PATH`` >
    ``<root>/.ops-config.yml``); ``user_config`` — §8.2; ``cache_dir`` —
    ``${XDG_CACHE_HOME:-~/.cache}/platform`` (product-design §10);
    ``locks_dir`` — ``.platform-locks/`` в корне проекта (§13.4, Q9(a));
    ``services_root``/``core_root``/``caddy_conf_d`` — резолвленные пути
    ``AppConfig`` (§3.3.6).

    При переданном ``config`` значения ``user_config``/``cache_dir``/
    ``locks_dir`` и корни берутся из уже резолвленного ``AppConfig``
    (ADR-007 §1), чтобы info и адаптеры показывали одни и те же пути.
    """
    ops_config_env = os.environ.get("OPS_CONFIG_PATH")
    ops_config = Path(ops_config_env) if ops_config_env else root / ".ops-config.yml"
    if config is not None:
        return InfoPaths(
            ops_config=ops_config,
            user_config=config.user_config_path,
            cache_dir=config.cache_dir,
            locks_dir=config.locks_dir,
            services_root=config.services_root,
            core_root=config.core_root,
            caddy_conf_d=config.caddy_conf_d,
        )
    core_root = root / "_core"
    return InfoPaths(
        ops_config=ops_config,
        user_config=_user_config_path(),
        cache_dir=(Path(xdg_cache) if (xdg_cache := os.environ.get("XDG_CACHE_HOME")) else Path.home() / ".cache")
        / "platform",
        locks_dir=root / ".platform-locks",
        services_root=root / "services",
        core_root=core_root,
        caddy_conf_d=core_root / "caddy" / "conf.d",
    )


def environment_facts(*, no_color: bool, ssl_verify: bool) -> EnvironmentFacts:
    """Факты окружения (§3.3): NO_COLOR/TERM/PLATFORM_ENV/ssl_verify/контейнер.

    ``no_color`` — итоговое «вывод без цвета»: флаг ``--no-color`` либо
    присутствие ``NO_COLOR`` в env (§12.1). ``containerized`` — стандартный
    маркер запуска в контейнере ``/.dockerenv`` (§11.5).
    """
    return EnvironmentFacts(
        no_color=no_color or "NO_COLOR" in os.environ,
        term=os.environ.get("TERM") or None,
        platform_env=os.environ.get("PLATFORM_ENV") or None,
        ssl_verify=ssl_verify,
        containerized=Path("/.dockerenv").exists(),
    )


def caddy_status(root: Path, *, core_path: str = "_core", conf_d: Path | None = None) -> DependencyStatus:
    """Caddy для info (§4.7): только наличие/читаемость ``conf.d``, без маршрутов.

    ``conf_d`` — готовый путь из ``AppConfig.caddy_conf_d`` (приоритетнее
    ``root/core_path``); парсинг маршрутов — задача T5 и здесь не требуется.
    Версия Caddy без бинарника/админ-API не определяется — поле ``version``
    остаётся пустым (§5.8: ничего не выдумываем).
    """
    conf_d = conf_d if conf_d is not None else root / core_path / "caddy" / "conf.d"
    if not conf_d.exists():
        return DependencyStatus(
            name="caddy",
            available=False,
            note=f"Каталог conf.d отсутствует: {conf_d}",
            failure_kind=FailureKind.UNKNOWN,
        )
    if not conf_d.is_dir():
        return DependencyStatus(
            name="caddy",
            available=False,
            note=f"conf.d не является каталогом: {conf_d}",
            failure_kind=FailureKind.UNKNOWN,
        )
    try:
        next(conf_d.iterdir(), None)
    except OSError as exc:
        return DependencyStatus(
            name="caddy",
            available=False,
            note=f"Каталог conf.d не читается: {exc}",
            failure_kind=FailureKind.UNKNOWN,
        )
    return DependencyStatus(name="caddy", available=True)


def master_status(info: MasterInfo) -> DependencyStatus:
    """Статус Master как зависимости info: причина/классификация — в отчёте, не в exit."""
    return DependencyStatus(
        name="master",
        available=info.available,
        version=info.version,
        note=info.note,
        failure_kind=info.failure_kind,
        http_status=info.http_status,
    )


class InfoUseCase:
    """Сводка окружения ``platform2 info`` (§4.7, F14): без вывода, всегда exit 0.

    Порты (``docker``/``master``) приходят из ``Ctx``; отказ любого источника
    деградирует в ``DependencyStatus(note=…)`` (§11.2), исключений зависимости
    не бросают (T4/T7).
    """

    def __init__(self, ctx: Ctx) -> None:
        """Use case над собранным ``Ctx`` (в т.ч. lenient-сборка без ops-конфига)."""
        self._ctx = ctx

    def run(self) -> InfoReport:
        """Собрать ``InfoReport``: CLI / пути / зависимости / окружение."""
        ctx = self._ctx
        # ADR-007 §4: контекст создаётся в начале use case до любых FS/I/O.
        exec_ctx = ExecutionContext(deadline=ctx.deadline_policy.new_deadline())
        core_path = str(ctx.config.ops_config.get("core_path", "_core"))
        return InfoReport(
            cli_version=__version__,
            project_root=ctx.root,
            project_root_source=ctx.project_root_source,
            paths=info_paths(ctx.root, config=ctx.config),
            dependencies=[
                ctx.docker.engine_info(),
                caddy_status(ctx.root, core_path=core_path, conf_d=ctx.config.caddy_conf_d),
                master_status(ctx.master.info(exec_ctx)),
            ],
            environment=environment_facts(no_color=ctx.global_opts.no_color, ssl_verify=ctx.config.ssl_verify),
        )


# --- JSON-схема §7 (чистые функции; сериализатор — ADR-003 п.3) ------------


def _path_str(path: Path | None) -> str | None:
    return path.as_posix() if path is not None else None


def info_to_json(result: InfoReport) -> dict[str, object]:
    """``InfoReport`` → dict схемы §7 (корень-объект, ``schema_version: 1``).

    У зависимости всегда есть ``name``/``version``/``available`` (``version``
    может быть ``null`` — версия неизвестна); ``note`` выводится только когда
    есть (§5.8); аддитивно выводятся ``failure_kind``/``http_status`` и
    резолвленные ``AppConfig``-пути ``services_root``/``core_root``/
    ``caddy_conf_d`` (§3.3.6, schema_version=1).
    """
    dependencies: list[dict[str, object]] = []
    for dep in result.dependencies:
        item: dict[str, object] = {
            "name": dep.name,
            "version": dep.version,
            "available": dep.available,
        }
        if dep.note is not None:
            item["note"] = dep.note
        if dep.failure_kind is not None:
            item["failure_kind"] = dep.failure_kind.value
        if dep.http_status is not None:
            item["http_status"] = dep.http_status
        dependencies.append(item)
    return {
        "schema_version": 1,
        "cli_version": result.cli_version,
        "project_root": result.project_root.as_posix(),
        "project_root_source": result.project_root_source.value,
        "paths": {
            "ops_config": _path_str(result.paths.ops_config),
            "user_config": _path_str(result.paths.user_config),
            "cache_dir": _path_str(result.paths.cache_dir),
            "locks_dir": _path_str(result.paths.locks_dir),
            "services_root": _path_str(result.paths.services_root),
            "core_root": _path_str(result.paths.core_root),
            "caddy_conf_d": _path_str(result.paths.caddy_conf_d),
        },
        "dependencies": dependencies,
        "environment": {
            "no_color": result.environment.no_color,
            "term": result.environment.term,
            "platform_env": result.environment.platform_env,
            "ssl_verify": result.environment.ssl_verify,
            "containerized": result.environment.containerized,
        },
    }


# --- Рендер (чистые функции → RenderedOut; печатает только cli.py, ADR-003) -

_SOURCE_LABELS: dict[str, str] = {
    "flag": "--project-dir",
    "env": "OPS_PROJECT_ROOT",
    "marker": "маркер .ops-root",
    "config": "системный конфиг",
    "cwd": "текущая директория",
}


def render_info_text(result: InfoReport) -> RenderedOut:
    """Сводка секциями (§8): CLI / Пути / Зависимости / Окружение; без цвета."""
    env = result.environment
    source_label = _SOURCE_LABELS[result.project_root_source.value]
    lines = [
        "CLI",
        f"  версия:       {result.cli_version}",
        f"  project root: {result.project_root.as_posix()} ({source_label})",
        "",
        "Пути",
        f"  ops-конфиг:   {_path_str(result.paths.ops_config) or '—'}",
        f"  user config:  {_path_str(result.paths.user_config) or '—'}",
        f"  кэш:          {_path_str(result.paths.cache_dir) or '—'}",
        f"  locks:        {_path_str(result.paths.locks_dir) or '—'}",
        f"  services:     {_path_str(result.paths.services_root) or '—'}",
        f"  core:         {_path_str(result.paths.core_root) or '—'}",
        f"  caddy conf.d: {_path_str(result.paths.caddy_conf_d) or '—'}",
        "",
        "Зависимости",
    ]
    for dep in result.dependencies:
        if dep.available:
            version = f" {dep.version}" if dep.version else ""
            detail = f"доступен{version}"
            if dep.note:
                detail = f"{detail} ({dep.note})"
        else:
            detail = dep.note or "недоступен"
            if dep.failure_kind is not None:
                detail = f"{detail} [{dep.failure_kind.value}]"
        lines.append(f"  {dep.name:<12} {detail}")
    lines.extend(
        [
            "",
            "Окружение",
            f"  NO_COLOR:     {'включён' if env.no_color else 'выключен'}",
            f"  TERM:         {env.term or 'не задана'}",
            f"  PLATFORM_ENV: {env.platform_env or 'не задана'}",
            f"  ssl_verify:   {'включён' if env.ssl_verify else 'выключен'}",
            f"  контейнер:    {'да' if env.containerized else 'нет'}",
        ]
    )
    return RenderedOut(stdout="\n".join(lines) + "\n")


def render_info_json(result: InfoReport) -> RenderedOut:
    """``--json``: объект схемы §7 в stdout; human-текста в stdout нет (§12.2)."""
    return RenderedOut(stdout=json.dumps(info_to_json(result), ensure_ascii=False) + "\n")


def render_info(result: object, *, fmt: InfoFormat = "text") -> RenderedOut:
    """Диспетчеризация формата info; ``result`` обязан быть ``InfoReport``."""
    if not isinstance(result, InfoReport):
        raise TypeError(f"рендер info ожидает InfoReport, получен: {type(result).__name__}")
    return render_info_json(result) if fmt == "json" else render_info_text(result)


def register_renderers(
    registry: RendererRegistry,
    *,
    fmt: InfoFormat = "text",
    color_policy: ColorPolicy | None = None,
    width: int | None = None,
    compact: bool = False,
) -> None:
    """Зарегистрировать рендер ``InfoReport`` в переданном реестре (composition root).

    Глобального реестра нет: экземпляр ``registry`` создаёт
    ``cli._build_renderers``/``build_ctx`` и передаёт сюда; команда не
    импортирует и не мутирует глобальное состояние. ``color_policy``/
    ``width``/``compact`` принимаются для единой точки применения
    ``UserPrefs``/``--json``/``--no-color`` (вывод info от них не зависит —
    параметры зарезервированы контрактом композиции).
    """
    del color_policy, width, compact
    registry.register(InfoReport, partial(render_info, fmt=fmt))


# --- Typer-обработчик + регистрация (тонкий; правила — в use case) ---------


def _make_info_command(make_ctx: Callable[[], Ctx]) -> Callable[[], InfoReport]:
    """Обработчик ``info``: сборка lenient-Ctx → use case → результат (без print)."""

    def info() -> InfoReport:
        """Единственная сводка окружения: версии, корень, пути, зависимости (F14).

        Всегда завершается с кодом 0: недоступные зависимости описаны в
        отчёте, а не в exit-коде (§11.2).
        """
        return InfoUseCase(make_ctx()).run()

    return info


def register(app: typer.Typer, *, make_ctx: Callable[[], Ctx]) -> None:
    """Регистрирует команду ``info`` на верхнем уровне (F1, A3).

    ``make_ctx`` — ленивая фабрика ``Ctx`` из composition root (``cli.py``);
    для ``info`` она собирает контекст в lenient-режиме (работает и без
    ops-конфига — матрица §9: ФС для info опциональна).
    """
    app.command(
        "info",
        epilog="Примеры: platform2 info · platform2 info --json",
    )(_make_info_command(make_ctx))
