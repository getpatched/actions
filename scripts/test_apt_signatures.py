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
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            key_home = root / "keys"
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
                    return subprocess.run(["bash", str(SCRIPT), str(root)], capture_output=True,
                                          env=environment).returncode

                sign_detached()
                self.assertEqual(verify(), 0)
                valid_signature = (root / "Release.gpg").read_bytes()
                (root / "Release.gpg").write_bytes(b"invalid")
                self.assertNotEqual(verify(), 0)
                (root / "Release.gpg").write_bytes(valid_signature)
                release.write_text("Origin: Another CI release\n")
                sign_detached()
                self.assertNotEqual(verify(), 0)
            finally:
                subprocess.run(["gpgconf", "--kill", "all"], env=environment, check=False,
                               capture_output=True)
