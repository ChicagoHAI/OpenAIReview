# Perturbation Benchmark (v2)

Benchmark for evaluating how well LLM reviewers detect **seeded errors** in mathematical papers. The pipeline takes real arxiv papers, injects controlled perturbations, runs automated reviews, and measures recall.

## Pipeline

```
extract → generate → validate → inject → review → score
```

1. **Extract** (`extract.py`): Identify candidate math spans (equations, symbols) in the paper.
2. **Generate** (`generate.py`): Use an LLM to create perturbations for each candidate span.
3. **Validate** (`validate.py`): Check that perturbations are valid (original exists, no overlaps, no garbled text).
4. **Inject** (`inject.py`): Apply valid perturbations to produce a corrupted paper.
5. **Review**: Run `openaireview review` on the corrupted paper with each (model, method) combination.
6. **Score** (`score.py`): Compare review comments against the perturbation manifest using fuzzy substring matching + LLM-as-judge.

## Error Types

### Surface errors
Minimal single-token edits to math expressions:
- `operator_or_sign` — flip `+`/`-`, `≤`/`≥`, `∪`/`∩`
- `symbol_binding` — swap a symbol (`α`→`β`)
- `index_or_subscript` — change sub/superscript (`x_i`→`x_{i+1}`)
- `numeric_parameter` — change a number (`0.5`→`0.25`)

### Formal errors
Deeper structural corruptions to definitions, theorems, and proofs:
- `def_wrong`, `thm_wrong_condition`, `thm_wrong_conclusion`, `thm_wrong_scope`
- `proof_wrong_direction`, `proof_missing_case`, `proof_wrong_assumption`, `proof_mismatch`

## Quick Start

```bash
# Install benchmark dependencies
pip install -e ".[benchmarks]"

# Run a single config (prepare → review → score → report)
python benchmarks/perturbation/run_benchmark.py benchmarks/perturbation/configs/default.yaml

# Run only specific stages
python benchmarks/perturbation/run_benchmark.py configs/default.yaml --stages prepare,review
python benchmarks/perturbation/run_benchmark.py configs/default.yaml --stages score

# Run many domains in one process (workers stay busy across config boundaries)
python benchmarks/perturbation/run_benchmark.py --configs configs/full_*.yaml \
    --parallel-openaireview 2 --parallel-coarse 8
```

`run_benchmark.py` selects a review system per config via the `system:` field
(`openaireview` | `coarse` | `reviewer3`); see `systems/README.md` for setup
of the third-party systems.

## Testing a PR against the benchmark

