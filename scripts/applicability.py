"""Reconcile curl's original per-case and aggregate results with a reviewed inventory."""
from datetime import date
import hashlib
import json
from pathlib import Path
import re


def inventory_digest(cases):
    ids = sorted(map(int, cases))
    if len(set(ids)) != len(ids) or set(map(str, ids)) != set(cases):
        raise ValueError("Noncanonical case IDs")
    return hashlib.sha256("".join(f"{i}\n" for i in ids).encode()).hexdigest()


def exclusions(groups):
    by_id = {}
    for reason, ids in groups.items():
        for key in ids:
            if key in by_id:
                raise ValueError("Duplicate exclusion")
            by_id[key] = reason
    return by_id


def check_cases(cases, groups, digest):
    if inventory_digest(cases) != digest:
        raise ValueError("Changed case inventory")
    expected = exclusions(groups)
    if len(cases) <= len(expected):
        raise ValueError("No applicable tests")
    for key, case in cases.items():
        reason = expected.pop(int(key), None)
        if reason is None:
            required = {"status": "pass"}
        elif reason == "configured as DISABLED":
            required = {"status": "disabled", "reason": "upstream"}
        else:
            required = {"status": "skip", "reason": re.sub("[^a-z0-9]+", "-", reason.lower()).strip("-")[:32]}
        if case != required:
            raise ValueError(f"Case {key} outcome differs from reviewed applicability")
    if expected:
        raise ValueError("Missing excluded cases")


class Harness:
    """Require every pass ID, complete reason lists and original harness totals in order."""

    def __init__(self, profiles, digest):
        self.profiles = profiles
        self.digest = digest
        self.done = {}
        self.entered = None
        self.extra = 0
        self.extra_probe = False
        self.reset()

    def reset(self):
        self.probe = False
        self.passes = set()
        self.explicit = set()
        self.groups = {}
        self.total = self.skipped = None

    def observe(self, line):
        if re.match(r"(?i)^error:", line):
            raise ValueError("Curl harness error")
        if re.search(r"TESTFAIL:|FAIL-RETRIED|FAIL-IGNORED|(?:IGNORED|RETRIED): failed tests:|\*\* ALERT! memory tracking", line):
            raise ValueError("Failed or retried curl case")
        if re.search(r"\bFAILED\b|\*\* MEMORY FAILURE|^FAIL(?:\s+\d+)?[: ]", line):
            raise ValueError("Curl failure diagnostic")
        if "RUN: failed to start" in line:
            raise ValueError("Curl server startup failed")
        if match := re.fullmatch(r"make\[3\]: Entering directory '/build/source/debian/build(-gnutls)?/tests'", line):
            backend = "native-gnutls" if match[1] else "native-openssl"
            if (self.entered or len(self.done) == len(self.profiles)
                    or self.profiles[len(self.done)][0] != backend):
                raise ValueError("Unexpected curl backend")
            self.entered = backend
        if line.startswith("GnuTLS SRP client:"):
            if (len(self.done) == len(self.profiles) and "native-gnutls" in self.done
                    and self.extra == 2 and not self.extra_probe
                    and line == "GnuTLS SRP client: unimplemented"):
                self.extra_probe = True
                return False  # The additional am-test suite prints the probe again.
            if len(self.done) == len(self.profiles):
                raise ValueError("Unexpected additional probe")
            name = self.profiles[len(self.done)][0]
            if (self.probe or line != "GnuTLS SRP client: unimplemented"
                    or name not in ("gnutls", "native-gnutls")):
                raise ValueError("Unexpected SRP client result")
            self.probe = True
        if not re.match(r"^(?:GP-CURL-PASS|TESTDONE:|TESTINFO:|test [0-9]+ SKIPPED:)", line):
            return False
        if len(self.done) == len(self.profiles):
            # Supplemental JUnit runs still use the ordinary strict parser.
            patterns = (r"TESTDONE: 9 tests were considered during \d+ seconds\.",
                        r"TESTDONE: 9 tests out of 9 reported OK: 100%")
            if ("native-gnutls" in self.done and self.extra < 4
                    and re.fullmatch(patterns[self.extra % 2], line)):
                self.extra += 1
                return False
            raise ValueError("Unexpected additional curl outcome")
        name, expected = self.profiles[len(self.done)]
        if name.startswith("native-") and name != self.entered:
            raise ValueError("Missing curl backend")
        if match := re.fullmatch(r"GP-CURL-PASS (\d+)", line):
            key = int(match[1])
            if self.total is not None or key in self.passes or len(self.passes) >= 20000:
                raise ValueError("Duplicate or unexpected pass")
            self.passes.add(key)
        elif match := re.fullmatch(r"test (\d+) SKIPPED: (.+)", line):
            key = int(match[1])
            if self.total is not None or key in self.explicit or exclusions(expected).get(key) != match[2]:
                raise ValueError("Unexpected explicit skip")
            self.explicit.add(key)
        elif match := re.fullmatch(r"TESTDONE: (\d+) tests were considered during \d+ seconds\.", line):
            if self.total is not None:
                raise ValueError("Duplicate inventory")
            self.total = int(match[1])
        elif match := re.fullmatch(r"TESTINFO: (\d+) tests were skipped due to these restraints:", line):
            if self.total is None or self.skipped is not None:
                raise ValueError("Unexpected skip count")
            self.skipped = int(match[1])
        elif match := re.fullmatch(r'TESTINFO: "([^"]+)" (\d+) times? \((\d+(?:, \d+)*)\)', line):
            reason, count, ids = match.groups()
            values = list(map(int, ids.split(", ")))
            if (self.skipped is None or reason in self.groups or len(values) != int(count)
                    or expected.get(reason) != values):
                raise ValueError(f"Unexpected skip list for {name}: {reason}")
            self.groups[reason] = values
        elif match := re.fullmatch(r"TESTDONE: (\d+) tests out of (\d+) reported OK: 100%", line):
            omitted = exclusions(self.groups)
            ids = self.passes | omitted.keys()
            if "curl lacks TLS-SRP support" in expected and not self.probe:
                raise ValueError("Missing GnuTLS client probe")
            if (not self.passes or self.groups != expected or self.skipped != len(omitted)
                    or len(ids) != self.total or self.passes.intersection(omitted)
                    or inventory_digest(list(map(str, ids))) != self.digest
                    or not len(self.passes) == int(match[1]) == int(match[2])):
                raise ValueError(f"Missing, failed or unexpected curl cases in {name}")
            self.done[name] = dict(passed=len(self.passes), excluded=self.groups, inventorySha256=self.digest)
            self.entered = None
            self.reset()
        else:
            raise ValueError("Malformed or failing curl outcome")
        return True

    def finish(self):
        if len(self.done) != len(self.profiles):
            raise ValueError("Missing curl suite")
        if "native-gnutls" in self.done and self.extra != 4:
            raise ValueError("Missing nine-case backend summaries")
        return self.done


