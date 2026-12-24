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
HEADER = "t/01basics.t ........"
TAP = "ok 124 # skip developer tests"


def tap_record(line=TAP, **change):
    return dict(POLICY, phase="build", suite="native", file="t/01basics.t", reason="Developer-only checks",
                expires=date.today().isoformat(), review="https://github.com/getpatched/actions/pull/42",
                lineSha256=hashlib.sha256(line.encode()).hexdigest()) | change


def observed(lines, records, selected=NATIVE):
    evidence = Evidence(POLICY, selected, records)
    for line in lines:
        evidence.observe(line)
    return evidence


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

        for finished in ("GP-NATIVE-END", "Running upstream suite: native"):
            evidence = Evidence(POLICY, NATIVE, [record])
            evidence.observe(finished)
            evidence.observe(line)
            self.assertTrue(evidence.errors, finished)
            self.assertFalse(evidence.skips, finished)

        evidence = Evidence(POLICY, NATIVE, [record])
        evidence.observe(line)
        evidence.observe(line)
        self.assertTrue(evidence.errors)
        aggregate = "# SKIP:  1"
        evidence = Evidence(POLICY, NATIVE, [record | {"lineSha256": hashlib.sha256(aggregate.encode()).hexdigest()}])
        evidence.observe(aggregate)
        self.assertTrue(evidence.errors)
        evidence = observed([line], [record | {"file": "t/01basics.t"}])
        self.assertTrue(evidence.errors)

    def test_reviewed_skip_reason_is_not_an_inline_harness_result(self):
        for line in ("SKIP: test.t ... skipped: optional interpreter",
                     "test 0096 SKIPPED: debug ... skipped: no database",
                     "ok 2 # skip debug ... skipped: no database"):
            with self.subTest(line=line):
                record = tap_record(line)
                if not line.startswith("ok "):
                    del record["file"]
                rows = [HEADER, "1..2", "ok 1", line, "100% tests passed, 0 tests failed out of 1"]
                self.assertEqual(len(observed(rows, [record]).verify(self.root)["approvedSkips"]), 1)
                self.assertTrue(observed(rows, []).errors)

    def test_tap_skip_in_file(self):
        digest = hashlib.sha256(TAP.encode()).hexdigest()
        evidence = observed([HEADER, "1..130", "ok 123 - connect", TAP, "ok 125 - disconnect", "ok",
                             "All tests successful.", "100% tests passed, 0 tests failed out of 1"], [tap_record()])
        self.assertFalse(evidence.errors)
        result = evidence.verify(self.root)
        self.assertEqual(result["approvedSkips"], [f"t/01basics.t:{digest}"])
        json.dumps(result)
        evidence = observed(["7: \x1b[1m" + HEADER + "  \x1b[0m", "7: \x1b[32m" + TAP + "\x1b[0m"], [tap_record()])
        self.assertEqual(evidence.skips, {f"t/01basics.t:{digest}"})

    def test_tap_file_cannot_cross_output_streams(self):
        same = ["2: " + HEADER, "2: 1..130", "2: \n", "2:", "2: " + TAP]
        self.assertFalse(observed(same, [tap_record()]).errors)
        for lines in (["2: t/other.t ....", "2: 1..130", "2: ok 1", "1: " + HEADER, "1: 1..130", "2: " + TAP],
                      [HEADER, "1..130", "2: \n", TAP], [HEADER, "1..130", "2:", TAP],
                      [HEADER, "1: " + TAP], ["1: " + HEADER, TAP],
                      ["1: " + HEADER, "2: ok 1", "1: " + TAP]):
            with self.subTest(lines=lines):
                evidence = observed(lines, [tap_record()])
                self.assertFalse(evidence.skips)
                self.assertTrue(evidence.errors)

    def test_tap_skip_scope(self):
        for change in ({"file": "t/02dbidrv.t"}, {"file": None}, {"file": ""}, {"suite": "different"},
                       {"phase": "installed"}, {"version": "2"}, {"source": "other"}, {"targetId": "other"},
                       {"reason": " "}, {"review": "https://example.com/pull/1"}, {"lineSha256": "bad"},
                       {"expires": (date.today() - timedelta(days=1)).isoformat()}):
            with self.subTest(change=change):
                evidence = observed([HEADER, TAP], [tap_record(**change)])
                self.assertTrue(evidence.errors)
                self.assertFalse(evidence.skips)
        fileless = tap_record()
        del fileless["file"]
        self.assertTrue(observed([HEADER, TAP], [fileless]).errors)
        self.assertTrue(observed([HEADER, TAP, TAP], [tap_record()]).errors)
        self.assertTrue(observed([HEADER, TAP, "ok", HEADER, TAP], [tap_record()]).errors)

    def test_tap_skip_other_file(self):
        other = "t/02dbidrv.t ......"
        self.assertTrue(observed([HEADER, "ok", other, TAP], [tap_record()]).errors)
        evidence = observed([HEADER, TAP, "ok", other, TAP], [tap_record(), tap_record(file="t/02dbidrv.t")])
        self.assertFalse(evidence.errors)
        self.assertEqual(len(evidence.skips), 2)

    def test_tap_skip_requires_current_header(self):
        record = tap_record()
        for lines in ([TAP], [HEADER, "ok", TAP], [HEADER, "All tests successful.", TAP],
                      [HEADER, "Files=1, Tests=130,  1 wallclock secs", TAP], [HEADER, "Test Summary Report", TAP],
                      [HEADER, "Result: PASS", TAP], [HEADER, "", TAP], [HEADER, "GP-PREPARE: building helper", TAP],
                      ["t/01basics.t ........ ok", TAP], ["/build/t/01basics.t ....", TAP],
                      ["../t/01basics.t ....", TAP], ["t/../01basics.t ....", TAP], ["t/01basics.t", TAP],
                      ["t/01basics.pl ....", TAP]):
            with self.subTest(lines=lines):
                self.assertTrue(observed(lines, [record | {"file": "/build/t/01basics.t"}, record]).errors)
        evidence = observed([HEADER], [record])
        evidence.finish_phase()
        evidence.observe(TAP)
        self.assertTrue(evidence.errors)
        for phase in ("build", "installed"):
            evidence = observed([HEADER], [record | {"phase": phase}])
            evidence.phase = "installed"
            evidence.observe(HEADER if phase == "installed" else "1..130")
            evidence.observe(TAP)
            self.assertTrue(evidence.errors)
        commands = dict(format="commands", minimum=1, requiredSuites=["Unit"])
        self.assertTrue(observed([HEADER, "Running upstream suite: Unit", TAP], [record], commands).errors)
        self.assertTrue(observed(["Running upstream suite: Unit", HEADER, TAP],
                                 [record | {"suite": "Unit"}], commands).errors)
        self.assertFalse(observed([HEADER, TAP], [record], commands).errors)

    def test_tap_failures_and_other_skips_stay_rejected(self):
        for line in ("not ok 5 # TODO later", "ok 5 # TODO later", "1..0 # SKIP no database",
                     "1..0 # skip developer tests", "not ok 124 # skip developer tests",
                     "ok 124 - name # skip developer tests", "ok 0 # skip developer tests",
                     "ok 124 # SKIP developer tests", "ok 124 # skip", "ok 124 # skip developer # TODO",
                     "ok 124 #skip developer tests", "ok # skip developer tests", "ok 124  # skip developer tests",
                     "ok １２４ # skip developer tests", "ok ١٢٤ # skip developer tests",
                     "ok 124 # skip skip developer tests", "ok 124 # skip TODO later",
                     "ok 124 # skip developer \\# TODO"):
            with self.subTest(line=line):
                self.assertTrue(observed([HEADER, "1..130", line], [tap_record(line)]).errors)

    def test_tap_diagnostics_within_established_file(self):
        line = "ok 15 # skip developer-only test"
        record = tap_record(line, file="t/41prof_dump.t")
        lines = ["t/41prof_dump.t .................", "1..15", "ok 1", "DBI::ProfileDumper 2.015325",
                 "Program = t/41prof_dump.t", "warn: at ./t/08keeperr.t line 19", "",
                 *(f"ok {n} - ... testing sql_type" for n in range(2, 15)), "# ... timer elapsed", "# timing note", line, "ok"]
        evidence = observed(lines, [record])
        self.assertFalse(evidence.errors)
        self.assertEqual(len(evidence.skips), 1)
        self.assertTrue(observed(lines[:4] + [line, line], [record]).errors)
        for first in ("DBI::ProfileDumper 2.015325", "", "# comment"):
            with self.subTest(first=first):
                self.assertTrue(observed(["t/41prof_dump.t ....", first, line], [record]).errors)

    def test_tap_legacy_todos_and_compact_directives_reject_even_with_an_approved_skip(self):
        skip = "ok 2 # skip developer tests"
        for plan, result in (("1..2 todo 1", "ok 1"), ("1..2", "TODO passed: 1"),
                             ("1..2", "ok# skip why"), ("1..2", "ok# TODO why"),
                             ("1..2", "ok 1 # skip未設定"), ("1..2", "ok 1 # TODO後で"),
                             ("1..2 # SKIP未設定", "ok 1"),
                             ("1..2", "not ok# TODO why"), ("1..2", "not ok- broken")):
            with self.subTest(plan=plan, result=result):
                evidence = observed([HEADER, plan, result, skip, "100% tests passed, 0 tests failed out of 1"],
                                    [tap_record(skip)])
                self.assertEqual(len(evidence.skips), 1)
                with self.assertRaises(ValueError):
                    evidence.verify(self.root)

    def test_tap_skipped_directive_rejects_even_with_an_approved_skip(self):
        # Debian's Focal t__80proxy.t___syslogd.patch prints this exact line, which Perl counts as a pass.
        skip = "ok 2 # skip developer tests"
        proxy = "t/80proxy.t ....................."
        for line in ("ok 1 # skipped No syslogd in Debian build environments.",
                     "ok 1 # SKIPPED No syslogd", "ok 1 #Skipped No syslogd", "ok 1 # skipped",
                     "ok 1 # skipped未設定"):
            with self.subTest(line=line):
                evidence = observed([HEADER, "1..2", "ok 1", skip, "ok", proxy, "1..1", line, "ok",
                                     "100% tests passed, 0 tests failed out of 1"],
                                    [tap_record(skip), tap_record(line, file="t/80proxy.t")])
                self.assertEqual(evidence.skips, {f"t/01basics.t:{hashlib.sha256(skip.encode()).hexdigest()}"})
                self.assertEqual(evidence.native, 1)
                with self.assertRaises(ValueError):
                    evidence.verify(self.root)
        evidence = observed([proxy, "1..1", "ok 1 # skippedness is not a directive", "ok",
                             "100% tests passed, 0 tests failed out of 1"], [])
        self.assertFalse(evidence.errors)

    def test_tap_plan_skip_is_independent_of_count_and_assertion_approval(self):
        skip = "ok 2 # skip developer tests"
        summary = "skipped: 0 databases configured"
        for plan, result in (("1..2 # SKIP 0 databases configured", summary),
                             ("1..2 # SKIP no DB", "ok"), ("1..2", summary)):
            with self.subTest(plan=plan, result=result):
                evidence = observed([HEADER, "TAP version 13", plan, "ok 1", skip, result,
                                     "All tests successful.", "Files=1, Tests=2,  0 wallclock secs",
                                     "Result: PASS", "100% tests passed, 0 tests failed out of 1"], [tap_record(skip)])
                with self.assertRaises(ValueError):
                    evidence.verify(self.root)
        self.assertFalse(observed(["skipped: 0"], []).errors)

    def test_tap_diagnostic_preamble_needs_plan_or_first_assertion(self):
        for preamble in (["# settings", "# transport"], ["Using DBM modules: SDBM_File", ""]):
            for start in ("1..130", "ok 1 - ready"):
                self.assertFalse(observed([HEADER, *preamble, start, TAP], [tap_record()]).errors)
            self.assertTrue(observed([HEADER, *preamble, TAP], [tap_record()]).errors)

    def test_native_scope_ends_before_extra_upstream_hooks(self):
        script = Path(__file__).with_name("build.sh").read_text()
        self.assertLess(script.index("dpkg-buildpackage -b"), script.index("GP-NATIVE-END"))
        self.assertLess(script.index("GP-NATIVE-END"), script.index('bash -euo pipefail "$hook"'))
        for boundary in ("GP-NATIVE-END", "Running upstream suite: native"):
            self.assertTrue(observed([HEADER, "1..130", boundary, HEADER, TAP], [tap_record()]).errors)

    def test_tap_file_and_harness_failures_cannot_be_approved(self):
        for line in ("t/example.t .... skipped: no database", "1..0", "skipped: (no reason given)",
                     "t/other test.pl .. skipped: no DB", "t/alternate ... skipped: 0 databases",
                     "t/other.pl .... Dubious, test returned 1", "Bail out! stopped ... no DB",
                     "Failed 1/130 subtests", "(less 3 skipped subtests: 126 okay)", "Result: FAIL",
                     "Result: NOTESTS", "t/other test.t .... Dubious, test returned 1", "Bail out!",
                     "Bailout called.  Further testing stopped:  failure", "FAILED--Further testing stopped: failure"):
            with self.subTest(line=line):
                evidence = observed([HEADER, "1..1", "ok 1", line,
                                     "100% tests passed, 0 tests failed out of 1"], [tap_record(line)])
                with self.assertRaises(ValueError):
                    evidence.verify(self.root)

    def test_unsupported_header_cannot_inherit_a_previous_file(self):
        for header in ("t/other test.t ........", "[12:34:56] t/other.t ....", "t/other.t    ....",
                       "t/other test.pl ..", "t/alternate check ...", "t/other test.t", "t/other file.pl"):
            with self.subTest(header=header):
                evidence = observed([HEADER, "1..130", header, "1..130", TAP], [tap_record()])
                self.assertFalse(evidence.skips)
                self.assertTrue(evidence.errors)

    def test_tap_boundaries_after_established_file(self):
        record = tap_record()
        for boundary in ("t/02dbidrv.t ......", "xt/02dbidrv.t ......", "t/01basics.t ........ ok",
                         "t/../01basics.t ....", "ok", "not ok", "ok      12 ms ( 0.01 usr  0.00 sys =  0.01 CPU)",
                         "ok 2 s", "ok    <1 s ( 0.01 usr  0.00 sys =  0.01 CPU)",
                         "skipped: no database", "Dubious, test returned 1 (wstat 256, 0x100)",
                         "Failed 1/130 subtests", "No subtests run", "All tests successful.",
                         "Files=1, Tests=130,  1 wallclock secs", "Result: PASS", "Test Summary Report",
                         "GP-PREPARE: building helper"):
            with self.subTest(boundary=boundary):
                self.assertTrue(observed([HEADER, "1..130", "diagnostic", boundary, "", TAP], [record]).errors)
        evidence = observed([HEADER, "1..130"], [record])
        evidence.phase = "installed"
        evidence.observe("diagnostic")
        evidence.phase = "build"
        evidence.observe(TAP)
        self.assertTrue(evidence.errors)
        commands = dict(format="commands", minimum=1, requiredSuites=["Unit"])
        self.assertTrue(observed([HEADER, "1..130", "Running upstream suite: Unit", TAP],
                                 [record, record | {"suite": "Unit"}], commands).errors)
        self.assertTrue(observed(["Running upstream suite: native", HEADER, "1..130", TAP], [record], commands).errors)
        for header in ("xt/01basics.t ....", "lib/01basics.t ....", "01basics.t ...."):
            with self.subTest(header=header):
                self.assertTrue(observed([header, "1..130", TAP],
                                         [record | {"file": header.split()[0]}]).errors)

    def test_mixed_legacy_and_tap_approvals(self):
        legacy = "test 0096 SKIPPED: debug unavailable"
        record = tap_record(legacy)
        del record["file"]
        evidence = observed([legacy, HEADER, TAP], [record, tap_record()])
        self.assertFalse(evidence.errors)
        self.assertEqual(evidence.skips, {hashlib.sha256(legacy.encode()).hexdigest(),
                                          "t/01basics.t:" + hashlib.sha256(TAP.encode()).hexdigest()})
        json.dumps(sorted(evidence.skips))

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
