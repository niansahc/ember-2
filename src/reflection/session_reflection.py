"""
src/reflection/session_reflection.py

Session reflection mode (ADR-009).

Generates a narrative reflection of a conversation session from the
conversation buffer contents. Distinct from session_summary.py which
does mechanical compression. This captures the arc: what was worked on,
what decisions were made, what's left open.

Stored as type="reflection", source="session_reflection", with
cadence="session" and session_id in metadata.
"""

from __future__ import annotations

import logging
from datetime import datetime

import ollama

from src.core.config import get_ember_auxiliary_model
from src.core.jsonio import RecordExistsError
from src.memory.resolve_memory import find_conversation_ids_for_session
from src.llm import generation_telemetry as telemetry
from src.llm.context_size import num_ctx_for
from src.memory.write_memory import write_memory

logger = logging.getLogger("ember.session_reflection")

MIN_TURNS_FOR_REFLECTION = 3

SESSION_REFLECTION_PROMPT = """You are writing a session reflection for Ember, a personal intelligence system.

Given the conversation turns below, write a brief narrative summary that captures:
1. What was worked on or discussed in this session
2. What decisions were made
3. What's left open or unresolved
4. Any patterns or themes that emerged

Write in third person about the user and Ember. Be specific about content, not vague.
Keep it to 3-5 sentences. Do not use bullet points. Write it as a short narrative paragraph.

Conversation turns:
{turns_text}

Session reflection:"""


def generate_session_reflection(
    buffer_turns: list[dict],
    session_id: str | None = None,
    model: str | None = None,
) -> str | None:
    """
    Generate a narrative session reflection from conversation buffer contents.

    Parameters
    ----------
    buffer_turns : list[dict]
        Conversation turns from the buffer. Each dict has 'user' and 'assistant' keys.
    session_id : str | None
        Session ID to attach to the reflection record metadata.
    model : str | None
        Model to use for generation. Defaults to get_ember_auxiliary_model().

    Returns
    -------
    str | None
        The reflection text, or None if generation failed or was skipped.
    """
    if not buffer_turns or len(buffer_turns) < MIN_TURNS_FOR_REFLECTION:
        logger.info("[SESSION_REFLECT] Skipped - %d turns (minimum %d)", len(buffer_turns), MIN_TURNS_FOR_REFLECTION)
        return None

    model = model or get_ember_auxiliary_model()

    # Format turns into readable text
    turns_text = ""
    for i, turn in enumerate(buffer_turns, 1):
        user = turn.get("user", "")
        assistant = turn.get("assistant", "")
        turns_text += f"Turn {i}:\nUser: {user}\nEmber: {assistant}\n\n"

    # Truncate if very long
    if len(turns_text) > 8000:
        turns_text = turns_text[:8000] + "\n[... truncated]"

    prompt = SESSION_REFLECTION_PROMPT.format(turns_text=turns_text)

    try:
        # Use local model for reflection — cloud models work too but
        # this runs in the background so latency is less critical
        if model.startswith("claude-") or model.startswith("gpt-"):
            # For cloud models, use the LLM adapter's chat method directly
            # to avoid duplicating API call logic
            from src.llm.adapter import LLMAdapter
            adapter = LLMAdapter(model=model)
            reflection_text = adapter._chat(prompt, "Generate the session reflection now.", model_override=model)
        else:
            # Thinking stays on (no think kwarg): no token budget to exhaust,
            # it runs in the background, and switching it off showed no
            # measured gain.
            response = telemetry.timed_chat(
                ollama.chat, tag="SESSION_REFLECT", step="reflection",
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": "Generate the session reflection now."},
                ],
                options={"temperature": 0.3, "num_ctx": num_ctx_for(model)},
            )
            reflection_text = response["message"]["content"]
    except Exception as exc:
        logger.warning("[SESSION_REFLECT] LLM call failed: %s", type(exc).__name__)
        return None

    if not reflection_text or not reflection_text.strip():
        return None

    reflection_text = reflection_text.strip()

    # Write to vault
    metadata = {"cadence": "session"}
    if session_id:
        metadata["session_id"] = session_id
        # ADR-015 amendment (PR #180), implementation step 1: this reflection
        # has no per-turn record ids in scope -- buffer_turns are ephemeral
        # {"user", "assistant"} text pairs that never carry one (see
        # ConversationBuffer.add_turn). session_id is the correlator that
        # exists, so it is resolved against the conversation records that
        # were actually persisted with matching metadata.session_id. When
        # session_id is None there is no correlator, and source_record_ids
        # is correctly empty rather than guessed at.
        metadata["source_record_ids"] = find_conversation_ids_for_session(session_id)
    else:
        metadata["source_record_ids"] = []

    write_memory(
        text=reflection_text,
        memory_type="reflection",
        source="session_reflection",
        tags=["session", "reflection"],
        metadata=metadata,
    )

    logger.info("[SESSION_REFLECT] Written: %d chars", len(reflection_text))
    return reflection_text


def generate_session_reflection_in_background(
    buffer_turns: list[dict],
    session_id: str | None = None,
) -> None:
    """Thread target for the reflection spawned on conversation delete.

    A record name collision raises out of generate_session_reflection (the
    synchronous /reflect/session route turns it into a 409). In a thread it
    would surface only as an unhandled exception, so it is logged here and
    the reflection is dropped. MemoryStorage.create_json has already logged
    the collision at ERROR.
    """
    try:
        generate_session_reflection(buffer_turns, session_id=session_id)
    except RecordExistsError:
        logger.warning("[SESSION_REFLECT] Reflection not written: record name collision")
