"""Shutdown master: ``health_checker.close`` вызывается как callable.

Регрессия повторной приёмки yoga (находка D): ``_safe`` ожидает callable
(``await coro_fn()``), но вызывался ``close()`` — готовая корутина;
в логе: ``shutdown step health_checker.close failed: 'coroutine' object
is not callable`` и корутина никогда не await'илась.
"""

import logging

import pytest
from fastapi import FastAPI

import app.main as main_module
from app.services.health_checker import HealthChecker


class _FakeNotifier:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(message)


class _FakeHealthChecker:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _clear_background_tasks():
    main_module._background_tasks.clear()
    yield
    main_module._background_tasks.clear()


def _fake_app(health_checker):
    app = FastAPI()
    app.state.telegram_notifier = _FakeNotifier()
    app.state.health_checker = health_checker
    return app


async def test_shutdown_awaits_health_checker_close_without_warning(caplog):
    checker = _FakeHealthChecker()
    app = _fake_app(checker)

    with caplog.at_level(logging.WARNING):
        await main_module.shutdown_tasks(app)

    assert checker.closed is True
    assert "health_checker.close failed" not in caplog.text
    assert "'coroutine' object is not callable" not in caplog.text


async def test_shutdown_closes_real_health_checker_session():
    checker = HealthChecker()

    class _FakeSession:
        closed = False

        async def close(self):
            self.closed = True

    session = _FakeSession()
    checker.session = session
    app = _fake_app(checker)

    await main_module.shutdown_tasks(app)

    assert session.closed is True
