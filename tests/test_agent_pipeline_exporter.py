import asyncio
from io import BytesIO
import hashlib
import html
import json
from uuid import uuid4
from xml.etree import ElementTree as XML
from zipfile import ZipFile

import pytest

from app.agents import AgentError, AgentRegistry
from app.agents.process import CommandResult
from app.exporter import NoteExporter, WikiClient, WikiSync, build_document
from app.exporter.docxxml import DocxXML, note_title, render_docx
from app.exporter.notes import screenshot_time_label
from app.exporter.wiki import WikiError, parent_token
from app.models import (
    AgentRequest, Analysis, Audio, Capture, CaptureState, Choice, Context, Entry, Material, Note, NoteState,
    Segment, Session, Snapshot, Sync, Synthesis, Warning, Window,
)
from app.pipeline import Pipeline, local_warnings, synthesis_material
from app.storage import Store, atomic_write, capture_file, note_digest


def uid():
    return str(uuid4())


FLOWCHART = 'flowchart TD\nA["输入"] --> B["电机控制"]\nB --> C["反馈"]'


def sample_synthesis(**updates):
    fields = {
        "summary": "本课摘要", "key_points": ["无分节时显示"], "questions": [],
        "sections": [{"topic": "反馈 <结构>", "points": ["对照输入 & 输出", "核对误差"]}],
        "core_conclusions": ["优先检查闭环"], "flowchart_mermaid": FLOWCHART,
    }
    return Synthesis.model_validate({**fields, **updates})


def sample_analysis():
    return Analysis.model_validate({
        "kind": "mixed", "title": "PID", "summary": "电机 <转速> & 控制",
        "parts": [
            {"name": "定子 <1>", "location": "外侧", "function": "形成磁场"},
            {"name": "转子", "location": "内侧", "function": "输出转矩"},
        ],
        "relations": [{"from": "定子 <1>", "to": "转子", "description": "耦合&驱动"}],
        "formulas": [
            {"latex": "x < y & z", "explanation": "比较", "symbols": []},
            {"latex": r"\begin{aligned} x &= y \end{aligned}", "explanation": "原始表达", "symbols": []},
        ],
        "code_blocks": [{"language": "python", "code": 'if x < y:\n    print("x&y")', "explanation": "输出"}],
        "context_link": "比例增益", "evidence_ids": [], "uncertainties": [],
    })


def sample_snapshot():
    sid, cid = uid(), uid()
    state = Session(
        id=sid, title="PID <实验>", audio=Audio(mode="system", loopback_id="loopback:0", mic_id=None),
        agent=None, window=Window(), state="ended", started_at="2026-12-15T01:00:00Z",
        end_ms=2000, error=None,
    )
    segment = Segment(id=uid(), start_ms=100, end_ms=500, text="比例 gain & <script>", lang="mixed", source="system")
    capture = Capture(
        id=cid, agent_id="codex", window=Window(), state="ready", at_ms=100, width=10, height=20,
        image_path=f"images/{cid}.png", image_url=f"/api/v1/sessions/{sid}/captures/{cid}/image",
        context=Context(start_ms=0, end_ms=2000, segments=[segment], gaps=[]), analysis=sample_analysis(), error=None,
    )
    return Snapshot(
        session=state, seq=3, elapsed_ms=2000, segments=[segment], gaps=[], captures=[capture],
        note=Note.idle(), syncs=[],
    )


def test_unaccepted_candidates_cannot_enter_any_export(tmp_path):
    snapshot = sample_snapshot()
    formal = snapshot.captures[0]
    cid = uid()
    candidate = formal.model_copy(update={
        "id": cid, "state": CaptureState.CANDIDATE, "source": "auto", "trigger": "visual",
        "trigger_reason": "画面变化后已稳定", "image_path": f"images/{cid}.png",
        "image_url": f"/api/v1/sessions/{snapshot.session.id}/captures/{cid}/image",
        "analysis": None, "context": None, "agent_id": None,
    })
    dismissed = candidate.model_copy(update={"id": uid(), "state": CaptureState.DISMISSED,
                                             "image_path": None, "image_url": None})
    snapshot.captures.extend([candidate, dismissed])
    assert len(synthesis_material(snapshot)[0].cards) == 1
    assert not local_warnings(snapshot)
    document = build_document(snapshot, sample_synthesis(), [])
    assert document.captures == [formal]
    for capture in (formal, candidate, dismissed):
        atomic_write(capture_file(tmp_path, snapshot.session.id, capture.id), b"synthetic")
    exporter = NoteExporter(tmp_path)
    clean = exporter.save(document)
    document.captures.extend([candidate, dismissed])
    for capture in (candidate, dismissed):
        document.timeline.append(Entry(at_ms=capture.at_ms, time="00:00", anchor=f"item-capture-{capture.id}",
                                       kind="capture", capture=capture, segment=None))
        document.warnings.append(Warning(code="CAPTURE_INCOMPLETE", message="未采纳候选", related_id=capture.id))
    mixed = exporter.save(document)
    assert mixed.digest == clean.digest and mixed.markdown == clean.markdown
    with ZipFile(BytesIO(mixed.zip_bytes())) as archive:
        assert set(archive.namelist()) == {"note.md", formal.image_path}
    xml = render_docx(document, clean.directory)
    assert xml.images == 1 and cid not in xml.content and "未采纳候选" not in xml.content


