"""Единая граница доступа Master (ADR-004).

Модуль содержит:

- ``Principal`` — неизменяемое представление аутентифицированного пользователя;
- ``AuthMode`` — режим UI-аутентификации из ``MASTER_UI_AUTH_MODE``;
- ``AccessGuard`` — единственную точку проверки доступа для HTTP API,
  NiceGUI-страниц/callbacks, Socket.IO и мутаций через прикладной фасад;
- ``authorized_page`` — обёртку ``@ui.page``: без UI-сессии в режиме
  ``required`` отдаёт форму логина, в ``read_only``/при недоступном провайдере
  страница рендерится без логина;
- ``authorized_callback`` — обёртку ``on_click``/``on_change``/``table.on``/
  ``ui.on``: проверяет сессию, а для мутаций — ``require_mutation`` (отказ
  поднимает ``AccessDenied`` 401/403 до выполнения обработчика);
- ``SocketAuthManager``/``install_socket_auth`` — проверку Socket.IO handshake
  (анонимный отклоняется), сохранение principal соединения и повторную
  проверку каждого мутирующего события (включая устаревший/чужой principal).

HTTP API сохраняет существующий Bearer-контракт ``get_current_user``:
без/невалидный Bearer → 401 до выполнения обработчика. UI-режим
fail-closed: если auth-провайдер не сконфигурирован/недоступен, фактический
режим становится ``read_only`` и мутации запрещены.
"""

from __future__ import annotations

import base64
import inspect
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from functools import wraps
from typing import Any, Callable, Mapping, TYPE_CHECKING

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, TimestampSigner
from starlette.responses import HTMLResponse

if TYPE_CHECKING:
    from app.core.security import AuthProvider

logger = logging.getLogger(__name__)

PRINCIPAL_SESSION_KEY = "principal"
SESSION_COOKIE_NAME = "session"
SESSION_MAX_AGE = 14 * 24 * 60 * 60

_active_principal: ContextVar[Any] = ContextVar(
    "master_active_principal",
    default=None,
)

_UNSET = object()


class AuthMode(str, Enum):
    """Режим UI-аутентификации Master."""

    REQUIRED = "required"
    READ_ONLY = "read_only"

    # lower-case алиасы для удобства вызова из конфигурации/тестов
    required = "required"
    read_only = "read_only"

    @classmethod
    def from_value(cls, value: "AuthMode | str | None") -> "AuthMode":
        """Нормализовать значение режима; неизвестное значение → fail-closed read_only."""
        if isinstance(value, cls):
            return value
        if value is None:
            return cls.REQUIRED
        try:
            return cls(str(value).strip().lower())
        except ValueError:
            logger.warning(
                "Unknown UI auth mode %r; falling back to read_only (fail-closed)",
                value,
            )
            return cls.READ_ONLY


