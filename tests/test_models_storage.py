import asyncio
from contextlib import closing
import hashlib
import json
import sqlite3
from uuid import uuid4

from pydantic import ValidationError
import pytest

from app.config import IDEMPOTENCY_TTL_S, MODEL_REVISION, Settings
from app.models import (
    Analysis, Audio, Capture, Choice, Clock, Event, Gap, Segment, Session,
    SessionState, Start, Sync, SyncState, Window,
)
from app.storage import IdempotentResponse, Store, atomic_write, capture_file, note_digest


def uid():
    return str(uuid4())


def new_session():
    return Session(
        id=uid(), title="控制系统", audio=Audio(mode="system", loopback_id="loopback:0", mic_id=None),
        agent=None, window=Window(), state="recording", started_at="2026-12-15T12:00:00Z",
        end_ms=None, error=None,
    )


def segment(start, end):
    return Segment(id=uid(), start_ms=start, end_ms=end, text="增益 gain", lang="mixed", source="system")


def capture(cid, context=None):
    saved = context is not None
    return Capture(
        id=cid, state="skipped" if saved else "selecting", agent_id=None, window=Window(),
        at_ms=40_000 if saved else None, width=100 if saved else None, height=50 if saved else None,
        image_path=f"images/{cid}.png" if saved else None,
        image_url=f"/api/v1/sessions/{uid()}/captures/{cid}/image" if saved else None,
        context=context, analysis=None, error=None,
    )


@pytest.fixture
def store(tmp_path):
    repository = Store(tmp_path / "state.sqlite3")
    yield repository
    repository.close()


def test_config_honors_paths_and_pinned_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("MLA_MODEL_PATH", raising=False)
    monkeypatch.setenv("MLA_CUDA_DLL_DIR", str(tmp_path / "one"))
    monkeypatch.setenv("MLA_CUDA_DLL_DIRS", f"{tmp_path / 'one'};{tmp_path / 'two'}")
    settings = Settings.from_env()
    assert settings.database == tmp_path / "MultimodalLearningAssistant" / "state.sqlite3"
    assert settings.model_path.name == MODEL_REVISION
    assert settings.cuda_dll_dirs == (tmp_path / "one", tmp_path / "two")
    monkeypatch.setenv("MLA_MODEL_PATH", str(tmp_path / "override"))
    assert Settings.from_env().model_path == tmp_path / "override"


def test_closed_models_strict_inputs_and_window_defaults():
    start = Start.model_validate({
        "title": "  控制系统  ", "audio": {"mode": "system", "loopback_id": "loopback:0", "mic_id": None},
        "agent": None,
    })
    assert start.title == "控制系统"
    assert start.window == Window(before_ms=30_000, after_ms=15_000)
    with pytest.raises(ValidationError):
        Audio(mode="mix", loopback_id="loopback:0", mic_id=None)
    with pytest.raises(ValidationError):
        Window(before_ms="0")
    with pytest.raises(ValidationError):
        Window(after_ms=120_001)
    with pytest.raises(ValidationError):
        Window(other=0)
    with pytest.raises(ValidationError):
        Choice(id="codex", allow_send=1)
    with pytest.raises(ValidationError):
        Choice(id="codex", allow_send=False)
    with pytest.raises(ValidationError):
        segment(5, 5)


def test_event_payload_and_temporary_sequence():
    session = new_session()
    clock = Clock(elapsed_ms=100, finalized_ms=90, queue_ms=10)
    event = Event(session_id=session.id, seq=None, type="clock", data=clock, at_ms=100)
    assert Event.model_validate_json(event.model_dump_json()) == event
    with pytest.raises(ValidationError):
        Event(session_id=session.id, seq=2, type="clock", data=clock, at_ms=100)
    with pytest.raises(ValidationError):
        Event(session_id=session.id, seq=2, type="note.updated", data=session, at_ms=100)