def test_codex_probe_arguments_json_contract_and_evidence(tmp_path):
    calls = []
    choice = Choice(id="codex", allow_send=True)
    source = tmp_path / "sample.png"
    source.write_bytes(b"mock png")
    request = AgentRequest(
        request_id=uid(), task="screenshot", image_path=str(source), context=sample_snapshot().captures[0].context,
        material=None, timeout_ms=100,
    )
    analysis = sample_analysis()

    async def runner(command, **kwargs):
        if command[-1] == "--version":
            return CommandResult(0, b"codex 0.177.3", b"")
        if command[-1] == "--help":
            return CommandResult(0, b"--ephemeral --skip-git-repo-check --sandbox --ignore-user-config "
                                 b"--disable --output-schema --output-last-message --image --config", b"")
        calls.append((command, kwargs))
        folder = kwargs["cwd"]
        assert (folder / "image.png").read_bytes() == source.read_bytes()
        assert json.loads((folder / "schema.json").read_text(encoding="utf-8"))["additionalProperties"] is False
        (folder / "result.json").write_text(analysis.model_dump_json(), encoding="utf-8")
        return CommandResult(0, b"not final output", b"")

    async def exercise():
        registry = AgentRegistry(runner=runner, resolver=lambda name: ("node.exe", "codex.js") if name == "codex" else None)
        assert await registry.eligible(choice)
        assert await registry.invoke(choice, request) == analysis
        analysis.evidence_ids = [uid()]
        with pytest.raises(AgentError) as error:
            await registry.invoke(choice, request)
        assert error.value.problem.code == "AGENT_SCHEMA"

    asyncio.run(exercise())
    command, info = calls[0]
    assert command[-4:] == ("result.json", "-i", "image.png", "-")
    assert command.count("--disable") == 2
    assert "read-only" in command and 'web_search="disabled"' in command
    assert str(source).encode() not in info["data"]
    assert not info["cwd"].exists()
    assert info["timeout"] == 0.1


def test_codex_synthesis_schema_preserves_text_when_graph_is_invalid():
    request = AgentRequest(
        request_id=uid(), task="synthesis", image_path=None, context=None,
        material=Material(title="电机控制", segments=[], cards=[]), timeout_ms=100,
    )
    fields = sample_synthesis().model_dump(mode="json")

    async def runner(command, **kwargs):
        if command[-1] == "--version":
            return CommandResult(0, b"codex 0.177.3", b"")
        if command[-1] == "--help":
            return CommandResult(0, b"--ephemeral --skip-git-repo-check --sandbox --ignore-user-config "
                                 b"--disable --output-schema --output-last-message --image --config", b"")
        folder = kwargs["cwd"]
        schema = json.loads((folder / "schema.json").read_text(encoding="utf-8"))
        assert set(schema["required"]) == set(schema["properties"]) == set(Synthesis.model_fields)
        assert schema["additionalProperties"] is False
        assert schema["$defs"]["SynthesisSection"]["additionalProperties"] is False
        assert schema["properties"]["flowchart_mermaid"]["maxLength"] == 1000
        (folder / "result.json").write_text(json.dumps(fields), encoding="utf-8")
        return CommandResult(0, b"", b"")

    async def exercise():
        agents = AgentRegistry(runner=runner, resolver=lambda name: ("codex.exe",) if name == "codex" else None)
        choice = Choice(id="codex", allow_send=True)
        fields["flowchart_mermaid"] = "\r\n" + FLOWCHART.replace("\n", "\r\n") + "\r\n"
        assert (await agents.invoke(choice, request)).flowchart_mermaid == FLOWCHART
        fields["flowchart_mermaid"] = ["类型错误"]
        fields["sections"][0]["points"] = ["  反馈  ", "   "]
        degraded = await agents.invoke(choice, request)
        assert degraded.invalid_flowchart and degraded.flowchart_mermaid == ""
        assert degraded.sections[0].points == ["反馈"]
        fields["sections"][0]["extra"] = "额外字段"
        with pytest.raises(AgentError) as error:
            await agents.invoke(choice, request)
        assert error.value.problem.code == "AGENT_SCHEMA"
        del fields["sections"][0]["extra"]
        del fields["flowchart_mermaid"]
        with pytest.raises(AgentError) as error:
            await agents.invoke(choice, request)
        assert error.value.problem.code == "AGENT_SCHEMA"

    asyncio.run(exercise())


