import type { Agent, AudioSelection, Capture, ContextWindow, Device, Session, StudyView, WikiSync, WikiTarget } from "../api/types"

export type LessonDraft = {
  title: string
  mode: AudioSelection["mode"]
  loopbackId: string
  microphoneId: string
  agentId: string
  beforeMs: number
  afterMs: number
}

export const emptyLessonDraft: LessonDraft = {
  title: "",
  mode: "mix",
  loopbackId: "",
  microphoneId: "",
  agentId: "",
  beforeMs: 30_000,
  afterMs: 15_000,
}

export function draftFromSession(session: Session): LessonDraft {
  return {
    title: session.title,
    mode: session.audio.mode,
    loopbackId: session.audio.loopback_id ?? "",
    microphoneId: session.audio.mic_id ?? "",
    agentId: session.agent?.id ?? "",
    beforeMs: session.window.before_ms,
    afterMs: session.window.after_ms,
  }
}

export function defaultDeviceId(devices: Device[], kind: Device["kind"]): string {
  const matched = devices.filter((device) => device.kind === kind)
  const preferred = matched.find((device) => device.default)
  return preferred?.id ?? matched[0]?.id ?? ""
}

export function normalizeTitle(title: string): string | null {
  const trimmed = title.trim()
  if (!trimmed || Array.from(trimmed).length > 120) return null
  return trimmed
}

export function buildWindow(beforeMs: number, afterMs: number): ContextWindow | null {
  if (!isMillisecond(beforeMs) || !isMillisecond(afterMs)) return null
  return { before_ms: beforeMs, after_ms: afterMs }
}

export function buildAudio(draft: LessonDraft): AudioSelection | null {
  if (draft.mode === "system" && draft.loopbackId) {
    return { mode: "system", loopback_id: draft.loopbackId, mic_id: null }
  }
  if (draft.mode === "mic" && draft.microphoneId) {
    return { mode: "mic", loopback_id: null, mic_id: draft.microphoneId }
  }
  if (draft.mode === "mix" && draft.loopbackId && draft.microphoneId) {
    return { mode: "mix", loopback_id: draft.loopbackId, mic_id: draft.microphoneId }
  }
  return null
}

export function buildChoice(agentId: string): Session["agent"] {
  if (!agentId) return null
  return { id: agentId, allow_send: true }
}

export function isScreenshotAgent(agent: Agent): boolean {
  return agent.status === "ready"
    && agent.capabilities.includes("image")
    && agent.capabilities.includes("json")
}

export function isSynthesisAgent(agent: Agent): boolean {
  return isScreenshotAgent(agent) && agent.capabilities.includes("synthesis")
}

export function validateAgentChoice(agentId: string, agents: Agent[]): string | null {
  if (!agentId) return null
  const agent = agents.find((item) => item.id === agentId)
  if (!agent) return "所选 Agent 不在本机探测结果中，请刷新。"
  if (!isScreenshotAgent(agent)) return agent.reason ?? "所选 Agent 还不能解析截图。"
  return null
}

export function isActiveSync(sync: WikiSync): boolean {
  return sync.state === "queued" || sync.state === "creating" || sync.state === "verifying"
}

export function canRetryCapture(view: StudyView, capture: Capture): boolean {
  if (view.session.state === "stopping") return false
  if (view.note.state === "generating") return false
  if (view.syncs.some(isActiveSync)) return false
  if (!capture.image_url && !capture.image_path) return false
  const retryable = capture.state === "failed" || capture.state === "skipped" || capture.state === "ready"
  return retryable
}

export function canAcceptCandidate(view: StudyView, capture: Capture): boolean {
  return capture.state === "candidate"
    && Boolean(capture.image_url || capture.image_path)
    && view.session.state !== "stopping"
    && view.note.state !== "generating"
    && !view.syncs.some(isActiveSync)
}

export function canGenerateNote(view: StudyView): boolean {
  return (view.session.state === "ended" || view.session.state === "interrupted")
    && view.note.state !== "generating"
    && !view.syncs.some(isActiveSync)
    && !view.captures.some((capture) => capture.state === "analyzing" || capture.state === "waiting_context")
}

export function canSyncNote(view: StudyView, target: WikiTarget | null): boolean {
  if (!target || !view.note.hash || view.note.state !== "ready") return false
  return canGenerateNote(view)
}

function isMillisecond(value: number): boolean {
  return Number.isInteger(value) && value >= 0 && value <= 120_000
}
