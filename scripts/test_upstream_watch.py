import unittest
from pathlib import Path

from upstream_watch import FEEDS, inspect


class Signals(unittest.TestCase):
    def test_libpng_watch_is_metadata_only_while_baseline_is_on_hold(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/upstream-watch.yml").read_text()
        self.assertIn("libpng-issue", FEEDS)
        self.assertIn("scripts/upstream_watch.py", workflow)
        self.assertNotIn("getpatched/packaging-libpng1.6", workflow)
        self.assertNotIn("package: libpng1.6", workflow)

    def test_scoped_metadata(self):
        def fetch(url):
            if "issues/" in url:
                return dict(state="closed", updated_at="2026-01-02T12:39:56Z", comments=9)
            if "curl/curl" in url:
                return [{"sha": "a" * 40}]
            if "merge_requests" in url:
                return dict(state="unexpected\nmessage", sha="a" * 40)
            if "package=gnutls-bin" in url:
                return [{"gnutls-bin": {"stable": {
                    "3.8.9-3+deb13u4": {"architectures": ["amd64"]},
                    "3.8.9-3+deb13u5": {"architectures": ["arm64"]}}}}]
            if "madison" in url:
                return [{"nghttp2-proxy": {"stable": {"1.64.0-1.1+deb13u2": {"architectures": ["arm64"]}}}}]
            raise OSError()
        results = {row["name"]: row["result"] for row in inspect(fetch)}
        self.assertEqual(len(results), len(FEEDS))
        self.assertEqual(results, {"poppler-fixture": "unavailable", "poppler-signatures": "unavailable",
                                   "libpng-issue": "unchanged", "curl-disabled": "review",
                                   "curl-http3-proxy": "unavailable", "curl-gnutls": "unchanged",
                                   "poppler-gpg": "unavailable", "poppler-utils": "unavailable"})
