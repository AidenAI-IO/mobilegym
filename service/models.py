"""Request and response types for the virtual phone API."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, field_validator

from bench_env.env import Action, ActionType


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


MAX_LEASE_SEC = 600


class Lease(RequestBody):
    ttl_sec: int = Field(default=MAX_LEASE_SEC, ge=1, le=MAX_LEASE_SEC)


class SessionInfo(BaseModel):
    id: str
    expires_at: datetime


class CreatedSession(SessionInfo):
    token: str


AppId = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")]
Coordinate = Annotated[float, Field(ge=0, le=1000, allow_inf_nan=False)]
Point = Annotated[list[Coordinate], Field(min_length=2, max_length=2)]


def whole_milliseconds(value):
    # JSON clients can serialize whole milliseconds as 450 or 450.0.
    return int(value) if isinstance(value, float) and value.is_integer() else value


Duration = Annotated[int, Field(ge=1, le=10000), BeforeValidator(whole_milliseconds)]


class Reset(RequestBody):
    app_ids: list[AppId] = Field(default_factory=list, max_length=100)


class TextFile(RequestBody):
    path: str = Field(pattern=r"^/sdcard/", max_length=1024)
    content: str = Field(max_length=1_000_000)
    mime_type: str = Field(default="text/plain", min_length=1, max_length=255)

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if any(part in {"", ".", ".."} for part in value.split("/")[2:]):
            raise ValueError("Expected a file under /sdcard/")
        return value


class StatePatch(RequestBody):
    apps: dict[AppId, dict[str, JsonValue]] = Field(default_factory=dict)
    os: dict[str, JsonValue] = Field(default_factory=dict)
    files: list[TextFile] = Field(default_factory=list, max_length=100)

    @field_validator("files")
    @classmethod
    def unique_files(cls, files: list[TextFile]) -> list[TextFile]:
        if len({item.path for item in files}) != len(files):
            raise ValueError("File paths must be unique")
        return files


class Clipboard(RequestBody):
    text: str = Field(max_length=1_000_000)


class KeyboardText(RequestBody):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=4096)


class KeyPress(RequestBody):
    type: Literal["press"]
    keys: list[str] = Field(min_length=1, max_length=4)

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, keys: list[str]) -> list[str]:
        modifiers = {"Control", "Alt", "Shift"}
        named = {
            "Enter", "Tab", "Space", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight",
            "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown",
        }
        for key in keys:
            if key not in modifiers | named and not (len(key) == 1 and key.isascii() and key.isprintable()):
                raise ValueError("Unknown key")
        if len(set(keys)) != len(keys) or sum(k not in modifiers for k in keys) != 1:
            raise ValueError("Provide one key with optional modifiers")
        return [k for k in keys if k in modifiers] + [k for k in keys if k not in modifiers]


class DismissPanel(RequestBody):
    type: Literal["dismiss_panel"]


class StartContact(RequestBody):
    type: Literal["drag_start"]
    point: Point
    activation: Point


class Contact(RequestBody):
    type: Literal["move", "drag_release"]
    point: Point


class CancelContact(RequestBody):
    type: Literal["cancel"]


PhoneInput = Annotated[
    KeyboardText | KeyPress | DismissPanel | StartContact | Contact | CancelContact, Field(discriminator="type")
]


class SystemKey(RequestBody):
    type: Literal["HOME", "BACK", "RECENT", "ENTER"]


class Tap(RequestBody):
    type: Literal["CLICK", "DOUBLE_TAP"]
    point: Point


class LongPress(RequestBody):
    type: Literal["LONG_PRESS"]
    point: Point
    duration: Duration = 800


class Motion(RequestBody):
    type: Literal["SWIPE", "DRAG"]
    point1: Point
    point2: Point
    duration: Duration = 400


class TextInput(RequestBody):
    type: Literal["TYPE"]
    value: str = Field(min_length=1, max_length=4096)
    point: Point | None = None
    clear: bool = False


class OpenApp(RequestBody):
    type: Literal["AWAKE"]
    value: AppId


PhoneAction = Annotated[
    SystemKey | Tap | LongPress | Motion | TextInput | OpenApp,
    Field(discriminator="type"),
]


def to_action(body: PhoneAction) -> Action:
    return Action(ActionType(body.type), body.model_dump(exclude={"type"}, exclude_none=True))
