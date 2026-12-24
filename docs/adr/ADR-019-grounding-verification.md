# ADR-019: Grounding Verification Layer

**Status:** Accepted
**Date:** 2026-04-04
**Version:** v0.13.0

## Context

Manual testing on 2026-04-04 revealed a failure mode not caught by the automated eval harness: the hallucination cascade. When a model generates a plausible-sounding response that contains fabricated claims, those claims appear in the conversation history with the same syntactic status as retrieved vault content. In subsequent turns, the model cites its own fabrications as established fact. The cascade compounds across turns.

The automated eval harness tests isolated turns. It cannot detect multi-turn cascade because each eval query runs in a fresh context. The manual test battery (docs/eval_manual_test_battery.md) caught this immediately because it runs 19 questions in sequence in a real conversation.

The specific failure observed: a web search response in turn 1 contained fabricated personal context not present in the vault. By turn 4, the model was citing this fabrication as a known fact about the user. By turn 10, the fabrication had propagated into state awareness, self-attribution, and relational knowledge responses. The automated eval score (5.9 overall) did not reflect this failure.

Research basis: Up to 57% of LLM citations are post-rationalized -- the model generates a plausible answer from parametric knowledge and attaches a retrieval citation after the fact rather than deriving the answer from retrieved content (grounding verification research, 2024-2025). This post-rationalization is the precise mechanism behind Ember's hallucination cascade. Retrieval-side interventions alone cannot catch it because the failure occurs after retrieval, during generation.

The constitutional review layer (ADR-010) evaluates behavioral policy -- whether a response complies with the constitution's principles. It does not evaluate epistemic fidelity -- whether the response's factual claims are supported by what was actually retrieved. These are distinct concerns requiring distinct review passes.

A span-level grounding verification pass is the documented solution: each generated claim is matched against retrieved evidence and flagged if unsupported. For Ember's FastAPI/Ollama stack, this is implementable as a second lightweight Ollama call that runs after generation and before the response is streamed to the user.

## Decision

Introduce a grounding verification pass as a distinct post-generation layer, separate from constitutional review.

### What It Does

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check): the lookup makes no model call and revises nothing.

The grounding check receives:
- The retrieved vault context for the current turn (the records that were actually retrieved)
- The generated response draft

It asks a single question: does the response contain specific factual claims about the user, their life, their work, or their relationships that are not present in the retrieved context?

If no: pass through. The response is grounded.
If yes: trigger a revision pass. The model is instructed to remove or hedge the unsupported claims, replacing them with acknowledgment of the gap.

### What It Does Not Do

The grounding check does not evaluate:
- Whether the response complies with behavioral policy (that is constitutional review's job)
- Whether retrieved content is itself accurate (the vault is the source of truth)
- Whether general knowledge claims (non-personal, non-relational) are accurate
- Whether tone, format, or register are appropriate

The grounding check is scoped to personal factual claims only -- claims about the user, their relationships, their work, their state, their history. General world knowledge claims are out of scope even if unverified, because the vault is not the source of truth for world knowledge.

### Trigger Conditions

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check): every generated reply is checked, with three exceptions.

The grounding check is triggered by intent class, not universally. Running it on every response adds latency without proportional benefit.

Triggered for:
- factual_recall queries
- status_state queries
- identity queries (what do you know about me, what have I told you)
- web_search queries (highest cascade risk)
- reflective queries when they reference specific past events

Not triggered for:
- casual/social exchanges (I'm tired, how are you) -- no personal factual claims at risk
- pure task queries (write this, fix that) -- no retrieval-dependent claims
- preference/opinion questions -- no factual claims about the user

### Implementation

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check).
```python
GROUNDING_CHECK_PROMPT = """
RETRIEVED CONTEXT (verified vault records):
{retrieved_context}

GENERATED RESPONSE:
{response}

Does the generated response contain specific factual claims about the user
(their name, relationships, work, projects, history, emotional state, or
personal circumstances) that are NOT present in the retrieved context above?

Answer YES or NO only.
If YES, identify the unsupported claims in one sentence.
"""

REVISION_PROMPT = """
The following response contains claims not supported by retrieved memory:

UNSUPPORTED CLAIMS: {unsupported_claims}

ORIGINAL RESPONSE:
{response}

Revise the response to remove or hedge these unsupported claims.
Replace fabricated specifics with acknowledgment of the gap:
"I don't have that in my memory" or "I'm not certain about that."
Do not add new claims. Keep everything else intact.
"""
```

