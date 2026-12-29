"""Unit tests for the context window around a section (no API calls)."""

import re

import pytest

from reviewer.utils import build_window_context


def _sections(n, words=1500):
    """Sections whose words name their section and position, e.g. s3w0 ... s3w1499."""
    return [([i], " ".join(f"s{i}w{w}" for w in range(words))) for i in range(n)]


def _shown(context):
    return [int(i) for i in re.findall(r"\[section (\d+)\]", context)]


def test_everything_is_kept_when_it_fits():
    context = build_window_context(_sections(10, words=5), 5)
    assert _shown(context) == [0, 1, 2, 3, 4, 5, 6, 7]
    assert ">>> [section 5]" in context


@pytest.mark.parametrize("idx", range(10))
def test_over_budget_keeps_current_and_nearest(idx):
    sections = _sections(10)
    context = build_window_context(sections, idx, max_tokens=6000)
    shown = _shown(context)
    assert len(context) <= 6000 * 4
    assert sections[idx][1] in context
    # A contiguous run that includes the nearest neighbour, in paper order
    assert shown == list(range(shown[0], shown[-1] + 1))
    assert (idx - 1 if idx else 1) in shown


def test_partial_earlier_section_keeps_its_end():
    context = build_window_context(_sections(6), 5, max_tokens=4000)
    assert _shown(context) == [4, 5]
    assert "s4w1499" in context and "s4w0 " not in context


def test_partial_later_section_keeps_its_start():
    context = build_window_context(_sections(6), 0, max_tokens=4000)
    assert _shown(context) == [0, 1]
    assert "s1w0 " in context and "s1w1499" not in context


def test_current_section_larger_than_budget():
    context = build_window_context(_sections(3), 1, max_tokens=100)
    assert context.startswith(">>> [section 1] s1w0 ")
    assert len(context) == 400
