"""Verify package-local TAP records against independent GitHub review, outside the build container."""
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.request import urlopen

import inherited_tap


def read(endpoint):
    # Public repositories only. No credentials enter the package build.
    url = "https://api.github.com/repos/" + endpoint
    with urlopen(url, timeout=20) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected GitHub redirect")
        return json.load(response)


def verify(record, repo, name, data):
    inherited_tap.validate(record)
    number = record["review"].rsplit("/", 1)[1]
    endpoint = f"{repo}/pulls/{number}"
    pr = read(endpoint)
    head = pr["head"]["sha"]
    if (pr["base"]["repo"]["full_name"] != repo or pr["head"]["repo"]["full_name"] != repo
            or pr["base"]["ref"] != "main" or pr["user"]["login"] != record["preparedBy"]):
        raise ValueError("Expected the preparer's same-repository PR against main")
    if not pr["merged"]:
        if pr["state"] != "open" or os.getenv("GITHUB_EVENT_NAME") != "pull_request":
            raise ValueError("Unmerged TAP review outside its own pull request")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        if str(event["number"]) != number or event["pull_request"]["head"]["sha"] != head:
            raise ValueError("TAP review is for another PR or revision")

    files = read(endpoint + "/files?per_page=100")
    blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    if not any(f["filename"] == name and f["status"] in ("added", "modified") and f["sha"] == blob
               for f in files):
        raise ValueError("Exact TAP file missing from the reviewed changes")
    # Bind the blob to the immutable reviewed commit as well as the changed path.
    content = read(f"{repo}/contents/{name}?ref={head}")
    if content.get("type") != "file" or content.get("sha") != blob:
        raise ValueError("Reviewed head does not contain this TAP policy")
    reviews = read(endpoint + "/reviews?per_page=100")
    decisions = [r for r in reviews if r["user"]["login"] == record["reviewedBy"]
                 and r["state"] != "COMMENTED"]
    if len(reviews) >= 100 or not decisions:
        raise ValueError("Incomplete independent TAP review history")
    last = decisions[-1]
    if (last["state"] != "APPROVED" or last["commit_id"] != head or last["user"]["type"] != "User"
            or last["author_association"] not in ("OWNER", "MEMBER")
            or last["submitted_at"][:10] < record["reviewed"]
            or (pr["merged"] and last["submitted_at"] > pr["merged_at"])):
        raise ValueError("Missing current independent organization approval for the exact TAP head")
    current = read(endpoint)
    if current["head"]["sha"] != head or current["merged"] != pr["merged"] or current.get("state") != pr.get("state"):
        raise ValueError("Review changed during verification")


def records(recipe, inputs):
    target = inputs["targetId"]
    if not re.fullmatch("[a-z0-9][a-z0-9-]*", target):
        raise ValueError("Invalid TAP target")
    name = f"ci/{target}/inherited-tap.json"
    path = recipe / name
    if any(p.is_symlink() for p in (recipe / "ci", path.parent, path)):
        raise ValueError("Linked TAP policy path")
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Expected a bounded TAP policy file")
    data = path.read_bytes()
    matches = inherited_tap.matching(inputs, json.loads(data.decode("utf-8")))
    if matches:
        repo = "getpatched/packaging-" + inputs["source"]
        if (len(matches) != 1 or not re.fullmatch("getpatched/packaging-[a-z0-9][a-z0-9.-]*", repo)
                or os.getenv("GITHUB_REPOSITORY") != repo):
            raise ValueError("Ambiguous TAP record or unexpected repository")
        verify(matches[0], repo, name, data)
    return matches