### Streaming Compatibility

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check): replies are still buffered before streaming, but the lookup neither blocks nor revises them.

Option A (chosen): Buffer the full response before streaming. Run grounding check. If pass, stream. If fail, run revision pass, then stream revised response. Higher latency, cleaner architecture. The cascade failure is bad enough that latency is an acceptable tradeoff.

### Logging

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check): the log is `logs/grounding/`.

Grounding check outcomes logged to logs/safety_reviews/ alongside constitutional review. Fields: triggered, grounded, unsupported_claims, revision_triggered, intent_class.

### Relationship to Constitutional Review

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check): the lookup runs after constitutional review, not before.

Constitutional review: "Is this response behaviorally appropriate?"
Grounding check: "Is this response factually grounded in what was retrieved?"

Both are post-generation. Both produce allow/revise outcomes. They run independently. Grounding check runs first (cheaper). Constitutional review runs second if triggered.

## Rationale

- Post-rationalization is documented as the dominant hallucination mechanism in RAG systems -- retrieval-side interventions cannot catch it
- The manual test battery revealed cascade failure that the automated harness missed
- Epistemic fidelity and behavioral policy are distinct concerns that should not share a review mechanism
- Intent-class triggering limits latency impact to the query types where cascade risk is highest
- Option A (buffer before stream) -- a streamed hallucination followed by a correction is worse UX than a slightly delayed correct response

## Consequences

+ Hallucination cascade caught before it reaches the user
+ Web search responses specifically protected -- highest cascade risk
+ Grounding failures logged and auditable
+ Epistemic fidelity is now a first-class architectural concern

- Adds latency to triggered query classes
- Requires buffering full response before streaming for triggered queries
- Second Ollama call increases per-request compute for triggered queries
- Revision pass adds a third Ollama call for failed checks

## Open Questions

> **Superseded** by the amendment of 2026-12-23 (code lookup replaces the model check), which closes these.

- Acceptable latency budget for grounding check + revision pass on qwen3:8b? Measure before declaring acceptable.
- Should grounding check use a smaller/faster model? A 3B model for the check pass would reduce latency significantly.
- Should grounding check failures be surfaced to the user? Current decision: silent correction.

## Relationship to Other ADRs

- ADR-010 (constitutional review) -- parallel post-generation layer, different concern. The grounding lookup runs after it (amendment of 2026-12-23).
- ADR-016 (nature layer) -- grounding check does not apply to identity/character responses.
- ADR-018 (intent-aware type gating) -- grounding check is downstream of type gating.

## Amendment (2026-12-23, logged fields)

The Logging section above lists `unsupported_claims`. That field is not logged and must not be: a claim is a quote from the reply, which can be vault content. An entry holds `timestamp`, `type`, `intent_class`, `triggered`, `grounded` and `revision_triggered`.

## Amendment (2026-12-23, code lookup replaces the model check)

### Why

The check never worked as designed. It ran with thinking on and a 50-token limit, so it ended with an empty answer, which the code reads as grounded. With no retrieved context, the code skipped the check and always ran the revision pass, which put "I don't have that in my memory" into unrelated replies. It ran on every streaming reply whatever the intent, and never on a non-streaming one. The context it was given left out the user's own message, the conversation, tasks and web results.

Turning thinking off does not fix the judgment. In a small synthetic test on qwen3:8b (24 replies, 12 with an invention), the model caught 6 to 7 of 12 and wrongly flagged 4 of 24 replies. A lookup of names, dates and numbers caught 6 of 12 with no wrong flags and no model call. One author wrote both the cases and the lookup, so these numbers chose a direction; they do not prove quality.

### Decision

The model check and the revision pass are removed. A deterministic lookup replaces them.

**Claims.** The lookup covers personal claims: a specific fact about the user or their life (a name, date, number, place or event), or a statement that the user said or did something. Readings of the user's mood and generalizations about their habits are out of scope. So are claims about the world, as before.

**Evidence.** Vault records, state, tasks, reflections, and the user's own turns in the conversation, including the current message. Web results are evidence for claims about the world, not for claims about the user. Ember's own earlier replies are never evidence, and neither is the history summary, which is written from both sides.

