// assistant-ui voice orb (MIT, see THIRD_PARTY_NOTICES.md).
import { ORB_EASING, ORB_LOOKS, ORB_PALETTE } from "@/generated/orbPalette"

export type OrbState = keyof typeof ORB_LOOKS
export type Frame = ReturnType<OrbModel["frame"]>
export type Colours = ReturnType<typeof coloursFor>

const resting = new Set<OrbState>(["offline", "idle", "muted", "error"])
// Settled into gently; an error shows promptly.
const calm = new Set<OrbState>(["offline", "idle", "muted"])
export const followsVoice = (state: OrbState) => ["listening", "speaking", "dictating"].includes(state)
export const stationary = (state: OrbState) => state === "muted" || state === "offline"
export const margin = (size: number) => Math.round(size * (0.8 / 0.44 - 1) / 2)

export function coloursFor(state: OrbState, colour: string) {
  if (state === "error") return ORB_PALETTE.error
  if (colour === "error" || !Object.hasOwn(ORB_PALETTE, colour)) return ORB_PALETTE.blue
  return ORB_PALETTE[colour as keyof typeof ORB_PALETTE]
}

export class OrbModel {
  private state: OrbState | null = null
  private time = 0
  private phase = 0
  private voice = 0
  private flash = 0
  private wakeAge = 1e9
  private look: Record<keyof typeof ORB_LOOKS.idle, number> = { ...ORB_LOOKS.idle }

  step(dt: number, state: OrbState, level: number | null, still = false) {
    const target = ORB_LOOKS[state]
    const woke = this.state !== null && resting.has(this.state) && !resting.has(state) && state !== "starting up"
    this.state = state
    if (still || stationary(state)) {
      this.look = { ...target }
      this.wakeAge = 1e9
      this.flash = this.voice = 0
      return
    }
    if (woke) this.wakeAge = 0
    // The time before the frame a wake is seen on passed at rest, so it moves nothing towards the wake.
    const eased = woke ? 0 : dt
    const rate = calm.has(state) ? ORB_EASING.calmRate
      : this.wakeAge < ORB_EASING.wakeSeconds ? ORB_EASING.wakeRate : ORB_EASING.activeRate
    const closed = 1 - Math.exp(-rate * eased)
    const p = this.look
    for (const key of Object.keys(p) as (keyof typeof p)[]) p[key] += (target[key] - p[key]) * closed
    this.time += dt
    this.wakeAge += eased
    this.flash = (1 - Math.exp(-32 * this.wakeAge)) * Math.max(0, 1 - this.wakeAge / 0.65) ** 2
    if (level === null && state === "speaking") {
      const syllables = 0.5 + 0.5 * Math.sin(this.time * 9) * Math.sin(this.time * 2.3 + 1)
      level = 0.25 + 0.55 * syllables
    }
    this.voice = followsVoice(state) && level !== null && Number.isFinite(level) ? Math.max(0, Math.min(1, level)) : 0
    this.phase += dt * (p.speed + this.voice * 0.4)
  }

  frame() {
    const p = this.look
    return {
      time: this.time, phase: this.phase,
      amplitude: p.amplitude + this.voice * 0.12,
      glow: p.glow + this.voice * 0.2 + this.flash * 0.13,
      brightness: p.brightness + this.flash * 0.14,
      pulse: p.pulse, saturation: p.saturation,
    }
  }
}
