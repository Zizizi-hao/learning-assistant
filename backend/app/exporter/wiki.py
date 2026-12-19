import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from app.agents.process import resolve_cli, run_cli
from app.models import CaptureState, NoteState, Problem, SessionState, Sync, SyncState, Target
from app.storage import Store, Transaction, WikiTargetRecord
from .docxxml import DocxXML, render_docx
from .notes import NoteExporter

_TOKEN = re.compile(r"[A-Za-z0-9]{1,128}")
_SPACE = re.compile(r"[0-9]{1,30}")
_ACTIVE_CAPTURES = (CaptureState.SELECTING, CaptureState.WAITING_CONTEXT, CaptureState.ANALYZING)
_ACTIVE_SYNCS = (SyncState.QUEUED, SyncState.CREATING, SyncState.VERIFYING)
_MANUAL_CHECK = "缺少同次创建回执的可信文档链接，请在飞书中人工核对。"


class WikiError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.problem = Problem(code=code, message=message, retryable=retryable)


def _token(value: object) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise WikiError("WIKI_INVALID", "请提供有效的飞书节点标识。", False)
    return value


def _space(value: object) -> str:
    if not isinstance(value, str) or not _SPACE.fullmatch(value):
        raise WikiError("WIKI_INVALID", "飞书空间编号应为十进制字符串。", False)
    return str(int(value))


def _link(value: object, *kinds: str) -> str:
    if not isinstance(value, str) or any(char.isspace() for char in value):
        raise WikiError("WIKI_INVALID", "请提供有效的飞书 HTTPS 链接。", False)
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            url.scheme != "https" or url.username is not None or url.password is not None
            or url.port is not None or "?" in value or "#" in value
            or not any(host == root or host.endswith("." + root) for root in ("feishu.cn", "larksuite.com"))
            or not re.fullmatch(rf"/(?:{'|'.join(kinds)})/[A-Za-z0-9]{{1,128}}/?", url.path)
        ):
            raise ValueError
    except ValueError as exc:
        raise WikiError("WIKI_INVALID", "请提供有效的飞书 HTTPS 链接。", False) from exc
    return value


def parent_token(value: str) -> str:
    if _TOKEN.fullmatch(value):
        return value
    return urlsplit(_link(value, "wiki")).path.rstrip("/").rsplit("/", 1)[1]


def _object(blob: bytes) -> dict:
    try:
        value = json.loads(blob)
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _whiteboard_receipt(blocks: object) -> str | None:
    if not isinstance(blocks, list):
        return None
    boards = [block for block in blocks if isinstance(block, dict) and block.get("block_type") == "whiteboard"]
    if not boards:
        return None
    token = boards[0].get("block_token")
    return token if len(boards) == 1 and isinstance(token, str) and token.strip() else ""


