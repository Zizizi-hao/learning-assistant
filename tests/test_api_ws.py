import asyncio
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from io import BytesIO
import json
from time import perf_counter_ns, sleep
from uuid import uuid4
from xml.etree import ElementTree as XML
from zipfile import ZipFile

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest
from starlette.websockets import WebSocketDisconnect

from app.audio import AudioUnavailable, LessonClock
from app.capture import SelectedImage
from app.capture.monitor import DesktopSample, TopologyChanged, frame_features
from app.config import ORIGIN, Settings
from app.main import create_app
from app.exporter import NoteExporter, build_document
from app.models import Agent, Analysis, Device, Monitor, Note, Region, Segment, Session, Synthesis, Window
from app.storage import Store, atomic_write, note_digest


def uid():
    return str(uuid4())


def request_header(key=None):
    return {"Idempotency-Key": key or uid(), "Origin": ORIGIN}


def ws(path):
    return ORIGIN.replace("http://", "ws://", 1) + path


def until(query, predicate, timeout=4):
    for _ in range(int(timeout / 0.02)):
        response = query()
        if predicate(response):
            return response
        sleep(0.02)
    pytest.fail(f"等待状态更新超时：{response}")


class Decoder:
    def __init__(self, settings):
        pass

    def warmup(self):
        return 0.01


class Devices:
    def list(self):
        return [Device(
            id="loopback:0", kind="loopback", label="虚拟回环", default=True,
            sample_rate=48000, channels=2,
        )]


class Audio:
    def __init__(self, devices, selection, on_frame, on_gap, on_loss, on_cut):
        self.clock = LessonClock(perf_counter_ns() - 1_000_000_000)
        self.on_cut = on_cut

    def switch(self, selection):
        if selection.mic_id:
            raise AudioUnavailable("虚拟麦克风不可用。")
        timestamp = self.clock.at()
        self.on_cut(timestamp)
        return timestamp

    def close(self, end_ms=None):
        return end_ms


class Worker:
    def __init__(self, decoder, on_final, on_partial, on_error):
        self.final = on_final
        self.partial = on_partial
        self.fail = on_error

    def status(self):
        return 10_000, 0

    def feed(self, frame):
        pass

    def cut(self, at_ms):
        pass

    def close(self, end_ms, timeout):
        return True


class Agents:
    async def probe(self, refresh=False):
        return [Agent(
            id="codex", label="Codex", status="ready", version="0.1.0",
            capabilities=["image", "json", "synthesis"], reason=None,
        )]

    async def eligible(self, choice, synthesis=False):
        return choice.id == "codex"

    async def invoke(self, choice, request):
        if request.task == "synthesis":
            return Synthesis(
                summary="考察 PID 的闭环稳定性。", key_points=[], questions=[], core_conclusions=["分析闭环误差"],
                sections=[{"topic": "PID", "points": ["比例反馈"]}],
                flowchart_mermaid='flowchart LR\nA["误差"] --> B["比例反馈"]',
            )
        return Analysis(
            kind="formula", title="PID", summary="比例和积分项",
            parts=[], relations=[], formulas=[{"latex": "u=K_p e", "explanation": "比例项", "symbols": []}],
            code_blocks=[], context_link="对应比例反馈",
            evidence_ids=[item.id for item in request.context.segments], uncertainties=[],
        )


class Wiki:
    available = True

    def __init__(self):
        self.creates = 0

    async def resolve(self, parent, space_id=None):
        return "7", "SyntheticParent", "测试父节点"

    async def create(self, target, directory, expected):
        self.creates += 1
        assert expected.images == 1
        assert "u=K_p e" in expected.formulas
        assert expected.whiteboard
        return "SyntheticDoc", "https://test.feishu.cn/docx/SyntheticDoc", False, "synthetic-board"

    async def verify(self, target, reference, document_id, expected, whiteboard_token):
        root = XML.fromstring(f"<doc>{expected.content}</doc>")
        image, board = root.find("img"), root.find("whiteboard")
        image.attrib = {"src": "synthetic-image"}
        root.find("p/span[@text-color='gray']").set("text-color", "rgb(143,149,158)")
        board.attrib = {"token": "synthetic-board"}
        board.text = None
        readback = "".join(XML.tostring(child, encoding="unicode") for child in root)
        if document_id == "SyntheticDoc" and expected.matches(readback, whiteboard_token):
            return document_id
        return None


