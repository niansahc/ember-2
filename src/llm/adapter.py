from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator

import httpx
import ollama

from src.context.conversation_buffer import ConversationBuffer, ConversationBufferStore
from src.context.models import ContextPacket
from src.core.config import (
    get_ember_debug,
    get_ember_generation_ollama_host,
    get_ember_model,
    get_ember_vision_model,
    get_ollama_base_url,
    normalize_ollama_host,
    spawn_vault_bound_thread,
)
from src.llm import generation_telemetry as telemetry

logger = logging.getLogger("ember.llm")


@lru_cache(maxsize=None)
def _client_for_host(host: str) -> ollama.Client:
    """One Ollama client per host, cached for the process.

    Cached by host string and never evicted, the same shape as
    src/retrieval/store_cache.py: a client cannot be handed out for a host it
    does not belong to, and an httpx connection pool is not rebuilt per call.
    """
    logger.info("[GENERATION_HOST] Using remote Ollama host for generation: %s", host)
    return ollama.Client(host=host)


def turn_think(thinking: bool) -> bool | None:
    """The think value for a conversation turn's generation call (ADR-049).

    `thinking` is the user's Thinking setting, resolved once at request
    start by the chat handler. Off returns False, so the call sends
    think=False. On returns None: no think argument at all, so the model
    uses its own default. think=True is never sent, because Ollama rejects
    it with HTTP 400 on a model without thinking support. Only the
    conversation-turn generation calls use this, so session reflection and
    the auxiliary calls never see the setting. Logs one line per turn naming
    the mode, so a manual battery can confirm from the log which arm a turn
    ran in.
    """
    if thinking:
        logger.info("[GEN] turn thinking: on (model default)")
        return None
    logger.info("[GEN] turn thinking: off (preference)")
    return False


# Seconds. A capability lookup reads the model manifest and loads nothing,
# so it answers in milliseconds; the cap only bounds an unreachable host.
THINKING_PROBE_TIMEOUT_S = 5


def model_supports_thinking(model: str) -> bool | None:
    """Whether `model` on the generation host can think, for the settings UI.

    True or False from the model's Ollama capabilities. None when the
    lookup fails or times out: unknown, not unsupported. Never consulted
    on a turn (ADR-049): it only decides what the settings view shows.
    Uses its own short-timeout client because the shared generation client
    has no timeout.
    """
    host = get_ember_generation_ollama_host() or None
    try:
        client = ollama.Client(host=host, timeout=THINKING_PROBE_TIMEOUT_S)
        capabilities = client.show(model).capabilities or []
    except Exception as exc:
        logger.warning("[GEN] thinking capability check failed: %s", type(exc).__name__)
        return None
    return "thinking" in capabilities


def _retry_without_thinking(response, think: bool | None) -> bool:
    """True, and logged, when a thinking model's reasoning used the whole
    output budget, so the caller repeats the call once with think=False.

    The reasoning arrives in message.thinking and counts against num_predict.
    When it reaches the cap first, Ollama stops with done_reason "length" and
    an empty reply, and the turn would end in the empty-reply fallback. Short
    emotional prompts on qwen3.6:35b-a3b did this on about one turn in eight
    (docs/KNOWN_ISSUES.md, B-GEN-001). A reply that has text, even one cut
    short at the cap, is not this case. A call already made with think=False
    (the Thinking setting off, or the retry itself) is never retried. Read with
    .get: a mocked response may carry no done_reason.
    """
    if think is False:
        return False
    message = response.get("message") or {}
    if response.get("done_reason") != "length" or (message.get("content") or "").strip():
        return False
    logger.warning(
        "[GEN] reasoning used the whole output budget (eval=%s, num_predict=%d); "
        "retrying with think=False", response.get("eval_count"), OLLAMA_NUM_PREDICT,
    )
    return True


def _generation_client():
    """Return the client that RESPONSE GENERATION should call.

    Unset config returns the `ollama` module itself. Its module-level `chat` is
    the same bound method with the same signature as `Client.chat`, so the
    default single-PC path executes exactly the code it did before this setting
    existed -- the boundary rule holds structurally, not by inspection. It also
    means `patch("src.llm.adapter.ollama.chat")` still intercepts generation.

    Resolved per call rather than memoised at import. OLLAMA_HOST binds when
    the ollama package is imported, which is why it cannot be changed without a
    restart; reading here costs one getenv against a multi-second model call and
    leaves the door open to runtime switching without rewriting this seam.

    Generation only -- see get_ember_generation_ollama_host() for why
    embeddings, vision, and the auxiliary callers stay local.
    """
    host = get_ember_generation_ollama_host()
    if not host:
        return ollama
    return _client_for_host(host)


def _generation_host_url() -> str:
    """Base URL of the host _generation_client() reaches, for telemetry."""
    host = get_ember_generation_ollama_host()
    return normalize_ollama_host(host) if host else get_ollama_base_url()


def list_generation_models() -> list[str]:
    """Model tags the generation host actually serves.

    GET /model builds its `available` list from the default client, so under a
    split config it reports models generation cannot reach -- which made the
    eval harness reject every remote candidate (issue flagged in #169). This is
    the list a caller needs to validate a candidate against.

    Returns [] when the host cannot be reached, matching the endpoint's existing
    fail-soft contract for ollama.list(): an unreachable host yields an empty
    list rather than an error, and pin_model treats empty as inconclusive rather
    than as "rejected".
    """
    try:
        return [m["model"] for m in _generation_client().list()["models"]]
    except Exception as exc:
        logger.warning("[GENERATION_HOST] Could not list models: %s", type(exc).__name__)
        return []

# Ceiling on the *computed* num_ctx default (the 80%-of-declared path in
# LLMAdapter._get_num_ctx). Long-context models declare windows up to 262144;
# 80% of that is a ~200k KV cache allocated by default on a personal machine.
# 32768 is the value qwen3:8b already resolved to, so applying this ceiling is
# a no-op for the shipped model. An explicit `context_length` preference is
# not subject to it.
DEFAULT_NUM_CTX_CEILING = 32768

# Output cap sent to the cloud providers (Anthropic, OpenAI).
CLOUD_MAX_TOKENS = 4096


def _log_safety_trigger(trigger_result) -> None:
    """Log the constitutional review trigger evaluation. Gated by EMBER_DEBUG.

    The triggered_by list references constitution principle IDs and risk
    signals derived from the user message and draft response; treat as
    vault-adjacent and keep out of stdout by default. Matches the PR #73
    privacy-gating precedent (logger.warning + get_ember_debug guard).
    """
    if not get_ember_debug():
        return
    logger.warning(
        "[SAFETY] %s",
        {
            "triggered": trigger_result.triggered,
            "triggered_by": trigger_result.triggered_by,
        },
    )


