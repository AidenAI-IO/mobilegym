# Aico Environment Bridge

This package runs MobileGym behind the
[Environment Bridge Protocol](https://github.com/AidenAI-IO/aico-link/blob/main/benchmark/environment_bridge.md)
so that the Aico Agent daemon and the Aico benchmark runner can drive the
simulator over HTTP. It also plays the Aico App's side of the Phone Bridge
protocol with a simulated app.

It lives in the AidenAI-IO fork only; see [`FORK.md`](../FORK.md).

## Layout

| Path | Contents |
| --- | --- |
| `bridge/` | HTTP server, task routing, episode state, action conversion, simulated Aico App, Phone Bridge WebSocket relay, and the unified tools API ([`TOOLS_API.md`](bridge/TOOLS_API.md)) |
| `protocol/` | Environment Bridge helpers shared with aico-link: MNK request execution, screenshot quality, setup token idempotency |
| `start_simulator.py` | Starts one or more `MobileGymEnv`s and the bridge in front of them |
| `tests/` | Offline tests; they use fake environments and need no browser |

## Run

Build and serve the web simulator, then start the bridge from the repository
root:

```bash
npm ci --include=optional
npm run build
npm run preview -- --host 127.0.0.1 --port 4173 &

pip install -r bench_env/requirements.txt requests
playwright install chromium
python -m aico.start_simulator \
  --env-url http://127.0.0.1:4173 \
  --bridge-port 8888 \
  --parallel-envs 2 \
  --headless
```

`--parallel-envs` sets how many environments sit behind one bridge; requests
are routed by the `benchmark-task-id` header. `--default-aico-app` gives every
route an active simulated Aico App unless its setup overrides it.

Point an Agent daemon at the bridge with
`--environment-bridge-mode --environment-bridge-endpoint http://<host>:8888`.

## Test

```bash
pip install -r bench_env/requirements.txt requests pytest pytest-asyncio
python -m pytest -c bench_env/tests/pytest.ini --rootdir . aico/tests bench_env/tests/common/test_reset_recovery.py
```
