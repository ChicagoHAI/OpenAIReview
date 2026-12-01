#!/usr/bin/env python3
"""Run the perturbation benchmark on a code checkout and compare two runs.

Used by .github/workflows/benchmark.yml to show how a pull request changes
recall, and runnable locally:

  # review + score the smoke subset with the code in this checkout
  python benchmarks/perturbation/pr_eval.py run --subset smoke --out runs/head
  # the same rows with another checkout (e.g. a worktree of main)
  python benchmarks/perturbation/pr_eval.py run --subset smoke --code-dir ../main --out runs/base
  # paired comparison as markdown
  python benchmarks/perturbation/pr_eval.py compare runs/base runs/head

Every reviewer model in pr_eval.yaml (`review.models`) is run on every row;
each model's results go to <out>/<model>/ and are compared separately.

Rows come from the Hugging Face dataset named in pr_eval.yaml. Each row's
`review_input` is reviewed with `openaireview review`, and the comments are
scored against the row's scored perturbations with score.py.

`--code-dir` selects only the reviewer code: its `src/` goes first on
PYTHONPATH for the review subprocess. Data loading and scoring always use the
checkout this file lives in, so the code under test cannot change its grading.

Subsets: named lists in pr_eval.yaml (e.g. `smoke`), plus `small` (rows in
the paper's frontier-model subset that have text), `open` (every row whose text
ships with the dataset) and `full` (every row). Rows without text need
`--rebuilt`, a JSONL written by the dataset's rebuild.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
DEFAULT_CONFIG = HERE / "pr_eval.yaml"
REVIEW_TIMEOUT_SEC = 2100
BOOTSTRAP_SAMPLES = 2000
CATEGORIES = ["Surface", "Claim", "Experimental", "Reasoning"]


# ---------------------------------------------------------------------------
# Config and data
# ---------------------------------------------------------------------------

def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text())
    for key in ("dataset", "review", "judge"):
        if key not in cfg:
            raise ValueError(f"{path}: missing `{key}`")
    if not review_models(cfg):
        raise ValueError(f"{path}: set `review.models` (or `review.model`)")
    return cfg


def review_models(cfg: dict) -> list[str]:
    r = cfg["review"]
    return list(r.get("models") or ([r["model"]] if r.get("model") else []))


def model_config(cfg: dict, model: str) -> dict:
    """The config as seen by a single reviewer model's run."""
    review = {k: v for k, v in cfg["review"].items() if k != "models"}
    return {**cfg, "review": {**review, "model": model}}


def model_dir_name(model: str) -> str:
    return model.replace("/", "__")


def config_hash(cfg: dict) -> str:
    """Hash of the settings that affect scores (not the subset lists)."""
    relevant = {k: cfg[k] for k in ("dataset", "review", "judge")}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()[:12]


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open() if line.strip()]


def load_rows(dataset: str, data: Path | None = None, rebuilt: Path | None = None) -> list[dict]:
    """All dataset rows, with rebuilt text filled in where available."""
    if data:
        rows = _read_jsonl(data)
    else:
        from datasets import load_dataset
        rows = [dict(r) for r in load_dataset(dataset, split="test")]
    if rebuilt:
        texts = {r["id"]: r.get("review_input") for r in _read_jsonl(rebuilt)}
        for r in rows:
            if not r.get("review_input") and texts.get(r["id"]):
                r["review_input"] = texts[r["id"]]
    return rows


def select_rows(rows: list[dict], subset: str, cfg: dict,
                ids: list[str] | None = None, limit: int | None = None) -> list[dict]:
    by_id = {r["id"]: r for r in rows}
    if ids:
        wanted = ids
    elif subset == "open":
        wanted = [r["id"] for r in rows if r.get("text_included")]
    elif subset == "full":
        wanted = [r["id"] for r in rows]
    elif subset == "small":
        # Rows also run with frontier models in the paper. Rows without text
        # are dropped unless --rebuilt filled them in.
        frontier = [r for r in rows if _as_bool(r.get("in_frontier_subset"))]
        wanted = [r["id"] for r in frontier if r.get("review_input")]
        if len(wanted) < len(frontier):
            print(f"small: skipping {len(frontier) - len(wanted)} rows without paper text "
                  f"(pass --rebuilt to include them)", file=sys.stderr)
    elif subset in (cfg.get("subsets") or {}):
        wanted = cfg["subsets"][subset]
    else:
        raise ValueError(f"unknown subset {subset!r}; use open, full, or one of "
                         f"{sorted(cfg.get('subsets') or {})}")
    unknown = [i for i in wanted if i not in by_id]
    if unknown:
        raise ValueError(f"rows not in dataset: {unknown}")
    picked = [by_id[i] for i in wanted]
    no_text = [r["id"] for r in picked if not r.get("review_input")]
    if no_text:
        raise ValueError(f"{len(no_text)} rows have no paper text (pass --rebuilt from "
                         f"the dataset's rebuild.py): {no_text[:5]}...")
    return picked[:limit] if limit else picked


