from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from suite_policy import Evidence, plan, junit_cases

POLICY = dict(source="sample", targetId="ubuntu-focal-amd64", version="1+getpatched1")
NATIVE = dict(format="ctest", minimum=1)


class TestPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ci = self.root / "ci" / POLICY["targetId"]
        self.ci.mkdir(parents=True)
        for hook in ("smoke.sh", "compatibility.sh"):
            (self.ci / hook).write_text("test -f example")
        (self.ci / "native-tests.json").write_text(json.dumps(NATIVE))

    def resolve(self):
        def checked(root, path, directory=False):
            file = root / path
            if file.is_symlink() or not (file.is_dir() if directory else file.is_file()):
                raise ValueError(path)
            return file
        return plan(self.root, POLICY["targetId"], checked)

    def test_require_hooks_and_one_suite(self):
        self.assertEqual(self.resolve(), NATIVE)
        for name in ("smoke.sh", "compatibility.sh", "native-tests.json"):
            file = self.ci / name
            text = file.read_text()
            file.unlink()
            with self.assertRaises(ValueError):
                self.resolve()
            file.write_text("#!/bin/bash\nset -eu\nexit 0\n")
            with self.assertRaises(ValueError):
                self.resolve()
            file.write_text(text)
        (self.ci / "upstream.sh").write_text("true")
        with self.assertRaises(ValueError):
            self.resolve()

    def test_native_minimum(self):
        for fmt, line in [("ctest", "100% tests passed, 0 tests failed out of 1"),
                          ("automake", "# PASS:  1"), ("fate", "TEST    base64"),
                          ("openssh", "test_sshbuf: . 1 tests ok")]:
            evidence = Evidence(POLICY, dict(format=fmt, minimum=1))
            with self.assertRaises(ValueError):
                evidence.verify(self.root)
            evidence.observe(line)
            self.assertEqual(evidence.verify(self.root)["observed"], 1)

    def test_zero_exit_cannot_hide_failures(self):
        for line in ("FAIL-IGNORED 1510: flaky", "IGNORED: failed tests: 1510",
                     "23% tests passed, 47 tests failed out of 61", "# SKIP:  1", "# FAIL:  1",
                     "TESTDONE: 1655 tests out of 1656 reported OK: 99%", "Totals: 1 passed, 5 failed, 0 skipped",
                     "TESTINFO: 194 tests were skipped due to these restraints:", "No tests were found!!!"):
            with self.subTest(line=line):
                evidence = Evidence(POLICY, NATIVE)
                evidence.observe(line)
                evidence.observe("100% tests passed, 0 tests failed out of 70")
                with self.assertRaisesRegex(ValueError, "rejected"):
                    evidence.verify(self.root)

    def test_approval_scope(self):
        line = "test 0096 SKIPPED: debug unavailable"
        record = dict(POLICY, reason="Debug-only build", expires=date.today().isoformat(),
                      review="https://github.com/getpatched/actions/pull/42",
                      lineSha256=hashlib.sha256(line.encode()).hexdigest())
        for change in ({}, {"version": "2"}, {"source": "other"}, {"targetId": "other"},
                       {"reason": ""}, {"review": ""}, {"lineSha256": "bad"},
                       {"expires": (date.today() - timedelta(days=1)).isoformat()}):
            evidence = Evidence(POLICY, NATIVE, [record | change])
            evidence.observe(line)
            self.assertEqual(bool(evidence.errors), bool(change))
            self.assertEqual(bool(evidence.skips), not change)

    def test_junit(self):
        path = self.root / "upstream-junit.xml"
        for cases in ('', '<testcase><failure/></testcase>', '<testcase><skipped/></testcase>',
                      '<testcase status="notrun"/>', '<testcase/><testcase/>'):
            path.write_text(f'<testsuite tests="1">{cases}</testsuite>')
            with self.assertRaises(ValueError):
                junit_cases(path)
        path.write_text('<testsuites><testsuite tests="1"><testcase/></testsuite></testsuites>')
        self.assertEqual(junit_cases(path), 1)
        with self.assertRaises(ValueError):
            Evidence(POLICY, dict(format="junit", minimum=2)).verify(self.root)
