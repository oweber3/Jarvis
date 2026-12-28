import type { Phase } from "@/phone/voiceSession"
import type { OrbState } from "@/phone/orbModel"

// Which state the phone's orb shows. The PC's assistant state maps as in desktop_app/orb_widget.py
// (_JARVIS_TO_ORB); what the phone itself is doing, and whether the PC can be reached, come first.

export type OrbInput = {
  /** The PC answered the last request. */
  reachable: boolean
  /** The PC's daemon is ready for requests. */
  ready: boolean
  /** The PC's assistant state value (`asleep`, `idle`, `listening`, ...). */
  pcState: string
  phase: Phase
  failed: boolean
}

export type OrbView = {
  colour?: string
  state: OrbState
  /** Text to show in place of the state's own label, or null to use the look's label. */
  label: string | null
}

const PC_STATES: Record<string, OrbState> = {
  asleep: "offline",
  idle: "idle",
  listening: "listening",
  thinking: "thinking",
  speaking: "speaking",
  dictating: "dictating",
  dictation_processing: "thinking",
}

export function orbStateFor(input: OrbInput): OrbView {
  if (!input.reachable) return { state: "offline", label: "can't reach the PC" }
  if (input.phase === "listening") return { state: "listening", label: null }
  if (input.phase === "speaking") return { state: "speaking", label: null }
  if (input.phase === "sending" || input.phase === "waiting") return { state: "thinking", label: null }
  if (input.failed) return { state: "error", label: null }
  if (!input.ready) return { state: "starting up", label: null }
  return { state: PC_STATES[input.pcState] ?? "offline", label: null }
}

/** The on-screen keyboard shrinks the visual viewport; this much shorter than the layout counts as open. */
export const KEYBOARD_MIN_HEIGHT = 150

export function keyboardOpen(layoutHeight: number, visualHeight: number): boolean {
  return layoutHeight - visualHeight >= KEYBOARD_MIN_HEIGHT
}
