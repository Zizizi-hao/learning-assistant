import { lazy, Suspense, useState, type MouseEvent } from "react"
import type { Analysis, Capture, StudyView } from "../api/types"
import { canAcceptCandidate, canRetryCapture } from "../state/lessonDraft"
import { analysisLabels, captureImagePath, captureLabels, formatTime, groupCaptures } from "./presentation"
import { GapMessage } from "./Transcript"

const Formula = lazy(async () => ({ default: (await import("./RichContent")).Formula }))
const CodeBlock = lazy(async () => ({ default: (await import("./RichContent")).CodeBlock }))

type CandidateActions = {
  onAccept: (id: string, analyze: boolean) => void
  onDismiss: (id: string) => void
  onDismissAll: () => void
}

export type CaptureFilter = "accepted" | "candidates"

export function CandidateBadge({ count, showZero = false }: { count: number; showZero?: boolean }) {
  return count > 0 || showZero ? <span className="candidate-badge" title={`${count} 张 AI 候选待采纳`} aria-label={`${count} 张 AI 候选待采纳`}>{count}</span> : null
}

export function Captures({ view, disabled, hasAgent, onRetry, onAccept, onDismiss, onDismissAll, filter, onFilterChange, compact = false }: {
  view: StudyView | null; disabled: boolean; hasAgent: boolean; onRetry: (id: string) => void; compact?: boolean
  filter: CaptureFilter; onFilterChange: (filter: CaptureFilter) => void
} & CandidateActions) {
  const { accepted, candidates } = groupCaptures(view?.captures ?? [])
  const showCandidates = !compact && filter === "candidates"
  const visible = showCandidates ? candidates : accepted
  return (
    <section className="panel captures-panel" aria-label="截图解析">
      <div className="panel-heading">
        <h2>截图解析</h2><span className="muted">{visible.length} 张</span>
      </div>
      {!compact && (
        <div className="capture-filter">
          <div className="capture-filter-tabs" role="group" aria-label="截图筛选">
            <button type="button" aria-pressed={!showCandidates} onClick={() => onFilterChange("accepted")}>已采纳</button>
            <button type="button" aria-pressed={showCandidates} onClick={() => onFilterChange("candidates")}>
              AI 候选 <CandidateBadge count={candidates.length} showZero />
            </button>
          </div>
          {showCandidates && candidates.length > 0 && (
            <button className="text-button" type="button" disabled={disabled} onClick={onDismissAll}>忽略全部候选</button>
          )}
        </div>
      )}
      {view && visible.length ? (
        <div className="capture-list">
          {[...visible].reverse().map((capture) => (
            <CaptureCard key={capture.id} capture={capture} sessionId={view.session.id}
              canRetry={canRetryCapture(view, capture)} canAccept={canAcceptCandidate(view, capture)} disabled={disabled}
              hasAgent={hasAgent} onRetry={onRetry} onAccept={onAccept} onDismiss={onDismiss} />
          ))}
        </div>
      ) : (
        <div className="empty">
          <span className="empty-icon icon-frame" aria-hidden="true" />
          <p>{showCandidates ? "暂无待采纳候选" : "框选结构图、公式或代码"}</p>
          <small>{showCandidates ? "自动候选截图将在这里等待你的决定。" : "原图和相关讲解会保存在图卡中。"}</small>
        </div>
      )}
    </section>
  )
}

const triggerLabels = { visual: "视觉变化", speech: "语音重点", both: "双信号推荐" }

