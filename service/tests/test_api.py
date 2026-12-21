"""HTTP contract tests. No network, browser or provider credentials required."""

import asyncio
import io
import struct
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from bench_env.env import ActionType, MobileGymEnv
from service.api import create_app
from service.sessions import Session, Sessions


def headers(token):
    return {"Authorization": f"Bearer {token}"}


async def allocate(client, ttl=60):
    response = await client.post("/v1/sessions", json={"ttl_sec": ttl}, headers=headers("service"))
    assert response.status_code == 201
    data = response.json()
    return f"/v1/sessions/{data['id']}", headers(data["token"])


@pytest_asyncio.fixture
async def api():
    pool = Sessions(2, AsyncMock)
    app = create_app(key="service", sessions=pool, deploy_key="deploy")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c, pool


@pytest.mark.asyncio
async def test_owner_and_action_isolation(api):
    c, pool = api
    assert (await c.post("/v1/sessions", json={})).status_code == 401
    assert (await c.post("/v1/sessions", json={}, headers=headers("wrong"))).status_code == 403
    a, ha = await allocate(c)
    b, hb = await allocate(c)
    one, two = [s.env for s in pool.active.values()]
    assert (await c.get(a, headers=hb)).status_code == 404
    assert (await c.delete(a, headers=headers("service"))).status_code == 404
    assert "token" not in (await c.get(a, headers=ha)).json()
    for body in ({"type": "CLICK", "point": [1001, 2]}, {"type": "ABORT"}, {"type": "HOME", "extra": 1}):
        assert (await c.post(a + "/actions", headers=ha, json=body)).status_code == 422
    one.step.assert_not_awaited()
    one.step.return_value = SimpleNamespace(observation=SimpleNamespace(screenshot_bytes=b"frame"))
    r = await c.post(a + "/actions", headers=ha, json={"type": "CLICK", "point": [12, 34]})
    assert r.content == b"frame" and r.headers["content-type"] == "image/jpeg"
    assert "mobilegym;dur=" in r.headers["server-timing"]
    action = one.step.await_args.args[0]
    assert action.action_type == ActionType.CLICK and action.data == {"point": [12, 34]}
    r = await c.post(a + "/actions?capture=false", headers=ha, json={"type": "CLICK", "point": [4, 2]})
    assert r.status_code == 204 and not r.content
    assert one.apply_action.await_args.args[0].data == {"point": [4, 2]}
    one.step.assert_awaited_once()
    two.step.assert_not_awaited()
    assert (await c.post(b + "/reset", headers=hb, json={"app_ids": ["clock"]})).status_code == 204
    two.reset.assert_awaited_with(app_ids=["clock"], reuse_clean_page=True)
    assert (await c.post(b + "/reset", headers=hb, json={"app_ids": ["clock"]})).status_code == 204
    two.reset.assert_awaited_with(app_ids=["clock"], reuse_clean_page=False)
    assert (await c.post(a + "/reset", headers=ha, json={})).status_code == 204
    one.reset.assert_awaited_with(app_ids=[], reuse_clean_page=False)
    assert one.reset.await_count == 2
    assert (await c.delete(a, headers=ha)).status_code == 204
    one.close.assert_awaited_once()
    assert (await c.get(a, headers=ha)).status_code == 404
    assert (await c.get(b, headers=hb)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [False, True])
async def test_opening_and_closing_count_against_capacity(api, monkeypatch, slow):
    c, pool = api
    pool.capacity = 1
    env = AsyncMock()
    pool.factory = lambda: env
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await resume.wait()

    env.start.side_effect = pause
    creating = asyncio.create_task(allocate(c))
    await asyncio.wait_for(entered.wait(), 2)
    full = await c.post("/v1/sessions", json={}, headers=headers("service"))
    assert full.status_code == 429 and full.headers["retry-after"] == "1"
    resume.set()
    path, h = await creating
    entered.clear()
    resume.clear()
    if slow:
        monkeypatch.setattr("service.sessions.CLOSE_WAIT_SEC", 0.02)
    env.close.side_effect = pause
    closing = asyncio.create_task(c.delete(path, headers=h))
    await asyncio.wait_for(entered.wait(), 2)
    if slow:
        assert (await asyncio.wait_for(closing, 1)).status_code == 202
        assert pool.closing
    assert (await c.get(path, headers=h)).status_code == 404
    assert (await c.post("/v1/sessions", json={}, headers=headers("service"))).status_code == 429
    resume.set()
    if not slow:
        assert (await closing).status_code == 204
    await asyncio.wait_for(asyncio.gather(*pool.closing), 1)
    await allocate(c)


