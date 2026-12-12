#!/usr/bin/env bash
set -euo pipefail
source_request="$1=$2"
mkdir -p /reports
bash /verify-test-signatures.sh /candidate
printf '%s\n' 'Verified matching InRelease and Release.gpg signatures' > /reports/signature-verification.txt
printf '%s\n' 'deb-src [signed-by=/candidate/archive-keyring.gpg] file:/candidate ./' \
  > /etc/apt/sources.list.d/getpatched-test-source.list
source_options=(
  -o Dir::Etc::sourcelist=sources.list.d/getpatched-test-source.list
  -o Dir::Etc::sourceparts=-
  -o Acquire::AllowInsecureRepositories=false
  -o Acquire::Source-Symlinks=false
)
apt-get "${source_options[@]}" update
source_dir=$(mktemp -d)
trap 'rm -rf "$source_dir"' EXIT
# APT's sandbox account needs write permission in the download directory.
chown _apt "$source_dir"
cd "$source_dir"
apt-get "${source_options[@]}" --only-source --download-only source "$source_request"
archives=(/candidate/source/*)
downloads=(./*)
test "${#archives[@]}" -eq "${#downloads[@]}"
for archive in "${archives[@]}"; do
  destination=${archive##*/}
  test -f "$destination"
  test ! -L "$destination"
  cmp "$archive" "$destination"
done
{
  printf 'Verified source retrieval: %s\n' "$source_request"
  sha256sum "${downloads[@]}"
} > /reports/source-retrieval.txt
