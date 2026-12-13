import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from suite_policy import build_user


class BuildUserTests(unittest.TestCase):
    def test_only_explicit_unprivileged_account(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            folder = root / "ci/debian-trixie-amd64"
            folder.mkdir(parents=True)
            marker = folder / "build-user.txt"

            def select():
                def checked(base, name):
                    if (base / name).is_symlink():
                        raise ValueError(name)
                    return base / name
                return build_user(root, folder.name, checked)

            self.assertEqual(select(), "root")
            marker.write_text("gpbuild\n")
            self.assertEqual(select(), "gpbuild")
            for invalid in ("", "root", "gpbuild\nroot", "user", "gpbuild; true"):
                marker.write_text(invalid)
                with self.subTest(value=invalid), self.assertRaises(ValueError):
                    select()
            marker.unlink()
            marker.symlink_to("missing")
            with self.assertRaises(ValueError):
                select()

    @unittest.skipUnless(os.environ.get("GETPATCHED_TEST_TRIXIE_IMAGE"), "requires a pinned Trixie image")
    def test_offline_build_identity_and_exit_code(self):
        script = Path(__file__).with_name("unprivileged.sh").resolve()
        result = subprocess.run([
            "docker", "run", "--rm", "--network", "none", "--security-opt", "no-new-privileges:true",
            "--cap-drop", "NET_RAW", "--mount", f"type=bind,src={script},dst=/unprivileged.sh,readonly",
            os.environ["GETPATCHED_TEST_TRIXIE_IMAGE"], "bash", "/unprivileged.sh", "bash", "-ec",
            'test "$(id -u)" -ne 0 && test "$(id -un)" = gpbuild || exit 1; '
            'test "$HOME" = /home/gpbuild; test "$USER" = "$LOGNAME"; test "$USER" = gpbuild; '
            'touch "$HOME/file" /build/file /reports/file; test ! -w /etc; exit 42',
        ])
        self.assertEqual(result.returncode, 42)
