"""Recover failed Ubuntu Snapshot .deb fetches through hash-verified Canonical mirrors."""

import gzip
import hashlib
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen


SNAPSHOT_HOST = "snapshot.ubuntu.com"
ARCHIVE_BASES = (
    "https://archive.ubuntu.com/ubuntu/",
    "https://security.ubuntu.com/ubuntu/",
)
INDEX_MIRROR_BASES = (
    "https://archive.ubuntu.com/ubuntu/",
    "https://security.ubuntu.com/ubuntu/",
)
UBUNTU_ARCHIVE_FINGERPRINTS = {
    "790BC7277767219C42C86F933B4FE6ACC0B21F32",
    "F6ECB3762474EDA9D21B7022871920D1991BC93C",
}
DEFAULT_KEYRING = Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
TRANSIENT_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}
FAILED_FETCH = re.compile(
    r"Failed to fetch (?P<url>https://snapshot\.ubuntu\.com/[^\s'\"]+)[ \t]+(?P<reason>.*)", re.IGNORECASE
)
PACKAGE_URL = re.compile(r"https://[^\s]+\.deb")
INDEX_URL = re.compile(r"https://[^\s]+/dists/[^\s]+/Packages(?:\.(?:xz|gz))?")
# APT names the archive root here and prints the file URL only when it reports "Failed to fetch".
APT_PACKAGE_ERROR = re.compile(
    r"Err:\d+[ \t]+https://snapshot\.ubuntu\.com/\S+[ \t]+"
    r"(?P<suite>[a-z0-9][a-z0-9-]*)/(?P<component>[a-z0-9][a-z0-9-]*)[ \t]+\S+[ \t]+"
    r"(?P<package>\S+)[ \t]+(?P<architecture>\S+)[ \t]+(?P<version>\S+)"
)
TRANSIENT_ERROR = re.compile(
    r"\b5\d\d\b|timed?\s*out|could not connect|connection (?:reset|refused|failed)|"
    r"failed to connect|unable to connect|temporary failure (?:resolving|in name resolution)",
    re.IGNORECASE,
)


def _transient_failures(output, pattern):
    """Return exact Snapshot URLs whose own reported failure is transient."""
    urls = set()
    for match in FAILED_FETCH.finditer(output):
        url, parsed = match["url"], urlsplit(match["url"])
        if (pattern.fullmatch(url) and TRANSIENT_ERROR.search(match["reason"])
                and parsed.hostname == SNAPSHOT_HOST
                and not parsed.username and not parsed.password
                and not parsed.query and not parsed.fragment):
            urls.add(url)
    return sorted(urls)


def failed_snapshot_fetches(output):
    """Return only Ubuntu Snapshot .deb URLs on explicit transient fetch failures."""
    return _transient_failures(output, PACKAGE_URL)


def failed_snapshot_index_hints(output):
    """Map failed package URLs to the exact suite/component APT selected."""
    selected = {}
    for match in APT_PACKAGE_ERROR.finditer(output):
        name = f'{match["package"]}_{match["version"].split(":", 1)[-1]}_{match["architecture"]}.deb'
        selected.setdefault(name, set()).add((match["suite"], match["component"]))
    hints = {}
    for url in failed_snapshot_fetches(output):
        origins = selected.get(unquote(PurePosixPath(urlsplit(url).path).name), ())
        if len(origins) == 1:
            hints[url], = origins
    return hints


def failed_snapshot_indexes(output):
    """Return only explicitly failed pinned Snapshot binary Packages indexes."""
    return _transient_failures(output, INDEX_URL)


def iter_deb822(text):
    """Yield Debian control-format paragraphs, including folded fields."""
    fields = {}
    key = None
    for line in text.splitlines() + [""]:
        if not line:
            if fields:
                yield fields
                fields = {}
            key = None
        elif line.startswith((" ", "\t")) and key:
            fields[key] += "\n" + line[1:]
        elif ": " in line:
            key, value = line.split(": ", 1)
            fields[key] = value
        else:
            key = None


def _read_url(url, limit):
    request = Request(url, headers={"User-Agent": "GetPatched-APT-verifier/1"})
    with urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"Canonical returned HTTP {response.status} for an APT object")
        declared = response.headers.get("Content-Length")
        if declared and int(declared) > limit:
            raise RuntimeError("APT object exceeds the configured verification size limit")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise RuntimeError("APT object exceeds the configured verification size limit")
        if declared and len(data) != int(declared):
            raise RuntimeError("APT object length differs from its HTTP Content-Length")
        return data


