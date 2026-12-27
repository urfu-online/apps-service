"""Тесты авторизации NiceGUI-страниц/callbacks и UI-логина (T1.4, ADR-004).

Покрывают:
- ``authorized_page``: логин без сессии в required, рендер в read_only/при
  недоступном провайдере;
- ``authorized_callback``: отказ мутаций без сессии/в read_only до вызова
  обработчика, разрешение с сессией обычного пользователя в required;
- минимальный UI-логин/logout (``app.ui.login_page``): ``AuthProvider.authenticate``,
  Principal в подписанной сессии/``app.storage.user``, без секретов;
- ``X-Forwarded-Prefix`` (Caddy subfolder ``/admin``): санитизация заголовка,
  action формы ``{prefix}/login`` в ``authorized_page``/``login_page_get/post``,
  редиректы остаются без префикса (добавляет NiceGUI
  ``RedirectWithPrefixMiddleware``);
- статическую проверку: все ``@ui.page`` через ``authorized_page``, все
  callback-и в ``app/ui/`` обёрнуты ``authorized_callback``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

import app.core.access as access_module
from app.core.access import (
    AccessDenied,
    AccessGuard,
    AuthMode,
    Principal,
    authorized_callback,
    authorized_page,
    get_current_principal,
)
from app.ui import login_page


class _StubAuthProvider:
    """Ordinary-user auth provider (без роль-модели/RBAC)."""

    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True
        self.password = "s3cret-pass"
        self.user = {
            "sub": "7",
            "username": "alice",
            "email": "alice@example.com",
            "is_active": True,
            "roles": ["user"],
        }
        self.authenticate_calls = 0
        self.tokens: list[str] = []

    async def authenticate(self, username: str, password: str):
        self.authenticate_calls += 1
        if username == "alice" and password == self.password:
            return dict(self.user)
        return None

    async def get_current_user(self, token: str):
        self.tokens.append(token)
        if token != "valid-token":
            return None
        return dict(self.user)

    async def create_user(self, username: str, password: str, roles: list):
        return None


def _principal_dict() -> dict:
    return {
        "user_id": "7",
        "username": "alice",
        "auth_provider": "builtin",
        "roles": ["user"],
    }


def _make_client(
    principal: dict | None = None,
    path: str = "/services",
    headers: dict[str, str] | None = None,
):
    session: dict = {}
    if principal is not None:
        session["principal"] = principal
    request = SimpleNamespace(
        session=session,
        url=SimpleNamespace(path=path),
        state=SimpleNamespace(),
        headers=headers if headers is not None else {},
    )
    return SimpleNamespace(request=request)


@pytest.fixture
def guard(monkeypatch):
    provider = _StubAuthProvider()
    active_guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    monkeypatch.setattr(access_module, "get_active_guard", lambda: active_guard)
    return active_guard, provider


# ──────────────────────────────────────────────
# authorized_page
# ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_authorized_page_required_without_session_shows_login_form(guard, monkeypatch):
    active_guard, _provider = guard
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    called = {"page": False}

    @authorized_page
    async def protected_page():
        called["page"] = True
        return "secret-page-content"

    response = await protected_page()

    assert called["page"] is False
    assert isinstance(response, HTMLResponse)
    assert response.status_code == 200
    body = response.body.decode("utf-8")
    assert "<form" in body
    assert 'action="/login"' in body
    assert 'name="username"' in body
    assert 'name="password"' in body
    assert "secret-page-content" not in body


@pytest.mark.asyncio
async def test_authorized_page_with_session_renders_page(guard, monkeypatch):
    _active_guard, _provider = guard
    client = _make_client(_principal_dict())
    monkeypatch.setattr(access_module, "get_active_client", lambda: client)
    called = {"page": False}

    @authorized_page
    async def protected_page():
        called["page"] = True
        return "page-content"

    result = await protected_page()

    assert called["page"] is True
    assert result == "page-content"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "unavailable_provider"])
async def test_authorized_page_read_only_renders_without_login(guard, monkeypatch, mode):
    active_guard, provider = guard
    if mode == "read_only":
        active_guard.auth_mode = AuthMode.READ_ONLY
    else:
        provider.available = False
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    called = {"page": False}

    @authorized_page
    async def protected_page():
        called["page"] = True
        return "read-only-page"

    assert active_guard.effective_mode is AuthMode.READ_ONLY
    result = await protected_page()
    assert called["page"] is True
    assert result == "read-only-page"


# ──────────────────────────────────────────────
# authorized_callback
# ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "restore", "delete", "retention", "export"])
async def test_mutating_callbacks_denied_without_session_and_in_read_only(guard, monkeypatch, operation):
    active_guard, provider = guard
    called: list[str] = []

    async def operation_handler():
        called.append(operation)
        return "done"

    wrapped = authorized_callback(operation_handler, mutation=True, guard=active_guard)

    # required без сессии → 403, обработчик не выполняется
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    with pytest.raises(AccessDenied) as exc_info:
        await wrapped()
    assert exc_info.value.status_code == 403
    assert called == []

    # read_only с сессией → 403
    active_guard.auth_mode = AuthMode.READ_ONLY
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))
    with pytest.raises(AccessDenied) as exc_info:
        await wrapped()
    assert exc_info.value.status_code == 403
    assert called == []

    # required с сессией обычного пользователя → мутация разрешена
    active_guard.auth_mode = AuthMode.REQUIRED
    result = await wrapped()
    assert result == "done"
    assert called == [operation]

    # недоступный провайдер → fail-closed read_only (мутация запрещена)
    provider.available = False
    with pytest.raises(AccessDenied) as exc_info:
        await wrapped()
    assert exc_info.value.status_code == 403
    assert called == [operation]


@pytest.mark.asyncio
async def test_non_mutating_callback_requires_session_in_required(guard, monkeypatch):
    active_guard, _provider = guard
    called = {"count": 0}

    def read_only_handler():
        called["count"] += 1
        return "ok"

    wrapped = authorized_callback(read_only_handler, mutation=False, guard=active_guard)

    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    with pytest.raises(AccessDenied) as exc_info:
        await wrapped()
    assert exc_info.value.status_code == 401
    assert called["count"] == 0

    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))
    assert await wrapped() == "ok"
    assert called["count"] == 1


@pytest.mark.asyncio
async def test_safe_read_only_callback_allowed_anonymously_in_read_only(guard, monkeypatch):
    active_guard, _provider = guard
    active_guard.auth_mode = AuthMode.READ_ONLY
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(None))
    called = {"count": 0}

    def read_only_handler():
        called["count"] += 1
        return "ok"

    wrapped = authorized_callback(read_only_handler, mutation=False, guard=active_guard)
    assert await wrapped() == "ok"
    assert called["count"] == 1


@pytest.mark.asyncio
async def test_authorized_callback_exposes_verified_principal(guard, monkeypatch):
    active_guard, _provider = guard
    monkeypatch.setattr(access_module, "get_active_client", lambda: _make_client(_principal_dict()))
    seen = {}

    async def handler():
        seen["principal"] = get_current_principal()
        return "ok"

    wrapped = authorized_callback(handler, mutation=True, guard=active_guard)
    assert await wrapped() == "ok"
    assert seen["principal"] == Principal.from_session_dict(_principal_dict())
    # после завершения обработчика контекст очищен
    assert get_current_principal() is None


# ──────────────────────────────────────────────
# login_page: логин/сессия/logout
# ──────────────────────────────────────────────


def _make_form_request(
    body: str = "",
    session: dict | None = None,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/login",
        "raw_path": b"/login",
        "query_string": b"",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")]
        + (headers or []),
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "session": session if session is not None else {},
    }
    payload = body.encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def nicegui_user_storage():
    """Изолированный in-memory app.storage.user для unit-теста login_page."""
    from nicegui import app as nicegui_app
    from nicegui import storage as nicegui_storage
    from nicegui.observables import ObservableDict

    session_id = "test-session-login"
    user_storage = ObservableDict()
    nicegui_app.storage._users[session_id] = user_storage  # noqa: SLF001
    context_request = SimpleNamespace(session={"id": session_id})
    token = nicegui_storage.request_contextvar.set(context_request)
    try:
        yield session_id, user_storage
    finally:
        nicegui_storage.request_contextvar.reset(token)
        nicegui_app.storage._users.pop(session_id, None)  # noqa: SLF001


@pytest.mark.asyncio
async def test_login_post_authenticates_and_stores_principal_in_signed_session(
    guard,
    monkeypatch,
    nicegui_user_storage,
):
    active_guard, provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    session_id, user_storage = nicegui_user_storage
    request = _make_form_request(
        urlencode({"username": "alice", "password": provider.password, "next": "/logs"})
    )

    response = await login_page.login_page_post(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/logs"
    assert provider.authenticate_calls == 1
    assert request.session["principal"]["username"] == "alice"
    assert request.session["principal"]["roles"] == ["user"]
    assert user_storage["principal"]["username"] == "alice"
    assert "password" not in json.dumps(user_storage["principal"])
    assert provider.password not in json.dumps(user_storage["principal"])


@pytest.mark.asyncio
async def test_login_post_rejects_invalid_credentials(guard, monkeypatch, nicegui_user_storage):
    active_guard, _provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    _session_id, user_storage = nicegui_user_storage
    request = _make_form_request(urlencode({"username": "alice", "password": "wrong"}))

    response = await login_page.login_page_post(request)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == 401
    assert "principal" not in request.session
    assert "principal" not in user_storage
    assert b"<form" in response.body


@pytest.mark.asyncio
async def test_login_post_disabled_in_read_only(guard, monkeypatch, nicegui_user_storage):
    active_guard, _provider = guard
    active_guard.auth_mode = AuthMode.READ_ONLY
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    _session_id, user_storage = nicegui_user_storage
    request = _make_form_request(urlencode({"username": "alice", "password": "s3cret-pass"}))

    response = await login_page.login_page_post(request)

    assert response.status_code == 403
    assert "principal" not in request.session
    assert "principal" not in user_storage


@pytest.mark.asyncio
async def test_logout_clears_principal_and_redirects_to_login(
    guard,
    monkeypatch,
    nicegui_user_storage,
):
    active_guard, provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    _session_id, user_storage = nicegui_user_storage
    request = _make_form_request(
        urlencode({"username": "alice", "password": provider.password})
    )
    await login_page.login_page_post(request)
    assert "principal" in user_storage

    response = await login_page.logout_page_post(request)

    assert isinstance(response, RedirectResponse)
    assert response.headers["location"] == "/login"
    assert "principal" not in request.session
    assert "principal" not in user_storage


def test_safe_next_path_rejects_external_urls():
    assert login_page.safe_next_path("/logs") == "/logs"
    assert login_page.safe_next_path("https://evil.example") == "/"
    assert login_page.safe_next_path("//evil.example/x") == "/"
    assert login_page.safe_next_path("/\\evil.example") == "/"
    assert login_page.safe_next_path("") == "/"


def test_login_page_renders_form_or_read_only_notice():
    html = login_page.render_login_page_html(next_path="/backups")
    assert 'action="/login"' in html
    assert 'name="username"' in html
    assert 'value="/backups"' in html
    assert "<form" in html

    read_only_html = login_page.render_login_page_html(read_only=True)
    assert "read_only" in read_only_html
    assert "<form" not in read_only_html


# ──────────────────────────────────────────────
# X-Forwarded-Prefix: subfolder-монтирование /admin за Caddy (находка yoga, HIGH-1)
# ──────────────────────────────────────────────

_ADMIN_PREFIX_HEADER = [(b"x-forwarded-prefix", b"/admin")]


def test_sanitize_forwarded_prefix():
    sanitize = login_page.sanitize_forwarded_prefix
    assert sanitize("/admin") == "/admin"
    assert sanitize("/admin/") == "/admin"  # завершающий слэш отбрасывается
    assert sanitize("/a/b/c") == "/a/b/c"
    assert sanitize(None) == ""
    assert sanitize("") == ""
    assert sanitize("/") == ""  # корень → префикс не применяется
    assert sanitize("//evil.example") == ""  # protocol-relative
    assert sanitize("https://evil.example/admin") == ""  # абсолютный URL
    assert sanitize("admin") == ""  # без ведущего слэша
    assert sanitize("/ad min") == ""  # пробел
    assert sanitize('/ad"min') == ""  # кавычка (инъекция в action)
    assert sanitize("/ad\r\nmin") == ""  # управляющие символы
    assert sanitize("/ad\\min") == ""  # backslash
    assert sanitize("/админ") == "/админ"  # не-ASCII в пути допустим


def test_render_login_page_html_uses_prefix_in_form_action():
    html = login_page.render_login_page_html(prefix="/admin")
    assert 'action="/admin/login"' in html
    # render санитизирует сам: /admin/ и мусорные префиксы не ломают форму
    assert 'action="/admin/login"' in login_page.render_login_page_html(prefix="/admin/")
    assert 'action="/login"' in login_page.render_login_page_html(prefix="/a\"b")
    # без префикса — обратная совместимость
    assert 'action="/login"' in login_page.render_login_page_html()


@pytest.mark.asyncio
async def test_authorized_page_login_form_uses_forwarded_prefix(guard, monkeypatch):
    monkeypatch.setattr(
        access_module,
        "get_active_client",
        lambda: _make_client(None, headers={"x-forwarded-prefix": "/admin"}),
    )

    @authorized_page
    async def protected_page():
        return "secret-page-content"

    response = await protected_page()

    assert isinstance(response, HTMLResponse)
    body = response.body.decode("utf-8")
    assert 'action="/admin/login"' in body
    assert "secret-page-content" not in body


@pytest.mark.asyncio
async def test_login_page_get_renders_prefixed_form(guard, monkeypatch):
    active_guard, _provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    request = _make_form_request(headers=_ADMIN_PREFIX_HEADER)

    response = await login_page.login_page_get(request)

    assert response.status_code == 200
    assert b'action="/admin/login"' in response.body


@pytest.mark.asyncio
async def test_login_page_get_redirect_keeps_location_unprefixed(guard, monkeypatch):
    """С валидной сессией — 303 на next БЕЗ префикса в Location:
    RedirectWithPrefixMiddleware NiceGUI сам добавит X-Forwarded-Prefix."""
    active_guard, _provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    request = _make_form_request(
        session={"principal": _principal_dict()}, headers=_ADMIN_PREFIX_HEADER
    )

    response = await login_page.login_page_get(request)

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_login_post_error_page_uses_prefix(
    guard, monkeypatch, nicegui_user_storage
):
    active_guard, _provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    request = _make_form_request(
        urlencode({"username": "alice", "password": "wrong"}),
        headers=_ADMIN_PREFIX_HEADER,
    )

    response = await login_page.login_page_post(request)

    assert response.status_code == 401
    assert b'action="/admin/login"' in response.body


@pytest.mark.asyncio
async def test_login_post_success_redirect_keeps_location_unprefixed(
    guard, monkeypatch, nicegui_user_storage
):
    active_guard, provider = guard
    monkeypatch.setattr(login_page, "get_active_guard", lambda: active_guard)
    request = _make_form_request(
        urlencode({"username": "alice", "password": provider.password, "next": "/logs"}),
        headers=_ADMIN_PREFIX_HEADER,
    )

    response = await login_page.login_page_post(request)

    assert isinstance(response, RedirectResponse)
    assert response.headers["location"] == "/logs"


@pytest.mark.asyncio
async def test_login_form_response_minimal_fallback_uses_prefix(monkeypatch):
    """Fallback без app.ui.login_page (исключение рендера) тоже учитывает
    префикс: action="{prefix}/login"."""
    def _boom(**kwargs):
        raise RuntimeError("no login page module")

    monkeypatch.setattr(login_page, "render_login_page_html", _boom)

    response = access_module._login_form_response("/services", "/admin")

    assert response.status_code == 200
    assert 'action="/admin/login"' in response.body.decode("utf-8")


def test_login_routes_registered_and_allowlisted():
    from app.core.middleware import PUBLIC_ALLOWLIST, PUBLIC_ALLOWLIST_PREFIXES
    import app.main  # noqa: F401 — регистрирует login-маршруты
    from nicegui import app as nicegui_app

    paths = [getattr(route, "path", None) for route in nicegui_app.routes]
    assert "/login" in paths
    assert "/login/logout" in paths
    assert "/login" in PUBLIC_ALLOWLIST
    assert any(prefix.startswith("/login") for prefix in PUBLIC_ALLOWLIST_PREFIXES)


# ──────────────────────────────────────────────
# Статические проверки обёртывания
# ──────────────────────────────────────────────

_APP_DIR = Path(__file__).resolve().parents[2] / "app"
_UI_DIR = _APP_DIR / "ui"
_ALLOWLISTED_UI_FILES = {
    "app/ui/login_page.py",  # публичная HTML-форма без NiceGUI callbacks
}
_CALLBACK_KWARGS = {"on_click", "on_change", "on_refresh", "on_action"}


def _is_authorized_callback(expr: ast.AST) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if isinstance(func, ast.Name):
        return func.id == "authorized_callback"
    if isinstance(func, ast.Attribute):
        return func.attr == "authorized_callback"
    return False


def test_all_ui_pages_registered_through_authorized_page():
    tree = ast.parse((_APP_DIR / "main.py").read_text(encoding="utf-8"))
    page_functions = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        has_ui_page = False
        has_authorized_page = False
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            is_ui_page = (
                isinstance(target, ast.Attribute)
                and target.attr == "page"
                and isinstance(target.value, ast.Name)
                and target.value.id == "ui"
            )
            if is_ui_page:
                has_ui_page = True
            if isinstance(target, ast.Name) and target.id == "authorized_page":
                has_authorized_page = True
            if isinstance(target, ast.Attribute) and target.attr == "authorized_page":
                has_authorized_page = True
        if has_ui_page:
            page_functions.append((node.name, has_authorized_page))

    assert page_functions, "в main.py не найдено @ui.page"
    assert all(ok for _name, ok in page_functions), page_functions


def test_all_ui_callbacks_wrapped_through_authorized_callback():
    offenders: list[str] = []
    for path in sorted(_UI_DIR.rglob("*.py")):
        rel = path.relative_to(_APP_DIR.parent).as_posix()
        if rel in _ALLOWLISTED_UI_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg in _CALLBACK_KWARGS and not _is_authorized_callback(keyword.value):
                    offenders.append(f"{rel}:{node.lineno}: {keyword.arg} не обёрнут")
            # Element.on(...) / ui.on(...) / table.on(...)
            if isinstance(node.func, ast.Attribute) and node.func.attr == "on":
                if (
                    len(node.args) >= 2
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    if not _is_authorized_callback(node.args[1]):
                        offenders.append(f"{rel}:{node.lineno}: .on(...) не обёрнут")

    assert offenders == [], "\n".join(offenders)
