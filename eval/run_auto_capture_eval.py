"""Phase 1.6 Auto-Capture acceptance evaluation for Multimodal Learning Assistant.

Covers:
1. Controlled offline dual-signal algorithm verification (stability, animation debounce,
   waste frame filtering, full-lesson deduplication, zh/en speech triggers, 10s fusion,
   20s/10s cooldown, 60-candidate cap).
2. Full isolated FastAPI/WS/SQLite lifecycle (legacy migration, global auto-capture API,
   topology-change auto-pause, candidate creation & in-place upgrade, accept/skip/dismiss,
   non-blocking stop, strict export isolation for Markdown/ZIP/note.json/DocxXML).
3. Real Windows Per-Monitor V2 desktop region selection (--region) on 4-quadrant RGB targets
   plus sample_desktop pixel verification and Esc/empty cancellation.
4. Isolated temp-LOCALAPPDATA GPU preflight and live 127.0.0.1:8765 Uvicorn smoke test,
   leaving user's real state.sqlite3, sessions/, MLA.exe, and eval/e2e-report.md untouched.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from time import monotonic, perf_counter, perf_counter_ns, sleep
from uuid import uuid4
from zipfile import ZipFile

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
SAMPLES_DIR = REPO_ROOT / "samples"
EVAL_DIR = REPO_ROOT / "eval"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx
import numpy as np
from PIL import Image
import websockets

from app.audio import AudioCapture, LessonClock, WasapiDevices
from app.capture.monitor import (
    CANDIDATE_LIMIT, FUSION_S, SAMPLE_INTERVAL_S, SPEECH_COOLDOWN_S, STABLE_S,
    VISUAL_COOLDOWN_S, CandidateEngine, DesktopSample, TopologyChanged,
    frame_features, sample_desktop,
)
from app.capture.selector import desktop_topology
from app.config import HOST, MODEL_REVISION, ORIGIN, PORT, Settings
from app.exporter import NoteExporter, build_document
from app.exporter.docxxml import render_docx
from app.exporter.notes import screenshot_time_label
from app.main import create_app
from app.models import (
    Agent, Analysis, Audio, CaptureState, Choice, Device, Entry, Monitor, NoteDocument, Region, Segment,
    Synthesis, Window,
)
from app.storage import Store, capture_file


# ---------------------------------------------------------------------------
# Isolation & Real-Data Fingerprint Helpers
# ---------------------------------------------------------------------------
def _real_user_fingerprint() -> dict:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    mla_dir = local / "MultimodalLearningAssistant"
    db_path = mla_dir / "state.sqlite3"
    sessions_dir = mla_dir / "sessions"
    exe_override = os.environ.get("MLA_CHECK_EXE", "").strip()
    exe_path = (
        Path(exe_override).expanduser()
        if exe_override
        else local / "Programs" / "MultimodalLearningAssistant" / "MLA.exe"
    )

    def file_digest(path: Path) -> dict | None:
        if not path.is_file():
            return None
        stat = path.stat()
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                h.update(chunk)
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": h.hexdigest()}

    sessions_files = []
    if sessions_dir.is_dir():
        for p in sorted(sessions_dir.rglob("*")):
            if p.is_file():
                st = p.stat()
                sessions_files.append((str(p.relative_to(sessions_dir)), st.st_size, st.st_mtime_ns))

    return {
        "db": file_digest(db_path),
        "sessions_count": len(sessions_files),
        "sessions_manifest_sha256": hashlib.sha256(json.dumps(sessions_files).encode()).hexdigest(),
        "mla_exe": file_digest(exe_path),
        "e2e_report": file_digest(EVAL_DIR / "e2e-report.md"),
    }


def _resolved_model_dir() -> Path:
    cfg = Settings.from_env()
    if not (cfg.model_path / "model.bin").is_file():
        raise RuntimeError(f"未找到锁定模型目录：{cfg.model_path}")
    return cfg.model_path


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((HOST, port))
            return True
        except OSError:
            return False


# ---------------------------------------------------------------------------
# Controlled Image Builders
# ---------------------------------------------------------------------------
def _load_sample_rgb(name: str) -> Image.Image:
    with Image.open(SAMPLES_DIR / name) as im:
        return im.convert("RGB")


def _synthetic_slide(seed: int, size: tuple[int, int] = (320, 240)) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = np.zeros((size[1], size[0], 3), dtype=np.uint8)
    arr[:, :] = rng.integers(20, 230, (1, 1, 3), dtype=np.uint8)
    # Draw distinct 8x8 block pattern so both MAD and dHash differ reliably
    bh, bw = size[1] // 8, size[0] // 8
    blocks = rng.integers(0, 256, (8, 8, 3), dtype=np.uint8)
    for r in range(8):
        for c in range(8):
            arr[r * bh:(r + 1) * bh, c * bw:(c + 1) * bw] = blocks[r, c]
    return Image.fromarray(arr, mode="RGB")


def _waste_frame(level: int = 16, size: tuple[int, int] = (320, 240)) -> Image.Image:
    return Image.new("RGB", size, (level, level, level))


# ---------------------------------------------------------------------------
# Check 1: Offline Controlled Dual-Signal CandidateEngine Sequence
# ---------------------------------------------------------------------------
def check_candidate_engine_offline() -> dict:
    motor = _load_sample_rgb("motor_structure.png")
    pid = _load_sample_rgb("pid_formula.png")
    code = _load_sample_rgb("control_code.png")
    waste_dark = _waste_frame(0)
    waste_gray = _waste_frame(128)
    extra_a = _synthetic_slide(1001)
    extra_b = _synthetic_slide(1002)

    engine = CandidateEngine()
    assert SAMPLE_INTERVAL_S == 1.5
    assert STABLE_S == 1.5
    assert FUSION_S == 10
    assert VISUAL_COOLDOWN_S == 20
    assert SPEECH_COOLDOWN_S == 10
    assert CANDIDATE_LIMIT == 60

    # 1. First valid frame becomes baseline without firing
    assert engine.sample(motor, 0.0) is None
    assert engine.sample(motor, 1.5) is None
    assert engine.count == 0

    # 2. Animation debounce & waste frame filtering before stability
    assert engine.sample(pid, 3.0) is None          # page changes to pid
    assert engine.sample(code, 4.5) is None         # animation / rapid page change resets still_since
    assert engine.sample(waste_dark, 6.0) is None   # waste frame std < 5 discarded
    assert engine.sample(waste_gray, 7.5) is None
    assert engine.sample(pid, 9.0) is None          # starts new stability wait on pid
    p1 = engine.sample(pid, 10.5)                   # 10.5 - 9.0 == 1.5s stationary -> visual proposal
    assert p1 is not None and p1.trigger == "visual" and p1.existing_id is None
    cid1 = str(uuid4())
    engine.commit(p1, cid1)
    assert engine.count == 1

    # 3. 10s fusion: visual -> speech upgrades same candidate in place (no count/history increase)
    assert engine.speech("这里注意看，记住这个公式推导", 14.0) is not None
    # Note: test exact upgrade return value with fresh state via direct call
    # Wait: engine.speech at 14.0 returned the upgrade proposal above! Let's re-verify explicitly:
    engine_f1 = CandidateEngine()
    engine_f1.sample(motor, 0.0)
    engine_f1.sample(pid, 3.0)
    vp = engine_f1.sample(pid, 4.5)
    assert vp is not None and vp.trigger == "visual"
    vcid = str(uuid4())
    engine_f1.commit(vp, vcid)
    up_vs = engine_f1.speech("注意看这张图", 14.5)  # signal_at=4.5, 14.5-4.5 == 10.0 <= FUSION_S
    assert up_vs is not None and up_vs.trigger == "both" and up_vs.existing_id == vcid
    assert "注意看" in up_vs.reason
    engine_f1.commit(up_vs, vcid)
    assert engine_f1.count == 1 and len(engine_f1.history) == 1

    # 4. Speech -> visual fusion within 10s
    engine_f2 = CandidateEngine()
    engine_f2.sample(motor, 0.0)
    assert engine_f2.speech("unmatched filler text", 0.5) is None
    assert engine_f2.speech("Please REMEMBER this formula", 1.0) is None
    sp = engine_f2.sample(motor, 2.0)  # baseline is stationary, speech triggers on next stable sample
    assert sp is not None and sp.trigger == "speech" and "REMEMBER" in sp.reason
    scid = str(uuid4())
    engine_f2.commit(sp, scid)
    assert engine_f2.sample(pid, 3.5) is None
    up_sv = engine_f2.sample(pid, 5.0)
    assert up_sv is not None and up_sv.trigger == "both" and up_sv.existing_id == scid
    engine_f2.commit(up_sv, scid)
    assert engine_f2.count == 1 and len(engine_f2.history) == 1

    # 5. Speech 10s expiry without stable frame & >10s non-fusion
    engine_exp = CandidateEngine()
    engine_exp.sample(motor, 0.0)
    assert engine_exp.speech("重点", 1.0) is None
    assert engine_exp.sample(motor, 11.5) is None  # 11.5 - 1.0 = 10.5 > 10s -> expired

    # 6. All zh/en speech trigger keywords coverage
    keywords = [
        "重点", "注意看", "记住", "这个公式", "这张图",
        "key point", "pay attention", "remember", "this formula", "this diagram",
    ]
    kw_hits = {}
    for idx, kw in enumerate(keywords):
        eng_kw = CandidateEngine()
        eng_kw.sample(motor, 0.0)
        assert eng_kw.speech(f"prefix {kw} suffix", 0.5) is None
        prop = eng_kw.sample(motor, 1.5)
        kw_hits[kw] = prop is not None and prop.trigger == "speech"
        assert kw_hits[kw], f"Speech keyword failed: {kw}"

    # 7. Deduplication against full-lesson history (manual + auto + dismissed auto)
    engine.close_candidate(cid1)  # simulate user dismissed cid1; its features stay in engine.history
    engine.remember(frame_features(motor))  # simulate manual capture of motor
    assert engine.sample(motor, 35.0) is None
    assert engine.sample(motor, 36.5) is None  # dedup against motor
    assert engine.sample(pid, 38.0) is None
    assert engine.sample(pid, 39.5) is None    # dedup against dismissed pid!

    # 8. Cooldown: pure visual 20s, speech 10s
    assert engine.sample(code, 41.0) is None
    p2 = engine.sample(code, 42.5)  # 42.5 - 10.5 = 32s >= 20s -> allowed
    assert p2 is not None and p2.trigger == "visual"
    cid2 = str(uuid4())
    engine.commit(p2, cid2)

    assert engine.sample(extra_a, 50.0) is None
    assert engine.sample(extra_a, 51.5) is None  # 51.5 - 42.5 = 9.0 < 10s & < 20s -> blocked
    assert engine.sample(extra_a, 57.0) is None
    assert engine.sample(extra_a, 58.5) is None  # 58.5 - 42.5 = 16.0 < 20s -> pure visual blocked!
    assert engine.speech("key point here", 59.0) is None
    p3 = engine.sample(extra_a, 60.0)           # 60.0 - 42.5 = 17.5 >= 10s -> speech shortens cooldown!
    assert p3 is not None and p3.trigger == "both"
    cid3 = str(uuid4())
    engine.commit(p3, cid3)

    # 9. reset_signals preserves count, history, last_created
    saved_count = engine.count
    saved_hist = len(engine.history)
    engine.reset_signals()
    assert engine.count == saved_count and len(engine.history) == saved_hist
    assert engine.baseline is None and engine.last_candidate is None

    # 10. 60-candidate limit (no refund on close_candidate; in-place upgrade still works)
    engine_cap = CandidateEngine()
    engine_cap.sample(motor, 0.0)
    last_cid = None
    last_t = 0.0
    for i in range(CANDIDATE_LIMIT):
        slide = _synthetic_slide(2000 + i)
        t = 25.0 * (i + 1)
        assert engine_cap.sample(slide, t) is None
        prop = engine_cap.sample(slide, t + 1.5)
        assert prop is not None, f"Failed at index {i}"
        last_cid = str(uuid4())
        engine_cap.commit(prop, last_cid)
        last_t = t + 1.5
    assert engine_cap.count == 60
    # In-place upgrade of 60th candidate within 10s still succeeds without increasing count
    up60 = engine_cap.speech("this diagram", last_t + 2.0)
    assert up60 is not None and up60.existing_id == last_cid and up60.trigger == "both"
    engine_cap.commit(up60, last_cid)
    assert engine_cap.count == 60
    # Close candidate does not refund quota
    engine_cap.close_candidate(last_cid)
    engine_cap.reset_signals()
    assert engine_cap.sample(extra_b, last_t + 40.0) is None
    assert engine_cap.speech("重点", last_t + 41.0) is None
    assert engine_cap.sample(extra_b, last_t + 41.5) is None
    assert engine_cap.count == 60

    return {
        "baseline_suppressed": True,
        "animation_and_waste_filtered": True,
        "history_dedup_manual_and_dismissed": True,
        "speech_keywords_matched": f"{sum(kw_hits.values())}/{len(kw_hits)}",
        "speech_expiry_gt_10s": True,
        "fusion_visual_then_speech_in_place": True,
        "fusion_speech_then_visual_in_place": True,
        "cooldown_visual_20s_and_speech_10s": True,
        "reset_preserves_count_and_history": True,
        "cap_60_enforced_no_refund_upgrade_allowed": True,
    }


# ---------------------------------------------------------------------------
# Check 2: Full FastAPI + WS + SQLite Migration + Topology Pause + Export Isolation
# ---------------------------------------------------------------------------
class _FastDecoder:
    def __init__(self, _settings):
        pass

    def warmup(self):
        return 0.01


class _FakeDevices:
    def list(self):
        return [Device(
            id="loopback:0", kind="loopback", label="Eval Loopback", default=True,
            sample_rate=48000, channels=2,
        )]


class _FakeAudio:
    def __init__(self, _devices, _selection, _on_frame, _on_gap, _on_loss, on_cut):
        self.clock = LessonClock(perf_counter_ns() - 1_000_000_000)
        self.on_cut = on_cut

    def switch(self, _selection):
        return self.clock.at()

    def close(self, end_ms=None):
        return end_ms


class _FakeWorker:
    def __init__(self, _decoder, on_final, _on_partial, _on_error):
        self.on_final = on_final
        self.finalized_ms = 120_000

    def status(self):
        return self.finalized_ms, 0

    def feed(self, _frame):
        pass

    def cut(self, _at_ms):
        pass

    def close(self, _end_ms, _timeout):
        return True


class _CountingAgents:
    def __init__(self):
        self.screenshot_calls: list[str] = []
        self.synthesis_calls = 0

    async def probe(self, refresh=False):
        return [Agent(
            id="codex", label="Codex", status="ready", version="0.1.0",
            capabilities=["image", "json", "synthesis"], reason=None,
        )]

    async def eligible(self, choice, synthesis=False):
        return choice.id == "codex"

    async def invoke(self, _choice, request):
        if request.task == "synthesis":
            self.synthesis_calls += 1
            return Synthesis(
                summary="覆盖电机结构与 PID 控制的自动候选采纳验收课程。",
                key_points=[], questions=[],
                core_conclusions=["已采纳截图参与汇总，未采纳候选严格排除"],
                sections=[{"topic": "电机与 PID", "points": ["定子与转子结构解析"]}],
                flowchart_mermaid='flowchart LR\nA["自动候选"] --> B["人工采纳"]\nB --> C["进入笔记"]',
            )
        self.screenshot_calls.append(request.image_path or "")
        return Analysis(
            kind="diagram", title="电机定子结构", summary="定子绕组产生旋转磁场。",
            parts=[{"name": "定子", "location": "外圈", "function": "产生旋转磁场"}],
            relations=[], formulas=[], code_blocks=[],
            context_link="讲解提到注意看定子与转子结构。",
            evidence_ids=[seg.id for seg in request.context.segments],
            uncertainties=[],
        )


def _headers(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": key or str(uuid4()), "Origin": ORIGIN}


def _seed_legacy_sqlite(db_path: Path, legacy_sid: str, legacy_cid: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, state TEXT NOT NULL, started_at TEXT NOT NULL,
                seq INTEGER NOT NULL DEFAULT 0, elapsed_ms INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL
            );
            CREATE TABLE segments (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, start_ms INTEGER NOT NULL,
                end_ms INTEGER NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE gaps (
                id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, start_ms INTEGER NOT NULL,
                end_ms INTEGER NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE captures (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, at_ms INTEGER,
                state TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE notes (session_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE wiki_target (
                id TEXT PRIMARY KEY, space_id TEXT NOT NULL, node_token TEXT NOT NULL,
                current INTEGER NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE syncs (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, target_id TEXT NOT NULL,
                note_hash TEXT NOT NULL, state TEXT NOT NULL, document_id TEXT,
                create_url TEXT, create_warnings INTEGER NOT NULL DEFAULT 0,
                whiteboard_token TEXT, payload TEXT NOT NULL
            );
            CREATE TABLE events (
                session_id TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE idempotency (
                key TEXT PRIMARY KEY, method TEXT NOT NULL, path TEXT NOT NULL,
                request_hash TEXT NOT NULL, created_at REAL NOT NULL, status INTEGER NOT NULL,
                response TEXT NOT NULL
            );
            """
        )
        sess_payload = {
            "id": legacy_sid, "title": "旧库兼容课程",
            "audio": {"mode": "system", "loopback_id": "loopback:0", "mic_id": None},
            "agent": None, "window": {"before_ms": 30000, "after_ms": 15000},
            "state": "ended", "started_at": "2026-12-10T01:00:00Z", "end_ms": 5000, "error": None,
        }
        cap_payload = {
            "id": legacy_cid, "state": "skipped", "agent_id": None,
            "window": {"before_ms": 30000, "after_ms": 15000},
            "at_ms": 2000, "width": 100, "height": 80,
            "image_path": f"images/{legacy_cid}.png",
            "image_url": f"/api/v1/sessions/{legacy_sid}/captures/{legacy_cid}/image",
            "context": None, "analysis": None, "error": None,
        }
        note_payload = {"state": "idle", "hash": None, "generated_at": None, "warnings": [], "error": None}
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'ended', '2026-12-10T01:00:00Z', 0, 5000, ?)",
            (legacy_sid, json.dumps(sess_payload)),
        )
        conn.execute(
            "INSERT INTO captures VALUES (?, ?, 2000, 'skipped', ?)",
            (legacy_cid, legacy_sid, json.dumps(cap_payload)),
        )
        conn.execute("INSERT INTO notes VALUES (?, ?)", (legacy_sid, json.dumps(note_payload)))
        conn.commit()


