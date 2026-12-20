import {
  acceptCandidate,
  clearMonitorRegion,
  createCapture,
  createNote,
  createSession,
  createSync,
  describeError,
  dismissCandidate,
  dismissCandidates,
  fetchAgents,
  fetchDevices,
  fetchHealth,
  fetchSnapshot,
  patchSession,
  retryCaptureAnalysis,
  saveWikiTarget,
  selectMonitorRegion,
  setAutoCaptureEnabled,
  stopSession,
} from "../api/client"
import type { AutoCapture, Catalog, PatchRequest, Session, Snapshot, StudyView } from "../api/types"
import {
  buildAudio,
  buildChoice,
  buildWindow,
  canAcceptCandidate,
  canGenerateNote,
  canRetryCapture,
  canSyncNote,
  isSynthesisAgent,
  normalizeTitle,
  validateAgentChoice,
  type LessonDraft,
} from "./lessonDraft"

export type ActionContext = {
  getDraft: () => LessonDraft
  getCatalog: () => Catalog | null
  getView: () => StudyView | null
  getSessions: () => Session[]
  tryLock: (name: string) => boolean
  unlock: (name: string) => void
  setBanner: (message: string | null) => void
  adoptSnapshot: (snapshot: Snapshot) => void
  mergeSession: (session: Session, afterSequence: number) => void
  openSnapshot: (snapshot: Snapshot) => void
  updateCatalog: (update: (catalog: Catalog) => Catalog) => void
  setSessions: (sessions: Session[]) => void
  clearLocalSession: () => void
  refreshAutoCapture: (initial?: AutoCapture) => Promise<void>
}

