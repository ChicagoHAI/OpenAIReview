"""Unit tests for structural side effects of perturbations.

Covers the span comparison (benchmarks/perturbation/side_effects.py), the
opt-in validator check, and the dataset summary. No network calls.
"""

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from benchmarks.perturbation.analyses.side_effects import (  # noqa: E402
    dangling_references,
    format_markdown,
    summarize,
)
from benchmarks.perturbation.models import Error, Perturbation  # noqa: E402
from benchmarks.perturbation.side_effects import (  # noqa: E402
    find_side_effects,
    structural_side_effects,
)
from benchmarks.perturbation.validate import validate_perturbations  # noqa: E402


def _perturbation(pid, original, perturbed, offset=0):
    return Perturbation(
        perturbation_id=pid,
        span_id="s",
        error=Error.INCORRECT_STATEMENT_EMPIRICAL,
        original=original,
        offset=offset,
        perturbed=perturbed,
        why_wrong="w",
    )


@pytest.mark.parametrize("original, perturbed", [
    ("$a + b \\leq c$", "$a - b \\leq c$"),
    ("x_{i} = 0.5", "x_{i+1} = 0.25"),
    ("Accuracy rises with depth~\\cite{a,b}, see Table~\\ref{t}.",
     "Accuracy falls with depth~\\cite{a,b}, see Table~\\ref{t}."),
    ("\\begin{theorem}\\label{thm} If $n \\geq 4k$ then $P$.\\end{theorem}",
     "\\begin{theorem}\\label{thm} If $n \\geq k^2$ then $P$.\\end{theorem}"),
])
def test_clean_edits_have_no_side_effects(original, perturbed):
    assert structural_side_effects(original, perturbed) == []
    assert not find_side_effects(original, perturbed)


def test_dropped_citation_keys_are_listed():
    effects = find_side_effects(
        "LLMs run on phones~\\cite{brown2020, touvron2023}. FL helps~\\citep[see][]{mcmahan2017}.",
        "LLMs run on phones~\\cite{brown2020}. FL helps.",
    )
    assert effects.citations == ["mcmahan2017", "touvron2023"]
    assert effects.kinds() == ["citations"]
    assert effects.describe() == ["drops 2 citations: mcmahan2017, touvron2023"]


def test_repeated_key_counts_each_occurrence():
    effects = find_side_effects("\\cite{a} and again \\cite{a}", "\\cite{a} and again")
    assert effects.citations == ["a"]


@pytest.mark.parametrize("command", ["ref", "eqref", "cref", "Cref", "autoref", "pageref"])
def test_dropped_cross_reference(command):
    effects = find_side_effects(f"By \\{command}{{eq:main}} the bound holds.", "The bound holds.")
    assert effects.references == ["eq:main"]


def test_dropped_label():
    effects = find_side_effects(
        "\\begin{equation}\\label{eq:loss} L = a + b \\end{equation}",
        "\\begin{equation} L = a - b \\end{equation}",
    )
    assert effects.labels == ["eq:loss"]
    assert structural_side_effects(
        "\\begin{equation}\\label{eq:loss} L = a + b \\end{equation}",
        "\\begin{equation} L = a - b \\end{equation}",
    ) == ["drops 1 label: eq:loss"]


def test_added_keys_are_not_flagged():
    assert not find_side_effects("The bound holds.", "The bound holds by \\ref{eq:x}~\\cite{k}.")


def test_href_and_hyperref_are_not_cross_references():
    assert not find_side_effects("See \\href{https://x.org}{the page}.", "See the page.").references
    assert not find_side_effects("See \\hyperref[sec:a]{above}.", "See above.").references


def test_environment_balance():
    effects = find_side_effects(
        "\\begin{proof} First case. \\end{proof}",
        "\\begin{proof} First case.",
    )
    assert effects.environments == ["proof"]
    assert not find_side_effects(
        "\\begin{proof} First case. \\end{proof}",
        "\\begin{proof} Second case. \\end{proof}",
    ).environments
    # a span that opens an environment closed elsewhere must stay open
    assert not find_side_effects("\\begin{proof} A.", "\\begin{proof} B.").environments


def test_brace_balance_ignores_escaped_braces():
    assert find_side_effects("\\frac{a}{b}", "\\frac{a}{b").braces
    assert not find_side_effects("the set \\{1, 2\\}", "the set \\{1, 3\\}").braces
    assert not find_side_effects("a \\\\ {b}", "a \\\\ {c}").braces


def test_math_delimiter_balance():
    assert find_side_effects("cost is $x$ dollars", "cost is $x dollars").math
    assert find_side_effects("\\[ a = b \\]", "\\[ a = b").math
    assert not find_side_effects("a 5\\% gain, $x$", "a 7\\% gain, $y$").math
    assert not find_side_effects("costs \\$5 and $x$", "costs \\$9 and $x$").math


def test_latex_comments_are_ignored():
    assert not find_side_effects(
        "\\centering\n%\\begin{tabular}{c} \\cite{old}\n\\begin{tabular}{cc}",
        "\\centering\n\\begin{tabular}{cc}",
    )
    # an escaped percent sign is text, not a comment
    effects = find_side_effects("a 5\\% gain~\\cite{k}", "a 5\\% gain")
    assert effects.citations == ["k"]
    # a line break followed by a comment still starts a comment
    assert not find_side_effects("a \\\\% \\cite{hidden}\nb", "a \\\\\nb")


