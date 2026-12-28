import { useEffect, useRef } from "react"
import { createOrb } from "@/phone/orbRenderer"
import { OrbModel, coloursFor, followsVoice, stationary, type OrbState } from "@/phone/orbModel"

type OrbProps = {
  state: OrbState
  colour?: string
  label: string | null
  level: () => number | null
  ariaLabel: string
  onTap: () => void
}

export function Orb({ state, colour = "blue", label, level, onTap, ariaLabel }: OrbProps) {
  const host = useRef<HTMLDivElement>(null)
  const refreshView = useRef<() => void>(() => {})
  const view = useRef({ state, colour })
  view.current = { state, colour }
  const model = useRef(new OrbModel())
  const readLevel = useRef(level)
  readLevel.current = level

  useEffect(() => {
    const surface = host.current
    if (!surface) return
    const renderer = createOrb(surface)
    const motion = window.matchMedia("(prefers-reduced-motion: reduce)")
    let size = 0
    let raf = 0
    let last = 0
    let visible = true
    const stop = () => {
      cancelAnimationFrame(raf)
      raf = 0
    }
    const draw = (now: number) => {
      raf = 0
      if (!visible || document.hidden) return
      const { state, colour } = view.current
      const dt = (now - last) / 1000
      const still = motion.matches || stationary(state)
      if (!last || dt >= (state === "idle" ? 0.124 : 0.032)) {
        model.current.step(last ? dt : 1 / 30, state, followsVoice(state) && !still ? readLevel.current() : null, still)
        last = now
        renderer.draw(model.current.frame(), size, coloursFor(state, colour))
      }
      if (!still) raf = requestAnimationFrame(draw)
    }
    const refresh = () => {
      stop()
      size = Math.min(1024, Math.round(surface.clientWidth * window.devicePixelRatio))
      if (!visible || document.hidden || size < 1) return
      last = 0
      draw(performance.now())
    }
    const resize = new ResizeObserver(refresh)
    resize.observe(surface)
    const observer = new IntersectionObserver((entries) => {
      visible = entries[entries.length - 1].isIntersecting
      refresh()
    })
    observer.observe(surface)
    motion.addEventListener("change", refresh)
    document.addEventListener("visibilitychange", refresh)
    refreshView.current = refresh
    return () => {
      stop()
      resize.disconnect()
      observer.disconnect()
      motion.removeEventListener("change", refresh)
      document.removeEventListener("visibilitychange", refresh)
      renderer.dispose()
    }
  }, [])

  useEffect(() => refreshView.current(), [state, colour])

  return (
    <button
      type="button"
      onClick={onTap}
      aria-label={ariaLabel}
      className="grid h-full w-full cursor-pointer place-items-center rounded-2xl border-0 bg-transparent p-0 focus-visible:outline-2 focus-visible:outline-[var(--hud-accent-primary)]"
      style={{ containerType: "size", touchAction: "manipulation" }}
    >
      <div ref={host} aria-hidden="true" style={{ width: "min(100cqw, 100cqh)", aspectRatio: 1 }} />
      <span role="status" className="sr-only">{label ?? state}</span>
    </button>
  )
}
