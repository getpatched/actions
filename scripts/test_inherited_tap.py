from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import subprocess

import build_ci
import inherited_tap
from inherited_tap import BEGIN, END, context, derive, fingerprint, select
from suite_policy import Evidence

# Synthetic fixtures only. Real stock and candidate logs stay outside the repository.
TODAY = date.today()
DEPENDENCIES = ["perl", "libexample-perl"]
INPUTS = dict(
    source="sample", targetId="debian-trixie-amd64", architecture="amd64",
    baselineVersion="1.0-1", candidateVersion="1.0-1+getpatched1", baseImage="debian@sha256:" + "a" * 64,
    archiveSnapshots={"debian": "20261201T000000Z", "debian-security": "20261201T000000Z"},
    toolchainInventorySha256="b" * 64, patchSetSha256="a" * 64, platformCommit="f" * 40,
    sourceAssets=[dict(name="sample_1.0-1.dsc", bytes=10, sha256="d" * 64),
                  dict(name="sample_1.0.orig.tar.gz", bytes=20, sha256="e" * 64)])
POLICY = dict(source="sample", targetId="debian-trixie-amd64", version="1.0-1+getpatched1")
NATIVE = dict(format="ctest", minimum=1)
STOCK = {
    "t/01alpha.t": ["# Using fixture backend 2", "ok 1 - loads", "ok 2 # skip optional backend missing",
                    "ok 3 # skip optional backend missing for writes", "1..3"],
    "t/02beta.t": ["1..2", "ok 1 - parses", "not ok 2 - keeps cache # TODO known upstream limitation"],
    "t/03gamma.t": "requires an optional module",
    "t/04delta.t": ["1..2", "ok 1 # skipped no service in build environments", "ok 2 - fallback"],
    "t/05plain.t": ["Plain diagnostics", "  indented diagnostics", "ok 1 - first", "ok 2 - second", "1..2"],
}


def header(name):
    return f"{name} ........ "


def harness(files):
    """Verbose Test::Harness output for one run; a string body is a file-level skip reason."""
    lines, tests = [], 0
    for name, body in files.items():
        if isinstance(body, str):
            lines.append(f"{name} ........ skipped: {body}")
            continue
        lines += [header(name), *body, "ok"]
        tests += sum(bool(re.match(r"(?:not )?ok [1-9]", line)) for line in body)
    return ['PERL_DL_NONLAZY=1 "/usr/bin/perl" "-MExtUtils::Command::MM" "-e" "test_harness(1)" t/*.t',
            *lines, "All tests successful.",
            f"Files={len(files)}, Tests={tests},  1 wallclock secs ( 0.01 usr  0.01 sys +  0.20 cusr  0.02 csys =  0.24 CPU)",
            "Result: PASS"]


def log(files=STOCK, runs=1):
    return ["   dh_auto_test", "\tmake -j1 test TEST_VERBOSE=1", "", BEGIN,
            *[line for _ in range(runs) for line in harness(files)], "", END]


def record(lines=None, **change):
    inventory = derive(log() if lines is None else lines)
    return dict(schemaVersion=1, context=context(INPUTS, DEPENDENCIES),
                reason="Upstream skips and TODO tests inherited unchanged from the stock build",
                review="https://github.com/getpatched/packaging-sample/pull/7", preparedBy="preparer-a",
                reviewedBy="reviewer-b", reviewed=TODAY.isoformat(),
                expires=(TODAY + timedelta(days=30)).isoformat(), controlLogSha256="c" * 64,
                inventory=inventory, inventorySha256=fingerprint(inventory)) | change


def observed(lines, records, inputs=INPUTS, dependencies=DEPENDENCIES):
    evidence = Evidence(POLICY, NATIVE, approvals=[])
    evidence.inherited = select(inputs, dependencies, records)
    for line in [*lines, "100% tests passed, 0 tests failed out of 1"]:
        evidence.observe(line + "\n")
    return evidence