def _read_url_retry(url, limit, attempts=3):
    """Retry transient transport and gateway failures without changing the URL."""
    last_error = None
    for attempt in range(attempts):
        try:
            return _read_url(url, limit)
        except HTTPError as error:
            if error.code not in TRANSIENT_HTTP_STATUS:
                error.close()
                raise
            error.close()
            last_error = error
        except URLError as error:
            if not isinstance(error.reason, OSError):
                raise
            last_error = error
        except (TimeoutError, ConnectionError, OSError) as error:
            last_error = error
        if attempt + 1 < attempts:
            time.sleep(0.25 * (attempt + 1))
    raise last_error


def _extract_cleartext(inrelease):
    """Extract cleartext from a clearsigned InRelease after gpgv has validated it."""
    text = inrelease.decode("utf-8", "strict").replace("\r\n", "\n")
    lines = text.split("\n")
    try:
        start = lines.index("") + 1
    except ValueError as error:
        raise RuntimeError("Ubuntu InRelease has no cleartext body") from error
    try:
        end = next(index for index in range(start, len(lines))
                   if lines[index] == "-----BEGIN PGP SIGNATURE-----")
    except StopIteration as error:
        raise RuntimeError("Ubuntu InRelease is not clearsigned") from error
    body = [line[2:] if line.startswith("- ") else line for line in lines[start:end]]
    return "\n".join(body) + "\n"


def _verify_inrelease(inrelease, keyring=DEFAULT_KEYRING):
    if not keyring.is_file() or keyring.stat().st_size == 0:
        raise RuntimeError("Ubuntu archive keyring is unavailable on the Actions runner")
    gpgv = shutil.which("gpgv")
    if not gpgv:
        raise RuntimeError("gpgv is required to verify Ubuntu Snapshot metadata")
    with tempfile.TemporaryDirectory(prefix="getpatched-ubuntu-release-") as temp:
        signed = Path(temp) / "InRelease"
        signed.write_bytes(inrelease)
        result = subprocess.run(
            [gpgv, "--status-fd", "1", "--keyring", str(keyring), str(signed)],
            capture_output=True, text=True, check=False,
        )
    if result.returncode != 0:
        raise RuntimeError("Ubuntu Snapshot InRelease signature verification failed")
    fingerprints = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "[GNUPG:]" and parts[1] == "VALIDSIG":
            fingerprints.add(parts[2].upper())
            fingerprints.update(
                value.upper() for value in parts[3:]
                if re.fullmatch(r"[A-Fa-f0-9]{40}", value)
            )
    trusted = fingerprints & UBUNTU_ARCHIVE_FINGERPRINTS
    if not trusted:
        raise RuntimeError("Ubuntu Snapshot InRelease was not signed by a pinned Ubuntu archive key")
    return _extract_cleartext(inrelease), sorted(trusted)[0]


def _release_sha256(release, relative_path):
    in_sha256 = False
    for line in release.splitlines():
        if line == "SHA256:":
            in_sha256 = True
            continue
        if in_sha256:
            if line and not line.startswith(" "):
                break
            fields = line.split()
            if len(fields) == 3 and fields[2] == relative_path:
                if not re.fullmatch(r"[a-fA-F0-9]{64}", fields[0]) or not fields[1].isdigit():
                    raise RuntimeError("Ubuntu Release contains an invalid Packages SHA256 record")
                return fields[0].lower(), int(fields[1])
    return None


