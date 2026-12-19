import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import * as client from "../api/client"
import type { Snapshot } from "../api/types"
import { startEventStream } from "./eventStream"

class FakeSocket extends EventTarget {
  static opened: FakeSocket[] = []

  constructor(readonly url: string) {
    super()
    FakeSocket.opened.push(this)
  }

  close(code = 1006) {
    const event = Object.assign(new Event("close"), { code })
    this.dispatchEvent(event)
  }

  sendEvent(sequence: number, sessionId = "lesson") {
    const data = JSON.stringify({ session_id: sessionId, seq: sequence, type: "session.updated", at_ms: 0, data: {} })
    this.dispatchEvent(new MessageEvent("message", { data }))
  }
}

const sockets = FakeSocket.opened
const current = () => sockets[sockets.length - 1]
let stop: (() => void) | undefined

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal("WebSocket", FakeSocket)
  vi.stubGlobal("window", { location: { protocol: "http:", host: "127.0.0.1:8765" } })
})

afterEach(() => {
  stop?.()
  sockets.length = 0
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe("课程 WebSocket", () => {
  it("断线清理临时字幕，按 1、2、4、8 秒退避并沿用游标", async () => {
    const onDisconnect = vi.fn()
    stop = startEventStream({
      sessionId: "lesson", getSequence: () => 5, onEvent: () => false,
      onDisconnect, onSnapshot: vi.fn(), onStatus: vi.fn(),
    })
    for (const [index, delay] of [1_000, 2_000, 4_000, 8_000, 8_000].entries()) {
      expect(current().url).toMatch(/\?after=5$/)
      current().close()
      await vi.advanceTimersByTimeAsync(delay - 1)
      expect(sockets).toHaveLength(index + 1)
      await vi.advanceTimersByTimeAsync(1)
      expect(sockets).toHaveLength(index + 2)
    }
    expect(onDisconnect).toHaveBeenCalledTimes(5)
  })

  it("缺号或游标失效时重拉快照，并以新游标接收事件", async () => {
    let sequence = 3
    const statuses = vi.fn()
    const readSnapshot = vi.spyOn(client, "fetchSnapshot")
      .mockResolvedValueOnce({ seq: 7 } as Snapshot)
      .mockResolvedValueOnce({ seq: 2 } as Snapshot)
    const onSnapshot = vi.fn((snapshot: Snapshot) => { sequence = snapshot.seq })
    const onEvent = vi.fn(() => true)
    stop = startEventStream({
      sessionId: "lesson", getSequence: () => sequence, onEvent,
      onDisconnect: vi.fn(), onSnapshot, onStatus: statuses,
    })
    current().sendEvent(5, "another-lesson")
    expect(onEvent).not.toHaveBeenCalled()
    current().sendEvent(5)
    await vi.advanceTimersByTimeAsync(0)
    expect(readSnapshot).toHaveBeenCalledWith("lesson")
    expect(onSnapshot).toHaveBeenNthCalledWith(1, { seq: 7 }, false)
    expect(current().url).toMatch(/\?after=7$/)
    current().close(4409)
    await vi.advanceTimersByTimeAsync(0)
    expect(onSnapshot).toHaveBeenNthCalledWith(2, { seq: 2 }, true)
    expect(current().url).toMatch(/\?after=2$/)
    current().close(4404)
    await vi.advanceTimersByTimeAsync(8_000)
    expect(statuses).toHaveBeenLastCalledWith("missing")
    expect(sockets).toHaveLength(3)
  })
})
