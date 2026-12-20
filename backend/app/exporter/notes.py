from dataclasses import dataclass
import html
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.config import REPO_ROOT
from app.models import CaptureState, Entry, LegacyNoteDocument, NoteDocument, Snapshot, Synthesis, Warning
from app.models.mermaid import FLOWCHART_WARNING, normalize_flowchart
from app.storage import atomic_write, note_digest, session_dir

_PLAIN_FIELDS = frozenset((
    "title", "summary", "text", "message", "name", "location", "function", "from", "to",
    "description", "explanation", "context_link", "reason", "key_points", "questions",
    "symbols", "uncertainties", "topic", "points", "core_conclusions",
))
_SINGLE_LINE = frozenset(("title", "topic", "points", "core_conclusions", "key_points", "questions"))
_NEW_SYNTHESIS_FIELDS = Synthesis.model_fields.keys() - LegacyNoteDocument.model_fields.keys()
_MARKDOWN = re.compile(r"([\\`*_\[\]#!~])")
_TRANSCRIPT_BLOCK = re.compile(
    r"^(?:=+[ \t]*$|-[ \t-]*$"
    r"|[+-](?:[ \t]|$)|[0-9]{1,9}[.)](?:[ \t]|$)"
    r"|\|?[ \t]*:?-+:?(?:[ \t]*\|[ \t]*:?-+:?)*[ \t]*\|?[ \t]*$)"
)


def _escape_transcript_blocks(text: str) -> str:
    lines = re.split(r"(\r\n|\r|\n)", text)
    # The template starts the first line after the language and source label.
    for index in range(2, len(lines), 2):
        line = lines[index]
        content = line.lstrip(" \t")
        if not content:
            continue
        indent = line[:len(line) - len(content)]
        indented_code = len(indent) >= 4 or "\t" in indent
        # Character references preserve the text without starting a Markdown block.
        if content.startswith("$$"):
            content = content.replace("$", "&#36;")
        elif not indented_code and _TRANSCRIPT_BLOCK.match(content):
            content = f"&#{ord(content[0])};{content[1:]}"
        if indented_code:
            indent = f"&#{ord(indent[0])};{indent[1:]}"
        lines[index] = indent + content
    return "".join(lines)


def _render_data(value, key=""):
    if isinstance(value, dict):
        return {field: _render_data(item, field) for field, item in value.items()}
    if isinstance(value, list):
        return [_render_data(item, key) for item in value]
    if isinstance(value, str):
        if key == "language":
            return value if re.fullmatch(r"[a-zA-Z0-9_+#.-]{1,32}", value) else ""
        if key in _PLAIN_FIELDS:
            text = _MARKDOWN.sub(r"\\\1", html.escape(value, quote=False))
            if key == "text":
                return _escape_transcript_blocks(text)
            return " ".join(text.splitlines()) if key in _SINGLE_LINE else text
    return value


