import { lazy, Suspense, useState, type FormEvent } from "react"
import { createPortal } from "react-dom"
import { CandidateBadge, Captures, type CaptureFilter } from "./components/Captures"
import { audioLabels, formatTime, groupCaptures, sessionLabels } from "./components/presentation"
import { StudySettings } from "./components/StudySettings"
import { useCaptureShortcut, useStudyWindow } from "./components/StudyWindow"
import { Transcript } from "./components/Transcript"
import { isScreenshotAgent, isSynthesisAgent } from "./state/lessonDraft"
import {
  runCapture,
  runAcceptCandidate,
  runConfigureAutoCapture,
  runDismissCandidates,
  runGenerateNote,
  runOpenSession,
  runPatchLesson,
  runRefreshAgents,
  runRefreshDevices,
  runRefreshHealth,
  runRetryAnalysis,
  runSaveTarget,
  runStartLesson,
  runStopLesson,
  runSyncNote,
} from "./state/sessionCommands"
import { useStudy } from "./state/useStudy"

type Study = ReturnType<typeof useStudy>
type Section = "live" | "notes"
const Notes = lazy(async () => ({ default: (await import("./components/Notes")).Notes }))

export function App() {
  const study = useStudy()
  const studyWindow = useStudyWindow()
  const [section, setSection] = useState<Section>("live")
  const [captureFilter, setCaptureFilter] = useState<CaptureFilter>("accepted")
  const { view, busy, loading, catalog, sessions, actions, banner } = study
  const session = view?.session
  const live = session?.state === "recording" || session?.state === "stopping"
  const selecting = view?.captures.some((capture) => capture.state === "selecting") ?? false
  const captureEnabled = session?.state === "recording" && !busy && !selecting
  useCaptureShortcut(studyWindow.floating?.window, captureEnabled, () => void runCapture(actions))

  const chosenAgent = catalog?.agents.find((agent) => agent.id === study.draft.agentId)
  const hasAgent = Boolean(chosenAgent && isScreenshotAgent(chosenAgent))
  const hasSynthesisAgent = Boolean(chosenAgent && isSynthesisAgent(chosenAgent))
  const disabled = loading || busy !== null
  const candidateCount = groupCaptures(view?.captures ?? []).candidates.length

  function selectCourse(id: string): void {
    setSection("live")
    setCaptureFilter("accepted")
    void runOpenSession(actions, id)
  }

  const content = (compact: boolean) => (
    <div className={compact ? "work-panels work-panels-compact" : "work-panels"}>
      <Transcript view={view} />
      <Captures key={session?.id ?? "new"} view={view} disabled={disabled} hasAgent={hasAgent} compact={compact}
        filter={captureFilter} onFilterChange={setCaptureFilter}
        onRetry={(id) => void runRetryAnalysis(actions, id)} onAccept={(id, analyze) => void runAcceptCandidate(actions, id, analyze)}
        onDismiss={(id) => void runDismissCandidates(actions, id)} onDismissAll={() => void runDismissCandidates(actions)} />
    </div>
  )

  return (
    <div className={studyWindow.compact ? "app-shell app-compact" : "app-shell"}>
      <header className="masthead">
        <div className="masthead-inner">
          <div className="brand">
            <span className="brand-icon" aria-hidden="true"><i /><i /><i /></span>
            <span>多模态学习助手</span>
            {studyWindow.compact && <CandidateBadge count={candidateCount} />}
          </div>
          <div className="masthead-actions">
            <HealthBadge study={study} />
            <button className="button" type="button" aria-pressed={studyWindow.compact} onClick={studyWindow.toggleCompact}>
              {studyWindow.compact ? "展开主窗" : "紧凑视图"}
            </button>
            <button className="button" type="button" disabled={studyWindow.opening}
              onClick={() => studyWindow.floating ? studyWindow.close() : void studyWindow.open()}>
              {studyWindow.floating ? "收回悬浮窗" : "悬浮"}
            </button>
          </div>
        </div>
      </header>
      <main className="main">
        <div className="page-heading">
          <h1>伴学工作台</h1>
          {!studyWindow.compact && (
            <div className="history-picker">
              <label htmlFor="session-list">课程记录</label>
              <select id="session-list" value={session?.id ?? ""} disabled={disabled || live}
                onChange={(event) => selectCourse(event.target.value)}>
                <option value="">新课程</option>
                {sessions.map((item) => <option key={item.id} value={item.id}>{item.title} · {sessionLabels[item.state]}</option>)}
              </select>
              <button className="button" type="button" disabled={disabled || live || !session} onClick={() => selectCourse("")}>新课程</button>
            </div>
          )}
        </div>
        {studyWindow.fallback && <p className="banner" role="status">已切换到紧凑视图，可将浏览器窗口贴到屏幕一侧。</p>}
        {banner && <Notice message={banner} dismiss={() => actions.setBanner(null)} />}
        {session?.error && <p className="banner banner-error" role="status">{session.error.message}</p>}
        <LessonControls study={study} compact={studyWindow.compact} captureEnabled={captureEnabled} selecting={selecting} />
        {studyWindow.compact ? content(true) : (
          <div className="workspace-grid">
            <div className="workspace">
              <nav className="workspace-nav" aria-label="课程内容">
                <button type="button" aria-pressed={section === "live"} onClick={() => setSection("live")}>实时课堂</button>
                <button type="button" aria-pressed={section === "notes"} onClick={() => setSection("notes")}>课后笔记</button>
              </nav>
              {section === "live" ? content(false) : (
                <Suspense fallback={<div className="panel empty" role="status">正在加载笔记…</div>}>
                  <Notes view={view} catalog={catalog} busy={disabled} hasSynthesisAgent={hasSynthesisAgent}
                    onGenerate={(useAgent) => void runGenerateNote(actions, useAgent)} onSync={() => void runSyncNote(actions)} />
                </Suspense>
              )}
            </div>
            <StudySettings draft={study.draft} catalog={catalog} session={session} disabled={disabled}
              autoCapture={study.autoCapture} autoCaptureError={study.autoCaptureError} selecting={selecting} configuringMonitor={busy === "auto-capture"}
              changeDraft={study.changeDraft} onRefreshDevices={() => void runRefreshDevices(actions)}
              onRefreshAgents={() => void runRefreshAgents(actions)} onSaveLesson={() => void runPatchLesson(actions)}
              onSaveTarget={(parent, spaceId) => runSaveTarget(actions, parent, spaceId)}
              onConfigureMonitor={(change) => void runConfigureAutoCapture(actions, change)} onRefreshMonitor={() => void actions.refreshAutoCapture()} />
          </div>
        )}
      </main>
      {studyWindow.floating && createPortal(
        <main className="floating-layout">
          <header className="floating-heading">
            <span className="floating-title">伴学悬浮窗 <CandidateBadge count={candidateCount} /></span>
            <button className="button" type="button" onClick={studyWindow.close}>收回</button>
          </header>
          {banner && <Notice message={banner} dismiss={() => actions.setBanner(null)} />}
          {session?.error && <p className="banner banner-error" role="status">{session.error.message}</p>}
          <LessonControls study={study} compact captureEnabled={captureEnabled} selecting={selecting} />
          {content(true)}
        </main>,
        studyWindow.floating.container,
      )}
    </div>
  )
}

