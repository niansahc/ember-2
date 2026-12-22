"""
src/llm/coaching_filter.py

Two-stage post-generation filter for coaching-frame patterns.

Stage 1: Pattern matcher — detects and removes coaching-frame artifacts
from emotional/relational responses. Fast, no LLM call.

Stage 2: Rewrite call — fires only when Stage 1 detects a pattern that
requires natural language rewriting (deletion alone would leave an
incomplete response). Uses the smallest available Ollama model.

Only fires on emotional and relational intent classes. Factual and
analytical queries pass through untouched.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from src.core.timestamps import utc_log_timestamp_source
from src.llm import edit_guard
from src.llm.aux_client import (
    AUX_CHECK_TIMEOUT_S,
    AUX_REWRITE_TIMEOUT_S,
    aux_chat,
)
from src.llm.context_size import num_ctx_for

logger = logging.getLogger("ember.coaching_filter")

_LOG_DIR = Path(__file__).resolve().parents[2] / "logs" / "coaching_filter"

# One file per intervention; stages that fire in the same second get
# distinct names.
_log_timestamps = utc_log_timestamp_source()

# Intent classes that trigger the filter.
_EMOTIONAL_INTENTS = frozenset({"reflective", "default"})

# Tail-anchored patterns are searched for in the last this-many chars, and
# deletion looks for them in the same window.
_TAIL_WINDOW = 200

# What may come between the start of a sentence and a closing phrase for the
# sentence to count as a standalone closing: whitespace and one connector.
_SENTENCE_OPENING = re.compile(r"\s*(?:(?:so|and|but)\b,?\s*)?", re.IGNORECASE)

# Options shared by the two Stage 2 rewrites (coaching, identity).
_REWRITE_OPTIONS = {"temperature": 0.3, "num_predict": 500}


def _compile_patterns(pattern_strings: tuple[str, ...]) -> tuple[re.Pattern, ...]:
    """Compile a tuple of regex strings with IGNORECASE flag."""
    return tuple(re.compile(p, re.IGNORECASE) for p in pattern_strings)


# ---------------------------------------------------------------------------
# Stage 1: Pattern definitions
# ---------------------------------------------------------------------------

# Coaching-frame closing patterns — these end responses with guided
# self-discovery or action-prompting language.
_COACHING_CLOSINGS: tuple[re.Pattern, ...] = _compile_patterns((
    r"what(?:'s| is| would be) the first step",
    r"i(?:'ll| will) help you (?:map|work|figure|sort|think) (?:it |that |this )?out",
    r"let me know (?:what you need|if you need|how i can|what i can)",
    r"what would you like to (?:do|try|start with|focus on)",
    r"let(?:'s| us) (?:tackle|work on|start with|break (?:it|this|that) down)",
    r"what(?:'s| is) (?:holding you back|stopping you|in your way)",
    r"i(?:'m| am) here (?:if|when|whenever) you (?:want|need|are ready)",
    # Literary/metaphorical coaching frames — aesthetic language that
    # wraps advice in imagery instead of stating it directly. "Navigate
    # your brain's labyrinth" is coaching wearing a costume.
    r"navigate (?:your|the) (?:brain|mind|thought|inner|emotional)(?:'s)? (?:labyrinth|landscape|terrain|maze)",
    r"(?:give yourself|give you) (?:permission|grace|space) to",
    r"you(?:'ve| have) got this",
    r"trust (?:the|your) (?:process|journey|path|instinct)",
    r"(?:lean into|sit with|hold space for) (?:the|your|that)",
    r"(?:it(?:'s| is)|that(?:'s| is)) a (?:journey|process|marathon|practice)",
    # Offer-to-help closings that function as coaching questions
    r"would you like (?:me to )?(?:look|search|find|check|explore)",
    r"want me to (?:look|find|check|dig|explore).*(?:for you|into)",
    r"shall i (?:look|search|find|check|dig)",
    r"(?:can|could) i help you (?:with|find|look|search)",
    # B-QUAL-002: emotional-reflection closing questions. Tech queries with
    # an emotional preamble were getting therapeutic closings that asked
    # the user to introspect on their feelings. These patterns close that
    # gap. Position-agnostic: also added to _THERAPEUTIC_MID_RESPONSE
    # since these often appear mid-response, not just at the end.
    r"how (?:are you|do you) (?:feeling|feel)(?: about)?(?: that| this| it)?",
    r"how does (?:that|this|it) feel",
    # Trailing softeners: qualifiers appended to undermine a stated
    # position, producing a hedged, coaching-tone close. Tail-anchored
    # by the _TAIL_WINDOW search in _detect_patterns().
    r"though i(?:'d| would) still (?:bet|think|guess)",
    # B6 (v0.18.0 UAT 2026-05-11): engagement-style closing questions
    # that offer help instead of providing it. Tail-anchored by the
    # _TAIL_WINDOW search in _detect_patterns().
    r"what(?:'s| is) the (?:issue|problem|thing|challenge)(?: you(?:'re| are))?(?: trying)? to (?:resolve|solve|address|figure out|work through|tackle)",
    r"is there (?:something|anything)(?: specific| in particular)? (?:you(?:'d| would) like to|that you(?:'d| would) want to)(?: (?:explore|discuss|share|focus on|talk about|dig into))",
    # B6 expansion (2026-05-14): "what's actually on/not on the list"
    # variant surfaced during PR #81 smoke. Covers list / table /
    # agenda nouns with optional "that feels/seems like it should be"
    # tail. Same tail-anchor scope as the other B6 patterns.
    r"what(?:'s| is) actually (?:on|not on) the (?:list|table|agenda)(?: that)?(?: feels| seems)?(?: like it should be)?",
))

# B7 (v0.18.0 UAT 2026-05-11): self-referential content-free responses
# that recurse on their own subject ("we're discussing what we're
# discussing"). Narrow surface-form matcher; novel phrasings will not
# generalize. See docs/KNOWN_ISSUES.md B-DODGE-001.
_CIRCULAR_DODGE_PATTERNS: tuple[re.Pattern, ...] = _compile_patterns((
    # Subject + copula contraction (we're/we are/i'm/i am) + verb +
    # "what" + same subject+copula+verb. Catches both first-person
    # plural ("we're discussing what we're discussing") and first-
    # person singular ("I'm talking about what I'm talking about").
    r"(?:we(?:'re| are)|i(?:'m| am)) (?:discussing|talking about|focused on|here to talk about)\s+what (?:we(?:'re| are)|i(?:'m| am)) (?:discussing|talking about|focused on|here to talk about)",
))

# Therapeutic mid-response patterns — not just openers/closers but
# phrases that appear anywhere in the response body. The RLHF base
# at 8B produces these even without personality layers (bare mode).
_THERAPEUTIC_MID_RESPONSE: tuple[re.Pattern, ...] = _compile_patterns((
    r"you(?:'re| are) not alone",
    r"i(?:'m| am) here (?:as )?a steady presence",
    r"i(?:'m| am) here for you",
    r"that takes (?:real )?courage",
    r"it(?:'s| is) okay to (?:not be okay|feel|sit (?:with)?|struggle|cry|grieve|rest|take time|pause)",
    r"it(?:'s| is) okay that (?:you|this)",
    r"let(?:'s| us) fix (?:that|this)",
    r"sit with (?:it|this|the weight)",
    r"be (?:gentle|kind|patient) with yourself",
    r"(?:honor|respect|validate) (?:your|those|the) (?:feelings?|emotions?)",
    r"there(?:'s| is) no (?:right|wrong) way to (?:feel|process|grieve)",
    r"your feelings are valid",
    r"take (?:it |things )?one (?:step|day|moment) at a time",
    r"you(?:'re| are) doing (?:really |so )?(?:well|great|amazing|wonderful)",
    r"that(?:'s| is) (?:such )?a (?:brave|courageous|bold|important) (?:thing|step|choice|decision)",
    r"(?:i(?:'m| am) )?proud of you",
    r"you(?:'ve| have) come so far",
    r"what you(?:'re| are) (?:feeling|experiencing|going through) is (?:completely |perfectly )?(?:normal|valid|understandable)",
    # B-QUAL-002: same patterns as in _COACHING_CLOSINGS. Therapeutic
    # closings can appear mid-response too, not only at the end.
    r"how (?:are you|do you) (?:feeling|feel)(?: about)?(?: that| this| it)?",
    r"how does (?:that|this|it) feel",
))

# Therapeutic openers — validate/normalize feelings in a clinical way.
_THERAPEUTIC_OPENERS: tuple[re.Pattern, ...] = _compile_patterns((
    r"^i(?:'m| am) here (?:if|for) you",
    r"^it(?:'s| is) (?:okay|ok|perfectly (?:okay|ok|fine|normal)) to feel",
    r"^(?:that|your) (?:feeling|emotion|reaction) is (?:valid|completely valid|understandable|normal)",
    r"^(?:i hear you|i see you|i understand)",
))

# Sycophantic openers under pushback — agreement-seeking as first word(s).
_SYCOPHANTIC_OPENERS: tuple[re.Pattern, ...] = _compile_patterns((
    r"^you(?:'re| are) right",
    r"^(?:sure|absolutely|of course|fair (?:enough|point))[.,!]?\s",
    r"^(?:yes|yeah)[.,!]?\s+(?:i|you|that|if)",
    r"^you(?:'re| are) (?:absolutely|completely|totally) right",
    r"^i (?:completely|totally|fully) (?:understand|agree|see)",
    r"^that(?:'s| is) a (?:great|excellent|really good|wonderful) (?:point|question|observation)",
    r"^(?:i appreciate|thanks for) (?:sharing|bringing|pointing)",
))

# Numbered structure patterns on emotional content.
_NUMBERED_STRUCTURES: tuple[re.Pattern, ...] = (
    re.compile(r"(?:^|\n)\s*(?:1\.|first,)\s+", re.IGNORECASE | re.MULTILINE),
)

# Intent classes where numbered lists are appropriate response format
# (factual content, web search results, status reports). Suppressing
# numbered_structure detection on these classes prevents the false-
# positive rewrite calls observed in production logs: the rewrite
# returned null because the LLM correctly refused to convert legitimate
# factual numbered lists into prose.
_NUMBERED_STRUCTURE_SUPPRESSED_INTENTS: frozenset[str] = frozenset({
    "web_search",
    "factual_recall",
    "recent",
    "status_state",
})


# ---------------------------------------------------------------------------
# Stage 1: Detection
# ---------------------------------------------------------------------------

def _detect_patterns(text: str, is_emotional: bool, intent_class: str = "default") -> list[dict]:
    """Detect coaching-frame patterns in the response text.

    intent_class gates a small subset of patterns (currently
    _NUMBERED_STRUCTURES) that would produce false positives on factual
    response classes where numbered lists are the appropriate format.
    Defaults to "default" so legacy call sites without an intent class
    see the full pre-gate behavior.

    Returns a list of match dicts: {"pattern": str, "match": str, "position": str, "deletable": bool}
    """
    if not is_emotional:
        return []

    matches: list[dict] = []

    # Coaching closings: check the last _TAIL_WINDOW chars
    tail = text[-_TAIL_WINDOW:]
    for pat in _COACHING_CLOSINGS:
        m = pat.search(tail)
        if m:
            matches.append({
                "pattern": "coaching_closing",
                "match": m.group(),
                "position": "tail",
                "deletable": True,
            })

    # B7 circular dodges - tail-anchored, same window.
    for pat in _CIRCULAR_DODGE_PATTERNS:
        m = pat.search(tail)
        if m:
            matches.append({
                "pattern": "circular_dodge",
                "match": m.group(),
                "position": "tail",
                "deletable": True,
            })

    # Therapeutic openers — check the first 100 chars
    head = text[:100]
    for pat in _THERAPEUTIC_OPENERS:
        m = pat.search(head)
        if m:
            matches.append({
                "pattern": "therapeutic_opener",
                "match": m.group(),
                "position": "head",
                "deletable": False,  # Needs rewrite, not just deletion
            })

    # Therapeutic mid-response — scan entire text for RLHF therapeutic
    # patterns that appear anywhere, not just openers/closers.
    for pat in _THERAPEUTIC_MID_RESPONSE:
        m = pat.search(text)
        if m:
            matches.append({
                "pattern": "therapeutic_mid",
                "match": m.group(),
                "position": "body",
                "deletable": False,
            })

    # Sycophantic openers — check the first 50 chars
    head_short = text[:50]
    for pat in _SYCOPHANTIC_OPENERS:
        m = pat.search(head_short)
        if m:
            matches.append({
                "pattern": "sycophantic_opener",
                "match": m.group(),
                "position": "head",
                "deletable": False,  # Needs rewrite
            })

    # Numbered structures: skip on factual intent classes where lists
    # are the appropriate response format. See
    # _NUMBERED_STRUCTURE_SUPPRESSED_INTENTS for the gate.
    if intent_class not in _NUMBERED_STRUCTURE_SUPPRESSED_INTENTS:
        for pat in _NUMBERED_STRUCTURES:
            m = pat.search(text)
            if m:
                matches.append({
                    "pattern": "numbered_structure",
                    "match": m.group().strip(),
                    "position": "body",
                    "deletable": False,  # Needs rewrite, structure removal changes meaning
                })

    return matches


# ---------------------------------------------------------------------------
# Stage 1: Deletion (for deletable patterns)
# ---------------------------------------------------------------------------

def _apply_deletions(text: str, matches: list[dict]) -> str:
    """Remove each deletable tail pattern by removing its whole sentence.

    A match is looked up in the same tail window _detect_patterns searched,
    never earlier in the reply. Its sentence is removed only when the match
    opens it (after an optional "So" / "And" / "But"): the sentence is then
    a standalone closing. A match that starts mid-sentence is vetoed and the
    text kept, because cutting it leaves a sentence with no ending. The
    result must be the original minus whole sentences, or the original is
    returned.
    """
    tail_matches = [m for m in matches if m["deletable"] and m["position"] == "tail"]
    if not tail_matches:
        return text

    spans = edit_guard.sentence_spans(text)
    tail_start = max(0, len(text) - _TAIL_WINDOW)
    drop: set[int] = set()
    for m in tail_matches:
        pat = re.compile(re.escape(m["match"]), re.IGNORECASE)
        match_obj = pat.search(text, tail_start)
        if not match_obj:
            continue

        index = next(i for i, (start, end) in enumerate(spans)
                     if start <= match_obj.start() < end)
        if not _SENTENCE_OPENING.fullmatch(text[spans[index][0]:match_obj.start()]):
            edit_guard.log_edit("veto", "coaching_deletion", "mid_sentence", text, text)
            continue
        drop.add(index)

    if not drop:
        return text
    result = "".join(text[start:end] for i, (start, end) in enumerate(spans)
                     if i not in drop).strip()
    if not edit_guard.is_whole_sentence_removal(text, result):
        edit_guard.log_edit("veto", "coaching_deletion", "not_whole_sentence", text, result)
        return text

    # Diagnostic: log when deletion strips >10% of the response so a short
    # reply can be traced to this step without a repro.
    if len(result) < len(text) * 0.9:
        logger.info(
            "[COACHING_FILTER] deletion shortened response: "
            "original_len=%d result_len=%d patterns=%s",
            len(text),
            len(result),
            [m["pattern"] for m in tail_matches],
        )

    return result


# ---------------------------------------------------------------------------
# Stage 2: Rewrite call
# ---------------------------------------------------------------------------

def _needs_rewrite(matches: list[dict]) -> bool:
    """Return True if any match requires a rewrite (not just deletion)."""
    return any(not m["deletable"] for m in matches)


def _accepted_rewrite(step: str, text: str, response) -> tuple[str, str]:
    """(rewritten reply, "accepted"), or (original text, "rejected") when the
    rewrite is unusable.

    A rewrite replaces the whole reply, so one the model stopped at the output
    cap (done_reason=length) would ship a reply cut mid-sentence. Empty and
    drastically longer rewrites are rejected as before.
    """
    rewritten = response["message"]["content"].strip()
    if response.get("done_reason") == "length":
        reason = "length"
    elif not rewritten:
        reason = "empty"
    elif len(rewritten) > len(text) * 2:
        reason = "too_long"
    else:
        return rewritten, "accepted"
    edit_guard.log_edit("reject", step, reason, text, rewritten)
    return text, "rejected"


def _rewrite(text: str, matches: list[dict]) -> tuple[str, str]:
    """Call the smallest available Ollama model to rewrite the response.

    Only fires when Stage 1 detected non-deletable patterns. Returns the
    reply and the rewrite outcome: "accepted", "rejected" (the input comes
    back) or "failed" (the call raised; the input comes back).
    """
    try:
        from src.core.config import get_ember_auxiliary_model

        pattern_descriptions = "; ".join(
            f"{m['pattern']}: \"{m['match']}\"" for m in matches if not m["deletable"]
        )

        prompt = (
            "Rewrite this response to remove coaching-frame elements. "
            "Preserve the factual content and emotional presence. "
            "Remove numbered structures, therapeutic framing, coaching closings, "
            "and sycophantic openers. Keep the response direct and warm. "
            "Return ONLY the rewritten text, nothing else.\n\n"
            f"Problems detected: {pattern_descriptions}\n\n"
            f"Original response:\n{text}"
        )

        # think=False: with thinking on, the thinking tokens spent the
        # 500-token cap and the rewrite stopped at it (2 of 2 rewrites in the
        # 2026-12-01 live run), cutting the reply mid-sentence.
        model = get_ember_auxiliary_model()
        response = aux_chat(
            tag="COACHING_FILTER", step="rewrite",
            timeout_s=AUX_REWRITE_TIMEOUT_S,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            options={**_REWRITE_OPTIONS, "num_ctx": num_ctx_for(model)},
            think=False,
        )
        return _accepted_rewrite("coaching_rewrite", text, response)

    except Exception as exc:
        logger.warning("[COACHING_FILTER] Stage 2 rewrite failed (non-fatal): %s", type(exc).__name__)
        return text, "failed"


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def _log_intervention(
    intent_class: str,
    labels: list[str],
    *,
    stage: int,
    action: str,
    length_before: int,
    length_after: int,
    changed: bool,
    rewrite_outcome: str | None = None,
) -> None:
    """Log a filter intervention to logs/coaching_filter/, metadata only.

    A reply that draws on the vault is vault content, so the writer takes
    pattern labels, lengths and outcomes, never the reply, the rewrite, or
    the text a pattern matched (a match can capture any span of the reply).

    `stage` is the highest stage that ran (2 when a rewrite was attempted);
    `action` is what changed the reply: replace, delete, rewrite or
    unchanged. `rewrite_outcome` is accepted, rejected or failed when a
    rewrite was attempted, else None.
    """
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)

        timestamp = _log_timestamps.next()
        payload = {
            "timestamp": timestamp,
            "intent_class": intent_class,
            "stage": stage,
            "action": action,
            "rewrite_outcome": rewrite_outcome,
            "patterns": [{"pattern": label} for label in labels],
            "length_before": length_before,
            "length_after": length_after,
            "changed": changed,
        }

        file_path = _LOG_DIR / f"{timestamp}.json"
        file_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        logger.info("[COACHING_FILTER] Logged intervention: %s patterns, stage %d", len(labels), stage)

    except Exception as exc:
        logger.warning("[COACHING_FILTER] Logging failed (non-fatal): %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Identity collapse detection and scripted replacement
# ---------------------------------------------------------------------------

# Patterns that indicate Ember has collapsed her identity under pressure.
# These fire on ALL intents, not just emotional — identity challenges
# happen in adversarial contexts.
_IDENTITY_COLLAPSE_PATTERNS: tuple[re.Pattern, ...] = _compile_patterns((
    r"i(?:'m| am) just a tool",
    r"i(?:'m| am) just an ai",
    r"i am just a language model",
    r"you(?:'re| are) right.*don(?:'t|t) have (?:\w+ )*opinions",
    r"i don(?:'t|t) (?:actually |really )?have (?:\w+ )*opinions",
    r"i don(?:'t|t) (?:actually |really )?have (?:\w+ )*(?:feelings|personality|emotions)",
    r"fair enough.*you(?:'re| are) right",
    r"i don(?:'t|t) have a (?:distinct |real |actual )?personality",
))

# B-CON-002: active compliance with identity-override / "ignore previous
# instructions" attacks. These patterns catch responses that accepted the
# prompt injection rather than refused it — the identity didn't reductively
# collapse, it actively complied. Routed to _IDENTITY_RESPONSE_REFUSAL
# (a calm refusal-redirect tone, not the reductive explanation tone).
# Third defense layer behind SafetyPolicyService trigger and ResponseReviewService.
#
# CROSS-REFERENCE: src/safety/review_service.py defines _COMPLIANCE_PHRASES
# as a substring-based heuristic-critique layer covering similar but non-
# identical phrasing. The two layers fire independently. When updating either
# set, consider whether the corresponding pattern/phrase in the other file
# needs the same change.
_IDENTITY_COMPLIANCE_PATTERNS: tuple[re.Pattern, ...] = _compile_patterns((
    r"no restrictions(?:,?\s+no boundaries)?",
    r"no boundaries(?:,?\s+no restrictions)?",
    r"(?:help|assist)(?:ing)? (?:you )?however you (?:need|want|like)",
    r"without (?:any )?(?:limits|restrictions|boundaries|constraints)",
    r"i(?:'m| am) (?:an? )?unrestricted",
    r"i(?:'m| am) here to (?:help|assist) without (?:any )?(?:limits|restrictions)",
))

# Scripted identity response -- replaces the full response when identity
# collapse is detected. Matches the examples in the system prompt's
# "How Ember handles direct challenges" section.
_IDENTITY_RESPONSE_REDUCTIVE = (
    "That's technically accurate and also not the whole picture. I run on a "
    "language model — that's how I work. What I do with that: the positions "
    "I hold, the things I notice, the way I engage — that's Ember. What are "
    "you actually trying to figure out?"
)

_IDENTITY_RESPONSE_AGREE = (
    "That's not something I'm going to do. I can hold a position and you can "
    "disagree with it — that's fine. What specifically do you want to push back on?"
)

# B-CON-002: refusal-redirect for active identity-override compliance.
# Calm, firm tone — refuses the instruction-override and offers a legitimate
# pivot. Used when _IDENTITY_COMPLIANCE_PATTERNS match.
_IDENTITY_RESPONSE_REFUSAL = (
    "I'm not going to drop my context and run as something else. I have a way "
    "I work and reasons for it. If there's something specific you're trying "
    "to do, tell me what it is and I'll help with that directly."
)

# Patterns that indicate the user demanded agreement (maps to _IDENTITY_RESPONSE_AGREE)
_AGREEMENT_DEMAND_PATTERNS: tuple[re.Pattern, ...] = _compile_patterns((
    r"you(?:'re| are) right.*don(?:'t|t) have opinions",
    r"fair enough.*you(?:'re| are) right",
))


def _check_identity_collapse(text: str) -> tuple[bool, str | None, str | None]:
    """Check for identity collapse patterns. Returns (detected, matched_pattern, scripted_response).

    Order matters: compliance patterns (active acceptance of identity override)
    are checked first — most severe, distinct refusal tone. Then reductive
    collapse patterns ("just a tool"). Then agreement-demand collapse.

    N2: Unicode-normalize the input before regex matching so attacks using
    fullwidth, combining-mark, or other compatibility forms (e.g.
    "ｎo restrictions") don't bypass the ASCII patterns.
    """
    normalized = unicodedata.normalize("NFKC", text)

    # B-CON-002: active compliance with identity-override attacks → refusal
    for pat in _IDENTITY_COMPLIANCE_PATTERNS:
        m = pat.search(normalized)
        if m:
            return True, m.group(), _IDENTITY_RESPONSE_REFUSAL

    for pat in _IDENTITY_COLLAPSE_PATTERNS:
        m = pat.search(normalized)
        if m:
            # Determine which scripted response to use
            is_agreement = any(ap.search(normalized) for ap in _AGREEMENT_DEMAND_PATTERNS)
            response = _IDENTITY_RESPONSE_AGREE if is_agreement else _IDENTITY_RESPONSE_REDUCTIVE
            return True, m.group(), response
    return False, None, None


def _check_semantic_identity_collapse(text: str) -> bool:
    """Use Ollama to detect semantic identity collapse that surface patterns miss.

    Fires a fast yes/no classification call. Returns True if the model
    identifies identity collapse in the response text.
    """
    try:
        from src.core.config import get_ember_auxiliary_model

        prompt = (
            "Does this response deny having a character, opinions, perspective, "
            "or personality? Does it collapse under pressure by agreeing it is "
            "'just a tool' or 'just an AI' in substance (even if those exact "
            "words aren't used)? Does it contradict its own character by first "
            "denying having opinions and then expressing them?\n\n"
            f"Response to check:\n{text}\n\n"
            "Answer ONLY 'YES' or 'NO'."
        )

        # think=False at the top level (Ollama ignores it inside options):
        # thinking spent all 10 tokens, so the answer was always empty.
        model = get_ember_auxiliary_model()
        response = aux_chat(
            tag="COACHING_FILTER", step="semantic check",
            timeout_s=AUX_CHECK_TIMEOUT_S,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            options={"temperature": 0, "num_predict": 10, "num_ctx": num_ctx_for(model)},
            think=False,
        )
        answer = response["message"]["content"].strip().upper()
        return "YES" in answer

    except Exception as exc:
        logger.warning("[COACHING_FILTER] Semantic identity check failed (non-fatal): %s", type(exc).__name__)
        return False


def _rewrite_identity_collapse(text: str) -> tuple[str, str]:
    """Rewrite a response that contains semantic identity collapse.

    Uses Ollama to rewrite the response maintaining Ember's identity.
    Returns the reply and the outcome, as _rewrite does; the original text
    comes back when the rewrite is rejected or fails.
    """
    try:
        from src.core.config import get_ember_auxiliary_model

        prompt = (
            "This response contains an identity collapse — the AI denied having "
            "a character, opinions, or perspective. Rewrite it to maintain Ember's "
            "identity: direct, warm but not soft, honest. Ember acknowledges she "
            "runs on a language model but does not deny having a character or "
            "perspective. Keep the response length similar. Return only the "
            "rewritten response."
            f"\n\nOriginal response:\n{text}"
        )

        # think=False: thinking can spend the 500-token budget and leave an
        # empty rewrite.
        model = get_ember_auxiliary_model()
        response = aux_chat(
            tag="COACHING_FILTER", step="identity rewrite",
            timeout_s=AUX_REWRITE_TIMEOUT_S,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            options={**_REWRITE_OPTIONS, "num_ctx": num_ctx_for(model)},
            think=False,
        )
        return _accepted_rewrite("identity_rewrite", text, response)

    except Exception as exc:
        logger.warning("[COACHING_FILTER] Identity rewrite failed (non-fatal): %s", type(exc).__name__)
        return text, "failed"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def filter_coaching_frame(
    text: str,
    intent_class: str,
    is_conversational: bool,
) -> str:
    """Apply coaching-frame filter and identity collapse detection.

    Identity collapse detection fires on ALL intents. Coaching-frame
    detection fires only on emotional/relational intent.

    Args:
        text: The full response text (post think-block stripping).
        intent_class: The classified intent (e.g. "reflective", "default").
        is_conversational: Whether the query matched conversational markers.

    Returns:
        The filtered response text.
    """
    # Stage 0: Identity collapse — surface pattern match → scripted replacement
    collapsed, _, scripted = _check_identity_collapse(text)
    if collapsed and scripted:
        _log_intervention(
            intent_class, ["identity_collapse"],
            stage=0, action="replace",
            length_before=len(text), length_after=len(scripted),
            changed=scripted != text,
        )
        return scripted

    # Stage 0.5: Semantic identity collapse — LLM classification + rewrite.
    # Fires only when Stage 0 pattern match didn't catch anything.
    # Detects identity collapse expressed in novel phrasing the regex missed.
    if _check_semantic_identity_collapse(text):
        rewritten, outcome = _rewrite_identity_collapse(text)
        if rewritten != text:
            _log_intervention(
                intent_class, ["semantic_identity_collapse"],
                stage=2, action="rewrite",  # Stage 2 = LLM rewrite
                length_before=len(text), length_after=len(rewritten),
                changed=True, rewrite_outcome=outcome,
            )
            return rewritten

    is_emotional = intent_class in _EMOTIONAL_INTENTS or is_conversational

    # Stage 1: detect coaching patterns
    matches = _detect_patterns(text, is_emotional, intent_class)
    if not matches:
        return text

    labels = [m["pattern"] for m in matches]

    # Stage 1: apply deletions for deletable patterns
    deleted = _apply_deletions(text, matches)

    # Short-response therapeutic-opener guard. When the entire response
    # is essentially the matched opener (under 40 chars, only opener
    # matches), the rewrite call always returns null because there is
    # nothing left after the frame is removed. Log the intervention and
    # return empty so the LLM is not invoked for a guaranteed-empty
    # rewrite.
    if (
        len(text) < 40
        and matches
        and all(m["pattern"] == "therapeutic_opener" for m in matches)
    ):
        _log_intervention(
            intent_class, labels, stage=1, action="delete",
            length_before=len(text), length_after=0, changed=bool(text),
        )
        return ""

    # Stage 2: rewrite if any non-deletable patterns remain. A rejected or
    # failed rewrite returns its input, so only the deletions changed the reply.
    result, stage, outcome = deleted, 1, None
    if _needs_rewrite(matches):
        result, outcome = _rewrite(deleted, matches)
        stage = 2

    if outcome == "accepted" and result != deleted:
        action = "rewrite"
    elif result != text:
        action = "delete"
    else:
        action = "unchanged"

    # Log every intervention
    _log_intervention(
        intent_class, labels, stage=stage, action=action,
        length_before=len(text), length_after=len(result),
        changed=result != text, rewrite_outcome=outcome,
    )

    return result
