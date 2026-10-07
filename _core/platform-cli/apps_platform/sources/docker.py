"""Адаптер ``DockerReader`` (T4): пакетный сбор фактов Docker + обёртки над v1.

Часть I — обёртка ``get_service_status`` над ``legacy_cli.get_service_status()``
(P1, без изменений логики). Часть II — реализация порта ``DockerReader``
(контракт §5.1 tech spec P2): ``container_facts`` / ``service_stats`` /
``engine_info``. Сбор — subprocess argv-массивами с timeout (§12, N7);
чистые парсеры вывода docker живут в ``core/docker_parse.py`` (§10.5:
перенос логики ``service_inspection`` без правок v1-файла).

Деградация §11.2 (матрица): для ``status``/``info`` docker — опциональный
источник. Недоступность docker (нет бинаря/демона/timeout) в
``container_facts``/``service_stats`` → ``PlatformError(code=docker_unavailable)``
(типизированный отказ, без traceback); use case мапит его в ``Observation``
(секция ``partial``/``unavailable``, не exit команды). ``engine_info()`` —
отчёт ``info``: никогда не бросает при недоступном docker, возвращает
``DependencyStatus(available=False, note=причина)`` (всегда exit 0).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from apps_platform import legacy_cli
from apps_platform.core import docker_parse
from apps_platform.core.errors import PlatformError, wrap_unexpected
from apps_platform.core.models import ContainerFact, DependencyStatus, ResourceRow, ServiceMatch

#: ``typer.Exit`` v1 доступен только через ``legacy_cli`` (импорт Typer в ``sources/`` запрещён).
_Exit = legacy_cli.typer.Exit

#: Бюджет времени на один subprocess-вызов docker (сек; паритет v1 ``DOCKER_TIMEOUT``).
DOCKER_TIMEOUT: Final[float] = 10.0

#: Подменяемая граница subprocess: тесты передают fake-runner через конструктор.
Runner = Callable[..., subprocess.CompletedProcess[str]]


def get_service_status(service_path: Path) -> str:
    """Статус сервиса (``running/stopped/error/...``) — делегат ``legacy_cli.get_service_status``.

    Raises:
        PlatformError: при отказе резолвинга конфига (``typer.Exit`` v1,
            exit 3 → ``config_not_found``; прочие → ``internal_error``).
    """
    try:
        return legacy_cli.get_service_status(service_path)
    except _Exit as exc:
        if exc.exit_code == 3:
            raise PlatformError(
                code="config_not_found",
                message="Статус сервиса недоступен: конфигурация проекта не прочитана.",
                object=str(service_path),
                cause=exc,
            ) from exc
        raise wrap_unexpected(exc) from exc


def _run_docker_cli(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Реальный вызов ``docker`` через ``subprocess.run`` (argv-массив, без shell)."""
    return subprocess.run(argv, **kwargs)  # noqa: S603


def _file_size(path: str) -> int | None:
    """Размер файла логов (``LogPath``); нет файла/доступа — ``None`` (поле без источника)."""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


