import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { NoteMarkdown } from "./NoteMarkdown"
import { Formula } from "./RichContent"

const captureId = "00000000-0000-4000-8000-000000000020"

describe("图文笔记预览", () => {
  it("突出新版核心结论和分层总结，仅给截图时间码加样式，并默认收起转写附录", () => {
    const segmentAnchor = "item-segment-00000000-0000-4000-8000-000000000021"
    const secondCaptureId = "00000000-0000-4000-8000-000000000022"
    const markdown = [
      "# 控制课程", "", "> AI 生成，请核对原始资料。", "",
      "## 核心结论", "", "- 先确定反馈方向。", "",
      "## 分层总结", "", "总述。", "", "- **闭环控制**", "  - 比较设定值与实际输出。", "",
      "## 截图精讲", "", `<a id="item-capture-${captureId}"></a>`, "### 03:05 · 截图：PID 公式", "",
      `![原图](images/${captureId}.png)`, "", "> 讲解关联：积分项用于消除稳态误差。", "",
      `**证据段**：[打开原文](#${segmentAnchor})`, "",
      `<a id="item-capture-${secondCaptureId}"></a>`, "### 01:12:45 · 截图：控制代码", "",
      `![原图](images/${secondCaptureId}.png)`, "", "## 待研究问题", "", "### 03:05 · 截图：表述示例", "",
      "## 完整转写附录", "", `<a id="${segmentAnchor}"></a>`, "转写原文。",
    ].join("\n")
    const html = renderToStaticMarkup(createElement(NoteMarkdown, { markdown, sessionId: "lesson" }))

    expect(html).toContain('<section class="note-conclusions"><h2>核心结论</h2>')
    expect(html).toMatch(/<section class="note-summary">[\s\S]*<strong>闭环控制<\/strong>\s*<ul>\s*<li>比较设定值与实际输出。/)
    expect(html).toContain('<section class="note-captures"><h2>截图精讲</h2>')
    expect(html).toContain('<h3><span class="note-timecode">03:05</span> · 截图：PID 公式</h3>')
    expect(html).toContain('<h3><span class="note-timecode">01:12:45</span> · 截图：控制代码</h3>')
    expect(html).toContain('<h3>03:05 · 截图：表述示例</h3>')
    expect(html).toContain('<blockquote>\n<p>讲解关联：积分项用于消除稳态误差。</p>')
    expect(html).toContain(`href="#${segmentAnchor}"`)
    expect(html).toContain(`id="item-capture-${captureId}"`)
    expect(html).toMatch(new RegExp(`<details class="note-transcript"><summary>完整转写附录</summary>[\\s\\S]*id="${segmentAnchor}"[\\s\\S]*转写原文。[\\s\\S]*</details>`))
  })

  it("保留模板锚点，恢复原图并渲染表格、公式和代码", () => {
    const anchor = `item-capture-${captureId}`
    const markdown = [
      `[打开截图](#${anchor})`, "", `<a id="${anchor}"></a>`, "### PID 公式", "",
      `![原图](images/${captureId}.png)`, "", "| 名称 | 位置 |", "| --- | --- |", "| 转子 | 内侧 |",
      "", "$$", String.raw`K_i\int_0^t e(\tau)\,d\tau`, "$$", "",
      "```python", "def calculate():", "    return 42", "```", "",
      "## 完整转写附录", "", "旧版附录内容。", "", "## 警告与缺口", "", "音频缺口。",
    ].join("\n")
    const html = renderToStaticMarkup(createElement(NoteMarkdown, { markdown, sessionId: "lesson" }))
    expect(html).toContain(`href="#${anchor}"`)
    expect(html).toContain(`id="${anchor}"`)
    expect(html).toContain("<h3>PID 公式</h3>")
    expect(html).toContain(`src="/api/v1/sessions/lesson/captures/${captureId}/image"`)
    expect(html).toContain("<table>")
    expect(html).toContain("katex-display")
    expect(html).toContain("hljs-keyword")
    expect(html).toMatch(/旧版附录内容。[\s\S]*<\/details><h2>警告与缺口<\/h2>/)
  })

  it("忽略原始 HTML、外部图像、外部链接与非课程图片路径", () => {
    const markdown = '<img src="https://example.invalid/pixel">\n\n![外部图](https://example.invalid/pixel)\n\n'
      + '![其他图](../note.md)\n\n[外部链接](https://example.invalid)'
    const html = renderToStaticMarkup(createElement(NoteMarkdown, { markdown, sessionId: "lesson" }))
    expect(html).not.toMatch(/<(img|a)\b|example\.invalid|\.\.\/note\.md/)
    expect(html).toContain("外部链接")
  })

  it("省略 Mermaid 代码围栏并保留相邻正文", () => {
    const markdown = "前文\n\n```mermaid\nflowchart TD\nA --> B\n```\n\n后文"
    const html = renderToStaticMarkup(createElement(NoteMarkdown, { markdown, sessionId: "lesson" }))
    expect(html).toContain("<p>前文</p>")
    expect(html).toContain("<p>后文</p>")
    expect(html).not.toMatch(/<pre|flowchart TD/)
  })

  it("无效公式显示原文，禁用可生成外链或外部图片的命令", () => {
    const invalid = renderToStaticMarkup(createElement(Formula, { latex: String.raw`\badcommand{O_2}` }))
    expect(invalid).toContain("formula-text")
    expect(invalid).toContain(String.raw`\badcommand{O_2}`)
    const commands = String.raw`\href{https://example.invalid}{点击} + \includegraphics{https://example.invalid}`
    const html = renderToStaticMarkup(createElement(Formula, { latex: commands }))
    expect(html).not.toMatch(/<(a|img)\b/)
  })
})
