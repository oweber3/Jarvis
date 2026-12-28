# API replies

The optional `api` mode sends accepted requests to one OpenAI-compatible Chat Completions provider. The provider bills separately from a ChatGPT or Claude plan. The shared [bridge contract](../bridge/bridge.spec.md) governs the entire turn, including the queue, deadline, privacy, safety, confirmations, deduplication, unknown outcomes and delivery. Local mode imports no API transport and starts no connection. The general model backend and its background work are independent.

## Connection

- Settings > API Replies holds `api_enabled` (off by default), `api_display_name`, `api_base_url` and `api_model` (empty by default), the masked key control and the shared bounds and switches under `api_*`. Only a real true enables the mode or a sharing switch.
- One Windows Credential Manager entry, `api.connection`, holds the canonical base address and key together. The address includes the scheme, host, explicit port and path prefix, ignoring trailing slashes. Changing it clears typed input and requires a matching key. Save replaces the pair or removes it. No key goes into settings, diagnostics, errors or object representations.
- Readiness checks the address, model and presence of a matching key locally. A spare holds only the prepared catalogue and model. There is no provider probe, model discovery or inference before a request. The picker shows the configured connection and its single model without an effort menu.
- Jarvis posts directly to the base address plus `/chat/completions`. HTTPS verifies certificates and hostnames. Only loopback permits HTTP. Credentials in the address, query strings, fragments and redirects are refused. There are no cookies, telemetry, personal headers or ambient proxy settings. The bearer key is read for each POST and never cached on the service or connection.
- At most one idle connection is kept while the mode is active. A stale socket can be discarded before sending. A sent request is never retried. Stop and expiry close an in-flight socket, including during TLS negotiation or a blocked read. Reconfiguration and shutdown close the idle socket.

## Turn

- Each request starts a fresh message list. The fixed contract in `prompts.py` precedes the active reply voice, resolved on the query thread so the shared speaker policy applies. The user message carries the shared request JSON and any explicit images as data URLs.
- The only function is `jarvis_execute`. Its schema carries the allowed snapshot in name order and requires the request ID, tool name and arguments. The broker validates every call on the query thread. Tool results follow their assistant message in call order. Images accompany the batch in a labelled user message. Confirmation stops the batch immediately.
- The HTTP worker assembles choice zero from a bounded SSE stream (1 MiB per response). Only complete tool calls with IDs, the matching finish reason and `[DONE]` can run. A batch requires one more POST to continue. The number of batches is bounded by `api_max_tool_calls` as well as the broker's limit on executed calls. Only a complete final answer object reaches delivery. Partial text is never spoken.
- The log viewer shows available numeric prompt, completion and total token counts summed over the request. Provider prices and raw usage data are never logged.
- Missing or refused credentials, credit or rate limits, an unknown model or endpoint, rejected tool requests, redirects, connection loss, malformed or oversized responses and deadlines produce explicit failures. Nothing switches provider or repeats an action.
