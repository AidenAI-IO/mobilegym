"""On-demand Chromium groups for independently leased MobileGym tabs."""

import asyncio
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit

from playwright.async_api import BrowserContext, Error as PlaywrightError, async_playwright

from bench_env.env import MobileGymEnv

log = logging.getLogger(__name__)


class ServicePhone(MobileGymEnv):
    """Give only the private Compose preview a localhost origin for service workers."""

    def __init__(self, *, url: str, **kwargs):
        parts = urlsplit(url)
        self._compose_preview = (parts.scheme, parts.netloc) == ("http", "mobilegym-web:4173")
        if self._compose_preview:
            url = parts._replace(netloc="mobilegym-web.localhost:4173").geturl()
        super().__init__(url=url, **kwargs)

    def get_launch_args(self, headless, proxy=None, browser_type="chromium"):
        args = super().get_launch_args(headless, proxy, browser_type)
        if self._compose_preview and browser_type == "chromium":
            args["args"].append("--host-resolver-rules=MAP mobilegym-web.localhost:4173 mobilegym-web:4173")
        return args


class _BrowserGroup:
    """One driver, browser and context. Only cold starts need serialization."""

    def __init__(self):
        self.users = 0
        self.retiring = False
        self.retired = asyncio.Event()
        self.stop_failed = False
        self._lock = asyncio.Lock()
        self._driver = None
        self._context = None

    async def context(self, phone: MobileGymEnv) -> BrowserContext:
        async with self._lock:
            if self._context is not None:
                browser = self._context.browser
                if browser.is_connected() and self._context in browser.contexts:
                    return self._context
                await self.stop()
            self._driver = await async_playwright().start()
            try:
                browser = await self._driver.chromium.launch(**phone.get_launch_args(headless=True))
                context = await browser.new_context(
                    **phone.get_context_args(phone.css_width, phone.css_height, phone.dpr)
                )
                await phone.setup_context_routes(context)
            except BaseException:
                await self.stop()
                raise
            self._context = context
            return context

    async def stop(self):
        if self._driver is None:
            return
        try:
            if self._context is not None:
                await self._context.browser.close()
        except Exception:
            # Driver shutdown below owns the browser process as well.
            log.warning("Browser close failed, stopping its driver", exc_info=True)
        finally:
            await self._driver.stop()
            self._context = self._driver = None


class PagePool:
    """Sessions bounds total leases. Pack tabs into groups before starting another."""

    def __init__(self, *, url: str, delay: float, pages_per_browser: int):
        if pages_per_browser < 1:
            raise ValueError("MOBILEGYM_PAGES_PER_BROWSER must be positive")
        # Force the simulator's per-tab localStorage and IndexedDB namespaces.
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "storageIsolation"]
        query.append(("storageIsolation", "tab"))
        self.url = parts._replace(query=urlencode(query)).geturl()
        self.delay = delay
        self.pages_per_browser = pages_per_browser
        self.groups: list[_BrowserGroup] = []

    def new_phone(self) -> MobileGymEnv:
        # The factory runs synchronously on the lease manager's event loop.
        for group in self.groups:
            if not group.retiring and group.users < self.pages_per_browser:
                break
        else:
            group = _BrowserGroup()
            self.groups.append(group)
        phone = _PagePhone(self, group)
        group.users += 1
        return phone

    async def release(self, group: _BrowserGroup, *, failed_page: bool):
        group.users -= 1
        if failed_page:
            # A live orphan tab counts toward capacity until its browser exits.
            # Preserve any sibling leases, but send new leases to a fresh group.
            group.retiring = True
        if not group.users:
            # Never hand out a context that is shutting down.
            self.groups.remove(group)
            try:
                await group.stop()
            except BaseException:
                group.stop_failed = True
                raise
            finally:
                group.retired.set()
        elif failed_page:
            await group.retired.wait()
            if group.stop_failed:
                raise RuntimeError("Failed to retire browser with unclosed tabs")


class _PagePhone(ServicePhone):
    """Keep crash recovery in the pool, including after a browser disconnect."""

    def __init__(self, pool: PagePool, group: _BrowserGroup):
        super().__init__(url=pool.url, headless=True, verbose=False, delay_after_action=pool.delay)
        self._pool = pool
        self._group = group
        self._owns_browser = self._owns_context = False
        self._opening = None
        self._isolated = False

    async def _open(self):
        self._shared_context = await self._group.context(self)
        await super().start()
        self._isolated = await self.page.evaluate(
            "() => window.__STORAGE_ISOLATION__?.mode === 'tab' && !!window.__STORAGE_ISOLATION__.namespace"
        )
        if not self._isolated:
            raise RuntimeError("MobileGym requires per-tab storage isolation")

    async def start(self):
        # If the HTTP request is cancelled while new_page is in flight, the
        # lease manager still needs its handle to close that tab.
        self._opening = asyncio.create_task(self._open())
        await asyncio.shield(self._opening)
        self._opening = None
        return self

    async def _drop_page(self):
        if self._opening is not None:
            await asyncio.gather(self._opening, return_exceptions=True)
            self._opening = None
        page = self._page
        if page is not None and not page.is_closed():
            if self._isolated and self._group.users > 1:
                # A persistent sibling can keep this context alive indefinitely.
                # Drop only this tab's stored app state and files before closing.
                try:
                    async with asyncio.timeout(5):
                        await page.evaluate("() => window.__SIM__.resetState()")
                except (PlaywrightError, TimeoutError):
                    log.warning("Could not clear departing tab state before closing")
            await page.close()
        self._isolated = False
        self._page = self._context = self._shared_context = None

    async def restart(self):
        # The base class can fall back to launching a private browser. Retain
        # our reservation and rebuild the tab in the group's current context.
        await self._drop_page()
        return await self.start()

    async def close(self):
        if self._group is None:
            return
        failed = False
        try:
            await self._drop_page()
        except Exception:
            failed = True
            log.warning("Failed to close tab, retiring its browser", exc_info=True)
        finally:
            group, self._group = self._group, None
            await self._pool.release(group, failed_page=failed)
