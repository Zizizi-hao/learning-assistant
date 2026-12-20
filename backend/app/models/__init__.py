from datetime import UTC, datetime
from enum import StrEnum
import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ModelWrapValidatorHandler,
    PrivateAttr, StringConstraints, model_validator,
)

from app.config import WINDOW_AFTER_MS, WINDOW_BEFORE_MS, WINDOW_MAX_MS
from .mermaid import normalize_flowchart


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_timestamp(value: str) -> str:
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)", value
    ):
        raise ValueError("需要 UTC RFC 3339 时间")
    datetime.fromisoformat(value)
    return value


ID = Annotated[
    str,
    StringConstraints(pattern=r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"),
    AfterValidator(str.lower),
]
Millis = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
Timestamp = Annotated[str, AfterValidator(utc_timestamp)]
Nonempty = Annotated[str, StringConstraints(pattern=r"\S")]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
WindowMillis = Annotated[int, Field(ge=0, le=WINDOW_MAX_MS)]
AudioMode = Literal["system", "mic", "mix"]
DeviceKind = Literal["loopback", "mic"]
Capability = Literal["image", "json", "synthesis"]


class Resource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, serialize_by_alias=True)


class Problem(Resource):
    code: str
    message: str
    retryable: bool


class Device(Resource):
    id: str
    kind: DeviceKind
    label: str
    default: bool
    sample_rate: PositiveInt
    channels: PositiveInt

    @model_validator(mode="after")
    def check_id(self) -> Self:
        if not re.fullmatch(rf"{self.kind}:[0-9]+", self.id):
            raise ValueError("设备编号与类型不一致")
        return self


class Audio(Resource):
    mode: AudioMode
    loopback_id: Annotated[str, StringConstraints(pattern=r"^loopback:[0-9]+$")] | None
    mic_id: Annotated[str, StringConstraints(pattern=r"^mic:[0-9]+$")] | None

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        if (self.loopback_id is not None) != (self.mode in ("system", "mix")):
            raise ValueError("系统音频设备与采集模式不一致")
        if (self.mic_id is not None) != (self.mode in ("mic", "mix")):
            raise ValueError("麦克风设备与采集模式不一致")
        return self


class Window(Resource):
    before_ms: WindowMillis = WINDOW_BEFORE_MS
    after_ms: WindowMillis = WINDOW_AFTER_MS


class Monitor(Resource):
    name: str
    left: int
    top: int
    width: PositiveInt
    height: PositiveInt
    dpi_x: PositiveInt
    dpi_y: PositiveInt
    primary: bool


class Region(Resource):
    left: int
    top: int
    width: PositiveInt
    height: PositiveInt
    monitors: Annotated[list[Monitor], Field(min_length=1)]


class AutoCapture(Resource):
    enabled: bool = False
    region: Region | None = None
    state: Literal["disabled", "armed", "monitoring", "paused", "limit"] = "disabled"
    message: str | None = None


class Choice(Resource):
    id: Nonempty
    allow_send: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def check_consent(self) -> Self:
        if self.allow_send is not True:
            raise ValueError("选择 Agent 需要明确同意发送")
        return self


class Start(Resource):
    title: Title
    audio: Audio
    agent: Choice | None
    window: Window = Field(default_factory=Window)


class SessionState(StrEnum):
    RECORDING = "recording"
    STOPPING = "stopping"
    ENDED = "ended"
    INTERRUPTED = "interrupted"


class Session(Resource):
    id: ID
    title: Title
    audio: Audio
    agent: Choice | None
    window: Window
    state: Annotated[SessionState, Field(strict=False)]
    started_at: Timestamp
    end_ms: Millis | None
    error: Problem | None


class Segment(Resource):
    id: ID
    start_ms: Millis
    end_ms: Millis
    text: Nonempty
    lang: Literal["zh", "en", "mixed", "und"]
    source: AudioMode

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.start_ms >= self.end_ms:
            raise ValueError("转写段必须有正时长")
        return self


class Gap(Resource):
    start_ms: Millis
    end_ms: Millis
    source: DeviceKind
    reason: Nonempty

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.start_ms >= self.end_ms:
            raise ValueError("缺口必须有正时长")
        return self


class Context(Resource):
    start_ms: Millis
    end_ms: Millis
    segments: list[Segment]
    gaps: list[Gap]

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.start_ms > self.end_ms:
            raise ValueError("上下文时间范围无效")
        if self.start_ms == self.end_ms and (self.segments or self.gaps):
            raise ValueError("空窗口不能包含讲解或缺口")
        return self


class Part(Resource):
    name: Nonempty
    location: str
    function: str


class Relation(Resource):
    from_: Nonempty = Field(alias="from")
    to: Nonempty
    description: str


