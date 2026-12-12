#!/usr/bin/env bash
set -euo pipefail

repository=$1
verification_dir=$(mktemp -d)
trap 'rm -rf -- "$verification_dir"' EXIT
inline_release=$verification_dir/Release
keyring=$repository/archive-keyring.gpg
if command -v gpgv >/dev/null; then
  gpgv --keyring "$keyring" --output "$inline_release" "$repository/InRelease"
  gpgv --keyring "$keyring" "$repository/Release.gpg" "$repository/Release"
else
  sqv --keyring "$keyring" --output "$inline_release" --cleartext "$repository/InRelease"
  # sqv drops the framing newline that gpgv retains in cleartext output.
  printf '\n' >> "$inline_release"
  sqv --keyring "$keyring" --signature-file "$repository/Release.gpg" "$repository/Release"
fi
cmp "$inline_release" "$repository/Release"
