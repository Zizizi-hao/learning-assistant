from collections import deque
from collections.abc import Callable
from threading import Condition, Thread

from app.audio.frames import PCMFrame
from app.config import ASR_OVERLOAD_MS
from app.models import Segment
from .decoder import decode_segment
from .vad import SpeechChunk, VadSegmenter


class Transcriber:
    def __init__(
        self, decoder,
        on_final: Callable[[Segment], None],
        on_partial: Callable[[Segment], None],
        on_error: Callable[[str], None],
        vad: VadSegmenter | None = None,
    ):
        self._decoder = decoder
        self._on_final = on_final
        self._on_partial = on_partial
        self._on_error = on_error
        self._vad = vad if vad is not None else VadSegmenter()
        self._cv = Condition()
        self._finals: deque[SpeechChunk] = deque()
        self._preview: SpeechChunk | None = None
        self._inflight: SpeechChunk | None = None
        self._queue_ms = 0
        self._closing = False
        self._overloaded = False
        self._thread = Thread(target=self._work, name="mla-cuda", daemon=True)
        self._thread.start()

    def status(self) -> tuple[int, int]:
        with self._cv:
            position = self._vad.frontier
            if self._inflight is not None:
                position = min(position, self._inflight.start_ms)
            if self._finals:
                position = min(position, self._finals[0].start_ms)
            return position, self._queue_ms

    def _enqueue(self, chunk: SpeechChunk | None) -> None:
        if chunk is not None:
            self._finals.append(chunk)
            self._preview = None
            self._queue_ms += chunk.end_ms - chunk.start_ms

    def feed(self, frame: PCMFrame) -> None:
        overload = False
        with self._cv:
            if self._closing or self._overloaded:
                return
            final, preview = self._vad.feed(frame)
            self._enqueue(final)
            if self._queue_ms > ASR_OVERLOAD_MS:
                self._overloaded = overload = True
            if preview is not None and not self._finals and not self._queue_ms:
                self._preview = preview
            self._cv.notify()
        if overload:
            self._on_error("ASR_OVERLOADED")

    def cut(self, end_ms: int) -> None:
        with self._cv:
            self._enqueue(self._vad.seal(end_ms))
            self._preview = None
            self._cv.notify()

    def close(self, end_ms: int, timeout: float | None = None) -> bool:
        with self._cv:
            if not self._closing:
                self._enqueue(self._vad.seal(end_ms))
                self._preview = None
                self._closing = True
                self._cv.notify()
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _work(self) -> None:
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._finals or self._preview or self._closing)
                final = bool(self._finals)
                if final:
                    chunk = self._inflight = self._finals.popleft()
                elif self._closing:
                    return
                else:
                    chunk, self._preview = self._preview, None
            try:
                segment = decode_segment(self._decoder, chunk)
                if segment is not None:
                    if final:
                        self._on_final(segment)
                    else:
                        with self._cv:
                            current = self._vad.pending_id == chunk.id and not self._closing and not self._finals
                        if current:
                            self._on_partial(segment)
            except Exception:
                self._on_error("ASR_UNAVAILABLE")
            finally:
                if final:
                    with self._cv:
                        self._inflight = None
                        self._queue_ms -= chunk.end_ms - chunk.start_ms
