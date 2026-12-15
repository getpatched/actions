"""Reviewed inherited upstream exceptions in native verbose Perl Test::Harness output.

Package CI rejects TAP skips and TODO failures by default. A record in inherited-tap.json,
verified against independent review of the package PR, can accept exactly the exceptions a
reviewed stock control build produced from the same distributor source, toolchain and test
dependencies. See INHERITED-TAP.md for the review procedure.
"""
import argparse
from collections import Counter
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
import sys

from suite_policy import Evidence, LEGACY_SKIP, TAP_BARE_FILE, TAP_DOTS, TAP_END, TAP_FILE, TAP_LINE

BEGIN = "GP-NATIVE-BEGIN"
END = "GP-NATIVE-END"
MAX_REVIEW_DAYS = 90
ANSI = re.compile(r"\x1b\[[0-9;]*m")
HEX = re.compile(r"[0-9a-f]{64}")
ISO_DATE = re.compile(r"\d{4}-\d\d-\d\d")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
REVIEW = re.compile(r"https://github\.com/getpatched/packaging-([a-z0-9][a-z0-9.-]*)/pull/[1-9][0-9]*")
# Reasons exclude "#", backslashes and nested directives so every line has one reading.
REASON = r"(?!.*\b(?i:skip|todo)\b)[^#\\\s][^#\\]*"
EXCEPTIONS = {
    "skip": re.compile(r"ok [1-9][0-9]* # skip " + REASON, re.ASCII),
    "skipped": re.compile(r"ok [1-9][0-9]* # skipped " + REASON, re.ASCII),
    "todo": re.compile(r"not ok [1-9][0-9]* - [^#\\]*[^#\\\s] # TODO " + REASON, re.ASCII),
}
FILE_SKIP = re.compile(TAP_FILE.pattern + " skipped: " + REASON, re.ASCII)
CLASSES = (*EXCEPTIONS, "file-skip")
NUMBERED = re.compile(r"(?:not )?ok ([1-9][0-9]*)(?: |$)", re.ASCII)
FILE_OK = re.compile(r"ok(?:\s+<?[0-9]+\s+m?s\b.*)?", re.ASCII)
PLAN = re.compile(r"1\.\.([1-9][0-9]*)", re.ASCII)
COUNTS = re.compile(r"Files=([0-9]+), Tests=([0-9]+),.*", re.ASCII)
RECORD = {"schemaVersion", "context", "reason", "review", "preparedBy", "reviewedBy", "reviewed", "expires",
          "controlLogSha256", "inventory", "inventorySha256"}
CONTEXT = {"source", "targetId", "architecture", "baselineVersion", "candidateVersion", "baseImage",
           "platformCommit", "patchSetSha256",
           "toolchainInventorySha256", "sourceDescriptorSha256", "buildUser", "testDependencies"}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")))


def patch_digest(root, policy, recipe_path):
    """Bind the intended candidate, including build patches, without binding a workflow-only repin."""
    manifest = load(recipe_path(root, "package-manifest.json"))
    metadata = load(recipe_path(root, manifest["patchMetadata"]))
    patches = {patch["id"]: patch for patch in metadata["patches"]}
    selected = {}
    for group in ("patches", "buildPatches"):
        selected[group] = []
        for key in policy[group]:
            patch = patches[key]
            name = patch["file"]
            if Path(name).name != name or not name.endswith(".patch"):
                raise ValueError("Invalid selected patch filename")
            sha = hashlib.sha256(recipe_path(root, "patches/" + name).read_bytes()).hexdigest()
            if sha != patch["sha256"]:
                raise ValueError(f"Selected patch changed: {key}")
            selected[group].append([key, name, sha])
    return fingerprint(selected)


def context(build_inputs, dependencies):
    """The build inputs a stock control must share with the candidate."""
    descriptors = [item["sha256"] for item in build_inputs["sourceAssets"] if item["name"].endswith(".dsc")]
    if len(descriptors) != 1:
        raise ValueError("Expected exactly one pinned source descriptor")
    snapshot = "archiveSnapshots" if "archiveSnapshots" in build_inputs else "archiveSnapshot"
    keys = ("source", "targetId", "architecture", "baselineVersion", "candidateVersion", "baseImage", snapshot,
            "toolchainInventorySha256", "patchSetSha256", "platformCommit")
    return {**{key: build_inputs[key] for key in keys}, "sourceDescriptorSha256": descriptors[0],
            "buildUser": build_inputs.get("buildUser", "root"), "testDependencies": sorted(dependencies)}


