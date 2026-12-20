import asyncio
import re
import sqlite3

from fastapi import APIRouter, FastAPI, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.websockets import WebSocketDisconnect

from app.audio import AudioUnavailable
from app.config import API_PREFIX
from app.exporter import WikiError
from app.models import ID, Resource
from .contracts import (
    APIError, AcceptCapture, Analyze, AutoCaptureRequest, Empty, Generate, Patch, StartRequest, SyncRequest, TargetRequest,
    not_found, problem_response,
)
from .runtime import Runtime

api = APIRouter(prefix=API_PREFIX)


def runtime(request: Request | WebSocket) -> Runtime:
    return request.app.state.runtime


async def _write(request: Request, payload: Resource, operation):
    keys = request.headers.getlist("idempotency-key")
    result = await runtime(request).idempotency.run(
        keys[0] if len(keys) == 1 else None, request.method, request.url.path,
        payload.model_dump(mode="json", exclude_unset=isinstance(payload, Patch)), operation,
    )
    return JSONResponse(result.body, status_code=result.status)


@api.get("/health")
def health(request: Request):
    return runtime(request).health()


@api.get("/audio/devices")
def devices(request: Request):
    return {"devices": runtime(request).devices.list()}


@api.get("/agents")
async def agents(request: Request, refresh: bool = False):
    return {"agents": await runtime(request).agents.probe(refresh)}


@api.get("/wiki-target")
def wiki_target(request: Request):
    record = runtime(request).store.read(lambda rd: rd.target())
    return {"target": record.target if record is not None else None}


@api.get("/auto-capture")
def auto_capture(request: Request):
    return runtime(request).auto_capture


@api.put("/auto-capture")
async def configure_auto(request: Request, body: AutoCaptureRequest):
    return await _write(request, body, lambda accept: runtime(request).configure_auto(body.enabled, accept))


@api.post("/auto-capture/select")
async def choose_region(request: Request, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).choose_region(accept))


@api.post("/auto-capture/clear")
async def clear_region(request: Request, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).clear_region(accept))


@api.put("/wiki-target")
async def set_wiki_target(request: Request, body: TargetRequest):
    return await _write(request, body, lambda accept: runtime(request).set_target(body, accept))


@api.get("/sessions")
def sessions(request: Request):
    return {"sessions": runtime(request).store.read(lambda rd: rd.sessions())}


@api.post("/sessions")
async def start(request: Request, body: StartRequest):
    return await _write(request, body, lambda accept: runtime(request).begin(body, accept))


@api.get("/sessions/{sid}")
def snapshot(request: Request, sid: ID):
    return runtime(request).snapshot(sid)


@api.patch("/sessions/{sid}")
async def patch(request: Request, sid: ID, body: Patch):
    return await _write(request, body, lambda accept: runtime(request).patch(sid, body, accept))


@api.post("/sessions/{sid}/stop")
async def stop(request: Request, sid: ID, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).stop(sid, accept))


@api.post("/sessions/{sid}/captures")
async def select_capture(request: Request, sid: ID, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).capture(sid, accept))


@api.post("/sessions/{sid}/captures/dismiss-candidates")
async def dismiss_candidates(request: Request, sid: ID, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).dismiss_candidates(sid, accept))


@api.get("/sessions/{sid}/captures/{cid}")
def capture(request: Request, sid: ID, cid: ID):
    item = runtime(request).store.read(lambda rd: rd.capture(sid, cid))
    if item is None:
        raise not_found()
    return item


@api.get("/sessions/{sid}/captures/{cid}/image")
def image(request: Request, sid: ID, cid: ID):
    path = runtime(request).image(sid, cid)
    return FileResponse(path, media_type="image/png")


@api.post("/sessions/{sid}/captures/{cid}/analyze")
async def analyze(request: Request, sid: ID, cid: ID, body: Analyze):
    return await _write(request, body, lambda accept: runtime(request).analyze(sid, cid, body, accept))


@api.post("/sessions/{sid}/captures/{cid}/accept")
async def accept_capture(request: Request, sid: ID, cid: ID, body: AcceptCapture):
    return await _write(request, body, lambda accept: runtime(request).accept_capture(sid, cid, body.agent, accept))


@api.post("/sessions/{sid}/captures/{cid}/dismiss")
async def dismiss_capture(request: Request, sid: ID, cid: ID, body: Empty):
    return await _write(request, body, lambda accept: runtime(request).dismiss_candidates(sid, accept, cid))


