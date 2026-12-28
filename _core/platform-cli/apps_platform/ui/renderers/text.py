"""Текстовый рендерер: ошибки §12.3 и экраны P2 (status/list/info).

Многострочный человекочитаемый текст на русском (§7.6). Печати нет — всё
возвращается в ``RenderedOut`` (ADR-003); в потоки пишет только ``cli.py``.

Экран ``platform2 status`` — §9.1 дословно по структуре:

1. шапка ``Платформа: N из M сервисов работают, K требуют внимания
   [<источники>, <Ns>]`` (§9.1; источники — короткие имена ``fs+docker+caddy+
   probe``);
2. таблица ``SERVICE / VIS / STATUS / ROUTING / URL`` (колонка URL — правило
   §4.4, только из манифеста);
3. блок ``Health`` с provenance (``Health (прямая проба, кэш Master; проверено
   8s назад)``), строки с маркерами ✔/✘ и историей Master; история показывает
   свой источник (``(master)``) и пометку ``устарело`` при ``history_stale``;
   ``not_configured`` / ``not_applicable`` — скобочной строкой (§9.1);
   причина ``unknown`` в статусах сервисов/health выводится полностью (M6/M7);
4. блок ``Problems (N)`` (маркер уровня: error ``✘``, warning ``⚠``, note
   ``–`` — §9.4);
5. ``Несобрано: <секция> (<причина>)`` — секции, которые не удалось загрузить
   (§8.1), не пропускаются молча;
6. одна строка подсказки: ``Сводка: … → platform2 diag validate`` при problems
   либо ``Следующий шаг: platform2 service logs <svc> --since 10m`` при health
   failing (US-O3; подсказка — текст, никогда не действие, §4).

Компактный режим (``platform2 status <SVC>`` — §4; ``UserPrefs.compact`` и
узкий терминал — §5.6): ``api: ● running, health ✔ ok, проверено только
что``; обзор — одна строка на сервис (NAME/VIS/STATUS/HEALTH/AGE), без длинных
URL-колонок. Узкий терминал переключает представление, но не обрезает колонки.

Маркеры/цвета/текст-дубли — таблица §3.1 (реализация — ``ui.widgets``):

===========  =========  ================  ======
Значение     Маркер     Текст-дубль       Цвет
===========  =========  ================  ======
running      ●          running           green
degraded     ◐          degraded          yellow
starting     ◔          starting          yellow
restarting   ◔          restarting        yellow
not_deployed ◇          not deployed      dim
exited       ○          exited            red
unhealthy    ✳          unhealthy         red
crash_loop   ✳          crash-loop        red
unknown      ?          unknown: <причина> dim
===========  =========  ================  ======

Health (Прил. D): ``✔ ok`` / ``✘ failing`` / ``? unknown: <причина>`` /
«не настроен» / «не применим — порт-сервис, TCP-проверка пройдена».

Канонический порядок секций — ``services, health, problems, resources,
backups`` (§6 tech spec P2). Инкрементальный режим TTY (§2 п.3 tech spec P2) —
``IncrementalStatus``/``IncrementalStatusRenderer`` (выбирается композицией по
TTY-политике, ADR-009 §1): секции по мере готовности в каноническом порядке,
финальная страница с шапкой — целиком; batch (non-TTY/``--json``) —
``render_status`` одним блоком (golden пишутся на нём). Цвет — только если
политика канала stdout включена (§12.1).
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar

from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CatalogEntry,
    Finding,
    HealthResult,
    HealthRow,
    HealthState,
    InfoReport,
    ResourceRow,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceStatusRow,
    StatusReport,
)
from apps_platform.ui import widgets
from apps_platform.ui.renderers import RenderedOut

if TYPE_CHECKING:
    from apps_platform.core.models import ObservationSource
    from apps_platform.ui.console import ColorPolicy

_RED = "\x1b[31m"
_DIM = "\x1b[2m"
_RESET = "\x1b[0m"

_T = TypeVar("_T")

#: Короткие имена источников для шапки ``[<источники>, <Ns>]`` (§9.1).
_SOURCE_SHORT: dict[ObservationSource, str] = {
    "filesystem": "fs",
    "docker": "docker",
    "caddy": "caddy",
    "master": "master",
    "direct_probe": "probe",
}

#: Человеческие имена источников для provenance блока Health (§9.1).
_SOURCE_HUMAN: dict[ObservationSource, str] = {
    "filesystem": "файлы",
    "docker": "docker",
    "caddy": "caddy",
    "master": "кэш Master",
    "direct_probe": "прямая проба",
}

#: Цвет маркера Finding по уровню (§9.1, §9.4).
_FINDING_COLOR: dict[str, str] = {"error": "red", "warning": "yellow", "note": "dim"}


def render_error(result: object, color_policy: ColorPolicy | None = None) -> RenderedOut:
    """``PlatformError`` → текст ошибки в stderr, пустой stdout.

    Структура по §12.3: «что произошло» — ``message`` (первый вопрос, включая
    «что CLI успел сделать», если это передано в message), «с каким объектом» —
    ``object``, «что проверить дальше» — ``hint`` строкой «Подсказка: …».
    Строки message после первой печатаются с отступом 2. ``color_policy`` —
    политика канала stderr; ``None`` → без цвета (дефолт в тестах).
    """
    if not isinstance(result, PlatformError):
        raise TypeError(f"текстовый рендерер ожидает PlatformError, получен: {type(result).__name__}")

    color = color_policy.stderr_colors() if color_policy is not None else False
    red = _RED if color else ""
    dim = _DIM if color else ""
    reset = _RESET if color else ""

    message_lines = result.message.splitlines() or [""]
    lines = [f"{red}✘ {message_lines[0]}{reset}"]
    lines.extend(f"  {line}" for line in message_lines[1:])
    if result.object is not None:
        lines.append(f"  Объект: {result.object}")
    if result.hint:
        hint_line = f"  Подсказка: {result.hint}"
        lines.append(f"{dim}{hint_line}{reset}" if color else hint_line)

    return RenderedOut(stderr="\n".join(lines) + "\n")


@dataclass(frozen=True)
class _Ctx:
    """Параметры текстового рендера: ширина, компактность, цвет, момент «сейчас»."""

    width: int
    compact: bool
    colors: bool
    now: datetime


def _make_ctx(*, width: int | None, compact: bool, color_policy: ColorPolicy | None, now: datetime | None) -> _Ctx:
    resolved = shutil.get_terminal_size().columns if width is None else width
    colors = color_policy.stdout_colors() if color_policy is not None else False
    return _Ctx(width=resolved, compact=compact, colors=colors, now=now or datetime.now(UTC))


def _canonical(sections: Mapping[str, SectionResult]) -> list[tuple[str, SectionResult]]:
    """Секции в каноническом порядке печати (§6 tech spec P2); неизвестные — в конце."""
    ordered = [(name, sections[name]) for name in widgets.CANONICAL_SECTIONS if name in sections]
    ordered += [(name, section) for name, section in sections.items() if name not in widgets.CANONICAL_SECTIONS]
    return ordered


def _section_findings(section: SectionResult) -> list[Finding]:
    """Findings секции: поле ``findings`` + ``Finding``-элементы ``data`` (§3.3, §10.4)."""
    findings = list(section.findings)
    if isinstance(section.data, list):
        for item in section.data:
            if isinstance(item, Finding) and item not in findings:
                findings.append(item)
    return findings


def _all_findings(sections: Mapping[str, SectionResult]) -> list[Finding]:
    """Все findings секций без дублей (порядок канонический)."""
    collected: list[Finding] = []
    for _, section in _canonical(sections):
        for finding in _section_findings(section):
            if finding not in collected:
                collected.append(finding)
    return collected


def _typed_rows(section: SectionResult | None, row_type: type[_T]) -> list[_T]:
    if section is None or not isinstance(section.data, list):
        return []
    return [row for row in section.data if isinstance(row, row_type)]


def _header_line(report: StatusReport) -> str:
    """Шапка §9.1: ``Платформа: N из M … K требуют внимания   [<источники>, <Ns>]``."""
    summary = report.summary
    if summary.services_total:
        verb = "работает" if summary.services_running == 1 else "работают"
        core = (
            f"{summary.services_running} из {summary.services_total} "
            f"{widgets.plural_ru(summary.services_total, 'сервиса', 'сервисов', 'сервисов')} {verb}"
        )
    else:
        core = "сервисов нет"
    if summary.attention:
        verb_attention = "требует" if summary.attention == 1 else "требуют"
        core = f"{core}, {summary.attention} {verb_attention} внимания"
    short = [_SOURCE_SHORT.get(source, str(source)) for source in report.sources]
    bracket = ", ".join([("+".join(short) if short else ""), widgets.format_elapsed(report.elapsed_s)])
    return f"Платформа: {core}   [{bracket}]"


def _table_fits(headers: list[str], rows: list[list[str]], width: int) -> bool:
    columns = [
        max(widgets.visible_len(headers[index]), *(widgets.visible_len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    return 2 + sum(columns) + 2 * (len(headers) - 1) <= width


def _compact_view(sections: Mapping[str, SectionResult], ctx: _Ctx) -> bool:
    """Компактное представление экрана (§5.6): флаг либо таблица не влезает в ширину."""
    if ctx.compact:
        return True
    rows = _typed_rows(sections.get("services"), ServiceStatusRow)
    if not rows:
        return False
    headers = ["SERVICE", "VIS", "STATUS", "ROUTING / URL"]
    table_rows = [
        [
            row.service.name,
            str(row.visibility.value),
            widgets.status_cell(row.state, colors=ctx.colors),
            row.routing_label,
        ]
        for row in rows
    ]
    return not _table_fits(headers, table_rows, ctx.width)


def _services_block(sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Таблица сервисов (§9.1) или компактные строки (§4/§5.6)."""
    rows = _typed_rows(sections.get("services"), ServiceStatusRow)
    if not rows:
        return []
    health_by_name = {row.service.name: row for row in _typed_rows(sections.get("health"), HealthRow)}
    if _compact_view(sections, ctx):
        return _services_compact(rows, health_by_name, ctx)
    headers = ["SERVICE", "VIS", "STATUS", "ROUTING / URL"]
    table_rows = [
        [
            row.service.name,
            str(row.visibility.value),
            widgets.status_cell(row.state, reason=row.reason, colors=ctx.colors),
            row.routing_label,
        ]
        for row in rows
    ]
    return widgets.render_table(headers, table_rows)


