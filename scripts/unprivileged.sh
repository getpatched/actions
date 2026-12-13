#!/usr/bin/env bash
# Called only at container startup, before reading any package source.
set -euo pipefail
useradd --create-home --user-group --shell /bin/bash gpbuild
install -d -o gpbuild -g gpbuild /build /reports
exec runuser -u gpbuild -- "$@"
