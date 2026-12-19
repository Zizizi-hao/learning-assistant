import type {
  Capture,
  ClockTick,
  Gap,
  Note,
  Segment,
  ServerEvent,
  Session,
  Snapshot,
  StudyView,
  WikiSync,
} from "../api/types"

export type ReduceResult = {
  view: StudyView
  resync: boolean
}

export function applySnapshot(snapshot: Snapshot): StudyView {
  return {
    session: snapshot.session,
    seq: snapshot.seq,
    elapsedMs: snapshot.elapsed_ms,
    finalizedMs: 0,
    segments: sortSegments(snapshot.segments),
    partials: [],
    gaps: snapshot.gaps,
    captures: sortCaptures(snapshot.captures),
    note: snapshot.note,
    syncs: snapshot.syncs,
  }
}

export function clearPartialTranscripts(view: StudyView): StudyView {
  if (view.partials.length === 0) return view
  return { ...view, partials: [] }
}

export function replaceSession(view: StudyView, session: Session): StudyView {
  return {
    ...view,
    session,
    elapsedMs: session.end_ms ?? view.elapsedMs,
    partials: session.state === "ended" || session.state === "interrupted" ? [] : view.partials,
  }
}

export function replaceNote(view: StudyView, note: Note): StudyView {
  return { ...view, note }
}

export function applyServerEvent(view: StudyView, event: ServerEvent): ReduceResult {
  if (event.seq === null) {
    return { view: applyTemporaryEvent(view, event), resync: false }
  }
  if (event.seq <= view.seq) return { view, resync: false }
  // 序号必须连续；缺号时保持当前视图，交给调用方重拉快照。
  if (event.seq !== view.seq + 1) return { view, resync: true }
  return {
    view: { ...applyPersistentEvent(view, event), seq: event.seq },
    resync: false,
  }
}

function applyTemporaryEvent(view: StudyView, event: ServerEvent): StudyView {
  if (event.type === "transcript.partial") return applyPartial(view, event.data as Segment)
  if (event.type === "clock") return applyClock(view, event.data as ClockTick)
  return view
}

function applyPersistentEvent(view: StudyView, event: ServerEvent): StudyView {
  if (event.type === "session.updated") return replaceSession(view, event.data as Session)
  if (event.type === "audio.gap") return { ...view, gaps: [...view.gaps, event.data as Gap] }
  if (event.type === "transcript.final") return applyFinal(view, event.data as Segment)
  if (event.type === "capture.updated") return upsertCapture(view, event.data as Capture)
  if (event.type === "note.updated") return replaceNote(view, event.data as Note)
  if (event.type === "sync.updated") return upsertSync(view, event.data as WikiSync)
  return view
}

function applyPartial(view: StudyView, segment: Segment): StudyView {
  if (view.session.state === "ended" || view.session.state === "interrupted"
    || segment.end_ms <= view.finalizedMs || view.segments.some((item) => item.id === segment.id)) return view
  return { ...view, partials: upsertById(view.partials, segment) }
}

function applyFinal(view: StudyView, segment: Segment): StudyView {
  if (view.segments.some((item) => item.id === segment.id)) return view
  return {
    ...view,
    partials: view.partials.filter((item) => item.id !== segment.id),
    segments: sortSegments([...view.segments, segment]),
  }
}

function applyClock(view: StudyView, clock: ClockTick): StudyView {
  const finalizedMs = Math.max(view.finalizedMs, clock.finalized_ms)
  return {
    ...view,
    elapsedMs: view.session.end_ms ?? Math.max(view.elapsedMs, clock.elapsed_ms),
    finalizedMs,
    partials: view.partials.filter((segment) => segment.end_ms > finalizedMs),
  }
}

function upsertCapture(view: StudyView, capture: Capture): StudyView {
  return { ...view, captures: sortCaptures(upsertById(view.captures, capture)) }
}

function upsertSync(view: StudyView, sync: WikiSync): StudyView {
  return { ...view, syncs: upsertById(view.syncs, sync) }
}

function upsertById<T extends { id: string }>(items: T[], item: T): T[] {
  const index = items.findIndex((candidate) => candidate.id === item.id)
  if (index < 0) return [...items, item]
  const next = items.slice()
  next[index] = item
  return next
}

function sortSegments(segments: Segment[]): Segment[] {
  return segments.slice().sort((left, right) => {
    return left.start_ms - right.start_ms || left.id.localeCompare(right.id)
  })
}

function sortCaptures(captures: Capture[]): Capture[] {
  return captures.slice().sort((left, right) => {
    const leftAt = left.at_ms ?? Number.MAX_SAFE_INTEGER
    const rightAt = right.at_ms ?? Number.MAX_SAFE_INTEGER
    return leftAt - rightAt || left.id.localeCompare(right.id)
  })
}
