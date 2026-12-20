"""Windows entry point for the local MLA service."""

import asyncio
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event
from urllib.request import ProxyHandler, Request, build_opener

from app.config import HOST, PORT, Settings


MUTEX = r"Local\MultimodalLearningAssistant.Desktop"
REOPEN = MUTEX + ".Reopen"
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)


async def spawn_capture(_python, _flag, _module, *args, **kwargs):
    helper = Path(sys.executable).with_name("MLA-Select.exe")
    return await asyncio.create_subprocess_exec(
        str(helper), *args, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs,
    )


async def select_image(destination, clock):
    from app.capture import select_image as select

    return await select(destination, clock, spawn=spawn_capture)


async def select_region():
    from app.capture import select_region as select

    return await select(spawn=spawn_capture)


async def serve(settings, listener, reopen, report, cancelled):
    import uvicorn
    from app.main import create_app

    if reopen is None:
        # Surface the original driver or library error in the local diagnostic log.
        from app.asr import WhisperDecoder
        decoder = WhisperDecoder(settings)
        app = create_app(settings, selector=select_image, region_selector=select_region,
                         decoder_factory=lambda _: decoder)
    else:
        app = create_app(settings, selector=select_image, region_selector=select_region)
    config = uvicorn.Config(
        app, host=HOST, port=PORT, log_config=None, access_log=False,
        loop="asyncio", http="h11", ws="websockets", lifespan="on",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    ready = False
    try:
        while not cancelled.is_set():
            if task.done():
                await task
                raise RuntimeError("本机服务启动失败，请检查数据目录权限后重试。")
            if server.started:
                health = app.state.runtime.health()
                if health.asr == "failed":
                    if reopen is None:
                        raise RuntimeError(health.error.message)
                    raise RuntimeError("GPU 解码失败。请检查 NVIDIA 驱动、可用显存与 CUDA 12 运行库。")
                if health.asr == "ready":
                    if reopen is None:
                        await asyncio.to_thread(check_endpoints, listener.getsockname()[1])
                        return
                    requested = kernel32.WaitForSingleObject(reopen, 0) == 0
                    if not ready or requested:
                        ready = True
                        report("ready")
            await asyncio.sleep(0.2)
    finally:
        server.should_exit = True
        await task


def launch(settings, reopen, report, cancelled, test_directory=None):
    from gpu_runtime import prepare_gpu
    from model_download import prepare_model

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((HOST, 0 if test_directory else PORT))
        except OSError as exc:
            raise RuntimeError(f"本机端口 {PORT} 已被占用，请先退出旧版服务再重试。") from exc
        report("正在检查 NVIDIA 驱动及运行库…")
        settings = prepare_gpu(settings, report, cancelled)
        if cancelled.is_set():
            return
        prepare_model(settings.model_path, report, cancelled)
        if cancelled.is_set():
            return
        report("正在加载语音模型并进行 GPU 试解码…")
        if test_directory:
            from dataclasses import replace
            settings = replace(settings, data_dir=Path(test_directory))
        asyncio.run(serve(settings, listener, reopen, report, cancelled))


def check_endpoints(port):
    client = build_opener(ProxyHandler({}))
    # Diagnostics bind an ephemeral loopback port. The Host policy still expects the application origin.
    def get(path):
        request = Request(f"http://{HOST}:{port}{path}", headers={"Host": f"{HOST}:{PORT}"})
        return client.open(request, timeout=10)

    with get("/") as response:
        if b'id="root"' not in response.read():
            raise RuntimeError("前端资源错误")
    with get("/api/v1/health") as response:
        health = json.load(response)
        if health["asr"] != "ready" or health["device"] != "cuda":
            raise RuntimeError("语音模型未就绪")


def diagnose():
    """Run the installed service without opening a browser or accessing course records."""
    import tempfile
    import traceback

    cancelled = Event()
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    log = settings.data_dir / "startup-check.txt"

    with tempfile.TemporaryDirectory() as scratch:
        try:
            launch(settings, None, lambda *args: None, cancelled, scratch)
        except Exception:
            log.write_text(traceback.format_exc(), encoding="utf-8")
            return 1
    log.write_text("OK - CUDA FP16, HTTP, frontend, SQLite", encoding="utf-8")
    return 0


def main():
    from desktop_ui import run_ui

    reopen = kernel32.CreateEventW(None, False, False, REOPEN)
    mutex = kernel32.CreateMutexW(None, False, MUTEX)
    exists = ctypes.get_last_error() == 183
    try:
        if not mutex or not reopen:
            raise ctypes.WinError()
        if exists:
            kernel32.SetEvent(reopen)
            return
        settings = Settings.from_env()
        version = Path(__file__).with_name("version.txt").read_text(encoding="utf-8").strip()
        run_ui(
            lambda report, cancelled: launch(settings, reopen, report, cancelled),
            settings.data_dir,
            version,
        )
    finally:
        kernel32.CloseHandle(mutex)
        kernel32.CloseHandle(reopen)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(diagnose())
    main()
