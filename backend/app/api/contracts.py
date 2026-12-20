from typing import Literal, Self

from pydantic import model_validator
from starlette.responses import JSONResponse

from app.models import Audio, Choice, Digest, ID, Problem, Resource, Start, Window


def _check_window(value):
    if isinstance(value, dict) and isinstance(value.get("window"), dict):
        if set(value["window"]) != {"before_ms", "after_ms"}:
            raise ValueError("窗口需要同时提供前后两段时长")
    return value


class StartRequest(Start):
    _window_fields = model_validator(mode="before")(_check_window)


class Patch(Resource):
    audio: Audio | None = None
    agent: Choice | None = None
    window: Window | None = None
    _window_fields = model_validator(mode="before")(_check_window)

    @model_validator(mode="after")
    def supplied(self) -> Self:
        if not self.model_fields_set or any(
            name in self.model_fields_set and getattr(self, name) is None for name in ("audio", "window")
        ):
            raise ValueError("请提供有效的音源、Agent 或窗口更改")
        return self


class Empty(Resource):
    pass


class Analyze(Resource):
    agent: Choice


class AcceptCapture(Resource):
    agent: Choice | None


class AutoCaptureRequest(Resource):
    enabled: bool


class Generate(Resource):
    agent: Choice | None


class SyncRequest(Resource):
    target_id: ID
    note_hash: Digest


class TargetRequest(Resource):
    parent: str
    space_id: str | None = None

    @model_validator(mode="after")
    def check_space(self) -> Self:
        if "space_id" in self.model_fields_set and self.space_id is None:
            raise ValueError("指定空间编号时须提供字符串")
        return self


class Health(Resource):
    version: Literal["1"] = "1"
    asr: Literal["ready", "loading", "failed"]
    model: str
    device: Literal["cuda"] = "cuda"
    lark_available: bool
    error: Problem | None


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.problem = Problem(code=code, message=message, retryable=retryable)


def not_found() -> APIError:
    return APIError(404, "NOT_FOUND", "找不到该课程资源。")


def conflict(message: str = "课程当前状态不支持该操作。") -> APIError:
    return APIError(409, "STATE_CONFLICT", message, True)


def problem_response(error: APIError) -> JSONResponse:
    return JSONResponse(
        {"error": error.problem.model_dump(mode="json")}, status_code=error.status,
        headers={"Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"},
    )
