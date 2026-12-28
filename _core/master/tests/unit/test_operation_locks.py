"""Тесты ``OperationLocks`` (T2.4, ADR-006 §5).

Покрывают:
- захват/освобождение локов ``("service", name)`` и ``("snapshot", id)``;
- конкурентный доступ: один сервис сериализуется, разные сервисы — нет;
- фиксированный порядок захвата service → snapshot (нет дедлоков);
- timeout: занятость → ``False`` без удержания; ``timeout_s=0`` для
  планировщика — немедленный отказ;
- значение по умолчанию из ``KOPIA_LOCK_TIMEOUT_S``;
- отсутствие утечки записей реестра после освобождения/отмены.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.kopia.locks import (
    DEFAULT_LOCK_TIMEOUT_S,
    OperationLocks,
    normalize_lock_keys,
    service_key,
    snapshot_key,
)


@pytest.fixture
def locks() -> OperationLocks:
    return OperationLocks(default_timeout_s=0.05)


# ── normalize ──────────────────────────────────────────────────────────


def test_normalize_lock_keys_orders_service_before_snapshot():
    keys = normalize_lock_keys([snapshot_key("k1"), service_key("demo")])
    assert keys == (("service", "demo"), ("snapshot", "k1"))


def test_normalize_lock_keys_dedupes_and_supports_single_key():
    assert normalize_lock_keys(service_key("demo")) == (("service", "demo"),)
    assert normalize_lock_keys(
        [service_key("demo"), service_key("demo"), snapshot_key("k1")]
    ) == (("service", "demo"), ("snapshot", "k1"))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        (),
        ("unknown", "x"),
        ("service", ""),
        ("service", "   "),
        ("service", 123),
        ("service",),
        "service:demo",
    ],
)
def test_normalize_lock_keys_rejects_invalid(bad):
    with pytest.raises(ValueError):
        normalize_lock_keys(bad)


def test_operation_locks_rejects_negative_timeout():
    with pytest.raises(ValueError):
        OperationLocks(default_timeout_s=-1)


# ── acquire/release ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_acquire_and_release_clears_registry(locks):
    async with locks.acquire([service_key("demo")]) as acquired:
        assert acquired is True
        assert set(locks._locks) == {("service", "demo")}
    assert locks._locks == {}
    assert locks._refs == {}


@pytest.mark.asyncio
async def test_different_services_do_not_block_each_other(locks):
    async with locks.acquire([service_key("a")]) as first:
        assert first is True
        async with locks.acquire([service_key("b")], timeout_s=0) as second:
            assert second is True


@pytest.mark.asyncio
async def test_lock_contention_timeout_returns_false_without_holding(locks):
    async with locks.acquire([service_key("demo")]) as held:
        assert held is True
        async with locks.acquire([service_key("demo")], timeout_s=0.02) as other:
            assert other is False
        # не взяли лишнего: snapshot-лок свободен
        async with locks.acquire([snapshot_key("k1")], timeout_s=0) as snap:
            assert snap is True
    assert locks._locks == {}


@pytest.mark.asyncio
async def test_waiter_acquires_after_release():
    locks = OperationLocks(default_timeout_s=1.0)
    order: list[str] = []

    async def holder():
        async with locks.acquire([service_key("demo")]):
            order.append("holder-in")
            await asyncio.sleep(0.02)
            order.append("holder-out")

    async def waiter():
        await asyncio.sleep(0.005)
        async with locks.acquire([service_key("demo")], timeout_s=1.0) as got:
            assert got is True
            order.append("waiter-in")

    await asyncio.gather(holder(), waiter())
    assert order == ["holder-in", "holder-out", "waiter-in"]
    assert locks._locks == {}


@pytest.mark.asyncio
async def test_timeout_zero_fails_immediately_when_busy(locks):
    async with locks.acquire([service_key("demo")]):
        start = asyncio.get_event_loop().time()
        async with locks.acquire([service_key("demo")], timeout_s=0) as got:
            elapsed = asyncio.get_event_loop().time() - start
        assert got is False
        assert elapsed < 0.05


@pytest.mark.asyncio
async def test_default_timeout_reads_settings(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "KOPIA_LOCK_TIMEOUT_S", 0.03)
    locks = OperationLocks()
    async with locks.acquire([service_key("demo")]):
        start = asyncio.get_event_loop().time()
        async with locks.acquire([service_key("demo")]) as got:
            elapsed = asyncio.get_event_loop().time() - start
    assert got is False
    assert 0.02 <= elapsed < 0.5
    assert DEFAULT_LOCK_TIMEOUT_S == 5.0


# ── ordering / no deadlock ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fixed_order_prevents_deadlock_for_reversed_input(locks):
    async with locks.acquire(
        [snapshot_key("k1"), service_key("demo")]
    ) as held:
        assert held is True
        # Конкурент передаёт ключи в обратном порядке — лок берётся в
        # каноническом порядке service → snapshot и не дедлочится.
        async with locks.acquire(
            [snapshot_key("k1"), service_key("demo")], timeout_s=0.02
        ) as got:
            assert got is False
        # ничего не удержано конкурентом: сервис всё ещё занят владельцем
        async with locks.acquire([service_key("demo")], timeout_s=0) as snap:
            assert snap is False
        async with locks.acquire(
            [service_key("demo"), snapshot_key("k2")], timeout_s=0.02
        ) as partial:
            assert partial is False
        # свободный snapshot-ключ не «протёк» конкуренту
        async with locks.acquire([snapshot_key("k3")], timeout_s=0) as other_snap:
            assert other_snap is True


@pytest.mark.asyncio
async def test_two_snapshots_never_enter_critical_section_together():
    locks = OperationLocks(default_timeout_s=5.0)
    active = 0
    max_active = 0

    async def worker(i: int):
        nonlocal active, max_active
        keys = (
            [service_key("demo"), snapshot_key(f"k{i}")]
            if i % 2 == 0
            else [snapshot_key(f"k{i}"), service_key("demo")]
        )
        async with locks.acquire(keys, timeout_s=5.0) as got:
            assert got is True
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(worker(i) for i in range(6)))
    assert max_active == 1
    assert locks._locks == {}


@pytest.mark.asyncio
async def test_cancelled_waiter_releases_previous_keys():
    locks = OperationLocks(default_timeout_s=5.0)
    async with locks.acquire([snapshot_key("k2")]):
        task = asyncio.create_task(
            locks._acquire_keys([service_key("demo"), snapshot_key("k2")], 5.0)
        )
        await asyncio.sleep(0.02)  # task взял service и ждёт snapshot
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # service-лок отпущен отменённой задачей
        async with locks.acquire([service_key("demo")], timeout_s=0) as got:
            assert got is True
        # snapshot всё ещё держит внешний владелец
        async with locks.acquire([snapshot_key("k2")], timeout_s=0) as busy:
            assert busy is False
    assert locks._locks == {}


# ── try_acquire_no_wait ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_try_acquire_no_wait_and_release(locks):
    async with locks.acquire([service_key("demo")], timeout_s=0):
        assert await locks.try_acquire_no_wait([service_key("demo")]) is False
    assert await locks.try_acquire_no_wait([service_key("demo")]) is True
    assert await locks.try_acquire_no_wait([service_key("demo")]) is False
    await locks.release([service_key("demo")])
    assert locks._locks == {}
    assert await locks.try_acquire_no_wait([service_key("demo")]) is True
    await locks.release([service_key("demo")])
