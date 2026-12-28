"""Адаптер порта ``MasterGateway`` (T7): синхронный клиент Master API на ``requests``.

``platform2 info``, секция ``health`` (обогащение) и секция ``backups`` читают
Master через этот адаптер. Реализация — на ``requests`` (ADR-001: синхронное
ядро + потоки, без asyncio); v1-клиент ``api_client.py`` (aiohttp) **не
импортируется** — v2 не зависит от aiohttp (§10.5, критерий T7).

Деградация (§11.2, матрица «команда × источник»; ADR-007 §2/§3): Master —
**опциональный** источник для ``status``/``info``. Любой отказ (DNS /
connection refused / timeout / HTTP-ошибка / битый JSON) не бросает наружу и
не маскируется под успех; причина и ``failure_kind`` не теряются на границе:

- ``info(ctx)`` → ``MasterInfo`` с ``http_status``/``failure_kind`` (report-модель,
  всегда exit 0);
- ``health_snapshot(ctx)`` → ``SourceOutcome[HealthSnapshot]``: 404/не-2xx →
  ``unavailable`` (reason «404»/«HTTP 500», ``failure_kind=http_non_2xx``);
  transport → ``transport_unreachable``/``timeout``; пустой успешный ответ →
  ``empty``;
- ``last_backups(ctx)`` → ``SourceOutcome[list[BackupRow]]``: отказ
  перечисления/транспорта → ``unavailable``; отказ по отдельным сервисам →
  ``partial`` с ``failed_items`` и успешными ``data`` (X10: без батч-эндпоинта
  Master).

Ретраев нет: на каждый вызов — ровно одна попытка (спека T7); бюджет времени
на запрос — ``min(MASTER_TIMEOUT, ctx.remaining())``; нулевой остаток
``ExecutionContext`` → отказ без I/O. Кэширования нет (P5).

Токен (§16): только из ``AppConfig.api_token`` (env ``PLATFORM_API_TOKEN``);
передаётся в заголовке ``Authorization`` и **никогда** не попадает в логи,
``note`` и тексты ошибок. ``AppConfig.api_token`` имеет ``repr=False``.

Контракт роутов (роуты, не определённые Master, — заглушки §11.6.4):

- ``info()`` — ``GET /healthz`` (liveness, без авторизации). ``version`` и
  ``api_version`` читаются из ответа, **если** Master их сообщает; иначе —
  честные ``None`` (ничего не выдумываем). ``compatible`` — сравнение
  major-версии API с ``SUPPORTED_MASTER_API_MAJOR`` (§15 tech spec P2).
- ``health_snapshot()`` — ``GET /api/health/snapshot`` (заглушка §11.6.4):
  у Master явный роут-заглушка → 404 → ``unavailable`` с reason «404»;
  это не ошибка команды.
- ``last_backups()`` — перечисляет сервисы через ``GET /api/services`` и берёт
  последний снапшот каждого через ``GET /api/backups/{service}`` (роут v1
  ``api_client.list_backups``), выбирая самый свежий по ``created_at``.
  ``ServiceRef.path`` синтезируется из имени, т.к. Master API не отдаёт
  файловые пути: потребитель сопоставляет строки по ``service.name``.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import requests
from urllib3.exceptions import InsecureRequestWarning

from apps_platform.config import AppConfig
from apps_platform.core.models import (
    BackupRow,
    ExecutionContext,
    FailedItem,
    FailureKind,
    HealthSnapshot,
    HealthState,
    MasterInfo,
    ServiceRef,
    SourceOutcome,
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

#: Причина отказа при нулевом остатке бюджета (ADR-007 §4).
_REASON_DEADLINE: Final[str] = "deadline expired"

#: Подменяемая граница HTTP: тесты передают fake-getter через конструктор.
Getter = Callable[..., Any]

#: JSON-значение ответа Master (объект/массив/скаляр) либо ``None`` для не-JSON.
_Json = Any


@dataclass(frozen=True)
class _Fetch:
    """Результат одного HTTP-запроса: статус+JSON либо типизированный отказ."""

    status: int | None = None
    payload: _Json = None
    failure_kind: FailureKind | None = None
    error: str | None = None


@dataclass(frozen=True)
class _SnapshotLookup:
    """Результат запроса снапшотов одного сервиса."""

    snapshot: dict[str, Any] | None = None
    failure_kind: FailureKind | None = None
    error: str | None = None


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


def _classify_error(exc: BaseException) -> FailureKind:
    """Классификация сетевой ошибки запроса (ADR-007 §3)."""
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return FailureKind.TIMEOUT
    if isinstance(exc, (requests.RequestException, OSError)):
        return FailureKind.TRANSPORT_UNREACHABLE
    return FailureKind.UNKNOWN


def _request_error(exc: BaseException, kind: FailureKind) -> str:
    """Человекочитаемая причина сетевого отказа (без токена)."""
    if kind is FailureKind.TIMEOUT:
        return f"Master недоступен: таймаут запроса ({exc})."
    if kind is FailureKind.TRANSPORT_UNREACHABLE:
        return f"Master недоступен: сетевая ошибка ({type(exc).__name__}: {exc})."
    return f"Master недоступен: {type(exc).__name__}: {exc}."


class MasterAdapter:
    """Адаптер порта ``MasterGateway`` (T7): синхронный Master API на ``requests``.

    Контракт (§4.3/ADR-007 §2): ``info(ctx)`` / ``health_snapshot(ctx)`` /
    ``last_backups(ctx)``. Синхронно (ADR-001); одна попытка на вызов без
    ретраев; бюджет времени на запрос — ``min(MASTER_TIMEOUT, ctx.remaining())``.
    Деградация — см. docstring модуля (§11.2).

    ``config`` обязателен (``AppConfig`` из composition root, ADR-007 §1):
    ``master_url``/``ssl_verify``/``api_token`` берутся из уже резолвленного
    конфига. Сетевые/HTTP-отказы деградируют в типизированный ответ/outcome,
    не исключение (деградация §11.2).
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        timeout: float = MASTER_TIMEOUT,
        http_get: Getter | None = None,
    ) -> None:
        """Адаптер с обязательным ``AppConfig`` и подменяемой HTTP-границей ``http_get``.

        ``http_get`` по умолчанию — ``requests.get``; тесты подменяют границы
        через конструктор, без патчей внутренних имён (принцип P1 №6).
        """
        self._config = config
        self._timeout = timeout
        self._http_get = http_get

    # --- порт MasterGateway ---------------------------------------------------

    def info(self, ctx: ExecutionContext | None = None) -> MasterInfo:
        """Отчёт Master: доступность, версия, API-версия, совместимость (§5.2).

        Никогда не бросает: недоступность/HTTP-ошибка → ``available=False`` с
        причиной, ``http_status`` и ``failure_kind`` (``info`` — отчёт, всегда
        exit 0). ``compatible`` — по major ``api_version`` (§15 tech spec P2);
        не сообщается → ``None``.
        """
        fetch = self._get_json(INFO_PATH, ctx)
        if fetch.status is None:
            return MasterInfo(
                available=False,
                note=fetch.error or "Master недоступен: сетевая ошибка или таймаут запроса.",
                failure_kind=fetch.failure_kind or FailureKind.UNKNOWN,
            )
        if not 200 <= fetch.status < 300:
            return MasterInfo(
                available=False,
                note=f"Master недоступен: HTTP {fetch.status}.",
                http_status=fetch.status,
                failure_kind=FailureKind.HTTP_NON_2XX,
            )
        data = fetch.payload if isinstance(fetch.payload, dict) else {}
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
        return MasterInfo(
            available=True,
            version=version,
            api_version=api_version,
            compatible=compatible,
            note=note,
            http_status=fetch.status,
        )

    def health_snapshot(self, ctx: ExecutionContext | None = None) -> SourceOutcome[HealthSnapshot]:
        """Обогащение health/history от Master (§11.6.4, заглушка роута).

        404 → ``unavailable`` с reason «404»; прочие не-2xx → reason «HTTP <код>»;
        ``failure_kind=http_non_2xx``; сетевой отказ → ``transport_unreachable``/
        ``timeout``; пустой успешный ответ → ``empty``. Это не ошибка команды:
        без источника история не показывается (§5.8).
        """
        now = datetime.now(UTC)
        fetch = self._get_json(HEALTH_SNAPSHOT_PATH, ctx)
        if fetch.status is None:
            return SourceOutcome.unavailable(
                reason=fetch.error or "Master недоступен",
                failure_kind=fetch.failure_kind or FailureKind.UNKNOWN,
                observed_at=now,
            )
        if fetch.status == 404:
            return SourceOutcome.unavailable(
                reason="404",
                failure_kind=FailureKind.HTTP_NON_2XX,
                observed_at=now,
            )
        if not 200 <= fetch.status < 300:
            return SourceOutcome.unavailable(
                reason=f"HTTP {fetch.status}",
                failure_kind=FailureKind.HTTP_NON_2XX,
                observed_at=now,
            )
        if not isinstance(fetch.payload, dict):
            return SourceOutcome.unavailable(
                reason="health-snapshot: неожиданный формат ответа",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )
        payload = fetch.payload
        state = _health_state(payload.get("state"))
        history = _str_or_none(payload.get("history"))
        observed_at = _datetime_or_none(payload.get("observed_at"))
        probe_match = payload.get("probe_match")
        if not isinstance(probe_match, bool):
            probe_match = None
        if state is None and history is None and observed_at is None and probe_match is None:
            return SourceOutcome.empty(data=None, reason="health-snapshot пуст", observed_at=now)
        return SourceOutcome.success(
            HealthSnapshot(state=state, history=history, observed_at=observed_at, probe_match=probe_match),
            observed_at=now,
        )

    def last_backups(self, ctx: ExecutionContext | None = None) -> SourceOutcome[list[BackupRow]]:
        """Последний снапшот на сервис для секции ``backups`` (§3.3 tech spec P2).

        Перечисляет сервисы через ``GET /api/services`` и для каждого берёт самый
        свежий снапшот из ``GET /api/backups/{service}``. Отказ перечисления или
        транспорта → ``unavailable``; отказ по отдельным сервисам → ``partial``
        с ``failed_items`` и успешными ``data`` (X10: без батч-эндпоинта Master).
        ``ServiceRef.path`` синтезируется из имени: Master API не отдаёт файловые
        пути, потребитель сопоставляет по ``service.name``.
        """
        now = datetime.now(UTC)
        fetch = self._get_json(SERVICES_PATH, ctx)
        if fetch.status is None:
            return SourceOutcome.unavailable(
                reason=fetch.error or "Master недоступен",
                failure_kind=fetch.failure_kind or FailureKind.UNKNOWN,
                observed_at=now,
            )
        if not 200 <= fetch.status < 300:
            return SourceOutcome.unavailable(
                reason=f"HTTP {fetch.status}",
                failure_kind=FailureKind.HTTP_NON_2XX,
                observed_at=now,
            )
        if not isinstance(fetch.payload, list):
            return SourceOutcome.unavailable(
                reason="список сервисов не разобран",
                failure_kind=FailureKind.UNKNOWN,
                observed_at=now,
            )

        services: list[tuple[str, Visibility]] = []
        for entry in fetch.payload:
            if not isinstance(entry, dict):
                continue
            name = _str_or_none(entry.get("name"))
            visibility = _visibility(entry.get("visibility"))
            if name is None or visibility is None:
                continue
            services.append((name, visibility))
        if not services:
            return SourceOutcome.empty(data=[], observed_at=now)

        rows: list[BackupRow] = []
        failed: list[FailedItem] = []
        for name, visibility in services:
            if ctx is not None and ctx.remaining() <= 0:
                item = FailedItem(item_id=name, reason=_REASON_DEADLINE, failure_kind=FailureKind.TIMEOUT)
                failed.append(item)
                if rows:
                    return SourceOutcome.partial(
                        data=rows,
                        reason=_REASON_DEADLINE,
                        failure_kind=FailureKind.TIMEOUT,
                        failed_items=tuple(failed),
                        observed_at=now,
                    )
                return SourceOutcome.unavailable(
                    reason=_REASON_DEADLINE,
                    failure_kind=FailureKind.TIMEOUT,
                    observed_at=now,
                    failed_items=tuple(failed),
                )
            lookup = self._latest_snapshot(name, ctx)
            if lookup.failure_kind is not None or lookup.error is not None:
                failed.append(
                    FailedItem(
                        item_id=name,
                        reason=lookup.error or "ошибка запроса",
                        failure_kind=lookup.failure_kind or FailureKind.UNKNOWN,
                    )
                )
                continue
            if lookup.snapshot is None:
                continue
            service_ref = ServiceRef(name=name, path=Path(name), visibility=visibility)
            rows.append(self._backup_row(service_ref, lookup.snapshot))

        if failed:
            first_kind = failed[0].failure_kind or FailureKind.UNKNOWN
            reason = "; ".join(f"{item.item_id}: {item.reason}" for item in failed)
            if rows:
                return SourceOutcome.partial(
                    data=rows,
                    reason=reason,
                    failure_kind=first_kind,
                    failed_items=tuple(failed),
                    observed_at=now,
                )
            return SourceOutcome.unavailable(
                reason=reason,
                failure_kind=first_kind,
                observed_at=now,
                failed_items=tuple(failed),
            )
        if rows:
            return SourceOutcome.success(rows, observed_at=now)
        return SourceOutcome.empty(data=[], observed_at=now)

    # --- HTTP -----------------------------------------------------------------

    def _get_json(self, path: str, ctx: ExecutionContext | None = None) -> _Fetch:
        """Один GET к Master: статус+JSON либо типизированный отказ (без исключений).

        Токен уходит только в заголовок ``Authorization``; в логи попадает лишь
        метод и URL (без заголовков). ``requests.RequestException``/сетевые
        ошибки гасятся — типизированный ``failure_kind`` вместо traceback.
        Нулевой остаток ``ExecutionContext`` → отказ без I/O.
        """
        timeout = self._timeout
        if ctx is not None:
            remaining = ctx.remaining()
            if remaining <= 0:
                return _Fetch(
                    failure_kind=FailureKind.TIMEOUT,
                    error="Master недоступен: deadline expired.",
                )
            timeout = min(self._timeout, remaining)
        config = self._config
        url = f"{config.master_url.rstrip('/')}{path}"
        headers = {"User-Agent": "Platform-CLI/2.0", "Accept": "application/json"}
        if config.api_token:
            headers["Authorization"] = f"Bearer {config.api_token}"
        getter = self._http_get if self._http_get is not None else requests.get
        try:
            response = self._call_getter(getter, url, headers=headers, timeout=timeout, verify=config.ssl_verify)
        except Exception as exc:  # сетевые/транспортные ошибки → типизированный отказ
            logger.debug("Master request failed: GET %s: %s", url, exc)
            kind = _classify_error(exc)
            return _Fetch(failure_kind=kind, error=_request_error(exc, kind))
        return _Fetch(status=response.status_code, payload=self._json_payload(response))

    def _call_getter(self, getter: Getter, url: str, **kwargs: Any) -> Any:
        """Один GET; при выключенной проверке TLS подавить только ``InsecureRequestWarning``.

        ``PLATFORM_SSL_VERIFY=false`` — осознанная политика оператора:
        urllib3-предупреждение о непроверенном сертификате только шумит в
        выводе CLI. Подавляется узко вокруг запроса и только этот класс
        warning; прочие предупреждения не скрываются.
        """
        if self._config.ssl_verify:
            return getter(url, **kwargs)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=InsecureRequestWarning)
            return getter(url, **kwargs)

    @staticmethod
    def _json_payload(response: Any) -> _Json:
        """JSON-тело ответа или ``None``, если тело не JSON/пусто (не выдумываем)."""
        try:
            return response.json()
        except ValueError:
            return None

    def _latest_snapshot(self, service_name: str, ctx: ExecutionContext | None = None) -> _SnapshotLookup:
        """Самый свежий снапшот сервиса по ``created_at``; отказ → типизированная причина."""
        fetch = self._get_json(BACKUPS_PATH_TEMPLATE.format(service=quote(service_name)), ctx)
        if fetch.status is None:
            return _SnapshotLookup(
                failure_kind=fetch.failure_kind or FailureKind.UNKNOWN,
                error=fetch.error or "Master недоступен",
            )
        if not 200 <= fetch.status < 300:
            return _SnapshotLookup(failure_kind=FailureKind.HTTP_NON_2XX, error=f"HTTP {fetch.status}")
        if not isinstance(fetch.payload, list):
            return _SnapshotLookup(failure_kind=FailureKind.UNKNOWN, error="список снапшотов не разобран")
        snapshots = [entry for entry in fetch.payload if isinstance(entry, dict)]
        if not snapshots:
            return _SnapshotLookup()
        latest = max(
            snapshots,
            key=lambda entry: _datetime_or_none(entry.get("created_at")) or datetime.min.replace(tzinfo=UTC),
        )
        return _SnapshotLookup(snapshot=latest)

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
