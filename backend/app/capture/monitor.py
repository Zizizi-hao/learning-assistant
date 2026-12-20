"""Local auto-capture decisions, independent of desktop IO and persistence."""
from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import re
from time import perf_counter_ns
from typing import Literal

import numpy as np
from PIL import Image

from app.models import Region
from .selector import desktop_topology

SAMPLE_INTERVAL_S = 1.5
STABLE_S = 1.5
FUSION_S = 10
VISUAL_COOLDOWN_S = 20
SPEECH_COOLDOWN_S = 10
CANDIDATE_LIMIT = 60
_SPEECH = re.compile(
    r"重点|重點|注意看|记住|記住|这个公式|這個公式|这张图|這張圖|"
    r"\b(?:key\s+point|pay\s+attention|remember|this\s+formula|this\s+diagram)\b", re.IGNORECASE,
)
Trigger = Literal["visual", "speech", "both"]


@dataclass(frozen=True, slots=True)
class Features:
    gray: np.ndarray
    dhash: int
    deviation: float


def frame_features(image: Image.Image) -> Features:
    gray = image.convert("L")
    values = np.asarray(gray.resize((64, 64), Image.Resampling.BILINEAR), dtype=np.int16)
    small = np.asarray(gray.resize((9, 8), Image.Resampling.BILINEAR))
    bits = np.packbits((small[:, 1:] > small[:, :-1]).ravel())
    return Features(values, int.from_bytes(bits.tobytes(), "big"), float(values.std()))


def distance(first: Features, second: Features) -> tuple[float, int]:
    return float(np.abs(first.gray - second.gray).mean()), (first.dhash ^ second.dhash).bit_count()


@dataclass(frozen=True, slots=True)
class Proposal:
    trigger: Trigger
    reason: str
    now: float
    features: Features | None
    existing_id: str | None = None
    signal_at: float | None = None


class CandidateEngine:
    """Per-lesson history and signal correlation. Commit only after persistence succeeds."""

    def __init__(self):
        self.history: list[Features] = []
        self.count = 0
        self.last_created = -float("inf")
        self.reset_signals()

    def reset_signals(self) -> None:
        self.baseline: Features | None = None
        self.still: Features | None = None
        self.previous: Features | None = None
        self.still_since = 0.0
        self.visual_at: float | None = None
        self.speech_at: float | None = None
        self.speech_word = ""
        self.last_candidate: tuple[str, Trigger, float] | None = None

    def remember(self, features: Features) -> None:
        self.history.append(features)

    def discard_frame(self) -> None:
        self.still = self.previous = None
        self.visual_at = None

    def close_candidate(self, cid: str) -> None:
        if self.last_candidate and self.last_candidate[0] == cid:
            self.last_candidate = None

    def _reason(self, trigger: Trigger) -> str:
        if trigger == "visual":
            return "画面变化后已稳定"
        if trigger == "speech":
            return f"讲解重点提示：{self.speech_word}"
        return f"画面变化后已稳定，讲解重点提示：{self.speech_word}"

    def _upgrade(self, signal: Trigger, now: float) -> Proposal | None:
        if self.last_candidate is not None:
            cid, trigger, at = self.last_candidate
            if trigger != "both" and trigger != signal and 0 <= now - at <= FUSION_S:
                return Proposal("both", self._reason("both"), now, None, cid)
        return None

    def speech(self, text: str, now: float) -> Proposal | None:
        match = _SPEECH.search(text)
        if match is None:
            return None
        self.speech_at = now
        self.speech_word = match.group()
        return self._upgrade("speech", now)

    def sample(self, image: Image.Image | Features, now: float) -> Proposal | None:
        features = image if isinstance(image, Features) else frame_features(image)
        if features.deviation < 5:
            self.discard_frame()
            return None
        if self.baseline is None:
            self.baseline = features

        def stationary(first: Features, second: Features) -> bool:
            mad, hamming = distance(first, second)
            return mad <= 2 and hamming <= 3

        if (self.still is None or not stationary(self.previous, features)
                or not stationary(self.still, features)):
            self.still = self.previous = features
            self.still_since = now
            self.visual_at = None
            return None
        self.previous = features
        if now - self.still_since < STABLE_S:
            return None

        mad, hamming = distance(self.baseline, features)
        if mad >= 8 or hamming >= 10:
            self.baseline = features
            self.visual_at = now
            upgrade = self._upgrade("visual", now)
            if upgrade is not None:
                return upgrade
        visual = self.visual_at is not None and 0 <= now - self.visual_at <= FUSION_S
        speech = self.speech_at is not None and 0 <= now - self.speech_at <= FUSION_S
        if not (visual or speech) or self.count >= CANDIDATE_LIMIT:
            return None
        cooldown = SPEECH_COOLDOWN_S if speech else VISUAL_COOLDOWN_S
        if now - self.last_created < cooldown:
            return None
        for old in self.history:
            mad, hamming = distance(old, features)
            if mad <= 5 and hamming <= 6:
                return None
        trigger = "both" if visual and speech else "speech" if speech else "visual"
        return Proposal(trigger, self._reason(trigger), now, features,
                        signal_at=self.speech_at if speech else self.visual_at)

    def commit(self, proposal: Proposal, cid: str) -> None:
        if proposal.existing_id is None:
            self.count += 1
            self.last_created = proposal.now
            self.remember(proposal.features)
            self.last_candidate = (cid, proposal.trigger, proposal.signal_at if proposal.signal_at is not None else proposal.now)
        elif self.last_candidate is not None:
            self.last_candidate = (cid, "both", self.last_candidate[2])
        self.visual_at = self.speech_at = None


