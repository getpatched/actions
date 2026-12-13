import unittest

from runtime_evidence import loaded_path


class LoaderTests(unittest.TestCase):
    def test_require_exact_library_initialization(self):
        path = "/usr/lib/x86_64-linux-gnu/libpng16.so.16"
        line = "     123: calling init: " + path
        self.assertEqual(loaded_path(line, "libpng16.so.16"), path)
        for log in ("", "123: trying file=" + path, line + ".1", line + "\n" + line):
            with self.subTest(log=log), self.assertRaises(ValueError):
                loaded_path(log, "libpng16.so.16")


class InstalledTests(unittest.TestCase):
    def test_require_exact_binary_and_archive(self):
        from runtime_evidence import package_identity

        query = "installed\tlibpng-dev\t1.6.37-2\tamd64"
        expected = {"package": "libpng-dev", "version": "1.6.37-2", "architecture": "amd64",
                    "debSha256": "a" * 64}
        self.assertEqual(package_identity(query, "a" * 64, expected), expected)
        for field in query.split("\t"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                package_identity(query.replace(field, "different"), "a" * 64, expected)
        with self.assertRaises(ValueError):
            package_identity(query, "b" * 64, expected)


class PayloadTests(unittest.TestCase):
    def test_hash_exact_archived_library_and_reject_wrong_file(self):
        from runtime_evidence import payload_digest
        import hashlib
        import io
        import tarfile

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            item = tarfile.TarInfo("./usr/lib/libsample.so.1.0")
            item.size = 3
            archive.addfile(item, io.BytesIO(b"abc"))
        digest = hashlib.sha256(b"abc").hexdigest()
        self.assertEqual(payload_digest(buffer.getvalue(), "/usr/lib/libsample.so.1.0"), digest)
        with self.assertRaises(ValueError):
            payload_digest(buffer.getvalue(), "/wrong/libsample.so.1.0")


class ProofTests(unittest.TestCase):
    def test_require_exact_context_inventory_and_observed_consumer(self):
        from runtime_evidence import PROFILES
        from runtime_proof import validate_observation

        profile = PROFILES["libpng1.6", "ubuntu-focal-amd64"]
        context = {"phase": "candidate", "packages": [{"package": "libpng16-16"}]}
        report = {"context": context, "installed": context["packages"], "exitCode": 0,
                  "compilerVersion": "9.4.0", "compilerTarget": "x86_64-linux-gnu",
                  "consumerSha256": profile["consumerSha256"], "executableSha256": "e" * 64,
                  "inventorySha256": "a" * 64,
                  "library": {"owner": "libpng16-16", "loaded": "/lib/x86_64-linux-gnu/libpng16.so.16",
                              "resolved": "/usr/lib/x86_64-linux-gnu/libpng16.so.16.37.0",
                              "archiveMemberSha256": "c" * 64, "sha256": "c" * 64}}
        validate_observation(report, context, profile, "a" * 64)
        for changes in ({"context": dict(context, phase="baseline")}, {"installed": []},
                        {"exitCode": False}, {"exitCode": 1}, {"compilerVersion": ""},
                        {"consumerSha256": "d" * 64}, {"inventorySha256": "e" * 64},
                        {"library": dict(report["library"], sha256="d" * 64)},
                        {"library": dict(report["library"], owner="other")},
                        {"library": dict(report["library"], loaded="/tmp/libpng16.so.16")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_observation({**report, **changes}, context, profile, "a" * 64)


    def test_require_exact_archive_set_and_build_binding(self):
        import tempfile
        from pathlib import Path
        from runtime_evidence import PROFILES
        from runtime_proof import plan

        profile = PROFILES["libpng1.6", "ubuntu-focal-amd64"]
        names = list(profile["original"])
        policy = dict(source="libpng1.6", targetId="ubuntu-focal-amd64", binaryPackages=names,
                      baselineBinaryVersions=dict.fromkeys(names, "1.6.37-2"), version="1.6.37-2+getpatched1")
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            inputs = folder / "build-inputs.json"
            inputs.write_text("first")
            apt = folder / "signed-apt.txt"
            lines = ["b" * 64 + "  ./" + n + "_1.6.37-2+getpatched1_amd64.deb\n" for n in names]
            apt.write_text("".join(lines))
            original = plan(folder, policy, "baseline")
            candidate = plan(folder, policy, "candidate")
            self.assertEqual(original["packages"][0]["debSha256"], profile["original"][names[0]])
            self.assertEqual(candidate["packages"][0]["debSha256"], "b" * 64)
            inputs.write_text("second")
            self.assertNotEqual(candidate, plan(folder, policy, "candidate"))
            for records in (lines[1:], lines + lines[:1]):
                apt.write_text("".join(records))
                with self.assertRaises(ValueError):
                    plan(folder, policy, "candidate")
