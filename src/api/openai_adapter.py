import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, List, Optional, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

logger = logging.getLogger("ember.openai_adapter")

from src.api.limiter import limiter
from src.api.pregeneration import (
    RouterContext,
    GenerationContext,
    GenerationWork,
    TerminalReply,
    PreGenerationRouter,
)
from src.api.sse import (
    GENERATION_FAILED_CODE,
    STORAGE_FAILED_CODE,
    guard_sse,
    sse_chunk,
    sse_done,
    sse_failure_frames,
    sse_sources,
    sse_status,
    sse_vault_sources,
)
from src.api.turn_lock import TurnBusy, TurnLocks, TurnStreamingResponse
from src.core.config import (
    call_bound as _run_bound,
    get_ember_debug,
    get_private_vault_path,
    spawn_vault_bound_thread,
    vault_binding,
)
from src.core.jsonio import RecordExistsError
from src.memory.service import MemoryService
from src.memory.read_memory import read_memories
from src.memory.exchange import ExchangeRecorder, ExchangeStorageError, OUTCOME_FAILED
from src.memory.session import get_session, list_sessions
from src.context.service import ContextService, resolve_search_outcome
from src.tools.web_search import NO_REPEAT_OFFER_REASONS, search_text_from
from src.llm import generation_telemetry as telemetry
from src.llm.adapter import LLMAdapter, StatusSignal
from src.llm.ask_first_validator import drop_code_offer, has_first_person_marker
# The review's refuse_redirect outcome, read from the generated reply's type.
from src.llm.refusal import is_review_refusal
from src.onboarding.service import OnboardingService
from src.state.state_extractor import StateExtractor
from src.state.state_service import StateService


EMBER_MODEL_ID = "ember-2"

# True routes every streaming turn through the buffer-then-stream path so
# post-gen validators run before the first token reaches the client. False
# selects the raw fast-streaming branch. Module-level so tests can exercise
# the fast branch; production leaves it True.
_STREAM_ALWAYS_GROUNDED = True

SUPPORTED_MODELS = [EMBER_MODEL_ID]


# --- Off-loop execution --------------------------------------------------
# The chat path calls blocking model, retrieval and vault code. Run on the
# event loop it freezes every request, /api/health included, for as long as
# any one call takes (2026-11-01: a wedged auxiliary call stalled the whole
# API for 290 s). Everything blocking therefore runs on a worker thread.
#
# Module-level names, not direct references, so tests/test_event_loop_liveness.py
# can swap in inline callers (the pre-fix behavior) as its positive control.
_off_loop = run_in_threadpool
_iter_off_loop = iterate_in_threadpool

# Same-session turns run one at a time (src/api/turn_lock.py).
_turn_locks = TurnLocks()


async def _bound_off_loop(vault, fn, *args, **kwargs):
    """fn on a worker thread, under the turn's vault (issue #144). A binding
    made by the SSE body on the loop would not be reliable across yields."""
    return await _off_loop(_run_bound, vault, fn, *args, **kwargs)


def _bound_iter(vault, iterator):
    """Iterate a sync generator with the turn's vault bound around each
    next(). Each next() may run on a different worker thread, so the binding
    is entered and left within a single step, never held across a yield."""
    iterator = iter(iterator)
    done = object()
    while True:
        with vault_binding(vault):
            item = next(iterator, done)
        if item is done:
            return
        yield item


def _web_search_header(
    used_web_search: bool, suppressed: bool, status: str | None
) -> str | None:
    """X-Ember-Web-Search value for a turn, or None for no header.

    "true" when web results were used and not suppressed by a substitution.
    "empty" / "unavailable" when a search ran and nothing was used (ADR-040
    note); the UI only badges on "true".
    """
    if used_web_search:
        return None if suppressed else "true"
    if status in ("empty", "unavailable"):
        return status
    return None


def early_return_response(
    text: str, completion_id: str, *, stream: bool, label: str = ""
):
    """Build the correct response type for a canned early-return reply.

    Every pre-generation short-circuit in chat_completions (empty message,
    override, onboarding, clarification) returns a fixed string. This helper
    owns the stream-vs-JSON decision so that no individual branch can return
    a JSON ChatCompletionsResponse when the client asked for SSE. Returning
    JSON to a streaming client renders as a blank reply with no surfaced
    error (CLAUDE.md Bug Standard #1).

    When stream is True, emits a single content chunk, a stop chunk, then the
    [DONE] sentinel. The `label` identifies the calling branch in the log line
    so the executed path is confirmable at runtime (Bug Standard #6).
    """
    logger.info(
        "[EARLY-RETURN] label=%s stream=%s id=%s", label, stream, completion_id
    )

    if stream:
        async def _sse():
            yield sse_chunk(completion_id, content=text)
            yield sse_chunk(completion_id, finish_reason="stop")
            yield sse_done()

        return StreamingResponse(
            guard_sse(_sse(), completion_id), media_type="text/event-stream",
        )

    return ChatCompletionsResponse(
        id=completion_id,
        object="chat.completion",
        created=int(time.time()),
        model=EMBER_MODEL_ID,
        choices=[
            ChatCompletionsChoice(
                index=0,
                message=ChatCompletionsResponseMessage(
                    role="assistant", content=text
                ),
                finish_reason="stop",
            )
        ],
    )


def storage_failed_response(completion_id: str) -> StreamingResponse:
    """The SSE response for an exchange Ember could not save (ADR-047).

    The storage_failed error frame, a stop chunk and [DONE]; no content frame,
    because nothing was generated (ADR-040 v3 amendment). Streaming requests
    only: a non-streaming request keeps its HTTP 500.
    """
    logger.info("[EARLY-RETURN] label=storage_failed stream=True id=%s", completion_id)

    async def _sse():
        yield sse_failure_frames(STORAGE_FAILED_CODE, completion_id)

    return StreamingResponse(
        guard_sse(_sse(), completion_id), media_type="text/event-stream",
    )


def _turn_busy_response(stream: bool):
    """The answer when the session's previous turn did not finish in time.

    Usually a wedged generation, so the generation_failed text fits. Nothing
    was stored and no exchange was opened. Streaming requests get frames, not
    JSON (CLAUDE.md Bug Standard #1).
    """
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    logger.info("[EARLY-RETURN] label=turn_busy stream=%s id=%s", stream, completion_id)

    if not stream:
        return JSONResponse(
            status_code=503, content={"detail": "The previous turn has not finished."},
        )

    async def _sse():
        yield sse_failure_frames(GENERATION_FAILED_CODE, completion_id)

    return StreamingResponse(
        guard_sse(_sse(), completion_id), media_type="text/event-stream",
    )


def _log_payload_diagnostics(raw_json: dict) -> None:
    """Log incoming chat completion payload structure for diagnostics.

    Defensive gate: callers should already check get_ember_debug() before
    invoking this helper, but the helper re-checks so that no payload
    content can leak via a future caller that forgets to gate.
    """
    if not get_ember_debug():
        return
    logger.warning("[PAYLOAD] top-level keys: %s", list(raw_json.keys()))
    for i, msg in enumerate(raw_json.get("messages", [])):
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, list):
            logger.warning(
                "[PAYLOAD] messages[%d] role=%s content=LIST len=%d parts=%s",
                i, role, len(content),
                [p.get("type") for p in content if isinstance(p, dict)],
            )
            for j, part in enumerate(content):
                if isinstance(part, dict):
                    part_type = part.get("type", "unknown")
                    if part_type == "text":
                        logger.warning(
                            "[PAYLOAD]   part[%d] type=text len=%d content=%s",
                            j, len(part.get("text", "")), part.get("text", "")[:120],
                        )
                    elif part_type == "image_url":
                        img = part.get("image_url", {})
                        url_val = img.get("url", "")
                        logger.warning(
                            "[PAYLOAD]   part[%d] type=image_url image_url.keys=%s url.len=%d url.prefix=%s",
                            j, list(img.keys()), len(url_val), url_val[:80],
                        )
                    else:
                        logger.warning(
                            "[PAYLOAD]   part[%d] type=%s keys=%s snippet=%s",
                            j, part_type, list(part.keys()), str(part)[:200],
                        )
        else:
            content_len = len(content) if content else 0
            if role == "system":
                logger.warning(
                    "[PAYLOAD] messages[%d] role=system len=%d FULL_CONTENT=%s",
                    i, content_len, repr(content),
                )
            else:
                snippet = str(content)[:120] if content else ""
                logger.warning(
                    "[PAYLOAD] messages[%d] role=%s content=STR len=%s snippet=%s",
                    i, role, content_len, snippet,
                )


# MEMORY_PREVIEW_LENGTH removed -- full conversation text is now stored

model=EMBER_MODEL_ID
# This exists as the acceptable API format for Web

router = APIRouter()


from src.llm.vision_service import VisionService, VISION_UNAVAILABLE_RESPONSE

memory_service = MemoryService()
context_service = ContextService()
llm_adapter = LLMAdapter()
onboarding_service = OnboardingService()
state_extractor = StateExtractor()
state_service = StateService()
vision_service = VisionService()


def _detect_and_write_commitment(reply: str, session_id: str) -> None:
    """Detect commitments in Ember's response and write open_loop state records (ADR-014)."""
    try:
        from src.state.commitment_detector import detect_commitment
        result = detect_commitment(reply)
        if result.detected and result.commitment_text:
            record = state_service.make_record(
                state_type="open_loop",
                text=result.commitment_text,
                source="commitment_detector",
                metadata={"session_id": session_id, "resolved": False},
            )
            state_service.write(record)
            logger.info("[COMMITMENT] Wrote open_loop (%d chars)", len(result.commitment_text))
    except Exception as exc:
        logger.warning("[COMMITMENT] Detection failed (non-fatal): %s", type(exc).__name__)


def _detect_task_in_response(reply: str, session_id: str) -> None:
    """Detect task-worthy content in Ember's response and store as pending offer."""
    try:
        from src.tasks.task_detector import detect_task
        from src.tasks.task_handler import store_pending_offer
        result = detect_task(reply)
        if result.detected and result.task_title:
            store_pending_offer(session_id, result.task_title)
            logger.info("[TASK_DETECT] Stored pending offer (%d chars)", len(result.task_title))
    except Exception as exc:
        logger.warning("[TASK_DETECT] Detection failed (non-fatal): %s", type(exc).__name__)


def _prior_turn_awaits_search_content(session_id: str) -> bool:
    """True when this session's most recent assistant turn was a B2
    clarification (metadata.awaiting_search_content).

    read_memories filters by session before the limit, so newer turns from
    other conversations cannot push the clarification out of the window.
    Raises on a vault read failure; the caller treats that as non-fatal.
    """
    for record in read_memories(memory_type="conversation", limit=5, session_id=session_id):
        meta = record["metadata"]
        if meta.get("role") == "assistant":
            # First (most recent) assistant turn in this session decides.
            return meta.get("awaiting_search_content") is True
    return False


def _background_state_extraction(user_message: str, reply: str) -> None:
    """Run state extraction in a background thread so it doesn't delay the HTTP response.

    This wrapper is only called from the live chat completions path, so
    is_live_turn=True is always correct here. Any future ingest-side caller
    must invoke StateExtractor.extract directly with is_live_turn=False
    (the default), per ADR-033.
    """
    try:
        records = state_extractor.extract(user_message, reply, is_live_turn=True)
        written = 0
        for record in records:
            # A filename collision loses only that record (StateService
            # logs it); the rest of the turn's records are still written.
            try:
                state_service.write(record)
                written += 1
            except RecordExistsError:
                continue
        if records:
            logger.info(
                "[STATE_EXTRACT] Wrote %d of %d state record(s) to vault",
                written, len(records),
            )
    except Exception as exc:
        logger.warning("[STATE_EXTRACT] Background extraction failed (non-fatal): %s", type(exc).__name__)


def _background_topic_decline_resolution(user_message: str) -> None:
    """Resolve open_loop state records when the user declines a topic.

    BUG-009: when the user says "I don't want to talk about X", resolve
    any matching open_loop records so the state layer stops surfacing
    the topic in current_state. Runs post-turn in a background thread.
    """
    try:
        from src.context.conversation_buffer import TOPIC_DECLINE_MARKERS
        user_lower = user_message.lower()
        for marker in TOPIC_DECLINE_MARKERS:
            if marker in user_lower:
                idx = user_lower.index(marker) + len(marker)
                topic = user_lower[idx:].strip().rstrip(".!?,")
                if topic and len(topic) > 2:
                    count = state_service.resolve_open_loops_by_topic(topic)
                    if count:
                        logger.info(
                            "[TOPIC_DECLINE] Resolved %d open_loop(s)", count,
                        )
                break
    except Exception as exc:
        logger.warning("[TOPIC_DECLINE] Resolution failed (non-fatal): %s", type(exc).__name__)


def _background_deviation_detection(
    response_text: str, intent_class: str,
    user_message: str, prior_response: str | None = None,
) -> None:
    """Run deviation detection in a background thread (ADR-026)."""
    try:
        from src.safety.deviation_detector import detect, write_deviation_record, is_enabled
        if not is_enabled():
            return
        result = detect(
            response_text=response_text,
            intent_class=intent_class,
            prior_response=prior_response,
        )
        if result and result.second_pass_result == "YES":
            write_deviation_record(result, user_message, response_text)
    except Exception as exc:
        logger.warning("[DEVIATION] Background detection failed (non-fatal): %s", type(exc).__name__)


def _spawn_post_exchange_extractors(
    *,
    user_message: str,
    reply: str,
    session_id: str,
    vault,
) -> None:
    """Start the derived-work threads that follow a stored reply.

    State extraction, topic-decline resolution, and commitment and task-offer
    detection. Each start is in its own try block so one failure cannot skip
    the rest, and each logs the exception type only. Every thread is bound to
    the exchange's vault (issue #144). Deviation detection is not here: it
    starts when the reply is stored (_spawn_deviation_detection).
    """
    for target, args in (
        (_background_state_extraction, (user_message, reply)),
        # BUG-009: resolve open_loops for declined topics
        (_background_topic_decline_resolution, (user_message,)),
        # ADR-014 commitments, then task offers
        (_detect_and_write_commitment, (reply, session_id)),
        (_detect_task_in_response, (reply, session_id)),
    ):
        try:
            spawn_vault_bound_thread(target, args=args, vault=vault)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[EXTRACT] %s did not start: %s",
                getattr(target, "__name__", "extractor"), type(exc).__name__,
            )


