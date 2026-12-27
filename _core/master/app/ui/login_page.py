"""Минимальная UI-аутентификация Master: логин, подписанная сессия, logout (T1.4).

Форма логина отдаётся обычным HTML (``POST /login``) без NiceGUI Socket.IO:
это позволяет анонимному браузеру войти, хотя Socket.IO handshake требует
аутентифицированный principal (ADR-004 §1, §5). Результат
``AuthProvider.authenticate`` сохраняется как ``Principal`` в подписанной
NiceGUI-сессии ``app.storage.user`` (подпись — ``SECRET_KEY`` /
``storage_secret``) и в подписанной Starlette session-cookie.

Маршруты ``/login`` и ``/login/logout`` входят в публичный allowlist
middleware; ``read_only`` (включая недоступный auth-провайдер) вход отключает,
но страницы рендерятся без логина, а мутации запрещены ``require_mutation``.
"""

from __future__ import annotations

import html
import logging
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.core.access import (
    PRINCIPAL_SESSION_KEY,
    AuthMode,
    Principal,
    get_active_guard,
)

logger = logging.getLogger(__name__)

LOGIN_PATH = "/login"
LOGOUT_PATH = "/login/logout"


def safe_next_path(next_path: str | None) -> str:
    """Разрешить только локальный относительный путь (защита от open redirect)."""
    if not next_path or not isinstance(next_path, str):
        return "/"
    candidate = next_path.strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    if any(ch in candidate for ch in ("\r", "\n", "\\")):
        return "/"
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return "/"
    return candidate


def render_login_page_html(
    *,
    error: str | None = None,
    next_path: str = "/",
    read_only: bool = False,
) -> str:
    """Сформировать HTML страницы входа (без внешних ресурсов и секретов)."""
    next_value = html.escape(safe_next_path(next_path), quote=True)
    error_block = (
        f'<div class="error" role="alert">{html.escape(error)}</div>'
        if error
        else ""
    )
    if read_only:
        body = (
            '<div class="notice">UI работает в режиме read_only: '
            "вход не требуется, изменения запрещены.</div>"
        )
    else:
        body = (
            f"{error_block}"
            '<form method="post" action="/login" autocomplete="on">'
            f'<input type="hidden" name="next" value="{next_value}">'
            '<label for="username">Логин</label>'
            '<input id="username" name="username" type="text" '
            'autocomplete="username" required autofocus>'
            '<label for="password">Пароль</label>'
            '<input id="password" name="password" type="password" '
            'autocomplete="current-password" required>'
            '<button type="submit">Войти</button>'
            "</form>"
        )
    return (
        "<!doctype html>"
        '<html lang="ru">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Вход — Platform Manager</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;"
        "background:#f5f7fa;margin:0;display:flex;min-height:100vh;"
        "align-items:center;justify-content:center;color:#1f2937}"
        ".card{background:#fff;border-radius:12px;padding:32px;width:min(360px,90vw);"
        "box-shadow:0 10px 30px rgba(0,0,0,.08)}"
        "h1{font-size:1.35rem;margin:0 0 20px}"
        "label{display:block;font-size:.9rem;margin:12px 0 6px;color:#374151}"
        "input[type=text],input[type=password]{width:100%;box-sizing:border-box;"
        "padding:10px 12px;border:1px solid #d1d5db;border-radius:8px;font-size:1rem}"
        "button{margin-top:20px;width:100%;padding:10px 12px;border:0;border-radius:8px;"
        "background:#2563eb;color:#fff;font-size:1rem;cursor:pointer}"
        "button:hover{background:#1d4ed8}"
        ".error{margin:0 0 14px;padding:10px 12px;border-radius:8px;"
        "background:#fee2e2;color:#991b1b;font-size:.9rem}"
        ".notice{padding:10px 12px;border-radius:8px;background:#e0f2fe;"
        "color:#075985;font-size:.95rem}"
        "</style>"
        "</head>"
        "<body>"
        '<main class="card">'
        "<h1>Platform Manager</h1>"
        f"{body}"
        "</main>"
        "</body>"
        "</html>"
    )


def _current_request() -> Request | None:
    try:
        from nicegui.storage import request_contextvar

        return request_contextvar.get()
    except Exception:  # noqa: BLE001
        return None


def store_principal_in_session(request: Request | None, principal: Principal) -> dict[str, Any]:
    """Сохранить Principal в подписанной UI-сессии и ``app.storage.user``.

    Возвращает безопасный словарь Principal (без паролей/токенов).
    """
    data = principal.to_session_dict()
    if request is not None:
        session = getattr(request, "session", None)
        if session is not None:
            session[PRINCIPAL_SESSION_KEY] = data
        try:
            request.state.principal = principal
        except Exception:  # noqa: BLE001 — state может быть read-only в тестах
            pass
    try:
        from nicegui import app as nicegui_app

        try:
            nicegui_app.storage.user[PRINCIPAL_SESSION_KEY] = data
        except Exception:
            # Fallback для unit-тестов без NiceGUI request_contextvar:
            # пишем в уже созданный user-storage по id сессии запроса.
            session_id = None
            if request is not None:
                session = getattr(request, "session", None)
                if isinstance(session, Mapping):
                    session_id = session.get("id")
            if session_id:
                user_storage = nicegui_app.storage._users.get(session_id)  # noqa: SLF001
                if user_storage is not None:
                    user_storage[PRINCIPAL_SESSION_KEY] = data
    except Exception as exc:  # noqa: BLE001 — вне NiceGUI-контекста / unit-тесты
        logger.debug("NiceGUI user storage unavailable: %s", type(exc).__name__)
    return data


