#!/usr/bin/env bash
set -euo pipefail

mkdir /repository
cd /repository
for archive in /candidate/*.deb; do
  ln -s "$archive" "${archive##*/}"
done
ln -s /candidate-source source
umask 022
export GNUPGHOME
GNUPGHOME=$(mktemp -d)
trap 'gpgconf --kill all; rm -rf "$GNUPGHOME"' EXIT

dpkg-scanpackages . /dev/null > Packages
test -s Packages
dpkg-scansources source /dev/null > Sources
test -s Sources
apt-ftparchive release . > "$GNUPGHOME/Release"
cp "$GNUPGHOME/Release" Release
gpg --batch --passphrase '' --quick-generate-key 'GetPatched CI test repository' rsa2048 sign 1d
gpg --batch --export > archive-keyring.gpg
test -s archive-keyring.gpg
gpg --batch --yes --clearsign --output InRelease Release
gpg --batch --yes --armor --detach-sign --output Release.gpg Release
{
  gpg --batch --with-colons --fingerprint | awk -F: '$1 == "fpr" {print "Test signing fingerprint: " $10; exit}'
  sha256sum InRelease Release Release.gpg Packages Sources ./*.deb source/*
} > signed-apt.txt
