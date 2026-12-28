import { applyTheme, nextTheme, readStoredTheme, storeTheme } from "@/theme"

// Read once before the first paint. Keep the choice in memory even when storage is blocked.
let current = readStoredTheme()

export function initialiseWebTheme() {
  applyTheme(current)
}

export function webTheme() {
  return current
}

export function toggleWebTheme() {
  current = nextTheme(current)
  storeTheme(current)
  initialiseWebTheme()
  return current
}
