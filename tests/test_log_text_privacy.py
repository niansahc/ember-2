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


def test_deviation_log_records_evidence_length_not_text(tmp_path):
    evidence = "YES. The reply said SENTINEL_EVIDENCE."
    with patch.object(deviation_detector, "_LOG_DIR", tmp_path):
        deviation_detector._log_detection("SENTINEL_CLASS", "YES", 0.5, evidence, "default")
    [log_file] = tmp_path.glob("*.log")
    content = log_file.read_text(encoding="utf-8")
    assert "SENTINEL_EVIDENCE" not in content
    [entry] = _lines(log_file)
    assert entry["evidence_len"] == len(evidence)
    # Control: a label from the same entry is found by the same check.
    assert "SENTINEL_CLASS" in content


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
    # Control: both strip lines were written, so the check covered them.
    assert any(m.startswith("[POSTGEN] stripped fabricated sources") for m in caplog.messages)
    assert any(m.startswith("[POSTGEN] stripped fabricated urls") for m in caplog.messages)
