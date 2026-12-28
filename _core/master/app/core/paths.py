"""Единый резолвер путей раскладки сервисов (B4, ADR-006/ADR-008).

Реальная раскладка репозитория/прода::

    <root>/services/{public,internal}/<name>
    <root>/_core/<name>

``core_root`` — sibling-каталог ``_core`` рядом с ``services``
(``services_root.parent / "_core"``), а не ``services_root.parent.parent /
"_core"`` (последнее для ``/projects/apps-service-opus/services`` давало
``/projects/_core``). Явный ``CORE_PATH``/``CORE_ROOT`` из настроек имеет
приоритет; пустой/нестроковый атрибут (например, MagicMock в тестах)
игнорируется.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional


def _as_optional_path(value: Any) -> Optional[Path]:
    """Преобразовать настройку-путь в ``Path``; нестроковые значения → None."""
    if value is None or value == "":
        return None
    if isinstance(value, (str, Path)):
        text = str(value).strip()
        return Path(text) if text else None
    return None


def resolve_services_root(
    services_root: str | Path | None = None,
    settings: Any = None,
) -> Path:
    """Вернуть корень ``services/``: явный аргумент → ``SERVICES_PATH`` → cwd."""
    explicit = _as_optional_path(services_root)
    if explicit is not None:
        return explicit
    configured = (
        _as_optional_path(getattr(settings, "SERVICES_PATH", None))
        if settings is not None
        else None
    )
    if configured is not None:
        return configured
    return Path.cwd() / "services"


def resolve_core_root(
    services_root: str | Path,
    settings: Any = None,
) -> Path:
    """Вернуть корень core-сервисов для ``services_root``.

    Приоритет: явный ``CORE_PATH``/``CORE_ROOT`` из настроек →
    ``services_root.parent / "_core"``.
    """
    if settings is not None:
        configured = _as_optional_path(
            getattr(settings, "CORE_PATH", None)
        ) or _as_optional_path(getattr(settings, "CORE_ROOT", None))
        if configured is not None:
            return configured
    return Path(str(services_root)).parent / "_core"


def resolve_service_roots(
    services_root: str | Path | None = None,
    core_root: str | Path | None = None,
    settings: Any = None,
) -> tuple[Path, Path]:
    """Вернуть пару ``(services_root, core_root)`` по единым правилам."""
    services = resolve_services_root(services_root, settings)
    explicit_core = _as_optional_path(core_root)
    core = (
        explicit_core
        if explicit_core is not None
        else resolve_core_root(services, settings)
    )
    return services, core


__all__ = [
    "resolve_core_root",
    "resolve_service_roots",
    "resolve_services_root",
]
