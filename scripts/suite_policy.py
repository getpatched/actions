"""Evidence requirements for GetPatched Package CI. Never execute recipe code on the runner."""
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from upstream_tests import load_suites

# Native-only recipes select a bounded parser instead of supplying arbitrary regexes.
NATIVE = {
    "ctest": r"^100% tests passed, 0 tests failed out of ([1-9]\d*)\s*$",
    "automake": r"^# PASS:\s+([1-9]\d*)\s*$",
    "openssh": r"^test_\w+: .*? ([1-9]\d*) tests ok\s*$",
}
# Only count harness results after the upstream runner announces a command.
POSITIVE = re.compile(
    r"^(?:\[ +PASSED +\] [1-9]\d* tests?\.|"
    r"testing 2 byte char in document: 1 2 3 4 done$|dictionary tests succeeded [1-9]|Totals: [1-9]\d* passed, 0 failed, 0 skipped|"
    r"Ok:\s+[1-9]|100% tests passed, 0 tests failed out of [1-9]|"
    r"(?:=+\s+)?[1-9]\d* passed(?:, \d+ warnings?)? in |\[ +PASSED +\] [1-9]\d* test\(s\)|"
    r"ok [1-9]\d* (?:-|/)|PASS:\s+\S)"
)
FAILURE = re.compile(
    r"^(?:IGNORE\s+\S+|\d+%: Checks: \d+, Failed: [1-9]|Test \S+ failed\.|make(?:\[\d+\])?: \[[^\]]*:\s*[^\]]*(?:test|check|fate)[^\]]*\] .+ \(ignored\)|"
    r"\[ *FAILED *\]|FAILED \(|Timeout:\s+[1-9]|Unexpected Pass:\s+[1-9]|"
    r"FAIL-IGNORED\b|IGNORED: failed tests:|The following tests FAILED:|(?:FAIL!|XPASS|XFAIL|SKIP)\s+:|"
    r"(?:FAIL|XPASS):\s+\S+|(?i:not ok(?:\s|$))|# (?:FAIL|XPASS|ERROR):\s+[1-9]|"
    r"\d+% tests passed, [1-9]\d* tests failed|Fail:\s+[1-9]|"
    r"Totals: \d+ passed, [1-9]\d* failed|No tests were found!!!|"
    r"(?:=+\s+)?(?:\d+ passed, )?[1-9]\d* (?:failed|errors?)\b)"
)
SKIP = re.compile(
    r"^(?:(?i:1\.\.0\s*#\s*skip\b)|YOU HAVE [1-9]\d* DISABLED TEST|Expected Fail:\s+[1-9]|"
    r"OK \(.*(?:skipped|expected failures)=[1-9]|# (?:SKIP|XFAIL):\s+[1-9]|(?:SKIP|XFAIL):\s+|Skipped:\s+[1-9]|"
    r"test \d+ SKIPPED:|TESTINFO: [1-9]\d* tests were skipped|"
    r"\[ *SKIPPED *\]|.*\*\*\*(?:Skipped|Not Run)|"
    r"Totals: .* [1-9]\d* (?:skipped|blacklisted)|(?:=+\s+)?(?:\d+ passed, )?[1-9]\d* (?:skipped|xfailed)\b|"
    r"(?i:ok\s+.*#\s*(?:skip|todo)\b))"
)


def build_user(root, target, recipe_path):
    relative = f"ci/{target}/build-user.txt"
    path = root / relative
    prepare = f"ci/{target}/prepare-tests.sh"
    if (root / prepare).exists() or (root / prepare).is_symlink():
        if not recipe_path(root, prepare).read_text().strip() or not path.is_file():
            raise ValueError("Test preparation requires a nonempty hook and gpbuild")
    if not path.exists() and not path.is_symlink():
        return "root"
    if recipe_path(root, relative).read_bytes() not in (b"gpbuild", b"gpbuild\n"):
        raise ValueError("Expected gpbuild in build-user.txt")
    return "gpbuild"


