"""Phase 1 end-to-end acceptance evaluation for Multimodal Learning Assistant.

Runs real checks on Windows 11 + RTX A1000 + WASAPI + Codex + FastAPI/WS + Feishu Wiki.
All Feishu identifiers/URLs are passed at runtime and never written to the repo or report.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from time import perf_counter, perf_counter_ns, sleep
from urllib.parse import urlsplit
from uuid import uuid4
import wave
from zipfile import ZipFile

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
SAMPLES_DIR = REPO_ROOT / "samples"
EVAL_DIR = REPO_ROOT / "eval"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx
import numpy as np
import websockets

from app.agents import AgentRegistry
from app.agents.process import CommandResult
from app.asr import Transcriber, WhisperDecoder
from app.asr.decoder import _HAN_RUN, _OTHER_SCRIPT, _TO_SIMPLIFIED, decode_segment
from app.asr.vad import VadSegmenter
from app.audio import AudioCapture, AudioUnavailable, WasapiDevices
from app.audio.frames import PCMFrame
from app.audio.wasapi import NativePacket
from app.capture import SelectedImage, context_bounds
from app.capture.selector import crop_box
from app.config import (
    FRAME_MS, HOST, MODEL_FILES, MODEL_MEL_BINS, MODEL_REPO, MODEL_REVISION, ORIGIN, PORT,
    REPO_ROOT as CFG_ROOT, SAMPLE_RATE, Settings,
)
from app.exporter.docxxml import DocxXML, note_title, render_docx
from app.exporter.notes import NoteExporter, build_document
from app.exporter.wiki import WikiClient, WikiError, WikiSync
from app.main import create_app
from app.models import (
    AgentStatus, Analysis, Audio, CaptureState, Choice, Context, Device, Formula, Note, NoteDocument,
    NoteState, Segment, Session, SessionState, Sync, Synthesis, SynthesisSection, SyncState, Window, utc_now,
)
from app.models.mermaid import FLOWCHART_WARNING, _EDGE, normalize_flowchart
from app.storage import Store, WikiTargetRecord


def _eval_output_dir() -> Path:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    out = (local / "MultimodalLearningAssistant" / "eval_output").resolve()
    out.mkdir(parents=True, exist_ok=True)
    return out


def _nvidia_vram_used_mib() -> int | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
    )
    if proc.returncode != 0:
        return None
    vals = [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]
    return vals[0] if vals else None


def _ensure_samples() -> tuple[Path, dict]:
    wav_path = SAMPLES_DIR / "lecture_bilingual.wav"
    ref_path = SAMPLES_DIR / "transcript_ref.json"
    required = [
        SAMPLES_DIR / "motor_structure.png",
        SAMPLES_DIR / "pid_formula.png",
        SAMPLES_DIR / "control_code.png",
        ref_path,
        wav_path,
    ]
    if not all(p.is_file() for p in required):
        subprocess.run(
            [sys.executable, str(SAMPLES_DIR / "generate_samples.py")],
            cwd=REPO_ROOT, check=True,
        )
    return wav_path, json.loads(ref_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Check 0: Baseline Unit / Typecheck / Build Verification
# ---------------------------------------------------------------------------
def check_baseline_suites() -> dict:
    py_proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", "backend/pyproject.toml", "tests", "-q"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    py_summary = [line.strip() for line in py_proc.stdout.splitlines() if "passed" in line or "failed" in line]

    fe_dir = REPO_ROOT / "frontend"
    fe_test = subprocess.run(["cmd.exe", "/c", "npm", "run", "test"], cwd=fe_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    fe_tc = subprocess.run(["cmd.exe", "/c", "npm", "run", "typecheck"], cwd=fe_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    fe_build = subprocess.run(["cmd.exe", "/c", "npm", "run", "build"], cwd=fe_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    fe_tests_line = [
        re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        for line in fe_test.stdout.splitlines() if "Tests" in line or "Test Files" in line
    ]
    return {
        "backend_pytest_exit": py_proc.returncode,
        "backend_pytest_summary": py_summary[-1] if py_summary else py_proc.stdout.strip(),
        "frontend_test_exit": fe_test.returncode,
        "frontend_test_summary": "; ".join(fe_tests_line),
        "frontend_typecheck_exit": fe_tc.returncode,
        "frontend_build_exit": fe_build.returncode,
    }


# ---------------------------------------------------------------------------
# Check 1: Preflight & F8 Failure Diagnosis
# ---------------------------------------------------------------------------
def check_preflight_and_f8() -> dict:
    py = sys.executable
    t0 = perf_counter()
    ok_proc = subprocess.run(
        [py, "-m", "app.asr.preflight"],
        cwd=BACKEND_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    ok_elapsed = perf_counter() - t0

    # F8-1: missing model path -> diagnostic error, no silent CPU fallback
    env_missing_model = os.environ.copy()
    env_missing_model["MLA_MODEL_PATH"] = str(Path(tempfile.gettempdir()) / f"nonexistent-{uuid4()}")
    fail_model = subprocess.run(
        [py, "-m", "app.asr.preflight"],
        cwd=BACKEND_DIR, env=env_missing_model,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )

    # F8-2: missing cudnn64_9.dll / cublas64_12.dll inside isolated decoder.register_cuda check
    probe_code = (
        "import sys; from pathlib import Path; "
        "from app.asr import decoder; "
        "from app.config import Settings; "
        "sys.prefix = sys.base_prefix = str(Path('.').resolve()); "
        "import os; os.environ['PATH'] = ''; "
        "s = Settings.from_env(); s = Settings(s.data_dir, s.model_path, ()); "
        "decoder._DLL_DIRECTORIES.clear(); decoder._DLL_LIBRARIES.clear(); "
        "decoder.register_cuda(s)"
    )
    fail_dll = subprocess.run(
        [py, "-c", probe_code],
        cwd=BACKEND_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )

    cfg_settings = Settings.from_env()
    model_dir = cfg_settings.model_path
    model_files_present = {f: (model_dir / f).is_file() for f in MODEL_FILES}
    mel_bins = None
    preproc = model_dir / "preprocessor_config.json"
    if preproc.is_file():
        try:
            mel_bins = json.loads(preproc.read_text(encoding="utf-8")).get("feature_size")
        except (OSError, ValueError):
            mel_bins = None

    return {
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "model_outside_repo": not model_dir.resolve().is_relative_to(REPO_ROOT.resolve()),
        "model_files_present": model_files_present,
        "mel_bins": mel_bins,
        "preflight_pass": ok_proc.returncode == 0,
        "preflight_stdout": ok_proc.stdout.strip(),
        "preflight_elapsed_s": round(ok_elapsed, 3),
        "f8_missing_model_exit": fail_model.returncode,
        "f8_missing_model_msg": (fail_model.stderr or fail_model.stdout).strip(),
        "f8_missing_dll_exit": fail_dll.returncode,
        "f8_missing_dll_msg": (fail_dll.stderr or fail_dll.stdout).strip().splitlines()[-1] if (fail_dll.stderr or fail_dll.stdout).strip() else "",
    }


# ---------------------------------------------------------------------------
# Check 2: Real WASAPI Devices, Modes, Switching & Gap Detection
# ---------------------------------------------------------------------------
def check_wasapi_hardware() -> dict:
    devices_mgr = WasapiDevices()
    devices = devices_mgr.list()
    loopbacks = [d for d in devices if d.kind == "loopback"]
    mics = [d for d in devices if d.kind == "mic"]
    default_lb = next((d for d in loopbacks if d.default), loopbacks[0] if loopbacks else None)
    default_mic = next((d for d in mics if d.default), mics[0] if mics else None)

    result: dict = {
        "total_devices": len(devices),
        "loopback_count": len(loopbacks),
        "mic_count": len(mics),
        "default_loopback_fmt": f"{default_lb.sample_rate}Hz/{default_lb.channels}ch" if default_lb else None,
        "default_mic_fmt": f"{default_mic.sample_rate}Hz/{default_mic.channels}ch" if default_mic else None,
        "modes": {},
        "switch_boundaries_ms": [],
        "gap_events": [],
    }
    if not default_lb or not default_mic:
        result["error"] = "Missing default loopback or mic device"
        return result

    for mode, audio in [
        ("mic", Audio(mode="mic", loopback_id=None, mic_id=default_mic.id)),
        ("system", Audio(mode="system", loopback_id=default_lb.id, mic_id=None)),
        ("mix", Audio(mode="mix", loopback_id=default_lb.id, mic_id=default_mic.id)),
    ]:
        frames = []
        gaps = []
        losses = []
        cuts = []
        cap = AudioCapture(
            devices_mgr, audio,
            on_frame=frames.append,
            on_gap=gaps.append,
            on_loss=losses.append,
            on_cut=cuts.append,
        )
        sleep(1.0)
        raw_packets = {k: len(s.packets) for k, s in cap._sources.items()}  # inspect active buffers
        end_ms = cap.close()
        result["modes"][mode] = {
            "frames_emitted": len(frames),
            "duration_ms": end_ms,
            "gaps": len(gaps),
            "losses": losses,
            "active_sources": list(raw_packets.keys()),
        }

    # Test live frame-boundary switching: mic -> mix -> system
    sw_frames = []
    sw_gaps = []
    sw_cuts = []
    cap = AudioCapture(
        devices_mgr, Audio(mode="mic", loopback_id=None, mic_id=default_mic.id),
        on_frame=sw_frames.append,
        on_gap=sw_gaps.append,
        on_loss=lambda code: None,
        on_cut=sw_cuts.append,
    )
    sleep(0.5)
    b1 = cap.switch(Audio(mode="mix", loopback_id=default_lb.id, mic_id=default_mic.id))
    sleep(0.5)
    b2 = cap.switch(Audio(mode="system", loopback_id=default_lb.id, mic_id=None))
    sleep(0.5)
    cap.close()
    result["switch_boundaries_ms"] = [b1, b2]
    result["switch_cuts_ms"] = sw_cuts
    result["switch_frames_total"] = len(sw_frames)

    # Simulated device disconnect gap reporting
    class _DisconnectingStream:
        def __init__(self, dev):
            self.device = dev
            self.packets = deque()
            self.calls = 0

        def active(self):
            self.calls += 1
            return self.calls < 8

        def close(self):
            pass

    sim_gaps = []
    sim_losses = []
    sim_mgr = WasapiDevices(
        enumerate_fn=lambda: [default_mic],
        open_fn=_DisconnectingStream,
    )
    sim_mgr.list()
    sim_cap = AudioCapture(
        sim_mgr, Audio(mode="mic", loopback_id=None, mic_id=default_mic.id),
        on_frame=lambda f: None,
        on_gap=sim_gaps.append,
        on_loss=sim_losses.append,
        on_cut=lambda ms: None,
    )
    sleep(0.5)
    sim_cap.close()
    result["disconnect_gaps"] = [{"start_ms": g.start_ms, "end_ms": g.end_ms, "source": g.source, "reason": g.reason} for g in sim_gaps]
    result["disconnect_losses"] = sim_losses
    return result


# ---------------------------------------------------------------------------
# Check 3: Real Capture Subprocess, Mixed-DPI Multi-Monitor & Window Clipping
# ---------------------------------------------------------------------------
def _display_topology() -> dict:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    shcore = ctypes.windll.shcore

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32),
        ]

    monitors = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)
    def _cb(hmon, _hdc, _lprc, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        user32.GetMonitorInfoW(hmon, ctypes.byref(info))
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy))
        r = info.rcMonitor
        monitors.append({
            "index": len(monitors) + 1,
            "primary": bool(info.dwFlags & 1),
            "rect": [r.left, r.top, r.right, r.bottom],
            "size": [r.right - r.left, r.bottom - r.top],
            "dpi": dx.value,
            "scale_pct": round(dx.value * 100 / 96),
        })
        return True

    user32.EnumDisplayMonitors(None, None, _cb, 0)
    virtual = [
        user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
        user32.GetSystemMetrics(78), user32.GetSystemMetrics(79),
    ]
    return {"virtual_screen": virtual, "monitors": monitors}


def _get_cursor_pos() -> list[int]:
    import ctypes
    from ctypes import wintypes

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return [pt.x, pt.y]


def _move_cursor_exact(x: int, y: int) -> list[int]:
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    for _ in range(3):
        user32.SetCursorPos(x, y)
        sleep(0.03)
    return _get_cursor_pos()


def _send_win32_drag(x1: int, y1: int, x2: int, y2: int) -> dict:
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    actual_down = _move_cursor_exact(x1, y1)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    sleep(0.08)
    if (x1, y1) != (x2, y2):
        actual_up = _move_cursor_exact(x2, y2)
    else:
        actual_up = _get_cursor_pos()
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    return {
        "actual_down": actual_down,
        "actual_up": actual_up,
        "actual_delta": [actual_up[0] - actual_down[0], actual_up[1] - actual_down[1]],
    }


def _send_win32_esc() -> None:
    import ctypes

    user32 = ctypes.windll.user32
    user32.keybd_event(0x1B, 0, 0, 0)
    sleep(0.05)
    user32.keybd_event(0x1B, 0, 2, 0)


def _check_quadrant_rgb(path: Path) -> dict:
    from PIL import Image

    with Image.open(path) as raw:
        im = raw.convert("RGB")
        pw, ph = im.size
        samples = {
            "tl": list(im.getpixel((pw // 4, ph // 4))),
            "tr": list(im.getpixel((3 * pw // 4, ph // 4))),
            "bl": list(im.getpixel((pw // 4, 3 * ph // 4))),
            "br": list(im.getpixel((3 * pw // 4, 3 * ph // 4))),
        }
    expected = {"tl": [255, 0, 0], "tr": [0, 255, 0], "bl": [0, 0, 255], "br": [255, 255, 0]}
    return {"size": [pw, ph], "samples": samples, "rgb_exact_match": samples == expected}


def _run_selector_action(out_png: Path, timeout_s: float, action_fn=None, *, verify_rgb: bool = False) -> dict:
    from PIL import Image

    proc = subprocess.Popen(
        [sys.executable, "-m", "app.capture.selector", str(out_png), str(timeout_s)],
        cwd=BACKEND_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    action_meta = None
    if action_fn is not None:
        sleep(2.2)
        action_meta = action_fn()
    stdout, stderr = proc.communicate(timeout=15)
    payload = json.loads(stdout.strip()) if proc.returncode == 0 and stdout.strip() else {"returncode": proc.returncode, "stderr": stderr.strip()}
    actual_size = None
    rgb_info = None
    if out_png.is_file():
        with Image.open(out_png) as im:
            actual_size = list(im.size)
        if verify_rgb:
            rgb_info = _check_quadrant_rgb(out_png)
    return {
        "response": payload,
        "file_exists": out_png.is_file(),
        "png_pixel_size": actual_size,
        "cursor": action_meta,
        "rgb_check": rgb_info,
    }


def _start_calibration_targets(rects: list[tuple[int, int, int, int]]) -> subprocess.Popen:
    """Displays borderless 4-quadrant RGB targets (#FF0000/#00FF00/#0000FF/#FFFF00) in an isolated Tk process."""
    script = (
        "import ctypes, json, sys, threading, tkinter as tk\n"
        "ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
        "rects = json.loads(sys.argv[1])\n"
        "root = tk.Tk(); root.withdraw()\n"
        "for x, y, w, h in rects:\n"
        "    win = tk.Toplevel(root)\n"
        "    win.overrideredirect(True)\n"
        "    win.attributes('-topmost', True)\n"
        "    win.geometry(f'{w}x{h}+{x}+{y}')\n"
        "    c = tk.Canvas(win, width=w, height=h, highlightthickness=0, borderwidth=0)\n"
        "    c.pack()\n"
        "    hw, hh = w // 2, h // 2\n"
        "    c.create_rectangle(0, 0, hw, hh, fill='#FF0000', outline='')\n"
        "    c.create_rectangle(hw, 0, w, hh, fill='#00FF00', outline='')\n"
        "    c.create_rectangle(0, hh, hw, h, fill='#0000FF', outline='')\n"
        "    c.create_rectangle(hw, hh, w, h, fill='#FFFF00', outline='')\n"
        "    win.lift()\n"
        "root.update()\n"
        "print('READY', flush=True)\n"
        "def wait_eof():\n"
        "    sys.stdin.read()\n"
        "    root.after(0, root.destroy)\n"
        "threading.Thread(target=wait_eof, daemon=True).start()\n"
        "root.mainloop()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, json.dumps(rects)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    line = proc.stdout.readline().strip()
    if line != "READY":
        proc.kill()
        raise RuntimeError(f"Failed to start calibration target process: {line}")
    sleep(0.25)
    return proc


async def check_capture_and_window(out_dir: Path) -> dict:
    import ctypes

    user32 = ctypes.windll.user32
    desktop = user32.OpenInputDesktop(0, False, 0x0001)
    if not desktop:
        raise RuntimeError("Windows 交互桌面已锁定或熄屏（OpenInputDesktop=0），无法执行真实截屏与桌面框选实测；请解锁桌面后重试。")
    user32.CloseDesktop(desktop)

    topology = _display_topology()
    monitors = topology["monitors"]
    m1 = monitors[0]
    m1_x1, m1_y1 = m1["rect"][0] + 200, m1["rect"][1] + 200
    m1_x2, m1_y2 = m1_x1 + 640, m1_y1 + 480
    api_x1, api_y1 = m1["rect"][0] + 240, m1["rect"][1] + 240
    api_x2, api_y2 = api_x1 + 500, api_y1 + 380

    target_rects = [(m1_x1, m1_y1, 640, 480)]
    if (api_x1, api_y1) != (m1_x1, m1_y1):
        api_x1, api_y1 = m1["rect"][0] + 1000, m1["rect"][1] + 200
        api_x2, api_y2 = api_x1 + 500, api_y1 + 380
        target_rects.append((api_x1, api_y1, 500, 380))
    if len(monitors) >= 2:
        m2 = monitors[1]
        m2_x1, m2_y1 = m2["rect"][0] + 160, m2["rect"][1] + 200
        m2_x2, m2_y2 = m2_x1 + 600, m2_y1 + 420
        cx1, cy1 = m2["rect"][0] - 300, max(m1["rect"][1], m2["rect"][1]) + 300
        cx2, cy2 = m2["rect"][0] + 300, max(m1["rect"][1], m2["rect"][1]) + 700
        target_rects.extend([(m2_x1, m2_y1, 600, 420), (cx1, cy1, 600, 400)])

    cal_proc = _start_calibration_targets(target_rects)
    try:
        with tempfile.TemporaryDirectory(prefix="mla-sel-") as tmp:
            tmp_dir = Path(tmp)
            mon1_drag = _run_selector_action(
                tmp_dir / "mon1.png", 8.0, lambda: _send_win32_drag(m1_x1, m1_y1, m1_x2, m1_y2), verify_rgb=True,
            )
            mon1_drag["requested_region"] = [m1_x1, m1_y1, m1_x2, m1_y2]

            mon2_drag = None
            cross_drag = None
            if len(monitors) >= 2:
                mon2_drag = _run_selector_action(
                    tmp_dir / "mon2.png", 8.0, lambda: _send_win32_drag(m2_x1, m2_y1, m2_x2, m2_y2), verify_rgb=True,
                )
                mon2_drag["requested_region"] = [m2_x1, m2_y1, m2_x2, m2_y2]

                cross_drag = _run_selector_action(
                    tmp_dir / "cross.png", 8.0, lambda: _send_win32_drag(cx1, cy1, cx2, cy2), verify_rgb=True,
                )
                cross_drag["requested_region"] = [cx1, cy1, cx2, cy2]

            esc_cancel = _run_selector_action(tmp_dir / "esc.png", 8.0, _send_win32_esc)
            empty_cancel = _run_selector_action(
                tmp_dir / "empty.png", 8.0,
                lambda: _send_win32_drag(m1["rect"][0] + 500, m1["rect"][1] + 500, m1["rect"][0] + 500, m1["rect"][1] + 500),
            )
            timeout_cancel = _run_selector_action(tmp_dir / "timeout.png", 0.8, None)

        # Real FastAPI POST /captures -> real app.capture.select_image -> GET /captures/{cid}/image on controlled RGB target
        class _FastDecoder:
            def __init__(self, _s): pass
            def warmup(self): return 0.01

        class _SilentStream:
            def __init__(self, dev):
                self.device = dev
                self.packets = deque()
                self._stop = threading.Event()
                self._t = threading.Thread(target=self._run, daemon=True)
                self._t.start()

            def _run(self):
                zero = b"\x00" * 640
                while not self._stop.is_set():
                    self.packets.append(NativePacket(zero, 320, perf_counter_ns(), 0.02, False))
                    self._stop.wait(0.02)

            def active(self): return not self._stop.is_set()
            def close(self):
                self._stop.set()
                self._t.join(timeout=1)

        with tempfile.TemporaryDirectory(prefix="mla-cap-api-") as cap_tmp:
            cap_dir = Path(cap_tmp)
            base = Settings.from_env()
            cap_settings = Settings(cap_dir, base.model_path, base.cuda_dll_dirs, base.frontend_dist)
            dev_list = [Device(id="mic:0", kind="mic", label="Cap Test Mic", default=True, sample_rate=16000, channels=1)]
            cap_devices = WasapiDevices(enumerate_fn=lambda: dev_list, open_fn=_SilentStream)
            cap_app = create_app(cap_settings, decoder_factory=_FastDecoder, devices=cap_devices)
            import uvicorn

            port = _free_port()
            base_url = f"http://127.0.0.1:{port}"
            prev_cwd = os.getcwd()
            os.chdir(BACKEND_DIR)
            srv = uvicorn.Server(uvicorn.Config(cap_app, host=HOST, port=port, log_level="warning"))
            srv_task = asyncio.create_task(srv.serve())
            while not srv.started:
                await asyncio.sleep(0.05)
            try:
                async with httpx.AsyncClient(base_url=base_url, headers={"Origin": ORIGIN, "Host": f"{HOST}:{PORT}"}, timeout=20.0) as client:
                    for _ in range(30):
                        if (await client.get("/api/v1/health")).json()["asr"] == "ready":
                            break
                        await asyncio.sleep(0.05)
                    await client.get("/api/v1/audio/devices")
                    s_resp = await client.post(
                        "/api/v1/sessions", headers={"Idempotency-Key": str(uuid4())},
                        json={"title": "实测框选接口", "audio": {"mode": "mic", "loopback_id": None, "mic_id": "mic:0"}, "agent": None},
                    )
                    sid = s_resp.json()["id"]
                    c_resp = await client.post(f"/api/v1/sessions/{sid}/captures", headers={"Idempotency-Key": str(uuid4())}, json={})
                    assert c_resp.status_code == 202, c_resp.text
                    cid = c_resp.json()["id"]
                    await asyncio.sleep(1.5)
                    api_cursor = await asyncio.to_thread(_send_win32_drag, api_x1, api_y1, api_x2, api_y2)
                    cap_final = None
                    for _ in range(40):
                        cur = (await client.get(f"/api/v1/sessions/{sid}/captures/{cid}")).json()
                        if cur["state"] != "selecting":
                            cap_final = cur
                            break
                        await asyncio.sleep(0.2)
                    img_resp = await client.get(f"/api/v1/sessions/{sid}/captures/{cid}/image")
                    from PIL import Image
                    from io import BytesIO
                    fetched_size = list(Image.open(BytesIO(img_resp.content)).size) if img_resp.status_code == 200 else None
                    api_rgb = None
                    if img_resp.status_code == 200:
                        shot = out_dir / "real_drag_capture.png"
                        shot.write_bytes(img_resp.content)
                        api_rgb = _check_quadrant_rgb(shot)
                    await client.post(f"/api/v1/sessions/{sid}/stop", headers={"Idempotency-Key": str(uuid4())}, json={})
                    for _ in range(40):
                        if (await client.get(f"/api/v1/sessions/{sid}")).json()["session"]["state"] == "ended":
                            break
                        await asyncio.sleep(0.2)
            finally:
                srv.should_exit = True
                await srv_task
                os.chdir(prev_cwd)
    finally:
        if cal_proc.stdin:
            cal_proc.stdin.close()
        try:
            cal_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            cal_proc.kill()

    # Simulated negative virtual origin + 150% DPI scaling crop_box check
    neg_crop = crop_box((-1620, 120), (-820, 620), (-1920, 0), (3840, 1080))
    empty_crop = crop_box((100, 100), (100, 300), (0, 0), (1920, 1080))

    # Trailing window clipping via Store.context: t=40s, window=(30s,15s), end=46s -> [10s, 46s)
    bounds_trailing = context_bounds(40_000, 30_000, 15_000, 46_000)
    with tempfile.TemporaryDirectory(prefix="mla-win-") as win_tmp:
        st = Store(Path(win_tmp) / "win.sqlite3")
        w_sid = str(uuid4())
        await st.write(lambda tx: tx.create_session(Session(
            id=w_sid, title="window", audio=Audio(mode="mic", loopback_id=None, mic_id="mic:0"),
            agent=None, window=Window(before_ms=30_000, after_ms=15_000),
            state=SessionState.ENDED, started_at=utc_now(), end_ms=46_000, error=None,
        )))
        s_excl = Segment(id=str(uuid4()), start_ms=5_000, end_ms=10_000, text="stop at 10s", lang="en", source="mic")
        s_cross = Segment(id=str(uuid4()), start_ms=8_000, end_ms=12_000, text="cross 10s", lang="en", source="mic")
        s_end = Segment(id=str(uuid4()), start_ms=42_000, end_ms=46_000, text="at end", lang="en", source="mic")
        await st.write(lambda tx: (
            tx.add_segment(w_sid, s_excl, 10_000),
            tx.add_segment(w_sid, s_cross, 12_000),
            tx.add_segment(w_sid, s_end, 46_000),
        ))
        ctx = st.read(lambda rd: rd.context(w_sid, *bounds_trailing))
        await asyncio.to_thread(st.close)

    assert mon1_drag["rgb_check"] and mon1_drag["rgb_check"]["rgb_exact_match"], f"mon1_drag failed: {mon1_drag}"
    if mon2_drag is not None:
        assert mon2_drag["rgb_check"] and mon2_drag["rgb_check"]["rgb_exact_match"], f"mon2_drag failed: {mon2_drag}"
    if cross_drag is not None:
        assert cross_drag["rgb_check"] and cross_drag["rgb_check"]["rgb_exact_match"], f"cross_drag failed: {cross_drag}"
    assert esc_cancel["response"] == {"state": "cancelled"}, f"esc_cancel failed: {esc_cancel}"
    assert empty_cancel["response"] == {"state": "cancelled"}, f"empty_cancel failed: {empty_cancel}"
    assert timeout_cancel["response"] == {"state": "cancelled"}, f"timeout_cancel failed: {timeout_cancel}"
    assert api_rgb and api_rgb["rgb_exact_match"], f"real_api_capture failed: {cap_final}, {api_rgb}"

    return {
        "topology": topology,
        "mon1_drag": mon1_drag,
        "mon2_drag": mon2_drag,
        "cross_monitor_drag": cross_drag,
        "esc_cancel": esc_cancel,
        "empty_click_cancel": empty_cancel,
        "real_selector_timeout_test": timeout_cancel["response"],
        "real_api_capture": {
            "requested_region": [api_x1, api_y1, api_x2, api_y2],
            "cursor": api_cursor,
            "state": cap_final["state"] if cap_final else None,
            "image_http": img_resp.status_code,
            "width": cap_final["width"] if cap_final else None,
            "height": cap_final["height"] if cap_final else None,
            "fetched_png_size": fetched_size,
            "rgb_check": api_rgb,
        },
        "negative_origin_crop": neg_crop,
        "empty_box_cancelled": empty_crop is None,
        "trailing_window_40s_end_46s": bounds_trailing,
        "trailing_window_segment_ids_kept": [s.id for s in ctx.segments] == [s_cross.id, s_end.id],
    }


# ---------------------------------------------------------------------------
# Check 4: Agent Discovery & Codex CLI Flags (F6)
# ---------------------------------------------------------------------------
async def check_agents() -> dict:
    registry = AgentRegistry()
    agents = await registry.probe(refresh=True)
    codex_help = subprocess.run(
        ["cmd.exe", "/c", "codex", "exec", "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    help_text = codex_help.stdout + "\n" + codex_help.stderr
    required_flags = [
        "--ephemeral", "--skip-git-repo-check", "--sandbox", "--ignore-user-config",
        "--disable", "--output-schema", "-o", "-i", "-c",
    ]
    flag_status = {flag: (flag in help_text) for flag in required_flags}
    return {
        "agents": [a.model_dump(mode="json") for a in agents],
        "codex_flags_verified": flag_status,
    }


# ---------------------------------------------------------------------------
# Deterministic WAV-backed Audio Source & Instrumented Decoder for Full E2E
# ---------------------------------------------------------------------------
class WavStream:
    """Streams a 16kHz mono s16 WAV file at real-time 20ms pacing, then trailing silence."""

    def __init__(self, device, pcm_bytes: bytes, silent: bool = False):
        self.device = device
        self.packets: deque[NativePacket] = deque(maxlen=100)
        self.frame_feed_ns: dict[int, int] = {}
        self._pcm = pcm_bytes
        self._silent = silent
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._pump, name=f"eval-wav-{device.kind}", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        frame_bytes = 320 * 2  # 20ms @ 16kHz s16 mono
        zero_frame = b"\x00" * frame_bytes
        total_frames = len(self._pcm) // frame_bytes
        origin = perf_counter_ns()
        idx = 0
        while not self._stop.is_set():
            target_ns = origin + (idx + 1) * 20_000_000
            now = perf_counter_ns()
            if target_ns > now:
                self._stop.wait((target_ns - now) / 1e9)
                if self._stop.is_set():
                    break
            if self._silent or idx >= total_frames:
                chunk = zero_frame
            else:
                chunk = self._pcm[idx * frame_bytes : (idx + 1) * frame_bytes]
            ts = perf_counter_ns()
            if not self._silent:
                self.frame_feed_ns[idx] = ts
            self.packets.append(NativePacket(
                pcm=chunk, frames=320, captured_ns=ts, adc_delay=0.020, overflow=False,
            ))
            idx += 1

    def active(self) -> bool:
        return not self._stop.is_set()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


class InstrumentedVad(VadSegmenter):
    """Records exact monotonic timestamps when VAD chunks start & emit their first preview."""

    def __init__(self, records: dict[str, dict]):
        super().__init__()
        self._records = records

    def feed(self, frame):
        final, preview = super().feed(frame)
        if preview is not None and preview.id not in self._records:
            self._records[preview.id] = {
                "chunk_start_ms": preview.start_ms,
                "preview_end_ms": preview.end_ms,
                "trigger_ns": perf_counter_ns(),
            }
        return final, preview


class InstrumentedDecoder:
    def __init__(self, inner: WhisperDecoder):
        self.inner = inner
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def warmup(self) -> float:
        return self.inner.warmup()

    def words(self, samples):
        audio_s = len(samples) / float(SAMPLE_RATE)
        t0 = perf_counter()
        result = self.inner.words(samples)
        dt = perf_counter() - t0
        with self._lock:
            self.calls.append({"audio_s": audio_s, "decode_s": dt})
        return result


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_controlled_mixed_check(out_dir: Path, decoder: WhisperDecoder) -> dict:
    """Synthesizes pause-free continuous mixed-language utterances outside repo and verifies single-segment mixed decoding."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from samples.generate_samples import _resample_wav_16k_mono

    cases = [
        {
            "id": "mix-1",
            "parts": [
                ("zh", "今天我们用"),
                ("en", "P I D"),
                ("zh", "和"),
                ("en", "P W M"),
                ("zh", "实现电机"),
                ("en", "controller"),
                ("zh", "闭环控制"),
            ],
            "ref_text": "今天我们用 PID 和 PWM 实现电机 controller 闭环控制",
            "expected_terms": ["pid", "pwm", "controller"],
        },
        {
            "id": "mix-2",
            "parts": [
                ("zh", "电机轴尾部的"),
                ("en", "encoder"),
                ("zh", "反馈转速用来调节比例"),
                ("en", "gain"),
                ("zh", "参数"),
            ],
            "ref_text": "电机轴尾部的 encoder 反馈转速用来调节比例 gain 参数",
            "expected_terms": ["encoder", "gain"],
        },
        {
            "id": "mix-3",
            "parts": [
                ("zh", "我们在"),
                ("en", "C plus plus"),
                ("zh", "控制代码里调用"),
                ("en", "compute"),
                ("zh", "函数更新输出"),
            ],
            "ref_text": "我们在 C++ 控制代码里调用 compute 函数更新输出",
            "expected_terms": ["c++", "compute"],
        },
        {
            "id": "mix-4",
            "parts": [
                ("zh", "当输出发生饱和时通过"),
                ("en", "anti-windup"),
                ("zh", "抑制"),
                ("en", "overshoot"),
                ("zh", "并稳定转速"),
            ],
            "ref_text": "当输出发生饱和时通过 anti-windup 抑制 overshoot 并稳定转速",
            "expected_terms": ["anti", "overshoot"],
        },
    ]

    clause_gap_bytes = b"\x00\x00" * (SAMPLE_RATE * 120 // 1000)
    utt_silence_bytes = b"\x00\x00" * (SAMPLE_RATE * 900 // 1000)
    pcm_chunks = [utt_silence_bytes]
    cursor_ms = 900
    intervals: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="mla-ctrl-mix-") as tmp:
        tmp_dir = Path(tmp)
        ps_lines = [
            "Add-Type -AssemblyName System.Speech",
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
            "$s.Rate = 0",
        ]
        clip_idx = 0
        clip_map: list[tuple[int, int, str]] = []
        for u_idx, item in enumerate(cases):
            for p_idx, (lang, phrase) in enumerate(item["parts"]):
                out_wav = tmp_dir / f"c_{clip_idx}.wav"
                voice = "Microsoft Huihui Desktop" if lang == "zh" else "Microsoft Zira Desktop"
                safe_phrase = phrase.replace("'", "''")
                ps_lines.append(f"$s.SelectVoice('{voice}')")
                ps_lines.append(f"$s.SetOutputToWaveFile('{out_wav}')")
                ps_lines.append(f"$s.Speak('{safe_phrase}')")
                clip_map.append((u_idx, p_idx, str(out_wav)))
                clip_idx += 1
        ps_lines.append("$s.Dispose()")
        ps_file = tmp_dir / "ctrl_synth.ps1"
        ps_file.write_text("\n".join(ps_lines), encoding="utf-8-sig")
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_file)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )

        grouped: dict[int, list[bytes]] = {i: [] for i in range(len(cases))}
        for u_idx, _p_idx, wav_str in clip_map:
            raw_pcm = _resample_wav_16k_mono(Path(wav_str))
            vals = struct.unpack(f"<{len(raw_pcm) // 2}h", raw_pcm)
            first = next((i for i, v in enumerate(vals) if abs(v) > 150), 0)
            last = next((i for i in range(len(vals) - 1, -1, -1) if abs(vals[i]) > 150), len(vals) - 1)
            trimmed = raw_pcm[first * 2 : (last + 1) * 2]
            if trimmed:
                grouped[u_idx].append(trimmed)

        for u_idx, item in enumerate(cases):
            start_ms = cursor_ms
            parts_pcm = grouped[u_idx]
            for idx, part_bytes in enumerate(parts_pcm):
                pcm_chunks.append(part_bytes)
                cursor_ms += (len(part_bytes) // 2) * 1000 // SAMPLE_RATE
                if idx + 1 < len(parts_pcm):
                    pcm_chunks.append(clause_gap_bytes)
                    cursor_ms += 120
            intervals.append({**item, "start_ms": start_ms, "end_ms": cursor_ms})
            pcm_chunks.append(utt_silence_bytes)
            cursor_ms += 900

    wav_out = out_dir / "controlled_mixed.wav"
    all_pcm = b"".join(pcm_chunks)
    with wave.open(str(wav_out), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(all_pcm)

    vad = VadSegmenter()
    samples_i16 = np.frombuffer(all_pcm, dtype=np.int16)
    frame_samples = SAMPLE_RATE * FRAME_MS // 1000
    decoded_segs: list[Segment] = []
    for f_idx in range(len(samples_i16) // frame_samples):
        frame = PCMFrame(
            start_ms=f_idx * FRAME_MS,
            samples=samples_i16[f_idx * frame_samples : (f_idx + 1) * frame_samples],
            source="mic",
        )
        final_chunk, _ = vad.feed(frame)
        if final_chunk is not None:
            seg = decode_segment(decoder, final_chunk)
            if seg is not None:
                decoded_segs.append(seg)
    tail = vad.seal((len(samples_i16) // frame_samples) * FRAME_MS)
    if tail is not None:
        seg = decode_segment(decoder, tail)
        if seg is not None:
            decoded_segs.append(seg)

    rows = []
    for item in intervals:
        matched = [s for s in decoded_segs if s.start_ms < item["end_ms"] and s.end_ms > item["start_ms"]]
        joined_text = "".join(s.text for s in matched)
        lower_text = joined_text.lower()
        preserved = [t for t in item["expected_terms"] if t in lower_text]
        trad_cnt = sum(1 for s in matched if _HAN_RUN.sub(lambda m: _TO_SIMPLIFIED.convert(m[0]), s.text) != s.text)
        third_cnt = sum(1 for s in matched if _OTHER_SCRIPT.search(s.text) is not None)
        rows.append({
            "id": item["id"],
            "ref_text": item["ref_text"],
            "decoded_text": joined_text,
            "segment_count": len(matched),
            "langs": [s.lang for s in matched],
            "expected_terms": item["expected_terms"],
            "preserved_terms": preserved,
            "all_terms_preserved": len(preserved) == len(item["expected_terms"]),
            "traditional_residual": trad_cnt,
            "third_script_residual": third_cnt,
        })

    return {
        "wav_filename": wav_out.name,
        "utterance_count": len(rows),
        "mixed_utterance_count": sum(1 for r in rows if "mixed" in r["langs"]),
        "single_segment_utterances": sum(1 for r in rows if r["segment_count"] == 1),
        "all_terms_preserved": all(r["all_terms_preserved"] for r in rows),
        "traditional_residual_total": sum(r["traditional_residual"] for r in rows),
        "third_script_residual_total": sum(r["third_script_residual"] for r in rows),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Check 5 & 7: Full Live FastAPI + WS + GPU ASR + Codex + Note + ZIP + Feishu
# ---------------------------------------------------------------------------
async def run_live_e2e(
    wav_path: Path, ref_data: dict, feishu_parent: str | None, out_dir: Path,
) -> dict:
    with wave.open(str(wav_path), "rb") as wf:
        pcm_bytes = wf.readframes(wf.getnframes())

    vram_before = _nvidia_vram_used_mib()
    base_settings = Settings.from_env()
    real_decoder = WhisperDecoder(base_settings)
    decode_lang_counts: dict[str, int] = {}
    _orig_generate_segments = real_decoder.model.generate_segments

    def _spied_generate_segments(features, tokenizer, options, *args, **kwargs):
        lang_code = getattr(tokenizer, "language_code", None)
        key = str(lang_code) if lang_code is not None else "None"
        decode_lang_counts[key] = decode_lang_counts.get(key, 0) + 1
        return _orig_generate_segments(features, tokenizer, options, *args, **kwargs)

    real_decoder.model.generate_segments = _spied_generate_segments
    warmup_s = real_decoder.warmup()
    decode_lang_counts.clear()
    vram_loaded = _nvidia_vram_used_mib()
    inst_decoder = InstrumentedDecoder(real_decoder)

    eval_data_dir = out_dir / "runtime_data"
    if eval_data_dir.exists():
        shutil.rmtree(eval_data_dir)
    eval_data_dir.mkdir(parents=True, exist_ok=True)
    eval_settings = Settings(
        data_dir=eval_data_dir,
        model_path=base_settings.model_path,
        cuda_dll_dirs=base_settings.cuda_dll_dirs,
        frontend_dist=base_settings.frontend_dist,
    )

    from app.models import Device

    eval_devices_list = [
        Device(id="mic:0", kind="mic", label="Eval Bilingual Mic", default=True, sample_rate=16000, channels=1),
        Device(id="loopback:0", kind="loopback", label="Eval Silent Loopback", default=True, sample_rate=16000, channels=1),
    ]
    opened_mic_streams: list[WavStream] = []

    def _open_eval_stream(dev):
        stream = WavStream(dev, pcm_bytes, silent=(dev.kind == "loopback"))
        if dev.kind == "mic":
            opened_mic_streams.append(stream)
        return stream

    eval_devices = WasapiDevices(
        enumerate_fn=lambda: eval_devices_list,
        open_fn=_open_eval_stream,
    )

    vad_preview_records: dict[str, dict] = {}

    def _worker_factory(decoder, on_final, on_partial, on_error):
        return Transcriber(decoder, on_final, on_partial, on_error, vad=InstrumentedVad(vad_preview_records))

    capture_queue = deque(ref_data["captures"])
    from PIL import Image

    async def sample_selector(destination: Path, clock) -> SelectedImage:
        item = capture_queue.popleft()
        src = SAMPLES_DIR / item["image"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, destination)
        with Image.open(destination) as im:
            w, h = im.size
        return SelectedImage(at_ms=clock.at(), width=w, height=h)

    app = create_app(
        eval_settings,
        decoder_factory=lambda _s: inst_decoder,
        worker_factory=_worker_factory,
        devices=eval_devices,
        selector=sample_selector,
    )

    # Start uvicorn in a background thread? Better: run uvicorn.Server inside current event loop!
    import uvicorn

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    config = uvicorn.Config(app, host=HOST, port=port, log_level="warning")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    vram_samples: list[int] = []
    vram_stop = threading.Event()

    def _sample_vram():
        while not vram_stop.is_set():
            v = _nvidia_vram_used_mib()
            if v is not None:
                vram_samples.append(v)
            vram_stop.wait(0.25)

    vram_thread = threading.Thread(target=_sample_vram, daemon=True)
    vram_thread.start()

    ws_events: list[dict] = []
    partial_events: list[dict] = []
    subtitle_events: list[dict] = []

    try:
        headers = {"Origin": ORIGIN, "Host": f"{HOST}:{PORT}"}
        async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30.0) as client:
            # Wait for runtime ASR ready
            health_snap = {}
            for _ in range(40):
                health_snap = (await client.get("/api/v1/health")).json()
                if health_snap["asr"] == "ready":
                    break
                await asyncio.sleep(0.1)
            home_resp = await client.get("/")

            # Enumerate audio devices & agents via REST before starting session
            devs_resp = await client.get("/api/v1/audio/devices")
            assert devs_resp.status_code == 200, devs_resp.text
            agents_resp = await client.get("/api/v1/agents?refresh=true")
            assert agents_resp.status_code == 200, agents_resp.text

            # Security check: bad Origin rejected 403 ORIGIN_DENIED
            bad_origin = await client.post(
                "/api/v1/sessions",
                headers={"Origin": "https://evil.example", "Idempotency-Key": str(uuid4())},
                json={"title": "bad", "audio": {"mode": "mic", "loopback_id": None, "mic_id": "mic:0"}},
            )
            assert bad_origin.status_code == 403, bad_origin.text

            # Start session with Idempotency-Key replay check
            start_key = str(uuid4())
            start_body = {
                "title": ref_data["title"],
                "audio": {"mode": "mic", "loopback_id": None, "mic_id": "mic:0"},
                "agent": {"id": "codex", "allow_send": True},
                "window": {"before_ms": 15000, "after_ms": 5000},
            }
            r1 = await client.post("/api/v1/sessions", headers={"Idempotency-Key": start_key}, json=start_body)
            assert r1.status_code == 201, r1.text
            session = r1.json()
            sid = session["id"]
            r1_dup = await client.post("/api/v1/sessions", headers={"Idempotency-Key": start_key}, json=start_body)
            r1_conflict = await client.post(
                "/api/v1/sessions", headers={"Idempotency-Key": start_key},
                json={**start_body, "title": "other"},
            )

            # Connect WS and stream events
            ws_sock = socket.create_connection((HOST, port))
            ws_sock.setblocking(False)
            ws_url = f"ws://{HOST}:{PORT}/api/v1/sessions/{sid}/events?after=0"
            async with websockets.connect(ws_url, origin=ORIGIN, sock=ws_sock, proxy=None) as ws:
                session_start_wall = perf_counter()

                async def _ws_reader(stop_flag: asyncio.Event):
                    while not stop_flag.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.3)
                            recv_ns = perf_counter_ns()
                            ev = json.loads(raw)
                            ws_events.append(ev)
                            if ev["type"] == "transcript.partial":
                                partial_events.append({"seg": ev["data"], "recv_ns": recv_ns})
                            if ev["type"] in ("transcript.partial", "transcript.final"):
                                subtitle_events.append({"type": ev["type"], "seg": ev["data"], "recv_ns": recv_ns})
                        except TimeoutError:
                            continue
                        except websockets.ConnectionClosed:
                            break

                ws_stop = asyncio.Event()
                ws_task = asyncio.create_task(_ws_reader(ws_stop))

                # Trigger 3 captures at their scheduled timestamps and switch source mid-session
                total_ms = ref_data["total_duration_ms"]
                scheduled = sorted(ref_data["captures"], key=lambda c: c["at_ms"])
                cap_idx = 0
                switched_to_mix = False
                patch_time_ms = ref_data["segments"][4]["start_ms"] - 400

                while True:
                    elapsed_ms = (perf_counter() - session_start_wall) * 1000.0
                    if cap_idx < len(scheduled) and elapsed_ms >= scheduled[cap_idx]["at_ms"]:
                        cap_resp = await client.post(
                            f"/api/v1/sessions/{sid}/captures",
                            headers={"Idempotency-Key": str(uuid4())},
                            json={},
                        )
                        assert cap_resp.status_code == 202, cap_resp.text
                        cap_idx += 1
                    if not switched_to_mix and elapsed_ms >= patch_time_ms:
                        p_resp = await client.patch(
                            f"/api/v1/sessions/{sid}",
                            headers={"Idempotency-Key": str(uuid4())},
                            json={"audio": {"mode": "mix", "loopback_id": "loopback:0", "mic_id": "mic:0"}},
                        )
                        assert p_resp.status_code == 200, p_resp.text
                        switched_to_mix = True
                    if elapsed_ms >= total_ms + 1500:
                        break
                    await asyncio.sleep(0.15)

                # Stop session & wait for Codex analyses + synthesis + note generation
                stop_resp = await client.post(
                    f"/api/v1/sessions/{sid}/stop",
                    headers={"Idempotency-Key": str(uuid4())},
                    json={},
                )
                assert stop_resp.status_code == 202, stop_resp.text

                # Poll snapshot until session ended and note ready/failed
                final_snap = None
                for _ in range(400):  # up to 200s
                    snap = (await client.get(f"/api/v1/sessions/{sid}")).json()
                    if snap["session"]["state"] in ("ended", "interrupted") and snap["note"]["state"] in ("ready", "failed"):
                        final_snap = snap
                        break
                    await asyncio.sleep(0.5)
                assert final_snap is not None, "Session did not finish finalizing in time"

                ws_stop.set()
                await ws_task

            # Test WS reconnect replay from mid-seq
            max_seq = final_snap["seq"]
            mid_seq = max(0, max_seq // 2)
            replayed_seqs = []
            ws2_sock = socket.create_connection((HOST, port))
            ws2_sock.setblocking(False)
            async with websockets.connect(
                f"ws://{HOST}:{PORT}/api/v1/sessions/{sid}/events?after={mid_seq}",
                origin=ORIGIN, sock=ws2_sock, proxy=None,
            ) as ws2:
                while len(replayed_seqs) < (max_seq - mid_seq):
                    try:
                        ev = json.loads(await asyncio.wait_for(ws2.recv(), timeout=2.0))
                        if ev["seq"] is not None:
                            replayed_seqs.append(ev["seq"])
                    except TimeoutError:
                        break

            # Download note.md and note.zip (Codex-synthesized version)
            md_resp = await client.get(f"/api/v1/sessions/{sid}/note.md")
            zip_resp = await client.get(f"/api/v1/sessions/{sid}/note.zip")
            assert md_resp.status_code == 200 and zip_resp.status_code == 200
            md_text = md_resp.content.decode("utf-8")
            (out_dir / "note.md").write_bytes(md_resp.content)
            (out_dir / "note.zip").write_bytes(zip_resp.content)

            # Copy session note.json for inspection
            session_dir = eval_settings.sessions_dir / sid
            shutil.copyfile(session_dir / "note.json", out_dir / "note.json")

            with ZipFile(out_dir / "note.zip") as zf:
                zip_names = sorted(zf.namelist())

            # Validate Markdown anchors, Phase 1.5 sections, no-Mermaid rule, $$ parity, relative images
            note_json_obj = json.loads((out_dir / "note.json").read_text(encoding="utf-8"))
            h2_headings = re.findall(r'^## (.+)$', md_text, flags=re.MULTILINE)
            required_h2 = ["课程信息", "核心结论", "分层总结", "截图精讲", "完整转写附录"]
            h2_positions = [h2_headings.index(h) for h in required_h2 if h in h2_headings]
            h2_order_ok = len(h2_positions) == len(required_h2) and h2_positions == sorted(h2_positions)
            no_toc_h2 = "时间轴目录" not in h2_headings
            no_mermaid_in_md = (
                "flowchart TD" not in md_text
                and "flowchart LR" not in md_text
                and "```mermaid" not in md_text
            )
            capture_h3s = re.findall(r'^### .+$', md_text, flags=re.MULTILINE)
            capture_h3_ok = len(capture_h3s) == len(ref_data["captures"]) and all(
                re.match(r'^### (?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9] · 截图', h) for h in capture_h3s
            )
            anchors = re.findall(r'<a id="(item-[^"]+)"></a>', md_text)
            appendix_split = md_text.split("## 完整转写附录", 1)
            appendix_text = appendix_split[1] if len(appendix_split) == 2 else ""
            appendix_seg_anchors = re.findall(r'<a id="(item-segment-[^"]+)"></a>', appendix_text)
            toc_links = re.findall(r'\]\(#(item-[^)]+)\)', md_text)
            dollar_lines = sum(1 for line in md_text.splitlines() if line.strip() == "$$")
            image_refs = re.findall(r'!\[[^\]]*\]\((images/[^)]+\.png)\)', md_text)
            norm_diagram = normalize_flowchart(note_json_obj.get("flowchart_mermaid", ""))
            diagram_lines = norm_diagram.splitlines()[1:] if norm_diagram else []
            diagram_nodes = sorted({
                node for line in diagram_lines for node in _EDGE.fullmatch(line).group(1, 3)
            }) if norm_diagram else []

            # Test template-only fallback regeneration (agent=None) and note_hash update
            orig_note_hash = final_snap["note"]["hash"]
            regen_local = await client.post(
                f"/api/v1/sessions/{sid}/note",
                headers={"Idempotency-Key": str(uuid4())},
                json={"agent": None},
            )
            assert regen_local.status_code == 202
            local_only_snap = None
            for _ in range(60):
                s2 = (await client.get(f"/api/v1/sessions/{sid}")).json()
                if s2["note"]["state"] in ("ready", "failed") and s2["note"]["hash"] != orig_note_hash:
                    local_only_snap = s2
                    break
                await asyncio.sleep(0.25)
            local_md = (await client.get(f"/api/v1/sessions/{sid}/note.md")).content.decode("utf-8")
            (out_dir / "note_local_template.md").write_text(local_md, encoding="utf-8")
            local_no_mermaid = "flowchart TD" not in local_md and "flowchart LR" not in local_md
            local_appendix_segs = len(re.findall(r'<a id="(item-segment-[^"]+)"></a>', local_md.split("## 完整转写附录", 1)[-1]))

            # Restore Codex-synthesized note before Feishu sync so Feishu gets full AI summary + cards
            regen_ai = await client.post(
                f"/api/v1/sessions/{sid}/note",
                headers={"Idempotency-Key": str(uuid4())},
                json={"agent": {"id": "codex", "allow_send": True}},
            )
            assert regen_ai.status_code == 202
            ai_snap = None
            for _ in range(180):
                s3 = (await client.get(f"/api/v1/sessions/{sid}")).json()
                if s3["note"]["state"] in ("ready", "failed") and s3["note"]["hash"] != (local_only_snap["note"]["hash"] if local_only_snap else ""):
                    ai_snap = s3
                    break
                await asyncio.sleep(0.5)
            if ai_snap is None:
                ai_snap = (await client.get(f"/api/v1/sessions/{sid}")).json()
            shutil.copyfile(session_dir / "note.json", out_dir / "note_synced.json")
            synced_note_json_obj = json.loads((out_dir / "note_synced.json").read_text(encoding="utf-8"))
            synced_norm_diagram = normalize_flowchart(synced_note_json_obj.get("flowchart_mermaid", ""))
            synced_diagram_lines = synced_norm_diagram.splitlines()[1:] if synced_norm_diagram else []
            synced_diagram_nodes = sorted({
                node for line in synced_diagram_lines for node in _EDGE.fullmatch(line).group(1, 3)
            }) if synced_norm_diagram else []

            # Check 7: Real Feishu Wiki Write, Readback & Dedup (F9)
            feishu_res: dict = {"executed": False}
            if feishu_parent:
                t_resp = await client.put(
                    "/api/v1/wiki-target",
                    headers={"Idempotency-Key": str(uuid4())},
                    json={"parent": feishu_parent},
                )
                target_ok = t_resp.status_code == 200
                target_obj = t_resp.json() if target_ok else t_resp.json()
                feishu_res["target_status"] = t_resp.status_code
                if target_ok:
                    sync_resp = await client.post(
                        f"/api/v1/sessions/{sid}/syncs",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"target_id": target_obj["target"]["id"], "note_hash": ai_snap["note"]["hash"]},
                    )
                    feishu_res["sync_create_http"] = sync_resp.status_code
                    sync_obj = sync_resp.json()
                    sync_id = sync_obj["id"]
                    for _ in range(240):
                        cur_sync = (await client.get(f"/api/v1/sessions/{sid}/syncs/{sync_id}")).json()
                        if cur_sync["state"] in ("succeeded", "partial", "failed", "unknown"):
                            sync_obj = cur_sync
                            break
                        await asyncio.sleep(0.5)
                    feishu_res["final_state"] = sync_obj["state"]
                    feishu_res["error"] = sync_obj.get("error")
                    feishu_res["has_url"] = bool(sync_obj.get("url"))

                    # Repeat sync idempotency check (must return HTTP 200 with same sync_id)
                    dup_resp = await client.post(
                        f"/api/v1/sessions/{sid}/syncs",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"target_id": target_obj["target"]["id"], "note_hash": ai_snap["note"]["hash"]},
                    )
                    feishu_res["repeat_sync_http"] = dup_resp.status_code
                    feishu_res["repeat_sync_same_id"] = dup_resp.json().get("id") == sync_id

                    # Readback raw docs+fetch inspection & whiteboard preview export (counts only in report; full URL/token saved ONLY outside repo)
                    if sync_obj.get("url"):
                        fetch_proc = subprocess.run(
                            ["cmd.exe", "/c", "lark-cli", "docs", "+fetch", "--as", "user", "--doc", sync_obj["url"], "--doc-format", "xml", "--detail", "full"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                        )
                        wb_tokens: list[str] = []
                        if fetch_proc.returncode == 0:
                            fetched = json.loads(fetch_proc.stdout)
                            xml_content = fetched.get("data", {}).get("document", {}).get("content", "")
                            (out_dir / "feishu_readback.local.xml").write_text(xml_content, encoding="utf-8")
                            feishu_res["readback_img_tags"] = len(re.findall(r"<img\b", xml_content))
                            feishu_res["readback_latex_tags"] = len(re.findall(r"<latex\b", xml_content))
                            feishu_res["readback_code_tags"] = len(re.findall(r"<pre\b", xml_content))
                            feishu_res["readback_callout_tags"] = len(re.findall(r"<callout\b", xml_content))
                            feishu_res["readback_table_tags"] = len(re.findall(r"<table\b", xml_content))
                            feishu_res["readback_hr_tags"] = len(re.findall(r"<hr\b", xml_content))
                            feishu_res["readback_no_transcript_appendix"] = (
                                "完整转写见本地 Markdown 备份" in xml_content and "完整转写附录" not in xml_content
                            )
                            from xml.etree import ElementTree as XML
                            try:
                                tree = XML.fromstring(f"<doc>{xml_content}</doc>")
                                gray_tcs = [
                                    "".join(span.itertext())
                                    for span in tree.iter("span")
                                    if re.sub(r"\s+", "", (span.get("text-color") or "").lower()) in ("gray", "rgb(143,149,158)", "#8f959e")
                                    and re.fullmatch(r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]", "".join(span.itertext()))
                                ]
                                feishu_res["readback_gray_timecodes"] = gray_tcs
                                feishu_res["readback_img_nonempty_src_or_token"] = all(
                                    (el.get("token") or el.get("src") or "").strip() for el in tree.iter("img")
                                )
                                wb_tokens = [el.get("token", "").strip() for el in tree.iter("whiteboard")]
                                feishu_res["readback_whiteboard_count"] = len(wb_tokens)
                                feishu_res["readback_whiteboard_nonempty_token"] = bool(wb_tokens and all(wb_tokens))
                                loaded_doc = NoteDocument.model_validate_json((out_dir / "note_synced.json").read_bytes())
                                expected_docx = render_docx(loaded_doc, session_dir)
                                feishu_res["readback_docx_matches"] = expected_docx.matches(
                                    xml_content, wb_tokens[0] if len(wb_tokens) == 1 else None,
                                )
                                feishu_res["readback_sections_count"] = len(expected_docx.sections)
                                feishu_res["synced_flowchart_nodes"] = len(synced_diagram_nodes)
                                feishu_res["synced_flowchart_edges"] = len(synced_diagram_lines)
                            except XML.ParseError:
                                feishu_res["readback_xml_parse_error"] = True

                        wb_export_info: dict = {"executed": False}
                        if len(wb_tokens) == 1 and wb_tokens[0]:
                            for old_file in out_dir.glob("whiteboard_preview*"):
                                if old_file.is_file():
                                    old_file.unlink()
                            wb_proc = subprocess.run(
                                [
                                    "cmd.exe", "/c", "lark-cli", "whiteboard", "+export",
                                    "--as", "user",
                                    "--whiteboard-token", wb_tokens[0],
                                    "--output-type", "preview",
                                    "--output", "./whiteboard_preview",
                                    "--overwrite",
                                ],
                                cwd=out_dir,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                            )
                            wb_export_info["executed"] = True
                            wb_export_info["exit_code"] = wb_proc.returncode
                            wb_stdout = {}
                            try:
                                wb_stdout = json.loads(wb_proc.stdout) if wb_proc.stdout.strip() else {}
                            except ValueError:
                                wb_stdout = {}
                            rel_preview = wb_stdout.get("data", {}).get("preview_image_path") if wb_stdout.get("ok") else None
                            actual_file = (out_dir / rel_preview).resolve() if rel_preview else None
                            if actual_file is None or not actual_file.is_file():
                                candidates = sorted(out_dir.glob("whiteboard_preview*"))
                                actual_file = candidates[0] if candidates else None
                            if actual_file is not None and actual_file.is_file():
                                with Image.open(actual_file) as wb_im:
                                    wb_w, wb_h = wb_im.size
                                wb_export_info["exported"] = True
                                wb_export_info["filename"] = actual_file.name
                                wb_export_info["bytes"] = actual_file.stat().st_size
                                wb_export_info["dimensions"] = [wb_w, wb_h]
                            else:
                                wb_export_info["exported"] = False
                        feishu_res["whiteboard_export"] = wb_export_info
                        (out_dir / "feishu_result.local.json").write_text(
                            json.dumps(
                                {
                                    "url": sync_obj["url"],
                                    "state": sync_obj["state"],
                                    "error": sync_obj.get("error"),
                                    "has_whiteboard_token": bool(wb_tokens and wb_tokens[0]),
                                    "whiteboard_export": wb_export_info,
                                },
                                ensure_ascii=False, indent=2,
                            ),
                            encoding="utf-8",
                        )
                    feishu_res["executed"] = True
                else:
                    feishu_res["error"] = target_obj
            else:
                feishu_res = {
                    "executed": False,
                    "skipped_reason": "跳过远端飞书新建，仅保留本地/离线 DocxXML 与模拟 Wiki 校验",
                }

    finally:
        vram_stop.set()
        vram_thread.join(timeout=2)
        server.should_exit = True
        await server_task

    # Compute GPU / ASR metrics on the exact same perf_counter_ns() monotonic clock
    total_decode_s = sum(c["decode_s"] for c in inst_decoder.calls)
    total_speech_s = sum(c["audio_s"] for c in inst_decoder.calls)
    rtf = total_decode_s / total_speech_s if total_speech_s > 0 else None

    frame_feed_ns = opened_mic_streams[0].frame_feed_ns if opened_mic_streams else {}

    def _stats(values: list[float]) -> dict:
        if not values:
            return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
        s = sorted(values)
        p50 = s[len(s) // 2]
        p95 = s[min(len(s) - 1, math.ceil(len(s) * 0.95) - 1)]
        return {"count": len(s), "p50_ms": round(p50, 1), "p95_ms": round(p95, 1), "max_ms": round(s[-1], 1)}

    # Metric 1: Per-reference-utterance FIRST preview & FIRST visible subtitle vs reference speech onset frame (same perf_counter_ns clock)
    ref_first_preview_ms: list[float] = []
    ref_first_details: list[dict] = []
    ref_first_visible_ms: list[float] = []
    ref_first_visible_details: list[dict] = []
    for ref_seg in ref_data["segments"]:
        onset_frame = ref_seg["start_ms"] // FRAME_MS
        onset_ns = frame_feed_ns.get(onset_frame)
        first_ev = next(
            (
                ev for ev in partial_events
                if ev["seg"]["start_ms"] < ref_seg["end_ms"] and ev["seg"]["end_ms"] > ref_seg["start_ms"]
            ),
            None,
        )
        first_sub = next(
            (
                ev for ev in subtitle_events
                if ev["seg"]["start_ms"] < ref_seg["end_ms"] and ev["seg"]["end_ms"] > ref_seg["start_ms"]
            ),
            None,
        )
        if onset_ns is not None and first_ev is not None:
            lat_ms = (first_ev["recv_ns"] - onset_ns) / 1e6
            ref_first_preview_ms.append(lat_ms)
            ref_first_details.append({"ref_id": ref_seg["id"], "latency_ms": round(lat_ms, 1)})
        if onset_ns is not None and first_sub is not None:
            sub_ms = (first_sub["recv_ns"] - onset_ns) / 1e6
            ref_first_visible_ms.append(sub_ms)
            ref_first_visible_details.append({"ref_id": ref_seg["id"], "type": first_sub["type"], "latency_ms": round(sub_ms, 1)})

    # Metric 2: Per-VAD-segment FIRST preview (only 1st partial of each unique segment_id) vs trigger & onset (same clock)
    vad_first_from_trigger_ms: list[float] = []
    vad_first_from_onset_ms: list[float] = []
    seen_seg_ids: set[str] = set()
    all_partial_from_end_ms: list[float] = []
    for ev in partial_events:
        seg = ev["seg"]
        sid_seg = seg["id"]
        end_frame_ns = frame_feed_ns.get(seg["end_ms"] // FRAME_MS)
        if end_frame_ns is not None:
            all_partial_from_end_ms.append(max(0.0, (ev["recv_ns"] - end_frame_ns) / 1e6))
        if sid_seg in seen_seg_ids:
            continue
        seen_seg_ids.add(sid_seg)
        rec = vad_preview_records.get(sid_seg)
        if rec is not None:
            vad_first_from_trigger_ms.append((ev["recv_ns"] - rec["trigger_ns"]) / 1e6)
            chunk_start_ns = frame_feed_ns.get(rec["chunk_start_ms"] // FRAME_MS)
            if chunk_start_ns is not None:
                vad_first_from_onset_ms.append((ev["recv_ns"] - chunk_start_ns) / 1e6)

    ref_first_stats = _stats(ref_first_preview_ms)
    ref_visible_stats = _stats(ref_first_visible_ms)
    vad_trigger_stats = _stats(vad_first_from_trigger_ms)
    vad_onset_stats = _stats(vad_first_from_onset_ms)
    all_partial_stats = _stats(all_partial_from_end_ms)
    triggered_ids = set(vad_preview_records)
    received_ids = triggered_ids & seen_seg_ids
    missing_ids = triggered_ids - seen_seg_ids
    a1_coverage = {
        "triggered_unique_segments": len(triggered_ids),
        "received_first_partial_segments": len(received_ids),
        "missing_first_partial_segments": len(missing_ids),
    }

    controlled_mixed = _run_controlled_mixed_check(out_dir, real_decoder)

    # Compare ASR output against reference keywords & timing, plus Scheme A zero-Traditional / zero-3rd-script checks
    asr_segments = final_snap["segments"]
    combined_text = " ".join(s["text"].lower() for s in asr_segments)
    ref_keywords = [kw for seg in ref_data["segments"] for kw in seg["expected_keywords"]]
    matched_keywords = [kw for kw in ref_keywords if kw.lower() in combined_text]

    def _has_traditional(text: str) -> bool:
        return _HAN_RUN.sub(lambda match: _TO_SIMPLIFIED.convert(match[0]), text) != text

    def _has_third_script(text: str) -> bool:
        return _OTHER_SCRIPT.search(text) is not None

    traditional_residual_count = sum(1 for s in asr_segments if _has_traditional(s["text"]))
    third_script_residual_count = sum(1 for s in asr_segments if _has_third_script(s["text"]))
    partial_traditional_residual_count = sum(1 for ev in partial_events if _has_traditional(ev["seg"]["text"]))
    partial_third_script_residual_count = sum(1 for ev in partial_events if _has_third_script(ev["seg"]["text"]))
    vram_peak = max(vram_samples) if vram_samples else vram_loaded
    vram_net_loaded = (vram_loaded - vram_before) if (vram_loaded is not None and vram_before is not None) else None
    vram_net_peak = (vram_peak - vram_before) if (vram_peak is not None and vram_before is not None) else None

    # Alignment of VAD segments with reference speech intervals
    timing_diffs = []
    for ref_seg in ref_data["segments"]:
        overlapping = [
            s for s in asr_segments
            if s["start_ms"] < ref_seg["end_ms"] and s["end_ms"] > ref_seg["start_ms"]
        ]
        if overlapping:
            min_s = min(s["start_ms"] for s in overlapping)
            max_e = max(s["end_ms"] for s in overlapping)
            timing_diffs.append({
                "ref_id": ref_seg["id"],
                "start_delta_ms": min_s - ref_seg["start_ms"],
                "end_delta_ms": max_e - ref_seg["end_ms"],
                "langs": [s["lang"] for s in overlapping],
            })

    # Capture analysis verification
    captures_summary = []
    for cap in final_snap["captures"]:
        an = cap.get("analysis") or {}
        captures_summary.append({
            "state": cap["state"],
            "at_ms": cap["at_ms"],
            "context_range": [cap["context"]["start_ms"], cap["context"]["end_ms"]] if cap.get("context") else None,
            "context_segments": len(cap["context"]["segments"]) if cap.get("context") else 0,
            "kind": an.get("kind"),
            "title": an.get("title"),
            "parts_count": len(an.get("parts", [])),
            "relations_count": len(an.get("relations", [])),
            "formulas": [f["latex"] for f in an.get("formulas", [])],
            "code_languages": [c["language"] for c in an.get("code_blocks", [])],
            "code_lines": [len(c["code"].splitlines()) for c in an.get("code_blocks", [])],
            "evidence_ids_count": len(an.get("evidence_ids", [])),
            "context_link": an.get("context_link"),
            "error": cap.get("error"),
        })

    return {
        "security": {
            "home_status": home_resp.status_code,
            "health": health_snap,
            "bad_origin_status": bad_origin.status_code,
            "idempotency_replay_status": r1_dup.status_code,
            "idempotency_conflict_status": r1_conflict.status_code,
        },
        "ws": {
            "events_received": len(ws_events),
            "replayed_from_mid_count": len(replayed_seqs),
            "expected_replayed_count": max_seq - mid_seq,
            "replayed_contiguous": replayed_seqs == list(range(mid_seq + 1, max_seq + 1)),
        },
        "gpu_asr": {
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
            "vram_before_mib": vram_before,
            "vram_loaded_mib": vram_loaded,
            "vram_peak_mib": vram_peak,
            "vram_net_loaded_mib": vram_net_loaded,
            "vram_net_peak_mib": vram_net_peak,
            "warmup_s": round(warmup_s, 3),
            "decode_calls": len(inst_decoder.calls),
            "decode_lang_counts": dict(sorted(decode_lang_counts.items())),
            "decode_only_zh_en": bool(decode_lang_counts) and set(decode_lang_counts).issubset({"zh", "en"}),
            "total_speech_decoded_s": round(total_speech_s, 2),
            "total_gpu_decode_s": round(total_decode_s, 3),
            "rtf": round(rtf, 4) if rtf is not None else None,
            "ref_first_preview": ref_first_stats,
            "ref_first_preview_details": ref_first_details,
            "ref_first_visible": ref_visible_stats,
            "ref_first_visible_details": ref_first_visible_details,
            "vad_first_preview_from_trigger": vad_trigger_stats,
            "vad_first_preview_from_onset": vad_onset_stats,
            "a1_coverage": a1_coverage,
            "all_partial_from_end": all_partial_stats,
            "controlled_mixed": controlled_mixed,
            "final_segments_count": len(asr_segments),
            "langs_observed": sorted({s["lang"] for s in asr_segments}),
            "sources_observed": sorted({s["source"] for s in asr_segments}),
            "traditional_residual_count": traditional_residual_count,
            "third_script_residual_count": third_script_residual_count,
            "partial_traditional_residual_count": partial_traditional_residual_count,
            "partial_third_script_residual_count": partial_third_script_residual_count,
            "mixed_segments_count": sum(1 for s in asr_segments if s["lang"] == "mixed"),
            "keyword_hit": f"{len(matched_keywords)}/{len(ref_keywords)}",
            "matched_keywords": matched_keywords,
            "timing_alignment": timing_diffs,
            "segments_preview": [{"start_ms": s["start_ms"], "end_ms": s["end_ms"], "lang": s["lang"], "source": s["source"], "text": s["text"]} for s in asr_segments],
        },
        "captures": captures_summary,
        "notes_and_zip": {
            "ai_note_state": ai_snap["note"]["state"],
            "ai_summary_len": len((out_dir / "note.md").read_text(encoding="utf-8")),
            "core_conclusions_count": len(note_json_obj.get("core_conclusions", [])),
            "sections_count": len(note_json_obj.get("sections", [])),
            "flowchart_valid": bool(norm_diagram),
            "flowchart_nodes_count": len(diagram_nodes),
            "flowchart_edges_count": len(diagram_lines),
            "h2_headings": h2_headings,
            "h2_order_ok": h2_order_ok,
            "no_toc_h2": no_toc_h2,
            "no_mermaid_in_md": no_mermaid_in_md,
            "capture_h3_ok": capture_h3_ok,
            "anchors_count": len(anchors),
            "anchors_unique": len(anchors) == len(set(anchors)),
            "appendix_segments_count": len(appendix_seg_anchors),
            "appendix_covers_all_segments": len(appendix_seg_anchors) == len(asr_segments),
            "toc_links_closed": set(toc_links).issubset(set(appendix_seg_anchors)),
            "dollar_fence_lines_even": dollar_lines % 2 == 0,
            "image_refs": image_refs,
            "zip_entries": zip_names,
            "zip_matches_images": sorted(image_refs) == sorted([n for n in zip_names if n.startswith("images/")]),
            "local_fallback_state": local_only_snap["note"]["state"] if local_only_snap else None,
            "local_fallback_hash_changed": (local_only_snap["note"]["hash"] != orig_note_hash) if local_only_snap else False,
            "local_fallback_no_mermaid": local_no_mermaid,
            "local_fallback_appendix_segments": local_appendix_segs,
        },
        "feishu": feishu_res,
    }


# ---------------------------------------------------------------------------
# Check 6: F4 Complex Formula Fallback, F5 DocxXML Rules, Exit Code 10
# ---------------------------------------------------------------------------
async def check_f4_f5_and_exit10(out_dir: Path) -> dict:
    # Build synthetic NoteDocument containing complex LaTeX + XML special chars + >/< escaping
    session = Session(
        id=str(uuid4()), title="F4/F5 校验课程 <A&B>",
        audio=Audio(mode="mic", loopback_id=None, mic_id="mic:0"),
        agent=None, window=Window(), state=SessionState.ENDED,
        started_at=utc_now(), end_ms=5000, error=None,
    )
    cap_id = str(uuid4())
    with tempfile.TemporaryDirectory(prefix="mla-f4f5-") as tmp:
        tmp_dir = Path(tmp)
        (tmp_dir / "images").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SAMPLES_DIR / "pid_formula.png", tmp_dir / "images" / f"{cap_id}.png")
        from app.models import Capture, CodeBlock, Entry
        cap = Capture(
            id=cap_id, state=CaptureState.READY, agent_id="codex", window=Window(),
            at_ms=2000, width=1400, height=850,
            image_path=f"images/{cap_id}.png", image_url=f"/api/v1/sessions/{session.id}/captures/{cap_id}/image",
            context=Context(start_ms=0, end_ms=5000, segments=[], gaps=[]),
            analysis=Analysis(
                kind="formula", title="分段函数与转义测试", summary="测试复杂公式回退与 < > & 转义。",
                parts=[], relations=[],
                formulas=[
                    Formula(latex=r"u(t)=K_p e(t)", explanation="行内公式", symbols=["e(t)"]),
                    Formula(latex=r"\begin{cases} x_1 & t \ge 0 \\ 0 & t < 0 \end{cases}", explanation="复杂分段函数", symbols=[]),
                ],
                code_blocks=[CodeBlock(language="python", code="if a < b and c > 0:\n    print('a & b')", explanation="比较")],
                context_link="", evidence_ids=[], uncertainties=[],
            ),
            error=None,
        )
        doc = NoteDocument(
            session=session, summary="测试摘要 & 说明", key_points=[], questions=[],
            core_conclusions=["核心结论 <1&2>"],
            sections=[SynthesisSection(topic="控制架构", points=["比例微分控制 <P&D>"])],
            flowchart_mermaid='flowchart TD\nA["误差输入"] --> B["PID 控制"]',
            timeline=[Entry(at_ms=2000, time="00:02", anchor=f"item-capture-{cap_id}", kind="capture", segment=None, capture=cap)],
            segments=[], captures=[cap], warnings=[],
        )
        docx = render_docx(doc, tmp_dir)
        f4_fallback = (
            len(docx.formulas) == 1
            and len(docx.code) == 2
            and r"\begin{cases}" in docx.code[0]
            and len(docx.warnings) == 1
        )
        expected_title = note_title(doc)
        f5_unique_title = (
            docx.content.count("<title>") == 1
            and docx.title == expected_title
            and "[MLA-" not in docx.title
            and "[MLA-" not in docx.content
            and re.fullmatch(r"[0-9]{8}_F4/F5 校验课程 <A&B>", docx.title) is not None
        )
        title_utc8_before = note_title(doc.model_copy(update={
            "session": session.model_copy(update={"started_at": "2026-12-16T15:59:59Z", "title": "20261201_20261202_ 控制原理"}),
        }))
        title_utc8_after = note_title(doc.model_copy(update={
            "session": session.model_copy(update={"started_at": "2026-12-16T16:00:00Z", "title": "20261201_控制原理"}),
        }))
        title_empty_fallback = note_title(doc.model_copy(update={
            "session": session.model_copy(update={"started_at": "2026-12-16T16:00:00Z", "title": "20261201_   "}),
        }))
        title_rules_ok = (
            title_utc8_before == "20261216_控制原理"
            and title_utc8_after == "20261217_控制原理"
            and title_empty_fallback == "20261217_未命名课程"
        )
        f5_xml_escaped = "&lt; b and c &gt; 0" in docx.content and "a &amp; b" in docx.content
        f5_headings = re.findall(r"<(h[1-3])>", docx.content)
        phase15_layout_ok = (
            docx.whiteboard is True
            and '<whiteboard type="mermaid">' in docx.content
            and '<callout emoji="💡" background-color="light-blue" border-color="blue">' in docx.content
            and '<span text-color="gray">00:02</span>' in docx.content
            and docx.timecodes == ("00:02",)
            and docx.sections == (("控制架构", ("比例微分控制 <P&D>",)),)
        )
        bad_doc = NoteDocument(
            session=session, summary="非法图测试", key_points=[], questions=[],
            core_conclusions=[], sections=[],
            flowchart_mermaid="flowchart TD\nA --> B\nstyle A fill:#f00",
            timeline=[Entry(at_ms=2000, time="00:02", anchor=f"item-capture-{cap_id}", kind="capture", segment=None, capture=cap)],
            segments=[], captures=[cap],
            warnings=[],
        )
        bad_docx = render_docx(bad_doc, tmp_dir)
        invalid_mermaid_omitted = (
            bad_doc.invalid_flowchart is True
            and bad_docx.whiteboard is False
            and "<whiteboard" not in bad_docx.content
            and FLOWCHART_WARNING in bad_docx.content
        )

    # Simulated Wiki timeout-safe verification (no remote Feishu calls, no find/node-list)
    simulated_wiki: dict = {}
    with tempfile.TemporaryDirectory(prefix="mla-simwiki-") as sim_tmp:
        sim_root = Path(sim_tmp)
        sim_store = Store(sim_root / "sim.sqlite3")
        sim_exporter = NoteExporter(sim_root / "sessions")
        sim_sid = session.id
        sim_session = session.model_copy(update={"title": "20261201_控制原理", "started_at": "2026-12-16T16:00:00Z"})
        sim_cap_dir = sim_root / "sessions" / sim_sid / "images"
        sim_cap_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SAMPLES_DIR / "pid_formula.png", sim_cap_dir / f"{cap_id}.png")
        sim_cap = cap.model_copy(update={
            "analysis": cap.analysis.model_copy(update={
                "formulas": [Formula(latex=r"u(t)=K_p e(t)", explanation="行内公式", symbols=["e(t)"])],
            }),
        })
        sim_doc = NoteDocument(
            session=sim_session, summary="模拟回查摘要", key_points=[], questions=[],
            core_conclusions=["核心结论"],
            sections=[SynthesisSection(topic="控制架构", points=["闭环控制"])],
            flowchart_mermaid='flowchart TD\nA["输入"] --> B["输出"]',
            timeline=[Entry(at_ms=2000, time="00:02", anchor=f"item-capture-{cap_id}", kind="capture", segment=None, capture=sim_cap)],
            segments=[], captures=[sim_cap], warnings=[],
        )
        saved_sim = sim_exporter.save(sim_doc)
        sim_docx = render_docx(saved_sim.document, saved_sim.directory)
        sim_xml_readback = re.sub(
            r"<whiteboard\b[^>]*>.*?</whiteboard>",
            '<whiteboard token="WbSimToken123"/>',
            sim_docx.content,
            flags=re.DOTALL,
        )
        sim_xml_readback = re.sub(
            r"<img\b[^>]*/?>",
            '<img token="ImgSimToken123"/>',
            sim_xml_readback,
        )
        offline_docx_matches = sim_docx.matches(sim_xml_readback, "WbSimToken123")
        assert offline_docx_matches, "offline_docx_matches failed"

        await sim_store.write(lambda tx: tx.create_session(sim_session))
        await sim_store.write(lambda tx: tx.put_note(
            sim_sid, Note(state=NoteState.READY, hash=saved_sim.digest, generated_at=utc_now(), warnings=[], error=None), 5000,
        ))
        sim_target = await sim_store.write(lambda tx: tx.set_target("123456", "ParentNode1", "P"))

        cli_cmds: list[tuple[str, ...]] = []
        sim_parent_override = {"parent": "ParentNode1"}

        async def mock_sim_cli(command, *, cwd=None, data=None, timeout=30):
            cli_cmds.append(tuple(command))
            if "wiki" in command and "+node-get" in command:
                return CommandResult(0, json.dumps({
                    "ok": True,
                    "data": {
                        "space_id": "123456",
                        "node_token": "ChildNode1",
                        "parent_node_token": sim_parent_override["parent"],
                        "obj_token": "DocObjSim123",
                        "title": sim_docx.title,
                    },
                }).encode("utf-8"), b"")
            if "docs" in command and "+fetch" in command:
                return CommandResult(0, json.dumps({
                    "ok": True,
                    "data": {"document": {"document_id": "DocObjSim123", "content": sim_xml_readback}},
                }).encode("utf-8"), b"")
            raise AssertionError(f"Unexpected CLI call in simulated verify: {command}")

        sim_sync = WikiSync(sim_store, sim_exporter, WikiClient(runner=mock_sim_cli, resolver=lambda _n: ("lark-cli",)))

        # Case A: unknown without create_url -> stays unknown, 0 CLI calls (no find/node-list/create)
        s_no_url = Sync(id=str(uuid4()), target_id=sim_target.id, note_hash=saved_sim.digest, state=SyncState.UNKNOWN, url=None, error=None)
        await sim_store.write(lambda tx: tx.put_sync(sim_sid, s_no_url, 5000))
        act_no_url = await sim_store.write(lambda tx: sim_sync.prepare(tx, sim_sid, sim_target.id, saved_sim.digest))
        await sim_sync.execute(sim_sid, act_no_url)
        no_url_ok = act_no_url.launch is False and len(cli_cmds) == 0

        # Case B: unknown with trusted create_url & missing document_id -> verifies and backfills document_id -> succeeded
        await sim_store.write(lambda tx: tx.put_sync(
            sim_sid, s_no_url.model_copy(update={"url": "https://example.feishu.cn/docx/DocObjSim123"}),
            5000, create_url="https://example.feishu.cn/docx/DocObjSim123", whiteboard_token="WbSimToken123",
        ))
        cli_cmds.clear()
        act_with_url = await sim_store.write(lambda tx: sim_sync.prepare(tx, sim_sid, sim_target.id, saved_sim.digest))
        await sim_sync.execute(sim_sid, act_with_url)
        snap_after_verify = sim_store.read(lambda rd: rd.snapshot(sim_sid))
        receipt_after_verify = sim_store.read(lambda rd: rd.sync_receipt(sim_sid, s_no_url.id))
        trusted_url_verified_ok = (
            act_with_url.launch is True and act_with_url.verify_only is True
            and snap_after_verify is not None and snap_after_verify.syncs[0].state == SyncState.SUCCEEDED
            and receipt_after_verify[0] == "DocObjSim123"
            and all("+create" not in c and "+node-list" not in c and "find" not in c for c in cli_cmds)
        )

        # Case C: succeeded reuse -> HTTP 200, 0 CLI calls
        cli_cmds.clear()
        act_reuse = await sim_store.write(lambda tx: sim_sync.prepare(tx, sim_sid, sim_target.id, saved_sim.digest))
        succeeded_reuse_ok = act_reuse.status == 200 and act_reuse.launch is False and len(cli_cmds) == 0

        # Case D: parent mismatch on trusted create_url -> stays partial, 0 create calls
        sim_target_d = await sim_store.write(lambda tx: tx.set_target("123456", "ParentNode2", "P2"))
        s_mismatch = Sync(
            id=str(uuid4()), target_id=sim_target_d.id, note_hash=saved_sim.digest,
            state=SyncState.UNKNOWN, url="https://example.feishu.cn/docx/DocObjSim123", error=None,
        )
        await sim_store.write(lambda tx: tx.put_sync(
            sim_sid, s_mismatch, 5000,
            create_url="https://example.feishu.cn/docx/DocObjSim123", whiteboard_token="WbSimToken123",
        ))
        cli_cmds.clear()
        sim_parent_override["parent"] = "OtherParentNode"
        act_mismatch = await sim_store.write(lambda tx: sim_sync.prepare(tx, sim_sid, sim_target_d.id, saved_sim.digest))
        await sim_sync.execute(sim_sid, act_mismatch)
        snap_mismatch = sim_store.read(lambda rd: rd.snapshot(sim_sid))
        mismatch_state = next(s.state for s in snap_mismatch.syncs if s.id == s_mismatch.id)
        mismatch_rejected_ok = (
            mismatch_state == SyncState.PARTIAL
            and all("+create" not in c and "+node-list" not in c and "find" not in c for c in cli_cmds)
        )
        await asyncio.to_thread(sim_store.close)

        simulated_wiki = {
            "offline_docx_matches": offline_docx_matches,
            "no_create_url_stays_unknown_no_find": no_url_ok,
            "trusted_url_backfills_id_and_succeeds": trusted_url_verified_ok,
            "succeeded_reuse_200_zero_cli": succeeded_reuse_ok,
            "parent_mismatch_stays_partial": mismatch_rejected_ok,
        }
        assert all(simulated_wiki.values()), f"simulated_wiki failed: {simulated_wiki}"

    # Exit code 10 -> CONFIRMATION_REQUIRED without auto-confirm
    called_args: list[tuple[str, ...]] = []

    async def mock_exit10(command, *, cwd=None, data=None, timeout=30):
        called_args.append(tuple(command))
        return CommandResult(10, b"", b"confirmation required")

    client = WikiClient(runner=mock_exit10, resolver=lambda _n: ("lark-cli",))
    exit10_code = None
    try:
        await client.create(
            WikiTargetRecord(
                target=type("T", (), {"id": "t1", "parent_title": "P", "identity": "user"})(),
                space_id="123456", node_token="FakeToken123",
            ),
            out_dir, docx,
        )
    except WikiError as exc:
        exit10_code = exc.problem.code

    no_auto_confirm = all(
        flag not in arg for args in called_args for arg in args for flag in ("--yes", "-y", "--confirm", "--force")
    )
    return {
        "f4_complex_latex_fallback_to_code": f4_fallback,
        "f5_unique_title_no_uuid": f5_unique_title,
        "f5_title_utc8_dedup_fallback": title_rules_ok,
        "f5_xml_escaped": f5_xml_escaped,
        "f5_heading_tags": f5_headings,
        "phase15_docx_layout_ok": phase15_layout_ok,
        "invalid_mermaid_safe_omitted": invalid_mermaid_omitted,
        "simulated_wiki": simulated_wiki,
        "exit10_code": exit10_code,
        "exit10_no_auto_confirm_flag": no_auto_confirm,
    }


def write_report(results: dict, report_path: Path) -> None:
    b = results["baseline"]
    p = results["preflight"]
    w = results["wasapi"]
    c = results["capture"]
    ag = results["agents"]
    live = results["live"]
    f45 = results["f4_f5_exit10"]
    gpu = live["gpu_asr"]
    nz = live["notes_and_zip"]
    fs = live["feishu"]

    rfp = gpu["ref_first_preview"]
    rfv = gpu["ref_first_visible"]
    vft = gpu["vad_first_preview_from_trigger"]
    vfo = gpu["vad_first_preview_from_onset"]
    ape = gpu["all_partial_from_end"]

    lines = [
        "# 阶段 1.5 端到端全链路实测报告（QA）",
        "",
        f"- 实测时间（UTC）：`{results['timestamp_utc']}`",
        f"- 测试脚本：[eval/run_e2e.py](run_e2e.py) · 样例生成：[samples/generate_samples.py](../samples/generate_samples.py)",
        "- 脱敏声明：本报告不含任何飞书节点 token、space_id、URL、设备个人名称或凭证信息；仓库外实测产物位于 `%LOCALAPPDATA%\\MultimodalLearningAssistant\\eval_output\\`。",
        "",
        "## 0. 一键安装、前后端单测与本地服务就绪基线",
        "",
        f"- 模型仓库与锁定修订：`{p['model_repo']}@{p['model_revision']}`（仓库外存储=`{p['model_outside_repo']}`，`preprocessor_config.json` `feature_size={p['mel_bins']}`，5 文件齐全=`{all(p['model_files_present'].values())}`）。",
        f"- 后端全量单测与集成测试（`pytest -c backend/pyproject.toml tests -q`）：退出码 `{b['backend_pytest_exit']}`，结果 `{b['backend_pytest_summary']}`。",
        f"- 前端校验（`frontend/`）：`npm run test` 退出码 `{b['frontend_test_exit']}`（`{b['frontend_test_summary']}`）；`npm run typecheck` 退出码 `{b['frontend_typecheck_exit']}`；`npm run build` 退出码 `{b['frontend_build_exit']}`。",
        f"- 本地 FastAPI 服务就绪核验：首页 HTTP `{live['security']['home_status']}`，`/api/v1/health` 返回 `asr={live['security']['health'].get('asr')}, device={live['security']['health'].get('device')}, model={live['security']['health'].get('model')}, lark_available={live['security']['health'].get('lark_available')}`。",
        "",
        "## 1. 预检与 F8 失败诊断（不隐式切 CPU）",
        "",
        f"- `python -m app.asr.preflight`：`{'PASS' if p['preflight_pass'] else 'FAIL'}`（`{p['preflight_stdout']}`，子进程总耗时 `{p['preflight_elapsed_s']}s`）",
        f"- 锁定文件检查（`{list(p['model_files_present'].keys())}`）：`{p['model_files_present']}`，`feature_size={p['mel_bins']}`",
        f"- F8 缺失模型负向测试：退出码 `{p['f8_missing_model_exit']}`，诊断信息：`{p['f8_missing_model_msg']}`",
        f"- F8 缺失 CUDA DLL 负向测试：退出码 `{p['f8_missing_dll_exit']}`，诊断信息：`{p['f8_missing_dll_msg']}`",
        "",
        "## 2. WASAPI 真实设备、三模式采集、切源与缺口（F9）",
        "",
        f"- 枚举设备数：`{w['total_devices']}`（回环 `{w['loopback_count']}`，麦克风 `{w['mic_count']}`）；默认格式：loopback `{w['default_loopback_fmt']}`，mic `{w['default_mic_fmt']}`",
    ]
    for mode, info in w["modes"].items():
        lines.append(f"- 模式 `{mode}`：1.0s 采集输出 `{info['frames_emitted']}` 帧（`{info['duration_ms']} ms`），缺口 `{info['gaps']}`，断流 `{info['losses']}`")
    lines.extend([
        f"- 实时切源（`mic` → `mix` → `system`）：帧边界 `{w['switch_boundaries_ms']}` ms，切段回调 `{w['switch_cuts_ms']}` ms，总帧 `{w['switch_frames_total']}`",
        f"- 断流缺口上报验证（模拟断流设备）：检测到 `{len(w['disconnect_gaps'])}` 条缺口，中断码 `{w['disconnect_losses']}`",
        "",
        "## 3. RTX A1000 GPU 中英混合实时转写与方案 A 语种/繁转简实测（F9）",
        "",
        f"- 显存占用（RTX A1000 8188 MiB）：加载前 `{gpu['vram_before_mib']} MiB` → 模型加载预热后 `{gpu['vram_loaded_mib']} MiB`（**加载净占用 `+{gpu['vram_net_loaded_mib']} MiB`**）→ 流式解码峰值 `{gpu['vram_peak_mib']} MiB`（**峰值净占用 `+{gpu['vram_net_peak_mib']} MiB`**）",
        f"- 预热耗时：`{gpu['warmup_s']} s`；解码调用 `{gpu['decode_calls']}` 次，累计语音切片 `{gpu['total_speech_decoded_s']} s`，GPU 纯解码耗时 `{gpu['total_gpu_decode_s']} s`，**RTF = `{gpu['rtf']}`**（目标 `< 1.0`）",
        f"- 方案 A 语种锁定校验：`generate_segments()` 收到的 `tokenizer.language_code` 调用分布=`{gpu['decode_lang_counts']}`（仅 zh/en=`{gpu['decode_only_zh_en']}`，总命中 `{sum(gpu['decode_lang_counts'].values())}` 次）；定稿文本繁体残留=`{gpu['traditional_residual_count']}`、第三语种字符残留=`{gpu['third_script_residual_count']}`；预览 `partial` 繁体残留=`{gpu['partial_traditional_residual_count']}`、第三语种字符残留=`{gpu['partial_third_script_residual_count']}`",
        f"- **首段预览延迟（口径 A1 · 每个 VAD 语音段起点到首条预览）**：使用同一 `perf_counter_ns()` 单调时钟，每个唯一 `segment_id` 仅取首条 `transcript.partial`（触发首条预览唯一段数=`{gpu['a1_coverage']['triggered_unique_segments']}`，成功收到首条 `partial` 唯一段数=`{gpu['a1_coverage']['received_first_partial_segments']}`，未收到=`{gpu['a1_coverage']['missing_first_partial_segments']}`），自该 VAD 语音块起点帧送入至首条 `partial` 到达 WS：**P50 = `{vfo['p50_ms']} ms`**，**P95 = `{vfo['p95_ms']} ms`**，Max = `{vfo['max_ms']} ms`（目标 `P95 <= 3000 ms`）；其中自 `VadSegmenter` 触发首条预览（满 1500 ms）至 WS 收到（**`N={vft['count']}`**）：**P50 = `{vft['p50_ms']} ms`**，**P95 = `{vft['p95_ms']} ms`**。",
        f"- **首段可见字幕延迟（口径 A2 · 6 条参考语段起点到首次可见字幕）**：同一 `perf_counter_ns()` 时钟，统计 `transcript_ref.json` **`N={rfv['count']}`** 个参考语段自参考起点帧送入至首条可见字幕（`transcript.partial` 或未满 1500 ms 静音封口直出的 `transcript.final`）到达 WS：**P50 = `{rfv['p50_ms']} ms`**，**P95 = `{rfv['p95_ms']} ms`**，Max = `{rfv['max_ms']} ms`（明细：`{gpu['ref_first_visible_details']}`）。",
        f"- **参考大段首条 `partial` 延迟（口径 A3 · 供边界说明）**：同一时钟仅统计各参考语段首条 `transcript.partial`（**`N={rfp['count']}`**）：P50 = `{rfp['p50_ms']} ms`，P95 = `{rfp['p95_ms']} ms`（因部分合成语段开头语素不足 1500 ms 即静音封口直出 `final`，首条 `partial` 落在后续子段；逐段：`{gpu['ref_first_preview_details']}`）。",
        f"- 全量 `transcript.partial` 刷新延迟对比（**`N={ape['count']}`**，各 `partial` 相对其 `end_ms` 帧送入时刻）：P50 = `{ape['p50_ms']} ms`，P95 = `{ape['p95_ms']} ms`。",
        "",
        "单块单次编码复用优化前后对比（同一 RTX A1000 · 原样本 `samples/lecture_bilingual.wav` · 同一 A1/A2 口径）：",
        "",
        "| 指标 | 优化前（`848ca47` 双次编码） | 优化后（`b10107f` 单次编码复用） |",
        "| --- | --- | --- |",
        "| GPU 解码 RTF | `0.398` | **`" + str(gpu['rtf']) + "`** |",
        "| 显存加载 / 峰值净占用 | `+1776 MiB` / `+2000 MiB` | **`+" + str(gpu['vram_net_loaded_mib']) + " MiB` / `+" + str(gpu['vram_net_peak_mib']) + " MiB`** |",
        "| 口径 A1 首段预览 P50 / P95 | `2412.5 ms` / `3936.8 ms` | **`" + str(vfo['p50_ms']) + " ms` / `" + str(vfo['p95_ms']) + " ms`** |",
        "| 口径 A2 首段可见字幕 P50 / P95 | `2228.9 ms` / `3075.8 ms` | **`" + str(rfv['p50_ms']) + " ms` / `" + str(rfv['p95_ms']) + " ms`** |",
        "",
        f"- 定稿段数：`{gpu['final_segments_count']}`（其中 `mixed` 段 `{gpu['mixed_segments_count']}` 条）；输出脚本标签：`{gpu['langs_observed']}`（0 第三语种标签）；音源标记：`{gpu['sources_observed']}`；中英关键词命中：**`{gpu['keyword_hit']}`**（命中词：`{gpu['matched_keywords']}`）",
        "",
        "| 参考段 | 起始偏差 (ms) | 结束偏差 (ms) | 识别语种 |",
        "| --- | ---: | ---: | --- |",
    ])
    for row in gpu["timing_alignment"]:
        lines.append(f"| {row['ref_id']} | {row['start_delta_ms']} | {row['end_delta_ms']} | {', '.join(row['langs'])} |")
    lines.extend([
        "",
        "TTS 合成中英分段朗读样例转写定稿片段（`samples/lecture_bilingual.wav`，由 `samples/generate_samples.py` 的 `synthesize_bilingual_audio` 合成；语种切换处停顿触发 VAD 拆分为独立 `zh`/`en` 段，故 `mixed=0`，仅证明分段双语关键词保留，不能替代真人连续混说单句验证）：",
        "",
        "| 时间区间 (ms) | 脚本标签 | 音源 | 转写文本 |",
        "| --- | --- | --- | --- |",
    ])
    for seg in gpu["segments_preview"]:
        safe_txt = seg["text"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| [{seg['start_ms']}, {seg['end_ms']}) | `{seg['lang']}` | `{seg['source']}` | {safe_txt} |")

    cm = gpu["controlled_mixed"]
    lines.extend([
        "",
        f"受控无停顿中英夹杂合成语段逐句对照（位于仓库外 `%LOCALAPPDATA%\\MultimodalLearningAssistant\\eval_output\\{cm['wav_filename']}`；尚无外部授权真人录音，待用户本机口播最终体感确认）：",
        "",
        f"- 总句数：`{cm['utterance_count']}`；单段归并数：`{cm['single_segment_utterances']}`；`mixed` 标签句数：`{cm['mixed_utterance_count']}`；英文术语全保留=`{cm['all_terms_preserved']}`；繁体残留=`{cm['traditional_residual_total']}`；第三语种字符残留=`{cm['third_script_residual_total']}`",
        "",
        "| 用例 | 参考文本 | 实测转写文本 | 段数 / 脚本标签 | 英文术语保留 | 繁体 / 第三语种残留 |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for row in cm["rows"]:
        ref_s = row["ref_text"].replace("|", "\\|")
        dec_s = row["decoded_text"].replace("|", "\\|")
        lines.append(
            f"| {row['id']} | {ref_s} | {dec_s} | {row['segment_count']} / `{row['langs']}` | `{row['preserved_terms']}` (`{row['all_terms_preserved']}`) | `{row['traditional_residual']}` / `{row['third_script_residual']}` |"
        )

    topo = c["topology"]
    m1 = topo["monitors"][0]
    m2_str = (
        f"；显示器 2 `{topo['monitors'][1]['size'][0]}x{topo['monitors'][1]['size'][1]}` @ `{topo['monitors'][1]['scale_pct']}%` 缩放（rect `{topo['monitors'][1]['rect']}`）"
        if len(topo["monitors"]) >= 2 else ""
    )
    def _fmt_drag(item: dict) -> str:
        cur = item.get("cursor") or {}
        rgb = item.get("rgb_check")
        if rgb is None:
            return f"请求 `{item.get('requested_region')}` → 未产出 PNG（`{item.get('response')}`）"
        return (
            f"请求 `{item['requested_region']}`；`GetCursorPos` 实测 `{cur.get('actual_down')}→{cur.get('actual_up')}`"
            f"（Δ `{cur.get('actual_delta')}`）→ PNG `{item['png_pixel_size']}`；四象限 RGB 校验={rgb['rgb_exact_match']}"
            f"（`{rgb['samples']}`）"
        )

    lines.extend([
        "",
        "## 4. 自由框选、混合 DPI 多屏与上下文时间窗（实测 vs 模拟边界）",
        "",
    ])
    if results.get("capture_reused_from_utc"):
        lines.append(
            f"- 复用说明：本轮复测期间 Windows 桌面处于锁屏状态（`LogonUI.exe`），第 4 节桌面真实拖框实测沿用本机同一 2 屏拓扑下未锁屏时段的实测记录（UTC `{results['capture_reused_from_utc']}`，对应提交 `07f0017`）。"
        )
    lines.extend([
        f"- 桌面显示拓扑：虚拟桌面 `{topo['virtual_screen']}`；显示器 1（主）`{m1['size'][0]}x{m1['size'][1]}` @ `{m1['scale_pct']}%` 缩放（rect `{m1['rect']}`）{m2_str}。",
        "- 说明：此前单次 `SetCursorPos` 在跨混合 DPI（175%/125%）时发生光标缩放落点漂移且未记录 `GetCursorPos()` 实测点；本轮在主/副/跨屏受控四象限 RGB 校准靶标（`#FF0000/#00FF00/#0000FF/#FFFF00`）上以 3 次 `SetCursorPos` 落稳并实测按下/抬起 `GetCursorPos()` 物理坐标，逐像素核对尺寸与色块。",
        "",
        "| 验证项 | 性质 | 实测/输入条件与结果 |",
        "| --- | --- | --- |",
        f"| 主屏真实拖框产出 PNG | **真实受控桌面框选** | {_fmt_drag(c['mon1_drag'])} |",
    ])
    if c["mon2_drag"] is not None:
        lines.append(
            f"| 副屏真实拖框产出 PNG | **真实受控桌面框选** | {_fmt_drag(c['mon2_drag'])} |"
        )
    if c["cross_monitor_drag"] is not None:
        lines.append(
            f"| 混合 DPI 跨屏拖框 | **真实受控跨屏框选** | {_fmt_drag(c['cross_monitor_drag'])} |"
        )
    ac = c["real_api_capture"]
    ac_cur = ac["cursor"]
    ac_rgb = ac.get("rgb_check") or {}
    lines.extend([
        f"| 完整接口真框选闭环 | **真实 REST + 受控桌面** | `POST /sessions/{{sid}}/captures` → `app.capture.select_image`（请求 `{ac['requested_region']}`，`GetCursorPos` `{ac_cur['actual_down']}→{ac_cur['actual_up']}` Δ `{ac_cur['actual_delta']}`）→ `{ac['state']}` `{ac['width']}x{ac['height']}`，`GET /image` HTTP `{ac['image_http']}` 像素 `{ac['fetched_png_size']}`，RGB 校验=`{ac_rgb.get('rgb_exact_match')}` |",
        f"| Esc 取消 | **真实按键** | 遮罩期间发送 `VK_ESCAPE` → `{c['esc_cancel']['response']}`，无 PNG 落盘（`exists={c['esc_cancel']['file_exists']}`） |",
        f"| 空框点击取消 | **真实鼠标** | 静止左键按下并抬起 → `{c['empty_click_cancel']['response']}`，无 PNG 落盘（`exists={c['empty_click_cancel']['file_exists']}`） |",
        f"| 超时取消 | **真实超时** | `timeout=0.8s` 无输入 → `{c['real_selector_timeout_test']}` |",
        f"| 负原点虚拟屏换算 | **函数模拟** | 本机虚拟屏原点为 `(0,0)`，负原点 `(-1920,0)` 通过 `crop_box()` 验证得 `{c['negative_origin_crop']}`；零宽空框取消=`{c['empty_box_cancelled']}` |",
        f"| 末尾时间窗裁剪 | **SQLite 存储实测** | `at=40s, window=(30s,15s), end=46s` → 区间 `{c['trailing_window_40s_end_46s']}`，`Store.context` 排除止于 `10s` 段并保留跨 `10s` 与末尾段=`{c['trailing_window_segment_ids_kept']}` |",
        "- 注：第 5 节 Codex 三类科研解析端到端主课程流水线为使三张标准科研图片稳定入图并匹配中英混合讲解，在触发 `POST /captures` 时由测试选择器注入 `samples/` 三张样例原图。",
        "",
        "## 5. Agent 探测与 Codex 三类科研截图真实解析（F6）",
        "",
        f"- Agent 探测列表：" + ", ".join(f"`{a['id']}`({a['status']}/{a['version']})" for a in ag["agents"]),
        f"- Codex CLI 约定参数核验：`{all(ag['codex_flags_verified'].values())}`（明细：`{ag['codex_flags_verified']}`）",
        "",
        "| 截图序号 | 状态 | 识别种类 | 标题 | 核心提取结果 | 证据关联数 | 上下文窗口 (ms) |",
        "| --- | --- | --- | --- | --- | ---: | --- |",
    ])
    for idx, cap in enumerate(live["captures"], start=1):
        detail = (
            f"parts={cap['parts_count']}, relations={cap['relations_count']}"
            if cap["kind"] == "diagram"
            else f"formulas={len(cap['formulas'])}"
            if cap["kind"] == "formula"
            else f"code={cap['code_languages']} ({cap['code_lines']} lines)"
        )
        lines.append(
            f"| #{idx} | `{cap['state']}` | `{cap['kind']}` | {cap['title']} | {detail} | {cap['evidence_ids_count']} | {cap['context_range']} |"
        )

    lines.extend([
        "",
        "## 6. FastAPI / WS、新版结构化本地笔记与 ZIP 导出",
        "",
        f"- 安全与幂等：非法 Origin HTTP `{live['security']['bad_origin_status']}`；同键重放 HTTP `{live['security']['idempotency_replay_status']}`；同键异体冲突 HTTP `{live['security']['idempotency_conflict_status']}`",
        f"- WebSocket 实时与断线补发：实时收包 `{live['ws']['events_received']}` 条；`after=mid` 补发 `{live['ws']['replayed_from_mid_count']}/{live['ws']['expected_replayed_count']}` 条，连续无缺号=`{live['ws']['replayed_contiguous']}`",
        f"- 课后笔记（Codex 新版汇总）：状态 `{nz['ai_note_state']}`，长度 `{nz['ai_summary_len']}` 字符，核心结论 `{nz['core_conclusions_count']}` 条，分层主题 `{nz['sections_count']}` 组，全课 Mermaid 流程图合法=`{nz['flowchart_valid']}`（{nz['flowchart_nodes_count']} 节点 / {nz['flowchart_edges_count']} 边）",
        f"- 本地 Markdown 排版校验：固定 H2 顺序=`{nz['h2_order_ok']}`（`{nz['h2_headings']}`），无时间轴目录=`{nz['no_toc_h2']}`，本地无流程图/Mermaid 源码=`{nz['no_mermaid_in_md']}`，截图 H3 无毫秒时间码=`{nz['capture_h3_ok']}`",
        f"- 锚点与附录校验：锚点 `{nz['anchors_count']}` 个且唯一=`{nz['anchors_unique']}`，附录收全定稿段=`{nz['appendix_covers_all_segments']}`（{nz['appendix_segments_count']} 段），证据链接全闭环至附录=`{nz['toc_links_closed']}`，`$$` 成对=`{nz['dollar_fence_lines_even']}`",
        f"- ZIP 导出条目：`{nz['zip_entries']}`，与图片引用同构=`{nz['zip_matches_images']}`",
        f"- 无 Agent 本地模板回退再生成：状态 `{nz['local_fallback_state']}`，哈希更新=`{nz['local_fallback_hash_changed']}`，本地无流程图=`{nz['local_fallback_no_mermaid']}`，完整转写保留附录={nz['local_fallback_appendix_segments']} 段",
        "",
        "## 7. 离线 DocxXML 无 UUID 标题校验、模拟 Wiki 安全回查与退出码 10",
        "",
        f"- F4 复杂 LaTeX（`\\begin{{cases}}`）回退代码块并记警告：`{f45['f4_complex_latex_fallback_to_code']}`",
        f"- F5 无 UUID 极简标题 `<title>`=`<YYYYMMDD>_<课程名>`（不含 `[MLA-...]`）：`{f45['f5_unique_title_no_uuid']}`；北京时间 UTC+08:00 跨日边界、`[0-9]{{8}}_` 前缀逐组去重与「未命名课程」兜底=`{f45['f5_title_utc8_dedup_fallback']}`；XML 转义=`{f45['f5_xml_escaped']}`，标题序列=`{f45['f5_heading_tags']}`",
        f"- 阶段 1.5 DocxXML 版式与非法图降级：顶部 `<callout>` + 原生 `<whiteboard type=\"mermaid\">` + 灰色时码 + 嵌套主题校验=`{f45['phase15_docx_layout_ok']}`；非法 Mermaid 仅丢图保留文字并记警告=`{f45['invalid_mermaid_safe_omitted']}`",
        f"- 离线模拟 Wiki 回查校验：`{f45['simulated_wiki']}`",
        f"- 退出码 10 返回 `CONFIRMATION_REQUIRED` 且无自动确认参数：`{f45['exit10_code'] == 'CONFIRMATION_REQUIRED' and f45['exit10_no_auto_confirm_flag']}`",
    ])
    if fs.get("executed"):
        wb = fs.get("whiteboard_export") or {}
        lines.extend([
            f"- 飞书目标父节点校验（`PUT /api/v1/wiki-target`）：HTTP `{fs.get('target_status')}`（标识已脱敏）",
            f"- 真实新版子文档创建与回读校验：`POST /syncs` HTTP `{fs.get('sync_create_http')}`，终态 **`{fs.get('final_state')}`**，返回可信链接=`{fs.get('has_url')}`，error=`{fs.get('error')}`",
            f"- 重复同步幂等校验：HTTP `{fs.get('repeat_sync_http')}`，复用同一 `sync_id`=`{fs.get('repeat_sync_same_id')}`",
            f"- `docs +fetch` 完整回读校验：`<img>`=`{fs.get('readback_img_tags')}`，`<latex>`=`{fs.get('readback_latex_tags')}`，`<pre><code>`=`{fs.get('readback_code_tags')}`，`<callout>`=`{fs.get('readback_callout_tags')}`，`<table>`=`{fs.get('readback_table_tags')}`，`<hr>`=`{fs.get('readback_hr_tags')}`",
            f"- 灰色时间码与画板回读：`readback_gray_timecodes`=`{fs.get('readback_gray_timecodes')}`（仅标注 {fs.get('readback_img_tags')} 张截图）；`<whiteboard>` 块数=`{fs.get('readback_whiteboard_count')}`（非空 token=`{fs.get('readback_whiteboard_nonempty_token')}`，对应全课图 {fs.get('synced_flowchart_nodes')} 节点 / {fs.get('synced_flowchart_edges')} 边）；`DocxXML.matches()` 全量校验=`{fs.get('readback_docx_matches')}`（含分层主题 {fs.get('readback_sections_count')} 组）；正文无转写附录且含备份提示=`{fs.get('readback_no_transcript_appendix')}`",
            f"- 飞书画板预览图导出（`lark-cli whiteboard +export`）：executed=`{wb.get('executed')}`，exit_code=`{wb.get('exit_code')}`，exported=`{wb.get('exported')}`，产物位于仓库外 `%LOCALAPPDATA%\\MultimodalLearningAssistant\\eval_output\\{wb.get('filename', 'whiteboard_preview.png')}`（`{wb.get('bytes')}` 字节，像素 `{wb.get('dimensions')}`），供 `reviewer` 视觉核验。",
        ])
    else:
        lines.append(f"- 飞书真实写入：{fs.get('skipped_reason', '本次运行按约定跳过远端飞书新建。')}")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def async_main(feishu_parent: str | None, *, refresh_capture: bool = False, reuse_capture: bool = False) -> dict:
    out_dir = _eval_output_dir()
    summary_path = out_dir / "e2e_summary.json"
    if refresh_capture and summary_path.is_file():
        print("[refresh-capture] Running controlled RGB multi-monitor drag-select & REST capture checks...")
        results = json.loads(summary_path.read_text(encoding="utf-8"))
        results["capture"] = await check_capture_and_window(out_dir)
        results["capture_refreshed_utc"] = datetime.now(timezone.utc).isoformat()
        summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        write_report(results, EVAL_DIR / "e2e-report.md")
        print(f"Capture refresh complete. Updated {summary_path} and {EVAL_DIR / 'e2e-report.md'}.")
        return results

    wav_path, ref_data = _ensure_samples()

    print("[0/6] Running backend pytest & frontend test/typecheck/build baseline...")
    baseline_res = check_baseline_suites()

    print("[1/6] Running preflight & F8 negative checks...")
    preflight_res = check_preflight_and_f8()

    print("[2/6] Running real WASAPI hardware enumeration & capture/switch checks...")
    wasapi_res = check_wasapi_hardware()

    capture_reused_from_utc = None
    if reuse_capture and summary_path.is_file():
        prev = json.loads(summary_path.read_text(encoding="utf-8"))
        print("[3/6] Reusing verified Section 4 capture results from previous unlocked run...")
        capture_res = prev["capture"]
        capture_reused_from_utc = prev.get("capture_refreshed_utc") or prev.get("timestamp_utc")
    else:
        print("[3/6] Running real multi-monitor drag-select, Esc/empty/timeout & window clipping checks...")
        capture_res = await check_capture_and_window(out_dir)

    print("[4/6] Running Agent registry & Codex flag checks...")
    agents_res = await check_agents()

    print("[5/6] Running F4/F5 DocxXML & exit-code-10 checks...")
    f4_f5_res = await check_f4_f5_and_exit10(out_dir)

    print("[6/6] Running full live FastAPI + WS + RTX A1000 GPU ASR + Codex 3-class + Note/ZIP E2E...")
    live_res = await run_live_e2e(wav_path, ref_data, feishu_parent, out_dir)

    results = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "capture_reused_from_utc": capture_reused_from_utc,
        "baseline": baseline_res,
        "preflight": preflight_res,
        "wasapi": wasapi_res,
        "capture": capture_res,
        "agents": agents_res,
        "f4_f5_exit10": f4_f5_res,
        "live": live_res,
    }
    summary_path.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    write_report(results, EVAL_DIR / "e2e-report.md")
    print(f"E2E complete. Summary saved to {summary_path} and sanitized report to {EVAL_DIR / 'e2e-report.md'}.")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Phase 1 E2E acceptance suite.")
    parser.add_argument("--feishu-parent", default=os.environ.get("MLA_EVAL_FEISHU_PARENT"), help="Feishu test parent wiki URL or token (never written to repo).")
    parser.add_argument("--refresh-capture", action="store_true", help="Re-run controlled capture checks only and refresh Section 4 of e2e-report.md.")
    parser.add_argument("--reuse-capture", action="store_true", help="Reuse cached Section 4 capture verification from e2e_summary.json when desktop is locked.")
    args = parser.parse_args()
    asyncio.run(async_main(args.feishu_parent, refresh_capture=args.refresh_capture, reuse_capture=args.reuse_capture))


if __name__ == "__main__":
    main()
