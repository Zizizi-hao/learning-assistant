import { describe, expect, it } from "vitest"
import type { Capture, Note, Segment, ServerEvent, Session, Snapshot, WikiSync } from "../api/types"
import { groupCaptures } from "../components/presentation"
import { canAcceptCandidate, canGenerateNote, canRetryCapture } from "./lessonDraft"
import { applyServerEvent, applySnapshot, clearPartialTranscripts } from "./reduceSession"

const idleNote: Note = {
  state: "idle",
  hash: null,
  generated_at: null,
  warnings: [],
  error: null,
}

function makeSession(title = "控制系统"): Session {
  return {
    id: "00000000-0000-4000-8000-000000000010",
    title,
    audio: { mode: "mix", loopback_id: "loopback:1", mic_id: "mic:1" },
    agent: { id: "codex", allow_send: true },
    window: { before_ms: 30_000, after_ms: 15_000 },
    state: "recording",
    started_at: "2026-12-15T00:00:00Z",
    end_ms: null,
    error: null,
  }
}

function makeSegment(id: string, text: string, endMs: number): Segment {
  return { id, start_ms: 0, end_ms: endMs, text, lang: "mixed", source: "mix" }
}

function makeCapture(state: Capture["state"]): Capture {
  return {
    id: "00000000-0000-4000-8000-000000000020",
    state,
    agent_id: "codex",
    window: { before_ms: 30_000, after_ms: 15_000 },
    at_ms: 40_000,
    width: 640,
    height: 480,
    image_path: "images/00000000-0000-4000-8000-000000000020.png",
    image_url: "/api/v1/sessions/demo/captures/00000000-0000-4000-8000-000000000020/image",
    context: null,
    analysis: null,
    error: null,
  }
}

function makeSnapshot(sequence: number, session = makeSession()): Snapshot {
  return {
    session,
    seq: sequence,
    elapsed_ms: 1_000,
    segments: [],
    gaps: [],
    captures: [],
    note: idleNote,
    syncs: [] as WikiSync[],
  }
}

function makeEvent(sequence: number | null, type: string, data: ServerEvent["data"]): ServerEvent {
  return {
    session_id: "00000000-0000-4000-8000-000000000010",
    seq: sequence,
    type,
    at_ms: 1_000,
    data,
  }
}