class DockerAdapter:
    """Адаптер порта ``DockerReader`` (T4): факты, stats, engine-инфо.

    Контракт (§5.1 tech spec P2):

    - ``container_facts()`` — все контейнеры пакетно: ``docker ps -a`` (список),
      **один** ``docker inspect`` по всем id и **один** ``docker stats``;
      per-container запросов нет (батч-инвокации, не N запросов).
    - ``service_stats(matches)`` — строка ``ResourceRow`` на **каждый** контейнер
      каждого сопоставления (регрессия §11.6.3⁵: память/логи не «первого»
      контейнера сервиса). Сопоставление «сервис ↔ контейнеры» приходит готовым
      (``ServiceMatch``, домен T2 §11.6.1) — адаптер его не вычисляет и
      ``ResourceRow.service`` не выдумывает (§14.1).
    - ``engine_info()`` — ``DependencyStatus`` для ``platform2 info`` (§9:
      info — всегда отчёт, exit 0).

    Бюджет времени: каждый subprocess-вызов ограничен ``DOCKER_TIMEOUT`` (10 с);
    весь сбор ``container_facts`` — не более трёх батч-вызовов docker плюс
    ``stat()`` по ``LogPath``. Деградация — см. docstring модуля (§11.2).
    """

    def __init__(
        self,
        *,
        runner: Runner | None = None,
        log_size_of: Callable[[str], int | None] | None = None,
    ) -> None:
        """Адаптер с подменяемой границей subprocess (``runner``) и размера логов (``log_size_of``).

        По умолчанию — ``subprocess.run`` и ``os.path.getsize``; тесты
        подменяют их через конструктор, не патчами внутренних имён (принцип P1 №6).
        """
        self._run: Runner = runner if runner is not None else _run_docker_cli
        self._log_size_of = log_size_of if log_size_of is not None else _file_size

    def container_facts(self) -> list[ContainerFact]:
        """Факты всех контейнеров: ``ps`` → один ``inspect`` → один ``stats`` (батч).

        Память — из ``docker stats`` (момент вызова), логи — по ``LogPath``;
        поля без источника — ``None`` (§5.8, регрессии ⁵⁻⁶).

        Raises:
            PlatformError: ``docker_unavailable`` — docker не найден/не отвечает/
                превышен таймаут; ``internal_error`` — вывод docker не разобран.
        """
        entries = parse_ps_safe(self._docker(["ps", "-a", "--format", "json"]))
        if not entries:
            return []
        inspect_text = self._docker(["inspect", *(entry.id for entry in entries)])
        stats = parse_stats_safe(self._docker(["stats", "--no-stream", "--format", "{{json .}}"]))
        return parse_inspect_safe(inspect_text, stats=stats, log_size_of=self._log_size_of)

    def service_stats(self, matches: list[ServiceMatch]) -> list[ResourceRow]:
        """Строки ресурсов: по одной на каждый контейнер каждого сопоставления.

        Память/CPU — свежий ``docker stats`` (момент вызова, §11.3), ``log_size``
        — из фактов (размер файла логов на момент inspect); поле без источника —
        ``None``, колонка не рисуется (§5.8). ``cpu_pct``/``disk``: CPU — по
        доступности stats, disk без источника остаётся ``None`` (§15.3).

        Raises:
            PlatformError: ``docker_unavailable`` / ``internal_error`` — как у
                ``container_facts``.
        """
        stats = parse_stats_safe(self._docker(["stats", "--no-stream", "--format", "{{json .}}"]))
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
        return rows

    def engine_info(self) -> DependencyStatus:
        """Статус Docker Engine для ``info``: доступность и версия сервера.

        Никогда не бросает при недоступном docker — причина уходит в ``note``
        (матрица §11.2: ``info`` — отчёт, всегда exit 0).
        """
        try:
            out = self._docker(["version", "--format", "json"], check=False)
            version = docker_parse.parse_server_version(out)
        except (PlatformError, ValueError) as exc:
            return DependencyStatus(name="docker", available=False, note=str(exc))
        if version is None:
            return DependencyStatus(
                name="docker",
                available=False,
                note="Сервер Docker не отвечает: в docker version нет данных Server.",
            )
        return DependencyStatus(name="docker", available=True, version=version)

    def _docker(self, args: list[str], *, check: bool = True) -> str:
        """Один subprocess-вызов docker: argv-массив + timeout; stdout как текст.

        Raises:
            PlatformError: ``docker_unavailable`` — бинарь не найден, демон не
                отвечает (non-zero при ``check=True``) или превышен таймаут.
        """
        argv = ["docker", *args]
        try:
            proc = self._run(argv, capture_output=True, text=True, check=check, timeout=DOCKER_TIMEOUT)
        except FileNotFoundError as exc:
            raise PlatformError(
                code="docker_unavailable",
                message="Docker недоступен: команда docker не найдена (проверьте PATH и установку Docker).",
                object="docker",
                cause=exc,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PlatformError(
                code="docker_unavailable",
                message=f"Docker недоступен: превышен таймаут {DOCKER_TIMEOUT:g} с (docker {args[0]}).",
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