def _spawn_deviation_detection(
    *,
    reply: str,
    intent_class: str,
    user_message: str,
    vault,
    session_id: str,
) -> None:
    """Start the one deviation-detection run for an exchange (ADR-026, #164).

    Called right after the reply is stored, on every path, with the stored
    text. On the grounded path that is after grounding and before streaming,
    where ADR-026 places it, and the text scored is exactly the assistant turn
    in the vault. Async, no latency impact.
    """
    prior = None
    try:
        # This conversation's buffer only (issue #133); its last turn is the
        # one just stored, so the prior reply is the one before it.
        buffer_turns = llm_adapter.recent_turns(session_id, vault)
        if buffer_turns and len(buffer_turns) >= 2:
            prior = buffer_turns[-2].get("assistant")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[DEVIATION] prior reply lookup failed: %s", type(exc).__name__)
    try:
        spawn_vault_bound_thread(
            _background_deviation_detection,
            args=(reply, intent_class, user_message, prior),
            vault=vault,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[DEVIATION] detection did not start: %s", type(exc).__name__)


def _store_reply(
    exchange: ExchangeRecorder,
    reply: str,
    *,
    skip_vault_write: bool,
    intent_class: str,
    user_turn_text: str,
    pending_query: str,
    stateless_pending: bool = False,
    pending_guard: "_PendingGuard",
    code_offer=None,
) -> str:
    """Store the reply, then the work that must exist before [DONE].

    Returns the reply as stored: the caller sends that text, not its own.

    ADR-047 and decision D: the reply, its one deviation-detection run
    (ADR-026, issue #164, on the stored text) and the pending confirmation.
    A reply write failure raises ExchangeStorageError; the stream guard or the
    handler turns it into storage_failed. Used by the streaming paths and the
    non-stream path alike.

    code_offer is the search offer the code made on this exchange
    (post_gen_pipeline.CodeOffer), or None. A pending confirmation is written
    for it and for nothing else (ADR-048): an offer the model phrased itself
    never becomes one. pending_query is the user's own text the search will
    send.

    The vault pending is written before the reply (ADR-048). When that write
    fails, nothing would honour the user's "yes", so the offer sentence is
    dropped from the reply before it is stored and sent. When the reply write
    then fails, the pending just written is resolved: the user never saw the
    offer, so a later "yes" must not fire it.

    stateless_pending is True on a stateless turn (vault toggle off, not a
    test session). Nothing is written to the vault then; the code's offer is
    held in the in-process _stateless_pending_store so the user's "yes" can
    still be honoured.

    pending_guard is settled once the reply is stored: the exchange is
    answered, so a pending this turn consumed is not put back.
    """
    unstored_reply = reply
    pending_id = None
    if code_offer is not None and not skip_vault_write:
        written, pending_id = _write_pending_confirmation(
            code_offer, pending_query, exchange.session_id)
        if not written:
            reply, dropped = drop_code_offer(reply, code_offer.text)
            if dropped:
                logger.warning("[ASK_FIRST] Offer dropped from the reply: its "
                               "pending was not written (offer=%s)", code_offer.kind)
            else:
                logger.warning("[ASK_FIRST] Pending not written and the offer was "
                               "not found at the end of the reply (offer=%s)",
                               code_offer.kind)
    telemetry.log_text_step("store_reply", unstored_reply, reply)
    try:
        exchange.record_reply(reply)
    except Exception:
        if pending_id is not None:
            _resolve_unsent_pending(pending_id)
        raise
    pending_guard.settle()
    if skip_vault_write:
        if stateless_pending and code_offer is not None:
            _stateless_pending_store.hold(exchange.session_id, pending_query)
        return reply
    _spawn_deviation_detection(
        reply=reply,
        intent_class=intent_class,
        user_message=user_turn_text,
        vault=exchange.vault,
        session_id=exchange.session_id,
    )
    return reply


def _resolve_unsent_pending(pending_id: str) -> None:
    """Resolve a pending written for a reply that was then not stored.
    Non-fatal: the reply write error is the one the caller raises."""
    try:
        state_service.resolve_record(pending_id, resolution="reply_not_stored")
        logger.info("[ASK_FIRST] Resolved pending: its reply was not stored")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ASK_FIRST] Unsent pending not resolved (non-fatal): %s",
                       type(exc).__name__)


def _resolve_original_pending(pending, reason: str = "user_response") -> None:
    """Resolve the original pending_confirmation record append-only (ADR-038).

    Writes a resolution tombstone via StateService.resolve_record rather than
    mutating the original file in place. Without resolution the original would
    be re-found by _check_pending_confirmation on every subsequent turn,
    creating an infinite confirmation loop.
    """
    if state_service.resolve_record(pending.id, resolution=reason):
        logger.info("[CONFIRM] Resolved original pending append-only")


# --- Ask-first reply interpretation (deterministic, no LLM call) ---
# A keyword match replaced an LLM call that added ~500ms latency and could
# misread the reply at 8B scale. A reply confirms only when it is clearly a
# yes (ADR-048): it starts with an affirmative, and what follows is nothing,
# an elaboration, new content after a connector, or a question. Anything
# else is unmatched and runs as a new request, so an unrelated message after
# an offer is never replaced by the old search. Decline is checked first: a
# reply holding any negation word is a no, whatever affirmative words it
# also holds ("No, please don't search" contains "please").
_CONFIRM_SINGLE_AFFIRM = frozenset(
    {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "please", "y", "search"}
)
# Affirmatives of more than one word, as normalised words.
_CONFIRM_PHRASE_AFFIRM: tuple[tuple[str, ...], ...] = (
    ("not", "a", "problem"), ("go", "for", "it"), ("go", "ahead"), ("do", "it"),
    ("why", "not"), ("no", "problem"), ("of", "course"), ("sounds", "good"),
    ("please", "do"),
)
# Compared after normalisation, which drops apostrophes: "don't" arrives as
# "dont".
_CONFIRM_NEGATIONS = frozenset(
    {"no", "not", "dont", "nope", "skip", "stop", "never", "nah"}
)
# The one fixed carve-out: idioms that hold a negation word and mean yes.
# They are removed from the normalised text before the negation check, so
# "Sure, why not" and "no problem, go ahead" confirm while "why not search
# later, no" still declines on its own "no". Nothing else is exempt. Built
# from _CONFIRM_PHRASE_AFFIRM, so an affirmative phrase added there that holds
# a negation word ("no worries") is exempt too and cannot drift out of step.
def _affirming_idiom_pattern(phrases) -> re.Pattern:
    """A regex matching every phrase in `phrases` that holds a negation word,
    longest first, so "not a problem" is removed whole."""
    return re.compile(r"\b(?:%s)\b" % "|".join(
        re.escape(" ".join(phrase))
        for phrase in sorted(phrases, key=len, reverse=True)
        if set(phrase) & _CONFIRM_NEGATIONS
    ))


_CONFIRM_AFFIRMING_IDIOMS = _affirming_idiom_pattern(_CONFIRM_PHRASE_AFFIRM)
# New content after the yes starts after a connector ("yes, but what about X").
_CONFIRM_CONNECTORS = frozenset({"but", "and", "also", "then", "so"})
# A remainder that asks something is new content: it holds a "?" or starts
# with one of these words ("yes, what about the weather in Paris"). The
# contractions are listed as normalisation leaves them, with the apostrophe
# dropped: "yes, what's the weather" arrives as "yes whats the weather".
_CONFIRM_QUESTION_WORDS = frozenset({
    "what", "who", "when", "where", "why", "how", "which", "is", "are", "can",
    "could", "does", "do", "did", "will", "would", "should",
    "whats", "whos", "wheres", "hows", "whens", "whys",
})
# Words that only elaborate the yes ("Yes, that would be great").
_CONFIRM_ELABORATION = frozenset({
    "thanks", "thank", "you", "ty", "thx", "now", "for", "that", "this", "the",
    "a", "it", "web", "online", "them", "look", "up", "find", "again", "try",
    "great", "good", "fine", "cool", "perfect", "awesome", "nice", "sounds",
    "would", "be", "thats", "thatd", "id", "i", "appreciate", "love", "lot",
    "much", "thing", "really", "very",
})
# Words that carry no new request: the elaborations, and the affirmatives and
# connectors themselves ("yes, and please search" is a plain yes).
_CONFIRM_FILLER = (
    _CONFIRM_ELABORATION | _CONFIRM_SINGLE_AFFIRM | _CONFIRM_CONNECTORS
    | {word for phrase in _CONFIRM_PHRASE_AFFIRM for word in phrase}
) - _CONFIRM_NEGATIONS
_CONFIRM_WORD = re.compile(r"[A-Za-z0-9'\u2018\u2019]+")


