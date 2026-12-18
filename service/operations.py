"""Typed virtual phone operations. Only data crosses the browser boundary."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import Field, model_validator

from .models import RequestBody

OptionalText = Annotated[str, Field(max_length=4096)]
Text = Annotated[str, Field(min_length=1, max_length=4096)]
# Leave one day at either end of the datetime range for UTC offsets.
Timestamp = Annotated[int, Field(ge=-62135510400000, le=253402214399999)]


class CreateEvent(RequestBody):
    type: Literal["calendar_create"]
    title: Text
    start_ts: Timestamp
    end_ts: Timestamp
    all_day: bool = False
    location: OptionalText | None = None
    notes: OptionalText | None = None

    @model_validator(mode="after")
    def check_interval(self):
        if self.end_ts < self.start_ts:
            raise ValueError("Event ends before it starts")
        return self


class QueryEvents(RequestBody):
    type: Literal["calendar_query"]
    from_ts: Timestamp
    to_ts: Timestamp

    @model_validator(mode="after")
    def check_interval(self):
        if self.from_ts >= self.to_ts:
            raise ValueError("Expected a nonempty time range")
        return self


class DeleteEvent(RequestBody):
    type: Literal["calendar_delete"]
    event_id: Text


class QueryContacts(RequestBody):
    type: Literal["contacts_query"]
    query: str = Field(default="", max_length=4096)
    limit: int = Field(default=20, ge=1, le=200)


class ContactFields(RequestBody):
    phone_numbers: list[Text] | None = Field(default=None, max_length=100)
    emails: list[Text] | None = Field(default=None, max_length=100)
    organization: Text | None = None
    notes: OptionalText | None = None


class CreateContact(ContactFields):
    type: Literal["contacts_create"]
    name: Text


class UpdateContact(ContactFields):
    type: Literal["contacts_update"]
    contact_id: Text
    name: Text | None = None


class Notification(RequestBody):
    type: Literal["notification_send"]
    title: Text
    body: OptionalText | None = None


class PrepareHome(RequestBody):
    type: Literal["prepare_home"]


class Clock(RequestBody):
    type: Literal["clock"]


def dial_digits(url: str) -> str:
    digits = "".join(c for c in unquote(url[4:]) if c not in " -().")
    # The virtual keypad has no plus key. Keep the country code and reject
    # malformed prefixes or supplementary-service codes with a leading plus.
    if digits.startswith("+") and digits[1:].isascii() and digits[1:].isdigit():
        return digits[1:]
    if not digits or any(c not in "0123456789*#" for c in digits):
        raise ValueError("Unsupported telephone number. The dial pad supports digits, * and #.")
    return digits


class Launch(RequestBody):
    type: Literal["open_app"]
    app: Text | None = None
    url: Text | None = None

    @model_validator(mode="after")
    def check_target(self):
        if bool(self.app) == bool(self.url):
            raise ValueError("Provide an application or a URL")
        if self.url and urlsplit(self.url).scheme not in {"http", "https", "mailto", "sms", "tel"}:
            raise ValueError("Unsupported URL scheme")
        if self.url and urlsplit(self.url).scheme == "tel":
            dial_digits(self.url)
        return self


Operation = Annotated[
    CreateEvent | QueryEvents | DeleteEvent | QueryContacts | CreateContact | UpdateContact | Notification | Clock | Launch | PrepareHome,
    Field(discriminator="type"),
]


def missing(kind):
    return {"error": {"code": "invalid_arguments", "message": f"{kind} not found",
                      "details": {"native_code": "not_found"}}}


async def calendar(page, body):
    events = await page.evaluate("() => window.__SIM__.getState().apps.calendar.events")
    if isinstance(body, QueryEvents):
        # The simulated browser and the service host may have different time zones.
        matches = sorted((e for e in events if e["startTs"] < body.to_ts and e["endTs"] >= body.from_ts),
                         key=lambda e: e["startTs"])
        offsets = await page.evaluate("times => times.map(t => -new Date(t).getTimezoneOffset())",
                                      [e[k] for e in matches for k in ("startTs", "endTs")])

        def local_time(ts, offset):
            zone = timezone(timedelta(minutes=offset))
            return datetime.fromtimestamp(ts / 1000, zone).isoformat(timespec="seconds")

        rows = []
        for i, event in enumerate(matches):
            row = {
                "event_id": event["id"],
                "title": event["title"],
                "all_day": bool(event.get("allDay")),
                "start_at": local_time(event["startTs"], offsets[2 * i]),
                "end_at": local_time(event["endTs"], offsets[2 * i + 1]),
            }
            if event.get("location"):
                row["location"] = event["location"]
            if event.get("description"):
                row["notes"] = event["description"]
            rows.append(row)
        return {"data": {"events": rows}}
    if isinstance(body, DeleteEvent):
        kept = [e for e in events if e["id"] != body.event_id]
        if len(kept) == len(events):
            return missing("Calendar event")
        events = kept
        result = {"method": body.type}
    else:
        event = dict(id=uuid4().hex, title=body.title, type="event", allDay=body.all_day,
                     startTs=body.start_ts, endTs=body.end_ts)
        if body.location:
            event["location"] = body.location
        if body.notes:
            event["description"] = body.notes
        events.insert(0, event)
        result = {"data": {"event_id": event["id"]}}
    await page.evaluate("events => window.__SIM__.setState({apps:{calendar:{events}}})", events)
    return result


async def contacts(page, body):
    uri = "content://contacts/contacts"
    if isinstance(body, QueryContacts):
        if body.query:
            uri += "/search?q=" + quote(body.query, safe="")
        rows = await page.evaluate("([uri,n]) => window.__OS__.content.query(uri).items.slice(0,n)", [uri, body.limit])
        records = []
        for row in rows:
            item = dict(contact_id=row["id"], name=row["displayName"],
                        phone_numbers=[p["number"] for p in row.get("phones", [])],
                        emails=[m["email"] for m in row.get("emails", [])])
            if row.get("company"):
                item["organization"] = row["company"]
            if row.get("notes"):
                item["notes"] = row["notes"]
            records.append(item)
        return {"data": {"contacts": records}}
    values = {k: v for k, v in (("displayName", body.name), ("company", body.organization),
                                ("notes", body.notes)) if v is not None}
    if body.phone_numbers is not None:
        values["phones"] = [dict(number=n, isPrimary=i == 0) for i, n in enumerate(body.phone_numbers)]
    if body.emails is not None:
        values["emails"] = [dict(email=m, isPrimary=i == 0) for i, m in enumerate(body.emails)]
    if isinstance(body, CreateContact):
        created = await page.evaluate("args => window.__OS__.content.insert(...args)", [uri, values])
        return {"data": {"contact_id": created.rsplit("/", 1)[1]}}
    target = uri + "/" + quote(body.contact_id, safe="")
    updated = await page.evaluate("args => window.__OS__.content.update(...args)", [target, values])
    return {"method": body.type} if updated else missing("Contact")


async def launch(env, body):
    page = env.page
    if body.app:
        aliases = {k.casefold(): v for k, v in env.APP_NAME_MAP.items()}
        wanted = body.app.casefold()
        app_id = aliases.get(wanted)
        names = {wanted} | {k for k, v in aliases.items() if v == app_id}
        apps = await page.evaluate("() => window.__SIM__.getState().os.installedApps")
        if not any(a["id"] == app_id for a in apps):
            app_id = next((a["id"] for a in apps if a["id"].casefold() in names
                           or str(a.get("name")).casefold() in names), None)
        if app_id:
            await page.evaluate("id => window.__OS__.openApp(id)", app_id)
            return {"method": "launch_package"}
    else:
        scheme = urlsplit(body.url).scheme
        intent = dict(action="ACTION_VIEW", scheme=scheme, data={"url": body.url})
        target = await page.evaluate("i => window.__OS__.resolveActivity(i)?.[0]", intent)
        if target == "contacts" and scheme == "tel":
            await page.evaluate("id => window.__OS__.openApp(id, '/?dialpad=true')", target)
            keys = page.locator('button[class*="dialpad-key-height"] > :first-child')
            try:
                await keys.first.wait_for(timeout=10_000)
            except PlaywrightTimeoutError:
                # Waiting for the keys is read-only. No input is in flight.
                return {"error": {"code": "module_unavailable", "message": "Dial pad unavailable"}}
            labels = await keys.evaluate_all("els => els.map(e => e.textContent.trim() || e.alt)")
            digits = dial_digits(body.url)
            if any(digit not in labels for digit in digits):
                return {"error": {"code": "module_unavailable", "message": "Dial pad key unavailable"}}
            display = page.locator("[data-dialpad-digits]")
            await display.evaluate("""el => {
                const backspace = el.nextElementSibling;
                for (const _ of el.dataset.dialpadDigits) backspace.click();
            }""")
            for digit in digits:
                await keys.nth(labels.index(digit)).evaluate("el => el.parentElement.click()")
            if await display.get_attribute("data-dialpad-digits") != digits:
                return {"error": {"code": "module_unavailable", "message": "Dial pad number mismatch"}}
            return {"method": "dial"}
        if target:
            await page.evaluate("""([id, intent]) => {
                const {url} = intent.data;
                const store = window.__SIM__.getState().apps.browser;
                if (id === 'browser' && store?.tabs?.length) {
                    const tabs = store.tabs.map(tab => tab.id === store.activeTabId
                        ? {...tab, url, title: url.split('/')[2] || url} : tab);
                    window.__SIM__.setState({apps: {browser: {tabs}}});
                    window.__OS__.openApp(id, '/view');
                } else if (!window.__OS__.startActivity(intent, {newTask:true})) {
                    window.__OS__.openApp(id);
                }
            }""", [target, intent])
            return {"method": "open_url"}
    return {"error": {"code": "app_not_installed", "message": "No installed application matches this target"}}


async def prepare_home(page):
    """Choose an existing launcher page with a draggable app and an empty cell."""
    await page.evaluate("() => window.__OS__.goHome()")
    workspace = page.locator("[data-launcher-workspace]")
    try:
        await workspace.wait_for(state="visible", timeout=5000)
        target = await workspace.evaluate("""el => {
            const pages = Array.from(el.children, node => node.dataset)
                .filter(p => Number(p.pageApps) > 0 && Number(p.pageFree) > 0)
                .sort((a, b) => Number(b.pageFree) - Number(a.pageFree));
            if (!pages.length) return null;
            const index = Number(pages[0].launcherPage);
            el.scrollTo({left: index * el.clientWidth, behavior: 'instant'});
            return index;
        }""")
        if target is not None:
            await page.wait_for_function("""index => {
                const el = document.querySelector('[data-launcher-workspace]');
                const item = el?.children[index]?.dataset;
                return el?.clientWidth > 0 && item?.pageActive === 'true'
                    && Number(item.pageApps) > 0 && Number(item.pageFree) > 0
                    && Math.abs(el.scrollLeft - index * el.clientWidth) <= 1;
            }""", arg=target, timeout=3000)
            return {"data": {"page": target}}
    except PlaywrightTimeoutError:
        pass
    return {"error": {"code": "module_unavailable", "message": "No suitable home page"}}


async def operate(env, body: Operation):
    if isinstance(body, PrepareHome):
        return await prepare_home(env.page)
    if isinstance(body, Launch):
        return await launch(env, body)
    if isinstance(body, Clock):
        return await env.page.evaluate("() => window.__SIM__.getState().os.time.timestamp")
    if isinstance(body, Notification):
        notification = dict(id=uuid4().hex, title=body.title)
        if body.body:
            notification["body"] = body.body
        await env.page.evaluate("n => window.__OS__.notifications.push(n)", notification)
        return {"data": {"notification_id": notification["id"]}}
    if isinstance(body, (QueryContacts, ContactFields)):
        return await contacts(env.page, body)
    return await calendar(env.page, body)
