import os
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPTS = Path(__file__).parent


class AptRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "apt-calls"
        self.lists = self.root / "apt-lists"
        self.lists.mkdir()
        self.fallback = self.root / "fallback"
        (self.lists / "stale-index").write_text("old")
        self.write_executable("sleep", "#!/bin/sh\nexit 0\n")
        self.write_executable("apt-helper", "#!/bin/sh\n[ \"$1\" = cat-file ] && [ \"$2\" = -C ] && [ \"$3\" = lz4 ] || exit 1\ncat \"$4\"\n")

    def write_executable(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)
        return path

    def apt_env(self, behavior, target_filename=None):
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.bin}:{env['PATH']}",
            "APT_CALLS_FILE": str(self.calls),
            "APT_BEHAVIOR": behavior,
            "GETPATCHED_APT_CAFILE": "/tmp/pinned-runner-ca.crt",
            "GETPATCHED_APT_LISTS_DIR": str(self.lists),
            "GETPATCHED_APT_INDEX_FALLBACK_DIR": str(self.fallback),
            "APT_INDEX_URL": "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages",
            "APT_INDEX_TARGET_FILENAME": target_filename or "snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal_main_binary-amd64_Packages.lz4",
        })
        return env

    def install_fake_apt(self, behavior):
        script = """#!/bin/sh
count=0
if [ -f "$APT_CALLS_FILE" ]; then count=$(wc -l < "$APT_CALLS_FILE"); fi
count=$((count + 1))
printf '%s\\n' "$*" >> "$APT_CALLS_FILE"
for argument in "$@"; do
  if [ "$argument" = "indextargets" ]; then
    printf '%s|%s/%s\\n' "$APT_INDEX_URL" "$GETPATCHED_APT_LISTS_DIR" "$APT_INDEX_TARGET_FILENAME"
    exit 0
  fi
done
case "$APT_BEHAVIOR" in
  transient-failure)
    if [ "$count" -lt 3 ]; then echo 'E: temporary transport error' >&2; exit 100; fi
    ;;
  always-failure)
    echo 'E: temporary transport error' >&2
    exit 100
    ;;
  partial-index)
    if [ "$count" -lt 3 ]; then echo 'W: Failed to fetch pinned index' >&2; exit 0; fi
    ;;
  always-partial-index)
    echo 'W: Failed to fetch pinned index' >&2
    exit 0
    ;;
  verified-index-fallback)
    # Real APT names only the archive root on Err lines, and drops every list after a failure.
    root="$GETPATCHED_APT_LISTS_DIR/snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal"
    if [ ! -f "${root}_InRelease" ] || [ ! -f "$GETPATCHED_APT_LISTS_DIR/$APT_INDEX_TARGET_FILENAME" ]; then
      rm -f "$GETPATCHED_APT_LISTS_DIR"/*
      echo 'Err:2 https://snapshot.ubuntu.com/ubuntu/20261025T000000Z focal/main amd64 Packages' >&2
      echo '  503  Service Unavailable [IP: 185.125.190.50 443]' >&2
      echo 'E: Failed to fetch https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages  503  Service Unavailable [IP: 185.125.190.50 443]' >&2
      echo 'E: Some index files failed to download. They have been ignored, or old ones used instead.' >&2
      exit 100
    fi
    ;;
esac
exit 0
"""
        self.write_executable("apt-get", script)

    def run_helper(self, behavior, command, target_filename=None):
        self.install_fake_apt(behavior)
        shell_command = f'. "{SCRIPTS / "apt-retry.sh"}"; {command}'
        return subprocess.run(["/bin/sh", "-c", shell_command],
                              capture_output=True, text=True,
                              env=self.apt_env(behavior, target_filename))

    def call_count(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_package_fetch_retries_transient_failures_with_strict_options(self):
        result = self.run_helper("transient-failure", "getpatched_apt_retry install fixture")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.call_count(), 3)
        calls = self.calls.read_text()
        self.assertIn("Acquire::Retries=3", calls)
        self.assertIn("APT::Update::Error-Mode=any", calls)
        self.assertIn("Acquire::AllowInsecureRepositories=false", calls)
        self.assertIn("Acquire::AllowDowngradeToInsecureRepositories=false", calls)
        self.assertIn("Acquire::https::CAInfo=/tmp/pinned-runner-ca.crt", calls)

    def test_package_fetch_stops_after_bounded_attempts(self):
        result = self.run_helper("always-failure", "getpatched_apt_retry install fixture")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.call_count(), 3)

    def test_index_update_retries_even_when_apt_returns_success_with_partial_indexes(self):
        result = self.run_helper("partial-index", "getpatched_apt_update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.call_count(), 3)
        self.assertFalse((self.lists / "stale-index").exists())
        self.assertIn("W: Failed to fetch pinned index", result.stdout)

    def test_index_update_fails_after_bounded_partial_index_attempts(self):
        result = self.run_helper("always-partial-index", "getpatched_apt_update")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.call_count(), 3)

    INDEX_URL = "https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages"
    INRELEASE_NAME = "snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal_InRelease"
    CONTENTS = b"Package: verified\nVersion: 1\n\n"

    def stage_verified_index(self, tamper=False, name="Packages", url=INDEX_URL):
        cache = self.fallback / "index-cache"
        cache.mkdir(parents=True, exist_ok=True)
        rows = []
        for source, filename, data in ((url, name, self.CONTENTS),
                                       ("https://snapshot.ubuntu.com/dists/focal/InRelease", self.INRELEASE_NAME, b"signed")):
            (cache / Path(filename).name).write_bytes(data + (b"x" if tamper and filename == name else b""))
            rows.append(f"{source}\t{filename}\t{hashlib.sha256(data).hexdigest()}\n")
        (self.fallback / "verified-index-mapping.tsv").write_text("".join(rows))

    def test_index_update_seeds_verified_lists_and_lets_apt_finish(self):
        self.stage_verified_index()
        result = self.run_helper("verified-index-fallback", "getpatched_apt_update")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.call_count(), 2)
        self.assertEqual((self.lists / "snapshot.ubuntu.com_ubuntu_20261025T000000Z_dists_focal_main_binary-amd64_Packages.lz4")
                         .read_bytes(), self.CONTENTS)
        self.assertEqual((self.lists / self.INRELEASE_NAME).read_bytes(), b"signed")
        self.assertFalse((self.lists / "stale-index").exists())
        self.assertIn("Seeded 2 APT list file(s) verified", result.stdout)

    def test_index_failure_without_a_verified_copy_stays_an_error(self):
        result = self.run_helper("verified-index-fallback", "getpatched_apt_update")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.call_count(), 3)

    def test_unusable_verified_cache_stops_before_the_update(self):
        for case in (dict(tamper=True), dict(name="../Packages"), dict(url="https://snapshot.ubuntu.com/other/index")):
            with self.subTest(case=case):
                self.calls.unlink(missing_ok=True)
                self.stage_verified_index(**case)
                result = self.run_helper("verified-index-fallback", "getpatched_apt_update")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not be used", result.stderr)
                self.assertNotIn(" update", self.calls.read_text())

    def test_verified_index_seeding_fails_when_transform_or_copy_fails(self):
        self.stage_verified_index()
        for filename, command in (("snapshot.ubuntu.com_Packages.lz4", "apt-helper"), ("snapshot.ubuntu.com_Packages.gz", "gzip"),
                                  ("snapshot.ubuntu.com_Packages.xz", "xz"), ("snapshot.ubuntu.com_Packages", "cp")):
            with self.subTest(command=command):
                self.write_executable(command, "#!/bin/sh\nexit 1\n")
                result = self.run_helper("verified-index-fallback", "getpatched_apt_update", target_filename=filename)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("Seeded", result.stdout)

    @unittest.skipUnless(shutil.which("apt-get"), "apt-get is unavailable")
    def test_real_apt_indextargets_format_reports_uri_and_cache_filename(self):
        source_list = self.root / "sources.list"
        source_list.write_text(
            "deb [arch=amd64] https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/ focal main\n"
        )
        lists = self.root / "real-apt-lists"
        result = subprocess.run([
            "apt-get", "-o", f"Dir::Etc::sourcelist={source_list}",
            "-o", "Dir::Etc::sourceparts=-", "-o", f"Dir::State::lists={lists}",
            "-o", "APT::Architecture=amd64", "indextargets", "--no-release-info",
            "--format=$(URI)|$(FILENAME)", "Created-By: Packages",
        ], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        targets = [line.split("|", 1) for line in result.stdout.splitlines() if "|" in line]
        target = next((filename for uri, filename in targets
                       if uri.startswith("https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/")), None)
        self.assertIsNotNone(target, result.stdout)
        self.assertTrue(target.startswith(str(lists) + "/"), target)

    def test_real_apt_helper_lz4_round_trip_when_available(self):
        helper = shutil.which("apt-helper") or "/usr/lib/apt/apt-helper"
        if not Path(helper).is_file():
            self.skipTest("apt-helper is unavailable")
        contents = b"Package: verified\nVersion: 1\n\n"
        source = self.root / "Packages"
        source.write_bytes(contents)
        compressed = subprocess.run(
            [helper, "cat-file", "-C", "lz4", str(source)],
            capture_output=True, check=False,
        )
        self.assertEqual(compressed.returncode, 0, compressed.stderr.decode(errors="replace"))
        cached = self.root / "Packages.lz4"
        cached.write_bytes(compressed.stdout)
        decoded = subprocess.run([helper, "cat-file", str(cached)], capture_output=True, check=False)
        self.assertEqual(decoded.returncode, 0, decoded.stderr.decode(errors="replace"))
        self.assertEqual(decoded.stdout, contents)

    def test_images_copy_recovered_packages_after_apt_can_no_longer_delete_them(self):
        for name in ("build.Containerfile", "install.Containerfile"):
            with self.subTest(name=name):
                text = (SCRIPTS / name).read_text()
                # docker-clean deletes cached archives after every update and install.
                order = [text.index(step) for step in (
                    "/etc/apt/apt.conf.d/docker-clean", "getpatched_apt_update;", 'cp "$archive" /var/cache/apt/archives/',
                    "getpatched_apt_retry ")]
                self.assertEqual(order, sorted(order))

    def test_clean_install_uses_retry_helper_for_network_apt_operations(self):
        containerfile = (SCRIPTS / "install.Containerfile").read_text()
        build_containerfile = (SCRIPTS / "build.Containerfile").read_text()
        build_ci = (SCRIPTS / "build_ci.py").read_text()
        self.assertIn("COPY apt-retry.sh /usr/local/bin/getpatched-apt-retry.sh", containerfile)
        self.assertIn('. /usr/local/bin/getpatched-apt-retry.sh', containerfile)
        self.assertIn("getpatched_apt_update;", containerfile)
        self.assertIn("GETPATCHED_APT_INDEX_FALLBACK_DIR", containerfile)
        self.assertEqual(containerfile.count("getpatched_apt_retry "), 2)
        self.assertIn('shutil.copyfile(script_dir / "apt-retry.sh", selected / "apt-retry.sh")', build_ci)
        self.assertIn(". /descriptors/apt-retry.sh", build_containerfile)
        self.assertIn("getpatched_apt_update;", build_containerfile)
        self.assertIn("GETPATCHED_APT_INDEX_FALLBACK_DIR", build_containerfile)
        self.assertEqual(build_containerfile.count("getpatched_apt_retry "), 3)
        self.assertIn('shutil.copyfile(script_dir / "apt-retry.sh", descriptors / "apt-retry.sh")', build_ci)
        self.assertIn("shutil.copytree(build_index_cache", build_ci)
        self.assertIn("Acquire::AllowInsecureRepositories=false", containerfile)


if __name__ == "__main__":
    unittest.main()
