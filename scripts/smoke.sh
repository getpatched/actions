#!/usr/bin/env bash
set -euo pipefail
target=$1
version=$2
read -r -a dependencies <<< "$3"
shift 3
mkdir -p /reports
echo "clean install" > /reports/stage
echo "::group::Install candidate packages"
# Fetch the candidate through signed metadata in this offline, clean client.
printf '%s\n' 'deb [signed-by=/candidate/archive-keyring.gpg] file:/candidate ./' \
  > /etc/apt/sources.list.d/getpatched-test.list
apt-get -o Dir::Etc::sourcelist=sources.list.d/getpatched-test.list \
  -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=false \
  -o Acquire::AllowInsecureRepositories=false update
candidate_requests=()
for package in "$@"; do
  candidate_requests+=("$package=$version")
done
apt-get -o Acquire::Retries=0 -y install --no-install-recommends \
  "${candidate_requests[@]}" "${dependencies[@]}"
verify_install() {
  local audit
  for package in "$@"; do
    test "$(dpkg-query -W -f='${Version}' "$package")" = "$version"
    test "$(dpkg-query -W -f='${db:Status-Status}' "$package")" = installed
  done
  audit=$(dpkg --audit)
  test -z "$audit"
}
verify_install "$@"
echo "::endgroup::"
if [[ "${INVENTORY_ONLY:-}" == 1 ]]; then
  exec bash /installed-inventory.sh "$target"
fi
for hook in smoke compatibility; do
  test -s "/recipe/ci/$target/$hook.sh"
  echo "installed package $hook" > /reports/stage
  echo "::group::Run installed package $hook tests"
  bash -euo pipefail "/recipe/ci/$target/$hook.sh"
  verify_install "$@"
  echo "::endgroup::"
done
printf 'Compatibility hook passed for %s (%s)\n' "$target" "$version" > /reports/compatibility.txt
if [[ -f /recipe/ci/$target/autopkgtest.sh ]]; then
  echo "installed distro tests" > /reports/stage
  echo "::group::Run installed distro tests"
  bash -euo pipefail "/recipe/ci/$target/autopkgtest.sh"
  verify_install "$@"
  echo "::endgroup::"
else
  echo "No installed distro test suite configured for $target"
fi
printf '%s %s smoke compatibility\n' "$target" "$version" > /reports/installed-tests.txt
