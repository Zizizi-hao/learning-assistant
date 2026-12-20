import { afterEach, describe, expect, it, vi } from "vitest"
import {
  acceptCandidate, clearMonitorRegion, dismissCandidate, dismissCandidates, fetchAutoCapture,
  selectMonitorRegion, setAutoCaptureEnabled,
} from "./client"

afterEach(() => vi.unstubAllGlobals())

describe("自动候选接口", () => {
  it("监视区由服务端选择，读取、选区、清除和开关均使用全局路径", async () => {
    const status = { enabled: false, state: "disabled", region: null, message: null }
    const fetchMock = vi.fn(async (_path: string, _init: RequestInit) => Response.json(status))
    vi.stubGlobal("fetch", fetchMock)
    expect(await fetchAutoCapture()).toEqual(status)
    await selectMonitorRegion()
    await clearMonitorRegion()
    await setAutoCaptureEnabled(true)
    expect(fetchMock.mock.calls).toHaveLength(4)
    const calls = fetchMock.mock.calls
    expect(calls.map(([path, init]) => [path, init.method, init.body])).toEqual([
      ["/api/v1/auto-capture", "GET", undefined],
      ["/api/v1/auto-capture/select", "POST", "{}"],
      ["/api/v1/auto-capture/clear", "POST", "{}"],
      ["/api/v1/auto-capture", "PUT", '{"enabled":true}'],
    ])
    expect(new Headers(calls[1][1].headers).get("Idempotency-Key")).toBeTruthy()
  })

  it("仅留原图明确传 null Agent，解析携带授权，忽略走专用路由", async () => {
    const fetchMock = vi.fn(async (_path: string, _init: RequestInit) => Response.json({}))
    vi.stubGlobal("fetch", fetchMock)
    await acceptCandidate("s", "c", null)
    await acceptCandidate("s", "c", { id: "codex", allow_send: true })
    await dismissCandidate("s", "c")
    await dismissCandidates("s")
    expect(fetchMock.mock.calls.map(([path, init]) => [path, init.method, JSON.parse(String(init.body))])).toEqual([
      ["/api/v1/sessions/s/captures/c/accept", "POST", { agent: null }],
      ["/api/v1/sessions/s/captures/c/accept", "POST", { agent: { id: "codex", allow_send: true } }],
      ["/api/v1/sessions/s/captures/c/dismiss", "POST", {}],
      ["/api/v1/sessions/s/captures/dismiss-candidates", "POST", {}],
    ])
    expect(new Set(fetchMock.mock.calls.map(([, init]) => new Headers(init.headers).get("Idempotency-Key"))).size).toBe(4)
  })
})
