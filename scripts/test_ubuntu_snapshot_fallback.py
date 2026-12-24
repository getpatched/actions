import gzip
import hashlib
import json
import lzma
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import ubuntu_snapshot_fallback as fallback


SNAPSHOT_URL = (
    "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/"
    "pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb"
)
PACKAGE = b"fixture Ubuntu package bytes"
PACKAGE_RECORD = (
    "Package: libxfixes3\n"
    "Version: 1:5.0.3-2\n"
    "Architecture: amd64\n"
    "Filename: pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb\n"
    f"Size: {len(PACKAGE)}\n"
    f"SHA256: {hashlib.sha256(PACKAGE).hexdigest()}\n"
)
PACKAGES_XZ = lzma.compress(PACKAGE_RECORD.encode())
RELEASE = (
    "Origin: Ubuntu\n"
    "SHA256:\n"
    f" {hashlib.sha256(PACKAGES_XZ).hexdigest()} {len(PACKAGES_XZ)} "
    "main/binary-amd64/Packages.xz\n"
    "SHA1:\n"
)
INRELEASE = b"fixture clearsigned Release"
PROFILE = {
    "distribution": "Ubuntu",
    "architecture": "amd64",
    "archiveSnapshot": "20261025T000000Z",
    "aptSources": [{
        "type": "both",
        "uri": "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/",
        "suites": ["focal"],
        "components": ["main"],
    }],
}