@api.get("/sessions/{sid}/note")
def note(request: Request, sid: ID):
    entry = runtime(request).store.read(lambda rd: rd.note(sid))
    if entry is None:
        raise not_found()
    return entry


@api.post("/sessions/{sid}/note")
async def generate(request: Request, sid: ID, body: Generate):
    return await _write(request, body, lambda accept: runtime(request).generate(sid, body, accept))


@api.get("/sessions/{sid}/note.md")
def markdown(request: Request, sid: ID):
    saved = runtime(request).saved_note(sid)
    return Response(saved.markdown, media_type="text/markdown", headers={
        "Content-Disposition": 'attachment; filename="note.md"',
    })


@api.get("/sessions/{sid}/note.zip")
def archive(request: Request, sid: ID):
    saved = runtime(request).saved_note(sid)
    return Response(saved.zip_bytes(), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="note.zip"',
    })


@api.post("/sessions/{sid}/syncs")
async def sync(request: Request, sid: ID, body: SyncRequest):
    return await _write(request, body, lambda accept: runtime(request).sync(sid, body, accept))


@api.get("/sessions/{sid}/syncs/{sync_id}")
def sync_status(request: Request, sid: ID, sync_id: ID):
    response = runtime(request).store.read(lambda rd: rd.sync(sid, sync_id))
    if response is None:
        raise not_found()
    return response


@api.websocket("/sessions/{sid}/events")
async def events(socket: WebSocket, sid: str):
    backend = runtime(socket)
    sid = sid.lower()
    await socket.accept()
    latest = backend.store.read(lambda rd: rd.seq(sid))
    if latest is None:
        await socket.close(4404)
        return
    cursors = socket.query_params.getlist("after")
    if len(cursors) != 1 or not re.fullmatch(r"[0-9]{1,19}", cursors[0]):
        await socket.close(4409)
        return
    cursor = int(cursors[0])
    if cursor > latest:
        await socket.close(4409)
        return
    channel = backend.subscribe(sid)
    inbound = asyncio.create_task(socket.receive())
    try:
        while not inbound.done():
            batch = backend.store.read(lambda rd: rd.events_after(sid, cursor))
            for event in batch:
                if event.seq != cursor + 1:
                    await socket.close(4409)
                    return
                await socket.send_text(event.model_dump_json())
                cursor = event.seq
            if cursor < latest and not batch:
                await socket.close(4409)
                return
            if len(batch) == 256:
                continue
            while not channel.empty():
                await socket.send_text(channel.get_nowait().model_dump_json())
            await asyncio.wait({inbound}, timeout=0.05)
        if inbound.result()["type"] == "websocket.receive":
            await socket.close(1008)
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        backend.unsubscribe(sid, channel)
        inbound.cancel()
        await asyncio.gather(inbound, return_exceptions=True)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(APIError)
    async def api_error(_, error):
        return problem_response(error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_, error):
        return problem_response(APIError(422, "INVALID_INPUT", "请求字段无效，请核对必填项与取值。"))

    @app.exception_handler(AudioUnavailable)
    async def audio_error(_, error):
        return problem_response(APIError(503, "AUDIO_UNAVAILABLE", str(error), True))

    @app.exception_handler(WikiError)
    async def wiki_error(_, error):
        problem = error.problem
        if problem.code == "WIKI_INVALID":
            status, code = 422, "INVALID_INPUT"
        elif problem.code in ("TARGET_CHANGED", "NOTE_STALE", "STATE_CONFLICT", "CONFIRMATION_REQUIRED"):
            status, code = 409, problem.code
        elif problem.code == "NOT_FOUND":
            status, code = 404, problem.code
        else:
            status, code = 503, "WIKI_UNAVAILABLE"
        return problem_response(APIError(status, code, problem.message, problem.retryable))

    @app.exception_handler(sqlite3.Error)
    async def storage_error(_, error):
        return problem_response(APIError(500, "STORAGE_ERROR", "存储操作失败，请检查本地数据目录。", True))

    @app.exception_handler(HTTPException)
    async def http_error(_, error):
        if error.status_code == 404:
            return problem_response(not_found())
        return problem_response(APIError(error.status_code, "INVALID_INPUT", "此路径不支持该请求。"))

    @app.exception_handler(Exception)
    async def internal_error(_, error):
        return problem_response(APIError(500, "INTERNAL", "服务暂时无法完成此操作。", True))
