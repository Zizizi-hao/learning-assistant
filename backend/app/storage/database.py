import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from typing import TypeVar
from uuid import uuid4

from app.config import IDEMPOTENCY_TTL_S
from app.models import (
    Capture, CaptureState, Context, Event, EventType, Gap, Note, NoteState, Problem,
    Region, Resource, Segment, Session, SessionState, Snapshot, Sync, SyncState, Target,
)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class WikiTargetRecord:
    target: Target
    space_id: str
    node_token: str


@dataclass(frozen=True, slots=True)
class IdempotentResponse:
    method: str
    path: str
    request_hash: str
    status: int
    body: dict


class Reader:
    def __init__(self, connection: sqlite3.Connection):
        self._db = connection

    def _model(self, model: type[T], sql: str, *params: object) -> T | None:
        row = self._db.execute(sql, params).fetchone()
        return model.model_validate_json(row[0]) if row is not None else None

    def _models(self, model: type[T], sql: str, *params: object) -> list[T]:
        return [model.model_validate_json(row[0]) for row in self._db.execute(sql, params)]

    def session(self, sid: str) -> Session | None:
        return self._model(Session, "SELECT payload FROM sessions WHERE id = ?", sid)

    def sessions(self) -> list[Session]:
        return self._models(Session, "SELECT payload FROM sessions ORDER BY started_at DESC, id DESC")

    def active_session(self) -> Session | None:
        return self._model(
            Session, "SELECT payload FROM sessions WHERE state IN ('recording', 'stopping')"
        )

    def _capture(self, sid: str, payload: str) -> Capture:
        data = json.loads(payload)
        if data["context"] is not None:
            context = data["context"]
            segment_ids = context.pop("segment_ids")
            if segment_ids:
                segments = {
                    row[0]: json.loads(row[1])
                    for row in self._db.execute(
                        """SELECT segments.id, segments.payload FROM segments
                           JOIN json_each(?) AS selected ON segments.id = selected.value
                           WHERE session_id = ?""",
                        (json.dumps(segment_ids), sid),
                    )
                }
                context["segments"] = [segments[segment_id] for segment_id in segment_ids]
            else:
                context["segments"] = []
        return Capture.model_validate(data)

    def capture(self, sid: str, cid: str) -> Capture | None:
        row = self._db.execute(
            "SELECT payload FROM captures WHERE session_id = ? AND id = ?", (sid, cid)
        ).fetchone()
        return self._capture(sid, row[0]) if row else None

    def selecting(self, sid: str) -> Capture | None:
        row = self._db.execute(
            "SELECT payload FROM captures WHERE session_id = ? AND state = 'selecting'", (sid,)
        ).fetchone()
        return self._capture(sid, row[0]) if row else None

    def monitor_region(self) -> Region | None:
        return self._model(Region, "SELECT payload FROM auto_capture_region WHERE id = 1")

    def dismissed_images(self) -> list[tuple[str, str]]:
        return self._db.execute("SELECT session_id, id FROM captures WHERE state = 'dismissed'").fetchall()

    def note(self, sid: str) -> Note | None:
        return self._model(Note, "SELECT payload FROM notes WHERE session_id = ?", sid)

    def sync(self, sid: str, sync_id: str) -> Sync | None:
        return self._model(Sync, "SELECT payload FROM syncs WHERE session_id = ? AND id = ?", sid, sync_id)

    def sync_for(self, sid: str, target_id: str, note_hash: str) -> Sync | None:
        return self._model(
            Sync, "SELECT payload FROM syncs WHERE session_id = ? AND target_id = ? AND note_hash = ?",
            sid, target_id, note_hash,
        )

    def sync_receipt(self, sid: str, sync_id: str) -> tuple[str | None, bool, str | None]:
        row = self._db.execute(
            "SELECT document_id, create_warnings, whiteboard_token FROM syncs WHERE session_id = ? AND id = ?",
            (sid, sync_id),
        ).fetchone()
        return (row[0], bool(row[1]), row[2]) if row else (None, False, None)

    def sync_create_url(self, sid: str, sync_id: str) -> str | None:
        row = self._db.execute(
            "SELECT create_url FROM syncs WHERE session_id = ? AND id = ?", (sid, sync_id),
        ).fetchone()
        return row[0] if row else None

    def target(self, target_id: str | None = None) -> WikiTargetRecord | None:
        if target_id is None:
            row = self._db.execute(
                "SELECT payload, space_id, node_token FROM wiki_target WHERE current = 1"
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT payload, space_id, node_token FROM wiki_target WHERE id = ?", (target_id,)
            ).fetchone()
        return WikiTargetRecord(Target.model_validate_json(row[0]), row[1], row[2]) if row else None

    def context(self, sid: str, start_ms: int, end_ms: int) -> Context:
        segments = []
        gaps = []
        if start_ms < end_ms:
            segments = self._models(
                Segment, """SELECT payload FROM segments WHERE session_id = ? AND start_ms < ?
                            AND end_ms > ? ORDER BY start_ms, id""",
                sid, end_ms, start_ms,
            )
            gaps = self._models(
                Gap, """SELECT payload FROM gaps WHERE session_id = ? AND start_ms < ?
                        AND end_ms > ? ORDER BY start_ms, id""",
                sid, end_ms, start_ms,
            )
        return Context(start_ms=start_ms, end_ms=end_ms, segments=segments, gaps=gaps)

    def snapshot(self, sid: str, live_elapsed_ms: int = 0) -> Snapshot | None:
        row = self._db.execute(
            "SELECT payload, seq, elapsed_ms FROM sessions WHERE id = ?", (sid,)
        ).fetchone()
        if row is None:
            return None
        session = Session.model_validate_json(row[0])
        return Snapshot(
            session=session, seq=row[1],
            elapsed_ms=session.end_ms if session.end_ms is not None else max(row[2], live_elapsed_ms),
            segments=self._models(
                Segment, "SELECT payload FROM segments WHERE session_id = ? ORDER BY start_ms, id", sid,
            ),
            gaps=self._models(Gap, "SELECT payload FROM gaps WHERE session_id = ? ORDER BY start_ms, id", sid),
            captures=[
                self._capture(sid, capture[0])
                for capture in self._db.execute(
                    "SELECT payload FROM captures WHERE session_id = ? ORDER BY at_ms, id", (sid,)
                )
            ],
            note=self.note(sid),
            syncs=self._models(Sync, "SELECT payload FROM syncs WHERE session_id = ? ORDER BY rowid", sid),
        )

    def seq(self, sid: str) -> int | None:
        row = self._db.execute("SELECT seq FROM sessions WHERE id = ?", (sid,)).fetchone()
        return row[0] if row else None

    def events_after(self, sid: str, seq: int, limit: int = 256) -> list[Event]:
        return self._models(
            Event, "SELECT payload FROM events WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            sid, seq, limit,
        )

    def idempotency(self, key: str, now: float | None = None) -> IdempotentResponse | None:
        cutoff = (time.time() if now is None else now) - IDEMPOTENCY_TTL_S
        row = self._db.execute(
            """SELECT method, path, request_hash, status, response
               FROM idempotency WHERE key = ? AND created_at > ?""",
            (key, cutoff),
        ).fetchone()
        if row is None:
            return None
        body = json.loads(row[4])
        if row[0] == "POST" and (row[1].endswith("/captures") or row[1].endswith("/analyze")):
            body.setdefault("source", "manual")
            body.setdefault("trigger", None)
            body.setdefault("trigger_reason", None)
        return IdempotentResponse(*row[:4], body)


