"""Виджеты вывода: статус-маркеры Прил. D, таблицы, форматы значений (T11).

Таблица статусов §3.1 tech spec P2 (дословно). Машинные значения — только в
``core/models.py``; маркер, текст-дубль и цвет — презентация этого модуля:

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

Health (Прил. D): ``ok`` → ``✔ ok`` (green), ``failing`` → ``✘ failing`` (red),
``unknown`` → ``? unknown: <причина>`` (dim; причина обязательна, §5.2),
``not_configured`` → «не настроен» (в строке — ``(name: health не настроен)``,
§9.1), ``not_applicable`` → «не применим — порт-сервис, TCP-проверка пройдена».
Цвет никогда не единственный носитель смысла (§5.6):
текст-дубль присутствует всегда; ANSI добавляется только при включённом цвете
(§12.1: ``NO_COLOR`` / ``TERM=dumb`` / ``--no-color`` / non-TTY — без цвета).

Канонический порядок секций status (§6 tech spec P2):
:data:`CANONICAL_SECTIONS` — ``services, health, problems, resources, backups``.

Колонки таблиц рисуются только при наличии данных хотя бы в одной строке
(§5.8, регрессия §11.6.3⁶: никаких ``Available: ?``); содержимое ячеек не
обрезается — узкий терминал переключает рендер в компактный режим (§5.6).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime

from apps_platform.core.models import CatalogEntry, HealthState, ServiceState

__all__ = [
    "CANONICAL_SECTIONS",
    "HEALTH_STATE_TEXT",
    "NO_HTTP_LABEL",
    "NO_URL_LABEL",
    "SERVICE_STATE_TEXT",
    "format_age",
    "format_bytes",
    "format_elapsed",
    "format_iso",
    "format_timestamp",
    "health_cell",
    "paint",
    "plural_ru",
    "render_table",
    "routing_type_value",
    "status_cell",
    "visible_len",
    "yes_no",
]

#: Канонический порядок секций status: печать всегда в нём (§6 tech spec P2).
CANONICAL_SECTIONS: tuple[str, ...] = ("services", "health", "problems", "resources", "backups")

#: Маркер уровня Finding (§9.1/§9.4 спеки): error — ``✘``, note — ``–``.
FINDING_MARKERS = {"error": "✘", "warning": "⚠", "note": "–"}

#: ANSI-цвета §3.1; ключи используются таблицами стилей ниже.
_COLORS = {
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "red": "\x1b[31m",
    "dim": "\x1b[2m",
}
_RESET = "\x1b[0m"

#: Колонка URL для ``routing: none`` (§4.4, регрессия ⁴) — текст дословно.
NO_HTTP_LABEL = "(порт-сервис, HTTP-роутинга нет)"
#: Колонка URL, когда URL по манифесту отсутствует (§4.4).
NO_URL_LABEL = "URL отсутствует"

#: Текст-дубли статусов сервиса (§3.1): машинное значение → человеко-текст.
SERVICE_STATE_TEXT: dict[ServiceState, str] = {
    ServiceState.RUNNING: "running",
    ServiceState.DEGRADED: "degraded",
    ServiceState.STARTING: "starting",
    ServiceState.RESTARTING: "restarting",
    ServiceState.NOT_DEPLOYED: "not deployed",
    ServiceState.EXITED: "exited",
    ServiceState.UNHEALTHY: "unhealthy",
    ServiceState.CRASH_LOOP: "crash-loop",
    ServiceState.UNKNOWN: "unknown",
}

#: Маркеры статусов сервиса (§3.1, Прил. D).
SERVICE_STATE_MARKER: dict[ServiceState, str] = {
    ServiceState.RUNNING: "●",
    ServiceState.DEGRADED: "◐",
    ServiceState.STARTING: "◔",
    ServiceState.RESTARTING: "◔",
    ServiceState.NOT_DEPLOYED: "◇",
    ServiceState.EXITED: "○",
    ServiceState.UNHEALTHY: "✳",
    ServiceState.CRASH_LOOP: "✳",
    ServiceState.UNKNOWN: "?",
}

#: Цвета статусов сервиса (§3.1).
SERVICE_STATE_COLOR: dict[ServiceState, str] = {
    ServiceState.RUNNING: "green",
    ServiceState.DEGRADED: "yellow",
    ServiceState.STARTING: "yellow",
    ServiceState.RESTARTING: "yellow",
    ServiceState.NOT_DEPLOYED: "dim",
    ServiceState.EXITED: "red",
    ServiceState.UNHEALTHY: "red",
    ServiceState.CRASH_LOOP: "red",
    ServiceState.UNKNOWN: "dim",
}

#: Health (Прил. D): состояние → (маркер, текст-дубль, цвет).
HEALTH_STATE_TEXT: dict[HealthState, str] = {
    HealthState.OK: "ok",
    HealthState.FAILING: "failing",
    HealthState.UNKNOWN: "unknown",
    HealthState.NOT_CONFIGURED: "не настроен",
    HealthState.NOT_APPLICABLE: "не применим — порт-сервис, TCP-проверка пройдена",
}

HEALTH_STATE_MARKER: dict[HealthState, str] = {
    HealthState.OK: "✔",
    HealthState.FAILING: "✘",
    HealthState.UNKNOWN: "?",
    HealthState.NOT_CONFIGURED: "–",
    HealthState.NOT_APPLICABLE: "–",
}

HEALTH_STATE_COLOR: dict[HealthState, str] = {
    HealthState.OK: "green",
    HealthState.FAILING: "red",
    HealthState.UNKNOWN: "dim",
    HealthState.NOT_CONFIGURED: "dim",
    HealthState.NOT_APPLICABLE: "dim",
}

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def visible_len(text: str) -> int:
    """Длина строки без ANSI-кодов (для выравнивания колонок)."""
    return len(_ANSI_RE.sub("", text))


def paint(text: str, color: str | None, *, enabled: bool) -> str:
    """Обернуть текст ANSI-цветом; ``enabled=False`` или неизвестный цвет — как есть."""
    if not enabled or color is None or color not in _COLORS:
        return text
    return f"{_COLORS[color]}{text}{_RESET}"


def status_cell(state: ServiceState, *, reason: str | None = None, colors: bool = False) -> str:
    """Ячейка STATUS: маркер + текст-дубль §3.1 (``● running``, ``? unknown: …``).

    ``reason`` используется только для ``unknown`` (§3.1: ``unknown: <причина>``).
    """
    marker = SERVICE_STATE_MARKER[state]
    text = SERVICE_STATE_TEXT[state]
    if state is ServiceState.UNKNOWN and reason:
        text = f"{text}: {reason}"
    cell = f"{marker} {text}"
    return paint(cell, SERVICE_STATE_COLOR[state], enabled=colors)


def health_cell(state: HealthState, *, reason: str | None = None, colors: bool = False) -> str:
    """Ячейка health: маркер + текст-дубль Прил. D (``✔ ok``, ``? unknown: …``).

    ``not_configured``/``not_applicable`` — факт конфигурации, без маркера
    ``✔``/``✘``; ``unknown`` всегда несёт ``reason`` (§5.2).
    """
    if state in (HealthState.NOT_CONFIGURED, HealthState.NOT_APPLICABLE):
        return paint(HEALTH_STATE_TEXT[state], HEALTH_STATE_COLOR[state], enabled=colors)
    marker = HEALTH_STATE_MARKER[state]
    text = HEALTH_STATE_TEXT[state]
    if state is HealthState.UNKNOWN and reason:
        text = f"{text}: {reason}"
    cell = f"{marker} {text}"
    return paint(cell, HEALTH_STATE_COLOR[state], enabled=colors)


def routing_type_value(entry: CatalogEntry) -> str | None:
    """Машинный тип маршрута записи каталога (JSON §7): тип первой записи / ``none`` / ``None``.

    ``routing: none`` распознаётся по метке колонки URL (§4.4): модель
    ``CatalogEntry`` не различает «забытое поле routing» и ``routing: none``
    иначе, кроме текста колонки. Неизвестно → ``None`` (поле не выдумываем,
    §5.8).
    """
    if entry.routes:
        return entry.routes[0].type.value
    if entry.routing_label == NO_HTTP_LABEL:
        return "none"
    return None


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, indent: int = 2, gap: int = 2) -> list[str]:
    """Таблица без рамок: шапка + строки, колонки по max-ширине ячеек (gap — 2).

    Последняя колонка не добивается пробелами (нет хвостовых пробелов).
    Содержимое не обрезается; ANSI-коды не участвуют в ширине.
    """
    if not headers:
        return []
    columns = len(headers)
    widths = [visible_len(headers[index]) for index in range(columns)]
    for row in rows:
        for index in range(min(columns, len(row))):
            widths[index] = max(widths[index], visible_len(row[index]))

    def line(cells: Sequence[str]) -> str:
        padded: list[str] = []
        for index in range(columns):
            cell = cells[index] if index < len(cells) else ""
            if index == columns - 1:
                padded.append(cell)
            else:
                padded.append(cell + " " * (widths[index] - visible_len(cell) + gap))
        return " " * indent + "".join(padded).rstrip()

    return [line(headers), *(line(row) for row in rows)]


def format_elapsed(seconds: float) -> str:
    """Длительность сбора: ``1.4s`` (§7.6, §9.1)."""
    return f"{seconds:.1f}s"


def format_age(seconds: float) -> str:
    """Возраст наблюдения: ``только что`` / ``8s назад`` / ``12 мин назад`` (§4, §7.6)."""
    if seconds < 5:
        return "только что"
    if seconds < 60:
        return f"{int(seconds)}s назад"
    if seconds < 3600:
        return f"{int(seconds // 60)} мин назад"
    if seconds < 86400:
        return f"{int(seconds // 3600)} ч назад"
    return f"{int(seconds // 86400)} д назад"


def age_seconds(now: datetime, observed_at: datetime) -> float:
    """Возраст наблюдения в секундах (неотрицательный)."""
    return max(0.0, (now - observed_at).total_seconds())


def format_timestamp(dt: datetime) -> str:
    """Момент времени в человеко-формате: ``2026-10-06 12:00`` (UTC)."""
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def format_iso(dt: datetime) -> str:
    """Timestamp в JSON: ISO-8601 UTC со секундами и ``Z`` (§7.6)."""
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def format_bytes(size: int) -> str:
    """Размер в байтах: ``512 B`` / ``84.2 MiB`` / ``1.1 GiB``."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def plural_ru(count: int, one: str, few: str, many: str) -> str:
    """Русская форма множественного числа: ``1 проблема`` / ``2 проблемы`` / ``5 проблем``."""
    if count % 10 == 1 and count % 100 != 11:
        return one
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return few
    return many


def yes_no(flag: bool) -> str:
    """Булево значение человеку (§7.6): ``да`` / ``нет``."""
    return "да" if flag else "нет"