class Formula(Resource):
    latex: Nonempty
    explanation: str
    symbols: list[str]


class CodeBlock(Resource):
    language: str
    code: Nonempty
    explanation: str


class Analysis(Resource):
    kind: Literal["diagram", "formula", "code", "mixed", "other"]
    title: Nonempty
    summary: Nonempty
    parts: list[Part]
    relations: list[Relation]
    formulas: list[Formula]
    code_blocks: list[CodeBlock]
    context_link: str
    evidence_ids: list[ID]
    uncertainties: list[str]

    @model_validator(mode="after")
    def check_content(self) -> Self:
        present = {
            kind for kind, items in (
                ("diagram", self.parts), ("formula", self.formulas), ("code", self.code_blocks)
            ) if items
        }
        if (self.kind in ("diagram", "formula", "code") and self.kind not in present) or (
            self.kind == "mixed" and len(present) < 2
        ):
            raise ValueError("截图解析缺少对应类别的详细内容")
        parts = {part.name for part in self.parts}
        if any(relation.from_ not in parts or relation.to not in parts for relation in self.relations):
            raise ValueError("关系两端必须引用已定义的部件")
        return self

    def check_evidence(self, context: Context) -> None:
        if set(self.evidence_ids) - {segment.id for segment in context.segments}:
            raise ValueError("证据编号不属于截图上下文")


class CaptureState(StrEnum):
    SELECTING = "selecting"
    WAITING_CONTEXT = "waiting_context"
    ANALYZING = "analyzing"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    CANDIDATE = "candidate"
    DISMISSED = "dismissed"


class Capture(Resource):
    id: ID
    state: Annotated[CaptureState, Field(strict=False)]
    agent_id: str | None
    window: Window
    at_ms: Millis | None
    width: PositiveInt | None
    height: PositiveInt | None
    image_path: str | None
    image_url: str | None
    context: Context | None
    analysis: Analysis | None
    error: Problem | None
    source: Literal["manual", "auto"] = "manual"
    trigger: Literal["visual", "speech", "both"] | None = None
    trigger_reason: str | None = None

    @model_validator(mode="after")
    def check_image(self) -> Self:
        if self.source == "auto":
            if self.trigger is None or not self.trigger_reason or not self.trigger_reason.strip():
                raise ValueError("自动截图需要触发类型与原因")
        elif self.trigger is not None or self.trigger_reason is not None or self.state in (
            CaptureState.CANDIDATE, CaptureState.DISMISSED,
        ):
            raise ValueError("候选状态及触发信息仅属于自动截图")
        if self.state == CaptureState.CANDIDATE and (
            self.image_path is None or self.agent_id is not None or self.context is not None or self.analysis is not None
        ):
            raise ValueError("待决候选需要原图且不包含解析信息")
        if self.state == CaptureState.DISMISSED:
            if self.image_path is not None or self.image_url is not None:
                raise ValueError("已忽略截图不能保留图像路径")
            return self
        image_fields = (self.at_ms, self.width, self.height, self.image_path, self.image_url)
        if any(value is not None for value in image_fields):
            if any(value is None for value in image_fields):
                raise ValueError("截图元数据应一并提供")
            if self.image_path != f"images/{self.id}.png":
                raise ValueError("截图路径与资源编号不一致")
        if self.analysis is not None and self.context is not None:
            self.analysis.check_evidence(self.context)
        return self

    @property
    def exportable(self) -> bool:
        return self.image_path is not None and self.state in (CaptureState.READY, CaptureState.SKIPPED, CaptureState.FAILED)


class Warning(Resource):
    code: Literal[
        "AUDIO_GAP", "CAPTURE_INCOMPLETE", "MATERIAL_TRUNCATED", "SYNTHESIS_FAILED", "INTERRUPTED"
    ]
    message: str
    related_id: ID | None


class NoteState(StrEnum):
    IDLE = "idle"
    GENERATING = "generating"
    READY = "ready"
    FAILED = "failed"
    STALE = "stale"


class Note(Resource):
    state: Annotated[NoteState, Field(strict=False)]
    hash: Digest | None
    generated_at: Timestamp | None
    warnings: list[Warning]
    error: Problem | None

    @classmethod
    def idle(cls) -> "Note":
        return cls(state=NoteState.IDLE, hash=None, generated_at=None, warnings=[], error=None)


class Target(Resource):
    id: ID
    parent_title: str
    identity: Literal["user"]


class SyncState(StrEnum):
    QUEUED = "queued"
    CREATING = "creating"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"


class Sync(Resource):
    id: ID
    target_id: ID
    note_hash: Digest
    state: Annotated[SyncState, Field(strict=False)]
    url: str | None
    error: Problem | None


