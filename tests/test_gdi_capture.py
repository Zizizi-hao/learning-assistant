import ctypes
from ctypes import wintypes
from io import BytesIO
import sys
from threading import Event, Thread
from time import perf_counter, perf_counter_ns, sleep
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from app.capture import monitor
from app.capture.selector import desktop_topology
from app.models import Monitor, Region


# Values above 32 bits catch accidental handle truncation in the bindings.
SCREEN = 0x100000001
MEMORY = 0x200000002
BITMAP = 0x300000003
PREVIOUS = 0x400000004
CONTEXT = 0x500000005


class Function:
    def __init__(self, name, call, calls):
        self.name, self.call, self.calls = name, call, calls
        self.argtypes = self.restype = None

    def __call__(self, *args):
        assert self.argtypes is not None and self.restype is not None, self.name
        self.calls.append((self.name, args))
        return self.call(*args)


class GDI:
    def __init__(self, fail=None):
        self.calls = []
        self.region = Region(left=-30, top=-20, width=3, height=2, monitors=[
            Monitor(name="test", left=-100, top=-100, width=200, height=200,
                    dpi_x=144, dpi_y=144, primary=True),
        ])
        self.rgb = np.array([[[255, 0, 0], [0, 255, 0], [0, 0, 255]],
                             [[21, 42, 63], [64, 128, 192], [254, 127, 1]]], dtype=np.uint8)
        self.selected = PREVIOUS

        def select(dc, obj):
            assert dc == MEMORY
            if fail == ("select" if obj == BITMAP else "restore"):
                return None
            if fail == ("select_error" if obj == BITMAP else "restore_error"):
                return monitor._HGDI_ERROR
            old, self.selected = self.selected, obj
            return old

        def copy_bits(dc, bitmap, first, count, target, info, usage):
            assert (dc, bitmap, first, count, usage) == (SCREEN, BITMAP, 0, self.region.height, 0)
            assert self.selected == PREVIOUS
            header = ctypes.cast(info, ctypes.POINTER(monitor._BitmapInfo)).contents.bmiHeader
            assert header.biSize == ctypes.sizeof(monitor._BitmapInfoHeader) == 40
            assert (header.biWidth, header.biHeight) == (self.region.width, -self.region.height)
            assert (header.biPlanes, header.biBitCount, header.biCompression) == (1, 32, 0)
            if fail == "get_bits":
                return count - 1
            pixels = np.full((2, 3, 4), 51, dtype=np.uint8)
            pixels[:, :, :3] = self.rgb[:, :, ::-1]
            ctypes.memmove(target, pixels.ctypes.data, pixels.nbytes)
            return count

        def bind(name, result):
            call = result if callable(result) else lambda *args: result
            return Function(name, call, self.calls)

        self.user32 = SimpleNamespace(
            GetDC=bind("GetDC", None if fail == "get_dc" else SCREEN),
            ReleaseDC=bind("ReleaseDC", 0 if fail == "release_dc" else 1),
            SetThreadDpiAwarenessContext=bind("SetThreadDpiAwarenessContext", CONTEXT),
        )
        self.gdi32 = SimpleNamespace(
            CreateCompatibleDC=bind("CreateCompatibleDC", None if fail == "create_dc" else MEMORY),
            CreateCompatibleBitmap=bind("CreateCompatibleBitmap", None if fail == "create_bitmap" else BITMAP),
            SelectObject=bind("SelectObject", select),
            BitBlt=bind("BitBlt", 0 if fail == "bit_blt" else 1),
            GetDIBits=bind("GetDIBits", copy_bits),
            DeleteDC=bind("DeleteDC", 0 if fail == "delete_dc" else 1),
            DeleteObject=bind("DeleteObject", 0 if fail == "delete_object" else 1),
        )

    def capture(self):
        return monitor._capture_region(self.region, self.user32, self.gdi32)

    def called(self, name):
        return [args for called, args in self.calls if called == name]


def test_gdi_region_pixels_dimensions_and_native_signatures():
    api = GDI()
    image = api.capture()
    assert image.size == (3, 2) and image.mode == "RGB"
    np.testing.assert_array_equal(np.asarray(image), api.rgb)
    actual = monitor.frame_features(image)
    manual = monitor.frame_features(Image.fromarray(api.rgb))
    np.testing.assert_array_equal(actual.gray, manual.gray)
    assert (actual.dhash, actual.deviation) == (manual.dhash, manual.deviation)
    assert api.called("GetDC") == [(None,)]
    assert api.called("CreateCompatibleDC") == [(SCREEN,)]
    assert api.called("CreateCompatibleBitmap") == [(SCREEN, 3, 2)]
    assert api.called("SelectObject") == [(MEMORY, BITMAP), (MEMORY, PREVIOUS)]
    assert api.called("BitBlt") == [(MEMORY, 0, 0, 3, 2, SCREEN, -30, -20, 0x00CC0020)]
    assert api.called("DeleteObject") == [(BITMAP,)]
    assert api.called("DeleteDC") == [(MEMORY,)]
    assert api.called("ReleaseDC") == [(None, SCREEN)]
    assert api.user32.GetDC.restype == api.gdi32.CreateCompatibleDC.restype == wintypes.HDC
    assert api.gdi32.CreateCompatibleBitmap.restype == wintypes.HBITMAP
    assert api.gdi32.SelectObject.restype == wintypes.HGDIOBJ
    assert ctypes.sizeof(api.gdi32.SelectObject.restype) == ctypes.sizeof(ctypes.c_void_p)


