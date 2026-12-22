"""Unit tests for progressive checkpoint/resume (mocked API, no real calls)."""

import json

import pytest

from reviewer import method_progressive as mp

USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "model": "test-model"}


def _document():
    # Three ~6000-char paragraphs -> three passages (merge target is 8000).
    parts = []
    for marker in ("PASSAGEONE", "PASSAGETWO", "PASSAGETHREE"):
        parts.append((marker + " technical content here. ") * 200)
    return "\n\n".join(parts)


class FakeChat:
    """Stands in for chat(): answers by prompt type, optionally crashes."""

    def __init__(self, crash_on_deep_check=None):
        self.crash_on_deep_check = crash_on_deep_check
        self.deep_check_prompts = []
        self.summary_calls = 0

    def __call__(self, messages, model=None, **kwargs):
        prompt = messages[0]["content"]
        if "maintaining a concise running summary" in prompt:
            self.summary_calls += 1
            return f"summary-v{self.summary_calls}", dict(USAGE)
        if "complete list of issues" in prompt:
            return "[]", dict(USAGE)  # consolidation falls back to originals
        if "high-level feedback" in prompt:
            return "overall feedback", dict(USAGE)
        # Deep-check call
        self.deep_check_prompts.append(prompt)
        if self.crash_on_deep_check == len(self.deep_check_prompts):
            raise RuntimeError("simulated rate-limit crash")
        comment = [{
            "title": "Possible issue",
            "quote": "technical content here",
            "explanation": "something looks off",
            "type": "technical",
        }]
        return json.dumps(comment), dict(USAGE)


def _run(monkeypatch, fake, checkpoint_dir, document=None):
    monkeypatch.setattr(mp, "chat", fake)
    return mp.review_progressive(
        "test-paper", document or _document(),
        model="test-model", checkpoint_dir=checkpoint_dir,
    )


def test_crash_then_resume_skips_completed_passages(monkeypatch, tmp_path):
    # First run crashes on the second passage's deep-check.
    crashing = FakeChat(crash_on_deep_check=2)
    with pytest.raises(RuntimeError, match="simulated"):
        _run(monkeypatch, crashing, tmp_path)

    checkpoints = list(tmp_path.glob("*.json"))
    assert len(checkpoints) == 1
    saved = json.loads(checkpoints[0].read_text())
    assert saved["next_passage"] == 1
    assert saved["running_summary"] == "summary-v1"
    assert len(saved["comments"]) == 1

    # Rerun: passage 1 is not rechecked, summary is restored as context.
    resumed = FakeChat()
    result, full = _run(monkeypatch, resumed, tmp_path)
    assert len(resumed.deep_check_prompts) == 2
    assert "summary-v1" in resumed.deep_check_prompts[0]
    assert len(full.comments) == 3  # 1 restored + 2 new
    assert result.overall_feedback == "overall feedback"

    # Successful run cleans up its checkpoint.
    assert list(tmp_path.glob("*.json")) == []


def test_changed_document_does_not_resume(monkeypatch, tmp_path):
    crashing = FakeChat(crash_on_deep_check=2)
    with pytest.raises(RuntimeError, match="simulated"):
        _run(monkeypatch, crashing, tmp_path)

    # Same slug/model but different document: checkpoint must be ignored.
    changed = _document().replace("PASSAGEONE", "REWRITTENX")
    fresh = FakeChat()
    _run(monkeypatch, fresh, tmp_path, document=changed)
    assert len(fresh.deep_check_prompts) == 3


def test_corrupt_checkpoint_is_ignored(monkeypatch, tmp_path):
    (tmp_path / "test-paper-progressive-deadbeef.json").write_text("not json")
    fake = FakeChat()
    result, full = _run(monkeypatch, fake, tmp_path)
    assert len(fake.deep_check_prompts) == 3
    assert len(full.comments) == 3
