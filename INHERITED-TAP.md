# Inherited upstream TAP exceptions

Package CI rejects TAP skips and TODO failures by default. Some Perl distributions
skip a few upstream tests in every build, or mark them TODO, whether or not GetPatched
changes anything. This policy lets a reviewer accept exactly those inherited exceptions
for one candidate build. The reviewer compares them with a stock control build of the
same distributor source that ran with the same toolchain and test dependencies.
[`scripts/inherited_tap.py`](scripts/inherited_tap.py) implements the policy.
Records live in the package repository in `ci/<target-id>/inherited-tap.json`.
Use a JSON array, normally one record for the current candidate. An absent file or an
empty list grants nothing. Keep private control bundles out of Git.

## Trust boundary

* Pinned Actions reads the target's regular file and validates each matching record.
  It queries the public GitHub API outside the container without credentials. A
  missing review, rate limit or unavailable API blocks acceptance. Local stock
  capture skips this lookup and cannot issue package evidence.
* Use a package PR from the same repository to main. The preparer must be its author.
  Before merge, only that PR's current head can use the record. After merge the
  same record can be reused for identical inputs. The changed file must match
  byte for byte, including all records. Keep it within the first 100 changed files,
  below 100 reviews and at most 4 MiB. Replace superseded records together.
* The named independent human must have GitHub OWNER or MEMBER association and
  an effective APPROVED review of the final head before merge. Reapprove after
  changes. Rerun Package CI after review. Reviewing the PR does not trigger a
  new build by itself. GitHub verifies account activity. Maintainers still verify
  the person's independence and stock evidence.
* A record opts in only the build whose `source`, `targetId` and `candidateVersion` it
  names. Every other field of `context` must then match the measured build inputs
  exactly, or the build fails. Those fields are `architecture`, `baselineVersion`,
  `baseImage`, `archiveSnapshot` or `archiveSnapshots`, `toolchainInventorySha256`
  (measured from the builder image), `sourceDescriptorSha256` (the pinned `.dsc`),
  `buildUser` and the sorted `testDependencies` from `dependencies.txt`. Two records
  for one build also fail. The Platform commit and the SHA-256 digest of the ordered
  security and build patch groups must match too. Each entry binds its ID, filename
  and verified file hash. A tooling-only workflow repin preserves this identity.
* Only `build_ci.py` enables the checker. It does this for the primary package build,
  after the toolchain is measured. Source comparisons, preparation hooks, additional
  upstream suites, installed tests, runtime-proof targets, paired scans and release
  evidence never use it. All their existing gates still apply.
* The checker sees only output between `GP-NATIVE-BEGIN`, printed immediately before
  `dpkg-buildpackage`, and the existing `GP-NATIVE-END`. Each marker must appear exactly
  once, in order, on a line of its own. A missing, repeated, prefixed or out-of-order
  marker rejects the build. So does preparation output inside the section.
* Humans make the decision. Tooling cannot establish where a stock log came from or
  that the reviewer is independent. The owner checks both during PR review, as
  described below.

## What can be accepted

Within one complete, successful verbose Test::Harness run (`make test TEST_VERBOSE=1`),
only these unindented lines can be accepted. The reason must be nonempty and contain
no `#`, backslash or second `skip`/`todo` word:

| class | exact form | where |
| --- | --- | --- |
| `skip` | `ok N # skip reason` | inside an established file |
| `skipped` | `ok N # skipped reason` | inside an established file |
| `todo` | `not ok N - description # TODO reason` | inside an established file |
| `file-skip` | `t/name.t .... skipped: reason` | as the file's own header line |

A file is established after its `t/*.t` header once a positive plan or an ordinary
numbered result has appeared. Diagnostics may come first. Require one positive
plan at the start or end and consecutive assertions from 1 through that plan.
Indented lines (subtests and preambles), CTest stream prefixes, header-like lines and
stray results never carry exceptions. Each run must end with `All tests successful.`,
then `Files=…, Tests=…` agreeing with the files and top-level results in the log, then
`Result: PASS`. Each non-skipped file must end with `ok` (optionally with timing).

Each exception is identified by its run, exact file, class and the SHA-256 of the
trimmed line with ANSI colour removed. Reject exception lines containing a Unicode
replacement character because invalid UTF-8 can lose its identity during decoding.
The candidate's multiset of exceptions must
equal the reviewed inventory. Any new, changed (including a changed reason or
number), duplicated or missing exception rejects the build. So does a stock file
that is missing, changes result or has fewer results than in the stock build. Extra
passing tests and files are allowed. Ordinary failures, bailouts, `Dubious`, unexpected
TODO passes, `1..0` skip-all plans and every other skip form still fail through the
standard parser. There are no count-only or wildcard exceptions.

Accepted lines appear in `test-evidence.json` as
`approvedSkips` entries `inherited:<run>:<file>:<class>:<lineSha256>:<occurrence>`. The
`inheritedTap` object records the context, reason, review URL, preparer, reviewer,
dates, `controlLogSha256`, `inventorySha256`, `recordSha256` and the accepted list.
Legacy `approved-skips.json` records still apply to builds that have not opted in.
For an opted-in build, the inventory decides every line in the four forms above.