async def choose_image(path, clock):
    await asyncio.sleep(0.03)
    atomic_write(path, b"\x89PNG\r\n\x1a\n")
    return SelectedImage(1000, 60, 40)


def test_app(tmp_path, *, selector=choose_image, **dependencies):
    assets = tmp_path / "dist" / "assets"
    assets.mkdir(parents=True)
    (assets.parent / "index.html").write_text("<p>MVP</p>", encoding="utf-8")
    (assets / "main.js").write_text("console.log('MVP')", encoding="utf-8")
    settings = Settings(tmp_path / "local", tmp_path / "model", frontend_dist=assets.parent)
    defaults = dict(decoder_factory=Decoder, audio_factory=Audio, worker_factory=Worker,
                    selector=selector, devices=Devices(), agents=Agents(), wiki_client=Wiki())
    return create_app(settings, **(defaults | dependencies))


test_app.__test__ = False


DEFAULT_BODY = {
    "title": " 控制原理 ",
    "audio": {"mode": "system", "loopback_id": "loopback:0", "mic_id": None},
    "agent": {"id": "codex", "allow_send": True},
    "window": {"before_ms": 1000, "after_ms": 0},
}


def test_auto_capture_api_monitor_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(import_module("app.api.runtime"), "SAMPLE_INTERVAL_S", 0.04)
    monkeypatch.setattr("app.capture.monitor.STABLE_S", 0.03)
    monkeypatch.setattr("app.capture.monitor.VISUAL_COOLDOWN_S", 0)
    monkeypatch.setattr("app.capture.monitor.SPEECH_COOLDOWN_S", 0)
    region = Region(left=-64, top=0, width=64, height=64, monitors=[
        Monitor(name="test", left=-64, top=0, width=128, height=64, dpi_x=120, dpi_y=120, primary=True),
    ])
    chosen = region
    topology_changed = False
    image = Image.fromarray(np.random.default_rng(0).integers(0, 256, (64, 64), dtype=np.uint8))
    calls = []

    class RecordingAgents(Agents):
        async def invoke(self, choice, request):
            calls.append(request.task)
            return await super().invoke(choice, request)

    async def choose_region():
        return chosen

    def verify_region(value):
        assert value == region
        if topology_changed:
            raise TopologyChanged()

    def sample(value):
        verify_region(value)
        picture = image
        return DesktopSample(picture, frame_features(picture), perf_counter_ns())

    app = test_app(tmp_path, region_selector=choose_region, desktop_sampler=sample,
                   region_validator=verify_region, agents=RecordingAgents())
    with TestClient(app, base_url=ORIGIN) as client:
        auto = "/api/v1/auto-capture"
        assert client.get(auto).json()["state"] == "disabled"
        assert client.put(auto, json={"enabled": True}, headers=request_header()).status_code == 409
        assert client.post(auto + "/select", json={}, headers=request_header()).json()["region"] == region.model_dump()
        chosen = None
        assert client.post(auto + "/select", json={}, headers=request_header()).json()["region"] == region.model_dump()
        assert client.put(auto, json={"enabled": True}, headers=request_header()).json()["state"] == "armed"
        until(lambda: client.get("/api/v1/health").json(), lambda item: item["asr"] == "ready")
        session = client.post("/api/v1/sessions", json={**DEFAULT_BODY, "agent": None}, headers=request_header()).json()
        endpoint = f"/api/v1/sessions/{session['id']}"
        assert client.get(auto).json()["state"] == "monitoring"
        sleep(0.15)

        def capture_page(seed, count):
            nonlocal image
            image = Image.fromarray(np.random.default_rng(seed).integers(0, 256, (64, 64), dtype=np.uint8))
            items = until(lambda: client.get(endpoint).json()["captures"], lambda items: len(items) == count)
            result = next(item for item in items if item["state"] == "candidate" and item["id"] not in handled)
            handled.add(result["id"])
            return result

        handled = set()
        one = capture_page(1, 1)
        assert one["trigger"] == "visual" and one["source"] == "auto" and not calls
        worker = app.state.runtime.live.worker
        worker.final(Segment(id=uid(), start_ms=100, end_ms=200, text="注意看这个公式", lang="zh", source="system"))
        first = f"{endpoint}/captures/{one['id']}"
        both = until(lambda: client.get(first).json(), lambda item: item["trigger"] == "both")
        assert (both["id"], both["at_ms"], both["image_path"]) == (one["id"], one["at_ms"], one["image_path"])
        assert client.post(first + "/analyze", json={"agent": DEFAULT_BODY["agent"]}, headers=request_header()).status_code == 409
        assert client.post(first + "/accept", json={}, headers=request_header()).status_code == 422
        assert client.post(first + "/accept", json={"agent": None}, headers=request_header()).json()["state"] == "skipped"
        assert not calls
        two = capture_page(2, 2)
        second = f"{endpoint}/captures/{two['id']}"
        assert client.post(second + "/accept", json={"agent": DEFAULT_BODY["agent"]}, headers=request_header()).status_code == 202
        until(lambda: client.get(second).json(), lambda item: item["state"] == "ready")
        assert calls == ["screenshot"]
        three = capture_page(3, 3)
        third = f"{endpoint}/captures/{three['id']}"
        dismiss_key = request_header()
        dismissed = client.post(third + "/dismiss", json={}, headers=dismiss_key).json()
        assert dismissed["state"] == "dismissed" and dismissed["image_path"] is None
        assert client.post(third + "/dismiss", json={}, headers=dismiss_key).json() == dismissed
        assert client.post(third + "/accept", json={"agent": None}, headers=request_header()).status_code == 409
        assert client.get(third + "/image").status_code == 404
        assert not (tmp_path / "local" / "sessions" / session["id"] / three["image_path"]).exists()
        four = capture_page(4, 4)
        five = capture_page(5, 5)
        topology_changed = True
        until(lambda: client.get(auto).json(), lambda item: item["state"] == "paused")
        assert client.post(endpoint + "/stop", json={}, headers=request_header()).status_code == 202
        ended = until(lambda: client.get(endpoint).json(), lambda item: item["session"]["state"] == "ended")
        assert sum(item["state"] == "candidate" for item in ended["captures"]) == 2
        assert calls == ["screenshot"]
        with ZipFile(BytesIO(client.get(endpoint + "/note.zip").content)) as archive:
            assert set(archive.namelist()) == {"note.md", one["image_path"], two["image_path"]}
        assert client.post(endpoint + "/captures/dismiss-candidates", json={}, headers=request_header()).json() == {"dismissed": 2}
        assert client.post(endpoint + "/captures/dismiss-candidates", json={}, headers=request_header()).json() == {"dismissed": 0}
        assert client.get(endpoint + "/note").json()["hash"] == ended["note"]["hash"]
        assert not (tmp_path / "local" / "sessions" / session["id"] / four["image_path"]).exists()
        assert not (tmp_path / "local" / "sessions" / session["id"] / five["image_path"]).exists()
    with TestClient(app, base_url=ORIGIN) as client:
        status = client.get(auto).json()
        assert status["state"] == "disabled" and status["region"] == region.model_dump()
        assert client.post(auto + "/clear", json={}, headers=request_header()).json()["region"] is None