@pytest.mark.parametrize("diagram", [
    '```mermaid\nflowchart TD\nA["输入"] --> B["输出"]\n```',
    FLOWCHART + "\n%% 注释", FLOWCHART + "\nclick A bad", FLOWCHART + "\nA --> B;",
    FLOWCHART + '\nD["孤立"] --> E["孤立"]', 'flowchart TD\nA --> B["未定义"]',
    FLOWCHART + '\nA["重定义"] --> B', 'flowchart TD\nA["<标签>"] --> B["输出"]',
    'flowchart TD\nA["只有一个节点"] --> A', 'flowchart TD\nA[" "] --> B["输出"]',
    'flowchart TD\nA["' + '超' * 21 + '"] --> B["输出"]',
    FLOWCHART + "\nA --> B" * 9, FLOWCHART + "\nA --> B" * 1000,
    FLOWCHART + ''.join(f'\nA --> {node}["新节点"]' for node in "DEFGHI"),
])
def test_flowchart_rejects_unsupported_mermaid(diagram):
    synthesis = sample_synthesis(flowchart_mermaid=diagram)
    assert synthesis.invalid_flowchart and synthesis.flowchart_mermaid == ""


@pytest.mark.parametrize(("at_ms", "expected"), [(185_999, "03:05"), (3_600_999, "01:00:00")])
def test_screenshot_timecode_truncates_milliseconds(at_ms, expected):
    assert screenshot_time_label(at_ms) == expected


@pytest.mark.parametrize(("started_at", "beijing_date"), [
    ("2026-12-15T15:59:59Z", "20261215"),
    ("2026-12-15T16:00:00Z", "20261216"),
    ("2026-12-31T16:00:00.250+00:00", "20270101"),
])
def test_feishu_title_uses_beijing_start_date(started_at, beijing_date):
    snapshot = sample_snapshot()
    snapshot.session.started_at = started_at
    note = build_document(snapshot, sample_synthesis(), [])

    assert note_title(note) == f"{beijing_date}_PID <实验>"


@pytest.mark.parametrize(("course_title", "deduplicated"), [
    ("20261215_电机控制", "电机控制"),
    ("20240101_20261215_  20261216_\t电机  控制", "电机 控制"),
    ("12345678_电机控制", "电机控制"),
    ("20261215电机控制", "20261215电机控制"),
    ("123456789_电机控制", "123456789_电机控制"),
    ("２０２６１２１５_电机控制", "２０２６１２１５_电机控制"),
    ("电机控制 20261215_专题", "电机控制 20261215_专题"),
    ("20261215_", "未命名课程"),
    ("\x03", "未命名课程"),
])
def test_feishu_title_replaces_only_leading_date_prefixes(course_title, deduplicated):
    snapshot = sample_snapshot()
    snapshot.session.title = course_title
    note = build_document(snapshot, sample_synthesis(), [])

    assert note_title(note) == f"20261215_{deduplicated}"


def test_note_timeline_markdown_hash_and_zip(tmp_path):
    snapshot = sample_snapshot()
    sid = snapshot.session.id
    cid = snapshot.captures[0].id
    atomic_write(capture_file(tmp_path, sid, cid), b"test image")
    snapshot.captures[0].analysis.evidence_ids = [snapshot.segments[0].id]
    note = build_document(snapshot, sample_synthesis(), [])
    exporter = NoteExporter(tmp_path)
    saved = exporter.save(note)
    assert [entry.kind for entry in note.timeline] == ["segment", "capture"]
    assert note.timeline[1].time == "00:00"
    text = saved.markdown.decode()
    assert text.splitlines()[0] == "# PID &lt;实验&gt;"
    assert text.count(f'id="item-segment-{snapshot.segments[0].id}"') == 1
    body, appendix = text.split("## 完整转写附录")
    assert "比例 gain" not in body and "比例 gain" in appendix
    assert "优先检查闭环" in body and "反馈 &lt;结构&gt;" in body
    assert "无分节时显示" not in body and "flowchart" not in text
    assert f"(#item-segment-{snapshot.segments[0].id})" in body
    assert f"(images/{cid}.png)" in text
    assert "$$\nx < y & z\n$$" in text
    assert "<script>" not in text
    rendered = render_docx(note, saved.directory)
    assert rendered.title.startswith("20261215_PID <实验>")
    assert saved.digest == note_digest(saved.markdown, saved.image_paths, note.flowchart_mermaid)
    assert exporter.read(sid, saved.digest).document == note
    with ZipFile(BytesIO(saved.zip_bytes())) as archive:
        assert archive.namelist() == ["note.md", f"images/{cid}.png"]
        assert archive.read(f"images/{cid}.png") == b"test image"
    with pytest.raises(ValueError):
        exporter.read(sid, "a" * 64)


