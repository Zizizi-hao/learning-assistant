import asyncio
from concurrent.futures import TimeoutError as ThreadTimeout
from dataclasses import dataclass
import logging
from pathlib import Path
from time import monotonic
from uuid import uuid4

from app.agents import AgentRegistry
from app.asr import Transcriber, WhisperDecoder
from app.audio import AudioCapture, AudioUnavailable, WasapiDevices
from app.capture import SelectionError, select_image
from app.config import API_PREFIX, CLOCK_INTERVAL_S, FINALIZE_TIMEOUT_S, MODEL_REPO, Settings
from app.exporter import NoteExporter, WikiClient, WikiError, WikiSync
from app.models import (
    Capture, CaptureState, Choice, Clock, Event, NoteState, Problem, Session,
    SessionState, SyncState, utc_now,
)
from app.pipeline import Pipeline
from app.storage import Store, capture_file
from .contracts import APIError, Health, conflict, not_found
from .idempotency import Accepted, IdempotentWrite

_log = logging.getLogger(__name__)
_ACTIVE_CAPTURE_STATES = (CaptureState.SELECTING, CaptureState.WAITING_CONTEXT, CaptureState.ANALYZING)
_ACTIVE_SYNC_STATES = (SyncState.QUEUED, SyncState.CREATING, SyncState.VERIFYING)


@dataclass
class Live:
    sid: str
    worker: Transcriber
    audio: AudioCapture | None = None
    selection: asyncio.Task | None = None
    maintenance: asyncio.Task | None = None
    analysis: asyncio.Task | None = None
    finishing: asyncio.Task | None = None
    callbacks_enabled: bool = False


def ensure_quiet(snapshot, *, captures: bool = True) -> None:
    if snapshot.note.state == NoteState.GENERATING or any(
        item.state in _ACTIVE_SYNC_STATES for item in snapshot.syncs
    ) or (captures and any(item.state in _ACTIVE_CAPTURE_STATES for item in snapshot.captures)):
        raise conflict("课程正在处理其他任务，请稍后重试。")


