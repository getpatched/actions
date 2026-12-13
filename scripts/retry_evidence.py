"""Recheck the native CI contract for read-only cross-repository diagnostics."""
import hashlib
import json
from pathlib import Path
import sys


def verify(reports, package, target, recipe, tooling):
    data = json.loads((reports / "test-evidence.json").read_text())
    inputs = json.loads((reports / "build-inputs.json").read_text())
    for item in (data, inputs):
        if (item["source"], item["targetId"], item["recipeCommit"], item["toolingCommit"]) != (
                package, target, recipe, tooling):
            raise ValueError("Wrong pinned input identity")
    if (data["version"] != inputs["candidateVersion"] or data["minimum"] < 1
            or data["observed"] < data["minimum"] or not data["format"]
            or not isinstance(data["approvedSkips"], list)
            or any(data[k] is not True for k in ("smoke", "compatibility", "pairedScan"))):
        raise ValueError("Incomplete test evidence")
    inventory = (reports / "build-toolchain.tsv").read_bytes()
    if not inventory or hashlib.sha256(inventory).hexdigest() != inputs["toolchainInventorySha256"]:
        raise ValueError("Missing or mismatched toolchain inventory")
    signatures = (reports / "signature-verification.txt").read_text().splitlines()
    if signatures != ["Verified matching InRelease and Release.gpg signatures and detached APT source retrieval"]:
        raise ValueError("Missing signed repository proof")
    sources = (reports / "source-retrieval.txt").read_text().splitlines()
    if len(sources) < 4 or sources[0] != f"Verified source retrieval: {package}={data['version']}":
        raise ValueError("Wrong source retrieval proof")


if __name__ == "__main__":
    verify(Path(sys.argv[1]), *sys.argv[2:])
