"""Composition root platform-cli v2 (T8): общие опции, Ctx, boundary, entry.

Слой: внешний CLI-адаптер (tech spec §10.1). Модуль знает конкретные
адаптеры (``sources/``), реестр рендереров (``ui/``) и правила выхода
(exit-коды берёт из закрытого реестра ``core/errors.py``, §12.4). Печатает
только этот модуль: рендереры возвращают ``RenderedOut``, запись в потоки —
здесь (принцип §10.3).

Структура:

1. :class:`GlobalOpts` + :func:`extract_global_opts` — preprocessing argv:
   общие опции §7.4 (``--verbose --json --no-input --yes --no-color
   --project-dir PATH``) вырезаются **в любой позиции** — до и после
   подкоманды; ограничение Click/Typer обходится явно, как требует §7.4.
   ``--project-dir`` требует значение (``arg_missing``/``invalid_value``,
   exit 2) и не поглощает следующий флаг; ``--`` останавливает разбор.
   Остаток argv уходит в Typer без изменений.
2. :func:`create_app` — фабрика Typer-приложения: help §7.2, скрытые
   заглушки §7.5, никаких v1-команд. ``Ctx`` здесь **не** собирается.
3. :func:`build_ctx` — сборка зависимостей в ``Ctx`` (frozen): конфиг,
   8 адаптеров, ``DeadlinePolicy``, экземпляр :class:`RendererRegistry`.
   Реестр и регистраторы рендереров (``register_defaults`` + регистраторы
   ``service``/``platform_ops``/``status``) вызываются только в composition
   root (:func:`_build_renderers`), с ``GlobalOpts``/``AppConfig.user_prefs``;
   команды не импортируют и не мутируют глобальный реестр. Вызывается лениво
   в обработчиках команд, которым нужен контекст → ``platform2 --help`` и
   заглушки работают без ``.ops-config.yml``.
4. :func:`run_app` — exception boundary: ``PlatformError`` → рендер из
   реестра → запись каналов → exit-код из реестра; неожиданное исключение
   → ``wrap_unexpected`` (exit 1, traceback только при ``--verbose``);
   Ctrl-C/EOF → ``cancelled`` (exit 130); ошибки парсинга Typer → exit 2.
5. :func:`_fallback_emit` — минимальный фолбэк-рендер для ошибок, случившихся
   **до сборки реестра** (``main`` огибает весь пайплайн): тот же контракт
   каналов — JSON-ошибка в stdout, текст в stderr.

Каналы (§12.1/§12.2): JSON-ошибка — объект в **stdout**, текст ошибки —
в **stderr**; ``stdout`` рендерера → ``sys.stdout``, ``stderr`` → ``sys.stderr``.
Exit-коды берёт только boundary из реестра §12.4; ``sys.exit`` — только в
entry-обёртке (``[project.scripts]`` / ``raise SystemExit(main())``).
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

import typer
from typer import rich_utils

try:  # typer >= 0.16 вендорит click (typer._click); исключения Typer — свои.
    from typer._click.exceptions import ClickException, MissingParameter, UsageError
except ImportError:  # pragma: no cover — старый typer использует внешний click
    from click.exceptions import ClickException, MissingParameter, UsageError

from apps_platform.commands import legacy as legacy_commands
from apps_platform.commands import platform_ops as platform_ops_commands
from apps_platform.commands import service as service_commands
from apps_platform.commands import status as status_commands
from apps_platform.config import AppConfig, UserPrefs, load_user_prefs, make_app_config, resolve_project_root_source
from apps_platform.core.errors import PlatformError, cancelled, wrap_unexpected
from apps_platform.core.models import DeadlinePolicy, ProjectRootSource
from apps_platform.core.ports import (
    CacheStore,
    CaddyReader,
    DockerReader,
    HealthProber,
    Journal,
    LockManager,
    MasterGateway,
    ServiceDiscovery,
)
from apps_platform.ui.console import ColorPolicy, colors_enabled
from apps_platform.ui.renderers import RenderedOut, RendererRegistry, RenderFormat, register_defaults

__all__ = [
    "Ctx",
    "GlobalOpts",
    "build_ctx",
    "create_app",
    "emit",
    "extract_global_opts",
    "main",
    "run_app",
]

#: Общие булевы опции §7.4: токен → поле :class:`GlobalOpts` (позиция любая).
_BOOL_OPT_TOKENS: Final[dict[str, str]] = {
    "--verbose": "verbose",
    "--json": "json",
    "--no-input": "no_input",
    "--yes": "yes",
    "--no-color": "no_color",
}

#: Общая опция со значением §7.4 (значение поглощается из argv).
_PROJECT_DIR_OPT: Final[str] = "--project-dir"

#: Имя поля ``Ctx`` → порт из закрытого списка 8 (ADR-002; tech spec §4).
_ADAPTER_PORTS: Final[dict[str, type]] = {
    "discovery": ServiceDiscovery,
    "docker": DockerReader,
    "caddy": CaddyReader,
    "master": MasterGateway,
    "prober": HealthProber,
    "locks": LockManager,
    "cache": CacheStore,
    "journal": Journal,
}


@dataclass(frozen=True)
class GlobalOpts:
    """Общие опции всех команд (§7.4), извлечённые до Typer.

    Поля: verbose (logging DEBUG), json (формат вывода/ошибок), no_input
    (запрет prompt'ов), yes (пропуск подтверждений), no_color (отключение
    цвета), project_dir (авторитарный уровень резолвинга корня, §11.1).
    ``--json`` подразумевает ``--no-input`` (§12.5) — выставляется в
    :func:`extract_global_opts`.
    """

    verbose: bool = False
    json: bool = False
    no_input: bool = False
    yes: bool = False
    no_color: bool = False
    project_dir: Path | None = None


def _parse_global_opts(argv: list[str]) -> tuple[GlobalOpts, list[str], PlatformError | None]:
    """Разобрать общие опции §7.4 и вернуть ``(opts, остаток, ошибка)``.

    Ошибка ``--project-dir`` не прерывает разбор: оставшиеся булевы флаги
    (``--json``/``--verbose``/…) извлекаются, чтобы boundary отрендерил
    ошибку в запрошенном формате (``--json`` не поглощается как путь и
    продолжает действовать, ADR-009 §2). ``--`` останавливает разбор: всё
    после него — позиционные значения для Typer, а не общие опции.
    """
    verbose = json_out = no_input = yes = no_color = False
    project_dir: Path | None = None
    error: PlatformError | None = None
    remainder: list[str] = []

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            remainder.extend(argv[index:])
            break
        flag_field = _BOOL_OPT_TOKENS.get(arg)
        if flag_field is not None:
            if flag_field == "verbose":
                verbose = True
            elif flag_field == "json":
                json_out = True
            elif flag_field == "no_input":
                no_input = True
            elif flag_field == "yes":
                yes = True
            else:
                no_color = True
            index += 1
            continue
        if arg == _PROJECT_DIR_OPT:
            candidate = argv[index + 1] if index + 1 < len(argv) else None
            if candidate is None:
                if error is None:
                    error = PlatformError(
                        code="arg_missing",
                        message="Опция --project-dir требует значение пути.",
                        object=_PROJECT_DIR_OPT,
                    )
                index += 1
                continue
            if candidate.startswith("-"):
                if error is None:
                    error = PlatformError(
                        code="arg_missing",
                        message=(
                            f"Опция --project-dir требует значение пути; вместо значения передана опция {candidate!r}."
                        ),
                        object=_PROJECT_DIR_OPT,
                    )
                # Флаг не поглощается: следующая итерация разберёт его как опцию.
                index += 1
                continue
            project_dir = Path(candidate)
            index += 2
            continue
        if arg.startswith(f"{_PROJECT_DIR_OPT}="):
            raw_value = arg.split("=", 1)[1]
            if not raw_value:
                if error is None:
                    error = PlatformError(
                        code="invalid_value",
                        message="Опция --project-dir= требует непустое значение пути.",
                        object=_PROJECT_DIR_OPT,
                    )
                index += 1
                continue
            project_dir = Path(raw_value)
            index += 1
            continue
        remainder.append(arg)
        index += 1

    opts = GlobalOpts(
        verbose=verbose,
        json=json_out,
        no_input=no_input or json_out,  # --json implies --no-input (§12.5)
        yes=yes,
        no_color=no_color,
        project_dir=project_dir,
    )
    return opts, remainder, error


def extract_global_opts(argv: list[str]) -> tuple[GlobalOpts, list[str]]:
    """Извлекает общие опции §7.4 из argv — чистая функция, без Typer.

    Предобработка argv (tech spec §6): общие опции работают **в любой
    позиции** (``platform2 --json deploy api`` и ``platform2 deploy api
    --json`` эквивалентны) — ограничение Click/Typer обходится явно (§7.4).

    Вырезаются: ``--verbose``, ``--json``, ``--no-input``, ``--yes``,
    ``--no-color``, ``--project-dir PATH`` и ``--project-dir=PATH``.
    ``--json`` → ``no_input=True`` (§12.5). ``--project-dir`` требует
    непустое значение и не поглощает следующий флаг: конец argv или
    значение, начинающееся с ``-`` (включая ``--json``), →
    ``PlatformError(arg_missing)``; пустое ``--project-dir=`` →
    ``PlatformError(invalid_value)`` (ADR-009 §2; exit 2 у обоих кодов).
    Несуществующий каталог проверяется позже, на резолве корня
    (``config.resolve_project_root`` → ``invalid_value``).

    Не трогает: неизвестные опции и позиционные аргументы — их разбирает
    Typer (неизвестная опция → exit 2). Разделитель ``--`` останавливает
    разбор: он и всё после него остаются в остатке как позиционные значения
    и не превращаются в общие опции.

    Raises:
        PlatformError: ``arg_missing`` — у ``--project-dir`` нет значения;
            ``invalid_value`` — пустое значение ``--project-dir=``.

    Возвращает ``(opts, остаток argv для Typer)``; порядок остатка сохранён.
    """
    opts, remainder, error = _parse_global_opts(argv)
    if error is not None:
        raise error
    return opts, remainder


@dataclass(frozen=True)
class Ctx:
    """Контекст команды: конфиг + 8 адаптеров + реестр рендереров (ADR-002).

    Frozen (§10.5): собирается один раз в :func:`build_ctx` и передаётся
    явно в каждый use case; тесты подменяют порты через конструктор
    (``adapters=``/``renderers=``), а не патчи имён (принцип §10.6).
    """

    config: AppConfig
    root: Path
    project_root_source: ProjectRootSource
    deadline_policy: DeadlinePolicy
    discovery: ServiceDiscovery
    docker: DockerReader
    caddy: CaddyReader
    master: MasterGateway
    prober: HealthProber
    locks: LockManager
    cache: CacheStore
    journal: Journal
    renderers: RendererRegistry
    global_opts: GlobalOpts


def _default_adapters(config: AppConfig) -> dict[str, object]:
    """Конкретные адаптеры из ``sources/`` с обязательным ``AppConfig`` (ADR-007 §1).

    Ленивый импорт: ``platform2 --help`` и заглушки контекст не используют.
    Один и тот же ``AppConfig`` (уже резолвленный в :func:`build_ctx`)
    передаётся конструктором во все 8 адаптеров — адаптеры не вызывают
    ``make_app_config`` и не читают env корня.
    """
    from apps_platform.sources.cache import CacheAdapter
    from apps_platform.sources.caddy import CaddyAdapter
    from apps_platform.sources.docker import DockerAdapter
    from apps_platform.sources.filesystem import FilesystemDiscovery
    from apps_platform.sources.journal import JournalAdapter
    from apps_platform.sources.locks import LocksManager
    from apps_platform.sources.master import MasterAdapter
    from apps_platform.sources.probe import ProbeAdapter

    return {
        "discovery": FilesystemDiscovery(config),
        "docker": DockerAdapter(config),
        "caddy": CaddyAdapter(config),
        "master": MasterAdapter(config),
        "prober": ProbeAdapter(config),
        "locks": LocksManager(config),
        "cache": CacheAdapter(config),
        "journal": JournalAdapter(config),
    }


def _configure_typer_colors(opts: GlobalOpts) -> None:
    """Привести цвета help/ошибок Typer к политике §12.1 (:class:`ColorPolicy`).

    Typer (``typer.rich_utils``, 0.29.3) на этапе импорта ставит
    ``FORCE_TERMINAL=True``, если в env есть ``GITHUB_ACTIONS``/
    ``FORCE_COLOR``/``PY_COLORS``, — в GitHub Actions help рендерится с ANSI
    даже в пайп, вопреки политике «только TTY + нет NO_COLOR/TERM=dumb/
    --no-color». ``_get_rich_console()`` читает модульные ``FORCE_TERMINAL``
    и ``COLOR_SYSTEM`` при каждом рендере, поэтому перезапись здесь (до
    рендера) достаточна; ``_TYPER_FORCE_DISABLE_TERMINAL`` читается только
    при импорте и постфактум не действует.

    Вызывается в :func:`create_app` и :func:`run_app` — обоих путях до
    рендера help/ошибок Typer (реальный entrypoint и in-process CliRunner).
    """
    enabled = colors_enabled(sys.stdout, no_color=opts.no_color)
    rich_utils.FORCE_TERMINAL = enabled
    rich_utils.COLOR_SYSTEM = "auto" if enabled else None


def _stdout_is_tty(policy: ColorPolicy) -> bool:
    """TTY-политика канала stdout (без учёта цвета): интерактивный вывод или пайп.

    Нужна композиции для выбора ``IncrementalStatus`` у ``status`` (ADR-009 §1):
    ``NO_COLOR``/``TERM=dumb`` гасят цвет, но не интерактивность; не-TTY
    (пайп/файл) и неоткрытый поток → ``False``.
    """
    stream = sys.stdout if policy.stdout is None else policy.stdout
    isatty = getattr(stream, "isatty", None)
    if isatty is None:
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def _build_renderers(opts: GlobalOpts, *, prefs: UserPrefs | None = None) -> RendererRegistry:
    """Собрать экземплярный реестр рендереров запуска (composition root, ADR-009 §1).

    Единственное место вызова ``register_defaults(...)`` и регистраторов команд
    (``service``/``platform_ops``/``status``). Формат — из ``--json``
    (``GlobalOpts``); ``ColorPolicy`` — из ``--no-color`` + TTY/NO_COLOR-политики
    каналов; ``compact`` — из ``AppConfig.user_prefs.compact``; ``width=None`` —
    авто-ширина терминала (``shutil.get_terminal_size`` в рендерере). Для
    интерактивного TTY (text) ``status`` получает ``IncrementalStatusRenderer``,
    non-TTY/``--json`` — batch-рендер; выбор делает композиция, не команда.

    ``prefs=None`` — boundary до сборки ``Ctx`` (``run_app``): preferences
    читаются из user config (:func:`load_user_prefs`, ops-конфиг не нужен —
    ``--help`` работает без него). ``build_ctx`` передаёт уже резолвленный
    ``config.user_prefs``, чтобы конфиг читался один раз.

    Возвращает новый экземпляр :class:`RendererRegistry`; два контекста с
    разными ``--json``/``compact`` не влияют друг на друга.
    """
    active_prefs = prefs if prefs is not None else load_user_prefs()
    fmt: RenderFormat = "json" if opts.json else "text"
    color_policy = ColorPolicy(no_color=opts.no_color)
    registry = RendererRegistry()
    register_defaults(
        registry,
        fmt=fmt,
        color_policy=color_policy,
        width=None,
        compact=active_prefs.compact,
    )
    service_commands.register_renderers(
        registry,
        fmt=fmt,
        color_policy=color_policy,
        width=None,
        compact=active_prefs.compact,
    )
    platform_ops_commands.register_renderers(
        registry,
        fmt=fmt,
        color_policy=color_policy,
        width=None,
        compact=active_prefs.compact,
    )
    status_commands.register_renderers(
        registry,
        fmt=fmt,
        color_policy=color_policy,
        width=None,
        compact=active_prefs.compact,
        interactive=fmt == "text" and _stdout_is_tty(color_policy),
    )
    return registry


def build_ctx(
    opts: GlobalOpts,
    *,
    renderers: RendererRegistry | None = None,
    adapters: Mapping[str, object] | None = None,
    system_config_paths: Sequence[Path] | None = None,
    lenient: bool = False,
) -> Ctx:
    """Сборка ``Ctx`` — единственный place, знающий concrete adapters (ADR-002).

    Composition root P1: резолвинг корня/ops-конфига идёт через
    ``config.make_app_config`` (§11.1; ``system_config_paths=()`` в тестах
    отключает системных кандидатов), ``DeadlinePolicy`` — из
    ``user_prefs.deadline_s`` (§8.2), реестр рендереров — новый экземпляр
    :class:`RendererRegistry` из :func:`_build_renderers` (``GlobalOpts`` +
    ``config.user_prefs``; ошибки P1: text → stderr / json → stdout, compact
    status — из prefs). Один и тот же объект ``AppConfig`` (с резолвленными
    ``services_root``/``core_root``/``caddy_conf_d``/... путями) передаётся во
    все 8 адаптеров (ADR-007 §1).

    Вызывается **лениво** — в обработчиках команд, которым нужен контекст,
    а не при импорте/создании app: ``platform2 --help`` и заглушки работают
    без ``.ops-config.yml``.

    Тестовая подмена через конструктор (принцип §10.6, без патчей):

    - ``adapters`` — переопределение адаптеров по именам полей ``Ctx``
      (остальные берутся из ``sources/``); каждое значение обязано
      реализовать свой порт;
    - ``renderers`` — готовый экземпляр :class:`RendererRegistry` вместо
      собранного :func:`_build_renderers` (должен содержать ``PlatformError``).

    Args:
        lenient: деградация ``config_not_found`` (exit 3) в пустой ops-конфиг —
            для ``info`` (матрица §9: ФС для отчёта опциональна, команда
            **всегда** exit 0). Остальные ошибки конфигурации не гасятся.

    Raises:
        AssertionError: неизвестное имя адаптера, адаптер не проходит
            isinstance по порту или в реестре нет рендерера
            ``PlatformError`` (ошибка сборки, а не рантайма, §5).
        PlatformError: ``config_not_found`` (exit 3) и прочие ошибки
            конфигурации из ``config.py`` (без ``lenient``).
    """
    if lenient:
        try:
            config = make_app_config(opts.project_dir, system_config_paths=system_config_paths)
        except PlatformError as exc:
            if exc.code != "config_not_found":
                raise
            config = make_app_config(opts.project_dir, ops_config={}, system_config_paths=system_config_paths)
    else:
        config = make_app_config(opts.project_dir, system_config_paths=system_config_paths)

    active_adapters = _default_adapters(config)
    if adapters:
        unknown = sorted(set(adapters) - set(_ADAPTER_PORTS))
        if unknown:
            raise AssertionError(f"неизвестные адаптеры: {', '.join(unknown)}; допустимые: {', '.join(_ADAPTER_PORTS)}")
        active_adapters.update(adapters)

    for field_name, port in _ADAPTER_PORTS.items():
        adapter = active_adapters[field_name]
        if not isinstance(adapter, port):
            raise AssertionError(f"адаптер поля {field_name!r} не реализует порт {port.__name__}")

    if renderers is not None and not isinstance(renderers, RendererRegistry):
        raise AssertionError("renderers должен быть экземпляром RendererRegistry (composition-owned, ADR-009 §1)")
    active_renderers = _build_renderers(opts, prefs=config.user_prefs) if renderers is None else renderers
    if PlatformError not in active_renderers:
        raise AssertionError("нет рендерера для PlatformError: boundary не сможет вывести ошибку (tech spec §5)")

    return Ctx(
        config=config,
        root=config.root,
        project_root_source=resolve_project_root_source(opts.project_dir, system_config_paths=system_config_paths),
        deadline_policy=DeadlinePolicy(budget_s=config.user_prefs.deadline_s),
        discovery=cast(ServiceDiscovery, active_adapters["discovery"]),
        docker=cast(DockerReader, active_adapters["docker"]),
        caddy=cast(CaddyReader, active_adapters["caddy"]),
        master=cast(MasterGateway, active_adapters["master"]),
        prober=cast(HealthProber, active_adapters["prober"]),
        locks=cast(LockManager, active_adapters["locks"]),
        cache=cast(CacheStore, active_adapters["cache"]),
        journal=cast(Journal, active_adapters["journal"]),
        renderers=active_renderers,
        global_opts=opts,
    )


def create_app(opts: GlobalOpts | None = None) -> typer.Typer:
    """Фабрика Typer-приложения v2: help §7.2 + заглушки §7.5 + команды P2.

    ``Ctx`` здесь не собирается (см. :func:`build_ctx`): приложение создаётся
    до извлечения контекста, поэтому ``--help`` и заглушки не читают
    конфигурацию. Обработчики команд получают ``Ctx`` ленивой фабрикой
    ``make_ctx``, замыкающейся на общие опции ``opts`` (паттерн
    ``tests/fixtures/boundary_cli.py``); без ``opts`` — дефолт (``--help``).
    ``platform2 status`` (T9) получает ``opts`` напрямую и берёт дефолтные
    ``GlobalOpts`` при ``opts=None``.

    Регистрация команд аддитивна поверх заглушек §7.5: настоящие команды
    (``status`` T9, ``service``/``info`` T10) регистрируются **после** заглушек
    (поздняя регистрация Typer перезаписывает одноимённую раннюю).
    """
    active_opts = opts if opts is not None else GlobalOpts()
    _configure_typer_colors(active_opts)
    app = typer.Typer(
        name="platform",
        help="Управление платформой: status, info, service, diag, backup, proxy (§7.2).",
        add_completion=False,
        # §7.4: -h эквивалентен --help (T11); Typer 0.26 не принимает
        # help_option_names напрямую — контекстная настройка Click.
        context_settings={"help_option_names": ["-h", "--help"]},
    )
    # Скрытые заглушки старых плоских команд (§7.5) — 9 штук, в help не видны.
    legacy_commands.register(app)
    # Команды P2: status (T9), service list — офлайн-каталог (T10), info — сводка (T10).
    status_commands.register(app, opts)
    service_commands.register(app, make_ctx=lambda: build_ctx(active_opts))
    platform_ops_commands.register(app, make_ctx=lambda: build_ctx(active_opts, lenient=True))
    return app


def _print_traceback(error: PlatformError) -> None:
    """Traceback в stderr — только при ``--verbose`` (§12.3), только stderr.

    Корень цепочки — ``cause`` (если задан, печатается его traceback, включая
    chaining «The above exception…»), иначе сам ``PlatformError``. Если у
    корня нет стека (исключение сконструировано, но не бросалось) — печатать
    нечего, строка его сообщения уже есть в тексте ошибки.
    """
    root = error.cause if error.cause is not None else error
    if root.__traceback__ is None:
        return
    traceback.print_exception(type(root), root, root.__traceback__, file=sys.stderr)


def emit(rendered: RenderedOut) -> None:
    """Записать ``RenderedOut`` в каналы (§12.1): печатает только этот модуль.

    ``stdout`` рендерера → ``sys.stdout`` (данные/JSON-успех/JSON-ошибка),
    ``stderr`` → ``sys.stderr`` (человеко-текст ошибок); пустая строка —
    канал не пишется. Используется boundary и обработчиками команд (ADR-003:
    use case и рендереры не делают print).
    """
    if rendered.stdout:
        sys.stdout.write(rendered.stdout)
        sys.stdout.flush()
    if rendered.stderr:
        sys.stderr.write(rendered.stderr)
        sys.stderr.flush()


def _emit_error(error: PlatformError, registry: RendererRegistry, opts: GlobalOpts) -> int:
    """Рендерит ошибку в каналах и возвращает exit-код из реестра §12.4.

    JSON (``--json``) → объект в stdout (§12.2); текст → в stderr (§12.1).
    Traceback — только ``--verbose``, только stderr, через ``cause`` (§12.3);
    для ``cancelled`` (Ctrl-C, exit 130) traceback не печатается никогда —
    прерывание не является инцидентом для отладки (§12.5).
    """
    emit(registry.get(PlatformError).render(error))
    if opts.verbose and error.code != "cancelled":
        _print_traceback(error)
    return error.exit_code


def _fallback_emit(error: PlatformError, opts: GlobalOpts) -> int:
    """Минимальный фолбэк-рендер boundary до сборки реестра рендереров (T9).

    ``main`` огибает весь пайплайн (extract → logging → ``create_app`` →
    ``run_app``): если реестр ещё не собран (или его сборка/рендер упала),
    контракт каналов всё равно соблюдается — JSON-ошибка (``--json``) —
    объект ``{schema_version, error}`` в **stdout** (§12.2), текст — в
    **stderr** (§12.1); traceback — только при ``--verbose``. Exit-код —
    по-прежнему из реестра §12.4 (``error.exit_code``).

    Тот же формат, что у рендереров ``ui/renderers/``: первая строка message
    с маркером ``✘``, последующие — с отступом, затем «Объект:»/«Подсказка:».
    """
    if opts.json:
        sys.stdout.write(json.dumps(error.to_json(), ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        message_lines = error.message.splitlines() or [""]
        lines = [f"✘ {message_lines[0]}"]
        lines.extend(f"  {line}" for line in message_lines[1:])
        if error.object is not None:
            lines.append(f"  Объект: {error.object}")
        if error.hint:
            lines.append(f"  Подсказка: {error.hint}")
        sys.stderr.write("\n".join(lines) + "\n")
        sys.stderr.flush()
    if opts.verbose and error.code != "cancelled":
        _print_traceback(error)
    return error.exit_code


def run_app(app: typer.Typer, argv: Sequence[str], opts: GlobalOpts) -> int:
    """Exception boundary: единственное место exit-кодов приложения (T9).

    Вызывает приложение в не-standalone режиме (Typer возвращает код
    ``Exit``/``--help`` вместо ``sys.exit``) и классифицирует исключения:

    - ``PlatformError`` (и его подклассы, в т.ч. заглушки §7.5) → рендер из
      реестра по типу → каналы → ``exit_code`` из реестра §12.4;
    - ошибки парсинга Typer/Click → ``arg_missing``/``invalid_value`` (exit 2);
    - неожиданное исключение → ``wrap_unexpected`` (exit 1; traceback только
      при ``--verbose``);
    - ``Abort``/``KeyboardInterrupt`` → ``cancelled`` (exit 130, без traceback);
      Typer (его переопределённый ``main`` в ``typer.core``) гасит
      ``KeyboardInterrupt`` **внутри** команды и возвращает ``Exit(130)``
      как int-результат — такой результат классифицируется как ``cancelled``
      (иначе Ctrl-C давал бы 130 молча, без сообщения в канал);
    - ``SystemExit`` (EPIPE и подобное) → его код.

    Возвращает exit-код, сам не завершает процесс: ``sys.exit`` вызывает
    только entry-обёртка (``[project.scripts]``/``SystemExit(main())``).
    Никаких ``try/except`` в командах — классификация только здесь.
    Успешный результат use case (не ``int``) рендерится по типу из реестра
    (ADR-003) и записывается в каналы, выход — 0 (``list``/``info``, T10).

    Exceptions, случившиеся **до** сборки реестра (в ``_build_renderers``)
    или внутри обработчиков, уходят в fallback-boundary :func:`main`.
    """
    _configure_typer_colors(opts)
    registry = _build_renderers(opts)
    try:
        command = typer.main.get_command(app)
        result = command(args=list(argv), standalone_mode=False)
    except PlatformError as exc:
        return _emit_error(exc, registry, opts)
    except UsageError as exc:
        code = "arg_missing" if isinstance(exc, MissingParameter) else "invalid_value"
        return _emit_error(PlatformError(code=code, message=exc.format_message(), cause=exc), registry, opts)
    except ClickException as exc:
        return _emit_error(wrap_unexpected(exc), registry, opts)
    except (typer.Abort, KeyboardInterrupt):
        return _emit_error(cancelled(), registry, opts)
    except SystemExit as exc:
        exit_code = exc.code
        return exit_code if isinstance(exit_code, int) else (0 if exit_code is None else 1)
    except Exception as exc:
        return _emit_error(wrap_unexpected(exc), registry, opts)

    if isinstance(result, int) and not isinstance(result, bool):
        if result == 130:
            # Typer гасит KeyboardInterrupt внутри команды → Exit(130) как
            # int-результат (см. докстринг): классифицируем как Ctrl-C, чтобы
            # cancelled попал в канал, а не завершился молча (§12.5).
            return _emit_error(cancelled(), registry, opts)
        return result
    if result is None or isinstance(result, bool):
        return 0
    # Успешный результат use case: рендер по типу из реестра (ADR-003) → каналы.
    # Отсутствие рендера → AssertionError из RendererRegistry.get (ошибка сборки).
    emit(registry.get(type(result)).render(result))
    return 0


def _configure_logging(*, verbose: bool) -> None:
    """Logging CLI: WARNING по умолчанию, DEBUG при ``--verbose``.

    Уровень root-логгера выставляется явно: ``basicConfig`` — no-op, если
    handlers уже добавлены (pytest, embedding).
    """
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s: %(message)s")
    logging.getLogger().setLevel(level)
    # Сторонние библиотеки не должны спамить при --verbose.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    """Точка входа ``platform2`` (``pyproject [project.scripts]``).

    Порядок: извлечь общие опции §7.4 (до Typer — формат ошибок известен) →
    logging по ``--verbose`` → приложение + boundary :func:`run_app`.
    Ошибка валидации argv из :func:`extract_global_opts` (``arg_missing``/
    ``invalid_value``, exit 2) рендерится через :func:`_fallback_emit` с уже
    разобранными булевыми флагами: ``--project-dir --json`` не поглощает
    ``--json``, поэтому ошибка уходит JSON-объектом в stdout.

    ``main`` — внешний контур boundary: всё, что вышло **из** ``run_app``
    (сборка реестра/приложения, сбой в обработчике ошибки), проходит тот же
    контракт через :func:`_fallback_emit`: ``PlatformError`` → его ``exit_code``,
    ``KeyboardInterrupt``/``Abort`` → ``cancelled`` (130), прочее →
    ``wrap_unexpected`` (1); JSON → stdout, текст → traceback → stderr.

    Возвращает exit-код (console-script обёртка передаёт его в ``sys.exit``).
    """
    raw = list(sys.argv[1:]) if argv is None else list(argv)
    opts = GlobalOpts()  # значение-заглушка, если даже extract упал
    try:
        opts, remainder, parse_error = _parse_global_opts(raw)
        if parse_error is not None:
            return _fallback_emit(parse_error, opts)
        _configure_logging(verbose=opts.verbose)
        return run_app(create_app(opts), remainder, opts)
    except PlatformError as exc:
        return _fallback_emit(exc, opts)
    except (typer.Abort, KeyboardInterrupt):
        return _fallback_emit(cancelled(), opts)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) and not isinstance(code, bool) else (0 if code is None else 1)
    except Exception as exc:
        return _fallback_emit(wrap_unexpected(exc), opts)


if __name__ == "__main__":
    raise SystemExit(main())
