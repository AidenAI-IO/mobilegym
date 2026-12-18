"""Lease lifecycle tests and an optional simulator storage isolation check."""

import asyncio
import os
from unittest.mock import AsyncMock, Mock

import pytest

from bench_env.env import MobileGymEnv
from service import api, page_pool
from service.sessions import Sessions


@pytest.fixture
def browsers(monkeypatch):
    launched = []

    def new_page():
        page = AsyncMock()
        page.is_closed = Mock(return_value=False)
        page.evaluate.return_value = True
        return page

    async def launch(**kwargs):
        browser = AsyncMock()
        browser.is_connected = Mock(return_value=True)
        context = browser.new_context.return_value
        context.browser = browser
        context.new_page.side_effect = new_page
        browser.contexts = [context]
        launched.append(browser)
        return browser

    def playwright():
        manager = AsyncMock()
        manager.start.return_value.chromium.launch.side_effect = launch
        return manager

    monkeypatch.setattr(page_pool, "async_playwright", playwright)
    monkeypatch.setattr(MobileGymEnv, "_attach_page_listeners", Mock())
    monkeypatch.setattr(MobileGymEnv, "setup_context_routes", AsyncMock())
    monkeypatch.setattr(MobileGymEnv, "_wait_ready", AsyncMock())
    return launched


def leases():
    pool = page_pool.PagePool(url="http://web/?storageIsolation=off", delay=0, pages_per_browser=2)
    return Sessions(3, pool.new_phone)


@pytest.mark.asyncio
async def test_concurrent_leases_pack_tabs_and_retire_only_idle_browsers(browsers):
    sessions = leases()
    try:
        a, b, c = await asyncio.gather(*(sessions.create(60) for _ in range(3)))
        first, second = browsers
        one, two, three = (sessions.active[s.id] for s in (a, b, c))
        old_page = one.env.page
        assert old_page is not two.env.page
        await sessions.close(one)
        old_page.close.assert_awaited_once()
        first.close.assert_not_awaited()
        two.env.page.close.assert_not_awaited()

        await sessions.create(60)
        assert len(browsers) == 2
        assert first.contexts[0].new_page.await_count == 3
        await sessions.close(three)
        second.close.assert_awaited_once()
        first.close.assert_not_awaited()
    finally:
        await sessions.shutdown()
    first.close.assert_awaited_once()
    assert sessions.available == 3


@pytest.mark.asyncio
async def test_cancelled_open_closes_late_tab_and_preserves_sibling(browsers):
    sessions = leases()
    await sessions.create(60)
    context = browsers[0].contexts[0]
    new_page = context.new_page.side_effect
    late = new_page()
    started, proceed = asyncio.Event(), asyncio.Event()

    async def delayed():
        started.set()
        await proceed.wait()
        return late

    context.new_page.side_effect = delayed
    creating = asyncio.create_task(sessions.create(60))
    await asyncio.wait_for(started.wait(), 1)
    creating.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await creating
    late.close.assert_awaited_once()
    browsers[0].close.assert_not_awaited()
    assert sessions.available == 2
    await sessions.shutdown()


@pytest.mark.asyncio
async def test_missing_storage_isolation_refuses_lease_without_resetting_shared_state(browsers):
    sessions = leases()
    await sessions.create(60)
    context = browsers[0].contexts[0]
    bad = context.new_page.side_effect()
    bad.evaluate.return_value = False
    context.new_page.side_effect = [bad]
    with pytest.raises(RuntimeError, match="storage isolation"):
        await sessions.create(60)
    bad.evaluate.assert_awaited_once()
    bad.close.assert_awaited_once()
    assert sessions.available == 2
    await sessions.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnected", [False, True])
async def test_concurrent_recovery_replaces_only_the_lost_group(browsers, disconnected):
    sessions = leases()
    for _ in range(3):
        await sessions.create(60)
    a, b, c = [s.env for s in sessions.active.values()]
    original, other = browsers
    if disconnected:
        original.is_connected.return_value = False
    else:
        original.contexts.clear()
    for phone in (a, b):
        phone.page.is_closed.return_value = True
        phone.page.evaluate.side_effect = RuntimeError("Target page, context or browser has been closed")
    await asyncio.gather(a.reset(), b.reset())
    assert len(browsers) == 3
    assert browsers[-1].contexts[0].new_page.await_count == 2
    other.close.assert_not_awaited()
    c.page.close.assert_not_awaited()
    await sessions.shutdown()


@pytest.mark.parametrize("setting,value", [("MOBILEGYM_ISOLATION", "unknown"), ("MOBILEGYM_PAGES_PER_BROWSER", "0")])
def test_invalid_pool_configuration_fails_before_startup(monkeypatch, setting, value):
    monkeypatch.setenv("MOBILEGYM_API_KEY", "local")
    monkeypatch.setenv("MOBILEGYM_ISOLATION", "pages")
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError, match=setting):
        api.from_env()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("MOBILEGYM_TEST_WEB_URL"), reason="requires a running simulator web server")
async def test_real_tabs_keep_storage_separate_across_reset_and_reallocation():
    pages = page_pool.PagePool(url=os.environ["MOBILEGYM_TEST_WEB_URL"], delay=0, pages_per_browser=2)
    sessions = Sessions(2, pages.new_phone)

    async def lease():
        created = await sessions.create(60)
        return sessions.active[created.id]

    async def store(phone, text):
        await phone.env.page.evaluate("""async text => {
            localStorage.setItem('test', text);
            await window.__SIM_FS__.write('/sdcard/Documents/test-pool.txt', text, {mimeType: 'text/plain'});
        }""", text)

    async def read(phone):
        return await phone.env.page.evaluate("""async () => {
            const file = await window.__SIM_FS__.read('/sdcard/Documents/test-pool.txt');
            return [localStorage.getItem('test'), await file?.text()];
        }""")

    try:
        a, b = await asyncio.gather(lease(), lease())
        assert a.env.page.context is b.env.page.context
        await asyncio.gather(store(a, "one"), store(b, "two"))
        assert await read(a) == ["one", "one"]
        assert await read(b) == ["two", "two"]
        await a.env.reset(app_ids=[])
        assert await read(a) == [None, None]
        assert await read(b) == ["two", "two"]
        await store(a, "previous owner")
        await sessions.close(a)
        replacement = await lease()
        assert replacement.env.page.context is b.env.page.context
        assert await read(replacement) == [None, None]
        assert await read(b) == ["two", "two"]
    finally:
        await sessions.shutdown()
