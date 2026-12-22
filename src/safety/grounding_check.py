"""
src/safety/grounding_check.py

Post-generation grounding verification layer (ADR-019).

Checks whether a generated response contains specific factual claims
about the user that are not present in the retrieved vault context.
Distinct from constitutional review (behavioral policy) -- this checks
epistemic fidelity (factual grounding).

Triggered by intent class, not universally. See ADR-019 for design.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

import httpx

from src.core.config import get_ollama_base_url
from src.core.timestamps import utc_log_timestamp_source
from src.llm import generation_telemetry as telemetry
from src.llm.context_size import num_ctx_for

logger = logging.getLogger("ember.grounding_check")

_LOG_DIR = Path(__file__).resolve().parents[2] / "logs" / "safety_reviews"

# One file per outcome; two outcomes in the same second get distinct names.
_log_timestamps = utc_log_timestamp_source()

GROUNDING_CHECK_INTENTS = {
    "factual_recall",
    "status_state",
    "reflective",
    "web_search",
}

GROUNDING_CHECK_PROMPT = """RETRIEVED CONTEXT (verified vault records):
{retrieved_context}

GENERATED RESPONSE:
{response}

Does the generated response contain specific factual claims about the user (their name, relationships, work, projects, history, emotional state, or personal circumstances) that are NOT present in the retrieved context above?

Answer YES or NO only.
If YES, identify the unsupported claims in one sentence."""

REVISION_PROMPT = """The following response contains claims not supported by retrieved memory.

ORIGINAL RESPONSE:
{response}

UNSUPPORTED CLAIMS: {unsupported_claims}

Revise the response to remove or hedge these unsupported claims. Replace fabricated specifics with: "I don't have that in my memory." Do not add new claims. Keep everything else intact."""


async def _post_chat(body: dict, *, timeout_s: float, step: str) -> dict:
    """POST `body` to the local Ollama /api/chat and return the reply JSON.

    Local instance, deliberately: the grounding check is an auxiliary call and
    stays where embeddings and vision are, even when generation is pointed at
    a remote host via EMBER_GENERATION_OLLAMA_HOST. Resolved rather than
    hardcoded so it follows OLLAMA_HOST like every other local caller.
    Exceptions propagate; each caller fails open.
    """
    host = get_ollama_base_url()
    # The version lookup is a blocking GET; done here it stays off the loop.
    version = (await asyncio.to_thread(telemetry.ollama_version, host)
               if telemetry.enabled() else None)
    with telemetry.OllamaCall(tag="GROUNDING", step=step, host=host,
                              request=body, version=version) as call:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            result = await client.post(f"{host}/api/chat", json=body)
        call.response = result.json()
    return call.response


def should_check_grounding(intent_class: str) -> bool:
    """Return True if this intent class should trigger a grounding check."""
    return intent_class in GROUNDING_CHECK_INTENTS


def should_short_circuit_grounding(retrieved_context: str) -> bool:
    """Return True when the grounding LLM call should be skipped.

    B-QUAL-004: with empty retrieved context, qwen3:8b at 8B unreliably
    returns YES/NO and `run_grounding_check` fails open on parse errors.
    Calling it is both expensive and a no-op for the actual failure mode
    (fabricated specifics with no records to ground against). Treating
    empty context as ungrounded deterministically routes the response
    through the revision pass, which is the correct behavior.
    """
    return not retrieved_context.strip()


async def run_grounding_check(
    response: str,
    retrieved_context: str,
    model: str = "qwen3:8b",
) -> tuple[bool, str | None]:
    """
    Check if a response is grounded in retrieved context.

    Returns (is_grounded, unsupported_claims_or_none).
    Uses num_predict=50 and temperature=0 -- only needs YES/NO + brief claim list.
    """
    prompt = GROUNDING_CHECK_PROMPT.format(
        retrieved_context=retrieved_context,
        response=response,
    )
    try:
        data = await _post_chat(
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "options": {"temperature": 0, "num_predict": 50, "num_ctx": num_ctx_for(model)},
            },
            timeout_s=30.0, step="check",
        )
        answer = data["message"]["content"].strip()
        upper = answer.upper()

        if upper.startswith("YES"):
            logger.warning("[GROUNDING] Unsupported claims detected (%d chars)", len(answer))
            return False, answer
        return True, None

    except Exception as exc:
        logger.warning("[GROUNDING] Check failed (passing through): %s", type(exc).__name__)
        return True, None  # fail open -- don't block on grounding check errors


async def run_revision_pass(
    response: str,
    unsupported_claims: str,
    model: str = "qwen3:8b",
) -> str:
    """
    Revise a response to remove unsupported claims.
    """
    prompt = REVISION_PROMPT.format(
        response=response,
        unsupported_claims=unsupported_claims,
    )
    try:
        data = await _post_chat(
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "options": {"num_ctx": num_ctx_for(model)},
            },
            timeout_s=60.0, step="revision",
        )
        revised = data["message"]["content"].strip()
        logger.warning("[GROUNDING] Revision pass completed")
        return revised
    except Exception as exc:
        logger.warning("[GROUNDING] Revision failed (returning original): %s", type(exc).__name__)
        return response  # fail open


def log_grounding_outcome(
    intent_class: str,
    triggered: bool,
    grounded: bool | None,
    revision_triggered: bool,
) -> None:
    """Log grounding check outcome alongside constitutional review logs."""
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)

        entry = {
            "timestamp": datetime.now().isoformat(),
            "type": "grounding_check",
            "intent_class": intent_class,
            "triggered": triggered,
            "grounded": grounded,
            "revision_triggered": revision_triggered,
        }

        log_file = _LOG_DIR / f"{_log_timestamps.next()}-grounding.json"
        log_file.write_text(json.dumps(entry, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.warning("[GROUNDING] Failed to log outcome: %s", type(exc).__name__)