@pytest.mark.asyncio
async def test_load_queue_has_its_own_deadline_and_preserves_unused_lease(api, monkeypatch):
    client, pool = api
    path, auth = await allocate(client)
    session = next(iter(pool.active.values()))
    pool.page_loads = asyncio.Semaphore(1)
    monkeypatch.setattr("service.sessions.LOAD_QUEUE_TIMEOUT_SEC", 0.04)
    async with pool.page_loads:
        rejected = await client.post("/v1/sessions", headers=headers("service"), json={})
        assert rejected.status_code == 503 and pool.available == 1
        rejected = await client.post(path + "/reset", headers=auth, json={})
        assert rejected.status_code == 503 and rejected.headers["retry-after"] == "1"
    assert session.unused and not session.busy and session.id in pool.active
    session.env.close.assert_not_awaited()
    session.env.reset.assert_awaited_once_with(app_ids=[])

    monkeypatch.setattr("service.sessions.LOAD_QUEUE_TIMEOUT_SEC", 2)
    monkeypatch.setattr("service.sessions.OPERATION_TIMEOUT_SEC", 0.05)
    async with pool.page_loads:
        creating = asyncio.create_task(allocate(client))
        resetting = asyncio.create_task(client.post(path + "/reset", headers=auth, json={}))
        async with asyncio.timeout(1):
            while not pool.opening or not session.busy:
                await asyncio.sleep(0.001)
        await asyncio.sleep(0.1)
        assert not resetting.done() and not creating.done()
    await creating
    assert (await resetting).status_code == 204
    session.env.reset.assert_awaited_with(app_ids=[], reuse_clean_page=True)


@pytest.mark.asyncio
async def test_expiration_and_busy_guard(api):
    c, pool = api
    path, h = await allocate(c)
    session = next(iter(pool.active.values()))
    first = session.deadline
    assert (await c.post(path + "/renew", headers=h, json={"ttl_sec": 120})).status_code == 200
    assert session.deadline > first
    async with pool.use(session.id, session.token):
        assert (await c.delete(path, headers=h)).status_code == 409
        session.deadline = 0
        assert (await c.post(path + "/renew", headers=h, json={})).status_code == 404
        session.env.close.assert_not_awaited()
    async with asyncio.timeout(3):
        while session.id in pool.active or pool.closing:
            await asyncio.sleep(0.01)
    session.env.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_start_releases_capacity(api):
    c, pool = api
    pool.capacity = 1
    env = AsyncMock()
    env.start.side_effect = TimeoutError()
    pool.factory = lambda: env
    response = await c.post("/v1/sessions", headers=headers("service"), json={})
    assert response.status_code == 504
    env.close.assert_awaited_once()
    pool.factory = AsyncMock
    await allocate(c)


@pytest.mark.asyncio
async def test_motion_accepts_whole_json_numbers_without_truncation(api):
    c, pool = api
    path, auth = await allocate(c)
    env = next(iter(pool.active.values())).env
    env.step.return_value = SimpleNamespace(observation=SimpleNamespace(screenshot_bytes=b"frame"))
    action = {"type": "SWIPE", "point1": [500, 750], "point2": [500, 250]}
    for duration in (True, "450", 450.5, 0, 10001):
        response = await c.post(path + "/actions", headers=auth, json={**action, "duration": duration})
        assert response.status_code == 422
    response = await c.post(path + "/actions", headers=auth, json={**action, "duration": 450.0})
    assert response.status_code == 200
    env.step.assert_awaited_once()
    assert env.step.await_args.args[0].data["duration"] == 450


@pytest.mark.asyncio
async def test_page_failure_still_stops_driver_and_failed_stop_holds_slot():
    env = MobileGymEnv(url="http://localhost")
    env._page, env._context, env._browser, env._pw = (AsyncMock() for _ in range(4))
    env._page.close.side_effect = RuntimeError("page closed")
    env._pw.stop.side_effect = RuntimeError("driver failed to stop")
    pool = Sessions(1, lambda: env)
    with pytest.raises(RuntimeError, match="driver failed"):
        await pool.close(Session(env))
    env._context.close.assert_awaited_once()
    env._browser.close.assert_awaited_once()
    env._pw.stop.assert_awaited_once()
    assert len(pool.closing) == 1
    await pool.shutdown()


