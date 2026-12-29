import { request } from "@/api"
import { applyTheme, type Theme } from "@/theme"

export type Appearance = Theme | "system"
const root = document.documentElement
const system = window.matchMedia?.("(prefers-color-scheme: light)")
const listeners = new Set<() => void>()
let current: Appearance = "dark"
let generation = 0
let saving = false

function show(choice: Appearance) {
  current = choice
  applyTheme(choice === "system" ? system?.matches ? "light" : "dark" : choice)
  root.style.colorScheme = root.dataset.theme ?? "dark"
  listeners.forEach((listener) => listener())
}

export const webTheme = () => current
export function subscribeAppearance(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

async function refresh() {
  if (saving || document.hidden) return
  const start = generation
  try {
    const { appearance } = await request<{ appearance: Appearance }>("GET", "/api/appearance")
    if (generation === start && current !== appearance) show(appearance)
  } catch { /* Keep the displayed theme while Jarvis restarts. */ }
}

export async function saveAppearance(appearance: Appearance, previous: Appearance | "unset" = current) {
  saving = true
  generation++
  try {
    const reply = await request<{ appearance: Appearance }>("POST", "/api/appearance", {
      page: root.dataset.pageKey ?? "", previous, appearance,
    })
    show(reply.appearance)
  } finally {
    saving = false
  }
}

export function initialiseWebTheme() {
  const legacy = root.dataset.importAppearance
  const choice = root.dataset.appearance
  show(legacy === "light" || legacy === "dark" ? legacy : choice === "system" || choice === "light" ? choice : "dark")
  const forget = () => {
    try { localStorage.removeItem("jarvis-webchat-theme") } catch { /* Storage may be blocked. */ }
  }
  if (legacy === "light" || legacy === "dark") {
    void saveAppearance(legacy, "unset").then(forget, refresh)
  } else if (choice && choice !== "unset") forget()
  system?.addEventListener("change", () => { if (current === "system") show(current) })
  document.addEventListener("visibilitychange", refresh)
  window.setInterval(refresh, 750)
}
