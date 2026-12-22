"""
src/reflection/lodestone_synthesis.py

Path 2 lodestone acquisition (ADR-017): three-stage reflection synthesis
that proposes inferred value records when a recurring theme is visible
across the prior month's reflections.

Most runs short-circuit at Stage 1 or 2. That is correct behavior per
ADR-017 - the architecture trades yield for signal quality.

Output records are written with confirmed=False; the user confirms via
PATCH /v1/lodestone/{id}. Until confirmed, lodestone_resolver does not
inject them into the prompt (read_active() filters confirmed-only).
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

import ollama

from src.core.config import get_ember_auxiliary_model, get_private_vault_path
from src.llm import generation_telemetry as telemetry
from src.llm.context_size import num_ctx_for
from src.memory import lodestone_service
from src.memory.service import MemoryService
from src.tiering.source_bound import bound_tier

logger = logging.getLogger("ember.lodestone_synthesis")


# Hyperparameters per ADR-017. Tunable - revisit after real usage data exists.
SYNTHESIS_WINDOW_DAYS = 30
# Aligned with the Stage 1 prompt's "appears in 3 or more separate reflections"
# rule. A vault with exactly 3 on-theme reflections is acceptable evidence.
MIN_REFLECTIONS_FOR_SYNTHESIS = 3
MAX_REFLECTIONS_INPUT = 30
REFLECTION_TRUNCATE_CHARS = 400
STAGE1_MIN_THEME_WORDS = 5  # density floor: rejects single-token themes ("honesty")
# Stage 3 must produce at least this many evidence excerpts. Mirrors the
# Stage 1 "3+ reflections" requirement on the output side - prevents the
# parser from accepting a single-excerpt draft when the prompt asked for 3+.
STAGE3_MIN_EVIDENCE_LINES = 3
# Defense-in-depth upper bound. The Stage 3 prompt asks for 2-4 lines and
# num_predict caps tokens, so a runaway response is unlikely; this guards
# against future prompt or num_predict changes accidentally letting the
# evidence list grow unbounded.
STAGE3_MAX_EVIDENCE_LINES = 10
# Read 3x the window cap to ensure date-filtering happens before the
# read-layer hard limit. Without this, a high-volume vault could lose
# in-window records to the read limit and silently miss recent evidence.
_REFLECTION_READ_OVERHEAD = 5
VALID_CATEGORIES = {"character", "relational", "directional", "ground", "beyond"}


_STAGE1_PROMPT = """\
You are reviewing one month of reflection summaries from a personal AI's
journal of a user's behavior and stated thinking. Your task is to identify
whether ONE specific theme recurs across these reflections.

A theme qualifies only if:
- It appears in 3 or more separate reflections (not just 3 mentions in one)
- It is something the user keeps returning to of their own volition, not
  a topic the AI introduced
- It is concrete enough that a stranger could describe what behavior would
  follow from it

Output:
- If a qualifying theme is present, write the theme in ONE short phrase
  (under 12 words). Example: "the user keeps returning to honest
  conversation over comfortable conversation"
- If no qualifying theme is present, output exactly: NO_VALUE_FOUND

Do not list multiple themes. Do not output JSON. Do not explain. Output
the phrase OR the literal string NO_VALUE_FOUND.

Reflections (one per record, separated by ---):

{reflection_block}
"""


_STAGE2_PROMPT = """\
You are deciding whether a recurring theme expresses a VALUE the user
holds, or whether it is a SITUATION the user is currently navigating.

A value is something the user is committed to over time, that would
influence behavior across many situations. A situation is a current
project, problem, or context that will pass.

Theme:
"{theme}"

If this is a value, name the single best taxonomy category for it:
- character: what kind of person am I committed to being?
- relational: how do I hold my responsibilities to people I'm connected to?
- directional: what am I moving toward or guarding?
- ground: what do I draw from when everything else is uncertain?
- beyond: what connects me to something larger than myself?

