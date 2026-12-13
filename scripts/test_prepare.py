from pathlib import Path
import subprocess
import unittest

from test_assets import validate_url
from suite_policy import Evidence


class Preparation(unittest.TestCase):
    def test_only_debian_source_pool(self):
        url = 'https://deb.debian.org/debian/pool/main/g/gnutls28/gnutls28_3.8.9.orig.tar.xz'
        self.assertEqual(validate_url(url), url)
        for bad in (url + '?x', url + '/..', url.replace('main/', 'main/../'), url.replace('main/', 'other/'),
                    url.replace('/pool/', '/dists/'), url.replace('orig.tar.xz', 'deb')):
            with self.assertRaises(ValueError):
                validate_url(bad)

    def test_offline_order(self):
        for script, end in [('build.sh', 'dpkg-buildpackage'), ('compare-source.sh', 'coverage.sh')]:
            text = Path(__file__).with_name(script).read_text()
            start = text.index('prepare-tests.sh')
            self.assertLess(text.index('dpkg-source --before-build'), start)
            if script == 'build.sh':
                self.assertLess(text.index('dpkg-source -b'), start)
            self.assertLess(start, text.index(end))
            self.assertIn('test "$(id -u)" -ne 0', text[start:text.index(end)])
            self.assertIn('bash -euo pipefail "$prepare"', text[start:text.index(end)])
            self.assertNotIn("export PATH=", text)
            self.assertIn("GP-PREPARE: ", text)
            subprocess.run(['bash','-n',Path(__file__).with_name(script)], check=True)

    def test_helpers_cannot_supply_native_success_or_hide_failures(self):
        policy = dict(source="sample", targetId="debian-trixie-amd64", version="1")
        ev = Evidence(policy, {"format": "ctest", "minimum": 5})
        ok = "100% tests passed, 0 tests failed out of 5"
        ev.observe("GP-PREPARE: " + ok)
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            ev.verify(None)
        ev.observe(ok)
        self.assertEqual(ev.verify(None)["observed"], 5)
        for text in ("SKIP: unexpected", "FAIL: broken", "# TOTAL: 5"):
            ev = Evidence(policy, {"format": "ctest", "minimum": 5})
            ev.observe("GP-PREPARE: " + text)
            ev.observe(ok)
            with self.assertRaises(ValueError):
                ev.verify(None)

    def test_preexisting_reports_and_unterminated_output(self):
        import tempfile
        for name, output in (("build.sh", "upstream-junit.xml"), ("compare-source.sh", "cases.tsv")):
            script = Path(__file__).with_name(name).read_text()
            guard, = [l for l in script.splitlines() if "! -e /reports/" in l]
            preparation = script.split('2>&1 | ', 1)[1].split('\nfi', 1)[0]
            text = subprocess.check_output(["bash", "-ec", "printf compiled | " + preparation +
                                            "\necho 'FAIL: first package assertion'"], text=True)
            self.assertIn("\nFAIL: first package assertion", text)
            with tempfile.TemporaryDirectory() as work:
                check = guard.replace("/reports/", "./") + "\ntrue"
                subprocess.run(["bash", "-ec", check], cwd=work, check=True)
                report = Path(work) / output
                report.write_text("helper success")
                self.assertNotEqual(subprocess.run(["bash", "-ec", check], cwd=work).returncode, 0)
                report.unlink()
                report.symlink_to("missing")
                self.assertNotEqual(subprocess.run(["bash", "-ec", check], cwd=work).returncode, 0)