class Snapshot(Resource):
    session: Session
    seq: Millis
    elapsed_ms: Millis
    segments: list[Segment]
    gaps: list[Gap]
    captures: list[Capture]
    note: Note
    syncs: list[Sync]


class AgentStatus(StrEnum):
    MISSING = "missing"
    DETECTED = "detected"
    READY = "ready"
    UNAVAILABLE = "unavailable"


class Agent(Resource):
    id: Nonempty
    label: str
    status: Annotated[AgentStatus, Field(strict=False)]
    version: str | None
    capabilities: list[Capability]
    reason: str | None


class CardMaterial(Resource):
    at_ms: Millis
    analysis: Analysis | None


class Material(Resource):
    title: str
    segments: list[Segment]
    cards: list[CardMaterial]


class AgentRequest(Resource):
    request_id: ID
    task: Literal["screenshot", "synthesis"]
    image_path: str | None
    context: Context | None
    material: Material | None
    timeout_ms: PositiveInt

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        if self.task == "screenshot":
            if not self.image_path or self.context is None or self.material is not None:
                raise ValueError("截图解析需要图像和讲解上下文")
        elif self.material is None or self.image_path is not None or self.context is not None:
            raise ValueError("笔记汇总仅接收课程材料")
        return self


class LegacySynthesis(Resource):
    summary: str
    key_points: list[str]
    questions: list[str]


def _nonblank_items(value: object) -> object:
    if isinstance(value, list):
        return [item for item in value if not isinstance(item, str) or item.strip()]
    return value


SynthesisPoint = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Conclusion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class SynthesisSection(Resource):
    topic: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    points: Annotated[list[SynthesisPoint], Field(min_length=1, max_length=5), BeforeValidator(_nonblank_items)]


class Synthesis(LegacySynthesis):
    summary: Annotated[str, StringConstraints(max_length=200)]
    key_points: Annotated[list[SynthesisPoint], Field(max_length=8), BeforeValidator(_nonblank_items)]
    questions: Annotated[list[SynthesisPoint], Field(max_length=5), BeforeValidator(_nonblank_items)]
    core_conclusions: Annotated[list[Conclusion], Field(max_length=3), BeforeValidator(_nonblank_items)] = Field(default_factory=list)
    sections: Annotated[list[SynthesisSection], Field(max_length=6)] = Field(default_factory=list)
    flowchart_mermaid: Annotated[str, StringConstraints(max_length=1000)] = ""
    _invalid_flowchart: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def isolate_flowchart(cls, value: object, handler: ModelWrapValidatorHandler[Self]) -> Self:
        if not isinstance(value, dict) or "flowchart_mermaid" not in value:
            return handler(value)
        diagram = normalize_flowchart(value["flowchart_mermaid"])
        result = handler({**value, "flowchart_mermaid": diagram or ""})
        result._invalid_flowchart = diagram is None
        return result

    @property
    def invalid_flowchart(self) -> bool:
        return self._invalid_flowchart


class Entry(Resource):
    at_ms: Millis
    time: str
    anchor: str
    kind: Literal["segment", "capture"]
    segment: Segment | None
    capture: Capture | None


class NoteContent(Resource):
    session: Session
    timeline: list[Entry]
    segments: list[Segment]
    captures: list[Capture]
    warnings: list[Warning]


class LegacyNoteDocument(NoteContent, LegacySynthesis):
    pass


class NoteDocument(NoteContent, Synthesis):
    pass


class Clock(Resource):
    elapsed_ms: Millis
    finalized_ms: Millis
    queue_ms: Millis


EventType = Literal[
    "session.updated", "audio.gap", "transcript.partial", "transcript.final",
    "capture.updated", "note.updated", "sync.updated", "clock", "auto_capture.updated",
]
EVENT_MODELS = {
    "session.updated": Session,
    "audio.gap": Gap,
    "transcript.partial": Segment,
    "transcript.final": Segment,
    "capture.updated": Capture,
    "note.updated": Note,
    "sync.updated": Sync,
    "clock": Clock,
    "auto_capture.updated": AutoCapture,
}
TEMPORARY_EVENTS = frozenset(("clock", "transcript.partial", "auto_capture.updated"))


class Event(Resource):
    session_id: ID
    seq: PositiveInt | None
    type: EventType
    at_ms: Millis
    data: Session | Gap | Segment | Capture | Note | Sync | Clock | AutoCapture

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if (self.seq is None) != (self.type in TEMPORARY_EVENTS):
            raise ValueError("事件序号与事件类型不一致")
        if not isinstance(self.data, EVENT_MODELS[self.type]):
            raise ValueError("事件数据与事件类型不一致")
        if isinstance(self.data, Session) and self.data.id != self.session_id:
            raise ValueError("会话事件与会话编号不一致")
        return self