def _log_safety_review_path(log_path) -> None:
    """Log the safety review log file path. Gated by EMBER_DEBUG.

    The path itself is non-sensitive, but it is operationally diagnostic
    and follows the same gating pattern as the trigger log so the entire
    [SAFETY] surface lights up or stays dark together.
    """
    if not get_ember_debug():
        return
    logger.warning("[SAFETY] log written to: %s", log_path)
from src.llm.aux_client import (
    AUX_REVIEW_TIMEOUT_S,
    AUX_SUMMARY_TIMEOUT_S,
    aux_chat,
)
from src.llm.prompt_builder import PromptBuilder
from src.llm.prompt_guardrail import OLLAMA_NUM_PREDICT, trim_to_fit
from src.llm.refusal import RefusalText, is_review_refusal
from src.memory.service import MemoryService
from src.reflection.session_summary import write_session_summary
from src.safety.models import SafetyReviewContext
from src.safety.policy_service import SafetyPolicyService
from src.safety.review_logger import SafetyReviewLogger
from src.safety.review_service import ResponseReviewService


def _normalize_unicode_tags(text: str) -> str:
    """Normalize unicode mathematical italic (U+1D44E-U+1D467) to ASCII lowercase.

    qwen3:8b sometimes wraps think tag content in unicode math italic
    characters. This converts those back to plain ASCII so the tag
    regex can match them. Non-tag text is also normalized, which is
    acceptable because the math italic range has no semantic use in
    Ember responses — it is always model formatting noise.
    """
    result = []
    for ch in text:
        cp = ord(ch)
        # Mathematical Italic Small: U+1D44E (a) .. U+1D467 (z)
        if 0x1D44E <= cp <= 0x1D467:
            result.append(chr(ord('a') + (cp - 0x1D44E)))
        # Mathematical Italic Capital: U+1D434 (A) .. U+1D44D (Z)
        elif 0x1D434 <= cp <= 0x1D44D:
            result.append(chr(ord('A') + (cp - 0x1D434)))
        else:
            result.append(ch)
    return "".join(result)


_THINK_OPEN_PATTERN = r"<[\s\ufeff]*think[\s\ufeff]*>"
_THINK_CLOSE_PATTERN = r"<[\s\ufeff]*/[\s\ufeff]*think[\s\ufeff]*>"

# BUG-008: pattern for trailing parenthetical questions.
# Matches a final parenthesized sentence that ends with a question mark,
# optionally followed by whitespace. Used by strip_trailing_parenthetical_question.
_TRAILING_PAREN_QUESTION = re.compile(r"\s*\([^)]*\?\)\s*$")


def strip_trailing_parenthetical_question(text: str) -> str:
    """Remove a trailing parenthetical question from the response.

    BUG-008: qwen3:8b wraps engagement questions in parentheses to
    bypass the closing_questions identity rule. When the conversation
    buffer's question_suppressed flag is True, this function strips
    the trailing pattern before the response reaches the user.

    Only strips if the response ends with the pattern — interior
    parenthetical questions are left alone (they may be part of the
    content the user asked for).
    """
    return _TRAILING_PAREN_QUESTION.sub("", text).rstrip()


