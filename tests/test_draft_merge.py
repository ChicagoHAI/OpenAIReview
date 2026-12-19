"""Exercise both writers with real text parsing and no provider calls."""
import json
import sys
from unittest.mock import patch

import pytest

from reviewer import cli
from reviewer.models import Comment, ReviewResult
from reviewer.skill.scripts import save_viz_json

OLD = "The pilot used a single cohort."
NEW = "Method description. " * 8 + "\n\n" + "We used two independent cohorts. " * 5


@pytest.fixture(params=["cli", "skill"])
def write(request, monkeypatch, tmp_path):
    src = tmp_path / "full_text.md"
    out = tmp_path / "out"

    def run(text, method, slug="paper"):
        src.write_text(text)
        quote = "two independent cohorts" if text == NEW else "a single cohort"
        if request.param == "skill":
            (tmp_path / "metadata.json").write_text(json.dumps({"slug": slug, "title": "Toy"}))
            (tmp_path / "final_issues.json").write_text(json.dumps([{"quote": quote}]))
            monkeypatch.setattr(sys, "argv", ["save", str(tmp_path), "--output-dir",
                                              str(out), "--method-key", method])
            save_viz_json.main()
        else:
            result = ReviewResult("zero_shot", slug, [
                Comment("Cohort", quote, "Check", "technical", int(text == NEW))
            ], model=method)
            monkeypatch.setattr(sys, "argv", ["openaireview", "review", str(src),
                "--name", slug, "--method", "zero_shot", "--model", method,
                "--output-dir", str(out)])
            with patch("reviewer.method_zero_shot.review_zero_shot", return_value=result):
                cli.main()
        return out / f"{slug}.json"
    return run


@pytest.mark.parametrize("key", ["alpha", "beta"])
def test_reject_changed_draft(write, key, capsys):
    target = write(OLD, "alpha")
    before = target.read_bytes()
    with pytest.raises(SystemExit) as exc:
        write(NEW, key)
    assert exc.value.code != 0
    assert "paragraph" in capsys.readouterr().err.lower()
    assert target.read_bytes() == before


def test_same_draft_preserves_methods(write):
    write(OLD, "alpha")
    target = write(OLD, "beta")
    assert len(json.loads(target.read_text())["methods"]) == 2


def test_new_slug_anchors_correctly(write):
    target = write(OLD, "alpha")
    before = target.read_bytes()
    data = json.loads(write(NEW, "beta", "paper-v2").read_text())
    c = next(iter(data["methods"].values()))["comments"][0]
    assert c["paragraph_index"] == 1
    assert c["quote"] in data["paragraphs"][1]["text"]
    assert target.read_bytes() == before


@pytest.mark.parametrize("invalid", ["{", "{}", '{"paragraphs": [], "methods": []}'])
def test_invalid_target_is_not_overwritten(write, invalid):
    target = write(OLD, "alpha")
    target.write_text(invalid)
    with pytest.raises(SystemExit) as exc:
        write(OLD, "beta")
    assert exc.value.code != 0
    assert target.read_text() == invalid
