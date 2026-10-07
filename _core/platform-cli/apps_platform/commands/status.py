"""Команда ``platform2 status``: тонкий Typer-обработчик и ``StatusUseCase`` (T9).

Сбор секций — §4.5 tech spec P2: параллельный опрос источников через
``ThreadPoolExecutor`` (N10) с **общим** дедлайном (``ctx.deadline_policy`` →
``UserPrefs.deadline_s``, §8.2); пробы — §4.6; матрица деградации — §9 tech
spec и §11.2 спеки. Use case не печатает (ADR-003): результат — ``StatusReport``,
рендер — реестр ``ctx.renderers`` (T11), запись в потоки — только ``cli.py``.

Матрица деградации §11.2 (status × источник):

===========  ==========  =================================================
Источник     Роль        Отказ → поведение секции
===========  ==========  =================================================
filesystem   обязателен  ``config_not_found``, exit 3 (не деградирует)
docker       опциональный  секции partial/unavailable, ``Observation`` с
                         причиной, exit 0; ``--strict`` → exit 3
caddy        опциональный  ``problems`` partial (проверки caddy/*
                         пропущены), exit 0; ``--strict`` → exit 3
master       опциональный  ``backups`` unavailable; ``health`` собирается
                         прямыми пробами без обогащения (C1, §2)
direct_probe опциональный  ``health`` partial/unavailable, причина в
                         ``Observation`` и в ``HealthResult.reason``
===========  ==========  =================================================

Правила состояния секции (``SectionResult.state``): ``unavailable`` — данных
нет ни от одного источника секции; ``partial`` — есть данные, но источник или
дедлайн не дали полного сбора; ``complete`` — сбор полон. ``complete: false``
отчёта — любая не-``complete`` секция (§8.3). Для ``health``: дедлайн →
``partial`` («незавершённые → unknown "дедлайн исчерпан"», §4.3); пробы
требовались, но невозможны и обогащения Master нет → ``unavailable``; только
конфигурационные/структурные факты (``not_configured``, «не задеплоен») →
``complete``.

Политика exit (§8.3, §12.4; владелец — :func:`exit_code`): по умолчанию
partial → exit 0 (с явным ``complete: false`` и причинами); ``--strict`` и
хотя бы одна ``unavailable``-секция → exit 3; partial даже под ``--strict`` —
exit 0; findings не влияют на exit status'а. Ошибки аргументов —
``section_unknown`` / ``service_not_found`` (exit 2, подсказка в hint). Команда
не вызывает prompt (``--yes``/``--no-input`` не нужны, §12.5).

Канонический порядок секций (§6): ``services, health, problems, resources,
backups``; порядок печати всегда канонический, ``resources`` собирается только
при явном ``--sections resources`` (дорогая: ``docker stats``, §8.1). Дефолт
секций — ``UserPrefs.sections`` (``services, health, problems``); неизвестная
секция в ``--sections`` → exit 2, в конфиге — терпимо (§8.2).

Пробы (§4.3/§4.6): цель — манифест (``container_name``, ``internal_port``,
``health.endpoint``) + факты Docker (IP, published); primary — IP контейнера +
``internal_port``, fallback — ``127.0.0.1:<host_port>``; HTTP-сервис с
``health.endpoint`` → GET (2xx → ok, иначе failing); запись ``routing`` типа
``port`` с ``internal_port`` → TCP-connect (``not_applicable``/failing);
``routing: none`` без заявленного порта и HTTP без ``health.endpoint`` →
``not_configured`` (пробы нет, §9.1: «health не настроен»); сервис без
контейнеров → ``unknown: сервис не задеплоен``; Docker недоступен →
``unknown: Docker недоступен``. ``unknown`` всегда несёт причину (§5.2).
Толкование §4.3 п.5: TCP-проба выполняется, когда ``internal_port`` заявлен
записью ``routing`` типа ``port``; ``routing: none`` не несёт записей и порта —
для него пробы нет (пример §9.1: imap-proxy — «health не настроен»).

URL-колонка — только из манифеста (§4.4): правило реализует
``sources/filesystem.url_columns`` и отдаётся портом в ``catalog()``; Caddy в
вычислении URL не участвует (§2 п.5). ``problems`` — строгое подмножество T8
по флагам реестра ``core.validators.CHECKS`` (``manifest/*``,
``caddy/duplicate-domain``, ``caddy/orphan-route``, ``network/membership``,
``runtime/running``; §15.1). Факты ``ComposeFacts`` для ``network.check`` status
не разбирает (вне бюджета §8.1): передаётся ``present=False`` —
``network/external`` в подмножество problems не входит.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import typer

from apps_platform.core import matching
from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CatalogEntry,
    ComposeFacts,
    ContainerFact,
    ContainerRef,
    Deadline,
    Finding,
    FindingLevel,
    HealthResult,
    HealthRow,
    HealthState,
    Observation,
    ObservationSource,
    ProbeKind,
    ProbeTarget,
    ResourceRow,
    Routing,
    SectionResult,
    SectionState,
    ServiceCatalog,
    ServiceManifest,
    ServiceMatch,
    ServiceRef,
    ServiceState,
    ServiceStatusRow,
    StatusReport,
    StatusSummary,
)
from apps_platform.core.validators import CHECKS
from apps_platform.core.validators import caddy as caddy_validators
from apps_platform.core.validators import manifest as manifest_validators
from apps_platform.core.validators import network as network_validators
from apps_platform.core.validators import runtime as runtime_validators
from apps_platform.ui import widgets

if TYPE_CHECKING:
    from apps_platform.cli import Ctx, GlobalOpts

logger = logging.getLogger(__name__)

#: Канонический порядок секций status (§6 tech spec P2) — порядок печати.
CANONICAL_SECTIONS: tuple[str, ...] = ("services", "health", "problems", "resources", "backups")

#: Число потоков параллельного опроса источников/проб (N10, §17.1).
_MAX_WORKERS: int = 10

#: Причина ``unknown``/``Observation`` при исчерпании общего дедлайна (§4.3).
_REASON_DEADLINE: str = "дедлайн исчерпан"

#: Причина ``unknown`` при недоступном Docker (§4.3 п.8, дословно).
_REASON_DOCKER: str = "Docker недоступен"

#: Причина ``unknown`` для сервиса без контейнеров (§4.3 п.7, дословно).
_REASON_NOT_DEPLOYED: str = "сервис не задеплоен"

#: ``Observation.note`` health при отсутствии обогащения Master (§7 tech spec).
_NOTE_NO_SNAPSHOT: str = "health-snapshot недоступен, обогащения нет"

#: ``Observation.note`` backups при пустом ответе Master (порт ``last_backups``).
_NOTE_NO_BACKUPS: str = "нет данных о снапшотах (Master недоступен или снапшотов нет)"

#: Человеческие причины маркеров ``manifest_issues()`` (закрытый набор T3).
_ISSUE_TEXT: dict[str, str] = {
    "invalid-yaml": "YAML не разобран",
    "invalid-name": "поле name отсутствует или не проходит правила имени",
    "invalid-visibility": "поле visibility отсутствует или вне закрытого набора",
    "invalid-routing": "поле routing структурно некорректно",
}

#: Маркер T3: ``service.yml`` отсутствует (совпадает с ``ISSUE_MISSING``).
_ISSUE_MISSING: str = "missing"


@dataclass(frozen=True)
class _ProbePlan:
    """Заявленная в манифесте цель пробы (§4.6): вид, порт, путь, контейнер."""

    kind: ProbeKind
    port: int
    path: str | None
    container_name: str | None


@dataclass(frozen=True)
class _Call:
    """Итог одного вызова опционального источника (§9): значение либо причина."""

    ok: bool
    value: Any = None
    error: BaseException | None = None
    timed_out: bool = False

    @classmethod
    def empty(cls) -> _Call:
        """Источник не запрашивался (его секция не в ``--sections``)."""
        return cls(ok=True)


@dataclass
class _ProbeFlags:
    """Флаги сбора health-секции для состояния ``partial``/``unavailable``."""

    probe_intent: int = 0
    probes_ran: int = 0
    probe_deadline: bool = False
    degraded: bool = False
    degraded_reason: str | None = None


def exit_code(report: StatusReport, *, strict: bool) -> int:
    """Политика exit status'а (§8.3, §12.4).

    Partial (``complete: false``) → exit 0 с явно описанными причинами;
    ``--strict`` и хотя бы одна ``unavailable``-секция → exit 3; partial даже
    под ``--strict`` — exit 0 (полный контроль полноты — ``complete`` в JSON).
    Findings не влияют на exit (для гейта — ``diag validate --fail-on``).
    """
    if strict and any(section.state is SectionState.UNAVAILABLE for section in report.sections.values()):
        return 3
    return 0


class StatusUseCase:
    """Сбор ``StatusReport`` по §4.5 tech spec P2 без печати (ADR-003).

    Порты берутся из ``Ctx`` (принцип §10.6: тесты подменяют адаптеры через
    конструктор ``build_ctx(adapters=…)``, не патчи). Файловая система —
    обязательный источник: её отказ — ``config_not_found`` (exit 3) и не
    деградирует в partial (матрица §11.2).
    """

    def __init__(self, ctx: Ctx) -> None:
        self._ctx = ctx

    def run(
        self,
        *,
        service: str | None = None,
        sections: str | Sequence[str] | None = None,
    ) -> StatusReport:
        """Собрать отчёт: секции, deadline, partial (§4.5–§4.6, §8.3).

        Args:
            service: имя одного сервиса (``platform2 status <SERVICE>``, §4);
                ``None`` — все сервисы discovery (core + public + internal).
            sections: запрошенные секции — строка через запятую или
                последовательность; ``None`` — ``UserPrefs.sections``.
                Неизвестная секция → ``PlatformError(section_unknown)``,
                exit 2 (в конфиге неизвестные секции терпимы, §8.2).

        Returns:
            ``StatusReport``: секции в каноническом порядке, provenance у
            каждой секции (``Observation`` обязателен для каждого опрошенного
            источника — и успех, и отказ), ``complete: false`` при любой
            не-complete секции.

        Raises:
            PlatformError: ``section_unknown`` / ``service_not_found`` (exit 2);
                ``config_not_found`` (exit 3) — файловая система недоступна.
        """
        started = time.monotonic()
        now = datetime.now(UTC)
        requested = self._requested_sections(sections)
        refs = self._list_refs()
        scope = self._resolve_scope(refs, service)
        manifests, issues, catalog = self._read_filesystem()
        return self._collect(
            scope,
            requested,
            manifests,
            issues,
            catalog,
            explicit_service=service is not None,
            now=now,
            started=started,
        )

    # --- аргументы и файловая система (обязательный источник) ---------------

    def _requested_sections(self, sections: str | Sequence[str] | None) -> tuple[str, ...]:
        """Запрошенные секции в каноническом порядке; CLI-опечатка → exit 2."""
        if sections is None:
            known = {name for name in self._ctx.config.user_prefs.sections if name in CANONICAL_SECTIONS}
            return tuple(name for name in CANONICAL_SECTIONS if name in known)
        raw = [item.strip() for item in sections.split(",")] if isinstance(sections, str) else list(sections)
        unknown = [name for name in raw if name and name not in CANONICAL_SECTIONS]
        if unknown:
            name = unknown[0]
            raise PlatformError(
                code="section_unknown",
                message=f"Неизвестная секция: {name!r}",
                object=name,
                hint=f"допустимые секции: {', '.join(CANONICAL_SECTIONS)}",
            )
        chosen = {name for name in raw if name}
        return tuple(name for name in CANONICAL_SECTIONS if name in chosen)

    def _list_refs(self) -> list[ServiceRef]:
        """Все сервисы проекта; отказ ФС → ``config_not_found`` (exit 3, §11.2)."""
        try:
            return self._ctx.discovery.list_services()
        except PlatformError as exc:
            if exc.code == "config_not_found":
                raise
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc.message}",
                cause=exc,
            ) from exc
        except Exception as exc:
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc}",
                cause=exc,
            ) from exc

    def _resolve_scope(self, refs: Sequence[ServiceRef], service: str | None) -> list[ServiceRef]:
        """Scope отчёта: один сервис (exit 2 при отсутствии) или все сервисы."""
        if service is None:
            return list(refs)
        for ref in refs:
            if ref.name == service:
                return [ref]
        raise PlatformError(
            code="service_not_found",
            message=f"Сервис {service!r} не найден",
            object=service,
            hint="platform2 service list --json",
        )

    def _read_filesystem(
        self,
    ) -> tuple[list[tuple[ServiceRef, ServiceManifest]], list[tuple[ServiceRef, str]], ServiceCatalog]:
        """Манифесты, маркеры битых манифестов и каталог URL (§4.4)."""
        try:
            manifests = self._ctx.discovery.list_manifests()
            issues = self._ctx.discovery.manifest_issues()
            catalog = self._ctx.discovery.catalog()
        except PlatformError as exc:
            if exc.code == "config_not_found":
                raise
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc.message}",
                cause=exc,
            ) from exc
        except Exception as exc:
            raise PlatformError(
                code="config_not_found",
                message=f"Каталог сервисов недоступен: {exc}",
                cause=exc,
            ) from exc
        return manifests, issues, catalog

    # --- параллельный сбор (N10) с общим дедлайном ---------------------------

    def _collect(
        self,
        scope: Sequence[ServiceRef],
        requested: Sequence[str],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[tuple[ServiceRef, str]],
        catalog: ServiceCatalog,
        *,
        explicit_service: bool,
        now: datetime,
        started: float,
    ) -> StatusReport:
        """Параллельный опрос источников (§4.5) → секции → сводка → отчёт."""
        deadline = self._ctx.deadline_policy.new_deadline()
        wanted = set(requested)
        need_docker = bool(wanted & {"services", "health", "problems", "resources"})
        need_caddy = "problems" in wanted
        need_probe_wave = "health" in wanted
        need_stats = "resources" in wanted
        need_snapshot = "health" in wanted
        need_backups = "backups" in wanted

        pool = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
        try:
            futures: dict[str, Any] = {}
            if need_docker:
                futures["docker"] = pool.submit(self._ctx.docker.container_facts)
            if need_caddy:
                futures["caddy"] = pool.submit(self._ctx.caddy.routes)
            if need_snapshot:
                futures["snapshot"] = pool.submit(self._ctx.master.health_snapshot)
            if need_backups:
                futures["backups"] = pool.submit(self._ctx.master.last_backups)
            calls = _await_all(futures, deadline)

            facts_result = calls.get("docker", _Call.empty())
            caddy_result = calls.get("caddy", _Call.empty())
            snapshot_result = calls.get("snapshot", _Call.empty())
            backups_result = calls.get("backups", _Call.empty())

            facts = facts_result.value if facts_result.ok else None
            matches, _unmatched = matching.match_containers(facts or [], scope)
            probe_rows, probe_flags = self._probe_wave(
                pool,
                deadline,
                scope,
                manifests,
                issues,
                matches,
                docker_ok=facts_result.ok,
                enabled=need_probe_wave,
            )
            if need_stats:
                stats_result = _await_one(pool.submit(self._ctx.docker.service_stats, matches), deadline)
            else:
                stats_result = _Call.empty()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        sections, summary, sources = self._build_sections(
            scope=scope,
            requested=requested,
            manifests=manifests,
            issues=issues,
            catalog=catalog,
            matches=matches,
            facts_result=facts_result,
            caddy_result=caddy_result,
            snapshot_result=snapshot_result,
            backups_result=backups_result,
            stats_result=stats_result,
            probe_rows=probe_rows,
            probe_flags=probe_flags,
            now=now,
        )
        complete = all(section.state is SectionState.COMPLETE for section in sections.values())
        return StatusReport(
            scope=list(scope) if explicit_service else None,
            complete=complete,
            sections=sections,
            summary=summary,
            sources=sources,
            elapsed_s=time.monotonic() - started,
        )

    def _probe_wave(
        self,
        pool: ThreadPoolExecutor,
        deadline: Deadline,
        scope: Sequence[ServiceRef],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[tuple[ServiceRef, str]],
        matches: Sequence[ServiceMatch],
        *,
        docker_ok: bool,
        enabled: bool,
    ) -> tuple[dict[str, HealthResult], _ProbeFlags]:
        """Пробы по сервисам параллельно (§4.6) → результаты и флаги сбора."""
        flags = _ProbeFlags()
        if not enabled:
            return {}, flags
        manifest_by_name = {ref.name: manifest for ref, manifest in manifests}
        issue_by_name = {ref.name: code for ref, code in issues}
        match_by_name = {match.service.name: match for match in matches}
        rows: dict[str, HealthResult] = {}
        futures: dict[str, Any] = {}
        for ref in scope:
            manifest = manifest_by_name.get(ref.name)
            if manifest is None:
                rows[ref.name] = _unknown_row(
                    self._unknown_manifest_reason(ref, issue_by_name), ObservationSource.FILESYSTEM
                )
                continue
            plan, issue = _probe_plan(manifest)
            if issue is not None:
                rows[ref.name] = _unknown_row(issue, ObservationSource.FILESYSTEM)
                continue
            if plan is None:
                rows[ref.name] = HealthResult(
                    state=HealthState.NOT_CONFIGURED,
                    source=ObservationSource.FILESYSTEM,
                    observed_at=datetime.now(UTC),
                )
                continue
            flags.probe_intent += 1
            if not docker_ok:
                _degrade(flags, _REASON_DOCKER)
                rows[ref.name] = _unknown_row(_REASON_DOCKER, ObservationSource.DOCKER)
                continue
            match = match_by_name.get(ref.name)
            if match is None or not match.containers:
                rows[ref.name] = _unknown_row(_REASON_NOT_DEPLOYED, ObservationSource.DOCKER)
                continue
            primary, fallback, target_error = _targets(plan, match)
            if primary is None and fallback is None:
                reason = target_error or "цель пробы не определена"
                _degrade(flags, reason)
                rows[ref.name] = _unknown_row(reason, ObservationSource.DIRECT_PROBE)
                continue
            if deadline.expired():
                flags.probe_deadline = True
                _degrade(flags, _REASON_DEADLINE)
                rows[ref.name] = _unknown_row(_REASON_DEADLINE, ObservationSource.DIRECT_PROBE)
                continue
            futures[ref.name] = pool.submit(_run_probe, self._ctx.prober, primary, fallback)
        for name, future in futures.items():
            call = _await_one(future, deadline)
            if call.timed_out:
                flags.probe_deadline = True
                _degrade(flags, _REASON_DEADLINE)
                rows[name] = _unknown_row(_REASON_DEADLINE, ObservationSource.DIRECT_PROBE)
            elif call.ok:
                flags.probes_ran += 1
                rows[name] = call.value
            else:
                reason = f"проба не удалась: {_reason(call.error)}"
                _degrade(flags, reason)
                rows[name] = _unknown_row(reason, ObservationSource.DIRECT_PROBE)
        return rows, flags

    @staticmethod
    def _unknown_manifest_reason(ref: ServiceRef, issue_by_name: Mapping[str, str]) -> str:
        """Причина ``unknown`` для неразобранного/отсутствующего манифеста."""
        code = issue_by_name.get(ref.name)
        if code is None or code == _ISSUE_MISSING:
            return "манифест отсутствует"
        return f"манифест не разобран ({_ISSUE_TEXT.get(code, code)})"

    # --- секции, сводка, источники ------------------------------------------

    def _build_sections(
        self,
        *,
        scope: Sequence[ServiceRef],
        requested: Sequence[str],
        manifests: Sequence[tuple[ServiceRef, ServiceManifest]],
        issues: Sequence[tuple[ServiceRef, str]],
        catalog: ServiceCatalog,
        matches: Sequence[ServiceMatch],
        facts_result: _Call,
        caddy_result: _Call,
        snapshot_result: _Call,
        backups_result: _Call,
        stats_result: _Call,
        probe_rows: Mapping[str, HealthResult],
        probe_flags: _ProbeFlags,
        now: datetime,
    ) -> tuple[dict[str, SectionResult], StatusSummary, list[ObservationSource]]:
        """Секции в каноническом порядке + сводка §4.2 + задействованные источники."""
        match_by_name = {match.service.name: match for match in matches}
        manifest_by_name = {ref.name: manifest for ref, manifest in manifests}
        issue_by_name = {ref.name: code for ref, code in issues}
        catalog_by_name = {entry.name: entry for entry in catalog.entries}
        single = len(scope) == 1

        service_rows = [
            _service_row(ref, match_by_name.get(ref.name), catalog_by_name.get(ref.name), docker_ok=facts_result.ok)
            for ref in scope
        ]
        health_rows = [HealthRow(service=ref, result=probe_rows[ref.name]) for ref in scope if ref.name in probe_rows]
        if single and snapshot_result.ok:
            health_rows = _enrich_history(health_rows, snapshot_result.value)
        problems_findings = self._problems_findings(
            scope=scope,
            manifest_by_name=manifest_by_name,
            issue_by_name=issue_by_name,
            matches=matches,
            caddy_result=caddy_result,
            facts_result=facts_result,
            single=single,
        )
        stats_rows: list[ResourceRow] = list(stats_result.value or []) if stats_result.ok else []
        if backups_result.ok:
            backup_rows = [row for row in (backups_result.value or []) if _in_scope(row.service, scope)]
        else:
            backup_rows = []

        builders: dict[str, Callable[[], SectionResult]] = {
            "services": lambda: _services_section(service_rows, facts_result, now),
            "health": lambda: _health_section(health_rows, probe_flags, snapshot_result, now, self._ctx),
            "problems": lambda: _problems_section(problems_findings, facts_result, caddy_result, now),
            "resources": lambda: _resources_section(stats_rows, stats_result, now),
            "backups": lambda: _backups_section(backup_rows, backups_result, now),
        }
        sections = {name: builders[name]() for name in CANONICAL_SECTIONS if name in requested}

        summary = _summary(scope, service_rows, health_rows, problems_findings)
        sources = _sources(
            facts_ok=facts_result.ok,
            caddy_queried="problems" in sections,
            caddy_ok=caddy_result.ok,
            probes_ran=probe_flags.probes_ran > 0,
            master_data=snapshot_result.ok and snapshot_result.value is not None,
            backups_data=bool(backup_rows),
        )
        return sections, summary, sources

    def _problems_findings(
        self,
        *,
        scope: Sequence[ServiceRef],
        manifest_by_name: Mapping[str, ServiceManifest],
        issue_by_name: Mapping[str, str],
        matches: Sequence[ServiceMatch],
        caddy_result: _Call,
        facts_result: _Call,
        single: bool,
    ) -> list[Finding]:
        """Problems — строгое подмножество T8 по флагам ``CHECKS`` (§15.1)."""
        findings: list[Finding] = []
        for ref in scope:
            if ref.name in manifest_by_name:
                findings.extend(manifest_validators.check(ref, manifest_by_name[ref.name]))
            elif ref.name in issue_by_name:
                code = issue_by_name[ref.name]
                if code == _ISSUE_MISSING:
                    findings.extend(manifest_validators.check(ref, None))
                else:
                    findings.extend(manifest_validators.check(ref, None, yaml_error=_ISSUE_TEXT.get(code, code)))
        if caddy_result.ok:
            findings.extend(caddy_validators.check(caddy_result.value or [], scope))
        if facts_result.ok:
            for match in matches:
                findings.extend(runtime_validators.check(match))
                compose = ComposeFacts(project=match.service.name, platform_network_external=False, present=False)
                findings.extend(network_validators.check(match, compose))
        selected = [finding for finding in findings if _problems_check(finding.check)]
        if single:
            selected = [finding for finding in selected if _in_scope(finding.service, scope)]
        return selected


def _degrade(flags: _ProbeFlags, reason: str) -> None:
    """Зафиксировать деградацию сбора health с первой причиной (Observation)."""
    flags.degraded = True
    if flags.degraded_reason is None:
        flags.degraded_reason = reason


def _unknown_row(reason: str, source: ObservationSource) -> HealthResult:
    """``HealthResult``-``unknown`` с обязательной причиной (§5.2)."""
    return HealthResult(state=HealthState.UNKNOWN, source=source, observed_at=datetime.now(UTC), reason=reason)


def _reason(exc: BaseException | None) -> str:
    """Человеческая причина отказа источника для ``Observation.note``."""
    if exc is None:
        return "источник недоступен"
    if isinstance(exc, PlatformError):
        return exc.message
    return f"{type(exc).__name__}: {exc}"


def _await_one(future: Any, deadline: Deadline) -> _Call:
    """Один future с остатком общего дедлайна; отказ/таймаут → типизированный итог."""
    try:
        return _Call(ok=True, value=future.result(timeout=max(0.0, deadline.remaining())))
    except TimeoutError:
        return _Call(ok=False, timed_out=True, error=PlatformError(code="internal_error", message=_REASON_DEADLINE))
    except Exception as exc:
        return _Call(ok=False, error=exc)


def _await_all(futures: Mapping[str, Any], deadline: Deadline) -> dict[str, _Call]:
    """Все futures с общим дедлайном (N10, §17.1)."""
    return {name: _await_one(future, deadline) for name, future in futures.items()}


def _probe_plan(manifest: ServiceManifest) -> tuple[_ProbePlan | None, str | None]:
    """План пробы из манифеста (§4.6): ``(план, причина «проба невозможна»)``.

    ``(None, None)`` — health не настроен (HTTP без ``health.endpoint`` либо
    ``routing: none`` без заявленного порта — пробы нет, §9.1).
    """
    entries = manifest.routing or ()
    if manifest.health_endpoint is not None:
        entry = next((item for item in entries if item.internal_port is not None), None)
        if entry is None or entry.container_name is None:
            return None, "health.endpoint задан, но цель пробы не определена (internal_port/container_name)"
        plan = _ProbePlan(
            kind=ProbeKind.HTTP,
            port=entry.internal_port,
            path=manifest.health_endpoint,
            container_name=entry.container_name,
        )
        return plan, None
    entry = next((item for item in entries if item.type is Routing.PORT and item.internal_port is not None), None)
    if entry is not None:
        plan = _ProbePlan(kind=ProbeKind.TCP, port=entry.internal_port, path=None, container_name=entry.container_name)
        return plan, None
    return None, None


def _targets(plan: _ProbePlan, match: ServiceMatch) -> tuple[ProbeTarget | None, ProbeTarget | None, str | None]:
    """Цели пробы: primary IP контейнера, fallback ``127.0.0.1:<host_port>`` (§4.3)."""
    container = _target_container(match, plan.container_name)
    if container is None:
        return None, None, f"контейнер {plan.container_name!r} не найден среди контейнеров сервиса"
    ip = _container_ip(container)
    primary = ProbeTarget(host=ip, port=plan.port, kind=plan.kind, path=plan.path) if ip is not None else None
    host_port = next((host for host, container_port in container.published_ports if container_port == plan.port), None)
    fallback = None
    if host_port is not None:
        fallback = ProbeTarget(host="127.0.0.1", port=host_port, kind=plan.kind, path=plan.path)
    if primary is None and fallback is None:
        return None, None, "цель пробы не определена (нет IP контейнера и published-порта)"
    return primary, fallback, None


def _target_container(match: ServiceMatch, container_name: str | None) -> ContainerFact | None:
    """Контейнер цели пробы: по имени из routing либо единственный контейнер сервиса."""
    if container_name is not None:
        for container in match.containers:
            if container.name == container_name:
                return container
        return None
    return match.containers[0] if len(match.containers) == 1 else None


def _container_ip(container: ContainerFact) -> str | None:
    """IP контейнера из фактов: предпочтительно ``platform_network``, иначе первая сеть."""
    if container.networks.get("platform_network"):
        return container.networks["platform_network"]
    for name in sorted(container.networks):
        if container.networks[name]:
            return container.networks[name]
    return None


def _run_probe(prober: Any, primary: ProbeTarget | None, fallback: ProbeTarget | None) -> HealthResult:
    """Проба primary → fallback при отказе primary (§4.3 п.3)."""
    result = prober.probe(primary) if primary is not None else None
    if result is not None and result.state is not HealthState.FAILING:
        return result
    if fallback is not None:
        return prober.probe(fallback)
    if result is not None:
        return result
    return _unknown_row("цель пробы не определена", ObservationSource.DIRECT_PROBE)


def _enrich_history(rows: Sequence[HealthRow], snapshot: Any) -> list[HealthRow]:
    """Обогащение истории Master (§4.3, §11.6.4): только при однозначной атрибуции.

    Снапшот-заглушка не несёт имени сервиса: история дописывается в строку
    только для scope одного сервиса, где атрибуция однозначна (§5.8 — ничего
    не выдумываем); состояние строки остаётся результатом пробы (primary —
    прямая проба, §8.1/Q2).
    """
    if snapshot is None or not getattr(snapshot, "history", None):
        return list(rows)
    return [replace(row, result=replace(row.result, history=snapshot.history)) for row in rows]


def _service_row(
    ref: ServiceRef,
    match: ServiceMatch | None,
    entry: CatalogEntry | None,
    *,
    docker_ok: bool,
) -> ServiceStatusRow:
    """Строка секции services (§3.3): URL только из манифеста (§4.4).

    ``aggregate_service_state`` возвращает ``(state, причина)``; причина
    ``unknown`` остаётся у T2 — модель ``ServiceStatusRow`` (T1) поля причины
    не несёт (§5.2 выполняется на уровне ``health``/``Observation``).
    """
    containers = [
        ContainerRef(name=c.name, state=c.state, health=c.health, restart_count=c.restart_count)
        for c in (match.containers if match is not None else [])
    ]
    if docker_ok and match is not None:
        state, _state_reason = matching.aggregate_service_state(match.containers)
    else:
        state = ServiceState.UNKNOWN
    return ServiceStatusRow(
        service=ref,
        visibility=ref.visibility,
        state=state,
        routing_label=entry.routing_label if entry is not None else widgets.NO_URL_LABEL,
        url=entry.url if entry is not None else None,
        containers=containers,
    )


def _in_scope(ref: ServiceRef | None, scope: Sequence[ServiceRef]) -> bool:
    """Принадлежит ли finding/строка scope (один сервис — строго по имени)."""
    if ref is None:
        return len(scope) != 1
    return any(item.name == ref.name for item in scope)


def _problems_check(check_id: str) -> bool:
    """``True`` для проверок, входящих в секцию problems (реестр §3.4/§15.1)."""
    spec = CHECKS.get(check_id)
    return bool(spec is not None and spec.in_problems)


def _source_note(call: _Call) -> str | None:
    """``Observation.note`` источника: причина отказа либо ``None`` (успех)."""
    if call.ok:
        return None
    if call.timed_out:
        return _REASON_DEADLINE
    return _reason(call.error)


def _services_section(rows: Sequence[ServiceStatusRow], facts_result: _Call, now: datetime) -> SectionResult:
    """Секция services (§3.3): ФС + Docker; отказ Docker → partial с причиной."""
    observations = [
        Observation(source=ObservationSource.FILESYSTEM, observed_at=now),
        Observation(source=ObservationSource.DOCKER, observed_at=now, note=_source_note(facts_result)),
    ]
    state = SectionState.COMPLETE if facts_result.ok else SectionState.PARTIAL
    return SectionResult(state=state, data=list(rows), observations=observations)


def _health_section(
    rows: Sequence[HealthRow],
    flags: _ProbeFlags,
    snapshot_result: _Call,
    now: datetime,
    ctx: Ctx,
) -> SectionResult:
    """Секция health (§4.6, C1): пробы primary, Master — обогащение с provenance."""
    observations: list[Observation] = []
    if flags.probe_intent or flags.probes_ran:
        note = None
        if flags.probe_deadline:
            note = _REASON_DEADLINE
        elif flags.degraded and flags.probes_ran == 0:
            note = f"проба не выполнена: {flags.degraded_reason or _REASON_DOCKER}"
        observations.append(Observation(source=ObservationSource.DIRECT_PROBE, observed_at=now, note=note))
    observations.append(_master_observation(snapshot_result, now=now, ctx=ctx))

    snapshot = snapshot_result.value if snapshot_result.ok else None
    master_data = snapshot_result.ok and snapshot is not None
    if flags.probe_deadline:
        state = SectionState.PARTIAL
    elif flags.probes_ran > 0 or master_data:
        state = SectionState.PARTIAL if flags.degraded else SectionState.COMPLETE
    elif flags.probe_intent > 0 and flags.degraded:
        state = SectionState.UNAVAILABLE
    else:
        state = SectionState.COMPLETE
    data = list(rows) if state is not SectionState.UNAVAILABLE else None
    return SectionResult(state=state, data=data, observations=observations)


def _master_observation(snapshot_result: _Call, *, now: datetime, ctx: Ctx) -> Observation:
    """Наблюдение Master секции health: обогащение либо причина его отсутствия."""
    snapshot = snapshot_result.value if snapshot_result.ok else None
    if snapshot_result.timed_out:
        return Observation(source=ObservationSource.MASTER, observed_at=now, note=_REASON_DEADLINE)
    if not snapshot_result.ok:
        return Observation(source=ObservationSource.MASTER, observed_at=now, note=_reason(snapshot_result.error))
    if snapshot is None:
        return Observation(source=ObservationSource.MASTER, observed_at=now, note=_NOTE_NO_SNAPSHOT)
    observed_at = snapshot.observed_at if snapshot.observed_at is not None else now
    stale = (now - observed_at).total_seconds() > ctx.config.user_prefs.stale_after_s
    return Observation(source=ObservationSource.MASTER, observed_at=observed_at, stale=stale, note=snapshot.note)


def _problems_section(
    findings: Sequence[Finding],
    facts_result: _Call,
    caddy_result: _Call,
    now: datetime,
) -> SectionResult:
    """Секция problems (§15.1): проверки по данным; отказ источника → partial."""
    observations = [
        Observation(source=ObservationSource.FILESYSTEM, observed_at=now),
        Observation(source=ObservationSource.DOCKER, observed_at=now, note=_source_note(facts_result)),
        Observation(source=ObservationSource.CADDY, observed_at=now, note=_source_note(caddy_result)),
    ]
    state = SectionState.COMPLETE if facts_result.ok and caddy_result.ok else SectionState.PARTIAL
    return SectionResult(state=state, data=list(findings), observations=observations)


def _resources_section(rows: Sequence[ResourceRow], stats_result: _Call, now: datetime) -> SectionResult:
    """Секция resources (§8.1, дорогая): единственный источник — Docker."""
    observations = [Observation(source=ObservationSource.DOCKER, observed_at=now, note=_source_note(stats_result))]
    if stats_result.ok:
        return SectionResult(state=SectionState.COMPLETE, data=list(rows), observations=observations)
    return SectionResult(state=SectionState.UNAVAILABLE, observations=observations)


def _backups_section(rows: Sequence[BackupRow], backups_result: _Call, now: datetime) -> SectionResult:
    """Секция backups (§8.1): Master — единственный источник; нет данных → unavailable."""
    if backups_result.ok and rows:
        observation = Observation(source=ObservationSource.MASTER, observed_at=now)
        return SectionResult(state=SectionState.COMPLETE, data=list(rows), observations=[observation])
    if backups_result.ok:
        note = _NOTE_NO_BACKUPS
    else:
        note = _REASON_DEADLINE if backups_result.timed_out else _reason(backups_result.error)
    return SectionResult(
        state=SectionState.UNAVAILABLE,
        observations=[Observation(source=ObservationSource.MASTER, observed_at=now, note=note)],
    )


def _summary(
    scope: Sequence[ServiceRef],
    rows: Sequence[ServiceStatusRow],
    health_rows: Sequence[HealthRow],
    problems: Sequence[Finding],
) -> StatusSummary:
    """Сводка §4.2: N из M работают, K требуют внимания, число problems."""
    state_by_name = {row.service.name: row.state for row in rows}
    failing = {row.service.name for row in health_rows if row.result.state is HealthState.FAILING}
    error_names = {
        finding.service.name
        for finding in problems
        if finding.level is FindingLevel.ERROR and finding.service is not None
    }
    attention_states = {ServiceState.EXITED, ServiceState.UNHEALTHY, ServiceState.CRASH_LOOP}
    attention = 0
    running = 0
    for ref in scope:
        state = state_by_name.get(ref.name)
        if state is ServiceState.RUNNING:
            running += 1
        if ref.name in failing or ref.name in error_names or state in attention_states:
            attention += 1
    return StatusSummary(
        services_total=len(scope),
        services_running=running,
        attention=attention,
        problems=len(problems),
    )


def _sources(
    *,
    facts_ok: bool,
    caddy_queried: bool,
    caddy_ok: bool,
    probes_ran: bool,
    master_data: bool,
    backups_data: bool,
) -> list[ObservationSource]:
    """Источники, задействованные в сборе (§3.3): успешно давшие данные."""
    used: list[ObservationSource] = [ObservationSource.FILESYSTEM]
    if facts_ok:
        used.append(ObservationSource.DOCKER)
    if caddy_queried and caddy_ok:
        used.append(ObservationSource.CADDY)
    if probes_ran:
        used.append(ObservationSource.DIRECT_PROBE)
    if master_data or backups_data:
        used.append(ObservationSource.MASTER)
    return used


def _handle(*, service: str | None, sections: str | None, strict: bool, opts: GlobalOpts | None) -> int:
    """Тонкий обработчик Typer: сбор → рендер (ADR-003) → exit-политика §8.3."""
    from apps_platform.cli import GlobalOpts as _GlobalOpts
    from apps_platform.cli import build_ctx, emit

    active = opts if opts is not None else _GlobalOpts()
    ctx = build_ctx(active)
    report = StatusUseCase(ctx).run(service=service, sections=sections)
    emit(ctx.renderers[StatusReport].render(report))
    return exit_code(report, strict=strict)


def register(app: typer.Typer, opts: GlobalOpts | None = None) -> None:
    """Регистрирует команду ``platform2 status``.

    Вызывается после заглушек §7.5: поздняя регистрация в Typer перезаписывает
    дубль ``status``. Так как ``status`` в P2 — настоящая команда (§7.2), она
    **видима** в ``platform2 --help``; скрытыми остаются только заглушки §7.5.
    """

    @app.command(name="status")
    def status(
        service: str | None = typer.Argument(None, metavar="SERVICE", help="Имя сервиса; без аргумента — все сервисы"),
        sections: str | None = typer.Option(
            None, "--sections", metavar="LIST", help=f"Секции через запятую: {', '.join(CANONICAL_SECTIONS)}"
        ),
        strict: bool = typer.Option(False, "--strict", help="Exit 3 при недоступной секции (для cron/CI)"),
    ) -> int:
        """Обзор состояния платформы: сервисы, health, проблемы (секции §8.1)."""
        return _handle(service=service, sections=sections, strict=strict, opts=opts)
