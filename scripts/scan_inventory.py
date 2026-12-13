"""Shared identity checks for the paired passive OS reports."""
TRIVY = "aquasec/trivy:0.70.0@sha256:85e87be1a96459c38a4eea47dc64eb2d342bb14cd4b4cef96adcf6ff03378b7c"


def findings(report, packages):
    return {
        (entry["PkgName"], entry["VulnerabilityID"])
        for section in report.get("Results", [])
        for entry in section.get("Vulnerabilities", [])
        if entry["PkgName"] in packages
    }


def version_of(record, prefix=""):
    epoch = record.get(prefix + "Epoch", 0)
    version = record.get(prefix + "Version", "")
    release = record.get(prefix + "Release", "")
    return (f"{epoch}:" if epoch else "") + version + ("-" + release if release else "")


def installed_packages(report, expected_versions, architecture=None, source=None, source_version=None, compiler=None):
    # Trivy splits Debian versions into Version, Epoch and Release, but
    # preserves the unmodified dpkg version in the package ID.
    records = [
        entry for section in report.get("Results", []) if section.get("Class") == "os-pkgs"
        for entry in section.get("Packages", [])
    ]
    package_ids = {entry["ID"] for entry in records}
    expected = {f"{name}@{version}" for name, version in expected_versions.items()}
    missing = sorted(expected - package_ids)
    if missing:
        raise ValueError(f"Scanner did not identify expected package versions: {', '.join(missing)}")
    if architecture:
        for name, version in expected_versions.items():
            matches = [r for r in records if r.get("Name") == name or r["ID"].split("@")[0] == name]
            if (len(matches) != 1 or matches[0].get("Name") != name
                    or version_of(matches[0]) != version
                    or matches[0].get("SrcName") != source or version_of(matches[0], "Src") != source_version
                    or matches[0].get("Arch") != architecture or matches[0]["ID"] != f"{name}@{version}"):
                raise ValueError("Expected one exact scan identity for " + name)
        name = "gcc-" + compiler.split(".")[0]
        gcc = [r for r in records if r.get("Name") == name or r["ID"].split("@")[0] == name]
        if (len(gcc) != 1 or gcc[0].get("Name") != name or gcc[0].get("Arch") != architecture
                or gcc[0].get("Version") != compiler or gcc[0]["ID"] != name + "@" + version_of(gcc[0])):
            raise ValueError("Consumer compiler differs from installed inventory")