def test_analysis_relation_alias_and_business_validation():
    raw = {
        "kind": "diagram", "title": "转子", "summary": "两个部件", "parts": [
            {"name": "轴", "location": "", "function": ""},
            {"name": "转子", "location": "", "function": ""},
        ],
        "relations": [{"from": "轴", "to": "转子", "description": "相连"}], "formulas": [],
        "code_blocks": [], "context_link": "", "evidence_ids": [], "uncertainties": [],
    }
    analysis = Analysis.model_validate(raw)
    assert analysis.model_dump(mode="json") == raw
    with pytest.raises(ValidationError):
        Analysis.model_validate({**raw, "kind": "mixed"})
    with pytest.raises(ValidationError):
        Analysis.model_validate({**raw, "parts": raw["parts"][:1]})


def test_wal_concurrent_writes_and_rollback(store):
    lesson = new_session()

    async def exercise():
        await store.write(lambda tx: tx.create_session(lesson))
        with pytest.raises(sqlite3.IntegrityError):
            await store.write(lambda tx: tx.create_session(new_session()))
        await asyncio.gather(*(
            store.write(lambda tx, index=index: tx.add_segment(lesson.id, segment(index, index + 1), index + 1))
            for index in range(1, 20)
        ))

        def fail_after_insert(tx):
            tx.add_segment(lesson.id, segment(30, 40), 40)
            raise RuntimeError("rollback")

        with pytest.raises(RuntimeError, match="rollback"):
            await store.write(fail_after_insert)
        return await store.write(lambda tx: tx.add_segment(lesson.id, segment(40, 41), 41))

    assert asyncio.run(exercise()).seq == 21
    assert store.read(lambda rd: [ev.seq for ev in rd.events_after(lesson.id, 19)]) == [20, 21]
    snapshot = store.read(lambda rd: rd.snapshot(lesson.id))
    assert snapshot.seq == 21
    assert [item.start_ms for item in snapshot.segments] == [*range(1, 20), 40]
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_context_boundaries_capture_expansion_and_ownership(store):
    lesson = new_session()
    captured_id = uid()
    segments = [segment(6_000, 10_000), segment(9_000, 11_000), segment(45_000, 48_000), segment(46_000, 47_000)]
    gap = Gap(start_ms=12_000, end_ms=13_000, source="loopback", reason="overflow")

    def save(tx):
        tx.create_session(lesson)
        for item in segments:
            tx.add_segment(lesson.id, item, item.end_ms)
        tx.add_gap(lesson.id, gap, 13_000)
        context = tx.context(lesson.id, 10_000, 46_000)
        tx.put_capture(lesson.id, capture(captured_id, context), 48_000)
        return tx.context(lesson.id, 10_000, 10_000)

    assert asyncio.run(store.write(save)).segments == []
    saved = store.read(lambda rd: rd.capture(lesson.id, captured_id))
    assert saved.context.segments == segments[1:3]
    assert saved.context.gaps == [gap]
    assert store.read(lambda rd: rd.capture(uid(), captured_id)) is None
    with sqlite3.connect(store.path) as connection:
        raw = json.loads(connection.execute("SELECT payload FROM captures").fetchone()[0])
        assert raw["context"]["segment_ids"] == [s.id for s in segments[1:3]]
        assert "segments" not in raw["context"]


def test_idempotency_target_reuse_and_interruption_recovery(store):
    lesson = new_session()
    selecting = capture(uid())
    key = uid()
    response = IdempotentResponse("POST", "/api/v1/sessions", "request", 201, {"id": lesson.id})

    def prepare(tx):
        tx.create_session(lesson)
        tx.put_capture(lesson.id, selecting, 10)
        tx.checkpoint(lesson.id, 30)
        original = tx.set_target("1", "SyntheticA", "测试 A")
        tx.set_target("2", "SyntheticB", "测试 B")
        assert original.id == tx.set_target("1", "SyntheticA", "测试 A").id
        sync = Sync(id=uid(), target_id=original.id, note_hash="a" * 64, state="creating", url=None, error=None)
        tx.put_sync(lesson.id, sync, 50)
        tx.put_idempotency(key, response, now=100)
        return sync

    sync = asyncio.run(store.write(prepare))
    assert store.read(lambda rd: rd.idempotency(key, now=100 + IDEMPOTENCY_TTL_S - 1)) == response
    assert store.read(lambda rd: rd.idempotency(key, now=100 + IDEMPOTENCY_TTL_S)) is None
    assert asyncio.run(store.write(lambda tx: tx.recover())) == [lesson.id]
    assert asyncio.run(store.write(lambda tx: tx.recover())) == []
    snapshot = store.read(lambda rd: rd.snapshot(lesson.id))
    assert snapshot.session.state == SessionState.INTERRUPTED
    assert snapshot.elapsed_ms == 50
    assert snapshot.captures[0].state == "cancelled"
    assert snapshot.syncs[0].id == sync.id
    assert snapshot.syncs[0].state == SyncState.UNKNOWN
    assert snapshot.seq == 6