def scored_perturbations(row: dict) -> list:
    """The row's scored edits as score.py Perturbation objects."""
    from benchmarks.perturbation.models import Perturbation
    out = []
    for p in row["perturbations"]:
        if not _as_bool(p.get("scored", True)):
            continue
        out.append(Perturbation(
            perturbation_id=p["perturbation_id"],
            span_id="",
            error=p.get("error_subtype", ""),  # not used by scoring
            original=p["original"],
            offset=int(p.get("offset") or 0),
            perturbed=p["perturbed"],
            why_wrong=p["why_wrong"],
        ))
    return out


def _as_bool(v) -> bool:
    return v if isinstance(v, bool) else str(v).lower() == "true"


# ---------------------------------------------------------------------------
# Review + score one row
# ---------------------------------------------------------------------------

def primary_comments(review_json: Path, method: str) -> tuple[list[dict], float]:
    """Comments and cost of the method's main output.

    `progressive` also saves its pre-consolidation comments under a
    `progressive_original__*` key; those are excluded so they are not double
    counted.
    """
    data = json.loads(review_json.read_text())
    for key, block in data.get("methods", {}).items():
        if key.startswith(f"{method}__"):
            return block.get("comments", []), float(block.get("cost_usd") or 0.0)
    raise ValueError(f"{review_json}: no `{method}__*` output")


def review_row(row: dict, row_dir: Path, code_dir: Path, cfg: dict,
               timeout: int = REVIEW_TIMEOUT_SEC) -> Path:
    """Run `openaireview review` from `code_dir` on the row; return its JSON path."""
    paper = row_dir / "paper.md"
    paper.write_text(row["review_input"])
    review_dir = row_dir / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "reviewer.cli", "review", str(paper),
           "--method", cfg["review"]["method"], "--model", cfg["review"]["model"],
           "--output-dir", str(review_dir), "--name", "paper"]
    pythonpath = os.pathsep.join(p for p in (str(code_dir / "src"), os.environ.get("PYTHONPATH")) if p)
    env = {**os.environ, "PYTHONPATH": pythonpath, "PYTHONUNBUFFERED": "1"}
    with (row_dir / "review.log").open("w") as log:
        proc = subprocess.run(cmd, env=env, stdout=log, stderr=subprocess.STDOUT,
                              timeout=timeout, cwd=row_dir)
    if proc.returncode != 0:
        raise RuntimeError(f"review exited {proc.returncode} (see {row_dir / 'review.log'})")
    return review_dir / "paper.json"


def eval_row(row: dict, out_dir: Path, code_dir: Path, cfg: dict) -> dict:
    """Review and score one row, reusing a finished result from an earlier run."""
    row_dir = out_dir / "rows" / row["id"]
    result_path = row_dir / "result.json"
    if result_path.exists():
        return json.loads(result_path.read_text())
    row_dir.mkdir(parents=True, exist_ok=True)

    perturbations = scored_perturbations(row)
    record = {
        "id": row["id"], "arxiv_id": row["arxiv_id"],
        "error_category": row["error_category"], "error_type": row["error_type"],
        "n_scored": len(perturbations), "ok": False, "error": "",
    }
    start = time.time()
    try:
        review_json = review_row(row, row_dir, code_dir, cfg)
        comments, cost = primary_comments(review_json, cfg["review"]["method"])
        from benchmarks.perturbation.score import JUDGE_MAX_TOKENS, score_review
        judge = cfg["judge"]
        result = score_review(perturbations, comments, model=judge["model"], method="llm",
                              threshold=judge["threshold"],
                              substring_gate=judge["substring_gate"],
                              judge_max_tokens=judge.get("max_tokens", JUDGE_MAX_TOKENS))
        record.update(ok=True, n_detected=result.n_detected, detected=result.detected,
                      n_comments=len(comments), review_cost_usd=cost)
    except Exception as e:  # recorded, and retried on the next run
        record["error"] = f"{type(e).__name__}: {e}"
    record["elapsed_s"] = round(time.time() - start, 1)
    if record["ok"]:
        result_path.write_text(json.dumps(record, indent=2))
    return record