function CaptureCard({ capture, sessionId, canRetry, canAccept, disabled, hasAgent, onRetry, onAccept, onDismiss }: {
  capture: Capture; sessionId: string; canRetry: boolean
  canAccept: boolean; disabled: boolean; hasAgent: boolean; onRetry: (id: string) => void
} & Pick<CandidateActions, "onAccept" | "onDismiss">) {
  const [expanded, setExpanded] = useState(true)
  const candidate = capture.state === "candidate"
  const pending = capture.state === "selecting" || capture.state === "waiting_context" || capture.state === "analyzing"
  const image = capture.image_path || capture.image_url ? captureImagePath(sessionId, capture.id) : null
  const automatic = candidate || capture.source === "auto"
  const title = capture.analysis?.title || (candidate ? "自动候选截图" : automatic ? "自动截图" : "框选截图")
  const stateLabel = automatic && capture.state === "skipped" ? "仅保留原图" : captureLabels[capture.state]
  return (
    <article className="capture-card">
      <button type="button" className="capture-heading" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <span>
          <strong>{title}</strong>
          <small>{capture.at_ms === null ? "" : `${formatTime(capture.at_ms, true)} · `}{stateLabel}</small>
        </span>
        <span aria-hidden="true">{expanded ? "−" : "+"}</span>
      </button>
      {expanded && (
        <div className="capture-content" aria-busy={pending}>
          {automatic && capture.trigger && (
            <div className="capture-trigger">
              <span className="status">{triggerLabels[capture.trigger]}</span>
              {capture.trigger_reason && <span>{capture.trigger_reason}</span>}
            </div>
          )}
          {image && (
            <figure>
              <a href={image} target="_blank" rel="noreferrer" aria-label="在新标签页打开原图">
                <img src={image} alt={`${title}原图`} loading="lazy" />
              </a>
              {capture.width && capture.height && <figcaption>原图 · {capture.width} × {capture.height}</figcaption>}
            </figure>
          )}
          {pending && <p className="progress" role="status"><span className="spinner" />{captureLabels[capture.state]}…</p>}
          {capture.error && <p className="inline-error">{capture.error.message}</p>}
          {capture.analysis && (
            <Suspense fallback={<p className="progress" role="status"><span className="spinner" />正在加载解析内容…</p>}>
              <AnalysisDetails analysis={capture.analysis} agentId={capture.agent_id} />
            </Suspense>
          )}
          {capture.context && (
            <details className="capture-context">
              <summary>前后讲解 · {formatTime(capture.context.start_ms, true)} – {formatTime(capture.context.end_ms, true)}</summary>
              {capture.context.segments.length ? (
                <ol>
                  {capture.context.segments.map((segment) => (
                    <li key={segment.id}>
                      <time>{formatTime(segment.start_ms, true)} – {formatTime(segment.end_ms, true)}</time>
                      <p>{segment.text}</p>
                    </li>
                  ))}
                </ol>
              ) : <p className="muted">窗口内暂无定稿讲解。</p>}
              {capture.context.gaps.map((gap, index) => <GapMessage key={index} gap={gap} />)}
            </details>
          )}
          {candidate && (
            <div className="capture-actions">
              <button className="button button-primary" type="button" disabled={disabled || !canAccept || !hasAgent}
                onClick={() => onAccept(capture.id, true)}>采纳并解析</button>
              <button className="button" type="button" disabled={disabled || !canAccept}
                onClick={() => onAccept(capture.id, false)}>仅保留原图</button>
              <button className="text-button" type="button" disabled={disabled}
                onClick={() => onDismiss(capture.id)}>忽略</button>
              {!hasAgent && <small>解析前请在课程设置中选择 Agent。</small>}
            </div>
          )}
          {canRetry && (
            <div className="capture-actions">
              <button className="button" type="button" disabled={disabled || !hasAgent} onClick={() => onRetry(capture.id)}>
                {capture.state === "skipped" ? "解析截图" : "重试解析"}
              </button>
              {!hasAgent && <small>请先在课程设置中选择 Agent。</small>}
            </div>
          )}
        </div>
      )}
    </article>
  )
}

function jumpToEvidence(event: MouseEvent<HTMLAnchorElement>, evidenceId: string): void {
  event.preventDefault()
  const segment = event.currentTarget.ownerDocument.getElementById(`transcript-${evidenceId}`)
  segment?.scrollIntoView({ block: "center" })
  segment?.focus({ preventScroll: true })
}

function AnalysisDetails({ analysis, agentId }: { analysis: Analysis; agentId: string | null }) {
  return (
    <div className="analysis-content">
      <div className="analysis-type">
        <span className="status">{analysisLabels[analysis.kind]}</span>
        {agentId && <span className="muted">{agentId}</span>}
      </div>
      {analysis.summary && <p>{analysis.summary}</p>}
      {analysis.parts.length > 0 && (
        <section>
          <h3>零部件</h3>
          <div className="table-scroll">
            <table>
              <thead><tr><th scope="col">名称</th><th scope="col">位置</th><th scope="col">功能</th></tr></thead>
              <tbody>{analysis.parts.map((part, index) => (
                <tr key={index}><td>{part.name}</td><td>{part.location}</td><td>{part.function}</td></tr>
              ))}</tbody>
            </table>
          </div>
        </section>
      )}
      {analysis.relations.length > 0 && (
        <section>
          <h3>结构关系</h3>
          <div className="table-scroll">
            <table>
              <thead><tr><th scope="col">起点</th><th scope="col">终点</th><th scope="col">关系</th></tr></thead>
              <tbody>{analysis.relations.map((relation, index) => (
                <tr key={index}><td>{relation.from}</td><td>{relation.to}</td><td>{relation.description}</td></tr>
              ))}</tbody>
            </table>
          </div>
        </section>
      )}
      {analysis.formulas.length > 0 && (
        <section>
          <h3>公式与推导</h3>
          {analysis.formulas.map((formula, index) => (
            <div key={index}>
              <Formula latex={formula.latex} />
              {formula.explanation && <p>{formula.explanation}</p>}
              {formula.symbols.length > 0 && <ul>{formula.symbols.map((symbol, i) => <li key={i}>{symbol}</li>)}</ul>}
            </div>
          ))}
        </section>
      )}
      {analysis.code_blocks.length > 0 && (
        <section>
          <h3>代码与解读</h3>
          {analysis.code_blocks.map((code, index) => (
            <div key={index}>
              {code.language && <span className="muted">{code.language}</span>}
              <CodeBlock language={code.language} code={code.code} />
              {code.explanation && <p>{code.explanation}</p>}
            </div>
          ))}
        </section>
      )}
      {analysis.context_link && <section><h3>讲解关联</h3><p>{analysis.context_link}</p></section>}
      {analysis.evidence_ids.length > 0 && (
        <section><h3>证据段</h3><ul className="evidence-list">{analysis.evidence_ids.map((id, index) => (
          <li key={index}>
            <a href={`#transcript-${id}`} onClick={(event) => jumpToEvidence(event, id)}>{id.slice(0, 8)}</a>
          </li>
        ))}</ul></section>
      )}
      {analysis.uncertainties.length > 0 && (
        <section className="uncertainties">
          <h3>不确定内容</h3><ul>{analysis.uncertainties.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </section>
      )}
    </div>
  )
}