class Runtime:
    def __init__(
        self, settings: Settings, *, decoder_factory=WhisperDecoder, audio_factory=AudioCapture,
        worker_factory=Transcriber, selector=select_image, devices=None, agents=None, wiki_client=None,
    ):
        self.settings = settings
        self.store = Store(settings.database)
        self.idempotency = IdempotentWrite(self.store)
        self.devices = WasapiDevices() if devices is None else devices
        self.agents = AgentRegistry() if agents is None else agents
        self.exporter = NoteExporter(settings.sessions_dir)
        self.pipeline = Pipeline(self.store, self.agents, self.exporter)
        self.wiki = WikiSync(self.store, self.exporter, WikiClient() if wiki_client is None else wiki_client)
        self.control = asyncio.Lock()
        self._decode = decoder_factory
        self._open_audio = audio_factory
        self._open_worker = worker_factory
        self._selector = selector
        self._tasks: set[asyncio.Task] = set()
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self.live: Live | None = None
        self.decoder = None
        self.failure: Problem | None = None
        self.loop = asyncio.get_running_loop()
        self._recovering: set[str] = set()

    def spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)

        def complete(done):
            self._tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                _log.error("后台任务失败（%s）", type(done.exception()).__name__)

        task.add_done_callback(complete)
        return task

    async def start(self) -> None:
        recovered = await self.store.write(lambda tx: tx.recover())
        completed = [
            session for session in self.store.read(lambda rd: rd.sessions())
            if session.state in (SessionState.ENDED, SessionState.INTERRUPTED)
        ]
        self._recovering.update(session.id for session in completed)
        self.spawn(self._restore_notes(completed, set(recovered)))
        self.spawn(self._load_decoder())
        self.spawn(self.agents.probe())

    async def _load_decoder(self) -> None:
        def load():
            decoder = self._decode(self.settings)
            decoder.warmup()
            return decoder

        try:
            self.decoder = await asyncio.to_thread(load)
        except Exception as exc:
            message = "GPU 解码预检失败，请运行 app.asr.preflight 检查模型、CUDA 12 与 cuDNN 9。"
            if isinstance(exc, RuntimeError) and str(exc).startswith(("找不到", "无法载入", "锁定版")):
                message = str(exc)
            self.failure = Problem(code="ASR_UNAVAILABLE", message=message, retryable=True)

    async def _restore_notes(self, sessions: list[Session], recovered: set[str]) -> None:
        for session in sessions:
            sid = session.id
            try:
                note = self.store.read(lambda rd: rd.note(sid))
                rebuild = sid in recovered
                if note.hash:
                    try:
                        saved = await asyncio.to_thread(self.exporter.read, sid, note.hash, allow_legacy=True)
                    except (OSError, ValueError):
                        rebuild = True
                    else:
                        if saved.legacy_layout:
                            if note.state != NoteState.STALE:
                                stale = note.model_copy(update={"state": NoteState.STALE, "error": None})
                                await self.store.write(lambda tx: tx.put_note(sid, stale, session.end_ms or 0))
                            continue
                if rebuild:
                    await self.pipeline.seal_pending(sid, session.end_ms or 0, session.end_ms or 0)
                    await self.pipeline.generate(sid, None)
            except Exception as exc:
                _log.error("笔记恢复失败（%s）", type(exc).__name__)
            finally:
                self._recovering.discard(sid)

    async def shutdown(self) -> None:
        live = self.live
        if live is not None and live.finishing is None:
            await self.interrupt(live, "INTERRUPTED")
        if live is not None and live.finishing is not None:
            await asyncio.gather(live.finishing, return_exceptions=True)
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.to_thread(self.store.close)

    def health(self) -> Health:
        return Health(
            asr="ready" if self.decoder is not None else "failed" if self.failure else "loading",
            model=MODEL_REPO, lark_available=self.wiki.client.available, error=self.failure,
        )

    def now(self, sid: str) -> int:
        live = self.live
        if live is not None and live.sid == sid and live.finishing is None:
            return live.audio.clock.at()
        session = self.store.read(lambda reader: reader.session(sid))
        return session.end_ms if session is not None and session.end_ms is not None else 0

    def snapshot(self, sid: str):
        snapshot = self.store.read(lambda rd: rd.snapshot(sid, self.now_live(sid)))
        if snapshot is None:
            raise not_found()
        return snapshot

    def now_live(self, sid: str) -> int:
        live = self.live
        return live.audio.clock.at() if live is not None and live.sid == sid and live.audio is not None else 0

    def subscribe(self, sid: str) -> asyncio.Queue:
        channel = asyncio.Queue(maxsize=64)
        self._subscribers.setdefault(sid, set()).add(channel)
        return channel

    def unsubscribe(self, sid: str, channel: asyncio.Queue) -> None:
        channels = self._subscribers.get(sid)
        if channels is not None:
            channels.discard(channel)
            if not channels:
                del self._subscribers[sid]

    def _temporary(self, sid: str, event_type: str, at_ms: int, data) -> None:
        event = Event(session_id=sid, seq=None, type=event_type, at_ms=at_ms, data=data)
        for channel in self._subscribers.get(sid, ()):
            if channel.full():
                channel.get_nowait()
            channel.put_nowait(event)

    async def _validate_choice(self, choice: Choice | None, synthesis: bool = False) -> None:
        if choice is not None and not await self.agents.eligible(choice, synthesis):
            raise APIError(503, "AGENT_UNAVAILABLE", "所选 Agent 当前不可用，请刷新后重选。", True)

    def _async_callback(self, callback, *args) -> None:
        try:
            self.loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            return

    async def _on_segment(self, live: Live, segment) -> None:
        if live.callbacks_enabled:
            await self.store.write(lambda tx: tx.add_segment(live.sid, segment, self.now(live.sid)))

    async def _on_gap(self, live: Live, gap) -> None:
        if live.callbacks_enabled:
            await self.store.write(lambda tx: tx.add_gap(live.sid, gap, self.now(live.sid)))

    def _on_partial(self, live: Live, segment) -> None:
        if live.callbacks_enabled and live.finishing is None:
            self._temporary(live.sid, "transcript.partial", self.now(live.sid), segment)

    async def begin(self, request, accept):
        if self.decoder is None:
            raise APIError(503, "ASR_UNAVAILABLE", "GPU 解码尚未就绪，请检查服务预检状态。", True)
        await self._validate_choice(request.agent)
        async with self.control:
            if self.live is not None or self.store.read(lambda rd: rd.active_session()) is not None:
                raise conflict("已有课程正在录制或收尾。")
            sid = str(uuid4())

            def final(segment):
                if live.callbacks_enabled:
                    future = asyncio.run_coroutine_threadsafe(self._on_segment(live, segment), self.loop)
                    try:
                        future.result(timeout=10)
                    except ThreadTimeout:
                        future.cancel()
                        raise

            worker = self._open_worker(
                self.decoder, final,
                lambda segment: self._async_callback(self._on_partial, live, segment),
                lambda code: self._async_callback(lambda: self.spawn(self.interrupt(live, code))),
            )
            live = Live(sid, worker)
            try:
                live.audio = await asyncio.to_thread(
                    self._open_audio, self.devices, request.audio, worker.feed,
                    lambda gap: self._async_callback(lambda: self.spawn(self._on_gap(live, gap))),
                    lambda code: self._async_callback(lambda: self.spawn(self.interrupt(live, code))),
                    worker.cut,
                )
                session = Session(
                    id=sid, title=request.title, audio=request.audio, agent=request.agent, window=request.window,
                    state=SessionState.RECORDING, started_at=utc_now(), end_ms=None, error=None,
                )

                def create(tx):
                    tx.create_session(session)
                    return Accepted(session, 201)

                reply, _ = await accept(create)
                self.live = live
                live.callbacks_enabled = True
                live.maintenance = self.spawn(self._maintain(live))
                return reply
            except BaseException:
                if live.audio is not None:
                    await asyncio.to_thread(live.audio.close)
                await asyncio.to_thread(worker.close, 0, 5)
                raise

    async def _maintain(self, live: Live) -> None:
        next_clock = 0
        while self.live is live and live.finishing is None:
            elapsed = live.audio.clock.at()
            finalized, queued = live.worker.status()
            self._kick_analysis(live, finalized)
            if elapsed >= next_clock:
                await self.store.write(lambda tx: tx.checkpoint(live.sid, elapsed))
                self._temporary(live.sid, "clock", elapsed, Clock(
                    elapsed_ms=elapsed, finalized_ms=min(finalized, elapsed), queue_ms=queued,
                ))
                next_clock = elapsed + CLOCK_INTERVAL_S * 1000
            await asyncio.sleep(0.25)

    def _kick_analysis(self, live: Live, finalized: int) -> None:
        if live.analysis is None or live.analysis.done():
            live.analysis = self.spawn(self.pipeline.process_ready(
                live.sid, finalized, lambda: self.now(live.sid),
            ))

    async def patch(self, sid: str, request, accept):
        fields = request.model_fields_set
        if "agent" in fields:
            await self._validate_choice(request.agent)
        async with self.control:
            old = self.store.read(lambda rd: rd.session(sid))
            if old is None:
                raise not_found()
            live = self.live
            if old.state != SessionState.RECORDING or live is None or live.sid != sid:
                raise conflict()
            snapshot = old.model_copy(update={field: getattr(request, field) for field in fields})
            switched = snapshot.audio != old.audio
            at_ms = await asyncio.to_thread(live.audio.switch, snapshot.audio) if switched else self.now(sid)
            try:
                def change(tx):
                    tx.update_session(snapshot, at_ms)
                    return Accepted(snapshot)
                return (await accept(change))[0]
            except BaseException:
                if switched:
                    try:
                        await asyncio.to_thread(live.audio.switch, old.audio)
                    except AudioUnavailable:
                        self.spawn(self.interrupt(live, "AUDIO_UNAVAILABLE"))
                raise

    async def stop(self, sid: str, accept):
        async with self.control:
            session = self.store.read(lambda rd: rd.session(sid))
            if session is None:
                raise not_found()
            if session.state != SessionState.RECORDING:
                return (await accept(lambda _: Accepted(session)))[0]
            live = self.live
            if live is None or live.sid != sid:
                raise conflict()
            end_ms = live.audio.clock.at()
            stopping = session.model_copy(update={"state": SessionState.STOPPING, "end_ms": end_ms})

            def change(tx):
                tx.update_session(stopping, end_ms)
                return Accepted(stopping, 202)

            response, _ = await accept(change)
            live.finishing = self.spawn(self._finish(live, stopping))
            return response

    async def interrupt(self, live: Live, code: str) -> None:
        async with self.control:
            if live.finishing is not None or self.live is not live:
                return
            messages = {
                "AUDIO_UNAVAILABLE": "选定音频设备已全部断开，已保留定稿材料。",
                "ASR_UNAVAILABLE": "GPU 解码失败，已保留定稿材料。",
                "ASR_OVERLOADED": "转写积压超过 30 秒，已保留定稿材料。",
                "INTERRUPTED": "服务关闭，已保留定稿材料。",
            }
            error = Problem(code=code, message=messages.get(code, messages["INTERRUPTED"]), retryable=True)
            session = self.store.read(lambda rd: rd.session(live.sid))
            end_ms = live.audio.clock.at()
            interrupted = session.model_copy(update={
                "state": SessionState.INTERRUPTED, "end_ms": end_ms, "error": error,
            })
            await self.store.write(lambda tx: tx.update_session(interrupted, end_ms))
            live.finishing = self.spawn(self._finish(live, interrupted))

    async def _finish(self, live: Live, frozen: Session) -> None:
        sid, end_ms = frozen.id, frozen.end_ms
        deadline = monotonic() + FINALIZE_TIMEOUT_S
        if live.maintenance is not None:
            live.maintenance.cancel()
        if live.selection is not None and not live.selection.done():
            live.selection.cancel()
            await asyncio.gather(live.selection, return_exceptions=True)
        interrupted = frozen.state == SessionState.INTERRUPTED
        terminal = frozen if interrupted else frozen.model_copy(update={"state": SessionState.ENDED})
        try:
            try:
                await asyncio.to_thread(live.audio.close, end_ms)
            except (AudioUnavailable, OSError):
                terminal = frozen.model_copy(update={
                    "state": SessionState.INTERRUPTED,
                    "error": Problem(
                        code="AUDIO_UNAVAILABLE", message="采集流关闭异常，已保留定稿材料。", retryable=True,
                    ),
                })
            drained = await asyncio.to_thread(live.worker.close, end_ms, max(0, deadline - monotonic()))
            if live.analysis and not live.analysis.done():
                if interrupted:
                    live.analysis.cancel()
                    await asyncio.gather(live.analysis, return_exceptions=True)
                else:
                    await asyncio.wait_for(live.analysis, max(0, deadline - monotonic()))
            if drained and not interrupted:
                await asyncio.wait_for(
                    self.pipeline.process_ready(sid, end_ms, lambda: end_ms, deadline),
                    max(0, deadline - monotonic()),
                )
        except TimeoutError:
            pass
        except Exception as exc:
            terminal = frozen.model_copy(update={
                "state": SessionState.INTERRUPTED,
                "error": Problem(code="INTERNAL", message="收尾中断，笔记依据已保存材料生成。", retryable=True),
            })
            _log.error("课程收尾失败（%s）", type(exc).__name__)
        finally:
            live.callbacks_enabled = False
        finalized, _ = live.worker.status()
        try:
            await self.pipeline.seal_pending(sid, finalized, end_ms)
            self._temporary(sid, "clock", end_ms, Clock(
                elapsed_ms=end_ms, finalized_ms=end_ms, queue_ms=0,
            ))
            await self.pipeline.generate(
                sid, None if terminal.state == SessionState.INTERRUPTED else frozen.agent,
                deadline, document_session=terminal,
            )
        finally:
            try:
                if terminal != frozen:
                    await self.store.write(lambda tx: tx.update_session(terminal, end_ms))
            finally:
                if self.live is live:
                    self.live = None

    async def capture(self, sid: str, accept):
        async with self.control:
            live = self.live
            cid = str(uuid4())

            def reserve(tx):
                session = tx.session(sid)
                if session is None:
                    raise not_found()
                if session.state != SessionState.RECORDING or live is None or live.sid != sid:
                    raise conflict()
                if tx.selecting(sid) is not None:
                    raise APIError(409, "CAPTURE_BUSY", "已有正在运行的框选，请先完成或取消。", True)
                capture = Capture(
                    id=cid, state=CaptureState.SELECTING, agent_id=session.agent.id if session.agent else None,
                    window=session.window, at_ms=None, width=None, height=None, image_path=None, image_url=None,
                    context=None, analysis=None, error=None,
                )
                tx.put_capture(sid, capture, live.audio.clock.at())
                return Accepted(capture, 202)

            reply, _ = await accept(reserve)
            live.selection = self.spawn(self._select(live, cid))
            return reply

    async def _select(self, live: Live, cid: str) -> None:
        sid = live.sid
        path = capture_file(self.settings.sessions_dir, sid, cid)
        image = None
        error = None
        try:
            image = await self._selector(path, live.audio.clock)
        except asyncio.CancelledError:
            pass
        except (SelectionError, OSError):
            error = Problem(code="CAPTURE_FAILED", message="无法完成本次框选，请重新截图。", retryable=True)

        def finish(tx):
            capture = tx.capture(sid, cid)
            session = tx.session(sid)
            if capture is None or capture.state != CaptureState.SELECTING:
                return False
            saved = image is not None and session.state == SessionState.RECORDING
            if saved:
                state = CaptureState.WAITING_CONTEXT
                update = {
                    "at_ms": image.at_ms, "width": image.width, "height": image.height,
                    "image_path": f"images/{cid}.png", "image_url": f"{API_PREFIX}/sessions/{sid}/captures/{cid}/image",
                }
            else:
                state = CaptureState.FAILED if error else CaptureState.CANCELLED
                update = {}
            capture = capture.model_copy(update={"state": state, "error": error, **update})
            tx.put_capture(sid, capture, self.now(sid))
            return saved

        saved = await self.store.write(finish)
        if not saved:
            await asyncio.to_thread(path.unlink, missing_ok=True)

    async def analyze(self, sid: str, cid: str, request, accept):
        await self._validate_choice(request.agent)
        async with self.control:
            at_ms = self.now(sid)

            def reserve(tx):
                snapshot = tx.snapshot(sid)
                capture = tx.capture(sid, cid)
                if snapshot is None or capture is None:
                    raise not_found()
                if snapshot.session.state == SessionState.STOPPING or sid in self._recovering or (
                    self.live is not None and self.live.sid == sid and self.live.finishing is not None
                ):
                    raise conflict()
                ensure_quiet(snapshot, captures=False)
                if capture.image_path is None or capture.state not in (
                    CaptureState.FAILED, CaptureState.SKIPPED, CaptureState.READY,
                ):
                    raise conflict("该截图当前无法重新解析，请确认原图已保存。")
                capture = capture.model_copy(update={
                    "state": CaptureState.WAITING_CONTEXT, "agent_id": request.agent.id, "error": None,
                })
                tx.put_capture(sid, capture, at_ms)
                if snapshot.note.hash is not None and snapshot.note.state != NoteState.STALE:
                    tx.put_note(sid, snapshot.note.model_copy(update={"state": NoteState.STALE}), at_ms)
                return Accepted(capture, 202, snapshot.session)

            reply, session = await accept(reserve)
            if session.end_ms is not None:
                self.spawn(self.pipeline.process_ready(sid, session.end_ms, lambda: session.end_ms))
            return reply

    async def generate(self, sid: str, request, accept):
        await self._validate_choice(request.agent, synthesis=True)
        async with self.control:
            def reserve(tx):
                snapshot = tx.snapshot(sid)
                if snapshot is None:
                    raise not_found()
                if snapshot.session.state not in (SessionState.ENDED, SessionState.INTERRUPTED) or (
                    self.live is not None and self.live.sid == sid
                ) or sid in self._recovering:
                    raise conflict("请等待课程结束后生成笔记。")
                ensure_quiet(snapshot)
                note = snapshot.note.model_copy(update={"state": NoteState.GENERATING, "error": None})
                tx.put_note(sid, note, snapshot.elapsed_ms)
                return Accepted(note, 202)

            reply, _ = await accept(reserve)
            self.spawn(self.pipeline.generate(sid, request.agent))
            return reply

    async def set_target(self, request, accept):
        resolved = await self.wiki.client.resolve(request.parent, request.space_id)

        def change(tx):
            target = tx.set_target(*resolved)
            return Accepted({"target": target.model_dump(mode="json")})

        return (await accept(change))[0]

    async def sync(self, sid: str, request, accept):
        async with self.control:
            if sid in self._recovering or (self.live is not None and self.live.sid == sid):
                raise conflict("请等待课程收尾后同步。")

            def reserve(tx):
                action = self.wiki.prepare(tx, sid, request.target_id, request.note_hash)
                if action.launch and not self.wiki.client.available:
                    raise WikiError("WIKI_UNAVAILABLE", "未发现可调用的飞书 CLI。")
                return Accepted(action.sync, action.status, action)

            reply, action = await accept(reserve)
            if action.launch:
                self.spawn(self.wiki.execute(sid, action))
            return reply

    def image(self, sid: str, cid: str) -> Path:
        capture = self.store.read(lambda rd: rd.capture(sid, cid))
        if capture is None or capture.image_path is None:
            raise not_found()
        path = capture_file(self.settings.sessions_dir, sid, cid)
        if not path.is_file() or not path.resolve().is_relative_to(self.settings.sessions_dir.resolve()):
            raise not_found()
        return path

    def saved_note(self, sid: str):
        note = self.store.read(lambda rd: rd.note(sid))
        if note is None or note.hash is None:
            raise not_found()
        try:
            return self.exporter.read(sid, note.hash, allow_legacy=True)
        except (OSError, ValueError) as exc:
            raise APIError(500, "STORAGE_ERROR", "本地笔记未通过版本校验，请重新生成。", True) from exc
