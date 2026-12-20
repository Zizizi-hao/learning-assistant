from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
import re
from xml.etree import ElementTree as XML

from app.models import Analysis, NoteDocument
from app.models.mermaid import FLOWCHART_WARNING, normalize_flowchart
from .notes import accepted_document, screenshot_time_label

MAX_IMAGE_BYTES = 20 * 1024 * 1024
_XML_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_COMPLEX_LATEX = re.compile(r"\\(?:begin|end|def|newcommand|includegraphics|href|url|html\w*)\b")
_TIMECODE = re.compile(r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]")
_GRAY_TIMECODE_COLORS = frozenset(("gray", "rgb(143,149,158)"))
_BEIJING_TIMEZONE = timezone(timedelta(hours=8))
_TITLE_DATE_PREFIX = re.compile(r"^(?:[0-9]{8}_ *)+")


def note_title(document: NoteDocument) -> str:
    session = document.session
    started_in_beijing = datetime.fromisoformat(session.started_at).astimezone(_BEIJING_TIMEZONE)
    date_prefix = started_in_beijing.date().isoformat().replace("-", "")
    title = " ".join(_XML_CONTROL.sub("", session.title).split())
    title = _TITLE_DATE_PREFIX.sub("", title) or "未命名课程"
    return f"{date_prefix}_{title}"


def _text(parent: XML.Element, tag: str, text: str, **attributes: str) -> XML.Element:
    element = XML.SubElement(parent, tag, attributes)
    text = _XML_CONTROL.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    if tag in ("code", "latex", "title", "whiteboard"):
        element.text = text
    else:
        element.text, *lines = text.split("\n")
        for line in lines:
            XML.SubElement(element, "br").tail = line
    return element


def _code(parent: XML.Element, language: str, code: str) -> None:
    language = language.lower()
    language = language if re.fullmatch(r"[a-z0-9_+#.-]{1,32}", language) else "text"
    _text(XML.SubElement(parent, "pre", {"lang": language}), "code", code)


def _inline_formula(latex: str) -> bool:
    if "\n" in latex or "\r" in latex or _COMPLEX_LATEX.search(latex):
        return False
    balance = 0
    for operator in re.findall(r"(?<!\\)[{}]", latex):
        balance += 1 if operator == "{" else -1
        if balance < 0:
            return False
    return not balance


def _list(parent: XML.Element, entries: list[str]) -> None:
    items = XML.SubElement(parent, "ul")
    for entry in entries:
        _text(items, "li", entry)


def _gap(parent: XML.Element) -> None:
    XML.SubElement(parent, "hr")
    XML.SubElement(parent, "p")


def _read_text(element: XML.Element) -> str:
    text = ["\n" if element.tag == "br" else element.text or ""]
    for child in element:
        text.extend((_read_text(child), child.tail or ""))
    return "".join(text)


def _image_timecodes(tree: XML.Element, images: list[XML.Element]) -> tuple[str, ...] | None:
    markers = {
        span for span in tree.iter("span")
        if span.get("text-color") in _GRAY_TIMECODE_COLORS and _TIMECODE.fullmatch(_read_text(span))
    }
    parents = {child: parent for parent in tree.iter() for child in parent}
    previous = {child: prior for parent in tree.iter() for prior, child in pairwise(parent)}
    timecodes = []
    for image in images:
        block = image
        parent = parents[image]
        if parent.tag == "p" and len(parent) == 1:
            block = parent
        label = previous.get(block)
        if label is None or label.tag != "p" or len(label) != 1 or (label.text or "").strip():
            return None
        span = label[0]
        if span not in markers or (span.tail or "").strip():
            return None
        markers.remove(span)
        timecodes.append(_read_text(span))
    return None if markers else tuple(timecodes)


