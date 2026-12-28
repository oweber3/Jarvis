// Run synchronously before styles or React. The server supplies only an enum and a per-run page key.
{
  const root = document.documentElement
  let choice = root.dataset.appearance
  if (choice === "unset") {
    try {
      const old = localStorage.getItem("jarvis-webchat-theme")
      if (old === "dark" || old === "light") {
        choice = old
        root.dataset.importAppearance = old
      }
    } catch { /* Storage is optional. */ }
  }
  const light = choice === "light" || (choice === "system" && matchMedia("(prefers-color-scheme: light)").matches)
  root.dataset.theme = light ? "light" : "dark"
  root.style.colorScheme = root.dataset.theme
}