def test_complete_rest_ws_replay_and_wiki_mock(tmp_path):
    app = test_app(tmp_path)
    with TestClient(app, base_url=ORIGIN) as client:
        until(lambda: client.get("/api/v1/health").json(), lambda item: item["asr"] == "ready")
        assert client.get("/").status_code == 200
        assert client.get("/assets/main.js").headers["cache-control"] == "no-store"
        assert client.get("/api/v1/audio/devices").json()["devices"][0]["id"] == "loopback:0"
        assert client.get("/api/v1/agents?refresh=true").json()["agents"][0]["status"] == "ready"
        target = client.put("/api/v1/wiki-target", headers=request_header(), json={"parent": "SyntheticParent"})
        assert target.status_code == 200
        assert set(target.json()["target"]) == {"id", "parent_title", "identity"}

        key = uid()

        def open_session():
            return client.post("/api/v1/sessions", json=DEFAULT_BODY, headers=request_header(key))

        with ThreadPoolExecutor(2) as pool:
            first, repeat = list(pool.map(lambda _: open_session(), range(2)))
        assert first.status_code == repeat.status_code == 201
        assert first.json() == repeat.json()
        sid = first.json()["id"]
        endpoint = f"/api/v1/sessions/{sid}"
        assert first.json()["title"] == "控制原理"
        assert client.get("/api/v1/sessions").json()["sessions"] == [first.json()]
        assert client.get(endpoint).json()["seq"] == 1
        conflict = client.post("/api/v1/sessions", json={**DEFAULT_BODY, "title": "其他课程"}, headers=request_header(key))
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "KEY_CONFLICT"
        assert open_session().json()["id"] == sid

        websocket_headers = {"Origin": ORIGIN}
        with client.websocket_connect(ws(f"{endpoint}/events?after=0"), headers=websocket_headers) as socket:
            assert socket.receive_json()["type"] == "session.updated"
            segment = Segment(id=uid(), start_ms=40, end_ms=500, text="比例 feedback", lang="mixed", source="system")
            app.state.runtime.live.worker.final(segment)
            while (event := socket.receive_json())["seq"] is None:
                pass
            assert event["seq"] == 2 and event["type"] == "transcript.final"
            assert event["data"]["id"] == segment.id

        selected = client.post(f"{endpoint}/captures", json={}, headers=request_header())
        assert selected.status_code == 202
        assert selected.json()["state"] == "selecting"
        cid = selected.json()["id"]
        capture = until(
            lambda: client.get(f"{endpoint}/captures/{cid}").json(), lambda item: item["state"] == "ready",
        )
        assert capture["analysis"]["evidence_ids"] == [segment.id]
        assert client.get(capture["image_url"]).headers["content-type"] == "image/png"
        assert client.get(f"/api/v1/sessions/{uid()}/captures/{cid}").status_code == 404

        stop = client.post(f"{endpoint}/stop", json={}, headers=request_header())
        assert stop.status_code == 202 and stop.json()["state"] == "stopping"
        final = until(lambda: client.get(endpoint).json(), lambda item: item["session"]["state"] == "ended")
        assert final["elapsed_ms"] == stop.json()["end_ms"]
        assert final["note"]["state"] == "ready"
        assert client.post(f"{endpoint}/stop", json={}, headers=request_header()).status_code == 200
        md = client.get(f"{endpoint}/note.md")
        assert "比例反馈" in md.text and f"images/{cid}.png" in md.text
        with ZipFile(BytesIO(client.get(f"{endpoint}/note.zip").content)) as archive:
            assert archive.namelist() == ["note.md", f"images/{cid}.png"]

        with client.websocket_connect(ws(f"{endpoint}/events?after=2"), headers=websocket_headers) as socket:
            replay = [socket.receive_json() for _ in range(final["seq"] - 2)]
            assert [event["seq"] for event in replay] == list(range(3, final["seq"] + 1))
        sync_body = {"target_id": target.json()["target"]["id"], "note_hash": final["note"]["hash"]}
        queued = client.post(f"{endpoint}/syncs", json=sync_body, headers=request_header())
        assert queued.status_code == 202
        sync_id = queued.json()["id"]
        result = until(
            lambda: client.get(f"{endpoint}/syncs/{sync_id}").json(), lambda item: item["state"] == "succeeded",
        )
        assert result["url"].endswith("/SyntheticDoc")
        duplicate = client.post(f"{endpoint}/syncs", json=sync_body, headers=request_header())
        assert duplicate.status_code == 200 and duplicate.json()["id"] == sync_id
        assert app.state.runtime.wiki.client.creates == 1

        retry = client.post(
            f"{endpoint}/captures/{cid}/analyze", json={"agent": DEFAULT_BODY["agent"]}, headers=request_header(),
        )
        assert retry.status_code == 202
        until(lambda: client.get(f"{endpoint}/captures/{cid}").json(), lambda item: item["state"] == "ready")
        assert client.get(f"{endpoint}/note").json()["state"] == "stale"
        assert client.get(f"{endpoint}/note.md").status_code == 200
        regen = client.post(f"{endpoint}/note", json={"agent": None}, headers=request_header())
        assert regen.status_code == 202
        until(lambda: client.get(f"{endpoint}/note").json(), lambda item: item["state"] == "ready")


