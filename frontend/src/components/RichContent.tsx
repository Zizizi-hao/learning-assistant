import katex from "katex"
import hljs from "highlight.js/lib/core"
import bash from "highlight.js/lib/languages/bash"
import c from "highlight.js/lib/languages/c"
import cpp from "highlight.js/lib/languages/cpp"
import java from "highlight.js/lib/languages/java"
import javascript from "highlight.js/lib/languages/javascript"
import json from "highlight.js/lib/languages/json"
import matlab from "highlight.js/lib/languages/matlab"
import powershell from "highlight.js/lib/languages/powershell"
import python from "highlight.js/lib/languages/python"
import rust from "highlight.js/lib/languages/rust"
import typescript from "highlight.js/lib/languages/typescript"
import { useMemo } from "react"

const languages = { bash, c, cpp, java, javascript, json, matlab, powershell, python, rust, typescript }
for (const [name, definition] of Object.entries(languages)) hljs.registerLanguage(name, definition)

export function Formula({ latex, display = true }: { latex: string; display?: boolean }) {
  const html = useMemo(() => {
    try {
      return katex.renderToString(latex, {
        displayMode: display,
        trust: false,
        throwOnError: true,
        strict: "ignore",
        maxSize: 20,
      })
    } catch {
      return null
    }
  }, [latex, display])

  if (html === null) return <code className={display ? "formula-text formula-block" : "formula-text"}>{latex}</code>
  return <span className={display ? "formula-block" : undefined} dangerouslySetInnerHTML={{ __html: html }} />
}

export function CodeBlock({ code, language }: { code: string; language: string }) {
  const highlighted = useMemo(() => {
    const name = language.trim().toLowerCase()
    if (!Object.hasOwn(languages, name) && !["js", "ts", "py", "sh", "c++", "m", "ps1"].includes(name)) return null
    if (!hljs.getLanguage(name)) return null
    return hljs.highlight(code, { language: name, ignoreIllegals: true }).value
  }, [code, language])
  return (
    <pre className="code-block">
      {highlighted !== null ? <code className="hljs" dangerouslySetInnerHTML={{ __html: highlighted }} /> : <code>{code}</code>}
    </pre>
  )
}
