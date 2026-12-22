"""Offline round bookkeeping for the optional OpenAIReview revision workflow."""
import argparse
import difflib
import hashlib
import json
import re
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def snapshot(folder):
    meta = read(folder / "round.json")
    data = (folder / "full_text.md").read_bytes()
    require(digest(data) == meta["sha256"], "frozen draft changed")
    return meta, data.decode("utf-8")


def start(root, source, roles=None, limit=None):
    """Start a new panel. Input is the full, normalized text of this draft."""
    data = source.read_bytes()
    text = data.decode("utf-8")
    require(nonempty(text), "empty draft")
    sha = digest(data)
    folders = sorted(root.glob("round-[0-9][0-9]"))
    number = len(folders) + 1
    previous_decision = None
    if folders:
        old, previous = snapshot(folders[-1])
        require(old["number"] == number - 1, "missing round")
        require(roles is None and limit is None, "set panel and budget at initialization only")
        roles, limit = old["roles"], old["limit"]
        require(number <= limit, "round budget exhausted")
        decision = (folders[-1] / "decision.json").read_bytes()
        record = json.loads(decision)
        require(record["sha256"] == old["sha256"], "stale prior decision")
        require(any(a["status"] in ("open", "blocked") for a in record["actions"]),
                "no open actions")
        previous_decision = digest(decision)
        require(all(snapshot(p)[0]["sha256"] != sha for p in folders), "repeated draft")
    else:
        roles = ["domain", "methods", "evidence"] if roles is None else roles
        limit = 2 if limit is None else limit
        require(2 <= limit <= 99, "choose a budget of 2 to 99 reviews")
        require(2 <= len(roles) == len(set(roles)) and all(
            re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", r) for r in roles), "invalid panel")
    folder = root / f"round-{number:02d}"
    folder.mkdir(parents=True)
    (folder / "reviews").mkdir()
    (folder / "full_text.md").write_bytes(data)
    write(folder / "round.json", dict(number=number, sha256=sha, roles=roles,
                                      limit=limit, prior_decision_sha256=previous_decision))
    if folders:
        diff = difflib.unified_diff(previous.splitlines(True), text.splitlines(True),
                                    fromfile="previous", tofile="current")
        with (folder / "changes.diff").open("x", encoding="utf-8") as output:
            for line in diff:
                output.write(line)
                if not line.endswith("\n"):
                    output.write("\n\\ No newline at end of file\n")
    return folder


def seal(folder):
    """Collect all independent reports before giving the chair any history."""
    meta, text = snapshot(folder)
    reports, findings = {}, {}
    for role in meta["roles"]:
        r = read(folder / "reviews" / f"{role}.json")
        require(r.get("role") == role and r.get("sha256") == meta["sha256"], "stale report")
        require(nonempty(r.get("coverage")) and isinstance(r.get("findings"), list),
                "missing coverage or findings")
        for i, f in enumerate(r["findings"], 1):
            require(all(nonempty(f.get(k)) for k in ("title", "explanation", "quote"))
                    and f["quote"] in text, f"unanchored finding by {role}")
            findings[f"{role}/{i}"] = f
        reports[role] = r
    write(folder / "panel.json", dict(sha256=meta["sha256"], reports=reports, findings=findings))
    return list(findings)


def decide(folder, proposal):
    """Validate coverage and evidence. The chair evaluates scientific correctness."""
    meta, text = snapshot(folder)
    panel = read(folder / "panel.json")
    require(panel["sha256"] == proposal.get("sha256") == meta["sha256"], "stale decision")
    actions = proposal.get("actions")
    require(isinstance(actions, list), "missing actions")
    old, used = {}, set()
    expected = meta["prior_decision_sha256"]
    for n in reversed(range(1, meta["number"])):
        prev = folder.parent / f"round-{n:02d}"
        raw = (prev / "decision.json").read_bytes()
        require(digest(raw) == expected, "decision history changed")
        record = json.loads(raw)
        prior_meta, _ = snapshot(prev)
        require(prior_meta["sha256"] == record["sha256"], "draft history changed")
        expected = prior_meta["prior_decision_sha256"]
        used.update(a["id"] for a in record["actions"])
        if n == meta["number"] - 1:
            old = {a["id"]: a for a in record["actions"] if a["status"] in ("open", "blocked")}
    ids, covered = set(), set()
    for a in actions:
        key, status, sources = a["id"], a["status"], a["sources"]
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key) and key not in ids,
                "invalid or duplicate id")
        require(status in ("open", "blocked", "resolved", "dismissed"), "invalid status")
        require(isinstance(sources, list) and set(sources) <= panel["findings"].keys(),
                "unknown finding")
        require(nonempty(a.get("check")) and nonempty(a.get("reason")), "missing check or reason")
        if key in old:
            require(a["check"] == old[key]["check"], "cannot silently change the acceptance check")
            require(status != "dismissed", "prior actions need verification")
        else:
            require(sources and key not in used and status != "resolved", "unsupported new action")
        if status == "resolved":
            require(nonempty(a.get("evidence")) and a["evidence"] in text
                    and nonempty(a.get("verification")), "missing current evidence or verification")
        covered.update(sources)
        ids.add(key)
    require(covered == panel["findings"].keys(), "untriaged finding")
    require(old.keys() <= ids, "prior action omitted")
    write(folder / "decision.json", proposal)
    return [a["id"] for a in actions if a["status"] in ("open", "blocked")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    start_cmd = cmds.add_parser("start")
    start_cmd.add_argument("root", type=Path)
    start_cmd.add_argument("source", type=Path)
    start_cmd.add_argument("--roles", nargs="+")
    start_cmd.add_argument("--limit", type=int)
    cmds.add_parser("seal").add_argument("folder", type=Path)
    chair = cmds.add_parser("decide")
    chair.add_argument("folder", type=Path)
    chair.add_argument("proposal", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "start":
            print(start(args.root, args.source, args.roles, args.limit))
        elif args.command == "seal":
            print("Finding IDs", seal(args.folder))
        else:
            print("Unresolved IDs", decide(args.folder, read(args.proposal)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