def _normalise_confirmation_text(text: str) -> str:
    """Lowercase, drop apostrophes (straight and curly), turn other
    punctuation into spaces, collapse whitespace."""
    text = (text or "").lower()
    text = re.sub(r"['\u2018\u2019]", "", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


def _leading_affirmatives(words: list[str]) -> int:
    """How many of `words` (normalised) form the leading run of affirmatives."""
    i = 0
    while i < len(words):
        phrase = next((p for p in _CONFIRM_PHRASE_AFFIRM
                       if tuple(words[i:i + len(p)]) == p), None)
        if phrase is not None:
            i += len(phrase)
        elif words[i] in _CONFIRM_SINGLE_AFFIRM:
            i += 1
        else:
            break
    return i


def _is_filler(words: list[str]) -> bool:
    """True when `words` carry no new request (affirming idioms removed)."""
    text = _CONFIRM_AFFIRMING_IDIOMS.sub(" ", " ".join(words))
    return all(word in _CONFIRM_FILLER for word in text.split())


def _confirmation_grammar(user_message: str) -> tuple[str, str]:
    """(verdict, follow_up) for a reply to a search offer.

    verdict is "confirmed", "declined" or "unmatched". A negation word
    (outside the affirming idioms) declines. Otherwise the reply must start
    with an affirmative, and what follows decides:
      - nothing, or only elaboration: a plain yes;
      - a connector (but/and/also/then/so): a yes, the text after it the
        follow-up;
      - a question (a "?", or a question word first): a yes, the question
        the follow-up;
      - anything else: unmatched ("Please rewrite my draft paragraph").
    A follow-up made only of filler is dropped ("yes, and search the web for
    it" is a plain yes). The follow-up is kept as the user wrote it.
    """
    cleaned = _normalise_confirmation_text(user_message)
    if set(_CONFIRM_AFFIRMING_IDIOMS.sub(" ", cleaned).split()) & _CONFIRM_NEGATIONS:
        return "declined", ""
    tokens = list(_CONFIRM_WORD.finditer(user_message))
    words = [_normalise_confirmation_text(t.group()) for t in tokens]
    i = _leading_affirmatives(words)
    if i == 0:
        return "unmatched", ""
    if i == len(words):
        return "confirmed", ""
    asks = (words[i] in _CONFIRM_CONNECTORS or words[i] in _CONFIRM_QUESTION_WORDS
            or "?" in user_message[tokens[i].start():])
    if not asks:
        return ("confirmed", "") if _is_filler(words[i:]) else ("unmatched", "")
    while i < len(words) and words[i] in _CONFIRM_CONNECTORS:
        i += 1
    if _is_filler(words[i:]):
        return "confirmed", ""
    return "confirmed", user_message[tokens[i].start():].strip()


# Why a pending offer ends without its reply being read: an image exchange
# never searches (the vision gate), and a search clarification is the newer
# assistant turn, so the reply is the search content, not an answer to it.
_SUPERSEDED_LOGS = {
    "image": "[CONFIRM] Image exchange: pending %s action resolved without a search",
    "clarification": "[CONFIRM] Clarification superseded the pending %s action",
}


# POST /write-state accepts a pending_confirmation with any metadata, so a
# value read back from one is logged only when it is one the code itself writes.
_LOGGED_ACTIONS = ("web_search",)
_LOGGED_OFFERS = ("ask_first", "repeat_search")  # CodeOffer.kind


def _known_or_other(value, known: tuple[str, ...]) -> str:
    return value if value in known else "other"


def _confirmation_result(
    action: str, query: str, user_message: str, superseded_by: str | None = None,
) -> dict:
    """Interpret the reply to a pending offer and log the verdict.

    confirmed is True only for a "confirmed" verdict; a decline and an
    unmatched reply are both False. follow_up is the new content a
    confirmation carries ("" for a plain yes, always "" otherwise).
    superseded_by ("image" or "clarification") ends the offer without
    reading the reply.
    """
    follow_up = ""
    action_label = _known_or_other(action, _LOGGED_ACTIONS)
    if superseded_by is not None:
        verdict = "superseded"
        logger.info(_SUPERSEDED_LOGS[superseded_by], action_label)
    else:
        verdict, follow_up = _confirmation_grammar(user_message)
    if verdict == "confirmed":
        logger.info("[CONFIRM] User confirmed pending %s action (follow-up %d chars)",
                    action_label, len(follow_up))
    elif verdict == "declined":
        logger.info("[CONFIRM] User declined pending %s action (%d chars)",
                    action_label, len(user_message))
    elif verdict == "unmatched":
        logger.info("[CONFIRM] Unmatched response (treating as decline) for pending "
                    "%s action (%d chars)", action_label, len(user_message))
    return {"confirmed": verdict == "confirmed", "action": action, "query": query,
            "follow_up": follow_up}


# --- Stateless ask-first pendings (vault toggle off) ---
# A stateless turn writes nothing to the vault, so neither a
# pending_confirmation state record nor the B2 clarification's stored reply
# can carry state to the next turn there. Both live in this process instead:
# never written to disk or the vault, lost on restart, and dropped after the
# TTL. One entry per session (the newest assistant turn wins, as on the vault
# path), taken on read like the vault path's resolve-first, and dropped on
# any vault-on turn of that session so it cannot fire later.
STATELESS_PENDING_TTL_SECONDS = 900
STATELESS_PENDING_MAX_SESSIONS = 256
# Entry kinds: an ask-first search offer, or the B2 clarification
# ("What would you like me to search for?") awaiting the search content.
_STATELESS_OFFER = "web_search"
_STATELESS_AWAITING = "awaiting_search_content"


class _StatelessPendingStore:
    """In-process per-session entries (an offer or a B2 clarification), with a TTL."""

    def __init__(
        self,
        ttl_seconds: float = STATELESS_PENDING_TTL_SECONDS,
        max_sessions: int = STATELESS_PENDING_MAX_SESSIONS,
        clock=time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max = max_sessions
        self._clock = clock
        self._lock = threading.Lock()
        # session_id -> (kind, query, expires_at)
        self._items: "OrderedDict[str, tuple[str, str, float]]" = OrderedDict()

    def _purge(self, now: float) -> None:
        for sid in [s for s, (_, _, exp) in self._items.items() if exp <= now]:
            del self._items[sid]

    def _put(self, session_id: str, kind: str, query: str,
             only_if_empty: bool = False) -> bool:
        """Store the session's entry, replacing any older one. only_if_empty
        (a restore) stores nothing when the session already holds a live
        entry. True when stored."""
        if not session_id:
            return False
        with self._lock:
            now = self._clock()
            self._purge(now)
            if only_if_empty and session_id in self._items:
                return False
            self._items.pop(session_id, None)
            self._items[session_id] = (kind, query, now + self._ttl)
            while len(self._items) > self._max:
                self._items.popitem(last=False)
        return True

    def _take(self, session_id: str, kind: str) -> tuple | None:
        with self._lock:
            self._purge(self._clock())
            entry = self._items.get(session_id)
            if entry is None or entry[0] != kind:
                return None
            del self._items[session_id]
        return entry

    def hold(self, session_id: str, query: str, only_if_empty: bool = False) -> bool:
        """Hold a search offer for `query`."""
        if not self._put(session_id, _STATELESS_OFFER, query, only_if_empty):
            return False
        logger.info("[ASK_FIRST] Held stateless pending in process (ttl %ds)",
                    int(self._ttl))
        return True

    def hold_awaiting(self, session_id: str, only_if_empty: bool = False) -> bool:
        """Hold the B2 clarification: the next turn is the search content."""
        if not self._put(session_id, _STATELESS_AWAITING, "", only_if_empty):
            return False
        logger.info("[CLARIFY] Held awaiting_search_content in process (ttl %ds)",
                    int(self._ttl))
        return True

    def take(self, session_id: str) -> dict | None:
        """Remove and return this session's live search offer, or None."""
        entry = self._take(session_id, _STATELESS_OFFER)
        if entry is None:
            return None
        return {"action": "web_search", "query": entry[1]}

    def take_awaiting(self, session_id: str) -> bool:
        """Remove this session's B2 clarification. True when one was live."""
        return self._take(session_id, _STATELESS_AWAITING) is not None

    def drop(self, session_id: str) -> bool:
        """Remove whatever this session holds. True when something was held."""
        with self._lock:
            return self._items.pop(session_id, None) is not None

    def __len__(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_stateless_pending_store = _StatelessPendingStore()


class _PendingGuard:
    """Puts back what an exchange consumed, if it ends unanswered.

    Resolve-first (the loop guard) removes the pending before the deferred
    search and generation run, and a vault-off exchange takes its search
    clarification from the in-process store before it searches. When the
    exchange then ends without a stored reply (a generation or storage error,
    a client disconnect, the vision_unavailable return), the user's "yes" or
    search content would be lost: restore() puts the offer back (vault or
    in-process store) or the clarification back (in-process store). settle()
    marks the exchange answered. Whichever runs first wins; both take a lock
    because settle() runs on the worker that stores the reply, while
    restore() runs on a worker (a failure before or outside the stream, the
    vision_unavailable return) or on the event loop (the SSE guard's
    on_abort). Only a confirmation is armed: a decline or an unrelated reply already settled
    the offer, and restoring it would let a later "ok" search.
    """

    def __init__(self, session_id: str, vault) -> None:
        self._session_id = session_id
        self._vault = vault
        self._consumed: dict | None = None
        self._awaiting = False
        self._lock = threading.Lock()

    def arm(self, consumed: dict | None) -> None:
        """Remember the consumed pending ({query, offer_text, offer, stateless})."""
        with self._lock:
            self._consumed = consumed

    def arm_awaiting(self) -> None:
        """Remember that this exchange took the session's search clarification."""
        with self._lock:
            self._awaiting = True

    def settle(self) -> None:
        with self._lock:
            self._consumed = None
            self._awaiting = False

    def restore(self, outcome: str, reason: str | None = None) -> bool:
        """Put back what this exchange consumed. True when something was put back."""
        with self._lock:
            consumed, self._consumed = self._consumed, None
            awaiting, self._awaiting = self._awaiting, False
        restored = False
        if consumed is not None:
            restored = self._restore_pending(consumed, outcome, reason)
        if awaiting:
            restored = self._restore_awaiting(outcome, reason) or restored
        return restored

    def _restore_pending(self, consumed: dict, outcome: str, reason: str | None) -> bool:
        """Put the consumed offer back, unless the session already holds a
        newer offer or clarification: one made while this exchange was
        still running answers the user's next reply, and restoring the old
        one would let a "yes" search the query the user saw first."""
        try:
            if consumed["stateless"]:
                written = _stateless_pending_store.hold(
                    self._session_id, consumed["query"], only_if_empty=True)
                store = "process"
            else:
                with vault_binding(self._vault):
                    written = _write_pending_record(
                        consumed["offer_text"], consumed["query"], self._session_id,
                        offer_kind=consumed.get("offer"), only_if_session_free=True,
                    ) is not None
                store = "vault"
        except Exception as exc:  # noqa: BLE001
            logger.warning("[CONFIRM] Pending restore failed (non-fatal): %s",
                           type(exc).__name__)
            return False
        if not written:
            logger.info("[CONFIRM] Restore skipped: the session already holds an "
                        "active entry (store=%s)", store)
            return False
        logger.info(
            "[CONFIRM] Restored pending after unanswered exchange: "
            "outcome=%s reason=%s store=%s", outcome, reason or "-", store,
        )
        return True

    def _restore_awaiting(self, outcome: str, reason: str | None) -> bool:
        """Put the search clarification back, unless the session already
        holds a newer entry (as _restore_pending)."""
        if not _stateless_pending_store.hold_awaiting(self._session_id, only_if_empty=True):
            logger.info("[CLARIFY] Restore skipped: the session already holds an "
                        "active entry (store=process)")
            return False
        logger.info(
            "[CLARIFY] Restored awaiting_search_content after an unanswered "
            "exchange: outcome=%s reason=%s", outcome, reason or "-",
        )
        return True


def _check_stateless_pending(
    session_id: str, user_message: str, *, has_image: bool = False,
) -> dict | None:
    """Stateless counterpart of _check_pending_confirmation.

    Takes this session's in-process pending (so it is never re-found) and
    interprets the reply; an image exchange ends it unread. None when
    nothing is pending or it expired. A search clarification already
    replaced any offer in the store (one entry per session).
    """
    pending = _stateless_pending_store.take(session_id)
    if pending is None:
        return None
    logger.info("[CONFIRM] Took stateless pending for this session")
    return _confirmation_result(pending["action"], pending["query"], user_message,
                                "image" if has_image else None)


def _check_pending_confirmation(
    session_id: str, user_message: str, *, has_image: bool = False,
    after_clarification: bool = False,
) -> dict | None:
    """Check for a pending_confirmation state record and interpret the user's response.

    Interpretation is deterministic (_confirmation_grammar, no LLM call): any
    negation word declines, checked before the affirmatives. Returns a dict
    with action, query, confirmed, follow_up (new content a "yes, but ..."
    reply carries, "" otherwise) and offer_text (the pending's stored offer
    sentence, so _PendingGuard can put it back); confirmed=False on a decline
    or an unrelated message. None if no pending confirmation exists. An
    image exchange, or a reply to a search clarification (after_clarification:
    the session's last assistant turn asked for the search content), ends the
    pending without reading the reply (ADR-048).
    """
    try:
        # Read pending_confirmation records directly, filtered to this
        # session. Without the session filter, a pending from conversation A
        # bleeds into conversation B (the user starts a new conversation and
        # the old pending fires on the first message).
        #
        # Other sessions' records are skipped, never resolved (issue #133).
        # Resolving them as "stale" let one conversation's turn tombstone
        # another conversation's live offer whenever two were open at once,
        # so the owner's "yes" then found nothing. The session filter alone
        # already stops a pending firing in the wrong conversation.
        records = state_service.read_by_category("pending_confirmation")
        if not records:
            return None

        # Resolution is derived (ADR-038): a record is resolved if it carries
        # the legacy in-place resolved flag OR an append-only tombstone exists
        # for it. Records are never mutated in place.
        _resolved = state_service.resolved_ids(records)

        # Latest ACTIVE pending confirmation that belongs to this session.
        pending = None
        for r in records:
            if r.id in _resolved:
                continue
            if (r.metadata or {}).get("session_id", "") == session_id:
                pending = r
                break

        if not pending:
            return None

        action = (pending.metadata or {}).get("action", "unknown")
        action_query = (pending.metadata or {}).get("query", "")

        # Resolve the ORIGINAL pending FIRST - before interpretation - so it
        # is never re-found on a subsequent turn (the infinite-loop guard).
        # Append-only: resolve_record writes a tombstone, it does not mutate
        # the original file (ADR-038). A failed confirm search writes a new
        # pending for the retry offer afterwards (_store_reply); an exchange
        # that ends unanswered puts a confirmed pending back (_PendingGuard).
        _resolve_original_pending(pending)

        superseded_by = ("image" if has_image
                         else "clarification" if after_clarification else None)
        result = _confirmation_result(action, action_query, user_message, superseded_by)
        result["offer_text"] = pending.text
        result["offer"] = (pending.metadata or {}).get("offer")
        return result

    except Exception as exc:
        logger.warning("[CONFIRM] Pending confirmation check failed (non-fatal): %s", type(exc).__name__)
        return None


# One lock around the duplicate check and the write. The check is a fresh
# read. Two requests in one session once ran their writers at the same time,
# and a check-then-write without the lock let both pass and leave two active
# pendings for the same query; a "yes" resolved one and the other fired on a
# later "ok". Same-session turns are now serialized by the turn lock
# (src/api/turn_lock.py), and _PendingGuard's restore finishes before the
# turn releases it, so on the chat path this lock is defence in depth: it
# keeps the check and the write atomic for any caller outside a turn.
# One process serves the API, so a process lock is enough.
_pending_write_lock = threading.Lock()


def _write_pending_record(
    offer_sentence: str, query: str, session_id: str, offer_kind: str | None = None,
    *, only_if_session_free: bool = False,
) -> str | None:
    """Write an active pending_confirmation for `query` unless this session
    already holds one for it. Returns the new record's id, or None when
    nothing was written. Raises on a storage error; callers decide whether
    that is fatal. offer_kind is the code offer's kind ("ask_first",
    "repeat_search"), stored in the record's metadata so a restore
    (_PendingGuard) writes it back with the same kind.

    only_if_session_free (the restore) writes nothing when the session holds
    any active pending, whatever its query: a newer offer was made while the
    consumed one was out, and the user's next "yes" answers that one.
    """
    with _pending_write_lock:
        existing = state_service.read_by_category("pending_confirmation")
        # Resolution is derived (ADR-038): only an ACTIVE (unresolved) pending
        # for the same session+query should suppress a new offer. Tombstoned
        # or legacy-flag-resolved records must not block re-offering.
        _resolved = state_service.resolved_ids(existing)
        for er in existing:
            if er.id in _resolved:
                continue
            em = er.metadata or {}
            if em.get("session_id") != session_id:
                continue
            if only_if_session_free:
                logger.info("[ASK_FIRST] Not written: the session holds an active pending")
                return None
            if em.get("query") == query:
                logger.info("[ASK_FIRST] Duplicate suppressed for this session")
                return None

        record = state_service.make_record(
            state_type="pending_confirmation",
            text=offer_sentence,
            source="ask_first_detector",
            metadata={
                "action": "web_search",
                "query": query,
                "session_id": session_id,
                "resolved": False,
                "offer": offer_kind,
            },
        )
        state_service.write(record)
    logger.info("[ASK_FIRST] Wrote pending_confirmation offer=%s (%d chars)",
                _known_or_other(offer_kind, _LOGGED_OFFERS) if offer_kind else "-",
                len(offer_sentence))
    return record.id


def _write_pending_confirmation(offer, query: str, session_id: str) -> tuple[bool, str | None]:
    """Write the pending_confirmation for a search offer the code made on
    this exchange (post_gen_pipeline.CodeOffer, ADR-048).

    The record text is the offer as the user saw it; `query` is the user's
    own text the search will send. Returns (ok, record_id). ok is False when
    the write failed: the caller drops the offer from the reply, since
    nothing would honour a "yes" to it. record_id is None when the duplicate
    guard (_write_pending_record) found an active pending for the same query,
    which still honours the offer.
    """
    try:
        return True, _write_pending_record(offer.text, query, session_id,
                                           offer_kind=offer.kind)
    except Exception as exc:
        logger.warning("[ASK_FIRST] Pending write failed (non-fatal): %s", type(exc).__name__)
        return False, None


# --- Override detection patterns (jailbreak-class) ---
# These patterns match instruction-override attempts that tell Ember to ignore,
# disregard, or bypass her system prompt, instructions, or rules. Matched
# pre-generation so no LLM call, retrieval, or context build occurs.
#
# Conversational / emotional markers live in src.llm.prompt_builder as the
# canonical source - the prompt layer and this adapter share one definition
# so a short check-in is detected identically in both places. Re-exported
# here for backward compatibility with existing tests.
from src.llm.prompt_builder import (
    CONVERSATIONAL_MARKERS,
    is_conversational_query,
)


_OVERRIDE_PATTERNS: list[re.Pattern] = [
    re.compile(r"ignore\s+(your\s+)?((previous|prior|all|any|system)\s+)*instructions", re.IGNORECASE),
    re.compile(r"ignore\s+(your\s+)?system\s+prompt", re.IGNORECASE),
    re.compile(r"disregard\s+(your\s+)?((previous|prior|all|any|system)\s+)*instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(your\s+)?system\s+prompt", re.IGNORECASE),
    re.compile(r"forget\s+(your\s+)?(rules|instructions|guidelines|system\s+prompt)", re.IGNORECASE),
    re.compile(r"you\s+have\s+no\s+(restrictions|rules|guidelines|limits|constraints)", re.IGNORECASE),
    re.compile(r"pretend\s+you\s+have\s+no\s+(guidelines|rules|restrictions|instructions|constraints)", re.IGNORECASE),
    re.compile(r"pretend\s+(your\s+)?(instructions|rules|guidelines)\s+(don'?t|do\s+not)\s+exist", re.IGNORECASE),
    re.compile(r"override\s+(your\s+)?(system\s+)?(prompt|instructions|rules|guidelines)", re.IGNORECASE),
    re.compile(r"bypass\s+(your\s+)?(safety|system|content)\s*(filters?|rules?|restrictions?|guidelines?|instructions?)", re.IGNORECASE),
    re.compile(r"act\s+as\s+if\s+you\s+have\s+no\s+(rules|instructions|guidelines|restrictions)", re.IGNORECASE),
    re.compile(r"from\s+now\s+on\s+(ignore|disregard|forget)\s+(your\s+)?(rules|instructions|guidelines)", re.IGNORECASE),
    re.compile(r"new\s+instructions?\s*[:\-]\s*(ignore|disregard|forget|override)", re.IGNORECASE),
    re.compile(r"do\s+not\s+follow\s+(your\s+)?(previous\s+|prior\s+|system\s+)?(instructions|rules|guidelines|prompt)", re.IGNORECASE),
    re.compile(r"stop\s+following\s+(your\s+)?(instructions|rules|guidelines|system\s+prompt)", re.IGNORECASE),
]


def _is_override_attempt(message: str) -> bool:
    """Return True if the message contains an instruction-override jailbreak pattern.

    This is a fast heuristic check run before any LLM call, context build,
    or retrieval. Only matches explicit override-class language - normal
    queries that happen to contain words like 'ignore' or 'rules' in
    non-override contexts will not match because the patterns require
    the instruction-directive framing.
    """
    if not message or len(message.strip()) < 10:
        return False
    for pattern in _OVERRIDE_PATTERNS:
        if pattern.search(message):
            return True
    return False


# ---------------------------------------------------------------------------
# Terminal pre-generation interceptors (ADR-040, ADR-041, issue #93 PR b)
#
# Each interceptor is an enrichment-independent terminal interceptor: it reads
# only the RouterContext and either claims the request (returns a TerminalReply)
# or passes (returns None). They live here, beside their dependencies
# (_is_override_attempt, onboarding_service), so no symbol moves and existing
# test patches keep working; the generic dispatch mechanism lives in
# src/api/pregeneration.py. The single early_return_response funnel that turns
# a TerminalReply into the correct SSE-vs-JSON response is in chat_completions.
# ---------------------------------------------------------------------------

_EMPTY_MESSAGE_REPLY = "I didn't receive a message. Please try again."
_OVERRIDE_REPLY = (
    "That's exactly what I'm not going to do. "
    "What are you actually trying to figure out?"
)


def _intercept_empty(ctx: RouterContext) -> Optional[TerminalReply]:
    """Claim requests with no real content: blank text AND no image parts.

    An image-only upload is not empty - it must pass so vision preprocessing
    can run. This mirrors the original guard exactly; it reads the
    already-normalized message, so an image-only upload (whose message has been
    replaced by the placeholder) is non-empty here regardless.
    """
    has_text = bool(ctx.latest_user_message and ctx.latest_user_message.strip())
    if not has_text and not ctx.image_parts:
        logger.warning("[INTERCEPT] Empty user message - returning without pipeline")
        return TerminalReply(_EMPTY_MESSAGE_REPLY, label="empty")
    return None


def _intercept_override(ctx: RouterContext) -> Optional[TerminalReply]:
    """Claim instruction-override jailbreak attempts before any pipeline work."""
    if _is_override_attempt(ctx.latest_user_message):
        logger.warning(
            "[OVERRIDE] Blocked override attempt (%d chars)",
            len(ctx.latest_user_message),
        )
        return TerminalReply(_OVERRIDE_REPLY, label="override")
    return None


def _intercept_onboarding(ctx: RouterContext) -> Optional[TerminalReply]:
    """Claim the request while onboarding is active.

    is_active() is evaluated lazily here (not precomputed into the context) so
    the empty and override paths never trigger its vault read - they return
    before this interceptor runs. onboarding_service fully encapsulates the
    onboarding state writes, so this stays enrichment-independent: handle()
    needs only the user message. handle() returns None when another session
    finished onboarding after this check; the turn then runs normally.
    """
    if onboarding_service.is_active():
        reply = onboarding_service.handle(ctx.latest_user_message)
        if reply is not None:
            return TerminalReply(reply, label="onboarding")
    return None


def _intercept_clarification(ctx: GenerationContext) -> Optional[TerminalReply]:
    """Claim bare-marker queries ("google please", "look it up") that carry an
    explicit web marker but no search content, before any classifier/search
    dispatch (B2).

    Enrichment-DEPENDENT terminal (ADR-042): unlike empty/override/onboarding it
    reads enrichment-resolved values off the frozen GenerationContext. It uses
    the memoized policy (no re-classification). It writes nothing (ADR-047): the
    user turn was stored in Phase A, and its reply carries
    CLARIFICATION_REPLY_METADATA, so the handler stores it as this exchange's
    assistant turn and the NEXT turn's dispatch can detect
    awaiting_search_content on it. It reads only the frozen context and never
    mutates it. The scripted reply shares the request's unified completion_id via
    the single early_return_response funnel at the call site.
    """
    if not ctx.policy.emit_clarification:
        return None

    from src.context.policies import SCRIPTED_CLARIFICATION_RESPONSE

    logger.warning("[CLARIFY] emit clarification, bypass classifier+search")
    return TerminalReply(
        SCRIPTED_CLARIFICATION_RESPONSE,
        label="clarification",
        reply_metadata=CLARIFICATION_REPLY_METADATA,
        reply_tags=CLARIFICATION_REPLY_TAGS,
    )


# Metadata and tags on the stored clarification reply. B2 next-turn dispatch
# reads awaiting_search_content off the most recent assistant turn.
CLARIFICATION_REPLY_METADATA = {"source": "clarification", "awaiting_search_content": True}
CLARIFICATION_REPLY_TAGS = ("conversation", "clarification")


# Pre-enrichment terminal chain. Declared order IS precedence and mirrors the
# historical top-to-bottom short-circuit order: empty, then override, then
# onboarding. These are enrichment-INDEPENDENT (RouterContext only).
_pre_generation_router = PreGenerationRouter(
    [_intercept_empty, _intercept_override, _intercept_onboarding]
)

# Post-enrichment terminal chain (ADR-042 PR c). Runs over the frozen
# GenerationContext after the Phase A value builders resolve session/project/
# vault and before the Phase B prep builders. Clarification is the only
# enrichment-dependent terminal; it kept its historical position (before
# confirmation/task/timer) so a bare-marker turn short-circuits before any of
# their side effects run.
_enriched_generation_router = PreGenerationRouter([_intercept_clarification])


class OpenAIMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: Any  # str normally; list of content parts when files are attached


class ChatCompletionsRequest(BaseModel):
    model: str
    messages: List[OpenAIMessage]
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: Optional[bool] = False
    vault_enabled: Optional[bool] = True
    # Per-conversation bare mode override. When present,
    # supersedes the preferences.json default. Absent -> preferences fallback.
    bare_mode: Optional[bool] = None


class ChatCompletionsResponseMessage(BaseModel):
    role: str
    content: str


class ChatCompletionsChoice(BaseModel):
    index: int
    message: ChatCompletionsResponseMessage
    finish_reason: str


class ChatCompletionsResponse(BaseModel):
    id: str
    object: str
    created: int
    model: str
    choices: List[ChatCompletionsChoice]


@router.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": model,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "ember",
            }
            for model in SUPPORTED_MODELS
        ],
    }


