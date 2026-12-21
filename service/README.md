# Virtual phone API

Run MobileGym as a persistent service or start a development instance locally.
A single API worker leases virtual phones to clients over HTTP. A service
key authorizes allocation and a session token controls one phone.

## Browser page pool

By default the service accepts eight simultaneous phones, with up to five
tabs sharing one Chromium browser and browser context. Browsers start on
demand. With `MOBILEGYM_CAPACITY=10`, ten leases fill two browsers with five
tabs each. Each lease gets a new tab. Closing a phone releases its tab and
closing the last tab in a group stops that browser and its Playwright driver.
A released or expired token cannot access the next phone.

The service limits startup and reset to two simultaneous page loads by
default. Other phones can still take actions and capture frames during a
load. A reset immediately after allocation preloads the requested apps on
the fresh page. A lost page still triggers browser recovery. Later resets
clear state and reload the simulator.

Startup and reset allow 90 seconds for load admission, then up to 75 seconds
for browser work. A queue timeout returns HTTP 503 with `Retry-After` and
leaves an existing phone intact. Allow 185 seconds for the HTTP request to
include possible cleanup and network latency.

The simulator uses a separate storage namespace for each tab, including its
app state and IndexedDB file system. The service forces `storageIsolation=tab`
and checks it before handing out a phone. Tabs share browser resources,
including origin quotas and cookies. Use page pooling for trusted clients.
For separate browser processes, set `MOBILEGYM_ISOLATION=browsers` and size
`MOBILEGYM_CAPACITY` for the higher per-phone cost.

If Chromium disconnects, all phones in that group lose their state. Reset the
affected sessions to create fresh tabs in a replacement browser. Other groups
continue running. The service never replays interrupted actions.

## Start with Docker Compose

Run these commands from the repository root. Keep the key in the client
environment and use the same shell for shutdown.

```bash
export MOBILEGYM_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose -f service/compose.yaml up -d --build --pull never --wait
curl -fsS http://127.0.0.1:9090/health
```

Compose starts an internal web preview and a single API worker. Only the API
is published on host loopback. The API reaches the preview over the private
Compose network at `http://mobilegym-web:4173`. Each container can restart
independently. Inside Chromium, the service maps `mobilegym-web.localhost:4173`
to that preview. This gives the simulator a secure context for service workers
without publishing another port. The API health check also probes the preview.

The web image uses the upstream demo asset mirror at `https://cdn.mobilegym.dev`.
Set the build argument `VITE_CDN_BASE` to use a mirror of the `mobilegym-data`
tree, then rebuild the web image. Changing the environment of a running
container does not change the bundled URLs. See the [dataset guide](../docs/getting-started.md).

Set `MOBILEGYM_PORT` to change the host port
and `MOBILEGYM_CAPACITY` to change the phone limit. For access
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
of simultaneous phones. Run one Uvicorn worker. A process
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
                        json={"ttl_sec": 120}, timeout=185)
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
`ttl_sec` (1–600 seconds, default 600). A successful response returns
HTTP 201 with `id`, `token` and UTC `expires_at`. Only creation returns
the token. All paths below are relative to `/v1/sessions/{id}`.

| Method and path | Behavior |
| --- | --- |
| GET | Read the ID and expiry |
| POST /renew | Set a new lifetime from now using the creation body |
| DELETE | Revoke access immediately. Return 204 once closed or 202 if cleanup continues after 15 seconds |
| POST /reset | Reset and preload optional `app_ids`, then return 204 |
| GET /screenshot | Return JPEG by default or PNG with `format=png` |
| GET /stability-grid | Sample the current screen for motion detection within `timeout_ms` (1–30000) |
| POST /actions | Apply one action and return its resulting JPEG, or 204 without a screenshot with `capture=false` |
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
An action includes the simulator's normal settling delay. Clients that take
their own screenshots can use `POST /actions?capture=false` to skip the
post-action capture while preserving the same delay.
`Server-Timing` reports server processing through response preparation in
milliseconds. Record client elapsed time separately for transport comparisons.

- A full instance returns 429 and a draining one returns 503, both with `Retry-After`. Starting and closing phones count towards capacity. A failed tab close retires the affected browser once its other leases finish. New leases go to another browser. If driver shutdown itself fails, the affected slots stay reserved until restart.
- Missing credentials return 401. An invalid creation key returns 403.
  A missing, released, expired or mismatched session returns 404.
- Send one operation at a time per phone. Overlap returns 409. Renew before
  expiry. An operation admitted before expiry can finish while cleanup waits.
- Invalid actions return 422. Browser failures and operation timeouts can
  return 503 and 504. A timeout during an operation revokes that phone
  and discards the page, since browser work can outlive the HTTP request.
  Allocate a new phone and restart the episode. Never replay a failed action.

## Edit a focused field