def _checked_packages_index(snapshot_root, suite, component, architecture, release):
    prefix = f"{component}/binary-{architecture}/Packages"
    unavailable = []
    for suffix in (".xz", ".gz"):
        relative = prefix + suffix
        expected = _release_sha256(release, relative)
        if expected is None:
            continue
        digest, size = expected
        relative_url = f"dists/{suite}/{relative}"
        sources = [(f"{snapshot_root}/{relative_url}", "snapshot")]
        sources.extend((base + relative_url, "canonical-mirror") for base in INDEX_MIRROR_BASES)
        for url, source in sources:
            try:
                compressed = _read_url_retry(url, MAX_INDEX_BYTES)
            except HTTPError as error:
                if error.code in {404, 408, 429} or error.code >= 500:
                    error.close()
                    unavailable.append(f"{relative}@{urlsplit(url).hostname}:HTTP {error.code}")
                    continue
                error.close()
                raise RuntimeError("Ubuntu package index could not be retrieved") from error
            except (URLError, TimeoutError, OSError):
                unavailable.append(f"{relative}@{urlsplit(url).hostname}:unavailable")
                continue
            if len(compressed) != size or hashlib.sha256(compressed).hexdigest() != digest:
                unavailable.append(f"{relative}@{urlsplit(url).hostname}:signed-hash-mismatch")
                continue
            try:
                contents = lzma.decompress(compressed) if suffix == ".xz" else gzip.decompress(compressed)
                return contents.decode("utf-8", "strict"), digest, size, url, source, relative, compressed
            except (lzma.LZMAError, gzip.BadGzipFile, UnicodeDecodeError) as error:
                raise RuntimeError("Ubuntu Packages index matching signed metadata could not be decoded") from error
    detail = ", ".join(unavailable)
    raise RuntimeError(
        f"Signed Ubuntu Release has no retrievable {component}/{architecture} Packages index"
        + (f" ({detail})" if detail else "")
    )


