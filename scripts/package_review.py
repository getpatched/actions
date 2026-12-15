"""Verify package-local TAP records against independent GitHub review, outside the build container."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.request import Request, urlopen

import inherited_tap


_token = None


def take_token():
    """Remove the optional runner credential before launching any subprocess."""
    global _token
    _token = os.environ.pop("GP_REVIEW_TOKEN", None)


def read(endpoint):
    url = "https://api.github.com/repos/" + endpoint
    request = Request(url)
    if _token:
        request.add_unredirected_header("Authorization", "Bearer " + _token)
    with urlopen(request, timeout=20) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected GitHub redirect")
        return json.load(response)


# Only the trusted supervisor account can attest to an independent agent review.
# A recipe, fork, bot token or self-declared reviewer label cannot add issuers.
OPERATOR_ID = 2232539


def receipt(record, repo, number, head):
    return "tap-agent-v1 " + inherited_tap.fingerprint(
        dict(repo=repo, pull=str(number), head=head, record=record))


def agent_subject(repo, number, parent):
    """Allow a stacked PR to test its own tree with a separate, nontransferable verdict."""
    if parent["merged"] or os.getenv("GITHUB_EVENT_NAME") != "pull_request":
        return number
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    actual = str(event["number"])
    if actual != number:
        base = event["pull_request"]["base"]
        if (parent["state"] != "open" or base["repo"]["full_name"] != repo
                or base["ref"] != parent["head"]["ref"] or base["sha"] != parent["head"]["sha"]
                or not re.fullmatch("[1-9][0-9]*", actual)):
            raise ValueError("Unrelated or stale stacked review")
    return actual


def agent_verdict(record, repo, number, pr, recipe):
    head = pr["head"]["sha"]
    tree = subprocess.check_output(["git", "-C", recipe, "rev-parse", "HEAD^{tree}"], text=True).strip()
    if read(f"{repo}/git/commits/{head}")["tree"]["sha"] != tree:
        raise ValueError("Recipe checkout differs from the independently reviewed tree")
    # GitHub orders statuses newest first. A later revocation overrides a success.
    statuses = read(f"{repo}/commits/{head}/statuses?per_page=100")
    context = "getpatched/tap/" + record["context"]["targetId"]
    last = next((s for s in statuses if s["context"].casefold() == context.casefold()), None)
    if (not last or last["state"] != "success" or last["creator"]["id"] != OPERATOR_ID
            or last["creator"]["type"] != "User" or last["description"] != receipt(record, repo, number, head)
            or not record["reviewed"] <= last["created_at"][:10] <= record["expires"]
            or (pr["merged"] and last["created_at"] > pr["merged_at"])):
        raise ValueError("Missing independent agent review receipt for this exact package PR head")


def human_verdict(record, endpoint, pr):
    head = pr["head"]["sha"]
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


def verify(record, repo, name, data, recipe):
    inherited_tap.validate(record)
    number = record["review"].rsplit("/", 1)[1]
    endpoint = f"{repo}/pulls/{number}"
    pr = read(endpoint)
    head = pr["head"]["sha"]
    if (pr["base"]["repo"]["full_name"] != repo or pr["head"]["repo"]["full_name"] != repo
            or pr["base"]["ref"] != "main" or pr["user"]["login"] != record["preparedBy"]):
        raise ValueError("Expected the preparer's same-repository PR against main")
    checked = [(endpoint, pr)]
    agent = record["reviewedBy"].startswith("agent:")
    if agent:
        subject = agent_subject(repo, number, pr)
        if subject != number:
            parent = pr
            number = subject
            endpoint = f"{repo}/pulls/{number}"
            pr = read(endpoint)
            checked.append((endpoint, pr))
            head = pr["head"]["sha"]
            if (pr["merged"] or pr["base"]["ref"] != parent["head"]["ref"]
                    or pr["base"]["sha"] != parent["head"]["sha"]
                    or pr["base"]["repo"]["full_name"] != repo or pr["head"]["repo"]["full_name"] != repo
                    or pr["user"]["login"] != record["preparedBy"]):
                raise ValueError("Stack must belong to this package and preparer")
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
    if agent:
        agent_verdict(record, repo, number, pr, recipe)
    else:
        human_verdict(record, endpoint, pr)
    def identity(p):
        return (p.get("state"), p["merged"], p["merged_at"], p["user"]["login"],
                *((p[k]["repo"]["full_name"], p[k].get("ref"), p[k].get("sha")) for k in ("head", "base")))

    for url, original in reversed(checked):
        if identity(read(url)) != identity(original):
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
        verify(matches[0], repo, name, data, recipe)
    return matches


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Compute a status description only. Does not submit a verdict.")
    parser.add_argument("policy", type=Path)
    parser.add_argument("repo")
    parser.add_argument("number")
    parser.add_argument("head")
    args = parser.parse_args()
    item, = inherited_tap.load(args.policy)
    inherited_tap.validate(item)
    if (not item["reviewedBy"].startswith("agent:")
            or args.repo != "getpatched/packaging-" + item["context"]["source"]
            or not re.fullmatch("[1-9][0-9]*", args.number) or not re.fullmatch("[0-9a-f]{40}", args.head)):
        parser.error("Expected one agent record and matching package repository, PR and full SHA")
    print(receipt(item, args.repo, args.number, args.head))