def test_note_transcript_keeps_literal_markdown_blocks_in_appendix(tmp_path):
    snapshot = sample_snapshot()
    segment = snapshot.segments[0]
    segment.text = (
        "Paragraph one\n---\nTRANSCRIPT_PART_TWO\n===\n\n"
        "- literal dash\n+ literal plus\n1. literal number\n2) literal bracket\n- - -\n"
        "\n$$\nmath as text\n$$\n\nA | B\n| --- | :---: |\n    indented text"
    )
    snapshot.captures[0].analysis.evidence_ids = [segment.id]
    document = build_document(snapshot, sample_synthesis(), [])
    markdown = NoteExporter(tmp_path).markdown(document).decode()
    body, appendix = markdown.split("## 完整转写附录\n")
    anchor = f"item-segment-{segment.id}"

    assert f"[{segment.id[:8]}](#{anchor})" in body
    assert "TRANSCRIPT_PART_TWO" not in body
    assert appendix.count(f'<a id="{anchor}"></a>') == 1
    escaped = appendix.split("Paragraph one", 1)[1].split("\n\n---\n", 1)[0]
    assert escaped.splitlines()[1:] == [
        "&#45;--", r"TRANSCRIPT\_PART\_TWO", "&#61;==", "", "&#45; literal dash", "&#43; literal plus",
        "&#49;. literal number", "&#50;) literal bracket", "&#45; - -", "", "&#36;&#36;", "math as text",
        "&#36;&#36;", "", "A | B", "&#124; --- | :---: |", "&#32;   indented text",
    ]
    assert html.unescape("Paragraph one" + escaped.replace(r"\_", "_")) == segment.text


def test_flowchart_hash_changes_independently_of_markdown(tmp_path):
    snapshot = sample_snapshot()
    sid, cid = snapshot.session.id, snapshot.captures[0].id
    image = capture_file(tmp_path, sid, cid)
    atomic_write(image, b"test image")
    exporter = NoteExporter(tmp_path)
    first = exporter.save(build_document(snapshot, sample_synthesis(), []))
    graph_only = FLOWCHART.replace(" TD", " LR")
    second = exporter.save(build_document(snapshot, sample_synthesis(flowchart_mermaid=graph_only), []))
    assert first.markdown == second.markdown and first.digest != second.digest
    with pytest.raises(ValueError):
        exporter.read(sid, first.digest)
    assert exporter.read(sid, second.digest).document.flowchart_mermaid == graph_only

    markdown_digest = hashlib.sha256(second.markdown).hexdigest()
    image_digest = hashlib.sha256(image.read_bytes()).hexdigest()
    graph_digest = hashlib.sha256(graph_only.encode()).hexdigest()
    assert second.digest == hashlib.sha256(f"{markdown_digest}{image_digest}:mermaid:{graph_digest}".encode()).hexdigest()

    empty = exporter.save(build_document(snapshot, sample_synthesis(flowchart_mermaid=""), []))
    assert empty.markdown == first.markdown
    assert empty.digest == note_digest(empty.markdown, [image])
    invalid = exporter.save(build_document(snapshot, sample_synthesis(flowchart_mermaid="graph TD\nA-->B"), []))
    assert invalid.document.flowchart_mermaid == ""
    assert invalid.document.core_conclusions == first.document.core_conclusions
    assert invalid.document.warnings[0].code == "SYNTHESIS_FAILED"
    assert invalid.digest == note_digest(invalid.markdown, [image])
    assert exporter.read(sid, invalid.digest).document == invalid.document
    rendered = render_docx(invalid.document, invalid.directory)
    assert not rendered.whiteboard and rendered.warnings == ("截图公式以原始 LaTeX 保留。",)
    assert "仅全课流程图未生成" in rendered.content
    readback = rendered.content.replace(f'path="@./images/{cid}.png"', 'token="image-readback"')
    assert rendered.matches(readback)
    assert not rendered.matches(readback + '<whiteboard token="unexpected-board"/>')


