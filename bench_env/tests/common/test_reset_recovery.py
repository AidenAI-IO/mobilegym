"""MobileGymEnv.reset recovers from a crashed page by rebuilding it."""

from __future__ import annotations

import pytest

from bench_env.env.mobile_gym import MobileGymEnv


class _CrashingEnv(MobileGymEnv):
    """MobileGymEnv whose browser steps are replaced by scripted outcomes."""

    def __init__(self, reset_sim_errors: list[Exception | None]) -> None:
        super().__init__(url="http://localhost", verbose=False)
        self._page = object()  # type: ignore[assignment]
        self.reset_sim_errors = list(reset_sim_errors)
        self.reset_sim_calls = 0
        self.goto_calls = 0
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
