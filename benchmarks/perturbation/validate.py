"""Validate perturbations before injection.

Checks:
1. Perturbed text differs from original
2. No two perturbations target overlapping text spans
3. Replacement won't create garbled text at boundaries
4. (opt-in) Replacement keeps the span's citations, cross-references, labels
   and LaTeX balance
"""

from .models import Perturbation
from .side_effects import structural_side_effects

def _replacement_creates_garbage(
    paper_text: str, idx: int, original: str, perturbed: str,
) -> bool:
    """Check if the replacement would create garbled text at boundaries.

    Catches cases where the perturbed text extends beyond the original
    and collides with the text that follows.
    """
    after = paper_text[idx + len(original):idx + len(original) + 20]
    # If perturbed ends with a closing delimiter but the original didn't,
    # and the next text starts with a continuation, it's garbled
    if perturbed.endswith("$") and not original.endswith("$"):
        # Check if what follows also has $ — would create $$
        if after.lstrip().startswith("$") or after.lstrip().startswith("\\"):
            return True
    return False

def validate_perturbations(
    perturbations: list[Perturbation],
    paper_text: str,
    reject_side_effects: bool = False,
) -> tuple[list[Perturbation], list[tuple[Perturbation, str]]]:
    """Validate perturbations against the paper text.

    With `reject_side_effects`, also drops perturbations whose replacement
    removes citation keys, cross-references or labels, or changes the span's
    begin/end, brace or math-delimiter balance.

    Returns (valid, rejected) where rejected is a list of (perturbation, reason).
    """
    valid: list[Perturbation] = []
    rejected: list[tuple[Perturbation, str]] = []
    occupied: list[tuple[int, int]] = []

    # Process larger spans first so theorems/proofs take priority over
    # surface-level equations contained within them
    ordered = sorted(perturbations, key=lambda p: len(p.original), reverse=True)

    for p in ordered:
        idx = p.offset

        # Check 1: perturbed differs from original
        if p.original == p.perturbed:
            rejected.append((p, "perturbed text is identical to original"))
            continue

        # Check 2: no overlapping spans
        span_end = idx + len(p.original)
        overlap = False
        for occ_start, occ_end in occupied:
            if idx < occ_end and span_end > occ_start:
                overlap = True
                break
        if overlap:
            rejected.append((p, f"overlaps with an already-selected perturbation at [{idx}:{span_end}]"))
            continue

        # Check 3: replacement won't create garbled text
        if _replacement_creates_garbage(paper_text, idx, p.original, p.perturbed):
            rejected.append((p, "replacement would create garbled text at boundaries"))
            continue

        # Check 4 (opt-in): the edit changes the claim, not the span's structure
        if reject_side_effects:
            effects = structural_side_effects(p.original, p.perturbed)
            if effects:
                rejected.append((p, "structural side effects: " + "; ".join(effects)))
                continue

        # Check 5: quick LLM check to make sure perturbation is good quality?

        occupied.append((idx, span_end))
        valid.append(p)

    return valid, rejected