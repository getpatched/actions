import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from retry_evidence import verify


class RetryEvidence(unittest.TestCase):
    def test_require_complete_native_proof(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            identity = dict(source="curl", targetId="trixie", recipeCommit="a", toolingCommit="b")
            args = (folder, "curl", "trixie", "a", "b")
            inputs = dict(identity, candidateVersion="1", toolchainInventorySha256=hashlib.sha256(b"x").hexdigest())
            data = dict(identity, version="1", minimum=1, observed=1, format="junit", approvedSkips=[],
                        smoke=True, compatibility=True, pairedScan=True)
            files = {"test-evidence.json": json.dumps(data), "build-inputs.json": json.dumps(inputs),
                     "build-toolchain.tsv": "x", "source-retrieval.txt": "Verified source retrieval: curl=1\na\nb\nc\n",
                     "signature-verification.txt":
                         "Verified matching InRelease and Release.gpg signatures and detached APT source retrieval"}
            for name, value in files.items():
                (folder / name).write_text(value)
            verify(*args)
            for name, value in files.items():
                path = folder / name
                path.unlink()
                with self.assertRaises(FileNotFoundError):
                    verify(*args)
                path.write_text(value)
            for bad in [dict(observed=0), dict(recipeCommit="c"), dict(pairedScan=False), dict(targetId="jammy")]:
                (folder / "test-evidence.json").write_text(json.dumps({**data, **bad}))
                with self.assertRaises(ValueError):
                    verify(*args)