@pytest.mark.asyncio
async def test_state_patch_validates_all_files_before_writing(api):
    c, pool = api
    path, auth = await allocate(c)
    env = next(iter(pool.active.values())).env
    file = {"path": "/sdcard/Documents/readme.txt", "content": "Hello"}
    for files in ([file, file], [file, {**file, "path": "/sdcard/../test"}]):
        result = await c.patch(path + "/state", json={"files": files}, headers=auth)
        assert result.status_code == 422
    env.page.evaluate.assert_not_awaited()
    result = await c.patch(path + "/state", json={"files": [file]}, headers=auth)
    assert result.status_code == 204
    assert env.page.evaluate.await_args.args[1]["files"] == [{**file, "mime_type": "text/plain"}]


@pytest.mark.asyncio
async def test_keyboard_paste_uses_only_the_owned_phone_clipboard(api):
    c, pool = api
    path, auth = await allocate(c)
    _, other = await allocate(c)
    page = next(iter(pool.active.values())).env.page
    page.evaluate.return_value = "café"
    assert (await c.get(path + "/clipboard", headers=other)).status_code == 404
    for keys in (["Control", "x", "v"], ["Control+v"]):
        r = await c.post(path + "/input", headers=auth, json={"type": "press", "keys": keys})
        assert r.status_code == 422
    for keys in (["v", "Control"], ["Control", "Shift", "V"]):
        page.keyboard.insert_text.reset_mock()
        r = await c.post(path + "/input", headers=auth, json={"type": "press", "keys": keys})
        assert r.status_code == 204
        page.keyboard.insert_text.assert_awaited_once_with("café")
    page.keyboard.press.assert_not_awaited()


@pytest.mark.asyncio
async def test_os_operations_validate_before_mutation_and_use_phone_token(api):
    c, pool = api
    a, auth = await allocate(c)
    _, other = await allocate(c)
    env = next(iter(pool.active.values())).env
    create = {"type": "calendar_create", "title": "Meeting", "start_ts": 10, "end_ts": 20}
    assert (await c.post(a + "/os", headers=other, json=create)).status_code == 404
    for invalid in (
        {**create, "end_ts": 9},
        {"type": "contacts_query", "limit": 0},
        {"type": "open_app", "url": "file:///etc/hosts"},
        {"type": "open_app", "app": "Clock", "url": "tel:123"},
        {"type": "open_app", "url": "tel:++15551234"},
        {"type": "open_app", "url": "tel:1%2B5551234"},
        {"type": "open_app", "url": "tel:+"},
        {"type": "open_app", "url": "tel:+*123#"},
        {"type": "open_app", "url": "tel:---"},
        {"type": "notification_send", "title": "Hi", "script": "unexpected"},
    ):
        assert (await c.post(a + "/os", headers=auth, json=invalid)).status_code == 422
    env.page.evaluate.assert_not_awaited()
    env.page.evaluate.side_effect = [[{"id": "existing"}], None]
    result = await c.post(a + "/os", headers=auth, json=create)
    event, previous = env.page.evaluate.await_args.args[1]
    assert previous == {"id": "existing"}
    assert event["id"] == result.json()["data"]["event_id"]
    assert event["startTs"] == 10 and event["endTs"] == 20


@pytest.mark.asyncio
async def test_slow_dial_pad_keeps_the_phone_lease(api):
    c, pool = api
    path, auth = await allocate(c)
    env = next(iter(pool.active.values())).env
    env.page.evaluate.side_effect = ["contacts", None]
    keys = Mock()
    keys.first.wait_for = AsyncMock(side_effect=PlaywrightTimeoutError("dial pad still loading"))
    env.page.locator = Mock(return_value=keys)
    response = await c.post(path + "/os", headers=auth, json={"type": "open_app", "url": "tel:123"})
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "module_unavailable"
    assert (await c.get(path, headers=auth)).status_code == 200
    env.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_contact_validation_and_sequence_conflicts(api):
    c, pool = api
    a, auth = await allocate(c)
    env = next(iter(pool.active.values())).env
    start = {"type": "drag_start", "point": [1, 2]}
    for invalid in (start, {**start, "activation": [1001, 2]}, {"type": "cancel", "point": [1, 2]}):
        assert (await c.post(a + "/input", headers=auth, json=invalid)).status_code == 422
    env.page.evaluate.assert_not_awaited()
    env.page.evaluate.side_effect = [False, True]
    assert (await c.post(a + "/input", headers=auth, json={"type": "move", "point": [1, 2]})).status_code == 409
    assert (await c.post(a + "/input", headers=auth, json={**start, "activation": [201, 2]})).status_code == 204


