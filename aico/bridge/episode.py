from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aico.protocol.setup_token_registry import SetupTokenRegistry

from .aico_app import AicoAppSession
from .input import SimulatorInput

BENCHMARK_TASK_ID_HEADER = "benchmark-task-id"
EPISODE_RESET_TIMEOUT_SEC = 45
EPISODE_RESTART_TIMEOUT_SEC = 30


class BridgeEpisodeError(RuntimeError):
    pass


class StaleEpisodeError(BridgeEpisodeError):
    pass


class MissingBenchmarkTaskIDError(ValueError):
    pass


class NoBridgeEnvAvailableError(BridgeEpisodeError):
    pass


def benchmark_task_id_from_headers(headers: Any) -> str:
    if headers is None:
        return ""
    for name in (BENCHMARK_TASK_ID_HEADER, "x-benchmark-task-id"):
        try:
            value = headers.get(name)
        except AttributeError:
            value = None
        if value:
            return str(value).strip()
    return ""


@dataclass(frozen=True, eq=False)
class Episode:
    """One successful start or reset, even if a caller reuses an episode ID."""

    id: str


@dataclass(eq=False)
class TaskRoute:
    task_id: str
    state: "BridgeEpisodeState"
    setup_tokens: SetupTokenRegistry = field(default_factory=SetupTokenRegistry)
    released: bool = False
    initialized: bool = False

    def check(self) -> None:
        if self.released:
            raise StaleEpisodeError("task route was released")


class BridgeTaskRouter:
    """Maps benchmark task ids to bridge states.

    In multi-env mode every request must carry ``benchmark-task-id``. The
    router uses that explicit id on each request; it does not infer the task id
    from a prior reset or episode call.
    """

    def __init__(self, states: list["BridgeEpisodeState"]):
        if not states:
            raise ValueError("at least one bridge state is required")
        self.states = list(states)
        self.default_state = self.states[0]
        self._lock = threading.Lock()
        self._routes: dict[str, TaskRoute] = {}
        self._next_index = 0
        self._pristine = True

    @classmethod
    def from_state(cls, state: "BridgeEpisodeState | BridgeTaskRouter") -> "BridgeTaskRouter":
        if isinstance(state, BridgeTaskRouter):
            return state
        return cls([state])

    def _task_id(self, task_id: str | None) -> str:
        task_id = str(task_id or "").strip()
        if not task_id and len(self.states) > 1:
            raise MissingBenchmarkTaskIDError(f"{BENCHMARK_TASK_ID_HEADER} header is required")
        return task_id

    def reserve(self, task_id: str) -> TaskRoute:
        task_id = self._task_id(task_id)
        with self._lock:
            if task_id not in self._routes:
                self._routes[task_id] = TaskRoute(task_id, self._choose_state_locked())
                self._pristine = False
            return self._routes[task_id]

    def existing_route(self, task_id: str) -> TaskRoute | None:
        with self._lock:
            return self._routes.get(self._task_id(task_id))

    def lookup(self, task_id: str) -> tuple["BridgeEpisodeState", Episode]:
        """Snapshot the episode while its assignment is still protected."""
        state, episode = self.screen_target(task_id)
        if episode is None:
            raise StaleEpisodeError("no active episode")
        return state, episode

    def screen_target(self, task_id: str) -> tuple["BridgeEpisodeState", Episode | None]:
        """Only a pristine standalone simulator can be previewed before setup."""
        task_id = self._task_id(task_id)
        with self._lock:
            route = self._routes.get(task_id)
            if not task_id and self._pristine:
                return self.default_state, self.default_state.active_episode
            if route is None:
                raise StaleEpisodeError("no route for task")
            episode = route.state.active_episode
            if episode is None:
                raise StaleEpisodeError("no active episode")
            return route.state, episode

    async def release(self, route: TaskRoute) -> bool:
        # Detach before dropping the environment lock. Queued setup/start
        # requests for this reservation must fail even if its ID is reused.
        async def cleanup(env: Any) -> bool:
            route.check()
            await route.state.clear_episode()
            with self._lock:
                route.released = True
                del self._routes[route.task_id]
            return True

        return await route.state.run_env(cleanup)

    def task_map(self) -> dict[str, int]:
        with self._lock:
            return {
                task_id: self.states.index(route.state)
                for task_id, route in self._routes.items() if task_id
            }

    def _choose_state_locked(self) -> "BridgeEpisodeState":
        occupied = {route.state for route in self._routes.values()}
        for offset in range(len(self.states)):
            index = (self._next_index + offset) % len(self.states)
            state = self.states[index]
            if state not in occupied:
                self._next_index = (index + 1) % len(self.states)
                return state
        raise NoBridgeEnvAvailableError("no MobileGym bridge environment is available for a new benchmark task")


