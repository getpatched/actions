import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_inherited_tap import INPUTS, record
import package_review as review


class PackageReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.name = "ci/debian-trixie-amd64/inherited-tap.json"
        self.path = self.root / self.name
        self.path.parent.mkdir(parents=True)
        self.repo = "getpatched/packaging-sample"
        self.head = "a" * 40
        self.item = record(review="https://github.com/" + self.repo + "/pull/7")
        data = json.dumps([self.item]).encode()
        self.path.write_bytes(data)
        self.pr = dict(user=dict(login="preparer-a"), merged=True, merged_at="2099-01-01T00:00:00Z",
                       base=dict(repo=dict(full_name=self.repo), ref="main"),
                       head=dict(repo=dict(full_name=self.repo), sha=self.head))
        self.files = [dict(filename=self.name, status="added",
                           sha=hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest())]
        self.approval = dict(user=dict(login="reviewer-b", type="User"), state="APPROVED",
                             author_association="MEMBER", commit_id=self.head,
                             submitted_at=self.item["reviewed"]+"T12:00:00Z")
        self.reviews = [self.approval]
        self.event = self.root / "event"
        self.event.write_text(json.dumps(dict(number=7, pull_request=self.pr)))
        env = patch.dict("os.environ", GITHUB_REPOSITORY=self.repo, GITHUB_EVENT_NAME="pull_request",
                         GITHUB_EVENT_PATH=str(self.event))
        env.start()
        self.addCleanup(env.stop)

    def check(self):
        def read(endpoint):
            if endpoint == self.repo + "/contents/" + self.name + "?ref=" + self.head:
                return dict(type="file", sha=self.files[0]["sha"])
            self.assertTrue(endpoint.startswith(self.repo + "/pulls/7"))
            return {"": self.pr, "/files?per_page=100": self.files,
                    "/reviews?per_page=100": self.reviews}[endpoint.split("pulls/7")[1]]
        with patch.object(review, "read", side_effect=read):
            return review.records(self.root, INPUTS)

    def test_exact_record_and_live_head(self):
        self.assertEqual(self.check(), [self.item])
        self.pr.update(merged=False, state="open", merged_at=None)
        self.assertEqual(self.check(), [self.item])
        self.event.write_text('{"number":8}')
        with self.assertRaises(ValueError):
            self.check()

    def test_default_and_unsafe_paths(self):
        self.path.unlink()
        self.assertEqual(self.check(), [])
        self.path.symlink_to(self.event)
        with self.assertRaises(ValueError):
            self.check()

    def test_review_and_identity(self):
        for change in (dict(state="DISMISSED"), dict(author_association="NONE"), dict(commit_id="b"*40),
                       dict(user=dict(login="preparer-a", type="User")), dict(user=dict(login="reviewer-b", type="Bot"))):
            self.reviews = [dict(self.approval, **change)]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check()
        self.reviews = [self.approval, dict(self.approval, state="CHANGES_REQUESTED")]
        with self.assertRaises(ValueError):
            self.check()
        self.reviews = [self.approval]
        self.path.write_bytes(self.path.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            self.check()

    def test_absent_or_incomplete_proof(self):
        self.reviews = []
        with self.assertRaises(ValueError):
            self.check()
        self.reviews = [self.approval] * 100
        with self.assertRaises(ValueError):
            self.check()
        self.reviews = [self.approval]
        self.files = []
        with self.assertRaises(ValueError):
            self.check()
