# Virtual phone API

Run a private MobileGym instance on the same machine as your client. Each
session owns an isolated headless Chromium browser, started on demand. One
process manages the session registry and limits concurrent phones. Clients
need only HTTP, a service key for allocation and a token per phone.

## Device server integration

The preview hosts the simulator and the upstream [device server](../docs/platform/state/device-server.md)
under `/__device`. Keep both private. A phone lease owns a browser and may span
multiple device sessions. A normal reset creates a fresh device session while
the lease ID and token stay valid. Closing the phone asks the page to release
its device session. After a browser crash the device server can reclaim the
abandoned session through expiry.

Use the companion data matching the simulator revision for apps that need
external assets. See the [dataset instructions](../README.md) and
[license](../LICENSE-DATA). A successful Clock smoke test only verifies the
local service path.

## Start locally

Build and start the simulator from the repository root.

```bash
npm ci --include=optional
npm run build
npm run preview -- --host 127.0.0.1 --port 4173 --strictPort
```

In another terminal, use Python 3.12 and a fresh virtual environment. Keep the
generated key in this shell and run the client example in the same shell.

```bash
python -m pip install -r service/requirements.txt
python -m playwright install chromium
export MOBILEGYM_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m uvicorn service.api:from_env --factory --host 127.0.0.1 --port 9090 &
api_pid=$!
```

Wait for the startup message, then open [the API explorer](http://127.0.0.1:9090/docs).
The [OpenAPI document](http://127.0.0.1:9090/openapi.json) describes the request
schemas and response types. Set `MOBILEGYM_WEB_URL` to change the simulator URL
(default `http://127.0.0.1:4173`) and `MOBILEGYM_CAPACITY` to change the number
of simultaneous browsers (default 2). Run one Uvicorn worker. A process
restart ends all sessions. Keep the API on loopback for local development.
The service has no TLS termination, public access controls or shared storage.

## Control a phone

This example opens Clock and saves the returned screen. The service key
authorizes creation. All later calls use the session token. Keep both
credentials out of URLs, logs and reports.

```bash
python - <<'PY'
import os
from pathlib import Path
import requests

base = "http://127.0.0.1:9090/v1/sessions"
key = os.environ["MOBILEGYM_API_KEY"]
created = requests.post(base, headers={"Authorization": f"Bearer {key}"},
                        json={"ttl_sec": 120}, timeout=95)
created.raise_for_status()
session = created.json()
phone = f"{base}/{session['id']}"
headers = {"Authorization": "Bearer " + session["token"]}
try:
    result = requests.post(phone + "/actions", headers=headers,
                           json={"type": "AWAKE", "value": "clock"}, timeout=80)
    result.raise_for_status()
    Path("clock.jpg").write_bytes(result.content)
    print(result.headers["Server-Timing"])
finally:
    requests.delete(phone, headers=headers, timeout=20).raise_for_status()
PY
kill "$api_pid"
```

## Contract

`GET /health` reports process liveness and the API version. It does not
launch a browser. `POST /v1/sessions` accepts an object with an optional
`ttl_sec` (1–3600 seconds, default 600). A successful response returns
HTTP 201 with `id`, `token` and UTC `expires_at`. Only creation returns
the token. All paths below are relative to `/v1/sessions/{id}`.

| Method and path | Behavior |
| --- | --- |
| GET | Read the ID and expiry |
| POST /renew | Set a new lifetime from now using the creation body |
| DELETE | Revoke access immediately. Return 204 once closed or 202 if cleanup continues after 15 seconds |
| POST /reset | Reset and preload optional `app_ids`, then return 204 |
| GET /screenshot | Return the current screen as JPEG |
| POST /actions | Apply one action and return its resulting JPEG in the same response |
| GET /state | Read structured simulator state. Add `?require_commit=true` to wait for device writes and check for missing data |
| GET /route | Read the active app and path, or an empty object on the home screen |

Use `GET /state?require_commit=true` for final evidence. If the device cannot
confirm the snapshot, treat the error as an environment failure. An ordinary
state read can still contain uncommitted changes.

Coordinates are normalized to 0–1000 on each axis. Durations are in
milliseconds. Use `{"type":"CLICK","point":[500,250]}` for a tap or
`{"type":"SWIPE","point1":[500,800],"point2":[500,200],"duration":400}`
for a swipe. The schema also covers typing, navigation and app launches.
An action includes the simulator's normal settling delay and capture.
`Server-Timing` reports server processing through response preparation in
milliseconds. Record client elapsed time separately for transport comparisons.

- A full instance returns 429 with `Retry-After`. Starting and closing phones count towards capacity. A failed cleanup keeps its slot reserved until restart.
- Missing credentials return 401. An invalid creation key returns 403.
  A missing, released, expired or mismatched session returns 404.
- Send one operation at a time per phone. Overlap returns 409. Renew before
  expiry. An operation admitted before expiry can finish while cleanup waits.
- Invalid actions return 422. Browser failures and operation timeouts can
  return 503 and 504. Check the screen before retrying a failed action,
  since dispatch may have succeeded before capture failed.

## Offline tests

```bash
python -m pip install httpx pytest-asyncio
python -m pytest -q service/tests
```

## Browser integration test

With Chromium installed and the preview running, check that a Notes change
reaches the device server, reset discards it and release deletes the new session.

```bash
MOBILEGYM_TEST_WEB_URL=http://127.0.0.1:4173 python -m pytest -q service/tests
```