class TestInheritedTap(unittest.TestCase):
    def accepted(self, lines, records=None):
        return observed(lines, [record()] if records is None else records).verify(Path())

    def rejected(self, lines, records=None):
        with self.assertRaises(ValueError) as caught:
            self.accepted(lines, records)
        return str(caught.exception)

    def test_empty_policy_grants_nothing(self):
        self.assertIsNone(select(INPUTS, DEPENDENCIES, []))
        self.assertIn("Unapproved skip", self.rejected(log(), []))
        other = record(context=context(INPUTS | {"candidateVersion": "1.0-1+getpatched2"}, DEPENDENCIES))
        self.assertIsNone(select(INPUTS, DEPENDENCIES, [other]))
        self.assertIn("Unapproved skip", self.rejected(log(), [other]))

    def test_accepts_exact_stock_exceptions(self):
        colored = [f"\x1b[33m{line}\x1b[0m" if line.startswith("ok 2 # skip") else line for line in log()]
        for lines in (log(), colored):
            result = self.accepted(lines)
            skips = result["approvedSkips"]
            self.assertEqual(len(skips), 5)
            digest = hashlib.sha256(b"ok 2 # skip optional backend missing").hexdigest()
            self.assertIn(f"inherited:1:t/01alpha.t:skip:{digest}:1", skips)
            self.assertEqual({item.split(":")[3] for item in skips}, {"skip", "skipped", "todo", "file-skip"})
            tap = result["inheritedTap"]
            self.assertEqual(tap["accepted"], skips)
            self.assertEqual((tap["preparedBy"], tap["reviewedBy"], tap["review"], tap["controlLogSha256"]),
                             ("preparer-a", "reviewer-b", "https://github.com/getpatched/packaging-sample/pull/7", "c" * 64))
            self.assertEqual(tap["inventorySha256"], record()["inventorySha256"])
            self.assertEqual(tap["recordSha256"], fingerprint(record()))
            json.dumps(result)

    def test_additional_passing_tests_and_files(self):
        files = {**STOCK, "t/05plain.t": ["ok 1 - first", "ok 2 - second", "ok 3 - added", "1..3"],
                 "t/06new.t": ["1..1", "ok 1 - new"]}
        self.assertEqual(len(self.accepted(log(files))["approvedSkips"]), 5)

    def test_changed_new_missing_or_failed_tests_reject(self):
        beta = ["1..2", "ok 1 - parses"]
        delta_skip = "ok 1 # skipped no service in build environments"
        for name, body in (
                ("t/01alpha.t", [line.replace("for writes", "for updates") for line in STOCK["t/01alpha.t"]]),
                ("t/02beta.t", beta + ["not ok 2 - keeps cache # TODO another reason"]),
                ("t/02beta.t", beta + ["ok 2 - keeps cache"]),
                ("t/02beta.t", beta + ["not ok 2 - keeps cache"]),
                ("t/02beta.t", beta + ["ok 2 - keeps cache # TODO known upstream limitation"]),
                ("t/02beta.t", beta + ["not ok 2 # TODO known upstream limitation"]),
                ("t/02beta.t", beta + ["not ok 2 - keeps cache # todo known upstream limitation"]),
                ("t/03gamma.t", "requires another optional module"),
                ("t/03gamma.t", ["1..1", "ok 1 - now runs"]),
                ("t/04delta.t", ["1..2", "ok 1 # skip no service in build environments", "ok 2 - fallback"]),
                ("t/04delta.t", [delta_skip, "ok 2 - fallback", "1..2"]),
                ("t/04delta.t", ["1..3", delta_skip, "ok 2 - fallback", "ok 3 # skip new upstream skip"]),
                ("t/04delta.t", ["1..3", delta_skip, "ok 2 - fallback", delta_skip]),
                ("t/04delta.t", ["1..2", "    " + delta_skip, "ok 2 - fallback"]),
                ("t/04delta.t", ["1..2", "3: " + delta_skip, "ok 2 - fallback"]),
                ("t/04delta.t", ["1..2", delta_skip + " # TODO later", "ok 2 - fallback"]),
                ("t/04delta.t", ["1..2", delta_skip, "Bail out!  service vanished"]),
                ("t/04delta.t", ["1..2", "Testing ... started", delta_skip, "ok 2 - fallback"]),
                ("t/05plain.t", ["ok 1 - first", "1..1"]),
                ("t/06new.t", "new optional module"),
                ("t/06new.t", ["1..1", "ok 1 # skip new upstream skip"])):
            with self.subTest(name=name, body=body):
                self.rejected(log({**STOCK, name: body}))
        for name in STOCK:
            with self.subTest(missing=name):
                self.rejected(log({key: value for key, value in STOCK.items() if key != name}))
        moved = {("t/04other.t" if key == "t/04delta.t" else key): value for key, value in STOCK.items()}
        self.assertIn("missing stock test file t/04delta.t", self.rejected(log(moved)))

    def test_incomplete_harness_and_boundaries_reject(self):
        good = log()
        counts = next(line for line in good if line.startswith("Files="))
        summary = good.index("All tests successful.")
        beta_result = good.index(header("t/02beta.t")) + len(STOCK["t/02beta.t"]) + 1

        def swap(old, new):
            return [new if line == old else line for line in good]

        for lines in (
                swap("Result: PASS", "Result: FAIL"), swap("Result: PASS", "Result: NOTESTS"),
                [line for line in good if line != "All tests successful."],
                [line for line in good if line != "Result: PASS"],
                swap(counts, counts.replace("Files=5", "Files=6")),
                swap(counts, counts.replace("Tests=", "Tests=1")),
                good[:good.index(header("t/04delta.t")) + 3] + ["", END],
                good[:summary] + ["", END],
                good[:beta_result] + ["Dubious, test returned 1 (wstat 256, 0x100)", "Failed 1/2 subtests"]
                + good[beta_result + 1:],
                [line for line in good if line != "ok"],
                good[:summary] + [header("t/05plain.t"), "1..1", "ok 1 - again", "ok"] + good[summary:],
                swap(header("t/02beta.t"), "t/02 beta.t ........ "),
                [line for line in good if line != END], [line for line in good if line != BEGIN],
                [BEGIN, *good], [*good, END], [END, *good], [*good, BEGIN],
                swap(END, "2: " + END), swap(BEGIN, BEGIN + " again"), swap(BEGIN, "  " + BEGIN),
                swap("ok 1 - parses", "GP-PREPARE: helper output"),
                ["", BEGIN, "", END],
                [*good, header("t/07after.t"), "1..2", "ok 1 - after", "ok 2 # skip optional backend missing"],
                [*good, "The following tests FAILED:"]):
            with self.subTest(lines=lines):
                self.rejected(lines)
        repeated = good[:summary] + [header("t/05plain.t"), "1..1", "ok 1 - again", "ok"] + good[summary:]
        self.assertIn("Repeated test file t/05plain.t", self.rejected(repeated))
        self.assertIn("Missing GP-NATIVE-END", self.rejected(good[:-1]))

    def test_multiple_harness_runs_are_separate(self):
        twice = log(runs=2)
        result = self.accepted(twice, [record(twice)])
        self.assertEqual(len(result["approvedSkips"]), 10)
        self.assertTrue(any(item.startswith("inherited:2:") for item in result["approvedSkips"]))
        self.rejected(log(), [record(twice)])
        self.rejected(twice, [record()])

    def test_ambiguous_decoding_cannot_claim_exceptions(self):
        for byte in (b"\xff", b"\xfe"):
            lines = [text + byte.decode(errors="replace") if text.startswith("ok 2 # skip") else text
                     for text in log()]
            with self.assertRaises(ValueError):
                derive(lines)
            self.rejected(lines)

    def test_patch_set_includes_order_class_and_verified_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "patches").mkdir()
            (root / "package-manifest.json").write_text(json.dumps({"patchMetadata": "metadata.json"}))
            patches = []
            for name in ("a", "b", "c"):
                (root / "patches" / (name + ".patch")).write_bytes(name.encode())
                patches.append(dict(id=name, file=name + ".patch", sha256=hashlib.sha256(name.encode()).hexdigest()))
            metadata = root / "metadata.json"
            metadata.write_text(json.dumps({"patches": patches}))

            def measure(security, build):
                return inherited_tap.patch_digest(root, dict(patches=security, buildPatches=build),
                                                  lambda folder, relative: folder / relative)

            digest = measure(["a", "b"], ["c"])
            self.assertNotEqual(digest, measure(["b", "a"], ["c"]))
            self.assertNotEqual(digest, measure(["a"], ["b", "c"]))
            self.assertNotEqual(digest, measure(["a", "b"], []))
            (root / "patches/c.patch").write_bytes(b"edited")
            with self.assertRaises(ValueError):
                measure(["a", "b"], ["c"])
            patches[2]["sha256"] = hashlib.sha256(b"edited").hexdigest()
            metadata.write_text(json.dumps({"patches": patches}))
            self.assertNotEqual(digest, measure(["a", "b"], ["c"]))

    def test_record_must_match_build_inputs(self):
        current = context(INPUTS, DEPENDENCIES)
        for change in (dict(baselineVersion="1.0-0"), dict(architecture="arm64"),
                       dict(baseImage="debian@sha256:" + "f" * 64), dict(toolchainInventorySha256="f" * 64),
                       dict(sourceDescriptorSha256="f" * 64), dict(buildUser="gpbuild"),
                       dict(patchSetSha256="f" * 64), dict(platformCommit="a" * 40),
                       dict(testDependencies=["perl"]),
                       dict(archiveSnapshots={"debian": "20261202T000000Z", "debian-security": "20261201T000000Z"})):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "does not match"):
                select(INPUTS, DEPENDENCIES, [record(context=current | change)])
        for inputs, dependencies in ((INPUTS | {"toolchainInventorySha256": "f" * 64}, DEPENDENCIES),
                                     (INPUTS | {"buildUser": "gpbuild"}, DEPENDENCIES),
                                     (INPUTS, DEPENDENCIES + ["libextra-perl"])):
            with self.subTest(inputs=inputs, dependencies=dependencies), self.assertRaises(ValueError):
                select(inputs, dependencies, [record()])
        single = {key: value for key, value in INPUTS.items() if key != "archiveSnapshots"}
        with self.assertRaises(ValueError):
            select(single | {"archiveSnapshot": "20261201T000000Z"}, DEPENDENCIES, [record()])
        with self.assertRaisesRegex(ValueError, "source descriptor"):
            select(INPUTS | {"sourceAssets": INPUTS["sourceAssets"][1:]}, DEPENDENCIES, [record()])

    def test_record_needs_independent_bounded_review(self):
        for change in ({"reason": " "}, {"review": "https://github.com/getpatched/actions/issues/7"},
                       {"review": "https://github.com/other/actions/pull/7"},
                       {"review": "https://github.com/getpatched/packaging-sample/pull/7#review"},
                       {"reviewedBy": "preparer-a"}, {"reviewedBy": "PREPARER-A"}, {"reviewedBy": ""},
                       {"preparedBy": "bot[bot]"}, {"reviewed": (TODAY + timedelta(days=1)).isoformat()},
                       {"expires": (TODAY - timedelta(days=1)).isoformat()},
                       {"reviewed": (TODAY - timedelta(days=60)).isoformat(),
                        "expires": (TODAY + timedelta(days=31)).isoformat()},
                       {"expires": "20270101"}, {"controlLogSha256": "c" * 63},
                       {"inventorySha256": "f" * 64}, {"schemaVersion": 2}, {"extra": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                select(INPUTS, DEPENDENCIES, [record(**change)])
        incomplete = record()
        del incomplete["reviewedBy"]
        for records in ([incomplete], [record(), record()], [["not", "a", "record"]],
                        [record(log({"t/05plain.t": STOCK["t/05plain.t"]}))]):
            with self.subTest(records=records), self.assertRaises(ValueError):
                select(INPUTS, DEPENDENCIES, records)

    def test_inventory_is_explicit_and_fingerprinted(self):
        for edit in (lambda item: item.update(count=2), lambda item: item.update(lineSha256="*"),
                     lambda item: item.update(file="t/*.t"), lambda item: item.update(**{"class": "any"}),
                     lambda item: item.pop("lineSha256")):
            inventory = derive(log())
            edit(inventory["runs"][0]["exceptions"][0])
            for sha in (record()["inventorySha256"], fingerprint(inventory)):
                with self.subTest(inventory=inventory, sha=sha):
                    self.rejected(log(), [record(inventory=inventory, inventorySha256=sha)])
        inventory = derive(log())
        inventory["runs"][0]["files"].pop("t/05plain.t")
        smaller = record(inventory=inventory, inventorySha256=fingerprint(inventory))
        self.assertEqual(len(self.accepted(log(), [smaller])["approvedSkips"]), 5)
        with self.assertRaises(ValueError):
            derive(log() + ["", END])

    def test_failing_stock_logs_cannot_be_derived(self):
        good = log()
        for lines in ([line.replace("Result: PASS", "Result: FAIL") for line in good], good[:-3] + [END],
                      log({**STOCK, "t/05plain.t": ["1..1", "not ok 1 - broken"]})):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                derive(lines)

    def test_stock_and_candidate_require_the_same_complete_tap_protocol(self):
        for before, after in (
                ("ok 1 - parses", "ok 1 - parses\n3: unrelated line"),
                ("ok 1 - parses", "ok 1 - parses\n    t/invalid.t ..."),
                ("ok 1 - parses", "ok 1 - parses\nRunning upstream suite: post-build"),
                ("ok 1 - parses", "ok 1 - parses\nnot ok - broken"),
                ("1..3", "1..999"),
                ("1..3", ""),
                ("1..3", "1..3\n1..3"),
                ("ok 1 - first", "ok 2 - first"),
                ("ok 2 - second", "ok 2 - second\n1..3"),
                ("ok 2 - second", "ok 2 - second # TODO later"),
                ("All tests successful.", "Bail out! stopped\nAll tests successful."),
                ("All tests successful.", "FAIL: compilation\nAll tests successful."),
                ("All tests successful.", "not ok 3 - unexpected\nAll tests successful.")):
            with self.subTest(before=before, after=after):
                lines = [text for old in log() for text in (after.splitlines() if old == before else [old])]
                self.assertNotEqual(lines, log())
                with self.assertRaises(ValueError):
                    derive(lines)
                self.rejected(lines)

    def test_legacy_record_cannot_add_an_inherited_skip(self):
        skip = "ok 1 # skip legacy reason"
        approval = dict(POLICY, file="t/extra.t", phase="build", suite="native",
                        lineSha256=hashlib.sha256(skip.encode()).hexdigest(), reason="legacy",
                        review=record()["review"], expires=record()["expires"])
        lines = log({**STOCK, "t/extra.t": [skip, "1..1"]})
        evidence = Evidence(POLICY, NATIVE, approvals=[approval])
        evidence.inherited = select(INPUTS, DEPENDENCIES, [record()])
        for line in lines + ["100% tests passed, 0 tests failed out of 1"]:
            evidence.observe(line)
        with self.assertRaises(ValueError):
            evidence.verify(Path())

    def test_stock_capture_is_isolated_and_requires_success(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = Path(build_ci.__file__).with_name("stock-tap.sh")
            subprocess.run(["bash", "-n", script], check=True)
            self.assertNotIn("/recipe", script.read_text())
            command = ["docker", "run", "--network", "none", "image", "bash", "/build.sh"]
            with mock.patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, command)):
                with self.assertRaises(subprocess.CalledProcessError):
                    build_ci.capture_stock(command, root, INPUTS, DEPENDENCIES)
            self.assertFalse((root / "stock-control.json").exists())
            self.assertFalse((root / "test-evidence.json").exists())
            self.assertFalse((root / "build-inputs.json").exists())

    def test_review_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            stock = root / "stock.log"
            toolchain = root / "build-toolchain.tsv"
            toolchain.write_bytes(b"perl\t5.40\tamd64\n")
            inputs = INPUTS | {"toolchainInventorySha256": hashlib.sha256(toolchain.read_bytes()).hexdigest()}
            def emit(command, *, stdout, stderr, check):
                self.assertTrue(check)
                stdout.write(("\n".join(log()) + "\n").encode())
            with mock.patch.object(subprocess, "run", side_effect=emit):
                build_ci.capture_stock(["docker", "run"], root, inputs, DEPENDENCIES)
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                inherited_tap.main(["derive", str(root)])
            data = json.loads(output.getvalue())
            self.assertEqual(data["inventory"], derive(log()))
            self.assertEqual(data["controlLogSha256"], hashlib.sha256(stock.read_bytes()).hexdigest())
            self.assertIn("ok 2 # skip optional backend missing", errors.getvalue())
            template = data
            self.assertEqual(template["context"], context(inputs, DEPENDENCIES))
            with self.assertRaises(ValueError):
                select(inputs, DEPENDENCIES, [template])
            reviewed = template | {key: record()[key] for key in
                                   ("reason", "review", "preparedBy", "reviewedBy", "reviewed", "expires")}
            result = observed(log(), [reviewed], inputs).verify(Path())
            self.assertEqual(len(result["approvedSkips"]), 5)

            policy = root / "inherited-tap.json"
            verify = ["verify", str(root), "--policy", str(policy)]
            policy.write_text(json.dumps([template]))
            with redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
                inherited_tap.main(verify)
            unrelated = record(expires="2000-01-01", context=context(INPUTS | {"source": "other"}, []))
            policy.write_text(json.dumps([unrelated, reviewed]))
            with redirect_stdout(io.StringIO()):
                inherited_tap.main(verify)
            toolchain.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "toolchain"):
                inherited_tap.main(verify)
            toolchain.write_bytes(b"perl\t5.40\tamd64\n")
            stock.write_text("\n".join(log({**STOCK, "t/03gamma.t": "another reason"})) + "\n")
            with self.assertRaisesRegex(ValueError, "stock log"):
                inherited_tap.main(verify)

    def test_builder_markers_and_wiring(self):
        script = Path(inherited_tap.__file__).with_name("build.sh").read_text().splitlines()
        build = next(index for index, line in enumerate(script) if line.startswith("dpkg-buildpackage "))
        self.assertEqual(script[build - 1], "printf '\\nGP-NATIVE-BEGIN\\n'")
        self.assertEqual(script[build + 1], "printf '\\nGP-NATIVE-END\\n'")
        self.assertEqual(sum(BEGIN in line or END in line for line in script), 2)
        source = Path(inherited_tap.__file__).with_name("build_ci.py").read_text()
        call = source.index("inherited_tap.select(")
        self.assertEqual(source.count("inherited_tap.select("), 1)
        self.assertLess(source.index('build_inputs["toolchainInventorySha256"] ='), call)
        self.assertLess(source.index("case_matrix.run_pair("), call)
        self.assertLess(call, source.index('stage(reports, "start build container")'))


if __name__ == "__main__":
    unittest.main()
