"""Тесты Socket.IO handshake/events авторизации (T1.4, ADR-004).

Покрывают:
- анонимный Socket.IO handshake отклоняется (и через middleware, и на connect);
- principal валидной подписанной сессии сохраняется на соединении;
- каждое мутирующее событие повторно проверяет ``require_mutation(principal)``;
- устаревший/чужой principal (logout/смена пользователя) отклоняется;
- с сессией обычного пользователя мутация разрешена в ``required`` и
  запрещена в ``read_only``;
- ``install_socket_auth`` оборачивает реальные обработчики ``python-socketio``.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest
import socketio
from itsdangerous import TimestampSigner
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.core.access import (
    AccessDenied,
    AccessGuard,
    AuthMode,
    Principal,
    SocketAuthManager,
    decode_signed_session_cookie,
    extract_cookie_from_environ,
    install_socket_auth,
    resolve_principal_from_environ,
)
from app.core.middleware import MasterAccessMiddleware

SECRET = "socket-test-secret-key-0123456789abcdef"


class _StubAuthProvider:
    provider_name = "builtin"

    def __init__(self) -> None:
        self.available = True

    async def authenticate(self, username: str, password: str):
        return None

    async def get_current_user(self, token: str):
        return None

    async def create_user(self, username: str, password: str, roles: list):
        return None


def _sign_cookie(payload: dict, secret: str = SECRET) -> str:
    data = base64.b64encode(json.dumps(payload).encode("utf-8"))
    return TimestampSigner(secret).sign(data).decode("utf-8")


def _principal() -> Principal:
    return Principal(
        user_id="7",
        username="alice",
        auth_provider="builtin",
        roles=("user",),
    )


def _session_cookie(
    *,
    principal: Principal | None = None,
    session_id: str | None = None,
    secret: str = SECRET,
) -> str:
    payload: dict = {"id": session_id or "session-1"}
    principal = principal or _principal()
    payload["principal"] = principal.to_session_dict()
    return _sign_cookie(payload, secret)


@pytest.fixture
def secret_key(monkeypatch):
    """Зафиксировать SECRET_KEY для подписи/проверки session-cookie."""
    from nicegui.storage import Storage

    monkeypatch.setattr(Storage, "secret", SECRET)
    try:
        from app.config import settings

        monkeypatch.setattr(settings, "SECRET_KEY", SECRET)
    except Exception:  # noqa: BLE001
        pass
    return SECRET


@pytest.fixture
def guard():
    provider = _StubAuthProvider()
    return AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)


def test_decode_signed_session_cookie_rejects_tampering(secret_key):
    cookie = _sign_cookie({"id": "abc", "principal": _principal().to_session_dict()})
    payload = decode_signed_session_cookie(cookie, SECRET)
    assert payload is not None
    assert payload["id"] == "abc"
    assert payload["principal"]["username"] == "alice"

    assert decode_signed_session_cookie("not-a-cookie", SECRET) is None
    assert decode_signed_session_cookie(cookie, "another-secret") is None
    assert decode_signed_session_cookie(cookie, SECRET + "x") is None


def test_extract_cookie_from_environ_http_cookie_and_scope():
    cookie = _session_cookie()
    assert extract_cookie_from_environ({"HTTP_COOKIE": f"other=1; session={cookie}"}) == cookie
    scope = {"type": "http", "headers": [(b"cookie", f"session={cookie}".encode("latin-1"))]}
    assert extract_cookie_from_environ({"asgi.scope": scope}) == cookie
    assert extract_cookie_from_environ({}) is None


def test_resolve_principal_from_environ_requires_valid_signature(secret_key):
    cookie = _session_cookie()
    principal = resolve_principal_from_environ({"HTTP_COOKIE": f"session={cookie}"})
    assert principal == _principal()

    bad = _session_cookie(secret="wrong-secret")
    assert resolve_principal_from_environ({"HTTP_COOKIE": f"session={bad}"}) is None
    assert resolve_principal_from_environ({"HTTP_COOKIE": "session=broken"}) is None
    assert resolve_principal_from_environ({}) is None


def test_handshake_prefers_server_user_storage_over_cookie_principal(secret_key):
    """После logout старая cookie с principal не должна проходить handshake."""
    from nicegui import app as nicegui_app

    session_id = "socket-storage-session"
    storage = {"principal": _principal().to_session_dict()}
    nicegui_app.storage._users[session_id] = storage  # noqa: SLF001
    try:
        cookie = _sign_cookie({"id": session_id})
        assert resolve_principal_from_environ({"HTTP_COOKIE": f"session={cookie}"}) == _principal()

        # logout очистил user storage, но в старой подписанной cookie principal остался.
        storage.pop("principal")
        stale_cookie = _sign_cookie({"id": session_id, "principal": _principal().to_session_dict()})
        assert resolve_principal_from_environ({"HTTP_COOKIE": f"session={stale_cookie}"}) is None
    finally:
        nicegui_app.storage._users.pop(session_id, None)  # noqa: SLF001


def test_anonymous_handshake_rejected(secret_key, guard):
    manager = SocketAuthManager(guard_getter=lambda: guard)

    with pytest.raises(AccessDenied) as exc_info:
        manager.authenticate_connect("sid-anon", {})
    assert exc_info.value.status_code == 401
    assert manager.principal_for("sid-anon") is None
    assert manager.connections == {}


def test_valid_signed_session_handshake_stores_principal(secret_key, guard):
    manager = SocketAuthManager(guard_getter=lambda: guard)
    cookie = _session_cookie()

    principal = manager.authenticate_connect(
        "sid-ok",
        {"HTTP_COOKIE": f"session={cookie}"},
    )

    assert principal == _principal()
    assert manager.principal_for("sid-ok") == _principal()
    assert manager.connections["sid-ok"] == _principal()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "restore", "delete", "retention", "export"])
async def test_mutating_event_requires_required_mode_and_principal(secret_key, operation):
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    manager = SocketAuthManager(guard_getter=lambda: guard)
    cookie = _session_cookie()
    manager.authenticate_connect("sid-1", {"HTTP_COOKIE": f"session={cookie}"})

    # В required с сессией обычного пользователя мутация разрешена.
    principal = manager.authorize_event("sid-1", {"client_id": "test-client"}, is_mutating=True)
    assert principal == _principal()

    # В read_only мутирующее событие отклоняется (403).
    guard.auth_mode = AuthMode.READ_ONLY
    with pytest.raises(AccessDenied) as exc_info:
        manager.authorize_event("sid-1", {"client_id": "test-client"}, is_mutating=True)
    assert exc_info.value.status_code == 403

    # Read-only событие в read_only проходит, если principal соединения валиден.
    assert manager.authorize_event(
        "sid-1",
        {"client_id": "test-client"},
        is_mutating=False,
    ) == _principal()

    # Неавторизованное соединение (без handshake) отклоняется.
    with pytest.raises(AccessDenied) as exc_info:
        manager.authorize_event("sid-unknown", {}, is_mutating=False)
    assert exc_info.value.status_code == 401


def test_event_with_stale_or_foreign_principal_rejected(secret_key, guard):
    manager = SocketAuthManager(guard_getter=lambda: guard)
    cookie = _session_cookie()
    manager.authenticate_connect("sid-1", {"HTTP_COOKIE": f"session={cookie}"})

    # logout: свежий principal отсутствует
    manager._fresh_resolver = lambda msg, stored: None  # noqa: SLF001
    with pytest.raises(AccessDenied) as exc_info:
        manager.authorize_event("sid-1", {"client_id": "c"}, is_mutating=False)
    assert exc_info.value.status_code == 403

    # чужой principal (другой пользователь в той же сессии/другой client_id)
    foreign = Principal(
        user_id="99",
        username="mallory",
        auth_provider="builtin",
        roles=("user",),
    )
    manager._fresh_resolver = lambda msg, stored: foreign  # noqa: SLF001
    with pytest.raises(AccessDenied) as exc_info:
        manager.authorize_event("sid-1", {"client_id": "c"}, is_mutating=True)
    assert exc_info.value.status_code == 403


def test_event_mutation_detected_from_nicegui_listener_metadata(secret_key, guard):
    monkeypatch = pytest.MonkeyPatch()
    try:
        from nicegui import Client
        from nicegui.event_listener import EventListener

        class _FakeClient:
            instances = {}

            def __init__(self):
                self.id = "fake-client"
                self.elements = {}
                self.request = type("Req", (), {})()
                self.request.session = {"principal": _principal().to_session_dict()}
                Client.instances[self.id] = self

        # Проверка метаданных handler без поднятия полного NiceGUI-клиента:
        def safe_handler():
            return None

        def mutating_handler():
            return None

        from app.core.access import authorized_callback

        safe_wrapped = authorized_callback(safe_handler, mutation=False, guard=guard)
        mutating_wrapped = authorized_callback(mutating_handler, mutation=True, guard=guard)
        assert getattr(safe_wrapped, "__authorized_mutation__") is False
        assert getattr(mutating_wrapped, "__authorized_mutation__") is True

        # is_mutating_event_message читает metadata; без реального клиента
        # неизвестный обработчик трактуется fail-closed как мутирующий.
        from app.core.access import is_mutating_event_message

        assert is_mutating_event_message({}) is True

        fake_client = _FakeClient()
        fake_element = type("FakeElement", (), {})()
        fake_element._event_listeners = {}
        fake_client.elements[1] = fake_element
        safe_listener = EventListener(
            element_id=1,
            type="click",
            args=None,
            handler=safe_wrapped,
            js_handler=None,
            throttle=0.0,
            leading_events=True,
            trailing_events=True,
            request=None,
        )
        mut_listener = EventListener(
            element_id=1,
            type="click",
            args=None,
            handler=mutating_wrapped,
            js_handler=None,
            throttle=0.0,
            leading_events=True,
            trailing_events=True,
            request=None,
        )
        fake_element._event_listeners[safe_listener.id] = safe_listener
        fake_element._event_listeners[mut_listener.id] = mut_listener

        manager = SocketAuthManager(guard_getter=lambda: guard)
        cookie = _session_cookie()
        manager.authenticate_connect("sid-1", {"HTTP_COOKIE": f"session={cookie}"})
        guard.auth_mode = AuthMode.READ_ONLY
        # safe listener разрешён в read_only, mutating — отклонён (403)
        msg_safe = {
            "client_id": fake_client.id,
            "id": 1,
            "listener_id": safe_listener.id,
        }
        msg_mut = {
            "client_id": fake_client.id,
            "id": 1,
            "listener_id": mut_listener.id,
        }
        assert manager.authorize_event("sid-1", msg_safe) == _principal()
        with pytest.raises(AccessDenied) as exc_info:
            manager.authorize_event("sid-1", msg_mut)
        assert exc_info.value.status_code == 403
    finally:
        try:
            from nicegui import Client

            Client.instances.pop("fake-client", None)
        except Exception:  # noqa: BLE001
            pass
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_install_socket_auth_wraps_connect_event_disconnect(secret_key):
    provider = _StubAuthProvider()
    guard = AccessGuard(auth_provider=provider, auth_mode=AuthMode.REQUIRED)
    sio = socketio.AsyncServer(async_mode="asgi")
    connected: list[str] = []
    events: list[tuple[str, dict]] = []

    async def connect_handler(sid, environ, auth=None):
        connected.append(sid)
        return True

    async def event_handler(sid, msg):
        events.append((sid, msg))

    sio.on("connect", connect_handler)
    sio.on("event", event_handler)
    manager = install_socket_auth(sio, guard_getter=lambda: guard)
    handlers = sio.handlers["/"]

    # анонимный handshake отклонён
    with pytest.raises(socketio.exceptions.ConnectionRefusedError):
        await handlers["connect"]("sid-anon", {})
    assert connected == []

    # валидная подписанная сессия — handshake успешен, principal сохранён
    cookie = _session_cookie()
    result = await handlers["connect"]("sid-1", {"HTTP_COOKIE": f"session={cookie}"})
    assert result is True
    assert connected == ["sid-1"]
    assert manager.principal_for("sid-1") == _principal()

    # мутирующее событие в required разрешено и доходит до исходного handler
    msg = {"client_id": "c", "id": 1, "listener_id": 1}
    await handlers["event"]("sid-1", msg)
    assert events == [("sid-1", msg)]

    # в read_only событие отклоняется и не доходит до handler
    guard.auth_mode = AuthMode.READ_ONLY
    with pytest.raises(AccessDenied):
        await handlers["event"]("sid-1", msg)
    assert events == [("sid-1", msg)]

    # disconnect очищает principal соединения
    await handlers["disconnect"]("sid-1")
    assert manager.principal_for("sid-1") is None


@pytest.mark.asyncio
async def test_install_socket_auth_clears_principal_on_original_connect_refusal(secret_key):
    guard = AccessGuard(auth_provider=_StubAuthProvider(), auth_mode=AuthMode.REQUIRED)
    sio = socketio.AsyncServer(async_mode="asgi")

    async def connect_handler(sid, environ, auth=None):
        return False

    sio.on("connect", connect_handler)
    manager = install_socket_auth(sio, guard_getter=lambda: guard)
    cookie = _session_cookie()

    result = await sio.handlers["/"]["connect"]("sid-refused", {"HTTP_COOKIE": f"session={cookie}"})
    assert result is False
    assert manager.principal_for("sid-refused") is None


@pytest.mark.asyncio
async def test_middleware_rejects_anonymous_socket_handshake_and_allows_login(secret_key):
    guard = AccessGuard(auth_provider=_StubAuthProvider(), auth_mode=AuthMode.REQUIRED)

    async def ok_endpoint(request):
        return PlainTextResponse("ok")

    inner = Starlette(
        routes=[
            Route("/_nicegui_ws/socket.io/", ok_endpoint),
            Route("/login", ok_endpoint),
            Route("/login/logout", ok_endpoint),
            Route("/socket.io/", ok_endpoint),
        ]
    )
    app = MasterAccessMiddleware(inner, guard=guard)
    transport = httpx.ASGITransport(app=app)

    cookie = _session_cookie()
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        anonymous = await client.get("/_nicegui_ws/socket.io/?EIO=4&transport=polling")
        assert anonymous.status_code == 401

        anonymous_root = await client.get("/socket.io/")
        assert anonymous_root.status_code == 401

        authenticated = await client.get(
            "/_nicegui_ws/socket.io/",
            headers={"Cookie": f"session={cookie}"},
        )
        assert authenticated.status_code == 200

        # /login и /login/logout — публичный allowlist (без сессии)
        assert (await client.get("/login")).status_code == 200
        assert (await client.get("/login/logout")).status_code == 200
