"""JSON-рендерер: ошибки и отчёты P2 — схемы §7 tech spec P2 (schema_version 1).

Машинный контракт (§12.2): успешный ``--json`` — **только JSON в stdout**,
корень всегда объект с ``schema_version``; top-level массив запрещён; human-текст
в stdout не смешивается (прогресс/warnings — stderr, печатает ``cli.py``).
Цвет/ANSI не применяются — JSON должен парситься как есть.

Схемы §7 дословно (содержимое не расширять):

- ``service list``: ``{schema_version, source, observed_at, services:[{name,
  visibility, routing, url, path, routes:[…]}]}``; ``routing`` — машинное
  значение маршрута (``domain|subfolder|port|none``) или ``null`` (поле
  забыто/манифест не разобран — §5.8); записи ``routes`` — только заполненные
  поля записи routing;
- ``status``: ``{schema_version, scope, complete, sources, elapsed_s, sections,
  summary}``; секция — ``{state, data?, observations?, findings?}``; у
  observation ``{source, stale, note}`` + аддитивный ``failure_kind``
  (§3.3.6, schema_version=1); findings — в ValidationReport-виде §10.4 плюс
  ``cost`` из реестра проверок рядом с ``check`` (§3.4); новые поля
  ``ServiceStatusRow.reason``, ``HealthResult.failure_kind/history_*`` —
  аддитивны;
- ``info``: ``{schema_version, cli_version, project_root, project_root_source,
  paths, dependencies, environment}`` (§7: ``version: null`` допустим,
  отсутствующий ``note`` не изобретается; ``paths`` содержит резолвленные
  ``AppConfig``-пути, у зависимостей аддитивно ``failure_kind``/``http_status``).

Timestamps — ISO-8601 UTC со ``Z``; длительности — секунды числом (§7.6).
Печати нет — результат возвращается в ``RenderedOut`` (ADR-003).
"""

from __future__ import annotations

import json
from datetime import datetime

from apps_platform.core.errors import PlatformError
from apps_platform.core.models import (
    BackupRow,
    CatalogEntry,
    ContainerRef,
    DependencyStatus,
    Finding,
    FixSuggestion,
    HealthRow,
    InfoReport,
    Observation,
    ResourceRow,
    RoutingEntry,
    SectionResult,
    ServiceCatalog,
    ServiceStatusRow,
    StatusReport,
)
from apps_platform.core.validators import CHECKS
from apps_platform.ui import widgets
from apps_platform.ui.renderers import RenderedOut


def render_error(result: object) -> RenderedOut:
    """``PlatformError`` → JSON-объект ошибки в stdout с завершающим переводом строки."""
    if not isinstance(result, PlatformError):
        raise TypeError(f"json-рендерер ожидает PlatformError, получен: {type(result).__name__}")
    payload = json.dumps(result.to_json(), ensure_ascii=False)
    return RenderedOut(stdout=payload + "\n")


def _iso(dt: datetime) -> str:
    return widgets.format_iso(dt)


def _observation_json(observation: Observation) -> dict[str, object]:
    """Observation по §7 + аддитивный ``failure_kind`` (§3.3.6, schema_version=1)."""
    return {
        "source": str(observation.source.value),
        "stale": observation.stale,
        "note": observation.note,
        "failure_kind": observation.failure_kind.value if observation.failure_kind is not None else None,
    }


def _fix_json(fix: FixSuggestion) -> dict[str, object]:
    return {
        "description": fix.description,
        "root_cause": fix.root_cause,
        "commands": [list(argv) for argv in fix.commands],
        "risky": fix.risky,
    }


def _finding_json(finding: Finding) -> dict[str, object]:
    """Finding в ValidationReport-виде §10.4 + ``cost`` реестра рядом с ``check`` (§3.4)."""
    spec = CHECKS.get(finding.check)
    return {
        "level": finding.level.value,
        "check": finding.check,
        "cost": spec.cost.value if spec is not None else None,
        "service": finding.service.name if finding.service is not None else None,
        "object": finding.object,
        "message": finding.message,
        "fix": _fix_json(finding.fix) if finding.fix is not None else None,
    }