def test_docxxml_escapes_code_formula_title_and_falls_back(tmp_path, monkeypatch):
    snapshot = sample_snapshot()
    snapshot.session.title = "PID <实验> & 控制"
    sid, cid = snapshot.session.id, snapshot.captures[0].id
    image = capture_file(tmp_path, sid, cid)
    atomic_write(image, b"test image")
    note = build_document(snapshot, sample_synthesis(summary="摘要\n下一行"), [])
    rendered = render_docx(note, tmp_path / sid)
    root = XML.fromstring(f"<doc>{rendered.content}</doc>")
    assert len(root.findall("title")) == 1
    assert root.findtext("title") == "20261215_PID <实验> & 控制"
    assert rendered.content.startswith("<title>20261215_PID &lt;实验&gt; &amp; 控制</title>")
    assert root.findtext("blockquote/p") == "开始时间（UTC）：2026-12-15T01:00:00Z"
    assert [child.tag for child in root[:5]] == ["title", "blockquote", "callout", "whiteboard", "h1"]
    assert root.findtext("whiteboard") == FLOWCHART
    assert root.find("whiteboard").attrib == {"type": "mermaid"}
    assert root.findtext("callout/ul/li") == "优先检查闭环"
    assert root.findtext("ul/li/b") == "反馈 <结构>"
    assert root.findtext("ul/li/ul/li") == "对照输入 & 输出"
    assert root.findtext("p/span") == "00:00" and root.find("p/span").get("text-color") == "gray"
    assert root.find("img").get("path") == f"@./images/{cid}.png"
    assert "00:00" not in "".join(heading.text for heading in root.findall("h2"))
    assert root.findtext("table/thead/tr/th[@background-color='light-gray']/p") == "名称"
    assert root.findtext("table/tbody/tr/td/p") == "定子 <1>"
    assert any("定子 <1> → 转子" in item.text for item in root.findall("ul/li") if item.text)
    assert root.findall("blockquote")[1].findtext("p") == "比例增益"
    assert "比例 gain" not in "".join(root.itertext())
    assert root[-1].text == "完整转写见本地 Markdown 备份。"
    assert root.findtext(".//latex") == "x < y & z"
    assert root.findtext(".//pre[@lang='python']/code") == 'if x < y:\n    print("x&y")'
    assert root.find(".//br") is not None
    assert "原始 LaTeX" in rendered.warnings[0]
    root.find("img").attrib = {"id": "mockimageblock", "token": "image-readback"}
    board = root.find("whiteboard")
    board.attrib = {"token": "board-readback", "id": "mockboardblock"}
    board.text = None
    readback = "".join(XML.tostring(child, encoding="unicode") for child in root)
    assert rendered.matches(readback)
    assert not rendered.matches(readback.replace("20261215_PID", "PID"))
    assert rendered.matches(readback, "board-readback")
    assert not rendered.matches(readback, "different-board")
    assert not rendered.matches(readback.replace('token="board-readback"', 'token=" "'))
    assert not rendered.matches(readback.replace(XML.tostring(board, encoding="unicode"), ""))
    assert not rendered.matches(readback + '<whiteboard token="extra-board"/>')
    assert not rendered.matches(readback.replace('token="image-readback"', 'token=""'))
    assert not rendered.matches(readback.replace('text-color="gray"', 'text-color="blue"'))
    assert not rendered.matches(readback.replace('>00:00<', '>01:00<'))
    assert not rendered.matches(readback.replace('反馈 &lt;结构&gt;</b><ul>', '反馈 &lt;结构&gt;</b></li><li><ul>'))
    monkeypatch.setattr("app.exporter.docxxml.MAX_IMAGE_BYTES", 2)
    limited = render_docx(note, tmp_path / sid)
    assert limited.images == 0
    assert any("20 MiB" in warning for warning in limited.warnings)


def test_docxxml_matches_code_with_feishu_line_breaks():
    doc = DocxXML(
        title="PID", content="", images=0, formulas=(), warnings=(),
        code=('if x < y:\n\n    print("x&y")\n',),
    )
    readback = '<title>PID</title><pre lang="python"><code>if x &lt; y:<br/><br/>    print("x&amp;y")<br/></code></pre>'

    assert doc.matches(readback)
    assert not doc.matches(readback.replace("<br/><br/>", "<br/>"))
    assert not doc.matches(readback.replace("    print", "  print"))


def test_docxxml_matches_feishu_image_src_and_rgb_timecodes():
    doc = DocxXML(title="PID", content="", images=2, formulas=(), code=(), warnings=(),
                  timecodes=("03:05", "01:02:03"))
    readback = (
        '<title>PID</title>'
        '<p><span text-color="rgb(143,149,158)">03:05</span></p><img src="synthetic-image-a"/>'
        '<p><span text-color="rgb(143,149,158)">01:02:03</span></p><img src="synthetic-image-b"/>'
    )

    assert doc.matches(readback)
    assert not doc.matches(readback.replace('src="synthetic-image-a"', 'src=" "'))
    assert not doc.matches(readback.replace('src="synthetic-image-a"', 'path="@./images/sample.png"'))
    assert not doc.matches(readback.replace("rgb(143,149,158)", "rgb(143,149,159)"))
    assert not doc.matches(readback.replace(">03:05<", ">01:02:03<"))
    assert not doc.matches(readback.replace('<img src="synthetic-image-a"/>', '<p/><img src="synthetic-image-a"/>'))


