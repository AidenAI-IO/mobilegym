"""Virtual phone endpoints. Run one worker per instance."""

import asyncio
import hashlib
import json
import math
import os
import secrets
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from bench_env.env import MobileGymEnv
from .models import (
    CancelContact, Clipboard, Contact, CreatedSession, KeyboardText, KeyPress, Lease, OpenApp, PhoneAction,
    PhoneInput, Reset, SessionInfo, StartContact, StatePatch, to_action,
)
from .operations import Operation, operate
from .page_pool import PagePool, ServicePhone
from .sessions import Session, Sessions
from .stability import stability_grid


def bearer(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]):
    if auth is None or not auth.credentials.isascii():
        raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
    return auth.credentials


def scroll_lab_digest() -> str:
    """Hash the ordered text used by clients to generate Scroll Lab tasks."""
    source = Path(__file__).resolve().parents[1] / "apps/ScrollLab/data/defaults.json"
    rows = json.loads(source.read_text(encoding="utf-8"))["items"]
    texts = [{"title": row["title"]["zh"], "preview": row["preview"]["zh"]} for row in rows]
    return hashlib.sha256(json.dumps(texts, sort_keys=True).encode()).hexdigest()


def create_app(*, key: str, sessions: Sessions, deploy_key: str = "", scroll_lab_sha256: str = "") -> FastAPI:
    if not key or not key.isascii() or any(c.isspace() for c in key):
        raise ValueError("Set MOBILEGYM_API_KEY to a nonempty ASCII token without spaces")

    if deploy_key and (not deploy_key.isascii() or any(c.isspace() for c in deploy_key) or deploy_key == key):
        raise ValueError("Set MOBILEGYM_DEPLOY_KEY to a separate ASCII token without spaces")

    @asynccontextmanager
    async def lifespan(app):
        reaper = asyncio.create_task(sessions.reap())
        try:
            yield
        finally:
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)
            await sessions.shutdown()

    app = FastAPI(title="MobileGym", version="1.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def timing(request: Request, call_next):
        started = time.monotonic()
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Server-Timing"] = f"mobilegym;dur={(time.monotonic() - started) * 1000:.2f}"
        return response

    @app.exception_handler(PlaywrightTimeoutError)
    @app.exception_handler(TimeoutError)
    async def timeout(request, exc):
        return JSONResponse({"detail": "Simulator timed out"}, status_code=504)

    @app.exception_handler(PlaywrightError)
    async def browser_error(request, exc):
        return JSONResponse({"detail": "Simulator unavailable"}, status_code=503)

    async def acquire(session_id: str, token: str = Depends(bearer)):
        async with sessions.use(session_id, token) as session:
            yield session

    async def acquire_reset(session_id: str, token: str = Depends(bearer)):
        async with sessions.use(session_id, token, loading=True) as session:
            yield session

    Phone = Annotated[Session, Depends(acquire, scope="function")]
    ResetPhone = Annotated[Session, Depends(acquire_reset, scope="function")]
    path = "/v1/sessions/{session_id}"

    @app.get("/health")
    async def health():
        # The image build records its Git commit so clients can attribute results.
        return {
            "status": "ok", "api_version": 1, "jpeg_quality": True, "stability_grid_v1": True,
            "commit": os.getenv("MOBILEGYM_COMMIT") or "unknown",
            "draining": sessions.draining,
        }

    def service_owner(token: str = Depends(bearer)):
        if not secrets.compare_digest(key, token):
            raise HTTPException(403, "Invalid service key")

    def usage():
        return {
            "capacity": sessions.capacity,
            "active": len(sessions.active),
            "opening": sessions.opening,
            "closing": len(sessions.closing),
            "failed_cleanup": sum(task.done() for task in sessions.closing),
            "available": sessions.available,
            "draining": sessions.draining,
        }

    @app.get("/v1/capacity", dependencies=[Depends(service_owner)])
    async def capacity():
        result = usage()
        if scroll_lab_sha256:
            result["scroll_lab_sha256"] = scroll_lab_sha256
        return result

    def deployer(token: str = Depends(bearer)):
        if not deploy_key or not secrets.compare_digest(deploy_key, token):
            raise HTTPException(403, "Deployment access required")

    @app.post("/v1/drain", dependencies=[Depends(deployer)])
    async def drain():
        # The deployer refreshes the deadline until replacement. If the job
        # disappears, the old service automatically resumes accepting phones.
        sessions.drain()
        return usage()

    @app.delete("/v1/drain", dependencies=[Depends(deployer)])
    async def resume():
        sessions.drain_until = 0
        return usage()

    @app.post("/v1/sessions", status_code=201, dependencies=[Depends(service_owner)])
    async def create(body: Lease) -> CreatedSession:
        try:
            return await sessions.create(body.ttl_sec)
        except RuntimeError as exc:
            raise HTTPException(503, "Phone startup failed") from exc

    @app.get(path)
    async def info(phone: Phone) -> SessionInfo:
        return phone.info()

    @app.post(path + "/renew")
    async def renew(phone: Phone, body: Lease) -> SessionInfo:
        return sessions.renew(phone, body.ttl_sec)

    @app.delete(path, status_code=204, responses={202: {"description": "Cleanup still running"}})
    async def release(phone: Phone):
        try:
            closed = await sessions.close(phone)
        except RuntimeError as exc:
            raise HTTPException(503, "Phone cleanup failed") from exc
        return Response(status_code=204 if closed else 202)

    @app.post(path + "/reset", status_code=204)
    async def reset(phone: ResetPhone, body: Reset):
        try:
            await phone.env.reset(app_ids=body.app_ids, reuse_clean_page=phone.unused)
        except RuntimeError as exc:
            raise HTTPException(503, "Reset failed") from exc
        return Response(status_code=204)

    @app.get(path + "/state")
    async def state(phone: Phone):
        try:
            snapshot = await phone.env.get_state()
            # These transient controls live in React, outside the persisted app stores.
            ui = await phone.env.page.evaluate("""() => {
                const visible = selector => Array.from(document.querySelectorAll(selector))
                    .find(el => el.getClientRects().length > 0);
                const pad = visible('[data-dialpad-digits]');
                const watch = visible('[data-stopwatch-running]');
                const result = {};
                if (pad) result.dialpad = {digits: pad.dataset.dialpadDigits};
                if (watch) result.stopwatch = {
                    running: watch.dataset.stopwatchRunning === 'true',
                    laps: Number(watch.dataset.stopwatchLaps),
                };
                return result;
            }""")
            return {**snapshot, "ui": ui}
        except RuntimeError as exc:
            raise HTTPException(503, "State unavailable") from exc

    @app.patch(path + "/state", status_code=204)
    async def patch_state(phone: Phone, body: StatePatch):
        # Pass data as an argument to a fixed script. A failed write must be
        # visible to the caller before it opens the foreground application.
        await phone.env.page.evaluate(
            """async ({files, ...patch}) => {
                if (patch.apps || patch.os) await window.__SIM__.setState(patch);
                for (const file of files ?? []) {
                    await window.__SIM_FS__.write(file.path, file.content, {mimeType: file.mime_type});
                }
            }""",
            {key: value for key, value in body.model_dump().items() if value},
        )
        return Response(status_code=204)

    @app.post(path + "/os")
    async def os_operation(phone: Phone, body: Operation):
        return await operate(phone.env, body)

    @app.get(path + "/clipboard")
    async def clipboard(phone: Phone) -> Clipboard:
        text = await phone.env.page.evaluate("() => window.__OS__.clipboard.getText() ?? ''")
        return Clipboard(text=text)

    @app.put(path + "/clipboard", status_code=204)
    async def write_clipboard(phone: Phone, body: Clipboard):
        await phone.env.page.evaluate("text => window.__OS__.clipboard.copyText(text, 'remote')", body.text)
        return Response(status_code=204)

    @app.post(path + "/input", status_code=204)
    async def send_input(phone: Phone, body: PhoneInput):
        page = phone.env.page
        if isinstance(body, (StartContact, Contact, CancelContact)):
            accepted = await page.evaluate(
                """({type, point, activation}) => {
                    const css = p => p && ({x: innerWidth*p[0]/1000, y: innerHeight*p[1]/1000});
                    return window.__SIM_INPUT__.contact(type, css(point), css(activation));
                }""", body.model_dump(),
            )
            if not accepted:
                raise HTTPException(409, "Invalid drag sequence")
        elif isinstance(body, KeyboardText):
            await page.keyboard.type(body.text)
        elif isinstance(body, KeyPress):
            # Keep all three clipboard shortcuts local to this phone. Native
            # clipboard events would otherwise use Chromium's shared clipboard.
            shortcut = body.keys[-1].lower() if "Control" in body.keys else ""
            if shortcut in ("c", "x"):
                await page.evaluate("""cut => {
                    const el = document.activeElement;
                    const field = el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement;
                    if (field && (el.type === 'password' || el.selectionStart == null)) return;
                    const text = field ? el.value.slice(el.selectionStart, el.selectionEnd)
                                       : window.getSelection()?.toString();
                    if (!text) return;
                    if (cut && (field ? el.readOnly || el.disabled : !el?.isContentEditable)) return;
                    window.__OS__.clipboard.copyText(text, 'remote');
                    if (cut) document.execCommand('delete');
                }""", shortcut == "x")
            elif shortcut == "v":
                text = (await clipboard(phone)).text
                if text:
                    await page.keyboard.insert_text(text)
            else:
                await page.keyboard.press("+".join(body.keys))
        else:
            await page.evaluate("""() => {
                const os = window.__OS__;
                if (os.shade?.isOpen?.()) os.shade.close();
                else if (os.keyboard?.isVisible?.()) os.keyboard.hide();
            }""")
        return Response(status_code=204)

    @app.get(path + "/route")
    async def route(phone: Phone):
        return await phone.env.get_route()

    @app.get(path + "/scroll")
    async def scroll(phone: Phone):
        offset = await phone.env.page.evaluate(
            """() => document.querySelector('[data-scroll-container="main"]')?.scrollTop ?? null"""
        )
        return {"scroll_top": offset}

    @app.get(path + "/stability-grid", response_class=Response, responses={
        200: {"content": {"application/octet-stream": {}}},
        204: {"description": "The polling budget expired"},
    })
    async def sample_screen(phone: Phone, timeout_ms: Annotated[int, Query(ge=1, le=30000)]):
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            frame = await phone.env.page.screenshot(type="png", scale="css", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            # This read-only poll has a short caller deadline. Do not evict
            # the phone as an interrupted action or retry with a larger frame.
            return Response(status_code=204)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Response(status_code=204)
        try:
            # The worker only reads captured bytes, so a late result need
            # not keep the phone busy or invalidate its lease.
            async with asyncio.timeout(remaining):
                data = await asyncio.to_thread(stability_grid, frame)
        except TimeoutError:
            return Response(status_code=204)
        if time.monotonic() >= deadline:
            return Response(status_code=204)
        return Response(data, media_type="application/octet-stream")

    jpeg = {200: {"content": {"image/jpeg": {}}}}

    @app.get(path + "/screenshot", response_class=Response,
             responses={200: {"content": {"image/jpeg": {}, "image/png": {}}}})
    async def screenshot(
        phone: Phone, format: Literal["jpeg", "png"] = "jpeg",
        quality: Annotated[int, Query(ge=1, le=100)] = 80,
    ):
        if format == "png":
            return Response(await phone.env.page.screenshot(type="png"), media_type="image/png")
        data = await phone.env.page.screenshot(type="jpeg", quality=quality)
        return Response(data, media_type="image/jpeg")

    @app.post(path + "/actions", response_class=Response,
              responses={**jpeg, 204: {"description": "Action completed without capture"}})
    async def act(phone: Phone, body: PhoneAction, capture: bool = True):
        if isinstance(body, OpenApp) and body.value not in MobileGymEnv.APP_NAME_MAP.values():
            raise HTTPException(422, "Unknown app ID")
        if not capture:
            await phone.env.apply_action(to_action(body))
            return Response(status_code=204)
        step = await phone.env.step(to_action(body))
        return Response(step.observation.screenshot_bytes, media_type="image/jpeg")

    return app


def from_env() -> FastAPI:
    url = os.getenv("MOBILEGYM_WEB_URL", "http://127.0.0.1:4173")
    capacity = int(os.getenv("MOBILEGYM_CAPACITY", "8"))
    isolation = os.getenv("MOBILEGYM_ISOLATION", "pages")

    delay = float(os.getenv("MOBILEGYM_ACTION_DELAY_SEC", "0.8"))
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("MOBILEGYM_ACTION_DELAY_SEC must be finite and nonnegative")

    if isolation == "pages":
        pool = PagePool(
            url=url, delay=delay, pages_per_browser=int(os.getenv("MOBILEGYM_PAGES_PER_BROWSER", "5")),
        )
        new_phone = pool.new_phone
    elif isolation == "browsers":
        new_phone = partial(ServicePhone, url=url, headless=True, verbose=False, delay_after_action=delay)
    else:
        raise ValueError("MOBILEGYM_ISOLATION must be pages or browsers")

    return create_app(
        key=os.getenv("MOBILEGYM_API_KEY", ""),
        deploy_key=os.getenv("MOBILEGYM_DEPLOY_KEY", ""),
        sessions=Sessions(capacity, new_phone, parallel_loads=int(os.getenv("MOBILEGYM_PARALLEL_LOADS", "2"))),
        scroll_lab_sha256=scroll_lab_digest(),
    )