def _summary_sections(tree: XML.Element) -> tuple[tuple[str, tuple[str, ...]], ...]:
    blocks = list(tree)
    start = next((index + 1 for index, block in enumerate(blocks)
                  if block.tag == "h1" and _read_text(block) == "分层总结"), len(blocks))
    sections = []
    for block in blocks[start:]:
        if block.tag in ("hr", "h1"):
            break
        if block.tag != "ul":
            continue
        for item in block.findall("li"):
            topic = item.find("b")
            if topic is None:
                topic = item.find("p/b")
            if topic is not None:
                sections.append((_read_text(topic), tuple(_read_text(point) for point in item.findall("ul/li"))))
    return tuple(sections)


@dataclass(frozen=True, slots=True)
class DocxXML:
    title: str
    content: str
    images: int
    formulas: tuple[str, ...]
    code: tuple[str, ...]
    warnings: tuple[str, ...]
    timecodes: tuple[str, ...] = ()
    sections: tuple[tuple[str, tuple[str, ...]], ...] = ()
    whiteboard: bool = False

    def matches(self, content: str, whiteboard_token: str | None = None) -> bool:
        try:
            tree = XML.fromstring(f"<doc>{content}</doc>")
        except XML.ParseError:
            return False
        titles = list(tree.iter("title"))
        images = list(tree.iter("img"))
        boards = list(tree.iter("whiteboard"))
        if len(boards) != int(self.whiteboard):
            return False
        if boards:
            token = boards[0].get("token", "")
            if not token.strip() or (whiteboard_token is not None and token != whiteboard_token):
                return False
        elif whiteboard_token is not None:
            return False
        return (
            len(titles) == 1 and tree[0] is titles[0] and _read_text(titles[0]) == self.title
            and len(images) == self.images
            and all(image.get("token", "").strip() or image.get("src", "").strip() for image in images)
            and _image_timecodes(tree, images) == self.timecodes
            and tuple(_read_text(element) for element in tree.iter("latex")) == self.formulas
            and tuple(_read_text(block) for block in tree.findall(".//pre/code")) == self.code
            and (not self.sections or _summary_sections(tree) == self.sections)
        )


def _render_analysis(parent: XML.Element, analysis: Analysis, warnings: list[str]) -> None:
    _text(parent, "p", analysis.summary)
    if analysis.parts:
        _text(parent, "h3", "零部件与结构")
        table = XML.SubElement(parent, "table")
        headers = XML.SubElement(XML.SubElement(table, "thead"), "tr")
        for heading in ("名称", "位置", "功能"):
            _text(XML.SubElement(headers, "th", {"background-color": "light-gray"}), "p", heading)
        rows = XML.SubElement(table, "tbody")
        for part in analysis.parts:
            row = XML.SubElement(rows, "tr")
            for value in (part.name, part.location, part.function):
                _text(XML.SubElement(row, "td"), "p", value)
    if analysis.relations:
        _text(parent, "h3", "结构关系")
        _list(parent, [f"{item.from_} → {item.to}：{item.description}" for item in analysis.relations])
    if analysis.formulas:
        _text(parent, "h3", "公式与推导")
        for item in analysis.formulas:
            if _inline_formula(item.latex):
                _text(XML.SubElement(parent, "p"), "latex", item.latex)
            else:
                _code(parent, "latex", item.latex)
                warnings.append("截图公式以原始 LaTeX 保留。")
            if item.explanation:
                _text(parent, "p", item.explanation)
            if item.symbols:
                _list(parent, item.symbols)
    if analysis.code_blocks:
        _text(parent, "h3", "代码与功能解读")
        for item in analysis.code_blocks:
            _code(parent, item.language, item.code)
            if item.explanation:
                _text(parent, "p", item.explanation)
    if analysis.context_link:
        _text(XML.SubElement(parent, "blockquote"), "p", analysis.context_link)
    if analysis.uncertainties:
        _text(parent, "p", "不确定内容")
        _list(parent, analysis.uncertainties)


