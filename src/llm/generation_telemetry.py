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
done=true (cloud: the provider's stop event arrived).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import httpx

from src.core.config import get_ember_generation_debug

logger = logging.getLogger("ember.telemetry")

VERSION_TIMEOUT_S = 2.0
_TERMINATORS = (".", "!", "?", '"', "'", ")", "]", "*", "`")

_versions: dict[str, str] = {}
_versions_lock = threading.Lock()


def enabled() -> bool:
    return get_ember_generation_debug()


def ollama_version(host: str) -> str:
    """The Ollama server version at `host`, or "unknown".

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


def _get(obj: Any, name: str) -> Any:
    """Read a field from a dict or an ollama response object."""
    if obj is None:
        return None
    try:
        return obj.get(name)
    except Exception:
        return getattr(obj, name, None)


def _ns_to_ms(value: Any) -> str:
    return "na" if value is None else str(int(value) // 1_000_000)


def _na(value: Any) -> str:
    return "na" if value is None else str(value)


def outcome_of(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    return f"error type={type(exc).__name__}"


def log_ollama_call(
    *,
    tag: str,
    step: str,
    host: str,
    request: dict,
    response: Any,
    ms: int,
    outcome: str = "ok",
    endpoint: str = "/api/chat",
) -> None:
    """One [GEN_CALL] line for an Ollama call. `request` is the chat kwargs
    or raw JSON body sent; `response` the reply (or final stream chunk), or
    None when the call raised."""
    if not enabled():
        return
    options = request.get("options") or {}
    think = request["think"] if "think" in request else "unset"
    logger.info(
        "[GEN_CALL] tag=%s step=%s outcome=%s provider=ollama ollama=%s host=%s "
        "endpoint=%s stream=%s model=%s num_ctx=%s num_predict=%s think=%s "
        "done_reason=%s prompt_eval=%s eval=%s load_ms=%s total_ms=%s ms=%d "
        "stream_clean=%s",
        tag, step.replace(" ", "_"), outcome, ollama_version(host), host,
        endpoint, "true" if request.get("stream") else "false",
        request.get("model"), options.get("num_ctx", "unset"),
        options.get("num_predict", "unset"), think,
        _na(_get(response, "done_reason")), _na(_get(response, "prompt_eval_count")),
        _na(_get(response, "eval_count")), _ns_to_ms(_get(response, "load_duration")),
        _ns_to_ms(_get(response, "total_duration")), ms,
        "true" if _get(response, "done") is True else "false",
    )


def log_cloud_call(
    *,
    tag: str,
    step: str,
    provider: str,
    endpoint: str,
    model: str,
    max_tokens: Any,
    stream: bool,
    stop_reason: Any,
    input_tokens: Any,
    output_tokens: Any,
    ms: int,
    stream_clean: bool,
    outcome: str = "ok",
) -> None:
    """One [GEN_CALL] line for a cloud provider call."""
    if not enabled():
        return
    logger.info(
        "[GEN_CALL] tag=%s step=%s outcome=%s provider=%s endpoint=%s stream=%s "
        "model=%s max_tokens=%s done_reason=%s prompt_eval=%s eval=%s ms=%d "
        "stream_clean=%s",
        tag, step.replace(" ", "_"), outcome, provider, endpoint,
        "true" if stream else "false", model, _na(max_tokens), _na(stop_reason),
        _na(input_tokens), _na(output_tokens), ms, "true" if stream_clean else "false",
    )


class OllamaCall:
    """Context manager around one Ollama call: logs one [GEN_CALL] line on
    exit when telemetry is on. The caller sets `.response` to the reply, or
    for a stream to each chunk as it arrives, so the final chunk is logged.
    An exception propagates unchanged; a stream closed by its consumer
    (GeneratorExit) is logged as outcome=closed.

        with telemetry.OllamaCall(tag="GEN", step="answer", host=h, request=kw) as call:
            call.response = client.chat(**kw)
    """

    def __init__(self, *, tag: str, step: str, host: str, request: dict) -> None:
        self.tag = tag
        self.step = step
        self.host = host
        self.request = request
        self.response: Any = None
        self._start = 0.0

    def __enter__(self) -> "OllamaCall":
        self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            outcome = "ok"
        elif issubclass(exc_type, GeneratorExit):
            outcome = "closed"
        else:
            outcome = outcome_of(exc)
        log_ollama_call(
            tag=self.tag, step=self.step, host=self.host, request=self.request,
            response=self.response, ms=elapsed_ms(self._start), outcome=outcome)
        return False


class CloudCall:
    """Context manager around one cloud provider call: logs one [GEN_CALL]
    line on exit when telemetry is on. The caller fills `stop_reason`,
    `input_tokens` and `output_tokens` from the reply or stream events, and
    sets `clean` once the provider's final event (or reply) arrived."""

    def __init__(self, *, tag: str, step: str, provider: str, endpoint: str,
                 model: str, max_tokens: Any, stream: bool) -> None:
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
        self._start = 0.0

    def __enter__(self) -> "CloudCall":
        self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            outcome = "ok"
        elif issubclass(exc_type, GeneratorExit):
            outcome = "closed"
        else:
            outcome = outcome_of(exc)
        log_cloud_call(
            tag=self.tag, step=self.step, provider=self.provider, endpoint=self.endpoint,
            model=self.model, max_tokens=self.max_tokens, stream=self.stream,
            stop_reason=self.stop_reason, input_tokens=self.input_tokens,
            output_tokens=self.output_tokens, ms=elapsed_ms(self._start),
            stream_clean=self.clean, outcome=outcome)
        return False


def timed_chat(call: Callable[..., Any], *, tag: str, step: str, host: str, **chat_kwargs) -> Any:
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
        "true" if after_text.rstrip().endswith(_TERMINATORS) else "false",
    )


def elapsed_ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)
