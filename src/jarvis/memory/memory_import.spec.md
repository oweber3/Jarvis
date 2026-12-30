# Pasted memory import

Jarvis provides `EXPORT_PROMPT` for the user to paste into an assistant such
as ChatGPT, Claude or Gemini. The prompt asks for stable, self-contained facts
in the third person, one per line, with credentials, payment details and
identification numbers omitted. The user pastes the resulting list into
Jarvis, reviews the parsed items individually and chooses which to keep.
The import accepts pasted text only. Parsing and saving work offline and
make no model calls.

## Review

`parse_import(text)` is pure and returns a frozen `ParsedImport` with an
ordered tuple of items and a `truncated` flag. It uses list structure and
keeps prose in any language available for review. It removes Markdown
fence markers, headings, bullet and number prefixes, blank lines and a
leading BOM. The project's secret redactor runs on each complete candidate
before any per-item cut. Lines consisting only of redaction markers,
whitespace or punctuation are dropped. `normalise_fact` determines equality,
with the first spelling and order retained.

The paste is limited to 60,000 characters, including its formatting, and a
line cut by this limit is dropped. A review contains up to 200 distinct
items of up to 300 characters each. `truncated` is true when the input
exceeds the paste limit, a candidate is shortened or another reviewable item
exceeds the item-count limit.

## Save

`store_facts(db_path, facts)` saves an approved batch or a single approved
answer from About you. It reapplies the same redaction, rejects a batch
outside the item limits or containing an empty or unusable fact, and leaves
existing rows intact. Normalised matches anywhere under User, and later
duplicates within the batch, count as `already_known`. The count of newly
written facts is `stored`. Empty batches return both counts as zero.

Approved text is stored exclusively as User data, including text phrased as
an instruction. A batch with new facts gets one new User child. If it needs
more space, it gets additional nodes under that child.
Every node contains at most 300 characters of complete fact lines. That is
within the preview graph recall uses, and leaves room below the normal
auto-split threshold for subsequent graph writes. Names and descriptions are
generic and contain no fact text.

The graph writer lock and SQLite writer wait are bounded. Graph setup,
duplicate checking and inserts run in one SQLite transaction. A failed save
raises `ImportFailed` with a display-safe message, and a failed transaction
leaves no partial import. Graph mutation listeners are notified after commit
in the writing process. Import debug output gives counts without fact text
or database details.

The normal User warm profile still has a 1,200-character budget shared with
existing User memory. Replies that use the warm profile see only what fits
in that budget, in the graph's usual order. Facts outside it remain
available through keyword search and query-driven graph recall.
