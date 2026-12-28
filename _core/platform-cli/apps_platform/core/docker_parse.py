"""Чистые парсеры вывода docker CLI для фактов наблюдения P2 (T4).

Перенос логики v1 ``service_inspection`` (статусы ``docker ps``, сети/IP и
published-порты из ``docker inspect``) в доменный слой: функции только
преобразуют текст команд docker в типы ``core.models`` и не делают I/O,
не запускают процессы и не импортируют docker SDK (§14 tech spec P2;
домен ``core/`` чистый — принцип P1). v1-файл не изменялся.

Входные форматы (stdout команд docker, срез прод-базы Приложение F):

- ``docker ps -a --format json`` — JSONL, объект на контейнер;
- ``docker ps -a -q`` — по одному идентификатору контейнера на строку
  (быстрый fallback для старого Docker CLI 20.10, печатающего литерал
  ``json`` на ``--format json``);
- ``docker inspect <id…>`` — JSON-массив инспекций одним батчем;
- ``docker stats --no-stream --format '{{json .}}'`` — JSONL потребления;
- ``docker version --format json`` — клиент/сервер Docker Engine.

Деградация (§5.8, §14.1 «ничего не выдумывать»): отсутствующие необязательные
поля (health, метки, сети, порты, LogPath, значения stats) дают ``None`` или
пустые коллекции — поле без источника не заполняется заглушками. Испорченный
JSON или отсутствие обязательного поля — ``ValueError``: вызывающий обязан
превратить это в типизированный отказ, а не показать мусор (§11.4).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from .models import ContainerFact

#: Метка compose-проекта контейнера (§11.6.1, primary сопоставления).
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"

#: Соответствие размерных суффиксов байтам: SI (kB/MB/…) и IEC (KiB/MiB/…).
_SIZE_UNITS: Mapping[str, int] = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "kib": 1024,
    "m": 1000**2,
    "mb": 1000**2,
    "mib": 1024**2,
    "g": 1000**3,
    "gb": 1000**3,
    "gib": 1024**3,
    "t": 1000**4,
    "tb": 1000**4,
    "tib": 1024**4,
}

_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
_CPU_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*%?\s*$")

#: Идентификатор контейнера docker: короткий (12 hex) или полный (64 hex) ID.
_CONTAINER_ID_RE = re.compile(r"^(?:[0-9a-fA-F]{12}|[0-9a-fA-F]{64})$")


class PsEntry(NamedTuple):
    """Запись ``docker ps -a --format json`` (промежуточный тип парсера, не модель домена).

    Поля:
        id — идентификатор контейнера (обязательное поле вывода).
        name — имя контейнера; пустая строка — поле отсутствует.
        state — сырое состояние (``running``, ``exited``, …); None — поле отсутствует.
    """

    id: str
    name: str
    state: str | None


class ContainerStats(NamedTuple):
    """Разобранная строка ``docker stats`` одного контейнера (промежуточный тип парсера).

    Поля:
        mem_usage — потребление памяти в байтах; None — значение отсутствует/не разобрано.
        mem_limit — лимит памяти в байтах; None — значение отсутствует/не разобрано.
        cpu_pct — загрузка CPU в процентах; None — значение отсутствует/не разобрано.
    """

    mem_usage: int | None
    mem_limit: int | None
    cpu_pct: float | None


def parse_size(text: str | None) -> int | None:
    """Размер docker (``50MiB``, ``1.5GiB``, ``128B``) → байты.

    Поддерживает SI- (``kB``, ``MB``, ``GB``, ``TB``) и IEC-суффиксы
    (``KiB``, ``MiB``, ``GiB``, ``TiB``) и пустой суффикс (байты).
    Отсутствующее или неразбираемое значение → ``None`` (поле без источника
    не выдумывается, §5.8).
    """
    if not text or not isinstance(text, str):
        return None
    match = _SIZE_RE.match(text)
    if match is None:
        return None
    unit = match.group(2).lower()
    if unit not in _SIZE_UNITS:
        return None
    return int(float(match.group(1)) * _SIZE_UNITS[unit])


def parse_cpu_pct(text: str | None) -> float | None:
    """Значение CPU из ``docker stats`` (``0.03%``) → проценты.

    Отсутствующее или неразбираемое значение → ``None``.
    """
    if not text or not isinstance(text, str):
        return None
    match = _CPU_RE.match(text)
    if match is None:
        return None
    return float(match.group(1))


def _jsonl(text: str, command: str) -> list[Mapping[str, Any]]:
    """JSONL (объект в строке) → список объектов; пустые строки пропускаются.

    Raises:
        ValueError: строка не JSON-объект — вывод команды испорчен.
    """
    entries: list[Mapping[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError(f"{command}: строка вывода — не JSON-объект: {line!r}")
        entries.append(entry)
    return entries


def parse_ps(text: str) -> list[PsEntry]:
    """``docker ps -a --format json`` (JSONL) → записи контейнеров.

    Обязательное поле — ``ID``; ``Names``/``State`` могут отсутствовать
    (имя → ``""``, состояние → ``None``).

    Raises:
        ValueError: испорченный JSON, не-объект в строке, отсутствует ``ID``.
    """
    entries: list[PsEntry] = []
    for raw in _jsonl(text, "docker ps"):
        container_id = raw.get("ID") or raw.get("Id")
        if not isinstance(container_id, str) or not container_id:
            raise ValueError(f"docker ps: запись без идентификатора контейнера: {raw!r}")
        name = raw.get("Names")
        state = raw.get("State")
        entries.append(
            PsEntry(
                id=container_id,
                name=name if isinstance(name, str) else "",
                state=state if isinstance(state, str) else None,
            )
        )
    return entries


def parse_ps_ids(text: str) -> list[str]:
    """``docker ps -a -q`` → идентификаторы контейнеров по строкам.

    Быстрый fallback старого Docker CLI (20.10): ``--format '{{json .}}'``
    на стенде занимает 20–31 с и не укладывается в deadline, а обычный
    ``docker ps -a -q`` отвечает за миллисекунды; дальше вызывающий делает
    один ``docker inspect`` по этим ID.

    Строгая валидация: каждая непустая строка — hex-идентификатор длиной
    12 (короткий) или 64 (полный) символа; пустой вывод → ``[]``.

    Raises:
        ValueError: строка — не hex-ID контейнера (мусор/литерал ``json`` и т.п.).
    """
    ids: list[str] = []
    for line in text.splitlines():
        container_id = line.strip()
        if not container_id:
            continue
        if _CONTAINER_ID_RE.match(container_id) is None:
            raise ValueError(f"docker ps -q: строка — не идентификатор контейнера: {line!r}")
        ids.append(container_id)
    return ids


def _labels(entry: Mapping[str, Any]) -> dict[str, str]:
    """Метки ``Config.Labels``; отсутствующие/пустые метки → пустой словарь."""
    config = entry.get("Config")
    raw = config.get("Labels") if isinstance(config, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(key): "" if value is None else str(value) for key, value in raw.items()}


def _networks(entry: Mapping[str, Any]) -> dict[str, str]:
    """``NetworkSettings.Networks`` → карта «сеть → IP» (только заполненные IPAddress).

    Перенос логики v1 ``service_inspection._get_container_network_info``.
    """
    settings = entry.get("NetworkSettings")
    raw = settings.get("Networks") if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for net_name, net_config in raw.items():
        ip = net_config.get("IPAddress") if isinstance(net_config, dict) else None
        if isinstance(ip, str) and ip:
            result[str(net_name)] = ip
    return result


def _published_ports(entry: Mapping[str, Any]) -> list[tuple[int, int]]:
    """``NetworkSettings.Ports`` → пары ``(host_port, container_port)``.

    Перенос логики v1 ``service_inspection._get_container_network_info``:
    ключ вида ``8080/tcp`` даёт контейнерный порт, ``HostPort`` биндинга —
    хостовый. Ключи/порты без числового значения — испорченный вывод
    (``ValueError``); пустой биндинг (порт не опубликован) пропускается.

    Raises:
        ValueError: порт ключа или ``HostPort`` не число.
    """
    settings = entry.get("NetworkSettings")
    raw = settings.get("Ports") if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return []
    result: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for port_key, bindings in raw.items():
        if not bindings:
            continue
        container_port = int(str(port_key).split("/", 1)[0])
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            host_port_raw = binding.get("HostPort")
            if host_port_raw is None or host_port_raw == "":
                continue
            host_port = int(str(host_port_raw))
            pair = (host_port, container_port)
            if pair not in seen:
                seen.add(pair)
                result.append(pair)
    return result


def _health(entry: Mapping[str, Any]) -> str | None:
    """``State.Health.Status`` (``healthy``/``unhealthy``/``starting``); без healthcheck — None."""
    state = entry.get("State")
    health = state.get("Health") if isinstance(state, dict) else None
    status = health.get("Status") if isinstance(health, dict) else None
    return status if isinstance(status, str) else None


def _exit_code(entry: Mapping[str, Any], state: str) -> int | None:
    """Код выхода: ``None`` для работающего контейнера (§3.2), иначе ``State.ExitCode``."""
    if state == "running":
        return None
    state_obj = entry.get("State")
    raw = state_obj.get("ExitCode") if isinstance(state_obj, dict) else None
    return int(raw) if isinstance(raw, (int, float)) else None


def stats_lookup(stats: Mapping[str, ContainerStats] | None, *, name: str, container_id: str) -> ContainerStats | None:
    """Потребление контейнера из ``docker stats``: по имени, затем id (полный/краткий)."""
    if not stats:
        return None
    for key in (name, container_id, container_id[:12]):
        sample = stats.get(key)
        if sample is not None:
            return sample
    return None


def parse_stats(text: str) -> dict[str, ContainerStats]:
    """``docker stats --no-stream`` (JSONL) → «ключ контейнера → потребление».

    Ключ — имя контейнера (``Name``); при его отсутствии — ``ID``/``Container``.
    ``MemUsage`` вида ``50MiB / 2GiB`` даёт потребление и лимит; значения без
    источника или без разбора — ``None``.

    Raises:
        ValueError: испорченный JSON, не-объект в строке, нет имени/идентификатора.
    """
    result: dict[str, ContainerStats] = {}
    for raw in _jsonl(text, "docker stats"):
        key = raw.get("Name") or raw.get("ID") or raw.get("Container")
        if not isinstance(key, str) or not key:
            raise ValueError(f"docker stats: запись без имени/идентификатора контейнера: {raw!r}")
        usage: int | None = None
        limit: int | None = None
        mem_raw = raw.get("MemUsage")
        if isinstance(mem_raw, str) and mem_raw.strip():
            parts = mem_raw.split("/")
            usage = parse_size(parts[0])
            limit = parse_size(parts[1]) if len(parts) > 1 else None
        result[key] = ContainerStats(
            mem_usage=usage,
            mem_limit=limit,
            cpu_pct=parse_cpu_pct(raw.get("CPUPerc")),
        )
    return result


def parse_inspect(
    text: str,
    *,
    stats: Mapping[str, ContainerStats] | None = None,
    log_size_of: Callable[[str], int | None] | None = None,
) -> list[ContainerFact]:
    """``docker inspect <id…>`` (JSON-массив) → факты всех контейнеров одним батчем.

    Перенос логики v1 ``service_inspection``: compose-метки и метки ``platform.*``
    остаются в ``labels``, сети → IP, published-порты ``(host, container)``,
    restart_count, health, exit_code (``None`` для running).

    Поля памяти/логов: ``mem_usage``/``mem_limit`` берутся из ``stats``
    (``docker stats``, момент вызова); ``log_size`` — через ``log_size_of(LogPath)``
    (размер файла логов); при отсутствии источника — ``None`` (колонка не
    рисуется, §5.8, регрессии ⁵⁻⁶).

    Raises:
        ValueError: испорченный JSON, не массив, у инспекции нет ``Id``/``Name``/
            ``State.Status`` или порт не число.
    """
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("docker inspect: вывод — не JSON-массив")
    facts: list[ContainerFact] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError(f"docker inspect: элемент — не JSON-объект: {entry!r}")
        container_id = entry.get("Id")
        if not isinstance(container_id, str) or not container_id:
            raise ValueError(f"docker inspect: инспекция без Id: {entry!r}")
        name = entry.get("Name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"docker inspect: инспекция без Name: {entry!r}")
        state_obj = entry.get("State")
        state = state_obj.get("Status") if isinstance(state_obj, dict) else None
        if not isinstance(state, str) or not state:
            raise ValueError(f"docker inspect: инспекция без State.Status: {entry!r}")
        labels = _labels(entry)
        sample = stats_lookup(stats, name=name.lstrip("/"), container_id=container_id)
        log_path = entry.get("LogPath")
        log_size = log_size_of(log_path) if log_size_of is not None and isinstance(log_path, str) and log_path else None
        restart_raw = entry.get("RestartCount")
        facts.append(
            ContainerFact(
                id=container_id,
                name=name.lstrip("/"),
                compose_project=labels.get(COMPOSE_PROJECT_LABEL),
                labels=labels,
                state=state,
                health=_health(entry),
                exit_code=_exit_code(entry, state),
                restart_count=int(restart_raw) if isinstance(restart_raw, (int, float)) else 0,
                networks=_networks(entry),
                published_ports=_published_ports(entry),
                mem_usage=sample.mem_usage if sample is not None else None,
                mem_limit=sample.mem_limit if sample is not None else None,
                log_size=log_size,
            )
        )
    return facts


def parse_server_version(text: str) -> str | None:
    """``docker version --format json`` → версия сервера Docker Engine.

    ``Server`` отсутствует или ``null`` (демон не отвечает) → ``None``.

    Raises:
        ValueError: вывод — не JSON-объект.
    """
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("docker version: вывод — не JSON-объект")
    server = data.get("Server")
    if not isinstance(server, dict):
        return None
    version = server.get("Version")
    return version if isinstance(version, str) and version else None