function HealthBadge({ study }: { study: Study }) {
  const { catalog, loading, busy, actions, reload } = study
  const health = catalog?.health
  const ready = health?.asr === "ready"
  const pending = loading || health?.asr === "loading"
  const label = loading ? "正在连接" : ready ? "GPU 转写就绪" : pending ? "GPU 转写加载中" : health ? "GPU 转写不可用" : "未连接本机服务"
  return (
    <button className={`health-badge ${ready ? "health-ready" : pending ? "" : "health-warning"}`} type="button"
      title={health?.error?.message ?? "刷新本机服务状态"} disabled={loading || busy !== null}
      onClick={() => health ? void runRefreshHealth(actions) : reload()}>
      <span className="state-dot" aria-hidden="true" />{label}
    </button>
  )
}

function Notice({ message, dismiss }: { message: string; dismiss: () => void }) {
  return (
    <div className="banner banner-error" role="status">
      <span>{message}</span>
      <button type="button" className="text-button" onClick={dismiss}>关闭</button>
    </div>
  )
}

function LessonControls({ study, compact, captureEnabled, selecting }: {
  study: Study; compact: boolean; captureEnabled: boolean; selecting: boolean
}) {
  const { actions, view, draft, changeDraft, catalog, loading, busy, connection } = study
  const session = view?.session
  const canStart = !session && !loading && !busy && catalog?.health?.asr === "ready"
  const live = session?.state === "recording"
  const stopping = session?.state === "stopping"
  const streamLabels = {
    idle: "", connecting: "连接字幕流中", connected: "字幕流已连接", reconnecting: "字幕流重连中",
    syncing: "恢复课程快照中", missing: "课程连接已失效",
  }

  function start(event: FormEvent): void {
    event.preventDefault()
    if (canStart) void runStartLesson(actions)
  }

  return (
    <section className="lesson-bar" aria-label="课程控制">
      {session ? (
        <div className="lesson-overview">
          <div className="lesson-state">
            <span className={`status ${live ? "status-live" : stopping ? "status-warning" : ""}`}>
              <span className="state-dot" aria-hidden="true" />{sessionLabels[session.state]}
            </span>
            <time className="lesson-time">{formatTime(view.elapsedMs)}</time>
          </div>
          <div className="lesson-name">
            <h2>{session.title}</h2>
            <p>{audioLabels[session.audio.mode]}{compact ? "" : ` · ${session.agent?.id ?? "仅本地记录"}`}</p>
          </div>
          {connection !== "idle" && connection !== "connected" && <p className="field-hint" role="status">{streamLabels[connection]}</p>}
        </div>
      ) : (
        <form className="start-form" onSubmit={start}>
          <label className="field">
            <span>课程标题</span>
            <input placeholder="输入本次课程或研究主题" value={draft.title} required
              disabled={loading || busy !== null} onChange={(event) => changeDraft({ title: event.target.value })} />
          </label>
          <button className="button button-primary" type="submit" disabled={!canStart}>{busy === "start" ? "正在开课…" : "开始听课"}</button>
        </form>
      )}
      <div className="lesson-actions">
        {(live || stopping) && (
          <button className="button button-stop" type="button" disabled={Boolean(busy) || stopping}
            onClick={() => void runStopLesson(actions)}>
            {stopping || busy === "stop" ? "收尾中…" : "结束听课"}
          </button>
        )}
        <button className="button button-capture" type="button" disabled={!captureEnabled} onClick={() => void runCapture(actions)}
          aria-keyshortcuts="Control+Shift+S">
          <span className="capture-icon" aria-hidden="true" />
          <span>{selecting || busy === "capture" ? "正在框选…" : "框选截图"}</span>
          {!compact && <kbd>Ctrl + Shift + S</kbd>}
        </button>
      </div>
      {!session && catalog?.health?.error && <p className="inline-error health-error">{catalog.health.error.message}</p>}
    </section>
  )
}
