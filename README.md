# actions

[![advertisement](https://ads.servead.net/i/9ea207cf-c752-482f-aee1-b0f7eb681465.svg)](https://ads.servead.net/c/9ea207cf-c752-482f-aee1-b0f7eb681465)

Package CI builds the recipe's pinned distributor source with its selected patches
and distro build tests enabled, then installs the exact binaries in a clean target
environment. It also retrieves the complete matching source package in a separate
clean client through the signed test repository and checks each downloaded file
against the build output. The clean client verifies both APT signature formats
against the disposable archive keyring with the base system verifier. It
compares the authenticated Release bytes. It downloads the source using detached APT metadata with no InRelease
available. The required build evidence includes the signature result and source
hashes.
Temporary signing keys and package files stay in the disposable build.
Package-specific hooks live in the recipe repository.

Debian targets can pin Package CI archives in `ci/<target>/archive-snapshots.json`.
Pin both `debian` and `debian-security` to exact archive import timestamps
in that JSON object.
Choose signed snapshots containing the exact vendor binaries for the pinned
source version. Package CI uses those snapshots during build, install, and
paired scanning. Their `build-inputs.json` uses schema version 2 and records
the two imports in `archiveSnapshots`. Other records continue to use schema
version 1 with `archiveSnapshot`. The base image and repository scopes come
from the Platform profile. These pins apply to Package CI. Production builds
continue to use the archive snapshots in Platform's release policy. Scheduled
drift checks still read the live Debian indexes.

Ubuntu Snapshot package-object recovery
----------------------------------------

If an Ubuntu Snapshot `.deb` request fails with a transient HTTP or transport
error, Package CI may retry the Docker build after fetching that exact object
from Canonical's Ubuntu archive endpoints. The recovery path verifies the
configured snapshot timestamp, the Ubuntu archive signature on `InRelease`, the
`Packages` index SHA256 and size recorded by that signed Release, and the
selected package's SHA256 and size from that verified index. Only then is the
archive copied into APT's package cache. A failed `Packages` index follows the
same checks and is seeded with its signed `InRelease` before APT updates again. Index/signature failures, unsupported
hosts, unavailable objects, and any digest or size mismatch stop the build.

The optional `apt-fallback.json` job artifact records each recovered package,
the signed Snapshot metadata used, and the Canonical URL that served identical
bytes. The fallback changes package transport only; target versions, source
pins, APT signature checks, build and test gates, and publication permissions
remain unchanged.

## Additional upstream suites

Configure `ci/<target>/upstream-tests.json` for bounded commands with automatic
JUnit reporting, or keep an existing `upstream.sh` hook. Configuring both fails.
Commands run from the patched source root, after the native build, inside the
same isolated container with no network or credentials. Add required distro
packages in `ci/<target>/dependencies.txt`.

```json
{
  "schemaVersion": 1,
  "suites": [
    {
      "name": "upstream unit tests",
      "command": ["make", "-C", "build/tests", "check"],
      "timeoutSeconds": 600,
      "env": {"LC_ALL": "C.UTF-8"}
    }
  ]
}
```

Every configured suite runs and must exit successfully. A timeout, missing
command, invalid configuration, or nonzero exit fails Package CI. JUnit records
one case per suite command, not one case per upstream assertion; suite commands
must enforce that their intended tests actually execute. Native harness output
stays in the job log. The workflow uploads `upstream-junit.xml` even on test
failure. Existing shell hooks can emit richer per-test JUnit at that same path.
An absent additional suite is reported as unconfigured, never as a test pass.
Suite commands run sequentially and must wait for their own child processes;
they must not start persistent background services.

## Pinned external test data

Use `ci/<target>/test-assets.json` when an upstream suite needs a corpus omitted
from the distro source. Each asset needs a unique plain `name`, HTTPS `url`,
exact `bytes`, and lowercase `sha256`; the document uses `schemaVersion: 1` and
an `assets` array. Downloads allow `download.gnome.org`, `gitlab.freedesktop.org`
and original source tarballs in the Debian main pool at `deb.debian.org`.
Every redirect is checked. The limit is eight assets
and 512 MiB combined per target. New origins require shared-tooling review.

The runner downloads and verifies each complete file before starting the build.
It never extracts archives on the host. Verified files are mounted read-only at
`/test-assets/<name>` in the existing offline container. Recipe suite commands
extract the required data into a writable build directory and must check that the expected tests
actually execute. A download or checksum failure fails CI with its own stage.
The uploaded `test-assets.json` report records the verified pins; it does not
claim that a suite ran or passed.

For a package that supports unprivileged builds, put the single line `gpbuild`
in `ci/<target>/build-user.txt` to run Package CI source packaging, distribution
tests and extra upstream hooks as a dedicated user inside the offline container.
This is useful for test harnesses that refuse to run as root. The build-input
report records this choice. Omitting the file keeps the default root builder.
The clean APT installation runs in a separate container. This option applies
to package CI only. Confirm matching support before onboarding a release target.

For a distribution build that expects a sibling `test/unittestcases` directory,
name the pinned gzip tarball `test-data.tar.gz`. Before the distribution tests,
the offline builder copies regular files below `<root>/unittestcases/` and
the sibling `<root>/tests/*.pdf` font fixtures into `/build/test/`, preserving
both subdirectories. Symlinks, unsafe paths and duplicate output files
fail the build. The archive is limited to 4,096 entries and 64 MiB uncompressed.
The source package is built before staging test data. The build-input report
retains the pins. Other asset names remain available under `/test-assets`.

## Required test evidence

Each target needs nonempty `smoke.sh` and `compatibility.sh` hooks under
`ci/<target>/`. Run the installed application on ordinary input and separately
verify a dependent program, API or file format. Both run in the clean client.
The client rechecks exact versions and dpkg health after each hook. Keep
`paired_scan: true` on builds. A drift run supplies no build evidence.

Select one upstream evidence source per target, including CI baselines.

* `native-tests.json` can use `{"format":"ctest","minimum":1}` when the distro
  already runs the upstream tests. Other supported formats are `automake`
  and `openssh`. Set the minimum from the reviewed build log. Counts
  refer to CTest entries, Automake passes, or OpenSSH unit assertions.
* `upstream-tests.json` runs the declared commands after the distro build.
  Each must check its own case count or assertions. JUnit counts commands.
  Mark preparation commands with `setup: true`. Every other command must emit
  a recognized passing harness summary. At least one test command is required.
* `upstream.sh` must produce a nonempty `/reports/upstream-junit.xml` with
  consistent test counts and no errors, failures, disabled or skipped cases.

The workflow checks recognized failure and skip summaries in build and installed
output even when an upstream harness exits zero. Log formats differ. Verify the
parser against the package's real logs and add a focused test before adopting
another harness. Use package-specific assertions for omissions it cannot detect.
Never suppress a failed test. For a genuine native skip, document the exact
case, reason and alternative coverage in a shared Actions PR. Independent
approval is required before merging a record in `scripts/approved-skips.json`
with `source`, `targetId`, exact candidate `version`, `lineSha256` of the
trimmed output line without its newline or ANSI color codes, `phase` (build),
`suite` (the upstream command name or `native` for the distribution build), `reason`, `review`
(the PR URL) and an ISO `expires` date. No exceptions ship by default.
Under that rule only a single named SKIP line in a named suite can be approved. Repeats,
unreconciled aggregate skips, ignored failures and JUnit skips always fail.

A record with a `file` field instead approves one native Perl TAP skip
`ok <N> # skip <reason>`, with a positive ASCII number, nonempty reason and no
description, `#`, backslash or second `skip`/`todo` directive. It applies only to the
distribution build's `native` suite in the build phase, never after an upstream command starts,
and only inside the current verbose Test::Harness header for that exact `t/` file,
such as `t/01basics.t ........`. Every other record field is checked as above,
and `lineSha256` uses the same normalized line. Once a plan or numbered assertion
follows the header, diagnostics and blank lines keep the context. If diagnostics
come first, a positive plan or a non-skipped first assertion must precede the skip.
The builder emits `GP-NATIVE-BEGIN` immediately before `dpkg-buildpackage` and
`GP-NATIVE-END` after the distribution build, before additional
upstream hooks. The context also ends at any other or invalid
harness header, the bare `ok`/`not ok` file result, `skipped:`, `Dubious`, `Failed`
or summary lines, and at suite, phase and preparation boundaries. Any change
of CTest stream number (including the prefix appearing or disappearing)
requires a fresh header. The prefix is removed before hashing.
Records without `file` never approve TAP lines. Records with `file` never
approve other skips. The same line in another file needs its own record. A
repeat in the same file fails. `approvedSkips` reports `<file>:<lineSha256>` for these records
and the plain digest for others. TODO, `not ok`, `1..0` skip-all and every other
skip form are still rejected. Review each record against the full build log and
the upstream reason for the skip.

Some native verbose Perl Test::Harness suites inherit upstream skips, `# skipped`
lines, file-level skips or `# TODO` failures in every build. For these, an
independently reviewed record in the package’s `ci/<target-id>/inherited-tap.json` can accept exactly the
exceptions from a stock control build. That build must use the same source
descriptor, toolchain inventory and test dependencies. The default is denial. Require independent human approval or a supervisor-attested independent
agent verdict for the exact package PR head and file. New, changed, missing or duplicated exceptions still fail. See
[INHERITED-TAP.md](INHERITED-TAP.md) for the record format, the
`scripts/inherited_tap.py` review helper and the review procedure.

The required artifact includes `test-evidence.json` and `installed-tests.txt`.
These describe package functionality. Platform separately tests security
regressions on installed baseline and candidate images before release.

### Installed consumer evidence

The Focal amd64 libpng profile runs the recipe’s pinned image round-trip program in
each offline inventory container. It uses the original Ubuntu packages in one
container and the signed test repository in the other. The collector records the
compiler, executable hash, package versions, architectures, archive hashes and the
library initialized by the dynamic loader. It checks the resolved file against the
owning package’s archive. This evidence covers that consumer process only.

For an independent check, verify the GitHub digest of the required build inputs
archive and unpack it into an empty reports directory. Check out the
reviewed tooling, platform and recipe revisions from the run. Regenerate the
policy with `recipe_ci.py` using the same target and repository, then run

```sh
python3 tooling/scripts/runtime_proof.py --platform platform --recipe recipe \
  --policy policy.json --reports reports
```

The verifier requires both consumer reports and matches them to the build inputs,
toolchain, signed APT manifest, scan inventories and test results. It also regenerates
`runtime-policy.json` and `runtime-provenance.json` with Platform's recipe loader
and checks the exact bytes supplied to the source builder. Compare retrieved source
and binary hashes across builds of the same recipe commit. The source archive
includes the commit, so a PR test merge and a branch push have distinct provenance.
The enrolled recipe must match the pinned Platform target. Coordinate changes to
the release serial or CVE scope with the corresponding Platform policy pin.
A recorded hash alone cannot authenticate a replacement archive. Review new profiles in
`scripts/runtime_evidence.py` and the required targets in `package-ci.yml`
against the signed distribution index, the ordinary
C consumer and the expected package layout. The first profile uses the
[Focal main amd64 index](https://snapshot.ubuntu.com/ubuntu/20261025T000000Z/dists/focal/main/binary-amd64/Packages.xz).
The compatibility dependencies must include a C compiler, libc headers and Python 3.
Targets without a profile keep their existing checks.

### Curl test applicability

The [reviewed inventory](scripts/curl-trixie.json) applies only to the exact Debian Trixie amd64 curl
source descriptor, candidate version and profile matrix. Keep its review and expiry current. Every other
target retains the default policy. For each profile review upstream feature prerequisites and the distro
configuration. Require every applicable ID to pass. Document the reason, alternative coverage or remaining
gap for each excluded ID. A server startup error, test failure or retry is never a feature exclusion.

The [parser](scripts/applicability.py) checks both distribution backends separately. It also checks each
baseline and patched profile against the same rules. Complete upstream ID lists, reasons, explicit passes,
totals and inventory hash must agree. Check the per-profile cases in `coverage.json` and the
`nativeApplicability` section of `test-evidence.json`. Exclusions remain visible and never count as passes.
These checks leave JUnit, installation, scans and Platform release requirements in force.

### Supplemental source comparisons

Add both `ci/<target>/test-matrix.json` and `ci/<target>/coverage.sh` to opt in.

```json
{"schemaVersion":1,"profiles":[{"name":"debug","features":["debug"],"minimum":100}]}
```

Declare 1–8 unique profiles per target, up to 32 per recipe. Feature labels document intended configuration.
The hook must check that the requested features are present. It receives the profile name and a new TSV path.
It runs once per phase as an unprivileged user in separate offline containers from the same builder image.
The working directory is the unpacked distro source, with recipe patches added only in the patched phase.
Write one tab-separated `case <ID>` line per expected test before execution. Then emit one `pass <ID>` or
`fail|skip|disabled|unavailable <ID> <reason-slug>` per test. Use short stable IDs and lower-case reason slugs.
By default every ID must pass both phases. Missing, duplicate, failed or changed IDs always block the job. A nonzero exit also fails.
Inspect the source-coverage artifact for the two inventories, outcomes, errors, build inputs and changed passes.
This adds a required CI check. It cannot replace native package tests, installed checks, scans or release evidence.
Drift checks query signed indexes only.

### Upstream tracking and retries

For all maintained recipes and CI baselines, start with the
[daily Platform maintenance queue](https://github.com/getpatched/platform/blob/main/docs/maintenance.md).
It checks public metadata and current Package CI outcomes. Keep authenticated
archive drift jobs and the pinned diagnostics below. An issue alone cannot
establish that a package needs a patch or authorize a release.

[Upstream watch](.github/workflows/upstream-watch.yml) runs Wednesdays at 07:41 UTC and on manual
dispatch from main. It checks public metadata for the Poppler fixture and signing change, the libpng
issue, curl's disabled list and Debian Trixie stable versions of the proxy, GnuTLS, GPG and Poppler tools.
These signals exclude updates and security pockets. Check those separately through signed-index drift. An unavailable or changed
signal fails the metadata job. Check the upstream JSON and review any new revision before updating pins.

Independent jobs retry the pinned Trixie Poppler build, Trixie curl build and source profiles.
Focal libpng remains on the metadata watch. The repeated diagnostic used an obsolete recipe
and cannot resolve the [installed baseline hold](https://github.com/getpatched/platform/blob/main/EVIDENCE.md#focal-libpng16).
On a changed signal, compare the affected inputs and review the hold in Platform before
requesting one new nonpublishing check. Do not retry unchanged evidence on a timer.
Failures stay visible. Diagnostic artifacts expire after 30 days.
No inputs come from the metadata feeds. Jobs use read-only repository permissions and cannot replace
a maintained-branch push or authorize publication. Update or retire pins through PR review as blockers change.

### Poppler test data on Trixie

Only the Trixie amd64 test archive may opt into `"fixtureAdjustment": "poppler-pgp-padding-v1"`.
[Debian bug 1105820](https://bugs.debian.org/1105820) describes the GPG incompatibility.
After source packaging, the offline extractor checks the original PDF digest, replaces only
the trailing private padding packet in its hex string with the same number of spaces, then
checks the output digest. The upstream signature packet and both signed byte ranges stay
identical. The original archive is read-only. Changed fixtures require another review.

### Isolated test tools

Targets with `build-user.txt` set to `gpbuild` can supply `prepare-tests.sh` next
to their test hooks. The offline build runs it as that unprivileged user with
one argument, `native`, `baseline` or `patched`. Only native builds package
sources, and they do so before this hook. Place test executables in
`/build/test-bin`. Refer to tools by absolute path in test harnesses.
Preparation leaves PATH unchanged. Its own test successes never qualify the package.
The hook runs in its own shell and must succeed. Never
install these helpers into the runtime packages or replace the distribution
libraries. Pin original test-tool source tarballs under the official Debian
main pool in `test-assets.json` with byte counts and SHA-256 digests.
