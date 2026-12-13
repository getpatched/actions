from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from suite_policy import Evidence, distro_results, plan, junit_cases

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

    def test_placeholder(self):
        for command in ["false || true", "set +e\nfalse\necho success", ': "TODO check"',
                        "exit 0 # TODO", "true # pending", "exit 0\ntest -f example", "exit 0; test -f example"]:
            (self.ci / "compatibility.sh").write_text("#!/bin/bash\nset -eu\n" + command + "\n")
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.resolve()

    def test_complete_automake(self):
        def check(values):
            evidence = Evidence(POLICY, dict(format="automake", minimum=1))
            for key, value in zip("TOTAL PASS SKIP XFAIL FAIL XPASS ERROR".split(), values):
                evidence.observe(f"# {key}:  {value}")
            return evidence.verify(self.root)["observed"]
        self.assertEqual(check([87, 87, 0, 0, 0, 0, 0]), 87)
        for values in ([90, 87], [87, 87], [90, 87, 0, 0, 0, 0, 0], [87, 87, 0, 0, 1, 0, 0]):
            with self.assertRaises(ValueError):
                check(values)

    def test_automake_command(self):
        (self.root / "upstream-junit.xml").write_text('<testsuite tests="1"><testcase/></testsuite>')
        evidence = Evidence(POLICY, dict(format="commands", minimum=1, requiredSuites=["Unit"]))
        evidence.observe("Running upstream suite: Unit")
        evidence.observe("# TOTAL: 2")
        evidence.observe("# PASS:  2")
        with self.assertRaisesRegex(ValueError, "Truncated"):
            evidence.verify(self.root)
        for key in ("SKIP", "XFAIL", "FAIL", "XPASS", "ERROR"):
            evidence.observe(f"# {key}:  0")
        self.assertEqual(evidence.verify(self.root)["positiveSuites"], ["Unit"])

    def test_native_minimum(self):
        for fmt, line in [("ctest", "100% tests passed, 0 tests failed out of 1"),
                          ("openssh", "test_sshbuf: . 1 tests ok")]:
            evidence = Evidence(POLICY, dict(format=fmt, minimum=1))
            with self.assertRaises(ValueError):
                evidence.verify(self.root)
            evidence.observe("make[5]: [Makefile:1173: xmlcatalog.1] Error 127 (ignored)")
            evidence.observe(line)
            self.assertEqual(evidence.verify(self.root)["observed"], 1)

    def test_zero_exit_cannot_hide_failures(self):
        for line in ("99%: Checks: 365, Failed: 1", "1..0 # SKIP tests unavailable",
                     "make[1]: [debian/rules:56: override_dh_auto_test] Segmentation fault (ignored)",
                     "FAIL-IGNORED 1510: flaky", "IGNORED: failed tests: 1510",
                     "make[1]: [debian/rules:56: override_dh_auto_test] Error 25 (ignored)",
                     "Test checkasm-aacencdsp failed. Look at tests/data/fate/checkasm-aacencdsp.err for details.",
                     "OK (skipped=7)", "16: Totals: 1 passed, 0 failed, 1 skipped, 0 blacklisted, 4ms",
                     "ok 1 - case # skip unsupported", "[  FAILED  ] 1 test, listed below:",
                     "FAILED (failures=1)", "Timeout: 1",
                     "YOU HAVE 1 DISABLED TEST", "Expected Fail: 1", "not ok - remaining case",
                     "4: ok 2 - one # SKIP not configured", "2 passed, 1 xpassed in 0.4s",
                     "XFAIL  : TestDate::invalid() known problem", "XPASS  : unexpected",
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
        record = dict(POLICY, phase="build", suite="native", reason="Debug-only build", expires=date.today().isoformat(),
                      review="https://github.com/getpatched/actions/pull/42",
                      lineSha256=hashlib.sha256(line.encode()).hexdigest())
        for change in ({}, {"suite": "different"}, {"phase": "installed"}, {"version": "2"}, {"source": "other"}, {"targetId": "other"},
                       {"reason": ""}, {"review": ""}, {"lineSha256": "bad"},
                       {"expires": (date.today() - timedelta(days=1)).isoformat()}):
            evidence = Evidence(POLICY, NATIVE, [record | change])
            evidence.observe(line)
            self.assertEqual(bool(evidence.errors), bool(change))
            self.assertEqual(bool(evidence.skips), not change)

        evidence = Evidence(POLICY, NATIVE, [record])
        evidence.observe(line)
        evidence.observe(line)
        self.assertTrue(evidence.errors)
        aggregate = "# SKIP:  1"
        evidence = Evidence(POLICY, NATIVE, [record | {"lineSha256": hashlib.sha256(aggregate.encode()).hexdigest()}])
        evidence.observe(aggregate)
        self.assertTrue(evidence.errors)

    def test_successful_command_is_not_test_evidence(self):
        (self.root / "upstream-junit.xml").write_text('<testsuite tests="1"><testcase/></testsuite>')
        evidence = Evidence(POLICY, dict(format="commands", minimum=1, requiredSuites=["Unit"]))
        evidence.observe("PASS: native")
        evidence.observe("Running upstream suite: Configure")
        evidence.observe("Build completed")
        with self.assertRaisesRegex(ValueError, "No passing"):
            evidence.verify(self.root)
        evidence.observe("Running upstream suite: Unit")
        evidence.observe("[  PASSED  ] 3 tests.")
        self.assertNotIn("native", evidence.positive)
        self.assertIn("Unit", evidence.verify(self.root)["positiveSuites"])
        evidence.selected["requiredSuites"].append("More")
        evidence.observe("Running upstream suite: Warnings")
        evidence.observe("40 passed, 1 warning in 0.02s")
        self.assertIn("Warnings", evidence.positive)
        evidence.observe("Running upstream suite: More")
        evidence.observe("Totals: 0 passed, 0 failed, 0 skipped")
        with self.assertRaisesRegex(ValueError, "More"):
            evidence.verify(self.root)

    def test_setup_only_does_not_count(self):
        (self.ci / "native-tests.json").unlink()
        suite = dict(name="configure", setup=True, command=["true"])
        path = self.ci / "upstream-tests.json"
        path.write_text(json.dumps(dict(schemaVersion=1, suites=[suite])))
        with self.assertRaisesRegex(ValueError, "include tests"):
            self.resolve()
        path.write_text(json.dumps(dict(schemaVersion=1, suites=[suite, dict(name="cases", command=["make", "check"])])))
        self.assertEqual(self.resolve()["requiredSuites"], ["cases"])

    def test_hook_failure_cannot_be_masked_by_successful_write(self):
        for name, argument in (("build", '"$hook"'), ("smoke", '"/recipe/ci/$target/autopkgtest.sh"')):
            script = Path(__file__).with_name(name + ".sh").read_text()
            invocation, = [line.strip() for line in script.splitlines() if line.strip().endswith(argument)
                           and line.strip().startswith("bash ")]
            hook = self.root / "example.sh"
            hook.write_text("false | true\necho success\n")
            result = subprocess.run([*invocation.split()[:-1], hook], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)

    def test_installed_distro_summary(self):
        path = self.root / "autopkgtest-summary.txt"
        path.write_text("build PASS\npython3  PASS (superficial)\n")
        self.assertEqual(len(distro_results(path)), 2)
        for row in ("x SKIP", "x  FAIL actual failure", "x FLAKY", ""):
            path.write_text("build PASS\n" + row + "\n")
            with self.assertRaises(ValueError):
                distro_results(path)
            if row:
                evidence = Evidence(POLICY, NATIVE)
                evidence.phase = "installed"
                evidence.observe(row)
                self.assertTrue(evidence.errors)

    def test_truncated_installed_summary(self):
        evidence = Evidence(POLICY, NATIVE)
        evidence.phase = "installed"
        evidence.observe("# TOTAL: 2")
        evidence.observe("# PASS: 1")
        with self.assertRaisesRegex(ValueError, "Truncated"):
            evidence.finish_phase()

    def test_junit(self):
        path = self.root / "upstream-junit.xml"
        path.write_text('<testsuite tests="1" ignored="1"><testcase name="x"/></testsuite>')
        with self.assertRaises(ValueError):
            junit_cases(path)
        path.write_text('<testsuites><testsuite tests="0"/><testcase name="stray"/></testsuites>')
        with self.assertRaises(ValueError):
            junit_cases(path)
        for cases in ('<testcase><failure xmlns="urn:x"/></testcase>', '', '<testcase skipped="true"/>', '<testcase><failure/></testcase>', '<testcase><skipped/></testcase>',
                      '<testcase status="failed"/>', '<testcase status="error"/>', '<testcase status="ignored"/>',
                      '<testcase status="notrun"/>' , '<testcase/><testcase/>'):
            path.write_text(f'<testsuite tests="1">{cases}</testsuite>')
            with self.assertRaises(ValueError):
                junit_cases(path)
        path.write_text('<testsuites><testsuite tests="1"><testcase/></testsuite></testsuites>')
        self.assertEqual(junit_cases(path), 1)
        with self.assertRaises(ValueError):
            Evidence(POLICY, dict(format="junit", minimum=2)).verify(self.root)
