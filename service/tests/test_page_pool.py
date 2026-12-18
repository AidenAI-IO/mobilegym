"""Lease lifecycle tests and an optional simulator storage isolation check."""

import asyncio
import os
from unittest.mock import AsyncMock, Mock

import httpx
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


@pytest.mark.asyncio
async def test_ten_phones_share_two_browsers_and_limit_parallel_starts(browsers, monkeypatch):
    monkeypatch.setenv("MOBILEGYM_CAPACITY", "10")
    monkeypatch.setenv("MOBILEGYM_API_KEY", "test")
    monkeypatch.delenv("MOBILEGYM_PAGES_PER_BROWSER", raising=False)
    monkeypatch.setenv("MOBILEGYM_PARALLEL_LOADS", "2")
    active = peak = 0

    async def ready(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    monkeypatch.setattr(MobileGymEnv, "_wait_ready", ready)
    app = api.from_env()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            requests = [client.post("/v1/sessions", headers={"Authorization": "Bearer test"}, json={})
                        for _ in range(10)]
            assert all(r.status_code == 201 for r in await asyncio.gather(*requests))
            assert [b.contexts[0].new_page.await_count for b in browsers] == [5, 5]
            assert peak == 2
    assert all(b.close.await_count == 1 for b in browsers)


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
@pytest.mark.parametrize("failure", ["page", "browser"])
async def test_close_error_retires_idle_group_and_recovers_capacity(browsers, failure):
    sessions = leases()
    created = await sessions.create(60)
    phone = sessions.active[created.id]
    group = phone.env._group
    driver = group._driver
    resource = phone.env.page if failure == "page" else browsers[0]
    resource.close.side_effect = RuntimeError("close failed")
    assert await sessions.close(phone)
    driver.stop.assert_awaited_once()
    assert not group.users and not phone.env._pool.groups
    assert sessions.available == sessions.capacity


@pytest.mark.asyncio
async def test_failed_tab_waits_for_sibling_and_prevents_reuse(browsers, monkeypatch):
    monkeypatch.setattr("service.sessions.CLOSE_WAIT_SEC", 0.05)
    sessions = leases()
    await sessions.create(60)
    await sessions.create(60)
    one, two = sessions.active.values()
    one.env.page.close.side_effect = RuntimeError("close failed")
    assert not await sessions.close(one)
    assert sessions.available == 1
    two.env.page.close.assert_not_awaited()
    three = await sessions.create(60)
    assert sessions.active[three.id].env._group is not two.env._group
    await sessions.close(two)
    await sessions.shutdown()
    assert sessions.available == sessions.capacity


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


@pytest.mark.asyncio
async def test_first_reset_recovers_after_browser_disconnect(browsers, monkeypatch):
    pool = leases()
    app = api.create_app(key="test", sessions=pool)
    async with app.router.lifespan_context(app):
        lease = await pool.create(60)
        env = pool.active[lease.id].env
        original = env.page
        browsers[0].is_connected.return_value = False
        original.is_closed.return_value = True

        async def ready(self, *, app_ids, timeout_ms):
            if self.page is original:
                raise RuntimeError("Target page, context or browser has been closed")
            assert app_ids == ["clock"]

        monkeypatch.setattr(MobileGymEnv, "_wait_ready", ready)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/v1/sessions/{lease.id}/reset", json={"app_ids": ["clock"]},
                                         headers={"Authorization": f"Bearer {lease.token}"})
        assert response.status_code == 204
        assert env.page is not original and len(browsers) == 2
        assert pool.active[lease.id].env is env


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
        assert await a.env.page.evaluate("""async () => {
            const worker = await navigator.serviceWorker.register('/map-sw.js');
            return isSecureContext && worker.scope === location.origin + '/';
        }""")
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


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("MOBILEGYM_TEST_WEB_URL"), reason="requires a running simulator web server")
async def test_copy_and_cut_round_trip_through_phone_clipboard():
    pages = page_pool.PagePool(url=os.environ["MOBILEGYM_TEST_WEB_URL"], delay=0, pages_per_browser=2)
    sessions = Sessions(1, pages.new_phone)
    app = api.create_app(key="test", sessions=sessions)
    async with app.router.lifespan_context(app):
        lease = await sessions.create(60)
        page = sessions.active[lease.id].env.page
        await page.evaluate("""() => {
            for (const id of ['source', 'target']) {
                const el = document.createElement('textarea');
                el.id = id;
                document.body.append(el);
            }
        }""")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://test/v1/sessions/{lease.id}/",
            headers={"Authorization": f"Bearer {lease.token}"},
        ) as client:
            for key, remaining in (("c", "hello"), ("x", "ho")):
                (await client.put("clipboard", json={"text": "old"})).raise_for_status()
                await page.evaluate("""() => {
                    const el = document.getElementById('source');
                    el.value = 'hello';
                    el.focus();
                    el.setSelectionRange(1, 4);
                }""")
                (await client.post("input", json={"type": "press", "keys": ["Control", key]})).raise_for_status()
                assert await page.input_value("#source") == remaining
                assert (await client.get("clipboard")).json()["text"] == "ell"
                await page.evaluate("() => { const el = document.getElementById('target'); el.value = ''; el.focus() }")
                (await client.post("input", json={"type": "press", "keys": ["Control", "v"]})).raise_for_status()
                assert await page.input_value("#target") == "ell"


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("MOBILEGYM_TEST_WEB_URL"), reason="requires a running simulator web server")
async def test_repeated_dial_replaces_the_number_and_preserves_country_codes():
    sessions = Sessions(1, lambda: page_pool.ServicePhone(
        url=os.environ["MOBILEGYM_TEST_WEB_URL"], headless=True, verbose=False, delay_after_action=0,
    ))
    app = api.create_app(key="test", sessions=sessions)
    async with app.router.lifespan_context(app):
        lease = await sessions.create(60)
        page = sessions.active[lease.id].env.page
        assert await page.evaluate("() => isSecureContext && !!navigator.serviceWorker")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://test/v1/sessions/{lease.id}/",
            headers={"Authorization": f"Bearer {lease.token}"},
        ) as client:
            display = page.locator("[data-dialpad-digits]")
            for number, expected in (("123", "123"), ("+86 139-1234-5678", "8613912345678"),
                                     ("%2B1(555)1234", "15551234"), ("4-5%206", "456")):
                response = await client.post("os", json={"type": "open_app", "url": f"tel:{number}"})
                assert response.json() == {"method": "dial"}
                assert await display.get_attribute("data-dialpad-digits") == expected
            for prefix in ("++", "9%2B"):
                response = await client.post("os", json={"type": "open_app", "url": f"tel:{prefix}123"})
                assert response.status_code == 422
                assert await display.get_attribute("data-dialpad-digits") == "456"

            result = await client.post("os", json={"type": "prepare_home"})
            index = result.json()["data"]["page"]
            current = page.locator('[data-launcher-page][data-page-active="true"]')
            assert await current.is_visible()
            assert int(await current.get_attribute("data-launcher-page")) == index
            assert int(await current.get_attribute("data-page-apps")) > 0
            assert int(await current.get_attribute("data-page-free")) > 0


def test_secure_context_exception_is_restricted_to_the_compose_origin():
    for url in ("http://mobilegym-web:41730", "http://mobilegym-web:4173.example.org", "http://other"):
        phone = page_pool.ServicePhone(url=url)
        assert phone.url == url
        assert not any("host-resolver-rules" in arg for arg in phone.get_launch_args(True)["args"])
