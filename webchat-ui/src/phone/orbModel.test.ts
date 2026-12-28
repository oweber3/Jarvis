import { readFileSync } from "node:fs"
import { describe, expect, it } from "vitest"
import { renderSoftware } from "@/phone/orbSoftware"
import { OrbModel, coloursFor } from "@/phone/orbModel"

describe("phone voice orb", () => {
  it("feeds the same uniforms as the desktop through a sequence of turns", () => {
    const frames = JSON.parse(readFileSync(new URL("./orbModel.golden.json", import.meta.url), "utf-8"))
    const model = new OrbModel()
    for (const { state, level, steps, frame, colour, samples } of frames) {
      for (let i = 0; i < steps; i++) model.step(1 / 30, state, level)
      for (const [key, value] of Object.entries(model.frame())) expect(value).toBeCloseTo(frame[key], 6)
      const data = new Uint8ClampedArray(96 * 96 * 4)
      renderSoftware(model.frame(), 96, coloursFor(state, colour), data)
      for (const [x, y, ...expected] of samples) {
        expected.forEach((v: number, i: number) => expect(Math.abs(data[(y * 96 + x) * 4 + i] - v)).toBeLessThanOrEqual(1))
      }
    }
  })

  it("holds still in reduced motion and falls back to blue for an unknown selection", () => {
    const model = new OrbModel()
    model.step(1, "speaking", 0, true)
    const first = model.frame()
    model.step(1, "speaking", 1, true)
    expect(model.frame()).toEqual(first)
    expect(coloursFor("speaking", "unknown")).toEqual(coloursFor("speaking", "blue"))
    expect(coloursFor("error", "blue")).toEqual(coloursFor("error", "emerald"))
  })

  it("eases once per frame and respects a measured silence", () => {
    const a = new OrbModel()
    const b = new OrbModel()
    a.step(1 / 30, "speaking", 0)
    b.step(1 / 30, "speaking", null)
    expect(a.frame().amplitude).toBeCloseTo(0.04 + 0.045 * (0.35 - 0.04), 7)
    expect(b.frame().amplitude).toBeGreaterThan(a.frame().amplitude)
  })
})
