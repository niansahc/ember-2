"""
src/llm/generation_telemetry.py

Opt-in per-call telemetry for model calls, behind EMBER_GENERATION_DEBUG
(src/core/config.get_ember_generation_debug). Off by default; when off, every
wrapper here calls straight through and logs nothing.

Two line kinds, labels and numbers only, never prompt or reply text:

    [GEN_CALL] tag=GEN step=answer outcome=ok provider=ollama ollama=0.40.18
        host=http://127.0.0.1:11434 endpoint=/api/chat stream=false
        model=qwen3:8b num_ctx=32768 num_predict=2048 think=False
        done_reason=stop prompt_eval=561 eval=1081 load_ms=3400
        total_ms=5600 ms=5612 stream_clean=true
    [POSTGEN_LEN] step=coaching_filter before=154 after=85 ends_terminated=false

A request field the caller did not send is logged as `unset` (Ollama then
applies its own default). A response field Ollama did not return is `na`.
Durations are Ollama's own (nanoseconds, logged in ms); `ms` is the wall
time the caller waited. `stream_clean` is true when the final chunk had
done=true (cloud: the provider's stop event arrived, or a non-streaming
reply returned).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import httpx

from src.core.config import get_ember_generation_debug, get_ollama_base_url

logger = logging.getLogger("ember.telemetry")

VERSION_TIMEOUT_S = 2.0
_TERMINATORS = (".", "!", "?", '"', "'", ")", "]", "*", "`")

_versions: dict[str, str] = {}
_versions_lock = threading.Lock()


def enabled() -> bool:
    return get_ember_generation_debug()


def ollama_version(host: str) -> str:
    """The Ollama server version at `host`, or "unknown". A blocking GET on
    a cache miss: async callers look it up off the event loop and pass it to
    OllamaCall as `version`.

    Only a successful lookup is cached, so a server that was down at the
    first call is asked again on the next one.
    """
    with _versions_lock:
        cached = _versions.get(host)
    if cached:
        return cached
    try:
        resp = httpx.get(f"{host.rstrip('/')}/api/version", timeout=VERSION_TIMEOUT_S)
        version = str(resp.json().get("version") or "unknown")
    except Exception:
        return "unknown"
    if version != "unknown":
        with _versions_lock:
            _versions[host] = version
    return version


def _na(value: Any) -> str:
    return "na" if value is None else str(value)


def _flag(value: bool) -> str:
    return "true" if value else "false"


def outcome_of(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    return f"error type={type(exc).__name__}"


def elapsed_ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


class _TimedCall:
    """Times one model call and, when telemetry is on, logs one [GEN_CALL]
    line on exit. An exception propagates unchanged; a stream closed by its
    consumer (GeneratorExit) is logged as outcome=closed."""

    _start = 0.0

    def __enter__(self):
        self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not enabled():
            return False
        if exc_type is None:
            outcome = "ok"
        elif issubclass(exc_type, GeneratorExit):
            outcome = "closed"
        else:
            outcome = outcome_of(exc)
        self._log(outcome, elapsed_ms(self._start), exc_type is None)
        return False

    def _log(self, outcome: str, ms: int, returned: bool) -> None:
        raise NotImplementedError


class OllamaCall(_TimedCall):
    """One Ollama call. `request` is the chat kwargs or raw JSON body sent;
    the caller sets `.response` to the reply, or for a stream to each chunk
    as it arrives, so the final chunk is logged. `host` defaults to the
    local instance.

        with telemetry.OllamaCall(tag="GEN", step="answer", host=h, request=kw) as call:
            call.response = client.chat(**kw)
    """

    def __init__(self, *, tag: str, step: str, request: dict,
                 host: str | None = None, version: str | None = None) -> None:
        self.tag = tag
        self.step = step
        self.request = request
        self.host = host
        self.version = version
        self.response: Any = None

    def _log(self, outcome: str, ms: int, returned: bool) -> None:
        host = self.host or get_ollama_base_url()
        request = self.request
        options = request.get("options") or {}
        response = {} if self.response is None else self.response

        def ns_to_ms(name: str) -> str:
            value = response.get(name)
            return "na" if value is None else str(int(value) // 1_000_000)

        logger.info(
            "[GEN_CALL] tag=%s step=%s outcome=%s provider=ollama ollama=%s host=%s "
            "endpoint=/api/chat stream=%s model=%s num_ctx=%s num_predict=%s think=%s "
            "done_reason=%s prompt_eval=%s eval=%s load_ms=%s total_ms=%s ms=%d "
            "stream_clean=%s",
            self.tag, self.step.replace(" ", "_"), outcome,
            self.version or ollama_version(host), host,
            _flag(request.get("stream")), request.get("model"),
            options.get("num_ctx", "unset"), options.get("num_predict", "unset"),
            request["think"] if "think" in request else "unset",
            _na(response.get("done_reason")), _na(response.get("prompt_eval_count")),
            _na(response.get("eval_count")), ns_to_ms("load_duration"),
            ns_to_ms("total_duration"), ms, _flag(response.get("done") is True),
        )


class CloudCall(_TimedCall):
    """One cloud provider call. The caller fills `stop_reason`,
    `input_tokens` and `output_tokens` from the reply or stream events; a
    stream also sets `clean` once the provider's final event arrived."""

    def __init__(self, *, provider: str, endpoint: str, model: str, max_tokens: Any,
                 stream: bool, tag: str = "GEN", step: str = "answer") -> None:
        self.tag = tag
        self.step = step
        self.provider = provider
        self.endpoint = endpoint
        self.model = model
        self.max_tokens = max_tokens
        self.stream = stream
        self.stop_reason: Any = None
        self.input_tokens: Any = None
        self.output_tokens: Any = None
        self.clean = False

    def _log(self, outcome: str, ms: int, returned: bool) -> None:
        logger.info(
            "[GEN_CALL] tag=%s step=%s outcome=%s provider=%s endpoint=%s stream=%s "
            "model=%s max_tokens=%s done_reason=%s prompt_eval=%s eval=%s ms=%d "
            "stream_clean=%s",
            self.tag, self.step.replace(" ", "_"), outcome, self.provider, self.endpoint,
            _flag(self.stream), self.model, _na(self.max_tokens), _na(self.stop_reason),
            _na(self.input_tokens), _na(self.output_tokens), ms,
            _flag(self.clean or (returned and not self.stream)),
        )


def timed_chat(call: Callable[..., Any], *, tag: str, step: str,
               host: str | None = None, **chat_kwargs) -> Any:
    """call(**chat_kwargs) inside an OllamaCall."""
    with OllamaCall(tag=tag, step=step, host=host, request=chat_kwargs) as logged:
        logged.response = call(**chat_kwargs)
    return logged.response


def log_text_step(step: str, before: str | None, after: str | None) -> None:
    """One [POSTGEN_LEN] line for a step that may replace reply text."""
    if not enabled():
        return
    before_text = before or ""
    after_text = after or ""
    logger.info(
        "[POSTGEN_LEN] step=%s before=%d after=%d ends_terminated=%s",
        step, len(before_text), len(after_text),
        _flag(after_text.rstrip().endswith(_TERMINATORS)),
    )
