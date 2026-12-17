# Virtual phone API

Run a private MobileGym instance on the same machine as your client. Each
session owns an isolated headless Chromium browser, started on demand. One
process manages the session registry and limits concurrent phones. Clients
need only HTTP, a service key for allocation and a token per phone.

## Start with Docker Compose

Run these commands from the repository root. Keep the key in the client
environment and use the same shell for shutdown.

```bash
export MOBILEGYM_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose -f service/compose.yaml up -d --build --wait
curl -fsS http://127.0.0.1:9090/health
```

Compose starts an internal web preview and a single API worker. Only the API
is published on host loopback. Set `MOBILEGYM_PORT` to change the host port
and `MOBILEGYM_CAPACITY` to change the browser limit (default 2). For access
from another machine, use a private tunnel or a TLS proxy with access controls.
Set `MOBILEGYM_ACTION_DELAY_SEC` before startup to adjust the settling delay
(default 0.8 seconds). Use the same delay when comparing environments.

Run the client example below to exercise a browser. Stop both containers with
`docker compose -f service/compose.yaml down`.

## Start without Docker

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
# For a manually started Uvicorn process only
if [ -n "${api_pid:-}" ]; then kill "$api_pid"; fi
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
| POST /input | Send keyboard input, dismiss a panel or advance a drag and return 204 |
| POST /os | Use a typed operation on the simulated OS and return JSON |
| GET /clipboard | Read the phone clipboard as a JSON object with a `text` field |
| PUT /clipboard | Set the phone clipboard from `{"text":"café"}` and return 204 |
| GET /state | Read structured simulator state including transient controls in `ui` |
| PATCH /state | Seed app data, OS state or text files and return 204 |
| GET /route | Read the active app and path, or an empty object on the home screen |

The read-only `ui` object reflects mounted controls with a rendered layout.
The dial pad reports `ui.dialpad.digits` as a string, including leading zeros
and the empty field. The stopwatch reports `ui.stopwatch.running` and
`ui.stopwatch.laps` (a count). Check the active route along with these fields.
A missing control has no entry in `ui`.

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

## Edit a focused field

Send `{"type":"text","text":"hello"}` to `POST /input` for native keyboard
events, or `{"type":"press","keys":["Control","v"]}` to paste from the
current phone's simulated clipboard. Focus the field first. Each key chord
accepts one key and optional Control, Shift and Alt modifiers.
`{"type":"dismiss_panel"}` closes the shade or hides the soft keyboard.
Use `GET /screenshot` when you need a frame after input. The session token
is required for input and clipboard operations.

## Drag across requests

Send each step to `POST /input`. The phone holds the initial point for 500 ms
and moves to the activation point over 400 ms. Further moves keep the original
target. Release holds for 200 ms after reaching the destination.

```jsonl
{"type":"drag_start","point":[250,400],"activation":[450,400]}
{"type":"move","point":[500,420]}
{"type":"drag_release","point":[600,500]}
```

Use `{"type":"cancel"}` to abort. Invalid sequences return 409. Reset
discards the previous page and its active contact.

## Use OS services

Send a single JSON object to `POST /os` with the phone token. For example,
`{"type":"contacts_create","name":"Sam"}` returns a contact ID under
`data.contact_id`. Query with `{"type":"contacts_query","query":"Sam"}`.
Use `contacts_update` with the ID to change selected fields.

Calendar create, query and delete operations use Unix milliseconds for input
times. Queries return RFC 3339 times in the simulated browser time zone.
`clock` returns the simulated Unix time in milliseconds. `notification_send`
delivers immediately. Clients own any scheduling. `open_app` accepts a name
or one HTTP, HTTPS, tel, mailto or SMS URL. Telephone URLs open the dial pad
without placing a call. Inspect the returned `error` for missing records or
unavailable applications. See OpenAPI for request fields.

## Seed a phone

After reset and before opening the foreground app, send a session-authenticated
`PATCH /state` with any combination of these fields.

```json
{
  "apps": {"notes": {"notes": []}},
  "os": {},
  "files": [{"path": "/sdcard/Documents/readme.txt", "content": "Hello"}]
}
```

File paths must be unique and under `/sdcard/`. Each request can include up to
100 files of up to one million characters each. The optional `mime_type`
defaults to `text/plain`. The simulator applies state first and writes files
in order. If a write fails, reset before trying again because earlier changes
can persist.

## Operate a persistent instance

Run `docker compose -f service/compose.yaml -f service/compose.host.yaml up -d --build --wait`
on a Docker host with the service key provisioned outside the checkout. The
host override enables restart on daemon restart or process exit. Configure a
private tunnel from clients or terminate TLS at an authenticated reverse proxy.
Only port 9090 on host loopback is published. Keep the web preview private.
Use one API worker per instance. Start with two phones and size memory and
shared memory under representative load before raising capacity.

Poll `/health` for process liveness and `GET /v1/capacity` with the service
bearer key for active, opening, closing and available slots. Alert on a nonzero
`failed_cleanup` or persistent exhaustion. Inspect `docker compose -f service/compose.yaml logs --tail 100 api`.
A failed health probe alone does not restart a running container. Drain clients
before restarting, rotating the key, upgrading or rolling back to a known Git
revision. Recreate both containers together with the same Compose command
and `--force-recreate`. A restart discards all in-memory sessions. Clients
must reset before their next task and must never replay an interrupted action.

Use the session token with `GET /scroll` to read the main scroll container's
`scroll_top` in CSS pixels (null if absent). Use `GET /screenshot?format=png`
for a lossless frame when the client will re-encode the image.

## Offline tests

```bash
python -m pip install httpx pytest-asyncio
python -m pytest -q --asyncio-mode=auto service/tests
```
