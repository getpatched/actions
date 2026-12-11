import unittest
from unittest.mock import patch

from build_ci import build_profile
from recipe_ci import baseline_snapshots


SNAPSHOTS = {"debian": "20261030T000000Z", "debian-security": "20261029T000000Z"}


class VendorSnapshotTests(unittest.TestCase):
    def test_only_debian_baseline_targets_can_select_a_snapshot(self):
        debian = {"distribution": "Debian"}
        target = {"status": "ci-baseline", "archiveSnapshots": SNAPSHOTS}
        self.assertIsNone(baseline_snapshots(debian, {}))
        self.assertEqual(baseline_snapshots(debian, target), SNAPSHOTS)
        with self.assertRaises(ValueError):
            baseline_snapshots({"distribution": "Ubuntu"}, target)
        with self.assertRaises(ValueError):
            baseline_snapshots(debian, {**target, "status": "patched"})
        for invalid in (None, "20261311T175413Z", "20261211T175413Z/extra", "20991231T235959Z"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                baseline_snapshots(debian, {**target, "archiveSnapshots": {**SNAPSHOTS, "debian": invalid}})
        with self.assertRaisesRegex(ValueError, "both Debian"):
            baseline_snapshots(debian, {**target, "archiveSnapshots": {"debian": SNAPSHOTS["debian"]}})

    @patch("build_ci.urlopen")
    def test_rewrites_both_pockets_without_mutating_the_trusted_profile(self, open_url):
        previous = "20260901T000000Z"
        profile = {"archiveSnapshot": previous, "baseImage": "pinned-debian-image", "aptSources": [
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian/{previous}/", "suites": ["trixie"]},
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian-security/{previous}/",
             "suites": ["trixie-security"]},
        ]}
        self.assertIs(build_profile(profile, None), profile)
        response = open_url.return_value.__enter__.return_value
        urls = [source["uri"].replace(previous, snapshot)
                for source, snapshot in zip(profile["aptSources"], SNAPSHOTS.values())]
        response.geturl.side_effect = urls
        updated = build_profile(profile, SNAPSHOTS)
        self.assertEqual(updated["baseImage"], profile["baseImage"])
        for original, new, url in zip(profile["aptSources"], updated["aptSources"], urls):
            self.assertIn(previous, original["uri"])
            self.assertEqual(new, {**original, "uri": url})
        with self.assertRaisesRegex(ValueError, "Platform snapshot path"):
            build_profile({**profile, "aptSources": [{"uri": "https://snapshot.debian.org/"}]}, SNAPSHOTS)
        response.geturl.side_effect = [profile["aptSources"][0]["uri"]]
        with self.assertRaisesRegex(ValueError, "exact archive import"):
            build_profile(profile, SNAPSHOTS)
