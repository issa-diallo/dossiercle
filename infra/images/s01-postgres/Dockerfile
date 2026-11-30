ARG PARENT_IMAGE
FROM ${PARENT_IMAGE} AS parent

FROM parent AS gosu-builder
ARG GOSU_VERSION
ARG GO_VERSION
ARG GOSU_MOD_SHA256
ARG GOSU_SUM_SHA256
RUN --network=none --mount=type=bind,source=gosu,target=/inputs,readonly \
    set -eu; \
    mkdir /toolchain /source /result; \
    tar -xzf /inputs/go.tar.gz -C /toolchain --strip-components=1; \
    tar -xzf /inputs/gosu-source.tar.gz -C /source --strip-components=1; \
    export PATH="/toolchain/bin:$PATH" GOTOOLCHAIN=local GOENV=off GOSUMDB=off GOWORK=off; \
    export GOPATH=/go GOCACHE=/go-cache GOMAXPROCS=2 GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0; \
    cd /source; \
    printf '%s  %s\n' "$GOSU_MOD_SHA256" go.mod "$GOSU_SUM_SHA256" go.sum > /module-checksums; \
    sha256sum -c /module-checksums; \
    test "$(go version)" = "go version $GO_VERSION linux/amd64"; \
    GOPROXY=file:///inputs/proxy go mod download; \
    export GOPROXY=off; \
    go mod verify; \
    go build -p 2 -mod=readonly -trimpath -buildvcs=false -o /result/gosu .; \
    sha256sum -c /module-checksums; \
    test "$(/result/gosu --version)" = "$GOSU_VERSION ($GO_VERSION on linux/amd64; gc)"

FROM parent
RUN --network=none --mount=type=bind,source=packages,target=/tmp/s01-packages,readonly \
    --mount=type=bind,from=gosu-builder,source=/result,target=/tmp/s01-gosu,readonly \
    --mount=type=tmpfs,target=/tmp/s01-apk-keys \
    set -eu; \
    cp /etc/apk/keys/*.pub /tmp/s01-apk-keys/; \
    cp /tmp/s01-packages/*.rsa.pub /tmp/s01-apk-keys/; \
    set -- /tmp/s01-packages/libcrypto3.apk /tmp/s01-packages/libssl3.apk /tmp/s01-packages/libxml2.apk; \
    apk --keys-dir /tmp/s01-apk-keys --no-network --repositories-file /dev/null verify "$@"; \
    apk --keys-dir /tmp/s01-apk-keys --no-network --repositories-file /dev/null --logfile=no \
        add --no-cache --scripts=no "$@"; \
    install -o 0 -g 0 -m 0755 /tmp/s01-gosu/gosu /usr/local/bin/gosu
