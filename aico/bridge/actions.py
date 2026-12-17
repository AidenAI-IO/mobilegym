from __future__ import annotations

from typing import Any

from bench_env.env.base import Action, ActionType

from aico.protocol.mnk_provider import motion_timing


def build_action(name: str, payload: dict[str, Any]) -> Action:
    action_name = name.strip().lower()
    if action_name == "tap":
        return _tap_action(payload)
    if action_name == "swipe":
        return _make_action("SWIPE", _motion_payload(payload))
    if action_name == "drag":
        return _make_action("DRAG", _motion_payload(payload))
    if action_name == "type_text":
        text = str(payload.get("text", payload.get("value", "")))
        data: dict[str, Any] = {"value": text}
        if "point" in payload or ("x" in payload and "y" in payload):
            data["point"] = _point(payload)
        if "clear" in payload:
            data["clear"] = payload["clear"]
        return _make_action("TYPE", data)
    if action_name == "key":
        return _key_action(payload)
    if action_name == "back":
        return _make_action("BACK", {})
    if action_name == "home":
        return _make_action("HOME", {})
    if action_name == "wait":
        return _make_action("WAIT", {"value": _duration_seconds(payload)})
    raise ValueError(f"unsupported action: {name}")


def action_to_dict(action: Any) -> dict[str, Any]:
    action_type = getattr(action, "action_type", getattr(action, "type", None))
    data = getattr(action, "data", getattr(action, "params", {}))
    return {"action_type": _action_type_name(action_type), "data": dict(data or {})}


def _make_action(type_name: str, data: dict[str, Any]) -> Action:
    return Action(action_type=ActionType[type_name], data=data)


def _tap_action(payload: dict[str, Any]) -> Action:
    point = _point(payload)
    kind = str(payload.get("kind", payload.get("type", ""))).strip().lower()
    if kind == "long_press":
        return _make_action(
            "LONG_PRESS",
            {"point": point, "duration": _duration_milliseconds(payload, ms_keys=("duration_ms", "hold_ms"))},
        )
    if int(payload.get("count", 1) or 1) == 2:
        return _make_action("DOUBLE_TAP", {"point": point})
    return _make_action("CLICK", {"point": point})


def _key_action(payload: dict[str, Any]) -> Action:
    key = str(payload.get("key", "")).strip()
    alias = key.lower().replace("_", "-")
    if alias in {"enter", "return"}:
        return _make_action("ENTER", {})
    if alias in {"home", "go-home"}:
        return _make_action("HOME", {})
    if alias in {"back", "escape", "esc"}:
        return _make_action("BACK", {})

    raise ValueError(f"unsupported key: {key}")


def _point(payload: dict[str, Any]) -> list[float]:
    if not isinstance(payload, dict):
        raise ValueError("point must have x and y coordinates")
    point = payload.get("point", payload)
    try:
        return [float(point["x"]), float(point["y"])]
    except (KeyError, TypeError, ValueError, OverflowError) as e:
        raise ValueError(f"Invalid point coordinates: {e}") from e


def _motion_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if "point1" in payload or "point2" in payload:
        point1 = _point(payload.get("point1", {}))
        point2 = _point(payload.get("point2", {}))
    elif "start_x" in payload or "end_x" in payload:
        point1 = _point({"x": payload.get("start_x"), "y": payload.get("start_y")})
        point2 = _point({"x": payload.get("end_x"), "y": payload.get("end_y")})
    else:
        point1 = _point(payload.get("start", {}))
        point2 = _point(payload.get("end", {}))
    return {
        "point1": point1, "point2": point2, "duration": _duration_milliseconds(payload),
        **motion_timing(payload),
    }


def _duration_seconds(payload: dict[str, Any], ms_keys: tuple[str, ...] = ("duration_ms",)) -> float:
    if "duration" in payload:
        return float(payload["duration"])
    if "value" in payload:
        return float(payload["value"])
    for key in ms_keys:
        if key in payload:
            return float(payload[key]) / 1000
    return 0.0


def _duration_milliseconds(payload: dict[str, Any], ms_keys: tuple[str, ...] = ("duration_ms",)) -> float:
    if "duration" in payload:
        return float(payload["duration"])
    if "value" in payload:
        return float(payload["value"])
    for key in ms_keys:
        if key in payload:
            return float(payload[key])
    return 0.0


def _action_type_name(action_type: Any) -> str:
    if hasattr(action_type, "name"):
        return str(action_type.name)
    if hasattr(action_type, "value"):
        return str(action_type.value)
    return str(action_type)