def test_synthesis_sampling_is_ordered_complete_and_bounded():
    snapshot = sample_snapshot()
    snapshot.segments = [
        Segment(id=uid(), start_ms=i * 20, end_ms=i * 20 + 10, source="system", lang="zh",
                text=f"第{i}段" + "测试" * 300)
        for i in range(80)
    ]
    data, truncated = synthesis_material(snapshot)
    assert truncated and len(data.model_dump_json()) <= 24_000
    assert len(data.segments) >= 25
    assert data.segments[0] == snapshot.segments[0]
    assert data.segments[-1] == snapshot.segments[-1]
    assert [item.start_ms for item in data.segments] == sorted(item.start_ms for item in data.segments)


def test_pipeline_waits_for_context_and_falls_back_to_local_note(tmp_path):
    snapshot = sample_snapshot()
    sid, original = snapshot.session.id, snapshot.captures[0]
    pending = original.model_copy(update={"state": CaptureState.WAITING_CONTEXT, "context": None, "analysis": None})
    store = Store(tmp_path / "state.sqlite3")
    exporter = NoteExporter(tmp_path / "sessions")
    atomic_write(capture_file(exporter.sessions_dir, sid, original.id), b"image")

    class FakeAgents:
        async def invoke(self, choice, request):
            if request.task == "synthesis":
                raise AgentError("AGENT_TIMEOUT", "汇总超时")
            assert request.context.segments == snapshot.segments
            return original.analysis

    async def exercise():
        def seed(tx):
            tx.create_session(snapshot.session)
            tx.add_segment(sid, snapshot.segments[0], 500)
            tx.put_capture(sid, pending, 500)

        await store.write(seed)
        pipeline = Pipeline(store, FakeAgents(), exporter)
        await pipeline.process_ready(sid, 1999, lambda: 2000)
        assert store.read(lambda rd: rd.capture(sid, original.id)).state == "waiting_context"
        await pipeline.process_ready(sid, 2000, lambda: 2000)
        assert store.read(lambda rd: rd.capture(sid, original.id)).state == "ready"
        await pipeline.generate(sid, Choice(id="codex", allow_send=True))
        note = store.read(lambda rd: rd.note(sid))
        assert note.state == "ready"
        assert note.warnings[0].code == "SYNTHESIS_FAILED"
        saved = exporter.read(sid, note.hash)
        assert saved.document.summary == ""
        assert "比例 gain" not in saved.markdown.decode().split("## 完整转写附录")[0]

    try:
        asyncio.run(exercise())
    finally:
        store.close()


def test_wiki_token_url_validation_and_confirmation():
    assert parent_token("https://demo.feishu.cn/wiki/SyntheticParent") == "SyntheticParent"
    with pytest.raises(WikiError):
        parent_token("https://demo.feishu.cn.evil.test/wiki/SyntheticParent")
    with pytest.raises(WikiError):
        parent_token("https://demo.feishu.cn/wiki/SyntheticParent?secret=x")

    async def run(command, **kwargs):
        assert "--as" in command and "user" in command and "--yes" not in command
        return CommandResult(10, b"", b"")

    client = WikiClient(runner=run, resolver=lambda _: ("lark-cli.exe",))
    with pytest.raises(WikiError) as error:
        asyncio.run(client.resolve("SyntheticParent"))
    assert error.value.problem.code == "CONFIRMATION_REQUIRED"