`pr_eval.py` reviews rows of the published dataset
([ChicagoHAI/openaireview-perturbation](https://huggingface.co/datasets/ChicagoHAI/openaireview-perturbation))
with one code checkout, scores them, and compares two runs. Settings (reviewer
models, judge, subsets) live in `pr_eval.yaml`. Each reviewer model (currently
GPT-6 Luna and Claude Haiku 5.5) reviews every row and gets its own comparison.

On GitHub, a maintainer comments `/benchmark` on a pull request (the paper's
frontier-model rows with text: 34 rows) or `/benchmark smoke` (16 rows, cheaper).
Larger subsets are local only, to keep costs down. The `Benchmark` workflow
reviews those rows with the base branch and with the PR merged into it, then
posts recall per error category with 95% confidence intervals. Read the diff first: the PR's
code runs with the API key. One-time setup: create a `benchmark` environment
with an `OPENROUTER_API_KEY` secret.

Locally:

```bash
pip install -e . datasets rapidfuzz pyyaml
# a second checkout of main to compare against
git worktree add ../OpenAIReview-main main
# from the repo root; results go to ./runs (gitignored), and reruns resume
python benchmarks/perturbation/pr_eval.py run --code-dir ../OpenAIReview-main --out runs/base
python benchmarks/perturbation/pr_eval.py run --out runs/head
python benchmarks/perturbation/pr_eval.py compare runs/base runs/head
```

`--subset` takes `smoke` (default), `small`, `open` (every row with text),
or `full --rebuilt rebuilt.jsonl` after running the dataset's `rebuild.py`.
`--models` runs only the given reviewer models instead of all in the config.

## Configuration

Configs are YAML files in `configs/`. Copy `default.yaml` and edit to create experiment variants. Committed configs serve as the experiment log.

```yaml
system: openaireview        # openaireview | coarse | reviewer3
input_dir: <perturbed papers>
results_dir: benchmarks/perturbation/results
max_tokens: 13000           # truncate each corrupted paper before review

models:
  - openai/gpt-6-luna
  - anthropic/claude-haiku-5.5
methods:
  - zero_shot
  - progressive

score_method: llm           # llm | fuzzy | semantic
score_model: openai/gpt-6-luna   # the paper used google/gemini-3-flash-preview
```

Papers are streamed from the [proof-pile](https://huggingface.co/datasets/hoskinson-center/proof-pile) dataset and binned by word count.

## Results Layout

```
<results_dir>/
  config.yaml                                    # resolved config
  perturb/<error_type>/paper_001/
    paper_001.md                                 # original paper
    paper-001_clean.md                           # clean copy
    paper-001_corrupted.md                       # with injected errors
    paper-001_perturbations.json                 # ground-truth manifest
  <model_slug>/<error_type>/<method>/paper_001/
    review/*.json                                # review results
    score/<score_method>/*_score.json             # recall scores
```

## Reports

Experiment reports are in `reports/`. See `reports/surface_3models_short_medium.md` for the first benchmark run (3 cheap models, 10 papers, surface errors).

### Generating report statistics

After a pipeline run completes, use `generate_report.py` to aggregate results across all papers, models, and methods:

```bash
python benchmarks/perturbation/generate_report.py benchmarks/perturbation/results_short
```

This prints markdown tables to stdout covering:
- Configuration summary
- Ground truth counts by length and error type
- Recall by model × method (split by paper length and overall)
- Recall by error type
- Token usage and cost

The output is meant to be reviewed and edited into a final report in `reports/`.

## Scoring

The scorer uses a two-stage filter:
1. **Fuzzy substring match** — checks if the perturbed text appears (approximately) in the review comment's quote, using normalized text coverage with a 0.75 threshold.
2. **LLM-as-judge** — asks a model to rate whether the reviewer's explanation identifies the same error described in the perturbation's `why_wrong` field (score >= 3/5 = match by default; the paper and `pr_eval.yaml` use >= 4).

## Structural side effects

A perturbation should change what a span claims and leave the rest of it alone. `side_effects.py` compares a span before and after the edit and reports citation keys, cross-references and labels the replacement drops, and changes to the span's `\begin`/`\end`, brace or math-delimiter balance.

```bash
# report on the published dataset (no LLM calls)
python -m benchmarks.perturbation.analyses.side_effects
python -m benchmarks.perturbation.analyses.side_effects --examples 5 --json side_effects.json
```

On the published dataset this flags 372 of 2,337 scored edits (15.9%): 0.2% of Surface edits and about a quarter of Claim and Experimental edits, where the generator rewrites whole passages.

`validate_perturbations(..., reject_side_effects=True)` drops such edits before injection. It is off by default, so existing manifests and results are unchanged. For errors that remove text by design (`missing_case`), a dropped reference can be part of the error, so read the flag there as a report.

## Known Limitations

- The perturb stage targets `n_per_error=2` perturbations per error type (8 total per paper), but the LLM often reuses the same candidate span for both, causing the validator to reject the duplicate. Typical yield is ~4-5 per paper.
- Fuzzy substring matching can miss catches where the reviewer heavily paraphrases the quoted text.
- `cost_usd` from OpenRouter metadata is unreliable for some models (notably qwen).