class BridgeEpisodeState:
    def __init__(self, env: Any, owner_loop: asyncio.AbstractEventLoop | None = None):
        self.env = env
        self.input = SimulatorInput(env)
        self.owner_loop = owner_loop or asyncio.get_event_loop()
        self.active_episode: Episode | None = None
        self.action_log: list[dict[str, Any]] = []
        # Set by /api/setup for tasks that configure the simulated Aico App.
        self.aico_app: AicoAppSession | None = None
        self._action_counter = 0
        self._env_lock = asyncio.Lock()
        self._pending_sync_reset: asyncio.Task[Any] | None = None
        self._restart_task: asyncio.Task[bool] | None = None

    @property
    def active_episode_id(self) -> str | None:
        episode = self.active_episode
        return episode.id if episode else None

    async def clear_episode(self) -> None:
        """Called under the environment lock. Keep ownership if cleanup fails."""
        if self.input.contact_active:
            await self.input.release()
        self.active_episode = None
        self.aico_app = None

    def _publish(self, episode_id: str, app: AicoAppSession | None = None) -> None:
        self.action_log = []
        self._action_counter = 0
        self.aico_app = app
        self.active_episode = Episode(episode_id)

    async def start_episode(self, episode_id: str, *, route: TaskRoute | None = None) -> dict[str, str]:
        episode_id = str(episode_id or "").strip()
        if not episode_id:
            raise ValueError("episode_id is required")
        async with self._env_lock:
            if route:
                route.check()
            await self._await_pending_restart()
            await self.clear_episode()
            if route is not None and (not route.initialized or not await self.input.can_resume()):
                route.initialized = False
                await self._reset_locked([])
                route.initialized = True
            self._publish(episode_id)
        return {"episode_id": episode_id}

    async def reset_episode(
        self,
        episode_id: str,
        app_ids: list[str] | None = None,
        *,
        route: TaskRoute | None = None,
        configure: Callable[[Any], Awaitable[AicoAppSession | None]] | None = None,
    ) -> dict[str, Any]:
        episode_id = str(episode_id or "").strip()
        if not episode_id:
            raise ValueError("episode_id is required")
        async with self._env_lock:
            if route:
                route.check()
            await self._await_pending_restart()
            await self.clear_episode()
            if route is not None:
                route.initialized = False
            await self._reset_locked(app_ids)
            app = await configure(self.env) if configure else None
            self._publish(episode_id, app)
            if route is not None:
                route.initialized = True
        return {"episode_id": episode_id, "reset": True}

    async def _reset_locked(self, app_ids: list[str] | None) -> None:
        for attempt in range(2):
            reset = getattr(self.env, "reset", None)
            if reset is None:
                raise BridgeEpisodeError("environment does not support reset")
            try:
                await self._run_reset(reset, app_ids=app_ids)
                self.input = SimulatorInput(self.env)
                return
            except (asyncio.TimeoutError, TimeoutError) as exc:
                restarted = await self._restart_env_after_timeout(exc)
                if attempt == 0 and restarted:
                    continue
                raise TimeoutError(
                    f"environment reset timed out after {EPISODE_RESET_TIMEOUT_SEC}s: {exc}"
                ) from exc

    async def _run_reset(
        self,
        reset: Callable[..., Any | Awaitable[Any]],
        *,
        app_ids: list[str] | None,
    ) -> None:
        async def invoke_async() -> None:
            result = reset() if app_ids is None else reset(app_ids=app_ids)
            if inspect.isawaitable(result):
                await result

        async def invoke_sync() -> None:
            if app_ids is None:
                reset_task = asyncio.create_task(asyncio.to_thread(reset))
            else:
                reset_task = asyncio.create_task(asyncio.to_thread(reset, app_ids=app_ids))
            self._pending_sync_reset = reset_task
            try:
                result = await asyncio.shield(reset_task)
            finally:
                if reset_task.done() and self._pending_sync_reset is reset_task:
                    self._pending_sync_reset = None
            if inspect.isawaitable(result):
                await result

        invoke = invoke_async if inspect.iscoroutinefunction(reset) else invoke_sync
        await asyncio.wait_for(invoke(), timeout=EPISODE_RESET_TIMEOUT_SEC)

    async def _restart_env_after_timeout(self, reset_error: BaseException) -> bool:
        if self._restart_task is None:
            self._restart_task = asyncio.create_task(self._restart_env_when_idle())
        restart_task = self._restart_task
        try:
            result = await asyncio.wait_for(
                asyncio.shield(restart_task),
                timeout=EPISODE_RESTART_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError as exc:
            if restart_task.done():
                try:
                    result = restart_task.result()
                except Exception as restart_exc:
                    self._restart_task = None
                    raise TimeoutError(
                        "environment restart failed while recovering from reset timeout: "
                        f"{type(restart_exc).__name__}: {restart_exc}; reset error: {reset_error}"
                    ) from restart_exc
                self._restart_task = None
                return result
            raise TimeoutError(
                f"environment restart timed out after {EPISODE_RESTART_TIMEOUT_SEC}s "
                f"while recovering from reset timeout: {reset_error}"
            ) from exc
        except Exception as exc:
            if restart_task.done():
                self._restart_task = None
            raise TimeoutError(
                f"environment restart failed while recovering from reset timeout: "
                f"{type(exc).__name__}: {exc}; reset error: {reset_error}"
            ) from exc
        self._restart_task = None
        return result

    async def _restart_env_when_idle(self) -> bool:
        await self._await_pending_sync_reset()
        return await self._restart_env_if_supported()

    async def _await_pending_sync_reset(self) -> None:
        reset_task = self._pending_sync_reset
        if reset_task is None:
            return
        try:
            await asyncio.gather(asyncio.shield(reset_task), return_exceptions=True)
        finally:
            if reset_task.done() and self._pending_sync_reset is reset_task:
                self._pending_sync_reset = None

    async def _await_pending_restart(self) -> None:
        if self._restart_task is None:
            await self._await_pending_sync_reset()
            return
        await self._restart_env_after_timeout(
            TimeoutError("previous environment restart is still in progress")
        )

    async def _restart_env_if_supported(self) -> bool:
        restart = getattr(self.env, "restart", None)
        if restart is not None:
            started_env = await self._invoke_env_callable(restart)
            if started_env is not None:
                self.env = started_env
            self.input = SimulatorInput(self.env)
            return True

        close = getattr(self.env, "close", None)
        start = getattr(self.env, "start", None)
        if close is None or start is None:
            return False
        await self._invoke_env_callable(close)
        started_env = await self._invoke_env_callable(start)
        if started_env is not None:
            self.env = started_env
        self.input = SimulatorInput(self.env)
        return True

    async def _invoke_env_callable(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if inspect.iscoroutinefunction(fn):
            result = fn(*args, **kwargs)
        else:
            result = await asyncio.to_thread(fn, *args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    async def end_episode(self, episode_id: str | Episode) -> dict[str, Any]:
        async with self._env_lock:
            episode_id = self.require_active(episode_id)
            await self.clear_episode()
            logs = list(self.action_log)
        return {"episode_id": episode_id, "action_log": logs}

    def require_active(self, episode_id: str | Episode | None) -> str:
        active = self.active_episode
        if active is None or episode_id not in (active, active.id):
            raise StaleEpisodeError("stale episode_id")
        return active.id

    async def run_env(
        self, fn: Callable[[Any], Any | Awaitable[Any]], *, episode: Episode | None = None,
    ) -> Any:
        running_loop = asyncio.get_running_loop()
        if running_loop is not self.owner_loop:
            raise RuntimeError("env work must run on the MobileGym owner loop")
        async with self._env_lock:
            await self._await_pending_restart()
            if episode is not None:
                self.require_active(episode)
            result = fn(self.env)
            if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
                return await result
            return result

    def log_action(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        mobilegym_action: dict[str, Any],
        duration_ms: int,
        error: str | None,
        episode_id: str | Episode | None = None,
        screenshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        active_episode_id = self.require_active(episode_id or self.active_episode_id)
        self._action_counter += 1
        entry = {
            "episode_id": active_episode_id,
            "action_id": f"{active_episode_id}:{self._action_counter:04d}",
            "tool_name": tool_name,
            "tool_input": dict(tool_input),
            "mobilegym_action": dict(mobilegym_action),
            "screenshot": screenshot,
            "duration_ms": int(duration_ms),
            "error": error,
        }
        self.action_log.append(entry)
        return entry