def clear_principal_from_session(request: Request | None = None) -> None:
    """Очистить Principal из UI-сессии и ``app.storage.user`` (logout)."""
    target_request = request or _current_request()
    if target_request is not None:
        session = getattr(target_request, "session", None)
        if session is not None:
            session.pop(PRINCIPAL_SESSION_KEY, None)
        try:
            state = getattr(target_request, "state", None)
            if state is not None and hasattr(state, "principal"):
                delattr(state, "principal")
        except Exception:  # noqa: BLE001
            pass
    try:
        from nicegui import app as nicegui_app

        try:
            nicegui_app.storage.user.pop(PRINCIPAL_SESSION_KEY, None)
        except Exception:
            session = getattr(target_request, "session", None) if target_request is not None else None
            session_id = session.get("id") if isinstance(session, Mapping) else None
            if session_id:
                user_storage = nicegui_app.storage._users.get(session_id)  # noqa: SLF001
                if user_storage is not None:
                    user_storage.pop(PRINCIPAL_SESSION_KEY, None)
    except Exception as exc:  # noqa: BLE001
        logger.debug("NiceGUI user storage unavailable on logout: %s", type(exc).__name__)


async def render_login_page(
    *,
    error: str | None = None,
    next_path: str = "/",
    read_only: bool = False,
) -> HTMLResponse:
    """Отрендерить HTML-ответ формы входа (используется route/страницами)."""
    return HTMLResponse(
        content=render_login_page_html(
            error=error,
            next_path=safe_next_path(next_path),
            read_only=read_only,
        ),
        status_code=200,
    )


async def login_page_get(request: Request) -> Response:
    """GET /login — форма входа (или уведомление read_only)."""
    guard = get_active_guard()
    read_only = guard.effective_mode is not AuthMode.REQUIRED
    next_path = safe_next_path(request.query_params.get("next"))
    if not read_only and guard.effective_mode is AuthMode.REQUIRED:
        try:
            guard.require_session(request)
        except Exception:  # noqa: BLE001 — нет сессии → показываем форму
            pass
        else:
            return RedirectResponse(safe_next_path(next_path), status_code=303)
    return HTMLResponse(
        content=render_login_page_html(next_path=next_path, read_only=read_only),
        status_code=200,
    )


async def _read_form(request: Request) -> dict[str, str]:
    raw = await request.body()
    try:
        parsed = parse_qs(raw.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        parsed = {}
    return {key: values[0] for key, values in parsed.items() if values}


async def login_page_post(request: Request) -> Response:
    """POST /login — проверить credentials через AuthProvider и открыть сессию."""
    guard = get_active_guard()
    if guard.effective_mode is not AuthMode.REQUIRED:
        return HTMLResponse(
            content=render_login_page_html(
                error="Вход отключён: UI работает в режиме read_only",
                read_only=True,
            ),
            status_code=403,
        )

    form = await _read_form(request)
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    next_path = safe_next_path(form.get("next"))
    if not username or not password:
        return HTMLResponse(
            content=render_login_page_html(
                error="Введите логин и пароль",
                next_path=next_path,
            ),
            status_code=400,
        )

    principal = await guard.authenticate(username, password)
    if principal is None:
        return HTMLResponse(
            content=render_login_page_html(
                error="Неверный логин или пароль",
                next_path=next_path,
            ),
            status_code=401,
        )

    store_principal_in_session(request, principal)
    logger.info("UI login succeeded for principal (provider=%s)", principal.auth_provider)
    return RedirectResponse(next_path, status_code=303)


async def logout_page_post(request: Request) -> Response:
    """POST /login/logout — завершить UI-сессию и вернуть на форму входа."""
    clear_principal_from_session(request)
    return RedirectResponse(LOGIN_PATH, status_code=303)


async def logout_current_user() -> None:
    """Logout из UI-callback (очищает подписанную сессию и user storage)."""
    clear_principal_from_session(_current_request())


def register_login_routes(nicegui_app: Any) -> None:
    """Зарегистрировать публичные маршруты логина/logout на NiceGUI-приложении.

    Регистрация на NiceGUI app (а не на внешнем FastAPI) нужна, чтобы запросы
    проходили через SessionMiddleware/RequestTrackingMiddleware NiceGUI и имели
    доступ к подписанной ``request.session`` и ``app.storage.user``.
    """
    existing: set[tuple[str, str]] = set()
    for route in nicegui_app.routes:
        path = getattr(route, "path", None)
        for method in getattr(route, "methods", None) or ():
            existing.add((path, str(method).upper()))
    if (LOGIN_PATH, "GET") not in existing:
        nicegui_app.add_api_route(
            LOGIN_PATH,
            login_page_get,
            methods=["GET"],
            include_in_schema=False,
            response_model=None,
        )
    if (LOGIN_PATH, "POST") not in existing:
        nicegui_app.add_api_route(
            LOGIN_PATH,
            login_page_post,
            methods=["POST"],
            include_in_schema=False,
            response_model=None,
        )
    if (LOGOUT_PATH, "POST") not in existing:
        nicegui_app.add_api_route(
            LOGOUT_PATH,
            logout_page_post,
            methods=["POST"],
            include_in_schema=False,
            response_model=None,
        )


__all__ = [
    "LOGIN_PATH",
    "LOGOUT_PATH",
    "clear_principal_from_session",
    "login_page_get",
    "login_page_post",
    "logout_current_user",
    "logout_page_post",
    "register_login_routes",
    "render_login_page",
    "render_login_page_html",
    "safe_next_path",
    "store_principal_in_session",
]
