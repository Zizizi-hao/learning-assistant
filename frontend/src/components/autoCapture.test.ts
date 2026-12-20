import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import type { AutoCapture, Capture, StudyView } from "../api/types"
import { emptyLessonDraft } from "../state/lessonDraft"
import { CandidateBadge, Captures } from "./Captures"
import { StudySettings } from "./StudySettings"

const candidate: Capture = {
  id: "candidate", state: "candidate", source: "auto", trigger: "both", trigger_reason: "画面变化与语音重点",
  agent_id: null, window: { before_ms: 30_000, after_ms: 15_000 }, at_ms: 40_000,
  width: 640, height: 480, image_path: "images/candidate.png", image_url: "/candidate/image",
  context: null, analysis: null, error: null,
}

const view: StudyView = {
  session: {
    id: "session", title: "测试课程", audio: { mode: "system", loopback_id: "loopback:1", mic_id: null },
    state: "ended", window: candidate.window, agent: null, started_at: "2026-12-20T00:00:00Z", end_ms: 45_000, error: null,
  },
  seq: 3, elapsedMs: 45_000, finalizedMs: 45_000, segments: [], partials: [], gaps: [], syncs: [],
  captures: [candidate, { ...candidate, id: "accepted", state: "skipped" }, { ...candidate, id: "dismissed", state: "dismissed" }],
  note: { state: "ready", hash: "hash", generated_at: null, warnings: [], error: null },
}

const captureProps = {
  view, disabled: false, hasAgent: false, filter: "candidates" as const,
  onRetry: vi.fn(), onAccept: vi.fn(), onDismiss: vi.fn(), onDismissAll: vi.fn(), onFilterChange: vi.fn(),
}

describe("自动候选界面", () => {
  it("主窗候选卡显示触发原因与三种决策，未选 Agent 禁用解析但保留原图可用", () => {
    const markup = renderToStaticMarkup(createElement(Captures, captureProps))
    expect(markup).toContain("AI 候选")
    expect(markup).toContain("双信号推荐")
    expect(markup).toContain("画面变化与语音重点")
    expect(markup).toContain("忽略全部候选")
    expect(markup).toMatch(/<button[^>]*disabled[^>]*>采纳并解析<\/button>/)
    expect(markup).toContain('>仅保留原图</button>')
    expect(markup).not.toMatch(/<button[^>]*disabled[^>]*>仅保留原图<\/button>/)
    expect(markup).toContain('>忽略</button>')
    expect(markup).toContain("/captures/candidate/image")
    expect(markup).not.toContain("/captures/dismissed/image")
    expect(markup).not.toContain("/captures/accepted/image")
  })

  it("紧凑截图区即使主窗选中候选也只显示正式卡片，顶部角标只含数字", () => {
    const markup = renderToStaticMarkup(createElement(Captures, { ...captureProps, compact: true }))
    expect(markup).toContain("/captures/accepted/image")
    expect(markup).not.toContain("/captures/candidate/image")
    expect(markup).not.toContain("/captures/dismissed/image")
    expect(markup).not.toContain("AI 候选")
    expect(markup).not.toContain("采纳并解析")
    const badge = renderToStaticMarkup(createElement(CandidateBadge, { count: 1 }))
    expect(badge).toContain('aria-label="1 张 AI 候选待采纳">1</span>')
    expect(renderToStaticMarkup(createElement(CandidateBadge, { count: 0 }))).toBe("")
  })

  it("监视暂停时呈现物理像素位置和重选操作，保留开启状态", () => {
    const autoCapture: AutoCapture = {
      enabled: true, state: "paused", message: "显示器拓扑变化，请重选区域。",
      region: { left: -640, top: 0, width: 640, height: 480, monitors: [
        { name: "DISPLAY1", left: 0, top: 0, width: 1920, height: 1080, dpi_x: 96, dpi_y: 96, primary: true },
        { name: "DISPLAY2", left: -1920, top: 0, width: 1920, height: 1080, dpi_x: 96, dpi_y: 96, primary: false },
      ] },
    }
    const settingsProps = {
      draft: emptyLessonDraft, catalog: null, session: undefined,
      disabled: false, autoCapture, autoCaptureError: null, selecting: false, configuringMonitor: false,
      changeDraft: vi.fn(), onRefreshDevices: vi.fn(), onRefreshAgents: vi.fn(), onSaveLesson: vi.fn(),
      onSaveTarget: vi.fn(async () => false), onConfigureMonitor: vi.fn(), onRefreshMonitor: vi.fn(),
    }
    const markup = renderToStaticMarkup(createElement(StudySettings, settingsProps))
    expect(markup).toContain("监视已暂停")
    expect(markup).toContain("显示器拓扑变化，请重选区域。")
    expect(markup).toContain("640 × 480 像素 · (-640, 0)")
    expect(markup).toContain("重选监视区域")
    expect(markup).toMatch(/<input[^>]*type="checkbox"[^>]*checked=""/)
    const desktopHint = "按固定桌面坐标采集当前可见画面。窗口遮挡或切换时，候选截图可能包含其他内容。"
    expect(markup).toContain(desktopHint)
    expect(markup).toContain('aria-describedby="auto-capture-desktop-hint"')
    const disabledMarkup = renderToStaticMarkup(createElement(StudySettings, {
      ...settingsProps, autoCapture: { ...autoCapture, enabled: false, state: "disabled", message: null },
    }))
    expect(disabledMarkup).toContain(desktopHint)
  })
})
