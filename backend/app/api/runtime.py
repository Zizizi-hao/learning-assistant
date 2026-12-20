import asyncio
from collections import deque
from concurrent.futures import TimeoutError as ThreadTimeout
from dataclasses import dataclass, field
from io import BytesIO
import logging
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from PIL import Image

from app.agents import AgentRegistry
from app.asr import Transcriber, WhisperDecoder
from app.audio import AudioCapture, AudioUnavailable, WasapiDevices
from app.capture import SelectionError, select_image, select_region
from app.capture.monitor import (
    CANDIDATE_LIMIT, SAMPLE_INTERVAL_S, CandidateEngine, TopologyChanged, frame_features,
    sample_desktop, validate_region,
)
from app.config import API_PREFIX, CLOCK_INTERVAL_S, FINALIZE_TIMEOUT_S, MODEL_REPO, Settings
from app.exporter import NoteExporter, WikiClient, WikiError, WikiSync
from app.models import (
    AutoCapture, Capture, CaptureState, Choice, Clock, Event, NoteState, Problem, Session,
    SessionState, SyncState, utc_now,
)
from app.pipeline import Pipeline
from app.storage import Store, atomic_write, capture_file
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
    auto_engine: CandidateEngine = field(default_factory=CandidateEngine)
    speech_signals: deque = field(default_factory=deque)


def ensure_quiet(snapshot, *, captures: bool = True) -> None:
    if snapshot.note.state == NoteState.GENERATING or any(
        item.state in _ACTIVE_SYNC_STATES for item in snapshot.syncs
    ) or (captures and any(item.state in _ACTIVE_CAPTURE_STATES for item in snapshot.captures)):
        raise conflict("课程正在处理其他任务，请稍后重试。")


