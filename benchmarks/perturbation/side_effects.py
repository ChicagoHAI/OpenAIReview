"""Structural side effects of a perturbation.

A perturbation is meant to change what a span claims. This module reports what
else the replacement changed in the span's LaTeX: citation keys,
cross-references and labels that are gone, and ``\\begin``/``\\end`` pairs,
braces or math delimiters that no longer balance the way they did.

Only losses and balance changes are reported. A replacement that adds a
citation or a reference is not flagged. LaTeX comments are ignored.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

_OPT = r"(?:\s*\[[^\]]*\])*"
_CITE = re.compile(r"\\[A-Za-z]*cite[A-Za-z]*\*?" + _OPT + r"\s*\{([^}]*)\}")
_REF = re.compile(
    r"\\(?:eq|c|C|auto|page|name|v|V|sub|labelc)?ref\*?" + _OPT + r"\s*\{([^}]*)\}"
)
_LABEL = re.compile(r"\\label\s*\{([^}]*)\}")
_BEGIN = re.compile(r"\\begin\s*\{([^}]*)\}")
_END = re.compile(r"\\end\s*\{([^}]*)\}")


@dataclass
class SideEffects:
    """What a replacement changed besides the intended error."""
    citations: list[str] = field(default_factory=list)      # citation keys dropped
    references: list[str] = field(default_factory=list)     # \ref-style targets dropped
    labels: list[str] = field(default_factory=list)         # \label names dropped
    environments: list[str] = field(default_factory=list)   # environments whose balance changed
    braces: bool = False                                    # net { } count changed
    math: bool = False                                      # $ parity or \[ \( balance changed

    def __bool__(self) -> bool:
        return bool(self.citations or self.references or self.labels
                    or self.environments or self.braces or self.math)

    def kinds(self) -> list[str]:
        """Names of the non-empty fields, in a fixed order."""
        return [name for name in ("citations", "references", "labels",
                                  "environments", "braces", "math")
                if getattr(self, name)]

    def describe(self) -> list[str]:
        """One short sentence per kind of side effect."""
        out = []
        for noun, keys in (("citation", self.citations),
                           ("cross-reference", self.references),
                           ("label", self.labels)):
            if keys:
                shown = ", ".join(keys[:5]) + (", ..." if len(keys) > 5 else "")
                out.append(f"drops {len(keys)} {noun}{'' if len(keys) == 1 else 's'}: {shown}")
        if self.environments:
            out.append("changes \\begin/\\end balance: " + ", ".join(self.environments))
        if self.braces:
            out.append("changes brace balance")
        if self.math:
            out.append("changes math delimiter balance")
        return out


def _strip_comments(text: str) -> str:
    """Remove LaTeX comments: an unescaped ``%`` up to the end of its line."""
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            out.append(text[i:i + 2])
            i += 2
        elif ch == "%":
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _keys(pattern: re.Pattern, text: str) -> Counter:
    keys: Counter = Counter()
    for group in pattern.findall(text):
        keys.update(k.strip() for k in group.split(",") if k.strip())
    return keys


def _dropped(pattern: re.Pattern, original: str, perturbed: str) -> list[str]:
    return sorted((_keys(pattern, original) - _keys(pattern, perturbed)).elements())


def _open_environments(text: str) -> dict[str, int]:
    net = Counter(_BEGIN.findall(text))
    net.subtract(_END.findall(text))
    return {name: n for name, n in net.items() if n}


def _delimiters(text: str) -> tuple[int, int, int]:
    """Net unescaped braces, count of unescaped ``$``, net ``\\[``/``\\(`` openers."""
    braces = dollars = display = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in "[(":
                display += 1
            elif nxt in "])":
                display -= 1
            i += 2
            continue
        if ch == "{":
            braces += 1
        elif ch == "}":
            braces -= 1
        elif ch == "$":
            dollars += 1
        i += 1
    return braces, dollars, display


def find_side_effects(original: str, perturbed: str) -> SideEffects:
    """Compare a span before and after an edit."""
    original, perturbed = _strip_comments(original), _strip_comments(perturbed)
    before, after = _open_environments(original), _open_environments(perturbed)
    b0, d0, m0 = _delimiters(original)
    b1, d1, m1 = _delimiters(perturbed)
    return SideEffects(
        citations=_dropped(_CITE, original, perturbed),
        references=_dropped(_REF, original, perturbed),
        labels=_dropped(_LABEL, original, perturbed),
        environments=sorted(name for name in set(before) | set(after)
                            if before.get(name, 0) != after.get(name, 0)),
        braces=b0 != b1,
        math=d0 % 2 != d1 % 2 or m0 != m1,
    )


def structural_side_effects(original: str, perturbed: str) -> list[str]:
    """Descriptions of the side effects of replacing `original` with `perturbed`.

    Empty when the edit keeps the span's citations, cross-references, labels
    and LaTeX balance.
    """
    return find_side_effects(original, perturbed).describe()