def test_long_key_lists_are_truncated_in_the_description():
    keys = [f"k{i}" for i in range(8)]
    described = structural_side_effects("\\cite{" + ",".join(keys) + "}", "")
    assert described == ["drops 8 citations: k0, k1, k2, k3, k4, ..."]


def test_validator_keeps_default_behaviour():
    paper = "Intro~\\cite{a}. Method."
    p = _perturbation("p1", "Intro~\\cite{a}.", "Intro.")
    valid, rejected = validate_perturbations([p], paper)
    assert [v.perturbation_id for v in valid] == ["p1"]
    assert rejected == []


def test_validator_rejects_side_effects_when_asked():
    paper = "Intro~\\cite{a}. Method uses $a + b$."
    drops = _perturbation("p1", "Intro~\\cite{a}.", "Intro.")
    clean = _perturbation("p2", "$a + b$", "$a - b$", offset=paper.index("$a + b$"))
    valid, rejected = validate_perturbations([drops, clean], paper, reject_side_effects=True)
    assert [v.perturbation_id for v in valid] == ["p2"]
    assert len(rejected) == 1
    assert rejected[0][0].perturbation_id == "p1"
    assert rejected[0][1] == "structural side effects: drops 1 citation: a"


def _row(row_id, category, perturbations, clean="", perturbed=""):
    return {"id": row_id, "error_category": category, "perturbations": perturbations,
            "clean_paper": clean, "perturbed_paper": perturbed}


def test_summarize_counts_by_category_and_respects_scored():
    rows = [
        _row("a__surface", "Surface", [
            {"perturbation_id": "P0", "original": "$a+b$", "perturbed": "$a-b$", "scored": True},
        ]),
        _row("a__claim", "Claim", [
            {"perturbation_id": "P0", "original": "X~\\cite{k1,k2}.", "perturbed": "Y.", "scored": True},
            {"perturbation_id": "P1", "original": "\\label{l} Z", "perturbed": "Z", "scored": "False"},
            {"perturbation_id": "P2", "original": "W holds.", "perturbed": "W fails.", "scored": "True"},
        ]),
    ]
    scored = summarize(rows)
    assert scored["total"] == {"n": 3, "affected": 1, "citations": 1}
    assert scored["per_category"]["Claim"] == {"n": 2, "affected": 1, "citations": 1}
    assert scored["per_category"]["Surface"] == {"n": 1}
    assert scored["rows_affected"] == 1
    assert scored["keys_dropped"] == {"citations": 2, "references": 0, "labels": 0}

    everything = summarize(rows, scored_only=False)
    assert everything["total"]["n"] == 4
    assert everything["total"]["affected"] == 2
    assert everything["keys_dropped"]["labels"] == 1


def test_dangling_references_only_counts_labels_the_edit_removed():
    clean = "\\label{eq:a} A. See \\ref{eq:a} and \\ref{fig:elsewhere}. Later \\label{eq:b} B, by \\ref{eq:b}."
    broken = "A. See \\ref{eq:a} and \\ref{fig:elsewhere}. Later B, by \\ref{eq:b}."
    rows = [
        _row("r1", "Claim", [], clean=clean, perturbed=broken),
        _row("r2", "Claim", [], clean=clean, perturbed=clean),
        _row("r3", "Claim", []),
        _row("r4", "Claim", [], clean=None, perturbed=float("nan")),
    ]
    rows[0]["review_input"] = broken[:broken.index("Later")]
    assert dangling_references(rows) == {
        "rows_with_text": 2, "rows_affected": 1, "labels": 2,
        "rows_affected_in_review_input": 1, "labels_in_review_input": 1,
    }


def test_dangling_references_ignore_commented_labels():
    clean = "% \\label{old}\nSee \\ref{old}."
    assert dangling_references([_row("r", "Claim", [], clean=clean, perturbed="See \\ref{old}.")])["rows_affected"] == 0


def test_empty_dataset_reports_zeros():
    summary = summarize([])
    assert summary["total"] == {}
    assert summary["rows_affected"] == 0
    report = format_markdown(summary, dangling_references([]))
    assert "- Edits checked: 0" in report
    assert "| All | 0 | 0 |" in report


def test_rows_without_perturbations_are_skipped():
    rows = [{"id": "x", "error_category": "Claim"}, {"id": "y", "error_category": "Claim", "perturbations": None}]
    assert summarize(rows)["total"] == {}


def test_markdown_report_has_one_line_per_category():
    rows = [_row("a__claim", "Claim", [
        {"perturbation_id": "P0", "original": "X~\\cite{k}.", "perturbed": "Y.", "scored": True},
    ])]
    report = format_markdown(summarize(rows), dangling_references(rows), n_examples=1)
    assert "| Claim | 1 | 1 (100.0%) | 1 | 0 | 0 | 0 | 0 | 0 |" in report
    assert "| All | 1 | 1 (100.0%) |" in report
    assert "`a__claim` P0" in report