def plan(root, target, recipe_path):
    folder = f"ci/{target}"
    for path in ("ci", folder):
        recipe_path(root, path, directory=True)
    for name in ("smoke.sh", "compatibility.sh"):
        script = recipe_path(root, f"{folder}/{name}").read_text()
        commands = [re.sub(r"\s+#.*$", "", s).strip().rstrip(";") for s in script.splitlines()
                    if s.strip() and not s.lstrip().startswith("#")]
        if any(re.match(r"^(?:exit|return)(?:\s+0)?(?:\s*;|$)", cmd) for cmd in commands):
            raise ValueError(f"Early success in {name}")
        # Lint common placeholders. Reviewing arbitrary shell and delegated helpers
        # for meaningful assertions remains the responsibility of recipe reviewers.
        if any(re.match(r"set\s+\+\w*e", cmd) or
               (re.search(r"\|\|\s*(true|:)(?:\s|$)", cmd) and not re.match(r"(?:wait|kill)\s", cmd))
               for cmd in commands):
            raise ValueError(f"Suppressed failure in {name}")
        if not any(not re.fullmatch(r"(?:set .+|true(?: .*)?|:(?: .*)?|(?:exit|return)(?: 0)?|echo .*|printf .*)", cmd) for cmd in commands):
            raise ValueError(f"Empty {name}")
    choices = [name for name in ("upstream-tests.json", "upstream.sh", "native-tests.json")
               if (root / folder / name).exists() or (root / folder / name).is_symlink()]
    if len(choices) != 1:
        raise ValueError("Select exactly one upstream suite or native test summary")
    path = recipe_path(root, f"{folder}/{choices[0]}")
    if path.name == "native-tests.json":
        record = json.loads(path.read_text())
        if (not isinstance(record, dict) or set(record) != {"format", "minimum"}
                or record["format"] not in NATIVE or type(record["minimum"]) is not int
                or record["minimum"] < 1):
            raise ValueError("Expected a supported native format and positive minimum")
        return record
    if path.name == "upstream-tests.json":
        suites = load_suites(path)
        if any(type(s.get("setup", False)) is not bool for s in suites):
            raise ValueError("Expected boolean setup flag")
        required = [s["name"] for s in suites if not s.get("setup")]
        if any(s["name"].strip() == "native" or s["name"].strip() != s["name"] for s in suites):
            raise ValueError("Reserved or untrimmed upstream suite name")
        if not required:
            raise ValueError("Upstream commands must include tests")
        return {"format": "commands", "minimum": len(suites), "requiredSuites": required}
    if not path.read_text().strip():
        raise ValueError("Empty upstream.sh")
    return {"format": "junit", "minimum": 1}


def distro_results(path):
    rows = path.read_text().splitlines()
    if not rows or any(not re.fullmatch(r"\S+\s+PASS(?:\s+\(superficial\))?", row.strip()) for row in rows):
        raise ValueError("Expected passing installed distro test results")
    return rows


def junit_cases(path):
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Oversize JUnit")
    root = ET.parse(path).getroot()
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("Expected JUnit")
    if root.tag == "testsuites" and not root.findall("testsuite"):
        raise ValueError("Missing suites")
    allowed = {
        "testsuites": {"testsuite"},
        "testsuite": {"testcase", "properties", "system-out", "system-err"},
        "testcase": {"properties", "system-out", "system-err"},
        "properties": {"property"},
    }
    for item in root.iter():
        if any(child.tag not in allowed.get(item.tag, ()) for child in item) or any(
                "}" in key for key in item.attrib):
            raise ValueError("Unexpected JUnit structure or namespace")
        if (item.tag in ("error", "failure", "skipped", "ignored", "disabled")
                or item.get("status", "passed").lower() not in ("passed", "run", "success", "ok")
                or item.get("result", "passed").lower() not in ("passed", "completed", "success", "ok")):
            raise ValueError(f"JUnit reported {item.tag}")
        if any(item.get(flag, "false").lower() not in ("false", "0")
               for flag in ("skipped", "ignored", "disabled", "failed", "error", "failure", "skip", "ignore")):
            raise ValueError("Incomplete or failed JUnit case")
        if item.tag in ("testsuite", "testsuites"):
            if any(int(item.get(key, "0")) != 0 for key in ("errors", "failures", "skipped", "disabled")):
                raise ValueError("JUnit reported incomplete or failed tests")
            if (("tests" in item.attrib or item.tag == "testsuite")
                    and int(item.get("tests", "-1")) != len(list(item.iter("testcase")))):
                raise ValueError("Inconsistent JUnit count")
    return len(list(root.iter("testcase")))


