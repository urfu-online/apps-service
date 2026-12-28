"""Общий безопасный резолвер env-placeholder'ов routing.

Placeholder вида ``${VAR}``/``${VAR:-default}`` встречается в
``routing.domain``/``base_domain`` манифестов (как в CaddyManager и
platform-cli manifest_contract). Единая семантика ``:-`` (shell): непустое
значение переменной окружения; иначе непустой ``default``; иначе placeholder
неразрешён — возвращается ``None``, и сырой ``${...}`` вызывающему отдавать
нельзя (HealthChecker, UI-представление маршрутов).
"""

import os
import re
from collections.abc import Mapping
from typing import Optional

_ENV_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}")


def resolve_env_placeholder(
    value: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Безопасно разрешить ``${VAR}``/``${VAR:-default}`` в строке.

    Семантика ``:-`` (shell): непустое значение переменной окружения;
    иначе непустой ``default``; иначе placeholder неразрешён — возвращается
    ``None``, и сырой ``${...}`` вызывающему отдавать нельзя.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    unresolved = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal unresolved
        var_name = match.group(1)
        default = match.group(2)
        current = environ.get(var_name)
        if current:
            return current
        if default:
            return default
        unresolved = True
        return ""

    resolved = _ENV_PLACEHOLDER_RE.sub(_replace, value)
    return None if unresolved else resolved


def unresolved_placeholder_names(value: str) -> list[str]:
    """Имена переменных placeholder'ов (без сырого ``${...}``) для сообщений."""
    return [match.group(1) for match in _ENV_PLACEHOLDER_RE.finditer(value)]
