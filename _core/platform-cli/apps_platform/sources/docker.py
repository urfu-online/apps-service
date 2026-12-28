"""Адаптер ``DockerReader`` (T4): пакетный сбор фактов Docker.

Реализация порта ``DockerReader`` (контракт §4.3/ADR-007 §2):
``container_facts(ctx)`` / ``service_stats(matches, ctx)`` / ``engine_info``.
Сбор — subprocess argv-массивами с timeout (§12, N7); чистые парсеры вывода
docker живут в ``core/docker_parse.py`` (§10.5: перенос логики
``service_inspection`` без правок v1-файла).

Контракт исходов (ADR-007 §2, §3.3.3):

- ``container_facts(ctx)`` — ``ps`` + один ``inspect`` **без stats** →
  ``SourceOutcome[list[ContainerFact]]`` (отказ stats не уничтожает факты;
  stats собирается отдельным ``service_stats``);
- ``service_stats(matches, ctx)`` — свежий ``docker stats`` →
  ``SourceOutcome[list[ResourceRow]]``;
- ``engine_info()`` — ``DependencyStatus`` (отчёт ``info``, всегда exit 0).

Формат JSON-вывода (находка приёмки yoga): ``--format json`` понимают свежие
Docker CLI, а CLI 20.10 печатает литерал ``json``. Для ``version`` fallback —
универсальный ``--format '{{json .}}'`` (быстрый и на старом CLI). Для ``ps``
fallback ``{{json .}}`` на стенде занимает 20–31 с и не укладывается в
deadline — вместо него быстрый ``docker ps -a -q`` (строки ID, строгая
валидация в ``parse_ps_ids``) и далее обычный ``docker inspect`` по ID;
``stats`` изначально вызывает ``{{json .}}``. Fallback только при
неразобранном выводе; транспортные отказы не повторяются.

Деградация §11.2 (матрица): для ``status``/``info`` docker — опциональный
источник. Недоступность docker (нет бинаря/прав/демона/timeout/испорченный
вывод) в outcome-методах → ``SourceOutcome.unavailable`` с причиной и
``failure_kind`` (``timeout`` для таймаута, иначе ``unknown``), без traceback;
``engine_info()`` никогда не бросает при недоступном docker. Нулевой остаток
``ExecutionContext`` → ``unavailable(failure_kind=timeout)`` без вызова
subprocess. ``PermissionError`` (доступ к docker.sock/CLI) классифицируется как
typed отказ зависимости (T3.8, ADR-009 §4): наружу не выходит — в
outcome-методах это ``unavailable``/``partial`` (M4) с причиной
``permission denied ...``, в ``engine_info()`` — ``DependencyStatus(
available=False, failure_kind=unknown, note="permission denied ...")``;
``PlatformError(docker_unavailable)`` — только для обязательных Docker-команд.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, TypeVar

from apps_platform.config import AppConfig
from apps_platform.core import docker_parse
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    ContainerFact,
    DependencyStatus,
    ExecutionContext,
    FailedItem,
    FailureKind,
    ResourceRow,
    ServiceMatch,
    SourceOutcome,
)

#: Бюджет времени на один subprocess-вызов docker (сек; паритет v1 ``DOCKER_TIMEOUT``).
DOCKER_TIMEOUT: Final[float] = 10.0

#: Причина отказа при нулевом остатке бюджета (ADR-007 §4).
_REASON_DEADLINE: Final[str] = "deadline expired"

#: Причина отказа при ``PermissionError`` (docker.sock/CLI): фиксированный текст
#: без путей и секретов; содержит ``permission denied`` (T3.8, ADR-009 §4).
_REASON_PERMISSION_DENIED: Final[str] = "Docker недоступен: permission denied (нет прав на доступ к docker.sock/CLI)."

#: Подменяемая граница subprocess: тесты передают fake-runner через конструктор.
Runner = Callable[..., subprocess.CompletedProcess[str]]

#: Результат разбора JSON-вывода docker (``_docker_json``).
_ParseResult = TypeVar("_ParseResult")

#: Кандидаты ``--format`` для ``docker version``: ``json`` (новый Docker CLI)
#: и универсальный ``{{json .}}`` (поддерживается и старым CLI 20.10,
#: печатающим литерал ``json``, и новым; на стенде этот fallback быстрый).
#: Для ``ps`` fallback другой — быстрый ``docker ps -a -q`` (см. ``_ps_entries``):
#: ``{{json .}}`` на CLI 20.10 стенда занимает 20–31 с сверх deadline.
#: Fallback — только при неразобранном выводе, не при отказе транспорта.
_JSON_FORMAT_CANDIDATES: Final[tuple[str, ...]] = ("json", "{{json .}}")


def _run_docker_cli(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Реальный вызов ``docker`` через ``subprocess.run`` (argv-массив, без shell)."""
    return subprocess.run(argv, **kwargs)  # noqa: S603


