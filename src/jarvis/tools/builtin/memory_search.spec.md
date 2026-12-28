# Long-term memory search

`memorySearch` is a read-only built-in tool for direct calls through a reply bridge.
It returns raw data. The active model answers the owner. The local router has its
own recall path and does not offer this tool.

## Permission

- Each of Codex, Claude and API mode has its own `<mode>_share_long_term_memory`
  switch, off by default. Only a boolean true enables access. It also governs
  the existing meal tools. The switch is independent of recent dialogue.
- Every request checks the saved permission. A missing or unreadable setting,
  or a changed API destination awaiting restart, withholds access. A spare
  session must match the new snapshot. The central executor requires the
  request reference, an allowed name and the bridge's current permission.
  A routine, its journal, a scheduled step and a replayed confirmation cannot
  grant this authority. The central satellite policy always refuses the tool.
  Voice, chat, web chat and a paired phone follow the owner's switches.
- A successful lookup with hits marks the turn private. Its contents stay out
  of console logs, diary summaries and graph updates. Shared recent dialogue
  may include that turn only while this mode can search memory and every other
  private source it quoted is still shared. No search reads a transcript,
  recent dialogue, chat rows or other private stores.

## Input and retrieval

- `query` is a topic of at most 200 characters with at least one letter or
  digit. Optional `from` and `to` are inclusive calendar days in YYYY-MM-DD
  order. Invalid bounds, reversed dates and empty topics fail closed.
- Up to eight distinct Unicode terms search the diary by alternatives. The
  configured embedding backend may embed the query once, only at a loopback
  address with a direct connection, no redirects and a 750 ms timeout. Keyword
  search remains available without it. Only compatible vectors with cosine
  similarity at least 0.70 participate. See `memory/db.spec.md`.
- Read the fact graph through `get_all_nodes` on a read-only connection.
  The date is the local day of the node's last update, not the date of an
  event. Match individual lines by Unicode-normalised terms. Rank by number
  of matching terms, then most recent update. No node access counts change.
- The caller waits at most two seconds for retrieval. Only one outstanding
  read is allowed. A timeout or busy reader returns an explicit error.
  An absent graph leaves diary search available.

## Result

Return at most three dated diary excerpts and two matching fact lines with
their update dates. Redact each before clipping to 480 characters. Defang
stored markers and wrap the JSON in `UNTRUSTED MEMORY DATA` fences. Drop
whole entries to fit 3,800 characters including the closing fence. No matches
give a plain empty-result message. The bridge redacts again. Query words,
dates and results are never logged. Search logs contain counts or error types.