def test_auto_capture_schema_upgrade_preserves_legacy_payloads(tmp_path):
    database = tmp_path / "state.sqlite3"
    store = Store(database)
    lesson = new_session()
    item = capture(uid())
    key = uid()
    legacy = item.model_dump(mode="json")
    for name in ("source", "trigger", "trigger_reason"):
        del legacy[name]
    reply = IdempotentResponse("POST", f"/api/v1/sessions/{lesson.id}/captures", "old", 202, legacy)

    def seed(tx):
        tx.create_session(lesson)
        tx.put_capture(lesson.id, item, 10)
        tx.put_idempotency(key, reply, now=100)

    asyncio.run(store.write(seed))
    store.close()
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE auto_capture_region")
        connection.execute("UPDATE captures SET payload = ?", (json.dumps(legacy),))
        old_event = json.loads(connection.execute("SELECT payload FROM events WHERE seq = 2").fetchone()[0])
        old_event["data"] = legacy
        connection.execute("UPDATE events SET payload = ? WHERE seq = 2", (json.dumps(old_event),))
    store = Store(database)
    try:
        assert store.read(lambda rd: rd.monitor_region()) is None
        assert store.read(lambda rd: rd.capture(lesson.id, item.id)) == item
        assert store.read(lambda rd: rd.events_after(lesson.id, 1))[0].data == item
        assert store.read(lambda rd: rd.idempotency(key, now=101)).body == item.model_dump(mode="json")
        with closing(sqlite3.connect(database)) as connection:
            assert json.loads(connection.execute("SELECT payload FROM captures").fetchone()[0]) == legacy
            assert json.loads(connection.execute("SELECT payload FROM events WHERE seq = 2").fetchone()[0]) == old_event
    finally:
        store.close()


def test_wiki_receipt_schema_upgrade_preserves_existing_receipt(tmp_path):
    database = tmp_path / "state.sqlite3"
    store = Store(database)
    session = new_session()

    def seed(tx):
        tx.create_session(session)
        target = tx.set_target("7", "SyntheticParent", "旧同步目标")
        sync = Sync(
            id=uid(), target_id=target.id, note_hash="a" * 64, state="partial", url=None, error=None,
        )
        tx.put_sync(session.id, sync, 10, document_id="SyntheticDoc", create_warnings=True)
        return sync

    try:
        sync = asyncio.run(store.write(seed))
    finally:
        store.close()
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("ALTER TABLE syncs DROP COLUMN whiteboard_token")
        connection.execute("ALTER TABLE syncs DROP COLUMN create_url")

    upgraded = Store(database)
    try:
        assert upgraded.read(lambda rd: rd.sync_receipt(session.id, sync.id)) == ("SyntheticDoc", True, None)
        assert upgraded.read(lambda rd: rd.sync_create_url(session.id, sync.id)) is None
        assert upgraded.read(lambda rd: rd.sync(session.id, sync.id)) == sync
    finally:
        upgraded.close()


def test_atomic_file_and_note_digest(tmp_path):
    sid = uid()
    first, last = sorted((capture_file(tmp_path, sid, uid()), capture_file(tmp_path, sid, uid())))
    atomic_write(first, b"before")
    atomic_write(first, b"after")
    atomic_write(last, b"last")
    assert set(first.parent.iterdir()) == {first, last}
    combined = "".join(hashlib.sha256(value).hexdigest() for value in (b"markdown", b"after", b"last"))
    assert note_digest(b"markdown", [last, first]) == hashlib.sha256(combined.encode("ascii")).hexdigest()
    with pytest.raises(ValidationError):
        capture_file(tmp_path, "..", uid())
