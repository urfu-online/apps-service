"""ASGI middleware единой границы доступа Master (ADR-004, T1.3–T1.4).

Публичный allowlist строго фиксирован: ``/healthz``, ``/readyz``, ``/metrics``,
``/api/tls/validate``, маршруты входа/статики страницы логина (``/login``,
``/login/logout``, статика). Все остальные ``/api/*`` требуют валидного
Bearer-токена и получают 401 до обработчика; в ``read_only`` мутирующие
HTTP-методы API отклоняются 403 через ``require_mutation``.

UI-страницы защищаются ``authorized_page``/``authorized_callback`` (форма
логина без сессии), а Socket.IO handshake требует principal из подписанной
сессии (анонимный отклоняется) — дополнительно к проверке в
``SocketAuthManager``.
"""

from __future__ import annotations

import logging
import posixpath
import re
from urllib.parse import unquote
from typing import Any

from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.access import (
    SESSION_COOKIE_NAME,
    AccessGuard,
    AuthMode,
    decode_signed_session_cookie,
    extract_bearer_token,
    parse_cookie_header,
    principal_from_cookie_payload,
)

logger = logging.getLogger(__name__)

# Строго фиксированный публичный allowlist (ADR-004 §1, §3.3.1).
PUBLIC_ALLOWLIST: frozenset[str] = frozenset(
    {
        "/healthz",
        "/readyz",
        "/metrics",
        "/api/tls/validate",
        "/login",
        "/favicon.ico",
    }
)

# Префиксы статики/вложенных маршрутов логина (/login, /login/logout).
PUBLIC_ALLOWLIST_PREFIXES: tuple[str, ...] = (
    "/static/",
    "/_nicegui/static/",
    "/login/",
)

# Read-only API: POST-поиск по логам не является мутацией.
_NON_MUTATING_POST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/logs/service/[^/]+/search$"),
)

_MUTATING_HTTP_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def normalize_request_path(path: str) -> str:
    """Нормализовать путь запроса для проверки политики доступа.

    Убирает percent-encoding и ``..``/двойные ``/``, чтобы обход не зависел от
    нормализации маршрутизатора FastAPI/Starlette.
    """
    try:
        decoded = unquote(path or "")
    except Exception:  # noqa: BLE001 — некорректный encoding трактуем как сырой путь
        decoded = path or ""
    return posixpath.normpath("/" + decoded.lstrip("/"))