@dataclass(frozen=True, slots=True)
class DesktopSample:
    image: Image.Image
    features: Features
    captured_ns: int


class TopologyChanged(RuntimeError):
    pass


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", wintypes.DWORD * 1)]


_SRCCOPY = 0x00CC0020
_HGDI_ERROR = ctypes.c_void_p(-1).value


def _capture_region(region: Region, user32, gdi32) -> Image.Image:
    # WinDLL functions release the GIL during native calls. In particular, BitBlt
    # must copy only the selected physical rectangle, never the virtual desktop.
    get_dc = user32.GetDC
    get_dc.argtypes = (wintypes.HWND,)
    get_dc.restype = wintypes.HDC
    release_dc = user32.ReleaseDC
    release_dc.argtypes = (wintypes.HWND, wintypes.HDC)
    release_dc.restype = ctypes.c_int
    create_dc = gdi32.CreateCompatibleDC
    create_dc.argtypes = (wintypes.HDC,)
    create_dc.restype = wintypes.HDC
    create_bitmap = gdi32.CreateCompatibleBitmap
    create_bitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
    create_bitmap.restype = wintypes.HBITMAP
    select_object = gdi32.SelectObject
    select_object.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
    select_object.restype = wintypes.HGDIOBJ
    bit_blt = gdi32.BitBlt
    bit_blt.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD)
    bit_blt.restype = wintypes.BOOL
    get_bits = gdi32.GetDIBits
    get_bits.argtypes = (wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                         ctypes.c_void_p, ctypes.POINTER(_BitmapInfo), wintypes.UINT)
    get_bits.restype = ctypes.c_int
    delete_object = gdi32.DeleteObject
    delete_object.argtypes = (wintypes.HGDIOBJ,)
    delete_object.restype = wintypes.BOOL
    delete_dc = gdi32.DeleteDC
    delete_dc.argtypes = (wintypes.HDC,)
    delete_dc.restype = wintypes.BOOL

    screen = get_dc(None)
    if not screen:
        raise OSError("GDI GetDC 捕获失败")
    memory = bitmap = None
    width, height = region.width, region.height
    try:
        memory = create_dc(screen)
        if not memory:
            raise OSError("GDI CreateCompatibleDC 捕获失败")
        bitmap = create_bitmap(screen, width, height)
        if not bitmap:
            raise OSError("GDI CreateCompatibleBitmap 捕获失败")
        previous = select_object(memory, bitmap)
        if not previous or previous == _HGDI_ERROR:
            raise OSError("GDI SelectObject 捕获失败")
        if not bit_blt(memory, 0, 0, width, height, screen, region.left, region.top, _SRCCOPY):
            raise OSError("GDI BitBlt 捕获失败")
        # GetDIBits requires the source bitmap to be deselected from the DC.
        restored = select_object(memory, previous)
        if not restored or restored == _HGDI_ERROR:
            raise OSError("GDI SelectObject 恢复失败")

        info = _BitmapInfo()
        info.bmiHeader = _BitmapInfoHeader(
            biSize=ctypes.sizeof(_BitmapInfoHeader), biWidth=width, biHeight=-height,
            biPlanes=1, biBitCount=32, biCompression=0,  # BI_RGB, top-down BGRX
        )
        # Uninitialized storage avoids zeroing/copying a large buffer under the GIL.
        pixels = np.empty((height, width, 4), dtype=np.uint8)
        if get_bits(screen, bitmap, 0, height, pixels.ctypes.data, ctypes.byref(info), 0) != height:
            raise OSError("GDI GetDIBits 捕获失败")
    finally:
        # Delete the memory DC first, including on failed bitmap deselection.
        failures = []
        if memory and not delete_dc(memory):
            failures.append("DeleteDC")
        if bitmap and not delete_object(bitmap):
            failures.append("DeleteObject")
        if not release_dc(None, screen):
            failures.append("ReleaseDC")
        if failures:
            raise OSError(f"GDI 资源释放失败：{', '.join(failures)}")

    return Image.frombuffer("RGB", (width, height), pixels, "raw", "BGRX", width * 4, 1)


def validate_region(region: Region) -> None:
    try:
        monitors = desktop_topology()
        if sorted(monitors, key=lambda item: item.name) != sorted(region.monitors, key=lambda item: item.name):
            raise ValueError
        if (region.left < min(item.left for item in monitors)
                or region.top < min(item.top for item in monitors)
                or region.left + region.width > max(item.left + item.width for item in monitors)
                or region.top + region.height > max(item.top + item.height for item in monitors)):
            raise ValueError
    except (OSError, RuntimeError, ValueError, AttributeError) as exc:
        raise TopologyChanged("显示器布局、分辨率或缩放已变化，请重新框选监视区域。") from exc


def sample_desktop(region: Region) -> DesktopSample:
    """Check the topology on both sides of a physical-pixel capture."""
    user32 = ctypes.windll.user32
    set_context = user32.SetThreadDpiAwarenessContext
    set_context.argtypes = (wintypes.HANDLE,)
    set_context.restype = wintypes.HANDLE
    previous = set_context(ctypes.c_void_p(-4))
    if not previous:
        raise TopologyChanged("无法核验物理像素拓扑，请重新框选监视区域。")
    try:
        validate_region(region)
        before = perf_counter_ns()
        image = _capture_region(region, user32, ctypes.windll.gdi32)
        captured_ns = (before + perf_counter_ns()) // 2
        validate_region(region)
        return DesktopSample(image, frame_features(image), captured_ns)
    finally:
        if not set_context(previous):
            raise TopologyChanged("无法恢复 DPI 感知上下文，请重新框选监视区域。")
