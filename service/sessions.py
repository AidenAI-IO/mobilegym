"""Bounded in-memory leases. All access runs on one asyncio event loop."""

import asyncio
import logging
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4

from fastapi import HTTPException

from bench_env.env import MobileGymEnv
from .models import CreatedSession, SessionInfo

log = logging.getLogger(__name__)


@dataclass
class Session:
    env: MobileGymEnv
    id: str = field(default_factory=lambda: uuid4().hex)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    deadline: float = 0
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    busy: bool = False

    def renew(self, ttl: int) -> SessionInfo:
        self.deadline = time.monotonic() + ttl
        self.expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        return self.info()

    def info(self) -> SessionInfo:
        return SessionInfo(id=self.id, expires_at=self.expires_at)


class Sessions:
    def __init__(self, capacity: int, factory: Callable[[], MobileGymEnv]):
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self.factory = factory
        self.active: dict[str, Session] = {}
        self.opening = 0
        self.closing: set[asyncio.Task] = set()

    async def create(self, ttl: int) -> CreatedSession:
        # Reserve before the first await, including while Chromium is starting.
        if len(self.active) + self.opening + len(self.closing) >= self.capacity:
            raise HTTPException(429, "No available phones", headers={"Retry-After": "1"})
        session = Session(self.factory())
        self.opening += 1
        try:
            async with asyncio.timeout(75):
                await session.env.start()
                await session.env.reset(app_ids=[])
            info = session.renew(ttl)
            self.active[session.id] = session
            return CreatedSession(**info.model_dump(), token=session.token)
        except BaseException:
            await self.close(session)
            raise
        finally:
            self.opening -= 1

    @asynccontextmanager
    async def use(self, session_id: str, token: str):
        session = self.active.get(session_id)
        if (session is None or not secrets.compare_digest(session.token, token)
                or session.deadline <= time.monotonic()):
            raise HTTPException(404, "Session unavailable")
        if session.busy:
            raise HTTPException(409, "Phone is busy")
        session.busy = True
        try:
            async with asyncio.timeout(75):
                yield session
        finally:
            session.busy = False

    async def close(self, session: Session):
        # Remove the route first. Cancellation of a request must not cancel cleanup.
        self.active.pop(session.id, None)
        task = asyncio.create_task(self._cleanup(session))
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)
        await asyncio.shield(task)

    async def _cleanup(self, session: Session):
        try:
            async with asyncio.timeout(15):
                await session.env.close()
        except Exception:
            log.exception("Phone cleanup failed")

    async def reap(self):
        while True:
            await asyncio.sleep(1)
            for session in list(self.active.values()):
                if (not session.busy and session.deadline <= time.monotonic()
                        and session.id in self.active):
                    await self.close(session)

    async def shutdown(self):
        await asyncio.gather(*(self.close(s) for s in list(self.active.values())), *self.closing)
