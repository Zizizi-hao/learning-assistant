import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess

NPM_ENTRIES = {
    "codex": "@openai/codex/bin/codex.js",
    "claude": "@anthropic-ai/claude-code/cli.js",
    "qwen": "@qwen-code/qwen-code/dist/cli.js",
    "lark-cli": "@larksuite/cli/scripts/run.js",
}


def resolve_cli(name: str) -> tuple[str, ...] | None:
    native = shutil.which(f"{name}.exe")
    if native:
        return (str(Path(native).resolve()),)
    node = shutil.which("node.exe")
    entry = NPM_ENTRIES.get(name)
    if not node or not entry:
        return None
    appdata = os.environ.get("APPDATA")
    shim = shutil.which(f"{name}.cmd")
    roots = [Path(node).parent]
    if shim:
        roots.insert(0, Path(shim).parent)
    if appdata:
        roots.append(Path(appdata) / "npm")
    for root in dict.fromkeys(roots):
        script = (root / "node_modules" / entry).resolve()
        if script.is_file():
            return (str(Path(node).resolve()), str(script))
    return None


@dataclass(frozen=True, slots=True)
class CommandResult:
    code: int
    stdout: bytes
    stderr: bytes


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            killer = await asyncio.create_subprocess_exec(
                str(taskkill), "/PID", str(process.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await killer.wait()
        except OSError:
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def run_cli(
    command: tuple[str, ...], *, cwd: Path | None = None, data: bytes | None = None, timeout: float,
) -> CommandResult:
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options,
    )
    communication = asyncio.create_task(process.communicate(data))
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout)
    except (TimeoutError, asyncio.CancelledError):
        await _terminate(process)
        await asyncio.gather(communication, return_exceptions=True)
        raise
    return CommandResult(process.returncode, stdout, stderr)