def check_judge(judge: dict) -> None:
    """Fail fast if the judge does not answer with a bare 1-5 score.

    score.py counts an unparseable judge reply as "not detected", so a judge
    whose reasoning eats its small token budget would silently zero recall.
    """
    from benchmarks.perturbation.score import JUDGE_MAX_TOKENS, PROMPT
    from reviewer.client import chat
    prompt = PROMPT.format(why_wrong="The sign of the second term was flipped from + to -.",
                           explanation="The second term should be added, not subtracted; "
                                       "with the minus sign the derivation no longer holds.")
    reply, _ = chat(messages=[{"role": "user", "content": prompt}], model=judge["model"],
                    max_tokens=judge.get("max_tokens", JUDGE_MAX_TOKENS))
    if reply.strip() not in {"1", "2", "3", "4", "5"}:
        raise SystemExit(f"Judge {judge['model']} replied {reply!r} instead of a 1-5 score; "
                         "scores would be wrong. Raise judge.max_tokens or pick another judge model.")


def git_sha(path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def cmd_run(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    rows = select_rows(load_rows(cfg["dataset"], args.data, args.rebuilt),
                       args.subset, cfg, args.ids, args.limit)
    models = args.models or review_models(cfg)
    out_dir = args.out.resolve()
    code_dir = args.code_dir.resolve()
    check_judge(cfg["judge"])
    print(f"Reviewing {len(rows)} rows x {len(models)} models ({', '.join(models)}; "
          f"{cfg['review']['method']}) with {code_dir}; {args.parallel} at a time", flush=True)

    # One pool over every (model, row) pair, so a slow model does not idle workers.
    configs = {m: model_config(cfg, m) for m in models}
    records: dict[str, list[dict]] = {m: [] for m in models}
    total = len(rows) * len(models)
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        futures = {pool.submit(eval_row, r, out_dir / model_dir_name(m), code_dir, configs[m]): m
                   for m in models for r in rows}
        done = 0
        for fut in as_completed(futures):
            m, rec = futures[fut], fut.result()
            records[m].append(rec)
            done += 1
            status = (f"{rec['n_detected']}/{rec['n_scored']} detected" if rec["ok"]
                      else f"FAILED {rec['error']}")
            print(f"[{done}/{total}] {m} {rec['id']}: {status}", flush=True)

    order = {r["id"]: i for i, r in enumerate(rows)}
    failed = 0
    for m in models:
        recs = sorted(records[m], key=lambda r: order[r["id"]])
        mcfg = configs[m]
        run = {
            "subset": args.ids and "custom" or args.subset,
            "code_sha": git_sha(code_dir),
            "config_hash": config_hash(mcfg),
            "review": mcfg["review"], "judge": mcfg["judge"],
            "rows": recs,
        }
        model_out = out_dir / model_dir_name(m)
        model_out.mkdir(parents=True, exist_ok=True)
        (model_out / "run.json").write_text(json.dumps(run, indent=2))
        ok = [r for r in recs if r["ok"]]
        det, inj = sum(r["n_detected"] for r in ok), sum(r["n_scored"] for r in ok)
        print(f"{m}: recall {det}/{inj} = {det / inj:.1%} over {len(ok)} rows"
              if inj else f"{m}: no rows finished")
        failed += len(recs) - len(ok)
    if failed:
        print(f"{failed} rows failed; rerun the same command to retry them", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Compare two runs
# ---------------------------------------------------------------------------

def recall(det: int, inj: int) -> float:
    return det / inj if inj else float("nan")


def paired_bootstrap(clusters: list[tuple[int, int, int]], samples: int = BOOTSTRAP_SAMPLES,
                     seed: int = 0) -> tuple[float, float]:
    """95% CI for the change in pooled recall, resampling papers.

    Each cluster is one paper's (base detected, head detected, injected)
    summed over its rows, so the interval reflects how much the difference
    depends on which papers are in the sample.
    """
    if not clusters:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    n = len(clusters)
    deltas = []
    for _ in range(samples):
        b = h = i = 0
        for _ in range(n):
            cb, ch, ci = clusters[rng.randrange(n)]
            b += cb; h += ch; i += ci
        if i:
            deltas.append((h - b) / i)
    deltas.sort()
    return deltas[int(0.025 * len(deltas))], deltas[int(0.975 * len(deltas)) - 1]


def compare_runs(base: dict, head: dict) -> dict:
    """Paired comparison over rows both runs finished."""
    b_rows = {r["id"]: r for r in base["rows"] if r["ok"]}
    h_rows = {r["id"]: r for r in head["rows"] if r["ok"]}
    shared = [i for i in h_rows if i in b_rows]
    all_ids = {r["id"] for r in base["rows"]} | {r["id"] for r in head["rows"]}

    def cell(category: str | None) -> dict | None:
        ids = [i for i in shared if category in (None, h_rows[i]["error_category"])]
        if not ids:
            return None
        per_paper: dict[str, list[int]] = {}
        for i in ids:
            c = per_paper.setdefault(h_rows[i]["arxiv_id"], [0, 0, 0])
            c[0] += b_rows[i]["n_detected"]; c[1] += h_rows[i]["n_detected"]; c[2] += h_rows[i]["n_scored"]
        b, h, n = (sum(c[k] for c in per_paper.values()) for k in range(3))
        lo, hi = paired_bootstrap([tuple(c) for c in per_paper.values()])
        return {"rows": len(ids), "injected": n, "base": recall(b, n), "head": recall(h, n),
                "delta": recall(h - b, n), "ci": (lo, hi)}

    gained = lost = 0
    for i in shared:
        bd, hd = set(b_rows[i]["detected"]), set(h_rows[i]["detected"])
        gained += len(hd - bd); lost += len(bd - hd)
    return {
        "overall": cell(None),
        "by_category": {c: cell(c) for c in CATEGORIES},
        "gained": gained, "lost": lost,
        "excluded": sorted(all_ids - set(shared)),
        "cost": (sum(r.get("review_cost_usd", 0) for r in b_rows.values()),
                 sum(r.get("review_cost_usd", 0) for r in h_rows.values())),
    }


def verdict(overall: dict | None) -> str:
    if not overall:
        return "no rows to compare"
    lo, hi = overall["ci"]
    if lo > 0:
        return "improvement"
    if hi < 0:
        return "regression"
    return "no significant change"


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def _pts(x: float) -> str:
    return f"{100 * x:+.1f}"


def format_markdown(base: dict, head: dict, cmp: dict, title: str | None = None) -> str:
    o = cmp["overall"]
    lines = [title or f"### Perturbation benchmark (`{head['subset']}` subset)", ""]
    if not o:
        lines.append("No rows finished in both runs, so there is nothing to compare.")
    else:
        lines += [
            f"**Verdict: {verdict(o)}.** Recall {_pct(o['base'])} → {_pct(o['head'])} "
            f"({_pts(o['delta'])} pts, 95% CI {_pts(o['ci'][0])} to {_pts(o['ci'][1])}) "
            f"on {o['injected']} injected errors across {o['rows']} benchmark rows.",
            "",
            "| Error category | Errors | Base | This PR | Change (pts) | 95% CI |",
            "|---|---:|---:|---:|---:|---|",
        ]
        for name, c in [*cmp["by_category"].items(), ("**All**", o)]:
            if c:
                lines.append(f"| {name} | {c['injected']} | {_pct(c['base'])} | {_pct(c['head'])} "
                             f"| {_pts(c['delta'])} | {_pts(c['ci'][0])} to {_pts(c['ci'][1])} |")
        lines += [
            "",
            f"Errors caught only by this PR: {cmp['gained']}. Caught only by base: {cmp['lost']}. "
            "Reviews are not deterministic, so some errors flip even between identical runs; "
            "trust the confidence interval, not single flips.",
        ]
    if cmp["excluded"]:
        lines += ["", f"⚠️ {len(cmp['excluded'])} rows failed in one of the runs and were left out: "
                      + ", ".join(f"`{i}`" for i in cmp["excluded"])]
    if base["config_hash"] != head["config_hash"]:
        lines += ["", "⚠️ The two runs used different benchmark settings, so they are not comparable."]
    r, j = head["review"], head["judge"]
    lines += [
        "", "<details><summary>Settings</summary>", "",
        f"- Base code: `{base['code_sha'][:10]}`, this PR (merged into base): `{head['code_sha'][:10]}`",
        f"- Reviewer: `{r['model']}`, method `{r['method']}`",
        f"- Judge: `{j['model']}`, score ≥ {j['threshold']}, substring gate {'on' if j['substring_gate'] else 'off'}",
        f"- Review cost: base ${cmp['cost'][0]:.2f}, this PR ${cmp['cost'][1]:.2f} (judge calls not included)",
        "", "</details>",
    ]
    return "\n".join(lines) + "\n"


def load_runs(path: Path) -> dict[str, dict]:
    """Runs under `path` keyed by reviewer model: one per <model>/run.json,
    or a single run.json directly in `path`."""
    files = [path / "run.json"] if (path / "run.json").exists() else sorted(path.glob("*/run.json"))
    runs = [json.loads(f.read_text()) for f in files]
    return {r["review"]["model"]: r for r in runs}


def format_report(base_runs: dict[str, dict], head_runs: dict[str, dict]) -> str:
    """One comparison section per reviewer model found in both directories."""
    models = [m for m in head_runs if m in base_runs]
    if not models:
        return "### Perturbation benchmark\n\nNo reviewer model has results in both runs.\n"
    subset = head_runs[models[0]]["subset"]
    parts = [f"### Perturbation benchmark (`{subset}` subset)", ""]
    for m in models:
        b, h = base_runs[m], head_runs[m]
        parts.append(format_markdown(b, h, compare_runs(b, h), title=f"#### Reviewer `{m}`"))
    missing = sorted(set(base_runs) ^ set(head_runs))
    if missing:
        parts.append("⚠️ Only one run has results for: " + ", ".join(f"`{m}`" for m in missing) + "\n")
    return "\n".join(parts)


def cmd_compare(args: argparse.Namespace) -> None:
    base_runs, head_runs = load_runs(args.base), load_runs(args.head)
    # Nothing to compare means a run crashed (e.g. bad API key, no credits):
    # fail rather than post an empty report.
    for name, runs, path in (("base", base_runs, args.base), ("head", head_runs, args.head)):
        if not runs:
            raise SystemExit(f"No {name} results in {path}; the {name} run failed before finishing.")
    if not set(base_runs) & set(head_runs):
        raise SystemExit(f"No reviewer model has results in both runs "
                         f"(base: {sorted(base_runs)}, head: {sorted(head_runs)}).")
    md = format_report(base_runs, head_runs)
    if args.markdown:
        args.markdown.write_text(md)
    print(md)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    try:
        from dotenv import load_dotenv
        load_dotenv(REPO_ROOT / ".env")
    except ImportError:
        pass

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="review and score a subset with one code checkout")
    run.add_argument("--subset", default="smoke",
                     help="smoke (default), small, open, full, or a name in the config")
    run.add_argument("--ids", nargs="+", help="explicit row ids instead of a subset")
    run.add_argument("--limit", type=int, help="only the first N rows")
    run.add_argument("--code-dir", type=Path, default=REPO_ROOT,
                     help="checkout whose reviewer code is tested (default: this one)")
    run.add_argument("--out", type=Path, required=True, help="output directory; reruns resume")
    run.add_argument("--parallel", type=int, default=4)
    run.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    run.add_argument("--data", type=Path, help="local JSONL export instead of the Hub")
    run.add_argument("--rebuilt", type=Path, help="JSONL from the dataset's rebuild.py")
    run.add_argument("--models", nargs="+", help="reviewer models (default: review.models in the config)")
    run.set_defaults(func=cmd_run)

    cmp = sub.add_parser("compare", help="paired comparison of two runs")
    cmp.add_argument("base", type=Path)
    cmp.add_argument("head", type=Path)
    cmp.add_argument("--markdown", type=Path, help="also write the report here")
    cmp.set_defaults(func=cmd_compare)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
