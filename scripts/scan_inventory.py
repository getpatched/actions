"""Shared identity checks for the paired passive OS reports."""
TRIVY = "aquasec/trivy:0.70.0@sha256:85e87be1a96459c38a4eea47dc64eb2d342bb14cd4b4cef96adcf6ff03378b7c"


def findings(report, packages):
    return {
        (entry["PkgName"], entry["VulnerabilityID"])
        for section in report.get("Results", [])
        for entry in section.get("Vulnerabilities", [])
        if entry["PkgName"] in packages
    }


def installed_packages(report, expected_versions):
    # Trivy splits Debian versions into Version, Epoch and Release, but
    # preserves the unmodified dpkg version in the package ID.
    package_ids = {
        entry["ID"] for section in report.get("Results", []) if section.get("Class") == "os-pkgs"
        for entry in section.get("Packages", [])
    }
    expected = {f"{name}@{version}" for name, version in expected_versions.items()}
    missing = sorted(expected - package_ids)
    if missing:
        raise ValueError(f"Scanner did not identify expected package versions: {', '.join(missing)}")