class WikiClient:
    def __init__(self, runner=run_cli, resolver=resolve_cli):
        self._run = runner
        self._resolve = resolver

    @property
    def available(self) -> bool:
        return self._resolve("lark-cli") is not None

    async def _call(self, *args: str, directory: Path | None = None, data: bytes | None = None,
                    timeout: float = 30) -> dict:
        command = self._resolve("lark-cli")
        if command is None:
            raise WikiError("WIKI_UNAVAILABLE", "未发现可调用的飞书 CLI。")
        try:
            result = await self._run((*command, *args), cwd=directory, data=data, timeout=timeout)
        except TimeoutError as exc:
            raise WikiError("WIKI_UNCERTAIN", "飞书请求超时，请回查同步结果。") from exc
        except OSError as exc:
            raise WikiError("WIKI_UNAVAILABLE", "无法启动本机飞书 CLI。") from exc
        response = _object(result.stdout)
        if result.code == 0 and response.get("ok") is True and isinstance(response.get("data"), dict):
            return response["data"]
        if result.code == 10:
            raise WikiError("CONFIRMATION_REQUIRED", "飞书要求额外确认，请在飞书中核对操作。", False)
        envelope = _object(result.stderr) or response
        error = envelope.get("error")
        if isinstance(error, dict):
            category = " ".join(str(error.get(key, "")).lower() for key in ("type", "subtype"))
            code = str(error.get("code", ""))
            if code in ("131006", "99991672") or "permission_denied" in category:
                raise WikiError("WIKI_DENIED", "当前飞书用户没有目标节点的操作权限。")
            if any(item in category for item in ("authorization", "authentication", "missing_scope")):
                raise WikiError("WIKI_AUTH", "请确认飞书 CLI 已登录且用户授权有效。")
            if code in ("131001", "131005", "131012", "131013", "131016") or any(
                item in category for item in ("invalid", "validation", "not_found")
            ):
                raise WikiError("WIKI_INVALID", "飞书拒绝了目标或文档参数，请核对后重试。")
        raise WikiError("WIKI_UNCERTAIN", "无法确认飞书操作结果，请回查已有文档。")

    async def node(self, token_or_url: str) -> dict:
        return await self._call("wiki", "+node-get", "--node-token", token_or_url, "--as", "user", "--format", "json")

    async def resolve(self, parent: str, space_id: str | None = None) -> tuple[str, str, str]:
        token = parent_token(parent)
        requested_space = _space(space_id) if space_id is not None else None
        result = await self.node(token)
        resolved_space = _space(result.get("space_id"))
        resolved_token = _token(result.get("node_token"))
        name = result.get("title")
        if requested_space is not None and resolved_space != requested_space:
            raise WikiError("WIKI_INVALID", "目标节点与指定空间不一致。", False)
        if not isinstance(name, str) or not name or resolved_token != token:
            raise WikiError("WIKI_INVALID", "请使用飞书 Wiki 父节点链接或节点标识。", False)
        return resolved_space, resolved_token, name

    async def create(
        self, target: WikiTargetRecord, directory: Path, document: DocxXML,
    ) -> tuple[str | None, str | None, bool, str | None]:
        result = await self._call(
            "docs", "+create", "--as", "user", "--parent-token", target.node_token,
            "--doc-format", "xml", "--content", "-", directory=directory,
            data=document.content.encode("utf-8"), timeout=120,
        )
        meta = result.get("document")
        if not isinstance(meta, dict):
            raise WikiError("WIKI_UNCERTAIN", "飞书返回的文档信息不完整，请回查。")
        try:
            document_id = _token(meta.get("document_id"))
        except WikiError:
            document_id = None
        try:
            url = _link(meta.get("url"), "docx", "wiki")
        except WikiError:
            url = None
        if document_id is None and url is None:
            raise WikiError("WIKI_UNCERTAIN", _MANUAL_CHECK)
        return document_id, url, bool(result.get("warnings")), _whiteboard_receipt(meta.get("new_blocks"))

    async def verify(
        self, target: WikiTargetRecord, reference: str, document_id: str | None, expected: DocxXML,
        whiteboard_token: str | None = None,
    ) -> str | None:
        reference = _link(reference, "docx", "wiki")
        node = await self.node(reference)
        candidate = _token(node.get("obj_token"))
        if (
            _space(node.get("space_id")) != target.space_id or node.get("parent_node_token") != target.node_token
            or (document_id is not None and candidate != document_id) or node.get("title") != expected.title
        ):
            return None
        data = await self._call(
            "docs", "+fetch", "--as", "user", "--doc", reference, "--doc-format", "xml", "--detail", "full",
        )
        document = data.get("document")
        if (
            isinstance(document, dict) and document.get("document_id") == candidate
            and isinstance(document.get("content"), str) and expected.matches(document["content"], whiteboard_token)
        ):
            return candidate
        return None


@dataclass(frozen=True, slots=True)
class SyncAction:
    sync: Sync
    status: int
    launch: bool
    verify_only: bool


