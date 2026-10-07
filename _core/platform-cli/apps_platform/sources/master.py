"""Адаптер порта ``MasterGateway`` (T7): синхронный клиент Master API на ``requests``.

``platform2 info``, секция ``health`` (обогащение) и секция ``backups`` читают
Master через этот адаптер. Реализация — на ``requests`` (ADR-001: синхронное
ядро + потоки, без asyncio); v1-клиент ``api_client.py`` (aiohttp) **не
импортируется** — v2 не зависит от aiohttp (§10.5, критерий T7).

Деградация (§11.2, матрица «команда × источник»): Master — **опциональный**
источник для ``status``/``info``. Любой отказ (DNS / connection refused /
timeout / HTTP-ошибка / битый JSON) не бросает наружу и не маскируется под
успех:

- ``info()``            → ``MasterInfo(available=False, note=причина)`` (``info`` — всегда exit 0);
- ``health_snapshot()`` → ``None`` — обогащение и история просто отсутствуют (§11.6.4);
- ``last_backups()``    → ``[]`` — секция ``backups`` у use case становится ``unavailable``.

Ретраев нет: на каждый вызов — ровно одна попытка (спека T7); бюджет времени
на запрос — ``MASTER_TIMEOUT``. Кэширования нет (P5).

Токен (§16): только из ``AppConfig.api_token`` (env ``PLATFORM_API_TOKEN``);
передаётся в заголовке ``Authorization`` и **никогда** не попадает в логи,
``note`` и тексты ошибок. ``AppConfig.api_token`` имеет ``repr=False``.

Контракт роутов (роуты, не определённые Master, — заглушки §11.6.4):

- ``info()`` — ``GET /healthz`` (liveness, без авторизации). ``version`` и
  ``api_version`` читаются из ответа, **если** Master их сообщает; иначе —
  честные ``None`` (ничего не выдумываем). ``compatible`` — сравнение
  major-версии API с ``SUPPORTED_MASTER_API_MAJOR`` (§15 tech spec P2).
- ``health_snapshot()`` — ``GET /api/health/snapshot`` (заглушка §11.6.4):
  конкретного роута у Master пока нет → 404 → ``None``; это не ошибка команды.
- ``last_backups()`` — перечисляет сервисы через ``GET /api/services`` и берёт
  последний снапшот каждого через ``GET /api/backups/{service}`` (роут v1
  ``api_client.list_backups``), выбирая самый свежий по ``created_at``.
  ``ServiceRef.path`` синтезируется из имени, т.к. Master API не отдаёт
  файловые пути: потребитель сопоставляет строки по ``service.name``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import requests

from apps_platform.config import AppConfig, make_app_config
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    HealthSnapshot,
    HealthState,
    MasterInfo,
    ServiceRef,
    Visibility,
)

logger = logging.getLogger(__name__)

#: Бюджет времени на один HTTP-запрос к Master (сек). Ретраев нет — одна попытка.
MASTER_TIMEOUT: Final[float] = 5.0

#: Поддерживаемая мажорная версия API Master (§15 tech spec P2). Сравнивается с
#: major-компонентой ``api_version`` из ответа ``info()`` → ``MasterInfo.compatible``.
SUPPORTED_MASTER_API_MAJOR: Final[int] = 1

#: Роут liveness/info Master (публичный, без авторизации).
INFO_PATH: Final[str] = "/healthz"

#: Роут обогащения health — заглушка §11.6.4 (у Master пока не реализован).
HEALTH_SNAPSHOT_PATH: Final[str] = "/api/health/snapshot"

#: Существующие роуты Master API (§11.6.4, v1 ``api_client``): список сервисов и снапшоты сервиса.
SERVICES_PATH: Final[str] = "/api/services"
BACKUPS_PATH_TEMPLATE: Final[str] = "/api/backups/{service}"

#: Подменяемая граница HTTP: тесты передают fake-getter через конструктор.
Getter = Callable[..., Any]

#: JSON-значение ответа Master (объект/массив/скаляр) либо ``None`` для не-JSON.
_Json = Any


def _major(version: str | None) -> int | None:
    """Мажорная компонента версии вида ``1.2.3``; ``None`` при отсутствии/мусоре."""
    if not version:
        return None
    head = version.strip().split(".", 1)[0]
    try:
        return int(head)
    except ValueError:
        return None


def _compatible(api_version: str | None) -> bool | None:
    """Совместимость major-версии API Master с поддерживаемой (§15 tech spec P2).

    ``None`` — версия не сообщается/не разобрана (совместимость не определена).
    """
    major = _major(api_version)
    if major is None:
        return None
    return major == SUPPORTED_MASTER_API_MAJOR


def _str_or_none(value: object) -> str | None:
    """Непустая строка или ``None`` (поля без источника не выдумываются)."""
    return value if isinstance(value, str) and value else None


def _datetime_or_none(value: object) -> datetime | None:
    """ISO-8601 строка → timezone-aware ``datetime`` (naive трактуется как UTC)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _age_seconds(created_at: datetime | None) -> float | None:
    """Возраст снапшота в секундах от текущего момента; ``None`` без времени."""
    if created_at is None:
        return None
    return max(0.0, (datetime.now(UTC) - created_at).total_seconds())