@pytest.mark.parametrize("same_title_count", [1, 2])
def test_unknown_sync_does_not_adopt_same_title_or_create_again(tmp_path, same_title_count):
    snapshot = sample_snapshot()
    snapshot.session.started_at = "2026-12-15T16:00:00Z"
    snapshot.session.title = "20261215_PID <实验>"
    snapshot.captures[0].analysis.formulas.pop()
    sid, cid = snapshot.session.id, snapshot.captures[0].id
    store = Store(tmp_path / "state.sqlite3")
    exporter = NoteExporter(tmp_path / "sessions")
    atomic_write(capture_file(exporter.sessions_dir, sid, cid), b"image")
    note = exporter.save(build_document(snapshot, Synthesis(summary="", key_points=[], questions=[]), []))
    calls = []
    expected_title = "20261216_PID <实验>"

    async def runner(command, **kwargs):
        action = command[2]
        calls.append(action)
        if action == "+node-get":
            assert command[4] == "SyntheticParent"
            result = {"space_id": "123", "node_token": "SyntheticParent", "title": "测试节点"}
        elif action == "+create":
            received_xml = XML.fromstring("<doc>" + kwargs["data"].decode() + "</doc>")
            assert received_xml.findtext("title") == expected_title
            raise TimeoutError
        else:
            assert action == "+node-list"
            result = {"nodes": [
                {"obj_type": "docx", "obj_token": f"SyntheticDoc{index}", "title": expected_title}
                for index in range(same_title_count)
            ]}
        return CommandResult(0, json.dumps({"ok": True, "data": result}).encode(), b"")

    async def exercise():
        def seed(tx):
            tx.create_session(snapshot.session)
            tx.put_note(sid, snapshot.note.model_copy(update={"hash": note.digest, "state": NoteState.READY}), 2000)
            return tx.set_target("123", "SyntheticParent", "测试节点")

        target = await store.write(seed)
        wiki = WikiSync(store, exporter, WikiClient(runner=runner, resolver=lambda _: ("lark-cli.exe",)))
        first = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        await wiki.execute(sid, first)
        unknown = store.read(lambda rd: rd.sync(sid, first.sync.id))
        assert unknown.state == "unknown" and unknown.error.code == "WIKI_UNCERTAIN"
        retry = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        assert retry.verify_only and not retry.launch and retry.sync == unknown
        await wiki.execute(sid, retry)
        assert store.read(lambda rd: rd.sync_receipt(sid, retry.sync.id))[0] is None
        assert note.markdown.decode().splitlines()[0] == "# 20261215\\_PID &lt;实验&gt;"

    try:
        asyncio.run(exercise())
    finally:
        store.close()
    assert calls == ["+node-get", "+create"]


@pytest.mark.parametrize("state", ["partial", "unknown", "succeeded"])
def test_historical_display_link_is_not_a_create_receipt(tmp_path, state):
    snapshot = sample_snapshot()
    sid = snapshot.session.id
    store = Store(tmp_path / "state.sqlite3")
    digest = "a" * 64

    def exercise(tx):
        tx.create_session(snapshot.session)
        tx.put_note(sid, snapshot.note.model_copy(update={"hash": digest, "state": NoteState.READY}), 2000)
        target = tx.set_target("7", "SyntheticParent", "测试父节点")
        previous = Sync(
            id=uid(), target_id=target.id, note_hash=digest, state=state,
            url="https://demo.feishu.cn/docx/SyntheticDoc", error=None,
        )
        tx.put_sync(sid, previous, 2000, document_id="SyntheticDoc")
        assert tx.sync_create_url(sid, previous.id) is None
        retry = WikiSync.prepare(tx, sid, target.id, digest)
        assert retry.sync == previous and not retry.launch
        assert retry.status == (200 if state == "succeeded" else 202)

    try:
        asyncio.run(store.write(exercise))
    finally:
        store.close()


@pytest.mark.parametrize("issue", ["fetch-timeout", "parent", "id", "content", "warning"])
def test_retry_uses_only_create_receipt_and_persists_id_after_full_verification(tmp_path, issue):
    snapshot = sample_snapshot()
    snapshot.captures[0].analysis.formulas.pop()
    sid, cid = snapshot.session.id, snapshot.captures[0].id
    store = Store(tmp_path / "state.sqlite3")
    exporter = NoteExporter(tmp_path / "sessions")
    atomic_write(capture_file(exporter.sessions_dir, sid, cid), b"image")
    note = exporter.save(build_document(snapshot, Synthesis(summary="", key_points=[], questions=[]), []))
    calls = []
    document_id = "SyntheticDoc"
    returned_id = "DifferentDoc" if issue == "id" else None
    url = f"https://demo.feishu.cn/docx/{document_id}"
    readback = None

    async def runner(command, **kwargs):
        nonlocal readback
        action = command[2]
        calls.append(action)
        if action == "+create":
            root = XML.fromstring("<doc>" + kwargs["data"].decode() + "</doc>")
            assert root.findtext("title") == "20261215_PID <实验>"
            root.find("img").attrib = {"token": "synthetic-image"}
            readback = "".join(XML.tostring(child, encoding="unicode") for child in root)
            meta = {"url": url}
            if returned_id is not None:
                meta["document_id"] = returned_id
            result = {"document": meta, "warnings": ["synthetic warning"] if issue == "warning" else []}
        elif action == "+node-get":
            reference = command[4]
            result = {"space_id": "7", "node_token": "SyntheticParent", "title": "测试父节点"}
            if reference != "SyntheticParent":
                assert reference == url
                result.update(
                    obj_token=document_id, title="20261215_PID <实验>",
                    parent_node_token="OtherParent" if issue == "parent" else "SyntheticParent",
                )
        else:
            assert action == "+fetch" and command[command.index("--doc") + 1] == url
            if issue == "fetch-timeout" and calls.count("+fetch") == 1:
                raise TimeoutError
            content = "<title>错误</title>" if issue == "content" else readback
            result = {"document": {"document_id": document_id, "content": content}}
        return CommandResult(0, json.dumps({"ok": True, "data": result}).encode(), b"")

    async def exercise():
        def seed(tx):
            tx.create_session(snapshot.session)
            tx.put_note(sid, snapshot.note.model_copy(update={"hash": note.digest, "state": NoteState.READY}), 2000)
            return tx.set_target("7", "SyntheticParent", "测试父节点")

        target = await store.write(seed)
        wiki = WikiSync(store, exporter, WikiClient(runner=runner, resolver=lambda _: ("lark-cli.exe",)))
        first = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        await wiki.execute(sid, first)
        sync_id = first.sync.id
        first_state = "unknown" if issue == "fetch-timeout" else "partial"
        assert store.read(lambda rd: rd.sync(sid, sync_id)).state == first_state
        assert store.read(lambda rd: rd.sync_create_url(sid, sync_id)) == url
        assert store.read(lambda rd: rd.sync_receipt(sid, sync_id)) == (returned_id, issue == "warning", None)
        retry = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        assert retry.launch and retry.verify_only and retry.sync.id == sync_id
        await wiki.execute(sid, retry)
        matched = issue == "fetch-timeout"
        assert store.read(lambda rd: rd.sync(sid, sync_id)).state == ("succeeded" if matched else "partial")
        assert store.read(lambda rd: rd.sync_receipt(sid, sync_id))[0] == (document_id if matched else returned_id)

    try:
        asyncio.run(exercise())
    finally:
        store.close()
    assert calls.count("+create") == 1 and calls.count("+node-get") == 3
    assert calls.count("+fetch") == (0 if issue in ("parent", "id") else 2)


