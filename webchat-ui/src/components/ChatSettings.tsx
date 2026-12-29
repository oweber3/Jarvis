import { ChevronDownIcon, SettingsIcon, Trash2Icon } from "lucide-react"
import { useState, useSyncExternalStore, type FC } from "react"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog"
import { ConfirmDialog } from "@/components/ConfirmDialog"
import { CONFIRM_WORD } from "@/confirm"
import { COMPOSER_KEYS, SHORTCUTS } from "@/shortcuts"
import { saveAppearance, subscribeAppearance, webTheme, type Appearance } from "@/webTheme"
import { useJarvis } from "@/useJarvis"
import { api, describeError } from "@/api"

const Toggle: FC<{ label: string; checked: boolean; disabled?: boolean; onChange: () => void }> = ({
  label, checked, disabled, onChange,
}) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    disabled={disabled}
    onClick={onChange}
    className="flex w-full items-center justify-between gap-4 rounded-sm text-start font-medium disabled:opacity-60"
  >
    {label}
    <span aria-hidden className={`flex h-5 w-9 shrink-0 rounded-full p-0.5 ${checked ? "bg-primary justify-end" : "bg-muted-foreground justify-start"}`}>
      <span className="bg-background size-4 rounded-full" />
    </span>
  </button>
)

export const ChatSettings: FC = () => {
  const { chat, reachable } = useJarvis()
  const theme = useSyncExternalStore(subscribeAppearance, webTheme)
  const [shortcuts, setShortcuts] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState("")
  const toggleVoice = async () => {
    if (!chat) return
    setSaving(true)
    setError("")
    try {
      await api.setVoiceJoins(chat.id, !chat.voice_joins)
    } catch (cause) {
      setError(describeError(cause))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog onOpenChange={() => { setShortcuts(false); setError("") }}>
      <DialogTrigger className="hover:bg-muted flex h-9 w-full items-center gap-2 rounded-md px-2.5 text-sm">
        <SettingsIcon className="size-4" aria-hidden />
        Chat settings
      </DialogTrigger>
      <DialogContent
        className="gap-5 text-sm sm:max-w-md"
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          if (event.currentTarget instanceof HTMLElement) event.currentTarget.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle>Chat settings</DialogTitle>
          <DialogDescription className="sr-only">Appearance, voice and keyboard shortcuts</DialogDescription>
        </DialogHeader>
        <label className="flex items-center justify-between gap-4 font-medium">
          Appearance
          <select value={theme} aria-label="Appearance" disabled={saving || !reachable}
            className="border-border bg-background rounded-md border px-2 py-1.5"
            onChange={async (event) => {
              const value = event.currentTarget.value as Appearance
              setError("")
              setSaving(true)
              try { await saveAppearance(value) }
              catch { setError("Could not save the appearance. Check the current choice and try again.") }
              finally { setSaving(false) }
            }}>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
            <option value="system">Match system</option>
          </select>
        </label>
        <div>
          <Toggle label="Voice joins this chat" checked={chat?.voice_joins ?? false}
            disabled={!chat || !reachable || saving} onChange={toggleVoice} />
          <p className="text-muted-foreground mt-1.5 text-[13px] leading-5">
            Save new desktop voice exchanges in this chat. Jarvis still shares live conversation memory when this is off.
          </p>
          {error && <p role="alert" className="text-destructive mt-2">{error}</p>}
        </div>
        <button type="button" className="flex items-center justify-between font-medium"
          aria-expanded={shortcuts} onClick={() => setShortcuts(!shortcuts)}>
          Keyboard shortcuts
          <ChevronDownIcon aria-hidden className={shortcuts ? "size-4 rotate-180" : "size-4"} />
        </button>
        {shortcuts && <ShortcutList />}
        <div className="border-t pt-3"><DeleteEverything /></div>
      </DialogContent>
    </Dialog>
  )
}

export const ShortcutsDialog: FC<{ open: boolean; onOpenChange: (open: boolean) => void }> = ({ open, onOpenChange }) => (
  <Dialog open={open} onOpenChange={onOpenChange}>
    <DialogContent aria-describedby={undefined} className="sm:max-w-md">
      <DialogTitle>Keyboard shortcuts</DialogTitle>
      <ShortcutList />
    </DialogContent>
  </Dialog>
)

const ShortcutList: FC = () => (
  <>
    <p className="text-muted-foreground text-sm">On a Mac, use Cmd in place of Ctrl.</p>
    <ul className="flex flex-col gap-2 text-sm">
      {[...SHORTCUTS, ...COMPOSER_KEYS].map((shortcut) => (
        <li key={shortcut.label} className="flex items-center justify-between gap-4">
          <span>{shortcut.label}</span>
          <span className="flex shrink-0 gap-1">
            {shortcut.keys.map((name) => (
              <kbd key={name} className="bg-muted text-muted-foreground rounded border px-1.5 py-0.5 font-mono text-xs">
                {name}
              </kbd>
            ))}
          </span>
        </li>
      ))}
    </ul>
  </>
)

// Wipes every chat and project. Deliberately plain and a long way from "New chat", and it asks twice:
// a dialog that spells out what goes, and a word to type.
const DeleteEverything: FC = () => {
  const { library, actions } = useJarvis()
  const [open, setOpen] = useState(false)
  const chats = library.chats.length
  const projects = library.projects.length
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="text-destructive hover:underline flex h-8 items-center gap-2 text-sm underline-offset-4"
      >
        <Trash2Icon className="size-4" />
        Delete everything
      </button>
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title="Delete everything?"
        description={
          <>
            <p>
              This deletes all {chats} {chats === 1 ? "chat" : "chats"}
              {projects > 0 ? ` and ${projects} ${projects === 1 ? "project" : "projects"}` : ""}, with every message in
              them, and empties the current conversation. This cannot be undone.
            </p>
            <p>Jarvis's diary of past conversations is kept.</p>
          </>
        }
        confirmLabel="Delete everything"
        requireWord={CONFIRM_WORD}
        onConfirm={() => actions.clearHistory()}
      />
    </>
  )
}
