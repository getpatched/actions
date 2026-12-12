#!/usr/bin/env bash
set -euo pipefail

repository=$1
inline_release=$(mktemp)
trap 'rm -f -- "$inline_release"' EXIT
gpgv --keyring "$repository/archive-keyring.gpg" --output "$inline_release" "$repository/InRelease"
gpgv --keyring "$repository/archive-keyring.gpg" "$repository/Release.gpg" "$repository/Release"
cmp "$inline_release" "$repository/Release"