async def check_runtime_ws_and_isolation(model_dir: Path) -> dict:
    motor = _load_sample_rgb("motor_structure.png")
    pid = _load_sample_rgb("pid_formula.png")
    code = _load_sample_rgb("control_code.png")
    slide4 = _synthetic_slide(3001)
    slide5 = _synthetic_slide(3002)

    with tempfile.TemporaryDirectory(prefix="mla-eval-rt-") as tmp:
        data_dir = Path(tmp) / "MultimodalLearningAssistant"
        legacy_sid = str(uuid4())
        legacy_cid = str(uuid4())
        _seed_legacy_sqlite(data_dir / "state.sqlite3", legacy_sid, legacy_cid)

        base = Settings.from_env()
        settings = Settings(data_dir, model_dir, base.cuda_dll_dirs, base.frontend_dist)

        fake_monitor = Monitor(
            name=r"\\.\DISPLAY1", left=0, top=0, width=1920, height=1080,
            dpi_x=96, dpi_y=96, primary=True,
        )
        fake_region = Region(left=100, top=100, width=640, height=480, monitors=[fake_monitor])

        select_outcomes: deque[Region | None] = deque([None, fake_region, fake_region, fake_region])
        topology_broken = {"flag": False}
        bg_pause = {"flag": False}
        bg_resume = threading.Event()
        bg_resume.set()
        sample_queue: deque[Image.Image] = deque([slide4, motor, motor])  # baseline slide4, then motor x2 -> visual candidate
        sample_fallback = motor

        async def fake_region_selector():
            return select_outcomes.popleft() if select_outcomes else fake_region

        def fake_region_validator(_region: Region):
            if topology_broken["flag"]:
                raise TopologyChanged("模拟桌面拓扑变化")

        def fake_desktop_sampler(_region: Region) -> DesktopSample:
            if bg_pause["flag"]:
                bg_resume.wait(timeout=10.0)
            if topology_broken["flag"]:
                raise TopologyChanged("模拟桌面拓扑变化")
            img = sample_queue.popleft() if sample_queue else sample_fallback
            return DesktopSample(img, frame_features(img), perf_counter_ns())

        agents = _CountingAgents()
        app = create_app(
            settings,
            decoder_factory=_FastDecoder,
            devices=_FakeDevices(),
            audio_factory=_FakeAudio,
            worker_factory=_FakeWorker,
            agents=agents,
            region_selector=fake_region_selector,
            desktop_sampler=fake_desktop_sampler,
            region_validator=fake_region_validator,
        )

        import uvicorn
        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        ws_base = f"ws://127.0.0.1:{port}"
        srv = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
        srv_task = asyncio.create_task(srv.serve())
        while not srv.started:
            await asyncio.sleep(0.05)

        try:
            async with httpx.AsyncClient(base_url=base_url, headers={"Origin": ORIGIN, "Host": f"{HOST}:{PORT}"}, timeout=15.0) as client:
                for _ in range(40):
                    if (await client.get("/api/v1/health")).json()["asr"] == "ready":
                        break
                    await asyncio.sleep(0.05)

                # 1. Verify legacy SQLite migration compatibility
                legacy_cap = (await client.get(f"/api/v1/sessions/{legacy_sid}/captures/{legacy_cid}")).json()
                assert legacy_cap["source"] == "manual"
                assert legacy_cap["trigger"] is None and legacy_cap["trigger_reason"] is None

                # 2. Global AutoCapture state machine before session
                ac0 = (await client.get("/api/v1/auto-capture")).json()
                assert ac0 == {"enabled": False, "region": None, "state": "disabled", "message": None}

                r_conflict = await client.put("/api/v1/auto-capture", headers=_headers(), json={"enabled": True})
                assert r_conflict.status_code == 409 and r_conflict.json()["error"]["code"] == "STATE_CONFLICT"

                r_cancel = await client.post("/api/v1/auto-capture/select", headers=_headers(), json={})
                assert r_cancel.status_code == 200 and r_cancel.json()["region"] is None

                r_sel = await client.post("/api/v1/auto-capture/select", headers=_headers(), json={})
                assert r_sel.status_code == 200 and r_sel.json()["region"]["width"] == 640
                assert r_sel.json()["enabled"] is False and r_sel.json()["state"] == "disabled"

                r_arm = await client.put("/api/v1/auto-capture", headers=_headers(), json={"enabled": True})
                assert r_arm.status_code == 200 and r_arm.json()["state"] == "armed"

                r_clr = await client.post("/api/v1/auto-capture/clear", headers=_headers(), json={})
                assert r_clr.status_code == 200 and r_clr.json() == {"enabled": False, "region": None, "state": "disabled", "message": None}

                # Re-select and enable for live recording
                assert (await client.post("/api/v1/auto-capture/select", headers=_headers(), json={})).status_code == 200
                assert (await client.put("/api/v1/auto-capture", headers=_headers(), json={"enabled": True})).json()["state"] == "armed"

                # 3. Start recording session
                s_resp = await client.post(
                    "/api/v1/sessions", headers=_headers(),
                    json={"title": "阶段1.6自动候选联调", "audio": {"mode": "system", "loopback_id": "loopback:0", "mic_id": None}, "agent": {"id": "codex", "allow_send": True}},
                )
                assert s_resp.status_code == 201, s_resp.text
                sid = s_resp.json()["id"]
                assert (await client.get("/api/v1/auto-capture")).json()["state"] == "monitoring"

                # 4. Connect WS and observe real 1.5s _monitor loop + speech upgrade + topology pause
                ws_events: list[dict] = []
                ws_sock = socket.create_connection((HOST, port))
                ws_sock.setblocking(False)
                ws_url = f"ws://{HOST}:{PORT}/api/v1/sessions/{sid}/events?after=0"
                async with websockets.connect(ws_url, origin=ORIGIN, sock=ws_sock, proxy=None) as sock:
                    async def pump_until(pred, timeout_s=10.0):
                        deadline = monotonic() + timeout_s
                        while monotonic() < deadline:
                            for ev in ws_events:
                                if pred(ev):
                                    return ev
                            try:
                                raw = await asyncio.wait_for(sock.recv(), timeout=0.3)
                                ws_events.append(json.loads(raw))
                            except asyncio.TimeoutError:
                                pass
                        raise AssertionError("等待 WebSocket 事件超时")

                    ev_cand1 = await pump_until(
                        lambda e: e["type"] == "capture.updated" and e["data"]["state"] == "candidate" and e["data"]["trigger"] == "visual",
                        timeout_s=12.0,
                    )
                    cid1 = ev_cand1["data"]["id"]
                    assert ev_cand1["seq"] is not None and ev_cand1["data"]["source"] == "auto"
                    assert len(agents.screenshot_calls) == 0

                    # Inject real transcript.final from a worker thread to upgrade cid1 in-place to trigger="both"
                    live = app.state.runtime.live
                    seg_id = str(uuid4())
                    await asyncio.to_thread(live.worker.on_final, Segment(
                        id=seg_id, start_ms=500, end_ms=4000,
                        text="同学们注意看定子和转子结构图", lang="zh", source="system",
                    ))
                    ev_up = await pump_until(
                        lambda e: e["type"] == "capture.updated" and e["data"]["id"] == cid1 and e["data"]["trigger"] == "both",
                        timeout_s=6.0,
                    )
                    assert ev_up["data"]["at_ms"] == ev_cand1["data"]["at_ms"]
                    assert ev_up["data"]["image_path"] == ev_cand1["data"]["image_path"]

                    # Trigger topology change -> auto_capture.updated(seq=None, state="paused")
                    topology_broken["flag"] = True
                    ev_pause = await pump_until(
                        lambda e: e["type"] == "auto_capture.updated" and e["data"]["state"] == "paused",
                        timeout_s=6.0,
                    )
                    assert ev_pause["seq"] is None and ev_pause["data"]["enabled"] is True
                    assert ev_pause["data"]["message"]

                    # Re-select region -> resumes monitoring
                    topology_broken["flag"] = False
                    r_resel = await client.post("/api/v1/auto-capture/select", headers=_headers(), json={})
                    assert r_resel.status_code == 200 and r_resel.json()["state"] == "monitoring"
                    await pump_until(
                        lambda e: e["type"] == "auto_capture.updated" and e["data"]["state"] == "monitoring",
                        timeout_s=4.0,
                    )

                # 5. Feed 4 more candidates (pid, code, slide5, extra_c) via Runtime._monitor_sample with advancing timestamps
                bg_pause["flag"] = True
                bg_resume.clear()
                await asyncio.sleep(0.05)
                rt = app.state.runtime
                live = rt.live
                base_ns = perf_counter_ns() + 30_000_000_000
                epoch = rt._auto_epoch
                # Re-seed baseline after choose_region reset_signals()
                await rt._monitor_sample(live, DesktopSample(slide4, frame_features(slide4), base_ns - 5_000_000_000), epoch)
                extra_slides = [pid, code, slide5, _synthetic_slide(3003)]
                for idx, img in enumerate(extra_slides):
                    t_ns = base_ns + idx * 30_000_000_000
                    feat = frame_features(img)
                    await rt._monitor_sample(live, DesktopSample(img, feat, t_ns), epoch)
                    await rt._monitor_sample(live, DesktopSample(img, feat, t_ns + 2_000_000_000), epoch)
                # Also verify runtime state == "limit" when reaching 60
                live.auto_engine.count = CANDIDATE_LIMIT - 1
                slide6 = _synthetic_slide(3004)
                t_lim = base_ns + 4 * 30_000_000_000
                await rt._monitor_sample(live, DesktopSample(slide6, frame_features(slide6), t_lim), epoch)
                await rt._monitor_sample(live, DesktopSample(slide6, frame_features(slide6), t_lim + 2_000_000_000), epoch)
                assert live.auto_engine.count == CANDIDATE_LIMIT
                assert (await client.get("/api/v1/auto-capture")).json()["state"] == "limit"

                snap = (await client.get(f"/api/v1/sessions/{sid}")).json()
                all_cids = [c["id"] for c in snap["captures"]]
                assert len(all_cids) == 6, f"Expected 6 candidates, got {len(all_cids)}"
                assert all(c["state"] == "candidate" and c["source"] == "auto" for c in snap["captures"])
                assert len(agents.screenshot_calls) == 0
                cid2, cid3, cid4, cid5, cid6 = all_cids[1], all_cids[2], all_cids[3], all_cids[4], all_cids[5]

                # 6. Semi-auto decisions on cid1, cid2, cid3; keep cid4 & cid5 as candidate across stop
                # cid1: accept + agent -> ready (with context & analysis)
                r_acc1 = await client.post(
                    f"/api/v1/sessions/{sid}/captures/{cid1}/accept",
                    headers=_headers(), json={"agent": {"id": "codex", "allow_send": True}},
                )
                assert r_acc1.status_code == 202
                for _ in range(60):
                    c1_now = (await client.get(f"/api/v1/sessions/{sid}/captures/{cid1}")).json()
                    if c1_now["state"] == "ready":
                        break
                    await asyncio.sleep(0.05)
                assert c1_now["state"] == "ready" and c1_now["analysis"] is not None and c1_now["source"] == "auto"
                assert len(agents.screenshot_calls) == 1

                # cid2: accept + null -> skipped (keeps PNG, no Agent call)
                r_acc2 = await client.post(
                    f"/api/v1/sessions/{sid}/captures/{cid2}/accept",
                    headers=_headers(), json={"agent": None},
                )
                assert r_acc2.status_code == 200 and r_acc2.json()["state"] == "skipped"
                assert (await client.get(f"/api/v1/sessions/{sid}/captures/{cid2}/image")).status_code == 200
                assert len(agents.screenshot_calls) == 1

                # cid3: dismiss -> dismissed, PNG deleted
                cid3_png = capture_file(settings.sessions_dir, sid, cid3)
                assert cid3_png.is_file()
                r_dis3 = await client.post(f"/api/v1/sessions/{sid}/captures/{cid3}/dismiss", headers=_headers(), json={})
                assert r_dis3.status_code == 200 and r_dis3.json()["state"] == "dismissed"
                assert r_dis3.json()["image_path"] is None and r_dis3.json()["image_url"] is None
                assert not cid3_png.exists()
                assert (await client.get(f"/api/v1/sessions/{sid}/captures/{cid3}/image")).status_code == 404

                # Reject analyze on candidate or dismissed
                assert (await client.post(
                    f"/api/v1/sessions/{sid}/captures/{cid4}/analyze",
                    headers=_headers(), json={"agent": {"id": "codex", "allow_send": True}},
                )).status_code == 409
                assert (await client.post(
                    f"/api/v1/sessions/{sid}/captures/{cid3}/analyze",
                    headers=_headers(), json={"agent": {"id": "codex", "allow_send": True}},
                )).status_code == 409

                # 7. Stop session with cid4 & cid5 still candidate -> non-blocking, note ready quickly
                t_stop = monotonic()
                r_stop = await client.post(f"/api/v1/sessions/{sid}/stop", headers=_headers(), json={})
                assert r_stop.status_code == 202
                for _ in range(100):
                    note = (await client.get(f"/api/v1/sessions/{sid}/note")).json()
                    sess = (await client.get(f"/api/v1/sessions/{sid}")).json()["session"]
                    if sess["state"] == "ended" and note["state"] == "ready":
                        break
                    await asyncio.sleep(0.05)
                stop_elapsed_s = monotonic() - t_stop
                assert sess["state"] == "ended" and note["state"] == "ready"
                assert len(agents.screenshot_calls) == 1  # candidates NEVER invoked Agent!

                # 8. Strict export isolation: Markdown, ZIP, note.json, DocxXML
                md_text = (await client.get(f"/api/v1/sessions/{sid}/note.md")).text
                zip_bytes = (await client.get(f"/api/v1/sessions/{sid}/note.zip")).content
                note_json = json.loads((settings.sessions_dir / sid / "note.json").read_text(encoding="utf-8"))
                final_snap = rt.store.read(lambda rd: rd.snapshot(sid))
                doc = build_document(final_snap, Synthesis(
                    summary=note_json["summary"], key_points=note_json["key_points"],
                    questions=note_json["questions"], core_conclusions=note_json["core_conclusions"],
                    sections=note_json["sections"], flowchart_mermaid=note_json["flowchart_mermaid"] or "",
                ), note_json["warnings"])
                docx_obj = render_docx(doc, settings.sessions_dir / sid)
                docx_xml = docx_obj.content
                assert docx_obj.images == 2
                # Also verify render_docx on an unfiltered NoteDocument still excludes candidate/dismissed
                raw_timeline = [
                    Entry(
                        at_ms=cap.at_ms, time=screenshot_time_label(cap.at_ms),
                        anchor=f"item-capture-{cap.id}", kind="capture", segment=None, capture=cap,
                    )
                    for cap in final_snap.captures if cap.at_ms is not None
                ]
                raw_doc = NoteDocument(
                    session=final_snap.session, timeline=raw_timeline, segments=final_snap.segments,
                    captures=final_snap.captures, warnings=[], **Synthesis(
                        summary=note_json["summary"], key_points=note_json["key_points"],
                        questions=note_json["questions"], core_conclusions=note_json["core_conclusions"],
                        sections=note_json["sections"], flowchart_mermaid=note_json["flowchart_mermaid"] or "",
                    ).model_dump(exclude={"invalid_flowchart"}),
                )
                assert render_docx(raw_doc, settings.sessions_dir / sid).images == 2

                with ZipFile(BytesIO(zip_bytes)) as zf:
                    zip_names = set(zf.namelist())

                # Included: cid1 (ready), cid2 (skipped)
                assert f"images/{cid1}.png" in md_text and f"images/{cid2}.png" in md_text
                assert f"images/{cid1}.png" in zip_names and f"images/{cid2}.png" in zip_names
                assert f"images/{cid1}.png" in docx_xml and f"images/{cid2}.png" in docx_xml
                # Excluded: cid3 (dismissed), cid4, cid5, cid6 (candidate)
                for excluded_cid in (cid3, cid4, cid5, cid6):
                    assert excluded_cid not in md_text, f"{excluded_cid} leaked into note.md"
                    assert f"images/{excluded_cid}.png" not in zip_names, f"{excluded_cid} leaked into note.zip"
                    assert excluded_cid not in docx_xml, f"{excluded_cid} leaked into DocxXML"
                note_cap_ids = {c["id"] for c in note_json["captures"]}
                assert note_cap_ids == {cid1, cid2}

                # 9. Batch dismiss remaining candidates post-stop
                r_batch = await client.post(
                    f"/api/v1/sessions/{sid}/captures/dismiss-candidates", headers=_headers(), json={},
                )
                assert r_batch.status_code == 200 and r_batch.json() == {"dismissed": 3}
                assert not capture_file(settings.sessions_dir, sid, cid4).exists()
                assert not capture_file(settings.sessions_dir, sid, cid5).exists()
                assert not capture_file(settings.sessions_dir, sid, cid6).exists()
                assert capture_file(settings.sessions_dir, sid, cid2).is_file()

                # 10. Verify region persists across app restart while enabled resets to False
            srv.should_exit = True
            await srv_task

            app2 = create_app(
                settings, decoder_factory=_FastDecoder, devices=_FakeDevices(),
                audio_factory=_FakeAudio, worker_factory=_FakeWorker, agents=agents,
                region_selector=fake_region_selector, desktop_sampler=fake_desktop_sampler,
                region_validator=fake_region_validator,
            )
            port2 = _free_port()
            srv2 = uvicorn.Server(uvicorn.Config(app2, host=HOST, port=port2, log_level="warning"))
            srv2_task = asyncio.create_task(srv2.serve())
            while not srv2.started:
                await asyncio.sleep(0.05)
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port2}", headers={"Origin": ORIGIN, "Host": f"{HOST}:{PORT}"}, timeout=10.0) as client2:
                    ac_restarted = (await client2.get("/api/v1/auto-capture")).json()
                    assert ac_restarted["enabled"] is False
                    assert ac_restarted["state"] == "disabled"
                    assert ac_restarted["region"] is not None and ac_restarted["region"]["width"] == 640
            finally:
                srv2.should_exit = True
                await srv2_task

            return {
                "legacy_sqlite_migration_ok": True,
                "global_api_and_409_conflict_ok": True,
                "ws_auto_candidate_and_both_upgrade_ok": True,
                "ws_topology_pause_and_resume_ok": True,
                "accept_ready_skipped_dismiss_ok": True,
                "stop_non_blocking_elapsed_s": round(stop_elapsed_s, 3),
                "agent_calls_on_candidates": 0,
                "export_isolation_md_zip_json_docxxml": True,
                "runtime_limit_state_ok": True,
                "batch_dismiss_candidates_count": 3,
                "region_persisted_enabled_reset_on_restart": True,
            }
        finally:
            bg_pause["flag"] = False
            bg_resume.set()
            if not srv_task.done():
                srv.should_exit = True
                await srv_task