def _file_size(path: str) -> int | None:
    """Размер файла логов (``LogPath``); нет файла/доступа — ``None`` (поле без источника)."""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _failure_kind(exc: BaseException) -> FailureKind:
    """Классификация отказа docker: таймаут → ``timeout``, прочее → ``unknown``.

    ``PermissionError`` (доступ к docker.sock/CLI) попадает в ``unknown``:
    закрытый ``FailureKind`` (T3.3) отдельного вида для прав не содержит, а
    ``not_configured``/``transport_unreachable`` исказили бы смысл отказа.
    """
    cause = getattr(exc, "cause", None)
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or isinstance(
        cause, (TimeoutError, subprocess.TimeoutExpired)
    ):
        return FailureKind.TIMEOUT
    return FailureKind.UNKNOWN


def _reason(exc: BaseException) -> str:
    """Человекочитаемая причина отказа для outcome/``DependencyStatus``.

    ``PermissionError`` → фиксированный текст с ``permission denied`` (без
    путей/секретов из исходного исключения); ``PlatformError`` → его
    ``message``; прочее → ``str(exc)``.
    """
    if isinstance(exc, PermissionError):
        return _REASON_PERMISSION_DENIED
    if isinstance(exc, PlatformError):
        return exc.message
    return str(exc) or type(exc).__name__


def _remaining(ctx: ExecutionContext | None) -> float | None:
    """Остаток бюджета ``ctx``; ``None`` без контекста (только потолок адаптера)."""
    if ctx is None:
        return None
    return ctx.remaining()


