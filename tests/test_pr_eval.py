"""Unit tests for the PR benchmark runner (benchmarks/perturbation/pr_eval.py).

No network or LLM calls: these cover row selection, picking the consolidated
comments out of a review JSON, and the paired comparison and its report.
"""

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from benchmarks.perturbation import pr_eval  # noqa: E402

CFG = {"dataset": "x", "review": {"model": "m", "method": "progressive"},
       "judge": {"model": "j", "threshold": 4, "substring_gate": True},
       "subsets": {"tiny": ["a__surface"]}}


def _row(rid, text=True):
    return {"id": rid, "arxiv_id": rid.split("__")[0], "text_included": text,
            "review_input": "paper text" if text else None, "perturbations": []}


def test_select_rows_named_open_and_missing_text():
    rows = [_row("a__surface"), _row("b__claim_theoretical"), _row("c__logic", text=False)]
    assert [r["id"] for r in pr_eval.select_rows(rows, "tiny", CFG)] == ["a__surface"]
    assert [r["id"] for r in pr_eval.select_rows(rows, "open", CFG)] == ["a__surface", "b__claim_theoretical"]
    with pytest.raises(ValueError, match="no paper text"):
        pr_eval.select_rows(rows, "full", CFG)
    with pytest.raises(ValueError, match="unknown subset"):
        pr_eval.select_rows(rows, "nope", CFG)


def test_small_subset_keeps_frontier_rows_with_text():
    rows = [_row("a__surface"), _row("b__claim_theoretical"), _row("c__logic", text=False)]
    rows[0]["in_frontier_subset"] = True
    rows[2]["in_frontier_subset"] = True
    assert [r["id"] for r in pr_eval.select_rows(rows, "small", CFG)] == ["a__surface"]


def test_scored_perturbations_skips_unscored():
    row = {"perturbations": [
        {"perturbation_id": "P1", "original": "a", "perturbed": "b", "why_wrong": "w",
         "offset": "3", "scored": True, "error_subtype": "operator_or_sign"},
        {"perturbation_id": "P2", "original": "a", "perturbed": "b", "why_wrong": "w",
         "offset": 5, "scored": "False"},
    ]}
    ps = pr_eval.scored_perturbations(row)
    assert [p.perturbation_id for p in ps] == ["P1"]
    assert ps[0].offset == 3


def test_primary_comments_ignores_preconsolidation(tmp_path):
    review = {"methods": {
        "progressive_original__m": {"comments": [{"quote": "x"}] * 5, "cost_usd": 9},
        "progressive__m": {"comments": [{"quote": "y"}], "cost_usd": 0.5},
    }}
    path = tmp_path / "paper.json"
    path.write_text(json.dumps(review))
    comments, cost = pr_eval.primary_comments(path, "progressive")
    assert comments == [{"quote": "y"}] and cost == 0.5


def _run(rows, config_hash="h"):
    return {"subset": "smoke", "code_sha": "abc", "config_hash": config_hash,
            "review": CFG["review"], "judge": CFG["judge"], "rows": rows}


def _rec(rid, cat, detected, n, ok=True):
    return {"id": rid, "arxiv_id": rid.split("__")[0], "error_category": cat, "ok": ok,
            "n_scored": n, "n_detected": len(detected), "detected": detected,
            "review_cost_usd": 1.0}


def test_compare_pairs_rows_and_counts_flips():
    base = _run([_rec("a__surface", "Surface", ["P1"], 4),
                 _rec("b__claim", "Claim", ["P1", "P2"], 4),
                 _rec("c__logic", "Reasoning", [], 2, ok=False)])
    head = _run([_rec("a__surface", "Surface", ["P1", "P2", "P3"], 4),
                 _rec("b__claim", "Claim", ["P2"], 4),
                 _rec("c__logic", "Reasoning", ["P1"], 2)])
    cmp = pr_eval.compare_runs(base, head)
    o = cmp["overall"]
    assert o["injected"] == 8 and o["rows"] == 2           # c__logic failed in base: excluded
    assert o["base"] == pytest.approx(3 / 8) and o["head"] == pytest.approx(4 / 8)
    assert cmp["gained"] == 2 and cmp["lost"] == 1
    assert cmp["excluded"] == ["c__logic"]
    assert cmp["by_category"]["Reasoning"] is None
    assert cmp["by_category"]["Surface"]["delta"] == pytest.approx(0.5)


def test_bootstrap_ci_and_verdict():
    # Every paper improves by 2 of 10, so every resample shows +20 pts.
    lo, hi = pr_eval.paired_bootstrap([(3, 5, 10)] * 6)
    assert lo == pytest.approx(0.2) and hi == pytest.approx(0.2)
    assert pr_eval.verdict({"ci": (0.01, 0.1)}) == "improvement"
    assert pr_eval.verdict({"ci": (-0.1, -0.01)}) == "regression"
    assert pr_eval.verdict({"ci": (-0.05, 0.05)}) == "no significant change"


def test_markdown_flags_config_mismatch_and_failures():
    base = _run([_rec("a__surface", "Surface", ["P1"], 4)], config_hash="h1")
    head = _run([_rec("a__surface", "Surface", ["P1", "P2"], 4),
                 _rec("b__claim", "Claim", [], 3, ok=False)], config_hash="h2")
    md = pr_eval.format_markdown(base, head, pr_eval.compare_runs(base, head))
    assert "Recall 25.0% → 50.0%" in md
    assert "different benchmark settings" in md
    assert "`b__claim`" in md


def test_review_models_and_model_config():
    cfg = {**CFG, "review": {"models": ["a/x", "b/y"], "method": "progressive"}}
    assert pr_eval.review_models(cfg) == ["a/x", "b/y"]
    assert pr_eval.review_models(CFG) == ["m"]
    mc = pr_eval.model_config(cfg, "b/y")
    assert mc["review"] == {"model": "b/y", "method": "progressive"}
    assert pr_eval.config_hash(mc) != pr_eval.config_hash(pr_eval.model_config(cfg, "a/x"))
    assert pr_eval.model_dir_name("b/y") == "b__y"


def test_report_has_one_section_per_model(tmp_path):
    def write(root, model, rows):
        d = root / pr_eval.model_dir_name(model)
        d.mkdir(parents=True)
        run = _run(rows)
        run["review"] = {"model": model, "method": "progressive"}
        (d / "run.json").write_text(json.dumps(run))
    for model in ("a/x", "b/y"):
        write(tmp_path / "base", model, [_rec("a__surface", "Surface", ["P1"], 4)])
        write(tmp_path / "head", model, [_rec("a__surface", "Surface", ["P1", "P2"], 4)])
    write(tmp_path / "head", "c/z", [_rec("a__surface", "Surface", [], 4)])
    md = pr_eval.format_report(pr_eval.load_runs(tmp_path / "base"), pr_eval.load_runs(tmp_path / "head"))
    assert md.count("#### Reviewer") == 2 and "`a/x`" in md and "`b/y`" in md
    assert md.count("Recall 25.0% → 50.0%") == 2
    assert "Only one run has results for: `c/z`" in md


def test_compare_fails_without_results(tmp_path):
    import argparse
    (tmp_path / "base").mkdir(); (tmp_path / "head").mkdir()
    args = argparse.Namespace(base=tmp_path / "base", head=tmp_path / "head", markdown=None)
    with pytest.raises(SystemExit, match="No base results"):
        pr_eval.cmd_compare(args)
