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
- A hit marks both messages for restricted sharing. Recent dialogue may
  include them only while the receiving mode can search memory and every
  other source quoted is still shared. The mark survives chat restoration.
  No search reads a transcript, recent dialogue, chat rows or private stores.
- If memory is the only restricted source, the owner's own words go to the
  diary so a correction can be remembered. The assistant's recap stays out
  to avoid reinforcing an old fact. The reply can appear on the local
  console. The raw search result never appears there. Other private sources
  retain their full diary and console restrictions.

## Input and retrieval

- `query` is a topic of at most 200 characters with at least one letter or
  digit. Optional `from` and `to` are inclusive calendar days in YYYY-MM-DD
  order. Invalid bounds, reversed dates and empty topics fail closed.
- A broad keyword search collects up to 50 dated hybrid candidates for at
  most eight distinct Unicode terms. A configured loopback backend may embed
  the query with a direct connection, no redirects and a 750 ms timeout. A
  miss requests an idle warm-up. Keyword search works without embeddings.
  Only compatible vectors with cosine similarity at least 0.70 qualify for
  semantic matches. See `memory/db.spec.md`. The synthetic local
  `evals/calibrate_memory_search.py` measures separation without a diary.
- Read the fact graph through `get_all_nodes` on a read-only connection.
  The date is the local day of the node's last update. It need not be the
  event date. No node access counts change.
- Check whole words in both diary summaries and individual fact lines.
  Unicode line-break classes ID, CJ and SA allow matches inside unsegmented
  text. Weight terms by inverse frequency across the candidates. Each topic
  (separated by an explicit interior `OR`) needs a rarest term and at least
  two matches if it contains multiple terms. A single segmented word under
  four characters that appears in at least four candidates and half the pool
  cannot qualify alone. Rank by matched weight, breaking ties by hybrid order
  in the diary and by latest update in the graph.
- Scrub the full text first. Centre long excerpts on a rare matched word,
  prefer word boundaries and mark omissions. For long meaning-only matches
  compare up to six spread-out windows per summary against the query on the
  same local backend. Each call has at most 150 ms and all windows together
  have 600 ms. Use the middle passage if ranking is unavailable.
- The caller waits at most two seconds for retrieval. Only one outstanding
  read is allowed. A timeout or busy reader returns an explicit error.
  Stop releases the reader and propagates to the query thread, so the next
  search can proceed. An absent graph leaves diary search available.

## Result

Return at most three dated diary excerpts and two matching fact lines with
their update dates. Limit each excerpt to 480 characters including omission marks. Defang
stored markers and wrap the JSON in `UNTRUSTED MEMORY DATA` fences. Drop
whole entries to fit 3,800 characters including the closing fence. No matches
give a plain empty-result message. The bridge redacts again. Query words,
dates and results are never logged. Search logs contain counts or error types.
