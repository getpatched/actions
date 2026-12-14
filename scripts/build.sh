#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C.UTF-8
export USER="$(id -un)"
export LOGNAME="$USER"
export DEB_BUILD_OPTIONS='check parallel=1'
mkdir -p /build /reports/source
echo "patch" > /reports/stage
descriptors=(/originals/*.dsc)
test "${#descriptors[@]}" -eq 1
dpkg-source -x "${descriptors[0]}" /build/source
cp /originals/*.orig*.tar.* /build/
cd /build/source
python3 /materialize-package.py --recipe /recipe --source /build/source --target "$1" \
  --policy /policy.json --provenance /provenance.json --source-provenance /reports/source.json
dpkg-source --before-build .
echo "source packaging" > /reports/stage
dpkg-source -b .
cp /build/*.dsc /build/*.debian.tar.* /reports/source/
echo "build and distro tests" > /reports/stage
if [[ -f /test-assets/test-data.tar.gz ]]; then
  python3 -I /fixture_data.py "$1"
fi
prepare="/recipe/ci/$1/prepare-tests.sh"
if [[ -f "$prepare" ]]; then
  test "$(id -u)" -ne 0
  bash -euo pipefail "$prepare" native 2>&1 | sed 's/^/GP-PREPARE: /'
  printf '\n'
fi
printf '\nGP-NATIVE-BEGIN\n'
dpkg-buildpackage -b -us -uc -j1
printf '\nGP-NATIVE-END\n'
cp /build/*.buildinfo /reports/
config="/recipe/ci/$1/upstream-tests.json"
hook="/recipe/ci/$1/upstream.sh"
if [[ -f "$config" && -f "$hook" ]]; then
  echo "Configure either upstream-tests.json or upstream.sh, not both" >&2
  exit 1
fi
if [[ -f "$config" || -f "$hook" ]]; then
  # dpkg-buildpackage may unapply quilt patches during its after-build hook.
  echo "patch" > /reports/stage
  dpkg-source --before-build .
  [[ ! -e /reports/upstream-junit.xml && ! -L /reports/upstream-junit.xml ]] || exit 1
  echo "additional upstream tests" > /reports/stage
  if [[ -f "$config" ]]; then
    python3 /upstream_tests.py --config "$config" --report /reports/upstream-junit.xml
  else
    bash -euo pipefail "$hook"
  fi
else
  test -s "/recipe/ci/$1/native-tests.json"
  echo "Require positive native test counts from the distribution build"
fi
mkdir -p /reports/debs
cp /build/*.deb /reports/debs/
echo "built" > /reports/stage
