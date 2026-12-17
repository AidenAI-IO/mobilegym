#!/usr/bin/env python3
"""Start MobileGym environments behind the Aico environment bridge.

The bridge exposes the Environment Bridge Protocol over HTTP so an Aico Agent
daemon and the benchmark runner can drive the simulator. It does not use
MobileGym's own runner or agent registration.

Run from the repository root while the web simulator is being served:

    python -m aico.start_simulator --env-url http://localhost:4173 --bridge-port 8888
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from bench_env.env import EnvPool, MobileGymEnv

from aico.bridge.episode import BridgeEpisodeState, BridgeTaskRouter
from aico.bridge.server import BridgeServer

DEFAULT_ENV_URL = "http://localhost:4173"
DEFAULT_BRIDGE_REQUEST_TIMEOUT_SEC = 180
COORD_SPACE = "norm_0_1000"
DELAY_AFTER_ACTION_SEC = 1.0
logger = logging.getLogger(__name__)


class SimulatorError(RuntimeError):
    pass


async def create_mobilegym_env(env_url: str, headless: bool) -> MobileGymEnv:
    """Start one MobileGym environment and bring it to its initial state."""
    env = MobileGymEnv(
        url=env_url,
        headless=headless,
        coord_space=COORD_SPACE,
        delay_after_action=DELAY_AFTER_ACTION_SEC,
        verbose=True,
        viewport_size=(360, 800),
        physical_size=(1080, 2400),
        device_scale_factor=3,
    )
    try:
        await env.start()
        await env.reset(app_ids=[])
    except BaseException:
        await env.close()
        raise
    return env


async def create_mobilegym_env_pool(
    env_url: str,
    headless: bool,
    n: int,
    isolation: str = "pages",
    num_browsers: int = 0,
) -> tuple[EnvPool | None, list[MobileGymEnv]]:
    """Start ``n`` environments; a pool is created only when ``n`` > 1."""
    if n <= 1:
        return None, [await create_mobilegym_env(env_url, headless=headless)]

    pool = EnvPool(
        url=env_url,
        n=n,
        isolation=isolation,
        num_browsers=num_browsers,
        headless=headless,
        coord_space=COORD_SPACE,
        delay_after_action=DELAY_AFTER_ACTION_SEC,
        verbose=True,
    )
    try:
        await pool.__aenter__()
        envs = list(pool.envs)
        for env in envs:
            await env.reset(app_ids=[])
    except BaseException:
        # EnvPool can acquire browsers before __aenter__ completes.
        await pool.__aexit__(*sys.exc_info())
        raise
    return pool, envs


async def run_simulator(args: argparse.Namespace) -> int:
    """Run MobileGym environments behind the bridge until a stop signal arrives."""
    if args.parallel_envs < 1:
        raise SimulatorError("--parallel-envs must be positive")
    if args.bridge_request_timeout_sec <= 0:
        raise SimulatorError("--bridge-request-timeout-sec must be positive")

    print("Creating MobileGym simulator environment...", flush=True)
    print(f"  Simulator URL: {args.env_url}", flush=True)
    print(f"  Headless: {args.headless}", flush=True)
    print(f"  Parallel envs: {args.parallel_envs}", flush=True)

    env_pool, envs = await create_mobilegym_env_pool(
        env_url=args.env_url,
        headless=args.headless,
        n=args.parallel_envs,
        isolation=args.env_isolation,
        num_browsers=args.env_browsers,
    )
    async with AsyncExitStack() as cleanup:
        if env_pool is not None:
            cleanup.push_async_exit(env_pool)
        else:
            for env in envs:
                cleanup.push_async_callback(env.close)
        print(f"MobileGym environment(s) created: {len(envs)}", flush=True)
        await _serve_bridge(args, envs)
    print("MobileGym environment(s) stopped", flush=True)
    return 0


async def _serve_bridge(args: argparse.Namespace, envs: list[MobileGymEnv]) -> None:
    owner_loop = asyncio.get_running_loop()
    bridge_states = [BridgeEpisodeState(env, owner_loop) for env in envs]
    bridge_state: BridgeEpisodeState | BridgeTaskRouter = (
        bridge_states[0] if len(bridge_states) == 1 else BridgeTaskRouter(bridge_states)
    )
    bridge = BridgeServer(
        bridge_state,
        host=args.bridge_host,
        port=args.bridge_port,
        public_host=args.bridge_public_host or None,
        request_timeout_sec=args.bridge_request_timeout_sec,
        default_aico_app=args.default_aico_app,
    )
    try:
        bridge_url = bridge.start()
        print(f"Bridge server started at {bridge_url}", flush=True)

        if args.bridge_url_file:
            url_file = Path(args.bridge_url_file)
            url_file.parent.mkdir(parents=True, exist_ok=True)
            url_file.write_text(bridge_url)
            print(f"Bridge URL written to {args.bridge_url_file}", flush=True)

        print(f"MobileGym bridge ready: {bridge_url} (health: {bridge_url}/health)", flush=True)

        stop_event = asyncio.Event()

        def request_stop(*_: Any) -> None:
            print("Received shutdown signal, stopping...", flush=True)
            owner_loop.call_soon_threadsafe(stop_event.set)

        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)

        await stop_event.wait()
    finally:
        bridge.stop()
        print("Bridge stopped", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start MobileGym environments behind the Aico environment bridge.",
    )

    mobilegym = parser.add_argument_group("MobileGym simulator")
    mobilegym.add_argument(
        "--env-url",
        default=os.getenv("MOBILEGYM_ENV_URL", DEFAULT_ENV_URL),
        help=f"MobileGym web simulator URL (default: {DEFAULT_ENV_URL})",
    )
    mobilegym.add_argument(
        "--headless",
        action="store_true",
        help="Run browser in headless mode",
    )
    mobilegym.add_argument(
        "--parallel-envs",
        type=int,
        default=int(os.getenv("MOBILEGYM_PARALLEL_ENVS", "1")),
        help="Number of MobileGym envs behind one bridge (default: 1)",
    )
    mobilegym.add_argument(
        "--env-isolation",
        default=os.getenv("MOBILEGYM_ENV_ISOLATION", "pages"),
        choices=["pages", "contexts", "browsers"],
        help="EnvPool isolation mode when --parallel-envs > 1 (default: pages)",
    )
    mobilegym.add_argument(
        "--env-browsers",
        type=int,
        default=int(os.getenv("MOBILEGYM_ENV_BROWSERS", "0")),
        help="Browser process count for EnvPool when --parallel-envs > 1 (default: auto)",
    )

    bridge = parser.add_argument_group("Bridge server")
    bridge.add_argument(
        "--bridge-host",
        default=os.getenv("AICO_BRIDGE_BIND_HOST", "127.0.0.1"),
        help="Bridge server bind host (default: 127.0.0.1)",
    )
    bridge.add_argument(
        "--bridge-port",
        type=int,
        default=int(os.getenv("AICO_BRIDGE_PORT", "0")),
        help="Bridge server port (default: auto-assign)",
    )
    bridge.add_argument(
        "--bridge-public-host",
        default=os.getenv("AICO_BRIDGE_PUBLIC_HOST"),
        help="Bridge server public hostname (for Docker networking)",
    )
    bridge.add_argument(
        "--bridge-url-file",
        type=Path,
        help="Write bridge URL to this file",
    )
    bridge.add_argument(
        "--bridge-request-timeout-sec",
        type=float,
        default=DEFAULT_BRIDGE_REQUEST_TIMEOUT_SEC,
        help=f"Bridge request timeout in seconds (default: {DEFAULT_BRIDGE_REQUEST_TIMEOUT_SEC})",
    )
    bridge.add_argument(
        "--default-aico-app",
        action="store_true",
        help="Enable an active simulated Aico App in every episode unless task setup overrides it.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(run_simulator(args))
    except SimulatorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
