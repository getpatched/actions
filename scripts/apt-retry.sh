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

getpatched_apt_restore_verified_indexes() {
    log_file=$1
    fallback_dir=${GETPATCHED_APT_INDEX_FALLBACK_DIR:-}
    lists_dir=${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}
    mapping_file=$fallback_dir/verified-index-mapping.tsv
    cache_dir=$fallback_dir/index-cache
    [ -n "$fallback_dir" ] && [ -s "$mapping_file" ] || return 1

    # Only failed Packages URLs from the signed-index recovery manifest may be ignored.
    while IFS= read -r line; do
        case "$line" in
            "E: Failed to fetch "*|"E: Some index files failed to download"*) ;;
            "E:"*) return 1 ;;
        esac
    done < "$log_file"
    failed_urls=$(mktemp)
    targets_file=$(mktemp)
    sed -n \
        -e 's/^Err:[0-9][0-9]* \([^[:space:]]*\).*/\1/p' \
        -e 's/^W: Failed to fetch \([^[:space:]]*\).*/\1/p' \
        -e 's/^E: Failed to fetch \([^[:space:]]*\).*/\1/p' \
        "$log_file" | sort -u > "$failed_urls"
    [ -s "$failed_urls" ] || { rm -f "$failed_urls" "$targets_file"; return 1; }
    while IFS= read -r url; do
        grep -Fxq "$url" "$fallback_dir/verified-index-urls" || {
            rm -f "$failed_urls" "$targets_file"
            return 1
        }
    done < "$failed_urls"
    if ! getpatched_apt_get -o "Dir::State::lists=$lists_dir" indextargets \
        --no-release-info --format='$(URI)|$(FILENAME)' 'Created-By: Packages' > "$targets_file"; then
        rm -f "$failed_urls" "$targets_file"
        return 1
    fi

    mkdir -p "$lists_dir"
    restored=0
    tab=$(printf '\t')
    while IFS="$tab" read -r url cache_filename expected_sha256; do
        grep -Fxq "$url" "$failed_urls" || continue
        case "$cache_filename" in
            ''|*[!A-Za-z0-9._-]*) rm -f "$failed_urls" "$targets_file"; return 1 ;;
        esac
        cache_file=$cache_dir/$cache_filename
        [ -f "$cache_file" ] || { rm -f "$failed_urls" "$targets_file"; return 1; }
        actual_sha256=$(sha256sum "$cache_file" | awk '{print $1}')
        [ "$actual_sha256" = "$expected_sha256" ] || { rm -f "$failed_urls" "$targets_file"; return 1; }
        target_file=$(awk -F '|' -v url="$url" '$1 == url { print $2; exit }' "$targets_file")
        case "$target_file" in
            "$lists_dir"/*) ;;
            *) rm -f "$failed_urls" "$targets_file"; return 1 ;;
        esac
        if ! mkdir -p "${target_file%/*}"; then
            rm -f "$target_file" "$failed_urls" "$targets_file"
            return 1
        fi
        case "$target_file" in
            *.lz4)
                apt_helper=$(command -v apt-helper || printf '%s' /usr/lib/apt/apt-helper)
                [ -x "$apt_helper" ] || { rm -f "$failed_urls" "$targets_file"; return 1; }
                if ! "$apt_helper" cat-file -C lz4 "$cache_file" > "$target_file"; then
                    rm -f "$target_file" "$failed_urls" "$targets_file"
                    return 1
                fi
                ;;
            *.gz)
                if ! gzip -c "$cache_file" > "$target_file"; then
                    rm -f "$target_file" "$failed_urls" "$targets_file"
                    return 1
                fi
                ;;
            *.xz)
                if ! xz -c "$cache_file" > "$target_file"; then
                    rm -f "$target_file" "$failed_urls" "$targets_file"
                    return 1
                fi
                ;;
            *)
                if ! cp "$cache_file" "$target_file"; then
                    rm -f "$target_file" "$failed_urls" "$targets_file"
                    return 1
                fi
                ;;
        esac
        restored=$((restored + 1))
    done < "$mapping_file"
    failed_count=$(wc -l < "$failed_urls" | tr -d ' ')
    rm -f "$failed_urls" "$targets_file"
    [ "$restored" -eq "$failed_count" ] || return 1
    echo "Using $restored APT index file(s) verified against the pinned Ubuntu Snapshot InRelease."
    return 0
}

getpatched_apt_update() {
    attempt=0
    log_file=$(mktemp)
    mkdir -p "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"
    rm -rf "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"/*
    while :; do
        if getpatched_apt_get update >"$log_file" 2>&1 \
            && ! grep -Eq '^(Err:|W: Failed to fetch|E: Some index files failed to download)' "$log_file"; then
            cat "$log_file"
            rm -f "$log_file"
            return 0
        fi
        cat "$log_file"
        if getpatched_apt_restore_verified_indexes "$log_file"; then
            rm -f "$log_file"
            return 0
        fi
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 3 ]; then
            rm -f "$log_file"
            return 1
        fi
        rm -rf "${GETPATCHED_APT_LISTS_DIR:-/var/lib/apt/lists}"/*
        sleep $((attempt * 10))
    done
}
