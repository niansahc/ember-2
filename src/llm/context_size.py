"""
src/llm/context_size.py

One num_ctx per (model, Ollama host).

Ollama reloads a model when a call asks for a different num_ctx than the
loaded one. On a single PC the chat call and the auxiliary calls share one
model, so two values cost two reloads per turn. Every Ollama chat call takes
its num_ctx from num_ctx_for(); tests/test_shared_num_ctx.py checks it.
Embedding models are separate and not sized here.

The rule behind LOCAL_NUM_CTX_CEILING, and the measurements, are in ADR-051.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from src.core.config import get_generation_base_url, get_ollama_base_url

# Ceilings on the computed default, not on an explicit `context_length`
# preference. Long-context models declare windows up to 262144, and 80% of
# that is a ~200k KV cache allocated by default on a personal machine.
#
# Local: the smallest multiple of 4096 whose prompt-guard budget,
# (num_ctx - OLLAMA_NUM_PREDICT) * 0.95, holds the largest prompt estimate
# measured in a chat (12946). Re-derive it when prompts grow (ADR-051).
LOCAL_NUM_CTX_CEILING = 16384
# A remote generation host runs generation only, so nothing there shares the
# model and it keeps the larger default.
REMOTE_NUM_CTX_CEILING = 32768

_MIN_NUM_CTX = 2048
_UNLISTED_MODEL_WINDOW = 8192


def _same_host(a: str, b: str) -> bool:
    """Whether two base URLs reach the same server, reading localhost as
    127.0.0.1."""
    def key(url: str) -> tuple[str, str | None, int | None]:
        parts = urlsplit(url)
        name = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
        return parts.scheme, name, parts.port
    return key(a) == key(b)


def _declared_window(model: str) -> int:
    from src.context.conversation_buffer import MODEL_CONTEXT_WINDOWS

    return MODEL_CONTEXT_WINDOWS.get(model, _UNLISTED_MODEL_WINDOW)


def default_num_ctx(model: str, host: str | None = None) -> int:
    """The num_ctx for `model` on `host` when no preference is saved.

    80% of the model's declared window (MODEL_CONTEXT_WINDOWS, 8192 for an
    unlisted model), capped at the ceiling for the host, at least 2048.
    GET /model reports it, so it never reads the `context_length` preference.
    """
    local = get_ollama_base_url()
    ceiling = LOCAL_NUM_CTX_CEILING if _same_host(host or local, local) else REMOTE_NUM_CTX_CEILING
    return max(_MIN_NUM_CTX, min(int(_declared_window(model) * 0.8), ceiling))


def num_ctx_for(model: str, host: str | None = None) -> int:
    """The num_ctx every chat call to `model` on `host` sends.

    `host` is a base URL; None is the local instance. Resolution order:
      1. The `context_length` preference, on the host that generates replies.
         With a remote generation host, local auxiliary calls ignore it.
      2. default_num_ctx().
    The result is clamped to [2048, declared window], so a preference above
    the model's window clamps: Ollama would silently truncate at the real
    limit (B-QUAL-001).
    """
    from src.core.preferences import get as get_pref

    value = default_num_ctx(model, host)

    if _same_host(host or get_ollama_base_url(), get_generation_base_url()):
        try:
            value = int(get_pref("context_length", None))
        except (TypeError, ValueError):
            pass  # unset or not a number: the computed default stands

    return max(_MIN_NUM_CTX, min(_declared_window(model), value))
