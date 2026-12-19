import type { Element, Root, RootContent } from "hast"
import { memo } from "react"
import Markdown, { type Components } from "react-markdown"
import remarkGfm from "remark-gfm"
import remarkMath from "remark-math"
import { captureImagePath } from "./presentation"
import { CodeBlock, Formula } from "./RichContent"

const idPattern = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
const anchorPattern = new RegExp(`^<a id="(item-(?:segment|capture)-${idPattern})"></a>$`, "i")
const linkPattern = new RegExp(`^#item-(?:segment|capture)-${idPattern}$`, "i")
const imagePattern = new RegExp(`^images/(${idPattern})\\.png$`, "i")
const captureTimePattern = /^(?:\d{2,}:)?[0-5]\d:[0-5]\d(?= · 截图(?:：|$))/
const sectionClasses = new Map([
  ["核心结论", "note-conclusions"],
  ["分层总结", "note-summary"],
  ["截图精讲", "note-captures"],
])

function separateNoteAnchors(markdown: string): string {
  let fence = ""
  return markdown.split(/\r?\n/).map((line) => {
    const marker = line.match(/^ {0,3}(`{3,}|~{3,}|\$\$)\s*(.*)$/)
    if (marker) {
      const [, delimiter, suffix] = marker
      if (!fence) fence = delimiter
      else if (delimiter[0] === fence[0] && delimiter.length >= fence.length && !suffix) fence = ""
      return line
    }
    return !fence && anchorPattern.test(line) ? `\n${line}\n` : line
  }).join("\n")
}

function noteAnchor(node: RootContent): RootContent {
  let raw = node.type === "raw" ? node.value : ""
  if (node.type === "element" && node.tagName === "p" && node.children.every((child) => child.type === "raw")) {
    raw = node.children.map((child) => child.value).join("")
  }
  const anchor = raw.trim().match(anchorPattern)?.[1]
  return anchor ? { type: "element", tagName: "span", properties: { id: anchor }, children: [] } : node
}

function noteSection(heading: Element): Element | undefined {
  const [title] = heading.children
  if (heading.children.length !== 1 || title?.type !== "text") return
  if (title.value === "完整转写附录") {
    return {
      type: "element", tagName: "details", properties: { className: ["note-transcript"] },
      children: [{ type: "element", tagName: "summary", properties: {}, children: [title] }],
    }
  }
  const className = sectionClasses.get(title.value)
  if (className) {
    return { type: "element", tagName: "section", properties: { className: [className] }, children: [heading] }
  }
}

function styleCaptureTime(heading: Element): void {
  const [label, ...rest] = heading.children
  if (label?.type !== "text") return
  const time = label.value.match(captureTimePattern)?.[0]
  if (!time) return
  heading.children = [
    { type: "element", tagName: "span", properties: { className: ["note-timecode"] }, children: [{ type: "text", value: time }] },
    { type: "text", value: label.value.slice(time.length) },
    ...rest,
  ]
}

function prepareNotePreview() {
  return (tree: Root): void => {
    const blocks: RootContent[] = []
    let section: Element | undefined
    for (const child of tree.children) {
      const node = noteAnchor(child)
      if (node.type === "element" && node.tagName === "h2") {
        section = noteSection(node)
        blocks.push(section ?? node)
        continue
      }
      const classes = section?.properties.className
      if (node.type === "element" && node.tagName === "h3" && Array.isArray(classes) && classes.includes("note-captures")) {
        styleCaptureTime(node)
      }
      if (section && node.type !== "doctype") section.children.push(node)
      else blocks.push(node)
    }
    tree.children = blocks
  }
}

const components: Components = {
  a: ({ href, children }) => href ? (
    <a href={href} onClick={(event) => {
      if (!linkPattern.test(href)) return
      const preview = event.currentTarget.closest(".markdown-preview")
      const target = preview?.querySelector(href)
      const appendix = target?.closest<HTMLDetailsElement>("details.note-transcript")
      if (appendix) appendix.open = true
    }}>{children}</a>
  ) : <span>{children}</span>,
  img: ({ src, alt }) => src ? <img src={src} alt={alt ?? ""} loading="lazy" /> : <span>{alt}</span>,
  table: ({ children }) => <div className="table-scroll"><table>{children}</table></div>,
  pre: ({ node, children }) => {
    const code = node?.children[0]
    if (code?.type !== "element" || code.tagName !== "code") return <pre>{children}</pre>
    const classes = code.properties.className
    const language = Array.isArray(classes) ? classes.find((name) => String(name).startsWith("language-")) : undefined
    if (String(language).toLowerCase() === "language-mermaid") return null
    const source = code.children.map((item) => item.type === "text" ? item.value : "").join("").replace(/\n$/, "")
    if (Array.isArray(classes) && classes.includes("math-display")) return <Formula latex={source} />
    return <CodeBlock language={String(language ?? "").replace(/^language-/, "")} code={source} />
  },
  code: ({ className, children }) => className?.split(" ").includes("math-inline")
    ? <Formula display={false} latex={String(children)} />
    : <code>{children}</code>,
}

export const NoteMarkdown = memo(function NoteMarkdown({ markdown, sessionId }: { markdown: string; sessionId: string }) {
  return (
    <article className="markdown-preview">
      <Markdown skipHtml remarkPlugins={[remarkGfm, remarkMath]} rehypePlugins={[prepareNotePreview]}
        components={components} urlTransform={(url, attribute) => {
          if (attribute === "href" && linkPattern.test(url)) return url
          const captureId = attribute === "src" ? url.match(imagePattern)?.[1] : undefined
          return captureId ? captureImagePath(sessionId, captureId) : undefined
        }}>
        {separateNoteAnchors(markdown)}
      </Markdown>
    </article>
  )
})