# ---------------------------------------------------------------------------
# Check 3: Real Windows Desktop Region Selection + sample_desktop Pixel Check
# ---------------------------------------------------------------------------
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
    pos = _get_cursor_pos()
    for _ in range(10):
        user32.SetCursorPos(x, y)
        sleep(0.02)
        pos = _get_cursor_pos()
        if pos == [x, y]:
            break
    return pos


def _send_win32_drag(x1: int, y1: int, x2: int, y2: int) -> dict:
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    down = _move_cursor_exact(x1, y1)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    if (x1, y1) != (x2, y2):
        sleep(0.08)
        up = _move_cursor_exact(x2, y2)
    else:
        sleep(0.01)
        user32.SetCursorPos(x2, y2)
        up = _get_cursor_pos()
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    return {"actual_down": down, "actual_up": up, "actual_delta": [up[0] - down[0], up[1] - down[1]]}


def _send_win32_esc() -> None:
    import ctypes

    user32 = ctypes.windll.user32
    user32.keybd_event(0x1B, 0, 0, 0)
    sleep(0.05)
    user32.keybd_event(0x1B, 0, 2, 0)


def _check_quadrant_rgb(im: Image.Image) -> dict:
    rgb = im.convert("RGB")
    pw, ph = rgb.size
    samples = {
        "tl": list(rgb.getpixel((pw // 4, ph // 4))),
        "tr": list(rgb.getpixel((3 * pw // 4, ph // 4))),
        "bl": list(rgb.getpixel((pw // 4, 3 * ph // 4))),
        "br": list(rgb.getpixel((3 * pw // 4, 3 * ph // 4))),
    }
    expected = {"tl": [255, 0, 0], "tr": [0, 255, 0], "bl": [0, 0, 255], "br": [255, 255, 0]}
    return {"size": [pw, ph], "samples": samples, "rgb_exact_match": samples == expected}


def _start_calibration_targets(rects: list[tuple[int, int, int, int]]) -> subprocess.Popen:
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
        raise RuntimeError(f"无法启动 RGB 校准靶标窗口：{line}")
    sleep(0.25)
    return proc


def _run_region_selector_action(timeout_s: float, action_fn=None) -> dict:
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.capture.selector", "--region", str(timeout_s)],
        cwd=BACKEND_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    cursor_meta = None
    if action_fn is not None:
        sleep(2.2)
        cursor_meta = action_fn()
    stdout, stderr = proc.communicate(timeout=15)
    payload = json.loads(stdout.strip()) if proc.returncode == 0 and stdout.strip() else {
        "returncode": proc.returncode, "stderr": stderr.strip(),
    }
    return {"response": payload, "cursor": cursor_meta}


def _desktop_lock_info() -> dict:
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    desktop = user32.OpenInputDesktop(0, False, 0x0001)
    if not desktop:
        return {"locked": True, "reason": "OpenInputDesktop=0"}
    user32.CloseDesktop(desktop)
    fg = user32.GetForegroundWindow()
    title_buf = ctypes.create_unicode_buffer(256)
    class_buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(fg, title_buf, 256)
    user32.GetClassNameW(fg, class_buf, 256)
    title, cls = title_buf.value, class_buf.value
    if "锁屏" in title or "Lock" in title or cls == "LockScreenControllerProxyWindow":
        return {"locked": True, "reason": f"Foreground={cls} ({title})"}
    return {"locked": False, "reason": f"Foreground={cls} ({title})"}


def check_real_desktop_region_selector(*, allow_locked: bool = False) -> dict:
    from app.capture.selector import crop_box

    lock_info = _desktop_lock_info()
    monitors = desktop_topology()
    m1 = monitors[0]
    m1_x1, m1_y1 = m1.left + 200, m1.top + 200
    m1_x2, m1_y2 = m1_x1 + 640, m1_y1 + 480

    if lock_info["locked"]:
        if not allow_locked:
            raise RuntimeError(f"Windows 交互桌面处于锁屏状态，无法进行真机鼠标拖框实测：{lock_info['reason']}")
        reg1 = Region(left=m1_x1, top=m1_y1, width=640, height=480, monitors=monitors)
        s1 = sample_desktop(reg1)
        assert s1.image.size == (640, 480)
        secondary_sample = None
        cross_sample = None
        if len(monitors) >= 2:
            m2 = monitors[1]
            reg2 = Region(left=m2.left + 160, top=m2.top + 200, width=600, height=420, monitors=monitors)
            s2 = sample_desktop(reg2)
            assert s2.image.size == (600, 420)
            secondary_sample = list(s2.image.size)
            reg_c = Region(
                left=m2.left - 300, top=max(m1.top, m2.top) + 300,
                width=600, height=400, monitors=monitors,
            )
            sc = sample_desktop(reg_c)
            assert sc.image.size == (600, 400)
            cross_sample = list(sc.image.size)
        timeout_res = _run_region_selector_action(0.8, None)
        assert timeout_res["response"] == {"state": "cancelled"}, timeout_res
        neg_box = crop_box((-1720, 100), (-1120, 500), (-1920, 0), (4480, 1440))
        assert neg_box == (200, 100, 800, 500)
        assert crop_box((100, 100), (100, 100), (0, 0), (1920, 1080)) is None
        return {
            "lock_screen_blocked": True,
            "lock_reason": lock_info["reason"],
            "monitors": [m.model_dump(mode="json") for m in monitors],
            "primary_drag": None,
            "secondary_drag": None,
            "cross_screen_drag": None,
            "esc_cancelled": None,
            "empty_cancelled": None,
            "timeout_cancelled": timeout_res["response"],
            "sample_desktop_sizes": {
                "primary": list(s1.image.size),
                "secondary": secondary_sample,
                "cross_screen": cross_sample,
            },
            "negative_origin_crop_box": list(neg_box),
        }

    target_rects = [(m1_x1, m1_y1, 640, 480)]

    if len(monitors) >= 2:
        m2 = monitors[1]
        m2_x1, m2_y1 = m2.left + 160, m2.top + 200
        m2_x2, m2_y2 = m2_x1 + 600, m2_y1 + 420
        cx1, cy1 = m2.left - 300, max(m1.top, m2.top) + 300
        cx2, cy2 = m2.left + 300, max(m1.top, m2.top) + 700
        target_rects.extend([(m2_x1, m2_y1, 600, 420), (cx1, cy1, 600, 400)])

    cal_proc = _start_calibration_targets(target_rects)
    try:
        def run_and_sample(x1: int, y1: int, x2: int, y2: int) -> dict:
            res = None
            reg = None
            for attempt in range(3):
                res = _run_region_selector_action(8.0, lambda: _send_win32_drag(x1, y1, x2, y2))
                if res["response"].get("state") == "selected":
                    cand = Region.model_validate(res["response"]["region"])
                    if [cand.left, cand.top, cand.width, cand.height] == [x1, y1, x2 - x1, y2 - y1]:
                        reg = cand
                        break
                if attempt == 2:
                    break
                sleep(0.3)
            assert res is not None and res["response"]["state"] == "selected", res
            assert reg is not None, res
            assert reg.monitors == monitors
            sampled = sample_desktop(reg)
            rgb_check = _check_quadrant_rgb(sampled.image)
            assert rgb_check["rgb_exact_match"], rgb_check
            return {
                "requested": [x1, y1, x2, y2],
                "region_rect": [reg.left, reg.top, reg.width, reg.height],
                "cursor": res["cursor"],
                "sample_rgb": rgb_check,
            }

        primary_res = run_and_sample(m1_x1, m1_y1, m1_x2, m1_y2)
        secondary_res = None
        cross_res = None
        if len(monitors) >= 2:
            secondary_res = run_and_sample(m2_x1, m2_y1, m2_x2, m2_y2)
            cross_res = run_and_sample(cx1, cy1, cx2, cy2)

        esc_res = _run_region_selector_action(8.0, _send_win32_esc)
        assert esc_res["response"] == {"state": "cancelled"}, esc_res

        empty_res = _run_region_selector_action(
            8.0, lambda: _send_win32_drag(m1.left + 500, m1.top + 500, m1.left + 500, m1.top + 500),
        )
        assert empty_res["response"] == {"state": "cancelled"}, empty_res

        return {
            "lock_screen_blocked": False,
            "lock_reason": None,
            "monitors": [m.model_dump(mode="json") for m in monitors],
            "primary_drag": primary_res,
            "secondary_drag": secondary_res,
            "cross_screen_drag": cross_res,
            "esc_cancelled": esc_res["response"],
            "empty_cancelled": empty_res["response"],
            "timeout_cancelled": None,
            "sample_desktop_sizes": None,
            "negative_origin_crop_box": None,
        }
    finally:
        if cal_proc.stdin:
            cal_proc.stdin.close()
        cal_proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Check 3B: Concurrent Dual-Channel WASAPI (mix) + GDI sample_desktop + GIL
# ---------------------------------------------------------------------------
def _measure_pil_imagegrab_baseline(bbox: tuple[int, int, int, int]) -> dict:
    from PIL import ImageGrab

    stop = threading.Event()
    hb_gaps_ms: list[float] = []

    def heartbeat() -> None:
        prev = perf_counter()
        while not stop.is_set():
            sleep(0.005)
            now = perf_counter()
            hb_gaps_ms.append((now - prev) * 1000.0)
            prev = now

    t = threading.Thread(target=heartbeat, daemon=True)
    t.start()
    grab_ms: list[float] = []
    try:
        for _ in range(3):
            t0 = perf_counter()
            im = ImageGrab.grab(bbox=bbox, all_screens=True)
            grab_ms.append((perf_counter() - t0) * 1000.0)
            assert im.size == (bbox[2] - bbox[0], bbox[3] - bbox[1])
            sleep(0.1)
    finally:
        stop.set()
        t.join(timeout=1.0)

    return {
        "bbox": list(bbox),
        "grab_ms": [round(x, 2) for x in grab_ms],
        "max_grab_ms": round(max(grab_ms), 2),
        "max_hb_gap_ms": round(max(hb_gaps_ms), 2),
    }


def _run_concurrent_wasapi_gdi_window(
    devices_mgr: WasapiDevices, audio: Audio, region: Region | None, *, duration_s: float = 12.2, interval_s: float = 1.5,
) -> dict:
    frames: list = []
    gaps: list = []
    losses: list[str] = []
    hb_gaps_ms: list[float] = []
    grab_ms: list[float] = []
    stop_hb = threading.Event()

    def heartbeat() -> None:
        prev = perf_counter()
        while not stop_hb.is_set():
            sleep(0.005)
            now = perf_counter()
            hb_gaps_ms.append((now - prev) * 1000.0)
            prev = now

    cap = AudioCapture(
        devices_mgr, audio,
        on_frame=frames.append,
        on_gap=gaps.append,
        on_loss=losses.append,
        on_cut=lambda _ms: None,
    )
    hb_thread = threading.Thread(target=heartbeat, daemon=True)
    hb_thread.start()
    try:
        sleep(0.25)
        start_wall = monotonic()
        next_at = start_wall
        samples = 0
        while monotonic() - start_wall < duration_s or (region is not None and samples < 8):
            now = monotonic()
            if now < next_at:
                sleep(min(0.05, next_at - now))
                continue
            if region is not None:
                t0 = perf_counter()
                sampled = sample_desktop(region)
                grab_ms.append((perf_counter() - t0) * 1000.0)
                assert sampled.image.size == (region.width, region.height)
                samples += 1
            next_at += interval_s
        sleep(0.2)
        elapsed_s = monotonic() - start_wall
    finally:
        stop_hb.set()
        hb_thread.join(timeout=1.0)
        end_ms = cap.close()

    gaps_detail = [
        {"start_ms": g.start_ms, "end_ms": g.end_ms, "source": g.source, "reason": g.reason}
        for g in gaps
    ]
    clock_estimated_count = sum(1 for g in gaps if "clock_estimated" in g.reason)
    # Exclude stream-open alignment (<200ms) and close() partial tail frame (>= end_ms - 40)
    steady_gaps = [g for g in gaps if 200 <= g.start_ms < end_ms - 40]
    steady_missing_count = sum(1 for g in steady_gaps if "missing_frames" in g.reason)
    assert clock_estimated_count == 0, f"发现 clock_estimated 缺口：{gaps_detail}"
    assert steady_missing_count == 0, f"并发抓屏期间发现稳态 missing_frames 缺口：{gaps_detail}"
    assert not losses, f"音频采集掉线：{losses}"
    if region is not None:
        assert samples >= 8 and elapsed_s >= 12.0

    sorted_grabs = sorted(grab_ms) if grab_ms else [0.0]
    return {
        "region_size": [region.width, region.height] if region is not None else None,
        "duration_s": round(elapsed_s, 2),
        "samples": samples,
        "frames_emitted": len(frames),
        "audio_end_ms": end_ms,
        "total_gaps": len(gaps),
        "clock_estimated_gaps": clock_estimated_count,
        "steady_missing_frames_gaps": steady_missing_count,
        "gaps_detail": gaps_detail,
        "losses": losses,
        "grab_min_ms": round(sorted_grabs[0], 2),
        "grab_median_ms": round(sorted_grabs[len(sorted_grabs) // 2], 2),
        "grab_max_ms": round(sorted_grabs[-1], 2),
        "max_hb_gap_ms": round(max(hb_gaps_ms), 2),
    }


def check_concurrent_wasapi_and_gdi_capture() -> dict:
    monitors = desktop_topology()
    m1 = monitors[0]
    pil_baseline = _measure_pil_imagegrab_baseline((m1.left, m1.top, m1.left + 1920, m1.top + 1080))

    devices_mgr = WasapiDevices()
    devices = devices_mgr.list()
    loopbacks = [d for d in devices if d.kind == "loopback"]
    mics = [d for d in devices if d.kind == "mic"]
    default_lb = next((d for d in loopbacks if d.default), loopbacks[0] if loopbacks else None)
    default_mic = next((d for d in mics if d.default), mics[0] if mics else None)
    if not default_lb or not default_mic:
        raise RuntimeError(f"缺少真实默认 WASAPI 回环或麦克风设备：lb={default_lb}, mic={default_mic}")

    audio_mix = Audio(mode="mix", loopback_id=default_lb.id, mic_id=default_mic.id)
    reg_regular = Region(
        left=m1.left + 100, top=m1.top + 100,
        width=min(1280, m1.width - 100), height=min(720, m1.height - 100),
        monitors=monitors,
    )
    reg_large = Region(
        left=m1.left, top=m1.top, width=m1.width, height=m1.height, monitors=monitors,
    )
    no_cap_ctrl = _run_concurrent_wasapi_gdi_window(devices_mgr, audio_mix, None, duration_s=3.5)
    regular_res = _run_concurrent_wasapi_gdi_window(devices_mgr, audio_mix, reg_regular)
    large_res = _run_concurrent_wasapi_gdi_window(devices_mgr, audio_mix, reg_large)

    return {
        "loopback_fmt": f"{default_lb.sample_rate}Hz/{default_lb.channels}ch",
        "mic_fmt": f"{default_mic.sample_rate}Hz/{default_mic.channels}ch",
        "pil_imagegrab_baseline": pil_baseline,
        "no_capture_control": no_cap_ctrl,
        "regular_window": regular_res,
        "large_window": large_res,
    }


# ---------------------------------------------------------------------------
# Check 4: Isolated GPU Preflight & Live Uvicorn Smoke Test (Safe 8765 Avoidance)
# ---------------------------------------------------------------------------
def check_gpu_and_8765_smoke(model_dir: Path) -> dict:
    port_8765_occupied = not _port_is_free(PORT)
    target_port = _free_port() if port_8765_occupied else PORT
    smoke_base_url = f"http://{HOST}:{target_port}"

    with tempfile.TemporaryDirectory(prefix="mla-eval-8765-") as tmp_local:
        env = os.environ.copy()
        env["LOCALAPPDATA"] = tmp_local
        env["MLA_MODEL_PATH"] = str(model_dir)

        t0 = perf_counter()
        pre = subprocess.run(
            [sys.executable, "-m", "app.asr.preflight"],
            cwd=BACKEND_DIR, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        )
        preflight_s = perf_counter() - t0
        assert pre.returncode == 0, f"GPU 预检失败：{pre.stdout}\n{pre.stderr}"

        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", HOST, "--port", str(target_port), "--workers", "1"],
            cwd=BACKEND_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        try:
            health = None
            with httpx.Client(base_url=smoke_base_url, headers={"Origin": ORIGIN, "Host": f"{HOST}:{PORT}"}, timeout=10.0) as client:
                deadline = monotonic() + 45.0
                while monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError(f"uvicorn 提前退出：{proc.stderr.read()}")
                    try:
                        resp = client.get("/api/v1/health")
                        if resp.status_code == 200:
                            data = resp.json()
                            if data["asr"] == "ready":
                                health = data
                                break
                    except httpx.HTTPError:
                        pass
                    sleep(0.25)
                assert health is not None, f"端口 {target_port} /api/v1/health 未在时限内就绪"

                index_resp = client.get("/")
                assert index_resp.status_code == 200 and "<html" in index_resp.text.lower()

                ac_resp = client.get("/api/v1/auto-capture")
                assert ac_resp.status_code == 200
                assert ac_resp.json() == {"enabled": False, "region": None, "state": "disabled", "message": None}

                put_resp = client.put("/api/v1/auto-capture", headers=_headers(), json={"enabled": True})
                assert put_resp.status_code == 409 and put_resp.json()["error"]["code"] == "STATE_CONFLICT"

                sess_resp = client.get("/api/v1/sessions")
                assert sess_resp.status_code == 200 and sess_resp.json()["sessions"] == []

                agents_resp = client.get("/api/v1/agents")
                assert agents_resp.status_code == 200
                agent_ids = [a["id"] for a in agents_resp.json()["agents"]]
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        sleep(0.2)
        smoke_port_released = _port_is_free(target_port)
        assert smoke_port_released, f"停服后端口 {target_port} 未释放！"

        return {
            "port_8765_occupied_by_external": port_8765_occupied,
            "smoke_port": target_port,
            "preflight_exit": pre.returncode,
            "preflight_elapsed_s": round(preflight_s, 3),
            "preflight_stdout": pre.stdout.strip(),
            "health": health,
            "frontend_index_http": index_resp.status_code,
            "auto_capture_initial": ac_resp.json(),
            "auto_capture_enable_without_region_http": put_resp.status_code,
            "isolated_sessions_empty": True,
            "agents_probed": agent_ids,
            "smoke_port_released": smoke_port_released,
        }


# ---------------------------------------------------------------------------
# Report Generator
# ---------------------------------------------------------------------------
def _render_report(results: dict) -> str:
    off = results["offline_engine"]
    rt = results["runtime_ws"]
    desk = results["real_desktop"]
    wasapi = results["concurrent_wasapi_gdi"]
    smoke = results["gpu_8765_smoke"]
    iso = results["isolation"]

    lines = [
        "# 阶段 1.6 自动候选截图评测与真机联调报告（QA）",
        "",
        f"- 实测时间（UTC）：`{results['utc']}`",
        "- 评测脚本：[eval/run_auto_capture_eval.py](run_auto_capture_eval.py)",
        f"- 基线与隔离声明：保留原 [eval/e2e-report.md](e2e-report.md)（SHA-256 `{iso['e2e_report_sha256']}` 未改动）；全程在临时 `LOCALAPPDATA` 目录执行，通过 `MLA_MODEL_PATH` 复用锁定权重 `{MODEL_REVISION}`；未修改用户真实 `state.sqlite3`、`sessions/` 与 `MLA.exe`，未调用真实飞书接口。",
        "",
        "## 1. 受控双信号离线序列（`CandidateEngine`）",
        "",
        "| 验证项 | 实测结果 |",
        "| --- | --- |",
        f"| 首帧基线静默与 1.5s 静止判稳 | `{'PASS' if off['baseline_suppressed'] else 'FAIL'}`（动画切换与废帧均重置稳定等待，满 `1.5s` 静止才出图） |",
        f"| 动画防抖与废帧过滤（`std < 5`） | `{'PASS' if off['animation_and_waste_filtered'] else 'FAIL'}` |",
        f"| 全课历史去重（手动截图 + 已忽略自动候选） | `{'PASS' if off['history_dedup_manual_and_dismissed'] else 'FAIL'}`（`MAD <= 5` 且 `H <= 6` 均去重） |",
        f"| 中英重点词组触发与 10s 过期 | `PASS`（中英 10 类触发词全命中 `{off['speech_keywords_matched']}`；超 `10s` 无稳定帧自动失效） |",
        f"| 10s 双信号原地升级（`visual→both` / `speech→both`） | `PASS`（保留原 `cid`、`at_ms`、`image_path`，不增计数与历史） |",
        f"| 冷却节流（视觉 `20s` / 语音 `10s`）与重设信号 | `PASS`（纯视觉 `16s` 拦截，语音 `17.5s` 触发；`reset_signals` 保留计数与历史） |",
        f"| 单课 `60` 张累计上限 | `PASS`（第 `60` 张不退额度；关闭后仍禁止新增，仅允许 `10s` 内原地升级为 `both`） |",
        "",
        "## 2. 后端全链路：SQLite 迁移、REST/WS、拓扑暂停与导出隔离",
        "",
        "| 验证项 | 实测结果 |",
        "| --- | --- |",
        f"| 旧版 SQLite 幂等迁移与兼容读取 | `{'PASS' if rt['legacy_sqlite_migration_ok'] else 'FAIL'}`（自动建 `auto_capture_region` 表，旧记录缺省 `source=\"manual\"`） |",
        f"| 全局监视区 REST（`GET/PUT/select/clear` + `409`） | `{'PASS' if rt['global_api_and_409_conflict_ok'] else 'FAIL'}`（无区域启用返回 `409 STATE_CONFLICT`，重启保留区域、重置开关为关） |",
        f"| Live 1.5s `_monitor` 推 WS `capture.updated` 与原地升级 | `{'PASS' if rt['ws_auto_candidate_and_both_upgrade_ok'] else 'FAIL'}`（`source=\"auto\"`，`visual` 升级 `both` 同 ID/路径） |",
        f"| 桌面拓扑变化自动暂停与重选恢复（WS `auto_capture.updated`） | `{'PASS' if rt['ws_topology_pause_and_resume_ok'] else 'FAIL'}`（`seq=null`，`enabled=true, state=\"paused\"`） |",
        f"| 半自动决策（采纳解析 / 仅留原图 / 忽略删 PNG） | `{'PASS' if rt['accept_ready_skipped_dismiss_ok'] else 'FAIL'}`（未采纳期间 Agent 调用次数=`{rt['agent_calls_on_candidates']}`；忽略后 `GET /image` 返回 `404`） |",
        f"| 停课不阻塞（含 3 张未决 `candidate`） | `PASS`（停课耗时 `{rt['stop_non_blocking_elapsed_s']}s`，未触发 Agent 解析） |",
        f"| 运行时达到 60 上限切 `state=\"limit\"` | `{'PASS' if rt['runtime_limit_state_ok'] else 'FAIL'}` |",
        f"| 导出严格隔离（`note.md` / `note.zip` / `note.json` / `DocxXML`） | `{'PASS' if rt['export_isolation_md_zip_json_docxxml'] else 'FAIL'}`（仅含 `ready` 与 `skipped`，零泄露 `candidate`/`dismissed`） |",
        f"| 课后批量忽略剩余候选（`dismiss-candidates`） | `PASS`（批量忽略 `{rt['batch_dismiss_candidates_count']}` 张并清理 PNG，`ready`/`skipped` 保留） |",
        "",
        "## 3. 真机受控桌面框选监视区实测（Per-Monitor V2 DPI）",
        "",
        f"- 实测显示器拓扑：`{json.dumps(desk['monitors'], ensure_ascii=False)}`",
        "",
    ]
    if desk.get("lock_screen_blocked"):
        sizes = desk["sample_desktop_sizes"]
        lines.extend([
            f"- 桌面状态说明：实测期间检测到 Windows 锁屏界面遮挡（`{desk['lock_reason']}`），Win32 鼠标拖框与 `VK_ESCAPE` 键盘事件无法穿透至 `app.capture.selector` 遮罩；以下如实记录锁屏下可实测的真机物理拓扑、`sample_desktop` 物理像素抓拍及 `selector --region` 超时取消实测：",
            "",
            "| 验证项 | 性质 | 实测结果 |",
            "| --- | --- | --- |",
            f"| 真机 `desktop_topology()` 物理拓扑读取 | **真机系统 API** | 主屏 `{desk['monitors'][0]['width']}x{desk['monitors'][0]['height']}` @ `{desk['monitors'][0]['dpi_x']}` DPI；共 `{len(desk['monitors'])}` 屏 |",
            f"| 真机 `sample_desktop()` 主屏/副屏/跨屏物理尺寸 | **真机物理抓拍** | 主屏 `{sizes['primary']}`、副屏 `{sizes['secondary']}`、跨屏 `{sizes['cross_screen']}` |",
            f"| `selector --region 0.8` 进程超时取消 | **真实子进程** | `{desk['timeout_cancelled']}`（无 PNG 落盘） |",
            f"| 负原点/空框 `crop_box()` 坐标换算 | **函数校验** | 负原点 `(-1920,0)` 得 `{desk['negative_origin_crop_box']}`，零宽空框返回 `None` |",
        ])
    else:
        lines.extend([
            "| 实测场景 | 请求物理区域 `[x1, y1, x2, y2]` | 返回 `Region` `[left, top, width, height]` | `sample_desktop` 四象限 RGB 像素校验 |",
            "| --- | --- | --- | --- |",
            f"| 主屏物理像素框选 (`--region`) | `{desk['primary_drag']['requested']}` | `{desk['primary_drag']['region_rect']}` | `{'PASS' if desk['primary_drag']['sample_rgb']['rgb_exact_match'] else 'FAIL'}` `{desk['primary_drag']['sample_rgb']['size']}` |",
        ])
        if desk["secondary_drag"] is not None:
            lines.append(
                f"| 副屏物理像素框选 (`--region`) | `{desk['secondary_drag']['requested']}` | `{desk['secondary_drag']['region_rect']}` | `{'PASS' if desk['secondary_drag']['sample_rgb']['rgb_exact_match'] else 'FAIL'}` `{desk['secondary_drag']['sample_rgb']['size']}` |"
            )
        if desk["cross_screen_drag"] is not None:
            lines.append(
                f"| 跨屏混合 DPI 框选 (`--region`) | `{desk['cross_screen_drag']['requested']}` | `{desk['cross_screen_drag']['region_rect']}` | `{'PASS' if desk['cross_screen_drag']['sample_rgb']['rgb_exact_match'] else 'FAIL'}` `{desk['cross_screen_drag']['sample_rgb']['size']}` |"
            )
        lines.extend([
            f"| `Esc` 取消框选 | — | `{desk['esc_cancelled']}` | — |",
            f"| 空选区（0×0）取消 | — | `{desk['empty_cancelled']}` | — |",
        ])
    pil = wasapi["pil_imagegrab_baseline"]
    ctrl = wasapi["no_capture_control"]
    reg_w = wasapi["regular_window"]
    lrg_w = wasapi["large_window"]
    port_note = (
        f"检测到 `127.0.0.1:8765` 已被外部服务占用（安全避让、未终止外部进程），改用独立临时端口 `127.0.0.1:{smoke['smoke_port']}` 完成实机冒烟；停服释放=`{smoke['smoke_port_released']}`"
        if smoke["port_8765_occupied_by_external"]
        else f"`127.0.0.1:8765` 已干净释放=`{smoke['smoke_port_released']}`"
    )
    lines.extend([
        "",
        "## 4. 真机并发双路 WASAPI 音频零缺口与 GIL 停顿实测（修复前后对比）",
        "",
        f"- 真实默认双路设备（`mix`）：回环 `{wasapi['loopback_fmt']}` + 麦克风 `{wasapi['mic_fmt']}`；同步 5ms 心跳线程监测 Python GIL 停顿。",
        f"- 无抓屏纯音频对照（`{ctrl['duration_s']}s`，`{ctrl['frames_emitted']}` 帧，心跳最大间隔 `{ctrl['max_hb_gap_ms']} ms`）：稳态 `clock_estimated` / `missing_frames`=`{ctrl['clock_estimated_gaps']} / {ctrl['steady_missing_frames_gaps']}`；仅首包对齐阶段出现 `{ctrl['gaps_detail']}`。",
        "",
        "| 测试方案 / 区域尺寸 | 时长 / 采样次数 | 抓屏耗时 `min / p50 / max` (ms) | 心跳最大间隔 / GIL 停顿 (ms) | `AudioCapture` 输出帧数 | 稳态 `clock_estimated` / `missing_frames`（`200 <= start_ms < end_ms - 40`） |",
        "| --- | --- | --- | --- | ---: | --- |",
        f"| 修复前基线：`PIL.ImageGrab.grab` (`{pil['bbox'][2]-pil['bbox'][0]}×{pil['bbox'][3]-pil['bbox'][1]}`) | `3` 次对照 | max `{pil['max_grab_ms']}` ms（`{pil['grab_ms']}`） | **`{pil['max_hb_gap_ms']}` ms**（锁死 GIL） | — | —（纯 GIL 停顿基线对照） |",
        f"| 修复后 GDI `sample_desktop` 常规区 (`{reg_w['region_size'][0]}×{reg_w['region_size'][1]}`) | `{reg_w['duration_s']}s` / `{reg_w['samples']}` 次 | `{reg_w['grab_min_ms']} / {reg_w['grab_median_ms']} / {reg_w['grab_max_ms']}` | **`{reg_w['max_hb_gap_ms']}` ms** | `{reg_w['frames_emitted']}` | **`{reg_w['clock_estimated_gaps']} / {reg_w['steady_missing_frames_gaps']}`**（全量明细：`{reg_w['gaps_detail']}`） |",
        f"| 修复后 GDI `sample_desktop` 大尺寸区 (`{lrg_w['region_size'][0]}×{lrg_w['region_size'][1]}`) | `{lrg_w['duration_s']}s` / `{lrg_w['samples']}` 次 | `{lrg_w['grab_min_ms']} / {lrg_w['grab_median_ms']} / {lrg_w['grab_max_ms']}` | **`{lrg_w['max_hb_gap_ms']}` ms** | `{lrg_w['frames_emitted']}` | **`{lrg_w['clock_estimated_gaps']} / {lrg_w['steady_missing_frames_gaps']}`**（全量明细：`{lrg_w['gaps_detail']}`） |",
        "",
        "## 5. 独立临时目录 GPU 预检与本地服务冒烟联调",
        "",
        f"- `python -m app.asr.preflight`：退出码 `{smoke['preflight_exit']}`，子进程总耗时 `{smoke['preflight_elapsed_s']}s`，输出：`{smoke['preflight_stdout']}`",
        f"- 实机服务就绪（`127.0.0.1:{smoke['smoke_port']}`）：`GET /` HTTP `{smoke['frontend_index_http']}`，`/api/v1/health` 返回 `asr={smoke['health']['asr']}, device={smoke['health']['device']}, model={smoke['health']['model']}`",
        f"- 接口冒烟：`GET /api/v1/auto-capture` 返回 `{smoke['auto_capture_initial']}`；无区域启用返回 HTTP `{smoke['auto_capture_enable_without_region_http']}`；隔离库 `sessions=[]`=`{smoke['isolated_sessions_empty']}`；探测 Agent=`{smoke['agents_probed']}`",
        f"- 端口安全与释放校验：{port_note}",
        "",
        "## 6. 用户真实数据与基线零污染核验",
        "",
        *(
            [
                f"- 外部服务状态：`127.0.0.1:8765` 测试期间由用户进程持续运行并自行读写其工作库（本评测脚本全程使用 `%TEMP%` 隔离 `LOCALAPPDATA` 与独立端口 `127.0.0.1:{smoke['smoke_port']}`，未触碰真实目录）。",
                f"- 用户真实 `state.sqlite3` 评测前后快照一致：`{iso['db_unchanged']}`（若为 `False` 系用户运行中 `8765` 进程自身写入所致）",
                f"- 用户真实 `sessions/`（共 `{iso['sessions_count']}` 文件）评测前后快照一致：`{iso['sessions_unchanged']}`",
            ]
            if iso["external_8765_active"]
            else [
                f"- 用户真实 `state.sqlite3` 前后一致：`{iso['db_unchanged']}`",
                f"- 用户真实 `sessions/`（共 `{iso['sessions_count']}` 文件）前后一致：`{iso['sessions_unchanged']}`",
            ]
        ),
        f"- `MLA.exe` 前后一致：`{iso['mla_exe_unchanged']}`",
        f"- 原基线 [eval/e2e-report.md](e2e-report.md) 前后一致：`{iso['e2e_report_unchanged']}`",
        "",
    ])
    return "\n".join(lines)


async def run_all(write_report: bool = True, allow_locked: bool = False) -> dict:
    before_fp = _real_user_fingerprint()
    model_dir = _resolved_model_dir()

    offline_res = check_candidate_engine_offline()
    runtime_res = await check_runtime_ws_and_isolation(model_dir)
    desktop_res = check_real_desktop_region_selector(allow_locked=allow_locked)
    wasapi_res = check_concurrent_wasapi_and_gdi_capture()
    smoke_res = check_gpu_and_8765_smoke(model_dir)

    after_fp = _real_user_fingerprint()
    assert before_fp["mla_exe"] == after_fp["mla_exe"], "MLA.exe 指纹发生变化！"
    assert before_fp["e2e_report"] == after_fp["e2e_report"], "eval/e2e-report.md 基线发生变化！"
    if not smoke_res["port_8765_occupied_by_external"]:
        assert before_fp == after_fp, f"真实数据指纹发生意外变化！before={before_fp}, after={after_fp}"

    results = {
        "utc": datetime.now(timezone.utc).isoformat(),
        "offline_engine": offline_res,
        "runtime_ws": runtime_res,
        "real_desktop": desktop_res,
        "concurrent_wasapi_gdi": wasapi_res,
        "gpu_8765_smoke": smoke_res,
        "isolation": {
            "external_8765_active": smoke_res["port_8765_occupied_by_external"],
            "db_unchanged": before_fp["db"] == after_fp["db"],
            "sessions_count": after_fp["sessions_count"],
            "sessions_unchanged": before_fp["sessions_manifest_sha256"] == after_fp["sessions_manifest_sha256"],
            "mla_exe_unchanged": before_fp["mla_exe"] == after_fp["mla_exe"],
            "e2e_report_unchanged": before_fp["e2e_report"] == after_fp["e2e_report"],
            "e2e_report_sha256": after_fp["e2e_report"]["sha256"] if after_fp["e2e_report"] else None,
        },
    }
    if write_report:
        report_path = EVAL_DIR / "auto-capture-report.md"
        report_path.write_text(_render_report(results), encoding="utf-8")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Phase 1.6 Auto-Capture Evaluation")
    parser.add_argument("--no-report", action="store_true", help="Do not write eval/auto-capture-report.md")
    parser.add_argument(
        "--allow-locked-desktop", action="store_true",
        help="Fallback to topology/sample_desktop/timeout checks when Windows lock screen is active",
    )
    args = parser.parse_args()
    results = asyncio.run(run_all(write_report=not args.no_report, allow_locked=args.allow_locked_desktop))
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
