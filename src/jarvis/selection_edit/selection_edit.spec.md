# Edit selected text

* A PC voice request with Windows tools enabled can route to `editSelection`. It has no arguments.
  The redacted request supplies the instruction. No phrase matching, saved steps, attachments or
  phone or satellite access. Neither shared speakers nor chat can answer a preview.
* At voice dispatch, pin the foreground window, process, focused control, input timestamp and native
  selection offsets where available without blocking the listener. A prepared cloud request pins only
  at final dispatch. Read no text until the tool runs.
  A non-empty native range keeps the tool available after routing. Refuse intervening input,
  changed focus, elevated or unverifiable targets, password fields, empty or multiple selections
  and selections over 2,000 UTF-16 units.
  Use the focused UI Automation TextPattern range. Only a verified native text editor can fall back
  to targeted WM_COPY. Preserve snapshotable clipboard formats, restore under the clipboard lock
  only while the copy is still ours and decline the fallback when a snapshot is unsafe. Clipboard
  history, concurrent copies during WM_COPY and delayed or private formats have Windows limits.
* A separate, tool-free loopback Ollama call (background tier, 60 seconds) receives the instruction
  and fenced, untrusted selection. First check the model name with `/api/show` (5 seconds).
  Refuse cloud tags, remote aliases and missing model information. Preserve language unless translating and preserve line breaks.
  Reject incomplete output. Both texts stay in memory in the local edit and desktop preview only.
  Only content-free status reaches the reply path. Mark turns private. No text in logs, dialogue,
  stored chat, diary, graph or desktop records. Codex, Claude and API may request a local preview only
  with their own saved `<mode>_share_selected_text` set to true (default false), checked at snapshot
  and execution. No provider gets either text or the private turn in recent dialogue.
* Show the original and proposed plain text through the desktop confirmation presenter and its
  private pipe. Accept, Copy, Try again and Cancel are keyboard accessible. Escape and closing
  cancel. Copy explicitly replaces the clipboard. Try again uses the same original and requires a
  new decision. Use the single pending confirmation, locale yes/no answers and 60-second dialog
  expiry. Require the desktop's visible acknowledgement before accepting an answer.
  Speech must begin after the preview appears and reach the listener directly. A queued request
  cannot approve. Stop cancels the rewrite, a pending preview or a retry and prevents a replacement
  that has yet to start. A stale, cancelled, replaced or expired approval does nothing.
* On acceptance recheck focus, privilege, control identity, selection position, text and writability.
  Allow the click or key that accepted the preview. Further input during verification prevents the write.
  Use one undoable, editor-addressed replacement where supported. Never send global keystrokes,
  activate another application or replace an unselected document. Read-only or unsupported controls
  and failed validation keep a preview with Copy and an explanation. Rich styling is not preserved.
  Native Edit and RichEdit controls use EM_REPLACESEL with undo. Word uses a matching duplicate
  range from the focused document pane. A writable UIA Edit with the whole field selected can use
  ValuePattern when the value matches exactly. Never reconstruct surrounding text.
  A timed-out mutation has an unknown outcome and is never retried.
