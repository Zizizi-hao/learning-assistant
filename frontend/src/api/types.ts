export type Problem = {
  code: string
  message: string
  retryable: boolean
}

export type HealthReport = {
  version: "1"
  asr: "ready" | "loading" | "failed"
  model: string
  device: "cuda"
  lark_available: boolean
  error?: Problem | null
}

export type DeviceKind = "loopback" | "mic"

export type Device = {
  id: string
  kind: DeviceKind
  label: string
  default: boolean
  sample_rate: number
  channels: number
}

export type AudioMode = "system" | "mic" | "mix"

export type AudioSelection = {
  mode: AudioMode
  loopback_id: string | null
  mic_id: string | null
}

export type ContextWindow = {
  before_ms: number
  after_ms: number
}

export type Monitor = {
  name: string
  left: number
  top: number
  width: number
  height: number
  dpi_x: number
  dpi_y: number
  primary: boolean
}

export type Region = {
  left: number
  top: number
  width: number
  height: number
  monitors: Monitor[]
}

export type AutoCapture = {
  enabled: boolean
  region: Region | null
  state: "disabled" | "armed" | "monitoring" | "paused" | "limit"
  message: string | null
}

export type AgentChoice = {
  id: string
  allow_send: true
}

export type Choice = AgentChoice | null

export type AgentStatus = "missing" | "detected" | "ready" | "unavailable"

export type Agent = {
  id: string
  label: string
  status: AgentStatus
  version: string | null
  capabilities: string[]
  reason: string | null
}

export type WikiTarget = {
  id: string
  parent_title: string
  identity: "user"
}

export type SessionState = "recording" | "stopping" | "ended" | "interrupted"

export type Session = {
  id: string
  title: string
  audio: AudioSelection
  agent: Choice
  window: ContextWindow
  state: SessionState
  started_at: string
  end_ms: number | null
  error: Problem | null
}

export type TranscriptLanguage = "zh" | "en" | "mixed" | "und"

export type Segment = {
  id: string
  start_ms: number
  end_ms: number
  text: string
  lang: TranscriptLanguage
  source: AudioMode
}

export type Gap = {
  start_ms: number
  end_ms: number
  source: DeviceKind
  reason: string
}

export type TranscriptContext = {
  start_ms: number
  end_ms: number
  segments: Segment[]
  gaps: Gap[]
}

export type FormulaItem = {
  latex: string
  explanation: string
  symbols: string[]
}

export type CodeItem = {
  language: string
  code: string
  explanation: string
}

export type Analysis = {
  kind: "diagram" | "formula" | "code" | "mixed" | "other"
  title: string
  summary: string
  parts: Array<{ name: string; location: string; function: string }>
  relations: Array<{ from: string; to: string; description: string }>
  formulas: FormulaItem[]
  code_blocks: CodeItem[]
  context_link: string
  evidence_ids: string[]
  uncertainties: string[]
}

export type CaptureState =
  | "selecting"
  | "waiting_context"
  | "analyzing"
  | "ready"
  | "failed"
  | "cancelled"
  | "skipped"
  | "candidate"
  | "dismissed"

export type Capture = {
  id: string
  state: CaptureState
  agent_id: string | null
  window: ContextWindow
  at_ms: number | null
  width: number | null
  height: number | null
  image_path: string | null
  image_url: string | null
  context: TranscriptContext | null
  analysis: Analysis | null
  error: Problem | null
  source?: "manual" | "auto"
  trigger?: "visual" | "speech" | "both" | null
  trigger_reason?: string | null
}

export type NoteWarning = {
  code: string
  message: string
  related_id: string | null
}

export type NoteState = "idle" | "generating" | "ready" | "failed" | "stale"

export type Note = {
  state: NoteState
  hash: string | null
  generated_at: string | null
  warnings: NoteWarning[]
  error: Problem | null
}

export type SyncState =
  | "queued"
  | "creating"
  | "verifying"
  | "succeeded"
  | "partial"
  | "failed"
  | "unknown"

export type WikiSync = {
  id: string
  target_id: string
  note_hash: string
  state: SyncState
  url: string | null
  error: Problem | null
}

export type Snapshot = {
  session: Session
  seq: number
  elapsed_ms: number
  segments: Segment[]
  gaps: Gap[]
  captures: Capture[]
  note: Note
  syncs: WikiSync[]
}

export type ClockTick = {
  elapsed_ms: number
  finalized_ms: number
  queue_ms: number
}

export type ServerEvent = {
  session_id: string
  seq: number | null
  type: string
  at_ms: number
  data: Session | Gap | Segment | Capture | Note | WikiSync | ClockTick | AutoCapture
}

export type StartRequest = {
  title: string
  audio: AudioSelection
  agent: Choice
  window?: ContextWindow
}

export type PatchRequest = {
  audio?: AudioSelection
  agent?: Choice
  window?: ContextWindow
}

export type Catalog = {
  health: HealthReport | null
  devices: Device[]
  agents: Agent[]
  target: WikiTarget | null
}

export type StudyView = {
  session: Session
  seq: number
  elapsedMs: number
  finalizedMs: number
  segments: Segment[]
  partials: Segment[]
  gaps: Gap[]
  captures: Capture[]
  note: Note
  syncs: WikiSync[]
}
