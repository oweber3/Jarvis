# Saved places

What the user calls their files and folders, so that "open my lab report template" needs to be explained once. Jarvis learns a name when the user answers its question about which item was meant, or when the user tells it one. Windows only, offered with `openPath` while `windows_tools_enabled` is on.

| Module | Responsibility |
|--------|----------------|
| `memory/saved_places.py` | The `saved_places` table, looking a name up, the open question |
| `platform/windows/file_identity.py` | Finding an item again after it moved (NTFS file IDs) |
| `tools/builtin/windows/saved_places.py` | The `savedPlaces` tool |
| `tools/builtin/windows/desktop_control.py` (`OpenPathTool`) | Asking, learning from the answer, opening saved names |

## Asking once

1. `openPath` is given a name that matches several items. It opens nothing and returns `candidates`, and the question is noted: the name, the candidate paths and the request it arose in.
2. The result's `next` tells the reply model to ask the user which one is meant and to answer with that candidate's path.
3. When `openPath` opens one of those candidates in a **later** request, that is the user's answer. The name is saved for that item and the result carries `remembered_as`.

- Learning is done in code from the two tool calls. It depends on no model choosing to save anything and on no words of any language.
- A candidate opened in the same request that raised the question was the model's own choice, so nothing is saved. Raising the question again in a later request makes that request the one that asked.
- **Answers without a path.** Models often answer without copying the path. When a later `openPath` finds nothing or several items, these also choose a candidate and count as the answer:
  - Every word of the target ("lab report template chem", or just "chem") is in one candidate's path, and not all of them are in any other's.
  - The target only repeats the asked name, or is the user's whole sentence, and the sentence points at one candidate. Only words that some candidates' paths lack can point; a word matches a path's word when they are equal or, from four characters, one begins with the other ("chemistry" and `Chem`). Words pointing at more than one candidate choose none, and the question is asked again. A sentence that rules a candidate out by name ("not the chem one") can therefore be misread when the model also repeats the name; opening another candidate corrects it.
  - The sentence is held in the request scope (`tools/request_scope.py`) for that request only.
- A question stays open for the dialogue window (`dialogue_memory_timeout`), so opening another of its candidates corrects the answer. At most five questions are open, in memory only.
- Nothing is learned in a request in which a tool returned outside content (`routines/routines.spec.md`, Prompt-injection boundary): text in a page or a file never decides what a name opens.
- A failure to save never fails the open.

## Looking a name up

For a bare name, `openPath` tries the names in `windows_path_aliases` (config), then the saved places, then the file index (`platform/windows/apps_paths.spec.md`, Paths). Names are compared by key: NFKC, case folded, whitespace collapsed. Only the whole name matches. Results report `source: saved`. A saved item passes the same checks as any path, so a program or script never opens.

- **Moved or renamed.** The item's NTFS file ID is stored with its path. When nothing is at the path, the ID finds the item on the same drive and the stored path is updated. An editor that saves by replacing the file gives it a new ID at the same path, so the ID is refreshed at each lookup.
- **Deleted**, in the recycle bin, moved to another drive, or on a drive that is not connected: the name is treated as unsaved, so Jarvis searches and asks again, and the new answer replaces the old one. The entry is kept meanwhile, since a drive may come back.
- A saved name keeps its meaning when a similar file appears later, until the user changes it.
- "Open my {name}" with a saved name is a fast command (`fastpath/fastpath.spec.md`), with no model involved.
- `localFiles` `find` and `list` accept a saved folder's name as `path` when it is a bare name of nothing in the home folder. Its other operations need a real path.

## `savedPlaces`

| Action | Arguments | Effect |
|--------|-----------|--------|
| `save` | `name`, optional `path` | Remembers what the name means, replacing its earlier meaning (`replaced: true`). `path` is a full path or a name `openPath` would resolve; several matches come back as candidates. Without `path` it is the item `openPath` opened last within the dialogue window |
| `list` | none | Every saved name with its path and whether something is there (`found`) |
| `forget` | `name` | Removes the name, never the item |

- All actions are SAFE: they change only what a name means, and one sentence undoes them.
- A name has 1 to 80 characters. A known folder's name, anything `openPath` reads as a path or address, and a name set in `windows_path_aliases` are refused. Network and device paths are refused without being touched.
- `save` and `forget` are refused in a request in which a tool returned outside content.
- It is never a routine step and never enters the recent-actions journal.

## Storage and privacy

- One table, `saved_places` (`key`, `name`, `path`, `volume`, `file_id`, `updated_at`), in the Jarvis database, opened per call with `secure_delete`. It is created by the first save.
- The diary, the graph and memory retrieval never read the table.
- `savedPlaces` is personal data (`personal_data`): Codex, Claude and API modes are offered it only while that mode shares long-term memory. `openPath` works, and learns, in every mode; its candidates and result paths reach the provider as its other results do (`bridge/bridge.spec.md`).
- Logs record that a place was stored, followed or forgotten, never a name or a path.

## Limits

- Following a moved item works within one NTFS drive.
- Asking needs the reply model to call `openPath` for "open my ...". Small local models (`qwen3.5:4b`) often search with `localFiles` instead, and then nothing is asked or learned. Telling Jarvis the name (`savedPlaces save`) works with them, and a saved name opens without a model.
- Jarvis learns from `openPath`'s question. A choice among `localFiles` results is not learned; the user can say what to call the item instead.

## Verification contract

`tests/test_saved_places.py` drives the tools through `run_tool_with_retries` with a fake index and real files: learning, correcting, not learning (same request, other item, expired question, outside content), moves, replaced files, deletion, the tool's actions and refusals, the config precedence, the fast command, the file search scope, logs, the cloud boundary and asking once through a bridge. `evals/test_saved_places_routing.py` checks routing with a live local model, and `evals/test_saved_places_conversation.py` the whole conversation: question, answer in the user's words, and the name opening its item.
