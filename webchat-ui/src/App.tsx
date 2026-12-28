import { useAui, useAuiState } from "@assistant-ui/react"
import { PanelLeftIcon, XIcon } from "lucide-react"
import { useEffect, useState, type FC } from "react"
import { ChatSettings, ShortcutsDialog } from "@/components/ChatSettings"
import { fieldOf, resolveShortcut } from "@/shortcuts"
import { presence } from "@/presence"
import { useNarrow } from "@/layout"
import { MicButton } from "@/components/MicButton"
import { ModelPicker } from "@/components/ModelPicker"
import { ProjectsSidebar } from "@/components/ProjectsSidebar"
import { Thread } from "@/components/thread.aui"
import { TooltipProvider } from "@/components/ui/tooltip"
import { chatTitle } from "@/conversion"
import { chatValue, currentValue, describeValue } from "@/models"
import { ErrorBoundary } from "@/components/ErrorBoundary"
import { ReplyAnnouncer } from "@/components/ReplyAnnouncer"
import { JarvisProvider, useJarvis } from "@/useJarvis"

export const App: FC = () => (
  <ErrorBoundary>
    <TooltipProvider>
      <JarvisProvider>
        <Shell />
      </JarvisProvider>
    </TooltipProvider>
  </ErrorBoundary>
)

const TOAST_MS = 8000

const Shell: FC = () => {
  const { reachable, ready, toast, chat, actions } = useJarvis()
  const narrow = useNarrow()
  // Wide windows start with the chat list beside the chat; narrow ones start with it closed.
  const [sidebarOpen, setSidebarOpen] = useState(() => !narrow)
  const [seenNarrow, setSeenNarrow] = useState(narrow)
  if (seenNarrow !== narrow) {
    setSeenNarrow(narrow)
    setSidebarOpen(!narrow)
  }
  const overlay = narrow && sidebarOpen
  const [helpOpen, setHelpOpen] = useState(false)
  const running = useAuiState((s) => s.thread.isRunning)
  const aui = useAui()

  // Keyboard shortcuts (shortcuts.ts decides; this performs). Never a plain letter, so typing is safe.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const action = resolveShortcut(event, {
        running,
        overlayOpen: overlay,
        dialogOpen: document.querySelector("[role='dialog'], [role='menu'], [role='listbox']") !== null,
        field: fieldOf(document.activeElement),
        composerEmpty: aui.composer().getState().text.trim() === "",
      })
      if (!action) return
      if (action === "edit-last" && !editLastMessage()) return
      event.preventDefault()
      if (action === "toggle-chats") {
        setSidebarOpen((open) => !open)
      } else if (action === "focus-composer") {
        document.querySelector<HTMLTextAreaElement>('[aria-label="Message input"]')?.focus()
      } else if (action === "edit-last") {
        /* started above */
      } else if (action === "focus-search") {
        setSidebarOpen(true)
        window.requestAnimationFrame(() => {
          const box = document.querySelector<HTMLInputElement>("[data-chat-search]")
          box?.focus()
          box?.select()
        })
      } else if (action === "new-chat") {
        void actions.newChat(null)
      } else if (action === "stop") {
        aui.composer().cancel()
      } else {
        setHelpOpen(true)
      }
    }
    // The up arrow in an empty message box: the owner's last stored message opens for editing, while editing is
    // offered (not while the page shows an earlier stretch of the chat).
    const editLastMessage = (): boolean => {
      const thread = aui.thread().getState()
      if (!thread.capabilities.edit) return false
      const messages = thread.messages
      for (let i = messages.length - 1; i >= 0; i--) {
        const message = messages[i]!
        if (message.role === "user" && /^m\d+$/.test(message.id)) {
          aui.thread().message({ id: message.id }).composer().beginEdit()
          return true
        }
      }
      return false
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [actions, aui, overlay, running])

  // An overlay closes with Esc, and once a chat has been chosen.
  useEffect(() => {
    if (!overlay) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) setSidebarOpen(false)
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [overlay])
  const openId = chat?.id
  useEffect(() => {
    if (narrow) setSidebarOpen(false)
  }, [openId, narrow])

  // A message for the owner goes by itself after a while; Dismiss takes it at once.
  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(actions.dismissToast, TOAST_MS)
    return () => window.clearTimeout(timer)
  }, [toast, actions])

  return (
    <div className="bg-background text-foreground relative flex h-dvh w-full overflow-hidden">
      <a
        href="#message-box"
        onClick={(event) => {
          event.preventDefault()
          document.querySelector<HTMLTextAreaElement>('[aria-label="Message input"]')?.focus()
        }}
        className="bg-popover text-popover-foreground focus-visible:ring-ring sr-only z-50 rounded-md px-3 py-2 text-sm focus:not-sr-only focus:absolute focus:start-3 focus:top-3 focus-visible:ring-2"
      >
        Skip to the message box
      </a>
      <ReplyAnnouncer />
      {overlay && (
        <div
          data-testid="sidebar-backdrop"
          aria-hidden
          className="fixed inset-0 z-30 bg-black/50"
          onClick={() => setSidebarOpen(false)}
        />
      )}
      <aside
        aria-label="Chats"
        className={`bg-(--sidebar) w-64 max-w-[85vw] shrink-0 max-md:fixed max-md:inset-y-0 max-md:start-0 max-md:z-40 max-md:shadow-xl ${sidebarOpen ? "" : "hidden"}`}
      >
        <ProjectsSidebar footer={<ChatSettings />} />
      </aside>
      <main className="flex min-w-0 flex-1 flex-col">
        <Header onToggleSidebar={() => setSidebarOpen((open) => !open)} />
        <StatusBanner reachable={reachable} ready={ready} />
        <ModelReminder />
        <div className="min-h-0 flex-1">
          <Thread components={{ ComposerLeading: ModelPicker, ComposerTrailing: MicButton }} />
        </div>
      </main>
      <ShortcutsDialog open={helpOpen} onOpenChange={setHelpOpen} />
      {toast && (
        <div role="alert" className="bg-popover text-popover-foreground border-border animate-in fade-in slide-in-from-top-2 absolute top-14 left-1/2 z-40 flex w-max max-w-[min(28rem,90vw)] -translate-x-1/2 items-center gap-3 rounded-xl border px-4 py-2.5 text-sm shadow-(--shadow-raised)">
          <span>{toast}</span>
          <button type="button" aria-label="Dismiss" onClick={actions.dismissToast} className="text-muted-foreground hover:text-foreground">
            <XIcon className="size-4" />
          </button>
        </div>
      )}
    </div>
  )
}

