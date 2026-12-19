import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Protocol

from jsonschema import Draft202012Validator, ValidationError

from app.config import AGENT_PROBE_TIMEOUT_S, REPO_ROOT
from app.models import Agent, AgentRequest, AgentStatus, Analysis, Choice, Problem, Synthesis
from .process import resolve_cli, run_cli

LABELS = {
    "codex": "Codex", "claude": "Claude", "qwen": "Qwen", "agy": "Antigravity", "paseo": "Paseo",
}
_REQUIRED_FLAGS = (
    "--ephemeral", "--skip-git-repo-check", "--sandbox", "--ignore-user-config",
    "--disable", "--output-schema", "--output-last-message", "--image", "--config",
)
_EXEC = (
    "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
    "--ignore-user-config", "--disable", "shell_tool", "--disable", "plugins",
    "-c", 'web_search="disabled"', "--output-schema", "schema.json", "-o", "result.json",
)


class AgentError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.problem = Problem(code=code, message=message, retryable=retryable)


class PaseoBridge(Protocol):
    async def list_providers(self) -> list[Agent]: ...

    async def invoke(self, provider_id: str, request: AgentRequest) -> Analysis | Synthesis: ...


@dataclass(frozen=True, slots=True)
class AgentEntry:
    agent: Agent
    command: tuple[str, ...] | None = None


def _check_output(value: object, request: AgentRequest) -> Analysis | Synthesis:
    if request.task == "synthesis":
        if isinstance(value, Synthesis):
            synthesis = value
            value = synthesis.model_dump()
            if synthesis.invalid_flowchart:
                value["flowchart_mermaid"] = None
        if not isinstance(value, dict) or value.keys() != Synthesis.model_fields.keys():
            raise ValueError("汇总结果须提供约定的六个字段")
        return Synthesis.model_validate(value)
    analysis = Analysis.model_validate(value)
    analysis.check_evidence(request.context)
    for formula in analysis.formulas:
        latex = formula.latex.strip()
        if latex.startswith(("$", "\\(", "\\[")) or latex.endswith(("$", "\\)", "\\]")):
            raise ValueError("公式必须使用裸 LaTeX")
    return analysis


