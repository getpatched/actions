import unittest


def signing_header():
    return ("Test signing fingerprint: " + "A" * 40 + "\n"
            + "".join("f" * 64 + "  " + f + "\n"
                      for f in ("InRelease", "Release", "Release.gpg", "Packages", "Sources")))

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
            with self.assertRaises(ValueError):
                plan(folder, policy, "candidate")
            apt.write_text(signing_header() + "".join(lines))
            original = plan(folder, policy, "baseline")
            candidate = plan(folder, policy, "candidate")
            self.assertEqual(original["packages"][0]["debSha256"], profile["original"][names[0]])
            self.assertEqual(candidate["packages"][0]["debSha256"], "b" * 64)
            inputs.write_text("second")
            self.assertNotEqual(candidate, plan(folder, policy, "candidate"))
            for records in (lines[1:], lines + lines[:1]):
                apt.write_text(signing_header() + "".join(records))
                with self.assertRaises(ValueError):
                    plan(folder, policy, "candidate")


class SourceDocumentTests(unittest.TestCase):
    def test_materializer_receives_distinct_runtime_inputs(self):
        from pathlib import Path
        import shlex
        from build_ci import source_mounts
        script = Path(__file__).with_name("build.sh").read_text()
        command = script.split("python3 /materialize-package.py ", 1)[1].split("\ndpkg-source", 1)[0]
        args = shlex.split(command)
        policy = args[args.index("--policy") + 1]
        provenance = args[args.index("--provenance") + 1]
        self.assertNotEqual(policy, provenance)
        for runtime in (False, True):
            folder = Path("/reports")
            original = Path("/validated.json")
            mounts = source_mounts(original, folder, runtime)
            for dest, name in [(policy, "runtime-policy.json"), (provenance, "runtime-provenance.json")]:
                src = folder / name if runtime else original
                self.assertIn(f"type=bind,src={src},dst={dest},readonly", mounts)

    def test_build_uses_both_platform_documents(self):
        from pathlib import Path
        from unittest.mock import Mock, patch
        from runtime_proof import source_documents
        import tempfile
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "packages.json").write_text("{}")
            full = {"policy": {"release": "focal"}}
            shared = Mock()
            shared.load_recipe.return_value = full
            shared.build_source_provenance.return_value = {"recipeCommit": "a"*40}
            check = Mock()
            inputs = dict(recipeCommit="a"*40, platformPolicySha256="b"*64, sourceAssets=["orig"])
            policy = dict(targetId="ubuntu-focal-amd64")
            with patch.dict("sys.modules", package_recipe=shared, installed_runtime=check):
                docs = source_documents(root, root, policy, inputs)
                with self.assertRaisesRegex(ValueError, "test assets"):
                    source_documents(root, root, policy, dict(inputs, testAssets=[{"name": "unknown"}]))
            shared.load_recipe.assert_called_once_with(root, {}, policy["targetId"])
            check.check_policy.assert_called_once_with(full, policy)
            shared.build_source_provenance.assert_called_once_with(root, full, "a"*40, "b"*64, ["orig"], [])
            self.assertEqual(docs["runtime-policy.json"], '{\n  "release": "focal"\n}\n')
            self.assertIn("a"*40, docs["runtime-provenance.json"])