def _services_compact(rows: list[ServiceStatusRow], health_by_name: Mapping[str, HealthRow], ctx: _Ctx) -> list[str]:
    """Компактный обзор (§4): одна строка на сервис, без длинных URL-колонок."""

    def checked(health: HealthRow | None) -> bool:
        return health is not None and health.result.state in (HealthState.OK, HealthState.FAILING, HealthState.UNKNOWN)

    has_health = bool(health_by_name)
    has_age = any(checked(health) and health.result.observed_at is not None for health in health_by_name.values())
    headers = ["NAME", "VIS", "STATUS"]
    if has_health:
        headers.append("HEALTH")
    if has_age:
        headers.append("AGE")
    table_rows: list[list[str]] = []
    for row in rows:
        cells = [
            row.service.name,
            str(row.visibility.value),
            widgets.status_cell(row.state, reason=row.reason, colors=ctx.colors),
        ]
        health = health_by_name.get(row.service.name)
        if has_health:
            cell = ""
            if health is not None:
                result = health.result
                cell = f"health {widgets.health_cell(result.state, reason=result.reason, colors=ctx.colors)}"
                if result.history:
                    origin = result.history_source or result.source
                    cell += f", {result.history} ({origin.value})"
                    if result.history_stale:
                        cell += ", устарело"
            cells.append(cell)
        if has_age:
            age = ""
            if checked(health) and health is not None and health.result.observed_at is not None:
                age = widgets.format_age(widgets.age_seconds(ctx.now, health.result.observed_at))
            cells.append(age)
        table_rows.append(cells)
    return widgets.render_table(headers, table_rows)