def _container_json(container: ContainerRef) -> dict[str, object]:
    return {
        "name": container.name,
        "state": container.state,
        "health": container.health,
        "restart_count": container.restart_count,
    }


def _service_row_json(row: ServiceStatusRow) -> dict[str, object]:
    return {
        "service": row.service.name,
        "visibility": row.visibility.value,
        "state": row.state.value,
        "routing": row.service.routing.value if row.service.routing is not None else None,
        "url": row.url,
        "reason": row.reason,
        "containers": [_container_json(container) for container in row.containers],
    }


def _health_row_json(row: HealthRow) -> dict[str, object]:
    result = row.result
    return {
        "service": row.service.name,
        "state": result.state.value,
        "source": result.source.value,
        "observed_at": _iso(result.observed_at),
        "reason": result.reason,
        "stale": result.stale,
        "history": result.history,
        "failure_kind": result.failure_kind.value if result.failure_kind is not None else None,
        "history_source": result.history_source.value if result.history_source is not None else None,
        "history_observed_at": _iso(result.history_observed_at) if result.history_observed_at is not None else None,
        "history_stale": result.history_stale,
    }


def _resource_row_json(row: ResourceRow) -> dict[str, object]:
    return {
        "service": row.service.name,
        "container": row.container,
        "mem_usage": row.mem_usage,
        "mem_limit": row.mem_limit,
        "log_size": row.log_size,
        "cpu_pct": row.cpu_pct,
        "disk": row.disk,
    }


def _backup_row_json(row: BackupRow) -> dict[str, object]:
    return {
        "service": row.service.name,
        "snapshot_id": row.snapshot_id,
        "created_at": _iso(row.created_at) if row.created_at is not None else None,
        "age_s": row.age_s,
        "size": row.size,
    }


_ROW_SERIALIZERS = {
    ServiceStatusRow: _service_row_json,
    HealthRow: _health_row_json,
    ResourceRow: _resource_row_json,
    BackupRow: _backup_row_json,
}


def _section_findings(section: SectionResult) -> list[Finding]:
    findings = list(section.findings)
    if isinstance(section.data, list):
        for item in section.data:
            if isinstance(item, Finding) and item not in findings:
                findings.append(item)
    return findings


def _section_json(section: SectionResult) -> dict[str, object]:
    """Секция §7: ``{state, data?, observations?, findings?}`` — без пустых ключей.

    ``data`` — строки секций (``ServiceStatusRow[]`` и т.п., §3.3); ``Finding``-ы
    уходят в ``findings`` (ValidationReport-вид), а не в ``data``.
    """
    payload: dict[str, object] = {"state": section.state.value}
    if isinstance(section.data, list):
        for row_type, serializer in _ROW_SERIALIZERS.items():
            if any(isinstance(row, row_type) for row in section.data):
                payload["data"] = [serializer(row) for row in section.data if isinstance(row, row_type)]
                break
    if section.observations:
        payload["observations"] = [_observation_json(observation) for observation in section.observations]
    findings = _section_findings(section)
    if findings:
        payload["findings"] = [_finding_json(finding) for finding in findings]
    return payload


def _status_scope_json(status: StatusReport) -> str | list[str]:
    """Scope §7: ``"all"`` или список имён выбранных сервисов."""
    if status.scope is None:
        return "all"
    return [ref.name for ref in status.scope]


def render_status(result: object) -> RenderedOut:
    """``StatusReport`` → JSON-объект §7 в stdout (одна JSON-строка + перевод строки)."""
    if not isinstance(result, StatusReport):
        raise TypeError(f"json-рендерер ожидает StatusReport, получен: {type(result).__name__}")
    payload = {
        "schema_version": 1,
        "scope": _status_scope_json(result),
        "complete": result.complete,
        "sources": [source.value for source in result.sources],
        "elapsed_s": result.elapsed_s,
        "sections": {name: _section_json(section) for name, section in result.sections.items()},
        "summary": {
            "services_total": result.summary.services_total,
            "services_running": result.summary.services_running,
            "attention": result.summary.attention,
            "problems": result.summary.problems,
        },
    }
    return RenderedOut(stdout=json.dumps(payload, ensure_ascii=False) + "\n")