const Header: FC<{ onToggleSidebar: () => void }> = ({ onToggleSidebar }) => {
  const { chat } = useJarvis()
  return (
    <header className="flex h-14 shrink-0 items-center gap-2 px-3">
      <button
        type="button"
        onClick={onToggleSidebar}
        aria-label="Show or hide chats"
        title="Show or hide chats (Ctrl+B)"
        className="text-muted-foreground hover:bg-muted hover:text-foreground flex size-9 shrink-0 items-center justify-center rounded-lg transition-colors"
      >
        <PanelLeftIcon className="size-4" />
      </button>
      <h1 className="text-muted-foreground min-w-0 flex-1 truncate text-sm font-medium">{chat ? chatTitle(chat) : "Jarvis"}</h1>
      <Presence />
    </header>
  )
}

// Whether Jarvis can be reached and what it is doing, as the desktop chat's contact header says it. Read out
// politely when it changes.
const PRESENCE_DOT = {
  online: "bg-[var(--hud-success)]",
  working: "bg-[var(--hud-accent-indigo)] motion-safe:animate-pulse",
  waiting: "bg-warning",
  offline: "bg-destructive",
} as const

const Presence: FC = () => {
  const { reachable, ready, activity } = useJarvis()
  const now = presence({ reachable, ready, ...activity })
  return (
    <span
      role="status"
      data-slot="presence"
      data-tone={now.tone}
      className="text-muted-foreground me-2 flex shrink-0 items-center gap-2 text-sm"
    >
      <span aria-hidden className={`size-1.5 rounded-full ${PRESENCE_DOT[now.tone]}`} />
      <span className={now.tone === "online" ? "sr-only" : undefined}>{now.label}</span>
    </span>
  )
}

const StatusBanner: FC<{ reachable: boolean; ready: boolean }> = ({ reachable, ready }) => {
  const { actions } = useJarvis()
  if (reachable && ready) return null
  return (
    <div
      role="status"
      className="bg-warning/10 text-warning border-warning/30 flex flex-wrap items-center justify-center gap-x-3 gap-y-1 border-b px-4 py-2 text-center text-sm"
    >
      <span>
        {reachable
          ? "Jarvis is starting. Messages can be sent once it is ready."
          : "Can't reach Jarvis. Is it running? The page keeps trying."}
      </span>
      {!reachable && (
        <button
          type="button"
          onClick={actions.retryNow}
          className="focus-visible:ring-ring/50 rounded-md px-2 py-0.5 font-medium underline underline-offset-2 outline-none focus-visible:ring-2"
        >
          Retry now
        </button>
      )}
    </div>
  )
}

// A chat remembers what it last used, but opening it never switches anything: one tap does.
const ModelReminder: FC = () => {
  const { chat, mode, modelState, models, actions } = useJarvis()
  if (!chat) return null
  const last = chatValue(chat.last_mode, chat.last_model)
  const now = currentValue(mode?.mode, modelState.current, null)
  if (!last || !now || last === now) return null
  const allowed = last.startsWith("mode:") ? mode?.enabled.includes(last.slice(5)) : modelState.switchable
  return (
    <div role="status" className="border-border bg-muted/40 flex items-center justify-center gap-3 border-b px-4 py-1.5 text-xs">
      <span>This chat last used {describeValue(last, models)}.</span>
      {allowed && (
        <button type="button" onClick={() => void actions.chooseModel(last)} className="text-primary hover:underline">
          Switch back
        </button>
      )}
    </div>
  )
}