class ReplayTests(unittest.TestCase):
    def test_require_complete_consistent_pair(self):
        import json
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from runtime_evidence import sha256, PROFILES
        from runtime_proof import plan, verify
        from scan_inventory import TRIVY

        source, target = "libpng1.6", "ubuntu-focal-amd64"
        profile = PROFILES[source, target]
        names = list(profile["original"])
        versions = dict.fromkeys(names, "1.6.37-2")
        version = "1.6.37-2+getpatched1"
        asset = dict(name="original.dsc", bytes=1, sha256="d" * 64)
        upstream = dict(name="libpng1.6_1.6.37.orig.tar.gz", bytes=1, sha256="d" * 64)
        policy = dict(source=source, targetId=target, binaryPackages=names, version=version,
                      baseVersion="1.6.37-2", baselineBinaryVersions=versions, descriptor=asset, sourceFiles=[upstream])
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)

            def save(name, value):
                path = root / name
                path.write_text(value if isinstance(value, str) else json.dumps(value))
                return sha256(path)

            consumer = root / "ci" / target / "compatibility.c"
            consumer.parent.mkdir(parents=True)
            consumer.write_text("test program")
            save(f"ci/{target}/native-tests.json", dict(format="automake", minimum=32))
            snapshot = dict(baseImage="ubuntu:20.04", archiveSnapshot="20261025T000000Z", architecture="amd64")
            config = save("packages.json", {"targets": {target: dict(snapshot, distribution="Ubuntu",
                          releaseVersion="20.04", build={"containerPlatform": "linux/amd64"})}})
            identity = dict(source=source, targetId=target, recipeCommit="a"*40, toolingCommit="a"*40)
            scope = dict(baselineVersion="1.6.37-2", candidateVersion=version, baselineBinaryVersions=versions)
            inventory_hash = save("build-toolchain.tsv", "gcc\t4:9.3.0-1\tamd64\ngcc-9\t9.4.0-1\tamd64\n")
            save("build-inputs.json", dict(identity, **snapshot, **scope, platformCommit="a"*40,
                 platformPolicySha256=config, containerPlatform="linux/amd64", builderImageId="sha256:"+"a"*64,
                 sourceAssets=[asset, upstream], binaryPackages=names, toolchainInventorySha256=inventory_hash))
            save("installed-tests.txt", f"{target} {version} smoke compatibility\n")
            save("signature-verification.txt", "Verified matching InRelease and Release.gpg signatures and detached APT source retrieval")
            files = [source + "_" + version + ext for ext in (".dsc", ".debian.tar.xz")] + [upstream["name"]]
            save("signed-apt.txt", signing_header() + "".join("b"*64 + f"  ./{n}_{version}_amd64.deb\n" for n in names)
                 + "".join("d"*64 + "  source/" + n + "\n" for n in files))
            save("source-retrieval.txt", f"Verified source retrieval: {source}={version}\n"
                 + "".join("d"*64 + "  ./" + n + "\n" for n in files))
            scans, hashes = {}, {}
            for phase in ("baseline", "candidate"):
                inventory = ("a" if phase == "baseline" else "b") * 64
                installed = versions[names[0]] if phase == "baseline" else version
                release = installed.split("-")[-1]
                ids = [dict(Name=n, Arch="amd64", ID=n+"@"+installed, Version="1.6.37", Release=release,
                            SrcName=source, SrcVersion="1.6.37", SrcRelease=release) for n in names]
                ids.append(dict(Name="gcc-9", ID="gcc-9@9.4.0-1", Arch="amd64", Version="9.4.0", Release="1"))
                raw = {"Metadata": {"OS": {"Family": "ubuntu", "Name": "20.04"}},
                       "Results": [dict(Class="os-pkgs", Packages=ids)]}
                scans[phase] = dict(inventorySha256=inventory, findings=[],
                                    digest=save(f"vulnerability-{phase}.json", raw))
                context = plan(root, policy, phase)
                hashes[phase] = save(f"runtime-{phase}.json", dict(context=context, installed=context["packages"],
                    exitCode=0, compilerVersion="9.4.0", compilerTarget=profile["triplet"],
                    consumerSha256=sha256(consumer), executableSha256="a"*64, inventorySha256=inventory,
                    library=dict(owner=profile["owner"], loaded="/lib/x86_64-linux-gnu/libpng16.so.16",
                                 resolved=profile["resolved"], archiveMemberSha256="b"*64, sha256="b"*64)))
            db = dict(Version=2, UpdatedAt="2026-03-03T00:00:00Z", DownloadedAt="2026-03-03T01:00:00Z",
                      NextUpdate="2026-03-04T00:00:00Z")
            summary = dict(scope, target=target, databaseSha256="b"*64, databaseMetadata=db, scanner=TRIVY, scans=scans,
                           newFindings=[], absentFromCandidateScan=[])
            comparison = save("vulnerability-comparison.json", summary)
            save("test-evidence.json", dict(identity, version=version, observed=32, minimum=32, format="automake",
                 approvedSkips=[], pairedScan=True, compatibility=True, smoke=True,
                 runtimeSha256=hashes, scanComparisonSha256=comparison))
            docs = {"runtime-policy.json": "{}\n", "runtime-provenance.json": "{}\n"}
            for name, value in docs.items():
                save(name, value)
            with patch("runtime_proof.revision", return_value="a"*40), patch.dict(profile, consumerSha256=sha256(consumer)), \
                    patch("runtime_proof.source_documents", return_value=docs):
                verify(root, policy, root, root)
                for name in ("source-retrieval.txt", "installed-tests.txt", "runtime-baseline.json",
                             "runtime-policy.json", "runtime-provenance.json",
                             "runtime-candidate.json", "signed-apt.txt", "build-toolchain.tsv",
                             "vulnerability-comparison.json", "vulnerability-baseline.json"):
                    path = root / name
                    original = path.read_text()
                    path.unlink()
                    with self.subTest(missing=name), self.assertRaises(FileNotFoundError):
                        verify(root, policy, root, root)
                    path.write_text(original.replace("d"*64, "a"*64) if name == "source-retrieval.txt" else original + " ")
                    with self.subTest(altered=name), self.assertRaises(ValueError):
                        verify(root, policy, root, root)
                    path.write_text(original)
                tests = json.loads((root / "test-evidence.json").read_text())
                for bad in (dict(minimum=1, observed=1), dict(format="other"), dict(observed=32.5)):
                    save("test-evidence.json", dict(tests, **bad))
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        verify(root, policy, root, root)
                save("test-evidence.json", tests)
                for filename in ("signed-apt.txt", "source-retrieval.txt"):
                    p = root / filename
                    p.write_text(p.read_text().replace(upstream["name"], "other.orig.tar.gz"))
                with self.assertRaisesRegex(ValueError, "source pin"):
                    verify(root, policy, root, root)
                for filename in ("signed-apt.txt", "source-retrieval.txt"):
                    p = root / filename
                    p.write_text(p.read_text().replace("other.orig.tar.gz", upstream["name"]))
                for bad in (dict(summary, scanner="other"), dict(summary, databaseMetadata={}),
                            dict(summary, scans=dict(scans, candidate=dict(scans["candidate"], inventorySha256="a"*64))),
                            None):
                    if bad is None:
                        digest = save("vulnerability-candidate.json", {})
                        bad = dict(summary, scans=dict(scans, candidate=dict(scans["candidate"], digest=digest)))
                    tests["scanComparisonSha256"] = save("vulnerability-comparison.json", bad)
                    save("test-evidence.json", tests)
                    with self.assertRaises(ValueError):
                        verify(root, policy, root, root)
                for packages in (ids + [ids[0]], [dict(ids[0], Arch="arm64"), *ids[1:]],
                                 [dict(ids[0], SrcName="unrelated"), *ids[1:]],
                                 [dict(ids[0], Release="2"), *ids[1:]],
                                 [*ids[:-1], dict(ids[-1], Version="9.3.0")]):
                    raw["Results"][0]["Packages"] = packages
                    scans["candidate"]["digest"] = save("vulnerability-candidate.json", raw)
                    tests["scanComparisonSha256"] = save("vulnerability-comparison.json", summary)
                    save("test-evidence.json", tests)
                    with self.assertRaises(ValueError):
                        verify(root, policy, root, root)


