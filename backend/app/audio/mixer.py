from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
import math
from queue import Empty, SimpleQueue
from threading import Event, Thread
from time import perf_counter_ns

import av
import numpy as np

from app.config import ALIGN_WAIT_MS, FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE, SOURCE_BUFFER_MS
from app.models import Audio, Gap
from .frames import LessonClock, PCMFrame
from .wasapi import AudioUnavailable, NativeInput, WasapiDevices


class SourceTimeline:
    def __init__(self, source: NativeInput):
        self.source = source
        self._resample = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        self._blocks = deque()
        self._next_sample: int | None = None
        self._write_end: int | None = None
        self._fallback = False
        self._overflow = False
        self._timing_warning = False
        self._has_data = False

    def drain(self, clock: LessonClock, cursor: int) -> None:
        device = self.source.device
        for _ in range(SOURCE_BUFFER_MS // FRAME_MS):
            try:
                packet = self.source.packets.popleft()
            except IndexError:
                break
            if not packet.pcm or packet.frames <= 0:
                continue
            measured = math.isfinite(packet.adc_delay) and 0 <= packet.adc_delay <= 0.5
            correction_ns = int(packet.adc_delay * 1e9) if measured else packet.frames * 10**9 // device.sample_rate
            position = (packet.captured_ns - correction_ns - clock.origin_ns) * SAMPLE_RATE // 10**9
            if self._next_sample is None:
                self._next_sample = self._write_end = position
            elif measured:
                delta = position - self._next_sample
                frames_drift = abs(delta) // FRAME_SAMPLES
                if frames_drift:
                    shift = frames_drift * FRAME_SAMPLES * (1 if delta > 0 else -1)
                    self._next_sample += shift
                    self._write_end += shift
            if not measured and not self._fallback:
                self._timing_warning = True
            self._fallback = not measured
            self._overflow |= packet.overflow
            pcm = np.frombuffer(packet.pcm, dtype="<i2").reshape(1, -1)
            native = av.AudioFrame.from_ndarray(pcm, format="s16", layout=f"{device.channels}c")
            native.sample_rate = device.sample_rate
            self._next_sample += round(packet.frames * SAMPLE_RATE / device.sample_rate)
            for result in self._resample.resample(native):
                samples = result.to_ndarray().reshape(-1)
                self._blocks.append((self._write_end, samples))
                self._write_end += len(samples)
        floor = max(cursor, (self._write_end or cursor) - SOURCE_BUFFER_MS * SAMPLE_RATE // 1000)
        while self._blocks and self._blocks[0][0] + len(self._blocks[0][1]) <= floor:
            self._blocks.popleft()

    def ready(self, end: int) -> bool:
        return self._write_end is not None and self._write_end >= end

    def frame(self, start: int, active: bool) -> tuple[np.ndarray, str | None]:
        end = start + FRAME_SAMPLES
        samples = np.zeros(FRAME_SAMPLES, dtype=np.int16)
        covered = np.zeros(FRAME_SAMPLES, dtype=bool)
        for position, block in self._blocks:
            left = max(start, position)
            right = min(end, position + len(block))
            if left < right:
                samples[left - start:right - start] = block[left - position:right - position]
                covered[left - start:right - start] = True
        if not active:
            return samples, "device_lost"
        if self._overflow:
            self._overflow = False
            return samples, "buffer_overrun"
        if self._timing_warning:
            self._timing_warning = False
            return samples, "clock_estimated"
        known_gap = self._write_end is not None and self._write_end >= end and not covered.all()
        mic_gap = self.source.device.kind == "mic" and self._has_data and not covered.all()
        self._has_data |= bool(covered.any())
        return samples, "missing_frames" if known_gap or mic_gap else None


def mix_samples(samples: list[np.ndarray]) -> np.ndarray:
    if len(samples) == 1:
        return samples[0]
    return np.clip((samples[0].astype(np.int32) + samples[1]) / 2, -32768, 32767).astype(np.int16)


@dataclass(slots=True)
class Switch:
    audio: Audio
    sources: dict
    done: Future


class AudioCapture:
    def __init__(self, catalog: WasapiDevices, audio: Audio, on_frame, on_gap, on_loss, on_cut):
        self._catalog = catalog
        self._audio = audio
        self._on_frame, self._on_gap, self._on_loss, self._on_cut = on_frame, on_gap, on_loss, on_cut
        self._sources = catalog.prepare(audio, {})
        self._timelines = {kind: SourceTimeline(source) for kind, source in self._sources.items()}
        cycle = perf_counter_ns()
        self.clock = LessonClock(cycle)
        self._stop = Event()
        self._requests: SimpleQueue[Switch] = SimpleQueue()
        self._gap_starts: dict[str, tuple[int, str]] = {}
        self._lost = False
        self._cutoff_ms: int | None = None
        self._thread = Thread(target=self._run, name="mla-wasapi-mixer", daemon=True)
        self._thread.start()

    def switch(self, audio: Audio) -> int:
        if self._stop.is_set() or not self._thread.is_alive():
            raise AudioUnavailable("音频采集已结束")
        before = self._sources
        sources = self._catalog.prepare(audio, before)
        request = Switch(audio, sources, Future())
        self._requests.put(request)
        try:
            boundary = request.done.result(timeout=2)
        except Exception as exc:
            request.done.cancel()
            for kind, stream in sources.items():
                if before.get(kind) is not stream and self._sources.get(kind) is not stream:
                    stream.close()
            raise AudioUnavailable("未能在帧边界切换音源") from exc
        for kind, stream in before.items():
            if sources.get(kind) is not stream:
                stream.close()
        return boundary

    def close(self, end_ms: int | None = None) -> int:
        self._cutoff_ms = self.clock.at() if end_ms is None else end_ms
        self._stop.set()
        self._thread.join()
        for source in self._sources.values():
            source.close()
        return self._cutoff_ms

    def _switch_at(self, boundary: int) -> bool:
        try:
            request = self._requests.get_nowait()
        except Empty:
            return False
        if not request.done.set_running_or_notify_cancel():
            return False
        try:
            self._on_cut(boundary)
            for kind in self._gap_starts.copy():
                self._gap(kind, boundary, None)
            self._timelines = {
                kind: self._timelines[kind] if self._sources.get(kind) is stream else SourceTimeline(stream)
                for kind, stream in request.sources.items()
            }
            self._sources = request.sources
            self._audio = request.audio
            self._lost = False
        except BaseException as exc:
            request.done.set_exception(exc)
            raise
        request.done.set_result(boundary)
        return True

    def _gap(self, kind: str, at_ms: int, reason: str | None) -> None:
        existing = self._gap_starts.get(kind)
        if existing is not None:
            start_ms, previous = existing
            if previous == reason and at_ms - start_ms < 1000:
                return
            if at_ms > start_ms:
                self._on_gap(Gap(start_ms=start_ms, end_ms=at_ms, source=kind, reason=previous))
            del self._gap_starts[kind]
        if reason is not None:
            self._gap_starts[kind] = (at_ms, reason)

    def _run(self) -> None:
        position = 0
        last_mode = None
        try:
            while True:
                elapsed = self.clock.at()
                if self._stop.is_set() and position >= (self._cutoff_ms or 0):
                    break
                if not self._stop.is_set() and self._switch_at(position):
                    last_mode = None
                sample = position * SAMPLE_RATE // 1000
                end_sample = sample + FRAME_SAMPLES
                for timeline in self._timelines.values():
                    timeline.drain(self.clock, sample)
                due = elapsed >= position + FRAME_MS
                ready = all(timeline.ready(end_sample) for timeline in self._timelines.values())
                if not self._stop.is_set() and not (due and (ready or elapsed >= position + FRAME_MS + ALIGN_WAIT_MS)):
                    self._stop.wait(0.005)
                    continue
                frames = []
                active_sources = []
                for kind, timeline in self._timelines.items():
                    active = timeline.source.active()
                    samples, reason = timeline.frame(sample, active)
                    frames.append(samples)
                    self._gap(kind, position, reason)
                    if active:
                        active_sources.append(kind)
                mode = self._audio.mode
                if mode == "mix" and len(active_sources) == 1:
                    mode = "system" if active_sources[0] == "loopback" else "mic"
                if last_mode is not None and mode != last_mode:
                    self._on_cut(position)
                last_mode = mode
                self._on_frame(PCMFrame(position, mix_samples(frames), mode))
                position += FRAME_MS
                if not active_sources and not self._lost:
                    self._lost = True
                    self._on_loss("AUDIO_UNAVAILABLE")
        except Exception:
            self._on_loss("AUDIO_UNAVAILABLE")
        finally:
            for kind in self._gap_starts.copy():
                self._gap(kind, min(position, self._cutoff_ms) if self._cutoff_ms is not None else position, None)