export async function runPatchLesson(context: ActionContext): Promise<void> {
  const view = context.getView()
  if (!view || view.session.state !== "recording") return
  const draft = context.getDraft()
  const audio = buildAudio(draft)
  const contextWindow = buildWindow(draft.beforeMs, draft.afterMs)
  const { session } = view
  const agentChanged = draft.agentId !== (session.agent?.id ?? "")
  const agentMessage = agentChanged ? validateAgentChoice(draft.agentId, context.getCatalog()?.agents ?? []) : null
  if (!audio || !contextWindow || agentMessage) {
    context.setBanner(agentMessage ?? "音频设备或时间窗还不完整。")
    return
  }
  const changes: PatchRequest = {}
  if (audio.mode !== session.audio.mode || audio.loopback_id !== session.audio.loopback_id
    || audio.mic_id !== session.audio.mic_id) changes.audio = audio
  if (agentChanged) changes.agent = buildChoice(draft.agentId)
  if (contextWindow.before_ms !== session.window.before_ms || contextWindow.after_ms !== session.window.after_ms) {
    changes.window = contextWindow
  }
  if (!Object.keys(changes).length || !context.tryLock("patch")) return
  context.setBanner(null)
  try {
    context.mergeSession(await patchSession(session.id, changes), view.seq)
    await refreshCurrent(context, session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("patch")
  }
}

export async function runStartLesson(context: ActionContext): Promise<void> {
  if (isLive(context.getView())) return
  const readyMessage = validateStart(context)
  if (readyMessage) {
    context.setBanner(readyMessage)
    return
  }
  if (!context.tryLock("start")) return
  context.setBanner(null)
  try {
    const draft = context.getDraft()
    const created = await createSession({
      title: normalizeTitle(draft.title) ?? "",
      audio: buildAudio(draft)!,
      agent: buildChoice(draft.agentId),
      window: buildWindow(draft.beforeMs, draft.afterMs)!,
    })
    rememberSessions(context, created)
    try {
      context.openSnapshot(await fetchSnapshot(created.id))
    } catch {
      context.openSnapshot({
        session: created,
        seq: 0,
        elapsed_ms: 0,
        segments: [],
        gaps: [],
        captures: [],
        note: { state: "idle", hash: null, generated_at: null, warnings: [], error: null },
        syncs: [],
      })
    }
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("start")
  }
}

export async function runStopLesson(context: ActionContext): Promise<void> {
  const view = context.getView()
  if (!view || view.session.state !== "recording") return
  if (!context.tryLock("stop")) return
  context.setBanner(null)
  try {
    context.mergeSession(await stopSession(view.session.id), view.seq)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("stop")
  }
}

export async function runCapture(context: ActionContext): Promise<void> {
  const view = context.getView()
  if (!view || view.session.state !== "recording") {
    context.setBanner("只有听课进行中才能框选截图。")
    return
  }
  if (view.captures.some((capture) => capture.state === "selecting")) {
    context.setBanner("已经有一次框选在进行，请先完成或取消。")
    return
  }
  if (!context.tryLock("capture")) return
  context.setBanner(null)
  try {
    await createCapture(view.session.id)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("capture")
  }
}

export async function runRetryAnalysis(context: ActionContext, captureId: string): Promise<void> {
  const view = context.getView()
  const capture = view?.captures.find((item) => item.id === captureId)
  const choice = buildChoice(context.getDraft().agentId)
  if (!view || !capture || !canRetryCapture(view, capture)) {
    context.setBanner("这张截图现在不能重试解析。")
    return
  }
  const agentMessage = validateAgentChoice(choice?.id ?? "", context.getCatalog()?.agents ?? [])
  if (!choice || agentMessage) {
    context.setBanner(agentMessage ?? "重试解析前请先选择一个可发送的本机 Agent。")
    return
  }
  if (!context.tryLock("retry")) return
  context.setBanner(null)
  try {
    await retryCaptureAnalysis(view.session.id, captureId, choice)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("retry")
  }
}

export async function runAcceptCandidate(context: ActionContext, captureId: string, analyze: boolean): Promise<void> {
  const view = context.getView()
  const capture = view?.captures.find((item) => item.id === captureId)
  if (!view || !capture || !canAcceptCandidate(view, capture)) {
    context.setBanner("这张候选截图现在不能采纳，请稍后重试。")
    return
  }
  const agent = analyze ? buildChoice(context.getDraft().agentId) : null
  if (analyze) {
    const message = validateAgentChoice(agent?.id ?? "", context.getCatalog()?.agents ?? [])
    if (!agent || message) {
      context.setBanner(message ?? "采纳并解析前请先选择一个可发送的本机 Agent。")
      return
    }
  }
  if (!context.tryLock("accept")) return
  context.setBanner(null)
  try {
    await acceptCandidate(view.session.id, captureId, agent)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("accept")
  }
}

export async function runDismissCandidates(context: ActionContext, captureId?: string): Promise<void> {
  const view = context.getView()
  if (!view?.captures.some((capture) => capture.state === "candidate" && (!captureId || capture.id === captureId))) return
  if (!context.tryLock("dismiss")) return
  context.setBanner(null)
  try {
    if (captureId) await dismissCandidate(view.session.id, captureId)
    else await dismissCandidates(view.session.id)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("dismiss")
  }
}

export async function runConfigureAutoCapture(context: ActionContext, change: "select" | "clear" | boolean): Promise<void> {
  if (!context.tryLock("auto-capture")) return
  context.setBanner(null)
  try {
    const updated = change === "select" ? await selectMonitorRegion()
      : change === "clear" ? await clearMonitorRegion() : await setAutoCaptureEnabled(change)
    await context.refreshAutoCapture(updated)
  } catch (error) {
    context.setBanner(describeError(error))
    await context.refreshAutoCapture()
  } finally {
    context.unlock("auto-capture")
  }
}

export async function runGenerateNote(context: ActionContext, useAgent: boolean): Promise<void> {
  const view = context.getView()
  if (!view || !canGenerateNote(view)) {
    context.setBanner("听课结束或中断后才能生成笔记。")
    return
  }
  const agent = noteAgent(context, useAgent)
  if (agent === undefined) return
  if (!context.tryLock("note")) return
  context.setBanner(null)
  try {
    await createNote(view.session.id, agent)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("note")
  }
}

export async function runSyncNote(context: ActionContext): Promise<void> {
  const view = context.getView()
  const target = context.getCatalog()?.target ?? null
  if (!view || !canSyncNote(view, target) || !target || !view.note.hash) {
    context.setBanner("笔记就绪并已保存飞书目标后才能同步。")
    return
  }
  if (!context.tryLock("sync")) return
  context.setBanner(null)
  try {
    await createSync(view.session.id, target.id, view.note.hash)
    await refreshCurrent(context, view.session.id)
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("sync")
  }
}

export async function runSaveTarget(context: ActionContext, parent: string, spaceId: string): Promise<boolean> {
  const trimmed = parent.trim()
  if (!trimmed) {
    context.setBanner("请填写飞书知识库父节点链接或 token。")
    return false
  }
  if (!context.tryLock("wiki")) return false
  context.setBanner(null)
  context.setBanner(null)
  try {
    const saved = await saveWikiTarget(trimmed, spaceId.trim())
    context.updateCatalog((catalog) => ({ ...catalog, target: saved.target }))
    return true
  } catch (error) {
    context.setBanner(describeError(error))
    return false
  } finally {
    context.unlock("wiki")
  }
}

export async function runOpenSession(context: ActionContext, sessionId: string): Promise<void> {
  if (!sessionId) {
    if (isLive(context.getView())) {
      context.setBanner("请先结束当前听课，再新建课程。")
      return
    }
    if (!context.tryLock("open")) return
    context.setBanner(null)
    context.clearLocalSession()
    context.unlock("open")
    return
  }
  const view = context.getView()
  if (view && view.session.id !== sessionId && isLive(view)) {
    context.setBanner("请先结束当前听课，再切换课程。")
    return
  }
  if (!context.tryLock("open")) return
  context.setBanner(null)
  try {
    context.openSnapshot(await fetchSnapshot(sessionId))
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock("open")
  }
}

export async function runRefreshDevices(context: ActionContext): Promise<void> {
  await refreshCatalogSlice(context, "devices", async () => (await fetchDevices()).devices)
}

export async function runRefreshAgents(context: ActionContext): Promise<void> {
  await refreshCatalogSlice(context, "agents", async () => (await fetchAgents(true)).agents)
}

export async function runRefreshHealth(context: ActionContext): Promise<void> {
  await refreshCatalogSlice(context, "health", fetchHealth)
}

function validateStart(context: ActionContext): string | null {
  const health = context.getCatalog()?.health
  if (!health || health.asr !== "ready") return "本地转写还没就绪，请稍后再开始。"
  const draft = context.getDraft()
  if (!normalizeTitle(draft.title) || !buildAudio(draft) || !buildWindow(draft.beforeMs, draft.afterMs)) {
    return "请填写 1 到 120 字的课程标题，并选好音频设备与时间窗。"
  }
  return validateAgentChoice(draft.agentId, context.getCatalog()?.agents ?? [])
}

function noteAgent(context: ActionContext, useAgent: boolean): ReturnType<typeof buildChoice> | undefined {
  if (!useAgent) return null
  const choice = buildChoice(context.getDraft().agentId)
  const agent = context.getCatalog()?.agents.find((item) => item.id === choice?.id)
  if (!choice || !agent || !isSynthesisAgent(agent)) {
    context.setBanner("所选 Agent 不能生成课后摘要，请改用本地模板。")
    return undefined
  }
  return choice
}

function isLive(view: StudyView | null): boolean {
  return view?.session.state === "recording" || view?.session.state === "stopping"
}

function rememberSessions(context: ActionContext, created: Session): void {
  const rest = context.getSessions().filter((session) => session.id !== created.id)
  context.setSessions([created, ...rest])
}

async function refreshCurrent(context: ActionContext, sessionId: string): Promise<void> {
  try {
    context.adoptSnapshot(await fetchSnapshot(sessionId))
  } catch {
    // 写请求已成功，事件流会补齐后续状态。
  }
}

async function refreshCatalogSlice<K extends keyof Catalog>(
  context: ActionContext,
  key: K,
  read: () => Promise<Catalog[K]>,
): Promise<void> {
  if (!context.tryLock(key)) return
  context.setBanner(null)
  try {
    const next = await read()
    context.updateCatalog((catalog) => ({ ...catalog, [key]: next }))
  } catch (error) {
    context.setBanner(describeError(error))
  } finally {
    context.unlock(key)
  }
}
