from dataclasses import dataclass
from time import perf_counter_ns

import numpy as np

from app.models import AudioMode


@dataclass(frozen=True, slots=True)
class PCMFrame:
    start_ms: int
    samples: np.ndarray
    source: AudioMode


@dataclass(frozen=True, slots=True)
class LessonClock:
    origin_ns: int

    def at(self, monotonic_ns: int | None = None) -> int:
        position = perf_counter_ns() if monotonic_ns is None else monotonic_ns
        return max(0, (position - self.origin_ns) // 1_000_000)
