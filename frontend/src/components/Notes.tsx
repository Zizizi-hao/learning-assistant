import { useEffect, useState } from "react"
import { describeError, fetchNoteMarkdown } from "../api/client"
import type { Catalog, StudyView, WikiSync } from "../api/types"
import { canGenerateNote, canSyncNote, isActiveSync } from "../state/lessonDraft"
import { NoteMarkdown } from "./NoteMarkdown"
import { noteLabels, notePath, safeWikiUrl, syncLabels } from "./presentation"

type Preview = { sessionId: string; hash: string; markdown: string; error: string }

export function Notes({ view, catalog, busy, hasSynthesisAgent, onGenerate, onSync }: {
  view: StudyView | null; catalog: Catalog | null; busy: boolean; hasSynthesisAgent: boolean
  onGenerate: (withAgent: boolean) => void; onSync: () => void
}) {
  const [preview, setPreview] = useState<Preview | null>(null)
  const [version, setVersion] = useState(0)
  const id = view?.session.id
  const hash = view?.note.hash

  useEffect(() => {
    if (!id || !hash) return
    let cancelled = false
    void fetchNoteMarkdown(id).then(
      (markdown) => { if (!cancelled) setPreview({ sessionId: id, hash, markdown, error: "" }) },
      (error: unknown) => {
        if (!cancelled) setPreview({ sessionId: id, hash, markdown: "", error: describeError(error) })
      },
    )
    return () => { cancelled = true }
  }, [id, hash, version])

  const shown = preview?.sessionId === id && preview?.hash === hash ? preview : null
  const note = view?.note
  const generating = note?.state === "generating"
  const readyForGeneration = view ? canGenerateNote(view) : false
  const target = catalog?.target ?? null
  const currentSync = view?.syncs.find((sync) => sync.target_id === target?.id && sync.note_hash === hash)
  const syncBusy = view?.syncs.some(isActiveSync)
  const canSync = view && catalog?.health?.lark_available && canSyncNote(view, target) && currentSync?.state !== "succeeded"
  const syncLabel = currentSync?.state === "partial" || currentSync?.state === "unknown"
    ? "重新核验同步" : currentSync?.state === "failed" ? "重试同步" : "同步到飞书"

  return (
    <section className="panel notes-panel" aria-label="课后笔记">
      <div className="panel-heading">
        <h2>课后笔记</h2>
        {note && <span className={note.state === "ready" ? "status status-ok" : "status"}>{noteLabels[note.state]}</span>}
      </div>
      <div className="notes-content">
        <div className="note-actions">
          <button className="button" type="button" disabled={busy || !readyForGeneration} onClick={() => onGenerate(false)}>
            {hash ? "重新生成本地笔记" : "生成本地笔记"}
          </button>
          {hasSynthesisAgent && (
            <button className="button" type="button" disabled={busy || !readyForGeneration} onClick={() => onGenerate(true)}>
              使用 Agent 汇总
            </button>
          )}
          {id && hash && (
            <>
              <a className="button" href={notePath(id, "md")} download="note.md">下载 .md</a>
              <a className="button" href={notePath(id, "zip")} download="note.zip">下载 .zip</a>
            </>
          )}
        </div>
        {note?.error && <p className="inline-error">{note.error.message}</p>}
        {note?.state === "stale" && <p className="field-hint">课程素材有更新。重新生成后可同步新版，当前可下载上次生成的版本。</p>}
        {note?.warnings.length ? <ul className="note-warnings">{note.warnings.map((warning, index) => (
          <li key={index}>{warning.message}</li>
        ))}</ul> : null}
        <div className="sync-box">
          <div><strong>飞书知识库</strong><p className="field-hint">{target?.parent_title || "请在课程设置中配置父节点。"}</p></div>
          <button className="button button-primary" type="button" disabled={busy || !canSync} onClick={onSync}>
            {syncBusy ? "同步处理中…" : currentSync?.state === "succeeded" ? "已同步" : syncLabel}
          </button>
          {view?.syncs.length ? (
            <ul className="sync-list">
              {view.syncs.map((sync) => <SyncResult key={sync.id} sync={sync} current={sync.id === currentSync?.id} />)}
            </ul>
          ) : null}
        </div>
        {shown?.error ? (
          <div className="empty">
            <p>{shown.error}</p>
            <button className="button" type="button" onClick={() => { setPreview(null); setVersion((value) => value + 1) }}>重新加载预览</button>
          </div>
        ) : id && shown ? (
          <NoteMarkdown markdown={shown.markdown} sessionId={id} />
        ) : (
          <div className="empty">
            {(generating || hash) && <span className="spinner" />}
            <p>{generating ? "正在生成课后笔记…" : hash ? "正在加载 Markdown 预览…" : "结束听课后，课程资料会汇总为图文笔记。"}</p>
          </div>
        )}
      </div>
    </section>
  )
}

function SyncResult({ sync, current }: { sync: WikiSync; current: boolean }) {
  const url = safeWikiUrl(sync.url)
  const tone = sync.state === "succeeded" ? "status-ok"
    : sync.state === "failed" || sync.state === "partial" || sync.state === "unknown" ? "status-warning" : ""
  return (
    <li>
      <span className={`status ${tone}`}>{syncLabels[sync.state]}</span>
      {!current && <span className="muted">历史同步</span>}
      {url && <a href={url} target="_blank" rel="noreferrer">打开飞书文档 ↗</a>}
      {sync.error && <span className="inline-error">{sync.error.message}</span>}
    </li>
  )
}
