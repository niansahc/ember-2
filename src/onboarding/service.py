"""
src/onboarding/service.py

OnboardingService manages the first-run onboarding conversation flow.

When a new user has no profile records and no onboarding state, Ember enters
onboarding mode: it asks 7 questions one at a time, structures each answer into
a clean first-person profile record via a small LLM call, writes it to the vault,
and transitions to normal conversation when complete.

State is persisted as a vault record (type="onboarding") so onboarding survives
server restarts. Once complete, the _confirmed_complete flag short-circuits
the vault check on all subsequent requests.

Detection logic:
  1. _confirmed_complete is True  -> inactive (no vault read)
  2. onboarding state record exists with text="onboarding_complete"  -> inactive
  3. onboarding state record exists with text="onboarding_in_progress" -> active
  4. No state record AND no profile records -> active (first run)
  5. No state record AND profile records exist -> inactive (seeded externally)
"""

from __future__ import annotations

import logging
import threading

from src.llm.aux_client import AUX_FORMAT_TIMEOUT_S, aux_chat
from src.llm.context_size import num_ctx_for

from src.core.config import get_ember_model
from src.core.jsonio import RecordExistsError
from src.memory.service import MemoryService
from src.onboarding.steps import ONBOARDING_STEPS
from src.state.models import StateRecord
from src.state.state_service import StateService

logger = logging.getLogger("ember.onboarding")

_WELCOME = """\
Welcome to Ember. I'm your personal intelligence system - I remember, reflect, \
and reason alongside you over time.

Before we get started, I'd like to ask you a few questions so I can learn who you are. \
This helps me give you relevant, personalized responses from day one. \
Seven questions - answer as briefly or in as much detail as you'd like.

{first_question}"""

_TRANSITION = """\
That's everything I need to get started. Your answers have been saved to your memory vault.

Ember is ready. What's on your mind?"""

_FORMAT_SYSTEM = """\
You are formatting a user's answer to an onboarding question into a clean \
first-person profile record for a personal AI system's memory vault.

Write 1-3 sentences in first person that capture the essential information. \
Use "I" statements. Be specific. Do not add or infer anything not present in the answer. \
Do not mention the question. Output only the formatted sentence(s) - nothing else."""