def _source_records(profile, failed_url, index_hint=None):
    parsed_url = urlsplit(failed_url)
    path = unquote(parsed_url.path)
    package_path = None
    source_uri = None
    for source in profile.get("aptSources", []):
        if source.get("type") not in ("deb", "both"):
            continue
        parsed_source = urlsplit(source.get("uri", ""))
        if (parsed_source.scheme != "https" or parsed_source.hostname != SNAPSHOT_HOST
                or parsed_source.query or parsed_source.fragment):
            continue
        base_path = unquote(parsed_source.path)
        if not base_path.endswith("/"):
            base_path += "/"
        if parsed_url.hostname == SNAPSHOT_HOST and path.startswith(base_path):
            relative = path[len(base_path):]
            if relative.startswith("pool/") and relative.endswith(".deb") and ".." not in PurePosixPath(relative).parts:
                package_path = relative
                source_uri = parsed_source
                break
    if not package_path or not source_uri:
        raise RuntimeError("Failed APT URL is outside the configured pinned Ubuntu Snapshot source")
    timestamp = profile.get("archiveSnapshot")
    if (not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", timestamp)
            or f"/{timestamp}/" not in source_uri.path):
        raise RuntimeError("Ubuntu fallback requires the target's validated immutable snapshot timestamp")
    basename = PurePosixPath(package_path).name
    parts = basename[:-4].rsplit("_", 2) if basename.endswith(".deb") else []
    if len(parts) != 3 or parts[-1] not in {profile.get("architecture"), "all"}:
        raise RuntimeError("Failed APT URL does not name a package for the configured architecture")
    pool_parts = package_path.split("/")
    if len(pool_parts) < 4:
        raise RuntimeError("Failed APT URL does not contain a valid Ubuntu pool path")
    component = pool_parts[1]
    configured_suites = []
    for source in profile.get("aptSources", []):
        uri = urlsplit(source.get("uri", ""))
        if (source.get("type") in ("deb", "both") and uri.hostname == SNAPSHOT_HOST
                and unquote(uri.path).rstrip("/") == unquote(source_uri.path).rstrip("/")):
            if component in source.get("components", []):
                configured_suites.extend(source.get("suites", []))
    if index_hint:
        suite, hinted_component = index_hint
        if (hinted_component != component or suite not in configured_suites
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", suite)):
            raise RuntimeError("APT failure suite/component is outside the configured Ubuntu Snapshot target")
        configured_suites = [suite]
    if not configured_suites:
        raise RuntimeError("Ubuntu Snapshot package component is not configured for this target")
    return package_path, component, sorted(set(configured_suites)), profile["architecture"]


def _find_signed_package(failed_url, profile, keyring=DEFAULT_KEYRING, index_hint=None):
    package_path, component, suites, architecture = _source_records(profile, failed_url, index_hint)
    parsed = urlsplit(failed_url)
    snapshot_root = f"{parsed.scheme}://{parsed.netloc}"
    source_uri = next(
        urlsplit(source["uri"]) for source in profile["aptSources"]
        if source.get("type") in ("deb", "both")
        and urlsplit(source.get("uri", "")).hostname == SNAPSHOT_HOST
        and unquote(urlsplit(source["uri"]).path).rstrip("/")
        == unquote(parsed.path).split("/pool/", 1)[0].rstrip("/")
    )
    snapshot_root += source_uri.path.rstrip("/")
    matches = []
    release_cache = {}
    for suite in suites:
        if suite not in release_cache:
            inrelease_url = f"{snapshot_root}/dists/{suite}/InRelease"
            inrelease = _read_url_retry(inrelease_url, MAX_INDEX_BYTES)
            release, signer = _verify_inrelease(inrelease, keyring)
            release_cache[suite] = (release, signer, hashlib.sha256(inrelease).hexdigest())
        release, signer, inrelease_digest = release_cache[suite]
        packages, packages_digest, _, packages_url, packages_source, _, _ = _checked_packages_index(
            snapshot_root, suite, component, architecture, release
        )
        for record in iter_deb822(packages):
            if (unquote(record.get("Filename", "")) == package_path
                    and record.get("Architecture") in {architecture, "all"}
                    and record.get("Package") and record.get("Version")
                    and re.fullmatch(r"[a-fA-F0-9]{64}", record.get("SHA256", ""))
                    and record.get("Size", "").isdigit()):
                matches.append({
                    "suite": suite,
                    "component": component,
                    "package": record["Package"],
                    "version": record["Version"],
                    "architecture": record["Architecture"],
                    "filename": record["Filename"],
                    "sha256": record["SHA256"].lower(),
                    "bytes": int(record["Size"]),
                    "snapshotInRelease": inrelease_url,
                    "snapshotInReleaseSha256": inrelease_digest,
                    "packagesIndex": packages_url,
                    "packagesIndexSha256": packages_digest,
                    "snapshotPackagesIndexUrl": (
                        f"{snapshot_root}/dists/{suite}/{component}/binary-{architecture}/Packages"
                        + packages_url.rsplit("Packages", 1)[1]
                    ),
                    "packagesIndexSource": packages_source,
                    "ubuntuArchiveSigner": signer,
                })
    if not matches:
        raise RuntimeError("Failed Ubuntu package is absent from the signed pinned Snapshot indexes")
    identity = {(item["package"], item["version"], item["architecture"], item["sha256"], item["bytes"])
                for item in matches}
    if len(identity) != 1:
        raise RuntimeError("Pinned Ubuntu Snapshot indexes disagree about the failed package bytes")
    return matches[0]


def _download_archive_package(record, destination):
    relative = record["filename"]
    if not relative.startswith("pool/") or ".." in PurePosixPath(relative).parts:
        raise RuntimeError("Signed Ubuntu package filename is not a safe pool path")
    encoded_path = quote(relative, safe="/%:+~._-@")
    errors = []
    for base in ARCHIVE_BASES:
        url = base + encoded_path
        try:
            data = _read_url(url, min(MAX_PACKAGE_BYTES, MAX_TOTAL_BYTES))
        except HTTPError as error:
            error.close()
            if error.code == 404:
                errors.append(f"{urlsplit(url).hostname}:404")
                continue
            errors.append(f"{urlsplit(url).hostname}:HTTP {error.code}")
            continue
        except (URLError, TimeoutError, OSError):
            errors.append(f"{urlsplit(url).hostname}:unavailable")
            continue
        digest = hashlib.sha256(data).hexdigest()
        if len(data) != record["bytes"] or digest != record["sha256"]:
            raise RuntimeError("Canonical archive package does not match signed Snapshot size and SHA256")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".apt-fallback-", dir=destination.parent,
                                         delete=False) as temporary:
            temporary.write(data)
            temporary_path = Path(temporary.name)
        os.chmod(temporary_path, 0o644)
        if destination.exists():
            if (destination.stat().st_size != len(data)
                    or hashlib.sha256(destination.read_bytes()).hexdigest() != digest):
                temporary_path.unlink(missing_ok=True)
                raise RuntimeError("Existing APT fallback cache entry has different bytes")
            temporary_path.unlink(missing_ok=True)
        else:
            os.replace(temporary_path, destination)
        return url
    raise RuntimeError("No official Canonical Ubuntu archive served the signed package object: "
                       + ", ".join(errors))