def _health_header(section: SectionResult, ctx: _Ctx, rows: list[HealthRow]) -> str:
    """Шапка блока Health с provenance (§9.1): ``Health (прямая проба, кэш Master; проверено 8s назад)``."""
    sources: list[str] = []
    for observation in section.observations:
        human = _SOURCE_HUMAN.get(observation.source, str(observation.source))
        if human not in sources:
            sources.append(human)
    moments = [observation.observed_at for observation in section.observations]
    moments += [row.result.observed_at for row in rows if row.result.observed_at is not None]
    parts: list[str] = []
    if sources:
        parts.append(", ".join(sources))
    if moments:
        parts.append(f"проверено {widgets.format_age(widgets.age_seconds(ctx.now, max(moments)))}")
    if not parts:
        return "Health"
    return f"Health ({'; '.join(parts)})"


def _health_block(sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Блок Health (§9.1): строки с маркерами, историей и provenance; конфигурация — скобками.

    В компактном представлении (§4) health инлайнится в строки сервисов —
    отдельный блок не рисуется, если эти строки видны.
    """
    section = sections.get("health")
    rows = _typed_rows(section, HealthRow)
    if section is None or not rows:
        return []
    if _compact_view(sections, ctx) and _typed_rows(sections.get("services"), ServiceStatusRow):
        return []
    lines = [_health_header(section, ctx, rows)]
    regular_names = [
        row.service.name
        for row in rows
        if row.result.state not in (HealthState.NOT_CONFIGURED, HealthState.NOT_APPLICABLE)
    ]
    width = max((widgets.visible_len(name) for name in regular_names), default=0)
    for row in rows:
        state = row.result.state
        cell = widgets.health_cell(state, reason=row.result.reason, colors=ctx.colors)
        if state in (HealthState.NOT_CONFIGURED, HealthState.NOT_APPLICABLE):
            lines.append(f"  ({row.service.name}: health {cell})")
            continue
        line = f"  {row.service.name:<{width}}  {cell}"
        result: HealthResult = row.result
        if state is HealthState.FAILING and result.reason and result.reason not in cell:
            line += f": {result.reason}"
        stale_marked = False
        if result.stale:
            line += " [устарело]"
            stale_marked = True
        if result.history:
            origin = result.history_source or result.source
            line += f"   {result.history} ({origin.value})"
            if result.history_stale and not stale_marked:
                line += " [устарело]"
        if state is HealthState.FAILING and not ctx.compact:
            line += f"  → platform2 service logs {row.service.name} --since 10m"
        lines.append(line)
    return lines


def _problems_block(sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Блок Problems (§9.1): ``Problems (N)`` и строки ``<маркер> <сервис>: <текст>``."""
    section = sections.get("problems")
    findings = _all_findings(sections)
    if section is None and not findings:
        return []
    if section is not None and section.state is SectionState.UNAVAILABLE and not findings:
        return []
    lines = [f"Problems ({len(findings)})"]
    for finding in findings:
        marker = widgets.FINDING_MARKERS.get(finding.level.value, "•")
        who = finding.service.name if finding.service is not None else finding.object
        marker_text = widgets.paint(marker, _FINDING_COLOR.get(finding.level.value), enabled=ctx.colors)
        lines.append(f"  {marker_text} {who}: {finding.message}")
    return lines


_ColumnSpec = list[tuple[str, Callable[[_T], str | None]]]


def _optional_columns(rows: list[_T], spec: _ColumnSpec[_T]) -> _ColumnSpec[_T]:
    """Колонки рисуются только при наличии данных хотя бы в одной строке (§5.8, регрессия ⁶)."""
    return [(title, getter) for title, getter in spec if any(getter(row) is not None for row in rows)]


def _resources_block(sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Секция resources: память/логи/CPU/диск; пустые колонки не рисуются (⁵, ⁶)."""
    del ctx
    rows = _typed_rows(sections.get("resources"), ResourceRow)
    if not rows:
        return []

    def mem_cell(row: ResourceRow) -> str | None:
        if row.mem_usage is None:
            return None
        if row.mem_limit is None:
            return widgets.format_bytes(row.mem_usage)
        return f"{widgets.format_bytes(row.mem_usage)} / {widgets.format_bytes(row.mem_limit)}"

    spec: list[tuple[str, Callable[[ResourceRow], str | None]]] = [
        ("MEM", mem_cell),
        ("LOGS", lambda row: widgets.format_bytes(row.log_size) if row.log_size is not None else None),
        ("CPU", lambda row: f"{row.cpu_pct:.1f}%" if row.cpu_pct is not None else None),
        ("DISK", lambda row: widgets.format_bytes(row.disk) if row.disk is not None else None),
    ]
    headers = ["SERVICE", "CONTAINER"]
    getters: list[Callable[[ResourceRow], str | None]] = [lambda row: row.service.name, lambda row: row.container]
    for title, getter in _optional_columns(rows, spec):
        headers.append(title)
        getters.append(getter)
    table_rows = [[getter(row) or "" for getter in getters] for row in rows]
    return widgets.render_table(headers, table_rows)


def _backups_block(sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Секция backups: только заполненные колонки (§5.8, регрессия ⁶)."""
    del ctx
    rows = _typed_rows(sections.get("backups"), BackupRow)
    if not rows:
        return []
    spec: list[tuple[str, Callable[[BackupRow], str | None]]] = [
        ("SNAPSHOT", lambda row: row.snapshot_id),
        ("CREATED", lambda row: widgets.format_timestamp(row.created_at) if row.created_at is not None else None),
        ("AGE", lambda row: widgets.format_age(row.age_s) if row.age_s is not None else None),
        ("SIZE", lambda row: widgets.format_bytes(row.size) if row.size is not None else None),
    ]
    headers = ["SERVICE"]
    getters: list[Callable[[BackupRow], str | None]] = [lambda row: row.service.name]
    for title, getter in _optional_columns(rows, spec):
        headers.append(title)
        getters.append(getter)
    table_rows = [[getter(row) or "" for getter in getters] for row in rows]
    return widgets.render_table(headers, table_rows)


_SECTION_BUILDERS: dict[str, Callable[[Mapping[str, SectionResult], _Ctx], list[str]]] = {
    "services": _services_block,
    "health": _health_block,
    "problems": _problems_block,
    "resources": _resources_block,
    "backups": _backups_block,
}


def _section_block(name: str, sections: Mapping[str, SectionResult], ctx: _Ctx) -> list[str]:
    """Блок одной секции в каноническом экране; пустой список — секции нет или она пуста."""
    builder = _SECTION_BUILDERS.get(name)
    return builder(sections, ctx) if builder is not None else []


def _section_visible(name: str, sections: Mapping[str, SectionResult], ctx: _Ctx) -> bool:
    """Данные секции видны на экране (блоком или инлайном §4) — «Несобрано» не нужна."""
    if _section_block(name, sections, ctx):
        return True
    return (
        name == "health"
        and _compact_view(sections, ctx)
        and bool(_typed_rows(sections.get("services"), ServiceStatusRow))
    )


def _unavailable_line(name: str, section: SectionResult) -> str:
    """Строка «Несобрано: <секция> (<причина>)» (§8.1, §9.1)."""
    reason = next((observation.note for observation in section.observations if observation.note), None)
    return f"Несобрано: {name}" + (f" ({reason})" if reason else "")


def _hint_line(sections: Mapping[str, SectionResult], ctx: _Ctx) -> str | None:
    """Одна строка подсказки «Следующий шаг/Сводка» (§8, US-O3)."""
    findings = _all_findings(sections)
    failing = [row for row in _typed_rows(sections.get("health"), HealthRow) if row.result.state is HealthState.FAILING]
    problems_hint = None
    if findings:
        services = {finding.service.name if finding.service is not None else finding.object for finding in findings}
        problems_hint = (
            f"Сводка: {len(findings)} {widgets.plural_ru(len(findings), 'проблема', 'проблемы', 'проблем')} "
            f"у {len(services)} {widgets.plural_ru(len(services), 'сервиса', 'сервисов', 'сервисов')} "
            f"→ platform2 diag validate"
        )
    logs_hint = f"Следующий шаг: platform2 service logs {failing[0].service.name} --since 10m" if failing else None
    if ctx.compact:
        return logs_hint or problems_hint
    return problems_hint or logs_hint


def _single_line_block(report: StatusReport, ctx: _Ctx) -> list[str]:
    """Компактная строка одного сервиса (§4): ``api: ● running, health ✔ ok, проверено только что``."""
    rows = _typed_rows(report.sections.get("services"), ServiceStatusRow)
    health_rows = {row.service.name: row for row in _typed_rows(report.sections.get("health"), HealthRow)}
    name = report.scope[0].name if report.scope else (rows[0].service.name if rows else "")
    row = next((item for item in rows if item.service.name == name), rows[0] if rows else None)
    parts: list[str] = []
    if row is not None:
        parts.append(widgets.status_cell(row.state, reason=row.reason, colors=ctx.colors))
    health = health_rows.get(name)
    if health is not None:
        result = health.result
        parts.append(f"health {widgets.health_cell(result.state, reason=result.reason, colors=ctx.colors)}")
        if result.history:
            origin = result.history_source or result.source
            history = f"{result.history} ({origin.value})"
            if result.history_stale:
                history += " устарело"
            parts.append(history)
        if result.observed_at is not None:
            parts.append(f"проверено {widgets.format_age(widgets.age_seconds(ctx.now, result.observed_at))}")
    if not parts:
        return [name]
    return [f"{name}: {', '.join(parts)}"]


def _status_lines(report: StatusReport, ctx: _Ctx) -> list[str]:
    """Полный текст экрана status: шапка + блоки секций + «Несобрано» + подсказка."""
    single = bool(report.scope) and len(report.scope) == 1
    blocks: list[list[str]] = []
    if single:
        blocks.append(_single_line_block(report, ctx))
        for name, _ in _canonical(report.sections):
            if name in ("services", "health"):
                continue
            block = _section_block(name, report.sections, ctx)
            if block:
                blocks.append(block)
    else:
        for name, _ in _canonical(report.sections):
            block = _section_block(name, report.sections, ctx)
            if block:
                blocks.append(block)

    footer: list[str] = []
    for name, section in _canonical(report.sections):
        if section.state is SectionState.UNAVAILABLE or (
            section.state is not SectionState.COMPLETE and not _section_visible(name, report.sections, ctx)
        ):
            footer.append(_unavailable_line(name, section))
    hint = _hint_line(report.sections, ctx)
    if hint:
        footer.append(hint)

    lines: list[str] = []
    if not single:
        lines.extend([_header_line(report), ""])
    for block in blocks:
        lines.extend(block)
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    if footer:
        if lines:
            lines.append("")
        lines.extend(footer)
    return lines


def render_status(
    result: object,
    *,
    width: int | None = None,
    compact: bool = False,
    color_policy: ColorPolicy | None = None,
    now: datetime | None = None,
) -> RenderedOut:
    """``StatusReport`` → экран §9.1 одним блоком (batch: non-TTY/``--json``, golden).

    ``width`` — ширина терминала (``None`` → ``shutil.get_terminal_size``);
    ``compact`` — компактное представление (§5.6, ``UserPrefs.compact``); узкий
    терминал переключается сам, колонки не обрезаются. ``now`` — момент
    «сейчас» для возраста наблюдений (в тестах фиксируется).
    """
    if not isinstance(result, StatusReport):
        raise TypeError(f"текстовый рендерер ожидает StatusReport, получен: {type(result).__name__}")
    ctx = _make_ctx(width=width, compact=compact, color_policy=color_policy, now=now)
    return RenderedOut(stdout="\n".join(_status_lines(result, ctx)) + "\n")


class IncrementalStatus:
    """Инкрементальный рендер status в TTY (§2 п.3 tech spec P2).

    Секции печатаются по мере готовности в каноническом порядке
    (``services, health, problems, resources, backups``): готовая секция, чья
    очередь ещё не подошла, буферизуется. ``push`` возвращает последовательность
    готовых блоков (``RenderedOut`` на секцию); ``final`` — финальная страница
    §9.1 с шапкой целиком (для Rich Live). Batch-режим (non-TTY, ``--json``) —
    ``render_status`` одним блоком; golden-снапшоты пишутся на batch-рендере.
    """

    def __init__(
        self,
        *,
        width: int | None = None,
        compact: bool = False,
        color_policy: ColorPolicy | None = None,
        now: datetime | None = None,
        expected: Sequence[str] | None = None,
    ) -> None:
        """``expected`` — запрошенные секции (``--sections``): очередь ждёт только их.

        По умолчанию ожидаются все секции канонического порядка; секции вне
        канонического порядка печатаются сразу по готовности.
        """
        self._ctx = _make_ctx(width=width, compact=compact, color_policy=color_policy, now=now)
        self._pending: dict[str, SectionResult] = {}
        self._emitted: set[str] = set()
        known = set(expected) if expected is not None else set(widgets.CANONICAL_SECTIONS)
        self._order: list[str] = [name for name in widgets.CANONICAL_SECTIONS if name in known]

    def _emit(self, name: str) -> RenderedOut | None:
        section = self._pending[name]
        block = _section_block(name, self._pending, self._ctx)
        if not block:
            if section.state is not SectionState.UNAVAILABLE:
                return None
            block = [_unavailable_line(name, section)]
        return RenderedOut(stdout="\n".join([*block, ""]) + "\n")

    def push(self, name: str, section: SectionResult) -> tuple[RenderedOut, ...]:
        """Секция готова → блоки по каноническому порядку; пустой tuple — очередь ещё не подошла."""
        self._pending[name] = section
        if name not in self._order:
            # Неизвестная секция вне канонического порядка — сразу по готовности.
            self._emitted.add(name)
            chunk = self._emit(name)
            return (chunk,) if chunk is not None else ()
        ready: list[RenderedOut] = []
        for section_name in self._order:
            if section_name in self._emitted:
                continue
            if section_name not in self._pending:
                break
            self._emitted.add(section_name)
            chunk = self._emit(section_name)
            if chunk is not None:
                ready.append(chunk)
        return tuple(ready)

    def final(self, report: StatusReport) -> RenderedOut:
        """Финальная страница §9.1 с шапкой — отрисовывается целиком (Rich Live)."""
        ctx = _Ctx(width=self._ctx.width, compact=self._ctx.compact, colors=self._ctx.colors, now=self._ctx.now)
        return RenderedOut(stdout="\n".join(_status_lines(report, ctx)) + "\n")


class IncrementalStatusRenderer:
    """Рендерер ``StatusReport`` через :class:`IncrementalStatus` (интерактивный TTY).

    Выбирается композицией по TTY-политике (``cli._build_renderers``), а не
    командой: ``status`` получает готовый рендерер из ``Ctx.renderers``. В
    batch-режиме (non-TTY/``--json``) используется :func:`render_status`;
    интерактивный TTY (включая будущий ``--watch``) идёт через
    :class:`IncrementalStatus`. ``render`` возвращает финальную страницу
    целиком (``final``), ``stream`` отдаёт поток для пошаговых секций.
    """

    def __init__(
        self,
        *,
        width: int | None = None,
        compact: bool = False,
        color_policy: ColorPolicy | None = None,
        now: datetime | None = None,
    ) -> None:
        """Параметры рендера те же, что у :func:`render_status`/``IncrementalStatus``."""
        self._width = width
        self._compact = compact
        self._color_policy = color_policy
        self._now = now

    def stream(self, report: StatusReport) -> IncrementalStatus:
        """Поток секций для интерактивного ``--watch`` (ожидает секции отчёта)."""
        return IncrementalStatus(
            width=self._width,
            compact=self._compact,
            color_policy=self._color_policy,
            now=self._now,
            expected=tuple(report.sections),
        )

    def render(self, result: object) -> RenderedOut:
        """``StatusReport`` → финальная страница ``IncrementalStatus.final``."""
        if not isinstance(result, StatusReport):
            raise TypeError(f"инкрементальный рендерер ожидает StatusReport, получен: {type(result).__name__}")
        return self.stream(result).final(result)


def _routing_label(entry: CatalogEntry) -> str:
    """Метка колонки ROUTING каталога: тип маршрута; ``none`` — порт-сервис; ``—`` — неизвестно."""
    return widgets.routing_type_value(entry) or "—"


def render_catalog(
    result: object,
    *,
    width: int | None = None,
    compact: bool = False,
    color_policy: ColorPolicy | None = None,
) -> RenderedOut:
    """``ServiceCatalog`` → таблица каталога (§8: имя, VIS, роутинг, URL).

    Колонка URL — правило §4.4 (только из манифеста): URL, ``порт <N>``,
    «(порт-сервис, HTTP-роутинга нет)» или «URL отсутствует»; caddy в URL не
    участвует (регрессии ², ⁴). Узкий терминал/``compact`` — одна строка на
    сервис без обрезания колонок (§5.6).
    """
    if not isinstance(result, ServiceCatalog):
        raise TypeError(f"текстовый рендерер ожидает ServiceCatalog, получен: {type(result).__name__}")
    ctx = _make_ctx(width=width, compact=compact, color_policy=color_policy, now=None)
    entries = result.entries
    if not entries:
        return RenderedOut(stdout="Сервисы не найдены.\n")
    headers = ["NAME", "VIS", "ROUTING", "URL"]
    table_rows = [
        [entry.name, str(entry.visibility.value), _routing_label(entry), entry.routing_label] for entry in entries
    ]
    if ctx.compact or not _table_fits(headers, table_rows, ctx.width):
        lines = [f"  {entry.name} ({entry.visibility.value}) {entry.routing_label}" for entry in entries]
    else:
        lines = widgets.render_table(headers, table_rows)
    return RenderedOut(stdout="\n".join(lines) + "\n")


def render_info(
    result: object,
    *,
    width: int | None = None,
    compact: bool = False,
    color_policy: ColorPolicy | None = None,
) -> RenderedOut:
    """``InfoReport`` → сводка секциями: CLI / пути / зависимости / окружение (§8).

    Значения без источника не выводятся (§5.8, регрессия ⁶): пустые пути и
    колонки версий отсутствуют, а не ``?``. ``info`` — всегда отчёт, exit 0.
    Ширина/компактность на вывод не влияют: значения не обрезаются (§5.6).
    """
    del width, compact, color_policy
    if not isinstance(result, InfoReport):
        raise TypeError(f"текстовый рендерер ожидает InfoReport, получен: {type(result).__name__}")
    lines: list[str] = ["CLI", f"  версия: {result.cli_version}"]
    lines.append(f"  корень проекта: {result.project_root} ({result.project_root_source.value})")

    path_items = [
        ("ops-конфиг", result.paths.ops_config),
        ("user-конфиг", result.paths.user_config),
        ("кэш", result.paths.cache_dir),
        ("locks", result.paths.locks_dir),
        ("services", result.paths.services_root),
        ("core", result.paths.core_root),
        ("caddy conf.d", result.paths.caddy_conf_d),
    ]
    path_lines = [f"  {label}: {value}" for label, value in path_items if value is not None]
    if path_lines:
        lines.append("")
        lines.append("Пути")
        lines.extend(path_lines)

    if result.dependencies:
        lines.append("")
        lines.append("Зависимости")
        has_versions = any(dependency.version is not None for dependency in result.dependencies)
        headers = ["NAME"] + (["VERSION"] if has_versions else []) + ["STATUS"]
        table_rows: list[list[str]] = []
        for dependency in result.dependencies:
            if dependency.available:
                status = "доступен"
                if dependency.note:
                    status = f"{status} ({dependency.note})"
            elif dependency.note:
                status = f"недоступен ({dependency.note})"
            else:
                status = "недоступен"
            if not dependency.available and dependency.failure_kind is not None:
                status = f"{status}, {dependency.failure_kind.value}"
            cells = [dependency.name]
            if has_versions:
                cells.append(dependency.version or "—")
            cells.append(status)
            table_rows.append(cells)
        lines.extend(widgets.render_table(headers, table_rows))

    env_items = [
        ("NO_COLOR", widgets.yes_no(result.environment.no_color)),
        ("TERM", result.environment.term),
        ("PLATFORM_ENV", result.environment.platform_env),
        ("SSL_VERIFY", widgets.yes_no(result.environment.ssl_verify)),
        ("контейнер", widgets.yes_no(result.environment.containerized)),
    ]
    env_lines = [f"  {label}: {value}" for label, value in env_items if value is not None]
    if env_lines:
        lines.append("")
        lines.append("Окружение")
        lines.extend(env_lines)

    return RenderedOut(stdout="\n".join(lines) + "\n")
