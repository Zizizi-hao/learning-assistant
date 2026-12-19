import { useCallback, useEffect, useRef, useState } from "react"

type FloatingWindow = { window: Window; container: HTMLElement }

export function useStudyWindow() {
  const [compact, setCompact] = useState(false)
  const [floating, setFloating] = useState<FloatingWindow | null>(null)
  const [opening, setOpening] = useState(false)
  const [fallback, setFallback] = useState(false)
  const floatingRef = useRef<FloatingWindow | null>(null)
  const openingRef = useRef(false)

  useEffect(() => () => {
    floatingRef.current?.window.close()
  }, [])

  const close = useCallback(() => {
    const current = floatingRef.current
    floatingRef.current = null
    setFloating(null)
    current?.window.close()
  }, [])

  async function open(): Promise<void> {
    if (floatingRef.current || openingRef.current) return
    const pip = window.documentPictureInPicture
    let popup: Window | undefined
    openingRef.current = true
    setOpening(true)
    try {
      if (!pip) throw new Error("Document Picture-in-Picture unavailable")
      popup = await pip.requestWindow({ width: 420, height: 720 })
      popup.document.title = "伴学悬浮窗"
      popup.document.documentElement.lang = "zh-CN"
      const base = popup.document.createElement("base")
      base.href = new URL("/", window.location.href).href
      popup.document.head.append(base)
      for (const style of document.querySelectorAll<HTMLLinkElement | HTMLStyleElement>('link[rel="stylesheet"], style')) {
        const copy = style.cloneNode(true) as HTMLLinkElement | HTMLStyleElement
        if (style instanceof HTMLLinkElement && copy instanceof HTMLLinkElement) copy.href = style.href
        popup.document.head.append(copy)
      }
      const container = popup.document.createElement("div")
      popup.document.body.append(container)
      const active = { window: popup, container }
      floatingRef.current = active
      popup.addEventListener("pagehide", () => {
        if (floatingRef.current !== active) return
        floatingRef.current = null
        setFloating(null)
      }, { once: true })
      setFloating(active)
      setFallback(false)
    } catch {
      popup?.close()
      setCompact(true)
      setFallback(true)
    } finally {
      openingRef.current = false
      setOpening(false)
    }
  }

  function toggleCompact(): void {
    setCompact(!compact)
    setFallback(false)
  }

  return { compact, floating, opening, fallback, open, close, toggleCompact }
}

export function useCaptureShortcut(popup: Window | undefined, enabled: boolean, onCapture: () => void): void {
  useEffect(() => {
    if (!enabled) return
    const handle = (event: KeyboardEvent) => {
      if (!event.ctrlKey || !event.shiftKey || event.altKey || event.metaKey || event.repeat || event.isComposing
        || event.defaultPrevented || event.key.toLowerCase() !== "s") return
      const target = event.target as HTMLElement | null
      if (!target?.ownerDocument?.hasFocus() || target.isContentEditable || target.closest("input, textarea, select, [role=textbox]")) return
      event.preventDefault()
      onCapture()
    }
    window.addEventListener("keydown", handle)
    popup?.addEventListener("keydown", handle)
    return () => {
      window.removeEventListener("keydown", handle)
      popup?.removeEventListener("keydown", handle)
    }
  }, [popup, enabled, onCapture])
}
