# syntax=docker/dockerfile:1.7
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG APT_SOURCES_B64
ARG SMOKE_DEPENDENCIES
ARG CANDIDATE_REQUESTS
ARG BASELINE_REQUESTS
ENV DEBIAN_FRONTEND=noninteractive
COPY apt-retry.sh /usr/local/bin/getpatched-apt-retry.sh
COPY apt-fallback/ /tmp/getpatched-apt-fallback/
RUN --mount=type=secret,id=runner-ca,target=/tmp/runner-ca,mode=0444,required=true \
    --mount=type=bind,source=.,target=/candidate,readonly \
    set -eu; \
    . /usr/local/bin/getpatched-apt-retry.sh; \
    export GETPATCHED_APT_CAFILE=/tmp/runner-ca; \
    export GETPATCHED_APT_LISTS_DIR=/var/lib/apt/lists; \
    export GETPATCHED_APT_INDEX_FALLBACK_DIR=/tmp/getpatched-apt-fallback; \
    rm -f /etc/apt/sources.list.d/* /etc/apt/apt.conf.d/docker-clean; \
    printf '%s' "$APT_SOURCES_B64" | base64 -d > /etc/apt/sources.list; \
    getpatched_apt_update; \
    if ! command -v gpgv >/dev/null; then \
      getpatched_apt_retry -y install --no-install-recommends gpgv; \
    fi; \
    for archive in /tmp/getpatched-apt-fallback/*.deb; do \
      [ -f "$archive" ] || continue; \
      cp "$archive" /var/cache/apt/archives/; \
    done; \
    if [ -n "$BASELINE_REQUESTS" ]; then \
      getpatched_apt_retry --download-only -y \
        install --no-install-recommends $BASELINE_REQUESTS $SMOKE_DEPENDENCIES; \
    fi; \
    printf '%s\n' 'deb [signed-by=/candidate/archive-keyring.gpg] file:/candidate ./' \
      > /etc/apt/sources.list.d/getpatched-test.list; \
    apt-get -o Dir::Etc::sourcelist=sources.list.d/getpatched-test.list \
      -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=false \
      -o Acquire::AllowInsecureRepositories=false update; \
    getpatched_apt_retry --download-only -y \
      install --no-install-recommends $CANDIDATE_REQUESTS $SMOKE_DEPENDENCIES; \
    rm -f /etc/apt/sources.list.d/getpatched-test.list /var/lib/apt/lists/_candidate_*
