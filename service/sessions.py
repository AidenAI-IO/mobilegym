"""Bounded in-memory leases. All access runs on one asyncio event loop."""

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4

from fastapi import HTTPException
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from bench_env.env import MobileGymEnv
from .models import MAX_LEASE_SEC, CreatedSession, SessionInfo

log = logging.getLogger(__name__)
CLOSE_WAIT_SEC = 15
LOAD_QUEUE_TIMEOUT_SEC = 90
OPERATION_TIMEOUT_SEC = 75


@dataclass
class Session:
    env: MobileGymEnv
    id: str = field(default_factory=lambda: uuid4().hex)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    deadline: float = 0
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    busy: bool = False
    unused: bool = True

    def renew(self, ttl: int, *, limit: float | None = None) -> SessionInfo:
        now = time.monotonic()
        self.deadline = now + ttl
        if limit is not None:
            self.deadline = min(self.deadline, limit)
        self.expires_at = datetime.now(timezone.utc) + timedelta(seconds=self.deadline - now)
        return self.info()

    def info(self) -> SessionInfo:
        return SessionInfo(id=self.id, expires_at=self.expires_at)


class Sessions:
    def __init__(self, capacity: int, factory: Callable[[], MobileGymEnv], *, parallel_loads: int = 2):
        if parallel_loads < 1:
            raise ValueError("MOBILEGYM_PARALLEL_LOADS must be positive")
        # Bound concurrent page navigation and hydration across suites. Ordinary
        # actions on other phones do not wait for these permits.
        self.page_loads = asyncio.Semaphore(parallel_loads)
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self.factory = factory
        self.active: dict[str, Session] = {}
        self.opening = 0
        self.closing: set[asyncio.Task] = set()
        # Set before a deployment replaces this process. Existing leases continue.
        self.drain_until = 0.0
        self._renew_until = 0.0

    @property
    def draining(self) -> bool:
        return time.monotonic() < self.drain_until

    def drain(self):
        now = time.monotonic()
        if now >= self.drain_until:
            # Refreshing the drain heartbeat must never extend existing leases.
            self._renew_until = now + MAX_LEASE_SEC
        self.drain_until = now + 60

    def renew(self, session: Session, ttl: int) -> SessionInfo:
        return session.renew(ttl, limit=self._renew_until if self.draining else None)

    @property
    def available(self) -> int:
        if self.draining:
            return 0
        return max(0, self.capacity - len(self.active) - self.opening - len(self.closing))

    @asynccontextmanager
    async def _load_slot(self):
        try:
            async with asyncio.timeout(LOAD_QUEUE_TIMEOUT_SEC):
                await self.page_loads.acquire()
        except TimeoutError as exc:
            raise HTTPException(503, "Page load queue is full", headers={"Retry-After": "1"}) from exc
        try:
            yield
        finally:
            self.page_loads.release()

    async def create(self, ttl: int) -> CreatedSession:
        if self.draining:
            raise HTTPException(503, "Service is draining for a restart", headers={"Retry-After": "30"})
        # Reserve before the first await, including while Chromium is starting.
        if not self.available:
            raise HTTPException(429, "No available phones", headers={"Retry-After": "1"})
        self.opening += 1
        try:
            async with self._load_slot():
                if self.draining:
                    raise HTTPException(503, "Service is draining for a restart", headers={"Retry-After": "30"})
                session = Session(self.factory())
                try:
                    async with asyncio.timeout(OPERATION_TIMEOUT_SEC):
                        await session.env.start()
                        await session.env.reset(app_ids=[])
                    info = self.renew(session, ttl)
                    self.active[session.id] = session
                    return CreatedSession(**info.model_dump(), token=session.token)
                except BaseException:
                    await self.close(session)
                    raise
        finally:
            self.opening -= 1

    @asynccontextmanager
    async def use(self, session_id: str, token: str, *, loading: bool = False):
        session = self.active.get(session_id)
        if (session is None or not secrets.compare_digest(session.token, token)
                or session.deadline <= time.monotonic()):
            raise HTTPException(404, "Session unavailable")
        if session.busy:
            raise HTTPException(409, "Phone is busy")
        session.busy = True
        try:
            # While queued, keep the lease exclusive. Cancellation here cannot
            # leave any browser operation in flight, so preserve the phone.
            async with self._load_slot() if loading else nullcontext():
                try:
                    async with asyncio.timeout(OPERATION_TIMEOUT_SEC):
                        yield session
                except (TimeoutError, PlaywrightTimeoutError, asyncio.CancelledError):
                    # Cancelling evaluate() cannot stop JavaScript already running.
                    if session.id in self.active:
                        self._start_close(session)
                    raise
                finally:
                    # Even a failed operation may have mutated the browser.
                    session.unused = False
        finally:
            session.busy = False

    def _start_close(self, session: Session) -> asyncio.Task:
        # Remove the route first. Cancellation of a request must not cancel cleanup.
        self.active.pop(session.id, None)
        task = asyncio.create_task(session.env.close())
        self.closing.add(task)
        task.add_done_callback(self._closed)
        return task

    async def close(self, session: Session) -> bool:
        task = self._start_close(session)
        # Bound only the HTTP wait. A slow browser still occupies its slot.
        done, _ = await asyncio.wait({task}, timeout=CLOSE_WAIT_SEC)
        if not done:
            log.warning("Phone cleanup is still running")
            return False
        task.result()
        return True

    def _closed(self, task: asyncio.Task):
        if task.cancelled() or task.exception() is not None:
            log.error("Phone cleanup failed. Keeping the slot reserved until shutdown.")
            return
        self.closing.discard(task)

    async def reap(self):
        while True:
            await asyncio.sleep(1)
            for session in list(self.active.values()):
                if (not session.busy and session.deadline <= time.monotonic()
                        and session.id in self.active):
                    try:
                        await self.close(session)
                    except Exception:
                        log.exception("Expired phone cleanup failed")

    async def shutdown(self):
        await asyncio.gather(*(self.close(s) for s in list(self.active.values())), return_exceptions=True)
        if self.closing:
            _, pending = await asyncio.wait(self.closing, timeout=CLOSE_WAIT_SEC)
            if pending:
                log.error("%d phone cleanups still pending at shutdown", len(pending))