def download_verified_fallbacks(urls, profile, destination, report_path,
                                keyring=DEFAULT_KEYRING, index_hints=None):
    """Stage failed package files only after signed-index and byte-hash checks."""
    if profile.get("distribution") != "Ubuntu":
        raise RuntimeError("Ubuntu Snapshot fallback is restricted to Ubuntu targets")
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    report_path = Path(report_path)
    report = {"schemaVersion": 1, "verifiedPackages": [], "verifiedIndexes": []}
    if report_path.exists():
        report = json.loads(report_path.read_text())
    report.setdefault("verifiedIndexes", [])
    known_records = {item["snapshotPackageUrl"]: item for item in report["verifiedPackages"]}
    verified = []
    total_bytes = sum(item["bytes"] for item in report["verifiedPackages"])
    for url in sorted(set(urls)):
        if url in known_records:
            record = known_records[url]
        else:
            record = _find_signed_package(url, profile, keyring, (index_hints or {}).get(url))
            if total_bytes + record["bytes"] > MAX_TOTAL_BYTES:
                raise RuntimeError("Ubuntu Snapshot fallback exceeds the configured total size limit")
        # Pool names omit the epoch. APT looks for its own escaped cache name.
        cache_path = destination / "{}_{}_{}.deb".format(
            *(quote(record[field], safe="+~.-") for field in ("package", "version", "architecture"))).replace("%3A", "%3a")
        if cache_path.is_file():
            if (cache_path.stat().st_size != record["bytes"]
                    or hashlib.sha256(cache_path.read_bytes()).hexdigest() != record["sha256"]):
                raise RuntimeError("Existing APT fallback cache entry has different bytes")
            fallback_url = record["canonicalFallbackUrl"]
        else:
            fallback_url = _download_archive_package(record, cache_path)
        record.update({
            "snapshotPackageUrl": url,
            "canonicalFallbackUrl": fallback_url,
            "verified": True,
        })
        if url not in known_records:
            report["verifiedPackages"].append(record)
            total_bytes += record["bytes"]
            known_records[url] = record
        verified.append(url)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return verified


