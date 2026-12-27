"""Владелец путей сервисов и guard восстановления (ADR-006 §2, T2.2).

``ServicePathResolver`` вычисляет authoritative каталог сервиса из
``services_root``/``core_root`` (без хардкода абсолютных путей репозитория),
проверяет непустой источник перед снапшотом и запрещает restore за пределы
разрешённых корней (включая symlink-побег).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from app.core.paths import resolve_service_roots
from app.services.kopia.models import (
    KopiaOutcome,
    KopiaOutcomeKind,
    ServicePathError,
)

logger = logging.getLogger(__name__)


class PathTraversalError(ValueError):
    """Target/путь выходит за пределы разрешённых корней сервисов.

    Отдельный подкласс ``ValueError`` позволяет HTTP/UI-слою отличать
    ошибки валидации (HTTP 400) от отсутствия записи (HTTP 404).
    """


def has_regular_file(root: Path) -> bool:
    """True, если в ``root`` (рекурсивно) есть ≥1 регулярный файл.

    Symlink-файлы и symlink-каталоги не считаются регулярными файлами и не
    обходятся (``follow_symlinks=False``), чтобы пустой/подменённый источник
    не давал «успешный пустой снапшот».
    """
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def source_validation_error(path: Path) -> tuple[KopiaOutcomeKind | None, str | None]:
    """Проверить каталог-источник: существует, директория, непустой.

    Returns:
        ``(kind, reason)``: ``(None, None)`` если источник валиден, иначе
        ``source_not_found`` или ``source_empty`` с причиной.
    """
    candidate = Path(path)
    try:
        exists = candidate.exists()
    except OSError:
        exists = False
    if not exists or not candidate.is_dir():
        return (
            KopiaOutcomeKind.SOURCE_NOT_FOUND,
            f"Source directory not found: {candidate}",
        )
    if not has_regular_file(candidate):
        return (
            KopiaOutcomeKind.SOURCE_EMPTY,
            f"Source directory is empty: {candidate}",
        )
    return None, None


def _visibility_value(service: Any) -> str | None:
    visibility = getattr(service, "visibility", None)
    if visibility is None:
        return None
    if hasattr(visibility, "value"):
        visibility = visibility.value
    text = str(visibility).strip().lower() if visibility is not None else ""
    return text or None


def _service_name(service: Any) -> str:
    if isinstance(service, str):
        return service
    name = getattr(service, "name", None)
    if name is None:
        name = getattr(service, "service_name", None)
    return str(name) if name is not None else ""


def _safe_component(value: str, label: str) -> str:
    text = str(value or "")
    if (
        not text
        or text in {".", ".."}
        or "/" in text
        or "\\" in text
        or "\x00" in text
        or os.sep in text
    ):
        raise PathTraversalError(f"Invalid {label}: {value!r}")
    return text


class ServicePathResolver:
    """Резолвер authoritative путей сервисов и restore-целей.

    Parameters
    ----------
    services_root:
        Корень сервисов (``settings.SERVICES_PATH``); по умолчанию берётся из
        ``app.config.settings``.
    core_root:
        Корень ``_core`` для core-сервисов; по умолчанию
        ``services_root.parent / "_core"``.
    """

    def __init__(
        self,
        services_root: Path | str | None = None,
        core_root: Path | str | None = None,
    ) -> None:
        settings_obj = None
        if services_root is None or core_root is None:
            from app.config import settings as app_settings

            settings_obj = app_settings
        services_path, core_path = resolve_service_roots(
            services_root,
            core_root,
            settings=settings_obj,
        )
        self.services_root = services_path
        self.core_root = core_path
        self._services_root_resolved = self.services_root.resolve()
        self._core_root_resolved = self.core_root.resolve()

    @classmethod
    def from_config(cls, config: Any) -> "ServicePathResolver":
        """Создать резолвер из ``KopiaConnectionConfig``."""
        return cls(config.services_root, config.core_root)

    @classmethod
    def from_settings(cls, settings: Any = None) -> "ServicePathResolver":
        """Создать резолвер из ``Settings`` (``SERVICES_PATH``/``CORE_PATH``)."""
        if settings is None:
            from app.config import settings as app_settings

            settings = app_settings
        services_root, core_root = resolve_service_roots(settings=settings)
        return cls(services_root, core_root)

    def _allowed_roots(self) -> tuple[Path, Path]:
        return self._services_root_resolved, self._core_root_resolved

    def _is_under_allowed_roots(self, resolved: Path) -> bool:
        for root in self._allowed_roots():
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _ensure_within(self, candidate: Path, root: Path) -> Path:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise PathTraversalError(f"Path resolve failed for {candidate}: {exc}") from exc
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise PathTraversalError(
                f"Path must be under {root}, got {resolved}"
            ) from exc
        return resolved

    def resolve_service_dir(self, service_name: str, visibility: str | None) -> Path:
        """Вычислить authoritative каталог сервиса и проверить корень.

        Args:
            service_name: имя сервиса (без разделителей пути).
            visibility: ``public`` | ``internal`` | ``core`` (регистр не важен).

        Returns:
            Resolved ``Path`` каталога сервиса (может ещё не существовать).

        Raises:
            PathTraversalError: недопустимое имя/visibility или symlink-побег
                за пределы разрешённого корня.
        """
        name = _safe_component(service_name, "service name")
        vis = _safe_component(
            (visibility or "public").strip().lower(), "visibility"
        )
        if vis == "core":
            root = self._core_root_resolved
            candidate = self.core_root / name
        else:
            root = self._services_root_resolved
            candidate = self.services_root / vis / name
        return self._ensure_within(candidate, root)

    def _service_candidate(
        self,
        service: Any,
        *,
        visibility: str | None = None,
        require_existing_for_choice: bool = False,
    ) -> Path:
        """Получить кандидат-путь сервиса из объекта/имени/visibility."""
        raw_path = None
        if not isinstance(service, str):
            maybe_path = getattr(service, "path", None)
            if isinstance(maybe_path, (str, Path)) and str(maybe_path):
                raw_path = Path(maybe_path)
        if raw_path is not None:
            try:
                resolved = raw_path.resolve()
            except (OSError, RuntimeError) as exc:
                raise PathTraversalError(
                    f"Service path resolve failed for {raw_path}: {exc}"
                ) from exc
            if not self._is_under_allowed_roots(resolved):
                raise PathTraversalError(
                    f"Service path must be under {self.services_root} "
                    f"or {self.core_root}, got {resolved}"
                )
            return resolved

        name = _safe_component(_service_name(service), "service name")
        vis = visibility
        if vis is None:
            vis = _visibility_value(service)
        if vis is None:
            # Visibility не задана: выбираем существующий каталог, иначе public.
            candidates = [
                ("core", self.core_root / name),
                ("public", self.services_root / "public" / name),
                ("internal", self.services_root / "internal" / name),
            ]
            if require_existing_for_choice:
                for candidate_vis, candidate_path in candidates:
                    if candidate_path.exists():
                        return self.resolve_service_dir(name, candidate_vis)
            return self.resolve_service_dir(name, "public")
        return self.resolve_service_dir(name, vis)

    def resolve_source(
        self,
        service: Any,
        *,
        visibility: str | None = None,
    ) -> KopiaOutcome[Path]:
        """Проверить источник сервиса для снапшота.

        Требует существующий каталог и ≥1 регулярный файл; иначе
        ``source_not_found``/``source_empty`` (снапшот не создаётся).
        """
        start = time.monotonic()
        try:
            candidate = self._service_candidate(
                service,
                visibility=visibility,
                require_existing_for_choice=True,
            )
        except PathTraversalError as exc:
            return KopiaOutcome(
                kind=KopiaOutcomeKind.PATH_TRAVERSAL,
                reason=str(exc),
                duration_s=round(time.monotonic() - start, 4),
            )
        kind, reason = source_validation_error(candidate)
        if kind is not None:
            return KopiaOutcome(
                kind=kind,
                reason=reason,
                duration_s=round(time.monotonic() - start, 4),
            )
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=candidate,
            duration_s=round(time.monotonic() - start, 4),
        )

    def resolve_restore_target(
        self,
        service: Any,
        target: str | Path | None = None,
    ) -> KopiaOutcome[Path]:
        """Разрешить target восстановления.

        По умолчанию — authoritative каталог сервиса. Явный ``target`` после
        ``resolve()`` обязан лежать внутри ``services_root`` или ``core_root``;
        symlink-побег/выход наружу → ``path_traversal``.
        """
        start = time.monotonic()
        try:
            if target is None or target == "":
                resolved = self._service_candidate(service)
                if not self._is_under_allowed_roots(resolved):
                    raise PathTraversalError(
                        f"target must be under {self.services_root} or "
                        f"{self.core_root}, got {resolved}"
                    )
            else:
                if not isinstance(target, (str, Path)):
                    raise PathTraversalError(
                        f"target must be a string/path, got {type(target).__name__}"
                    )
                try:
                    resolved = Path(target).resolve()
                except (OSError, RuntimeError) as exc:
                    raise PathTraversalError(
                        f"target resolve failed: {exc}"
                    ) from exc
                if not self._is_under_allowed_roots(resolved):
                    raise PathTraversalError(
                        f"target must be under {self.services_root} or "
                        f"{self.core_root}, got {resolved}"
                    )
        except PathTraversalError as exc:
            return KopiaOutcome(
                kind=KopiaOutcomeKind.PATH_TRAVERSAL,
                reason=str(exc),
                duration_s=round(time.monotonic() - start, 4),
            )
        return KopiaOutcome(
            kind=KopiaOutcomeKind.OK,
            value=resolved,
            duration_s=round(time.monotonic() - start, 4),
        )


__all__ = [
    "PathTraversalError",
    "ServicePathError",
    "ServicePathResolver",
    "has_regular_file",
    "source_validation_error",
]
