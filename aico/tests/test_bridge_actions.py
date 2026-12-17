import pytest

from bench_env.env.base import Action, ActionType

from aico.bridge.actions import action_to_dict, build_action


def test_build_action_returns_mobilegym_actions():
    action = build_action("tap", {"x": 250, "y": 750})

    assert isinstance(action, Action)
    assert action.action_type == ActionType.CLICK
    assert action.data == {"point": [250.0, 750.0]}
    assert action_to_dict(action) == {
        "action_type": "CLICK",
        "data": {"point": [250.0, 750.0]},
    }


@pytest.mark.parametrize(
    ("name", "payload", "expected_type", "expected_data"),
    [
        (
            "tap",
            {"x": 100, "y": 200, "count": 2},
            "DOUBLE_TAP",
            {"point": [100.0, 200.0]},
        ),
        (
            "tap",
            {"x": 100, "y": 200, "kind": "long_press", "duration_ms": 777},
            "LONG_PRESS",
            {"point": [100.0, 200.0], "duration": 777.0},
        ),
        (
            "swipe",
            {
                "start_x": 100,
                "start_y": 200,
                "end_x": 800,
                "end_y": 900,
                "duration_ms": 300,
                "steps": 5,
            },
            "SWIPE",
            {
                "point1": [100.0, 200.0],
                "point2": [800.0, 900.0],
                "duration": 300.0,
                "steps": 5,
            },
        ),
        (
            "drag",
            {"start_x": 200, "start_y": 300, "end_x": 700, "end_y": 600, "duration_ms": 900},
            "DRAG",
            {"point1": [200.0, 300.0], "point2": [700.0, 600.0], "duration": 900.0},
        ),
        ("type_text", {"text": "hello"}, "TYPE", {"value": "hello"}),
        ("key", {"key": "enter"}, "ENTER", {}),
        ("key", {"key": "home"}, "HOME", {}),
        ("key", {"key": "back"}, "BACK", {}),
        ("back", {}, "BACK", {}),
        ("home", {}, "HOME", {}),
        ("wait", {"duration_ms": 250}, "WAIT", {"value": 0.25}),
    ],
)
def test_build_action_converts_supported_tool_payloads(name, payload, expected_type, expected_data):
    action = action_to_dict(build_action(name, payload))

    assert action == {"action_type": expected_type, "data": expected_data}


def test_build_action_rejects_unknown_tool_name():
    with pytest.raises(ValueError, match="unsupported action"):
        build_action("pinch", {})


def test_type_action_includes_optional_point_and_clear():
    action = action_to_dict(build_action("type_text", {"value": "hello", "point": {"x": 1, "y": 2}, "clear": True}))

    assert action == {"action_type": "TYPE", "data": {"value": "hello", "point": [1.0, 2.0], "clear": True}}


def test_key_action_rejects_unsupported_keys():
    with pytest.raises(ValueError, match="unsupported key: volume_up"):
        build_action("key", {"key": "volume_up"})


@pytest.mark.parametrize("gesture,hold_key", [("swipe", "holdBeforeMs"), ("drag", "holdMs")])
async def test_motion_timing_reaches_browser_input(gesture, hold_key):
    from unittest.mock import AsyncMock

    from bench_env.env.mobile_gym import MobileGymEnv

    env = MobileGymEnv(url="http://localhost", delay_after_action=0, verbose=False)
    env._page = AsyncMock()
    env._page.evaluate.return_value = True
    env._get_observation = AsyncMock()
    await env.step(build_action(gesture, {
        "start": {"x": 10, "y": 20}, "end": {"x": 300, "y": 400},
        "duration_ms": 350, "steps": 6, "hold_before_ms": 80, "hold_after_ms": 160,
    }))

    _, args = env._page.evaluate.await_args.args
    assert args["kind"] == gesture
    assert args["opts"] == {"ms": 350, "steps": 6, hold_key: 80, "holdAfterMs": 160}