class MasterAccessMiddleware:
    """ASGI-middleware, проверяющее доступ к ``/api/*`` до роутинга."""

    allowlist: frozenset[str] = PUBLIC_ALLOWLIST
    allowlist_prefixes: tuple[str, ...] = PUBLIC_ALLOWLIST_PREFIXES

    def __init__(
        self,
        app: Any,
        guard: AccessGuard | None = None,
        *,
        access_guard: AccessGuard | None = None,
    ) -> None:
        self.app = app
        self._guard = guard if guard is not None else access_guard

    def is_public_path(self, path: str) -> bool:
        normalized = normalize_request_path(path)
        if normalized in PUBLIC_ALLOWLIST:
            return True
        return any(normalized.startswith(prefix) for prefix in PUBLIC_ALLOWLIST_PREFIXES)

    @staticmethod
    def is_api_path(path: str) -> bool:
        normalized = normalize_request_path(path)
        return normalized == "/api" or normalized.startswith("/api/")

    @staticmethod
    def is_socket_path(path: str) -> bool:
        """Пути Socket.IO/Engine.IO handshake (NiceGUI mount и корневой)."""
        normalized = normalize_request_path(path)
        return (
            normalized == "/socket.io"
            or normalized.startswith("/socket.io/")
            or normalized == "/_nicegui_ws/socket.io"
            or normalized.startswith("/_nicegui_ws/socket.io/")
        )

    @staticmethod
    def is_mutating_request(method: str, path: str) -> bool:
        """Является ли HTTP-запрос мутацией (для read_only-проверки API)."""
        if str(method or "GET").upper() not in _MUTATING_HTTP_METHODS:
            return False
        normalized = normalize_request_path(path)
        return not any(pattern.match(normalized) for pattern in _NON_MUTATING_POST_PATTERNS)

    @staticmethod
    def _principal_from_scope_cookie(scope: dict[str, Any]):
        """Principal из подписанной session-cookie ASGI scope (Socket.IO)."""
        cookie_parts: list[str] = []
        for name_b, value_b in scope.get("headers") or ():
            try:
                if name_b.decode("latin-1").lower() == "cookie":
                    cookie_parts.append(value_b.decode("latin-1"))
            except Exception:  # noqa: BLE001
                continue
        if not cookie_parts:
            return None
        cookie_value = parse_cookie_header("; ".join(cookie_parts)).get(SESSION_COOKIE_NAME)
        if cookie_value is None:
            return None
        payload = decode_signed_session_cookie(cookie_value)
        return principal_from_cookie_payload(payload)

    async def _guard_socket(
        self,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
        guard: AccessGuard,
    ) -> None:
        """Анонимный Socket.IO handshake отклоняется до приложения."""
        principal = self._principal_from_scope_cookie(scope)
        state = scope.setdefault("state", {})
        state.setdefault("access_guard", guard)
        if principal is None:
            if scope.get("type") == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self._send_denial(
                    scope,
                    receive,
                    send,
                    status_code=401,
                    detail="Требуется вход в систему",
                )
            return
        state["principal"] = principal
        await self.app(scope, receive, send)

    def _resolve_guard(self, scope: dict[str, Any]) -> AccessGuard:
        if self._guard is not None:
            return self._guard

        app = scope.get("app")
        state = getattr(app, "state", None) if app is not None else None
        guard = getattr(state, "access_guard", None) if state is not None else None
        if guard is not None:
            return guard  # type: ignore[return-value]

        from app.config import settings

        configured_mode = getattr(settings, "MASTER_UI_AUTH_MODE", "required")
        if state is not None and hasattr(state, "auth_provider"):
            guard = AccessGuard(
                auth_provider=getattr(state, "auth_provider", None),
                auth_mode=configured_mode,
            )
        else:
            guard = AccessGuard(auth_mode=configured_mode)
        if state is not None:
            try:
                state.access_guard = guard
            except Exception:  # noqa: BLE001
                pass
        return guard

    @staticmethod
    async def _send_denial(
        scope: dict[str, Any],
        receive: Any,
        send: Any,
        *,
        status_code: int,
        detail: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        response = JSONResponse(
            status_code=status_code,
            content={"detail": detail},
            headers=headers or None,
        )
        await response(scope, receive, send)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")

        # Non-HTTP/websocket (lifespan) пропускаем без проверки.
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or ""
        if self.is_public_path(path):
            await self.app(scope, receive, send)
            return

        guard = self._resolve_guard(scope)
        state = scope.setdefault("state", {})
        state.setdefault("access_guard", guard)

        if self.is_socket_path(path):
            await self._guard_socket(scope, receive, send, guard)
            return

        if scope_type == "http" and self.is_api_path(path):
            request = Request(scope)
            try:
                principal = await guard.require_principal(request)
            except StarletteHTTPException as exc:
                headers = dict(exc.headers) if exc.headers else {}
                await self._send_denial(
                    scope,
                    receive,
                    send,
                    status_code=exc.status_code,
                    detail=str(exc.detail),
                    headers=headers,
                )
                return
            except Exception as exc:  # noqa: BLE001 — fail-closed при сбое проверки
                logger.warning(
                    "Access check failed (%s); denying request",
                    type(exc).__name__,
                )
                await self._send_denial(
                    scope,
                    receive,
                    send,
                    status_code=401,
                    detail="Неверные учётные данные",
                    headers={"WWW-Authenticate": "Bearer"},
                )
                return

            state["principal"] = principal
            if guard.effective_mode is AuthMode.READ_ONLY and self.is_mutating_request(
                scope.get("method", "GET"),
                path,
            ):
                await self._send_denial(
                    scope,
                    receive,
                    send,
                    status_code=403,
                    detail="Изменения запрещены: включён режим read_only",
                )
                return
            await self.app(scope, receive, send)
            return

        # UI-страницы (HTTP) проходят в NiceGUI и защищаются authorized_page;
        # если передан валидный Bearer — резолвим principal best-effort.
        if scope_type == "http":
            request = Request(scope)
            token = extract_bearer_token(request)
            if token is not None:
                try:
                    principal = await guard.resolve_token(token)
                except Exception:  # noqa: BLE001 — UI-ветка best-effort
                    principal = None
                if principal is not None:
                    state["principal"] = principal

        await self.app(scope, receive, send)