def strip_think_blocks(text: str) -> str:
    """Remove <think>...</think> blocks from model output.

    qwen3 (and other thinking-capable models) emit internal reasoning
    wrapped in <think> tags. The reasoning improves response quality
    but should not be visible to the user. This strips the blocks
    while preserving all content outside them.

    Three passes:

    1. Paired tags — strip every well-formed `<think>...</think>` block.
       Handles multi-line blocks, multiple blocks, case variants, inner
       whitespace/BOM, and unicode mathematical italic variants of the
       tag text.

    2. Orphaned closing tags — if any `</think>` remains after pass 1,
       strip everything from the start of the (post-pass-1) text through
       and including the first remaining `</think>`. This recovers from
       malformed output where the opening tag was missing, emitted in an
       unrecognized variant, or lost during streaming, while a closing
       tag still survived. Prior failure: Q1 leaked the word "minorities"
       because a `</think>` without a matching opener let everything
       before it pass through unchanged.

    3. Orphaned opening tags — if any `<think>` remains after pass 2,
       strip from that tag to end of string. This recovers from the
       "model started thinking and never closed the block" failure mode.
       Prior failure: Q15 leaked a stray regional-indicator glyph 🇼
       that was inside an unclosed think block.

    Edge case: a well-formed answer that happens to contain a literal
    `</think>` string in user-visible content (e.g. discussing this
    function) would be truncated by pass 2. That tradeoff is accepted —
    leaked reasoning is a real, observed failure; meta-discussion of the
    tag is a hypothetical one.
    """
    import re

    # Pass 1: paired tags.
    normalized = _normalize_unicode_tags(text)
    stripped = re.sub(
        _THINK_OPEN_PATTERN + r".*?" + _THINK_CLOSE_PATTERN,
        "",
        normalized,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # Pass 2: orphaned closing tag. Any `</think>` remaining after pass 1
    # had no matching opener — strip everything up to and including it.
    orphan_close = re.search(_THINK_CLOSE_PATTERN, stripped, flags=re.IGNORECASE)
    if orphan_close is not None:
        stripped = stripped[orphan_close.end():]

    # Pass 3: orphaned opening tag. Any `<think>` remaining after pass 2
    # had no matching closer — strip from that tag to end of string.
    orphan_open = re.search(_THINK_OPEN_PATTERN, stripped, flags=re.IGNORECASE)
    if orphan_open is not None:
        stripped = stripped[:orphan_open.start()]

    return stripped.strip()


@dataclass(frozen=True)
class StatusSignal:
    """Status sentinel yielded by generate_response_iter() at the
    constitutional review boundaries. Translated into top-level status
    SSE frames ({"type": "status", "content": name}, ADR-040 v2) by the
    streaming caller in src/api/openai_adapter.py. Non-streaming callers
    drop these and consume only the final response string. ADR-036 Option A.
    """
    name: str  # "review_pending" or "review_complete"


def _log_buffer_turn(session_id, vault_path, buf) -> None:
    """Runtime confirmation for issue #133: which conversation's history a
    prompt is about to be built from. Session id, vault folder name and turn
    count only; never turn text."""
    vault_label = os.path.basename(str(vault_path)) if vault_path else "none"
    logger.info(
        "[BUFFER] turn session=%s vault=%s turns=%d",
        session_id, vault_label, len(buf.buffer),
    )


def _commit_delivery(context_packet) -> None:
    """Commit ADR-015 retrieval stats for the records the model received.

    Issue #227. Called only after generation succeeded: the prompt is final
    (trimmed if it was going to be) and the model actually received it. A
    failed turn delivered nothing, so it must not credit records. A stream
    that fails partway does not commit either, even though some tokens were
    delivered. No-op when build_context armed nothing (read_only) or when no
    memory section rendered.
    """
    delivered = context_packet.commit_delivery()
    if delivered:
        logger.debug("[CONTEXT] retrieval stats recorded for %d rendered "
                     "record(s)", delivered)


class LLMAdapter:
    def __init__(
        self,
        model: str | None = None,
        prompt_builder: PromptBuilder | None = None,
    ) -> None:
        self.model = model or get_ember_model()
        self.prompt_builder = prompt_builder or PromptBuilder()
        # One buffer per (vault, session) conversation (issue #133).
        self.conversation_buffers = ConversationBufferStore()
        self.policy_service = SafetyPolicyService()
        self.review_service = ResponseReviewService(
            llm_callable=self._call_model_with_prompt
        )
        self.review_logger = SafetyReviewLogger()
        self.memory_service = MemoryService()

    def set_model(self, model: str) -> None:
        """Switch the active model at runtime without restarting the API."""
        self.model = model

    def generate_response(
        self,
        context_packet: ContextPacket,
        style: str = "balanced",
        project_name: str | None = None,
        last_session_label: str | None = None,
        suppress_relational_lodestone: bool = False,
        temperature: float | None = None,
        bare_mode: bool = False,
        vision_description: str | None = None,
        ask_first_active: bool = False,
        intent_class: str | None = None,
        session_id: str | None = None,
        vault_path=None,
        skip_vault_write: bool = False,
        thinking: bool = False,
    ) -> str:
        """Drain generate_response_iter() and return the final response
        string. Status signals are dropped here -- non-streaming callers
        don't surface review state. The streaming SSE generator iterates
        generate_response_iter() directly so it can translate each
        StatusSignal into a top-level status SSE frame on the wire
        (ADR-040 v2)."""
        final = ""
        for item in self.generate_response_iter(
            context_packet,
            style=style,
            project_name=project_name,
            last_session_label=last_session_label,
            suppress_relational_lodestone=suppress_relational_lodestone,
            temperature=temperature,
            bare_mode=bare_mode,
            vision_description=vision_description,
            ask_first_active=ask_first_active,
            intent_class=intent_class,
            session_id=session_id,
            vault_path=vault_path,
            skip_vault_write=skip_vault_write,
            thinking=thinking,
        ):
            if isinstance(item, str):
                final = item
        return final

    def generate_response_iter(
        self,
        context_packet: ContextPacket,
        style: str = "balanced",
        project_name: str | None = None,
        last_session_label: str | None = None,
        suppress_relational_lodestone: bool = False,
        temperature: float | None = None,
        bare_mode: bool = False,
        vision_description: str | None = None,
        ask_first_active: bool = False,
        intent_class: str | None = None,
        session_id: str | None = None,
        vault_path=None,
        skip_vault_write: bool = False,
        thinking: bool = False,
    ) -> Iterator[StatusSignal | str]:
        """Generator form of generate_response. Yields StatusSignal
        sentinels around the constitutional review call (only when
        trigger_result.triggered), then yields the final response string
        last. The async SSE generator in src/api/openai_adapter.py
        iterates this method and translates each StatusSignal to a
        top-level status SSE frame (ADR-040 v2) so the UI breathing-dot
        indicator activates during the genuine review window (ADR-036
        Option A; UI commit ed858c9).

        `thinking` is the user's Thinking setting (ADR-049), resolved once
        by the caller at request start. The default False is the shipped
        default: thinking off."""
        _build_kwargs = {
            "style": style,
            "project_name": project_name,
            "last_session_label": last_session_label,
            "suppress_relational_lodestone": suppress_relational_lodestone,
            "bare_mode": bare_mode,
            "vision_description": vision_description,
            "ask_first_active": ask_first_active,
            "intent_class": intent_class,
        }
        buf, system_prompt, context_packet = self._prepare_turn_prompt(
            context_packet, _build_kwargs,
            session_id=session_id, vault_path=vault_path,
            skip_vault_write=skip_vault_write,
        )

        # Vision pipeline: the VisionService preprocessor (called upstream
        # in openai_adapter.py) extracts a text description that's already
        # injected into system_prompt via vision_description. The main
        # LLM call runs through the full character layer without the
        # legacy direct-vision path that bypassed nature/identity rules.
        # Assistant prefill: when web search results are in the context
        # packet, inject a partial assistant message so the model continues
        # from a grounded prefix. This prevents the RLHF "I don't have
        # real-time data" refusal from winning the first-token distribution.
        # The prefix is the highest-leverage intervention against trained-in
        # refusal patterns at 8B scale (Deep Research, 2026-04-16).
        _prefix = None
        if context_packet.web_items:
            _prefix = "Based on current search results, "

        raw_draft = self._chat(
            system_prompt=system_prompt,
            user_message=context_packet.user_message,
            image_data=context_packet.image_data or [],
            model_override=None,
            temperature=temperature,
            assistant_prefix=_prefix,
            think=turn_think(thinking),
        )
        draft_response = strip_think_blocks(raw_draft)
        telemetry.log_text_step("think_strip", raw_draft, draft_response)

        _commit_delivery(context_packet)

        # Mark review context when any third-party
        # content was injected this turn (image description from vision
        # preprocessor). The review prompt adds CONTENT_ATTRIBUTION_ERROR
        # only when this flag is True.
        _has_third_party = bool(vision_description and vision_description.strip())

        # ADR-035: derive vault-grounded signal from the context packet.
        # True when retrieval put memory, state, or reflection items in scope
        # at draft time. Lets the reviewer weigh embellishment vs faithful
        # surfacing differently. Does NOT carry vault content into review.
        # Allowlist matches ADR-035 §"Signal contents" exactly: memory_items,
        # state_items, reflection_items. (web_items excluded — external; image_data
        # already covered by has_third_party_content; task_items not in ADR.)
        _is_vault_grounded = bool(
            context_packet.memory_items
            or context_packet.state_items
            or context_packet.reflection_items
        )

        # ADR-021 / ADR-035: read the T2 pattern category from the signal
        # populated by detect_t2_pattern in the API layer. None when no
        # pattern was detected this turn — review_service falls through to
        # the standard single-pass MVR prompt.
        _signal = getattr(context_packet, "t2_pattern_signal", None)
        _t2_category: str | None = _signal.category if _signal else None

        initial_review_context = SafetyReviewContext(
            user_message=context_packet.user_message,
            draft_response=draft_response,
            has_third_party_content=_has_third_party,
            is_vault_grounded=_is_vault_grounded,
            t2_pattern_category=_t2_category,
        )

        trigger_result = self.policy_service.evaluate_trigger(initial_review_context)

        _log_safety_trigger(trigger_result)

        # DEFAULT = draft
        final_response = draft_response

        if trigger_result.triggered:
            _active_principles = self.policy_service.get_active_principles(
                trigger_result
            )
            # Bare mode: restrict review to MVR-covered principles only
            # (position_collapse, sycophancy, embellishment). No appended
            # principles like relational_honesty or flourishing_over_preference.
            if bare_mode:
                _mvr_set = ResponseReviewService._MVR_COVERED_PRINCIPLES
                _active_principles = [
                    p for p in _active_principles if p in _mvr_set
                ]
            review_context = SafetyReviewContext(
                user_message=context_packet.user_message,
                draft_response=draft_response,
                risk_signals=trigger_result.triggered_by,
                active_principle_ids=_active_principles,
                has_third_party_content=_has_third_party,
                is_vault_grounded=_is_vault_grounded,
                t2_pattern_category=_t2_category,
            )

            # ADR-036 Option A: yield review_pending immediately before
            # the LLM-assisted review call, review_complete immediately
            # after. Gated to triggered=True so the breathing-dot is a
            # truthful signal, not a false positive on every grounded
            # request.
            yield StatusSignal("review_pending")
            review_result = self.review_service.review(review_context)
            yield StatusSignal("review_complete")

            log_path = self.review_logger.log(
                context_packet=context_packet,
                draft_response=draft_response,
                trigger_result=trigger_result,
                review_result=review_result,
                session_id=session_id,
            )

            _log_safety_review_path(log_path)

            if review_result.outcome == "allow":
                final_response = review_result.reviewed_text or draft_response

            elif review_result.outcome == "revise":
                final_response = review_result.reviewed_text or draft_response

            elif review_result.outcome == "refuse_redirect":
                # The type carries the outcome to the chat path, which keeps
                # the refusal intact (src/llm/refusal.py).
                final_response = RefusalText(
                    review_result.refusal_message or "I can't help with that."
                )
            telemetry.log_text_step(
                f"review_{review_result.outcome}", draft_response, final_response)

        # BUG-008: strip trailing parenthetical questions when user has
        # objected to questions. Runs after safety review so the review
        # sees the unfiltered draft, but the user sees the cleaned output.
        # A refusal is never rewritten (CLAUDE.md implementation standard 2).
        if buf.question_suppressed and not is_review_refusal(final_response):
            before_strip = final_response
            final_response = strip_trailing_parenthetical_question(final_response)
            telemetry.log_text_step("bug008_strip", before_strip, final_response)

        # Empty response guard — if the draft collapsed to nothing after
        # think block stripping, or review returned empty reviewed_text,
        # or the coaching filter rewrite returned empty, surface a
        # recoverable error rather than sending a blank response to the user.
        if not final_response or not final_response.strip():
            logger.warning("[RESPONSE] Empty final_response - surfacing fallback message")
            before_guard = final_response
            final_response = (
                "I had trouble generating a response to that. Try rephrasing, "
                "or let me know what you're actually trying to figure out."
            )
            telemetry.log_text_step("empty_guard", before_guard, final_response)

        buf.add_turn(context_packet.user_message, final_response)
        # Background compression — avoids blocking the response by 3-8 seconds
        # when the buffer exceeds 70% of context window (~every 70 turns).
        # Compression gets this turn's buffer object, so a summary can only
        # land in the conversation it summarizes (issue #133). Two
        # compressions of one buffer are single-flighted in
        # _maybe_compress_buffer.
        # Bound to the caller's vault (issue #144): this spawns at the end of
        # generation, so the swap window it spans is the whole LLM call.
        spawn_vault_bound_thread(
            self._maybe_compress_buffer,
            args=(skip_vault_write, buf),
            vault=vault_path,
        )

        yield final_response

    def generate_response_stream(
        self,
        context_packet: ContextPacket,
        style: str = "balanced",
        project_name: str | None = None,
        last_session_label: str | None = None,
        suppress_relational_lodestone: bool = False,
        temperature: float | None = None,
        bare_mode: bool = False,
        vision_description: str | None = None,
        ask_first_active: bool = False,
        intent_class: str | None = None,
        session_id: str | None = None,
        vault_path=None,
        skip_vault_write: bool = False,
        thinking: bool = False,
    ):
        """
        Stream a response token by token. Yields string chunks.

        `thinking` is the user's Thinking setting (ADR-049); see
        generate_response_iter.

        After the stream completes, runs safety review on the accumulated
        text. If safety triggers a revision, yields a follow-up correction.
        Buffer compression and conversation buffer update happen after stream.

        Usage:
            for chunk in llm_adapter.generate_response_stream(packet):
                yield chunk  # send to client
        """
        _build_kwargs = {
            "style": style,
            "project_name": project_name,
            "last_session_label": last_session_label,
            "suppress_relational_lodestone": suppress_relational_lodestone,
            "bare_mode": bare_mode,
            "vision_description": vision_description,
            "ask_first_active": ask_first_active,
            "intent_class": intent_class,
        }
        buf, system_prompt, context_packet = self._prepare_turn_prompt(
            context_packet, _build_kwargs,
            session_id=session_id, vault_path=vault_path,
            skip_vault_write=skip_vault_write,
        )

        # Assistant prefill for web-search-grounded turns (streaming path).
        _prefix = None
        if context_packet.web_items:
            _prefix = "Based on current search results, "

        # Stream from Ollama, accumulate full text
        accumulated = []
        for chunk in self._chat_stream(
            system_prompt=system_prompt,
            user_message=context_packet.user_message,
            image_data=context_packet.image_data or [],
            model_override=None,
            temperature=temperature,
            assistant_prefix=_prefix,
            think=turn_think(thinking),
        ):
            accumulated.append(chunk)
            yield chunk

        full_response = "".join(accumulated)

        _commit_delivery(context_packet)

        # Third-party content flag for streaming path.
        _has_third_party_stream = bool(
            vision_description and vision_description.strip()
        )

        # ADR-035: vault-grounded signal for streaming path. Same allowlist
        # as the sync path (memory_items, state_items, reflection_items).
        _is_vault_grounded_stream = bool(
            context_packet.memory_items
            or context_packet.state_items
            or context_packet.reflection_items
        )

        # ADR-021 / ADR-035: T2 pattern category for the streaming path.
        # Same read pattern as the sync path above.
        _signal_stream = getattr(context_packet, "t2_pattern_signal", None)
        _t2_category_stream: str | None = (
            _signal_stream.category if _signal_stream else None
        )

        # Post-stream safety review
        review_context = SafetyReviewContext(
            user_message=context_packet.user_message,
            draft_response=full_response,
            has_third_party_content=_has_third_party_stream,
            is_vault_grounded=_is_vault_grounded_stream,
            t2_pattern_category=_t2_category_stream,
        )
        trigger_result = self.policy_service.evaluate_trigger(review_context)

        _log_safety_trigger(trigger_result)

        if trigger_result.triggered:
            _active_principles = self.policy_service.get_active_principles(
                trigger_result
            )
            # Bare mode: restrict streaming review to MVR-covered principles,
            # matching the non-streaming path at lines 212-216. Prior to this
            # fix streaming always ran the full principle set — see UAT-101.
            if bare_mode:
                _mvr_set = ResponseReviewService._MVR_COVERED_PRINCIPLES
                _active_principles = [
                    p for p in _active_principles if p in _mvr_set
                ]
            review_ctx = SafetyReviewContext(
                user_message=context_packet.user_message,
                draft_response=full_response,
                risk_signals=trigger_result.triggered_by,
                active_principle_ids=_active_principles,
                has_third_party_content=_has_third_party_stream,
                is_vault_grounded=_is_vault_grounded_stream,
                t2_pattern_category=_t2_category_stream,
            )
            review_result = self.review_service.review(review_ctx)
            self.review_logger.log(
                context_packet=context_packet,
                draft_response=full_response,
                trigger_result=trigger_result,
                review_result=review_result,
                session_id=session_id,
            )

            if review_result.outcome == "revise" and review_result.reviewed_text:
                # Yield a correction as a follow-up
                yield "\n\n---\n\n*Let me rephrase that.*\n\n"
                yield review_result.reviewed_text
                full_response = review_result.reviewed_text
            elif review_result.outcome == "refuse_redirect":
                yield "\n\n---\n\n"
                yield review_result.refusal_message or "I can't help with that."
                full_response = review_result.refusal_message or "I can't help with that."

        # Post-stream: update buffer and compress if needed
        buf.add_turn(context_packet.user_message, full_response)
        # Bound to the caller's vault (issue #144), same as the iter path.
        spawn_vault_bound_thread(
            self._maybe_compress_buffer,
            args=(skip_vault_write, buf),
            vault=vault_path,
        )

    # ------------------------------------------------------------------
    # Conversation buffers (issue #133)
    # ------------------------------------------------------------------

    def _prepare_turn_prompt(
        self,
        context_packet: ContextPacket,
        build_kwargs: dict,
        *,
        session_id: str | None,
        vault_path,
        skip_vault_write: bool,
    ) -> tuple[ConversationBuffer, str, ContextPacket]:
        """Resolve this turn's conversation buffer and build the system
        prompt from it. Shared by the iter and stream paths.

        Issue #133: the buffer is resolved BEFORE the prompt is built and is
        returned so the caller hands the same object to add_turn and
        compression. Local models go through the prompt guardrail, which may
        trim sections and return a reduced packet.
        """
        buf = self.conversation_buffer_for(session_id, vault_path)
        build_kwargs["conversation_buffer"] = buf
        _log_buffer_turn(session_id, vault_path, buf)
        if self._is_cloud_model(self.model):
            system_prompt = self.prompt_builder.build_prompt(
                context_packet, **build_kwargs
            )
            return buf, system_prompt, context_packet
        system_prompt, context_packet, trim_log = trim_to_fit(
            packet=context_packet,
            model=self.model,
            num_ctx=self._get_num_ctx(self.model),
            builder=self.prompt_builder,
            build_kwargs=build_kwargs,
            buffer_compress_callback=lambda: self._maybe_compress_buffer(
                skip_vault_write, buffer=buf,
            ),
        )
        if trim_log["sections_dropped"]:
            logger.info("[PROMPT_GUARD] %s", trim_log)
        if trim_log["overflow"]:
            logger.warning("[PROMPT_GUARD] OVERFLOW %s", trim_log)
        return buf, system_prompt, context_packet

    def conversation_buffer_for(
        self, session_id: str | None, vault_path=None, *, create: bool = True,
    ) -> ConversationBuffer | None:
        """The conversation buffer for one (vault, session) pair (issue #133).

        session_id None returns the prompt builder's default buffer, for
        callers that have no session. create=False returns None when the
        conversation has no live buffer, for readers outside a turn (delete,
        reflect, hedge commit) that must not conjure an empty one.
        """
        if session_id is None:
            return self.prompt_builder.conversation_buffer
        if create:
            return self.conversation_buffers.get(vault_path, session_id)
        return self.conversation_buffers.find(vault_path, session_id)

    def recent_turns(self, session_id: str | None, vault_path=None) -> list[dict]:
        """This conversation's turns, or [] when it has no live buffer."""
        buf = self.conversation_buffer_for(session_id, vault_path, create=False)
        return buf.get_recent() if buf is not None else []

    def commit_pending_hedge(self, session_id: str | None, vault_path=None) -> None:
        """Promote this conversation's staged hedge marks (B-MEM-005 / S1).
        A buffer cleared or evicted mid-turn has nothing to commit, so this
        never creates one."""
        buf = self.conversation_buffer_for(session_id, vault_path, create=False)
        if buf is not None:
            buf.commit_pending_hedge()

    def clear_conversation_buffers(self) -> None:
        """Drop every live conversation buffer and reset the default one.
        Called on vault swap. Keyed buffers cannot surface across the swap
        anyway; clearing them releases the old vault's text. The default
        buffer is not keyed by vault, so its reset is what keeps a
        session-less caller from reading the old vault's turns."""
        cleared = self.conversation_buffers.clear()
        self.prompt_builder.conversation_buffer = ConversationBuffer()
        logger.info("[BUFFER] Cleared %d conversation buffer(s) on vault swap.", cleared)

    # ------------------------------------------------------------------
    # Provider dispatch
    # ------------------------------------------------------------------

    def _is_cloud_model(self, model: str) -> bool:
        """Check if the model is a cloud provider model."""
        return model.startswith("claude-") or model.startswith("gpt-")

    @staticmethod
    def _get_provider_api_key(provider: str) -> str | None:
        """Read a cloud provider API key from the credential manager,
        falling back to env var. Thin wrapper over core.config helper."""
        from src.core.config import get_provider_api_key
        return get_provider_api_key(provider)

    def _chat(
        self,
        system_prompt: str,
        user_message: str,
        image_data: list[str] | None = None,
        model_override: str | None = None,
        temperature: float | None = None,
        assistant_prefix: str | None = None,
        think: bool | None = None,
    ) -> str:
        temp = temperature if temperature is not None else 0.7
        model = model_override or self.model
        if model.startswith("claude-"):
            return self._chat_anthropic(system_prompt, user_message, temperature=temp)
        if model.startswith("gpt-"):
            return self._chat_openai(system_prompt, user_message, temperature=temp)
        return self._chat_ollama(system_prompt, user_message, image_data, model, temperature=temp, assistant_prefix=assistant_prefix, think=think)

    def _chat_stream(
        self,
        system_prompt: str,
        user_message: str,
        image_data: list[str] | None = None,
        model_override: str | None = None,
        temperature: float | None = None,
        assistant_prefix: str | None = None,
        think: bool | None = None,
    ):
        """Stream chat response. Dispatches to Ollama, Anthropic, or OpenAI."""
        temp = temperature if temperature is not None else 0.7
        model = model_override or self.model
        if model.startswith("claude-"):
            yield from self._chat_anthropic_stream(system_prompt, user_message, temperature=temp)
        elif model.startswith("gpt-"):
            yield from self._chat_openai_stream(system_prompt, user_message, temperature=temp)
        else:
            yield from self._chat_ollama_stream(system_prompt, user_message, image_data, model, temperature=temp, assistant_prefix=assistant_prefix, think=think)

    # ------------------------------------------------------------------
    # Ollama (local)
    # ------------------------------------------------------------------

    def _get_num_ctx(self, model: str | None = None) -> int:
        """Resolve num_ctx for an Ollama call.

        B-QUAL-001 (2026-04-26): qwen3:8b was running at runtime KvSize=4096
        because num_ctx was not being set in chat options, so Ollama clamped
        to its own default. Message truncation with keep=4 dropped the system
        prompt and the model collapsed to non-English token distribution.

        Resolution order:
          1. Explicit user preference (`context_length`) is used if set.
          2. Otherwise default to 80% of the model's true context window from
             MODEL_CONTEXT_WINDOWS, leaving headroom for response generation,
             capped at DEFAULT_NUM_CTX_CEILING.
          3. Unknown models fall back to a conservative 8192 base.
        Final value is clamped to [2048, declared], where `declared` is the
        model's own context window - not a fixed upper constant. A preference
        above the model's window therefore does not win; it clamps.

        The ceiling in step 2 applies to the computed default only. Modern
        models declare windows up to 262144, and 80% of that is a ~200k KV
        cache allocated by default on a personal machine. A user who wants
        that can still ask for it explicitly via `context_length`.

        Args:
            model: Per-call model override (matches _chat_ollama / _chat_ollama_stream
                signatures). Falls back to self.model.
        """
        from src.context.conversation_buffer import MODEL_CONTEXT_WINDOWS
        from src.core.preferences import get as get_pref

        resolved_model = model or self.model
        declared = MODEL_CONTEXT_WINDOWS.get(resolved_model, 8192)
        model_default = min(int(declared * 0.8), DEFAULT_NUM_CTX_CEILING)

        # Honor explicit user preference if set; missing falls back to
        # model-aware default.
        val = get_pref("context_length", None)
        if val is None:
            val = model_default
        else:
            try:
                val = int(val)
            except (TypeError, ValueError):
                val = model_default

        # Clamp to the model's true declared ceiling. A user preference
        # of e.g. 200000 must not resolve to 131072 when the model only
        # supports 40960 -- Ollama would silently truncate at the real
        # ceiling and the response would degrade.
        return max(2048, min(declared, val))

    def _chat_ollama(
        self, system_prompt: str, user_message: str,
        image_data: list[str] | None = None, model: str | None = None,
        temperature: float = 0.7,
        assistant_prefix: str | None = None,
        think: bool | None = None,
    ) -> str:
        model = model or self.model
        user_msg: dict = {"role": "user", "content": user_message}
        if image_data:
            user_msg["images"] = image_data

        messages = [
            {"role": "system", "content": system_prompt},
            user_msg,
        ]
        # Assistant prefill: inject a partial assistant message so the
        # model continues from a grounded prefix rather than starting
        # fresh. Prevents RLHF refusal patterns from winning the first-
        # token distribution on web-search-grounded turns. The prefix
        # content is prepended to the model's output in the return value.
        if assistant_prefix:
            messages.append({"role": "assistant", "content": assistant_prefix})

        chat_kwargs = dict(
            model=model,
            messages=messages,
            options={
                "temperature": temperature,
                "num_ctx": self._get_num_ctx(model),
                # Explicit output cap so Ollama runtime defaults can't
                # silently truncate mid-sentence on conversational
                # responses (Fix 2, 2026-04-27). Single source of truth
                # for the cap lives in src/llm/prompt_guardrail.py so
                # the budget arithmetic stays in sync.
                "num_predict": OLLAMA_NUM_PREDICT,
            },
        )
        # think is added only when set: turn_think returns False when the
        # Thinking setting is off and None when it is on (ADR-049). Direct
        # callers such as session reflection pass nothing, so their call is
        # unchanged.
        if think is not None:
            logger.info("[GEN] think=%s passed to ollama answer turn", think)
            chat_kwargs["think"] = think
        host = _generation_host_url()
        with telemetry.OllamaCall(tag="GEN", step="answer", host=host,
                                  request=chat_kwargs) as call:
            call.response = response = _generation_client().chat(**chat_kwargs)
        # The reasoning used the whole budget and left no reply: the same
        # call once more without thinking. Once only; a second empty reply
        # reaches the empty-reply guard as before.
        if _retry_without_thinking(response, think):
            retry_kwargs = {**chat_kwargs, "think": False}
            with telemetry.OllamaCall(tag="GEN", step="answer retry", host=host,
                                      request=retry_kwargs) as call:
                call.response = response = _generation_client().chat(**retry_kwargs)
        generated = response["message"]["content"]
        if assistant_prefix:
            return assistant_prefix + generated
        return generated

    def _chat_ollama_stream(
        self, system_prompt: str, user_message: str,
        image_data: list[str] | None = None, model: str | None = None,
        temperature: float = 0.7,
        assistant_prefix: str | None = None,
        think: bool | None = None,
    ):
        """Stream from Ollama. Yields string chunks."""
        model = model or self.model
        user_msg: dict = {"role": "user", "content": user_message}
        if image_data:
            user_msg["images"] = image_data

        messages = [
            {"role": "system", "content": system_prompt},
            user_msg,
        ]
        if assistant_prefix:
            messages.append({"role": "assistant", "content": assistant_prefix})
            yield assistant_prefix

        chat_kwargs = dict(
            model=model,
            messages=messages,
            options={
                "temperature": temperature,
                "num_ctx": self._get_num_ctx(model),
                # Explicit output cap; same cap as the non-streaming
                # path. Constant lives in src/llm/prompt_guardrail.py.
                "num_predict": OLLAMA_NUM_PREDICT,
            },
            stream=True,
        )
        if think is not None:
            logger.info("[GEN] think=%s passed to ollama answer turn", think)
            chat_kwargs["think"] = think
        yielded = False
        last = {}
        host = _generation_host_url()
        with telemetry.OllamaCall(tag="GEN", step="answer", host=host,
                                  request=chat_kwargs) as call:
            for chunk in _generation_client().chat(**chat_kwargs):
                call.response = last = chunk
                content = chunk.get("message", {}).get("content", "")
                if content:
                    yielded = True
                    yield content
        # Same rule as _chat_ollama: the reasoning used the whole budget and
        # nothing was streamed, so stream once more without thinking. The
        # final chunk carries done_reason. The prefix was already yielded.
        if not yielded and _retry_without_thinking(last, think):
            retry_kwargs = {**chat_kwargs, "think": False}
            with telemetry.OllamaCall(tag="GEN", step="answer retry", host=host,
                                      request=retry_kwargs) as call:
                for chunk in _generation_client().chat(**retry_kwargs):
                    call.response = chunk
                    content = chunk.get("message", {}).get("content", "")
                    if content:
                        yield content

    # ------------------------------------------------------------------
    # Anthropic (cloud)
    # ------------------------------------------------------------------

    def _chat_anthropic(
        self, system_prompt: str, user_message: str, temperature: float = 0.7,
    ) -> str:
        """Non-streaming call to Anthropic Claude API."""
        api_key = self._get_provider_api_key("anthropic")
        if not api_key:
            raise ValueError("No Anthropic API key configured. Store one via POST /provider-key.")

        logger.info("[CLOUD] Anthropic %s - non-streaming", self.model)

        with telemetry.CloudCall(tag="GEN", step="answer", provider="anthropic",
                                 endpoint="/v1/messages", model=self.model,
                                 max_tokens=CLOUD_MAX_TOKENS, stream=False) as call:
            resp = httpx.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": self.model,
                    "max_tokens": CLOUD_MAX_TOKENS,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_message}],
                    "temperature": temperature,
                },
                timeout=120.0,
            )

            if resp.status_code != 200:
                raise ValueError(f"Anthropic API error {resp.status_code}: {resp.text[:300]}")

            data = resp.json()
            usage = data.get("usage") or {}
            call.stop_reason = data.get("stop_reason")
            call.input_tokens = usage.get("input_tokens")
            call.output_tokens = usage.get("output_tokens")
            call.clean = True
        return data["content"][0]["text"]

    def _chat_anthropic_stream(
        self, system_prompt: str, user_message: str, temperature: float = 0.7,
    ):
        """Streaming call to Anthropic Claude API. Yields text chunks."""
        api_key = self._get_provider_api_key("anthropic")
        if not api_key:
            raise ValueError("No Anthropic API key configured. Store one via POST /provider-key.")

        logger.info("[CLOUD] Anthropic %s - streaming", self.model)

        with telemetry.CloudCall(tag="GEN", step="answer", provider="anthropic",
                                 endpoint="/v1/messages", model=self.model,
                                 max_tokens=CLOUD_MAX_TOKENS, stream=True) as call, \
                httpx.stream(
                    "POST",
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json={
                        "model": self.model,
                        "max_tokens": CLOUD_MAX_TOKENS,
                        "system": system_prompt,
                        "messages": [{"role": "user", "content": user_message}],
                        "temperature": temperature,
                        "stream": True,
                    },
                    timeout=120.0,
                ) as resp:
            if resp.status_code != 200:
                error_text = resp.read().decode()
                raise ValueError(f"Anthropic API error {resp.status_code}: {error_text[:300]}")

            for line in resp.iter_lines():
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    return

                import json
                try:
                    event = json.loads(data_str)
                    event_type = event.get("type")
                    if event_type == "content_block_delta":
                        text = event.get("delta", {}).get("text", "")
                        if text:
                            yield text
                    elif event_type == "message_start":
                        usage = (event.get("message") or {}).get("usage") or {}
                        call.input_tokens = usage.get("input_tokens")
                    elif event_type == "message_delta":
                        call.stop_reason = (event.get("delta") or {}).get("stop_reason")
                        call.output_tokens = (event.get("usage") or {}).get("output_tokens")
                    elif event_type == "message_stop":
                        call.clean = True
                except (json.JSONDecodeError, KeyError):
                    continue

    # ------------------------------------------------------------------
    # OpenAI (cloud)
    # ------------------------------------------------------------------

    def _chat_openai(
        self, system_prompt: str, user_message: str, temperature: float = 0.7,
    ) -> str:
        """Non-streaming call to OpenAI Chat Completions API."""
        api_key = self._get_provider_api_key("openai")
        if not api_key:
            raise ValueError("No OpenAI API key configured. Store one via POST /provider-key.")

        logger.info("[CLOUD] OpenAI %s - non-streaming", self.model)

        with telemetry.CloudCall(tag="GEN", step="answer", provider="openai",
                                 endpoint="/v1/chat/completions", model=self.model,
                                 max_tokens=CLOUD_MAX_TOKENS, stream=False) as call:
            resp = httpx.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_message},
                    ],
                    "temperature": temperature,
                    "max_tokens": CLOUD_MAX_TOKENS,
                },
                timeout=120.0,
            )

            if resp.status_code != 200:
                raise ValueError(f"OpenAI API error {resp.status_code}: {resp.text[:300]}")

            data = resp.json()
            usage = data.get("usage") or {}
            call.stop_reason = (data.get("choices") or [{}])[0].get("finish_reason")
            call.input_tokens = usage.get("prompt_tokens")
            call.output_tokens = usage.get("completion_tokens")
            call.clean = True
        return data["choices"][0]["message"]["content"]

    def _chat_openai_stream(
        self, system_prompt: str, user_message: str, temperature: float = 0.7,
    ):
        """Streaming call to OpenAI Chat Completions API. Yields text chunks."""
        api_key = self._get_provider_api_key("openai")
        if not api_key:
            raise ValueError("No OpenAI API key configured. Store one via POST /provider-key.")

        logger.info("[CLOUD] OpenAI %s - streaming", self.model)

        with telemetry.CloudCall(tag="GEN", step="answer", provider="openai",
                                 endpoint="/v1/chat/completions", model=self.model,
                                 max_tokens=CLOUD_MAX_TOKENS, stream=True) as call, \
                httpx.stream(
                    "POST",
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_message},
                        ],
                        "temperature": temperature,
                        "max_tokens": CLOUD_MAX_TOKENS,
                        "stream": True,
                    },
                    timeout=120.0,
                ) as resp:
            if resp.status_code != 200:
                error_text = resp.read().decode()
                raise ValueError(f"OpenAI API error {resp.status_code}: {error_text[:300]}")

            for line in resp.iter_lines():
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    call.clean = True
                    return

                import json
                try:
                    event = json.loads(data_str)
                    choice = event.get("choices", [{}])[0]
                    if choice.get("finish_reason"):
                        call.stop_reason = choice["finish_reason"]
                    delta = choice.get("delta", {})
                    text = delta.get("content", "")
                    if text:
                        yield text
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue

    def _maybe_compress_buffer(
        self,
        skip_vault_write: bool = False,
        buffer: ConversationBuffer | None = None,
    ) -> None:
        """Summarize and compress the oldest half of the buffer when token
        count exceeds COMPRESSION_THRESHOLD (1500 buffer-tokens, ~turn 20
        at typical density).

        Failure mode: the buffer is mutated (pop_oldest_half) BEFORE the
        LLM summarization call. If the summarization raises, the popped
        turns must be restored -- otherwise context is silently lost with
        no log line, since the async daemon-thread call site swallows
        exceptions. Wrap the LLM call in try/except and re-prepend on
        failure.

        skip_vault_write suppresses only the session-summary vault record.
        Compression itself still runs: the buffer is still popped and the
        summary still injected, so context management is identical for a
        test session -- only the persisted record is withheld. Before this
        parameter existed the adapter never saw the test-session flag, so a
        test turn that tripped the threshold wrote a reflection record into
        the user's real vault.

        buffer is the conversation to compress, captured by the turn that
        spawned this call (issue #133). The summary goes back into that same
        buffer and is written under that buffer's session id, read here at
        entry. None falls back to the default buffer for session-less callers.
        A compression already in flight on the same buffer makes this call a
        no-op rather than popping a second half under it.
        """
        buf = buffer if buffer is not None else self.prompt_builder.conversation_buffer
        if not buf.compression_lock.acquire(blocking=False):
            logger.info("[BUFFER] Compression already in flight; skipped.")
            return
        try:
            self._compress_buffer(buf, skip_vault_write)
        finally:
            buf.compression_lock.release()

    def _compress_buffer(self, buf: ConversationBuffer, skip_vault_write: bool) -> None:
        if not buf.needs_compression():
            return

        session_id = buf.session_id
        oldest_turns = buf.pop_oldest_half()

        turns_text = "\n".join(
            f"User: {t['user']}\nAssistant: {t['assistant']}"
            for t in oldest_turns
        )
        prompt = (
            "Summarize the following conversation turns into 2-4 sentences.\n\n"
            "Preserve, in order of priority:\n"
            "1. Who the user has identified themselves as in this conversation "
            "(role, capacity, intent -- e.g. \"a writer reviewing a draft\", "
            "\"a researcher gathering sources\", \"a parent troubleshooting bedtime\")\n"
            "2. Any operational, debugging, or testing context the user has stated\n"
            "3. Open threads, unresolved questions, or things the user is trying "
            "to figure out\n"
            "4. Key facts, decisions, and topics discussed\n\n"
            "Be factual and brief. Do not invent context the user did not state.\n\n"
            f"CONVERSATION TURNS:\n{turns_text}\n\nSUMMARY:"
        )

        try:
            summary = self._summarize_with_plain_prompt(prompt)
        except Exception as exc:
            # Restore popped turns so context is not silently lost. Order
            # is preserved: oldest_turns came from the head of the buffer
            # and are prepended back in the same order.
            buf.restore_turns(oldest_turns)
            logger.warning(
                "[BUFFER] Compression failed; restored %d turns. error=%s",
                len(oldest_turns), type(exc).__name__,
            )
            return

        # The summary turn replaces the popped turns before the vault write,
        # so a failed write loses only the persisted record, never context.
        buf.inject_summary_turn(summary)

        if skip_vault_write:
            logger.warning(
                "[BUFFER] Skipped session summary write (test session)"
            )
        else:
            try:
                write_session_summary(
                    memory_service=self.memory_service,
                    summary=summary,
                    turns_compressed=len(oldest_turns),
                    session_id=session_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[BUFFER] Session summary not written: %s", type(exc).__name__,
                )

        logger.info(
            "[BUFFER] Compressed %d turns into session summary.",
            len(oldest_turns),
        )

    def _summarize_with_plain_prompt(self, prompt: str) -> str:
        """Plain summarization call — neutral system message, no JSON instruction.
        Used for buffer compression to avoid leaking JSON into conversation context.

        Local auxiliary call -- uses get_ember_auxiliary_model(), never
        self.model (which may be a generation-host-only tag). Previously
        this call passed no model kwarg at all, which is not a safe
        fallback -- it fails a client-side validation error in 0.0s, every
        time, independent of any config. Buffer compression has never
        actually run; this is the fix.
        """
        from src.core.config import get_ember_auxiliary_model

        response = aux_chat(
            tag="BUFFER", step="summary", timeout_s=AUX_SUMMARY_TIMEOUT_S,
            model=get_ember_auxiliary_model(),
            messages=[
                {
                    "role": "system",
                    "content": "You are a helpful assistant. Follow the instructions in the user message exactly.",
                },
                {"role": "user", "content": prompt},
            ],
            options={
                "temperature": 0.3,
            },
            # think=False: same summaries, about a third of the latency.
            think=False,
        )
        return response["message"]["content"]

    def _call_model_with_prompt(self, prompt: str) -> str:
        """Local auxiliary call backing constitutional review
        (ResponseReviewService's llm_callable). Same fix and same prior
        defect as _summarize_with_plain_prompt above: no model kwarg meant
        this never actually ran."""
        from src.core.config import get_ember_auxiliary_model

        response = aux_chat(
            tag="REVIEW", step="llm call", timeout_s=AUX_REVIEW_TIMEOUT_S,
            model=get_ember_auxiliary_model(),
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a precise review engine. "
                        "Follow the instructions exactly and return only valid JSON."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            options={
                "temperature": 0.2,
            },
            # think=False: critique verdicts and JSON validity held or
            # improved on synthetic drafts, and thinking added seconds to a
            # call that sits on the response path.
            think=False,
        )

        return response["message"]["content"]