def _snapshot_index_coordinates(url, profile):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != SNAPSHOT_HOST
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise RuntimeError("Failed APT index URL is outside the configured pinned Ubuntu Snapshot source")
    path = unquote(parsed.path)
    for source in profile.get("aptSources", []):
        source_uri = urlsplit(source.get("uri", ""))
        if (source.get("type") not in ("deb", "both") or source_uri.hostname != SNAPSHOT_HOST
                or source_uri.query or source_uri.fragment or source_uri.username or source_uri.password):
            continue
        base_path = unquote(source_uri.path)
        if not base_path.endswith("/"):
            base_path += "/"
        if not path.startswith(base_path):
            continue
        relative = path[len(base_path):].split("/")
        if (len(relative) != 5 or relative[0] != "dists" or relative[4] not in
                {"Packages", "Packages.xz", "Packages.gz"}):
            continue
        suite, component = relative[1], relative[2]
        architecture_match = re.fullmatch(r"binary-([a-z0-9][a-z0-9-]*)", relative[3])
        if not architecture_match:
            continue
        architecture = architecture_match.group(1)
        if (suite not in source.get("suites", []) or component not in source.get("components", [])
                or architecture != profile.get("architecture")
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", suite)):
            continue
        timestamp = profile.get("archiveSnapshot")
        if (not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", timestamp)
                or f"/{timestamp}/" not in base_path):
            raise RuntimeError("Ubuntu index fallback requires the target's validated immutable snapshot timestamp")
        root = f"{source_uri.scheme}://{source_uri.netloc}{source_uri.path.rstrip('/')}"
        return root, suite, component, architecture, source_uri
    raise RuntimeError("Failed APT index URL is outside the configured Ubuntu Snapshot target")


def _cached_index_is_current(record, cache_dir):
    """Require both files, and the exact InRelease that authenticated this index."""
    def matches(name, digest):
        path = cache_dir / name if name else None
        return bool(path and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest)
    return (matches(record.get("packagesListCacheFilename"), record.get("packagesListCacheSha256"))
            and matches(record.get("inReleaseListCacheFilename"), record.get("snapshotInReleaseSha256")))


def recover_verified_snapshot_indexes(urls, profile, destination, report_path,
                                      keyring=DEFAULT_KEYRING):
    """Cache failed binary indexes only after checking their signed snapshot hashes."""
    if profile.get("distribution") != "Ubuntu":
        raise RuntimeError("Ubuntu Snapshot index fallback is restricted to Ubuntu targets")
    destination = Path(destination)
    cache_dir = destination / "index-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    report_path = Path(report_path)
    report = {"schemaVersion": 1, "verifiedPackages": [], "verifiedIndexes": []}
    if report_path.exists():
        report = json.loads(report_path.read_text())
    report.setdefault("verifiedPackages", [])
    report.setdefault("verifiedIndexes", [])
    known = {item["failedSnapshotIndexUrl"]: item for item in report["verifiedIndexes"]}
    requested = sorted(set(urls))
    for url in requested:
        if url in known and _cached_index_is_current(known[url], cache_dir):
            continue
        snapshot_root, suite, component, architecture, source_uri = _snapshot_index_coordinates(url, profile)
        inrelease_url = f"{snapshot_root}/dists/{suite}/InRelease"
        inrelease = _read_url(inrelease_url, MAX_INDEX_BYTES)
        release, signer = _verify_inrelease(inrelease, keyring)
        contents, digest, size, packages_url, source, relative, compressed = _checked_packages_index(
            snapshot_root, suite, component, architecture, release
        )
        dists = f'{source_uri.netloc}/{unquote(source_uri.path).strip("/")}/dists/{suite}/'
        cache_name = f"{dists}{component}/binary-{architecture}/Packages".replace("/", "_")
        inrelease_name = f"{dists}InRelease".replace("/", "_")
        payload = contents.encode("utf-8")
        for name, data in ((cache_name, payload), (inrelease_name, inrelease)):
            (cache_dir / name).write_bytes(data)
            os.chmod(cache_dir / name, 0o644)
        record = {
            "failedSnapshotIndexUrl": url,
            "snapshotInRelease": inrelease_url,
            "snapshotInReleaseSha256": hashlib.sha256(inrelease).hexdigest(),
            "inReleaseListCacheFilename": inrelease_name,
            "snapshotPackagesIndexUrl": f"{snapshot_root}/dists/{suite}/{relative}",
            "packagesIndex": packages_url,
            "packagesIndexSha256": digest,
            "packagesIndexBytes": size,
            "packagesIndexSource": source,
            "ubuntuArchiveSigner": signer,
            "packagesListCacheFilename": cache_name,
            "packagesListCacheSha256": hashlib.sha256(payload).hexdigest(),
            "packagesListCacheBytes": len(payload),
            "verified": True,
        }
        if url in known:
            report["verifiedIndexes"].remove(known[url])
        report["verifiedIndexes"].append(record)
        known[url] = record
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    # Keep earlier recoveries. Another index can fail on the next attempt.
    # APT fetches an index itself when its InRelease was replaced or its files are missing.
    rows = {}
    for record in report["verifiedIndexes"]:
        if not _cached_index_is_current(record, cache_dir):
            continue
        rows[record["failedSnapshotIndexUrl"]] = (
            record["packagesListCacheFilename"], record["packagesListCacheSha256"])
        rows[record["snapshotInRelease"]] = (
            record["inReleaseListCacheFilename"], record["snapshotInReleaseSha256"])
    map_path = destination / "verified-index-mapping.tsv"
    map_path.write_text("".join(
        f"{url}\t{name}\t{digest}\n" for url, (name, digest) in sorted(rows.items())
    ))
    os.chmod(map_path, 0o644)
    return requested


def run_docker_build(command, profile, fallback_dir, report_path):
    """Retry Docker builds only after verifying failed Ubuntu indexes and .deb objects."""
    fallback_dir = Path(fallback_dir)
    fallback_dir.mkdir(parents=True, exist_ok=True)
    placeholder = fallback_dir / ".keep"
    placeholder.touch(exist_ok=True)
    for attempt in range(3):
        output = []
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace", bufsize=1)
        try:
            for line in process.stdout:
                output.append(line)
                print(line, end="", flush=True)
            returncode = process.wait()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        if returncode == 0:
            return
        output_text = "".join(output)
        urls = failed_snapshot_fetches(output_text)
        index_urls = failed_snapshot_indexes(output_text)
        if (not urls and not index_urls) or profile.get("distribution") != "Ubuntu":
            raise RuntimeError("Docker build failed without a recoverable Ubuntu Snapshot package fetch")
        if index_urls:
            recover_verified_snapshot_indexes(index_urls, profile, fallback_dir, report_path)
        if urls:
            download_verified_fallbacks(
                urls, profile, fallback_dir, report_path,
                index_hints=failed_snapshot_index_hints(output_text),
            )
        if attempt == 2:
            raise RuntimeError("Docker build still failed after bounded Ubuntu Snapshot recovery")