def check_inventory(inventory):
    runs = inventory.get("runs") if isinstance(inventory, dict) and set(inventory) == {"runs"} else None
    if not isinstance(runs, list) or not runs:
        raise ValueError("Inventory needs at least one complete harness run")
    total = 0
    for run in runs:
        if (not isinstance(run, dict) or set(run) != {"files", "exceptions"} or not isinstance(run["files"], dict)
                or not run["files"] or not isinstance(run["exceptions"], list)):
            raise ValueError("Malformed inventory run")
        for name, item in run["files"].items():
            if (not TAP_FILE.fullmatch(name + " ..") or not isinstance(item, dict) or set(item) != {"result", "tests"}
                    or item["result"] not in ("ok", "skipped") or type(item["tests"]) is not int
                    or (item["result"] == "skipped") != (item["tests"] == 0) or item["tests"] < 0):
                raise ValueError(f"Malformed inventory file {name!r}")
        seen = set()
        for item in run["exceptions"]:
            if (not isinstance(item, dict) or set(item) != {"file", "class", "lineSha256", "count"}
                    or not isinstance(item["file"], str) or item["file"] not in run["files"]
                    or item["class"] not in CLASSES
                    or not isinstance(item["lineSha256"], str) or not HEX.fullmatch(item["lineSha256"])
                    or type(item["count"]) is not int or item["count"] != 1
                    or (item["class"] == "file-skip") != (run["files"][item["file"]]["result"] == "skipped")
                    or (item["file"], item["class"], item["lineSha256"]) in seen):
                raise ValueError(f"Malformed inventory exception {item!r}")
            seen.add((item["file"], item["class"], item["lineSha256"]))
        skipped = {name for name, item in run["files"].items() if item["result"] == "skipped"}
        if skipped != {file for file, kind, _ in seen if kind == "file-skip"}:
            raise ValueError("Every skipped inventory file needs its exact skip line")
        total += len(seen)
    if not total:
        raise ValueError("Inventory has no inherited exceptions to approve")


def validate(record, today=None):
    """Raise unless a record is complete, independently reviewed, current and self-consistent."""
    today = today or date.today()
    if not isinstance(record, dict) or set(record) != RECORD or type(record["schemaVersion"]) is not int \
            or record["schemaVersion"] != 1:
        raise ValueError(f"Inherited TAP record needs exactly {sorted(RECORD)} with schemaVersion 1")
    scope = record["context"]
    problems = []
    if (not isinstance(scope, dict) or not CONTEXT <= set(scope)
            or set(scope) - CONTEXT not in ({"archiveSnapshot"}, {"archiveSnapshots"})):
        problems.append("context fields")
    else:
        if not isinstance(scope["platformCommit"], str) or not re.fullmatch("[0-9a-f]{40}", scope["platformCommit"]):
            problems.append("platformCommit")
        problems += [key for key in ("toolchainInventorySha256", "sourceDescriptorSha256", "patchSetSha256")
                     if not isinstance(scope[key], str) or not HEX.fullmatch(scope[key])]
    problems += [key for key in ("controlLogSha256", "inventorySha256")
                 if not isinstance(record[key], str) or not HEX.fullmatch(record[key])]
    if not isinstance(record["reason"], str) or not record["reason"].strip():
        problems.append("reason")
    if (not isinstance(record["review"], str) or not (pr := REVIEW.fullmatch(record["review"]))
            or not isinstance(scope, dict) or pr[1] != scope.get("source")):
        problems.append("review must be a matching package pull request URL")
    people = [record[key] for key in ("preparedBy", "reviewedBy")]
    if (not isinstance(people[0], str) or not LOGIN.fullmatch(people[0])
            or not isinstance(people[1], str)
            or (people[1] not in ("agent:codex", "agent:claude", "agent:gemini") and not LOGIN.fullmatch(people[1]))
            or people[0].casefold() == people[1].casefold()):
        problems.append("expected a preparer and a distinct reviewer or supported agent")
    dates = [record[key] for key in ("reviewed", "expires")]
    if not all(isinstance(value, str) and ISO_DATE.fullmatch(value) for value in dates):
        problems.append("reviewed and expires must be ISO dates")
    else:
        reviewed, expires = map(date.fromisoformat, dates)
        if not reviewed <= today <= expires or expires - reviewed > timedelta(days=MAX_REVIEW_DAYS):
            problems.append(f"review must be current and expire within {MAX_REVIEW_DAYS} days")
    if problems:
        raise ValueError(f"Invalid inherited TAP record: {problems}")
    check_inventory(record["inventory"])
    if fingerprint(record["inventory"]) != record["inventorySha256"]:
        raise ValueError("Inherited TAP inventory does not match inventorySha256")
    return record