@pytest.mark.parametrize(("failure", "message", "release_count"), [
    ("get_dc", "GetDC", 0), ("create_dc", "CreateCompatibleDC", 1),
    ("create_bitmap", "CreateCompatibleBitmap", 2), ("select", "SelectObject", 3),
    ("select_error", "SelectObject", 3), ("bit_blt", "BitBlt", 3),
    ("restore", "SelectObject", 3), ("restore_error", "SelectObject", 3),
    ("get_bits", "GetDIBits", 3), ("delete_dc", "DeleteDC", 3),
    ("delete_object", "DeleteObject", 3), ("release_dc", "ReleaseDC", 3),
])
def test_gdi_releases_all_acquired_handles_on_failure(failure, message, release_count):
    api = GDI(failure)
    with pytest.raises(OSError, match=message):
        api.capture()
    releases = [(name, args) for name, args in api.calls if name in ("DeleteDC", "DeleteObject", "ReleaseDC")]
    expected = [("ReleaseDC", (None, SCREEN))]
    if release_count >= 2:
        expected.insert(0, ("DeleteDC", (MEMORY,)))
    if release_count == 3:
        expected.insert(1, ("DeleteObject", (BITMAP,)))
    assert releases == (expected if release_count else [])


@pytest.mark.parametrize("topology_changed", [None, 1, 2])
def test_sample_desktop_validates_before_and_after_and_restores_dpi(monkeypatch, topology_changed):
    api = GDI()
    monkeypatch.setattr(monitor.ctypes, "windll", SimpleNamespace(user32=api.user32, gdi32=api.gdi32))
    checks = []

    def validate(region):
        assert region is api.region
        checks.append(bool(api.called("BitBlt")))
        if len(checks) == topology_changed:
            raise monitor.TopologyChanged()

    monkeypatch.setattr(monitor, "validate_region", validate)
    if topology_changed:
        with pytest.raises(monitor.TopologyChanged):
            monitor.sample_desktop(api.region)
    else:
        start = perf_counter_ns()
        sample = monitor.sample_desktop(api.region)
        assert start <= sample.captured_ns <= perf_counter_ns()
        np.testing.assert_array_equal(np.asarray(sample.image), api.rgb)
    assert checks == ([False] if topology_changed == 1 else [False, True])
    dpi_calls = api.called("SetThreadDpiAwarenessContext")
    assert dpi_calls[0][0].value == ctypes.c_void_p(-4).value
    assert dpi_calls[1] == (CONTEXT,)


@pytest.mark.parametrize("fail_on_restore", [False, True])
def test_sample_desktop_dpi_context_failure(monkeypatch, fail_on_restore):
    api = GDI()
    calls = 0

    def set_context(_context):
        nonlocal calls
        calls += 1
        return CONTEXT if calls == 1 and fail_on_restore else None

    api.user32.SetThreadDpiAwarenessContext = Function("SetThreadDpiAwarenessContext", set_context, api.calls)
    monkeypatch.setattr(monitor.ctypes, "windll", SimpleNamespace(user32=api.user32, gdi32=api.gdi32))
    monkeypatch.setattr(monitor, "validate_region", lambda _region: None)
    with pytest.raises(monitor.TopologyChanged):
        monitor.sample_desktop(api.region)
    assert calls == (2 if fail_on_restore else 1)
    assert api.called("ReleaseDC") == ([(None, SCREEN)] if fail_on_restore else [])


@pytest.mark.skipif(sys.platform != "win32", reason="GDI requires Windows")
def test_real_gdi_capture_keeps_python_heartbeat_responsive():
    try:
        monitors = desktop_topology()
    except (OSError, RuntimeError):
        pytest.skip("Windows desktop is not available")
    primary = next(item for item in monitors if item.primary)
    small = Region(left=primary.left, top=primary.top, width=min(640, primary.width),
                   height=min(480, primary.height), monitors=monitors)
    left, top = min(item.left for item in monitors), min(item.top for item in monitors)
    large = Region(left=left, top=top, width=max(item.left + item.width for item in monitors) - left,
                   height=max(item.top + item.height for item in monitors) - top, monitors=monitors)
    # Read the selected screen region only, never save desktop contents to disk.
    # On a multi-monitor desktop the old ImageGrab code copied all screens even for this small region.
    stop = Event()
    ticks = []

    def heartbeat():
        while not stop.wait(0.001):
            ticks.append(perf_counter())

    thread = Thread(target=heartbeat)
    thread.start()
    try:
        sleep(0.05)
        for region in [small] * 8 + [large]:
            sample = monitor.sample_desktop(region)
            assert sample.image.size == (region.width, region.height)
            # The production candidate branch also encodes PNG in the worker thread.
            sample.image.save(BytesIO(), format="PNG")
            sleep(0.02)
        sleep(0.05)
    finally:
        stop.set()
        thread.join()
    assert len(ticks) > 5
    longest_gap = max(right - left for left, right in zip(ticks, ticks[1:]))
    # Account for Windows timer granularity and scheduling jitter, while detecting the
    # >100 ms GIL freeze of the full virtual desktop ImageGrab implementation.
    assert longest_gap < 0.080, f"heartbeat stalled for {longest_gap * 1000:.1f} ms"
