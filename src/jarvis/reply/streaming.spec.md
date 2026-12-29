# Spoken Replies

How a voice reply written by the local model, Codex or Claude is spoken sentence by sentence, starting while the model is still writing when that is safe, and how an interrupted reply is remembered. Code: `streaming.py` (cutting, holding back, one record per turn), `engine.py` (which responses may start), `listening/listener.py` (`_ReplySpeech`, the listener side), `output/tts.py` (`Utterance`), `utils/redact.py` (`can_split`).

## Scope

- Voice requests at the PC answered by the local model, Codex or Claude. `speak_replies_early` (default `true`) controls only when speech begins. Off waits for the complete reply and speaks it whole. `_generate_reply` gives the engine a `VoiceReply` when the voice engine declares `speaks_sentences`. All built-in engines do. With any other engine, the finished reply goes to `speak` whole.
- Text chat, web chat and phone requests never get a `VoiceReply`. They are not streamed, never speak at the PC, and their delivered text is untouched by this module.
- API replies, fast commands, confirmation questions and announcements wait for their complete text. Shared speakers keep their own policy and output path.
- No prompt, model or number of model calls depends on this. A backend whose stream arrives in one piece works: the text is spoken when it arrives.

## Which responses are spoken early

### Codex and Claude

After dispatch only, the bridge can offer the `reply` string of an identified final answer with `status` already set to `completed` ([bridge delivery](../bridge/bridge.spec.md#delivery)). Only complete, redaction-safe pieces can precede validation. The completed turn decides what remains to say. A later draft, block, echo or gap stops early speech until the final answer. Suspicious units also wait. Literal control tags in the validated reply are retained. Only a conflicting or invalid final answer, a later `jarvis_execute` call (refused), timeout or provider failure ends the reply with `BROKE_OFF`. A cancellation follows Interruption below instead.

### Local model

A local response can start before it is complete only when **nothing it could still contain would replace its text**. That is known before the model is called:

1. In tool-model mode, the reply phase: the tool phase is over and the reply model is offered no tools.
2. Otherwise, a turn whose allow-list holds nothing but `stop` and `toolSearchTool`, with no plan step left that asks for another tool.

In every other turn a model may write prose and then call a tool, and the tool's result replaces the prose. Those responses are held until complete, and only the final reply is spoken, sentence by sentence.

**The first sentence handed to speech makes the response the answer.** Nothing replaces it, retries it or adds a second answer:

- A tool call later in the same response is not run. For anything but `stop`, outside tool-model mode, the reply ends with `NOT_LOOKED_UP`, so the user knows no lookup happened.
- The turn ends with that response. The malformed-output fallback does not apply to it.

An eligible response is still held until complete when:

- the provider is `openai_compatible` with `llm_thinking_enabled` on, because its reasoning can be part of the visible text;
- it opens like data, a code fence, a tag or a call to a known tool;
- it opens with a `<think>` or `<thinking>` block that has not ended. The block is never spoken, and the text after it is judged afresh;
- the voice is still loading. The model keeps writing and is never blocked by it.

Text that looks like a tool call, a control token or a reasoning tag is never spoken, wherever it appears. Once a sentence contains it, nothing more is spoken until the response is complete. Then the reply is cut before a tool call. A control token or reasoning tag means the response is broken, and the reply ends as a failure (below). Ollama's separate `thinking` field never reaches this path.

## Cutting into sentences

`next_unit` judges by punctuation, whitespace and word shape. There is no word list and no language setting.

- `. ! ? …` and the Arabic, Urdu, Devanagari, Armenian, Ethiopic and Khmer full stops and question marks end a sentence when whitespace follows, with any closing quotes or brackets. Decimals, addresses, file names and versions contain no such whitespace. Full-width `。！？｡` end it at once. A line break always ends a piece.
- A full stop stays with its word when the word looks like a shortening: one or two digits, initials, a capitalised word of up to four letters, a Latin word without vowels, a short word before a digit, or when a lower-case letter follows. **A wrong guess joins two sentences; it never cuts one in half.** A short capitalised word at the end of a sentence therefore delays the pause by one sentence.
- A fenced code block is one piece. A sentence never ends inside inline code, emphasis or a link.
- List numbers are not read out, as in a whole reply.

The joined pieces are exactly the original text.

## Redaction

Streamed text is scrubbed (`scrub_secrets`) before it is spoken, shown, logged or stored. A piece never ends where a redaction rule could still match across the cut (`can_split`), so scrubbing piece by piece gives the same result as scrubbing the whole text. A key that arrives in several parts is therefore replaced as one. A new redaction rule that spans whitespace must be reflected in `can_split`.

Every response that qualifies under "Which responses are spoken early" is scrubbed, even if it was too short to start early. Other local replies keep their wording. The bridges always redact final text, including held and typed replies.

## One reply, one record

A reply is one `Utterance` with one place in the queue. It is shown on the console and stored once, when the model has finished, with the same private-turn rules as any reply. The wording shown is the wording spoken, apart from speech preprocessing.

The first sentence opens the reply for the listener exactly as a whole reply does: the engagement ends, the echo detector starts tracking and the face speaks at the first audio. Each further sentence is added to the echo detector's text. The hot window opens after the last sentence plays successfully. Failed playback leaves it closed and reports a speaker problem. The turn's latency line carries a `first text` mark beside `TTS requested` and first audio.

A held reply is spoken after the engine returns, outside the shared query lock.

## Interruption

Stop, a barge-in that becomes a request, and shutdown cancel the model call and the voice together.

- **Interrupted while the model writes:** if a sentence had begun to sound, the turn is stored as what was heard followed by `[interrupted]`. If nothing was heard, nothing is stored (`reply.spec.md`, Stopping a reply).
- **Interrupted after the reply was stored:** the stored text becomes what was heard followed by `[interrupted]`, or the mark alone (`DialogueMemory.interrupt_message`). The rest is gone from the reply context and the diary. Rewind in the web chat still finds the turn by its whole text.
- The sentence being said when the voice is cut counts as heard, because the voice engines report no position within it.
- A stop that arrives before a reply has opened never marks another reply. A finished reply is never marked.

The console and an open web chat may already show the whole text of a reply that is interrupted after the model finished.

## Failure

If the model, the connection or the response fails after a sentence was handed over, the reply ends with `BROKE_OFF`. The start is not repeated and the request is not retried. The turn is stored once as the spoken part plus that sentence, with the ⚠️ console icon. A failure before the first sentence takes the ordinary error and fallback paths. A failing voice never ends the reply: its text is still shown and stored.

## Limitations

- Local replies to requests with real tools on offer start only when the model has finished, so they gain nothing while it writes.
- Inline reasoning with no opening tag cannot be told from an answer until its closing tag arrives, so its start could be spoken.
- `BROKE_OFF` and `NOT_LOOKED_UP` are in English, like the engine's other fixed error replies.

## Checking it

`tests/test_streamed_reply.py` and `tests/test_bridge_streaming.py` cover the rules above with fake models, voices and clocks. `python scripts/benchmark_voice_turn.py --sentence-delay-ms 250` compares sentence and whole-reply speech with a simulated model and voice.