class OnboardingService:

    def __init__(self) -> None:
        self._memory = MemoryService()
        self._state = StateService()
        self._confirmed_complete: bool = False  # skip vault check once completion is known
        # Progress is one record for the install, but turns are serialized
        # per session only, so two tabs can answer at once. Held across read,
        # format and write, so each step is answered once.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_active(self) -> bool:
        """Return True if onboarding should handle the next user message."""
        if self._confirmed_complete:
            return False

        records = self._state.read_by_category("onboarding")
        if records:
            if records[0].text == "onboarding_complete":
                self._confirmed_complete = True
                return False
            return True  # onboarding_in_progress

        # No state record - check for existing profile records
        if self._memory.read("profile", limit=1):
            self._confirmed_complete = True
            return False

        return True  # no state, no profiles -> first run

    def handle(self, user_message: str) -> str | None:
        """
        Process a user message during onboarding. Returns Ember's next response.

        First call: ignores message content, writes step-0 state, returns welcome + Q0.
        Middle calls: saves formatted answer, advances step, returns next question.
        Final call: saves last answer, writes completion state, returns transition message.

        Returns None when onboarding is no longer active by the time the lock
        is held: another session finished it after this turn's is_active()
        check, and reading the completion record as step 0 would start
        onboarding again. The caller then handles the message as a normal turn.
        """
        with self._lock:
            if not self.is_active():
                logger.info("[ONBOARDING] Finished by another turn; not handling this one")
                return None
            return self._handle(user_message)

    def _handle(self, user_message: str) -> str:
        records = self._state.read_by_category("onboarding")

        # First ever call - no state record yet
        if not records:
            self._write_progress(step=0, completed=[])
            logger.info("[ONBOARDING] Starting - asking step 0 (%s)", ONBOARDING_STEPS[0].key)
            return _WELCOME.format(first_question=ONBOARDING_STEPS[0].question)

        # Subsequent calls - save answer for current step, then advance
        current = records[0].metadata.get("current_step", 0)
        completed: list[str] = records[0].metadata.get("completed_steps", [])
        step = ONBOARDING_STEPS[current]

        if user_message.strip():
            raw = user_message.strip()
            formatted = self._format_answer(raw, step.category)
            # A collision must not fail the user's turn (a streaming client
            # would get a JSON 409). The answer was not saved, so the step
            # does not advance and its question is asked again.
            try:
                saved = self._write_answer(formatted, step)
                # None: the memory filter refused the text (JSON-like or
                # code, say). The format call can produce that from a plain
                # answer, so the user's own words get one more try.
                if saved is None and formatted != raw:
                    logger.info(
                        "[ONBOARDING] Formatted answer refused, step %d (%s); "
                        "retrying with the raw answer", current, step.key,
                    )
                    saved = self._write_answer(raw, step)
            except RecordExistsError:
                logger.warning(
                    "[ONBOARDING] Profile write collided, step %d (%s) not saved; asking again",
                    current, step.key,
                )
                return step.question
            if saved is None:
                # Asking again would repeat for as long as the user answers
                # in the same form, with no sign why, so the step is passed.
                logger.warning(
                    "[ONBOARDING] Answer refused, step %d (%s) skipped without saving",
                    current, step.key,
                )
            else:
                completed = completed + [step.key]
                logger.info("[ONBOARDING] Saved answer for step %d (%s)", current, step.key)

        next_step = current + 1

        if next_step >= len(ONBOARDING_STEPS):
            self._write_complete()
            self._confirmed_complete = True  # cache - skip vault on next call
            logger.info("[ONBOARDING] Complete")
            return _TRANSITION

        self._write_progress(step=next_step, completed=completed)
        return ONBOARDING_STEPS[next_step].question

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _write_answer(self, text: str, step) -> dict | None:
        """Save one answer as a profile record. None when the memory filter
        refuses the text; raises RecordExistsError on a collision."""
        return self._memory.write(
            text=text,
            memory_type="profile",
            source="onboarding",
            tags=step.tags,
            metadata={"category": step.category, "onboarding_step": step.key},
        )

    def _write_progress(self, step: int, completed: list[str]) -> None:
        self._write_state(StateService.make_record(
            state_type="onboarding",
            text="onboarding_in_progress",
            source="onboarding_service",
            tags=["onboarding", "system"],
            metadata={"current_step": step, "completed_steps": completed},
        ))

    def _write_complete(self) -> None:
        self._write_state(StateService.make_record(
            state_type="onboarding",
            text="onboarding_complete",
            source="onboarding_service",
            tags=["onboarding", "system"],
        ))

    def _write_state(self, record: StateRecord) -> None:
        """Write an onboarding state record. A filename collision must not
        fail the user's turn: the record is lost (StateService logs the
        collision), so the vault still shows the previous step and that step
        is asked again on the next turn."""
        try:
            self._state.write(record)
        except RecordExistsError:
            logger.error(
                "[ONBOARDING] State write collided, %s not recorded; continuing",
                record.text,
            )

    def _format_answer(self, answer: str, category: str) -> str:
        """
        Use a small LLM call to convert the user's raw answer into a structured
        first-person profile sentence suitable for long-term memory retrieval.
        Falls back to the raw answer if the call fails or returns too little.
        """
        try:
            model = get_ember_model()
            resp = aux_chat(
                tag="ONBOARDING", step="format", timeout_s=AUX_FORMAT_TIMEOUT_S,
                model=model,
                messages=[
                    {"role": "system", "content": _FORMAT_SYSTEM},
                    {"role": "user", "content": f"Category: {category}\nAnswer: {answer}"},
                ],
                options={"num_ctx": num_ctx_for(model)},
            )
            formatted = resp["message"]["content"].strip()
            return formatted if len(formatted) >= 10 else answer
        except Exception as exc:
            logger.warning("[ONBOARDING] LLM format call failed: %s - storing raw answer", type(exc).__name__)
            return answer
