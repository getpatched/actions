import unittest
from unittest.mock import patch

from build_ci import build_profile
from recipe_ci import baseline_snapshots


SNAPSHOTS = {"debian": "20261030T000000Z", "debian-security": "20261029T000000Z"}


class VendorSnapshotTests(unittest.TestCase):
    def test_only_debian_baseline_targets_can_select_a_snapshot(self):
        self.assertEqual(baseline_snapshots("Debian", True, SNAPSHOTS), SNAPSHOTS)
        with self.assertRaises(ValueError):
            baseline_snapshots("Ubuntu", True, SNAPSHOTS)
        with self.assertRaises(ValueError):
            baseline_snapshots("Debian", False, SNAPSHOTS)
        for invalid in (None, "20261311T175413Z", "20261211T175413Z/extra", "20991231T235959Z"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                baseline_snapshots("Debian", True, {**SNAPSHOTS, "debian": invalid})
        with self.assertRaisesRegex(ValueError, "both Debian"):
            baseline_snapshots("Debian", True, {"debian": SNAPSHOTS["debian"]})

    @patch("build_ci.subprocess.run")
    def test_rewrites_both_pockets_without_mutating_the_trusted_profile(self, run):
        previous = "20260901T000000Z"
        profile = {"archiveSnapshot": previous, "baseImage": "pinned-debian-image", "aptSources": [
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian/{previous}/", "suites": ["trixie"]},
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian-security/{previous}/",
             "suites": ["trixie-security"]},
        ]}
        self.assertIs(build_profile(profile, None, "/ca.pem"), profile)
        run.assert_not_called()
        run.return_value.stdout = "200"
        urls = [source["uri"].replace(previous, snapshot)
                for source, snapshot in zip(profile["aptSources"], SNAPSHOTS.values())]
        updated = build_profile(profile, SNAPSHOTS, "/ca.pem")
        self.assertEqual(updated["baseImage"], profile["baseImage"])
        for original, new, url in zip(profile["aptSources"], updated["aptSources"], urls):
            self.assertIn(previous, original["uri"])
            self.assertEqual(new, {**original, "uri": url})
        for call, url in zip(run.call_args_list, urls):
            command = call.args[0]
            self.assertEqual(command[:2], ("curl", "--disable"))
            self.assertEqual(command[-1], url)
            self.assertEqual(command[command.index("--cacert") + 1], "/ca.pem")
            self.assertNotIn("--location", command)
        with self.assertRaisesRegex(ValueError, "Platform snapshot path"):
            build_profile({**profile, "aptSources": [{"uri": "https://snapshot.debian.org/"}]}, SNAPSHOTS, "/ca.pem")
        run.return_value.stdout = "302"
        with self.assertRaisesRegex(ValueError, "exact archive import"):
            build_profile(profile, SNAPSHOTS, "/ca.pem")
