import { useState, type FormEvent } from "react"
import type { Agent, AudioMode, AutoCapture, Catalog, Device, Session } from "../api/types"
import { defaultDeviceId, draftFromSession, isScreenshotAgent, type LessonDraft } from "../state/lessonDraft"
import { audioLabels } from "./presentation"

type SettingsProps = {
  draft: LessonDraft
  catalog: Catalog | null
  session: Session | undefined
  disabled: boolean
  autoCapture: AutoCapture | null
  autoCaptureError: string | null
  selecting: boolean
  configuringMonitor: boolean
  changeDraft: (changes: Partial<LessonDraft>) => void
  onRefreshDevices: () => void
  onRefreshAgents: () => void
  onSaveLesson: () => void
  onSaveTarget: (parent: string, spaceId: string) => Promise<boolean>
  onConfigureMonitor: (change: "select" | "clear" | boolean) => void
  onRefreshMonitor: () => void
}

const modes: AudioMode[] = ["system", "mic", "mix"]

export function StudySettings(props: SettingsProps) {
  const { draft, catalog, session, disabled, changeDraft } = props
  const live = session?.state === "recording"
  const finished = session?.state === "ended" || session?.state === "interrupted"
  const agents = catalog?.agents ?? []
  const configured = session && draftFromSession(session)
  const changed = configured && (
    draft.mode !== configured.mode || (draft.mode !== "mic" && draft.loopbackId !== configured.loopbackId)
    || (draft.mode !== "system" && draft.microphoneId !== configured.microphoneId)
    || draft.agentId !== configured.agentId || draft.beforeMs !== configured.beforeMs
    || draft.afterMs !== configured.afterMs
  )

  function changeMode(mode: AudioMode): void {
    const devices = catalog?.devices ?? []
    changeDraft({
      mode,
      loopbackId: draft.loopbackId || defaultDeviceId(devices, "loopback"),
      microphoneId: draft.microphoneId || defaultDeviceId(devices, "mic"),
    })
  }

  return (
    <aside className="settings panel" aria-labelledby="settings-heading">
      <div className="panel-heading">
        <h2 id="settings-heading">课程设置</h2>
      </div>
      <div className="settings-group">
        <div className="group-heading">
          <h3>音频来源</h3>
          <button className="text-button" type="button" onClick={props.onRefreshDevices} disabled={disabled || !catalog}>
            刷新设备
          </button>
        </div>
        <label className="field">
          <span>采集模式</span>
          <select aria-label="采集模式" value={draft.mode} onChange={(event) => changeMode(event.target.value as AudioMode)}
            disabled={disabled || Boolean(session && !live) || !catalog}>
            {modes.map((mode) => <option key={mode} value={mode}>{audioLabels[mode]}</option>)}
          </select>
        </label>
        {draft.mode !== "mic" && (
          <DeviceSelect kind="loopback" devices={catalog?.devices ?? []}
            value={draft.loopbackId} onChange={(loopbackId) => changeDraft({ loopbackId })}
            disabled={disabled || Boolean(session && !live) || !catalog} />
        )}
        {draft.mode !== "system" && (
          <DeviceSelect kind="mic" devices={catalog?.devices ?? []}
            value={draft.microphoneId} onChange={(microphoneId) => changeDraft({ microphoneId })}
            disabled={disabled || Boolean(session && !live) || !catalog} />
        )}
        {draft.mode === "mix" && <p className="field-hint">双源采集时建议戴耳机，减少扬声器串音。</p>}
      </div>
      <div className="settings-group">
        <div className="group-heading">
          <h3>多模态解析</h3>
          <button className="text-button" type="button" onClick={props.onRefreshAgents} disabled={disabled || !catalog}>
            重新探测
          </button>
        </div>
        <AgentSelect agents={agents} value={draft.agentId} disabled={disabled || session?.state === "stopping" || !catalog}
          onChange={(agentId) => changeDraft({ agentId })} />
        <details className="agent-list">
          <summary>本机探测结果（{agents.length}）</summary>
          {agents.length === 0 ? <p>还没有探测结果。</p> : (
            <ul>
              {agents.map((agent) => (
                <li key={agent.id}><strong>{agent.label}</strong><span>{agentReason(agent)}</span></li>
              ))}
            </ul>
          )}
        </details>
        {!finished && (
          <div className="field-pair">
            <WindowInput label="截图前（秒）" value={draft.beforeMs} disabled={disabled || session?.state === "stopping"}
              onChange={(beforeMs) => changeDraft({ beforeMs })} />
            <WindowInput label="截图后（秒）" value={draft.afterMs} disabled={disabled || session?.state === "stopping"}
              onChange={(afterMs) => changeDraft({ afterMs })} />
          </div>
        )}
        {live && (
          <button className="button apply-button" type="button" onClick={props.onSaveLesson} disabled={disabled || !changed}>
            应用到当前课程
          </button>
        )}
      </div>
      <AutoCaptureSettings status={props.autoCapture} error={props.autoCaptureError}
        disabled={disabled} selecting={props.selecting} configuring={props.configuringMonitor}
        onConfigure={props.onConfigureMonitor} onRefresh={props.onRefreshMonitor} />
      <WikiSettings catalog={catalog} disabled={disabled} onSave={props.onSaveTarget} />
    </aside>
  )
}