class AccessDenied(HTTPException):
    """Отказ доступа в формате FastAPI HTTPException (401/403)."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 401,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail=detail,
            headers=dict(headers) if headers else None,
        )


def extract_bearer_token(request: Request) -> str | None:
    """Извлечь токен из заголовка ``Authorization: Bearer <token>``.

    Возвращает ``None`` для отсутствующего/битого заголовка; Bearer-контракт
    не меняется (схема Bearer, токен одним значением).
    """
    header = request.headers.get("authorization")
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


@dataclass(frozen=True)
class Principal:
    """Аутентифицированный пользователь Master (frozen dataclass)."""

    user_id: str
    username: str
    auth_provider: str
    roles: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.roles, tuple):
            object.__setattr__(self, "roles", tuple(self.roles or ()))

    @classmethod
    def from_user_dict(cls, user: Mapping[str, Any], *, auth_provider: str) -> "Principal":
        """Построить Principal из ответа ``AuthProvider`` без секретных полей.

        Читаются только идентификационные поля (``sub``/``id``/``user_id``,
        ``username``/``preferred_username``, ``roles``); пароли/токены из
        исходного словаря не переносятся.
        """
        if not isinstance(user, Mapping):
            raise ValueError("user payload must be a mapping")
        raw_username = user.get("username") or user.get("preferred_username")
        raw_id = user.get("sub") or user.get("id") or user.get("user_id")
        if raw_username is None and raw_id is None:
            raise ValueError("user payload has no identity fields")
        user_id = str(raw_id if raw_id is not None else raw_username)
        username = str(raw_username if raw_username is not None else user_id)
        roles_raw = user.get("roles") or ()
        if isinstance(roles_raw, str):
            roles: tuple[str, ...] = (roles_raw,) if roles_raw else ()
        else:
            roles = tuple(str(role) for role in roles_raw if role is not None)
        return cls(
            user_id=user_id,
            username=username,
            auth_provider=str(auth_provider),
            roles=roles,
        )

    def to_session_dict(self) -> dict[str, Any]:
        """Безопасное представление для хранения в подписанной UI-сессии."""
        return {
            "user_id": self.user_id,
            "username": self.username,
            "auth_provider": self.auth_provider,
            "roles": list(self.roles),
        }

    @classmethod
    def from_session_dict(
        cls,
        data: Mapping[str, Any] | "Principal" | None,
    ) -> "Principal | None":
        """Восстановить Principal из сессии; посторонние/секретные поля игнорируются."""
        if data is None:
            return None
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        raw_username = data.get("username") or data.get("preferred_username")
        raw_id = data.get("user_id") or data.get("sub") or data.get("id")
        if not raw_username and not raw_id:
            return None
        auth_provider = data.get("auth_provider") or "session"
        roles_raw = data.get("roles") or ()
        if isinstance(roles_raw, str):
            roles: tuple[str, ...] = (roles_raw,) if roles_raw else ()
        elif isinstance(roles_raw, (list, tuple)):
            roles = tuple(str(role) for role in roles_raw if role is not None)
        else:
            roles = ()
        return cls(
            user_id=str(raw_id if raw_id is not None else raw_username),
            username=str(raw_username if raw_username is not None else raw_id),
            auth_provider=str(auth_provider),
            roles=roles,
        )


class AccessGuard:
    """Единственная точка проверки доступа Master (ADR-004).

    Parameters
    ----------
    auth_provider:
        Провайдер аутентификации. Если аргумент не передан (sentinel),
        провайдер лениво берётся из ``app.core.security.auth_provider``.
        Явный ``None`` означает «провайдер недоступен» (fail-closed).
    auth_mode:
        Настроенный режим ``MASTER_UI_AUTH_MODE`` (``required``/``read_only``).
    provider_name:
        Явное имя провайдера для ``Principal.auth_provider``.
    provider_available:
        Явный флаг/функция доступности провайдера (для тестов/диагностики).
    """

    def __init__(
        self,
        auth_provider: "AuthProvider | None | object" = _UNSET,
        auth_mode: AuthMode | str = AuthMode.REQUIRED,
        *,
        provider_name: str | None = None,
        provider_available: bool | None = None,
    ) -> None:
        self._auth_provider = auth_provider
        self.auth_mode = AuthMode.from_value(auth_mode)
        self._provider_name = provider_name
        self._provider_available = provider_available

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        auth_provider: "AuthProvider | None | object" = _UNSET,
    ) -> "AccessGuard":
        """Создать guard с режимом из объекта настроек."""
        return cls(
            auth_provider=auth_provider,
            auth_mode=getattr(settings, "MASTER_UI_AUTH_MODE", AuthMode.REQUIRED),
        )

    def _resolve_provider(self) -> "AuthProvider | None":
        if self._auth_provider is not _UNSET:
            return self._auth_provider  # type: ignore[return-value]
        from app.core import security

        return getattr(security, "auth_provider", None)

    def _resolve_provider_name(self, provider: "AuthProvider | None") -> str:
        if self._provider_name:
            return self._provider_name
        if provider is None:
            return "unavailable"
        cls_name = type(provider).__name__
        if cls_name == "BuiltInAuthProvider":
            return "builtin"
        if cls_name == "KeycloakAuthProvider":
            return "keycloak"
        for attr in ("provider_name", "name"):
            value = getattr(provider, attr, None)
            if isinstance(value, str) and value:
                return value
        return cls_name.removesuffix("AuthProvider").strip("_").lower() or "unknown"

    def is_provider_available(self) -> bool:
        """Доступен ли auth-провайдер (fail-closed при неопределённости)."""
        if self._provider_available is not None:
            flag = self._provider_available
            if callable(flag):
                try:
                    return bool(flag())
                except Exception:  # noqa: BLE001 — fail-closed
                    return False
            return bool(flag)

        provider = self._resolve_provider()
        if provider is None:
            return False

        is_available = getattr(provider, "is_available", None)
        if callable(is_available):
            try:
                result = is_available()
            except Exception:  # noqa: BLE001 — fail-closed
                logger.warning("Auth provider availability check failed; fail-closed")
                return False
            if isinstance(result, bool):
                return result
            # Асинхронный availability-хук не поддерживается синхронным
            # эффективным режимом: закрываем coroutine без RuntimeWarning.
            close = getattr(result, "close", None)
            if callable(close):
                close()
            return bool(result)

        available = getattr(provider, "available", None)
        if isinstance(available, bool):
            return available
        return True

    @property
    def effective_mode(self) -> AuthMode:
        """Фактический режим: read_only при явном read_only или недоступном провайдере."""
        if self.auth_mode is AuthMode.READ_ONLY:
            return AuthMode.READ_ONLY
        if not self.is_provider_available():
            return AuthMode.READ_ONLY
        return self.auth_mode

    def resolve_principal(self, user: Mapping[str, Any] | None) -> Principal:
        """Преобразовать ответ провайдера в Principal."""
        if not user:
            raise AccessDenied(
                "Не удалось определить пользователя",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        provider = self._resolve_provider()
        try:
            return Principal.from_user_dict(
                user,
                auth_provider=self._resolve_provider_name(provider),
            )
        except ValueError as exc:
            raise AccessDenied(
                "Не удалось определить пользователя",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc

    async def resolve_token(self, token: str | None) -> Principal | None:
        """Проверить токен через AuthProvider; при любой ошибке вернуть None."""
        if not token:
            return None
        if not self.is_provider_available():
            return None
        provider = self._resolve_provider()
        if provider is None:
            return None
        try:
            user = await provider.get_current_user(token)
        except Exception as exc:  # noqa: BLE001 — не логируем токен/детали
            logger.warning(
                "Principal resolution failed (%s); access denied",
                type(exc).__name__,
            )
            return None
        if not user:
            return None
        try:
            return self.resolve_principal(user)
        except AccessDenied:
            return None

    async def require_principal(self, request: Request) -> Principal:
        """Проверить Bearer-токен HTTP-запроса и вернуть Principal.

        Бросает ``AccessDenied(401)`` при отсутствующем/невалидном токене,
        недоступном провайдере или неразбираемом ответе провайдера.
        """
        state = getattr(request, "state", None)
        cached = getattr(state, "principal", None) if state is not None else None
        if isinstance(cached, Principal):
            return cached

        if not self.is_provider_available():
            raise AccessDenied(
                "Аутентификация недоступна",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = extract_bearer_token(request)
        if token is None:
            raise AccessDenied(
                "Требуется аутентификация (Bearer токен)",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        principal = await self.resolve_token(token)
        if principal is None:
            raise AccessDenied(
                "Неверные учётные данные",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if state is not None:
            try:
                state.principal = principal
            except Exception:  # noqa: BLE001 — state может быть read-only в тестах
                pass
        return principal

    @staticmethod
    def _scan_session(client: Any) -> Principal | None:
        """Найти Principal в подписанной сессии/хранилище NiceGUI."""
        candidates: list[Any] = []

        if isinstance(client, Mapping):
            candidates.append(client.get(PRINCIPAL_SESSION_KEY))

        request = getattr(client, "request", None)
        session = getattr(request, "session", None) if request is not None else None
        if isinstance(session, Mapping):
            candidates.append(session.get(PRINCIPAL_SESSION_KEY))

        client_session = getattr(client, "session", None)
        if isinstance(client_session, Mapping):
            candidates.append(client_session.get(PRINCIPAL_SESSION_KEY))

        for candidate in candidates:
            principal = Principal.from_session_dict(candidate)
            if principal is not None:
                return principal

        # NiceGUI app.storage.user доступен только в контексте запроса/страницы.
        try:
            from nicegui import app as nicegui_app

            storage = getattr(nicegui_app, "storage", None)
            user_storage = getattr(storage, "user", None) if storage is not None else None
            if user_storage is not None:
                try:
                    value = user_storage.get(PRINCIPAL_SESSION_KEY)
                except Exception:  # noqa: BLE001 — вне контекста запроса
                    value = None
                principal = Principal.from_session_dict(value)
                if principal is not None:
                    return principal
        except Exception:  # noqa: BLE001 — NiceGUI может отсутствовать в unit-контексте
            pass

        return None

    async def authenticate(self, username: str, password: str) -> Principal | None:
        """Проверить логин/пароль через ``AuthProvider.authenticate``.

        Возвращает ``Principal`` без секретных полей либо ``None`` при любой
        ошибке/недоступном провайдере. Пароль не логируется.
        """
        if not username or not password:
            return None
        if not self.is_provider_available():
            return None
        provider = self._resolve_provider()
        if provider is None:
            return None
        try:
            result = provider.authenticate(username, password)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 — детали/секреты не логируем
            logger.warning("Authentication failed (%s)", type(exc).__name__)
            return None
        if not result:
            return None
        try:
            return self.resolve_principal(result)
        except AccessDenied:
            return None

    def require_session(self, client: Any) -> Principal:
        """Вернуть Principal из UI-сессии; без сессии — отказ 401.

        Единая точка проверки для ``authorized_page``/``authorized_callback``
        и Socket.IO handshake.
        """
        principal = self._scan_session(client)
        if principal is None:
            raise AccessDenied(
                "Требуется вход в систему",
                status_code=401,
            )
        request = getattr(client, "request", None)
        if request is not None:
            try:
                request.state.principal = principal
            except Exception:  # noqa: BLE001
                pass
        return principal

    def require_mutation(self, principal: Principal | None) -> None:
        """Разрешить мутацию только в режиме required и с аутентифицированным principal.

        В ``read_only`` (включая fail-closed при недоступном провайдере) любая
        мутация отклоняется 403 до выполнения операции.
        """
        if self.effective_mode is not AuthMode.REQUIRED:
            raise AccessDenied(
                "Изменения запрещены: включён режим read_only",
                status_code=403,
            )
        if not isinstance(principal, Principal):
            raise AccessDenied(
                "Мутация требует аутентифицированного пользователя",
                status_code=403,
            )
        return None


# ──────────────────────────────────────────────
# NiceGUI page/callback wrappers (T1.4)
# ──────────────────────────────────────────────


def get_current_principal() -> Principal | None:
    """Principal, установленный ``authorized_callback`` в текущем обработчике."""
    return _active_principal.get()


def get_active_guard() -> AccessGuard:
    """Получить действующий AccessGuard из приложения (fail-closed fallback)."""
    try:
        from app.main import app as master_app

        guard = getattr(master_app.state, "access_guard", None)
        if isinstance(guard, AccessGuard):
            return guard
    except Exception:  # noqa: BLE001 — unit-контекст без app.main
        pass
    try:
        from app.config import settings

        return AccessGuard(
            auth_mode=AuthMode.from_value(settings.MASTER_UI_AUTH_MODE),
        )
    except Exception:  # noqa: BLE001
        return AccessGuard(auth_mode=AuthMode.READ_ONLY)


def get_active_client() -> Any | None:
    """Активный NiceGUI Client (или None вне UI-контекста)."""
    try:
        from nicegui import context

        return context.client
    except Exception:  # noqa: BLE001 — вне слота/тестах
        return None


async def _invoke_maybe_async(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _request_path(client: Any) -> str:
    request = getattr(client, "request", None)
    try:
        path = request.url.path
    except Exception:  # noqa: BLE001
        return "/"
    return path or "/"


def _request_prefix(client: Any) -> str:
    """``X-Forwarded-Prefix`` запроса страницы (Caddy subfolder /admin).

    Санитизируется ``sanitize_forwarded_prefix`` (login_page); без
    reverse-proxy/заголовка → ``""``.
    """
    request = getattr(client, "request", None)
    if request is None:
        return ""
    try:
        from app.ui.login_page import sanitize_forwarded_prefix

        return sanitize_forwarded_prefix(request.headers.get("x-forwarded-prefix"))
    except Exception:  # noqa: BLE001 — клиент без headers (unit-тесты)
        return ""


def _login_form_response(next_path: str = "/", prefix: str = "") -> HTMLResponse:
    """Отдать HTML-форму логина (без NiceGUI socket — работает анонимно).

    ``prefix`` — префикс монтирования reverse-proxy: action формы
    ``{prefix}/login`` (при ``/admin`` иначе POST ушёл бы мимо маршрута).
    """
    try:
        from app.ui.login_page import render_login_page_html

        content = render_login_page_html(next_path=next_path, prefix=prefix)
    except Exception:  # noqa: BLE001 — минимальный fallback
        action = f"{prefix}/login" if prefix else "/login"
        content = (
            "<!doctype html><html><body><h1>Вход в Platform Manager</h1>"
            f'<form method="post" action="{action}">'
            '<input name="username" autocomplete="username" required>'
            '<input name="password" type="password" autocomplete="current-password" required>'
            '<button type="submit">Войти</button></form></body></html>'
        )
    return HTMLResponse(content=content, status_code=200)


def authorized_page(
    page_func: Callable[..., Any] | None = None,
    *,
    guard: AccessGuard | None = None,
) -> Callable[..., Any]:
    """Обернуть NiceGUI-страницу проверкой UI-сессии (ADR-004 §1, §5).

    Поведение:

    - режим ``required`` без валидной сессии — страница не вызывается,
      отдаётся форма логина (``HTMLResponse``), без утечки содержимого;
    - режим ``read_only`` (включая недоступный auth-провайдер) — страница
      рендерится без логина, но мутации в ней запрещены ``require_mutation``;
    - с валидной сессией — вызывается исходный обработчик страницы.

    Используется как декоратор под ``@ui.page(...)``::

        @ui.page("/")
        @authorized_page
        async def main_page():
            ...
    """

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            active_guard = guard or get_active_guard()
            client = get_active_client()
            session_source = client if client is not None else {}
            if active_guard.effective_mode is AuthMode.REQUIRED:
                try:
                    active_guard.require_session(session_source)
                except AccessDenied:
                    logger.info("Unauthenticated UI page access; showing login form")
                    return _login_form_response(
                        _request_path(client), _request_prefix(client)
                    )
            return await _invoke_maybe_async(func, *args, **kwargs)

        setattr(wrapper, "__authorized_page__", True)
        return wrapper

    if page_func is None:
        return decorate
    return decorate(page_func)


def authorized_callback(
    handler: Callable[..., Any] | None = None,
    *,
    mutation: bool = True,
    guard: AccessGuard | None = None,
) -> Callable[..., Any]:
    """Обернуть callback NiceGUI проверкой сессии и (для мутаций) режима.

    Parameters
    ----------
    handler:
        Исходный обработчик события (sync или async). Вызывается только после
        успешной проверки.
    mutation:
        ``True`` — мутирующее действие: в ``read_only`` (в т.ч. при недоступном
        провайдере) и без аутентифицированного principal поднимается
        ``AccessDenied(403)``. ``False`` — безопасное read-only действие:
        в ``required`` нужна сессия (401), в ``read_only`` допускается анонимно.
    guard:
        Явный guard (для тестов); по умолчанию берётся из ``app.state``.

    Отказ возникает до выполнения обработчика; ``get_current_principal()``
    внутри обработчика возвращает проверенный Principal.
    """

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            active_guard = guard or get_active_guard()
            client = get_active_client()
            session_source = client if client is not None else {}

            if mutation:
                try:
                    principal = active_guard.require_session(session_source)
                except AccessDenied:
                    principal = None
                # В required без principal и в read_only всегда → 403 до handler.
                active_guard.require_mutation(principal)
                if principal is None:  # defensive: require_mutation уже бросил
                    raise AccessDenied(
                        "Мутация требует аутентифицированного пользователя",
                        status_code=403,
                    )
            else:
                if active_guard.effective_mode is AuthMode.READ_ONLY:
                    try:
                        principal = active_guard.require_session(session_source)
                    except AccessDenied:
                        principal = None
                else:
                    principal = active_guard.require_session(session_source)

            token = _active_principal.set(principal)
            try:
                return await _invoke_maybe_async(func, *args, **kwargs)
            finally:
                _active_principal.reset(token)

        setattr(wrapper, "__authorized_callback__", True)
        setattr(wrapper, "__authorized_mutation__", bool(mutation))
        return wrapper

    if handler is None:
        return decorate
    return decorate(handler)


# ──────────────────────────────────────────────
# Socket.IO authentication/authorization (T1.4)
# ──────────────────────────────────────────────


def parse_cookie_header(cookie_header: str | None) -> dict[str, str]:
    """Разобрать заголовок ``Cookie`` в словарь name→value (без секретов)."""
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for chunk in str(cookie_header).split(";"):
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def decode_signed_session_cookie(
    cookie_value: str | None,
    secret_key: str | None = None,
) -> dict[str, Any] | None:
    """Проверить подпись Starlette/NiceGUI session-cookie и вернуть payload.

    Подпись — ``TimestampSigner(SECRET_KEY)`` (``storage_secret`` NiceGUI).
    Битый/просроченный/неподписанный cookie → ``None`` (fail-closed).
    """
    if not cookie_value:
        return None
    key = secret_key
    if key is None:
        try:
            from nicegui.storage import Storage

            key = Storage.secret
        except Exception:  # noqa: BLE001
            key = None
    if not key:
        try:
            from app.config import settings

            key = settings.SECRET_KEY
        except Exception:  # noqa: BLE001
            key = None
    if not key:
        return None
    try:
        signer = TimestampSigner(str(key))
        unsigned = signer.unsign(
            str(cookie_value).encode("utf-8"),
            max_age=SESSION_MAX_AGE,
        )
        payload = json.loads(base64.b64decode(unsigned))
    except (BadSignature, ValueError, TypeError):
        return None
    except Exception:  # noqa: BLE001 — fail-closed
        return None
    return payload if isinstance(payload, dict) else None


def _lookup_user_storage_principal(session_id: str | None) -> tuple[bool, "Principal | None"]:
    """Найти Principal в ``app.storage.user`` по id сессии.

    Возвращает ``(storage_found, principal)``. ``storage_found=True`` и
    ``principal=None`` означает, что сессия существует, но пользователь вышел
    (или не входил) — это отличаем от отсутствия runtime-storage в тестах.
    """
    if not session_id:
        return False, None
    try:
        from nicegui import app as nicegui_app

        user_storage = nicegui_app.storage._users.get(session_id)  # noqa: SLF001
    except Exception:  # noqa: BLE001
        return False, None
    if user_storage is None:
        return False, None
    try:
        raw = user_storage.get(PRINCIPAL_SESSION_KEY)
    except Exception:  # noqa: BLE001
        return True, None
    return True, Principal.from_session_dict(raw)


def principal_from_cookie_payload(payload: Mapping[str, Any] | None) -> Principal | None:
    """Восстановить Principal из payload подписанной сессии.

    Приоритет — серверный ``app.storage.user`` (текущее состояние сессии);
    прямой ``principal`` в подписанном cookie поддерживается как совместимый
    fallback (например, в unit-тестах без NiceGUI runtime).
    """
    if not isinstance(payload, Mapping):
        return None
    session_id = payload.get("id")
    if isinstance(session_id, str) and session_id:
        found, stored = _lookup_user_storage_principal(session_id)
        if found:
            return stored
    return Principal.from_session_dict(payload.get(PRINCIPAL_SESSION_KEY))


def extract_cookie_from_environ(
    environ: Mapping[str, Any] | None,
    cookie_name: str = SESSION_COOKIE_NAME,
) -> str | None:
    """Достать значение cookie из Engine.IO/Socket.IO ``environ``."""
    if not isinstance(environ, Mapping):
        return None
    cookie_header = environ.get("HTTP_COOKIE") or environ.get("COOKIE")
    if not cookie_header:
        scope = environ.get("asgi.scope")
        if isinstance(scope, Mapping):
            parts: list[str] = []
            for name_b, value_b in scope.get("headers") or ():
                try:
                    name = name_b.decode("latin-1").lower()
                    if name == "cookie":
                        parts.append(value_b.decode("latin-1"))
                except Exception:  # noqa: BLE001
                    continue
            cookie_header = "; ".join(parts) if parts else None
    if not cookie_header:
        return None
    return parse_cookie_header(str(cookie_header)).get(cookie_name)


def resolve_principal_from_environ(
    environ: Mapping[str, Any] | None,
) -> Principal | None:
    """Principal из подписанной session-cookie Socket.IO handshake."""
    cookie_value = extract_cookie_from_environ(environ)
    if cookie_value is None:
        return None
    payload = decode_signed_session_cookie(cookie_value)
    return principal_from_cookie_payload(payload)


def resolve_principal_from_client(
    client: Any,
    fallback: Principal | None = None,
) -> Principal | None:
    """Текущий Principal сессии NiceGUI-клиента (свежая проверка).

    Смотрит в серверный ``app.storage.user`` по id сессии из ``client.request``;
    при отсутствии runtime-storage допускает прямой ``principal`` в
    ``request.session`` (совместимость/тесты). После logout возвращает ``None``.
    """
    if client is None:
        return fallback
    if isinstance(client, Mapping):
        return Principal.from_session_dict(client.get(PRINCIPAL_SESSION_KEY))
    request = getattr(client, "request", None)
    session = getattr(request, "session", None) if request is not None else None
    if isinstance(session, Mapping):
        session_id = session.get("id")
        if isinstance(session_id, str) and session_id:
            found, stored = _lookup_user_storage_principal(session_id)
            if found:
                return stored
        return Principal.from_session_dict(session.get(PRINCIPAL_SESSION_KEY))
    return fallback


def is_mutating_event_message(msg: Mapping[str, Any] | None, default: bool = True) -> bool:
    """Определить по метаданным NiceGUI-listener, является ли событие мутацией.

    Обработчик, обёрнутый ``authorized_callback(..., mutation=False)``, имеет
    ``__authorized_mutation__ == False``. Неизвестный/необёрнутый обработчик
    трактуется fail-closed как мутирующий.
    """
    if not isinstance(msg, Mapping):
        return default
    client_id = msg.get("client_id")
    element_id = msg.get("id")
    listener_id = msg.get("listener_id")
    if client_id is None or element_id is None or listener_id is None:
        return default
    try:
        from nicegui import Client

        client = Client.instances.get(client_id)
        if client is None:
            return default
        element = client.elements.get(element_id)
        if element is None:
            return default
        listener = getattr(element, "_event_listeners", {}).get(listener_id)
        if listener is None:
            return default
        handler = getattr(listener, "handler", None)
    except Exception:  # noqa: BLE001
        return default
    if handler is None:
        return default
    flag = getattr(handler, "__authorized_mutation__", None)
    if isinstance(flag, bool):
        return flag
    return default


class SocketAuthManager:
    """Хранит Principal Socket.IO-соединений и проверяет каждое событие.

    ``authenticate_connect`` вызывается на handshake: анонимный (без подписанной
    сессии) отклоняется ``AccessDenied(401)``; principal сохраняется по ``sid``.
    ``authorize_event`` для каждого события:

    1. требует сохранённый principal соединения;
    2. повторно резолвит актуальный principal сессии (logout/смена пользователя →
       отказ 403, «устаревший/чужой principal»);
    3. для мутирующего события вызывает ``AccessGuard.require_mutation``
       (в ``read_only`` — 403).
    """

    def __init__(
        self,
        guard_getter: Callable[[], AccessGuard | None] | None = None,
        *,
        principal_resolver: Callable[[Mapping[str, Any] | None], Principal | None] | None = None,
        fresh_resolver: Callable[[Mapping[str, Any], Principal], Principal | None] | None = None,
        mutating_checker: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self._guard_getter = guard_getter
        self._principal_resolver = principal_resolver or resolve_principal_from_environ
        self._fresh_resolver = fresh_resolver or self._default_fresh_resolver
        self._mutating_checker = mutating_checker or is_mutating_event_message
        self._connections: dict[str, Principal] = {}

    @property
    def connections(self) -> Mapping[str, Principal]:
        """Текущие аутентифицированные Socket.IO-соединения ``sid → Principal``."""
        return self._connections

    def _resolve_guard(self) -> AccessGuard:
        if self._guard_getter is not None:
            guard = self._guard_getter()
            if isinstance(guard, AccessGuard):
                return guard
        return get_active_guard()

    def principal_for(self, sid: str) -> Principal | None:
        """Principal, сохранённый для Socket.IO-соединения."""
        return self._connections.get(sid)

    def register(self, sid: str, principal: Principal) -> None:
        """Сохранить principal соединения."""
        self._connections[sid] = principal

    def clear(self, sid: str) -> None:
        """Удалить principal соединения (disconnect/logout)."""
        self._connections.pop(sid, None)

    def authenticate_connect(
        self,
        sid: str,
        environ: Mapping[str, Any] | None,
        auth: Any = None,
    ) -> Principal:
        """Проверить handshake и сохранить principal соединения.

        ``auth`` не является источником доверия (клиентский payload);
        principal резолвится только из подписанной сессии.
        """
        principal = self._principal_resolver(environ)
        if principal is None:
            raise AccessDenied("Требуется вход в систему", status_code=401)
        self.register(sid, principal)
        return principal

    def authorize_event(
        self,
        sid: str,
        msg: Mapping[str, Any] | None,
        *,
        is_mutating: bool | None = None,
    ) -> Principal:
        """Повторно проверить principal и право на событие до его обработки."""
        guard = self._resolve_guard()
        stored = self._connections.get(sid)
        if stored is None:
            raise AccessDenied(
                "Socket.IO соединение не аутентифицировано",
                status_code=401,
            )
        message: Mapping[str, Any] = msg if isinstance(msg, Mapping) else {}
        fresh = self._fresh_resolver(message, stored)
        if fresh is None or fresh != stored:
            raise AccessDenied(
                "Сессия устарела или принадлежит другому пользователю",
                status_code=403,
            )
        mutating = self._mutating_checker(message) if is_mutating is None else bool(is_mutating)
        if mutating:
            guard.require_mutation(fresh)
        return fresh

    @staticmethod
    def _default_fresh_resolver(
        msg: Mapping[str, Any],
        stored: Principal,
    ) -> Principal | None:
        client_id = msg.get("client_id") if isinstance(msg, Mapping) else None
        client = None
        if client_id is not None:
            try:
                from nicegui import Client

                client = Client.instances.get(client_id)
            except Exception:  # noqa: BLE001
                client = None
        if client is None:
            return stored
        return resolve_principal_from_client(client, fallback=None)


def install_socket_auth(
    sio: Any,
    guard_getter: Callable[[], AccessGuard | None] | None = None,
    *,
    manager: SocketAuthManager | None = None,
) -> SocketAuthManager:
    """Обернуть обработчики ``connect``/``event``/``disconnect`` Socket.IO.

    Сохраняет существующие обработчики NiceGUI: handshake отклоняется для
    анонимного соединения (``ConnectionRefusedError``), событие без валидного
    principal/мутации в ``read_only`` не доходит до исходного обработчика.
    """
    auth_manager = manager or SocketAuthManager(guard_getter=guard_getter)
    handlers = getattr(sio, "handlers", None)
    if handlers is None:
        handlers = {}
        sio.handlers = handlers
    namespace_handlers = handlers.setdefault("/", {})

    existing_connect = namespace_handlers.get("connect")
    existing_event = namespace_handlers.get("event")
    existing_disconnect = namespace_handlers.get("disconnect")

    async def guarded_connect(sid: str, environ: Any, auth: Any = None) -> bool:
        try:
            auth_manager.authenticate_connect(sid, environ, auth)
        except AccessDenied as exc:
            logger.warning("Socket.IO handshake denied: %s", exc.detail)
            try:
                from socketio.exceptions import ConnectionRefusedError

                raise ConnectionRefusedError(str(exc.detail)) from exc
            except ImportError:
                raise exc
        try:
            if existing_connect is None:
                return True
            result = existing_connect(sid, environ, auth)
            if inspect.isawaitable(result):
                result = await result
        except Exception:
            auth_manager.clear(sid)
            raise
        if result is False:
            auth_manager.clear(sid)
            return False
        return True

    async def guarded_event(sid: str, msg: Any) -> Any:
        try:
            auth_manager.authorize_event(sid, msg)
        except AccessDenied as exc:
            logger.warning("Socket.IO event denied: %s", exc.detail)
            raise
        if existing_event is None:
            return None
        result = existing_event(sid, msg)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def guarded_disconnect(sid: str, *args: Any) -> Any:
        auth_manager.clear(sid)
        if existing_disconnect is None:
            return None
        try:
            result = existing_disconnect(sid, *args)
        except TypeError:
            result = existing_disconnect(sid)
        if inspect.isawaitable(result):
            result = await result
        return result

    namespace_handlers["connect"] = guarded_connect
    namespace_handlers["event"] = guarded_event
    namespace_handlers["disconnect"] = guarded_disconnect
    return auth_manager
