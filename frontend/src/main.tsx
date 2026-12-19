import { createRoot } from "react-dom/client"
import "katex/dist/katex.min.css"
import "highlight.js/styles/github-dark.css"
import "./styles.css"
import { App } from "./App"

const container = document.getElementById("root")
if (!container) throw new Error("Missing application root")
createRoot(container).render(<App />)