def _health_state(value: object) -> HealthState | None:
    """Машинное значение ``HealthState`` или ``None`` (закрытый enum §3.1)."""
    if not isinstance(value, str):
        return None
    try:
        return HealthState(value)
    except ValueError:
        return None


def _visibility(value: object) -> Visibility | None:
    """``Visibility`` из ответа Master или ``None`` (неизвестное не выдумывается)."""
    if not isinstance(value, str):
        return None
    try:
        return Visibility(value)
    except ValueError:
        return None


class MasterAdapter:
    """Адаптер порта ``MasterGateway`` (T7): синхронный Master API на ``requests``.

    Контракт (§5.1 tech spec P2): ``info()`` / ``health_snapshot()`` /
    ``last_backups()``. Синхронно (ADR-001); одна попытка на вызов без ретраев;
    бюджет времени на запрос — ``MASTER_TIMEOUT``. Деградация — см. docstring
    модуля (§11.2).

    ``config`` можно не передавать для ``isinstance``-проверок порта: тогда
    ``AppConfig`` резолвится лениво при первом вызове (``make_app_config()``), а
    его отказ тоже деградирует в типизированный ответ, не исключение.
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        timeout: float = MASTER_TIMEOUT,
        http_get: Getter | None = None,
    ) -> None:
        """Адаптер с явным ``AppConfig`` и подменяемой HTTP-границей ``http_get``.

        По умолчанию ``config`` резолвится лениво, ``http_get`` — ``requests.get``;
        тесты подменяют обе границы через конструктор, без патчей внутренних имён
        (принцип P1 №6).
        """
        self._config = config
        self._timeout = timeout
        self._http_get = http_get

    # --- порт MasterGateway ---------------------------------------------------

    def info(self) -> MasterInfo:
        """Отчёт Master: доступность, версия, API-версия, совместимость (§5.2).

        Никогда не бросает: недоступность/HTTP-ошибка → ``available=False`` с
        причиной (``info`` — отчёт, всегда exit 0). ``compatible`` — по major
        ``api_version`` (§15 tech spec P2); не сообщается → ``None``.
        """
        try:
            result = self._get_json(INFO_PATH)
        except PlatformError as exc:
            return MasterInfo(available=False, note=f"Master недоступен: конфигурация не прочитана ({exc.message}).")
        if result is None:
            return MasterInfo(available=False, note="Master недоступен: сетевая ошибка или таймаут запроса.")
        status, payload = result
        if not 200 <= status < 300:
            return MasterInfo(available=False, note=f"Master недоступен: HTTP {status}.")
        data = payload if isinstance(payload, dict) else {}
        version = _str_or_none(data.get("version"))
        api_version = _str_or_none(data.get("api_version"))
        compatible = _compatible(api_version)
        note: str | None = None
        if api_version is None:
            note = "Master не сообщает версию API (роут-TBD §11.6.4) — совместимость не определена."
        elif compatible is False:
            note = (
                f"Версия API Master {api_version} несовместима с поддерживаемой мажорной "
                f"{SUPPORTED_MASTER_API_MAJOR} (§15)."
            )
        return MasterInfo(available=True, version=version, api_version=api_version, compatible=compatible, note=note)

    def health_snapshot(self) -> HealthSnapshot | None:
        """Обогащение health/history от Master (§11.6.4, заглушка роута).

        ``None`` — когда роута нет (404), Master недоступен, ответ не-JSON или
        не несёт ни одного известного поля. Это не ошибка команды: без источника
        история не показывается (§5.8).
        """
        try:
            result = self._get_json(HEALTH_SNAPSHOT_PATH)
        except PlatformError:
            return None
        if result is None:
            return None
        status, payload = result
        if status == 404:
            return None
        if not 200 <= status < 300 or not isinstance(payload, dict):
            return None
        state = _health_state(payload.get("state"))
        history = _str_or_none(payload.get("history"))
        observed_at = _datetime_or_none(payload.get("observed_at"))
        probe_match = payload.get("probe_match")
        if not isinstance(probe_match, bool):
            probe_match = None
        if state is None and history is None and observed_at is None and probe_match is None:
            return None
        return HealthSnapshot(state=state, history=history, observed_at=observed_at, probe_match=probe_match)

    def last_backups(self) -> list[BackupRow]:
        """Последний снапшот на сервис для секции ``backups`` (§3.3 tech spec P2).

        Перечисляет сервисы через ``GET /api/services`` и для каждого берёт самый
        свежий снапшот из ``GET /api/backups/{service}``. Недоступный Master или
        отказ перечисления → ``[]``; отказ по одному сервису — сервис пропускается
        (частичная деградация). ``ServiceRef.path`` синтезируется из имени: Master
        API не отдаёт файловые пути, потребитель сопоставляет по ``service.name``.
        """
        try:
            services_result = self._get_json(SERVICES_PATH)
        except PlatformError:
            return []
        if services_result is None:
            return []
        status, payload = services_result
        if not 200 <= status < 300 or not isinstance(payload, list):
            return []

        rows: list[BackupRow] = []
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            name = _str_or_none(entry.get("name"))
            visibility = _visibility(entry.get("visibility"))
            if name is None or visibility is None:
                continue
            snapshot = self._latest_snapshot(name)
            if snapshot is None:
                continue
            rows.append(self._backup_row(ServiceRef(name=name, path=Path(name), visibility=visibility), snapshot))
        return rows

    # --- HTTP -----------------------------------------------------------------

    def _resolve_config(self) -> AppConfig:
        """``AppConfig``: явный из конструктора или ленивый ``make_app_config()``.

        Raises:
            PlatformError: ``config_not_found``/``invalid_value`` — ops-конфиг/корень
                не разрешены (деградация обрабатывается вызывающим методом).
        """
        if self._config is not None:
            return self._config
        return make_app_config()

    def _get_json(self, path: str) -> tuple[int, _Json] | None:
        """Один GET к Master: ``(status, json)`` либо ``None`` при сетевой ошибке.

        Токен уходит только в заголовок ``Authorization``; в логи попадает лишь
        метод и URL (без заголовков). ``requests.RequestException`` гасится —
        типизированный отказ вместо traceback.
        """
        config = self._resolve_config()
        url = f"{config.master_url.rstrip('/')}{path}"
        headers = {"User-Agent": "Platform-CLI/2.0", "Accept": "application/json"}
        if config.api_token:
            headers["Authorization"] = f"Bearer {config.api_token}"
        getter = self._http_get if self._http_get is not None else requests.get
        try:
            response = getter(url, headers=headers, timeout=self._timeout, verify=config.ssl_verify)
        except requests.RequestException as exc:
            logger.debug("Master request failed: GET %s: %s", url, exc)
            return None
        return response.status_code, self._json_payload(response)

    @staticmethod
    def _json_payload(response: Any) -> _Json:
        """JSON-тело ответа или ``None``, если тело не JSON/пусто (не выдумываем)."""
        try:
            return response.json()
        except ValueError:
            return None

    def _latest_snapshot(self, service_name: str) -> dict[str, Any] | None:
        """Самый свежий снапшот сервиса по ``created_at``; ``None`` при отказе/пустоте."""
        try:
            result = self._get_json(BACKUPS_PATH_TEMPLATE.format(service=quote(service_name)))
        except PlatformError:
            return None
        if result is None:
            return None
        status, payload = result
        if not 200 <= status < 300 or not isinstance(payload, list):
            return None
        snapshots = [entry for entry in payload if isinstance(entry, dict)]
        if not snapshots:
            return None
        return max(
            snapshots, key=lambda entry: _datetime_or_none(entry.get("created_at")) or datetime.min.replace(tzinfo=UTC)
        )

    @staticmethod
    def _backup_row(service: ServiceRef, snapshot: dict[str, Any]) -> BackupRow:
        """``BackupSnapshotResponse`` Master → ``BackupRow`` (возраст, размер, время)."""
        created_at = _datetime_or_none(snapshot.get("created_at"))
        size = snapshot.get("size_bytes")
        return BackupRow(
            service=service,
            snapshot_id=_str_or_none(snapshot.get("snapshot_id")),
            created_at=created_at,
            age_s=_age_seconds(created_at),
            size=size if isinstance(size, int) and not isinstance(size, bool) else None,
        )
