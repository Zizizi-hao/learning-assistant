import asyncio
from time import monotonic
from uuid import uuid4

from app.agents import AgentError, AgentRegistry
from app.capture import context_for
from app.config import MATERIAL_LIMIT, SCREENSHOT_TIMEOUT_MS, SYNTHESIS_TIMEOUT_MS
from app.exporter.notes import NoteExporter, build_document
from app.models import (
    AgentRequest, Capture, CaptureState, CardMaterial, Choice, Material, NoteState,
    Problem, Segment, SessionState, Snapshot, Synthesis, Warning, utc_now,
)
from app.storage import Store, Transaction, capture_file


def synthesis_material(snapshot: Snapshot, limit: int = MATERIAL_LIMIT) -> tuple[Material, bool]:
    items = [(segment.start_ms, segment) for segment in snapshot.segments]
    items.extend(
        (capture.at_ms, CardMaterial(at_ms=capture.at_ms, analysis=capture.analysis))
        for capture in snapshot.captures if capture.exportable
    )
    items.sort(key=lambda row: (row[0], isinstance(row[1], CardMaterial)))

    def material(indices: list[int]) -> Material:
        values = [items[i][1] for i in indices]
        return Material(
            title=snapshot.session.title,
            segments=[item for item in values if isinstance(item, Segment)],
            cards=[item for item in values if isinstance(item, CardMaterial)],
        )

    count = len(items)
    result = material(list(range(count)))
    length = len(result.model_dump_json())
    if length <= limit:
        return result, False
    count = max(1, count * limit // length)
    while count > 0:
        indices = (
            [round(i * (len(items) - 1) / (count - 1)) for i in range(count)]
            if count > 1 else [len(items) // 2]
        )
        result = material(indices)
        length = len(result.model_dump_json())
        if length <= limit:
            return result, True
        count = min(count - 1, count * limit // length)
    return material([]), True


def local_warnings(snapshot: Snapshot) -> list[Warning]:
    warnings = []
    if snapshot.gaps:
        warnings.append(Warning(code="AUDIO_GAP", message="课程包含音频缺口，详见本地课程记录。", related_id=None))
    if snapshot.session.state == SessionState.INTERRUPTED:
        warnings.append(Warning(code="INTERRUPTED", message="课程异常中断，笔记依据已保存材料恢复。", related_id=None))
    for capture in snapshot.captures:
        if capture.state not in (
            CaptureState.READY, CaptureState.CANCELLED, CaptureState.CANDIDATE, CaptureState.DISMISSED,
        ):
            warnings.append(Warning(
                code="CAPTURE_INCOMPLETE", message="该截图的解析尚未完成。", related_id=capture.id,
            ))
    return warnings


class Pipeline:
    def __init__(self, store: Store, agents: AgentRegistry, exporter: NoteExporter):
        self.store, self.agents, self.exporter = store, agents, exporter
        self._analysis_lock = asyncio.Lock()

    @staticmethod
    def _begin_capture(
        tx: Transaction, sid: str, cid: str, finalized_ms: int, at_ms: int,
    ) -> Capture | None:
        session = tx.session(sid)
        capture = tx.capture(sid, cid)
        if session is None or capture is None or capture.state != CaptureState.WAITING_CONTEXT:
            return None
        context = context_for(tx, sid, capture, finalized_ms, session.end_ms)
        if context is None:
            return None
        capture = capture.model_copy(update={
            "state": CaptureState.ANALYZING if capture.agent_id else CaptureState.SKIPPED,
            "context": context, "error": None,
        })
        tx.put_capture(sid, capture, at_ms)
        return capture if capture.agent_id else None

    @staticmethod
    def _complete_capture(
        tx: Transaction, sid: str, capture: Capture, at_ms: int, *, analysis=None, error: Problem | None = None,
    ) -> None:
        current = tx.capture(sid, capture.id)
        if current is None or current.state != CaptureState.ANALYZING:
            return
        current = current.model_copy(update={
            "state": CaptureState.FAILED if error else CaptureState.READY,
            "analysis": current.analysis if error else analysis, "error": error,
        })
        tx.put_capture(sid, current, at_ms)
        note = tx.note(sid)
        if error is None and note.hash is not None and note.state in (NoteState.READY, NoteState.FAILED):
            tx.put_note(sid, note.model_copy(update={"state": NoteState.STALE}), at_ms)

    async def process_ready(
        self, sid: str, finalized_ms: int, now_ms, deadline: float | None = None,
    ) -> None:
        async with self._analysis_lock:
            snapshot = self.store.read(lambda rd: rd.snapshot(sid))
            if snapshot is None:
                return
            for item in snapshot.captures:
                if item.state != CaptureState.WAITING_CONTEXT:
                    continue
                timeout = SCREENSHOT_TIMEOUT_MS
                if deadline is not None:
                    timeout = min(timeout, int((deadline - monotonic()) * 1000))
                    if timeout <= 0:
                        break
                capture = await self.store.write(
                    lambda tx: self._begin_capture(tx, sid, item.id, finalized_ms, now_ms())
                )
                if capture is None:
                    continue
                error = None
                analysis = None
                try:
                    request = AgentRequest(
                        request_id=str(uuid4()), task="screenshot", material=None,
                        image_path=str(capture_file(self.exporter.sessions_dir, sid, capture.id)),
                        context=capture.context, timeout_ms=timeout,
                    )
                    analysis = await self.agents.invoke(Choice(id=capture.agent_id, allow_send=True), request)
                except AgentError as exc:
                    error = exc.problem
                except asyncio.CancelledError:
                    error = Problem(code="FINALIZE_TIMEOUT", message="截图解析已停止，可手动重试。", retryable=True)
                    raise
                finally:
                    if error is not None or analysis is not None:
                        await self.store.write(
                            lambda tx: self._complete_capture(tx, sid, capture, now_ms(), analysis=analysis, error=error)
                        )

    async def seal_pending(self, sid: str, finalized_ms: int, end_ms: int) -> None:
        def seal(tx: Transaction) -> None:
            snapshot = tx.snapshot(sid)
            if snapshot is None:
                return
            for capture in snapshot.captures:
                if capture.state == CaptureState.SELECTING:
                    tx.put_capture(sid, capture.model_copy(update={"state": CaptureState.CANCELLED}), end_ms)
                elif capture.state in (CaptureState.WAITING_CONTEXT, CaptureState.ANALYZING):
                    context = context_for(tx, sid, capture, min(finalized_ms, end_ms), end_ms)
                    if context is None and capture.at_ms is not None:
                        context = context_for(tx, sid, capture, end_ms, end_ms)
                    state = CaptureState.FAILED if capture.agent_id else CaptureState.SKIPPED
                    error = Problem(
                        code="FINALIZE_TIMEOUT", message="课程已封口，截图解析可在课后重试。", retryable=True,
                    ) if capture.agent_id else None
                    tx.put_capture(sid, capture.model_copy(update={
                        "state": state, "context": context, "error": error,
                    }), end_ms)

        await self.store.write(seal)

    async def generate(
        self, sid: str, choice: Choice | None, deadline: float | None = None, *, document_session=None,
    ) -> None:
        snapshot = self.store.read(lambda rd: rd.snapshot(sid))
        if snapshot is None:
            return
        at_ms = snapshot.elapsed_ms
        if document_session is not None:
            snapshot = snapshot.model_copy(update={"session": document_session})
        note = snapshot.note
        if note.state != NoteState.GENERATING:
            note = note.model_copy(update={"state": NoteState.GENERATING, "error": None})
            await self.store.write(lambda tx: tx.put_note(sid, note, at_ms))
        warnings = local_warnings(snapshot)
        synthesis = Synthesis(summary="", key_points=[], questions=[])
        if choice is not None:
            timeout = SYNTHESIS_TIMEOUT_MS
            if deadline is not None:
                timeout = min(timeout, int((deadline - monotonic()) * 1000))
            try:
                if timeout <= 0:
                    raise AgentError("FINALIZE_TIMEOUT", "课后汇总达到收尾时限。")
                material, truncated = synthesis_material(snapshot)
                if truncated:
                    warnings.append(Warning(
                        code="MATERIAL_TRUNCATED", message="发送给 Agent 的汇总材料已按时间均匀裁减。", related_id=None,
                    ))
                synthesis = await asyncio.wait_for(self.agents.invoke(choice, AgentRequest(
                    request_id=str(uuid4()), task="synthesis", image_path=None, context=None,
                    material=material, timeout_ms=timeout,
                )), timeout / 1000)
            except (AgentError, TimeoutError) as exc:
                message = exc.problem.message if isinstance(exc, AgentError) else "课后汇总达到收尾时限。"
                warnings.append(Warning(code="SYNTHESIS_FAILED", message=message, related_id=None))
        try:
            result = await asyncio.to_thread(self.exporter.save, build_document(snapshot, synthesis, warnings))
            note = note.model_copy(update={
                "state": NoteState.READY, "hash": result.digest, "generated_at": utc_now(),
                "warnings": result.document.warnings, "error": None,
            })
        except (OSError, ValueError):
            note = note.model_copy(update={
                "state": NoteState.FAILED, "warnings": warnings,
                "error": Problem(code="STORAGE_ERROR", message="无法保存课程笔记，请检查本地文件。", retryable=True),
            })
        await self.store.write(lambda tx: tx.put_note(sid, note, at_ms))