def load(path):
    return json.loads(Path(path).read_text())


def matching(build_inputs, records=None):
    records = [] if records is None else records
    if not isinstance(records, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("context"), dict) for item in records):
        raise ValueError("Malformed inherited TAP policy")
    wanted = (build_inputs["source"], build_inputs["targetId"], build_inputs["candidateVersion"])
    return [item for item in records if tuple(item["context"].get(key) for key in
                                              ("source", "targetId", "candidateVersion")) == wanted]


def select(build_inputs, dependencies, records=None, today=None):
    """Return a checker for the trusted record naming this build, or None when it has not opted in."""
    matches = matching(build_inputs, records)
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError("Multiple inherited TAP records name this build")
    record = validate(matches[0], today)
    actual = context(build_inputs, dependencies)
    changed = sorted(key for key in set(actual) | set(record["context"]) if actual.get(key) != record["context"].get(key))
    if changed:
        raise ValueError(f"Inherited TAP record does not match build inputs: {changed}")
    return Inherited(record)


def differences(stock, observed):
    if len(stock["runs"]) != len(observed["runs"]):
        return [f"expected {len(stock['runs'])} Test::Harness runs, found {len(observed['runs'])}"]
    problems = []
    for number, (old, new) in enumerate(zip(stock["runs"], observed["runs"]), 1):
        for name, item in old["files"].items():
            found = new["files"].get(name)
            if found is None:
                problems.append(f"run {number}: missing stock test file {name}")
            elif found["result"] != item["result"] or found["tests"] < item["tests"]:
                problems.append(f"run {number}: {name} changed from {item} to {found}")
        expected, actual = ({(item["file"], item["class"], item["lineSha256"]): item["count"]
                             for item in run["exceptions"]} for run in (old, new))
        for file, kind, sha in sorted(expected.keys() | actual.keys()):
            want, got = expected.get((file, kind, sha), 0), actual.get((file, kind, sha), 0)
            if want != got:
                problems.append(f"run {number}: {kind} {file}:{sha} expected {want}, found {got}")
    return problems