const autoCaptureLabels: Record<AutoCapture["state"], string> = {
  disabled: "已关闭", armed: "等待开课", monitoring: "监视中",
  paused: "监视已暂停", limit: "本课已达 60 张上限",
}

function AutoCaptureSettings({ status, error, disabled, selecting, configuring, onConfigure, onRefresh }: {
  status: AutoCapture | null; error: string | null; disabled: boolean; selecting: boolean; configuring: boolean
  onConfigure: SettingsProps["onConfigureMonitor"]; onRefresh: SettingsProps["onRefreshMonitor"]
}) {
  const region = status?.region
  const unavailable = disabled || !status || Boolean(error)
  const tone = status?.state === "monitoring" ? "status-ok"
    : status?.state === "paused" || status?.state === "limit" ? "status-warning" : ""
  return (
    <div className="settings-group monitor-settings">
      <div className="group-heading">
        <h3>自动候选截图</h3>
        {status && !error && <span className={`status ${tone}`}>{autoCaptureLabels[status.state]}</span>}
      </div>
      <p className="field-hint">固定监视区域</p>
      {region ? (
        <p className="monitor-region">{region.width} × {region.height} 像素 · ({region.left}, {region.top})</p>
      ) : <p className="field-hint">尚未框选监视区域。</p>}
      <div className="monitor-actions">
        <button className="button" type="button" disabled={unavailable || selecting}
          onClick={() => onConfigure("select")}>{region ? "重选监视区域" : "框选监视区域"}</button>
        {region && <button className="text-button" type="button" disabled={unavailable} onClick={() => onConfigure("clear")}>清除</button>}
      </div>
      <label className="monitor-toggle">
        <input type="checkbox" checked={status?.enabled ?? false} disabled={unavailable || (!region && !status?.enabled)}
          aria-describedby="auto-capture-desktop-hint"
          onChange={(event) => onConfigure(event.target.checked)} />
        <span>启用自动候选截图</span>
      </label>
      <p className="field-hint" id="auto-capture-desktop-hint">按固定桌面坐标采集当前可见画面。窗口遮挡或切换时，候选截图可能包含其他内容。</p>
      {configuring && <p className="field-hint" role="status">正在更新监视设置…</p>}
      {error ? (
        <div className="monitor-actions">
          <p className="inline-error" role="status">监视状态读取失败。{error}</p>
          <button className="text-button" type="button" disabled={disabled} onClick={onRefresh}>重新读取</button>
        </div>
      ) : status?.message ? <p className={tone === "status-warning" ? "inline-error" : "field-hint"} role="status">{status.message}</p>
        : status?.state === "paused" ? <p className="inline-error" role="status">请重新框选监视区域。</p>
          : !status ? <p className="field-hint" role="status">正在读取监视状态…</p> : null}
      <p className="field-hint">视觉变化与语音重点均在本地检测。候选截图等待人工采纳后才可解析或加入笔记。</p>
    </div>
  )
}