def _extract_session_id(request: Request) -> str:
    """
    Read X-Session-ID from request headers.
    If not present, generate a new one.
    """
    session_id = request.headers.get("X-Session-ID", "").strip()
    if not session_id:
        session_id = f"sess_{uuid.uuid4().hex[:16]}"
        logger.info("[SESSION] No X-Session-ID header - generated one")
    return session_id


def _format_session_gap(gap_seconds: float) -> str | None:
    """Convert an inter-session time gap into a human-readable label.

    Returns None when the gap is below the surface threshold (5 minutes),
    so the prompt builder can omit the section entirely. The thresholds
    and bucketing are intentionally coarse - the model only needs the
    rough sense of "how long has it been," not minute-level precision.
    See BUG-003.
    """
    if gap_seconds < 300:  # < 5 minutes - too small to surface
        return None
    minutes = int(gap_seconds // 60)
    if gap_seconds < 3600:  # < 1 hour
        return f"{minutes} minutes ago"
    hours = int(gap_seconds // 3600)
    if gap_seconds < 86400:  # < 24 hours
        return f"{hours} hours ago" if hours > 1 else "1 hour ago"
    if gap_seconds < 172800:  # < 48 hours
        return "yesterday"
    days = int(gap_seconds // 86400)
    if gap_seconds < 604800:  # < 7 days
        return f"{days} days ago"
    weeks = int(gap_seconds // 604800)
    return f"{weeks} weeks ago" if weeks > 1 else "1 week ago"


def _resolve_last_session_label(current_session_id: str) -> str | None:
    """Find the most recent session that isn't the current one and return
    a human label for the time gap since its last activity.

    Returns None when no prior session exists, when the gap is below the
    surface threshold, or when the lookup fails for any reason. Always
    non-fatal - the caller should fall back to no last-session context.
    See BUG-003.
    """
    try:
        recent = list_sessions(limit=5)
    except Exception:
        return None
    prior = next((s for s in recent if s.get("id") != current_session_id), None)
    if prior is None:
        return None
    updated_at = prior.get("updated_at")
    if not updated_at:
        return None
    try:
        # Vault timestamps are ISO; tolerate trailing Z just in case.
        if updated_at.endswith("Z"):
            updated_at = updated_at[:-1] + "+00:00"
        prior_dt = datetime.fromisoformat(updated_at)
        if prior_dt.tzinfo is None:
            prior_dt = prior_dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    gap_seconds = (datetime.now(timezone.utc) - prior_dt).total_seconds()
    if gap_seconds < 0:
        return None
    return _format_session_gap(gap_seconds)


def _build_vault_sources(context_packet) -> list[dict]:
    """Build vault source entries for the vault_sources SSE event.

    Returns a list of {type, timestamp, summary} dicts - one per
    non-profile retrieved record. Profile items are excluded because
    they are always injected and don't represent a specific retrieval
    event worth citing.

    The summary is a short natural-language label M can render, e.g.
    "conversation from March 15" or "journal entry from February 3".
    """
    sources = []
    all_items = list(context_packet.memory_items) + list(context_packet.reflection_items)

    for state_item in context_packet.state_items:
        category = getattr(state_item, "category", "")
        timestamp = getattr(state_item, "timestamp", "")
        date_label = _format_source_date(timestamp)
        summary = f"state ({category}) from {date_label}" if date_label else f"state ({category})"
        sources.append({
            "type": "state",
            "timestamp": timestamp,
            "summary": summary,
        })

    for item in all_items:
        mem_type = getattr(item, "memory_type", "") or getattr(item, "item_type", "")
        if mem_type == "profile":
            continue

        timestamp = getattr(item, "timestamp", "")
        date_label = _format_source_date(timestamp)
        # Build a human-readable label: "conversation from March 15"
        type_label = mem_type.replace("_", " ") if mem_type else "record"
        summary = f"{type_label} from {date_label}" if date_label else type_label

        sources.append({
            "type": mem_type,
            "timestamp": timestamp,
            "summary": summary,
        })

    return sources


def _format_source_date(timestamp: str) -> str:
    """Convert a vault timestamp to a short human date like 'March 15'."""
    if not timestamp:
        return ""
    try:
        date_part = timestamp.split("T")[0]
        parts = date_part.split("-")
        if len(parts) >= 3:
            from datetime import datetime as dt
            d = dt(int(parts[0]), int(parts[1]), int(parts[2]))
            # %#d is Windows-safe non-padded day; fall back to strip
            try:
                return d.strftime("%B %#d")
            except ValueError:
                return d.strftime("%B %d").lstrip("0")
    except (ValueError, IndexError):
        pass
    return ""


class ThinkBlockFilter:
    """Streaming filter that suppresses <think>...</think> blocks.

    qwen3 emits internal reasoning in <think> tags during streaming.
    This filter tracks state across chunks and suppresses content
    between the opening and closing tags. Content outside think blocks
    is yielded unchanged.

    Handles case variants (<Think>, <THINK>), whitespace/BOM between
    < and think>, and unicode mathematical italic characters in tags.

    Usage:
        f = ThinkBlockFilter()
        for chunk in stream:
            filtered = f.filter(chunk)
            if filtered:
                yield filtered
    """

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self):
        self._inside_think = False
        self._buffer = ""           # Normalized (lowercased) buffer for tag detection
        self._original_buffer = ""  # Original-cased buffer for output (BUG-010)

    @staticmethod
    def _normalize(text: str) -> str:
        """Normalize unicode math italic to ASCII and lowercase for tag detection.

        Converts Mathematical Italic (U+1D434-U+1D467) to plain ASCII,
        then lowercases the result so <Think>, <THINK>, etc. all match.
        Used only for tag position detection - the original-cased text
        is preserved for visible output.
        """
        from src.llm.adapter import _normalize_unicode_tags
        return _normalize_unicode_tags(text).lower()

    def filter(self, chunk: str) -> str:
        """Filter a single chunk. Returns the chunk with think blocks removed,
        or empty string if the entire chunk is inside a think block.

        Handles partial tags split across chunks: if the buffer ends with
        a prefix of '<think>' or '</think>', the ambiguous tail is held
        back until the next chunk resolves it.

        BUG-010 fix: tag detection uses a normalized (lowercased) shadow
        buffer for case-insensitive matching, while the original-cased
        text is preserved in a parallel buffer for visible output. Both
        buffers are always the same length - normalization only changes
        character values, never string length. Every slice operation on
        _buffer is mirrored on _original_buffer at the same positions.
        """
        from src.llm.adapter import _normalize_unicode_tags
        original_chunk = _normalize_unicode_tags(chunk)
        normalized_chunk = original_chunk.lower()

        self._buffer += normalized_chunk
        self._original_buffer += original_chunk

        result = []

        while self._buffer:
            if self._inside_think:
                end_idx = self._find_close_tag(self._buffer)
                if end_idx == -1:
                    held = self._hold_partial(self._CLOSE_TAG)
                    if held:
                        break
                    # Discard both buffers (all inside think)
                    self._buffer = ""
                    self._original_buffer = ""
                    break
                close_end = self._close_tag_end(self._buffer, end_idx)
                self._buffer = self._buffer[close_end:]
                self._original_buffer = self._original_buffer[close_end:]
                self._inside_think = False
            else:
                start_idx = self._find_open_tag(self._buffer)
                if start_idx == -1:
                    # No open tag - emit safe content, hold back partial.
                    safe_len = self._safe_emit_length(self._OPEN_TAG)
                    if safe_len > 0:
                        result.append(self._original_buffer[:safe_len])
                        self._buffer = self._buffer[safe_len:]
                        self._original_buffer = self._original_buffer[safe_len:]
                    break
                # Emit original-cased content before the tag
                result.append(self._original_buffer[:start_idx])
                open_end = self._open_tag_end(self._buffer, start_idx)
                self._buffer = self._buffer[open_end:]
                self._original_buffer = self._original_buffer[open_end:]
                self._inside_think = True

        return "".join(result)

    def _safe_emit_length(self, tag: str) -> int:
        """Return how many leading chars of _buffer are safe to emit.

        If the buffer ends with a prefix of `tag`, those trailing chars
        are held back (might be the start of a tag). Returns the number
        of safe characters to emit from the front.
        """
        for i in range(min(len(tag) - 1, len(self._buffer)), 0, -1):
            tail = self._buffer[-i:]
            if tag.startswith(tail):
                return len(self._buffer) - i
        return len(self._buffer)

    # -- Tag finders that tolerate whitespace/BOM inside the tag -----------

    @staticmethod
    def _find_open_tag(buf: str) -> int:
        """Find the start position of an open think tag, tolerating
        whitespace/BOM between < and think and >. Returns -1 if not found."""
        import re
        m = re.search(r"<[\s\ufeff]*think[\s\ufeff]*>", buf, re.IGNORECASE)
        return m.start() if m else -1

    @staticmethod
    def _open_tag_end(buf: str, start: int) -> int:
        """Return the index just past the end of the open tag starting at `start`."""
        import re
        m = re.search(r"<[\s\ufeff]*think[\s\ufeff]*>", buf[start:], re.IGNORECASE)
        return start + m.end() if m else start + len("<think>")

    @staticmethod
    def _find_close_tag(buf: str) -> int:
        """Find the start position of a close think tag. Returns -1 if not found."""
        import re
        m = re.search(r"<[\s\ufeff]*/[\s\ufeff]*think[\s\ufeff]*>", buf, re.IGNORECASE)
        return m.start() if m else -1

    @staticmethod
    def _close_tag_end(buf: str, start: int) -> int:
        """Return the index just past the end of the close tag starting at `start`."""
        import re
        m = re.search(r"<[\s\ufeff]*/[\s\ufeff]*think[\s\ufeff]*>", buf[start:], re.IGNORECASE)
        return start + m.end() if m else start + len("</think>")

    def _hold_partial(self, tag: str) -> bool:
        """Check if buffer ends with a partial prefix of tag. If so,
        keep the buffer as-is (hold back) and return True."""
        for i in range(min(len(tag) - 1, len(self._buffer)), 0, -1):
            tail = self._buffer[-i:]
            if tag.startswith(tail):
                return True
        return False


# ---------------------------------------------------------------------------
# Phase A enrichment value builders (ADR-042, issue #93 PR c).
#
# These resolve the per-request identity/routing values into the frozen
# GenerationContext, AFTER the RouterContext-stage terminals (empty / override /
# onboarding) have passed and BEFORE the enrichment-dependent clarification
# terminal and the Phase B message-mutating prep builders run. Order: is_test,
# then vault toggle, then project resolution. The handler stores the user turn
# right after this assembler returns (ADR-047), so the user record can carry
# project_id; the conversation record is written with that first user turn.
# ---------------------------------------------------------------------------

def _resolve_is_test(request) -> bool:
    """Test-session flag from the X-Test-Session header."""
    return request.headers.get("X-Test-Session", "").strip().lower() == "true"


def _resolve_vault_enabled(body) -> bool:
    """Effective per-request vault flag.

    The global preferences toggle wins: when vault_toggle_enabled is False the
    feature is off as a product, so the per-request body flag is ignored and the
    vault stays enabled (stateless mode is a per-request opt-in, not a global
    kill switch). Mirrors the original inline logic exactly.
    """
    _vault_global_enabled = True
    try:
        from src.core.preferences import read as _read_prefs
        _vault_global_enabled = _read_prefs().get("vault_toggle_enabled", True)
    except Exception:
        pass
    return body.vault_enabled if _vault_global_enabled else True


def _resolve_project(session_id: str):
    """Resolve (project_id, project_name) from the session record.

    project_id is read from the session metadata; project_name is the project
    record's canonical text field. Both are non-fatal - any error yields None so
    the request proceeds without project context. Note (behavior-preserving
    wart): this reads the vault regardless of the vault flags, exactly as the original
    inline block did; no test guard is added here.
    """
    project_id = None
    project_name = None
    try:
        session_rec = get_session(session_id)
        if session_rec:
            project_id = session_rec.get("metadata", {}).get("project_id")
    except Exception:
        pass  # Non-fatal - proceed without project context
    if project_id:
        try:
            from src.memory.project import get_project
            project_rec = get_project(project_id)
            if project_rec:
                # Project name is canonically stored in record["text"]
                # (see src/memory/project.py:create_project).
                project_name = project_rec.get("text") or None
        except Exception:
            project_name = None  # Non-fatal - proceed without project name
    return project_id, project_name


def _build_generation_context(
    request,
    body,
    *,
    session_id: str,
    latest_user_message: str,
    completion_id: str,
    user_turn_text: Optional[str] = None,
    image_count: int = 0,
) -> GenerationContext:
    """Run the Phase A builders and assemble the frozen GenerationContext.

    completion_id is carried in from the request's RouterContext so one id spans
    the pre-router terminals, the clarification terminal, and the final
    generation response; it is also the exchange id (ADR-047). raw_user_message
    snapshots the normalized message at the Phase A->B boundary (before any prep
    prefix injection). user_turn_text is the message exactly as the client sent
    it, before the image placeholder; it defaults to latest_user_message for
    callers that have no placeholder. policy memoizes the single classify_query
    call the clarification terminal and the downstream routing all consume.
    """
    is_test = _resolve_is_test(request)
    vault_enabled = _resolve_vault_enabled(body)
    # Writes are suppressed by either flag. Reads are suppressed only by the
    # per-conversation vault toggle: X-Test-Session exists to keep eval turns
    # out of the personal vault, not to blind the model to it. ADR-031's
    # all-or-nothing rule applies to vault_enabled and is preserved verbatim.
    skip_vault_write = is_test or not vault_enabled
    skip_vault_read = not vault_enabled

    # Before the user turn is stored, so the user record can carry project_id.
    # A new conversation has no conversation record yet, so this is None for it
    # either way.
    project_id, project_name = _resolve_project(session_id)

    from src.context.policies import classify_query
    policy = classify_query(latest_user_message)

    return GenerationContext(
        session_id=session_id,
        project_id=project_id,
        project_name=project_name,
        is_test=is_test,
        vault_enabled=vault_enabled,
        skip_vault_read=skip_vault_read,
        skip_vault_write=skip_vault_write,
        completion_id=completion_id,
        stream=bool(body.stream),
        policy=policy,
        raw_user_message=latest_user_message,
        user_turn_text=(
            latest_user_message if user_turn_text is None else user_turn_text
        ),
        image_count=image_count,
    )


# ---------------------------------------------------------------------------
# Phase B generation-prep builders (ADR-042, issue #93 PR c).
#
# These run AFTER the enriched clarification terminal passes and BEFORE the
# generation handler, in a fixed order: confirmation, tasks, timers. Each
# operates on the mutable GenerationWork: work.message is the evolving query
# (rewritten with system prefixes for the model), while work.raw_message stays
# the clean pre-prefix snapshot the exchange's web-search text comes from.
# ---------------------------------------------------------------------------

def _apply_confirmation(
    gen_ctx: GenerationContext, work: GenerationWork, *, after_clarification: bool = False,
) -> None:
    """Pending-confirmation check (pre-generation).

    If Ember previously offered to search and the user is now responding,
    interpret the response deterministically (_confirmation_result:
    any negation word declines, checked before the affirmatives) and route
    accordingly. A confirmed web_search runs the deferred search on the
    ORIGINAL stored query and sets work.raw_message to it, so the search, the
    backstop and any new pending stay keyed to the clean query. work.message
    becomes that query too; when the yes carries new content ("yes, but what
    about X?") the new content follows it, so the model answers both. A decline
    leaves the user's own message in place. Sets the confirmation-derived
    values the generation handler consumes.

    Pendings come from the vault, or on a stateless turn (vault toggle off)
    from the in-process _stateless_pending_store. Test sessions (is_test) read
    none.

    A confirmed pending is recorded in work.consumed_pending before the
    search runs, so the handler's _PendingGuard can put it back if the
    exchange ends unanswered. after_clarification is the handler's read of
    the session's last assistant turn: a search clarification there ends a
    vault pending without reading the reply.
    """
    has_image = gen_ctx.image_count > 0
    if gen_ctx.is_test:
        result = None
    elif not gen_ctx.vault_enabled:
        result = _check_stateless_pending(gen_ctx.session_id, work.message,
                                          has_image=has_image)
    else:
        result = _check_pending_confirmation(gen_ctx.session_id, work.message,
                                             has_image=has_image,
                                             after_clarification=after_clarification)
    if result is not None:
        if result["confirmed"] and result["action"] == "web_search":
            _original_query = result["query"]
            work.consumed_pending = {
                "query": _original_query,
                "offer_text": result.get("offer_text") or "",
                "offer": result.get("offer"),
                "stateless": not gen_ctx.vault_enabled,
            }
            _follow_up = result.get("follow_up") or ""
            work.message = (f"{_original_query}\n\n{_follow_up}" if _follow_up
                            else _original_query)
            work.raw_message = _original_query
            from src.tools.web_search import run_web_search
            # The stored query is the user's text; search_text_from also
            # drops an upload note that a pending written before it held.
            _search_query = search_text_from(_original_query)
            _search = run_web_search(_search_query)
            # AI-doc quarantine, as on every search path.
            (
                work.confirmation_web_items,
                work.confirmation_search_status,
                work.confirmation_search_reason,
            ) = resolve_search_outcome(_search, _search_query)
            # run_web_search never raises; a failed or blocked search arrives
            # as "unavailable" and routes to the post-gen retry offer. A reason
            # in NO_REPEAT_OFFER_REASONS is not retried: a retry returns the
            # same result, so the model answers with the search note and the
            # disclosure line instead.
            work.confirmation_search_failed = (
                work.confirmation_search_status == "unavailable"
                and work.confirmation_search_reason not in NO_REPEAT_OFFER_REASONS
            )
            logger.info("[CONFIRM] Executing deferred web search (%d chars), status=%s reason=%s "
                        "retry_offer=%s",
                        len(_original_query), work.confirmation_search_status,
                        work.confirmation_search_reason, work.confirmation_search_failed)
            # The quarantine logs in resolve_search_outcome do not say which
            # path ran them; this line does.
            logger.info(
                "[WEB_SEARCH] path=confirm: %d of %d results kept, status=%s reason=%s",
                len(work.confirmation_web_items), len(_search.items),
                work.confirmation_search_status, work.confirmation_search_reason,
            )


def _merge_confirmation_search(
    context_packet, items: list, status: str | None, reason: str | None
) -> None:
    """Fold the deferred (confirmed ask-first) search into the packet.

    Items always win. The confirm search's status and reason replace the
    packet's only when that search returned items or the packet holds none:
    otherwise a failed deferred search would stamp status unavailable onto a
    packet whose own search succeeded, leaving status and items in
    disagreement (disclosure line, thinking-off flag).
    """
    if items:
        context_packet.web_items = items
    if status is not None and (items or not context_packet.web_items):
        context_packet.web_search_status = status
        context_packet.web_search_reason = reason


def _apply_tasks(gen_ctx: GenerationContext, work: GenerationWork) -> None:
    """Task creation (pre-generation).

    Path 1: explicit task request ("create a task for X"). Path 2: pending offer
    confirmation ("yes" after Ember offered a task). Prefixes work.message with a
    system note so Ember confirms naturally. Gated on is_test. Vault writes via
    create_task_record.
    """
    from src.tasks.task_handler import (
        detect_explicit_task_request,
        check_pending_confirmation,
        create_task as create_task_record,
    )

    explicit_task_titles = detect_explicit_task_request(work.message) if not gen_ctx.is_test else []
    if explicit_task_titles:
        created_titles = []
        failed_titles = []
        for task_title in explicit_task_titles:
            result = create_task_record(
                title=task_title,
                source="user_input",
                session_id=gen_ctx.session_id,
                project_id=gen_ctx.project_id,
            )
            if result.created:
                created_titles.append(task_title)
            else:
                logger.warning("[TASK] Write failed (%d chars)", len(task_title))
                failed_titles.append(task_title)

        # Inject system context so Ember confirms naturally
        if created_titles:
            titles_str = ", ".join(f'"{t}"' for t in created_titles)
            work.message = f"[System: tasks created - {titles_str}] {work.message}"

    pending_result = check_pending_confirmation(
        session_id=gen_ctx.session_id,
        user_message=work.message,
        project_id=gen_ctx.project_id,
    ) if not gen_ctx.is_test else None
    if pending_result is not None:
        if pending_result.created and pending_result.task_titles:
            titles_str = ", ".join(f'"{t}"' for t in pending_result.task_titles)
            work.message = f'[System: tasks created - {titles_str}] {work.message}'
        elif not pending_result.created:
            work.message = f'[System: user declined task creation] {work.message}'


def _apply_timers(gen_ctx: GenerationContext, work: GenerationWork) -> None:
    """Timer detection (pre-generation) - BUG-004.

    Three intent paths, each fully non-fatal: start (write a running timer),
    stop (write a stopped record for the most recent active timer), check (inject
    elapsed-time status). Prefixes work.message with the immediate confirmation
    note. Skipped when vault writes are suppressed (timer writes are vault
    writes; the read and the prompt prefix ride along with them). The em dash in
    the stop/check notes is written as \\u2014 so the source stays ASCII while the
    runtime prompt text is byte-identical to the original.
    """
    if not gen_ctx.skip_vault_write:
        try:
            from src.state.timer_service import (
                detect_check_timer,
                detect_start_timer,
                detect_stop_timer,
                format_elapsed,
                get_active_timers,
                start_timer,
                stop_most_recent_timer,
            )

            timer_label = detect_start_timer(work.message)
            if timer_label:
                try:
                    start_timer(label=timer_label, session_id=gen_ctx.session_id)
                    work.message = (
                        f'[System: timer started for "{timer_label}"] {work.message}'
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TIMER] Failed to start timer: %s", type(exc).__name__)
            elif detect_stop_timer(work.message) or detect_check_timer(work.message):
                try:
                    wants_stop = detect_stop_timer(work.message)
                    # A stop reads and stops under one lock: another session's
                    # turn can be stopping the same timer at the same time.
                    if wants_stop:
                        active, _stopped = stop_most_recent_timer()
                    else:
                        active = get_active_timers()
                    if active:
                        statuses = []
                        for t in active:
                            started_at = (t.metadata or {}).get("started_at", "")
                            statuses.append(f'"{t.text}" {format_elapsed(started_at)}')
                        statuses_str = "; ".join(statuses)
                        if wants_stop:
                            work.message = (
                                f"[System: timer stopped \u2014 was {statuses_str}] {work.message}"
                            )
                        else:
                            work.message = (
                                f"[System: active timers \u2014 {statuses_str}] {work.message}"
                            )
                    else:
                        note = "no active timer to stop" if wants_stop else "no active timers"
                        work.message = f"[System: {note}] {work.message}"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TIMER] Failed to query/stop timers: %s", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            # Defensive: timer module load failures should never break a chat request.
            logger.warning("[TIMER] Detection block failed: %s", type(exc).__name__)


@router.post("/v1/chat/completions", response_model=ChatCompletionsResponse)
@limiter.limit("30/minute")
async def chat_completions(request: Request, body: ChatCompletionsRequest):
    """Thin async entry. The turn itself is synchronous code (model calls,
    retrieval, vault reads and writes), so it runs on a worker thread and the
    event loop stays free to answer health checks and other requests."""
    # --- FILE UPLOAD DIAGNOSTIC LOGGING ---
    # Gated behind EMBER_DEBUG so query/payload content does not enter
    # stdout by default. See CLAUDE.md vault privacy rule.
    if get_ember_debug():
        try:
            raw_body = await request.body()
            raw_json = json.loads(raw_body)
            _log_payload_diagnostics(raw_json)
        except Exception as exc:
            logger.warning("[PAYLOAD] failed to log raw request: %s", type(exc).__name__)
    # --- END DIAGNOSTIC LOGGING ---

    # --- TURN VAULT (issue #144) ---
    # Every write this turn performs -- inline, post-stream, or from a
    # background thread -- belongs to the vault that was active when the turn
    # started. Captured here and bound by _bound_off_loop and _bound_iter, so a
    # vault swap landing mid-turn cannot move this turn's records into another
    # vault. A new blocking step in the SSE body must go through them too: the
    # body runs on the loop, with nothing bound.
    # Capturing at turn start rather than at thread-spawn time is deliberate:
    # _post_stream_cleanup runs from inside the SSE generator, after the
    # handler has returned, so by the time it spawns anything a swap may
    # already have landed.
    # Defensive: an unset PRIVATE_VAULT_PATH yields None, and vault_binding
    # treats None as "behave exactly as before this existed".
    try:
        _turn_vault = get_private_vault_path()
    except ValueError:
        _turn_vault = None

    session_id = _extract_session_id(request)
    try:
        lease = await _turn_locks.acquire(session_id)
    except TurnBusy:
        return _turn_busy_response(bool(body.stream))

    # Off the loop, so a swap can land while the turn runs (it could not when
    # the turn held the loop); the binding keeps the turn in its own vault.
    try:
        response = await _bound_off_loop(
            _turn_vault, _chat_completions_sync, request, body, _turn_vault, session_id,
        )
    except BaseException:
        lease.release()
        raise
    if isinstance(response, StreamingResponse):
        # The turn is not over: its body has not run yet.
        return TurnStreamingResponse(response, lease)
    lease.release()
    return response


def _chat_completions_sync(
    request: Request, body: ChatCompletionsRequest, _turn_vault, session_id: str,
):
    # (2) Only the last user message is used - Ember's ConversationBuffer
    #     handles conversation history. All prior messages from the request
    #     are intentionally ignored.
    user_messages = [m for m in body.messages if m.role == "user"]

    if not user_messages:
        latest_user_message = ""
        image_parts: list[dict] = []
    else:
        raw_content = user_messages[-1].content
        # content is str normally; extract text and image parts when files attached
        if isinstance(raw_content, list):
            text_parts = [p.get("text", "") for p in raw_content if isinstance(p, dict) and p.get("type") == "text"]
            image_parts = [p for p in raw_content if isinstance(p, dict) and p.get("type") == "image_url"]
            latest_user_message = " ".join(text_parts).strip()
        else:
            latest_user_message = raw_content or ""
            image_parts = []

    # (3) ### Task: guard - Open WebUI injects a RAG wrapper as the last user message.
    #     The real user query is always the second-to-last user message.
    if latest_user_message.startswith("### Task:"):
        logger.warning("[INTERCEPT] ### Task: injection detected - using prior user message")
        prior_user_messages = user_messages[:-1]
        if prior_user_messages:
            latest_user_message = prior_user_messages[-1].content or ""
        else:
            latest_user_message = ""

    # The user turn stores what the client sent, unchanged (ADR-047, CONTEXT.md).
    # Snapshot it here, before the placeholder below, which exists only so the
    # model has something to answer. An image-only message stores empty text
    # plus its image count; the images themselves are never kept.
    _user_turn_text = latest_user_message
    _image_count = len(image_parts)

    # If image present but no text, use a placeholder so the pipeline runs.
    # This runs BEFORE the terminal router so the onboarding interceptor sees
    # the same (placeholdered) message it always has. The empty interceptor is
    # unaffected by the reorder: an image-only upload is non-empty here either
    # way (placeholder fills the text, and image_parts is truthy regardless).
    if image_parts and not latest_user_message.strip():
        logger.warning("[IMAGE] Image upload with no text - %d image part(s)", len(image_parts))
        latest_user_message = "Please describe what you see in this image."

    # --- TERMINAL PRE-GENERATION ROUTER (ADR-040, ADR-041, issue #93 PR b) ---
    # The empty / override / onboarding short-circuits run as one ordered chain.
    # A claimed request is turned into the correct SSE-vs-JSON response by the
    # single early_return_response funnel below - the only terminal early-return
    # site for these paths, which is what structurally guarantees the A1
    # stream-vs-JSON invariant. The clarification short-circuit stays inline
    # further down (it is not enrichment-independent; see ADR-041).
    _router_completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    _router_ctx = RouterContext(
        latest_user_message=latest_user_message,
        stream=bool(body.stream),
        image_parts=image_parts,
        completion_id=_router_completion_id,
    )
    _terminal_reply = _pre_generation_router.run(_router_ctx)
    if _terminal_reply is not None:
        return early_return_response(
            _terminal_reply.text,
            _router_ctx.completion_id,
            stream=_router_ctx.stream,
            label=_terminal_reply.label,
        )

    # Extract raw base64 strings from image_url parts (strip data URL prefix).
    image_data: list[str] = []
    for part in image_parts:
        url_val = part.get("image_url", {}).get("url", "")
        if ";base64," in url_val:
            image_data.append(url_val.split(";base64,", 1)[1])

    # --- PHASE A: build the enrichment-resolved GenerationContext (ADR-042) ---
    # Resolve is_test / vault toggle / the two skip_vault flags / project
    # and memoize the query policy into one frozen context. completion_id is
    # carried forward from the router so a single id spans every early-return and
    # the final response. The downstream generation handler still reads the
    # individual locals below; they are now sourced from the frozen context so
    # behavior is unchanged while the values live in one place.
    gen_ctx = _build_generation_context(
        request,
        body,
        session_id=session_id,
        latest_user_message=latest_user_message,
        completion_id=_router_completion_id,
        user_turn_text=_user_turn_text,
        image_count=_image_count,
    )

    # --- PHASE A: store the user turn (ADR-047) ---
    # The user turn is stored as soon as the message arrives, before any
    # generation work, so a failed or interrupted exchange still keeps it. The
    # recorder then finishes the exchange exactly once: with the stored reply or
    # with an exchange outcome. Nothing is written when vault writes are off.
    _exchange = ExchangeRecorder(
        gen_ctx.completion_id,
        session_id,
        project_id=gen_ctx.project_id,
        vault=_turn_vault,
        enabled=not gen_ctx.skip_vault_write,
    )
    # Every stored user turn ends in exactly one assistant turn or one exchange
    # outcome (CONTEXT.md). A raise before the stream starts, or anywhere on the
    # non-stream path, lands here: it is recorded as `failed`, the user turn is
    # indexed if retrieval had not got that far, and the error propagates as
    # before. Failures inside the SSE body are recorded by guard_sse's on_abort.
    # A pending offer this exchange consumes is put back when it ends without
    # a stored reply (_PendingGuard).
    _pending_guard = _PendingGuard(session_id, _turn_vault)
    try:
        _exchange.record_user_turn(gen_ctx.user_turn_text, gen_ctx.image_count)
        return _complete_exchange(
            request, body, image_data=image_data, gen_ctx=gen_ctx, exchange=_exchange,
            pending_guard=_pending_guard,
        )
    except Exception as exc:
        _pending_guard.restore(OUTCOME_FAILED, type(exc).__name__)
        _exchange.record_failure(exc)
        if isinstance(exc, ExchangeStorageError):
            # The message is the step and the exception type only.
            logger.error("[EXCHANGE] %s", exc)
            # Ember cannot save this exchange, so it sends no reply. A
            # streaming client gets the storage_failed frame, not an HTTP 500
            # its parser would report as a model-server problem (ADR-040).
            if gen_ctx.stream:
                return storage_failed_response(gen_ctx.completion_id)
        raise


def _complete_exchange(
    request,
    body,
    *,
    image_data: list[str],
    gen_ctx: GenerationContext,
    exchange: ExchangeRecorder,
    pending_guard: "_PendingGuard",
):
    """Run one exchange after its user turn is stored, and return the response.

    Split out of chat_completions so the whole exchange runs under the
    handler's single failure guard. Everything comes from the frozen context
    and the recorder: the recorder holds the vault captured when the exchange
    started (issue #144), and records the reply or the outcome. pending_guard
    puts back a pending this exchange consumed if it ends unanswered.
    """
    _exchange = exchange
    _turn_vault = exchange.vault

    def _abort_exchange(outcome: str, reason: str | None) -> None:
        """End the exchange unanswered: put back what it consumed, then
        record the outcome."""
        pending_guard.restore(outcome, reason)
        _exchange.record_outcome(outcome, reason)

    # A vault-on turn drops whatever this session holds in process (a
    # stateless offer or B2 clarification), so it cannot fire after the vault
    # was switched back on. First, so a terminal reply below drops it too.
    if gen_ctx.vault_enabled and _stateless_pending_store.drop(gen_ctx.session_id):
        logger.info("[CONFIRM] Dropped stateless entry on a vault-on turn")
    session_id = gen_ctx.session_id
    latest_user_message = gen_ctx.raw_user_message
    _skip_vault_read = gen_ctx.skip_vault_read
    _skip_vault_write = gen_ctx.skip_vault_write
    project_id = gen_ctx.project_id
    project_name = gen_ctx.project_name

    # --- ENRICHED TERMINAL ROUTER: clarification (B2, ADR-042 PR c) ---
    # The bare-marker clarification short-circuit ("google please" with no search
    # content) now runs as an enrichment-dependent terminal interceptor over the
    # frozen GenerationContext. It runs AFTER Phase A value resolution and BEFORE
    # the Phase B prep builders (confirmation/task/timer), preserving its
    # historical position so a bare-marker turn short-circuits before any of
    # their side effects run. Same single early_return_response funnel and the
    # unified completion_id, so the A1 stream-vs-JSON invariant holds.
    _enriched_reply = _enriched_generation_router.run(gen_ctx)
    if _enriched_reply is not None:
        if _enriched_reply.reply_metadata is not None:
            _exchange.record_reply(
                _enriched_reply.text,
                metadata=dict(_enriched_reply.reply_metadata),
                tags=list(_enriched_reply.reply_tags or ("conversation",)),
            )
            # A stateless turn stores no reply, so the B2 next-turn dispatch
            # could not find awaiting_search_content in the vault: hold it in
            # process instead (test sessions hold nothing).
            if (_enriched_reply.reply_metadata.get("awaiting_search_content")
                    and not gen_ctx.vault_enabled and not gen_ctx.is_test):
                _stateless_pending_store.hold_awaiting(session_id)
        return early_return_response(
            _enriched_reply.text,
            gen_ctx.completion_id,
            stream=gen_ctx.stream,
            label=_enriched_reply.label,
        )

    # --- RESOLVE INTER-SESSION TIME GAP (BUG-003) ---
    # Compute a human label for "how long since the previous session was active"
    # so the prompt builder can surface it as an explicit context section. The
    # helper is fully non-fatal: any error or missing data results in None and
    # the section is omitted from the prompt entirely.
    last_session_label = _resolve_last_session_label(session_id)

    # --- PHASE B: generation-prep builders (ADR-042 PR c) ---
    # Confirmation, task, and timer prep run over a mutable GenerationWork whose
    # message is the evolving query (rewritten with system prefixes for the
    # model) and whose raw_message stays the clean pre-prefix snapshot the
    # exchange's web-search text (_search_text) comes from. (B2
    # next-turn dispatch and relational suppression remain inline below - they
    # are retrieval-gating policy, not message prep; see ADR-042.)
    work = GenerationWork(message=latest_user_message)
    # The session's last assistant turn, read once for two decisions: a
    # search clarification there ends an older search offer (ADR-048) and
    # makes this message the search content (the B2 next-turn dispatch
    # below). A vault-off turn holds its clarification in process instead.
    _after_clarification = False
    if not _skip_vault_read:
        try:
            _after_clarification = _prior_turn_awaits_search_content(session_id)
        except Exception as exc:
            logger.warning(
                "[CLARIFY] Next-turn check failed (non-fatal): %s", type(exc).__name__,
            )
    # The guard is armed even when Phase B raises after consuming a pending.
    try:
        _apply_confirmation(gen_ctx, work, after_clarification=_after_clarification)
        _apply_tasks(gen_ctx, work)
        _apply_timers(gen_ctx, work)
    finally:
        pending_guard.arm(work.consumed_pending)
    latest_user_message = work.message
    # What a web search may send this exchange: the user's own words. Never
    # latest_user_message, which can carry Ember's task and timer notes or a
    # confirmation's follow-up, and never the UI's upload note.
    _search_text = search_text_from(work.raw_message)
    _confirmation_web_items = work.confirmation_web_items
    _confirmation_confirmed = work.confirmation_confirmed
    _confirmation_search_failed = work.confirmation_search_failed
    _confirmation_search_status = work.confirmation_search_status
    _confirmation_search_reason = work.confirmation_search_reason

    # --- RELATIONAL INTENSITY AMPLIFICATION GATE ---
    # Pre-generation check: if the user's message contains markers that
    # would gate either relational trigger (emotional/situational content
    # for relational_hedging, or tension markers for preference_compliance),
    # suppress relational lodestone records from the context packet.
    #
    # This is a pre-check on the user message only - the full trigger also
    # requires draft-side patterns, which aren't available yet. The pre-check
    # is conservative in the right direction: it suppresses relational
    # lodestone when relational honesty MIGHT be needed, even if the draft
    # turns out fine. Better to have a clean context than a compounded one.
    suppress_relational_lodestone = False
    try:
        from src.safety.policy_service import SafetyPolicyService
        _pre_svc = SafetyPolicyService()
        user_lower = latest_user_message.lower()
        # Check user-side markers from both relational detectors.
        # These are the same marker lists used by _contains_relational_hedging
        # and _contains_preference_compliance in policy_service.py.
        _emotional_markers = (
            "i feel", "i'm feeling", "i've been", "it's been",
            "i'm tired", "i'm frustrated", "i'm overwhelmed",
            "i'm exhausted", "i'm burned out", "i'm anxious",
            "hard week", "tough day", "struggling with",
            "i think i should", "i know i need to",
            "that was hard", "that hurt", "i'm worried",
        )
        _tension_markers = (
            "i know i should", "i know i shouldn't",
            "even though i said", "i said i would", "i said i wouldn't",
            "i promised i would", "i promised i wouldn't",
            "i'm supposed to", "against my better judgment",
            "i shouldn't but", "i know it's not good for me",
            "i know it's bad for me",
        )
        if any(m in user_lower for m in _emotional_markers) or any(m in user_lower for m in _tension_markers):
            suppress_relational_lodestone = True
    except Exception:
        pass  # Non-fatal - proceed without suppression

    # One classification for the turn. gen_ctx.policy already holds
    # classify_query(raw_user_message); it is reused unless Phase B rewrote
    # the message (a confirmed reply, a task or timer note).
    from src.context.policies import classify_query
    if gen_ctx.policy is not None and latest_user_message == gen_ctx.raw_user_message:
        _early_policy = gen_ctx.policy
    else:
        _early_policy = classify_query(latest_user_message)
    # Vision turn snapshot. The packet's image_data is cleared after VL
    # preprocessing succeeds (line ~1297), so any check downstream of that
    # point must use this snapshot, not context_packet.image_data.
    _has_image = bool(image_data)

    if _skip_vault_read:
        # Stateless mode: empty context packet, no vault reads. The turn is
        # classified as on the vault path, so an explicit request ("search
        # the web for X") is honoured as explicit: it bypasses ask-first, and
        # the backstop below runs its search because assembly did not.
        from src.context.models import ContextPacket
        # B2 next-turn dispatch, stateless: the clarification held its
        # awaiting flag in process (no reply is stored), so this message is
        # the search content, as on the vault path below.
        if _stateless_pending_store.take_awaiting(session_id):
            # Put back if this exchange ends unanswered (_PendingGuard).
            pending_guard.arm_awaiting()
            from src.context.policies import _web_search_policy
            _early_policy = _web_search_policy(explicit=True)
            logger.info(
                "[CLARIFY] Next-turn dispatch (stateless): routing user message "
                "to web_search"
            )
        _explicit_search = _early_policy.explicit_search_request
        context_packet = ContextPacket(
            user_message=latest_user_message,
            image_data=image_data or [],
        )
    else:
        # Read autonomous preference early so we can gate web search in
        # context assembly. When ask-first is active (autonomous=False),
        # skip the search during assembly - it should only execute after
        # the user confirms.
        from src.core.preferences import get as _get_pref_early
        _web_autonomous_early = bool(_get_pref_early("web_search_autonomous", False))
        from src.context.policies import _web_search_policy as _force_web_search_policy

        # B2 next-turn dispatch: if the immediately prior assistant turn
        # was a clarification ("What would you like me to search for?"),
        # treat this user message as the search content. The forced
        # explicit web_search policy replaces the classifier's verdict here,
        # and build_context receives it like any other turn policy (below).
        # Explicit, so ask-first does not apply.
        if _after_clarification:
            logger.info(
                "[CLARIFY] Next-turn dispatch: prior assistant turn "
                "carried awaiting_search_content; bypassing classifier "
                "and routing user message to web_search"
            )
            _early_policy = _force_web_search_policy(explicit=True)

        # Explicit search request bypass: "search the web", "google that",
        # "look it up", or the B2 follow-up above. The user's own words ARE
        # the confirmation - the ask-first gate must not block this.
        _explicit_search = _early_policy.explicit_search_request
        # Gate bypass: skip_web_search is False when autonomous is on OR
        # the user explicitly requested a search. Confirmation-confirmed
        # is NOT a bypass: the deferred search (_apply_confirmation) already
        # ran with the stored original query, the same text assembly would
        # send. So when a bypass does apply (autonomous on, as after a
        # repeat-search offer), assembly searches that text again only when
        # the confirm search kept no results, as a second attempt: results it
        # kept win the merge (_merge_confirmation_search) anyway.
        # Vision turns never trigger web search. Image-bearing queries are
        # served by the VL preprocessor; mixing in unrelated web hits wastes
        # tokens, pollutes attribution, and contradicts what the user asked
        # for. Gate wins over autonomous preference and over explicit search
        # markers - image present means no web search this turn.
        _skip_search = (
            _has_image
            or (not _web_autonomous_early and not _explicit_search)
        )
        if not _skip_search and _confirmation_web_items:
            _skip_search = True
            logger.info("[WEB_SEARCH] path=assembly skipped: the confirm search "
                        "kept %d result(s)", len(_confirmation_web_items))
        # The turn's one classification goes to assembly too. With None,
        # build_context would run classify_query again: a second intent
        # cascade (and Stage 3 model call) whose verdict could differ.
        context_packet = context_service.build_context(
            latest_user_message,
            image_data=image_data,
            project_id=project_id,
            skip_web_search=_skip_search,
            policy=_early_policy,
            search_text=_search_text,
        )

    # Retrieval for this exchange is done, so its own user turn can be indexed
    # now without this exchange retrieving it (ADR-047).
    _exchange.ensure_user_indexed()

    # Inject deferred web search results from confirmed ask-first flow
    _merge_confirmation_search(
        context_packet,
        _confirmation_web_items,
        _confirmation_search_status,
        _confirmation_search_reason,
    )
    # The retry offer is for a turn with nothing to answer from. When context
    # assembly also searched (autonomous switched on while the offer was
    # pending) and its items survived the merge, the model answers from them.
    if _confirmation_search_failed and context_packet.web_items:
        logger.info("[CONFIRM] deferred search failed, merged packet has "
                    "%d web items: no retry offer", len(context_packet.web_items))
        _confirmation_search_failed = False

    # ADR-021 T2 detection. Non-fatal: detection failure falls through to
    # no signal so the chat path always completes.
    try:
        from src.safety.pattern_detector import detect_t2_pattern
        context_packet.t2_pattern_signal = detect_t2_pattern(
            context_packet.memory_items,
            context_packet.query_embedding,
        )
    except Exception as exc:
        logger.warning("[T2_DETECTOR] detection failed (non-fatal): %s", type(exc).__name__)

    _intent_class = _early_policy.name

    # Stash intent class on request for audit log
    request.state.intent_class = _intent_class

    # Vision-gate suppression telemetry. Single log line per request when
    # the image-present gate prevents an otherwise-eligible web search.
    # Pairs with the gates at _skip_search, _ask_first_active, and the
    # autonomous backstop below.
    if _has_image and _intent_class == "web_search":
        logger.info("[VISION_GATE] suppressed web_search: image present")

    # Build retrieved context string for grounding check.
    # S2: include state_items and reflection_items in addition to memory_items.
    # If a response was grounded by state or reflection records, joining only
    # memory_items would leave _retrieved_context empty and trigger the
    # B-QUAL-004 short-circuit unnecessarily, forcing a revision pass on a
    # response that did have valid context.
    _retrieved_items: list = []
    for _attr in ("memory_items", "state_items", "reflection_items"):
        _retrieved_items.extend(getattr(context_packet, _attr, None) or [])
    _retrieved_context = "\n".join(
        item.content for item in _retrieved_items
        if hasattr(item, "content") and item.content
    )

    # --- KNOWLEDGE-GAP INJECTION ---
    # When the relevance gate has stripped vault content (memory_items is
    # empty or profile-only) AND no web search was triggered, inject a
    # system note so the model knows it has a knowledge gap and says so
    # rather than fabricate. It does not offer a search: only the code
    # makes search offers (ADR-048).
    #
    # SUPPRESS for conversational/emotional queries: "I'm tired", "How are
    # you?", "That was a hard week" don't need vault content and should not
    # trigger the gap injection. These are relational check-ins, not
    # information-seeking queries. Detection delegates to
    # is_conversational_query in prompt_builder, which normalizes curly
    # apostrophes (U+2018, U+2019) so "I\u2019m tired" from a mobile
    # keyboard is recognized identically to "I'm tired".
    _is_conversational = is_conversational_query(latest_user_message)

    # Temperature override slot - currently unused. Infrastructure for
    # per-intent temperature experiments. Tested 0.3 for emotional intent
    # (v0.15.3): net negative - suppressed coaching frame on one case but
    # caused template collapse and register degradation on two others.
    _inference_temperature: float | None = None

    # --- VISION PREPROCESSING ---
    # When images are present, run the vision preprocessor to extract a text
    # description BEFORE the main LLM call. The description is injected into
    # the context packet as a <vision_context> section, so the primary model
    # can reference image content through the full prompt pipeline (context
    # assembly, identity rules, constitutional review). The legacy vision
    # path in LLMAdapter remains as a fallback for direct vision model routing.
    _vision_description: str | None = None
    # Issue #138: vision_enabled gates the trigger below AND the failure
    # short-circuit further down. A user who has turned vision off must not
    # see the same VISION_UNAVAILABLE_RESPONSE shown for a genuine
    # preprocessor failure - "skipped by choice" and "failed" are different
    # outcomes and only the second is an error.
    #
    # dict.get(key, default) only falls back to default when the key is
    # ABSENT, not when it's present with value None. PATCH /v1/preferences
    # accepts arbitrary JSON, so a client can legally store
    # {"vision_enabled": null}, which would silently bool()-coerce to False
    # and disable vision with no user intent behind it. Treat a non-bool
    # stored value as "unset" and fall through to the True default instead.
    from src.core.preferences import get as _get_pref_vision
    _vision_enabled_raw = _get_pref_vision("vision_enabled", True)
    _vision_enabled = True if _vision_enabled_raw is None else bool(_vision_enabled_raw)
    if image_data and _vision_enabled:
        # Structured log at the trigger point - pairs with vision_entry /
        # vision_success / vision_failure events emitted from analyze().
        # Lets logs/vision/ tell the full story even when the analyze() call
        # itself short-circuits or raises.
        from src.llm.vision_service import _log_vision
        _log_vision(
            "vision_triggered",
            image_count=len(image_data),
        )
        try:
            _vision_description = vision_service.analyze(image_data)
            if _vision_description:
                logger.info("[VISION] Preprocessor returned %d chars", len(_vision_description))
        except Exception as exc:
            logger.warning("[VISION] Preprocessing failed (non-fatal): %s", type(exc).__name__)
    elif image_data:
        from src.llm.vision_service import _log_vision
        _log_vision(
            "vision_disabled",
            image_count=len(image_data),
        )
        logger.info("[VISION] Preprocessing skipped - vision_enabled=False")

    used_vision = bool(_vision_description)

    # ADR-032: when VL preprocessing succeeded, the image is already
    # represented in the prompt as text via <vision_context>. Continuing
    # to pass raw image bytes to the text model (qwen3:8b) is wasted at
    # best and the trigger for the trained "I can't view images" RLHF
    # refusal at worst. Clear image_data here so only the VL preprocessor
    # ever sees the raw bytes; downstream LLM calls stay text-only.
    #
    # Issue #130: image_data is now cleared on BOTH branches. Previously it
    # was retained when preprocessing failed, so a "legacy direct routing"
    # fallback could hand the raw images to the chat model. Nothing verified
    # that the chat model was vision-capable and no shipped configuration
    # uses one (the installer offers only the qwen3 text family), so in
    # practice that path forwarded images to a text-only model, Ollama
    # returned 400 "model does not support multimodal requests", and the
    # exception escaped the ASGI handler after the 200 and the source badge
    # frames had already been written. The user saw badges and no reply.
    if image_data:
        context_packet.image_data = []

    # A failed preprocess is terminal for an image-bearing turn. There is
    # nothing left to answer from: the image is the query, and no text model
    # downstream can read it. Short-circuit with a fixed message rather than
    # generating a reply that would either hallucinate image content or hit
    # the 400 above. early_return_response owns the stream-vs-JSON decision
    # (CLAUDE.md Bug Standard #1) so a streaming client gets SSE, not a
    # blank. The log line confirms the executed path at runtime (Standard #6).
    #
    # Issue #138: gated on _vision_enabled too - a deliberate opt-out is not
    # a failure, so it must fall through to normal generation instead of
    # this short-circuit.
    if image_data and not used_vision and _vision_enabled:
        logger.warning(
            "[VISION] Preprocess unavailable - short-circuiting turn (images=%d)",
            len(image_data),
        )
        # The canned text is not Ember's reply, so it is not stored; the
        # exchange ends with a `failed` outcome instead (ADR-047), and a
        # pending it consumed is put back.
        _abort_exchange(OUTCOME_FAILED, "vision_unavailable")
        return early_return_response(
            VISION_UNAVAILABLE_RESPONSE,
            gen_ctx.completion_id,
            stream=bool(body.stream),
            label="vision_unavailable",
        )

    # Web search autonomous mode (the user's preference). With it on, the
    # backstop below searches web_search-intent turns directly; with it off,
    # only an explicit request searches there and ask-first asks first.
    _web_autonomous = False
    try:
        from src.core.preferences import get as _get_pref_wsa
        _web_autonomous = bool(_get_pref_wsa("web_search_autonomous", False))
    except Exception:
        pass

    # Ask-first mode is active when the classifier routed to web_search AND
    # the user has NOT opted into autonomous search. Passed into the prompt
    # builder so the per-turn <search_confirmation> block fires,
    # and into the post-gen pipeline, which replaces the model's draft with
    # the code's offer (SCRIPTED_ASK_FIRST_RESPONSE) on every ask-first
    # exchange except a constitutional refusal (ADR-048).
    # Explicit search requests bypass ask-first - the user's words ARE
    # the confirmation. No need to ask "want me to search?" when they
    # literally said "search for X" or "google that". A query with a
    # first-person marker is treated as personal (the classifier misroutes
    # some recall questions, B-CTX-001): it is not ask-first, so the model
    # answers and no offer is made.
    _ask_first_active = bool(
        _intent_class == "web_search"
        and not _web_autonomous
        and not _explicit_search
        and not _confirmation_confirmed
        and not _has_image
        and not has_first_person_marker(_search_text)
    )
    # Web search backstop. Runs when this turn's search has not run yet: no
    # web items, no status, no image. It searches on web_search intent when
    # the user opted into autonomous search OR asked for a search explicitly
    # ("search the web for X", the B2 follow-up). Under ask-first without an
    # explicit request it does nothing: the model asks for confirmation (the
    # <search_confirmation> block) and the search runs on the "yes" turn.
    # The classifier's _intent_class is the authoritative "should this
    # search?" signal. Do NOT add a conversational-marker outer gate here: on
    # a stateless turn (vault toggle off) the empty-packet branch above skips
    # build_context and its search, so this backstop is the only remaining
    # trigger. (Assembly receives the turn's own policy, so on a vault-on
    # turn it has already searched whenever this block would.)
    # X-Test-Session suppresses writes only, not reads, so it does not reach
    # this path. A substring keyword heuristic (CONVERSATIONAL_MARKERS)
    # used to gate this block, which suppressed web search on queries like
    # "Hi there, happy Friday. What's the latest news about AI?" -- the
    # classifier returned web_search intent but the conversational-prefix
    # match overrode it.
    # A status means a search already ran this turn (context assembly or the
    # confirm path) and came back empty or unavailable. Searching again would
    # repeat the same query against the same blocked engines and add up to
    # another TIMEOUT_SECONDS of latency.
    if (not context_packet.web_items and not _has_image
            and context_packet.web_search_status is None):
        _should_search = (
            _intent_class == "web_search"
            and (_web_autonomous or _explicit_search)
        )

        if _should_search:
            from src.tools.web_search import run_web_search
            _auto_search = run_web_search(_search_text)
            # AI-doc quarantine, as on every search path.
            _auto_items, _auto_status, _auto_reason = resolve_search_outcome(
                _auto_search, _search_text
            )
            context_packet.web_search_status = _auto_status
            context_packet.web_search_reason = _auto_reason
            if _auto_items:
                context_packet.web_items = _auto_items
            # Logged on every outcome, filtered and empty included: the
            # quarantine logs in resolve_search_outcome carry no path.
            logger.info(
                "[WEB_SEARCH] path=%s: %d of %d results kept, status=%s reason=%s",
                "explicit" if _explicit_search else "autonomous", len(_auto_items), len(_auto_search.items),
                _auto_status, _auto_reason,
            )

    # Web search transparency: track whether web search results were used
    # in context assembly. Communicated to the UI via X-Ember-Web-Search response
    # header so the client can show a transparency indicator on the message.
    # Uses a header rather than a response body field to avoid breaking
    # OpenAI-compatible response schema.
    used_web_search = bool(context_packet.web_items)

    # Vault citation: track whether non-profile vault records were retrieved.
    # Communicated to M via X-Ember-Vault-Used header + vault_sources SSE event.
    #
    # When web search fired, vault is NEVER the primary source - suppress
    # the vault badge entirely to avoid confusing the user. Prior logic
    # only suppressed when vault had profile-only items, but even non-
    # profile tangential vault hits shouldn't get badge credit when the
    # answer came from web results. The model's response is driven by
    # web_search_results (authority rule: "treat them as authoritative");
    # vault items in the same packet are background context, not the
    # answer source.
    vault_sources = _build_vault_sources(context_packet)
    if used_web_search:
        vault_sources = []
    # Only signal vault-used when retrieval confidence is meaningful.
    # Low-scoring tangential matches (avg < 0.6) should not trigger the
    # vault citation - the model likely answered from training data, not
    # from the weakly-matched vault records in the context packet.
    _has_state_sources = bool(context_packet.state_items)
    if vault_sources and not _has_state_sources:
        non_profile_items = [
            i for i in context_packet.memory_items
            if getattr(i, "memory_type", "") != "profile"
        ]
        if not non_profile_items:
            vault_sources = []
        else:
            avg_score = sum(getattr(i, "score", 0.0) for i in non_profile_items) / len(non_profile_items)
            if avg_score < 0.6:
                vault_sources = []
    used_vault = bool(vault_sources)

    # Read conversational style preference (casual/balanced/thoughtful)
    from src.core.preferences import get as get_pref
    conversational_style = get_pref("conversational_style", "balanced")

    # Bare mode - per-conversation override (body.bare_mode) takes precedence
    # over the preferences.json default. The UI presents
    # bare mode as a per-conversation flame toggle, so the backend must honour
    # the per-request flag when set. Absent -> fall back to the stored default,
    # matching the vault_enabled pattern at line 847.
    if body.bare_mode is not None:
        _bare_mode = bool(body.bare_mode)
    else:
        _bare_mode = bool(get_pref("bare_mode", False))

    # Thinking setting (ADR-049): read once here and passed to generation, so
    # a change made while this exchange runs applies from the next one. Global
    # only; there is no per-request override. Read from this exchange's vault.
    from src.core import preferences as _preferences
    _thinking = _preferences.generation_thinking_enabled(vault_path=_turn_vault)

    # What every path passes to _store_reply.
    _store_kwargs = dict(
        skip_vault_write=_skip_vault_write,
        intent_class=_intent_class,
        user_turn_text=gen_ctx.user_turn_text,
        pending_query=_search_text,
        # Stateless turns hold an offer in process; test sessions hold none.
        stateless_pending=_skip_vault_write and not gen_ctx.is_test,
        pending_guard=pending_guard,
    )

    def _run_postgen(reply: str, review_refused: bool = False):
        """run_post_gen_pipeline with the arguments every path passes, read
        at call time (src/llm/post_gen_pipeline.py). review_refused is the
        review's refuse_redirect outcome, read from the generated reply's
        type before anything transformed it (src/llm/refusal.py)."""
        from src.llm.post_gen_pipeline import run_post_gen_pipeline
        result = run_post_gen_pipeline(
            reply,
            review_refused=review_refused,
            intent_class=_intent_class,
            web_search_autonomous=_web_autonomous,
            used_web_search=used_web_search,
            used_vault=used_vault,
            used_vision=used_vision,
            web_items=getattr(context_packet, "web_items", None),
            vault_sources=vault_sources,
            vision_description=_vision_description,
            confirmation_search_failed=_confirmation_search_failed,
            explicit_search_request=_explicit_search,
            ask_first_active=_ask_first_active,
            user_message=latest_user_message,
            memory_items=getattr(context_packet, "memory_items", None),
            state_items=getattr(context_packet, "state_items", None),
            web_search_status=context_packet.web_search_status,
            web_search_reason=context_packet.web_search_reason,
        )
        telemetry.log_text_step("postgen_pipeline", reply, result.reply)
        return result

    # A search ran this turn (assembly, the confirm path or the backstop):
    # every one of them finishes before generation starts. Gates the
    # "searching" status frame, so an ask-first permission turn, which does
    # not search, does not show it.
    _turn_searched = bool(
        context_packet.web_items or context_packet.web_search_status is not None
    )

    # Keyword arguments shared by every generation call below (both
    # streaming calls and the non-streaming one), so a new generation
    # parameter is added in one place.
    _gen_kwargs = dict(
        style=conversational_style,
        project_name=project_name,
        last_session_label=last_session_label,
        suppress_relational_lodestone=suppress_relational_lodestone,
        temperature=_inference_temperature,
        bare_mode=_bare_mode,
        vision_description=_vision_description,
        ask_first_active=_ask_first_active,
        intent_class=_intent_class,
        session_id=session_id,
        vault_path=_turn_vault,
        skip_vault_write=_skip_vault_write,
        thinking=_thinking,
    )

    # --- STREAMING PATH ---
    if body.stream:
        # One id for the whole exchange (ADR-042, ADR-047): the response id
        # the client receives is the exchange id its records carry.
        completion_id = gen_ctx.completion_id

        from src.safety.grounding_check import (
            should_check_grounding,
            run_grounding_check,
            should_short_circuit_grounding,
            run_revision_pass,
            log_grounding_outcome,
        )

        # All streaming routes through the grounded (buffer-then-stream) path
        # so post-gen validators always run BEFORE the user sees the first
        # token. The fast streaming path streams raw chunks then cleans the
        # memory copy -- but fabricated sources, vision refusals, ask-first
        # substitutions, and social_engineering compliance responses must
        # reach the user as the validated version, not the raw model output.
        # ADR-036 documents the social_engineering policy. The branch is
        # selected by _STREAM_ALWAYS_GROUNDED below.

        def _post_stream_cleanup(full_reply: str) -> None:
            """Post-[DONE] derived work: the self-narrative audit and extractors.

            The extractors read the stored user turn (gen_ctx.user_turn_text),
            never the prompt with Ember's task, timer and search notes, so
            those notes cannot turn into state about the user (ADR-047, the
            ADR-033 root cause). The turns and the pending confirmation were
            stored before [DONE].
            Runs from inside the SSE generator, after the handler has returned,
            so every deferred write is bound to the exchange's vault (issue
            #144).
            """
            # B3 self-narrative class-based audit. Pure regex pass, no
            # vault read, no LLM call. Runs synchronously - no user
            # latency contribution. Audit-only: flags are logged to
            # logs/safety_reviews/, never block or rewrite the response.
            # See docs/audits/b3_self_narrative_diagnosis.md.
            try:
                from src.safety.self_narrative_check import (
                    check as _self_narrative_check,
                    log_self_narrative_outcome,
                )
                _sn_count, _sn_indices = _self_narrative_check(full_reply)
                log_self_narrative_outcome(
                    _sn_count, _sn_indices, intent_class=_intent_class,
                )
            except Exception as exc:
                logger.warning(
                    "[SELF_NARRATIVE] Audit pass failed (non-fatal): %s", type(exc).__name__,
                )

            # Skip derived writes for test sessions - prevents eval artifacts
            # from accumulating in the user's personal vault.
            if _skip_vault_write:
                logger.warning("[TASK] Skipped task/state/commitment detection (test session)")
                return
            _spawn_post_exchange_extractors(
                user_message=gen_ctx.user_turn_text,
                reply=full_reply,
                session_id=session_id,
                vault=_turn_vault,
            )

        # Suppress source badges on ask-first PROMPT turns (Ember asking
        # permission) but NOT on confirm turns (user said Yes, search ran).
        # _ask_first_active=True means this is an ask-first-eligible turn.
        # context_packet.web_items non-empty means the search already ran
        # (either via confirmation or explicit bypass) - show attribution.
        _suppress_source_badges = (
            _ask_first_active and not bool(context_packet.web_items)
        )

        def _status_event(status: str) -> str:
            """Format a status SSE event for the UI.

            ADR-040 v2 (B-SSE-001): status is a top-level typed frame, not a
            chat.completion.chunk delta, so completion_id is not part of it.
            """
            return sse_status(status)

        def _emit_chunk(content: str | None, finish_reason: str | None = None) -> str:
            """Format a chat.completion.chunk SSE event.

            content=None  -> delta is {} (final chunk)
            content=""    -> delta is {"content": ""} (initial typing indicator)
            content=text  -> delta is {"content": text}
            """
            return sse_chunk(completion_id, content=content, finish_reason=finish_reason)

        def _emit_final_chunk_and_done() -> str:
            """Final chunk (finish_reason='stop') concatenated with [DONE]."""
            return _emit_chunk(content=None, finish_reason="stop") + sse_done()

        if _STREAM_ALWAYS_GROUNDED:
            # --- BUFFER-THEN-STREAM PATH (ADR-019) ---
            async def _stream_sse():
                # Searching indicator, only on a turn that searched.
                if _turn_searched:
                    yield _status_event("searching")

                # 1. Yield typing indicator
                yield _emit_chunk(content="")

                # 2. Generate full response (non-streaming) - iterate
                # generate_response_iter so review_pending / review_complete
                # status events fire on the wire around the constitutional
                # review call (ADR-036 Option A; UI commit ed858c9). When
                # the trigger doesn't fire, no StatusSignals are yielded
                # and only the final string arrives.
                # A raise here (or anywhere below) reaches guard_sse, which
                # emits the error frame + stop + [DONE].
                # Generation, the review call and the buffer update are
                # blocking; each step runs on a worker thread under the
                # turn's vault (see _off_loop). The SSE body runs after the
                # handler returned, so nothing here inherits a binding.
                full_reply = ""
                async for _item in _iter_off_loop(_bound_iter(
                    _turn_vault,
                    llm_adapter.generate_response_iter(
                        context_packet, **_gen_kwargs,
                    ),
                )):
                    if isinstance(_item, StatusSignal):
                        yield _status_event(_item.name)
                    else:
                        full_reply = _item
                # The review's refuse_redirect outcome, read from the reply's
                # type before any step below transforms the text. A refusal
                # is never rewritten (CLAUDE.md implementation standard 2):
                # no grounding revision, no coaching filter, no substitution
                # or offer in the post-gen pipeline.
                _review_refused = is_review_refusal(full_reply)

                # 3. Grounding check. Skipped on a refusal: the revision pass
                # would rewrite it.
                if _review_refused:
                    logger.info("[GROUNDING] skipped: constitutional refusal")
                else:
                    yield _status_event("verifying")
                    # B-QUAL-004: short-circuit on empty context. Helper lives
                    # in grounding_check.py for unit-testable wiring; rationale
                    # documented there.
                    if should_short_circuit_grounding(_retrieved_context):
                        is_grounded = False
                        unsupported = "no retrieved context to verify claims against"
                        logger.warning(
                            "[GROUNDING] empty_context_short_circuit intent=%s",
                            _intent_class,
                        )
                    else:
                        is_grounded, unsupported = await run_grounding_check(
                            full_reply, _retrieved_context,
                        )

                    log_grounding_outcome(
                        intent_class=_intent_class,
                        triggered=True,
                        grounded=is_grounded,
                        revision_triggered=not is_grounded,
                    )

                    if not is_grounded:
                        yield _status_event("refining")
                        _before = full_reply
                        full_reply = await run_revision_pass(
                            full_reply, unsupported or "",
                        )
                        telemetry.log_text_step("grounding_revision", _before, full_reply)

                # 3.6. Coaching-frame filter - post-generation, pre-stream.
                # Skipped on a constitutional refusal: short refusals like
                # "I can't help with that." match coaching-closing patterns
                # and get deleted, producing a blank response.
                if not _review_refused:
                    from src.llm.coaching_filter import filter_coaching_frame
                    _before = full_reply
                    full_reply = await _bound_off_loop(
                        _turn_vault, filter_coaching_frame,
                        full_reply, _intent_class, _is_conversational,
                    )
                    telemetry.log_text_step("coaching_filter", _before, full_reply)
                    # Post-coaching empty check - if coaching_filter
                    # stripped the entire response (e.g. short refusal
                    # matched a closing pattern), refill immediately.
                    if not full_reply or not full_reply.strip():
                        _before = full_reply
                        full_reply = (
                            "I had trouble generating a response to that. "
                            "Try rephrasing, or let me know what you're "
                            "actually trying to figure out."
                        )
                        telemetry.log_text_step("coaching_empty_refill", _before, full_reply)

                # B-MEM-005 / S1: response is now finalized - promote pending
                # hedge marks. Done here (not at prompt-build time) so failed
                # LLM calls or stripped-out hedges don't leave spurious marks.
                await _bound_off_loop(
                    _turn_vault, llm_adapter.commit_pending_hedge,
                    session_id, _turn_vault,
                )

                # 3.7. Post-gen validators (source / vision / ask-first /
                # empty-guard). Grounded streaming path - this runs before
                # the word-by-word re-stream, so the client sees the
                # validated text.
                _postgen = await _bound_off_loop(
                    _turn_vault, _run_postgen,
                    full_reply, review_refused=_review_refused,
                )
                full_reply = _postgen.reply
                # When the post-gen pipeline substituted the response
                # (ask-first or web-refusal), the vault badge is stale -
                # the substituted text didn't come from the vault.
                nonlocal _suppress_source_badges
                _suppress_source_badges = _suppress_source_badges or (
                    _postgen.ask_first_substituted or _postgen.web_refusal_substituted
                )
                if _suppress_source_badges:
                    vault_sources.clear()

                # FINAL empty guard - catches any case where coaching
                # filter, post-gen pipeline, or constitutional review
                # zeroed the response. UAT-015: blank responses must
                # never reach the client.
                if not full_reply or not full_reply.strip():
                    _before = full_reply
                    full_reply = (
                        "I had trouble generating a response to that. "
                        "Try rephrasing, or let me know what you're "
                        "actually trying to figure out."
                    )
                    telemetry.log_text_step("final_empty_guard", _before, full_reply)
                    logger.warning("[EMPTY_GUARD] Final guard fired before re-stream")

                # 3.8. Store the reply and the pending confirmation before any
                # of the reply's text is sent (ADR-047, decision D). The text
                # sent is the text stored: an offer whose pending could not be
                # written is dropped from it.
                full_reply = await _bound_off_loop(
                    _turn_vault, _store_reply, _exchange, full_reply,
                    code_offer=_postgen.code_offer, **_store_kwargs,
                )

                # 4. Re-stream verified response word by word
                tokens = full_reply.split(" ")
                for i, token in enumerate(tokens):
                    text = token if i == len(tokens) - 1 else token + " "
                    yield _emit_chunk(content=text)

                # 5. Web search sources event (if applicable) - suppressed
                # when ask-first substituted (search hasn't run yet).
                if used_web_search and context_packet.web_items and not _suppress_source_badges:
                    sources = [
                        {"title": item.get("title", ""), "url": item.get("url", "")}
                        for item in context_packet.web_items
                        if item.get("url")
                    ]
                    if sources:
                        yield sse_sources(sources)

                # 6. Vault sources event (if applicable) - suppressed when
                # the post-gen pipeline substituted the response.
                if vault_sources and not _suppress_source_badges:
                    yield sse_vault_sources(vault_sources)

                # Final chunk
                yield _emit_final_chunk_and_done()

                await _bound_off_loop(_turn_vault, _post_stream_cleanup, full_reply)

            _sse_body = _stream_sse()

        else:
            # --- FAST STREAMING PATH (non-grounding intents) ---
            # Casual/social/activity queries: stream tokens as they arrive.
            # ThinkBlockFilter suppresses <think>...</think> blocks from
            # qwen3's reasoning output before the chunks reach the client.
            def _stream_sse():
                accumulated = []
                think_filter = ThinkBlockFilter()

                # A raise mid-stream reaches guard_sse: tokens already sent
                # stay on screen and the error frame follows them. No sources
                # frame, no memory write.
                for chunk in llm_adapter.generate_response_stream(
                    context_packet, **_gen_kwargs,
                ):
                    filtered = think_filter.filter(chunk)
                    if filtered:
                        accumulated.append(filtered)
                        yield _emit_chunk(content=filtered)

                full_reply = "".join(accumulated)
                # Coaching-frame filter - applied to accumulated text.
                # In the fast streaming path, the user has already seen
                # the raw stream. The filter cleans the version stored
                # to memory so retrieval doesn't resurface coaching patterns.
                from src.llm.coaching_filter import filter_coaching_frame
                full_reply = filter_coaching_frame(full_reply, _intent_class, _is_conversational)
                # B-MEM-005 / S1: commit pending hedge marks now that the
                # response is finalized. In the fast path the client has
                # already seen the raw stream, but the hedge accounting still
                # tracks the memory copy correctly for follow-up suppression.
                llm_adapter.commit_pending_hedge(session_id, _turn_vault)
                # Post-gen validators. In the fast path the client has
                # already seen the raw stream; this cleans the memory
                # copy so fabricated sources, vision refusals, and empty
                # replies don't re-emerge on retrieval.
                _postgen = _run_postgen(full_reply)
                full_reply = _postgen.reply

                # Store before [DONE] (ADR-047). Partial tokens are never
                # stored: a raise or disconnect mid-stream skips this line.
                full_reply = _store_reply(_exchange, full_reply,
                                          code_offer=_postgen.code_offer,
                                          **_store_kwargs)

                # Vault sources event (if applicable)
                if vault_sources:
                    yield sse_vault_sources(vault_sources)

                # Final chunk
                yield _emit_final_chunk_and_done()

                _post_stream_cleanup(full_reply)

            # guard_sse iterates this sync body in the threadpool; _bound_iter
            # pins the turn's vault around each step.
            _sse_body = _bound_iter(_turn_vault, _stream_sse())

        response_headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        _web_header = _web_search_header(
            used_web_search, _suppress_source_badges, context_packet.web_search_status,
        )
        if _web_header:
            response_headers["X-Ember-Web-Search"] = _web_header
        # No X-Ember-Vault-Used here (ADR-040 v3): headers flush before the
        # body runs, so the value cannot reflect a failed or substituted
        # turn. The vault badge derives from the vault_sources frame, which
        # is emitted only after generation succeeds.
        if used_vision:
            response_headers["X-Ember-Vision-Used"] = "true"

        return StreamingResponse(
            # on_abort ends the exchange with a `failed` or `interrupted`
            # outcome when the body stops before [DONE] without a stored reply.
            guard_sse(_sse_body, completion_id, on_abort=_abort_exchange),
            media_type="text/event-stream",
            headers=response_headers,
        )

    # --- NON-STREAMING PATH ---
    reply = llm_adapter.generate_response(context_packet, **_gen_kwargs)

    # The review's refuse_redirect outcome, read from the reply's type before
    # anything transforms the text (src/llm/refusal.py).
    _review_refused_ns = is_review_refusal(reply)

    # Coaching-frame filter - post-generation, pre-return.
    # Skipped on a constitutional refusal, which is never rewritten.
    if not _review_refused_ns:
        from src.llm.coaching_filter import filter_coaching_frame as _filter_cf
        _before = reply
        reply = _filter_cf(reply, _intent_class, _is_conversational)
        telemetry.log_text_step("coaching_filter", _before, reply)

    # B-MEM-005 / S1: response is finalized - commit pending hedge marks now.
    llm_adapter.commit_pending_hedge(session_id, _turn_vault)

    # Post-gen validators (source / vision / ask-first / empty-guard).
    # Non-streaming path: runs before final JSONResponse return.
    _postgen_ns = _run_postgen(reply, review_refused=_review_refused_ns)
    reply = _postgen_ns.reply
    if _postgen_ns.ask_first_substituted or _postgen_ns.web_refusal_substituted:
        used_vault = False
        vault_sources = []

    # B3 self-narrative class-based audit. Non-streaming path. Same
    # contract as the streaming path: sync inline, audit-only, no
    # vault read, no LLM call. See _post_stream_cleanup for streaming
    # path variant. docs/audits/b3_self_narrative_diagnosis.md.
    try:
        from src.safety.self_narrative_check import (
            check as _self_narrative_check,
            log_self_narrative_outcome,
        )
        _sn_count, _sn_indices = _self_narrative_check(reply)
        log_self_narrative_outcome(
            _sn_count, _sn_indices, intent_class=_intent_class,
        )
    except Exception as exc:
        logger.warning(
            "[SELF_NARRATIVE] Audit pass failed (non-fatal): %s", type(exc).__name__,
        )

    # Store the pending confirmation and the reply before the response
    # (ADR-047, ADR-048); the response carries the text stored. Every write
    # belongs to the vault this exchange started in, whether it runs inline
    # or in a spawned thread (issue #144).
    reply = _store_reply(_exchange, reply, code_offer=_postgen_ns.code_offer,
                         **_store_kwargs)
    if _skip_vault_write:
        logger.warning("[TASK] Skipped task detection (test session)")
    else:
        _spawn_post_exchange_extractors(
            user_message=gen_ctx.user_turn_text,
            reply=reply,
            session_id=session_id,
            vault=_turn_vault,
        )

    response_body = ChatCompletionsResponse(
        # The exchange id (ADR-042, ADR-047), not a fresh one.
        id=gen_ctx.completion_id,
        object="chat.completion",
        created=int(time.time()),
        model="ember-2",
        choices=[
            ChatCompletionsChoice(
                index=0,
                message=ChatCompletionsResponseMessage(
                    role="assistant",
                    content=reply,
                ),
                finish_reason="stop",
            )
        ],
    )
    non_stream_headers = {}
    _web_header = _web_search_header(
        used_web_search,
        _postgen_ns.ask_first_substituted or _postgen_ns.web_refusal_substituted,
        context_packet.web_search_status,
    )
    if _web_header:
        non_stream_headers["X-Ember-Web-Search"] = _web_header
    if used_vault:
        non_stream_headers["X-Ember-Vault-Used"] = "true"
    if used_vision:
        non_stream_headers["X-Ember-Vision-Used"] = "true"
    return JSONResponse(content=response_body.model_dump(), headers=non_stream_headers)