describe("课程事件归约", () => {
  it("缺号时不应用事件并要求重拉快照", () => {
    const started = applyServerEvent(applySnapshot(makeSnapshot(0)), makeEvent(1, "session.updated", makeSession("第一")))
    const skipped = applyServerEvent(started.view, makeEvent(3, "session.updated", makeSession("跳过")))
    expect(skipped.resync).toBe(true)
    expect(skipped.view.seq).toBe(1)
    expect(skipped.view.session.title).toBe("第一")
  })

  it("重复序号被忽略", () => {
    const started = applyServerEvent(applySnapshot(makeSnapshot(0)), makeEvent(1, "session.updated", makeSession("第一")))
    const duplicate = applyServerEvent(started.view, makeEvent(1, "session.updated", makeSession("重复")))
    expect(duplicate.resync).toBe(false)
    expect(duplicate.view).toBe(started.view)
  })

  it("定稿替换同编号临时字幕，时钟清掉已封口的临时段", () => {
    const base = applySnapshot(makeSnapshot(0))
    const withPartial = applyServerEvent(base, makeEvent(null, "transcript.partial", makeSegment("seg-1", "临时", 1_000)))
    const clock = applyServerEvent(
      withPartial.view,
      makeEvent(null, "clock", { elapsed_ms: 2_000, finalized_ms: 1_000, queue_ms: 0 }),
    )
    expect(clock.view.partials).toEqual([])
    const kept = applyServerEvent(base, makeEvent(null, "transcript.partial", makeSegment("seg-2", "还在说", 1_500)))
    const stillOpen = applyServerEvent(
      kept.view,
      makeEvent(null, "clock", { elapsed_ms: 1_200, finalized_ms: 1_000, queue_ms: 0 }),
    )
    expect(stillOpen.view.partials.map((segment) => segment.id)).toEqual(["seg-2"])
    const finalEvent = applyServerEvent(stillOpen.view, makeEvent(1, "transcript.final", makeSegment("seg-2", "定稿", 1_600)))
    expect(finalEvent.view.partials).toEqual([])
    expect(finalEvent.view.segments[0]?.text).toBe("定稿")
  })

  it("断线时只清临时字幕", () => {
    const withPartial = applyServerEvent(
      applySnapshot(makeSnapshot(4)),
      makeEvent(null, "transcript.partial", makeSegment("seg-3", "临时", 2_000)),
    )
    const cleared = clearPartialTranscripts(withPartial.view)
    expect(cleared.partials).toEqual([])
    expect(cleared.seq).toBe(4)
    expect(cleared.segments).toBe(withPartial.view.segments)
  })

  it("按截图编号合并解析状态", () => {
    const snapshot = makeSnapshot(0)
    snapshot.captures = [makeCapture("analyzing")]
    const analyzing = applySnapshot(snapshot)
    const ready = makeCapture("ready")
    ready.analysis = {
      kind: "formula",
      title: "PID 控制律",
      summary: "三项相加",
      parts: [],
      relations: [],
      formulas: [],
      code_blocks: [],
      context_link: "",
      evidence_ids: [],
      uncertainties: [],
    }
    const merged = applyServerEvent(analyzing, makeEvent(1, "capture.updated", ready))
    expect(merged.view.captures).toHaveLength(1)
    expect(merged.view.captures[0]?.state).toBe("ready")
    expect(merged.view.captures[0]?.analysis?.title).toBe("PID 控制律")
  })

  it("自动候选合并双信号时只更新同一张卡片，采纳或忽略后角标减少", () => {
    const candidate: Capture = {
      ...makeCapture("candidate"), source: "auto", trigger: "visual", trigger_reason: "画面变化", agent_id: null,
    }
    const base = applyServerEvent(applySnapshot(makeSnapshot(0)), makeEvent(1, "capture.updated", candidate)).view
    const both: Capture = { ...candidate, trigger: "both", trigger_reason: "画面变化和语音重点" }
    const merged = applyServerEvent(base, makeEvent(2, "capture.updated", both)).view
    expect(groupCaptures(merged.captures)).toEqual({ accepted: [], candidates: [both] })

    const accepted: Capture = { ...both, state: "skipped" }
    const adopted = applyServerEvent(merged, makeEvent(3, "capture.updated", accepted)).view
    expect(groupCaptures(adopted.captures)).toEqual({ accepted: [accepted], candidates: [] })

    const dismissed: Capture = { ...both, state: "dismissed", image_path: null, image_url: null }
    const ignored = applyServerEvent(merged, makeEvent(3, "capture.updated", dismissed)).view
    expect(groupCaptures(ignored.captures)).toEqual({ accepted: [], candidates: [] })
    expect(ignored.captures).toEqual([dismissed])
  })

  it("快照保留候选和已忽略条目，旧截图仍在已采纳组，候选不阻止笔记生成", () => {
    const snapshot = makeSnapshot(4, { ...makeSession(), state: "ended", end_ms: 45_000 })
    const legacy = makeCapture("ready")
    const candidate: Capture = { ...makeCapture("candidate"), id: "candidate", source: "auto" }
    const dismissed: Capture = { ...makeCapture("dismissed"), id: "dismissed", source: "auto" }
    snapshot.captures = [legacy, candidate, dismissed]
    const restored = applySnapshot(snapshot)
    expect(groupCaptures(restored.captures)).toEqual({ accepted: [legacy], candidates: [candidate] })
    expect(canRetryCapture(restored, candidate)).toBe(false)
    expect(canRetryCapture(restored, dismissed)).toBe(false)
    expect(canGenerateNote(restored)).toBe(true)
    expect(canAcceptCandidate(restored, candidate)).toBe(true)
    expect(canAcceptCandidate({ ...restored, session: { ...restored.session, state: "stopping" } }, candidate)).toBe(false)
    expect(canAcceptCandidate({ ...restored, note: { ...restored.note, state: "generating" } }, candidate)).toBe(false)
    expect(canAcceptCandidate({ ...restored, syncs: [{
      id: "sync", target_id: "target", note_hash: "hash", state: "creating", url: null, error: null,
    }] }, candidate)).toBe(false)
  })
})