class FallbackTests(unittest.TestCase):
    def test_only_transient_failed_snapshot_package_urls_are_selected(self):
        output = "\n".join((
            f"E: Failed to fetch {SNAPSHOT_URL} 503 Service Unavailable",
            "E: Failed to fetch https://example.invalid/pool/main/pkg.deb 503 Service Unavailable",
            f"Get:1 {SNAPSHOT_URL} 200 OK",
        ))
        self.assertEqual(fallback.failed_snapshot_fetches(output), [SNAPSHOT_URL])
        for reason in ("Temporary failure resolving 'snapshot.ubuntu.com'", "Unable to connect to snapshot.ubuntu.com:https:"):
            self.assertEqual(fallback.failed_snapshot_fetches(f"E: Failed to fetch {SNAPSHOT_URL}  {reason}"), [SNAPSHOT_URL])
        # BuildKit prefixes each line with elapsed seconds, which can look like a status.
        permanent = f"#10 12.503 E: Failed to fetch {SNAPSHOT_URL}  404  Not Found [IP: 185.125.190.50 443]"
        self.assertEqual(fallback.failed_snapshot_fetches(permanent), [])
        self.assertEqual(fallback.failed_snapshot_fetches(
            f"E: Failed to fetch {SNAPSHOT_URL}\n503 unrelated"), [])

    def test_failed_package_log_selects_only_apt_resolved_suite_and_component(self):
        output = "\n".join((
            "#10 12.0 Err:2 https://snapshot.ubuntu.com/ubuntu/20261025T000000Z focal/main amd64 libxfixes3 amd64 1:5.0.3-2",
            f"#10 12.1 E: Failed to fetch {SNAPSHOT_URL}  503  Service Unavailable [IP: 185.125.190.50 443]",
        ))
        self.assertEqual(fallback.failed_snapshot_index_hints(output),
                         {SNAPSHOT_URL: ("focal", "main")})
        ambiguous = output + "\n" + output.replace("focal/main", "focal-updates/main")
        self.assertEqual(fallback.failed_snapshot_index_hints(ambiguous), {})

    def test_only_transient_failed_snapshot_binary_index_urls_are_selected(self):
        index_url = "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages"
        output = "\n".join((
            f"E: Failed to fetch {index_url} 503 Service Unavailable",
            "E: Failed to fetch https://example.invalid/dists/focal/main/binary-amd64/Packages 503 Service Unavailable",
            f"Get:1 {index_url} 200 OK",
            f"E: Failed to fetch {index_url} 404 Not Found",
        ))
        self.assertEqual(fallback.failed_snapshot_indexes(output), [index_url])

    def test_deb822_parser_keeps_folded_fields(self):
        records = list(fallback.iter_deb822("Package: fixture\nDescription: first\n second\n\n"))
        self.assertEqual(records, [{"Package": "fixture", "Description": "first\nsecond"}])

    def test_signed_gzip_index_can_replace_unavailable_xz_variant(self):
        packages_gz = gzip.compress(PACKAGE_RECORD.encode())
        release = (
            "SHA256:\n"
            f" {hashlib.sha256(PACKAGES_XZ).hexdigest()} {len(PACKAGES_XZ)} main/binary-amd64/Packages.xz\n"
            f" {hashlib.sha256(packages_gz).hexdigest()} {len(packages_gz)} main/binary-amd64/Packages.gz\n"
            "SHA1:\n"
        )

        def read_url(url, _limit):
            if url.endswith("Packages.xz"):
                raise TimeoutError("Snapshot index transport timed out")
            self.assertTrue(url.endswith("Packages.gz"))
            return packages_gz

        with mock.patch.object(fallback, "_read_url", side_effect=read_url):
            contents, digest, size, url, source, _, _ = fallback._checked_packages_index(
                "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z",
                "focal", "main", "amd64", release,
            )
        self.assertIn("Package: libxfixes3", contents)
        self.assertEqual(digest, hashlib.sha256(packages_gz).hexdigest())
        self.assertEqual(size, len(packages_gz))
        self.assertTrue(url.endswith("Packages.gz"))
        self.assertEqual(source, "snapshot")

    def test_signed_gzip_index_retries_after_transient_xz_http_status(self):
        packages_gz = gzip.compress(PACKAGE_RECORD.encode())
        release = (
            "SHA256:\n"
            f" {hashlib.sha256(PACKAGES_XZ).hexdigest()} {len(PACKAGES_XZ)} main/binary-amd64/Packages.xz\n"
            f" {hashlib.sha256(packages_gz).hexdigest()} {len(packages_gz)} main/binary-amd64/Packages.gz\n"
            "SHA1:\n"
        )

        for status in (408, 429):
            def read_url(url, _limit):
                if url.endswith("Packages.xz"):
                    raise fallback.HTTPError(url, status, "transient", None, None)
                self.assertTrue(url.endswith("Packages.gz"))
                return packages_gz

            with self.subTest(status=status), mock.patch.object(fallback, "_read_url", side_effect=read_url):
                contents, _, _, url, source, _, _ = fallback._checked_packages_index(
                    "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z",
                    "focal", "main", "amd64", release,
                )
            self.assertIn("Package: libxfixes3", contents)
            self.assertTrue(url.endswith("Packages.gz"))
            self.assertEqual(source, "snapshot")

    def test_hash_matching_canonical_mirror_index_recovers_snapshot_502(self):
        def read_url(url, _limit):
            if url.startswith("https://snapshot.ubuntu.com/"):
                raise fallback.HTTPError(url, 502, "upstream unavailable", None, None)
            if url == fallback.INDEX_MIRROR_BASES[0] + "dists/focal/main/binary-amd64/Packages.xz":
                return PACKAGES_XZ
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(fallback, "_read_url", side_effect=read_url):
            contents, digest, size, url, source, _, _ = fallback._checked_packages_index(
                "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z",
                "focal", "main", "amd64", RELEASE,
            )
        self.assertIn("Package: libxfixes3", contents)
        self.assertEqual(digest, hashlib.sha256(PACKAGES_XZ).hexdigest())
        self.assertEqual(size, len(PACKAGES_XZ))
        self.assertEqual(url, fallback.INDEX_MIRROR_BASES[0] + "dists/focal/main/binary-amd64/Packages.xz")
        self.assertEqual(source, "canonical-mirror")

    def test_mirror_index_hash_mismatch_is_rejected_and_other_signed_variant_can_match(self):
        packages_gz = gzip.compress(PACKAGE_RECORD.encode())
        release = (
            "SHA256:\n"
            f" {hashlib.sha256(PACKAGES_XZ).hexdigest()} {len(PACKAGES_XZ)} main/binary-amd64/Packages.xz\n"
            f" {hashlib.sha256(packages_gz).hexdigest()} {len(packages_gz)} main/binary-amd64/Packages.gz\n"
            "SHA1:\n"
        )

        def read_url(url, _limit):
            if url.endswith("Packages.xz"):
                if url.startswith("https://snapshot.ubuntu.com/"):
                    raise TimeoutError("snapshot unavailable")
                return PACKAGES_XZ + b"tampered"
            if url.endswith("Packages.gz"):
                if url.startswith("https://snapshot.ubuntu.com/"):
                    raise TimeoutError("snapshot unavailable")
                return packages_gz
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(fallback, "_read_url", side_effect=read_url):
            contents, digest, _, url, source, _, _ = fallback._checked_packages_index(
                "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z",
                "focal", "main", "amd64", release,
            )
        self.assertIn("Package: libxfixes3", contents)
        self.assertEqual(digest, hashlib.sha256(packages_gz).hexdigest())
        self.assertTrue(url.endswith("Packages.gz"))
        self.assertEqual(source, "canonical-mirror")

    def test_no_matching_signed_index_fails_closed(self):
        def read_url(url, _limit):
            if url.endswith("Packages.xz"):
                if url.startswith("https://snapshot.ubuntu.com/"):
                    raise TimeoutError("snapshot unavailable")
                return PACKAGES_XZ + b"different bytes"
            raise AssertionError(f"unexpected fetch: {url}")

        with mock.patch.object(fallback, "_read_url", side_effect=read_url):
            with self.assertRaisesRegex(RuntimeError, "no retrievable.*Packages index"):
                fallback._checked_packages_index(
                    "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z",
                    "focal", "main", "amd64", RELEASE,
                )

    def test_index_recovery_writes_signed_provenance_and_apt_cache_manifest(self):
        failed_url = "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages"

        def read_url(url, _limit):
            if url.endswith("/dists/focal/InRelease"):
                return INRELEASE
            if url.startswith("https://snapshot.ubuntu.com/") and url.endswith("/main/binary-amd64/Packages.xz"):
                raise fallback.HTTPError(url, 503, "Snapshot unavailable", None, None)
            if url == fallback.INDEX_MIRROR_BASES[0] + "dists/focal/main/binary-amd64/Packages.xz":
                return PACKAGES_XZ
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback, "_verify_inrelease", return_value=(RELEASE, "790BC7277767219C42C86F933B4FE6ACC0B21F32")):
            root = Path(temp)
            fallback.recover_verified_snapshot_indexes(
                [failed_url], PROFILE, root / "apt-fallback", root / "apt-fallback.json",
                keyring=root / "fixture.gpg",
            )
            cache_name = "snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal_main_binary-amd64_Packages"
            cache_path = root / "apt-fallback/index-cache" / cache_name
            self.assertEqual(cache_path.read_bytes(), PACKAGE_RECORD.encode())
            mapping = (root / "apt-fallback/verified-index-mapping.tsv").read_text().splitlines()
            release_name = "snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal_InRelease"
            self.assertEqual((root / "apt-fallback/index-cache" / release_name).read_bytes(), INRELEASE)
            expected = [
                "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/InRelease"
                f"\t{release_name}\t{hashlib.sha256(INRELEASE).hexdigest()}",
                f"{failed_url}\t{cache_name}\t{hashlib.sha256(PACKAGE_RECORD.encode()).hexdigest()}",
            ]
            self.assertEqual(mapping, expected)
            # A later attempt that fails elsewhere must keep the earlier recovery.
            fallback.recover_verified_snapshot_indexes(
                [], PROFILE, root / "apt-fallback", root / "apt-fallback.json", keyring=root / "fixture.gpg")
            self.assertEqual((root / "apt-fallback/verified-index-mapping.tsv").read_text().splitlines(), expected)
            record = json.loads((root / "apt-fallback.json").read_text())["verifiedIndexes"][0]
            # Never pair an index with an InRelease that did not authenticate it, or list a missing file.
            for folder, changed in (("apt-fallback", True), ("fresh", False)):
                if changed:
                    (root / folder / "index-cache" / release_name).write_bytes(INRELEASE + b"newer")
                fallback.recover_verified_snapshot_indexes(
                    [], PROFILE, root / folder, root / "apt-fallback.json", keyring=root / "fixture.gpg")
                self.assertEqual((root / folder / "verified-index-mapping.tsv").read_text(), "")
            # The same request recovers both files again.
            fallback.recover_verified_snapshot_indexes(
                [failed_url], PROFILE, root / "apt-fallback", root / "apt-fallback.json", keyring=root / "fixture.gpg")
            self.assertEqual((root / "apt-fallback/verified-index-mapping.tsv").read_text().splitlines(), expected)
            self.assertTrue(record["verified"])
            self.assertEqual(record["packagesIndexSource"], "canonical-mirror")
            self.assertEqual(record["packagesIndexSha256"], hashlib.sha256(PACKAGES_XZ).hexdigest())
            self.assertEqual(record["ubuntuArchiveSigner"], "790BC7277767219C42C86F933B4FE6ACC0B21F32")

    def test_recovery_verifies_signed_index_hash_and_package_bytes(self):
        def read_url(url, _limit):
            if url.endswith("/dists/focal/InRelease"):
                return INRELEASE
            if url.endswith("/main/binary-amd64/Packages.xz"):
                return PACKAGES_XZ
            if url == fallback.ARCHIVE_BASES[0] + "pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb":
                return PACKAGE
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback, "_verify_inrelease", return_value=(RELEASE, "790BC7277767219C42C86F933B4FE6ACC0B21F32")):
            root = Path(temp)
            destination = root / "apt-fallback"
            report_path = root / "apt-fallback.json"
            verified = fallback.download_verified_fallbacks(
                [SNAPSHOT_URL], PROFILE, destination, report_path, keyring=root / "fixture.gpg",
                index_hints={SNAPSHOT_URL: ("focal", "main")},
            )
            self.assertEqual(verified, [SNAPSHOT_URL])
            package_path = destination / "libxfixes3_1%3a5.0.3-2_amd64.deb"
            self.assertEqual(package_path.read_bytes(), PACKAGE)
            report = json.loads(report_path.read_text())
            self.assertTrue(report["verifiedPackages"][0]["verified"])
            self.assertEqual(report["verifiedPackages"][0]["sha256"], hashlib.sha256(PACKAGE).hexdigest())
            self.assertEqual(report["verifiedPackages"][0]["ubuntuArchiveSigner"],
                             "790BC7277767219C42C86F933B4FE6ACC0B21F32")

    def test_recovery_retries_transient_snapshot_inrelease_failures(self):
        attempts = 0

        def read_url(url, _limit):
            nonlocal attempts
            if url.endswith("/dists/focal/InRelease"):
                attempts += 1
                if attempts < 3:
                    status = 503 if attempts == 1 else 500
                    raise fallback.HTTPError(url, status, "transient Snapshot failure", None, None)
                return INRELEASE
            if url.endswith("/main/binary-amd64/Packages.xz"):
                return PACKAGES_XZ
            if url == fallback.ARCHIVE_BASES[0] + "pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb":
                return PACKAGE
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback, "_verify_inrelease", return_value=(
                    RELEASE, "790BC7277767219C42C86F933B4FE6ACC0B21F32")):
            root = Path(temp)
            verified = fallback.download_verified_fallbacks(
                [SNAPSHOT_URL], PROFILE, root / "apt-fallback", root / "report.json",
                keyring=root / "fixture.gpg",
            )

        self.assertEqual(verified, [SNAPSHOT_URL])
        self.assertEqual(attempts, 3)

    def test_inrelease_retry_stops_after_three_transient_responses(self):
        attempts = 0

        def read_url(url, _limit):
            nonlocal attempts
            if url.endswith("/dists/focal/InRelease"):
                attempts += 1
                raise fallback.HTTPError(url, 503, "Snapshot unavailable", None, None)
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback.time, "sleep"):
            root = Path(temp)
            with self.assertRaises(fallback.HTTPError):
                fallback.download_verified_fallbacks(
                    [SNAPSHOT_URL], PROFILE, root / "apt-fallback", root / "report.json",
                    keyring=root / "fixture.gpg",
                )

        self.assertEqual(attempts, 3)

    def test_inrelease_retry_does_not_repeat_permanent_http_errors(self):
        attempts = 0

        def read_url(url, _limit):
            nonlocal attempts
            if url.endswith("/dists/focal/InRelease"):
                attempts += 1
                raise fallback.HTTPError(url, 404, "not found", None, None)
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url):
            root = Path(temp)
            with self.assertRaises(fallback.HTTPError):
                fallback.download_verified_fallbacks(
                    [SNAPSHOT_URL], PROFILE, root / "apt-fallback", root / "report.json",
                    keyring=root / "fixture.gpg",
                )

        self.assertEqual(attempts, 1)

    def test_recovery_fails_closed_on_package_digest_mismatch(self):
        wrong = PACKAGE + b" altered"

        def read_url(url, _limit):
            if url.endswith("/dists/focal/InRelease"):
                return INRELEASE
            if url.endswith("/main/binary-amd64/Packages.xz"):
                return PACKAGES_XZ
            if url.startswith(fallback.ARCHIVE_BASES[0]):
                return wrong
            if url.startswith(fallback.ARCHIVE_BASES[1]):
                return wrong
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback, "_verify_inrelease", return_value=(RELEASE, "790BC7277767219C42C86F933B4FE6ACC0B21F32")):
            root = Path(temp)
            with self.assertRaisesRegex(RuntimeError, "does not match signed Snapshot"):
                fallback.download_verified_fallbacks(
                    [SNAPSHOT_URL], PROFILE, root / "apt-fallback", root / "report.json",
                    keyring=root / "fixture.gpg",
                )
            self.assertFalse((root / "apt-fallback/libxfixes3_1%3a5.0.3-2_amd64.deb").exists())

    def test_recovery_fails_closed_on_unpinned_timestamp_and_distribution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wrong_timestamp = {**PROFILE, "archiveSnapshot": "20261024T000000Z"}
            with self.assertRaisesRegex(RuntimeError, "immutable snapshot timestamp"):
                fallback._find_signed_package(SNAPSHOT_URL, wrong_timestamp, root / "fixture.gpg")
            wrong_distribution = {**PROFILE, "distribution": "Debian"}
            with self.assertRaisesRegex(RuntimeError, "restricted to Ubuntu"):
                fallback.download_verified_fallbacks(
                    [SNAPSHOT_URL], wrong_distribution, root / "cache", root / "report.json"
                )

    def test_inrelease_requires_a_pinned_ubuntu_archive_signer(self):
        signed = (
            b"-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
            b"Origin: Ubuntu\n-----BEGIN PGP SIGNATURE-----\nfixture\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            keyring = Path(temp) / "ubuntu-archive-keyring.gpg"
            keyring.write_bytes(b"fixture keyring")
            unknown = "[GNUPG:] VALIDSIG " + "A" * 40 + " 20261210 0 4 0 1 8 00 " + "B" * 40
            with mock.patch.object(fallback.shutil, "which", return_value="/usr/bin/gpgv"), \
                    mock.patch.object(fallback.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=unknown, stderr="")):
                with self.assertRaisesRegex(RuntimeError, "not signed by a pinned"):
                    fallback._verify_inrelease(signed, keyring)

            trusted = "[GNUPG:] VALIDSIG " + "A" * 40 + " 20261210 0 4 0 1 8 00 " \
                + "790BC7277767219C42C86F933B4FE6ACC0B21F32"
            with mock.patch.object(fallback.shutil, "which", return_value="/usr/bin/gpgv"), \
                    mock.patch.object(fallback.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=trusted, stderr="")):
                release, signer = fallback._verify_inrelease(signed, keyring)
            self.assertEqual(release, "Origin: Ubuntu\n")
            self.assertEqual(signer, "790BC7277767219C42C86F933B4FE6ACC0B21F32")

    def test_verified_report_can_rehydrate_a_separate_build_stage_cache(self):
        def read_url(url, _limit):
            if url == fallback.ARCHIVE_BASES[0] + "pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb":
                return PACKAGE
            raise AssertionError(f"unexpected fetch: {url}")

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback, "_read_url", side_effect=read_url), \
                mock.patch.object(fallback, "_find_signed_package", return_value={
                    "filename": "pool/main/libx/libxfixes/libxfixes3_5.0.3-2_amd64.deb",
                    "bytes": len(PACKAGE),
                    "sha256": hashlib.sha256(PACKAGE).hexdigest(),
                    "package": "libxfixes3",
                    "version": "1:5.0.3-2",
                    "architecture": "amd64",
                    "suite": "focal",
                    "component": "main",
                    "snapshotInRelease": "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/InRelease",
                    "snapshotInReleaseSha256": "1" * 64,
                    "packagesIndex": "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages.xz",
                    "packagesIndexSha256": "2" * 64,
                    "snapshotPackagesIndexUrl": "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages.xz",
                    "packagesIndexSource": "snapshot",
                    "ubuntuArchiveSigner": "790BC7277767219C42C86F933B4FE6ACC0B21F32",
                }) as find_package:
            root = Path(temp)
            report = root / "apt-fallback.json"
            fallback.download_verified_fallbacks([SNAPSHOT_URL], PROFILE, root / "build", report)
            fallback.download_verified_fallbacks([SNAPSHOT_URL], PROFILE, root / "install", report)
            self.assertTrue((root / "build/libxfixes3_1%3a5.0.3-2_amd64.deb").is_file())
            self.assertTrue((root / "install/libxfixes3_1%3a5.0.3-2_amd64.deb").is_file())
            self.assertEqual(find_package.call_count, 1)

    def test_docker_build_retries_only_after_verified_recovery(self):
        class FakeProcess:
            def __init__(self, lines, code):
                self.stdout = iter(lines)
                self.code = code

            def wait(self):
                return self.code

            def poll(self):
                return self.code

            def kill(self):
                self.code = -9

        processes = [
            FakeProcess([f"E: Failed to fetch {SNAPSHOT_URL} 503 Service Unavailable\n"], 1),
            FakeProcess([], 0),
        ]
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback.subprocess, "Popen", side_effect=processes) as popen, \
                mock.patch.object(fallback, "download_verified_fallbacks", return_value=[SNAPSHOT_URL]) as download:
            fallback.run_docker_build(["docker", "build"], PROFILE, Path(temp) / "cache", Path(temp) / "report.json")
        self.assertEqual(popen.call_count, 2)
        download.assert_called_once()

    def test_docker_build_recovers_signed_index_failures_before_retry(self):
        class FakeProcess:
            def __init__(self, lines, code):
                self.stdout = iter(lines)
                self.code = code

            def wait(self):
                return self.code

            def poll(self):
                return self.code

            def kill(self):
                self.code = -9

        index_url = "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages"
        processes = [
            FakeProcess([f"E: Failed to fetch {index_url} 503 Service Unavailable\n"], 1),
            FakeProcess([], 0),
        ]
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback.subprocess, "Popen", side_effect=processes) as popen, \
                mock.patch.object(fallback, "recover_verified_snapshot_indexes", return_value=[index_url]) as recover:
            fallback.run_docker_build(
                ["docker", "build"], PROFILE, Path(temp) / "cache", Path(temp) / "report.json"
            )
        self.assertEqual(popen.call_count, 2)
        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[0], [index_url])

    def test_docker_build_does_not_retry_for_non_snapshot_failures(self):
        class FakeProcess:
            stdout = iter(["Dockerfile parse error\n"])

            def wait(self):
                return 1

            def poll(self):
                return 1

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(fallback.subprocess, "Popen", return_value=FakeProcess()) as popen, \
                mock.patch.object(fallback, "download_verified_fallbacks") as download:
            with self.assertRaisesRegex(RuntimeError, "without a recoverable"):
                fallback.run_docker_build(["docker", "build"], PROFILE, Path(temp) / "cache", Path(temp) / "report.json")
        popen.assert_called_once()
        download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
