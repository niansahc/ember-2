"""
src/llm/refusal.py

Reply texts whose type carries an outcome to the chat path: the constitutional
review's refusal, and the adapter's fixed line for an empty reply.

When the review decides refuse_redirect, LLMAdapter returns the refusal as a
RefusalText: a str whose type is the review's outcome. The chat path reads
the type once, straight after generation (is_review_refusal), and passes the
answer on as a flag: the coaching-filter skip, the grounding lookup skip
and the post-gen pipeline all act on that flag, never on the wording. A
refusal is never rewritten, replaced by a search offer, or followed by a
pending confirmation (CLAUDE.md implementation standard 2, ADR-048).

The type replaced a list of refusal phrases. A real refusal is model-written
(RefusalRedirect.as_text(): reason plus safer alternative) or the review's
heuristic fallback, and neither matched the list, so a refused ask-first
exchange got the search offer in place of the refusal.

FallbackText works the same way for the fixed line LLMAdapter sends when the
model returned nothing. The grounding lookup logs it as fixed text (ADR-019).
"""

from __future__ import annotations


class RefusalText(str):
    """The refusal text of a refuse_redirect review outcome. Behaves as the
    plain text; only its type says the review refused. String operations
    return plain str, so read the type before transforming the text."""

    __slots__ = ()


def is_review_refusal(text: object) -> bool:
    """True when `text` is the constitutional review's refusal."""
    return isinstance(text, RefusalText)


class FallbackText(str):
    """LLMAdapter's fixed line for an empty reply. As with RefusalText, read
    the type before transforming the text."""

    __slots__ = ()


def is_fallback(text: object) -> bool:
    """True when `text` is the adapter's fixed line, not a model reply."""
    return isinstance(text, FallbackText)
