import unittest

from build_ci import build_profile
from recipe_ci import baseline_snapshot


class VendorSnapshotTests(unittest.TestCase):
    def test_only_debian_baseline_targets_can_select_a_snapshot(self):
        debian = {"distribution": "Debian"}
        target = {"status": "ci-baseline", "archiveSnapshot": "20261211T175413Z"}
        self.assertIsNone(baseline_snapshot(debian, {}))
        self.assertEqual(baseline_snapshot(debian, target), target["archiveSnapshot"])
        with self.assertRaises(ValueError):
            baseline_snapshot({"distribution": "Ubuntu"}, target)
        with self.assertRaises(ValueError):
            baseline_snapshot(debian, {**target, "status": "patched"})
        for invalid in (None, "20261311T175413Z", "20261211T175413Z/extra"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                baseline_snapshot(debian, {**target, "archiveSnapshot": invalid})

    def test_rewrites_both_pockets_without_mutating_the_trusted_profile(self):
        previous = "20261030T000000Z"
        snapshot = "20261211T175413Z"
        profile = {"archiveSnapshot": previous, "baseImage": "pinned-debian-image", "aptSources": [
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian/{previous}/", "suites": ["trixie"]},
            {"uri": f"https://snapshot-fastly.debian.org/archive/debian-security/{previous}/",
             "suites": ["trixie-security"]},
        ]}
        self.assertIs(build_profile(profile, None), profile)
        updated = build_profile(profile, snapshot)
        self.assertEqual(updated["archiveSnapshot"], snapshot)
        self.assertEqual(updated["baseImage"], profile["baseImage"])
        for original, new in zip(profile["aptSources"], updated["aptSources"]):
            self.assertIn(previous, original["uri"])
            self.assertEqual(new, {**original, "uri": original["uri"].replace(previous, snapshot)})
        with self.assertRaisesRegex(ValueError, "Platform snapshot path"):
            build_profile({**profile, "aptSources": [{"uri": "https://snapshot.debian.org/"}]}, snapshot)