## Record

```json
{
  "schemaVersion": 1,
  "context": {"source": "<source>", "targetId": "<target>", "architecture": "<arch>",
              "baselineVersion": "<base>", "candidateVersion": "<candidate>",
              "baseImage": "<pinned image>", "archiveSnapshot": "<timestamp>",
              "toolchainInventorySha256": "<sha256>", "sourceDescriptorSha256": "<sha256>",
              "platformCommit": "<commit>", "patchSetSha256": "<sha256>",
              "buildUser": "root", "testDependencies": ["<package>"]},
  "reason": "Why each inherited exception is acceptable and what covers it instead",
  "review": "https://github.com/getpatched/packaging-<source>/pull/<n>",
  "preparedBy": "<login>", "reviewedBy": "<different login>",
  "reviewed": "YYYY-MM-DD", "expires": "YYYY-MM-DD",
  "controlLogSha256": "<sha256 of the raw stock log>",
  "inventory": {"runs": [{"files": {}, "exceptions": []}]},
  "inventorySha256": "<sha256 of the canonical inventory>"
}
```

`review` is the package PR that adds the record. `reviewed` must not be in the future.
`expires` must not have passed and is at most 90 days after `reviewed`. The inventory
lists every file of each stock run with its result and result count. It also lists every
exception with its count. It must contain at least one exception and must match
`inventorySha256`.

## Preparing a record

Use a clean Linux build host with Docker and the same prerequisites as Package CI.
Check out the trusted Actions base as `tooling`, the Platform commit pinned in
its Package CI workflow as `platform`, and the exact candidate recipe commit as
`recipe`. Record all three commit IDs. Set `REPOSITORY` to the canonical
`getpatched/packaging-…` name and `TARGET` to the target ID. Work in a new private
directory. Do not use a candidate build log as the stock control.

```sh
set -eu
umask 077
rtk proxy python3 tooling/scripts/recipe_ci.py --platform platform --recipe recipe \
  --repository "$REPOSITORY" --target "$TARGET" > policy.json
rtk proxy python3 tooling/scripts/build_ci.py --platform platform --recipe recipe \
  --policy policy.json --reports stock --stock-tap-control
rtk proxy python3 tooling/scripts/inherited_tap.py derive stock > pending.json
```

This local command resolves the same descriptor, builder, account and test dependencies
as the candidate. The offline container mounts only the distributor source and trusted
build helpers. It runs `dpkg-buildpackage` with no GetPatched patches or recipe
hooks. The candidate version in the inputs identifies the intended comparison.
It does not describe the unmodified stock binaries. Preparation hooks, fixture assets,
applicability rules, paired scans, source comparisons and runtime-proof targets are
unsupported. Use a fresh output directory for each attempt.

The stock command stops before package verification, installation or signing.
It never writes `test-evidence.json` or uploads anything. Only a successful exit
creates `stock-control.json` alongside `stock.log` and `build-toolchain.tsv`.
Keep these three files together as unverified review evidence. The helper checks
the log and toolchain hashes, parses the native section, and writes the exception
lines to stderr. Keep the raw bundle available to reviewers through an approved
private channel. Do not commit logs or secrets. A missing bundle, failed control,
incomplete plan or ambiguous comparison blocks the request.

Fill in `reason` and `preparedBy` in the generated object. Add it to the policy list
in the target file on the package PR. Set `review` to that PR URL. Identify the input
commits and candidate run, explain the upstream reason for each exception and
its alternative coverage. Empty review fields keep this record invalid.

## Independent review

The reviewer must be a different person from the preparer and must not have authored
the candidate patch. The maintainer verifies the actual GitHub review and identities.
Names in JSON alone cannot prove approval.

1. Inspect the input commits and descriptor pins, compare the captured inputs with
   the candidate, and repeat the commands above from clean checkouts. Compare
   `context`, `inventory` and `inventorySha256` with the proposed record. Also derive
   from the original bundle to compare `controlLogSha256`. Independent runs can have
   different timestamps and raw hashes. Reject any unexplained difference.
2. Read every exception against upstream source and distributor packaging. Reject
   any that the patch could have caused or that hide a regression.
3. After the comparison, record the independent reviewer's login in `reviewedBy`,
   today's date in `reviewed`, and an expiry at most 90 days later. The reviewer
   checks the final PR head against the **original** stock directory with
   `rtk proxy python3 tooling/scripts/inherited_tap.py verify stock --policy review/ci/$TARGET/inherited-tap.json`
   where `review` is a clean checkout of that PR head. This final check requires
   complete review fields, exact inputs, the original raw hash and inventory.
4. Require the independent reviewer's approval of that exact head on GitHub before
   merging. Recheck after changes. Use a reviewed Actions pin supporting local records and
   require full Package CI before merge. A control build can never substitute for those checks.

## Refresh and audit

A new candidate version, patch set, Platform commit, toolchain, snapshot, base image, dependency set or source
descriptor needs a new stock control, a new record and a new independent review.
Remove expired or superseded records in the same PR. Record history in Git, PR
reviews, `controlLogSha256` and `recordSha256` together form the audit trail. Use
these to tie any `test-evidence.json` back to the reviewed stock log.
