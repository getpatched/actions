import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("verify-test-signatures.sh")


@unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgv"), "requires GnuPG")
class AptSignatureTests(unittest.TestCase):
    def test_requires_both_signatures_to_authenticate_identical_release_bytes(self):
        self.check_signed_release()

    @unittest.skipUnless(os.environ.get("GETPATCHED_TEST_TRIXIE_IMAGE"), "requires a pinned Trixie image")
    def test_native_trixie_verifier_checks_identical_release_bytes(self):
        self.check_signed_release(trixie_image=os.environ["GETPATCHED_TEST_TRIXIE_IMAGE"])

    def check_signed_release(self, *, trixie_image=None):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            root = root / "repository"
            root.mkdir()
            key_home = root.parent / "keys"
            key_home.mkdir(mode=0o700)
            environment = dict(os.environ, GNUPGHOME=str(key_home))
            gpg = ["gpg", "--batch", "--no-options"]
            try:
                subprocess.run([*gpg, "--pinentry-mode", "loopback", "--passphrase", "",
                                "--quick-generate-key", "Local CI repository test", "ed25519", "sign", "1d"],
                               check=True, capture_output=True, env=environment)
                keyring = root / "archive-keyring.gpg"
                keyring.write_bytes(subprocess.check_output([*gpg, "--export"], env=environment))
                release = root / "Release"
                release.write_text("Origin: GetPatched CI\n")
                subprocess.run([*gpg, "--clearsign", "--output", str(root / "InRelease"), str(release)],
                               check=True, capture_output=True, env=environment)

                def sign_detached():
                    subprocess.run([*gpg, "--yes", "--armor", "--detach-sign", "--output", str(root / "Release.gpg"),
                                    str(release)], check=True, capture_output=True, env=environment)

                def verify():
                    if trixie_image:
                        command = [
                            "docker", "run", "--rm", "--platform", "linux/amd64", "--network", "none",
                            "--mount", f"type=bind,source={root},target=/repository,readonly",
                            "--mount", f"type=bind,source={SCRIPT.resolve()},target=/verify,readonly",
                            trixie_image, "bash", "-ec",
                            "if command -v gpgv; then exit 1; fi; command -v sqv; bash /verify /repository",
                        ]
                    else:
                        command = ["bash", str(SCRIPT), str(root)]
                    return subprocess.run(command, capture_output=True, env=environment)

                sign_detached()
                result = verify()
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                valid_signature = (root / "Release.gpg").read_bytes()
                (root / "Release.gpg").write_bytes(b"invalid")
                result = verify()
                if trixie_image:
                    self.assertEqual(result.returncode, 1, result.stderr.decode(errors="replace"))
                else:
                    self.assertNotEqual(result.returncode, 0)
                (root / "Release.gpg").write_bytes(valid_signature)
                release.write_text("Origin: Another CI release\n")
                sign_detached()
                result = verify()
                if trixie_image:
                    self.assertEqual(result.returncode, 1, result.stderr.decode(errors="replace"))
                else:
                    self.assertNotEqual(result.returncode, 0)
            finally:
                subprocess.run(["gpgconf", "--kill", "all"], env=environment, check=False,
                               capture_output=True)
