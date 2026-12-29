// @vitest-environment jsdom
import { readFileSync } from "node:fs"
import { afterEach, beforeEach, expect, test, vi } from "vitest"

const api = vi.hoisted(() => vi.fn())
vi.mock("@/api", () => ({ request: api }))

const key = "jarvis-webchat-theme"
const root = document.documentElement
const bootstrap = readFileSync("public-web/assets/appearance-v1.js", "utf8")
let light: boolean
let schemeChanged: () => void

beforeEach(() => {
  vi.useFakeTimers()
  vi.resetModules()
  api.mockReset()
  localStorage.clear()
  delete root.dataset.importAppearance
  delete root.dataset.theme
  root.dataset.appearance = "unset"
  root.dataset.pageKey = "test-page"
  light = true
  vi.stubGlobal("matchMedia", () => ({
    get matches() { return light },
    addEventListener: (_: string, listener: () => void) => { schemeChanged = listener },
  }))
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

test("the first paint imports the old browser preference only when the desktop has no choice", async () => {
  localStorage.setItem(key, "light")
  window.eval(bootstrap)
  expect(root.dataset.theme).toBe("light")
  api.mockResolvedValue({ appearance: "light" })
  const { initialiseWebTheme } = await import("./webTheme")
  initialiseWebTheme()
  await vi.advanceTimersByTimeAsync(0)
  expect(api).toHaveBeenCalledWith("POST", "/api/appearance", {
    appearance: "light", previous: "unset", page: "test-page",
  })
  expect(localStorage.getItem(key)).toBeNull()
})

test("a deliberate desktop dark choice wins even before React mounts", async () => {
  localStorage.setItem(key, "light")
  root.dataset.appearance = "dark"
  window.eval(bootstrap)
  expect(root.dataset.theme).toBe("dark")
  const { initialiseWebTheme } = await import("./webTheme")
  initialiseWebTheme()
  expect(localStorage.getItem(key)).toBeNull()
  expect(api).not.toHaveBeenCalled()
})

test("Match system follows changes until a saved desktop preference arrives", async () => {
  root.dataset.appearance = "system"
  window.eval(bootstrap)
  expect(root.dataset.theme).toBe("light")
  const { initialiseWebTheme, webTheme } = await import("./webTheme")
  initialiseWebTheme()
  light = false
  schemeChanged()
  expect(webTheme()).toBe("system")
  expect(root.dataset.theme).toBe("dark")
  api.mockResolvedValue({ appearance: "light" })
  await vi.advanceTimersByTimeAsync(800)
  schemeChanged()
  expect(webTheme()).toBe("light")
  expect(root.dataset.theme).toBe("light")
})

test("a hidden page does no polling and an older response cannot undo a successful edit", async () => {
  const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true)
  const { initialiseWebTheme, saveAppearance, webTheme } = await import("./webTheme")
  initialiseWebTheme()
  await vi.advanceTimersByTimeAsync(1600)
  expect(api).not.toHaveBeenCalled()
  hidden.mockReturnValue(false)
  let resolve!: (value: unknown) => void
  api.mockImplementationOnce(() => new Promise(done => { resolve = done }))
  await vi.advanceTimersByTimeAsync(750)
  api.mockResolvedValueOnce({ appearance: "light" })
  await saveAppearance("light")
  resolve({ appearance: "dark" })
  await vi.advanceTimersByTimeAsync(0)
  expect(webTheme()).toBe("light")
  expect(localStorage.getItem(key)).toBeNull()
})
