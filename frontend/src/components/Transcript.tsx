import { useLayoutEffect, useRef } from "react"
import type { Gap, Segment, StudyView } from "../api/types"
import { audioLabels, formatTime, languageLabels } from "./presentation"

export function GapMessage({ gap }: { gap: Gap }) {
  return (
    <div className="gap-message">
      <span className="status status-warning">音频缺口</span>
      <span>{formatTime(gap.start_ms, true)} – {formatTime(gap.end_ms, true)} · {gap.source === "loopback" ? "系统声音" : "麦克风"}</span>
      <span>{gap.reason}</span>
    </div>
  )
}

function TranscriptLine({ segment, partial }: { segment: Segment; partial: boolean }) {
  return (
    <div className={partial ? "transcript-line transcript-partial" : "transcript-line"}
      id={partial ? undefined : `transcript-${segment.id}`} tabIndex={partial ? undefined : -1}>
      <div className="line-meta">
        <time>{formatTime(segment.start_ms)}</time>
        <span>{partial ? "转写中" : `${languageLabels[segment.lang]} · ${audioLabels[segment.source]}`}</span>
      </div>
      <p>{segment.text}</p>
    </div>
  )
}

export function Transcript({ view }: { view: StudyView | null }) {
  const list = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const { segments, partials, gaps } = view ?? {}
  const sessionId = view?.session.id
  const entries = [
    ...(segments ?? []).map((segment) => ({ at: segment.start_ms, segment, partial: false } as const)),
    ...(partials ?? []).map((segment) => ({ at: segment.start_ms, segment, partial: true } as const)),
    ...(gaps ?? []).map((gap) => ({ at: gap.start_ms, gap } as const)),
  ].sort((left, right) => left.at - right.at)

  useLayoutEffect(() => {
    follow.current = true
  }, [sessionId])

  useLayoutEffect(() => {
    if (follow.current && list.current) list.current.scrollTop = list.current.scrollHeight
  }, [segments, partials, gaps, sessionId])

  return (
    <section className="panel transcript-panel" aria-label="实时字幕">
      <div className="panel-heading">
        <h2>实时字幕</h2>
        <span className="muted">{segments?.length ?? 0} 段定稿</span>
      </div>
      <div className="transcript-scroll" ref={list} tabIndex={0} aria-label="字幕与音频缺口"
        onScroll={(event) => {
          const scroll = event.currentTarget
          follow.current = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 48
        }}>
        {entries.length ? entries.map((entry) => "segment" in entry ? (
          <TranscriptLine key={entry.segment.id} segment={entry.segment} partial={entry.partial} />
        ) : (
          <GapMessage key={`${entry.gap.source}-${entry.gap.start_ms}-${entry.gap.end_ms}-${entry.gap.reason}`} gap={entry.gap} />
        )) : (
          <div className="empty">
            <span className="empty-icon icon-wave" aria-hidden="true"><i /><i /><i /><i /><i /></span>
            <p>{view?.session.state === "recording" ? "等待讲解…" : view ? "这堂课暂无定稿字幕" : "开始听课后，字幕会出现在这里"}</p>
          </div>
        )}
      </div>
    </section>
  )
}
