import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_inherited_tap import INPUTS, record
import package_review as review


class AgentReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.name = "ci/debian-trixie-amd64/inherited-tap.json"
        self.path = self.root / self.name
        self.path.parent.mkdir(parents=True)
        self.repo = "getpatched/packaging-sample"
        self.head = "a" * 40
        self.tree = "b" * 40
        self.item = record(review="https://github.com/" + self.repo + "/pull/7", reviewedBy="agent:codex")
        data = json.dumps([self.item]).encode()
        self.path.write_bytes(data)
        self.blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        self.pr = dict(user=dict(login="preparer-a"), merged=False, state="open", merged_at=None,
                       base=dict(repo=dict(full_name=self.repo), ref="main"),
                       head=dict(repo=dict(full_name=self.repo), sha=self.head, ref="gp-auto/sample"))
        self.event = self.root / "event"
        self.event.write_text(json.dumps(dict(number=7, pull_request=self.pr)))
        env = patch.dict("os.environ", GITHUB_REPOSITORY=self.repo, GITHUB_EVENT_NAME="pull_request",
                         GITHUB_EVENT_PATH=str(self.event))
        env.start()
        self.addCleanup(env.stop)
        self.status = dict(state="success", context="getpatched/tap/debian-trixie-amd64",
                           creator=dict(id=2232539, type="User"), created_at=self.item["reviewed"]+"T12:00:00Z",
                           description=review.receipt(self.item, self.repo, "7", self.head))
        self.rows = [self.status]

    def read(self, url):
        base = self.repo + "/pulls/7"
        return {base: self.pr, base + "/files?per_page=100": [
                    dict(filename=self.name, status="added", sha=self.blob)],
                self.repo + "/contents/" + self.name + "?ref=" + self.head: dict(type="file", sha=self.blob),
                self.repo + "/git/commits/" + self.head: dict(tree=dict(sha=self.tree)),
                self.repo + "/commits/" + self.head + "/statuses?per_page=100": self.rows}[url]

    def check(self, tree=None):
        with patch.object(review, "read", side_effect=self.read), patch.object(
                review.subprocess, "check_output", return_value=(tree or self.tree) + "\n"):
            return review.records(self.root, INPUTS)

    def test_exact_status(self):
        self.assertEqual(self.check(), [self.item])
        self.rows = []
        with self.assertRaises(ValueError):
            self.check()

    def test_denial(self):
        for edit in (dict(state="failure"), dict(context="getpatched/tap/other"), dict(creator=dict(id=1)),
                     dict(created_at="2000-01-01T00:00:00Z"), dict(description="approved"),
                     dict(description=review.receipt(self.item, self.repo, "8", self.head)),
                     dict(description=review.receipt(self.item, self.repo, "7", "c"*40)),
                     dict(description=review.receipt(dict(self.item, reason="changed"), self.repo, "7", self.head))):
            self.rows = [dict(self.status, **edit)]
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.check()
        self.rows = [dict(self.status, state="failure", context=self.status["context"].upper()), self.status]
        with self.assertRaises(ValueError):
            self.check()
        self.rows = [self.status]
        with self.assertRaises(ValueError):
            self.check("c"*40)

    def test_stack_is_separate(self):
        child = dict(self.pr, base=self.pr["head"], head=dict(self.pr["head"], sha="d"*40, ref="child"))
        self.event.write_text(json.dumps(dict(number=8, pull_request=child)))
        self.assertEqual(review.agent_subject(self.repo, "7", self.pr), "8")
        child["base"] = dict(child["base"], ref="unrelated")
        self.event.write_text(json.dumps(dict(number=8, pull_request=child)))
        with self.assertRaises(ValueError):
            review.agent_subject(self.repo, "7", self.pr)

    def test_scoped_child_receipt_and_live_stack(self):
        child = dict(self.pr, base=self.pr["head"], head=dict(self.pr["head"], sha="d"*40, ref="child"))
        self.event.write_text(json.dumps(dict(number=8, pull_request=child)))
        parent_url = self.repo + "/pulls/7"
        child_url = self.repo + "/pulls/8"

        def verify(change=None, policy_changed=True):
            seen = set()

            def read(url):
                if url in (parent_url, child_url):
                    pr = child if url == child_url else self.pr
                    if url in seen and url == change:
                        return dict(pr, base=dict(pr["base"], ref="elsewhere"))
                    seen.add(url)
                    return pr
                if url == child_url + "/files?per_page=100":
                    return [dict(filename=self.name, status="modified", sha=self.blob)] if policy_changed else []
                return self.read(url.replace(child["head"]["sha"], self.head))

            with patch.object(review, "read", side_effect=read), patch.object(
                    review.subprocess, "check_output", return_value=self.tree):
                return review.records(self.root, INPUTS)

        with self.assertRaises(ValueError):
            verify()
        self.status["description"] = review.receipt(self.item, self.repo, "8", child["head"]["sha"])
        self.assertEqual(verify(), [self.item])
        with self.assertRaisesRegex(ValueError, "missing from the reviewed changes"):
            verify(policy_changed=False)
        for url in (parent_url, child_url):
            with self.subTest(url=url), self.assertRaises(ValueError):
                verify(url)

    def test_scoped_api_token(self):
        import os
        with patch.dict(os.environ, GP_REVIEW_TOKEN="fixture-only"), patch.object(
                review, "_token", None), patch.object(review, "urlopen") as opener:
            review.take_token()
            self.assertNotIn("GP_REVIEW_TOKEN", os.environ)
            response = opener.return_value.__enter__.return_value
            response.geturl.return_value = "https://api.github.com/repos/getpatched/packaging-sample/pulls/7"
            response.read.return_value = b"{}"
            review.read(self.repo + "/pulls/7")
            request = opener.call_args.args[0]
            self.assertFalse(request.headers)
            self.assertEqual(request.unredirected_hdrs.get("Authorization"), "Bearer fixture-only")
            response.geturl.return_value = "https://example.org"
            with self.assertRaises(ValueError):
                review.read(self.repo + "/pulls/7")
