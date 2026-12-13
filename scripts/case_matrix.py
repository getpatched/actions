"""Supplemental source comparisons. Never create candidate or release evidence here."""
import json
from applicability import check_cases
import os
import re
import subprocess
import tarfile
from collections import Counter

NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
CASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+/-]{0,127}")
MAX_CASES = 20000


def unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("Duplicate matrix field")
    return dict(items)


def load(root, target, recipe_path):
    folder = f"ci/{target}"
    config, hook = [root / folder / name for name in ("test-matrix.json", "coverage.sh")]
    if all(not p.exists() and not p.is_symlink() for p in (config, hook)):
        return []
    for path in (config, hook):
        if not recipe_path(root, f"{folder}/{path.name}").read_text().strip():
            raise ValueError(f"Empty {path.name}")
    doc = json.loads(config.read_text(), object_pairs_hook=unique)
    if (not isinstance(doc, dict) or set(doc) != {"schemaVersion", "profiles"}
            or type(doc["schemaVersion"]) is not int or doc["schemaVersion"] != 1
            or not isinstance(doc["profiles"], list) or not 1 <= len(doc["profiles"]) <= 8):
        raise ValueError("Expected test matrix v1 with 1 to 8 supplemental profiles")
    names = set()
    for profile in doc["profiles"]:
        if (not isinstance(profile, dict) or set(profile) != {"name", "features", "minimum"}
                or not isinstance(profile["name"], str) or not NAME.fullmatch(profile["name"])
                or profile["name"] in names or type(profile["minimum"]) is not int
                or not 1 <= profile["minimum"] <= MAX_CASES or not isinstance(profile["features"], list)
                or not 1 <= len(profile["features"]) <= 16
                or not all(isinstance(s, str) and NAME.fullmatch(s) for s in profile["features"])
                or len(set(profile["features"])) != len(profile["features"])):
            raise ValueError("Invalid or duplicate supplemental profile")
        names.add(profile["name"])
    return doc["profiles"]


def parse(text, minimum):
    """Only retain bounded case IDs, statuses and machine-readable reasons."""
    cases = {}
    errors = set()
    started = False
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) not in (2, 3) or not CASE.fullmatch(fields[1]):
            errors.add("invalid record")
            continue
        kind, key = fields[:2]
        if kind == "case" and len(fields) == 2:
            if started or key in cases or len(cases) >= MAX_CASES:
                errors.add("invalid inventory")
            else:
                cases[key] = {"status": "missing"}
            continue
        started = True
        if key not in cases or cases[key]["status"] != "missing":
            errors.add("unexpected or duplicate outcome")
        elif kind == "pass" and len(fields) == 2:
            cases[key] = {"status": kind}
        elif (kind in ("skip", "fail", "disabled", "unavailable") and len(fields) == 3
              and NAME.fullmatch(fields[2])):
            cases[key] = {"status": kind, "reason": fields[2]}
        else:
            errors.add("invalid outcome")
    if len(cases) < minimum:
        errors.add("inventory below minimum")
    return {"cases": cases, "errors": sorted(errors)}


def compare(base, patched):
    left, right = base["cases"], patched["cases"]
    def passed(record):
        return {key for key, value in record.items() if value["status"] == "pass"}
    before, after = passed(left), passed(right)
    return dict(baseline=base, patched=patched, lostPasses=sorted(before - after),
                gainedPasses=sorted(after - before), inventoryChanges=sorted(left.keys() ^ right.keys()),
                passed=bool(left) and not base["errors"] and not patched["errors"]
                and before == after == left.keys() == right.keys())


def run_pair(profile, inputs, reports, execute, rules=None):
    results = []
    for phase in ("baseline", "patched"):
        path = reports / f"{phase}.tsv"
        try:
            execute(phase, path)
            failed = False
        except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError):
            failed = True
        try:
            result = parse(path.read_text(), profile["minimum"])
        except (OSError, UnicodeError):
            result = {"cases": {}, "errors": ["missing or unreadable report"]}
        if failed:
            result["errors"].append("runner failed or failed evidence check")
        results.append(result)
    report = compare(*results)
    if rules:
        groups = rules["profiles"][profile["name"]]
        for result in results:
            try:
                check_cases(result["cases"], groups, rules["inventorySha256"])
            except ValueError as exc:
                result["errors"].append(str(exc))
        report["passed"] = (not report["inventoryChanges"] and not report["lostPasses"]
                            and all(not result["errors"] for result in results))
        report["reviewedExclusions"] = groups
    report.update(schemaVersion=1, profile=profile, inputs=inputs, scope="supplemental source tests only")
    (reports / "coverage.json").write_text(json.dumps(report, sort_keys=True) + "\n")
    rows = [f"### Supplemental source tests for {profile['name']}", "",
            "| Phase | Inventory | Passed | Missing | Other nonpasses | Errors |",
            "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for phase in ("baseline", "patched"):
        cases = report[phase]["cases"]
        counts = Counter(case["status"] for case in cases.values())
        errors = report[phase]["errors"]
        other = len(cases) - counts["pass"] - counts["missing"]
        rows.append(f"| {phase} | {len(cases)} | {counts['pass']} | {counts['missing']} | {other} | {len(errors)} |")
        print(phase, profile["name"], counts, errors, flush=True)
        for reason, count in sorted(Counter(c["reason"] for c in cases.values() if "reason" in c).items()):
            print(phase, reason, count, flush=True)
    rows.extend(["", f"Lost passes {len(report['lostPasses'])}, gained passes {len(report['gainedPasses'])}, "
                 f"inventory changes {len(report['inventoryChanges'])}. See coverage.json for individual results."])
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print("\n".join(rows), file=out)
    if not report["passed"]:
        raise ValueError("Incomplete or failed supplemental coverage")