Send `{"type":"text","text":"hello"}` to `POST /input` for native keyboard
events, or `{"type":"press","keys":["Control","v"]}` to paste from the
current phone's simulated clipboard. Control+C copies the current selection
and Control+X cuts an editable selection into that same clipboard. Password
fields cannot be copied. Focus the field first. Each key chord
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
without placing a call and replace any previously entered digits. Spaces,
parentheses, dots and hyphens are ignored. The simulated keypad accepts
digits, `*` and `#`. For international numbers, a single leading `+` or `%2B`
followed by digits is accepted. The display keeps the country code and omits
the plus sign. Other prefixes return HTTP 422 before the dial pad changes.
If the keys do not appear
within ten seconds, `open_app` returns `module_unavailable` without entering
digits or revoking the lease. Inspect the returned `error` for missing records
or unavailable applications. See OpenAPI for request fields.

Send `{"type":"prepare_home"}` to return to the launcher and select the page
with the most free cells among pages with an app icon and an empty cell.
The service returns the verified zero-based page index in `data.page` or a
`module_unavailable` error if it cannot confirm a suitable page.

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

Every push to `main` runs `.github/workflows/phone-service-deploy.yml`. It
publishes `ghcr.io/aidenai-io/mobilegym-web` and `ghcr.io/aidenai-io/mobilegym-api`
tagged with the commit SHA. The workflow promotes the pair to `latest` only
after a successful deployment. A failed promotion attempts to restore both
previous digests. On the first release, when no previous pair exists, it
retries both verified images and reports the failure. The API image reports that commit in
`GET /health` as `commit`, so clients can record which simulator produced a result.

The deploy job runs on a GitHub-hosted runner and connects to a restricted
SSH account on the Docker host. It sends the SHA, actor and short-lived
read-only package token over standard input. The server checks that the SHA
belongs to the public fork's main history, logs in to GHCR using a temporary
Docker config and runs the root-owned copy of `service/deploy.sh`.

1. Skip a healthy pair already running the requested SHA. Otherwise record the
   previous image IDs and pull both images before blocking new sessions.
2. Call `POST /v1/drain` with the deployment key every ten seconds. New
   allocations receive 503 and `Retry-After`. Existing leases and renewals
   are capped at ten minutes from the start of this drain. A long benchmark or
   Launcher session can expire. Schedule releases between runs when possible.
   Refreshing the drain does not move this deadline. The drain expires after
   60 seconds without a refresh.
3. Wait for active, opening and closing phones. After
   `MOBILEGYM_DRAIN_TIMEOUT_SEC` (default 1800 seconds), fail the job and
   call `DELETE /v1/drain` to reopen the original service. Stop persistent
   clients before retrying.
4. Stop the idle API immediately while the drain is active. Replace both
   containers and check the commit returned by `/health`.
   Expect a brief interruption during replacement. If startup or version
   verification fails, attempt to restore the previous pair by local image ID,
   even when a mutable tag has moved.
   A successful deployment updates `/data/mobilegym/current` and `service.env`.

### Provision the Docker host

Use a trusted Linux host with Docker Compose v2, Bash, curl, Python 3,
flock and OpenSSH. As an administrator, install these files from a reviewed
checkout. Repeat the installation when the host scripts or Compose files
change. Ordinary app and API releases only need the new images.

```bash
install -d -m 700 /data/mobilegym/host/service
install -m 600 service/compose.yaml service/compose.host.yaml /data/mobilegym/host/service/
install -m 755 service/deploy.sh /data/mobilegym/host/service/
install -m 755 service/receive-release.sh /usr/local/sbin/mobilegym-release
```

Keep `/data/mobilegym/service.env` root-owned with mode 0600. Use shell-safe
values and distinct random hexadecimal keys. This file is sourced by Bash.

| Host setting | Purpose |
| --- | --- |
| `MOBILEGYM_API_KEY` | Client key for phone allocation and capacity |
| `MOBILEGYM_DEPLOY_KEY` | Private host key for drain and resume |
| `MOBILEGYM_CAPACITY` | Maximum concurrent phones (default 8) |
| `MOBILEGYM_ISOLATION` | `pages` (default) or `browsers` |
| `MOBILEGYM_PAGES_PER_BROWSER` | Maximum phones per Chromium in page mode (default 5) |
| `MOBILEGYM_PARALLEL_LOADS` | Maximum simultaneous phone starts and resets combined (default 2) |
| `MOBILEGYM_BIND` | Keep `127.0.0.1` for SSH access |
| `MOBILEGYM_PORT` | Keep `9090` for the benchmark tunnel and deployment check |
| `MOBILEGYM_ACTION_DELAY_SEC` | Set to `1.0` for comparable benchmark runs |