class Inherited:
    """Parse the native section; with a record, accept only its exact reviewed inventory."""

    def __init__(self, record=None):
        self.record = record
        self.state = "before"
        self.errors = []
        self.runs = []
        self.run = None
        self.file = None
        self.plan = None
        self.scope = None
        self.summary_state = None
        self.lines = {}
        self.accepted = None

    def fail(self, message):
        if len(self.errors) < 10:
            self.errors.append(message[:200])

    def observe(self, text):
        """Return the exception class a line claims, or None for ordinary evidence handling."""
        raw = ANSI.sub("", text).rstrip()
        line = raw.strip()
        if BEGIN in line or END in line:
            self.boundary(raw)
            return None
        if self.state != "native":
            return None
        if line.startswith(("GP-PREPARE:", "Running upstream suite:")) or re.match(r"^\d+:(?:\s+|$)", line):
            self.fail(f"Unexpected suite or stream inside native tests: {line}")
            return None
        if raw != line:
            if not (line.startswith("#") or TAP_LINE.match(line)) and (
                    TAP_DOTS.search(line) or TAP_BARE_FILE.fullmatch(line) or TAP_END.fullmatch(line)):
                self.scope = "lost"  # May be a diagnostic. No more exceptions until a fresh file.
            return None  # Indented preambles, diagnostics and subtests never carry exceptions.
        if header := TAP_FILE.fullmatch(line):
            self.open(header[1])
            return None
        if skipped := FILE_SKIP.fullmatch(line):
            self.open(skipped[1])
            self.run["files"][skipped[1]]["result"] = "skipped"
            self.file = None
            return self.claim(skipped[1], "file-skip", line)
        if self.file:
            return self.in_file(line)
        self.outside(line)
        return None

    def boundary(self, raw):
        expected = {"before": BEGIN, "native": END}.get(self.state)
        if raw != expected:
            self.fail(f"Unexpected native test boundary: {raw[:80]}")
            self.state = "done"
        elif raw == BEGIN:
            self.state = "native"
        else:
            if self.file:
                self.fail(f"Truncated test file {self.file}")
            if self.run:
                self.fail("Incomplete Test::Harness summary")
            if not self.runs:
                self.fail("No complete Test::Harness run")
            self.state = "done"

    def open(self, name):
        if self.file:
            self.fail(f"Test file {self.file} has no result")
        if self.summary_state:
            self.fail("Interrupted Test::Harness summary")
        self.run = self.run or {"files": {}, "exceptions": Counter(), "tests": 0}
        if name in self.run["files"]:
            self.fail(f"Repeated test file {name}")
        self.run["files"][name] = {"result": None, "tests": 0}
        self.file, self.scope = name, "header"
        self.plan = None

    def in_file(self, line):
        entry = self.run["files"][self.file]
        if FILE_OK.fullmatch(line):
            if self.plan != entry["tests"]:
                self.fail(f"{self.file}: plan {self.plan}, observed {entry['tests']} tests")
            entry["result"], self.file = "ok", None
        elif TAP_END.fullmatch(line):
            self.fail(f"Test file {self.file} did not pass: {line}")
            self.file = None
        elif assertion := NUMBERED.match(line):
            entry["tests"] += 1
            self.run["tests"] += 1
            if int(assertion[1]) != entry["tests"]:
                self.fail(f"Out-of-sequence assertion in {self.file}: {line}")
            kind = next((name for name, pattern in EXCEPTIONS.items() if pattern.fullmatch(line)), None)
            if kind and self.scope == "active":
                return self.claim(self.file, kind, line)
            if line.startswith("not "):
                self.fail(f"Failed test in {self.file}: {line}")
            elif not kind and self.scope == "header":
                self.scope = "active"
        elif plan := PLAN.fullmatch(line):
            if self.plan is not None or entry["tests"] not in (0, int(plan[1])):
                self.fail(f"Repeated or misplaced plan in {self.file}: {line}")
            self.plan = int(plan[1])
            if self.scope == "header":
                self.scope = "active"
        elif line.startswith("1..") or re.match(r"(?:not )?ok\b", line):
            self.fail(f"Unsupported TAP in {self.file}: {line}")
        elif not (TAP_LINE.match(line) or LEGACY_SKIP.match(line) or line.startswith("#")) and (
                TAP_DOTS.search(line) or TAP_BARE_FILE.fullmatch(line)):
            self.scope = "lost"  # A header-like line ends exception scope; the file result still counts.
        return None

    def outside(self, line):
        counts = COUNTS.fullmatch(line)
        if line == "All tests successful.":
            if not self.run or self.summary_state:
                self.fail("Unexpected Test::Harness summary")
            self.summary_state = "successful"
        elif counts:
            if not self.run or self.summary_state != "successful":
                self.fail("Unexpected Test::Harness counts")
            elif (int(counts[1]), int(counts[2])) != (len(self.run["files"]), self.run["tests"]):
                self.fail(f"Harness reported {counts[1]} files and {counts[2]} tests; the log shows "
                          f"{len(self.run['files'])} files and {self.run['tests']} tests")
            self.summary_state = "counted"
        elif line.startswith("Result: "):
            if line != "Result: PASS" or self.summary_state != "counted":
                self.fail(f"Unsuccessful Test::Harness result: {line}")
            else:
                self.runs.append(self.run)
            self.run = self.summary_state = None

    def claim(self, file, kind, line):
        # Both log readers replace invalid UTF-8. Never hash lossy exception text.
        if "\ufffd" in line:
            self.fail(f"Ambiguous exception text in {file}")
        key = (file, kind, digest(line))
        self.run["exceptions"][key] += 1
        self.lines[key] = line
        return kind

    def complete(self):
        """Return the inventory of a complete, successful native section, or raise."""
        if self.state != "done":
            self.fail(f"Missing {BEGIN if self.state == 'before' else END}")
            self.state = "done"
        if self.errors:
            raise ValueError("Inherited TAP evidence rejected: " + repr(self.errors))
        return {"runs": [{
            "files": {name: dict(item) for name, item in sorted(run["files"].items())},
            "exceptions": [{"file": file, "class": kind, "lineSha256": sha, "count": count}
                           for (file, kind, sha), count in sorted(run["exceptions"].items())],
        } for run in self.runs]}

    def finish(self):
        """Return scoped identities of the accepted exceptions, or raise on any difference."""
        if self.accepted is None:
            inventory = self.complete()
            problems = differences(self.record["inventory"], inventory)
            if problems:
                raise ValueError("Inherited TAP exceptions differ from the reviewed stock control: "
                                 + repr(problems[:10]))
            self.accepted = sorted(
                f"inherited:{number}:{item['file']}:{item['class']}:{item['lineSha256']}:{occurrence}"
                for number, run in enumerate(inventory["runs"], 1) for item in run["exceptions"]
                for occurrence in range(1, item["count"] + 1))
        return self.accepted

    def summary(self):
        keys = ("context", "reason", "review", "preparedBy", "reviewedBy", "reviewed", "expires",
                "controlLogSha256", "inventorySha256")
        return {**{key: self.record[key] for key in keys}, "recordSha256": fingerprint(self.record),
                "accepted": self.finish()}