class WikiSync:
    def __init__(self, store: Store, exporter: NoteExporter, client: WikiClient):
        self.store, self.exporter, self.client = store, exporter, client
        self._lock = asyncio.Lock()

    async def set_target(self, parent: str, space_id: str | None) -> Target:
        resolved = await self.client.resolve(parent, space_id)
        return await self.store.write(lambda tx: tx.set_target(*resolved))

    @staticmethod
    def prepare(tx: Transaction, sid: str, target_id: str, note_hash: str) -> SyncAction:
        snapshot = tx.snapshot(sid)
        if snapshot is None:
            raise WikiError("NOT_FOUND", "课程不存在。", False)
        target = tx.target()
        if target is None or target.target.id != target_id:
            raise WikiError("TARGET_CHANGED", "飞书目标已变化，请核对后重试。")
        if snapshot.note.hash != note_hash or snapshot.note.state in (NoteState.STALE, NoteState.IDLE):
            raise WikiError("NOTE_STALE", "笔记版本已更新，请重新选择同步。")
        if snapshot.note.state != NoteState.READY:
            raise WikiError("STATE_CONFLICT", "请等待笔记生成完成后同步。")
        previous = tx.sync_for(sid, target_id, note_hash)
        if previous is not None and previous.state == SyncState.SUCCEEDED:
            return SyncAction(previous, 200, False, False)
        if previous is not None and previous.state in _ACTIVE_SYNCS:
            return SyncAction(previous, 202, False, False)
        if (
            snapshot.session.state not in (SessionState.ENDED, SessionState.INTERRUPTED)
            or any(item.state in _ACTIVE_CAPTURES for item in snapshot.captures)
            or any(item.state in _ACTIVE_SYNCS for item in snapshot.syncs)
        ):
            raise WikiError("STATE_CONFLICT", "课程正在处理其他任务，请稍后同步。")
        verify_only = previous is not None and previous.state in (SyncState.PARTIAL, SyncState.UNKNOWN)
        if verify_only and tx.sync_create_url(sid, previous.id) is None:
            return SyncAction(previous, 202, False, True)
        if previous:
            sync = previous.model_copy(update={
                "state": SyncState.VERIFYING if verify_only else SyncState.QUEUED, "error": None,
            })
        else:
            sync = Sync(
                id=str(uuid4()), target_id=target_id, note_hash=note_hash, state=SyncState.QUEUED,
                url=None, error=None,
            )
        tx.put_sync(sid, sync, snapshot.elapsed_ms)
        return SyncAction(sync, 202, True, verify_only)

    async def execute(self, sid: str, action: SyncAction) -> None:
        if not action.launch:
            return
        async with self._lock:
            sync = action.sync
            snapshot, target = self.store.read(lambda rd: (rd.snapshot(sid), rd.target(sync.target_id)))
            if snapshot is None or target is None:
                return
            at_ms = snapshot.elapsed_ms
            (document_id, warning, whiteboard_token), create_url = self.store.read(
                lambda rd: (rd.sync_receipt(sid, sync.id), rd.sync_create_url(sid, sync.id)),
            )
            creating = False
            try:
                try:
                    note = await asyncio.to_thread(self.exporter.read, sid, sync.note_hash)
                    expected = await asyncio.to_thread(render_docx, note.document, note.directory)
                except (OSError, ValueError) as exc:
                    raise WikiError("NOTE_STALE", "本地笔记校验失败，请重新生成。") from exc
                if not action.verify_only:
                    current = self.store.read(lambda rd: rd.target())
                    if current is None or current.target.id != target.target.id:
                        raise WikiError("TARGET_CHANGED", "飞书同步目标已变化，请重新确认。")
                    await self.client.resolve(target.node_token, target.space_id)
                    sync = sync.model_copy(update={"state": SyncState.CREATING})
                    await self.store.write(lambda tx: tx.put_sync(sid, sync, at_ms))
                    creating = True
                    document_id, create_url, warning, whiteboard_token = await self.client.create(
                        target, note.directory, expected,
                    )
                    sync = sync.model_copy(update={"state": SyncState.VERIFYING, "url": create_url})
                    await self.store.write(lambda tx: tx.put_sync(
                        sid, sync, at_ms, document_id=document_id, create_url=create_url,
                        create_warnings=warning, whiteboard_token=whiteboard_token,
                    ))
                if create_url is None:
                    raise WikiError("WIKI_UNCERTAIN", _MANUAL_CHECK, False)
                matched_id = await self.client.verify(target, create_url, document_id, expected, whiteboard_token)
                partial = matched_id is None or warning or bool(expected.warnings)
                error = Problem(
                    code="WIKI_PARTIAL", message="图文内容存在缺失或降级，请核对文档显示。", retryable=True,
                ) if partial else None
                if not partial and document_id is None:
                    document_id = matched_id
                sync = sync.model_copy(update={"state": SyncState.PARTIAL if partial else SyncState.SUCCEEDED, "error": error})
            except WikiError as exc:
                if (creating or action.verify_only) and exc.problem.code == "WIKI_UNCERTAIN":
                    state = SyncState.UNKNOWN
                elif document_id or create_url:
                    state = SyncState.PARTIAL
                else:
                    state = SyncState.FAILED
                problem = exc.problem
                if state == SyncState.UNKNOWN and create_url is None:
                    problem = Problem(code="WIKI_UNCERTAIN", message=_MANUAL_CHECK, retryable=False)
                sync = sync.model_copy(update={"state": state, "error": problem})
            await self.store.write(lambda tx: tx.put_sync(sid, sync, at_ms, document_id=document_id))