def test_whiteboard_receipt_compared_again_on_partial_retry(tmp_path):
    snapshot = sample_snapshot()
    snapshot.captures[0].analysis.formulas.pop()
    sid, cid = snapshot.session.id, snapshot.captures[0].id
    store = Store(tmp_path / "state.sqlite3")
    exporter = NoteExporter(tmp_path / "sessions")
    atomic_write(capture_file(exporter.sessions_dir, sid, cid), b"image")
    note = exporter.save(build_document(snapshot, sample_synthesis(), []))
    calls = []
    board_token = "different-mock-board"
    document_id = "SyntheticDoc"
    readback = None

    async def runner(command, **kwargs):
        nonlocal readback
        action = command[2]
        calls.append(action)
        if action == "+node-get":
            result = {"space_id": "7", "node_token": "SyntheticParent", "title": "测试父节点"}
            if command[4].endswith(document_id):
                result.update(parent_node_token="SyntheticParent", obj_token=document_id, title=readback.findtext("title"))
        elif action == "+create":
            readback = XML.fromstring("<doc>" + kwargs["data"].decode() + "</doc>")
            assert readback.findtext("whiteboard") == FLOWCHART
            readback.find("img").attrib = {"token": "synthetic-image"}
            readback.find("whiteboard").text = None
            result = {"document": {
                "document_id": document_id, "url": f"https://demo.feishu.cn/docx/{document_id}",
                "new_blocks": [{"block_type": "whiteboard", "block_token": "expected-mock-board"}],
            }}
        else:
            assert action == "+fetch"
            readback.find("whiteboard").attrib = {"token": board_token}
            result = {"document": {"document_id": document_id, "content": "".join(
                XML.tostring(child, encoding="unicode") for child in readback
            )}}
        return CommandResult(0, json.dumps({"ok": True, "data": result}).encode(), b"")

    async def exercise():
        nonlocal board_token

        def seed(tx):
            tx.create_session(snapshot.session)
            tx.put_note(sid, snapshot.note.model_copy(update={"hash": note.digest, "state": NoteState.READY}), 2000)
            return tx.set_target("7", "SyntheticParent", "测试父节点")

        target = await store.write(seed)
        wiki = WikiSync(store, exporter, WikiClient(runner=runner, resolver=lambda _: ("lark-cli.exe",)))
        first = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        await wiki.execute(sid, first)
        assert store.read(lambda rd: rd.sync(sid, first.sync.id)).state == "partial"
        assert store.read(lambda rd: rd.sync_receipt(sid, first.sync.id)) == (document_id, False, "expected-mock-board")
        retry = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        await wiki.execute(sid, retry)
        assert store.read(lambda rd: rd.sync(sid, first.sync.id)).state == "partial"
        board_token = "expected-mock-board"
        retry = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        await wiki.execute(sid, retry)
        duplicate = await store.write(lambda tx: wiki.prepare(tx, sid, target.id, note.digest))
        assert duplicate.status == 200 and duplicate.sync.id == first.sync.id

    try:
        asyncio.run(exercise())
    finally:
        store.close()
    assert calls.count("+create") == 1 and calls.count("+fetch") == 3