def _route_json(route: RoutingEntry) -> dict[str, object]:
    """Запись routing: только заполненные поля (§7, §5.8)."""
    payload: dict[str, object] = {"type": route.type.value}
    for field in ("domain", "base_domain", "path", "port", "internal_port", "container_name"):
        value = getattr(route, field)
        if value is not None:
            payload[field] = value
    if route.strip_prefix is False:
        payload["strip_prefix"] = False
    if route.auto_subdomain:
        payload["auto_subdomain"] = True
    return payload


def _catalog_entry_json(entry: CatalogEntry) -> dict[str, object]:
    return {
        "name": entry.name,
        "visibility": entry.visibility.value,
        "routing": widgets.routing_type_value(entry),
        "url": entry.url,
        "path": str(entry.path),
        "routes": [_route_json(route) for route in entry.routes],
    }


def render_catalog(result: object) -> RenderedOut:
    """``ServiceCatalog`` → JSON-объект §7 в stdout (корень — объект, не массив)."""
    if not isinstance(result, ServiceCatalog):
        raise TypeError(f"json-рендерер ожидает ServiceCatalog, получен: {type(result).__name__}")
    payload = {
        "schema_version": 1,
        "source": result.source.value,
        "observed_at": _iso(result.observed_at),
        "services": [_catalog_entry_json(entry) for entry in result.entries],
    }
    return RenderedOut(stdout=json.dumps(payload, ensure_ascii=False) + "\n")


def _dependency_json(dependency: DependencyStatus) -> dict[str, object]:
    """Зависимость info: базовые ключи + аддитивные ``failure_kind``/``http_status`` (§3.3.6)."""
    payload: dict[str, object] = {
        "name": dependency.name,
        "version": dependency.version,
        "available": dependency.available,
    }
    if dependency.note is not None:
        payload["note"] = dependency.note
    if dependency.failure_kind is not None:
        payload["failure_kind"] = dependency.failure_kind.value
    if dependency.http_status is not None:
        payload["http_status"] = dependency.http_status
    return payload


def render_info(result: object) -> RenderedOut:
    """``InfoReport`` → JSON-объект §7 в stdout (фиксированные ключи, ``null`` — нет значения)."""
    if not isinstance(result, InfoReport):
        raise TypeError(f"json-рендерер ожидает InfoReport, получен: {type(result).__name__}")
    payload = {
        "schema_version": 1,
        "cli_version": result.cli_version,
        "project_root": str(result.project_root),
        "project_root_source": result.project_root_source.value,
        "paths": {
            "ops_config": str(result.paths.ops_config) if result.paths.ops_config is not None else None,
            "user_config": str(result.paths.user_config) if result.paths.user_config is not None else None,
            "cache_dir": str(result.paths.cache_dir) if result.paths.cache_dir is not None else None,
            "locks_dir": str(result.paths.locks_dir) if result.paths.locks_dir is not None else None,
            "services_root": str(result.paths.services_root) if result.paths.services_root is not None else None,
            "core_root": str(result.paths.core_root) if result.paths.core_root is not None else None,
            "caddy_conf_d": str(result.paths.caddy_conf_d) if result.paths.caddy_conf_d is not None else None,
        },
        "dependencies": [_dependency_json(dependency) for dependency in result.dependencies],
        "environment": {
            "no_color": result.environment.no_color,
            "term": result.environment.term,
            "platform_env": result.environment.platform_env,
            "ssl_verify": result.environment.ssl_verify,
            "containerized": result.environment.containerized,
        },
    }
    return RenderedOut(stdout=json.dumps(payload, ensure_ascii=False) + "\n")
