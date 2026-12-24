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

# Seed indexes the runner already checked against a signed Snapshot InRelease.
# APT discards every list when one index fails, so seed before the update.
# APT still authenticates InRelease and fetches everything that is not seeded.
getpatched_apt_seed_verified_indexes() {
    fallback_dir=${GETPATCHED_APT_INDEX_FALLBACK_DIR:-}
    mapping_file=$fallback_dir/verified-index-mapping.tsv
    [ -n "$fallback_dir" ] && [ -s "$mapping_file" ] || return 0
    lists_dir=${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}
    targets_file=$(mktemp)
    if getpatched_apt_get -o "Dir::State::lists=$lists_dir" indextargets \
        --no-release-info --format='$(URI)|$(FILENAME)' 'Created-By: Packages' > "$targets_file" \
        && getpatched_apt_copy_verified_indexes; then
        rm -f "$targets_file"
        return 0
    fi
    rm -f "$targets_file"
    echo "Verified APT index cache could not be used." >&2
    return 1
}

getpatched_apt_copy_verified_indexes() {
    tab=$(printf '\t')
    seeded=0
    while IFS="$tab" read -r url cache_filename expected_sha256; do
        case "$cache_filename" in
            ''|*[!A-Za-z0-9._-]*) return 1 ;;
        esac
        cache_file=$fallback_dir/index-cache/$cache_filename
        [ -f "$cache_file" ] || return 1
        # APT trusts existing lists, so check the bytes before copying them.
        actual_sha256=$(sha256sum "$cache_file" | awk '{print $1}')
        [ "$actual_sha256" = "$expected_sha256" ] || return 1
        case "$url" in
            */InRelease) target_file=$lists_dir/$cache_filename ;;
            *) target_file=$(awk -F '|' -v url="$url" '$1 == url { print $2; exit }' "$targets_file") ;;
        esac
        case "$target_file" in
            "$lists_dir"/*) ;;
            *) return 1 ;;
        esac
        case "$target_file" in
            *.lz4)
                apt_helper=$(command -v apt-helper || printf '%s' /usr/lib/apt/apt-helper)
                "$apt_helper" cat-file -C lz4 "$cache_file" > "$target_file" || return 1 ;;
            *.gz) gzip -c "$cache_file" > "$target_file" || return 1 ;;
            *.xz) xz -c "$cache_file" > "$target_file" || return 1 ;;
            *) cp "$cache_file" "$target_file" || return 1 ;;
        esac
        seeded=$((seeded + 1))
    done < "$mapping_file"
    echo "Seeded $seeded APT list file(s) verified against the pinned Ubuntu Snapshot InRelease."
}

getpatched_apt_update() {
    attempt=0
    log_file=$(mktemp)
    mkdir -p "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"
    while :; do
        rm -rf "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"/*
        if ! getpatched_apt_seed_verified_indexes; then
            rm -f "$log_file"
            return 1
        fi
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
        sleep $((attempt * 10))
    done
}
