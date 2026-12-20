import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile

from app.audio.frames import LessonClock
from app.config import SELECT_TIMEOUT_S
from app.models import Capture, Context, Region
from app.storage import Reader


class SelectionError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SelectedImage:
    at_ms: int
    width: int
    height: int


async def select_region(*, timeout: float = SELECT_TIMEOUT_S, spawn=asyncio.create_subprocess_exec) -> Region | None:
    process = await spawn(sys.executable, "-m", "app.capture.selector", "--region", str(timeout),
                          stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout + 1)
        except TimeoutError:
            return None
        if process.returncode != 0:
            raise SelectionError("无法框选监视区域")
        response = json.loads(output)
        if response == {"state": "cancelled"}:
            return None
        if response["state"] != "selected":
            raise SelectionError("框选进程未返回监视区域")
        return Region.model_validate(response["region"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SelectionError("无法读取监视区域") from exc
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def select_image(
    destination: Path, clock: LessonClock, *, timeout: float = SELECT_TIMEOUT_S,
    spawn=asyncio.create_subprocess_exec,
) -> SelectedImage | None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".selection-") as scratch:
        draft = Path(scratch) / "selection.png"
        process = await spawn(
            sys.executable, "-m", "app.capture.selector", str(draft), str(timeout),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            try:
                output, _ = await asyncio.wait_for(process.communicate(), timeout + 1)
            except TimeoutError:
                return None
            if process.returncode != 0:
                raise SelectionError("无法获取虚拟桌面截图")
            response = json.loads(output)
            if response == {"state": "cancelled"}:
                return None
            if response["state"] != "saved" or not draft.is_file():
                raise SelectionError("框选进程未返回截图")
            position, width, height = (response[key] for key in ("captured_ns", "width", "height"))
            if any(type(value) is not int or value <= 0 for value in (position, width, height)):
                raise SelectionError("框选进程返回无效尺寸")
            os.replace(draft, destination)
            return SelectedImage(clock.at(position), width, height)
        except (KeyError, TypeError, ValueError) as exc:
            raise SelectionError("无法读取框选结果") from exc
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()


def context_bounds(at_ms: int, before_ms: int, after_ms: int, end_ms: int | None) -> tuple[int, int]:
    left = max(0, at_ms - before_ms)
    right = at_ms + after_ms
    if end_ms is not None:
        right = min(right, end_ms)
    return min(left, right), right


def context_for(
    storage: Reader, sid: str, capture: Capture, finalized_ms: int, end_ms: int | None,
) -> Context | None:
    if capture.context is not None:
        return capture.context
    if capture.at_ms is None:
        return None
    left, right = context_bounds(capture.at_ms, capture.window.before_ms, capture.window.after_ms, end_ms)
    if finalized_ms < right:
        return None
    return storage.context(sid, left, right)
