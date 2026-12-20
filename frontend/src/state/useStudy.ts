import { useCallback, useEffect, useRef, useState } from "react"
import { describeError, fetchAutoCapture, fetchHealth, fetchSessions, fetchSnapshot, loadCatalog } from "../api/client"
import type { AutoCapture, Catalog, Session, Snapshot, StudyView } from "../api/types"
import { startEventStream, type ConnectionState } from "./eventStream"
import { defaultDeviceId, draftFromSession, emptyLessonDraft, type LessonDraft } from "./lessonDraft"
import { applyServerEvent, applySnapshot, clearPartialTranscripts, replaceSession } from "./reduceSession"
import type { ActionContext } from "./sessionCommands"

const SESSION_KEY = "mla.session"

export function useStudy() {
  const [draft, setDraft] = useState(emptyLessonDraft)
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [sessions, setSessions] = useState<Session[]>([])
  const [view, setView] = useState<StudyView | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [banner, setBanner] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadVersion, setLoadVersion] = useState(0)
  const [connection, setConnection] = useState<ConnectionState>("idle")
  const [autoCapture, setAutoCapture] = useState<AutoCapture | null>(null)
  const [autoCaptureError, setAutoCaptureError] = useState<string | null>(null)

  const draftRef = useRef(draft)
  const catalogRef = useRef(catalog)
  const sessionsRef = useRef(sessions)
  const viewRef = useRef(view)
  const busyRef = useRef(busy)
  const bootPending = useRef(true)
  const autoCaptureRevision = useRef(0)

  const updateAutoCapture = useCallback((status: AutoCapture) => {
    autoCaptureRevision.current += 1
    setAutoCapture(status)
    setAutoCaptureError(null)
  }, [])

  const refreshAutoCapture = useCallback(async (initial?: AutoCapture) => {
    if (initial) updateAutoCapture(initial)
    const revision = ++autoCaptureRevision.current
    try {
      const status = await fetchAutoCapture()
      if (revision === autoCaptureRevision.current) updateAutoCapture(status)
    } catch (error) {
      if (revision === autoCaptureRevision.current) setAutoCaptureError(describeError(error))
    }
  }, [updateAutoCapture])

  const changeDraft = useCallback((changes: Partial<LessonDraft>) => {
    const next = { ...draftRef.current, ...changes }
    draftRef.current = next
    setDraft(next)
  }, [])

  const updateView = useCallback((next: StudyView | null) => {
    viewRef.current = next
    setView(next)
    if (!next) return
    const previous = sessionsRef.current.find((session) => session.id === next.session.id)
    if (previous === next.session) return
    const updated = previous
      ? sessionsRef.current.map((session) => session.id === next.session.id ? next.session : session)
      : [next.session, ...sessionsRef.current]
    sessionsRef.current = updated
    setSessions(updated)
  }, [])

  const adoptSnapshot = useCallback((snapshot: Snapshot) => {
    const current = viewRef.current
    if (current?.session.id !== snapshot.session.id || snapshot.seq <= current.seq) return
    updateView(applySnapshot(snapshot))
  }, [updateView])

  const openSnapshot = useCallback((snapshot: Snapshot) => {
    const current = viewRef.current
    if (current?.session.id === snapshot.session.id) {
      adoptSnapshot(snapshot)
      return
    }
    updateView(applySnapshot(snapshot))
    changeDraft(draftFromSession(snapshot.session))
    sessionStorage.setItem(SESSION_KEY, snapshot.session.id)
  }, [adoptSnapshot, changeDraft, updateView])

  const fillDeviceDefaults = useCallback((value: Catalog) => {
    if (viewRef.current) return
    const activeDraft = draftRef.current
    const { devices } = value
    changeDraft({
      loopbackId: devices.some((device) => device.id === activeDraft.loopbackId)
        ? activeDraft.loopbackId : defaultDeviceId(devices, "loopback"),
      microphoneId: devices.some((device) => device.id === activeDraft.microphoneId)
        ? activeDraft.microphoneId : defaultDeviceId(devices, "mic"),
    })
  }, [changeDraft])

  useEffect(() => {
    let cancelled = false
    async function initialize(): Promise<void> {
      const [loadedCatalog, loadedSessions] = await Promise.allSettled([loadCatalog(), fetchSessions()])
      if (cancelled) return
      if (loadedCatalog.status === "fulfilled") {
        const { catalog: next, problems } = loadedCatalog.value
        catalogRef.current = next
        setCatalog(next)
        fillDeviceDefaults(next)
        if (problems.length) setBanner(problems.join(" "))
      } else {
        setBanner(describeError(loadedCatalog.reason))
      }
      if (loadedSessions.status === "fulfilled") {
        const listed = loadedSessions.value.sessions
        sessionsRef.current = listed
        setSessions(listed)
        const saved = sessionStorage.getItem(SESSION_KEY)
        const selected = listed.find((session) => session.state === "recording" || session.state === "stopping")
          ?? listed.find((session) => session.id === saved)
          ?? (saved === "" ? undefined : listed[0])
        if (selected) {
          try {
            const snapshot = await fetchSnapshot(selected.id)
            if (!cancelled) openSnapshot(snapshot)
          } catch (error) {
            if (!cancelled) setBanner(describeError(error))
          }
        }
      } else {
        setBanner(describeError(loadedSessions.reason))
      }
      if (!cancelled) {
        bootPending.current = false
        setLoading(false)
      }
    }
    void initialize()
    return () => { cancelled = true }
  }, [fillDeviceDefaults, loadVersion, openSnapshot])

  const health = catalog?.health?.asr
  useEffect(() => {
    if (health !== "loading") return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    async function refresh(): Promise<void> {
      try {
        const next = await fetchHealth()
        if (cancelled || !catalogRef.current) return
        const updated = { ...catalogRef.current, health: next }
        catalogRef.current = updated
        setCatalog(updated)
        if (next.asr !== "loading") return
      } catch {
        if (cancelled) return
      }
      timer = setTimeout(refresh, 2_000)
    }
    timer = setTimeout(refresh, 2_000)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [health])

  const sessionId = view?.session.id
  const sessionState = view?.session.state
  useEffect(() => {
    void refreshAutoCapture()
  }, [refreshAutoCapture, sessionId, sessionState, loadVersion])

  useEffect(() => {
    if (!sessionId) {
      setConnection("idle")
      return
    }
    return startEventStream({
      sessionId,
      getSequence: () => viewRef.current?.seq ?? 0,
      onStatus: (status) => {
        setConnection(status)
        if (status === "connected") void refreshAutoCapture()
      },
      onEvent: (event) => {
        const current = viewRef.current
        if (current?.session.id !== sessionId) return false
        const result = applyServerEvent(current, event)
        if (current.session.state === "recording" && event.type === "auto_capture.updated" && event.seq === null) {
          updateAutoCapture(event.data as AutoCapture)
        }
        if (result.view !== current) updateView(result.view)
        return result.resync
      },
      onSnapshot: (snapshot, resetCursor) => {
        if (viewRef.current?.session.id !== sessionId) return
        if (resetCursor) updateView(applySnapshot(snapshot))
        else adoptSnapshot(snapshot)
      },
      onDisconnect: () => {
        const current = viewRef.current
        if (current?.session.id === sessionId) updateView(clearPartialTranscripts(current))
      },
    })
  }, [adoptSnapshot, refreshAutoCapture, sessionId, updateAutoCapture, updateView])

  const actions: ActionContext = {
    getDraft: () => draftRef.current,
    getCatalog: () => catalogRef.current,
    getView: () => viewRef.current,
    getSessions: () => sessionsRef.current,
    tryLock: (name) => {
      if (busyRef.current || bootPending.current) return false
      busyRef.current = name
      setBusy(name)
      return true
    },
    unlock: (name) => {
      if (busyRef.current !== name) return
      busyRef.current = null
      setBusy(null)
    },
    setBanner,
    adoptSnapshot,
    openSnapshot,
    mergeSession: (session, afterSequence) => {
      const current = viewRef.current
      if (current?.session.id === session.id && current.seq === afterSequence) {
        updateView(replaceSession(current, session))
      }
    },
    updateCatalog: (update) => {
      const current = catalogRef.current
      if (!current) return
      const next = update(current)
      catalogRef.current = next
      setCatalog(next)
      if (next.devices !== current.devices) fillDeviceDefaults(next)
    },
    setSessions: (next) => {
      sessionsRef.current = next
      setSessions(next)
    },
    clearLocalSession: () => {
      updateView(null)
      changeDraft(emptyLessonDraft)
      if (catalogRef.current) fillDeviceDefaults(catalogRef.current)
      sessionStorage.setItem(SESSION_KEY, "")
    },
    refreshAutoCapture,
  }

  function reload(): void {
    if (busyRef.current || bootPending.current) return
    bootPending.current = true
    setLoading(true)
    setBanner(null)
    setLoadVersion((version) => version + 1)
  }

  return { draft, changeDraft, catalog, sessions, view, busy, banner, loading, connection, autoCapture, autoCaptureError, actions, reload }
}
