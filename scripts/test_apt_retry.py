import os
from pathlib import Path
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
        (self.lists / "stale-index").write_text("old")
        self.write_executable("sleep", "#!/bin/sh\nexit 0\n")

    def write_executable(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)
        return path

    def apt_env(self, behavior):
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.bin}:{env['PATH']}",
            "APT_CALLS_FILE": str(self.calls),
            "APT_BEHAVIOR": behavior,
            "GETPATCHED_APT_CAFILE": "/tmp/pinned-runner-ca.crt",
            "GETPATCHED_APT_LISTS_DIR": str(self.lists),
        })
        return env

    def install_fake_apt(self, behavior):
        script = """#!/bin/sh
count=0
if [ -f "$APT_CALLS_FILE" ]; then count=$(wc -l < "$APT_CALLS_FILE"); fi
count=$((count + 1))
printf '%s\\n' "$*" >> "$APT_CALLS_FILE"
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
esac
exit 0
"""
        self.write_executable("apt-get", script)

    def run_helper(self, behavior, command):
        self.install_fake_apt(behavior)
        shell_command = f'. "{SCRIPTS / "apt-retry.sh"}"; {command}'
        return subprocess.run(["/bin/sh", "-c", shell_command],
                              capture_output=True, text=True, env=self.apt_env(behavior))

    def call_count(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_package_fetch_retries_transient_failures_with_strict_options(self):
        result = self.run_helper("transient-failure", "getpatched_apt_retry install fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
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

    def test_clean_install_uses_retry_helper_for_network_apt_operations(self):
        containerfile = (SCRIPTS / "install.Containerfile").read_text()
        build_containerfile = (SCRIPTS / "build.Containerfile").read_text()
        build_ci = (SCRIPTS / "build_ci.py").read_text()
        self.assertIn("COPY apt-retry.sh /usr/local/bin/getpatched-apt-retry.sh", containerfile)
        self.assertIn('. /usr/local/bin/getpatched-apt-retry.sh', containerfile)
        self.assertIn("getpatched_apt_update;", containerfile)
        self.assertEqual(containerfile.count("getpatched_apt_retry "), 2)
        self.assertIn('shutil.copyfile(script_dir / "apt-retry.sh", selected / "apt-retry.sh")', build_ci)
        self.assertIn(". /descriptors/apt-retry.sh", build_containerfile)
        self.assertIn("getpatched_apt_update;", build_containerfile)
        self.assertEqual(build_containerfile.count("getpatched_apt_retry "), 3)
        self.assertIn('shutil.copyfile(script_dir / "apt-retry.sh", descriptors / "apt-retry.sh")', build_ci)
        self.assertIn("Acquire::AllowInsecureRepositories=false", containerfile)


if __name__ == "__main__":
    unittest.main()
