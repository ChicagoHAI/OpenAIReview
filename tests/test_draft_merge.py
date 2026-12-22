"""Exercise both writers with real text parsing and no provider calls."""
import json
import sys
from unittest.mock import patch

import pytest

from reviewer import cli
from reviewer.models import Comment, ReviewResult
from reviewer.skill.scripts import prepare_workspace, save_viz_json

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


def test_changed_target_keeps_both_progressive_results(tmp_path, monkeypatch, capsys):
    src = tmp_path / "paper.txt"
    src.write_text(OLD)
    target = tmp_path / "paper.json"
    other = '{"paragraphs": [{"index": 0, "text": "Another draft"}], "methods": {}}'

    def review(*args, **kwargs):
        target.write_text(other)
        return (ReviewResult("progressive", "paper", overall_feedback="consolidated"),
                ReviewResult("progressive_full", "paper", overall_feedback="original"))

    monkeypatch.setattr(sys, "argv", ["openaireview", "review", str(src), "--name", "paper",
                                     "--method", "progressive", "--model", "test",
                                     "--output-dir", str(tmp_path)])
    taken = tmp_path / "paper-20261222-120000.json"
    taken.write_text("previous review")
    with patch("reviewer.method_progressive.review_progressive", side_effect=review), \
            patch("reviewer.cli.datetime") as clock:
        clock.now.return_value.strftime.return_value = "20261222-120000"
        cli.main()

    assert target.read_text() == other
    assert taken.read_text() == "previous review"
    saved = tmp_path / "paper-20261222-120000-2.json"
    assert str(saved) in capsys.readouterr().out
    data = json.loads(saved.read_text())
    assert data["slug"] == saved.stem
    assert data["paragraphs"] == [{"index": 0, "text": OLD}]
    assert data["methods"]["progressive__test"]["overall_feedback"] == "consolidated"
    assert data["methods"]["progressive_original__test"]["overall_feedback"] == "original"


def test_skill_checks_destination_before_findings_and_rechecks_at_save(tmp_path, monkeypatch, capsys):
    (tmp_path / "metadata.json").write_text(json.dumps({"slug": "paper", "title": "Toy"}))
    (tmp_path / "full_text.md").write_text(NEW)
    other = json.dumps({"paragraphs": [{"index": 0, "text": OLD}], "methods": {}})
    target = tmp_path / "paper_skill.json"
    target.write_text(other)
    args = ["save", str(tmp_path), "--output-dir", str(tmp_path), "--slug-suffix"]
    monkeypatch.setattr(sys, "argv", [*args, "_skill", "--check-only"])
    with pytest.raises(SystemExit):
        save_viz_json.main()
    assert "Different manuscript" in capsys.readouterr().err
    assert target.read_text() == other

    chosen = tmp_path / "paper_v2.json"
    monkeypatch.setattr(sys, "argv", [*args, "_v2", "--check-only"])
    save_viz_json.main()
    assert str(chosen) in capsys.readouterr().out
    assert not chosen.exists()

    chosen.write_text(other)
    (tmp_path / "final_issues.json").write_text("[]")
    monkeypatch.setattr(sys, "argv", [*args, "_v2"])
    with pytest.raises(SystemExit):
        save_viz_json.main()
    assert chosen.read_text() == other


@pytest.mark.parametrize("cli_first", [True, False])
def test_skill_and_cli_share_ocr_draft(tmp_path, monkeypatch, cli_first):
    src = tmp_path / "extracted.md"
    src.write_text('---\ntitle: "Toy"\nocr_engine: "fixture"\n---\n\n' + NEW)
    monkeypatch.setattr(sys, "argv", ["prepare", str(src), "--slug", "paper",
                                      "--output-dir", str(tmp_path)])
    prepare_workspace.main()
    workspace = tmp_path / "paper_review"
    quote = "two independent cohorts"
    (workspace / "final_issues.json").write_text(json.dumps([{"quote": quote}]))

    def run_cli():
        monkeypatch.setattr(sys, "argv", ["openaireview", "review", str(src), "--name", "paper",
                                         "--method", "zero_shot", "--output-dir", str(tmp_path)])
        result = ReviewResult("zero_shot", "paper", [Comment("Test", quote, "", "technical", 1)])
        with patch("reviewer.method_zero_shot.review_zero_shot", return_value=result):
            cli.main()

    def run_skill():
        monkeypatch.setattr(sys, "argv", ["save", str(workspace), "--output-dir", str(tmp_path)])
        save_viz_json.main()

    for writer in ((run_cli, run_skill) if cli_first else (run_skill, run_cli)):
        writer()

    data = json.loads((tmp_path / "paper.json").read_text())
    assert len(data["methods"]) == 2
    assert data["paragraphs"][-1] == {"index": 2, "text": cli.OCR_DISCLAIMER}
    for method in data["methods"].values():
        assert method["comments"][0]["paragraph_index"] == 1
        assert quote in data["paragraphs"][1]["text"]
