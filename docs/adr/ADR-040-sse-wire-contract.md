# ADR-040: Streaming SSE Wire Contract for /v1/chat/completions

**Status:** Accepted
**Date:** 2026-06-13
**Target:** v0.18.1
**Contract version:** 3

**Version history:**
- v3 (2026-10-03) -- generation failures surface on the wire. New Family-2
  `error` frame; the streaming response no longer sets `X-Ember-Vault-Used`
  (the vault badge derives from the `vault_sources` frame). See "Family 2" and
  "Resolved (generation failure)" below. Lockstep UI change: `ember-2-ui`
  parser and badge source.
- v3 amendment (2026-10-09, ADR-047) -- a second `error` code,
  `storage_failed`, and the exchange's records are stored before `[DONE]`. No
  new event type and no new field, so the contract version stays 3 and the UI
  parser is unchanged: it renders `message` and never reads `code`
  (`ember-2-ui/src/api/ember.js`, error-frame branch).
- v3 note (2026-12-24, ADR-019 amendment) -- `verifying` and `refining` are not
  currently sent: the model check they reported on is gone. Both values stay in
  the contract, so the contract version stays 3 and the UI is unchanged.
- v1 (2026-06-13) -- initial freeze of the current wire format (issue #93 PR (a)).
- v2 (2026-07-18) -- B-SSE-001 resolution: status moved from a Family-1
  `choices[0].delta.status` chunk to a top-level typed frame
  `{"type": "status", "content": "<value>"}`. See "Family 2" and "Resolved
  (B-SSE-001)" below.

## Context

`POST /v1/chat/completions` with `stream=True` returns Server-Sent Events. The
backend **serializes** the frames (`src/api/sse.py`, used by
`src/api/openai_adapter.py`); the Ember UI **parses** them
(`ember-2-ui/src/api/ember.js`). Two repositories, two languages, no shared
code is possible. Until now the wire format lived implicitly in the serializers
and was hand-synced in the UI parser -- which already produced one silent break
(status events; see B-SSE-001 below).

This ADR is the single canonical definition of that wire format. Issue #93
PR (a) consolidates the backend serializer into `src/api/sse.py` and pins it to
this contract with byte-for-byte golden tests (`tests/test_sse_contract.py`).

## Decision -- the contract

Every frame is one SSE line: `data: <payload>\n\n`. Response `media_type` is
`text/event-stream`.

### Family 1 -- OpenAI-compatible `chat.completion.chunk`

```json
{"id": "chatcmpl-<hex>", "object": "chat.completion.chunk", "created": <unix int>,
 "model": "ember-2", "choices": [{"index": 0, "delta": <delta>, "finish_reason": <null | "stop">}]}
```

Key order is fixed: `id, object, created, model, choices`; and within a choice:
`index, delta, finish_reason`. `created` is the only non-deterministic field
(wall-clock seconds). `delta` has exactly two shapes:

- **content** -- `{"content": "<text>"}`, `finish_reason: null`. The initial
  typing indicator is a content frame with `content == ""`.
- **terminal** -- `{}`, `finish_reason: "stop"`.

(Status is NOT a delta shape as of v2 -- it is a Family-2 top-level frame; see
below.)

### Family 2 -- Ember typed frames (NOT OpenAI; top-level `type`)

- **status** -- `{"type": "status", "content": "<value>"}`. The value is one of
  exactly: `searching`, `review_pending`, `review_complete`, `verifying`,
  `refining`. (`verifying` and `refining` are not currently sent.
  `searching` is emitted by `openai_adapter`;
  `review_pending`/`review_complete` are `StatusSignal` names from
  `src/llm/adapter.py`, the ADR-036 review signals.) The phase is carried
  in `content` -- the field the UI parser reads. Emitted by `sse_status()`.
- **web sources** -- `{"type": "sources", "sources": [{"title": "<str>", "url": "<str>"}, ...]}`
- **vault sources** -- `{"type": "vault_sources", "sources": [{"type": "<state|conversation|...>", "timestamp": "<iso>", "summary": "<str>"}, ...]}`
- **error** (v3) -- `{"type": "error", "code": "generation_failed", "message": "Ember couldn't generate a reply. Check that the model server is reachable."}`.
  Emitted by `sse_error()` when generation raises inside the SSE generator.
  `code` is a stable machine value; `message` is fixed user-facing text, one
  per code. Exception detail is logged server-side and never placed on the
  wire. Defined codes:
  - `generation_failed` -- the message above.
  - `storage_failed` (v3 amendment, ADR-047) -- `"Ember couldn't save this
    conversation, so the reply wasn't sent. Check that the vault is
    reachable."` Sent when the exchange's user turn, conversation record or
    reply cannot be written to the vault, including a vault whose writes are
    blocked after an unverified swap.

### Terminator

`data: [DONE]\n\n` (literal text, not JSON).

### Per-turn frame ordering

Optional status frames -> initial `content: ""` -> content tokens ->
[optional web `sources`] -> [optional `vault_sources`] -> terminal `stop` ->
`[DONE]`. Canned early-return paths emit a single content frame -> `stop` ->
`[DONE]` (no status or sources).

Failed generation (v3): optional status frames -> initial `content: ""` ->
`error` -> terminal `stop` -> `[DONE]`. No `sources` or `vault_sources` frame
follows an `error`, and no content tokens are emitted by the grounded
(buffer-then-stream) path before it.

Storage failure (v3 amendment, ADR-047):
- The user turn cannot be stored: `error` (`storage_failed`) -> terminal
  `stop` -> `[DONE]`. No status frame, no initial content frame: nothing is
  generated for an exchange Ember cannot save. A non-streaming request gets
  HTTP 500.
- The reply cannot be stored: optional status frames -> initial
  `content: ""` -> `error` (`storage_failed`) -> terminal `stop` -> `[DONE]`.
  The reply is never sent.

Stored before `[DONE]` (v3 amendment, ADR-047): when the client reads
`[DONE]`, the exchange's user turn, its assistant turn and any pending
confirmation (ADR-038) are already in the vault. The grounded path stores the
reply before re-streaming it, so a client that disconnects mid-stream still
leaves a complete assistant turn. Derived work (state extraction, commitment
and task-offer detection) runs after `[DONE]`.

## Resolved (generation failure)

Response headers flush before the SSE generator runs. An exception inside the
generator therefore reached the client as HTTP 200 with whatever headers were
computed up front (including `X-Ember-Vault-Used: true`) and an empty body, which
the UI rendered as an empty reply. v3 adds the `error` frame as the in-band
failure signal.

`X-Ember-Vault-Used` is removed from the streaming response for the same
reason: it is computed before generation, so it cannot reflect a failed turn
or a post-generation substitution that clears the sources. The vault badge
derives from the `vault_sources` frame, which is emitted only after generation
succeeds and is suppressed when the response is substituted. The header is
unchanged on the non-streaming path, where the response is only sent after
generation completes. `X-Ember-Web-Search` and `X-Ember-Vision-Used` are
unchanged.

Note (2026-10-14): `X-Ember-Web-Search` can also carry `empty` (a search ran
and found nothing) or `unavailable` (the search request failed, or SearXNG
returned nothing while engines were unresponsive). Both appear only when no
web results were used; `true` keeps its meaning. The UI badges only on
`true`, so clients that ignore the new values are unaffected. SSE frames are
unchanged; this note does not bump the contract version.

Note (2026-10-16): `unavailable` also covers a search that returned hits but
yielded nothing usable: every hit rejected as irrelevant (reason
`low_relevance`, junk-hit filter, off by default) or removed by AI-document
quarantine (reason `filtered`). The header value and the disclosure line are
unchanged; the reason is model-facing only and is not on the wire.

Because retrieval stats are credited only for records the model received, the
delivery commit now runs after generation succeeds (ADR-015); a failed or
partially streamed turn does not commit.

## Resolved (B-SSE-001)

In v1 the backend shipped status as `choices[0].delta.status` (a Family-1
delta), while the UI parser (`ember.js`) checked for a **top-level** frame with
a `content` field -- so every status event was silently dropped. v2 resolves
this by moving status to a top-level typed frame,
`{"type": "status", "content": "<value>"}`, a sibling of the `sources` /
`vault_sources` frames and consistent with them (all Family-2 frames are
top-level typed). Because the v1 `delta.status` frames were never consumed by
the UI, no working behavior was broken by the move.

This was executed under the change procedure below: the backend serializer
(`sse_status()`) and the golden tests were updated in lockstep with this ADR and
the contract-version bump (v1 -> v2). The matching UI parser consolidation lands
in the `ember-2-ui` repo; because the UI already reads the top-level `content`
field, the backend change alone restores status delivery.

## Change procedure (the unfreeze rule)

Any change to an existing event shape, or any new event type, MUST be a single
coordinated change set that does all four:

1. Update the backend serializer (`src/api/sse.py`).
2. Update the UI parser (`ember-2-ui/src/api/ember.js`).
3. Update this ADR and bump **Contract version** above.
4. Update the backend golden-frame tests (`tests/test_sse_contract.py`).

"Frozen" means no event-shape change lands in one repository without the
matching change in the other and a contract-version bump. A backend-only or
UI-only event-shape change is a contract violation -- it is exactly the silent
break this ADR exists to prevent. The B-SSE-001 status reconciliation (v1 -> v2)
was the first worked example of this procedure.

## Consequences

- One canonical source for the wire format; `src/api/sse.py` is its only
  producer and the golden tests pin it byte-for-byte.
- The status mismatch is now visible and fixable via a defined procedure rather
  than rotting silently.
- Cross-repo coordination is required only when the contract changes, not for
  internal refactors of either the serializer or the parser, provided the wire
  format is unchanged.

## References

- `src/api/sse.py` -- the serializer (single producer).
- `tests/test_sse_contract.py` -- golden-frame tests (frozen to this contract).
- `ember-2-ui/src/api/ember.js` -- the UI parser (consumer).
- `docs/adr/ADR-047-exchange-persistence.md` -- what is stored before
  `[DONE]`, and the `storage_failed` code.
- `docs/adr/ADR-036-fast-streaming-review-signal.md` -- defers the richer
  review-event protocol; its `review_pending`/`review_complete` status values
  are pinned here.
- `docs/KNOWN_ISSUES.md` -- B-SSE-001 (status shape mismatch).
- Issue #93 -- the chat_completions decomposition this PR (a) is the first step of.
