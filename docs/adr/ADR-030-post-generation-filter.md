# ADR-030: Post-Generation Coaching Filter Architecture

**Status:** Accepted (final)
**Date:** 2026-04-13

## Context

Manual testing identified a persistent failure mode: coaching-frame closings and identity collapse strings in generated responses. These are patterns where the model slips into a generic assistant/coach persona ("Remember, you deserve...", "I'm here for you whenever...") rather than maintaining Ember's voice. The constitutional review layer (ADR-001) catches safety violations but does not target stylistic persona drift. The grounding verification layer (ADR-019) catches factual fabrication but not tonal failure.

A dedicated filter is needed that detects and rewrites these patterns without disrupting the existing post-generation pipeline.

## Decision

Implement a two-stage post-generation filter in `src/llm/coaching_filter.py`.

### Stage 1: Pattern Matcher

- Regex/string matching for coaching-frame closings and identity collapse strings.
- Fires on emotional/relational intent only — factual and retrieval responses bypass Stage 1.
- Detections result in either deletion (when the pattern can be cleanly removed) or escalation to Stage 2.
- Amendment (2026-12): deletion removes whole sentences only. A deletable tail pattern is removed with its sentence when the pattern opens that sentence; when it starts mid-sentence, the deletion is vetoed and the reply kept as generated (`src/llm/edit_guard.py`, logged as `[POSTGEN_EDIT] veto`). A cut inside a sentence left replies ending mid-thought.

### Stage 2: Small Model Rewrite

- Fires only when Stage 1 detects a pattern requiring natural language rewriting rather than simple deletion.
- Uses a small, fast model call to rewrite the flagged segment while preserving meaning.
- Does not fire on clean deletions.
- Amendment (2026-12): the rewrite runs with thinking off and an explicit context size. A rewrite that stopped at its output cap (`done_reason=length`), is empty, or is more than twice as long as the reply is rejected and the reply kept (`[POSTGEN_EDIT] reject`).

### Pipeline Placement

Post-generation, pre-stream. Runs after the model generates a response and before the response is streamed to the user. Runs after grounding verification (ADR-019), before final delivery.

> **Note (2026-12-24):** the order is now reversed. The filter runs before the grounding lookup (ADR-019 amendment of 2026-12-23).

### Logging

All interventions are logged with:
- Intent class (emotional, relational, etc.)
- Pattern matched (label only)
- Highest stage that ran (0, 1 or 2; 2 when a rewrite was attempted) and the action that changed the reply (replace, delete, rewrite, or unchanged). The action is rewrite only when the rewrite was accepted; a rejected or failed rewrite leaves delete or unchanged.
- Rewrite outcome when a rewrite was attempted (accepted, rejected, failed), else null
- Reply length before and after

Amendment (2026-12): the log is metadata only. It used to carry the original and rewritten segments and the matched text; a reply drawing on the vault is vault content, so no reply, rewrite or matched text is written to `logs/coaching_filter/`. The writer takes labels, lengths and outcomes only, so a call site cannot pass it text.

### Judge Call Separation

Flag detection and dimensional scoring use separate judge calls to prevent interference. A single combined call risks the scoring context biasing the flag detection or vice versa.

## Rationale

- Two-stage design avoids unnecessary model calls — most coaching patterns can be deleted without rewriting.
- Limiting Stage 1 to emotional/relational intent prevents false positives on factual responses that happen to contain similar phrasing.
- Post-generation placement preserves the full generation pipeline and enables logging of the unfiltered draft.
- Separate judge calls for detection vs scoring ensure neither task biases the other.

## Consequences

+ Coaching-frame closings are caught systematically rather than relying on constitutional rules.
+ Logging provides full audit trail for filter tuning.
+ Stage 2 fires rarely — minimal latency impact in the common case.
- Adds another post-generation step (after constitutional review and grounding check). **Note (2026-12-24):** the grounding step now runs after this one (ADR-019 amendment of 2026-12-23).
- Pattern list requires ongoing maintenance as new failure modes are discovered.
- Stage 2 model call adds latency when it fires.

## Alternatives Considered

### Extending constitutional review to cover coaching patterns
Rejected: constitutional review evaluates policy compliance, not stylistic drift. Mixing concerns reduces precision of both systems.

### Pre-generation prompt engineering only
Rejected: prompt instructions reduce but do not eliminate coaching patterns. Post-generation filtering is the documented effective approach for persistent persona drift.

### Single-stage filter (pattern match + delete only)
Rejected: some coaching patterns are embedded mid-sentence and cannot be cleanly deleted without breaking the response. Stage 2 handles these cases.