def load(policy, profiles):
    if (policy["source"], policy["targetId"]) != ("curl", "debian-trixie-amd64"):
        return None
    rules = json.loads(Path(__file__).with_name("curl-trixie.json").read_text())
    if (policy["baseVersion"] != rules["baseVersion"] or policy["version"] != rules["candidateVersion"]
            or policy["descriptor"]["sha256"] != rules["descriptorSha256"]
            or profiles != rules["matrix"]):
        raise ValueError("Review updated curl source, version and matrix before applying exclusions")
    names = {"native-openssl", "native-gnutls"} | {p["name"] for p in profiles}
    if set(rules["profiles"]) != names:
        raise ValueError("Incomplete curl policy")
    if date.fromisoformat(rules["expires"]) < date.today():
        raise ValueError("Review expired curl applicability")
    if not re.fullmatch(r"https://github.com/getpatched/actions/pull/[1-9]\d*", rules["review"]):
        raise ValueError("Missing applicability review")
    for groups in rules["profiles"].values():
        exclusions(groups)
        for reason, ids in groups.items():
            if (not re.fullmatch(r"configured as DISABLED|curl (?:has|lacks) [a-zA-Z0-9_/-]+ support|"
                                 r"openssl engine not supported|CURLOPT_CAINFO_BLOB is not supported", reason)
                    or not rules["rationale"].get(reason, "").strip() or not ids
                    or any(type(i) is not int or i < 1 for i in ids) or sorted(set(ids)) != ids):
                raise ValueError("Unreviewed curl restraint")
    return rules
