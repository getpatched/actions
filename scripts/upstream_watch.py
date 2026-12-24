"""Read fixed metadata endpoints, never download or execute fixes from these feeds."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

DEBIAN = {
    "curl-gnutls": ("gnutls-bin", "3.8.9-3+deb13u4"),
    "curl-http3-proxy": ("nghttp2-proxy", "1.64.0-1.1+deb13u2"),
    "poppler-gpg": ("gpg", "2.4.7-21+deb13u1+b5"),
    "poppler-utils": ("poppler-utils", "25.03.0-5+deb13u4"),
}
FEEDS = {
    "poppler-fixture": (
        "https://gitlab.freedesktop.org/api/v4/projects/poppler%2Ftest/repository/commits"
        "?path=unittestcases%2Fsome-text-pgp_signed.pdf", "91ee031c882634c36f2f0f2f14eb6646dd542fb9"),
    "poppler-signatures": (
        "https://gitlab.freedesktop.org/api/v4/projects/poppler%2Fpoppler/merge_requests/1818",
        "opened/75a284c552d57cda46f3d2caa66eaa04c2f38a6e"),
    "libpng-issue": ("https://api.github.com/repos/pnggroup/libpng/issues/755",
                     "closed/2026-01-02T12:39:56Z/9"),
    "curl-disabled": (
        "https://api.github.com/repos/curl/curl/commits?path=tests%2Fdata%2FDISABLED&per_page=1",
        "cd47e92fdbfb09515fc6c0c1a0f8ad42a1b9e4f4"),
    **{key: (f"https://api.ftp-master.debian.org/madison?package={pkg}&s=trixie&f=json", version)
       for key, (pkg, version) in DEBIAN.items()},
}


def read(url):
    # Shared runners exhaust GitHub's anonymous limit. Pass the token through
    # stdin so it stays off the command line, and only to GitHub's API.
    token = os.environ.get("GH_TOKEN") if url.startswith("https://api.github.com/") else None
    return json.loads(subprocess.check_output([
        "curl", "-q", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--max-filesize", "1048576", "--max-time", "25", "--retry", "2",
        *(["--header", "@-"] if token else []), url],
        input=f"Authorization: Bearer {token}\n".encode() if token else b"", timeout=85))


def revision(name, doc):
    if name == "poppler-fixture":
        return doc[0]["id"]
    if name == "poppler-signatures":
        return f'{doc["state"]}/{doc["sha"]}'
    if name == "libpng-issue":
        return f'{doc["state"]}/{doc["updated_at"]}/{doc["comments"]}'
    if name == "curl-disabled":
        return doc[0]["sha"]
    if name in DEBIAN:
        versions = doc[0][DEBIAN[name][0]]["stable"]
        version, = (v for v in versions if "amd64" in versions[v]["architectures"])
        return version
    raise ValueError("Unrecognized metadata source")


def inspect(fetch=read):
    rows = []
    for name, (url, expected) in FEEDS.items():
        row = dict(name=name, url=url, expected=expected, result="unavailable")
        try:
            actual = revision(name, fetch(url))
            if not re.fullmatch(r"[a-zA-Z0-9+./:-]{1,100}", actual):
                raise ValueError("Malformed metadata")
            row.update(observed=actual, result="unchanged" if actual == expected else "review")
        except (IndexError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            pass
        rows.append(row)
    return rows


if __name__ == "__main__":
    results = inspect()
    Path("upstream.json").write_text(json.dumps(results, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print("### Public upstream signals\n\nChanges require review. No automatic pin updates.\n", file=summary)
        for row in results:
            print(f'- [{row["name"]}]({row["url"]}) — {row["result"]}', file=summary)
    sys.exit(any(row["result"] != "unchanged" for row in results))