def render_docx(document: NoteDocument, directory: Path) -> DocxXML:
    document = accepted_document(document)
    root = XML.Element("doc")
    title = note_title(document)
    _text(root, "title", title)
    metadata = XML.SubElement(root, "blockquote")
    session = document.session
    _text(metadata, "p", f"开始时间（UTC）：{session.started_at}")
    if session.end_ms is not None:
        minutes, seconds = divmod(session.end_ms // 1000, 60)
        _text(metadata, "p", f"课程时长：{minutes} 分 {seconds} 秒")
    _text(metadata, "p", "笔记由多模态学习助手生成，AI 内容需结合原始资料核对。")
    callout = XML.SubElement(root, "callout", {"emoji": "💡", "background-color": "light-blue", "border-color": "blue"})
    _text(XML.SubElement(callout, "p"), "b", "核心结论")
    if document.core_conclusions:
        _list(callout, document.core_conclusions)
    else:
        _text(callout, "p", "未生成核心结论。")
    diagram = normalize_flowchart(document.flowchart_mermaid)
    if diagram:
        _text(root, "whiteboard", diagram, type="mermaid")

    _text(root, "h1", "分层总结")
    _text(root, "p", document.summary or "未生成课后总述。")
    sections = []
    if document.sections:
        themes = XML.SubElement(root, "ul")
        for section in document.sections:
            item = XML.SubElement(themes, "li")
            topic = _text(item, "b", section.topic)
            _list(item, section.points)
            sections.append((_read_text(topic), tuple(_read_text(point) for point in item.findall("ul/li"))))
    elif document.key_points:
        _list(root, document.key_points)

    _gap(root)
    _text(root, "h1", "截图精讲")
    warnings = []
    timecodes = []
    cards = sorted(
        (entry for entry in document.timeline if entry.kind == "capture" and entry.capture and entry.capture.exportable),
        key=lambda entry: (entry.at_ms, entry.anchor),
    )
    if not cards:
        _text(root, "p", "本课暂无截图。")
    for index, entry in enumerate(cards):
        if index:
            _gap(root)
        capture = entry.capture
        analysis = capture.analysis
        _text(root, "h2", f"截图：{analysis.title}" if analysis and analysis.title else "截图")
        path = directory / capture.image_path
        if (
            capture.image_path == f"images/{capture.id}.png"
            and path.resolve().is_relative_to(directory.resolve())
            and path.is_file() and path.stat().st_size <= MAX_IMAGE_BYTES
        ):
            timecode = screenshot_time_label(entry.at_ms)
            _text(XML.SubElement(root, "p"), "span", timecode, **{"text-color": "gray"})
            XML.SubElement(root, "img", {"path": f"@./{capture.image_path}"})
            timecodes.append(timecode)
        else:
            warning = "原图缺失或超过飞书 20 MiB 限制，请查看本地笔记。"
            warnings.append(warning)
            _text(root, "p", warning)
        if analysis is None:
            _text(root, "p", "解析失败，可在本地重试。" if capture.state == "failed" else "待解析。")
        else:
            _render_analysis(root, analysis, warnings)

    if document.questions:
        _gap(root)
        _text(root, "h1", "待研究问题")
        _list(root, document.questions)
    notices = [item.message for item in document.warnings]
    if (diagram is None or document.invalid_flowchart) and FLOWCHART_WARNING not in notices:
        notices.append(FLOWCHART_WARNING)
    if notices or warnings:
        _gap(root)
        _text(root, "h1", "警告与缺口")
        _list(root, list(dict.fromkeys([*notices, *warnings])))
    _gap(root)
    _text(root, "p", "完整转写见本地 Markdown 备份。")
    return DocxXML(
        title=title, content="".join(XML.tostring(child, encoding="unicode") for child in root),
        images=len(timecodes), formulas=tuple(_read_text(element) for element in root.iter("latex")),
        code=tuple(_read_text(element) for element in root.findall(".//pre/code")), warnings=tuple(warnings),
        timecodes=tuple(timecodes), sections=tuple(sections), whiteboard=bool(diagram),
    )
