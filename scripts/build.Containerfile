# syntax=docker/dockerfile:1.7
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG TEST_DEPENDENCIES
ARG APT_SOURCES_B64
ENV DEBIAN_FRONTEND=noninteractive
COPY apt-fallback/ /tmp/getpatched-apt-fallback/
RUN --mount=type=bind,target=/descriptors --mount=type=secret,id=runner-ca,target=/tmp/getpatched-runner-ca.crt,required=true \
    set -eu; \
    mkdir -p /etc/ssl/certs; \
    cp /tmp/getpatched-runner-ca.crt /etc/ssl/certs/ca-certificates.crt; \
    chmod 0644 /etc/ssl/certs/ca-certificates.crt; \
    printf 'Acquire::https::CAInfo "/etc/ssl/certs/ca-certificates.crt";\n' > /etc/apt/apt.conf.d/99getpatched-ca; \
    . /descriptors/apt-retry.sh; \
    export GETPATCHED_APT_CAFILE=/etc/ssl/certs/ca-certificates.crt; \
    export GETPATCHED_APT_LISTS_DIR=/var/lib/apt/lists; \
    export GETPATCHED_APT_INDEX_FALLBACK_DIR=/tmp/getpatched-apt-fallback; \
    test -n "$APT_SOURCES_B64"; \
    rm -f /etc/apt/sources.list.d/* /etc/apt/apt.conf.d/docker-clean; \
    printf '%s' "$APT_SOURCES_B64" | base64 -d > /etc/apt/sources.list; \
    getpatched_apt_update; \
    for archive in /tmp/getpatched-apt-fallback/*.deb; do \
      [ -f "$archive" ] || continue; \
      cp "$archive" /var/cache/apt/archives/; \
    done; \
    getpatched_apt_retry -y dist-upgrade; \
    getpatched_apt_retry install -y --no-install-recommends build-essential fakeroot dpkg-dev apt-utils gnupg python3 valgrind pkg-config $TEST_DEPENDENCIES; \
    set -- /descriptors/*.dsc; \
    test "$#" -eq 1; \
    test -f "$1"; \
    getpatched_apt_retry build-dep -y --no-install-recommends "$1"; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb
