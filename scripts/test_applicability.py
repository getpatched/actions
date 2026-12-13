import hashlib
import unittest

from applicability import Harness, check_cases, inventory_digest


class Applicability(unittest.TestCase):
    def setUp(self):
        self.profile = {"curl lacks Schannel support": [2], "configured as DISABLED": [3]}
        self.digest = hashlib.sha256(b"1\n2\n3\n").hexdigest()
        self.rows = ["GP-CURL-PASS 1", "test 0002 SKIPPED: curl lacks Schannel support",
                     "TESTDONE: 3 tests were considered during 1 seconds.",
                     "TESTINFO: 2 tests were skipped due to these restraints:",
                     'TESTINFO: "curl lacks Schannel support" 1 time (2)',
                     'TESTINFO: "configured as DISABLED" 1 time (3)',
                     "TESTDONE: 1 tests out of 1 reported OK: 100%"]

    def replay(self, rows):
        harness = Harness([("openssl", self.profile)], self.digest)
        for row in rows:
            harness.observe(row)
        return harness.finish()

    def test_exact_native_inventory(self):
        self.assertEqual(self.replay(self.rows)["openssl"]["passed"], 1)
        for i in [0, 2, 3, 4, 5, 6]:
            with self.subTest(i=i), self.assertRaises(ValueError):
                self.replay(self.rows[:i] + self.rows[i+1:])
        for line in self.rows:
            with self.assertRaises(ValueError):
                self.replay([line] + self.rows)
        for a,b in [('PASS 1','PASS 2'), ('PASS 1','PASS 4'), ('(2)','(1)'),
                    ('Schannel','SSH'), ('time (3)','time (3 and 1 more)'), ('100%', '99%')]:
            with self.subTest(a=a), self.assertRaises(ValueError):
                self.replay([x.replace(a,b) for x in self.rows])
        for extra in ('TESTFAIL: 1', 'GP-CURL-PASS 2', 'FAIL-RETRIED 1', 'test 0002 SKIPPED: unexpected'):
            with self.assertRaises(ValueError):
                self.replay(self.rows+[extra])

    def test_exact_supplemental_cases(self):
        cases = {"1":{"status":"pass"}, "2":{"status":"skip","reason":"curl-lacks-schannel-support"},
                 "3":{"status":"disabled","reason":"upstream"}}
        self.assertEqual(inventory_digest(cases), self.digest)
        check_cases(cases, self.profile, self.digest)
        for change in ({"status":"missing"}, {"status":"fail"}, {"status":"pass"},
                       {"status":"skip","reason":"truncated-reasons"}, {"status":"unavailable"}):
            with self.assertRaises(ValueError):
                check_cases(cases | {"2":change}, self.profile, self.digest)
        with self.assertRaises(ValueError):
            check_cases(cases, self.profile, "0"*64)

    def test_native_backends_and_evidence(self):
        from suite_policy import Evidence
        from itertools import chain
        openssl = "make[3]: Entering directory '/build/source/debian/build/tests'"
        gnutls = openssl.replace("build/tests", "build-gnutls/tests")

        summaries = ["TESTDONE: 9 tests were considered during 1 seconds.",
                     "TESTDONE: 9 tests out of 9 reported OK: 100%"] * 2
        def verify(first, second, extra="", tail=summaries):
            evidence = Evidence(dict(source="curl", targetId="debian-trixie-amd64", version="x"),
                                {"format":"junit"}, approvals=[])
            evidence.harness = Harness([("native-openssl", self.profile),
                                        ("native-gnutls", self.profile)], self.digest)
            for row in chain([first], self.rows, [second], self.rows, tail, [extra]):
                evidence.observe(row)
            evidence.finish_phase()

        verify(openssl, gnutls)
        for wrong in ([], summaries[:2], summaries[1:], summaries * 2, summaries[::-1]):
            with self.assertRaises(ValueError):
                verify(openssl, gnutls, tail=wrong)
        for first, second in [(gnutls, openssl), ("", gnutls), (openssl, openssl)]:
            with self.assertRaises(ValueError):
                verify(first, second)
        for extra in ("ERROR: cannot write file", "error: test1:42: %endif had no %if",
                      "1: exit FAILED", "** MEMORY FAILURE", "FAIL 1: test", "GnuTLS SRP client: supported",
                      "FAIL: 5", "SKIP: unexpected", "GP-CURL-PASS 1",
                      "RUN: failed to start the HTTP/3 server", "GP-PREPARE: FAIL: unexpected"):
            with self.assertRaises(ValueError):
                verify(openssl, gnutls, extra)

    def test_exact_pins(self):
        import json
        from pathlib import Path
        from applicability import load
        rules = json.loads(Path(__file__).with_name("curl-trixie.json").read_text())
        policy = dict(source="curl", targetId="debian-trixie-amd64", version=rules["candidateVersion"],
                      baseVersion=rules["baseVersion"], descriptor={"sha256":rules["descriptorSha256"]})
        self.assertEqual(load(policy, rules["matrix"]), rules)
        self.assertIsNone(load(policy | {"source":"other"}, rules["matrix"]))
        for key in ("baseVersion", "version", "descriptor"):
            with self.assertRaises(ValueError):
                load(policy | {key:{"sha256":"changed"}}, rules["matrix"])
        with self.assertRaises(ValueError):
            load(policy, rules["matrix"][:-1])
        for groups in rules["profiles"].values():
            self.assertEqual(groups["configured as DISABLED"],
                             [323,594,836,882,938,1182,1184,1209,1211,1307,1316,1512,1801,2043])

    def test_both_phases(self):
        import json
        import tempfile
        from pathlib import Path
        from case_matrix import run_pair
        profile = {"name":"openssl", "minimum":3}
        rules = {"profiles":{"openssl":self.profile}, "inventorySha256":self.digest}
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            data = ("case\t1\ncase\t2\ncase\t3\npass\t1\n"
                    "skip\t2\tcurl-lacks-schannel-support\ndisabled\t3\tupstream\n")
            def execute(phase, report):
                report.write_text(data if phase == "baseline" else candidate)
            candidate = data
            run_pair(profile, {}, folder, execute, rules)
            self.assertTrue(json.loads((folder/"coverage.json").read_text())["passed"])
            for candidate in (data + "pass\t1\n", data.replace("skip", "fail"),
                              data.replace("pass\t1","skip\t1\tother"), data.replace("case\t1", "case\t4")):
                with self.assertRaises(ValueError):
                    run_pair(profile, {}, folder, execute, rules)
                self.assertFalse(json.loads((folder/"coverage.json").read_text())["passed"])

    def test_srp_requires_runtime_evidence(self):
        profile = {"curl lacks TLS-SRP support":[2], "configured as DISABLED":[3]}
        def replay(probes):
            harness = Harness([("gnutls",profile)], self.digest)
            for row in probes + self.rows:
                harness.observe(row.replace("Schannel", "TLS-SRP"))
            harness.finish()
        probe = "GnuTLS SRP client: unimplemented"
        replay([probe])
        for probes in ([], [probe,probe], ["GnuTLS SRP client: supported"], ["GnuTLS SRP client: error"]):
            with self.assertRaises(ValueError):
                replay(probes)