@pytest.mark.asyncio
async def test_capacity_tracks_owned_slots_without_disclosing_phone_identity(api):
    client, pool = api
    path, auth = await allocate(client)
    assert (await client.get("/v1/capacity", headers=auth)).status_code == 403
    response = await client.get("/v1/capacity", headers=headers("service"))
    assert response.json() == dict(capacity=2, available=1, active=1, opening=0, closing=0, failed_cleanup=0,
                                   draining=False)
    assert (await client.delete(path, headers=auth)).status_code == 204
    assert (await client.get("/v1/capacity", headers=headers("service"))).json()["available"] == 2


@pytest.mark.asyncio
async def test_lossless_screenshot_and_scroll_stay_in_the_requested_session(api):
    client, pool = api
    path, auth = await allocate(client)
    _, other = await allocate(client)
    page = next(iter(pool.active.values())).env.page
    page.screenshot.return_value = b"png"
    page.evaluate.return_value = 48.5
    assert (await client.get(path + "/scroll", headers=other)).status_code == 404
    assert (await client.get(path + "/scroll", headers=auth)).json()["scroll_top"] == 48.5
    result = await client.get(path + "/screenshot?format=png", headers=auth)
    assert result.headers["content-type"] == "image/png"
    page.screenshot.assert_awaited_once_with(type="png")
    page.screenshot.return_value = b"jpeg"
    result = await client.get(path + "/screenshot?quality=37", headers=auth)
    assert result.headers["content-type"] == "image/jpeg" and result.content == b"jpeg"
    page.screenshot.assert_awaited_with(type="jpeg", quality=37)
    for invalid in ("0", "101", "bad"):
        assert (await client.get(path + "/screenshot?quality=" + invalid, headers=auth)).status_code == 422
    assert (await client.get(path + "/screenshot?format=invalid", headers=auth)).status_code == 422


@pytest.mark.asyncio
async def test_slow_grid_processing_releases_the_phone_before_the_worker_finishes(api, monkeypatch):
    client, pool = api
    path, auth = await allocate(client)
    page = next(iter(pool.active.values())).env.page
    page.screenshot.return_value = b"frame"
    started, resume = threading.Event(), threading.Event()

    def blocked_grid(frame):
        started.set()
        resume.wait(5)
        return b"late"

    monkeypatch.setattr("service.api.stability_grid", blocked_grid)
    try:
        async with asyncio.timeout(2):
            result = await client.get(path + "/stability-grid?timeout_ms=100", headers=auth)
            assert started.is_set() and result.status_code == 204
            assert (await client.get(path + "/screenshot", headers=auth)).content == b"frame"
    finally:
        resume.set()


@pytest.mark.asyncio
async def test_stability_grid_samples_fresh_css_frames_and_preserves_the_lease_on_timeout(api):
    client, pool = api
    path, auth = await allocate(client)
    _, other = await allocate(client)
    page = next(iter(pool.active.values())).env.page
    endpoint = path + "/stability-grid"
    for budget in (0, 30001):
        assert (await client.get(endpoint, params={"timeout_ms": budget}, headers=auth)).status_code == 422
    endpoint += "?timeout_ms=1500"
    assert (await client.get(endpoint, headers=other)).status_code == 404
    page.screenshot.assert_not_awaited()
    page.screenshot.side_effect = PlaywrightTimeoutError("poll expired")
    assert (await client.get(endpoint, headers=auth)).status_code == 204

    page.screenshot.side_effect = None
    for value in (0, 200):
        image = Image.new("L", (360, 800), 10)
        image.paste(255, (0, 0, 360, 64))  # status bar
        image.paste(value, (0, 64, 9, 73))
        image.paste(70, (351, 790, 360, 800))
        image.putpixel((1, 65), 255)  # between samples
        frame = io.BytesIO()
        image.save(frame, format="PNG")
        page.screenshot.return_value = frame.getvalue()
        result = await client.get(endpoint, headers=auth)
        page.screenshot.assert_awaited_with(type="png", scale="css", timeout=1500)
        assert result.status_code == 200 and result.headers["content-type"] == "application/octet-stream"
        cells = list(struct.iter_unpack("<II", result.content))
        assert len(cells) == 40 * 80
        assert cells[0] == (value * 25, 25)
        assert cells[-1] == (70 * 25, 25)
        assert all(total == 10 * count and count > 0 for total, count in cells[1:-1])