def parse(lines):
    parser = Inherited()
    # Apply the same non-exempt failure checks to stock evidence as to the build.
    # There is no recipe and no other approval source during offline review.
    control = Evidence(dict(source="stock", targetId="control", version="stock"),
                       dict(format="junit", minimum=1), approvals=[])
    for line in lines:
        if not parser.observe(line) and parser.state == "native":
            control.observe(line)
    control.finish_phase()
    return parser


def derive(lines):
    """Inventory a known passing stock control log. Deriving grants nothing by itself."""
    return parse(lines).complete()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("derive", "verify"):
        sub = commands.add_parser(command)
        sub.add_argument("reports", type=Path, help="directory from build_ci.py --stock-tap-control")
        if command == "verify":
            sub.add_argument("--policy", type=Path, required=True)
    args = parser.parse_args(argv)
    control = load(args.reports / "stock-control.json")
    inputs, dependencies = control["inputs"], control["dependencies"]
    data = (args.reports / "stock.log").read_bytes()
    log_sha = hashlib.sha256(data).hexdigest()
    if log_sha != control["controlLogSha256"]:
        raise ValueError("The stock log differs from the control capture")
    toolchain = (args.reports / "build-toolchain.tsv").read_bytes()
    if hashlib.sha256(toolchain).hexdigest() != inputs["toolchainInventorySha256"]:
        raise ValueError("The toolchain inventory differs from the control capture")
    stock = parse(data.decode(errors="replace").split("\n"))
    inventory = stock.complete()
    check_inventory(inventory)
    if args.command == "verify":
        match = select(inputs, dependencies, load(args.policy))
        if not match or match.record["controlLogSha256"] != log_sha or match.record["inventory"] != inventory:
            raise ValueError("No reviewed record matches this stock control log and inventory")
        print(json.dumps({key: match.record[key] for key in ("context", "review", "preparedBy", "reviewedBy",
                                                          "reviewed", "expires", "inventorySha256")}, indent=2))
        return
    for (file, kind, _), line in sorted(stock.lines.items()):
        print(f"{file}\t{kind}\t{line}", file=sys.stderr)
    # Complete review metadata in the package PR. Empty values cannot authorize anything.
    result = dict(schemaVersion=1, context=context(inputs, dependencies), reason="", review="",
                  preparedBy="", reviewedBy="", reviewed="", expires="", controlLogSha256=log_sha,
                  inventorySha256=fingerprint(inventory), inventory=inventory)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