function DeviceSelect({ kind, devices, value, onChange, disabled }: {
  kind: Device["kind"]; devices: Device[]; value: string; onChange: (value: string) => void; disabled: boolean
}) {
  const matching = devices.filter((device) => device.kind === kind)
  const label = kind === "loopback" ? "播放设备" : "录音设备"
  return (
    <label className="field">
      <span>{label}</span>
      <select aria-label={label} value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
        <option value="" disabled>{matching.length ? "请选择设备" : "未发现设备"}</option>
        {value && !matching.some((device) => device.id === value) && <option value={value} disabled>先前选择的设备不可用</option>}
        {matching.map((device) => <option key={device.id} value={device.id}>{device.label}{device.default ? "（默认）" : ""}</option>)}
      </select>
    </label>
  )
}

function WindowInput({ label, value, onChange, disabled }: {
  label: string; value: number; onChange: (value: number) => void; disabled: boolean
}) {
  return (
    <label className="field">
      <span>{label}</span>
      <input type="number" min="0" max="120" step="0.001" value={Number.isNaN(value) ? "" : value / 1000}
        disabled={disabled} onChange={(event) => onChange(Math.round(event.target.valueAsNumber * 1000))} />
    </label>
  )
}

function agentReason(agent: Agent): string {
  if (isScreenshotAgent(agent)) return agent.capabilities.includes("synthesis") ? "可解析截图并汇总课后笔记" : "可解析截图"
  return agent.reason ?? ({
    missing: "未检测到程序", detected: "已检测到程序，解析适配未就绪",
    unavailable: "调用入口不可用", ready: "缺少图像或结构化输出能力",
  })[agent.status]
}

function AgentSelect({ agents, value, disabled, onChange }: {
  agents: Agent[]; value: string; disabled: boolean; onChange: (id: string) => void
}) {
  return (
    <>
      <label className="field">
        <span>本机 Agent</span>
        <select aria-label="本机 Agent" value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
          <option value="">仅本地记录</option>
          {value && !agents.some((agent) => agent.id === value) && <option value={value} disabled>先前选择的 Agent 不可用</option>}
          {agents.map((agent) => (
            <option key={agent.id} value={agent.id} disabled={!isScreenshotAgent(agent)}>
              {agent.label} · {isScreenshotAgent(agent) ? "同意发送" : agentReason(agent)}
            </option>
          ))}
        </select>
      </label>
      <p className="field-hint">选择 Agent 即同意发送截图及前后讲解。课后汇总还会发送课内资料。CLI 可能联网并消耗账号额度。</p>
    </>
  )
}

function WikiSettings({ catalog, disabled, onSave }: {
  catalog: Catalog | null; disabled: boolean; onSave: SettingsProps["onSaveTarget"]
}) {
  const [open, setOpen] = useState(false)
  const [parent, setParent] = useState("")
  const [spaceId, setSpaceId] = useState("")
  const target = catalog?.target

  async function save(event: FormEvent): Promise<void> {
    event.preventDefault()
    if (!await onSave(parent, spaceId)) return
    setParent("")
    setSpaceId("")
    setOpen(false)
  }

  return (
    <div className="settings-group">
      <div className="group-heading">
        <h3>飞书知识库</h3>
        <button type="button" className="text-button" aria-expanded={open} onClick={() => setOpen(!open)} disabled={disabled || !catalog}>
          {open ? "收起" : target ? "修改" : "配置"}
        </button>
      </div>
      <p className="wiki-target">{target?.parent_title || "尚未配置父节点"}</p>
      {catalog?.health && !catalog.health.lark_available && <p className="field-hint">飞书 CLI 当前不可用。</p>}
      {open && (
        <form className="target-form" onSubmit={(event) => void save(event)}>
          <label className="field">
            <span>父节点链接或 token</span>
            <input type="password" autoComplete="off" required value={parent} disabled={disabled}
              onChange={(event) => setParent(event.target.value)} />
          </label>
          <label className="field">
            <span>空间 ID（可选）</span>
            <input type="password" inputMode="numeric" pattern="[0-9]+" autoComplete="off" value={spaceId} disabled={disabled}
              onChange={(event) => setSpaceId(event.target.value)} />
          </label>
          <button className="button apply-button" disabled={disabled} type="submit">验证并保存</button>
        </form>
      )}
    </div>
  )
}
