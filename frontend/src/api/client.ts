import type {
  AgentChoice,
  AutoCapture,
  Capture,
  Catalog,
  Choice,
  HealthReport,
  Note,
  PatchRequest,
  Problem,
  ServerEvent,
  Session,
  Snapshot,
  StartRequest,
  WikiSync,
  WikiTarget,
} from "./types"

const API_ROOT = "/api/v1"

export class ApiError extends Error {
  readonly problem: Problem
  readonly status: number

  constructor(problem: Problem, status: number) {
    super(problem.message)
    this.name = "ApiError"
    this.problem = problem
    this.status = status
  }
}

export function describeError(error: unknown): string {
  if (error instanceof ApiError) return error.problem.message
  return "操作没有完成，请稍后重试。"
}

function isProblem(value: unknown): value is Problem {
  if (typeof value !== "object" || value === null) return false
  const problem = value as { code?: unknown; message?: unknown; retryable?: unknown }
  return typeof problem.code === "string"
    && typeof problem.message === "string"
    && typeof problem.retryable === "boolean"
}

function readProblem(payload: unknown): Problem {
  if (typeof payload === "object" && payload !== null && "error" in payload) {
    const error = (payload as { error: unknown }).error
    if (isProblem(error)) return error
  }
  return { code: "INTERNAL", message: "服务没有返回可识别的结果。", retryable: true }
}

async function readProblemResponse(response: Response): Promise<Problem> {
  try {
    return readProblem(await response.json())
  } catch {
    return { code: "INTERNAL", message: "服务没有返回可识别的结果。", retryable: true }
  }
}

async function requestJson<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers = new Headers({ Accept: "application/json" })
  const init: RequestInit = { method, headers, cache: "no-store" }
  if (body !== undefined) {
    // 写请求带一次性幂等键，避免重复点击创建两堂课或两次同步。
    headers.set("Content-Type", "application/json")
    headers.set("Idempotency-Key", crypto.randomUUID())
    init.body = JSON.stringify(body)
  }
  const response = await fetch(`${API_ROOT}${path}`, init)
  if (!response.ok) throw new ApiError(await readProblemResponse(response), response.status)
  return (await response.json()) as T
}

export function fetchHealth(): Promise<HealthReport> {
  return requestJson("GET", "/health")
}

export function fetchDevices(): Promise<{ devices: Catalog["devices"] }> {
  return requestJson("GET", "/audio/devices")
}

export function fetchAgents(refresh: boolean): Promise<{ agents: Catalog["agents"] }> {
  const path = refresh ? "/agents?refresh=true" : "/agents"
  return requestJson("GET", path)
}

export function fetchWikiTarget(): Promise<{ target: WikiTarget | null }> {
  return requestJson("GET", "/wiki-target")
}

export function saveWikiTarget(parent: string, spaceId: string): Promise<{ target: WikiTarget }> {
  const body: { parent: string; space_id?: string } = { parent }
  if (spaceId) body.space_id = spaceId
  return requestJson("PUT", "/wiki-target", body)
}

export function fetchSessions(): Promise<{ sessions: Session[] }> {
  return requestJson("GET", "/sessions")
}

export function fetchAutoCapture(): Promise<AutoCapture> {
  return requestJson("GET", "/auto-capture")
}

export function selectMonitorRegion(): Promise<AutoCapture> {
  return requestJson("POST", "/auto-capture/select", {})
}

export function clearMonitorRegion(): Promise<AutoCapture> {
  return requestJson("POST", "/auto-capture/clear", {})
}

export function setAutoCaptureEnabled(enabled: boolean): Promise<AutoCapture> {
  return requestJson("PUT", "/auto-capture", { enabled })
}

export function createSession(body: StartRequest): Promise<Session> {
  return requestJson("POST", "/sessions", body)
}

export function fetchSnapshot(sessionId: string): Promise<Snapshot> {
  return requestJson("GET", `/sessions/${sessionId}`)
}

export function patchSession(sessionId: string, body: PatchRequest): Promise<Session> {
  return requestJson("PATCH", `/sessions/${sessionId}`, body)
}

export function createCapture(sessionId: string): Promise<Capture> {
  return requestJson("POST", `/sessions/${sessionId}/captures`, {})
}

export function retryCaptureAnalysis(
  sessionId: string,
  captureId: string,
  agent: AgentChoice,
): Promise<Capture> {
  return requestJson("POST", `/sessions/${sessionId}/captures/${captureId}/analyze`, { agent })
}

export function acceptCandidate(sessionId: string, captureId: string, agent: Choice): Promise<Capture> {
  return requestJson("POST", `/sessions/${sessionId}/captures/${captureId}/accept`, { agent })
}

export function dismissCandidate(sessionId: string, captureId: string): Promise<Capture> {
  return requestJson("POST", `/sessions/${sessionId}/captures/${captureId}/dismiss`, {})
}

export function dismissCandidates(sessionId: string): Promise<{ dismissed: number }> {
  return requestJson("POST", `/sessions/${sessionId}/captures/dismiss-candidates`, {})
}

export function stopSession(sessionId: string): Promise<Session> {
  return requestJson("POST", `/sessions/${sessionId}/stop`, {})
}

export function createNote(sessionId: string, agent: Choice): Promise<Note> {
  return requestJson("POST", `/sessions/${sessionId}/note`, { agent })
}

export function createSync(sessionId: string, targetId: string, noteHash: string): Promise<WikiSync> {
  return requestJson("POST", `/sessions/${sessionId}/syncs`, {
    target_id: targetId,
    note_hash: noteHash,
  })
}

export async function fetchNoteMarkdown(sessionId: string): Promise<string> {
  const response = await fetch(`${API_ROOT}/sessions/${sessionId}/note.md`, {
    headers: { Accept: "text/markdown" },
    cache: "no-store",
  })
  if (!response.ok) throw new ApiError(await readProblemResponse(response), response.status)
  return response.text()
}

export async function loadCatalog(): Promise<{ catalog: Catalog; problems: string[] }> {
  const [health, deviceList, agentList, targetResult] = await Promise.allSettled([
    fetchHealth(),
    fetchDevices(),
    fetchAgents(false),
    fetchWikiTarget(),
  ])
  const fields = [[health, "本机服务"], [deviceList, "音频设备"], [agentList, "Agent"], [targetResult, "飞书配置"]] as const
  return {
    catalog: {
      health: health.status === "fulfilled" ? health.value : null,
      devices: deviceList.status === "fulfilled" ? deviceList.value.devices : [],
      agents: agentList.status === "fulfilled" ? agentList.value.agents : [],
      target: targetResult.status === "fulfilled" ? targetResult.value.target : null,
    },
    problems: fields.flatMap(([result, label]) => result.status === "rejected" ? [`${label}：${describeError(result.reason)}`] : []),
  }
}

export function buildEventSocketUrl(sessionId: string, afterSequence: number): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:"
  const path = `${API_ROOT}/sessions/${sessionId}/events?after=${afterSequence}`
  return `${protocol}//${window.location.host}${path}`
}

export function isServerEvent(value: unknown): value is ServerEvent {
  if (typeof value !== "object" || value === null) return false
  const event = value as { session_id?: unknown; seq?: unknown; type?: unknown; at_ms?: unknown; data?: unknown }
  const sequenceIsValid = event.seq === null
    || (typeof event.seq === "number" && Number.isSafeInteger(event.seq) && event.seq > 0)
  return typeof event.session_id === "string"
    && sequenceIsValid
    && typeof event.type === "string"
    && typeof event.at_ms === "number"
    && typeof event.data === "object"
    && event.data !== null
}
