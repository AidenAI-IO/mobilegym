import asyncio

from aico import start_simulator


class FakeEnv:
    instances: list["FakeEnv"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls: list[tuple[str, object]] = []
        FakeEnv.instances.append(self)

    async def start(self):
        self.calls.append(("start", None))
        return self

    async def reset(self, app_ids=None):
        self.calls.append(("reset", app_ids))


def test_create_mobilegym_env_starts_and_resets_without_preloading(monkeypatch):
    FakeEnv.instances = []
    monkeypatch.setattr(start_simulator, "MobileGymEnv", FakeEnv)

    env = asyncio.run(start_simulator.create_mobilegym_env("http://simulator", headless=True))

    assert env is FakeEnv.instances[0]
    assert env.kwargs["url"] == "http://simulator"
    assert env.kwargs["headless"] is True
    assert env.kwargs["coord_space"] == "norm_0_1000"
    assert env.calls == [("start", None), ("reset", [])]


def test_single_env_does_not_create_a_pool(monkeypatch):
    FakeEnv.instances = []
    monkeypatch.setattr(start_simulator, "MobileGymEnv", FakeEnv)

    def no_pool(**_kwargs):
        raise AssertionError("a single env must not create an EnvPool")

    monkeypatch.setattr(start_simulator, "EnvPool", no_pool)

    pool, envs = asyncio.run(start_simulator.create_mobilegym_env_pool("http://simulator", headless=True, n=1))

    assert pool is None
    assert envs == FakeEnv.instances


def test_create_mobilegym_env_pool_uses_envpool(monkeypatch):
    captured = {}

    class FakePool:
        def __init__(self, **kwargs):
            captured["pool_kwargs"] = kwargs
            self.envs = [FakeEnv(), FakeEnv()]

        async def __aenter__(self):
            captured["entered"] = True
            return self

    monkeypatch.setattr(start_simulator, "EnvPool", FakePool)

    pool, envs = asyncio.run(
        start_simulator.create_mobilegym_env_pool(
            "http://simulator",
            headless=True,
            n=2,
            isolation="contexts",
            num_browsers=1,
        )
    )

    assert pool is not None
    assert len(envs) == 2
    assert all(env.calls == [("reset", [])] for env in envs)
    assert captured["entered"] is True
    assert captured["pool_kwargs"]["n"] == 2
    assert captured["pool_kwargs"]["isolation"] == "contexts"
    assert captured["pool_kwargs"]["num_browsers"] == 1
    assert captured["pool_kwargs"]["coord_space"] == "norm_0_1000"


def test_bridge_request_timeout_default_covers_mobilegym_reset_retries():
    args = start_simulator.build_parser().parse_args([])

    assert args.bridge_request_timeout_sec >= 180