def time_label(at_ms: int) -> str:
    seconds, millis = divmod(at_ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


def screenshot_time_label(at_ms: int) -> str:
    minutes, seconds = divmod(at_ms // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    time = f"{minutes:02}:{seconds:02}"
    return f"{hours:02}:{time}" if hours else time


def build_document(snapshot: Snapshot, synthesis: Synthesis, warnings: list[Warning]) -> NoteDocument:
    pictures = [capture for capture in snapshot.captures if capture.exportable]
    entries = [
        Entry(at_ms=segment.start_ms, time=time_label(segment.start_ms), anchor=f"item-segment-{segment.id}",
              kind="segment", segment=segment, capture=None)
        for segment in snapshot.segments
    ] + [
        Entry(at_ms=capture.at_ms, time=screenshot_time_label(capture.at_ms), anchor=f"item-capture-{capture.id}",
              kind="capture", segment=None, capture=capture)
        for capture in pictures
    ]
    entries.sort(key=lambda entry: (entry.at_ms, entry.kind == "capture", entry.anchor))
    fields = synthesis.model_dump()
    if synthesis.invalid_flowchart:
        fields["flowchart_mermaid"] = None
    return NoteDocument(
        session=snapshot.session, timeline=entries, segments=snapshot.segments,
        captures=pictures, warnings=warnings, **fields,
    )


def referenced_images(document: NoteDocument, root: Path) -> list[Path]:
    resolved_root = root.resolve()
    found = []
    for capture in document.captures:
        if not capture.exportable:
            continue
        if capture.image_path != f"images/{capture.id}.png":
            raise ValueError("截图路径不符合课程资源约定")
        path = root / capture.image_path
        if not path.resolve().is_relative_to(resolved_root) or not path.is_file():
            raise ValueError("笔记引用的截图无法读取")
        found.append(path)
    return sorted(set(found))


def accepted_document(document: NoteDocument) -> NoteDocument:
    hidden = {
        capture.id for capture in document.captures
        if capture.state in (CaptureState.CANDIDATE, CaptureState.DISMISSED)
    }
    hidden.update(
        entry.capture.id for entry in document.timeline
        if entry.capture and entry.capture.state in (CaptureState.CANDIDATE, CaptureState.DISMISSED)
    )
    return document.model_copy(update={
        "captures": [capture for capture in document.captures if capture.exportable and capture.id not in hidden],
        "timeline": [entry for entry in document.timeline
                     if not entry.capture or (entry.capture.exportable and entry.capture.id not in hidden)],
        "warnings": [warning for warning in document.warnings if warning.related_id not in hidden],
    })


@dataclass(frozen=True, slots=True)
class SavedNote:
    directory: Path
    document: NoteDocument
    markdown: bytes
    image_paths: list[Path]
    digest: str
    legacy_layout: bool = False

    def zip_bytes(self) -> bytes:
        archive = BytesIO()
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
            bundle.writestr("note.md", self.markdown)
            for path in self.image_paths:
                bundle.write(path, arcname=path.relative_to(self.directory).as_posix())
        return archive.getvalue()


class NoteExporter:
    def __init__(self, sessions_dir: Path, template_dir: Path = REPO_ROOT / "templates"):
        self._sessions_dir = sessions_dir
        environment = Environment(
            loader=FileSystemLoader(template_dir), autoescape=False, trim_blocks=True,
            lstrip_blocks=True, keep_trailing_newline=True, undefined=StrictUndefined,
        )
        self._template = environment.get_template("study-note.md.j2")

    @property
    def sessions_dir(self) -> Path:
        return self._sessions_dir

    def markdown(self, document: NoteDocument) -> bytes:
        return self._template.render(**_render_data(accepted_document(document).model_dump(mode="json"))).encode("utf-8")

    def save(self, document: NoteDocument) -> SavedNote:
        document = accepted_document(document)
        diagram = normalize_flowchart(document.flowchart_mermaid)
        if diagram is None or document.invalid_flowchart:
            warning = Warning(code="SYNTHESIS_FAILED", message=FLOWCHART_WARNING, related_id=None)
            warnings = document.warnings if warning in document.warnings else [*document.warnings, warning]
            document = NoteDocument.model_validate({**document.model_dump(), "flowchart_mermaid": "", "warnings": warnings})
            diagram = ""
        elif diagram != document.flowchart_mermaid:
            document = document.model_copy(update={"flowchart_mermaid": diagram})
        directory = session_dir(self._sessions_dir, document.session.id)
        markdown = self.markdown(document)
        images = referenced_images(document, directory)
        digest = note_digest(markdown, images, diagram)
        atomic_write(directory / "note.json", document.model_dump_json(indent=2).encode("utf-8"))
        atomic_write(directory / "note.md", markdown)
        return SavedNote(directory, document, markdown, images, digest)

    def read(self, sid: str, expected: str | None = None, *, allow_legacy: bool = False) -> SavedNote:
        directory = session_dir(self._sessions_dir, sid)
        payload = json.loads((directory / "note.json").read_bytes())
        legacy = isinstance(payload, dict) and _NEW_SYNTHESIS_FIELDS.isdisjoint(payload)
        if legacy:
            old = LegacyNoteDocument.model_validate(payload)
            document = NoteDocument.model_construct(**dict(old))
        else:
            if isinstance(payload, dict) and not _NEW_SYNTHESIS_FIELDS <= payload.keys():
                raise ValueError("本地笔记缺少汇总字段")
            document = NoteDocument.model_validate(payload)
        if document.session.id != sid:
            raise ValueError("笔记不属于当前课程")
        if accepted_document(document) != document:
            raise ValueError("笔记含未采纳或未完成截图")
        markdown = (directory / "note.md").read_bytes()
        images = referenced_images(document, directory)
        digest = note_digest(markdown, images, document.flowchart_mermaid)
        if expected is not None and digest != expected:
            raise ValueError("本地笔记版本校验失败")
        legacy_layout = markdown != self.markdown(document)
        if legacy_layout and not (legacy and allow_legacy and expected is not None):
            raise ValueError("本地笔记版本校验失败")
        return SavedNote(directory, document, markdown, images, digest, legacy_layout)
