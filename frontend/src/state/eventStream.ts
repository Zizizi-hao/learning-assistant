import { ApiError, buildEventSocketUrl, fetchSnapshot, isServerEvent } from "../api/client"
import type { ServerEvent, Snapshot } from "../api/types"

export type ConnectionState = "idle" | "connecting" | "connected" | "reconnecting" | "syncing" | "missing"

type StreamOptions = {
  sessionId: string
  getSequence: () => number
  onEvent: (event: ServerEvent) => boolean
  onSnapshot: (snapshot: Snapshot, resetCursor: boolean) => void
  onDisconnect: () => void
  onStatus: (state: ConnectionState) => void
}

export function startEventStream(options: StreamOptions): () => void {
  let stopped = false
  let socket: WebSocket | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let delay = 1_000

  function retireSocket(): void {
    const current = socket
    socket = null
    current?.close()
  }

  function schedule(retry: () => void): void {
    options.onStatus("reconnecting")
    timer = setTimeout(retry, delay)
    delay = Math.min(delay * 2, 8_000)
  }

  async function recover(resetCursor: boolean): Promise<void> {
    options.onStatus("syncing")
    try {
      const snapshot = await fetchSnapshot(options.sessionId)
      if (stopped) return
      options.onSnapshot(snapshot, resetCursor)
      connect()
    } catch (error) {
      if (stopped) return
      if (error instanceof ApiError && error.status === 404) options.onStatus("missing")
      else schedule(() => void recover(resetCursor))
    }
  }

  function connect(): void {
    const current = new WebSocket(buildEventSocketUrl(options.sessionId, options.getSequence()))
    socket = current
    let openedAt = 0

    current.addEventListener("open", () => {
      if (socket !== current) return
      openedAt = Date.now()
      options.onStatus("connected")
    })
    current.addEventListener("message", (message) => {
      if (socket !== current) return
      let payload: unknown
      try {
        payload = JSON.parse(message.data)
      } catch {
        return
      }
      if (!isServerEvent(payload) || payload.session_id !== options.sessionId) return
      if (options.onEvent(payload)) {
        retireSocket()
        options.onDisconnect()
        void recover(false)
      } else {
        delay = 1_000
      }
    })
    current.addEventListener("close", (event) => {
      if (socket !== current) return
      socket = null
      options.onDisconnect()
      if (event.code === 4404) {
        options.onStatus("missing")
      } else if (event.code === 4409) {
        void recover(true)
      } else {
        if (openedAt && Date.now() - openedAt >= 8_000) delay = 1_000
        schedule(connect)
      }
    })
  }

  options.onStatus("connecting")
  connect()
  return () => {
    stopped = true
    clearTimeout(timer)
    retireSocket()
  }
}
