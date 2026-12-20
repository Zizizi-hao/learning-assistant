import type { Analysis, AudioMode, Capture, CaptureState, NoteState, Segment, SessionState, SyncState } from "../api/types"

export const sessionLabels: Record<SessionState, string> = {
  recording: "听课中", stopping: "收尾中", ended: "已结束", interrupted: "已中断",
}

export const captureLabels: Record<CaptureState, string> = {
  selecting: "正在框选", waiting_context: "等待后续讲解", analyzing: "解析中", ready: "解析完成",
  failed: "解析失败", cancelled: "框选已取消", skipped: "待解析",
  candidate: "待采纳", dismissed: "已忽略",
}

export function groupCaptures(captures: Capture[]) {
  return {
    accepted: captures.filter((capture) => capture.state !== "candidate" && capture.state !== "dismissed"),
    candidates: captures.filter((capture) => capture.state === "candidate"),
  }
}

export const noteLabels: Record<NoteState, string> = {
  idle: "待生成", generating: "生成中", ready: "已生成", failed: "生成失败", stale: "待更新",
}

export const syncLabels: Record<SyncState, string> = {
  queued: "等待同步", creating: "创建文档中", verifying: "回读校验中", succeeded: "已同步并校验",
  partial: "需核验", failed: "同步失败", unknown: "结果待确认",
}

export const audioLabels: Record<AudioMode, string> = {
  system: "系统声音", mic: "麦克风", mix: "系统声音 + 麦克风",
}

export const languageLabels: Record<Segment["lang"], string> = {
  zh: "中文", en: "英文", mixed: "中英混合", und: "语言未判定",
}

export const analysisLabels: Record<Analysis["kind"], string> = {
  diagram: "结构图", formula: "公式", code: "代码", mixed: "混合内容", other: "其他",
}

export function formatTime(milliseconds: number, precise = false): string {
  const hours = Math.floor(milliseconds / 3_600_000)
  const minutes = Math.floor(milliseconds / 60_000) % 60
  const seconds = Math.floor(milliseconds / 1_000) % 60
  const time = [hours, minutes, seconds].map((part) => String(part).padStart(2, "0")).join(":")
  return precise ? `${time}.${String(milliseconds % 1_000).padStart(3, "0")}` : time
}

export function captureImagePath(sessionId: string, captureId: string): string {
  return `/api/v1/sessions/${encodeURIComponent(sessionId)}/captures/${encodeURIComponent(captureId)}/image`
}

export function notePath(sessionId: string, extension: "md" | "zip"): string {
  return `/api/v1/sessions/${encodeURIComponent(sessionId)}/note.${extension}`
}

export function safeWikiUrl(raw: string | null): string | undefined {
  if (!raw) return undefined
  try {
    const url = new URL(raw)
    if (url.protocol === "https:" && !url.username && !url.password) return url.href
  } catch {
    return undefined
  }
}
