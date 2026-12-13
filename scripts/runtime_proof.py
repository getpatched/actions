"""Bind installed consumer observations to trusted inputs and the paired inventories."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

from runtime_evidence import PROFILES, sha256
import retry_evidence
from test_assets import load_assets
from scan_inventory import TRIVY, findings, installed_packages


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
    lines = signed.read_text().splitlines()
    metadata = ("InRelease", "Release", "Release.gpg", "Packages", "Sources")
    if (len(lines) < 6 or not re.fullmatch(r"Test signing fingerprint: [0-9A-F]{40}", lines[0])
            or any(not re.fullmatch(r"[a-f0-9]{64}  " + re.escape(name), line)
                   for name, line in zip(metadata, lines[1:6]))):
        raise ValueError("Incomplete signed repository manifest")
    for line in lines[6:]:
        if line.endswith(".deb"):
            digest, name = line.split("  ./")
            if name in archives or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Duplicate or invalid signed APT entry")
            archives[name] = digest
        elif not re.fullmatch(r"[a-f0-9]{64}  source/[^/\s]+", line):
            raise ValueError("Unexpected signed repository entry")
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


def verify_sources(reports, policy):
    signed_sources = [line.replace("  source/", "  ./", 1)
                      for line in (reports / "signed-apt.txt").read_text().splitlines() if "  source/" in line]
    retrieved = (reports / "source-retrieval.txt").read_text().splitlines()[1:]
    if (sorted(signed_sources) != sorted(retrieved)
            or any(not re.fullmatch(r"[a-f0-9]{64}  \./[^/\s]+", line) for line in retrieved)
            or len({line[68:] for line in retrieved}) != len(retrieved)):
        raise ValueError("Source retrieval differs from signed test repository")
    remaining = {line[68:]: line[:64] for line in retrieved}
    originals = [item for item in policy["sourceFiles"] if ".orig" in item["name"]]
    if not originals or any(remaining.pop(item["name"], None) != item["sha256"] for item in originals):
        raise ValueError("Original archive differs from source pin")
    stem = policy["source"] + "_" + policy["version"].split(":")[-1]
    if (not remaining.pop(stem + ".dsc", None) or len(remaining) != 1
            or not re.fullmatch(re.escape(stem) + r"\.debian\.tar\.[a-z0-9]+", next(iter(remaining)))):
        raise ValueError("Unexpected candidate source archive set")


def validate_toolchain(inventory, architecture, compiler):
    packages = {}
    for row in inventory.splitlines():
        name, version, arch = row.split("\t")
        package, _, qualifier = name.partition(":")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", package) or package in packages
                or arch not in (architecture, "all") or (qualifier and qualifier != arch)
                or not re.fullmatch(r"[0-9][A-Za-z0-9.+~:-]*", version)):
            raise ValueError("Invalid build inventory row")
        packages[package] = (version, arch)
    gcc = "gcc-" + compiler.split(".")[0]
    version, arch = packages.get(gcc, ("", ""))
    if (arch != architecture or packages.get("gcc", ("", ""))[1] != architecture
            or version.split(":")[-1].split("-")[0] != compiler):
        raise ValueError("Missing or mismatched build compiler")


def source_documents(platform, recipe, policy, inputs):
    """Recreate both inputs to Platform's Debian source materializer."""
    sys.path.insert(0, str(platform.resolve() / "scripts"))
    try:
        from installed_runtime import check_policy
        from package_recipe import build_source_provenance, load_recipe, recipe_path
    finally:
        sys.path.pop(0)
    path = f"ci/{policy['targetId']}/test-assets.json"
    assets = []
    if (recipe / path).exists() or (recipe / path).is_symlink():
        assets = load_assets(recipe_path(recipe, path))
    if inputs.get("testAssets", []) != assets:
        raise ValueError("Wrong pinned test assets")
    config = json.loads((platform / "packages.json").read_text())
    reviewed = load_recipe(recipe, config, policy["targetId"])
    check_policy(reviewed, policy)
    provenance = build_source_provenance(
        recipe, reviewed, inputs["recipeCommit"], inputs["platformPolicySha256"],
        inputs["sourceAssets"], assets)
    return {
        "runtime-policy.json": json.dumps(reviewed["policy"], indent=2) + "\n",
        "runtime-provenance.json": json.dumps(provenance, indent=2) + "\n",
    }