class WorkflowTests(unittest.TestCase):
    def test_require_build_compiler_for_target(self):
        from runtime_proof import validate_toolchain
        gcc = "gcc\t4:9.3.0-1\tamd64\n"
        compiler = "gcc-9\t9.4.0-1\tamd64\n"
        validate_toolchain(gcc + compiler, "amd64", "9.4.0")
        for bad in ("gcc", gcc, gcc + compiler.replace("amd64", "arm64"), gcc + compiler * 2,
                    gcc + compiler.replace("9.4.0", "9.3.0"), gcc + compiler + "bad"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_toolchain(bad, "amd64", "9.4.0")

    def test_require_proof_even_when_tooling_omits_it(self):
        import json
        from pathlib import Path
        import os
        import subprocess
        import sys
        import tempfile
        import textwrap

        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/package-ci.yml").read_text()
        code = textwrap.dedent(workflow.split("<<'PYCODE'\n", 1)[1].split("\n          PYCODE", 1)[0])
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            data = dict(source="libpng1.6", targetId="ubuntu-focal-amd64", minimum=32, observed=32,
                        version="1", recipeCommit="a"*40, toolingCommit="b"*40, approvedSkips=[],
                        pairedScan=True, compatibility=True, smoke=True, format="automake")
            (folder / "test-evidence.json").write_text(json.dumps(data))
            (folder / "build-inputs.json").write_text(json.dumps(dict(data, candidateVersion="1")))
            env = dict(os.environ, GITHUB_REPOSITORY="getpatched/packaging-libpng1.6",
                       RECIPE_SHA=data["recipeCommit"], TOOLING_SHA=data["toolingCommit"], TARGET=data["targetId"])
            result = subprocess.run([sys.executable, "-c", code, work], env=env, cwd=work, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Missing runtime evidence", result.stderr)
