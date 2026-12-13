"""Bind installed consumer observations to trusted inputs and the paired inventories."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from runtime_evidence import PROFILES, sha256
import retry_evidence


def validate_observation(report, context, profile, inventory):
    lib = report["library"]
    paths = {f"{root}/{profile['triplet']}/{profile['soname']}" for root in ("/usr/lib", "/lib")}
    if (report["context"] != context or report["installed"] != context["packages"]
            or type(report["exitCode"]) is not int or report["exitCode"] != 0
            or report["compilerTarget"] != profile["triplet"]
            or not re.fullmatch(r"\d+(?:\.\d+)+", report["compilerVersion"])
            or report["consumerSha256"] != profile["consumerSha256"]
            or report["inventorySha256"] != inventory
            or lib["loaded"] not in paths or lib["resolved"] != profile["resolved"]
            or lib["owner"] != profile["owner"] or lib["sha256"] != lib["archiveMemberSha256"]
            or not all(re.fullmatch("[0-9a-f]{64}", digest)
                       for digest in (inventory, report["executableSha256"], lib["sha256"]))):
        raise ValueError("Invalid installed runtime observation for " + context["phase"])


def plan(reports, policy, phase):
    source, target = policy["source"], policy["targetId"]
    profile = PROFILES[source, target]
    binaries = policy["binaryPackages"]
    if (phase not in ("baseline", "candidate") or len(binaries) != len(profile["original"])
            or set(binaries) != set(profile["original"])
            or set(policy["baselineBinaryVersions"]) != set(binaries)):
        raise ValueError("Unexpected package scope")
    signed = reports / "signed-apt.txt"
    archives = {}
    for line in signed.read_text().splitlines():
        if line.endswith(".deb"):
            digest, name = line.split("  ./")
            if name in archives or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Duplicate or invalid signed APT entry")
            archives[name] = digest
    arch = profile["architecture"]
    packages = []
    for binary in binaries:
        version = policy["version"].split(":")[-1]
        filename = f"{binary}_{version}_{arch}.deb"
        if filename not in archives:
            raise ValueError("Missing candidate archive " + filename)
        digest = archives.pop(filename)
        if phase == "baseline":
            digest = profile["original"][binary]
            version = policy["baselineBinaryVersions"][binary]
        else:
            version = policy["version"]
        packages.append(dict(package=binary, version=version, architecture=arch, debSha256=digest))
    if archives:
        raise ValueError("Unexpected candidate archives")
    return dict(schemaVersion=1, phase=phase, source=source, targetId=target, packages=packages,
                buildInputsSha256=sha256(reports / "build-inputs.json"), signedAptSha256=sha256(signed))


def revision(root):
    return subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip()


def verify(reports, policy, platform, recipe):
    """Recheck a complete pair using the original checkouts and validated recipe policy."""
    source, target = policy["source"], policy["targetId"]
    profile = PROFILES[source, target]
    retry_evidence.verify(reports, source, target, revision(recipe), revision(Path(__file__).parent))
    inputs = json.loads((reports / "build-inputs.json").read_text())
    tests = json.loads((reports / "test-evidence.json").read_text())
    config = platform / "packages.json"
    build = json.loads(config.read_text())["targets"][target]
    assets = [{k: item[k] for k in ("name", "bytes", "sha256")}
              for item in [policy["descriptor"], *policy["sourceFiles"]]]
    if (inputs["platformCommit"] != revision(platform) or inputs["platformPolicySha256"] != sha256(config)
            or inputs["architecture"] != profile["architecture"] or build["architecture"] != inputs["architecture"]
            or inputs["baseImage"] != build["baseImage"] or inputs["archiveSnapshot"] != build["archiveSnapshot"]
            or inputs["containerPlatform"] != build["build"]["containerPlatform"]
            or not re.fullmatch("sha256:[0-9a-f]{64}", inputs["builderImageId"])
            or inputs["sourceAssets"] != assets or inputs["binaryPackages"] != policy["binaryPackages"]
            or inputs["baselineBinaryVersions"] != policy["baselineBinaryVersions"]
            or inputs["baselineVersion"] != policy["baseVersion"] or inputs["candidateVersion"] != policy["version"]
            or sha256(recipe / "ci" / target / "compatibility.c") != profile["consumerSha256"]):
        raise ValueError("Runtime proof does not match pinned inputs")
    comparison = reports / "vulnerability-comparison.json"
    if tests["scanComparisonSha256"] != sha256(comparison):
        raise ValueError("Mismatched paired inventory report")
    scans = json.loads(comparison.read_text())
    if (scans["target"] != target or scans["baselineVersion"] != policy["baseVersion"]
            or scans["baselineBinaryVersions"] != policy["baselineBinaryVersions"]
            or scans["candidateVersion"] != policy["version"]
            or not re.fullmatch("[0-9a-f]{64}", scans["databaseSha256"])):
        raise ValueError("Scan scope mismatch")
    for phase in ("baseline", "candidate"):
        path = reports / f"runtime-{phase}.json"
        scan = scans["scans"][phase]
        if (tests["runtimeSha256"][phase] != sha256(path)
                or scan["digest"] != sha256(reports / f"vulnerability-{phase}.json")):
            raise ValueError("Runtime or scan digest mismatch for " + phase)
        validate_observation(json.loads(path.read_text()), plan(reports, policy, phase),
                             profile, scan["inventorySha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("reports", "policy", "platform", "recipe"):
        parser.add_argument("--" + key, required=True, type=Path)
    args = parser.parse_args()
    verify(args.reports, json.loads(args.policy.read_text()), args.platform, args.recipe)
    print("Verified both installed consumer reports and their build and scan identities")
