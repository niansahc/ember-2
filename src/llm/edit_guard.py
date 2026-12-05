"""
src/llm/edit_guard.py

Sentence-level guards for post-generation edits.

A post-generation step that removes text from a reply may remove whole
sentences only. A cut inside a sentence leaves the reply ending mid-thought
("...Honestly, I would"), which reads as a truncated generation. Steps that
cannot make a whole-sentence edit keep the original reply and log why.

Edit decisions log one line, labels and lengths only, never reply text:
    [POSTGEN_EDIT] veto step=coaching_deletion reason=mid_sentence before=154 after=154
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger("ember.postgen_edit")

# A sentence ends at . ! or ? (optionally repeated, optionally followed by
# closing quotes or brackets) when whitespace follows, or at a newline.
# "0.85" does not split: no whitespace follows the dot.
_BOUNDARY = re.compile(r"[.!?]+[\"')\]]*(?=\s)|\n")


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of each sentence, covering the whole text in order.

    Whitespace between sentences belongs to the following sentence's span
    (trailing whitespace to the last one), so text[start:end] concatenated
    over every span is the original text.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _BOUNDARY.finditer(text):
        if text[start:m.end()].strip():
            spans.append((start, m.end()))
            start = m.end()
    if start < len(text):
        if spans and not text[start:].strip():
            spans[-1] = (spans[-1][0], len(text))
        else:
            spans.append((start, len(text)))
    return spans


def _sentences(text: str) -> list[str]:
    """Whitespace-normalised, non-empty sentences of text."""
    out = []
    for start, end in sentence_spans(text):
        sentence = " ".join(text[start:end].split())
        if sentence:
            out.append(sentence)
    return out


def is_whole_sentence_removal(original: str, proposed: str) -> bool:
    """True when proposed is original with zero or more whole sentences removed.

    Whitespace differences are ignored. An empty proposal (every sentence
    removed) counts as a whole-sentence removal.
    """
    remaining = iter(_sentences(original))
    return all(any(s == o for o in remaining) for s in _sentences(proposed))


def log_edit(action: str, step: str, reason: str, before: str, after: str) -> None:
    """Log an edit decision: action (veto / reject), step, reason, lengths."""
    logger.info("[POSTGEN_EDIT] %s step=%s reason=%s before=%d after=%d",
                action, step, reason, len(before), len(after))