class Transaction(Reader):
    def set_monitor_region(self, region: Region | None) -> None:
        if region is None:
            self._db.execute("DELETE FROM auto_capture_region WHERE id = 1")
        else:
            self._db.execute("INSERT INTO auto_capture_region VALUES (1, ?) "
                             "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload", (region.model_dump_json(),))

    def _emit(self, sid: str, event_type: EventType, at_ms: int, data: Resource) -> Event:
        seq = self._db.execute(
            """UPDATE sessions SET seq = seq + 1, elapsed_ms = max(elapsed_ms, ?)
               WHERE id = ? RETURNING seq""",
            (at_ms, sid),
        ).fetchone()
        if seq is None:
            raise LookupError(sid)
        event = Event(session_id=sid, seq=seq[0], type=event_type, at_ms=at_ms, data=data)
        self._db.execute("INSERT INTO events VALUES (?, ?, ?)", (sid, seq[0], event.model_dump_json()))
        return event

    def create_session(self, session: Session) -> Event:
        self._db.execute(
            "INSERT INTO sessions (id, state, started_at, payload) VALUES (?, ?, ?, ?)",
            (session.id, session.state, session.started_at, session.model_dump_json()),
        )
        self._db.execute("INSERT INTO notes VALUES (?, ?)", (session.id, Note.idle().model_dump_json()))
        return self._emit(session.id, "session.updated", 0, session)

    def update_session(self, session: Session, at_ms: int) -> Event:
        self._db.execute(
            "UPDATE sessions SET state = ?, payload = ? WHERE id = ?",
            (session.state, session.model_dump_json(), session.id),
        )
        return self._emit(session.id, "session.updated", at_ms, session)

    def checkpoint(self, sid: str, elapsed_ms: int) -> None:
        self._db.execute(
            "UPDATE sessions SET elapsed_ms = max(elapsed_ms, ?) WHERE id = ?", (elapsed_ms, sid)
        )

    def add_segment(self, sid: str, segment: Segment, at_ms: int) -> Event:
        self._db.execute(
            "INSERT INTO segments VALUES (?, ?, ?, ?, ?)",
            (segment.id, sid, segment.start_ms, segment.end_ms, segment.model_dump_json()),
        )
        self.checkpoint(sid, segment.end_ms)
        return self._emit(sid, "transcript.final", at_ms, segment)

    def add_gap(self, sid: str, gap: Gap, at_ms: int) -> Event:
        self._db.execute(
            "INSERT INTO gaps (session_id, start_ms, end_ms, payload) VALUES (?, ?, ?, ?)",
            (sid, gap.start_ms, gap.end_ms, gap.model_dump_json()),
        )
        self.checkpoint(sid, gap.end_ms)
        return self._emit(sid, "audio.gap", at_ms, gap)

    def put_capture(self, sid: str, capture: Capture, at_ms: int) -> Event:
        payload = capture.model_dump(mode="json")
        if capture.context is not None:
            stored_context = payload["context"]
            stored_context["segment_ids"] = [segment.id for segment in capture.context.segments]
            del stored_context["segments"]
            if any(
                self._db.execute(
                    "SELECT 1 FROM segments WHERE id = ? AND session_id = ?", (segment.id, sid)
                ).fetchone() is None
                for segment in capture.context.segments
            ):
                raise LookupError("截图上下文引用了未保存的讲解")
        cursor = self._db.execute(
            """INSERT INTO captures (id, session_id, at_ms, state, payload) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
               at_ms = excluded.at_ms, state = excluded.state, payload = excluded.payload
               WHERE captures.session_id = excluded.session_id""",
            (capture.id, sid, capture.at_ms, capture.state, json.dumps(payload, ensure_ascii=False)),
        )
        if not cursor.rowcount:
            raise LookupError(capture.id)
        return self._emit(sid, "capture.updated", at_ms, capture)

    def put_note(self, sid: str, note: Note, at_ms: int) -> Event:
        self._db.execute("UPDATE notes SET payload = ? WHERE session_id = ?", (note.model_dump_json(), sid))
        return self._emit(sid, "note.updated", at_ms, note)

    def put_sync(
        self, sid: str, sync: Sync, at_ms: int, *,
        document_id: str | None = None, create_url: str | None = None,
        create_warnings: bool | None = None, whiteboard_token: str | None = None,
    ) -> Event:
        cursor = self._db.execute(
            """INSERT INTO syncs
               (id, session_id, target_id, note_hash, state, document_id, create_url, create_warnings, whiteboard_token, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?, coalesce(?, 0), ?, ?)
               ON CONFLICT(id) DO UPDATE SET state = excluded.state,
               document_id = coalesce(syncs.document_id, excluded.document_id),
               create_url = coalesce(syncs.create_url, excluded.create_url),
               create_warnings = coalesce(?, syncs.create_warnings),
               whiteboard_token = coalesce(excluded.whiteboard_token, syncs.whiteboard_token),
               payload = excluded.payload
               WHERE syncs.session_id = excluded.session_id AND syncs.target_id = excluded.target_id
                 AND syncs.note_hash = excluded.note_hash""",
            (sync.id, sid, sync.target_id, sync.note_hash, sync.state, document_id, create_url, create_warnings,
             whiteboard_token, sync.model_dump_json(), create_warnings),
        )
        if not cursor.rowcount:
            raise LookupError(sync.id)
        return self._emit(sid, "sync.updated", at_ms, sync)

    def set_target(self, space_id: str, node_token: str, title: str) -> Target:
        row = self._db.execute(
            "SELECT id FROM wiki_target WHERE space_id = ? AND node_token = ?", (space_id, node_token)
        ).fetchone()
        target = Target(id=row[0] if row else str(uuid4()), parent_title=title, identity="user")
        self._db.execute("UPDATE wiki_target SET current = 0 WHERE current = 1")
        self._db.execute(
            """INSERT INTO wiki_target VALUES (?, ?, ?, 1, ?)
               ON CONFLICT(id) DO UPDATE SET current = 1, payload = excluded.payload""",
            (target.id, space_id, node_token, target.model_dump_json()),
        )
        return target

    def put_idempotency(self, key: str, response: IdempotentResponse, now: float | None = None) -> None:
        timestamp = time.time() if now is None else now
        self._db.execute("DELETE FROM idempotency WHERE created_at <= ?", (timestamp - IDEMPOTENCY_TTL_S,))
        self._db.execute(
            "INSERT INTO idempotency VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, response.method, response.path, response.request_hash, timestamp, response.status,
             json.dumps(response.body, ensure_ascii=False)),
        )

    def recover(self) -> list[str]:
        interrupted = Problem(code="INTERRUPTED", message="服务曾中断，可从已保存的课程材料恢复。", retryable=True)
        uncertain = Problem(code="WIKI_UNCERTAIN", message="同步结果待核验，请重试回查。", retryable=True)
        rows = self._db.execute(
            """SELECT id FROM sessions WHERE state IN ('recording', 'stopping')
               OR id IN (SELECT session_id FROM notes WHERE json_extract(payload, '$.state') = 'generating')
               OR id IN (SELECT session_id FROM captures WHERE state IN ('selecting', 'waiting_context', 'analyzing'))
               OR id IN (SELECT session_id FROM syncs WHERE state IN ('queued', 'creating', 'verifying'))"""
        ).fetchall()
        sessions_for_notes = []
        for (sid,) in rows:
            snapshot = self.snapshot(sid)
            at_ms = snapshot.elapsed_ms
            if snapshot.session.state in (SessionState.RECORDING, SessionState.STOPPING):
                session = snapshot.session.model_copy(update={
                    "state": SessionState.INTERRUPTED, "end_ms": at_ms, "error": interrupted,
                })
                self.update_session(session, at_ms)
                sessions_for_notes.append(sid)
            for capture in snapshot.captures:
                if capture.state == CaptureState.SELECTING:
                    self.put_capture(sid, capture.model_copy(update={"state": CaptureState.CANCELLED}), at_ms)
                elif capture.state in (CaptureState.WAITING_CONTEXT, CaptureState.ANALYZING):
                    capture = capture.model_copy(update={"state": CaptureState.FAILED, "error": interrupted})
                    self.put_capture(sid, capture, at_ms)
                    if sid not in sessions_for_notes:
                        sessions_for_notes.append(sid)
            if snapshot.note.state == NoteState.GENERATING:
                self.put_note(sid, snapshot.note.model_copy(update={
                    "state": NoteState.FAILED, "error": interrupted,
                }), at_ms)
                if sid not in sessions_for_notes:
                    sessions_for_notes.append(sid)
            for sync in snapshot.syncs:
                if sync.state == SyncState.QUEUED:
                    self.put_sync(sid, sync.model_copy(update={
                        "state": SyncState.FAILED, "error": interrupted,
                    }), at_ms)
                elif sync.state in (SyncState.CREATING, SyncState.VERIFYING):
                    self.put_sync(sid, sync.model_copy(update={
                        "state": SyncState.UNKNOWN, "error": uncertain,
                    }), at_ms)
        return sessions_for_notes


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with closing(self._connect()) as connection:
            connection.executescript(schema)
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in connection.execute("PRAGMA table_info(syncs)")}
                if "whiteboard_token" not in columns:
                    connection.execute("ALTER TABLE syncs ADD COLUMN whiteboard_token TEXT")
                if "create_url" not in columns:
                    connection.execute("ALTER TABLE syncs ADD COLUMN create_url TEXT")
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mla-sqlite")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, isolation_level=None)
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def read(self, operation: Callable[[Reader], T]) -> T:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            return operation(Reader(connection))

    def _write(self, operation: Callable[[Transaction], T]) -> T:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                return operation(Transaction(connection))

    async def write(self, operation: Callable[[Transaction], T]) -> T:
        return await asyncio.shield(asyncio.wrap_future(self._writer.submit(self._write, operation)))

    def close(self) -> None:
        self._writer.shutdown(wait=True)