Create a dedicated system account `mg-deploy` with public-key authentication,
a root-owned home and a dedicated key. Configure sshd for this user with
`DisableForwarding yes`, `PermitTTY no` and
`ForceCommand /usr/bin/sudo -n /usr/local/sbin/mobilegym-release`. Validate
the configuration with `sshd -t` before reloading. Restrict its sudoers
entry to this command without arguments and validate it with `visudo`.

```text
mg-deploy ALL=(root) NOPASSWD: /usr/local/sbin/mobilegym-release ""
```

Set two Actions secrets in the MobileGym repository.

- `MOBILEGYM_DEPLOY_SSH_KEY` is the dedicated OpenSSH private key for this account.
- `MOBILEGYM_DEPLOY_KNOWN_HOSTS` is a single verified known_hosts line of
  the form `hostname ssh-ed25519 public-key`. Use a hostname or IPv4 address
  reachable from GitHub Actions on port 22. Verify the fingerprint separately.

Keep the phone and drain keys on the server. Give trusted clients only the
phone key and a separate forwarding account. The release account accepts
`check` on standard input for a read-only health probe.

### Deploy an existing release or move hosts

In **Actions → Phone service release → Run workflow**, choose `main` and set
`image_commit` to the full SHA of a previously published pair to roll back.
This leaves `latest` unchanged. An empty input builds and publishes the
current `main`. Local development image tags cannot be deployed from GHCR.

For a move, pause releases, provision the new host, update the two deployment
secrets and deploy the recorded SHA. Test a lease from the client network
before switching the client tunnel or URL. Keep the old host until
`active`, `opening` and `closing` reach zero. Stop the old stack from its
checkout with the original environment and project name. Browser state and
session tokens cannot move between processes.

### Recover a host with an unreachable drain endpoint

The automatic job stops if the running API cannot drain. Check the deploy key,
the API version and the local network first. If the old API cannot be recovered,
a host administrator can run `MOBILEGYM_FORCE_DEPLOY=1 /data/mobilegym/host/service/deploy.sh`
from the desired release directory with the normal exported settings, a valid
registry login and the release lock held. This bypasses drain and the same-SHA
shortcut, and discards all sessions. Use this only for manual recovery. The
SSH release receiver ignores this setting. Rerun the release workflow afterward
to synchronize the recorded release.

### Connectivity and monitoring

Use SSH forwarding for clients outside the host.
The API has no TLS, so keep it on a private network, or terminate TLS at an
authenticated reverse proxy. Keep the web preview private. Use one API worker
per instance. Measure memory, shared memory, action latency and error rates
under representative load before raising capacity. Keep the number of pages
per browser within the [recommended range](../bench_env/docs/KNOWN_ISSUES.md).

To run a persistent instance by hand, use
`docker compose -f service/compose.yaml -f service/compose.host.yaml up -d --wait`
with the variables above. Add `--build` to build from the checkout instead of
pulling. The host override restarts containers after a daemon restart or a
process exit.

Poll `/health` for process liveness and `GET /v1/capacity` with the service
bearer key for active, opening, closing and available slots and the drain
state. The `scroll_lab_sha256` field fingerprints the ordered Chinese titles
and previews for clients that generate tasks from a separate fixture.
Alert on a nonzero `failed_cleanup` or persistent exhaustion. Inspect
`docker compose -f service/compose.yaml logs --tail 100 api`. A failed health
probe alone does not restart a running container. A restart discards all
in-memory sessions. Clients must reset before their next task and must never
replay an interrupted action.

Use the session token with `GET /scroll` to read the main scroll container's
`scroll_top` in CSS pixels (null if absent). Use `GET /screenshot?format=png`
for a lossless frame. When `GET /health` reports `jpeg_quality: true`, request
`GET /screenshot?format=jpeg&quality=80` for a browser-encoded JPEG. Quality
ranges from 1 to 100 and defaults to 80.

When `GET /health` advertises `stability_grid_v1: true`, a phone client can
poll `GET /stability-grid?timeout_ms=500` with its session token. Each poll
takes a fresh PNG at CSS resolution, excludes the top 8% of the screen and
divides the rest into 40 columns and 80 rows. Each block samples every second
pixel in both axes starting at its top left. The response contains 25,600
bytes in row-major order, with two little-endian unsigned 32-bit integers per
block giving the sum of luminance values and the sample count.

HTTP 204 indicates that no sample was available within the polling budget.
The session remains usable. Treat this as an inconclusive wait and request
a regular screenshot for observation. A grid has no input coordinates.

## Offline tests

```bash
python -m pip install httpx pytest-asyncio
python -m pytest -q --asyncio-mode=auto service/tests
```

To include the Chromium storage-isolation test, install Playwright Chromium,
start the web preview and run the suite with
`MOBILEGYM_TEST_WEB_URL=http://127.0.0.1:4173`. The test launches its own
browser and exercises two simultaneous phones, reset and lease replacement.
