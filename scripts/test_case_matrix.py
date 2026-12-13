import json
from pathlib import Path
import tempfile
import unittest

from case_matrix import compare, load, parse


class CaseMatrixTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "ci/debian-test-amd64/test-matrix.json"
        self.config.parent.mkdir(parents=True)
        self.config.with_name("coverage.sh").write_text("echo test")
        self.config.write_text(json.dumps({"schemaVersion": 1, "profiles": [
            {"name": "debug", "features": ["debug"], "minimum": 2}]}))

    def resolve(self):
        def checked(root, path):
            file = root / path
            if file.is_symlink() or not file.is_file():
                raise ValueError(path)
            return file
        return load(self.root, self.config.parent.name, checked)

    def test_strict_opt_in(self):
        self.assertEqual(self.resolve()[0]["name"], "debug")
        for value in ("../path", "bad name", "x\ny", "a" * 50):
            self.config.write_text(json.dumps({"schemaVersion": 1, "profiles": [
                {"name": value, "features": ["tls"], "minimum": 1}]}))
            with self.assertRaises(ValueError):
                self.resolve()
        self.config.unlink()
        with self.assertRaises(ValueError):
            self.resolve()
        self.config.with_name("coverage.sh").unlink()
        self.assertEqual(self.resolve(), [])

    def test_pair(self):
        base = parse("case\t1\ncase\t2\npass\t1\npass\t2\n", 2)
        self.assertTrue(compare(base, base)["passed"])
        for verdict in ("fail", "skip", "disabled", "unavailable"):
            other = parse(f"case\t1\ncase\t2\npass\t1\n{verdict}\t2\treason\n", 2)
            result = compare(base, other)
            self.assertFalse(result["passed"])
            self.assertEqual(result["lostPasses"], ["2"])
            self.assertFalse(compare(other, base)["passed"])

    def test_incomplete(self):
        for text in ("", "case\t1\npass\t1", "case\t1\ncase\t2\npass\t1",
                     "case\t1\ncase\t2\npass\t1\npass\t1\npass\t2",
                     "case\t1\ncase\t2\npass\t1\npass\t2\npass\t3",
                     "case\t1\ncase\t2\npass\t1\npass\t2\ninvalid"):
            result = parse(text, 2)
            self.assertFalse(compare(result, result)["passed"])

    def test_failed_export_runs_second_phase_and_records_missing_evidence(self):
        import tarfile
        from case_matrix import run_pair
        phases = []

        def execute(phase, destination):
            phases.append(phase)
            if phase == "baseline":
                raise tarfile.ReadError()
            destination.write_text("case\t1\ncase\t2\npass\t1\npass\t2\n")

        with self.assertRaises(ValueError):
            run_pair(self.resolve()[0], {}, self.root, execute)
        self.assertEqual(phases, ["baseline", "patched"])
        report = json.loads((self.root / "coverage.json").read_text())
        self.assertFalse(report["passed"])
        self.assertTrue(report["baseline"]["errors"])
        self.assertEqual(len(report["patched"]["cases"]), 2)

    def test_inventory_must_match(self):
        a = parse("case\t1\npass\t1\n", 1)
        b = parse("case\t2\npass\t2\n", 1)
        self.assertFalse(compare(a, b)["passed"])
        self.assertEqual(compare(a, b)["inventoryChanges"], ["1", "2"])

    def test_invalid_profiles(self):
        profile = self.resolve()[0]
        for extra in ({"minimum": True}, {"minimum": 0}, {"features": ["x", "x"]},
                      {"features": []}, {"skip": True}):
            self.config.write_text(json.dumps({"schemaVersion": 1, "profiles": [{**profile, **extra}]}))
            with self.assertRaises(ValueError):
                self.resolve()