class Evidence:
    def __init__(self, policy, selected, approvals=None):
        self.selected = selected
        self.identity = {k: policy[k] for k in ("source", "targetId", "version")}
        self.approvals = approvals if approvals is not None else json.loads(
            Path(__file__).with_name("approved-skips.json").read_text())
        self.native = 0
        self.automake = {}
        self.phase = "build"
        self.suite = "native"
        self.positive = set()
        self.errors = []
        self.skips = set()
        self.preparation = None
        self.harness = None

    def observe(self, text):
        if text.startswith("GP-PREPARE: "):
            if self.phase != "build" or self.suite == "preparation":
                raise ValueError("Unexpected preparation output")
            if self.preparation is None:
                self.preparation = Evidence(self.identity, {"format": "junit"}, approvals=[])
                self.preparation.suite = "preparation"
            self.preparation.observe(text.removeprefix("GP-PREPARE: "))
            return
        line = re.sub(r"\x1b\[[0-9;]*m", "", text).strip()
        line = re.sub(r"^\d+:\s+", "", line)
        if self.harness and self.phase == "build" and self.harness.observe(line):
            return
        fmt = self.selected["format"]
        if self.phase == "build" and fmt == "commands" and line.startswith("Running upstream suite: "):
            if self.automake:
                raise ValueError("Incomplete Automake summary before next suite")
            self.suite = line.removeprefix("Running upstream suite: ")
        result = re.fullmatch(r"# (TOTAL|PASS|SKIP|XFAIL|FAIL|XPASS|ERROR):\s+(\d+)", line)
        if result:
            key, value = result.groups()
            fields = ("TOTAL", "PASS", "SKIP", "XFAIL", "FAIL", "XPASS", "ERROR")
            if key != fields[len(self.automake)]:
                self.errors.append("Incomplete or out-of-order Automake summary")
                return
            self.automake[key] = int(value)
            if key == "ERROR":
                if self.automake["TOTAL"] != self.automake["PASS"] or any(
                        self.automake[name] for name in fields[2:]):
                    raise ValueError("Incomplete or failed Automake tests")
                if fmt == "automake":
                    self.native += self.automake["PASS"]
                if self.suite and self.suite != "native" and self.automake["PASS"]:
                    self.positive.add(self.suite)
                self.automake.clear()
        elif fmt in NATIVE and fmt != "automake" and (match := re.fullmatch(NATIVE[fmt], line)):
            self.native += int(match[1])
        curl = re.match(r"^TESTDONE: (\d+) tests out of (\d+) reported OK", line)
        pytest_summary = re.match(r"^(?:=+\s+)?\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?)\b", line)
        incomplete = pytest_summary and re.search(r"\b[1-9]\d* (?:failed|skipped|xfailed|xpassed|errors?|deselected)\b", line)
        distro = self.phase == "installed" and re.match(r"^\S+\s+(?:SKIP|FAIL|FLAKY)\b", line)
        if FAILURE.match(line) or (curl and curl[1] != curl[2]) or incomplete or distro:
            if len(self.errors) < 10:
                self.errors.append(line[:200])
        elif SKIP.match(line):
            digest = hashlib.sha256(line.encode()).hexdigest()
            for item in self.approvals:
                if (re.match(r"^(?:test [0-9]+ SKIPPED:|SKIP: \S)", line)
                        and self.suite and item.get("suite") == self.suite
                        and item.get("phase") == self.phase and digest not in self.skips
                        and all(item.get(k) == v for k, v in self.identity.items())
                        and item.get("lineSha256") == digest and item.get("reason", "").strip()
                        and re.fullmatch(r"https://github.com/getpatched/actions/pull/[1-9]\d*", item.get("review", ""))
                        and date.fromisoformat(item["expires"]) >= date.today()):
                    self.skips.add(digest)
                    break
            else:
                if len(self.errors) < 10:
                    self.errors.append(f"Unapproved skip {digest}: {line[:160]}")

        elif self.suite and self.suite != "native" and POSITIVE.match(line):
            self.positive.add(self.suite)

    def finish_phase(self):
        if self.harness:
            self.harness.finish()
        if self.preparation is not None:
            self.preparation.finish_phase()
        if self.automake:
            raise ValueError("Truncated Automake summary")
        if self.errors:
            raise ValueError("Test evidence rejected: " + repr(self.errors))

    def verify(self, reports):
        self.finish_phase()
        if self.selected["format"] == "commands":
            missing = set(self.selected["requiredSuites"]) - self.positive
            if missing:
                raise ValueError(f"No passing upstream harness results for {sorted(missing)}")
        count = (junit_cases(reports / "upstream-junit.xml")
                 if self.selected["format"] in ("junit", "commands") else self.native)
        if count < self.selected["minimum"]:
            raise ValueError(f"Insufficient upstream test evidence: {count} for {self.selected}")
        return {**self.identity, **self.selected, "observed": count,
                "positiveSuites": sorted(self.positive), "approvedSkips": sorted(self.skips)}