class Runtime:
    def __init__(
        self, settings: Settings, *, decoder_factory=WhisperDecoder, audio_factory=AudioCapture,
        worker_factory=Transcriber, selector=select_image, devices=None, agents=None, wiki_client=None,
        region_selector=select_region, desktop_sampler=sample_desktop, region_validator=validate_region,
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
        self._region_selector = region_selector
        self._desktop_sampler = desktop_sampler
        self._region_validator = region_validator
        self.auto_capture = AutoCapture(region=self.store.read(lambda rd: rd.monitor_region()))
        self._auto_epoch = 0
        self._auto_paused = False
        self._region_selecting = False
        self._region_selection_task: asyncio.Task | None = None
        self._region_cancelled = False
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
        for sid, cid in self.store.read(lambda rd: rd.dismissed_images()):
            await self._delete_image(sid, cid)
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
        arrived = monotonic()
        epoch = self._auto_epoch
        monitoring = self._monitor_active(live)
        if live.callbacks_enabled:
            await self.store.write(lambda tx: tx.add_segment(live.sid, segment, self.now(live.sid)))
            if monitoring and self._auto_epoch == epoch and self._monitor_active(live):
                live.speech_signals.append((segment.text, arrived))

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
                if self.auto_capture.enabled and not self._auto_paused:
                    await self._check_region(self.auto_capture.region)
                self._refresh_auto()
                live.maintenance = self.spawn(self._maintain(live))
                self.spawn(self._monitor(live))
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

    def _auto_status(self, enabled: bool, region) -> AutoCapture:
        live = self.live
        state, message = "disabled", None
        if enabled:
            if self._auto_paused:
                state, message = "paused", "显示器拓扑变化或无法核验，请重新框选监视区域。"
            elif live is None or live.finishing is not None:
                state = "armed"
            elif live.auto_engine.count >= CANDIDATE_LIMIT:
                state, message = "limit", "本课已达到 60 张自动候选截图上限。"
            else:
                state = "monitoring"
        return AutoCapture(enabled=enabled, region=region, state=state, message=message)

    def _publish_auto(self, status: AutoCapture) -> None:
        if status != self.auto_capture:
            self.auto_capture = status
            if self.live is not None:
                self._temporary(self.live.sid, "auto_capture.updated", self.now(self.live.sid), status)

    def _refresh_auto(self) -> None:
        self._publish_auto(self._auto_status(self.auto_capture.enabled, self.auto_capture.region))

    def _reset_auto_signals(self) -> None:
        self._auto_epoch += 1
        if self.live is not None:
            self.live.auto_engine.reset_signals()
            self.live.speech_signals.clear()

    def _monitor_active(self, live: Live) -> bool:
        return (self.live is live and live.finishing is None and self.auto_capture.enabled
                and self.auto_capture.region is not None and not self._auto_paused and not self._region_selecting
                and (live.selection is None or live.selection.done()))

    async def _check_region(self, region) -> None:
        try:
            await asyncio.to_thread(self._region_validator, region)
        except TopologyChanged:
            self._auto_paused = True
            self._reset_auto_signals()

    async def configure_auto(self, enabled: bool, accept):
        async with self.control:
            if enabled and self.auto_capture.region is None:
                raise conflict("请先框选监视区域。")
            if enabled and not self._auto_paused:
                await self._check_region(self.auto_capture.region)
            status = self._auto_status(enabled, self.auto_capture.region)
            reply, _ = await accept(lambda _: Accepted(status))
            if enabled != self.auto_capture.enabled:
                self._reset_auto_signals()
            self._publish_auto(status)
            return reply

    async def choose_region(self, accept):
        async with self.control:
            live = self.live
            if self._region_selecting or (live and live.selection and not live.selection.done()):
                raise APIError(409, "CAPTURE_BUSY", "已有正在运行的框选，请先完成或取消。", True)
            self._region_selecting = True
            self._region_cancelled = False
            self._reset_auto_signals()
            self._region_selection_task = asyncio.create_task(self._region_selector())
        try:
            try:
                region = await self._region_selection_task
            except asyncio.CancelledError:
                if not self._region_cancelled:
                    raise
                region = None
            except (SelectionError, OSError) as exc:
                raise APIError(500, "INTERNAL", "无法完成监视区域框选，请重试。", True) from exc
            async with self.control:
                if region is None or self._region_cancelled:
                    return (await accept(lambda _: Accepted(self.auto_capture)))[0]
                self._auto_paused = False
                await self._check_region(region)
                status = self._auto_status(self.auto_capture.enabled, region)

                def change(tx):
                    tx.set_monitor_region(region)
                    return Accepted(status)

                reply, _ = await accept(change)
                self._publish_auto(status)
                return reply
        finally:
            self._region_selecting = False
            self._region_selection_task = None
            self._reset_auto_signals()

    def _cancel_region_selection(self) -> None:
        if self._region_selection_task is not None:
            self._region_cancelled = True
            self._region_selection_task.cancel()

    async def clear_region(self, accept):
        async with self.control:
            if self._region_selecting:
                raise APIError(409, "CAPTURE_BUSY", "请先完成或取消当前框选。", True)
            status = AutoCapture()

            def change(tx):
                tx.set_monitor_region(None)
                return Accepted(status)

            reply, _ = await accept(change)
            self._auto_paused = False
            self._reset_auto_signals()
            self._publish_auto(status)
            return reply

    async def _monitor(self, live: Live) -> None:
        while self.live is live and live.finishing is None:
            started = monotonic()
            if self._monitor_active(live):
                epoch = self._auto_epoch
                region = self.auto_capture.region
                try:
                    sample = await asyncio.to_thread(self._desktop_sampler, region)
                except TopologyChanged:
                    if epoch == self._auto_epoch and self._monitor_active(live):
                        self._auto_paused = True
                        self._reset_auto_signals()
                        self._refresh_auto()
                except (OSError, RuntimeError, ValueError):
                    if epoch == self._auto_epoch:
                        live.auto_engine.discard_frame()
                else:
                    if epoch == self._auto_epoch and self._monitor_active(live):
                        await self._monitor_sample(live, sample, epoch)
            await asyncio.sleep(max(0, SAMPLE_INTERVAL_S - (monotonic() - started)))

    async def _monitor_sample(self, live: Live, sample, epoch: int) -> None:
        engine = live.auto_engine
        while live.speech_signals:
            text, arrived = live.speech_signals.popleft()
            upgrade = engine.speech(text, arrived)
            if upgrade is not None:
                await self._upgrade_candidate(live, upgrade, epoch)
                if epoch != self._auto_epoch or not self._monitor_active(live):
                    return
        proposal = engine.sample(sample.features, sample.captured_ns / 1_000_000_000)
        if proposal is None:
            return
        if proposal.existing_id is not None:
            await self._upgrade_candidate(live, proposal, epoch)
            return

        def encode():
            buffer = BytesIO()
            sample.image.save(buffer, format="PNG")
            return buffer.getvalue()

        sid, cid = live.sid, str(uuid4())
        path = capture_file(self.settings.sessions_dir, sid, cid)
        at_ms = live.audio.clock.at(sample.captured_ns)
        saved = False
        try:
            data = await asyncio.to_thread(encode)
            if epoch != self._auto_epoch or not self._monitor_active(live):
                return
            writing = asyncio.create_task(asyncio.to_thread(atomic_write, path, data))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                await asyncio.gather(writing, return_exceptions=True)
                raise
            async with self.control:
                if epoch != self._auto_epoch or not self._monitor_active(live):
                    return

                def insert(tx):
                    session = tx.session(sid)
                    if session.state != SessionState.RECORDING:
                        return False
                    capture = Capture(
                        id=cid, state=CaptureState.CANDIDATE, source="auto", trigger=proposal.trigger,
                        trigger_reason=proposal.reason, agent_id=None, window=session.window,
                        at_ms=at_ms, width=sample.image.width, height=sample.image.height,
                        image_path=f"images/{cid}.png", image_url=f"{API_PREFIX}/sessions/{sid}/captures/{cid}/image",
                        context=None, analysis=None, error=None,
                    )
                    tx.put_capture(sid, capture, self.now(sid))
                    return True

                saved = await self.store.write(insert)
                if saved:
                    engine.commit(proposal, cid)
                    self._refresh_auto()
        except (OSError, ValueError, sqlite3.Error):
            _log.warning("无法保存自动候选截图")
        finally:
            if not saved:
                await self._delete_image(sid, cid)

    async def _upgrade_candidate(self, live: Live, proposal, epoch: int) -> None:
        async with self.control:
            if epoch != self._auto_epoch or not self._monitor_active(live):
                return
            cid = proposal.existing_id

            def update(tx):
                capture = tx.capture(live.sid, cid)
                if capture is None or capture.state != CaptureState.CANDIDATE:
                    return False
                tx.put_capture(live.sid, capture.model_copy(update={
                    "trigger": "both", "trigger_reason": proposal.reason,
                }), self.now(live.sid))
                return True

            if await self.store.write(update):
                live.auto_engine.commit(proposal, cid)
            else:
                live.auto_engine.close_candidate(cid)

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
            self._cancel_region_selection()
            self._reset_auto_signals()
            self._refresh_auto()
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
            self._cancel_region_selection()
            self._reset_auto_signals()
            self._refresh_auto()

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
                if self._region_selecting or tx.selecting(sid) is not None:
                    raise APIError(409, "CAPTURE_BUSY", "已有正在运行的框选，请先完成或取消。", True)
                capture = Capture(
                    id=cid, state=CaptureState.SELECTING, agent_id=session.agent.id if session.agent else None,
                    window=session.window, at_ms=None, width=None, height=None, image_path=None, image_url=None,
                    context=None, analysis=None, error=None,
                )
                tx.put_capture(sid, capture, live.audio.clock.at())
                return Accepted(capture, 202)

            reply, _ = await accept(reserve)
            self._reset_auto_signals()
            live.selection = self.spawn(self._select(live, cid))
            return reply

    async def _select(self, live: Live, cid: str) -> None:
        sid = live.sid
        path = capture_file(self.settings.sessions_dir, sid, cid)
        image = None
        features = None
        error = None
        try:
            image = await self._selector(path, live.audio.clock)
            if image is not None:
                def read_features():
                    with Image.open(path) as picture:
                        return frame_features(picture)
                try:
                    features = await asyncio.to_thread(read_features)
                except (OSError, ValueError):
                    _log.warning("无法读取手动截图特征")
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
        if saved and features is not None:
            live.auto_engine.remember(features)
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

    async def accept_capture(self, sid: str, cid: str, agent: Choice | None, accept):
        await self._validate_choice(agent)
        async with self.control:
            at_ms = self.now(sid)

            def reserve(tx):
                snapshot = tx.snapshot(sid)
                capture = tx.capture(sid, cid)
                if snapshot is None or capture is None:
                    raise not_found()
                if capture.state != CaptureState.CANDIDATE or capture.image_path is None:
                    raise conflict("该截图已处理。")
                if snapshot.session.state == SessionState.STOPPING or sid in self._recovering or (
                    self.live is not None and self.live.sid == sid and self.live.finishing is not None
                ):
                    raise conflict()
                ensure_quiet(snapshot, captures=False)
                capture = capture.model_copy(update={
                    "state": CaptureState.WAITING_CONTEXT if agent else CaptureState.SKIPPED,
                    "agent_id": agent.id if agent else None,
                })
                tx.put_capture(sid, capture, at_ms)
                if snapshot.note.hash is not None and snapshot.note.state != NoteState.STALE:
                    tx.put_note(sid, snapshot.note.model_copy(update={"state": NoteState.STALE}), at_ms)
                return Accepted(capture, 202 if agent else 200, snapshot.session)

            reply, session = await accept(reserve)
            if self.live is not None and self.live.sid == sid:
                self.live.auto_engine.close_candidate(cid)
            if agent is not None and session.end_ms is not None:
                self.spawn(self.pipeline.process_ready(sid, session.end_ms, lambda: session.end_ms))
            return reply

    async def _delete_image(self, sid: str, cid: str) -> None:
        path = capture_file(self.settings.sessions_dir, sid, cid)
        try:
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except OSError:
            _log.warning("无法清理已忽略截图，服务重启时将重试。")

    async def dismiss_candidates(self, sid: str, accept, cid: str | None = None):
        async with self.control:
            at_ms = self.now(sid)

            def change(tx):
                snapshot = tx.snapshot(sid)
                if snapshot is None:
                    raise not_found()
                if cid is not None:
                    item = tx.capture(sid, cid)
                    if item is None:
                        raise not_found()
                    if item.state != CaptureState.CANDIDATE:
                        raise conflict("该截图已处理。")
                    candidates = [item]
                else:
                    candidates = [item for item in snapshot.captures if item.state == CaptureState.CANDIDATE]
                dismissed = []
                for item in candidates:
                    item = item.model_copy(update={
                        "state": CaptureState.DISMISSED, "image_path": None, "image_url": None,
                    })
                    tx.put_capture(sid, item, at_ms)
                    dismissed.append(item)
                return Accepted(dismissed[0] if cid is not None else {"dismissed": len(dismissed)}, value=dismissed)

            reply, dismissed = await accept(change)
            if self.live is not None and self.live.sid == sid:
                for item in dismissed:
                    self.live.auto_engine.close_candidate(item.id)
        for item in dismissed:
            await self._delete_image(sid, item.id)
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
        if capture is None or capture.image_path is None or capture.state == CaptureState.DISMISSED:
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