def verify(reports, policy, platform, recipe):
    """Recheck a complete pair using the original checkouts and validated recipe policy."""
    source, target = policy["source"], policy["targetId"]
    profile = PROFILES[source, target]
    retry_evidence.verify(reports, source, target, revision(recipe), revision(Path(__file__).parent))
    expected_hook = f"{target} {policy['version']} smoke compatibility\n"
    if (reports / "installed-tests.txt").read_text() != expected_hook:
        raise ValueError("Wrong installed test record")
    verify_sources(reports, policy)
    inputs = json.loads((reports / "build-inputs.json").read_text())
    tests = json.loads((reports / "test-evidence.json").read_text())
    native = json.loads((recipe / "ci" / target / "native-tests.json").read_text())
    if (tests["format"] != native["format"] or type(tests["minimum"]) is not int
            or tests["minimum"] != native["minimum"] or type(tests["observed"]) is not int
            or tests["observed"] < native["minimum"] or tests["approvedSkips"]):
        raise ValueError("Unexpected native test evidence for the runtime profile")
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
    for name, expected in source_documents(platform, recipe, policy, inputs).items():
        if (reports / name).read_bytes() != expected.encode():
            raise ValueError("Mismatched source materialization input " + name)
    comparison = reports / "vulnerability-comparison.json"
    if tests["scanComparisonSha256"] != sha256(comparison):
        raise ValueError("Mismatched paired inventory report")
    scans = json.loads(comparison.read_text())
    database = scans.get("databaseMetadata", {})
    if database.get("Version") != 2:
        raise ValueError("Missing or unsupported scanner database")
    for key in ("UpdatedAt", "NextUpdate", "DownloadedAt"):
        if not database.get(key) or datetime.fromisoformat(database[key].replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("Missing database timestamp " + key)
    if (scans["scanner"] != TRIVY or scans["target"] != target or scans["baselineVersion"] != policy["baseVersion"]
            or scans["scans"]["baseline"]["inventorySha256"] == scans["scans"]["candidate"]["inventorySha256"]
            or scans["baselineBinaryVersions"] != policy["baselineBinaryVersions"]
            or scans["candidateVersion"] != policy["version"]
            or not re.fullmatch("[0-9a-f]{64}", scans["databaseSha256"])):
        raise ValueError("Scan scope mismatch")
    observed = {}
    for phase in ("baseline", "candidate"):
        path = reports / f"runtime-{phase}.json"
        scan = scans["scans"][phase]
        if (tests["runtimeSha256"][phase] != sha256(path)
                or scan["digest"] != sha256(reports / f"vulnerability-{phase}.json")):
            raise ValueError("Runtime or scan digest mismatch for " + phase)
        context = plan(reports, policy, phase)
        raw = json.loads((reports / f"vulnerability-{phase}.json").read_text())
        system = raw.get("Metadata", {}).get("OS", {})
        if (system.get("Family") != build["distribution"].lower() or system.get("Name") != build["releaseVersion"]):
            raise ValueError("Scan distribution mismatch")
        report = json.loads(path.read_text())
        validate_observation(report, context, profile, scan["inventorySha256"])
        validate_toolchain((reports / "build-toolchain.tsv").read_text(),
                           profile["architecture"], report["compilerVersion"])
        version = policy["baseVersion"] if phase == "baseline" else policy["version"]
        installed_packages(raw, {p["package"]: p["version"] for p in context["packages"]},
                           profile["architecture"], source, version, report["compilerVersion"])
        observed[phase] = findings(raw, policy["binaryPackages"])
        if scan["findings"] != [list(item) for item in sorted(observed[phase])]:
            raise ValueError("Inconsistent findings for " + phase)
    before, after = observed["baseline"], observed["candidate"]
    if (scans["newFindings"] != [list(item) for item in sorted(after - before)]
            or scans["absentFromCandidateScan"] != [list(item) for item in sorted(before - after)]):
        raise ValueError("Inconsistent scan comparison")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("reports", "policy", "platform", "recipe"):
        parser.add_argument("--" + key, required=True, type=Path)
    args = parser.parse_args()
    verify(args.reports, json.loads(args.policy.read_text()), args.platform, args.recipe)
    print("Verified both installed consumer reports and their build and scan identities")
