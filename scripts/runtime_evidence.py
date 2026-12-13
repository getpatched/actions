"""Record the actual library loaded by a reviewed, ordinary C consumer (Python 3.8+)."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile


# Profiles belong to pinned tooling, never to the code under test. Original archive
# digests are from the signed Focal main amd64 index at 20261025T000000Z.
PROFILES = {
    ("libpng1.6", "ubuntu-focal-amd64"): {
        "architecture": "amd64",
        "triplet": "x86_64-linux-gnu",
        "resolved": "/usr/lib/x86_64-linux-gnu/libpng16.so.16.37.0",
        "owner": "libpng16-16",
        "soname": "libpng16.so.16",
        "link": "-lpng",
        "consumerSha256": "ce9dbd00d387665a22936547f42f14cdad33dd882957f47b8b5be975e8592126",
        "original": {
            "libpng-dev": "1574351d98fc73de15cb36b7f994b7f1b5059a5baf5b3d43710d83c5b70aaa5b",
            "libpng-tools": "e4a03f4e4dc438e80eb2ceeaa1fd75dc7f64efc920e9f43faf2efa9fae171cc7",
            "libpng16-16": "6c512b7c67eafe0302026fa719f924bb77b39c57e1845a3d8b81cfd607c3b22c",
        },
    },
}


def loaded_path(log, soname):
    paths = re.findall(r"(?m)^[ \t]*\d+:[ \t]+calling init:[ \t]+(/\S+)[ \t]*$", log)
    matches = [path for path in paths if Path(path).name == soname]
    if len(matches) != 1:
        raise ValueError("Expected exactly one loader initialization for " + soname)
    return matches[0]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_identity(query, digest, expected):
    status, name, version, architecture = query.split("\t")
    actual = dict(package=name, version=version, architecture=architecture, debSha256=digest)
    if status != "installed" or actual != expected:
        raise ValueError("Installed package or archive mismatch for " + expected["package"])
    return actual


def output(*args):
    return subprocess.check_output(args, timeout=30, text=True).strip()


def installed_packages(context):
    baseline = context["phase"] == "baseline"
    root = Path("/var/cache/apt/archives" if baseline else "/candidate")
    packages = []
    archives = {}
    for expected in context["packages"]:
        name = expected["package"]
        version = expected["version"].split(":")[-1]
        archive = root / (name + "_" + version + "_" + expected["architecture"] + ".deb")
        query = output("dpkg-query", "-W", "-f=${db:Status-Status}\t${Package}\t${Version}\t${Architecture}", name)
        packages.append(package_identity(query, sha256(archive), expected))
        archives[name] = archive
    return packages, archives


def payload_digest(data, path):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        matches = [item for item in archive if item.name in (path[1:], "." + path)]
        if len(matches) != 1 or not matches[0].isfile():
            raise ValueError("Loaded file missing from its expected binary package")
        return hashlib.sha256(archive.extractfile(matches[0]).read()).hexdigest()


def collect(context, consumer):
    profile = PROFILES[context["source"], context["targetId"]]
    if sha256(consumer) != profile["consumerSha256"]:
        raise ValueError("Consumer source differs from the reviewed program")
    packages, archives = installed_packages(context)
    compiler = output("cc", "-dumpfullversion")
    with tempfile.TemporaryDirectory() as work:
        executable = Path(work) / "consumer"
        subprocess.run(["cc", "-std=c99", "-Wall", "-Wextra", "-Werror", str(consumer),
                        profile["link"], "-o", str(executable)], check=True, timeout=60)
        result = subprocess.run([str(executable)], cwd=work, timeout=30, check=True,
                                env={"LC_ALL": "C", "LD_DEBUG": "libs"}, stderr=subprocess.PIPE, text=True)
        loaded = loaded_path(result.stderr, profile["soname"])
        binary_hash = sha256(executable)
    path = Path(loaded).resolve(strict=True)
    owner = profile["owner"]
    if str(path) not in output("dpkg-query", "-L", owner).splitlines():
        raise ValueError("Unexpected library owner")
    payload = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", str(archives[owner])], timeout=30)
    archive_hash = payload_digest(payload, str(path))
    if sha256(path) != archive_hash:
        raise ValueError("Installed library differs from archive")
    return {
        "context": context, "installed": packages, "consumerSha256": sha256(consumer),
        "compilerVersion": compiler, "compilerTarget": output("cc", "-dumpmachine"),
        "executableSha256": binary_hash, "exitCode": result.returncode,
        "inventorySha256": sha256(Path("/var/lib/dpkg/status")),
        "library": {"owner": owner, "loaded": loaded, "resolved": str(path),
                    "sha256": sha256(path), "archiveMemberSha256": archive_hash},
    }


if __name__ == "__main__":
    report = collect(json.loads(os.environ["GETPATCHED_RUNTIME_PLAN"]), Path("/consumer.c"))
    Path("/reports/runtime.json").write_text(json.dumps(report, indent=2) + "\n")
