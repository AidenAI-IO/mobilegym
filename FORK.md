# AidenAI-IO MobileGym Fork

This repository is the AidenAI-IO fork of
[Purewhiter/mobilegym](https://github.com/Purewhiter/mobilegym). It hosts the
simulator that Aico benchmarks and product demos run against, together with
the changes Aico needs on top of upstream.

Fork-specific documentation lives in this file so that upstream syncs do not
conflict with upstream's `README.md`.

## Branches

- `main` is upstream `main` plus the fork changes listed below. Deployments
  and the Aico benchmark use it.
- Feature and fix branches start from `main` and merge back through pull
  requests.

## Device server evaluation

`integration/device-server` combines fork main at `dc3cae35`, upstream
`feat/device-server` at `1d4881ee`, browser recovery (#7) and phone leases (#8).
It is an evaluation branch. Keep deployments pinned to their existing versions
until the [score-affecting changes](CHANGELOG.md) have been evaluated with
matching data and repeat runs.

The [virtual phone API](service/README.md) allocates Chromium instances and
serves actions and screenshots. Upstream owns device state, files and catalogs.
The caller owns task routing, scoring and its Environment Bridge. ScrollLab
keeps scroll evidence in the page registry so a fling never queues device
writes per frame. A reset clears that evidence.

## Syncing upstream

Sync at least once a month, and before every service release.

```bash
git remote add upstream https://github.com/Purewhiter/mobilegym.git  # once

git fetch origin main &&
  git fetch upstream main &&
  git checkout -b "chore/sync-upstream-$(date +%Y%m%d-%H%M)" origin/main &&
  git merge --no-ff upstream/main
```

Fetch `origin` as well as `upstream`, so the sync branch includes the latest
fork commits and the validation covers them together with upstream. The steps
are chained so that a failed fetch or checkout stops the sync instead of
branching from a stale `origin/main` or merging into the current branch.

Validate the merge before opening the pull request:

```bash
npm ci --include=optional
npm run build
npx vitest run
pip install -r bench_env/requirements.txt requests pytest-asyncio flaky
pytest bench_env/tests -m "not live" -c bench_env/tests/pytest.ini --rootdir .
```

Merge the pull request with a merge commit, not a squash, so later syncs keep
the shared history.

## Fork changes

| Change | Files |
| --- | --- |
| Reset shares one deadline across state clearing, navigation, readiness and app data loading. Retries clear device state again after navigation. | `bench_env/env/mobile_gym.py`, `os/data/selectAppDataLoaders.ts`, `os/sim/simApi.ts` |
| Reset rebuilds a crashed page once within the original timeout. It reuses a connected browser and replaces a disconnected one. | `bench_env/env/mobile_gym.py`, `bench_env/tests/common/test_reset_recovery.py` |
| Android fling inertia for ordinary swipes. Clock wheels opt into upstream step-based inertia before snapping. | `os/androidFling.ts`, `os/simInput.ts`, `system/Clock/components/WheelColumn.tsx` |
| ScrollLab app with fixed scroll targets for scroll regression suites and native app launch | `apps/ScrollLab/`, `bench_env/env/mobile_gym.py` |
| Queued broadcasts skip receivers that unregistered before delivery, so a torn-down WMR widget cannot restart its render loop | `os/BroadcastBus.ts` |
| Control center connectivity tiles are module-level components, so clock ticks no longer remount them | `os/components/SystemShade.tsx` |
| [Virtual phone API](service/README.md) for isolated browser sessions, screen capture and actions | `service/`, `.github/workflows/phone-service.yml` |
| Run provenance pins every diff formatting option and resolves HEAD once for both the patch and `git_commit` | `bench_env/version.py` |

Fork changes are maintained here and are not proposed upstream. Keep this
table current: add a row when a fork change lands, and remove it once
upstream ships an equivalent change.

## Disabled upstream workflows

`Sync main into demo` (`.github/workflows/sync-main-into-demo.yml`) maintains
upstream's `demo` branch, which the fork does not use. It is disabled in the
repository's Actions settings rather than deleted, so upstream changes to the
file still merge cleanly. Re-enable it with
`gh workflow enable "Sync main into demo" -R AidenAI-IO/mobilegym`.
