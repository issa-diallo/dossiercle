ARG BUILDER_IMAGE
FROM ${BUILDER_IMAGE}
ARG INSTALLED_DB_SHA
RUN --network=none --mount=type=bind,source=archives,target=/archives,readonly \
    echo "${INSTALLED_DB_SHA}  /lib/apk/db/installed" | sha256sum -c - && \
    apk --no-network --repositories-file /dev/null verify /archives/*.apk && \
    apk --no-network --repositories-file /dev/null --simulate add --no-cache --scripts=no /archives/*.apk && \
    apk --no-network --repositories-file /dev/null --logfile=no add --no-cache --scripts=no /archives/*.apk && \
    : > /etc/apk/repositories && \
    addgroup -g 1000 builder && adduser -D -u 1000 -G builder builder && \
    printf '%s\n' 'PACKAGER="DossierClé S01 test builds"' 'JOBS=2' >> /etc/abuild.conf

RUN --network=none <<'SH'
cat > /usr/local/bin/build-openssl <<'SCRIPT'
#!/bin/sh
set -eu
export HOME=/home/builder
export SRCDEST=$HOME/distfiles
export REPODEST=$HOME/packages
export SOURCE_DATE_EPOCH
export MAKEFLAGS=-j2
umask 022
mkdir -p "$SRCDEST" "$REPODEST" "$HOME/aports/main/openssl"
cp /inputs/distfiles/* "$SRCDEST/"
cp /inputs/APKBUILD /inputs/openssl-fips.post-install "$HOME/aports/main/openssl/"
cp /inputs/distfiles/*.patch "$HOME/aports/main/openssl/"
cd "$HOME/aports/main/openssl"
abuild-keygen -a -n
keyring="$HOME/abuild-public-keys"
mkdir "$keyring"
cp /etc/apk/keys/*.pub "$HOME"/.abuild/*.rsa.pub "$keyring/"
export APK="apk --keys-dir $keyring --no-network --repositories-file /dev/null"
abuild
cp "$REPODEST"/main/x86_64/*.apk /output/
cp "$HOME"/.abuild/*.rsa.pub /output/
SCRIPT
chmod 0755 /usr/local/bin/build-openssl
SH
USER 1000:1000
ENTRYPOINT ["/usr/local/bin/build-openssl"]
