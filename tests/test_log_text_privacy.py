"""
tests/test_log_text_privacy.py

Writers other than the coaching filter that log what happened to a reply:
the deviation log, the vision log, and the post-generation pipeline's lines
in the rotating app log. A reply that draws on the vault is vault content,
and so is model output about it, so each writer keeps lengths, counts and
labels and drops the text. Each check has a control that the same writer
did log, so an absent sentinel is not an absent entry.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

from src.llm import vision_service
from src.llm.post_gen_pipeline import run_post_gen_pipeline
from src.safety import deviation_detector


def _lines(path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _today_log(log_dir):
    return log_dir / f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.log"


# ---------------------------------------------------------------------------
# logs/deviation/
# ---------------------------------------------------------------------------


def test_deviation_log_takes_evidence_length_not_text(tmp_path):
    with patch.object(deviation_detector, "_LOG_DIR", tmp_path):
        deviation_detector._log_detection("SENTINEL_CLASS", "YES", 0.5, 37, "default")
    [log_file] = tmp_path.glob("*.log")
    [entry] = _lines(log_file)
    assert entry["evidence_len"] == 37
    assert entry["pattern_class"] == "SENTINEL_CLASS"
    assert "error_type" not in entry


def _detect_with_second_pass(monkeypatch, tmp_path, chat):
    """Run detect() end to end with ollama.chat replaced by `chat`."""
    monkeypatch.setenv("EMBER_DEVIATION_DETECTION", "true")
    monkeypatch.setattr(deviation_detector, "_LOG_DIR", tmp_path)
    monkeypatch.setattr("ollama.chat", chat)
    deviation_detector.detect("The plan holds as written.", "default")
    [log_file] = tmp_path.glob("*.log")
    return log_file.read_text(encoding="utf-8"), _lines(log_file)


def test_second_pass_failure_is_logged_as_error_without_its_message(tmp_path, monkeypatch, caplog):
    def _boom(**kwargs):
        raise RuntimeError("SENTINEL_EXCEPTION")

    with caplog.at_level("INFO"):
        content, entries = _detect_with_second_pass(monkeypatch, tmp_path, _boom)
    assert "SENTINEL" not in content
    assert "SENTINEL" not in caplog.text
    # Control: the failed second passes were logged, as errors, not as NO.
    assert entries
    assert all(e["result"] == "ERROR" and e["error_type"] == "RuntimeError" for e in entries)
    assert any(m.startswith("[DEVIATION] Second pass failed") for m in caplog.messages)


def test_second_pass_no_is_logged_as_no_without_error_type(tmp_path, monkeypatch):
    """Control for the error entry: a real NO answer is not marked as an error."""
    def _no(**kwargs):
        return {"message": {"content": "NO. Nothing matches."}, "done_reason": "stop"}

    _, entries = _detect_with_second_pass(monkeypatch, tmp_path, _no)
    assert entries
    assert all(e["result"] == "NO" and "error_type" not in e for e in entries)
    assert all(e["evidence_len"] == len("NO. Nothing matches.") for e in entries)


# ---------------------------------------------------------------------------
# logs/vision/
# ---------------------------------------------------------------------------


def test_vision_success_logs_description_length_not_text(tmp_path, monkeypatch):
    monkeypatch.setattr(vision_service, "_LOG_DIR", tmp_path)
    description = "A photograph of SENTINEL_DESCRIPTION on a table."
    monkeypatch.setattr("ollama.chat", lambda **kwargs: {"message": {"content": description}})
    vision_service.VisionService(model="synthetic-vl").analyze(["fake_b64_image"])

    content = _today_log(tmp_path).read_text(encoding="utf-8")
    assert "SENTINEL_DESCRIPTION" not in content
    success = next(e for e in _lines(_today_log(tmp_path)) if e["event"] == "vision_success")
    assert success["description_chars"] == len(description)


def test_vision_failure_logs_exception_type_not_message(tmp_path, monkeypatch):
    monkeypatch.setattr(vision_service, "_LOG_DIR", tmp_path)

    def _boom(**kwargs):
        raise RuntimeError("SENTINEL_EXCEPTION")

    monkeypatch.setattr("ollama.chat", _boom)
    vision_service.VisionService(model="synthetic-vl").analyze(["fake_b64_image"])

    content = _today_log(tmp_path).read_text(encoding="utf-8")
    assert "SENTINEL_EXCEPTION" not in content
    failure = next(e for e in _lines(_today_log(tmp_path)) if e["event"] == "vision_failure")
    assert failure["exception_type"] == "RuntimeError"


def test_vision_log_drops_fields_outside_its_allowlist(tmp_path, monkeypatch):
    monkeypatch.setattr(vision_service, "_LOG_DIR", tmp_path)
    vision_service._log_vision("synthetic_event", description_preview="SENTINEL_TEXT",
                               model="SENTINEL_MODEL")
    content = _today_log(tmp_path).read_text(encoding="utf-8")
    assert "SENTINEL_TEXT" not in content
    # Control: an allowlisted field in the same call is written.
    assert "SENTINEL_MODEL" in content


# ---------------------------------------------------------------------------
# Rotating app log: post-generation pipeline
# ---------------------------------------------------------------------------


def test_postgen_stripped_sources_and_urls_are_logged_as_counts(caplog):
    reply = ("The plan holds (source: SENTINEL_SOURCE). "
             "See https://fake.example/SENTINEL_PATH for more.")
    with caplog.at_level("INFO"):
        run_post_gen_pipeline(
            reply,
            intent_class="general",
            web_search_autonomous=True,
            used_web_search=False,
            used_vault=False,
            used_vision=False,
            web_items=[],
            vault_sources=None,
            user_message="Synthetic question.",
            memory_items=[],
            state_items=[],
        )
    assert "SENTINEL" not in caplog.text
    # Control: both strip lines were written, with the counts, so the check
    # covered them.
    assert "[POSTGEN] stripped fabricated sources: 1" in caplog.messages
    assert "[POSTGEN] stripped fabricated urls (1 stripped, 0 kept)" in caplog.messages
