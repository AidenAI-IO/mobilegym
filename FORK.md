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
python -m pytest bench_env/tests aico/tests -m "not live" -c bench_env/tests/pytest.ini --rootdir .
```

Merge the pull request with a merge commit, not a squash, so later syncs keep
the shared history.

## Fork changes

| Change | Files |
| --- | --- |
| Reset shares one deadline across `resetState`, navigation, readiness and app data loading; an explicit empty `app_ids` list skips eager loading; timeouts report the phase that stalled | `bench_env/env/mobile_gym.py`, `os/data/selectAppDataLoaders.ts`, `os/OSContext.tsx` |
| Android fling inertia for swipe release | `os/androidFling.ts`, `os/simInput.ts` |
| Swipe and drag support configurable step count and dwell times | `os/simInput.ts`, `bench_env/env/mobile_gym.py`, `aico/` |
| ScrollLab app with fixed scroll targets for scroll regression suites | `apps/ScrollLab/` |
| Queued broadcasts skip receivers that unregistered before delivery, so a torn-down WMR widget cannot restart its render loop | `os/BroadcastBus.ts` |
| Control center connectivity tiles are module-level components, so clock ticks no longer remount them | `os/components/SystemShade.tsx` |
| Run provenance pins every diff formatting option and resolves HEAD once for both the patch and `git_commit` | `bench_env/version.py` |
| Reset rebuilds the page once after a Playwright page, target or browser crash instead of retrying navigation on the dead page | `bench_env/env/mobile_gym.py` |
| Optional step completion callback records actions before observation capture | `bench_env/env/mobile_gym.py` |
| Aico environment bridge, simulated Aico App and bridge launcher ([`aico/README.md`](aico/README.md)) | `aico/` |

Fork changes are maintained here and are not proposed upstream. Keep this
table current: add a row when a fork change lands, and remove it once
upstream ships an equivalent change.

## Fork CI

[`Aico bridge`](.github/workflows/aico-bridge.yml) runs the offline bridge and
browser reset recovery tests on pull requests into `main` and pushes to `main`
that change `aico/`, `bench_env/` or the workflow itself.

## Disabled upstream workflows

`Sync main into demo` (`.github/workflows/sync-main-into-demo.yml`) maintains
upstream's `demo` branch, which the fork does not use. It is disabled in the
repository's Actions settings rather than deleted, so upstream changes to the
file still merge cleanly. Re-enable it with
`gh workflow enable "Sync main into demo" -R AidenAI-IO/mobilegym`.