class AgentRegistry:
    def __init__(self, prompts: Path = REPO_ROOT / "prompts", bridge: PaseoBridge | None = None,
                 runner=run_cli, resolver=resolve_cli):
        self._prompts = prompts
        self._bridge = bridge
        self._run = runner
        self._resolve = resolver
        self._agents: dict[str, AgentEntry] = {}
        self._refreshed = 0.0
        self._lock = asyncio.Lock()

    async def _probe(self, name: str, label: str) -> AgentEntry:
        command = self._resolve(name)
        status = AgentStatus.MISSING
        version = None
        capabilities = []
        reason = "未发现本机 CLI"
        if command is not None:
            status = AgentStatus.DETECTED
            reason = "已发现 CLI，当前版本仅提供探测"
            try:
                async with asyncio.timeout(AGENT_PROBE_TIMEOUT_S):
                    result = await self._run((*command, "--version"), timeout=AGENT_PROBE_TIMEOUT_S)
                    if result.code == 0:
                        match = re.search(rb"\b[0-9]+\.[0-9]+\.[0-9]+(?:[-+][\w.-]+)?", result.stdout)
                        if match:
                            version = match[0].decode("ascii")
                    if name == "codex" and result.code == 0:
                        help_result = await self._run((*command, "exec", "--help"), timeout=AGENT_PROBE_TIMEOUT_S)
                        if help_result.code == 0 and all(
                            flag.encode() in help_result.stdout for flag in _REQUIRED_FLAGS
                        ):
                            status = AgentStatus.READY
                            capabilities = ["image", "json", "synthesis"]
                            reason = None
                        else:
                            reason = "Codex 缺少所需的附图、结构化输出或隔离参数"
            except (OSError, TimeoutError):
                status = AgentStatus.UNAVAILABLE
                reason = "CLI 探测超时或启动失败"
        elif shutil.which(name) or (name == "paseo" and (Path.home() / ".paseo").is_dir()):
            status = AgentStatus.DETECTED
            reason = "已发现安装线索，未验证调用入口"
        return AgentEntry(Agent(
            id=name, label=label, status=status, version=version, capabilities=capabilities, reason=reason,
        ), command)

    async def _paseo(self) -> list[AgentEntry]:
        if self._bridge is None:
            return []
        try:
            providers = await asyncio.wait_for(self._bridge.list_providers(), AGENT_PROBE_TIMEOUT_S)
        except Exception:
            return []
        return [
            AgentEntry(agent.model_copy(update={"id": f"paseo/{agent.id}"}))
            for agent in providers if re.fullmatch(r"[A-Za-z0-9._-]+", agent.id)
        ]

    async def probe(self, refresh: bool = False) -> list[Agent]:
        async with self._lock:
            if refresh or not self._agents or monotonic() - self._refreshed > 30:
                builtin = await asyncio.gather(*(self._probe(name, label) for name, label in LABELS.items()))
                self._agents = {entry.agent.id: entry for entry in [*builtin, *(await self._paseo())]}
                self._refreshed = monotonic()
            return [entry.agent for entry in self._agents.values()]

    async def eligible(self, choice: Choice, synthesis: bool = False) -> bool:
        required = {"synthesis", "json"} if synthesis else {"image", "json"}
        return any(
            agent.id == choice.id and agent.status == AgentStatus.READY and required <= set(agent.capabilities)
            for agent in await self.probe()
        )

    async def invoke(self, choice: Choice, request: AgentRequest) -> Analysis | Synthesis:
        synthesis = request.task == "synthesis"
        if not choice.allow_send or not await self.eligible(choice, synthesis):
            raise AgentError("AGENT_UNAVAILABLE", "所选 Agent 不可用，请刷新后重选。")
        try:
            if choice.id.startswith("paseo/") and self._bridge is not None:
                result = await asyncio.wait_for(
                    self._bridge.invoke(choice.id.removeprefix("paseo/"), request), request.timeout_ms / 1000,
                )
                return _check_output(result if synthesis else result.model_dump(mode="json"), request)
            entry = self._agents[choice.id]
            if choice.id != "codex" or entry.command is None:
                raise AgentError("AGENT_UNAVAILABLE", "当前 Agent 尚无可用调用入口。")
            return await self._codex(entry.command, request)
        except TimeoutError as exc:
            raise AgentError("AGENT_TIMEOUT", "Agent 响应超时，可手动重试。") from exc
        except (ValidationError, ValueError, TypeError, AttributeError) as exc:
            raise AgentError("AGENT_SCHEMA", "Agent 返回的解析结果不符合数据契约。") from exc
        except OSError as exc:
            raise AgentError("AGENT_EXIT", "Agent 调用失败，请检查本机 CLI。") from exc

    async def _codex(self, command: tuple[str, ...], request: AgentRequest) -> Analysis | Synthesis:
        screenshot = request.task == "screenshot"
        prompt_name = "screenshot_analysis.md" if screenshot else "note_synthesis.md"
        prompt = (self._prompts / prompt_name).read_text(encoding="utf-8")
        schema = (
            json.loads((self._prompts / "screenshot_schema.json").read_text(encoding="utf-8"))
            if screenshot else Synthesis.model_json_schema()
        )
        if not screenshot:
            schema["required"] = list(schema["properties"])
            schema["properties"]["flowchart_mermaid"].pop("default")
        with TemporaryDirectory(prefix="mla-codex-") as folder:
            directory = Path(folder)
            (directory / "schema.json").write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
            args = (*command, *_EXEC)
            payload = request.model_dump(mode="json")
            if screenshot:
                image = Path(request.image_path)
                shutil.copyfile(image, directory / "image.png")
                payload["image_path"] = "image.png"
                args = (*args, "-i", "image.png")
            data = (prompt + "\n\n" + json.dumps(payload, ensure_ascii=False)).encode("utf-8")
            result = await self._run((*args, "-"), cwd=directory, data=data, timeout=request.timeout_ms / 1000)
            if result.code != 0:
                logs = result.stderr.lower()
                if any(reason in logs for reason in (b"401", b"not authenticated", b"authentication", b"codex login")):
                    raise AgentError("AGENT_AUTH", "请在本机登录 Codex 后手动重试。")
                raise AgentError("AGENT_EXIT", "Codex 调用未成功，请检查本机 CLI 与配置。")
            output = directory / "result.json"
            if not output.is_file() or output.stat().st_size > 1024 * 1024:
                raise AgentError("AGENT_SCHEMA", "Codex 未返回有效的结构化结果。")
            value = json.loads(output.read_text(encoding="utf-8"))
            if screenshot:
                Draft202012Validator(schema).validate(value)
            return _check_output(value, request)
