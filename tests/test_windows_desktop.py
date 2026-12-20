"""Verify the packaged desktop entry point without launching the desktop UI."""

import asyncio
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop entry point")


@pytest.fixture
def desktop():
    entry = Path(__file__).resolve().parents[1] / "scripts" / "windows" / "desktop.py"
    spec = importlib.util.spec_from_file_location("mla_desktop_entry", entry)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("selected", [True, False])
def test_packaged_region_selector_uses_sibling_helper(desktop, monkeypatch, selected):
    from app.config import SELECT_TIMEOUT_S
    from app.models import Region

    region = {
        "left": -20, "top": 10, "width": 100, "height": 80,
        "monitors": [{
            "name": "display", "left": -100, "top": 0, "width": 800, "height": 600,
            "dpi_x": 120, "dpi_y": 120, "primary": True,
        }],
    }
    response = {"state": "selected", "region": region} if selected else {"state": "cancelled"}
    calls = []

    class Process:
        returncode = 0

        async def communicate(self):
            return json.dumps(response).encode(), b""

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    result = asyncio.run(desktop.select_region())

    assert calls == [(
        (str(Path(sys.executable).with_name("MLA-Select.exe")), "--region", str(SELECT_TIMEOUT_S)),
        {"creationflags": subprocess.CREATE_NO_WINDOW, "stdout": asyncio.subprocess.PIPE,
         "stderr": asyncio.subprocess.DEVNULL},
    )]
    assert result == (Region.model_validate(region) if selected else None)


@pytest.mark.parametrize("reopen", [None, 1])
def test_packaged_serve_registers_both_capture_modes(desktop, monkeypatch, reopen):
    from app import asr, main
    import uvicorn

    calls = []
    settings, listener, decoder = object(), object(), object()

    def create_app(actual_settings, **dependencies):
        calls.append((actual_settings, dependencies))
        return object()

    class Server:
        def __init__(self, config):
            self.should_exit = False

        async def serve(self, *, sockets):
            assert sockets == [listener]
            assert self.should_exit

    monkeypatch.setattr(main, "create_app", create_app)
    monkeypatch.setattr(asr, "WhisperDecoder", lambda actual_settings: decoder)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cancelled = Event()
    cancelled.set()

    asyncio.run(desktop.serve(settings, listener, reopen, lambda *_: None, cancelled))

    assert len(calls) == 1
    actual_settings, dependencies = calls[0]
    assert actual_settings is settings
    assert dependencies["selector"] is desktop.select_image
    assert dependencies["region_selector"] is desktop.select_region
    if reopen is None:
        assert dependencies["decoder_factory"](settings) is decoder
    else:
        assert "decoder_factory" not in dependencies