Output exactly ONE of these strings:
- character
- relational
- directional
- ground
- beyond
- NO_CATEGORY_MATCH

Output the literal string only. No explanation.
"""


_STAGE3_PROMPT = """\
You are writing a candidate lodestone record for a user. The theme
recurred across this month and was classified as a {category} value.

Write a single, specific value statement in the user's voice (first person,
present tense, declarative). Avoid abstractions ("integrity"); write the
concrete commitment ("I'd rather lose comfort than skip a hard conversation
that needs to happen"). Keep it under 25 words.

Then list the supporting evidence: 2-4 short verbatim or paraphrased
excerpts from the reflections that demonstrate the pattern. Each excerpt
on its own line, prefixed with "- ".

Theme: "{theme}"
Category: {category}

Reflections:
{reflection_block}

Output exactly this format:
VALUE: <one sentence value statement>
EVIDENCE:
- <excerpt 1>
- <excerpt 2>
[- <excerpt 3>]
[- <excerpt 4>]
"""


def _format_reflection_block(reflections: list[dict]) -> str:
    """Build the reflection input block. Capped at MAX_REFLECTIONS_INPUT records,
    each truncated to REFLECTION_TRUNCATE_CHARS characters."""
    lines: list[str] = []
    for rec in reflections[:MAX_REFLECTIONS_INPUT]:
        ts = rec.get("timestamp") or rec.get("created_at") or ""
        date_prefix = ts[:10] if ts else "unknown"
        text = (rec.get("text") or rec.get("summary") or "").strip()
        if not text:
            continue
        truncated = text[:REFLECTION_TRUNCATE_CHARS].rstrip()
        if len(text) > REFLECTION_TRUNCATE_CHARS:
            truncated += "..."
        lines.append(f"[{date_prefix}] {truncated}")
    return "\n---\n".join(lines)


def _ollama_text(prompt: str, num_predict: int) -> str | None:
    """Single-message Ollama call with deterministic settings. Returns None on
    error so callers short-circuit cleanly."""
    try:
        model = get_ember_auxiliary_model()
        result = telemetry.timed_chat(
            ollama.chat, tag="LODESTONE_SYNTHESIS", step="stage",
            model=model,
            messages=[{"role": "user", "content": prompt}],
            options={"temperature": 0.0, "num_predict": num_predict, "num_ctx": num_ctx_for(model)},
            think=False,
        )
        return (result.get("message") or {}).get("content", "").strip()
    except Exception as exc:
        logger.warning("[LODESTONE_SYNTHESIS] LLM call failed: %s", type(exc).__name__)
        return None


def _stage1_pattern_check(reflection_block: str) -> str | None:
    """Return the theme phrase, or None if NO_VALUE_FOUND / too abstract / error."""
    response = _ollama_text(_STAGE1_PROMPT.format(reflection_block=reflection_block), num_predict=30)
    if not response:
        return None
    if response.upper().strip() == "NO_VALUE_FOUND":
        logger.info("[LODESTONE_SYNTHESIS] stage1 NO_VALUE_FOUND - exiting")
        return None
    if len(response.split()) < STAGE1_MIN_THEME_WORDS:
        # Vault Privacy Rule: log word count only, not the theme text itself
        # (theme is derived from vault reflections and is therefore vault content).
        logger.info(
            "[LODESTONE_SYNTHESIS] stage1 theme too abstract (<%d words) - exiting",
            STAGE1_MIN_THEME_WORDS,
        )
        return None
    return response


def _stage2_taxonomy_check(theme: str) -> str | None:
    """Return the category in VALID_CATEGORIES, or None for any other response."""
    response = _ollama_text(_STAGE2_PROMPT.format(theme=theme), num_predict=10)
    if not response:
        return None
    normalized = response.strip().lower().split()[0] if response.strip() else ""
    if normalized in VALID_CATEGORIES:
        return normalized
    # Vault Privacy Rule: log response length only, not the response content.
    logger.info(
        "[LODESTONE_SYNTHESIS] stage2 no category match (response_len=%d) - exiting",
        len(response),
    )
    return None


def _parse_stage3_output(text: str) -> tuple[str, list[str]] | None:
    """Parse VALUE: + EVIDENCE: lines. Returns (value, [evidence_lines]) or
    None on parse failure: missing markers, empty value, or fewer than
    STAGE3_MIN_EVIDENCE_LINES evidence excerpts (mirrors Stage 1's "3+
    reflections" rule on the output side).

    Accepts evidence lines prefixed with "-" or "*" (qwen3:8b sometimes
    emits markdown bullets despite the prompt asking for hyphens)."""
    lines = text.splitlines()
    value = ""
    evidence: list[str] = []
    in_evidence = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper.startswith("VALUE:"):
            value = stripped.split(":", 1)[1].strip()
            in_evidence = False
        elif upper.startswith("EVIDENCE:"):
            in_evidence = True
        elif in_evidence and (stripped.startswith("-") or stripped.startswith("*")):
            excerpt = stripped.lstrip("-* ").strip()
            if excerpt:
                evidence.append(excerpt)
                if len(evidence) >= STAGE3_MAX_EVIDENCE_LINES:
                    break
    if not value or len(evidence) < STAGE3_MIN_EVIDENCE_LINES:
        return None
    return value, evidence


def _stage3_record_draft(
    theme: str, category: str, reflection_block: str
) -> tuple[str, list[str]] | None:
    """Return parsed (value, evidence) or None on parser/LLM failure."""
    response = _ollama_text(
        _STAGE3_PROMPT.format(theme=theme, category=category, reflection_block=reflection_block),
        num_predict=200,
    )
    if not response:
        return None
    parsed = _parse_stage3_output(response)
    if parsed is None:
        logger.info("[LODESTONE_SYNTHESIS] stage3 parser failure - exiting")
        return None
    return parsed


def _tier_index_for_ids(ids: list[str]) -> dict[str, str]:
    """id -> tier for the given reflection ids, read from memory.db.

    ADR-015 amendment (PR #180), implementation step 2: lodestone has no
    SQLite row of its own and is never scanned by TieringService, so its
    tier is computed once, here, at synthesis time -- against whatever
    tier its reflection sources currently hold. Reflection is the only
    type lodestone is synthesized from (see _recent_reflections), and
    reflection always lives in memory.db (SQLITE_MEMORY_TYPES), so this
    does not need ingested.db the way TieringService's cross-database
    index does.
    """
    if not ids:
        return {}
    vault = get_private_vault_path()
    db_path = vault / "embeddings" / "memory.db"
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, tier FROM vectors WHERE id IN ({placeholders})",
            ids,
        )
        return {row["id"]: row["tier"] or "hot" for row in rows}
    finally:
        conn.close()


def _recent_reflections(memory_service: MemoryService) -> list[dict]:
    """Return reflection records timestamped within the last
    SYNTHESIS_WINDOW_DAYS, sorted ascending by timestamp.

    Reads MAX_REFLECTIONS_INPUT * _REFLECTION_READ_OVERHEAD records so that
    the date filter, not the read limit, determines what reaches the LLM.
    A high-volume vault could otherwise lose in-window records to the
    read-layer cap.

    Cutoff format strips microseconds so it lexically compares correctly
    with older records that may not include the %f suffix."""
    records = memory_service.read(
        memory_type="reflection",
        limit=MAX_REFLECTIONS_INPUT * _REFLECTION_READ_OVERHEAD,
    )
    cutoff = (datetime.now() - timedelta(days=SYNTHESIS_WINDOW_DAYS)).strftime(
        "%Y-%m-%dT%H-%M-%S"
    )
    in_window = [
        rec for rec in records
        if (rec.get("timestamp") or rec.get("created_at") or "")[:19] >= cutoff
    ]
    in_window.sort(key=lambda r: r.get("timestamp") or r.get("created_at") or "")
    return in_window


def synthesize_lodestone_candidates(
    memory_service: MemoryService | None = None,
) -> dict | None:
    """Run the three-stage path-2 synthesis. Writes a proposed lodestone
    record on full success; returns the written record dict or None.

    The function is intentionally side-effecting (writes a vault record)
    rather than returning a draft for the caller to commit - matches the
    pattern of generate_reflection() and keeps the runner glue trivial.
    """
    svc = memory_service or MemoryService()

    # Don't let the proposed-records queue grow without bound. Path 2 writes
    # confirmed=False which bypasses lodestone_service's MAX_ACTIVE_RECORDS
    # cap (that cap only protects active-record budget). A user who never
    # confirms could accumulate proposed records every month forever; this
    # ceiling forces a backlog-clearing pause until the queue drops.
    proposed_count = len(lodestone_service.read_proposed())
    if proposed_count >= lodestone_service.MAX_PROPOSED_RECORDS:
        logger.info(
            "[LODESTONE_SYNTHESIS] proposed queue at cap (%d/%d); "
            "skipping synthesis until user clears backlog",
            proposed_count,
            lodestone_service.MAX_PROPOSED_RECORDS,
        )
        return None

    reflections = _recent_reflections(svc)
    if len(reflections) < MIN_REFLECTIONS_FOR_SYNTHESIS:
        logger.info(
            "[LODESTONE_SYNTHESIS] insufficient evidence: %d reflections in window",
            len(reflections),
        )
        return None

    reflection_block = _format_reflection_block(reflections)
    if not reflection_block:
        logger.info("[LODESTONE_SYNTHESIS] reflection block empty after formatting")
        return None

    theme = _stage1_pattern_check(reflection_block)
    if theme is None:
        return None

    category = _stage2_taxonomy_check(theme)
    if category is None:
        return None

    parsed = _stage3_record_draft(theme, category, reflection_block)
    if parsed is None:
        return None

    value, evidence = parsed
    source_record_ids = [r.get("id") for r in reflections if r.get("id")]
    # ADR-015 amendment (PR #180), implementation step 2: bound the
    # lodestone's tier at the max tier among its reflection sources,
    # computed once here (see _tier_index_for_ids' docstring for why this
    # cannot be done nightly the way reflection's bound is). There is no
    # natural_tier of lodestone's own to start from, so "hot" (the top of
    # TIER_RANK) is passed as the starting ceiling -- bound_tier() then
    # always returns exactly the source max, since nothing outranks "hot".
    # Passing "cold" here instead would be wrong: bound_tier() only ever
    # narrows a tier DOWN to the source bound, and cold's rank (0) is
    # already <= every possible source bound, so it would short-circuit to
    # "cold" unconditionally regardless of what the sources actually are.
    # The empty/unresolvable-sources floor still applies before this
    # comparison runs either way, so the legacy rule is unaffected.
    lodestone_tier = bound_tier(
        "hot",
        source_record_ids,
        _tier_index_for_ids(source_record_ids),
    )
    # TODO (v0.18.0+): set recurrence_count from len(evidence) once the UI
    # surfaces "this came up N times this month" on the confirmation queue.
    # MVP keeps the lodestone_service default of 1.
    record = lodestone_service.write(
        value=value,
        taxonomy_category=category,
        acquisition_path="inferred",
        source="reflection_synthesis",
        supporting_evidence="\n".join(f"- {line}" for line in evidence),
        confirmed=False,
        metadata={
            "source_record_ids": source_record_ids,
            "tier": lodestone_tier,
        },
    )
    # Vault Privacy Rule: log category + length only, not the value text.
    logger.info(
        "[LODESTONE_SYNTHESIS] proposed inferred record (%s, value_len=%d, evidence_count=%d)",
        category,
        len(value),
        len(evidence),
    )
    return record
