#!/usr/bin/env bash
# Offline control only. No package recipe, patches or test hooks are mounted.
set -euo pipefail
export LC_ALL=C.UTF-8
export USER="$(id -un)"
export LOGNAME="$USER"
export DEB_BUILD_OPTIONS='check parallel=1'
mkdir -p /build
descriptors=(/originals/*.dsc)
test "${#descriptors[@]}" -eq 1
dpkg-source -x "${descriptors[0]}" /build/source
cp /originals/*.orig*.tar.* /build/
cd /build/source
dpkg-source --before-build .
printf '\nGP-NATIVE-BEGIN\n'
dpkg-buildpackage -b -us -uc -j1
printf '\nGP-NATIVE-END\n'