class DockerAdapter:
    """Адаптер порта ``DockerReader`` (T4): факты, stats, engine-инфо.

    Контракт (§4.3/ADR-007 §2):

    - ``container_facts(ctx)`` — все контейнеры пакетно: ``docker ps -a``
      (список) и **один** ``docker inspect`` по всем id; **без** ``docker stats``
      (M4: stats отдельным вызовом ``service_stats``). Per-container запросов
      нет (батч-инвокации, не N запросов). Пустой ``docker ps`` → ``empty``.
    - ``service_stats(matches, ctx)`` — строка ``ResourceRow`` на **каждый**
      контейнер каждого сопоставления (регрессия §11.6.3⁵: память/логи не
      «первого» контейнера сервиса) из свежего ``docker stats``. Сопоставление
      «сервис ↔ контейнеры» приходит готовым (``ServiceMatch``, домен T2
      §11.6.1) — адаптер его не вычисляет и ``ResourceRow.service`` не
      выдумывает (§14.1).
    - ``engine_info()`` — ``DependencyStatus`` для ``platform2 info`` (§9:
      info — всегда отчёт, exit 0), с ``failure_kind``.

    ``PermissionError`` при доступе к docker.sock/CLI не выходит наружу
    (T3.8, ADR-009 §4): ``container_facts()``/``service_stats()`` возвращают
    typed исход (``unavailable``; ``service_stats`` при непустых
    сопоставлениях — ``partial`` с причиной, M4) с ``reason``, содержащим
    ``permission denied``; ``engine_info()`` — ``DependencyStatus(available=False,
    failure_kind=unknown, note="Docker недоступен: permission denied …")`` без
    путей и секретов. ``PlatformError(docker_unavailable)`` (exit 3) остаётся
    для команд, где Docker — обязательная зависимость.

    ``config`` обязателен (``AppConfig`` из composition root, ADR-007 §1);
    бюджет времени: каждый subprocess-вызов ограничен
    ``min(DOCKER_TIMEOUT, ctx.remaining())`` (потолок 10 с); весь сбор
    ``container_facts`` — батч-вызовы ``ps`` (+ быстрый ``ps -a -q`` при
    неразобранном legacy-выводе) и один ``inspect`` плюс ``stat()`` по
    ``LogPath``. Деградация — см. docstring модуля (§11.2).
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        runner: Runner | None = None,
        log_size_of: Callable[[str], int | None] | None = None,
    ) -> None:
        """Адаптер с обязательным ``AppConfig`` и подменяемыми границами subprocess/stat.

        По умолчанию — ``subprocess.run`` и ``os.path.getsize``; тесты
        подменяют их через конструктор, не патчами внутренних имён (принцип P1 №6).
        """
        self._config = config
        self._run: Runner = runner if runner is not None else _run_docker_cli
        self._log_size_of = log_size_of if log_size_of is not None else _file_size

    def container_facts(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[ContainerFact]]:
        """Факты всех контейнеров: ``ps`` → один ``inspect`` (без stats).

        Память/CPU не запрашиваются (``mem_usage``/``mem_limit`` — ``None`` до
        отдельного ``service_stats``); ``log_size`` — по ``LogPath`` из inspect;
        поля без источника — ``None`` (§5.8, регрессии ⁵⁻⁶).

        Returns:
            ``SourceOutcome[list[ContainerFact]]``: ``success``/``empty`` или
            ``unavailable`` с причиной/``failure_kind`` (``timeout`` при
            исчерпании бюджета), без исключений.
        """
        now = datetime.now(UTC)
        remaining = _remaining(ctx)
        if remaining is not None and remaining <= 0:
            return SourceOutcome.unavailable(
                reason=_REASON_DEADLINE,
                failure_kind=FailureKind.TIMEOUT,
                observed_at=now,
            )
        try:
            entries = self._ps_entries(ctx)
            if not entries:
                return SourceOutcome.empty(data=[], observed_at=now)
            inspect_text = self._docker(["inspect", *(entry.id for entry in entries)], ctx=ctx)
            facts = parse_inspect_safe(inspect_text, log_size_of=self._log_size_of)
        except (PlatformError, PermissionError) as exc:
            return SourceOutcome.unavailable(
                reason=_reason(exc),
                failure_kind=_failure_kind(exc),
                observed_at=now,
            )
        if not facts:
            return SourceOutcome.empty(data=[], observed_at=now)
        return SourceOutcome.success(facts, observed_at=now)

    def service_stats(
        self,
        matches: list[ServiceMatch],
        ctx: ExecutionContext | None = None,
    ) -> SourceOutcome[list[ResourceRow]]:
        """Строки ресурсов: по одной на каждый контейнер каждого сопоставления.

        Память/CPU — свежий ``docker stats`` (момент вызова, §11.3), ``log_size``
        — из фактов (размер файла логов на момент inspect); поле без источника —
        ``None``, колонка не рисуется (§5.8). ``cpu_pct``/``disk``: CPU — по
        доступности stats, disk без источника остаётся ``None`` (§15.3).

        Returns:
            ``SourceOutcome[list[ResourceRow]]``: ``success``/``empty``;
            отказ stats при непустых сопоставлениях → ``partial`` со строками
            контейнеров и всеми ресурсными полями ``None`` (M4: факты
            ps/inspect сохранены, секция не становится ``complete``); без
            строк (нет контейнеров/матчей) → ``unavailable``. Причина и
            ``failure_kind`` сохраняются (``timeout`` при исчерпании бюджета),
            исключений нет.
        """
        now = datetime.now(UTC)
        remaining = _remaining(ctx)
        if remaining is not None and remaining <= 0:
            return SourceOutcome.unavailable(
                reason=_REASON_DEADLINE,
                failure_kind=FailureKind.TIMEOUT,
                observed_at=now,
            )
        if not matches:
            return SourceOutcome.empty(data=[], observed_at=now)
        try:
            stats = parse_stats_safe(self._docker(["stats", "--no-stream", "--format", "{{json .}}"], ctx=ctx))
        except (PlatformError, PermissionError) as exc:
            rows = _resource_rows_without_stats(matches)
            kind = _failure_kind(exc)
            reason = _reason(exc)
            if rows:
                return SourceOutcome.partial(
                    data=rows,
                    reason=reason,
                    failure_kind=kind,
                    failed_items=(FailedItem(item_id="docker stats", reason=reason, failure_kind=kind),),
                    observed_at=now,
                )
            return SourceOutcome.unavailable(
                reason=reason,
                failure_kind=kind,
                observed_at=now,
            )
        rows: list[ResourceRow] = []
        for match in matches:
            for fact in match.containers:
                sample = docker_parse.stats_lookup(stats, name=fact.name, container_id=fact.id)
                rows.append(
                    ResourceRow(
                        service=match.service,
                        container=fact.name,
                        mem_usage=sample.mem_usage if sample is not None else None,
                        mem_limit=sample.mem_limit if sample is not None else None,
                        log_size=fact.log_size,
                        cpu_pct=sample.cpu_pct if sample is not None else None,
                    )
                )
        if not rows:
            return SourceOutcome.empty(data=[], observed_at=now)
        return SourceOutcome.success(rows, observed_at=now)

    def engine_info(self) -> DependencyStatus:
        """Статус Docker Engine для ``info``: доступность и версия сервера.

        Никогда не бросает при недоступном docker — причина уходит в ``note``,
        классификация — в ``failure_kind`` (матрица §11.2: ``info`` — отчёт,
        всегда exit 0).
        """
        try:
            version = self._docker_json(["version"], docker_parse.parse_server_version, label="version", check=False)
        except (PlatformError, PermissionError, ValueError) as exc:
            kind = _failure_kind(exc) if isinstance(exc, (PlatformError, PermissionError)) else FailureKind.UNKNOWN
            return DependencyStatus(name="docker", available=False, note=_reason(exc), failure_kind=kind)
        if version is None:
            return DependencyStatus(
                name="docker",
                available=False,
                note="Сервер Docker не отвечает: в docker version нет данных Server.",
                failure_kind=FailureKind.UNKNOWN,
            )
        return DependencyStatus(name="docker", available=True, version=version)

    def _ps_entries(self, ctx: ExecutionContext | None = None) -> list[docker_parse.PsEntry]:
        """Записи ``docker ps -a``: primary JSON, при неразобранном выводе — быстрый ``-q``.

        CLI 20.10 на ``--format json`` печатает литерал ``json``; повтор
        ``--format '{{json .}}'`` на стенде занимает 20–31 с и не укладывается
        в deadline CLI, поэтому fallback — ``docker ps -a -q`` (строки ID,
        строгая валидация ``parse_ps_ids``): вызывающий далее делает один
        ``docker inspect`` по этим ID, имена/состояния берутся из inspect.
        Fallback срабатывает только на испорченном выводе: транспортный
        отказ (бинарь/права/deadline/timeout/non-zero) повтору не подлежит.
        Бюджет ``ctx`` уважается на каждой попытке (см. ``_docker``).

        Raises:
            PlatformError: ``docker_unavailable`` — транспортный отказ любой
                попытки; ``internal_error`` — вывод не разобран ни primary-,
                ни fallback-командой.
        """
        text = self._docker(["ps", "-a", "--format", "json"], ctx=ctx)
        try:
            return docker_parse.parse_ps(text)
        except ValueError:
            ids_text = self._docker(["ps", "-a", "-q"], ctx=ctx)
        try:
            ids = docker_parse.parse_ps_ids(ids_text)
        except ValueError as exc:
            raise PlatformError(
                code="internal_error",
                message=f"Не удалось разобрать вывод docker ps: {exc}",
                object="docker",
                cause=exc,
            ) from exc
        return [docker_parse.PsEntry(id=container_id, name="", state=None) for container_id in ids]

    def _docker(self, args: list[str], *, check: bool = True, ctx: ExecutionContext | None = None) -> str:
        """Один subprocess-вызов docker: argv-массив + эффективный timeout; stdout как текст.

        Raises:
            PlatformError: ``docker_unavailable`` — бинарь не найден/нет прав,
                демон не отвечает (non-zero при ``check=True``), превышен
                таймаут или истёк бюджет ``ctx``.
        """
        remaining = _remaining(ctx)
        if remaining is not None and remaining <= 0:
            raise PlatformError(
                code="docker_unavailable",
                message=f"Docker недоступен: истёк deadline (docker {args[0]}).",
                object="docker",
                cause=TimeoutError(_REASON_DEADLINE),
            )
        timeout = DOCKER_TIMEOUT if remaining is None else max(0.0, min(DOCKER_TIMEOUT, remaining))
        argv = ["docker", *args]
        try:
            proc = self._run(argv, capture_output=True, text=True, check=check, timeout=timeout)
        except FileNotFoundError as exc:
            raise PlatformError(
                code="docker_unavailable",
                message="Docker недоступен: команда docker не найдена (проверьте PATH и установку Docker).",
                object="docker",
                cause=exc,
            ) from exc
        except PermissionError as exc:
            raise PlatformError(
                code="docker_unavailable",
                message=_REASON_PERMISSION_DENIED,
                object="docker",
                cause=exc,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PlatformError(
                code="docker_unavailable",
                message=f"Docker недоступен: превышен таймаут {timeout:g} с (docker {args[0]}).",
                object="docker",
                cause=exc,
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip() if isinstance(exc.stderr, str) else ""
            raise PlatformError(
                code="docker_unavailable",
                message=f"Docker недоступен: docker {args[0]} завершился с ошибкой: {stderr or exc}.",
                object="docker",
                cause=exc,
            ) from exc
        return proc.stdout or ""

    def _docker_json(
        self,
        base_args: list[str],
        parse: Callable[[str], _ParseResult],
        *,
        label: str,
        check: bool = True,
        ctx: ExecutionContext | None = None,
    ) -> _ParseResult:
        """Docker-вызов с JSON-разбором и fallback-форматом для старого CLI.

        Используется только для ``docker version``: его fallback
        ``--format '{{json .}}'`` на стенде быстрый (подтверждено приёмкой).
        ``--format json`` понимают свежие Docker CLI; CLI 20.10 печатает литерал
        ``json`` вместо разбора — при неразобранном выводе повтор с универсальным
        ``--format '{{json .}}'`` (поддерживается и старым, и новым CLI). Fallback
        срабатывает только на испорченном выводе: транспортный отказ
        (бинарь/права/deadline/timeout/non-zero) повтору не подлежит. Бюджет
        ``ctx`` уважается на каждой попытке (см. ``_docker``); при истечении
        бюджета между попытками отказ типизирован (``timeout``).
        Для ``ps`` — свой быстрый fallback на ``-q`` (см. ``_ps_entries``).

        Raises:
            PlatformError: ``docker_unavailable`` — транспортный отказ любой
                попытки; ``internal_error`` — вывод не разобран ни в primary-,
                ни в fallback-формате.
        """
        last_error: ValueError | None = None
        for fmt in _JSON_FORMAT_CANDIDATES:
            text = self._docker([*base_args, "--format", fmt], ctx=ctx, check=check)
            try:
                return parse(text)
            except ValueError as exc:
                last_error = exc
        raise PlatformError(
            code="internal_error",
            message=f"Не удалось разобрать вывод docker {label}: {last_error}",
            object="docker",
            cause=last_error,
        ) from last_error


def _resource_rows_without_stats(matches: list[ServiceMatch]) -> list[ResourceRow]:
    """Строки ресурсов без метрик stats (M4): контейнеры сохраняются, поля ``None``."""
    return [ResourceRow(service=match.service, container=fact.name) for match in matches for fact in match.containers]


def parse_ps_safe(text: str) -> list[docker_parse.PsEntry]:
    """``parse_ps`` с конверсией испорченного вывода в типизированный отказ.

    Raises:
        PlatformError: ``internal_error`` — вывод docker ps не разобран.
    """
    try:
        return docker_parse.parse_ps(text)
    except ValueError as exc:
        raise PlatformError(
            code="internal_error",
            message=f"Не удалось разобрать вывод docker ps: {exc}",
            cause=exc,
        ) from exc


def parse_stats_safe(text: str) -> dict[str, docker_parse.ContainerStats]:
    """``parse_stats`` с конверсией испорченного вывода в типизированный отказ.

    Raises:
        PlatformError: ``internal_error`` — вывод docker stats не разобран.
    """
    try:
        return docker_parse.parse_stats(text)
    except ValueError as exc:
        raise PlatformError(
            code="internal_error",
            message=f"Не удалось разобрать вывод docker stats: {exc}",
            cause=exc,
        ) from exc


def parse_inspect_safe(
    text: str,
    *,
    stats: Mapping[str, docker_parse.ContainerStats] | None = None,
    log_size_of: Callable[[str], int | None] | None = None,
) -> list[ContainerFact]:
    """``parse_inspect`` с конверсией испорченного вывода в типизированный отказ.

    Raises:
        PlatformError: ``internal_error`` — вывод docker inspect не разобран.
    """
    try:
        return docker_parse.parse_inspect(text, stats=stats, log_size_of=log_size_of)
    except ValueError as exc:
        raise PlatformError(
            code="internal_error",
            message=f"Не удалось разобрать вывод docker inspect: {exc}",
            cause=exc,
        ) from exc
