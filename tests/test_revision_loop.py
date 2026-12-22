import json

import pytest

from reviewer.skill.scripts.revision_loop import decide, read, seal, start, write


def draft(tmp, text):
    src = tmp / "paper.md"
    src.write_text(text)
    return src


def reports(folder, quote=None, *, stale=False):
    data = read(folder / "round.json")
    for role in data["roles"]:
        f = [{"title": "Scope", "quote": quote, "explanation": "One cohort."}] if quote else []
        write(folder / "reviews" / f"{role}.json", {
            "role": role, "sha256": "old" if stale else data["sha256"],
            "coverage": "Methods and abstract", "findings": f,
        })


def proposal(folder, *actions):
    return {"sha256": read(folder / "round.json")["sha256"], "actions": list(actions)}


def first(tmp, limit=2):
    folder = start(tmp, draft(tmp, "All populations benefit."), ["methods", "scope"], limit)
    reports(folder, "All populations")
    assert seal(folder) == ["methods/1", "scope/1"]
    action = dict(id="G1", check="Restrict scope to observed data", reason="Single sample",
                  sources=["methods/1", "scope/1"], status="open")
    assert decide(folder, proposal(folder, action)) == ["G1"]
    return folder, action


def test_two_drafts_and_fresh_evidence(tmp_path):
    r1, action = first(tmp_path)
    r2 = start(tmp_path, draft(tmp_path, "In our sample, the mean rose."))
    reports(r2)
    assert seal(r2) == []
    assert "All populations" in (r2 / "changes.diff").read_text()
    assert (r1 / "full_text.md").read_text() == "All populations benefit."
    assert "G1" not in (r2 / "round.json").read_text()
    with pytest.raises(ValueError, match="omitted"):
        decide(r2, proposal(r2))
    action.update(status="resolved", sources=[], verification="Checked abstract against methods")
    for wrong in ["", "All populations"]:
        with pytest.raises(ValueError, match="evidence"):
            decide(r2, proposal(r2, {**action, "evidence": wrong}))
    action.update(evidence="In our sample")
    assert decide(r2, proposal(r2, action)) == []
    with pytest.raises(FileExistsError):
        decide(r2, proposal(r2, action))


@pytest.mark.parametrize(("edit", "error"), [
    (dict(status="dismissed"), "verification"),
    (dict(check="Easier test"), "acceptance"),
    (dict(sources=["unknown/1"]), "unknown"),
])
def test_no_silent_closure(tmp_path, edit, error):
    _, a = first(tmp_path)
    r2 = start(tmp_path, draft(tmp_path, "New words"))
    reports(r2)
    seal(r2)
    with pytest.raises(ValueError, match=error):
        decide(r2, proposal(r2, {**a, "sources": [], **edit}))
    assert not (r2 / "decision.json").exists()


def test_repeat_cycle_and_cap(tmp_path):
    _, a = first(tmp_path)
    with pytest.raises(ValueError, match="repeated"):
        start(tmp_path, tmp_path / "paper.md")
    r2 = start(tmp_path, draft(tmp_path, "New words"))
    reports(r2)
    seal(r2)
    assert decide(r2, proposal(r2, {**a, "sources": [], "status": "blocked"})) == ["G1"]
    with pytest.raises(ValueError, match="budget"):
        start(tmp_path, draft(tmp_path, "Third version"))


def test_require_all_panel_members(tmp_path):
    r = start(tmp_path, draft(tmp_path, "A manuscript"))
    with pytest.raises(FileNotFoundError):
        seal(r)
    assert not (r / "panel.json").exists()


@pytest.mark.parametrize("case", ["changed", "stale", "quote"])
def test_bad_inputs(tmp_path, case):
    r = start(tmp_path, draft(tmp_path, "Observed result"))
    reports(r, "absent" if case == "quote" else "result", stale=case == "stale")
    if case == "changed":
        (r / "full_text.md").write_text("New result")
    error = {"changed": "frozen", "stale": "stale", "quote": "unanchored"}[case]
    with pytest.raises(ValueError, match=error):
        seal(r)
    assert not (r / "panel.json").exists()


def test_untriaged_findings_and_dissent(tmp_path):
    r = start(tmp_path, draft(tmp_path, "Observed result"))
    reports(r, "result")
    seal(r)
    with pytest.raises(ValueError, match="untriaged"):
        decide(r, proposal(r))
    a = dict(id="T", sources=["domain/1", "methods/1", "evidence/1"], status="dismissed",
             reason="Table 1 supports this", check="Check Table 1", dissent="Methods disagrees")
    assert decide(r, proposal(r, a)) == []
    assert read(r / "decision.json")["actions"][0]["dissent"] == "Methods disagrees"
    with pytest.raises(ValueError, match="no open"):
        start(tmp_path, draft(tmp_path, "Another draft"))


def test_panel_size(tmp_path):
    roles = [f"reviewer-{i}" for i in range(16)]
    r = start(tmp_path, draft(tmp_path, "Methods"), roles)
    reports(r, "Methods")
    assert len(seal(r)) == 16
    with pytest.raises(FileExistsError):
        seal(r)


def test_changed_decision_cannot_hide_an_open_action(tmp_path):
    r1, _ = first(tmp_path)
    r2 = start(tmp_path, draft(tmp_path, "Changed passage"))
    reports(r2)
    seal(r2)
    path = r1 / "decision.json"
    earlier = read(path)
    earlier["actions"] = []
    path.write_text(json.dumps(earlier))
    with pytest.raises(ValueError, match="decision history changed"):
        decide(r2, proposal(r2))
    assert not (r2 / "decision.json").exists()


def test_diff_keeps_unterminated_lines_separate(tmp_path):
    first(tmp_path)
    r2 = start(tmp_path, draft(tmp_path, "One population benefits."))
    diff = (r2 / "changes.diff").read_text().splitlines()
    assert "-All populations benefit." in diff
    assert "+One population benefits." in diff
    assert diff.count("\\ No newline at end of file") == 2
