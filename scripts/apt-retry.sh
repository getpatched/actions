#!/bin/sh

getpatched_apt_get() {
    apt-get \
        -o "Acquire::https::CAInfo=${GETPATCHED_APT_CAFILE:?GETPATCHED_APT_CAFILE is required}" \
        -o Acquire::Retries=3 \
        -o APT::Update::Error-Mode=any \
        -o Acquire::AllowInsecureRepositories=false \
        -o Acquire::AllowDowngradeToInsecureRepositories=false \
        "$@"
}

getpatched_apt_retry() {
    attempt=0
    while :; do
        if getpatched_apt_get "$@"; then
            return 0
        fi
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 3 ]; then
            return 1
        fi
        sleep $((attempt * 10))
    done
}

getpatched_apt_update() {
    attempt=0
    log_file=$(mktemp)
    while :; do
        if getpatched_apt_get update >"$log_file" 2>&1 \
            && ! grep -Eq '^(Err:|W: Failed to fetch|E: Some index files failed to download)' "$log_file"; then
            cat "$log_file"
            rm -f "$log_file"
            return 0
        fi
        cat "$log_file"
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 3 ]; then
            rm -f "$log_file"
            return 1
        fi
        rm -rf "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"/*
        sleep $((attempt * 10))
    done
}
