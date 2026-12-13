#!/usr/bin/env bash
# Supplemental runs never enter the binary selection or signing path.
set -euo pipefail
export LC_ALL=C.UTF-8
export USER="$(id -un)"
export LOGNAME="$USER"
export DEB_BUILD_OPTIONS='check parallel=1'
test "$(id -u)" -ne 0
descriptors=(/originals/*.dsc)
test "${#descriptors[@]}" -eq 1
dpkg-source -x "${descriptors[0]}" /build/source
cp /originals/*.orig*.tar.* /build/
cd /build/source
case "$2" in
  baseline) ;;
  patched)
    python3 /materialize-package.py --recipe /recipe --source /build/source --target "$1" \
      --policy /policy.json --provenance /policy.json --source-provenance /reports/source.json ;;
  *) exit 2 ;;
esac
dpkg-source --before-build .
if [[ -f /test-assets/test-data.tar.gz ]]; then
  python3 -I /fixture_data.py "$1"
fi
prepare="/recipe/ci/$1/prepare-tests.sh"
if [[ -f "$prepare" ]]; then
  test "$(id -u)" -ne 0
  bash -euo pipefail "$prepare" "$2" 2>&1 | sed 's/^/GP-PREPARE: /'
  printf '\n'
fi
[[ ! -e /reports/cases.tsv && ! -L /reports/cases.tsv ]] || exit 1
exec bash -euo pipefail "/recipe/ci/$1/coverage.sh" "$3" /reports/cases.tsv
