from collections import deque
from dataclasses import dataclass
from uuid import uuid4

import numpy as np

from app.audio.frames import PCMFrame
from app.config import (
    ASR_OVERLAP_MS, ASR_PREVIEW_MS, FRAME_MS, SAMPLE_RATE, VAD_MAX_SPEECH_MS, VAD_MODE,
    VAD_PREROLL_MS, VAD_SILENCE_MS, VAD_START_FRAMES,
)
from app.models import AudioMode


@dataclass(frozen=True, slots=True)
class SpeechChunk:
    id: str
    decode_start_ms: int
    start_ms: int
    end_ms: int
    samples: np.ndarray
    source: AudioMode


class VadSegmenter:
    def __init__(self, is_voiced=None):
        if is_voiced is None:
            from webrtcvad import Vad

            detector = Vad(VAD_MODE)
            is_voiced = lambda samples: detector.is_speech(samples.tobytes(), SAMPLE_RATE)
        self._is_voiced = is_voiced
        self._lead = deque(maxlen=VAD_PREROLL_MS // FRAME_MS + VAD_START_FRAMES)
        self._frames: list[PCMFrame] = []
        self._overlap: list[PCMFrame] = []
        self._voiced = 0
        self._silent = 0
        self._id = ""
        self._next_preview = 0
        self._seen_ms = 0

    @property
    def frontier(self) -> int:
        if self._frames:
            return self._frames[0].start_ms
        return self._lead[0].start_ms if self._lead else self._seen_ms

    @property
    def pending_id(self) -> str | None:
        return self._id or None

    def _chunk(self, end_ms: int) -> SpeechChunk:
        frames = self._overlap + self._frames
        start_ms = frames[0].start_ms
        samples = np.concatenate([frame.samples for frame in frames])
        return SpeechChunk(
            id=self._id, decode_start_ms=start_ms, start_ms=self._frames[0].start_ms,
            end_ms=end_ms, samples=samples[: (end_ms - start_ms) * SAMPLE_RATE // 1000],
            source=self._frames[0].source,
        )

    def _finish(self, end_ms: int, keep_overlap: bool) -> SpeechChunk | None:
        chunk = self._chunk(end_ms) if self._frames and self._frames[0].start_ms < end_ms else None
        self._overlap = self._frames[-(ASR_OVERLAP_MS // FRAME_MS):] if keep_overlap else []
        self._frames = []
        self._lead.clear()
        self._voiced = self._silent = self._next_preview = 0
        self._id = ""
        return chunk

    def seal(self, end_ms: int) -> SpeechChunk | None:
        self._seen_ms = end_ms
        return self._finish(end_ms, keep_overlap=False)

    def feed(self, frame: PCMFrame) -> tuple[SpeechChunk | None, SpeechChunk | None]:
        voiced = self._is_voiced(frame.samples)
        end_ms = frame.start_ms + FRAME_MS
        self._seen_ms = end_ms
        if not self._frames:
            if self._overlap:
                self._frames = [frame]
            else:
                self._lead.append(frame)
                self._voiced = self._voiced + 1 if voiced else 0
                if self._voiced < VAD_START_FRAMES:
                    return None, None
                self._frames = list(self._lead)
                self._lead.clear()
            self._id = str(uuid4())
            self._next_preview = self._frames[0].start_ms + ASR_PREVIEW_MS
        else:
            self._frames.append(frame)

        self._silent = 0 if voiced else self._silent + FRAME_MS
        if self._silent >= VAD_SILENCE_MS:
            return self._finish(end_ms, keep_overlap=False), None
        if end_ms - self._frames[0].start_ms >= VAD_MAX_SPEECH_MS:
            return self._finish(end_ms, keep_overlap=True), None
        if end_ms >= self._next_preview:
            self._next_preview += ASR_PREVIEW_MS
            return None, self._chunk(end_ms)
        return None, None