def test_origin_strict_models_failed_switch_and_ws_close_codes(tmp_path):
    async def blocked_selection(path, clock):
        await asyncio.Event().wait()

    app = test_app(tmp_path, selector=blocked_selection)
    with TestClient(app, base_url=ORIGIN) as client:
        until(lambda: client.get("/api/v1/health").json(), lambda item: item["asr"] == "ready")
        denied = client.post(
            "/api/v1/sessions", headers={"Idempotency-Key": uid(), "Origin": "https://example.test"},
            json=DEFAULT_BODY,
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "ORIGIN_DENIED"
        assert "access-control-allow-origin" not in denied.headers
        assert denied.headers["cross-origin-resource-policy"] == "same-origin"
        assert client.get("/api/v1/health", headers={"Host": "localhost:8765"}).status_code == 403
        assert client.post("/api/v1/sessions", json=DEFAULT_BODY).status_code == 422
        invalid = client.post(
            "/api/v1/sessions", headers=request_header(), json={**DEFAULT_BODY, "other": True},
        )
        assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "INVALID_INPUT"
        partial_window = client.post(
            "/api/v1/sessions", headers=request_header(), json={**DEFAULT_BODY, "window": {"before_ms": 1000}},
        )
        assert partial_window.status_code == 422
        opened = client.post("/api/v1/sessions", headers=request_header(), json=DEFAULT_BODY)
        endpoint = f"/api/v1/sessions/{opened.json()['id']}"
        change = client.patch(endpoint, headers=request_header(), json={
            "agent": None, "audio": {"mode": "mic", "mic_id": "mic:0", "loopback_id": None},
        })
        assert change.status_code == 503
        current = client.get(endpoint).json()
        assert current["session"]["agent"] == DEFAULT_BODY["agent"]
        assert current["seq"] == 1

        queued = client.post(f"{endpoint}/captures", json={}, headers=request_header())
        second = client.post(f"{endpoint}/captures", json={}, headers=request_header())
        assert second.status_code == 409 and second.json()["error"]["code"] == "CAPTURE_BUSY"
        assert client.post(f"{endpoint}/stop", json={}, headers=request_header()).status_code == 202
        item = until(
            lambda: client.get(f"{endpoint}/captures/{queued.json()['id']}").json(),
            lambda value: value["state"] == "cancelled",
        )
        assert item["image_url"] is None
        choices = [
            (f"{endpoint}/events?after=0", {"Origin": "https://example.test"}, 4403),
            (f"{endpoint}/events?after=1000", {"Origin": ORIGIN}, 4409),
            (f"{endpoint}/events?after=x", {"Origin": ORIGIN}, 4409),
            (f"/api/v1/sessions/{uid()}/events?after=0", {"Origin": ORIGIN}, 4404),
        ]
        for path, headers, code in choices:
            with pytest.raises(WebSocketDisconnect) as disconnect:
                with client.websocket_connect(ws(path), headers=headers) as socket:
                    socket.receive_json()
            assert disconnect.value.code == code


def test_idempotency_survives_app_restart(tmp_path):
    app = test_app(tmp_path)
    key = uid()
    with TestClient(app, base_url=ORIGIN) as client:
        until(lambda: client.get("/api/v1/health").json(), lambda item: item["asr"] == "ready")
        first = client.post("/api/v1/sessions", json=DEFAULT_BODY, headers=request_header(key))
    with TestClient(app, base_url=ORIGIN) as client:
        repeated = client.post("/api/v1/sessions", json=DEFAULT_BODY, headers=request_header(key))
        assert repeated.status_code == first.status_code == 201
        assert repeated.json() == first.json()
        assert client.get(f"/api/v1/sessions/{first.json()['id']}").json()["session"]["state"] == "interrupted"


def test_legacy_note_remains_downloadable_and_requires_regeneration(tmp_path):
    app = test_app(tmp_path)
    sid = uid()
    endpoint = f"/api/v1/sessions/{sid}"
    session = Session(
        id=sid, title="旧课程", state="ended", started_at="2026-12-15T01:00:00Z", end_ms=2000,
        audio=DEFAULT_BODY["audio"], agent=None, window=Window(), error=None,
    )
    data_dir = tmp_path / "local"
    directory = data_dir / "sessions" / sid
    store = Store(data_dir / "state.sqlite3")
    old_markdown = "# 旧课程\n\n## 时间轴与截图解析\n\n旧格式备份。\n".encode()
    old_hash = note_digest(old_markdown, [])

    async def seed():
        def insert(tx):
            tx.create_session(session)
            tx.put_note(sid, Note(state="ready", hash=old_hash, generated_at=None, warnings=[], error=None), 2000)
            return tx.set_target("7", "SyntheticParent", "旧同步目标")

        return await store.write(insert)

    try:
        target = asyncio.run(seed())
        snapshot = store.read(lambda reader: reader.snapshot(sid))
        old_synthesis = Synthesis(summary="", key_points=[], questions=[])
        legacy_document = build_document(snapshot, old_synthesis, []).model_dump(mode="json", exclude={
            "core_conclusions", "sections", "flowchart_mermaid",
        })
        legacy_document["key_points"] = ["旧模型允许更长的要点" * 30]
        atomic_write(directory / "note.json", json.dumps(legacy_document).encode())
        atomic_write(directory / "note.md", old_markdown)
        with pytest.raises(ValueError):
            NoteExporter(data_dir / "sessions").read(sid, old_hash)
    finally:
        store.close()

    with TestClient(app, base_url=ORIGIN) as client:
        stale = until(lambda: client.get(f"{endpoint}/note").json(), lambda note: note["state"] == "stale")
        assert stale["hash"] == old_hash
        assert client.get(f"{endpoint}/note.md").content == old_markdown
        with ZipFile(BytesIO(client.get(f"{endpoint}/note.zip").content)) as archive:
            assert archive.read("note.md") == old_markdown
        sync = client.post(f"{endpoint}/syncs", headers=request_header(), json={
            "target_id": target.id, "note_hash": old_hash,
        })
        assert sync.status_code == 409 and sync.json()["error"]["code"] == "NOTE_STALE"
        assert app.state.runtime.wiki.client.creates == 0
        assert client.post(f"{endpoint}/note", json={"agent": None}, headers=request_header()).status_code == 202
        ready = until(lambda: client.get(f"{endpoint}/note").json(), lambda note: note["state"] == "ready")
        assert ready["hash"] != old_hash
        assert "## 分层总结" in client.get(f"{endpoint}/note.md").text
