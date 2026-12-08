"""Report structural side effects in the perturbation benchmark dataset.

For every injected edit, checks whether the replacement also drops citation
keys, cross-references or labels, or changes the span's begin/end, brace or
math-delimiter balance (`benchmarks/perturbation/side_effects.py`). For rows
that carry text, it also counts references in the perturbed paper whose label
was removed by an edit. No LLM calls.

Usage:
    python -m benchmarks.perturbation.analyses.side_effects
    python -m benchmarks.perturbation.analyses.side_effects --all
    python -m benchmarks.perturbation.analyses.side_effects --data rows.jsonl --json out.json --examples 5

By default only edits that count toward recall (`scored`) are reported; `--all`
includes edits that fall outside `review_input`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from benchmarks.perturbation.side_effects import (  # noqa: E402
    _LABEL,
    _REF,
    _keys,
    _strip_comments,
    find_side_effects,
)

DATASET = "ChicagoHAI/openaireview-perturbation"
KINDS = ("citations", "references", "labels", "environments", "braces", "math")
KIND_LABELS = {
    "citations": "drops a citation",
    "references": "drops a cross-reference",
    "labels": "drops a label",
    "environments": "changes begin/end balance",
    "braces": "changes brace balance",
    "math": "changes math delimiter balance",
}


def _as_bool(value) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() == "true"


def _text(row: dict, key: str) -> str:
    """The row's text column, or "" for rows whose license keeps the text out."""
    value = row.get(key)
    return value if isinstance(value, str) else ""


def load_rows(dataset: str = DATASET, data: Path | None = None) -> list[dict]:
    if data:
        return [json.loads(line) for line in data.open() if line.strip()]
    from datasets import load_dataset
    return [dict(r) for r in load_dataset(dataset, split="test")]


def summarize(rows: list[dict], scored_only: bool = True) -> dict:
    """Count edits with side effects, overall and per error category."""
    per_category: dict[str, Counter] = {}
    total: Counter = Counter()
    dropped: Counter = Counter()
    rows_affected = 0
    examples = []
    for row in rows:
        category = row.get("error_category") or row.get("error_type") or "unknown"
        counts = per_category.setdefault(category, Counter())
        row_hit = False
        perturbations = row.get("perturbations")
        for p in [] if perturbations is None else perturbations:
            if scored_only and not _as_bool(p.get("scored", True)):
                continue
            effects = find_side_effects(p["original"], p["perturbed"])
            for c in (counts, total):
                c["n"] += 1
            if not effects:
                continue
            row_hit = True
            for c in (counts, total):
                c["affected"] += 1
                c.update(effects.kinds())
            dropped["citations"] += len(effects.citations)
            dropped["references"] += len(effects.references)
            dropped["labels"] += len(effects.labels)
            examples.append({
                "row": row.get("id"),
                "perturbation_id": p.get("perturbation_id"),
                "error_subtype": p.get("error_subtype"),
                "original_chars": len(p["original"]),
                "perturbed_chars": len(p["perturbed"]),
                "side_effects": effects.describe(),
            })
        rows_affected += row_hit
    examples.sort(key=lambda e: e["perturbed_chars"] - e["original_chars"])
    return {
        "scored_only": scored_only,
        "n_rows": len(rows),
        "rows_affected": rows_affected,
        "total": dict(total),
        "per_category": {k: dict(v) for k, v in sorted(per_category.items())},
        "keys_dropped": dict(dropped),
        "examples": examples,
    }


def dangling_references(rows: list[dict]) -> dict:
    """References whose label exists in the clean paper but not in the perturbed one.

    Counted over the whole perturbed paper and over `review_input`, the part
    review systems are given.
    """
    out = {"rows_with_text": 0, "rows_affected": 0, "labels": 0,
           "rows_affected_in_review_input": 0, "labels_in_review_input": 0}
    for row in rows:
        clean, perturbed = _text(row, "clean_paper"), _text(row, "perturbed_paper")
        if not clean or not perturbed:
            continue
        out["rows_with_text"] += 1
        perturbed = _strip_comments(perturbed)
        removed = set(_keys(_LABEL, _strip_comments(clean))) - set(_keys(_LABEL, perturbed))
        lost = removed & set(_keys(_REF, perturbed))
        seen = removed & set(_keys(_REF, _strip_comments(_text(row, "review_input"))))
        out["rows_affected"] += bool(lost)
        out["labels"] += len(lost)
        out["rows_affected_in_review_input"] += bool(seen)
        out["labels_in_review_input"] += len(seen)
    return out


def _pct(part: int, whole: int) -> str:
    return f"{part} ({100 * part / whole:.1f}%)" if whole else "0"


def format_markdown(summary: dict, dangling: dict, n_examples: int = 0) -> str:
    total = summary["total"]
    n = total.get("n", 0)
    scope = "scored edits" if summary["scored_only"] else "all edits"
    lines = [
        f"### Structural side effects ({scope})",
        "",
        f"- Edits checked: {n}",
        f"- Edits with a side effect: {_pct(total.get('affected', 0), n)}",
        f"- Rows with at least one: {summary['rows_affected']} of {summary['n_rows']}",
        f"- Keys dropped: {summary['keys_dropped'].get('citations', 0)} citations, "
        f"{summary['keys_dropped'].get('references', 0)} cross-references, "
        f"{summary['keys_dropped'].get('labels', 0)} labels",
        f"- Rows with text whose perturbed paper references a removed label: "
        f"{dangling['rows_affected']} of {dangling['rows_with_text']} ({dangling['labels']} labels); "
        f"inside review_input: {dangling['rows_affected_in_review_input']} "
        f"({dangling['labels_in_review_input']} labels)",
        "",
        "| Error category | Edits | With a side effect | " + " | ".join(KIND_LABELS[k] for k in KINDS) + " |",
        "| --- | --- | --- | " + " | ".join("---" for _ in KINDS) + " |",
    ]
    for category, counts in summary["per_category"].items():
        cn = counts.get("n", 0)
        lines.append(f"| {category} | {cn} | {_pct(counts.get('affected', 0), cn)} | "
                     + " | ".join(str(counts.get(k, 0)) for k in KINDS) + " |")
    lines.append(f"| All | {n} | {_pct(total.get('affected', 0), n)} | "
                 + " | ".join(str(total.get(k, 0)) for k in KINDS) + " |")
    if n_examples:
        lines += ["", "Largest deletions:", ""]
        for e in summary["examples"][:n_examples]:
            lines.append(f"- `{e['row']}` {e['perturbation_id']} ({e['error_subtype']}): "
                         f"{e['original_chars']} -> {e['perturbed_chars']} chars; "
                         + "; ".join(e["side_effects"]))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dataset", default=DATASET, help="Hugging Face dataset id")
    parser.add_argument("--data", type=Path, help="local JSONL with the dataset rows, instead of --dataset")
    parser.add_argument("--all", action="store_true", help="include edits outside review_input")
    parser.add_argument("--examples", type=int, default=0, help="list the N largest deletions")
    parser.add_argument("--json", type=Path, help="also write the full summary to this file")
    args = parser.parse_args()

    rows = load_rows(args.dataset, args.data)
    summary = summarize(rows, scored_only=not args.all)
    dangling = dangling_references(rows)
    print(format_markdown(summary, dangling, args.examples))
    if args.json:
        args.json.write_text(json.dumps({**summary, "dangling_references": dangling}, indent=2))


if __name__ == "__main__":
    main()
