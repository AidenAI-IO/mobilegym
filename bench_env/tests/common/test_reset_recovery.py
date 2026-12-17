"""MobileGymEnv.reset recovers from a crashed page by rebuilding it."""

from __future__ import annotations

import asyncio

import pytest

from bench_env.env.mobile_gym import MobileGymEnv


class _CrashingEnv(MobileGymEnv):
    """MobileGymEnv whose browser steps are replaced by scripted outcomes."""

    def __init__(self, reset_sim_errors: list[Exception | None]) -> None:
        super().__init__(url="http://localhost", verbose=False)
        self._page = object()  # type: ignore[assignment]
        self.reset_sim_errors = list(reset_sim_errors)
        self.reset_sim_calls = 0
        self.ready_calls: list[list[str] | None] = []
        self.restart_calls = 0

    async def _reset_sim(self, *, timeout_ms=None) -> None:  # type: ignore[override]
        self.reset_sim_calls += 1
        error = self.reset_sim_errors.pop(0) if self.reset_sim_errors else None
        if error is not None:
            raise error

    async def _wait_ready(self, *, timeout_ms=None, app_ids=None) -> None:  # type: ignore[override]
        self.ready_calls.append(app_ids)

    async def restart(self) -> "MobileGymEnv":  # type: ignore[override]
        self.restart_calls += 1
        self._fresh = True
        return self


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "Page.evaluate: Page crashed",
        "Page.goto: Target crashed",
        "TargetClosedError: Page.goto: Target page, context or browser has been closed",
    ],
)
async def test_reset_rebuilds_the_page_after_a_crash(message: str) -> None:
    env = _CrashingEnv([RuntimeError(message)])

    await env.reset(app_ids=["settings"], timeout_ms=1000)

    assert env.restart_calls == 1
    # The crashed page is not retried with goto; the rebuilt page only waits for readiness.
    assert env.reset_sim_calls == 1
    assert env.ready_calls == [["settings"]]


@pytest.mark.asyncio
async def test_reset_restarts_at_most_once_per_call() -> None:
    env = _CrashingEnv([])

    async def always_crash(*, timeout_ms=None, app_ids=None) -> None:
        raise RuntimeError("Page.evaluate: Page crashed")

    env._wait_ready = always_crash  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Page crashed"):
        await env.reset(app_ids=[], timeout_ms=1000)

    assert env.restart_calls == 1


@pytest.mark.asyncio
async def test_reset_does_not_restart_after_a_navigation_timeout() -> None:
    env = _CrashingEnv([TimeoutError("Page.goto: Timeout 40000ms exceeded")])

    with pytest.raises(TimeoutError, match="Timeout 40000ms exceeded"):
        await env.reset(app_ids=[], timeout_ms=1000)

    assert env.restart_calls == 0


@pytest.mark.asyncio
async def test_reset_retries_after_context_creation_is_cancelled(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    browser = AsyncMock()
    browser.is_connected = Mock(return_value=True)
    env = MobileGymEnv(url="http://localhost", verbose=False, browser=browser)
    env._browser = browser
    env._page = AsyncMock()
    env._page.evaluate.side_effect = RuntimeError("Page.evaluate: Page crashed")
    context = AsyncMock()
    cancelled = asyncio.Event()

    async def new_context(**kwargs):
        if not cancelled.is_set():
            try:
                await asyncio.sleep(1)
                raise AssertionError("restart did not respect the reset budget")
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return context

    browser.new_context.side_effect = new_context
    monkeypatch.setattr(env, "_attach_page_listeners", Mock())
    monkeypatch.setattr(env, "_wait_ready", AsyncMock())
    with pytest.raises(TimeoutError, match="restart"):
        await env.reset(timeout_ms=50)
    assert cancelled.is_set()

    await env.reset(app_ids=["clock"], timeout_ms=1000)
    assert env.page is context.new_page.return_value
    assert browser.new_context.await_count == 2
    await env.reset(app_ids=[])
    assert browser.new_context.await_count == 2
    await env.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("pooled", [False, True])
async def test_reset_reuses_only_connected_browsers(monkeypatch, connected, pooled):
    from unittest.mock import AsyncMock, Mock

    from bench_env.env import mobile_gym

    browser = AsyncMock()
    env = MobileGymEnv(url="http://localhost", verbose=False, browser=browser if pooled else None)
    browser.is_connected = Mock(return_value=connected)
    env._browser = browser
    env._page = AsyncMock()
    env._page.goto.side_effect = RuntimeError("Target page, context or browser has been closed")
    driver = AsyncMock()
    if not pooled:
        env._pw = driver
    launcher = AsyncMock()
    monkeypatch.setattr(mobile_gym, "async_playwright", lambda: launcher)
    monkeypatch.setattr(env, "setup_context_routes", AsyncMock())
    monkeypatch.setattr(env, "_attach_page_listeners", Mock())
    ready = AsyncMock()
    monkeypatch.setattr(env, "_wait_ready", ready)

    await env.reset(app_ids=[])

    if connected:
        launcher.start.assert_not_awaited()
        driver.stop.assert_not_awaited()
    else:
        if not pooled:
            driver.stop.assert_awaited_once()
        browser.new_context.assert_not_awaited()
        browser = launcher.start.return_value.chromium.launch.return_value
    browser.new_context.assert_awaited_once()
    env.page.goto.assert_awaited_once()
    ready.assert_awaited_once()
    await env.close()
    if connected and pooled:
        browser.close.assert_not_awaited()
    else:
        browser.close.assert_awaited_once()
