"""Build and smoke-test a validated package recipe in disposable containers."""

import argparse
import base64
from email.parser import Parser
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

import case_matrix
import applicability
import inherited_tap
import package_review
import runtime_proof
from runtime_evidence import PROFILES, sha256
from suite_policy import Evidence, build_user, distro_results, plan


def run(*command):
    subprocess.run(command, check=True)


def run_recipe(*command, evidence=None):
    token = uuid.uuid4().hex
    print(f"::stop-commands::{token}", flush=True)
    try:
        if evidence is None:
            run(*command)
            return
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            while chunk := child.stdout.readline(1024 * 1024):
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                if len(chunk) == 1024 * 1024:
                    child.kill()
                    raise ValueError("Oversize test log line")
                evidence.observe(chunk.decode(errors="replace"))
            if child.wait():
                raise subprocess.CalledProcessError(child.returncode, command)
    finally:
        print(f"::{token}::", flush=True)


def export_file(container, remote, destination, limit):
    with subprocess.Popen(("docker", "cp", f"{container}:{remote}", "-"),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                item = archive.next()
                if item is None or not item.isfile() or item.size > limit or item.name != Path(remote).name:
                    raise ValueError(f"Invalid exported file for {remote}")
                with archive.extractfile(item) as data, destination.open("xb") as output:
                    shutil.copyfileobj(data, output)
                if archive.next() is not None:
                    raise ValueError(f"Unexpected entries in export for {remote}")
            if process.wait() != 0:
                raise ValueError(f"Could not export {remote}")
        finally:
            if process.poll() is None:
                process.kill()


def record_container_report(container, work, reports, filename, limit):
    exported = work / f"{container}-{filename}"
    try:
        export_file(container, f"/reports/{filename}", exported, limit)
        shutil.copyfile(exported, reports / filename)
    except tarfile.ReadError:
        # Optional reports can be absent when tests did not run or could not finish.
        pass
    except (ValueError, tarfile.TarError):
        print(f"::warning title=Invalid package CI report::Discarded {filename}", flush=True)


def docker_cleanup(*command):
    subprocess.run(("docker", *command), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def mount(source, destination):
    return ["--mount", f"type=bind,src={source},dst={destination},readonly"]


def source_mounts(policy, reports, runtime):
    return (mount(reports / "runtime-policy.json" if runtime else policy, "/policy.json")
            + mount(reports / "runtime-provenance.json" if runtime else policy, "/provenance.json"))


def build_invocation(account, script_dir, build_inputs):
    """Keep the recorded build identity and container entry point together."""
    if account == "root":
        return [], ["bash", "/build.sh"]
    if account != "gpbuild":
        raise ValueError("Unexpected build account")
    build_inputs["buildUser"] = account
    return (mount(script_dir / "unprivileged.sh", "/unprivileged.sh"),
            ["bash", "/unprivileged.sh", "bash", "/build.sh"])


def stage(reports, name):
    (reports / "stage").write_text(name + "\n")
    print(f"::notice title=Package CI stage::{name}", flush=True)


def write_report(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(data)
    temporary.replace(path)


def capture_stock(command, reports, inputs, dependencies):
    """Write a review bundle only after a successful unmodified distributor build."""
    log = reports / "stock.log"
    with log.open("xb") as output:
        subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, check=True)
    control = dict(inputs=inputs, dependencies=dependencies, controlLogSha256=sha256(log))
    write_report(reports / "stock-control.json", json.dumps(control, indent=2) + "\n")


def pinned_apt_sources(source_list):
    # Timestamped Debian snapshots intentionally retain historical Release metadata.
    # Keep signature and checksum verification, including expiry for live archives.
    source_list = re.sub(
        r"^(deb(?:-src)? \[arch=[a-z0-9]+)(\] https://snapshot(?:-fastly)?\.debian\.org"
        r"/archive/debian(?:-security)?/[0-9]{8}T[0-9]{6}Z/ )",
        r"\1 check-valid-until=no\2", source_list, flags=re.MULTILINE,
    )
    return base64.b64encode(source_list.encode()).decode()


def build_profile(profile, snapshots, ca_bundle):
    if snapshots is None:
        return profile
    sources = []
    for source in profile["aptSources"]:
        match = re.fullmatch(
            r"(https://snapshot(?:-fastly)?\.debian\.org/archive/(debian(?:-security)?)/)"
            + re.escape(profile["archiveSnapshot"]) + r"/", source["uri"],
        )
        if not match:
            raise ValueError("Every configured APT pocket must use the Platform snapshot path")
        uri = f"{match[1]}{snapshots[match[2]]}/"
        probe = subprocess.run((
            "curl", "--disable", "--silent", "--show-error", "--head", "--proto", "=https", "--cacert", ca_bundle,
            "--connect-timeout", "10", "--max-time", "25", "--retry", "2", "--retry-max-time", "50",
            "--output", "/dev/null", "--write-out", "%{http_code}", uri,
        ), check=True, capture_output=True, text=True)
        if probe.stdout != "200":
            raise ValueError(f"Debian snapshot must name an exact archive import: {uri} (HTTP {probe.stdout})")
        sources.append({**source, "uri": uri})
    return {
        **profile,
        "aptSources": sources,
    }


def test_dependencies(recipe, target, filename, recipe_path):
    relative = f"ci/{target}/{filename}"
    path = recipe / relative
    if not path.exists() and not path.is_symlink():
        return []
    dependencies = recipe_path(recipe, relative).read_text().split()
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", item) for item in dependencies):
        raise ValueError(f"{filename} must list Debian package names")
    return dependencies


def collect_inventory(container, root, target):
    (root / "etc").mkdir(parents=True)
    (root / "var/lib/dpkg").mkdir(parents=True)
    release_name = {"ubuntu": "lsb-release", "debian": "debian_version"}[target.split("-", 1)[0]]
    export_file(container, "/reports/distro-release", root / "etc" / release_name, 16 * 1024)
    export_file(container, "/reports/dpkg-status", root / "var/lib/dpkg/status", 16 * 1024 * 1024)


def prepare_source_repository(container, repository, originals, source_assets, package, version):
    """Export only the generated descriptor and the exact archives it names."""
    source_directory = repository / "source"
    source_directory.mkdir(parents=True)
    filename_version = version.split(":", 1)[-1]
    stem = f"{package}_{filename_version}"
    descriptor = source_directory / f"{stem}.dsc"
    export_file(container, f"/reports/source/{descriptor.name}", descriptor, 16 * 1024 * 1024)
    fields = Parser().parsestr(descriptor.read_text())
    if fields["Source"] != package or fields["Version"] != version:
        raise ValueError("Candidate source descriptor has the wrong package or version")
    originals_by_name = {asset["name"]: asset for asset in source_assets}
    seen = set()
    packaging_archive = None
    has_original = False
    for line in (fields["Checksums-Sha256"] or "").splitlines():
        if not line.strip():
            continue
        digest, size, name = line.split()
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not size.isdecimal() or name in seen:
            raise ValueError("Candidate source descriptor has an invalid SHA-256 entry")
        seen.add(name)
        asset = originals_by_name.get(name)
        if asset and re.fullmatch(r"[a-zA-Z0-9+._~\-]+\.orig(?:-[a-zA-Z0-9-]+)?\.tar\.[a-z0-9]+(?:\.asc)?", name):
            if (asset["sha256"], asset["bytes"]) != (digest, int(size)):
                raise ValueError(f"Candidate source descriptor differs from the original pin for {name}")
            (source_directory / name).hardlink_to(originals / name)
            if not name.endswith(".asc"):
                has_original = True
        elif packaging_archive is None and re.fullmatch(re.escape(stem) + r"\.debian\.tar\.[a-z0-9]+", name):
            packaging_archive = name
            export_file(container, f"/reports/source/{name}", source_directory / name, 128 * 1024 * 1024)
        else:
            raise ValueError("Candidate source descriptor names an unexpected archive")
    if not has_original or packaging_archive is None:
        raise ValueError("Candidate source descriptor must name an original and a Debian packaging archive")
    return source_directory


def prepare_reports(reports):
    """Create reports with the caller's umask, then let the unprivileged build user read mounted inputs."""
    reports.mkdir(parents=True, exist_ok=True)
    os.umask(0o022)


def main():
    package_review.take_token()
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("platform", "recipe", "policy", "reports"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--compare-profile")
    parser.add_argument("--paired-scan", action="store_true")
    parser.add_argument("--stock-tap-control", action="store_true",
                        help="local only: collect unverified native TAP from an unmodified distributor build")
    args = parser.parse_args()
    platform = args.platform.resolve()
    recipe = args.recipe.resolve()
    reports = args.reports.resolve()
    if args.stock_tap_control and (reports.exists() or args.compare_profile is not None or args.paired_scan):
        parser.error("Stock TAP requires a new report directory and no comparison or scan flags")
    prepare_reports(reports)
    policy = json.loads(args.policy.read_text())
    sys.path.insert(0, str(platform / "scripts"))
    from build_environment import offline_resolver_config, runner_ca_bundle
    from package_recipe import download_source_assets, recipe_path
    from platform_policy import apt_source_list, target_profile
    from test_assets import load_assets, download_assets
    from ubuntu_snapshot_fallback import run_docker_build

    target = policy["targetId"]
    platform_policy = (platform / "packages.json").read_bytes()
    snapshots = policy.get("archiveSnapshots")
    ca_args, ca_bundle_sha256, ca_bundle_source = runner_ca_bundle()
    if snapshots is not None:
        stage(reports, "Debian vendor snapshot verification")
    ca_bundle_path = ca_args[1].removeprefix("id=runner-ca,src=")
    profile = build_profile(target_profile(json.loads(platform_policy), target), snapshots, ca_bundle_path)
    platform_arg = profile["build"]["containerPlatform"]
    binaries = policy["binaryPackages"]
    script_dir = Path(__file__).resolve().parent
    runtime = (policy["source"], target) in PROFILES and args.compare_profile is None
    if runtime and not args.paired_scan:
        raise ValueError("This target requires paired installed consumer evidence")

    def runtime_args(phase):
        if not runtime:
            return []
        consumer = recipe_path(recipe, f"ci/{target}/compatibility.c")
        context = runtime_proof.plan(reports, policy, phase)
        return ["--env", "GETPATCHED_RUNTIME_PLAN=" + json.dumps(context),
                *mount(script_dir / "runtime_evidence.py", "/runtime_evidence.py"),
                *mount(consumer, "/consumer.c")]

    image = f"pkg-ci-{uuid.uuid4().hex[:12]}"
    job = image + "-build"
    install = image + "-install"
    signer = image + "-signer"
    baseline = image + "-baseline"
    candidate_scan = image + "-candidate-scan"
    source_client = image + "-source-client"
    stage(reports, "test configuration")
    evidence = Evidence(policy, plan(recipe, target, recipe_path))
    account = build_user(recipe, target, recipe_path)
    comparison = None
    options = case_matrix.load(recipe, target, recipe_path)
    rules = applicability.load(policy, options)
    if rules and args.compare_profile is None:
        evidence.harness = applicability.Harness(
            [(name, rules["profiles"][name]) for name in ("native-openssl", "native-gnutls")],
            rules["inventorySha256"])
    if args.compare_profile is not None:
        comparison, = (item for item in options if item["name"] == args.compare_profile)
        if args.paired_scan:
            raise ValueError("Source comparisons cannot replace package scans")
        account = "gpbuild"
    relative = f"ci/{target}/autopkgtest.sh"
    if (recipe / relative).exists() or (recipe / relative).is_symlink():
        recipe_path(recipe, relative)
    dependencies = test_dependencies(recipe, target, "dependencies.txt", recipe_path)
    smoke_dependencies = test_dependencies(recipe, target, "smoke-dependencies.txt", recipe_path)
    if (recipe / f"ci/{target}/compatibility.sh").is_file():
        smoke_dependencies = list(dict.fromkeys(smoke_dependencies + test_dependencies(
            recipe, target, "compatibility-dependencies.txt", recipe_path)))
    distro_test = (recipe / f"ci/{target}/autopkgtest.sh").is_file()
    assets_relative = f"ci/{target}/test-assets.json"
    assets = []
    if (recipe / assets_relative).exists() or (recipe / assets_relative).is_symlink():
        assets = load_assets(recipe_path(recipe, assets_relative))

    with tempfile.TemporaryDirectory(prefix="package-ci-") as folder:
        temp = Path(folder)
        try:
            stage(reports, "source download and checksum verification")
            source_assets = download_source_assets(policy, temp / "source")
            build_inputs = {
                "schemaVersion": 2 if snapshots is not None else 1,
                "source": policy["source"],
                "targetId": target,
                "architecture": profile["architecture"],
                "containerPlatform": platform_arg,
                "baselineVersion": policy["baseVersion"],
                "candidateVersion": policy["version"],
                "baselineBinaryVersions": policy["baselineBinaryVersions"],
                "binaryPackages": binaries,
                "archiveSnapshot": profile["archiveSnapshot"],
                "baseImage": profile["baseImage"],
                "runnerCaBundleSource": ca_bundle_source,
                "runnerCaBundleSha256": ca_bundle_sha256,
                "recipeCommit": subprocess.check_output(("git", "-C", recipe, "rev-parse", "HEAD"), text=True).strip(),
                "platformCommit": subprocess.check_output(("git", "-C", platform, "rev-parse", "HEAD"), text=True).strip(),
                "toolingCommit": subprocess.check_output(("git", "-C", script_dir, "rev-parse", "HEAD"), text=True).strip(),
                "platformPolicySha256": hashlib.sha256(platform_policy).hexdigest(),
                "sourceAssets": source_assets,
            }
            identity_mounts, entry = build_invocation(account, script_dir, build_inputs)
            if snapshots is not None:
                del build_inputs["archiveSnapshot"]
                build_inputs["archiveSnapshots"] = snapshots
            if assets:
                stage(reports, "test data download and checksum verification")
                download_assets(assets, temp / "test-assets")
                build_inputs["testAssets"] = assets
                (reports / "test-assets.json").write_text(json.dumps(
                    {"schemaVersion": 1, "verified": True, "assets": assets}, indent=2) + "\n")
            stage(reports, "pinned build environment")
            descriptors = temp / "descriptors"
            descriptors.mkdir()
            build_fallback = descriptors / "apt-fallback"
            build_fallback.mkdir()
            (build_fallback / ".keep").touch()
            shutil.copyfile(script_dir / "apt-retry.sh", descriptors / "apt-retry.sh")
            for descriptor in (temp / "source").glob("*.dsc"):
                shutil.copyfile(descriptor, descriptors / descriptor.name)
            run_docker_build(("docker", "build", "--platform", platform_arg, "-t", image,
                "-f", str(script_dir / "build.Containerfile"), *ca_args,
                "--build-arg", f"BASE_IMAGE={profile['baseImage']}",
                "--build-arg", f"APT_SOURCES_B64={pinned_apt_sources(apt_source_list(profile, include_sources=False))}",
                "--build-arg", f"TEST_DEPENDENCIES={' '.join(dependencies)}",
                str(descriptors)), profile, build_fallback, reports / "apt-fallback.json")
            builder_id = subprocess.check_output(
                ("docker", "image", "inspect", "--format", "{{.Id}}", image), text=True).strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", builder_id):
                raise ValueError("Build image did not resolve to an immutable Docker image ID")
            isolated = ["--network", "none", "--security-opt", "no-new-privileges:true",
                        "--pids-limit", "512", "--cap-drop", "NET_RAW"]
            inventory_path = reports / "build-toolchain.tsv"
            inventory = subprocess.check_output((
                "docker", "run", "--rm", "--platform", platform_arg, *isolated,
                "--entrypoint", "dpkg-query", builder_id, "-W",
                "-f=${db:Status-Status}\t${binary:Package}\t${Version}\t${Architecture}\n",
            ), text=True)
            installed = [line.removeprefix("installed\t") for line in inventory.splitlines()
                         if line.startswith("installed\t")]
            if not installed:
                raise ValueError("Build image returned no installed package inventory")
            write_report(inventory_path, "\n".join(installed) + "\n")
            build_inputs["builderImageId"] = builder_id
            build_inputs["toolchainInventorySha256"] = hashlib.sha256(inventory_path.read_bytes()).hexdigest()
            records = [] if comparison or args.stock_tap_control else package_review.records(recipe, build_inputs)
            if args.stock_tap_control or records:
                if runtime or rules or assets or (recipe / f"ci/{target}/prepare-tests.sh").exists():
                    raise ValueError("Inherited TAP cannot cover runtime proof, applicability, assets or preparation")
                build_inputs["patchSetSha256"] = inherited_tap.patch_digest(recipe, policy, recipe_path)
            if args.stock_tap_control:
                stage(reports, "unverified distributor control only")
                capture_stock(["docker", "run", "--name", job, "--platform", platform_arg,
                               *isolated, *offline_resolver_config(temp), *mount(temp / "source", "/originals"),
                               *mount(script_dir / "stock-tap.sh", "/build.sh"), *identity_mounts, builder_id, *entry],
                              reports, build_inputs, dependencies)
                return
            write_report(reports / "build-inputs.json", json.dumps(build_inputs, indent=2) + "\n")
            if comparison:
                def execute(phase, destination):
                    container = job + "-" + phase
                    observed = Evidence(policy, {"format": "junit", "minimum": 1}, approvals=[])
                    if rules:
                        name = comparison["name"]
                        observed.harness = applicability.Harness([(name, rules["profiles"][name])],
                                                                rules["inventorySha256"])
                    try:
                        try:
                            run_recipe("docker", "run", "--name", container, "--platform", platform_arg,
                                *isolated, *offline_resolver_config(temp),
                                *mount(recipe, "/recipe"), *mount(args.policy.resolve(), "/policy.json"),
                                *mount(temp / "source", "/originals"),
                                *(mount(temp / "test-assets", "/test-assets") if assets else []),
                                *mount(script_dir / "fixture_data.py", "/fixture_data.py"),
                                *mount(platform / "verification/materialize-package.py", "/materialize-package.py"),
                                *mount(script_dir / "compare-source.sh", "/compare-source.sh"),
                                *identity_mounts, builder_id, "bash", "/unprivileged.sh", "bash",
                                "/compare-source.sh", target, phase, comparison["name"], evidence=observed)
                            observed.finish_phase()
                        finally:
                            export_file(container, "/reports/cases.tsv", destination, 8 * 1024 * 1024)
                    finally:
                        docker_cleanup("rm", "-f", container)

                case_matrix.run_pair(comparison, build_inputs, reports, execute, rules)
                return
            # Only the primary package build can opt in, from independently reviewed package records and measured inputs.
            evidence.inherited = inherited_tap.select(build_inputs, dependencies, records)
            stage(reports, "start build container")
            if runtime:
                for name, data in runtime_proof.source_documents(platform, recipe, policy, build_inputs).items():
                    write_report(reports / name, data)
            try:
                run_recipe("docker", "run", "--name", job, "--platform", platform_arg,
                    *isolated, *offline_resolver_config(temp),
                    *mount(recipe, "/recipe"), *source_mounts(args.policy.resolve(), reports, runtime),
                    *mount(temp / "source", "/originals"), *mount(script_dir / "build.sh", "/build.sh"),
                    *(mount(temp / "test-assets", "/test-assets") if assets else []),
                    *mount(script_dir / "fixture_data.py", "/fixture_data.py"),
                    *mount(script_dir / "upstream_tests.py", "/upstream_tests.py"),
                    *mount(platform / "verification/materialize-package.py", "/materialize-package.py"),
                    *identity_mounts, builder_id, *entry, target, evidence=evidence)
            finally:
                record_container_report(job, temp, reports, "stage", 128)
                record_container_report(job, temp, reports, "upstream-junit.xml", 2 * 1024 * 1024)
            if runtime:
                exported = temp / "materialized-source.json"
                export_file(job, "/reports/source.json", exported, 4 * 1024 * 1024)
                if exported.read_bytes() != (reports / "runtime-provenance.json").read_bytes():
                    raise ValueError("Materializer returned different source provenance")
            stage(reports, "upstream test evidence")
            result = evidence.verify(reports)
            if evidence.harness:
                result["nativeApplicability"] = evidence.harness.finish()
            stage(reports, "binary selection")
            selected = temp / "install"
            selected.mkdir()
            install_fallback = selected / "apt-fallback"
            install_fallback.mkdir()
            (install_fallback / ".keep").touch()
            build_index_cache = build_fallback / "index-cache"
            if build_index_cache.is_dir():
                shutil.copytree(build_index_cache, install_fallback / "index-cache", dirs_exist_ok=True)
                shutil.copyfile(build_fallback / "verified-index-mapping.tsv",
                                install_fallback / "verified-index-mapping.tsv")
            for binary in binaries:
                version = policy["version"].split(":")[-1]
                for arch in (profile["architecture"], "all"):
                    name = f"{binary}_{version}_{arch}.deb"
                    try:
                        export_file(job, f"/reports/debs/{name}", selected / name, 256 * 1024 * 1024)
                    except tarfile.ReadError:
                        continue
                if len(list(selected.glob(f"{binary}_*.deb"))) != 1:
                    raise ValueError(f"Expected exactly one output for {binary}")
            stage(reports, "source selection")
            source_repository = temp / "source-repository"
            source_directory = prepare_source_repository(job, source_repository, temp / "source", source_assets,
                                                        policy["source"], policy["version"])
            stage(reports, "sign test APT repository")
            run_recipe("docker", "run", "--name", signer, "--platform", platform_arg, *isolated,
                *mount(selected, "/candidate"), *mount(source_directory, "/candidate-source"),
                *mount(script_dir / "sign-test-repository.sh", "/sign-repository.sh"),
                image, "bash", "/sign-repository.sh")
            signed_metadata = ("InRelease", "Release", "Release.gpg", "archive-keyring.gpg")
            for filename in ("Packages", *signed_metadata, "signed-apt.txt"):
                export_file(signer, f"/repository/{filename}", selected / filename, 2 * 1024 * 1024)
                (selected / filename).chmod(0o644)
            export_file(signer, "/repository/Sources", source_repository / "Sources", 2 * 1024 * 1024)
            shutil.copyfile(selected / "signed-apt.txt", reports / "signed-apt.txt")
            for filename in signed_metadata:
                shutil.copyfile(selected / filename, source_repository / filename)
            for path in source_repository.iterdir():
                if path.is_file():
                    path.chmod(0o644)
            baseline_requests = ([f"{binary}={version}" for binary, version
                                  in policy["baselineBinaryVersions"].items()] if args.paired_scan else [])
            stage(reports, "clean install dependency preparation")
            shutil.copyfile(script_dir / "apt-retry.sh", selected / "apt-retry.sh")
            shutil.copyfile(script_dir / "install.Containerfile", temp / "Dockerfile")
            run_docker_build(("docker", "build", "--platform", platform_arg, "-t", install, *ca_args,
                "--build-arg", f"BASE_IMAGE={profile['baseImage']}",
                "--build-arg", f"APT_SOURCES_B64={pinned_apt_sources(apt_source_list(profile, include_sources=False))}",
                "--build-arg", f"SMOKE_DEPENDENCIES={' '.join(smoke_dependencies)}",
                "--build-arg", "CANDIDATE_REQUESTS=" + " ".join(f"{binary}={policy['version']}" for binary in binaries),
                "--build-arg", f"BASELINE_REQUESTS={' '.join(baseline_requests)}",
                "-f", str(temp / "Dockerfile"), str(selected)),
                profile, install_fallback, reports / "apt-fallback.json")
            stage(reports, "signed source retrieval")
            run_recipe("docker", "run", "--name", source_client, "--platform", platform_arg, *isolated,
                *mount(source_repository, "/candidate"),
                *mount(script_dir / "verify-test-source.sh", "/verify-test-source.sh"),
                *mount(script_dir / "verify-test-signatures.sh", "/verify-test-signatures.sh"),
                install, "bash", "/verify-test-source.sh", policy["source"], policy["version"])
            export_file(source_client, "/reports/source-retrieval.txt", reports / "source-retrieval.txt", 64 * 1024)
            export_file(source_client, "/reports/signature-verification.txt", reports / "signature-verification.txt", 4096)
            evidence.phase = "installed"
            evidence.suite = None
            stage(reports, "clean install")
            try:
                run_recipe("docker", "run", "--name", install, "--platform", platform_arg, *isolated,
                    *mount(selected, "/candidate"), *mount(recipe, "/recipe"),
                    *mount(script_dir / "smoke.sh", "/smoke.sh"),
                    *(mount(temp / "source", "/originals") if distro_test else []),
                    install,
                    "bash", "/smoke.sh", target, policy["version"],
                    " ".join(smoke_dependencies), *binaries, evidence=evidence)
                evidence.finish_phase()
                export_file(install, "/reports/installed-tests.txt", reports / "installed-tests.txt", 4096)
                if (reports / "installed-tests.txt").read_text() != f"{target} {policy['version']} smoke compatibility\n":
                    raise ValueError("Missing installed test evidence")
            finally:
                record_container_report(install, temp, reports, "stage", 128)
                record_container_report(install, temp, reports, "autopkgtest-summary.txt", 64 * 1024)
                record_container_report(install, temp, reports, "compatibility.txt", 4096)
            if distro_test:
                result["distroTests"] = distro_results(reports / "autopkgtest-summary.txt")
            if args.paired_scan:
                stage(reports, "paired vulnerability scans")
                run_recipe("docker", "run", "--name", baseline, "--platform", platform_arg, *isolated,
                    *runtime_args("baseline"),
                    *mount(script_dir / "installed-inventory.sh", "/installed-inventory.sh"),
                    install, "bash", "-ec",
                    'target=$1; shift; apt-get -o Acquire::Retries=0 -y install --no-install-recommends "$@"; '
                    'audit=$(dpkg --audit); test -z "$audit"; bash /installed-inventory.sh "$target"',
                    "baseline", target, *baseline_requests, *smoke_dependencies)
                collect_inventory(baseline, temp / "baseline", target)
                run_recipe("docker", "run", "--name", candidate_scan, "--platform", platform_arg,
                    *isolated, "--env", "INVENTORY_ONLY=1", *mount(selected, "/candidate"),
                    *runtime_args("candidate"),
                    *mount(script_dir / "smoke.sh", "/smoke.sh"),
                    *mount(script_dir / "installed-inventory.sh", "/installed-inventory.sh"),
                    install, "bash", "/smoke.sh", target, policy["version"],
                    " ".join(smoke_dependencies), *binaries)
                collect_inventory(candidate_scan, temp / "candidate", target)
                if runtime:
                    result["runtimeSha256"] = {}
                    for phase, container in (("baseline", baseline), ("candidate", candidate_scan)):
                        path = reports / f"runtime-{phase}.json"
                        export_file(container, "/reports/runtime.json", path, 64 * 1024)
                        result["runtimeSha256"][phase] = sha256(path)
                run(sys.executable, str(script_dir / "scan-pair.py"),
                    "--before", str(temp / "baseline"), "--after", str(temp / "candidate"),
                    "--reports", str(reports), "--policy", str(args.policy.resolve()))
            result.update(recipeCommit=build_inputs["recipeCommit"], toolingCommit=build_inputs["toolingCommit"],
                          smoke=True, compatibility=True, pairedScan=args.paired_scan,
                          distroHook=distro_test, approvedSkips=sorted(evidence.skips))
            if runtime:
                result["scanComparisonSha256"] = sha256(reports / "vulnerability-comparison.json")
            write_report(reports / "test-evidence.json", json.dumps(result, indent=2) + "\n")
            if runtime:
                runtime_proof.verify(reports, policy, platform, recipe)
        finally:
            docker_cleanup("rm", "-f", job, install, signer, baseline, candidate_scan, source_client)
            docker_cleanup("image", "rm", install, image)


if __name__ == "__main__":
    main()
