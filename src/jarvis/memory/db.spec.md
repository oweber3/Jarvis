# Diary retrieval

`Database.search_hybrid` searches conversation summaries with FTS5 and optional
vector candidates. Python, FAISS and sqlite-vss use the same fusion routine.
Unicode words are quoted for FTS5, with an interior `OR` separating alternatives.
Literal substring matches supplement FTS for non-ASCII words inside unsegmented
text. Search logs contain counts and error types only.
Inclusive start and end days restrict both sources before ranking and limiting.
An ISO timestamp contributes its written calendar date, regardless of offset.
Date-only lookup covers the whole diary.

- Candidate pools contain up to `max(top_k * 3, 50)` hits per source.
- Lower vector distance and more negative FTS5 BM25 rank first in their own lists.
- Weighted reciprocal rank fusion uses `0.6 / (60 + vector_rank)` plus
  `0.4 / (60 + keyword_rank)`. Ranks start at one; ties share a competition rank.
- A caller may set a minimum cosine similarity to exclude weak vector matches before fusion. Each result indicates whether it qualified as a semantic match.
- A missing source contributes zero. Raw BM25 values and vector distances are
  never added or compared across sources.
- Only live summaries are returned, ordered by descending fused score then ID.
- Without a query vector, keyword results retain ascending BM25 order.
- Without a usable keyword query, the most recent summaries are returned.

`evals/test_hybrid_retrieval.py` measures lexical and semantic recall@3 on a
controlled corpus. It exercises ranking, not a particular embedding model.

## Summary rows and embeddings

- `upsert_conversation_summary` updates the row for a `(date_utc, source_app)` in
  place (`ON CONFLICT DO UPDATE`), so the row keeps its ID and the FTS update
  trigger keeps `summaries_fts` in step with it.
- Every diary write path can store embeddings when a model is configured.
  `diary_vectors` holds one normalised float32 vector per live summary, with its
  model identifier, actual dimension and encoding version. An update to the text
  or topics invalidates the vector. Only matching sets enter a search. No index
  or connection is shared between databases. Missing or incompatible vectors
  leave keyword search available.
- `delete_conversation_summary` (and `delete_summary_rows` for a plain
  connection such as the memory viewer's) removes the row, its FTS entry
  (delete trigger) and its stored embedding.

## Schema version

`Database` owns `PRAGMA user_version` of the file (`SCHEMA_VERSION`). On open,
a lower version is brought up once:

- Version 1 rebuilds `summaries_fts` from `conversation_summaries` and removes
  embeddings stored for IDs no summary has (left behind by rows that were
  replaced rather than updated).
- Version 2 uses the labelled vector table created with the schema. Unlabelled
  vectors stay outside retrieval. Summaries retain their IDs, text and dates
  and are searchable immediately, including while new embeddings are unavailable.

A repair that fails (the file is busy, for example) is rolled back and
logged, the database opens as it is, and the repair runs at the next open. The
repair waits at most 250 ms for another connection's lock, then the
connection's usual busy timeout applies again.

## Idle vector repair

After normal startup (outside the smoke test) a daemon worker checks every five
seconds for missing or incompatible vectors. It runs in local mode or while the
active bridge has permission to search memory. A foreground request interrupts even a blocked
embedding read. The worker resumes at the next idle pass. A
separate SQLite connection and a stop signal keep inference out of startup and
shutdown. Neither the daemon nor a search waits for a batch.

- Only the configured embedding backend on loopback is eligible. The direct
  transport refuses redirects. One synthetic `ping` measures the dimension for
  a non-empty diary. A cold search miss requests another probe when idle.
  Low-power mode skips speculative probes when there are no missing, stale
  version or wrong-model rows.
- Each batch reads up to four summaries whose model, dimension or version is
  wrong or whose vector is absent. Embed the summary and topics with a 15 s
  limit per call, without holding a database lock. A conditional write checks
  both fields again and commits just that row. An edit or deletion wins.
- The labelled rows are the checkpoints. Interruptions require no cursor file.
  Provider failures delay the next attempt by 60 seconds, silently. Text search
  stays available throughout. No periodic requests keep a warm model resident.

## Activity sessions

The opt-in activity log keeps its `activity_sessions` table in the same SQLite
file, created and owned by `ActivityStore` (`memory/activity_log.spec.md`), not by
`Database`. It is never read by retrieval, the diary or the graph.

## Timers, alarms and reminders

The scheduler keeps its `scheduled_items` table in the same SQLite file, created
and owned by `ScheduleStore` (`scheduler/scheduler.spec.md`), not by `Database`.
It is never read by retrieval, the diary or the graph.

## Lists and notes

Lists, their items and quick notes keep `user_lists`, `user_list_items` and `user_notes` in the
same SQLite file, created and owned by `ListsNotesStore` (`memory/lists_notes.spec.md`), not by
`Database`. They are never read by retrieval, the diary or the graph.

## Document index

Opt-in document search keeps `document_files`, `document_chunks` and `document_index_meta` in the same
SQLite file, created and owned by `DocumentStore` (`documents/documents.spec.md`), not by `Database`.
They are never read by retrieval, the diary or the graph.

## Web chat

The opt-in web chat keeps `chat_projects`, `chats`, `chat_messages` and `chat_state`
in the same SQLite file, created and owned by `ChatStore` (`webchat/webchat.spec.md`),
not by `Database`. Messages hold redacted text only. The tables are never read by
retrieval, the diary or the graph.