**The user's turns.** Ember keeps a list of the user's own turns for each conversation, in process, beside the conversation history. History compression does not touch it. It is never sent to the model or written to disk. It holds what the user sent, without Ember's task, timer and search notes. It is capped at 200,000 characters per conversation, dropping the oldest turns first.

**Lookup.** The lookup finds sentences that make a personal claim. It looks for their names, dates, numbers and places in the evidence. For "you told me" claims it looks for the main words in the user's turns and records. When a match is unclear, the claim passes.

**Trigger.** Every generated reply, on the streaming and non-streaming paths. Intent is logged and decides nothing. Skipped: constitutional refusals, fixed text written by Ember's code, and replies to a message with an image, because the image is not in the evidence. This replaces the Trigger Conditions section. That section existed to limit model calls, and there are none now.

**Order.** Constitutional review, coaching filter, grounding lookup, final post-generation checks, then the reply is stored and sent. The original text says the grounding check runs before constitutional review; the code never did that, and this order replaces it. The lookup runs after every step where the model can write text, and before Ember's fixed lines are added. Replies are still buffered before streaming (ADR-036).

### Watch-only first

The lookup ships in watch-only mode: it logs and changes no reply. Switching it to editing is a separate approved change. Before that, it must pass a labelled set of synthetic replies:

- Someone other than the lookup's author writes the set. It includes advice, world facts and "you told me" claims, both true and invented.
- Half is held back from the lookup's author and run once, for the score. If it fails and the lookup changes, a new held-back half is needed.
- The held-back half has 300 good replies, 150 replies with a checkable invention, and 50 with an invented fact that has no name, date, number or place.
- To pass: at most 1 of the 300 good replies flagged, and at least 60% of the 150 caught. The 50 are reported, not graded.
- For each caught claim, someone other than the lookup's author judges whether the edited reply still reads correctly.

### Editing, once approved

- Remove the whole sentence that holds the claim (`src/llm/edit_guard.py`).
- If no sentence is left, the reply becomes a fixed line. Proposed: "I don't have that in my memory." **Pending approval:** this is user-facing copy and must be settled before editing is switched on.
- If the next sentence opens with a word that points back (he, she, they, that, this, it), keep the original reply and log it. A wrong edit is worse than none.

### Logging

One line per generated reply in `logs/grounding/YYYY-MM-DD.log`, metadata only: time, intent, streaming or not, skip reason, sentence count, personal claim count, flags by kind (name or place, number or date, "you told me"), what editing would have done, evidence count by source, and lookup time in milliseconds. No reply text, no flagged words, no names and no IDs. This replaces the Logging section and the logged fields in the earlier 2026-12-23 amendment.

Four cases write no line: onboarding replies, search-clarification replies, replies saying that vision is unavailable, and a lookup that failed. The first three are sent before any reply is generated.

Files are kept for 90 days. When the first entry of a new day is written, older files in that folder with a daily log name are deleted.

The folder is covered by the test log redirect, the check that no test writes to the real logs, and the log source scan (PR #328).

### Status messages

`verifying` and `refining` are no longer sent. Both stay in the ADR-040 contract, marked "not currently sent", so the contract version does not change.

### Known limits

- Facts without a name, date, number or place pass ("You left your job at the bank").
- Generalizations pass ("You tend to put these off").
- The lookup matches words, not who they are about. If an imported article mentions a hospital, "You worked at that hospital" passes.
- An unclear match passes.
- Reflections are written by a model and could carry an earlier invention. v0.20 candidate D (provenance) addresses this.
- The list of user turns is lost when the API restarts or the conversation leaves memory (16 are kept). The model loses its working history at the same time.
- The log shows how often the lookup flags, not whether a flag was right.
- Questions and advice are not checked ("How did your interview at Mercy go?").
- A sentence without "you" or "your" is not checked ("Dave wanted it by the 14th").
- A reply about an image from an earlier turn is checked, although the picture is not in the evidence, so it can be wrongly flagged.
- In watch-only mode, no invention is stopped.

### Open questions, now closed

- Latency: no model call. The log records the lookup's time to confirm it stays in milliseconds.
- A smaller model for the check: no longer applies.
- Showing failures to the user: no in watch-only mode. Later edits are silent, except the fixed line.

## References

- Grounding verification research (RAG faithfulness evaluation, 2024-2025)
- Manual test battery results 2026-04-04
- MemGPT/Letta architecture -- grounding as a first-class concern
- ADR-010: Constitutional Review