@pytest.mark.asyncio
async def test_health_reports_the_deployed_commit(api, monkeypatch):
    client, _ = api
    monkeypatch.setenv("MOBILEGYM_COMMIT", "0123abc")
    assert (await client.get("/health")).json() == {
        "status": "ok", "api_version": 1, "commit": "0123abc", "draining": False, "jpeg_quality": True,
        "stability_grid_v1": True,
    }
    monkeypatch.delenv("MOBILEGYM_COMMIT")
    assert (await client.get("/health")).json()["commit"] == "unknown"


@pytest.mark.asyncio
async def test_drain_refuses_new_phones_but_keeps_existing_leases(api):
    client, pool = api
    path, auth = await allocate(client)
    assert (await client.post("/v1/drain", headers=auth)).status_code == 403
    assert (await client.post("/v1/drain", headers=headers("service"))).status_code == 403
    drained = await client.post("/v1/drain", headers=headers("deploy"))
    assert drained.status_code == 200
    assert drained.json()["draining"] is True and drained.json()["active"] == 1
    assert (await client.get("/health")).json()["draining"] is True

    refused = await client.post("/v1/sessions", json={}, headers=headers("service"))
    assert refused.status_code == 503
    assert refused.headers["Retry-After"] == "30"
    assert (await client.post(path + "/renew", json={"ttl_sec": 60}, headers=auth)).status_code == 200
    assert (await client.delete(path, headers=auth)).status_code == 204
    capacity = (await client.get("/v1/capacity", headers=headers("service"))).json()
    assert capacity["active"] == 0 and capacity["available"] == 0
    assert (await client.delete("/v1/drain", headers=headers("service"))).status_code == 403
    resumed = await client.delete("/v1/drain", headers=headers("deploy"))
    assert resumed.json()["available"] == pool.capacity
    await allocate(client)


@pytest.mark.asyncio
async def test_drain_heartbeat_cannot_extend_leases_forever(api):
    c, pool = api
    path, auth = await allocate(c)
    phone = next(iter(pool.active.values()))
    await c.post("/v1/drain", headers=headers("deploy"))
    first = await c.post(path + "/renew", headers=auth, json={"ttl_sec": 600})
    deadline = phone.deadline
    await asyncio.sleep(0.01)
    await c.post("/v1/drain", headers=headers("deploy"))
    again = await c.post(path + "/renew", headers=auth, json={"ttl_sec": 600})
    assert first.status_code == again.status_code == 200
    assert phone.deadline == deadline
    await c.delete("/v1/drain", headers=headers("deploy"))
    await c.post(path + "/renew", headers=auth, json={"ttl_sec": 600})
    assert phone.deadline > deadline


@pytest.mark.asyncio
async def test_timed_out_operation_invalidates_page_before_followup(api, monkeypatch):
    c, pool = api
    path, auth = await allocate(c)
    phone = next(iter(pool.active.values()))
    monkeypatch.setattr("service.sessions.OPERATION_TIMEOUT_SEC", 0.02)

    async def stall(*_):
        await asyncio.Event().wait()

    phone.env.step.side_effect = stall
    response = await c.post(path + "/actions", headers=auth, json={"type": "HOME"})
    assert response.status_code == 504
    assert not phone.busy
    assert (await c.get(path + "/state", headers=auth)).status_code == 404
    phone.env.close.assert_awaited_once()
    assert pool.available == pool.capacity


@pytest.mark.asyncio
async def test_interrupted_deploy_eventually_allows_new_leases(api):
    client, pool = api
    await client.post("/v1/drain", headers=headers("deploy"))
    pool.drain_until -= 61
    await allocate(client)
